import json
from copy import deepcopy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import settings
from database import Base
from models.task import MappingReviewDefaults, Parameter
from schemas.task import CategoryMappingRule, CategoryRecommendationGroup, ProductDetailCategoryOrder
from features.field_review.category_group_rules import group_workbench, save_group_changes, inherited_group_order
from features.field_review.mapping_policy import load_mapping_review_defaults, save_mapping_review_defaults
from features.field_review.mapping_review_v5_service import (
    prepare_mapping_review, save_mapping_review_draft, complete_mapping_review, load_mapping_review,
)
from features.field_review.similarity_group_service import MappingVersionConflict, current_mapping_version, commit_changes


SOURCE = "技术参数.接口.来源"
TARGET = "技术参数.接口.目标"
MAJOR = "设备"


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(settings, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr("features.detail_catalog.detail_path_index_service.schedule_path_index_rebuild", lambda: False)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


def group(db, minors=("新类", "成员甲", "成员乙"), name="小组"):
    row = CategoryRecommendationGroup(major=MAJOR, name=name, minors_json=json.dumps(minors))
    db.add(row)
    db.commit()
    return row


def rule(db, minor="成员甲", *, target=TARGET, action="map", mode="override", priority=None):
    row = CategoryMappingRule(major_category=MAJOR, minor_category=minor, scope_level="minor",
        source_path=SOURCE, source_key=SOURCE.casefold(), target_path=target, target_key=target.casefold(),
        action=action, mode=mode, priority=priority, status="active")
    db.add(row)
    db.commit()
    return row


def prepare(db, task="task", draft=None):
    return prepare_mapping_review(db, task_id=task, phase="extract_premerge", initial_draft=draft,
        contexts=[{"sku": "SKU", "major_category": MAJOR, "minor_category": "新类",
                   "parameters": [Parameter(一级="技术参数", 二级="接口", 参数名称="来源", 参数值="示例")]}])[0]


def body(data, **changes):
    return dict(expected_version=data["version"], group_baseline=data["group_baseline"],
                minors=data["group"]["minors"], changes=[], order_versions=data["order_versions"],
                expected_global_order_version=data["global_order_version"], **changes)


@pytest.mark.parametrize("action", ["map", "delete"])
def test_consensus_prefill_is_task_only_then_confirmed_as_minor_rule(db, action):
    group(db)
    rule(db, action=action, priority=2 if action == "map" else None)
    rule(db, "成员乙", action=action, priority=2 if action == "map" else None)
    review = prepare(db)
    assignment = next(iter(review["draft"]["assignments"].values()))
    assert assignment["target_path"] == TARGET
    assert assignment["action"] == action
    assert assignment["mapping_scope"] == "category"
    assert len(assignment["group_sources"]) == 2
    assert not db.query(CategoryMappingRule).filter_by(minor_category="新类").first()
    complete_mapping_review(db, task_id="task", expected_version=review["base_version"])
    saved = db.query(CategoryMappingRule).filter_by(minor_category="新类").one()
    assert saved.action == action
    assert saved.priority == (2 if action == "map" else None)


def test_conflicting_groups_require_manual_choice(db):
    group(db, ("新类", "成员甲"))
    group(db, ("新类", "成员乙"), "另一个组")
    rule(db)
    rule(db, "成员乙", target="技术参数.接口.另一目标")
    review = prepare(db)
    assert review["new_paths"][0]["group_conflict"]
    assert not review["draft"]["assignments"]
    with pytest.raises(ValueError):
        complete_mapping_review(db, task_id="task", expected_version=review["base_version"])


@pytest.mark.parametrize("mode", ["override", "disabled", "inherit"])
def test_local_decisions_have_existing_precedence(db, mode):
    group(db)
    rule(db)
    rule(db, "新类", target="技术参数.接口.本类目标", mode=mode)
    review = prepare(db)
    assignments = list(review["draft"]["assignments"].values())
    if mode == "inherit":
        assert assignments[0]["target_path"] == TARGET
    elif mode == "override":
        assert assignments[0]["target_path"] == "技术参数.接口.本类目标"
        assert not assignments[0].get("group_sources")
    else:
        assert not any(row.get("group_sources") for row in assignments)


def test_switches_independent_and_manual_choice_survives(db):
    group(db)
    rule(db)
    review = prepare(db, draft={"apply_category_rules": False, "apply_major_rules": False})
    key = review["new_paths"][0]["assignment_key"]
    assert review["draft"]["assignments"][key]["target_path"] == TARGET
    switched = save_mapping_review_draft("task", {**review["draft"], "apply_group_rules": False}, db=db)
    assert not switched["draft"]["assignments"]
    manual = {"action": "map", "mapping_scope": "category", "category_scope": {"major": MAJOR, "minor": "新类"},
              "target_path": "技术参数.接口.人工", "new_target_path": "技术参数.接口.人工"}
    saved = save_mapping_review_draft("task", {**switched["draft"], "assignments": {key: manual}, "apply_group_rules": True}, db=db)
    assert next(iter(saved["draft"]["assignments"].values()))["target_path"] == manual["target_path"]


def test_group_changes_invalidate_pending_review(db):
    row = group(db)
    rule(db)
    review = prepare(db)
    row.minors_json = json.dumps(["新类", "成员乙"])
    db.commit()
    with pytest.raises(MappingVersionConflict):
        complete_mapping_review(db, task_id="task", expected_version=review["base_version"])
    saved = save_mapping_review_draft("task", review["draft"], db=db)
    assert not saved["draft"]["assignments"]


def test_group_batch_preview_rollback_and_selected_members_only(db):
    row = group(db)
    rule(db)
    data = group_workbench(db, row.id)
    assert data["items"][0]["source_path"] == SOURCE
    request = body(data)
    request.update(minors=["新类"], changes=[dict(source_path=SOURCE, target_path=TARGET, action="map", mode="override", priority=None)])
    preview = save_group_changes(db, row.id, request, preview=True)
    assert preview["differences"][0]["minor"] == "新类"
    assert not db.query(CategoryMappingRule).filter_by(minor_category="新类").first()
    assert current_mapping_version(db) == data["version"]
    save_group_changes(db, row.id, request, preview=False)
    assert db.query(CategoryMappingRule).filter_by(minor_category="新类").one().target_path == TARGET
    assert not db.query(CategoryMappingRule).filter_by(minor_category="成员乙").first()


def test_stale_batch_and_invalid_order_roll_back_rules(db):
    row = group(db)
    rule(db)
    data = group_workbench(db, row.id)
    request = body(data)
    request.update(minors=["新类"], changes=[dict(source_path=SOURCE, target_path=TARGET, action="map", mode="override", priority=None)], paths=[])
    with pytest.raises(ValueError, match="遗漏"):
        save_group_changes(db, row.id, request, preview=False)
    assert not db.query(CategoryMappingRule).filter_by(minor_category="新类").first()
    assert current_mapping_version(db) == data["version"]
    row.name = "新名称"
    db.commit()
    with pytest.raises(MappingVersionConflict):
        save_group_changes(db, row.id, request, preview=False)


def test_consensus_order_with_different_fields_and_own_order(db):
    group(db)
    a, b, extra = "技术参数.接口.甲", "技术参数.接口.乙", "技术参数.接口.独有"
    for minor, paths in [("成员甲", [b, a]), ("成员乙", [b, a, extra])]:
        db.add(ProductDetailCategoryOrder(major_category=MAJOR, minor_category=minor, paths_json=json.dumps(paths), version=1, global_order_version=0))
    db.commit()
    result = inherited_group_order(db, MAJOR, "新类", [a, b, extra])
    assert result["paths"] == [b, a, extra]
    assert not result["conflict"]
    peer = db.query(ProductDetailCategoryOrder).filter_by(minor_category="成员乙").one()
    peer.paths_json = json.dumps([a, b])
    db.commit()
    assert inherited_group_order(db, MAJOR, "新类", [a, b])["conflict"]
    db.add(ProductDetailCategoryOrder(major_category=MAJOR, minor_category="新类", paths_json=json.dumps([a, b]), version=1, global_order_version=0))
    db.commit()
    assert not inherited_group_order(db, MAJOR, "新类", [a, b])["sources"]


def test_defaults_persist_only_for_first_review_and_legacy_stays_off(db):
    group(db)
    rule(db)
    first = prepare(db)
    assert first["draft"]["apply_group_rules"]
    save_mapping_review_defaults(MappingReviewDefaults(apply_group_rules=False, apply_major_rules=False))
    assert not load_mapping_review_defaults().apply_group_rules
    assert not prepare(db, "new-task")["draft"]["apply_group_rules"]
    assert prepare(db)["draft"]["apply_group_rules"]
    from features.field_review.mapping_review_v5_service import mapping_review_v5_path
    legacy = load_mapping_review("task")
    legacy["draft"].pop("apply_group_rules")
    mapping_review_v5_path("task").write_text(json.dumps(legacy), encoding="utf-8")
    assert not prepare(db)["draft"]["apply_group_rules"]


@pytest.mark.parametrize("priorities", [(None, 1), (1, 2)])
def test_priority_disagreement_is_a_conflict(db, priorities):
    group(db)
    rule(db, priority=priorities[0])
    rule(db, "成员乙", priority=priorities[1])
    assert prepare(db)["new_paths"][0]["group_conflict"]


def test_disabled_local_layer_does_not_override_group_after_rebase(db):
    group(db)
    rule(db)
    rule(db, "新类", target="技术参数.接口.本类")
    commit_changes(db, expected_version=current_mapping_version(db), changes=[{
        "operation": "create_group", "target_path": "技术参数.接口.全局",
        "members": [{"source_path": SOURCE}],
    }])
    review = prepare(db)
    saved = save_mapping_review_draft("task", {**review["draft"], "apply_category_rules": False}, db=db)
    assert next(iter(saved["draft"]["assignments"].values()))["target_path"] == TARGET
    assert saved["new_paths"][0]["current_target_path"] == TARGET


def test_batch_order_projects_each_member_and_stale_member_rejects_everything(db):
    row = group(db)
    rule(db)
    rule(db, "新类")
    data = group_workbench(db, row.id)
    request = body(data)
    request.update(minors=["成员甲", "新类"], paths=data["order"]["paths"])
    result = save_group_changes(db, row.id, request, preview=True)
    assert len(result["order_differences"]) == 2
    assert not db.query(ProductDetailCategoryOrder).count()
    save_group_changes(db, row.id, request, preview=False)
    assert db.query(ProductDetailCategoryOrder).count() == 2
    with pytest.raises(MappingVersionConflict):
        save_group_changes(db, row.id, request, preview=False)


def test_rebase_reuses_snapshots_without_mutating_them_and_refreshes_next_request(db, monkeypatch):
    from features.field_review import mapping_review_v5_service as service

    group(db)
    donor = rule(db)
    prepare(db)
    raw_snapshots, group_snapshots = [], []
    original_runtime, original_group = service.runtime_mapping_snapshot, service.apply_group_snapshot

    def runtime(session):
        snapshot = original_runtime(session)
        raw_snapshots.append((snapshot, deepcopy(snapshot)))
        return snapshot

    def project_group(session, snapshot):
        result = original_group(session, snapshot)
        group_snapshots.append((snapshot, deepcopy(snapshot)))
        return result

    monkeypatch.setattr(service, "runtime_mapping_snapshot", runtime)
    monkeypatch.setattr(service, "apply_group_snapshot", project_group)
    first = service.rebase_mapping_review(db, "task", force_recalculate=True)
    assert len(raw_snapshots) == len(group_snapshots) == 1
    assert all(snapshot == original for snapshot, original in raw_snapshots + group_snapshots)
    assert next(iter(first["draft"]["assignments"].values()))["target_path"] == TARGET

    donor.target_path = "技术参数.接口.新目标"
    donor.target_key = donor.target_path.casefold()
    db.commit()
    second = service.rebase_mapping_review(db, "task", force_recalculate=True)
    assert len(raw_snapshots) == len(group_snapshots) == 2
    assert next(iter(second["draft"]["assignments"].values()))["target_path"] == donor.target_path
    assert all(snapshot == original for snapshot, original in raw_snapshots + group_snapshots)


@pytest.mark.parametrize("change", ["mapping", "group"])
@pytest.mark.parametrize("force", [False, True])
def test_rebase_rejects_changes_during_snapshot_reuse_and_keeps_saved_draft(db, monkeypatch, change, force):
    from features.field_review import mapping_review_v5_service as service

    row = group(db)
    rule(db, "新类")
    prepare(db)
    service.rebase_mapping_review(db, "task", force_recalculate=True)
    path = service.mapping_review_v5_path("task")
    previous = path.read_bytes()
    original_refresh = service._refresh_retained_review

    def refresh(*args, **kwargs):
        result = original_refresh(*args, **kwargs)
        if change == "group":
            row.name = "已更名的小组"
            db.commit()
        else:
            commit_changes(db, expected_version=current_mapping_version(db), changes=[{
                "operation": "create_group", "target_path": "技术参数.接口.新增标准组",
                "members": [{"source_path": "技术参数.接口.新增来源"}],
            }])
        return result

    monkeypatch.setattr(service, "_refresh_retained_review", refresh)
    with pytest.raises(ValueError, match="计算期间映射或分组规则已更新"):
        service.rebase_mapping_review(db, "task", force_recalculate=force)
    assert path.read_bytes() == previous
