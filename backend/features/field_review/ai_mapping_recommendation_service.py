"""Task-scoped AI mapping proposals; only a human apply call changes the draft."""

from __future__ import annotations

from datetime import datetime, timezone
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
from typing import Any
import uuid
from time import monotonic

from sqlalchemy import text
from sqlalchemy.orm import Session

from features.field_review import codex_app_server_client
from features.field_review.ai_evidence_service import field_evidence
from features.detail_catalog.detail_path_index_service import effective_category_map
from features.field_review.mapping_review_v5_service import (
    _review_locks, focused_mapping_review_suggestions, load_mapping_review,
    mapping_review_v5_path, save_mapping_review_draft,
)
from features.field_review.similarity_group_service import (
    current_mapping_version, normalize_full_path,
)
from schemas.task import CategoryMappingRule, DetailSkuParameter, SimilarityGroup


class RecommendationConflict(ValueError):
    """The stored proposal no longer matches the editable review snapshot."""


MAX_PATHS = 80
MAX_CONTEXT_BYTES = 280_000


def _path(task_id: str) -> Path:
    review_path = mapping_review_v5_path(task_id)
    return review_path.with_name(f"{task_id}_mapping_review_v5_ai_recommendations.json")


def _draft_hash(draft: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(
        draft, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _read(task_id: str) -> dict[str, Any] | None:
    path = _path(task_id)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) and value.get("task_id") == task_id else None


@contextmanager
def _version_guard(db: Session):
    # SQLite's native writer lock keeps rule commits out until the draft is saved.
    db.rollback()
    try:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        yield
    finally:
        db.rollback()


def _write(task_id: str, payload: dict[str, Any]) -> None:
    path = _path(task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _identity(db: Session, task_id: str) -> tuple[dict[str, Any], int, str]:
    review = load_mapping_review(task_id)
    if review.get("status") == "completed":
        raise RecommendationConflict("映射审核已完成，不能生成或套用建议")
    version = int(review.get("base_version") or 0)
    if current_mapping_version(db) != version:
        raise RecommendationConflict("全局映射版本已变化，请先重新基线化再生成建议")
    return review, version, _draft_hash(review.get("draft") or {})


def get_task_recommendations(db: Session, task_id: str) -> dict[str, Any]:
    review = load_mapping_review(task_id)
    stored = _read(task_id)
    if stored is None:
        return {
            "status": "missing", "recommendation_id": None,
            "base_version": None, "draft_sha256": None, "items": [],
        }
    current_hash = _draft_hash(review.get("draft") or {})
    actual_version = current_mapping_version(db)
    status = stored.get("status") or "ready"
    stored_version = stored.get("base_version")
    if (stored_version is None or int(stored_version) != int(review.get("base_version") or 0)
            or actual_version != int(stored_version)):
        status = "stale"
    elif status == "applied" and stored.get("applied_draft_sha256") == current_hash:
        status = "applied"
    elif stored.get("draft_sha256") != current_hash:
        status = "stale"
    return {**stored, "status": status}


def _context(db: Session, task_id: str, review: dict[str, Any], version: int,
             *, offset: int = 0) -> dict[str, Any]:
    draft = review.get("draft") or {}
    pending: list[dict[str, Any]] = []
    evidence_catalog: dict[str, dict[str, Any]] = {}
    unresolved = [item for item in review.get("new_paths") or []
                  if str(item.get("assignment_key") or item.get("source_path") or "")
                  not in (draft.get("assignments") or {})]
    for item in unresolved[offset:]:
        key = str(item.get("assignment_key") or item.get("source_path") or "")
        source = str(item.get("source_path") or "")
        if not key or not source or key in (draft.get("assignments") or {}):
            continue
        path_ref = f"path:{key}"
        evidence_catalog[path_ref] = {"type": "task_path", "source_path": source,
                                      "assignment_key": key}
        scopes = item.get("available_category_scopes") or []
        if item.get("category_scope") and item["category_scope"] not in scopes:
            scopes = [item["category_scope"], *scopes]
        entry: dict[str, Any] = {
            "assignment_key": key, "source_path": source,
            "category_scope": item.get("category_scope"),
            "available_category_scopes": scopes[:8],
            "occurrences": [{k: row.get(k) for k in ("category", "sku", "value", "parameter_value")}
                            for row in (item.get("occurrences") or [])[:3]],
            "candidates": [],
        }
        try:
            focused = focused_mapping_review_suggestions(
                db, task_id=task_id, draft=draft, source_path=key, limit=5,
            )
            for candidate in (focused.get("suggestions") or [])[:8]:
                group_id = str(candidate.get("group_id") or "")
                if not group_id:
                    continue
                reference = f"group:{group_id}"
                existing_keys = evidence_catalog.get(reference, {}).get("assignment_keys", [])
                evidence_catalog[reference] = {
                    "type": "candidate_group", "group_id": group_id,
                    "assignment_keys": [*existing_keys, key],
                    "recommendation_scopes": candidate.get("recommendation_scopes") or [],
                    "target_path": candidate.get("target_path"),
                    "matched_member_path": candidate.get("matched_member_path"),
                    "score": candidate.get("score"),
                }
                entry["candidates"].append({
                    "ref": reference, "group_id": group_id,
                    "target_path": candidate.get("target_path"),
                    "action": candidate.get("action"),
                    "recommendation_scopes": candidate.get("recommendation_scopes"),
                    "score": candidate.get("score"),
                })
        except ValueError:
            pass
        unique_scopes = [(str(scope.get("major") or ""), str(scope.get("minor") or ""))
                         for scope in scopes if isinstance(scope, dict) and scope.get("major")]
        if len(set(unique_scopes)) == 1:
            try:
                source_evidence = field_evidence(
                    db, source_path=source, major=unique_scopes[0][0],
                    minor=unique_scopes[0][1], limit=3,
                )
                for row in source_evidence.get("items") or []:
                    reference = f"evidence:{row['evidence_id']}"
                    evidence_catalog[reference] = row
                    entry.setdefault("evidence_refs", []).append(reference)
            except ValueError:
                pass
        pending.append(entry)
        if len(pending) >= MAX_PATHS:
            break
    context = {
        "task_id": task_id, "base_version": version,
        "pending_paths": pending, "evidence_catalog": evidence_catalog,
        "pending_path_total": len(unresolved),
        "instructions": "证据不足请跳过；分类例外不要改写普通全局规则。",
    }
    # Keep one request bounded even when a historical task contains large occurrences.
    while pending and len(json.dumps(context, ensure_ascii=False).encode("utf-8")) > MAX_CONTEXT_BYTES:
        removed = pending.pop()
        evidence_catalog.pop(f"path:{removed['assignment_key']}", None)
        retained_refs = {f"path:{entry['assignment_key']}" for entry in pending}
        for entry in pending:
            retained_refs.update(row["ref"] for row in entry["candidates"])
            retained_refs.update(entry.get("evidence_refs", []))
        for reference in list(evidence_catalog):
            if reference not in retained_refs:
                evidence_catalog.pop(reference)
    active_keys = {entry["assignment_key"] for entry in pending}
    active_refs = {f"path:{key}" for key in active_keys}
    for entry in pending:
        active_refs.update(row["ref"] for row in entry["candidates"])
        active_refs.update(entry.get("evidence_refs", []))
    context["evidence_catalog"] = {ref: value for ref, value in evidence_catalog.items() if ref in active_refs}
    if unresolved[offset:] and not pending:
        raise ValueError("单个字段证据超过生成大小限制，请先缩小审核任务")
    return context


def _scope(item: dict[str, Any], scope: str) -> dict[str, str] | None:
    raw = item.get("category_scope")
    options = [raw] if isinstance(raw, dict) and raw.get("major") else []
    options.extend(value for value in item.get("available_category_scopes") or []
                   if isinstance(value, dict) and value.get("major"))
    unique = {(str(value.get("major") or ""), str(value.get("minor") or "")) for value in options}
    if scope == "global":
        return None if raw else {}
    if scope == "major":
        majors = {major for major, _ in unique}
        return {"major": next(iter(majors)), "minor": ""} if len(majors) == 1 else None
    if len(unique) != 1:
        return None
    major, minor = next(iter(unique))
    return {"major": major, "minor": minor} if minor else None


def _validate_items(db: Session, review: dict[str, Any], raw: dict[str, Any],
                    catalog: dict[str, Any]) -> list[dict[str, Any]]:
    paths = {str(item.get("assignment_key") or item.get("source_path")): item
             for item in review.get("new_paths") or []}
    validated: list[dict[str, Any]] = []
    seen: set[str] = set()
    categories = effective_category_map(db)
    for suggestion in raw.get("items") or []:
        if not isinstance(suggestion, dict):
            continue
        key = str(suggestion.get("assignment_key") or "")
        path_item = paths.get(key)
        scope = str(suggestion.get("scope") or "")
        action = str(suggestion.get("action") or "")
        reason = str(suggestion.get("reason") or "").strip()[:1000]
        refs = suggestion.get("evidence_refs") or []
        if (not path_item or f"path:{key}" not in catalog or key in seen or key in (review.get("draft") or {}).get("assignments", {})
                or scope not in {"global", "major", "category"}
                or action not in {"map", "delete", "discard"}
                or (action == "discard" and path_item.get("category_scope"))
                or not reason or not isinstance(refs, list)
                or not refs or f"path:{key}" not in refs):
            continue
        category_scope = _scope(path_item, scope)
        if category_scope is None:
            continue
        group_id = str(suggestion.get("group_id") or "")
        target = str(suggestion.get("target_path") or "").strip()
        verified_refs: list[str] = []
        for ref in refs:
            if not isinstance(ref, str):
                break
            if ref == f"path:{key}":
                verified_refs.append(ref)
            elif ref.startswith("group:"):
                cited_group_id = ref.removeprefix("group:")
                cited = catalog.get(ref)
                group = db.get(SimilarityGroup, cited_group_id)
                if group and group.status == "active" and group.target_path.casefold() == target.casefold():
                    if scope == "global" and group.is_persistent:
                        break
                    catalog[ref] = {"type": "candidate_group", "group_id": group.id,
                                    "target_path": group.target_path, "action": group.action or "map"}
                elif (not cited or key not in cited.get("assignment_keys", [])
                      or str(cited.get("target_path") or "").casefold() != target.casefold()):
                    break
                verified_refs.append(ref)
            elif ref.startswith("rule:"):
                rule = db.get(CategoryMappingRule, ref.removeprefix("rule:"))
                if (not rule or rule.status != "active" or rule.mode != "override"
                        or str(rule.target_path or "").casefold() != target.casefold()
                        or (rule.action or "map") != action
                        or rule.major_category != category_scope.get("major")
                        or (scope == "category" and rule.minor_category not in {"", category_scope.get("minor")})):
                    break
                catalog[ref] = {"type": "category_rule", "rule_id": rule.id,
                                "source_path": rule.source_path, "target_path": rule.target_path,
                                "major": rule.major_category, "minor": rule.minor_category}
                verified_refs.append(ref)
            elif ref.startswith("evidence:"):
                evidence = db.get(DetailSkuParameter, ref.removeprefix("evidence:"))
                if (evidence is None or evidence.source_path.casefold() not in {
                        str(path_item["source_path"]).casefold(), target.casefold()}):
                    break
                major, minor = categories.get(evidence.sku, ("", ""))
                if category_scope and (major != category_scope["major"] or (
                        scope == "category" and minor != category_scope["minor"])):
                    break
                catalog[ref] = {**catalog.get(ref, {}), "evidence_id": evidence.id,
                                "source_path": evidence.source_path, "sku": evidence.sku,
                                "parameter_value": evidence.parameter_value or "",
                                "major": major, "minor": minor}
                verified_refs.append(ref)
            else:
                break
        else:
            refs = list(dict.fromkeys(verified_refs))
            # The for/else branch means every cited source was verified.
            pass
        if len(verified_refs) != len(refs):
            continue
        if action != "discard":
            try:
                target = normalize_full_path(target)
            except ValueError:
                continue
            if group_id:
                group = db.get(SimilarityGroup, group_id)
                if f"group:{group_id}" not in refs:
                    continue
                if group:
                    if (group.status != "active" or (group.action or "map") != action
                            or group.target_path.casefold() != target.casefold()
                            or (scope == "global" and group.is_persistent)):
                        continue
                else:
                    candidate = catalog.get(f"group:{group_id}") or {}
                    candidate_scopes = candidate.get("recommendation_scopes") or []
                    if not any(row.get("type") == scope and row.get("major") == category_scope.get("major")
                               and (scope != "category" or row.get("minor") == category_scope.get("minor"))
                               for row in candidate_scopes):
                        continue
                    group_id = ""  # Scoped virtual groups are saved as a category target, never a global group ID.
            elif scope == "global" and db.query(SimilarityGroup.id).filter(
                SimilarityGroup.status == "active",
                SimilarityGroup.target_key == target.casefold(),
            ).first():
                # Reuse the existing standard group instead of creating a duplicate.
                continue
        else:
            target, group_id = "", ""
        try:
            confidence = max(0.0, min(1.0, float(suggestion.get("confidence") or 0)))
        except (TypeError, ValueError):
            confidence = 0.0
        seen.add(key)
        validated.append({
            "assignment_key": key, "source_path": path_item["source_path"],
            "scope": scope, "action": action, "target_path": target,
            "group_id": group_id, "new_target_path": "" if group_id else target,
            "category_scope": category_scope or None,
            "reason": reason, "evidence_refs": refs, "confidence": confidence,
        })
    return validated


def generate_task_recommendations(db: Session, task_id: str) -> dict[str, Any]:
    with _review_locks[task_id]:
        review, version, draft_sha256 = _identity(db, task_id)
    offset, batch_count, rejected_count = 0, 0, 0
    items: list[dict[str, Any]] = []
    catalog: dict[str, Any] = {}
    query_tools: set[str] = set()
    deadline = monotonic() + 240
    while True:
        with _review_locks[task_id]:
            context = _context(db, task_id, review, version, offset=offset)
        if not context["pending_paths"]:
            break
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise codex_app_server_client.CodexRecommendationError("完整任务生成超时，原建议保留；请缩小任务后重试")
        raw = codex_app_server_client.generate_recommendations(context, timeout=remaining)
        query_tools.update(raw.get("query_tools_used") or [])
        validated = _validate_items(db, review, raw, context["evidence_catalog"])
        items.extend(validated)
        rejected_count += len(raw.get("items") or []) - len(validated)
        catalog.update(context["evidence_catalog"])
        offset += len(context["pending_paths"])
        batch_count += 1
        if offset >= context["pending_path_total"]:
            break
    with _review_locks[task_id], _version_guard(db):
        current, current_version, current_hash = _identity(db, task_id)
        if current_version != version or current_hash != draft_sha256:
            raise RecommendationConflict("建议生成期间审核草稿或映射版本发生变化，请重新生成")
        sheet = {
            "status": "ready", "recommendation_id": str(uuid.uuid4()),
            "task_id": task_id, "base_version": version, "draft_sha256": draft_sha256,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "items": items, "evidence_catalog": catalog,
            "pending_path_count": context["pending_path_total"], "considered_path_count": offset,
            "batch_count": batch_count, "skipped_path_count": offset - len(items),
            "rejected_item_count": rejected_count,
            "query_tools_used": sorted(query_tools),
        }
        _write(task_id, sheet)
        return sheet


def apply_task_recommendations(db: Session, task_id: str, *, recommendation_id: str,
                               selected_assignment_keys: list[str],
                               expected_base_version: int,
                               expected_draft_sha256: str) -> tuple[dict[str, Any], dict[str, Any]]:
    with _review_locks[task_id], _version_guard(db):
        review, version, draft_sha256 = _identity(db, task_id)
        sheet = _read(task_id)
        if (sheet and sheet.get("recommendation_id") == recommendation_id
                and sheet.get("status") == "applied" and sheet.get("base_version") == version
                and sheet.get("applied_draft_sha256") == draft_sha256
                and sheet.get("applied_assignment_keys") == selected_assignment_keys):
            return review, sheet
        if (not sheet or sheet.get("recommendation_id") != recommendation_id
                or sheet.get("status") != "ready"
                or version != expected_base_version or sheet.get("base_version") != version
                or draft_sha256 != expected_draft_sha256
                or sheet.get("draft_sha256") != draft_sha256):
            raise RecommendationConflict("AI 建议或审核草稿已过期，请刷新后重新生成")
        if not selected_assignment_keys or len(set(selected_assignment_keys)) != len(selected_assignment_keys):
            raise ValueError("请选择至少一条不重复的建议")
        items = {row["assignment_key"]: row for row in sheet.get("items") or []}
        if set(selected_assignment_keys) - set(items):
            raise ValueError("选择的建议不属于当前建议单")
        draft = {**review["draft"], "assignments": dict(review["draft"].get("assignments") or {})}
        for key in selected_assignment_keys:
            item = items[key]
            assignment: dict[str, Any] = {"action": item["action"]}
            if item["action"] != "discard":
                assignment.update({
                    "mapping_scope": item["scope"],
                    "target_path": item["target_path"],
                })
                if item.get("group_id"):
                    assignment["group_id"] = item["group_id"]
                else:
                    assignment["new_target_path"] = item["target_path"]
                if item.get("category_scope"):
                    assignment["category_scope"] = item["category_scope"]
            draft["assignments"][key] = assignment
        saved = save_mapping_review_draft(task_id, {**draft, "_base_version": version}, db=db)
        sheet["status"] = "applied"
        sheet["applied_assignment_keys"] = selected_assignment_keys
        sheet["applied_at"] = datetime.now(timezone.utc).isoformat()
        sheet["applied_draft_sha256"] = _draft_hash(saved.get("draft") or {})
        try:
            _write(task_id, sheet)
        except OSError:
            # Restore the prior draft if writing the approval receipt failed.
            save_mapping_review_draft(task_id, {**review["draft"], "_base_version": version}, db=db)
            raise
        return saved, sheet
