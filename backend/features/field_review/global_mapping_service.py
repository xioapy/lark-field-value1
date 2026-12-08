"""全局字段映射的导入、导出、版本化与运行时查询。"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from sqlalchemy import func
from sqlalchemy.orm import Session

from schemas.task import (
    FieldMappingCurrent,
    GlobalFieldMapping,
    GlobalFieldMappingHistory,
    GlobalFieldMappingState,
)
from features.review_data.mapping_excel import (
    build_mapping_workbook,
    mapping_level,
    normalize_mapping_path,
    parse_mapping_workbook,
)
from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path


def _state(db: Session) -> GlobalFieldMappingState:
    state = db.query(GlobalFieldMappingState).filter(GlobalFieldMappingState.id == 1).first()
    if state is None:
        state = GlobalFieldMappingState(id=1, version=0, legacy_migrated=False)
        db.add(state)
        db.flush()
    return state


def _mapping_payload(mapping: GlobalFieldMapping) -> dict[str, Any]:
    return {
        "category": mapping.category or "",
        "source_path": mapping.source_path,
        "target_path": mapping.target_path,
        "source_type": mapping.source_type,
        "status": mapping.status,
        "confidence": float(mapping.confidence or 0),
        "reason": mapping.reason or "",
        "first_sku": mapping.first_sku or "",
        "hit_count": int(mapping.hit_count or 0),
        "source_task_id": mapping.source_task_id or "",
        "source_file": mapping.source_file or "",
        "note": mapping.note or "",
    }


def _row_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: row.get(key, "")
        for key in (
            "category", "source_path", "target_path", "source_type", "status", "confidence",
            "reason", "first_sku", "hit_count", "source_task_id", "source_file", "note",
        )
    }


def _history(
    db: Session,
    *,
    mapping: GlobalFieldMapping | None,
    source_path: str,
    source_key: str,
    action: str,
    previous: dict[str, Any] | None,
    current: dict[str, Any] | None,
    source_task_id: str = "",
    source_file: str = "",
) -> None:
    db.add(GlobalFieldMappingHistory(
        mapping_id=mapping.id if mapping else None,
        source_key=source_key,
        source_path=source_path,
        action=action,
        previous_json=json.dumps(previous, ensure_ascii=False) if previous is not None else None,
        current_json=json.dumps(current, ensure_ascii=False) if current is not None else None,
        source_task_id=source_task_id or None,
        source_file=source_file or None,
    ))


def _apply_row(mapping: GlobalFieldMapping, row: dict[str, Any]) -> None:
    for key in (
        "source_key", "target_key", "source_path", "target_path", "category", "source_type",
        "status", "confidence", "reason", "first_sku", "hit_count", "source_task_id",
        "source_file", "note",
    ):
        setattr(mapping, key, row.get(key))


def global_mapping_summary(db: Session) -> dict[str, int]:
    state = _state(db)
    counts = {"enabled": 0, "disabled": 0, "conflict": 0}
    for status, count in db.query(
        GlobalFieldMapping.status,
        func.count(GlobalFieldMapping.id),
    ).group_by(GlobalFieldMapping.status).all():
        if status in counts:
            counts[status] = int(count)
    return {**counts, "version": int(state.version or 0)}


def active_global_targets(db: Session) -> dict[str, str]:
    rows = db.query(GlobalFieldMapping).filter(GlobalFieldMapping.status == "enabled").all()
    grouped: dict[str, list[GlobalFieldMapping]] = defaultdict(list)
    for row in rows:
        grouped[row.source_key].append(row)
    return {
        source_key: values[0].target_path
        for source_key, values in grouped.items()
        if len(values) == 1
    }


def global_mapping_candidates(
    source_path: str,
    active_targets: Mapping[str, str],
) -> list[tuple[str, str, str]]:
    """按完整路径、二级、一级的优先级展开可用全局映射候选。

    返回值依次为：规则来源前缀、展开后的完整目标路径、映射层级。
    数据库中的历史异常规则会被安全跳过，不会影响参数填写流程。
    """
    normalized_source = normalize_mapping_path(source_path)
    source_parts = parse_parameter_path(normalized_source)
    if len(source_parts) != 3:
        return []

    candidates: list[tuple[str, str, str]] = []
    for level in (3, 2, 1):
        source_prefix = serialize_parameter_path(source_parts[:level])
        target_prefix = active_targets.get(source_prefix.casefold())
        if not target_prefix:
            continue
        try:
            normalized_target = normalize_mapping_path(target_prefix)
        except ValueError:
            continue
        target_parts = parse_parameter_path(normalized_target)
        if len(target_parts) != level:
            continue
        expanded_target = serialize_parameter_path([*target_parts, *source_parts[level:]])
        candidates.append((source_prefix, expanded_target, mapping_level(source_prefix)))
    return candidates


def _is_allowed_target_prefix(target_path: str, allowed_target_keys: set[str]) -> bool:
    target_key = target_path.casefold()
    return any(
        allowed == target_key or allowed.startswith(f"{target_key}.")
        for allowed in allowed_target_keys
    )


def _preview(db: Session, rows: list[dict[str, Any]]) -> dict[str, int]:
    current = {
        (item.source_key, item.target_key): item
        for item in db.query(GlobalFieldMapping).all()
    }
    desired = {(row["source_key"], row["target_key"]): row for row in rows}
    created = sum(key not in current for key in desired)
    updated = sum(
        key in current and _mapping_payload(current[key]) != _row_payload(row)
        for key, row in desired.items()
    )
    return {
        "created": created,
        "updated": updated,
        "deleted": sum(key not in desired for key in current),
        "disabled": sum(row["status"] == "disabled" for row in rows),
        "conflicted": sum(row["status"] == "conflict" for row in rows),
        "total": len(rows),
    }


def preview_global_replacement(db: Session, content: bytes) -> dict[str, Any]:
    parsed = parse_mapping_workbook(content)
    if any(row["status"] in {"pending_review", "create_field"} for row in parsed.rows):
        raise ValueError("全局映射不接受待审核或新建字段状态，请先在填写任务中完成审核")
    digest = hashlib.sha256(content).hexdigest()
    return {
        **_preview(db, parsed.rows),
        "file_hash": digest,
        "version": int(_state(db).version or 0),
    }


def replace_global_mappings(
    db: Session,
    content: bytes,
    *,
    expected_hash: str,
    expected_version: int,
    source_file: str,
) -> dict[str, Any]:
    actual_hash = hashlib.sha256(content).hexdigest()
    if actual_hash != expected_hash:
        raise ValueError("上传文件与预检文件不一致，请重新预检")
    parsed = parse_mapping_workbook(content)
    if any(row["status"] in {"pending_review", "create_field"} for row in parsed.rows):
        raise ValueError("全局映射不接受待审核或新建字段状态，请先在填写任务中完成审核")
    state = _state(db)
    if int(state.version or 0) != int(expected_version):
        raise ValueError("全局映射已被其他操作修改，请重新预检")
    next_version = int(expected_version) + 1
    claimed = db.query(GlobalFieldMappingState).filter(
        GlobalFieldMappingState.id == 1,
        GlobalFieldMappingState.version == int(expected_version),
    ).update({
        GlobalFieldMappingState.version: next_version,
        GlobalFieldMappingState.updated_at: datetime.now(),
    }, synchronize_session=False)
    if claimed != 1:
        db.rollback()
        raise ValueError("全局映射已被其他操作修改，请重新预检")
    result = _preview(db, parsed.rows)
    current = {
        (item.source_key, item.target_key): item
        for item in db.query(GlobalFieldMapping).all()
    }
    desired = {(row["source_key"], row["target_key"]): row for row in parsed.rows}
    try:
        for key, mapping in list(current.items()):
            if key in desired:
                continue
            previous = _mapping_payload(mapping)
            _history(
                db, mapping=mapping, source_path=mapping.source_path, source_key=mapping.source_key,
                action="deleted_by_replace", previous=previous, current=None,
                source_file=source_file,
            )
            db.delete(mapping)
        for key, row in desired.items():
            mapping = current.get(key)
            if mapping is None:
                mapping = GlobalFieldMapping()
                _apply_row(mapping, row)
                db.add(mapping)
                db.flush()
                _history(
                    db, mapping=mapping, source_path=row["source_path"], source_key=row["source_key"],
                    action="created_by_replace", previous=None, current=_mapping_payload(mapping),
                    source_task_id=row.get("source_task_id", ""), source_file=source_file,
                )
                continue
            previous = _mapping_payload(mapping)
            desired_payload = _row_payload(row)
            if previous == desired_payload:
                continue
            _apply_row(mapping, row)
            mapping.updated_at = datetime.now()
            _history(
                db, mapping=mapping, source_path=row["source_path"], source_key=row["source_key"],
                action="updated_by_replace", previous=previous, current=_mapping_payload(mapping),
                source_task_id=row.get("source_task_id", ""), source_file=source_file,
            )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {**result, "version": next_version}


def merge_task_audit(
    db: Session,
    content: bytes,
    *,
    task_id: str,
    task_name: str,
    source_file: str,
    fallback_allowed_targets: set[str],
) -> dict[str, Any]:
    parsed = parse_mapping_workbook(content)
    if any(row["status"] in {"pending_review", "create_field"} for row in parsed.rows):
        raise ValueError("请先完成任务映射审核，再合并到全局映射")
    embedded_task_id = parsed.metadata.get("任务 ID", "")
    if embedded_task_id and embedded_task_id != task_id:
        raise ValueError("映射审计表所属任务与当前任务不一致")
    allowed = parsed.allowed_targets or fallback_allowed_targets
    if allowed:
        invalid = [
            row["target_path"]
            for row in parsed.rows
            if not _is_allowed_target_prefix(row["target_path"], allowed)
        ]
        if invalid:
            raise ValueError(f"映射目标不属于当前任务允许字段：{invalid[0]}")

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in parsed.rows:
        row["source_task_id"] = task_id
        if not row.get("source_file"):
            row["source_file"] = source_file
        grouped[row["source_key"]].append(row)

    counts = {"created": 0, "updated": 0, "deleted": 0, "disabled": 0, "conflicted": 0, "skipped": 0}
    state = _state(db)
    changed = False
    try:
        for source_key, rows in grouped.items():
            existing = db.query(GlobalFieldMapping).filter(
                GlobalFieldMapping.source_key == source_key
            ).all()
            has_conflict = any(row["status"] == "conflict" for row in rows)
            enabled = [row for row in rows if row["status"] == "enabled"]
            group_status = "conflict" if has_conflict or len({row["target_key"] for row in enabled}) > 1 else (
                "enabled" if enabled else "disabled"
            )
            desired_by_pair = {(row["source_key"], row["target_key"]): row for row in rows}
            if group_status in {"disabled", "conflict"}:
                for row in rows:
                    row["status"] = group_status
            elif group_status == "enabled":
                for row in rows:
                    if row not in enabled:
                        row["status"] = "disabled"

            for mapping in existing:
                desired = desired_by_pair.get((mapping.source_key, mapping.target_key))
                target_status = desired["status"] if desired else (
                    "conflict" if group_status == "conflict" else "disabled"
                )
                if mapping.status == target_status and desired is None:
                    continue
                previous = _mapping_payload(mapping)
                if desired:
                    _apply_row(mapping, desired)
                else:
                    mapping.status = target_status
                mapping.source_task_id = task_id
                mapping.updated_at = datetime.now()
                current = _mapping_payload(mapping)
                if previous == current:
                    counts["skipped"] += 1
                    continue
                _history(
                    db, mapping=mapping, source_path=mapping.source_path, source_key=source_key,
                    action=f"task_{target_status}", previous=previous, current=current,
                    source_task_id=task_id, source_file=source_file,
                )
                counts["updated"] += 1
                changed = True

            existing_pairs = {(item.source_key, item.target_key) for item in existing}
            for pair, row in desired_by_pair.items():
                if pair in existing_pairs:
                    continue
                mapping = GlobalFieldMapping()
                _apply_row(mapping, row)
                db.add(mapping)
                db.flush()
                _history(
                    db, mapping=mapping, source_path=row["source_path"], source_key=source_key,
                    action=f"task_{row['status']}_created", previous=None,
                    current=_mapping_payload(mapping), source_task_id=task_id, source_file=source_file,
                )
                counts["created"] += 1
                changed = True
            if group_status == "disabled":
                counts["disabled"] += len(rows)
            elif group_status == "conflict":
                counts["conflicted"] += len(rows)
        if changed:
            state.version = int(state.version or 0) + 1
            state.updated_at = datetime.now()
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {**counts, "version": int(state.version or 0), "task_name": task_name}


def export_global_mappings(db: Session, output_path: Path) -> Path:
    mappings = db.query(GlobalFieldMapping).order_by(
        GlobalFieldMapping.source_path, GlobalFieldMapping.target_path
    ).all()
    histories = db.query(GlobalFieldMappingHistory).order_by(
        GlobalFieldMappingHistory.created_at.desc()
    ).all()
    rows = [
        {**_mapping_payload(item), "created_at": item.created_at, "updated_at": item.updated_at}
        for item in mappings
    ]
    history_rows = [{
        "source_path": item.source_path,
        "action": item.action,
        "previous": item.previous_json or "",
        "current": item.current_json or "",
        "source_task_id": item.source_task_id or "",
        "source_file": item.source_file or "",
        "created_at": item.created_at,
    } for item in histories]
    return build_mapping_workbook(
        rows, output_path, file_type="global_mapping", history_rows=history_rows,
    )


def migrate_legacy_global_mappings(db: Session) -> None:
    state = _state(db)
    if state.legacy_migrated:
        return
    legacy = db.query(FieldMappingCurrent).all()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in legacy:
        source_path = serialize_parameter_path([
            item.source_primary, item.source_secondary, item.source_name,
        ])
        target_path = serialize_parameter_path([
            item.target_primary, item.target_secondary, item.target_name,
        ])
        grouped[source_path.casefold()].append({
            "source_key": source_path.casefold(), "target_key": target_path.casefold(),
            "source_path": source_path, "target_path": target_path, "category": item.category,
            "source_type": getattr(item, "mapping_origin", "legacy") or "legacy",
            "status": "enabled" if item.enabled else "disabled",
            "confidence": item.confidence or 0, "reason": item.reason or "",
            "first_sku": item.source_sku or "", "hit_count": 0,
            "source_task_id": item.task_id or "", "source_file": item.source_file or "",
            "note": item.note or "",
        })
    changed = False
    for source_key, rows in grouped.items():
        active_targets = {row["target_key"] for row in rows if row["status"] == "enabled"}
        status = "conflict" if len(active_targets) > 1 else None
        unique: dict[str, dict[str, Any]] = {}
        for row in rows:
            if status:
                row["status"] = status
            unique[row["target_key"]] = row
        for row in unique.values():
            mapping = GlobalFieldMapping()
            _apply_row(mapping, row)
            db.add(mapping)
            db.flush()
            _history(
                db, mapping=mapping, source_path=row["source_path"], source_key=source_key,
                action="legacy_migrated", previous=None, current=_mapping_payload(mapping),
                source_task_id=row.get("source_task_id", ""), source_file=row.get("source_file", ""),
            )
            changed = True
    state.legacy_migrated = True
    if changed:
        state.version = int(state.version or 0) + 1
    db.commit()
