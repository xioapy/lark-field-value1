"""可用大模型目录与能力测试。"""

import pytest

from llm_config import (
    JSON_MODELS,
    JSON_SCHEMA_MODELS,
    MODEL_IDS,
    MODEL_OPTIONS,
    SCHEMA_MODEL_OPTIONS,
    get_model_provider,
    normalize_model,
    normalize_schema_model,
)


def test_deepseek_vision_model_is_available_for_image_extraction():
    option = next(
        item for item in MODEL_OPTIONS
        if item["id"] == "deepseek-v4-flash-vision-exp"
    )

    assert "deepseek-v4-flash-vision-exp" in MODEL_IDS
    assert normalize_model("deepseek-v4-flash-vision-exp") == "deepseek-v4-flash-vision-exp"
    assert get_model_provider("deepseek-v4-flash-vision-exp") == "deepseek"
    assert option["vision"] is True
    assert "deepseek-v4-flash-vision-exp" not in JSON_MODELS


def test_qwen3_vl_plus_is_available_as_json_mode_vision_model():
    option = next(item for item in MODEL_OPTIONS if item["id"] == "qwen3-vl-plus")

    assert "qwen3-vl-plus" in MODEL_IDS
    assert normalize_model("qwen3-vl-plus") == "qwen3-vl-plus"
    assert option["vision"] is True
    assert "qwen3-vl-plus" in JSON_MODELS
    assert "qwen3-vl-plus" not in JSON_SCHEMA_MODELS


def test_qwen38_flash_is_available_for_vision_and_schema():
    option = next(item for item in MODEL_OPTIONS if item["id"] == "qwen3.8-flash")

    assert normalize_model("qwen3.8-flash") == "qwen3.8-flash"
    assert normalize_schema_model("qwen3.8-flash") == "qwen3.8-flash"
    assert get_model_provider("qwen3.8-flash") == "dashscope"
    assert option["vision"] is True
    assert "qwen3.8-flash" in JSON_MODELS
    assert "qwen3.8-flash" in JSON_SCHEMA_MODELS


def test_schema_model_options_only_contain_schema_capable_models():
    option_ids = {item["id"] for item in SCHEMA_MODEL_OPTIONS}

    assert option_ids == JSON_SCHEMA_MODELS
    assert "qwen3.7-flash" in option_ids
    assert normalize_schema_model("qwen3.7-flash") == "qwen3.7-flash"


def test_schema_model_normalizer_rejects_json_only_model():
    with pytest.raises(ValueError, match="必须支持 JSON Schema"):
        normalize_schema_model("qwen3-vl-plus")
