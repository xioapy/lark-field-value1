import json
import json
import uuid
from datetime import datetime
from pathlib import Path

import openpyxl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from models.task import Parameter
from features.shared.parameter_matcher import parameter_key
from schemas.task import CategoryMappingRule, DetailSkuCategory, DetailSkuCategoryDecision, MappingVersion, SimilarityGroup, SimilarityGroupMember, Task, TaskConfigSnapshot
from features.review_data.mapping_excel_v5 import export_v5_workbook, parse_catalog
from features.field_review.mapping_review_v5_service import (
    backfill_similarity_group_member_samples,
    complete_mapping_review,
    focused_mapping_review_suggestions,
    load_mapping_review,
    open_mapping_review_occurrence,
    open_similarity_group_member_path,
    prepare_mapping_review,
    preview_pre_replace,
    preview_mapping_collisions,
    recalculate_mapping_review,
    rebase_mapping_review,
    reopen_mapping_review,
    save_mapping_review_draft,
)
from features.field_review.similarity_group_service import (
    DuplicateSourcePathError,
    commit_changes,
    capture_first_parameter_samples,
    current_mapping_version,
    group_detail,
    list_groups,
    resolve_parameters,
    restore_version,
    runtime_mapping_snapshot,
    submitted_path_history,
    suggest_groups,
    version_diff,
)


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


def test_named_minor_group_recommends_other_members_only_within_group(db, tmp_path, monkeypatch):
    from config import settings
    from schemas.task import CategoryRecommendationGroup

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source, target = "接口参数.音频接口.回波损耗", "接口参数.音频接口.组内目标"
    group = CategoryRecommendationGroup(major="网络综合布线", name="跳线", minors_json=json.dumps(["7类屏蔽跳线", "鸭嘴跳线"]))
    db.add_all([group, CategoryMappingRule(
        major_category="网络综合布线", minor_category="鸭嘴跳线", scope_level="minor",
        source_path=source, source_key=source.casefold(), target_path=target,
        target_key=target.casefold(), mode="override", action="map", status="active",
    )])
    db.commit()
    review, _ = prepare_mapping_review(db, initial_draft={"apply_group_rules": False}, task_id="named-minor-group", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": "网络综合布线", "minor_category": "7类屏蔽跳线",
        "parameters": [parameter("回波损耗")],
    }])
    kwargs = dict(task_id=review["task_id"], draft=review["draft"], source_path=source, stage="category")
    assert not focused_mapping_review_suggestions(db, **kwargs)["suggestions"]
    result = focused_mapping_review_suggestions(db, category_group_id=group.id, **kwargs)
    assert [item["target_path"] for item in result["suggestions"]] == [target]
    assert result["suggestions"][0]["recommendation_scopes"] == [{"type": "category", "major": "网络综合布线", "minor": "鸭嘴跳线"}]
    group.major = "其他大类"
    db.commit()
    with pytest.raises(ValueError, match="不属于"):
        focused_mapping_review_suggestions(db, category_group_id=group.id, **kwargs)


def test_disabling_major_rule_restores_persistent_target_after_reload(db, tmp_path, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    group = create_group(db)
    source = "接口参数.音频接口.回波损耗"
    commit_changes(db, expected_version=current_mapping_version(db), changes=[
        {"operation": "set_group_persistent", "group_id": group["id"], "is_persistent": True},
        {"operation": "set_category_rule", "scope_level": "major", "major": "网络综合布线",
         "source_path": source, "target_path": "接口参数.音频接口.大类目标", "action": "map"},
    ])
    review, _ = prepare_mapping_review(db, task_id="disable-major-inheritance", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": "网络综合布线", "minor_category": "7类屏蔽跳线",
        "parameters": [parameter("回波损耗")],
    }])
    switched = save_mapping_review_draft(review["task_id"], {**review["draft"], "apply_major_rules": False}, db=db)
    for payload in (switched, load_mapping_review(review["task_id"])):
        item = payload["new_paths"][0]
        assert item["inherited_scope"] == "persistent"
        assert item["inherited_target_path"] == group["target_path"]
        assert payload["draft"]["assignments"][item["assignment_key"]]["target_path"] == group["target_path"]
    complete_mapping_review(db, task_id=review["task_id"], expected_version=switched["base_version"])
    result = resolve_parameters(db, [parameter("回波损耗")], category_scope=("网络综合布线", "7类屏蔽跳线"),
                                snapshot=load_mapping_review(review["task_id"])["mapping_snapshot"])
    assert parameter_key(result.parameters[0]) == group["target_path"]


def parameter(name: str, value: str = "10 dB") -> Parameter:
    return Parameter(一级="接口参数", 二级="音频接口", 参数名称=name, 参数值=value)


def test_formal_recommendation_cache_tracks_mapping_version(tmp_path):
    from features.field_review.mapping_review_v5_service import _cached_formal_recommendation

    engine = create_engine(f"sqlite:///{(tmp_path / 'recommendations.db').as_posix()}")
    Base.metadata.create_all(engine)
    calls = 0

    def calculate():
        nonlocal calls
        calls += 1
        return [{"target_path": "接口参数.音频接口.型号"}]

    try:
        with sessionmaker(bind=engine)() as session:
            session.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
            session.commit()
            first = _cached_formal_recommendation(session, ("test",), calculate)
            first[0]["target_path"] = "已修改的返回值"
            second = _cached_formal_recommendation(session, ("test",), calculate)
            assert second[0]["target_path"] == "接口参数.音频接口.型号"
            assert calls == 1

            session.add(MappingVersion(version=2, action="changed", summary_json="{}"))
            session.commit()
            _cached_formal_recommendation(session, ("test",), calculate)
            assert calls == 2
    finally:
        engine.dispose()


def test_sku_mapping_paths_are_ai_ordered_before_review_and_reused(db, tmp_path, monkeypatch):
    from config import settings
    from features.field_review.mapping_review_v5_service import mapping_review_v5_path

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    contexts = [{"sku": "SKU-1", "major_category": "工具", "minor_category": "仪表", "parameters": [
        parameter("规格", "100"), parameter("品牌", "博扬"), parameter("型号", "A1")]}]
    calls = []
    def fake_sort(task_id, fields, *, final=False):
        calls.append(fields)
        assert task_id == "task-ai-review" and not final
        assert [item["id"] for item in fields] == [1, 2, 3]
        assert {item["path"].split(".")[-1]: item["value"] for item in fields} == {
            "规格": "100", "品牌": "博扬", "型号": "A1"}
        assert all(set(item) == {"id", "path", "value", "major", "minor"} for item in fields)
        numbers = {item["path"].split(".")[-1]: item["id"] for item in fields}
        return [numbers[name] for name in ("品牌", "规格", "型号")]
    monkeypatch.setattr("features.field_review.meeting_ai.order_fields", fake_sort)
    review, _ = prepare_mapping_review(db, task_id="task-ai-review", phase="extract_premerge",
        contexts=contexts, ai_sort_before_review=True)
    assert [item["source_path"].split(".")[-1] for item in review["new_paths"]] == ["品牌", "规格", "型号"]
    assert review["ai_path_order_status"] == "ready"
    assert len(calls) == 1
    assert review["new_paths"][0]["occurrences"][0]["parameter_value"] == "博扬"
    again, _ = prepare_mapping_review(db, task_id="task-ai-review", phase="extract_premerge",
        contexts=contexts, ai_sort_before_review=True)
    assert [item["source_path"] for item in again["new_paths"]] == [item["source_path"] for item in review["new_paths"]]
    assert len(calls) == 1
    unchanged = mapping_review_v5_path("task-ai-review").read_bytes()
    contexts[0]["parameters"].append(parameter("额定功率", "10W"))
    def fail_sort(*args, **kwargs):
        raise ValueError("AI 排序结果无效")
    monkeypatch.setattr("features.field_review.meeting_ai.order_fields", fail_sort)
    with pytest.raises(ValueError, match="AI 排序结果无效"):
        prepare_mapping_review(db, task_id="task-ai-review", phase="extract_premerge",
            contexts=contexts, ai_sort_before_review=True)
    assert mapping_review_v5_path("task-ai-review").read_bytes() == unchanged
    recalculated, _ = prepare_mapping_review(db, task_id="task-ai-review", phase="extract_premerge", contexts=contexts)
    assert recalculated["ai_path_order_status"] == "stale"
    assert [item["source_path"].split(".")[-1] for item in recalculated["new_paths"]] == [
        "品牌", "规格", "型号", "额定功率"]


def test_pending_sku_review_can_rerun_ai_path_order_without_losing_draft(db, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from database import get_db
    from api.tasks import router
    from config import settings
    from features.field_review.mapping_review_v5_service import mapping_review_v5_path

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    task = Task(id="task-ai-sort-api", name="原路径排序", status="awaiting_review")
    db.add(task)
    db.add(TaskConfigSnapshot(task_id=task.id, task_type="sku_field_review", config_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(db, task_id=task.id, phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "parameters": [parameter("规格"), parameter("品牌"), parameter("型号")]}])
    original = [item["source_path"] for item in review["new_paths"]]
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    monkeypatch.setattr("features.field_review.meeting_ai.order_fields",
                        lambda task_id, fields, *, final=False: [item["id"] for item in reversed(fields)])
    response = client.post(f"/api/tasks/{task.id}/mapping-review/ai-sort-paths",
                           json={"expected_base_version": review["base_version"]})
    assert response.status_code == 200, response.text
    assert [item["source_path"] for item in response.json()["new_paths"]] == original[::-1]
    assert response.json()["ai_path_order_status"] == "ready"
    path = mapping_review_v5_path(task.id)
    before = path.read_bytes()
    def fail_sort(*args, **kwargs):
        raise ValueError("AI 排序结果无效")
    monkeypatch.setattr("features.field_review.meeting_ai.order_fields", fail_sort)
    failed = client.post(f"/api/tasks/{task.id}/mapping-review/ai-sort-paths",
                         json={"expected_base_version": review["base_version"]})
    assert failed.status_code == 409
    assert path.read_bytes() == before


@pytest.mark.parametrize("inherit_global,apply_category", [(False, True), (False, False), (True, True), (True, False)])
def test_task_mapping_policy_controls_mapping_and_deletion(db, tmp_path, monkeypatch, inherit_global, apply_category):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "create_group", "target_path": "接口参数.音频接口.全局删除", "action": "delete",
    }])
    db.add_all([
        CategoryMappingRule(major_category="光模块", minor_category="DAC", mode="override",
                            source_path="接口参数.音频接口.独立来源", source_key="接口参数.音频接口.独立来源",
                            target_path="接口参数.音频接口.小类目标", target_key="接口参数.音频接口.小类目标",
                            action="map", status="active"),
        CategoryMappingRule(major_category="光模块", minor_category="DAC", mode="inherit",
                            source_path="接口参数.音频接口.回波损耗", source_key="接口参数.音频接口.回波损耗",
                            target_path=detail["target_path"], target_key=detail["target_path"].casefold(),
                            action="map", status="active"),
    ])
    db.commit()
    review, contexts = prepare_mapping_review(db, task_id="task-policy", phase="extract_premerge",
        initial_draft={"inherit_global_mapping": inherit_global, "apply_category_rules": apply_category},
        contexts=[{"sku": "SKU-1", "major_category": "光模块", "minor_category": "DAC",
                   "parameters": [parameter("回波损耗"), parameter("全局删除"), parameter("独立来源")]}])
    names = {item.参数名称 for item in contexts[0]["parameters"]}
    assert ("回损" in names) is inherit_global
    assert ("回波损耗" in names) is not inherit_global
    assert ("全局删除" in names) is not inherit_global
    assert ("小类目标" in names) is apply_category
    assert ("独立来源" in names) is not apply_category
    assert review["draft"]["inherit_global_mapping"] is inherit_global
    assert review["draft"]["apply_category_rules"] is apply_category


def test_task_policy_switch_preserves_manual_choice_and_limits_final_snapshot(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "add_member", "group_id": detail["id"], "source_path": "接口参数.音频接口.另一个全局来源",
    }])
    review, _ = prepare_mapping_review(db, task_id="switch-policy", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "parameters": [parameter("回波损耗"), parameter("人工来源")],
    }])
    assert review["draft"]["inherit_global_mapping"] is False
    assert review["draft"]["apply_category_rules"] is True
    from features.field_review import mapping_review_v5_service as service

    with monkeypatch.context() as patch:
        def fail_rebase(*args, **kwargs):
            raise ValueError("计算失败")

        patch.setattr(service, "rebase_mapping_review", fail_rebase)
        with pytest.raises(ValueError, match="计算失败"):
            save_mapping_review_draft("switch-policy", {**review["draft"], "inherit_global_mapping": True}, db=db)
        assert load_mapping_review("switch-policy")["draft"] == review["draft"]
    manual = "接口参数.音频接口.人工来源"
    draft = {**review["draft"], "assignments": {manual: {
        "action": "map", "group_id": detail["id"], "target_path": detail["target_path"],
    }}, "inherit_global_mapping": True}
    inherited = save_mapping_review_draft("switch-policy", draft, db=db)
    assert manual in {item["source_path"] for item in inherited["new_paths"]}
    disabled = save_mapping_review_draft("switch-policy", {
        **inherited["draft"], "inherit_global_mapping": False, "apply_major_rules": False,
        "apply_category_rules": False,
    }, db=db)
    assert disabled["draft"]["assignments"][manual]["group_id"] == detail["id"]
    assert "接口参数.音频接口.回波损耗" in {item["source_path"] for item in disabled["new_paths"]}
    preview = preview_pre_replace(db, task_id="switch-policy", draft={**disabled["draft"], "pre_replace": {
        "mode": "level2", "source_level2": "", "target_level2": "音频接口",
        "standard_scope": "category", "standard_category_scope": {"major": "光模块", "minor": "DAC"},
    }})
    assert next(item for item in preview["rows"] if item["source_path"].endswith("回波损耗"))["matched"] is False
    with pytest.raises(ValueError, match="审核基线遗漏未处理路径"):
        complete_mapping_review(db, task_id="switch-policy", expected_version=disabled["base_version"])
    disabled["draft"]["assignments"]["接口参数.音频接口.回波损耗"] = {
        "action": "map", "group_id": detail["id"], "target_path": detail["target_path"],
    }
    save_mapping_review_draft("switch-policy", disabled["draft"])
    complete_mapping_review(db, task_id="switch-policy", expected_version=disabled["base_version"])
    completed = load_mapping_review("switch-policy")
    result = resolve_parameters(db, [parameter("人工来源"), parameter("另一个全局来源")], snapshot=completed["mapping_snapshot"])
    assert "接口参数.音频接口.另一个全局来源" in result.new_paths
    assert next(item for item in result.decisions if item["source_path"] == manual)["target_path"] == detail["target_path"]
    assert completed["draft"]["apply_category_rules"] is False


def create_group(db):
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    commit_changes(
        db,
        expected_version=1,
        changes=[{
            "operation": "create_group",
            "target_path": "接口参数.音频接口.回损",
            "members": [{"source_path": "接口参数.音频接口.回波损耗"}],
        }],
    )
    detail = group_detail(db, db.query(SimilarityGroup).first().id)
    return detail


def test_submitted_path_history_keeps_scope_and_target_without_restoring_other_rules(db):
    detail = create_group(db)
    source = "接口参数.音频接口.回波损耗"
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_group_persistent", "group_id": detail["id"], "is_persistent": True,
    }])
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_category_rule", "major": "光模块", "minor": "",
        "scope_level": "major", "source_path": source,
        "target_path": "接口参数.音频接口.大类目标", "action": "map",
    }])
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_category_rule", "major": "光模块", "minor": "25G",
        "source_path": source, "target_path": "接口参数.音频接口.小类目标", "action": "map",
    }])

    history = submitted_path_history(db, source)
    assert [(item["version"], item["mapping_scope"], item["target_path"]) for item in history] == [
        (5, "category", "接口参数.音频接口.小类目标"),
        (4, "major", "接口参数.音频接口.大类目标"),
        (3, "persistent", "接口参数.音频接口.回损"),
        (2, "global", "接口参数.音频接口.回损"),
    ]
    assert history[0]["category_scope"] == {"major": "光模块", "minor": "25G"}
    assert history[1]["category_scope"] == {"major": "光模块"}
    assert [item["mapping_scope"] for item in submitted_path_history(db, source, major="光模块", minor="另一个小类")] == [
        "major", "persistent", "global",
    ]
    assert submitted_path_history(db, "接口参数.音频接口.不存在") == []
    assert current_mapping_version(db) == 5


def test_group_list_separates_persistent_rules_before_pagination(db):
    first = create_group(db)
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "create_group", "target_path": "接口参数.音频接口.驻波比",
    }, {
        "operation": "set_group_persistent", "group_id": first["id"], "is_persistent": True,
    }])

    persistent = list_groups(db, is_persistent=True, page_size=1)
    global_rules = list_groups(db, is_persistent=False, page_size=1)
    assert persistent["total"] == global_rules["total"] == 1
    assert [group["id"] for group in persistent["items"]] == [first["id"]]
    assert global_rules["items"][0]["id"] != first["id"]


def test_four_rule_switches_are_independent_and_minor_wins(db):
    from features.field_review.mapping_review_v5_service import _draft_with_defaults, _task_mapping_snapshot

    detail = create_group(db)
    source = "接口参数.音频接口.回波损耗"
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_group_persistent", "group_id": detail["id"], "is_persistent": True,
    }, {
        "operation": "set_category_rule", "major": "光模块", "minor": "25G",
        "source_path": source, "target_path": "接口参数.音频接口.小类目标", "action": "map",
    }])
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_category_rule", "scope_level": "major", "origin": "manual",
        "major": "光模块", "source_path": source,
        "target_path": "接口参数.音频接口.大类目标", "action": "map",
    }])

    defaults = _draft_with_defaults({})
    assert defaults["inherit_global_mapping"] is False
    assert defaults["inherit_persistent_mapping"] is True
    assert defaults["apply_major_rules"] is True
    assert defaults["apply_category_rules"] is True

    def resolved_name(**switches):
        draft = {**defaults, "inherit_persistent_mapping": False,
                 "apply_major_rules": False, "apply_category_rules": False, **switches}
        result = resolve_parameters(
            db, [parameter("回波损耗")], category_scope=("光模块", "25G"),
            snapshot=_task_mapping_snapshot(db, draft),
        )
        return result.parameters[0].参数名称

    assert resolved_name() == "回波损耗"
    assert resolved_name(inherit_persistent_mapping=True) == "回损"
    assert resolved_name(apply_major_rules=True) == "大类目标"
    assert resolved_name(apply_category_rules=True) == "小类目标"
    assert resolved_name(apply_major_rules=True, apply_category_rules=True) == "小类目标"

    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_group_persistent", "group_id": detail["id"], "is_persistent": False,
    }])
    assert resolved_name(inherit_global_mapping=True) == "回损"


def test_category_rule_target_is_already_standard(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source = "产品规格信息.主要机械和环境性能.弯曲半径"
    target = "技术参数.主要机械和环境性能.弯曲半径"
    db.add(CategoryMappingRule(
        major_category="光缆", minor_category="", scope_level="major", origin="manual",
        source_path=source, source_key=source.casefold(),
        target_path=target, target_key=target.casefold(),
        action="map", mode="override", status="active",
    ))
    db.commit()
    row = Parameter(一级="技术参数", 二级="主要机械和环境性能", 参数名称="弯曲半径", 参数值="静态12.5D")

    for snapshot in (None, runtime_mapping_snapshot(db)):
        result = resolve_parameters(
            db, [row], category_scope=("光缆", "非金属光缆"), snapshot=snapshot,
        )
        assert result.new_paths == []
        assert result.parameters == [row]
        assert result.decisions[0]["reason"] == "原始结果已包含标准目标路径"

    review, _ = prepare_mapping_review(db, task_id="canonical-target", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": "光缆", "minor_category": "非金属光缆",
        "parameters": [row],
    }])
    assert review["status"] == "pending"
    assert len(review["new_paths"]) == 1
    assignment = review["draft"]["assignments"][review["new_paths"][0]["assignment_key"]]
    assert assignment["mapping_scope"] == "major"
    assert assignment["target_path"] == target


