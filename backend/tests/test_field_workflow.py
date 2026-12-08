from pathlib import Path
import json
import asyncio
from datetime import datetime
from types import SimpleNamespace

import openpyxl
import pytest

from models.task import Parameter
from features.review_data.field_import_workbook import (
    EVIDENCE_SHEET,
    REVIEW_SHEET,
    FieldImportData,
    ImportField,
    ImportRecord,
    read_field_import_workbook,
    write_field_import_workbook,
    write_field_review_workbook,
)
from features.field_review.field_ordering_service import (
    _field_order,
    build_order_review,
    complete_order_review,
    is_new_version,
    load_order_review,
    save_order_review,
)
from features.workflow.field_workflow_executor import FieldWorkflowExecutor, _approved_export_contexts, _exportable_contexts
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from api import tasks as task_api
from database import Base, get_db
from schemas.task import DetailSkuParameter, SimilarityGroup, Task, TaskConfigSnapshot, TaskStep
from features.field_review.global_field_order_service import generate_global_field_order_draft, global_field_order


def _parameter(name: str, value: str = "值", secondary: str = "基本信息") -> Parameter:
    return Parameter(一级="技术参数", 二级=secondary, 参数名称=name, 参数值=value)


def test_field_order_uses_all_sku_votes_and_exposes_evidence(tmp_path: Path):
    contexts = [
        {"parameters": [_parameter("型号"), _parameter("尺寸"), _parameter("功耗")]},
        {"parameters": [_parameter("型号"), _parameter("功耗"), _parameter("尺寸")]},
        {"parameters": [_parameter("型号"), _parameter("尺寸")]},
    ]

    payload = build_order_review("task-1", contexts)

    fields = payload["groups"][0]["fields"]
    assert [item["path"] for item in fields] == [
        "技术参数.基本信息.型号",
        "技术参数.基本信息.尺寸",
        "技术参数.基本信息.功耗",
    ]
    by_path = {item["path"]: item for item in fields}
    assert by_path["技术参数.基本信息.型号"]["coverage"] == 3
    assert by_path["技术参数.基本信息.尺寸"]["conflict_evidence"]

    path = tmp_path / "order.json"
    save_order_review(path, payload)
    completed = complete_order_review(path, [item["path"] for item in reversed(fields)])
    assert completed["status"] == "completed"
    assert completed["manual_override_groups"] == [
        {"primary": "技术参数", "secondary": "基本信息"}
    ]


def test_hierarchical_anchors_are_selected_per_level_and_conflicts_are_voted():
    def parameter(primary: str, secondary: str, name: str) -> Parameter:
        return Parameter(一级=primary, 二级=secondary, 参数名称=name, 参数值="值")

    contexts = [
        {
            "sku": "SKU-A",
            "parameters": [
                parameter("一级甲", "二级一", "A"),
                parameter("一级甲", "二级一", "B"),
                parameter("一级甲", "二级二", "X"),
                parameter("一级乙", "二级三", "Y"),
            ],
        },
        {
            "sku": "SKU-B",
            "parameters": [
                parameter("一级甲", "二级二", "X"),
                parameter("一级甲", "二级一", "B"),
                parameter("一级甲", "二级一", "A"),
                parameter("一级甲", "二级四", "Z"),
            ],
        },
        {
            "sku": "SKU-C",
            "parameters": [
                parameter("一级甲", "二级一", "A"),
                parameter("一级甲", "二级一", "C"),
                parameter("一级甲", "二级一", "B"),
                parameter("一级甲", "二级一", "D"),
            ],
        },
        {
            "sku": "SKU-D",
            "parameters": [
                parameter("一级甲", "二级一", "B"),
                parameter("一级甲", "二级一", "E"),
                parameter("一级甲", "二级一", "A"),
            ],
        },
        {
            "sku": "SKU-E",
            "parameters": [
                parameter("一级甲", "二级一", "B"),
                parameter("一级甲", "二级一", "E"),
                parameter("一级甲", "二级一", "A"),
            ],
        },
    ]

    payload = build_order_review("hierarchical", contexts)

    assert payload["version"] == 6
    assert payload["primary_anchor"]["sku"] == "SKU-A"
    assert payload["primary_anchor"]["sequence"] == ["一级甲", "一级乙"]
    assert payload["secondary_anchors"]["一级甲"]["sku"] == "SKU-B"
    assert payload["secondary_anchors"]["一级甲"]["sequence"] == [
        "二级一", "二级二", "二级四",
    ]
    assert [
        group["secondary"] for group in payload["groups"]
        if group["primary"] == "一级甲"
    ] == ["二级一", "二级二", "二级四"]

    group = next(
        item for item in payload["groups"]
        if (item["primary"], item["secondary"]) == ("一级甲", "二级一")
    )
    assert group["anchor_sku"] == "SKU-C"
    assert group["anchor_paths"] == [
        "一级甲.二级一.B",
        "一级甲.二级一.A",
        "一级甲.二级一.C",
        "一级甲.二级一.D",
    ]
    final_paths = [item["path"] for item in group["fields"]]
    assert [path for path in final_paths if path in group["anchor_paths"]] == group["anchor_paths"]
    extra = next(item for item in group["fields"] if item["path"] == "一级甲.二级一.E")
    assert extra["order_origin"] == "voted"
    assert isinstance(extra["insertion_gap"], int)


