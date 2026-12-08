"""Persistent global scan proposals. Human approval records intent, never executes rules."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from time import monotonic
from threading import RLock, Thread
from typing import Any, Callable
from types import SimpleNamespace
import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session, joinedload

from config import settings
from database import SessionLocal
from features.detail_catalog.detail_path_index_service import effective_category_map
from features.field_review import codex_app_server_client
from features.field_review.approved_history_service import collect_approved_history
from features.field_review.ai_evidence_service import (
    _page, _snapshot_index, _snapshot_result, preview_field_impact, evidence_artifact_path,
)
from features.field_review.similarity_group_service import (
    MappingVersionConflict, commit_changes, current_mapping_version,
)
from schemas.task import (
    CategoryMappingRule, DetailSkuParameter, MappingVersionChange,
    SimilarityGroup, SimilarityGroupMember,
)


MAX_BATCH_SUBJECTS = 30
MAX_CONTEXT_BYTES = 220_000
BEIJING = timezone(timedelta(hours=8))
_lock = RLock()
# ponytail: one scan worker per process; use a durable worker lease for multiple backend processes.
_active: set[str] = set()
_coverage_cache: tuple[float, str, dict[str, Any]] | None = None


def _root() -> Path:
    return settings.DATA_DIR / "global_ai_review"


def _path(scan_id: str) -> Path:
    try:
        if str(uuid.UUID(scan_id)) != scan_id:
            raise ValueError()
    except (ValueError, AttributeError) as error:
        raise ValueError("巡检 ID 无效") from error
    return _root() / f"{scan_id}.json"


def _now() -> str:
    return datetime.now(BEIJING).isoformat()


def _decision_path() -> Path:
    return settings.DATA_DIR / "field_history" / "category_decisions.json"


def _gap_decision_path() -> Path:
    return settings.DATA_DIR / "field_history" / "gap_task_decisions.json"


def _history(db: Session) -> dict[str, Any]:
    history = collect_approved_history(db)
    history["delete_exceptions"] = _delete_exceptions(db)
    path = _decision_path()
    decisions = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    differences = {item["id"]: item for item in history["differences"]}
    for difference in differences.values():
        decision = decisions.get(difference["id"])
        if decision and decision.get("evidence_revision") == history["revision"]:
            difference["decision"] = decision
        elif (decision and decision.get("evidence_revision") and decision.get("choice") == "current" and
              difference.get("current_category_status") == "matched" and
              difference.get("current_category_basis") in {"excel_sku", "task_sku", "historical_minor"} and
              difference.get("current_major") and difference.get("current_minor")):
            # 差异 ID 包含任务、SKU、历史分类和当前目标；ID 仍相同证明
            # 此项曾确认的执行归属与现在的 Excel 目标完全一致。
            difference["decision"] = {**decision, "carried_forward": True}
    for row in history["rows"]:
        row["historical_major"], row["historical_minor"] = row["major"], row["minor"]
        difference = differences.get(row.get("difference_id", ""))
        decision = difference.get("decision") if difference else None
        row["category_pending"] = bool(difference and not decision)
        if decision and decision["choice"] == "current":
            row["major"], row["minor"] = row["current_major"], row["current_minor"]
    for gap in history["gaps"]:
        if gap.get("reason") == "historical_category_unknown" and differences.get(gap.get("difference_id", ""), {}).get("decision"):
            gap["resolved"] = True
    gap_path = _gap_decision_path()
    gap_decisions = json.loads(gap_path.read_text(encoding="utf-8")) if gap_path.is_file() else {}
    gaps_by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for gap in history["gaps"]:
        gaps_by_task[gap["task_id"]].append(gap)
    approved_tasks = {row["task_id"] for row in history["rows"]} | {
        task["task_id"] for task in history["tasks"] if task["approval_state"] == "mapping_approved"
    }
    allowed = {"legacy_approval_unknown", "approval_scope_pending", "legacy_category_pending"}
    for task_id, gaps in gaps_by_task.items():
        decision = gap_decisions.get(task_id)
        reasons = {gap["reason"] for gap in gaps}
        if (decision and decision.get("action") == "exclude" and task_id not in approved_tasks and
            reasons.intersection({"legacy_approval_unknown", "approval_scope_pending"}) and reasons.issubset(allowed)):
            for gap in gaps:
                gap.update(resolved=True, resolution="excluded", decision=decision)
    history["evidence_revision"] = history["revision"]
    revision_parts = [history["revision"], decisions]
    if gap_decisions:
        revision_parts.append(gap_decisions)
    history["revision"] = hashlib.sha256(json.dumps(revision_parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    tasks = {task["task_id"]: task for task in history["tasks"]}
    for gap in history["gaps"]:
        task = tasks.get(gap["task_id"])
        gap["task_name"] = task["name"] if task else "已删除"
        gap["task_status"] = task["status"] if task else "deleted"
    history["summary"] = {**history.get("counts", {}),
        "pending_difference_count": sum(not item.get("decision") for item in history["differences"]),
        "gap_count": sum(not gap.get("resolved") for gap in history["gaps"]), "evidence_row_count": len(history["rows"]),
        "delete_exception_count": len(history["delete_exceptions"]),
        "delete_group_count": sum(item["source_type"] == "group" for item in history["delete_exceptions"]),
        "delete_rule_count": sum(item["source_type"] == "category_rule" for item in history["delete_exceptions"])}
    return history


def _delete_exceptions(db: Session) -> list[dict[str, Any]]:
    """返回当前有效的删除规则；它们也会作为普通巡检来源交给 AI。"""
    items: list[dict[str, Any]] = []
    groups = db.query(SimilarityGroup).options(joinedload(SimilarityGroup.members)).filter_by(status="active", action="delete").all()
    for group in groups:
        paths = sorted(member.source_path for member in group.members if member.status == "active")
        items.append({"id": f"delete-group:{group.id}", "source_id": f"group:{group.id}", "source_type": "group", "scope": "persistent" if group.is_persistent else "global",
                      "major": "", "minor": "", "source_path": group.target_path, "source_paths": paths,
                      "member_count": len(paths), "delete_reason": group.delete_reason or "未填写原因", "is_locked": bool(group.is_locked)})
    rules = db.query(CategoryMappingRule).filter_by(status="active", action="delete").all()
    for rule in rules:
        scope = rule.scope_level or "minor"
        items.append({"id": f"delete-rule:{rule.id}", "source_id": f"rule:{rule.id}", "source_type": "category_rule", "scope": scope,
                      "major": rule.major_category, "minor": "" if scope == "major" else rule.minor_category,
                      "source_path": rule.source_path, "source_paths": [rule.source_path], "member_count": 1,
                      "delete_reason": "分类删除规则", "is_locked": False})
    return sorted(items, key=lambda item: (item["source_type"], item["major"], item["minor"], item["source_path"], item["id"]))


def history_coverage(db: Session, *, section: str = "categories", cursor: str = "", limit: int = 50, q: str = "",
                     source_path: str = "", major: str = "", minor: str = "", task_id: str = "",
                     cache: bool = False, fresh: bool = False, unresolved_only: bool = False) -> dict[str, Any]:
    if section not in {"rows", "tasks", "categories", "differences", "gaps", "delete_exceptions"}:
        raise ValueError("历史覆盖范围无效")
    with _lock:
        global _coverage_cache
        cache_key = str(settings.DATA_DIR.resolve())
        if cache and not fresh and _coverage_cache and _coverage_cache[1] == cache_key and monotonic() - _coverage_cache[0] < 180:
            history = _coverage_cache[2]
        else:
            history = _history(db)
            if cache:
                # ponytail: short UI cache; explicit refresh and approval always recheck live evidence.
                _coverage_cache = (monotonic(), cache_key, history)
        items = history[section]
        if section == "gaps" and unresolved_only:
            items = [item for item in items if not item.get("resolved")]
        if section == "categories":
            _category_proposal_coverage(db, history)
        if section == "delete_exceptions":
            _delete_proposal_coverage(db, history)
        if any((source_path, major, minor, task_id)):
            if section != "rows":
                raise ValueError("精确历史证据条件仅适用于 rows")
            items = [item for item in items if (not source_path or item["source_path"].casefold() == source_path.casefold()) and
                     (not major or item["major"] == major) and (not minor or item["minor"] == minor) and
                     (not task_id or item["task_id"] == task_id)]
        if q.strip():
            items = [item for item in items if q.strip().casefold() in json.dumps(item, ensure_ascii=False).casefold()]
        page = _page(items, cursor, limit)
        if section == "rows":
            for row in page["items"]:
                for kind in ("markdown", "image"):
                    available = _history_row_artifact(row, kind) is not None
                    row[f"{kind}_available"] = available
                    row[f"{kind}_url"] = f"/api/global-ai-review/history/evidence/{row['evidence_id']}/{kind}" if available else ""
        return {"revision": history["revision"], "summary": history["summary"], "section": section, **page}


def _latest_history_scan(db: Session, history: dict[str, Any]) -> dict[str, Any] | None:
    recent = sorted((_read(path.stem) for path in _root().glob("*.json")), key=lambda job: job["created_at"], reverse=True)
    return next((job for job in recent if job.get("history_revision") == history["revision"] and
                 job["base_version"] == current_mapping_version(db) and job["status"] == "completed"), None)


def _delete_proposal_coverage(db: Session, history: dict[str, Any]) -> None:
    latest = _latest_history_scan(db, history)
    proposals = {item["source_id"]: item for item in latest["items"]} if latest else {}
    for rule in history["delete_exceptions"]:
        proposal = proposals.get(rule["source_id"])
        rule.update(scan_id=latest["id"] if latest else "", suggestion_status=proposal["status"] if proposal else "not_scanned",
                    suggestion_action=proposal["action"] if proposal else "", suggestion_id=proposal["id"] if proposal else "")


def _category_proposal_coverage(db: Session, history: dict[str, Any]) -> None:
    ordinary = {f"group:{group.id}": {"source_paths": [member.source_path for member in group.members if member.status == "active"]}
                for group in db.query(SimilarityGroup).options(joinedload(SimilarityGroup.members)).filter_by(status="active", is_persistent=False).all()}
    by_path: dict[str, list[str]] = defaultdict(list)
    for source_id, subject in ordinary.items():
        for path in subject["source_paths"]:
            by_path[path.casefold()].append(source_id)
    combinations_by_category: dict[tuple[str, str], dict[str, set[tuple[str, str, str]]]] = defaultdict(lambda: defaultdict(set))
    for row in history["rows"]:
        path = row["source_path"].casefold()
        for source_id in by_path.get(path, []):
            combinations_by_category[row["historical_major"], row["historical_minor"]][source_id].add(
                (path, row["major"], row["minor"])
            )
    latest = _latest_history_scan(db, history)
    proposals = {item["source_id"]: item for item in latest["items"]} if latest else {}
    for category in history["categories"]:
        scope = category["major"], category["minor"]
        expected, planned, approved = set(), set(), set()
        for source_id, combinations in combinations_by_category.get(scope, {}).items():
            expected |= combinations
            item = proposals.get(source_id)
            if not item or item["status"] == "needs_evidence":
                continue
            covered = combinations if item["action"] == "migrate" else set()
            if item["action"] == "split":
                covered = {entry for entry in combinations for destination in item["destinations"] if
                    entry[0] in {path.casefold() for path in destination["source_paths"]} and entry[1] == destination["major_category"] and
                    (destination["target_scope"] == "major" or entry[2] == destination["minor_category"])}
            planned |= covered
            if item["status"] == "approved_pending_execution":
                approved |= covered
        category.update(ordinary_global_path_count=len(expected), proposed_path_count=len(planned),
                        approved_intent_path_count=len(approved), unresolved_path_count=len(expected - planned),
                        coverage_state="intent_only", scan_id=latest["id"] if latest else "")
        category["issue_count"] = sum(not gap.get("resolved") and (gap["major"], gap["minor"]) == scope for gap in history["gaps"])


def decide_categories(db: Session, *, expected_revision: str, decisions: list[dict[str, str]], source_ip: str = "") -> dict[str, Any]:
    with _lock:
        history = _history(db)
        if expected_revision != history["revision"]:
            raise MappingVersionConflict("历史证据或分类决定已变化，请刷新后重新确认")
        lookup = {item["id"]: item for item in history["differences"]}
        if not decisions or len({item["difference_id"] for item in decisions}) != len(decisions):
            raise ValueError("请选择不重复的分类差异")
        path = _decision_path()
        saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        for decision in decisions:
            difference = lookup.get(decision["difference_id"])
            choice = decision["choice"]
            if difference is None or choice not in {"historical", "current"}:
                raise ValueError("分类决定无效")
            if difference.get("current_category_status") == "conflict":
                raise ValueError("Excel 分类证据冲突，需先核对 SKU 来源")
            if choice == "historical" and difference.get("current_category_basis") in {
                "excel_sku", "task_sku", "historical_minor"
            } and difference.get("current_major") and difference.get("current_minor"):
                raise ValueError("Excel 已有对应分类，只能采用 Excel 大类小类")
            major = difference.get("historical_major" if choice == "historical" else "current_major", "")
            minor = difference.get("historical_minor" if choice == "historical" else "current_minor", "")
            if not major or not minor:
                raise ValueError("选定分类不完整，需先在原分类资料中补齐再确认")
            previous = saved.get(difference["id"], {})
            audit = previous.get("audit", []) + ([{key: value for key, value in previous.items() if key != "audit"}] if previous else [])
            saved[difference["id"]] = {"choice": choice, "time": _now(), "source_ip": source_ip,
                                        "evidence_revision": history["evidence_revision"], "audit": audit}
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        global _coverage_cache
        _coverage_cache = None
        return history_coverage(db, section="differences")


def decide_gap_tasks(db: Session, *, expected_revision: str, task_ids: list[str], source_ip: str = "") -> dict[str, Any]:
    with _lock:
        history = _history(db)
        if expected_revision != history["revision"]:
            raise MappingVersionConflict("历史证据或处理决定已变化，请刷新后重新确认")
        if not task_ids or len(task_ids) != len(set(task_ids)):
            raise ValueError("请选择不重复的历史任务")
        gaps_by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for gap in history["gaps"]:
            gaps_by_task[gap["task_id"]].append(gap)
        approved_tasks = {row["task_id"] for row in history["rows"]} | {
            task["task_id"] for task in history["tasks"] if task["approval_state"] == "mapping_approved"
        }
        allowed = {"legacy_approval_unknown", "approval_scope_pending", "legacy_category_pending"}
        for task_id in task_ids:
            gaps = gaps_by_task.get(task_id, [])
            reasons = {gap["reason"] for gap in gaps}
            if (task_id in approved_tasks or
                not reasons.intersection({"legacy_approval_unknown", "approval_scope_pending"}) or
                not reasons.issubset(allowed)):
                raise ValueError(f"任务 {task_id} 不可确认排除：需核查已批准字段或其他证据缺口")
        path = _gap_decision_path()
        saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        changed = False
        for task_id in task_ids:
            previous = saved.get(task_id, {})
            if previous.get("action") == "exclude" and all(gap.get("resolution") == "excluded" for gap in gaps_by_task[task_id]):
                continue
            audit = previous.get("audit", []) + ([{key: value for key, value in previous.items() if key != "audit"}] if previous else [])
            saved[task_id] = {"action": "exclude", "time": _now(), "source_ip": source_ip,
                              "evidence_revision": history["evidence_revision"], "audit": audit}
            changed = True
        if changed:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            try:
                temporary.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            global _coverage_cache
            _coverage_cache = None
        return history_coverage(db, section="gaps", unresolved_only=True)


def _history_row_artifact(row: dict[str, Any], kind: str) -> Path | None:
    if kind not in {"markdown", "image"}:
        raise ValueError("历史证据文件类型无效")
    sources = [row.get("source_file", ""), row.get("markdown_file" if kind == "markdown" else "image_file", ""),
               *row.get("artifact_source_files", [])]
    matches = set()
    for source in sources:
        if source:
            path = evidence_artifact_path(SimpleNamespace(source_task_id=row["task_id"], source_file=source), kind)
            if path:
                matches.add(path)
    return next(iter(matches)) if len(matches) == 1 else None


def history_artifact(db: Session, evidence_id: str, kind: str) -> Path:
    row = next((row for row in _history(db)["rows"] if row["evidence_id"] == evidence_id), None)
    if row is None:
        raise LookupError("历史证据不存在")
    path = _history_row_artifact(row, kind)
    if path is None:
        raise LookupError("历史原文件缺失或无法确认任务归属")
    return path


def _write(job: dict[str, Any]) -> None:
    path = _path(job["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read(scan_id: str) -> dict[str, Any]:
    path = _path(scan_id)
    if not path.is_file():
        raise LookupError("巡检不存在")
    job = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(job, dict) or job.get("id") != scan_id:
        raise ValueError("巡检记录损坏")
    if job.get("status") in {"queued", "running"} and scan_id not in _active:
        job.update(status="failed", error="服务已重启，巡检中断；可重试并从已完成批次续跑", updated_at=_now())
        _write(job)
    return job


def _summary(job: dict[str, Any]) -> dict[str, Any]:
    return {**{key: value for key, value in job.items() if key not in {"subjects", "batches", "items"}},
            "item_count": len(job["items"]),
            "approved_count": sum(item["status"] == "approved_pending_execution" for item in job["items"])}


def list_scans(*, cursor: str = "", limit: int = 50) -> dict[str, Any]:
    with _lock:
        jobs = [_summary(_read(path.stem)) for path in _root().glob("*.json")]
    jobs.sort(key=lambda job: job["created_at"], reverse=True)
    return _page(jobs, cursor, limit)


def get_scan(scan_id: str, *, cursor: str = "", limit: int = 50, scope: str = "all",
             view: str = "all", action: str = "all", q: str = "") -> dict[str, Any]:
    with _lock:
        if scope not in {"all", "global", "persistent", "major", "minor", "insufficient"}:
            raise ValueError("建议范围无效")
        if view not in {"all", "pending", "approved", "insufficient"} or action not in {"all", "migrate", "merge", "split"}:
            raise ValueError("建议筛选无效")
        if len(q) > 200:
            raise ValueError("搜索词不能超过 200 字符")
        job = _read(scan_id)
        items = [item for item in job["items"] if scope == "all" or
                 (item["status"] == "needs_evidence" if scope == "insufficient" else item["source_scope"] == scope)]
        counts = {"pending": sum(item["status"] == "pending" and item["action"] != "insufficient" for item in items),
                  "approved": sum(item["status"] == "approved_pending_execution" for item in items),
                  "insufficient": sum(item["status"] == "needs_evidence" for item in items),
                  "migrate": sum(item["action"] == "migrate" for item in items),
                  "merge": sum(item["action"] == "merge" for item in items)}
        counts["split"] = sum(item["action"] == "split" for item in items)
        query = q.strip().casefold()
        items = [item for item in items if
                 (view == "all" or (view == "pending" and item["status"] == "pending" and item["action"] != "insufficient") or
                  (view == "approved" and item["status"] == "approved_pending_execution") or
                  (view == "insufficient" and item["status"] == "needs_evidence")) and
                 (action == "all" or item["action"] == action) and
                 (not query or query in " ".join(str(item.get(key, "")) for key in
                     ("source_path", "target_path", "major_category", "minor_category", "reason" )).casefold() or
                  any(query in " ".join(str(destination.get(key, "")) for key in
                      ("target_path", "major_category", "minor_category")).casefold() for destination in item.get("destinations", [])) or
                  any(query in path.casefold() for path in item.get("source_paths", [])))]
        return {**_summary(job), **_page(items, cursor, limit), "counts": counts}


def _subjects(db: Session, history: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Keep all approved historical paths and classifications, including superseded SKU rows."""
    if history is None:
        categories = effective_category_map(db)
        history = {"gaps": [], "rows": [{"evidence_id": row.id, "source_path": row.source_path, "sku": row.sku,
            "value": row.parameter_value or "", "major": categories.get(row.sku, ("", ""))[0],
            "minor": categories.get(row.sku, ("", ""))[1], "source_task_id": row.source_task_id or "",
            "source_table_name": row.source_table_name or ""}
            for row in db.query(DetailSkuParameter).order_by(DetailSkuParameter.id).all()]}
    evidence: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in history["rows"]:
        evidence[row["source_path"].casefold()].append(row)
    subjects = []
    groups = db.query(SimilarityGroup).options(joinedload(SimilarityGroup.members)).filter_by(status="active").all()
    for group in groups:
        members = sorted((member for member in group.members if member.status == "active"), key=lambda member: member.source_key)
        subjects.append({
            "source_id": f"group:{group.id}", "source_scope": "persistent" if group.is_persistent else "global",
            "source_path": group.target_path, "source_paths": [member.source_path for member in members],
            "target_path": group.target_path, "action": group.action or "map", "major_category": "", "minor_category": "",
            "members": [{"id": member.id, "source_path": member.source_path, "is_canonical": bool(member.is_canonical)} for member in members],
            "fixed": bool(getattr(group, "is_locked", False)),
        })
    for rule in db.query(CategoryMappingRule).filter_by(status="active").all():
        subjects.append({
            "source_id": f"rule:{rule.id}", "source_scope": rule.scope_level or "minor",
            "source_path": rule.source_path, "source_paths": [rule.source_path],
            "target_path": rule.target_path or rule.source_path, "action": rule.action or "map",
            "mode": rule.mode, "major_category": rule.major_category,
            "minor_category": rule.minor_category if rule.scope_level != "major" else "", "members": [],
        })
    for subject in subjects:
        rows = [row for path in subject["source_paths"] for row in evidence[path.casefold()]]
        # Category subjects only count the effective category where the rule applies.
        if subject["source_scope"] in {"major", "minor"}:
            rows = [row for row in rows if row["major"] == subject["major_category"] and
                    (subject["source_scope"] == "major" or row["minor"] == subject["minor_category"])]
        by_sku = {(row["sku"], row["major"], row["minor"]): row for row in rows}
        counts = Counter((row["major"], row["minor"]) for row in by_sku.values())
        covered = {row["source_path"].casefold() for row in rows}
        subject["evidence_summary"] = {
            "sku_count": len(by_sku),
            "categories": [{"major": major, "minor": minor, "sku_count": count} for (major, minor), count in sorted(counts.items())],
            "unclassified_sku_count": sum(not row["major"] or not row["minor"] for row in by_sku.values()),
            "unobserved_source_paths": [path for path in subject["source_paths"] if path.casefold() not in covered],
            "examples": rows[:12], "example_count": min(len(rows), 12), "evidence_row_count": len(rows),
            "path_categories": [{"source_path": path, "major": major, "minor": minor}
                for path, major, minor in sorted({(row["source_path"], row["major"], row["minor"]) for row in rows})],
            "pending_difference_count": sum(bool(row.get("category_pending")) for row in rows),
            "historical_action_conflict_count": sum(row.get("mapping_action", subject["action"]) != subject["action"] for row in rows),
            "historical_scope_conflict_count": sum(row.get("historical_scope", subject["source_scope"]) != subject["source_scope"] for row in rows),
            "historical_target_conflict_count": sum(row.get("mapping_action") == "map" and
                str(row.get("historical_target_path") or "").casefold() != subject["target_path"].casefold() for row in rows),
            "history_gap_count": sum(not gap.get("resolved") and (not gap.get("row_ids") or
                bool(set(gap["row_ids"]) & {row["evidence_id"] for row in rows})) for gap in history["gaps"]),
        }
        subject["history_evidence_ids"] = [row["evidence_id"] for row in rows]
        subject["history_evidence_categories"] = {row["evidence_id"]: [row["source_path"], row["major"], row["minor"]] for row in rows}
        subject["evidence_fingerprint"] = hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    subjects.sort(key=lambda subject: subject["source_id"])
    return subjects