def test_major_rule_hit_stays_in_review_as_major_draft(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source = "接口参数.音频接口.回波损耗"
    target = "接口参数.音频接口.大类回损"
    db.add(CategoryMappingRule(
        major_category="光模块", minor_category="", scope_level="major", origin="manual",
        source_path=source, source_key=source.casefold(), mode="override",
        target_path=target, target_key=target.casefold(), action="map", status="active",
    ))
    db.commit()
    contexts = [
        {"sku": f"SKU-{minor}", "major_category": "光模块", "minor_category": minor,
         "parameters": [parameter("回波损耗")]}
        for minor in ("25G", "100G")
    ]
    review, _ = prepare_mapping_review(db, task_id="major-hit-review", phase="extract_premerge", contexts=contexts)
    assert len(review["new_paths"]) == 2
    for item in review["new_paths"]:
        assert item["source_path"] == source
        assignment = review["draft"]["assignments"][item["assignment_key"]]
        assert assignment["mapping_scope"] == "major"
        assert assignment["category_scope"] == {"major": "光模块"}
        assert assignment["target_path"] == target

    rebased = rebase_mapping_review(db, "major-hit-review", force_recalculate=True)
    assert len(rebased["new_paths"]) == 2
    complete_mapping_review(db, task_id="major-hit-review", expected_version=rebased["base_version"])
    assert db.query(CategoryMappingRule).filter_by(scope_level="minor").count() == 0
    assert resolve_parameters(db, [parameter("回波损耗")], category_scope=("光模块", "25G")).parameters[0].参数名称 == "大类回损"

    review, _ = prepare_mapping_review(db, task_id="major-hit-minor-choice", phase="extract_premerge", contexts=contexts)
    minor_item = next(item for item in review["new_paths"] if item["category_scope"]["minor"] == "25G")
    draft = review["draft"]
    draft["assignments"][minor_item["assignment_key"]] = {
        "action": "map", "new_target_path": "接口参数.音频接口.25G回损",
        "mapping_scope": "category", "category_scope": {"major": "光模块", "minor": "25G"},
    }
    save_mapping_review_draft("major-hit-minor-choice", draft)
    rebased = rebase_mapping_review(db, "major-hit-minor-choice", force_recalculate=True)
    assert rebased["draft"]["assignments"][minor_item["assignment_key"]]["mapping_scope"] == "category"
    complete_mapping_review(db, task_id="major-hit-minor-choice", expected_version=rebased["base_version"])
    assert db.query(CategoryMappingRule).filter_by(scope_level="minor").count() == 1
    assert resolve_parameters(db, [parameter("回波损耗")], category_scope=("光模块", "25G")).parameters[0].参数名称 == "25G回损"
    assert resolve_parameters(db, [parameter("回波损耗")], category_scope=("光模块", "100G")).parameters[0].参数名称 == "大类回损"


def test_conflicting_major_rule_hits_stay_pending_without_auto_drafts(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    target = "接口参数.音频接口.统一频率"
    for name in ("频率", "工作频率"):
        source = f"接口参数.音频接口.{name}"
        db.add(CategoryMappingRule(
            major_category="射频产品", minor_category="", scope_level="major", origin="manual",
            source_path=source, source_key=source.casefold(), mode="override",
            target_path=target, target_key=target.casefold(), action="map", status="active",
        ))
    db.commit()
    review, _ = prepare_mapping_review(db, task_id="major-collision", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": "射频产品", "minor_category": "40G线",
        "parameters": [parameter("频率", "DC-40G"), parameter("工作频率", "40G")],
    }])
    assert len(review["collisions"]) == 1
    assert {item["source_path"] for item in review["new_paths"]} == {
        "接口参数.音频接口.频率", "接口参数.音频接口.工作频率",
    }
    assert all(item["major_rule_hit"] for item in review["new_paths"])
    assert review["draft"]["assignments"] == {}
    rebased = rebase_mapping_review(db, "major-collision", force_recalculate=True)
    assert len(rebased["new_paths"]) == 2
    assert rebased["draft"]["assignments"] == {}


@pytest.mark.parametrize("level,minor", [("major", ""), ("category", "25G")])
def test_saving_review_refreshes_rule_prefill_but_keeps_manual_choice(db, tmp_path, monkeypatch, level, minor):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source = "接口参数.音频接口.回波损耗"
    old_target = "接口参数.音频接口.旧目标"
    new_target = "接口参数.音频接口.新目标"
    manual_target = "接口参数.音频接口.人工目标"
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.add(CategoryMappingRule(
        major_category="光模块", minor_category=minor,
        scope_level="major" if level == "major" else "minor", origin="manual",
        source_path=source, source_key=source.casefold(), mode="override",
        target_path=old_target, target_key=old_target.casefold(), action="map", status="active",
    ))
    db.commit()
    contexts = [{
        "sku": "SKU-1", "major_category": "光模块", "minor_category": "25G",
        "parameters": [parameter("回波损耗")],
    }]
    auto, _ = prepare_mapping_review(db, task_id=f"auto-{level}", phase="extract_premerge", contexts=contexts)
    manual, _ = prepare_mapping_review(db, task_id=f"manual-{level}", phase="extract_premerge", contexts=contexts)
    auto_key = auto["new_paths"][0]["assignment_key"]
    manual_key = manual["new_paths"][0]["assignment_key"]
    assert auto["draft"]["assignments"][auto_key]["mapping_scope"] == level
    assert auto["draft"]["assignments"][auto_key]["rule_prefill"] is True
    manual_draft = manual["draft"]
    manual_draft["assignments"][manual_key] = {
        "action": "map", "new_target_path": manual_target,
        "target_path": manual_target, "mapping_scope": level,
        "category_scope": {"major": "光模块", **({"minor": "25G"} if minor else {})},
    }
    save_mapping_review_draft(f"manual-{level}", manual_draft)

    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_category_rule", "major": "光模块", "minor": minor,
        "scope_level": "major" if level == "major" else "minor",
        "source_path": source, "target_path": new_target, "action": "map", "mode": "override",
    }])
    refreshed_auto = save_mapping_review_draft(f"auto-{level}", auto["draft"], db=db)
    refreshed_manual = save_mapping_review_draft(f"manual-{level}", manual_draft, db=db)

    assert refreshed_auto["draft"]["assignments"][auto_key]["target_path"] == new_target
    assert refreshed_manual["draft"]["assignments"][manual_key]["target_path"] == manual_target
    assert refreshed_auto["base_version"] == refreshed_manual["base_version"] == current_mapping_version(db)


def test_explicit_rebase_resets_path_decisions_and_preserves_other_edits(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source = "接口参数.音频接口.回波损耗"
    other = "接口参数.音频接口.人工来源"
    current_target = "接口参数.音频接口.当前目标"
    db.add(CategoryMappingRule(
        major_category="光模块", minor_category="", scope_level="major", origin="manual",
        source_path=source, source_key=source.casefold(), mode="override",
        target_path=current_target, target_key=current_target.casefold(), action="map", status="active",
    ))
    db.commit()
    review, _ = prepare_mapping_review(
        db, task_id="reset-decisions", phase="fill_prewrite", contexts=[{
            "sku": "SKU-1", "major_category": "光模块", "minor_category": "25G",
            "table_id": "tbl-review", "target_fields": [],
            "parameters": [parameter("回波损耗"), parameter("人工来源")],
        }],
    )
    key = next(item["assignment_key"] for item in review["new_paths"] if item["source_path"] == source)
    field_key = next(item["key"] for item in review["field_plan"] if item["status"] == "missing")
    draft = review["draft"]
    draft["assignments"][key] = {
        "action": "map", "target_path": "接口参数.音频接口.旧草稿目标",
        "new_target_path": "接口参数.音频接口.旧草稿目标",
        "mapping_scope": "major", "category_scope": {"major": "光模块"},
    }
    draft["assignments"][other] = {"action": "discard"}
    draft["priorities"] = {"old-group": {"old-member": 1}}
    draft["path_corrections"][other] = "接口参数.音频接口.纠正来源"
    draft["value_overrides"] = {"SKU-1": {source: "20 dB"}}
    draft["field_actions"][field_key] = "disabled"
    save_mapping_review_draft("reset-decisions", draft)

    rebased = rebase_mapping_review(db, "reset-decisions", reset_path_decisions=True)

    assert rebased["draft"]["assignments"][key]["target_path"] == current_target
    assert rebased["draft"]["assignments"][key]["rule_prefill"] is True
    assert other not in rebased["draft"]["assignments"]
    assert rebased["draft"]["priorities"] == {}
    assert rebased["mapping_snapshot"]["discarded_source_paths"] == []
    assert rebased["draft"]["path_corrections"][other] == "接口参数.音频接口.纠正来源"
    assert rebased["draft"]["value_overrides"]["SKU-1"][source] == "20 dB"
    assert rebased["draft"]["field_actions"][field_key] == "disabled"


def test_old_pending_review_recovers_major_hit_on_open(db, tmp_path, monkeypatch):
    from api.tasks import get_mapping_review_v5
    from config import settings
    from features.field_review.mapping_review_v5_service import mapping_review_v5_path

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source = "接口参数.音频接口.回波损耗"
    target = "接口参数.音频接口.大类回损"
    db.add(CategoryMappingRule(
        major_category="光模块", minor_category="", scope_level="major", origin="manual",
        source_path=source, source_key=source.casefold(), mode="override",
        target_path=target, target_key=target.casefold(), action="map", status="active",
    ))
    db.add(Task(id="old-major-hit", name="旧审核草稿", status="awaiting_review"))
    db.commit()
    review, _ = prepare_mapping_review(db, task_id="old-major-hit", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": "光模块", "minor_category": "25G",
        "parameters": [parameter("回波损耗")],
    }])
    review.pop("major_rule_hits_included")
    review["new_paths"] = []
    review["draft"]["assignments"] = {}
    mapping_review_v5_path("old-major-hit").write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError, match="遗漏大类命中字段"):
        complete_mapping_review(db, task_id="old-major-hit", expected_version=review["base_version"])
    restored = get_mapping_review_v5("old-major-hit", db=db)
    assert restored["major_rule_hits_included"] is True
    assert len(restored["new_paths"]) == 1
    assignment = restored["draft"]["assignments"][restored["new_paths"][0]["assignment_key"]]
    assert assignment["mapping_scope"] == "major"
    assert assignment["target_path"] == target


def test_minor_rules_never_promote_and_manual_major_can_be_overridden(db):
    create_group(db)
    source = "接口参数.音频接口.回波损耗"

    def set_minor(minor: str, target: str):
        commit_changes(db, expected_version=current_mapping_version(db), changes=[{
            "operation": "set_category_rule", "major": "光模块", "minor": minor,
            "source_path": source, "target_path": target, "action": "map",
        }])

    target = "接口参数.音频接口.大类共识"
    set_minor("25G", target)
    set_minor("40G", target)
    assert db.query(CategoryMappingRule).filter_by(major_category="光模块", scope_level="major").count() == 0
    assert resolve_parameters(db, [parameter("回波损耗")], category_scope=("光模块", "100G")).parameters[0].参数名称 == "回损"

    conflict = "接口参数.音频接口.小类分歧"
    set_minor("40G", conflict)
    assert resolve_parameters(db, [parameter("回波损耗")], category_scope=("光模块", "100G")).parameters[0].参数名称 == "回损"

    set_minor("40G", target)
    assert db.query(CategoryMappingRule).filter_by(major_category="光模块", scope_level="major").count() == 0

    manual = "接口参数.音频接口.人工大类"
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_category_rule", "scope_level": "major", "origin": "auto",
        "major": "光模块", "source_path": source, "target_path": manual, "action": "map",
    }])
    set_minor("40G", conflict)
    major = db.query(CategoryMappingRule).filter_by(major_category="光模块", scope_level="major").one()
    assert (major.origin, major.status, major.target_path) == ("manual", "active", manual)
    assert resolve_parameters(db, [parameter("回波损耗")], category_scope=("光模块", "100G")).parameters[0].参数名称 == "人工大类"
    assert resolve_parameters(db, [parameter("回波损耗")], category_scope=("光模块", "40G")).parameters[0].参数名称 == "小类分歧"

    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "reset_auto_major_rule", "major": "光模块", "source_path": source,
    }])
    db.refresh(major)
    assert major.origin == "manual" and major.status == "archived"
    set_minor("40G", target)
    assert major.status == "archived"


def test_existing_auto_major_rules_retired_without_minor_copies_and_restore(db, monkeypatch):
    from features.field_review.similarity_group_service import (
        _category_rule_json, _change, _next_version, ensure_auto_major_rules_retired,
    )
    from features.detail_catalog import detail_path_index_service as index_service
    from schemas.task import DetailCatalogPathIndexState

    monkeypatch.setattr(index_service, "schedule_path_index_rebuild", lambda: None)

    create_group(db)
    source = "接口参数.音频接口.回波损耗"
    target = "接口参数.音频接口.大类共识"
    own = "接口参数.音频接口.小类专属"
    db.add_all([
        DetailSkuCategory(sku=f"SKU-{minor}", major_category="光模块", minor_category=minor,
                          source_row=index + 1, import_version=1)
        for index, minor in enumerate(("25G", "40G", "100G", "150G"))
    ])
    db.add_all([
        CategoryMappingRule(major_category="光模块", minor_category="25G", scope_level="minor",
                            source_path=source, source_key=source.casefold(), mode="override",
                            target_path=target, target_key=target.casefold(), action="map"),
        CategoryMappingRule(major_category="光模块", minor_category="40G", scope_level="minor",
                            source_path=source, source_key=source.casefold(), mode="inherit",
                            target_path=source, target_key=source.casefold(), action="map"),
        CategoryMappingRule(major_category="光模块", minor_category="100G", scope_level="minor",
                            source_path=source, source_key=source.casefold(), mode="override",
                            target_path=own, target_key=own.casefold(), action="map"),
    ])
    version = _next_version(db, expected_version=current_mapping_version(db),
                            action="legacy_auto_setup", summary={})
    automatic = CategoryMappingRule(major_category="光模块", minor_category="", scope_level="major",
                                    origin="auto", source_path=source, source_key=source.casefold(),
                                    mode="override", target_path=target, target_key=target.casefold(), action="map",
                                    first_sku="SKU-25G", hit_count=2, source_file=r"D:\images\SKU-25G",
                                    first_parameter_value="10 dB")
    db.add(automatic)
    db.flush()
    _change(db, version, "category_rule", automatic.id, None, _category_rule_json(automatic))
    db.commit()

    def effective(minor):
        return resolve_parameters(db, [parameter("回波损耗")], category_scope=("光模块", minor)).parameters[0].参数名称

    expected = ["大类共识", "大类共识", "小类专属", "大类共识"]
    assert [effective(minor) for minor in ("25G", "40G", "100G", "150G")] == expected
    first = ensure_auto_major_rules_retired(db)
    assert first["version"] == version + 1 and first["changes"] == 1
    assert db.get(DetailCatalogPathIndexState, 1).status == "stale"
    db.refresh(automatic)
    assert automatic.status == "archived"
    assert [effective(minor) for minor in ("25G", "40G", "100G", "150G")] == ["大类共识", "回损", "小类专属", "回损"]
    assert db.query(CategoryMappingRule).filter_by(scope_level="minor", origin="migrated", status="active").count() == 0
    assert ensure_auto_major_rules_retired(db) == {"version": first["version"], "changes": 0}
    db.add(DetailSkuCategory(sku="SKU-200G", major_category="光模块", minor_category="200G", source_row=5, import_version=2))
    db.commit()
    assert effective("200G") == "回损"
    restored = restore_version(db, target_version=version, expected_version=current_mapping_version(db))
    assert restored["version"] > first["version"]
    assert db.query(CategoryMappingRule).filter_by(scope_level="major", origin="auto", status="active").count() == 0
    assert [effective(minor) for minor in ("25G", "40G", "100G", "150G")] == ["大类共识", "回损", "小类专属", "回损"]
    assert effective("200G") == "回损"


@pytest.mark.parametrize("mode,action,expected", [
    ("override", "delete", []),
    ("disabled", "map", ["回波损耗"]),
])
def test_auto_major_retirement_removes_automatic_deletion_and_disabled_rules(db, mode, action, expected):
    from features.field_review.similarity_group_service import ensure_auto_major_rules_retired

    create_group(db)
    source = "接口参数.音频接口.回波损耗"
    target = "接口参数.音频接口.回损"
    db.add(DetailSkuCategory(sku="SKU-25G", major_category="光模块", minor_category="25G",
                             source_row=1, import_version=1))
    db.add(CategoryMappingRule(major_category="光模块", minor_category="", scope_level="major",
                               origin="auto", source_path=source, source_key=source.casefold(),
                               mode=mode, target_path=target, target_key=target.casefold(), action=action))
    db.commit()
    def resolved():
        return [item.参数名称 for item in resolve_parameters(
            db, [parameter("回波损耗")], category_scope=("光模块", "25G"),
        ).parameters]
    assert resolved() == expected
    ensure_auto_major_rules_retired(db)
    assert resolved() == ["回损"]
    assert db.query(CategoryMappingRule).filter_by(scope_level="minor", minor_category="25G").count() == 0


def test_legacy_auto_major_copies_are_reverted_from_version_history(db, monkeypatch):
    from features.field_review.similarity_group_service import (
        _category_rule_json, _change, _next_version, ensure_auto_major_rules_retired, snapshot_at_version,
    )
    from features.detail_catalog import detail_path_index_service as index_service

    monkeypatch.setattr(index_service, "schedule_path_index_rebuild", lambda: None)
    create_group(db)
    source = "接口参数.音频接口.回波损耗"
    target = "接口参数.音频接口.大类共识"
    inherited = CategoryMappingRule(
        major_category="光模块", minor_category="40G", scope_level="minor", source_path=source,
        source_key=source.casefold(), mode="inherit", target_path=source, target_key=source.casefold(),
    )
    copied = CategoryMappingRule(
        major_category="光模块", minor_category="100G", scope_level="minor", source_path=source,
        source_key=source.casefold(), mode="override", target_path=target, target_key=target.casefold(),
        origin="migrated",
    )
    db.add_all([inherited, copied])
    db.flush()
    original = _category_rule_json(inherited)
    split_version = _next_version(db, expected_version=current_mapping_version(db),
                                  action="split_auto_major_rules", summary={})
    inherited.origin, inherited.mode, inherited.target_path, inherited.target_key = (
        "migrated", "override", target, target.casefold()
    )
    db.flush()
    _change(db, split_version, "category_rule", inherited.id, original, _category_rule_json(inherited))
    _change(db, split_version, "category_rule", copied.id, None, _category_rule_json(copied))
    db.commit()

    copied.first_sku, copied.first_parameter_value = "SKU-100G", "10 dB"  # 证据回填不改变复制规则身份。
    db.commit()
    retired = ensure_auto_major_rules_retired(db)
    assert retired["changes"] == 2
    assert db.get(CategoryMappingRule, copied.id) is None
    db.refresh(inherited)
    assert _category_rule_json(inherited) == original
    assert ensure_auto_major_rules_retired(db)["changes"] == 0
    restored = restore_version(db, target_version=split_version, expected_version=current_mapping_version(db))
    assert restored["changes"] > 0
    assert db.get(CategoryMappingRule, copied.id) is None
    db.refresh(inherited)
    assert _category_rule_json(inherited) == original
    assert snapshot_at_version(db, restored["version"])["category_rule"].get(copied.id) is None
    assert snapshot_at_version(db, retired["version"])["category_rule"].get(copied.id) is None


def test_existing_minor_fields_backfill_is_audited_and_idempotent(db):
    from schemas.task import DetailSkuParameter
    from features.field_review.similarity_group_service import ensure_major_rules_migrated

    create_group(db)
    source = "接口参数.音频接口.回波损耗"
    db.add(DetailSkuCategory(
        sku="SKU-25G", major_category="光模块", minor_category="25G",
        source_row=1, import_version=1,
    ))
    db.add(DetailSkuParameter(
        sku="SKU-25G", position=0, source_path=source, parameter_value="10 dB",
        source_task_id="reviewed", source_completed_at=datetime(2026, 9, 20),
    ))
    db.commit()

    before = current_mapping_version(db)
    first = ensure_major_rules_migrated(db)
    assert first["version"] == before + 1 and first["changes"] == 1
    assert db.query(CategoryMappingRule).filter_by(scope_level="minor", mode="inherit").count() == 1
    assert db.query(CategoryMappingRule).filter_by(scope_level="major", status="active").count() == 0
    second = ensure_major_rules_migrated(db)
    assert second == {"version": first["version"], "changes": 0}
    assert current_mapping_version(db) == first["version"]


