from types import SimpleNamespace

import pytest

from config import settings
from models.task import Parameter
from features.workflow import sku_rerun_service
from features.value_fill.fill_value_review_service import (
    ValueReviewRevisionConflict,
    approved_value_review_rows,
    complete_value_review,
    create_value_review,
    load_value_review,
    save_value_review,
    value_review_response,
)
from features.value_fill.fill_parameter_executor import FillParameterExecutor


class FakeLarkClient:
    def resolve_url(self, _url):
        return {"base_token": "base"}

    def list_tables(self, _base):
        return [{"table_id": "tbl", "name": "设备"}]

    def list_views(self, _base, _table):
        return [{"view_id": "vew", "view_name": "待处理"}]

    def list_fields(self, _base, _table):
        return [{"field_name": "SKU"}, {"field_name": "路径"}]

    def list_records(self, _base, _table, *, view_id):
        return [
            {"record_id": "r1", "fields": {"SKU": " A ", "路径": r"D:\images\A"}},
            {"record_id": "r2", "fields": {"SKU": "B", "路径": ""}},
            {"record_id": "r3", "fields": {"SKU": "C", "路径": r"D:\images\C1"}},
            {"record_id": "r4", "fields": {"SKU": "C", "路径": r"D:\images\C2"}},
        ]


def test_sku_rerun_preflight_normalizes_and_blocks_invalid(monkeypatch):
    monkeypatch.setattr(sku_rerun_service, "resolve_inherited_fill_config", lambda *_args: {
        "tables": [{"table_id": "tbl", "view_id": "vew"}], "sku_field": "SKU", "path_field": "路径",
    })
    task = SimpleNamespace(status="completed", lark_url="https://example/base/base")
    snapshot = SimpleNamespace(task_type="fill_parameters")
    result = sku_rerun_service.preflight_fill_sku_rerun(
        task, snapshot, [" A ", "A", "B", "C", "D"], db=None, client=FakeLarkClient(),
    )
    assert result.normalized_skus == ["A", "B", "C", "D"]
    assert [item.status for item in result.items] == ["valid", "missing_path", "ambiguous", "not_found"]
    assert not result.can_create


def _context():
    return {
        "table_id": "tbl", "table_name": "设备", "view_id": "vew", "view_name": "待处理",
        "record_id": "r1", "sku": "A", "path": r"D:\images\A",
        "image_result": {"long_image_path": r"D:\output\A.jpg"},
        "fields": {"接口.E1.数量": "1", "接口.E1.类型": ""},
        "target_fields": ["接口.E1.数量", "接口.E1.类型"],
        "parameters": [Parameter(一级="接口", 二级="E1", 参数名称="数量", 参数值="2")],
        "v5_mapping_decisions": [],
    }


