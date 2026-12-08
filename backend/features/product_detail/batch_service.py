"""整表参数图：本地准备、逐记录审核、明确确认后写回附件。"""
from __future__ import annotations

import copy
import time
import hashlib
import json
import re
import shutil
import threading
import uuid
from contextlib import ExitStack, contextmanager
from queue import Queue
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
from sqlalchemy import func
from components.lark_client import LarkApiError, LarkClient
from components.image_stitcher import ImageStitcher
from config import settings
from features.shared.parameter_matcher import cell_text, normalize_sku
from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path
from features.detail_catalog.detail_path_index_service import effective_category_map
from features.field_review.similarity_group_service import commit_changes, current_mapping_version, normalize_full_path
from features.product_detail import product_detail_service as detail
from features.product_detail.models import ImageBand, TemplateConfig
from features.product_detail.renderer import (
    BrowserRenderSession, PageRenderer, displayed_attachments, image_bytes, image_layout_key,
    preview_metadata, save_thumbnail,
)
from features.product_detail.image_note_service import cover_historical_fields
from features.product_detail.image_caption_service import CAPTION_PREFIX, EMPTY_CAPTIONS, caption_color, caption_text
from features.product_detail import image_path_rules
from features.product_detail import caption_replacements
from features.product_detail import order_service
from features.product_detail.image_band_service import record_image_bands
from features.product_detail.main_png_service import MAIN_PNG_KIND, TECHNICAL_TITLE, main_png_crop_bounds, prepare_main_png, trim_attachment_png
from features.product_detail.asset_store import PIXEL_LIMIT
from features.product_detail import batch_store
from features.product_detail.batch_field_mapping import body_selection, decision_key, mapped_sources
from features.product_detail import source_discard_service as discard
from features.product_detail import image_placement_service as placement
from features.product_detail.visual_attachment_service import (
    VisualAttachmentExtractor, sku_mapping_records, primary_png_figure, manual_png_crop_metadata,
    manual_technical_bounds_metadata, EXTRACTION_VERSION,
)
from features.product_detail.source_structure_service import (
    _evidence_path, _signature, mapped_source_structure, save_source_structure,
)
from schemas.task import Task, TaskConfigSnapshot, DetailSkuParameter, ProductDetailBatchState
from .data_source import from_source, read_session, source_name, tasks_dir, mapping_version

IMAGE_PREFIX = "图片｜"
TASK_TYPE = "product_detail_batch"
TERMINAL = {"published", "excluded"}
LEGACY_TEXT_MAPPING_ISSUE = "历史字段与当前字段的对应关系待确认"
LEGACY_CAPTION_WRITE_ISSUE = "图注写回尚未启用，请先核对网页生成结果"
LEGACY_INPUT_CHANGE_ISSUE = "飞书字段、值或输入附件已变化，需新建任务重新读取审核"
MAIN_PNG_HEIGHT_RANGE = (100, 300)
MAIN_PNG_FALLBACK_HEIGHT = 170
MAIN_PNG_HEIGHT_ISSUE = "截图高度超出范围"
MAIN_PNG_MISSING_HEIGHT_ISSUE = "未量到原图设备高度"
MAIN_PNG_SHAPE_ISSUE = "原图设备框与透图构图差异较大"
MAIN_PNG_REVIEW_REASONS = {
    "png_shape_mismatch": MAIN_PNG_SHAPE_ISSUE,
    "png_height_out_of_range": MAIN_PNG_HEIGHT_ISSUE,
}
MAIN_PNG_MEASUREMENT_VERSION = 3
ATTACHMENT_LAYOUT_VERSION = 4
REQUEST_STATUS_FIELD = "请求状态"
REGENERATE_BUTTON_FIELD = "重新生成参数图"
LATEST_GENERATION_TIME_FIELD = "最新生成时间"
GENERATION_FIELDS = (REGENERATE_BUTTON_FIELD, REQUEST_STATUS_FIELD, LATEST_GENERATION_TIME_FIELD)
# shortcut: 当前单进程运行；部署多进程worker前需改用跨进程任务锁。
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _lock(task_id):
    with _locks_guard:
        return _locks.setdefault(task_id, threading.RLock())


def _table_lock(state):
    # 同一服务内跨批次串行读写同表；素材上传不占此锁。
    return _lock(f"table:{state['base_token']}:{state['table_id']}")


@contextmanager
def _timing(record, stage):
    started = time.perf_counter()
    try:
        yield
    finally:
        elapsed = time.perf_counter() - started
        timing = record.setdefault("timings", {}).setdefault(stage, {"seconds": 0, "calls": 0})
        timing.update(seconds=round(timing["seconds"] + elapsed, 3),
                      calls=timing["calls"] + 1, last_seconds=round(elapsed, 3))


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def page_number(name):
    match = re.fullmatch(r"参数图_第([1-9]\d*)页", name)
    return int(match[1]) if match else 0


def is_output(name):
    return name in {"参数图", "原参数图", "新参数图"} or bool(page_number(name))


def _chart_fields(state):
    return ["原参数图", "新参数图"] if state.get("output_layout_version", 1) >= 2 else ["参数图"]


def _name(field):
    return str(field.get("field_name") or field.get("name") or "")


def _is_attachment(field):
    return str(field.get("type")) in {"attachment", "17"}


def _caption_cell_text(value):
    if isinstance(value, list):
        return "".join(part.get("text", "") if isinstance(part, dict) else str(part)
                       for part in value).strip()
    return cell_text(value)


def _caption_cells(fields, schemas):
    return {name: value for field in schemas if (name := _name(field)).startswith(CAPTION_PREFIX)
            and (value := _caption_cell_text(fields.get(name)))}


def _caption_column(image_field):
    return CAPTION_PREFIX + image_field.removeprefix(IMAGE_PREFIX)


def _tokens(value):
    return [str(item.get("file_token")) for item in value or [] if isinstance(item, dict) and item.get("file_token")]


def _parameter_columns(schemas, request):
    return detail._parameter_columns([_name(f) for f in schemas
        if not _is_attachment(f) and not is_output(_name(f)) and not _name(f).startswith(IMAGE_PREFIX)],
        {request.get("sku_field", "商品编号"), request.get("name_field", ""),
         request.get("model_field", ""), "主图详情图片路径", *GENERATION_FIELDS})


def _parameter_values(fields, parameters):
    return {target: value for name, target in parameters
            if (value := cell_text(fields.get(name))) not in {"", "-", "—", "–"}}


def _source_identity(fields, request):
    return {
        "sku": normalize_sku(cell_text(fields.get(request.get("sku_field", "商品编号")))),
        "product_name": cell_text(fields.get(request.get("name_field", "商品名称"))),
        "product_model": cell_text(fields.get(request.get("model_field", "型号"))),
        "image_path": cell_text(fields.get("主图详情图片路径")),
    }


def input_signature(fields, schemas):
    # 本功能追加的空附件列不使尚未写回的其他记录失效；非空附件仍进入核验。
    schemas = [field for field in schemas if _name(field) not in GENERATION_FIELDS]
    schema = sorted((_name(f), str(f.get("id") or f.get("field_id") or ""), str(f.get("type")))
                    for f in schemas if not is_output(_name(f)) and not _name(f).startswith((IMAGE_PREFIX, CAPTION_PREFIX)))
    values = {}
    for field in schemas:
        name = _name(field)
        if is_output(name) or name.startswith(CAPTION_PREFIX):
            continue
        value = _tokens(fields.get(name)) if _is_attachment(field) else fields.get(name)
        if name.startswith(IMAGE_PREFIX) and not value:
            continue
        values[name] = value
    return _digest({"schema": schema, "values": values})


def _root(task_id):
    return settings.TASKS_DIR / "temp" / task_id / "batch"


def _load(db, task_id):
    with _lock(task_id):
        return batch_store.load(db, task_id)


def _save(db, task_id, state, record=None, *, selected_only=False, commit=True):
    with _lock(task_id):
        if record is not None and not selected_only and state.get("operation") in placement.GENERATION_OPERATIONS:
            # 已写回记录排队时可能从飞书读到新增的参数列。
            current = batch_store.metadata(db, task_id)
            state["columns"] = list(dict.fromkeys([*current["columns"], *state["columns"]]))
        batch_store.save(db, state, record, selected_only=selected_only, commit=commit)


def read_source(request, client=None):
    client = client or LarkClient()
    resolved = client.resolve_url(request["lark_url"])
    base = resolved.get("base_token") or resolved.get("app_token")
    table = request.get("table_id") or resolved.get("table_id")
    view = request.get("view_id") if request.get("record_scope", "table") == "view" else None
    if not base or not table or (request.get("record_scope") == "view" and not view):
        raise ValueError("请选择有效数据表；按视图处理时还需选择视图")
    schemas = client.list_fields(base, table)
    if request.get("sku_field", "商品编号") not in {_name(f) for f in schemas}:
        raise ValueError("SKU字段不存在")
    records = client.list_records(base, table, view_id=view)
    parameters, _, _ = _parameter_columns(schemas, request)
    references = detail._source_reference_parameters(client, base, table, view, records, parameters)
    from .task_naming import table_name
    return {"base_token": base, "table_id": table, "table_name": table_name(client, base, table), "view_id": view, "schemas": schemas,
            "records": records, "record_count": len(records), "reference_values": references,
            "color_view_id": resolved.get("view_id") if table == resolved.get("table_id") else None}


def inspect_source(request):
    source = read_source(request)
    sku_field = request.get("sku_field", "商品编号")
    return {"record_count": source["record_count"], "attachment_fields": [_name(f) for f in source["schemas"]
        if _is_attachment(f) and not is_output(_name(f))],
        "records": [{"record_id": r["record_id"], "sku": normalize_sku(cell_text(r.get("fields", {}).get(sku_field)))} for r in source["records"]]}


def source_info(request):
    client = LarkClient()
    resolved = client.resolve_url(request["lark_url"])
    base = resolved.get("base_token") or resolved.get("app_token")
    tables = client.list_tables(base)
    table = request.get("table_id") or resolved.get("table_id")
    if table and table not in {item.get("table_id") or item.get("id") for item in tables}:
        raise ValueError("链接中的表标识不在当前多维表中，请重新选择数据表")
    return {"tables": [{"id": t.get("table_id") or t.get("id"), "name": t.get("name") or t.get("table_name")}
                       for t in tables], "table_id": table or "", "views": client.list_views(base, table) if table else [],
            "fields": [{"name": _name(f), "type": f.get("type")} for f in client.list_fields(base, table)] if table else []}


def create_task(db, request, *, source=None, commit=True):
    source = source if source is not None else read_source(request)
    requested = set(request.get("record_ids") or [])
    if requested and not requested.issubset({r["record_id"] for r in source["records"]}):
        raise ValueError("选择的记录不在当前数据范围内")
    all_records = request.get("all_records", not requested)
    selected = [r for r in source["records"] if all_records or r["record_id"] in requested]
    if not selected:
        raise ValueError("没有可处理记录")
    request = {**request, "data_source": request.get("data_source", "main")}
    with read_session(db, request["data_source"]) as selected_db:
        category = effective_category_map(selected_db)
    from .task_naming import table_name, task_name
    now = datetime.now()
    source_name = source.get("table_name") or table_name(LarkClient(), source["base_token"], source["table_id"])
    task = Task(name=task_name(source_name, now), created_at=now, status="pending", lark_url=request["lark_url"])
    db.add(task)
    db.flush()
    task.review_file = str(_root(task.id) / "review.json")
    db.add(TaskConfigSnapshot(task_id=task.id, task_type=TASK_TYPE, config_json=json.dumps(request, ensure_ascii=False)))
    attachment_names = [_name(f) for f in source["schemas"] if _is_attachment(f) and not is_output(_name(f))]
    parameters, _, invalid = _parameter_columns(source["schemas"], request)
    if invalid:
        raise ValueError(f"非法参数列：{invalid[0]}")
    records = _freeze_records(selected, source, request, parameters, attachment_names, category)
    state = {"id": task.id, "name": task.name, "request": request,
        "output_layout_version": 2,
        "base_token": source["base_token"], "table_id": source["table_id"], "table_name": source_name, "view_id": source["view_id"],
        "color_view_id": source.get("color_view_id"),
        "schemas": source["schemas"], "columns": [p for _, p in parameters], "records": records,
        "operation": "prepare", "operation_ids": [r["record_id"] for r in records],
        "new_image_fields": [], "view_journal": {}, "error": "", "original_matches": []}
    _save(db, task.id, state, commit=commit)
    return task


def _freeze_records(selected, source, request, parameters, attachment_names, category):
    records = []
    for raw in selected:
        fields = raw.get("fields") or {}
        identity = _source_identity(fields, request)
        record = {"record_id": raw["record_id"],
            **identity, "data_source": request.get("data_source", "test"),
            "category": list(category.get(identity["sku"], ())),
            "values": _parameter_values(fields, parameters),
            "input_attachments": {name: _tokens(fields.get(name)) for name in attachment_names if _tokens(fields.get(name))},
            "input_captions": _caption_cells(fields, source["schemas"]),
            "output_before": {name: _tokens(fields.get(name)) for name in map(_name, source["schemas"]) if is_output(name)},
            "input_signature": input_signature(fields, source["schemas"]),
            "status": "preparing", "revision": 1, "approved_revision": None, "assets": [], "pages": [],
            "original": "", "annotated": "", "generated": "", "issues": [], "warnings": [],
            "field_decisions": {}, "journal": {}, "prepared": False,
            **({"gallery_preview_enabled": True} if request.get("design_gallery_id") else {}),
            **({"fill_source_task_id": request["fill_source_task_id"]} if request.get("fill_source_task_id") else {})}
        record["reference_values"] = {path: value for path, value in record["values"].items()
                                      if path in source.get("reference_values", ()) and value.startswith(detail.REFERENCE_PREFIXES)}
        records.append(record)
    return records


def _image_mode(state, record):
    return record.get("image_source_mode") or state["request"]["image_source_mode"]


def change_data_source(db, task_id, source):
    with _lock(task_id):
        state = _load(db, task_id)
        if state.get("operation"):
            raise ValueError("任务正在处理，请完成后切换数据来源")
        if any(r.get("journal") or r.get("text_journal") or r.get("attachment_write")
               or r["status"] in TERMINAL for r in state["records"]):
            raise ValueError("已有审核写回进度，请新建任务选择数据来源")
        with read_session(db, source) as selected:
            categories = effective_category_map(selected)
        previous_source = source_name(state)
        state["request"]["data_source"] = source
        for record in state["records"]:
            if record.get("original") and not record.get("original_source"):
                record["original_source"] = {"data_source": previous_source}
            record["data_source"] = source
            record["category"] = list(categories.get(record["sku"], ()))
            for key in ("historical_values", "mapping_sku", "field_differences", "image_field_aliases"):
                record.pop(key, None)
            record["approved_revision"] = None
            record["revision"] += 1
            record["status"] = "blocked"
            record["issues"] = ["数据来源已切换，请重新准备生成并审核"]
        config = db.query(TaskConfigSnapshot).filter_by(task_id=task_id).one()
        config.config_json = json.dumps(state["request"], ensure_ascii=False)
        _save(db, task_id, state)


def _rerun_preview(db, task_id, sku, mode):
    state = _load(db, task_id)
    if state.get("operation"):
        raise ValueError("来源任务正在处理，请稍后重跑")
    sku = normalize_sku(sku.strip())
    if not sku or mode not in {"extract", "existing"}:
        raise ValueError("请输入SKU并选择有效图片来源")
    request = {**state["request"], "table_id": state["table_id"], "image_source_mode": mode}
    source = read_source(request)
    if source["base_token"] != state["base_token"] or source["table_id"] != state["table_id"]:
        raise ValueError("来源数据表发生变化，请重新创建任务")
    matches = [r for r in source["records"] if normalize_sku(cell_text(
        r.get("fields", {}).get(request.get("sku_field", "商品编号")))) == sku]
    if len(matches) != 1:
        raise ValueError("当前表或视图中未找到SKU" if not matches else "SKU重复命中，请先消除歧义")
    raw = matches[0]
    previous = next((r for r in state["records"] if r["record_id"] == raw["record_id"]), None)
    if previous and previous["status"] != "published" and (previous["journal"] or previous.get("text_journal") or previous.get("attachment_write")):
        raise ValueError("该记录尚有写回进度，请先重试完成写回")
    fields = raw.get("fields") or {}
    view = source.get("view_id") or source.get("color_view_id")
    view_names = detail.view_field_order(LarkClient(), request["lark_url"], source["base_token"], source["table_id"], view)
    parameter_names = {name for name, _ in _parameter_columns(source["schemas"], request)[0]}
    picture_names = {_name(field) for field in source["schemas"] if _is_attachment(field) and not is_output(_name(field))}
    layout_order = [name for name in view_names if name in parameter_names or name in picture_names]
    with read_session(db, source_name(state)) as selected_db:
        category = effective_category_map(selected_db).get(sku, ())
    designer_record = {"category": category, "record_id": raw["record_id"],
                       "template_override": (previous or {}).get("template_override")}
    if not designer_record["template_override"] and mode == "existing":
        latest = batch_store.latest_button_render(db, source["base_token"], source["table_id"], raw["record_id"], sku)
        if latest:
            latest_record, = batch_store.records(db, latest, [raw["record_id"]])
            designer_record["template_override"] = latest_record.get("template_override")
    design_template = detail.generation_design_template(
        db, designer_record, base_token=source["base_token"], table_id=source["table_id"]
    )
    queue_signature = _digest([task_id, sku, mode, raw["record_id"], input_signature(fields, source["schemas"]),
        mapping_version(db, state), _caption_cells(fields, source["schemas"]), source.get("reference_values", {}),
        previous.get("revision") if previous and mode == "existing" else None, layout_order,
        *([_digest(design_template)] if design_template else [])])
    signature = _digest([queue_signature,
        {_name(f): _tokens(fields.get(_name(f))) for f in source["schemas"] if is_output(_name(f))}])
    return state, request, source, raw, {"sku": sku, "record_id": raw["record_id"],
        "image_source_mode": mode, "signature": signature, "queue_signature": queue_signature,
        "generation_design_template": design_template, "template_override": designer_record["template_override"],
        "attachment_count": sum(len(_tokens(raw.get("fields", {}).get(_name(f)))) for f in source["schemas"]
                                if _is_attachment(f) and not is_output(_name(f)))}


def preflight_rerun(db, task_id, sku, mode):
    return {key: value for key, value in _rerun_preview(db, task_id, sku, mode)[-1].items()
            if key not in {"generation_design_template", "template_override"}}


def create_rerun(db, task_id, sku, mode, signature):
    with _lock(task_id):
        state, request, source, raw, preview = _rerun_preview(db, task_id, sku, mode)
        if not signature or signature != preview["signature"]:
            raise ValueError("校验后飞书数据或映射已变化，请重新校验SKU")
        return _create_rerun(db, state, request, source, raw, preview)


def create_queued_rerun(db, task_id, record_id):
    with _lock(task_id):
        rows = batch_store.records(db, task_id, [record_id])
        if not rows or not rows[0].get("generated"):
            raise ValueError("该记录不在按钮绑定的来源批次内，或缺少历史生成图")
        state, request, source, raw, preview = _rerun_preview(db, task_id, rows[0]["sku"], "existing")
        if raw["record_id"] != record_id:
            raise ValueError("飞书记录与来源批次不一致")
        if not preview["attachment_count"]:
            raise ValueError("该记录没有可用于重跑的飞书附件")
        reference_id = batch_store.latest_button_render(db, state["base_token"], state["table_id"], record_id, preview["sku"]) or task_id
        scaling = _published_image_scaling(db, state, record_id, preview["sku"])
        previous = db.query(ProductDetailBatchState).filter(
            func.json_extract(ProductDetailBatchState.payload_json, "$.image_queue_signature")
            == _digest([preview["queue_signature"], ATTACHMENT_LAYOUT_VERSION])
        ).all()
        for candidate in previous:
            candidate_state = json.loads(candidate.payload_json)
            candidate_reference = candidate_state.get("attachment_reference_task_id") or task_id
            if candidate_state.get("reviewed_image_scaling", []) != scaling:
                candidate_record, = batch_store.records(db, candidate.task_id, [record_id])
                if (candidate_record.get("published_image_scaling") or {}).get("bindings") != scaling:
                    continue
            if candidate.task_id != reference_id and candidate_reference != reference_id:
                continue
            status = batch_store.summaries(db, candidate.task_id)[0]["status"]
            if status not in {"prepare_failed", "excluded"}:
                return candidate.task_id
        child = _create_rerun(db, state, request, source, raw, preview, reference_id=reference_id, scaling=scaling)
        return child.id


def _create_rerun(db, state, request, source, raw, preview, *, reference_id=None, scaling=()):
    request.update(record_ids=[raw["record_id"]], all_records=False,
                   name=f"{state['name']}_SKU重跑_{preview['sku']}")
    child = create_task(db, request, source=source, commit=False)
    result = _load(db, child.id)
    result["source_task_id"] = state["id"]
    if preview.get("generation_design_template"):
        result["records"][0]["generation_design_template"] = preview["generation_design_template"]
    if preview.get("template_override"):
        result["records"][0]["template_override"] = preview["template_override"]
    previous = next((row for row in state["records"] if row["record_id"] == raw["record_id"]), None)
    if reference_id is not None:
        result["image_queue_signature"] = _digest([preview["queue_signature"], ATTACHMENT_LAYOUT_VERSION])
        result["attachment_reference_task_id"] = reference_id
        if scaling:
            result["reviewed_image_scaling"] = scaling
        if reference_id != state["id"]:
            previous, = batch_store.records(db, reference_id, [raw["record_id"]])
    if request["image_source_mode"] == "existing" and previous and previous.get("generated"):
        result["records"][0]["attachment_reference_revision"] = previous["revision"]
    # 同批其他记录仅参与排序，不生成、不写回。
    parameters, _, _ = detail._parameter_columns([_name(f) for f in source["schemas"]
        if not _is_attachment(f) and not is_output(_name(f)) and not _name(f).startswith(IMAGE_PREFIX)],
        {request.get("sku_field", "商品编号"), request.get("name_field", ""), request.get("model_field", ""), "主图详情图片路径"})
    current = {r["record_id"]: r for r in source["records"]}
    categories = effective_category_map(db)
    context = []
    for record in [*state.get("ordering_records", []), *state["records"]]:
        fresh = current.get(record["record_id"])
        if not fresh or record["record_id"] == raw["record_id"]:
            continue
        fields = fresh.get("fields") or {}
        fresh_sku = normalize_sku(cell_text(fields.get(request.get("sku_field", "商品编号"))))
        context.append({"record_id": record["record_id"], "sku": fresh_sku,
            "category": list(categories.get(fresh_sku, ())), "field_decisions": {},
            "image_path": cell_text(fields.get("主图详情图片路径")),
            "values": {target: cell_text(fields.get(name)) for name, target in parameters if cell_text(fields.get(name)).strip() not in {"", "-", "—", "–"}}})
    result["ordering_records"] = context
    _save(db, child.id, result)
    return child


