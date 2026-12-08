"""任务审计与全局映射共用的 Excel 契约。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Iterable

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from features.shared.parameter_path import (
    normalize_parameter_path,
    parse_parameter_path,
)
from features.workflow.task_preflight_service import normalize_category


MAPPING_FORMAT_VERSION = 4
RULE_SHEET = "映射规则"
LEGACY_RULE_SHEET = "任务映射审计"
SYSTEM_SHEET = "_系统信息"
ALLOWED_TARGET_SHEET = "_允许目标"
HISTORY_SHEET = "变更历史"

RULE_HEADERS = [
    "分类", "来源完整路径", "映射层级", "目标完整路径", "来源类型", "状态", "置信度",
    "映射理由", "首次 SKU", "命中次数", "创建时间", "更新时间", "来源任务 ID",
    "来源文件", "备注",
]
HISTORY_HEADERS = [
    "来源完整路径", "操作", "变更前", "变更后", "来源任务 ID", "来源文件", "变更时间",
]
STATUS_TO_DB = {
    "待审核": "pending_review",
    "启用": "enabled",
    "停用": "disabled",
    "新建字段": "create_field",
    "冲突": "conflict",
}
DB_TO_STATUS = {value: key for key, value in STATUS_TO_DB.items()}


@dataclass(frozen=True)
class ParsedMappingWorkbook:
    rows: list[dict[str, Any]]
    metadata: dict[str, str]
    allowed_targets: set[str]


def normalize_mapping_path(value: object) -> str:
    """规范化一级、一级.二级或三级映射路径。"""
    try:
        parts = parse_parameter_path(value)
    except ValueError as error:
        raise ValueError(f"映射路径格式错误：{value}；{error}") from error
    if len(parts) not in {1, 2, 3}:
        raise ValueError(
            "映射路径只允许一级、一级.二级或三级完整路径；"
            f"字段名称中的点号请写成 \\.：{value}"
        )
    return normalize_parameter_path(value)


def mapping_key(path: object) -> str:
    return normalize_mapping_path(path).casefold()


def mapping_level(path: object) -> str:
    """返回用于 Excel 筛选和运行时审计的映射层级标签。"""
    count = len(parse_parameter_path(normalize_mapping_path(path)))
    return {1: "一级", 2: "一级.二级", 3: "完整路径"}[count]


def _status(value: object, legacy_enabled: object = None) -> str:
    text = str(value or "").strip()
    aliases = {
        "pending_review": "pending_review", "enabled": "enabled",
        "disabled": "disabled", "create_field": "create_field", "conflict": "conflict",
        "待审核": "pending_review", "启用": "enabled", "停用": "disabled",
        "新建字段": "create_field", "冲突": "conflict",
    }
    if text:
        status = aliases.get(text.casefold()) or aliases.get(text)
        if not status:
            raise ValueError(f"状态只允许待审核、启用、停用、新建字段或冲突：{text}")
        return status
    if legacy_enabled is None or legacy_enabled == "":
        return "enabled"
    if isinstance(legacy_enabled, bool):
        return "enabled" if legacy_enabled else "disabled"
    return "enabled" if str(legacy_enabled).strip().casefold() in {"true", "1", "yes", "是", "启用"} else "disabled"


def _number(value: object, *, integer: bool = False) -> float | int:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    number = max(0.0, number)
    return int(number) if integer else min(1.0, number)


def _open_workbook(source: bytes | bytearray | Path | str) -> openpyxl.Workbook:
    payload = BytesIO(bytes(source)) if isinstance(source, (bytes, bytearray)) else source
    try:
        return openpyxl.load_workbook(payload, read_only=False, data_only=True)
    except Exception as error:
        raise ValueError(f"无法读取映射 Excel：{error}") from error


def parse_mapping_workbook(source: bytes | bytearray | Path | str) -> ParsedMappingWorkbook:
    workbook = _open_workbook(source)
    try:
        sheet_name = RULE_SHEET if RULE_SHEET in workbook.sheetnames else LEGACY_RULE_SHEET
        if sheet_name not in workbook.sheetnames:
            raise ValueError("映射 Excel 缺少“映射规则”Sheet")
        sheet = workbook[sheet_name]
        headers = [str(cell.value or "").strip() for cell in sheet[1]]
        required = ["分类", "来源完整路径", "目标完整路径", "来源类型"]
        missing = [header for header in required if header not in headers]
        if missing:
            raise ValueError(f"映射规则缺少列：{'、'.join(missing)}")

        metadata: dict[str, str] = {}
        if SYSTEM_SHEET in workbook.sheetnames:
            for key, value, *_ in workbook[SYSTEM_SHEET].iter_rows(min_row=2, values_only=True):
                if key is not None:
                    metadata[str(key).strip()] = str(value or "").strip()

        allowed_targets: set[str] = set()
        if ALLOWED_TARGET_SHEET in workbook.sheetnames:
            for (value, *_) in workbook[ALLOWED_TARGET_SHEET].iter_rows(min_row=2, values_only=True):
                if value is not None and str(value).strip():
                    allowed_targets.add(mapping_key(value))

        rows: list[dict[str, Any]] = []
        for row_number, values in enumerate(sheet.iter_rows(min_row=2, values_only=True), start=2):
            if not any(value is not None and str(value).strip() for value in values):
                continue
            item = dict(zip(headers, values))
            try:
                status = _status(item.get("状态"), item.get("启用映射"))
                source_path = normalize_mapping_path(item.get("来源完整路径"))
                raw_target = str(item.get("目标完整路径") or "").strip()
                if not raw_target and status not in {"pending_review", "disabled", "conflict"}:
                    raise ValueError("启用或新建字段状态必须填写目标完整路径")
                target_path = normalize_mapping_path(raw_target) if raw_target else ""
                if target_path and len(parse_parameter_path(source_path)) != len(parse_parameter_path(target_path)):
                    raise ValueError(
                        "来源路径与目标路径的层级必须一致（一级→一级、一级.二级→一级.二级、三级→三级）"
                    )
                if status == "create_field" and len(parse_parameter_path(target_path)) != 3:
                    raise ValueError("新建字段必须填写三级目标完整路径")
            except ValueError as error:
                raise ValueError(f"映射规则第 {row_number} 行：{error}") from error
            rows.append({
                "category": normalize_category(item.get("分类")),
                "source_path": source_path,
                "source_key": source_path.casefold(),
                "mapping_level": mapping_level(source_path),
                "target_path": target_path,
                "target_key": target_path.casefold(),
                "source_type": str(item.get("来源类型") or "人工上传").strip(),
                "status": status,
                "confidence": _number(item.get("置信度")),
                "reason": str(item.get("映射理由") or ""),
                "first_sku": str(item.get("首次 SKU") or ""),
                "hit_count": _number(item.get("命中次数"), integer=True),
                "created_at": item.get("创建时间"),
                "updated_at": item.get("更新时间"),
                "source_task_id": str(item.get("来源任务 ID") or metadata.get("任务 ID") or ""),
                "source_file": str(item.get("来源文件") or ""),
                "note": str(item.get("备注") or ""),
                "row_number": row_number,
            })

        # 同一来源出现不同可执行目标时，所有候选自动转为冲突。
        enabled_targets: dict[tuple[str, str], set[str]] = {}
        for row in rows:
            if row["status"] in {"enabled", "create_field"}:
                enabled_targets.setdefault(
                    (row["category"].casefold(), row["source_key"]), set()
                ).add(row["target_key"])
        conflicted = {key for key, targets in enabled_targets.items() if len(targets) > 1}
        if conflicted:
            for row in rows:
                if (row["category"].casefold(), row["source_key"]) in conflicted:
                    row["status"] = "conflict"

        # 完全相同的来源/目标只保留最后一行，避免重复写入。
        unique: dict[tuple[str, str, str], dict[str, Any]] = {}
        for row in rows:
            unique[(row["category"].casefold(), row["source_key"], row["target_key"])] = row
        return ParsedMappingWorkbook(list(unique.values()), metadata, allowed_targets)
    finally:
        workbook.close()


def _display_time(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    return value or ""


def build_mapping_workbook(
    rows: Iterable[dict[str, Any]],
    output_path: Path,
    *,
    file_type: str,
    task_id: str = "",
    task_name: str = "",
    allowed_targets: Iterable[str] = (),
    history_rows: Iterable[dict[str, Any]] | None = None,
) -> Path:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = RULE_SHEET
    sheet.append(RULE_HEADERS)
    header_fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for row in rows:
        sheet.append([
            row.get("category", ""), row.get("source_path", ""), mapping_level(row.get("source_path", "")),
            row.get("target_path", ""), row.get("source_type", ""),
            DB_TO_STATUS.get(str(row.get("status", "enabled")), "冲突"),
            row.get("confidence", 0), row.get("reason", ""), row.get("first_sku", ""),
            row.get("hit_count", 0), _display_time(row.get("created_at")),
            _display_time(row.get("updated_at")), row.get("source_task_id", ""),
            row.get("source_file", ""), row.get("note", ""),
        ])
    widths = [18, 44, 14, 44, 14, 12, 12, 36, 18, 12, 22, 22, 38, 30, 30]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[openpyxl.utils.get_column_letter(index)].width = width
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    validation = DataValidation(
        type="list",
        formula1='"待审核,启用,停用,新建字段,冲突"',
        allow_blank=False,
    )
    sheet.add_data_validation(validation)
    validation.add(f"F2:F{max(sheet.max_row, 2) + 1000}")

    system = workbook.create_sheet(SYSTEM_SHEET)
    system.append(["键", "值"])
    system.append(["格式版本", MAPPING_FORMAT_VERSION])
    system.append(["文件类型", file_type])
    system.append(["任务 ID", task_id])
    system.append(["任务名称", task_name])
    system.append(["导出时间", datetime.now().isoformat(timespec="seconds")])
    system.sheet_state = "hidden"

    targets = workbook.create_sheet(ALLOWED_TARGET_SHEET)
    targets.append(["允许目标完整路径"])
    for target in sorted(set(allowed_targets), key=str.casefold):
        targets.append([target])
    targets.sheet_state = "hidden"

    if history_rows is not None:
        history = workbook.create_sheet(HISTORY_SHEET)
        history.append(HISTORY_HEADERS)
        for cell in history[1]:
            cell.fill = header_fill
            cell.font = Font(color="FFFFFF", bold=True)
        for row in history_rows:
            history.append([
                row.get("source_path", ""), row.get("action", ""), row.get("previous", ""),
                row.get("current", ""), row.get("source_task_id", ""),
                row.get("source_file", ""), _display_time(row.get("created_at")),
            ])
        history.freeze_panes = "A2"
        history.auto_filter.ref = history.dimensions
        for index, width in enumerate([44, 16, 50, 50, 38, 30, 22], start=1):
            history.column_dimensions[openpyxl.utils.get_column_letter(index)].width = width

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    workbook.close()
    return output_path