def test_global_order_does_not_replace_sku_anchor():
    paths = [
        "技术参数.基本信息.型号",
        "技术参数.基本信息.功耗",
    ]
    payload = build_order_review(
        "global-anchor",
        [{"parameters": [_parameter("功耗"), _parameter("型号")]}],
        ordering_mode="global",
        global_order_paths=paths,
        global_order_version=4,
    )

    group = payload["groups"][0]
    assert payload["ordering_mode"] == "global"
    assert payload["global_order_version"] == 4
    assert payload["global_anchor_paths"] == []
    assert group["anchor_source"] == "task"
    assert group["anchor_paths"] == paths[::-1]
    assert payload["suggested_paths"] == paths[::-1]


def test_new_version_votes_take_precedence_and_are_auditable():
    ordered, stats = _field_order(
        ["型号", "功耗"],
        [["型号", "功耗"], ["型号", "功耗"], ["功耗", "型号"]],
        [1, 1, 3],
    )

    assert ordered == ["功耗", "型号"]
    assert stats["功耗"]["coverage"] == 3
    assert stats["功耗"]["new_version_coverage"] == 1
    assert stats["功耗"]["pair_evidence"] == [{"other": "型号", "source": "new", "before": 1, "after": 0}]
    assert is_new_version([
        Parameter(一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值="M"),
        Parameter(一级="接口说明", 二级="接口", 参数名称="端口", 参数值="GE"),
    ])


def test_anchor_tie_prefers_more_downstream_content_then_more_non_empty_values():
    contexts = [
        {
            "sku": "SKU-A",
            "parameters": [
                Parameter(一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值=""),
                Parameter(一级="技术参数", 二级="接口", 参数名称="数量", 参数值="1"),
            ],
        },
        {
            "sku": "SKU-B",
            "parameters": [
                Parameter(一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值="M"),
                Parameter(一级="技术参数", 二级="接口", 参数名称="数量", 参数值="1"),
                Parameter(一级="技术参数", 二级="接口", 参数名称="类型", 参数值="E1"),
            ],
        },
    ]

    payload = build_order_review("tie", contexts)

    assert payload["secondary_anchors"]["技术参数"]["sku"] == "SKU-B"
    basic = next(group for group in payload["groups"] if group["secondary"] == "基本信息")
    assert basic["anchor_sku"] == "SKU-B"


def test_load_order_review_rejects_old_versions(tmp_path: Path):
    path = tmp_path / "legacy-order.json"
    path.write_text(json.dumps({"version": 1, "groups": []}), encoding="utf-8")

    with pytest.raises(ValueError, match="格式无效"):
        load_order_review(path)


def test_order_review_accepts_reordering_whole_secondary_groups(tmp_path: Path):
    payload = build_order_review("secondary-order", [{"parameters": [
        Parameter(一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值="M1"),
        Parameter(一级="技术参数", 二级="接口", 参数名称="端口", 参数值="GE"),
    ]}])
    path = tmp_path / "secondary-order.json"
    save_order_review(path, payload)

    reversed_groups = [
        item["path"]
        for group in reversed(payload["groups"])
        for item in group["fields"]
    ]
    completed = complete_order_review(path, reversed_groups)

    assert completed["final_paths"] == reversed_groups


def test_import_workbook_roundtrip_and_review_columns(tmp_path: Path):
    data = FieldImportData(
        table_id="tbl1",
        table_name="PDH光端机",
        view_id="vew1",
        view_name="全部SKU",
        sku_field="商品编号",
        lark_url="https://example.feishu.cn/base/test?table=tbl1&view=vew1",
        source_task_id="task-1",
        fields=[
            ImportField("技术参数", "基本信息", "型号", "BY-01", coverage=2),
            ImportField("技术参数", "基本信息", "功耗", "10W", is_new=True, reference_value="10W"),
        ],
        records=[
            ImportRecord("rec1", "SKU-1", {
                "技术参数.基本信息.型号": "BY-01",
                "技术参数.基本信息.功耗": "参考:10W",
            }),
        ],
    )
    import_path = write_field_import_workbook(data, tmp_path / "import.xlsx")
    restored = read_field_import_workbook(import_path)
    assert restored.table_id == "tbl1"
    assert restored.fields[1].is_new is True
    assert restored.records[0].values["技术参数.基本信息.功耗"] == "参考:10W"

    sku_review = write_field_review_workbook(data, tmp_path / "sku-review.xlsx", include_flags=False)
    workbook = openpyxl.load_workbook(sku_review, data_only=True)
    try:
        assert [cell.value for cell in workbook[REVIEW_SHEET][1]] == ["一级", "二级", "参数名称", "参数值"]
        assert EVIDENCE_SHEET in workbook.sheetnames
    finally:
        workbook.close()


