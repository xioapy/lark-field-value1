import hashlib
from contextlib import nullcontext
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from api.product_detail import router
from components.lark_client import LarkApiError
from features.product_detail import design_gallery as gallery, design_workbench as workbench


SKU = "商品编号"
FIELD = "技术参数.基本信息.品牌"
RECORD = "rec1"
KEY = f"table:{RECORD}"


def test_gallery_workbench_reads_one_fresh_record_and_uses_task_assets(tmp_path, monkeypatch):
    monkeypatch.setattr(gallery.settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(gallery, "_schedule", lambda _: None)
    task = gallery.create("https://test.invalid/base/token", "table")
    root = gallery._root(task)
    schemas = [{"id": "sku", "name": SKU, "type": "text"}, {"id": "brand", "name": FIELD, "type": "text"}]
    request = {"sku_field": SKU, "record_scope": "table", "data_source": "test"}
    state = {"base_token": "base", "table_id": "table", "view_id": "view", "request": request,
             "schemas": schemas, "view_fields": [FIELD], "colored_paths": [FIELD], "reference_values": []}
    frozen = dict(record_id=RECORD, sku="1001", product_name="原商品名称", product_model="", category=["大类", "小类"])
    with gallery._database(root) as store:
        store.execute("INSERT INTO sources VALUES ('table', '测试表', '表格', ?, NULL)", (gallery._json(state),))
        store.execute("INSERT INTO items VALUES (?, 'table', ?, NULL, 1, NULL, 1)", (KEY, gallery._json(frozen)))
    token = "file-token"
    (root / "attachments").mkdir()
    cached = root / "attachments" / (hashlib.sha256(token.encode()).hexdigest() + ".jpg")
    Image.new("RGB", (20, 30)).save(cached)
    calls = []

    def get_record(base, table, record):
        calls.append((base, table, record))
        return {"record_id": record, "fields": {SKU: "1001", FIELD: "更新后的值"}}

    def sample(db, request, source, raw, client, *, download, warnings):
        assert source["view_fields"] == [FIELD] and source["colored_paths"] == [FIELD]
        assert source["categories"] == {"1001": ("大类", "小类")}
        assert raw["fields"][FIELD] == "更新后的值"
        assert download("base", "table", RECORD, [token], tmp_path) == [str(cached)]
        return {"token": "sample"}

    monkeypatch.setattr(gallery, "LarkClient", lambda: SimpleNamespace(get_record=get_record))
    monkeypatch.setattr(workbench, "open_source_sample", sample)
    assert gallery.open_workbench(None, task, "table", RECORD)["sample"] == {"token": "sample"}
    assert calls == [("base", "table", RECORD)]
    assert gallery.open_workbench(None, task, "table", "rec-from-elsewhere")["sample"] is None
    assert calls == [("base", "table", RECORD)]


def test_manual_workbench_keeps_preview_when_view_coloring_is_unavailable(monkeypatch):
    schemas = [{"id": "sku", "name": SKU, "type": "text"}, {"id": "brand", "name": FIELD, "type": "text"}]
    request = {"sku_field": SKU, "data_source": "test", "lark_url": "https://test.invalid/base/token"}
    source = {"base_token": "base", "table_id": "table", "view_id": "view", "schemas": schemas}
    raw = {"record_id": RECORD, "fields": {SKU: "1001", FIELD: "品牌内容"}}

    def fail_colors(*args):
        raise LarkApiError("视图取色浏览器未启动")

    def prepare(db, state, record, folder, client, **kwargs):
        assert state["view_fields"] == [FIELD] and state["colored_paths"] == []
        assert record["values"] == {FIELD: "品牌内容"}
        return []

    monkeypatch.setattr(workbench, "read_session", lambda *_: nullcontext(None))
    monkeypatch.setattr(workbench.batch, "effective_category_map", lambda _: {})
    monkeypatch.setattr(workbench.detail, "view_field_order", lambda *_: [FIELD])
    monkeypatch.setattr(workbench.detail, "_colored_parameter_paths", fail_colors)
    monkeypatch.setattr(workbench, "prepare_existing_record", prepare)
    monkeypatch.setattr(workbench.design_content, "public", lambda _: {})
    result = workbench.open_source_sample(None, request, source, raw, None)
    assert result["warnings"] == ["暂时无法读取视图整列填色，已按字段生成"]


def test_workbench_custom_font_requires_current_sample_and_excludes_images(monkeypatch):
    from api import product_detail

    def validate(token):
        if token != "sample":
            raise ValueError("过期")
        return "base"

    monkeypatch.setattr(workbench, "base_token", validate)
    monkeypatch.setattr(product_detail, "asset_store", SimpleNamespace(
        get=lambda key: SimpleNamespace(kind=key, mime_type="font/otf"), read=lambda _: b"font bytes"))
    app = FastAPI()
    app.include_router(router)
    path = "/api/product-detail/design/fonts/custom"
    with TestClient(app) as client:
        assert client.get(f"{path}/expired/font").status_code == 404
        assert client.get(f"{path}/sample/image").status_code == 404
        response = client.get(f"{path}/sample/font", headers={"Origin": "null"})
        assert response.status_code == 200 and response.content == b"font bytes"
        assert response.headers["access-control-allow-origin"] == "*"
