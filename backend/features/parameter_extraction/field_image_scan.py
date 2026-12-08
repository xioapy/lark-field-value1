"""字段审核暂停期间的手动选图校验。"""
import json
from pathlib import Path

from components.image_locator import DetailImageLocator
from components.lark_client import LarkClient
from models.task import ManualSkuRerunImage, ManualSkuRerunPreflightResponse
from features.review_data.field_task_artifacts import field_task_directory, image_scan_path, save_image_scan, task_json_path
from features.shared.parameter_matcher import normalize_sku
from features.workflow.sku_rerun_service import _detail_images, _image_dimensions, _manual_image_id
from features.parameter_extraction.image_location_parser import ImageLocationParser


def load_image_scan(task) -> dict:
    path = image_scan_path(task)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {
        "missing_skus": [], "unavailable_skus": [], "contexts": [], "manual_selections": {},
    }


def field_review_image_candidates(path: str) -> tuple[Path | None, list[Path], bool]:
    """优先使用详情目录；没有详情目录时列出当前路径及其一级子目录的图片供人工确认。"""
    if not path:
        return None, [], False
    root = Path(path)
    detail_dir = DetailImageLocator().find_detail_directory(root)
    if detail_dir is not None:
        return detail_dir, _detail_images(detail_dir), False
    if not root.is_dir():
        return None, [], True
    root_resolved = root.resolve()
    images = _detail_images(root)
    for child in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
        if child.is_dir() and child.resolve().is_relative_to(root_resolved):
            images.extend(_detail_images(child))
    return root, images, True


def prepare_pending_manual_images(task, snapshot) -> dict:
    """首次预览前缓存待人工选图 SKU 的飞书记录，供现有选图流程复用。"""
    scan = load_image_scan(task)
    if scan["contexts"]:
        return scan
    config = json.loads(snapshot.config_json or "{}")
    skus = config.get("manual_image_skus") or []
    fill = config.get("fill_config") or {}
    selection = (fill.get("tables") or [])[0]
    client = LarkClient()
    resolved = client.resolve_url(task.lark_url or "")
    base_token = str(resolved.get("base_token") or resolved.get("app_token") or "")
    if not base_token:
        raise ValueError("无法解析飞书 Base token")
    table_id, view_id = selection["table_id"], selection["view_id"]
    table = next((item for item in client.list_tables(base_token) if str(item.get("table_id") or item.get("id")) == table_id), None)
    view = next((item for item in client.list_views(base_token, table_id) if str(item.get("view_id") or item.get("id")) == view_id), None)
    if not table or not view:
        raise ValueError("所选数据表或视图已失效")
    contexts = []
    for record in client.list_records(base_token, table_id, view_id=view_id):
        fields = record.get("fields") or record.get("record") or {}
        sku = normalize_sku(fields.get(fill.get("sku_field") or "商品编号"))
        if sku not in skus:
            continue
        parsed = ImageLocationParser().parse(fields.get(fill.get("path_field") or "主图详情图片路径"))
        contexts.append({"table_id": table_id, "view_id": view_id,
                         "sku": sku, "record_id": str(record.get("record_id") or record.get("id") or ""),
                         "path": parsed.location if parsed.is_windows_path else "",
                         "table_name": str(table.get("name") or table_id),
                         "view_name": str(view.get("view_name") or view.get("name") or view_id)})
    for sku in skus:
        if sum(context["sku"] == sku for context in contexts) != 1:
            raise ValueError(f"SKU {sku} 在当前视图中不存在或不唯一")
    scan["contexts"] = contexts
    save_image_scan(image_scan_path(task), scan)
    return scan


def reusable_image_contexts(contexts: list[dict], previous: list[dict], manual: dict) -> dict:
    cached = {(item.get("table_id"), item.get("record_id")): item for item in previous}
    reusable = {}
    for context in contexts:
        record_id = str(context.get("record_id") or "")
        old = cached.get((context.get("table_id"), record_id))
        if old is None:
            # 早期待执行任务检查点没有 table_id/view_id；record_id 是飞书记录的
            # 稳定标识，允许这类旧检查点继续复用已生成的手动长图。
            matches = [
                item for item in previous
                if str(item.get("record_id") or "") == record_id
                and (not item.get("table_id") or item.get("table_id") == context.get("table_id"))
                and (not item.get("view_id") or item.get("view_id") == context.get("view_id"))
            ]
            old = matches[0] if len(matches) == 1 else None
        old = old or {}
        image = old.get("image_result") or {}
        path = image.get("long_image_path")
        selection = manual.get(str(context.get("record_id")))
        if (old.get("path") == context.get("path")
                and normalize_sku(old.get("sku")) == normalize_sku(context.get("sku"))
                and path and Path(path).is_file()
                and (not selection or set(selection.get("image_paths") or []) == set(image.get("detail_images") or []))):
            reusable[str(context.get("record_id"))] = old
    return reusable


