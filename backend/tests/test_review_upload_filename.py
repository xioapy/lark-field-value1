"""审核表上传文件名与原子替换测试。"""

from types import SimpleNamespace

import openpyxl
from fastapi import UploadFile

from api.tasks import download_review_excel, upload_review_excel, upload_review_excel_directory
from config import settings


class _Query:
    def __init__(self, task):
        self.task = task

    def filter(self, *_args):
        return self

    def first(self):
        return self.task


class _Database:
    def __init__(self, task):
        self.task = task
        self.committed = False

    def query(self, *_args):
        return _Query(self.task)

    def commit(self):
        self.committed = True


def _write_review(path):
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["一级", "二级", "参数名称", "参数值", "是否新增", "人工保留"])
    worksheet.append(["产品规格", "接口", "E1接口", "DB25", True, True])
    workbook.save(path)
    workbook.close()


def test_upload_preserves_filename_for_exact_lark_table_selection(tmp_path, monkeypatch):
    source_path = tmp_path / "source.xlsx"
    _write_review(source_path)
    exports_dir = tmp_path / "exports"
    monkeypatch.setattr(settings, "EXPORTS_DIR", exports_dir)

    task = SimpleNamespace(id="task-1", review_file=None, updated_at=None)
    database = _Database(task)
    with source_path.open("rb") as stream:
        result = upload_review_excel(
            "task-1",
            UploadFile(filename="E1倒换设备.xlsx", file=stream),
            database,
        )

    expected_path = exports_dir / "task-1" / "E1倒换设备.xlsx"
    assert result["filename"] == "E1倒换设备.xlsx"
    assert result["path"] == str(expected_path)
    assert expected_path.is_file()
    assert task.review_file == str(expected_path)
    assert database.committed is True
    assert list(expected_path.parent.glob(".upload-*.xlsx")) == []


def test_upload_review_directory_sets_batch_sync_input(tmp_path, monkeypatch):
    first_path = tmp_path / "分类A.xlsx"
    second_path = tmp_path / "分类B.xlsx"
    _write_review(first_path)
    _write_review(second_path)
    exports_dir = tmp_path / "exports"
    monkeypatch.setattr(settings, "EXPORTS_DIR", exports_dir)

    task = SimpleNamespace(id="task-1", review_file=None, updated_at=None)
    database = _Database(task)
    with first_path.open("rb") as first, second_path.open("rb") as second:
        result = upload_review_excel_directory(
            "task-1",
            [
                UploadFile(filename="分类A.xlsx", file=first),
                UploadFile(filename="分类B.xlsx", file=second),
            ],
            database,
        )

    review_dir = __import__("pathlib").Path(task.review_file)
    assert result["kind"] == "directory"
    assert result["file_count"] == 2
    assert review_dir.is_dir()
    assert sorted(path.name for path in review_dir.glob("*.xlsx")) == ["分类A.xlsx", "分类B.xlsx"]
    assert database.committed is True


def test_download_keeps_generated_zip_after_review_directory_upload(tmp_path, monkeypatch):
    exports_dir = tmp_path / "exports"
    task_dir = exports_dir / "task-1"
    uploaded_dir = task_dir / "review-upload-test"
    uploaded_dir.mkdir(parents=True)
    archive_path = task_dir / "批量审核表.zip"
    archive_path.write_bytes(b"zip")
    monkeypatch.setattr(settings, "EXPORTS_DIR", exports_dir)

    task = SimpleNamespace(id="task-1", review_file=str(uploaded_dir), updated_at=None)
    response = download_review_excel("task-1", _Database(task))

    assert __import__("pathlib").Path(response.path) == archive_path
    assert response.media_type == "application/zip"