def test_sku_export_uses_approved_values_when_extraction_cache_is_partial():
    model = _parameter("型号", "M1").model_dump()
    name = _parameter("名称", "产品甲").model_dump()
    cached = [{"table_id": "tbl1", "view_id": "vew1", "record_id": "rec1", "sku": "SKU-1",
               "parameters": [model]}]
    approved = [{**cached[0], "parameters": [model, name]}]
    contexts = _approved_export_contexts({"contexts": approved}, cached)
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task_id = "task-1"
    executor.task = SimpleNamespace(lark_url="https://example.feishu.cn/base/test")
    paths = ["技术参数.基本信息.型号", "技术参数.基本信息.名称"]
    order = {"final_paths": paths, "groups": [{"fields": [{"path": path} for path in paths]}]}

    data = executor._sku_import_data(cached, contexts, order)

    assert data.records[0].values == {
        "技术参数.基本信息.型号": "M1",
        "技术参数.基本信息.名称": "产品甲",
    }
    assert len(cached[0]["parameters"]) == 1
    with pytest.raises(ValueError, match="字段排序遗漏"):
        executor._sku_import_data(cached, contexts, {**order, "final_paths": paths[:1]})


def test_sku_export_excludes_contexts_without_extraction_results():
    ready = {"table_id": "tbl1", "view_id": "vew1", "record_id": "rec-ready", "sku": "SKU-1", "parameters": []}
    ignored = {"table_id": "tbl1", "view_id": "vew1", "record_id": "rec-ignored", "sku": "SKU-2", "parameters": []}
    processed = [ready]
    export_sources = _exportable_contexts([ready, ignored], processed)
    contexts = _approved_export_contexts({"contexts": processed}, export_sources)
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task_id = "task-1"
    executor.task = SimpleNamespace(lark_url="https://example.feishu.cn/base/test")

    data = executor._sku_import_data(export_sources, contexts, {"final_paths": [], "groups": []})

    assert [record.record_id for record in data.records] == ["rec-ready"]


def test_sku_export_rejects_review_for_a_different_record():
    cached = [{"table_id": "tbl1", "view_id": "vew1", "record_id": "rec1", "sku": "SKU-1"}]
    approved = [{**cached[0], "record_id": "rec2"}]
    with pytest.raises(ValueError, match="当前 SKU 清单不一致"):
        _approved_export_contexts({"contexts": approved}, cached)
    cached[0]["parameters"] = [_parameter("型号").model_dump()]
    with pytest.raises(ValueError, match="当前 SKU 清单不一致"):
        _approved_export_contexts({"contexts": [{**cached[0], "parameters": []}]}, cached)


def test_additional_merge_uses_current_sku_fields_as_the_only_new_field_boundary():
    data = FieldImportData(
        table_id="tbl1",
        table_name="设备",
        view_id="vew1",
        view_name="全部",
        sku_field="商品编号",
        fields=[
            # 审核统计可以没有示例值，但该完整路径仍来自当前 SKU 映射。
            ImportField("技术参数", "基本信息", "型号"),
            ImportField("技术参数", "基本信息", "尺寸", "1U"),
            ImportField("技术参数", "电源", "电压", "220V"),
        ],
        records=[
            ImportRecord("rec1", "SKU-1", {
                "技术参数.基本信息.型号": "M1",
                "技术参数.基本信息.尺寸": "1U",
                "技术参数.电源.电压": "220V",
            }),
            ImportRecord("rec2", "SKU-2", {
                "技术参数.基本信息.型号": "M2",
                "技术参数.基本信息.尺寸": "2U",
                "技术参数.电源.电压": "110V",
            }),
        ],
    )

    FieldWorkflowExecutor._merge_additional(data, [
        _parameter("型号", "通用型号"),
        _parameter("重量", "2kg"),
    ])

    assert [item.path for item in data.fields] == [
        "技术参数.基本信息.型号",
        "技术参数.基本信息.尺寸",
        "技术参数.基本信息.重量",
        "技术参数.电源.电压",
    ]
    assert data.records[0].values["技术参数.基本信息.型号"] == "M1"
    assert data.records[1].values["技术参数.基本信息.型号"] == "M2"
    assert data.records[0].values["技术参数.基本信息.重量"] == "参考:2kg"
    assert data.records[1].values["技术参数.基本信息.重量"] == "参考:2kg"
    existing = next(item for item in data.fields if item.name == "型号")
    new_field = next(item for item in data.fields if item.name == "重量")
    assert existing.is_new is False
    assert existing.reference_value == ""
    assert existing.sample_value == ""
    assert all(not value.startswith("参考:") for value in (
        data.records[0].values[existing.path],
        data.records[1].values[existing.path],
    ))
    assert new_field.is_new is True
    assert new_field.reference_value == "2kg"


