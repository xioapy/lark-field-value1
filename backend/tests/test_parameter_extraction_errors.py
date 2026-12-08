"""模型提取错误传播测试。"""

import pytest

from config import settings
from features.parameter_extraction.parameter_extractor import ParameterExtractionError, ParameterExtractor


class FailingAsyncLlm:
    async def astream(self, _messages):
        raise TimeoutError("upstream timeout")
        yield ""


class InvalidJsonSyncLlm:
    def invoke(self, _messages):
        return "not-json"


class SlowAsyncLlm:
    async def astream(self, _messages):
        await __import__("asyncio").sleep(2)
        yield ""


def _extractor(llm):
    extractor = object.__new__(ParameterExtractor)
    extractor.model = "qwen3.8-max"
    extractor.json_llm = llm
    extractor._build_message = lambda _path, _category: "message"
    return extractor


@pytest.mark.asyncio
async def test_async_model_failure_is_not_silenced(monkeypatch):
    monkeypatch.setattr(settings, "DASHSCOPE_MAX_RETRIES", 0)
    extractor = _extractor(FailingAsyncLlm())

    with pytest.raises(ParameterExtractionError, match="upstream timeout") as exc_info:
        await extractor.extract("参数图.jpg", category="E1倒换设备")

    assert "qwen3.8-max" in str(exc_info.value)
    assert "参数图.jpg" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, TimeoutError)


def test_invalid_json_is_not_converted_to_empty_parameters():
    extractor = _extractor(InvalidJsonSyncLlm())

    with pytest.raises(ParameterExtractionError, match="参数提取失败"):
        extractor.extract_sync("参数图.jpg", category="E1倒换设备")


@pytest.mark.asyncio
async def test_async_extraction_has_a_total_wait_deadline(monkeypatch):
    monkeypatch.setattr(settings, "DASHSCOPE_REQUEST_TIMEOUT", 10)
    monkeypatch.setattr(settings, "DASHSCOPE_TOTAL_TIMEOUT", 1)
    monkeypatch.setattr(settings, "DASHSCOPE_MAX_RETRIES", 5)
    extractor = _extractor(SlowAsyncLlm())

    with pytest.raises(ParameterExtractionError, match="提取总等待超时（上限 1 秒"):
        await extractor.extract("参数图.jpg", category="E1倒换设备")
