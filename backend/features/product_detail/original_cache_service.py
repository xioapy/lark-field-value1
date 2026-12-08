"""按多维表、记录和当前源目录绑定已补齐的任务拼接图。"""

import hashlib
import json
import ntpath
import re
from pathlib import Path

from config import settings
from .source_structure_service import _signature
from .data_source import tasks_dir


def find_latest_task_original(record, rows):
    """只在已关联的来源任务内，按固定序号优先读取重跑图。"""
    from features.parameter_extraction.image_location_parser import ImageLocationParser
    from features.shared.parameter_matcher import normalize_sku
    from features.review_data.field_task_artifacts import task_json_path

    task_ids = {row.source_task_id for row in rows if row.source_task_id}
    if len(task_ids) != 1 or not record.get("record_id"):
        return None
    task_id = next(iter(task_ids))
    roots = [path.resolve() for path in tasks_dir().glob(f"*_{task_id}") if path.is_dir()]
    if len(roots) != 1:
        return None
    root = roots[0]
    sku = record.get("mapping_sku") or record["sku"]

    def directory(value):
        parsed = ImageLocationParser().parse(value)
        return ntpath.normcase(ntpath.normpath(parsed.location if parsed.is_windows_path else str(value or "")))

    for path, key in ((root / "json" / "image_scan.json", "contexts"),
                      (task_json_path(task_id, "sku_contexts"), "all_contexts")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            matches = [context for context in payload.get(key, [])
                       if context.get("record_id") == record["record_id"]
                       and normalize_sku(context.get("sku")) == sku
                       and all(not context.get(name) or context[name] == record.get(name)
                               for name in ("base_token", "table_id"))]
            if len(matches) != 1:
                continue
            context = matches[0]
            result = context.get("image_result") or {}
            if record.get("image_path") and directory(context.get("path") or result.get("original_path")) != directory(record["image_path"]):
                continue
            stem = context.get("image_stem")
            if not stem:
                match = re.fullmatch(r"(.+_\d{4,})_(?:manual_)?long\.jpg", Path(result.get("long_image_path") or "").name, re.I)
                stem = match[1] if match else ""
            safe_sku = re.sub(r'[<>:"/\\|?*]', '_', str(sku)).strip().rstrip('. ')[:100] or 'SKU'
            if not re.fullmatch(re.escape(safe_sku) + r"_\d{4,}", stem):
                continue
            for suffix in ("_manual_long.jpg", "_long.jpg"):
                candidate = (root / "image" / (stem + suffix)).resolve()
                if candidate.is_relative_to(root) and candidate.is_file():
                    return candidate
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def original_index_path(base_token, table_id):
    scope = hashlib.sha256(json.dumps([base_token, table_id]).encode()).hexdigest()
    return tasks_dir() / "temp" / "parameter-originals" / scope / "index.json"


def find_backfilled_original(record, rows):
    base, table = record.get("base_token"), record.get("table_id")
    if not base or not table:
        return None
    try:
        index = json.loads(original_index_path(base, table).read_text(encoding="utf-8"))
        if index["base_token"] != base or index["table_id"] != table:
            return None
        item = index["records"][record["record_id"]]
        if (item["sku"] != record["sku"] or item["image_path"] != record.get("image_path", "")
                or item["catalog_signature"] != _signature(rows)):
            return None
        source = Path(item["source_path"]).resolve()
        if (not source.is_relative_to(tasks_dir().resolve()) or not source.is_file()
                or hashlib.sha256(source.read_bytes()).hexdigest() != item["source_sha256"]):
            return None
        return source
    except (OSError, ValueError, KeyError, TypeError):
        return None
