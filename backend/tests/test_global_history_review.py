"""Independent checks for approved-history review and explicit Codex selection."""

from contextlib import contextmanager
import json

import pytest

from features.field_review import codex_app_server_client as codex
from features.field_review import global_ai_review_service as service
from features.field_review.similarity_group_service import MappingVersionConflict
from schemas.task import CategoryMappingRule, DetailSkuCategory, DetailSkuCategoryDecision, SimilarityGroup, SimilarityGroupMember
from test_approved_history import history_db, approved_artifact, context
from test_global_ai_review import _snapshot


@pytest.fixture
def history_rules(history_db):
    from config import settings
    paths = ["技术参数.物理特性.产品尺寸", "规格.结构.外形尺寸"]
    contexts = []
    with history_db() as db:
        db.add(SimilarityGroup(id="history-global", target_path=paths[0], target_key=paths[0].casefold(),
                               action="map", is_persistent=False))
        for index, path in enumerate(paths):
            db.add(SimilarityGroupMember(id=f"history-member-{index}", group_id="history-global",
                                        source_path=path, source_key=path.casefold(), is_canonical=index == 0))
        for index, (major, minor) in enumerate([("光模块", "百兆"), ("光模块", "千兆"), ("光端机", "综合业务")]):
            sku = f"HISTORY-SKU-{index}"
            db.add(DetailSkuCategoryDecision(sku=sku, major_category=major, minor_category=minor, origin="manual"))
            db.add(DetailSkuCategory(sku=sku, major_category=major, minor_category=minor,
                                     source_row=index + 2, import_version=1))
            contexts.append(context(sku, major, minor, paths))
        db.commit()
    artifact = approved_artifact("approved-history", contexts)
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    payload["mapping_snapshot"]["members"] = [
        {"source_key": path.casefold(), "target_path": paths[0], "action": "map", "is_persistent": False}
        for path in paths
    ]
    artifact.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    service._active.clear()
    yield history_db, paths, artifact, settings.DATA_DIR / "history.db"
    service._active.clear()


def _history_scan(factory, proposal, **selection):
    with factory() as db:
        rows = service.history_coverage(db, section="rows", limit=100)["items"]
        if proposal:
            if proposal.get("evidence_refs") == [proposal["source_id"]]:
                source = next(subject for subject in service._subjects(db, service._history(db))
                              if subject["source_id"] == proposal["source_id"])
                proposal["evidence_refs"] = [proposal["source_id"], source["history_evidence_ids"][0]]
            for destination in proposal.get("destinations", []):
                if destination["evidence_refs"] == [proposal["source_id"]]:
                    destination["evidence_refs"] = [row["evidence_id"] for row in rows
                        if row["source_path"] in destination["source_paths"]
                        and row["major"] == destination["major_category"]
                        and (destination["target_scope"] == "major" or row["minor"] == destination["minor_category"])]
        scan = service.create_scan(db, history_mode=True, **selection)
    service.run_scan(scan["id"], session_factory=factory,
                     generator=lambda ctx, **kwargs: {"items": [proposal] if proposal else [],
                         "actual_model": kwargs["model"], "actual_effort": kwargs["effort"]})
    return service.get_scan(scan["id"], limit=100)


def _split(paths):
    source_id = "group:history-global"
    return {"source_id": source_id, "action": "split", "reason": "核对全部已批准原路径，按分类拆分职责",
            "confidence": .9, "evidence_refs": [source_id], "unresolved": [],
            "destinations": [
                {"source_paths": paths, "target_scope": "major", "target_path": paths[0],
                 "major_category": "光模块", "minor_category": "", "evidence_refs": [source_id]},
                {"source_paths": paths, "target_scope": "minor", "target_path": "技术参数.结构特性.外形尺寸",
                 "major_category": "光端机", "minor_category": "综合业务", "evidence_refs": [source_id]},
            ]}


