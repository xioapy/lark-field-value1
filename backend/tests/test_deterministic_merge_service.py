import pytest

from features.parameter_extraction.deterministic_merge_service import DeterministicMergeService
from features.review_data.traceability import source_parameters_from_markdown, validate_final_traceability


def _records(source_file: str, sku: str, source_type: str, order: int, markdown: str):
    return source_parameters_from_markdown(
        source_file=source_file,
        sku=sku,
        source_type=source_type,
        source_order=order,
        markdown=markdown,
    )


def test_reference_sku_only_field_is_not_marked_new():
    baseline = _records(
        "base.md", "base", "base_sku", 1,
        "技术参数.基本信息.型号:A\n技术参数.物理特性.尺寸:1U",
    )
    mapped = _records(
        "other.md", "other", "reference_sku", 2,
        "技术参数.基本信息.型号:B\n技术参数.基本信息.名称:设备",
    )

    result = DeterministicMergeService.merge(baseline, mapped).parameters

    assert [item.parameter.参数名称 for item in result] == ["型号", "名称", "尺寸"]
    assert result[0].parameter.参数值 == "A"
    assert result[0].original_ids == ("F001-P001", "F002-P001")
    assert result[1].parameter.是否新增 is False


def test_only_additional_source_field_is_marked_new():
    baseline = _records(
        "base.md", "base", "base_sku", 1,
        "技术参数.基本信息.型号:A",
    )
    additional = _records(
        "additional.xlsx", "新增参数表", "additional", 2,
        "技术参数.基本信息.名称:设备",
    )

    result = DeterministicMergeService.merge(baseline, additional).parameters

    assert result[1].parameter.是否新增 is True


def test_field_with_reference_sku_and_additional_sources_is_not_marked_new():
    baseline = _records(
        "base.md", "base", "base_sku", 1,
        "技术参数.基本信息.型号:A",
    )
    reference = _records(
        "other.md", "other", "reference_sku", 2,
        "技术参数.基本信息.名称:设备",
    )
    additional = _records(
        "additional.xlsx", "新增参数表", "additional", 3,
        "技术参数.基本信息.名称:设备",
    )

    result = DeterministicMergeService.merge(baseline, reference + additional).parameters

    assert result[1].original_ids == ("F002-P001", "F003-P001")
    assert result[1].parameter.是否新增 is False


def test_new_secondary_is_inserted_at_the_end_of_its_primary_group():
    baseline = _records(
        "base.md", "base", "base_sku", 1,
        "技术参数.基本信息.型号:A\n接口说明.电源.供电:AC 220V",
    )
    additions = _records(
        "other.md", "other", "reference_sku", 2,
        "技术参数.功能.网管:支持\n接口说明.电源.DC:-48V",
    )

    result = DeterministicMergeService.merge(baseline, additions).parameters

    assert [
        f"{item.parameter.一级}.{item.parameter.二级}.{item.parameter.参数名称}"
        for item in result
    ] == [
        "技术参数.基本信息.型号",
        "技术参数.功能.网管",
        "接口说明.电源.供电",
        "接口说明.电源.DC",
    ]


def test_new_primary_is_rejected():
    baseline = _records("base.md", "base", "base_sku", 1, "技术参数.基本信息.型号:A")
    additions = _records("other.md", "other", "reference_sku", 2, "接口说明.接口.速率:1G")

    with pytest.raises(ValueError, match="一级不在基准"):
        DeterministicMergeService.merge(baseline, additions)


def test_traceability_accepts_deleted_source_only_when_it_is_not_in_final_rows():
    baseline = _records("base.md", "base", "base_sku", 1, "技术参数.基本信息.型号:A")
    deleted = _records("other.md", "other", "reference_sku", 2, "技术参数.基本信息.临时字段:X")
    result = DeterministicMergeService.merge(baseline, []).parameters

    report = validate_final_traceability(
        result,
        baseline + deleted,
        deleted_ids={deleted[0].original_id},
    )

    assert report["covered_id_count"] == 1
    assert report["deleted_id_count"] == 1
