import json
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import lark as lark_api
from api import tasks as task_api
from database import Base, get_db
from schemas.task import Task, TaskConfigSnapshot
from config import settings
from models.task import SkuRerunPreflightResponse
from features.parameter_extraction.markdown_merge_service import parse_markdown
from features.parameter_extraction.pipeline_artifacts import build_review_workbook


def _client() -> TestClient:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.dependency_overrides[get_db] = override_db
    app.include_router(task_api.router)
    app.include_router(lark_api.router)
    return TestClient(app)


def test_create_task_rejects_sku_field_as_image_path_field():
    response = _client().post("/api/tasks", json={
        "name": "错误的图片路径字段",
        "task_type": "sku_field_review",
        "lark_url": "https://example.feishu.cn/base/test",
        "fill_config": {
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "商品编号",
        },
    })

    assert response.status_code == 422
    assert "图片路径字段不能与 SKU 字段相同" in response.text


def test_history_fill_name_includes_source_without_renaming_stored_task():
    client = _client()
    db = next(client.app.dependency_overrides[get_db]())
    try:
        source = Task(id="source", name="网线审核", status="completed")
        intermediate = Task(id="intermediate", name="新增参数字段审核_123", status="completed")
        fill = Task(id="fill", name="填写参数值_123", status="completed")
        standalone = Task(id="standalone", name="填写参数值_456", status="completed")
        db.add_all([source, intermediate, fill, standalone])
        db.add_all([
            TaskConfigSnapshot(task_id="source", task_type="sku_field_review", config_json="{}"),
            TaskConfigSnapshot(task_id="intermediate", task_type="additional_field_review", config_json=json.dumps({"source_task_id": "source"})),
            TaskConfigSnapshot(task_id="fill", task_type="fill_parameters", config_json=json.dumps({"source_task_id": "intermediate", "field_workflow_version": 1})),
            TaskConfigSnapshot(task_id="standalone", task_type="fill_parameters", config_json='{"field_workflow_version": 1}'),
        ])
        db.commit()
        items = {item["id"]: item["name"] for item in client.get("/api/tasks").json()["items"]}
        assert items["fill"] == "网线审核_填写参数值_123"
        assert items["standalone"] == "填写参数值_456"
        assert client.get("/api/tasks/fill").json()["name"] == items["fill"]
        assert db.query(Task).filter_by(id="fill").one().name == "填写参数值_123"
    finally:
        db.close()


def test_create_both_task_types_and_dynamic_steps():
    client = _client()
    old_response = client.post(
        "/api/tasks",
        json={
            "name": "旧流程",
            "sku_file": "data/uploads/sku.xlsx",
            "schema_model": "qwen3.7-flash",
        },
    )
    assert old_response.status_code == 200
    old_task = old_response.json()
    assert old_task["task_type"] == "extract_review"
    assert old_task["image_concurrency"] == 5
    assert old_task["schema_model"] == "qwen3.7-flash"
    assert old_task["extraction_method"] == "markdown"
    assert [item["step"] for item in old_task["steps"]] == [
        "image_process", "extract", "merge_parameters", "generate_review", "sync"
    ]

    fill_response = client.post("/api/tasks", json={
        "name": "填写流程",
        "task_type": "fill_parameters",
        "image_concurrency": 20,
        "lark_image_mode": "long-image",
        "lark_url": "https://example.feishu.cn/base/test",
        "fill_config": {
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
        },
    })
    assert fill_response.status_code == 200
    fill_task = fill_response.json()
    assert fill_task["task_type"] == "fill_parameters"
    assert fill_task["image_concurrency"] == 20
    assert fill_task["lark_image_mode"] == "long-image"
    assert fill_task["extraction_method"] == "markdown"
    assert fill_task["fill_config"]["tables"][0]["view_id"] == "vew1"
    assert fill_task["fill_config"]["overwrite_existing_values"] is True
    assert [item["step"] for item in fill_task["steps"]] == [
        "read_records", "image_process", "extract", "review_mappings", "prepare_fields", "fill_values",
        "fill_empty_values", "generate_fill_log",
    ]

    direct_fill_response = client.post("/api/tasks", json={
        "name": "填写 JSON 流程",
        "task_type": "fill_parameters",
        "extraction_method": "direct-json",
        "lark_url": "https://example.feishu.cn/base/test",
        "fill_config": {
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
        },
    })
    assert direct_fill_response.status_code == 200
    assert direct_fill_response.json()["extraction_method"] == "direct-json"

    dependency = client.app.dependency_overrides[get_db]
    db = next(dependency())
    try:
        snapshot = db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == old_task["id"]
        ).one()
        assert json.loads(snapshot.config_json)["schema_model"] == "qwen3.7-flash"
        assert json.loads(snapshot.config_json)["extraction_method"] == "markdown"
    finally:
        db.close()