@pytest.mark.parametrize("new_group", [False, True])
def test_draft_collision_preflight_blocks_commit_and_applies_rank_atomically(db, tmp_path, monkeypatch, new_group):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    target = "接口参数.音频接口.新标准" if new_group else detail["target_path"]
    contexts = [{"sku": str(index), "parameters": [parameter("来源A", "A"), parameter("来源B", "B")]}
                for index in range(3)]
    review, _ = prepare_mapping_review(db, task_id="draft-collision", phase="extract_premerge", contexts=contexts)
    assert review["collisions"] == []
    draft = {"assignments": {item["source_path"]: {"action": "map", "new_target_path": target}
                             for item in review["new_paths"]}}
    version = current_mapping_version(db)
    preview = preview_mapping_collisions(db, task_id="draft-collision", draft=draft)
    assert len(preview["collisions"]) == 1
    collision = preview["collisions"][0]
    assert collision["context_count"] == 3
    assert {item["value"] for item in collision["sources"]} == {"A", "B"}
    assert current_mapping_version(db) == version
    save_mapping_review_draft("draft-collision", draft)
    with pytest.raises(ValueError, match="草稿应用后仍存在目标冲突"):
        complete_mapping_review(db, task_id="draft-collision", expected_version=version)
    assert current_mapping_version(db) == version
    assert load_mapping_review("draft-collision")["status"] == "pending"
    winner = next(item for item in collision["sources"] if item["value"] == "B")
    draft["priorities"] = {collision["group_id"]: {winner["member_id"]: 1}}
    assert preview_mapping_collisions(db, task_id="draft-collision", draft=draft)["collisions"] == []
    save_mapping_review_draft("draft-collision", draft)
    rebased = rebase_mapping_review(db, "draft-collision")
    assert rebased["draft"]["priorities"] == draft["priorities"]
    assert rebased["collisions"] == []
    complete_mapping_review(db, task_id="draft-collision", expected_version=version)
    for context in contexts:
        resolution = resolve_parameters(db, context["parameters"], snapshot=load_mapping_review("draft-collision")["mapping_snapshot"])
        assert resolution.collisions == []
        assert [item.参数值 for item in resolution.parameters] == ["B"]


def test_rebase_recalculates_when_retained_paths_miss_unresolved_source(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service

    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    review, _ = prepare_mapping_review(
        db, task_id="stale-paths", phase="extract_premerge",
        initial_draft={"inherit_global_mapping": True},
        contexts=[{"sku": "SKU-1", "parameters": [parameter("回波损耗"), parameter("人工来源")]}],
    )
    assert {item["source_path"] for item in review["new_paths"]} == {"接口参数.音频接口.人工来源"}
    stale_draft = {
        **review["draft"], "inherit_global_mapping": False,
        "assignments": {"接口参数.音频接口.人工来源": {
            "action": "map", "group_id": detail["id"], "target_path": detail["target_path"],
        }},
    }
    save_mapping_review_draft("stale-paths", stale_draft)
    with pytest.raises(ValueError, match="审核基线遗漏未处理路径.*回波损耗"):
        complete_mapping_review(db, task_id="stale-paths", expected_version=review["base_version"])

    rebased = rebase_mapping_review(db, "stale-paths")
    assert {item["source_path"] for item in rebased["new_paths"]} == {
        "接口参数.音频接口.人工来源", "接口参数.音频接口.回波损耗",
    }
    assert rebased["draft"]["assignments"]["接口参数.音频接口.人工来源"]["group_id"] == detail["id"]


def test_collision_preview_respects_context_discard_and_canonical_winner(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    contexts = [{"sku": "1", "parameters": [parameter("来源A", "值A")]},
                {"sku": "2", "parameters": [parameter("来源B", "值B")]}]
    review, _ = prepare_mapping_review(db, task_id="separate", phase="fill_prewrite", contexts=contexts)
    draft = {"assignments": {item["source_path"]: {"action": "map", "group_id": detail["id"]}
                             for item in review["new_paths"]}}
    assert preview_mapping_collisions(db, task_id="separate", draft=draft)["collisions"] == []
    review["contexts"][0]["parameters"].extend(review["contexts"][1]["parameters"])
    service._write(service.mapping_review_v5_path("separate"), review)
    assert preview_mapping_collisions(db, task_id="separate", draft=draft)["collisions"]
    draft["assignments"]["接口参数.音频接口.来源A"] = {"action": "discard"}
    assert preview_mapping_collisions(db, task_id="separate", draft=draft)["collisions"] == []
    draft["assignments"]["接口参数.音频接口.来源A"] = {"action": "map", "group_id": detail["id"]}
    review["contexts"][0]["parameters"].append(parameter("回损").model_dump())
    service._write(service.mapping_review_v5_path("separate"), review)
    assert preview_mapping_collisions(db, task_id="separate", draft=draft)["collisions"] == []


def test_reopen_recomputes_collision_from_committed_mapping(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    review, _ = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True}, task_id="legacy-failure", phase="extract_premerge", contexts=[{
        "sku": "1", "parameters": [parameter("回波损耗", "10 dB"), parameter("来源B", "11 dB")],
    }])
    commit_changes(db, expected_version=review["base_version"], changes=[{
        "operation": "add_member", "group_id": detail["id"], "source_path": "接口参数.音频接口.来源B",
    }])
    review["status"] = "completed"
    review["mapping_snapshot"] = runtime_mapping_snapshot(db)
    service._write(service.mapping_review_v5_path("legacy-failure"), review)
    assert review["collisions"] == []
    reopened = reopen_mapping_review(db, "legacy-failure")
    assert len(reopened["collisions"]) == 1
    assert reopened["collisions"][0]["target_path"] == detail["target_path"]
    assert reopened["status"] == "pending"


def test_review_defers_suggestions_until_a_path_is_selected(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    create_group(db)
    def unexpected(*args, **kwargs):
        raise AssertionError("initial review must not score every group")

    monkeypatch.setattr(service, "suggest_groups", unexpected)
    review, _ = prepare_mapping_review(db, task_id="repeated", phase="extract_premerge", contexts=[
        {"sku": str(index), "parameters": [parameter("未知A"), parameter("未知B")]}
        for index in range(12)
    ])
    for item in review["new_paths"]:
        assert len(item["occurrences"]) == 12
        assert item["suggestions"] == []


def test_task_discard_survives_rebase_and_only_skips_this_task(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    create_group(db)
    source = "接口参数.音频接口.临时说明"
    contexts = [{"sku": str(index), "parameters": [parameter("临时说明", str(index))]}
                for index in range(3)]
    review, _ = prepare_mapping_review(db, task_id="discard", phase="fill_prewrite", contexts=contexts)
    save_mapping_review_draft("discard", {"assignments": {source: {"action": "discard"}}})
    # 其他任务后来将同一路径加入全局映射，本任务的舍弃仍然优先生效。
    commit_changes(db, expected_version=review["base_version"], changes=[{
        "operation": "create_group", "target_path": source,
    }])
    rebased = rebase_mapping_review(db, "discard")
    assert rebased["draft"]["assignments"][source] == {"action": "discard"}
    assert len(rebased["new_paths"][0]["occurrences"]) == 3
    assert rebased["field_plan"] == []
    version = current_mapping_version(db)
    result = complete_mapping_review(db, task_id="discard", expected_version=version)
    assert result["changes"] == 0
    assert current_mapping_version(db) == version
    completed = load_mapping_review("discard")
    for context in contexts:
        resolution = resolve_parameters(db, context["parameters"], snapshot=completed["mapping_snapshot"])
        assert resolution.parameters == []
        assert resolution.new_paths == []
        assert resolution.decisions[0]["action"] == "discard"
        assert resolve_parameters(db, context["parameters"]).parameters
    reopened = reopen_mapping_review(db, "discard")
    assert reopened["mapping_snapshot"]["discarded_source_paths"] == [source]
    # 撤销后，同任务再次按全局规则恢复参数。
    save_mapping_review_draft("discard", {"assignments": {}, "inherit_global_mapping": True})
    restored = rebase_mapping_review(db, "discard")
    assert restored["new_paths"] == []
    assert restored["field_plan"][0]["target_path"] == source
    assert restored['draft']['field_actions'] == {}
    restored['draft']['field_actions'][restored['field_plan'][0]['key']] = 'create_field'
    save_mapping_review_draft('discard', restored['draft'], db=db)
    complete_mapping_review(db, task_id="discard", expected_version=restored["base_version"])
    restored_snapshot = load_mapping_review("discard")["mapping_snapshot"]
    assert restored_snapshot["discarded_source_paths"] == []
    assert resolve_parameters(db, contexts[0]["parameters"], snapshot=restored_snapshot).parameters


def test_rebase_failure_preserves_entire_previous_review(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    create_group(db)
    prepare_mapping_review(db, task_id="atomic", phase="extract_premerge", contexts=[{
        "parameters": [parameter("未知")],
    }])
    original = service.mapping_review_v5_path("atomic").read_bytes()

    def fail(*args, **kwargs):
        raise ValueError("草稿恢复失败")

    monkeypatch.setattr(service, "_rebase_draft", fail)
    with pytest.raises(ValueError, match="草稿恢复失败"):
        rebase_mapping_review(db, "atomic")
    assert service.mapping_review_v5_path("atomic").read_bytes() == original


def test_discard_happens_before_correction_collision_and_ordering(db):
    from features.field_review.field_ordering_service import mapped_order_parameters
    raw = [parameter("说明", "错误"), parameter("中间字段"), parameter("有效参数", "正确")]
    snapshot = {
        "members": [],
        "discarded_source_paths": ["接口参数.音频接口.说明"],
        "path_corrections": {"接口参数.音频接口.说明": "接口参数.音频接口.有效参数"},
    }
    resolution = resolve_parameters(db, raw, snapshot=snapshot)
    assert [item.参数名称 for item in mapped_order_parameters(raw, resolution, snapshot)] == ["中间字段", "有效参数"]
    assert [item.参数值 for item in resolution.parameters] == ["10 dB", "正确"]


def test_stale_review_cannot_submit_or_overwrite_rebased_draft(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    create_group(db)
    review, _ = prepare_mapping_review(db, task_id="stale", phase="extract_premerge", contexts=[{
        "parameters": [parameter("未知")],
    }])
    commit_changes(db, expected_version=review["base_version"], changes=[{
        "operation": "create_group", "target_path": "接口参数.音频接口.另一个标准",
    }])
    with pytest.raises(ValueError, match="刷新页面不会更新审核基线"):
        complete_mapping_review(db, task_id="stale", expected_version=review["base_version"])
    rebase_mapping_review(db, "stale")
    with pytest.raises(ValueError, match="审核基线已更新"):
        save_mapping_review_draft("stale", {"_base_version": review["base_version"], "assignments": {}})


def test_suggest_groups_can_return_all_ranked_standard_groups(db):
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    commit_changes(
        db,
        expected_version=1,
        changes=[{
            "operation": "create_group",
            "target_path": f"接口参数.音频接口.测试字段{index}",
        } for index in range(6)],
    )

    top_five = suggest_groups(db, "接口参数.音频接口.测试字段")
    all_suggestions = suggest_groups(db, "接口参数.音频接口.测试字段", include_all=True)

    assert len(top_five) == 5
    assert len(all_suggestions) == 6
    assert all(item["member_count"] == 1 for item in all_suggestions)
    assert all_suggestions == sorted(
        all_suggestions,
        key=lambda item: (-item["score"], item["target_path"]),
    )


def test_focused_suggestions_can_search_groups_outside_default_top_five(db, tmp_path, monkeypatch):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    commit_changes(db, expected_version=1, changes=[{
        "operation": "create_group",
        "target_path": f"接口参数.音频接口.测试字段{index}",
        "members": ([{"source_path": "接口参数.音频接口.隐藏来源"}] if index == 6 else []),
    } for index in range(7)])
    review, _ = prepare_mapping_review(db, task_id="search-outside-top-five", phase="extract_premerge", contexts=[{
        "parameters": [parameter("测试字段")],
    }])
    source = review["new_paths"][0]["source_path"]
    default = focused_mapping_review_suggestions(db, task_id="search-outside-top-five", draft={}, source_path=source)
    searched = focused_mapping_review_suggestions(db, task_id="search-outside-top-five", draft={}, source_path=source, search="隐藏来源")

    assert len(default["suggestions"]) == 5
    assert [item["target_path"] for item in searched["suggestions"]] == ["接口参数.音频接口.测试字段6"]


def test_feishu_fields_rank_only_writable_parameters_in_occurrence_tables(db, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    source, similar = "接口参数.音频接口.尺寸", "接口参数.音频接口.整机尺寸"
    fields = [
        {"field_name": source, "type": 1}, {"field_name": similar, "type": "text"},
        {"field_name": "接口参数.音频接口.附件", "type": 17},
        {"field_name": "接口参数.音频接口.只读", "type": 1, "is_read_only": True},
        {"field_name": "接口参数.音频接口.主键", "type": 1, "is_primary": True},
        {"field_name": "商品编号", "type": 1},
        {"field_name": "接口参数.音频接口.Gain", "type": 1},
        {"field_name": "接口参数.音频接口.gain", "type": 1},
    ]
    review, _ = prepare_mapping_review(db, task_id="feishu-fields", phase="fill_prewrite", contexts=[
        {"table_id": "a", "sku": "A", "parameters": [parameter("尺寸")], "field_metadata": fields},
        {"table_id": "other", "sku": "B", "parameters": [parameter("不同原字段")],
         "field_metadata": [{"field_name": "接口参数.音频接口.其他表字段", "type": 1}]},
    ])
    import logging
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        result = focused_mapping_review_suggestions(db, task_id="feishu-fields", draft={}, source_path=source)
    assert any("mapping_suggestions_db" in record.message and "queries=" in record.message for record in caplog.records)
    assert any("standard_seconds=" in record.message and "feishu_seconds=" in record.message for record in caplog.records)
    from features.field_review import mapping_review_v5_service as review_service
    independent = review_service.focused_feishu_field_suggestions("feishu-fields", {}, source)
    assert independent["feishu_fields"] == result["feishu_fields"]
    with monkeypatch.context() as patch:
        patch.setattr(review_service, "_build_virtual_groups", lambda *args: pytest.fail("不应等待标准组"))
        assert review_service.focused_feishu_field_suggestions("feishu-fields", {}, source) == independent
        corrected_independent = review_service.focused_feishu_field_suggestions("feishu-fields", {"path_corrections": {source: similar}}, source)
        assert corrected_independent["feishu_fields"][0]["target_path"] == similar
        hits = review_service._rank_feishu_fields.cache_info().hits
        review_service.focused_feishu_field_suggestions("feishu-fields", {}, source)
        assert review_service._rank_feishu_fields.cache_info().hits > hits
        assert review_service._rank_feishu_fields(source, (source,))[0]["target_path"] == source
    assert [item["target_path"] for item in result["feishu_fields"]] == [source, similar]
    assert result["feishu_fields"][0]["score"] == 100
    from models.task import MappingReviewFocusedSuggestionResponse
    public = MappingReviewFocusedSuggestionResponse.model_validate(result).model_dump()
    assert public["feishu_fields"] == [{"target_path": source, "score": 100},
                                       {"target_path": similar, "score": result["feishu_fields"][1]["score"]}]
    corrected = focused_mapping_review_suggestions(db, task_id="feishu-fields",
        draft={"path_corrections": {source: similar}}, source_path=source)
    assert corrected["feishu_fields"][0]["target_path"] == similar
    assert corrected["feishu_fields"][0]["score"] == 100
    saved = save_mapping_review_draft("feishu-fields", {"assignments": {
        source: {"action": "map", "target_path": similar, "new_target_path": similar, "mapping_scope": "global"},
    }}, db=db)
    assert saved["draft"]["assignments"][source]["target_path"] == similar
    assert db.query(SimilarityGroup).count() == 0


@pytest.mark.parametrize("phase", ["fill_prewrite", "extract_premerge"])
def test_feishu_fields_require_shared_writable_field_in_all_affected_tables(db, tmp_path, monkeypatch, phase):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    shared, private = "接口参数.音频接口.共有字段", "接口参数.音频接口.仅A表"
    contexts = [{"table_id": table, "sku": table, "parameters": [parameter("待映射")],
                 "field_metadata": [{"field_name": name, "type": 1} for name in names]}
                for table, names in [("a", [shared, private]), ("b", [shared])]]
    prepare_mapping_review(db, task_id="feishu-common", phase=phase, contexts=contexts)
    result = focused_mapping_review_suggestions(db, task_id="feishu-common", draft={}, source_path="接口参数.音频接口.待映射")
    assert [item["target_path"] for item in result["feishu_fields"]] == ([shared] if phase == "fill_prewrite" else [])
    if phase == "fill_prewrite":
        contexts[1]["field_metadata"] = []
        prepare_mapping_review(db, task_id="feishu-missing-fields", phase=phase, contexts=contexts)
        result = focused_mapping_review_suggestions(db, task_id="feishu-missing-fields", draft={}, source_path="接口参数.音频接口.待映射")
        assert result["feishu_fields"] == []


def test_feishu_field_cache_tracks_metadata_changes():
    from features.field_review.mapping_review_v5_service import _writable_parameter_fields
    name = "接口参数.音频接口.尺寸"
    assert dict(_writable_parameter_fields(((name, "1", False, False),)))
    assert not _writable_parameter_fields(((name, "1", False, True),))
    assert not _writable_parameter_fields(((name, "17", False, False),))


def test_original_duplicate_aborts_whole_context(db):
    with pytest.raises(DuplicateSourcePathError):
        resolve_parameters(db, [parameter("回损"), parameter("回损", "12 dB")], context="SKU-1")


def test_identical_original_duplicate_is_deduplicated(db):
    result = resolve_parameters(db, [parameter("回损"), parameter("回损")], context="SKU-1")

    assert len(result.parameters) == 1
    assert result.parameters[0].参数值 == "10 dB"


def test_canonical_member_wins_over_mapped_member(db):
    create_group(db)
    result = resolve_parameters(db, [parameter("回波损耗", "12 dB"), parameter("回损", "10 dB")])
    assert [item.参数名称 for item in result.parameters] == ["回损"]
    assert result.parameters[0].参数值 == "10 dB"
    assert result.removals[0]["source_path"].endswith("回波损耗")
    assert {item["retained"] for item in result.decisions} == {True, False}


def test_category_rule_overrides_global_mapping_and_known_path_enters_review(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    create_group(db)
    scope = ("设备", "光端机")
    raw = [parameter("回波损耗", "12 dB")]

    db.add(CategoryMappingRule(
        major_category=scope[0], minor_category=scope[1],
        source_path="接口参数.音频接口.回波损耗",
        source_key="接口参数.音频接口.回波损耗".casefold(),
        mode="override",
        target_path="接口参数.音频接口.小类回损",
        target_key="接口参数.音频接口.小类回损".casefold(),
        action="map",
    ))
    db.commit()
    resolved = resolve_parameters(db, raw, category_scope=scope)
    assert resolved.parameters[0].参数名称 == "小类回损"
    assert resolve_parameters(db, raw, category_scope=("设备", "转换器")).parameters[0].参数名称 == "回损"
    from features.detail_catalog.detail_path_index_service import active_mapping_map
    assert active_mapping_map(db, scope)["接口参数.音频接口.回波损耗".casefold()][1].endswith("小类回损")

    db.query(CategoryMappingRule).delete()
    db.add(DetailSkuCategory(
        sku="KNOWN-SKU", major_category=scope[0], minor_category=scope[1],
        source_row=1, import_version=1,
    ))
    db.commit()
    assert service.mapping_category_scope(db, {
        "sku": "SKU-1", "table_name": scope[1],
    }) == scope
    review, _ = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True}, task_id="category-review", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "table_name": scope[1], "parameters": raw,
    }])
    assert len(review["new_paths"]) == 1
    item = review["new_paths"][0]
    assert item["requires_category_confirmation"] is True
    assert item["category_scope"] == {"major": scope[0], "minor": scope[1]}
    assert item["current_target_path"].endswith("回损")
    assert review["draft"]["assignments"][item["assignment_key"]]["action"] == "inherit"
    review["draft"]["assignments"][item["assignment_key"]] = {
        "action": "map",
        "new_target_path": "接口参数.音频接口.小类回损",
        "target_path": "接口参数.音频接口.小类回损",
    }
    save_mapping_review_draft("category-review", review["draft"])
    complete_mapping_review(
        db, task_id="category-review", expected_version=current_mapping_version(db),
    )
    rule = db.query(CategoryMappingRule).filter_by(scope_level="minor").one()
    assert rule.mode == "override"
    assert resolve_parameters(db, raw, category_scope=scope).parameters[0].参数名称 == "小类回损"
    rule.mode = "inherit"
    rule.target_path = "接口参数.音频接口.回损"
    rule.target_key = rule.target_path.casefold()
    db.commit()
    group = db.query(SimilarityGroup).one()
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "change_target",
        "group_id": group.id,
        "target_path": "接口参数.音频接口.新回损",
    }])
    stale, _ = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True}, task_id="stale-category", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": scope[0], "minor_category": scope[1], "parameters": raw,
    }])
    assert stale["new_paths"][0]["requires_category_confirmation"] is True
    assert stale["new_paths"][0]["current_target_path"].endswith("新回损")


