"""任务级 V5 映射审核草稿和原子提交。"""

from __future__ import annotations

import json
import hashlib
import os
import subprocess
import uuid
import logging
import re
from collections import OrderedDict, defaultdict
from copy import deepcopy
from functools import wraps, lru_cache
from threading import RLock
from time import perf_counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import openpyxl
from sqlalchemy import and_, or_, event
from sqlalchemy.orm import Session, joinedload

from config import settings
from models.task import Parameter
from features.field_review.mapping_policy import load_mapping_review_defaults
from features.field_review.category_group_rules import apply_group_snapshot, group_baseline, inherited_group_order
from schemas.task import CategoryMappingRule, DetailSkuCategory, SimilarityGroup, SimilarityGroupMember, Task, TaskConfigSnapshot
from features.detail_catalog.detail_path_index_service import (
    effective_category_map,
    invalidate_path_index,
    schedule_path_index_rebuild,
)
from features.shared.parameter_matcher import normalize_parameter_key, normalize_sku, parameter_key
from features.parameter_extraction.parameter_normalizer import normalize_parameter_hierarchy
from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path
from features.field_review.value_split_service import split_parameters
from features.field_review.similarity_group_service import (
    ACTION_DELETE,
    ACTION_MAP,
    apply_value_overrides,
    value_override_key,
    MappingResolution,
    MappingVersionConflict,
    capture_first_category_rule_samples,
    capture_first_parameter_samples,
    commit_changes,
    current_mapping_version,
    group_detail,
    normalize_full_path,
    path_similarity,
    resolve_parameters,
    runtime_mapping_snapshot,
    suggest_groups,
)


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
TEXT_FIELD_TYPES = {"1", "text", "single_line_text", "multiline_text"}
_review_locks: dict[str, Any] = defaultdict(RLock)
_suggestion_cache_lock = RLock()
_suggestion_cache: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
_SUGGESTION_CACHE_LIMIT = 256
_SUGGESTION_CACHE_TTL_SECONDS = 600


def _cached_formal_recommendation(db: Session, key: tuple[Any, ...], calculate):
    """正式规则按数据库和映射版本复用；草稿组仍按当前请求计算。"""
    bind = db.get_bind()
    database = str(bind.url.database or "") if bind is not None else ""
    if not database or database == ":memory:" or db.new or db.dirty or db.deleted:
        return calculate()
    cache_key = (str(bind.url), current_mapping_version(db), *key)
    with _suggestion_cache_lock:
        if cache_key in _suggestion_cache:
            cached_at, cached_value = _suggestion_cache[cache_key]
            if perf_counter() - cached_at < _SUGGESTION_CACHE_TTL_SECONDS:
                _suggestion_cache.move_to_end(cache_key)
                return deepcopy(cached_value)
            del _suggestion_cache[cache_key]
    result = calculate()
    with _suggestion_cache_lock:
        _suggestion_cache[cache_key] = (perf_counter(), deepcopy(result))
        _suggestion_cache.move_to_end(cache_key)
        while len(_suggestion_cache) > _SUGGESTION_CACHE_LIMIT:
            _suggestion_cache.popitem(last=False)
    return result


def _serialized_review(function):
    """同一任务的保存、重算和提交串行，避免旧请求覆盖新基线。"""
    @wraps(function)
    def locked(*args, **kwargs):
        task_id = kwargs.get("task_id")
        if task_id is None:
            task_id = args[0] if isinstance(args[0], str) else args[1]
        with _review_locks[str(task_id)]:
            return function(*args, **kwargs)
    return locked


def _draft_with_defaults(draft: dict[str, Any] | None) -> dict[str, Any]:
    raw = draft if isinstance(draft, dict) else {}
    assignments = dict(raw.get("assignments") or {})
    if not (
        raw.get("inherit_global_mapping", False)
        or raw.get("inherit_persistent_mapping", True)
    ):
        assignments = {
            key: value for key, value in assignments.items()
            if not isinstance(value, dict) or value.get("action") != "inherit"
        }
    return {
        "assignments": assignments,
        "priorities": dict(raw.get("priorities") or {}),
        "field_actions": dict(raw.get("field_actions") or {}),
        "path_corrections": dict(raw.get("path_corrections") or {}),
        "value_splits": dict(raw.get("value_splits") or {}),
        "value_overrides": dict(raw.get("value_overrides") or {}),
        "pre_replace": dict(raw["pre_replace"]) if isinstance(raw.get("pre_replace"), dict) else None,
        "inherit_global_mapping": raw.get("inherit_global_mapping", False),
        "inherit_persistent_mapping": raw.get("inherit_persistent_mapping", True),
        "apply_major_rules": raw.get("apply_major_rules", True),
        "apply_category_rules": raw.get("apply_category_rules", True),
        "apply_group_rules": raw.get("apply_group_rules", False),
        "default_mapping_scope": (
            "category" if raw.get("default_mapping_scope") == "category" else "global"
        ),
    }


def _inherits_base(draft: dict[str, Any]) -> bool:
    return bool(
        draft.get("inherit_global_mapping", False)
        or draft.get("inherit_persistent_mapping", True)
    )


