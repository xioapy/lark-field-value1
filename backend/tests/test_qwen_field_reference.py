import openpyxl

from features.review_data.qwen_field_reference import build_qwen_field_references


def _write_review(path, rows):
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "审核表"
    sheet.append(["一级", "二级", "参数名称", "参数值", "是否新增", "人工保留"])
    for row in rows:
        sheet.append(row)
    workbook.save(path)


def test_qwen_reference_uses_matching_excel_filename_as_category(tmp_path):
    review_dir = tmp_path / "reviews"
    review_dir.mkdir()
    _write_review(
        review_dir / "PDH光端机.xlsx",
        [
            ["技术参数", "基本信息", "型号", "BY-1+1O-32E1", False, True],
            ["接口参数", "以太网", "网口速率", "10/100Base-T", False, False],
            ["技术参数", "基本信息", "空值字段", "", False, True],
        ],
    )
    _write_review(
        review_dir / "交换机.xlsx",
        [["技术参数", "基本信息", "型号", "不应读取", False, True]],
    )

    category, values = build_qwen_field_references(
        review_dir,
        table_name="PDH光端机",
        target_fields=[
            "技术参数.基本信息.型号",
            "接口参数.以太网.网口速率",
            "技术参数.基本信息.空值字段",
            "技术参数.基本信息.审核表不存在字段",
        ],
    )

    assert category == "PDH光端机"
    assert values == {
        "技术参数.基本信息.型号": "BY-1+1O-32E1",
        "接口参数.以太网.网口速率": "",
        "技术参数.基本信息.空值字段": "",
        "技术参数.基本信息.审核表不存在字段": "",
    }


def test_qwen_reference_uses_single_workbook_when_review_input_is_file(tmp_path):
    review_path = tmp_path / "PDH光端机.xlsx"
    _write_review(
        review_path,
        [["技术参数", "基本信息", "型号", "BY-2E1", False, True]],
    )

    category, values = build_qwen_field_references(
        review_path,
        table_name="飞书表名不同时仍可单表填写",
        target_fields=["技术参数.基本信息.型号"],
    )

    assert category == "PDH光端机"
    assert values == {"技术参数.基本信息.型号": "BY-2E1"}