def test_mapping_review_keeps_category_scope_per_sku_and_honors_manual_choice(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    create_group(db)
    db.add_all([
        DetailSkuCategory(sku="SKU-A", major_category="设备", minor_category="光端机", source_row=1, import_version=1),
        DetailSkuCategory(sku="SKU-B", major_category="配件", minor_category="转换器", source_row=2, import_version=1),
        DetailSkuCategoryDecision(
            sku="SKU-C", major_category="人工大类", minor_category="人工小类",
            origin="manual", root_task_id="multi", source_task_id="multi",
        ),
    ])
    db.commit()
    review, _ = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True}, task_id="multi", phase="extract_premerge", contexts=[
        {"sku": "SKU-A", "parameters": [parameter("回波损耗")]},
        {"sku": "SKU-B", "parameters": [parameter("回波损耗")]},
        {"sku": "SKU-C", "parameters": [parameter("回波损耗")]},
    ])
    assert {tuple(item["category_scope"].values()) for item in review["new_paths"]} == {
        ("设备", "光端机"), ("配件", "转换器"), ("人工大类", "人工小类"),
    }
    assert all(
        review["draft"]["assignments"][item["assignment_key"]]["action"] == "inherit"
        for item in review["new_paths"]
    )
    rebased = rebase_mapping_review(db, "multi")
    assert len(rebased["draft"]["assignments"]) == 3
    assert all(item["action"] == "inherit" for item in rebased["draft"]["assignments"].values())


def test_pending_path_can_write_category_rule_and_mixed_suggestions_label_scope(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service

    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    create_group(db)
    db.add(CategoryMappingRule(
        major_category="设备", minor_category="光端机",
        source_path="接口参数.音频接口.类别回损",
        source_key="接口参数.音频接口.类别回损".casefold(),
        mode="override",
        target_path="接口参数.音频接口.小类回损",
        target_key="接口参数.音频接口.小类回损".casefold(),
        action="map",
        first_sku="SKU-HISTORY",
        hit_count=3,
        source_file=r"D:\images\SKU-HISTORY.jpg",
        first_parameter_value="12 dB",
    ))
    db.add(CategoryMappingRule(
        major_category="设备", minor_category="交换机",
        source_path="接口参数.音频接口.交换机类别回损",
        source_key="接口参数.音频接口.交换机类别回损".casefold(),
        mode="override",
        target_path="接口参数.音频接口.小类回损",
        target_key="接口参数.音频接口.小类回损".casefold(),
        action="map",
    ))
    db.add(CategoryMappingRule(
        major_category="设备", minor_category="", scope_level="major",
        source_path="接口参数.音频接口.大类回损",
        source_key="接口参数.音频接口.大类回损".casefold(),
        mode="override",
        target_path="接口参数.音频接口.小类回损",
        target_key="接口参数.音频接口.小类回损".casefold(),
        action="map",
    ))
    db.commit()

    review, _ = prepare_mapping_review(
        db,
        task_id="pending-category-scope",
        phase="extract_premerge",
        contexts=[{
            "sku": "SKU-NEW",
            "major_category": "设备",
            "minor_category": "光端机",
            "table_name": "光端机",
            "source_file": r"D:\images\SKU-NEW.jpg",
            "parameters": [parameter("待处理字段")],
        }],
    )
    item = review["new_paths"][0]
    assert item["category_scope"] is None
    assert item["available_category_scopes"] == [{"major": "设备", "minor": "光端机"}]

    mixed = focused_mapping_review_suggestions(
        db,
        task_id="pending-category-scope",
        draft=review["draft"],
        source_path=item["source_path"],
    )
    assert {suggestion["recommendation_scope"]["type"] for suggestion in mixed["suggestions"]} >= {"global", "category"}
    category_suggestions = [suggestion for suggestion in mixed["suggestions"] if suggestion["recommendation_scope"]["type"] == "category"]
    assert len(category_suggestions) == 1
    assert {tuple(scope.items()) for scope in category_suggestions[0]["recommendation_scopes"]} == {
        tuple(scope.items()) for scope in [
            {"type": "category", "major": "设备", "minor": "光端机"},
            {"type": "major", "major": "设备"},
        ]
    }
    category_group = next(
        group for group in mixed["draft_groups"]
        if group["recommendation_scope"] == {"type": "category"}
    )
    category_member = next(
        member for member in category_group["members"]
        if member["source_path"] == "接口参数.音频接口.类别回损"
    )
    assert category_member["first_sku"] == "SKU-HISTORY"
    assert category_member["hit_count"] == 3
    assert category_member["source_file"] == r"D:\images\SKU-HISTORY.jpg"
    assert category_member["first_parameter_value"] == "12 dB"

    target = "接口参数.音频接口.新小类字段"
    review["draft"]["assignments"][item["assignment_key"]] = {
        "action": "map",
        "new_target_path": target,
        "target_path": target,
        "mapping_scope": "category",
        "category_scope": {"major": "设备", "minor": "光端机"},
    }
    save_mapping_review_draft("pending-category-scope", review["draft"])
    complete_mapping_review(
        db,
        task_id="pending-category-scope",
        expected_version=current_mapping_version(db),
    )

    rule = db.query(CategoryMappingRule).filter(
        CategoryMappingRule.source_key == item["source_path"].casefold(),
        CategoryMappingRule.scope_level == "minor",
    ).one()
    assert rule.mode == "override"
    assert rule.target_path == target
    assert rule.first_sku == "SKU-NEW"
    assert rule.first_parameter_value == "10 dB"
    assert rule.source_file == r"D:\images\SKU-NEW.jpg"
    assert rule.hit_count == 1
    assert db.query(SimilarityGroupMember).filter(
        SimilarityGroupMember.source_key == item["source_path"].casefold(),
    ).count() == 0


def test_first_parameter_sample_is_captured_once_and_never_overwritten(db):
    detail = create_group(db)
    captured = capture_first_parameter_samples(db, [{
        "source_path": "接口参数.音频接口.回波损耗",
        "parameter_value": "10 dB",
        "first_sku": "SKU-1",
        "source_file": r"D:\images\SKU-1.jpg",
    }])
    assert captured == 1

    captured_again = capture_first_parameter_samples(db, [{
        "source_path": "接口参数.音频接口.回波损耗",
        "parameter_value": "99 dB",
        "first_sku": "SKU-2",
        "source_file": r"D:\images\SKU-2.jpg",
    }])
    member = db.query(SimilarityGroupMember).filter_by(
        source_key="接口参数.音频接口.回波损耗".casefold(),
    ).one()
    assert captured_again == 0
    assert member.first_parameter_value == "10 dB"
    assert member.first_sku == "SKU-1"
    assert group_detail(db, detail["id"])["canonical_sample"]["id"] == member.id


def test_history_backfill_keeps_direct_standard_and_mapped_source_provenance_separate(db, tmp_path):
    detail = create_group(db)
    task_id = "history-task"
    db.add_all([
        DetailSkuCategory(
            sku="SKU-S", major_category="设备", minor_category="PCM光端机",
            source_row=1, import_version=1,
        ),
        CategoryMappingRule(
            major_category="设备", minor_category="PCM光端机", mode="override",
            source_path="接口参数.音频接口.回波损耗",
            source_key="接口参数.音频接口.回波损耗".casefold(),
            target_path="接口参数.音频接口.回损",
            target_key="接口参数.音频接口.回损".casefold(),
            action="map", status="active",
        ),
    ])
    db.commit()
    nested_task_dir = tmp_path / "历史任务" / "json"
    nested_task_dir.mkdir(parents=True)
    (nested_task_dir / f"{task_id}_checkpoint.json").write_text(json.dumps({
        "long_image_results": [
            {"sku": "SKU-C", "category": "PCM光端机", "long_image_path": r"D:\images\canonical.jpg"},
            {"sku": "SKU-S", "category": "PCM光端机", "long_image_path": r"D:\images\source.jpg"},
        ],
        "extractions": {
            "0": {"parameters": [{
                "一级": "接口参数", "二级": "音频接口", "参数名称": "回损", "参数值": "12 dB",
            }]},
            "1": {"parameters": [{
                "一级": "接口参数", "二级": "音频接口", "参数名称": "回波损耗", "参数值": "10 dB",
            }]},
        },
    }, ensure_ascii=False), encoding="utf-8")

    report = backfill_similarity_group_member_samples(db, tmp_path)
    members = {item["source_path"]: item for item in group_detail(db, detail["id"])["members"]}

    assert report["members_updated"] == 2
    assert report["category_rules_updated"] == 1
    assert members["接口参数.音频接口.回损"]["source_file"] == r"D:\images\canonical.jpg"
    assert members["接口参数.音频接口.回损"]["first_sku"] == "SKU-C"
    assert members["接口参数.音频接口.回损"]["first_category"] == "PCM光端机"
    assert members["接口参数.音频接口.回波损耗"]["source_file"] == r"D:\images\source.jpg"
    assert members["接口参数.音频接口.回波损耗"]["first_sku"] == "SKU-S"
    assert members["接口参数.音频接口.回波损耗"]["first_category"] == "PCM光端机"
    rule = db.query(CategoryMappingRule).filter_by(
        source_key="接口参数.音频接口.回波损耗".casefold(),
    ).one()
    assert rule.first_sku == "SKU-S"
    assert rule.first_parameter_value == "10 dB"
    assert rule.source_file == r"D:\images\source.jpg"
    assert rule.hit_count == 1


def test_history_backfill_upgrades_relative_workbook_to_image_path(db, tmp_path):
    detail = create_group(db)
    canonical = db.query(SimilarityGroupMember).filter_by(is_canonical=True).one()
    canonical.source_file = "uploaded.xlsx"
    db.commit()
    (tmp_path / "history-task_checkpoint.json").write_text(json.dumps({
        "long_image_results": [{"sku": "SKU-C", "long_image_path": r"D:\images\canonical.jpg"}],
        "extractions": {"0": {"parameters": [{
            "一级": "接口参数", "二级": "音频接口", "参数名称": "回损", "参数值": "12 dB",
        }]}},
    }, ensure_ascii=False), encoding="utf-8")

    backfill_similarity_group_member_samples(db, tmp_path)

    canonical = next(item for item in group_detail(db, detail["id"])["members"] if item["is_canonical"])
    assert canonical["source_file"] == r"D:\images\canonical.jpg"


def test_history_backfill_uses_database_task_sku_file_for_category(db, tmp_path):
    detail = create_group(db)
    member = db.query(SimilarityGroupMember).filter_by(is_canonical=False).one()
    member.source_task_id = "history-task"
    member.first_sku = "100027725126"

    sku_file = tmp_path / "history-sku.xlsx"
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["分类", "sku"])
    worksheet.append(["E1协议转换器", 100027725126])
    workbook.save(sku_file)
    workbook.close()
    db.add(Task(id="history-task", name="历史任务", sku_file=str(sku_file)))
    db.commit()

    report = backfill_similarity_group_member_samples(db, tmp_path)
    members = {item["source_path"]: item for item in group_detail(db, detail["id"])["members"]}

    assert report["task_sku_categories"] == 1
    assert report["members_updated"] == 1
    assert members["接口参数.音频接口.回波损耗"]["first_category"] == "E1协议转换器"


def test_rebase_keeps_valid_assignment_and_discards_archived_group(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    review, _ = prepare_mapping_review(
        db,
        task_id="task-rebase",
        phase="extract_premerge",
        contexts=[{"category": "交换机", "sku": "SKU-1", "parameters": [parameter("返回损耗")]}],
    )
    source = review["new_paths"][0]["source_path"]
    assert review["draft"]["default_mapping_scope"] == "global"
    save_mapping_review_draft("task-rebase", {
        "default_mapping_scope": "category",
        "assignments": {
            source: {
                "action": "map",
                "group_id": detail["id"],
                "target_path": detail["target_path"],
            },
        },
    })

    rebased = rebase_mapping_review(db, "task-rebase")
    assert rebased["draft"]["assignments"][source]["group_id"] == detail["id"]
    assert rebased["draft"]["default_mapping_scope"] == "category"

    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "archive_group", "group_id": detail["id"]}],
    )
    rebased_after_archive = rebase_mapping_review(db, "task-rebase")
    assert rebased_after_archive["draft"]["assignments"] == {}


def test_rebase_keeps_new_draft_target_visible_as_current_suggestion(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    create_group(db)
    review, _ = prepare_mapping_review(
        db,
        task_id="task-rebase-new-target",
        phase="extract_premerge",
        contexts=[{"category": "交换机", "sku": "SKU-1", "parameters": [parameter("返回损耗")]}],
    )
    source = review["new_paths"][0]["source_path"]
    new_target = "接口参数.音频接口.新标准字段"
    save_mapping_review_draft("task-rebase-new-target", {
        "assignments": {
            source: {
                "action": "map",
                "new_target_path": new_target,
                "target_path": new_target,
            },
        },
    })

    rebased = rebase_mapping_review(db, "task-rebase-new-target")
    focused = focused_mapping_review_suggestions(
        db,
        task_id="task-rebase-new-target",
        draft=rebased["draft"],
        source_path=source,
    )

    assert rebased["draft"]["assignments"][source]["new_target_path"] == new_target
    assert focused["suggestions"][0]["target_path"] == new_target
    assert focused["suggestions"][0]["is_current"] is True


def test_canonical_sample_uses_highest_priority_ordinary_member(db):
    detail = create_group(db)
    group_id = detail["id"]
    first = next(item for item in detail["members"] if not item["is_canonical"])
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "add_member",
            "group_id": group_id,
            "source_path": "接口参数.音频接口.返回损耗",
            "first_parameter_value": "11 dB",
        }],
    )
    members = group_detail(db, group_id)["members"]
    second = next(item for item in members if item["source_path"].endswith("返回损耗"))
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "set_priorities",
            "group_id": group_id,
            "priorities": {first["id"]: 2, second["id"]: 1},
        }],
    )

    sample = group_detail(db, group_id)["canonical_sample"]
    assert sample["id"] == second["id"]
    assert sample["first_parameter_value"] == "11 dB"


def test_fill_field_plan_is_scoped_by_table_and_requires_explicit_action(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    create_group(db)
    contexts = [
        {
            "table_id": table_id,
            "table_name": table_name,
            "sku": f"SKU-{index}",
            "target_fields": [],
            "field_metadata": [],
            "parameters": [parameter("回波损耗", f"{index} dB")],
        }
        for index, (table_id, table_name) in enumerate(
            [("tbl-a", "表 A"), ("tbl-b", "表 B")],
            start=1,
        )
    ]

    review, _ = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True},
        task_id="task-field-plan",
        phase="fill_prewrite",
        contexts=contexts,
    )

    assert review["status"] == "pending"
    assert {item["table_id"] for item in review["field_plan"]} == {"tbl-a", "tbl-b"}
    assert review["draft"]["field_actions"] == {}
    assert {entry['default_action'] for entry in review['field_plan']} == {'pending'}


def test_unranked_collision_pauses_then_priority_resolves(db):
    detail = create_group(db)
    group_id = detail["id"]
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "add_member",
            "group_id": group_id,
            "source_path": "接口参数.音频接口.返回损耗",
        }],
    )
    unresolved = resolve_parameters(db, [parameter("回波损耗"), parameter("返回损耗", "11 dB")])
    assert len(unresolved.collisions) == 1
    members = group_detail(db, group_id)["members"]
    priorities = {
        member["id"]: index + 1
        for index, member in enumerate(member for member in members if not member["is_canonical"])
    }
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "set_priorities", "group_id": group_id, "priorities": priorities}],
    )
    resolved = resolve_parameters(db, [parameter("回波损耗"), parameter("返回损耗", "11 dB")])
    assert not resolved.collisions
    assert len(resolved.parameters) == 1
    assert len(resolved.removals) == 1


def test_unranked_equal_values_merge_without_priority(db):
    detail = create_group(db)
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "add_member", "group_id": detail["id"],
        "source_path": "接口参数.音频接口.返回损耗",
    }])

    resolved = resolve_parameters(db, [parameter("回波损耗"), parameter("返回损耗")])

    assert not resolved.collisions
    assert len(resolved.parameters) == 1
    assert resolved.decisions[0]["reason"] == "多个来源值相同，自动合并"


def test_archived_group_can_be_restored_and_receive_new_member_atomically(db):
    detail = create_group(db)
    group_id = detail["id"]
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "archive_group", "group_id": group_id}],
    )

    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[
            {"operation": "restore_group", "group_id": group_id},
            {
                "operation": "add_member",
                "group_id": group_id,
                "source_path": "接口参数.音频接口.返回损耗",
            },
        ],
    )

    restored = group_detail(db, group_id)
    assert restored["status"] == "active"
    assert {member["source_path"] for member in restored["members"]} == {
        "接口参数.音频接口.回损",
        "接口参数.音频接口.回波损耗",
        "接口参数.音频接口.返回损耗",
    }
    assert sum(member["is_canonical"] for member in restored["members"]) == 1


def test_restore_group_does_not_reclaim_member_reassigned_from_archive(db):
    detail = create_group(db)
    group_id = detail["id"]
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "archive_group", "group_id": group_id}],
    )
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "create_group",
            "target_path": "接口参数.音频接口.反射损耗",
            "members": [{"source_path": "接口参数.音频接口.回波损耗"}],
        }],
    )

    moved = db.query(SimilarityGroupMember).filter_by(
        source_key="接口参数.音频接口.回波损耗".casefold(),
        status="active",
    ).one()
    moved_group_id = moved.group_id
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "restore_group", "group_id": group_id}],
    )

    assert db.query(SimilarityGroup).filter_by(id=group_id).one().status == "active"
    assert db.get(SimilarityGroupMember, moved.id).group_id == moved_group_id


def test_suggestions_are_top_five_and_explain_scores(db):
    create_group(db)
    items = suggest_groups(db, "接口参数.音频接口.返回损耗")
    assert len(items) == 1
    assert items[0]["target_path"].endswith("回损")
    assert len(items[0]["levels"]) == 3
    assert 0 <= items[0]["score"] <= 100


def test_global_delete_group_exact_match_is_removed_but_similar_path_is_only_suggested(db):
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    commit_changes(
        db,
        expected_version=1,
        changes=[{
            "operation": "create_group",
            "action": "delete",
            "target_path": "接口参数.音频接口.无效参数",
            "delete_reason": "业务不需要",
            "members": [{"source_path": "接口参数.音频接口.冗余参数"}],
        }],
    )
    exact = resolve_parameters(db, [parameter("冗余参数")])
    assert exact.parameters == []
    assert exact.new_paths == []
    assert exact.removals[0]["action"] == "delete"
    assert exact.removals[0]["reason"] == "业务不需要"

    similar = resolve_parameters(db, [parameter("冗余参数说明")])
    assert len(similar.parameters) == 1
    assert similar.new_paths == ["接口参数.音频接口.冗余参数说明"]
    suggestion = suggest_groups(db, similar.new_paths[0])[0]
    assert suggestion["action"] == "delete"


def test_mapping_review_delete_commits_global_delete_group(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(
        db,
        task_id="task-delete",
        phase="extract_premerge",
        contexts=[{"category": "交换机", "sku": "SKU-1", "parameters": [parameter("临时字段")]}],
    )
    source = review["new_paths"][0]["source_path"]
    save_mapping_review_draft("task-delete", {
        "assignments": {source: {
            "action": "delete",
            "new_target_path": source,
            "target_path": source,
            "delete_reason": "全局无用",
        }},
    })
    complete_mapping_review(db, task_id="task-delete", expected_version=review["base_version"])
    from features.field_review.mapping_review_v5_service import load_mapping_review
    snapshot = load_mapping_review("task-delete")["mapping_snapshot"]
    assert "task_delete_keys" not in snapshot
    result = resolve_parameters(db, [parameter("临时字段")], snapshot=snapshot)
    assert result.parameters == []
    assert result.removals[0]["reason"] == "全局无用"


def test_additional_path_delete_does_not_require_an_existing_primary(db, tmp_path, monkeypatch):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(
        db,
        task_id="task-additional-delete",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "新增参数表",
            "source_type": "additional",
            "allowed_primary": ["技术参数", "接口说明"],
            "parameters": [parameter("应删除字段")],
        }],
    )
    source = review["new_paths"][0]["source_path"]
    save_mapping_review_draft("task-additional-delete", {
        "assignments": {source: {
            "action": "delete",
            "new_target_path": "不在基准中的一级.临时二级.应删除字段",
            "target_path": "不在基准中的一级.临时二级.应删除字段",
            "delete_reason": "业务不需要",
        }},
    })

    result = complete_mapping_review(
        db,
        task_id="task-additional-delete",
        expected_version=review["base_version"],
    )

    assert result["version"] == 2