def test_fill_task_starts_without_uploaded_review(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(settings, "EXPORTS_DIR", tmp_path / "exports")
    client = _client()
    response = client.post("/api/tasks", json={
        "name": "任务级填写映射",
        "task_type": "fill_parameters",
        "lark_url": "https://example.feishu.cn/base/test",
        "fill_config": {
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
        },
    })
    assert response.status_code == 200
    task_id = response.json()["id"]
    assert client.post(f"/api/tasks/{task_id}/run").status_code == 200
    task = client.get(f"/api/tasks/{task_id}").json()
    assert task["review_file"] is None
    assert "task_mapping" not in task
    assert client.get(f"/api/tasks/{task_id}/task-mappings").status_code == 404


def test_legacy_task_mapping_is_rejected_on_run(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    client = _client()
    created = client.post("/api/tasks", json={
        "name": "旧任务映射",
        "sku_file": "data/uploads/sku.xlsx",
    }).json()
    legacy_path = settings.TASKS_DIR / f"{created['id']}_task_mappings.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("{}", encoding="utf-8")

    response = client.post(f"/api/tasks/{created['id']}/run")

    assert response.status_code == 409
    assert "已废弃的任务映射" in response.json()["detail"]


def test_resume_from_markdown_creates_isolated_child_task(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(settings, "EXPORTS_DIR", tmp_path / "exports")
    client = _client()
    created = client.post("/api/tasks", json={
        "name": "填写参数_源任务",
        "task_type": "fill_parameters",
        "lark_url": "https://example.feishu.cn/base/test",
        "fill_config": {
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
        },
    })
    assert created.status_code == 200
    source_id = created.json()["id"]

    review_path = tmp_path / "PDH光端机.xlsx"
    build_review_workbook(
        source_id,
        "PDH光端机",
        parse_markdown("技术参数.基本信息.型号:历史型号"),
        review_path,
        pipeline_version=3,
        prompt_version="v1",
    )
    with review_path.open("rb") as review_file:
        upload = client.post(
            f"/api/tasks/{source_id}/review-excel",
            files={"file": (review_path.name, review_file, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
    assert upload.status_code == 200

    artifact_dir = settings.TASKS_DIR / f"{source_id}_extraction_markdown"
    artifact_dir.mkdir(parents=True)
    for index, sku in enumerate(["SKU-001", "SKU-002", "SKU-003"], start=1):
        (artifact_dir / f"{index:04d}_{sku}_long.md").write_text(
            f"技术参数.基本信息.型号:{sku}\n", encoding="utf-8"
        )
    (artifact_dir / "manifest.json").write_text(json.dumps({"images": [
        {
            "index": index,
            "image_name": "新版_long.jpg" if sku == "SKU-002" else f"{sku}_long.jpg",
            "sku": sku,
            "category": "PDH光端机",
            "status": "completed",
            "markdown_file": f"{index:04d}_{sku}_long.md",
        }
        for index, sku in enumerate(["SKU-001", "SKU-002", "SKU-003"], start=1)
    ]}, ensure_ascii=False), encoding="utf-8")

    dependency = client.app.dependency_overrides[get_db]
    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == source_id).one()
        task.status = "failed"
        db.commit()
    finally:
        db.close()
    failed_preview = client.get(f"/api/tasks/{source_id}")
    assert failed_preview.status_code == 200
    assert failed_preview.json()["markdown_resume"] == {
        "available": True,
        "reason": "",
        "source_task_id": source_id,
        "start_sku": "SKU-001",
        "markdown_count": 3,
    }

    log_path = tmp_path / "填写日志.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "精确匹配与异常"
    sheet.append(["SKU", "错误码"])
    sheet.append(["SKU-001", ""])
    sheet.append(["SKU-002", "FILL_MARKDOWN_FAILED"])
    workbook.save(log_path)

    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == source_id).one()
        snapshot = db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == source_id
        ).one()
        task.status = "completed"
        snapshot.log_file = str(log_path)
        db.commit()
    finally:
        db.close()

    preview = client.get(f"/api/tasks/{source_id}")
    assert preview.status_code == 200
    assert preview.json()["markdown_resume"] == {
        "available": True,
        "reason": "",
        "source_task_id": source_id,
        "start_sku": "SKU-002",
        "markdown_count": 2,
    }
    resumed = client.post(f"/api/tasks/{source_id}/resume-from-markdown")
    assert resumed.status_code == 200
    child = resumed.json()
    assert child["id"] != source_id
    assert child["status"] == "pending"
    assert child["review_file"] is None
    assert not (settings.TASKS_DIR / f"{child['id']}_task_mappings.json").exists()
    assert [item["step"] for item in child["steps"]] == [
        "read_records", "image_process", "extract", "review_mappings", "prepare_fields", "fill_values",
        "fill_empty_values", "generate_fill_log",
    ]

    db = next(dependency())
    try:
        child_snapshot = db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == child["id"]
        ).one()
        resume = json.loads(child_snapshot.config_json)["resume_from_markdown"]
        assert resume["source_task_id"] == source_id
        assert resume["start_sku"] == "SKU-002"
        assert [item["sku"] for item in resume["entries"]] == ["SKU-002", "SKU-003"]
    finally:
        db.close()


def test_rerun_by_skus_creates_isolated_child_with_normalized_targets(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(settings, "EXPORTS_DIR", tmp_path / "exports")
    client = _client()
    created = client.post("/api/tasks", json={
        "name": "填写参数_源任务",
        "task_type": "fill_parameters",
        "lark_url": "https://example.feishu.cn/base/test",
        "fill_config": {
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
        },
    })
    assert created.status_code == 200
    source_id = created.json()["id"]

    review_path = tmp_path / "审核表.xlsx"
    review_path.write_bytes(b"review")
    dependency = client.app.dependency_overrides[get_db]
    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == source_id).one()
        snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == source_id).one()
        task.review_file = str(review_path)
        snapshot.config_json = json.dumps({
            **json.loads(snapshot.config_json),
            "resume_from_markdown": {"source_task_id": "older-task"},
        })
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr(task_api, "preflight_fill_sku_rerun", lambda *_args, **_kwargs: SkuRerunPreflightResponse(
        normalized_skus=["100009900494", "100009900504"], items=[], can_create=True,
    ))

    response = client.post(
        f"/api/tasks/{source_id}/rerun-by-skus",
        json={"skus": [" 100009900494 ", "100009900504", "100009900494", ""]},
    )
    assert response.status_code == 200
    child = response.json()
    assert child["id"] != source_id
    assert child["review_file"] != str(review_path)
    assert child["sku_rerun"] == {
        "source_task_id": source_id,
        "source_task_name": "填写参数_源任务",
        "sku_count": 2,
        "skus": ["100009900494", "100009900504"],
        "mode": "automatic",
        "manual_image_count": 0,
        "artifact_update": None,
        "parameter_chart_task_id": None,
    }
    assert not (settings.TASKS_DIR / f"{child['id']}_task_mappings.json").exists()
    assert any(step["step"] == "review_values" for step in child["steps"])

    db = next(dependency())
    try:
        snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == child["id"]).one()
        config = json.loads(snapshot.config_json)
        assert "resume_from_markdown" not in config
        assert config["rerun_by_skus"]["skus"] == ["100009900494", "100009900504"]
        assert config["value_review_required"] is True
        assert config["image_extraction_engine"] in {"ai", "ocr"}
        assert 1 <= config["image_concurrency"] <= 20
    finally:
        db.close()


