"""图片 JSON 合法但四层目录不完整时的自动纠错测试。"""

import json

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from config import settings
from features.parameter_extraction.parameter_extractor import (
    ParameterExtractionError,
    ParameterExtractor,
    ParameterStructureError,
    ParameterValueConflictError,
    InvalidJsonModelOutputError,
)


def _payload(*, secondary: str) -> str:
    return json.dumps(
        {
            "parameters": [
                {
                    "一级": "技术参数" if secondary else "商品概述",
                    "二级": secondary,
                    "参数名称": "名称",
                    "参数值": "2E1(1+1备份)转26路电话+4路磁石",
                },
                {
                    "一级": "技术参数" if secondary else "物理特性",
                    "二级": "物理特性" if secondary else "",
                    "参数名称": "尺寸",
                    "参数值": "485×165×45mm",
                },
            ]
        },
        ensure_ascii=False,
    )


def _extractor(llm) -> ParameterExtractor:
    extractor = object.__new__(ParameterExtractor)
    extractor.model = "qwen3-vl-plus"
    extractor.json_llm = llm
    extractor._build_message = lambda _path, _category: HumanMessage(
        content="原始图片和提取提示词"
    )
    return extractor


def _conflicting_payload() -> str:
    return json.dumps(
        {
            "parameters": [
                {
                    "一级": "技术参数",
                    "二级": "物理特性",
                    "参数名称": "尺寸",
                    "参数值": "宽485×深135×高45(mm)",
                },
                {
                    "一级": "技术参数",
                    "二级": "物理特性",
                    "参数名称": "尺寸",
                    "参数值": "宽485×深220×高45(mm)",
                },
            ]
        },
        ensure_ascii=False,
    )


def _corrected_conflict_payload() -> str:
    return json.dumps(
        {
            "parameters": [
                {
                    "一级": "技术参数",
                    "二级": "物理特性",
                    "参数名称": "尺寸",
                    "参数值": "宽485×深220×高45(mm)",
                },
            ]
        },
        ensure_ascii=False,
    )


@pytest.mark.asyncio
async def test_missing_hierarchy_is_repaired_with_image_and_previous_json(monkeypatch):
    calls: list[list] = []

    class RepairingLlm:
        async def astream(self, messages):
            calls.append(messages)
            yield _payload(secondary="" if len(calls) == 1 else "商品概述")

    monkeypatch.setattr(settings, "DASHSCOPE_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "DASHSCOPE_STRUCTURE_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)
    monkeypatch.setattr(settings, "LLM_REQUEST_START_INTERVAL_MS", 0)
    retries: list[tuple[int, int, Exception]] = []

    async def on_retry(attempt: int, maximum: int, _delay: float, error: Exception):
        retries.append((attempt, maximum, error))

    result = await _extractor(RepairingLlm()).extract(
        "参数图.jpg",
        category="PCM复用设备",
        on_retry=on_retry,
    )

    assert [(item.一级, item.二级, item.参数名称) for item in result] == [
        ("技术参数", "商品概述", "名称"),
        ("技术参数", "物理特性", "尺寸"),
    ]
    assert len(calls) == 2
    assert len(calls[1]) == 3
    assert isinstance(calls[1][0], HumanMessage)
    assert isinstance(calls[1][1], AIMessage)
    assert '"二级": ""' in calls[1][1].content
    assert "页面字号最大、黑色粗体主标题作为一级" in calls[1][2].content
    assert [(attempt, maximum) for attempt, maximum, _ in retries] == [(1, 2)]
    assert isinstance(retries[0][2], ParameterStructureError)


