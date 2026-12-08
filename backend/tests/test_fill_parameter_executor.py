import json
from types import SimpleNamespace

import openpyxl
import pytest

from models.task import ExtractionMethod, Parameter
from features.value_fill.fill_parameter_executor import (
    FillParameterExecutor,
    _clean_path,
    _context_to_lark_image_row,
    _is_parameter_path_field,
    _normalize_parameters,
    _safe_filename,
)
from features.field_review.mapping_review_v5_service import field_action_key
from features.parameter_extraction.parameter_extractor import (
    ExtractionOutput,
    InvalidJsonModelOutputError,
    ModelOutputDiagnostics,
)


def _context(index: int) -> dict:
    field = "接口参数.E1.接口数量"
    return {
        "table_id": "tbl-test",
        "table_name": "交换机",
        "view_id": "vew-test",
        "view_name": "待填写",
        "record_id": f"rec-{index}",
        "sku": f"SKU-{index}",
        "path": rf"D:\images\SKU-{index}",
        "fields": {field: ""},
        "target_fields": [field],
        "sku_field": "商品编号",
        "path_field": "主图详情图片路径",
        "parameters": [
            Parameter(一级="接口参数", 二级="E1", 参数名称="接口数量", 参数值="2 个")
        ],
    }


def test_path_and_log_filename_normalization():
    assert _clean_path("[详情目录](D:\\images\\SKU-1)") == "D:\\images\\SKU-1"
    assert (
        _clean_path(
            r"[\\192.168.1.240\图片\SKU-1](http://\\192.168.1.240\图片\SKU-1)"
        )
        == r"\\192.168.1.240\图片\SKU-1"
    )
    assert _clean_path("[图片](https://example.com/image.jpg)") == ""
    assert _clean_path(
        r"\\[192.168.1.240](http://192.168.1.240)\图片\SKU-1"
    ) == r"\\192.168.1.240\图片\SKU-1"
    assert _safe_filename('任务:测试/一') == "任务_测试_一"


def test_parameter_path_field_requires_exactly_three_nonblank_levels():
    assert _is_parameter_path_field("接口参数.E1.接口数量")
    assert _is_parameter_path_field("接口参数．E1。接口数量")
    assert not _is_parameter_path_field("小类名称")
    assert not _is_parameter_path_field("接口分类")
    assert not _is_parameter_path_field("连接示意图名称")
    assert not _is_parameter_path_field("接口参数..接口数量")
    assert not _is_parameter_path_field("接口参数.E1.接口数量.备注")


def test_fill_context_converts_to_shared_lark_image_row():
    context = {
        "path": r"\\192.168.1.240\图片\SKU-1",
        "table_name": "交换机",
        "sku": "SKU-1",
    }
    assert _context_to_lark_image_row(context) == {
        "分类": "交换机",
        "sku": "SKU-1",
        "详情图路径": context["path"],
        "_image_source": "lark",
    }


def _verified_audit(context: dict) -> dict:
    return {
        "method": "exact",
        "status": "verified",
        "table_name": context["table_name"],
        "record_id": context["record_id"],
    }


def test_fill_processes_contexts_through_shared_sku_list_pipeline():
    contexts = [
        {"table_name": "交换机", "sku": "SKU-1", "path": r"D:\images\SKU-1"},
        {"table_name": "路由器", "sku": "SKU-2", "path": r"D:\images\SKU-2"},
    ]
    captured = []

    class FakeProcessor:
        def process_sku_list(self, rows, *, activity_callback=None):
            captured.extend(rows)
            assert callable(activity_callback)
            return [{"long_image_path": f"result-{index}.jpg"} for index in range(2)]

    executor = FillParameterExecutor.__new__(FillParameterExecutor)

    assert executor._process_lark_context_images(FakeProcessor(), contexts) == [
        {"long_image_path": "result-0.jpg"},
        {"long_image_path": "result-1.jpg"},
    ]
    assert captured == [
        {
            "分类": "交换机",
            "sku": "SKU-1",
            "详情图路径": r"D:\images\SKU-1",
            "_image_source": "lark",
        },
        {
            "分类": "路由器",
            "sku": "SKU-2",
            "详情图路径": r"D:\images\SKU-2",
            "_image_source": "lark",
        },
    ]


def test_fill_parameters_clean_path_and_value_with_merger_rules():
    cleaned = _normalize_parameters([
        Parameter(
            一级=" 技术  参数 ",
            二级="Ｅ１（２Ｍ）",
            参数名称=" 接口  数量 ",
            参数值=" ２　个（标配） ",
        )
    ])

    assert cleaned[0].一级 == "技术 参数"
    assert cleaned[0].二级 == "E1(2M)"
    assert cleaned[0].参数名称 == "接口 数量"
    assert cleaned[0].参数值 == "2 个(标配)"


