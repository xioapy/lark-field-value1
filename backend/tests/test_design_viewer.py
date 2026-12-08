from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import design_app
from database import Base
from schemas.task import DetailSkuParameter


def test_viewer_reads_new_commits_but_cannot_write_or_start_tasks(tmp_path, monkeypatch):
    path = tmp_path / "reviewed.db"
    writer = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(writer)
    reader = create_engine(f"sqlite:///file:{path.as_posix()}?mode=ro&uri=true", connect_args={"check_same_thread": False})
    monkeypatch.setattr(design_app, "SessionLocal", sessionmaker(bind=reader))
    monkeypatch.setattr("features.detail_catalog.detail_path_index_service.schedule_path_index_rebuild", lambda: pytest.fail("设计端不能重建索引"))
    with TestClient(design_app.app) as client:
        assert client.get("/health").json()["mode"] == "design"
        assert client.get("/api/detail-catalog/categories").json()["items"] == []
        assert client.get("/api/detail-catalog/skus").json()["items"] == []
        with sessionmaker(bind=writer)() as db:
            db.add(DetailSkuParameter(
                sku="new-reviewed-sku", position=1, source_path="A.B.C",
                source_task_id="reviewed", source_completed_at=datetime.now(),
            ))
            db.commit()
        assert client.get("/api/detail-catalog/skus").json()["items"][0]["sku"] == "new-reviewed-sku"
        assert client.post("/api/detail-catalog/category-reviews/resolve", json={}).status_code == 404
        assert client.post("/api/tasks", json={}).status_code == 404
        assert client.get("/api/config").status_code == 404
        sessions = design_app.readonly_db()
        db = next(sessions)
        with pytest.raises(OperationalError):
            db.execute(text("DELETE FROM detail_sku_parameters"))
        sessions.close()
    reader.dispose()
    writer.dispose()
