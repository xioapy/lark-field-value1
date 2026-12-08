"""Persistent preview batches and explicitly requested Feishu publication."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from sqlalchemy import func

from components.image_stitcher import ImageStitcher
from components.lark_client import LarkApiError, LarkClient
from config import settings
from database import SessionLocal
from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path
from schemas.task import TaskConfigSnapshot

from . import batch_service as batch
from . import batch_store, design_content, design_workbench, product_detail_service as detail, sku_batch_service
from .data_source import read_session
from .renderer import BrowserRenderSession, image_bytes, preview_metadata, save_thumbnail


log = logging.getLogger(__name__)
workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="parameter-gallery")
active: set[Path] = set()
publish_workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="parameter-gallery-publish")
publishing: set[Path] = set()
lock = threading.Lock()
draft_render_lock = threading.Lock()


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _root(task_id):
    try:
        if str(UUID(task_id)) != task_id:
            raise ValueError
    except ValueError:
        raise FileNotFoundError("缩略图任务不存在") from None
    return settings.TASKS_DIR / "parameter-galleries" / task_id


@contextmanager
def _database(root, *, create=False):
    path = root / "gallery.sqlite"
    if not create and not path.is_file():
        raise FileNotFoundError("缩略图任务不存在")
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def create(url, scope, *, extract_skus=None):
    task_id = str(uuid4())
    root = _root(task_id)
    root.mkdir(parents=True)
    if extract_skus:
        (root / "extract.json").write_text(_json(extract_skus), encoding="utf-8")
        (root / "automatic-writeback").touch()
    with _database(root, create=True) as db:
        db.executescript("""
            CREATE TABLE job (url TEXT, scope TEXT, targets INTEGER DEFAULT 0,
                              scanned INTEGER DEFAULT 0, ready INTEGER DEFAULT 0, error TEXT);
            CREATE TABLE sources (id TEXT PRIMARY KEY, name TEXT, view TEXT, data TEXT, warning TEXT);
            CREATE TABLE items (key TEXT PRIMARY KEY, source TEXT, record TEXT, thumb TEXT, jpg INTEGER,
                                error TEXT, version INTEGER UNIQUE);
        """)
        db.execute("INSERT INTO job (url, scope) VALUES (?, ?)", (url, scope))
    _schedule(root)
    return task_id


def _schedule(root):
    with lock:
        if root not in active:
            active.add(root)
            workers.submit(_run, root)


def status(task_id, since=0):
    root = _root(task_id)
    with _database(root) as db:
        db.execute("BEGIN")
        job = dict(db.execute("SELECT scope, targets, scanned, ready, error FROM job").fetchone())
        if (root / "extract.json").is_file():
            return _extraction_status(root, job)
        tables = [dict(row) for row in db.execute("SELECT id, name, view, warning, data IS NOT NULL AS fields_available FROM sources ORDER BY rowid")]
        has_publications = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'publications'").fetchone()
        publications = [dict(row) for row in db.execute("SELECT key, status, error FROM publications ORDER BY rowid")] if has_publications else []
        counts = dict(db.execute("""
            SELECT count(*) AS total, count(thumb) AS thumbnails, count(jpg) AS jpgs,
                   count(error) AS failed, coalesce(max(version), 0) AS version FROM items
        """).fetchone())
        changes = []
        drafts = ({row["key"]: {"thumb": json.loads(row["thumb"]), "version": row["image_version"]}
                   for row in db.execute("SELECT key, thumb, image_version FROM drafts WHERE thumb IS NOT NULL")}
                  if _has_table(db, "drafts") else {})
        for item in db.execute("SELECT * FROM items WHERE version > ? ORDER BY rowid", (since,)):
            record = json.loads(item["record"])
            changes.append({name: record[name] for name in ("sku", "product_name", "product_model", "record_id", "category")}
                           | {name: item[name] for name in ("key", "source", "jpg", "error")}
                           | {"thumb": json.loads(item["thumb"]) if item["thumb"] else None, "image_version": str(item["version"]),
                              **({"draft": drafts[item["key"]]} if item["key"] in drafts else {})})
    running = not job["error"] and (not job["ready"] or counts["jpgs"] + counts["failed"] < counts["total"])
    if running:
        _schedule(root)
    if any(row["status"] == "queued" for row in publications):
        _schedule_publish(root)
    return {**job, **counts, "running": running, "tables": tables, "records": changes, "publications": publications}


def _update(db, key, **values):
    assignments = "".join(f"{column} = ?, " for column in values)
    db.execute(f"""UPDATE items SET {assignments}
                version = (SELECT max(version) + 1 FROM items) WHERE key = ?""", (*values.values(), key))
    db.commit()


def _has_table(store, name):
    return store.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def retry(task_id, key):
    root = _root(task_id)
    with _database(root) as db:
        if (root / "extract.json").is_file():
            raise ValueError("请在关联的审核批次重试截图")
        item = db.execute("SELECT error FROM items WHERE key = ?", (key,)).fetchone()
        if item is None:
            raise FileNotFoundError("缩略图记录不存在")
        if item["error"]:
            _update(db, key, error=None)
    _schedule(root)


def regenerate(task_id, key):
    _regenerate(task_id, key=key)


def _regenerate(task_id, *, key=None, source=None):
    root = _root(task_id)
    if (root / "extract.json").is_file():
        raise ValueError("请在审核批次重新生成截图")
    with _database(root) as store:
        store.execute("CREATE TABLE IF NOT EXISTS rebuilds (key TEXT PRIMARY KEY)")
        store.execute("BEGIN IMMEDIATE")
        if not store.execute("SELECT ready FROM job").fetchone()[0]:
            raise ValueError("请等待本批预览读取完成")
        matches = [row["key"] for row in (store.execute("SELECT key FROM items WHERE key = ?", (key,)) if key is not None
                   else store.execute("SELECT key FROM items WHERE source = ?", (source,)))]
        if key is not None and not matches:
            raise FileNotFoundError("缩略图记录不存在")
        has_publications, has_drafts = _has_table(store, "publications"), _has_table(store, "drafts")
        for match in matches:
            if has_publications and store.execute("SELECT 1 FROM publications WHERE key = ? AND status = 'queued'", (match,)).fetchone():
                raise ValueError("该范围有记录正在写回成图，请在写回完成后刷新成图")
        for match in matches:
            if has_publications:
                store.execute("DELETE FROM publications WHERE key = ?", (match,))
            if has_drafts:
                store.execute("DELETE FROM drafts WHERE key = ?", (match,))
            store.execute("INSERT OR IGNORE INTO rebuilds VALUES (?)", (match,))
            store.execute("""UPDATE items SET thumb = NULL, jpg = NULL, error = NULL,
                          version = (SELECT max(version) + 1 FROM items) WHERE key = ?""", (match,))
    _schedule(root)


def edit_source(task_id, key):
    root = _root(task_id)
    if (root / "extract.json").is_file():
        raise ValueError("请在关联的审核批次编辑截图成图")
    with _database(root) as db:
        result = db.execute("""SELECT sources.data FROM sources JOIN items ON items.source = sources.id
                            WHERE items.key = ?""", (key,)).fetchone()
    if result is None:
        raise FileNotFoundError("缩略图记录不存在")
    return json.loads(result["data"])["request"]


def open_workbench(db, task_id, table_id, record_id):
    root = _root(task_id)
    if (root / "extract.json").is_file():
        raise ValueError("请在关联的审核批次编辑截图成图")
    with _database(root) as store:
        source = store.execute("SELECT name, data, warning FROM sources WHERE id = ?", (table_id,)).fetchone()
        if source is None or not source["data"]:
            raise FileNotFoundError("缩略图任务中的数据表不存在")
        state = json.loads(source["data"])
        snapshots = [json.loads(row["record"]) for row in store.execute(
            "SELECT record FROM items WHERE source = ? ORDER BY rowid", (table_id,))]
        records = [_workbench_record(record) for record in snapshots]
    result = {"source": state["request"], "table_name": source["name"], "records": records, "sample": None}
    if not record_id:
        return result
    index = next((i for i, record in enumerate(records) if record["record_id"] == record_id), None)
    if index is None:
        return result

    client = LarkClient()
    raw = client.get_record(state["base_token"], state["table_id"], record_id)
    _refresh_workbench_schema(state, raw.get("fields") or {}, client)
    identity = batch._source_identity(raw.get("fields") or {}, state["request"])
    snapshot = snapshots[index]
    if identity["sku"] == snapshot["sku"] and snapshot.get("category"):
        state["categories"] = {identity["sku"]: tuple(snapshot["category"])}
    records[index] = _workbench_record({**identity, "record_id": record_id})
    warnings = [source["warning"]] if source["warning"] else []
    result["sample"] = design_workbench.open_source_sample(
        db, state["request"], state, raw, client, download=_download(client, root), warnings=warnings,
    )
    return result


def _workbench_record(record):
    return {key: record[key] for key in ("record_id", "sku", "product_name", "product_model")}


def _refresh_workbench_schema(state, record_fields, client):
    old_fields = {field["id"]: batch._name(field) for field in state["schemas"]}
    if record_fields.keys() <= set(old_fields.values()):
        return
    old_parameters, _, _ = batch._parameter_columns(state["schemas"], state["request"])
    schemas = client.list_fields(state["base_token"], state["table_id"])
    renamed = {old_fields[field["id"]]: batch._name(field) for field in schemas if field["id"] in old_fields}
    new_parameters, _, _ = batch._parameter_columns(schemas, state["request"])
    paths_by_name = dict(new_parameters)
    path_map = {path: paths_by_name.get(renamed.get(name, name), path) for name, path in old_parameters}
    state["schemas"] = schemas
    state["view_fields"] = [renamed.get(name, name) for name in state["view_fields"]]
    for key in ("colored_paths", "reference_values"):
        state[key] = [path_map.get(path, path) for path in state.get(key, ())]


def file(task_id, key, kind, page):
    root = _root(task_id)
    if (root / "extract.json").is_file():
        return _extraction_file(root, key, kind, page)
    with _database(root) as db:
        item = db.execute("SELECT thumb, jpg, record FROM items WHERE key = ?", (key,)).fetchone()
        if item is None:
            raise FileNotFoundError("缩略图记录不存在")
        if kind == "draft":
            draft = db.execute("SELECT thumb FROM drafts WHERE key = ?", (key,)).fetchone() if _has_table(db, "drafts") else None
            thumb = draft["thumb"] if draft else None
        else:
            thumb = item["thumb"]
        count = item["jpg"] if kind == "jpg" else len(json.loads(thumb)["pages"]) if thumb else 0
    if not count or not 1 <= page <= count:
        raise FileNotFoundError("图片尚未生成")
    path = _record_folder(root, key) / f"{kind}-{page}.jpg"
    if not path.is_file():
        raise FileNotFoundError("图片文件已失效")
    return path, json.loads(item["record"])["sku"]


def _record_folder(root, key):
    return root / "images" / hashlib.sha256(key.encode()).hexdigest()


def update_draft(task_id, key, revision, token, *, enabled, rules=None, edit=None):
    root = _root(task_id)
    if (root / "extract.json").is_file():
        raise ValueError("截图审核任务通过审核页编辑")
    with _database(root) as store:
        item = store.execute("SELECT items.record, sources.data FROM items JOIN sources ON sources.id = items.source WHERE key = ?", (key,)).fetchone()
        if item is None:
            raise FileNotFoundError("缩略图记录不存在")
        state, record = json.loads(item["data"]), json.loads(item["record"])
        if design_workbench.sample_location(token) != (state["base_token"], state["table_id"], record["record_id"]):
            raise ValueError("当前工作台样品与缩略图记录不一致")
        store.execute("CREATE TABLE IF NOT EXISTS drafts (key TEXT PRIMARY KEY, revision INTEGER, thumb TEXT, image_version TEXT)")
        cursor = store.execute("""INSERT INTO drafts (key, revision) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET revision = excluded.revision WHERE excluded.revision > drafts.revision""",
                               (key, revision))
        if cursor.rowcount == 0:
            return False
        if not enabled:
            store.execute("UPDATE drafts SET thumb = NULL, image_version = NULL WHERE key = ?", (key,))
            _update(store, key)
            return True
        store.commit()
    with draft_render_lock, _database(root) as store:
        if not _current_draft(store, key, revision):
            return False
        with SessionLocal() as db, BrowserRenderSession() as session:
            product, template, _ = design_workbench.render_input(db, token, "sku", rules, edit=edit)
            pages = session.render_pages(product, template, scale=1)
        store.execute("BEGIN IMMEDIATE")
        if not _current_draft(store, key, revision):
            return False
        folder = _record_folder(root, key)
        folder.mkdir(parents=True, exist_ok=True)
        for index, page in enumerate(pages, 1):
            path = folder / f"draft-{index}.tmp.jpg"
            save_thumbnail(page.image, path)
            path.replace(folder / f"draft-{index}.jpg")
        thumb = {**preview_metadata(pages), "warnings": []}
        store.execute("UPDATE drafts SET thumb = ?, image_version = ? WHERE key = ?", (_json(thumb), str(revision), key))
        _update(store, key)
        return True


def _current_draft(store, key, revision):
    row = store.execute("SELECT revision FROM drafts WHERE key = ?", (key,)).fetchone()
    return row is not None and row["revision"] == revision


def _field_source(task_id, source):
    root = _root(task_id)
    if (root / "extract.json").is_file():
        raise ValueError("请在普通缩略图预览维护飞书字段")
    with _database(root) as store:
        row = store.execute("SELECT data FROM sources WHERE id = ?", (source,)).fetchone()
    if row is None or not row["data"]:
        raise FileNotFoundError("该数据表不在当前预览范围内")
    state = json.loads(row["data"])
    return SimpleNamespace(state=state, request=state["request"])


def table_fields(task_id, source):
    sample = _field_source(task_id, source)
    state = sample.state
    state["schemas"] = LarkClient().list_fields(state["base_token"], state["table_id"])
    return design_content.public_names(sample)


def plan_field_rename(task_id, source, path, name):
    sample = _field_source(task_id, source)
    state = sample.state
    state["schemas"] = LarkClient().list_fields(state["base_token"], state["table_id"])
    return design_content.save_name(sample, path, name, table_only=True)


def publish_field_rename(task_id, source, signature):
    sample = _field_source(task_id, source)
    design_content.publish_names(sample.state, signature)
    _regenerate(task_id, source=source)


def create_field(task_id, source, path, kind):
    state = _field_source(task_id, source).state
    parts = parse_parameter_path(path)
    if (kind == "attachment" and not 1 <= len(parts) <= 3) or (kind != "attachment" and len(parts) != 3):
        raise ValueError("参数值需要一级、二级和参数名称；图片需要一级至三级路径")
    name = (batch.IMAGE_PREFIX if kind == "attachment" else "") + serialize_parameter_path(parts)
    client = LarkClient()
    base, table = state["base_token"], state["table_id"]
    with batch._table_lock(state):
        fields = client.list_fields(base, table)
        if name.casefold() in {batch._name(field).casefold() for field in fields}:
            raise ValueError(f"数据表已有同名字段：{name}")
        client.create_fields(base, table, [{"name": name, "type": kind}])
        fields = client.list_fields(base, table)
        if name not in {batch._name(field) for field in fields}:
            raise ValueError("已提交建列，尚未回读到字段，请重新打开字段列表核对")
    return name


def queue_publish(task_id, keys):
    root = _root(task_id)
    if (root / "extract.json").is_file():
        raise ValueError("截图任务请使用关联批次的写回流程")
    with _database(root) as store:
        store.execute("""CREATE TABLE IF NOT EXISTS publications (
            key TEXT PRIMARY KEY, status TEXT, error TEXT, tokens TEXT, republish INTEGER NOT NULL DEFAULT 0)""")
        store.execute("BEGIN IMMEDIATE")
        if "republish" not in {column["name"] for column in store.execute("PRAGMA table_info(publications)")}:
            store.execute("ALTER TABLE publications ADD COLUMN republish INTEGER NOT NULL DEFAULT 0")
        for key in dict.fromkeys(keys):
            item = store.execute("SELECT jpg, error FROM items WHERE key = ?", (key,)).fetchone()
            if item is None or not item["jpg"] or item["error"]:
                raise ValueError("所选记录不在本任务中或正式 JPG 尚未完成")
            if _has_table(store, "drafts") and store.execute("SELECT 1 FROM drafts WHERE key = ? AND thumb IS NOT NULL", (key,)).fetchone():
                raise ValueError("所选记录仍显示草稿，请先确认字段并重新生成正式 JPG")
            store.execute("""INSERT INTO publications (key, status, error, tokens) VALUES (?, 'queued', NULL, '{}')
                ON CONFLICT(key) DO UPDATE SET status = 'queued', error = NULL,
                    republish = CASE WHEN publications.status = 'published' THEN 1 ELSE publications.republish END
                WHERE publications.status IN ('published', 'failed')""", (key,))
    _schedule_publish(root)


def _schedule_publish(root):
    with lock:
        if root not in publishing:
            publishing.add(root)
            publish_workers.submit(_run_publish, root)


def _run_publish(root):
    try:
        with _database(root) as store:
            client = LarkClient()
            while item := store.execute("""SELECT items.record, items.jpg, sources.data, publications.*
                    FROM publications JOIN items USING(key) JOIN sources ON sources.id = items.source
                    WHERE publications.status = 'queued' ORDER BY publications.rowid LIMIT 1""").fetchone():
                try:
                    _publish_record(root, store, client, item)
                    status, error = "published", None
                except (LarkApiError, OSError, TimeoutExpired, ValueError) as exc:
                    status, error = "failed", str(exc) if isinstance(exc, (ValueError, LarkApiError)) else "写回中断，请重试"
                except Exception:
                    log.exception("Gallery publication failed for %s", item["key"])
                    status, error = "failed", "写回失败，请重试"
                store.execute("UPDATE publications SET status = ?, error = ? WHERE key = ?", (status, error, item["key"]))
                store.commit()
    finally:
        with lock:
            publishing.discard(root)


def _publish_record(root, store, client, item):
    key = item["key"]
    state, record = json.loads(item["data"]), json.loads(item["record"])
    base, table, record_id = state["base_token"], state["table_id"], record["record_id"]
    folder = _record_folder(root, key)
    pages = [folder / f"jpg-{index}.jpg" for index in range(1, item["jpg"] + 1)]
    if not all(path.is_file() for path in pages):
        raise ValueError("成图文件已失效，请重新生成预览")
    full = pages[0]
    outputs = {}
    if len(pages) > 1:
        full = folder / "参数图.jpg"
        if not full.is_file():
            temporary = folder / "参数图.tmp.jpg"
            try:
                ImageStitcher().stitch_images(pages, temporary, subsampling=0)
                temporary.replace(full)
            finally:
                temporary.unlink(missing_ok=True)
        outputs = {f"参数图_第{index}页": path for index, path in enumerate(pages, 1)}
    outputs["新参数图"] = full
    journal = json.loads(item["tokens"])
    republish = "republish" in item.keys() and bool(item["republish"])
    if republish and not outputs.keys() <= journal.keys():
        raise ValueError("找不到上次写回的成图附件，请重新生成预览")

    def validate(schemas, desired):
        fields = client.get_record(base, table, record_id).get("fields") or {}
        batch._validate_inputs(state, record, fields, schemas)
        batch._validate_captions(record, fields, schemas, {})
        if not republish and desired and batch._attachment_matches(fields, desired):
            return True
        baseline = desired if republish else record["output_before"]
        for name in outputs.keys() | {batch._name(field) for field in schemas if batch.page_number(batch._name(field))}:
            if batch._tokens(fields.get(name)) != baseline.get(name, []):
                raise ValueError(f"飞书已有生成结果已变化：{name}，请重新生成预览")
        return False

    for name, path in outputs.items():
        if not 0 < path.stat().st_size <= 20 * 1024 * 1024:
            raise ValueError(f"{name}超过飞书附件上传大小限制或文件为空")
    with batch._table_lock(state):
        schemas = client.list_fields(base, table)
        existing = {batch._name(field): field for field in schemas}
        targets = outputs.keys() | {name for name in existing if batch.page_number(name)}
        invalid = sorted(name for name in targets & existing.keys() if not batch._is_attachment(existing[name]))
        if invalid:
            raise ValueError(f"飞书字段不是附件类型：{'、'.join(invalid)}")
        desired = {name: [journal[name]] if name in outputs else [] for name in targets} if outputs.keys() <= journal.keys() else {}
        if validate(schemas, desired):
            return
        missing = [name for name in outputs if name not in existing]
        if missing:
            client.create_fields(base, table, [{"name": name, "type": "attachment"} for name in missing])
        for name, path in outputs.items():
            if name not in journal:
                journal[name] = client.upload_attachment_image(base, path)
                store.execute("UPDATE publications SET tokens = ? WHERE key = ?", (_json(journal), key))
                store.commit()
        desired = {name: [journal[name]] if name in outputs else [] for name in targets}
        if validate(client.list_fields(base, table), desired):
            return
        client.update_attachment_fields(base, table, record_id, {
            name: [{"file_token": token} for token in tokens] for name, tokens in desired.items()
        })
        for delay in (0, 1, 2, 4):
            if delay:
                time.sleep(delay)
            fields = client.get_record(base, table, record_id).get("fields") or {}
            if batch._attachment_matches(fields, desired):
                return
        raise ValueError("未能回读验证飞书附件，请重试写回")


def _linked_batches(db, task_id):
    snapshot = TaskConfigSnapshot
    return [batch_id for batch_id, in db.query(snapshot.task_id).filter(
        snapshot.task_type == batch.TASK_TYPE,
        func.json_extract(snapshot.config_json, "$.design_gallery_id") == task_id,
    ).order_by(snapshot.id)]


def _run_extraction(root, store, db, job):
    batches = _linked_batches(db, root.name)
    automatic = (root / "automatic-writeback").is_file()
    if not batches:
        skus = json.loads((root / "extract.json").read_text(encoding="utf-8"))
        request = {
            "lark_url": job["url"], "lookup_scope": job["scope"], "sku_text": "\n".join(skus),
            "sku_field": "商品编号", "name_field": "商品名称", "model_field": "型号",
            "data_source": "main", "image_source_mode": "extract", "design_gallery_id": root.name,
            "automatic_screenshot_writeback": automatic,
        }
        checked, sources = sku_batch_service.inspect(request)
        missing = [item["sku"] for item in checked["items"] if item["status"] == "missing"]
        ambiguous = [item["sku"] for item in checked["items"] if item["status"] == "ambiguous"]
        if missing or ambiguous:
            problems = []
            if missing:
                problems.append("未找到 SKU：" + "、".join(missing))
            if ambiguous:
                problems.append("SKU 重复命中，请使用具体数据表链接：" + "、".join(ambiguous))
            raise ValueError("；".join(problems))
        for source in sources:
            if not source["available_views"]:
                raise ValueError(f'{source["table_name"]}没有可用的表格视图')
            source["color_view_id"] = source["color_view_id"] or source["available_views"][0]["id"]
        batches = [task["id"] for task in sku_batch_service.create_matched_tasks(db, request, sources)]
        store.execute("UPDATE job SET targets = ?, scanned = ?", (checked["scanned_table_count"],) * 2)
        store.commit()
    for batch_id in batches:
        if batch_store.metadata(db, batch_id)["operation"] == "prepare":
            batch.run_operation(batch_id)
        if automatic and batch.reserve_automatic_screenshot_publish(db, batch_id):
            batch.run_operation(batch_id)
    store.execute("UPDATE job SET ready = 1")
    store.commit()


def _extraction_status(root, job):
    tables = []
    records = []
    processing = False
    with SessionLocal() as db:
        for batch_id in _linked_batches(db, root.name):
            state = batch_store.metadata(db, batch_id)
            tables.append({"id": state["table_id"], "name": state["table_name"], "view": "",
                           "warning": state.get("error"), "batch_id": batch_id})
            processing |= bool(state.get("operation"))
            for row in batch_store.gallery_records(db, batch_id):
                thumb = row["preview"]
                if thumb:
                    thumb.pop("files")
                    thumb["warnings"] = [*(row.get("issues") or []), *(row.get("warnings") or [])]
                failed = row["status"] == "prepare_failed"
                records.append({key: row[key] for key in ("sku", "product_name", "product_model", "record_id", "category")}
                               | {"key": f'{batch_id}:{row["record_id"]}', "source": state["table_id"],
                                  "batch_id": batch_id, "review_status": row["status"],
                                  "image_version": row["generated_at"], "thumb": thumb,
                                  "jpg": len(row["pages"]) if thumb else None,
                                  "error": "；".join(row.get("issues") or ["截图失败"]) if failed else None})
    if not job["ready"] and not job["error"]:
        _schedule(root)
    return {**job, "image_source_mode": "extract", "automatic_writeback": (root / "automatic-writeback").is_file(),
            "running": not job["error"] and (not job["ready"] or processing),
            "total": len(records), "thumbnails": sum(row["thumb"] is not None for row in records),
            "jpgs": sum(row["jpg"] is not None for row in records), "failed": sum(row["error"] is not None for row in records),
            "version": 0, "tables": tables, "records": records}


def _extraction_file(root, key, kind, page):
    batch_id, _, record_id = key.partition(":")
    with SessionLocal() as db:
        if batch_id not in _linked_batches(db, root.name):
            raise FileNotFoundError("截图批次不存在")
        records = batch_store.records(db, batch_id, [record_id])
        if not records:
            raise FileNotFoundError("截图记录不存在")
        record, = records
        files = record["pages"] if kind == "jpg" else (record.get("gallery_preview") or {}).get("files", [])
        if not 1 <= page <= len(files):
            raise FileNotFoundError("截图成图尚未生成")
        path = Path(files[page - 1]).resolve()
        if not path.is_relative_to(batch._root(batch_id).resolve() / record_id) or not path.is_file():
            raise FileNotFoundError("截图成图文件已失效")
        return path, record["sku"]


def _view_source(client, job, base, table, categories):
    table_id = table.get("table_id") or table.get("id")
    schemas = client.list_fields(base, table_id)
    names = {batch._name(field) for field in schemas}
    sku_field = next((name for name in ("商品编号", "SKU", "sku", "产品编号", "存货编码") if name in names), "")
    if not sku_field:
        raise ValueError("缺少商品编号字段")
    for view in client.list_views(base, table_id):
        if view.get("view_type", view.get("type")) != "grid":
            continue
        view_id = view.get("view_id") or view.get("id")
        try:
            view_fields = detail.view_field_order(client, job["url"], base, table_id, view_id)
            break
        except (LarkApiError, TimeoutExpired):
            continue
    else:
        raise ValueError("没有可读的表格视图")
    request = {
        "lark_url": job["url"], "table_id": table_id, "view_id": view_id, "sku_field": sku_field,
        "name_field": next((name for name in ("商品名称", "产品名称", "商品名") if name in names), ""),
        "model_field": next((name for name in ("型号", "产品型号", "商品型号") if name in names), ""),
        "data_source": "main", "record_scope": "table", "image_source_mode": "existing",
    }
    parameters, _, invalid = batch._parameter_columns(schemas, request)
    if invalid:
        raise ValueError(f"非法参数列：{invalid[0]}")
    raw = client.list_records(base, table_id)
    warning = ""
    try:
        colors = detail._colored_parameter_paths(client, job["url"], base, table_id, view_id, schemas, parameters)
    except (LarkApiError, TimeoutExpired):
        colors = []
        warning = "无法读取视图整列填色，已按字段生成"
    inputs = [batch._name(field) for field in schemas if batch._is_attachment(field) and not batch.is_output(batch._name(field))]
    state = {"base_token": base, "table_id": table_id, "view_id": view_id, "request": request,
             "schemas": schemas, "columns": [path for _, path in parameters], "colored_paths": colors,
             "view_fields": view_fields, "reference_values": detail._reference_only_parameters(raw, parameters)}
    selected = [row for row in raw if batch._source_identity(row.get("fields") or {}, request)["sku"]]
    records = batch._freeze_records(selected, state, request, parameters, inputs, categories)
    if not records:
        warning = "此表暂无带商品编号的 SKU"
    return state, records, view.get("view_name") or view.get("name") or view_id, warning


def _download(client, root):
    cache = root / "attachments"
    cache.mkdir(exist_ok=True)
    saved = {path.stem: path for path in cache.iterdir() if path.is_file()}

    def fetch(base, table, record, tokens, _):
        paths = []
        for token in tokens:
            target = cache / hashlib.sha256(token.encode()).hexdigest()
            cached = saved.get(target.name)
            if cached:
                paths.append(str(cached))
                continue
            try:
                with TemporaryDirectory(dir=cache, ignore_cleanup_errors=True) as folder:
                    path, = client.download_record_attachments(base, table, record, [token], folder)
                    path = Path(path)
                    target = target.with_suffix(path.suffix or ".png")
                    path.replace(target)
                saved[target.stem] = target
                paths.append(str(target))
            except (LarkApiError, TimeoutExpired, OSError, ValueError):
                paths.append(None)
        return paths

    return fetch


def _render(db, session, client, root, store, state, item, download, global_template, templates, categories):
    record = json.loads(item["record"])
    key = item["key"]
    folder = _record_folder(root, key)
    folder.mkdir(parents=True, exist_ok=True)
    try:
        warnings = design_workbench.prepare_existing_record(db, {**state, "categories": categories}, record,
                                                            folder, client, download=download)
        layout = batch._attachment_layout(record) or {}
        template = detail.generation_design_template(db, record, global_template, templates,
            base_token=state["base_token"], table_id=state["table_id"])
        template = template or layout.get("reference", {}).get("template") or global_template
        product, effective, _ = batch._batch_render_input(record, template)
        product.display_names = design_content.display_names(state, record["record_id"])
        pages = session.render_pages(product, effective, scale=1)
        preview = {**preview_metadata(pages), "warnings": warnings}
        for index, page in enumerate(pages, 1):
            save_thumbnail(page.image, folder / f"thumb-{index}.jpg")
        public_record = json.loads(item["record"])
        public_record["category"] = record["category"]
        _update(store, key, record=_json(public_record), thumb=_json(preview))
        (folder / "参数图.jpg").unlink(missing_ok=True)
        for index, page in enumerate(pages, 1):
            (folder / f"jpg-{index}.jpg").write_bytes(image_bytes(page.image, "jpg"))
        _update(store, key, jpg=len(pages), error=None)
    except Exception as error:
        log.exception("Gallery render failed for %s", key)
        _update(store, key, error=str(error) if isinstance(error, ValueError) else "图片生成失败，请重试")


def _run(root):
    try:
        with _database(root) as store, SessionLocal() as db, ExitStack() as stack:
            job = store.execute("SELECT * FROM job").fetchone()
            if (root / "extract.json").is_file():
                _run_extraction(root, store, db, job)
                return
            client = LarkClient()
            with read_session(db, "main") as read_db:
                categories = batch.effective_category_map(read_db)
            global_template = detail.load_template(db)["template"]
            templates = {}
            download = _download(client, root)
            session = None

            def refresh_sources():
                if not store.execute("SELECT 1 FROM sqlite_master WHERE name = 'rebuilds'").fetchone():
                    return
                sources = store.execute("""SELECT DISTINCT sources.* FROM sources JOIN items ON items.source = sources.id
                    JOIN rebuilds USING(key)""").fetchall()
                for source in sources:
                    keys = store.execute("SELECT items.* FROM items JOIN rebuilds USING(key) WHERE source = ?", (source["id"],)).fetchall()
                    try:
                        original = json.loads(source["data"])
                        refreshed, rows, view, warning = _view_source(client, job, original["base_token"], {"id": source["id"]}, categories)
                        current = {row["record_id"]: row for row in rows}
                        store.execute("UPDATE sources SET data = ?, view = ?, warning = ? WHERE id = ?",
                                      (_json(refreshed), view, warning, source["id"]))
                        for item in keys:
                            match = current.get(json.loads(item["record"])["record_id"])
                            _update(store, item["key"], **({"record": _json(match)} if match else {"error": "飞书记录已删除或没有 SKU"}))
                    except (LarkApiError, TimeoutExpired, ValueError) as exc:
                        for item in keys:
                            _update(store, item["key"], error=str(exc) if isinstance(exc, ValueError) else "无法重新读取飞书记录")
                    store.executemany("DELETE FROM rebuilds WHERE key = ?", [(item["key"],) for item in keys])
                    store.commit()

            def render_source(state):
                nonlocal session
                # 先发布每条轻量图和实际坐标，再用同一渲染结果编码正式 JPG。
                items = store.execute("SELECT * FROM items WHERE source = ? AND jpg IS NULL AND error IS NULL ORDER BY rowid",
                                      (state["table_id"],)).fetchall()
                if items and session is None:
                    session = stack.enter_context(BrowserRenderSession())
                for item in items:
                    _render(db, session, client, root, store, state, item, download, global_template, templates, categories)

            if not job["ready"]:
                resolved = client.resolve_url(job["url"])
                base = resolved.get("base_token") or resolved.get("app_token")
                if not base:
                    raise ValueError("链接没有指向可读的飞书多维表")
                tables = client.list_tables(base)
                if job["scope"] == "table" and tables:
                    target = resolved.get("table_id")
                    tables = [next((table for table in tables if (table.get("table_id") or table.get("id")) == target), tables[0])]
                store.execute("UPDATE job SET targets = ?", (len(tables),))
                store.commit()
                for table in tables:
                    table_id = table.get("table_id") or table.get("id")
                    existing = store.execute("SELECT data FROM sources WHERE id = ?", (table_id,)).fetchone()
                    if existing:
                        if existing["data"]:
                            render_source(json.loads(existing["data"]))
                        continue
                    name = table.get("name") or table_id
                    data, view = None, ""
                    try:
                        state, records, view, warning = _view_source(client, job, base, table, categories)
                        data = _json(state)
                        for record in records:
                            store.execute("""INSERT INTO items (key, source, record, version)
                                VALUES (?, ?, ?, (SELECT coalesce(max(version), 0) + 1 FROM items))""",
                                (f'{table_id}:{record["record_id"]}', table_id, _json(record)))
                    except (LarkApiError, TimeoutExpired, ValueError) as error:
                        warning = str(error) if isinstance(error, ValueError) else "无法读取该表，请检查飞书权限"
                    store.execute("INSERT INTO sources VALUES (?, ?, ?, ?, ?)", (table_id, name, view, data, warning))
                    store.execute("UPDATE job SET scanned = scanned + 1")
                    store.commit()
                    if data:
                        render_source(state)
                store.execute("UPDATE job SET ready = 1")
                store.commit()
            refresh_sources()
            for row in store.execute("SELECT data FROM sources WHERE data IS NOT NULL").fetchall():
                render_source(json.loads(row["data"]))
    except Exception as error:
        log.exception("Gallery task failed: %s", root.name)
        with _database(root) as store:
            store.execute("UPDATE job SET error = ?", (str(error) if isinstance(error, ValueError)
                          else "缩略图任务中断，请检查飞书授权或重新解析链接",))
    finally:
        with lock:
            active.discard(root)
