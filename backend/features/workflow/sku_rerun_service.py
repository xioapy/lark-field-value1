"""按 SKU 从飞书当前视图重新找图前的强校验。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from PIL import Image
from sqlalchemy.orm import Session

from components.image_locator import DetailImageLocator
from components.lark_client import LarkClient
from components.windows_filename_sort import sort_windows_filenames
from models.task import (
    ManualSkuRerunImage,
    ManualSkuRerunPreflightResponse,
    SkuRerunPreflightItem,
    SkuRerunPreflightResponse,
)
from schemas.task import Task, TaskConfigSnapshot
from features.value_fill.fill_markdown_resume_service import normalize_rerun_skus, resolve_inherited_fill_config
from features.parameter_extraction.image_location_parser import ImageLocationParser
from features.shared.parameter_matcher import normalize_sku


SUPPORTED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


def _manual_image_id(path: Path) -> str:
    """给前端返回不可解释的图片标识，提交时仍必须重新解析并校验。"""
    return hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()


def _image_dimensions(path: Path) -> tuple[int, int]:
    try:
        with Image.open(path) as image:
            return image.width, image.height
    except OSError:
        return 0, 0


def _detail_images(detail_dir: Path) -> list[Path]:
    """只返回详情目录本身的图片，拒绝经符号链接跳出目录的文件。"""
    root = detail_dir.resolve()
    return sort_windows_filenames(
        (
            path for path in detail_dir.iterdir()
            if (
                path.is_file()
                and path.suffix.lower() in SUPPORTED_IMAGE_SUFFIXES
                and path.resolve().is_relative_to(root)
            )
        ),
        key=lambda path: path.name,
    )


def _record_fields(record: dict[str, Any]) -> dict[str, Any]:
    value = record.get("fields") or record.get("record") or {}
    return value if isinstance(value, dict) else {}


def _record_id(record: dict[str, Any]) -> str:
    return str(record.get("record_id") or record.get("id") or "")


def preflight_fill_sku_rerun(
    source_task: Task,
    source_snapshot: TaskConfigSnapshot | None,
    skus: list[str],
    *,
    db: Session,
    client: LarkClient | None = None,
    record_ids: list[str] | None = None,
) -> SkuRerunPreflightResponse:
    if not source_snapshot or source_snapshot.task_type != "fill_parameters":
        raise ValueError("仅填写参数任务支持按 SKU 重新找图")
    if source_task.status in {"running", "awaiting_review"}:
        raise ValueError("任务执行中或等待审核，不能创建按 SKU 重跑任务")
    normalized = list(dict.fromkeys(record_ids)) if record_ids else list(normalize_rerun_skus(skus))
    fill_config = resolve_inherited_fill_config(db, source_snapshot)
    selected = fill_config.get("tables") or []
    if not selected:
        raise ValueError("来源任务缺少数据表与视图配置")
    sku_field = str(fill_config.get("sku_field") or "商品编号")
    path_field = str(fill_config.get("path_field") or "主图详情图片路径")
    lark = client or LarkClient()
    resolved = lark.resolve_url(source_task.lark_url or "")
    base_token = str(resolved.get("base_token") or resolved.get("app_token") or "")
    if not base_token:
        raise ValueError("无法从来源任务飞书 URL 解析 Base token")

    table_by_id = {
        str(item.get("table_id") or item.get("id") or ""): item
        for item in lark.list_tables(base_token)
    }
    wanted = set(normalized)
    candidates: dict[str, list[dict[str, str]]] = {sku: [] for sku in normalized}
    for selection in selected:
        table_id = str(selection.get("table_id") or "")
        view_id = str(selection.get("view_id") or "")
        table = table_by_id.get(table_id)
        if not table:
            raise ValueError(f"数据表不存在或无权访问: {table_id}")
        table_name = str(table.get("name") or table_id)
        views = lark.list_views(base_token, table_id)
        view = next((item for item in views if str(item.get("view_id") or item.get("id") or "") == view_id), None)
        if not view:
            raise ValueError(f"{table_name} 中找不到所选视图 {view_id}")
        view_name = str(view.get("view_name") or view.get("name") or view_id)
        field_names = {
            str(item.get("field_name") or item.get("name") or "").strip()
            for item in lark.list_fields(base_token, table_id)
        }
        if sku_field not in field_names or path_field not in field_names:
            raise ValueError(f"{table_name} 缺少 SKU 字段或图片路径字段")
        for record in lark.list_records(base_token, table_id, view_id=view_id):
            fields = _record_fields(record)
            sku = normalize_sku(fields.get(sku_field))
            key = _record_id(record) if record_ids else sku
            if key not in wanted:
                continue
            parsed = ImageLocationParser().parse(fields.get(path_field))
            candidates[key].append({
                **({"sku": sku} if record_ids else {}),
                "table_id": table_id,
                "table_name": table_name,
                "view_id": view_id,
                "view_name": view_name,
                "record_id": _record_id(record),
                "image_path": parsed.location if parsed.is_windows_path else "",
                "path_error": parsed.error_code or "",
            })

    items: list[SkuRerunPreflightItem] = []
    for sku in normalized:
        matches = candidates[sku]
        if not matches:
            items.append(SkuRerunPreflightItem(sku=sku, status="not_found", reason="配置视图中未找到 SKU"))
            continue
        if len(matches) > 1:
            items.append(SkuRerunPreflightItem(sku=sku, status="ambiguous", reason="SKU 在配置视图中重复命中", matches=len(matches)))
            continue
        match = matches[0]
        sku = match.pop("sku", sku)
        if not sku:
            raise ValueError("所选记录的SKU为空，不能重填")
        if not match["image_path"]:
            error = match.pop("path_error")
            status = "missing_path" if error == "EMPTY_PATH" else "invalid_path"
            reason = "图片路径为空" if status == "missing_path" else "图片路径无法解析为 Windows 路径"
            items.append(SkuRerunPreflightItem(sku=sku, status=status, reason=reason, matches=1, **match))
            continue
        match.pop("path_error")
        items.append(SkuRerunPreflightItem(sku=sku, status="valid", can_create=True, matches=1, **match))
    warnings = []
    if len(normalized) > 50:
        warnings.append(f"本次包含 {len(normalized)} 个 SKU，找图、识图和人工审核耗时会明显增加")
    return SkuRerunPreflightResponse(
        normalized_skus=list(dict.fromkeys(item.sku for item in items)),
        items=items,
        can_create=bool(items) and all(item.can_create for item in items),
        warnings=warnings,
    )


def preflight_fill_manual_sku_rerun(
    source_task: Task,
    source_snapshot: TaskConfigSnapshot | None,
    sku_value: str,
    *,
    db: Session,
    client: LarkClient | None = None,
    record_id: str = "",
) -> ManualSkuRerunPreflightResponse:
    """校验一个 SKU，并列出其详情目录中所有可手动选择的图片。"""
    preview = preflight_fill_sku_rerun(
        source_task,
        source_snapshot,
        [sku_value],
        db=db,
        client=client,
        record_ids=[record_id] if record_id else None,
    )
    if not preview.can_create or len(preview.items) != 1:
        reason = preview.items[0].reason if preview.items else "SKU 预校验未通过"
        raise ValueError(f"SKU 预校验未通过：{reason}")
    return _manual_preview(preview.items[0])


def _manual_preview(item, *, include_dimensions=True):
    detail_dir = DetailImageLocator().find_detail_directory(Path(item.image_path))
    if not detail_dir:
        raise ValueError("未找到详情图目录，无法手动选择参数图")

    image_paths = _detail_images(detail_dir)
    if not image_paths:
        raise ValueError("详情图目录中没有可选择的图片")
    images = []
    for path in image_paths:
        width, height = _image_dimensions(path) if include_dimensions else (0, 0)
        images.append(ManualSkuRerunImage(
            id=_manual_image_id(path),
            filename=path.name,
            width=width,
            height=height,
        ))
    return ManualSkuRerunPreflightResponse(
        sku=item.sku,
        table_name=item.table_name,
        view_name=item.view_name,
        record_id=item.record_id,
        image_path=item.image_path,
        images=images,
    )


def resolve_manual_sku_rerun_images(
    source_task: Task,
    source_snapshot: TaskConfigSnapshot | None,
    sku_value: str,
    image_ids: list[str],
    *,
    db: Session,
    client: LarkClient | None = None,
    record_id: str = "",
) -> tuple[ManualSkuRerunPreflightResponse, list[Path]]:
    """重新解析目录并将提交的图片标识限制到当前 SKU 的详情图内。"""
    preview = preflight_fill_manual_sku_rerun(
        source_task,
        source_snapshot,
        sku_value,
        db=db,
        client=client,
        record_id=record_id,
    )
    return preview, _resolve_manual_images(preview, image_ids)


def _resolve_manual_images(preview, image_ids):
    selected_ids = {str(value).strip() for value in image_ids if str(value).strip()}
    if not selected_ids:
        raise ValueError("请至少选择一张参数图")

    detail_dir = DetailImageLocator().find_detail_directory(Path(preview.image_path))
    if not detail_dir:
        raise ValueError("详情图目录已不存在，请重新校验 SKU")
    by_id = {_manual_image_id(path): path for path in _detail_images(detail_dir)}
    unknown_ids = selected_ids - set(by_id)
    if unknown_ids:
        raise ValueError("所选图片已失效或不属于该 SKU 的详情图目录，请重新校验")
    selected = sort_windows_filenames(
        (by_id[item] for item in selected_ids),
        key=lambda path: path.name,
    )
    if not selected:
        raise ValueError("请至少选择一张参数图")
    return selected


def resolve_manual_batch_images(source_task, source_snapshot, selections, *, db, client=None):
    ids = [item.record_id for item in selections]
    if not all(ids) or len(set(ids)) != len(ids):
        raise ValueError("请先逐条加载选图，记录不能重复")
    preview = preflight_fill_sku_rerun(source_task, source_snapshot, [], db=db, client=client, record_ids=ids)
    if not preview.can_create:
        raise ValueError("所选记录已离开来源视图或图片路径无效，请重新加载")
    resolved = {}
    choices = {item.record_id: item for item in selections}
    for item in preview.items:
        choice = choices[item.record_id]
        if normalize_sku(choice.sku) != item.sku:
            raise ValueError("选图后记录SKU发生变化，请重新加载")
        paths = _resolve_manual_images(_manual_preview(item), choice.image_ids)
        resolved[item.record_id] = {"sku": item.sku, "image_paths": [str(path) for path in paths]}
    return preview, resolved