def test_import_fill_reconciles_new_field_colors_across_grid_views(monkeypatch):
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task = SimpleNamespace(lark_url="https://example.feishu.cn/base/app-test")
    data = FieldImportData(
        table_id="tbl1", table_name="设备", view_id="vew1", view_name="全部",
        sku_field="商品编号",
        fields=[
            ImportField("技术参数", "基本信息", "型号"),
            ImportField("技术参数", "基本信息", "功耗", is_new=True),
        ],
        records=[ImportRecord("rec1", "SKU-1")],
    )
    received = {}

    class Client:
        def list_fields(self, *_args):
            return [
                {"field_name": "技术参数.基本信息.型号", "field_id": "fld-old"},
                {"field_name": "技术参数.基本信息.功耗", "field_id": "fld-new"},
            ]

        def list_views(self, *_args):
            return [
                {"id": "vew-grid", "name": "表格", "type": "grid"},
                {"id": "vew-kanban", "name": "看板", "type": "kanban"},
            ]

    class ColorService:
        def reconcile_table_colors(self, base_url, table_id, views, fields, color_token):
            received.update(
                base_url=base_url, table_id=table_id, views=views,
                fields=fields, color_token=color_token,
            )
            return [
                {"action": "apply", "field_name": "技术参数.基本信息.功耗"},
                {"action": "remove", "field_name": "技术参数.基本信息.型号"},
            ]

    monkeypatch.setattr("features.workflow.field_workflow_executor.ColorService", ColorService)

    assert executor._reconcile_import_field_colors(Client(), "app-test", data) == {
        "applied": 1, "removed": 1, "errors": [],
    }
    assert received["views"] == [{"view_id": "vew-grid", "view_name": "表格"}]
    assert received["fields"] == [
        ("fld-old", "技术参数.基本信息.型号", False),
        ("fld-new", "技术参数.基本信息.功耗", True),
    ]


@pytest.mark.asyncio
async def test_import_fill_color_reconciliation_runs_playwright_work_in_worker_thread(monkeypatch):
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task = SimpleNamespace(lark_url="https://example.feishu.cn/base/app-test")
    data = FieldImportData(
        table_id="tbl1", table_name="设备", view_id="vew1", view_name="全部",
        sku_field="商品编号",
        fields=[ImportField("技术参数", "基本信息", "功耗", is_new=True)],
        records=[ImportRecord("rec1", "SKU-1")],
    )
    worker_thread = False

    class Client:
        def list_fields(self, *_args):
            return [{"field_name": "技术参数.基本信息.功耗", "field_id": "fld-new"}]

        def list_views(self, *_args):
            return [{"id": "vew-grid", "name": "表格", "type": "grid"}]

    class ColorService:
        def reconcile_table_colors(self, *_args):
            nonlocal worker_thread
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                worker_thread = True
            return [{"action": "apply", "field_name": "技术参数.基本信息.功耗"}]

    monkeypatch.setattr("features.workflow.field_workflow_executor.ColorService", ColorService)

    assert await executor._reconcile_import_field_colors_in_worker(Client(), "app-test", data) == {
        "applied": 1, "removed": 0, "errors": [],
    }
    assert worker_thread is True


def test_import_fill_fills_remaining_blank_cells_with_dash_and_verifies():
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    data = FieldImportData(
        table_id="tbl1", table_name="设备", view_id="vew1", view_name="全部",
        sku_field="商品编号",
        fields=[
            ImportField("技术参数", "基本信息", "型号"),
            ImportField("技术参数", "基本信息", "功耗"),
            ImportField("技术参数", "基本信息", "数量"),
        ],
        records=[ImportRecord("rec1", "SKU-1"), ImportRecord("rec2", "SKU-2")],
    )
    values = {
        "rec1": {"技术参数.基本信息.型号": "M1", "技术参数.基本信息.功耗": ""},
        "rec2": {"技术参数.基本信息.型号": None, "技术参数.基本信息.数量": 0},
    }

    class Client:
        def __init__(self):
            self.updates = []

        def list_records(self, *_args, **_kwargs):
            return [
                {"record_id": record_id, "fields": dict(fields)}
                for record_id, fields in values.items()
            ]

        def batch_update_records(self, _base_token, _table_id, updates):
            self.updates.append(updates)
            for record_id, fields in updates.items():
                values[record_id].update(fields)

    client = Client()

    assert executor._fill_import_empty_values(client, "app-test", data) == {
        "filled": 4, "protected": 0,
    }
    assert client.updates == [{
        "rec1": {
            "技术参数.基本信息.功耗": "-",
            "技术参数.基本信息.数量": "-",
        },
        "rec2": {
            "技术参数.基本信息.型号": "-",
            "技术参数.基本信息.功耗": "-",
        },
    }]
    assert values["rec2"]["技术参数.基本信息.数量"] == 0


def _client() -> TestClient:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.dependency_overrides[get_db] = override_db
    app.include_router(task_api.router)
    return TestClient(app)