def _options(values, attachment_names=()):
    paths = list(values)
    for name in attachment_names:
        try:
            parts = parse_parameter_path(name.removeprefix(IMAGE_PREFIX))
            if len(parts) <= 3 and (len(parts) > 1 or name.startswith(IMAGE_PREFIX)):
                paths.append(serialize_parameter_path(parts))
        except ValueError:
            continue
    return list(dict.fromkeys(serialize_parameter_path(parse_parameter_path(path)[:level]) for path in paths for level in (1, 2, 3)))


def _record_options(columns, record, db=None):
    image_titles = [path for path, visible in (record.get("source_structure") or {}).items()
                    if visible is True and len(parse_parameter_path(path)) in (1, 2)]
    configured = ([rule['target'] for rule in image_path_rules.effective_rules(db, record.get('category'), columns)]
                  if db is not None else [])
    options = _options([*columns, *configured], record["input_attachments"])
    primaries = list(dict.fromkeys(parse_parameter_path(path)[0] for path in options))
    duplicate_titles = [serialize_parameter_path((title, title)) for title in primaries]
    return list(dict.fromkeys([*options, *image_titles, *duplicate_titles,
                               *record.get("manual_image_headings", []), *record.get("configured_image_headings", []),
                               *record.get("order_image_paths", [])]))


def save_image_path_rules(db, task_id, record_id, version, rules, *, scope="minor"):
    with _lock(task_id):
        state = batch_store.metadata(db, task_id)
        records = batch_store.records(db, task_id, [record_id])
        if not records:
            raise ValueError("找不到当前 SKU")
        return image_path_rules.save(db, records[0].get('category'), version, rules, state['columns'], scope=scope)


@from_source
def _cached_original(db, record):
    from features.parameter_extraction.source_originals import find_original
    from .original_cache_service import find_latest_task_original
    lookup_sku = record.get("mapping_sku") or record["sku"]
    rows = [] if record.get("fill_source_task_id") else db.query(DetailSkuParameter).filter(DetailSkuParameter.sku == lookup_sku).all()
    latest = find_latest_task_original(record, rows)
    if latest:
        return latest
    original = find_original(record)
    if original:
        return original
    if record.get("fill_source_task_id"):
        return None
    try:
        evidence = json.loads(_evidence_path(lookup_sku).read_text(encoding="utf-8"))
        path = Path(evidence["source_path"])
        if (evidence["catalog_signature"] == _signature(rows) and _file_hash(path) == evidence["source_sha256"]
                and (not record["image_path"] or evidence.get("image_path") == record["image_path"])):
            return path
    except (OSError, KeyError, ValueError):
        pass
    from features.product_detail.original_cache_service import find_backfilled_original
    backfilled = find_backfilled_original(record, rows)
    if backfilled:
        return backfilled
    # 只读当前目录指向的源任务，不跨旧任务猜测长图。
    for row in rows[:1]:
        from features.review_data.field_task_artifacts import task_json_path
        contexts_path = task_json_path(row.source_task_id, "sku_contexts")
        if contexts_path.is_file():
            try:
                import ntpath
                from features.parameter_extraction.image_location_parser import ImageLocationParser
                def directory(value):
                    parsed = ImageLocationParser().parse(value)
                    return ntpath.normcase(ntpath.normpath(parsed.location if parsed.is_windows_path else value))
                payload = json.loads(contexts_path.read_text(encoding="utf-8-sig"))
                task_roots = [path.resolve() for path in tasks_dir().glob(f"*_{row.source_task_id}")
                              if path.is_dir()]
                source_file = Path(row.source_file or "").resolve()
                for context in payload.get("all_contexts", []):
                    result = context.get("image_result") or {}
                    path = Path(result.get("long_image_path") or "")
                    source_directory = context.get("path") or result.get("original_path") or ""
                    if (normalize_sku(context.get("sku")) == lookup_sku
                            and context.get("record_id") == record.get("record_id")
                            and (not record.get("image_path")
                                 or directory(source_directory) == directory(record["image_path"]))
                            and len(task_roots) == 1):
                        for candidate in (source_file, path.resolve()):
                            if (candidate.is_file() and any(candidate.is_relative_to(root) for root in task_roots)):
                                return candidate
            except (OSError, ValueError, AttributeError, TypeError):
                pass
        candidates = [Path(row.source_file or ""), tasks_dir() / f"{row.source_task_id}_result.json"]
        for candidate in candidates:
            if candidate.suffix.lower() != ".json" or not candidate.is_file():
                continue
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
                contexts = payload.get("sku_contexts") or payload.get("results") or []
                for context in contexts:
                    if normalize_sku(context.get("sku")) == lookup_sku and context.get("long_image_path"):
                        if record["image_path"] and context.get("image_path") != record["image_path"]:
                            continue
                        path = Path(context["long_image_path"])
                        if path.is_file():
                            return path
            except (OSError, ValueError, AttributeError):
                continue
    return None


@from_source
def _resolve_mapping_identity(db, record, *, categories=None):
    if record.get("data_source") == "main":
        if categories is None:
            categories = effective_category_map(db)
        record["category"] = list(categories.get(record["sku"], ()))
    record["mapping_sku"] = record["sku"]
    record["identity_issue"], record["identity_note"] = "", ""
    candidates = set(re.findall(r"(?:^|[\\/])(\d{6,})(?=[\\/]|$)", record.get("image_path") or ""))
    if not candidates or record["sku"] in candidates:
        return
    if len(candidates) != 1:
        record["identity_issue"] = "目录包含多个编号，无法确认本地历史映射来源"
        return
    candidate = next(iter(candidates))
    rows = db.query(DetailSkuParameter).filter(DetailSkuParameter.sku == candidate).all()
    models = {str(row.parameter_value or "").strip().casefold() for row in rows
              if parse_parameter_path(row.source_path)[-1] in {"型号", "产品型号", "商品型号", "仪器型号"}}
    model = str(record.get("product_model") or "").strip().casefold()
    if not model or models != {model}:
        record["identity_issue"] = f"SKU与目录编号{candidate}不一致，历史型号无法唯一核对"
        return
    record["mapping_sku"] = candidate
    if not record.get("category"):
        if categories is None:
            categories = effective_category_map(db)
        record["category"] = list(categories.get(candidate, ()))
    record["identity_note"] = f"飞书编号{record['sku']}与目录SKU{candidate}不一致；型号已核对，目录SKU仅用于本地映射"


@from_source
def _order(db, record, columns, source_markdown="", shared_order_paths=None):
    ordered = copy.deepcopy(record)
    ordered["sku"] = record.get("mapping_sku") or record["sku"]
    ordered["source_values"], ordered["source_attachments"] = record["values"], {}
    preferred = detail.global_field_order(db)["selected_paths"]
    source_markdowns = {record["record_id"]: source_markdown} if source_markdown else None
    differences = detail._generation_order(db, [ordered], columns, record["field_decisions"], preferred,
                                           source_markdowns)
    for key in ("ordered_paths", "image_field_aliases", "source_structure", "leading_image_headings"):
        record[key] = ordered.get(key, [] if key in {"ordered_paths", "leading_image_headings"} else {})
    if shared_order_paths is not None:
        record["ordered_paths"] = shared_order_paths
    record["field_differences"] = differences
    manifest = record.get("manifest") or {}
    if "source_structure" in manifest:
        record["leading_image_headings"] = []
        record["source_structure"] = mapped_source_structure(manifest["source_structure"],
            _record_mappings(db, record), columns, record["leading_image_headings"])
    record["source_heading_order"] = list(record["source_structure"])


@from_source
def _batch_order(db, state):
    from features.parameter_extraction.source_originals import find_original_markdown

    records, source_markdowns = [], {}
    for record in [*state.get("ordering_records", []), *state["records"]]:
        record["data_source"] = source_name(state)
        ordered = copy.deepcopy(record)
        _resolve_mapping_identity(db, ordered)
        ordered["sku"] = ordered.get("mapping_sku") or ordered["sku"]
        ordered["source_values"], ordered["source_attachments"] = record["values"], {}
        markdown = find_original_markdown({**record, "base_token": state["base_token"], "table_id": state["table_id"]})
        if markdown:
            source_markdowns[record["record_id"]] = markdown
        records.append(ordered)
    view_id = state.get("view_id") or state.get("color_view_id")
    url = state.get("request", {}).get("lark_url", "")
    view_order = detail.view_field_order(LarkClient(), url, state["base_token"], state["table_id"], view_id) if view_id or url else []
    state["view_fields"] = view_order
    detail._generation_order(db, records, state["columns"], {}, detail.global_field_order(db)["selected_paths"],
                             source_markdowns, view_order)
    primary_order = state.get("primary_order_override") or []
    if primary_order:
        for record in records:
            record["ordered_paths"].sort(key=lambda path: primary_order.index(parse_parameter_path(path)[0])
                if parse_parameter_path(path)[0] in primary_order else len(primary_order))
    return source_markdowns, {record["record_id"]: record.get("ordered_paths", []) for record in records}


@from_source
def _freeze_history(db, record):
    if "historical_values" in record:
        return
    values = {}
    for row in db.query(DetailSkuParameter).filter(DetailSkuParameter.sku == (record.get("mapping_sku") or record["sku"])).all():
        key = row.source_path.casefold()
        value = cell_text(row.parameter_value)
        if value not in values.setdefault(key, []):
            values[key].append(value)
    for difference in record.get("field_differences", []):
        for sample in difference.get("samples", []):
            if sample.get("sku") == record["sku"]:
                values.setdefault(difference["source_path"].casefold(), [cell_text(sample.get("value"))])
    record["historical_values"] = values


def _reopen_published(state, record, client=None, schemas=None):
    if record["status"] != "published" and not record.get("excluded_after_publish"):
        return
    client = client or LarkClient()
    base, table = state["base_token"], state["table_id"]
    if schemas is None:
        schemas = client.list_fields(base, table)
    fields = client.get_record(base, table, record["record_id"]).get("fields") or {}
    attachment_write = record.get("attachment_write") or {}
    final = dict(attachment_write.get("desired", {})) if attachment_write.get("done") else {}
    final.update({name: entry["final_tokens"] for name, entry in record["journal"].items() if entry.get("done")})
    # 以回读确认过的 token 识别本功能的旧产物。飞书有外部修改时保留原附件并停止重开。
    if not _attachment_matches(fields, final):
        raise ValueError(f"{record['sku']} 的已写回附件在飞书已变化，请先按 SKU 重跑并核对附件")
    previous_captions = _caption_writes(state, record)
    owned = {name: tokens for name, tokens in final.items() if name.startswith(IMAGE_PREFIX) and tokens}
    # 人工选过的旧列名可能没有「图片｜」前缀。
    owned.update({name: final[name] for name, _ in _extracted_images(state, record) if final.get(name)})
    expected_captions = {**record.get("input_captions", {}), **previous_captions}
    populated = [field for field in schemas if cell_text(fields.get(_name(field))) not in {"", "-", "—", "–"}]
    parameters, _, invalid = _parameter_columns(populated, state["request"])
    if invalid:
        raise ValueError(f"飞书有值的参数字段路径无效或重复：{invalid[0]}")
    values = _parameter_values(fields, parameters)
    written_parameters = set(record.get("written_parameter_fields", [])) | set(record.get("new_parameters", {}))
    written_parameters.update(set(values) & set(state.get("created_text_fields", [])))
    updated = {**record, "journal": {}, "text_journal": {}, "attachment_write": {},
               "caption_update_pending": False, "caption_update_done": False,
               "written_parameter_fields": sorted(written_parameters),
               "input_attachments": {**record["input_attachments"], **{n: v for n, v in final.items() if not is_output(n)}},
               "output_before": {**record["output_before"], **{n: v for n, v in final.items() if is_output(n)}},
               "input_captions": {n: v for n, v in expected_captions.items() if v},
               "values": values, "base_values": values.copy(), "new_parameters": {}}
    updated["input_attachments"] = {n: v for n, v in updated["input_attachments"].items() if v}
    _validate_writeback_snapshot(state, updated, fields, schemas, check_local=False)
    updated.update(last_published_revision=record["revision"], publish_stage="", excluded_after_publish=False,
                   previous_image_fields=owned, previous_caption_fields=[n for n in previous_captions
                       if any(_caption_column(name) == n for name in owned)])
    state["columns"] = list(dict.fromkeys([*state["columns"], *values]))
    record.update(updated)


def edit_record(db, task_id, record_id, edits):
    with _lock(task_id):
        source_mapping = edits.get("source_mapping")
        single = not (source_mapping or edits.get("field_decisions") or edits.get("create_paths") or
                      any(plan.get("scope") == "batch" for plan in edits.get("image_placements") or []))
        if single:
            state = batch_store.metadata(db, task_id)
            state["records"] = batch_store.records(db, task_id, [record_id])
        else:
            state = _load(db, task_id)
        if source_name(state) == "main" and edits.get("mapping_version") is not None:
            if edits["mapping_version"] != mapping_version(db, state):
                raise ValueError("主分支字段映射已变化，请刷新后重新审核")
        record = next((r for r in state["records"] if r["record_id"] == record_id), None)
        if not record or record["revision"] != edits["revision"]:
            raise ValueError("任务正在处理或审核版本已变化，请刷新")
        record["order_image_paths"] = order_service.image_paths(order_service.layers(db, state, record))
        if not placement.editable(record):
            raise ValueError("已写回或已有写回进度，请新建任务修改")
        if not placement.can_edit_images(state, record):
            raise ValueError("任务正在处理，本条记录暂时无法修改")
        queued = bool(state.get("operation"))
        if queued and (source_mapping or edits.get("field_decisions") or edits.get("create_paths")):
            raise ValueError("生成期间可排队保存图片修改，请在生成完成后保存文字字段映射")
        if edits.get("source_exclusions") is not None:
            if not record.get("original") or _image_mode(state, record) != "extract":
                raise ValueError("舍弃区域需要重新提取图片模式及原拼接图")
            _freeze_history(db, record)
            record["source_exclusions"] = discard.validate(
                record, edits["source_exclusions"], _root(task_id) / record_id
            )
        placement_targets = {}
        for plan in edits.get('image_placements') or []:
            preview = placement.preview(state, record_id, {**plan, 'revision': record['revision']},
                options=lambda columns, row: _record_options(columns, row, db),
                mappings=lambda row: _record_mappings(db, row), mapping_version=current_mapping_version(db))
            if not plan.get('signature') or plan['signature'] != preview['signature']:
                raise ValueError('图片归属预览后记录、映射或匹配范围已变化，请重新预览')
            choice = next((choice for choice in edits.get('images', []) if choice['id'] == plan['asset_id']), None)
            if not choice or choice.get('anchor') != plan['anchor'] or choice.get('decision') != 'keep':
                raise ValueError('图片当前选择与归属方案不一致，请重新预览')
            for match in preview['matches']:
                key = (match['record_id'], match['asset_id'])
                if key in placement_targets and placement_targets[key]['anchor'] != plan['anchor']:
                    raise ValueError('同一图片存在互相冲突的归属方案')
                placement_targets[key] = {'id': match['asset_id'], 'anchor': plan['anchor'], 'decision': 'keep',
                    'source_title': preview['title'], 'case_key': preview['case_key'], 'scope': plan['scope']}
        _reopen_published(state, record)
        differences = {d["key"]: d for d in record.get("field_differences", []) if d["kind"] == "field"}
        decisions = dict(edits.get("field_decisions") or {})
        edited_key = None
        previous_target = None
        if source_mapping:
            if decisions or edits.get("create_paths"):
                raise ValueError("请单独保存原字段的目标修改")
            source_path = normalize_full_path(source_mapping["source_path"])
            target = normalize_full_path(source_mapping["target_path"])
            eligible = mapped_sources(db, record, state["columns"], discard.source_paths(record))
            source = next((row for row in eligible if row["source_path"].casefold() == source_path.casefold()), None)
            if not source:
                raise ValueError("原字段不属于当前 SKU 的有效映射")
            if target.casefold() not in {path.casefold() for path in state["columns"]}:
                raise ValueError("请选择当前批次已有的标准参数字段")
            previous_target = source["target_path"]
            if previous_target.casefold() == target.casefold():
                raise ValueError("映射目标没有变化")
            edited_key = decision_key(record["category"], source["source_path"])
            differences[edited_key] = {**source, "key": edited_key}
            decisions[edited_key] = target
        if set(decisions) - differences.keys():
            raise ValueError("映射原字段不属于当前审核项")
        discarded_paths = discard.source_paths(record)
        if any(differences[key]["source_path"].casefold() in discarded_paths for key in decisions):
            raise ValueError("舍弃区域中的历史字段不能同时保存为小类映射")
        available = {path.casefold(): path for path in state["columns"]}
        def target_path(value):
            path = normalize_full_path(value)
            return available.get(path.casefold(), path)
        created = [target_path(path) for path in edits.get("create_paths") or []]
        decisions = {key: target_path(value) if value else "" for key, value in decisions.items()}
        if set(created) - set(decisions.values()):
            raise ValueError("新建路径必须被本次映射选择")
        for path in decisions.values():
            if path.startswith(IMAGE_PREFIX):
                raise ValueError("文字参数不能使用图片附件字段前缀")
            if path and path not in state["columns"] and path not in created:
                raise ValueError("目标不存在，请明确新建后再保存")
            if path and path not in state["columns"] and path.casefold() in {_name(f).casefold() for f in state["schemas"]}:
                raise ValueError(f"同名字段已存在且不是可用参数字段：{path}")
        changed = {key: target for key, target in decisions.items()
                   if key == edited_key or record["field_decisions"].get(key, differences[key].get("target_path")) != target}
        if changed and (len(record["category"]) != 2 or not all(record["category"])):
            raise ValueError("请先在SKU分类配置中指定大类和小类，再保存小类映射")
        new_targets = set(state.get("new_text_fields", [])) | (set(created) - set(state["columns"]))
        state["new_text_fields"] = sorted(new_targets)
        state["columns"] = list(dict.fromkeys([*state["columns"], *created]))
        for crop in edits.get("crops") or []:
            _apply_crop(db, state, record, crop, validate_only=True)
        for crop in edits.get("crops") or []:
            _apply_crop(db, state, record, crop)
        _apply_edit(record, {**edits, "field_decisions": decisions}, _record_options(state["columns"], record, db))
        if "source_exclusions" in record:
            discard.apply(record, record["source_exclusions"])
        if record.get("original") and _image_mode(state, record) == "extract" and (
            edits.get("crops") or edits.get("images") or edits.get("source_exclusions") is not None
        ):
            _annotate_manual_crops(state, record)
        affected = []
        for item in state["records"]:
            if item is not record and (item["status"] in TERMINAL or not placement.can_edit_images(state, item)):
                continue
            placement_images = [value for (rid, _), value in placement_targets.items() if rid == item['record_id']]
            if item["record_id"] != record_id and not placement_images and (not changed or item["category"] != record["category"]):
                continue
            _freeze_history(db, item)
            ignored = discard.source_paths(item)
            applicable = {key: target for key, target in changed.items()
                          if differences[key]["source_path"].casefold() in item["historical_values"]
                          and differences[key]["source_path"].casefold() not in ignored}
            if edited_key and item is record:
                applicable[edited_key] = changed[edited_key]
            if item["record_id"] != record_id and not applicable and not placement_images:
                continue
            if placement_images:
                _apply_edit(item, {'images': placement_images}, _record_options(state['columns'], item, db))
                for choice in placement_images:
                    asset = next(asset for asset in item['assets'] if asset['id'] == choice['id'])
                    asset['manual'] = True
                    asset['placement_decision'] = {**choice, 'source_record_id': record_id}
                    manifest = item.get('manifest') or {}
                    for crop in manifest.get('crops', []):
                        if crop.get('crop_path') == asset['path']:
                            crop.update(field_path=choice['anchor'], anchor_path=choice['anchor'],
                                        mapping_status='resolved', mapping_source='manual_placement')
                    manifest['unresolved_crop_count'] = sum(not (crop.get('anchor_path') or crop.get('field_path'))
                                                            for crop in manifest.get('crops', []))
                    if not manifest['unresolved_crop_count'] and not manifest.get('uncovered_images'):
                        manifest.update(detection_status='detected', detection_message='图片归属已人工确认')
                if item.get('original') and _image_mode(state, item) == 'extract':
                    _annotate_manual_crops(state, item)
            item["field_decisions"].update(applicable)
            if edited_key in applicable:
                item["remapped_body_targets"] = list(dict.fromkeys([
                    *item.get("remapped_body_targets", []), previous_target, applicable[edited_key],
                ]))
            item.setdefault("base_values", copy.deepcopy(item["values"]))
            parameters = {}
            for key, target in item["field_decisions"].items():
                if target not in new_targets or target in item.get("written_parameter_fields", []):
                    continue
                source = json.loads(key)[2]
                if source.casefold() in ignored:
                    continue
                values = item["historical_values"].get(source.casefold(), [])
                if len(values) != 1 or not str(values[0]).strip():
                    raise ValueError(f"{item['sku']} 的原值缺失或不唯一，不能自动新建：{source}")
                if target in parameters and parameters[target] != values[0]:
                    raise ValueError(f"多个原值映射到同一新字段且不一致：{target}")
                parameters[target] = values[0]
            item["new_parameters"] = parameters
            item["values"] = {**item["base_values"], **parameters}
            item.update(status="preparing", issues=[], approved_revision=None, revision=item["revision"] + 1)
            if queued:
                item["queued_image_edit_at"] = datetime.now().isoformat()
            affected.append(item["record_id"])
        changes = []
        for key, target in changed.items():
            source = differences[key]["source_path"]
            changes.append({"operation": "set_category_rule", "scope_level": "minor", "mode": "override",
                "major": record["category"][0], "minor": record["category"][1], "source_path": source,
                "target_path": target or source, "action": "map" if target else "delete", "first_sku": record["sku"],
                "source_file": record["original"],
                "first_parameter_value": next(iter(record["historical_values"].get(source.casefold(), [])), "")})
        if changes and source_name(state) == "test":
            if edits.get("mapping_version") is None:
                raise ValueError("缺少小类映射版本，请刷新后保存")
            commit_changes(db, expected_version=edits["mapping_version"], changes=changes,
                source_task_id=task_id, action="parameter_chart_mapping", commit=False)
        if not queued:
            state.update(operation="prepare", operation_ids=affected, error="")
        state["records"] = [item for item in state["records"] if item["record_id"] in affected]
        _save(db, task_id, state, selected_only=True)
        return queued


