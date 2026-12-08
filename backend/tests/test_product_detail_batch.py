import copy
import io
import json
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from features.product_detail import batch_service as service


def png(color="red"):
    buffer = io.BytesIO()
    Image.new("RGB", (80, 100), color).save(buffer, format="PNG")
    return buffer.getvalue()


class FakeLark:
    def __init__(self):
        self.schemas = [{"name": name, "id": f"f{i}", "type": "text"} for i, name in enumerate([
            "商品编号", "技术参数.基本信息.品牌", "主图详情图片路径", "审核状态", "隐藏列"])]
        self.records = [{"record_id": f"r{i}", "fields": {"商品编号": f"10000000000{i}",
            "技术参数.基本信息.品牌": "BOYANG", "主图详情图片路径": "", "审核状态": "待审核"}} for i in (1, 2)]
        self.views = {"v1": ["商品编号", "技术参数.基本信息.品牌", "审核状态"], "v2": ["商品编号", "审核状态"]}
        self.colored_fields = {}
        self.remote = {}
        self.uploads, self.removals, self.creates = [], [], []
        self.fail_upload_after = False
        self.fail_remove_after = False
        self.text_writes = []
        self.fail_text_after = False
        self.attachment_updates, self.attachment_reads = [], []

    def resolve_url(self, _):
        return {"base_token": "base", "table_id": "table", "view_id": "v1"}

    def list_tables(self, _base):
        return [{"id": "table", "name": "测试数据表"}]

    def list_fields(self, *_):
        return copy.deepcopy(self.schemas)

    def list_records(self, *_, **kwargs):
        if kwargs.get("view_id") == "v2":
            return copy.deepcopy(self.records[:1])
        return copy.deepcopy(self.records)

    def get_record(self, _base, _table, record_id, **_):
        return copy.deepcopy(next(r for r in self.records if r["record_id"] == record_id))

    def list_views(self, *_):
        return [{"id": name, "type": "grid"} for name in self.views]

    def list_colored_field_ids(self, _url, _base, _table, view_id):
        return set(self.colored_fields.get(view_id, ()))

    def view_visible_fields(self, _base, _table, view_id):
        return list(self.views[view_id])

    def set_view_visible_fields(self, _base, _table, view_id, names):
        self.views[view_id] = list(names)

    def create_fields(self, _base, _table, fields):
        for field in fields:
            assert field["name"] not in {f["name"] for f in self.schemas}
            self.creates.append(field["name"])
            self.schemas.append({**field, "id": f"f{len(self.schemas)}"})

    def upload_record_attachments(self, _base, _table, record_id, name, paths):
        fields = next(r["fields"] for r in self.records if r["record_id"] == record_id)
        for path in paths:
            self.uploads.append((record_id, name, str(path)))
            token = f"new-{len(self.uploads)}"
            self.remote[token] = Path(path).read_bytes()
            fields.setdefault(name, []).append({"file_token": token, "name": Path(path).name, "size": len(self.remote[token])})
        if self.fail_upload_after:
            self.fail_upload_after = False
            raise RuntimeError("上传成功但响应丢失")

    def remove_record_attachments(self, _base, _table, record_id, name, tokens):
        fields = next(r["fields"] for r in self.records if r["record_id"] == record_id)
        self.removals.append((record_id, name, list(tokens)))
        fields[name] = [item for item in fields.get(name, []) if item["file_token"] not in tokens]
        if self.fail_remove_after:
            self.fail_remove_after = False
            raise RuntimeError("旧附件移除成功但响应丢失")

    def download_record_attachments(self, _base, _table, _record, tokens, folder):
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for token in tokens:
            path = folder / f"{token}.png"
            path.write_bytes(self.remote[token])
            paths.append(str(path))
        return paths

    def batch_update_records(self, _base, _table, records):
        for record_id, fields in records.items():
            self.text_writes.append((record_id, copy.deepcopy(fields)))
            next(r['fields'] for r in self.records if r['record_id'] == record_id).update(fields)
        if self.fail_text_after:
            self.fail_text_after = False
            raise RuntimeError('文字写回成功但响应丢失')

    def upload_attachment_image(self, _base, path):
        self.uploads.append((Path(path).parent.name, Path(path).stem, str(path)))
        token = f'new-{len(self.uploads)}'
        self.remote[token] = Path(path).read_bytes()
        if self.fail_upload_after:
            self.fail_upload_after = False
            raise RuntimeError('素材已上传但token响应丢失')
        return token

    def update_attachment_fields(self, _base, _table, record_id, fields):
        self.attachment_updates.append((record_id, copy.deepcopy(fields)))
        next(r['fields'] for r in self.records if r['record_id'] == record_id).update(copy.deepcopy(fields))
        return copy.deepcopy(next(r for r in self.records if r['record_id'] == record_id))

    def get_attachment_records(self, _base, _table, record_ids):
        self.attachment_reads.append(list(record_ids))
        return [self.get_record(_base, _table, record_id) for record_id in record_ids]

    def seed(self, record_id, name, token="old"):
        if name not in {f["name"] for f in self.schemas}:
            self.schemas.append({"name": name, "id": f"f{len(self.schemas)}", "type": "attachment"})
            for visible in self.views.values():
                visible.insert(1, name)
        self.remote[token] = png("blue")
        next(r["fields"] for r in self.records if r["record_id"] == record_id)[name] = [{"file_token": token, "name": token + ".png", "size": len(self.remote[token])}]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    import database
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(service.settings, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(service.settings, "DATA_DIR", tmp_path / "data")
    fake = FakeLark()
    monkeypatch.setattr(service, "LarkClient", lambda: fake)
    original = tmp_path / "original.png"
    original.write_bytes(png())
    monkeypatch.setattr(service, "_cached_original", lambda *_: original)
    monkeypatch.setattr(service.detail, "load_template", lambda *_: {"template": {}})
    monkeypatch.setattr(service, "_order", lambda _db, r, _, *_args: r.update(field_differences=[], ordered_paths=list(r["values"])))

    def render(record, _template, folder, **_options):
        record["pages"] = []
        for index in range(record.get("test_pages", 1)):
            path = folder / f"page{index + 1}.jpg"
            path.write_bytes(png("red" if index % 2 else "green"))
            record["pages"].append(str(path))
        path = folder / "参数图.jpg"
        path.write_bytes(png("purple"))
        record["generated"] = str(path)
        record["render_hashes"] = {p: service._file_hash(p) for p in [record["generated"], *record["pages"], record["original"],
            *(a["path"] for a in record["assets"] if a["decision"] == "keep")] if p}
        record["approved_revision"] = None
    monkeypatch.setattr(service, "_render", render)
    with factory() as db:
        yield db, fake
    engine.dispose()


def create(db, **kwargs):
    request = {"data_source": "test", "lark_url": "https://example/base/base", "table_id": "table", "image_source_mode": "existing",
        "record_scope": "table", "sku_field": "商品编号", "all_records": True, **kwargs}
    task = service.create_task(db, request)
    service.run_operation(task.id)
    return task.id


@pytest.fixture
def sku_lookup(setup, monkeypatch):
    from features.product_detail import sku_batch_service as lookup
    db, fake = setup
    monkeypatch.setattr(lookup, "LarkClient", lambda: fake)
    tables = [{"id": "table", "name": "测试数据表"}, {"id": "other", "name": "另一大类"}, {"id": "notes", "name": "说明表"}]
    other_schema = [{"name": "商品编号", "type": "text"}, {"name": "另一参数.分组.名称", "type": "text"}]
    other_records = [{"record_id": "r1", "fields": {"商品编号": "200000000001", "另一参数.分组.名称": "另一值"}}]
    original_fields, original_records = fake.list_fields, fake.list_records
    calls = []
    fake.list_tables = lambda _: copy.deepcopy(tables)
    fake.list_fields = lambda _base, table: copy.deepcopy(other_schema if table == "other" else [] if table == "notes" else original_fields())

    def records(_base, table, **kwargs):
        calls.append((table, kwargs))
        return copy.deepcopy(other_records if table == "other" else original_records(**kwargs))

    fake.list_records = records
    request = {"data_source": "test", "lark_url": "x", "image_source_mode": "existing", "lookup_scope": "base",
               "sku_field": "商品编号", "sku_text": "100000000001、200000000001\n100000000001；", "table_views": {"other": "v1"}}
    return lookup, db, fake, request, other_records, calls


@pytest.mark.parametrize("text, expected", [("A\r\nB、C，D,E；F;G\tH A", list("ABCDEFGH")), ("123.0、123、1.23e2", ["123"])])
def test_pasted_sku_parser(text, expected):
    from features.product_detail.sku_batch_service import parse_skus
    assert parse_skus(text) == expected
    with pytest.raises(ValueError, match="至少输入"):
        parse_skus(" 、； \n")


def test_cross_base_skus_create_separate_tables_and_only_pasted_records(sku_lookup):
    lookup, db, fake, request, _, calls = sku_lookup
    preview, _ = lookup.inspect(request)
    assert preview["can_create"] and preview["scanned_table_count"] == 3
    assert preview["skus"] == ["100000000001", "200000000001"]
    assert preview["skipped_tables"][0]["table_name"] == "说明表"
    assert all(not options.get("view_id") for _, options in calls)
    tasks = lookup.create_tasks(db, {**request, "signature": preview["signature"]})
    assert len(tasks) == 2
    states = [service._load(db, task["id"]) for task in tasks]
    assert [state["table_id"] for state in states] == ["table", "other"]
    assert [[r["sku"] for r in state["records"]] for state in states] == [["100000000001"], ["200000000001"]]
    # 即使不同表的 record_id 相同，也不能混用字段或记录。
    assert states[1]["records"][0]["values"] == {"另一参数.分组.名称": "另一值"}
    assert "另一参数.分组.名称" not in states[0]["columns"]
    assert not fake.creates and not fake.uploads and not fake.text_writes


@pytest.mark.parametrize("kind", ["missing", "duplicate_same_table", "duplicate_other_table"])
def test_pasted_skus_missing_and_ambiguous_block_all_creation(sku_lookup, kind):
    lookup, db, fake, request, other_records, _ = sku_lookup
    if kind == "missing":
        request["sku_text"] += ",missing"
    elif kind == "duplicate_same_table":
        fake.records.append({"record_id": "duplicate", "fields": {"商品编号": "100000000001"}})
    else:
        other_records.append({"record_id": "duplicate", "fields": {"商品编号": "100000000001"}})
    preview, _ = lookup.inspect(request)
    assert not preview["can_create"]
    assert any(item["status"] == ("missing" if kind == "missing" else "ambiguous") for item in preview["items"])
    with pytest.raises(ValueError, match="未找到、重复命中"):
        lookup.create_tasks(db, {**request, "signature": preview["signature"]})
    assert db.query(service.Task).count() == 0


def test_pasted_skus_revalidate_before_creation_and_support_table_scope(sku_lookup):
    lookup, db, fake, request, _, _ = sku_lookup
    preview, _ = lookup.inspect(request)
    fake.records[0]["fields"]["技术参数.基本信息.品牌"] = "已修改"
    with pytest.raises(ValueError, match="重新校验"):
        lookup.create_tasks(db, {**request, "signature": preview["signature"]})
    assert db.query(service.Task).count() == 0
    single, _ = lookup.inspect({**request, "lookup_scope": "table", "table_id": "table"})
    assert single["scanned_table_count"] == 1
    assert single["items"][1]["status"] == "missing"


def test_pasted_skus_require_explicit_reference_view_and_preserve_table_reference_rules(sku_lookup):
    lookup, _, fake, request, _, _ = sku_lookup
    preview, _ = lookup.inspect({**request, "table_views": {}})
    assert not preview["can_create"]
    assert preview["tables"][1]["color_view_id"] is None
    # 未选SKU的真实值仍影响整列是否为参考值，不能仅按抽样行判断。
    fake.records[0]["fields"]["技术参数.基本信息.品牌"] = "参考:博扬"
    _, sources = lookup.inspect(request)
    assert not sources[0]["reference_values"]


def test_pasted_skus_multi_task_creation_rolls_back_together(sku_lookup, monkeypatch):
    lookup, db, _, request, _, _ = sku_lookup
    preview, _ = lookup.inspect(request)
    original_create = service.create_task

    def fail_second(db, request, **options):
        if request["table_id"] == "other":
            raise ValueError("第二表创建失败")
        return original_create(db, request, **options)

    monkeypatch.setattr(service, "create_task", fail_second)
    with pytest.raises(ValueError, match="第二表创建失败"):
        lookup.create_tasks(db, {**request, "signature": preview["signature"]})
    db.rollback()
    assert db.query(service.Task).count() == 0


def test_pasted_skus_do_not_treat_unreadable_table_as_missing(sku_lookup):
    lookup, db, fake, request, _, _ = sku_lookup
    list_fields = fake.list_fields

    def unreadable(base, table):
        if table == "other":
            raise service.LarkApiError("读取失败")
        return list_fields(base, table)

    fake.list_fields = unreadable
    with pytest.raises(service.LarkApiError, match="读取失败"):
        lookup.inspect(request)
    assert db.query(service.Task).count() == 0


def test_pasted_sku_http_preview_and_creation_only_schedule_selected_tables(sku_lookup, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.product_detail import router, get_db
    lookup, db, _, request, _, _ = sku_lookup
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    started = []
    monkeypatch.setattr(service, "run_operation", lambda task_id: started.append(task_id))
    with TestClient(app) as client:
        preview = client.post("/api/product-detail/batch/sku-inspect", json=request)
        assert preview.status_code == 200 and preview.json()["can_create"]
        # 客户端即使携带旧的整表选取标记，也只能创建所粘贴SKU的记录。
        result = client.post("/api/product-detail/batch/sku-tasks", json={**request,
            "all_records": True, "record_ids": ["r2"], "signature": preview.json()["signature"]})
        assert result.status_code == 200
        tasks = result.json()["tasks"]
        assert len(tasks) == 2 and started == [task["id"] for task in tasks]
        assert sum(len(service._load(db, task["id"])["records"]) for task in tasks) == 2


def test_pasted_sku_http_rejects_stale_preview_without_creating_tasks(sku_lookup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.product_detail import router, get_db
    _, db, _, request, _, _ = sku_lookup
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        result = client.post("/api/product-detail/batch/sku-tasks", json={**request, "signature": "stale"})
        assert result.status_code == 409 and "重新校验" in result.json()["detail"]
    assert db.query(service.Task).count() == 0


def test_caption_rules_apply_on_generation_keep_raw_and_freeze_writeback(setup):
    from features.product_detail import caption_replacements
    db, fake = setup
    fake.seed("r1", "技术参数")
    task_id = create(db)
    state = service._load(db, task_id)
    record = state["records"][0]
    asset = record["assets"][0]
    asset["captions"] = [{"text": "备注：请以产品实际尺寸为主"}]
    service._save(db, task_id, state, record)
    before = copy.deepcopy(record)
    saved = caption_replacements.save(db, 0, caption_replacements.DEFAULT_RULES)
    row = service.public_review(db, task_id, record_id="r1")["records"][0]
    assert row["assets"][0]["captions"][0]["text"] == "备注：请以商品实际尺寸为主"
    assert service._load(db, task_id)["records"][0] == before
    service.reserve(db, task_id, "prepare", ["r1"], {"r1": record["revision"]})
    service.run_operation(task_id)
    current = service._load(db, task_id)
    generated = current["records"][0]
    assert generated["caption_replacements"] == saved
    assert generated["assets"][0]["captions"] == asset["captions"]
    current["request"]["image_source_mode"] = "extract"
    generated["assets"][0]["origin"] = "extracted"
    assert service._caption_writes(current, generated)["图注｜技术参数"] == "备注：请以商品实际尺寸为主"
    # 改全局规则不会改变已生成版本的写回内容。
    caption_replacements.save(db, saved["version"], [])
    assert service._caption_writes(current, generated)["图注｜技术参数"] == "备注：请以商品实际尺寸为主"
    service.reserve(db, task_id, "prepare", ["r1"], {"r1": generated["revision"]})
    service.run_operation(task_id, {"template_saved": True})
    regenerated = service._load(db, task_id)["records"][0]
    assert regenerated["caption_replacements"] == {"version": 2, "rules": []}
    assert service._asset_captions(regenerated, regenerated["assets"][0]) == asset["captions"]
    assert not fake.attachment_updates


def test_data_source_switch_invalidates_approval_and_keeps_task_local(setup, tmp_path, monkeypatch):
    from features.product_detail import data_source
    from schemas.task import TaskConfigSnapshot
    db, _ = setup
    task_id = create(db)
    engine = create_engine(f"sqlite:///{tmp_path / 'tasks.db'}")
    Base.metadata.create_all(engine)
    engine.dispose()
    monkeypatch.setattr(data_source, "MAIN_DATA", tmp_path)
    before = service._load(db, task_id)
    service.change_data_source(db, task_id, "main")
    after = service._load(db, task_id)
    assert after["request"]["data_source"] == "main"
    assert all(r["status"] == "blocked" and r["approved_revision"] is None for r in after["records"])
    assert [r["revision"] for r in after["records"]] == [r["revision"] + 1 for r in before["records"]]
    assert json.loads(db.query(TaskConfigSnapshot).filter_by(task_id=task_id).one().config_json)["data_source"] == "main"
    after["records"][0]["journal"] = {"written": True}
    service._save(db, task_id, after)
    with pytest.raises(ValueError, match="已有审核写回进度"):
        service.change_data_source(db, task_id, "test")


def test_manual_and_configured_image_sections_follow_fields_in_original_order(setup, tmp_path):
    image = tmp_path / 'crop.png'
    image.write_bytes(png())
    fields = ['接口说明.光接口参数.波长', '接口说明.电源接口参数.功耗']
    anchors = ['接口说明.点对点应用场景', '接口说明.安装方式', '接口说明.线路图']
    record = {'sku': '100094902603', 'values': {path: '值' for path in fields},
              'ordered_paths': fields, 'source_structure': {},
              'configured_image_headings': anchors[:2], 'manual_image_headings': anchors[2:],
              'assets': [{'id': str(i), 'origin': 'extracted', 'anchor': anchor, 'decision': 'keep',
                          'path': str(image), 'source_box': [0, y, 80, y + 10]}
                         for i, (anchor, y) in enumerate(zip(reversed(anchors), [300, 200, 100]))]}
    _, template, _ = service._batch_render_input(record, service.detail.default_template().to_dict())
    assert [section.title for section in template.sections] == [
        '光接口参数', '电源接口参数', '点对点应用场景', '安装方式', '线路图']


@pytest.mark.parametrize('configured', [False, True])
def test_same_name_image_stays_at_primary_start_with_other_images_at_end(setup, tmp_path, configured):
    image = tmp_path / 'crop.png'
    image.write_bytes(png())
    fields = ['接口说明.光接口参数.波长', '接口说明.电源接口参数.功耗']
    anchors = ['接口说明.接口说明', '接口说明.点对点应用场景', '接口说明.线路图']
    record = {'sku': 'sku', 'values': {path: '值' for path in fields}, 'ordered_paths': fields,
              'source_structure': dict.fromkeys([anchors[0], '接口说明.光接口参数', '接口说明.电源接口参数', *anchors[1:]], True),
              'configured_image_headings': anchors if configured else [],
              'assets': [{'id': str(i), 'origin': 'extracted', 'anchor': anchor, 'decision': 'keep',
                          'path': str(image), 'source_box': [0, i * 20, 80, i * 20 + 10]}
                         for i, anchor in enumerate(anchors)]}
    _, template, _ = service._batch_render_input(record, service.detail.default_template().to_dict())
    assert [section.title for section in template.sections] == [
        '接口说明', '光接口参数', '电源接口参数', '点对点应用场景', '线路图']


def test_configured_heading_visibility_does_not_supply_source_position(tmp_path):
    image = tmp_path / 'crop.png'
    image.write_bytes(png())
    field = '技术参数.基本信息.型号'
    anchor = '技术参数.商品图'
    record = {'sku': 'sku', 'values': {field: '型号'}, 'view_ordered': True, 'view_fields': [field],
              'source_structure': {'技术参数.基本信息': True}, 'configured_image_headings': [anchor],
              'assets': [{'id': 'crop', 'origin': 'extracted', 'anchor': anchor, 'decision': 'keep',
                          'path': str(image), 'source_box': [0, 100, 80, 200], 'source_leading_image': True}]}
    product, template, _ = service._batch_render_input(record, service.detail.default_template().to_dict())
    assert [section.title for section in template.sections] == ['商品图', '基本信息']
    assert product.source_structure[anchor] is True


def test_batch_task_uses_table_name_and_creation_time(setup):
    db, _ = setup
    task = service.create_task(db, {"lark_url": "https://example/base/base", "table_id": "table",
        "image_source_mode": "existing", "record_scope": "table", "sku_field": "商品编号",
        "all_records": True, "name": "旧自定义名"})
    assert task.name == f"测试数据表 {task.created_at:%Y-%m-%d %H:%M}"
    assert service._load(db, task.id)["name"] == task.name


def test_history_renaming_matches_base_and_selected_table(setup):
    from features.product_detail.task_naming import rename_history
    db, fake = setup
    task = service.create_task(db, {"lark_url": "https://tenant.feishu.cn/base/base?table=other",
        "table_id": "table", "image_source_mode": "existing", "record_scope": "table",
        "sku_field": "商品编号", "all_records": True})
    task.name = "旧任务名"
    db.commit()
    expected = f"测试数据表 {task.created_at:%Y-%m-%d %H:%M}"
    result = rename_history(db, fake, apply=True)
    assert result["changed"][0]["new"] == expected
    assert db.get(type(task), task.id).name == expected
    assert service._load(db, task.id)["name"] == expected


def approve_publish(db, task_id, ids):
    state = service._load(db, task_id)
    revisions = {r["record_id"]: r["revision"] for r in state["records"]}
    service.review_action(db, task_id, ids, "approve", revisions)
    service.reserve(db, task_id, "publish", ids, revisions)
    service.run_operation(task_id)
    return service._load(db, task_id)


def test_technical_image_batch_default_preserves_sku_override_and_uses_full_crop(setup, tmp_path):
    db, fake = setup
    task = create(db)
    screenshot = tmp_path / 'screenshot.png'
    screenshot.write_bytes(png('blue'))
    transparent = tmp_path / 'transparent.png'
    transparent.write_bytes(png('red'))
    state = service._load(db, task)
    for record in state['records']:
        record.update(image_source_mode='extract', extracted=True, template={'canvas': {}}, assets=[{
            'id': 'main-png', 'origin': 'extracted', 'source_kind': service.MAIN_PNG_KIND,
            'anchor': service.TECHNICAL_TITLE, 'decision': 'keep', 'path': str(transparent),
            'original_crop': str(screenshot), 'captions': [{'text': '备注：截图已有'}],
        }])
    service._save(db, task, state)
    first = state['records'][0]
    service.reserve_technical_image(db, task, 'selected', 'png', {'r1': first['revision']})
    service.run_operation(task, {'technical_image': True})
    assert service.reserve_technical_image(db, task, 'batch', 'screenshot', {})['generating'] == 1
    service.run_operation(task, {'technical_image': True})
    state = service._load(db, task)
    first, second = state['records']
    assert state['technical_image_default'] == 'screenshot'
    assert first['technical_image_override'] == first['technical_image_mode'] == 'png'
    assert next(service._included_assets(first))['path'] == str(transparent)
    assert not second.get('technical_image_override') and second['technical_image_mode'] == 'screenshot'
    assert [(name, asset['path']) for name, asset in service._extracted_images(state, second)] == [
        ('图片｜技术参数', str(screenshot)),
    ]
    assert not service._caption_writes(state, second)
    assert second['assets'][0]['captions'] == [{'text': '备注：截图已有'}]
    device = tmp_path / 'device.png'
    device.write_bytes(png('green'))
    second['assets'][0]['device_crop'] = str(device)
    assert next(service._included_assets(second))['path'] == str(device)
    assert service._caption_writes(state, second) == {'图注｜技术参数': '备注：截图已有'}
    assert service.reserve_technical_image(db, task, 'selected', 'inherit', {'r1': first['revision']})['generating'] == 1
    service.run_operation(task, {'technical_image': True})
    first = service._load(db, task)['records'][0]
    assert not first.get('technical_image_override') and first['technical_image_mode'] == 'screenshot'
    assert not fake.uploads and not fake.text_writes


def test_batch_source_mapping_prefers_first_source_and_saves_minor_rule(setup):
    from features.detail_catalog.detail_path_index_service import active_mapping_map

    db, fake = setup
    target = "技术参数.基本信息.品牌"
    new_target = "技术参数.基本信息.备用名称"
    first_source = "原图.规格.最先出现"
    second_source = "原图.正文.再次出现"
    fake.schemas.append({"name": new_target, "id": "new-target", "type": "text"})
    task = create(db)
    state = service._load(db, task)
    record, other = state["records"]
    other_revision = other["revision"]
    record["category"] = ["光端机", "小类甲"]
    other["category"] = ["光端机", "小类乙"]
    for row in (record, other):
        for index, source, value in [(1, first_source, "先出现"), (2, second_source, "后出现")]:
            db.add(service.DetailSkuParameter(sku=row["sku"], position=index, source_path=source, parameter_value=value,
                     standard_path_override=target, source_task_id=task, source_completed_at=datetime.now()))
    service._save(db, task, state)

    service.reserve(db, task, "prepare", ["r1"], {"r1": record["revision"]})
    service.run_operation(task)
    record = service._load(db, task)["records"][0]
    assert record["mapped_body_values"] == {target: "先出现"}
    assert record["protected_body_fields"] == [target]
    assert record["values"] == {target: "BOYANG"}

    service.edit_record(db, task, "r1", {"revision": record["revision"], "mapping_version": 0,
                        "source_mapping": {"source_path": first_source, "target_path": new_target}})
    service.run_operation(task)
    record, other = service._load(db, task)["records"]
    assert record["mapped_body_values"] == {target: "后出现", new_target: "先出现"}
    assert record["values"] == {target: "BOYANG"}
    assert other["revision"] == other_revision
    assert active_mapping_map(db, ("光端机", "小类甲"))[first_source.casefold()] == ("map", new_target)
    assert first_source.casefold() not in active_mapping_map(db, ("光端机", "小类乙"))
    assert not fake.text_writes and not fake.uploads


def test_duplicate_mapping_with_missing_first_value_needs_confirmation():
    from features.product_detail.batch_field_mapping import body_selection

    target = "技术参数.物理特性.尺寸"
    sources = [{"target_path": target, "source_position": 9, "value": "宽481mm", "edited": False},
               {"target_path": target, "source_position": 1, "value": "", "edited": False}]
    values, protected, missing = body_selection(sources, [target], {"values": {}})
    assert values == {} and protected == [target] and missing == [target]


def test_published_record_can_be_edited_and_written_back_without_old_pages_or_crops(setup, tmp_path):
    db, fake = setup
    task = create(db)
    state = service._load(db, task)
    row = state["records"][0]
    anchor = "技术参数.基本信息"
    image_field, caption_field = "图片｜" + anchor, "图注｜" + anchor
    crop = tmp_path / "first-crop.png"
    crop.write_bytes(png("blue"))
    row.update(image_source_mode="extract", extracted=True, test_pages=3, assets=[{
        "id": "crop", "path": str(crop), "origin": "extracted", "decision": "keep",
        "anchor": anchor, "captions": [{"text": "备注：旧图注"}],
    }])
    service._save(db, task, state, row)
    service.reserve(db, task, "prepare", ["r1"], {"r1": row["revision"]})
    service.run_operation(task)
    published = approve_publish(db, task, ["r1"])["records"][0]
    assert published["status"] == "published", published["issues"]
    before = copy.deepcopy(fake.records[0]["fields"])
    assert before[image_field] and before[caption_field] == "备注：旧图注"
    assert before["参数图_第3页"]

    state = service._load(db, task)
    state["records"][0]["test_pages"] = 1
    service._save(db, task, state)
    service.edit_record(db, task, "r1", {"revision": published["revision"], "images": [
        {"id": "crop", "anchor": anchor, "decision": "exclude"},
    ]})
    service.run_operation(task)
    row = service._load(db, task)["records"][0]
    assert row["status"] == "needs_review" and row["last_published_revision"] == published["revision"]
    assert row["generated"] != published["generated"] and Path(published["generated"]).is_file()
    assert fake.records[0]["fields"] == before

    fake.fail_upload_after = True
    result = approve_publish(db, task, ["r1"])
    assert result["records"][0]["status"] == "publish_failed"
    assert fake.records[0]["fields"] == before
    service.reserve(db, task, "publish", ["r1"], {"r1": row["revision"]})
    service.run_operation(task)
    result = service._load(db, task)
    assert [r["status"] for r in result["records"]] == ["published", "needs_review"]
    fields = fake.records[0]["fields"]
    assert fields["新参数图"] != before["新参数图"] and len(fields["新参数图"]) == 1
    assert fields["参数图_第3页"] == [] and fields[image_field] == [] and fields[caption_field] == "-"
    assert fields["审核状态"] == before["审核状态"]


def test_reopen_published_protects_remote_edits_and_preserves_unrelated_attachments(setup):
    db, fake = setup
    name = "图片｜技术参数.基本信息"
    fake.seed("r1", name, "manual")
    task = create(db)
    row = approve_publish(db, task, ["r1"])["records"][0]
    revision = {"r1": row["revision"]}
    before = copy.deepcopy(fake.records[0]["fields"])
    fake.seed("r1", "新参数图", "external")
    with pytest.raises(ValueError, match="飞书已变化"):
        service.reserve(db, task, "prepare", ["r1"], revision)
    assert service._load(db, task)["records"][0]["status"] == "published"
    fake.records[0]["fields"] = before
    service.review_action(db, task, ["r1"], "exclude", revision)
    assert fake.records[0]["fields"] == before
    fake.records[0]["fields"]["技术参数.基本信息.品牌"] = "新版品牌"
    service.reserve(db, task, "prepare", ["r1"], revision)
    service.run_operation(task)
    assert service._load(db, task)["records"][0]["values"]["技术参数.基本信息.品牌"] == "新版品牌"
    row = approve_publish(db, task, ["r1"])["records"][0]
    assert row["status"] == "published", row["issues"]
    assert fake.records[0]["fields"][name] == before[name]


@pytest.mark.parametrize(("reference", "height", "issue"), [
    (99.9, 100, service.MAIN_PNG_HEIGHT_ISSUE),
    (100, 100, ""),
    (300, 300, ""),
    (300.1, 300, service.MAIN_PNG_HEIGHT_ISSUE),
    (None, 170, service.MAIN_PNG_MISSING_HEIGHT_ISSUE),
])
def test_main_png_review_range_checks_unrounded_reference(reference, height, issue):
    row = {"assets": [{"source_kind": "main_png", "anchor": "技术参数", "decision": "keep",
                       "reference_height": reference}]}
    assert service._main_png_sizing(row) == {"reference_height": reference, "display_height": height, "issue": issue}


def test_reprepare_restores_horizontal_padding_of_cached_main_png(setup, tmp_path):
    db, fake = setup
    source = tmp_path / "product" / "主图"
    source.mkdir(parents=True)
    image = Image.new("RGBA", (800, 800))
    image.paste("blue", (130, 200, 640, 500))
    image.save(source / "1.png")
    fake.records[0]["fields"]["主图详情图片路径"] = str(source.parent)
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    row = state["records"][0]
    old = Path(row["original"]).with_name("主图透图.png")
    image.crop((130, 200, 640, 500)).save(old)
    captions = [{"text": "备注：以实物为准", "bbox": [0, 0, 1, 1]}]
    row.update(image_source_mode="extract", extracted=True, manifest={
        "primary_png_figures": [{"source_width": 750, "boxes": [{"box": [10, 50, 740, 335], "score": 0.9}]}],
    }, assets=[{
        "id": "main-png", "origin": "extracted", "source_kind": "main_png", "source_name": "1.png",
        "path": str(old), "anchor": "技术参数", "decision": "keep", "captions": captions,
    }])
    service._save(db, task, state)
    service.reserve(db, task, "prepare", ["r1"], {"r1": row["revision"]})
    service.run_operation(task)
    row = service._load(db, task)["records"][0]
    assert row["status"] == "blocked" and row["issues"] == [service.MAIN_PNG_HEIGHT_ISSUE]
    asset = row["assets"][0]
    assert asset["preserves_source_width"]
    assert asset["captions"] == captions
    assert service._main_png_sizing(row)["display_height"] == 304
    assert old.is_file() and asset["path"] != str(old)
    with Image.open(asset["path"]) as updated:
        assert updated.size == (800, 300)
        assert updated.getchannel("A").getbbox() == (130, 0, 640, 300)

    with pytest.raises(ValueError, match="可调整范围"):
        service.save_main_png_height(db, task, "r1", row["revision"], 301)
    service.save_main_png_height(db, task, "r1", row["revision"], 240)
    service.run_operation(task)
    saved = service._load(db, task)["records"][0]
    assert saved["status"] == "needs_review" and saved["revision"] == row["revision"] + 1
    assert saved["assets"][0]["path"] == asset["path"]
    assert service._main_png_sizing(saved) == {"reference_height": 304, "display_height": 240, "issue": ""}
    with pytest.raises(ValueError, match="审核版本已变化"):
        service.save_main_png_height(db, task, "r1", row["revision"], 200)

    preview = service.preview_main_png_height(db, task, "r1", saved["revision"])
    assert preview["crop"]["bounds"] == (200, 500)
    full = Path(preview["crop"]["path"])
    original_bytes = full.read_bytes()
    with pytest.raises(ValueError, match="没有可见像素"):
        service.save_main_png_height(db, task, "r1", saved["revision"], 10, (0, 100))
    service.save_main_png_height(db, task, "r1", saved["revision"], 240, (196, 500))
    service.run_operation(task)
    cropped = service._load(db, task)["records"][0]
    assert cropped["status"] == "needs_review"
    assert cropped["assets"][0]["png_crop_bounds"] == [196, 500]
    assert service.image_file(db, task, str(full)) == full.resolve()
    assert full.read_bytes() == original_bytes
    with Image.open(cropped["assets"][0]["path"]) as adjusted:
        assert adjusted.size == (800, 304)
        assert adjusted.getchannel("A").getbbox() == (130, 4, 640, 304)


def test_caption_writeback_and_attachment_reuse(setup, monkeypatch):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    row = state["records"][0]
    state["request"]["image_source_mode"] = "extract"
    crop = Path(row["generated"]).with_name("equipment.png")
    crop.write_bytes(png("blue"))
    image_name = "图片｜技术参数"
    caption_name = "图注｜技术参数"
    notes = "整机尺寸：宽485mm\n备注：以实物为准"
    row["assets"] = [{"id": "crop-1", "origin": "extracted", "decision": "keep", "path": str(crop),
                      "anchor": "技术参数", "captions": [{"text": line} for line in notes.splitlines()]}]
    row["render_hashes"][str(crop)] = service._file_hash(crop)
    row.update(status="blocked", issues=[service.LEGACY_CAPTION_WRITE_ISSUE])
    service._save(db, task, state)
    assert service.public_review(db, task)["counts"] == {"needs_review": 1}

    update = fake.update_attachment_fields

    def response_lost(base, table, record_id, fields):
        update(base, table, record_id, fields)
        raise RuntimeError("记录更新成功但响应丢失")

    monkeypatch.setattr(fake, "update_attachment_fields", response_lost)
    published = approve_publish(db, task, ["r1"])["records"][0]
    assert published["status"] == "published", published["issues"]
    assert len(fake.attachment_updates) == 1
    assert fake.attachment_reads == [["r1"]]
    assert fake.attachment_updates[0][1][caption_name] == notes
    assert next(f for f in fake.schemas if f["name"] == caption_name)["type"] == "text"
    assert all(fields[-4:] == ["原参数图", "新参数图", image_name, caption_name] for fields in fake.views.values())
    assert caption_name not in fake.records[1]["fields"]
    assert fake.records[0]["fields"]["技术参数.基本信息.品牌"] == "BOYANG"

    # 飞书换过附件后，复用模式把同层图注读回，写回时保持输入附件和图注。
    fake.seed("r1", image_name, "replacement")
    reused = create(db, all_records=False, record_ids=["r1"])
    row = service._load(db, reused)["records"][0]
    assert row["assets"][0]["captions"] == [{"text": line} for line in notes.splitlines()]
    assert row["values"] == {"技术参数.基本信息.品牌": "BOYANG"}
    row = approve_publish(db, reused, ["r1"])["records"][0]
    assert row["status"] == "published", row["issues"]
    assert image_name not in fake.attachment_updates[-1][1]
    assert caption_name not in fake.attachment_updates[-1][1]
    assert fake.records[0]["fields"][caption_name] == notes
    assert fake.records[0]["fields"][image_name][0]["file_token"] == "replacement"
    assert fake.creates.count(caption_name) == 1


def test_caption_snapshot_rejects_edits_and_wrong_field_type():
    name = "图注｜技术参数"
    notes = "尺寸：10mm\n备注：以实物为准"
    row = {"input_captions": {name: notes}}
    schemas = [{"name": name, "type": "text"}]
    service._validate_captions(row, {name: [{"text": "尺寸：10mm"}, {"text": "\n"}, {"text": "备注：以实物为准"}]}, schemas, {})
    with pytest.raises(ValueError, match="飞书图注已变化"):
        service._validate_captions(row, {name: "改过的图注"}, schemas, {})
    with pytest.raises(ValueError, match="图注字段不是文本"):
        service._validate_captions(row, {}, [{"name": name, "type": "17"}], {name: notes})


def test_batch_caption_placeholders_cover_records_without_a_crop(setup):
    db, fake = setup
    task = create(db)
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    first, second = state["records"]
    crop = Path(first["generated"]).with_name("equipment.png")
    crop.write_bytes(png("blue"))
    caption_name = "图注｜技术参数"
    notes = "备注：以实物为准"
    first["assets"] = [{"id": "crop-1", "origin": "extracted", "decision": "keep", "path": str(crop),
                        "anchor": "技术参数", "captions": [{"text": notes}]}]
    first["render_hashes"][str(crop)] = service._file_hash(crop)
    second["assets"] = []
    service._save(db, task, state)

    result = approve_publish(db, task, ["r1", "r2"])
    assert all(record["status"] == "published" for record in result["records"]), result["records"]
    assert fake.records[0]["fields"][caption_name] == notes
    assert fake.records[1]["fields"][caption_name] == "-"
    assert not fake.records[1]["fields"].get("图片｜技术参数")
    service._validate_captions({"input_captions": {}}, {caption_name: "-"}, [{"name": caption_name, "type": "text"}], {})


def test_pipeline_uploads_next_sku_while_previous_record_is_updating(setup, monkeypatch):
    db, fake = setup
    task = create(db)
    upload, update = fake.upload_attachment_image, fake.update_attachment_fields
    writing, uploaded_next = threading.Event(), threading.Event()
    active_writes = []

    def upload_next(base, path):
        if Path(path).parent.name == 'r2':
            assert writing.wait(5), '更新A没有与上传B交叠'
            token = upload(base, path)
            uploaded_next.set()
            return token
        return upload(base, path)

    def update_serial(base, table, record_id, fields):
        assert not active_writes
        active_writes.append(record_id)
        try:
            if record_id == 'r1':
                writing.set()
                assert uploaded_next.wait(5), '更新A阻塞了上传B'
            assert all(item['file_token'] in fake.remote for values in fields.values() for item in values)
            return update(base, table, record_id, fields)
        finally:
            active_writes.pop()

    monkeypatch.setattr(fake, 'upload_attachment_image', upload_next)
    monkeypatch.setattr(fake, 'update_attachment_fields', update_serial)
    result = approve_publish(db, task, ['r1', 'r2'])
    assert [r['status'] for r in result['records']] == ['published', 'published']
    assert [r[0] for r in fake.attachment_updates] == ['r1', 'r2']
    assert all(r['timings']['upload']['calls'] == 2 and r['timings']['writeback']['calls'] == 1 for r in result['records'])


def test_pipeline_upload_failure_does_not_block_later_skus(setup, monkeypatch):
    db, fake = setup
    task = create(db)
    upload = fake.upload_attachment_image

    def fail_first(base, path):
        if Path(path).parent.name == 'r1':
            raise TimeoutError('test timeout')
        return upload(base, path)

    monkeypatch.setattr(fake, 'upload_attachment_image', fail_first)
    result = approve_publish(db, task, ['r1', 'r2'])
    assert [r['status'] for r in result['records']] == ['publish_failed', 'published']
    assert '原拼接图.jpg' in result['records'][0]['issues'][0]
    assert result['records'][0]['timings']['upload']['calls'] == 1
    assert [r[0] for r in fake.attachment_updates] == ['r2']


def test_pipeline_limits_upload_lookahead_while_writer_waits(setup, monkeypatch):
    db, fake = setup
    for i in range(3, 7):
        item = copy.deepcopy(fake.records[0])
        item['record_id'], item['fields']['商品编号'] = f'r{i}', f'10000000000{i}'
        fake.records.append(item)
    task = create(db)
    upload, update = fake.upload_attachment_image, fake.update_attachment_fields
    third_uploaded, fourth_uploaded = threading.Event(), threading.Event()

    def upload_ahead(base, path):
        token = upload(base, path)
        if Path(path).parent.name == 'r3':
            third_uploaded.set()
        if Path(path).parent.name == 'r4':
            fourth_uploaded.set()
        return token

    def slow_first_update(*args):
        if args[2] == 'r1':
            assert third_uploaded.wait(5)
            assert not fourth_uploaded.wait(0.1), '更新端等待时上传超出3条上限'
        return update(*args)

    monkeypatch.setattr(fake, 'upload_attachment_image', upload_ahead)
    monkeypatch.setattr(fake, 'update_attachment_fields', slow_first_update)
    result = approve_publish(db, task, [r['record_id'] for r in fake.records])
    assert all(r['status'] == 'published' for r in result['records'])


def test_per_record_save_does_not_serialize_or_update_other_skus(setup, monkeypatch):
    from schemas.task import ProductDetailBatchRecord
    db, _ = setup
    task = create(db)
    state = service._load(db, task)
    before = db.get(ProductDetailBatchRecord, (task, 'r2')).payload_json
    encode = service.batch_store._json

    def encode_only_changed(value):
        assert value is not state['records'][1], '保存一条SKU仍然序列化了另一条'
        return encode(value)

    monkeypatch.setattr(service.batch_store, '_json', encode_only_changed)
    state['records'][0]['warnings'].append('changed')
    service._save(db, task, state, state['records'][0])
    assert db.get(ProductDetailBatchRecord, (task, 'r2')).payload_json == before
    assert service._load(db, task)['records'][0]['warnings'][-1] == 'changed'


def test_legacy_state_migrates_atomically_and_keeps_json_backup(setup):
    from schemas.task import ProductDetailBatchState, ProductDetailBatchRecord
    db, _ = setup
    task = create(db)
    state = service._load(db, task)
    state['records'][0]['attachment_write'] = {'uploads': {'hash': {'token': 'retained', 'pending': False}}}
    state['ordering_records'] = [{'sku': 'ordering-only', 'values': {'x': 'y'}}]
    path = service._root(task) / 'review.json'
    path.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    before = path.read_bytes()
    db.query(ProductDetailBatchRecord).filter_by(task_id=task).delete()
    db.query(ProductDetailBatchState).filter_by(task_id=task).delete()
    db.commit()
    assert service._load(db, task) == state
    assert path.read_bytes() == before
    state['records'][0]['status'] = 'publish_failed'
    service._save(db, task, state, state['records'][0])
    assert path.read_bytes() == before
    assert service._load(db, task)['records'][0]['attachment_write']['uploads']['hash']['token'] == 'retained'


def test_server_pagination_search_selection_and_image_auth_skip_full_batch_load(setup, monkeypatch):
    db, _ = setup
    task = create(db)
    state = service._load(db, task)
    first = state['records'][0]
    state['records'] = [{**copy.deepcopy(first), 'record_id': f'r{i}', 'sku': f'SKU{i:03}',
                         'status': 'blocked' if i == 30 else 'needs_review',
                         'issues': ['test issue'] if i == 30 else [],
                         'warnings': [],
                         'manifest': {'heavy': 'x' * 100_000}} for i in range(1, 153)]
    service._save(db, task, state)
    monkeypatch.setattr(service, '_load', lambda *_: pytest.fail('列表/图片授权仍加载整批'))
    page = service.public_review(db, task, page=2)
    assert page['total'] == page['filtered_total'] == 152 and len(page['records']) == 24
    assert all('manifest' not in row for row in page['records'])
    assert page['records'][0]['sku'] == 'SKU024'
    search = service.public_review(db, task, search='SKU030')
    assert search['filtered_total'] == 1 and search['records'][0]['status'] == 'blocked'
    selected = service.public_review(db, task, selection_only=True)
    assert len(selected['records']) == 152 and 'assets' not in selected['records'][0]
    assert service.public_review(db, task, status='abnormal')['filtered_total'] == 1
    assert service.image_file(db, task, first['generated']) == Path(first['generated']).resolve()


def test_select_interface_images_without_text_keeps_record_identity(setup):
    db, _ = setup
    task=create(db)
    state=service._load(db,task)
    template=state['records'][0]
    state['records']=[{**copy.deepcopy(template),'record_id':f'r{i}','sku':'same','status':'blocked',
        'values':{'技术参数.基本信息.名称':'设备'},
        'assets':[{'anchor':'技术参数.接口说明','title':'接口说明','decision':'keep'}]} for i in range(5)]
    state['records'][1]['values']['接口说明.光口.速率']='155M'
    state['records'][2]['status']='published'
    state['records'][3]['assets'][0]['decision']='exclude'
    state['records'][4]['values']['接口说明.光口.速率']='-'
    service._save(db,task,state)
    selected=service.public_review(db,task,status='interface_image_only',selection_only=True)
    assert [r['record_id'] for r in selected['records']]==['r0','r2','r4']
    assert all(r['sku']=='same' for r in selected['records'])
    record=copy.deepcopy(state['records'][0])
    record['values']['技术参数.接口说明.说明']='已有说明'
    assert not service._interface_image_only(record)


def test_table_lock_is_shared_across_batches_but_not_other_tables():
    first = {'base_token': 'base', 'table_id': 'one'}
    assert service._table_lock(first) is service._table_lock(dict(first))
    assert service._table_lock(first) is not service._table_lock({**first, 'table_id': 'two'})


def fill_chart_case(db, fake, task_id, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from schemas.task import Task, TaskConfigSnapshot
    from features.product_detail import fill_rerun_service as followup
    from features.parameter_extraction.source_originals import save_original
    for task, config in [('fill-root', {'fill_config': {'tables': [{'table_id': 'table', 'view_id': 'v1'}]}}),
                         ('fill-child', {'rerun_by_skus': {'source_task_id': 'fill-root', 'skus': ['100000000001']}})]:
        db.add(Task(id=task, name=task, status='pending' if task == 'fill-child' else 'completed', lark_url='https://example/base/base'))
        db.add(TaskConfigSnapshot(task_id=task, task_type='fill_parameters', config_json=json.dumps(config)))
    db.commit()
    monkeypatch.setattr(followup, 'preflight_fill_sku_rerun', lambda *_a, **_k: SimpleNamespace(
        can_create=True, items=[SimpleNamespace(record_id='r1', table_id='table')]))
    followup.register(db, task_id, 'fill-root', 'fill-child')
    row = service._load(db, task_id)['records'][0]
    markdown = tmp_path / 'latest.md'
    markdown.write_text('技术参数.基本信息.品牌:新品牌', encoding='utf-8')
    save_original({**row, 'base_token': 'base', 'table_id': 'table', 'fill_source_task_id': 'fill-root'}, row['original'], markdown=markdown)
    fake.records[0]['fields']['技术参数.基本信息.品牌'] = '新品牌'
    db.get(Task, 'fill-child').status = 'completed'
    snapshot = db.query(TaskConfigSnapshot).filter_by(task_id='fill-child').one()
    snapshot.summary_json = json.dumps({'latest_artifacts': {'updated': [{'table_id': 'table', 'record_id': 'r1'}], 'errors': {}}})
    db.commit()
    class Extractor:
        def __init__(self, **_):
            pass
        def extract(self, source, *_args, **_kwargs):
            return {'source_path': str(source), 'annotated_path': str(source), 'source_structure': {}, 'crops': []}
    monkeypatch.setattr(service, 'VisualAttachmentExtractor', Extractor)
    return followup


def test_fill_followup_refreshes_only_target_and_revokes_approval(setup, monkeypatch, tmp_path):
    db, fake = setup
    task = create(db)
    before = service._load(db, task)
    followup = fill_chart_case(db, fake, task, monkeypatch, tmp_path)
    followup.run_followup('fill-child')
    result = service._load(db, task)
    row = result['records'][0]
    assert row['values']['技术参数.基本信息.品牌'] == '新品牌'
    assert row['fill_source_task_id'] == 'fill-root' and row['image_source_mode'] == 'extract'
    assert row['revision'] == before['records'][0]['revision'] + 1 and row['approved_revision'] is None
    assert row['status'] == 'needs_review'
    assert result['records'][1] == before['records'][1]
    assert followup.followups(db, ['fill-child'])[0]['status'] == 'completed'
    assert not fake.attachment_updates and not fake.text_writes


def test_fill_followup_creates_new_chart_for_published_record(setup, monkeypatch, tmp_path):
    db, fake = setup
    task = create(db)
    before = approve_publish(db, task, ['r1'])['records']
    followup = fill_chart_case(db, fake, task, monkeypatch, tmp_path)
    followup.run_followup('fill-child')
    assert service._load(db, task)['records'] == before
    created = followup.followups(db, ['fill-child'])[0]['generated_task_ids']
    assert len(created) == 1 and created[0] != task
    child = service._load(db, created[0])
    assert child['source_task_id'] == task and len(child['records']) == 1
    assert child['records'][0]['values']['技术参数.基本信息.品牌'] == '新品牌'
    assert child['records'][0]['status'] == 'needs_review'
    assert len(fake.attachment_updates) == 1


def test_fill_followup_preserves_concurrent_manual_edits(setup, monkeypatch, tmp_path):
    db, fake = setup
    task = create(db)
    followup = fill_chart_case(db, fake, task, monkeypatch, tmp_path)
    state = service._load(db, task)
    state['records'][0]['revision'] += 1
    service._save(db, task, state)
    followup.run_followup('fill-child')
    assert service._load(db, task)['records'] == state['records']
    result = followup.followups(db, ['fill-child'])[0]
    assert result['status'] == 'error' and '已被修改' in result['error']


def test_chart_network_failure_does_not_turn_completed_fill_into_failed(setup, monkeypatch, tmp_path):
    from schemas.task import Task
    db, fake = setup
    task = create(db)
    followup = fill_chart_case(db, fake, task, monkeypatch, tmp_path)
    monkeypatch.setattr(service, 'read_source', lambda *_: (_ for _ in ()).throw(RuntimeError('飞书读取超时')))
    followup.run_followup('fill-child')
    assert db.get(Task, 'fill-child').status == 'completed'
    assert followup.followups(db, ['fill-child'])[0]['error'] == '飞书读取超时'
    assert not fake.text_writes and not fake.attachment_updates


def test_title_upgrade_refreshes_only_unchanged_automatic_crops():
    crop = {'crop_path': 'old.png', 'source_box': [0, 10, 800, 200], 'anchor_path': '技术参数.接口说明',
            'field_path': '技术参数.接口说明'}
    record = {'extracted': True, 'manifest': {'detections': [], 'crops': [crop]},
              'assets': [{'id': 'crop-1', 'origin': 'extracted', 'decision': 'keep', 'path': 'old.png',
                          'source_box': [0, 10, 800, 200], 'anchor': '技术参数.接口说明'}]}
    assert service._needs_title_refresh(record)
    manual = copy.deepcopy(record)
    manual['assets'][0]['manual'] = True
    assert not service._needs_title_refresh(manual)
    manual = copy.deepcopy(record)
    manual['assets'][0]['source_box'][1] += 1
    assert not service._needs_title_refresh(manual)
    manual = copy.deepcopy(record)
    manual['assets'][0]['anchor'] = '接口说明.接口说明'
    assert not service._needs_title_refresh(manual)
    manual = copy.deepcopy(record)
    manual['assets'][0]['decision'] = 'exclude'
    assert not service._needs_title_refresh(manual)
    record['manifest']['extraction_version'] = service.EXTRACTION_VERSION
    assert not service._needs_title_refresh(record)
    assert service._needs_title_refresh({'extracted': True, 'manifest': {'detections': [], 'crops': []}, 'assets': []})


def test_directory_sku_is_only_used_for_mapping_after_model_verification(setup):
    from datetime import datetime
    db, _ = setup
    db.add(service.DetailSkuParameter(sku='100008810888', position=1, source_path='产品规格信息.产品概述.产品型号',
        parameter_value='BY-32P2GE', source_task_id='old', source_completed_at=datetime.now()))
    db.commit()
    record = {'record_id': 'same-record', 'sku': '100009000000', 'product_model': 'BY-32P2GE',
              'image_path': r'\\server\images\100008810888', 'category': [], 'values': {'名称': '原值'}}
    service._resolve_mapping_identity(db, record)
    assert record['mapping_sku'] == '100008810888' and not record['identity_issue']
    assert record['sku'] == '100009000000' and record['record_id'] == 'same-record'
    assert record['values'] == {'名称': '原值'} and '仅用于本地映射' in record['identity_note']
    record['product_model'] = 'OTHER'
    service._resolve_mapping_identity(db, record)
    assert record['mapping_sku'] == record['sku'] and record['identity_issue']


def legacy_writeback(db, task_id):
    state = service._load(db, task_id)
    state['records'][0]['journal']['新参数图'] = {'old_tokens': None, 'uploads': {}, 'done': False}
    service._save(db, task_id, state)


def test_new_tasks_write_reviewed_original_and_generated_without_renaming_legacy_column(setup):
    db, fake = setup
    fake.seed("r1", "参数图", "legacy-r1")
    fake.seed("r2", "参数图", "legacy-r2")
    previous = copy.deepcopy(fake.records)
    field_id = next(field["id"] for field in fake.schemas if field["name"] == "参数图")
    views = copy.deepcopy(fake.views)
    task = create(db, all_records=False, record_ids=["r1"])
    state = approve_publish(db, task, ["r1"])
    record = state["records"][0]
    assert record["status"] == "published" and state["output_layout_version"] == 2
    fields = fake.records[0]["fields"]
    assert fake.remote[fields["原参数图"][0]["file_token"]] == Path(record["original"]).read_bytes()
    assert fake.remote[fields["新参数图"][0]["file_token"]] == Path(record["generated"]).read_bytes()
    assert fields["原参数图"] != fields["新参数图"]
    assert fields["参数图"] == previous[0]["fields"]["参数图"]
    assert fake.records[1] == previous[1]
    assert next(field["id"] for field in fake.schemas if field["name"] == "参数图") == field_id
    for view, before in views.items():
        assert fake.views[view] == [*before, "原参数图", "新参数图"]
    assert service.public_review(db, task)["output_fields"] == ["原参数图", "新参数图"]


@pytest.mark.parametrize("serial", [False, True])
def test_old_task_without_output_version_keeps_original_writeback_contract(setup, serial):
    db, fake = setup
    fake.seed("r1", "参数图", "old-chart")
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state.pop("output_layout_version")
    if serial:
        state["records"][0]["journal"]["参数图"] = {"old_tokens": None, "uploads": {}, "done": False}
    service._save(db, task, state)
    result = approve_publish(db, task, ["r1"])
    assert result["records"][0]["status"] == "published"
    assert not {"原参数图", "新参数图"} & set(fake.creates)
    assert set(fake.records[0]["fields"]) & {"原参数图", "新参数图"} == set()
    assert fake.records[0]["fields"]["参数图"][0]["file_token"] != "old-chart"
    assert service.public_review(db, task)["output_fields"] == ["参数图"]


@pytest.mark.parametrize("column", ["原参数图", "新参数图"])
def test_pair_output_change_after_review_is_rejected(setup, column):
    db, fake = setup
    fake.seed("r1", column, "before")
    task = create(db, all_records=False, record_ids=["r1"])
    fake.records[0]["fields"][column] = [{"file_token": "external-edit"}]
    result = approve_publish(db, task, ["r1"])
    assert result["records"][0]["status"] == "blocked" and not fake.uploads
    assert column in result["records"][0]["issues"][0]


def test_pair_columns_never_become_input_attachments_or_change_input_signature(setup):
    db, fake = setup
    signature = service.input_signature(fake.records[0]["fields"], fake.schemas)
    fake.seed("r1", "原参数图", "original")
    fake.seed("r1", "新参数图", "generated")
    assert service.input_signature(fake.records[0]["fields"], fake.schemas) == signature
    task = create(db, all_records=False, record_ids=["r1"])
    record = service._load(db, task)["records"][0]
    assert record["input_attachments"] == {} and record["assets"] == []
    assert record["output_before"] == {"原参数图": ["original"], "新参数图": ["generated"]}


def test_old_task_rerun_creates_new_layout_without_migrating_source_task(setup):
    db, _ = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state.pop("output_layout_version")
    service._save(db, task, state)
    before = copy.deepcopy(service._load(db, task))
    preview = service.preflight_rerun(db, task, before["records"][0]["sku"], "existing")
    child = service.create_rerun(db, task, preview["sku"], "existing", preview["signature"])
    assert service._load(db, child.id)["output_layout_version"] == 2
    assert service._load(db, task) == before


def test_reviewed_original_changed_before_publish_requires_review_again(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    record = service._load(db, task)["records"][0]
    service.review_action(db, task, ["r1"], "approve", {"r1": record["revision"]})
    Path(record["original"]).write_bytes(png("black"))
    service.reserve(db, task, "publish", ["r1"], {"r1": record["revision"]})
    service.run_operation(task)
    result = service._load(db, task)["records"][0]
    assert result["status"] == "blocked" and "图片已变化" in result["issues"][0]
    assert not fake.uploads and not fake.creates


def test_two_modes_scope_and_no_silent_empty_selection(setup):
    db, fake = setup
    assert service.inspect_source({"lark_url": "x", "table_id": "table", "record_scope": "table"})["record_count"] == 2
    assert service.inspect_source({"lark_url": "x", "table_id": "table", "record_scope": "view", "view_id": "v2"})["record_count"] == 1
    with pytest.raises(ValueError, match="没有可处理"):
        create(db, all_records=False, record_ids=[])
    db.rollback()
    task = create(db, all_records=False, record_ids=["r1"])
    assert len(service.public_review(db, task)["records"]) == 1
    assert not fake.creates and not fake.uploads


def test_reference_columns_allow_different_suggestions_blanks_and_dashes(setup):
    db, fake = setup
    values = {
        "接口说明.线路.接线方式": ("参考:接线柱接线", "参考:接线柱接线"),
        "接口说明.线路.类型": ("参考:接线柱", "光纤"),
        "接口说明.线路.端子": ("参考:端子A", "参考:端子B"),
        "接口说明.线路.线缆": ("参考:单线", ""),
        "接口说明.线路.接口": (" 参考：FC ", " - "),
        "接口说明.线路.长度": ("", "-"),
    }
    for name, (first, second) in values.items():
        fake.schemas.append({"name": name, "type": "text"})
        fake.records[0]["fields"][name] = first
        fake.records[1]["fields"][name] = second
    task = create(db, record_scope="view", view_id="v2")
    state = service._load(db, task)
    record = state["records"][0]
    kept = "接口说明.线路.类型"
    expected = {name: first.strip() for name, (first, _) in values.items() if name != kept and first.strip()}
    assert record["reference_values"] == expected
    # The raw snapshot remains available for writeback validation.
    service._validate_inputs(state, record, fake.records[0]["fields"], fake.schemas)
    rendered, _, _ = service._batch_render_input(record, {})
    assert not expected.keys() & rendered.values.keys()
    assert rendered.values[kept] == values[kept][0]

    record.pop("reference_values")
    service._save(db, task, state)
    service.reserve(db, task, "prepare", ["r1"], {"r1": record["revision"]})
    assert service._load(db, task)["records"][0]["reference_values"] == expected


@pytest.mark.parametrize("operation", ["prepare", "reextract"])
def test_regeneration_reads_selected_values_in_one_batch(setup, monkeypatch, operation):
    db, fake = setup
    task = create(db)
    state = service._load(db, task)
    if operation == "reextract":
        state["request"]["image_source_mode"] = "extract"
        service._save(db, task, state)
    field = "技术参数.基本信息.品牌"
    added = "技术参数.基本信息.型号"
    fake.schemas.append({"name": added, "type": "text"})
    for index, raw in enumerate(fake.records):
        raw["fields"][field] = f"新品牌{index}"
        raw["fields"][added] = f"新型号{index}"
    calls = []
    list_records = fake.list_records
    def counted(*args, **kwargs):
        calls.append(1)
        return list_records(*args, **kwargs)
    monkeypatch.setattr(fake, "list_records", counted)
    service.reserve(db, task, operation, ["r1", "r2"], {r["record_id"]: r["revision"] for r in state["records"]})
    updated = service._load(db, task)
    assert len(calls) == 1
    for index, record in enumerate(updated["records"]):
        assert record["values"][field] == f"新品牌{index}"
        assert record["values"][added] == f"新型号{index}"
        service._validate_inputs(updated, record, fake.records[index]["fields"], fake.schemas)


def test_regeneration_missing_remote_record_does_not_reserve_any(setup):
    db, fake = setup
    task = create(db)
    before = service._load(db, task)
    fake.records.pop()
    with pytest.raises(ValueError, match="飞书记录不存在或已删除"):
        service.reserve(db, task, "prepare", ["r1", "r2"],
                        {r["record_id"]: r["revision"] for r in before["records"]})
    after = service._load(db, task)
    assert after["operation"] is None
    assert [(r["revision"], r["values"]) for r in after["records"]] == [
        (r["revision"], r["values"]) for r in before["records"]]


def test_regeneration_filters_current_view_colors_without_changing_source_values(setup):
    db, fake = setup
    surge = "技术参数.环境适应性.防雷等级"
    brand = "技术参数.基本信息.品牌"
    fake.schemas.append({"name": surge, "id": "surge", "type": "text"})
    fake.records[0]["fields"][surge] = "6KV"
    task = create(db, all_records=False, record_ids=["r1"])
    record = service._load(db, task)["records"][0]
    assert service._batch_render_input(record, {})[0].values[surge] == "6KV"

    fake.colored_fields = {"v1": ["surge", "f0"], "v2": ["f1"]}
    service.reserve(db, task, "prepare", ["r1"], {"r1": record["revision"]})
    service.run_operation(task)
    record = service._load(db, task)["records"][0]
    assert record["values"][surge] == "6KV"
    assert record["colored_paths"] == [surge]
    rendered, _, _ = service._batch_render_input(record, {})
    assert surge not in rendered.values and rendered.values[brand] == "BOYANG"


@pytest.mark.parametrize("published", [False, True])
def test_height_and_image_edits_queue_behind_generation_in_order(setup, monkeypatch, published):
    db, fake = setup
    third = copy.deepcopy(fake.records[1])
    third["record_id"] = "r3"
    third["fields"]["商品编号"] = "100000000003"
    fake.records.append(third)
    task = create(db)
    if published:
        approve_publish(db, task, ["r2", "r3"])
        new_column = "技术参数.基本信息.序列号"
        fake.schemas.append({"name": new_column, "id": "serial", "type": "text"})
        fake.records[1]["fields"][new_column] = "SN-002"
    published_fields = copy.deepcopy([row["fields"] for row in fake.records[1:]])
    state = service._load(db, task)
    before = {row["record_id"]: row for row in state["records"]}
    before["r3"]["assets"] = [{"id": "main-png", "origin": "extracted", "source_kind": "main_png",
                               "anchor": "技术参数", "decision": "keep", "path": before["r3"]["original"],
                               "reference_height": 100, "reference_shape_mismatch": True}]
    service._save(db, task, state)
    service.reserve(db, task, "prepare", ["r1"], {"r1": before["r1"]["revision"]})
    render = service._render
    rendered = []
    monkeypatch.setattr(service.PageRenderer, "html", lambda *_: SimpleNamespace(html="preview"))

    def render_with_queue(row, *args, **kwargs):
        rendered.append(row["record_id"])
        if row["record_id"] == "r1":
            assert service.preview_main_png_height(db, task, "r3", before["r3"]["revision"])["max_height"] == 100
            assert service.save_main_png_height(db, task, "r3", before["r3"]["revision"], 50) is True
            assert service.edit_record(db, task, "r2", {"revision": before["r2"]["revision"]}) is True
            with pytest.raises(ValueError, match="正在处理"):
                service.save_main_png_height(db, task, "r3", before["r3"]["revision"] + 1, 60)
            pending = service._load(db, task)
            assert pending["operation_ids"] == ["r1"]
            assert all(item["status"] == "preparing" for item in pending["records"])
        return render(row, *args, **kwargs)

    monkeypatch.setattr(service, "_render", render_with_queue)
    service.run_operation(task)
    after = service._load(db, task)
    assert rendered == ["r1", "r3", "r2"], [row["issues"] for row in after["records"]]
    assert after["operation"] is None
    assert all(row["status"] == "needs_review" and row["revision"] == before[row["record_id"]]["revision"] + 1
               and "queued_image_edit_at" not in row for row in after["records"])
    rendered_height = next(row for row in after["records"] if row["record_id"] == "r3")
    assert "height-review-" in rendered_height["generated"]
    assert rendered_height["assets"][0]["display_height"] == 50
    if published:
        assert new_column in after["columns"]
        assert all(row["last_published_revision"] == before[row["record_id"]]["revision"]
                   for row in after["records"] if row["record_id"] in {"r2", "r3"})
        assert [row["fields"] for row in fake.records[1:]] == published_fields


def test_review_remains_readable_before_and_during_preparation(setup):
    db, fake = setup
    task = service.create_task(db, {"lark_url": "https://example/base/base", "table_id": "table",
        "image_source_mode": "existing", "record_scope": "table", "sku_field": "商品编号", "all_records": True})
    review = service.public_review(db, task.id)
    assert review["counts"] == {"preparing": 2}
    assert all(r["field_differences"] == [] for r in review["records"])
    state = service._load(db, task.id)
    service._prepare(db, state, state["records"][0])
    service._save(db, task.id, state)
    review = service.public_review(db, task.id)
    assert review["counts"] == {"needs_review": 1, "preparing": 1}
    assert all(r["field_differences"] == [] for r in review["records"])
    assert review["records"][0]["generated"] and not review["records"][1]["generated"]
    assert not fake.creates and not fake.uploads


def test_original_visible_before_attachment_download_and_render_failure(setup, monkeypatch):
    db, fake = setup
    fake.seed('r1', '图片｜技术参数.基本信息')
    task = service.create_task(db, {'lark_url': 'x', 'table_id': 'table', 'image_source_mode': 'existing',
                                  'all_records': False, 'record_ids': ['r1']})
    download = fake.download_record_attachments

    def checked_download(*args):
        record = service.public_review(db, task.id)['records'][0]
        assert record['status'] == 'preparing' and Path(record['original']).is_file()
        assert service.image_file(db, task.id, record['original']).is_file()
        assert not record['generated']
        return download(*args)

    def failed_render(*_, **_options):
        record = service.public_review(db, task.id)['records'][0]
        assert len(record['assets']) == 1
        raise RuntimeError('模拟生成失败')

    monkeypatch.setattr(fake, 'download_record_attachments', checked_download)
    monkeypatch.setattr(service, '_render', failed_render)
    service.run_operation(task.id)
    record = service.public_review(db, task.id)['records'][0]
    assert record['status'] == 'prepare_failed' and Path(record['original']).is_file()
    assert not fake.creates and not fake.uploads


def test_crops_visible_before_render_and_reused_after_failure(setup, monkeypatch, tmp_path):
    db, fake = setup
    task = service.create_task(db, {'lark_url': 'x', 'table_id': 'table', 'image_source_mode': 'extract',
                                  'all_records': False, 'record_ids': ['r1']})
    calls = []
    annotated = tmp_path / 'annotated.png'
    annotated.write_bytes(png())

    class Extractor:
        def extract(self, *_args, **_kwargs):
            calls.append(True)
            return {'annotated_path': str(annotated), 'source_structure': {}, 'crops': [{
                'crop_path': str(annotated), 'anchor_path': '技术参数.基本信息',
                'start_text': '基本信息', 'score': 1, 'source_box': [0, 0, 80, 100]}]}

    def failed_render(*_, **_options):
        record = service.public_review(db, task.id)['records'][0]
        assert record['status'] == 'preparing' and record['annotated'] == str(annotated)
        assert record['crop_count'] == 1
        assert service.image_file(db, task.id, record['assets'][0]['path']).is_file()
        raise RuntimeError('模拟生成失败')

    monkeypatch.setattr(service, 'VisualAttachmentExtractor', lambda **_: Extractor())
    monkeypatch.setattr(service, '_render', failed_render)
    service.run_operation(task.id)
    record = service.public_review(db, task.id)['records'][0]
    assert record['status'] == 'prepare_failed' and record['crop_count'] == 1
    service.reserve(db, task.id, 'prepare', ['r1'], {'r1': record['revision']})
    service.run_operation(task.id)
    assert len(calls) == 1
    assert not fake.creates and not fake.uploads


def test_batch_order_uses_one_shared_order_for_all_records(setup, monkeypatch):
    db, _fake = setup
    state = {
        "base_token": "base", "table_id": "table", "columns": ["技术参数.基本信息.名称"],
        "records": [
            {"record_id": "r1", "sku": "SKU-1", "category": ["综合光端机", "PCM"],
             "values": {"技术参数.基本信息.名称": "设备1"}, "field_decisions": {}},
            {"record_id": "r2", "sku": "SKU-2", "category": ["综合光端机", "PCM"],
             "values": {"技术参数.基本信息.名称": "设备2"}, "field_decisions": {}},
        ],
    }
    calls = []

    def shared_order(_db, records, *_args):
        calls.append([record["record_id"] for record in records])
        for record in records:
            record["ordered_paths"] = ["技术参数.基本信息.名称"]

    monkeypatch.setattr(service.detail, "global_field_order", lambda _db: {"selected_paths": []})
    monkeypatch.setattr(service.detail, "_generation_order", shared_order)
    monkeypatch.setattr("features.parameter_extraction.source_originals.find_original_markdown", lambda _record: None)

    _markdown_by_record, order_by_record = service._batch_order(db, state)

    assert calls == [["r1", "r2"]]
    assert order_by_record == {"r1": ["技术参数.基本信息.名称"], "r2": ["技术参数.基本信息.名称"]}


def test_batch_order_uses_selected_view_for_fields_without_other_order(setup, monkeypatch):
    db, fake = setup
    paths = ['技术参数.NTP.协议', '技术参数.NTP.精度', '技术参数.PTP.协议', '技术参数.10MHz.电平']
    fake.views['v1'] = ['商品编号', *paths]
    state = {'base_token': 'base', 'table_id': 'table', 'color_view_id': 'v1', 'columns': list(reversed(paths)),
             'records': [{'record_id': 'r1', 'sku': 'SKU-1', 'category': ['大类', '小类'],
                          'values': dict.fromkeys(reversed(paths), '有值'), 'field_decisions': {}}]}
    monkeypatch.setattr(service.detail, 'global_field_order', lambda _db: {'selected_paths': []})
    monkeypatch.setattr('features.parameter_extraction.source_originals.find_original_markdown', lambda _record: None)
    assert service._batch_order(db, state)[1]['r1'] == paths


def test_order_keeps_catalog_heading_evidence_for_manual_only_crops(monkeypatch):
    structure = {"技术参数.技术参数": False}
    record = {"record_id": "r1", "sku": "SKU", "values": {}, "field_decisions": {},
              "manifest": {"crops": [{"anchor_path": "技术参数"}], "annotated_path": "manual.png"}}

    def generation_order(_db, records, *_args):
        records[0]["source_structure"] = structure
        return []

    monkeypatch.setattr(service.detail, "global_field_order", lambda _db: {"selected_paths": []})
    monkeypatch.setattr(service.detail, "_generation_order", generation_order)
    service._order(SimpleNamespace(info={}), record, [])
    assert record["source_structure"] == structure


def test_uncovered_detected_image_blocks_batch_approval(setup):
    db, fake = setup
    task = create(db)
    state = service._load(db, task)
    record = state["records"][0]
    record["manifest"] = {"uncovered_images": [{"image_box_index": 1}]}
    service._save(db, task, state)
    with pytest.raises(ValueError, match="仍有待处理"):
        service.review_action(db, task, [record["record_id"]], "approve", {record["record_id"]: record["revision"]})
    assert not fake.creates and not fake.uploads


def test_existing_mode_never_extracts_or_writes_input_images(setup, monkeypatch):
    db, fake = setup
    name = "图片｜技术参数.基本信息"
    fake.seed("r1", name)
    old = copy.deepcopy(fake.records[0]["fields"][name])
    views = copy.deepcopy(fake.views)
    monkeypatch.setattr(service, "VisualAttachmentExtractor", lambda **_: pytest.fail("已有附件模式不能提取图片"))
    task = create(db, all_records=False, record_ids=["r1"])
    assert service.public_review(db, task)["records"][0]["image_count"] == 1
    state = approve_publish(db, task, ["r1"])
    assert state["records"][0]["status"] == "published"
    assert fake.records[0]["fields"][name] == old
    assert name not in fake.creates and all(n != name for _, n, _ in fake.uploads)
    assert fake.creates == [*[f"参数图_第{i}页" for i in range(1, 8)], "原参数图", "新参数图"]
    assert not any(service.page_number(n) for n in fake.views["v1"])
    for key, before in views.items():
        assert fake.views[key][:len(before)] == before
    assert fake.records[0]["fields"]["审核状态"] == "待审核"
    assert fake.records[1]["fields"]["审核状态"] == "待审核"


def test_missing_original_and_unknown_attachment_must_be_resolved(setup, monkeypatch):
    db, fake = setup
    fake.seed("r1", "产品素材")
    monkeypatch.setattr(service, "_cached_original", lambda *_: None)
    task = create(db, all_records=False, record_ids=["r1"])
    record = service.public_review(db, task)["records"][0]
    assert record["generated"] and record["status"] == "blocked"
    assert "缺少原拼接图" in " ".join(record["issues"])
    with pytest.raises(ValueError, match="待处理"):
        service.review_action(db, task, ["r1"], "approve", {"r1": record["revision"]})
    assert not fake.creates
    assert service.attach_originals(db, task, [("100000000001.png", png())])
    service.run_operation(task)
    record = service._load(db, task)["records"][0]
    assert record["original"] and record["status"] == "blocked"
    service.reserve(db, task, "prepare", ["r1"], {"r1": record["revision"]})
    service.run_operation(task, {"images": [{"id": record["assets"][0]["id"], "anchor": "技术参数.基本信息", "decision": "keep"}]})
    assert service.public_review(db, task)["records"][0]["status"] == "needs_review"


def test_partial_publish_stale_review_and_changed_values(setup):
    db, fake = setup
    task = create(db)
    with pytest.raises(ValueError, match="版本"):
        service.review_action(db, task, ["r1"], "approve", {"r1": 999})
    fake.records[1]["fields"]["技术参数.基本信息.品牌"] = "changed"
    state = approve_publish(db, task, ["r1", "r2"])
    assert [r["status"] for r in state["records"]] == ["published", "blocked"]
    assert state["records"][1]["issues"] == ["飞书参数值已变化：技术参数.基本信息.品牌"]
    assert all(rid == "r1" for rid, _, _ in fake.uploads)
    assert all(f"参数图_第{i}页" in fake.views["v1"] for i in range(1,8))


def test_empty_new_parameter_column_does_not_invalidate_existing_review(setup):
    db, fake = setup
    task = create(db)
    name = "接口说明.开关量接口参数.信号类型"
    fake.create_fields("base", "table", [{"name": name, "type": "text"}])
    fake.records[0]["fields"]["审核状态"] = "已审核"
    fake.records[1]["fields"][name] = "干接点"
    state = approve_publish(db, task, ["r1", "r2"])
    assert [r["status"] for r in state["records"]] == ["published", "blocked"]
    assert state["records"][1]["issues"] == [f"飞书参数值已变化：{name}"]
    assert fake.records[0]["fields"]["审核状态"] == "已审核"
    assert not fake.records[0]["fields"].get(name)


@pytest.mark.parametrize(("field", "reason"), [
    ("主图详情图片路径", "飞书商品信息已变化：主图详情图片路径"),
    ("图片｜技术参数", "飞书输入附件已变化：图片｜技术参数"),
    ("新参数图", "飞书已有生成结果已变化：新参数图"),
])
def test_writeback_identifies_changed_path_or_attachment(setup, field, reason):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    if field == "主图详情图片路径":
        fake.records[0]["fields"][field] = "new location"
    else:
        fake.seed("r1", field)
    row = approve_publish(db, task, ["r1"])["records"][0]
    assert row["status"] == "blocked"
    assert row["issues"] == [reason]
    assert not fake.uploads


def test_more_than_seven_pages_and_clearing_obsolete_pages_checks_whole_table(setup):
    db, fake = setup
    fake.seed("r1", "参数图_第9页", "old9")
    fake.seed("r2", "参数图_第7页", "outside7")
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["records"][0]["test_pages"] = 9
    service._save(db, task, state)
    service.reserve(db, task, "prepare", ["r1"], {"r1":1})
    service.run_operation(task)
    first = approve_publish(db, task, ["r1"])
    assert first["records"][0]["status"] == "published"
    assert "参数图_第8页" in fake.creates
    assert fake.views["v1"][-11:] == ["原参数图", "新参数图", *[f"参数图_第{i}页" for i in range(1,10)]]
    task2 = create(db, all_records=False, record_ids=["r1"])
    result = approve_publish(db, task2, ["r1"])
    assert result["records"][0]["status"] == "published"
    for name, value in fake.records[0]["fields"].items():
        if service.page_number(name):
            assert not value
    assert fake.records[1]["fields"]["参数图_第7页"][0]["file_token"] == "outside7"
    assert fake.views["v1"][-3:] == ["原参数图", "新参数图", "参数图_第7页"]


@pytest.mark.parametrize("failure", ["fail_upload_after", "fail_remove_after"])
def test_publish_retry_does_not_duplicate_uploaded_file(setup, failure):
    db, fake = setup
    fake.seed("r1", "新参数图", "old-chart")
    task = create(db, all_records=False, record_ids=["r1"])
    legacy_writeback(db, task)
    setattr(fake, failure, True)
    first = approve_publish(db, task, ["r1"])
    assert first["records"][0]["status"] == "publish_failed"
    service.reserve(db, task, "publish", ["r1"], {"r1": first["records"][0]["revision"]})
    service.run_operation(task)
    assert service._load(db, task)["records"][0]["status"] == "published"
    assert len(fake.uploads) == 2
    assert len(fake.records[0]["fields"]["新参数图"]) == 1
    assert fake.records[0]["fields"]["新参数图"][0]["file_token"] != "old-chart"


def test_wrong_output_field_type_and_modified_local_image_do_not_write(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    fake.schemas.append({"name":"新参数图","id":"wrong","type":"text"})
    state = approve_publish(db, task, ["r1"])
    assert state["error"] and not fake.creates and not fake.uploads
    fake.schemas.pop()
    record = state["records"][0]
    Path(record["generated"]).write_bytes(png("black"))
    service.reserve(db, task, "publish", ["r1"], {"r1":record["revision"]})
    service.run_operation(task)
    assert service._load(db, task)["records"][0]["status"] == "blocked"
    assert not fake.uploads


def test_extracted_conflicts_and_edits_invalidate_approval():
    record = {"field_decisions":{},"assets":[
        {"id":"old","origin":"existing","field_name":"技术参数.基本信息","anchor":"技术参数.基本信息","decision":"keep"},
        {"id":"new","origin":"extracted","anchor":"技术参数.基本信息","decision":"pending"}]}
    options = ["技术参数.基本信息"]
    service._apply_edit(record, {"images":[{"id":"new","anchor":options[0],"decision":"use_existing"}]}, options)
    assert record["assets"][1]["decision"] == "exclude"
    service._apply_edit(record, {"images":[{"id":"new","anchor":options[0],"decision":"replace"}]}, options)
    assert record["assets"][0]["decision"] == "exclude"
    assert record["assets"][1]["replace_field"] == options[0]
    with pytest.raises(ValueError, match="目标"):
        service._apply_edit(record, {"images":[{"id":"new","anchor":"不存在","decision":"keep"}]}, options)


def test_file_access_cannot_read_arbitrary_server_files(setup, tmp_path):
    db, _ = setup
    task = create(db)
    outside = tmp_path / "other.png"
    outside.write_bytes(png())
    with pytest.raises(ValueError, match="不属于"):
        service.image_file(db, task, str(outside))
    record = service._load(db, task)["records"][0]
    assert service.image_file(db, task, record["generated"]).is_file()


def test_file_access_keeps_rebound_original_and_rejects_unreferenced_file(setup):
    db, _ = setup
    task = create(db)
    state = service._load(db, task)
    old_dir = service._root(task) / 'old-record-id'
    old_dir.mkdir(parents=True, exist_ok=True)
    original = old_dir / 'original.png'
    original.write_bytes(png())
    other = old_dir / 'other.png'
    other.write_bytes(png())
    state['records'][0]['original'] = str(original)
    service._save(db, task, state)
    assert service.image_file(db, task, str(original)) == original.resolve()
    with pytest.raises(ValueError, match='不属于'):
        service.image_file(db, task, str(other))


def test_picture_upload_response_loss_recovers_and_partial_write_cannot_regenerate(setup):
    db, fake = setup
    name = "图片｜技术参数.基本信息"
    fake.seed("r1", name)
    task = create(db, all_records=False, record_ids=["r1"])
    legacy_writeback(db, task)
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    service._save(db, task, state)
    state = service._load(db, task)
    record = state["records"][0]
    # 准备真实裁图决策，隔离提取模型，只测写回恢复。
    record.update(status="needs_review", issues=[], extracted=True)
    record["assets"][0]["decision"] = "exclude"
    record["assets"].append({"id":"new", "origin":"extracted", "decision":"keep", "anchor":"技术参数.基本信息",
        "path":record["generated"], "replace_field":name})
    service._save(db, task, state)
    upload = fake.upload_record_attachments
    def fail_picture(*args):
        if args[3] == name:
            fake.fail_upload_after = True
        upload(*args)
    fake.upload_record_attachments = fail_picture
    first = approve_publish(db, task, ["r1"])
    assert first["records"][0]["status"] == "publish_failed"
    with pytest.raises(ValueError, match="写回进度"):
        service.reserve(db, task, "prepare", ["r1"], {"r1":1})
    fake.upload_record_attachments = upload
    service.reserve(db, task, "publish", ["r1"], {"r1":1})
    service.run_operation(task)
    assert service._load(db, task)["records"][0]["status"] == "published"
    assert len([n for _, n, _ in fake.uploads if n == name]) == 1
    assert len(fake.records[0]["fields"][name]) == 1


def test_new_image_columns_follow_generation_order_parent_first(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    record = state["records"][0]
    record["assets"] = [{"id":str(i), "origin":"extracted", "decision":"keep", "anchor":p, "path":record["generated"]}
        for i,p in enumerate(["技术参数.基本信息.品牌", "技术参数", "技术参数.基本信息"])]
    service._save(db, task, state)
    result = approve_publish(db, task, ["r1"])
    assert result["records"][0]["status"] == "published"
    assert fake.views["v1"][-3:] == ["图片｜技术参数", "图片｜技术参数.基本信息", "图片｜技术参数.基本信息.品牌"]


def test_batch_http_create_review_and_stale_approval(setup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.product_detail import router
    from database import get_db
    db, fake = setup
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as browser:
        response = browser.post('/api/product-detail/batch/tasks', json={"lark_url":"x", "table_id":"table",
            "image_source_mode":"existing", "all_records":False, "record_ids":["r1"]})
        assert response.status_code == 200, response.text
        task_id = response.json()["id"]
        data = browser.get(f'/api/product-detail/batch/tasks/{task_id}').json()
        assert data['records'][0]['status'] == 'needs_review'
        assert not fake.creates and not fake.uploads
        response = browser.post(f'/api/product-detail/batch/tasks/{task_id}/actions', json={"action":"approve",
            "record_ids":["r1"],"revisions":{"r1":999}})
        assert response.status_code == 409
        response = browser.get(f'/api/product-detail/batch/tasks/{task_id}/file', params={"path":data['records'][0]['generated']})
        assert response.status_code == 200 and response.headers['content-type'].startswith('image/')


def test_batch_http_review_returns_progress_before_worker_starts(setup, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.product_detail import router
    from database import get_db
    db, fake = setup
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setattr(service, "run_operation", lambda *_: None)
    with TestClient(app) as browser:
        response = browser.post('/api/product-detail/batch/tasks', json={"lark_url": "x", "table_id": "table",
            "image_source_mode": "existing", "all_records": True})
        assert response.status_code == 200
        result = browser.get('/api/product-detail/batch/tasks/' + response.json()['id'])
        assert result.status_code == 200
        assert result.json()['counts'] == {'preparing': 2}
        assert all(row['field_differences'] == [] for row in result.json()['records'])
    assert not fake.creates and not fake.uploads


def test_restart_releases_busy_state_and_invalidates_regeneration_approval(setup):
    db, _ = setup
    task = create(db)
    service.review_action(db, task, ["r1"], "approve", {"r1":1})
    service.reserve(db, task, "prepare", ["r1"], {"r1":1})
    service.interrupt_operation(db, task)
    state = service._load(db, task)
    assert state['operation'] is None
    record = state['records'][0]
    assert record['status'] == 'prepare_failed' and record['approved_revision'] is None
    assert state['records'][1]['status'] == 'needs_review'
    service.reserve(db, task, 'prepare', ['r1'], {'r1':record['revision']})
    service.run_operation(task)
    assert service._load(db, task)['records'][0]['status'] == 'needs_review'


def test_non_image_attachment_can_be_explicitly_excluded(setup):
    db, fake = setup
    fake.seed('r1', '图片｜技术参数')
    fake.remote['old'] = b'not an image'
    task = create(db, all_records=False, record_ids=['r1'])
    record = service._load(db, task)['records'][0]
    assert record['status'] == 'blocked' and record['assets'][0]['image_error']
    assert record['generated'] and '无可用图片' in ' '.join(record['warnings'])
    service.reserve(db, task, 'prepare', ['r1'], {'r1':record['revision']})
    service.run_operation(task, {'images':[{'id':record['assets'][0]['id'], 'decision':'exclude'}]})
    assert service._load(db, task)['records'][0]['status'] == 'needs_review'
    assert not fake.uploads and not fake.removals


def test_partial_field_creation_and_failed_view_update_are_retryable(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=['r1'])
    create_fields = fake.create_fields
    def create_then_fail(base, table, fields):
        create_fields(base, table, fields[:2])
        raise RuntimeError('建列响应中断')
    fake.create_fields = create_then_fail
    first = approve_publish(db, task, ['r1'])
    assert first['records'][0]['status'] == 'publish_failed'
    fake.create_fields = create_fields
    update_view = fake.set_view_visible_fields
    fake.set_view_visible_fields = lambda *_: (_ for _ in ()).throw(RuntimeError('视图更新失败'))
    service.reserve(db, task, 'publish', ['r1'], {'r1':1})
    service.run_operation(task)
    state = service._load(db, task)
    assert state['records'][0]['status'] == 'published' and state['error']
    assert len(fake.creates) == len(set(fake.creates)) == 9
    uploads = len(fake.uploads)
    fake.set_view_visible_fields = update_view
    service.reserve(db, task, 'sync_views', [], {})
    service.run_operation(task)
    assert not service._load(db, task)['error'] and len(fake.uploads) == uploads
    assert fake.views['v1'][-1] == '新参数图'


def test_writeback_waits_until_created_fields_are_visible(setup, monkeypatch):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    create_fields = fake.create_fields
    monkeypatch.setattr(fake, "create_fields", lambda *_: [])
    row = approve_publish(db, task, ["r1"])["records"][0]
    assert row["status"] == "publish_failed" and "建列后未读到字段" in row["issues"][0]
    assert not fake.uploads and not fake.attachment_updates

    monkeypatch.setattr(fake, "create_fields", create_fields)
    service.reserve(db, task, "publish", ["r1"], {"r1": row["revision"]})
    service.run_operation(task)
    assert service._load(db, task)["records"][0]["status"] == "published"


def test_manual_field_mapping_applies_to_picture_structure_without_changing_global_rules(monkeypatch):
    mappings = [{'source_path':'旧.二级.品牌', 'target_path':'技术参数.基本信息.品牌', 'source_position':'1'},
        {'source_path':'旧.二级.删除项', 'target_path':'技术参数.基本信息.删除项'}]
    before = copy.deepcopy(mappings)
    monkeypatch.setattr(service, 'sku_mapping_records', lambda *_: mappings)
    record = {'sku':'1','category':[], 'field_differences':[
        {'kind':'field','status':'mapped','source_path':'旧.二级.品牌','target_path':'技术参数.物理特性.品牌'},
        {'kind':'field','status':'excluded','source_path':'旧.二级.删除项','target_path':''}]}
    assert service._record_mappings(None, record) == [{'source_path':'旧.二级.品牌',
        'target_path':'技术参数.物理特性.品牌','source_position':'1'}]
    assert mappings == before


def test_image_coverage_does_not_delete_category_mapping(monkeypatch):
    mappings = [{"source_path": "旧.二级.备注", "target_path": "技术参数.基本信息.注"}]
    monkeypatch.setattr(service, "sku_mapping_records", lambda *_: mappings)
    record = {"sku": "1", "category": [], "field_differences": [
        {"kind": "field", "status": "image_covered", "source_path": "旧.二级.备注", "target_path": None}]}
    assert service._record_mappings(None, record) == mappings


@pytest.mark.parametrize("shown", [True, False])
def test_render_only_accepts_historical_coverage_from_visible_kept_images(tmp_path, monkeypatch, shown):
    from types import SimpleNamespace
    from features.product_detail import image_note_service
    from components.pipeline_models import OcrLine
    image = tmp_path / "image.png"
    image.write_bytes(png())
    monkeypatch.setattr(image_note_service, "_image_lines", lambda *_: (OcrLine("接线方式：螺纹紧固", (0, 0, 80, 20), .99),))

    class Session:
        def __enter__(self):return self
        def __exit__(self, *_):pass
        def render_pages(self, *_):return [SimpleNamespace(image=Image.new("RGB", (800, 200), "white"), field_order=(), image_heights={})]

    monkeypatch.setattr(service, "BrowserRenderSession", Session)
    difference = {"kind": "field", "source_path": "旧.结构.接线方式", "previous_target": "", "status": "pending",
                  "target_path": None, "samples": [{"sku": "S", "value": "螺纹紧固"}]}
    record = {"sku": "S", "values": {"技术参数.基本信息.品牌": "BOYANG"}, "original": str(image),
              "source_structure": {},
              "assets": [{"id": "existing", "origin": "existing", "path": str(image), "anchor": "技术参数", "decision": "keep" if shown else "exclude"}],
              "field_differences": [difference]}
    service._render(record, {}, tmp_path)
    assert difference["status"] == ("image_covered" if shown else "pending")
    assert not service._issues(record)


@pytest.mark.parametrize('shown,primary_png', [(True, False), (False, False), (True, True)])
def test_image_section_screenshot_does_not_require_a_primary_screenshot(tmp_path, monkeypatch, shown, primary_png):
    image = tmp_path / 'image.png'
    image.write_bytes(png())

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def render_pages(self, *_): return [SimpleNamespace(image=Image.new('RGB', (800, 200), 'white'), field_order=(), image_heights={})]

    monkeypatch.setattr(service, 'BrowserRenderSession', Session)
    record = {'sku': 'S', 'values': {'技术参数.基本信息.品牌': 'BOYANG'}, 'original': str(image),
              'source_structure': {'技术参数.线稿图': True}, 'technical_image_mode': 'screenshot',
              'assets': [{'id': 'line', 'origin': 'extracted', 'path': str(image), 'anchor': '技术参数.线稿图',
                          'source_box': [0, 0, 80, 100], 'decision': 'keep' if shown else 'exclude'}],
              'field_differences': []}
    if primary_png:
        record['assets'].append({'id': 'main', 'origin': 'extracted', 'source_kind': 'main_png',
                                 'path': str(image), 'anchor': '技术参数', 'decision': 'keep'})
    service._render(record, {}, tmp_path)
    assert ('技术参数暂无可唯一确认的截图，已沿用现有图片' in record['warnings']) == (not shown or primary_png)


def test_batch_reuses_render_session_and_reopens_it_after_failure(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from types import SimpleNamespace

    events = []

    class Session:
        def __enter__(self):
            events.append("open")
            return self

        def __exit__(self, *_):
            events.append("close")

        def render_pages(self, *_):
            events.append("render")
            if events.count("render") == 2:
                raise RuntimeError("browser closed")
            return [SimpleNamespace(image=Image.new("RGB", (800, 200), "white"), field_order=(), image_heights={})]

    monkeypatch.setattr(service, "BrowserRenderSession", Session)
    record = {"sku": "S", "values": {"技术参数.基本信息.名称": "设备"}, "original": "", "assets": []}
    with ExitStack() as stack:
        engines = {"render_stack": stack}
        service._render(record, {}, tmp_path, engines=engines)
        with pytest.raises(RuntimeError, match="browser closed"):
            service._render(record, {}, tmp_path, engines=engines)
        service._render(record, {}, tmp_path, engines=engines)
    assert events == ["open", "render", "render", "close", "open", "render", "close"]


def test_batch_reopens_legacy_text_only_block_without_regenerating(setup):
    db, _ = setup
    task = create(db)
    state = service._load(db, task)
    text_only, unbound = state["records"]
    for record in (text_only, unbound):
        record.update(status="blocked", issues=[service.LEGACY_TEXT_MAPPING_ISSUE],
                      field_differences=[{"kind": "field", "status": "pending", "candidates": []}])
    unbound["assets"].append({"decision": "keep", "anchor": "", "origin": "extracted"})
    service._save(db, task, state)

    result = service.public_review(db, task, selection_only=True)
    assert result["counts"] == {"needs_review": 1, "blocked": 1}
    rows = {row["record_id"]: row for row in service._load(db, task)["records"]}
    assert rows[text_only["record_id"]]["status"] == "needs_review"
    assert rows[text_only["record_id"]]["revision"] == text_only["revision"]
    assert rows[text_only["record_id"]]["render_hashes"] == text_only["render_hashes"]
    assert rows[text_only["record_id"]]["field_differences"] == text_only["field_differences"]
    assert rows[unbound["record_id"]]["issues"] == ["图片归属或已有附件冲突未确认"]


def test_attachment_can_use_current_field_hierarchy_even_when_value_is_empty(setup):
    db, fake = setup
    fake.records[0]['fields']['技术参数.基本信息.品牌'] = ''
    fake.seed('r1', '图片｜技术参数.基本信息')
    task = create(db, all_records=False, record_ids=['r1'])
    record = service.public_review(db, task)['records'][0]
    assert record['status'] == 'needs_review'
    assert record['assets'][0]['anchor'] == '技术参数.基本信息'
    assert '技术参数.基本信息' in record['field_options']


def test_progress_reads_and_atomic_saves_do_not_race(setup):
    from concurrent.futures import ThreadPoolExecutor
    db, _ = setup
    task = create(db)
    state = service._load(db, task)
    factory = sessionmaker(bind=db.get_bind(), autoflush=False)
    def reader():
        with factory() as session:
            for _ in range(100):
                assert len(service._load(session, task)['records']) == 2
    with ThreadPoolExecutor(max_workers=2) as pool:
        reads = [pool.submit(reader) for _ in range(2)]
        for _ in range(100):
            service._save(db, task, state)
        for result in reads:
            result.result()


def test_existing_hierarchical_image_field_does_not_need_a_text_leaf(setup):
    db, fake = setup
    fake.seed('r1', '图片｜接口说明.连接图')
    task = create(db, all_records=False, record_ids=['r1'])
    record = service.public_review(db, task)['records'][0]
    assert record['status'] == 'needs_review'
    assert record['assets'][0]['anchor'] == '接口说明.连接图'
    assert '接口说明.连接图' in record['field_options']


def test_bulk_original_upload_keeps_valid_matches_when_another_file_is_invalid(setup, monkeypatch):
    db, _ = setup
    monkeypatch.setattr(service, '_cached_original', lambda *_: None)
    task = create(db)
    assert service.attach_originals(db, task, [('100000000001.png', png()), ('100000000002.png', b'bad file')])
    service.run_operation(task)
    state = service._load(db, task)
    assert [r['status'] for r in state['records']] == ['needs_review', 'blocked']
    assert [m['status'] for m in state['original_matches']] == ['matched','unmatched']


def test_source_is_rechecked_per_record_after_result_fields_are_created(setup):
    db, fake = setup
    task = create(db)
    create_fields = fake.create_fields
    def create_then_change(base, table, fields):
        create_fields(base, table, fields)
        fake.records[1]['fields']['技术参数.基本信息.品牌'] = 'concurrent edit'
    fake.create_fields = create_then_change
    state = approve_publish(db, task, ['r1','r2'])
    assert [r['status'] for r in state['records']] == ['published','blocked']
    assert all(record_id == 'r1' for record_id, _, _ in fake.uploads)


def mapping_case(db):
    import json
    task = create(db)
    state = service._load(db, task)
    source = '原参数.音频参数.数字采样'
    scope = ['光端机','综合光端机']
    key = json.dumps([scope,'field',source],ensure_ascii=False,separators=(',',':'))
    for index, record in enumerate(state['records']):
        record.update(category=scope, historical_values={source.casefold():[f'{8+index*8}bit']},
            field_differences=[{'key':key,'kind':'field','source_path':source,'status':'pending','target_path':None,
                'candidates':list(state['columns']), 'samples':[{'sku':record['sku'],'value':f'{8+index*8}bit'}]}])
    service._save(db,task,state)
    return task,source,key


def test_manual_new_path_saves_minor_rule_and_regenerates_affected_records(setup):
    from schemas.task import CategoryMappingRule, MappingVersion
    from features.detail_catalog.detail_path_index_service import active_mapping_map
    db, fake = setup
    task,source,key = mapping_case(db)
    target = '接口说明.音频接口参数.采样精度'
    service.edit_record(db,task,'r1',{'revision':1,'field_decisions':{key:target},'create_paths':[target], 'mapping_version':0})
    state=service._load(db,task)
    assert state['operation_ids']==['r1','r2']
    assert all(r['approved_revision'] is None and r['revision']==2 for r in state['records'])
    assert state['records'][0]['values'][target]=='8bit'
    assert state['records'][1]['values'][target]=='16bit'
    rule=db.query(CategoryMappingRule).one()
    assert (rule.scope_level,rule.major_category,rule.minor_category,rule.source_path,rule.target_path)==('minor','光端机','综合光端机',source,target)
    assert db.query(MappingVersion).count()==1
    assert active_mapping_map(db,('光端机','其他小类')).get(source.casefold()) is None
    assert not fake.creates and not fake.text_writes
    service.run_operation(task)
    assert all(r['status']=='needs_review' for r in service._load(db,task)['records'])
    first=approve_publish(db,task,['r1'])
    assert first['records'][0]['status']=='published'
    assert fake.records[0]['fields'][target]=='8bit' and target not in fake.records[1]['fields']
    assert fake.records[0]['fields']['技术参数.基本信息.品牌']=='BOYANG'
    assert next(f for f in fake.schemas if f['name']==target)['type']=='text'
    second=approve_publish(db,task,['r2'])
    assert second['records'][1]['status']=='published'
    assert fake.records[1]['fields'][target]=='16bit'
    assert fake.creates.count(target)==1


def test_existing_target_mapping_is_searchable_persistent_and_does_not_overwrite_values(setup):
    from schemas.task import CategoryMappingRule
    db,fake=setup
    task,source,key=mapping_case(db)
    target='技术参数.基本信息.品牌'
    service.edit_record(db,task,'r1',{'revision':1,'field_decisions':{key:target},'mapping_version':0})
    assert db.query(CategoryMappingRule).one().target_path==target
    service.run_operation(task)
    approve_publish(db,task,['r1'])
    assert fake.records[0]['fields'][target]=='BOYANG' and not fake.text_writes


@pytest.mark.parametrize('failure',['stale','missing_value','unknown_target','wrong_source'])
def test_bad_mapping_does_not_save_rule_or_invalidate_review(setup,failure):
    from schemas.task import CategoryMappingRule
    db,_=setup
    task,source,key=mapping_case(db)
    target='接口说明.音频接口参数.采样精度'
    edits={'revision':1,'field_decisions':{key:target},'create_paths':[target], 'mapping_version':0}
    if failure=='stale':
        edits['mapping_version']=999
    if failure=='missing_value':
        state=service._load(db,task);state['records'][1]['historical_values'][source.casefold()]=['a','b'];service._save(db,task,state)
    if failure=='unknown_target':
        edits['create_paths']=[]
    if failure=='wrong_source':
        edits['field_decisions']={'bad':target}
    with pytest.raises(ValueError):
        service.edit_record(db,task,'r1',edits)
    assert not db.query(CategoryMappingRule).count()
    assert service._load(db,task)['records'][0]['revision']==1


def test_new_text_response_loss_retries_without_rewriting_and_rejects_user_edits(setup):
    db,fake=setup
    task,_,key=mapping_case(db)
    target='接口说明.音频接口参数.采样精度'
    service.edit_record(db,task,'r1',{'revision':1,'field_decisions':{key:target},'create_paths':[target], 'mapping_version':0})
    service.run_operation(task)
    fake.fail_text_after=True
    state=approve_publish(db,task,['r1'])
    assert state['records'][0]['status']=='publish_failed'
    with pytest.raises(ValueError,match='写回进度'):
        service.reserve(db,task,'prepare',['r1'],{'r1':2})
    service.reserve(db,task,'publish',['r1'],{'r1':2});service.run_operation(task)
    assert service._load(db,task)['records'][0]['status']=='published'
    assert len(fake.text_writes)==1
    fake.records[1]['fields'][target]='人工填写'
    state=approve_publish(db,task,['r2'])
    assert state['records'][1]['status']=='blocked' and fake.records[1]['fields'][target]=='人工填写'


def test_delayed_text_readback_does_not_repeat_write(setup, monkeypatch):
    db, fake = setup
    task, _, key = mapping_case(db)
    target = '接口说明.音频接口参数.采样精度'
    service.edit_record(db, task, 'r1', {'revision':1,'field_decisions':{key:target},'create_paths':[target],'mapping_version':0})
    service.run_operation(task)
    get_record, stale, sleeps = fake.get_record, [], []
    def delayed(*args, **kwargs):
        record = get_record(*args, **kwargs)
        if fake.text_writes and kwargs.get('field_names') == [target] and len(stale) < 2:
            stale.append(True)
            record['fields'].pop(target, None)
        return record
    monkeypatch.setattr(fake, 'get_record', delayed)
    monkeypatch.setattr(service.time, 'sleep', sleeps.append)
    assert approve_publish(db, task, ['r1'])['records'][0]['status'] == 'published'
    assert len(fake.text_writes) == 1 and sleeps == [1, 2]


def test_delayed_attachment_readback_does_not_repeat_upload(setup, monkeypatch):
    db, fake = setup
    task = create(db)
    get_records, update, stale, sleeps = fake.get_attachment_records, fake.update_attachment_fields, [], []
    def incomplete_response(*args):
        update(*args)
        return {}
    def delayed(*args, **kwargs):
        records = get_records(*args, **kwargs)
        if fake.attachment_updates and len(stale) < 2:
            stale.append(True)
            records[0]['fields']['新参数图'] = []
        return records
    monkeypatch.setattr(fake, 'update_attachment_fields', incomplete_response)
    monkeypatch.setattr(fake, 'get_attachment_records', delayed)
    monkeypatch.setattr(service.time, 'sleep', sleeps.append)
    assert approve_publish(db, task, ['r1'])['records'][0]['status'] == 'published'
    assert len(fake.uploads) == 2 and sleeps == [1, 2]


def test_schema_read_error_preserves_approval_for_safe_retry(setup, monkeypatch):
    from components.lark_client import LarkApiError
    db, fake = setup
    task = create(db)
    list_fields, calls = fake.list_fields, []
    def intermittent(*args):
        calls.append(True)
        if len(calls) == 2:
            raise LarkApiError('字段列表分页不稳定')
        return list_fields(*args)
    monkeypatch.setattr(fake, 'list_fields', intermittent)
    first = approve_publish(db, task, ['r1'])
    record = first['records'][0]
    assert record['status'] == 'publish_failed' and record['approved_revision'] == record['revision']
    assert not fake.uploads
    service.reserve(db, task, 'publish', ['r1'], {'r1':record['revision']})
    service.run_operation(task)
    assert service._load(db, task)['records'][0]['status'] == 'published'


def test_mapping_requires_minor_and_cannot_repurpose_existing_attachment(setup):
    from schemas.task import CategoryMappingRule
    db,fake=setup
    target='接口说明.音频接口参数.图示'
    fake.seed('r1',target)
    task,_,key=mapping_case(db)
    with pytest.raises(ValueError,match='同名字段'):
        service.edit_record(db,task,'r1',{'revision':1,'field_decisions':{key:target},'create_paths':[target],'mapping_version':0})
    state=service._load(db,task);state['records'][0]['category']=[];service._save(db,task,state)
    with pytest.raises(ValueError,match='小类'):
        service.edit_record(db,task,'r1',{'revision':1,'field_decisions':{key:'接口说明.音频接口参数.采样'},'create_paths':['接口说明.音频接口参数.采样'],'mapping_version':0})
    assert not db.query(CategoryMappingRule).count() and not fake.text_writes


def test_manual_crop_create_resize_anchor_and_invalidate_approval(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    service._save(db, task, state)
    record = state["records"][0]
    original_values = copy.deepcopy(record["values"])
    service.review_action(db, task, ["r1"], "approve", {"r1": record["revision"]})
    service.crop_record(db, task, "r1", {"revision": record["revision"], "box": [0, 0, 80, 80], "anchor": "技术参数"})
    record = service._load(db, task)["records"][0]
    assert record["approved_revision"] is None and record["status"] == "preparing"
    asset = record["assets"][0]
    assert asset["manual"] and asset["anchor"] == "技术参数"
    assert Image.open(asset["path"]).size == (80, 80)
    assert not fake.creates and not fake.uploads
    old = asset["path"]
    service.run_operation(task)
    record = service._load(db, task)["records"][0]
    assert record["status"] == "needs_review" and record["values"] == original_values
    service.crop_record(db, task, "r1", {"revision": record["revision"], "asset_id": asset["id"],
                                          "box": [0, 20, 80, 90], "anchor": "技术参数.基本信息"})
    record = service._load(db, task)["records"][0]
    assert len(record["assets"]) == len(record["manifest"]["crops"]) == 1
    asset = record["assets"][0]
    assert asset["anchor"] == "技术参数.基本信息"
    assert asset["path"] != old and Path(old).is_file()
    assert Image.open(asset["path"]).size == (80, 70)
    service.run_operation(task)
    assert service._load(db, task)["records"][0]["values"] == original_values


def test_extraction_binds_current_primary_image_secondary_without_text_mapping(setup, monkeypatch):
    db, fake = setup
    path = "接口说明.光接口参数.波长"
    fake.schemas.append({"name": path, "id": "wave", "type": "text"})
    fake.records[0]["fields"][path] = "1310nm"
    rules = [{"source_path": "技术参数.光接口参数.波长", "target_path": path, "source_position": "1"}]
    monkeypatch.setattr(service, "_record_mappings", lambda *_: rules)

    class Extractor:
        def __init__(self, **_):
            pass

        def extract(self, original, _columns, folder, *_args, **_kwargs):
            folder.mkdir(parents=True, exist_ok=True)
            crop = folder / "crop.png"
            crop.write_bytes(png())
            return {"annotated_path": original, "source_structure": {"接口说明.接口说明": True},
                    "crops": [{"crop_path": str(crop), "anchor_path": "接口说明.接口说明",
                               "start_text": "接口说明", "score": .99, "source_box": [0, 0, 80, 100]}]}

    monkeypatch.setattr(service, "VisualAttachmentExtractor", Extractor)
    task = create(db, image_source_mode="extract", all_records=False, record_ids=["r1"])
    record = service.public_review(db, task)["records"][0]
    assert record["assets"][0]["anchor"] == "接口说明.接口说明"
    assert "接口说明.接口说明" in record["field_options"]
    assert record["status"] == "needs_review"
    assert not record["issues"]
    assert not fake.creates and not fake.uploads


@pytest.mark.parametrize("anchor", ["原图一级", "技术参数.原图二级"])
def test_extraction_keeps_nearest_recognized_heading_without_matching_text_fields(setup, monkeypatch, anchor):
    db, fake = setup

    class Extractor:
        def __init__(self, **_):
            pass

        def extract(self, original, _columns, folder, *_args, **_kwargs):
            folder.mkdir(parents=True, exist_ok=True)
            crop = folder / "crop.png"
            crop.write_bytes(png())
            return {"annotated_path": original, "source_structure": {},
                    "crops": [{"crop_path": str(crop), "anchor_path": anchor,
                               "mapping_source": "nearest_heading", "start_text": anchor.split(".")[-1],
                               "score": .99, "source_box": [0, 0, 80, 100]}]}

    monkeypatch.setattr(service, "VisualAttachmentExtractor", Extractor)
    task = create(db, image_source_mode="extract", all_records=False, record_ids=["r1"],
                  record_scope="view", view_id="v1")
    record = service.public_review(db, task)["records"][0]
    assert record["assets"][0]["anchor"] == anchor
    assert anchor in record["field_options"]
    stored = service._load(db, task)["records"][0]
    assert stored["source_structure"][anchor] is True
    assert not fake.creates and not fake.uploads


def test_missing_graphic_region_blocks_review_even_when_another_image_exists(setup):
    db, _fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    record = service._load(db, task)["records"][0]
    record["assets"] = [{"id": "existing-photo", "anchor": "技术参数", "origin": "extracted",
                         "path": record["original"], "decision": "keep"}]
    record["manifest"] = {"extraction_version": service.EXTRACTION_VERSION,
                          "uncovered_images": [{"coordinate": [0, 0, 80, 100], "reason": "layout_retry_missing"}]}
    issues = service._issues(record)
    assert "局部图形区域补检仍未识别图片，请核对标注图红框并补齐截图" in issues


def test_latest_image_rule_targets_are_selectable_on_old_record_and_saveable(setup):
    db, fake = setup
    task = create(db)
    state = service._load(db, task)
    record, other = state['records']
    record['category'] = ['射频产品', '12G线']
    other['category'] = ['射频产品', '其他小类']
    old, new = '技术参数.产品图(mm)', '技术参数.商品图(mm)'
    record['configured_image_headings'] = [old]
    record['assets'] = [{'id': 'picture', 'origin': 'extracted', 'anchor': old, 'title': '产品图(mm)',
                         'path': record['original'], 'decision': 'keep', 'field_name': '图片｜' + old}]
    service._save(db, task, state)
    before = copy.deepcopy(state['records'])
    rule = {'kind': 'secondary', 'source': '产品图(mm)', 'target': old}
    service.save_image_path_rules(db, task, 'r1', 0, [rule])
    service.save_image_path_rules(db, task, 'r1', 1, [{**rule, 'target': new}])

    review = service.public_review(db, task, record_id='r1')['records'][0]
    assert old in review['field_options'] and new in review['field_options']
    assert new not in service.public_review(db, task, record_id='r2')['records'][0]['field_options']
    assert service._load(db, task)['records'] == before
    service.edit_record(db, task, 'r1', {'revision': record['revision'],
        'images': [{'id': 'picture', 'anchor': new, 'decision': 'keep'}]})
    saved, untouched = service._load(db, task)['records']
    assert saved['assets'][0]['anchor'] == new and saved['assets'][0]['title'] == '产品图(mm)'
    assert saved['values'] == before[0]['values'] and untouched == before[1]
    assert not fake.creates and not fake.uploads and not fake.text_writes


def test_image_only_secondary_available_in_review_and_manual_crop(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    state["records"][0]["source_structure"] = {"技术参数.纯图片二级": True}
    service._save(db, task, state)
    options = service.public_review(db, task)["records"][0]["field_options"]
    assert "技术参数.纯图片二级" in options
    service.crop_record(db, task, "r1", {"revision": state["records"][0]["revision"],
                                         "box": [0, 0, 80, 80], "anchor": "技术参数.纯图片二级"})
    record = service._load(db, task)["records"][0]
    assert record["assets"][0]["anchor"] == "技术参数.纯图片二级"
    assert "技术参数.纯图片二级" not in record["values"]
    assert not fake.creates and not fake.uploads


def test_global_image_path_reused_and_overridden_without_changing_sort(setup):
    from features.product_detail import image_path_rules, order_service

    db, fake = setup
    task = create(db)
    state = service._load(db, task)
    first, second = state["records"]
    first["category"] = ["射频产品", "北斗天线"]
    second["category"] = ["射频产品", "18G线"]
    before = order_service.layers(db, state, first)
    service._save(db, task, state)
    shared = {"kind": "secondary", "source": "产品外形", "target": "技术参数.商品图"}
    local = {**shared, "target": "技术参数.天线外形"}
    service.save_image_path_rules(db, task, "r1", 0, [shared], scope="global")
    service.save_image_path_rules(db, task, "r1", 0, [local])

    assert image_path_rules.effective_rules(db, first["category"], state["columns"]) == [local]
    assert image_path_rules.effective_rules(db, second["category"], state["columns"]) == [dict(shared, scope="global")]
    first_review = service.public_review(db, task, record_id="r1")["records"][0]
    second_review = service.public_review(db, task, record_id="r2")["records"][0]
    assert first_review["global_image_path_rules"] == second_review["global_image_path_rules"]
    assert local["target"] in first_review["field_options"]
    assert shared["target"] in second_review["field_options"]
    assert order_service.layers(db, state, first) == before
    assert not fake.creates and not fake.uploads


def test_manual_crop_creates_image_only_secondary_under_existing_primary(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    service._save(db, task, state)
    original_values = copy.deepcopy(state["records"][0]["values"])
    path = "技术参数.线稿图"
    service.crop_record(db, task, "r1", {"revision": state["records"][0]["revision"],
                                         "box": [0, 0, 80, 80], "anchor": path})
    service.run_operation(task)
    record = service._load(db, task)["records"][0]
    assert record["status"] == "blocked"
    assert any("图片排序位置待确认" in issue for issue in record["issues"])
    assert record["assets"][0]["anchor"] == path
    assert path in record["manual_image_headings"]
    assert path in service.public_review(db, task)["records"][0]["field_options"]
    assert record["values"] == original_values and path not in state["columns"]
    assert not fake.creates and not fake.uploads


def test_manual_crops_create_and_retain_image_only_primary(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    before = copy.deepcopy(state["records"][0]["values"])
    service._save(db, task, state)
    service.edit_record(db, task, 'r1', {'revision': state['records'][0]['revision'], 'crops': [
        {'box': [0, 0, 80, 40], 'anchor': '连接示意图'},
        {'box': [0, 40, 80, 80], 'anchor': '连接示意图'}]})
    service.run_operation(task)
    record = service._load(db, task)['records'][0]
    assert [a['anchor'] for a in record['assets']] == ['连接示意图', '连接示意图']
    assert '连接示意图' in service.public_review(db, task)['records'][0]['field_options']
    assert record['values'] == before and '连接示意图' not in state['columns']
    product, template, _ = service._batch_render_input(record, service.detail.default_template().to_dict())
    assert product.attachments['连接示意图'] == [a['path'] for a in record['assets']]
    assert any(section.primary == '连接示意图' for section in template.sections)
    assert not fake.creates and not fake.uploads and not fake.text_writes


@pytest.mark.parametrize("patch", [{"box": [-1, 0, 80, 80]}, {"box": [0, 0, 0, 80]},
    {"box": [10, 20, 70, 90]},
    {"box": [0, 0, 81, 80]}, {"box": [0, 0, 1.5, 80]}, {"anchor": "技术参数.基本信息.品牌"},
    {"anchor": "不存在的一级.线稿图"},
    {"anchor": "技术参数."}, {"asset_id": "another-record"}, {"revision": 999}])
def test_invalid_manual_crop_does_not_change_review_or_files(setup, patch):
    db, _ = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    service._save(db, task, state)
    before = copy.deepcopy(service._load(db, task))
    request = {"revision": state["records"][0]["revision"], "box": [0, 0, 80, 80], "anchor": "技术参数", **patch}
    with pytest.raises(ValueError):
        service.crop_record(db, task, "r1", request)
    assert service._load(db, task) == before
    assert list((service._root(task)/"r1").glob("manual-*.png")) == []


def test_manual_crop_does_not_silently_replace_existing_attachment(setup):
    db, fake = setup
    fake.seed("r1", "图片｜技术参数.基本信息")
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    request = {"revision": state["records"][0]["revision"], "box": [0, 0, 80, 80], "anchor": "技术参数.基本信息"}
    with pytest.raises(ValueError, match="已有附件模式"):
        service.crop_record(db, task, "r1", request)
    state["request"]["image_source_mode"] = "extract"
    service._save(db, task, state)
    service.crop_record(db, task, "r1", request)
    record = service._load(db, task)["records"][0]
    assert record["assets"][-1]["decision"] == "pending"
    assert record["assets"][0]["origin"] == "existing" and record["assets"][0]["decision"] == "keep"
    assert not fake.removals and not fake.uploads


def test_sku_rerun_refreshes_inputs_without_inheriting_approval(setup):
    db, fake = setup
    task_id = create(db)
    approve_publish(db, task_id, ['r1'])
    before = service._load(db, task_id)
    fake.records[0]['fields']['技术参数.基本信息.品牌'] = '当前品牌'
    preview = service.preflight_rerun(db, task_id, '100000000001', 'existing')
    child = service.create_rerun(db, task_id, preview['sku'], 'existing', preview['signature'])
    state = service._load(db, child.id)
    assert state['source_task_id'] == task_id
    assert len(state['records']) == 1
    record = state['records'][0]
    assert record['values']['技术参数.基本信息.品牌'] == '当前品牌'
    assert record['approved_revision'] is None and record['journal'] == {}
    assert record['output_before']['新参数图']
    assert {r['record_id'] for r in state['ordering_records']} == {'r2'}
    assert service._load(db, task_id) == before
    service.run_operation(child.id)
    assert service._load(db, child.id)['records'][0]['status'] == 'needs_review'
    old_upload_count = len(fake.uploads)
    result = approve_publish(db, child.id, ['r1'])
    assert result['records'][0]['status'] == 'published'
    assert len(fake.uploads) > old_upload_count
    assert fake.records[0]['fields']['技术参数.基本信息.品牌'] == '当前品牌'
    assert fake.records[1]['fields'].get('新参数图') is None


def test_lark_image_queue_matches_the_exact_alternate_source(setup, monkeypatch):
    from features.product_detail import lark_image_queue as queue

    db, fake = setup
    seed = create(db)
    monkeypatch.setattr(fake, "resolve_url", lambda _url: {"base_token": "anotherBase", "table_id": "other", "view_id": "v1"})
    monkeypatch.setattr(fake, "list_tables", lambda _base: [{"id": "other", "name": "另一商品表"}])
    alternate = create(db, table_id="other")
    alternate_state = service.batch_store.metadata(db, alternate)
    assert (alternate_state["base_token"], alternate_state["table_id"], alternate_state["operation"]) == (
        "anotherBase", "other", None,
    )
    row = service.batch_store.records(db, alternate, ["r1"])[0]
    assert row["generated"], (row["status"], row["issues"])
    worker = queue.ImageQueue.__new__(queue.ImageQueue)
    worker.source_task = seed

    assert worker._find_source(db, ("base", "table", "r1"), "100000000001") == seed
    assert worker._find_source(db, ("anotherBase", "other", "r1"), "100000000001") == alternate
    assert worker._find_source(db, ("base", "other", "r1"), "100000000001") is None
    assert worker._find_source(db, ("anotherBase", "other", "r1"), "100000000002") is None


@pytest.mark.parametrize("auto_publish,report_status,report_error", [
    (False, False, False), (False, True, False), (True, True, False), (True, True, True),
])
def test_lark_image_queue_validates_source_and_reuses_generation(setup, monkeypatch, auto_publish, report_status,
                                                                report_error):
    import database
    from features.product_detail import lark_image_queue as queue
    db, fake = setup
    record_id = 'recFixture1'
    fake.records[0]['record_id'] = record_id
    status_field = service.REQUEST_STATUS_FIELD
    fake.schemas.append({"name": status_field, "id": "status-field", "type": "text"})
    fake.seed(record_id, '图片｜技术参数')
    fake.seed(record_id, '原参数图', 'original')
    fake.seed(record_id, '新参数图', 'generated')
    fake.seed(record_id, '参数图_第2页', 'obsolete')
    visible_before = copy.deepcopy(fake.views)
    task = create(db, all_records=False, record_ids=[record_id])
    monkeypatch.setattr(queue, 'SessionLocal', database.SessionLocal)
    monkeypatch.setattr(queue.settings, 'LARK_IMAGE_QUEUE_SOURCE_TASK', task)
    monkeypatch.setattr(queue.settings, 'LARK_IMAGE_QUEUE_BASE', 'queue-base')
    monkeypatch.setattr(queue.settings, 'LARK_IMAGE_QUEUE_TABLE', 'queue-table')
    monkeypatch.setattr(queue.settings, 'LARK_IMAGE_QUEUE_AUTO_PUBLISH', auto_publish)
    monkeypatch.setattr(queue.settings, 'LARK_IMAGE_QUEUE_REPORT_SOURCE_STATUS', report_status)
    relay = FakeLark()
    fields = {'task_type': 'image_process', 'source_app_token': 'base', 'source_table_id': 'table',
              'source_record_id': record_id, 'sku': '100000000001', 'status': '待执行'}
    relay.records = [{'record_id': 'queue1', 'fields': fields.copy()},
                     {'record_id': 'queue2', 'fields': fields.copy()},
                     {'record_id': 'queue3', 'fields': {**fields, 'source_table_id': 'unexpected'}}]
    def write_by_base(base, table, records):
        if base == 'base':
            if report_error:
                raise RuntimeError("请求状态列不可写")
            return fake.batch_update_records(base, table, records)
        return FakeLark.batch_update_records(relay, base, table, records)

    monkeypatch.setattr(relay, 'batch_update_records', write_by_base)
    monkeypatch.setattr(queue, 'LarkClient', lambda: relay)

    queue.ImageQueue().poll()
    first, duplicate, rejected = (row['fields'] for row in relay.records)
    assert first['status'] == duplicate['status'] == ('已写回' if auto_publish else '待审核')
    assert first['generation_task_id'] == duplicate['generation_task_id']
    assert first['review_url'].endswith(first['generation_task_id'])
    assert rejected['status'] == '失败' and 'generation_task_id' not in rejected
    assert ('A 表请求状态回填失败' in first['error']) is report_error
    child = service._load(db, first['generation_task_id'])
    assert child['source_task_id'] == task
    assert child['request']['image_source_mode'] == 'existing'
    assert [row['status'] for row in child['records']] == ['published' if auto_publish else 'needs_review']
    source_cells = fake.records[0]['fields']
    assert service._tokens(source_cells['原参数图']) == ['original']
    assert service._tokens(source_cells['图片｜技术参数']) == ['old']
    assert fake.views == visible_before
    if report_status and not report_error:
        expected = ['已受理', '生成中', '写回中', '已写回', '已受理', '已写回'] if auto_publish else [
            '已受理', '生成中', '待审核', '已受理', '待审核']
        assert fake.text_writes == [(record_id, {status_field: status}) for status in expected]
    else:
        assert status_field not in source_cells
    if auto_publish:
        assert service._tokens(source_cells['新参数图']) != ['generated']
        assert source_cells['参数图_第2页'] == []
        assert len(fake.uploads) == 1 and len(fake.attachment_updates) == 1
    else:
        assert not fake.uploads


def test_button_reruns_inherit_latest_successful_technical_image_heights(setup):
    db, fake = setup
    columns = ("图片｜技术参数", "图片｜技术参数.基本信息")

    def set_attachments(prefix):
        for index, column in enumerate(columns):
            token = f"{prefix}-{index}"
            fake.seed("r1", column, token)
            image = Image.new("RGB", (400, 200), {"initial": "blue", "first": "red", "second": "green"}[prefix])
            content = io.BytesIO()
            image.save(content, format="PNG")
            fake.remote[token] = content.getvalue()

    def save_rendered_heights(task_id, heights):
        state = service._load(db, task_id)
        row, = state["records"]
        row["rendered_image_heights"] = {
            service.image_layout_key(asset["path"]): heights[asset["field_name"]] for asset in row["assets"]
        }
        service._save(db, task_id, state)

    set_attachments("initial")
    seed = create(db, all_records=False, record_ids=["r1"])
    save_rendered_heights(seed, dict(zip(columns, (43, 68), strict=True)))
    set_attachments("first")
    first = service.create_queued_rerun(db, seed, "r1")
    service.run_operation(first)
    first_row, = service.batch_store.records(db, first)
    assert {a["field_name"]: a.get("inherited_display_height") for a in first_row["assets"]} == dict(
        zip(columns, (43, 68), strict=True)
    ), (first_row["status"], first_row["issues"])
    assert service.create_queued_rerun(db, seed, "r1") == first
    save_rendered_heights(first, dict(zip(columns, (37, 61), strict=True)))

    set_attachments("second")
    failed = service.create_queued_rerun(db, seed, "r1")
    failed_state = service._load(db, failed)
    failed_state["operation"] = None
    failed_state["records"][0].update(status="prepare_failed", generated="partial.jpg")
    service._save(db, failed, failed_state)
    second = service.create_queued_rerun(db, seed, "r1")
    service.run_operation(second)
    state = service._load(db, second)
    row, = state["records"]
    assert second != failed
    assert state["source_task_id"] == seed
    assert state["attachment_reference_task_id"] == first
    assert {a["field_name"]: a["inherited_display_height"] for a in row["assets"]} == dict(
        zip(columns, (37, 61), strict=True)
    )
    product, template, _ = service._batch_render_input(row, row["template"])
    rendered = service.PageRenderer().render_pages(product, template, scale=2)
    heights = {key: value for page in rendered for key, value in page.image_heights.items()}
    assert {a["field_name"]: heights[service.image_layout_key(a["path"])] for a in row["assets"]} == dict(
        zip(columns, (37, 61), strict=True)
    )

    set_attachments("first")
    reverted = service.create_queued_rerun(db, seed, "r1")
    assert reverted != first
    assert service.batch_store.metadata(db, reverted)["attachment_reference_task_id"] == second


def test_button_preserves_manually_scaled_picture_after_review_writeback(setup):
    db, fake = setup
    column = "图片｜技术参数"
    fake.seed("r1", column)
    seed = create(db, all_records=False, record_ids=["r1"])
    older_button = service.create_queued_rerun(db, seed, "r1")
    service.run_operation(older_button)

    review = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, review)
    row, = state["records"]
    path = row["assets"][0]["path"]
    preview = service.preview_main_png_height(db, review, "r1", row["revision"], screenshot=True)
    assert preview["image_key"] == service.image_layout_key(path)
    manual_height = preview["max_height"] // 2
    service.save_main_png_height(db, review, "r1", row["revision"], manual_height, screenshot=True)
    service.run_operation(review)
    state = service._load(db, review)
    row, = state["records"]
    product, template, _ = service._batch_render_input(row, row["template"])
    pages = service.PageRenderer().render_pages(product, template)
    row["rendered_image_heights"] = {key: height for page in pages for key, height in page.image_heights.items()}
    assert row["rendered_image_heights"][preview["image_key"]] == manual_height
    scaling = service._manual_image_scaling(row, 800)
    assert scaling == [{"field": column, "anchor": "技术参数", "scales": [0.5]}]
    row["manual_image_scaling"] = scaling
    service._save(db, review, state)

    assert service.create_queued_rerun(db, seed, "r1") == older_button
    published = approve_publish(db, review, ["r1"])
    approved, = published["records"]
    assert approved["status"] == "published"
    assert approved["published_image_scaling"]["bindings"] == scaling
    uploaded_chart = service._tokens(fake.records[0]["fields"]["新参数图"])[0]
    assert fake.remote[uploaded_chart] == Path(approved["generated"]).read_bytes()

    approved.update(status="needs_review", revision=approved["revision"] + 1,
                    manual_image_scaling=[{"field": column, "anchor": "技术参数", "scales": [0.25]}])
    service._save(db, review, published)

    # 以不同宽高比换图：保留审核比例，显示高度随新图片尺寸变化。
    fake.seed("r1", column, "replacement")
    with io.BytesIO() as content:
        Image.new("RGB", (800, 300), "navy").save(content, format="PNG")
        fake.remote["replacement"] = content.getvalue()
    child = service.create_queued_rerun(db, seed, "r1")
    service.run_operation(child)
    state = service._load(db, child)
    row, = state["records"]
    assert state["attachment_reference_task_id"] == older_button
    assert state["reviewed_image_scaling"] == scaling
    assert row["assets"][0]["inherited_display_scale"] == 0.5
    product, template, _ = service._batch_render_input(row, {**row["template"], "canvas": {"width": 800}})
    pages = service.PageRenderer().render_pages(product, template, scale=2)
    heights = {key: value for page in pages for key, value in page.image_heights.items()}
    assert heights[service.image_layout_key(row["assets"][0]["path"])] == 150
    assert service.create_queued_rerun(db, seed, "r1") == child


@pytest.mark.parametrize("kind,width", [("transparent", 800), ("opaque", 400), ("jpeg", 1200), ("unchanged", 80)])
def test_sku_rerun_uses_attachment_dimensions_at_bound_title(setup, kind, width):
    db, fake = setup
    column = "图片｜技术参数"
    fake.seed("r1", column)
    old = Image.new("RGB", (80, 60), "#f4f5f6")
    old.paste("red", (20, 12, 60, 42))
    old_file = io.BytesIO()
    old.save(old_file, format="PNG")
    fake.remote["old"] = old_file.getvalue()
    task_id = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task_id)
    previous = state["records"][0]
    previous["template"] = {"canvas": {"width": 800}}
    previous["assets"][0]["attachment_render_style"] = {
        "main_png": False, "device_crop": True, "height": 45, "band": None, "heading": None,
    }
    service._save(db, task_id, state)

    fake.seed("r1", column, "replacement")
    replacement = Image.new("RGBA" if kind == "transparent" else "RGB", (width, 138),
                            (0, 0, 0, 0) if kind == "transparent" else "white")
    replacement.paste("blue", (52, 54, 92, 84))
    new_file = io.BytesIO()
    replacement.save(new_file, format="JPEG" if kind == "jpeg" else "PNG")
    fake.remote["replacement"] = old_file.getvalue() if kind == "unchanged" else new_file.getvalue()
    preview = service.preflight_rerun(db, task_id, previous["sku"], "existing")
    child = service.create_rerun(db, task_id, previous["sku"], "existing", preview["signature"])
    service.run_operation(child.id)

    record = service._load(db, child.id)["records"][0]
    assert record["status"] == "needs_review"
    assert record["assets"][0]["anchor"] == previous["assets"][0]["anchor"] == "技术参数"
    assert "attachment_replacement_layout" not in record
    path = record["assets"][0]["path"]
    record_template = copy.deepcopy(record["template"])
    record_template["main_png_spacing"] = {"before": 76, "after": 33}
    product, template, _ = service._batch_render_input(record, record_template)
    assert product.device_crop_paths == {path}
    assert product.main_png_height is None
    assert product.image_display_heights[path] == (45 if kind == "unchanged" else None)
    markup = service.PageRenderer().html(product, template, embed_builtin_fonts=False).html
    assert 'record-field-image pdg-device-crop' in markup
    assert '.pdg-main-png,.pdg-device-crop{padding:76px 0 33px}' in markup
    if kind == "transparent":
        with Image.open(path) as result:
            assert result.size == (800, 30)
            assert result.getpixel((52, 0)) == (0, 0, 255, 255)
            assert result.getpixel((0, 0))[3] == 0
    else:
        assert Path(path).read_bytes() == fake.remote["replacement"]
    assert not fake.uploads


def test_sku_rerun_revalidates_preview_and_unique_scope(setup):
    db, fake = setup
    task_id = create(db)
    preview = service.preflight_rerun(db, task_id, '100000000001', 'extract')
    fake.records[0]['fields']['技术参数.基本信息.品牌'] = '已变更'
    with pytest.raises(ValueError, match='重新校验'):
        service.create_rerun(db, task_id, preview['sku'], 'extract', preview['signature'])
    with pytest.raises(ValueError, match='未找到'):
        service.preflight_rerun(db, task_id, 'no-sku', 'existing')
    fake.records[1]['fields']['商品编号'] = '100000000001'
    with pytest.raises(ValueError, match='重复'):
        service.preflight_rerun(db, task_id, '100000000001', 'existing')


def test_sku_rerun_signature_changes_when_picture_column_moves(setup):
    db, fake = setup
    picture = "图片｜技术参数"
    brand = "技术参数.基本信息.品牌"
    fake.seed("r1", picture)
    task = create(db, lark_url="https://example/base/base?table=table&view=v1", record_ids=["r1"], all_records=False)
    before = service.preflight_rerun(db, task, "100000000001", "existing")
    fake.views["v1"].remove(picture)
    fake.views["v1"].insert(fake.views["v1"].index(brand) + 1, picture)
    after = service.preflight_rerun(db, task, "100000000001", "existing")
    assert before["queue_signature"] != after["queue_signature"]
    with pytest.raises(ValueError, match="重新校验"):
        service.create_rerun(db, task, before["sku"], "existing", before["signature"])


def test_sku_rerun_signature_changes_when_published_design_changes(setup, monkeypatch):
    db, fake = setup
    fake.seed("r1", "图片｜技术参数")
    task = create(db, record_ids=["r1"], all_records=False)
    before = service.preflight_rerun(db, task, "100000000001", "existing")
    published = {"design": {"rules": [{"role": "title", "values": {"font_size": 38}}]}}
    monkeypatch.setattr(service.detail, "load_template", lambda *_: {"template": published})
    after = service.preflight_rerun(db, task, "100000000001", "existing")
    assert before["queue_signature"] != after["queue_signature"]
    with pytest.raises(ValueError, match="重新校验"):
        service.create_rerun(db, task, before["sku"], "existing", before["signature"])


def test_sku_rerun_uses_saved_style_for_selected_feishu_record(setup):
    from features.product_detail.design_templates import save_sku

    db, fake = setup
    fake.seed("r1", "图片｜技术参数")
    task = create(db, record_ids=["r1"], all_records=False)
    before = service.preflight_rerun(db, task, "100000000001", "existing")
    rules = [{"role": "title", "path": "技术参数", "values": {"font_size": 62}}]
    save_sku(db, "other-base", "table", "r1", 0, rules)
    assert service.preflight_rerun(db, task, before["sku"], "existing")["queue_signature"] == before["queue_signature"]

    save_sku(db, "base", "table", "r1", 0, rules)
    after = service.preflight_rerun(db, task, before["sku"], "existing")
    assert after["queue_signature"] != before["queue_signature"]
    with pytest.raises(ValueError, match="重新校验"):
        service.create_rerun(db, task, before["sku"], "existing", before["signature"])


def test_sku_rerun_blocks_unfinished_writes(setup):
    db, _ = setup
    task_id = create(db)
    state = service._load(db, task_id)
    state['records'][0].update(status='publish_failed', journal={'新参数图': {'done': False}})
    service._save(db, task_id, state)
    with pytest.raises(ValueError, match='先重试'):
        service.preflight_rerun(db, task_id, '100000000001', 'existing')


def test_attachment_update_groups_fields_and_trusts_complete_response(setup):
    db, fake = setup
    fake.seed('r1', '参数图_第9页', 'obsolete')
    task = create(db, all_records=False, record_ids=['r1'])
    result = approve_publish(db, task, ['r1'])
    record = result['records'][0]
    assert record['status'] == 'published' and record['attachment_write']['done']
    assert len(fake.attachment_updates) == 1 and not fake.attachment_reads
    fields = fake.attachment_updates[0][1]
    assert fields['新参数图'] and fields['参数图_第9页'] == []
    assert all(fields[f'参数图_第{i}页'] == [] for i in range(1, 8))
    assert len(fake.uploads) == 2 and not fake.removals


def test_lost_update_response_reuses_tokens_and_recovers_on_retry(setup, monkeypatch):
    db, fake = setup
    fake.seed('r1', '新参数图', 'old')
    task = create(db, all_records=False, record_ids=['r1'])
    update, read = fake.update_attachment_fields, fake.get_attachment_records
    def lose_response(*args):
        update(*args)
        raise RuntimeError('更新成功但响应丢失')
    def read_fails_after_update(*args):
        if fake.attachment_updates:
            raise RuntimeError('网络读取失败')
        return read(*args)
    monkeypatch.setattr(fake, 'update_attachment_fields', lose_response)
    monkeypatch.setattr(fake, 'get_attachment_records', read_fails_after_update)
    first = approve_publish(db, task, ['r1'])
    assert first['records'][0]['status'] == 'publish_failed'
    with pytest.raises(ValueError, match='写回进度'):
        service.reserve(db, task, 'prepare', ['r1'], {'r1': 1})
    monkeypatch.setattr(fake, 'get_attachment_records', read)
    service.reserve(db, task, 'publish', ['r1'], {'r1': 1})
    service.run_operation(task)
    assert service._load(db, task)['records'][0]['status'] == 'published'
    assert len(fake.uploads) == 2 and len(fake.attachment_updates) == 1


@pytest.mark.parametrize('error_kind', ['response_lost', 'internal_error'])
def test_explicit_retry_recovers_lost_upload_token_without_duplicate_cell_attachments(setup, monkeypatch, error_kind):
    db, fake = setup
    fake.seed('r1', '新参数图', 'old')
    task = create(db, all_records=False, record_ids=['r1'])
    if error_kind == 'response_lost':
        fake.fail_upload_after = True
    else:
        from components.lark_client import LarkApiError
        upload = fake.upload_attachment_image
        def internal_error(*args):
            upload(*args)
            raise LarkApiError('上传结果不明的内部错误', 1255001)
        monkeypatch.setattr(fake, 'upload_attachment_image', internal_error)
    first = approve_publish(db, task, ['r1'])
    assert first['records'][0]['status'] == 'publish_failed'
    assert fake.records[0]['fields']['新参数图'][0]['file_token'] == 'old'
    assert first['records'][0]['attachment_write']['uploads']
    if error_kind == 'internal_error':
        monkeypatch.setattr(fake, 'upload_attachment_image', upload)
    service.reserve(db, task, 'publish', ['r1'], {'r1': 1})
    service.run_operation(task)
    record = service._load(db, task)['records'][0]
    assert record['status'] == 'published' and record['warnings']
    assert len(fake.uploads) == 3 and len(fake.attachment_updates) == 1
    assert len(fake.records[0]['fields']['新参数图']) == 1
    assert next(iter(record['attachment_write']['uploads'].values()))['attempts'] == 2


def test_definite_upload_rejection_retries_only_remaining_files(setup, monkeypatch):
    from components.lark_client import LarkApiError
    db, fake = setup
    task = create(db, all_records=False, record_ids=['r1'])
    state = service._load(db, task)
    record = state['records'][0]
    record['test_pages'] = 3
    service._prepare(db, state, record)
    service._save(db, task, state)
    upload, failed = fake.upload_attachment_image, []
    def reject_second(*args):
        if len(fake.uploads) == 1 and not failed:
            failed.append(True)
            raise LarkApiError('明确限流拒绝', 1254290)
        return upload(*args)
    monkeypatch.setattr(fake, 'upload_attachment_image', reject_second)
    first = approve_publish(db, task, ['r1'])
    assert first['records'][0]['status'] == 'publish_failed' and not fake.attachment_updates
    service.reserve(db, task, 'publish', ['r1'], {'r1': 1})
    service.run_operation(task)
    assert service._load(db, task)['records'][0]['status'] == 'published'
    assert len(fake.uploads) == 4 and len(fake.attachment_updates) == 1


@pytest.mark.parametrize('change', ['parameter', 'attachment', 'image', 'field_type'])
def test_changes_during_upload_stop_attachment_replacement(setup, monkeypatch, change):
    db, fake = setup
    fake.seed('r1', '新参数图', 'old')
    fake.seed('r1', '图片｜技术参数', 'old-input')
    task = create(db, all_records=False, record_ids=['r1'])
    upload = fake.upload_attachment_image
    def change_parameter(*args):
        token = upload(*args)
        if change == 'parameter':
            fake.records[0]['fields']['技术参数.基本信息.品牌'] = '人工修改'
        elif change == 'attachment':
            fake.records[0]['fields']['图片｜技术参数'] = [{'file_token': 'manual'}]
        elif change == 'image':
            Path(args[-1]).write_bytes(png('black'))
        else:
            next(f for f in fake.schemas if f['name'] == '新参数图')['type'] = 'text'
        return token
    monkeypatch.setattr(fake, 'upload_attachment_image', change_parameter)
    result = approve_publish(db, task, ['r1'])
    assert result['records'][0]['status'] == 'publish_failed'
    assert not fake.attachment_updates
    assert fake.records[0]['fields']['新参数图'][0]['file_token'] == 'old'


def test_grouped_attachment_write_reduces_read_calls_vs_legacy(setup, monkeypatch, tmp_path):
    db, fake = setup
    first = create(db, all_records=False, record_ids=['r1'])
    second = create(db, all_records=False, record_ids=['r2'])
    for task in (first, second):
        state = service._load(db, task)
        record = state['records'][0]
        state['request']['image_source_mode'] = 'extract'
        record['extracted'] = True
        for index, (anchor, color) in enumerate([('技术参数', 'green'), ('技术参数.基本信息', 'blue')]):
            path = tmp_path / f'crop{index}.png'
            path.write_bytes(png(color))
            record['assets'].append({'id': str(index), 'origin': 'extracted', 'decision': 'keep',
                                     'anchor': anchor, 'path': str(path)})
        service._render(record, {}, service._root(task) / record['record_id'])
        service._save(db, task, state)
    legacy_writeback(db, first)
    counts, get = [], fake.get_record
    def counted(*args, **kwargs):
        counts.append(True)
        return get(*args, **kwargs)
    monkeypatch.setattr(fake, 'get_record', counted)
    assert approve_publish(db, first, ['r1'])['records'][0]['status'] == 'published'
    legacy_reads, legacy_uploads = len(counts), len(fake.uploads)
    counts.clear()
    assert approve_publish(db, second, ['r2'])['records'][0]['status'] == 'published'
    assert legacy_uploads == len(fake.uploads) - legacy_uploads == 4
    assert legacy_reads == 27 and len(counts) == 1
    assert len(fake.attachment_updates) == 1


def test_primary_order_override_is_task_local_and_preserves_internal_order(setup, monkeypatch):
    db, _ = setup
    paths = ['接口说明.光接口参数.光接口', '技术参数.物理特性.尺寸',
             '技术参数.基本信息.名称', '接口说明.电源接口参数.AC']
    state = {'base_token': 'base', 'table_id': 'table', 'columns': paths, 'records': [
        {'record_id': 'r1', 'sku': 's1', 'values': dict.fromkeys(paths, 'value')} ]}
    def order(_db, records, *_args):
        for record in records:
            record['ordered_paths'] = list(paths)
    monkeypatch.setattr(service.detail, '_generation_order', order)
    monkeypatch.setattr('features.parameter_extraction.source_originals.find_original_markdown', lambda _: None)
    state['primary_order_override'] = ['技术参数', '接口说明']
    assert service._batch_order(db, state)[1]['r1'] == [paths[1], paths[2], paths[0], paths[3]]
    state.pop('primary_order_override')
    assert service._batch_order(db, state)[1]['r1'] == paths


def test_combined_crop_edits_preserve_corrections_and_confirm_duplicate_heading(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    service._save(db, task, state)
    revision = state["records"][0]["revision"]
    service.crop_record(db, task, "r1", {"revision": revision, "box": [0, 0, 80, 80], "anchor": "技术参数"})
    service.run_operation(task)
    before = copy.deepcopy(service._load(db, task)["records"][0])
    asset = before["assets"][0]
    service.edit_record(db, task, "r1", {"revision": before["revision"],
        "crops": [{"asset_id": asset["id"], "box": [0, 20, 80, 90], "anchor": "技术参数.技术参数"},
                  {"box": [0, 0, 80, 60], "anchor": "技术参数"}],
        "images": [{"id": asset["id"], "anchor": "技术参数.技术参数", "decision": "keep"}]})
    service.run_operation(task)
    after = service._load(db, task)["records"][0]
    assert len(after["assets"]) == 2
    assert after["assets"][0]["source_box"] == [0, 20, 80, 90]
    assert after["assets"][0]["anchor"] == "技术参数.技术参数"
    assert after["assets"][1]["source_box"] == [0, 0, 80, 60]
    assert after["source_structure"]["技术参数.技术参数"] is True
    assert after["values"] == before["values"]
    assert after["revision"] == before["revision"] + 1
    assert "技术参数.技术参数" in service.public_review(db, task)["records"][0]["field_options"]
    assert not fake.creates and not fake.uploads


def test_technical_screenshot_prefers_unique_manually_adjusted_crop(tmp_path):
    paths = [tmp_path / name for name in ('main.png', 'automatic.png', 'manual.png')]
    for path in paths:
        path.write_bytes(png())
    main = {'id': 'main', 'origin': 'extracted', 'source_kind': service.MAIN_PNG_KIND,
            'anchor': '技术参数', 'decision': 'keep', 'path': str(paths[0])}
    automatic = {'id': 'auto', 'origin': 'extracted', 'anchor': '技术参数', 'decision': 'keep',
                 'path': str(paths[1]), 'source_box': [0, 0, 10, 10]}
    manual = {**automatic, 'id': 'manual', 'path': str(paths[2]), 'manual_technical_bounds': True}
    record = {'technical_image_mode': 'screenshot', 'assets': [main, automatic, manual]}
    assert service._technical_asset(record)['id'] == 'manual'
    assert [a['id'] for a in service._included_assets(record)] == ['manual']


def test_new_technical_bounds_with_existing_png_restore_screenshot_and_measurement(setup):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    state["technical_image_default"] = "screenshot"
    record = state["records"][0]
    image = Image.new("RGB", (80, 100), "white")
    image.paste("navy", (10, 15, 70, 55))
    image.save(record["original"])
    png_path = Path(record["original"]).with_name("main.png")
    png_path.write_bytes(png())
    record.update(extracted=True, technical_image_mode="screenshot", main_png_missing_crop=True,
                  manifest={"crops": [], "detections": [], "uncovered_images": []}, assets=[{
                      "id": "main-png", "origin": "extracted", "source_kind": service.MAIN_PNG_KIND,
                      "anchor": "技术参数", "field_name": "图片｜技术参数", "title": "技术参数",
                      "path": str(png_path), "decision": "keep", "source_box": None,
                      "reference_height": None, "measurement_version": service.MAIN_PNG_MEASUREMENT_VERSION,
                      "caption_warning": "技术参数原截图归属不明确，请核对透图及原图注",
                  }])
    service._save(db, task, state)
    before = copy.deepcopy(record["values"])
    crop = {"anchor": "技术参数", "technical_bounds": True, "box": [0, 5, 80, 90]}
    with pytest.raises(ValueError, match="绿框"):
        service.edit_record(db, task, "r1", {"revision": record["revision"], "crops": [crop]})
    service.edit_record(db, task, "r1", {"revision": record["revision"], "crops": [
        {**crop, "device_box": [10, 15, 70, 55]}]})
    service.run_operation(task)
    saved = service._load(db, task)["records"][0]
    assert saved["status"] == "needs_review", saved["issues"]
    assert saved["values"] == before
    main, manual = saved["assets"]
    assert main["path"] == str(png_path) and main["reference_height"] == 400
    assert manual["manual_technical_bounds"] and manual["device_box"] == [10, 15, 70, 55]
    assert next(service._included_assets(saved))["path"] == manual["device_crop"]
    with Image.open(manual["device_crop"]) as cropped, Image.open(record["original"]) as source:
        assert cropped.tobytes() == source.convert("RGB").crop((0, 15, 80, 55)).tobytes()
    assert not fake.creates and not fake.uploads and not fake.text_writes


@pytest.mark.parametrize('anchor', ['技术参数', '技术参数.线稿图'])
def test_technical_bounds_save_device_pixels_and_captions_at_original_heading(setup, anchor):
    db, fake = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    service._save(db, task, state)
    service.crop_record(db, task, "r1", {"revision": state["records"][0]["revision"],
                                      "box": [0, 5, 80, 95], "anchor": anchor})
    service.run_operation(task)
    state = service._load(db, task)
    record = state["records"][0]
    original = Image.new("RGB", (80, 100), "white")
    original.paste("navy", (10, 15, 70, 55))
    original.save(record["original"])
    ocr = Path(record["original"]).with_name("ocr.json")
    ocr.write_text(json.dumps([{"text": "尺寸：40 mm", "bbox": [20, 60, 60, 69], "confidence": 0.99},
                               {"text": "备注：仅供参考", "bbox": [20, 75, 60, 84], "confidence": 0.99}]), encoding="utf-8")
    record["manifest"]["ocr_path"] = str(ocr)
    service._save(db, task, state)
    asset_id = record["assets"][0]["id"]
    crop = {"asset_id": asset_id, "anchor": anchor, "technical_bounds": True}
    service.edit_record(db, task, "r1", {"revision": record["revision"], "crops": [
        {**crop, "box": [0, 5, 80, 95], "device_box": [10, 15, 70, 55]}]})
    service.run_operation(task)
    first = service._load(db, task)["records"][0]
    assert [line["text"] for line in first["assets"][0]["captions"]] == ["尺寸：40 mm", "备注：仅供参考"]
    service.edit_record(db, task, "r1", {"revision": first["revision"], "crops": [
        {**crop, "box": [0, 5, 80, 72]}]})
    service.run_operation(task)
    saved = service._load(db, task)["records"][0]
    [asset] = saved["assets"]
    [screenshot] = service._included_assets(saved)
    assert asset["id"] == asset_id and asset["anchor"] == anchor
    assert saved.get('manual_image_headings', []) == ([] if anchor == '技术参数' else [anchor])
    assert asset["source_box"] == [0, 5, 80, 72]
    assert asset["device_box"] == [10, 15, 70, 55]
    assert [line["text"] for line in asset["captions"]] == ["尺寸：40 mm"]
    with Image.open(screenshot["path"]) as device, Image.open(record["original"]) as source:
        expected = (0, 15, 80, 55) if anchor == '技术参数' else (0, 5, 80, 72)
        assert device.size == (80, expected[3] - expected[1])
        assert device.tobytes() == source.crop(expected).tobytes()
    assert saved["values"] == record["values"]
    assert not fake.uploads and not fake.text_writes


def test_technical_bounds_allow_unlocked_width(setup):
    db, _ = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    record = state["records"][0]
    image = Image.new("RGB", (80, 100), "white")
    image.paste("navy", (20, 15, 60, 55))
    image.save(record["original"])
    crop = {"anchor": "技术参数", "technical_bounds": True, "fixed_width": False,
            "box": [10, 5, 70, 90], "device_box": [20, 15, 60, 55]}
    with pytest.raises(ValueError, match="绿框"):
        service._apply_crop(db, state, record, {**crop, "device_box": [5, 15, 60, 55]}, validate_only=True)
    service._apply_crop(db, state, record, crop)
    asset = record["assets"][-1]
    with Image.open(asset["original_crop"]) as blue, Image.open(asset["device_crop"]) as green, Image.open(record["original"]) as source:
        assert blue.tobytes() == source.convert("RGB").crop((10, 5, 70, 90)).tobytes()
        assert green.tobytes() == source.convert("RGB").crop((20, 15, 60, 55)).tobytes()


def test_screenshot_height_preview_and_save(setup):
    db, _ = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    record = state["records"][0]
    record["technical_image_mode"] = "screenshot"
    service._apply_crop(db, state, record, {"anchor": "技术参数", "technical_bounds": True,
        "fixed_width": False, "box": [10, 5, 70, 90], "device_box": [20, 15, 60, 55]})
    service._save(db, task, state)
    preview = service.preview_main_png_height(db, task, "r1", record["revision"], screenshot=True)
    assert preview["max_height"] == 800 and preview["crop"] is None
    assert "pdg-device-crop" in preview["html"]
    with pytest.raises(ValueError, match="高度"):
        service.save_main_png_height(db, task, "r1", record["revision"], 801, screenshot=True)
    service.save_main_png_height(db, task, "r1", record["revision"], 300, screenshot=True)
    saved = service._load(db, task)["records"][0]
    asset = service._technical_asset(saved)
    assert asset["screenshot_display_height"] == 300
    product, template, _ = service._batch_render_input(saved, saved["template"])
    html = service.PageRenderer().html(product, template).html
    assert "height:300px" in html


def test_combined_crop_edits_validate_every_box_before_writing(setup):
    db, _ = setup
    task = create(db, all_records=False, record_ids=["r1"])
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    service._save(db, task, state)
    before = copy.deepcopy(service._load(db, task))
    with pytest.raises(ValueError):
        service.edit_record(db, task, "r1", {"revision": state["records"][0]["revision"], "crops": [
            {"box": [0, 0, 80, 80], "anchor": "技术参数"},
            {"box": [0, 0, 999, 999], "anchor": "技术参数"}]})
    assert service._load(db, task) == before
    assert list((service._root(task)/"r1").glob("manual-*.png")) == []


def test_source_discard_is_record_local_and_reversible(setup):
    db, fake = setup
    task = create(db)
    state = service._load(db, task)
    state["request"]["image_source_mode"] = "extract"
    row = state["records"][0]
    old_path = "商品参数.商品参数.品牌"
    row["historical_values"] = {old_path: ["BOYANG"]}
    service._save(db, task, state)
    service.crop_record(db, task, "r1", {"revision": row["revision"], "box": [0, 60, 80, 95], "anchor": "技术参数"})
    service.run_operation(task)
    before = service._load(db, task)
    row, other = before["records"]
    invalid = {"box": [0, 65, 80, 100], "source_paths": [old_path]}
    with pytest.raises(ValueError, match="部分重叠"):
        service.edit_record(db, task, "r1", {"revision": row["revision"], "source_exclusions": [invalid]})
    assert service._load(db, task) == before
    area = {"box": [0, 50, 80, 100], "source_paths": [old_path]}
    service.edit_record(db, task, "r1", {"revision": row["revision"], "source_exclusions": [area]})
    service.run_operation(task)
    discarded, untouched = service._load(db, task)["records"]
    assert discarded["assets"][0]["decision"] == "exclude"
    assert discarded["values"] == row["values"] and discarded["field_decisions"] == row["field_decisions"]
    assert untouched == other and not fake.text_writes
    service.edit_record(db, task, "r1", {"revision": discarded["revision"], "source_exclusions": []})
    service.run_operation(task)
    restored = service._load(db, task)["records"][0]
    assert not restored["source_exclusions"] and restored["assets"][0]["decision"] == "keep"


@pytest.mark.parametrize('safe,manual', [(False, False), (True, False), (False, True)])
def test_technical_section_uses_full_picture_when_auto_split_is_unsafe(tmp_path, safe, manual):
    full, device = tmp_path / 'full.png', tmp_path / 'device.png'
    full.write_bytes(png())
    device.write_bytes(png('blue'))
    asset = {'id': 'photo', 'origin': 'extracted', 'decision': 'keep', 'anchor': '技术参数.产品图(mm)',
             'path': str(full), 'original_crop': str(full), 'device_crop': str(device),
             'manual_technical_bounds': manual, 'captions': [{'text': '备注：以实物为准'}]}
    record = {'assets': [asset], 'technical_image_mode': 'screenshot', 'manifest': {'crops': [
        {'crop_path': str(full), 'device_crop': str(device), 'caption_split_safe': safe},
    ]}}

    [included] = service._included_assets(record)
    assert included['path'] == str(device if safe or manual else full)
    assert included['captions'] == (asset['captions'] if safe or manual else [])
    assert asset['captions'] == [{'text': '备注：以实物为准'}]
    assert asset['path'] == str(full)


def test_configured_technical_sections_render_devices_without_extra_primary_png(setup, monkeypatch):
    db, fake = setup
    anchors = ['技术参数.产品图(mm)', '技术参数.线稿图']

    class Extractor:
        def extract(self, original, columns, output_dir, mappings, **kwargs):
            output_dir.mkdir()
            crops = []
            for index, anchor in enumerate(anchors):
                path, device = output_dir / f'{index}.png', output_dir / f'{index}-device.png'
                path.write_bytes(png())
                device.write_bytes(png('blue'))
                box = [0, 5 + index * 45, 80, 45 + index * 45]
                crops.append({'crop_path': str(path), 'device_crop': str(device), 'device_box': [0, box[1], 80, box[3] - 10],
                              'anchor_path': anchor, 'mapping_source': 'minor_image_rule', 'start_text': anchor,
                              'source_leading_image': True,
                              'score': 1, 'source_box': box, 'figure': {'boxes': []}, 'caption_split_safe': True,
                              'captions': [{'text': '备注：仅供参考'}] if index else []})
            return {'crops': crops, 'annotated_path': original, 'source_structure': {}, 'detections': [],
                    'unresolved_crop_count': 0, 'extraction_version': service.EXTRACTION_VERSION}

    monkeypatch.setattr(service, 'VisualAttachmentExtractor', lambda **_: Extractor())
    monkeypatch.setattr(service, 'prepare_main_png', lambda *_a, **_k: pytest.fail('图片二级已明确归属，不应再补一级透图'))
    task = create(db, image_source_mode='extract', all_records=False, record_ids=['r1'])
    state = service._load(db, task)
    record = state['records'][0]
    assert record['status'] == 'needs_review', (record['issues'], record['warnings'])
    assert [asset['anchor'] for asset in record['assets']] == anchors
    assert record['configured_image_headings'] == anchors
    assert not record['main_png_missing_crop']
    assert record['ordered_paths'][:2] == anchors
    assert all(asset['path'] == asset['device_crop'] for asset in service._included_assets(record))
    assert [line['text'] for line in record['assets'][1]['captions']] == ['备注：仅供参考']
    record['assets'].append({**record['assets'][0], 'id': 'old-png', 'anchor': '技术参数',
                             'source_kind': 'main_png', 'decision': 'exclude', 'source_box': [0, 0, 80, 4]})
    service._save(db, task, state)
    service.reserve(db, task, 'reextract', ['r1'], {'r1': record['revision']})
    service.run_operation(task)
    refreshed = service._load(db, task)['records'][0]
    assert refreshed['status'] == 'needs_review'
    included = list(service._included_assets(refreshed))
    assert [asset['anchor'] for asset in included] == anchors
    assert [Path(asset['device_crop']).name for asset in included] == ['0-device.png', '1-device.png']
    assert refreshed['values'] == record['values']
    assert not fake.creates and not fake.uploads and not fake.text_writes


def test_batch_reextract_redoes_automatic_images_and_preserves_manual_edits(setup, tmp_path, monkeypatch):
    db, fake = setup
    calls = []
    basic = "技术参数.基本信息"
    technical = "技术参数"
    boxes = [[0, 10, 80, 25], [0, 50, 80, 80]]

    class Extractor:
        def extract(self, original, columns, output_dir, mappings, **kwargs):
            calls.append(original)
            output_dir.mkdir()
            crops = []
            for index, box in enumerate(reversed(boxes) if len(calls) > 2 else boxes):
                path = output_dir / f"{index}.png"
                path.write_bytes(png())
                crops.append({"crop_path": str(path), "anchor_path": basic, "start_text": basic,
                              "score": 1, "source_box": box})
            original_crop = output_dir / "original-technical.png"
            original_crop.write_bytes(png())
            crops.append({"crop_path": str(original_crop), "anchor_path": technical, "start_text": technical,
                          "score": 1, "source_box": [0, 1, 80, 10], "caption_split_safe": True,
                          "figure": {"source_width": 80, "boxes": [{"box": [4, 2, 76, 9], "score": 1}]}})
            return {"annotated_path": crops[0]["crop_path"], "source_structure": {}, "crops": crops,
                    "extraction_version": service.EXTRACTION_VERSION}

    def prepare_png(source, path, *, source_copy):
        path.write_bytes(png())
        source_copy.write_bytes(path.read_bytes())
        return tmp_path / ("1.png" if len(calls) <= 2 else "2.png")

    monkeypatch.setattr(service, "VisualAttachmentExtractor", lambda **_: Extractor())
    monkeypatch.setattr(service, "prepare_main_png", prepare_png)
    monkeypatch.setattr(service, "_needs_main_png", lambda _record: True)
    task = create(db, image_source_mode="extract")
    state = service._load(db, task)
    first, second = state["records"]
    next(a for a in first["assets"] if a["id"] == "main-png")["display_height"] = 178
    service._apply_crop(db, state, first, {"anchor": basic, "asset_id": "crop-1", "box": boxes[0]})
    service._apply_edit(first, {"images": [{"id": "crop-2", "anchor": technical}]}, [basic, technical])
    service._save(db, task, state)
    manual = next(a["path"] for a in first["assets"] if a.get("manual") and a["title"] == "人工截图")
    original = first["original"]
    revisions = {row["record_id"]: row["revision"] for row in state["records"]}
    service.reserve(db, task, "reextract", ["r1", "r2"], revisions)
    service.run_operation(task)
    first, second = service._load(db, task)["records"]
    assert len(calls) == 4 and first["original"] == original
    assert first["revision"] == revisions["r1"] + 1
    assert first["status"] == "needs_review" and first["approved_revision"] is None
    assert second["revision"] == revisions["r2"] + 1
    main, retained, refreshed = first["assets"]
    assert main["source_name"] == "2.png" and main["display_height"] == 178
    assert retained["path"] == manual and retained["anchor"] == basic
    assert refreshed["source_box"] == boxes[1] and refreshed["anchor"] == basic
    assert refreshed["id"] == f"crop-r{first['revision']}-1"
    assert "reextract-" in first["generated"] and "reextract-" in first["annotated"]
    assert not fake.creates and not fake.uploads

    def fail_render(*_, **_options):
        raise ValueError("模拟新图渲染失败")

    monkeypatch.setattr(service, "_render", fail_render)
    service.reserve(db, task, "reextract", ["r1"], {"r1": first["revision"]})
    service.run_operation(task)
    after = service._load(db, task)["records"][0]
    assert after["status"] == "prepare_failed" and after["issues"] == ["模拟新图渲染失败"]
    assert after["assets"] == first["assets"] and after["generated"] == first["generated"]
    assert Path(after["generated"]).is_file()


def test_reextract_split_keeps_reviewed_crop_and_flags_new_candidates():
    anchor = "接口说明.接口说明"
    old = {"id": "crop-1", "origin": "extracted", "title": "接口说明", "anchor": anchor,
           "path": "old.png", "source_box": [0, 10, 800, 100], "decision": "keep",
           "reviewed_decision": True}
    new = [{**old, "id": f"new-{index}", "path": f"new-{index}.png", "source_box": box}
           for index, box in enumerate(([0, 10, 800, 50], [0, 60, 800, 100]))]
    record = {"assets": new, "manifest": {"crops": []}}
    service._carry_image_decisions(record, [old], {})
    assert [asset["decision"] for asset in record["assets"] if asset["id"].startswith("new-")] == ["pending", "pending"]
    assert next(asset for asset in record["assets"] if asset["id"] == "crop-1") == old


def test_batch_reextract_rejects_existing_attachment_mode(setup):
    db, _ = setup
    task = create(db)
    record = service._load(db, task)["records"][0]
    with pytest.raises(ValueError, match="已有附件模式不能重新提取图片"):
        service.reserve(db, task, "reextract", [record["record_id"]], {record["record_id"]: record["revision"]})
    assert service._load(db, task)["operation"] is None


def test_batch_record_template_save_updates_global_and_next_generation(setup, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.product_detail import router
    from database import get_db
    from features.product_detail.product_detail_service import _template_row, default_template

    db, fake = setup
    def load_template(session, *_):
        row = _template_row(session, "global")
        return {"template": json.loads(row.template_json) if row else default_template().to_dict(),
                "version": row.version if row else 0}

    monkeypatch.setattr(service.detail, "load_template", load_template)
    task = create(db, template_mode="category")
    before, other = service._load(db, task)["records"]
    service.review_action(db, task, ["r1"], "approve", {"r1": before["revision"]})
    path = f"/api/product-detail/batch/tasks/{task}/records/r1/template"
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        response = client.get(path, params={"revision": before["revision"]})
        assert response.status_code == 200, response.text
        draft = response.json()["template"]
        assert draft["sections"][0]["fields"][0]["key"] == "技术参数.基本信息.品牌"
        assert "BOYANG" in response.json()["html"]
        draft["scope_overrides"]["技术参数.基本信息"] = {"row": {"content_layout": {"compact": True, "max_per_row": 1}}}
        request = {"revision": before["revision"], "template": draft, "template_version": response.json()["template_version"]}
        response = client.post(path + "/preview", json=request)
        assert response.status_code == 200 and "--items-columns:1" in response.json()["html"]
        unchanged = service._load(db, task)["records"][0]
        assert unchanged["template"] == before["template"] and unchanged["status"] == "approved"

        response = client.post(path, json=request)
        assert response.status_code == 200, response.text
        assert client.post(path, json=request).status_code == 409
        updated, second = service._load(db, task)["records"]
        assert second == other
        assert updated["revision"] == before["revision"] + 1 and updated["status"] == "needs_review"
        assert updated["approved_revision"] is None
        assert updated["original"] == before["original"] and updated["assets"] == before["assets"]
        assert updated["values"] == before["values"] and updated["ordered_paths"] == before["ordered_paths"]
        assert updated["template"]["scope_overrides"]["技术参数.基本信息"]["row"]["content_layout"]["max_per_row"] == 1
        assert "template-review-" in updated["generated"] and Path(before["generated"]).is_file()
        assert not fake.creates and not fake.uploads
        service.reserve(db, task, "prepare", ["r2"], {"r2": second["revision"]})
        service.run_operation(task)
        regenerated = service._load(db, task)["records"][1]
        assert regenerated["template"] == updated["template"]
        assert regenerated["values"] == second["values"] and regenerated["assets"] == second["assets"]

        def fail_render(*_, **_options):
            raise ValueError("模拟渲染失败")

        monkeypatch.setattr(service, "_render", fail_render)
        draft["scope_overrides"]["技术参数.基本信息"]["row"]["content_layout"]["max_per_row"] = 2
        request["revision"] = updated["revision"]
        assert client.post(path, json=request).status_code == 409
        request["template_version"] = load_template(db)["version"]
        assert client.post(path, json=request).status_code == 200
        failed = service._load(db, task)["records"][0]
        assert failed["status"] == "prepare_failed"
        assert failed["template"] == updated["template"] and failed["generated"] == updated["generated"]


def test_batch_record_template_save_is_scoped_to_the_selected_record(setup, monkeypatch):
    db, _ = setup
    global_template = {"template": service.TemplateConfig().to_dict(), "version": 0}
    monkeypatch.setattr(service.detail, "load_template", lambda *_: global_template)
    task = create(db)
    before, other = service._load(db, task)["records"]
    draft = copy.deepcopy(before["template"])
    draft["canvas"]["margin_left"] = 41
    service.reserve_record_template(db, task, before["record_id"], before["revision"], draft,
                                    global_template["version"], scope="record")
    service.run_operation(task, {"template_saved": True})
    updated, second = service._load(db, task)["records"]
    assert second == other
    assert updated["revision"] == before["revision"] + 1 and updated["status"] == "needs_review"
    assert updated["template"]["canvas"]["margin_left"] == 41
    assert service.detail._template_row(db, "global") is None
    service.reserve(db, task, "prepare", [updated["record_id"]], {updated["record_id"]: updated["revision"]})
    service.run_operation(task)
    regenerated = service._load(db, task)["records"][0]
    assert regenerated["template"]["canvas"]["margin_left"] == 41


def test_confirm_main_png_effect_is_scoped_to_reason_and_revision(setup):
    db, fake = setup
    task = create(db)
    state = service._load(db, task)
    first, second = state["records"]
    for row in (first, second):
        row["assets"] = [{
            "id": "main-png", "origin": "extracted", "source_kind": "main_png", "anchor": "技术参数",
            "decision": "keep", "reference_height": 320, "reference_shape_mismatch": row is first,
            "path": row["original"], "measurement_version": service.MAIN_PNG_MEASUREMENT_VERSION,
        }]
        row["status"] = "blocked"
        row["issues"] = [service.MAIN_PNG_HEIGHT_ISSUE]
    service._save(db, task, state)
    revisions = {row["record_id"]: row["revision"] for row in state["records"]}

    shaped = service.public_review(db, task, status="png_shape_mismatch", selection_only=True)["records"]
    assert [row["record_id"] for row in shaped] == ["r1"]
    assert service.MAIN_PNG_SHAPE_ISSUE in shaped[0]["issues"]
    with pytest.raises(ValueError, match="当前版本没有这一项提示"):
        service.confirm_main_png_effect(db, task, ["r1", "r2"], revisions, "png_shape_mismatch")
    assert service._load(db, task)["records"][0] == first

    result = service.confirm_main_png_effect(db, task, ["r1", "r2"], revisions, "png_height_out_of_range")
    assert [(row["status"], row["issues"]) for row in result["records"]] == [
        ("blocked", [service.MAIN_PNG_SHAPE_ISSUE]), ("needs_review", []),
    ]
    saved = service._load(db, task)["records"][0]
    assert saved["assets"] == first["assets"] and saved["generated"] == first["generated"]
    assert saved["revision"] == first["revision"] and saved["approved_revision"] is None
    service.confirm_main_png_effect(db, task, ["r1"], revisions, "png_shape_mismatch")
    service.review_action(db, task, ["r1"], "approve", revisions)
    service.reserve(db, task, "prepare", ["r1"], revisions)
    service.run_operation(task)
    updated = service._load(db, task)["records"][0]
    assert updated["revision"] == revisions["r1"] + 1
    assert updated["issues"] == [service.MAIN_PNG_HEIGHT_ISSUE, service.MAIN_PNG_SHAPE_ISSUE]
    with pytest.raises(ValueError, match="版本或状态"):
        service.confirm_main_png_effect(db, task, ["r1"], revisions, "png_shape_mismatch")
    assert not fake.creates and not fake.uploads


def test_automatic_screenshot_writes_effect_warnings_but_keeps_attachment_conflicts_blocked(setup):
    db, fake = setup
    task = create(db)
    state = service._load(db, task)
    first, second = state["records"]
    for record in (first, second):
        record["assets"] = [{
            "id": "main-png", "origin": "extracted", "source_kind": "main_png", "anchor": "技术参数",
            "decision": "keep", "reference_height": 320, "reference_shape_mismatch": True,
            "path": record["original"],
        }]
        record.update(image_source_mode="extract", status="blocked", issues=service._issues(record))
    second["assets"].append({
        "id": "ambiguous", "anchor": "技术参数", "decision": "pending", "origin": "extracted", "path": second["original"],
    })
    second["issues"] = service._issues(second)
    service._save(db, task, state)
    assert not service.reserve_automatic_screenshot_publish(db, task)
    state["request"]["automatic_screenshot_writeback"] = True
    service._save(db, task, state)

    assert service.reserve_automatic_screenshot_publish(db, task)
    queued = service._load(db, task)
    assert queued["operation_ids"] == ["r1"]
    first, second = queued["records"]
    assert first["approved_revision"] == first["revision"]
    assert set(first["main_png_confirmation"]["issues"]) == {service.MAIN_PNG_HEIGHT_ISSUE, service.MAIN_PNG_SHAPE_ISSUE}
    assert second["status"] == "blocked"
    assert second["issues"] == ["图片归属或已有附件冲突未确认"]
    service.run_operation(task)
    assert [record["status"] for record in service._load(db, task)["records"]] == ["published", "blocked"]
    assert {record_id for record_id, _ in fake.attachment_updates} == {"r1"}
    assert not service.reserve_automatic_screenshot_publish(db, task)