@pytest.mark.parametrize("scoped", [False, True])
def test_task_order_confirmation_commits_global_order(tmp_path: Path, monkeypatch, scoped):
    monkeypatch.setattr("features.workflow.field_workflow_executor.settings.TASKS_DIR", tmp_path)
    monkeypatch.setattr(task_api, "execute_task_background", lambda _task_id: None)
    client = _client()
    task_id = client.post("/api/tasks", json={
        "name": "全局排序确认",
        "task_type": "sku_field_review",
        "lark_url": "https://example.feishu.cn/base/test?table=tbl1&view=vew1",
        "fill_config": {"tables": [{"table_id": "tbl1", "view_id": "vew1"}]},
    }).json()["id"]
    dependency = client.app.dependency_overrides[get_db]
    paths = [f"技术参数.基本信息.{name}" for name in ["A", "B", "C", "D"]]
    parameters = [_parameter(name) for name in ["A", "B", "C", "D"]]
    db = next(dependency())
    try:
        task = db.get(Task, task_id)
        task.status = "awaiting_review"
        db.add_all([
            SimilarityGroup(target_path=path, target_key=path.casefold(), action="map", status="active")
            for path in paths
        ])
        if scoped:
            from schemas.task import SimilarityGroupMember, CategoryMappingRule
            db.flush()
            for group in db.query(SimilarityGroup).all():
                db.add(SimilarityGroupMember(group_id=group.id, source_path=group.target_path,
                                            source_key=group.target_key, is_canonical=True, status="active"))
            for path in paths[2:]:
                db.add(CategoryMappingRule(major_category="光模块", minor_category="25G", source_path=path,
                                           source_key=path.casefold(), target_path=path, target_key=path.casefold(),
                                           mode="override", action="map", status="active"))
        db.commit()
        if scoped:
            from features.field_review.similarity_group_service import runtime_mapping_snapshot
            (tmp_path / f"{task_id}_mapping_review_v5.json").write_text(json.dumps({
                "status": "completed", "mapping_snapshot": runtime_mapping_snapshot(db), "contexts": [{
                    "sku": "SKU-1", "major_category": "光模块", "minor_category": "25G",
                    "parameters": [item.model_dump() for item in parameters],
                }],
            }), encoding="utf-8")
        generated = generate_global_field_order_draft(db, trigger_task_id=task_id, current_contexts=[{
            "sku": "SKU-1", "parameters": parameters,
        }])
        draft = generated["draft"]
    finally:
        db.close()
    review = build_order_review(
        task_id, [{"sku": "SKU-1", "parameters": parameters}],
        ordering_mode="global", global_order_paths=generated["selected_paths"],
        global_order_version=draft["base_order_version"],
    )
    review.update({
        "global_mapping_version": draft["mapping_version"],
        "global_draft_revision": draft["revision"],
    })
    save_order_review(tmp_path / f"{task_id}_field_order_review.json", review)
    payload = {
        "final_paths": list(reversed(paths)),
        "global_order_version": draft["base_order_version"],
        "global_mapping_version": draft["mapping_version"],
        "global_draft_revision": draft["revision"],
    }

    if scoped:
        from features.workflow.field_workflow_executor import order_scope_metadata
        db = next(dependency())
        try:
            metadata = order_scope_metadata(db, task_id)
            assert metadata["global_save_paths"] == paths[:2]
            assert metadata["category_orders"][0]["paths"] == paths[2:]
        finally:
            db.close()
        assert client.post(f"/api/tasks/{task_id}/order-review/complete", json=payload).status_code == 409
        payload["category_order_versions"] = {"光模块\u001f25G": 0}
    stale = client.post(
        f"/api/tasks/{task_id}/order-review/complete",
        json={**payload, "global_draft_revision": draft["revision"] + 1},
    )
    assert stale.status_code == 409
    assert client.post(f"/api/tasks/{task_id}/order-review/complete", json=payload).status_code == 200
    db = next(dependency())
    try:
        assert global_field_order(db)["selected_paths"] == ([paths[1], paths[0], *paths[2:]] if scoped else list(reversed(paths)))
        if scoped:
            from features.product_detail.product_detail_service import load_category_order
            saved = load_category_order(db, "光模块", "25G")
            assert saved["version"] == 1
            assert saved["paths"] == list(reversed(paths))
            assert load_category_order(db, "光模块", "25G", paths)["paths"] == [paths[3], paths[2], paths[0], paths[1]]
        assert db.get(Task, task_id).status == "running"
    finally:
        db.close()


