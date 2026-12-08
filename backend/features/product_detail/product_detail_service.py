"""飞书参数记录到参数图任务的单一业务入口。"""

from __future__ import annotations

import copy
import io
import json
import zipfile
import hashlib
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from sqlalchemy.orm import Session

from components.lark_client import LarkClient
from config import settings
from models.task import Parameter, TaskStatus
from features.product_detail.asset_store import AssetStore
from features.product_detail.image_caption_service import CAPTION_PREFIX
from features.product_detail.models import FieldConfig, PrefixConfig, ProductRecord, SectionConfig, TemplateConfig, TextStyle
from features.product_detail.renderer import BrowserRenderSession, PageRenderer, image_bytes, output_filename, output_stem
from features.product_detail.table_value import TableValueError, parse_table_value
from schemas.task import CategoryMappingRule, DetailSkuParameter, ProductDetailCategoryOrder, ProductDetailDraft, ProductDetailPreflightCache, ProductDetailTemplate, Task, TaskConfigSnapshot, TaskStep
from features.detail_catalog.detail_path_index_service import active_mapping_map, effective_category_map
from features.field_review.global_field_order_service import global_field_order
from features.shared.parameter_matcher import cell_text, normalize_sku
from features.shared.parameter_path import normalize_parameter_path, parse_parameter_path, serialize_parameter_path
from features.field_review.field_ordering_service import merge_field_order
from features.field_review.similarity_group_service import current_mapping_version
from features.product_detail.source_structure_service import load_source_structure, mapped_source_structure
from features.product_detail.source_discard_service import source_paths as discarded_source_paths


asset_store = AssetStore(settings.PRODUCT_DETAIL_ASSETS_DIR)
SNAPSHOT_SUFFIX = "product_detail_snapshot.json"
DRAFT_SIZE_LIMIT = 5 * 1024 * 1024
FULL_ROW_NAME_FIELDS = frozenset({"商品名称", "产品名称", "产品名"})


def _template_row(db: Session, scope: str, major: str = "", minor: str = "") -> ProductDetailTemplate | None:
    return db.query(ProductDetailTemplate).filter(
        ProductDetailTemplate.scope == scope,
        ProductDetailTemplate.major_category == (major if scope == "category" else ""),
        ProductDetailTemplate.minor_category == (minor if scope == "category" else ""),
    ).first()


def default_template() -> TemplateConfig:
    # 详情.psd 的详情5/6/7：按 800px 成图尺寸记录，避免导出倍率再次放大字号。
    template = TemplateConfig(schema_version=3, title="")
    template.canvas.width = 800
    template.canvas.export_scale = 1
    template.canvas.margin_left = 70
    template.canvas.margin_right = 60
    template.canvas.margin_top = 67
    template.canvas.page_height = 1300
    template.text_base.style = TextStyle(
        font_family="Source Han Sans CN", font_size=20.6, font_weight=700,
        color="#000000", line_height=45 / 20.6,
    )
    template.text_defaults.title.style.update(font_size=46, letter_spacing=4.6, color="#000103")
    template.text_defaults.title.box["space_after"] = 60
    template.text_defaults.section.style.update(font_size=24.4, color="#007ECE")
    template.text_defaults.section.box["space_after"] = 4
    template.text_defaults.label.prefix = PrefixConfig()
    template.text_defaults.label.content_layout.update(compact=True, vertical_gap=0)
    template.text_defaults.row.box["space_after"] = 0
    template.text_defaults.row.content_layout.update(compact=True, vertical_gap=0)
    template.custom_css = ".product-detail-title{transform:scaleX(.97)}"
    return template


def load_template(db: Session, scope: str = "global", major: str = "", minor: str = "") -> dict[str, Any]:
    if scope not in {"global", "category"}:
        raise ValueError("模板范围无效")
    if scope == "category" and (not major.strip() or not minor.strip()):
        raise ValueError("品类模板必须指定大类和小类")
    row = _template_row(db, scope, major.strip(), minor.strip())
    fallback = _template_row(db, "global") if scope == "category" and row is None else None
    template = TemplateConfig.from_dict(json.loads((row or fallback).template_json)) if row or fallback else default_template()
    if row and scope == "category" and template.design.get("inherit_global"):
        from .design_style import merge_rules

        stored = template.design
        template = TemplateConfig.from_dict(load_template(db)["template"])
        template.design = {"inherit_global": True, "rules": merge_rules(template.design.get("rules", []), stored["rules"])}
    return {
        "scope": scope, "major": major.strip(), "minor": minor.strip(),
        "version": int(row.version) if row else 0, "template": template.to_dict(),
    }


def save_template(
    db: Session, payload: dict[str, Any], *, scope: str = "global", major: str = "", minor: str = "",
    expected_version: int | None = None, reset_styles: bool = False, commit: bool = True,
    save_design: bool = False,
) -> dict[str, Any]:
    if scope not in {"global", "category"}:
        raise ValueError("模板范围无效")
    if scope == "category" and (not major.strip() or not minor.strip()):
        raise ValueError("品类模板必须指定大类和小类")
    major, minor = major.strip(), minor.strip()
    row = _template_row(db, scope, major, minor)
    template = TemplateConfig.from_dict(payload)
    base_row = row or (_template_row(db, "global") if scope == "category" else None)
    if base_row:
        base = TemplateConfig.from_dict(json.loads(base_row.template_json))
        if not save_design:
            if row and base.design.get("inherit_global"):
                raise ValueError("此小类正在继承全局设计模板，请在模板工作台编辑")
            template.design = base.design if row else {}
        incoming_sections = {(section.primary, section.title): section for section in template.sections}
        for base_section in base.sections:
            section = incoming_sections.get((base_section.primary, base_section.title))
            if section is None:
                template.sections.append(copy.deepcopy(base_section))
                continue
            incoming_fields = {field.key for field in section.fields}
            section.fields.extend(copy.deepcopy(field) for field in base_section.fields if field.key not in incoming_fields)
    current = int(row.version) if row else 0
    if expected_version is not None and current != expected_version:
        raise ValueError("模板已被更新，请刷新后重试")
    if reset_styles:
        sections = [SectionConfig(
            key=section.key, title=section.title, primary=section.primary,
            visible=section.visible, order=section.order,
            fields=[FieldConfig(
                key=item.key, label=item.label, value_template=item.value_template,
                visible=item.visible, order=item.order, content=copy.deepcopy(item.content),
            ) for item in section.fields],
        ) for section in template.sections]
        design = template.design
        template = default_template()
        template.design = design
        template.sections = sections
    template.assets = []
    serialized = json.dumps(template.to_dict(), ensure_ascii=False)
    now = datetime.now()
    if row is None:
        row = ProductDetailTemplate(
            scope=scope, major_category=major if scope == "category" else "",
            minor_category=minor if scope == "category" else "", version=1,
            template_json=serialized, updated_at=now,
        )
        db.add(row)
    else:
        changed = db.query(ProductDetailTemplate).filter(
            ProductDetailTemplate.id == row.id, ProductDetailTemplate.version == current
        ).update({"version": current + 1, "template_json": serialized, "updated_at": now})
        if changed != 1:
            raise ValueError("模板版本已更新，请刷新后重试")
    if commit:
        db.commit()
    else:
        db.flush()
    return load_template(db, scope, major, minor)