def test_fill_parameters_do_not_rewrite_secondary_alias():
    cleaned = _normalize_parameters([
        Parameter(
            一级="技术参数",
            二级=" 商品概述 ",
            参数名称="型号",
            参数值="BY-1",
        )
    ])

    assert cleaned[0].一级 == "技术参数"
    assert cleaned[0].二级 == "商品概述"


def test_fill_parameters_do_not_rewrite_primary_alias():
    cleaned = _normalize_parameters([
        Parameter(
            一级="接口说明",
            二级="E1接口",
            参数名称="阻抗",
            参数值="75Ω",
        )
    ])

    assert cleaned[0].一级 == "接口说明"


def test_parameter_audit_accepts_null_fill_source_ids():
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.audit_rows = []
    context = _context(1)
    context["fill_source_ids"] = None

    row = executor._parameter_audit(context, context["parameters"][0])

    assert row["source_ids"] == ""
    assert row["source_key"] == "接口参数.E1.接口数量"


@pytest.mark.asyncio
async def test_fill_extraction_is_concurrent_and_single_failure_is_audited():
    contexts = [_context(1), _context(2)]
    for index, context in enumerate(contexts, start=1):
        context["image_result"] = {"long_image_path": f"{index}.jpg"}

    class FakeExtractor:
        async def extract_many(self, targets, **kwargs):
            assert targets == [("1.jpg", "交换机"), ("2.jpg", "交换机")]
            assert kwargs["max_concurrency"] == 7
            assert kwargs["return_exceptions"] is True
            assert callable(kwargs["on_progress"])
            return [
                [Parameter(一级="接口", 二级="E1", 参数名称="数量", 参数值=" ２ 个 ")],
                RuntimeError("限流失败"),
            ]

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.audit_rows = []
    executor.summary = {
        "records_total": 2,
        "records_processed": 0,
        "exact_writes": 0,
        "llm_writes": 0,
        "low_confidence": 0,
        "skipped": 0,
        "errors": 0,
    }
    executor._step = lambda *_args, **_kwargs: None

    extracted = await executor._extract_contexts(FakeExtractor(), contexts, 7)

    assert extracted == [contexts[0]]
    assert contexts[0]["parameters"][0].参数值 == "2 个"
    assert executor.summary["records_processed"] == 1
    assert executor.audit_rows[0]["record_id"] == "rec-2"
    assert executor.audit_rows[0]["error_code"] == "EXTRACT_FAILED"
    assert executor.audit_rows[0]["reason"] == "限流失败"


@pytest.mark.asyncio
async def test_fill_markdown_extraction_keeps_raw_output_and_failure_manifest_data():
    contexts = [_context(1), _context(2)]
    for index, context in enumerate(contexts, start=1):
        context["image_result"] = {"long_image_path": f"{index}.jpg"}

    class FakeExtractor:
        async def extract_many(self, targets, **kwargs):
            assert targets == [("1.jpg", "交换机"), ("2.jpg", "交换机")]
            assert kwargs["max_concurrency"] == 3
            assert kwargs["return_exceptions"] is True
            assert kwargs["include_raw"] is True
            assert callable(kwargs["on_progress"])
            return [
                ExtractionOutput(
                    [Parameter(一级="接口", 二级="E1", 参数名称="数量", 参数值="2")],
                    "接口.E1.数量:2",
                ),
                RuntimeError("视觉模型失败"),
            ]

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-markdown"
    executor.audit_rows = []
    executor.summary = {
        "records_total": 2,
        "records_processed": 0,
        "exact_writes": 0,
        "llm_writes": 0,
        "low_confidence": 0,
        "skipped": 0,
        "errors": 0,
    }
    executor._step = lambda *_args, **_kwargs: None

    extracted = await executor._extract_contexts(
        FakeExtractor(), contexts, 3, ExtractionMethod.MARKDOWN
    )

    assert extracted == [contexts[0]]
    assert contexts[0]["extraction_result"]["markdown"] == "接口.E1.数量:2"
    assert contexts[1]["extraction_result"] == {
        "status": "failed",
        "error": "视觉模型失败",
    }
    assert executor.audit_rows[0]["record_id"] == "rec-2"
    assert executor.audit_rows[0]["error_code"] == "EXTRACT_FAILED"
    assert executor.audit_rows[0]["reason"] == "视觉模型失败"


