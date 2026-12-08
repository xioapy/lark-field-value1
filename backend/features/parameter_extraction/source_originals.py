"""按飞书记录长期保存拼接原图，独立于任务目录和参数目录版本。"""
import hashlib
import json
import ntpath
import shutil
from pathlib import Path
from uuid import uuid4

from config import settings
from .image_location_parser import ImageLocationParser


def _root():
    from features.product_detail.data_source import data_dir
    return data_dir() / "parameter-originals"


def _record_path(record):
    identity = [str(record.get(key) or "") for key in ("base_token", "table_id", "record_id")]
    if not all(identity):
        raise ValueError("拼接图必须关联飞书 Base、表和记录")
    if record.get("fill_source_task_id"):
        identity.append(str(record["fill_source_task_id"]))
    return _root() / "records" / (hashlib.sha256(json.dumps(identity).encode()).hexdigest() + ".json")


def save_original(record, source, *, provenance="", markdown=None):
    source = Path(source)
    content = source.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    target = _root() / "images" / (digest + source.suffix.lower())
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != digest:
        temporary = target.with_name(uuid4().hex + ".tmp")
        temporary.write_bytes(content)
        temporary.replace(target)
    item = {key: str(record.get(key) or "") for key in ("base_token", "table_id", "record_id", "sku", "image_path", "fill_source_task_id")}
    item.update(source_path=str(target.resolve()), source_sha256=digest, provenance=provenance)
    if markdown and Path(markdown).is_file():
        text = Path(markdown).read_bytes()
        md = _root() / "markdown" / (hashlib.sha256(text).hexdigest() + ".md")
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_bytes(text)
        item["markdown_path"] = str(md.resolve())
    path = _record_path(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    return target.resolve()


def find_original(record):
    try:
        item = json.loads(_record_path(record).read_text(encoding="utf-8"))
        if any(item[key] != str(record.get(key) or "") for key in ("base_token", "table_id", "record_id", "sku")):
            return None
        def directory(value):
            parsed = ImageLocationParser().parse(value)
            return ntpath.normcase(ntpath.normpath(parsed.location if parsed.is_windows_path else str(value or "")))
        if directory(item["image_path"]) != directory(record.get("image_path")):
            return None
        source = Path(item["source_path"]).resolve()
        if (source.is_relative_to((_root() / "images").resolve()) and source.is_file()
                and hashlib.sha256(source.read_bytes()).hexdigest() == item["source_sha256"]):
            return source
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def find_original_markdown(record):
    try:
        item = json.loads(_record_path(record).read_text(encoding="utf-8"))
        if any(item[key] != str(record.get(key) or "") for key in ("base_token", "table_id", "record_id", "sku")):
            return None
        def directory(value):
            parsed = ImageLocationParser().parse(value)
            return ntpath.normcase(ntpath.normpath(parsed.location if parsed.is_windows_path else str(value or "")))
        if directory(item["image_path"]) != directory(record.get("image_path")):
            return None
        source = Path(item["markdown_path"]).resolve()
        if (source.is_relative_to((_root() / "markdown").resolve()) and source.is_file()
                and hashlib.sha256(source.read_bytes()).hexdigest() == source.stem):
            return source.read_text(encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def copy_original_result(record, directory):
    source = find_original(record)
    if not source:
        return None
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / (hashlib.sha256(str(record["record_id"]).encode()).hexdigest()[:16] + source.suffix)
    shutil.copyfile(source, destination)
    return {"long_image_path": str(destination), "original_path": record.get("image_path", ""),
            "sku": record["sku"], "category": record.get("table_name") or record.get("分类") or "未分类",
            "source_detail_images": [], "detail_images": [], "candidates": [], "error": None,
            "image_source": "persistent_record_original"}