def test_complete_parent_split_compiles_all_destinations_then_archive_intent_without_writes(history_rules):
    factory, paths, _, db_path = history_rules
    before = _snapshot(db_path)
    scan = _history_scan(factory, _split(paths))
    item = scan["items"][0]
    assert scan["history_coverage"]["approved_task_count"] == 1
    assert item["status"] == "pending" and len(item["destinations"]) == 2, item["reason"]
    assert scan["model"] == scan["actual_model"] == "gpt-6-sol"
    assert scan["effort"] == scan["actual_effort"] == "high"
    changes = service._changes(service._read(scan["id"]), [item])
    assert len([change for change in changes if change["operation"] == "set_category_rule"]) == 4
    assert changes[-1] == {"operation": "archive_group", "group_id": "history-global"}
    with factory() as db:
        preview = service.preview_selection(db, scan["id"], expected_version=scan["base_version"], item_ids=[item["id"]])
        assert preview["valid"], preview
        approved = service.approve_selection(db, scan["id"], expected_version=scan["base_version"], item_ids=[item["id"]])
    assert approved["rules_updated"] is approved["feishu_updated"] is False
    assert _snapshot(db_path) == before


@pytest.mark.parametrize("problem", ["missing_category", "overlap", "unresolved"])
def test_incomplete_or_overlapping_split_cannot_approve_parent_archive(history_rules, problem):
    factory, paths, _, _ = history_rules
    proposal = _split(paths)
    if problem == "overlap":
        proposal["destinations"].append(proposal["destinations"][0].copy())
    else:
        proposal["destinations"].pop()
        if problem == "unresolved":
            proposal["unresolved"] = [{"source_path": path, "major_category": "光端机", "minor_category": "综合业务",
                                       "reason": "原值含义待人工确认"} for path in paths]
    scan = _history_scan(factory, proposal)
    assert scan["items"][0]["status"] == "needs_evidence"
    with factory() as db, pytest.raises(ValueError, match="证据不足"):
        service.approve_selection(db, scan["id"], expected_version=scan["base_version"], item_ids=[scan["items"][0]["id"]])


def test_category_difference_requires_revisioned_excel_choice_and_does_not_change_formal_category(history_rules):
    factory, paths, _, db_path = history_rules
    with factory() as db:
        db.get(DetailSkuCategory, "HISTORY-SKU-0").major_category = "新大类"
        db.commit()
        before = _snapshot(db_path)
        first = service.history_coverage(db, section="differences")
        assert first["summary"]["pending_difference_count"] == 1
    unresolved_scan = _history_scan(factory, _split(paths))
    assert unresolved_scan["items"][0]["status"] == "needs_evidence"
    with factory() as db:
        with pytest.raises(ValueError, match="Excel"):
            service.decide_categories(db, expected_revision=first["revision"], decisions=[
                {"difference_id": first["items"][0]["id"], "choice": "historical"}])
        decisions = [{"difference_id": first["items"][0]["id"], "choice": "current"}]
        changed = service.decide_categories(db, expected_revision=first["revision"], decisions=decisions, source_ip="10.0.0.8")
        assert changed["summary"]["pending_difference_count"] == 0
        assert changed["revision"] != first["revision"]
        rows = service.history_coverage(db, section="rows")["items"]
        assert {row["major"] for row in rows if row["sku"] == "HISTORY-SKU-0"} == {"新大类"}
        with pytest.raises(MappingVersionConflict):
            service.decide_categories(db, expected_revision=first["revision"], decisions=decisions)
        with pytest.raises(MappingVersionConflict):
            service.preview_selection(db, unresolved_scan["id"], expected_version=unresolved_scan["base_version"],
                                      item_ids=[unresolved_scan["items"][0]["id"]])
    assert _snapshot(db_path) == before


