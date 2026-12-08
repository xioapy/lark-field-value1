"""Read-only Feishu samples for the template workbench."""

from __future__ import annotations

import copy
import io
import secrets
import threading
import time
import zipfile
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory

from components.lark_client import LarkApiError, LarkClient
from features.parameter_extraction.source_originals import find_original_markdown
from features.shared.parameter_matcher import cell_text, normalize_sku

from . import batch_service as batch
from . import batch_store, caption_replacements, design_content, design_templates, order_service
from . import product_detail_service as detail
from .data_source import read_session
from .image_note_service import warm_preview_ocr
from .renderer import PageRenderer, displayed_attachments, image_bytes, output_filename


@dataclass
class Sample:
    directory: TemporaryDirectory
    record: dict
    request: dict
    touched: float
    categories: set[tuple[str, str]] | None = None
    state: dict | None = None
    fields: dict | None = None
    preview_ocr: tuple[Future, ...] = ()


_samples: OrderedDict[str, Sample] = OrderedDict()
_sample_lock = threading.Lock()
_sample_timeout = 30 * 60


def _sample(key):
    now = time.monotonic()
    with _sample_lock:
        while _samples and next(iter(_samples.values())).touched < now - _sample_timeout:
            _samples.popitem(last=False)
        if key not in _samples:
            raise ValueError("预览样品已过期，请重新选择当前 SKU")
        sample = _samples[key]
        sample.touched = now
        _samples.move_to_end(key)
        return sample


def _source(request, client):
    request = {"record_scope": "view", **request, "image_source_mode": "existing"}
    source = batch.read_source(request, client)
    return request, {**source, "view_id": request["view_id"]}


def list_records(request):
    request, source = _source(request, LarkClient())
    records = []
    for row in source["records"]:
        identity = batch._source_identity(row.get("fields") or {}, request)
        if identity["sku"]:
            records.append({key: identity[key] for key in ("sku", "product_name", "product_model")}
                           | {"record_id": row["record_id"]})
    return records


def open_sample(db, request, record_id):
    client = LarkClient()
    request, source = _source(request, client)
    raw = next((row for row in source["records"] if row["record_id"] == record_id), None)
    if raw is None:
        raise ValueError("该记录已不在所选飞书视图中")
    return open_source_sample(db, request, source, raw, client)


def open_source_sample(db, request, source, raw, client, *, download=None, warnings=()):
    parameters, _, invalid = batch._parameter_columns(source["schemas"], request)
    if invalid:
        raise ValueError(f"非法参数列：{invalid[0]}")
    attachment_names = [batch._name(field) for field in source["schemas"]
                        if batch._is_attachment(field) and not batch.is_output(batch._name(field))]
    categories = source.get("categories")
    if categories is None:
        with read_session(db, request["data_source"]) as read_db:
            categories = batch.effective_category_map(read_db)
    record, = batch._freeze_records([raw], source, request, parameters, attachment_names, categories)
    if not record["sku"]:
        raise ValueError("该飞书记录缺少商品编号")
    state = {key: source[key] for key in ("base_token", "table_id", "view_id", "schemas")} | {
        "request": request, "columns": [path for _, path in parameters], "categories": categories,
    }
    base, table, view = (state[key] for key in ("base_token", "table_id", "view_id"))
    sample_warnings = list(warnings)
    state["view_fields"] = source.get("view_fields")
    if state["view_fields"] is None:
        state["view_fields"] = detail.view_field_order(client, request["lark_url"], base, table, view)
    state["colored_paths"] = source.get("colored_paths")
    if state["colored_paths"] is None:
        try:
            state["colored_paths"] = detail._colored_parameter_paths(
                client, request["lark_url"], base, table, view, source["schemas"], parameters)
        except (LarkApiError, TimeoutExpired):
            state["colored_paths"] = []
            sample_warnings.append("暂时无法读取视图整列填色，已按字段生成")
    directory = TemporaryDirectory(prefix="parameter-template-")
    try:
        sample_warnings.extend(prepare_existing_record(db, state, record, Path(directory.name), client, download=download))
    except Exception:
        directory.cleanup()
        raise
    token = secrets.token_urlsafe(24)
    with _sample_lock:
        while len(_samples) >= 12:
            _samples.popitem(last=False)
        sample = _samples[token] = Sample(directory, record, request, time.monotonic(), state=state, fields=raw.get("fields") or {})
    return {"token": token, "category": record["category"], "warnings": list(dict.fromkeys(sample_warnings)),
            "content": design_content.public(sample)}