def test_new_task_types_and_parent_artifact_continuation(tmp_path: Path):
    client = _client()
    sku = client.post("/api/tasks", json={
        "name": "SKU字段",
        "task_type": "sku_field_review",
        "lark_url": "https://example.feishu.cn/base/test?table=tbl1&view=vew1",
        "fill_config": {
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "图片路径",
        },
    })
    assert sku.status_code == 200
    sku_payload = sku.json()
    assert [item["step"] for item in sku_payload["steps"]] == [
        "read_records", "image_process", "extract", "review_mappings",
        "review_order", "generate_artifacts",
    ]

    dependency = client.app.dependency_overrides[get_db]
    db = next(dependency())
    try:
        source = db.query(Task).filter(Task.id == sku_payload["id"]).one()
        source.status = "completed"
        import_path = tmp_path / "source.xlsx"
        write_field_import_workbook(FieldImportData(
            table_id="tbl1", table_name="设备", view_id="vew1", view_name="全部",
            sku_field="商品编号", lark_url=source.lark_url or "",
            fields=[ImportField("技术参数", "基本信息", "型号")],
            records=[ImportRecord("rec1", "SKU-1", {})],
        ), import_path)
        result_path = tmp_path / "result.json"
        result_path.write_text(json.dumps({"fill_import_artifact": str(import_path)}), encoding="utf-8")
        source.result_file = str(result_path)
        db.commit()
    finally:
        db.close()

    add_file = tmp_path / "新增.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(["一级", "二级", "参数名称", "参数值"])
    sheet.append(["技术参数", "基本信息", "重量", "2kg"])
    workbook.save(add_file)
    additional = client.post("/api/tasks", json={
        "name": "新增字段",
        "task_type": "additional_field_review",
        "source_task_id": sku_payload["id"],
        "add_field_file": str(add_file),
    })
    assert additional.status_code == 200
    assert additional.json()["lark_url"] == sku_payload["lark_url"]
    assert additional.json()["source_task_id"] == sku_payload["id"]
    assert [item["step"] for item in additional.json()["steps"]] == [
        "read_import", "review_mappings", "merge_additional", "generate_artifacts",
    ]


def test_sku_field_review_can_return_to_mapping_and_order(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    monkeypatch.setattr("features.workflow.field_workflow_executor.settings.TASKS_DIR", tmp_path)
    client = _client()
    created = client.post("/api/tasks", json={
        "name": "可返回 SKU 字段审核",
        "task_type": "sku_field_review",
        "lark_url": "https://example.feishu.cn/base/test?table=tbl1&view=vew1",
        "fill_config": {
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "图片路径",
        },
    })
    assert created.status_code == 200
    task_id = created.json()["id"]

    dependency = client.app.dependency_overrides[get_db]
    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == task_id).one()
        task.status = "awaiting_review"
        for step in db.query(TaskStep).filter(TaskStep.task_id == task_id):
            if step.step == "review_mappings":
                step.status, step.progress = "completed", 100
            elif step.step == "review_order":
                step.status, step.progress = "awaiting_review", 0
        db.commit()
    finally:
        db.close()

    mapping_path = tmp_path / f"{task_id}_mapping_review_v5.json"
    mapping_path.write_text(json.dumps({
        "task_id": task_id,
        "status": "completed",
        "base_version": 7,
        "draft": {"assignments": {"技术参数.基本信息.型号": {"target_path": "技术参数.基本信息.型号"}}, "priorities": {}, "field_actions": {}},
        "mapping_snapshot": {"version": 7, "members": {}},
    }, ensure_ascii=False), encoding="utf-8")
    order_path = tmp_path / f"{task_id}_field_order_review.json"
    order = build_order_review(task_id, [{"parameters": [_parameter("型号"), _parameter("功耗")]}])
    save_order_review(order_path, order)

    returned_mapping = client.post(f"/api/tasks/{task_id}/order-review/return-to-mapping")
    assert returned_mapping.status_code == 200
    assert json.loads(mapping_path.read_text(encoding="utf-8"))["status"] == "pending"
    assert json.loads(mapping_path.read_text(encoding="utf-8"))["base_version"] == returned_mapping.json()["base_version"]
    assert not order_path.exists()
    assert list(tmp_path.glob(f"{task_id}_field_order_review_before_mapping_return_*.json"))
    task_after_mapping = client.get(f"/api/tasks/{task_id}").json()
    assert task_after_mapping["mapping_review"]["status"] == "pending"
    assert task_after_mapping["order_review"] is None

    mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
    mapping["status"] = "completed"
    mapping_path.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
    save_order_review(order_path, order)
    complete_order_review(order_path, list(reversed(order["suggested_paths"])))
    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == task_id).one()
        task.status = "completed"
        db.add(DetailSkuParameter(
            sku="SKU-1",
            position=1,
            source_path="技术参数.基本信息.型号",
            parameter_value="上次已审核值",
            source_task_id=task_id,
            source_completed_at=datetime.now(),
        ))
        db.commit()
    finally:
        db.close()

    returned_order = client.post(f"/api/tasks/{task_id}/field-review/return-to-order")
    assert returned_order.status_code == 200
    assert returned_order.json()["task_status"] == "awaiting_review"
    assert returned_order.json()["order_review"]["status"] == "pending"
    reopened_order = load_order_review(order_path)
    assert reopened_order["status"] == "pending"
    assert reopened_order["final_paths"] == list(reversed(order["suggested_paths"]))
    task_after_order = client.get(f"/api/tasks/{task_id}").json()
    assert task_after_order["status"] == "awaiting_review"
    assert task_after_order["order_review"]["status"] == "pending"
    db = next(dependency())
    try:
        assert db.query(DetailSkuParameter).filter_by(sku="SKU-1").one().parameter_value == "上次已审核值"
    finally:
        db.close()

    complete_order_review(order_path, list(reversed(order["suggested_paths"])))
    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == task_id).one()
        task.status = "completed"
        db.commit()
    finally:
        db.close()
    repeated_completion = client.post(
        f"/api/tasks/{task_id}/order-review/complete",
        json={"final_paths": list(reversed(order["suggested_paths"]))},
    )
    assert repeated_completion.status_code == 200
    assert repeated_completion.json()["already_completed"] is True