@from_source
def _record_mappings(db, record):
    mappings = {item["source_path"].casefold(): item for item in sku_mapping_records(db, record.get("mapping_sku") or record["sku"], record["category"])}
    for difference in record.get("field_differences", []):
        if difference["kind"] == "field" and difference["status"] in {"mapped", "excluded"}:
            source = difference["source_path"]
            if difference["target_path"]:
                mappings[source.casefold()] = {**mappings.get(source.casefold(), {}),
                    "source_path": source, "target_path": difference["target_path"]}
            else:
                mappings.pop(source.casefold(), None)
    discarded_paths = discard.source_paths(record)
    return [rule for key, rule in mappings.items() if key not in discarded_paths]


@from_source
def _select_standard_body(db, state, record):
    sources = mapped_sources(db, record, state["columns"], discard.source_paths(record))
    values, protected, missing = body_selection(sources, state["columns"], record)
    record.update(mapped_body_values=values, protected_body_fields=protected, missing_body_mappings=missing)


def preview_image_placement(db, task_id, record_id, request):
    with _lock(task_id):
        state = _load(db, task_id)
        return placement.preview(state, record_id, request,
            options=lambda columns, row: _record_options(columns, row, db),
            mappings=lambda row: _record_mappings(db, row), mapping_version=current_mapping_version(db))


def _asset_captions(record, asset):
    if "caption_override" in asset:
        lines = asset["caption_override"]
    else:
        lines = [line for line in asset.get("captions", [])
            if not line.get("bbox") or not any(discard.overlaps(line["bbox"], area["box"])
                                               for area in record.get("source_exclusions", []))]
    return caption_replacements.apply(lines, record.get("caption_replacements", {}).get("rules", []))


def _caption_image(asset):
    if "caption_override" in asset:
        return None
    path = asset.get("caption_image")
    return path if path and path != asset.get("original_crop") else None


def _main_png(record):
    return next((a for a in record["assets"] if a.get("source_kind") == MAIN_PNG_KIND
                 and a["anchor"] == TECHNICAL_TITLE and a["decision"] == "keep"), None)


def _standalone_main_png(path, original, source, conflict):
    return {"id": "main-png", "path": str(path), "origin": "extracted",
            "source_kind": MAIN_PNG_KIND, "source_name": source.name, "preserves_source_width": True,
            "png_original": str(original), "field_name": IMAGE_PREFIX + TECHNICAL_TITLE,
            "anchor": TECHNICAL_TITLE, "title": TECHNICAL_TITLE,
            "decision": "pending" if conflict else "keep", "score": None, "source_box": None, "captions": [],
            "caption_warning": "技术参数原截图归属不明确，请核对透图及原图注"}


def _needs_main_png(record):
    from .crop_policy import device_image_sections

    if record.get("technical_image_mode") == "png":
        return True
    retained_paths = {
        asset["anchor"]
        for asset in record["assets"]
        if asset.get("anchor") and asset["decision"] == "keep" and not asset.get("image_error")
        and asset.get("source_kind") != MAIN_PNG_KIND and Path(asset.get("path", "")).is_file()
    }
    if TECHNICAL_TITLE in retained_paths:
        return False
    return not retained_paths or retained_paths.isdisjoint(device_image_sections(record))


def _technical_screenshot(record, main):
    candidates = [asset for asset in record["assets"] if asset["origin"] == "extracted"
                  and asset.get("source_kind") != MAIN_PNG_KIND and asset["anchor"] == TECHNICAL_TITLE
                  and asset["decision"] == "keep" and asset.get("source_box")]
    manual = [asset for asset in candidates if asset.get("manual_technical_bounds")]
    preferred = manual if len(manual) == 1 else candidates
    for asset in [*(preferred if len(preferred) == 1 else []), main]:
        if not asset:
            continue
        device = asset.get("device_crop")
        if device and Path(device).is_file():
            return {**asset, "path": device, "source_kind": None}
        original = asset.get("original_crop")
        if original and Path(original).is_file():
            if asset.get("device_bounds_only"):
                return {**asset, "path": original, "source_kind": None}
            return {**asset, "path": original, "source_kind": None, "caption_image": None,
                    "captions": [], "caption_warning": None}
        if asset is not main and Path(asset["path"]).is_file():
            return asset
    return None


def _technical_asset(record):
    if record.get("technical_image_mode") == "none":
        return None
    main = _main_png(record)
    if main and not _needs_main_png(record):
        main = None
    if record.get("technical_image_mode", "auto") == "screenshot":
        return _technical_screenshot(record, main) or main
    if main:
        return main
    screenshot = _technical_screenshot(record, None)
    return screenshot if screenshot and screenshot.get("device_crop") == screenshot["path"] else None


def _technical_image_excluded(record, asset):
    return (record.get("technical_image_mode") == "none" and bool(asset.get("anchor"))
            and parse_parameter_path(asset["anchor"])[:1] == (TECHNICAL_TITLE,))


def _included_assets(record):
    from .crop_policy import device_image_sections
    device_sections = device_image_sections(record)
    selected = _technical_asset(record)
    unsafe_crops = [crop for crop in record.get("manifest", {}).get("crops", [])
                    if crop.get("caption_split_safe") is False]
    unsafe_devices = {crop.get("device_crop") for crop in unsafe_crops}
    unsafe_originals = {crop.get("crop_path") for crop in unsafe_crops}
    for asset in record["assets"]:
        if asset["decision"] == "keep" and not _technical_image_excluded(record, asset):
            if selected is None and asset.get("source_kind") == MAIN_PNG_KIND and not _needs_main_png(record):
                continue
            if selected is None or asset["anchor"] != TECHNICAL_TITLE:
                parts = parse_parameter_path(asset["anchor"]) if asset.get("anchor") else ()
                if parts[:1] == (TECHNICAL_TITLE,) and len(parts) == 2 and asset["anchor"] not in device_sections:
                    # 历史人工绿框也保留作追溯；本次生成使用人工确认的完整蓝框。
                    full = {**asset, "path": asset.get("original_crop") or asset["path"], "interval_screenshot": True}
                    if asset.get("original_crop"):
                        full["captions"] = []
                    full.pop("caption_image", None)
                    full.pop("caption_warning", None)
                    yield full
                    continue
                device = asset.get("device_crop")
                # 自动拆分不安全时保留完整截图，人工确认的绿框仍优先。
                use_device = device and (device not in unsafe_devices or asset.get("manual_technical_bounds"))
                if use_device and Path(device).is_file():
                    yield {**asset, "path": device}
                elif asset["path"] in unsafe_originals and asset.get("captions"):
                    # 识别到的图注仍可在审核里查看，原截图已含文字像素。
                    yield {**asset, "captions": []}
                else:
                    yield asset
            elif selected is asset or (selected.get("id") and selected["id"] == asset.get("id")):
                yield selected


def _technical_height_asset(record):
    selected = _technical_asset(record)
    if selected:
        return selected
    primary = [asset for asset in _included_assets(record) if asset["anchor"] == TECHNICAL_TITLE]
    if len(primary) == 1 and primary[0]["origin"] == "existing" and not primary[0].get("image_error"):
        return primary[0]
    return None


def _associate_main_png(record, asset, folder):
    if asset.get("source_box"):
        if asset.get("manual_technical_bounds"):
            return next((crop.get("figure") for crop in record["manifest"]["crops"]
                         if crop["crop_path"] == asset.get("original_crop")), None)
        return None
    # A manual crop excluded as an output can still supply the PNG's caption and height.
    candidates = [a for a in record["assets"] if a["origin"] == "extracted" and a["anchor"] == TECHNICAL_TITLE
                  and a.get("source_box") and not discard.covered(record, a["source_box"])
                  and (a["decision"] == "keep" or (a["decision"] == "exclude" and a.get("manual")))]
    crops = {crop["crop_path"]: crop for crop in record.get("manifest", {}).get("crops", [])}
    matches = []
    for candidate in candidates:
        path = candidate.get("original_crop") or candidate["path"]
        crop = crops.get(path, {})
        if (candidate.get("manual") or candidate.get("reviewed_decision")) and not crop.get("figure"):
            crop = manual_png_crop_metadata(record, candidate["source_box"])
        if crop.get("figure"):
            matches.append((path, crop))
    safe = [match for match in matches if match[1].get("caption_split_safe")]
    selected = safe or matches
    if len(selected) != 1 and not asset.pop("associated_source_crop", False):
        return None
    for key in ("original_crop", "caption_image"):
        asset.pop(key, None)
    asset.update(captions=[], caption_warning="技术参数原截图归属不明确，请核对透图及原图注")
    if len(selected) != 1:
        return None
    path, crop = selected[0]
    asset.update(original_crop=path, captions=copy.deepcopy(crop.get("captions", [])), associated_source_crop=True)
    if not crop.get("caption_split_safe"):
        asset["caption_warning"] = "图注未能安全拆分，请核对完整原截图"
    elif crop.get("caption_box") and not asset["captions"]:
        caption_path = folder / "技术参数_原图注.png"
        with Image.open(record["original"]) as original:
            original.crop(tuple(crop["caption_box"])).save(caption_path)
        asset.update(caption_image=str(caption_path), caption_warning="图注文字待核对，已保留原图注")
    else:
        asset.pop("caption_warning", None)
    return crop["figure"]


def _prepare_reassigned_technical_crops(record, folder):
    """恢复人工归属后，再拆分刚归到技术参数的自动截图。"""
    crops = {crop["crop_path"]: crop for crop in record["manifest"]["crops"]}
    for asset in record["assets"]:
        if (asset["anchor"] != TECHNICAL_TITLE or asset["decision"] != "keep" or not asset.get("reviewed_decision")
                or asset.get("manual") or asset.get("source_kind") == MAIN_PNG_KIND):
            continue
        crop = crops.get(asset["path"])
        if not crop or crop.get("figure"):
            continue
        metadata = manual_png_crop_metadata(record, asset["source_box"], include_device=True)
        device_box = metadata.get("device_box")
        if not device_box:
            continue
        path = folder / f"{asset['id']}-设备.png"
        with Image.open(record["original"]) as image:
            image.crop((0, device_box[1], image.width, device_box[3])).save(path)
            if metadata["caption_split_safe"] and metadata["caption_box"] and not metadata["captions"]:
                caption = folder / f"{asset['id']}-原图注.png"
                image.crop(metadata["caption_box"]).save(caption)
                asset.update(caption_image=str(caption), caption_warning="图注文字待核对，已保留原图注")
        if not metadata["caption_split_safe"]:
            asset["caption_warning"] = "图注未能安全拆分，请核对完整原截图"
        crop.update(metadata, device_crop=str(path))
        asset.update(original_crop=asset["path"], device_crop=str(path), device_box=device_box,
                     captions=metadata["captions"])


def _main_png_confirmed_issues(record):
    confirmation = record.get("main_png_confirmation") or {}
    if confirmation.get("revision") != record.get("revision"):
        return []
    return confirmation.get("issues", [])


def _main_png_issues(record, asset):
    if record.get("technical_image_mode") == "none":
        return []
    if asset.get("display_height") is not None:
        return []
    reference = asset["reference_height"]
    if reference is None:
        return [MAIN_PNG_MISSING_HEIGHT_ISSUE]
    issues = []
    if not MAIN_PNG_HEIGHT_RANGE[0] <= reference <= MAIN_PNG_HEIGHT_RANGE[1]:
        issues.append(MAIN_PNG_HEIGHT_ISSUE)
    if asset.get("reference_shape_mismatch"):
        issues.append(MAIN_PNG_SHAPE_ISSUE)
    confirmed = _main_png_confirmed_issues(record)
    return [issue for issue in issues if issue not in confirmed]


def _main_png_sizing(record):
    if record.get("technical_image_mode") == "none":
        return None
    asset = _main_png(record)
    if not asset or "reference_height" not in asset:
        return None
    reference = asset["reference_height"]
    override = asset.get("display_height")
    issues = _main_png_issues(record, asset)
    return {"reference_height": reference, "display_height": override or (max(1, round(reference)) if reference else MAIN_PNG_FALLBACK_HEIGHT),
            "issue": issues[0] if issues else ""}


def _attachment_layout_inputs(record):
    return {**{key: record.get(key) for key in ("values", "colored_paths", "order_settings")},
            "assets": [{key: asset.get(key) for key in ("id", "anchor", "decision", "path", "caption_override")}
                       for asset in record["assets"]]}


def _attachment_layout(record):
    layout = record.get("attachment_replacement_layout")
    return layout if layout and layout.get("inputs") == _attachment_layout_inputs(record) else None


def _technical_image_anchor(anchor):
    if not anchor:
        return False
    parts = parse_parameter_path(anchor)
    return 1 <= len(parts) <= 2 and parts[0] == TECHNICAL_TITLE


def _full_width_image_height(path, canvas_width):
    with Image.open(path) as image:
        return image.height * canvas_width / image.width


def _manual_image_scaling(record, canvas_width, *, legacy=False):
    bindings = {}
    for asset in _included_assets(record):
        anchor, path = asset["anchor"], asset["path"]
        if not _technical_image_anchor(anchor):
            continue
        field = _extracted_image_field(asset) if asset["origin"] == "extracted" else asset.get("field_name") or IMAGE_PREFIX + anchor
        group = bindings.setdefault((field, anchor), [])
        adjusted = any(asset.get(key) is not None for key in ("display_height", "screenshot_display_height"))
        height = record.get("rendered_image_heights", {}).get(image_layout_key(path)) if adjusted else None
        if height is None and legacy:
            height = asset.get("screenshot_display_height") or asset.get("display_height")
        group.append(round(min(1, height / _full_width_image_height(path, canvas_width)), 6) if height and Path(path).is_file() else None)
    return [{"field": field, "anchor": anchor, "scales": scales}
            for (field, anchor), scales in sorted(bindings.items()) if any(scale is not None for scale in scales)]


def _published_image_scaling(db, state, record_id, sku):
    source = (state["base_token"], state["table_id"], record_id, sku)
    saved = batch_store.latest_published_image_scaling(db, *source)
    if saved:
        return saved
    for (payload,) in batch_store.published_renders(db, *source):
        published = json.loads(payload)
        if "manual_image_scaling" in published:
            continue
        # 旧审核页调整高度时使用的是 800 像素画布，旧模板宽度可能仍保留原值。
        legacy = _manual_image_scaling(published, 800, legacy=True)
        if legacy:
            return legacy
    return []


def _batch_render_input(record, template):
    layout = _attachment_layout(record)
    if layout:
        product, effective, captions = _batch_render_input(layout["reference"], template)
        product.image_sources = layout["sources"]
        record["order_issues"] = layout["reference"].get("order_issues", [])
        return product, effective, captions
    attachments = {}
    captions = {}
    device_crop_paths = set()
    included_assets = list(_included_assets(record))
    for asset in included_assets:
        if asset["anchor"]:
            attachments.setdefault(asset["anchor"], []).append(asset["path"])
            if asset["path"] == asset.get("device_crop"):
                device_crop_paths.add(asset["path"])
            if _caption_image(asset):
                attachments[asset["anchor"]].append(_caption_image(asset))
            notes = _asset_captions(record, asset)
            if notes:
                captions[asset["path"]] = notes
    references = record.get("reference_values", {})
    colored = set(record.get("colored_paths", ()))
    values = {path: value for path, value in record["values"].items() if path not in colored and value != references.get(path)}
    values.update({path: value for path, value in record.get("mapped_body_values", {}).items()
                   if path not in colored and path not in references})
    field_paths = record.get('ordered_paths') or list(record['values'])
    image_only = []
    for asset in included_assets:
        anchor, box = asset.get('anchor'), asset.get('source_box')
        if not anchor or not box:
            continue
        parts = parse_parameter_path(anchor)
        if len(parts) == 2 and parts[0].casefold() != parts[1].casefold() and not any(len(parse_parameter_path(path)) == 3
                                       and parse_parameter_path(path)[:2] == parts for path in field_paths):
            image_only.append((box[1], box[0], anchor))
    image_headings = list(dict.fromkeys(anchor for _, _, anchor in sorted(image_only)))
    image_headings.extend(path for path in record.get('configured_image_headings', ())
                          if path not in image_headings and not (
                              len(parse_parameter_path(path)) == 2 and
                              parse_parameter_path(path)[0].casefold() == parse_parameter_path(path)[1].casefold()))
    render_record = {**record, "assets": included_assets, "values": values, "attachments": attachments, "image_captions": captions,
                     "configured_image_headings": image_headings}
    product, effective = detail._preview_render_input(render_record, template, record.get("ordered_paths") or [])
    # 确认图片标题可见与确认标题在原图中的先后是两种证据。
    image_titles = [*record.get("manual_image_headings", ()), *record.get("configured_image_headings", ())]
    product.source_structure = {**product.source_structure, **dict.fromkeys(image_titles, True)}
    product.text_replacement_rules = record.get("caption_replacements", {}).get("rules", [])
    record["order_issues"] = list(dict.fromkeys(render_record.get("order_issues", [])))
    product.require_complete_parameters = True
    product.protected_body_fields = set(record.get("protected_body_fields", ()))
    product.image_bands = record_image_bands(record, attachments)
    product.device_crop_paths = device_crop_paths
    product.main_png_paths = {a["path"] for a in record["assets"] if a.get("source_kind") == MAIN_PNG_KIND}
    selected = _technical_asset(record)
    if selected and selected.get("source_kind") != MAIN_PNG_KIND:
        product.device_crop_paths.add(selected["path"])
        if selected.get("screenshot_display_height") is not None:
            product.main_png_height = selected["screenshot_display_height"]
    else:
        sizing = _main_png_sizing(record)
        if sizing:
            product.main_png_height = sizing["display_height"]
    for asset in included_assets:
        if asset["origin"] != "existing":
            continue
        path, anchor = asset["path"], asset["anchor"]
        inherited_height = asset.get("inherited_display_height")
        inherited_scale = asset.get("inherited_display_scale")
        if inherited_scale is not None:
            inherited_height = max(1, round(_full_width_image_height(path, effective.canvas.width) * inherited_scale))
        edited_height = asset.get("screenshot_display_height")
        if edited_height is not None and anchor == TECHNICAL_TITLE:
            inherited_height = edited_height
        if inherited_height:
            product.image_display_heights[path] = inherited_height
        style = asset.get("attachment_render_style")
        if style is None:
            if anchor == TECHNICAL_TITLE:
                product.device_crop_paths.add(path)
                product.image_display_heights[path] = inherited_height
            continue
        if style["main_png"]:
            product.main_png_paths.add(path)
        if style["device_crop"]:
            product.device_crop_paths.add(path)
        product.image_display_heights[path] = inherited_height or style["height"]
        if style["band"] and attachments.get(anchor) == [path]:
            product.image_bands[anchor] = ImageBand(**style["band"])
        if style["heading"] is not None:
            product.source_structure.setdefault(anchor, style["heading"])
    return product, effective, captions


