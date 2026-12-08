from types import SimpleNamespace

import pytest

from components.color_service import (
    ColorAutomationError,
    DEFAULT_COLOR_TOKEN,
    normalize_color_token,
    plan_color_reconciliation,
)
from features.lark_sync.syncer import (
    collect_new_field_values,
    SyncError,
    Syncer,
    build_lark_field_name,
    is_review_row_marked_new,
)


def test_color_alias_uses_verified_feishu_palette_token():
    assert normalize_color_token("yellow") == "basetoken-table-bg-yellow-02"
    assert DEFAULT_COLOR_TOKEN == "basetoken-table-bg-purple-02"
    assert normalize_color_token(DEFAULT_COLOR_TOKEN) == DEFAULT_COLOR_TOKEN

    with pytest.raises(ColorAutomationError):
        normalize_color_token("#ffff00")


def test_category_color_error_marks_whole_sync_failed(monkeypatch):
    syncer = Syncer.__new__(Syncer)
    syncer.progress_callback = lambda _: None
    monkeypatch.setattr(
        syncer,
        "_read_review_excel",
        lambda _: [{"一级": "产品规格", "二级": "接口", "参数名称": "测试字段"}],
    )
    monkeypatch.setattr(
        syncer,
        "get_tables",
        lambda: [{"name": "E1倒换设备", "table_id": "tbl-test"}],
    )
    monkeypatch.setattr(
        syncer,
        "_sync_category",
        lambda *_: {
            "fields_created": ["测试字段"],
            "fields_skipped": [],
            "colors_applied": [],
            "errors": ["浏览器登录已失效"],
        },
    )

    result = syncer.sync_from_review_excel("E1倒换设备.xlsx")

    assert result["success"] is False
    assert result["errors"] == [
        {"category": "E1倒换设备", "error": "浏览器登录已失效"}
    ]


def test_only_fields_created_in_current_sync_are_colored(monkeypatch):
    calls = []
    syncer = Syncer.__new__(Syncer)
    syncer.base_token = "base-test"
    syncer.lark_url = "https://example.feishu.cn/base/base-test"
    syncer.color_token = DEFAULT_COLOR_TOKEN
    syncer.wait_for_field_visibility = False
    syncer.progress_callback = lambda _: None
    syncer.client = SimpleNamespace(
        create_text_field=lambda _base, _table, name: f"fld-{name[-4:]}",
        list_records=lambda *_args, **_kwargs: [],
        batch_update_records=lambda *_args, **_kwargs: {},
    )
    syncer.color_service = SimpleNamespace(
        reconcile_table_colors=lambda *args: calls.append(args) or [
            {"field_name": "填色字段", "status": "applied", "action": "apply"}
        ]
    )
    monkeypatch.setattr(
        syncer,
        "get_table_fields",
        lambda _: [{"field_name": "产品规格.接口.已有字段", "field_id": "fld-old"}],
    )
    monkeypatch.setattr(
        syncer,
        "get_table_views",
        lambda _: [{"view_id": "vew-test", "view_name": "表格"}],
    )
    monkeypatch.setattr(syncer, "_throttle_field_create", lambda: None)
    monkeypatch.setattr(syncer, "_wait_for_field_visible", lambda *_: None)

    result = syncer._sync_category(
        "E1倒换设备",
        "tbl-test",
        [
            {"一级": "产品规格", "二级": "接口", "参数名称": "已有字段", "是否新增": True},
            {"一级": "产品规格", "二级": "接口", "参数名称": "不填色字段", "是否新增": False},
            {"一级": "产品规格", "二级": "接口", "参数名称": "填色字段", "是否新增": True},
        ],
    )

    assert result["fields_created"] == ["产品规格.接口.不填色字段", "产品规格.接口.填色字段"]
    assert result["fields_skipped"] == ["产品规格.接口.已有字段"]
    assert calls[0][3] == [
        ("fld-old", "产品规格.接口.已有字段", True),
        ("fld-填色字段", "产品规格.接口.不填色字段", False),
        ("fld-填色字段", "产品规格.接口.填色字段", True),
    ]
    assert calls[0][4] == DEFAULT_COLOR_TOKEN


def test_wait_for_field_visible_requires_created_field_id(monkeypatch):
    syncer = Syncer.__new__(Syncer)
    responses = iter([
        [{"field_id": "fld-other"}],
        [{"field_id": "fld-created"}],
    ])
    sleeps = []
    monkeypatch.setattr(syncer, "get_table_fields", lambda _: next(responses))
    monkeypatch.setattr("features.lark_sync.syncer.time.sleep", sleeps.append)

    syncer._wait_for_field_visible("tbl-test", "fld-created", "产品规格.接口.字段")

    assert sleeps == [1]