@pytest.mark.parametrize("task_type", ["sku_field_review", "fill_parameters"])
def test_failed_mapping_can_be_reopened_for_field_correction(tmp_path: Path, monkeypatch, task_type: str):
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    client = _client()
    created = client.post("/api/tasks", json={
        "name": "失败后返回映射",
        "task_type": task_type,
        "lark_url": "https://example.feishu.cn/base/test?table=tbl1&view=vew1",
        "fill_config": {"tables": [{"table_id": "tbl1", "view_id": "vew1"}]},
    })
    assert created.status_code == 200
    task_id = created.json()["id"]
    mapping_path = tmp_path / f"{task_id}_mapping_review_v5.json"
    mapping_path.write_text(json.dumps({
        "task_id": task_id, "status": "completed", "base_version": 7,
        "draft": {"assignments": {}, "priorities": {}, "field_actions": {}},
        "mapping_snapshot": {"version": 7, "members": {}},
    }, ensure_ascii=False), encoding="utf-8")

    dependency = client.app.dependency_overrides[get_db]
    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == task_id).one()
        task.status = "failed"
        for step in db.query(TaskStep).filter(TaskStep.task_id == task_id):
            if step.step == "review_mappings":
                step.status = "completed"
            elif step.step == "prepare_fields":
                step.status, step.error = "failed", "缺少已确认的字段处理动作"
        db.commit()
    finally:
        db.close()

    response = client.post(f"/api/tasks/{task_id}/mapping-review/reopen-after-failure")
    assert response.status_code == 200
    payload = client.get(f"/api/tasks/{task_id}").json()
    assert payload["status"] == "awaiting_review"
    assert payload["mapping_review"]["status"] == "pending"
    assert next(item for item in payload["steps"] if item["step"] == "review_mappings")["status"] == "awaiting_review"


def test_mapping_resume_error_marks_awaiting_step_failed(monkeypatch):
    client = _client()
    created = client.post("/api/tasks", json={
        "name": "映射恢复异常",
        "task_type": "sku_field_review",
        "lark_url": "https://example.feishu.cn/base/test?table=tbl1&view=vew1",
        "fill_config": {"tables": [{"table_id": "tbl1", "view_id": "vew1"}]},
    })
    task_id = created.json()["id"]
    dependency = client.app.dependency_overrides[get_db]
    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == task_id).one()
        task.status = "running"
        step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "review_mappings").one()
        step.status = "awaiting_review"
        db.commit()
    finally:
        db.close()

    async def fail_after_mapping(*_args, **_kwargs):
        raise RuntimeError("映射恢复失败")

    monkeypatch.setattr("features.value_fill.fill_parameter_executor.SessionLocal", lambda: next(dependency()))
    monkeypatch.setattr(FieldWorkflowExecutor, "_run_sku_review", fail_after_mapping)
    asyncio.run(FieldWorkflowExecutor(task_id).run())

    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == task_id).one()
        step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "review_mappings").one()
        assert task.status == "failed"
        assert step.status == "failed"
        assert step.error == "映射恢复失败"
    finally:
        db.close()


def test_import_fill_checks_created_fields_in_one_batch(monkeypatch):
    from features.workflow import field_workflow_executor as module

    data = FieldImportData(
        table_id="tbl1", table_name="数据表", view_id="vew1", view_name="视图", sku_field="商品编号",
        fields=[ImportField("参数", "基本", f"字段{index}") for index in range(3)], records=[],
    )
    calls = 0
    created = {}

    class FakeClient:
        def resolve_url(self, _url):
            return {"base_token": "base1", "table_id": "tbl1", "view_id": "vew1"}

        def list_fields(self, _base, _table):
            nonlocal calls
            calls += 1
            return [] if calls == 1 else [{"field_id": value} for value in created.values()]

        def create_text_field(self, _base, _table, name):
            created[name] = f"id-{len(created)}"
            return created[name]

    class StopAfterFields(Exception):
        pass

    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task = SimpleNamespace(lark_url="https://example.feishu.cn/base/base1")
    executor.db = object()
    executor._ensure_active = lambda: None
    executor._step = lambda *args: None

    async def stop_after_fields(*_args):
        raise StopAfterFields

    executor._reconcile_import_field_colors_in_worker = stop_after_fields
    monkeypatch.setattr(module, "LarkClient", FakeClient)
    monkeypatch.setattr(module, "_source_import_path", lambda *_args: Path("unused.xlsx"))
    monkeypatch.setattr(module, "read_field_import_workbook", lambda _path: data)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)

    with pytest.raises(StopAfterFields):
        asyncio.run(executor._run_import_fill({}))
    assert len(created) == 3
    assert calls == 2