def test_base_sku_path_can_be_normalized_but_cannot_be_deleted(db, tmp_path, monkeypatch):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(
        db,
        task_id="task-base-normalize",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-base",
            "source_type": "base_sku",
            "parameters": [parameter("产品名称")],
        }],
    )
    source = review["new_paths"][0]["source_path"]
    target = "技术参数.基本信息.名称"
    save_mapping_review_draft("task-base-normalize", {
        "assignments": {source: {
            "action": "map",
            "new_target_path": target,
            "target_path": target,
        }},
    })

    complete_mapping_review(
        db,
        task_id="task-base-normalize",
        expected_version=review["base_version"],
    )
    assert resolve_parameters(db, [parameter("产品名称")]).parameters[0].参数名称 == "名称"

    delete_review, _ = prepare_mapping_review(
        db,
        task_id="task-base-delete",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-base",
            "source_type": "base_sku",
            "parameters": [parameter("基准保留字段")],
        }],
    )
    delete_source = delete_review["new_paths"][0]["source_path"]
    save_mapping_review_draft("task-base-delete", {
        "assignments": {delete_source: {
            "action": "delete",
            "new_target_path": delete_source,
            "target_path": delete_source,
            "delete_reason": "不应删除",
        }},
    })
    with pytest.raises(ValueError, match="基准 SKU 字段不能删除"):
        complete_mapping_review(
            db,
            task_id="task-base-delete",
            expected_version=delete_review["base_version"],
        )


def test_custom_target_reuses_existing_active_group(db, tmp_path, monkeypatch):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    detail = create_group(db)
    review, _ = prepare_mapping_review(
        db,
        task_id="task-existing-target",
        phase="extract_premerge",
        contexts=[{"category": "交换机", "sku": "SKU-1", "parameters": [parameter("返回损耗")]}],
    )
    source = review["new_paths"][0]["source_path"]
    save_mapping_review_draft("task-existing-target", {
        "assignments": {source: {
            "action": "map",
            "new_target_path": detail["target_path"],
            "target_path": detail["target_path"],
            "first_sku": "SKU-1",
            "source_file": r"D:\images\SKU-1",
        }},
    })

    complete_mapping_review(
        db,
        task_id="task-existing-target",
        expected_version=review["base_version"],
    )

    assert db.query(SimilarityGroup).count() == 1
    members = group_detail(db, detail["id"])["members"]
    added = next(member for member in members if member["source_path"] == source)
    assert added["first_sku"] == "SKU-1"
    assert added["source_file"] == r"D:\images\SKU-1"


def test_custom_target_reuses_archived_group_without_restoring_old_members(db, tmp_path, monkeypatch):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    detail = create_group(db)
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "archive_group", "group_id": detail["id"]}],
    )
    review, _ = prepare_mapping_review(
        db,
        task_id="task-archived-target",
        phase="extract_premerge",
        contexts=[{"category": "交换机", "sku": "SKU-2", "parameters": [parameter("返回损耗")]}],
    )
    source = review["new_paths"][0]["source_path"]
    save_mapping_review_draft("task-archived-target", {
        "assignments": {source: {
            "action": "map",
            "new_target_path": detail["target_path"],
            "target_path": detail["target_path"],
        }},
    })

    complete_mapping_review(
        db,
        task_id="task-archived-target",
        expected_version=review["base_version"],
    )

    restored = group_detail(db, detail["id"])
    assert restored["status"] == "active"
    assert {member["source_path"] for member in restored["members"]} == {
        detail["target_path"],
        source,
    }


def test_load_mapping_review_hydrates_long_image_path_from_checkpoint(db, tmp_path, monkeypatch):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    prepare_mapping_review(
        db,
        task_id="task-image-path",
        phase="extract_premerge",
        contexts=[{"category": "交换机", "sku": "SKU-1", "parameters": [parameter("临时字段")]}],
    )
    (tmp_path / "task-image-path_checkpoint.json").write_text(json.dumps({
        "long_image_results": [{
            "category": "交换机",
            "sku": "SKU-1",
            "processing_mode": "long-image",
            "original_path": r"D:\sku\SKU-1",
            "long_image_path": r"D:\long\SKU-1.jpg",
        }],
    }, ensure_ascii=False), encoding="utf-8")

    occurrence = load_mapping_review("task-image-path")["new_paths"][0]["occurrences"][0]
    assert occurrence["image_path"] == r"D:\long\SKU-1.jpg"
    assert occurrence["original_path"] == r"D:\sku\SKU-1"


@pytest.mark.parametrize("inherit_global", [False, True])
def test_global_recommendation_members_ignore_task_inheritance_switch(db, tmp_path, monkeypatch, inherit_global):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    detail = create_group(db)
    global_member = db.query(SimilarityGroupMember).filter_by(is_canonical=False).one()
    global_member.first_category = "其他小类"
    db.commit()
    review, _ = prepare_mapping_review(db, task_id="full-global-members", phase="extract_premerge",
        initial_draft={"inherit_global_mapping": inherit_global}, contexts=[{
            "category": "百兆", "sku": "SKU-1", "parameters": [parameter("新来源")],
        }])
    source = review["new_paths"][0]["source_path"]
    draft = {**review["draft"], "assignments": {source: {
        "action": "map", "group_id": detail["id"], "target_path": detail["target_path"],
        "mapping_scope": "global", "first_category": "百兆",
    }}}
    focused = focused_mapping_review_suggestions(db, task_id="full-global-members", draft=draft, source_path=source)
    recalculated = recalculate_mapping_review(db, task_id="full-global-members", draft=draft)
    for result in (focused, recalculated):
        group = next(item for item in result["draft_groups"] if item["group_id"] == detail["id"])
        assert group["member_count"] == 3
        assert {item["source_path"] for item in group["members"]} == {source, *(item["source_path"] for item in detail["members"])}
        member = next(item for item in group["members"] if item["id"] == global_member.id)
        assert member["first_category"] == "其他小类" and not member.get("is_draft")
    assert focused["suggestions"][0]["member_count"] == 3
    assert len(group_detail(db, detail["id"])["members"]) == 2
    assert load_mapping_review("full-global-members")["draft"]["inherit_global_mapping"] is inherit_global


def test_draft_group_participates_in_similarity_recalculation(db, tmp_path, monkeypatch):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(
        db,
        task_id="task-draft-recalculate",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "parameters": [parameter("返回损耗"), parameter("返回损耗说明")],
        }],
    )
    source = next(item["source_path"] for item in review["new_paths"] if item["source_path"].endswith("返回损耗"))
    result = recalculate_mapping_review(db, task_id="task-draft-recalculate", draft={
        "assignments": {source: {
            "action": "map",
            "new_target_path": "接口参数.音频接口.回损",
            "target_path": "接口参数.音频接口.回损",
        }},
    })

    assigned = next(item for item in result["new_paths"] if item["source_path"] == source)
    related = next(item for item in result["new_paths"] if item["source_path"].endswith("返回损耗说明"))
    assert assigned["suggestions"][0]["target_path"] == "接口参数.音频接口.回损"
    assert assigned["suggestions"][0]["is_draft"] is True
    assert related["suggestions"][0]["matched_member_path"] == source
    draft_group = result["draft_groups"][0]
    assert draft_group["member_count"] == 2
    assert {item["source_path"] for item in draft_group["members"]} == {
        source,
        "接口参数.音频接口.回损",
    }


def test_open_similarity_group_member_uses_only_persisted_first_path(db, tmp_path, monkeypatch):
    source_file = tmp_path / "first-source.xlsx"
    source_file.write_bytes(b"xlsx")
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    commit_changes(db, expected_version=1, changes=[{
        "operation": "create_group",
        "target_path": "接口参数.音频接口.回损",
        "members": [{
            "source_path": "接口参数.音频接口.回波损耗",
            "first_sku": "SKU-1",
            "source_file": str(source_file),
        }],
    }])
    detail = group_detail(db, db.query(SimilarityGroup).first().id)
    member = next(item for item in detail["members"] if item["source_file"])
    opened = []
    monkeypatch.setattr(
        "features.field_review.mapping_review_v5_service._launch_desktop_path",
        lambda path, reveal: opened.append((path, reveal)),
    )

    result = open_similarity_group_member_path(
        db,
        group_id=detail["id"],
        member_id=member["id"],
        reveal=True,
    )

    assert result["kind"] == "file"
    assert opened == [(source_file, True)]
    with pytest.raises(ValueError, match="没有记录首次出现"):
        canonical = next(item for item in detail["members"] if item["is_canonical"])
        open_similarity_group_member_path(
            db,
            group_id=detail["id"],
            member_id=canonical["id"],
        )


def test_migrated_minor_rule_shows_and_opens_archived_major_evidence(db, tmp_path, monkeypatch):
    from features.field_review.mapping_review_v5_service import _category_recommendation_groups

    source = "技术参数.基本信息.电极寿命"
    target = "技术参数.其他参数.电极寿命"
    source_file = tmp_path / "historical.jpg"
    source_file.write_bytes(b"image")
    db.add(DetailSkuCategory(
        sku="SKU-HISTORY", major_category="仪器仪表", minor_category="OTDR",
        source_row=1, import_version=1,
    ))
    db.add(CategoryMappingRule(
        major_category="仪器仪表", minor_category="", scope_level="major", origin="auto",
        source_path=source, source_key=source.casefold(), mode="override",
        target_path=target, target_key=target.casefold(), action="map", status="archived",
        first_sku="SKU-HISTORY", hit_count=3, source_file=str(source_file),
        first_parameter_value="放电5000次",
    ))
    minor = CategoryMappingRule(
        major_category="仪器仪表", minor_category="熔接机", scope_level="minor", origin="migrated",
        source_path=source, source_key=source.casefold(), mode="override",
        target_path=target, target_key=target.casefold(), action="map", status="active",
    )
    db.add(minor)
    db.commit()

    groups = _category_recommendation_groups(db, scopes=[("仪器仪表", "熔接机")])
    group = next(group for group in groups.values() if group["target_path"] == target)
    synthetic = group["members"][target.casefold()]
    assert synthetic["first_sku"] == "" and synthetic["source_file"] == ""
    with pytest.raises(ValueError):
        open_similarity_group_member_path(db, group_id=group["group_id"], member_id=synthetic["id"])
    member = group["members"][source.casefold()]
    assert (member["first_sku"], member["hit_count"], member["source_file"], member["first_parameter_value"]) == (
        "SKU-HISTORY", 3, str(source_file), "放电5000次",
    )
    assert member["first_category"] == "OTDR（历史大类记录）"
    canonical_file = tmp_path / "canonical.jpg"
    canonical_file.write_bytes(b"image")
    db.add_all([
        DetailSkuCategory(sku="SKU-CANONICAL", major_category="仪器仪表", minor_category="OTDR",
                          source_row=2, import_version=1),
        CategoryMappingRule(
            major_category="仪器仪表", minor_category="", scope_level="major", origin="auto",
            source_path=target, source_key=target.casefold(), mode="override",
            target_path=target, target_key=target.casefold(), action="map", status="archived",
            first_sku="SKU-CANONICAL", hit_count=1, source_file=str(canonical_file),
            first_parameter_value="3.5英寸彩色LCD",
        ),
        CategoryMappingRule(
            major_category="仪器仪表", minor_category="熔接机", scope_level="minor", origin="migrated",
            source_path=target, source_key=target.casefold(), mode="override",
            target_path=target, target_key=target.casefold(), action="map", status="active",
        ),
    ])
    db.commit()
    groups = _category_recommendation_groups(db, scopes=[("仪器仪表", "熔接机")])
    group = next(group for group in groups.values() if group["target_path"] == target)
    canonical = group["members"][target.casefold()]
    assert (canonical["first_sku"], canonical["source_file"], canonical["first_parameter_value"]) == (
        "SKU-CANONICAL", str(canonical_file), "3.5英寸彩色LCD",
    )
    opened = []
    monkeypatch.setattr(
        "features.field_review.mapping_review_v5_service._launch_desktop_path",
        lambda path, reveal: opened.append((path, reveal)),
    )
    result = open_similarity_group_member_path(
        db, group_id=group["group_id"], member_id=member["id"],
    )
    assert result["path"] == str(source_file)
    assert opened == [(source_file, False)]


@pytest.mark.parametrize("scope_level", ["major", "minor"])
def test_open_category_rule_member_uses_persisted_first_path(db, tmp_path, monkeypatch, scope_level):
    source_file = tmp_path / "category-source.jpg"
    source_file.write_bytes(b"image")
    rule = CategoryMappingRule(
        major_category="光模块", minor_category="25G", mode="override",
        source_path="技术参数.产品参数.发射速率",
        source_key="技术参数.产品参数.发射速率".casefold(),
        target_path="技术参数.光学特性.发射光功率",
        target_key="技术参数.光学特性.发射光功率".casefold(),
        action="map", status="active", source_file=str(source_file), scope_level=scope_level,
    )
    db.add(rule)
    db.commit()
    scope_key = f"category\x1fmap\x1f{rule.target_key}"
    group_id = f"category-suggestion:{uuid.uuid5(uuid.NAMESPACE_URL, scope_key)}"
    opened = []
    monkeypatch.setattr(
        "features.field_review.mapping_review_v5_service._launch_desktop_path",
        lambda path, reveal: opened.append((path, reveal)),
    )

    result = open_similarity_group_member_path(
        db,
        group_id=group_id,
        member_id=f"category:{rule.id}:source",
        reveal=False,
    )

    assert result["kind"] == "image"
    assert opened == [(source_file, False)]


def test_open_review_path_only_uses_recorded_occurrence(db, tmp_path, monkeypatch):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    image_path = tmp_path / "SKU-1.jpg"
    image_path.write_bytes(b"image")
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(
        db,
        task_id="task-open-path",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "image_path": str(image_path),
            "parameters": [parameter("临时字段")],
        }],
    )
    opened = []
    monkeypatch.setattr(
        "features.field_review.mapping_review_v5_service._launch_desktop_path",
        lambda path, reveal: opened.append((path, reveal)),
    )

    source = review["new_paths"][0]["source_path"]
    result = open_mapping_review_occurrence(
        "task-open-path", source_path=source, occurrence_index=0, reveal=True,
    )
    assert result["kind"] == "image"
    assert opened == [(image_path, True)]
    with pytest.raises(ValueError, match="原路径不在当前审核任务中"):
        open_mapping_review_occurrence(
            "task-open-path", source_path="技术参数.伪造.路径", occurrence_index=0,
        )


def test_restore_creates_new_version(db):
    detail = create_group(db)
    baseline = current_mapping_version(db)
    commit_changes(
        db,
        expected_version=baseline,
        changes=[{
            "operation": "add_member",
            "group_id": detail["id"],
            "source_path": "接口参数.音频接口.返回损耗",
        }],
    )
    diff = version_diff(db, baseline)
    assert diff["member"]["archived"] == 1
    restored = restore_version(
        db,
        target_version=baseline,
        expected_version=current_mapping_version(db),
    )
    assert restored["version"] > baseline
    assert all(member["source_path"].endswith(("回损", "回波损耗")) for member in group_detail(db, detail["id"])["members"])
    restored_diff = version_diff(db, baseline)
    assert all(value == 0 for section in (restored_diff["group"], restored_diff["member"]) for value in section.values())


def test_archived_member_source_can_be_reused(db):
    detail = create_group(db)
    member = next(item for item in detail["members"] if not item["is_canonical"])
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "archive_member", "member_id": member["id"]}],
    )
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "add_member",
            "group_id": detail["id"],
            "source_path": member["source_path"],
        }],
    )
    active = [item for item in group_detail(db, detail["id"])["members"] if item["source_path"] == member["source_path"]]
    assert len(active) == 1
    assert active[0]["id"] == member["id"]
    assert db.query(SimilarityGroupMember).filter(
        SimilarityGroupMember.source_key == member["source_key"],
    ).count() == 1


def test_member_target_is_reassigned_atomically_without_archiving_source(db):
    detail = create_group(db)
    member = next(item for item in detail["members"] if not item["is_canonical"])
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "reassign_member",
            "member_id": member["id"],
            "target_path": "接口参数.音频接口.回波指标",
            "action": "map",
        }],
    )

    reassigned = db.get(SimilarityGroupMember, member["id"])
    target_group = db.get(SimilarityGroup, reassigned.group_id)
    assert reassigned.status == "active"
    assert reassigned.source_path == member["source_path"]
    assert target_group.target_path == "接口参数.音频接口.回波指标"
    assert resolve_parameters(db, [parameter("回波损耗")]).parameters[0].参数名称 == "回波指标"


def test_reassigned_member_keeps_selected_persistent_scope(db):
    detail = create_group(db)
    member = next(item for item in detail["members"] if not item["is_canonical"])
    change = {
        "operation": "reassign_member", "member_id": member["id"],
        "target_path": "接口参数.音频接口.持久回波指标", "is_persistent": True,
    }
    commit_changes(db, expected_version=current_mapping_version(db), changes=[change])
    group = db.get(SimilarityGroup, db.get(SimilarityGroupMember, member["id"]).group_id)
    assert group.is_persistent is True
    with pytest.raises(ValueError, match="另一规则范围"):
        commit_changes(db, expected_version=current_mapping_version(db), changes=[{
            **change, "is_persistent": False,
        }])
    assert db.get(SimilarityGroup, group.id).is_persistent is True


def test_failed_member_reassignment_keeps_previous_mapping_active(db):
    detail = create_group(db)
    member = next(item for item in detail["members"] if not item["is_canonical"])
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "create_group",
            "target_path": "接口参数.音频接口.删除项",
            "action": "delete",
        }],
    )

    with pytest.raises(ValueError, match="统一目标当前是删除组"):
        commit_changes(
            db,
            expected_version=current_mapping_version(db),
            changes=[{
                "operation": "reassign_member",
                "member_id": member["id"],
                "target_path": "接口参数.音频接口.删除项",
                "action": "map",
            }],
        )

    unchanged = db.get(SimilarityGroupMember, member["id"])
    assert unchanged.status == "active"
    assert unchanged.group_id == detail["id"]


def test_group_search_only_matches_members_with_requested_status(db):
    detail = create_group(db)
    member = next(item for item in detail["members"] if not item["is_canonical"])
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "archive_member", "member_id": member["id"]}],
    )

    active_result = list_groups(db, query=member["source_path"], status="active")
    archived_result = list_groups(db, query=member["source_path"], status="archived")
    target_result = list_groups(db, query=detail["target_path"], status="active")

    assert active_result["items"] == []
    assert archived_result["items"] == []
    assert [item["id"] for item in target_result["items"]] == [detail["id"]]


def test_group_search_matches_reactivated_member(db):
    detail = create_group(db)
    member = next(item for item in detail["members"] if not item["is_canonical"])
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "archive_member", "member_id": member["id"]}],
    )
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "add_member",
            "group_id": detail["id"],
            "source_path": member["source_path"],
        }],
    )

    result = list_groups(db, query=member["source_path"], status="active")

    assert [item["id"] for item in result["items"]] == [detail["id"]]


def test_archived_group_search_matches_archived_member(db):
    detail = create_group(db)
    member = next(item for item in detail["members"] if not item["is_canonical"])
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "archive_group", "group_id": detail["id"]}],
    )

    result = list_groups(db, query=member["source_path"], status="archived")

    assert [item["id"] for item in result["items"]] == [detail["id"]]


def test_archived_member_can_become_own_group_target(db):
    detail = create_group(db)
    member = next(item for item in detail["members"] if not item["is_canonical"])
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "archive_member", "member_id": member["id"]}],
    )

    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{"operation": "create_group", "target_path": member["source_path"]}],
    )

    created = next(
        group for group in db.query(SimilarityGroup).all()
        if group.target_path == member["source_path"]
    )
    assert group_detail(db, created.id)["members"][0]["is_canonical"] is True


def test_task_collision_sort_preserves_other_member_priorities(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    group_id = detail["id"]
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[
            {"operation": "add_member", "group_id": group_id, "source_path": "接口参数.音频接口.返回损耗"},
            {"operation": "add_member", "group_id": group_id, "source_path": "接口参数.音频接口.驻波损耗"},
        ],
    )
    members = group_detail(db, group_id)["members"]
    ordinary = {item["source_path"]: item for item in members if not item["is_canonical"]}
    stable = ordinary["接口参数.音频接口.驻波损耗"]
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "set_priorities",
            "group_id": group_id,
            "priorities": {stable["id"]: 1},
        }],
    )
    review, _ = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True},
        task_id="task-collision",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "parameters": [parameter("回波损耗", "10 dB"), parameter("返回损耗", "11 dB")],
        }],
    )
    collision = review["collisions"][0]
    candidate_ids = [item["member_id"] for item in collision["sources"]]
    save_mapping_review_draft("task-collision", {
        "assignments": {item["assignment_key"]: {"action": "map", "group_id": group_id}
                        for item in review["new_paths"]},
        "priorities": {group_id: {candidate_ids[0]: 2, candidate_ids[1]: 3}},
    })
    complete_mapping_review(
        db,
        task_id="task-collision",
        expected_version=review["base_version"],
    )
    after = {item["id"]: item["priority"] for item in group_detail(db, group_id)["members"]}
    assert after[stable["id"]] == 1
    assert {after[item] for item in candidate_ids} == {2, 3}


