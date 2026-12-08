"""参数来源标记与新增字段表层级合并测试。"""

import pytest

from models.task import Parameter
from features.parameter_extraction.merger import (
    MERGE_ORDER_VERSION,
    Merger,
    normalize_parameter_text,
    normalize_parameter_value,
)


def _parameter(primary: str, secondary: str, name: str, value: str = "值") -> Parameter:
    return Parameter(一级=primary, 二级=secondary, 参数名称=name, 参数值=value)


def _sized_result(
    count: int,
    first: list[Parameter],
    prefix: str,
) -> list[Parameter]:
    return first + [
        _parameter(f"{prefix}一级", f"{prefix}二级", f"{prefix}参数{index}")
        for index in range(count - len(first))
    ]


def test_shared_text_normalizer_unifies_width_whitespace_and_round_brackets():
    assert normalize_parameter_text("  Ｅ１　（２Ｍ）  接口  ") == "E1 (2M) 接口"


def test_shared_text_normalizer_removes_spaces_around_comparison_symbols():
    assert (
        normalize_parameter_value("300-600 Hz ＞ 12dB，600-3400 Hz > 15dB")
        == "300-600Hz>12dB,600-3400Hz>15dB"
    )


def test_specification_value_variants_share_one_canonical_form():
    variants = [
        "300-600Hz>12dB，600-3400Hz>15dB",
        "300-600 Hz＞12dB，600-3400 Hz＞15dB",
        "300-600 Hz > 12 dB, 600-3400 Hz > 15 dB",
    ]

    assert {
        normalize_parameter_value(value) for value in variants
    } == {"300-600Hz>12dB,600-3400Hz>15dB"}
    assert normalize_parameter_value("DB 25") == "DB 25"


def test_specification_value_unifies_minus_and_dash_variants():
    variants = ["-48V", "−48V", "–48V", "－48 V"]

    assert {normalize_parameter_value(value) for value in variants} == {"-48V"}
    assert normalize_parameter_value("DB25 female × 2") == "DB25 female × 2"


def test_extracted_parameters_are_not_marked_as_additional_without_add_field_file():
    result = Merger().merge(
        [
            Parameter(
                一级="技术参数",
                二级="接口参数",
                参数名称="E1接口",
                参数值="DB25 female × 2",
            )
        ],
        [],
    )

    assert len(result) == 1
    assert result[0].是否新增 is False
    assert result[0].人工保留 is True


def test_add_field_primary_is_not_semantically_rewritten():
    result = Merger().merge(
        [],
        [{
            "分类": "E1倒换设备",
            "一级": "产品规格信息",
            "二级": "产品概述",
            "参数名称": "产品名称",
            "参数值": "2路E1(2M)切换器",
        }],
    )

    assert result[0].一级 == "产品规格信息"
    assert result[0].二级 == "产品概述"
    assert result[0].是否新增 is True
    assert result[0].人工保留 is True


def test_add_field_cannot_fall_back_to_product_category_as_primary():
    with pytest.raises(ValueError, match="缺少经候选项归类后的一级目录"):
        Merger().merge(
            [],
            [{
                "分类": "E1倒换设备",
                "一级": None,
                "二级": "E1(2M)接口参数",
                "参数名称": "切换方式与时间",
                "参数值": "自动切换，切换时间< 10ms",
            }],
        )


def test_add_field_excel_values_are_normalized_to_strings():
    result = Merger().merge(
        [],
        [{
            "分类": " 设备分类 ",
            "一级": " 技术参数 ",
            "二级": " 性能参数 ",
            "参数名称": " 速率 ",
            "参数值": 100,
        }],
    )

    assert result[0].一级 == "技术参数"
    assert result[0].二级 == "性能参数"
    assert result[0].参数名称 == "速率"
    assert result[0].参数值 == "100"


def test_only_add_field_rows_are_marked_as_additional():
    result = Merger().merge(
        [
            Parameter(
                一级="技术参数",
                二级="接口参数",
                参数名称="E1接口",
                参数值="DB25 female × 2",
            )
        ],
        [
            {
                "一级": "产品规格信息",
                "二级": "产品概述",
                "参数名称": "产品名称",
                "参数值": "2路E1(2M)切换器",
            }
        ],
    )

    flags_by_name = {parameter.参数名称: parameter.是否新增 for parameter in result}
    assert flags_by_name == {"E1接口": False, "产品名称": True}
    assert all(parameter.人工保留 is True for parameter in result)


