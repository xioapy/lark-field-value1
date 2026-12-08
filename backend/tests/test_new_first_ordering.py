from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from database import Base
from models.task import Parameter
from features.field_review.field_ordering_service import _field_order, _insertion_gap, build_order_review, mapped_order_parameters
from features.field_review.global_field_order_service import global_field_order, suggest_global_field_order
from features.detail_catalog.detail_catalog_service import replace_sku_catalog_from_contexts
from schemas.task import SimilarityGroup, SimilarityGroupMember
from features.field_review.similarity_group_service import resolve_parameters


def parameter(name, primary="技术参数", secondary="分组"):
    return Parameter(一级=primary, 二级=secondary, 参数名称=name, 参数值="值")


def test_new_pair_precedence_majority_ties_and_old_fallback():
    sequences = [["B", "A"]] * 30 + [["A", "B"], ["A", "B"], ["B", "A"], ["B", "C"]]
    order, stats = _field_order(["A", "B", "C"], sequences, [1] * 30 + [2, 2, 2, 1])
    assert order == ["A", "B", "C"]
    assert {"other": "B", "source": "new", "before": 2, "after": 1} in stats["A"]["pair_evidence"]
    assert {"other": "C", "source": "old", "before": 1, "after": 0} in stats["B"]["pair_evidence"]
    _, tied = _field_order(["A", "B"], [["A", "B"], ["B", "A"]] + [["A", "B"]] * 20, [2, 2] + [1] * 20)
    assert tied["A"]["pair_evidence"][0]["before"] == tied["A"]["pair_evidence"][0]["after"] == 1
    assert tied["A"]["conflict_evidence"]


def test_gap_new_evidence_cannot_be_outvoted_and_old_breaks_ties():
    gap, scores, _ = _insertion_gap("X", ["A", "B"], [["A", "X"]] + [["X", "A"]] * 20 + [["B", "X"]], [2] + [1] * 21)
    assert gap == 2
    assert scores == [[0, 0], [1, 0], [1, 1]]
    order, stats = _field_order(["A", "B", "C"], [["A", "B"], ["B", "C"]] + [["C", "A"]] * 20, [2, 2] + [1] * 20)
    assert order == ["A", "B", "C"]
    assert any("循环" in reason for reason in stats["C"]["conflict_evidence"])


def test_new_anchor_and_unknown_candidates_and_escaped_global_paths():
    raw = [parameter("B"), parameter("A")]
    contexts = [{"sku": "old", "parameters": [parameter(x) for x in ["A", "X", "B", "C"]],
                 "original_parameters": [parameter(x, primary="旧规格") for x in ["A", "X", "B", "C"]]},
                {"sku": "new", "is_new_version": True, "parameters": raw}]
    result = build_order_review("test", contexts, ordering_mode="task", candidate_paths=["技术参数.分组.Z", "技术参数.新分组.Z", "未知一级.未知二级.Z"])
    group = result["groups"][0]
    assert group["anchor_sku"] == "new"
    assert group["anchor_is_new_version"]
    assert [p for p in result["suggested_paths"] if p in group["anchor_paths"]] == ["技术参数.分组.B", "技术参数.分组.A"]
    assert group["fields"][-1]["path"] == "技术参数.分组.Z"
    assert result["groups"][-2]["secondary"] == "新分组"
    assert result["groups"][-1]["primary"] == "未知一级"
    escaped = build_order_review("test", [{"parameters": [parameter("A", secondary="USB3.0"), parameter("B", secondary="其他")]}], global_order_paths=["技术参数.其他.B", r"技术参数.USB3\.0.A"])
    assert escaped["secondary_anchors"]["技术参数"]["source"] == "task"
    assert escaped["secondary_anchors"]["技术参数"]["sequence"] == ["USB3.0", "其他"]


def test_unseen_items_are_last_at_every_hierarchy_and_observed_conflicts_vote():
    contexts = [
        {"sku": "new-1", "is_new_version": True, "parameters": [
            parameter("B", secondary="基本信息"), parameter("A", secondary="基本信息"),
            parameter("X", secondary="物理特性"),
        ]},
        {"sku": "new-2", "is_new_version": True, "parameters": [
            parameter("A", secondary="基本信息"), parameter("B", secondary="基本信息"),
        ]},
        {"sku": "new-3", "is_new_version": True, "parameters": [
            parameter("A", secondary="基本信息"), parameter("B", secondary="基本信息"),
        ]},
    ]
    result = build_order_review("unseen-last", contexts, ordering_mode="task", candidate_paths=[
        "技术参数.基本信息.Z",
        "技术参数.传输特性.Z",
        "其他一级.其他二级.Z",
    ])
    groups = [(group["primary"], group["secondary"]) for group in result["groups"]]
    assert groups == [
        ("技术参数", "基本信息"),
        ("技术参数", "物理特性"),
        ("技术参数", "传输特性"),
        ("其他一级", "其他二级"),
    ]
    basic = result["groups"][0]
    assert [field["path"] for field in basic["fields"]] == [
        "技术参数.基本信息.A",
        "技术参数.基本信息.B",
        "技术参数.基本信息.Z",
    ]
    assert basic["fields"][-1]["coverage"] == 0
    tied = build_order_review("tie", [
        {"sku": "skeleton", "is_new_version": True, "parameters": [parameter("B"), parameter("A")]},
        {"sku": "other", "is_new_version": True, "parameters": [parameter("A"), parameter("B")]},
    ], ordering_mode="task")
    assert [field["path"] for field in tied["groups"][0]["fields"]] == [
        "技术参数.分组.B", "技术参数.分组.A",
    ]