def test_task_runtime_snapshot_is_not_changed_by_later_global_version(db):
    detail = create_group(db)
    frozen = runtime_mapping_snapshot(db)
    commit_changes(
        db,
        expected_version=current_mapping_version(db),
        changes=[{
            "operation": "change_target",
            "group_id": detail["id"],
            "target_path": "接口参数.音频接口.反射损耗",
        }],
    )
    parameter_row = parameter("回波损耗")
    frozen_result = resolve_parameters(db, [parameter_row], snapshot=frozen)
    current_result = resolve_parameters(db, [parameter_row])
    assert frozen_result.parameters[0].参数名称 == "回损"
    assert current_result.parameters[0].参数名称 == "反射损耗"


def test_task_path_correction_resolves_existing_member_without_committing_wrong_path(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    wrong_path = "接口参数.音频接口.回波损耗AI误扫"
    review, _ = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True},
        task_id="task-correction",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "parameters": [parameter("回波损耗AI误扫")],
        }],
    )
    save_mapping_review_draft("task-correction", {
        "path_corrections": {wrong_path: "接口参数.音频接口.回波损耗"},
    })
    with pytest.raises(ValueError, match="尚未选择映射、删除或舍弃"):
        complete_mapping_review(db, task_id="task-correction", expected_version=review["base_version"])

    save_mapping_review_draft("task-correction", {
        "path_corrections": {wrong_path: "接口参数.音频接口.回波损耗"},
        "assignments": {wrong_path: {
            "action": "map", "group_id": detail["id"], "target_path": detail["target_path"],
        }},
    })

    complete_mapping_review(
        db,
        task_id="task-correction",
        expected_version=review["base_version"],
    )
    completed = load_mapping_review("task-correction")

    sources = {item[0] for item in db.query(SimilarityGroupMember.source_path).all()}
    assert wrong_path not in sources
    assert completed["mapping_snapshot"]["path_corrections"][wrong_path.casefold()] == "接口参数.音频接口.回波损耗"
    resolved = resolve_parameters(db, [parameter("回波损耗AI误扫")], snapshot=completed["mapping_snapshot"])
    assert resolved.parameters[0].参数名称 == detail["target_path"].split(".")[-1]

    version_before_resume = current_mapping_version(db)
    resumed, resumed_contexts = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True},
        task_id="task-correction",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "parameters": [parameter("回波损耗AI误扫")],
        }],
    )

    assert resumed["status"] == "completed"
    assert resumed["completed_at"] == completed["completed_at"]
    assert current_mapping_version(db) == version_before_resume
    assert resumed_contexts[0]["parameters"][0].参数名称 == detail["target_path"].split(".")[-1]
    assert load_mapping_review("task-correction")["status"] == "completed"


def test_empty_mapping_commit_does_not_advance_version(db):
    create_group(db)
    version = current_mapping_version(db)

    result = commit_changes(db, expected_version=version, changes=[])

    assert result == {"version": version, "changes": 0}
    assert current_mapping_version(db) == version


def test_reopened_mapping_review_can_move_existing_noncanonical_member(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    commit_changes(
        db,
        expected_version=1,
        changes=[
            {"operation": "create_group", "target_path": "接口参数.音频接口.目标A"},
            {"operation": "create_group", "target_path": "接口参数.音频接口.目标B"},
        ],
    )
    groups = {
        item.target_path: item
        for item in db.query(SimilarityGroup).all()
    }
    source = "接口参数.音频接口.待改组别名"
    review, _ = prepare_mapping_review(
        db,
        task_id="task-reopen-move",
        phase="extract_premerge",
        contexts=[{"category": "交换机", "sku": "SKU-1", "parameters": [parameter("待改组别名")]}],
    )
    save_mapping_review_draft("task-reopen-move", {
        "assignments": {source: {"action": "map", "group_id": groups["接口参数.音频接口.目标A"].id}},
    })
    complete_mapping_review(
        db,
        task_id="task-reopen-move",
        expected_version=review["base_version"],
    )

    reopened = reopen_mapping_review(db, "task-reopen-move")
    save_mapping_review_draft("task-reopen-move", {
        **reopened["draft"],
        "assignments": {source: {"action": "map", "group_id": groups["接口参数.音频接口.目标B"].id}},
    })
    complete_mapping_review(
        db,
        task_id="task-reopen-move",
        expected_version=reopened["base_version"],
    )

    member = db.query(SimilarityGroupMember).filter(
        SimilarityGroupMember.source_key == source.casefold(),
        SimilarityGroupMember.status == "active",
    ).one()
    assert member.group_id == groups["接口参数.音频接口.目标B"].id


def test_reopened_mapping_review_refreshes_its_category_rule_baseline(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    create_group(db)
    scope = ("设备", "光端机")
    review, _ = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True},
        task_id="task-reopen-category",
        phase="extract_premerge",
        contexts=[{
            "sku": "SKU-1", "major_category": scope[0], "minor_category": scope[1],
            "parameters": [parameter("回波损耗")],
        }],
    )
    complete_mapping_review(
        db, task_id="task-reopen-category", expected_version=review["base_version"],
    )
    rule = db.query(CategoryMappingRule).filter_by(scope_level="minor").one()

    reopened = reopen_mapping_review(db, "task-reopen-category")
    rebased = rebase_mapping_review(db, "task-reopen-category")

    assert reopened["new_paths"][0]["existing_category_rule_id"] == rule.id
    assert rebased["new_paths"][0]["existing_category_rule_id"] == rule.id
    complete_mapping_review(
        db, task_id="task-reopen-category", expected_version=rebased["base_version"],
    )


def test_reopened_mapping_review_keeps_newer_major_workbench_target(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source = "接口参数.音频接口.大类来源"
    old_target = "接口参数.音频接口.旧目标"
    new_target = "接口参数.音频接口.新目标"
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(db, task_id="task-reopen-major", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": "设备", "minor_category": "光端机",
        "parameters": [parameter("大类来源")],
    }])
    save_mapping_review_draft("task-reopen-major", {
        "assignments": {source: {"action": "map", "new_target_path": old_target,
                                   "mapping_scope": "major", "category_scope": {"major": "设备"}}},
    })
    complete_mapping_review(db, task_id="task-reopen-major", expected_version=review["base_version"])
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_category_rule", "major": "设备", "minor": "", "scope_level": "major",
        "source_path": source, "target_path": new_target, "action": "map", "mode": "override",
    }])

    reopened = reopen_mapping_review(db, "task-reopen-major")
    assert reopened["draft"]["assignments"][source]["target_path"] == new_target
    complete_mapping_review(db, task_id="task-reopen-major", expected_version=reopened["base_version"])

    rule = db.query(CategoryMappingRule).filter_by(
        major_category="设备", minor_category="", source_key=source.casefold(),
    ).one()
    assert rule.target_path == new_target


def test_rebase_tracks_existing_auto_major_rule_selected_for_manual_override(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source = "接口参数.音频接口.自动大类来源"
    rule = CategoryMappingRule(
        major_category="设备", minor_category="", scope_level="major", origin="auto",
        source_path=source, source_key=source.casefold(), mode="override",
        target_path="接口参数.音频接口.自动目标", target_key="接口参数.音频接口.自动目标".casefold(),
        action="map", status="active",
    )
    db.add(rule)
    db.commit()
    review, _ = prepare_mapping_review(
        db,
        initial_draft={"apply_major_rules": False},
        task_id="task-rebase-auto-major",
        phase="extract_premerge",
        contexts=[{
            "sku": "SKU-1", "major_category": "设备", "minor_category": "光端机",
            "parameters": [parameter("自动大类来源")],
        }],
    )
    save_mapping_review_draft("task-rebase-auto-major", {
        **review["draft"],
        "assignments": {source: {
            "action": "map", "new_target_path": "接口参数.音频接口.人工目标",
            "mapping_scope": "major", "category_scope": {"major": "设备"},
        }},
    })
    rebased = rebase_mapping_review(db, "task-rebase-auto-major")

    assert rebased["new_paths"][0]["existing_category_rule_id"] == rule.id
    complete_mapping_review(db, task_id="task-rebase-auto-major", expected_version=rebased["base_version"])


@pytest.mark.parametrize("mapping_scope", ["major", "category"])
def test_scope_selected_after_rebase_uses_that_scopes_baseline(db, tmp_path, monkeypatch, mapping_scope):
    monkeypatch.setattr("config.settings.TASKS_DIR", tmp_path)
    source = "接口参数.音频接口.后选范围"
    minor = "光端机" if mapping_scope == "category" else ""
    rule = CategoryMappingRule(major_category="设备", minor_category=minor,
        scope_level="minor" if minor else "major", origin="manual", source_path=source,
        source_key=source.casefold(), target_path=source, target_key=source.casefold(),
        action="map", mode="inherit", status="active")
    db.add(rule)
    db.commit()
    review, _ = prepare_mapping_review(db, task_id="scope-after-rebase", phase="extract_premerge",
        initial_draft={"apply_major_rules": False, "apply_category_rules": False}, contexts=[{
            "sku": "SKU-1", "major_category": "设备", "minor_category": "光端机",
            "parameters": [parameter("后选范围")],
        }])
    rebased = rebase_mapping_review(db, "scope-after-rebase", reset_path_decisions=True)
    assert rebased["new_paths"][0].get("category_scope") is None
    assignment = {"action": "map", "new_target_path": source, "mapping_scope": mapping_scope,
                  "category_scope": {"major": "设备", **({"minor": minor} if minor else {})}}
    save_mapping_review_draft("scope-after-rebase", {**rebased["draft"], "assignments": {source: assignment}})
    kept = rebase_mapping_review(db, "scope-after-rebase")
    assert kept["draft"]["assignments"][source] == {**assignment, "target_path": source}
    complete_mapping_review(db, task_id="scope-after-rebase", expected_version=kept["base_version"])
    assert db.get(CategoryMappingRule, rule.id).mode == "override"


@pytest.mark.parametrize("change", ["create", "update", "delete"])
def test_scope_baseline_still_rejects_concurrent_rule_changes(db, tmp_path, monkeypatch, change):
    from datetime import timedelta
    from features.field_review.similarity_group_service import MappingVersionConflict
    monkeypatch.setattr("config.settings.TASKS_DIR", tmp_path)
    source = "接口参数.音频接口.并发范围"
    rule = CategoryMappingRule(major_category="设备", minor_category="光端机", scope_level="minor",
        origin="manual", source_path=source, source_key=source.casefold(), target_path=source,
        target_key=source.casefold(), action="map", mode="inherit", status="active")
    if change != "create":
        db.add(rule)
        db.commit()
    review, _ = prepare_mapping_review(db, task_id="scope-concurrent", phase="extract_premerge",
        initial_draft={"apply_category_rules": False}, contexts=[{
            "sku": "SKU-1", "major_category": "设备", "minor_category": "光端机",
            "parameters": [parameter("并发范围")],
        }])
    save_mapping_review_draft("scope-concurrent", {**review["draft"], "assignments": {source: {
        "action": "map", "new_target_path": source, "mapping_scope": "category",
        "category_scope": {"major": "设备", "minor": "光端机"},
    }}})
    if change == "create":
        db.add(rule)
    elif change == "update":
        rule.updated_at += timedelta(seconds=1)
    else:
        db.delete(rule)
    db.commit()
    with pytest.raises(MappingVersionConflict, match="映射已被其他审核更新"):
        complete_mapping_review(db, task_id="scope-concurrent", expected_version=review["base_version"])


def test_task_path_correction_rejects_different_values_for_same_sku_path(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(
        db,
        task_id="task-correction-conflict",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "parameters": [parameter("错误字段A", "10 dB"), parameter("错误字段B", "12 dB")],
        }],
    )
    sources = [item["source_path"] for item in review["new_paths"]]
    target = "接口参数.音频接口.统一字段"
    save_mapping_review_draft("task-correction-conflict", {
        "path_corrections": {source: target for source in sources},
        "assignments": {
            source: {"action": "map", "new_target_path": target, "target_path": target}
            for source in sources
        },
    })

    with pytest.raises(ValueError, match="存在不同参数值"):
        complete_mapping_review(
            db,
            task_id="task-correction-conflict",
            expected_version=review["base_version"],
        )


def test_pre_replace_sku_filters_preview_paths_but_keeps_shared_path(tmp_path, monkeypatch, db):
    from config import settings
    from models.task import MappingReviewPreReplace

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    review, _ = prepare_mapping_review(db, task_id="sku-preview", phase="extract_premerge", contexts=[
        {"category": "交换机", "sku": "SKU-1", "parameters": [
            Parameter(一级="来源", 二级="信息", 参数名称="共用", 参数值="A"),
            Parameter(一级="来源", 二级="信息", 参数名称="仅一", 参数值="B"),
        ]},
        {"category": "交换机", "sku": "SKU-2", "parameters": [
            Parameter(一级="来源", 二级="信息", 参数名称="共用", 参数值="C"),
            Parameter(一级="来源", 二级="信息", 参数名称="仅二", 参数值="D"),
        ]},
    ])
    rule = MappingReviewPreReplace.model_validate({
        "mode": "level1", "sku": "SKU-1", "source_level1": "来源", "target_level1": "技术参数",
    })
    assert rule.sku == "SKU-1"
    preview = preview_pre_replace(db, task_id="sku-preview", draft={"pre_replace": rule.model_dump()})
    assert {row["source_path"] for row in preview["rows"]} == {"来源.信息.共用", "来源.信息.仅一"}
    shared = next(item for item in review["new_paths"] if item["source_path"] == "来源.信息.共用")
    assert {occurrence["sku"] for occurrence in shared["occurrences"]} == {"SKU-1", "SKU-2"}
    with pytest.raises(ValueError, match="没有字段"):
        preview_pre_replace(db, task_id="sku-preview", draft={"pre_replace": {**rule.model_dump(), "sku": "OTHER"}})


def test_pre_replace_processing_scope_defaults_to_pending(tmp_path, monkeypatch, db):
    from config import settings
    from models.task import MappingReviewPreReplace

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    review, _ = prepare_mapping_review(db, task_id="processing-scope-preview", phase="extract_premerge", contexts=[{
        "category": "交换机", "sku": "SKU-1", "parameters": [
            Parameter(一级="来源", 二级="信息", 参数名称="已处理", 参数值="A"),
            Parameter(一级="来源", 二级="信息", 参数名称="未处理", 参数值="B"),
        ],
    }])
    processed = next(item for item in review["new_paths"] if item["source_path"].endswith("已处理"))
    draft = {
        "assignments": {processed.get("assignment_key") or processed["source_path"]: {"action": "map", "target_path": processed["source_path"]}},
        "pre_replace": {"mode": "level1", "source_level1": "来源", "target_level1": "技术参数"},
    }
    def paths():
        return {row["source_path"] for row in preview_pre_replace(db, task_id="processing-scope-preview", draft=draft)["rows"]}

    assert MappingReviewPreReplace.model_validate(draft["pre_replace"]).processing_scope == "pending"
    assert paths() == {"来源.信息.未处理"}
    draft["pre_replace"]["processing_scope"] = "processed"
    assert paths() == {"来源.信息.已处理"}
    draft["pre_replace"]["processing_scope"] = "all"
    assert paths() == {"来源.信息.已处理", "来源.信息.未处理"}


def test_pre_replace_regex_keeps_variable_connector_and_validates_result(tmp_path, monkeypatch, db):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    prepare_mapping_review(db, task_id="regex-preview", phase="extract_premerge", contexts=[{
        "category": "连接器", "sku": "SKU-1", "parameters": [
            Parameter(一级="产品规格信息", 二级="SMA公-SMA母", 参数名称="外壳材质", 参数值="铜"),
            Parameter(一级="产品规格信息", 二级="射频连接器参数--N公-SMA公", 参数名称="阻抗", 参数值="50Ω"),
            Parameter(一级="其他信息", 二级="SMA公-SMA母", 参数名称="颜色", 参数值="黑"),
        ],
    }])
    rule = {
        "mode": "regex",
        "source_pattern": r"产品规格信息\.(?:射频连接器参数--)?(?P<组合>[^.]+)\.(?P<字段>[^.]+)",
        "replacement_template": r"技术参数.射频连接器参数--\g<组合>.\g<字段>",
    }
    preview = preview_pre_replace(db, task_id="regex-preview", draft={"pre_replace": rule})
    assert {row["preview_path"] for row in preview["rows"]} == {
        "技术参数.射频连接器参数--SMA公-SMA母.外壳材质",
        "技术参数.射频连接器参数--N公-SMA公.阻抗",
    }
    with pytest.raises(ValueError, match="正则或替换模板无效"):
        preview_pre_replace(db, task_id="regex-preview", draft={"pre_replace": {
            **rule, "replacement_template": r"技术参数.\g<不存在>.字段",
        }})
    with pytest.raises(ValueError, match="完整三级路径"):
        preview_pre_replace(db, task_id="regex-preview", draft={"pre_replace": {
            **rule, "replacement_template": "技术参数.二级",
        }})


def test_record_based_rerun_value_edits_do_not_merge_duplicate_skus(tmp_path, monkeypatch, db):
    from config import settings
    from features.field_review.similarity_group_service import value_override_key, apply_value_overrides
    monkeypatch.setattr(settings,'TASKS_DIR',tmp_path)
    source='产品规格信息.SMA公-SMA母.外壳材质'
    contexts=[{'sku':'same','record_id':rid,'value_override_key':'record:'+rid,'parameters':[
        Parameter(一级='产品规格信息',二级='SMA公-SMA母',参数名称='外壳材质',参数值=value)]}
        for rid,value in [('r1','金属'),('r2','塑料')]]
    review,_=prepare_mapping_review(db,task_id='same-records',phase='extract_premerge',contexts=contexts)
    assert len(review['source_values'][source])==2
    assert {r['record_id'] for r in review['source_values'][source]}=={'r1','r2'}
    overrides={'record:r1':{source:'人工改值'}}
    saved=save_mapping_review_draft('same-records',{**review['draft'],'value_overrides':overrides},db=db)
    assert {r['record_id']:r['parameter_value'] for r in saved['source_values'][source]}=={'r1':'人工改值','r2':'塑料'}
    assert [apply_value_overrides(c['parameters'],overrides,value_override_key(c))[0].参数值 for c in contexts]==['人工改值','塑料']


def test_source_value_overrides_rebase_per_sku_and_feed_mapping(tmp_path, monkeypatch, db):
    from config import settings
    from features.field_review.field_ordering_service import mapped_order_parameters

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source = "产品规格信息.SMA公-SMA母.外壳材质"
    contexts = [
        {"sku": "SKU-1", "parameters": [Parameter(一级="产品规格信息", 二级="SMA公-SMA母", 参数名称="外壳材质", 参数值="原值一")]},
        {"sku": "SKU-2", "parameters": [Parameter(一级="产品规格信息", 二级="sma公-sma母", 参数名称="外壳材质", 参数值="原值二")]},
    ]
    review, _ = prepare_mapping_review(db, task_id="value-edit", phase="extract_premerge", contexts=contexts)
    overrides = {"SKU-1": {source: "人工值"}, "SKU-2": {source: "共有值"}}
    saved = save_mapping_review_draft("value-edit", {**review["draft"], "value_overrides": overrides}, db=db)
    assert saved["draft"]["value_overrides"] == overrides
    assert {row["sku_key"] for row in saved["source_values"][source]} == {"SKU-1", "SKU-2"}
    assert {row["sku"]: row["parameter_value"] for row in saved["new_paths"][0]["occurrences"]} == {
        "SKU-1": "人工值", "SKU-2": "共有值",
    }
    assert {row["sku"]: row["original_parameter_value"] for row in saved["new_paths"][0]["occurrences"]} == {
        "SKU-1": "原值一", "SKU-2": "原值二",
    }
    assert saved["contexts"][0]["parameters"][0]["参数值"] == "原值一"
    snapshot = {"members": [], "value_overrides": overrides}
    for context in contexts:
        resolved = resolve_parameters(db, context["parameters"], snapshot=snapshot, sku=context["sku"])
        assert mapped_order_parameters(context["parameters"], resolved, snapshot)[0].参数值 == overrides[context["sku"]][source]
    restored = save_mapping_review_draft("value-edit", {**saved["draft"], "value_overrides": {}}, db=db)
    assert {row["sku"]: row["parameter_value"] for row in restored["new_paths"][0]["occurrences"]} == {
        "SKU-1": "原值一", "SKU-2": "原值二",
    }
    with pytest.raises(ValueError, match="原路径或修改值无效"):
        save_mapping_review_draft("value-edit", {**restored["draft"], "value_overrides": {
            "SKU-1": {"产品规格信息.错误.路径": "误改"},
        }}, db=db)