def prepare_existing_record(db, state, record, folder, client, *, download=None):
    base, table, record_id = state["base_token"], state["table_id"], record["record_id"]
    record.update(base_token=base, table_id=table, colored_paths=state["colored_paths"])
    with read_session(db, state["request"]["data_source"]) as read_db:
        batch._resolve_mapping_identity(read_db, record, categories=state.get("categories"))
        batch._freeze_history(read_db, record)
        markdown = find_original_markdown(record)
        batch._order(read_db, record, state["columns"], markdown or "")
        batch._select_standard_body(read_db, state, record)
    record["caption_replacements"] = caption_replacements.load(db)
    record["assets"] = batch.load_existing_attachments(db, state, record, folder, client, download=download)
    reference_id = (batch_store.latest_button_render(db, base, table, record_id, record["sku"])
                    or batch_store.image_queue_source(db, base, table, record_id, record["sku"]))
    if reference_id and any(asset["decision"] == "keep" for asset in record["assets"]):
        reference, = batch_store.records(db, reference_id, [record_id])
        record["attachment_reference_revision"] = reference["revision"]
        batch._prepare_attachment_replacements(db, {**state, "attachment_reference_task_id": reference_id,
            "reviewed_image_scaling": batch._published_image_scaling(db, state, record_id, record["sku"])}, record, folder)
    order_service.freeze(db, state, record)
    warnings = [*record["warnings"], *record["order_issues"]]
    warnings.extend(f"附件需要确认：{asset['field_name']}" for asset in record["assets"]
                    if not asset["anchor"] or asset["image_error"])
    if not batch.attachments_available(record):
        warnings.append("当前记录无可用图片附件，预览仅显示文字参数")
    return list(dict.fromkeys(warnings))


def base_token(token):
    return _sample(token).record["base_token"]


def _category_options(db, token):
    sample = _sample(token)
    if sample.categories is not None:
        return sample.categories
    base = sample.record["base_token"]
    major, minor = (*sample.record["category"], "", "")[:2]
    if not major:
        raise ValueError("当前 SKU 尚未归属大类")
    field_names = list(dict.fromkeys((sample.request["sku_field"], "商品编号", "SKU")))
    with read_session(db, sample.request["data_source"]) as source:
        mapping = {sku: category for sku, category in batch.effective_category_map(source).items()
                   if category[0] == major and category[1]}
    client = LarkClient()

    def table_categories(table):
        table_id = table.get("table_id") or table.get("id")
        available = {batch._name(field) for field in client.list_fields(base, table_id)}
        field = next((name for name in field_names if name in available), None)
        if field is None:
            return set()
        rows = client.list_records(base, table_id, field_names=[field])
        skus = {normalize_sku(cell_text((row.get("fields") or {}).get(field))) for row in rows}
        return {mapping[sku] for sku in skus if sku in mapping}

    with ThreadPoolExecutor(max_workers=4) as pool:
        categories = set().union(*pool.map(table_categories, client.list_tables(base)))
    if minor:
        categories.add((major, minor))
    sample.categories = categories
    return categories


def categories(db, token):
    groups = {}
    for major, minor in sorted(_category_options(db, token)):
        groups.setdefault(major, []).append(minor)
    return [{"major": major, "minors": minors} for major, minors in groups.items()]


def preview_activation(db, token, template_id, version, targets):
    return design_templates.preview_activation(db, base_token(token), _category_options(db, token),
                                               template_id, version, targets)


def activate(db, token, template_id, version, targets, signature):
    return design_templates.activate(db, base_token(token), _category_options(db, token),
                                     template_id, version, targets, signature)