def design_template_context(db, scope, major="", minor=""):
    if scope not in {"global", "category"} or scope == "category" and not (major and minor):
        raise ValueError("请选择有效的模板范围")
    row = _template_row(db, scope, major, minor)
    template = TemplateConfig.from_dict(json.loads(row.template_json)) if row else None
    local = template.design if template else {}
    inherits = scope == "category" and (row is None or local.get("inherit_global") is True)
    parent = load_template(db) if inherits else None
    return {
        "version": int(row.version) if row else 0,
        "global_version": parent["version"] if parent else None,
        "inherits": inherits,
        "rules": local.get("rules", []),
        "global_rules": parent["template"].get("design", {}).get("rules", []) if parent else [],
        "base": parent["template"] if parent else (template or default_template()).to_dict(),
    }


def design_template_draft(context, rules):
    from .design_style import merge_rules, validate_rules

    return {**context["base"], "design": {"inherit_global": context["inherits"],
            "rules": merge_rules(context["global_rules"], validate_rules(rules))}}


def validated_design_rules(rules):
    from .design_style import validate_rules

    rules = validate_rules(rules)
    for rule in rules:
        if asset_id := rule["values"].get("asset_id"):
            try:
                if asset_store.get(asset_id).kind != "image":
                    raise ValueError("固定图片必须引用图片素材")
            except KeyError as error:
                raise ValueError("固定图片素材已不存在，请重新选择") from error
    return rules


def save_design_template(db, scope, major, minor, rules, expected_version, expected_global_version):
    context = design_template_context(db, scope, major, minor)
    if (context["version"], context["global_version"]) != (expected_version, expected_global_version):
        raise ValueError("模板版本已更新，请重新加载后核对草稿")
    rules = validated_design_rules(rules)
    payload = {**context["base"], "design": {"inherit_global": context["inherits"], "rules": rules}}
    save_template(db, payload, scope=scope, major=major, minor=minor, expected_version=expected_version, save_design=True)
    return design_template_context(db, scope, major, minor)


def generation_design_choice(db, major, minor, *, base_token="", legacy_category=False):
    from .design_templates import published_candidates

    named = published_candidates(db, base_token, major, minor)
    if "category" in named:
        return named["category"]
    row = _template_row(db, "category", major, minor) if major and minor else None
    if row is not None and json.loads(row.template_json).get("design"):
        return {**load_template(db, "category", major, minor), "key": f"category:{major}:{minor}"}
    if "major" in named:
        return named["major"]
    if legacy_category and row is not None:
        return {**load_template(db, "category", major, minor), "key": f"category:{major}:{minor}"}
    return None


def generation_design_template(db, record, global_template=None, categories=None, *, base_token="", table_id=""):
    from .design_templates import sku_context, with_sku_rules

    if record.get("generation_design_template"):
        return record["generation_design_template"]
    _, rules = sku_context(db, base_token, table_id, record.get("record_id"))
    if record.get("template_override"):
        return with_sku_rules(record["template_override"], rules)
    major, minor = (*(record.get("category") or ()), "", "")[:2]
    key = (base_token, major, minor)
    cache = categories if categories is not None else {}
    if key not in cache:
        choice = generation_design_choice(db, major, minor, base_token=base_token)
        cache[key] = choice["template"] if choice else None
    template = cache[key] or global_template or load_template(db)["template"]
    if rules:
        return with_sku_rules(template, rules)
    return template if cache[key] is not None or template.get("design") else None


def load_category_order(db: Session, major: str, minor: str, global_paths: list[str] | None = None) -> dict[str, Any]:
    major, minor = major.strip(), minor.strip()
    if not major or not minor:
        raise ValueError("品类顺序必须指定大类和小类")
    row = db.query(ProductDetailCategoryOrder).filter(
        ProductDetailCategoryOrder.major_category == major,
        ProductDetailCategoryOrder.minor_category == minor,
    ).first()
    saved = json.loads(row.paths_json) if row else []
    from features.detail_catalog.detail_path_index_service import active_mapping_map
    effective = {
        target.casefold(): target
        for action, target in active_mapping_map(db, (major, minor)).values()
        if action == "map" and target
    }
    for path in global_paths or []:
        effective.setdefault(path.casefold(), path)
    paths = list(dict.fromkeys([
        *(path for path in saved if path.casefold() in effective),
        *(global_paths or []),
        *sorted(effective.values()),
    ]))
    if saved and global_paths:
        local_keys = {
            rule.target_key for rule in db.query(CategoryMappingRule).filter(
                CategoryMappingRule.major_category == major,
                CategoryMappingRule.status == "active",
                CategoryMappingRule.mode == "override",
                CategoryMappingRule.action == "map",
            ).all()
            if rule.scope_level == "major" or rule.minor_category == minor
        }
        if local_keys:
            paths = merge_field_order(paths, [path for path in global_paths if path.casefold() not in local_keys])
    return {
        "category": [major, minor], "version": int(row.version) if row else 0,
        "global_order_version": int(row.global_order_version) if row else 0, "paths": paths,
    }


def save_category_order(
    db: Session, major: str, minor: str, ordered_paths: list[str], *,
    expected_version: int, expected_global_order_version: int, commit: bool = True,
) -> dict[str, Any]:
    order = global_field_order(db)
    if int(order["version"]) != expected_global_order_version:
        raise ValueError("字段全局排序已更新，请重新预检后再保存品类顺序")
    normalized = list(dict.fromkeys(normalize_parameter_path(path) for path in ordered_paths))
    for path in normalized:
        if len(parse_parameter_path(path)) != 3:
            raise ValueError("品类顺序包含非法参数路径")
    selected = load_category_order(db, major, minor, order["selected_paths"])["paths"]
    merged = merge_field_order(selected, normalized)
    major, minor = major.strip(), minor.strip()
    if not major or not minor:
        raise ValueError("品类顺序必须指定大类和小类")
    row = db.query(ProductDetailCategoryOrder).filter(
        ProductDetailCategoryOrder.major_category == major,
        ProductDetailCategoryOrder.minor_category == minor,
    ).first()
    current = int(row.version) if row else 0
    if current != expected_version:
        raise ValueError("品类顺序已被更新，请重新预检后重试")
    if row is None:
        row = ProductDetailCategoryOrder(major_category=major, minor_category=minor, version=1, global_order_version=order["version"], paths_json="[]")
        db.add(row)
    else:
        updated = db.query(ProductDetailCategoryOrder).filter(
            ProductDetailCategoryOrder.id == row.id, ProductDetailCategoryOrder.version == expected_version,
        ).update({"version": current + 1}, synchronize_session="fetch")
        if updated != 1:
            raise ValueError("品类顺序已被更新，请重新审核后重试")
    row.global_order_version = order["version"]
    row.paths_json = json.dumps(merged, ensure_ascii=False)
    row.updated_at = datetime.now()
    db.flush()
    if commit:
        db.commit()
    return load_category_order(db, major, minor, selected)


