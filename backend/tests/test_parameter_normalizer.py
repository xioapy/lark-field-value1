"""参数目录仅做字符级清洗，不做同义词改写。"""

from models.task import Parameter
from features.parameter_extraction.merger import Merger
from features.parameter_extraction.parameter_normalizer import (
    normalize_parameter_hierarchy,
    normalize_parameter_text,
    normalize_parameter_value,
)


def test_circled_numbers_remain_distinct_in_parameter_names():
    assert normalize_parameter_text("①内部导体") == "①内部导体"
    assert normalize_parameter_text("⑩屏蔽层") == "⑩屏蔽层"
    assert normalize_parameter_text("１内部导体") == "1内部导体"
    assert normalize_parameter_value("①内部导体") == "1内部导体"


def test_secondary_text_is_only_character_cleaned():
    assert normalize_parameter_hierarchy("二级", "　商品　概述　") == "商品 概述"


def test_primary_and_secondary_semantics_are_preserved():
    assert normalize_parameter_hierarchy("一级", " 接口 说明 ") == "接口 说明"
    assert normalize_parameter_hierarchy("一级", " 产品　规格 信息 ") == "产品 规格 信息"
    assert normalize_parameter_hierarchy("一级", "商品概述") == "商品概述"
    assert normalize_parameter_hierarchy("二级", "产品特点") == "产品特点"


def test_product_specification_primary_is_preserved():
    assert normalize_parameter_hierarchy("一级", "产品规格信息") == "产品规格信息"


def test_merger_does_not_deduplicate_secondary_alias_paths():
    result = Merger().merge(
        [
            Parameter(
                一级="技术参数",
                二级="商品概述",
                参数名称="型号",
                参数值="BY-1",
            )
        ],
        [
            {
                "一级": "技术参数",
                "二级": "基本信息",
                "参数名称": "型号",
                "参数值": "BY-2",
            }
        ],
    )

    assert len(result) == 2
    assert [item.二级 for item in result] == ["商品概述", "基本信息"]


def test_merger_does_not_deduplicate_primary_alias_paths():
    result = Merger().merge(
        [
            Parameter(
                一级="接口说明",
                二级="E1 接口",
                参数名称="阻抗",
                参数值="75Ω",
            )
        ],
        [
            {
                "一级": "接口参数",
                "二级": "E1 接口",
                "参数名称": "阻抗",
                "参数值": "120Ω",
            }
        ],
    )

    assert len(result) == 2
    assert [item.一级 for item in result] == ["接口说明", "接口参数"]