def test_value_review_defaults_revision_and_visible_dash_decision(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    payload = create_value_review("task", [_context()], [], ["A", "FAILED"])
    response = value_review_response(payload, sku="A")
    extracted = next(row for row in response["rows"] if row["kind"] == "extracted")
    dash = next(row for row in response["rows"] if row["kind"] == "dash")
    assert extracted["action"] == "apply"
    assert dash["action"] == "apply"
    assert response["summary"] == {"sku_count": 1, "field_count": 1, "dash_count": 1, "failure_count": 1}

    updated = save_value_review("task", 0, {extracted["id"]: "keep"})
    assert value_review_response(updated)["summary"]["dash_count"] == 0
    with pytest.raises(ValueReviewRevisionConflict):
        save_value_review("task", 0, {})
    completed = complete_value_review("task", 1)
    assert completed["status"] == "completed"
    assert approved_value_review_rows("task") == []
    assert load_value_review("task")["revision"] == 2


def test_same_sku_review_keep_does_not_apply_dash_from_another_record(tmp_path, monkeypatch):
    monkeypatch.setattr(settings,'TASKS_DIR',tmp_path)
    one,two=_context(),_context()
    two['record_id']='r2'
    payload=create_value_review('same-sku',[one,two],[],['A'])
    keep={r['id']:'keep' for r in payload['rows'] if r['record_id']=='r2' and r['kind']=='extracted'}
    saved=save_value_review('same-sku',0,keep)
    from features.value_fill.fill_value_review_service import _effective_rows
    assert {r['record_id'] for r in _effective_rows(saved)}=={'r1'}


@pytest.mark.asyncio
async def test_approved_review_overwrites_external_change_and_audits_three_values(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    context = _context()
    payload = create_value_review("write-task", [context], [], ["A"])
    complete_value_review("write-task", payload["revision"])

    class Client:
        def __init__(self):
            self.values = {"r1": {"接口.E1.数量": "人工刚改", "接口.E1.类型": ""}}

        def list_records(self, *_args, **_kwargs):
            return [{"record_id": key, "fields": dict(value)} for key, value in self.values.items()]

        def batch_update_records(self, _base, _table, updates):
            for record_id, fields in updates.items():
                self.values[record_id].update(fields)

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "write-task"
    executor.audit_rows = []
    executor.empty_fallback_rows = []
    executor.summary = {"exact_writes": 0, "global_mapping_writes": 0, "empty_fallback_writes": 0, "empty_fallback_skus": 0}
    executor._step = lambda *_args, **_kwargs: None
    client = Client()
    await executor._write_approved_value_review(client, "base", [context])

    assert client.values["r1"] == {"接口.E1.数量": "2", "接口.E1.类型": "-"}
    row = next(item for item in executor.audit_rows if item["target_field"] == "接口.E1.数量")
    assert row["old_value"] == "1"
    assert row["prewrite_old_value"] == "人工刚改"
    assert row["approved_value"] == "2"
    assert row["external_change_detected"] is True
    assert row["final_readback_value"] == "2"


@pytest.mark.asyncio
async def test_new_field_dashes_cover_rerun_skus_without_overwriting_values(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    target = "接口.E1.新字段"
    contexts = []
    for sku, record_id in [("A", "r1"), ("B", "r2"), ("C", "r3"), ("OUTSIDE", "r4")]:
        context = {**_context(), "sku": sku, "record_id": record_id}
        context["parameters"] = [Parameter(一级="接口", 二级="E1", 参数名称="数量", 参数值="1")]
        context["target_fields"] = [*context["target_fields"], target]
        contexts.append(context)
    # A 有新字段值，B 新字段为空但旧字段值均未变，C 在审核后被人工填了值。
    contexts[0]["parameters"].append(Parameter(一级="接口", 二级="E1", 参数名称="新字段", 参数值="识别值"))
    contexts[1]["parameters"].append(Parameter(一级="接口", 二级="E1", 参数名称="新字段", 参数值=""))
    payload = create_value_review(
        "new-field", contexts, [], ["A", "B", "C"], created_fields_by_table={"tbl": [target]},
    )
    assert {row["sku"] for row in payload["rows"]} == {"A", "B", "C"}
    b_dash = next(row for row in payload["rows"] if row["sku"] == "B" and row["target_field"] == target)
    assert b_dash["kind"] == "dash" and b_dash["is_new_field"]
    kept = save_value_review("new-field", 0, {b_dash["id"]: "keep"})
    assert value_review_response(kept)["summary"]["dash_count"] == 2
    save_value_review("new-field", 1, {b_dash["id"]: "apply"})
    complete_value_review("new-field", 2)

    class Client:
        def __init__(self):
            self.values = {context["record_id"]: {**context["fields"], target: ""} for context in contexts}
            self.values["r3"][target] = "人工已有值"

        def list_records(self, *_args, **_kwargs):
            return [{"record_id": key, "fields": dict(value)} for key, value in self.values.items()]

        def batch_update_records(self, _base, _table, updates):
            for record_id, fields in updates.items():
                self.values[record_id].update(fields)

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "new-field"
    executor.audit_rows = []
    executor.summary = {}
    executor._step = lambda *_args, **_kwargs: None
    client = Client()
    await executor._write_approved_value_review(client, "base", contexts)
    assert [client.values[f"r{i}"][target] for i in range(1, 5)] == ["识别值", "-", "人工已有值", ""]
    assert client.values["r2"]["接口.E1.类型"] == ""  # 旧空字段仍按原审核条件处理。
    assert executor.summary["empty_fallback_writes"] == 2
