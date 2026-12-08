"""Task-level gap exclusions never create approved history or change formal rules."""

import json

import pytest

from config import settings
from features.field_review import global_ai_review_service as service
from features.field_review.similarity_group_service import MappingVersionConflict
from schemas.task import Task, TaskStep
from test_approved_history import approved_artifact, context, history_db
from test_global_ai_review import _snapshot
from test_global_history_review import history_rules


def _legacy(task_id="legacy-one"):
    path = settings.TASKS_DIR / f"{task_id}_task_mappings.json"
    path.write_text(json.dumps({"review_rules": {"old": "new"},
                                "review_categories": {"sku": "PDH光端机"}}, ensure_ascii=False), encoding="utf-8")
    return path


def _gap_page(db):
    return service.history_coverage(db, section="gaps", unresolved_only=True)


def test_excluding_legacy_task_resolves_its_minor_gap_without_approving_fields(history_rules):
    factory, _, _, db_path = history_rules
    _legacy()
    before = _snapshot(db_path)
    with factory() as db:
        first = _gap_page(db)
        assert {gap["reason"] for gap in first["items"] if gap["task_id"] == "legacy-one"} == {
            "legacy_approval_unknown", "legacy_category_pending"
        }
        result = service.decide_gap_tasks(db, expected_revision=first["revision"], task_ids=["legacy-one"],
                                          source_ip="10.0.0.8")
        assert result["summary"]["gap_count"] == first["summary"]["gap_count"] - 2
        assert not any(gap["task_id"] == "legacy-one" for gap in result["items"])
        all_gaps = service.history_coverage(db, section="gaps")["items"]
        resolved = [gap for gap in all_gaps if gap["task_id"] == "legacy-one"]
        assert len(resolved) == 2 and all(gap["resolution"] == "excluded" for gap in resolved)
        assert all(gap["decision"]["source_ip"] == "10.0.0.8" for gap in resolved)
        assert "legacy-one" not in {row["task_id"] for row in service.history_coverage(db, section="rows")["items"]}
        saved = (settings.DATA_DIR / "field_history" / "gap_task_decisions.json").read_bytes()
        retry = service.decide_gap_tasks(db, expected_revision=result["revision"], task_ids=["legacy-one"])
        assert retry["revision"] == result["revision"]
        assert (settings.DATA_DIR / "field_history" / "gap_task_decisions.json").read_bytes() == saved
        with pytest.raises(MappingVersionConflict):
            service.decide_gap_tasks(db, expected_revision=first["revision"], task_ids=["legacy-one"])
    assert _snapshot(db_path) == before


def test_unrelated_evidence_change_keeps_exclusion_but_rejects_stale_post(history_rules):
    factory, _, approved_path, _ = history_rules
    _legacy()
    with factory() as db:
        first = _gap_page(db)
        decided = service.decide_gap_tasks(db, expected_revision=first["revision"], task_ids=["legacy-one"])
        payload = json.loads(approved_path.read_text(encoding="utf-8"))
        payload["contexts"][0]["parameters"][0]["value"] = "新证据值"
        approved_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        changed = _gap_page(db)
        assert changed["revision"] != decided["revision"]
        assert changed["summary"]["gap_count"] == 0
        assert not any(gap["task_id"] == "legacy-one" for gap in changed["items"])
        with pytest.raises(MappingVersionConflict):
            service.decide_gap_tasks(db, expected_revision=decided["revision"], task_ids=["legacy-one"])


def test_same_legacy_rule_change_keeps_exclusion_without_new_audit(history_rules):
    factory, _, _, _ = history_rules
    path = _legacy()
    with factory() as db:
        first = _gap_page(db)
        decided = service.decide_gap_tasks(db, expected_revision=first["revision"], task_ids=["legacy-one"])
        assert decided["summary"]["gap_count"] == 0
        saved_path = settings.DATA_DIR / "field_history" / "gap_task_decisions.json"
        saved = saved_path.read_bytes()
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["review_rules"]["another"] = "field"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        changed = _gap_page(db)
        assert changed["summary"]["gap_count"] == 0
        with pytest.raises(MappingVersionConflict):
            service.decide_gap_tasks(db, expected_revision=decided["revision"], task_ids=["legacy-one"])
        renewed = service.decide_gap_tasks(db, expected_revision=changed["revision"], task_ids=["legacy-one"])
        assert renewed["summary"]["gap_count"] == 0
        assert saved_path.read_bytes() == saved