def manual_image_preview(task, sku: str):
    scan = load_image_scan(task)
    contexts = [context for context in scan["contexts"] if normalize_sku(context.get("sku")) == normalize_sku(sku)]
    if len(contexts) != 1:
        raise ValueError("SKU 不存在或对应多条记录，请检查当前任务视图")
    context = contexts[0]
    directory, paths, fallback = field_review_image_candidates(str(context.get("path") or ""))
    if directory is None:
        raise ValueError("图片路径不存在或无法访问，请修复路径后重新扫描")
    if not paths:
        raise ValueError("当前路径下没有可选择的图片，请补充图片后重新扫描")
    preview = ManualSkuRerunPreflightResponse(
        sku=str(context["sku"]), table_name=str(context.get("table_name") or ""),
        view_name=str(context.get("view_name") or ""), record_id=str(context["record_id"]),
        image_path=str(context["path"]),
        images=[ManualSkuRerunImage(id=_manual_image_id(path), filename=str(path.relative_to(directory)) if fallback else path.name,
                                   width=_image_dimensions(path)[0], height=_image_dimensions(path)[1]) for path in paths],
    )
    return preview, {_manual_image_id(path): path for path in paths}


def save_manual_images(task, sku: str, image_ids: list[str]) -> ManualSkuRerunPreflightResponse:
    """保存当前 SKU 的选图；调用方决定后续是继续扫描还是重跑。"""
    preview, images = manual_image_preview(task, sku)
    selected_ids = {str(image_id).strip() for image_id in image_ids if str(image_id).strip()}
    if not selected_ids or not selected_ids.issubset(images):
        raise ValueError("请至少选择一张有效的当前 SKU 参数图")
    scan = load_image_scan(task)
    scan["images_confirmed"] = False
    scan.setdefault("manual_selections", {})[preview.record_id] = {
        "path": preview.image_path,
        "image_paths": [str(path) for image_id, path in images.items() if image_id in selected_ids],
    }
    for context in scan.get("contexts") or []:
        if str(context.get("record_id")) == preview.record_id:
            context.pop("image_result", None)
    save_image_scan(image_scan_path(task), scan)
    return preview


def stitch_manual_images(task, record_id: str) -> None:
    """保存手动选图后立即生成可预览长图。"""
    from features.parameter_extraction.image_processor import ImageProcessor

    scan = load_image_scan(task)
    context = next(item for item in scan["contexts"] if str(item.get("record_id")) == record_id)
    selection = scan["manual_selections"][record_id]
    processor = ImageProcessor(confidence_threshold=1.0)
    processor.output_dir = field_task_directory(task) / "image"
    processor.output_stem = record_id
    result = processor.process_selected_images(
        str(context["path"]), selection["image_paths"], category=str(context.get("table_name") or "未分类"),
    )
    context["image_result"] = result
    sku = str(context["sku"])
    for key in ("missing_skus", "unavailable_skus"):
        scan[key] = [value for value in scan.get(key) or [] if value != sku]
    if not result["long_image_path"]:
        scan.setdefault("unavailable_skus", []).append(sku)
    save_image_scan(image_scan_path(task), scan)
    if not result["long_image_path"]:
        raise ValueError(result["error"] or "参数图拼接失败")


def prepare_mapping_review_sku_rerun(task, sku: str, image_ids: list[str]) -> ManualSkuRerunPreflightResponse:
    """保存选图并让字段审核执行器仅重新处理这个 SKU。"""
    preview, _ = manual_image_preview(task, sku)
    contexts_path = task_json_path(task.id, "sku_contexts")
    if not contexts_path.is_file():
        raise ValueError("当前任务缺少 SKU 提取检查点，无法重跑")
    cached = json.loads(contexts_path.read_text(encoding="utf-8"))
    if not isinstance(cached, dict):
        raise ValueError("当前任务的 SKU 提取检查点格式无效，无法重跑")
    found = False
    for context in cached.get("all_contexts") or []:
        if str(context.get("record_id") or "") == preview.record_id:
            found = True
            for key in ("image_result", "extraction_result", "parameters", "source_type", "source_file"):
                context.pop(key, None)
    if not found:
        raise ValueError("当前任务检查点中找不到该 SKU，无法重跑")
    preview = save_manual_images(task, sku, image_ids)
    scan = load_image_scan(task)
    for context in scan.get("contexts") or []:
        if str(context.get("record_id") or "") == preview.record_id:
            for key in ("image_result", "extraction_result", "parameters", "source_type", "source_file"):
                context.pop(key, None)
    save_image_scan(image_scan_path(task), scan)
    cached["extracted_contexts"] = [
        context for context in cached.get("extracted_contexts") or []
        if str(context.get("record_id") or "") != preview.record_id
    ]
    cached["image_scan_pending"] = True
    save_image_scan(contexts_path, cached)
    return preview
