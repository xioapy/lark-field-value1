"""Historical evidence is sourced from approved artifacts, never inferred from workflow success."""

import json
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import settings
from database import Base
from features.field_review.approved_history_service import collect_approved_history
from schemas.task import DetailSkuCategory, DetailSkuCategoryDecision, DetailSkuParameter, Task, TaskStep


@pytest.fixture
def history_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    settings.TASKS_DIR.mkdir()
    engine = create_engine(f"sqlite:///{tmp_path / 'history.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    yield factory
    engine.dispose()


def approved_artifact(task_id, contexts, *, modern=True, approved=True):
    directory = settings.TASKS_DIR / f"demo_{task_id}" / "json" if modern else settings.TASKS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{task_id}_mapping_review_v5.json"
    payload = {"task_id": task_id, "status": "completed" if approved else "pending", "contexts": contexts,
               "mapping_snapshot": {}, "committed_version": 1}
    if approved:
        payload["completed_at"] = "2026-10-01T10:00:00"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def context(sku="SKU-A", major="光模块", minor="百兆", paths=("技术参数.物理特性.产品尺寸",)):
    return {"sku": sku, "major_category": major, "minor_category": minor,
            "parameters": [{"source_path": path, "value": "10×20×30 mm"} for path in paths]}


@pytest.mark.parametrize("modern", [False, True])
def test_approved_artifact_survives_sort_failure_and_deleted_task(history_db, modern):
    approved_artifact("failed-sort", [context()], modern=modern)
    approved_artifact("deleted-task", [context("SKU-B")], modern=modern)
    with history_db() as db:
        db.add(Task(id="failed-sort", name="排序失败", status="failed"))
        db.add(TaskStep(task_id="failed-sort", step="sort_fields", status="failed"))
        db.add_all([DetailSkuCategory(sku=sku, major_category="光模块", minor_category="百兆",
                                      source_row=index, import_version=1)
                    for index, sku in enumerate(("SKU-A", "SKU-B"), start=2)])
        db.commit()
        before = db.query(Task).count(), db.query(DetailSkuParameter).count()
        result = collect_approved_history(db)
        assert result["counts"]["approved_task_count"] == 2
        assert {row["task_id"] for row in result["rows"]} == {"failed-sort", "deleted-task"}
        assert next(item for item in result["tasks"] if item["task_id"] == "deleted-task")["deleted_task"]
        assert result["gaps"] == result["differences"] == []
        assert before == (db.query(Task).count(), db.query(DetailSkuParameter).count())


def test_same_sku_preserves_all_historical_paths_and_extraction_only_is_excluded(history_db):
    approved_artifact("old", [context(paths=("技术参数.物理特性.产品尺寸",))])
    approved_artifact("new", [context(paths=("规格.结构.外形尺寸",))])
    approved_artifact("extraction-only", [context("UNAPPROVED")], approved=False)
    with history_db() as db:
        db.add(DetailSkuCategoryDecision(sku="SKU-A", origin="manual", major_category="光模块", minor_category="百兆"))
        db.add(Task(id="extraction-only", name="提取完成未审", status="completed"))
        db.add(DetailSkuParameter(sku="UNAPPROVED", position=0, source_path="假.目录.字段",
                                 source_task_id="extraction-only", parameter_value="1", source_completed_at=datetime.now()))
        db.commit()
        result = collect_approved_history(db)
    assert {row["source_path"] for row in result["rows"]} == {"技术参数.物理特性.产品尺寸", "规格.结构.外形尺寸"}
    assert len({row["evidence_id"] for row in result["rows"]}) == 2
    assert not any(row["sku"] == "UNAPPROVED" for row in result["rows"])
    assert any(item["task_id"] == "extraction-only" for item in result["excluded"])


def test_corrupt_approved_artifact_and_missing_context_are_visible_gaps(history_db):
    broken = approved_artifact("corrupt", [context()])
    broken.write_text('{"status":', encoding="utf-8")
    approved_artifact("missing-context", [])
    with history_db() as db:
        db.add_all([Task(id=name, name=name, status="failed") for name in ("corrupt", "missing-context")])
        db.add(TaskStep(task_id="corrupt", step="review_mappings", status="completed"))
        db.commit()
        result = collect_approved_history(db)
    assert {gap["reason"] for gap in result["gaps"]} >= {"unreadable_artifact", "missing_original_contexts"}
    assert {item["task_id"] for item in result["tasks"]} == {"corrupt", "missing-context"}
    assert result["rows"] == []


def test_history_and_current_categories_are_both_preserved_revision_tracks_artifact(history_db):
    path = approved_artifact("history", [context(major="历史大类", minor="历史小类")])
    with history_db() as db:
        db.add(DetailSkuCategory(sku="SKU-A", major_category="当前大类", minor_category="当前小类",
                                 source_row=2, import_version=1))
        db.commit()
        first = collect_approved_history(db)
        assert first["rows"][0]["major"] == "历史大类"
        assert first["rows"][0]["current_major"] == "当前大类"
        assert first["differences"][0]["reason"] == "changed"
        assert collect_approved_history(db)["revision"] == first["revision"]
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["contexts"][0]["parameters"][0]["value"] = "变更后的历史值"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        assert collect_approved_history(db)["revision"] != first["revision"]


def test_automatic_inheritance_and_legacy_partial_review_cannot_claim_manual_coverage(history_db):
    auto = approved_artifact("automatic", [context()])
    payload = json.loads(auto.read_text(encoding="utf-8"))
    payload.pop("completed_at")
    auto.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    legacy = settings.TASKS_DIR / "legacy_task_mappings.json"
    legacy.write_text(json.dumps({"review_rules": {"old": "new"}, "review_categories": {"x": "旧小类"}}), encoding="utf-8")
    with history_db() as db:
        db.add(DetailSkuCategoryDecision(sku="SKU-A", major_category="光模块", minor_category="百兆", origin="manual"))
        db.commit()
        manual_only = collect_approved_history(db)
        assert manual_only["rows"] == []
        assert {gap["reason"] for gap in manual_only["gaps"]} >= {"approval_scope_pending", "legacy_approval_unknown"}
        explicitly_auto = collect_approved_history(db, include_auto=True)
        assert len(explicitly_auto["rows"]) == 1 and explicitly_auto["rows"][0]["approval_kind"] == "auto"


def test_approved_snapshot_restores_group_and_category_discard_actions(history_db):
    group_path = "技术参数.物理特性.产品尺寸"
    removed_path = "规格.结构.外形尺寸"
    path = approved_artifact("snapshot-actions", [
        context("SKU-A", minor="百兆", paths=(group_path, removed_path)),
        context("SKU-B", minor="千兆", paths=(group_path, removed_path)),
    ])
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["mapping_snapshot"] = {
        "discarded_source_paths": [removed_path],
        "members": [{"source_key": group_path.casefold(), "action": "discard"}],
        "category_rules": [{"source_key": group_path.casefold(), "major_category": "光模块",
                            "scope_level": "minor", "minor_category": "百兆", "mode": "disabled",
                            "action": "discard"}],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with history_db() as db:
        db.add_all([
            DetailSkuCategoryDecision(sku="SKU-A", origin="manual", major_category="光模块", minor_category="百兆"),
            DetailSkuCategoryDecision(sku="SKU-B", origin="manual", major_category="光模块", minor_category="千兆"),
        ])
        db.commit()
        rows = collect_approved_history(db)["rows"]
    actions = {(row["sku"], row["source_path"]): row["mapping_action"] for row in rows}
    assert actions == {
        ("SKU-A", group_path): "map",
        ("SKU-B", group_path): "discard",
        ("SKU-A", removed_path): "discard",
        ("SKU-B", removed_path): "discard",
    }


def test_historical_target_uses_group_then_major_then_minor_rule(history_db):
    source = "技术参数.物理特性.产品尺寸"
    group_target = "技术参数.物理特性.旧组目标"
    minor_target = "技术参数.物理特性.旧小类目标"
    artifact = approved_artifact("scope-order", [
        context("SKU-A", minor="百兆", paths=(source,)),
        context("SKU-B", minor="千兆", paths=(source,)),
        context("SKU-C", major="光端机", minor="综合业务", paths=(source,)),
    ])
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    payload["mapping_snapshot"] = {
        "members": [{"source_key": source.casefold(), "target_path": group_target,
                     "action": "map", "is_persistent": False}],
        "category_rules": [
            {"source_key": source.casefold(), "major_category": "光模块", "minor_category": "",
             "scope_level": "major", "mode": "override", "action": "delete"},
            {"source_key": source.casefold(), "major_category": "光模块", "minor_category": "百兆",
             "scope_level": "minor", "mode": "override", "action": "map", "target_path": minor_target},
        ],
    }
    artifact.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with history_db() as db:
        db.add_all([DetailSkuCategoryDecision(sku=sku, origin="manual", major_category=major, minor_category=minor)
                    for sku, major, minor in (("SKU-A", "光模块", "百兆"), ("SKU-B", "光模块", "千兆"),
                                               ("SKU-C", "光端机", "综合业务"))])
        db.commit()
        rows = {row["sku"]: row for row in collect_approved_history(db)["rows"]}
    assert (rows["SKU-A"]["historical_scope"], rows["SKU-A"]["mapping_action"],
            rows["SKU-A"]["historical_target_path"]) == ("minor", "map", minor_target)
    assert (rows["SKU-B"]["historical_scope"], rows["SKU-B"]["mapping_action"],
            rows["SKU-B"]["historical_target_path"]) == ("major", "delete", "")
    assert (rows["SKU-C"]["historical_scope"], rows["SKU-C"]["mapping_action"],
            rows["SKU-C"]["historical_target_path"]) == ("global", "map", group_target)


def test_additional_table_category_uses_only_consistent_excel_evidence(history_db):
    cases = {
        "task": ([context("SKU-T", minor="旧任务小类"), context("SKU-U2", minor="旧任务小类"),
                  context("新增参数表", minor="旧任务小类")], "task_sku", "新任务小类"),
        "history-source": ([context("SKU-H", minor="旧历史小类")], "excel_sku", "新历史小类"),
        "history-target": ([context("新增参数表", minor="旧历史小类")], "historical_minor", "新历史小类"),
        "exact": ([context("新增参数表", minor="Excel同名小类")], "", ""),
        "conflict": ([context("SKU-C1", minor="冲突小类"), context("SKU-C2", minor="冲突小类"),
                      context("新增参数表", minor="冲突小类")], "", ""),
        "source-conflict": ([context("SKU-S", minor="跨来源冲突"), context("新增参数表", minor="跨来源冲突")], "task_sku", "任务目标"),
        "unknown": ([context("新增参数表", minor="无证据小类")], "", ""),
        "real-unknown": ([context("SKU-U", minor="旧任务小类")], "", ""),
    }
    for task_id, (contexts, _, _) in cases.items():
        approved_artifact(task_id, contexts)
    excel = [
        ("SKU-T", "大类T", "新任务小类"),
        ("SKU-H", "大类H", "新历史小类"),
        ("SKU-E", "大类E", "Excel同名小类"),
        ("SKU-C1", "大类C1", "冲突目标1"),
        ("SKU-C2", "大类C2", "冲突目标2"),
        ("SKU-S", "大类S", "任务目标"),
        ("SKU-X", "大类X", "跨来源冲突"),
    ]
    with history_db() as db:
        db.add_all(DetailSkuCategory(sku=sku, major_category=major, minor_category=minor,
                                     source_row=index, import_version=1)
                   for index, (sku, major, minor) in enumerate(excel, start=2))
        db.commit()
        before = db.query(DetailSkuCategory).count(), db.query(DetailSkuCategoryDecision).count()
        result = collect_approved_history(db)
        rows = {(row["task_id"], row["sku"]): row for row in result["rows"]}
        differences = {(item["task_id"], item["sku"]): item for item in result["differences"]}
        for task_id, (_, basis, minor) in cases.items():
            sku = "SKU-U" if task_id == "real-unknown" else "SKU-H" if task_id == "history-source" else "新增参数表"
            row = rows[task_id, sku]
            assert row["current_minor"] == minor, task_id
            assert row["current_category_basis"] == basis
            if sku == "新增参数表":
                assert differences[task_id, sku]["current_category_basis"] == basis
        assert rows["task", "新增参数表"]["current_major"] == "大类T"
        assert rows["history-target", "新增参数表"]["current_major"] == "大类H"
        assert rows["exact", "新增参数表"]["current_major"] == ""
        assert rows["task", "SKU-U2"]["current_major"] == "大类T"
        assert rows["task", "SKU-U2"]["current_category_basis"] == "task_sku"
        assert rows["real-unknown", "SKU-U"]["current_major"] == ""
        assert before == (db.query(DetailSkuCategory).count(), db.query(DetailSkuCategoryDecision).count())
        assert db.query(DetailSkuCategory).filter_by(sku="新增参数表").count() == 0


def test_excel_sku_overrides_decision_and_legacy_gap_shows_traceable_sku(history_db):
    approved_artifact("approved", [context("SKU-A", major="旧大类", minor="旧小类")])
    (settings.TASKS_DIR / "legacy_task_mappings.json").write_text(
        json.dumps({"review_categories": {"old": "旧小类"}}, ensure_ascii=False), encoding="utf-8")
    (settings.TASKS_DIR / "legacy_sku_contexts.json").write_text(
        json.dumps({"all_contexts": [{"sku": "SKU-A", "table_name": "旧小类"}]}, ensure_ascii=False), encoding="utf-8")
    with history_db() as db:
        db.add(DetailSkuCategory(sku="SKU-A", major_category="Excel大类", minor_category="Excel小类",
                                 source_row=2, import_version=1))
        db.add(DetailSkuCategoryDecision(sku="SKU-A", origin="manual",
                                         major_category="人工大类", minor_category="人工小类"))
        db.commit()
        result = collect_approved_history(db)
    assert (result["rows"][0]["current_major"], result["rows"][0]["current_minor"],
            result["rows"][0]["current_category_basis"]) == ("Excel大类", "Excel小类", "excel_sku")
    gap = next(item for item in result["gaps"] if item["reason"] == "legacy_category_pending")
    assert (gap["current_major"], gap["current_minor"], gap["sku_evidence_status"]) == (
        "Excel大类", "Excel小类", "matched")
    assert any(item["sku"] == "SKU-A" and item["source"] == "sku_contexts" for item in gap["sku_evidence"])


def test_legacy_gap_without_sku_does_not_guess_from_matching_minor(history_db):
    (settings.TASKS_DIR / "legacy_task_mappings.json").write_text(
        json.dumps({"review_categories": {"old": "Excel小类"}}, ensure_ascii=False), encoding="utf-8")
    with history_db() as db:
        db.add(DetailSkuCategory(sku="SKU-A", major_category="Excel大类", minor_category="Excel小类",
                                 source_row=2, import_version=1))
        db.commit()
        gap = next(item for item in collect_approved_history(db)["gaps"]
                   if item["reason"] == "legacy_category_pending")
    assert gap["current_major"] == "" and gap["sku_evidence_status"] == "missing_sku"


def test_auto_context_is_own_gap_evidence_but_not_cross_task_history(history_db):
    auto = approved_artifact("auto", [context("SKU-X", minor="旧小类")])
    payload = json.loads(auto.read_text(encoding="utf-8"))
    payload.pop("completed_at")
    auto.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    approved_artifact("approved", [context("新增参数表", minor="旧小类")])
    with history_db() as db:
        db.add(DetailSkuCategory(sku="SKU-X", major_category="Excel大类", minor_category="Excel小类",
                                 source_row=2, import_version=1))
        db.commit()
        result = collect_approved_history(db)
    auto_gap = next(item for item in result["gaps"] if item["task_id"] == "auto")
    assert auto_gap["sku_evidence_status"] == "matched"
    assert auto_gap["sku_evidence"][0]["artifact_file"] == str(auto)
    assert next(row for row in result["rows"] if row["task_id"] == "approved")["current_major"] == ""


def test_unmatched_gap_sku_remains_visible(history_db):
    approved_artifact("missing", [context("SKU-NO-EXCEL", major="", minor="旧小类")])
    with history_db() as db:
        gap = next(item for item in collect_approved_history(db)["gaps"]
                   if item["reason"] == "historical_category_unknown")
    assert gap["sku_evidence_status"] == "excel_missing"
    assert gap["sku_evidence"][0]["sku"] == "SKU-NO-EXCEL"
    assert gap["sku_evidence"][0]["major"] == ""
