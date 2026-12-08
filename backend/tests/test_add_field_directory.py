"""新增参数目录的分类匹配测试。"""

from types import SimpleNamespace
import zipfile

import openpyxl
import pytest

from features.workflow.task_executor import TaskExecutor
from models.task import Parameter


def _write_add_fields(path, parameter_name):
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["一级", "二级", "参数名称", "参数值"])
    worksheet.append(["产品规格", "接口", parameter_name, "测试值"])
    workbook.save(path)
    workbook.close()


def test_add_field_directory_only_returns_exact_sku_category_matches(tmp_path):
    _write_add_fields(tmp_path / "分类A-新增参数.xlsx", "字段A")
    _write_add_fields(tmp_path / "分类B-新增参数.xlsx", "字段B")
    _write_add_fields(tmp_path / "无关分类-新增参数.xlsx", "无关字段")

    executor = TaskExecutor.__new__(TaskExecutor)
    executor.task = SimpleNamespace(add_field_file=str(tmp_path))

    result = executor._read_add_field_directory(["分类B", "分类A", "分类C"])

    assert list(result) == ["分类B", "分类A"]
    assert result["分类B"][0]["参数名称"] == "字段B"
    assert result["分类A"][0]["参数名称"] == "字段A"


def test_add_field_directory_keeps_rows_with_blank_primary_for_llm_assignment(tmp_path):
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["一级", "二级", "参数名称", "参数值"])
    # 一级可以留空，后续由 classify_additional_parameters 写入匹配结果。
    worksheet.append([None, "接口参数", "E1输入允许衰减", "0~6dB"])
    path = tmp_path / "分类A-新增参数.xlsx"
    workbook.save(path)
    workbook.close()

    executor = TaskExecutor.__new__(TaskExecutor)
    executor.task = SimpleNamespace(add_field_file=str(tmp_path))

    result = executor._read_add_field_directory(["分类A"])

    assert result["分类A"] == [{
        "一级": None,
        "二级": "接口参数",
        "参数名称": "E1输入允许衰减",
        "参数值": "0~6dB",
    }]


def test_add_field_directory_fails_when_nothing_matches(tmp_path):
    _write_add_fields(tmp_path / "无关分类-新增参数.xlsx", "字段")
    executor = TaskExecutor.__new__(TaskExecutor)
    executor.task = SimpleNamespace(add_field_file=str(tmp_path))

    with pytest.raises(ValueError, match="没有与典型 SKU 表分类匹配"):
        executor._read_add_field_directory(["分类A"])


def test_add_field_directory_rejects_nonconforming_filename(tmp_path):
    _write_add_fields(tmp_path / "分类A.xlsx", "字段")
    executor = TaskExecutor.__new__(TaskExecutor)
    executor.task = SimpleNamespace(add_field_file=str(tmp_path))

    with pytest.raises(ValueError, match="分类-新增参数"):
        executor._read_add_field_directory(["分类A"])


def test_find_add_field_path_preserves_actual_filename(tmp_path):
    path = tmp_path / " 分类A -新增参数.xlsx"
    _write_add_fields(path, "字段")

    assert TaskExecutor._find_add_field_path(tmp_path, "分类A") == path


def test_generate_review_zip_contains_one_workbook_per_matched_category(tmp_path):
    executor = TaskExecutor.__new__(TaskExecutor)
    parameter = Parameter(
        一级="产品规格",
        二级="接口",
        参数名称="测试字段",
        参数值="测试值",
        是否新增=True,
        人工保留=True,
    )

    archive_path, review_files = executor._generate_review_zip(
        {"分类B": [parameter], "分类A": [parameter]},
        tmp_path,
        "审核表.zip",
    )

    assert [path.name for path in review_files] == ["分类B.xlsx", "分类A.xlsx"]
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.namelist() == ["分类B.xlsx", "分类A.xlsx"]


def test_rewrite_add_field_workbook_updates_values_and_preserves_structure(tmp_path):
    path = tmp_path / "分类A-新增参数.xlsx"
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.title = "新增参数"
    worksheet.append(["备注", "一级", "二级", "参数名称", "参数值"])
    worksheet.append(["保留", None, " 光接口参数 ", " 光模块速率 ", " 155M（纯E1） "])
    worksheet["A2"].fill = openpyxl.styles.PatternFill("solid", fgColor="FFFF00")
    extra = workbook.create_sheet("说明")
    extra["A1"] = "不要删除"
    workbook.save(path)
    workbook.close()

    TaskExecutor._rewrite_add_field_workbook(path, [{
        "一级": "接口参数",
        "二级": "光接口参数",
        "参数名称": "光模块速率",
        "参数值": "155M(纯E1)",
    }])

    rewritten = openpyxl.load_workbook(path)
    assert rewritten.sheetnames == ["新增参数", "说明"]
    assert [rewritten.active.cell(2, column).value for column in range(1, 6)] == [
        "保留", "接口参数", "光接口参数", "光模块速率", "155M(纯E1)"
    ]
    assert rewritten.active["A2"].fill.fgColor.rgb == "00FFFF00"
    assert rewritten["说明"]["A1"].value == "不要删除"
    rewritten.close()


def test_rewrite_add_field_workbook_rejects_missing_standard_column(tmp_path):
    path = tmp_path / "缺列.xlsx"
    workbook = openpyxl.Workbook()
    workbook.active.append(["一级", "二级", "参数名称"])
    workbook.active.append([None, "接口", "速率"])
    workbook.save(path)
    workbook.close()

    with pytest.raises(ValueError, match="参数值"):
        TaskExecutor._rewrite_add_field_workbook(path, [{
            "一级": "接口参数", "二级": "接口", "参数名称": "速率", "参数值": "1G"
        }])