def test_rerun_by_skus_rejects_invalid_source_and_empty_targets():
    client = _client()
    extract = client.post("/api/tasks", json={"name": "提取", "sku_file": "data/uploads/sku.xlsx"}).json()
    assert client.post(
        f"/api/tasks/{extract['id']}/rerun-by-skus",
        json={"skus": ["100009900494"]},
    ).status_code == 400

    fill = client.post("/api/tasks", json={
        "name": "填写",
        "task_type": "fill_parameters",
        "lark_url": "https://example.feishu.cn/base/test",
        "fill_config": {"tables": [{"table_id": "tbl1", "view_id": "vew1"}]},
    }).json()
    assert client.post(f"/api/tasks/{fill['id']}/rerun-by-skus", json={"skus": []}).status_code == 422


def test_manual_rerun_creates_child_with_selected_images(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(settings, "EXPORTS_DIR", tmp_path / "exports")
    client = _client()
    source = client.post("/api/tasks", json={
        "name": "填写参数_手动选图源任务",
        "task_type": "fill_parameters",
        "extraction_method": "markdown",
        "lark_url": "https://example.feishu.cn/base/test",
        "fill_config": {
            "tables": [{"table_id": "tbl1", "view_id": "vew1"}],
            "sku_field": "商品编号",
            "path_field": "主图详情图片路径",
        },
    }).json()
    image_02 = tmp_path / "02.jpg"
    image_10 = tmp_path / "10.jpg"
    image_02.write_bytes(b"image")
    image_10.write_bytes(b"image")
    monkeypatch.setattr(
        task_api,
        "resolve_manual_sku_rerun_images",
        lambda *_args, **_kwargs: (SimpleNamespace(sku="SKU-1"), [image_02, image_10]),
    )

    response = client.post(
        f"/api/tasks/{source['id']}/manual-rerun",
        json={"sku": "SKU-1", "image_ids": ["image-10", "image-02"]},
    )

    assert response.status_code == 200
    child = response.json()
    assert child["sku_rerun"]["mode"] == "manual_image_selection"
    assert child["sku_rerun"]["manual_image_count"] == 2
    dependency = client.app.dependency_overrides[get_db]
    db = next(dependency())
    try:
        snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == child["id"]).one()
        selection = json.loads(snapshot.config_json)["rerun_by_skus"]["manual_image_selection"]
        assert selection["sku"] == "SKU-1"
        assert selection["image_paths"] == [str(image_02), str(image_10)]
    finally:
        db.close()