@pytest.mark.asyncio
async def test_fill_extraction_writes_model_output_diagnostics_to_audit_row():
    context = _context(1)
    context["image_result"] = {"long_image_path": "1.jpg"}
    failure = InvalidJsonModelOutputError(
        "模型返回的 JSON 不完整或无效",
        ModelOutputDiagnostics(
            finish_reason="length",
            response_length=1587,
            last_chunk_metadata={"finish_reason": "length", "request_id": "req-1"},
            response_tail='"参数值":"未结束',
        ),
    )

    class FakeExtractor:
        async def extract_many(self, _targets, **_kwargs):
            return [failure]

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.audit_rows = []
    executor.summary = {
        "records_total": 1,
        "records_processed": 0,
        "exact_writes": 0,
        "llm_writes": 0,
        "low_confidence": 0,
        "skipped": 0,
        "errors": 0,
    }
    executor._step = lambda *_args, **_kwargs: None

    assert await executor._extract_contexts(FakeExtractor(), [context], 1) == []
    row = executor.audit_rows[0]
    assert row["finish_reason"] == "length"
    assert row["response_length"] == 1587
    assert '"request_id": "req-1"' in row["last_chunk_metadata"]
    assert row["response_tail"] == '"参数值":"未结束'


@pytest.mark.asyncio
async def test_ambiguous_cleaned_target_fields_are_audited_without_write():
    context = _context(1)
    context["parameters"] = [
        Parameter(
            一级="接口参数",
            二级="E1（2M）",
            参数名称="接口数量",
            参数值="2 个",
        )
    ]
    fields = [
        "接口参数.E1（2M）.接口数量",
        "接口参数.E1(2M).接口数量",
    ]
    context["target_fields"] = fields
    context["fields"] = {field: "" for field in fields}

    class NoWriteClient:
        def list_records(self, *_args, **_kwargs):
            raise AssertionError("歧义字段不应进入写前读取")

        def batch_update_records(self, *_args, **_kwargs):
            raise AssertionError("歧义字段不应写入")

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.audit_rows = []
    executor.summary = {
        "records_total": 1,
        "records_processed": 1,
        "exact_writes": 0,
        "llm_writes": 0,
        "low_confidence": 0,
        "skipped": 0,
        "errors": 0,
    }
    executor._step = lambda *_args, **_kwargs: None

    await executor._match_and_write(
        NoWriteClient(), "app-test", [context], "qwen-plus", 0.8
    )

    assert len(executor.audit_rows) == 1
    assert executor.audit_rows[0]["error_code"] == "AMBIGUOUS_TARGET_FIELD"
    assert executor.audit_rows[0]["target_field"] == " | ".join(fields)


@pytest.mark.asyncio
async def test_exact_write_rechecks_blank_batches_at_200_and_verifies():
    contexts = [_context(index) for index in range(202)]
    field = contexts[0]["target_fields"][0]

    class FakeClient:
        def __init__(self):
            self.read_count = 0
            self.read_kwargs = []
            self.values = {
                context["record_id"]: {field: ""}
                for context in contexts
            }
            # 模拟任务运行期间人工填写，写前复查必须保护该单元格。
            self.values["rec-0"][field] = "人工值"
            self.batch_sizes = []

        def list_records(self, *_args, **_kwargs):
            self.read_count += 1
            self.read_kwargs.append(_kwargs)
            return [
                {"record_id": record_id, "fields": dict(fields)}
                for record_id, fields in self.values.items()
            ]

        def batch_update_records(self, _base, _table, update_records):
            self.batch_sizes.append(len(update_records))
            for record_id, fields in update_records.items():
                self.values[record_id].update(fields)
            return {}

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.audit_rows = []
    executor.summary = {
        "records_total": 202,
        "records_processed": 202,
        "exact_writes": 0,
        "llm_writes": 0,
        "low_confidence": 0,
        "skipped": 0,
        "errors": 0,
    }
    executor._step = lambda *_args, **_kwargs: None
    client = FakeClient()

    await executor._match_and_write(client, "app-test", contexts, "qwen-plus", 0.8)
    executor._finalize_summary()

    assert client.batch_sizes == [200, 1]
    assert client.read_kwargs
    assert all("field_names" not in kwargs for kwargs in client.read_kwargs)
    assert client.values["rec-0"][field] == "人工值"
    assert executor.summary["exact_writes"] == 201
    assert any(
        row["record_id"] == "rec-0" and row["status"] == "protected"
        for row in executor.audit_rows
    )