def test_mapping_to_new_hierarchy_does_not_create_order_evidence():
    contexts = [{
        "sku": "old",
        "parameters": [
            parameter("A", primary="技术参数", secondary="基本信息"),
            parameter("X", primary="业务板卡选配", secondary="板卡说明"),
            parameter("B", primary="接口说明", secondary="接口参数"),
        ],
        "original_parameters": [
            parameter("A", primary="技术参数", secondary="基本信息"),
            parameter("X", primary="技术参数", secondary="板卡说明"),
            parameter("B", primary="接口说明", secondary="接口参数"),
        ],
    }]

    result = build_order_review("mapped-hierarchy", contexts, ordering_mode="task")

    assert result["primary_anchor"]["sequence"] == ["技术参数", "接口说明"]
    assert [group["primary"] for group in result["groups"]] == [
        "技术参数", "接口说明", "业务板卡选配",
    ]
    business = next(group for group in result["groups"] if group["primary"] == "业务板卡选配")
    assert business["fields"][0]["coverage"] == 0


def test_observed_target_keeps_order_from_mapped_synonyms():
    contexts = [
        {
            "sku": "canonical",
            "parameters": [parameter("名称"), parameter("型号")],
            "original_parameters": [parameter("名称"), parameter("型号")],
        },
        {
            "sku": "mapped",
            "parameters": [parameter("名称"), parameter("商品配置"), parameter("型号")],
            "original_parameters": [parameter("商品名称"), parameter("商品配置"), parameter("商品型号")],
        },
    ]

    result = build_order_review("mapped-synonyms", contexts, ordering_mode="task")

    assert result["suggested_paths"] == [
        "技术参数.分组.名称",
        "技术参数.分组.商品配置",
        "技术参数.分组.型号",
    ]
    product = next(
        field for field in result["groups"][0]["fields"]
        if field["path"] == "技术参数.分组.商品配置"
    )
    assert product["coverage"] == 1
    assert {"other": "技术参数.分组.名称", "source": "new", "before": 0, "after": 1} in product["pair_evidence"]
    assert {"other": "技术参数.分组.型号", "source": "new", "before": 1, "after": 0} in product["pair_evidence"]


def test_global_preview_uses_latest_raw_sku_and_does_not_save():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for name, action in [("A", "map"), ("B", "map"), ("Z", "map"), ("删除", "delete")]:
            path = f"技术参数.分组.{name}"
            group = SimilarityGroup(target_path=path, target_key=path.casefold(), action=action, status="active")
            db.add(group)
            db.flush()
            db.add(SimilarityGroupMember(group_id=group.id, source_path=path, source_key=path.casefold(), status="active"))
        old_time = datetime(2026, 1, 1)
        replace_sku_catalog_from_contexts(db, [{"sku": "same", "parameters": [parameter("A"), parameter("B")]}], task_id="old", completed_at=old_time)
        replace_sku_catalog_from_contexts(db, [{"sku": "same", "parameters": [parameter("B"), parameter("删除"), parameter("A"), parameter("端口", primary="接口说明")]}], task_id="new", completed_at=old_time + timedelta(days=1))
        db.commit()
        before = global_field_order(db)
        result = suggest_global_field_order(db)
        assert result["source_sku_count"] == 1
        assert result["review"]["new_version_sku_count"] == 1
        assert result["selected_paths"] == ["技术参数.分组.B", "技术参数.分组.A", "技术参数.分组.Z"]
        assert global_field_order(db) == before


def test_mapping_winner_retains_original_position_and_path_corrections():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        snapshot = {"path_corrections": {"技术参数.分组.错字": "技术参数.分组.B"}, "members": [
            {"id": name, "group_id": target, "source_key": f"技术参数.分组.{name}".casefold(), "priority": priority,
             "target_key": f"技术参数.分组.{target}".casefold(), "target_path": f"技术参数.分组.{target}", "action": "map"}
            for name, target, priority in [("旧A", "A", 2), ("B", "B", None), ("A", "A", None)]
        ]}
        raw = [parameter("旧A"), parameter("错字"), parameter("A")]
        result = resolve_parameters(db, raw, snapshot=snapshot)
        assert not result.collisions
        assert [item.参数名称 for item in mapped_order_parameters(raw, result, snapshot)] == ["B", "A"]