def _task_mapping_snapshot(db: Session, draft: dict[str, Any], *, base_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    snapshot = deepcopy(base_snapshot) if base_snapshot is not None else runtime_mapping_snapshot(db)
    snapshot["members"] = [
        member for member in snapshot["members"]
        if (
            member.get("is_persistent", False) and draft.get("inherit_persistent_mapping", True)
        ) or (
            not member.get("is_persistent", False) and draft.get("inherit_global_mapping", False)
        )
    ]
    snapshot["category_rules"] = [
        rule for rule in snapshot.get("category_rules") or []
        if (
            rule.get("scope_level", "minor") == "major" and draft.get("apply_major_rules", True)
        ) or (
            rule.get("scope_level", "minor") == "minor" and draft.get("apply_category_rules", True)
        )
    ]
    if draft.get("apply_group_rules", False):
        apply_group_snapshot(db, snapshot)
    return snapshot


def _review_group_orders(db, payload, snapshot):
    by_scope = defaultdict(list)
    for context in payload.get("contexts") or []:
        scope = mapping_category_scope(db, context)
        if scope:
            resolution = resolve_parameters(db, context.get("parameters") or [], snapshot=snapshot,
                                            category_scope=scope, sku=value_override_key(context))
            by_scope[scope].extend(parameter_key(item) for item in resolution.parameters)
    return [dict(inherited_group_order(db, *scope, list(dict.fromkeys(paths))), major=scope[0], minor=scope[1])
            for scope, paths in sorted(by_scope.items())]


def _path_items_by_key(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in payload.get("new_paths") or []:
        source = str(item.get("source_path") or "").strip()
        if source:
            result[str(item.get("assignment_key") or source).casefold()] = item
            result.setdefault(source.casefold(), item)
    return result


def mapping_category_scope(db: Session, context: dict[str, Any]) -> tuple[str, str] | None:
    major = str(context.get("major_category") or "").strip()
    minor = str(context.get("minor_category") or "").strip()
    if major and minor:
        return major, minor
    categories = effective_category_map(db)
    sku = normalize_sku(context.get("sku"))
    if sku and (scope := categories.get(sku)):
        return scope
    minor = str(context.get("table_name") or context.get("category") or "").strip()
    matches = {scope for scope in categories.values() if scope[1].casefold() == minor.casefold()}
    return matches.pop() if len(matches) == 1 else None


def _scoped_assignment_key(scope: tuple[str, str], source_path: str) -> str:
    return f"category:{scope[0]}\x1f{scope[1]}\x1f{source_path.casefold()}"


def _category_rule_group_id(rule: dict[str, Any]) -> str:
    target_key = str(rule.get("target_key") or "")
    if rule.get("scope_level") == "major":
        return f"major:{rule['major_category']}:{target_key}"
    return f"category:{rule['major_category']}:{rule['minor_category']}:{target_key}"


def _assignment_category_scope(
    assignment: dict[str, Any], path_item: dict[str, Any],
) -> tuple[str, str] | None:
    """解析草稿动作的写入范围，并兼容作用域原先固定在审核项上的草稿。"""
    mapping_scope = str(assignment.get("mapping_scope") or "").strip()
    if mapping_scope not in {"", "persistent", "global", "major", "category"}:
        raise ValueError("映射写入范围无效")
    if (path_item.get("major_rule_hit") and mapping_scope in {"persistent", "global"}
            and assignment.get("action") in {ACTION_MAP, ACTION_DELETE}):
        raise ValueError("此字段命中大类规则，请选择大类或小类草稿后审核")
    if mapping_scope in {"persistent", "global"}:
        return None
    scope_data = assignment.get("category_scope") or path_item.get("category_scope") or {}
    scope = (
        str(scope_data.get("major") or "").strip(),
        str(scope_data.get("minor") or "").strip(),
    )
    if mapping_scope == "major" and not scope[0]:
        raise ValueError("大类映射必须选择明确的大类")
    if mapping_scope == "category" and not all(scope):
        raise ValueError("小类映射必须选择明确的大类和小类")
    if mapping_scope in {"major", "category"}:
        allowed = {
            (str(item.get("major") or ""), str(item.get("minor") or ""))
            for item in path_item.get("available_category_scopes") or []
        }
        fixed_scope = _path_category_scope(path_item)
        if fixed_scope:
            allowed.add(fixed_scope)
        if mapping_scope == "major":
            if scope[0] not in {item[0] for item in allowed}:
                raise ValueError(f"所选大类不属于当前原路径：{scope[0]}")
            return scope[0], ""
        if scope not in allowed:
            raise ValueError(f"所选小类不属于当前原路径：{scope[0]} / {scope[1]}")
    return scope if all(scope) else None


def _path_category_scope(path_item: dict[str, Any]) -> tuple[str, str] | None:
    scope_data = path_item.get("category_scope") or {}
    scope = (
        str(scope_data.get("major") or "").strip(),
        str(scope_data.get("minor") or "").strip(),
    )
    return scope if all(scope) else None


def _category_rule_for_scope(
    db: Session, scope: tuple[str, str], source_path: str,
) -> CategoryMappingRule | None:
    return db.query(CategoryMappingRule).filter(
        CategoryMappingRule.major_category == scope[0],
        CategoryMappingRule.minor_category == scope[1],
        CategoryMappingRule.source_key == source_path.casefold(),
    ).first()


def _category_rule_baseline_key(scope, source_path):
    return json.dumps([*scope, source_path.casefold()], ensure_ascii=False)


def _capture_category_rule_baselines(db, payload):
    draft = _draft_with_defaults(payload.get("draft"))
    corrections = _normalized_corrections(payload, draft)
    items = []
    for item in payload.get("new_paths") or []:
        source = str(item["source_path"])
        assignment = draft["assignments"].get(str(item.get("assignment_key") or source)) or {}
        scopes = {(str(scope.get("major") or ""), str(scope.get("minor") or ""))
                  for scope in item.get("available_category_scopes") or []}
        scopes.update(filter(None, [_path_category_scope(item), _assignment_category_scope(assignment, item)]))
        scopes = {scope for scope in scopes if scope[0]}
        scopes.update((major, "") for major, _ in list(scopes))
        items.append((item, _effective_source_path(source, corrections), scopes))
    majors = {major for _, _, scopes in items for major, _ in scopes}
    rules = {(rule.major_category, rule.minor_category, rule.source_key): rule
             for rule in db.query(CategoryMappingRule).filter(CategoryMappingRule.major_category.in_(majors)).all()} if majors else {}
    for item, source, scopes in items:
        item["category_rule_baselines"] = {}
        for scope in scopes:
            rule = rules.get((*scope, source.casefold()))
            item["category_rule_baselines"][_category_rule_baseline_key(scope, source)] = {
                "id": rule.id if rule else "",
                "updated_at": rule.updated_at.isoformat() if rule and rule.updated_at else "",
            }


def _save_category_rule(
    db: Session,
    *,
    path_item: dict[str, Any],
    scope: tuple[str, str],
    source_path: str,
    target_path: str,
    action: str,
    mode: str,
    task_id: str,
    assignment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rule = _category_rule_for_scope(db, scope, source_path)
    baseline = "existing_minor_rule" if path_item.get("major_rule_hit") and scope[1] else "existing_category_rule"
    expected_rule_id = str(path_item.get(f"{baseline}_id") or "")
    expected_updated_at = str(path_item.get(f"{baseline}_updated_at") or "")
    if isinstance(path_item.get("category_rule_baselines"), dict):
        expected = path_item["category_rule_baselines"].get(_category_rule_baseline_key(scope, source_path)) or {}
        expected_rule_id = str(expected.get("id") or "")
        expected_updated_at = str(expected.get("updated_at") or "")
    actual_updated_at = rule.updated_at.isoformat() if rule and rule.updated_at else ""
    if (rule.id if rule else "", actual_updated_at) != (expected_rule_id, expected_updated_at):
        raise MappingVersionConflict(
            f"{scope[0]} / {scope[1]} 的映射已被其他审核更新，请重新基线化"
        )
    scoped_occurrences = [
        item for item in path_item.get("occurrences") or []
        if (
            str(item.get("major_category") or "").strip(),
            str(item.get("minor_category") or item.get("category") or "").strip(),
        ) == scope
    ]
    occurrence = next(iter(scoped_occurrences), next(iter(path_item.get("occurrences") or []), {}))
    provenance = assignment or {}
    return {"operation": "set_category_rule", "major": scope[0], "minor": scope[1],
            "scope_level": "minor" if scope[1] else "major", "origin": "manual",
            "source_path": source_path, "target_path": target_path, "action": action, "mode": mode,
            "priority": (assignment or {}).get("group_priority") if (assignment or {}).get("group_sources")
                else rule.priority if rule and rule.target_key == target_path.casefold() and rule.mode == mode else None,
            "first_sku": str(provenance.get("first_sku") or occurrence.get("sku") or ""),
            "hit_count": len(scoped_occurrences) or (1 if occurrence else 0),
            "source_file": str(
                provenance.get("source_file")
                or occurrence.get("image_path")
                or occurrence.get("original_path")
                or occurrence.get("source_file")
                or ""
            ),
            "first_parameter_value": str(
                provenance.get("first_parameter_value")
                or occurrence.get("parameter_value")
                or ""
            )}


def _normalized_corrections(
    payload: dict[str, Any], draft: dict[str, Any],
) -> dict[str, str]:
    known = _path_items_by_key(payload)
    result: dict[str, str] = {}
    for raw_source, raw_target in (draft.get("path_corrections") or {}).items():
        source_item = known.get(str(raw_source or "").casefold())
        if source_item is None:
            raise ValueError(f"待纠正原路径不在当前审核任务中：{raw_source}")
        source = str(source_item["source_path"])
        target = normalize_full_path(raw_target)
        if source.casefold() != target.casefold():
            result[source.casefold()] = target
    return result


def _effective_source_path(
    source_path: str, corrections: dict[str, str],
) -> str:
    return corrections.get(source_path.casefold(), normalize_full_path(source_path))


def _validate_corrected_context_values(
    payload: dict[str, Any], corrections: dict[str, str],
) -> None:
    for context in payload.get("contexts") or []:
        values_by_path: dict[str, set[str]] = {}
        display_by_path: dict[str, str] = {}
        parameters = apply_value_overrides(context.get("parameters") or [], (payload.get("draft") or {}).get("value_overrides") or {}, value_override_key(context))
        for raw in split_parameters(parameters, (payload.get("draft") or {}).get("value_splits") or {}):
            parameter = raw if isinstance(raw, Parameter) else Parameter.model_validate(raw)
            original = normalize_full_path(parameter_key(parameter))
            assignment = ((payload.get("draft") or {}).get("assignments") or {}).get(original) or {}
            if assignment.get("action") == "discard":
                continue
            effective = corrections.get(original.casefold(), original)
            values_by_path.setdefault(effective.casefold(), set()).add(str(parameter.参数值))
            display_by_path[effective.casefold()] = effective
        conflict = next(
            ((display_by_path[key], values) for key, values in values_by_path.items() if len(values) > 1),
            None,
        )
        if conflict:
            label = " / ".join(filter(None, [
                str(context.get("table_name") or context.get("category") or ""),
                str(context.get("sku") or ""),
            ]))
            raise ValueError(
                f"{label}：纠正后路径 {conflict[0]} 存在不同参数值："
                + " | ".join(sorted(conflict[1]))
            )


def _pre_replace_options(
    db: Session, path_items: list[dict[str, Any]],
) -> dict[str, list[str]]:
    sources = [
        parse_parameter_path(normalize_full_path(item.get("source_path")))
        for item in path_items
    ]
    targets = [
        parse_parameter_path(normalize_full_path(row[0]))
        for row in db.query(SimilarityGroup.target_path).filter(
            SimilarityGroup.status == "active"
        ).all()
    ]
    return {
        "source_level1": sorted({parts[0] for parts in sources}),
        "source_level2": sorted({parts[1] for parts in sources}),
        "source_level1_level2": sorted({serialize_parameter_path(parts[:2]) for parts in sources}),
        "target_level1": sorted({parts[0] for parts in targets}),
        "target_level2": sorted({parts[1] for parts in targets}),
        "target_level1_level2": sorted({serialize_parameter_path(parts[:2]) for parts in targets}),
    }


def field_action_key(table_id: str, target_path: str) -> str:
    return f"{table_id}::{normalize_full_path(target_path).casefold()}"


def _field_name(field: dict[str, Any]) -> str:
    return str(field.get("field_name") or field.get("name") or "").strip()


def _field_type(field: dict[str, Any]) -> str:
    return str(
        field.get("type") or field.get("field_type") or field.get("ui_type") or ""
    ).casefold()


def _field_compatible(field: dict[str, Any]) -> bool:
    return (
        _field_type(field) in TEXT_FIELD_TYPES
        and not bool(field.get("is_primary") or field.get("primary"))
        and not bool(field.get("is_read_only") or field.get("read_only"))
    )


def _field_plan_entry(context: dict[str, Any], target_path: str) -> dict[str, Any]:
    target = normalize_full_path(target_path)
    fields = context.get("field_metadata") or []
    existing = next(
        (field for field in fields if _field_name(field).casefold() == target.casefold()),
        None,
    )
    status = "existing" if existing and _field_compatible(existing) else "blocked" if existing else "missing"
    return {
        "key": field_action_key(str(context.get("table_id") or ""), target),
        "table_id": str(context.get("table_id") or ""),
        "table_name": str(context.get("table_name") or ""),
        "target_path": target,
        "status": status,
        "existing_field_type": _field_type(existing or {}),
        "default_action": "pending" if status == "missing" else "blocked" if status == "blocked" else "reuse_field",
    }


def _projected_field_plan(db: Session, payload: dict[str, Any], snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """按实际最终参数收集建列方案，覆盖小类、大类、全局及继承规则。"""
    if payload.get('phase') != 'fill_prewrite':
        return []
    planned = {}
    for context in payload.get('contexts') or []:
        resolution = resolve_parameters(db, context.get('parameters') or [], snapshot=snapshot,
            category_scope=mapping_category_scope(db, context), sku=value_override_key(context))
        unresolved = {normalize_full_path(path).casefold() for path in resolution.new_paths}
        for parameter in resolution.parameters:
            target = normalize_full_path(parameter_key(parameter))
            if target.casefold() in unresolved:
                continue
            entry = _field_plan_entry(context, target)
            if entry['status'] != 'existing':
                planned.setdefault(entry['key'], entry)
    return list(planned.values())


def _confirmed_field_actions(plan, actions):
    confirmed = {}
    for entry in plan:
        if entry['status'] != 'missing':
            continue
        action = (actions.get(entry['key']) or actions.get(entry['target_path'])
                  or actions.get(entry['target_path'].casefold()))
        if action in {'create_field', 'disabled'}:
            confirmed[entry['key']] = action
    return confirmed


def _sync_projected_field_plan(db, payload, *, snapshot=None):
    if payload.get('phase') != 'fill_prewrite':
        return []
    draft = payload.get('draft') or {}
    if snapshot is None:
        snapshot = _project_review_snapshot(db, payload, draft)
    plan = _projected_field_plan(db, payload, snapshot)
    payload['field_plan'] = plan
    payload['missing_targets'] = [dict(target_path=entry['target_path'], categories=[entry['table_name']],
        table_id=entry['table_id'], key=entry['key'], status=entry['status']) for entry in plan]
    draft['field_actions'] = _confirmed_field_actions(plan, draft.get('field_actions') or {})
    payload['draft'] = draft
    return plan


def _validate_field_actions(plan, actions):
    blocked = next((entry for entry in plan if entry['status'] == 'blocked'), None)
    if blocked:
        raise ValueError(f"{blocked['table_name']} 中字段 {blocked['target_path']} 已存在但不可作为可写文本字段")
    missing = [entry for entry in plan if entry['status'] == 'missing'
               and actions.get(entry['key']) not in {'create_field', 'disabled'}]
    if missing:
        first = missing[0]
        raise ValueError(f"还有{len(missing)}个缺失字段未确认处理方式，请明确选择“创建字段”或“本次跳过”，"
                         f"也可返回修改映射：{first['table_name']} / {first['target_path']}")


def mapping_review_v5_path(task_id: str) -> Path:
    from features.review_data.field_task_artifacts import task_json_path
    return task_json_path(task_id, "mapping_review_v5")


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _refresh_base_inheritance(payload: dict[str, Any], snapshot: dict[str, Any] | None = None) -> None:
    """继承只读取启用的持久/普通全局成员，不复用大类覆盖目标。"""
    draft = payload.get("draft") or {}
    if snapshot is not None:
        payload["inheritance_members"] = snapshot.get("members") or []
    rows = payload.get("inheritance_members", (payload.get("mapping_snapshot") or {}).get("members", []))
    members = {row["source_key"]: row for row in rows
               if draft.get("inherit_persistent_mapping", True) and row.get("is_persistent")}
    if draft.get("inherit_global_mapping", False):
        for row in rows:
            if not row.get("is_persistent"):
                members.setdefault(row["source_key"], row)
    for item in payload.get("new_paths") or []:
        source = (draft.get("path_corrections") or {}).get(item["source_path"], item["source_path"])
        member = members.get(source.casefold()) or {}
        item["inherited_target_path"] = member.get("target_path") or source
        item["inherited_action"] = member.get("action") or ACTION_MAP
        item["inherited_scope"] = ("persistent" if member.get("is_persistent") else "global") if member else ""
        assignment = (draft.get("assignments") or {}).get(item.get("assignment_key") or item["source_path"])
        if assignment and assignment.get("action") == "inherit":
            assignment["target_path"] = item["inherited_target_path"]


def load_mapping_review(task_id: str) -> dict[str, Any]:
    path = mapping_review_v5_path(task_id)
    if not path.is_file():
        raise ValueError("当前任务没有待审核的 V5 字段映射")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["draft"] = _draft_with_defaults(payload.get("draft"))
    _refresh_base_inheritance(payload)
    # 旧审核文件可能保存了全量推荐；这些结果可随时按当前映射版本重算。
    for path_item in payload.get("new_paths") or []:
        path_item["suggestions"] = []
    checkpoint_path = settings.TASKS_DIR / f"{task_id}_checkpoint.json"
    if not checkpoint_path.is_file():
        return payload
    try:
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return payload
    image_by_context = {
        (
            str(item.get("category") or "").casefold(),
            str(item.get("sku") or "").casefold(),
        ): item
        for item in checkpoint.get("long_image_results") or []
        if isinstance(item, dict)
    }
    for path_item in payload.get("new_paths") or []:
        for occurrence in path_item.get("occurrences") or []:
            if occurrence.get("image_path"):
                continue
            image = image_by_context.get((
                str(occurrence.get("category") or "").casefold(),
                str(occurrence.get("sku") or "").casefold(),
            ))
            if not image:
                continue
            mode = str(image.get("processing_mode") or "")
            original_path = str(image.get("original_path") or "")
            long_image_path = str(image.get("long_image_path") or "")
            occurrence.update({
                "image_path": original_path if mode == "sku" else long_image_path or original_path,
                "original_path": original_path,
                "long_image_path": long_image_path,
                "processing_mode": mode,
            })
    return payload


def _image_provenance(context: dict[str, Any]) -> dict[str, str]:
    image_result = context.get("image_result") if isinstance(context.get("image_result"), dict) else {}
    mode = str(context.get("processing_mode") or image_result.get("processing_mode") or "")
    original_path = str(
        context.get("original_path") or context.get("path") or image_result.get("original_path") or ""
    )
    long_image_path = str(
        context.get("long_image_path") or image_result.get("long_image_path") or ""
    )
    explicit_path = str(context.get("image_path") or "")
    image_path = explicit_path or (
        original_path if mode == "sku" else long_image_path or original_path
    )
    return {
        "image_path": image_path,
        "original_path": original_path,
        "long_image_path": long_image_path,
        "processing_mode": mode,
    }


def _history_image_path(payload: dict[str, Any]) -> str:
    """优先返回任务当时使用的参数长图，其次返回原始图片或 SKU 地址。"""
    provenance = _image_provenance(payload)
    path = str(
        provenance.get("long_image_path")
        or provenance.get("image_path")
        or ""
    ).strip()
    if path:
        return path
    source_file = str(payload.get("source_file") or "").strip()
    suffix = Path(source_file).suffix.casefold()
    if suffix in IMAGE_SUFFIXES or (source_file and not suffix and Path(source_file).is_absolute()):
        return source_file
    return ""


def _parameter_observation(
    raw_parameter: Any,
    *,
    task_id: str,
    category: str,
    sku: str,
    source_file: str,
) -> dict[str, Any] | None:
    try:
        parameter = Parameter.model_validate(raw_parameter)
        source_path = parameter_key(parameter)
    except (TypeError, ValueError):
        return None
    return {
        "source_path": source_path,
        "parameter_value": str(parameter.参数值 or ""),
        "first_category": category,
        "first_sku": sku,
        "source_file": source_file,
        "source_task_id": task_id,
        "prefer_source_file": True,
    }


def historical_parameter_observations(
    tasks_dir: Path,
    known_task_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """从数据库仍存在的历史任务原始上下文提取成员来源。"""
    observations: list[dict[str, Any]] = []
    report = {"files_scanned": 0, "files_skipped": 0, "observations": 0}
    patterns = ("*_checkpoint.json", "*_mapping_review_v5.json", "*_task_mappings.json")
    paths = sorted(
        (
            path
            for pattern in patterns
            for path in tasks_dir.rglob(pattern)
            if "recovery" not in {part.casefold() for part in path.parts}
        ),
        key=lambda path: (path.stat().st_mtime, path.name),
    )
    for path in paths:
        report["files_scanned"] += 1
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report["files_skipped"] += 1
            continue
        task_id = path.name.split("_", 1)[0]
        if known_task_ids and task_id not in known_task_ids:
            continue

        if path.name.endswith("_checkpoint.json"):
            images = payload.get("long_image_results") or []
            extractions = payload.get("extractions") or {}
            for raw_index, extraction in extractions.items():
                if not isinstance(extraction, dict):
                    continue
                try:
                    image = images[int(raw_index)] if int(raw_index) < len(images) else {}
                except (TypeError, ValueError):
                    image = {}
                if not isinstance(image, dict):
                    image = {}
                sku = str(image.get("sku") or extraction.get("sku") or "")
                category = str(image.get("category") or extraction.get("category") or "")
                source_file = _history_image_path(image)
                for raw_parameter in extraction.get("parameters") or []:
                    observation = _parameter_observation(
                        raw_parameter,
                        task_id=task_id,
                        category=category,
                        sku=sku,
                        source_file=source_file,
                    )
                    if observation:
                        observations.append(observation)
            continue

        if path.name.endswith("_mapping_review_v5.json"):
            checkpoint_path = path.with_name(f"{task_id}_checkpoint.json")
            if not checkpoint_path.exists():
                checkpoint_path = tasks_dir / f"{task_id}_checkpoint.json"
            image_by_sku: dict[str, dict[str, Any]] = {}
            try:
                checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                image_by_sku = {
                    str(item.get("sku") or "").casefold(): item
                    for item in checkpoint.get("long_image_results") or []
                    if isinstance(item, dict) and item.get("sku")
                }
            except (OSError, ValueError):
                pass
            for context in payload.get("contexts") or []:
                if not isinstance(context, dict):
                    continue
                sku = str(context.get("sku") or "")
                category = str(context.get("table_name") or context.get("category") or "")
                source_file = (
                    _history_image_path(image_by_sku.get(sku.casefold(), {}))
                    or _history_image_path(context)
                )
                for raw_parameter in context.get("parameters") or []:
                    observation = _parameter_observation(
                        raw_parameter,
                        task_id=task_id,
                        category=category,
                        sku=sku,
                        source_file=source_file,
                    )
                    if observation:
                        observations.append(observation)
            continue

        checkpoint_path = path.with_name(f"{task_id}_checkpoint.json")
        if not checkpoint_path.exists():
            checkpoint_path = tasks_dir / f"{task_id}_checkpoint.json"
        image_by_sku: dict[str, dict[str, Any]] = {}
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            image_by_sku = {
                str(item.get("sku") or "").casefold(): item
                for item in checkpoint.get("long_image_results") or []
                if isinstance(item, dict) and item.get("sku")
            }
        except (OSError, ValueError):
            pass
        for rule_category, category_rules in (payload.get("review_rules") or {}).items():
            if not isinstance(category_rules, dict):
                continue
            for fallback_source, rule in category_rules.items():
                if not isinstance(rule, dict):
                    continue
                source_path = str(rule.get("source") or fallback_source or "").strip()
                category = str(rule.get("category") or rule_category or "")
                sku = str(rule.get("source_sku") or rule.get("first_sku") or "")
                image = image_by_sku.get(sku.casefold(), {})
                source_file = _history_image_path(image) or str(rule.get("source_file") or "")
                observations.append({
                    "source_path": source_path,
                    "parameter_value": str(rule.get("source_example") or ""),
                    "first_category": category,
                    "first_sku": sku,
                    "source_file": source_file,
                    "source_task_id": task_id,
                    "prefer_source_file": True,
                })

    report["observations"] = len(observations)
    return observations, report


def backfill_similarity_group_member_samples(
    db: Session,
    tasks_dir: Path | None = None,
) -> dict[str, int]:
    """幂等回填数据库中历史任务的首次品类、图片和参数样例。"""
    known_task_ids = {
        str(task_id)
        for (task_id,) in db.query(Task.id).all()
        if str(task_id or "").strip()
    }
    observations, report = historical_parameter_observations(
        tasks_dir or settings.TASKS_DIR,
        known_task_ids=known_task_ids or None,
    )
    report["database_tasks"] = len(known_task_ids)
    report["members_updated"] = capture_first_parameter_samples(db, observations)
    report["category_rules_updated"] = capture_first_category_rule_samples(db, observations)
    category_updates, task_sku_categories = _backfill_member_categories_from_task_skus(db)
    report["task_sku_categories"] = task_sku_categories
    report["members_updated"] += category_updates
    return report


def _history_sku(value: object) -> str:
    """将历史 Excel 中的数字 SKU 还原为不带 .0 的文本。"""
    if value is None:
        return ""
    text = str(value).strip()
    if isinstance(value, str):
        return text
    try:
        number = Decimal(text)
        if number == number.to_integral_value():
            return format(number.quantize(Decimal("1")), "f")
    except (InvalidOperation, ValueError):
        pass
    return text


def _task_sku_category_index(db: Session) -> dict[tuple[str, str], str]:
    """从仍存在的任务及其典型 SKU 表建立 (task_id, sku) -> 品类索引。"""
    categories: dict[tuple[str, str], str] = {}
    for task_id, sku_file in db.query(Task.id, Task.sku_file).all():
        normalized_task_id = str(task_id or "").strip()
        path = Path(str(sku_file or ""))
        if not normalized_task_id or not path.is_file():
            continue
        try:
            workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        except (OSError, ValueError):
            continue
        try:
            worksheet = workbook.active
            headers = next(
                worksheet.iter_rows(min_row=1, max_row=1, values_only=True),
                (),
            )
            header_index = {
                str(value).strip().casefold(): index
                for index, value in enumerate(headers)
                if value is not None and str(value).strip()
            }
            category_index = next(
                (header_index[name] for name in ("分类", "一级") if name in header_index),
                None,
            )
            sku_index = next(
                (header_index[name] for name in ("sku", "商品编号") if name in header_index),
                None,
            )
            if category_index is None or sku_index is None:
                continue
            for row in worksheet.iter_rows(min_row=2, values_only=True):
                category = str(row[category_index] or "").strip() if len(row) > category_index else ""
                sku = _history_sku(row[sku_index] if len(row) > sku_index else None)
                if category and sku:
                    categories.setdefault((normalized_task_id, sku.casefold()), category)
        finally:
            workbook.close()
    return categories


def _backfill_member_categories_from_task_skus(db: Session) -> tuple[int, int]:
    """当历史产物缺参数来源时，用该任务的 SKU 表补充已关联成员的品类。"""
    categories = _task_sku_category_index(db)
    updated = 0
    if not categories:
        return updated, len(categories)
    for member in db.query(SimilarityGroupMember).all():
        if str(member.first_category or "").strip():
            continue
        task_id = str(member.source_task_id or "").strip()
        sku = str(member.first_sku or "").strip()
        category = categories.get((task_id, sku.casefold())) if task_id and sku else None
        if not category:
            continue
        member.first_category = category
        updated += 1
    if updated:
        db.commit()
    return updated, len(categories)


def _ordered_review_paths(task_id: str, paths: list[dict[str, Any]], existing: dict[str, Any] | None,
                          *, ai_sort: bool) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """审核前只让 AI 排原路径编号；相同输入复用已校验的次序。"""
    if not paths:
        return paths, {}
    fields = []
    for number, item in enumerate(paths, start=1):
        scope = item.get("category_scope") or {}
        example = next((str(row.get("parameter_value") or "").strip() for row in item["occurrences"]
                        if str(row.get("parameter_value") or "").strip()), "")
        fields.append({"id": number, "path": item["source_path"], "value": example[:500],
                       "major": scope.get("major") or "", "minor": scope.get("minor") or ""})
    keys = [str(item.get("assignment_key") or item["source_path"]) for item in paths]
    signature = hashlib.sha256(json.dumps(sorted(
        [{"key": key, **{name: field[name] for name in ("path", "value", "major", "minor")}}
         for key, field in zip(keys, fields, strict=True)], key=lambda item: item["key"]),
        ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    prior = existing or {}
    prior_keys = prior.get("ai_path_order_keys") or []
    reusable = (prior.get("ai_path_order_strategy") == "ai_ids_v1"
                and prior.get("ai_path_order_signature") == signature
                and len(prior_keys) == len(keys) and set(prior_keys) == set(keys))
    if reusable:
        ordered_keys = prior_keys
        status = "ready"
    elif ai_sort:
        from features.field_review.meeting_ai import order_fields

        ordered_keys = [keys[number - 1] for number in order_fields(task_id, fields)]
        status = "ready"
    elif prior_keys:
        rank = {key: index for index, key in enumerate(prior_keys)}
        original_position = {key: index for index, key in enumerate(keys)}
        ordered_keys = sorted(keys, key=lambda key: (rank.get(key, len(rank)), original_position[key]))
        status = "stale"
    else:
        return paths, {}
    by_key = dict(zip(keys, paths, strict=True))
    ordered = [by_key[key] for key in ordered_keys]
    ordered_at = datetime.now().isoformat() if ai_sort and not reusable else prior.get("ai_path_order_at")
    return ordered, {"ai_path_order_strategy": "ai_ids_v1", "ai_path_order_status": status,
                     "ai_path_order_keys": ordered_keys,
                     "ai_path_order_signature": signature if status == "ready" else prior.get("ai_path_order_signature"),
                     "ai_path_order_at": ordered_at}


@_serialized_review
def prepare_mapping_review(
    db: Session,
    *,
    task_id: str,
    phase: str,
    contexts: list[dict[str, Any]],
    reuse_completed: bool = True,
    persist: bool = True,
    initial_draft: dict[str, Any] | None = None,
    ai_sort_before_review: bool = False,
    task_snapshot: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """检查多个图片上下文并生成持久草稿；返回草稿和已解析上下文。"""
    existing = None
    try:
        existing = load_mapping_review(task_id)
    except ValueError:
        pass
    if (
        reuse_completed
        and (existing or {}).get("status") == "completed"
        and (existing or {}).get("phase") == phase
        and isinstance((existing or {}).get("mapping_snapshot"), dict)
    ):
        snapshot = existing["mapping_snapshot"]
        resumed_contexts: list[dict[str, Any]] = []
        for context in contexts:
            label = " / ".join(filter(None, [
                str(context.get("table_name") or context.get("category") or ""),
                str(context.get("sku") or ""),
            ]))
            resolution = resolve_parameters(
                db,
                context.get("parameters") or [],
                context=label,
                snapshot=snapshot,
                category_scope=mapping_category_scope(db, context),
                sku=value_override_key(context),
            )
            copied = dict(context)
            copied["parameters"] = resolution.parameters
            copied["v5_mapping_decisions"] = resolution.decisions
            resumed_contexts.append(copied)
        return existing, resumed_contexts

    started = perf_counter()
    initial = initial_draft if initial_draft is not None else (existing or {}).get("draft")
    if existing is None:
        initial = {**load_mapping_review_defaults().model_dump(), **(initial or {})}
    existing_draft = _draft_with_defaults(initial)
    # 自动预填随启用规则重算，人工改选不携带 rule_prefill，因此始终保留。
    existing_draft["assignments"] = {key: value for key, value in existing_draft["assignments"].items()
                                      if not (isinstance(value, dict) and value.get("rule_prefill"))}
    discarded = {
        str(source).casefold()
        for source, assignment in existing_draft["assignments"].items()
        if isinstance(assignment, dict) and assignment.get("action") == "discard"
    }
    snapshot = deepcopy(task_snapshot) if task_snapshot is not None else _task_mapping_snapshot(db, existing_draft)
    snapshot["discarded_source_paths"] = sorted(discarded)
    global_members = {item["source_key"]: item for item in snapshot["members"]}
    category_rules = {
        (rule["major_category"], rule["minor_category"], rule["source_key"]): rule
        for rule in snapshot.get("category_rules") or []
    }
    category_rules_by_id = {rule["id"]: rule for rule in snapshot.get("category_rules") or []}
    new_paths: dict[str, dict[str, Any]] = {}
    rule_prefills: dict[str, dict[str, Any]] = {}
    collision_keys: set[str] = set()
    collisions: list[dict[str, Any]] = []
    removals: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    resolved_contexts: list[dict[str, Any]] = []
    field_plan: dict[str, dict[str, Any]] = {}
    target_fields_by_category: dict[str, list[str]] = {}
    target_fields_by_table: dict[str, list[str]] = {}
    for context in contexts:
        category_scope = mapping_category_scope(db, context)
        if category_scope:
            context["major_category"], context["minor_category"] = category_scope
        raw_parameters = [
            item if isinstance(item, Parameter) else Parameter.model_validate(item)
            for item in context.get("parameters") or []
        ]
        original_values = {parameter_key(item): item.参数值 for item in raw_parameters}
        raw_parameters = apply_value_overrides(raw_parameters, existing_draft["value_overrides"], value_override_key(context))
        parameters = split_parameters(raw_parameters, existing_draft["value_splits"])
        label = " / ".join(filter(None, [
            str(context.get("table_name") or context.get("category") or ""),
            str(context.get("sku") or ""),
        ]))
        resolution: MappingResolution = resolve_parameters(
            db, parameters, context=label, snapshot=snapshot, category_scope=category_scope,
            sku=value_override_key(context),
        )
        copied = dict(context)
        copied["parameters"] = resolution.parameters
        copied["v5_mapping_decisions"] = resolution.decisions
        resolved_contexts.append(copied)
        for item in resolution.collisions:
            if str(item["group_id"]).startswith(("category:", "major:")):
                ranked_members = [
                    {
                        "member_id": source["member_id"],
                        "source_path": source["source_path"],
                        "priority": source["priority"],
                    }
                    for source in item["sources"]
                ]
            else:
                detail = group_detail(db, str(item["group_id"]))
                ranked_members = [
                    {
                        "member_id": member["id"],
                        "source_path": member["source_path"],
                        "priority": member["priority"],
                    }
                    for member in detail["members"]
                    if not member["is_canonical"]
                ]
            collisions.append({
                **item,
                "context": label,
                "ranking_members": ranked_members,
            })
        removals.extend([{**item, "context": label} for item in resolution.removals])
        decisions.extend([{**item, "context": label} for item in resolution.decisions])
        parameter_by_path = {
            normalize_full_path(parameter_key(parameter)).casefold(): parameter
            for parameter in parameters
        }
        review_paths: list[tuple[str, tuple[str, str] | None]] = [
            (path, None) for path in resolution.new_paths
        ] + [
            (normalize_full_path(parameter_key(parameter)), None) for parameter in parameters
            if normalize_full_path(parameter_key(parameter)).casefold() in discarded
        ]
        major_decisions = {
            str(item["source_path"]).casefold(): item
            for item in resolution.decisions
            if str(item.get("group_id") or "").startswith("major:")
        }
        minor_decisions = {
            str(item["source_path"]).casefold(): item
            for item in resolution.decisions
            if str(item.get("group_id") or "").startswith("category:")
            and category_scope
            and (category_rules.get((*category_scope, str(item["source_path"]).casefold())) or {}).get("mode") == "override"
        }
        for collision in resolution.collisions:
            for source in collision["sources"]:
                path = normalize_full_path(source["source_path"])
                rule = category_rules_by_id.get(str(source["member_id"]).removeprefix("category:"))
                if rule and rule.get("mode") == "override" and category_scope:
                    decision = {"source_path": path, "target_path": rule["target_path"], "action": rule["action"]}
                    (major_decisions if rule.get("scope_level") == "major" else minor_decisions)[path.casefold()] = decision
                    collision_keys.add(_scoped_assignment_key(category_scope, path))
                else:
                    review_paths.append((path, None))
                    collision_keys.add(path)
        if category_scope:
            review_paths.extend((path, category_scope) for path in (*major_decisions, *minor_decisions))
            review_paths.extend((path, category_scope) for path in parameter_by_path
                                if (category_rules.get((*category_scope, path)) or {}).get("group_conflict"))
        if category_scope:
            review_paths.extend(
                (path, category_scope)
                for path in parameter_by_path
                if path in global_members and (
                    (rule := category_rules.get((*category_scope, path))) is None
                    or (
                        rule.get("mode") == "inherit"
                        and (
                            rule.get("target_key") != global_members[path]["target_key"]
                            or rule.get("action") != global_members[path]["action"]
                        )
                    )
                )
            )
        # 人工选择保留在审核中；自动继承不保留，按本任务开关重新计算。
        retained_paths = [
            (item["source_path"], _path_category_scope(item))
            for item in (existing or {}).get("new_paths") or []
            if item["source_path"].casefold() in parameter_by_path
            and (_path_category_scope(item) is None or _path_category_scope(item) == category_scope)
            and (existing_draft["assignments"].get(str(item.get("assignment_key") or item["source_path"])) or {}).get("action") in {ACTION_MAP, ACTION_DELETE, "discard"}
        ]
        retained_sources = {path.casefold() for path, scope in retained_paths if scope}
        retained_unscoped = {path.casefold() for path, scope in retained_paths if not scope}
        review_paths = [
            (path, scope) for path, scope in review_paths
            if (scope or path.casefold() not in retained_sources)
            and not (scope and path.casefold() in major_decisions and path.casefold() in retained_unscoped)
        ]
        review_paths.extend(retained_paths)
        for path_key, scope in dict.fromkeys(review_paths):
            path = parameter_by_path.get(path_key.casefold())
            path = normalize_full_path(parameter_key(path)) if path else path_key
            assignment_key = _scoped_assignment_key(scope, path) if scope else path
            sample_parameter = parameter_by_path.get(path.casefold())
            item_key = assignment_key.casefold()
            major_hit = major_decisions.get(path.casefold()) if scope == category_scope else None
            minor_hit = minor_decisions.get(path.casefold()) if scope == category_scope else None
            group_rule = category_rules.get((*scope, path.casefold())) if scope else None
            if item_key not in new_paths:
                current = global_members.get(path.casefold()) if scope else None
                previous_rule = category_rules.get((scope[0], "" if major_hit else scope[1], path.casefold())) if scope else None
                minor_rule = category_rules.get((*scope, path.casefold())) if major_hit else None
                new_paths[item_key] = {
                    "source_path": path,
                    "assignment_key": assignment_key,
                    "category_scope": ({"major": scope[0], "minor": scope[1]} if scope else None),
                    "requires_category_confirmation": bool(scope),
                    "major_rule_hit": bool(major_hit),
                    "minor_rule_hit": bool(minor_hit),
                    "current_target_path": str((minor_hit or major_hit or current or {}).get("target_path") or ""),
                    "current_action": str((minor_hit or major_hit or current or {}).get("action") or ""),
                    "existing_category_rule_id": str((previous_rule or {}).get("underlying_rule_id", (previous_rule or {}).get("id")) or ""),
                    "group_sources": (group_rule or {}).get("group_sources", []),
                    "group_conflict": bool((group_rule or {}).get("group_conflict")),
                    "existing_category_rule_updated_at": str((previous_rule or {}).get("updated_at") or ""),
                    "existing_minor_rule_id": str((minor_rule or {}).get("id") or ""),
                    "existing_minor_rule_updated_at": str((minor_rule or {}).get("updated_at") or ""),
                    "available_category_scopes": [],
                    "occurrences": [],
                    "suggestions": [],
                }
            if (minor_hit or major_hit) and assignment_key not in collision_keys:
                rule_hit = minor_hit or major_hit
                rule_prefills.setdefault(assignment_key, {
                    "action": rule_hit["action"],
                    "new_target_path": rule_hit.get("target_path") or path,
                    "target_path": rule_hit.get("target_path") or path,
                    "mapping_scope": "category" if minor_hit else "major",
                    "category_scope": {"major": scope[0], "minor": scope[1]} if minor_hit else {"major": scope[0]},
                    "rule_prefill": True,
                    **({"group_sources": (group_rule or {}).get("group_sources", []),
                        "group_priority": (group_rule or {}).get("priority")} if (group_rule or {}).get("origin") == "group" else {}),
                })
            item = new_paths[item_key]
            if category_scope:
                available_scope = {"major": category_scope[0], "minor": category_scope[1]}
                if available_scope not in item["available_category_scopes"]:
                    item["available_category_scopes"].append(available_scope)
            item["occurrences"].append({
                "category": str(context.get("table_name") or context.get("category") or ""),
                "table_id": str(context.get("table_id") or ""),
                "table_name": str(context.get("table_name") or context.get("category") or ""),
                "major_category": category_scope[0] if category_scope else "",
                "minor_category": category_scope[1] if category_scope else "",
                "sku": str(context.get("sku") or ""),
                "sku_key": value_override_key(context),
                "record_id": context.get("record_id", ""),
                "parameter_value": str(getattr(sample_parameter, "参数值", "") or ""),
                "original_parameter_value": original_values.get(path, ""),
                "value_editable": path in original_values,
                "source_file": str(context.get("source_file") or context.get("image_path") or ""),
                "source_type": str(context.get("source_type") or "reference_sku"),
                "allowed_primary": list(context.get("allowed_primary") or []),
                **_image_provenance(context),
            })
        target_keys = {
            normalize_parameter_key(str(field)).casefold()
            for field in context.get("target_fields") or []
        }
        category_name = str(context.get("table_name") or context.get("category") or "")
        target_fields_by_category[category_name] = sorted(target_keys)
        target_fields_by_table[str(context.get("table_id") or "")] = sorted(target_keys)
        if phase == "fill_prewrite":
            unresolved_keys = {path.casefold() for path in resolution.new_paths}
            for parameter in resolution.parameters:
                target = normalize_full_path(parameter_key(parameter))
                if target.casefold() in unresolved_keys:
                    continue
                if target.casefold() not in target_keys:
                    entry = _field_plan_entry(context, target)
                    field_plan.setdefault(entry["key"], entry)

    for key in collision_keys:
        assignment = existing_draft["assignments"].get(key) or {}
        if assignment.get("rule_prefill") or assignment.get("action") == "inherit":
            existing_draft["assignments"].pop(key, None)
    for key, assignment in rule_prefills.items():
        if key in collision_keys:
            continue
        if (existing_draft["assignments"].get(key) or {}).get("rule_prefill"):
            existing_draft["assignments"][key] = assignment
        else:
            existing_draft["assignments"].setdefault(key, assignment)
    for item in new_paths.values():
        key = item["assignment_key"]
        assignment = existing_draft["assignments"].get(key) or {}
        if assignment.get("rule_prefill"):
            scope = assignment.get("category_scope") or {}
            minor = "" if assignment.get("mapping_scope") == "major" else str(scope.get("minor") or "")
            rule = category_rules.get((str(scope.get("major") or ""), minor, item["source_path"].casefold()))
            if rule and rule.get("mode") == "override":
                existing_draft["assignments"][key] = {
                    **assignment, "action": rule["action"],
                    "target_path": rule["target_path"], "new_target_path": rule["target_path"],
                }
            elif not item.get("major_rule_hit"):
                existing_draft["assignments"].pop(key, None)
        if item.get("requires_category_confirmation") and not item.get("group_conflict") and key not in collision_keys:
            existing_draft["assignments"].setdefault(key, {
                "action": "inherit",
                "target_path": item["current_target_path"],
                "mapping_scope": "global",
                "category_scope": item["category_scope"],
            })
    field_actions = dict(existing_draft.get("field_actions") or {})
    ordered_paths, ai_order_metadata = _ordered_review_paths(
        task_id, list(new_paths.values()), existing, ai_sort=ai_sort_before_review)
    source_paths = {item["source_path"].casefold(): item["source_path"] for item in ordered_paths}
    source_values: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for context in contexts:
        sku_key = value_override_key(context)
        if not sku_key:
            continue
        overrides = {path.casefold(): value for path, value in existing_draft["value_overrides"].get(sku_key, {}).items()}
        for raw in context.get("parameters") or []:
            parameter = raw if isinstance(raw, Parameter) else Parameter.model_validate(raw)
            path = parameter_key(parameter)
            source = source_paths.get(path.casefold())
            if source:
                source_values[source][sku_key] = {
                    "sku": str(context.get("sku") or ""), "sku_key": sku_key,
                    "record_id": context.get("record_id", ""),
                    "parameter_value": overrides.get(path.casefold(), parameter.参数值),
                    "original_parameter_value": parameter.参数值, "value_editable": True,
                }
    requires_review = bool(new_paths or collisions or field_plan)
    payload = {
        "version": 5,
        "task_id": task_id,
        "phase": phase,
        "base_version": snapshot["version"],
        "status": "pending" if requires_review else "completed",
        "major_rule_hits_included": True,
        "new_paths": ordered_paths,
        "source_values": {source: list(values.values()) for source, values in source_values.items()},
        "collisions": collisions,
        "missing_targets": [
            {
                "target_path": item["target_path"],
                "categories": [item["table_name"]],
                "table_id": item["table_id"],
                "key": item["key"],
                "status": item["status"],
            }
            for item in field_plan.values()
        ],
        "field_plan": list(field_plan.values()),
        "target_fields_by_category": target_fields_by_category,
        "target_fields_by_table": target_fields_by_table,
        "pre_replace_options": _pre_replace_options(db, ordered_paths),
        "allowed_primary_by_category": {
            str(context.get("category") or ""): list(context.get("allowed_primary") or [])
            for context in contexts
            if context.get("allowed_primary")
        },
        "contexts": [{
            **{key: value for key, value in context.items() if key != "parameters"},
            "parameters": [
                (item.model_dump() if isinstance(item, Parameter) else item)
                for item in (context.get("parameters") or [])
            ],
        } for context in contexts],
        "removals": removals,
        "decisions": decisions,
        "draft": {
            "assignments": dict(existing_draft.get("assignments") or {}),
            "priorities": dict(existing_draft.get("priorities") or {}),
            "field_actions": field_actions,
            "path_corrections": dict(existing_draft.get("path_corrections") or {}),
            "value_splits": dict(existing_draft.get("value_splits") or {}),
            "value_overrides": dict(existing_draft.get("value_overrides") or {}),
            "pre_replace": existing_draft.get("pre_replace"),
            "default_mapping_scope": existing_draft.get("default_mapping_scope", "global"),
            "inherit_global_mapping": existing_draft["inherit_global_mapping"],
            "inherit_persistent_mapping": existing_draft["inherit_persistent_mapping"],
            "apply_major_rules": existing_draft["apply_major_rules"],
            "apply_category_rules": existing_draft["apply_category_rules"],
            "apply_group_rules": existing_draft["apply_group_rules"],
        },
        "group_baseline": snapshot.get("group_baseline", ""),
        "created_at": (existing or {}).get("created_at") or datetime.now().isoformat(),
        "updated_at": datetime.now().isoformat(),
        **ai_order_metadata,
    }
    if existing_draft["apply_group_rules"]:
        payload["group_orders"] = _review_group_orders(db, payload, snapshot)
    if not requires_review:
        payload["committed_version"] = snapshot["version"]
        payload["mapping_snapshot"] = snapshot
    _capture_category_rule_baselines(db, payload)
    if current_mapping_version(db) != snapshot["version"]:
        raise ValueError("计算期间全局映射再次更新，请重新基线化；原草稿已保留")
    payload["calculation_seconds"] = round(perf_counter() - started, 3)
    logging.getLogger(__name__).info("mapping_review task=%s contexts=%d unique_paths=%d seconds=%.3f", task_id, len(contexts), len(new_paths), payload["calculation_seconds"])
    _refresh_base_inheritance(payload, snapshot)
    _sync_projected_field_plan(db, payload)
    if payload.get('field_plan'):
        payload['status'] = 'pending'
        payload.pop('committed_version', None)
    if persist:
        _write(mapping_review_v5_path(task_id), payload)
        from features.field_review.meeting_review_service import seed_inherited_review
        if seed_inherited_review(db, task_id):
            payload = load_mapping_review(task_id)
    return payload, resolved_contexts


@_serialized_review
def sort_mapping_review_paths(task_id: str, *, expected_base_version: int) -> dict[str, Any]:
    """待审核任务可重排原路径；模型失败时保持原审核文件不变。"""
    payload = load_mapping_review(task_id)
    if payload.get("status") != "pending" or int(payload.get("base_version") or 0) != expected_base_version:
        raise ValueError("审核清单或映射基线已变化，请刷新后重试")
    ordered, metadata = _ordered_review_paths(task_id, payload.get("new_paths") or [], None, ai_sort=True)
    if not metadata:
        raise ValueError("当前没有需要排序的原路径")
    payload.update(metadata)
    payload["new_paths"] = ordered
    payload["updated_at"] = datetime.now().isoformat()
    _write(mapping_review_v5_path(task_id), payload)
    return payload


@_serialized_review
def save_mapping_review_draft(task_id: str, draft: dict[str, Any], db: Session | None = None) -> dict[str, Any]:
    payload = load_mapping_review(task_id)
    if payload.get("status") == "completed":
        raise ValueError("当前映射审核已经完成")
    if "_base_version" in draft and int(draft["_base_version"]) != int(payload["base_version"]):
        raise ValueError("审核基线已更新，请刷新页面加载最新草稿后再编辑")
    saved_policy = _draft_with_defaults(payload.get("draft"))
    normalized = _draft_with_defaults({
        **{key: saved_policy[key] for key in (
            "inherit_global_mapping", "inherit_persistent_mapping",
            "apply_major_rules", "apply_category_rules", "apply_group_rules",
        )},
        **draft,
    })
    policy_changed = any(
        (payload.get("draft") or {}).get(key) != normalized[key]
        for key in (
            "inherit_global_mapping", "inherit_persistent_mapping",
            "apply_major_rules", "apply_category_rules", "apply_group_rules",
        )
    )
    splits_changed = (payload.get("draft") or {}).get("value_splits", {}) != normalized["value_splits"]
    values_changed = (payload.get("draft") or {}).get("value_overrides", {}) != normalized["value_overrides"]
    known_sources = {
        parameter_key(Parameter.model_validate(raw)).casefold()
        for context in payload.get("contexts") or []
        for raw in context.get("parameters") or []
    }
    for source, rule in normalized["value_splits"].items():
        if str(source).casefold() not in known_sources or not isinstance(rule, dict):
            raise ValueError(f"拆分来源不属于当前任务：{source}")
        if not str(rule.get("primary") or "").strip() or not str(rule.get("secondary") or "").strip():
            raise ValueError(f"{source}：必须填写一级标题和二级标题")
    for context in payload.get("contexts") or []:
        parameters = apply_value_overrides(context.get("parameters") or [], normalized["value_overrides"], value_override_key(context))
        split_parameters(parameters, normalized["value_splits"])
    known_values: dict[str, set[str]] = defaultdict(set)
    for context in payload.get("contexts") or []:
        sku = value_override_key(context)
        known_values[sku].update(parameter_key(Parameter.model_validate(raw)).casefold() for raw in context.get("parameters") or [])
    for sku, values in normalized["value_overrides"].items():
        if not isinstance(values, dict) or not sku or sku != normalize_sku(sku):
            raise ValueError("参数值修改的 SKU 无效")
        for source, value in values.items():
            if not isinstance(source, str) or source.casefold() not in known_values[sku] or not isinstance(value, str) or len(value) > 10000:
                raise ValueError(f"SKU {sku} 的原路径或修改值无效：{source}")
    corrections = _normalized_corrections(payload, normalized)
    normalized["path_corrections"] = {
        str(_path_items_by_key(payload)[source_key]["source_path"]): target
        for source_key, target in corrections.items()
    }
    excluded = {
        str(value or "").casefold()
        for value in ((normalized.get("pre_replace") or {}).get("excluded_source_paths") or [])
    }
    unknown_excluded = excluded - set(_path_items_by_key(payload))
    if unknown_excluded:
        raise ValueError("预替换排除项包含不属于当前任务的原路径")
    previous_payload = dict(payload)
    payload["draft"] = normalized
    if db is not None:
        _sync_projected_field_plan(db, payload)
    payload["updated_at"] = datetime.now().isoformat()
    _write(mapping_review_v5_path(task_id), payload)
    mapping_changed = db is not None and (current_mapping_version(db) != int(payload["base_version"])
        or (normalized["apply_group_rules"] and payload.get("group_baseline") != group_baseline(db)))
    if (policy_changed or splits_changed or values_changed or mapping_changed) and db is not None:
        try:
            return rebase_mapping_review(db, task_id, force_recalculate=True)
        except Exception:
            _write(mapping_review_v5_path(task_id), previous_payload)
            raise
    return payload


def _refresh_retained_review(
    db: Session, payload: dict[str, Any], *,
    base_snapshot: dict[str, Any] | None = None, task_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """保留原审核项，并刷新重新提交所需的全局与小类基线。"""
    snapshot = deepcopy(base_snapshot) if base_snapshot is not None else runtime_mapping_snapshot(db)
    global_members = {
        item["source_key"]: item for item in snapshot.get("members") or []
    }
    draft = _draft_with_defaults(payload.get("draft"))
    corrections = _normalized_corrections(payload, draft)
    for path_item in payload.get("new_paths") or []:
        source = str(path_item.get("source_path") or "")
        effective_source = _effective_source_path(source, corrections)
        current = global_members.get(effective_source.casefold())
        if current:
            path_item["current_target_path"] = str(current.get("target_path") or "")
            path_item["current_action"] = str(current.get("action") or "")
        assignment_key = str(path_item.get("assignment_key") or source)
        assignment = draft["assignments"].get(assignment_key) or {}
        scope = _assignment_category_scope(assignment, path_item) or _path_category_scope(path_item)
        rule = _category_rule_for_scope(db, scope, effective_source) if scope else None
        if path_item.get("major_rule_hit"):
            path_scope = _path_category_scope(path_item)
            if path_scope:
                major_rule = _category_rule_for_scope(db, (path_scope[0], ""), effective_source)
                minor_rule = _category_rule_for_scope(db, path_scope, effective_source)
                path_item["current_target_path"] = str(major_rule.target_path or "") if major_rule else ""
                path_item["current_action"] = str(major_rule.action or "") if major_rule else ""
                path_item["existing_minor_rule_id"] = str(minor_rule.id if minor_rule else "")
                path_item["existing_minor_rule_updated_at"] = str(
                    minor_rule.updated_at.isoformat() if minor_rule and minor_rule.updated_at else ""
                )
                path_item["existing_category_rule_id"] = str(major_rule.id if major_rule else "")
                path_item["existing_category_rule_updated_at"] = str(
                    major_rule.updated_at.isoformat() if major_rule and major_rule.updated_at else ""
                )
        if (rule and rule.mode == "override"
                and (draft["apply_category_rules"] if scope[1] else draft["apply_major_rules"])
                and (payload.get("status") != "pending"
                     or assignment.get("action") == "inherit"
                     or assignment.get("rule_prefill"))):
            assignment = {
                **assignment,
                "action": rule.action,
                "target_path": rule.target_path,
                "new_target_path": rule.target_path,
                "mapping_scope": "category" if scope[1] else "major",
                "category_scope": {"major": scope[0], **({"minor": scope[1]} if scope[1] else {})},
                "rule_prefill": True,
            }
            assignment.pop("group_id", None)
            draft["assignments"][assignment_key] = assignment
        if assignment.get("rule_prefill") and assignment.get("group_sources"):
            path_item["current_target_path"] = str(assignment.get("target_path") or "")
            path_item["current_action"] = str(assignment.get("action") or "")
        if not path_item.get("major_rule_hit"):
            path_item["existing_category_rule_id"] = str(rule.id if rule else "")
            path_item["existing_category_rule_updated_at"] = str(
                rule.updated_at.isoformat() if rule and rule.updated_at else ""
            )
    payload["status"] = "pending"
    payload["base_version"] = snapshot["version"]
    payload["draft"] = _rebase_draft(db, draft, {**payload, "draft": draft}, task_snapshot=task_snapshot)
    snapshot["value_splits"] = dict(payload["draft"].get("value_splits") or {})
    snapshot["discarded_source_paths"] = [
        source for source, assignment in payload["draft"]["assignments"].items()
        if assignment.get("action") == "discard"
    ]
    payload["mapping_snapshot"] = snapshot
    _refresh_base_inheritance(payload, task_snapshot if task_snapshot is not None else _task_mapping_snapshot(db, payload["draft"]))
    projected = _project_review_snapshot(db, payload, payload["draft"], task_snapshot=task_snapshot)
    payload["collisions"] = _snapshot_collisions(db, payload, projected)
    _sync_projected_field_plan(db, payload, snapshot=projected)
    _capture_category_rule_baselines(db, payload)
    payload.pop("completed_at", None)
    payload.pop("committed_version", None)
    payload["updated_at"] = datetime.now().isoformat()
    return payload


@_serialized_review
def reopen_mapping_review(db: Session, task_id: str) -> dict[str, Any]:
    """重新打开已完成的审核，保留已提交的映射快照和用户草稿。"""
    payload = load_mapping_review(task_id)
    if payload.get("status") != "completed":
        raise ValueError("当前映射审核尚未完成，无法返回设置映射")
    payload = _refresh_retained_review(db, payload)
    _write(mapping_review_v5_path(task_id), payload)
    from features.field_review.meeting_review_service import invalidate_receipt
    invalidate_receipt(db, task_id)
    return payload


def _build_virtual_groups(
    db: Session,
    payload: dict[str, Any],
    draft: dict[str, Any],
    *,
    include_global_members: bool = True,
) -> dict[str, dict[str, Any]]:
    assignments = dict(draft.get("assignments") or {})
    source_paths: dict[str, str] = {}
    for item in payload.get("new_paths") or []:
        source_path = str(item.get("source_path") or "")
        source_paths[str(item.get("assignment_key") or source_path).casefold()] = source_path
        source_paths.setdefault(source_path.casefold(), source_path)
    corrections = _normalized_corrections(payload, draft)
    virtual_groups: dict[str, dict[str, Any]] = {}
    prepared: list[tuple[str, dict[str, Any], str, str, str, str]] = []
    for assignment_key, assignment in assignments.items():
        if not isinstance(assignment, dict):
            continue
        source_path = source_paths.get(str(assignment_key).casefold())
        action = str(assignment.get("action") or ACTION_MAP)
        if not source_path or action not in {ACTION_MAP, ACTION_DELETE}:
            continue
        effective_source = _effective_source_path(source_path, corrections)
        target_path = normalize_full_path(
            assignment.get("target_path") or assignment.get("new_target_path") or effective_source
        )
        requested_group_id = str(assignment.get("group_id") or "")
        prepared.append((source_path, assignment, action, effective_source, target_path, requested_group_id))

    requested_ids = {item[5] for item in prepared if item[5]}
    target_keys = {item[4].casefold() for item in prepared}
    groups_by_id = {
        group.id: group for group in db.query(SimilarityGroup).filter(SimilarityGroup.id.in_(requested_ids)).all()
    } if requested_ids else {}
    groups_by_target: dict[str, SimilarityGroup] = {}
    if target_keys:
        for group in db.query(SimilarityGroup).filter(SimilarityGroup.target_key.in_(target_keys)).all():
            groups_by_target.setdefault(group.target_key, group)
    member_details: dict[str, list[dict[str, Any]]] = {}
    for source_path, assignment, action, effective_source, target_path, requested_group_id in prepared:
        group = groups_by_id.get(requested_group_id) or groups_by_target.get(target_path.casefold())

        selectable_group_id = ""
        members: list[dict[str, Any]] = []
        if group and group.status == "active" and str(group.action or ACTION_MAP) == action:
            selectable_group_id = group.id
            # 推荐详情展示完整全局组；预替换仍按任务继承开关匹配。
            if include_global_members:
                if group.id not in member_details:
                    member_details[group.id] = group_detail(db, group.id).get("members") or []
                members.extend(member_details[group.id])
        virtual_id = selectable_group_id or f"draft:{uuid.uuid5(uuid.NAMESPACE_URL, f'{action}:{target_path.casefold()}')}"
        category_scope = assignment.get("category_scope") or {}
        recommendation_scope = (
            {"type": "category", **category_scope}
            if assignment.get("mapping_scope") == "category"
            else {"type": "major", "major": category_scope.get("major", "")}
            if assignment.get("mapping_scope") == "major"
            else {"type": "persistent"}
            if assignment.get("mapping_scope") == "persistent"
            else {"type": "global"}
        )
        virtual = virtual_groups.setdefault(virtual_id, {
            "group_id": virtual_id,
            "selectable_group_id": selectable_group_id,
            "target_path": target_path,
            "action": action,
            "delete_reason": str(assignment.get("delete_reason") or ""),
            "members": {},
            "draft_member_sources": [],
            "recommendation_scope": recommendation_scope,
            "recommendation_scopes": [],
        })
        if (
            recommendation_scope["type"] in {"major", "category"}
            and recommendation_scope not in virtual["recommendation_scopes"]
        ):
            virtual["recommendation_scopes"].append(recommendation_scope)
        virtual["draft_member_sources"].append(source_path)
        members.extend([
            {
                "id": f"draft-canonical:{virtual_id}",
                "source_path": target_path,
                "priority": None,
                "is_canonical": True,
                "first_category": "",
                "first_sku": "",
                "hit_count": 0,
                "source_file": "",
                "first_parameter_value": "",
                "is_draft": True,
            },
            {
                "id": f"draft:{uuid.uuid5(uuid.NAMESPACE_URL, effective_source.casefold())}",
                "source_path": effective_source,
                "priority": None,
                "is_canonical": effective_source.casefold() == target_path.casefold(),
                "first_category": str(assignment.get("first_category") or ""),
                "first_sku": str(assignment.get("first_sku") or ""),
                "hit_count": 1,
                "source_file": str(assignment.get("source_file") or ""),
                "first_parameter_value": str(assignment.get("first_parameter_value") or ""),
                "is_draft": True,
            },
        ])
        for member in members:
            member_path = normalize_full_path(member.get("source_path"))
            member_key = member_path.casefold()
            existing_member = virtual["members"].get(member_key)
            if existing_member and not str(existing_member.get("id") or "").startswith("draft"):
                continue
            virtual["members"][member_key] = {**member, "source_path": member_path}
    return virtual_groups


def _category_recommendation_group_id(
    level: str, action: str, target_key: str, *, major: str = "", minor: str = "",
) -> str:
    parts = [level, action, target_key] if not major else [level, major, minor, action, target_key]
    scope_key = "\x1f".join(parts)
    return f"{level}-suggestion:{uuid.uuid5(uuid.NAMESPACE_URL, scope_key)}"


def _category_recommendation_groups(
    db: Session, *, aggregate_targets: bool = True,
    scopes: list[tuple[str, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """按目标聚合分类覆盖规则；预替换时仍保留具体分类边界。"""
    groups: dict[str, dict[str, Any]] = {}
    rules_query = db.query(CategoryMappingRule).filter(
        CategoryMappingRule.status == "active",
        CategoryMappingRule.mode == "override",
    )
    if scopes is not None:
        if not scopes:
            return groups
        rules_query = rules_query.filter(or_(*(
            and_(CategoryMappingRule.major_category == major,
                 or_(CategoryMappingRule.scope_level == "major",
                     and_(CategoryMappingRule.scope_level == "minor", CategoryMappingRule.minor_category == minor)))
            for major, minor in scopes
        )))
    rules = rules_query.all()
    missing_evidence = {
        (rule.major_category, rule.source_key, rule.target_key, rule.action, rule.mode)
        for rule in rules if rule.origin == "migrated" and not rule.source_file
    }
    archived_evidence = {
        (rule.major_category, rule.source_key, rule.target_key, rule.action, rule.mode): rule
        for rule in db.query(CategoryMappingRule).filter(
            CategoryMappingRule.scope_level == "major",
            CategoryMappingRule.origin == "auto",
            CategoryMappingRule.status == "archived",
            CategoryMappingRule.source_file.isnot(None),
            CategoryMappingRule.major_category.in_({key[0] for key in missing_evidence}),
            CategoryMappingRule.source_key.in_({key[1] for key in missing_evidence}),
        ).all()
    } if missing_evidence else {}
    historical_skus = set()
    for rule in rules:
        if rule.origin == "migrated":
            evidence = archived_evidence.get((rule.major_category, rule.source_key, rule.target_key, rule.action, rule.mode)) or rule
            if evidence.first_sku:
                historical_skus.add(str(evidence.first_sku))
    historical_categories = {
        row.sku: row.minor_category or row.major_category
        for row in db.query(DetailSkuCategory).filter(DetailSkuCategory.sku.in_(historical_skus)).all()
    } if historical_skus else {}
    for rule in rules:
        historical = archived_evidence.get((
            rule.major_category, rule.source_key, rule.target_key, rule.action, rule.mode,
        )) if not rule.source_file else None
        target_path = normalize_full_path(rule.target_path)
        action = str(rule.action or ACTION_MAP)
        level = str(rule.scope_level or "minor")
        group_level = "category" if aggregate_targets else level
        group_id = _category_recommendation_group_id(
            group_level, action, target_path.casefold(),
            **({} if aggregate_targets else {"major": rule.major_category, "minor": rule.minor_category}),
        )
        group = groups.setdefault(group_id, {
            "group_id": group_id,
            "selectable_group_id": "",
            "target_path": target_path,
            "action": action,
            "delete_reason": ("仅本大类删除" if level == "major" else "仅本小类删除") if action == ACTION_DELETE else "",
            "members": {},
            "draft_member_sources": [],
            "recommendation_scope": {
                "type": "category" if aggregate_targets or level == "minor" else "major",
            },
            "recommendation_scopes": [],
        })
        recommendation_scope = {
            "type": "major" if level == "major" else "category",
            "major": rule.major_category,
            **({"minor": rule.minor_category} if level == "minor" else {}),
        }
        if recommendation_scope not in group["recommendation_scopes"]:
            group["recommendation_scopes"].append(recommendation_scope)
        for source_path, is_canonical in (
            (target_path, True),
            (normalize_full_path(rule.source_path), rule.source_key == rule.target_key),
        ):
            sample = (historical or rule) if not is_canonical or rule.source_key == rule.target_key else None
            first_category = ""
            if sample and rule.origin == "migrated" and sample.first_sku:
                first_category = f"{historical_categories.get(str(sample.first_sku), rule.major_category)}（历史大类记录）"
            elif sample:
                first_category = rule.minor_category or rule.major_category
            member = {
                "id": f"category:{rule.id}:{'target' if is_canonical else 'source'}",
                "source_path": source_path,
                "priority": rule.priority,
                "is_canonical": is_canonical,
                "first_category": first_category,
                "first_sku": str(sample.first_sku or "") if sample else "",
                "hit_count": int(sample.hit_count or 0) if sample else 0,
                "source_file": str(sample.source_file or "") if sample else "",
                "first_parameter_value": str(sample.first_parameter_value or "") if sample else "",
                "is_draft": False,
            }
            existing = group["members"].get(source_path.casefold())
            if existing is None or (is_canonical and rule.source_key == rule.target_key):
                group["members"][source_path.casefold()] = member
    return groups


def recalculate_mapping_review(
    db: Session,
    *,
    task_id: str,
    draft: dict[str, Any],
) -> dict[str, Any]:
    """让尚未提交的草稿组参与当前审核的相似度计算，不写入全局库。"""
    payload = load_mapping_review(task_id)
    draft = _draft_with_defaults(draft)
    corrections = _normalized_corrections(payload, draft)
    draft_virtual_groups = _build_virtual_groups(db, payload, draft)
    category_virtual_groups = _category_recommendation_groups(db)
    virtual_groups = {**category_virtual_groups, **draft_virtual_groups}

    recalculated_paths: list[dict[str, Any]] = []
    for item in payload.get("new_paths") or []:
        original_source = str(item.get("source_path") or "")
        source_path = _effective_source_path(original_source, corrections)
        best_by_group = {
            str(suggestion.get("group_id") or ""): dict(suggestion)
            for suggestion in suggest_groups(db, source_path, include_all=True)
        }
        for virtual in virtual_groups.values():
            best_score: dict[str, Any] | None = None
            best_member = ""
            for member in virtual["members"].values():
                member_path = str(member.get("source_path") or "")
                scored = path_similarity(source_path, member_path)
                if best_score is None or scored["score"] > best_score["score"]:
                    best_score = scored
                    best_member = member_path
            if best_score is None:
                continue
            candidate = {
                "group_id": virtual["group_id"],
                "target_path": virtual["target_path"],
                "action": virtual["action"],
                "delete_reason": virtual["delete_reason"],
                "matched_member_path": best_member,
                "is_draft": not bool(virtual["selectable_group_id"]),
                "member_count": len(virtual["members"]),
                **best_score,
            }
            previous = best_by_group.get(virtual["group_id"])
            if previous is None or candidate["score"] >= previous.get("score", 0):
                best_by_group[virtual["group_id"]] = candidate
        recalculated_paths.append({
            **item,
            "suggestions": sorted(
                best_by_group.values(),
                key=lambda suggestion: (-float(suggestion.get("score") or 0), str(suggestion.get("target_path") or "")),
            ),
        })

    return {
        "task_id": task_id,
        "base_version": payload.get("base_version"),
        "new_paths": recalculated_paths,
        "draft_groups": [{
            key: value
            for key, value in virtual.items()
            if key != "members"
        } | {
            "member_count": len(virtual["members"]),
            "members": list(virtual["members"].values()),
        } for virtual in virtual_groups.values()],
    }


def mapping_review_occurrence_path(task_id: str, source_path: str, occurrence_index: int) -> Path:
    """只解析当前审核文件中明确记录的图片或 SKU 路径。"""
    payload = load_mapping_review(task_id)
    item = next((
        candidate for candidate in payload.get("new_paths") or []
        if str(candidate.get("source_path") or "").casefold() == str(source_path or "").casefold()
    ), None)
    if item is None:
        raise ValueError("原路径不在当前审核任务中")
    occurrences = item.get("occurrences") or []
    if occurrence_index < 0 or occurrence_index >= len(occurrences):
        raise ValueError("图片路径序号无效")
    occurrence = occurrences[occurrence_index]
    raw_path = str(occurrence.get("image_path") or occurrence.get("source_file") or "").strip()
    if not raw_path:
        raise ValueError("当前记录没有可打开的图片或目录路径")
    return Path(raw_path)


def _launch_desktop_path(path: Path, *, reveal: bool) -> None:
    if os.name != "nt":
        raise ValueError("当前服务仅支持在 Windows 桌面打开路径")
    if reveal and path.is_file():
        subprocess.Popen(["explorer.exe", f"/select,{path}"])
        return
    os.startfile(str(path))  # type: ignore[attr-defined]


def open_mapping_review_occurrence(
    task_id: str,
    *,
    source_path: str,
    occurrence_index: int,
    reveal: bool = False,
) -> dict[str, Any]:
    path = mapping_review_occurrence_path(task_id, source_path, occurrence_index)
    if not path.exists():
        raise ValueError(f"路径不存在或当前电脑无法访问：{path}")
    if path.is_file() and path.suffix.casefold() not in IMAGE_SUFFIXES:
        raise ValueError("当前记录不是支持预览的图片或目录")
    _launch_desktop_path(path, reveal=reveal)
    return {"opened": True, "path": str(path), "kind": "directory" if path.is_dir() else "image"}


def open_similarity_group_member_path(
    db: Session,
    *,
    group_id: str,
    member_id: str,
    reveal: bool = False,
) -> dict[str, Any]:
    """只打开指定活动全局成员或小类规则持久化的首次电脑路径。"""
    member = db.query(SimilarityGroupMember).filter(
        SimilarityGroupMember.id == member_id,
        SimilarityGroupMember.group_id == group_id,
        SimilarityGroupMember.status == "active",
    ).first()
    raw_path = str(member.source_file or "").strip() if member else ""
    if member is None and group_id.startswith(("category-suggestion:", "major-suggestion:", "minor-suggestion:")) and member_id.startswith("category:"):
        rule_id = member_id.split(":", 2)[1]
        rule = db.query(CategoryMappingRule).filter(
            CategoryMappingRule.id == rule_id,
            CategoryMappingRule.status == "active",
            CategoryMappingRule.mode == "override",
        ).first()
        if rule is not None:
            level = str(rule.scope_level or "minor")
            expected_group_ids = {
                _category_recommendation_group_id(
                    candidate_level, str(rule.action or ACTION_MAP), str(rule.target_path or "").casefold(),
                )
                for candidate_level in ("category", level)
            }
            if group_id in expected_group_ids and (member_id.endswith(":source") or rule.source_key == rule.target_key):
                raw_path = str(rule.source_file or "").strip()
                if not raw_path and rule.origin == "migrated":
                    historical = db.query(CategoryMappingRule).filter_by(
                        major_category=rule.major_category, scope_level="major", origin="auto",
                        status="archived", source_key=rule.source_key, target_key=rule.target_key,
                        action=rule.action, mode=rule.mode,
                    ).first()
                    raw_path = str(historical.source_file or "").strip() if historical else ""
    if member is None and not raw_path:
        raise ValueError("标准组原路径不存在或已归档")
    if not raw_path:
        raise ValueError("该原路径没有记录首次出现的电脑地址")
    path = Path(raw_path)
    if not path.exists():
        raise ValueError(f"路径不存在或当前电脑无法访问：{path}")
    _launch_desktop_path(path, reveal=reveal)
    kind = "directory" if path.is_dir() else "image" if path.suffix.casefold() in IMAGE_SUFFIXES else "file"
    return {"opened": True, "path": str(path), "kind": kind}


def _project_review_snapshot(
    db: Session, payload: dict[str, Any], draft: dict[str, Any], *, task_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """只在内存应用草稿，用运行时解析器检查即将生效的映射。"""
    snapshot = deepcopy(task_snapshot) if task_snapshot is not None else _task_mapping_snapshot(db, draft)
    members = {item["source_key"]: dict(item) for item in snapshot["members"]}
    groups = {group.target_key: group for group in db.query(SimilarityGroup).all()}
    corrections = _normalized_corrections(payload, draft)
    _validate_corrected_context_values({**payload, "draft": draft}, corrections)
    path_items = _path_items_by_key(payload)
    discarded = []
    choices: dict[str, tuple[str, str]] = {}
    for raw_source, assignment in (draft.get("assignments") or {}).items():
        path_item = path_items.get(str(raw_source).casefold())
        if not path_item or not isinstance(assignment, dict):
            continue
        original = str(path_item["source_path"])
        if assignment.get("action") == "inherit" and not _inherits_base(draft):
            continue
        scope = _assignment_category_scope(assignment, path_item)
        if scope:
            source = _effective_source_path(original, corrections)
            action = str(assignment.get("action") or "inherit")
            scope_level = "minor" if scope[1] else "major"
            existing_rule = next((
                rule for rule in snapshot.get("category_rules") or []
                if rule.get("major_category") == scope[0]
                and rule.get("minor_category") == scope[1]
                and rule.get("scope_level") == scope_level
                and rule.get("source_key") == source.casefold()
            ), None)
            rules = [
                rule for rule in snapshot.get("category_rules") or []
                if not (
                    rule.get("major_category") == scope[0]
                    and rule.get("minor_category") == scope[1]
                    and rule.get("scope_level") == scope_level
                    and rule.get("source_key") == source.casefold()
                )
            ]
            if action == "inherit":
                target = str(path_item.get("inherited_target_path", path_item.get("current_target_path")) or "")
                mode = "inherit"
                mapped_action = str(path_item.get("inherited_action", path_item.get("current_action")) or ACTION_MAP)
            else:
                target, _, mapped_action = _assignment_target(db, assignment)
                mode = "override"
            unchanged = bool(
                existing_rule and existing_rule.get("mode") == mode
                and existing_rule.get("target_key") == target.casefold()
                and existing_rule.get("action") == mapped_action
            )
            rules.append({
                "id": existing_rule["id"] if unchanged else f"draft-category:{uuid.uuid5(uuid.NAMESPACE_URL, str((*scope, source.casefold())))}",
                "major_category": scope[0], "minor_category": scope[1],
                "scope_level": scope_level, "origin": "manual",
                "source_path": source, "source_key": source.casefold(),
                "mode": mode, "target_path": target, "target_key": target.casefold(),
                "action": mapped_action, "priority": existing_rule.get("priority") if unchanged else None,
            })
            snapshot["category_rules"] = rules
            continue
        if assignment.get("action") == "inherit":
            continue
        if assignment.get("action") == "discard":
            discarded.append(original)
            continue
        source = _effective_source_path(original, corrections)
        snapshot["category_rules"] = [
            rule for rule in snapshot.get("category_rules") or []
            if rule.get("source_key") != source.casefold()
        ]
        target, group_id, action = _assignment_target(db, assignment)
        existing_group = groups.get(target.casefold())
        if not group_id and existing_group and existing_group.status == "active":
            if (existing_group.action or ACTION_MAP) != action:
                raise ValueError(f"统一目标的组动作与草稿不一致：{target}")
            group_id = existing_group.id
        group_id = group_id or f"draft:{uuid.uuid5(uuid.NAMESPACE_URL, f'{action}:{target.casefold()}')}"
        key = source.casefold()
        choice = (action, target.casefold())
        if key in choices and choices[key] != choice:
            raise ValueError(f"纠正后的同一路径存在不同草稿动作：{source}")
        choices[key] = choice
        previous = members.get(key)
        if previous and previous["source_key"] == previous["target_key"] and previous["group_id"] != group_id:
            raise ValueError(f"标准路径已是其他组的统一目标，不能直接改组：{source}")
        members[key] = {
            "id": previous["id"] if previous else f"draft:{uuid.uuid5(uuid.NAMESPACE_URL, key)}",
            "source_key": key, "source_path": source, "group_id": group_id,
            "target_key": target.casefold(), "target_path": target, "action": action,
            "is_persistent": assignment.get("mapping_scope") == "persistent",
            "priority": previous.get("priority") if previous and previous["group_id"] == group_id else None,
            "delete_reason": str(assignment.get("delete_reason") or ""),
        }
        members.setdefault(target.casefold(), {
            "id": f"draft-canonical:{group_id}", "source_key": target.casefold(),
            "source_path": target, "group_id": group_id, "target_key": target.casefold(),
            "target_path": target, "action": action, "priority": None,
            "is_persistent": assignment.get("mapping_scope") == "persistent",
        })
    priorities = draft.get("priorities") or {}
    ranks: dict[str, set[int]] = defaultdict(set)
    for item in members.values():
        if item["source_key"] == item["target_key"] or item.get("action") == ACTION_DELETE:
            continue
        submitted = priorities.get(item["group_id"]) or {}
        if item["id"] in submitted:
            value = submitted[item["id"]]
            if value is not None and (isinstance(value, bool) or int(value) != value or value <= 0):
                raise ValueError("优先级必须为正整数")
            item["priority"] = value
        value = item.get("priority")
        if value is not None:
            if value <= 0 or value in ranks[item["group_id"]]:
                raise ValueError(f"相似组优先级必须为唯一正整数：{item['target_path']}")
            ranks[item["group_id"]].add(value)
    # 在分类冲突中调整继承来源的优先级，必须在当前大类/小类创建例外。
    category_rules = list(snapshot.get("category_rules") or [])
    seeds = {_category_rule_group_id(rule): rule for rule in category_rules if rule.get("mode") == "override"}
    candidates = {item["id"]: item for item in members.values()}
    candidates.update({f"category:{rule['id']}": rule for rule in category_rules})
    for group_id, submitted in priorities.items():
        seed = seeds.get(group_id)
        if not seed:
            continue
        for member_id, priority in submitted.items():
            candidate = candidates.get(member_id)
            if not candidate or candidate.get("target_key") != seed.get("target_key"):
                continue
            if member_id.startswith("category:") and _category_rule_group_id(candidate) == group_id:
                continue
            if any(
                local.get("major_category") == seed.get("major_category")
                and local.get("minor_category") == seed.get("minor_category")
                and local.get("source_key") == candidate.get("source_key")
                and local.get("mode") == "override"
                for local in category_rules
            ):
                continue
            snapshot.setdefault("category_rules", []).append({
                "id": f"draft-rank:{member_id}", "major_category": seed["major_category"], "minor_category": seed["minor_category"],
                "scope_level": seed.get("scope_level", "minor"), "origin": "manual",
                "source_path": candidate.get("source_path") or candidate["source_key"], "source_key": candidate["source_key"], "mode": "override",
                "target_path": candidate.get("target_path") or seed["target_path"], "target_key": candidate["target_key"], "action": ACTION_MAP, "priority": priority,
            })
    scoped_ranks: dict[str, set[int]] = defaultdict(set)
    for rule in snapshot.get("category_rules") or []:
        if rule.get("mode") != "override" or rule.get("action") != ACTION_MAP:
            continue
        group_id = _category_rule_group_id(rule)
        member_id = f"category:{rule['id']}"
        submitted = priorities.get(group_id) or {}
        if member_id in submitted:
            rule["priority"] = submitted[member_id]
        value = rule.get("priority")
        if value is not None:
            if type(value) is not int or value <= 0 or value in scoped_ranks[group_id]:
                raise ValueError(f"分类组优先级必须为唯一正整数：{rule['target_path']}")
            scoped_ranks[group_id].add(value)
    snapshot.update(members=list(members.values()), path_corrections=corrections,
                    value_splits=dict(draft.get("value_splits") or {}),
                    value_overrides=dict(draft.get("value_overrides") or {}), discarded_source_paths=discarded)
    return snapshot


def _snapshot_collisions(db: Session, payload: dict[str, Any], snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    paths = {}
    for context in payload.get("contexts") or []:
        for raw in context.get("parameters") or []:
            path = normalize_full_path(parameter_key(Parameter.model_validate(raw)))
            paths[path.casefold()] = path
    for context in payload.get("contexts") or []:
        label = " / ".join(filter(None, [str(context.get("table_name") or context.get("category") or ""), str(context.get("sku") or "")]))
        resolution = resolve_parameters(
            db, context.get("parameters") or [], context=label, snapshot=snapshot,
            category_scope=mapping_category_scope(db, context), sku=value_override_key(context),
        )
        for collision in resolution.collisions:
            group_id = collision["group_id"]
            if group_id not in grouped:
                scope = mapping_category_scope(db, context)
                scoped_rules = sorted([
                    item for item in snapshot.get("category_rules") or []
                    if scope and item.get("major_category") == scope[0]
                    and (item.get("scope_level") == "major" or item.get("minor_category") == scope[1])
                ], key=lambda item: 0 if item.get("scope_level") == "major" else 1)
                effective_rules: dict[str, dict[str, Any]] = {}
                for item in scoped_rules:
                    if item.get("mode") != "inherit":
                        effective_rules[item["source_key"]] = item
                scoped_members = [
                    {
                        "id": f"category:{item['id']}",
                        "source_key": item["source_key"],
                        "source_path": item.get("source_path") or item["source_key"],
                        "priority": item.get("priority"),
                    }
                    for item in effective_rules.values()
                    if item.get("mode") == "override"
                    and item.get("target_key") == collision["target_path"].casefold()
                    and item.get("source_key") != item.get("target_key")
                ]
                ranking_pool = [
                    item for item in snapshot["members"]
                    if item["target_key"] == collision["target_path"].casefold()
                    and item["source_key"] != item["target_key"]
                    and item["source_key"] not in effective_rules
                ] + scoped_members
                grouped[group_id] = {**collision, "category_scope": {"major": scope[0], "minor": scope[1]} if scope and group_id.startswith(("category:", "major:")) else None, "context": label, "context_count": 0, "sources": [], "ranking_members": [
                    {"member_id": item["id"], "source_path": item.get("source_path") or paths.get(item["source_key"], item["source_key"]), "priority": item.get("priority")}
                    for item in ranking_pool
                ]}
            entry = grouped[group_id]
            entry["context_count"] += 1
            seen = {source["member_id"] for source in entry["sources"]}
            entry["sources"].extend(source for source in collision["sources"] if source["member_id"] not in seen)
    for entry in grouped.values():
        present = {source["member_id"] for source in entry["sources"]}
        entry["ranking_members"].sort(key=lambda item: (item["member_id"] not in present, item["source_path"]))
    return list(grouped.values())


def _first_unresolved_path(db: Session, payload: dict[str, Any], snapshot: dict[str, Any]) -> str:
    for context in payload.get("contexts") or []:
        resolution = resolve_parameters(
            db, context.get("parameters") or [], snapshot=snapshot,
            category_scope=mapping_category_scope(db, context), sku=value_override_key(context),
        )
        if resolution.new_paths:
            return resolution.new_paths[0]
    return ""


def _ranked_category_groups(
    db: Session, payload: dict[str, Any], snapshot: dict[str, Any], draft: dict[str, Any],
) -> list[dict[str, Any]]:
    """已解决的分类冲突仍返回完整排序成员，供审核页继续查看和修改。"""
    ranked_ids = {
        group_id for group_id, values in (draft.get("priorities") or {}).items()
        if group_id.startswith(("major:", "category:")) and isinstance(values, dict) and values
    }
    if not ranked_ids:
        return []
    priorities = {
        **{member["id"]: member.get("priority") for member in snapshot["members"]},
        **{f"category:{rule['id']}": rule.get("priority") for rule in snapshot.get("category_rules") or []},
    }
    unranked = {
        **snapshot,
        "members": [
            {**member, "priority": None} if member["group_id"] in ranked_ids else member
            for member in snapshot["members"]
        ],
        "category_rules": [
            {**rule, "priority": None} if _category_rule_group_id(rule) in ranked_ids else rule
            for rule in snapshot.get("category_rules") or []
        ],
    }
    groups = []
    for collision in _snapshot_collisions(db, payload, unranked):
        if collision["group_id"] not in ranked_ids:
            continue
        groups.append({
            **collision,
            "ranking_members": [
                {**member, "priority": priorities.get(member["member_id"])}
                for member in collision["ranking_members"]
            ],
        })
    return groups


def _target_membership_conflicts(db: Session, payload: dict[str, Any], draft: dict[str, Any]) -> list[dict[str, str]]:
    conflicts = []
    for item in payload.get("new_paths") or []:
        key = str(item.get("assignment_key") or item["source_path"])
        assignment = (draft.get("assignments") or {}).get(key) or (draft.get("assignments") or {}).get(key.casefold()) or {}
        if assignment.get("action") in {"discard", "inherit"} or _assignment_category_scope(assignment, item) or assignment.get("group_id"):
            continue
        target = assignment.get("new_target_path")
        if not target:
            continue
        target = normalize_full_path(target)
        member = db.query(SimilarityGroupMember).options(joinedload(SimilarityGroupMember.group)).filter(
            SimilarityGroupMember.source_key == target.casefold(), SimilarityGroupMember.status == "active",
        ).first()
        if member and member.group.target_key != target.casefold():
            conflicts.append({"assignment_key": key, "source_path": item["source_path"], "target_path": target,
                              "group_id": member.group_id, "group_target_path": member.group.target_path})
    return conflicts


def _scoped_draft_conflicts(db: Session, payload: dict[str, Any], draft: dict[str, Any]) -> list[dict[str, Any]]:
    corrections = _normalized_corrections(payload, draft)
    choices: dict[tuple[str, str, str], dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    for item in payload.get("new_paths") or []:
        source = str(item["source_path"])
        key = str(item.get("assignment_key") or source)
        assignment = (draft.get("assignments") or {}).get(key)
        if not isinstance(assignment, dict):
            continue
        path_scope = _path_category_scope(item)
        action = str(assignment.get("action") or ACTION_MAP)
        scope = path_scope if action == "inherit" and path_scope else _assignment_category_scope(assignment, item)
        if not scope:
            continue
        if action == "inherit":
            decision = ("inherit", str(item.get("current_action") or ACTION_MAP), str(item.get("current_target_path") or ""))
        else:
            target, _, mapped_action = _assignment_target(db, assignment)
            decision = ("override", mapped_action, target)
        effective_source = _effective_source_path(source, corrections)
        choice_key = (*scope, effective_source.casefold())
        entry = {"assignment_key": key, "source_path": source, "effective_source_path": effective_source,
                 "mode": decision[0], "action": decision[1], "target_path": decision[2]}
        previous = choices.get(choice_key)
        if previous and (previous["mode"], previous["action"], previous["target_path"].casefold()) != (decision[0], decision[1], decision[2].casefold()):
            conflicts.append({"scope": {"major": scope[0], "minor": scope[1]},
                              "effective_source_path": effective_source, "decisions": [previous, entry]})
        else:
            choices.setdefault(choice_key, entry)
    return conflicts


def preview_mapping_collisions(db: Session, *, task_id: str, draft: dict[str, Any]) -> dict[str, Any]:
    payload = load_mapping_review(task_id)
    normalized = _draft_with_defaults(draft)
    snapshot = _project_review_snapshot(db, payload, normalized)
    return {
        "task_id": task_id,
        "base_version": payload["base_version"],
        "collisions": _snapshot_collisions(db, payload, snapshot),
        "ranking_groups": _ranked_category_groups(db, payload, snapshot, normalized),
        "target_conflicts": _target_membership_conflicts(db, payload, draft),
        "scoped_draft_conflicts": _scoped_draft_conflicts(db, payload, normalized),
        "field_plan": _projected_field_plan(db, payload, snapshot),
    }


def _assignment_target(db: Session, assignment: dict[str, Any]) -> tuple[str, str | None, str]:
    assignment_action = str(assignment.get("action") or ACTION_MAP)
    if assignment_action not in {ACTION_MAP, ACTION_DELETE}:
        raise ValueError("新原路径必须选择映射或全局删除")
    group_id = str(assignment.get("group_id") or "")
    if group_id:
        group = db.get(SimilarityGroup, group_id)
        if not group or group.status != "active":
            raise ValueError("选择的相似组已不存在，请重新审核")
        if (group.action or ACTION_MAP) != assignment_action:
            raise ValueError("选择的相似组动作已变化，请重新审核")
        return group.target_path, group.id, assignment_action
    target = normalize_full_path(assignment.get("new_target_path"))
    return target, None, assignment_action


@_serialized_review
def complete_mapping_review(
    db: Session,
    *,
    task_id: str,
    expected_version: int,
) -> dict[str, Any]:
    from schemas.task import TaskMeetingReview
    meeting = db.get(TaskMeetingReview, task_id)
    if meeting and json.loads(meeting.payload_json).get("status") in {"applied", "prepared"}:
        raise ValueError("任务有会议审核草稿，请通过会议审核完成拆值、排序并统一确认")
    payload = load_mapping_review(task_id)
    if (not payload.get("major_rule_hits_included")
            and any(str(item.get("group_id") or "").startswith("major:") for item in payload.get("decisions") or [])):
        raise ValueError("旧审核清单遗漏大类命中字段，请重新基线化后提交")
    if int(payload.get("base_version") or 0) != int(expected_version):
        raise ValueError("草稿基准版本与提交版本不一致，请先重新基线化")
    actual_version = current_mapping_version(db)
    if (payload.get("draft") or {}).get("apply_group_rules") and payload.get("group_baseline") != group_baseline(db):
        raise MappingVersionConflict("小组成员、来源规则或排序已变化，请保存草稿重新计算并核对")
    if actual_version != int(expected_version):
        raise MappingVersionConflict(f"审核基线 V{expected_version} 已过期，当前全局映射为 V{actual_version}。请点击“重新基线化”，完成后重新确认方案；刷新页面不会更新审核基线。")
    draft = _draft_with_defaults(payload.get("draft"))
    scoped_conflicts = _scoped_draft_conflicts(db, payload, draft)
    if scoped_conflicts:
        conflict = scoped_conflicts[0]
        raise ValueError(f"同一大类或小类中的原路径有不同草稿决定：{conflict['effective_source_path']}。请在审核页查看两条决定并修改。")
    target_conflicts = _target_membership_conflicts(db, payload, draft)
    if target_conflicts:
        conflict = target_conflicts[0]
        raise ValueError(f"原路径“{conflict['source_path']}”的目标“{conflict['target_path']}”已属于标准组“{conflict['group_target_path']}”。请调整这条映射：加入现有标准组、加入小类或更换目标。")
    projected = _project_review_snapshot(db, payload, draft)
    actual_collisions = _snapshot_collisions(db, payload, projected)
    if actual_collisions:
        raise ValueError(f"草稿应用后仍存在目标冲突：{actual_collisions[0]['target_path']}；请调整映射、舍弃来源或设置优先级后再提交")
    unresolved_path = _first_unresolved_path(db, payload, projected)
    if unresolved_path:
        raise ValueError(f"审核基线遗漏未处理路径：{unresolved_path}；请重新基线化后完成映射")
    if payload.get('phase') == 'fill_prewrite':
        payload['draft'] = draft
        plan = _sync_projected_field_plan(db, payload, snapshot=projected)
        _validate_field_actions(plan, payload['draft']['field_actions'])
    corrections = _normalized_corrections(payload, draft)
    _validate_corrected_context_values(payload, corrections)
    assignments = draft.get("assignments") or {}
    changes: list[dict[str, Any]] = []
    target_groups: dict[str, tuple[str, str]] = {}
    committed_effective_sources: dict[str, tuple[str, str]] = {}
    path_items = list(payload.get("new_paths") or [])
    new_paths = [str(item["source_path"]) for item in path_items]
    scoped_changes = 0
    scoped_categories: set[tuple[str, str]] = set()
    scoped_choices: dict[tuple[str, str, str], tuple[str, str, str]] = {}
    for path_item in path_items:
        source = str(path_item["source_path"])
        effective_source = _effective_source_path(source, corrections)
        assignment_key = str(path_item.get("assignment_key") or source)
        assignment = assignments.get(assignment_key) or assignments.get(assignment_key.casefold())
        if not isinstance(assignment, dict):
            raise ValueError(f"原路径尚未选择映射、删除或舍弃：{source}")
        path_scope = _path_category_scope(path_item)
        assignment_action = str((assignment or {}).get("action") or ACTION_MAP)
        scope = (
            path_scope
            if assignment_action == "inherit" and path_scope
            else _assignment_category_scope(assignment, path_item)
            if isinstance(assignment, dict)
            else None
        )
        if scope:
            if not isinstance(assignment, dict):
                raise ValueError(f"小类映射尚未确认：{scope[0]} / {scope[1]} / {source}")
            if assignment_action == "inherit":
                mode = "inherit"
                target = str(path_item.get("inherited_target_path", path_item.get("current_target_path")) or "")
                mapped_action = str(path_item.get("inherited_action", path_item.get("current_action")) or ACTION_MAP)
            else:
                target, _, mapped_action = _assignment_target(db, assignment)
                mode = "override"
            choice_key = (*scope, effective_source.casefold())
            choice = (mode, mapped_action, target.casefold())
            if choice_key in scoped_choices:
                if scoped_choices[choice_key] != choice:
                    raise ValueError(f"同一大类或小类中的原路径有不同草稿决定：{source}")
                continue
            scoped_choices[choice_key] = choice
            changes.append(_save_category_rule(
                db, path_item=path_item, scope=scope, source_path=effective_source,
                target_path=target, action=mapped_action, mode=mode, task_id=task_id,
                assignment=assignment,
            ))
            scoped_changes += 1
            scoped_categories.add(scope)
            continue
        if isinstance(assignment, dict) and assignment.get("action") == "discard":
            continue
        target, group_id, assignment_action = _assignment_target(db, assignment)
        mapping_scope = str(assignment.get("mapping_scope") or "global")
        selected_group = db.get(SimilarityGroup, group_id) if group_id else None
        if mapping_scope == "global" and selected_group and selected_group.is_persistent:
            raise ValueError(f"目标“{target}”是持久字段，请使用“加入持久”")
        if mapping_scope == "persistent" and selected_group and not selected_group.is_persistent:
            changes.append({"operation": "set_group_persistent", "group_id": group_id, "is_persistent": True})
        registration_scopes = [path_scope] if path_scope else [
            (str(item.get("major") or ""), str(item.get("minor") or ""))
            for item in path_item.get("available_category_scopes") or []
        ]
        for registration_scope in dict.fromkeys(registration_scopes):
            if not all(registration_scope):
                continue
            if not path_scope and any(
                item.get("operation") == "set_category_rule"
                and (item["major"], item["minor"]) == registration_scope
                and normalize_full_path(item["source_path"]).casefold() == effective_source.casefold()
                for item in changes
            ):
                continue
            if not path_scope and db.query(CategoryMappingRule).filter_by(
                major_category=registration_scope[0], minor_category=registration_scope[1],
                source_key=effective_source.casefold(),
            ).first():
                continue
            changes.append(_save_category_rule(
                db, path_item=path_item, scope=registration_scope, source_path=effective_source,
                target_path=target, action=assignment_action, mode="inherit", task_id=task_id,
                assignment=assignment,
            ))
            scoped_changes += 1
            scoped_categories.add(registration_scope)
        occurrences = path_item.get("occurrences") or []
        if any(item.get("source_type") == "base_sku" for item in occurrences):
            if assignment_action == ACTION_DELETE:
                raise ValueError(f"基准 SKU 字段不能删除：{source}")
        allowed_primary = {
            str(primary).strip()
            for item in occurrences
            if item.get("source_type") == "additional"
            for primary in item.get("allowed_primary") or []
            if str(primary).strip()
        }
        # 删除不产生映射目标，只有实际映射的新增参数才校验基准一级。
        if assignment_action == ACTION_MAP and allowed_primary:
            target_primary = parse_parameter_path(target)[0]
            if target_primary not in allowed_primary:
                allowed = "、".join(sorted(allowed_primary))
                raise ValueError(
                    f"映射项“{source}”的目标一级“{target_primary}”不在基准中，"
                    f"请改为：{allowed}；删除项不受此限制"
                )
        previous_choice = committed_effective_sources.get(effective_source.casefold())
        current_choice = (assignment_action, target.casefold())
        if previous_choice and previous_choice != current_choice:
            raise ValueError(f"纠正后的同一路径存在不同草稿动作：{effective_source}")
        if previous_choice:
            continue
        committed_effective_sources[effective_source.casefold()] = current_choice
        if not group_id:
            target_key = target.casefold()
            cached = target_groups.get(target_key)
            if cached:
                group_id, cached_action = cached
                if cached_action != assignment_action:
                    raise ValueError(f"同一统一目标不能同时作为映射组和删除组：{target}")
            else:
                existing_group = db.query(SimilarityGroup).filter(
                    SimilarityGroup.target_key == target_key
                ).first()
                if existing_group:
                    existing_action = str(existing_group.action or ACTION_MAP)
                    if mapping_scope == "global" and existing_group.is_persistent:
                        raise ValueError(f"目标“{target}”是持久字段，请使用“加入持久”")
                    if existing_group.status == "active" and existing_action != assignment_action:
                        raise ValueError(
                            f"统一目标已属于{('删除' if existing_action == ACTION_DELETE else '映射')}组：{target}"
                        )
                    group_id = existing_group.id
                    if existing_group.status != "active":
                        changes.append({
                            "operation": "reuse_archived_group",
                            "group_id": group_id,
                            "action": assignment_action,
                            "delete_reason": str(assignment.get("delete_reason") or ""),
                        })
                else:
                    group_id = str(uuid.uuid4())
                    changes.append({
                        "operation": "create_group",
                        "group_id": group_id,
                        "target_path": target,
                        "action": assignment_action,
                        "is_persistent": mapping_scope == "persistent",
                        "delete_reason": str(assignment.get("delete_reason") or ""),
                        "members": [],
                    })
                target_groups[target_key] = (group_id, assignment_action)
        if mapping_scope == "persistent" and group_id:
            group = db.get(SimilarityGroup, group_id)
            if group and not group.is_persistent and not any(
                item.get("operation") == "set_group_persistent" and item.get("group_id") == group_id
                for item in changes
            ):
                changes.append({"operation": "set_group_persistent", "group_id": group_id, "is_persistent": True})
        if effective_source.casefold() != target.casefold():
            existing_member = db.query(SimilarityGroupMember).filter(
                SimilarityGroupMember.source_key == effective_source.casefold(),
                SimilarityGroupMember.status == "active",
            ).first()
            if existing_member:
                if existing_member.group_id == group_id:
                    continue
                if existing_member.is_canonical:
                    raise ValueError(
                        f"标准路径已是其他组的统一目标，不能直接改组：{effective_source}"
                    )
                changes.append({
                    "operation": "move_member",
                    "member_id": existing_member.id,
                    "target_group_id": group_id,
                })
                continue
            occurrence = next(iter(occurrences), {})
            changes.append({
                "operation": "add_member",
                "group_id": group_id,
                "source_path": effective_source,
                "first_sku": str(assignment.get("first_sku") or ""),
                "source_file": str(assignment.get("source_file") or ""),
                "first_category": str(assignment.get("first_category") or occurrence.get("category") or ""),
                "first_parameter_value": str(
                    assignment.get("first_parameter_value")
                    or occurrence.get("parameter_value")
                    or ""
                ),
            })
    # 草稿成员尚无数据库 ID，按完整来源路径将优先级原子写入最终组。
    for projected_group, submitted in (draft.get("priorities") or {}).items():
        if projected_group.startswith(("category:", "major:")):
            for rule in projected.get("category_rules") or []:
                group_id = _category_rule_group_id(rule)
                if group_id == projected_group and (f"category:{rule['id']}" in submitted or str(rule["id"]).startswith("draft-rank:")):
                    changes.append({"operation": "set_category_rule", "major": rule["major_category"], "minor": rule["minor_category"],
                                    "scope_level": rule.get("scope_level", "minor"), "origin": "manual",
                                    "source_path": rule["source_path"], "target_path": rule["target_path"], "action": rule["action"],
                                    "mode": rule["mode"], "priority": rule.get("priority")})
            continue
        ranked = [item for item in projected["members"]
                  if item["group_id"] == projected_group and item["id"] in submitted
                  and item["source_key"] != item["target_key"]]
        if not ranked:
            continue
        final_group = (target_groups[ranked[0]["target_key"]][0]
                       if projected_group.startswith("draft:") else projected_group)
        changes.append({"operation": "set_priorities", "group_id": final_group,
                        "priorities_by_source": {item["source_key"]: item.get("priority") for item in ranked}})


    if draft["apply_group_rules"]:
        payload["group_orders"] = _review_group_orders(db, payload, projected)
    result = commit_changes(
        db,
        expected_version=expected_version,
        changes=changes,
        source_task_id=task_id,
        action="v5_mapping_review",
    )
    if scoped_changes and not changes:
        db.commit()
    if scoped_changes:
        invalidate_path_index(db, categories=scoped_categories)
        db.commit()
        schedule_path_index_rebuild()
    sample_observations: list[dict[str, Any]] = []
    for context in payload.get("contexts") or []:
        provenance = _image_provenance(context)
        source_file = str(
            provenance.get("long_image_path")
            or provenance.get("image_path")
            or context.get("source_file")
            or ""
        )
        parameters = apply_value_overrides(context.get("parameters") or [], draft.get("value_overrides") or {}, value_override_key(context))
        for raw_parameter in split_parameters(parameters, draft.get("value_splits") or {}):
            parameter = Parameter.model_validate(raw_parameter)
            raw_path = normalize_full_path(parameter_key(parameter))
            if (assignments.get(raw_path) or assignments.get(raw_path.casefold()) or {}).get("action") == "discard":
                continue
            corrected_path = corrections.get(raw_path.casefold())
            if corrected_path:
                primary, secondary, name = parse_parameter_path(corrected_path)
                parameter = parameter.model_copy(update={
                    "一级": primary, "二级": secondary, "参数名称": name,
                })
            sample_observations.append({
                "source_path": parameter_key(parameter),
                "parameter_value": parameter.参数值,
                "first_sku": str(context.get("sku") or ""),
                "first_category": str(context.get("table_name") or context.get("category") or ""),
                "major_category": str(context.get("major_category") or ""),
                "minor_category": str(context.get("minor_category") or context.get("table_name") or context.get("category") or ""),
                "source_file": source_file,
                "source_task_id": task_id,
            })
    capture_first_parameter_samples(db, sample_observations)
    capture_first_category_rule_samples(db, sample_observations)
    snapshot = runtime_mapping_snapshot(db)
    approved_sources = {item["source_key"] for item in projected["members"]}
    snapshot["members"] = [item for item in snapshot["members"] if item["source_key"] in approved_sources]
    approved_rules = {
        (item["major_category"], item["minor_category"], item["source_key"])
        for item in projected.get("category_rules") or []
    }
    approved_rules.update(
        (item["major"], item["minor"], normalize_full_path(item["source_path"]).casefold())
        for item in changes if item.get("operation") == "set_category_rule"
    )
    snapshot["category_rules"] = [
        item for item in snapshot["category_rules"]
        if (item["major_category"], item["minor_category"], item["source_key"]) in approved_rules
    ]
    snapshot["path_corrections"] = dict(corrections)
    snapshot["value_splits"] = dict(draft.get("value_splits") or {})
    snapshot["value_overrides"] = dict(draft.get("value_overrides") or {})
    snapshot["discarded_source_paths"] = [
        source for source in new_paths
        if (assignments.get(source) or assignments.get(source.casefold()) or {}).get("action") == "discard"
    ]
    payload["draft"] = draft
    payload["path_correction_audit"] = [
        {
            "original_path": source_item["source_path"],
            "corrected_path": corrections[source_key],
        }
        for source_key, source_item in _path_items_by_key(payload).items()
        if source_key in corrections
    ]
    payload["status"] = "completed"
    payload["committed_version"] = result["version"]
    payload["mapping_snapshot"] = snapshot
    payload["completed_at"] = datetime.now().isoformat()
    payload["updated_at"] = payload["completed_at"]
    _write(mapping_review_v5_path(task_id), payload)
    return {**result, "phase": payload.get("phase")}


def _rebase_assignment(
    db: Session,
    assignment: dict[str, Any],
    path_item: dict[str, Any],
) -> dict[str, Any] | None:
    """只保留仍可提交的映射选择，并将同目标的新建组转为当前活动标准组。"""
    action = str(assignment.get("action") or ACTION_MAP)
    if action == "inherit" and path_item.get("category_scope"):
        return {
            "action": "inherit",
            "target_path": path_item.get("inherited_target_path", path_item["current_target_path"]),
            "mapping_scope": "global",
            "category_scope": path_item["category_scope"],
        }
    if action == "discard":
        return {"action": "discard"}
    if action not in {ACTION_MAP, ACTION_DELETE}:
        return None
    occurrences = path_item.get("occurrences") or []
    if action == ACTION_DELETE and any(
        item.get("source_type") == "base_sku" for item in occurrences
    ):
        return None

    selected_group_id = str(assignment.get("group_id") or "")
    selected_group = db.get(SimilarityGroup, selected_group_id) if selected_group_id else None
    if selected_group_id:
        if (
            selected_group is None
            or selected_group.status != "active"
            or str(selected_group.action or ACTION_MAP) != action
        ):
            return None
        target = normalize_full_path(selected_group.target_path)
    else:
        target = normalize_full_path(
            assignment.get("new_target_path") or assignment.get("target_path")
        )
        if not target:
            return None
        selected_group = db.query(SimilarityGroup).filter(
            SimilarityGroup.target_key == target.casefold(),
        ).first()
        if selected_group and selected_group.status == "active":
            if str(selected_group.action or ACTION_MAP) != action:
                return None

    allowed_primary = {
        str(primary).strip()
        for occurrence in occurrences
        if occurrence.get("source_type") == "additional"
        for primary in occurrence.get("allowed_primary") or []
        if str(primary).strip()
    }

    if action == ACTION_MAP and allowed_primary and parse_parameter_path(target)[0] not in allowed_primary:
        return None

    preserved = dict(assignment)
    preserved["action"] = action
    preserved["target_path"] = target
    if selected_group and selected_group.status == "active":
        preserved["group_id"] = selected_group.id
        preserved.pop("new_target_path", None)
    else:
        preserved.pop("group_id", None)
        preserved["new_target_path"] = target
    return preserved


@lru_cache(maxsize=128)
def _writable_parameter_fields(metadata):
    fields, ambiguous = {}, set()
    for name, kind, primary, read_only in metadata:
        try:
            if kind not in TEXT_FIELD_TYPES or primary or read_only or len(parse_parameter_path(name)) != 3:
                continue
            key = normalize_full_path(name).casefold()
        except ValueError:
            continue
        if key in fields and fields[key] != name:
            ambiguous.add(key)
        fields[key] = name
    return tuple((key, name) for key, name in fields.items() if key not in ambiguous)


def _feishu_field_suggestions(payload, path_item, source_path):
    if payload.get("phase") != "fill_prewrite":
        return []
    table_ids = {str(item.get("table_id") or "") for item in path_item.get("occurrences") or []}
    if not table_ids or "" in table_ids:
        return []
    tables = {}
    for context in payload.get("contexts") or []:
        table_id = str(context.get("table_id") or "")
        if table_id not in table_ids or table_id in tables:
            continue
        metadata = tuple((_field_name(field), _field_type(field), bool(field.get("is_primary") or field.get("primary")),
                          bool(field.get("is_read_only") or field.get("read_only")))
                         for field in context.get("field_metadata") or [])
        tables[table_id] = dict(_writable_parameter_fields(metadata))
    if tables.keys() != table_ids:
        return []
    # 同一原路径会作用于多个表，只推荐这些表共有的可写参数字段。
    common = set.intersection(*(set(fields) for fields in tables.values()))
    names = next(iter(tables.values()))
    return list(_rank_feishu_fields(source_path, tuple(sorted(names[key] for key in common))))


@lru_cache(maxsize=256)
def _rank_feishu_fields(source_path, fields):
    return tuple(sorted(({"target_path": name, **path_similarity(source_path, name)} for name in fields),
                        key=lambda item: (-item["score"], item["target_path"])))


def focused_feishu_field_suggestions(task_id, draft, source_path):
    started = perf_counter()
    payload = load_mapping_review(task_id)
    loaded = perf_counter()
    if payload.get("status") == "completed":
        raise ValueError("当前映射审核已经完成")
    item = _path_items_by_key(payload).get(str(source_path or "").casefold())
    if item is None:
        raise ValueError("原路径不在当前审核任务中")
    original = str(item["source_path"])
    effective = _effective_source_path(original, _normalized_corrections(payload, draft))
    fields = _feishu_field_suggestions(payload, item, effective)
    logging.getLogger("uvicorn.error").info("feishu_field_suggestions task=%s load_seconds=%.3f rank_seconds=%.3f count=%d",
                                     task_id, loaded-started, perf_counter()-loaded, len(fields))
    return {"source_path": original, "feishu_fields": fields}


def _log_recommendation_queries(function):
    @wraps(function)
    def measured(db, *args, **kwargs):
        connection = db.connection()
        totals = {"seconds": 0.0, "count": 0}
        def before(_conn, _cursor, _statement, _parameters, context, _many):
            context._recommendation_started = perf_counter()
        def after(_conn, _cursor, _statement, _parameters, context, _many):
            totals["seconds"] += perf_counter() - context._recommendation_started
            totals["count"] += 1
        event.listen(connection, "before_cursor_execute", before)
        event.listen(connection, "after_cursor_execute", after)
        try:
            return function(db, *args, **kwargs)
        finally:
            event.remove(connection, "before_cursor_execute", before)
            event.remove(connection, "after_cursor_execute", after)
            logging.getLogger("uvicorn.error").info("mapping_suggestions_db task=%s seconds=%.3f queries=%d",
                                             kwargs.get("task_id"), totals["seconds"], totals["count"])
    return measured


@_log_recommendation_queries
def focused_mapping_review_suggestions(
    db: Session,
    *,
    task_id: str,
    draft: dict[str, Any],
    source_path: str,
    search: str = "",
    limit: int = 5,
    stage: str = "all",
    category_group_id: str = "",
) -> dict[str, Any]:
    """只计算当前原路径或其草稿标准组，避免每次编辑全量重算。"""
    if stage not in {"category", "all"}:
        raise ValueError("映射建议计算阶段无效")
    started = perf_counter()
    payload = load_mapping_review(task_id)
    loaded = perf_counter()
    if payload.get("status") == "completed":
        raise ValueError("当前映射审核已经完成")
    draft = _draft_with_defaults(draft)
    path_item = _path_items_by_key(payload).get(str(source_path or "").casefold())
    if path_item is None:
        raise ValueError("原路径不在当前审核任务中")
    original_source = str(path_item["source_path"])
    corrections = _normalized_corrections(payload, draft)
    effective_source = _effective_source_path(original_source, corrections)
    draft_virtual_groups = _build_virtual_groups(db, payload, draft)
    scopes = {
        (str(scope.get("major") or ""), str(scope.get("minor") or ""))
        for scope in [
            path_item.get("category_scope"),
            *(path_item.get("available_category_scopes") or []),
            ((draft.get("assignments") or {}).get(str(path_item.get("assignment_key") or original_source)) or {}).get("category_scope"),
        ]
        if isinstance(scope, dict) and scope.get("major")
    }
    scope_list = sorted(scopes)
    if category_group_id:
        from features.field_review.category_recommendation_groups import group_scopes
        scope_list = group_scopes(db, category_group_id, scope_list)
    category_virtual_groups = _cached_formal_recommendation(
        db, ("category-groups", tuple(scope_list)),
        lambda: _category_recommendation_groups(db, scopes=scope_list),
    )
    virtual_groups = {**category_virtual_groups, **draft_virtual_groups}
    grouped = perf_counter()
    assignment_key = str(path_item.get("assignment_key") or original_source)
    assignment = (draft.get("assignments") or {}).get(assignment_key) or (
        draft.get("assignments") or {}
    ).get(assignment_key.casefold())

    mode = "source"
    subject_path = effective_source
    current_group_id = ""
    current_suggestion: dict[str, Any] | None = None
    affected_sources = [original_source]
    if isinstance(assignment, dict) and assignment.get("action") != "discard":
        mode = "draft_group"
        subject_path = normalize_full_path(
            assignment.get("target_path")
            or assignment.get("new_target_path")
            or effective_source
        )
        requested_group_id = str(assignment.get("group_id") or "")
        current_group_id = requested_group_id or f"draft:{uuid.uuid5(uuid.NAMESPACE_URL, f'{str(assignment.get("action") or ACTION_MAP)}:{subject_path.casefold()}')}"
        current_virtual = virtual_groups.get(current_group_id)
        if current_virtual:
            affected_sources = list(dict.fromkeys(current_virtual["draft_member_sources"]))
            current_score = path_similarity(subject_path, subject_path)
            current_suggestion = {
                "group_id": current_group_id,
                "target_path": current_virtual["target_path"],
                "action": current_virtual["action"],
                "delete_reason": current_virtual["delete_reason"],
                "matched_member_path": subject_path,
                "is_draft": not bool(current_virtual["selectable_group_id"]),
                "is_current": True,
                "member_count": len(current_virtual["members"]),
                "recommendation_scope": current_virtual.get(
                    "recommendation_scope", {"type": "global"}
                ),
                "recommendation_scopes": current_virtual.get("recommendation_scopes", []),
                **current_score,
            }

    search = search.strip().casefold()[:100]
    limit = max(1, min(limit, 50))
    if stage == "category":
        global_suggestions = []
    elif search:
        pattern = f"%{search}%"
        group_ids = {
            row[0] for row in db.query(SimilarityGroup.id).filter(
                SimilarityGroup.status == "active", SimilarityGroup.target_key.like(pattern),
            ).all()
        }
        group_ids.update(row[0] for row in db.query(SimilarityGroupMember.group_id).filter(
            SimilarityGroupMember.status == "active", SimilarityGroupMember.source_key.like(pattern),
        ).distinct().all())
        matching_members = db.query(SimilarityGroupMember).options(
            joinedload(SimilarityGroupMember.group)
        ).filter(SimilarityGroupMember.status == "active", SimilarityGroupMember.group_id.in_(group_ids)).all() if group_ids else []
        global_suggestions = suggest_groups(db, subject_path, include_all=True, all_members=matching_members)
    else:
        global_suggestions = _cached_formal_recommendation(
            db, ("global-groups", subject_path, limit),
            lambda: suggest_groups(db, subject_path, limit=limit),
        )
    best_by_group = {
        str(item["group_id"]): item
        for item in global_suggestions
        if item["group_id"] != current_group_id
    }
    for virtual_id, virtual in virtual_groups.items():
        if virtual_id == current_group_id:
            continue
        candidate_scopes = virtual.get("recommendation_scopes") or []
        if candidate_scopes and not any(
            scope.get("major") == major
            and (scope.get("type") == "major" or scope.get("minor") == minor)
            for scope in candidate_scopes for major, minor in scope_list
        ):
            continue
        if stage == "category" and not candidate_scopes:
            continue
        if search and not (
            search in str(virtual["target_path"]).casefold()
            or any(search in str(member.get("source_path") or "").casefold()
                   for member in virtual["members"].values())
        ):
            continue
        best_score: dict[str, Any] | None = None
        best_member = ""
        for member in virtual["members"].values():
            member_path = str(member.get("source_path") or "")
            scored = path_similarity(subject_path, member_path)
            if best_score is None or scored["score"] > best_score["score"]:
                best_score, best_member = scored, member_path
        if best_score is None:
            continue
        candidate = {
            "group_id": virtual_id,
            "target_path": virtual["target_path"],
            "action": virtual["action"],
            "delete_reason": virtual["delete_reason"],
            "matched_member_path": best_member,
            "is_draft": not bool(virtual["selectable_group_id"]),
            "member_count": len(virtual["members"]),
            "recommendation_scope": virtual.get(
                "recommendation_scope", {"type": "global"}
            ),
            "recommendation_scopes": virtual.get("recommendation_scopes", []),
            **best_score,
        }
        previous = best_by_group.get(virtual_id)
        if previous is None or candidate["score"] >= previous.get("score", 0):
            best_by_group[virtual_id] = candidate
    ranked_suggestions = sorted(
        best_by_group.values(),
        key=lambda item: (-float(item.get("score") or 0), str(item.get("target_path") or "")),
    )
    if current_suggestion:
        duplicate = next((
            item for item in ranked_suggestions
            if item.get("is_draft")
            and item.get("action") == current_suggestion["action"]
            and str(item.get("target_path") or "").casefold() == current_suggestion["target_path"].casefold()
        ), None)
        if duplicate:
            current_virtual = virtual_groups.get(current_group_id)
            duplicate_virtual = virtual_groups.get(duplicate["group_id"])
            if current_virtual and duplicate_virtual:
                duplicate_virtual["members"].update({
                    key: member for key, member in current_virtual["members"].items()
                    if member.get("source_file") or not duplicate_virtual["members"].get(key, {}).get("source_file")
                })
            current_suggestion = {**duplicate, "is_current": True}
    global_ranked = [item for item in ranked_suggestions if not item.get("recommendation_scopes")]
    major_ranked = [item for item in ranked_suggestions if any(
        scope.get("type") == "major" for scope in item.get("recommendation_scopes") or []
    )]
    minor_ranked = [item for item in ranked_suggestions if any(
        scope.get("type") == "category" for scope in item.get("recommendation_scopes") or []
    )]
    # 三种范围独立取前 N 条；大类候选再多也不能挤掉当前小类的候选。
    suggestions = ([current_suggestion] if current_suggestion else []) + major_ranked[:limit] + minor_ranked[:limit] + global_ranked[:limit]
    visible_targets = {(str(item.get("action") or ACTION_MAP), normalize_full_path(item["target_path"]).casefold()) for item in suggestions}
    suggestions += [item for item in ranked_suggestions if item not in suggestions and
                    (str(item.get("action") or ACTION_MAP), normalize_full_path(item["target_path"]).casefold()) in visible_targets]
    # 只补齐已入选字段对应的全局组，不恢复全库评分。
    same_target_members = db.query(SimilarityGroupMember).options(joinedload(SimilarityGroupMember.group)).join(
        SimilarityGroup, SimilarityGroupMember.group_id == SimilarityGroup.id,
    ).filter(
        SimilarityGroupMember.status == "active", SimilarityGroup.status == "active",
        SimilarityGroup.target_key.in_([key[1] for key in visible_targets]),
    ).all() if visible_targets and stage == "all" else []
    same_target_suggestions: dict[str, dict[str, Any]] = {}
    for member in same_target_members:
        group = member.group
        if (str(group.action or ACTION_MAP), group.target_key) not in visible_targets:
            continue
        scored = path_similarity(subject_path, member.source_path)
        previous = same_target_suggestions.get(group.id)
        if previous is None or scored["score"] > previous["score"]:
            same_target_suggestions[group.id] = {
                "group_id": group.id, "target_path": group.target_path, "action": group.action or ACTION_MAP,
                "delete_reason": group.delete_reason or "", "matched_member_path": member.source_path,
                "recommendation_scope": {"type": "persistent" if group.is_persistent else "global"}, **scored,
            }
    suggestions += list(same_target_suggestions.values())
    # 同一最终字段只展示一次；组归属保留，实际写入仍使用代表组。
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    merged_members: dict[tuple[str, str], dict[str, Any]] = {}
    for item in suggestions:
        key = (str(item.get("action") or ACTION_MAP), normalize_full_path(item["target_path"]).casefold())
        scopes_for_item = list(item.get("recommendation_scopes") or [item.get("recommendation_scope") or {"type": "global"}])
        if not item.get("is_draft"):
            stored_group = db.get(SimilarityGroup, item["group_id"])
            if stored_group and stored_group.status == "active":
                stored_scope = {"type": "persistent" if stored_group.is_persistent else "global"}
                if stored_scope not in scopes_for_item:
                    scopes_for_item.append(stored_scope)
        members_for_item = (virtual_groups[item["group_id"]]["members"].values()
                            if item["group_id"] in virtual_groups
                            else group_detail(db, item["group_id"]).get("members") or [])
        union = merged_members.setdefault(key, {})
        for member in members_for_item:
            member_key = normalize_full_path(member["source_path"]).casefold()
            if member_key not in union or (not union[member_key].get("source_file") and member.get("source_file")):
                union[member_key] = {**member, "origin_group_id": item["group_id"]}
        previous = merged.get(key)
        all_scopes = list(previous.get("standard_scopes", [])) if previous else []
        for scope in scopes_for_item:
            if scope not in all_scopes:
                all_scopes.append(scope)
        representative = previous or item
        if previous and item.get("is_current"):
            representative = item
        elif previous and not previous.get("is_current") and previous.get("is_draft") and not item.get("is_draft"):
            representative = item
        best = max([entry for entry in (previous, item) if entry], key=lambda entry: entry["score"])
        merged[key] = {
            **representative, "score": best["score"], "levels": best["levels"],
            "matched_member_path": best["matched_member_path"],
            "standard_scopes": all_scopes,
            "recommendation_scopes": [scope for scope in all_scopes if scope.get("type") in {"major", "category"}],
            "member_count": len(union),
        }
    for key, item in merged.items():
        for member in merged_members[key].values():
            scored = path_similarity(subject_path, member["source_path"])
            if scored["score"] > item["score"]:
                item.update(scored)
                item["matched_member_path"] = member["source_path"]
    suggestions = sorted(merged.values(), key=lambda item: (not bool(item.get("is_current")), -item["score"], item["target_path"]))
    for key, item in merged.items():
        existing = virtual_groups.get(item["group_id"], {})
        virtual_groups[item["group_id"]] = {
            **existing, "group_id": item["group_id"], "target_path": item["target_path"],
            "action": item["action"], "delete_reason": item.get("delete_reason", ""),
            "selectable_group_id": existing.get("selectable_group_id", item["group_id"] if not item.get("is_draft") else ""),
            "members": merged_members[key], "draft_member_sources": existing.get("draft_member_sources", []),
            "recommendation_scope": item.get("recommendation_scope", {"type": "global"}),
            "recommendation_scopes": item["recommendation_scopes"],
        }
    visible_group_ids = {item["group_id"] for item in suggestions}
    fields_started = perf_counter()
    feishu_fields = _feishu_field_suggestions(payload, path_item, effective_source)
    finished = perf_counter()
    logging.getLogger("uvicorn.error").info("mapping_suggestions task=%s load_seconds=%.3f groups_seconds=%.3f standard_seconds=%.3f feishu_seconds=%.3f",
                                     task_id, loaded-started, grouped-loaded, fields_started-grouped, finished-fields_started)
    return {
        "task_id": task_id,
        "base_version": payload.get("base_version"),
        "source_path": original_source,
        "effective_source_path": effective_source,
        "mode": mode,
        "subject_path": subject_path,
        "current_group_id": current_group_id,
        "affected_source_paths": affected_sources,
        "suggestions": suggestions,
        "feishu_fields": feishu_fields,
        "draft_groups": [{
            key: value for key, value in virtual.items() if key not in {"members"}
        } | {
            "member_count": len(virtual["members"]),
            "members": list(virtual["members"].values()),
        } for virtual in virtual_groups.values() if virtual["group_id"] in visible_group_ids],
    }


def preview_pre_replace(
    db: Session,
    *,
    task_id: str,
    draft: dict[str, Any],
) -> dict[str, Any]:
    """按唯一一条任务级规则预览严格层级替换和标准组精确命中。"""
    payload = load_mapping_review(task_id)
    if payload.get("status") == "completed":
        raise ValueError("当前映射审核已经完成")
    draft = _draft_with_defaults(draft)
    rule = draft.get("pre_replace")
    if not isinstance(rule, dict):
        raise ValueError("请先设置一条预替换规则")
    mode = str(rule.get("mode") or "")
    if mode not in {"level1", "level1_level2", "level2", "level3", "regex"}:
        raise ValueError("预替换类型无效")
    processing_scope = str(rule.get("processing_scope") or "pending")
    if processing_scope not in {"pending", "processed", "all"}:
        raise ValueError("预替换作用范围无效")
    sku = normalize_sku(rule.get("sku"))
    if sku and not any(
        normalize_sku(occurrence.get("sku")) == sku
        for item in payload.get("new_paths") or []
        for occurrence in item.get("occurrences") or []
    ):
        raise ValueError(f"SKU {sku} 在当前待审核原路径中没有字段")

    def level(name: str, kind: str) -> str:
        value = str(rule.get(name) or "").strip()
        if not value and name.startswith("target_"):
            raise ValueError("预替换规则缺少必填的目标层级")
        return normalize_parameter_hierarchy(kind, value)

    source_level1 = level("source_level1", "一级") if mode not in {"level2", "level3", "regex"} else ""
    target_level1 = level("target_level1", "一级") if mode not in {"level2", "level3", "regex"} else ""
    source_level2 = level("source_level2", "二级") if mode not in {"level1", "level3", "regex"} else ""
    target_level2 = level("target_level2", "二级") if mode not in {"level1", "level3", "regex"} else ""
    pattern = None
    replacement = ""
    if mode == "regex":
        source_pattern = str(rule.get("source_pattern") or "")
        replacement = str(rule.get("replacement_template") or "")
        if not source_pattern or not replacement:
            raise ValueError("请填写完整路径正则和替换模板")
        if len(source_pattern) > 500 or len(replacement) > 500:
            raise ValueError("正则和替换模板不能超过 500 个字符")
        try:
            pattern = re.compile(source_pattern)
            pattern.sub(replacement, "")
        except (re.error, IndexError) as error:
            raise ValueError(f"正则或替换模板无效：{error}") from error
    excluded = {
        str(value or "").casefold()
        for value in rule.get("excluded_source_paths") or []
    }
    corrections = _normalized_corrections(payload, draft)

    members = db.query(SimilarityGroupMember).options(
        joinedload(SimilarityGroupMember.group)
    ).filter(SimilarityGroupMember.status == "active").all()
    exact_by_path = {
        member.source_key: member
        for member in members
        if member.group.status == "active"
    }
    groups_by_target = {
        group.target_key: group
        for group in db.query(SimilarityGroup).filter(
            SimilarityGroup.status == "active"
        ).all()
    }
    draft_groups_by_target: dict[str, dict[str, Any]] = {}
    draft_groups_by_member: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    standard_scope = str(rule.get("standard_scope") or "global")
    standard_category = rule.get("standard_category_scope") or {}
    if standard_scope not in {"global", "major", "category", "feishu"}:
        raise ValueError("标准路径范围无效")
    if standard_scope == 'feishu':
        config = db.query(TaskConfigSnapshot).filter_by(task_id=task_id).first()
        if (payload.get('phase') != 'fill_prewrite' or not config or config.task_type != 'fill_parameters'
                or not json.loads(config.config_json or '{}').get('rerun_by_skus')):
            raise ValueError('只有填写参数重跑任务可选择当前飞书字段范围')
        exact_by_path, groups_by_target = {}, {}
    if standard_scope in {"major", "category"}:
        if not standard_category.get("major"):
            raise ValueError("请选择标准路径所属大类")
        if standard_scope == "category" and not standard_category.get("minor"):
            raise ValueError("请选择标准路径所属小类")
        exact_by_path = {}
        groups_by_target = {}
    reference_groups = []
    for virtual_group in (_category_recommendation_groups(db, aggregate_targets=False).values() if standard_scope != 'feishu' else []):
        scope = virtual_group.get("recommendation_scope") or {"type": "global"}
        if scope["type"] != standard_scope:
            continue
        if standard_scope in {"major", "category"} and not any(
            candidate.get("type") == standard_scope
            and candidate.get("major") == standard_category.get("major")
            and (
                standard_scope == "major"
                or candidate.get("minor") == standard_category.get("minor")
            )
            for candidate in virtual_group.get("recommendation_scopes", [])
        ):
            continue
        reference_groups.append(virtual_group)
    # 所选标准先匹配，再补充任务人工已选组。
    selected_assignments = dict(draft.get("assignments") or {})
    for item in payload.get("new_paths") or []:
        key = str(item.get("assignment_key") or item.get("source_path") or "")
        assignment = selected_assignments.get(key) or {}
        if assignment.get("action") == "inherit":
            if not _inherits_base(draft):
                selected_assignments.pop(key, None)
                continue
            selected_assignments[key] = {
                **assignment,
                "action": item.get("current_action") or ACTION_MAP,
                "target_path": item.get("current_target_path") or assignment.get("target_path"),
            }
    selected_assignments = {
        key: assignment for key, assignment in selected_assignments.items()
        if (
            (standard_scope == "global" and assignment.get("mapping_scope", "global") in {"global", "persistent", ""})
            or (assignment.get("mapping_scope") == standard_scope
                and (assignment.get("category_scope") or {}).get("major") == standard_category.get("major")
                and (standard_scope == "major" or (assignment.get("category_scope") or {}).get("minor") == standard_category.get("minor")))
        )
    }
    task_groups = _build_virtual_groups(db, payload, {**draft, "assignments": selected_assignments},
                                      include_global_members=standard_scope == "global" and _inherits_base(draft))
    for virtual_group in [*reference_groups, *task_groups.values()]:
        target_key = normalize_full_path(virtual_group["target_path"]).casefold()
        draft_groups_by_target.setdefault(target_key, virtual_group)
        for virtual_member in virtual_group["members"].values():
            member_key = normalize_full_path(virtual_member["source_path"]).casefold()
            draft_groups_by_member.setdefault(member_key, (virtual_group, virtual_member))
    rows: list[dict[str, Any]] = []
    for item in payload.get("new_paths") or []:
        assignment_key = str(item.get("assignment_key") or item.get("source_path") or "")
        processed = bool((draft.get("assignments") or {}).get(assignment_key))
        if processing_scope != "all" and processed != (processing_scope == "processed"):
            continue
        if sku and not any(
            normalize_sku(occurrence.get("sku")) == sku
            for occurrence in item.get("occurrences") or []
        ):
            continue
        original = str(item.get("source_path") or "")
        effective = _effective_source_path(original, corrections)
        choices = []
        requires_choice = False
        feishu_fields = {row['target_path'] for row in _feishu_field_suggestions(payload, item, effective)} if standard_scope == 'feishu' else set()
        if mode == 'level3':
            primary, secondary, name = parse_parameter_path(effective)
            source_name = str(rule.get('source_parameter_name') or '').strip()
            target_name = str(rule.get('target_parameter_name') or name).strip()
            if source_name and source_name.casefold() != name.casefold():
                continue
            targets = feishu_fields if standard_scope == 'feishu' else {
                *[group.target_path for group in groups_by_target.values()],
                *[group['target_path'] for group in draft_groups_by_target.values()],
            }
            choices = sorted({target for target in targets if parse_parameter_path(target)[2].casefold() == target_name.casefold()})
            same_secondary = [target for target in choices if parse_parameter_path(target)[1].casefold() == secondary.casefold()]
            if same_secondary:
                choices = same_secondary
            chosen = str((rule.get('target_choices') or {}).get(assignment_key) or '')
            if chosen and chosen not in choices:
                raise ValueError(f'“{effective}”的所选完整路径已不在当前候选范围，请重新选择')
            candidate = chosen or (choices[0] if len(choices) == 1 else effective)
            requires_choice = len(choices) > 1 and not chosen
        elif pattern is not None:
            match = pattern.fullmatch(effective)
            if match is None:
                continue
            candidate = normalize_full_path(match.expand(replacement))
        else:
            primary, secondary, name = parse_parameter_path(effective)
            applies = (
                (not source_level1 or primary.casefold() == source_level1.casefold())
                and (not source_level2 or secondary.casefold() == source_level2.casefold())
            )
            if not applies:
                continue
            candidate = normalize_full_path(serialize_parameter_path([
                target_level1 if mode != "level2" else primary,
                target_level2 if mode != "level1" else secondary,
                name,
            ]))
        member = exact_by_path.get(candidate.casefold())
        group = groups_by_target.get(candidate.casefold()) or (member.group if member else None)
        group_source = "global" if group is not None else ""
        draft_group: dict[str, Any] | None = None
        draft_member: dict[str, Any] | None = None
        if group is None:
            draft_group = draft_groups_by_target.get(candidate.casefold())
            if draft_group is None:
                draft_match = draft_groups_by_member.get(candidate.casefold())
                if draft_match is not None:
                    draft_group, draft_member = draft_match
            if draft_group is not None:
                group_source = "draft"
        hit = group is not None or draft_group is not None
        feishu_hit = standard_scope == 'feishu' and candidate in feishu_fields
        if standard_scope == 'feishu':
            hit = feishu_hit
            group_source = 'feishu' if hit else ''
        if mode == 'level3' and (not choices or requires_choice):
            hit = False
        match_kind = (
            "target" if hit and (
                (group is not None and group.target_key == candidate.casefold())
                or (draft_group is not None and normalize_full_path(draft_group["target_path"]).casefold() == candidate.casefold())
            ) else "member" if hit else ""
        )
        rows.append({
            "source_path": original,
            "assignment_key": assignment_key,
            "effective_source_path": effective,
            "preview_path": candidate,
            "matched": hit,
            "match_kind": 'target' if hit and feishu_hit else match_kind if hit else '',
            "group_source": group_source,
            "matched_member_path": (
                candidate if hit and feishu_hit else member.source_path if member else group.target_path if group else
                draft_member["source_path"] if draft_member else draft_group["target_path"] if draft_group else ""
            ),
            "group_id": group.id if group else str(draft_group["group_id"]) if draft_group else "",
            "target_path": candidate if hit and feishu_hit else group.target_path if group else str(draft_group["target_path"]) if draft_group else "",
            "action": ACTION_MAP if hit and feishu_hit else str(group.action or ACTION_MAP) if group else str(draft_group["action"] or ACTION_MAP) if draft_group else "",
            "delete_reason": str(group.delete_reason or "") if group else str(draft_group["delete_reason"] or "") if draft_group else "",
            "excluded": original.casefold() in excluded,
            "selected_by_default": hit and original.casefold() not in excluded,
            "reason": "" if hit else '同名目标不唯一，请选择完整路径后重新预览' if requires_choice else '当前范围没有匹配字段',
            "candidates": choices,
            "requires_choice": requires_choice,
        })
    return {
        "task_id": task_id,
        "mode": mode,
        "rows": rows,
        "matched": sum(1 for row in rows if row["matched"]),
        "selected": sum(1 for row in rows if row["selected_by_default"]),
        "options": payload.get("pre_replace_options") or _pre_replace_options(
            db, list(payload.get("new_paths") or [])
        ),
    }


def _mark_rule_prefills(payload: dict[str, Any]) -> dict[str, Any]:
    draft = deepcopy(_draft_with_defaults(payload.get("draft")))
    rules = (payload.get("mapping_snapshot") or {}).get("category_rules") or []
    for item in payload.get("new_paths") or []:
        key = str(item.get("assignment_key") or item.get("source_path") or "")
        assignment = draft["assignments"].get(key)
        if not isinstance(assignment, dict) or assignment.get("rule_prefill"):
            continue
        scope = assignment.get("category_scope") or {}
        level = assignment.get("mapping_scope")
        if level not in {"major", "category"} or assignment.get("action") not in {ACTION_MAP, ACTION_DELETE}:
            continue
        minor = "" if level == "major" else str(scope.get("minor") or "")
        if any(
            rule.get("mode") == "override"
            and rule.get("major_category") == scope.get("major")
            and str(rule.get("minor_category") or "") == minor
            and rule.get("source_key") == str(item.get("source_path") or "").casefold()
            and rule.get("target_key") == str(assignment.get("target_path") or assignment.get("new_target_path") or "").casefold()
            and rule.get("action") == assignment.get("action")
            for rule in rules
        ):
            assignment["rule_prefill"] = True
    return draft


def _rebase_draft(
    db: Session,
    previous_draft: dict[str, Any],
    refreshed: dict[str, Any],
    *, task_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在新全局版本上保留仍有效的用户选择，丢弃已失效的选择。"""
    path_by_key = _path_items_by_key(refreshed)
    major_hit_keys = {
        str(item.get("assignment_key") or item["source_path"])
        for item in refreshed.get("new_paths") or [] if item.get("major_rule_hit")
    }
    assignments = {
        key: value
        for key, value in ((refreshed.get("draft") or {}).get("assignments") or {}).items()
        if isinstance(value, dict) and (value.get("action") == "inherit" or value.get("rule_prefill") or key in major_hit_keys)
    }
    for raw_source, raw_assignment in (previous_draft.get("assignments") or {}).items():
        if not isinstance(raw_assignment, dict):
            continue
        if raw_assignment.get("rule_prefill"):
            continue
        if raw_assignment.get("action") == "inherit" and not _inherits_base(previous_draft):
            continue
        path_item = path_by_key.get(str(raw_source or "").casefold())
        if not path_item:
            continue
        preserved = _rebase_assignment(db, raw_assignment, path_item)
        if preserved:
            assignments[str(path_item.get("assignment_key") or path_item["source_path"])] = preserved

    # 先保留人工决定；最终目标投影完成后再按实际字段清单清除失效项。
    field_actions = {key: value for key, value in (previous_draft.get("field_actions") or {}).items()
                     if value in {"create_field", "disabled"}}
    corrections: dict[str, str] = {}
    for raw_source, raw_target in (previous_draft.get("path_corrections") or {}).items():
        path_item = path_by_key.get(str(raw_source or "").casefold())
        if not path_item:
            continue
        try:
            target = normalize_full_path(raw_target)
        except ValueError:
            continue
        if str(path_item["source_path"]).casefold() != target.casefold():
            corrections[str(path_item["source_path"])] = target
    pre_replace = previous_draft.get("pre_replace")
    if isinstance(pre_replace, dict):
        pre_replace = {
            **pre_replace,
            "excluded_source_paths": [
                str(path_by_key[str(value).casefold()]["source_path"])
                for value in pre_replace.get("excluded_source_paths") or []
                if str(value).casefold() in path_by_key
            ],
        }
    else:
        pre_replace = None
    projected = _project_review_snapshot(db, refreshed, {**previous_draft, "assignments": assignments, "path_corrections": corrections}, task_snapshot=task_snapshot)
    valid_members: dict[str, set[str]] = defaultdict(set)
    for member in projected["members"]:
        if member["source_key"] != member["target_key"]:
            valid_members[member["group_id"]].add(member["id"])
    for rule in projected.get("category_rules") or []:
        if (rule.get("mode") == "override" and rule.get("action") == ACTION_MAP
                and rule.get("source_key") != rule.get("target_key")):
            valid_members[_category_rule_group_id(rule)].add(f"category:{rule['id']}")
    priorities = {
        group_id: {member_id: value for member_id, value in values.items()
                   if member_id in valid_members.get(group_id, set())}
        for group_id, values in (previous_draft.get("priorities") or {}).items()
        if group_id in valid_members and isinstance(values, dict)
    }
    return {
        "assignments": assignments,
        "priorities": priorities,
        "field_actions": field_actions,
        "path_corrections": corrections,
        "value_splits": dict(previous_draft.get("value_splits") or {}),
        "value_overrides": dict(previous_draft.get("value_overrides") or {}),
        "pre_replace": pre_replace,
        "default_mapping_scope": previous_draft.get("default_mapping_scope", "global"),
        "inherit_global_mapping": previous_draft.get("inherit_global_mapping", False),
        "inherit_persistent_mapping": previous_draft.get("inherit_persistent_mapping", True),
        "apply_major_rules": previous_draft.get("apply_major_rules", True),
        "apply_category_rules": previous_draft.get("apply_category_rules", True),
        "apply_group_rules": previous_draft.get("apply_group_rules", False),
    }


@_serialized_review
def rebase_mapping_review(
    db: Session, task_id: str, *, force_recalculate: bool = False, reset_path_decisions: bool = False,
) -> dict[str, Any]:
    previous = load_mapping_review(task_id)
    previous_draft = _mark_rule_prefills(previous)
    # 仅本次重算复用正式规则；草稿投影各自复制，避免中间修改污染后续步骤。
    base_snapshot = runtime_mapping_snapshot(db)
    task_snapshot = _task_mapping_snapshot(db, previous_draft, base_snapshot=base_snapshot)
    force_recalculate = force_recalculate or (previous_draft["apply_group_rules"] and (
        any(item.get("group_sources") for item in previous_draft["assignments"].values() if isinstance(item, dict))
        or previous.get("group_baseline") != task_snapshot.get("group_baseline")))

    def persist(refreshed):
        if (current_mapping_version(db) != base_snapshot["version"]
                or (previous_draft["apply_group_rules"] and group_baseline(db) != task_snapshot["group_baseline"])):
            raise ValueError("计算期间映射或分组规则已更新，请重新基线化；原草稿已保留")
        _write(mapping_review_v5_path(task_id), refreshed)
        return refreshed

    if reset_path_decisions:
        previous_draft["assignments"] = {}
        previous_draft["priorities"] = {}
        force_recalculate = True
    assignment_keys = {
        str(key).casefold()
        for key in ((previous.get("draft") or {}).get("assignments") or {})
    }
    retained_keys = {
        str(item.get("assignment_key") or item.get("source_path") or "").casefold()
        for item in previous.get("new_paths") or []
    }
    if (
        not force_recalculate
        and isinstance(previous.get("mapping_snapshot"), dict)
        and retained_keys
        and retained_keys.issubset(assignment_keys)
    ):
        refreshed = _refresh_retained_review(db, previous, base_snapshot=base_snapshot, task_snapshot=task_snapshot)
        projected = _project_review_snapshot(db, refreshed, refreshed["draft"], task_snapshot=task_snapshot)
        if not _first_unresolved_path(db, refreshed, projected):
            return persist(refreshed)
    serialized_contexts = previous.get("contexts") or []
    if not serialized_contexts:
        raise ValueError("旧草稿缺少审核检查点，无法重新基线化，请重新运行任务")
    contexts: list[dict[str, Any]] = []
    for raw_context in serialized_contexts:
        if not isinstance(raw_context, dict):
            continue
        context = dict(raw_context)
        context["parameters"] = [
            item if isinstance(item, Parameter) else Parameter.model_validate(item)
            for item in raw_context.get("parameters") or []
        ]
        contexts.append(context)
    if not contexts:
        raise ValueError("旧草稿缺少可用参数检查点，无法重新基线化，请重新运行任务")
    refreshed, _ = prepare_mapping_review(
        db,
        task_id=task_id,
        phase=str(previous.get("phase") or "extract_premerge"),
        contexts=contexts,
        reuse_completed=False,
        persist=False,
        initial_draft=previous_draft,
        task_snapshot=task_snapshot,
    )
    refreshed["draft"] = _rebase_draft(
        db,
        previous_draft,
        refreshed,
        task_snapshot=task_snapshot,
    )
    refreshed = _refresh_retained_review(db, refreshed, base_snapshot=base_snapshot, task_snapshot=task_snapshot)
    return persist(refreshed)


def mapping_review_completed(task_id: str) -> bool:
    try:
        return load_mapping_review(task_id).get("status") == "completed"
    except ValueError:
        return False
