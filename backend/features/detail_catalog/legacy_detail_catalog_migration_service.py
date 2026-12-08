"""一次性迁移已审核的旧详情页目录，并把映射分歧留给人工按品类确认。"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from config import settings
from models.task import Parameter
from schemas.task import (
    DetailCatalogMigrationConflict,
    DetailSkuParameter,
    SimilarityGroup,
    SimilarityGroupMember,
    Task,
)
from features.detail_catalog.detail_path_index_service import invalidate_path_index, schedule_path_index_rebuild
from features.shared.parameter_matcher import normalize_sku, parameter_key


MIGRATION_KEY = "legacy-detail-catalog-20260902"
V5_CATEGORIES = (
    ("bdc01074-3b93-4ac0-a56f-d04ec045fa6d", "综合光端机", "E1倒换设备"),
    ("36bb19c2-6483-4efb-b41e-f2daf219b925", "综合光端机", "E1倒换设备"),
    ("958577b6-5a1a-45fb-ab7a-b62422d51ee7", "综合光端机", "E1协议转换器"),
    ("2ea0a808-3d7c-430b-80de-854aeb8b7c53", "综合光端机", "E1协议转换器"),
    ("ad876359-d2ca-45a6-8b45-106e22eef37f", "综合光端机", "PCM复用设备"),
)
PDH_TASK_ID = "a13acfc6-589c-4553-b235-d72fc57cd0ed"
PDH_CATEGORY = ("综合光端机", "PDH光端机")
PDH_BASELINE_SKU = "100271176399"


def _mapping_lookup(db: Session) -> dict[str, tuple[str, str]]:
    return {
        source_key: (action or "map", target_path)
        for source_key, action, target_path in db.query(
            SimilarityGroupMember.source_key,
            SimilarityGroup.action,
            SimilarityGroup.target_path,
        ).join(
            SimilarityGroup,
            SimilarityGroup.id == SimilarityGroupMember.group_id,
        ).filter(
            SimilarityGroupMember.status == "active",
            SimilarityGroup.status == "active",
        ).all()
    }


def _completed_at(db: Session, task_id: str, source: Path, payload: dict[str, Any]) -> datetime:
    task = db.get(Task, task_id)
    if task and task.completed_at:
        return task.completed_at
    value = payload.get("completed_at")
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.fromtimestamp(source.stat().st_mtime)


def _row_payload(
    *, sku: str, position: int, source_path: str, value: str,
    task_id: str, table_name: str, source_file: str, completed_at: datetime,
) -> dict[str, Any]:
    return {
        "sku": sku,
        "position": position,
        "source_path": source_path,
        "parameter_value": value,
        "source_task_id": task_id,
        "source_table_name": table_name,
        "source_file": source_file,
        "source_completed_at": completed_at.isoformat(),
    }


def _add_parameter_row(db: Session, payload: dict[str, Any], *, override: str | None = None) -> bool:
    exists = db.query(DetailSkuParameter.id).filter(
        DetailSkuParameter.sku == payload["sku"],
        DetailSkuParameter.position == payload["position"],
    ).first()
    if exists:
        return False
    db.add(DetailSkuParameter(
        sku=payload["sku"],
        position=int(payload["position"]),
        source_path=payload["source_path"],
        parameter_value=payload["parameter_value"],
        source_task_id=payload["source_task_id"],
        source_table_name=payload["source_table_name"],
        source_file=payload["source_file"],
        standard_path_override=override,
        source_completed_at=datetime.fromisoformat(payload["source_completed_at"]),
    ))
    return True


def _load_v5_source(
    db: Session,
    *, task_id: str, major: str, minor: str, mapping: dict[str, tuple[str, str]],
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], dict[str, Any]], int]:
    source = settings.TASKS_DIR / f"{task_id}_mapping_review_v5.json"
    if not source.is_file():
        raise ValueError(f"找不到历史任务产物：{source.name}")
    payload = json.loads(source.read_text(encoding="utf-8"))
    if payload.get("status") != "completed":
        raise ValueError(f"历史任务尚未完成：{task_id}")
    completed_at = _completed_at(db, task_id, source, payload)
    decisions = {
        str(item.get("source_path") or "").casefold(): item
        for item in payload.get("decisions") or []
        if item.get("source_path")
    }
    safe: list[dict[str, Any]] = []
    conflicts: dict[tuple[str, str], dict[str, Any]] = {}
    skipped = 0
    for context in payload.get("contexts") or []:
        if str(context.get("table_name") or "").strip() != minor:
            continue
        sku = normalize_sku(context.get("sku"))
        if not sku:
            continue
        for position, raw in enumerate(context.get("parameters") or [], start=1):
            try:
                parameter = Parameter.model_validate(raw)
            except (TypeError, ValueError):
                skipped += 1
                continue
            source_path = parameter_key(parameter)
            decision = decisions.get(source_path.casefold())
            current = mapping.get(source_path.casefold())
            item = _row_payload(
                sku=sku,
                position=position,
                source_path=source_path,
                value=str(parameter.参数值 or ""),
                task_id=task_id,
                table_name=minor,
                source_file=str(context.get("source_file") or ""),
                completed_at=completed_at,
            )
            if decision and decision.get("action") != "map":
                skipped += 1
            elif decision and decision.get("target_path") and current != ("map", decision["target_path"]):
                key = (minor, source_path)
                conflict = conflicts.setdefault(key, {
                    "major": major,
                    "minor": minor,
                    "source_path": source_path,
                    "legacy_target_path": str(decision["target_path"]),
                    "current_action": current[0] if current else "",
                    "current_target_path": current[1] if current else "",
                    "affected": [],
                })
                conflict["affected"].append(item)
            elif current and current[0] == "map":
                safe.append(item)
            else:
                skipped += 1
    return safe, conflicts, skipped


def _load_pdh_source(
    *, result_path: Path, mapping: dict[str, tuple[str, str]],
) -> tuple[list[dict[str, Any]], int]:
    if not result_path.is_file():
        raise ValueError(f"找不到 PDH 历史结果：{result_path}")
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    completed_at = datetime.fromtimestamp(result_path.stat().st_mtime)
    safe: list[dict[str, Any]] = []
    skipped = 0
    for position, raw in enumerate(payload.get("parameters") or [], start=1):
        try:
            parameter = Parameter.model_validate(raw)
        except (TypeError, ValueError):
            skipped += 1
            continue
        source_path = parameter_key(parameter)
        current = mapping.get(source_path.casefold())
        if not current or current[0] != "map":
            skipped += 1
            continue
        safe.append(_row_payload(
            sku=PDH_BASELINE_SKU,
            position=position,
            source_path=source_path,
            value=str(parameter.参数值 or ""),
            task_id=PDH_TASK_ID,
            table_name=PDH_CATEGORY[1],
            source_file=str(result_path),
            completed_at=completed_at,
        ))
    return safe, skipped


def migrate_requested_legacy_catalogs(db: Session, *, pdh_result_path: Path) -> dict[str, Any]:
    """迁移用户指定的四个品类；已有 SKU 不覆盖，分歧字段留待确认。"""
    mapping = _mapping_lookup(db)
    safe_rows: list[dict[str, Any]] = []
    conflicts: dict[tuple[str, str], dict[str, Any]] = {}
    skipped = 0
    for task_id, major, minor in V5_CATEGORIES:
        rows, pending, source_skipped = _load_v5_source(
            db, task_id=task_id, major=major, minor=minor, mapping=mapping,
        )
        safe_rows.extend(rows)
        skipped += source_skipped
        for key, conflict in pending.items():
            target = conflicts.setdefault(key, {**conflict, "affected": []})
            target["affected"].extend(conflict["affected"])
    pdh_rows, pdh_skipped = _load_pdh_source(result_path=pdh_result_path, mapping=mapping)
    safe_rows.extend(pdh_rows)
    skipped += pdh_skipped

    requested_skus = {row["sku"] for row in safe_rows}
    requested_skus.update(
        entry["sku"] for conflict in conflicts.values() for entry in conflict["affected"]
    )
    existing_skus = {
        sku for (sku,) in db.query(DetailSkuParameter.sku).filter(
            DetailSkuParameter.sku.in_(requested_skus)
        ).distinct().all()
    } if requested_skus else set()
    inserted = 0
    touched_categories: set[tuple[str, str]] = set()
    for row in safe_rows:
        if row["sku"] in existing_skus:
            continue
        if _add_parameter_row(db, row):
            inserted += 1
            category = PDH_CATEGORY if row["source_task_id"] == PDH_TASK_ID else (
                "综合光端机", row["source_table_name"],
            )
            touched_categories.add(category)

    pending_fields = 0
    for conflict in conflicts.values():
        affected = [row for row in conflict["affected"] if row["sku"] not in existing_skus]
        if not affected:
            continue
        row = db.query(DetailCatalogMigrationConflict).filter(
            DetailCatalogMigrationConflict.migration_key == MIGRATION_KEY,
            DetailCatalogMigrationConflict.major_category == conflict["major"],
            DetailCatalogMigrationConflict.minor_category == conflict["minor"],
            DetailCatalogMigrationConflict.source_path == conflict["source_path"],
        ).first()
        if row is None:
            row = DetailCatalogMigrationConflict(
                migration_key=MIGRATION_KEY,
                major_category=conflict["major"],
                minor_category=conflict["minor"],
                source_path=conflict["source_path"],
                legacy_target_path=conflict["legacy_target_path"],
                current_action=conflict["current_action"] or None,
                current_target_path=conflict["current_target_path"] or None,
                affected_rows_json=json.dumps(affected, ensure_ascii=False),
            )
            db.add(row)
            pending_fields += 1
        elif row.status == "pending":
            row.affected_rows_json = json.dumps(affected, ensure_ascii=False)
            pending_fields += 1
    db.flush()
    if touched_categories:
        invalidate_path_index(db, categories=touched_categories)
    db.commit()
    if touched_categories:
        schedule_path_index_rebuild()
    return {
        "inserted_parameters": inserted,
        "skipped_existing_skus": len(existing_skus),
        "skipped_unmapped_or_excluded_fields": skipped,
        "pending_conflict_fields": pending_fields,
    }


def list_legacy_migration_conflicts(db: Session) -> dict[str, Any]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    rows = db.query(DetailCatalogMigrationConflict).filter(
        DetailCatalogMigrationConflict.migration_key == MIGRATION_KEY,
        DetailCatalogMigrationConflict.status == "pending",
    ).order_by(
        DetailCatalogMigrationConflict.major_category,
        DetailCatalogMigrationConflict.minor_category,
        DetailCatalogMigrationConflict.source_path,
    ).all()
    for row in rows:
        key = (row.major_category, row.minor_category)
        group = groups.setdefault(key, {
            "major": row.major_category,
            "minor": row.minor_category,
            "items": [],
        })
        try:
            affected = json.loads(row.affected_rows_json or "[]")
        except (TypeError, json.JSONDecodeError):
            affected = []
        group["items"].append({
            "id": row.id,
            "source_path": row.source_path,
            "legacy_target_path": row.legacy_target_path or "",
            "current_action": row.current_action or "",
            "current_target_path": row.current_target_path or "",
            "sku_count": len({str(item.get("sku") or "") for item in affected}),
            "field_count": len(affected),
        })
    return {
        "items": list(groups.values()),
        "pending_categories": len(groups),
        "pending_fields": len(rows),
    }


def resolve_legacy_migration_conflict(
    db: Session, *, conflict_id: str, decision: str,
) -> dict[str, Any]:
    if decision not in {"current", "legacy", "skip"}:
        raise ValueError("处理方式必须为 current、legacy 或 skip")
    conflict = db.get(DetailCatalogMigrationConflict, conflict_id)
    if not conflict or conflict.migration_key != MIGRATION_KEY:
        raise ValueError("迁移冲突不存在")
    if conflict.status != "pending":
        raise ValueError("该迁移冲突已处理")
    if decision == "current" and (
        conflict.current_action != "map" or not conflict.current_target_path
    ):
        raise ValueError("当前没有可采用的标准映射，请先在映射工作台处理")
    if decision == "legacy" and not conflict.legacy_target_path:
        raise ValueError("历史产物没有可采用的标准路径")
    try:
        affected = json.loads(conflict.affected_rows_json or "[]")
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("迁移冲突数据损坏") from error
    inserted = 0
    override = conflict.legacy_target_path if decision == "legacy" else None
    if decision != "skip":
        for payload in affected:
            if _add_parameter_row(db, payload, override=override):
                inserted += 1
    conflict.status = decision
    conflict.resolved_at = datetime.now()
    invalidate_path_index(db, categories={(conflict.major_category, conflict.minor_category)})
    db.commit()
    schedule_path_index_rebuild()
    return {"inserted_parameters": inserted, **list_legacy_migration_conflicts(db)}
