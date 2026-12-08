"""千问 JSON Schema 与新增参数一级候选归类测试。"""

import json
from types import SimpleNamespace

import pytest

from models.task import Parameter
from features.parameter_extraction.parameter_extractor import ParameterExtractionError, ParameterExtractor


class RecordingLlm:
    def __init__(self, payload: dict):
        self.payload = payload
        self.bound_kwargs = None
        self.messages = None

    def bind(self, **kwargs):
        self.bound_kwargs = kwargs
        return self

    async def ainvoke(self, messages):
        self.messages = messages
        return SimpleNamespace(content=json.dumps(self.payload, ensure_ascii=False))


class SequenceRecordingLlm(RecordingLlm):
    def __init__(self, payloads: list[dict]):
        super().__init__({})
        self.payloads = payloads
        self.calls: list[list] = []

    async def ainvoke(self, messages):
        self.calls.append(messages)
        payload = self.payloads[len(self.calls) - 1]
        return SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))


def _extractor(llm: RecordingLlm, model: str = "qwen3.8-max") -> ParameterExtractor:
    extractor = object.__new__(ParameterExtractor)
    extractor.model = model
    extractor.llm = llm
    return extractor


def _existing_parameters() -> list[Parameter]:
    return [
        Parameter(
            一级="接口说明",
            二级="E1(2M)接口参数",
            参数名称="E1接口",
            参数值="DB25 female × 2",
        ),
        Parameter(
            一级="技术参数",
            二级="监控参数",
            参数名称="监控接口",
            参数值="Console",
        ),
    ]


def test_primary_assignment_schema_injects_candidates_as_enum():
    response_format = ParameterExtractor._primary_assignment_response_format(
        ["接口说明", "技术参数"]
    )

    primary = response_format["json_schema"]["schema"]["properties"][
        "assignments"
    ]["items"]["properties"]["一级"]
    assert primary["enum"] == ["接口说明", "技术参数"]


def test_image_extraction_normalizes_all_parameter_text():
    extractor = object.__new__(ParameterExtractor)

    result = extractor._parse_result(SimpleNamespace(content=json.dumps({
        "parameters": [{
            "一级": " 技术　参数 ",
            "二级": "（性能）",
            "参数名称": "频响 ＞ 指标",
            "参数值": "300-600 Hz ＞ 12dB，600-3400 Hz > 15dB",
        }]
    }, ensure_ascii=False)))

    assert result[0].一级 == "技术 参数"
    assert result[0].二级 == "(性能)"
    assert result[0].参数名称 == "频响>指标"
    assert result[0].参数值 == "300-600Hz>12dB,600-3400Hz>15dB"


def test_image_extraction_preserves_secondary_alias_text():
    extractor = object.__new__(ParameterExtractor)

    result = extractor._parse_result(SimpleNamespace(content=json.dumps({
        "parameters": [{
            "一级": "技术参数",
            "二级": "商品概述",
            "参数名称": "型号",
            "参数值": "BY-1",
        }]
    }, ensure_ascii=False)))

    assert result[0].一级 == "技术参数"
    assert result[0].二级 == "商品概述"


def test_image_extraction_preserves_primary_alias_text():
    extractor = object.__new__(ParameterExtractor)

    result = extractor._parse_result(SimpleNamespace(content=json.dumps({
        "parameters": [{
            "一级": "接口说明",
            "二级": "E1接口",
            "参数名称": "阻抗",
            "参数值": "75Ω",
        }]
    }, ensure_ascii=False)))

    assert result[0].一级 == "接口说明"
    assert result[0].二级 == "E1接口"


