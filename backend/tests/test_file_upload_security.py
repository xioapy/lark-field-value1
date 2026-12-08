"""文件上传路径安全测试。"""

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pathlib import Path
import pytest

from api.files import resolve_upload_dir
from config import settings
from main import app


client = TestClient(app)


@pytest.mark.parametrize("category", ["../exports", "..", "a/b", "a\\b", "", "含中文"])
def test_upload_category_rejects_path_traversal(category, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    with pytest.raises(HTTPException, match="无效的上传分类"):
        resolve_upload_dir(category)


def test_upload_accepts_safe_category_and_stays_under_root(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    upload_dir = resolve_upload_dir("sku_files-1")

    assert upload_dir == (tmp_path / "uploads" / "sku_files-1").resolve()
    assert upload_dir.is_relative_to((tmp_path / "uploads").resolve())


def test_upload_api_rejects_traversal_before_writing(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    response = client.post(
        "/api/files/upload?category=../escaped",
        files={"file": ("E1.xlsx", b"test", "application/octet-stream")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "无效的上传分类"
    assert not (tmp_path / "escaped").exists()


def test_upload_api_writes_valid_file_inside_upload_root(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    response = client.post(
        "/api/files/upload?category=general",
        files={"file": ("E1.xlsx", b"xlsx-content", "application/octet-stream")},
    )

    assert response.status_code == 200
    uploaded_path = Path(response.json()["path"])
    assert (tmp_path / "uploads" / "general") in uploaded_path.parents
    assert uploaded_path.read_bytes() == b"xlsx-content"


def test_upload_directory_preserves_matching_business_filenames(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    response = client.post(
        "/api/files/upload-directory?category=add-fields&directory_name=新增参数",
        files=[
            ("files", ("分类A-新增参数.xlsx", b"a", "application/octet-stream")),
            ("files", ("分类B-新增参数.xlsx", b"b", "application/octet-stream")),
        ],
    )

    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "directory"
    assert body["file_count"] == 2
    uploaded_dir = Path(body["path"])
    assert (uploaded_dir / "分类A-新增参数.xlsx").read_bytes() == b"a"
    assert (uploaded_dir / "分类B-新增参数.xlsx").read_bytes() == b"b"


def test_upload_directory_rejects_wrong_filename(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    response = client.post(
        "/api/files/upload-directory?category=add-fields",
        files={"files": ("分类A.xlsx", b"a", "application/octet-stream")},
    )

    assert response.status_code == 400
    assert "分类-新增参数.xlsx" in response.json()["detail"]