def _batches(subjects: list[dict[str, Any]]) -> list[list[str]]:
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for subject in subjects:
        amount = len(json.dumps(subject, ensure_ascii=False).encode("utf-8"))
        if amount > MAX_CONTEXT_BYTES:
            raise ValueError(f"字段组证据超过单批限制，请先拆分组：{subject['source_id']}")
        if current and (len(current) >= MAX_BATCH_SUBJECTS or size + amount > MAX_CONTEXT_BYTES):
            batches.append(current)
            current, size = [], 0
        current.append(subject["source_id"])
        size += amount
    if current:
        batches.append(current)
    return batches


def create_scan(db: Session, *, source_ip: str = "", trigger: str = "manual", week_key: str = "",
                model: str = "gpt-6-sol", effort: str = "high", history_mode: bool = False) -> dict[str, Any]:
    with _lock:
        if _active:
            raise MappingVersionConflict("已有巡检正在运行，请等待完成或重试失败的巡检")
        if week_key and any(job.get("week_key") == week_key for job in list_scans(limit=100000)["items"]):
            raise MappingVersionConflict("本周巡检已经创建")
        version = current_mapping_version(db)
        if not isinstance(model, str) or not model or len(model) > 100 or effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
            raise ValueError("模型或思考强度无效")
        history = _history(db) if history_mode else None
        subjects = _subjects(db, history)
        batches = _batches(subjects)
        if current_mapping_version(db) != version:
            raise MappingVersionConflict("取证时规则发生变化，请重新扫描")
        job = {"id": str(uuid.uuid4()), "status": "queued", "base_version": version,
               "created_at": _now(), "updated_at": _now(), "trigger": trigger, "source_ip": source_ip,
               "week_key": week_key, "error": "", "subjects": subjects, "batches": batches,
               "items": [], "query_tools_used": [],
               "model": model, "effort": effort, "actual_model": "", "actual_effort": "",
               "history_mode": history_mode,
               "history_revision": history["revision"] if history else "",
               "history_coverage": history["summary"] if history else {},
               "audit": [{"action": "scan_created", "time": _now(), "source_ip": source_ip, "trigger": trigger}],
               "progress": {"total_subjects": len(subjects), "processed_subjects": 0,
                            "total_batches": len(batches), "completed_batches": 0}}
        _write(job)
        _active.add(job["id"])
        return _summary(job)