def _prepare_attachment_replacements(db, state, record, folder):
    reference_id = state.get("attachment_reference_task_id") or state.get("source_task_id")
    previous_rows = batch_store.records(db, reference_id, [record["record_id"]]) if reference_id else []
    previous = next((row for row in previous_rows if row["revision"] == record.get("attachment_reference_revision")), None)
    changed_ids, approved = set(), {}
    previous_slots, current_slots = {}, {}
    if previous:
        prior = dict(previous["input_attachments"])
        write = previous.get("attachment_write") or {}
        if write.get("done"):
            prior.update({name: tokens for name, tokens in write["desired"].items() if not is_output(name)})
        prior.update({name: entry["final_tokens"] for name, entry in previous["journal"].items()
                      if entry.get("done") and not is_output(name)})
        changed_ids = {_digest([name, token])[:20] for name, tokens in record["input_attachments"].items()
                       for token in tokens if token not in prior.get(name, [])}
        if previous.get("template") is not None:
            prior_product, _, _ = _batch_render_input(previous, previous["template"])
            for old in _included_assets(previous):
                path, anchor = old["path"], old["anchor"]
                field = old.get("replace_field") or old["field_name"]
                checksum = previous.get("render_hashes", {}).get(path)
                if not checksum and Path(path).is_file():
                    checksum = _file_hash(path)
                if checksum:
                    band = prior_product.image_bands.get(anchor)
                    approved[(field, anchor, checksum)] = {
                        "main_png": path in prior_product.main_png_paths,
                        "device_crop": path in prior_product.device_crop_paths,
                        "height": prior_product.image_display_heights.get(path, prior_product.main_png_height),
                        "band": asdict(band) if band else None,
                        "heading": prior_product.source_structure.get(anchor),
                    }
                if state.get("attachment_reference_task_id") and _technical_image_anchor(anchor):
                    height = previous.get("rendered_image_heights", {}).get(image_layout_key(path))
                    height = height or prior_product.image_display_heights.get(path)
                    if not height and path in (prior_product.main_png_paths | prior_product.device_crop_paths):
                        height = prior_product.main_png_height
                    previous_slots.setdefault((field, anchor), []).append((checksum, height))

    for asset in record["assets"]:
        asset.pop("inherited_display_height", None)
        asset.pop("inherited_display_scale", None)
        if asset["decision"] == "keep" and _technical_image_anchor(asset["anchor"]):
            current_slots.setdefault((asset["field_name"], asset["anchor"]), []).append(asset)
    for key, slots in current_slots.items():
        prior_slots = previous_slots.get(key, ())
        if len(prior_slots) != len(slots):
            continue
        checksums = [_file_hash(asset.get("attachment_path") or asset["path"]) for asset in slots]
        for asset, checksum, (previous_checksum, height) in zip(slots, checksums, prior_slots, strict=True):
            if height and (checksum == previous_checksum or previous_checksum not in checksums):
                asset["inherited_display_height"] = height
    for binding in state.get("reviewed_image_scaling", ()):
        slots = current_slots.get((binding["field"], binding["anchor"]), ())
        if len(slots) == len(binding["scales"]):
            for asset, scale in zip(slots, binding["scales"], strict=True):
                if scale is not None:
                    asset["inherited_display_scale"] = scale

    record.pop("attachment_replacement_layout", None)
    record["warnings"] = [warning for warning in record["warnings"] if not (
        warning.startswith(("来源任务版本已变化，无法沿用旧截图", "已沿用旧截图尺寸"))
        or "已裁切透明边，请核对图片位置和留白" in warning)]
    for asset in record["assets"]:
        if asset["decision"] != "keep" or not asset["anchor"]:
            continue
        asset.pop("attachment_render_style", None)
        original_path = asset.get("attachment_path")
        if approved:
            candidate = original_path or asset["path"]
            style = approved.get((asset["field_name"], asset["anchor"], _file_hash(candidate)))
            if style is not None:
                asset.update(path=candidate, attachment_render_style=style)
                continue
        if not (original_path or asset["id"] in changed_ids):
            continue
        original_path = original_path or asset["path"]
        target = folder / f"附件裁边-{asset['id']}.png"
        try:
            cropped = trim_attachment_png(original_path, target)
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            record["warnings"].append(f"{asset['field_name']} 透明边裁切失败：{error}")
            continue
        asset.update(attachment_path=original_path, path=str(target) if cropped else original_path)
    record["attachment_layout_version"] = ATTACHMENT_LAYOUT_VERSION


def _measure_main_png(db, state, record, asset, preferred_group=None):
    figure, mismatch = None, False
    try:
        manifest = record.get("manifest") or {}
        mappings = () if ("primary_png_figures" in manifest or asset.get("original_crop")) else _record_mappings(db, record)
        figure = primary_png_figure(record, state["columns"], mappings, preferred_group=preferred_group)
        if figure:
            x1, y1, x2, y2 = figure["box"]
            with Image.open(asset["path"]) as png:
                alpha = png.convert("RGBA").getchannel("A").getbbox()
            if alpha:
                png_width, png_height = alpha[2] - alpha[0], alpha[3] - alpha[1]
                aspect_ratio = png_width * (y2 - y1) / (png_height * (x2 - x1))
                mismatch = max(aspect_ratio, 1 / aspect_ratio) >= 1.6
    except (OSError, ValueError, TypeError, KeyError):
        figure = None
    asset.update(reference_height=(
        round((figure["box"][3] - figure["box"][1]) * 800 / figure["source_width"], 2) if figure else None
    ), reference_figure=figure, reference_shape_mismatch=mismatch, measurement_version=MAIN_PNG_MEASUREMENT_VERSION)


def _render(record, template, folder, *, engines=None):
    product, effective, captions = _batch_render_input(record, template)
    with ExitStack() as local:
        if engines is None or "render_stack" not in engines:
            session = local.enter_context(BrowserRenderSession())
        else:
            session = engines.get("renderer")
            if session is None:
                session = engines["renderer"] = engines["render_stack"].enter_context(BrowserRenderSession())
        try:
            pages = session.render_pages(product, effective)
        except Exception:
            if engines is not None and engines.pop("renderer", None) is session:
                engines["render_stack"].close()
            raise
    record["pages"] = []
    picture_fields = {}
    for asset in _included_assets(record):
        if asset["origin"] == "extracted":
            picture_fields.setdefault(asset["anchor"], set()).add(_extracted_image_field(asset))
    picture_fields = {anchor: next(iter(names)) for anchor, names in picture_fields.items() if len(names) == 1}
    record["written_picture_layout"] = [
        (kind, picture_fields[key] if kind == "image" else key)
        for page in pages for kind, key in page.field_order
        if (kind == "image" and key in picture_fields) or (kind == "parameter" and key in product.values)
    ]
    for index, page in enumerate(pages, 1):
        path = folder / f"参数图_第{index}页.jpg"
        path.write_bytes(image_bytes(page.image, "jpg"))
        record["pages"].append(str(path))
    if record.get("gallery_preview_enabled"):
        thumbnails = []
        for index, page in enumerate(pages, 1):
            path = folder / f"参数图_缩略图_{index}.jpg"
            save_thumbnail(page.image, path)
            thumbnails.append(str(path))
        record["gallery_preview"] = {**preview_metadata(pages), "files": thumbnails}
    target = folder / "参数图.jpg"
    ImageStitcher().stitch_images(record["pages"], target, subsampling=0)
    record["generated"] = str(target)
    record["render_hashes"] = {path: _file_hash(path) for path in [record["generated"], *record["pages"],
        *(product.image_sources.get(path, path) for paths in product.attachments.values() for path in paths
          if product.image_sources),
        *(path for a in _included_assets(record)
          for path in (a["path"], _caption_image(a)) if path), *([record["original"]] if record["original"] else [])]}
    record["rendered_image_heights"] = {key: height for page in pages for key, height in page.image_heights.items()}
    record["manual_image_scaling"] = _manual_image_scaling(record, effective.canvas.width)
    record["generated_at"] = datetime.now().isoformat()
    caption_warnings = ("图注文字待核对，已保留原图注",
                        "设备与图注未能安全拆分，已保留原截图",
                        "技术参数设备区域待确认，透图尚未替换原图",
                        "设备与图注未能安全拆分，透图下保留完整原截图",
                        "技术参数原截图归属不明确，请核对透图及原图注",
                        "图注未能安全拆分，请核对完整原截图")
    missing_png = "技术参数暂无可用透图，已沿用现有图片"
    missing_screenshot = "技术参数暂无可唯一确认的截图，已沿用现有图片"
    record["warnings"] = [warning for warning in record.get("warnings", [])
                          if warning not in (*caption_warnings, missing_png, missing_screenshot)]
    technical_asset = _technical_asset(record)
    uses_png = technical_asset and technical_asset.get("source_kind") == MAIN_PNG_KIND
    if record.get("technical_image_mode") == "png" and not uses_png:
        record["warnings"].append(missing_png)
    section_screenshot = not any(asset["anchor"] == TECHNICAL_TITLE for asset in _included_assets(record)) and any(
                             asset.get("source_box") and asset.get("anchor")
                             and parse_parameter_path(asset["anchor"])[:1] == (TECHNICAL_TITLE,)
                             and len(parse_parameter_path(asset["anchor"])) == 2
                             for asset in _included_assets(record))
    if record.get("technical_image_mode") == "screenshot" and not section_screenshot and (not technical_asset or uses_png):
        record["warnings"].append(missing_screenshot)
    record["warnings"].extend(dict.fromkeys(
        ("图注未能安全拆分，请核对完整原截图" if asset["caption_warning"] ==
         "设备与图注未能安全拆分，透图下保留完整原截图" else asset["caption_warning"])
        for asset in _included_assets(record) if asset.get("caption_warning") and "caption_override" not in asset))
    if record.get("technical_image_mode") != "none" and record.get("main_png_missing_crop") and not any(
            asset["anchor"] == TECHNICAL_TITLE and asset["decision"] == "keep" for asset in record["assets"]):
        record["warnings"].append(caption_warnings[2])
    cover_historical_fields(record, displayed_attachments(product, effective))
    for lines in captions.values():
        for line in lines:
            line["color"] = caption_color(line)
    record["approved_revision"] = None


def _issues(record):
    technical_asset = _technical_asset(record)
    issues = (_main_png_issues(record, technical_asset) if technical_asset
              and technical_asset.get("source_kind") == MAIN_PNG_KIND and "reference_height" in technical_asset else [])
    if record.get("identity_issue"):
        issues.append(record["identity_issue"])
    issues.extend(record.get("order_issues", []))
    issues.extend(f"标准字段映射待确认：{path}" for path in record.get("missing_body_mappings", ()))
    if _needs_title_refresh(record):
        issues.append("自动裁图使用旧提取规则，请重新准备；人工截图和归属决定保持")
    if not record["sku"]:
        issues.append("缺少SKU")
    if not record["original"] or not Path(record["original"]).is_file():
        issues.append("缺少原拼接图，请批量补齐")
    active_assets = [a for a in record["assets"] if not _technical_image_excluded(record, a)]
    if any(a.get("reextract_conflict") and a["decision"] == "pending" for a in active_assets):
        issues.append("新旧裁图无法唯一对应，请核对保留的旧图与待确认的新图")
    if any(a["decision"] == "pending" or (a["decision"] == "keep" and not a["anchor"]) for a in active_assets):
        issues.append("图片归属或已有附件冲突未确认")
    if any(a.get("image_error") and a["decision"] != "exclude" for a in active_assets):
        issues.append("存在无法读取的图片附件，请排除后重新生成")
    if any(d["kind"] == "image" and d["status"] == "pending" for d in record.get("field_differences", [])):
        issues.append("历史图片与当前标题的对应关系待确认")
    uncovered = [item for item in record.get("manifest", {}).get("uncovered_images", [])
                 if not discard.covered(record, item.get("coordinate"))]
    if any(item.get("reason") == "layout_retry_missing" for item in uncovered):
        issues.append("局部图形区域补检仍未识别图片，请核对标注图红框并补齐截图")
    if any(item.get("reason") != "layout_retry_missing" for item in uncovered):
        issues.append("已识别图片未完整截取，请核对标注图红框并重新提取")
    if not record["generated"]:
        issues.append("生成图未就绪")
    return issues


def _refresh_legacy_review_issues(records):
    for record in records:
        if _has_legacy_review_issue(record):
            record["issues"] = _issues(record)
            if not record["issues"]:
                record["status"] = "needs_review"


def _has_legacy_review_issue(row):
    return row["status"] == "blocked" and (
        LEGACY_TEXT_MAPPING_ISSUE in row["issues"] or row["issues"] == [LEGACY_CAPTION_WRITE_ISSUE]
    )


def _needs_title_refresh(record):
    manifest = record.get("manifest") or {}
    if (not record.get("extracted") or manifest.get("extraction_version", 0) >= EXTRACTION_VERSION
            or "detections" not in manifest or record.get("manual_image_headings") or record.get("source_exclusions")):
        return False
    original = {f"crop-{i+1}": crop for i, crop in enumerate(manifest["crops"])}
    assets = [asset for asset in record["assets"] if asset["origin"] == "extracted"]
    return len(assets) == len(original) and all(
        asset["id"] in original and not asset.get("manual") and asset["decision"] == "keep"
        and (asset.get("original_crop") or asset["path"]) == original[asset["id"]]["crop_path"]
        and asset.get("source_box") == original[asset["id"]]["source_box"]
        and asset["anchor"] == (original[asset["id"]].get("anchor_path") or original[asset["id"]]["field_path"])
        for asset in assets)


def _crop_overlap(old, new):
    a, b = old.get("source_box"), new.get("source_box")
    if not a or not b or not discard.overlaps(a, b):
        return 0, 0
    intersection = (min(a[2], b[2]) - max(a[0], b[0])) * (min(a[3], b[3]) - max(a[1], b[1]))
    areas = sorted(((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])))
    return intersection / areas[0], intersection / areas[1]


def _same_main_png(old, new):
    if old.get("source_name") != new.get("source_name"):
        return False
    try:
        with Image.open(old["png_crop_source"]) as source, Image.open(new["path"]) as selected:
            image = source.convert("RGBA")
            top, bottom = main_png_crop_bounds(image.getchannel("A"))
            return (image.width, bottom - top) == selected.size and (
                image.crop((0, top, image.width, bottom)).tobytes() == selected.convert("RGBA").tobytes())
    except OSError:
        return False


def _carry_image_decisions(record, previous, previous_manifest):
    old_crops = {crop["crop_path"]: crop for crop in previous_manifest.get("crops", [])}
    new_assets = [asset for asset in record["assets"] if asset["origin"] == "extracted"]
    reviewed = []
    for old in previous:
        if old["origin"] != "extracted":
            continue
        if (not old.get("manual_technical_bounds") and "caption_override" not in old and old.get("anchor") == TECHNICAL_TITLE
                and old.get("source_kind") != MAIN_PNG_KIND and any(
                new.get("source_kind") == MAIN_PNG_KIND and new.get("anchor") == TECHNICAL_TITLE
                and new.get("original_crop")
                for new in new_assets)):
            continue
        crop = old_crops.get(old.get("original_crop") or old["path"], {})
        original_anchor = crop.get("anchor_path") or crop.get("field_path") or ""
        decision = old.get("decision_before_source_exclusion", old["decision"])
        manual_crop = old.get("manual_technical_bounds") or (
            old.get("manual") and (old.get("title") == "人工截图" or not old.get("placement_decision")))
        if (manual_crop or old.get("reviewed_decision") or old.get("placement_decision")
                or decision == "exclude" or old.get("replace_field") or old.get("display_height") or "caption_override" in old
                or (crop and old["anchor"] and old["anchor"] != original_anchor)):
            reviewed.append((old, manual_crop))

    candidates = []
    for old, _ in reviewed:
        if old.get("source_kind") == MAIN_PNG_KIND:
            choices = [(index, 1) for index, new in enumerate(new_assets)
                       if new.get("source_kind") == MAIN_PNG_KIND or
                       (new["anchor"] == TECHNICAL_TITLE and new.get("original_crop"))]
        else:
            choices = []
            for index, new in enumerate(new_assets):
                coverage, similarity = _crop_overlap(old, new)
                if coverage >= 0.5:
                    choices.append((index, similarity))
        candidates.append(choices)
    claim_count = Counter(index for choices in candidates for index, _ in choices)
    removed = set()
    retained = []
    for (old, manual_crop), choices in zip(reviewed, candidates):
        index, similarity = choices[0] if len(choices) == 1 else (None, 0)
        if index is not None and similarity >= 0.6 and claim_count[index] == 1:
            if manual_crop:
                removed.add(index)
            else:
                new = new_assets[index]
                new.update(anchor=old["anchor"], field_name=old["field_name"],
                           decision=old.get("decision_before_source_exclusion", old["decision"]),
                           reviewed_decision=True)
                if new.get("source_kind") == MAIN_PNG_KIND:
                    new.update(anchor=TECHNICAL_TITLE, field_name=IMAGE_PREFIX + TECHNICAL_TITLE, decision="keep")
                    if old.get("png_crop_source") and _same_main_png(old, new):
                        new.update(path=old["path"], png_crop_source=old["png_crop_source"],
                                   png_crop_bounds=old["png_crop_bounds"])
                for key in ("replace_field", "placement_decision", "display_height", "caption_override"):
                    if key in old and (key != "display_height" or new.get("source_kind") == MAIN_PNG_KIND):
                        new[key] = old[key]
                continue
        elif not choices:
            # 新结果没有位置对应时，保留旧图，同归属的新图由人工取舍。
            choices = [(i, 0) for i, new in enumerate(new_assets) if old["anchor"] and new["anchor"] == old["anchor"]]
        for candidate_index, _ in choices:
            new_assets[candidate_index]["reextract_conflict"] = True
        old["reviewed_decision"] = True
        retained.append(old)

    auto_assets = [new for index, new in enumerate(new_assets) if index not in removed]
    for asset in auto_assets:
        if asset.get("reextract_conflict"):
            asset["decision"] = "pending"
        # 新框跨进了人工舍弃的区域时，待确认后再采用。
        if asset.get("source_box") and any(
            discard.overlaps(area["box"], asset["source_box"]) and not discard.contains(area["box"], asset["source_box"])
            for area in record.get("source_exclusions", [])
        ):
            asset.update(decision="pending", reextract_conflict=True)
    extracted = sorted([*auto_assets, *retained], key=lambda asset: (asset.get("source_box") or [0, -1])[1])
    record["assets"] = [asset for asset in record["assets"] if asset["origin"] == "existing"] + extracted
    for asset in record["assets"]:
        before = asset.pop("decision_before_source_exclusion", None)
        if before is not None:
            asset["decision"] = before
        if discard.covered(record, asset.get("source_box")):
            asset["decision_before_source_exclusion"] = asset["decision"]
            asset["decision"] = "exclude"

    manifest = record["manifest"]
    crops = {crop["crop_path"]: crop for crop in manifest["crops"]}
    manifest["crops"] = [
        {**(crops.get(asset.get("original_crop") or asset["path"])
            or old_crops.get(asset.get("original_crop") or asset["path"], {})),
         "crop_path": asset.get("original_crop") or asset["path"], "source_box": asset["source_box"], "start_text": asset["title"],
         "anchor_path": asset["anchor"], "field_path": asset["anchor"]}
        for asset in extracted if asset.get("source_box")
    ]
    manifest["unresolved_crop_count"] = sum(not crop["anchor_path"] for crop in manifest["crops"])


@from_source
def _refresh_main_original(db, state, record, folder):
    from .original_cache_service import find_latest_task_original
    original = record.get("original")
    if not original or Path(original).name.startswith("人工补齐原拼接图-"):
        return folder
    rows = db.query(DetailSkuParameter).filter(DetailSkuParameter.sku == (record.get("mapping_sku") or record["sku"])).all()
    latest = find_latest_task_original({**record, "base_token": state["base_token"], "table_id": state["table_id"]}, rows)
    if not latest:
        if (record.get("original_source") or {}).get("data_source", "main") != "main":
            raise ValueError("主分支没有可核对的当前来源任务拼接图，不能沿用测试分支原图；请按SKU新建批次或补齐原图")
        return folder
    digest = _file_hash(latest)
    source = {"path": str(latest), "sha256": digest, "data_source": "main"}
    if (record.get("original_source") or {}).get("sha256") == digest and Path(original).is_file():
        record["original_source"] = source
        return folder
    import io
    content = io.BytesIO()
    with Image.open(latest) as image:
        image.convert("RGB").save(content, format="JPEG", quality=95)
    if Path(original).is_file() and _file_hash(original) == hashlib.sha256(content.getvalue()).hexdigest():
        record["original_source"] = source
        return folder
    crops = {crop["crop_path"]: crop for crop in (record.get("manifest") or {}).get("crops", [])}
    for asset in record["assets"]:
        if asset["origin"] != "extracted":
            continue
        crop = crops.get(asset.get("original_crop") or asset["path"], {})
        if (any(asset.get(key) for key in ("manual", "manual_technical_bounds", "reviewed_decision", "placement_decision", "replace_field", "display_height"))
                or "caption_override" in asset or asset["decision"] != "keep"
                or (crop and asset["anchor"] != (crop.get("anchor_path") or crop.get("field_path") or ""))):
            raise ValueError("主分支拼接图已更新，当前SKU有人工图片决定；请按SKU新建生成批次，核对新原图后重新审核")
    if record.get("source_exclusions") or record.get("manual_image_headings"):
        raise ValueError("主分支拼接图已更新，当前SKU有人工原图编辑；请按SKU新建生成批次后重新审核")
    folder = folder / f"source-{digest[:16]}"
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / "原拼接图.jpg"
    destination.write_bytes(content.getvalue())
    record.update(original=str(destination), original_source=source, extracted=False, annotated="", approved_revision=None)
    record["assets"] = [asset for asset in record["assets"] if asset["origin"] == "existing"]
    record.pop("manifest", None)
    record["warnings"].append("已读取主分支最新拼接图，旧自动裁图已失效，需重新审核")
    return folder


def load_existing_attachments(db, state, record, folder, client, *, download=None):
    options = _record_options(state["columns"], record, db)
    assets = []
    for name, tokens in record["input_attachments"].items():
        anchor = name.removeprefix(IMAGE_PREFIX)
        if anchor not in options:
            anchor = ""
        local = (download or client.download_record_attachments)(state["base_token"], state["table_id"], record["record_id"], tokens,
            folder / ("existing-" + _digest(name)[:12]))
        if len(local) != len(tokens):
            raise ValueError(f"附件下载数量不一致：{name}")
        captions = record.get("input_captions", {}).get(_caption_column(name), "")
        for index, path in enumerate(local):
            if path is None:
                record["warnings"].append(f"附件下载失败：{name} · 第 {index + 1} 张")
                continue
            image_error = ""
            try:
                with Image.open(path) as image:
                    if image.width * image.height > PIXEL_LIMIT:
                        raise ValueError("图片超过像素限制")
                    image.verify()
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                image_error = str(exc)
            assets.append({"id": _digest([name, tokens[index]])[:20], "path": str(path),
                "origin": "existing", "field_name": name, "anchor": anchor, "title": name,
                "decision": "pending" if image_error else "keep", "image_error": image_error,
                "score": None, "source_box": None,
                "captions": [{"text": line} for line in captions.splitlines() if line.strip() not in EMPTY_CAPTIONS]
                if index == len(local) - 1 else []})
    return assets