@pytest.mark.asyncio
async def test_invalid_or_blank_added_primary_is_classified_from_existing_candidates():
    llm = RecordingLlm({
        "assignments": [
            {"row_index": 0, "一级": "接口说明"},
            {"row_index": 1, "一级": "技术参数"},
        ]
    })
    extractor = _extractor(llm)
    added = [
        {
            "分类": "E1倒换设备",
            "一级": None,
            "二级": "E1(2M)接口参数",
            "参数名称": "切换方式与时间",
            "参数值": "自动切换，切换时间<10ms",
        },
        {
            "分类": "E1倒换设备",
            "一级": "E1倒换设备",
            "二级": "监控与功能",
            "参数名称": "切换控制",
            "参数值": "支持手动切换",
        },
    ]

    result = await extractor.classify_additional_parameters(
        added,
        _existing_parameters(),
    )

    assert [row["一级"] for row in result] == ["接口说明", "技术参数"]
    assert added[0]["一级"] is None
    enum = llm.bound_kwargs["response_format"]["json_schema"]["schema"][
        "properties"
    ]["assignments"]["items"]["properties"]["一级"]["enum"]
    assert enum == ["接口说明", "技术参数"]


@pytest.mark.asyncio
async def test_existing_primary_is_canonicalized_without_model_call():
    llm = RecordingLlm({"assignments": []})
    extractor = _extractor(llm)

    result = await extractor.classify_additional_parameters(
        [{"一级": " 接口说明 ", "二级": "接口", "参数名称": "接口数", "参数值": 2}],
        _existing_parameters(),
    )

    assert result[0]["一级"] == "接口说明"
    assert llm.bound_kwargs is None


@pytest.mark.asyncio
async def test_qwen3_vl_plus_rejects_candidate_classification_without_schema():
    llm = RecordingLlm({})
    extractor = _extractor(llm, model="qwen3-vl-plus")

    with pytest.raises(ParameterExtractionError, match="JSON Schema"):
        await extractor.classify_additional_parameters(
            [{"一级": None, "二级": "接口", "参数名称": "接口数", "参数值": 2}],
            _existing_parameters(),
        )
    assert llm.bound_kwargs is None


@pytest.mark.asyncio
async def test_schema_validation_failure_retries_with_previous_output(monkeypatch):
    llm = SequenceRecordingLlm([
        {"assignments": []},
        {"assignments": [{"row_index": 0, "一级": "接口说明"}]},
    ])
    extractor = _extractor(llm)
    monkeypatch.setattr(
        "features.parameter_extraction.parameter_extractor.settings.DASHSCOPE_STRUCTURE_MAX_RETRIES",
        2,
    )

    result = await extractor.classify_additional_parameters(
        [{"一级": None, "二级": "接口", "参数名称": "接口数", "参数值": 2}],
        _existing_parameters(),
    )

    assert result[0]["一级"] == "接口说明"
    assert len(llm.calls) == 2
    assert "缺少行" in llm.calls[1][-1].content


@pytest.mark.asyncio
async def test_assignment_rejects_missing_rows_in_model_response():
    extractor = _extractor(RecordingLlm({"assignments": []}))

    with pytest.raises(ParameterExtractionError, match="缺少行"):
        await extractor.classify_additional_parameters(
            [{"一级": None, "二级": "接口", "参数名称": "接口数", "参数值": 2}],
            _existing_parameters(),
        )


@pytest.mark.asyncio
async def test_unsupported_model_rejects_candidate_classification():
    extractor = _extractor(RecordingLlm({}), model="qwen-vl-max")

    with pytest.raises(ParameterExtractionError, match="不支持.*JSON"):
        await extractor.classify_additional_parameters(
            [{"一级": None, "二级": "接口", "参数名称": "接口数", "参数值": 2}],
            _existing_parameters(),
        )


@pytest.mark.asyncio
async def test_unsupported_model_accepts_already_valid_primary_without_model_call():
    llm = RecordingLlm({})
    extractor = _extractor(llm, model="qwen-vl-max")

    result = await extractor.classify_additional_parameters(
        [{"一级": "接口说明", "二级": "接口", "参数名称": "接口数", "参数值": 2}],
        _existing_parameters(),
    )

    assert result[0]["一级"] == "接口说明"
    assert llm.bound_kwargs is None