@pytest.mark.parametrize(
    ("wait_for_field_visibility", "expected_waits"),
    [(False, []), (True, [("tbl-test", "fld-created", "产品规格.接口.字段")])],
)
def test_field_visibility_switch_controls_waiting(
    monkeypatch,
    wait_for_field_visibility,
    expected_waits,
):
    waits = []
    syncer = Syncer.__new__(Syncer)
    syncer.base_token = "base-test"
    syncer.lark_url = "https://example.feishu.cn/base/base-test"
    syncer.color_token = DEFAULT_COLOR_TOKEN
    syncer.wait_for_field_visibility = wait_for_field_visibility
    syncer.progress_callback = lambda _: None
    syncer.client = SimpleNamespace(
        create_text_field=lambda *_: "fld-created",
    )
    syncer.color_service = SimpleNamespace()
    monkeypatch.setattr(syncer, "get_table_fields", lambda _: [])
    monkeypatch.setattr(syncer, "get_table_views", lambda _: [])
    monkeypatch.setattr(syncer, "_throttle_field_create", lambda: None)
    monkeypatch.setattr(
        syncer,
        "_wait_for_field_visible",
        lambda *args: waits.append(args),
    )

    syncer._sync_category(
        "E1倒换设备",
        "tbl-test",
        [{"一级": "产品规格", "二级": "接口", "参数名称": "字段"}],
    )

    assert waits == expected_waits


def test_color_reconciliation_reverses_inverted_existing_conditions():
    fields = [
        ("fld-false", "不填色字段", False),
        ("fld-true", "填色字段", True),
    ]
    conditions = [
        {"fieldId": "fld-false", "conditionType": "column", "color": DEFAULT_COLOR_TOKEN},
        {"fieldId": "fld-unrelated", "conditionType": "column", "color": DEFAULT_COLOR_TOKEN},
    ]

    remove_names, add_fields = plan_color_reconciliation(conditions, fields, DEFAULT_COLOR_TOKEN)

    assert remove_names == ["不填色字段"]
    assert add_fields == [("fld-true", "填色字段")]


@pytest.mark.parametrize("value", [True, 1, 1.0, "TRUE", " true ", "是", "Y", "yes"])
def test_explicit_true_values_trigger_color(value):
    assert is_review_row_marked_new(value) is True


@pytest.mark.parametrize("value", [False, 0, None, "", "FALSE", "待定", 2])
def test_false_blank_and_unknown_values_do_not_trigger_color(value):
    assert is_review_row_marked_new(value) is False


def test_collect_new_field_values_deduplicates_equal_values():
    rows = [
        {"一级": "产品规格", "二级": "接口", "参数名称": "速率", "参数值": "1G", "是否新增": True},
        {"一级": "产品规格", "二级": "接口", "参数名称": "速率", "参数值": "1G", "是否新增": "TRUE"},
        {"一级": "产品规格", "二级": "接口", "参数名称": "旧字段", "参数值": "忽略", "是否新增": False},
    ]

    assert collect_new_field_values(rows) == {"产品规格.接口.速率": "1G"}


def test_collect_new_field_values_keeps_empty_value_for_column_clearing():
    rows = [
        {"一级": "产品规格", "二级": "接口", "参数名称": "速率", "参数值": None, "是否新增": True},
    ]

    assert collect_new_field_values(rows) == {"产品规格.接口.速率": None}


def test_collect_new_field_values_rejects_conflict_before_sync(monkeypatch):
    syncer = Syncer.__new__(Syncer)
    syncer.progress_callback = lambda _: None
    monkeypatch.setattr(syncer, "_read_review_excel", lambda _: [
        {"一级": "产品规格", "二级": "接口", "参数名称": "速率", "参数值": "1G", "是否新增": True},
        {"一级": "产品规格", "二级": "接口", "参数名称": "速率", "参数值": "10G", "是否新增": True},
    ])
    monkeypatch.setattr(syncer, "get_tables", lambda: pytest.fail("冲突预检后不应访问飞书"))

    with pytest.raises(SyncError, match="冲突参数值"):
        syncer.sync_from_review_excel("E1倒换设备.xlsx")