def _editor_task(db: Session, task_id: str) -> tuple[Task, TaskConfigSnapshot]:
    task = db.get(Task, task_id)
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if task is None or snapshot is None or snapshot.task_type != "product_detail_generation":
        raise ValueError("参数图编辑任务不存在")
    return task, snapshot


def load_editor_draft(db: Session, task_id: str) -> dict[str, Any]:
    task, _snapshot = _editor_task(db, task_id)
    row = db.query(ProductDetailDraft).filter(ProductDetailDraft.workspace_key == task_id).first()
    cache = db.query(ProductDetailPreflightCache).filter(ProductDetailPreflightCache.task_id == task_id).first()
    cached = None if cache is None else {
        "source": json.loads(cache.source_json),
        "result": json.loads(cache.result_json),
        "updated_at": cache.updated_at.isoformat() if cache.updated_at else None,
    }
    if row is None:
        return {
            "exists": False, "task_id": task_id, "task_status": task.status,
            "revision": 0, "updated_at": None, "payload": None, "preflight_cache": cached,
        }
    return {
        "exists": True,
        "task_id": task_id,
        "task_status": task.status,
        "revision": int(row.revision),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "payload": json.loads(row.payload_json),
        "preflight_cache": cached,
    }


def claim_legacy_editor_draft(db: Session) -> dict[str, Any]:
    row = db.query(ProductDetailDraft).filter(ProductDetailDraft.workspace_key == "default").first()
    if row is None:
        return {
            "exists": False, "task_id": "", "task_status": "", "revision": 0,
            "updated_at": None, "payload": None, "preflight_cache": None,
        }
    saved = save_editor_draft(db, json.loads(row.payload_json))
    db.delete(row)
    db.commit()
    return saved


def save_editor_draft(db: Session, payload: dict[str, Any], task_id: str = "") -> dict[str, Any]:
    source = dict(payload.get("source") or {})
    source_payload = {
        key: str(source.get(key) or "").strip()
        for key in ("lark_url", "table_id", "table_name", "view_id", "sku_field", "name_field", "model_field")
    }
    source_payload["template_mode"] = "category" if source.get("template_mode") == "category" else "global"
    source_payload["field_decisions"] = dict(source.get("field_decisions") or {})
    source_payload["field_signature"] = str(source.get("field_signature") or "")
    if not source_payload["lark_url"]:
        raise ValueError("参数图草稿缺少飞书链接")
    template_payload = payload.get("template")
    template = TemplateConfig.from_dict(template_payload).to_dict() if isinstance(template_payload, dict) else None
    normalized = {
        "source": source_payload,
        "selected_sku": str(payload.get("selected_sku") or "").strip(),
        "selected_field": str(payload.get("selected_field") or "").strip(),
        "template": template,
        "template_scope": "category" if payload.get("template_scope") == "category" else "global",
        "template_version": max(0, int(payload.get("template_version") or 0)),
    }
    serialized = json.dumps(normalized, ensure_ascii=False)
    if len(serialized.encode("utf-8")) > DRAFT_SIZE_LIMIT:
        raise ValueError("参数图草稿超过 5MB，无法保存")
    if task_id:
        task, snapshot = _editor_task(db, task_id)
        if task.status != TaskStatus.AWAITING_REVIEW.value:
            raise ValueError("参数图任务已开始生成，不能再修改编辑状态")
    else:
        task = Task(
            name=f"参数图编辑 {datetime.now():%Y-%m-%d %H:%M}",
            status=TaskStatus.AWAITING_REVIEW.value,
            lark_url=source_payload["lark_url"],
        )
        db.add(task)
        db.flush()
        task_id = task.id
        snapshot = TaskConfigSnapshot(task_id=task_id, task_type="product_detail_generation")
        db.add(snapshot)
    task.lark_url = source_payload["lark_url"]
    if source_payload["table_name"]:
        from .task_naming import task_name
        task.name = task_name(source_payload["table_name"], task.created_at)
    task.updated_at = datetime.now()
    snapshot.config_json = json.dumps({"editor_draft": True, **source_payload}, ensure_ascii=False)
    row = db.query(ProductDetailDraft).filter(ProductDetailDraft.workspace_key == task_id).first()
    if row is None:
        row = ProductDetailDraft(workspace_key=task_id, revision=1, payload_json=serialized)
        db.add(row)
    else:
        row.revision = int(row.revision) + 1
        row.payload_json = serialized
        row.updated_at = datetime.now()
    db.commit()
    db.refresh(row)
    return load_editor_draft(db, task_id)


def _field_names(client: LarkClient, base_token: str, table_id: str) -> list[str]:
    return [
        str(item.get("field_name") or item.get("name") or "").strip()
        for item in client.list_fields(base_token, table_id)
        if str(item.get("field_name") or item.get("name") or "").strip()
    ]


def _attachment_tokens(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value] if value else []
    return [
        str(item.get("file_token") or item.get("token") or "")
        for item in items if isinstance(item, dict) and (item.get("file_token") or item.get("token"))
    ]


def _parameter_columns(field_names: list[str], metadata_fields: set[str]) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    parameters: list[tuple[str, str]] = []
    ignored, invalid = [], []
    normalized_names: set[str] = set()
    for name in field_names:
        if name in metadata_fields:
            continue
        if name.startswith(CAPTION_PREFIX):
            ignored.append(name)
            continue
        try:
            parts = parse_parameter_path(name)
        except ValueError:
            (invalid if any(char in name for char in ".．。\\") else ignored).append(name)
            continue
        if len(parts) == 3:
            normalized = normalize_parameter_path(name)
            if normalized in normalized_names:
                invalid.append(name)
            else:
                parameters.append((name, normalized))
                normalized_names.add(normalized)
        else:
            ignored.append(name)
    return list(dict.fromkeys(parameters)), ignored, invalid


REFERENCE_PREFIXES = ("参考:", "参考：")


def _reference_only_parameters(records, parameters):
    fields_by_row = [row.get("fields") or {} for row in records]
    reference_paths = []
    for name, target in parameters:
        has_reference = False
        for fields in fields_by_row:
            value = cell_text(fields.get(name))
            if value.startswith(REFERENCE_PREFIXES):
                has_reference = True
            elif value not in {"", "-"}:
                break
        else:
            if has_reference:
                reference_paths.append(target)
    return reference_paths


def _source_reference_parameters(client, base, table, view, records, parameters):
    references = _reference_only_parameters(records, parameters)
    if view and references:
        candidate_columns = [(name, target) for name, target in parameters if target in references]
        references = _reference_only_parameters(client.list_records(base, table), candidate_columns)
    return references


