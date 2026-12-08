"""批次按记录持久化；列表及图片授权不读取其他SKU的大快照。"""
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from sqlalchemy import func
from schemas.task import Task, TaskConfigSnapshot, ProductDetailBatchState, ProductDetailBatchRecord


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def summary(record):
    return {key: record.get(key) for key in
            ("record_id", "sku", "product_model", "product_name", "status", "revision", "issues", "warnings", "image_source_mode", "queued_image_edit_at")}


def save(db, state, record=None, *, selected_only=False, commit=True):
    task_id = state["id"]
    metadata = {key: value for key, value in state.items() if key not in {"records", "ordering_records"}}
    row = db.get(ProductDetailBatchState, task_id)
    if row is None:
        row = ProductDetailBatchState(task_id=task_id)
        db.add(row)
    row.payload_json = _json(metadata)
    if not selected_only and record is None and "ordering_records" in state:
        row.ordering_json = _json(state["ordering_records"])
    items = [record] if record is not None else state["records"]
    positions = {item["record_id"]: index for index, item in enumerate(state["records"])} if not selected_only else {}
    for item in items:
        key = (task_id, item["record_id"])
        stored = db.get(ProductDetailBatchRecord, key)
        if stored is None:
            stored = ProductDetailBatchRecord(task_id=task_id, record_id=item["record_id"])
            db.add(stored)
        if not selected_only:
            stored.position = positions[item["record_id"]]
        stored.payload_json, stored.summary_json = _json(item), _json(summary(item))
    db.flush()
    counts = Counter(json.loads(value)["status"] for value, in db.query(
        ProductDetailBatchRecord.summary_json).filter_by(task_id=task_id).all())
    total = sum(counts.values())
    complete = total > 0 and sum(counts[key] for key in ("published", "excluded")) == total
    task = db.get(Task, task_id)
    task.status = "running" if state.get("operation") else "completed" if complete else "awaiting_review"
    task.updated_at = datetime.now()
    if task.status == "completed":
        task.completed_at = task.updated_at
    config = db.query(TaskConfigSnapshot).filter_by(task_id=task_id).one()
    config.summary_json = _json({"record_count": total, "operation": state.get("operation"),
                                "counts": dict(counts), "error": state.get("error", "")})
    if commit:
        db.commit()


def metadata(db, task_id):
    config = db.query(TaskConfigSnapshot).filter_by(task_id=task_id).first()
    task = db.get(Task, task_id)
    if task is None or config is None or config.task_type != "product_detail_batch":
        raise ValueError("批量参数图任务不存在")
    row = db.get(ProductDetailBatchState, task_id)
    if row is None:
        # 原JSON保留作备份；所有记录和公共配置在同一事务迁移。
        state = json.loads(Path(task.review_file).read_text(encoding="utf-8"))
        try:
            save(db, state)
        except Exception:
            db.rollback()
            raise
        row = db.get(ProductDetailBatchState, task_id)
    return {**json.loads(row.payload_json), "name": task.name}


def records(db, task_id, ids=None):
    query = db.query(ProductDetailBatchRecord.payload_json).filter_by(task_id=task_id)
    if ids is not None:
        query = query.filter(ProductDetailBatchRecord.record_id.in_(ids))
    return [json.loads(value) for value, in query.order_by(ProductDetailBatchRecord.position).all()]


def gallery_records(db, task_id):
    row = ProductDetailBatchRecord
    return [json.loads(summary) | {
        "category": json.loads(category or "[]"), "preview": json.loads(preview) if preview else None,
        "pages": json.loads(pages or "[]"), "generated_at": generated_at,
    } for summary, category, preview, pages, generated_at in db.query(
        row.summary_json, func.json_extract(row.payload_json, "$.category"),
        func.json_extract(row.payload_json, "$.gallery_preview"), func.json_extract(row.payload_json, "$.pages"),
        func.json_extract(row.payload_json, "$.generated_at"),
    ).filter_by(task_id=task_id).order_by(row.position)]