def test_confirmed_excel_category_carries_only_while_difference_target_is_identical(history_rules):
    factory, _, artifact, _ = history_rules
    with factory() as db:
        db.get(DetailSkuCategory, "HISTORY-SKU-0").major_category = "Excel新大类"
        db.commit()
        first = service.history_coverage(db, section="differences")
        approved = service.decide_categories(db, expected_revision=first["revision"], decisions=[
            {"difference_id": first["items"][0]["id"], "choice": "current"}])
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    payload["contexts"][0]["parameters"][0]["value"] = "审核后补充证据"
    artifact.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with factory() as db:
        same_target = service.history_coverage(db, section="differences")
        assert same_target["summary"]["pending_difference_count"] == 0
        assert same_target["items"][0]["decision"]["carried_forward"] is True
        with pytest.raises(MappingVersionConflict):
            service.decide_categories(db, expected_revision=approved["revision"], decisions=[
                {"difference_id": first["items"][0]["id"], "choice": "current"}])
        db.get(DetailSkuCategory, "HISTORY-SKU-0").major_category = "再次变更大类"
        db.commit()
        changed_target = service.history_coverage(db, section="differences")
        assert changed_target["summary"]["pending_difference_count"] == 1
        assert changed_target["items"][0].get("decision") is None


def test_failed_scan_retry_keeps_selected_model_and_records_actual_parameters(history_rules):
    factory, _, _, _ = history_rules
    with factory() as db:
        scan = service.create_scan(db, history_mode=True, model="gpt-6-astra", effort="medium")
    calls = []
    def fail(context, **kwargs):
        calls.append((kwargs["model"], kwargs["effort"]))
        raise RuntimeError("temporary unavailable")
    service.run_scan(scan["id"], session_factory=factory, generator=fail)
    assert service.get_scan(scan["id"])["status"] == "failed"
    with factory() as db:
        service.retry_scan(db, scan["id"])
    def success(context, **kwargs):
        calls.append((kwargs["model"], kwargs["effort"]))
        return {"items": [], "actual_model": kwargs["model"], "actual_effort": kwargs["effort"]}
    service.run_scan(scan["id"], session_factory=factory, generator=success)
    completed = service.get_scan(scan["id"])
    assert calls == [("gpt-6-astra", "medium")] * 2
    assert completed["actual_model"] == "gpt-6-astra" and completed["actual_effort"] == "medium"


def test_changed_approved_artifact_blocks_failed_scan_retry(history_rules):
    factory, _, artifact, _ = history_rules
    with factory() as db:
        scan = service.create_scan(db, history_mode=True)
    service.run_scan(scan["id"], session_factory=factory,
                     generator=lambda context, **kwargs: (_ for _ in ()).throw(RuntimeError("temporary unavailable")))
    failed = service.get_scan(scan["id"])
    assert failed["status"] == "failed"
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    payload["contexts"][0]["parameters"][0]["value"] = "历史产物变更"
    artifact.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with factory() as db, pytest.raises(MappingVersionConflict, match="历史证据"):
        service.retry_scan(db, scan["id"])
    assert service.get_scan(scan["id"])["status"] == "failed"


def test_changed_approved_artifact_blocks_completed_scan_preview_and_approval(history_rules):
    factory, paths, artifact, db_path = history_rules
    scan = _history_scan(factory, _split(paths))
    item = scan["items"][0]
    assert item["status"] == "pending"
    before = _snapshot(db_path)
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    payload["contexts"][0]["parameters"][0]["value"] = "审批前历史值变更"
    artifact.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with factory() as db:
        with pytest.raises(MappingVersionConflict, match="历史证据"):
            service.preview_selection(db, scan["id"], expected_version=scan["base_version"], item_ids=[item["id"]])
        with pytest.raises(MappingVersionConflict, match="历史证据"):
            service.approve_selection(db, scan["id"], expected_version=scan["base_version"], item_ids=[item["id"]])
    assert _snapshot(db_path) == before
    assert service.get_scan(scan["id"])["items"][0]["status"] == "pending"


def test_split_cannot_borrow_concrete_evidence_from_other_destination_category(history_rules):
    factory, paths, _, _ = history_rules
    proposal = _split(paths)
    with factory() as db:
        foreign = next(row["evidence_id"] for row in service.history_coverage(db, section="rows")["items"]
                       if row["major"] == "光端机")
    proposal["destinations"][0]["evidence_refs"] = [foreign]
    scan = _history_scan(factory, proposal)
    assert scan["items"][0]["status"] == "needs_evidence"
    assert "其他分类" in scan["items"][0]["reason"]


