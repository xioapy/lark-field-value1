"""参数提取四层目录归属测试。"""

import json
from types import SimpleNamespace

import pytest

from features.parameter_extraction.parameter_extractor import ParameterExtractor


def _parse(payload: dict, category: str):
    extractor = object.__new__(ParameterExtractor)
    raw = SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))
    return extractor._parse_result(raw, category)


def test_image_primary_is_not_semantically_rewritten():
    parameters = _parse(
        {
            "parameters": [
                {
                    "一级": "产品规格信息",
                    "二级": "接口参数",
                    "参数名称": "E1接口",
                    "参数值": "BNC × 8",
                }
            ]
        },
        "E1倒换设备",
    )

    assert parameters[0].一级 == "产品规格信息"
    assert parameters[0].二级 == "接口参数"


def test_explicit_secondary_group_is_preserved():
    parameters = _parse(
        {
            "parameters": [
                {
                    "一级": "技术参数",
                    "二级": "电源参数",
                    "参数名称": "输入电压",
                    "参数值": "220V",
                }
            ]
        },
        "E1切换器",
    )

    assert parameters[0].一级 == "技术参数"
    assert parameters[0].二级 == "电源参数"


def test_model_primary_remains_when_source_category_missing():
    parameters = _parse(
        {
            "parameters": [
                {
                    "一级": "技术参数",
                    "二级": "接口参数",
                    "参数名称": "接口",
                    "参数值": "RJ45",
                }
            ]
        },
        "",
    )

    assert parameters[0].一级 == "技术参数"
    assert parameters[0].二级 == "接口参数"


def test_missing_hierarchy_is_rejected_instead_of_filled_by_backend():
    with pytest.raises(ValueError, match="缺少一级或二级"):
        _parse(
            {
                "parameters": [
                    {
                        "一级": "",
                        "二级": "",
                        "参数名称": "产品名称",
                        "参数值": "2路E1(2M)切换器",
                    }
                ]
            },
            "E1倒换设备",
        )
