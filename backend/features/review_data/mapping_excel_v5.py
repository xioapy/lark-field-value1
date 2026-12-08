"""V5 全局相似组 Excel 导入导出及 V4 转换预览。"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy.orm import Session

from schemas.task import GlobalFieldMapping, SimilarityGroup, SimilarityGroupMember
from features.review_data.mapping_excel import parse_mapping_workbook
from features.shared.parameter_path import parse_parameter_path
from features.field_review.similarity_group_service import (
    ACTIVE,
    ACTION_DELETE,
    ACTION_MAP,
    commit_changes,
    current_mapping_version,
    list_versions,
    normalize_full_path,
)


FORMAT_VERSION = 5
GROUP_SHEET = "相似组"
MEMBER_SHEET = "组成员"
ARCHIVE_SHEET = "归档规则"
HISTORY_SHEET = "变更历史"
SYSTEM_SHEET = "_系统信息"


def _header(sheet: openpyxl.worksheet.worksheet.Worksheet, values: list[str]) -> None:
    sheet.append(values)
    fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    for cell in sheet[1]:
        cell.fill = fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def export_v5_workbook(db: Session, output_path: Path) -> Path:
    workbook = openpyxl.Workbook()
    groups_sheet = workbook.active
    groups_sheet.title = GROUP_SHEET
    _header(groups_sheet, ["组 ID", "动作", "统一目标或规则代表路径", "持久字段", "删除原因", "状态", "备注"])
    groups = db.query(SimilarityGroup).order_by(SimilarityGroup.target_key).all()
    for group in groups:
        groups_sheet.append([
            group.id, "删除" if (group.action or ACTION_MAP) == ACTION_DELETE else "映射",
            group.target_path, bool(group.is_persistent), group.delete_reason or "",
            "启用" if group.status == ACTIVE else "归档", group.note or "",
        ])
    for column, width in zip("ABCDEFG", [40, 12, 52, 12, 36, 12, 36], strict=True):
        groups_sheet.column_dimensions[column].width = width

    members_sheet = workbook.create_sheet(MEMBER_SHEET)
    _header(members_sheet, [
        "成员 ID", "组 ID", "原路径", "是否标准成员", "优先级", "状态",
        "首次 SKU", "命中次数", "来源任务 ID", "来源文件", "备注",
    ])
    members = db.query(SimilarityGroupMember).order_by(
        SimilarityGroupMember.group_id, SimilarityGroupMember.priority, SimilarityGroupMember.source_key
    ).all()
    for member in members:
        members_sheet.append([
            member.id, member.group_id, member.source_path, bool(member.is_canonical),
            member.priority, "启用" if member.status == ACTIVE else "归档",
            member.first_sku or "", member.hit_count or 0, member.source_task_id or "",
            member.source_file or "", member.note or "",
        ])
    for index, width in enumerate([40, 40, 52, 16, 12, 12, 20, 12, 40, 30, 36], start=1):
        members_sheet.column_dimensions[openpyxl.utils.get_column_letter(index)].width = width

    archive = workbook.create_sheet(ARCHIVE_SHEET)
    _header(archive, ["来源完整路径", "目标完整路径", "状态", "备注"])
    for row in db.query(GlobalFieldMapping).filter(GlobalFieldMapping.status != "enabled").all():
        archive.append([row.source_path, row.target_path, row.status, row.note or ""])

    history = workbook.create_sheet(HISTORY_SHEET)
    _header(history, ["版本", "操作", "摘要", "来源任务 ID", "来源文件", "时间"])
    for item in list_versions(db, 500):
        history.append([
            item["version"], item["action"], str(item["summary"]), item["source_task_id"],
            item["source_file"], item["created_at"],
        ])

    system = workbook.create_sheet(SYSTEM_SHEET)
    system.append(["键", "值"])
    system.append(["格式版本", FORMAT_VERSION])
    system.append(["全局版本", current_mapping_version(db)])
    system.sheet_state = "hidden"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    workbook.close()
    return output_path


def _rows(sheet) -> list[dict[str, Any]]:
    headers = [str(cell.value or "").strip() for cell in sheet[1]]
    return [
        dict(zip(headers, values))
        for values in sheet.iter_rows(min_row=2, values_only=True)
        if any(value not in (None, "") for value in values)
    ]


def _enabled(value: object) -> bool:
    return str(value if value is not None else "启用").strip().casefold() in {
        "启用", "active", "enabled", "true", "1", "是", "yes",
    }


def _boolean(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().casefold() in {"true", "1", "是", "yes"}


def _parse_v5(content: bytes) -> dict[str, Any]:
    workbook = openpyxl.load_workbook(BytesIO(content), data_only=True)
    try:
        if GROUP_SHEET not in workbook.sheetnames or MEMBER_SHEET not in workbook.sheetnames:
            raise ValueError("V5 映射表缺少“相似组”或“组成员”Sheet")
        groups: dict[str, dict[str, Any]] = {}
        target_keys: set[str] = set()
        for row_number, row in enumerate(_rows(workbook[GROUP_SHEET]), start=2):
            group_id = str(row.get("组 ID") or "").strip()
            if not group_id:
                raise ValueError(f"相似组第 {row_number} 行缺少组 ID")
            if group_id in groups:
                raise ValueError(f"相似组第 {row_number} 行的组 ID 重复：{group_id}")
            action_text = str(row.get("动作") or "映射").strip().casefold()
            action = ACTION_DELETE if action_text in {"删除", "delete"} else ACTION_MAP
            target = normalize_full_path(
                row.get("统一目标或规则代表路径") or row.get("统一目标完整路径")
            )
            if target.casefold() in target_keys:
                raise ValueError(f"多个相似组不能使用同一统一目标：{target}")
            target_keys.add(target.casefold())
            groups[group_id] = {
                "id": group_id,
                "target_path": target,
                "action": action,
                "is_persistent": _boolean(row.get("持久字段")),
                "delete_reason": str(row.get("删除原因") or ""),
                "status": ACTIVE if _enabled(row.get("状态")) else "archived",
                "note": str(row.get("备注") or ""),
                "members": [],
            }
        seen_sources: set[str] = set()
        priorities: dict[str, set[int]] = defaultdict(set)
        for row_number, row in enumerate(_rows(workbook[MEMBER_SHEET]), start=2):
            group_id = str(row.get("组 ID") or "").strip()
            if group_id not in groups:
                raise ValueError(f"组成员第 {row_number} 行引用了不存在的组")
            source = normalize_full_path(row.get("原路径"))
            key = source.casefold()
            status = ACTIVE if _enabled(row.get("状态")) else "archived"
            if status == ACTIVE and key in seen_sources:
                raise ValueError(f"同一原路径只能属于一个组：{source}")
            if status == ACTIVE:
                seen_sources.add(key)
            raw_priority = row.get("优先级")
            priority = int(raw_priority) if raw_priority not in (None, "") else None
            canonical = _boolean(row.get("是否标准成员"))
            if canonical and priority is not None:
                raise ValueError(f"标准成员不能设置优先级：{source}")
            if priority is not None and status == ACTIVE:
                if groups[group_id]["action"] == ACTION_DELETE:
                    raise ValueError(f"删除组 {group_id} 不能设置优先级")
                if priority <= 0 or priority in priorities[group_id]:
                    raise ValueError(f"组 {group_id} 的优先级必须为唯一正整数")
                priorities[group_id].add(priority)
            groups[group_id]["members"].append({
                "id": str(row.get("成员 ID") or "").strip(),
                "source_path": source,
                "priority": priority,
                "is_canonical": canonical,
                "status": status,
                "first_sku": str(row.get("首次 SKU") or ""),
                "hit_count": int(row.get("命中次数") or 0),
                "source_task_id": str(row.get("来源任务 ID") or ""),
                "source_file": str(row.get("来源文件") or ""),
                "note": str(row.get("备注") or ""),
            })
        for group in groups.values():
            if group["status"] != ACTIVE:
                continue
            canonical = [m for m in group["members"] if m["status"] == ACTIVE and m["is_canonical"]]
            if len(canonical) != 1 or canonical[0]["source_path"].casefold() != group["target_path"].casefold():
                raise ValueError(f"组 {group['target_path']} 必须包含唯一且路径一致的标准成员")
        return {"format": 5, "groups": list(groups.values()), "archived_prefixes": []}
    finally:
        workbook.close()


def _convert_v4(content: bytes) -> dict[str, Any]:
    parsed = parse_mapping_workbook(content)
    grouped: dict[str, dict[str, Any]] = {}
    targets_by_source: dict[str, set[str]] = defaultdict(set)
    archived: list[dict[str, str]] = []
    for row in parsed.rows:
        if len(parse_parameter_path(row["source_path"])) != 3 or len(parse_parameter_path(row["target_path"])) != 3:
            archived.append({"source_path": row["source_path"], "target_path": row["target_path"]})
            continue
        if row["status"] != "enabled":
            continue
        source = normalize_full_path(row["source_path"])
        target = normalize_full_path(row["target_path"])
        targets_by_source[source.casefold()].add(target.casefold())
        group = grouped.setdefault(target.casefold(), {
            "id": "",
            "target_path": target,
            "action": ACTION_MAP,
            "delete_reason": "",
            "status": ACTIVE,
            "note": "由 V4 Excel 转换",
            "members": [],
        })
        group["members"].append({"source_path": source, "priority": None, "status": ACTIVE})
    conflicts = [source for source, targets in targets_by_source.items() if len(targets) > 1]
    if conflicts:
        raise ValueError(f"V4 文件存在同一来源指向多个目标：{conflicts[0]}")
    for group in grouped.values():
        if not any(m["source_path"].casefold() == group["target_path"].casefold() for m in group["members"]):
            group["members"].append({
                "source_path": group["target_path"], "priority": None,
                "is_canonical": True, "status": ACTIVE,
            })
        for member in group["members"]:
            member["is_canonical"] = member["source_path"].casefold() == group["target_path"].casefold()
    return {"format": 4, "groups": list(grouped.values()), "archived_prefixes": archived}


def parse_catalog(content: bytes) -> dict[str, Any]:
    workbook = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=True)
    try:
        is_v5 = GROUP_SHEET in workbook.sheetnames and MEMBER_SHEET in workbook.sheetnames
    finally:
        workbook.close()
    return _parse_v5(content) if is_v5 else _convert_v4(content)


def _build_changes(db: Session, catalog: dict[str, Any]) -> list[dict[str, Any]]:
    current_groups = db.query(SimilarityGroup).all()
    current_by_target = {group.target_key: group for group in current_groups if group.status == ACTIVE}
    current_members = db.query(SimilarityGroupMember).all()
    member_by_source = {member.source_key: member for member in current_members if member.status == ACTIVE}
    desired_targets = {group["target_path"].casefold() for group in catalog["groups"] if group["status"] == ACTIVE}
    desired_group_ids = {
        str(group.get("id") or "")
        for group in catalog["groups"]
        if group["status"] == ACTIVE and group.get("id")
    }
    changes: list[dict[str, Any]] = []
    for group in current_groups:
        if (
            group.status == ACTIVE
            and group.id not in desired_group_ids
            and group.target_key not in desired_targets
        ):
            changes.append({"operation": "archive_group", "group_id": group.id})
    for desired in catalog["groups"]:
        if desired["status"] != ACTIVE:
            continue
        group = (
            db.get(SimilarityGroup, str(desired.get("id") or ""))
            if desired.get("id") else None
        ) or current_by_target.get(desired["target_path"].casefold())
        if group is None:
            changes.append({
                "operation": "create_group",
                "target_path": desired["target_path"],
                "action": desired.get("action", ACTION_MAP),
                "is_persistent": bool(desired.get("is_persistent")),
                "delete_reason": desired.get("delete_reason", ""),
                "note": desired.get("note", ""),
                "members": [m for m in desired["members"] if not m.get("is_canonical") and m["status"] == ACTIVE],
            })
            continue
        if group.status != ACTIVE:
            raise ValueError(f"归档组不能通过 Excel 直接重新启用：{group.target_path}")
        desired_action = desired.get("action", ACTION_MAP)
        if bool(group.is_persistent) != bool(desired.get("is_persistent")):
            changes.append({
                "operation": "set_group_persistent",
                "group_id": group.id,
                "is_persistent": bool(desired.get("is_persistent")),
            })
        if (group.action or ACTION_MAP) != desired_action or (
            desired_action == ACTION_DELETE
            and (group.delete_reason or "") != desired.get("delete_reason", "")
        ):
            changes.append({
                "operation": "set_group_action",
                "group_id": group.id,
                "action": desired_action,
                "delete_reason": desired.get("delete_reason", ""),
            })
        if group.target_key != desired["target_path"].casefold():
            collision = current_by_target.get(desired["target_path"].casefold())
            if collision and collision.id != group.id:
                raise ValueError(
                    f"目标 {desired['target_path']} 已属于组 {collision.id}，请在工作台完成合并预览"
                )
            changes.append({
                "operation": "change_target",
                "group_id": group.id,
                "target_path": desired["target_path"],
            })
        desired_sources = {m["source_path"].casefold() for m in desired["members"] if m["status"] == ACTIVE}
        priorities: dict[str, Any] = {}
        for member in desired["members"]:
            if member["status"] != ACTIVE:
                continue
            if member.get("is_canonical"):
                continue
            existing = member_by_source.get(member["source_path"].casefold())
            if existing is None:
                changes.append({"operation": "add_member", "group_id": group.id, **member})
            elif existing.group_id != group.id:
                changes.append({"operation": "move_member", "member_id": existing.id, "target_group_id": group.id})
            if existing and not existing.is_canonical:
                priorities[existing.id] = member.get("priority")
        for existing in group.members:
            if existing.status == ACTIVE and not existing.is_canonical and existing.source_key not in desired_sources:
                changes.append({"operation": "archive_member", "member_id": existing.id})
        if priorities and desired_action == ACTION_MAP:
            changes.append({"operation": "set_priorities", "group_id": group.id, "priorities": priorities})
    return changes


def preview_catalog(db: Session, content: bytes) -> dict[str, Any]:
    catalog = parse_catalog(content)
    changes = _build_changes(db, catalog)
    return {
        "file_hash": hashlib.sha256(content).hexdigest(),
        "version": current_mapping_version(db),
        "source_format": catalog["format"],
        "groups": len(catalog["groups"]),
        "members": sum(len(group["members"]) for group in catalog["groups"]),
        "archived_prefixes": len(catalog["archived_prefixes"]),
        "changes": len(changes),
    }


def replace_catalog(
    db: Session,
    content: bytes,
    *,
    expected_hash: str,
    expected_version: int,
    source_file: str,
) -> dict[str, Any]:
    if hashlib.sha256(content).hexdigest() != expected_hash:
        raise ValueError("上传文件与预检文件不一致，请重新预检")
    catalog = parse_catalog(content)
    changes = _build_changes(db, catalog)
    return {
        **commit_changes(
            db,
            expected_version=expected_version,
            changes=changes,
            source_file=source_file,
            action="excel_replace_v5" if catalog["format"] == 5 else "excel_convert_v4",
        ),
        "source_format": catalog["format"],
        "archived_prefixes": len(catalog["archived_prefixes"]),
    }
