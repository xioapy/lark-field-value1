from pathlib import Path
from io import BytesIO

from fastapi import FastAPI
from fastapi.testclient import TestClient
import openpyxl
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.field_mappings import router
from config import settings
from database import Base, get_db
from features.review_data.mapping_excel import build_mapping_workbook
from features.field_review.similarity_group_service import ensure_v5_migrated


def test_global_mapping_preview_replace_summary_and_export(tmp_path: Path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    with session_factory() as migration_db:
        ensure_v5_migrated(migration_db)
    app = FastAPI()
    app.include_router(router)

    def override_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(settings, "EXPORTS_DIR", tmp_path / "exports")
    source = tmp_path / "global.xlsx"
    build_mapping_workbook([{
        "category": "交换机",
        "source_path": "产品信息.基本参数.型号",
        "target_path": "技术参数.基本信息.型号",
        "source_type": "人工上传",
        "status": "enabled",
        "confidence": 1,
    }], source, file_type="global_mapping")
    client = TestClient(app)

    # 空规则库也必须能下载可编辑的统一格式空表，而不是返回 404。
    empty_export = client.get("/api/field-mappings/export")
    assert empty_export.status_code == 200
    empty_workbook = openpyxl.load_workbook(BytesIO(empty_export.content), data_only=True)
    assert empty_workbook["相似组"].max_row == 1
    assert {"相似组", "组成员", "归档规则", "变更历史", "_系统信息"}.issubset(empty_workbook.sheetnames)
    empty_workbook.close()

    preview_response = client.post(
        "/api/field-mappings/replace-preview",
        files={"file": (source.name, source.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert preview_response.status_code == 200
    preview = preview_response.json()
    assert preview["source_format"] == 4
    assert preview["groups"] == 1
    assert preview["changes"] >= 1

    replace_response = client.post(
        "/api/field-mappings/replace",
        files={"file": (source.name, source.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"expected_hash": preview["file_hash"], "expected_version": str(preview["version"])},
    )
    assert replace_response.status_code == 200
    assert client.get("/api/field-mappings/summary").json()["enabled"] == 1
    export = client.get("/api/field-mappings/export")
    assert export.status_code == 200
    assert export.content.startswith(b"PK")
