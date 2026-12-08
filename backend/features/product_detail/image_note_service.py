"""裁切完成后，将图内唯一对应的完整参数计作字段的一次展示。"""

import hashlib
import logging
import re
import threading
import unicodedata
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

from features.shared.parameter_path import parse_parameter_path

NOTE_NAMES = frozenset({"备注", "注", "注释", "附注"})
_ocr_lock = threading.Lock()
_ocr_engine = None
_preview_ocr_lock = threading.Lock()
_preview_ocr = ThreadPoolExecutor(max_workers=1, thread_name_prefix="workbench-image-ocr")
_preview_lines = OrderedDict()
_preview_jobs = {}


def _normalized_note(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    # 只容忍排版和句读差异，保留小数点、正负号、单位及大小写。
    def punctuation(match):
        if (match.start() and match.end() < len(text)
                and text[match.start() - 1].isdigit() and text[match.end()].isdigit()):
            return match.group(0)
        return ""
    return re.sub(r"[\s,;!。]+", punctuation, text).rstrip(".")


def _label(text: str) -> str:
    return re.sub(r"[\s:：【】\[\]]+", "", text).casefold()


def field_blocks(lines, names: set[str]) -> list[dict]:
    blocks = []
    current, previous = None, None
    for line in sorted(lines, key=lambda item: (item.bbox[1], item.bbox[0])):
        inline = re.split(r"[:：]", line.text, maxsplit=1)
        name = _label(inline[0])
        start = len(inline) == 2 and name in names
        separated = previous is not None and (
            line.bbox[1] - previous.bbox[3] > 1.5 * max(1, previous.bbox[3] - previous.bbox[1])
            or len(inline) == 2
        )
        if start or separated:
            if current:
                blocks.append(current)
            current = None
        if start:
            current = {"name": name, "text": inline[1], "bbox": list(line.bbox), "confidence": line.confidence}
        elif current:
            current["text"] += "\n" + line.text
            current["bbox"][2] = max(current["bbox"][2], line.bbox[2])
            current["bbox"][3] = max(current["bbox"][3], line.bbox[3])
            current["confidence"] = min(current["confidence"], line.confidence)
        else:
            continue
        previous = line
    if current:
        blocks.append(current)
    return [block for block in blocks if block["text"].strip() and block["confidence"] >= 0.95]


@lru_cache(maxsize=128)
def _image_lines(path: str, digest: str) -> tuple:
    global _ocr_engine
    try:
        with _ocr_lock:
            if _ocr_engine is None:
                from components.pipeline_models import PaddleOcrEngine
                _ocr_engine = PaddleOcrEngine()
            lines = tuple(_ocr_engine.analyze(path).lines)
    except Exception:
        logging.getLogger(__name__).warning("图片参数OCR失败，保留参数文字：%s", path, exc_info=True)
        lines = ()
    _remember_preview_lines((path, digest), lines)
    return lines


def _image_key(path):
    source = Path(path)
    return str(source.resolve()), hashlib.sha256(source.read_bytes()).hexdigest()


def _load_preview_lines(key):
    try:
        _remember_preview_lines(key, _image_lines(*key))
    finally:
        with _preview_ocr_lock:
            _preview_jobs.pop(key, None)


def _remember_preview_lines(key, lines):
    with _preview_ocr_lock:
        _preview_lines[key] = lines
        _preview_lines.move_to_end(key)
        if len(_preview_lines) > 128:
            _preview_lines.popitem(last=False)


def warm_preview_ocr(values, attachments):
    if not any(value.strip() and not value.lstrip().startswith("{") for value in values.values()):
        return ()
    keys = dict.fromkeys(_image_key(path) for paths in attachments.values() for path in paths)
    with _preview_ocr_lock:
        jobs = []
        for key in keys:
            if key in _preview_lines:
                continue
            if key not in _preview_jobs:
                _preview_jobs[key] = _preview_ocr.submit(_load_preview_lines, key)
            jobs.append(_preview_jobs[key])
    return tuple(jobs)


def match_image_fields(values: dict[str, str], attachments: dict[str, list[str]],
                       aliases: dict[str, list[str]], *, cached_only: bool = False) -> dict[str, dict]:
    matches = {}
    names: dict[str, set[str]] = {}
    for field_path, value in values.items():
        if not value.strip() or value.lstrip().startswith("{"):
            continue
        for name in [parse_parameter_path(field_path)[-1], *aliases.get(field_path, [])]:
            names.setdefault(_label(name), set()).add(field_path)
    for anchor, paths in attachments.items():
        prefix = parse_parameter_path(anchor)
        if not names:
            continue
        for path in paths:
            key = _image_key(path)
            if cached_only:
                with _preview_ocr_lock:
                    lines = _preview_lines.get(key, ())
            else:
                lines = _image_lines(*key)
            blocks = field_blocks(lines, set(names))
            for block in blocks:
                targets = [target for target in names[block["name"]]
                           if _normalized_note(values[target]) == _normalized_note(block["text"])]
                scoped = [target for target in targets if parse_parameter_path(target)[:len(prefix)] == prefix]
                if len(targets) > 1 and len(scoped) == 1:
                    targets = scoped
                if len(targets) == 1:
                    target = targets[0]
                    matches.setdefault(target, {"field_path": target, "value": values[target], "image_path": path,
                        "image_sha256": key[1], "anchor_path": anchor, "recognized_name": block["name"],
                        "recognized_note": block["text"], "text_box": block["bbox"], "confidence": block["confidence"]})
    return matches


def cover_historical_fields(record: dict, attachments: dict[str, list[str]]) -> None:
    differences = record.get("field_differences") or []
    values = dict(record.get("values") or {})
    aliases = dict(record.get("image_field_aliases") or {})
    historical = set()
    for item in differences:
        if item["status"] == "image_covered":
            item["status"] = "pending"
            item.pop("image_evidence", None)
        if item["kind"] != "field" or item["status"] != "pending":
            continue
        samples = {sample["value"] for sample in item.get("samples", [])
                   if sample["sku"] == record["sku"] and sample.get("value", "").strip()}
        source = item["source_path"]
        if len(samples) != 1 or source in values:
            continue
        values[source] = next(iter(samples))
        historical.add(source)
        aliases[source] = [parse_parameter_path(item["previous_target"])[-1]] if item.get("previous_target") else []
    if not historical:
        return
    matches = match_image_fields(values, attachments, aliases)
    for item in differences:
        source = item["source_path"]
        if item["kind"] == "field" and item["status"] == "pending" and source in historical and source in matches:
            item.update(status="image_covered", image_evidence=matches[source])