def test_manual_batch_creates_one_pending_review_task_for_record_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'TASKS_DIR', tmp_path/'tasks')
    monkeypatch.setattr(settings, 'EXPORTS_DIR', tmp_path/'exports')
    client=_client()
    source=client.post('/api/tasks',json={'name':'批量手选来源','task_type':'fill_parameters',
        'extraction_method':'markdown','lark_url':'https://example.feishu.cn/base/test',
        'fill_config':{'tables':[{'table_id':'tbl1','view_id':'vew1'}]}}).json()
    selected={'r1':{'sku':'A','image_paths':['one.jpg']},'r2':{'sku':'A','image_paths':['two.jpg']}}
    monkeypatch.setattr(task_api,'resolve_manual_batch_images',lambda *_a,**_k:(SimpleNamespace(normalized_skus=['A']),selected))
    response=client.post(f"/api/tasks/{source['id']}/manual-rerun/batch",json={'selections':[
        {'sku':'A','record_id':'r1','image_ids':['one']},{'sku':'A','record_id':'r2','image_ids':['two']}]})
    assert response.status_code==200
    child=response.json()
    assert child['status']=='pending' and child['sku_rerun']['manual_image_count']==2
    db=next(client.app.dependency_overrides[get_db]())
    try:
        config=json.loads(db.query(TaskConfigSnapshot).filter_by(task_id=child['id']).one().config_json)
        assert config['value_review_required'] is True
        assert config['rerun_by_skus']['record_ids']==['r1','r2']
        assert config['rerun_by_skus']['manual_image_selection']['records']==selected
    finally:
        db.close()


def test_legacy_snapshot_uses_historical_image_concurrency():
    client = _client()
    response = client.post(
        "/api/tasks",
        json={"name": "旧快照", "sku_file": "data/uploads/sku.xlsx"},
    )
    assert response.status_code == 200
    task_id = response.json()["id"]

    dependency = client.app.dependency_overrides[get_db]
    db = next(dependency())
    try:
        task = db.query(Task).filter(Task.id == task_id).one()
        task.model = "qwen-vl-max"
        snapshot = db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == task_id
        ).one()
        snapshot.config_json = "{}"
        db.commit()
    finally:
        db.close()

    detail = client.get(f"/api/tasks/{task_id}")
    assert detail.status_code == 200
    assert detail.json()["image_concurrency"] == 3
    assert detail.json()["schema_model"] == "qwen3.8-max"
    assert detail.json()["extraction_method"] == "direct-json"