@pytest.mark.asyncio
async def test_exact_write_overwrites_existing_value_when_enabled():
    context = _context(1)
    field = context["target_fields"][0]
    context["fields"][field] = "任务开始时的旧值"

    class FakeClient:
        def __init__(self):
            self.values = {context["record_id"]: {field: "写入前的人工值"}}
            self.updates = {}

        def list_records(self, *_args, **_kwargs):
            return [
                {"record_id": record_id, "fields": dict(fields)}
                for record_id, fields in self.values.items()
            ]

        def batch_update_records(self, _base, _table, update_records):
            self.updates.update(update_records)
            for record_id, fields in update_records.items():
                self.values[record_id].update(fields)
            return {}

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.overwrite_existing_values = True
    executor.audit_rows = []
    executor.summary = {
        "records_total": 1,
        "records_processed": 1,
        "exact_writes": 0,
        "llm_writes": 0,
        "low_confidence": 0,
        "skipped": 0,
        "errors": 0,
    }
    executor._step = lambda *_args, **_kwargs: None
    client = FakeClient()

    await executor._match_and_write(
        client, "app-test", [context], "qwen-plus", 0.8
    )
    executor._finalize_summary()

    assert client.updates == {
        context["record_id"]: {field: context["parameters"][0].参数值}
    }
    assert client.values[context["record_id"]][field] == context["parameters"][0].参数值
    assert executor.summary["exact_writes"] == 1
    assert executor.audit_rows[0]["status"] == "verified"


@pytest.mark.asyncio
async def test_write_verification_retries_until_lark_values_are_visible(monkeypatch):
    context = _context(1)
    field = context["target_fields"][0]

    class EventuallyConsistentClient:
        def __init__(self):
            self.values = {context["record_id"]: {field: ""}}
            self.pending: dict[str, dict[str, str]] = {}
            self.verify_reads = 0

        def list_records(self, *_args, **_kwargs):
            if self.pending:
                self.verify_reads += 1
                if self.verify_reads >= 2:
                    for record_id, fields in self.pending.items():
                        self.values[record_id].update(fields)
            return [
                {"record_id": record_id, "fields": dict(fields)}
                for record_id, fields in self.values.items()
            ]

        def batch_update_records(self, _base, _table, update_records):
            self.pending = update_records
            return {}

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr("features.value_fill.fill_parameter_executor.asyncio.sleep", no_wait)
    monkeypatch.setattr("features.value_fill.fill_parameter_executor.random.uniform", lambda *_args: 0)

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.audit_rows = []
    executor.summary = {
        "records_total": 1,
        "records_processed": 1,
        "exact_writes": 0,
        "llm_writes": 0,
        "low_confidence": 0,
        "skipped": 0,
        "errors": 0,
    }
    executor._step = lambda *_args, **_kwargs: None
    client = EventuallyConsistentClient()

    await executor._match_and_write(client, "app-test", [context], "qwen-plus", 0.8)
    executor._finalize_summary()

    assert client.verify_reads == 2
    assert executor.summary["exact_writes"] == 1
    assert executor.audit_rows[0]["status"] == "verified"


@pytest.mark.asyncio
async def test_empty_fallback_only_updates_extracted_contexts_in_batches():
    contexts = [_context(index) for index in range(202)]
    field = contexts[0]["target_fields"][0]
    excluded = _context(999)

    class FakeClient:
        def __init__(self):
            self.values = {
                context["record_id"]: {field: ""}
                for context in [*contexts, excluded]
            }
            self.values["rec-0"][field] = "人工值"
            self.batch_sizes = []
            self.read_kwargs = []

        def list_records(self, *_args, **kwargs):
            self.read_kwargs.append(kwargs)
            return [
                {"record_id": record_id, "fields": dict(fields)}
                for record_id, fields in self.values.items()
            ]

        def batch_update_records(self, _base, _table, update_records):
            self.batch_sizes.append(len(update_records))
            for record_id, fields in update_records.items():
                self.values[record_id].update(fields)
            return {}

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.empty_fallback_rows = []
    executor.audit_rows = [_verified_audit(context) for context in contexts]
    executor.summary = {}
    executor._step = lambda *_args, **_kwargs: None
    client = FakeClient()

    await executor._fill_empty_values(client, "app-test", contexts)

    assert client.batch_sizes == [200, 1]
    assert client.read_kwargs[0] == {}
    assert client.read_kwargs[-1] == {"view_id": None}
    assert client.values["rec-0"][field] == "人工值"
    assert client.values["rec-999"][field] == ""
    assert executor.summary["empty_fallback_writes"] == 201
    assert executor.summary["empty_fallback_skus"] == 201
    assert all(row["status"] == "verified" for row in executor.empty_fallback_rows)


@pytest.mark.asyncio
async def test_empty_fallback_preserves_concurrent_non_empty_value(monkeypatch):
    context = _context(1)
    field = context["target_fields"][0]

    class ConcurrentClient:
        def __init__(self):
            self.reads = 0

        def list_records(self, *_args, **_kwargs):
            self.reads += 1
            value = "" if self.reads == 1 else "人工并发值"
            return [{"record_id": context["record_id"], "fields": {field: value}}]

        def batch_update_records(self, *_args, **_kwargs):
            return {}

    monkeypatch.setattr(
        "features.value_fill.fill_parameter_executor.VERIFY_TIMEOUT_SECONDS", 0
    )
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.empty_fallback_rows = []
    executor.audit_rows = [_verified_audit(context)]
    executor.summary = {}
    executor._step = lambda *_args, **_kwargs: None

    await executor._fill_empty_values(ConcurrentClient(), "app-test", [context])

    assert executor.empty_fallback_rows[0]["status"] == "protected"
    assert executor.summary["empty_fallback_writes"] == 0
    assert executor.summary["empty_fallback_skus"] == 0