@pytest.mark.parametrize(
    ("mode", "source_name", "source_level1", "target_level1", "source_level2", "target_level2", "match_kind"),
    [
        ("level1", "错误接口.音频接口.回损", "错误接口", "接口参数", "", "", "target"),
        ("level1_level2", "错误接口.错误二级.回波损耗", "错误接口", "接口参数", "错误二级", "音频接口", "member"),
        ("level2", "接口参数.错误二级.回损", "", "", "错误二级", "音频接口", "target"),
        ("level1", "错误接口.音频接口.回损", "", "接口参数", "", "", "target"),
        ("level2", "接口参数.错误二级.回损", "", "", " ", "音频接口", "target"),
        ("level1_level2", "错误接口.错误二级.回波损耗", "", "接口参数", "错误二级", "音频接口", "member"),
        ("level1_level2", "错误接口.错误二级.回波损耗", "错误接口", "接口参数", "", "音频接口", "member"),
        ("level1_level2", "错误接口.错误二级.回波损耗", "", "接口参数", "", "音频接口", "member"),
    ],
)
def test_pre_replace_three_modes_match_target_or_member(
    db, tmp_path, monkeypatch, mode, source_name, source_level1, target_level1,
    source_level2, target_level2, match_kind,
):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    create_group(db)
    primary, secondary, name = source_name.split(".")
    review, _ = prepare_mapping_review(
        db,
        task_id=f"task-pre-replace-{mode}",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "parameters": [Parameter(一级=primary, 二级=secondary, 参数名称=name, 参数值="10 dB")],
        }],
    )
    source = review["new_paths"][0]["source_path"]
    draft = {
        "pre_replace": {
            "mode": mode,
            "source_level1": source_level1,
            "target_level1": target_level1,
            "source_level2": source_level2,
            "target_level2": target_level2,
            "excluded_source_paths": [source],
        },
    }

    from models.task import MappingReviewPreReplace

    rule = MappingReviewPreReplace.model_validate(draft["pre_replace"])
    target_field = "target_level2" if mode == "level2" else "target_level1"
    incomplete_rule = MappingReviewPreReplace.model_validate({**rule.model_dump(), target_field: " "})
    assert getattr(incomplete_rule, target_field) == " "
    with pytest.raises(ValueError, match="必填的目标层级"):
        preview_pre_replace(db, task_id=f"task-pre-replace-{mode}", draft={
            "pre_replace": {**rule.model_dump(), target_field: " "},
        })

    preview = preview_pre_replace(db, task_id=f"task-pre-replace-{mode}", draft=draft)

    assert preview["matched"] == 1
    assert preview["selected"] == 0
    assert preview["rows"][0]["match_kind"] == match_kind
    assert preview["rows"][0]["group_source"] == "global"
    assert preview["rows"][0]["excluded"] is True

    source_field = "source_level2" if mode == "level2" else "source_level1"
    assert preview_pre_replace(db, task_id=f"task-pre-replace-{mode}", draft={
        "pre_replace": {**rule.model_dump(), source_field: "不匹配的来源"},
    })["rows"] == []


@pytest.mark.parametrize("mapping_scope", ["global", "category"])
@pytest.mark.parametrize("assignment_action", ["map", "inherit"])
def test_pre_replace_matches_current_task_draft_group(db, tmp_path, monkeypatch, mapping_scope, assignment_action):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(
        db,
        task_id="task-pre-replace-draft-group",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "parameters": [
                Parameter(一级="接口参数", 二级="错误二级", 参数名称="草稿基准", 参数值="A"),
                Parameter(一级="接口参数", 二级="错误二级", 参数名称="统一字段", 参数值="B"),
            ],
        }],
    )
    source_by_name = {
        item["source_path"].split(".")[-1]: item["source_path"]
        for item in review["new_paths"]
    }
    draft_target = "接口参数.音频接口.统一字段"
    draft = {"inherit_global_mapping": True,
        "assignments": {
            source_by_name["草稿基准"]: {
                "action": assignment_action,
                "new_target_path": draft_target,
                "target_path": draft_target,
                "mapping_scope": mapping_scope,
                "category_scope": {"major": "网络设备", "minor": "交换机"},
            },
        },
        "pre_replace": {
            "standard_scope": mapping_scope,
            "standard_category_scope": {"major": "网络设备", "minor": "交换机"},
            "mode": "level2",
            "source_level1": "",
            "target_level1": "",
            "source_level2": "错误二级",
            "target_level2": "音频接口",
            "excluded_source_paths": [],
        },
    }

    preview = preview_pre_replace(db, task_id="task-pre-replace-draft-group", draft=draft)
    matched = next(row for row in preview["rows"] if row["source_path"] == source_by_name["统一字段"])

    assert matched["matched"] is True
    assert matched["group_source"] == "draft"
    assert matched["match_kind"] == "target"
    assert matched["target_path"] == draft_target
    assert matched["group_id"].startswith("draft:")

    draft["pre_replace"]["standard_scope"] = "category"
    draft["pre_replace"]["standard_category_scope"] = {"major": "光模块", "minor": "AOC"}
    isolated = preview_pre_replace(db, task_id="task-pre-replace-draft-group", draft=draft)
    assert next(row for row in isolated["rows"] if row["source_path"] == source_by_name["统一字段"])["matched"] is False


def test_focused_suggestion_uses_draft_target_and_affects_all_task_draft_members(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    create_group(db)
    review, _ = prepare_mapping_review(
        db,
        task_id="task-focused",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "parameters": [parameter("错误字段A"), parameter("错误字段B")],
        }],
    )
    sources = [item["source_path"] for item in review["new_paths"]]
    draft_target = "接口参数.音频接口.草稿统一目标"
    draft = {
        "assignments": {
            source: {
                "action": "map",
                "new_target_path": draft_target,
                "target_path": draft_target,
                "mapping_scope": "major",
                "category_scope": {"major": "网络设备"},
            }
            for source in sources
        },
    }

    focused = focused_mapping_review_suggestions(
        db,
        task_id="task-focused",
        draft=draft,
        source_path=sources[0],
    )

    assert focused["mode"] == "draft_group"
    assert focused["subject_path"] == draft_target
    assert set(focused["affected_source_paths"]) == set(sources)
    assert focused["suggestions"][0]["target_path"] == draft_target
    assert focused["suggestions"][0]["is_current"] is True
    assert focused["suggestions"][0]["recommendation_scopes"] == [
        {"type": "major", "major": "网络设备"},
    ]
    assert focused["draft_groups"][0]["recommendation_scopes"] == [
        {"type": "major", "major": "网络设备"},
    ]
    assert focused["suggestions"][1]["target_path"] == "接口参数.音频接口.回损"
    assert focused["suggestions"][1].get("is_current") is not True


def test_focused_suggestion_merges_current_draft_with_same_category_target(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    target = "接口参数.音频接口.统一目标"
    source_file = tmp_path / "category-source.jpg"
    source_file.write_bytes(b"image")
    db.add(CategoryMappingRule(
        major_category="网络设备", minor_category="", scope_level="major",
        source_path="接口参数.音频接口.已有大类来源",
        source_key="接口参数.音频接口.已有大类来源".casefold(),
        mode="override", target_path=target, target_key=target.casefold(), action="map",
        first_sku="SKU-HISTORY", hit_count=1, source_file=str(source_file),
    ))
    db.commit()
    review, _ = prepare_mapping_review(db, task_id="task-focused-deduplicate", phase="extract_premerge", contexts=[{
        "category": "交换机", "sku": "SKU-1", "parameters": [parameter("待处理字段")],
    }])
    source = review["new_paths"][0]["source_path"]
    focused = focused_mapping_review_suggestions(db, task_id="task-focused-deduplicate", source_path=source, draft={
        "assignments": {source: {"action": "map", "new_target_path": target, "target_path": target,
                                   "mapping_scope": "major", "category_scope": {"major": "网络设备"}}},
    })

    matches = [item for item in focused["suggestions"] if item["target_path"] == target]
    assert len(matches) == 1
    assert matches[0]["is_current"] is True
    assert matches[0]["group_id"].startswith("category-suggestion:")
    assert matches[0]["recommendation_scopes"] == [{"type": "major", "major": "网络设备"}]
    group = next(group for group in focused["draft_groups"] if group["group_id"] == matches[0]["group_id"])
    canonical = next(member for member in group["members"] if member["source_path"] == target)
    assert canonical["source_file"] == "" and canonical["first_sku"] == ""
    assert canonical["is_draft"] is True
    source_member = next(member for member in group["members"] if member["source_path"] == "接口参数.音频接口.已有大类来源")
    assert source_member["source_file"] == str(source_file)
    assert source_member["first_sku"] == "SKU-HISTORY"


def test_focused_suggestion_keeps_minor_candidates_when_major_fills_limit(db, tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(db, task_id="minor-suggestion-quota", phase="extract_premerge", contexts=[{
        "category": "交换机", "major_category": "网络设备", "minor_category": "交换机", "sku": "SKU-1",
        "parameters": [parameter("待审核字段"), *(parameter(f"待审核字段{index}") for index in range(6)),
                       parameter("低相似小类字段"), parameter("待审核字段错类")],
    }])
    source = "接口参数.音频接口.待审核字段"
    minor_target = "接口参数.音频接口.低相似小类字段"
    assert source in {item["source_path"] for item in review["new_paths"]}
    assignments = {
        f"接口参数.音频接口.待审核字段{index}": {
            "action": "map", "target_path": f"接口参数.音频接口.待审核字段{index}",
            "mapping_scope": "major", "category_scope": {"major": "网络设备"},
        }
        for index in range(6)
    }
    assignments[minor_target] = {
        "action": "map", "target_path": minor_target, "mapping_scope": "category",
        "category_scope": {"major": "网络设备", "minor": "交换机"},
    }
    other_minor_target = "接口参数.音频接口.待审核字段错类"
    assignments[other_minor_target] = {
        "action": "map", "target_path": other_minor_target, "mapping_scope": "category",
        "category_scope": {"major": "网络设备", "minor": "路由器"},
    }
    focused = focused_mapping_review_suggestions(
        db, task_id="minor-suggestion-quota", draft={"assignments": assignments}, source_path=source, limit=5,
    )

    assert any(item["target_path"] == minor_target and {"type": "category", "major": "网络设备", "minor": "交换机"} in item["recommendation_scopes"]
               for item in focused["suggestions"])
    assert all(item["target_path"] != other_minor_target for item in focused["suggestions"])
    import features.field_review.mapping_review_v5_service as review_service

    def unexpected_global_search(*_args, **_kwargs):
        raise AssertionError("分类首阶段不应计算全局相似度")

    with monkeypatch.context() as patcher:
        patcher.setattr(review_service, "suggest_groups", unexpected_global_search)
        category_first = focused_mapping_review_suggestions(
            db, task_id="minor-suggestion-quota", draft={"assignments": assignments},
            source_path=source, limit=5, stage="category",
        )
    assert any(item["target_path"] == minor_target for item in category_first["suggestions"])
    assert all(item["recommendation_scopes"] for item in category_first["suggestions"])


def test_focused_suggestion_merges_global_category_and_draft_sources(db, tmp_path, monkeypatch):
    from config import settings
    from features.field_review.similarity_group_service import path_similarity
    from models.task import MappingReviewFocusedSuggestionResponse

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    global_group = create_group(db)
    target = global_group["target_path"]
    category_source = "接口参数.音频接口.大类来源"
    db.add(CategoryMappingRule(
        major_category="网络设备", minor_category="", scope_level="major", mode="override",
        source_path=category_source, source_key=category_source.casefold(),
        target_path=target, target_key=target.casefold(), action="map", status="active",
    ))
    db.commit()
    review, _ = prepare_mapping_review(db, task_id="merge-all-sources", phase="extract_premerge", contexts=[{
        "category": "交换机", "major_category": "网络设备", "minor_category": "交换机",
        "sku": "SKU-1", "parameters": [parameter("草稿来源"), parameter("待审核来源")],
    }])
    draft_source = "接口参数.音频接口.草稿来源"
    focused = focused_mapping_review_suggestions(db, task_id="merge-all-sources", source_path="接口参数.音频接口.待审核来源", draft={
        "assignments": {draft_source: {"action": "map", "target_path": target, "mapping_scope": "major",
                                      "category_scope": {"major": "网络设备"}}},
    })
    matches = [item for item in focused["suggestions"] if item["target_path"] == target and item["action"] == "map"]
    assert len(matches) == 1
    item = matches[0]
    assert {scope["type"] for scope in item["standard_scopes"]} == {"global", "major"}
    detail = next(group for group in focused["draft_groups"] if group["group_id"] == item["group_id"])
    member_paths = [member["source_path"] for member in detail["members"]]
    assert len(member_paths) == len(set(member_paths))
    assert category_source in member_paths and draft_source in member_paths
    assert item["score"] == max(path_similarity(focused["subject_path"], path)["score"] for path in member_paths)
    assert path_similarity(focused["subject_path"], item["matched_member_path"])["score"] == item["score"]
    serialized = MappingReviewFocusedSuggestionResponse.model_validate(focused).model_dump()
    assert next(entry for entry in serialized["suggestions"] if entry["group_id"] == item["group_id"])["standard_scopes"] == item["standard_scopes"]


def test_focused_suggestion_scores_only_one_subject_when_task_has_many_pending_paths(db, tmp_path, monkeypatch):
    from config import settings
    import features.field_review.mapping_review_v5_service as review_service

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    review, _ = prepare_mapping_review(
        db,
        task_id="task-focused-performance",
        phase="extract_premerge",
        contexts=[{
            "category": "交换机",
            "sku": "SKU-1",
            "parameters": [parameter(f"待处理字段{index}") for index in range(30)],
        }],
    )
    subjects: list[str] = []

    def fake_suggest_groups(_db, source_path, **_kwargs):
        subjects.append(source_path)
        return []

    monkeypatch.setattr(review_service, "suggest_groups", fake_suggest_groups)
    focused_mapping_review_suggestions(
        db,
        task_id="task-focused-performance",
        draft={},
        source_path=review["new_paths"][17]["source_path"],
    )

    assert subjects == [review["new_paths"][17]["source_path"]]


def test_v5_excel_round_trip(db, tmp_path: Path):
    detail = create_group(db)
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_group_persistent", "group_id": detail["id"], "is_persistent": True,
    }])
    path = export_v5_workbook(db, tmp_path / "mapping-v5.xlsx")
    parsed = parse_catalog(path.read_bytes())
    assert parsed["format"] == 5
    assert len(parsed["groups"]) == 1
    assert parsed["groups"][0]["is_persistent"] is True
    assert len(parsed["groups"][0]["members"]) == 2

    workbook = openpyxl.load_workbook(path)
    workbook["相似组"].delete_cols(4)
    workbook.save(path)
    workbook.close()
    assert parse_catalog(path.read_bytes())["groups"][0]["is_persistent"] is False


def test_v5_excel_round_trip_preserves_delete_action(db, tmp_path: Path):
    db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
    db.commit()
    commit_changes(db, expected_version=1, changes=[{
        "operation": "create_group",
        "action": "delete",
        "target_path": "接口参数.音频接口.无效参数",
        "delete_reason": "不写入业务表",
    }])
    path = export_v5_workbook(db, tmp_path / "delete-v5.xlsx")
    parsed = parse_catalog(path.read_bytes())
    assert parsed["groups"][0]["action"] == "delete"
    assert parsed["groups"][0]["delete_reason"] == "不写入业务表"


def test_target_membership_conflict_identifies_source_and_owner(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    review, _ = prepare_mapping_review(db, task_id="target-owner", phase="extract_premerge", contexts=[{
        "category": "交换机", "sku": "SKU-1", "parameters": [parameter("新字段")],
    }])
    source = review["new_paths"][0]["source_path"]
    target = "接口参数.音频接口.回波损耗"
    draft = {"assignments": {source: {"action": "map", "new_target_path": target}}}
    preview = preview_mapping_collisions(db, task_id="target-owner", draft=draft)
    assert preview["target_conflicts"] == [{
        "assignment_key": source, "source_path": source, "target_path": target,
        "group_id": detail["id"], "group_target_path": detail["target_path"],
    }]
    save_mapping_review_draft("target-owner", draft)
    with pytest.raises(ValueError, match="新字段.*回波损耗.*回损"):
        complete_mapping_review(db, task_id="target-owner", expected_version=review["base_version"])
    assert current_mapping_version(db) == review["base_version"]
    draft["assignments"][source].update(mapping_scope="category", category_scope={"major": "交换机", "minor": "测试小类"})
    review["new_paths"][0]["available_category_scopes"] = [{"major": "交换机", "minor": "测试小类"}]
    assert service._target_membership_conflicts(db, review, draft) == []


def test_scoped_draft_conflict_is_visible_before_confirmation(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    review, _ = prepare_mapping_review(db, task_id="same-corrected-source", phase="extract_premerge", contexts=[
        {"sku": "SKU-1", "major_category": "射频产品", "minor_category": "18G线", "parameters": [parameter("内屏蔽", "A")]},
        {"sku": "SKU-2", "major_category": "射频产品", "minor_category": "18G线", "parameters": [parameter("③内屏蔽", "B")]},
    ])
    sources = [item["source_path"] for item in review["new_paths"]]
    original = next(source for source in sources if source.endswith(".内屏蔽"))
    corrected = next(source for source in sources if source.endswith(".③内屏蔽"))
    draft = {"assignments": {
        original: {"action": "map", "mapping_scope": "major", "category_scope": {"major": "射频产品"},
                   "new_target_path": corrected},
        corrected: {"action": "map", "mapping_scope": "major", "category_scope": {"major": "射频产品"},
                    "new_target_path": "接口参数.音频接口.①内部导体"},
    }, "path_corrections": {original: corrected}}
    preview = preview_mapping_collisions(db, task_id="same-corrected-source", draft=draft)
    assert len(preview["scoped_draft_conflicts"]) == 1
    conflict = preview["scoped_draft_conflicts"][0]
    assert conflict["effective_source_path"] == corrected
    assert conflict["scope"] == {"major": "射频产品", "minor": ""}
    assert {item["assignment_key"] for item in conflict["decisions"]} == set(sources)
    save_mapping_review_draft("same-corrected-source", draft)
    with pytest.raises(ValueError, match="不同草稿决定"):
        complete_mapping_review(db, task_id="same-corrected-source", expected_version=review["base_version"])
    draft["assignments"][corrected]["new_target_path"] = corrected
    assert preview_mapping_collisions(db, task_id="same-corrected-source", draft=draft)["scoped_draft_conflicts"] == []


def test_scoped_priorities_preview_commit_and_restore(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    create_group(db)
    baseline = current_mapping_version(db)
    review, _ = prepare_mapping_review(db, task_id="scoped-ranks", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": "光模块", "minor_category": "25G",
        "parameters": [parameter("来源A", "A"), parameter("来源B", "B")],
    }])
    sources = [row["source_path"] for row in review["new_paths"]]
    target = "接口参数.音频接口.小类目标"
    draft = {"assignments": {source: {"action": "map", "new_target_path": target, "mapping_scope": "category",
                                     "category_scope": {"major": "光模块", "minor": "25G"}} for source in sources}}
    collision = preview_mapping_collisions(db, task_id="scoped-ranks", draft=draft)["collisions"][0]
    assert collision["group_id"].startswith("category:")
    draft["priorities"] = {collision["group_id"]: {row["member_id"]: index + 1 for index, row in enumerate(collision["ranking_members"])}}
    preview = preview_mapping_collisions(db, task_id="scoped-ranks", draft=draft)
    assert preview["collisions"] == []
    assert len(preview["ranking_groups"]) == 1
    assert {row["member_id"] for row in preview["ranking_groups"][0]["ranking_members"]} == set(draft["priorities"][collision["group_id"]])
    save_mapping_review_draft("scoped-ranks", draft)
    for _ in range(2):
        rebased = rebase_mapping_review(db, "scoped-ranks")
        assert rebased["draft"]["priorities"] == draft["priorities"]
        assert rebased["collisions"] == []
    complete_mapping_review(db, task_id="scoped-ranks", expected_version=review["base_version"])
    rules = db.query(CategoryMappingRule).filter_by(major_category="光模块", minor_category="25G").all()
    assert sorted(rule.priority for rule in rules) == [1, 2]
    resolved = resolve_parameters(db, [parameter("来源A", "A"), parameter("来源B", "B")], category_scope=("光模块", "25G"))
    assert not resolved.collisions and len(resolved.parameters) == 1
    assert resolved.parameters[0].参数值 == next("A" if rule.source_path.endswith("来源A") else "B" for rule in rules if rule.priority == 1)
    assert resolve_parameters(db, [parameter("来源A")], category_scope=("光模块", "其他")).parameters[0].参数名称 == "来源A"
    restore_version(db, target_version=baseline, expected_version=current_mapping_version(db))
    assert db.query(CategoryMappingRule).count() == 0


def test_major_priorities_preview_commit_and_resolve(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    review, _ = prepare_mapping_review(db, task_id="major-ranks", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": "光模块", "minor_category": "25G",
        "parameters": [parameter("大类来源A", "A"), parameter("大类来源B", "B")],
    }])
    sources = [row["source_path"] for row in review["new_paths"]]
    target = "接口参数.音频接口.大类目标"
    draft = {"assignments": {source: {
        "action": "map", "new_target_path": target, "mapping_scope": "major",
        "category_scope": {"major": "光模块"},
    } for source in sources}}

    collision = preview_mapping_collisions(db, task_id="major-ranks", draft=draft)["collisions"][0]
    assert collision["group_id"].startswith("major:")
    assert {row["source_path"] for row in collision["ranking_members"]} == set(sources)
    first_member = collision["ranking_members"][0]["member_id"]
    partially_ranked = {**draft, "priorities": {collision["group_id"]: {first_member: 1}}}
    partial_preview = preview_mapping_collisions(db, task_id="major-ranks", draft=partially_ranked)
    assert partial_preview["collisions"] == []
    assert len(partial_preview["ranking_groups"][0]["ranking_members"]) == 2
    draft["priorities"] = {collision["group_id"]: {
        row["member_id"]: index + 1 for index, row in enumerate(collision["ranking_members"])
    }}
    preview = preview_mapping_collisions(db, task_id="major-ranks", draft=draft)
    assert preview["collisions"] == []
    assert len(preview["ranking_groups"]) == 1
    assert {row["member_id"] for row in preview["ranking_groups"][0]["ranking_members"]} == set(draft["priorities"][collision["group_id"]])
    save_mapping_review_draft("major-ranks", draft)
    for _ in range(2):
        rebased = rebase_mapping_review(db, "major-ranks")
        assert rebased["draft"]["priorities"] == draft["priorities"]
        assert rebased["collisions"] == []
    complete_mapping_review(db, task_id="major-ranks", expected_version=review["base_version"])

    rules = db.query(CategoryMappingRule).filter_by(
        major_category="光模块", minor_category="", scope_level="major",
    ).all()
    assert sorted(rule.priority for rule in rules) == [1, 2]
    resolved = resolve_parameters(db, [parameter("大类来源A", "A"), parameter("大类来源B", "B")], category_scope=("光模块", "其他"))
    assert not resolved.collisions and len(resolved.parameters) == 1

    reopened = reopen_mapping_review(db, "major-ranks")
    reopened["draft"]["priorities"] = {
        collision["group_id"]: {f"category:{rules[0].id}": rules[0].priority},
    }
    reopened_preview = preview_mapping_collisions(db, task_id="major-ranks", draft=reopened["draft"])
    assert reopened_preview["collisions"] == []
    assert sorted(row["priority"] for row in reopened_preview["ranking_groups"][0]["ranking_members"]) == [1, 2]