@pytest.mark.asyncio
async def test_conflicting_values_are_repaired_with_generic_grounding_prompt(monkeypatch):
    calls: list[list] = []

    class RepairingLlm:
        async def astream(self, messages):
            calls.append(messages)
            yield _conflicting_payload() if len(calls) == 1 else _corrected_conflict_payload()

    monkeypatch.setattr(settings, "DASHSCOPE_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "DASHSCOPE_STRUCTURE_MAX_RETRIES", 1)
    monkeypatch.setattr(settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)
    monkeypatch.setattr(settings, "LLM_REQUEST_START_INTERVAL_MS", 0)
    retries: list[Exception] = []

    async def on_retry(_attempt: int, _maximum: int, _delay: float, error: Exception):
        retries.append(error)

    result = await _extractor(RepairingLlm()).extract(
        "参数图.jpg",
        category="PCM复用设备",
        on_retry=on_retry,
    )

    assert [item.参数值 for item in result] == ["宽485×深220×高45(mm)"]
    assert len(calls) == 2
    repair_prompt = calls[1][2].content
    assert "技术参数.物理特性.尺寸" in repair_prompt
    assert "宽485×深135×高45(mm)" in repair_prompt
    assert "宽485×深220×高45(mm)" in repair_prompt
    assert "不得依据产品类型、历史规格、常识或相似图片猜测" in repair_prompt
    assert isinstance(retries[0], ParameterValueConflictError)


@pytest.mark.asyncio
async def test_structure_repair_stops_after_two_retries_and_shares_window(monkeypatch):
    request_window_ids: list[int] = []
    extractor = _extractor(None)

    async def fake_invoke(_messages, _image_name, _on_retry, request_window, _on_request=None):
        request_window_ids.append(id(request_window))
        return _payload(secondary="")

    extractor._invoke_image_with_retries = fake_invoke
    monkeypatch.setattr(settings, "DASHSCOPE_STRUCTURE_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)

    with pytest.raises(ParameterExtractionError, match="参数“名称”缺少二级"):
        await extractor.extract("参数图.jpg", category="PCM复用设备")

    assert len(request_window_ids) == 3
    assert len(set(request_window_ids)) == 1


@pytest.mark.asyncio
async def test_invalid_json_retries_original_image_and_then_succeeds(monkeypatch):
    calls: list[list] = []

    class TruncatedThenValidLlm:
        async def astream(self, messages):
            calls.append(messages)
            if len(calls) == 1:
                yield AIMessageChunk(
                    content='{"parameters":[{"一级":"技术参数',
                    response_metadata={"finish_reason": "length", "request_id": "req-json"},
                )
                return
            yield _payload(secondary="基本信息")

    monkeypatch.setattr(settings, "DASHSCOPE_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "DASHSCOPE_INVALID_JSON_MAX_RETRIES", 3)
    monkeypatch.setattr(settings, "DASHSCOPE_RETRY_BACKOFF_MAX", 0)
    monkeypatch.setattr(settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)
    monkeypatch.setattr(settings, "LLM_REQUEST_START_INTERVAL_MS", 0)
    retries: list[Exception] = []

    async def on_retry(_attempt, _maximum, _delay, error):
        retries.append(error)

    result = await _extractor(TruncatedThenValidLlm()).extract(
        "参数图.jpg",
        category="PCM复用设备",
        on_retry=on_retry,
    )

    assert len(result) == 2
    assert len(calls) == 2
    assert len(calls[0]) == 1
    assert len(calls[1]) == 1
    assert calls[1][0] is calls[0][0]
    assert len(retries) == 1
    assert isinstance(retries[0], InvalidJsonModelOutputError)
    assert retries[0].diagnostics.finish_reason == "length"
    assert retries[0].diagnostics.response_tail.endswith("技术参数")


@pytest.mark.asyncio
async def test_invalid_json_has_independent_retry_limit_and_shared_window(monkeypatch):
    extractor = _extractor(None)
    request_window_ids: list[int] = []

    async def fake_invoke(_messages, _image_name, _on_retry, request_window, _on_request=None):
        request_window_ids.append(id(request_window))
        return AIMessageChunk(
            content='{"parameters":[{"参数值":"未结束',
            response_metadata={"finish_reason": "length", "request_id": "req-final"},
        )

    extractor._invoke_image_with_retries = fake_invoke
    monkeypatch.setattr(settings, "DASHSCOPE_INVALID_JSON_MAX_RETRIES", 3)
    monkeypatch.setattr(settings, "DASHSCOPE_RETRY_BACKOFF_MAX", 0)
    monkeypatch.setattr(settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)

    with pytest.raises(InvalidJsonModelOutputError) as exc_info:
        await extractor.extract("参数图.jpg", category="PCM复用设备")

    assert len(request_window_ids) == 4
    assert len(set(request_window_ids)) == 1
    assert exc_info.value.diagnostics.finish_reason == "length"
    assert exc_info.value.diagnostics.response_length > 0
    assert exc_info.value.diagnostics.last_chunk_metadata == {
        "finish_reason": "length",
        "request_id": "req-final",
    }
