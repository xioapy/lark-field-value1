"""图片处理配置生效测试。"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from models.task import ConfigUpdate, ParameterImageDefaults, TaskCreate
from features.parameter_extraction.image_processor import ImageProcessor
from features.value_fill.fill_parameter_executor import FillParameterExecutor
from features.workflow.task_executor import TaskExecutor


def test_both_executors_use_shared_image_processor_factory(monkeypatch):
    captured = []

    def fake_factory(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr("features.workflow.task_executor.create_image_processor", fake_factory)
    monkeypatch.setattr("features.value_fill.fill_parameter_executor.create_image_processor", fake_factory)

    review_executor = TaskExecutor.__new__(TaskExecutor)
    review_executor.task = SimpleNamespace(sku_image_mode="sku", lark_image_mode="long-image")
    fill_executor = FillParameterExecutor.__new__(FillParameterExecutor)
    fill_executor.task = SimpleNamespace(sku_image_mode="sku", lark_image_mode="long-image")

    review_executor._create_image_processor()
    fill_executor._create_image_processor()

    assert captured == [
        {
            "sku_image_mode": "sku",
            "lark_image_mode": "long-image",
            "locator_ocr_concurrency": 3,
        },
        {
            "sku_image_mode": "sku",
            "lark_image_mode": "long-image",
            "locator_ocr_concurrency": 3,
        },
    ]


def test_image_processor_uses_instance_threshold_to_disable_ocr(monkeypatch):
    def unexpected_ocr():
        raise AssertionError("置信度为 1 时不应初始化 OCR")

    monkeypatch.setattr("features.parameter_extraction.image_processor.PaddleOcrEngine", unexpected_ocr)

    processor = ImageProcessor(confidence_threshold=1.0)

    assert processor.ocr_engine is None


@pytest.mark.parametrize(
    "payload",
    [
        {"max_candidates": 0},
        {"max_candidates": 21},
        {"confidence_threshold": -0.01},
        {"confidence_threshold": 1.01},
    ],
)
def test_image_processing_config_rejects_out_of_range_values(payload):
    with pytest.raises(ValidationError):
        ConfigUpdate(**payload)


def test_image_processing_config_accepts_boundaries():
    assert ConfigUpdate(max_candidates=1, confidence_threshold=0).max_candidates == 1
    assert ConfigUpdate(max_candidates=20, confidence_threshold=1).confidence_threshold == 1


def test_locator_ocr_concurrency_defaults_to_three():
    assert ParameterImageDefaults().locator_ocr_concurrency == 3
    assert TaskCreate(name="test", sku_file="sku.xlsx").locator_ocr_concurrency == 3


@pytest.mark.parametrize("value", [0, 4])
def test_locator_ocr_concurrency_rejects_out_of_range_values(value):
    with pytest.raises(ValidationError):
        ParameterImageDefaults(locator_ocr_concurrency=value)