@pytest.mark.parametrize("value", [0, 21, 1.5, "abc"])
def test_task_api_rejects_invalid_image_concurrency(value):
    response = _client().post(
        "/api/tasks",
        json={
            "name": "无效并发",
            "sku_file": "data/uploads/sku.xlsx",
            "image_concurrency": value,
        },
    )
    assert response.status_code == 422


def test_inspect_returns_structure_without_token(monkeypatch):
    class FakeLarkClient:
        def resolve_url(self, _url):
            return {
                "base_token": "app-secret-token",
                "table_id": "tbl1",
                "view_id": "vew2",
            }

        def list_tables(self, _base):
            return [{"table_id": "tbl1", "name": "商品表"}]

        def list_views(self, _base, _table):
            return [
                {"view_id": "vew1", "view_name": "全部", "type": "grid"},
                {"view_id": "vew2", "view_name": "待填写", "type": "grid"},
                {"view_id": "vew3", "view_name": "看板", "type": "kanban"},
            ]

        def list_fields(self, _base, _table):
            return [
                {"field_id": "fld1", "field_name": "商品编号", "type": "text", "is_primary": True},
                {"field_id": "fld2", "field_name": "主图详情图片路径", "type": "url"},
                {"field_id": "fld3", "field_name": "接口参数.E1.接口数", "type": "text"},
                {"field_id": "fld4", "field_name": "公式结果", "type": "formula", "is_read_only": True},
            ]

    monkeypatch.setattr(lark_api, "LarkClient", FakeLarkClient)
    response = _client().post(
        "/api/lark/inspect",
        json={"lark_url": "https://example.feishu.cn/base/test"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert "base_token" not in payload
    assert payload["default_view_id"] == "vew2"
    assert [item["view_id"] for item in payload["tables"][0]["views"]] == ["vew1", "vew2"]
    fields = {item["name"]: item for item in payload["tables"][0]["fields"]}
    assert fields["商品编号"]["sku_eligible"] is True
    assert fields["主图详情图片路径"]["path_eligible"] is True
    assert fields["接口参数.E1.接口数"]["target_eligible"] is True
    assert fields["公式结果"]["target_eligible"] is False


def test_manual_preview_api_returns_thumbnails_and_rejects_changed_or_foreign_files(tmp_path, monkeypatch):
    from PIL import Image
    from features.workflow import manual_preview_cache as cache
    from models.task import SkuRerunPreflightItem
    monkeypatch.setattr(settings, 'TASKS_DIR', tmp_path / 'tasks')
    detail = tmp_path / 'product' / '详情'
    detail.mkdir(parents=True)
    original = detail / '详情1.jpg'
    Image.new('RGB', (800, 1200), 'blue').save(original)
    monkeypatch.setattr(cache, 'preflight_fill_sku_rerun', lambda *a, **k:
        SkuRerunPreflightResponse(normalized_skus=['A'], can_create=True, warnings=[], items=[
            SkuRerunPreflightItem(sku='A', record_id='record', status='valid', can_create=True,
                                 image_path=str(detail.parent))]))
    client = _client()
    db = next(client.app.dependency_overrides[get_db]())
    db.add_all([Task(id='source', name='填值', status='completed'), Task(id='other', name='其他', status='completed')])
    db.commit()
    response = client.post('/api/tasks/source/manual-rerun/previews', json={
        'selections': [{'sku': 'A', 'record_id': 'record'}]})
    assert response.status_code == 200
    preview = response.json()['items']['record']['preview']
    url = f"/api/tasks/source/manual-rerun/previews/{preview['preview_token']}/{preview['images'][0]['id']}"
    assert client.get(url).headers['content-type'] == 'image/jpeg'
    assert client.get(url + '?original=true').content == original.read_bytes()
    assert client.get(url.replace('/source/', '/other/')).status_code == 404
    assert db.query(Task).count() == 2  # 预下载不创建重填任务。
    Image.new('RGB', (100, 200), 'red').save(original)
    assert client.get(url).status_code == 404
    db.close()