@pytest.mark.parametrize("new_evidence", ["approved", "unreadable"])
def test_new_approval_or_unreadable_artifact_is_not_masked_by_old_exclusion(history_rules, new_evidence):
    factory, _, _, _ = history_rules
    old_path = _legacy()
    with factory() as db:
        first = _gap_page(db)
        decided = service.decide_gap_tasks(db, expected_revision=first["revision"], task_ids=["legacy-one"])
        if new_evidence == "approved":
            approved_artifact("legacy-one", [context("LEGACY-SKU")])
        else:
            old_path.write_text('{"review_rules":', encoding="utf-8")
        changed = _gap_page(db)
        assert changed["revision"] != decided["revision"]
        if new_evidence == "approved":
            assert "legacy-one" in {row["task_id"] for row in service.history_coverage(db, section="rows")["items"]}
            assert changed["summary"]["approved_task_count"] == decided["summary"]["approved_task_count"] + 1
        else:
            assert any(gap["task_id"] == "legacy-one" and gap["reason"] == "unreadable_artifact" for gap in changed["items"])
            assert any(gap["task_id"] == "legacy-one" and gap["reason"] == "legacy_approval_unknown" for gap in changed["items"])


def test_auto_inherited_task_can_be_excluded_but_not_counted_as_approved(history_rules):
    factory, _, _, _ = history_rules
    path = approved_artifact("auto-one", [{"sku": "AUTO-SKU", "major_category": "光模块",
                                           "minor_category": "百兆", "parameters": [{"source_path": "甲.乙.丙", "value": "1"}]}])
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.pop("completed_at")
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with factory() as db:
        first = _gap_page(db)
        assert any(gap["task_id"] == "auto-one" and gap["reason"] == "approval_scope_pending" for gap in first["items"])
        result = service.decide_gap_tasks(db, expected_revision=first["revision"], task_ids=["auto-one"])
        assert result["summary"]["gap_count"] == first["summary"]["gap_count"] - 1
        assert result["summary"]["approved_task_count"] == first["summary"]["approved_task_count"]


@pytest.mark.parametrize("kind", ["approved", "missing", "unreadable", "legacy_and_unreadable"])
def test_unsafe_task_exclusion_is_rejected_atomically(history_rules, kind):
    factory, _, _, _ = history_rules
    _legacy()
    if kind == "approved":
        task_id = "approved-history"
    elif kind == "missing":
        task_id = "missing-one"
        with factory() as db:
            db.add(Task(id=task_id, name=task_id, status="completed"))
            db.add(TaskStep(task_id=task_id, step="review_mappings", status="completed"))
            db.commit()
    else:
        task_id = "bad-one"
        artifact = approved_artifact(task_id, [])
        artifact.write_text('{"status":', encoding="utf-8")
        if kind == "legacy_and_unreadable":
            _legacy(task_id)
    with factory() as db:
        first = _gap_page(db)
        with pytest.raises(ValueError, match="不可确认排除"):
            service.decide_gap_tasks(db, expected_revision=first["revision"],
                                     task_ids=["legacy-one", task_id])
        assert not (settings.DATA_DIR / "field_history" / "gap_task_decisions.json").exists()
        assert _gap_page(db)["revision"] == first["revision"]


def test_duplicate_or_unknown_task_ids_do_not_write_decision(history_rules):
    factory, _, _, _ = history_rules
    _legacy()
    with factory() as db:
        revision = _gap_page(db)["revision"]
        for task_ids in ([], ["legacy-one", "legacy-one"], ["not-a-task"]):
            with pytest.raises(ValueError):
                service.decide_gap_tasks(db, expected_revision=revision, task_ids=task_ids)
    assert not (settings.DATA_DIR / "field_history" / "gap_task_decisions.json").exists()