@pytest.mark.asyncio
async def test_empty_fallback_uses_existing_blank_semantics_without_overwrite():
    context = _context(1)
    context["target_fields"] = [
        "参数.空值.空None",
        "参数.空值.空字符串",
        "参数.空值.空白文本",
        "参数.空值.数值零",
        "参数.空值.已有文本",
    ]
    values = {
        "参数.空值.空None": None,
        "参数.空值.空字符串": "",
        "参数.空值.空白文本": "   ",
        "参数.空值.数值零": 0,
        "参数.空值.已有文本": "已有值",
    }

    class FakeClient:
        def list_records(self, *_args, **_kwargs):
            return [{"record_id": context["record_id"], "fields": dict(values)}]

        def batch_update_records(self, _base, _table, update_records):
            values.update(update_records[context["record_id"]])
            return {}

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.empty_fallback_rows = []
    executor.audit_rows = [_verified_audit(context)]
    executor.summary = {}
    executor._step = lambda *_args, **_kwargs: None

    await executor._fill_empty_values(FakeClient(), "app-test", [context])

    assert values == {
        "参数.空值.空None": "-",
        "参数.空值.空字符串": "-",
        "参数.空值.空白文本": "-",
        "参数.空值.数值零": 0,
        "参数.空值.已有文本": "已有值",
    }
    assert executor.summary["empty_fallback_writes"] == 3


@pytest.mark.asyncio
async def test_empty_fallback_only_fills_complete_paths_for_successful_sku():
    context = _context(1)
    context["target_fields"] = [
        "接口参数.E1.接口数量",
        "接口参数．E1。阻抗",
        "小类名称",
        "接口分类",
        "连接示意图名称",
    ]
    values = {field: "" for field in context["target_fields"]}

    class FakeClient:
        def list_records(self, *_args, **_kwargs):
            return [{"record_id": context["record_id"], "fields": dict(values)}]

        def batch_update_records(self, _base, _table, update_records):
            values.update(update_records[context["record_id"]])
            return {}

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.empty_fallback_rows = []
    executor.audit_rows = [_verified_audit(context)]
    executor.summary = {}
    executor._step = lambda *_args, **_kwargs: None

    await executor._fill_empty_values(FakeClient(), "app-test", [context])

    assert values["接口参数.E1.接口数量"] == "-"
    assert values["接口参数．E1。阻抗"] == "-"
    assert values["小类名称"] == ""
    assert values["接口分类"] == ""
    assert values["连接示意图名称"] == ""


@pytest.mark.asyncio
async def test_empty_fallback_skips_sku_without_verified_parameter_write():
    context = _context(1)

    class NoReadClient:
        def list_records(self, *_args, **_kwargs):
            raise AssertionError("无成功参数写入的 SKU 不应进入空值补全")

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.empty_fallback_rows = []
    executor.audit_rows = [
        {**_verified_audit(context), "status": "protected"}
    ]
    executor.summary = {}
    executor._step = lambda *_args, **_kwargs: None

    await executor._fill_empty_values(NoReadClient(), "app-test", [context])

    assert executor.empty_fallback_rows == []
    assert executor.summary["empty_fallback_writes"] == 0
    assert executor.summary["empty_fallback_skus"] == 0


@pytest.mark.asyncio
async def test_empty_fallback_fails_when_value_remains_blank(monkeypatch):
    context = _context(1)
    field = context["target_fields"][0]

    class StaleClient:
        def list_records(self, *_args, **_kwargs):
            return [{"record_id": context["record_id"], "fields": {field: ""}}]

        def batch_update_records(self, *_args, **_kwargs):
            return {}

    monkeypatch.setattr(
        "features.value_fill.fill_parameter_executor.VERIFY_TIMEOUT_SECONDS", 0
    )
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.empty_fallback_rows = []
    executor.audit_rows = [_verified_audit(context)]
    executor.summary = {}
    executor._step = lambda *_args, **_kwargs: None

    with pytest.raises(RuntimeError, match="空值补全未完成"):
        await executor._fill_empty_values(StaleClient(), "app-test", [context])

    assert executor.empty_fallback_rows[0]["status"] == "error"
    assert executor.empty_fallback_rows[0]["error_code"] == (
        "EMPTY_FALLBACK_VERIFY_FAILED"
    )