def test_fill_entire_columns_overwrites_all_records_in_batches_and_verifies():
    syncer = Syncer.__new__(Syncer)
    syncer.base_token = "base-test"
    syncer.overwrite_existing_values = True
    syncer.progress_callback = lambda _: None
    field_name = "产品规格.接口.速率"
    values = {
        f"rec-{index}": {field_name: "旧值"}
        for index in range(201)
    }

    class Client:
        def __init__(self):
            self.batch_sizes = []

        def list_records(self, *_args, **_kwargs):
            return [
                {"record_id": record_id, "fields": dict(fields)}
                for record_id, fields in values.items()
            ]

        def batch_update_records(self, _base, _table, updates):
            self.batch_sizes.append(len(updates))
            for record_id, fields in updates.items():
                values[record_id].update(fields)
            return {}

    syncer.client = Client()
    result = {"values_filled": [], "records_updated": 0, "value_errors": [], "errors": []}

    syncer._fill_entire_columns("tbl-test", {field_name: "1G"}, result)

    assert syncer.client.batch_sizes == [200, 1]
    assert result["records_updated"] == 201
    assert result["values_filled"] == [
        {"field": field_name, "value": "1G", "status": "verified"}
    ]
    assert all(fields[field_name] == "1G" for fields in values.values())


def test_fill_entire_columns_clears_all_records_when_value_is_empty():
    syncer = Syncer.__new__(Syncer)
    syncer.base_token = "base-test"
    syncer.overwrite_existing_values = True
    syncer.progress_callback = lambda _: None
    field_name = "产品规格.接口.速率"
    values = {
        "rec-1": {field_name: "旧值"},
        "rec-2": {field_name: "旧值"},
    }

    class Client:
        def list_records(self, *_args, **_kwargs):
            return [
                {"record_id": record_id, "fields": dict(fields)}
                for record_id, fields in values.items()
            ]

        def batch_update_records(self, _base, _table, updates):
            for record_id, fields in updates.items():
                values[record_id].update(fields)
            return {}

    syncer.client = Client()
    result = {"values_filled": [], "records_updated": 0, "value_errors": [], "errors": []}

    syncer._fill_entire_columns("tbl-test", {field_name: None}, result)

    assert all(fields[field_name] is None for fields in values.values())
    assert result["records_updated"] == 2


def test_fill_entire_columns_preserves_existing_values_when_overwrite_is_disabled():
    syncer = Syncer.__new__(Syncer)
    syncer.base_token = "base-test"
    syncer.overwrite_existing_values = False
    messages = []
    syncer.progress_callback = messages.append
    field_name = "产品规格.接口.速率"
    values = {
        "rec-existing": {field_name: "旧值"},
        "rec-empty": {field_name: "  "},
        "rec-missing": {},
        "rec-empty-rich-text": {field_name: []},
    }

    class Client:
        def __init__(self):
            self.updates = {}

        def list_records(self, *_args, **_kwargs):
            return [
                {"record_id": record_id, "fields": dict(fields)}
                for record_id, fields in values.items()
            ]

        def batch_update_records(self, _base, _table, updates):
            self.updates.update(updates)
            for record_id, fields in updates.items():
                values[record_id].update(fields)
            return {}

    syncer.client = Client()
    result = {"values_filled": [], "records_updated": 0, "value_errors": [], "errors": []}

    syncer._fill_entire_columns("tbl-test", {field_name: "1G"}, result)

    assert syncer.client.updates == {
        "rec-empty": {field_name: "1G"},
        "rec-missing": {field_name: "1G"},
        "rec-empty-rich-text": {field_name: "1G"},
    }
    assert values["rec-existing"][field_name] == "旧值"
    assert result["records_updated"] == 3
    assert "    已保留 1 个已有参数值" in messages


def test_field_name_uses_three_level_path():
    assert build_lark_field_name(
        {"一级": "产品规格信息", "二级": "产品概述", "参数名称": "产品名称"}
    ) == "产品规格信息.产品概述.产品名称"


def test_review_filename_must_match_existing_table(monkeypatch):
    syncer = Syncer.__new__(Syncer)
    syncer.progress_callback = lambda _: None
    monkeypatch.setattr(syncer, "_read_review_excel", lambda _: [{"参数名称": "字段"}])
    monkeypatch.setattr(syncer, "get_tables", lambda: [{"name": "其他表", "table_id": "tbl-1"}])

    with pytest.raises(SyncError, match="E1倒换设备"):
        syncer.sync_from_review_excel("E1倒换设备.xlsx")