def _colored_parameter_paths(client, url, base, table, view, schemas, parameters):
    if not parameters:
        return []
    if not view:
        query = parse_qs(urlsplit(url).query)
        if query.get("table", [table])[0] == table:
            view = query.get("view", [""])[0]
    if not view:
        views = [str(item.get("view_id") or item.get("id") or "") for item in client.list_views(base, table)
                 if item.get("view_type", item.get("type")) == "grid"]
        if not views:
            return []
        if len(views) > 1:
            raise ValueError("该数据表有多个表格视图，请使用带视图的飞书链接或选择指定视图，以确定整列填色规则")
        view = views[0]
    colored_ids = client.list_colored_field_ids(url, base, table, view)
    names = {str(field.get("field_name") or field.get("name") or "").strip() for field in schemas
             if str(field.get("field_id") or field.get("id") or "") in colored_ids}
    return [target for name, target in parameters if name in names]


def view_field_order(client, url, base, table, view):
    if not view:
        query = parse_qs(urlsplit(url).query)
        if query.get("table", [table])[0] == table:
            view = query.get("view", [""])[0]
    if not view:
        views = [str(item.get("view_id") or item.get("id") or "") for item in client.list_views(base, table)
                 if item.get("view_type", item.get("type")) == "grid"]
        if len(views) > 1:
            raise ValueError("该数据表有多个表格视图，请使用带视图的飞书链接或选择指定视图，以确定字段顺序")
        view = views[0] if views else ""
    return client.view_visible_fields(base, table, view) if view else []


def _read_records(db: Session, request: dict[str, Any]) -> dict[str, Any]:
    client = LarkClient()
    resolved = client.resolve_url(str(request.get("lark_url") or "").strip())
    base_token = str(resolved.get("base_token") or resolved.get("app_token") or "")
    table_id = str(request.get("table_id") or resolved.get("table_id") or "")
    view_id = str(request.get("view_id") or resolved.get("view_id") or "")
    sku_field = str(request.get("sku_field") or "").strip()
    name_field = str(request.get("name_field") or "").strip()
    model_field = str(request.get("model_field") or "").strip()
    image_path_field = str(request.get("image_path_field") or "主图详情图片路径").strip()
    if not all((base_token, table_id, view_id, sku_field)):
        raise ValueError("飞书链接、数据表、视图和 SKU 字段均为必填")
    schemas = client.list_fields(base_token, table_id)
    names = [str(item.get("field_name") or item.get("name") or "").strip() for item in schemas]
    attachment_columns = [
        name for item, name in zip(schemas, names, strict=True)
        if str(item.get("type") or "") in {"attachment", "17"} and name
    ]
    requested_metadata = {name for name in (sku_field, name_field, model_field) if name}
    missing_metadata = requested_metadata.difference(names)
    if missing_metadata:
        raise ValueError(f"飞书字段不存在：{sorted(missing_metadata)[0]}")
    selected_metadata = requested_metadata | ({image_path_field} if image_path_field in names else set())
    parameter_columns, ignored, invalid = _parameter_columns(
        [name for name in names if name not in attachment_columns], selected_metadata,
    )
    valid_attachment_columns = []
    for name in attachment_columns:
        try:
            if 1 <= len(parse_parameter_path(name)) <= 3:
                valid_attachment_columns.append((name, normalize_parameter_path(name)))
            else:
                ignored.append(name)
        except ValueError:
            invalid.append(name)
    # 飞书字段投影最多 50 项；此处已需要整表字段，直接读取视图全部列。
    records = client.list_records(base_token, table_id, view_id=view_id)
    references = _source_reference_parameters(client, base_token, table_id, view_id, records, parameter_columns)
    ignored_parameters = set(references) | set(_colored_parameter_paths(
        client, request["lark_url"], base_token, table_id, view_id, schemas, parameter_columns))
    categories = effective_category_map(db)
    items, empty_skus = [], []
    seen: dict[str, list[str]] = defaultdict(list)
    for index, raw in enumerate(records, 1):
        fields = raw.get("fields") or {}
        sku = normalize_sku(cell_text(fields.get(sku_field)))
        record_id = str(raw.get("record_id") or raw.get("id") or index)
        if not sku:
            empty_skus.append(record_id)
            continue
        seen[sku].append(record_id)
        category = categories.get(sku)
        items.append({
            "record_id": record_id, "sku": sku,
            "product_name": cell_text(fields.get(name_field)) if name_field else "",
            "product_model": cell_text(fields.get(model_field)) if model_field else "",
            "image_path": cell_text(fields.get(image_path_field)) if image_path_field else "",
            "category": list(category) if category else [],
            "source_values": {normalized: cell_text(fields.get(raw_name)) for raw_name, normalized in parameter_columns
                              if normalized not in ignored_parameters},
            "source_attachments": {
                normalized: _attachment_tokens(fields.get(raw_name))
                for raw_name, normalized in valid_attachment_columns
                if _attachment_tokens(fields.get(raw_name))
            },
        })
    duplicates = [{"sku": sku, "record_ids": ids} for sku, ids in seen.items() if len(ids) > 1]
    from .task_naming import table_name
    return {
        "base_token": base_token, "table_id": table_id, "table_name": table_name(client, base_token, table_id), "view_id": view_id,
        "view_order": client.view_visible_fields(base_token, table_id, view_id),
        "records": items, "parameter_columns": [normalized for _, normalized in parameter_columns],
        "ignored_fields": ignored, "invalid_fields": invalid,
        "empty_skus": empty_skus, "duplicate_skus": duplicates,
    }


def _materialize_attachments(records: list[dict[str, Any]], base_token: str, table_id: str, task_id: str) -> None:
    client = LarkClient()
    root = settings.TASKS_DIR / "temp" / task_id / "attachments"
    for record in records:
        attachments: dict[str, list[str]] = {}
        for path, tokens in (record.get("source_attachments") or {}).items():
            digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:12]
            target = root / str(record["sku"]) / digest
            attachments[path] = client.download_record_attachments(
                base_token, table_id, record["record_id"], list(tokens), target,
            )
        record["attachments"] = attachments


