"""审核 ZIP/目录的安全校验与解析测试。"""

from io import BytesIO
import zipfile

import openpyxl
import pytest

from features.review_data.review_artifacts import extract_review_zip, list_review_workbooks


def _review_bytes() -> bytes:
    stream = BytesIO()
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["一级", "二级", "参数名称", "参数值", "是否新增", "人工保留"])
    worksheet.append(["产品规格", "接口", "测试字段", "测试值", False, True])
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


def test_extract_review_zip_flattens_and_validates_workbooks(tmp_path):
    archive_path = tmp_path / "review.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("审核结果/分类B.xlsx", _review_bytes())
        archive.writestr("审核结果/分类A.xlsx", _review_bytes())

    destination, details = extract_review_zip(archive_path, tmp_path)

    assert [item["filename"] for item in details] == ["分类B.xlsx", "分类A.xlsx"]
    assert [path.name for path in list_review_workbooks(destination)] == ["分类A.xlsx", "分类B.xlsx"]


def test_extract_review_zip_rejects_path_traversal(tmp_path):
    archive_path = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("../分类A.xlsx", _review_bytes())

    with pytest.raises(ValueError, match="不安全路径"):
        extract_review_zip(archive_path, tmp_path)


def test_extract_review_zip_rejects_non_excel_files(tmp_path):
    archive_path = tmp_path / "mixed.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("分类A.xlsx", _review_bytes())
        archive.writestr("说明.txt", "invalid")

    with pytest.raises(ValueError, match="只能包含 .xlsx"):
        extract_review_zip(archive_path, tmp_path)