def _merge_with_target_history(history_rules, issue=""):
    factory, _, _, _ = history_rules
    target_path = "技术参数.电气特性.输入电压"
    with factory() as db:
        db.add(SimilarityGroup(id="history-target", target_path=target_path,
                               target_key=target_path.casefold(), action="map", is_persistent=False))
        db.add(SimilarityGroupMember(id="history-target-member", group_id="history-target",
                                     source_path=target_path, source_key=target_path.casefold(), is_canonical=True))
        db.add(DetailSkuCategory(sku="TARGET-SKU", source_row=10, import_version=1,
                                 major_category="当前大类" if issue == "difference" else "光模块",
                                 minor_category="百兆"))
        db.commit()
    target_context = context("TARGET-SKU", paths=(target_path,))
    if issue == "gap":
        target_context["parameters"].append({"source_path": "无效路径", "value": "1"})
    artifact = approved_artifact("target-history", [target_context])
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    payload["mapping_snapshot"]["members"] = [{"source_key": target_path.casefold(),
        "target_path": target_path, "action": "discard" if issue == "action" else "map", "is_persistent": False}]
    artifact.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with factory() as db:
        subjects = {item["source_id"]: item for item in service._subjects(db, service._history(db))}
    source_id, target_id = "group:history-global", "group:history-target"
    source_ref = subjects[source_id]["history_evidence_ids"][0]
    target_ref = subjects[target_id]["history_evidence_ids"][0]
    proposal = {"source_id": source_id, "action": "merge", "target_scope": "global",
                "target_id": target_id, "reason": "比较两个全局组的已批准历史后整合",
                "evidence_refs": [source_id, target_id, source_ref, target_ref], "confidence": .9}
    return factory, proposal, subjects


def test_history_merge_requires_concrete_evidence_from_both_groups(history_rules):
    factory, proposal, _ = _merge_with_target_history(history_rules)
    assert _history_scan(factory, proposal.copy())["items"][0]["status"] == "pending"
    for missing in (proposal["evidence_refs"][2], proposal["evidence_refs"][3]):
        incomplete = {**proposal, "evidence_refs": [ref for ref in proposal["evidence_refs"] if ref != missing]}
        scan = _history_scan(factory, incomplete)
        assert scan["items"][0]["status"] == "needs_evidence"
        assert "分别引用来源和目标" in scan["items"][0]["reason"]


@pytest.mark.parametrize("issue,summary_key", [
    ("difference", "pending_difference_count"),
    ("gap", "history_gap_count"),
    ("action", "historical_action_conflict_count"),
])
def test_history_merge_checks_target_group_history_before_recommendation(history_rules, issue, summary_key):
    factory, proposal, subjects = _merge_with_target_history(history_rules, issue)
    assert subjects["group:history-global"]["evidence_summary"][summary_key] == 0
    assert subjects["group:history-target"]["evidence_summary"][summary_key] > 0
    scan = _history_scan(factory, proposal)
    assert scan["items"][0]["status"] == "needs_evidence"
    assert "整合目标" in scan["items"][0]["reason"]


@pytest.mark.parametrize("old_mapping,conflict_key", [
    ("different_target", "historical_target_conflict_count"),
    ("unmapped", "historical_scope_conflict_count"),
])
def test_older_approved_target_or_unmapped_path_blocks_current_group_migration(history_rules, old_mapping, conflict_key):
    factory, paths, artifact, _ = history_rules
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    if old_mapping == "different_target":
        payload["mapping_snapshot"]["members"][0]["target_path"] = "技术参数.物理特性.旧目标"
    else:
        payload["mapping_snapshot"]["members"].pop(0)
    artifact.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with factory() as db:
        rows = service.history_coverage(db, section="rows", source_path=paths[0])["items"]
        assert rows
        if old_mapping == "different_target":
            assert {row["historical_target_path"] for row in rows} == {"技术参数.物理特性.旧目标"}
        else:
            assert {row["historical_scope"] for row in rows} == {"unmapped"}
        source = next(item for item in service._subjects(db, service._history(db))
                      if item["source_id"] == "group:history-global")
        assert source["evidence_summary"][conflict_key] > 0
    scan = _history_scan(factory, _split(paths))
    assert scan["items"][0]["status"] == "needs_evidence"
    assert "职责或目标" in scan["items"][0]["reason"]