def _sku_context(db, record):
    major, minor = (*record["category"], "", "")[:2]
    active = detail.generation_design_choice(db, major, minor, base_token=record["base_token"])
    source = active or detail.load_template(db)
    base = source["template"]
    version, rules = design_templates.sku_context(db, record["base_token"], record["table_id"], record["record_id"])
    effective = {"version": source["version"],
                 "name": source.get("name", f"{minor} · 旧版小类模板" if active else design_templates.PRESET_NAME),
                 "scope": source.get("scope", "category" if active else "global")}
    return {"version": version, "global_version": None, "inherits": True, "sku_override": True, "effective_template": effective,
            "rules": rules, "global_rules": base.get("design", {}).get("rules", []), "base": base}


def public_context(context):
    return {key: value for key, value in context.items() if key != "base"} | {
        "page_height": context["base"]["canvas"]["page_height"],
        "background": context["base"]["canvas"]["background"],
    }


def _context(db, record, scope, template_id):
    if scope == "sku":
        return _sku_context(db, record)
    if template_id:
        return design_templates.context(db, template_id)
    major, minor = (*record.get("category", ()), "", "")[:2] if scope == "category" else ("", "")
    return detail.design_template_context(db, scope, major, minor)


def sample_location(token):
    sample = _sample(token)
    return sample.record["base_token"], sample.record["table_id"], sample.record["record_id"]


def render_input(db, token, scope, rules, *, template_id=None, edit=None):
    sample = _sample(token)
    record = copy.deepcopy(sample.record)
    names = design_content.apply(sample, record, edit) if sample.state is not None else {}
    context = _context(db, record, scope, template_id)
    effective_rules = context["rules"] if rules is None else rules
    if scope == "sku":
        from .design_style import validate_rules

        template = design_templates.with_sku_rules(context["base"], validate_rules(effective_rules))
    else:
        template = detail.design_template_draft(context, effective_rules)
    product, effective, _ = batch._batch_render_input(record, template)
    product.display_names = names
    return product, effective, context


def render_sample(db, token, scope, rules, *, template_id=None, edit=None, export=False, use_browser_fonts=False):
    product, effective, context = render_input(db, token, scope, rules, template_id=template_id, edit=edit)
    renderer = PageRenderer()
    if not export:
        sample = _sample(token)
        jobs = warm_preview_ocr(product.values, displayed_attachments(product, effective)) if use_browser_fonts else ()
        sample.preview_ocr = jobs
        pending = any(not job.done() for job in jobs)
        return {"html": renderer.html(product, effective, use_browser_fonts=use_browser_fonts,
                                      asset_font_token=token if use_browser_fonts else None,
                                      cached_image_ocr=use_browser_fonts).html,
                "template": public_context(context), "image_ocr_pending": pending}
    pages = renderer.render_pages(product, effective)
    if len(pages) == 1:
        return image_bytes(pages[0].image, "jpg"), output_filename(product, "jpg"), "image/jpeg"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index, page in enumerate(pages, 1):
            archive.writestr(output_filename(product, "jpg", index), image_bytes(page.image, "jpg"))
    return buffer.getvalue(), output_filename(product, "zip"), "application/zip"


def preview_image_ocr_pending(token):
    return any(not job.done() for job in _sample(token).preview_ocr)


def save(db, token, scope, rules, version, global_version, *, template_id=None, name=None):
    record = _sample(token).record
    if scope == "sku":
        if template_id or name is not None:
            raise ValueError("当前 SKU 样式只能保存到该记录")
        design_templates.save_sku(db, record["base_token"], record["table_id"], record["record_id"], version, rules)
        return public_context(_sku_context(db, record))
    if template_id or name is not None:
        source = _context(db, record, scope, template_id)
        return public_context(design_templates.save(
            db, source, rules, version, global_version, template_id=template_id, name=name
        ))
    major, minor = (*record.get("category", ()), "", "")[:2] if scope == "category" else ("", "")
    context = detail.save_design_template(db, scope, major, minor, rules, version, global_version)
    return public_context(context)


def save_content(token, kind, **values):
    sample = _sample(token)
    if kind == "name":
        return design_content.save_display_name(sample, values["path"], values["value"])
    return design_content.save_cell(sample, kind, **values)


def publish_content(token, scope, signature):
    design_content.publish(_sample(token), scope, signature)