def test_duplicate_path_ignores_value_and_keeps_first_value():
    result = Merger().merge(
        [
            Parameter(
                一级="产品规格信息",
                二级="产品概述",
                参数名称="产品型号",
                参数值="BY-CE8",
            ),
            Parameter(
                一级="产品规格信息",
                二级="产品概述",
                参数名称="产品型号",
                参数值="BY-SWE1-201",
            ),
        ],
        [],
    )

    assert len(result) == 1
    assert result[0].参数值 == "BY-CE8"
    assert result[0].是否新增 is False


def test_merger_keeps_semantically_similar_but_different_paths():
    result = Merger().merge(
        [
            Parameter(
                一级="产品规格信息",
                二级="产品概述",
                参数名称="产品型号",
                参数值="BY-CE8",
            )
        ],
        [
            {
                "一级": "技术参数",
                "二级": "产品概述",
                "参数名称": "产品型号",
                "参数值": "BY-SWE1-201",
            }
        ],
    )

    assert len(result) == 2
    assert [item.一级 for item in result] == ["产品规格信息", "技术参数"]
    assert [item.参数值 for item in result] == ["BY-CE8", "BY-SWE1-201"]


def test_path_normalization_is_written_and_used_for_case_insensitive_deduplication():
    result = Merger().merge(
        [
            Parameter(
                一级="  接口\u3000说明  ",
                二级="Ｅ１（２Ｍ）  接口参数",
                参数名称="e1  PORT",
                参数值="首值",
            )
        ],
        [
            {
                "一级": "接口 说明",
                "二级": "E1(2M) 接口参数",
                "参数名称": "E1 port",
                "参数值": "后值",
            }
        ],
    )

    assert len(result) == 1
    assert result[0].一级 == "接口 说明"
    assert result[0].二级 == "E1(2M) 接口参数"
    assert result[0].参数名称 == "e1 PORT"
    assert result[0].参数值 == "首值"
    assert result[0].是否新增 is False


def test_only_all_additional_duplicates_remain_marked_as_additional():
    add_fields = [
        {
            "一级": "技术参数",
            "二级": "接口参数",
            "参数名称": "E1接口",
            "参数值": "首值",
        },
        {
            "一级": "技术参数",
            "二级": "接口参数",
            "参数名称": "E1接口",
            "参数值": "后值",
        },
    ]

    result = Merger().merge([], add_fields)

    assert len(result) == 1
    assert result[0].参数值 == "首值"
    assert result[0].是否新增 is True


def test_same_parameter_name_under_different_path_is_not_merged():
    result = Merger().merge(
        [
            Parameter(
                一级="技术参数",
                二级="电源参数",
                参数名称="功耗",
                参数值="5W",
            ),
            Parameter(
                一级="技术参数",
                二级="整机参数",
                参数名称="功耗",
                参数值="20W",
            ),
        ],
        [],
    )

    assert len(result) == 2


def test_ranked_merge_uses_51_item_result_as_anchor_and_keeps_bad_group_later():
    malformed = _parameter(
        "E1(2M)接口参数",
        "E1(2M)接口参数",
        "E1输入口允许衰减",
    )
    results = [
        _sized_result(47, [malformed], "图0"),
        _sized_result(50, [_parameter("接口说明", "E1(2M)接口参数", "阻抗")], "图1"),
        _sized_result(42, [_parameter("商品概述", "商品概述", "名称")], "图2"),
        _sized_result(38, [_parameter("基本信息", "基本信息", "型号")], "图3"),
        _sized_result(
            51,
            [
                _parameter("技术参数", "尺寸标注", "尺寸"),
                _parameter("技术参数", "基本信息", "名称"),
                _parameter("技术参数", "E1(2M)接口参数", "E1输入口允许衰减"),
            ],
            "图4",
        ),
    ]

    merged, ordering = Merger().merge_ranked(
        results,
        [],
        [{"image_index": index + 1, "image_path": f"图{index}.jpg"} for index in range(5)],
    )

    assert ordering["version"] == MERGE_ORDER_VERSION
    assert ordering["anchor"] == {
        "source_index": 4,
        "image_index": 5,
        "image_path": "图4.jpg",
        "unique_parameter_count": 51,
    }
    assert [item["unique_parameter_count"] for item in ordering["processing_order"]] == [
        51, 50, 47, 42, 38,
    ]
    assert (merged[0].一级, merged[0].二级, merged[0].参数名称) == (
        "技术参数",
        "尺寸标注",
        "尺寸",
    )
    malformed_index = next(
        index
        for index, parameter in enumerate(merged)
        if parameter.一级 == "E1(2M)接口参数"
    )
    assert malformed_index > 50