def _prepare(db, state, record, engines=None, source_markdown="", shared_order_paths=None, *, reextract=False):
    record["caption_replacements"] = caption_replacements.load(db)
    record["data_source"] = source_name(state)
    folder = _root(state["id"]) / record["record_id"]
    if reextract:
        folder /= f"reextract-{record['revision']}"
    elif record.get("last_published_revision") is not None:
        folder /= f"review-{record['revision']}"
    folder.mkdir(parents=True, exist_ok=True)
    request = {**state["request"], "image_source_mode": _image_mode(state, record)}
    if request["image_source_mode"] == "extract":
        record["technical_image_mode"] = record.get("technical_image_override") or state.get("technical_image_default", "screenshot")
    client = LarkClient()
    engines = engines if engines is not None else {}
    _resolve_mapping_identity(db, record)
    if record["data_source"] == "main" and not record.get("fill_source_task_id"):
        folder = _refresh_main_original(db, state, record, folder)
    if reextract and record["original"] and not Path(record["original"]).is_file():
        raise ValueError("原拼接图文件不可用，请先补齐再重新提取")
    if record["identity_note"] and record["identity_note"] not in record["warnings"]:
        record["warnings"].append(record["identity_note"])
    _freeze_history(db, record)
    _order(db, record, state["columns"], source_markdown, shared_order_paths)
    _select_standard_body(db, state, record)
    if not reextract and _needs_title_refresh(record):
        record["assets"] = [asset for asset in record["assets"] if asset["origin"] != "extracted"]
        record["extracted"] = False
    with _timing(record, "locate_original"):
        if not record["original"]:
            original = _cached_original(db, {**record, "base_token": state["base_token"], "table_id": state["table_id"]})
            if original:
                destination = folder / "原拼接图.jpg"
                with Image.open(original) as image:
                    image.convert("RGB").save(destination, quality=95)
                record["original"] = str(destination)
                record["original_source"] = {"path": str(original), "sha256": _file_hash(original),
                                             "data_source": record["data_source"]}
            if request["image_source_mode"] == "extract":
                if not record["original"] and record["image_path"]:
                    from features.parameter_extraction.image_processor import create_image_processor
                    if "processor" not in engines:
                        engines["processor"] = create_image_processor(locator_ocr_concurrency=3)
                    processor = engines["processor"]
                    processor.output_dir, processor.output_stem = folder, record["sku"] or record["record_id"]
                    located = processor.process_image(record["image_path"], category="批量参数图", mode="sku", path_is_parent=True)
                    if located.get("long_image_path"):
                        record["original"] = str(located["long_image_path"])
                    elif located.get("error"):
                        record["warnings"].append(str(located["error"]))
    if reextract and not record["original"]:
        raise ValueError("缺少原拼接图，请先补齐再重新提取")
    if not reextract:
        _save(db, state["id"], state, record)
    if not record["prepared"]:
        record["assets"] = load_existing_attachments(db, state, record, folder, client)
        record["prepared"] = True
        if not reextract:
            _save(db, state["id"], state, record)
    main_path = folder / "主图透图_保留全宽.png"
    main_original = folder / "主图透图_完整画布.png"
    if request["image_source_mode"] == "extract" and record["original"] and (reextract or not record.get("extracted")):
        previous = record["assets"] if reextract else []
        previous_manifest = record.get("manifest") or {}
        if reextract:
            record["assets"] = [asset for asset in previous if asset["origin"] == "existing"]
        if "extractor" not in engines:
            with _timing(record, "model_init"):
                engines["extractor"] = VisualAttachmentExtractor(device="gpu:0")
        extractor = engines["extractor"]
        mappings = _record_mappings(db, record)
        rules = image_path_rules.effective_rules(db, record.get('category'), state['columns'])
        with _timing(record, "extract"):
            manifest = extractor.extract(record["original"], state["columns"], folder / "crops", mappings,
                                         field_values=record["values"], detach_captions=True,
                                         **({'image_rules': rules} if rules else {}))
        record.setdefault("timings", {}).update(manifest.get("timings", {}))
        record["manifest"], record["annotated"] = manifest, manifest["annotated_path"]
        record["leading_image_headings"] = []
        record["source_structure"] = mapped_source_structure(manifest["source_structure"], mappings, state["columns"], record["leading_image_headings"])
        record["source_heading_order"] = list(record["source_structure"])
        # 将已确认的图片归属标记为可见标题，包含没有文字字段的原图分组。
        record["source_structure"].update({crop["anchor_path"]: True for crop in manifest["crops"]
                                           if crop.get("mapping_source") == "nearest_heading" and crop["anchor_path"]})
        record['configured_image_headings'] = list(dict.fromkeys(
            crop['anchor_path'] for crop in manifest['crops'] if crop.get('mapping_source') in {'minor_image_rule', 'global_image_rule'}
            and len(parse_parameter_path(crop['anchor_path'])) < 3))
        technical_crops = [crop for crop in manifest["crops"] if crop.get("anchor_path") == TECHNICAL_TITLE]
        options = _record_options(state["columns"], record, db)
        new_assets = []
        for index, crop in enumerate(manifest["crops"]):
            anchor = crop.get("anchor_path") or crop.get("field_path") or ""
            if anchor not in options:
                anchor = ""
            conflict = any(a["origin"] == "existing" and a["anchor"] == anchor for a in record["assets"])
            crop_id = f"crop-r{record['revision']}-{index + 1}" if reextract else f"crop-{index + 1}"
            asset = {"id": crop_id, "path": crop["crop_path"], "origin": "extracted",
                "field_name": IMAGE_PREFIX + anchor if anchor else "", "anchor": anchor, "title": crop["start_text"],
                "decision": "pending" if conflict else "keep", "score": crop["score"], "source_box": crop["source_box"],
                "captions": crop.get("captions", []), "source_leading_image": crop.get("source_leading_image", False)}
            if crop.get("free_width"):
                asset["free_width"] = True
            if not anchor and crop.get("mapping_source") == "parameter_above":
                asset["parameter_candidates"] = crop["mapping_candidates"]
            if anchor and parse_parameter_path(anchor)[:1] == (TECHNICAL_TITLE,) and crop.get("figure"):
                asset["original_crop"] = crop["crop_path"]
            new_assets.append(asset)
        ordering = {**record, "manifest": {**manifest}, "assets": copy.deepcopy([*record["assets"], *new_assets]),
                    "order_settings": order_service.layers(db, state, record), "order_columns": state["columns"],
                    "view_fields": state.get("view_fields", record.get("view_fields", []))}
        if reextract:
            _carry_image_decisions(ordering, copy.deepcopy(previous), previous_manifest)
        main_source = None
        if TECHNICAL_TITLE in options and _needs_main_png(ordering):
            with _timing(record, "main_png"):
                main_source = prepare_main_png(record.get("image_path", ""), main_path, source_copy=main_original)
        record["main_png_missing_crop"] = bool(main_source and not technical_crops)
        for crop, asset in zip(manifest["crops"], new_assets):
            anchor, crop_id = asset["anchor"], asset["id"]
            if asset.get("original_crop"):
                caption_box = crop.get("caption_box")
                device = crop.get("device_crop")
                if device:
                    asset.update(device_crop=device, device_box=crop["device_box"])
                use_main = anchor == TECHNICAL_TITLE and main_source and len(technical_crops) == 1
                if use_main:
                    asset.update(id="main-png", path=str(main_path), source_kind=MAIN_PNG_KIND,
                                 source_name=main_source.name, preserves_source_width=True, png_original=str(main_original))
                if use_main or device:
                    if not crop.get("caption_split_safe"):
                        asset["caption_warning"] = "图注未能安全拆分，请核对完整原截图"
                    elif caption_box and not asset["captions"]:
                        caption_path = folder / f"{crop_id}-原图注.png"
                        with Image.open(record["original"]) as original:
                            original.crop(tuple(caption_box)).save(caption_path)
                        asset.update(caption_image=str(caption_path),
                                     caption_warning="图注文字待核对，已保留原图注")
                else:
                    if anchor == TECHNICAL_TITLE and main_source:
                        asset["caption_warning"] = "设备与图注未能安全拆分，已保留原截图"
                    if caption_box and asset["captions"]:
                        device_path = folder / f"{crop_id}-设备.png"
                        left, top, right, _ = crop["source_box"]
                        with Image.open(record["original"]) as original:
                            original.crop((left, top, right, asset["captions"][0]["bbox"][1])).save(device_path)
                        asset["path"] = str(device_path)
            record["assets"].append(asset)
        if main_source and len(technical_crops) != 1:
            conflict = any(a["origin"] == "existing" and a["anchor"] == TECHNICAL_TITLE for a in record["assets"])
            record["assets"].append(_standalone_main_png(main_path, main_original, main_source, conflict))
        record["extracted"] = True
        if reextract:
            _carry_image_decisions(record, previous, previous_manifest)
            _prepare_reassigned_technical_crops(record, folder)
        else:
            _save(db, state["id"], state, record)
    elif request["image_source_mode"] == "extract":
        for asset in record["assets"]:
            if asset.get("source_kind") != MAIN_PNG_KIND or asset.get("preserves_source_width"):
                continue
            with _timing(record, "main_png"):
                main_source = prepare_main_png(record.get("image_path", ""), main_path, source_copy=main_original)
            if main_source:
                asset.update(path=str(main_path), source_name=main_source.name, preserves_source_width=True,
                             png_original=str(main_original))
    main_asset = _main_png(record)
    if main_asset:
        previously_associated = main_asset.get("associated_source_crop")
        selected_figure = _associate_main_png(record, main_asset, folder)
        if selected_figure or previously_associated or main_asset.get("measurement_version") != MAIN_PNG_MEASUREMENT_VERSION:
            _measure_main_png(db, state, record, main_asset, selected_figure)
    if reextract:
        _annotate_manual_crops(state, record, folder=folder)
    if (request["image_source_mode"] == "existing" and record.get("attachment_reference_revision") is not None
            and record.get("attachment_layout_version") != ATTACHMENT_LAYOUT_VERSION):
        _prepare_attachment_replacements(db, state, record, folder)
        _save(db, state["id"], state, record)
    order_service.freeze(db, state, record)
    layout = _attachment_layout(record) or {}
    design = detail.generation_design_template(
        db, record, engines.get("template"), engines.get("category_templates"),
        base_token=state["base_token"], table_id=state["table_id"]
    )
    template = (design or layout.get("reference", {}).get("template")
                or (engines["template"] if "template" in engines else detail.load_template(db)["template"]))
    with _timing(record, "render"):
        _render(record, template, folder, engines=engines)
    record["template"] = template
    record.pop("generation_design_template", None)
    record["issues"] = _issues(record)
    record["warnings"] = [warning for warning in record["warnings"] if warning != "无可用图片，按文字参数图生成"]
    if not attachments_available(record) and record.get("technical_image_mode") != "none":
        record["warnings"].append("无可用图片，按文字参数图生成")
    record["status"] = "blocked" if record["issues"] else "needs_review"


def attachments_available(record):
    return any(asset["anchor"] for asset in _included_assets(record))


def reserve(db, task_id, operation, ids, revisions=None, *, generated_only=None):
    with _lock(task_id):
        state = _load(db, task_id)
        if state.get("operation"):
            raise ValueError("任务正在处理，请等待当前操作结束")
        if state.get("trial_device_box_crop") and operation in {"publish", "sync_views"}:
            raise ValueError("设备框试跑批次仅供本地审核")
        if operation == "publish" and generated_only is not None:
            state["publish_generated_only"] = generated_only
        if operation == "sync_views":
            state["operation"], state["operation_ids"], state["error"] = "sync_views", [], ""
            _save(db, task_id, state)
            return
        selected = [r for r in state["records"] if r["record_id"] in set(ids)]
        if not selected or len(selected) != len(set(ids)):
            raise ValueError("请选择本任务内的记录")
        for record in selected:
            if revisions is not None and revisions.get(record["record_id"]) != record["revision"]:
                raise ValueError("审核版本已变化，请刷新列表")
            if operation == "publish" and (record["status"] not in {"approved", "publish_failed"}
                    or record["approved_revision"] != record["revision"]):
                raise ValueError(f"请先审核通过当前版本：{record['sku']}")
            if operation == "reextract" and _image_mode(state, record) != "extract":
                raise ValueError(f"已有附件模式不能重新提取图片：{record['sku']}")
            if (operation in {"prepare", "reextract"} and record["status"] != "published"
                    and not record.get("excluded_after_publish")
                    and (record["journal"] or record.get("text_journal") or record.get("attachment_write"))):
                raise ValueError("已有写回进度，请先重试写回；需要修改时请新建任务")
        if operation in {"prepare", "reextract"}:
            client, schemas = None, None
            unpublished = [r for r in selected if r["status"] != "published" and not r.get("excluded_after_publish")]
            current_records = None
            if unpublished:
                client = LarkClient()
                schemas = client.list_fields(state["base_token"], state["table_id"])
                current_records = client.list_records(state["base_token"], state["table_id"])
                current = {r["record_id"]: r.get("fields") or {} for r in current_records}
                refreshed = []
                for record in unpublished:
                    if record["record_id"] not in current:
                        raise ValueError(f"飞书记录不存在或已删除：{record['sku']}")
                    fields = current[record["record_id"]]
                    populated = [f for f in schemas if cell_text(fields.get(_name(f))) not in {"", "-", "—", "–"}]
                    parameters, _, invalid = _parameter_columns(populated, state["request"])
                    if invalid:
                        raise ValueError(f"飞书有值的参数字段路径无效或重复：{invalid[0]}")
                    values = _parameter_values(fields, parameters)
                    if set(values) & set(record.get("new_parameters", {})):
                        raise ValueError(f"飞书已有人工新增参数，请重新核对：{record['sku']}")
                    refreshed.append((record, values))
                for record, values in refreshed:
                    record["base_values"] = values.copy()
                    record["values"] = {**values, **record.get("new_parameters", {})}
                    state["columns"] = list(dict.fromkeys([*state["columns"], *values]))
                state["schemas"] = schemas
            for record in selected:
                if record["status"] == "published" or record.get("excluded_after_publish"):
                    if client is None:
                        client = LarkClient()
                        schemas = client.list_fields(state["base_token"], state["table_id"])
                    _reopen_published(state, record, client, schemas)
                record.update(status="preparing", approved_revision=None, issues=[], revision=record["revision"] + 1)
            if not state.get("trial_device_box_crop"):
                candidate_paths = {path for record in selected for path, value in record["values"].items()
                                   if value.startswith(detail.REFERENCE_PREFIXES)}
                references = []
                if candidate_paths:
                    client = client or LarkClient()
                    schemas = schemas if schemas is not None else client.list_fields(state["base_token"], state["table_id"])
                    parameters, _, _ = _parameter_columns(schemas, state["request"])
                    references = detail._reference_only_parameters(current_records if current_records is not None else client.list_records(state["base_token"], state["table_id"]),
                        [(name, target) for name, target in parameters if target in candidate_paths])
                for record in selected:
                    record["reference_values"] = {path: value for path, value in record["values"].items()
                                                  if path in references and value.startswith(detail.REFERENCE_PREFIXES)}
        state["operation"], state["operation_ids"], state["error"] = operation, ids, ""
        _save(db, task_id, state)


def review_action(db, task_id, ids, action, revisions):
    with _lock(task_id):
        state = _load(db, task_id)
        if state.get("operation"):
            raise ValueError("任务正在处理")
        selected = [r for r in state["records"] if r["record_id"] in set(ids)]
        if not selected or len(selected) != len(set(ids)):
            raise ValueError("请选择有效记录")
        _refresh_legacy_review_issues(selected)
        for record in selected:
            if revisions.get(record["record_id"]) != record["revision"] or record["status"] in {"preparing", "publishing"}:
                raise ValueError("记录版本或状态已变化，请刷新")
            if action == "approve" and (_issues(record) or record["status"] not in {"needs_review", "approved"}):
                raise ValueError(f"此记录仍有待处理项：{record['sku']}")
        for record in selected:
            if action == "exclude" and record["status"] == "published":
                record["excluded_after_publish"] = True
            record["status"] = "approved" if action == "approve" else "excluded"
            record["approved_revision"] = record["revision"] if action == "approve" else None
        needs_finish = all(r["status"] in TERMINAL for r in state["records"]) and any(r["status"] == "published" for r in state["records"])
        if needs_finish:
            state["operation"], state["operation_ids"] = "sync_views", []
        _save(db, task_id, state)
        return needs_finish


def confirm_main_png_effect(db, task_id, ids, revisions, reason):
    issue = MAIN_PNG_REVIEW_REASONS[reason]
    selected_ids = set(ids)
    with _lock(task_id):
        state = _load(db, task_id)
        if state.get("operation"):
            raise ValueError("任务正在处理，请等待当前操作结束")
        selected = [row for row in state["records"] if row["record_id"] in selected_ids]
        if not selected or len(selected) != len(selected_ids):
            raise ValueError("请选择有效记录")
        for row in selected:
            asset = _main_png(row)
            if revisions.get(row["record_id"]) != row["revision"] or row["status"] != "blocked" or not placement.editable(row):
                raise ValueError(f"记录版本或状态已变化，请刷新：{row['sku']}")
            if not asset or "reference_height" not in asset or issue not in _main_png_issues(row, asset):
                raise ValueError(f"当前版本没有这一项提示：{row['sku']}")
            if not all(Path(path).is_file() for path in (row["original"], row["generated"], asset["path"])):
                raise ValueError(f"原图或生成图未就绪：{row['sku']}")
        for row in selected:
            _accept_main_png_effect(row, [issue])
        _save(db, task_id, state)
        return {"records": [batch_store.summary(row) for row in selected]}


def _accept_main_png_effect(record, issues):
    accepted = list(dict.fromkeys([*_main_png_confirmed_issues(record), *issues]))
    record["main_png_confirmation"] = {"revision": record["revision"], "issues": accepted}
    remaining = [existing for existing in record["issues"] if existing not in accepted]
    record["issues"] = list(dict.fromkeys([*remaining, *_issues(record)]))
    record["status"] = "blocked" if record["issues"] else "needs_review"


def reserve_automatic_screenshot_publish(db, task_id):
    with _lock(task_id):
        state = _load(db, task_id)
        if state["operation"] or not state["request"].get("automatic_screenshot_writeback"):
            return False
        eligible = []
        for record in state["records"]:
            if record["status"] == "blocked":
                asset = _main_png(record)
                if asset and "reference_height" in asset:
                    issues = [issue for issue in _main_png_issues(record, asset)
                              if issue in MAIN_PNG_REVIEW_REASONS.values()]
                    if issues and all(path and Path(path).is_file()
                                      for path in (record["original"], record["generated"], asset["path"])):
                        _accept_main_png_effect(record, issues)
            if record["status"] in {"needs_review", "approved"} and not _issues(record):
                record.update(status="approved", approved_revision=record["revision"])
                eligible.append(record["record_id"])
        if eligible:
            state.update(operation="publish", operation_ids=eligible, error="")
        _save(db, task_id, state)
        return bool(eligible)


def _attachment_cells(raw):
    return raw.get("fields") or {}


def _cell(client, state, record_id, name, expected=None):
    # 重试时必须核对真实单元格，不能只相信上一次调用是否抛错。
    for delay in (0, 1, 2, 4, 8):
        if delay:
            time.sleep(delay)
        record = client.get_record(state["base_token"], state["table_id"], record_id, field_names=[name])
        value = record.get("fields", {}).get(name) or []
        if expected is None or expected(value):
            return value
    return value


def _recover_uploads(current, journal):
    for upload in journal["uploads"].values():
        if upload.get("pending") and not upload["tokens"]:
            recovered = [item["file_token"] for item in current if item.get("file_token") not in (journal["old_tokens"] or [])
                         and item.get("name") == upload["filename"] and int(item.get("size", -1)) == upload["size"]]
            if len(recovered) > 1:
                raise ValueError("发现重复上传，需要人工确认")
            if recovered:
                upload["tokens"] = recovered


def _write_cell(client, state, record, name, paths, replace, db):
    paths = list({_file_hash(path): path for path in paths}.values())
    journal = record["journal"].setdefault(name, {"old_tokens": None, "uploads": {}, "done": False})
    current = _cell(client, state, record["record_id"], name)
    tokens = _tokens(current)
    if journal["done"]:
        if tokens != journal["final_tokens"]:
            raise ValueError(f"写回后附件被更改：{name}")
        return
    if journal["old_tokens"] is None:
        expected = record["output_before"].get(name, []) if is_output(name) else record["input_attachments"].get(name, [])
        if tokens != expected:
            raise ValueError(f"附件内容与审核时不一致：{name}")
        if tokens and not replace:
            raise ValueError(f"已有附件需重新审核：{name}")
        journal["old_tokens"] = tokens
        _save(db, state["id"], state, record)
    _recover_uploads(current, journal)
    _save(db, state["id"], state, record)
    known = set(journal["old_tokens"]) | {t for upload in journal["uploads"].values() for t in upload.get("tokens", [])}
    if set(tokens) - known:
        raise ValueError(f"附件单元格发生并发修改：{name}")
    for path in paths:
        key = _file_hash(path)
        upload = journal["uploads"].setdefault(key, {"filename": Path(path).name, "size": Path(path).stat().st_size, "tokens": []})
        if upload["tokens"] and not set(upload["tokens"]).issubset(tokens):
            raise ValueError(f"本次上传的附件已被更改：{name}")
        if not upload["tokens"]:
            # 调用成功但响应丢失时，仅接管名字、大小都符合且不属于旧结果的唯一附件。
            recovered = [item["file_token"] for item in current if item.get("file_token") not in journal["old_tokens"]
                and item.get("name") == upload["filename"] and int(item.get("size", -1)) == upload["size"]]
            if len(recovered) > 1:
                raise ValueError(f"发现重复上传，需要人工确认：{name}")
            if recovered:
                upload["tokens"] = recovered
            else:
                upload["pending"] = True
                _save(db, state["id"], state, record)
                client.upload_record_attachments(state["base_token"], state["table_id"], record["record_id"], name, [path])
                latest = _cell(client, state, record["record_id"], name,
                               expected=lambda value: len(set(_tokens(value)) - set(tokens)) == 1)
                upload["tokens"] = [token for token in _tokens(latest) if token not in tokens]
                if len(upload["tokens"]) != 1:
                    raise ValueError(f"上传后无法确认附件：{name}")
                current, tokens = latest, _tokens(latest)
            _save(db, state["id"], state, record)
    desired = [token for path in paths for token in journal["uploads"][_file_hash(path)]["tokens"]]
    old = [token for token in journal["old_tokens"] if token in tokens]
    if old:
        client.remove_record_attachments(state["base_token"], state["table_id"], record["record_id"], name, old)
    final = _tokens(_cell(client, state, record["record_id"], name,
                          expected=lambda value: _tokens(value) == desired))
    if final != desired:
        raise ValueError(f"附件内容或顺序回读不一致：{name}")
    journal.update(done=True, final_tokens=final)
    _save(db, state["id"], state, record)