def retry_scan(db: Session, scan_id: str, *, source_ip: str = "") -> dict[str, Any]:
    with _lock:
        job = _read(scan_id)
        if _active or job["status"] == "completed":
            raise MappingVersionConflict("巡检运行中或已经完成")
        _check_version(db, job, job["base_version"])
        job.update(status="queued", error="", updated_at=_now())
        job["audit"].append({"action": "retry", "time": _now(), "source_ip": source_ip})
        _write(job)
        _active.add(scan_id)
        return _summary(job)


def _check_version(db: Session, job: dict[str, Any], expected_version: int) -> None:
    current = current_mapping_version(db)
    if expected_version != job["base_version"] or current != job["base_version"]:
        raise MappingVersionConflict(f"建议版本 V{job['base_version']} 已过期，当前 V{current}，请重新扫描")
    if job.get("history_revision") and _history(db)["revision"] != job["history_revision"]:
        raise MappingVersionConflict("已批准历史证据或分类决定发生变化，请重新扫描")


def _insufficient(job: dict[str, Any], source: dict[str, Any], reason: str) -> dict[str, Any]:
    return _item(job, source, {"action": "insufficient", "target_scope": "none", "target_id": "",
                             "reason": reason, "confidence": 0, "evidence_refs": [source["source_id"]]})