def test_partial_order_merge_keeps_unseen_fields_and_secondary_blocks():
    from features.field_review.field_ordering_service import merge_field_order
    base = ["参数.A.a1", "参数.A.a2", "参数.B.b1", "参数.B.b2", "参数.C.c1"]
    assert merge_field_order(base, ["参数.B.b1", "参数.A.a2", "参数.A.a1"]) == [
        "参数.B.b1", "参数.B.b2", "参数.A.a2", "参数.A.a1", "参数.C.c1",
    ]


@pytest.mark.parametrize("scoped", ["", "minor", "major"])
def test_order_remap_uses_latest_rules_and_preserves_task_choices(tmp_path, monkeypatch, scoped):
    from schemas.task import CategoryMappingRule
    from features.field_review.similarity_group_service import commit_changes, current_mapping_version, runtime_mapping_snapshot

    monkeypatch.setattr("features.workflow.field_workflow_executor.settings.TASKS_DIR", tmp_path)
    client = _client()
    task_id = client.post("/api/tasks", json={
        "name": "重新映射测试", "task_type": "sku_field_review",
        "lark_url": "https://example.feishu.cn/base/test?table=tbl1&view=vew1",
        "fill_config": {"tables": [{"table_id": "tbl1", "view_id": "vew1"}], "sku_field": "商品编号", "path_field": "图片路径"},
    }).json()["id"]
    db = next(client.app.dependency_overrides[get_db]())
    mapping_path = tmp_path / f"{task_id}_mapping_review_v5.json"
    order_path = tmp_path / f"{task_id}_field_order_review.json"
    old_target = "技术参数.基本信息.旧目标"
    new_target = "技术参数.技术参数.工作温度"
    try:
        task = db.get(Task, task_id)
        task.status = "awaiting_review"
        db.commit()
        commit_changes(db, expected_version=current_mapping_version(db), changes=[{
            "operation": "create_group", "target_path": old_target,
            "members": [{"source_path": "技术参数.基本信息.型号"}],
        }])
        snapshot = runtime_mapping_snapshot(db)
        snapshot["discarded_source_paths"] = ["技术参数.基本信息.忽略"]
        snapshot["path_corrections"] = {"技术参数.基本信息.别名": "技术参数.基本信息.型号"}
        save_order_review(mapping_path, {
            "status": "completed", "mapping_snapshot": snapshot, "contexts": [{
                "sku": "SKU-1", "major_category": "光模块", "minor_category": "DAC",
                "parameters": [_parameter("别名").model_dump(), _parameter("忽略").model_dump()],
            }],
        })
        save_order_review(order_path, build_order_review(task_id, [{"parameters": [_parameter("旧目标")]}]))
        group = db.query(SimilarityGroup).filter_by(target_path=old_target).one()
        change = ({"operation": "set_category_rule", "major": "光模块", "minor": "DAC" if scoped == "minor" else "",
                   "scope_level": scoped, "source_path": "技术参数.基本信息.型号", "target_path": new_target}
                  if scoped else {"operation": "change_target", "group_id": group.id, "target_path": new_target})
        commit_changes(db, expected_version=current_mapping_version(db), changes=[change])
        response = client.post(f"/api/tasks/{task_id}/order-review/remap")
        assert response.status_code == 200, response.text
        assert response.json()["suggested_paths"] == [new_target]
        assert response.json()["global_mapping_version"] == current_mapping_version(db)
        assert bool(response.json()["category_orders"]) == bool(scoped)
        if scoped:
            assert response.json()["category_orders"][0]["paths"] == [new_target]
        saved = json.loads(mapping_path.read_text(encoding="utf-8"))["mapping_snapshot"]
        assert saved["path_corrections"] == snapshot["path_corrections"]
        assert saved["discarded_source_paths"] == snapshot["discarded_source_paths"]
        previous_mapping, previous_order = mapping_path.read_bytes(), order_path.read_bytes()
        group.status = "archived"
        for rule in db.query(CategoryMappingRule).all():
            rule.status = "archived"
        db.commit()
        failed = client.post(f"/api/tasks/{task_id}/order-review/remap")
        assert failed.status_code == 409
        assert mapping_path.read_bytes() == previous_mapping
        assert order_path.read_bytes() == previous_order
        task.status = "completed"
        db.commit()
        assert client.post(f"/api/tasks/{task_id}/order-review/remap").status_code == 409
    finally:
        db.close()