def test_fill_log_has_required_sheets_and_table_features(tmp_path):
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.task = SimpleNamespace(
        name="填写测试",
        lark_url="https://example.feishu.cn/base/test",
        model="qwen-plus",
    )
    executor.summary = {
        "records_total": 1,
        "records_processed": 1,
        "exact_writes": 0,
        "llm_writes": 1,
        "low_confidence": 0,
        "skipped": 0,
        "errors": 0,
    }
    base_row = {
        "status": "verified",
        "method": "llm",
        "table_name": "交换机",
        "view_name": "待填写",
        "record_id": "rec-1",
        "sku": "SKU-1",
        "path": r"D:\images\SKU-1",
        "source_key": "接口参数.E1.接口数量",
        "level_1": "接口参数",
        "level_2": "E1",
        "parameter_name": "接口数量",
        "parameter_value": "2 个",
        "target_field": "E1 接口数",
        "old_value": "",
        "reason": "语义一致",
        "confidence": 0.91,
        "write_result": "回读验证成功",
        "error_code": "",
    }
    executor.audit_rows = [
        base_row,
        {
            **base_row,
            "status": "low_confidence",
            "record_id": "rec-2",
            "sku": "SKU-2",
            "path": r"D:\images\SKU-2",
            "level_1": "技术参数",
            "level_2": "电源参数",
            "parameter_name": "额定功率",
            "parameter_value": "120 W",
            "confidence": 0.62,
            "write_result": "低于系统阈值，仅记录日志",
        },
        {
            **base_row,
            "status": "skipped",
            "record_id": "rec-3",
            "sku": "SKU-3",
            "path": r"\\server\images\SKU-3",
            "level_1": "接口参数",
            "level_2": "网络接口",
            "parameter_name": "光口数量",
            "parameter_value": "4 个",
            "target_field": "",
            "confidence": None,
            "write_result": "未写入",
            "error_code": "NO_FIELD_MAPPING",
        },
        {
            **base_row,
            "status": "protected",
            "method": "exact",
            "record_id": "rec-4",
            "sku": "SKU-4",
            "path": r"D:\images\SKU-4",
            "parameter_name": "受保护参数",
            "write_result": "目标单元格已有值，未覆盖",
        },
    ]
    executor.empty_fallback_rows = [
        {
            "status": "verified",
            "table_name": "交换机",
            "view_name": "待填写",
            "record_id": "rec-1",
            "sku": "SKU-1",
            "target_field": "接口参数.E1.阻抗",
            "old_value": "",
            "write_result": "回读验证成功",
            "error_code": "",
        }
    ]
    output = tmp_path / "log.xlsx"

    executor._build_log(
        output,
        0.8,
        {
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
            "tables": [{"table_id": "tbl-test", "view_id": "vew-test"}],
        },
    )

    workbook = openpyxl.load_workbook(output)
    assert workbook.sheetnames == [
        "任务摘要",
        "大模型填写日志",
        "精确匹配与异常",
        "缺失参数字段",
        "未填入图片参数",
        "空值补全日志",
    ]
    for sheet in workbook.worksheets:
        assert sheet.freeze_panes == "A2"
        assert sheet.auto_filter.ref
    assert workbook["大模型填写日志"]["A2"].value == "verified"
    assert workbook["空值补全日志"]["G2"].value == "接口参数.E1.阻抗"
    detail_sheet = workbook["精确匹配与异常"]
    assert detail_sheet["U1"].value == "finish_reason"
    assert detail_sheet["V1"].value == "响应长度"
    assert detail_sheet["W1"].value == "最后分片元数据"
    assert detail_sheet["X1"].value == "原始响应尾部摘要"
    missing_sheet = workbook["缺失参数字段"]
    assert list(missing_sheet.values) == [
        ("一级", "二级", "参数名称", "参数值", "SKU", "路径"),
        ("技术参数", "电源参数", "额定功率", "120 W", "SKU-2", r"D:\images\SKU-2"),
        ("接口参数", "网络接口", "光口数量", "4 个", "SKU-3", r"\\server\images\SKU-3"),
    ]
    assert missing_sheet.sheet_view.showGridLines is False
    assert missing_sheet.column_dimensions["D"].width == 36
    assert missing_sheet.column_dimensions["F"].width == 48
    workbook.close()


