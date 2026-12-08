import io
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from api.product_detail import router
from components.lark_client import LarkApiError
from features.product_detail import design_gallery as gallery
from features.product_detail.models import LayoutBox, RenderResult
from features.product_detail.renderer import preview_metadata


def test_gallery_draft_changes_only_linked_card_and_keeps_original_jpg(tmp_path, monkeypatch):
    monkeypatch.setattr(gallery.settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(gallery, "_schedule", lambda _: None)
    task_id = gallery.create("https://test.invalid/base/token", "table")
    root = gallery._root(task_id)
    source = {"base_token": "base", "table_id": "table"}
    base_thumb = {"pages": [300], "width": 800, "anchors": {}, "warnings": []}
    with gallery._database(root) as store:
        store.execute("INSERT INTO sources VALUES ('table', '测试', '表格', ?, NULL)", (gallery._json(source),))
        for version, key in enumerate(("first", "second"), 1):
            record = dict(sku=key, category=[], product_name="", product_model="", record_id=key)
            store.execute("INSERT INTO items VALUES (?, 'table', ?, ?, 1, NULL, ?)",
                          (key, gallery._json(record), gallery._json(base_thumb), version))
    monkeypatch.setattr(gallery.design_workbench, "sample_location", lambda _: ("base", "table", "second"))
    monkeypatch.setattr(gallery.design_workbench, "render_input", lambda *a, **kw: (None, None, None))
    page = SimpleNamespace(image=Image.new("RGB", (20, 30)), result=RenderResult(20, 30, [], []))
    monkeypatch.setattr(gallery, "BrowserRenderSession", lambda: nullcontext(SimpleNamespace(render_pages=lambda *a, **kw: [page])))
    monkeypatch.setattr(gallery, "SessionLocal", lambda: nullcontext(None))
    with pytest.raises(ValueError, match="记录不一致"):
        gallery.update_draft(task_id, "first", 1, "token", enabled=True)
    assert gallery.update_draft(task_id, "second", 2, "token", enabled=True)
    changed = gallery.status(task_id, since=2)["records"]
    assert len(changed) == 1 and changed[0]["key"] == "second"
    assert changed[0]["jpg"] == 1 and changed[0]["thumb"] == base_thumb
    assert changed[0]["draft"]["thumb"]["pages"] == [30]
    folder = gallery._record_folder(root, "second")
    Image.new("RGB", (30, 40)).save(folder / "thumb-1.jpg")
    Image.new("RGB", (800, 300)).save(folder / "jpg-1.jpg")
    app = FastAPI()
    app.include_router(router)
    image_url = f"/api/product-detail/design/galleries/{task_id}/image"
    with TestClient(app) as client:
        for kind, dimensions in (("thumb", (30, 40)), ("jpg", (800, 300)), ("draft", (20, 30))):
            response = client.get(image_url, params={"key": "second", "kind": kind, "page": 1})
            assert response.status_code == 200
            assert response.headers["content-type"] == "image/jpeg"
            with Image.open(io.BytesIO(response.content)) as image:
                assert image.size == dimensions
                image.load()
        missing = client.get(image_url, params={"key": "second", "kind": "jpg", "page": 2})
        assert missing.status_code == 404
    with pytest.raises(ValueError, match="仍显示草稿"):
        gallery.queue_publish(task_id, ["second"])
    assert not gallery.update_draft(task_id, "second", 1, "token", enabled=False)
    assert gallery.update_draft(task_id, "second", 3, "token", enabled=False)
    assert "draft" not in gallery.status(task_id, since=3)["records"][0]


def test_gallery_publishes_only_selected_outputs_and_reuses_confirmed_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(gallery.settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(gallery, "_schedule", lambda _: None)
    monkeypatch.setattr(gallery, "_schedule_publish", lambda _: None)
    task_id = gallery.create("https://test.invalid/base/token", "table")
    root = gallery._root(task_id)
    brand = "技术参数.基本信息.品牌"
    fields = [{"name": "商品编号", "type": "text"}, {"name": brand, "type": "text"},
              {"name": "原参数图", "type": "attachment"}, {"name": "参数图_第3页", "type": "attachment"}]
    request = {"image_source_mode": "existing"}
    source = {"base_token": "base", "table_id": "table", "schemas": fields, "request": request}
    values = {key: {"商品编号": key, brand: "博扬", "原参数图": [{"file_token": "original"}],
                    "参数图_第3页": [{"file_token": "stale"}]} for key in ("first", "second")}
    records = gallery.batch._freeze_records([{"record_id": key, "fields": row} for key, row in values.items()],
                                            source, request, [(brand, brand)], [], {})
    with gallery._database(root) as store:
        store.execute("INSERT INTO sources VALUES ('table', '测试', '表格', ?, NULL)", (gallery._json(source),))
        for index, record in enumerate(records, 1):
            store.execute("INSERT INTO items VALUES (?, 'table', ?, NULL, 2, NULL, ?)",
                          (record["record_id"], gallery._json(record), index))
    folder = gallery._record_folder(root, "second")
    folder.mkdir(parents=True)
    for page in (1, 2):
        Image.new("RGB", (20, 27)).save(folder / f"jpg-{page}.jpg")
    tokens = []
    writes = []

    def create_fields(base, table, new_fields):
        fields.extend(new_fields)

    def upload(base, path):
        tokens.append(path.name)
        return path.name

    def update(base, table, key, changes):
        assert key == "second"
        writes.append(changes)
        values[key].update(changes)

    client = SimpleNamespace(list_fields=lambda *_: fields, get_record=lambda base, table, key: {"fields": values[key]},
                             create_fields=create_fields, upload_attachment_image=upload, update_attachment_fields=update)
    monkeypatch.setattr(gallery, "LarkClient", lambda: client)
    gallery.queue_publish(task_id, ["second"])
    gallery._run_publish(root)
    assert values["second"]["原参数图"] == [{"file_token": "original"}]
    assert values["second"]["新参数图"] == [{"file_token": "参数图.jpg"}]
    assert values["second"]["参数图_第1页"] == [{"file_token": "jpg-1.jpg"}]
    assert values["second"]["参数图_第2页"] == [{"file_token": "jpg-2.jpg"}]
    assert values["second"]["参数图_第3页"] == []
    assert "新参数图" not in values["first"]
    assert gallery.status(task_id)["publications"] == [{"key": "second", "status": "published", "error": None}]

    # 旧任务的发布表没有 republish 列，也要能继续使用已确认的附件。
    with gallery._database(root) as store:
        old_publication = tuple(store.execute("SELECT key, status, error, tokens FROM publications").fetchone())
        store.execute("DROP TABLE publications")
        store.execute("CREATE TABLE publications (key TEXT PRIMARY KEY, status TEXT, error TEXT, tokens TEXT)")
        store.execute("INSERT INTO publications VALUES (?, ?, ?, ?)", old_publication)
    gallery.queue_publish(task_id, ["second"])
    assert gallery.status(task_id)["publications"] == [{"key": "second", "status": "queued", "error": None}]
    gallery._run_publish(root)
    assert len(tokens) == 3
    assert len(writes) == 2 and writes[0] == writes[1]
    assert gallery.status(task_id)["publications"] == [{"key": "second", "status": "published", "error": None}]

    values["second"]["参数图_第3页"] = [{"file_token": "stale"}]
    gallery.queue_publish(task_id, ["second"])
    gallery._run_publish(root)
    failed = gallery.status(task_id)["publications"][0]
    assert failed["status"] == "failed"
    assert "飞书已有生成结果已变化：参数图_第3页" in failed["error"]
    assert values["second"]["参数图_第3页"] == [{"file_token": "stale"}]
    assert len(writes) == 2

    values["second"]["参数图_第3页"] = []
    values["second"][brand] = "已更新"
    gallery.queue_publish(task_id, ["second"])
    gallery._run_publish(root)
    failed = gallery.status(task_id)["publications"][0]
    assert failed["status"] == "failed"
    assert "飞书参数值已变化" in failed["error"]
    assert len(writes) == 2

    values["second"][brand] = "博扬"
    gallery.queue_publish(task_id, ["second"])
    gallery._run_publish(root)
    assert writes == [writes[0]] * 3
    assert len(tokens) == 3
    assert gallery.status(task_id)["publications"][0]["status"] == "published"


def test_gallery_rejects_publish_if_any_selected_record_is_unready(tmp_path, monkeypatch):
    monkeypatch.setattr(gallery.settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(gallery, "_schedule", lambda _: None)
    task_id = gallery.create("https://test.invalid/base/token", "table")
    with gallery._database(gallery._root(task_id)) as store:
        store.execute("INSERT INTO items VALUES ('ready', 'table', '{}', NULL, 1, NULL, 1)")
    with pytest.raises(ValueError, match="正式 JPG 尚未完成"):
        gallery.queue_publish(task_id, ["ready", "unready"])
    with gallery._database(gallery._root(task_id)) as store:
        assert store.execute("SELECT * FROM publications").fetchall() == []


def test_preview_anchors_follow_rendered_pages():
    def page(height, *boxes):
        return SimpleNamespace(result=RenderResult(800, height, list(boxes), []))

    result = preview_metadata([
        page(600, LayoutBox("title", "技术参数", 10, 25, 100, 30),
             LayoutBox("section-title", "技术参数.基本信息", 10, 64, 100, 24)),
        page(800, LayoutBox("title", "技术参数", 10, 25, 100, 30),
             LayoutBox("field", "技术参数.基本信息.品牌", 10, 89, 160, 45),
             LayoutBox("field", "技术参数.基本信息.隐藏字段", 0, 0, 0, 0)),
    ])
    assert result == {"width": 800, "pages": [600, 800], "anchors": {
        "技术参数": 25, "技术参数.基本信息": 64, "技术参数.基本信息.品牌": 689,
    }}


def test_whole_table_records_use_first_readable_grid_for_layout():
    events = []

    def fields(base, table):
        return [{"name": "商品编号", "type": "text"}, {"name": "技术参数.基本信息.品牌", "type": "text"}]

    def order(base, table, view):
        events.append(view)
        if view == "denied":
            raise LarkApiError("denied")
        return ["技术参数.基本信息.品牌", "商品编号"]

    def records(base, table):
        events.append("entire table")
        return [{"record_id": "rec1", "fields": {"商品编号": "123456", "技术参数.基本信息.品牌": "博扬"}}]

    client = SimpleNamespace(
        list_fields=fields, list_records=records, view_visible_fields=order,
        list_colored_field_ids=lambda *args: set(),
        list_views=lambda *args: [
            {"id": "form", "type": "form"}, {"id": "denied", "type": "grid"},
            {"id": "first", "type": "grid", "name": "首个可读视图"}, {"id": "second", "type": "grid"},
        ],
    )
    source, rows, view, warning = gallery._view_source(client, {"url": "https://test.invalid/base/token"},
        "base", {"id": "table"}, {"123456": ["大类", "小类"]})
    assert events == ["denied", "first", "entire table"]
    assert source["request"]["record_scope"] == "table"
    assert source["view_id"] == "first"
    assert (view, warning) == ("首个可读视图", "")
    assert rows[0]["category"] == ["大类", "小类"]
    assert rows[0]["values"] == {"技术参数.基本信息.品牌": "博扬"}


def test_retry_only_requeues_failed_sku_and_preserves_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(gallery.settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(gallery, "_schedule", lambda _root: None)
    task_id = gallery.create("https://test.invalid/base/token", "base")
    preview = {"width": 800, "pages": [300], "anchors": {}, "warnings": []}
    with gallery._database(gallery._root(task_id)) as db:
        for index, name in enumerate(("done", "retry"), 1):
            record = dict(sku=name, category=[], product_name="", product_model="", record_id=name)
            db.execute("INSERT INTO items VALUES (?, 'table', ?, ?, ?, ?, ?)",
                       (name, gallery._json(record), gallery._json(preview),
                        1 if name == "done" else None, "test failure" if name == "retry" else None, index))
        db.execute("UPDATE job SET ready = 1")
    before = gallery.status(task_id)
    assert (before["thumbnails"], before["jpgs"], before["failed"], before["running"]) == (2, 1, 1, False)
    gallery.retry(task_id, "retry")
    following = gallery.status(task_id, since=before["version"])
    assert [(r["key"], r["error"], r["thumb"]) for r in following["records"]] == [("retry", None, preview)]
    assert (following["jpgs"], following["failed"], following["running"]) == (1, 0, True)


def test_automatic_crop_uses_only_sku_matches_and_legacy_task(tmp_path, monkeypatch):
    monkeypatch.setattr(gallery.settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(gallery, "_schedule", lambda _root: None)
    task_id = gallery.create("https://test.invalid/base/token", "table", extract_skus=["1001", "1002"])
    root = gallery._root(task_id)
    source = {"table_name": "测试表", "color_view_id": None, "available_views": [{"id": "view1"}]}
    items = [{"sku": "1001", "status": "matched"}, {"sku": "1002", "status": "missing"}]
    events = []

    def inspect(request):
        assert request["sku_text"] == "1001\n1002"
        assert request["lookup_scope"] == "table"
        return {"items": items, "scanned_table_count": 1}, [source]

    def create_matched_tasks(db, request, sources):
        assert request["image_source_mode"] == "extract"
        assert request["design_gallery_id"] == task_id
        assert sources == [{**source, "color_view_id": "view1"}]
        events.append("create")
        return [{"id": "review1"}]

    monkeypatch.setattr(gallery, "_linked_batches", lambda *_: [])
    monkeypatch.setattr(gallery.sku_batch_service, "inspect", inspect)
    monkeypatch.setattr(gallery.sku_batch_service, "create_matched_tasks", create_matched_tasks)
    monkeypatch.setattr(gallery.batch_store, "metadata", lambda *_: {"operation": "prepare"})
    monkeypatch.setattr(gallery.batch, "run_operation", events.append)
    monkeypatch.setattr(gallery.batch, "reserve_automatic_screenshot_publish", lambda _, key: events.append("reserve " + key) or True)

    with gallery._database(root) as db:
        job = db.execute("SELECT * FROM job").fetchone()
        with pytest.raises(ValueError, match="未找到 SKU：1002"):
            gallery._run_extraction(root, db, None, job)
        assert not events
        items[1]["status"] = "matched"
        gallery._run_extraction(root, db, None, job)
        assert events == ["create", "review1", "reserve review1", "review1"]
        assert db.execute("SELECT ready FROM job").fetchone()["ready"] == 1