def test_unknown_historical_category_explicit_current_choice_removes_only_resolvable_gap(history_rules):
    factory, _, artifact, _ = history_rules
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    payload["contexts"][0]["major_category"] = ""
    artifact.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with factory() as db:
        coverage = service.history_coverage(db, section="differences")
        assert coverage["summary"]["gap_count"] == 1
        changed = service.decide_categories(db, expected_revision=coverage["revision"],
            decisions=[{"difference_id": coverage["items"][0]["id"], "choice": "current"}])
        assert changed["summary"]["gap_count"] == changed["summary"]["pending_difference_count"] == 0
        gaps = service.history_coverage(db, section="gaps")["items"]
        assert gaps[0]["resolved"] is True
        subjects = service._subjects(db, service._history(db))
        assert subjects[0]["evidence_summary"]["history_gap_count"] == 0


def test_conflicting_excel_evidence_cannot_be_confirmed_as_history(history_db):
    approved_artifact("conflict", [context("SKU-1", minor="旧小类"),
                                   context("SKU-2", minor="旧小类"),
                                   context("新增参数表", minor="旧小类")])
    with history_db() as db:
        db.add_all([
            DetailSkuCategory(sku="SKU-1", major_category="大类1", minor_category="小类1",
                              source_row=2, import_version=1),
            DetailSkuCategory(sku="SKU-2", major_category="大类2", minor_category="小类2",
                              source_row=3, import_version=1),
        ])
        db.commit()
        coverage = service.history_coverage(db, section="differences")
        conflict = next(item for item in coverage["items"] if item["sku"] == "新增参数表")
        assert conflict["current_category_status"] == "conflict"
        for choice in ("historical", "current"):
            with pytest.raises(ValueError, match="冲突"):
                service.decide_categories(db, expected_revision=coverage["revision"], decisions=[
                    {"difference_id": conflict["id"], "choice": choice}])


def test_delete_rules_are_listed_with_their_ai_scan_source(history_rules):
    factory, _, _, _ = history_rules
    deleted_path = "技术参数.产品概述.应用领域"
    with factory() as db:
        db.add(SimilarityGroup(id="deleted-global", target_path=deleted_path, target_key=deleted_path.casefold(),
                               action="delete", is_persistent=False, delete_reason="非技术参数"))
        db.add(SimilarityGroupMember(id="deleted-global-member", group_id="deleted-global", source_path=deleted_path,
                                     source_key=deleted_path.casefold(), is_canonical=True))
        db.add(CategoryMappingRule(id="deleted-terminal-rule", major_category="综合光端机", minor_category="综合业务光端机",
                                   scope_level="minor", source_path=deleted_path, source_key=deleted_path.casefold(),
                                   mode="override", action="delete"))
        db.commit()
        before = _snapshot(db.bind.url.database)
        result = service.history_coverage(db, section="delete_exceptions")
    assert result["summary"]["delete_exception_count"] == 2
    assert result["summary"]["delete_group_count"] == result["summary"]["delete_rule_count"] == 1
    rule = next(item for item in result["items"] if item["id"] == "delete-rule:deleted-terminal-rule")
    group = next(item for item in result["items"] if item["id"] == "delete-group:deleted-global")
    assert rule["scope"] == "minor" and (rule["major"], rule["minor"]) == ("综合光端机", "综合业务光端机")
    assert rule["source_path"] == deleted_path
    assert rule["source_id"] == "rule:deleted-terminal-rule"
    assert group["source_id"] == "group:deleted-global"
    assert rule["suggestion_status"] == group["suggestion_status"] == "not_scanned"
    assert _snapshot(db.bind.url.database) == before


