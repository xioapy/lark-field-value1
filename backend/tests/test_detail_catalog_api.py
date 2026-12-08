from io import BytesIO

import openpyxl
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.detail_catalog import router
from database import Base, get_db
from features.detail_catalog.detail_path_index_service import rebuild_path_index


def make_workbook():
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.title = "产品分类"
    worksheet.append(["大类", "小类", "SKU"])
    worksheet.append(["传输设备", "光端机", "1001"])
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def test_category_import_api_inspect_preview_replace_and_list(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    app = FastAPI()
    app.include_router(router)

    def override_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    monkeypatch.setattr(
        "features.detail_catalog.detail_catalog_service.schedule_path_index_rebuild",
        lambda: False,
    )
    content = make_workbook()
    files = {"file": ("分类.xlsx", content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}

    inspect_response = client.post("/api/detail-catalog/category-import/inspect", files=files)
    assert inspect_response.status_code == 200
    assert inspect_response.json()["sheets"][0]["name"] == "产品分类"

    data = {
        "sheet_name": "产品分类",
        "major_column": "大类",
        "minor_column": "小类",
        "sku_column": "SKU",
    }
    preview_response = client.post("/api/detail-catalog/category-import/preview", files=files, data=data)
    assert preview_response.status_code == 200
    preview = preview_response.json()
    replace_response = client.post(
        "/api/detail-catalog/category-import/replace",
        files=files,
        data={**data, "expected_hash": preview["file_hash"], "expected_version": preview["expected_version"]},
    )
    assert replace_response.status_code == 200
    assert replace_response.json()["row_count"] == 1
    with session_factory() as db:
        rebuild_path_index(db)
    assert client.get("/api/detail-catalog/categories").json()["items"] == [
        {"major": "传输设备", "minors": ["光端机"]}
    ]
    reviews_response = client.get("/api/detail-catalog/category-reviews")
    assert reviews_response.status_code == 200
    assert reviews_response.json() == {"items": [], "pending_skus": 0, "pending_tasks": 0}
    stale_resolution = client.post(
        "/api/detail-catalog/category-reviews/resolve",
        json={"skus": ["1001"], "major": "传输设备", "minor": "光端机"},
    )
    assert stale_resolution.status_code == 409


def test_category_import_api_rejects_non_xlsx():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    response = client.post(
        "/api/detail-catalog/category-import/inspect",
        files={"file": ("分类.csv", b"a,b,c", "text/csv")},
    )
    assert response.status_code == 400
