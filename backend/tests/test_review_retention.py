"""审核表人工保留字段筛选测试。"""

import openpyxl
import pytest

from features.lark_sync.syncer import Syncer, is_review_row_retained


@pytest.mark.parametrize("value", [True, 1, 1.0, "TRUE", " true ", "是", "Y", "yes"])
def test_explicit_true_values_are_retained(value):
    assert is_review_row_retained(value) is True


@pytest.mark.parametrize(
    "value",
    [False, 0, 0.0, None, "", "FALSE", "否", "N", "任意文本", 2],
)
def test_blank_false_and_unknown_values_are_not_retained(value):
    assert is_review_row_retained(value) is False


def test_review_reader_returns_all_artificially_retained_rows(tmp_path):
    review_path = tmp_path / "E1倒换设备.xlsx"
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["一级", "二级", "参数名称", "参数值", "是否新增", "人工保留"])
    worksheet.append(["产品规格", "接口", "双TRUE字段", "值1", True, "TRUE"])
    worksheet.append(["产品规格", "接口", "非新增字段", "值2", False, True])
    worksheet.append(["产品规格", "接口", "未审核字段", "值3", True, False])
    worksheet.append(["产品规格", "接口", "字符串双TRUE", "值4", "是", "yes"])
    workbook.save(review_path)
    workbook.close()

    syncer = Syncer.__new__(Syncer)
    rows = syncer._read_review_excel(str(review_path))

    assert [row["参数名称"] for row in rows] == [
        "双TRUE字段",
        "非新增字段",
        "字符串双TRUE",
    ]
