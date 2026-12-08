import json
from types import SimpleNamespace

import pytest

from models.task import Parameter
from features.shared.parameter_matcher import (
    ParameterFieldMapper,
    is_blank,
    normalize_parameter_key,
    normalize_sku,
    parameter_key,
    split_exact_parameters,
)


def parameter(value: str = "2 个") -> Parameter:
    return Parameter(一级="接口参数", 二级="E1", 参数名称="接口数量", 参数值=value)


def test_normalize_sku_preserves_identifier_shape():
    assert normalize_sku(100012681049) == "100012681049"
    assert normalize_sku(100.0) == "100"
    assert normalize_sku("1E+5") == "100000"
    assert normalize_sku("SKU-001") == "SKU-001"


def test_parameter_key_normalizes_full_width_dots_and_spaces():
    assert (
        normalize_parameter_key(" 接口参数 ． Ｅ１（２Ｍ） 。 接口数量 ")
        == "接口参数.E1(2M).接口数量"
    )


def test_parameter_key_escapes_dot_inside_structured_level():
    item = Parameter(
        一级="接口说明",
        二级="3.5mm音频接口参数",
        参数名称="音频接口",
        参数值="1个",
    )

    assert parameter_key(item) == r"接口说明.3\.5mm音频接口参数.音频接口"
    assert normalize_parameter_key(parameter_key(item)) == parameter_key(item)


def test_exact_match_and_conflicting_duplicate_values():
    split = split_exact_parameters(
        [parameter()], ["接口参数.E1.接口数量", "其他字段"]
    )
    assert split.exact["接口参数.E1.接口数量"].参数值 == "2 个"
    assert not split.unmatched
    assert not split.conflicts

    split = split_exact_parameters(
        [parameter("2 个"), parameter("4 个")], ["接口参数.E1.接口数量"]
    )
    assert not split.exact
    assert not split.unmatched
    assert split.conflicts[0][0] == "接口参数.E1.接口数量"


def test_exact_match_cleans_both_parameter_path_and_real_field_name():
    source = Parameter(
        一级=" 技术  参数 ",
        二级="Ｅ１（２Ｍ）",
        参数名称=" 接口  数量 ",
        参数值="２ 个",
    )

    split = split_exact_parameters(
        [source], ["技术 参数.E1(2M).接口 数量"]
    )

    assert list(split.exact) == ["技术 参数.E1(2M).接口 数量"]
    assert not split.unmatched


def test_exact_match_does_not_apply_semantic_hierarchy_aliases():
    source = Parameter(
        一级="接口参数",
        二级="基本信息",
        参数名称="接口数量",
        参数值="2 个",
    )
    real_field = "接口说明.商品概述.接口数量"

    split = split_exact_parameters([source], [real_field])

    assert not split.exact
    assert split.unmatched == [source]


def test_normalized_target_field_collision_is_ambiguous_and_excluded():
    source = Parameter(
        一级="接口参数",
        二级="E1（2M）",
        参数名称="接口数量",
        参数值="2 个",
    )
    fields = [
        "接口参数.E1（2M）.接口数量",
        "接口参数.E1(2M).接口数量",
    ]

    split = split_exact_parameters([source], fields)

    assert not split.exact
    assert not split.unmatched
    assert split.ambiguous == [
        ("接口参数.E1(2M).接口数量", [source], fields)
    ]
    assert split.excluded_target_fields == set(fields)


def test_duplicate_value_conflict_is_checked_after_text_cleaning():
    split = split_exact_parameters(
        [parameter(" ２  个 "), parameter("2 个")],
        ["接口参数.E1.接口数量"],
    )

    assert split.exact["接口参数.E1.接口数量"].参数值 == " ２  个 "
    assert not split.conflicts


def test_blank_policy_does_not_treat_zero_as_blank():
    assert is_blank(None)
    assert is_blank("  ")
    assert is_blank([])
    assert not is_blank(0)
    assert not is_blank("已有值")


@pytest.mark.asyncio
async def test_llm_mapping_enforces_source_field_and_value_allowlists():
    class FakeLlm:
        async def ainvoke(self, _messages):
            return SimpleNamespace(content=json.dumps({
                "mappings": [
                    {
                        "source_key": "接口参数.E1.接口数量",
                        "target_field": "E1 接口数",
                        "value": "2 个",
                        "reason": "语义一致",
                        "confidence": 0.82,
                    },
                    {
                        "source_key": "接口参数.E1.接口数量",
                        "target_field": "越权字段",
                        "value": "2 个",
                        "confidence": 1,
                    },
                    {
                        "source_key": "接口参数.E1.接口数量",
                        "target_field": "备用字段",
                        "value": "被模型改写",
                        "confidence": 1,
                    },
                ]
            }, ensure_ascii=False))

    mapper = ParameterFieldMapper.__new__(ParameterFieldMapper)
    mapper.llm = FakeLlm()
    mappings = await mapper.map_parameters([parameter()], ["E1 接口数", "备用字段"])
    assert len(mappings) == 1
    assert mappings[0].target_field == "E1 接口数"
    assert mappings[0].confidence == pytest.approx(0.82)