def image_queue_source(db, base, table, record_id, sku):
    state = ProductDetailBatchState
    record = ProductDetailBatchRecord
    return db.query(state.task_id).join(record, record.task_id == state.task_id).join(Task, Task.id == state.task_id).filter(
        record.record_id == record_id,
        func.json_extract(record.summary_json, "$.sku") == sku,
        func.json_extract(record.payload_json, "$.generated") != "",
        func.json_extract(record.summary_json, "$.status").not_in(("prepare_failed", "excluded")),
        func.json_extract(state.payload_json, "$.base_token") == base,
        func.json_extract(state.payload_json, "$.table_id") == table,
        func.coalesce(func.json_extract(state.payload_json, "$.trial_device_box_crop"), 0) == 0,
        func.json_extract(state.payload_json, "$.image_queue_signature").is_(None),
        func.json_extract(state.payload_json, "$.operation").is_(None),
    ).order_by(Task.created_at.desc(), Task.id.desc()).limit(1).scalar()


def latest_button_render(db, base, table, record_id, sku):
    state = ProductDetailBatchState
    record = ProductDetailBatchRecord
    rendered_at = func.json_extract(record.payload_json, "$.generated_at")
    return db.query(state.task_id).join(record, record.task_id == state.task_id).join(Task, Task.id == state.task_id).filter(
        record.record_id == record_id,
        func.json_extract(record.summary_json, "$.sku") == sku,
        func.json_extract(record.summary_json, "$.status").in_(("needs_review", "approved", "published")),
        func.json_extract(record.payload_json, "$.generated") != "",
        func.json_extract(state.payload_json, "$.base_token") == base,
        func.json_extract(state.payload_json, "$.table_id") == table,
        func.json_extract(state.payload_json, "$.image_queue_signature").isnot(None),
        func.json_extract(state.payload_json, "$.operation").is_(None),
    ).order_by(func.julianday(func.coalesce(rendered_at, Task.created_at)).desc(),
               Task.created_at.desc(), Task.id.desc()).limit(1).scalar()


def latest_published_image_scaling(db, base, table, record_id, sku):
    state = ProductDetailBatchState
    record = ProductDetailBatchRecord
    scaling = func.json_extract(record.payload_json, "$.published_image_scaling")
    published_at = func.json_extract(record.payload_json, "$.published_image_scaling.at")
    value = db.query(scaling).join(state, state.task_id == record.task_id).filter(
        record.record_id == record_id,
        func.json_extract(record.summary_json, "$.sku") == sku,
        func.json_extract(state.payload_json, "$.base_token") == base,
        func.json_extract(state.payload_json, "$.table_id") == table,
        published_at.isnot(None),
    ).order_by(published_at.desc(), state.task_id.desc()).limit(1).scalar()
    return json.loads(value)["bindings"] if value else []


def published_renders(db, base, table, record_id, sku):
    state = ProductDetailBatchState
    record = ProductDetailBatchRecord
    return db.query(record.payload_json).join(state, state.task_id == record.task_id).join(Task, Task.id == state.task_id).filter(
        record.record_id == record_id,
        func.json_extract(record.summary_json, "$.sku") == sku,
        func.json_extract(record.summary_json, "$.status") == "published",
        func.json_extract(state.payload_json, "$.base_token") == base,
        func.json_extract(state.payload_json, "$.table_id") == table,
    ).order_by(Task.updated_at.desc(), Task.id.desc())


def has_original(db, task_id, path):
    return db.query(ProductDetailBatchRecord.record_id).filter(
        ProductDetailBatchRecord.task_id == task_id,
        func.json_extract(ProductDetailBatchRecord.payload_json, '$.original') == path,
    ).first() is not None


def summaries(db, task_id):
    return [json.loads(value) for value, in db.query(ProductDetailBatchRecord.summary_json)
            .filter_by(task_id=task_id).order_by(ProductDetailBatchRecord.position).all()]


def load(db, task_id):
    state = {**metadata(db, task_id), "records": records(db, task_id)}
    ordering = db.get(ProductDetailBatchState, task_id).ordering_json
    if ordering is not None:
        state["ordering_records"] = json.loads(ordering)
    return state