def test_historical_global_delete_group_uses_the_same_split_and_impact_preview(history_rules):
    factory, paths, artifact, db_path = history_rules
    with factory() as db:
        db.get(SimilarityGroup, "history-global").action = "delete"
        db.commit()
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    for member in payload["mapping_snapshot"]["members"]:
        member["action"] = "delete"
    artifact.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    proposal = _split(paths)
    for destination in proposal["destinations"]:
        destination["target_path"] = paths[0]
    before = _snapshot(db_path)
    scan = _history_scan(factory, proposal)
    item = scan["items"][0]
    assert item["status"] == "pending", item["reason"]
    assert item["mapping_action"] == "delete"
    assert {change["action"] for change in service._changes(service._read(scan["id"]), [item])
            if change["operation"] == "set_category_rule"} == {"delete"}
    with factory() as db:
        preview = service.preview_selection(db, scan["id"], expected_version=scan["base_version"], item_ids=[item["id"]])
        coverage = service.history_coverage(db, section="delete_exceptions")
    assert preview["valid"], preview
    listed = next(row for row in coverage["items"] if row["source_id"] == "group:history-global")
    assert listed["suggestion_action"] == "split" and listed["suggestion_status"] == "pending"
    assert _snapshot(db_path) == before


def test_locked_persistent_group_rejects_ai_merge_and_manual_scope_or_target_change(history_rules):
    from features.field_review.similarity_group_service import commit_changes, current_mapping_version
    factory, paths, _, db_path = history_rules
    with factory() as db:
        source = db.get(SimilarityGroup, "history-global")
        source.is_persistent = source.is_locked = True
        target_path = "技术参数.物理特性.整机尺寸"
        db.add(SimilarityGroup(id="locked-target", target_path=target_path, target_key=target_path.casefold(),
                              action="map", is_persistent=True))
        db.add(SimilarityGroupMember(group_id="locked-target", source_path=target_path,
                                    source_key=target_path.casefold(), is_canonical=True))
        db.commit()
        version = current_mapping_version(db)
    before = _snapshot(db_path)
    proposal = {"source_id": "group:history-global", "action": "merge", "target_scope": "persistent",
                "target_id": "group:locked-target", "reason": "尝试合并已固定组", "evidence_refs": ["group:history-global"], "confidence": .9}
    scan = _history_scan(factory, proposal)
    assert scan["items"][0]["status"] == "needs_evidence" and "固定" in scan["items"][0]["reason"]
    for changes in (
        [{"operation": "set_group_persistent", "group_id": "history-global", "is_persistent": False}],
        [{"operation": "rename_group", "group_id": "history-global", "target_path": target_path}],
        [{"operation": "set_group_locked", "group_id": "history-global", "is_locked": False},
         {"operation": "set_group_persistent", "group_id": "history-global", "is_persistent": False}],
    ):
        with factory() as db, pytest.raises(ValueError, match="固定"):
            commit_changes(db, expected_version=version, changes=changes)
    assert _snapshot(db_path) == before
    with factory() as db:
        result = commit_changes(db, expected_version=version, changes=[
            {"operation": "set_group_locked", "group_id": "history-global", "is_locked": False}])
        assert result["version"] > version
        assert not db.get(SimilarityGroup, "history-global").is_locked
        assert db.get(SimilarityGroup, "history-global").is_persistent


def test_fixed_scope_blocks_category_exception_and_cannot_be_unlocked_by_restore(history_rules):
    from features.field_review.similarity_group_service import commit_changes, restore_version
    factory, paths, _, _ = history_rules
    with factory() as db:
        first = commit_changes(db, expected_version=0, changes=[
            {"operation": "set_group_locked", "group_id": "history-global", "is_locked": False}])
        second = commit_changes(db, expected_version=first["version"], changes=[
            {"operation": "set_group_persistent", "group_id": "history-global", "is_persistent": True}])
        locked = commit_changes(db, expected_version=second["version"], changes=[
            {"operation": "set_group_locked", "group_id": "history-global", "is_locked": True}])
        with pytest.raises(ValueError, match="固定"):
            commit_changes(db, expected_version=locked["version"], changes=[{
                "operation": "set_category_rule", "scope_level": "minor", "major": "光模块", "minor": "百兆",
                "source_path": paths[0], "mode": "disabled", "action": "map",
            }])
        with pytest.raises(ValueError, match="固定"):
            restore_version(db, target_version=first["version"], expected_version=locked["version"])
        unchanged = restore_version(db, target_version=second["version"], expected_version=locked["version"])
        assert unchanged["version"] > locked["version"]
        assert db.get(SimilarityGroup, "history-global").is_locked is True