def test_ranked_merge_appends_to_existing_groups_and_preserves_additional_row_order():
    anchor = [
        _parameter("技术参数", "基本信息", "名称"),
        _parameter("技术参数", "基本信息", "型号"),
        _parameter("技术参数", "接口参数", "接口数量"),
        _parameter("技术参数", "接口参数", "接口类型"),
    ]
    supplement = [
        _parameter("技术参数", "基本信息", "功能描述"),
        _parameter("扩展参数", "告警", "告警方式"),
    ]
    additions = [
        {"一级": "技术参数", "二级": "基本信息", "参数名称": "品牌", "参数值": "博扬"},
        {"一级": "新增目录", "二级": "其他", "参数名称": "新增一", "参数值": "1"},
        {"一级": "新增目录", "二级": "其他", "参数名称": "新增二", "参数值": "2"},
    ]

    merged, _ = Merger().merge_ranked([anchor, supplement], additions)

    assert [(item.一级, item.二级, item.参数名称) for item in merged] == [
        ("技术参数", "基本信息", "名称"),
        ("技术参数", "基本信息", "型号"),
        ("技术参数", "基本信息", "功能描述"),
        ("技术参数", "基本信息", "品牌"),
        ("技术参数", "接口参数", "接口数量"),
        ("技术参数", "接口参数", "接口类型"),
        ("扩展参数", "告警", "告警方式"),
        ("新增目录", "其他", "新增一"),
        ("新增目录", "其他", "新增二"),
    ]


def test_ranked_merge_clusters_primary_and_secondary_like_pcm_review():
    anchor = [
        _parameter("技术参数", "尺寸图示", "尺寸"),
        _parameter("技术参数", "基本信息", "名称"),
        _parameter("技术参数", "基本信息", "型号"),
        _parameter("技术参数", "物理特性", "业务端口"),
        _parameter("接口说明", "E1(2M)接口参数", "阻抗"),
        _parameter("接口说明", "电话口参数", "电话接口"),
    ]
    supplement = [
        _parameter("技术参数", "基本信息", "功能描述"),
        _parameter("技术参数", "尺寸", "含挂耳尺寸"),
        _parameter("技术参数", "尺寸", "备注"),
        _parameter("商品概述", "商品概述", "名称"),
    ]

    merged, ordering = Merger().merge_ranked([anchor, supplement], [])

    assert ordering["anchor"]["source_index"] == 0
    assert [(item.一级, item.二级, item.参数名称) for item in merged] == [
        ("技术参数", "尺寸图示", "尺寸"),
        ("技术参数", "基本信息", "名称"),
        ("技术参数", "基本信息", "型号"),
        ("技术参数", "基本信息", "功能描述"),
        ("技术参数", "物理特性", "业务端口"),
        ("技术参数", "尺寸", "含挂耳尺寸"),
        ("技术参数", "尺寸", "备注"),
        ("接口说明", "E1(2M)接口参数", "阻抗"),
        ("接口说明", "电话口参数", "电话接口"),
        ("商品概述", "商品概述", "名称"),
    ]


def test_ranked_merge_tie_uses_source_order_and_anchor_value_wins():
    first = [
        _parameter("技术参数", "基本信息", "型号", "基准值"),
        _parameter("技术参数", "基本信息", "名称"),
    ]
    second = [
        _parameter("技术参数", "基本信息", "型号", "后值"),
        _parameter("其他参数", "其他", "名称"),
    ]

    merged, ordering = Merger().merge_ranked([first, second], [])

    assert ordering["anchor"]["source_index"] == 0
    assert merged[0].参数值 == "基准值"
    assert sum(parameter.参数名称 == "名称" for parameter in merged) == 2