def test_read_contexts_reads_full_records_without_field_projection():
    calls = []

    class FakeClient:
        def list_tables(self, _base_token):
            return [{"table_id": "tbl-test", "name": "交换机"}]

        def list_views(self, _base_token, _table_id):
            return [{"view_id": "vew-test", "view_name": "待填写"}]

        def list_fields(self, _base_token, _table_id):
            return [
                {"field_name": "商品编号", "type": "text", "is_primary": True},
                {"field_name": "主图详情图片路径", "type": "text"},
                {"field_name": "接口参数.E1.接口数量", "type": "text"},
            ]

        def list_records(self, *args, **kwargs):
            calls.append((args, kwargs))
            return [
                {
                    "record_id": "rec-1",
                    "fields": {
                        "商品编号": "SKU-1",
                        "主图详情图片路径": r"D:\images\SKU-1",
                        "接口参数.E1.接口数量": "",
                    },
                }
            ]

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.summary = {"records_total": 0}
    executor.audit_rows = []
    executor._step = lambda *_args, **_kwargs: None

    contexts = executor._read_contexts(
        FakeClient(),
        "app-test",
        {
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
            "tables": [{"table_id": "tbl-test", "view_id": "vew-test"}],
        },
    )

    assert len(contexts) == 1
    assert "path_parse_result" not in contexts[0]
    json.dumps(contexts, ensure_ascii=False)
    assert calls == [
        (("app-test", "tbl-test"), {"view_id": "vew-test"})
    ]


def test_read_contexts_limits_rerun_to_target_skus_and_audits_missing_or_ambiguous():
    class FakeClient:
        def list_tables(self, _base_token):
            return [{"table_id": "tbl-test", "name": "交换机"}]

        def list_views(self, _base_token, _table_id):
            return [{"view_id": "vew-test", "view_name": "待填写"}]

        def list_fields(self, _base_token, _table_id):
            return [
                {"field_name": "商品编号", "type": "text", "is_primary": True},
                {"field_name": "主图详情图片路径", "type": "text"},
                {"field_name": "接口参数.E1.接口数量", "type": "text"},
            ]

        def list_records(self, *_args, **_kwargs):
            return [
                {"record_id": "rec-target", "fields": {"商品编号": "100009900494", "主图详情图片路径": r"D:\images\target"}},
                {"record_id": "rec-other", "fields": {"商品编号": "100009900504", "主图详情图片路径": r"D:\images\other"}},
                {"record_id": "rec-duplicate-1", "fields": {"商品编号": "100009900506", "主图详情图片路径": r"D:\images\one"}},
                {"record_id": "rec-duplicate-2", "fields": {"商品编号": "100009900506", "主图详情图片路径": r"D:\images\two"}},
            ]

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.summary = {"records_total": 0, "rerun_matched_sku_count": 0}
    executor.audit_rows = []
    executor._step = lambda *_args, **_kwargs: None

    contexts = executor._read_contexts(
        FakeClient(),
        "app-test",
        {
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
            "tables": [{"table_id": "tbl-test", "view_id": "vew-test"}],
        },
        target_skus=["100009900494", "100009900506", "100009900999"],
    )

    assert [context["sku"] for context in contexts] == ["100009900494"]
    assert executor.summary["rerun_matched_sku_count"] == 1
    assert {row["error_code"] for row in executor.audit_rows} == {
        "TARGET_SKU_AMBIGUOUS", "TARGET_SKU_NOT_FOUND",
    }
    executor.audit_rows=[]
    contexts=executor._read_contexts(FakeClient(),'app-test',{
        'tables':[{'table_id':'tbl-test','view_id':'vew-test'}]},
        target_record_ids=['rec-duplicate-1','rec-duplicate-2'])
    assert [c['record_id'] for c in contexts]==['rec-duplicate-1','rec-duplicate-2']
    assert not executor.audit_rows
    calls=[]
    processor=SimpleNamespace(process_selected_images=lambda path, images, **kw:calls.append((path,images)) or {'success':True})
    choices={'records':{c['record_id']:{'sku':c['sku'],'image_paths':[c['record_id']+'.jpg']} for c in contexts}}
    assert len(executor._process_lark_context_images(processor,contexts,choices))==2
    assert calls[0][1]!=calls[1][1]
    choices['records'].pop('rec-duplicate-2')
    with pytest.raises(RuntimeError,match='记录不一致'):
        executor._process_lark_context_images(processor,contexts,choices)


def test_resume_markdown_contexts_skip_image_processing_and_parse_markdown(tmp_path):
    resume_dir = tmp_path / "resume"
    resume_dir.mkdir()
    (resume_dir / "0001_SKU-2_long.md").write_text(
        "技术参数.基本信息.型号:当前图片型号\n", encoding="utf-8"
    )
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.summary = {
        "records_processed": 0,
        "resume_markdown_count": 0,
        "resume_source_task_id": "",
        "resume_start_sku": "",
    }
    contexts = [
        {"sku": "SKU-1", "table_name": "PDH光端机"},
        {"sku": "SKU-2", "table_name": "PDH光端机"},
    ]

    selected = executor._load_resume_markdown_contexts(contexts, {
        "artifact_dir": str(resume_dir),
        "source_task_id": "source-task",
        "start_sku": "SKU-2",
        "entries": [{
            "sku": "SKU-2",
            "category": "PDH光端机",
            "markdown_file": "0001_SKU-2_long.md",
        }],
    })

    assert selected == [contexts[1]]
    assert selected[0]["parameters"][0].参数值 == "当前图片型号"
    assert selected[0]["extraction_result"]["resume_markdown_file"] == "0001_SKU-2_long.md"
    assert executor.summary["resume_markdown_count"] == 1
    assert executor.summary["resume_source_task_id"] == "source-task"