def _model_session(tmp_path, monkeypatch, *, actual_model="gpt-6-sol", actual_effort="high"):
    from features.field_review.codex_readonly_mcp import GLOBAL_TOOLS
    home = tmp_path / "isolated-model-home"
    home.mkdir()
    home.joinpath("models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-6-sol", "shell_type": "local", "apply_patch_tool_type": "freeform"},
        {"slug": "gpt-6-astra", "shell_type": "local", "apply_patch_tool_type": "freeform"},
    ]}), encoding="utf-8")
    models = [{"model": name, "displayName": name, "defaultReasoningEffort": "medium",
               "supportedReasoningEfforts": [{"reasoningEffort": effort} for effort in ("medium", "high")]}
              for name in ("gpt-6-sol", "gpt-6-astra")]
    calls = []
    def request(request_id, method, params):
        calls.append((method, params))
        if method == "model/list":
            return {"data": models[:1], "nextCursor": "second"} if not params["cursor"] else {"data": models[1:]}
        if method == "thread/start":
            return {"thread": {"id": "selected-thread"}, "model": actual_model, "reasoningEffort": actual_effort}
        if method == "mcpServerStatus/list":
            return {"data": [{"name": "field_review_readonly", "tools": {tool["name"]: tool for tool in GLOBAL_TOOLS}}]}
        return {}
    @contextmanager
    def session(**kwargs):
        messages = iter([
            {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": '{"items":[]}'}}},
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ])
        yield request, lambda: next(messages), set(), home, tmp_path
    monkeypatch.setattr(codex, "_app_server", session)
    return calls


@pytest.mark.parametrize("model,effort", [("gpt-6-sol", "high"), ("gpt-6-astra", "medium")])
def test_selected_model_and_effort_reach_thread_and_turn_and_are_recorded(tmp_path, monkeypatch, model, effort):
    calls = _model_session(tmp_path, monkeypatch, actual_model=model, actual_effort=effort)
    result = codex.generate_recommendations({"mode": "global", "scan_subjects": []}, model=model, effort=effort)
    thread = next(params for method, params in calls if method == "thread/start")
    turn = next(params for method, params in calls if method == "turn/start")
    assert thread["model"] == turn["model"] == result["actual_model"] == model
    assert thread["config"]["model_reasoning_effort"] == turn["effort"] == result["actual_effort"] == effort
    assert thread["sandbox"] == "read-only" and turn["sandboxPolicy"] == {"type": "readOnly"}


@pytest.mark.parametrize("model,effort,actual_model,error", [
    ("not-advertised", "high", "gpt-6-sol", "不会自动替换模型"),
    ("gpt-6-sol", "ultra", "gpt-6-sol", "不支持该思考强度"),
    ("gpt-6-sol", "high", "gpt-6-astra", "实际模型或思考强度"),
])
def test_unsupported_or_silently_substituted_selection_never_starts_turn(tmp_path, monkeypatch, model, effort, actual_model, error):
    calls = _model_session(tmp_path, monkeypatch, actual_model=actual_model)
    with pytest.raises(codex.CodexRecommendationError, match=error):
        codex.generate_recommendations({"mode": "global", "scan_subjects": []}, model=model, effort=effort)
    assert "turn/start" not in {method for method, _ in calls}


def test_picker_reads_all_model_pages_without_creating_thread(tmp_path, monkeypatch):
    calls = _model_session(tmp_path, monkeypatch)
    picker = codex.get_available_models()
    assert {model["model"] for model in picker["models"]} == {"gpt-6-sol", "gpt-6-astra"}
    assert picker["default_model"] == "gpt-6-sol" and picker["default_effort"] == "high"
    assert all(model["supported_efforts"] == ["medium", "high"] for model in picker["models"])
    assert [method for method, _ in calls] == ["model/list", "model/list"]