def _resolve_records(db: Session, source: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    resolved_records = []
    for record in source["records"]:
        values: dict[str, str] = {}
        for source_path, value in record["source_values"].items():
            if value.strip() in {"", "-", "—", "–"}:
                continue
            try:
                target = normalize_parameter_path(source_path)
                if len(parse_parameter_path(target)) != 3:
                    raise ValueError("飞书参数字段不是三级路径")
                parse_table_value(value, field_path=source_path)
            except TableValueError as exc:
                errors.append({"sku": record["sku"], "field": source_path, "reason": str(exc), "value": value})
                continue
            except ValueError as exc:
                errors.append({"sku": record["sku"], "field": source_path, "reason": str(exc)})
                continue
            previous = values.get(target)
            if previous is not None and previous != value:
                errors.append({"sku": record["sku"], "field": target, "reason": "多个来源字段映射到同一目标且参数值不同"})
            else:
                values[target] = value
        resolved_records.append({**record, "values": values})
    return resolved_records, [], errors


def _generation_order(
    db: Session, records: list[dict[str, Any]], columns: list[str],
    decisions: dict[str, str], preferred_paths: list[str],
    source_markdowns: dict[str, str] | None = None,
    view_order: list[str] | None = None,
) -> list[dict[str, Any]]:
    """当前飞书字段决定输出；映射后的原 Markdown 顺序优先提供排序证据。"""
    current = {path.casefold(): path for path in columns}
    prefixes = {serialize_parameter_path(parse_parameter_path(path)[:level])
                for path in columns for level in (1, 2, 3)}
    differences: dict[str, dict[str, Any]] = {}
    grouped: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        grouped[tuple(record.get("category") or [])].append(record)
    for category, items in grouped.items():
        mappings = active_mapping_map(db, category if len(category) == 2 else None) if columns else {}
        rows_by_sku: dict[str, list[DetailSkuParameter]] = defaultdict(list)
        if columns:
            for row in db.query(DetailSkuParameter).filter(
                DetailSkuParameter.sku.in_([item["sku"] for item in items]),
            ).order_by(DetailSkuParameter.sku, DetailSkuParameter.position).all():
                rows_by_sku[row.sku].append(row)

        def align(path, kind, sku, previous="", sample="", row_decisions=None):
            key = json.dumps([list(category), kind, path], ensure_ascii=False, separators=(",", ":"))
            candidates = prefixes if kind == "image" else set(columns)
            selected = row_decisions or {}
            if key in selected or key in decisions:
                target = selected[key] if key in selected else decisions[key]
                if target and target not in candidates:
                    raise ValueError(f"人工映射目标不在当前飞书字段中，请重新选择：{target}")
            elif path in candidates:
                return path
            elif kind == "field" and path.casefold() in current:
                return current[path.casefold()]
            elif kind == "field" and previous.casefold() in current:
                return current[previous.casefold()]
            else:
                target = None
            entry = differences.setdefault(key, {
                "key": key, "category": list(category), "kind": kind, "source_path": path,
                "previous_target": previous, "target_path": target,
                "status": "pending" if target is None else "mapped" if target else "excluded",
                "samples": [], "candidates": sorted(candidates),
            })
            if len(entry["samples"]) < 3 and not any(item["sku"] == sku for item in entry["samples"]):
                entry["samples"].append({"sku": sku, "value": sample})
            return target

        pending_skus = set()
        for record in items:
            rows = rows_by_sku[record["sku"]]
            row_decisions = record.get("field_decisions") or {}
            discarded_paths = discarded_source_paths(record)
            alias_paths = {path: target for path, (action, target) in mappings.items()
                           if action == "map" and target in record["values"] and path not in discarded_paths}
            for row in rows:
                if row.source_path.casefold() in discarded_paths:
                    continue
                rule = mappings.get(row.source_path.casefold())
                if rule and rule[0] == "delete":
                    alias_paths.pop(row.source_path.casefold(), None)
                    continue
                previous = (rule[1] if rule and rule[0] == "map" else "") or row.standard_path_override or ""
                target = align(row.source_path, "field", record["sku"], previous, row.parameter_value or "", row_decisions)
                if target is None:
                    pending_skus.add(record["sku"])
                alias_paths.pop(row.source_path.casefold(), None)
                if target:
                    alias_paths[row.source_path.casefold()] = target
            markdown = (source_markdowns or {}).get(record.get("record_id", ""))
            if markdown:
                try:
                    from features.parameter_extraction.markdown_merge_service import parse_markdown
                    source_parameters = parse_markdown(markdown, source_label="原参数图 Markdown", allow_empty_values=True)
                except ValueError:
                    source_parameters = []
                seen_targets = set()
                for parameter in source_parameters:
                    source_path = serialize_parameter_path((parameter.一级, parameter.二级, parameter.参数名称))
                    if source_path.casefold() in discarded_paths:
                        continue
                    rule = mappings.get(source_path.casefold())
                    if rule and rule[0] == "delete":
                        continue
                    previous = rule[1] if rule and rule[0] == "map" else ""
                    target = align(source_path, "field", record["sku"], previous, parameter.参数值, row_decisions)
                    if target is None:
                        pending_skus.add(record["sku"])
                    if target and target in record["values"] and target.casefold() not in seen_targets:
                        alias_paths[source_path.casefold()] = target
                        seen_targets.add(target.casefold())
            aliases: dict[str, set[str]] = defaultdict(set)
            for original_path, target in alias_paths.items():
                if target in record["values"]:
                    aliases[target].add(parse_parameter_path(original_path)[-1])
            record["image_field_aliases"] = {path: sorted(names) for path, names in aliases.items()}
            record["leading_image_headings"] = []
            record["source_structure"] = mapped_source_structure(
                load_source_structure(record["sku"], rows),
                [{"source_path": row.source_path, "target_path": alias_paths[row.source_path.casefold()]}
                 for row in rows if row.source_path.casefold() in alias_paths],
                columns,
                record["leading_image_headings"],
            )
            record["structure_warnings"] = []
            for path in record["values"]:
                p, s, n = parse_parameter_path(path)
                if ((s == n and path not in record["source_structure"])
                        or (p == s and serialize_parameter_path((p, s)) not in record["source_structure"])):
                    record["structure_warnings"].append(path)
            attachments: dict[str, list[str]] = defaultdict(list)
            local_attachments: dict[str, list[str]] = defaultdict(list)
            for path, files in (record.get("source_attachments") or {}).items():
                target = align(path, "image", record["sku"], row_decisions=row_decisions)
                key = json.dumps([list(category), "image", path], ensure_ascii=False, separators=(",", ":"))
                if key in differences:
                    differences[key].setdefault("images", []).extend((record.get("attachments") or {}).get(path, []))
                if target is None:
                    pending_skus.add(record["sku"])
                if target:
                    attachments[target].extend(file for file in files if file not in attachments[target])
                    local_attachments[target].extend((record.get("attachments") or {}).get(path, []))
            record["source_attachments"] = dict(attachments)
            if record.get("attachments"):
                record["attachments"] = dict(local_attachments)
        available = set(path for item in items for path in item["values"])
        view_paths = []
        for name in view_order or []:
            try:
                normalized = normalize_parameter_path(name)
            except ValueError:
                continue
            if normalized.casefold() in current:
                view_paths.append(current[normalized.casefold()])
        # 生成器遵循视图顺序；原图映射仍用于图片归属和正文取值。
        ranked = _ordered_paths(available, [*view_paths, *columns])
        for record in items:
            record["view_ordered"] = True
            record["view_fields"] = list(view_order or [])
            record["ordered_paths"] = _insert_attachment_paths(
                [path for path in ranked if path in record["values"]], set(record.get("source_attachments") or {}), columns,
                leading_headings=record.get("leading_image_headings"),
            )
            record["image_anchor_paths"] = [path for path in record["ordered_paths"] if path not in record["values"]]
            record["ordering_ready"] = record["sku"] not in pending_skus
    return list(differences.values())


def _preflight_source(db: Session, source: dict[str, Any], task_id: str = "", *,
                      field_decisions: dict[str, str] | None = None, field_signature: str = "") -> dict[str, Any]:
    records, missing, errors = _resolve_records(db, source)
    structural = []
    if source["empty_skus"]:
        structural.append({"reason": "存在空 SKU", "record_ids": source["empty_skus"]})
    if source["duplicate_skus"]:
        structural.append({"reason": "存在重复 SKU", "items": source["duplicate_skus"]})
    if source["invalid_fields"]:
        structural.append({"reason": "存在非法参数列名", "fields": source["invalid_fields"]})
    if not records:
        structural.append({"reason": "视图中没有可生成的 SKU"})
    stems: dict[str, list[str]] = defaultdict(list)
    for record in records:
        product = ProductRecord(0, record["sku"], record["product_name"], record["product_model"], "", {}, {})
        stems[output_stem(product).casefold()].append(record["sku"])
    collisions = [items for items in stems.values() if len(items) > 1]
    if collisions:
        structural.append({"reason": "SKU 与型号转换为文件名后发生冲突", "items": collisions})
    order = global_field_order(db)
    category_orders = []
    for category in dict.fromkeys(tuple(record["category"]) for record in records if len(record["category"]) == 2):
        category_orders.append(load_category_order(db, category[0], category[1], order["selected_paths"]))
    columns = list(source.get("parameter_columns") or dict.fromkeys(path for record in records for path in record.get("source_values", {})))
    signature = hashlib.sha256(json.dumps(columns, ensure_ascii=False).encode("utf-8")).hexdigest()
    if field_signature and field_signature != signature:
        structural.append({"reason": "飞书字段已变化，请重新读取并确认字段对应关系"})
        field_decisions = {}
    source_markdowns = {}
    if source.get("base_token") and source.get("table_id"):
        from features.parameter_extraction.source_originals import find_original_markdown
        for record in records:
            markdown = find_original_markdown({**record, "base_token": source["base_token"], "table_id": source["table_id"]})
            if markdown:
                source_markdowns[record["record_id"]] = markdown
    differences = _generation_order(db, records, columns, field_decisions or {}, order["selected_paths"],
                                    source_markdowns, source.get("view_order"))
    if source.get("base_token") and source.get("table_id"):
        from .order_service import freeze
        for record in records:
            freeze(db, {**source, "columns": columns, "view_fields": source.get("view_order") or []}, record)
    return {
        "valid": not structural and not missing and not errors and not any(item["status"] == "pending" for item in differences),
        "records": records, "record_count": len(records),
        "ignored_fields": source["ignored_fields"], "invalid_fields": source["invalid_fields"],
        "unmapped_fields": [{
            "source_path": path,
            "workbench_url": f"/field-mappings?source={quote(path)}&returnTo={quote(f'/product-detail-generator?taskId={task_id}' if task_id else '/product-detail-generator', safe='')}",
        } for path in missing],
        "errors": [*structural, *errors],
        "mapping_version": current_mapping_version(db),
        "global_order_version": order["version"], "global_order": order["selected_paths"],
        "category_orders": category_orders,
        "field_differences": differences, "field_signature": signature,
    }


def preflight(db: Session, request: dict[str, Any]) -> dict[str, Any]:
    task_id = str(request.get("task_id") or "")
    source_records = _read_records(db, request)
    if any(record.get("source_attachments") for record in source_records["records"]):
        _materialize_attachments(source_records["records"], source_records["base_token"], source_records["table_id"], task_id or "preview")
    result = _preflight_source(db, source_records, task_id,
                               field_decisions=request.get("field_decisions"), field_signature=request.get("field_signature", ""))
    if task_id:
        task, _snapshot = _editor_task(db, task_id)
        if task.status != TaskStatus.AWAITING_REVIEW.value:
            raise ValueError("参数图任务已开始生成")
        source = {
            key: str(request.get(key) or "").strip()
            for key in ("lark_url", "table_id", "view_id", "sku_field", "name_field", "model_field", "template_mode")
        }
        source.update(field_decisions=request.get("field_decisions") or {}, field_signature=result["field_signature"])
        row = db.query(ProductDetailPreflightCache).filter(ProductDetailPreflightCache.task_id == task_id).first()
        if row is None:
            row = ProductDetailPreflightCache(task_id=task_id, source_json="{}", result_json="{}")
            db.add(row)
        row.source_json = json.dumps(source, ensure_ascii=False)
        row.result_json = json.dumps(result, ensure_ascii=False)
        row.updated_at = datetime.now()
        db.commit()
    return result


def _ordered_paths(paths: set[str], preferred_paths: list[str]) -> list[str]:
    ranked = [path for path in preferred_paths if path in paths]
    ranked_set = set(ranked)
    ranked.extend(sorted(paths - ranked_set, key=str.casefold))
    return merge_field_order([], ranked)


def _insert_attachment_paths(paths: list[str], attachment_paths: set[str], field_paths: list[str] | None = None,
                             heading_order: list[str] | None = None, leading_headings: list[str] | None = None,
                             *, configured_headings: list[str] | None = None) -> list[str]:
    """按图片归属补齐分组，按原图顺序尾排小类规则识别的纯图片二级。"""
    result = list(paths)
    titles = heading_order or []
    for attachment in sorted(attachment_paths, key=lambda path: (titles.index(path) if path in titles else len(titles), path.casefold())):
        parts = parse_parameter_path(attachment)
        if len(parts) < 3:
            if not any(parse_parameter_path(path)[:len(parts)] == parts for path in result):
                anchor = next((path for path in field_paths or [] if parse_parameter_path(path)[:len(parts)] == parts), None)
                if anchor:
                    result.append(anchor)
                else:
                    # 纯图片分组也要进入模板；只有一级时内部占位二级不显示。
                    following = titles[titles.index(attachment) + 1:] if attachment in titles else []
                    index = next((i for i, path in enumerate(result)
                                  if serialize_parameter_path(parse_parameter_path(path)[:2]) in following), len(result))
                    if not any(serialize_parameter_path(parse_parameter_path(path)[:2]) in titles for path in paths):
                        index = next((i for i, path in enumerate(result)
                                      if parse_parameter_path(path)[0] == parts[0]), len(result))
                    result.insert(index, attachment if len(parts) == 2 else serialize_parameter_path((parts[0], parts[0])))
            continue
        if attachment in result:
            continue
        primary, secondary, _name = parse_parameter_path(attachment)
        index = next((
            offset for offset, path in enumerate(result)
            if parse_parameter_path(path)[:2] == (primary, secondary)
        ), len(result))
        result.insert(index, attachment)
    # 同名一二级和纯图片二级在本一级开头，多个图片分组保持原有相对顺序。
    preferred = set(leading_headings or [])
    for heading in attachment_paths:
        parts = parse_parameter_path(heading)
        if len(parts) == 2 and (parts[0].casefold() == parts[1].casefold() or not any(
                len(parse_parameter_path(path)) == 3 and parse_parameter_path(path)[:2] == parts for path in result)):
            preferred.add(heading)
    headings = list(dict.fromkeys(serialize_parameter_path(parse_parameter_path(path)[:2])
                                  for path in result))
    for heading in reversed([path for path in headings if path in preferred and path in attachment_paths]):
        parts = parse_parameter_path(heading)
        group = [path for path in result if parse_parameter_path(path)[:2] == parts]
        others = [path for path in result if parse_parameter_path(path)[:2] != parts]
        index = next((i for i, path in enumerate(others) if parse_parameter_path(path)[0] == parts[0]), None)
        if group and index is not None:
            result = others[:index] + group + others[index:]
    for heading in configured_headings or ():
        if heading not in attachment_paths or heading not in result or len(parse_parameter_path(heading)) != 2:
            continue
        primary, *_ = parse_parameter_path(heading)
        position = result.index(heading)
        result.pop(position)
        last = max((index for index, path in enumerate(result) if parse_parameter_path(path)[0] == primary),
                   default=position - 1)
        result.insert(last + 1, heading)
    return merge_field_order([], result)


def reconcile_template(template: TemplateConfig, paths: list[str], *, basic_first: bool = True) -> TemplateConfig:
    result = copy.deepcopy(template)
    old_fields = {field.key: field for section in result.sections for field in section.fields}
    legacy_fields = {(section.title, field.label): field for section in result.sections for field in section.fields}
    old_sections = {(section.primary, section.title): section for section in result.sections}
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for path in merge_field_order([], paths):
        primary, secondary = parse_parameter_path(path)[:2]
        groups[(primary, secondary)].append(path)
    primary_order = {primary: index for index, primary in enumerate(dict.fromkeys(primary for primary, _ in groups))}
    group_keys = sorted(groups, key=lambda group: (primary_order[group[0]], basic_first and group[1] != "基本信息"))
    sections = []
    for section_order, (primary, secondary) in enumerate(group_keys):
        section = copy.deepcopy(old_sections.get((primary, secondary)) or SectionConfig(
            key=f"{primary}.{secondary}", title=secondary, primary=primary,
        ))
        section.order, section.primary, section.title = section_order, primary, secondary
        section.fields = []
        for field_order, path in enumerate(groups[(primary, secondary)]):
            if len(parse_parameter_path(path)) == 2:
                continue
            _primary, secondary, name = parse_parameter_path(path)
            existing_field = old_fields.get(path) or legacy_fields.get((secondary, name))
            field = copy.deepcopy(existing_field or FieldConfig(key=path, label=name))
            # 商品名称属于产品识别信息，默认跨两列显示；用户在字段级样式中仍可随时改回紧凑布局。
            if name in FULL_ROW_NAME_FIELDS and "compact" not in field.row_override.content_layout:
                field.row_override.content_layout["compact"] = False
            field.order, field.key, field.label = field_order, path, parse_parameter_path(path)[2]
            section.fields.append(field)
        sections.append(section)
    result.schema_version, result.sections, result.title = 3, sections, ""
    return result


def _hydrated(template: TemplateConfig) -> TemplateConfig:
    result = copy.deepcopy(template)
    # 参数图预览与导出统一为800像素，兼容旧任务冻结的画布与导出倍率。
    result.canvas.width, result.canvas.export_scale = 800, 1
    result.assets = [asset_store.get(item.id, include_data=True) for item in asset_store.list()]
    return result


def preview_html(record: dict[str, Any], template_payload: dict[str, Any], global_paths: list[str]) -> str:
    product, template = _preview_render_input(record, template_payload, global_paths)
    return PageRenderer().html(product, template).html


def _preview_render_input(
    record: dict[str, Any], template_payload: dict[str, Any], global_paths: list[str],
) -> tuple[ProductRecord, TemplateConfig]:
    template = TemplateConfig.from_dict(template_payload)
    if record.get("ordering_ready") is False:
        raise ValueError("请先确认字段差异和图片归属，再预览或导出")
    attachments = record.get("attachments") or {}
    positions = []
    if record.get("view_ordered"):
        from .order_service import resolve
        empty = {scope: {"rules": []} for scope in ("global", "minor", "sku")}
        paths, positions, warnings = resolve(record, record.get("order_columns") or record.get("ordered_paths") or list(record.get("values") or {}),
                                            record.get("order_settings") or empty)
        record["order_issues"] = warnings
    else:
        from .crop_policy import text_sections
        from .order_service import place_source_image_sections, visible_source_headings

        headings = visible_source_headings(record)
        paths = _ordered_paths(set(record.get("values") or {}), global_paths or record.get("ordered_paths") or [])
        paths = _insert_attachment_paths(paths, set(attachments), record.get("image_anchor_paths"),
                                        headings, record.get("leading_image_headings"),
                                        configured_headings=record.get("configured_image_headings"))
        paths, _ = place_source_image_sections(paths, headings, attachments, text_sections(record))
    template = _hydrated(reconcile_template(template, paths, basic_first=not record.get("view_ordered")))
    product = ProductRecord(0, record["sku"], record.get("product_name", ""), record.get("product_model", ""), "", {}, {}, record.get("values") or {}, attachments, record.get("image_field_aliases") or {}, record.get("source_structure") or {})
    product.image_captions = record.get("image_captions") or {}
    if positions:
        from .order_service import arrange_images
        # 图片挪位只改渲染输入，原记录的图片归属和附件写回保持原路径。
        product.attachments = copy.deepcopy(product.attachments)
        arrange_images(product, template, record, positions)
    return product, template


def export_preview(record: dict[str, Any], template_payload: dict[str, Any], global_paths: list[str]) -> tuple[bytes, str, str]:
    """按当前未保存模板导出单个 SKU；分页时返回仅含该 SKU 的 ZIP。"""
    product, template = _preview_render_input(record, template_payload, global_paths)
    pages = PageRenderer().render_pages(product, template)
    image_format = template.canvas.export_format
    media_type = "image/jpeg" if image_format == "jpg" else "image/png"
    if len(pages) == 1:
        return image_bytes(pages[0].image, image_format), output_filename(product, image_format), media_type
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as archive:
        for index, rendered in enumerate(pages, 1):
            archive.writestr(output_filename(product, image_format, index), image_bytes(rendered.image, image_format))
    return output.getvalue(), f"{output_stem(product)}.zip", "application/zip"


def snapshot_path(task_id: str) -> Path:
    return settings.TASKS_DIR / f"{task_id}_{SNAPSHOT_SUFFIX}"


def create_generation_task(db: Session, request: dict[str, Any]) -> Task:
    from .design_templates import sku_context, with_sku_rules

    source = _read_records(db, request)
    checked = _preflight_source(db, source, field_decisions=request.get("field_decisions"),
                               field_signature=request.get("field_signature", ""))
    if not checked["valid"]:
        error = ValueError("飞书数据预检未通过")
        error.details = checked  # type: ignore[attr-defined]
        raise error
    records = checked["records"]
    order = {"version": checked["global_order_version"], "selected_paths": checked["global_order"]}
    mode = str(request.get("template_mode") or "global")
    templates: dict[str, dict[str, Any]] = {}
    template_versions: dict[str, int] = {}
    choices = {}
    for record in records:
        major, minor = (record["category"] + ["", ""])[:2]
        if (major, minor) not in choices:
            choices[major, minor] = generation_design_choice(
                db, major, minor, base_token=source.get("base_token", ""), legacy_category=mode == "category"
            )
        selected = choices[major, minor]
        key = selected["key"] if selected else "global"
        sku_version, rules = sku_context(db, source.get("base_token"), source.get("table_id"), record.get("record_id"))
        if rules:
            key = f"{key}:sku:{record['record_id']}:{sku_version}"
        if key not in templates:
            loaded = selected or load_template(db)
            templates[key] = with_sku_rules(loaded["template"], rules)
            template_versions[key] = loaded["version"]
        record["ordered_paths"] = _insert_attachment_paths(record["ordered_paths"], set(record.get("source_attachments") or {}),
                                                           leading_headings=record.get("leading_image_headings"))
        record["template_key"] = key
    task_id = str(request.get("task_id") or "")
    if task_id:
        task, config_snapshot = _editor_task(db, task_id)
        if task.status != TaskStatus.AWAITING_REVIEW.value:
            raise ValueError("参数图任务已开始生成")
        db.query(TaskStep).filter(TaskStep.task_id == task_id).delete()
        if source.get("table_name"):
            from .task_naming import task_name
            task.name = task_name(source["table_name"], task.created_at)
        task.status, task.result_file, task.completed_at = "pending", None, None
    else:
        from .task_naming import task_name
        now = datetime.now()
        task = Task(name=task_name(source["table_name"], now), created_at=now, status="pending", lark_url=request.get("lark_url"))
        db.add(task)
        db.flush()
        config_snapshot = TaskConfigSnapshot(task_id=task.id, task_type="product_detail_generation")
    if any(record.get("source_attachments") for record in records):
        _materialize_attachments(records, source["base_token"], source["table_id"], task.id)
    config = {key: request.get(key) for key in ("lark_url", "table_id", "view_id", "sku_field", "name_field", "model_field", "template_mode")}
    config.update({"table_name": source.get("table_name", ""), "mapping_version": checked["mapping_version"], "global_order_version": order["version"], "template_versions": template_versions,
                   "field_decisions": request.get("field_decisions") or {}, "field_signature": checked["field_signature"]})
    config_snapshot.config_json = json.dumps(config, ensure_ascii=False)
    db.add(config_snapshot)
    for step in ("read_records", "freeze_snapshot", "render_images", "package_archive"):
        db.add(TaskStep(task_id=task.id, step=step, status="pending", progress=0))
    snapshot_path(task.id).write_text(json.dumps({"records": records, "templates": templates, "global_order": order["selected_paths"]}, ensure_ascii=False), encoding="utf-8")
    db.commit()
    return task


def run_generation_task(task_id: str) -> None:
    from database import SessionLocal
    db = SessionLocal()
    try:
        task = db.get(Task, task_id)
        if not task:
            return
        task.status = TaskStatus.RUNNING.value
        steps = {step.step: step for step in db.query(TaskStep).filter(TaskStep.task_id == task_id).all()}
        for step in (steps["read_records"], steps["freeze_snapshot"]):
            step.status, step.progress = "completed", 100
        render_step, package_step = steps["render_images"], steps["package_archive"]
        render_step.status, render_step.error = "running", None
        package_step.status, package_step.error = "pending", None
        db.commit()
        snapshot = json.loads(snapshot_path(task_id).read_text(encoding="utf-8"))
        config_snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
        prior_summary = json.loads(config_snapshot.summary_json or "{}") if config_snapshot else {}
        retry_skus = {item["sku"] for item in prior_summary.get("failures", []) if item.get("sku")}
        pending_records = [item for item in snapshot["records"] if not retry_skus or item["sku"] in retry_skus]
        output_dir = settings.EXPORTS_DIR / task_id
        output_dir.mkdir(parents=True, exist_ok=True)
        failures = []
        output_by_sku: dict[str, list[str]] = dict(prior_summary.get("output_by_sku") or {})
        if retry_skus:
            for sku in retry_skus:
                for filename in output_by_sku.pop(sku, []):
                    (output_dir / filename).unlink(missing_ok=True)
        renderer = PageRenderer()
        with BrowserRenderSession(renderer) as session:
            for index, raw in enumerate(pending_records, 1):
                db.refresh(task)
                if task.status == TaskStatus.CANCELLED.value:
                    return
                try:
                    record, template = _preview_render_input(raw, snapshot["templates"][raw["template_key"]], raw["ordered_paths"])
                    pages = session.render_pages(record, template)
                    for page_index, rendered in enumerate(pages, 1):
                        filename = output_filename(record, template.canvas.export_format, page_index if len(pages) > 1 else None)
                        path = output_dir / filename
                        path.write_bytes(image_bytes(rendered.image, template.canvas.export_format))
                        output_by_sku.setdefault(raw["sku"], []).append(filename)
                except Exception as exc:
                    failures.append({"sku": raw["sku"], "reason": str(exc)})
                render_step.progress = index * 100 / max(1, len(pending_records))
                db.commit()
        render_step.status = "failed" if failures else "completed"
        render_step.error = json.dumps(failures, ensure_ascii=False) if failures else None
        if failures:
            task.status, package_step.status = "failed", "pending"
        else:
            package_step.status = "running"
            archive_path = output_dir / "parameter-images.zip"
            with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_STORED) as archive:
                for filename in sorted({name for names in output_by_sku.values() for name in names}):
                    archive.write(output_dir / filename, filename)
            package_step.status, package_step.progress = "completed", 100
            task.status, task.result_file, task.completed_at = "completed", str(archive_path), datetime.now()
        if config_snapshot:
            config_snapshot.summary_json = json.dumps({
                "output_count": sum(len(names) for names in output_by_sku.values()),
                "output_by_sku": output_by_sku,
                "failures": failures,
            }, ensure_ascii=False)
        task.updated_at = datetime.now()
        db.commit()
    except Exception as exc:
        db.rollback()
        task = db.get(Task, task_id)
        if task and task.status != TaskStatus.CANCELLED.value:
            task.status, task.updated_at = TaskStatus.FAILED.value, datetime.now()
            running = db.query(TaskStep).filter(
                TaskStep.task_id == task_id,
                TaskStep.status.in_(["running", "pending"]),
            ).order_by(TaskStep.created_at).first()
            if running:
                running.status, running.error = "failed", str(exc)
            config_snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
            if config_snapshot:
                config_snapshot.summary_json = json.dumps({"output_count": 0, "failures": [{"reason": str(exc)}]}, ensure_ascii=False)
            db.commit()
    finally:
        db.close()