def _attachment_matches(fields, expected, *, require_fields=False):
    return all((not require_fields or name in fields) and _tokens(fields.get(name)) == tokens
               for name, tokens in expected.items())


def _extracted_image_field(asset):
    return asset.get("replace_field") or IMAGE_PREFIX + asset["anchor"]


def _extracted_images(state, record):
    if _image_mode(state, record) != "extract":
        return
    for asset in _included_assets(record):
        if asset["origin"] == "extracted":
            yield _extracted_image_field(asset), asset


def _caption_writes(state, record):
    lines = {}
    for name, asset in _extracted_images(state, record):
        target = _caption_column(name)
        lines.setdefault(target, []).extend(
            text for line in _asset_captions(record, asset)
            if (text := caption_text(line).strip()) not in EMPTY_CAPTIONS
        )
    before = record.get("input_captions", {})
    captions = {name: "\n".join(notes) for name, notes in lines.items() if notes or name in before}
    if _image_mode(state, record) == "extract":
        for name in record.get("previous_caption_fields", []):
            captions.setdefault(name, "")
        for name in record.get("caption_placeholder_fields", []):
            if captions.get(name, before.get(name, "")) in EMPTY_CAPTIONS:
                captions[name] = "-"
    return captions


def _captions_match(fields, expected):
    return all(_caption_cell_text(fields.get(name)) == value for name, value in expected.items())


def _validate_captions(record, fields, schemas, desired):
    by_name = {_name(field): field for field in schemas}
    for name in desired:
        if name in by_name and str(by_name[name].get("type")) not in {"text", "1"}:
            raise ValueError(f"图注字段不是文本：{name}")
    expected = dict(record.get("input_captions", {}))
    journal = record.get("attachment_write", {})
    done = record.get("caption_update_done") or journal.get("done")
    pending = record.get("caption_update_pending") or journal.get("update_pending")
    current = _caption_cells(fields, schemas)
    if pending and _captions_match(fields, desired):
        expected.update(desired)
    elif done and desired:
        raise ValueError("已写回图注发生变化，请重新读取审核")
    # 横线与空白都没有图注内容；写回本身仍按实际值回读核验。
    changed = _changed_fields(
        {name: value for name, value in expected.items() if value not in EMPTY_CAPTIONS},
        {name: value for name, value in current.items() if value not in EMPTY_CAPTIONS}, empty="",
    )
    if changed:
        raise ValueError(f"飞书图注已变化：{', '.join(changed)}")


def _upload_attachment_fields(client, state, record, writes, replace_names, initial_fields, db):
    journal = record.get("attachment_write")
    if not journal:
        before = {name: _tokens(initial_fields.get(name)) for name in writes}
        for name, tokens in before.items():
            expected = record["output_before"].get(name, []) if is_output(name) else record["input_attachments"].get(name, [])
            if tokens != expected or (tokens and name not in replace_names):
                raise ValueError(f"已有附件需重新审核：{name}")
        journal = record["attachment_write"] = {"before": before, "uploads": {}, "desired": {},
                                                "update_pending": False, "done": False}
        _save(db, state["id"], state, record)
    if journal["done"]:
        return
    desired = {}
    for name, paths in writes.items():
        tokens = []
        for path in dict.fromkeys(paths):
            key = _file_hash(path)
            upload = journal["uploads"].setdefault(key, {"token": "", "pending": False})
            if not upload["token"]:
                if upload["pending"]:
                    if journal["update_pending"]:
                        raise ValueError("记录更新结果尚待核对，不能重新上传素材")
                    warning = "重传结果不明的素材可能留下未绑定副本，不会追加到附件格"
                    if warning not in record["warnings"]:
                        record["warnings"].append(warning)
                upload["attempts"] = upload.get("attempts", 0) + 1
                upload["pending"] = True
                record["publish_stage"] = f"上传素材：{Path(path).name}"
                _save(db, state["id"], state, record)
                try:
                    with _timing(record, "upload"):
                        upload["token"] = client.upload_attachment_image(state["base_token"], path)
                except Exception as exc:
                    upload["last_error"] = str(exc)
                    if isinstance(exc, LarkApiError) and exc.code in {99991679, 1254290}:
                        upload["pending"] = False
                    _save(db, state["id"], state, record)
                    raise
                upload["pending"] = False
                _save(db, state["id"], state, record)
            if upload["token"] not in tokens:
                tokens.append(upload["token"])
        desired[name] = tokens
    journal["desired"] = desired
    record["publish_stage"] = "素材齐全，等待写回"
    _save(db, state["id"], state, record)


def _write_attachment_fields(client, state, record, writes, db):
    journal = record["attachment_write"]
    if journal["done"]:
        return
    desired = journal["desired"]
    # 参数快照沿用CLI字段格式；原生接口仅核对附件token，避免文本表示差异误报变化。
    current = client.get_record(state["base_token"], state["table_id"], record["record_id"])
    schemas = client.list_fields(state["base_token"], state["table_id"])
    fields = current.get("fields") or {}
    captions = _caption_writes(state, record)
    _validate_captions(record, fields, schemas, captions)
    _validate_inputs(state, record, fields, schemas)
    if any(not Path(path).is_file() or _file_hash(path) != digest for path, digest in record["render_hashes"].items()):
        raise ValueError("本地审核图片在上传期间发生变化，请重新生成审核")
    schema_by_name = {_name(f): f for f in schemas}
    if any(not _is_attachment(schema_by_name.get(name, {})) for name in writes):
        raise ValueError("附件字段已删除或类型改变，请重新审核")
    if not captions.keys() <= schema_by_name.keys():
        raise ValueError("图注字段已删除，请重新审核")
    if journal["update_pending"] and _attachment_matches(fields, desired) and _captions_match(fields, captions):
        journal["done"] = True
        _save(db, state["id"], state, record)
        return
    journal["update_pending"] = True
    _save(db, state["id"], state, record)
    error = None
    try:
        updated = client.update_attachment_fields(state["base_token"], state["table_id"], record["record_id"],
            {**{name: [{"file_token": token} for token in tokens] for name, tokens in desired.items()}, **captions})
    except Exception as exc:
        error, updated = exc, {}
    updated_fields = updated.get("fields") or {}
    confirmed = (_attachment_matches(updated_fields, desired, require_fields=True)
                 and captions.keys() <= updated_fields.keys() and _captions_match(updated_fields, captions))
    if not confirmed:
        for delay in (0, 1, 2, 4, 8):
            if delay:
                time.sleep(delay)
            rows = client.get_attachment_records(state["base_token"], state["table_id"], [record["record_id"]])
            fields = rows[0].get("fields") or {}
            if _attachment_matches(fields, desired) and _captions_match(fields, captions):
                confirmed = True
                break
    if not confirmed:
        raise error or ValueError("附件或图注更新后尚未核验成功，请重试写回")
    journal["done"] = True
    _save(db, state["id"], state, record)


def _changed_fields(expected, current, *, empty=None):
    return sorted(name for name in expected.keys() | current.keys()
                  if expected.get(name, empty) != current.get(name, empty))


def _validate_inputs(state, record, fields, schemas):
    created_text_fields = set(state.get("created_text_fields", [])) - set(record.get("written_parameter_fields", []))
    checked_fields = copy.deepcopy(fields)
    attachments = record.get("attachment_write")
    if attachments:
        applied = (attachments["update_pending"] and bool(attachments["desired"])
                   and _attachment_matches(fields, attachments["desired"]))
        if not applied and (attachments["done"] or not _attachment_matches(fields, attachments["before"])):
            raise ValueError("附件单元格在写回期间发生变化，请重新核对")
        if applied:
            for name in attachments["before"]:
                if not is_output(name):
                    checked_fields[name] = [{"file_token": t} for t in record["input_attachments"].get(name, [])]
    for name in created_text_fields:
        field = next((f for f in schemas if _name(f) == name), None)
        if field and str(field.get("type")) not in {"text", "1"}:
            raise ValueError(f"新字段类型发生变化：{name}")
        value = cell_text(fields.get(name)).strip()
        desired = record.get("new_parameters", {}).get(name, "")
        if value and value != desired:
            raise ValueError(f"新字段出现未经审核的值：{name}")
        if name in record.get("text_journal", {}) and record["text_journal"][name].get("done") and value != desired:
            raise ValueError(f"已写入的新字段被更改：{name}")
        checked_fields.pop(name, None)
    schemas = [f for f in schemas if _name(f) not in created_text_fields]
    for name, journal in record["journal"].items():
        if not is_output(name) and journal["old_tokens"] is not None:
            _recover_uploads(fields.get(name) or [], journal)
            known = set(journal["old_tokens"]) | {t for upload in journal["uploads"].values() for t in upload["tokens"]}
            if set(_tokens(fields.get(name))) - known:
                raise ValueError("分级附件在写回期间发生变化")
            checked_fields[name] = [{"file_token": t} for t in record["input_attachments"].get(name, [])]
    request = state["request"]
    identity_fields = {"sku": request.get("sku_field", "商品编号"),
                       "product_name": request.get("name_field", "商品名称"),
                       "product_model": request.get("model_field", "型号"), "image_path": "主图详情图片路径"}
    identity = _source_identity(checked_fields, request)
    changed = [identity_fields[key] for key, value in identity.items() if record[key] != value]
    if changed:
        raise ValueError(f"飞书商品信息已变化：{', '.join(changed)}")
    populated = [f for f in schemas if cell_text(checked_fields.get(_name(f))) not in {"", "-", "—", "–"}]
    parameters, _, invalid = _parameter_columns(populated, request)
    if invalid:
        raise ValueError(f"飞书有值的参数字段路径无效或重复：{invalid[0]}")
    values = _parameter_values(checked_fields, parameters)
    changed = _changed_fields(record.get("base_values", record["values"]), values)
    if changed:
        raise ValueError(f"飞书参数值已变化：{', '.join(changed)}")
    inputs = {name: tokens for field in schemas if _is_attachment(field) and not is_output(name := _name(field))
              and (tokens := _tokens(checked_fields.get(name)))}
    changed = _changed_fields(record["input_attachments"], inputs, empty=[])
    if changed:
        raise ValueError(f"飞书输入附件已变化：{', '.join(changed)}")


def _write_new_parameters(client, state, record, db):
    for name, value in record.get("new_parameters", {}).items():
        current = cell_text(_cell(client, state, record["record_id"], name))
        journal = record.setdefault("text_journal", {}).setdefault(name, {"value": value, "done": False})
        if current == value:
            journal["done"] = True
            _save(db, state["id"], state, record)
            continue
        if current.strip() or journal["done"]:
            raise ValueError(f"新字段已有其他值，拒绝覆盖：{name}")
        _save(db, state["id"], state, record)
        client.batch_update_records(state["base_token"], state["table_id"], {record["record_id"]: {name: value}})
        if cell_text(_cell(client, state, record["record_id"], name,
                           expected=lambda current: cell_text(current) == value)) != value:
            raise ValueError(f"新字段写回后核验失败：{name}")
        journal["done"] = True
        _save(db, state["id"], state, record)


def _write_legacy_captions(client, state, record, db):
    desired = _caption_writes(state, record)
    if not desired:
        return
    base, table, record_id = state["base_token"], state["table_id"], record["record_id"]
    schemas = client.list_fields(base, table)
    fields = client.get_record(base, table, record_id).get("fields") or {}
    _validate_captions(record, fields, schemas, desired)
    if not desired.keys() <= {_name(field) for field in schemas}:
        raise ValueError("图注字段已删除，请重新审核")
    if not _captions_match(fields, desired):
        record["caption_update_pending"] = True
        _save(db, state["id"], state, record)
        client.batch_update_records(base, table, {record_id: desired})
        for name, value in desired.items():
            actual = _cell(client, state, record_id, name, expected=lambda raw: _caption_cell_text(raw) == value)
            if _caption_cell_text(actual) != value:
                raise ValueError(f"图注写回后核验失败：{name}")
    record.update(caption_update_pending=True, caption_update_done=True)
    _save(db, state["id"], state, record)


def _publish(db, state):
    with _table_lock(state):
        plan = _publish_plan(db, state)
    client, eligible, output_names, existing, initial_records = plan
    _publish_pipeline(db, state, client, eligible, output_names, existing, initial_records)
    if not state.get("publish_generated_only"):
        with _table_lock(state):
            _sync_views(client, state, db)


def _validate_writeback_snapshot(state, record, fields, schemas, *, check_local=True):
    _validate_captions(record, fields, schemas, _caption_writes(state, record))
    _validate_inputs(state, record, fields, schemas)
    if check_local and any(not Path(path).is_file() or _file_hash(path) != digest for path, digest in record["render_hashes"].items()):
        raise ValueError("本地审核图片已变化，请重新生成审核")
    outputs = set(record["output_before"]) | {_name(f) for f in schemas if is_output(_name(f))}
    for name in sorted(outputs):
        if (name not in record["journal"] and name not in record.get("attachment_write", {}).get("before", {})
                and _tokens(fields.get(name)) != record["output_before"].get(name, [])):
            raise ValueError(f"飞书已有生成结果已变化：{name}")


def _publish_plan(db, state):
    client = LarkClient()
    schemas = client.list_fields(state["base_token"], state["table_id"])
    current = {r["record_id"]: r for r in client.list_records(state["base_token"], state["table_id"])}
    selected = [r for r in state["records"] if r["record_id"] in state["operation_ids"]]
    eligible = []
    for record in selected:
        try:
            if record["record_id"] not in current:
                raise ValueError("飞书记录不存在或已删除")
            fields = current[record["record_id"]].get("fields") or {}
            _validate_writeback_snapshot(state, record, fields, schemas)
            eligible.append(record)
        except Exception as exc:
            record.update(status="blocked", approved_revision=None, issues=[str(exc)])
    max_pages = max([7, *(len(r["pages"]) for r in eligible)])
    chart_names = _chart_fields(state)
    if state.get("publish_generated_only"):
        chart_names = [name for name in chart_names if name != "原参数图"]
        max_pages = max((len(row["pages"]) for row in eligible if len(row["pages"]) > 1), default=0)
    output_names = [f"参数图_第{i}页" for i in range(1, max_pages + 1)] + chart_names
    ordered_paths = list(dict.fromkeys(path for r in state["records"] for path in r.get("ordered_paths", state["columns"])))
    def image_order(name):
        path = parse_parameter_path(name.removeprefix(IMAGE_PREFIX))
        rank = next((i for i, full in enumerate(ordered_paths) if parse_parameter_path(full)[:len(path)] == path), len(ordered_paths))
        return rank, len(path), name
    existing = {_name(field): field for field in schemas}
    # 重写需要先上传所有文件，再一次替换。逐格上传无法保留完整的旧版直到新素材齐全。
    for record in eligible[:]:
        if record.get("last_published_revision") is None:
            continue
        writes, _ = _attachment_writes(state, record, output_names, existing)
        if any(Path(path).stat().st_size > 20 * 1024 * 1024 for paths in writes.values() for path in paths):
            record.update(status="blocked", approved_revision=None, issues=["重写附件超过20MB，请缩小文件后重新审核"])
            eligible.remove(record)
    image_names = sorted({name for record in eligible for name, _ in _extracted_images(state, record)}, key=image_order)
    text_names = list(dict.fromkeys(name for r in eligible for name in r.get("new_parameters", {})))
    for name in text_names:
        if name in existing and str(existing[name].get("type")) not in {"text", "1"}:
            raise ValueError(f"同名新字段不是文字，拒绝转换：{name}")
    names = output_names + image_names
    for name in names:
        if name in existing and not _is_attachment(existing[name]):
            raise ValueError(f"同名字段不是附件，拒绝转换：{name}")
    captions = list(dict.fromkeys(name for record in eligible for name in _caption_writes(state, record)))
    paired = {_caption_column(name) for name in [*image_names, *(name for name, field in existing.items()
              if _is_attachment(field) and not is_output(name))]}
    placeholder_fields = list(dict.fromkeys([*captions, *(name for name, field in existing.items()
        if name in paired and str(field.get("type")) in {"text", "1"})]))
    for record in eligible:
        if (_image_mode(state, record) == "extract" and not record.get("caption_update_pending")
                and not (record.get("attachment_write") or {}).get("update_pending")):
            record["caption_placeholder_fields"] = placeholder_fields
    missing = [name for name in dict.fromkeys([*text_names, *names, *captions]) if name not in existing]
    if eligible and missing:
        state["new_image_fields"].extend(name for name in image_names if name not in existing and name not in state["new_image_fields"])
        state["new_image_fields"].sort(key=image_order)
        state.setdefault("created_text_fields", []).extend(name for name in text_names
            if name not in existing and name not in state.get("created_text_fields", []))
        _save(db, state["id"], state)
        client.create_fields(state["base_token"], state["table_id"], [{"name": name, "type": "text" if name in text_names or name in captions else "attachment", "description": f"批量参数图任务 {state['id']}"} for name in missing])
    try:
        fresh_schemas = client.list_fields(state["base_token"], state["table_id"])
        if missing:
            fresh_names = {_name(field) for field in fresh_schemas}
            missing_after_create = [name for name in missing if name not in fresh_names]
            if missing_after_create:
                raise LarkApiError(f"建列后未读到字段，请重试写回：{', '.join(missing_after_create)}")
            current = {r["record_id"]: r for r in client.list_records(state["base_token"], state["table_id"])}
    except LarkApiError as exc:
        for record in eligible:
            record.update(status="publish_failed", issues=[str(exc)])
        eligible = []
    checked = []
    for record in eligible:
        try:
            fields = current.get(record["record_id"], {}).get("fields", {})
            _validate_captions(record, fields, fresh_schemas, _caption_writes(state, record))
            _validate_inputs(state, record, fields, fresh_schemas)
            checked.append(record)
        except ValueError as exc:
            record.update(status="blocked", approved_revision=None, issues=[str(exc)])
    _save(db, state["id"], state)
    return client, checked, output_names, existing, current


def _attachment_writes(state, record, output_names, existing):
    writes = {name: [record["original"] if name == "原参数图" else record["generated"]]
               for name in _chart_fields(state) if name in output_names}
    existing_pages = [name for name in existing if page_number(name)]
    for name in dict.fromkeys([name for name in output_names if page_number(name)] + existing_pages):
        index = page_number(name) - 1
        writes[name] = [record["pages"][index]] if len(record["pages"]) > 1 and index < len(record["pages"]) else []
    replace_names = set(writes)
    if _image_mode(state, record) == "extract":
        for name in record.get("previous_image_fields", {}):
            writes[name] = []
            replace_names.add(name)
    for name, asset in _extracted_images(state, record):
        writes.setdefault(name, []).append(asset["path"])
        if _caption_image(asset):
            writes[name].append(_caption_image(asset))
        if asset.get("replace_field"):
            replace_names.add(name)
    return writes, replace_names


def _publish_pipeline(db, state, client, eligible, output_names, existing, initial_records):
    from database import SessionLocal
    ready = Queue(maxsize=2)
    slots = threading.Semaphore(3)

    def upload_records():
        with SessionLocal() as upload_db:
            try:
                for record in eligible:
                    slots.acquire()
                    try:
                        fresh = initial_records[record["record_id"]]
                        record["status"], record["issues"] = "publishing", []
                        writes, replace_names = _attachment_writes(state, record, output_names, existing)
                        legacy = bool(record["journal"]) or any(Path(path).stat().st_size > 20 * 1024 * 1024
                            for paths in writes.values() for path in paths)
                        if not legacy:
                            _upload_attachment_fields(client, state, record, writes, replace_names, fresh.get("fields") or {}, upload_db)
                        ready.put((record, writes, replace_names, legacy))
                    except Exception as exc:
                        upload_db.rollback()
                        record.update(status="publish_failed", issues=[f"{record.get('publish_stage', '写回前核对')}：{exc}"])
                        _save(upload_db, state["id"], state, record)
                        slots.release()
            finally:
                ready.put(None)

    with ThreadPoolExecutor(max_workers=1) as executor:
        producer = executor.submit(upload_records)
        while (item := ready.get()) is not None:
            record, writes, replace_names, legacy = item
            try:
                with _table_lock(state), _timing(record, "writeback"):
                    record["publish_stage"] = "核对并更新记录"
                    _save(db, state["id"], state, record)
                    if legacy or record.get("new_parameters") or record.get("attachment_write", {}).get("done"):
                        schemas = client.list_fields(state["base_token"], state["table_id"])
                        current = client.get_record(state["base_token"], state["table_id"], record["record_id"])
                        fields = current.get("fields") or {}
                        _validate_captions(record, fields, schemas, _caption_writes(state, record))
                        _validate_inputs(state, record, fields, schemas)
                        if any(not Path(path).is_file() or _file_hash(path) != digest for path, digest in record["render_hashes"].items()):
                            raise ValueError("本地审核图片在上传期间发生变化，请重新生成审核")
                    _write_new_parameters(client, state, record, db)
                    # shortcut: 旧逐格进度及超20MB素材保留原串行流程。
                    if legacy:
                        for name, paths in writes.items():
                            _write_cell(client, state, record, name, paths, name in replace_names, db)
                        _write_legacy_captions(client, state, record, db)
                    else:
                        _write_attachment_fields(client, state, record, writes, db)
                    if record.get("manifest"):
                        lookup_sku = record.get("mapping_sku") or record["sku"]
                        rows = db.query(DetailSkuParameter).filter(DetailSkuParameter.sku == lookup_sku).all()
                        save_source_structure(lookup_sku, rows, record["manifest"], image_path=record["image_path"])
                    if record.get("manual_image_scaling"):
                        record["published_image_scaling"] = {
                            "at": datetime.now().isoformat(), "bindings": record["manual_image_scaling"],
                        }
                    record.update(status="published", issues=[], publish_stage="已写回")
            except Exception as exc:
                db.rollback()
                record.update(status="publish_failed", issues=[f"{record['publish_stage']}：{exc}"])
            finally:
                _save(db, state["id"], state, record)
                slots.release()
        producer.result()