def test_resume_markdown_contexts_falls_back_to_unique_model_field(tmp_path):
    resume_dir = tmp_path / "resume"
    resume_dir.mkdir()
    (resume_dir / "0001_BY-32E1-8EV-40km_long.md").write_text(
        "技术参数.基本信息.型号:BY-32E1-8EV-40km\n", encoding="utf-8"
    )
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.summary = {
        "records_processed": 0,
        "resume_markdown_count": 0,
        "resume_source_task_id": "",
        "resume_start_sku": "",
    }
    context = {
        "record_id": "rec-model",
        "sku": "100103784383",
        "table_name": "PDH光端机",
        "fields": {"型号": "BY-32E1-8EV-40km"},
    }

    selected = executor._load_resume_markdown_contexts([context], {
        "artifact_dir": str(resume_dir),
        "source_task_id": "source-task",
        "start_sku": "BY-32E1-8EV-40km",
        "entries": [{
            "sku": "BY-32E1-8EV-40km",
            "category": "PDH光端机",
            "markdown_file": "0001_BY-32E1-8EV-40km_long.md",
        }],
    })

    assert selected == [context]
    assert selected[0]["record_id"] == "rec-model"
    assert selected[0]["extraction_result"]["resume_match_method"] == "model"


def test_fill_log_keeps_empty_missing_parameter_sheet(tmp_path):
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.task_id = "task-test"
    executor.task = SimpleNamespace(
        name="填写测试",
        lark_url="https://example.feishu.cn/base/test",
        model="qwen-plus",
    )
    executor.summary = {
        "records_total": 0,
        "records_processed": 0,
        "exact_writes": 0,
        "llm_writes": 0,
        "low_confidence": 0,
        "skipped": 0,
        "errors": 0,
    }
    executor.audit_rows = []
    output = tmp_path / "empty-log.xlsx"

    executor._build_log(output, 0.8, {"tables": []})

    workbook = openpyxl.load_workbook(output)
    missing_sheet = workbook["缺失参数字段"]
    assert missing_sheet.max_row == 1
    assert list(missing_sheet.values) == [
        ("一级", "二级", "参数名称", "参数值", "SKU", "路径")
    ]
    assert missing_sheet.freeze_panes == "A2"
    assert missing_sheet.auto_filter.ref == "A1:F1"
    workbook.close()


def test_prepare_fields_creates_and_verifies_all_fields_before_returning():
    target = "接口参数.E1.接口数量"

    class FakeClient:
        def __init__(self):
            self.created: list[tuple[str, str]] = []

        def list_fields(self, _base_token, table_id):
            if self.created:
                return [{"name": target, "type": "text"}]
            return []

        def create_text_field(self, _base_token, table_id, name):
            self.created.append((table_id, name))
            return "fld-created"

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.summary = {"fields_created": 0, "fields_reused": 0, "fields_skipped": 0}
    executor.audit_rows = []
    executor._step = lambda *args, **kwargs: None
    context = _context(1)
    context["target_fields"] = []
    client = FakeClient()

    prepared = executor._prepare_fields(
        client,
        "base-test",
        [context],
        {field_action_key("tbl-test", target): "create_field"},
    )

    assert client.created == [("tbl-test", target)]
    assert prepared[0]["target_fields"] == [target]
    assert executor.summary["fields_created"] == 1


def test_prepare_fields_validates_all_tables_before_creating_any_field():
    target = "接口参数.E1.接口数量"

    class FakeClient:
        def __init__(self):
            self.created: list[tuple[str, str]] = []

        def list_fields(self, _base_token, table_id):
            return [] if table_id == "tbl-test" else [{"name": target, "type": "formula"}]

        def create_text_field(self, _base_token, table_id, name):
            self.created.append((table_id, name))

    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.summary = {"fields_created": 0, "fields_reused": 0, "fields_skipped": 0}
    executor.audit_rows = []
    executor._step = lambda *args, **kwargs: None
    first = _context(1)
    first["target_fields"] = []
    second = {**_context(2), "table_id": "tbl-blocked", "table_name": "阻断表", "target_fields": []}
    client = FakeClient()

    with pytest.raises(RuntimeError, match="不是可写普通文本字段"):
        executor._prepare_fields(
            client,
            "base-test",
            [first, second],
            {field_action_key("tbl-test", target): "create_field"},
        )

    assert client.created == []
