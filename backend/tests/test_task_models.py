import pytest
from pydantic import ValidationError

from models.task import ModelSettings, TaskCreate, TaskType


def test_visual_sync_task_type_is_publicly_serializable():
    assert TaskType("product_detail_visual_sync") is TaskType.PRODUCT_DETAIL_VISUAL_SYNC


def test_existing_task_defaults_to_extract_review():
    task = TaskCreate(name="旧任务", sku_file="data/uploads/sku.xlsx")
    assert task.task_type.value == "extract_review"
    assert task.image_concurrency == 5
    assert task.schema_model == "qwen3.8-max"
    assert task.extraction_method.value == "markdown"
    assert task.image_extraction_engine.value == "ai"
    assert task.ocr_failure_policy.value == "strict"


def test_task_accepts_ocr_and_ai_fallback():
    task = TaskCreate(
        name="OCR 任务",
        sku_file="data/uploads/sku.xlsx",
        image_extraction_engine="ocr",
        ocr_failure_policy="ai_fallback",
    )
    assert task.image_extraction_engine.value == "ocr"
    assert task.ocr_failure_policy.value == "ai_fallback"


def test_ocr_task_rejects_legacy_direct_json():
    with pytest.raises(ValidationError, match="OCR 提取必须使用 Markdown"):
        TaskCreate(
            name="无效 OCR",
            sku_file="data/uploads/sku.xlsx",
            image_extraction_engine="ocr",
            extraction_method="direct-json",
        )


def test_extract_task_accepts_independent_schema_model():
    task = TaskCreate(
        name="独立模型",
        sku_file="data/uploads/sku.xlsx",
        model="qwen-vl-max",
        schema_model="qwen3.7-flash",
    )

    assert task.model == "qwen-vl-max"
    assert task.schema_model == "qwen3.7-flash"


def test_task_accepts_four_independent_model_stage_settings():
    task = TaskCreate(
        name="分阶段模型",
        sku_file="data/uploads/sku.xlsx",
        model_settings={
            "image_extraction": {"model": "qwen3.7-plus", "temperature": 0.2},
            "field_mapping": {"model": "qwen3.7-flash", "temperature": 0.3},
            "schema_classification": {"model": "qwen3.7-flash", "temperature": 0.4},
            "merge": {"model": "qwen3.8-max", "thinking_enabled": True, "temperature": 0.1},
        },
    )
    assert task.model == "qwen3.7-plus"
    assert task.schema_model == "qwen3.7-flash"
    assert task.merge_model == "qwen3.8-max"
    assert task.model_settings.field_mapping.model == "qwen3.7-flash"
    assert task.model_settings.merge.temperature == 0.6


def test_stage_settings_reject_unsupported_thinking_and_invalid_temperature():
    with pytest.raises(ValidationError, match="不支持"):
        ModelSettings.model_validate({
            "image_extraction": {
                "model": "qwen-vl-max", "thinking_enabled": True, "temperature": 0.1,
            },
        })
    with pytest.raises(ValidationError):
        ModelSettings.model_validate({
            "image_extraction": {"model": "qwen3.8-max", "temperature": 2},
        })


def test_task_rejects_schema_model_without_schema_support():
    with pytest.raises(ValidationError, match="必须支持 JSON Schema"):
        TaskCreate(
            name="无效模型",
            sku_file="data/uploads/sku.xlsx",
            schema_model="qwen3-vl-plus",
        )


@pytest.mark.parametrize("value", [1, 20])
def test_task_accepts_image_concurrency_boundaries(value):
    task = TaskCreate(
        name="并发测试",
        sku_file="data/uploads/sku.xlsx",
        image_concurrency=value,
    )
    assert task.image_concurrency == value


@pytest.mark.parametrize("value", [0, 21, 1.5, "abc"])
def test_task_rejects_invalid_image_concurrency(value):
    with pytest.raises(ValidationError):
        TaskCreate(
            name="并发测试",
            sku_file="data/uploads/sku.xlsx",
            image_concurrency=value,
        )


def test_fill_task_requires_lark_url_and_selection():
    with pytest.raises(ValidationError):
        TaskCreate(name="填写", task_type="fill_parameters")

    task = TaskCreate(
        name="填写",
        task_type="fill_parameters",
        lark_url="https://example.feishu.cn/base/test",
        fill_config={
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
        },
    )
    assert task.fill_config.tables[0].view_id == "vew1"
    assert task.fill_config.overwrite_existing_values is True
    assert task.extraction_method.value == "markdown"


def test_fill_task_accepts_preserving_existing_values():
    task = TaskCreate(
        name="填写但不覆盖",
        task_type="fill_parameters",
        lark_url="https://example.feishu.cn/base/test",
        fill_config={
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "overwrite_existing_values": False,
        },
    )

    assert task.fill_config.overwrite_existing_values is False


def test_fill_task_accepts_direct_json_method():
    task = TaskCreate(
        name="填写 JSON",
        task_type="fill_parameters",
        extraction_method="direct-json",
        lark_url="https://example.feishu.cn/base/test",
        fill_config={
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
        },
    )
    assert task.extraction_method.value == "direct-json"


def test_extract_task_accepts_direct_json_method():
    task = TaskCreate(
        name="直接 JSON",
        sku_file="data/uploads/sku.xlsx",
        extraction_method="direct-json",
    )
    assert task.extraction_method.value == "direct-json"


def test_fill_task_rejects_duplicate_table_selection():
    with pytest.raises(ValidationError, match="只能选择一次"):
        TaskCreate(
            name="填写",
            task_type="fill_parameters",
            lark_url="https://example.feishu.cn/base/test",
            fill_config={
                "tables": [
                    {"table_id": "tbl1", "view_id": "vew1"},
                    {"table_id": "tbl1", "view_id": "vew2"},
                ],
            },
        )