def test_category_workbench_restores_inheritance_and_rejects_inherited_rank_tie(db):
    from datetime import datetime
    from schemas.task import DetailSkuCategory, DetailSkuParameter
    from features.field_review.similarity_group_service import _member_json
    detail = create_group(db)
    member = db.query(SimilarityGroupMember).filter_by(is_canonical=False).first()
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_priorities", "group_id": detail["id"], "priorities_by_source": {member.source_key: 1},
    }])
    before = _member_json(member)
    operation = {"operation": "set_category_rule", "major": "光模块", "minor": "25G", "source_path": "接口参数.音频接口.新来源",
                 "target_path": detail["target_path"], "mode": "override", "action": "map", "priority": 1}
    version = current_mapping_version(db)
    with pytest.raises(ValueError, match="并列"):
        commit_changes(db, expected_version=version, changes=[operation])
    assert current_mapping_version(db) == version and db.query(CategoryMappingRule).count() == 0
    commit_changes(db, expected_version=version, changes=[{**operation, "priority": 2}])
    db.add(DetailSkuCategory(sku="SKU-25G", major_category="光模块", minor_category="25G", source_row=1, import_version=1))
    db.add(DetailSkuParameter(sku="SKU-25G", position=0, source_path=operation["source_path"],
                              source_task_id="catalog", source_completed_at=datetime.now()))
    db.commit()
    from api.field_mapping_groups import get_category_rules
    workbench = get_category_rules("光模块", "25G", db)
    assert next(row for row in workbench["items"] if row["source_path"] == operation["source_path"])["mode"] == "override"
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{**operation, "mode": "inherit", "priority": None}])
    assert _member_json(member) == before
    assert db.query(CategoryMappingRule).filter_by(scope_level="minor").one().priority is None


def test_scoped_rank_for_inherited_source_does_not_modify_global(db, tmp_path, monkeypatch):
    from features.field_review import mapping_review_v5_service as service
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path)
    detail = create_group(db)
    review, _ = prepare_mapping_review(db, initial_draft={"inherit_global_mapping": True}, task_id="mixed-ranks", phase="extract_premerge", contexts=[{
        "sku": "SKU-1", "major_category": "光模块", "minor_category": "25G",
        "parameters": [parameter("回波损耗", "GLOBAL"), parameter("新来源", "LOCAL")],
    }])
    local_source = "接口参数.音频接口.新来源"
    draft = {**review["draft"], "assignments": {**review["draft"]["assignments"], local_source: {"action": "map", "new_target_path": detail["target_path"], "mapping_scope": "category",
                                           "category_scope": {"major": "光模块", "minor": "25G"}}}}
    collision = preview_mapping_collisions(db, task_id="mixed-ranks", draft=draft)["collisions"][0]
    assert collision["group_id"].startswith("category:")
    draft["priorities"] = {collision["group_id"]: {row["member_id"]: index + 1 for index, row in enumerate(collision["ranking_members"])}}
    assert not preview_mapping_collisions(db, task_id="mixed-ranks", draft=draft)["collisions"]
    save_mapping_review_draft("mixed-ranks", draft)
    complete_mapping_review(db, task_id="mixed-ranks", expected_version=review["base_version"])
    assert db.query(SimilarityGroupMember).filter_by(source_path="接口参数.音频接口.回波损耗").one().priority is None
    assert sorted(rule.priority for rule in db.query(CategoryMappingRule).filter_by(mode="override", scope_level="minor").all()) == [1, 2]


@pytest.mark.parametrize("action", ["map", "delete"])
def test_category_archive_shadows_global_and_restores_latest_inheritance(db, action):
    from datetime import datetime
    from api.field_mapping_groups import get_category_rules
    from features.detail_catalog.detail_path_index_service import active_mapping_map
    from schemas.task import DetailSkuCategory, DetailSkuParameter

    detail = create_group(db)
    source = "接口参数.音频接口.回波损耗"
    scope = ("光模块", "25G")
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_group_action", "group_id": detail["id"], "action": action,
    }])
    baseline = current_mapping_version(db)
    operation = {"operation": "set_category_rule", "major": scope[0], "minor": scope[1],
                 "source_path": source, "target_path": detail["target_path"], "action": action,
                 "mode": "disabled", "priority": 1}
    commit_changes(db, expected_version=baseline, changes=[operation])
    assert db.query(CategoryMappingRule).filter_by(scope_level="minor").one().priority is None
    db.add(DetailSkuCategory(sku="SKU-25G", major_category=scope[0], minor_category=scope[1], source_row=1, import_version=1))
    db.add(DetailSkuParameter(sku="SKU-25G", position=0, source_path=source,
                              source_task_id="catalog", source_completed_at=datetime.now()))
    db.commit()
    for snapshot in (None, runtime_mapping_snapshot(db)):
        result = resolve_parameters(db, [parameter("回波损耗")], category_scope=scope, snapshot=snapshot)
        assert [row.参数名称 for row in result.parameters] == ["回波损耗"]
        assert not result.new_paths and not result.removals and not result.collisions
        assert result.targets_by_source[source] == source
        other = resolve_parameters(db, [parameter("回波损耗")], category_scope=("光模块", "其他"), snapshot=snapshot)
        assert [row.参数名称 for row in other.parameters] == (["回损"] if action == "map" else [])
    assert active_mapping_map(db, scope)[source] == ("map", source)
    data = get_category_rules(*scope, db)
    assert data["items"][0]["mode"] == "disabled"
    assert source in data["order"]["paths"] and detail["target_path"] not in data["order"]["paths"]

    # 全局更新后，归档保持停用；恢复继承使用最新目标与优先级。
    target = "接口参数.音频接口.最新回损"
    commit_changes(db, expected_version=current_mapping_version(db), changes=[
        {"operation": "set_group_action", "group_id": detail["id"], "action": "map"},
        {"operation": "change_target", "group_id": detail["id"], "target_path": target},
        {"operation": "set_priorities", "group_id": detail["id"], "priorities_by_source": {source: 2}},
    ])
    data = get_category_rules(*scope, db)
    row = data["items"][0]
    assert row["mode"] == "disabled" and row["global_target_path"] == target and row["global_priority"] == 2
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{**operation, "mode": "inherit"}])
    row = get_category_rules(*scope, db)["items"]
    inherited = next(item for item in row if item["source_path"] == source)
    assert inherited["mode"] == "inherit" and inherited["target_path"] == target and inherited["priority"] == 2
    assert resolve_parameters(db, [parameter("回波损耗")], category_scope=scope).parameters[0].参数名称 == "最新回损"
    restore_version(db, target_version=baseline, expected_version=current_mapping_version(db))
    assert db.query(CategoryMappingRule).count() == 0


def test_category_workbench_api_routes_and_order_reset(db):
    from datetime import datetime
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.field_mapping_groups import router
    from database import get_db
    from schemas.task import DetailSkuCategory, DetailSkuParameter
    create_group(db)
    app = FastAPI()
    app.include_router(router)
    def dependency():
        yield db
    app.dependency_overrides[get_db] = dependency
    client = TestClient(app)
    source = "接口参数.音频接口.小类来源"
    operation = {"operation": "set_category_rule", "major": "光模块", "minor": "25G", "source_path": source,
                 "target_path": "接口参数.音频接口.小类目标", "action": "map", "priority": 1}
    invalid = client.post("/api/field-mapping-groups/commit", json={"expected_version": current_mapping_version(db), "changes": [{**operation, "target_path": ""}]})
    assert invalid.status_code == 400 and "不能为空" in invalid.json()["detail"]
    response = client.post("/api/field-mapping-groups/commit", json={"expected_version": current_mapping_version(db), "changes": [operation]})
    assert response.status_code == 200
    db.add(DetailSkuCategory(sku="SKU-25G", major_category="光模块", minor_category="25G", source_row=1, import_version=1))
    db.add(DetailSkuParameter(sku="SKU-25G", position=0, source_path=source,
                              source_task_id="catalog", source_completed_at=datetime.now()))
    db.commit()
    categories = client.get("/api/field-mapping-groups/categories").json()
    assert categories["items"] == [{"major": "光模块", "minor": "25G", "sku_count": 1}]
    assert categories["majors"] == [{"major": "光模块", "sku_count": 1, "minor_count": 1}]
    response = client.get("/api/field-mapping-groups/categories/rules", params={"major": "光模块", "minor": "25G"})
    assert response.status_code == 200
    data = response.json()
    assert next(row for row in data["items"] if row["source_path"] == source)["priority"] == 1
    major = client.get("/api/field-mapping-groups/categories/rules", params={"major": "光模块", "level": "major"}).json()
    assert major["order"] is None
    assert major["items"] == []
    payload = {"major": "光模块", "minor": "25G", "paths": list(reversed(data["order"]["paths"])),
               "expected_version": data["order"]["version"], "expected_global_order_version": data["global_order_version"]}
    saved = client.post("/api/field-mapping-groups/categories/order", json=payload)
    assert saved.status_code == 200
    assert saved.json()["version"] == 1
    assert client.post("/api/field-mapping-groups/categories/order", json={**payload, "reset": True}).status_code == 409
    restored = client.post("/api/field-mapping-groups/categories/order", json={**payload, "reset": True, "expected_version": 1})
    assert restored.status_code == 200 and restored.json()["version"] == 2


def test_category_fields_follow_current_catalog_and_explicit_overrides(db):
    from datetime import datetime
    from schemas.task import DetailSkuParameter, DetailSkuCategory
    from api.field_mapping_groups import get_category_rules
    detail = create_group(db)
    source = "接口参数.音频接口.回波损耗"
    db.add(DetailSkuCategory(sku="SKU-25G", major_category="光模块", minor_category="25G", source_row=1, import_version=1))
    db.add(DetailSkuCategory(sku="SKU-OTHER", major_category="光模块", minor_category="其他", source_row=2, import_version=1))
    db.add_all([
        DetailSkuParameter(
            sku="SKU-25G", position=0, source_path=source, parameter_value="10 dB",
            source_task_id="catalog", source_file=r"D:\images\SKU-25G.jpg",
            source_completed_at=datetime.now(),
        ),
        DetailSkuParameter(sku="SKU-OTHER", position=0, source_path=detail["target_path"], source_task_id="catalog", source_completed_at=datetime.now()),
    ])
    db.commit()
    assert get_category_rules("光模块", "", db, level="major")["items"] == []
    hidden = "接口参数.音频接口.未使用"
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "create_group", "target_path": hidden,
    }, {
        "operation": "set_category_rule", "major": "光模块", "minor": "25G", "source_path": "接口参数.音频接口.专属来源",
        "target_path": "接口参数.音频接口.专属目标", "action": "map",
    }])
    data = get_category_rules("光模块", "25G", db)
    assert {row["source_path"] for row in data["items"]} == {source}
    source_row = next(row for row in data["items"] if row["source_path"] == source)
    assert source_row["first_sku"] == "SKU-25G"
    assert source_row["hit_count"] == 1
    assert source_row["source_file"] == r"D:\images\SKU-25G.jpg"
    assert source_row["first_parameter_value"] == "10 dB"
    assert set(data["order"]["paths"]) == {detail["target_path"]}
    assert hidden not in data["order"]["paths"]
    assert hidden not in {row["source_path"] for row in data["items"]}
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_category_rule", "major": "光模块", "minor": "25G", "source_path": source,
        "target_path": detail["target_path"], "action": "delete",
    }])
    data = get_category_rules("光模块", "25G", db)
    assert next(row for row in data["items"] if row["source_path"] == source)["action"] == "delete"
    assert detail["target_path"] not in data["order"]["paths"]
    db.query(DetailSkuParameter).filter_by(sku="SKU-25G").delete()
    db.commit()
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "set_category_rule", "major": "光模块", "minor": "25G", "source_path": source,
        "target_path": detail["target_path"], "mode": "inherit", "action": "map",
    }])
    assert get_category_rules("光模块", "25G", db)["items"] == []
    from backfill_category_fields import backfill
    assert backfill(db)["changes"] == 1
    assert backfill(db)["changes"] == 0
    assert db.get(SimilarityGroup, detail["id"]).target_path == detail["target_path"]
    other = get_category_rules("光模块", "其他", db)["items"]
    assert {row["source_path"] for row in other} == {detail["target_path"]}
    assert all(row["source_path"] != "接口参数.音频接口.专属来源"
               for row in get_category_rules("光模块", "25G", db)["items"])


def test_category_fields_accept_only_scoped_sku_rule_evidence_without_catalog(db):
    from schemas.task import DetailSkuCategory
    from api.field_mapping_groups import get_category_rules

    current = "接口参数.音频接口.当前小类来源"
    foreign = "接口参数.音频接口.其他小类来源"
    db.add_all([
        DetailSkuCategory(sku="SKU-CURRENT", major_category="光模块", minor_category="25G", source_row=1, import_version=1),
        DetailSkuCategory(sku="SKU-FOREIGN", major_category="光模块", minor_category="其他", source_row=2, import_version=1),
    ])
    db.commit()
    db.add_all([
        CategoryMappingRule(
            major_category="光模块", minor_category="25G", scope_level="minor", origin="manual",
            source_path=current, source_key=current.casefold(), target_path=current,
            target_key=current.casefold(), action="map", mode="inherit", first_sku="SKU-CURRENT", status="active",
        ),
        CategoryMappingRule(
            major_category="光模块", minor_category="25G", scope_level="minor", origin="manual",
            source_path=foreign, source_key=foreign.casefold(), target_path=foreign,
            target_key=foreign.casefold(), action="map", mode="inherit", first_sku="SKU-FOREIGN", status="active",
        ),
    ])
    db.commit()

    data = get_category_rules("光模块", "25G", db)
    assert {row["source_path"] for row in data["items"]} == {current}
    assert data["items"][0]["present_in_catalog"] is False


@pytest.mark.parametrize("action", ["map", "delete"])
def test_new_global_rule_registers_fields_in_every_observed_category(db, tmp_path, monkeypatch, action):
    from datetime import datetime
    from config import settings
    from api.field_mapping_groups import get_category_rules
    from schemas.task import DetailSkuCategory, DetailSkuParameter

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    create_group(db)
    source, target = "接口参数.音频接口.新来源", "接口参数.音频接口.新标准"
    contexts = [{"sku": minor, "major_category": "光模块", "minor_category": minor,
                 "table_name": minor, "parameters": [parameter("新来源")]} for minor in ("25G", "其他")]
    review, _ = prepare_mapping_review(db, task_id="global-category-fields", phase="extract_premerge", contexts=contexts)
    save_mapping_review_draft("global-category-fields", {
        "inherit_global_mapping": True,
        "assignments": {source: {"action": action, "mapping_scope": "global", "new_target_path": target}},
    })
    complete_mapping_review(db, task_id="global-category-fields", expected_version=review["base_version"])
    assert db.query(SimilarityGroup).filter_by(target_path=target).one().action == action
    rules = db.query(CategoryMappingRule).filter_by(source_path=source, scope_level="minor").all()
    assert {(row.minor_category, row.mode, row.action) for row in rules} == {("25G", "inherit", action), ("其他", "inherit", action)}
    assert len(load_mapping_review("global-category-fields")["mapping_snapshot"]["category_rules"]) == 2
    db.add_all([
        DetailSkuCategory(sku=minor, major_category="光模块", minor_category=minor, source_row=index, import_version=1)
        for index, minor in enumerate(("25G", "其他"), start=1)
    ])
    db.add_all([
        DetailSkuParameter(sku=minor, position=0, source_path=source, source_task_id="catalog",
                           source_completed_at=datetime.now())
        for minor in ("25G", "其他")
    ])
    db.commit()
    for minor in ("25G", "其他"):
        row = get_category_rules("光模块", minor, db)["items"][0]
        assert row["mode"] == "inherit" and row["target_path"] == target
    unrelated = get_category_rules("光模块", "无关小类", db)["items"]
    assert unrelated == []


@pytest.mark.parametrize("standard_scope,major,minor,expected_target", [
    ("global", "网络设备", "交换机", "接口参数.音频接口.回损"),
    ("major", "网络设备", "", "接口参数.音频接口.大类回损"),
    ("major", "其他大类", "", ""),
    ("category", "网络设备", "交换机", "接口参数.音频接口.小类回损"),
    ("category", "网络设备", "其他小类", ""),
])
def test_pre_replace_standard_scope_isolated(db, tmp_path, monkeypatch, standard_scope, major, minor, expected_target):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    create_group(db)
    db.add_all([
        CategoryMappingRule(
            major_category="网络设备", minor_category="", scope_level="major", mode="override",
            source_path="接口参数.音频接口.回波损耗", source_key="接口参数.音频接口.回波损耗",
            target_path="接口参数.音频接口.大类回损", target_key="接口参数.音频接口.大类回损",
            action="map", status="active",
        ),
        CategoryMappingRule(
            major_category="网络设备", minor_category="交换机", mode="override",
            source_path="接口参数.音频接口.回波损耗", source_key="接口参数.音频接口.回波损耗",
            target_path="接口参数.音频接口.小类回损", target_key="接口参数.音频接口.小类回损",
            action="map", status="active",
        ),
    ])
    db.commit()
    review, _ = prepare_mapping_review(db, task_id="scope-preview", phase="extract_premerge", contexts=[{
        "category": "交换机", "sku": "SKU-1",
        "parameters": [Parameter(一级="接口参数", 二级="错误二级", 参数名称="回波损耗", 参数值="10 dB")],
    }])
    preview = preview_pre_replace(db, task_id="scope-preview", draft={"pre_replace": {
        "mode": "level2", "source_level2": "错误二级", "target_level2": "音频接口",
        "standard_scope": standard_scope,
        "standard_category_scope": {"major": major, "minor": minor},
    }})
    row = preview["rows"][0]
    assert row["target_path"] == expected_target
    assert row["matched"] == bool(expected_target)
    assert row["assignment_key"] == review["new_paths"][0].get("assignment_key", row["source_path"])
    from models.task import MappingReviewPreReplaceResponse
    response = MappingReviewPreReplaceResponse.model_validate(preview).model_dump()
    assert response["rows"][0]["assignment_key"] == row["assignment_key"]
    if standard_scope == "major" and major == "网络设备":
        with pytest.raises(ValueError, match="所属大类"):
            preview_pre_replace(db, task_id="scope-preview", draft={"pre_replace": {
                "mode": "level2", "source_level2": "错误二级", "target_level2": "音频接口",
                "standard_scope": "major", "standard_category_scope": {},
            }})
