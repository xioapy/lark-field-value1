"""Independent HTTP checks for the read-only AI field-review endpoints."""

from __future__ import annotations

import sqlite3
import json
from datetime import datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.field_mapping_groups import router as groups_router
from api.tasks import router as tasks_router
from config import settings
from database import Base, get_db
from features.field_review.mapping_review_v5_service import prepare_mapping_review
from models.task import Parameter
from schemas.task import (
    CategoryMappingRule,
    DetailSkuCategoryDecision,
    DetailSkuParameter,
    SimilarityGroup,
    SimilarityGroupMember,
    Task,
)


SOURCE = "接口参数.音频接口.旧称"
TARGET = "接口参数.音频接口.标准称"
OBSERVED = "接口参数.音频接口.未登记字段"


def _snapshot(path):
    """Read committed rows with a fresh connection, including path-index tables."""
    with sqlite3.connect(path) as connection:
        tables = [name for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        return {
            name: connection.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
            for name in tables
        }


def _client(tmp_path, monkeypatch):
    database_path = tmp_path / "ai-review.sqlite"
    engine = create_engine(f"sqlite:///{database_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    with session_factory() as db:
        db.add_all([
            SimilarityGroup(id="group-1", target_path=TARGET, target_key=TARGET.casefold(),
                            action="map", is_persistent=True, status="active"),
            SimilarityGroupMember(id="member-1", group_id="group-1", source_path=SOURCE,
                                  source_key=SOURCE.casefold(), status="active"),
            SimilarityGroupMember(id="member-standard", group_id="group-1", source_path=TARGET,
                                  source_key=TARGET.casefold(), is_canonical=True, status="active"),
            CategoryMappingRule(id="major-rule", major_category="光模块", minor_category="",
                                scope_level="major", source_path=SOURCE, source_key=SOURCE.casefold(),
                                mode="override", target_path="接口参数.音频接口.大类称",
                                target_key="接口参数.音频接口.大类称", action="map", status="active"),
            CategoryMappingRule(id="minor-rule", major_category="光模块", minor_category="DAC",
                                scope_level="minor", source_path=SOURCE, source_key=SOURCE.casefold(),
                                mode="override", target_path="接口参数.音频接口.小类称",
                                target_key="接口参数.音频接口.小类称", action="map", status="active"),
            Task(id="task-1", name="测试审核", status="awaiting_review"),
        ])
        for index, minor in enumerate(("DAC", "AOC"), start=1):
            sku = f"SKU-{index}"
            db.add(DetailSkuCategoryDecision(sku=sku, major_category="光模块",
                                             minor_category=minor, origin="manual"))
            db.add(DetailSkuParameter(id=f"evidence-{index}", sku=sku, position=0,
                                      source_path=SOURCE, parameter_value=f"{index}0 dB",
                                      source_task_id="task-1", source_file=f"{sku}.png",
                                      source_completed_at=datetime.now()))
        db.add(DetailSkuParameter(id="observed-only", sku="SKU-1", position=1,
                                  source_path=OBSERVED, parameter_value="仅目录可见",
                                  source_task_id="task-1", source_completed_at=datetime.now()))
        db.commit()
        prepare_mapping_review(db, task_id="task-1", phase="extract_premerge", contexts=[{
            "sku": "SKU-1", "major_category": "光模块", "minor_category": "DAC",
            "parameters": [Parameter(一级="接口参数", 二级="音频接口", 参数名称="新名称", 参数值="样例")],
        }])

    app = FastAPI()
    app.include_router(groups_router)
    app.include_router(tasks_router)

    def override_db():
        with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    return TestClient(app), database_path, engine


def test_ai_queries_are_paged_scoped_and_read_only(tmp_path, monkeypatch):
    client, database_path, engine = _client(tmp_path, monkeypatch)
    before = _snapshot(database_path)
    try:
        first = client.get("/api/field-mapping-groups/ai/inventory", params={"limit": 1}).json()
        assert first["total"] == 5 and len(first["items"]) == 1
        rows = list(first["items"])
        cursor = first["next_cursor"]
        while cursor:
            page = client.get("/api/field-mapping-groups/ai/inventory",
                              params={"limit": 1, "cursor": cursor}).json()
            rows.extend(page["items"])
            cursor = page["next_cursor"]
        assert len(rows) == 5
        assert len({(row["scope"], row.get("observed_id", ""), row["member_id"], row["rule_id"]) for row in rows}) == 5
        assert {row["scope"] for row in rows} == {"persistent", "major", "minor", "observed"}
        assert next(row for row in rows if row["source_path"] == OBSERVED)["action"] == "unmapped"
        assert client.get("/api/field-mapping-groups/ai/inventory",
                          params={"scope": "minor", "major": "光模块", "minor": "DAC"}).json()["total"] == 1

        evidence = client.get("/api/field-mapping-groups/ai/evidence",
                              params={"source_path": SOURCE, "limit": 1}).json()
        assert evidence["total"] == 2
        assert evidence["items"][0]["evidence_id"] == "evidence-1"
        assert evidence["items"][0]["major"] == "光模块"
        assert evidence["items"][0]["minor"] == "DAC"
        assert evidence["items"][0]["parameter_value"] == "10 dB"
        second = client.get("/api/field-mapping-groups/ai/evidence", params={
            "source_path": SOURCE, "limit": 1, "cursor": evidence["next_cursor"],
        }).json()
        assert second["items"][0]["evidence_id"] == "evidence-2"
        assert second["items"][0]["minor"] == "AOC"
        assert second["next_cursor"] is None
        filtered = client.get("/api/field-mapping-groups/ai/evidence", params={
            "source_path": SOURCE, "major": "光模块", "minor": "DAC",
        }).json()
        assert [row["sku"] for row in filtered["items"]] == ["SKU-1"]

        minor = client.get("/api/field-mapping-groups/ai/effective", params={
            "source_path": SOURCE, "major": "光模块", "minor": "DAC",
        }).json()
        assert [row["scope"] for row in minor["layers"]] == ["persistent", "major", "minor"]
        assert [row["rule_id"] for row in minor["layers"]] == ["", "major-rule", "minor-rule"]
        assert minor["effective"]["target_path"] == "接口参数.音频接口.小类称"
        major = client.get("/api/field-mapping-groups/ai/effective", params={
            "source_path": SOURCE, "major": "光模块", "minor": "AOC",
        }).json()
        assert major["effective"]["target_path"] == "接口参数.音频接口.大类称"
        persistent = client.get("/api/field-mapping-groups/ai/effective", params={
            "source_path": SOURCE, "major": "其他", "minor": "其他",
        }).json()
        assert persistent["effective"]["target_path"] == TARGET
        unknown = client.get("/api/field-mapping-groups/ai/effective", params={
            "source_path": OBSERVED, "major": "光模块", "minor": "DAC",
        }).json()
        assert unknown["layers"] == [] and unknown["effective"]["action"] == "unmapped"

        context = client.get("/api/tasks/task-1/mapping-review/ai-context")
        assert context.status_code == 200
        payload = context.json()
        assert payload["task_id"] == "task-1" and len(payload["draft_sha256"]) == 64
        assert any(row["assignment_key"].endswith("新名称") for row in payload["new_paths"])
        assert client.get("/api/tasks/no-task/mapping-review/ai-context").status_code == 404

        assert client.get("/api/field-mapping-groups/ai/evidence",
                          params={"source_path": "坏路径"}).status_code == 400
        assert client.get("/api/field-mapping-groups/ai/evidence",
                          params={"source_path": SOURCE, "cursor": "NaN"}).status_code == 400
        assert client.get("/api/field-mapping-groups/ai/inventory",
                          params={"limit": 201}).status_code == 422
    finally:
        client.close()
        engine.dispose()
    assert _snapshot(database_path) == before


def test_ai_impact_preview_rolls_back_all_state_on_disk(tmp_path, monkeypatch):
    client, database_path, engine = _client(tmp_path, monkeypatch)
    before = _snapshot(database_path)
    try:
        response = client.post("/api/field-mapping-groups/ai/impact-preview", json={
            "expected_version": 0,
            "changes": [{"operation": "set_category_rule", "major": "光模块", "minor": "DAC",
                         "source_path": SOURCE, "target_path": "接口参数.音频接口.新目标",
                         "mode": "override", "action": "map"}],
        })
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["valid"] is True and preview["affected_sku_count"] == 1
        assert preview["matched_source_sku_count"] == 2
        assert preview["affected_skus"] == ["SKU-1"]
        assert preview["affected_categories"] == [
            {"major": "光模块", "minor": "DAC", "sku_count": 1},
        ]
        assert client.post("/api/field-mapping-groups/ai/impact-preview", json={
            "expected_version": 1, "changes": [],
        }).status_code == 409
        conflict = client.post("/api/field-mapping-groups/ai/impact-preview", json={
            "expected_version": 0,
            "changes": [{"operation": "create_group",
                         "target_path": "接口参数.音频接口.冲突称",
                         "members": [{"source_path": SOURCE}]}],
        })
        assert conflict.status_code == 200
        assert conflict.json()["valid"] is False and conflict.json()["conflicts"]
        assert client.post("/api/field-mapping-groups/ai/impact-preview", json={
            "expected_version": -1, "changes": [],
        }).status_code == 422
    finally:
        client.close()
        engine.dispose()
    assert _snapshot(database_path) == before


def test_evidence_assets_are_exactly_linked_and_cannot_read_other_files(tmp_path, monkeypatch):
    client, database_path, engine = _client(tmp_path, monkeypatch)
    tasks_dir = settings.TASKS_DIR
    tasks_dir.mkdir(exist_ok=True)
    own_task_dir = tasks_dir / "测试审核_task-1"
    own_image_dir = own_task_dir / "image"
    own_image_dir.mkdir(parents=True)
    trusted_image = own_image_dir / "SKU-1.png"
    image_bytes = b"\x89PNG\r\n\x1a\ntrusted-image"
    trusted_image.write_bytes(image_bytes)
    outside_image = tmp_path / "secret.png"
    outside_image.write_bytes(b"outside-secret")
    markdown_dir = own_task_dir / "markdown"
    markdown_dir.mkdir()
    manifest_dir = own_task_dir / "json"
    manifest_dir.mkdir()
    (markdown_dir / "0001_SKU-1.md").write_bytes("# SKU-1 的逐图参数\n".encode("utf-8"))
    (manifest_dir / "manifest.json").write_text(json.dumps({"images": [
        {"image_name": "SKU-1.png", "markdown_file": "0001_SKU-1.md"},
        {"image_name": "SKU-2.png", "markdown_file": "0002_SKU-2.md"},
    ]}, ensure_ascii=False), encoding="utf-8")
    foreign_task_dir = tasks_dir / "其他任务_task-B"
    foreign_image_dir = foreign_task_dir / "image"
    foreign_markdown_dir = foreign_task_dir / "markdown"
    foreign_image_dir.mkdir(parents=True)
    foreign_markdown_dir.mkdir()
    foreign_image = foreign_image_dir / "SKU-B.png"
    foreign_image.write_bytes(b"foreign-task-image")
    foreign_markdown = foreign_markdown_dir / "SKU-B.md"
    foreign_markdown.write_bytes(b"foreign-task-markdown")
    with sessionmaker(bind=engine)() as db:
        db.get(DetailSkuParameter, "evidence-1").source_file = str(trusted_image)
        db.get(DetailSkuParameter, "evidence-2").source_file = str(own_image_dir / "SKU-2.png")
        db.get(DetailSkuParameter, "observed-only").source_file = str(outside_image)
        db.add_all([
            DetailSkuParameter(id="foreign-image", sku="SKU-2", position=1,
                               source_path=SOURCE, source_task_id="task-1",
                               source_file=str(foreign_image), source_completed_at=datetime.now()),
            DetailSkuParameter(id="foreign-markdown", sku="SKU-2", position=2,
                               source_path=SOURCE, source_task_id="task-1",
                               source_file=str(foreign_markdown), source_completed_at=datetime.now()),
        ])
        db.commit()
    before = _snapshot(database_path)
    try:
        response = client.get("/api/field-mapping-groups/ai/evidence", params={"source_path": SOURCE})
        assert response.status_code == 200
        rows = {item["evidence_id"]: item for item in response.json()["items"]}
        assert all(item["source_path"] == SOURCE for item in rows.values())
        assert rows["evidence-1"]["markdown_available"] is True
        assert rows["evidence-1"]["image_available"] is True
        assert rows["evidence-1"]["markdown_url"].endswith("/evidence-1/markdown")
        assert rows["evidence-1"]["image_url"].endswith("/evidence-1/image")
        assert "逐图参数" not in str(rows["evidence-1"])
        markdown = client.get(rows["evidence-1"]["markdown_url"])
        assert markdown.status_code == 200
        assert markdown.text == "# SKU-1 的逐图参数\n"
        image = client.get(rows["evidence-1"]["image_url"])
        assert image.status_code == 200 and image.content == image_bytes
        assert image.headers["content-type"] == "image/png"

        assert rows["evidence-2"]["markdown_available"] is False
        assert rows["evidence-2"]["image_available"] is False
        assert rows["evidence-2"]["markdown_url"] == rows["evidence-2"]["image_url"] == ""
        assert client.get("/api/field-mapping-groups/evidence/evidence-2/markdown").status_code == 404
        assert client.get("/api/field-mapping-groups/evidence/evidence-2/image").status_code == 404

        assert rows["foreign-image"]["image_available"] is False
        assert rows["foreign-image"]["markdown_available"] is False
        assert rows["foreign-image"]["image_url"] == rows["foreign-image"]["markdown_url"] == ""
        assert client.get("/api/field-mapping-groups/evidence/foreign-image/image").status_code == 404
        assert rows["foreign-markdown"]["markdown_available"] is False
        assert rows["foreign-markdown"]["markdown_url"] == ""
        assert client.get("/api/field-mapping-groups/evidence/foreign-markdown/markdown").status_code == 404

        outside = client.get("/api/field-mapping-groups/ai/evidence",
                             params={"source_path": OBSERVED}).json()["items"][0]
        assert outside["source_path"] == OBSERVED
        assert outside["image_available"] is False and outside["image_url"] == ""
        assert client.get("/api/field-mapping-groups/evidence/observed-only/image").status_code == 404
        assert client.get("/api/field-mapping-groups/evidence/nonexistent/image").status_code == 404
        traversal = client.get("/api/field-mapping-groups/evidence/..%2F..%2Fsecret.png/image")
        assert traversal.status_code != 200 and outside_image.read_bytes() not in traversal.content
    finally:
        client.close()
        engine.dispose()
    assert _snapshot(database_path) == before


def test_human_inspection_agrees_with_ai_queries_without_writing(tmp_path, monkeypatch):
    client, database_path, engine = _client(tmp_path, monkeypatch)
    before = _snapshot(database_path)
    try:
        params = {"source_path": SOURCE, "major": "光模块", "minor": "DAC", "query": "旧称", "limit": 1}
        inspection_response = client.get("/api/field-mapping-groups/inspection", params=params)
        assert inspection_response.status_code == 200, inspection_response.text
        inspection = inspection_response.json()
        inventory = client.get("/api/field-mapping-groups/ai/inventory", params={
            "major": "光模块", "minor": "DAC", "query": "旧称", "limit": 1,
        }).json()
        evidence = client.get("/api/field-mapping-groups/ai/evidence", params={
            "source_path": SOURCE, "major": "光模块", "minor": "DAC", "limit": 1,
        }).json()
        effective = client.get("/api/field-mapping-groups/ai/effective", params={
            "source_path": SOURCE, "major": "光模块", "minor": "DAC",
        }).json()
        assert inspection == {"version": inventory["version"], "inventory": inventory,
                              "evidence": evidence, "effective": effective}
        assert client.get("/api/field-mapping-groups/inspection", params={
            "source_path": "坏路径", "major": "光模块", "minor": "DAC",
        }).status_code == 400
    finally:
        client.close()
        engine.dispose()
    assert _snapshot(database_path) == before
