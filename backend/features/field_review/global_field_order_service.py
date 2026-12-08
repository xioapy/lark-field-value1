"""全局字段排序的读写与任务快照。"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from schemas.task import (
    CategoryMappingRule,
    DetailSkuParameter,
    GlobalFieldOrderDraft,
    GlobalFieldOrderItem,
    GlobalFieldOrderState,
    SimilarityGroup,
)
from models.task import Parameter
from features.detail_catalog.detail_path_index_service import effective_category_map
from features.shared.parameter_path import parse_parameter_path
from features.shared.parameter_matcher import normalize_sku, parameter_key
from features.field_review.field_ordering_service import build_order_review, is_new_version, mapped_order_parameters
from features.field_review.similarity_group_service import (
    ACTION_MAP,
    ACTIVE,
    current_mapping_version,
    resolve_parameters,
    runtime_mapping_snapshot,
)


class GlobalFieldOrderVersionConflict(ValueError):
    pass


class GlobalFieldOrderDraftConflict(ValueError):
    pass


def suggest_global_field_order(
    db: Session, *, current_contexts: list[dict[str, Any]] | None = None,
) -> dict[str, object]:
    """读取已去重的最新原始 SKU 目录，只生成建议，不保存全局顺序。"""
    current = global_field_order(db)
    snapshot = runtime_mapping_snapshot(db)
    candidates = {path.casefold(): path for path in current["candidates"]}
    categories = effective_category_map(db)
    raw_by_sku: dict[str, list[Parameter]] = defaultdict(list)
    for row in db.query(DetailSkuParameter).order_by(DetailSkuParameter.sku, DetailSkuParameter.position).all():
        primary, secondary, name = parse_parameter_path(row.source_path)
        raw_by_sku[row.sku].append(Parameter(
            一级=primary, 二级=secondary, 参数名称=name, 参数值=row.parameter_value or "",
        ))
    current_by_sku: dict[str, dict[str, Any]] = {}
    for context in current_contexts or []:
        sku = str(context.get("sku") or "").strip()
        if not sku:
            continue
        current_by_sku[sku] = context
        raw_by_sku[sku] = [
            item if isinstance(item, Parameter) else Parameter.model_validate(item)
            for item in context.get("original_parameters", context.get("parameters") or [])
        ]
    contexts, skipped = [], []
    for sku, raw in raw_by_sku.items():
        try:
            current_context = current_by_sku.get(sku)
            if current_context:
                parameters = [
                    item if isinstance(item, Parameter) else Parameter.model_validate(item)
                    for item in current_context.get("parameters") or []
                ]
            else:
                resolution = resolve_parameters(
                    db, raw, context=sku, snapshot=snapshot, sku=sku,
                    category_scope=categories.get(normalize_sku(sku)),
                )
                if resolution.collisions:
                    raise ValueError("当前映射存在未解决碰撞")
                parameters = mapped_order_parameters(raw, resolution)
            parameters = [
                item for item in parameters if parameter_key(item).casefold() in candidates
            ]
            if parameters:
                contexts.append({
                    "sku": sku,
                    "is_new_version": bool(
                        (current_context or {}).get("is_new_version", is_new_version(raw))
                    ),
                    "parameters": parameters,
                    "original_parameters": raw,
                })
        except ValueError as error:
            skipped.append({"sku": sku, "reason": str(error)})
    review = build_order_review("global-preview", contexts, ordering_mode="task", candidate_paths=list(current["candidates"]))
    return {**current, "selected_paths": review["suggested_paths"], "review": review,
            "source_sku_count": len(contexts), "skipped_skus": skipped,
            "mapping_version": snapshot["version"]}


def _draft(db: Session) -> GlobalFieldOrderDraft | None:
    return db.get(GlobalFieldOrderDraft, 1)


def _json_value(raw: str | None, fallback):
    try:
        value = json.loads(raw or "")
    except (TypeError, json.JSONDecodeError):
        return fallback
    return value


def global_field_order_draft(db: Session) -> dict[str, object]:
    """读取持久化草案；版本变化后仅标记过期，不影响正式排序。"""
    item = _draft(db)
    if item is None:
        return {"status": "none"}
    current = global_field_order(db)
    stale = (
        int(item.base_order_version or 0) != int(current["version"])
        or int(item.mapping_version or 0) != current_mapping_version(db)
    )
    return {
        "status": "stale" if stale and item.status == "ready" else item.status,
        "revision": int(item.revision or 0),
        "base_order_version": int(item.base_order_version or 0),
        "mapping_version": int(item.mapping_version or 0),
        "selected_paths": _json_value(item.selected_paths_json, []),
        "review": _json_value(item.review_json, {}),
        "source_sku_count": int(item.source_sku_count or 0),
        "skipped_skus": _json_value(item.skipped_skus_json, []),
        "trigger_task_id": item.trigger_task_id or "",
        "error": item.error_message or "",
        "created_at": item.created_at.isoformat() if item.created_at else "",
        "updated_at": item.updated_at.isoformat() if item.updated_at else "",
    }


def generate_global_field_order_draft(
    db: Session, *, trigger_task_id: str = "", raise_errors: bool = True,
    current_contexts: list[dict[str, Any]] | None = None,
) -> dict[str, object]:
    """重新计算并持久化草案；正式全局顺序保持不变。"""
    item = _draft(db)
    if item is None:
        item = GlobalFieldOrderDraft(id=1, revision=0)
        db.add(item)
        db.flush()
    item.revision = int(item.revision or 0) + 1
    item.base_order_version = int(global_field_order(db)["version"])
    item.mapping_version = current_mapping_version(db)
    item.trigger_task_id = trigger_task_id or None
    item.updated_at = datetime.now()
    try:
        suggestion = suggest_global_field_order(db, current_contexts=current_contexts)
        item.status = "ready"
        item.selected_paths_json = json.dumps(suggestion["selected_paths"], ensure_ascii=False)
        item.review_json = json.dumps(suggestion["review"], ensure_ascii=False)
        item.source_sku_count = int(suggestion["source_sku_count"])
        item.skipped_skus_json = json.dumps(suggestion["skipped_skus"], ensure_ascii=False)
        item.mapping_version = int(suggestion["mapping_version"])
        item.error_message = None
        db.commit()
        return {**suggestion, "draft": global_field_order_draft(db)}
    except Exception as error:
        db.rollback()
        item = _draft(db)
        if item is None:
            item = GlobalFieldOrderDraft(id=1, revision=0)
            db.add(item)
        item.revision = int(item.revision or 0) + 1
        item.status = "failed"
        item.base_order_version = int(global_field_order(db)["version"])
        item.mapping_version = current_mapping_version(db)
        item.trigger_task_id = trigger_task_id or None
        item.error_message = str(error)
        item.updated_at = datetime.now()
        db.commit()
        if raise_errors:
            raise
        return global_field_order_draft(db)


def has_unsaved_global_fields(db: Session) -> bool:
    """仅新增的启用标准字段会触发自动重算。"""
    saved = {
        str(item.path_key)
        for item in db.query(GlobalFieldOrderItem).all()
    }
    return any(path.casefold() not in saved for path in _candidates(db))


def refresh_global_field_order_draft_if_needed(
    db: Session, *, trigger_task_id: str = "",
) -> dict[str, object]:
    """任务完成后的安全入口；计算失败只记录草案，不反向污染任务状态。"""
    if not has_unsaved_global_fields(db):
        return global_field_order_draft(db)
    return generate_global_field_order_draft(
        db, trigger_task_id=trigger_task_id, raise_errors=False,
    )


def _state(db: Session) -> GlobalFieldOrderState:
    state = db.get(GlobalFieldOrderState, 1)
    if state is None:
        state = GlobalFieldOrderState(id=1, version=0)
        db.add(state)
        db.flush()
    return state


def _candidates(db: Session) -> list[str]:
    paths = [
        str(item.target_path)
        for item in db.query(SimilarityGroup).filter(
            SimilarityGroup.status == ACTIVE,
            SimilarityGroup.action == ACTION_MAP,
        ).all()
    ]
    paths.extend(
        str(item.target_path)
        for item in db.query(CategoryMappingRule).filter(
            CategoryMappingRule.status == ACTIVE,
            CategoryMappingRule.mode == "override",
            CategoryMappingRule.action == ACTION_MAP,
            CategoryMappingRule.target_path.isnot(None),
        ).all()
    )
    unique = {path.casefold(): path for path in paths if path.strip()}
    return sorted(unique.values(), key=str.casefold)


def global_field_order(db: Session) -> dict[str, object]:
    state = _state(db)
    candidates = _candidates(db)
    candidate_by_key = {path.casefold(): path for path in candidates}
    selected_paths = [
        candidate_by_key[item.path_key]
        for item in db.query(GlobalFieldOrderItem).order_by(GlobalFieldOrderItem.position).all()
        if item.path_key in candidate_by_key
    ]
    # 全局排序默认包含全部标准字段；新字段按稳定字典序追加，等待人工拖拽微调。
    selected_keys = {path.casefold() for path in selected_paths}
    selected_paths.extend(path for path in candidates if path.casefold() not in selected_keys)
    return {
        "version": int(state.version or 0),
        "selected_paths": selected_paths,
        "candidates": candidates,
    }


def replace_global_field_order(
    db: Session, *, expected_version: int, selected_paths: list[str],
    draft_revision: int | None = None,
) -> dict[str, object]:
    normalized = [str(path).strip() for path in selected_paths]
    if not all(normalized) or len({path.casefold() for path in normalized}) != len(normalized):
        raise ValueError("全局字段排序必须是无重复的完整字段路径")
    current = global_field_order(db)
    if int(current["version"]) != int(expected_version):
        raise GlobalFieldOrderVersionConflict("全局字段排序已更新，请刷新后重试")
    draft = _draft(db) if draft_revision is not None else None
    if draft_revision is not None and (
        draft is None
        or draft.status != "ready"
        or int(draft.revision or 0) != int(draft_revision)
        or int(draft.base_order_version or 0) != int(expected_version)
        or int(draft.mapping_version or 0) != current_mapping_version(db)
    ):
        raise GlobalFieldOrderDraftConflict("排序草案已过期，请重新生成后再保存")
    candidate_by_key = {path.casefold(): path for path in current["candidates"]}
    invalid = [path for path in normalized if path.casefold() not in candidate_by_key]
    if invalid:
        raise ValueError(f"字段不在当前启用的全局映射中：{invalid[0]}")
    desired = [candidate_by_key[path.casefold()] for path in normalized]
    if {path.casefold() for path in desired} != set(candidate_by_key):
        raise ValueError("全局排序必须包含全部启用的全局字段")
    existing = [item.path for item in db.query(GlobalFieldOrderItem).order_by(GlobalFieldOrderItem.position).all()]
    order_changed = [path.casefold() for path in existing] != [path.casefold() for path in desired]
    if order_changed:
        db.query(GlobalFieldOrderItem).delete()
        for position, path in enumerate(desired):
            db.add(GlobalFieldOrderItem(path=path, path_key=path.casefold(), position=position))
        state = _state(db)
        state.version = int(state.version or 0) + 1
        state.updated_at = datetime.now()
    if draft is not None:
        db.delete(draft)
    if order_changed or draft is not None:
        db.commit()
    return global_field_order(db)