@pytest.mark.asyncio
async def test_llm_mapping_uses_cleaned_field_name_and_restores_real_name():
    class FakeLlm:
        async def ainvoke(self, messages):
            prompt = messages[0].content
            assert "接口参数.E1(2M).接口数量" in prompt
            return SimpleNamespace(content=json.dumps({
                "mappings": [{
                    "source_key": "接口参数.E1(2M).端口数",
                    "target_field": "接口参数.E1(2M).接口数量",
                    "value": "2 个",
                    "reason": "语义一致",
                    "confidence": 0.9,
                }]
            }, ensure_ascii=False))

    mapper = ParameterFieldMapper.__new__(ParameterFieldMapper)
    mapper.llm = FakeLlm()
    source = Parameter(
        一级="接口参数",
        二级="E1（2M）",
        参数名称="端口数",
        参数值="2 个",
    )
    real_field = "接口参数.E1（2M）.接口数量"

    mappings = await mapper.map_parameters([source], [real_field])

    assert len(mappings) == 1
    assert mappings[0].target_field == real_field


@pytest.mark.asyncio
async def test_llm_mapping_rejects_semantically_rewritten_source_and_target_paths():
    class FakeLlm:
        async def ainvoke(self, _messages):
            return SimpleNamespace(content=json.dumps({
                "mappings": [{
                    "source_key": "接口说明.商品概述.端口数",
                    "target_field": "接口参数.基本信息.接口数量",
                    "value": "2 个(标配)",
                    "reason": "语义一致",
                    "confidence": 0.9,
                }]
            }, ensure_ascii=False))

    mapper = ParameterFieldMapper.__new__(ParameterFieldMapper)
    mapper.llm = FakeLlm()
    source = Parameter(
        一级="接口参数",
        二级="基本信息",
        参数名称="端口数",
        参数值="２　个（标配）",
    )

    mappings = await mapper.map_parameters(
        [source], ["接口说明.商品概述.接口数量"]
    )

    assert mappings == []


@pytest.mark.asyncio
async def test_llm_mapping_includes_excel_category_role_and_review_value_reference():
    captured = {}

    class FakeLlm:
        async def ainvoke(self, messages):
            captured["prompt"] = messages[0].content
            return SimpleNamespace(content=json.dumps({"mappings": [{
                "source_key": "产品规格信息.产品概述.产品型号",
                "target_field": "技术参数.基本信息.型号",
                "value": "BY-PCM-2E1-8P6H1E",
                "reason": "型号语义与格式一致",
                "confidence": 0.96,
            }]}, ensure_ascii=False))

    mapper = ParameterFieldMapper.__new__(ParameterFieldMapper)
    mapper.llm = FakeLlm()
    source = Parameter(
        一级="产品规格信息",
        二级="产品概述",
        参数名称="产品型号",
        参数值="BY-PCM-2E1-8P6H1E",
    )
    mappings = await mapper.map_parameters(
        [source],
        ["技术参数.基本信息.型号"],
        category="PDH光端机",
        target_field_values={"技术参数.基本信息.型号": "BY-1+1O-32E1-6GV8EV-40/80KM"},
    )

    assert len(mappings) == 1
    assert "通信设备产品规格与技术参数结构化提取专家" in captured["prompt"]
    assert "产品品类“PDH光端机”" in captured["prompt"]
    assert '"review_value": "BY-1+1O-32E1-6GV8EV-40/80KM"' in captured["prompt"]
    assert "禁止把 review_value 作为当前 SKU 的填写值" in captured["prompt"]


@pytest.mark.asyncio
async def test_llm_mapping_rejects_review_value_as_current_sku_value():
    class FakeLlm:
        async def ainvoke(self, _messages):
            return SimpleNamespace(content=json.dumps({"mappings": [{
                "source_key": "产品规格信息.产品概述.产品型号",
                "target_field": "技术参数.基本信息.型号",
                "value": "审核表历史型号",
                "reason": "错误复用审核表参考值",
                "confidence": 0.99,
            }]}, ensure_ascii=False))

    mapper = ParameterFieldMapper.__new__(ParameterFieldMapper)
    mapper.llm = FakeLlm()
    mappings = await mapper.map_parameters(
        [
            Parameter(
                一级="产品规格信息",
                二级="产品概述",
                参数名称="产品型号",
                参数值="当前图片型号",
            )
        ],
        ["技术参数.基本信息.型号"],
        category="PDH光端机",
        target_field_values={"技术参数.基本信息.型号": "审核表历史型号"},
    )

    assert mappings == []