def position_generation_fields(names, present):
    if not all(name in present for name in GENERATION_FIELDS):
        return names
    remaining = [name for name in names if name not in GENERATION_FIELDS]
    # 飞书保留主字段在视图首列，其余列沿用当前相对顺序。
    return [*remaining[:1], *GENERATION_FIELDS, *remaining[1:]]


def _sync_views(client, state, db):
    schemas = client.list_fields(state["base_token"], state["table_id"])
    page_names = sorted([_name(f) for f in schemas if page_number(_name(f))], key=page_number)
    outputs = [*_chart_fields(state), *page_names]
    present = {_name(f) for f in schemas}
    outputs = [name for name in outputs if name in present]
    finished = all(r["status"] in TERMINAL for r in state["records"])
    nonempty = set()
    if finished:
        for record in client.list_records(state["base_token"], state["table_id"], field_names=page_names):
            nonempty.update(name for name, value in record.get("fields", {}).items() if page_number(name) and value)
    text_fields = {_name(f) for f in schemas if str(f.get("type")) in {"text", "1"}}
    paired = {}
    for field in schemas:
        image = _name(field)
        caption = _caption_column(image)
        if _is_attachment(field) and not is_output(image) and caption in text_fields:
            if caption not in paired or image.startswith(IMAGE_PREFIX):
                paired[caption] = image
    captions_by_image = {image: caption for caption, image in paired.items()}
    layouts = [record.get("written_picture_layout", ()) for record in state["records"] if record["status"] == "published"]
    for view in client.list_views(state["base_token"], state["table_id"]):
        if str(view.get("view_type") or view.get("type")) not in {"grid", "1"}:
            continue
        view_id = view.get("view_id") or view.get("id")
        original = client.view_visible_fields(state["base_token"], state["table_id"], view_id)
        previous_fields = set(state["view_journal"].get(view_id, {}).get("visible_fields", []))
        new_picture_fields = [name for name in state["new_image_fields"] if name not in previous_fields]
        base = [name for name in original if name not in outputs and name not in new_picture_fields and name not in paired]
        visible_outputs = [name for name in outputs if not finished or not page_number(name) or name in nonempty]
        names = [*base, *visible_outputs, *[name for name in new_picture_fields if name in present]]
        visible = set(names)
        names = [column for name in names for column in (name, captions_by_image.get(name)) if column]
        names.extend(caption for caption, image in paired.items() if image not in visible)
        names = order_service.place_written_picture_columns(names, layouts, new_picture_fields, captions_by_image)
        names = position_generation_fields(names, present)
        if names != original:
            client.set_view_visible_fields(state["base_token"], state["table_id"], view_id, names)
        state["view_journal"][view_id] = {"visible_fields": names, "updated_at": datetime.now().isoformat()}
        _save(db, state["id"], state)


def run_operation(task_id, edits=None):
    while _run_operation(task_id, edits):
        edits = None


def _run_operation(task_id, edits):
    from database import SessionLocal
    with SessionLocal() as db, ExitStack() as render_stack:
        state = batch_store.load(db, task_id)
        if not state["operation"]:
            return False
        operation_error = None
        try:
            if state["operation"] == "sync_views":
                with _table_lock(state):
                    _sync_views(LarkClient(), state, db)
            elif state["operation"] == "publish":
                _publish(db, state)
            else:
                engines = {"render_stack": render_stack, "template": detail.load_template(db)["template"], "category_templates": {}}
                render_only = state["operation"] == "render"
                reextract = state["operation"] == "reextract"
                technical_only = render_only and (edits or {}).get("technical_image")
                colored_paths = None
                if not technical_only and not state.get("trial_device_box_crop"):
                    parameters, _, _ = _parameter_columns(state["schemas"], state["request"])
                    colored_paths = detail._colored_parameter_paths(
                        LarkClient(), state["request"]["lark_url"], state["base_token"], state["table_id"],
                        state.get("view_id") or state.get("color_view_id"), state["schemas"], parameters)
                source_markdowns, shared_order_paths = ({}, {}) if render_only else _batch_order(db, state)
                records = {record["record_id"]: record for record in state["records"]}
                for record_id in state["operation_ids"]:
                    record = records[record_id]
                    try:
                        if render_only:
                            updated = copy.deepcopy(record)
                            if technical_only:
                                purpose = "technical-image-review"
                            else:
                                if colored_paths is not None:
                                    updated["colored_paths"] = colored_paths
                                updated["template"] = (detail.generation_design_template(
                                    db, record, engines["template"], engines["category_templates"],
                                    base_token=state["base_token"], table_id=state["table_id"]) or engines["template"])
                                purpose = "template-review" if (edits or {}).get("template_saved") else "height-review"
                            folder = _root(task_id) / record["record_id"] / f"{purpose}-{record['revision']}"
                            folder.mkdir(parents=True, exist_ok=True)
                            _select_standard_body(db, state, updated)
                            updated["caption_replacements"] = caption_replacements.load(db)
                            if (technical_only and updated.get("technical_image_mode") == "png"
                                    and not any(a.get("source_kind") == MAIN_PNG_KIND for a in updated["assets"])
                                    and TECHNICAL_TITLE in _record_options(state["columns"], updated, db)):
                                main_path, original = folder / "主图透图_保留全宽.png", folder / "主图透图_完整画布.png"
                                with _timing(updated, "main_png"):
                                    source = prepare_main_png(updated.get("image_path", ""), main_path, source_copy=original)
                                if source:
                                    conflict = any(a["origin"] == "existing" and a["anchor"] == TECHNICAL_TITLE for a in updated["assets"])
                                    asset = _standalone_main_png(main_path, original, source, conflict)
                                    updated["assets"].append(asset)
                                    if not conflict:
                                        _measure_main_png(db, state, updated, asset, _associate_main_png(updated, asset, folder))
                            order_service.freeze(db, state, updated)
                            with _timing(updated, "render"):
                                _render(updated, updated["template"], folder, engines=engines)
                            updated["issues"] = _issues(updated)
                            updated["status"] = "blocked" if updated["issues"] else "needs_review"
                            record.update(updated)
                        elif edits:
                            _apply_edit(record, edits, _record_options(state["columns"], record, db))
                        if not render_only:
                            updated = copy.deepcopy(record) if reextract else record
                            if colored_paths is not None:
                                updated["colored_paths"] = colored_paths
                            _prepare(db, state, updated, engines, source_markdowns.get(record["record_id"], ""),
                                     shared_order_paths.get(record["record_id"], []),
                                     reextract=reextract)
                            if reextract:
                                record.update(updated)
                    except Exception as exc:
                        record.update(status="prepare_failed", approved_revision=None, issues=[str(exc)])
                    _save(db, task_id, state, record)
        except Exception as exc:
            operation_error = state["error"] = str(exc)
            for record in state["records"]:
                if record["record_id"] in state["operation_ids"]:
                    if record["status"] in {"approved", "publishing"}:
                        record.update(status="publish_failed", issues=[str(exc)])
                    elif record["status"] == "preparing":
                        record.update(status="prepare_failed", approved_revision=None, issues=[str(exc)])
        finally:
            with _lock(task_id):
                generation = state["operation"] in placement.GENERATION_OPERATIONS
                if generation:
                    active_ids = set(state["operation_ids"])
                    state = batch_store.metadata(db, task_id)
                    summaries = batch_store.summaries(db, task_id)
                    queued_ids = {r["record_id"] for r in summaries if r.get("queued_image_edit_at")}
                    failed_ids = {r["record_id"] for r in summaries if r["status"] == "preparing" and
                                  operation_error is not None and r["record_id"] in active_ids} - queued_ids
                    state["records"] = batch_store.records(db, task_id, queued_ids | failed_ids)
                    if operation_error is not None:
                        state["error"] = operation_error
                        for record in state["records"]:
                            if record["record_id"] in failed_ids:
                                record.update(status="prepare_failed", approved_revision=None, issues=[operation_error])
                queued = sorted((r for r in state["records"] if r.get("queued_image_edit_at")),
                                key=lambda r: r["queued_image_edit_at"])
                state["operation"] = None
                if queued:
                    next_operation = queued[0].get("queued_generation_operation", "prepare")
                    state["operation"] = next_operation
                    state["operation_ids"] = []
                    for record in queued:
                        if record.get("queued_generation_operation", "prepare") != next_operation:
                            break
                        record.pop("queued_image_edit_at")
                        record.pop("queued_generation_operation", None)
                        state["operation_ids"].append(record["record_id"])
                    state["error"] = ""
                _save(db, task_id, state, selected_only=generation)
    if queued:
        return True
    if state.get("fill_reruns"):
        from features.product_detail.fill_rerun_service import run_followup
        for child_id in state["fill_reruns"]:
            run_followup(child_id)


def interrupt_operation(db, task_id):
    state = _load(db, task_id)
    message = "服务重启，处理已中断；请选中失败记录重试"
    for record in state["records"]:
        queued = record.pop("queued_image_edit_at", None)
        record.pop("queued_generation_operation", None)
        if (queued or record["record_id"] in state.get("operation_ids", [])) and record["status"] in {"preparing", "publishing", "approved"}:
            if state["operation"] == "publish":
                record.update(status="publish_failed", issues=[message])
            elif state["operation"] in {"prepare", "reextract", "render"}:
                record.update(status="prepare_failed", approved_revision=None, issues=[message])
    state.update(operation=None, error=message)
    _save(db, task_id, state)


def _apply_edit(record, edits, options):
    record["field_decisions"].update(edits.get("field_decisions") or {})
    by_id = {a["id"]: a for a in record["assets"]}
    for choice in edits.get("images") or []:
        if choice["id"] not in by_id:
            raise ValueError("图片不属于当前记录")
        asset = by_id[choice["id"]]
        if choice.get("captions") is not None:
            notes = choice["captions"]
            if (not isinstance(notes, list) or len(notes) > 100 or any(
                    not isinstance(text, str) or not text.strip() or len(text) > 2000 for text in notes)):
                raise ValueError("图注最多100条，每条须为1至2000字的文字")
            asset["caption_override"] = [{"text": text.strip()} for text in notes]
        if asset.get("image_error") and choice.get("decision") not in {"exclude", "pending"}:
            raise ValueError("无法读取的图片附件只能排除")
        anchor = choice.get("anchor", asset["anchor"])
        if anchor and anchor not in options:
            raise ValueError("目标层级不属于当前参数字段")
        decision = choice.get("decision", "keep")
        if asset["origin"] == "extracted" and (anchor != asset["anchor"] or decision != asset["decision"]):
            asset["reviewed_decision"] = True
        if anchor != asset["anchor"]:
            asset.pop("replace_field", None)
            asset.pop("attachment_render_style", None)
            if anchor and len(parse_parameter_path(anchor)) == 2:
                record["manual_image_headings"] = list(dict.fromkeys([*record.get("manual_image_headings", []), anchor]))
        asset["anchor"] = anchor
        if decision == "use_existing":
            if not any(a["origin"] == "existing" and a["anchor"] == anchor
                       and a["field_name"] not in record.get("previous_image_fields", {}) for a in record["assets"]):
                raise ValueError("当前层级没有可沿用的飞书原附件")
            for a in record["assets"]:
                if a["origin"] == "extracted" and a["anchor"] == anchor:
                    a.update(decision="exclude", reviewed_decision=True)
                    a.pop("replace_field", None)
                elif a["origin"] == "existing" and a["anchor"] == anchor:
                    a["decision"] = "keep"
            continue
        if decision == "replace":
            if asset["origin"] != "extracted":
                raise ValueError("已有附件模式不替换输入图片")
            names = {a["field_name"] for a in record["assets"] if a["origin"] == "existing" and a["anchor"] == anchor}
            if len(names) > 1:
                raise ValueError("同层级存在多个附件列，请先排除歧义")
            for a in record["assets"]:
                if a["origin"] == "existing" and a["anchor"] == anchor:
                    a["decision"] = "exclude"
            asset["replace_field"] = next(iter(names), IMAGE_PREFIX + anchor)
            decision = "keep"
        if decision not in {"keep", "exclude", "pending"}:
            raise ValueError("无效图片决定")
        asset["decision"] = decision
    # 重新归属也可能产生新的非空冲突，必须重新明确选择。
    for asset in record["assets"]:
        if asset["origin"] == "extracted" and asset["decision"] == "keep" and not asset.get("replace_field"):
            if any(a["origin"] == "existing" and a["decision"] == "keep" and a["anchor"] == asset["anchor"] for a in record["assets"]):
                asset["decision"] = "pending"


def _apply_technical_bounds(record, asset, image, box, device_box, folder, fixed_width=True):
    manifest = record.setdefault("manifest", {})
    old_path = asset.get("original_crop") or asset["path"]
    crops = manifest.setdefault("crops", [])
    crop = next((item for item in crops if item["crop_path"] == old_path), None)
    stem = f"manual-bounds-{uuid.uuid4().hex}"
    path = folder / f"{stem}.png"
    image.crop(box).save(path)
    metadata = manual_technical_bounds_metadata(record, image, box, device_box)
    for key in ("caption_image", "caption_warning", "device_crop", "device_box", "device_bounds_only"):
        asset.pop(key, None)
    main = asset.get("source_kind") == MAIN_PNG_KIND
    asset.update(original_crop=str(path), source_box=list(box), manual=True, manual_technical_bounds=True)
    if not main:
        asset["path"] = str(path)
    device = metadata.get("device_box")
    asset["captions"] = metadata.get("captions", []) if device or main else []
    if device:
        device_path = folder / f"{stem}-device.png"
        image.crop((0, device[1], image.width, device[3]) if fixed_width else tuple(device)).save(device_path)
        asset.update(device_box=list(device), device_crop=str(device_path))
        metadata["device_crop"] = str(device_path)
    if device or main:
        if not metadata.get("caption_split_safe"):
            asset["caption_warning"] = "图注未能安全拆分，请核对完整原截图"
        elif metadata.get("caption_box") and not asset["captions"]:
            caption_path = folder / f"{stem}-caption.png"
            image.crop(metadata["caption_box"]).save(caption_path)
            asset.update(caption_image=str(caption_path), caption_warning="图注文字待核对，已保留原图注")
    if main:
        asset.pop("measurement_version", None)
    if crop is None:
        crop = {"start_text": asset["title"], "anchor_path": asset["anchor"],
                "field_path": asset["anchor"], "mapping_status": "resolved"}
        crops.append(crop)
    for key in ("figure", "device_box", "device_crop", "caption_box", "captions", "caption_split_safe"):
        crop.pop(key, None)
    crop.update(metadata, crop_path=str(path), source_box=list(box))
    record["extracted"] = True


def _apply_crop(db, state, record, edits, *, validate_only=False):
    task_id, record_id = state["id"], record["record_id"]
    if _image_mode(state, record) != "extract":
        raise ValueError("已有附件模式不重新裁图，请使用重新提取图片模式")
    if not record.get("prepared") or not record["original"]:
        raise ValueError("请先补齐原拼接图并完成准备")
    anchor = serialize_parameter_path(parse_parameter_path(edits["anchor"]))
    parts = parse_parameter_path(anchor)
    options = _record_options(state["columns"], record, db)
    if len(parts) not in (1, 2) or (len(parts) == 2 and anchor not in options
                                      and serialize_parameter_path(parts[:1]) not in options):
        raise ValueError("请输入一级标题，或在已有一级下填写二级图片标题")
    asset = next((a for a in record["assets"] if a["id"] == edits.get("asset_id")), None)
    technical_bounds = edits.get("technical_bounds", False)
    if technical_bounds and (parts[0] != TECHNICAL_TITLE or (asset and
                             (asset["anchor"] != anchor or not asset.get("source_box")))):
        raise ValueError("只能在原技术参数一级或二级归属下调整蓝框和绿框")
    if edits.get("asset_id") and (not asset or asset["origin"] != "extracted"
                                  or (asset.get("source_kind") == MAIN_PNG_KIND and not technical_bounds)):
        raise ValueError("只能调整本记录从原图截取的图片")
    box = edits["box"]
    if len(box) != 4 or any(type(v) is not int for v in box):
        raise ValueError("截图坐标必须为四个整数")
    folder = _root(task_id) / record_id
    source = Path(record["original"]).resolve()
    if not source.is_relative_to(folder.resolve()) or not source.is_file():
        raise ValueError("原图不属于本记录")
    with Image.open(source) as opened:
        image = opened.convert("RGB")
    x1, y1, x2, y2 = box
    fixed_width = edits.get("fixed_width", True)
    if fixed_width and (x1 != 0 or x2 != image.width):
        raise ValueError("截图取原图全宽，只需调整上下边界")
    if not (0 <= x1 < x2 <= image.width and 0 <= y1 < y2 <= image.height):
        raise ValueError("截图范围为空或超出原图")
    if any(discard.overlaps(box, area["box"]) for area in record.get("source_exclusions", [])):
        raise ValueError("截图不能与已舍弃的原图区域重叠")
    old_captions = (asset or {}).get("captions", [])
    device_box = edits.get("device_box") if technical_bounds else None
    device_box = device_box or ((asset or {}).get("device_box") if technical_bounds else None)
    if technical_bounds and asset is None and device_box is None:
        raise ValueError("新增技术参数截图请先确认绿框设备范围")
    if device_box is not None:
        if (len(device_box) != 4 or any(type(v) is not int for v in device_box)
                or not (0 <= device_box[0] < device_box[2] <= image.width
                        and y1 <= device_box[1] < device_box[3] <= y2
                        and (fixed_width or x1 <= device_box[0] < device_box[2] <= x2))):
            raise ValueError("绿框必须在蓝框内，请先调整蓝框或缩小绿框")
    bounds = [box, (0, device_box[1], image.width, device_box[3]) if fixed_width else device_box] if device_box else [box]
    if any(discard.overlaps(crop, caption["bbox"]) and not discard.contains(crop, caption["bbox"])
           for crop in bounds for caption in old_captions if caption.get("bbox")):
        raise ValueError("截图边缘不能切过已识别的图注，请完整包含或避开该行")
    if validate_only:
        return
    if len(parts) == 2 or anchor not in options:
        if len(parts) == 2:
            structure = record.setdefault("source_structure", {})
            record.setdefault("source_heading_order", list(structure))
            structure[anchor] = True
        record["manual_image_headings"] = list(dict.fromkeys([*record.get("manual_image_headings", []), anchor]))
    if technical_bounds:
        if asset is None:
            conflict = any(a["origin"] == "existing" and a["anchor"] == anchor and a["decision"] != "exclude"
                           for a in record["assets"])
            asset = {"id": f"manual-{uuid.uuid4().hex}", "origin": "extracted", "path": "",
                     "anchor": anchor, "field_name": IMAGE_PREFIX + anchor, "title": "人工截图",
                     "decision": "pending" if conflict else "keep", "score": None}
            record["assets"].append(asset)
        _apply_technical_bounds(record, asset, image, box, device_box, folder, fixed_width)
        asset["free_width"] = not fixed_width
        return
    path = folder / f"manual-{uuid.uuid4().hex}.png"
    image.crop(box).save(path)
    old_path = asset["path"] if asset else ""
    old_original_crop = (asset or {}).get("original_crop")
    keep_captions = asset and asset.get("source_box") and discard.overlaps(box, asset["source_box"])
    if asset is None:
        asset = {"id": f"manual-{uuid.uuid4().hex}", "origin": "extracted"}
        record["assets"].append(asset)
    asset.pop("replace_field", None)
    asset.pop("decision_before_source_exclusion", None)
    for key in ("original_crop", "caption_image", "caption_warning", "device_crop", "device_box", "device_bounds_only"):
        asset.pop(key, None)
    asset["captions"] = [caption for caption in old_captions
                         if keep_captions and not discard.overlaps(box, caption["bbox"])]
    conflict = any(a["origin"] == "existing" and a["anchor"] == anchor and a["decision"] != "exclude" for a in record["assets"])
    asset.update(path=str(path), source_box=list(box), anchor=anchor, field_name=IMAGE_PREFIX + anchor,
                 title="人工截图", manual=True, score=None, decision="pending" if conflict else "keep")
    asset["free_width"] = not fixed_width
    manifest = record.setdefault("manifest", {})
    manifest["crops"] = [c for c in manifest.get("crops", []) if c["crop_path"] not in (old_path, old_original_crop)]
    manifest["crops"].append({"crop_path": str(path), "source_box": list(box), "start_text": "人工截图",
                              "field_path": anchor, "anchor_path": anchor, "mapping_status": "resolved", "mapping_source": "manual"})
    record["extracted"] = True


def _annotate_manual_crops(state, record, *, folder=None):
    folder = folder or _root(state["id"]) / record["record_id"]
    manifest = record.setdefault("manifest", {})
    with Image.open(record["original"]) as opened:
        image = opened.convert("RGB")
    manifest["uncovered_images"] = [u for u in manifest.get("uncovered_images", []) if not any(
        a["decision"] == "keep" and a.get("source_box") and u.get("coordinate")
        and discard.contains(a["source_box"], u["coordinate"])
        for a in record["assets"])]
    draw = ImageDraw.Draw(image)
    device_assets = [asset for asset in record["assets"] if asset.get("device_box")
                     and parse_parameter_path(asset["anchor"])[:1] == (TECHNICAL_TITLE,) and asset["decision"] != "exclude"]
    device_crops = {asset["original_crop"] for asset in device_assets}
    device_indexes = {index for crop in manifest.get("crops", []) if crop["crop_path"] in device_crops
                      for index in crop.get("image_box_indexes", [])}
    for index, detection in enumerate(manifest.get("detections", [])):
        if (index not in device_indexes and str(detection.get("label", "")).replace("_", " ") in {"image", "header image", "footer image"}
                and not discard.covered(record, detection["coordinate"])):
            draw.rectangle(detection["coordinate"], outline="#00a651", width=3)
    for index, item in enumerate(record["assets"], 1):
        if item.get("source_box") and item["decision"] != "exclude":
            draw.rectangle(item["source_box"], outline="#f97316" if item.get("manual") and not item.get("manual_technical_bounds")
                           else "#007ece", width=3)
            draw.text((item["source_box"][0] + 4, item["source_box"][1] + 4), f"#{index} {item['anchor']}", fill="#007ece")
    main_asset = _main_png(record)
    figure = main_asset and main_asset.get("reference_figure")
    if figure and figure["box"] != figure["model_box"] and not main_asset.get("device_box"):
        left, top, right, bottom = figure["box"]
        draw.rectangle((left, top, right, bottom), outline="#9333ea", width=1)
        draw.text((left + 4, max(0, top - 16)), f"PNG {main_asset['reference_height']:g}px", fill="#9333ea")
    for asset in device_assets:
        draw.rectangle(asset["device_box"], outline="#00a651", width=3)
    for item in manifest["uncovered_images"]:
        if item.get("coordinate") and not discard.covered(record, item["coordinate"]):
            draw.rectangle(item["coordinate"], outline="#dc2626", width=3)
    for area in record.get("source_exclusions", []):
        draw.rectangle(area["box"], outline="#a21caf", width=6)
        draw.text((area["box"][0] + 5, area["box"][1] + 5), "EXCLUDED", fill="#a21caf")
    annotated = folder / f"manual-annotated-{record['revision'] + 1}.png"
    image.save(annotated)
    record["annotated"] = str(annotated)
    record["extracted"] = True
    manifest["annotated_path"] = str(annotated)