def _item(job: dict[str, Any], source: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
    identity = "\0".join((job["id"], source["source_id"], str(proposal["action"])))
    return {"id": hashlib.sha256(identity.encode()).hexdigest()[:24],
            **{key: source[key] for key in ("source_id", "source_scope", "source_path", "source_paths", "target_path", "evidence_summary")},
            "action": proposal["action"], "target_scope": proposal.get("target_scope", "none"),
            "mapping_action": source["action"],
            "target_id": proposal.get("target_id", ""), "major_category": proposal.get("major_category", ""),
            "minor_category": proposal.get("minor_category", ""), "reason": str(proposal.get("reason", ""))[:4000],
            "confidence": float(proposal.get("confidence", 0)), "evidence_refs": proposal.get("evidence_refs", []),
            "fixed": source.get("fixed", False), "destinations": proposal.get("destinations", []),
            "unresolved": proposal.get("unresolved", []),
            "status": "needs_evidence" if proposal["action"] == "insufficient" else "pending"}


def _validate_item(db: Session, job: dict[str, Any], source: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
    if set(proposal) - {"source_id", "action", "target_scope", "major_category", "minor_category", "target_id", "reason", "evidence_refs", "confidence", "destinations", "unresolved"}:
        raise ValueError("建议包含未授权操作字段")
    if proposal.get("action") not in {"migrate", "merge", "insufficient", "split"}:
        raise ValueError("建议操作无效")
    if proposal.get("action") not in {"split", "insufficient"} and (proposal.get("destinations") or proposal.get("unresolved")):
        raise ValueError("仅拆分建议允许分类去向与待判定列表")
    if not isinstance(proposal.get("reason"), str) or not proposal["reason"].strip():
        raise ValueError("缺少证据理由")
    confidence = proposal.get("confidence", 0)
    if type(confidence) not in {int, float} or not 0 <= confidence <= 1:
        raise ValueError("置信度无效")
    refs = proposal.get("evidence_refs")
    if not isinstance(refs, list) or not refs or len(refs) > 100 or not all(isinstance(ref, str) for ref in refs):
        raise ValueError("缺少证据引用")
    lookup = {subject["source_id"]: subject for subject in job["subjects"]}
    target = lookup.get(proposal.get("target_id"))
    related_paths = {path.casefold() for subject in (source, target) if subject for path in subject["source_paths"]}
    categories = effective_category_map(db) if source["source_scope"] in {"major", "minor"} else {}
    for ref in refs:
        if ref in {source["source_id"], proposal.get("target_id")}:
            continue
        if ref.startswith("history:"):
            if ref not in {eid for subject in (source, target) if subject for eid in subject.get("history_evidence_ids", [])}:
                raise ValueError("引用了不相关的已批准历史证据")
            continue
        if not ref.startswith("evidence:"):
            raise ValueError("引用不是本建议相关组/规则/参数证据")
        row = db.get(DetailSkuParameter, ref.removeprefix("evidence:"))
        if row is None or row.source_path.casefold() not in related_paths:
            raise ValueError("引用了不相关的参数证据")
        if source["source_scope"] in {"major", "minor"}:
            category = categories.get(row.sku, ("", ""))
            if category[0] != source["major_category"] or (source["source_scope"] == "minor" and category[1] != source["minor_category"]):
                raise ValueError("参数证据不属于建议的分类范围")
    item = _item(job, source, proposal)
    if item["action"] == "insufficient":
        item.update(target_scope="none", target_id="")
        return item
    if source.get("fixed") or (target and target.get("fixed")):
        raise ValueError("人工持久规则固定目标和范围，需先在规则页明确解除固定；不能普通批量整合")
    if job.get("history_mode"):
        required = [source, target] if item["action"] == "merge" else [source]
        for subject in required:
            if not subject or not any(ref in subject.get("history_evidence_categories", {}) for ref in refs if ref.startswith("history:")):
                raise ValueError("迁移或整合须分别引用来源和目标的已批准历史参数证据")
    summary = source["evidence_summary"]
    if summary.get("pending_difference_count") or summary.get("history_gap_count"):
        raise ValueError("相关已批准历史存在分类差异或产物缺口，需人工确认并补齐后再推荐迁移")
    if any(summary.get(key) for key in ("historical_action_conflict_count", "historical_scope_conflict_count", "historical_target_conflict_count")):
        raise ValueError("已批准历史的动作、职责或目标与当前规则不一致，需单独人工确认，不能随全局组批量迁移")
    if summary["unclassified_sku_count"] or summary["unobserved_source_paths"] or not summary["sku_count"]:
        raise ValueError("来源成员缺少目录证据或 SKU 分类，保留待判定")
    if item["action"] == "split":
        return _validate_split(source, item)
    if item["action"] == "migrate":
        if source["source_scope"] != "global" or item["target_scope"] not in {"persistent", "major", "minor"} or item["target_id"]:
            raise ValueError("只能迁移普通全局组，且不能指定任意目标组")
        categories = summary["categories"]
        if item["target_scope"] == "persistent":
            if len({category["major"] for category in categories}) < 2:
                raise ValueError("持久职责缺少跨大类证据")
            item.update(major_category="", minor_category="")
        elif item["target_scope"] == "major":
            if not item["major_category"] or any(category["major"] != item["major_category"] for category in categories) or len(categories) < 2:
                raise ValueError("大类职责需要同一大类内多个小类证据")
            item["minor_category"] = ""
        elif not item["major_category"] or not item["minor_category"] or any(
            (category["major"], category["minor"]) != (item["major_category"], item["minor_category"]) for category in categories
        ) or summary["sku_count"] < 2:
            raise ValueError("小类职责需要同一小类多个 SKU 的完整证据")
    else:
        if target is None or target["source_id"] == source["source_id"]:
            raise ValueError("整合目标不存在")
        if source["source_scope"] != target["source_scope"] or (source["major_category"], source["minor_category"]) != (target["major_category"], target["minor_category"]):
            raise ValueError("整合必须处于同一持久/全局/大类/小类范围")
        if source["action"] != target["action"] or source.get("mode", "override") != "override" or target.get("mode", "override") != "override":
            raise ValueError("动作或继承模式不同，不能直接整合")
        target_summary = target["evidence_summary"]
        if target_summary.get("pending_difference_count") or target_summary.get("history_gap_count"):
            raise ValueError("整合目标的已批准历史存在分类差异或产物缺口，需先人工确认")
        if any(target_summary.get(key) for key in ("historical_action_conflict_count", "historical_scope_conflict_count", "historical_target_conflict_count")):
            raise ValueError("整合目标的已批准历史动作、职责或目标与当前规则不一致，需单独人工确认")
        if not target_summary["sku_count"] or target_summary["unclassified_sku_count"] or target_summary["unobserved_source_paths"]:
            raise ValueError("目标缺少完整参数/分类证据，不能仅凭名称整合")
        item.update(target_scope=target["source_scope"], target_path=target["target_path"],
                    major_category=target["major_category"], minor_category=target["minor_category"])
    return item


def _validate_split(source: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    if source["source_scope"] != "global" or source["action"] not in {"map", "delete"} or item["target_id"]:
        raise ValueError("只能拆分普通全局组，且不能指定任意目标组")
    destinations, unresolved = item["destinations"], item["unresolved"]
    if not isinstance(destinations, list) or not destinations or len(destinations) > 500 or not isinstance(unresolved, list):
        raise ValueError("拆分方案必须给出分类去向")
    expected = {(entry["source_path"].casefold(), entry["major"], entry["minor"])
                for entry in source["evidence_summary"]["path_categories"]}
    paths = {path.casefold() for path in source["source_paths"]}
    covered = set()
    normalized = []
    for destination in destinations:
        if not isinstance(destination, dict) or set(destination) != {"source_paths", "target_scope", "target_path", "major_category", "minor_category", "evidence_refs"}:
            raise ValueError("拆分去向包含未授权字段或缺少字段")
        scope, major, minor = destination["target_scope"], destination["major_category"], destination["minor_category"]
        if scope not in {"major", "minor"} or not isinstance(major, str) or not major or not isinstance(minor, str) or (scope == "minor" and not minor) or (scope == "major" and minor):
            raise ValueError("拆分分类范围无效")
        target_path = destination["target_path"]
        from features.review_data.mapping_excel import normalize_mapping_path
        from features.shared.parameter_path import parse_parameter_path
        if not isinstance(target_path, str) or target_path != normalize_mapping_path(target_path) or len(parse_parameter_path(target_path)) != 3:
            raise ValueError("拆分目标需要完整规范的三级路径")
        if source["action"] == "delete" and target_path.casefold() != source["target_path"].casefold():
            raise ValueError("删除规则拆分须保留当前字段作为占位目标，不能借机恢复映射")
        source_paths = destination["source_paths"]
        if not isinstance(source_paths, list) or not source_paths or not all(isinstance(path, str) and path.casefold() in paths for path in source_paths) or len({path.casefold() for path in source_paths}) != len(source_paths):
            raise ValueError("拆分包含不属于原组的路径")
        refs = destination["evidence_refs"]
        if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref in {source["source_id"], *source.get("history_evidence_ids", [])} for ref in refs):
            raise ValueError("拆分去向缺少相关已批准历史证据")
        if not any(ref.startswith("history:") for ref in refs):
            raise ValueError("每个拆分去向须引用具体已批准历史参数证据")
        combinations = {entry for entry in expected if entry[0] in {path.casefold() for path in source_paths} and entry[1] == major and (scope == "major" or entry[2] == minor)}
        if not combinations or covered & combinations:
            raise ValueError("拆分去向不在历史分类范围或重复覆盖同一原路径分类")
        if any(not any(entry[0] == path.casefold() for entry in combinations) for path in source_paths):
            raise ValueError("拆分去向含无该分类证据的原路径")
        for ref in refs:
            if ref.startswith("history:"):
                ref_path, ref_major, ref_minor = source["history_evidence_categories"][ref]
                if (ref_path.casefold(), ref_major, ref_minor) not in combinations:
                    raise ValueError("拆分去向引用了其他分类或其他原路径证据")
        covered |= combinations
        normalized.append(destination)
    for entry in unresolved:
        if not isinstance(entry, dict) or set(entry) != {"source_path", "major_category", "minor_category", "reason"} or not isinstance(entry["reason"], str) or not entry["reason"].strip():
            raise ValueError("未判定项缺少分类、原路径或理由")
        key = (entry["source_path"].casefold(), entry["major_category"], entry["minor_category"])
        if key not in expected or key in covered:
            raise ValueError("未判定项与拆分去向重复或不属于历史覆盖")
        covered.add(key)
    if covered != expected:
        raise ValueError("拆分遗漏已批准历史品类或原路径，不能归档旧全局组")
    item.update(target_scope="none", destinations=normalized,
                status="needs_evidence" if unresolved else "pending")
    return item


def run_scan(scan_id: str, *, session_factory: Callable = SessionLocal, generator: Callable | None = None) -> None:
    generator = generator or codex_app_server_client.generate_recommendations
    try:
        with _lock:
            _active.add(scan_id)
            job = _read(scan_id)
            job.update(status="running", updated_at=_now())
            _write(job)
        lookup = {subject["source_id"]: subject for subject in job["subjects"]}
        for batch_ids in job["batches"][job["progress"]["completed_batches"]:]:
            with session_factory() as db:
                _check_version(db, job, job["base_version"])
            response = generator({"mode": "global", "base_version": job["base_version"],
                                  "scan_subjects": [lookup[source_id] for source_id in batch_ids],
                                  "coverage": {"total_subjects": len(lookup), "batch_subjects": len(batch_ids)},
                                  "history_revision": job.get("history_revision", ""),
                                  "evidence_basis": "all approved mapping history; category discrepancies require explicit human decisions; not all registered Feishu tables"},
                                 timeout=240, model=job.get("model", "gpt-6-sol"), effort=job.get("effort", "high"))
            if not isinstance(response, dict) or not isinstance(response.get("items"), list):
                raise ValueError("Codex 返回的全局建议格式无效")
            proposals = {}
            for proposal in response["items"]:
                if not isinstance(proposal, dict) or proposal.get("source_id") not in batch_ids or proposal["source_id"] in proposals:
                    raise ValueError("Codex 返回重复或未授权的巡检来源")
                proposals[proposal["source_id"]] = proposal
            items = []
            with session_factory() as db:
                _check_version(db, job, job["base_version"])
                for source_id in batch_ids:
                    source = lookup[source_id]
                    if source_id not in proposals:
                        items.append(_insufficient(job, source, "AI 未给出足够依据，保留待判定；可查询原路径 MD/图片再人工处理"))
                        continue
                    try:
                        items.append(_validate_item(db, job, source, proposals[source_id]))
                    except (ValueError, TypeError, KeyError) as error:
                        items.append(_insufficient(job, source, str(error)))
            with _lock:
                job["items"].extend(items)
                for key in ("model", "effort"):
                    actual = response.get(f"actual_{key}")
                    if actual and actual != job.get(key):
                        raise ValueError("实际模型或思考强度与人工选择不一致，拒绝静默替换")
                    if actual:
                        job[f"actual_{key}"] = actual
                job["query_tools_used"] = sorted(set(job["query_tools_used"]) | set(response.get("query_tools_used", [])))
                job["progress"]["completed_batches"] += 1
                job["progress"]["processed_subjects"] += len(batch_ids)
                job["updated_at"] = _now()
                _write(job)
        with _lock:
            job.update(status="completed", updated_at=_now(), error="")
            _write(job)
    except Exception as error:
        with _lock:
            job = _read(scan_id)
            job.update(status="failed", updated_at=_now(), error=str(error)[:1000])
            _write(job)
    finally:
        with _lock:
            _active.discard(scan_id)


def _selection(job: dict[str, Any], item_ids: list[str]) -> list[dict[str, Any]]:
    if not item_ids or len(set(item_ids)) != len(item_ids):
        raise ValueError("请选择不重复的建议")
    lookup = {item["id"]: item for item in job["items"]}
    if any(item_id not in lookup for item_id in item_ids):
        raise ValueError("所选建议不存在")
    items = [lookup[item_id] for item_id in item_ids]
    if any(item["action"] == "insufficient" or item["status"] == "needs_evidence" or item.get("fixed") for item in items):
        raise ValueError("证据不足项不能审批执行")
    sources = {item["source_id"] for item in items}
    if any(item["target_id"] in sources for item in items):
        raise ValueError("本批包含整合链或循环，请分批预览审批")
    return items


def _changes(job: dict[str, Any], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Construct only known operations from the saved snapshot, never accept model changes."""
    subjects = {subject["source_id"]: subject for subject in job["subjects"]}
    changes = []
    for item in items:
        source = subjects[item["source_id"]]
        if item["action"] == "split":
            for destination in item["destinations"]:
                for path in destination["source_paths"]:
                    changes.append({"operation": "set_category_rule", "scope_level": destination["target_scope"],
                                    "major": destination["major_category"], "minor": destination["minor_category"],
                                    "source_path": path, "target_path": destination["target_path"],
                                    "mode": "override", "action": source["action"]})
            changes.append({"operation": "archive_group", "group_id": source["source_id"].removeprefix("group:")})
        elif item["action"] == "migrate":
            group_id = source["source_id"].removeprefix("group:")
            if item["target_scope"] == "persistent":
                changes.append({"operation": "set_group_persistent", "group_id": group_id, "is_persistent": True})
            else:
                for path in source["source_paths"]:
                    changes.append({"operation": "set_category_rule", "scope_level": item["target_scope"],
                                    "major": item["major_category"], "minor": item["minor_category"],
                                    "source_path": path, "target_path": source["target_path"],
                                    "mode": "override", "action": source["action"]})
                changes.append({"operation": "archive_group", "group_id": group_id})
        elif source["source_id"].startswith("group:"):
            changes.append({"operation": "merge_groups", "source_group_id": source["source_id"][6:],
                            "target_group_id": item["target_id"][6:]})
        else:
            changes.append({"operation": "set_category_rule", "scope_level": source["source_scope"],
                            "major": source["major_category"], "minor": source["minor_category"],
                            "source_path": source["source_path"], "target_path": item["target_path"],
                            "mode": "override", "action": source["action"]})
    _validate_rule_writes(changes)
    return changes


def _validate_rule_writes(changes: list[dict[str, Any]]) -> None:
    rule_writes = {}
    for change in changes:
        if change["operation"] != "set_category_rule":
            continue
        key = (change["scope_level"], change["major"], change["minor"], change["source_path"].casefold())
        value = (change["mode"], change["action"], change["target_path"].casefold())
        if key in rule_writes and rule_writes[key] != value:
            raise ValueError(f"所选建议会对同一分类原路径写入不同目标：{change['source_path']}")
        rule_writes[key] = value


def _approved_compatibility(job: dict[str, Any], item_ids: list[str]) -> None:
    combined_ids = list(dict.fromkeys(item_ids + [item["id"] for item in job["items"] if item["status"] == "approved_pending_execution"]))
    changes = _changes(job, _selection(job, combined_ids))
    items = _selection(job, item_ids)
    new_items = [item for item in items if item["status"] != "approved_pending_execution"]
    for path in _root().glob("*.json"):
        if path.stem == job["id"]:
            continue
        previous = _read(path.stem)
        if previous["base_version"] != job["base_version"]:
            continue
        approved = [item for item in previous["items"] if item["status"] == "approved_pending_execution"]
        sources = {item["source_id"] for item in approved}
        targets = {item["target_id"] for item in approved if item["target_id"]}
        if any(item["source_id"] in sources | targets or item["target_id"] in sources for item in new_items):
            raise ValueError("所选来源与其他建议单已批准的迁移/整合存在重复或链式冲突")
        changes.extend(_changes(previous, approved))
    _validate_rule_writes(changes)


def preview_selection(db: Session, scan_id: str, *, expected_version: int, item_ids: list[str]) -> dict[str, Any]:
    with _lock:
        job = _read(scan_id)
        _check_version(db, job, expected_version)
        items = _selection(job, item_ids)
        _approved_compatibility(job, item_ids)
        _check_evidence(db, job, items)
        conflicts = _migration_conflicts(db, items)
        if conflicts:
            return {"version": expected_version, "valid": False, "conflicts": conflicts,
                    "selected_count": len(items), "affected_sku_count": 0, "affected_skus": [],
                    "affected_categories": [], "execution_state": "preview_only", "feishu_preflight_completed": False}
        preview = preview_field_impact(db, expected_version=expected_version, changes=_changes(job, items))
        if job.get("history_mode") and preview.get("valid"):
            try:
                historical = _historical_impact(db, job, items)
            except ValueError as error:
                return {**preview, "valid": False, "conflicts": [str(error)], "selected_count": len(items),
                        "execution_state": "preview_only", "feishu_preflight_completed": False}
            preview["historical_affected_sku_count"] = len({row["sku"] for row in historical})
            preview["historical_affected_categories"] = sorted({(row["major"], row["minor"]) for row in historical})
            preview["history_coverage"] = job["history_coverage"]
        return {**preview, "selected_count": len(items), "execution_state": "preview_only",
                "feishu_preflight_completed": False,
                "preview_note": "仅本地目录与当前分类生效规则预览，飞书表预检和执行将在迁移阶段进行"}


def _historical_impact(db: Session, job: dict[str, Any], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = commit_changes(db, expected_version=job["base_version"], changes=_changes(job, items), dry_run=True)
    before, after = _snapshot_index(result["before"]), _snapshot_index(result["after"])
    affected = {}
    for row in _history(db)["rows"]:
        category = row["major"], row["minor"]
        for item in items:
            if row["source_path"].casefold() not in {path.casefold() for path in item["source_paths"]}:
                continue
            destinations = item["destinations"] if item["action"] == "split" else [item] if item["action"] == "migrate" else []
            for destination in destinations:
                if (destination["target_scope"] not in {"major", "minor"}
                    or destination["major_category"] != category[0]
                    or (destination["target_scope"] == "minor" and destination["minor_category"] != category[1])
                    or row["source_path"].casefold() not in {path.casefold() for path in destination["source_paths"]}):
                    continue
                outcome = _snapshot_result(after, row["source_path"], category)
                if outcome[2] != item["mapping_action"] or (
                    item["mapping_action"] == "map" and outcome[3].casefold() != destination["target_path"].casefold()
                ):
                    raise ValueError(f"已批准历史分类例外使拆分去向无法生效：{row['source_path']} ({category[0]}/{category[1]})，需明确处理例外")
        if _snapshot_result(before, row["source_path"], category) != _snapshot_result(after, row["source_path"], category):
            key = row["sku"], *category
            affected.setdefault(key, {"sku": row["sku"], "major": category[0], "minor": category[1], "task_ids": []})
            if row["task_id"] not in affected[key]["task_ids"]:
                affected[key]["task_ids"].append(row["task_id"])
    return [affected[key] for key in sorted(affected)]


def _check_evidence(db: Session, job: dict[str, Any], items: list[dict[str, Any]]) -> None:
    saved = {subject["source_id"]: subject for subject in job["subjects"]}
    current = {subject["source_id"]: subject for subject in _subjects(db, _history(db) if job.get("history_mode") else None)}
    evidence_ids = {item["source_id"] for item in items} | {item["target_id"] for item in items if item["target_id"]}
    if any(source_id not in current or not saved[source_id].get("evidence_fingerprint") or
           current[source_id]["evidence_fingerprint"] != saved[source_id]["evidence_fingerprint"] for source_id in evidence_ids):
        raise MappingVersionConflict("目录证据或 SKU 分类已变化，请重新扫描后审批")


def _migration_conflicts(db: Session, items: list[dict[str, Any]]) -> list[str]:
    conflicts = []
    for item in items:
        if item["action"] == "split":
            for destination in item["destinations"]:
                conflicts.extend(_migration_conflicts(db, [{**item, **destination, "action": "migrate"}]))
            continue
        if item["action"] != "migrate" or item["target_scope"] == "persistent":
            continue
        rules = db.query(CategoryMappingRule).filter_by(major_category=item["major_category"], status="active").all()
        paths = {path.casefold() for path in item["source_paths"]}
        for rule in rules:
            if rule.source_key not in paths or rule.scope_level != item["target_scope"] or rule.minor_category != item["minor_category"]:
                continue
            if rule.mode != "inherit" and (rule.mode != "override" or rule.action != item["mapping_action"] or (
                item["mapping_action"] == "map" and (rule.target_path or "").casefold() != item["target_path"].casefold()
            )):
                conflicts.append(f"迁移会覆盖已有分类例外：{rule.source_path} ({rule.major_category}/{rule.minor_category})")
    return conflicts


def impact_skus(db: Session, scan_id: str, *, expected_version: int, item_ids: list[str], cursor: str = "", limit: int = 50) -> dict[str, Any]:
    with _lock:
        preview = preview_selection(db, scan_id, expected_version=expected_version, item_ids=item_ids)
        if not preview["valid"]:
            raise ValueError("；".join(preview["conflicts"]))
        job = _read(scan_id)
        _check_version(db, job, expected_version)
        items = _selection(job, item_ids)
        if job.get("history_mode"):
            return {"version": expected_version, "impact_basis": "all_approved_history_by_confirmed_execution_category",
                    **_page(_historical_impact(db, job, items), cursor, limit)}
        changes = _changes(job, items)
        result = commit_changes(db, expected_version=expected_version, changes=changes, dry_run=True)
        before, after = _snapshot_index(result["before"]), _snapshot_index(result["after"])
        categories = effective_category_map(db)
        affected = {}
        for sku, path in db.query(DetailSkuParameter.sku, DetailSkuParameter.source_path).all():
            category = categories.get(sku, ("", ""))
            if _snapshot_result(before, path, category) != _snapshot_result(after, path, category):
                affected[sku] = {"sku": sku, "major": category[0], "minor": category[1]}
        return {"version": expected_version, "impact_basis": "current_rules_by_effective_category_not_catalog_display",
                **_page([affected[sku] for sku in sorted(affected)], cursor, limit)}


def approve_selection(db: Session, scan_id: str, *, expected_version: int, item_ids: list[str], source_ip: str = "") -> dict[str, Any]:
    with _lock:
        db.rollback()
        try:
            if db.get_bind().dialect.name == "sqlite":
                db.execute(text("BEGIN IMMEDIATE"))
            job = _read(scan_id)
            if job["status"] != "completed":
                raise MappingVersionConflict("巡检未完成，不能审批")
            _check_version(db, job, expected_version)
            items = _selection(job, item_ids)
            combined_ids = list(dict.fromkeys(item_ids + [item["id"] for item in job["items"] if item["status"] == "approved_pending_execution"]))
            preview = preview_selection(db, scan_id, expected_version=expected_version, item_ids=combined_ids)
            if not preview["valid"]:
                raise ValueError("建议预检存在冲突：" + "；".join(preview["conflicts"]))
            # dry_run rolls back its DB transaction; reacquire the writer lock before persisting intent.
            if db.get_bind().dialect.name == "sqlite":
                db.execute(text("BEGIN IMMEDIATE"))
            _check_version(db, job, expected_version)
            _check_evidence(db, job, _selection(job, combined_ids))
            changed = [item for item in items if item["status"] != "approved_pending_execution"]
            for item in changed:
                item.update(status="approved_pending_execution", approved_at=_now(), approved_source_ip=source_ip)
            if changed:
                job["audit"].append({"action": "approve_pending_execution", "item_ids": [item["id"] for item in changed],
                                     "time": _now(), "source_ip": source_ip, "base_version": expected_version})
                job["updated_at"] = _now()
                _write(job)
            return {"scan": _summary(job), "approved_count": len(items), "execution_state": "approved_pending_execution",
                    "rules_updated": False, "feishu_updated": False}
        finally:
            db.rollback()


def query_history(db: Session, subject_id: str, *, cursor: str = "", limit: int = 50) -> dict[str, Any]:
    kind, separator, entity_id = subject_id.partition(":")
    if separator != ":" or kind not in {"group", "rule"}:
        raise ValueError("字段证据 ID 无效")
    entity_type = "group" if kind == "group" else "category_rule"
    ids = [entity_id]
    if kind == "group":
        ids.extend(member_id for (member_id,) in db.query(SimilarityGroupMember.id).filter_by(group_id=entity_id).all())
    rows = db.query(MappingVersionChange).filter(MappingVersionChange.entity_id.in_(ids)).order_by(MappingVersionChange.version.desc()).all()
    items = [{"version": row.version, "entity_type": row.entity_type, "entity_id": row.entity_id,
              "before": json.loads(row.before_json) if row.before_json else None,
              "after": json.loads(row.after_json) if row.after_json else None,
              "time": row.created_at.isoformat() if row.created_at else ""}
             for row in rows if row.entity_type in {entity_type, "member" if kind == "group" else entity_type}]
    return {"version": current_mapping_version(db), "subject_id": subject_id, **_page(items, cursor, limit)}


def scheduler_tick(now: datetime | None = None, *, session_factory: Callable = SessionLocal) -> dict[str, Any] | None:
    if os.environ.get("GLOBAL_AI_WEEKLY_SCAN_ENABLED", "true").casefold() in {"false", "0", "no"}:
        return None
    now = now or datetime.now(BEIJING)
    now = now.replace(tzinfo=BEIJING) if now.tzinfo is None else now.astimezone(BEIJING)
    monday = (now - timedelta(days=now.weekday())).replace(hour=2, minute=0, second=0, microsecond=0)
    if now < monday:
        return None
    with _lock:
        if _active:
            return None
        week_key = monday.date().isoformat()
        if any(job.get("week_key") == week_key for job in list_scans(limit=100000)["items"]):
            return None
        with session_factory() as db:
            job = create_scan(db, trigger="weekly", week_key=week_key, history_mode=True)
        Thread(target=run_scan, args=(job["id"],), kwargs={"session_factory": session_factory}, daemon=True).start()
        return job


def get_scheduler_state(now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(BEIJING)
    now = now.replace(tzinfo=BEIJING) if now.tzinfo is None else now.astimezone(BEIJING)
    monday = (now - timedelta(days=now.weekday())).replace(hour=2, minute=0, second=0, microsecond=0)
    weekly = [job for job in list_scans(limit=100000)["items"] if job.get("week_key")]
    covered = any(job["week_key"] == monday.date().isoformat() for job in weekly)
    enabled = os.environ.get("GLOBAL_AI_WEEKLY_SCAN_ENABLED", "true").casefold() not in {"false", "0", "no"}
    return {"enabled": enabled, "timezone": "Asia/Shanghai", "weekday": 0, "hour": 2, "minute": 0,
            "next_run": (monday if now < monday else monday + timedelta(days=7)).isoformat(),
            "catch_up_due": enabled and now >= monday and not covered,
            "last_week_key": weekly[0]["week_key"] if weekly else "",
            "catch_up_policy": "服务在线时每周一次；同周错过周一02:00补跑，重启不重复创建"}