def crop_record(db, task_id, record_id, edits):
    with _lock(task_id):
        state = copy.deepcopy(_load(db, task_id))
        record = next((r for r in state["records"] if r["record_id"] == record_id), None)
        if state.get("operation") or not record or record["revision"] != edits["revision"]:
            raise ValueError("任务正在处理或审核版本已变化，请刷新")
        if not placement.editable(record):
            raise ValueError("已写回或已有写回进度，请新建任务修改")
        _reopen_published(state, record)
        _apply_crop(db, state, record, edits)
        _annotate_manual_crops(state, record)
        record.update(status="preparing", approved_revision=None, revision=record["revision"] + 1, issues=[])
        state.update(operation="prepare", operation_ids=[record_id], error="")
        _save(db, task_id, state)


def _check_render_edit(state, record, revision):
    if state.get("operation") or not record or record["revision"] != revision:
        raise ValueError("任务正在处理或审核版本已变化，请刷新")
    if not placement.editable(record):
        raise ValueError("已写回或已有写回进度，请新建任务修改")


def _main_png_review_record(state, record, revision, screenshot=False):
    if not record or record["revision"] != revision or not placement.can_edit_images(state, record):
        raise ValueError("本条记录正在处理、已写回或审核版本已变化，请刷新")
    selected = _technical_height_asset(record) if screenshot else _main_png(record)
    asset = next((a for a in record["assets"] if selected and a["id"] == selected["id"]), None)
    if (not asset or (screenshot and selected.get("source_kind") == MAIN_PNG_KIND)
            or (not screenshot and not _main_png_sizing(record)) or not record.get("generated") or "template" not in record):
        raise ValueError("请先重新生成参数图，准备透图高度审核")
    return asset, selected


def _main_png_display_limit(width, height):
    return max(1, int(height * min(1, 800 / width) + 0.5))


def _main_png_max_height(asset):
    with Image.open(asset["path"]) as image:
        return _main_png_display_limit(*image.size)


def _main_png_crop_source(asset):
    return asset.get("png_crop_source") or asset.get("png_original") or asset["path"]


def _main_png_current_crop(asset, image, suggested=None):
    if "png_crop_bounds" in asset:
        return tuple(asset["png_crop_bounds"])
    if asset.get("png_original"):
        return suggested or main_png_crop_bounds(image.convert("RGBA").getchannel("A"))
    return 0, image.height


def preview_main_png_height(db, task_id, record_id, revision, screenshot=False):
    with _lock(task_id):
        state = batch_store.metadata(db, task_id)
        record = next(iter(batch_store.records(db, task_id, [record_id])), None)
        asset, selected = _main_png_review_record(state, record, revision, screenshot)
    record["caption_replacements"] = caption_replacements.load(db)
    global_template = detail.load_template(db)["template"]
    product, template, _ = _batch_render_input(
        record, detail.generation_design_template(
            db, record, global_template, base_token=state["base_token"], table_id=state["table_id"]
        ) or global_template)
    rendered = {"html": PageRenderer().html(product, template).html, "image_key": image_layout_key(selected["path"])}
    if screenshot:
        maximum = max(1, round(_full_width_image_height(selected["path"], template.canvas.width)))
        return {**rendered, "max_height": maximum, "crop": None}
    source = _main_png_crop_source(asset)
    with Image.open(source) as image:
        width, height = image.size
        suggested = main_png_crop_bounds(image.convert("RGBA").getchannel("A"))
        bounds = _main_png_current_crop(asset, image, suggested)
    return {**rendered, "max_height": _main_png_max_height(asset),
            "crop": {"path": source, "width": width, "height": height,
                     "bounds": bounds, "suggested": suggested}}


def save_main_png_height(db, task_id, record_id, revision, height, crop=None, screenshot=False):
    with _lock(task_id):
        state = batch_store.metadata(db, task_id)
        state["records"] = batch_store.records(db, task_id, [record_id])
        record = next(iter(state["records"]), None)
        asset, selected = _main_png_review_record(state, record, revision, screenshot)
        updated_crop = None
        if crop is not None and not screenshot:
            source = _main_png_crop_source(asset)
            with Image.open(source) as image:
                top, bottom = crop
                if not 0 <= top < bottom <= image.height:
                    raise ValueError("透图裁切边界超出图片范围")
                if _main_png_current_crop(asset, image) != crop:
                    updated_crop = image.crop((0, top, image.width, bottom))
                    if not updated_crop.convert("RGBA").getchannel("A").getbbox():
                        raise ValueError("裁切范围内没有可见像素")
        max_height = (_main_png_max_height(selected) if screenshot else _main_png_max_height(asset)) if updated_crop is None else (
                      _main_png_display_limit(*updated_crop.size))
        if screenshot:
            with Image.open(selected["path"]) as image:
                max_height = max(1, round(image.height * 800 / image.width))
        if not 1 <= height <= max_height:
            raise ValueError("透图高度超出可调整范围")
        if updated_crop is not None:
            target = _root(task_id) / record_id / f"height-review-{revision + 1}" / "主图透图_人工裁切.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            updated_crop.save(target)
            asset.update(path=str(target), png_crop_source=source, png_crop_bounds=crop)
        _reopen_published(state, record)
        asset["screenshot_display_height" if screenshot else "display_height"] = height
        record.update(status="preparing", approved_revision=None, revision=revision + 1, issues=[])
        queued = bool(state.get("operation"))
        if queued:
            record.update(queued_image_edit_at=datetime.now().isoformat(), queued_generation_operation="render")
        else:
            state.update(operation="render", operation_ids=[record_id], error="")
        _save(db, task_id, state, record, selected_only=True)
        return queued


def _can_edit_template(record):
    return bool(record.get("template") and record.get("generated") and placement.editable(record))


def reserve_technical_image(db, task_id, scope, mode, revisions):
    with _lock(task_id):
        state = _load(db, task_id)
        if state.get("operation"):
            raise ValueError("任务正在处理，请等待当前操作结束")
        extracted = [record for record in state["records"] if _image_mode(state, record) == "extract"]
        if not extracted:
            raise ValueError("此批次没有重新提取图片的 SKU")
        if scope == "batch":
            state["technical_image_default"] = mode
            selected = [record for record in extracted if not record.get("technical_image_override")
                        and record["status"] not in {"published", "preparing"} and _can_edit_template(record)]
        else:
            selected = [record for record in extracted if record["record_id"] in revisions]
            if not selected or len(selected) != len(revisions):
                raise ValueError("请选择使用重新提取图片的 SKU")
            for record in selected:
                if (record["revision"] != revisions[record["record_id"]] or record["status"] == "preparing"
                        or not _can_edit_template(record)):
                    raise ValueError(f"SKU {record['sku']} 的版本或状态已变化，请刷新后再选择")
                if mode == "inherit":
                    record.pop("technical_image_override", None)
                else:
                    record["technical_image_override"] = mode
        default = state.get("technical_image_default", "screenshot")
        render_ids = []
        for record in selected:
            requested = record.get("technical_image_override") or default
            if requested == record.get("technical_image_mode", "auto") and record["status"] != "prepare_failed":
                continue
            _reopen_published(state, record)
            record.update(technical_image_mode=requested, status="preparing", approved_revision=None,
                          revision=record["revision"] + 1, issues=[])
            render_ids.append(record["record_id"])
        if render_ids:
            state.update(operation="render", operation_ids=render_ids, error="")
        _save(db, task_id, state)
        return {"generating": len(render_ids), "default_mode": default}


def _template_review_record(db, task_id, record_id, revision):
    state = batch_store.metadata(db, task_id)
    record = next(iter(batch_store.records(db, task_id, [record_id])), None)
    _check_render_edit(state, record, revision)
    if not _can_edit_template(record):
        raise ValueError("请先生成此 SKU 的参数图")
    return state, record


def preview_record_template(db, task_id, record_id, revision, draft=None):
    with _lock(task_id):
        state, record = _template_review_record(db, task_id, record_id, revision)
        current = detail.load_template(db) if draft is None else None
    record["caption_replacements"] = caption_replacements.load(db)
    template = draft
    if current:
        template = detail.generation_design_template(
            db, record, current["template"], base_token=state["base_token"], table_id=state["table_id"]
        ) or current["template"]
    product, effective, _ = _batch_render_input(record, template)
    html = PageRenderer().html(product, effective).html
    if draft is not None:
        return {"html": html}
    # 编辑树需要当前 SKU 实际参与排版的字段和纯图片标题。
    effective.assets = []
    return {"template": effective.to_dict(), "template_version": current["version"], "html": html}


def reserve_record_template(db, task_id, record_id, revision, draft, template_version, *, scope="global"):
    with _lock(task_id):
        state, record = _template_review_record(db, task_id, record_id, revision)
        current = detail.load_template(db)
        if current["version"] != template_version:
            raise ValueError("全局模板已被更新，请关闭并重新打开模板编辑")
        _reopen_published(state, record)
        if scope == "record":
            template = TemplateConfig.from_dict(draft)
            template.assets = []
            record["template_override"] = template.to_dict()
        else:
            detail.save_template(db, draft, expected_version=template_version, commit=False)
            record.pop("template_override", None)
        record.update(status="preparing", approved_revision=None, revision=revision + 1, issues=[])
        state["records"] = batch_store.summaries(db, task_id)
        state.update(operation="render", operation_ids=[record_id], error="")
        _save(db, task_id, state, record)


def _interface_image_only(record):
    if record["status"] in {"publishing", "excluded"}:
        return False
    if any("接口说明" in parse_parameter_path(path)[:2] and str(value).strip() not in {"", "-", "—", "–"}
           for path, value in record["values"].items()):
        return False
    return any(asset["decision"] != "exclude" and (asset.get("title", "").strip() == "接口说明" or
        asset["anchor"] and "接口说明" in parse_parameter_path(asset["anchor"])[:2])
        for asset in record["assets"])


def public_review(db, task_id, page=1, page_size=24, search="", status="all", record_id="", selection_only=False):
    from schemas.task import CategoryMappingRule
    with _lock(task_id):
        state = batch_store.metadata(db, task_id)
        summaries = batch_store.summaries(db, task_id)
        if not state.get("operation") and any(map(_has_legacy_review_issue, summaries)):
            previous = batch_store.load(db, task_id)
            _refresh_legacy_review_issues(previous["records"])
            _save(db, task_id, previous)
            summaries = batch_store.summaries(db, task_id)
        reason_issue = MAIN_PNG_REVIEW_REASONS.get(status)
        if reason_issue == MAIN_PNG_SHAPE_ISSUE:
            # 旧记录可能只存了优先显示的高度提示，构图筛选时补查这些记录。
            candidates = [r for r in summaries if r["status"] == "blocked" and
                          MAIN_PNG_HEIGHT_ISSUE in r["issues"] and reason_issue not in r["issues"]]
            if candidates:
                shape_ids = {r["record_id"] for r in batch_store.records(db, task_id, [r["record_id"] for r in candidates])
                             if (asset := _main_png(r)) and "reference_height" in asset
                             and reason_issue in _main_png_issues(r, asset)}
                for row in candidates:
                    if row["record_id"] in shape_ids:
                        row["issues"].append(reason_issue)
        # 仅在人工请求此筛选时读取正文，不增加普通分页轮询开销。
        image_only_ids = {r["record_id"] for r in batch_store.records(db, task_id) if _interface_image_only(r)} if status == "interface_image_only" else set()
        filtered = [r for r in summaries if (not search or search.casefold() in
                    f"{r['sku']} {r['product_model']} {r['product_name']}".casefold())
                    and (status == "all" or status == r["status"] or
                         status == "interface_image_only" and r["record_id"] in image_only_ids or
                         reason_issue and r["status"] == "blocked" and reason_issue in r["issues"] or
                         status == "abnormal" and (r["issues"] or r["warnings"]))]
        filtered.sort(key=lambda r: not bool(r["issues"]))
        page = min(page, max(1, (len(filtered) + page_size - 1) // page_size))
        ids = [record_id] if record_id else [r["record_id"] for r in filtered[(page-1)*page_size:page*page_size]]
        state["records"] = [] if selection_only else batch_store.records(db, task_id, ids)
        rank = {value: index for index, value in enumerate(ids)}
        state["records"].sort(key=lambda r: rank[r["record_id"]])
    records = []
    category_targets = {}
    latest_caption_replacements = caption_replacements.load(db)
    for record in state["records"]:
        row = {key: copy.deepcopy(record.get(key)) for key in ("record_id", "sku", "product_name", "product_model", "status", "revision", "issues", "warnings", "original", "annotated", "generated", "pages", "assets", "field_differences", "category", "timings", "publish_stage", "last_published_revision")}
        row["editable"] = placement.editable(record)
        included = {asset["id"]: asset for asset in _included_assets(record)}
        for asset in row["assets"]:
            if included.get(asset["id"], {}).get("interval_screenshot"):
                asset.update(included[asset["id"]])
            asset["captions"] = [{**line, "color": caption_color(line)} for line in _asset_captions(
                {**record, "caption_replacements": latest_caption_replacements}, asset)]
            asset["technical_image_excluded"] = _technical_image_excluded(record, asset)
        row["image_editable"] = placement.can_edit_images(state, record)
        if record_id and record["status"] not in TERMINAL and _image_mode(state, record) == "extract":
            retained = {name for name, _ in _extracted_images(state, record)}
            row["obsolete_image_fields"] = [name for name in record.get("previous_image_fields", {}) if name not in retained]
        row['extraction_outdated'] = bool(record.get('extracted') and 'detections' in (record.get('manifest') or {})
                                         and record['manifest'].get('extraction_version', 0) < EXTRACTION_VERSION)
        row["field_differences"] = row["field_differences"] or []
        scope = tuple(record["category"])
        if len(scope) == 2 and scope not in category_targets:
            category_targets[scope] = [rule.target_path for rule in db.query(CategoryMappingRule).filter_by(
                major_category=scope[0], minor_category=scope[1], scope_level="minor", status="active", mode="override", action="map").all() if rule.target_path]
        for difference in row["field_differences"]:
            difference["candidates"] = sorted(set(difference["candidates"]) | set(category_targets.get(scope, [])))
        row["existing_paths"] = [_name(f) for f in state["schemas"] if not _is_attachment(f)
                                 and not _name(f).startswith(CAPTION_PREFIX)]
        row["new_parameters"] = record.get("new_parameters", {})
        row["image_source_mode"] = _image_mode(state, record)
        row["technical_image_mode"] = record.get("technical_image_mode", "auto")
        row["technical_image_override"] = record.get("technical_image_override")
        technical_asset = _technical_height_asset(record)
        row["main_png_sizing"] = (_main_png_sizing(record) if technical_asset and technical_asset.get("source_kind") == MAIN_PNG_KIND else None)
        row["screenshot_sizing"] = None
        if technical_asset and technical_asset.get("source_kind") != MAIN_PNG_KIND:
            try:
                path = technical_asset["path"]
                maximum = max(1, round(_full_width_image_height(path, 800)))
                height = record.get("rendered_image_heights", {}).get(image_layout_key(path))
                height = height or technical_asset.get("screenshot_display_height") or maximum
                row["screenshot_sizing"] = {"display_height": min(height, maximum), "editable": row["image_editable"]}
            except OSError:
                pass
        if row["main_png_sizing"]:
            sizing = row["main_png_sizing"]
            sizing["editable"] = row["image_editable"]
            if reason_issue and record["status"] == "blocked":
                asset = _main_png(record)
                if reason_issue in _main_png_issues(record, asset) and reason_issue not in row["issues"]:
                    row["issues"].append(reason_issue)
                if reason_issue == MAIN_PNG_HEIGHT_ISSUE:
                    try:
                        sizing["rendered_height"] = min(sizing["display_height"], _main_png_max_height(asset))
                    except OSError:
                        pass
        row["main_png_confirmed_issues"] = _main_png_confirmed_issues(record)
        row["field_options"] = _record_options(state["columns"], record, db)
        if record_id:
            row["caption_replacements"] = latest_caption_replacements
            row["field_options"] = list(dict.fromkeys([*row["field_options"],
                *order_service.image_paths(order_service.layers(db, state, record))]))
            if technical_asset and record.get("generated") and record["status"] not in {"preparing", "prepare_failed"}:
                row["rendered_technical_image"] = {
                    "asset_id": technical_asset["id"], "path": technical_asset["path"],
                    "mode": "png" if technical_asset.get("source_kind") == MAIN_PNG_KIND else "screenshot",
                }
            row["template_editable"] = _can_edit_template(record)
            row['global_image_path_rules'] = image_path_rules.load(db, image_path_rules.GLOBAL_CATEGORY)
            if len(record.get('category') or ()) == 2:
                row['image_path_rules'] = image_path_rules.load(db, record['category'])
                row['field_mapping_sources'] = mapped_sources(db, record, state['columns'], discard.source_paths(record))
                row['field_mapping_targets'] = state['columns']
            _freeze_history(db, record)
            row["source_groups"] = discard.source_groups(record)
            row["source_exclusions"] = record.get("source_exclusions", [])
        if record_id and any(placement.unbound(asset, explicit=True) for asset in record['assets']):
            row['image_placement'] = placement.descriptions(record, state['columns'], _record_mappings(db, record))
        row["image_count"] = sum(1 for _ in _included_assets(record))
        row["crop_count"] = sum(a["origin"] == "extracted" and bool(a.get("source_box")) for a in record["assets"])
        records.append(row)
    from .fill_rerun_service import followups
    return {key: state.get(key) for key in ("id", "name", "request", "operation", "error", "original_matches", "source_task_id", "fill_source_task_id")} | {
        "output_fields": _chart_fields(state),
        "fill_reruns": followups(db, state.get("fill_reruns", [])),
        "technical_image_default": state.get("technical_image_default", "screenshot"),
        "technical_image_enabled": any(_image_mode(state, row) == "extract" for row in summaries),
        "records": filtered if selection_only else records,
        "total": len(summaries), "filtered_total": len(filtered), "page": page, "page_size": page_size,
        "counts": dict(Counter(r["status"] for r in summaries)), "mapping_version": mapping_version(db, state)}


def image_file(db, task_id, path):
    candidate = Path(path).resolve()
    root = _root(task_id).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        raise ValueError("图片不属于本任务")
    relative = candidate.relative_to(root)
    if len(relative.parts) < 2:
        raise ValueError("图片不属于本任务")
    with _lock(task_id):
        batch_store.metadata(db, task_id)
        records = batch_store.records(db, task_id, [relative.parts[0]])
    allowed = {p for r in records for p in [r["original"], r["annotated"], r["generated"], *r["pages"],
               *(a.get(key) for a in r["assets"] for key in ("path", "original_crop", "caption_image", "png_original", "png_crop_source", "device_crop"))] if p}
    if path not in allowed:
        with _lock(task_id):
            if not batch_store.has_original(db, task_id, path):
                raise ValueError("图片不属于本任务")
    return candidate


def attach_originals(db, task_id, files, record_id=""):
    with _lock(task_id):
        state = _load(db, task_id)
        if state.get("operation"):
            raise ValueError("请等待当前任务完成后补齐原图")
        matches, changed = [], []
        for filename, content in files:
            candidates = [r for r in state["records"] if (record_id and r["record_id"] == record_id)
                or (not record_id and r["sku"] and re.search(r"(?<!\d)" + re.escape(r["sku"]) + r"(?!\d)", filename))]
            if len(candidates) != 1 or candidates[0]["status"] == "excluded":
                matches.append({"filename": filename, "status": "unmatched", "message": "SKU不能唯一关联或记录已结束"})
                continue
            record = candidates[0]
            if not placement.editable(record):
                matches.append({"filename": filename, "status": "unmatched", "message": "已有写回进度，请先重试写回或新建任务"})
                continue
            import io
            updated = copy.deepcopy(record)
            try:
                with Image.open(io.BytesIO(content)) as image:
                    if image.width * image.height > PIXEL_LIMIT:
                        raise ValueError("原图超过像素限制")
                    _reopen_published(state, updated)
                    path = _root(task_id) / record["record_id"] / f"人工补齐原拼接图-{uuid.uuid4().hex}.jpg"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    image.convert("RGB").save(path, quality=95)
            except (OSError, ValueError, LarkApiError, Image.DecompressionBombError) as exc:
                matches.append({"filename": filename, "status": "unmatched", "message": str(exc)})
                continue
            record.update(updated)
            from features.parameter_extraction.source_originals import save_original
            save_original({**record, "base_token": state["base_token"], "table_id": state["table_id"]},
                          path, provenance="manual_batch_upload")
            record.update(original=str(path), approved_revision=None, status="preparing", extracted=False)
            record.pop("source_exclusions", None)
            record["assets"] = [a for a in record["assets"] if a["origin"] == "existing"]
            if record["record_id"] not in changed:
                changed.append(record["record_id"])
            record["revision"] += 1
            matches.append({"filename": filename, "status": "matched", "sku": record["sku"]})
        state["original_matches"] = matches
        if changed:
            state["operation"], state["operation_ids"] = "prepare", changed
        _save(db, task_id, state)
        return bool(changed)
