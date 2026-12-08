"""按参数层级从详情长图提取视觉附件。"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
from statistics import median
from dataclasses import asdict, dataclass, field, replace
from importlib.metadata import version
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageOps

from components.parameter_image_rules import ParameterImageRuleError, load_crop_titles, load_primary_title_bindings
from components.pipeline_models import OcrLine, PaddleOcrEngine
from config import settings
from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path
from .image_caption_service import BARE_DIMENSION, leading_dimension_captions, split_figure_captions
from .image_note_service import NOTE_NAMES, _normalized_note
from .image_path_rules import normalize_heading as _normalized


PILOT_SKUS = ("100007228308", "100006608044", "100007045339")
LAYOUT_WINDOW_HEIGHT = 3200
TITLE_HIERARCHY_VERSION = 3
EXTRACTION_VERSION = 22
LAYOUT_WINDOW_OVERLAP = 800
IMAGE_LAYOUT_LABELS = frozenset({"image", "header image", "footer image"})


@dataclass(frozen=True, slots=True)
class VisualCrop:
    field_path: str
    primary: str
    secondary: str
    source_path: str
    crop_path: str
    source_box: tuple[int, int, int, int]
    image_box_indexes: tuple[int, ...]
    score: float
    start_text: str
    stop_text: str
    mapping_status: str = "resolved"
    mapping_source: str = "field_path"
    mapping_candidates: tuple[str, ...] = ()
    anchor_path: str = ""
    captions: list[dict] = field(default_factory=list)
    figure: dict | None = None
    caption_box: tuple[int, int, int, int] | None = None
    caption_split_safe: bool = False
    device_box: tuple[int, int, int, int] | None = None
    device_crop: str = ""
    source_leading_image: bool = False
    free_width: bool = False


def attachment_field_path(primary: str, secondary: str = "") -> str:
    """附件字段没有参数名时，用二级标题补足稳定的三级路径。"""
    secondary = secondary.strip() or primary.strip()
    return serialize_parameter_path((primary, secondary, secondary))


def _primary_title_bindings(field_paths: Iterable[str]) -> dict[str, str]:
    available = {_normalized(parts[0]): parts[0] for path in field_paths
                 if (parts := parse_parameter_path(path))}
    bindings = {}
    for title, target in load_primary_title_bindings().items():
        norm = _normalized(title)
        if norm in bindings:
            raise ParameterImageRuleError(f"图片一级标题规范化后重复绑定：{title}")
        bindings[norm] = available.get(_normalized(target), "")
    return {title: target for title, target in bindings.items() if target}


def _bound_same_named_secondary(source_primary, source_secondary, target_primary, bindings):
    norm = _normalized(source_primary)
    if norm == _normalized(source_secondary) and target_primary and bindings.get(norm) == target_primary:
        return target_primary
    return ""


def _merge_title_fragments(lines: list[OcrLine], titles: set[str], *, max_gap=2) -> list[OcrLine]:
    """生成命中已有标题的边界候选，不改写原始 OCR 对象。"""
    prefixes = {title[:length] for title in titles for length in range(1, len(title))}
    consumed: set[int] = set()
    merged: list[OcrLine] = []
    for index, line in enumerate(lines):
        text = re.sub(r"^([【［\[].*?[】］\]])\s*[:：].*$", r"\1", line.text)
        norm = _normalized(text)
        if index not in consumed and norm in titles and text != line.text:
            consumed.add(index)
            merged.append(OcrLine(text, line.bbox, line.confidence))
            continue
        if index in consumed or not norm or norm in titles or norm not in prefixes:
            continue
        parts = [(index, line)]
        text = line.text
        box = line.bbox
        for other_index, other in sorted(enumerate(lines), key=lambda item: item[1].bbox[0]):
            if other_index in consumed or other_index == index or other.bbox[0] < box[2]:
                continue
            height = min(box[3] - box[1], other.bbox[3] - other.bbox[1])
            overlap = min(box[3], other.bbox[3]) - max(box[1], other.bbox[1])
            if height <= 0 or overlap < height / 2 or other.bbox[0] - box[2] > height * max_gap:
                continue
            text = re.sub(r"^([【［\[].*?[】］\]])\s*[:：].*$", r"\1", text + other.text)
            norm = _normalized(re.split(r'[:：]', text, maxsplit=1)[0])
            if norm not in titles and norm not in prefixes:
                break
            parts.append((other_index, other))
            box = (box[0], min(box[1], other.bbox[1]), other.bbox[2], max(box[3], other.bbox[3]))
            if norm in titles:
                consumed.update(item[0] for item in parts)
                merged.append(OcrLine(text, box, min(item[1].confidence for item in parts)))
                break
    return [line for index, line in enumerate(lines) if index not in consumed] + merged


def resolve_visual_anchor(title: str, field_paths: Iterable[str], mapping_records: Iterable[dict[str, str]], following_title: str = "", *, title_path: tuple[str, ...] = (), primary_bindings: dict[str, str] | None = None) -> str:
    """只用映射前后的一、二级标题归图；拆分时参考原字段顺序。"""
    field_paths = tuple(field_paths)
    mapping_records = tuple(mapping_records)
    paths = [parse_parameter_path(path) for path in field_paths]
    norm = _normalized(title)
    context = tuple(_normalized(part) for part in title_path)
    direct = {parts[:level + 1] for parts in paths for level, part in enumerate(parts[:2])
              if _normalized(part) == norm and (not context or tuple(map(_normalized, parts[:level + 1])) == context)}
    # 已知原路径时先查映射，避免同名标准标题截走原二级。
    if direct and not context:
        shortest = min(map(len, direct))
        candidates = {parts for parts in direct if len(parts) == shortest}
    else:
        candidates = set()
        ordered_matches: list[tuple[int, tuple[str, ...]]] = []
        for record in mapping_records:
            try:
                source = parse_parameter_path(record["source_path"])
                target = parse_parameter_path(record["target_path"])
            except (ValueError, KeyError):
                continue
            if target not in paths:
                continue
            for level, part in enumerate(source[:2]):
                if _normalized(part) == norm and (not context or tuple(map(_normalized, source[:level + 1])) == context):
                    candidates.add(target[:level + 1])
                    if "source_position" in record:
                        ordered_matches.append((int(record["source_position"]), target[:level + 1]))
        if not candidates:
            candidates = direct
        if not candidates and primary_bindings:
            if context == (norm,) and norm in primary_bindings:
                return serialize_parameter_path((primary_bindings[norm],))
            if context == (norm, norm) and norm in primary_bindings:
                parent = resolve_visual_anchor(title_path[0], field_paths, mapping_records,
                                               title_path=title_path[:1], primary_bindings=primary_bindings)
                primary = parse_parameter_path(parent)[0] if parent else ""
                if secondary := _bound_same_named_secondary(title_path[0], title, primary, primary_bindings):
                    return serialize_parameter_path((primary, secondary))
        # 人工归属推荐可参考原字段顺序。自动裁图只采用唯一的二级目标。
        if len(candidates) > 1 and ordered_matches:
            candidates = {min(ordered_matches, key=lambda item: item[0])[1]}
        if len(candidates) > 1 and all(len(parts) == 1 for parts in candidates) and following_title:
            following = resolve_visual_anchor(following_title, field_paths, mapping_records)
            if following:
                candidates &= {parse_parameter_path(following)[:1]}
    if len(candidates) > 1 and context:
        return ""
    if candidates:
        common_parts: list[str] = []
        for level in zip(*candidates):
            if len(set(level)) != 1:
                break
            common_parts.append(level[0])
        if common_parts:
            return serialize_parameter_path(common_parts)
    return ""


def _is_image_layout_box(item: dict[str, Any]) -> bool:
    label = re.sub(r"[_\s]+", " ", str(item.get("label") or "").casefold()).strip()
    return label in IMAGE_LAYOUT_LABELS


def _box(value: Iterable[float], width: int, height: int) -> tuple[int, int, int, int]:
    left, top, right, bottom = (round(float(item)) for item in value)
    return (
        max(0, min(left, width)),
        max(0, min(top, height)),
        max(0, min(right, width)),
        max(0, min(bottom, height)),
    )


def _horizontal_rule_span(row, required: int) -> tuple[int, int] | None:
    import numpy as np

    edges = np.flatnonzero(np.diff(row, prepend=False, append=False))
    for start, end in zip(edges[::2], edges[1::2]):
        if end - start >= required:
            return int(start), int(end)
    return None


def _horizontal_rule_y(image: Image.Image, top: int, bottom: int, *, reverse: bool = False) -> int | None:
    """返回区间内首段连续深色像素达到图片宽度 80% 的行。"""
    import numpy as np

    if bottom <= top:
        return None
    gray = cv2.cvtColor(np.asarray(image.crop((0, top, image.width, bottom))), cv2.COLOR_RGB2GRAY)
    dark = gray < 100
    required = max(1, round(image.width * 0.8))
    rows = range(len(dark) - 1, -1, -1) if reverse else range(len(dark))
    for relative_y in rows:
        if _horizontal_rule_span(dark[relative_y], required) is not None:
            return top + relative_y
    return None


def _overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _layout_windows(height: int) -> list[int]:
    if height <= LAYOUT_WINDOW_HEIGHT:
        return [0]
    starts = [0]
    while starts[-1] + LAYOUT_WINDOW_HEIGHT < height:
        starts.append(min(starts[-1] + LAYOUT_WINDOW_HEIGHT - LAYOUT_WINDOW_OVERLAP, height - LAYOUT_WINDOW_HEIGHT))
    return starts


def _dedupe_layout_boxes(boxes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """重叠分片的同类框保留高置信度结果。"""
    kept: list[dict[str, Any]] = []
    for box in sorted(boxes, key=lambda item: float(item.get("score") or 0), reverse=True):
        left, top, right, bottom = map(float, box["coordinate"])
        area = max(0, right - left) * max(0, bottom - top)
        duplicate = False
        for previous in kept:
            if box.get("label") != previous.get("label"):
                continue
            other_left, other_top, other_right, other_bottom = map(float, previous["coordinate"])
            intersection = max(0, min(right, other_right) - max(left, other_left)) * max(0, min(bottom, other_bottom) - max(top, other_top))
            other_area = max(0, other_right - other_left) * max(0, other_bottom - other_top)
            if intersection and intersection / (area + other_area - intersection) >= 0.5:
                duplicate = True
                break
        if not duplicate:
            kept.append(box)
    return sorted(kept, key=lambda item: (float(item["coordinate"][1]), float(item["coordinate"][0])))


def _boundary_mapping(
    candidates: set[tuple[str, str]],
    *,
    source_primary: str,
    source_secondary: str,
    mapping_source: str,
) -> dict[str, Any]:
    ordered = sorted(candidates, key=lambda item: (item[0].casefold(), item[1].casefold()))
    attachment_candidates = tuple(attachment_field_path(*item) for item in ordered)
    if len(ordered) == 1:
        primary, secondary = ordered[0]
        return {
            "primary": primary,
            "secondary": secondary,
            "mapping_status": "resolved",
            "mapping_source": mapping_source,
            "mapping_candidates": attachment_candidates,
        }
    return {
        "primary": "",
        "secondary": "",
        "mapping_status": "unresolved",
        "mapping_source": mapping_source,
        "mapping_candidates": attachment_candidates,
        "source_primary": source_primary,
        "source_secondary": source_secondary,
    }


def _parameter_body_boxes(lines: list[OcrLine], names: set[str]) -> set[tuple[int, int, int, int]]:
    candidates = []
    for line in lines:
        inline = re.split(r"[:：]", line.text, maxsplit=1)
        label = _normalized(inline[0])
        if (len(inline) == 2 and label in names
                and line.bbox[3] > line.bbox[1]):
            candidates.append(line)
    if len(candidates) < 3:
        return set()
    heights = [line.bbox[3] - line.bbox[1] for line in candidates]
    height = max(heights, key=lambda size: sum(0.8 * size <= other <= 1.25 * size for other in heights))
    candidates = [line for line in candidates if 0.8 * height <= line.bbox[3] - line.bbox[1] <= 1.25 * height]
    boxes = set()
    # shortcut: OCR框高近似字号，需三行同列且行距相近；少于三行的无标题正文需另行验证。
    for line in candidates:
        column = sorted((other for other in candidates
                         if abs(other.bbox[0] - line.bbox[0]) <= height and other.bbox[1] >= line.bbox[1]),
                        key=lambda other: other.bbox[1])[:3]
        if len(column) < 3:
            continue
        gaps = [column[i + 1].bbox[1] - column[i].bbox[1] for i in range(2)]
        if min(gaps) >= 0.8 * height and max(gaps) <= 3 * height and abs(gaps[0] - gaps[1]) <= 0.5 * height:
            boxes.update(tuple(other.bbox) for other in column)
    return boxes


def _inline_parameter_evidence(lines, values, mappings):
    """索引完整名称和值，保留原标题上下文及所有候选。"""
    labels = {}
    for path, value in values.items():
        parts = parse_parameter_path(path)
        if len(parts) == 3 and value.strip():
            labels.setdefault(_normalized(parts[2]), []).append((parts, path, _normalized_note(value)))
    for mapping in mappings:
        source = parse_parameter_path(mapping.get("source_path", ""))
        target = mapping.get("target_path", "")
        if len(source) == 3 and values.get(target, "").strip():
            labels.setdefault(_normalized(source[2]), []).append((source, target, _normalized_note(values[target])))

    exact, brand_labels = {}, []
    # 图注行可能与字段同名同值，孤立的备注和尺寸继续由图注识别。
    for line in lines:
        label, separator, value = line.text.translate(str.maketrans("：", ":")).partition(":")
        name = _normalized(label)
        if line.confidence < .95 or not separator or name in NOTE_NAMES or name == "尺寸":
            continue
        matches = [(source, target) for source, target, expected in labels.get(name, ())
                   if expected == _normalized_note(value)]
        if matches:
            exact[tuple(line.bbox)] = matches
        if name == "品牌" and name in labels:
            brand_labels.append(line)
    # 标志字体经常让 OCR 误读品牌值。相邻已确认字段证明这行属于正文；
    # 这种证据只用于停刀，不用于图片归属。
    brand_stops = set()
    for line in brand_labels:
        x, y, end_x, end = line.bbox
        height = end - y
        if any(y - height <= row[1] <= y + height * 3
               and (abs(row[0] - x) <= height or (row[0] >= end_x and abs(row[1] - y) <= height / 2))
               for row in exact if row != tuple(line.bbox)):
            brand_stops.add(tuple(line.bbox))
    return exact, brand_stops


def _side_by_side_crop(image, matches, rows, top, bottom):
    """只有图形和至少两行已核对正文横向分开时才缩窄自动截图。"""
    left = min(box[0] for box, _, _ in matches)
    right = max(box[2] for box, _, _ in matches)
    figure_top = min(box[1] for box, _, _ in matches)
    figure_bottom = max(box[3] for box, _, _ in matches)
    margin = max(8, round(image.width * .015))
    alongside = [row for row in rows if row[1] < figure_bottom and row[3] > figure_top]
    on_left = [row for row in alongside if row[2] + 2 * margin < left]
    on_right = [row for row in alongside if row[0] - 2 * margin > right]
    if len(on_left) >= 2 and len(on_left) == len(alongside):
        crop_left, crop_right = left - margin, min(image.width, right + margin)
    elif len(on_right) >= 2 and len(on_right) == len(alongside):
        crop_left, crop_right = max(0, left - margin), right + margin
    else:
        return None
    crop_top, crop_bottom = max(top, figure_top - margin), min(bottom, figure_bottom + margin)
    gray = np.asarray(image.crop((crop_left, crop_top, crop_right, crop_bottom)).convert("L"))
    # 边上仍有深色笔画时，保留原范围交给人工，避免切断尺寸线。
    if (gray[:, [0, -1]] < 150).any() or (gray[[0, -1], :] < 150).any():
        return None
    return crop_left, crop_top, crop_right, crop_bottom


def _visual_title_lines(image, lines, detections, field_paths, mappings):
    paths = [parse_parameter_path(path) for path in [*field_paths, *(m['source_path'] for m in mappings)]]
    titles = {_normalized(part) for path in paths for part in path[:2]}
    names = {_normalized(path[2]) for path in paths if len(path) == 3} - titles
    heights = [line.bbox[3] - line.bbox[1] for line in lines
               if re.search(r'[:：]', line.text) and line.bbox[3] > line.bbox[1]]
    body_height = median(heights) if heights else None
    boxes = [_box(item['coordinate'], image.width, image.height) for item in detections
             if item.get('label') in {'doc_title', 'paragraph_title', 'figure_title'}]
    result = []
    for line in _merge_title_fragments(lines, titles | set(_primary_title_bindings(field_paths))):
        norm = _normalized(line.text)
        if line.confidence < .95 or not norm or norm in names or re.search(r'[:：]', line.text):
            continue
        x1, y1, x2, y2 = line.bbox
        centered = abs((x1+x2)/2 - image.width/2) <= image.width*.15
        large = body_height is not None and y2-y1 >= body_height*1.5 and centered
        if norm in titles or (len(line.text.strip()) <= 30 and (large or any(_overlap(tuple(line.bbox), box) for box in boxes))):
            result.append(line)
    return result


def _table_ocr_rows(lines: list[OcrLine]) -> list[list[OcrLine]]:
    rows: list[list[OcrLine]] = []
    for line in sorted(lines, key=lambda item: (item.bbox[1] + item.bbox[3], item.bbox[0])):
        if line.confidence < 0.9:
            continue
        center = (line.bbox[1] + line.bbox[3]) / 2
        height = line.bbox[3] - line.bbox[1]
        if rows and abs(center - (rows[-1][0].bbox[1] + rows[-1][0].bbox[3]) / 2) <= min(height, rows[-1][0].bbox[3] - rows[-1][0].bbox[1]) / 2:
            rows[-1].append(line)
        else:
            rows.append([line])
    for row in rows:
        row.sort(key=lambda item: item.bbox[0])
    return rows


def _technical_table_start(lines, boxes, values, mappings, figure_bottom, bottom):
    """用技术参数表中的完整字段名和值确认正文起点。"""
    boxes = [box for box in boxes if figure_bottom <= box[1] < bottom]
    if not boxes:
        return None
    fields = {path: (_normalized(parts[-1]), _normalized_note(value)) for path, value in values.items()
              if len(parts := parse_parameter_path(path)) == 3 and parts[0] == "技术参数" and value.strip()}
    pairs = set(fields.values())
    for mapping in mappings:
        if target := fields.get(mapping.get("target_path", "")):
            source = parse_parameter_path(mapping.get("source_path", ""))
            if len(source) == 3:
                pairs.add((_normalized(source[-1]), target[1]))

    for row in _table_ocr_rows([line for line in lines if figure_bottom <= line.bbox[1] < bottom]):
        label, *value_lines = row
        if not value_lines or label.bbox[2] >= value_lines[0].bbox[0]:
            continue
        if (_normalized(label.text), _normalized_note(" ".join(line.text for line in value_lines))) not in pairs:
            continue
        if any(all(left <= (line.bbox[0] + line.bbox[2]) / 2 <= right
                   and top <= (line.bbox[1] + line.bbox[3]) / 2 <= end for line in row)
               for left, top, right, end in boxes):
            return min(line.bbox[1] for line in row), label.text
    return None


def _table_row_evidence(lines: list[OcrLine], values: dict[str, str]) -> list[dict[str, Any]]:
    """完整数据行作表格证据；不凭表头、单个数值或匹配失败决定图表类型。"""
    from features.product_detail.table_value import parse_table_value

    candidates: dict[tuple[str, ...], list[tuple[str, int]]] = {}
    for path, value in values.items():
        table = parse_table_value(value, field_path=path)
        for index, row in enumerate(table.rows[1:] if table else (), 1):
            cells = [re.sub(r"\s+", "", cell.text) for cell in row if cell.text.strip()]
            if len(cells) >= 2 and len(set(cells)) >= 2:
                candidates.setdefault(tuple(cells), []).append((path, index))
    evidence = []
    for row in _table_ocr_rows(lines):
        text = tuple(re.sub(r"\s+", "", line.text) for line in row)
        for path, index in candidates.get(text, ()):
            evidence.append({"field_path": path, "row_index": index,
                "coordinate": [min(line.bbox[0] for line in row), min(line.bbox[1] for line in row),
                               max(line.bbox[2] for line in row), max(line.bbox[3] for line in row)],
                "text": " | ".join(line.text for line in row)})
    return evidence


def _verify_table_images(image, detections, table_rows):
    """将包含完整数据行且有网格线的图片框归回表格。"""
    import numpy as np

    verified = []
    for item in detections:
        if not _is_image_layout_box(item):
            verified.append(item)
            continue
        left, top, right, bottom = box = _box(item["coordinate"], image.width, image.height)
        matched = any(left <= row_left and top <= row_top and row_right <= right and row_bottom <= bottom
                      and len(row["text"].split(" | ")) >= 3
                      for row in table_rows
                      for row_left, row_top, row_right, row_bottom in [row["coordinate"]])
        if matched and right > left and bottom > top:
            ink = np.asarray(image.crop(box).convert("L")) < 150
            horizontal = np.count_nonzero(np.diff(ink.mean(axis=1) >= .85, prepend=False, append=False)) // 2
            vertical = np.count_nonzero(np.diff(ink.mean(axis=0) >= .8, prepend=False, append=False)) // 2
            if horizontal >= 2 and vertical >= 3:
                item = {**item, "label": "table", "detection_source": "verified_table_grid"}
        verified.append(item)
    return verified


def _is_blue_heading(image: Image.Image, line: OcrLine) -> bool:
    import numpy as np
    pixels = np.asarray(image.crop(_box(line.bbox, image.width, image.height))).astype(int)
    ink = pixels.min(axis=2) < 180
    blue = (pixels[:, :, 2] > pixels[:, :, 0] + 35) & (pixels[:, :, 1] > pixels[:, :, 0] + 15)
    return bool(ink.sum() >= 8 and blue.sum() >= ink.sum() * 0.5)


def _is_primary_heading(image: Image.Image, line: OcrLine, detections, *, body_height=None) -> bool:
    x1, y1, x2, y2 = line.bbox
    if (line.confidence < .95 or re.search(r"[:：]", line.text)
            or abs((x1 + x2) / 2 - image.width / 2) > image.width * .15
            or _is_blue_heading(image, line)):
        return False
    if body_height and y2 - y1 >= body_height * 1.5:
        return True
    area = max(1, (x2 - x1) * (y2 - y1))
    for item in detections:
        if item.get("label") not in {"doc_title", "paragraph_title"}:
            continue
        a, b, c, d = item["coordinate"]
        overlap = max(0, min(x2, c) - max(x1, a)) * max(0, min(y2, d) - max(y1, b))
        if overlap >= .7 * area:
            return True
    return False


def _bound_primary_lines(image, lines, detections, bindings):
    heights = [line.bbox[3] - line.bbox[1] for line in lines
               if re.search(r"[:：]", line.text) and line.bbox[3] > line.bbox[1]]
    body_height = median(heights) if heights else None
    return {tuple(line.bbox) for line in lines if _normalized(line.text) in bindings
            and _is_primary_heading(image, line, detections, body_height=body_height)}


def _trim_box_below_primary(image, box, primary_lines):
    """Separate a known heading from a device when the model put both in one box."""
    import numpy as np

    left, top, right, bottom = box
    width = right - left
    margin = min(left, image.width - right, 12)
    if margin < 8:
        return box
    headings = [line for line in primary_lines
                if left <= line[0] < line[2] <= right
                and abs(line[1] - top) <= (line[3] - line[1]) / 2
                and top < line[3] < bottom - (line[3] - line[1])]
    if len(headings) != 1:
        return box
    heading_bottom = headings[0][3]
    pixels = np.asarray(image.crop((left - margin, heading_bottom, right + margin, bottom)), dtype=np.int16)
    sides = np.concatenate((pixels[:, :margin], pixels[:, -margin:]), axis=1)
    background = np.median(sides, axis=1)
    difference = np.abs(pixels[:, margin:-margin] - background[:, None, :]).max(axis=2)
    ink = (difference >= 16).sum(axis=1)
    # Require a blank strip followed by a continuous device edge before moving the top.
    if len(ink) < 6 or any(ink[:3] > max(3, width * .01)):
        return box
    solid = ink >= max(12, width * .08)
    starts = np.flatnonzero(solid[:-2] & solid[1:-1] & solid[2:])
    return (left, heading_bottom + int(starts[0]), right, bottom) if starts.size else box


def _heading_above_image(image: Image.Image, line: OcrLine, boxes: Iterable[tuple[int, int, int, int]], peers: Iterable[OcrLine] = ()) -> bool:
    """仅放行图片上沿的独立蓝色标题，设备内部标签仍受图片保护。"""
    x1, y1, x2, y2 = line.bbox
    # 同行但在框侧面的图注也继续核验，不能因横向无交集直接放行为标题。
    overlapping = [box for box in boxes if y1 < box[3] and y2 > box[1]]
    if not overlapping:
        return True
    height = max(1, line.bbox[3] - line.bbox[1])
    area = max(1, (x2 - x1) * (y2 - y1))
    # 文本框至少80%落入图片框才作为图内文字；少量重叠仍核验独立标题。
    if line.confidence < 0.95:
        return False
    for box in overlapping:
        covered = max(0, min(x2, box[2]) - max(x1, box[0])) * (min(y2, box[3]) - max(y1, box[1]))
        if covered >= area * .8 or box[3] - y2 < height:
            return False
    return _is_blue_heading(image, line) and any(
        peer.confidence >= 0.95 and abs(peer.bbox[0] - line.bbox[0]) <= height
        and 0.8 * height <= peer.bbox[3] - peer.bbox[1] <= 1.25 * height and _is_blue_heading(image, peer)
        for peer in peers
    )


def _verify_nested_images(image, detections, lines, field_paths, mapping_records):
    """包含小图且扩出部分已证实为文字的大框，不再保护正文或阻挡标题。"""
    import numpy as np

    titles, names = set(), set()
    for path in [*field_paths, *(r.get(key, "") for r in mapping_records for key in ("source_path", "target_path"))]:
        try:
            parts = parse_parameter_path(path)
        except ValueError:
            continue
        titles.update(_normalized(part) for part in parts[:2])
        if len(parts) == 3:
            names.add(_normalized(parts[2]))
    figures = [(i, _box(item["coordinate"], image.width, image.height))
               for i, item in enumerate(detections) if _is_image_layout_box(item)]
    result = [dict(item) for item in detections]
    for index, outer in figures:
        outer_area = max(1, (outer[2] - outer[0]) * (outer[3] - outer[1]))
        for child_index, child in figures:
            child_area = max(1, (child[2] - child[0]) * (child[3] - child[1]))
            intersection = max(0, min(outer[2], child[2]) - max(outer[0], child[0])) * max(0, min(outer[3], child[3]) - max(outer[1], child[1]))
            if (index == child_index or outer_area < 1.8 * child_area or intersection < .95 * child_area
                    or child[2] - child[0] < .75 * (outer[2] - outer[0])):
                continue
            # 上沿只容许一行标题/图注的差距；不丢弃小图上方的其他图形。
            heights = [line.bbox[3] - line.bbox[1] for line in lines if line.confidence >= .95]
            margin = max(8, sorted(heights)[len(heights) // 2] if heights else 8)
            if child[1] - outer[1] > 2 * margin or outer[3] - child[3] < 2 * margin:
                continue
            extra = [line for line in lines if line.confidence >= .95
                     and line.bbox[1] >= child[3] and line.bbox[3] <= outer[3]
                     and line.bbox[0] >= outer[0] - margin and line.bbox[2] <= outer[2] + margin]
            headings = [line for line in extra if _normalized(line.text) in titles and _is_blue_heading(image, line)]
            body = _parameter_body_boxes(extra, names)
            if not headings and len(body) < 3:
                continue
            # 擦除可靠OCR文字与横分隔线，剩余明显图形说明大框仍可能是组合图。
            mask = (np.asarray(image.convert("L")) < 200).astype("uint8")
            mask[:outer[1]] = 0
            mask[outer[3]:] = 0
            mask[:, :outer[0]] = 0
            mask[:, outer[2]:] = 0
            mask[max(0, child[1] - 2):child[3] + 2, max(0, child[0] - 2):child[2] + 2] = 0
            for line in lines:
                if line.confidence >= .9:
                    x1, y1, x2, y2 = _box(line.bbox, image.width, image.height)
                    mask[max(0, y1 - 4):y2 + 4, max(0, x1 - 4):x2 + 4] = 0
            rules = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((1, max(20, round(image.width * .5))), dtype="uint8"))
            mask[rules != 0] = 0
            count, _, stats, _ = cv2.connectedComponentsWithStats(mask)
            if any(w >= 12 and h >= 10 and area >= max(100, child_area * .001)
                   for _, _, w, h, area in stats[1:count]):
                continue
            result[index].update(label="text_region", original_label=detections[index]["label"],
                nested_image_verification={"status": "prefer_inner_image", "inner_coordinate": list(child),
                    "evidence": [line.text for line in headings] or [line.text for line in extra if tuple(line.bbox) in body]})
            break
    return result


def _isolated_configured_heading(pixels, box):
    """用文字框上下的独立留白定位标题边界，背景不限定颜色。"""
    left, top, right, bottom = box
    padding = max(8, (bottom - top) // 2)
    start, end = max(0, top - padding), min(len(pixels), bottom + padding)
    side = max(1, round(pixels.shape[1] * .02))
    quiet = _foreground_mask(pixels[start:end].astype(np.int16), side).mean(axis=1) <= .03
    before, after = quiet[:top - start], quiet[bottom - start:]
    above = np.flatnonzero(before[:-1] & before[1:])
    below = np.flatnonzero(after[:-1] & after[1:])
    if above.size and below.size:
        return left, start + int(above[-1]) + 2, right, bottom + int(below[0])
    return None


def _secondary_heading_crop_top(image, heading, limit):
    """在标题色带之后首次恢复正文底色的行起刀。"""
    left, heading_top, right, top = heading
    height = top - heading_top
    start, end = max(0, heading_top - 2 * height), min(limit, top + 2 * height)
    if start == heading_top or end - top < 3:
        return top
    pixels = np.asarray(image.crop((0, start, image.width, end)), dtype=np.int16)
    offset = top - start
    colors = np.median(pixels, axis=1).astype(np.int16)
    flat = (np.abs(pixels - colors[:, None, :]).max(axis=2) <= 3).mean(axis=1) >= .98
    above = heading_top - start
    bleed = max(2, height // 2)
    text_left, text_right = max(0, left - bleed), right + bleed
    edges = np.concatenate((pixels[offset, :text_left], pixels[offset, text_right:]))
    for row in range(offset + 1, len(pixels) - 2):
        background = colors[row]
        same_color = np.abs(colors - background).max(axis=1) <= 3
        background_rows = flat & same_color
        if background_rows[row - 1] or not background_rows[row:row + 3].all():
            continue
        before = background_rows[:above]
        if not (before[:-2] & before[1:-1] & before[2:]).any():
            continue
        # 色带紧贴标题，并覆盖足够宽的范围。遇到图形或图注像素时保留原裁切起点。
        leading = pixels[offset:row]
        distance = np.abs(leading - background).max(axis=2)
        band_pixels = edges[np.abs(edges - background).max(axis=1) >= 6]
        if len(band_pixels) < image.width * .12:
            continue
        band = np.median(band_pixels, axis=0)
        on_band = np.abs(leading - band).max(axis=2) <= 3
        quiet = (distance <= 3) | on_band
        # OCR 的标题框下沿可能少圈几行笔画，容许标题文字所在位置的余墨。
        quiet[:bleed, text_left:text_right] = True
        outside_text = on_band[:, :text_left].sum(axis=1) + on_band[:, text_right:].sum(axis=1)
        if (on_band[0].mean() >= .25 and outside_text[[0, -1]].min() >= image.width * .12
                and quiet.mean(axis=1).min() >= .95):
            return start + row
    return top


def _configured_boundaries(image, lines, image_boxes, title_boxes, source_paths, rules):
    if not rules:
        return {}
    standalone, qualified = {}, {}
    primary_titles = {path[0] for path in source_paths}
    secondary_titles = {path[:2] for path in source_paths if len(path) > 1}
    for rule in rules:
        source = parse_parameter_path(rule['source'])
        key = tuple(map(_normalized, source))
        if len(key) == 1:
            standalone.setdefault(key[0], rule)
        else:
            qualified.setdefault(key, rule)
            primary_titles.add(key[0])
            secondary_titles.add(key[:2])
    labels = set(standalone) | primary_titles | {path[-1] for path in secondary_titles | set(qualified)}
    result = {}
    primary = secondary = ""
    pixels = np.asarray(image)
    for line in sorted(lines, key=lambda item: (item.bbox[1], item.bbox[0])):
        title = _normalized(line.text)
        if title not in labels or line.confidence < .95 or re.search(r"[:：]", line.text):
            continue
        box = _box(line.bbox, image.width, image.height)
        if any(other is not line and other.confidence >= .9
               and min(box[3], other.bbox[3]) - max(box[1], other.bbox[1]) >= (box[3] - box[1]) / 2
               and (_normalized(other.text) != title or not _overlap(box, tuple(other.bbox))) for other in lines):
            continue
        isolated_box = _isolated_configured_heading(pixels, box)
        inside_image = any(figure[1] < box[3] and box[1] < figure[3] for figure, _, _ in image_boxes)
        if not isolated_box and (inside_image or not any(_overlap(box, heading) for heading in title_boxes)):
            continue
        matches = [rule for rule in (qualified.get((primary, secondary, title)), qualified.get((primary, title)),
                                    standalone.get(title)) if rule]
        rule = next((rule for rule in matches if rule.get("scope") != "global"), matches[0] if matches else None)
        if rule:
            target = parse_parameter_path(rule['target'])
            source = parse_parameter_path(rule['source'])
            result[tuple(line.bbox)] = {
                "kind": "start", "text": line.text, "box": isolated_box or box,
                "primary": target[0], "secondary": target[1] if len(target) > 1 else target[0],
                "source_primary": source[0] if rule['kind'] != 'secondary' else primary,
                "source_secondary": source[1] if len(source) > 1 else source[0],
                "parameter_scope": (primary, title) if rule["kind"] == "secondary" else source[:2],
                "title_path": source, "anchor_path": rule['target'], "mapping_candidates": (rule['target'],),
                "is_secondary_heading": rule["kind"] in {"secondary", "section"},
                "mapping_status": "resolved",
                "mapping_source": "global_image_rule" if rule.get("scope") == "global" else "minor_image_rule",
            }
        if (primary, title) in secondary_titles:
            secondary = title
        elif title in primary_titles or (rule and rule['kind'] == 'primary'):
            primary, secondary = title, ""
        elif rule and rule['kind'] == 'secondary':
            secondary = title
    return result


def _split_configured_image_boxes(image_boxes, boundaries):
    for box, score, index in image_boxes:
        left, start, right, end = box
        for heading in sorted(boundaries.values(), key=lambda item: item['box'][1]):
            _, top, _, bottom = heading['box']
            if start < bottom and top < end:
                if top - start >= bottom - top:
                    yield (left, start, right, top), score, index
                start = bottom
        if start < end:
            yield (left, start, right, end), score, index


def build_visual_crops(
    image_path: str | Path,
    field_paths: Iterable[str],
    detections: list[dict[str, Any]],
    ocr_lines: list[OcrLine],
    output_dir: str | Path,
    mapping_records: Iterable[dict[str, str]] = (),
    *, field_values: dict[str, str] | None = None, detach_captions: bool = False,
    uncovered_images: list[dict[str, Any]] | None = None,
    image_rules: Iterable[dict[str, str]] = (),
) -> list[VisualCrop]:
    """使用测试规则把模型图片框归属到飞书参数层级并裁出完整区间。"""
    source = Path(image_path)
    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    image = Image.open(source).convert("RGB")
    field_paths = list(field_paths)
    image_rules = tuple(image_rules)
    parsed = [parse_parameter_path(path) for path in field_paths]
    parsed = [parts for parts in parsed if len(parts) == 3]
    mapping_records = list(mapping_records)
    primaries = {parts[0] for parts in parsed}
    secondary_to_primary: dict[str, set[str]] = {}
    parameter_names = {parts[2] for parts in parsed}
    for primary, secondary, _name in parsed:
        secondary_to_primary.setdefault(secondary, set()).add(primary)

    source_primary_targets: dict[str, set[tuple[str, str]]] = {}
    source_secondary_targets: dict[tuple[str, str], set[tuple[str, str]]] = {}
    source_primary_names: dict[str, str] = {}
    source_secondary_names: dict[tuple[str, str], str] = {}
    mapped_title_targets: dict[str, set[tuple[str, str]]] = {}
    for record in mapping_records:
        try:
            source_parts = parse_parameter_path(record.get("source_path", ""))
            target_parts = parse_parameter_path(record.get("target_path", ""))
        except ValueError:
            continue
        if len(source_parts) != 3 or len(target_parts) != 3:
            continue
        source_primary, source_secondary, source_name = source_parts
        target_primary, target_secondary, target_name = target_parts
        parameter_names.update((source_name, target_name))
        primary_norm = _normalized(source_primary)
        secondary_norm = _normalized(source_secondary)
        target_pair = (target_primary, target_secondary)
        for title in (*source_parts[:2], *target_parts[:2]):
            title_norm = _normalized(title)
            if title_norm:
                mapped_title_targets.setdefault(title_norm, set()).add(target_pair)
        source_primary_names.setdefault(primary_norm, source_primary)
        source_secondary_names.setdefault((primary_norm, secondary_norm), source_secondary)
        source_primary_targets.setdefault(primary_norm, set()).add(target_pair)
        source_secondary_targets.setdefault((primary_norm, secondary_norm), set()).add(target_pair)

    primary_by_norm = {_normalized(value): value for value in primaries}
    secondary_by_norm = {_normalized(value): value for value in secondary_to_primary}
    parameter_norms = {_normalized(value) for value in parameter_names}
    hierarchy_norms = set(primary_by_norm) | set(secondary_by_norm) | set(source_primary_targets)
    hierarchy_norms.update(key[1] for key in source_secondary_targets)
    detections = _verify_nested_images(image, detections, ocr_lines, field_paths, mapping_records)
    image_boxes = [
        (_box(item.get("coordinate", (0, 0, 0, 0)), image.width, image.height), float(item.get("score") or 0), index)
        for index, item in enumerate(detections)
        if _is_image_layout_box(item)
    ]
    title_boxes = [
        _box(item.get("coordinate", (0, 0, 0, 0)), image.width, image.height)
        for item in detections
        if str(item.get("label") or "").lower() in {"doc_title", "paragraph_title", "figure_title"}
    ]

    primary_bindings = _primary_title_bindings(field_paths)
    original_lines = ocr_lines
    crop_titles = {_normalized(title) for title in load_crop_titles()}
    configured_titles = {_normalized(part) for rule in image_rules for part in parse_parameter_path(rule['source'])}
    ocr_lines = _merge_title_fragments(ocr_lines, hierarchy_norms | parameter_norms | set(primary_bindings) | configured_titles | crop_titles, max_gap=4)
    bound_primary_lines = _bound_primary_lines(image, ocr_lines, detections, primary_bindings)
    image_boxes = [(_trim_box_below_primary(image, box, bound_primary_lines), score, index)
                   for box, score, index in image_boxes]
    source_paths = [tuple(map(_normalized, path)) for path in parsed]
    source_paths.extend(source_secondary_targets)
    source_paths.extend((name,) for name in primary_bindings)
    configured = _configured_boundaries(image, ocr_lines, image_boxes, title_boxes, source_paths, image_rules)
    if configured:
        image_boxes = list(_split_configured_image_boxes(image_boxes, configured))
    heading_peers = [line for line in ocr_lines if _normalized(line.text) in hierarchy_norms
                     and not any(line.bbox[1] < box[3] and line.bbox[3] > box[1] for box, _, _ in image_boxes)]
    body_boxes = _parameter_body_boxes(
        [line for line in ocr_lines if not any(line.bbox[1] < box[3] and line.bbox[3] > box[1]
                                              for box, _score, _index in image_boxes)],
        parameter_norms | set(mapped_title_targets),
    )
    exact_rows, brand_stops = _inline_parameter_evidence(ocr_lines, field_values or {}, mapping_records)
    from features.product_detail.source_structure_service import image_only_headings
    image_titles = {tuple(line.bbox): (source, anchor) for line, source, anchor in
                    image_only_headings(image, ocr_lines, detections, mapping_records, field_values or {}, field_paths)}
    boundaries: list[dict[str, Any]] = []
    current_primary = ""
    current_source_primary_norm = ""

    def title_boundary(line, bbox, source_primary, source_secondary=None):
        norm = _normalized(source_primary)
        mapped_parents = {primary_by_norm[_normalized(target)] for target, _ in source_primary_targets.get(norm, ())
                          if _normalized(target) in primary_by_norm}
        primary = (primary_by_norm.get(norm) or primary_bindings.get(norm)
                   or (next(iter(mapped_parents)) if len(mapped_parents) == 1 else ""))
        secondary = (_bound_same_named_secondary(source_primary, source_secondary, primary, primary_bindings)
                     or source_secondary) if source_secondary else None
        source_secondary_norm = _normalized(source_secondary)
        section_targets = source_secondary_targets.get((norm, source_secondary_norm), ())
        # 保留原图同名的一二级层次。普通二级整组对应一个现有标准二级时，图片随该组归位。
        if source_secondary_norm != norm and len(section_targets) == 1:
            target_primary, target_secondary = next(iter(section_targets))
            if target_primary in secondary_to_primary.get(target_secondary, ()):
                primary, secondary = target_primary, target_secondary
        candidates = tuple(serialize_parameter_path((parent, secondary) if secondary else (parent,))
                           for parent in ([primary] if primary else sorted(mapped_parents)))
        anchor = candidates[0] if primary else ""
        return {"kind": "start", "text": line.text, "box": bbox,
                "primary": primary, "secondary": secondary or primary,
                "title_path": (source_primary, source_secondary) if source_secondary else (source_primary,),
                "source_primary": source_primary, "source_secondary": source_secondary or source_primary,
                "mapping_status": "resolved" if anchor else "unresolved", "mapping_source": "nearest_heading",
                "mapping_candidates": candidates, "anchor_path": anchor}

    for line in sorted(ocr_lines, key=lambda item: (item.bbox[1], item.bbox[0])):
        norm = _normalized(line.text)
        bbox = _box(line.bbox, image.width, image.height)
        if tuple(line.bbox) in configured:
            boundary = configured[tuple(line.bbox)]
            if not boundary["parameter_scope"][0] and current_source_primary_norm:
                boundary["parameter_scope"] = (current_source_primary_norm, norm)
            if len(boundary["parameter_scope"]) == 1:
                current_source_primary_norm = norm
                current_primary = boundary["primary"]
            boundaries.append(boundary)
            continue
        if tuple(line.bbox) in image_titles:
            source_title, _ = image_titles[tuple(line.bbox)]
            boundaries.append(title_boundary(line, bbox, *source_title))
            continue
        # 先识别上沿的独立标题，再过滤设备内部文字；参数名不能借此穿过图片。
        if (any(bbox[1] < box[3] and bbox[3] > box[1] for box, _score, _index in image_boxes)
                and (norm not in hierarchy_norms or not _heading_above_image(image, line, (box for box, _, _ in image_boxes), heading_peers))):
            continue
        if tuple(line.bbox) in body_boxes or tuple(line.bbox) in exact_rows or tuple(line.bbox) in brand_stops:
            matches = exact_rows.get(tuple(line.bbox), ())
            heading = next((item for item in reversed(boundaries) if item["kind"] == "start"), None)
            scope = tuple(map(_normalized, (heading or {}).get("parameter_scope") or
                              (heading or {}).get("title_path", ())))
            parent = (heading or {}).get("primary")
            candidates = tuple(sorted({target for source, target in matches if scope and parent and (
                tuple(map(_normalized, source[:len(scope)])) == scope
                or tuple(map(_normalized, parse_parameter_path(target)[:len(scope)])) == scope)}))
            boundaries.append({"kind": "stop", "text": line.text, "box": bbox, "parameter_candidates": candidates})
            continue
        source_secondary_key = (current_source_primary_norm, norm)
        is_bound_primary = tuple(line.bbox) in bound_primary_lines
        if current_source_primary_norm and source_secondary_key in source_secondary_targets and not is_bound_primary:
            secondary = source_secondary_names[source_secondary_key]
            boundary = title_boundary(line, bbox, source_primary_names[current_source_primary_norm], secondary)
            current_primary = boundary["primary"]
            boundaries.append(boundary)
            continue
        if norm in source_primary_targets:
            current_source_primary_norm = norm
            boundary = title_boundary(line, bbox, source_primary_names[norm])
            current_primary = boundary["primary"]
            boundaries.append(boundary)
            continue
        if norm in primary_by_norm:
            current_primary = primary_by_norm[norm]
            current_source_primary_norm = norm
            boundaries.append({
                "kind": "start", "primary": current_primary, "secondary": current_primary,
                "title_path": (current_primary,),
                "source_primary": current_primary, "source_secondary": current_primary,
                "mapping_status": "resolved", "mapping_source": "field_path",
                "mapping_candidates": (attachment_field_path(current_primary),),
                "text": line.text, "box": bbox,
            })
            continue
        if is_bound_primary:
            current_primary = primary_bindings[norm]
            current_source_primary_norm = norm
            boundaries.append({
                "kind": "start", "text": line.text, "box": bbox,
                "primary": current_primary, "secondary": current_primary,
                "title_path": (line.text,), "source_primary": line.text,
                "source_secondary": line.text, "anchor_path": current_primary,
                "mapping_status": "resolved", "mapping_source": "primary_title_bind",
                "mapping_candidates": (current_primary,),
            })
            continue
        if norm in secondary_by_norm:
            secondary = secondary_by_norm[norm]
            owners = secondary_to_primary[secondary]
            primary = current_primary if current_primary in owners else next(iter(owners)) if len(owners) == 1 else ""
            if primary:
                current_primary = primary
                boundaries.append({
                    "kind": "start", "primary": primary, "secondary": secondary,
                    "title_path": (primary, secondary),
                    "source_primary": primary, "source_secondary": secondary,
                    "mapping_status": "resolved", "mapping_source": "field_path",
                    "mapping_candidates": (attachment_field_path(primary, secondary),),
                    "text": line.text, "box": bbox,
                })
            continue
        if norm in mapped_title_targets:
            # 缺少完整原路径时先确定父级，再用该原路径确认图片归属。
            if current_primary:
                boundaries.append(title_boundary(line, bbox, current_primary, line.text))
            else:
                parents = {source_primary_names[parent] for parent, secondary in source_secondary_names
                           if secondary == norm}
                if len(parents) == 1:
                    boundaries.append(title_boundary(line, bbox, next(iter(parents)), line.text))
            continue
        if norm in parameter_norms:
            # 单独参数名不作图题或停刀点；保留原OCR有冒号的正文标签边界。
            if any(re.search(r"[:：]", original.text) and _overlap(bbox, tuple(original.bbox))
                   for original in original_lines):
                boundaries.append({"kind": "stop", "text": line.text, "box": bbox})
            continue
        if norm in crop_titles and line.confidence >= .95 and not re.search(r'[:：]', line.text):
            boundaries.append({"kind": "stop", "text": line.text, "box": bbox})
            continue
        # 原图有视觉标题但飞书没有对应字段时，仍归到当前一级的同名占位路径。
        if current_primary and any(_overlap(bbox, _box(item.get("coordinate", (0, 0, 0, 0)), image.width, image.height))
                                   for item in detections if item.get("label") in {"doc_title", "paragraph_title"}):
            if boundaries and boundaries[-1]["kind"] == "start" and (
                    current_primary == "技术参数" or (
                        boundaries[-1].get("mapping_source") == "nearest_heading"
                        and len(boundaries[-1].get("title_path", ())) == 1)):
                parent = boundaries[-1]
                anchor = parent.get("anchor_path") or parent.get("primary", "")
                if anchor == current_primary:
                    continue
            if (current_primary == "技术参数" and current_source_primary_norm in source_primary_targets
                    and _normalized(current_primary) != current_source_primary_norm):
                # 已识别的分段图题沿用原二级，避免与标准一级的设备图争用同一位置。
                boundaries.append(title_boundary(line, bbox, source_primary_names[current_source_primary_norm], line.text))
                continue
            boundaries.append({
                "kind": "start", "primary": current_primary, "secondary": current_primary,
                "source_primary": current_primary, "source_secondary": line.text,
                "mapping_status": "resolved", "mapping_source": "visual_placeholder",
                "mapping_candidates": (attachment_field_path(current_primary),),
                "text": line.text, "box": bbox,
            })

    boundaries.sort(key=lambda item: (item["box"][1], item["box"][0]))
    for index, boundary in enumerate(boundaries):
        if boundary["kind"] != "start" or not boundary.get(
                "is_secondary_heading", len(boundary.get("title_path", ())) == 2):
            continue
        left, top, right, bottom = boundary["box"]
        limit = boundaries[index + 1]["box"][1] if index + 1 < len(boundaries) else image.height
        boundary["box"] = (left, top, right, _secondary_heading_crop_top(image, boundary["box"], limit))
    # 已确认的标题即使只有下半截进入模型框，图片归属也从标题下方判断。
    image_boxes = [((box[0], max([box[1], *(b["box"][3] for b in boundaries
                    if b["kind"] == "start" and b["box"][1] < box[3] and b["box"][3] > box[1])]), box[2], box[3]), score, index)
                   for box, score, index in image_boxes]
    table_rows = _table_row_evidence(ocr_lines, field_values or {})
    table_boxes = []
    table_spans = []
    for item in detections:
        if str(item.get("label") or "").lower() != "table":
            continue
        box = _box(item["coordinate"], image.width, image.height)
        table_boxes.append(box)
        rows = [row for row in table_rows if _overlap(box, tuple(row["coordinate"]))]
        if rows:
            # 混合大框只保护确认的数据行，不把其中其他图片一并排除。
            first_row = min(row["coordinate"][1] for row in rows)
            last_row = max(row["coordinate"][3] for row in rows)
            mixed = any(_overlap(box, figure) and (figure[3] <= first_row or figure[1] >= last_row)
                        for figure, _, _ in image_boxes)
            if mixed:
                for path in {row["field_path"] for row in rows}:
                    matched = [row for row in rows if row["field_path"] == path]
                    table_spans.append((min(row["coordinate"][1] for row in matched), max(row["coordinate"][3] for row in matched)))
            else:
                table_spans.append((box[1], box[3]))
    protected = []
    for top, bottom in sorted(table_spans):
        if protected and top <= protected[-1][1]:
            protected[-1] = (protected[-1][0], max(bottom, protected[-1][1]))
        else:
            protected.append((top, bottom))
    split_images = []
    for box, score, index in image_boxes:
        pieces = [box]
        for top, bottom in protected:
            remaining = []
            for left, start, right, end in pieces:
                if start < bottom and end > top:
                    if start < top:
                        remaining.append((left, start, right, top))
                    if end > bottom:
                        remaining.append((left, bottom, right, end))
                else:
                    remaining.append((left, start, right, end))
            pieces = remaining
        split_images.extend((piece, score, index) for piece in pieces)
    image_boxes = split_images
    for top, bottom in protected:
        preceding = [b for b in boundaries if b["box"][3] <= top]
        boundaries.append({"kind": "stop", "text": "已核验表格", "box": (0, top, image.width, top)})
        if preceding and preceding[-1]["kind"] == "start":
            boundaries.append({**preceding[-1], "box": (0, bottom, image.width, bottom)})
        boundaries.sort(key=lambda item: (item["box"][1], item["box"][0]))
    crops: list[VisualCrop] = []
    images_by_boundary: dict[int, list[tuple[tuple[int, int, int, int], float, int]]] = {}
    lateral_crops = {}
    parameter_boundaries = {}
    for image_item in image_boxes:
        image_top = image_item[0][1]
        preceding = [
            (index, boundary)
            for index, boundary in enumerate(boundaries)
            if boundary["box"][3] <= image_top
        ]
        if not preceding:
            continue
        boundary_index, boundary = preceding[-1]
        heading = next(((index, item) for index, item in reversed(preceding) if item["kind"] == "start"), None)
        if heading and heading[1]["primary"]:
            title_index, title = heading
            next_title = next((item for item in boundaries[title_index + 1:] if item["kind"] == "start"), None)
            lateral = _side_by_side_crop(image, [image_item], exact_rows, title["box"][3],
                                         next_title["box"][1] if next_title else image.height)
            if lateral:
                lateral_crops.setdefault(title_index, []).append((image_item, lateral))
                continue
        if boundary["kind"] != "start":
            candidates = boundary.get("parameter_candidates", ())
            _, row_top, _, row_bottom = boundary["box"]
            if not candidates or image_top - row_bottom > 4 * (row_bottom - row_top):
                continue
            parts = parse_parameter_path(candidates[0]) if len(candidates) == 1 else ()
            parameter_boundaries[boundary_index] = {**boundary, "primary": parts[0] if parts else "",
                "secondary": parts[1] if parts else "", "anchor_path": candidates[0] if parts else "",
                "mapping_candidates": candidates, "mapping_status": "resolved" if parts else "unresolved",
                "mapping_source": "parameter_above", "source_primary": heading[1]["source_primary"],
                "source_secondary": heading[1]["source_secondary"]}
        images_by_boundary.setdefault(boundary_index, []).append(image_item)

    leading_technical = False
    text_sections = {tuple(map(_normalized, parse_parameter_path(path)[:2]))
                     for path, value in (field_values or {}).items()
                     if str(value if value is not None else "").strip() not in {"", "-", "—", "–"}}
    for index, boundary in enumerate(boundaries):
        for (box, score, image_index), lateral in lateral_crops.get(index, ()):
            primary, secondary = boundary["primary"], boundary["secondary"]
            anchor = boundary.get("anchor_path") or serialize_parameter_path(
                (primary, secondary) if primary != secondary else (primary,))
            crop_path = target / f"{len(crops) + 1:02d}_并排图片.png"
            image.crop(lateral).save(crop_path)
            crops.append(VisualCrop(attachment_field_path(primary, secondary), primary, secondary, str(source),
                                    str(crop_path), lateral, (image_index,), score, boundary["text"],
                                    "图旁已核对正文", anchor_path=anchor, mapping_source=boundary["mapping_source"],
                                    mapping_candidates=(anchor,), caption_split_safe=True, free_width=True))
        boundary = parameter_boundaries.get(index, boundary)
        if boundary["kind"] != "start":
            leading_technical = False
            if index not in parameter_boundaries:
                continue
        if (len(boundary.get("title_path", ())) == 1 and boundary["primary"] == boundary["secondary"]
                and boundary["box"][1] < boundary["box"][3]):
            leading_technical = boundary["primary"] == "技术参数"
        if boundary.get("is_secondary_heading"):
            # 图片路径已指定二级归属。旧同名字段映射可供正文定位，不能让此图继承别处的正文。
            sections = ((boundary["primary"], boundary["secondary"]),)
        else:
            source_section = (boundary["source_primary"], boundary["source_secondary"])
            sections = (source_section, *source_secondary_targets.get(tuple(map(_normalized, source_section)), ()))
        if any(tuple(map(_normalized, section)) in text_sections for section in sections):
            leading_technical = False
        matches = images_by_boundary.get(index, [])
        if not matches:
            continue
        top = boundary["box"][3]
        if boundary["mapping_source"] == "parameter_above":
            # 参数行的文字笔画偶尔超出 OCR 框几像素，留出保护距离但不跨入模型图片框。
            row_height = top - boundary["box"][1]
            top = min(top + max(2, round(row_height * .15)), min(box[1] for box, _, _ in matches))
        next_boundary = next((item for item in boundaries[index + 1:] if item["box"][1] >= top), None)
        bottom = next_boundary["box"][1] if next_boundary else image.height
        # 标题下常有横线；只有越过本区间最后一个图片框后的横线才是结束线。
        figure_bottom = max(item[0][3] for item in matches)
        line_y = _horizontal_rule_y(image, figure_bottom, bottom)
        if line_y is not None:
            bottom = line_y
        interval = (0, top, image.width, bottom)
        matches = [item for item in matches if _overlap(interval, item[0])]
        if not matches or bottom <= top:
            continue
        primary, secondary = boundary["primary"], boundary["secondary"]
        stop_text = str(next_boundary["text"]) if next_boundary else ""
        anchor = boundary.get("anchor_path") or (serialize_parameter_path(
            (primary, secondary) if secondary != primary else (primary,)) if primary else "")
        caption_box, captions, caption_split_safe, figure = None, [], False, None
        device_box = None
        anchor_parts = parse_parameter_path(anchor) if anchor else ()
        if detach_captions and anchor_parts[:1] == ("技术参数",) and len(anchor_parts) <= 2:
            table_start = _technical_table_start(original_lines, table_boxes, field_values or {}, mapping_records,
                                                 figure_bottom, bottom)
            if table_start is not None:
                bottom, stop_text = table_start
            boxes = [
                {"box": (left, max(start, top), right, min(end, bottom)), "score": score}
                for (left, start, right, end), score, _ in matches
            ]
            metadata = _technical_figure_metadata(image, boxes, original_lines, (0, top, image.width, bottom))
            figure, device_box = metadata["figure"], metadata["device_box"]
            caption_box, captions = metadata["caption_box"], metadata["captions"]
            caption_split_safe = metadata["caption_split_safe"]
        field_path = anchor if boundary['mapping_source'] in {'minor_image_rule', 'global_image_rule', 'parameter_above'} else (
            attachment_field_path(primary, secondary) if primary else "")
        crop_index = sum(1 for item in crops if item.field_path == field_path) + 1
        filename_label = field_path or f"待确认_{boundary.get('source_primary', '')}_{boundary.get('source_secondary', '')}"
        filename = f"{len(crops) + 1:02d}_{re.sub(r'[^0-9A-Za-z\u4e00-\u9fff_-]+', '_', filename_label)}_{crop_index}.png"
        crop_path = target / filename
        image.crop((0, top, image.width, bottom)).save(crop_path)
        device_crop = ""
        if device_box is not None:
            device_path = crop_path.with_stem(f"{crop_path.stem}_设备")
            image.crop((0, device_box[1], image.width, device_box[3])).save(device_path)
            device_crop = str(device_path)
        crops.append(VisualCrop(
            field_path=field_path,
            primary=primary,
            secondary=secondary,
            source_path=str(source),
            crop_path=str(crop_path),
            source_box=(0, top, image.width, bottom),
            image_box_indexes=tuple(item[2] for item in matches),
            score=max(item[1] for item in matches),
            start_text=str(boundary["text"]),
            stop_text=stop_text,
            mapping_status=boundary["mapping_status"],
            mapping_source=boundary["mapping_source"],
            mapping_candidates=tuple(boundary["mapping_candidates"]),
            anchor_path=anchor,
            captions=captions,
            figure=figure,
            caption_box=caption_box,
            caption_split_safe=caption_split_safe,
            device_box=device_box,
            device_crop=device_crop,
            source_leading_image=leading_technical and anchor_parts[:1] == ("技术参数",) and len(anchor_parts) == 2,
        ))
    # 找到图片但没有可用标题时也保留裁图，归属留给人工确认。
    visual_titles = [line for line in _visual_title_lines(image, ocr_lines, detections, field_paths, mapping_records)
                     if _heading_above_image(image, line, (box for box, _, _ in image_boxes))]
    stopping_boxes = body_boxes | {tuple(boundary['box']) for boundary in boundaries if boundary['kind'] == 'stop'}
    for box, score, index in image_boxes:
        if any(index in crop.image_box_indexes for crop in crops):
            continue
        preceding = [line for line in visual_titles if line.bbox[3] <= box[1]
                     and not any(line.bbox[3] <= body[1] < box[1] for body in stopping_boxes)]
        title = max(preceding, key=lambda line: line.bbox[3]) if preceding else None
        top = title.bbox[3] if title else max(0, box[1]-8)
        stops = [line.bbox[1] for line in visual_titles if line.bbox[1] >= box[3]]
        stops += [body[1] for body in stopping_boxes if body[1] >= box[3]]
        bottom = min(stops) if stops else min(image.height, box[3]+16)
        existing = next((crop for crop in crops if crop.mapping_source == 'unbound_image'
                         and crop.source_box == (0, top, image.width, bottom)), None)
        if existing:
            crops[crops.index(existing)] = replace(existing, image_box_indexes=(*existing.image_box_indexes, index),
                                                    score=max(existing.score, score))
            continue
        path = target / f'{len(crops)+1:02d}_待确认.png'
        image.crop((0, top, image.width, bottom)).save(path)
        crops.append(VisualCrop('', '', '', str(source), str(path), (0, top, image.width, bottom),
                                (index,), score, title.text if title else '图片区域（标题待确认）',
                                '待确认边界', mapping_status='unresolved', mapping_source='unbound_image'))
    if uncovered_images is not None:
        for box, _score, index in image_boxes:
            cursor = box[1]
            for crop in sorted(crops, key=lambda item: item.source_box[1]):
                if index not in crop.image_box_indexes:
                    continue
                if crop.source_box[1] > cursor:
                    break
                cursor = max(cursor, crop.source_box[3])
                if cursor >= box[3]:
                    break
            if cursor < box[3]:
                uncovered_images.append({"image_box_index": index, "coordinate": box,
                                         "message": "已识别图片未被最终裁图完整覆盖，请核对标题和边界"})
    return crops


def _foreground_mask(pixels, side, right_side=None):
    right_side = side if right_side is None else right_side
    margins = np.concatenate((pixels[:, :side], pixels[:, pixels.shape[1] - right_side:]), axis=1)
    background = np.median(margins, axis=1)
    noise = np.percentile(np.abs(margins - background[:, None, :]).max(axis=2), 80, axis=1)
    difference = np.abs(pixels - background[:, None, :]).max(axis=2)
    return (difference >= np.maximum(8, noise[:, None] + 4)).astype(np.uint8)


def _connected_figure_box(image, seeds, source_box):
    """从模型框内的设备像素出发，检查有没有连续轮廓被截断。"""
    if not seeds:
        return None
    left, top, right, bottom = source_box
    side = max(8, round((right - left) * .03))
    pixels = np.asarray(image.crop(source_box), dtype=np.int16)
    mask = _foreground_mask(pixels, side)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    candidates = None
    for x1, y1, x2, y2 in seeds:
        region = labels[y1 - top:y2 - top, x1 - left:x2 - left]
        counts = np.bincount(region.ravel())
        overlap = {int(label) for label in np.flatnonzero(counts >= max(20, round(region.size * .1))) if label}
        candidates = overlap if candidates is None else candidates & overlap
        if not candidates:
            return None
    if len(candidates) != 1:
        return None
    label = candidates.pop()
    x, y, width, height, area = stats[label]
    if y == 0 or y + height == bottom - top:
        return None
    if len(seeds) == 1:
        _, seed_top, _, seed_bottom = seeds[0]
        continuation = max(seed_top - top - y, top + y + height - seed_bottom)
        if (continuation < seed_bottom - seed_top or area < 2 * counts[label]
                or 5 * counts[label] < 4 * counts[1:].sum()):
            return None
    return (int(min(left + x, *(box[0] for box in seeds))), int(min(top + y, *(box[1] for box in seeds))),
            int(max(left + x + width, *(box[2] for box in seeds))), int(max(top + y + height, *(box[3] for box in seeds))))


def _refine_figure_height(image, box, limits, lines):
    """沿模型框上下边缘补回与设备相连的轮廓。"""
    import numpy as np

    left, top, right, bottom = box
    width = right - left
    side = max(12, round(image.width * .03))
    left_side, right_side = min(left, side), min(image.width - right, side)
    left_side = left_side if left_side >= 8 else 0
    right_side = right_side if right_side >= 8 else 0
    if width < 20 or not (left_side or right_side):
        return box
    distance = round((bottom - top) * .5)
    start, end = max(0, limits[0], top - distance), min(image.height, limits[1], bottom + distance)
    for line in lines:
        x1, y1, x2, y2 = line.bbox
        if line.confidence < .8 or x2 <= left or x1 >= right:
            continue
        if y2 <= top:
            start = max(start, y2)
        if y1 >= bottom:
            end = min(end, y1)
    upper_rule = _horizontal_rule_y(image, start, top, reverse=True)
    lower_rule = _horizontal_rule_y(image, bottom, end)
    start = min(top, upper_rule + 1 if upper_rule is not None else start)
    end = max(bottom, lower_rule if lower_rule is not None else end)
    pixels = np.asarray(image.crop((left - left_side, start, right + right_side, end)), dtype=np.int16)
    foreground = _foreground_mask(pixels, left_side, right_side)[:, left_side:left_side + width]
    foreground = cv2.morphologyEx(foreground, cv2.MORPH_CLOSE, np.ones((1, 5), dtype=np.uint8)).astype(bool)
    required = max(10, round(width * .18))

    def spans(y):
        edges = np.flatnonzero(np.diff(foreground[y - start], prepend=False, append=False))
        return [(a, b) for a, b in zip(edges[::2], edges[1::2]) if b - a >= required]

    def extend(edge, rows):
        previous = spans(edge)
        added = 0
        background_rows = 0
        for y in rows:
            current = spans(y)
            connected = [(a, b) for a, b in current if any(
                min(b, prev_right) - max(a, prev_left) >= required // 2 for prev_left, prev_right in previous)]
            if connected:
                previous = connected
                added = abs(y - edge)
                background_rows = 0
            elif not current and previous and foreground[y - start].sum() < required // 2 and background_rows < 2:
                # 高光或压缩可能让个别行近似底色，只有重新接上轮廓才计入。
                background_rows += 1
            else:
                break
        return added if added >= 3 else 0

    return (left, top - extend(top, range(top - 1, start - 1, -1)), right,
            bottom + extend(bottom - 1, range(bottom, end)))


def _include_dimension_marks(image, box, lines, limits):
    """补全与设备框相交的高置信度尺寸标线文字。"""
    dimension = r"\d+(?:\.\d+)?\s*(?:mm|cm|m|毫米|厘米|米)"
    marks = [line for line in lines if line.confidence >= .95 and _overlap(box, line.bbox)
             and limits[0] <= line.bbox[1] < line.bbox[3] <= limits[1]]
    directed = [line.bbox for line in marks if re.fullmatch(
        dimension + r"\s*[（(][宽高长深厚][）)]", line.text.strip(), re.IGNORECASE)]
    bare = [line.bbox for line in marks if re.fullmatch(dimension, line.text.strip(), re.IGNORECASE)]
    left, top, right, bottom = box
    # 斜尺寸线可能只有一两个像素粗。靠近上下沿的裸尺寸值提供扫描范围，
    # 实际补边仍取与设备主体相连的像素，并停在正文、图注或分隔线之前。
    start, end = top, bottom
    for _, y1, _, y2 in bare:
        span = y2 - y1
        if y1 <= top + span // 4:
            start = min(start, y1 - span)
        if y2 >= bottom - span // 4:
            end = max(end, y2 + span)
    start, end = max(limits[0], start), min(limits[1], end)
    for line in lines:
        _, y1, _, y2 = line.bbox
        if line.confidence < .8 or line.bbox in bare:
            continue
        if y2 <= top:
            start = max(start, y2)
        if y1 >= bottom:
            end = min(end, y1)
    upper_rule = _horizontal_rule_y(image, start, top, reverse=True) if start < top else None
    lower_rule = _horizontal_rule_y(image, bottom, end) if end > bottom else None
    start = upper_rule + 1 if upper_rule is not None else start
    end = lower_rule if lower_rule is not None else end
    if start < top or end > bottom:
        side = max(8, round(image.width * .03))
        pixels = np.asarray(image.crop((0, start, image.width, end)), dtype=np.int16)
        mask = cv2.morphologyEx(_foreground_mask(pixels, side), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        _, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        counts = np.bincount(labels[top - start:bottom - start, left:right].ravel())
        if len(counts) > 1:
            label = counts[1:].argmax() + 1
            if counts[label] >= max(20, .8 * counts[1:].sum()):
                x, y, width, height, _ = map(int, stats[label])
                left, right = min(left, x), max(right, x + width)
                top, bottom = min(top, start + y), max(bottom, start + y + height)
    included = [*directed, *bare]
    return (min([left, *(mark[0] for mark in included)]), min([top, *(mark[1] for mark in included)]),
            max([right, *(mark[2] for mark in included)]), max([bottom, *(mark[3] for mark in included)]))


def _technical_figure_metadata(image, boxes, lines, source_box, *, include_device=True):
    left, top, right, bottom = source_box
    figure_top = min(item["box"][1] for item in boxes)
    figure_bottom = max(item["box"][3] for item in boxes)
    device_box = None
    model_box = None
    if include_device:
        model_box = _single_figure_box(boxes)
        if model_box is None:
            model_box = _connected_figure_box(image, [item["box"] for item in boxes], source_box)
    if model_box is not None:
        device_box = _refine_figure_height(image, model_box, (top, bottom), lines)
        if len(boxes) == 1:
            device_box = _connected_figure_box(image, [device_box], source_box) or device_box
        device_box = _include_dimension_marks(image, device_box, lines, (top, bottom))
        _, figure_top, _, figure_bottom = device_box
        strip_end = min([bottom, figure_bottom + 4, *(line.bbox[1] for line in lines
                        if line.confidence >= .95 and line.bbox[1] >= figure_bottom)])
        if strip_end > figure_bottom:
            strip = np.asarray(image.crop((left, figure_bottom, right, strip_end)).convert("L"))
            rows = np.flatnonzero((strip < 140).sum(axis=1) > 8)
            if len(rows):
                figure_bottom += int(rows[-1]) + 1
                device_box = (*device_box[:3], figure_bottom)
    caption_box, captions, safe = split_figure_captions(image, lines, figure_bottom, bottom, figure_top=figure_top)
    if device_box and safe:
        device_left, device_top, device_right, device_bottom = device_box
        figure_limit = caption_box[1] if caption_box else bottom
        outside_dimensions = [line for line in lines if line.confidence >= .95
                              and top <= line.bbox[1] < line.bbox[3] <= figure_limit
                              and BARE_DIMENSION.fullmatch(line.text.strip())
                              and (line.bbox[3] <= device_top or line.bbox[1] >= device_bottom)]
        crossing = [line.bbox[3] for line in lines if line.confidence >= .95
                    and device_bottom - 4 <= line.bbox[1] < device_bottom < line.bbox[3] <= figure_limit]
        if outside_dimensions:
            # 有尺寸标注落在模型框之外时，回收这一组线稿的实际图形边沿。
            gray = np.asarray(image.crop((left, top, right, figure_limit)).convert("L"))
            rows = np.flatnonzero((gray < 150).sum(axis=1) > 8)
            if len(rows):
                device_top = min(device_top, top + int(rows[0]))
                device_bottom = max(device_bottom, top + int(rows[-1]) + 1)
        if crossing:
            device_bottom = min(figure_limit, max(device_bottom, max(crossing) + 2))
        device_box = (device_left, device_top, device_right, device_bottom)
        figure_top = device_top
    if device_box and safe and (not caption_box or captions):
        captions = leading_dimension_captions(image, lines, top, figure_top) + captions
    return {"figure": {"source_width": right - left, "boxes": boxes,
                       "vertical_limits": (top, caption_box[1] if caption_box else bottom)},
            "device_box": device_box, "caption_box": caption_box, "captions": captions, "caption_split_safe": safe}


def manual_technical_bounds_metadata(record, image, source_box, device_box):
    """Use the confirmed device bounds verbatim; only the captions are recognized again."""
    if device_box is None:
        return manual_png_crop_metadata(record, source_box, include_device=True)
    left, top, right, bottom = source_box
    _, figure_top, _, figure_bottom = device_box
    ocr_path = Path(record["manifest"].get("ocr_path") or "").resolve()
    lines = []
    if ocr_path.is_relative_to(Path(record["original"]).resolve().parent) and ocr_path.is_file():
        lines = [OcrLine(item["text"], tuple(item["bbox"]), item["confidence"])
                 for item in json.loads(ocr_path.read_text(encoding="utf-8"))]
    if left or right != image.width:
        lines = [OcrLine(line.text, (line.bbox[0] - left, line.bbox[1], line.bbox[2] - left, line.bbox[3]), line.confidence)
                 for line in lines if left <= line.bbox[0] and line.bbox[2] <= right]
        caption_image = image.crop((left, 0, right, image.height))
    else:
        caption_image = image
    caption_box, captions, safe = (None, [], True) if figure_bottom == bottom else split_figure_captions(
        caption_image, lines, figure_bottom, bottom, figure_top=figure_top)
    if safe and (not caption_box or captions):
        captions = leading_dimension_captions(caption_image, lines, top, figure_top) + captions
    if left:
        if caption_box:
            caption_box = (caption_box[0] + left, caption_box[1], caption_box[2] + left, caption_box[3])
        for caption in captions:
            caption["bbox"][0] += left
            caption["bbox"][2] += left
    return {"figure": {"source_width": image.width, "manual_device_box": list(device_box)},
            "device_box": list(device_box), "caption_box": caption_box,
            "captions": captions, "caption_split_safe": safe}


def manual_png_crop_metadata(record, source_box, *, include_device=False):
    """Recover the figure and captions inside a manually confirmed technical crop."""
    manifest = record.get("manifest") or {}
    source = Path(record["original"]).resolve()
    ocr_path = Path(manifest.get("ocr_path") or "").resolve()
    if not source.is_file() or not ocr_path.is_relative_to(source.parent) or not ocr_path.is_file():
        return {}
    lines = [OcrLine(item["text"], tuple(item["bbox"]), item["confidence"])
             for item in json.loads(ocr_path.read_text(encoding="utf-8"))]
    left, top, right, bottom = source_box
    with Image.open(source) as original:
        image = original.convert("RGB")
        detections = manifest.get("detections", [])
        technical_titles = {_normalized(title) for title, target in load_primary_title_bindings().items()
                            if target == "技术参数"}
        title_boxes = _bound_primary_lines(image, lines, detections, technical_titles)
        boxes = []
        for item in detections:
            if not _is_image_layout_box(item):
                continue
            raw_box = _box(item["coordinate"], image.width, image.height)
            a, b, c, d = box = _trim_box_below_primary(image, raw_box, title_boxes)
            if left <= a < c <= right and top <= b < d <= bottom:
                boxes.append({"box": box, "score": item["score"]})
        if len(boxes) != 1:
            return {}
        return _technical_figure_metadata(image, boxes, lines, source_box, include_device=include_device)


def _single_figure_box(candidates):
    boxes = [item for item in candidates if item["box"][3] > item["box"][1] and item["box"][2] > item["box"][0]]
    if not boxes:
        return None
    best = max(boxes, key=lambda item: item["score"])["box"]
    left, top, right, bottom = best
    for item in boxes:
        a, b, c, d = item["box"]
        shared = max(0, min(c, right) - max(a, left)) * max(0, min(d, bottom) - max(b, top))
        if 2 * shared < min((right - left) * (bottom - top), (c - a) * (d - b)):
            return None
    return best


def primary_png_figure(record, field_paths, mapping_records, *, preferred_group=None):
    """复用已确认归属的设备框，旧任务可从原有布局和 OCR 结果补取。"""
    manifest = record.get("manifest") or {}
    groups = [preferred_group] if preferred_group else [crop["figure"] for crop in manifest.get("crops", []) if crop.get("figure")]
    if not groups and "primary_png_figures" in manifest:
        groups = manifest["primary_png_figures"]
    source = Path(record.get("original") or "").resolve()
    ocr_path = Path(manifest.get("ocr_path") or "").resolve()
    lines = []
    if ocr_path.is_relative_to(source.parent) and ocr_path.is_file():
        lines = [OcrLine(item["text"], tuple(item["bbox"]), item["confidence"])
                 for item in json.loads(ocr_path.read_text(encoding="utf-8"))]
    if not groups and "primary_png_figures" not in manifest and not any(
            "caption_split_safe" in crop for crop in manifest.get("crops", [])):
        if not source.is_file() or not lines:
            return None
        with tempfile.TemporaryDirectory() as folder:
            crops = build_visual_crops(source, field_paths, manifest.get("detections") or [], lines, folder, mapping_records,
                                      field_values=record["values"], detach_captions=True)
        groups = [crop.figure for crop in crops if crop.figure]
    if len(groups) != 1:
        return None
    group = groups[0]
    if group.get("manual_device_box"):
        box = group["manual_device_box"]
        return {"box": box, "model_box": box, "source_width": group["source_width"]}
    best = _single_figure_box(group["boxes"])
    if best is None:
        return None
    with Image.open(source) as image:
        refined = _refine_figure_height(image.convert("RGB"), best, group.get("vertical_limits", (0, image.height)), lines)
    return {"box": list(refined), "model_box": list(best), "source_width": group["source_width"]}


def sku_mapping_records(db, sku: str, category: Iterable[str]) -> list[dict[str, str]]:
    """返回当前 SKU 目录映射及其来源任务中已确认的原字段别名。"""
    from schemas.task import DetailSkuParameter
    from features.detail_catalog.detail_path_index_service import ACTION_MAP, active_mapping_map

    scope = (category,) if isinstance(category, str) else tuple(str(item) for item in category)
    mapping = active_mapping_map(db, scope[:2] if len(scope) >= 2 else None)
    records_by_source: dict[str, dict[str, str]] = {}
    rows = db.query(DetailSkuParameter).filter(DetailSkuParameter.sku == sku).order_by(DetailSkuParameter.position).all()
    for row in rows:
        match = mapping.get(row.source_path.casefold())
        target_path = row.standard_path_override or (match[1] if match and match[0] == ACTION_MAP else "")
        try:
            parse_parameter_path(row.source_path)
            parse_parameter_path(target_path)
        except ValueError:
            continue
        records_by_source[row.source_path.casefold()] = {
            "source_path": row.source_path,
            "target_path": target_path,
            "source_position": str(row.position),
        }
    current_targets = {item["target_path"].casefold() for item in records_by_source.values()}
    historical_targets: dict[str, dict[str, Any]] = {}
    source_task_ids = {str(getattr(row, "source_task_id", "") or "") for row in rows}
    from features.review_data.field_task_artifacts import task_json_path

    for source_task_id in source_task_ids - {""}:
        try:
            path = task_json_path(source_task_id, "mapping_review_v5")
            payload = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        except (OSError, ValueError):
            continue
        for context in payload.get("contexts") or []:
            if str(context.get("sku") or "").casefold() != sku.casefold():
                continue
            for decision in context.get("v5_mapping_decisions") or []:
                if decision.get("action") != ACTION_MAP or decision.get("retained") is not True:
                    continue
                source_path, target_path = str(decision.get("source_path") or ""), str(decision.get("target_path") or "")
                try:
                    if len(parse_parameter_path(source_path)) != 3 or len(parse_parameter_path(target_path)) != 3:
                        continue
                except ValueError:
                    continue
                if target_path.casefold() in current_targets:
                    source_mapping = historical_targets.setdefault(source_path.casefold(), {
                        "source_path": source_path, "target_paths": set(),
                    })
                    source_mapping["target_paths"].add(target_path)
    for source_key, source_mapping in historical_targets.items():
        target_paths = source_mapping["target_paths"]
        if source_key not in records_by_source and len(target_paths) == 1:
            records_by_source[source_key] = {
                "source_path": source_mapping["source_path"], "target_path": next(iter(target_paths)),
            }
    return list(records_by_source.values())


def _verify_title_images(image, detections, lines, field_paths, mappings):
    """文字覆盖率只是候选，独立标题与框外墨迹共同核验假图片。"""
    import numpy as np

    titles = {_normalized(part) for path in [*field_paths, *(m["source_path"] for m in mappings)]
              for part in parse_parameter_path(path)[:2]}
    titles.update(_normalized(line.text) for line in _visual_title_lines(image, lines, detections, field_paths, mappings))
    merged = _merge_title_fragments(lines, titles)
    verified, result = [], []
    for item in detections:
        result.append(item)
        if not _is_image_layout_box(item):
            continue
        box = _box(item["coordinate"], image.width, image.height)
        left, top, right, bottom = box
        area = (right - left) * (bottom - top)
        if area <= 0:
            continue
        for line in merged:
            if line.confidence < .95 or _normalized(line.text) not in titles:
                continue
            x1, y1, x2, y2 = _box(line.bbox, image.width, image.height)
            intersection = max(0, min(right, x2) - max(left, x1)) * max(0, min(bottom, y2) - max(top, y1))
            if intersection / area < .9:
                continue
            height = y2 - y1
            if not any(peer is not line and peer.confidence >= .95 and _normalized(peer.text) in titles
                       and not _overlap(box, tuple(peer.bbox))
                       and .8 * height <= peer.bbox[3] - peer.bbox[1] <= 1.25 * height
                       and (abs(peer.bbox[0] - x1) <= height
                            or abs((peer.bbox[0] + peer.bbox[2]) - (x1 + x2)) <= 2 * height)
                       for peer in merged):
                continue
            if any(other is not line and _overlap(box, tuple(other.bbox))
                   and _normalized(other.text) != _normalized(line.text) for other in merged):
                continue
            ink = np.asarray(image.crop(box)).min(axis=2) < 180
            outside = ink.copy()
            outside[max(0, y1-top):min(bottom, y2)-top, max(0, x1-left):min(right, x2)-left] = False
            if outside.sum() > max(4, ink.sum() * .01):
                continue
            result[-1] = {**item, "label": "paragraph_title", "detection_source": "ocr_title_verified"}
            verified.append({"coordinate": box, "text": line.text, "text_coverage": intersection / area,
                             "original_label": item["label"]})
            break
    return result, verified


def _background_layout_retry(image, lines, offset):
    """只为漏检的纯色底图形段制作白底识别副本，裁图始终使用原图。"""
    pixels = np.asarray(image.convert("RGB"))
    height, width = pixels.shape[:2]
    strip = max(1, width // 50)
    sides = [pixels[:, :strip], pixels[:, -strip:]]
    color = np.rint(np.median(np.concatenate(sides, axis=1), axis=(0, 1))).astype(int)
    if np.max(np.abs(color - 255)) <= 8 or any(
            np.mean(np.max(np.abs(side.astype(int) - color), axis=2) <= 8) < .85 for side in sides):
        return None
    background = np.max(np.abs(pixels.astype(int) - color), axis=2) <= 8
    graphic = ~background
    for line in lines:
        if line.confidence < .8:
            continue
        left, top, right, bottom = line.bbox
        left, right = max(0, left - offset[0] - 2), min(width, right - offset[0] + 2)
        top, bottom = max(0, top - offset[1] - 2), min(height, bottom - offset[1] + 2)
        if left < right and top < bottom:
            graphic[top:bottom, left:right] = False
    _count, _labels, stats, _centers = cv2.connectedComponentsWithStats(graphic.astype(np.uint8), connectivity=8)
    if not any(w >= max(16, width // 50) and h >= 16 and area >= max(64, width * height // 200)
               for _x, _y, w, h, area in stats[1:]):
        return None
    normalized = pixels.copy()
    normalized[background] = 255
    padding = min(80, max(16, width // 10))
    return ImageOps.expand(Image.fromarray(normalized), border=padding, fill="white"), padding


class VisualAttachmentExtractor:
    """布局模型给候选，OCR与当前表格值核验，疑似区域局部补检。"""

    ocr_cache_dir: Path | None = None

    def __init__(self, *, device: str = "gpu:0", threshold: float | None = None):
        from paddleocr import LayoutDetection

        options: dict[str, Any] = {"model_name": "PP-DocLayout-L", "device": device, "layout_nms": True}
        if threshold is not None:
            options["threshold"] = threshold
        self.layout = LayoutDetection(**options)
        self.ocr = None
        self.ocr_device = settings.OCR_DEVICE
        cache_version = f"v1-{self.ocr_device}-{version('paddleocr')}-{version('paddlex')}"
        self.ocr_cache_dir = settings.TASKS_DIR / "temp" / "visual-ocr" / cache_version.replace(":", "-")

    def _read_ocr(self, source: Path) -> tuple[list[OcrLine], bool]:
        cache = None
        if self.ocr_cache_dir is not None:
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            cache = self.ocr_cache_dir / f"{digest}.json"
            try:
                payload = json.loads(cache.read_text(encoding="utf-8"))
                lines = [OcrLine(item["text"], tuple(item["bbox"]), item["confidence"]) for item in payload]
                if lines and all(isinstance(line.text, str) and len(line.bbox) == 4
                                 and all(type(point) is int for point in line.bbox)
                                 and isinstance(line.confidence, (int, float)) and 0 <= line.confidence <= 1
                                 for line in lines):
                    return lines, True
            except (OSError, ValueError, TypeError, KeyError):
                pass
        if self.ocr is None:
            self.ocr = PaddleOcrEngine(device=self.ocr_device)
        lines = self.ocr.analyze(str(source)).lines
        if cache is not None and lines and hashlib.sha256(source.read_bytes()).hexdigest() == digest:
            temporary = cache.with_suffix(f".{uuid4().hex}.tmp")
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                temporary.write_text(json.dumps([asdict(line) for line in lines], ensure_ascii=False), encoding="utf-8")
                temporary.replace(cache)
            except OSError:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        return lines, False

    def _retry_regions(self, image, lines, field_paths, mapping_records, output_dir, detections=(), table_rows=(), *, image_rules=()):
        """以已有标题和正文边界限定补检区域，仍由布局模型决定是否有图。"""
        paths = []
        for value in [*field_paths, *(record.get("source_path", "") for record in mapping_records)]:
            try:
                paths.append(parse_parameter_path(value))
            except ValueError:
                continue
        parameters = {_normalized(path[-1]) for path in paths}
        configured_titles = {_normalized(part) for rule in image_rules for part in parse_parameter_path(rule['source'])}
        lines = _merge_title_fragments(lines, parameters | configured_titles, max_gap=4)
        bindings = _primary_title_bindings(field_paths)
        known_headings = {_normalized(part) for path in paths for part in path[:2]} | bindings.keys()
        technical_headings = {_normalized("技术参数")} | {title for title, target in bindings.items() if target == "技术参数"}
        regions = []
        candidates = []
        image_boxes = [_box(item["coordinate"], image.width, image.height) for item in detections if _is_image_layout_box(item)]
        title_lines = [line for line in _visual_title_lines(image, lines, detections, field_paths, mapping_records)
                       if not any(line.bbox[1] < box[3] and line.bbox[3] > box[1] for box in image_boxes)]
        if image_rules:
            title_boxes = [_box(item['coordinate'], image.width, image.height) for item in detections
                           if item.get('label') in {'doc_title', 'paragraph_title', 'figure_title'}]
            source_paths = [tuple(map(_normalized, path)) for path in paths] + [(name,) for name in bindings]
            configured = _configured_boundaries(image, lines,
                [(box, 0, index) for index, box in enumerate(image_boxes)], title_boxes, source_paths, image_rules)
            configured_lines = [OcrLine(item['text'], item['box'], 1.0) for item in configured.values()]
            crop_titles = {_normalized(title) for title in load_crop_titles()}
            stops = [line for line in title_lines if _normalized(line.text) in known_headings]
            stops.extend(configured_lines)
            stops.extend(line for line in lines if line.confidence >= .95 and (
                _normalized(line.text) in crop_titles or (
                    re.search(r'[:：]', line.text)
                    and _normalized(re.split(r'[:：]', line.text, maxsplit=1)[0]) in parameters)))
            # 小类图片标题各自补检，已检出的线稿图不能遮住前一段漏掉的产品照片。
            for title in configured_lines:
                following = [line for line in stops if line.bbox[1] >= title.bbox[3]]
                stop = min(following, key=lambda line: line.bbox[1], default=None)
                candidates.append(((0, title.bbox[3], image.width, stop.bbox[1] if stop else image.height), stop))
        for title in title_lines:
            stops = [line for line in lines if line.bbox[1] > title.bbox[3]
                     and re.search(r"[:：]", line.text)
                     and _normalized(re.split(r"[:：]", line.text, maxsplit=1)[0]) in parameters]
            # 已知技术参数标题与正文之间的商标、尺寸不能仅凭字号切断补检。
            require_known_heading = _normalized(title.text) in technical_headings and any(
                line.confidence >= .95 for line in stops)
            stops.extend(line for line in title_lines if line.bbox[1] > title.bbox[3]
                         and (not require_known_heading or _normalized(line.text) in known_headings))
            if not stops:
                continue
            stop = min(stops, key=lambda line: line.bbox[1])
            box = (0, title.bbox[3], image.width, stop.bbox[1])
            candidates.append((box, OcrLine(re.split(r"[:：]", stop.text, maxsplit=1)[0], stop.bbox, stop.confidence)))
        for item in detections:
            if str(item.get("label") or "").lower() != "table":
                continue
            box = _box(item["coordinate"], image.width, image.height)
            if any(_overlap(box, tuple(row["coordinate"])) for row in table_rows):
                continue
            candidates.append(((0, max(0, box[1] - 32), image.width, min(image.height, box[3] + 32)), None))
        for box, stop in candidates:
            if (box[3] - box[1] < 64 or any(box[1] < other[3] and box[3] > other[1] for other in image_boxes)
                    or any(_overlap(box, tuple(row["coordinate"])) for row in table_rows)
                    or any(box == previous[0] for previous in regions)):
                continue
            region_path = Path(output_dir) / f"retry-region-{len(regions) + 1}.png"
            region = image.crop(box)
            region.save(region_path)

            def predict_region(path, padding=0):
                results = list(self.layout.predict(str(path), batch_size=1, layout_nms=True))
                if len(results) != 1:
                    raise RuntimeError(f"{path.name} 返回 {len(results)} 个布局结果")
                raw = results[0].json
                if hasattr(raw, "to_dict"):
                    raw = raw.to_dict()
                detected = []
                for item in dict(raw).get("res", raw).get("boxes", []):
                    if not _is_image_layout_box(item):
                        continue
                    x1, y1, x2, y2 = _box(item["coordinate"], region.width + 2 * padding, region.height + 2 * padding)
                    translated = [box[0] + max(0, x1 - padding), box[1] + max(0, y1 - padding),
                                  box[0] + min(region.width, x2 - padding), box[1] + min(region.height, y2 - padding)]
                    if translated[0] >= translated[2] or translated[1] >= translated[3]:
                        continue
                    if not any(_overlap(tuple(translated), tuple(row["coordinate"])) for row in table_rows):
                        detected.append({**item, "coordinate": translated,
                                         "detection_source": "region_background_retry" if padding else "region_retry"})
                return detected

            detected = predict_region(region_path)
            retry = _background_layout_retry(region, lines, box[:2]) if not detected else None
            if retry is not None:
                normalized, padding = retry
                normalized_path = region_path.with_stem(region_path.stem + "-background")
                normalized.save(normalized_path)
                detected = predict_region(normalized_path, padding)
            regions.append((box, detected, stop))
            image_boxes.extend(tuple(item["coordinate"]) for item in detected)
        return regions

    def extract(
        self,
        image_path: str | Path,
        field_paths: Iterable[str],
        output_dir: str | Path,
        mapping_records: Iterable[dict[str, str]] = (),
        *, field_values: dict[str, str] | None = None, detach_captions: bool = False,
        image_rules: Iterable[dict[str, str]] = (),
    ) -> dict[str, Any]:
        timings = {}
        started = time.perf_counter()
        source = Path(image_path)
        image = Image.open(source).convert("RGB")
        field_paths, mapping_records = tuple(field_paths), tuple(mapping_records)
        image_rules = tuple(image_rules)
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        starts = _layout_windows(image.height)
        boxes: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="visual-layout-") as temp_dir:
            for index, top in enumerate(starts):
                window_path = source
                if len(starts) > 1:
                    window_path = Path(temp_dir) / f"window-{index}.png"
                    image.crop((0, top, image.width, min(top + LAYOUT_WINDOW_HEIGHT, image.height))).save(window_path)
                results = self.layout.predict(str(window_path), batch_size=1, layout_nms=True)
                if len(results) != 1:
                    raise RuntimeError(f"{source.name} 第 {index + 1} 片返回 {len(results)} 个布局结果")
                raw = results[0].json
                if hasattr(raw, "to_dict"):
                    raw = raw.to_dict()
                for item in dict(raw).get("res", raw).get("boxes", []):
                    translated = dict(item)
                    x1, y1, x2, y2 = map(float, item["coordinate"])
                    # 分片边缘的框可能只覆盖半张图片；重叠片保留完整框。
                    if len(starts) > 1 and ((top > 0 and y1 <= 2) or (top + LAYOUT_WINDOW_HEIGHT < image.height and y2 >= LAYOUT_WINDOW_HEIGHT - 2)):
                        continue
                    translated["coordinate"] = [x1, y1 + top, x2, y2 + top]
                    boxes.append(translated)
        boxes = _dedupe_layout_boxes(boxes) if len(starts) > 1 else boxes
        timings["layout"] = {"seconds": round(time.perf_counter()-started, 3), "calls": 1}
        started = time.perf_counter()
        lines, ocr_reused = self._read_ocr(source)
        ocr_path = Path(output_dir) / 'ocr-lines.json'
        ocr_path.write_text(json.dumps([asdict(line) for line in lines], ensure_ascii=False), encoding='utf-8')
        timings["ocr"] = {"seconds": 0, "calls": 0}
        timings["ocr_reuse"] = {"seconds": 0, "calls": 0}
        timings["ocr_reuse" if ocr_reused else "ocr"] = {"seconds": round(time.perf_counter()-started, 3), "calls": 1}
        started = time.perf_counter()
        boxes, title_verification = _verify_title_images(image, boxes, lines, field_paths, mapping_records)
        boxes = _verify_nested_images(image, boxes, lines, field_paths, mapping_records)
        table_rows = _table_row_evidence(lines, field_values or {})
        boxes = _verify_table_images(image, boxes, table_rows)
        retry_regions = []
        missing_regions = []
        for box, detected, stop in self._retry_regions(image, lines, field_paths, mapping_records, output_dir, boxes, table_rows,
                                                      image_rules=image_rules):
            retry_regions.append({"source_box": box, "image_count": len(detected)})
            if not detected and _background_layout_retry(image.crop(box), lines, box[:2]) is not None:
                missing_regions.append({"coordinate": box, "reason": "layout_retry_missing",
                                        "message": "局部图形区域补检仍未识别图片，请人工核对"})
            boxes.extend(detected)
            if detected and stop is not None:
                lines = [*lines, stop]
        boxes = _dedupe_layout_boxes(boxes)
        boxes = _verify_nested_images(image, boxes, lines, field_paths, mapping_records)
        table_verification = []
        for item in boxes:
            if str(item.get("label") or "").lower() != "table":
                continue
            box = _box(item["coordinate"], image.width, image.height)
            matched = [row for row in table_rows if _overlap(box, tuple(row["coordinate"]))]
            figures = [other for other in boxes if _is_image_layout_box(other)
                       and _overlap(box, _box(other["coordinate"], image.width, image.height))]
            table_verification.append({"coordinate": box, "status": "mixed" if matched and figures else "table" if matched else "image" if figures else "unconfirmed",
                                       "matched_rows": matched, "image_count": len(figures)})
        timings["layout_refine"] = {"seconds": round(time.perf_counter()-started, 3), "calls": 1}
        started = time.perf_counter()
        uncovered_images = list(missing_regions)
        crops = build_visual_crops(source, field_paths, boxes, lines, output_dir, mapping_records,
                                   field_values=field_values, detach_captions=detach_captions,
                                   uncovered_images=uncovered_images, image_rules=image_rules)
        from features.product_detail.source_structure_service import recognize_source_structure
        source_structure = recognize_source_structure(image, lines, boxes, mapping_records, field_values or {}, field_paths)
        annotated = Image.open(source).convert("RGB")
        draw = ImageDraw.Draw(annotated)
        device_indexes = {index for crop in crops if crop.device_box for index in crop.image_box_indexes}
        for index, item in enumerate(boxes):
            if index not in device_indexes and _is_image_layout_box(item):
                draw.rectangle(_box(item["coordinate"], annotated.width, annotated.height), outline="#00a651", width=4)
        for index, crop in enumerate(crops, 1):
            draw.rectangle(crop.source_box, outline="#007ece", width=4)
            draw.text((4, crop.source_box[1] + 4), f"#{index} {crop.field_path}", fill="#007ece")
            if crop.device_box is not None:
                draw.rectangle(crop.device_box, outline="#00a651", width=3)
        for item in uncovered_images:
            draw.rectangle(item["coordinate"], outline="#dc2626", width=4)
        annotated_path = Path(output_dir) / "annotated.png"
        annotated.save(annotated_path)
        timings["crop"] = {"seconds": round(time.perf_counter()-started, 3), "calls": 1}
        unresolved_count = sum(item.mapping_status == 'unresolved' and not item.anchor_path for item in crops)
        manifest = {
            "extraction_version": EXTRACTION_VERSION,
            "title_hierarchy_version": TITLE_HIERARCHY_VERSION,
            "timings": timings,
            "source_path": str(source),
            "ocr_path": str(ocr_path),
            "annotated_path": str(annotated_path),
            "detections": boxes,
            "crops": [{**asdict(item), **({
                "field_path": item.anchor_path, "mapping_status": "resolved",
                "mapping_source": item.mapping_source if item.mapping_source in {
                    "primary_title_bind", "minor_image_rule", "global_image_rule", "nearest_heading", "parameter_above"}
                else "title_hierarchy",
                "mapping_candidates": [item.anchor_path],
            } if item.anchor_path else {})} for item in crops],
            "unresolved_crop_count": unresolved_count,
            "retry_regions": retry_regions,
            "table_verification": table_verification,
            "title_verification": title_verification,
            "uncovered_images": uncovered_images,
            "source_structure": source_structure,
            "detection_status": "detected" if crops and not uncovered_images and not unresolved_count else "needs_review",
            "detection_message": (f"有{len(uncovered_images)}处已识别图片未完整截取，红框区域待处理"
                                  if uncovered_images else f"有{unresolved_count}张图片已保留，归属待确认" if unresolved_count
                                  else "" if crops else "未生成裁图，可能是纯文字参数图或图片漏检，请人工确认原图。"),
        }
        (Path(output_dir) / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest


def visual_snapshot_path(task_id: str) -> Path:
    from config import settings

    return settings.TASKS_DIR / f"{task_id}_visual_sync.json"


def create_visual_sync_task(db, request: dict[str, Any]):
    """冻结飞书文本数据并创建一个先停在试跑审核门禁的任务。"""
    from datetime import datetime

    from models.task import TaskStatus
    from schemas.task import Task, TaskConfigSnapshot, TaskStep
    from features.product_detail.product_detail_service import _preflight_source, _read_records

    source = _read_records(db, request)
    checked = _preflight_source(db, source, field_decisions=request.get("field_decisions"),
                               field_signature=request.get("field_signature", ""))
    if not checked["valid"]:
        error = ValueError("飞书数据预检未通过")
        error.details = checked  # type: ignore[attr-defined]
        raise error
    records_by_sku = {item["sku"]: item for item in checked["records"]}
    missing = [sku for sku in PILOT_SKUS if sku not in records_by_sku]
    if missing:
        raise ValueError(f"试跑 SKU 不在当前视图：{missing[0]}")
    if any(not records_by_sku[sku].get("image_path") for sku in PILOT_SKUS):
        raise ValueError("试跑 SKU 缺少主图详情图片路径")
    task = Task(
        name=str(request.get("name") or f"分级图片闭环 {datetime.now():%Y-%m-%d %H:%M}"),
        status=TaskStatus.PENDING.value,
        lark_url=request.get("lark_url"),
    )
    db.add(task)
    db.flush()
    config = {
        key: request.get(key)
        for key in ("lark_url", "table_id", "view_id", "sku_field", "name_field", "model_field", "template_mode")
    }
    config.update({
        "base_token": source["base_token"], "record_count": len(checked["records"]),
        "pilot_skus": list(PILOT_SKUS), "phase": "pilot_extract",
    })
    db.add(TaskConfigSnapshot(
        task_id=task.id, task_type="product_detail_visual_sync",
        config_json=json.dumps(config, ensure_ascii=False),
    ))
    for step in (
        "read_records", "locate_long_images", "extract_visuals", "review_pilot",
        "write_attachments", "render_images", "evaluate_images", "expand_full",
    ):
        db.add(TaskStep(task_id=task.id, step=step, status="pending", progress=0))
    visual_snapshot_path(task.id).write_text(json.dumps({
        "source": source,
        "records": checked["records"],
        "global_order": checked["global_order"],
        "pilot_skus": list(PILOT_SKUS),
    }, ensure_ascii=False), encoding="utf-8")
    db.commit()
    return task


def _update_step(db, task_id: str, name: str, status: str, progress: float, message: str = "", error: str | None = None):
    from schemas.task import TaskStep

    step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == name).first()
    if step:
        step.status, step.progress, step.message, step.error = status, progress, message, error
        db.commit()
    return step


def run_visual_sync_pilot(task_id: str) -> None:
    """只生成三条试跑记录的裁图工件，绝不写飞书。"""
    from datetime import datetime

    from config import settings
    from database import SessionLocal
    from models.task import TaskStatus
    from schemas.task import Task, TaskConfigSnapshot
    from features.parameter_extraction.image_processor import create_image_processor

    db = SessionLocal()
    task = db.get(Task, task_id)
    try:
        if not task:
            return
        task.status, task.updated_at = TaskStatus.RUNNING.value, datetime.now()
        db.commit()
        snapshot = json.loads(visual_snapshot_path(task_id).read_text(encoding="utf-8"))
        records = {item["sku"]: item for item in snapshot["records"]}
        _update_step(db, task_id, "read_records", "completed", 100, f"已冻结 {len(records)} 个 SKU")
        processor = create_image_processor(locator_ocr_concurrency=3)
        extractor = VisualAttachmentExtractor(device="gpu:0")
        root = settings.TASKS_DIR / "temp" / task_id / "pilot"
        manifests = []
        for index, sku in enumerate(PILOT_SKUS, 1):
            record = records[sku]
            sku_root = root / sku
            sku_root.mkdir(parents=True, exist_ok=True)
            processor.output_dir, processor.output_stem = sku_root, sku
            located = processor.process_image(
                record["image_path"], category="视觉附件试跑", mode="sku", path_is_parent=True,
            )
            if located.get("error") or not located.get("long_image_path"):
                raise ValueError(f"SKU {sku} 长图生成失败：{located.get('error') or '没有参数图'}")
            _update_step(db, task_id, "locate_long_images", "running", index * 100 / len(PILOT_SKUS), f"已定位 {index}/{len(PILOT_SKUS)}")
            manifest = extractor.extract(
                located["long_image_path"], snapshot["source"]["parameter_columns"], sku_root / "crops",
                sku_mapping_records(db, sku, record.get("category") or ()),
                field_values=record["values"],
            )
            manifest.update({
                "sku": sku, "record_id": record["record_id"],
                "image_path": record["image_path"], "long_image_path": located["long_image_path"],
            })
            from features.product_detail.source_structure_service import mapped_source_structure
            record["leading_image_headings"] = []
            record["source_structure"] = mapped_source_structure(manifest["source_structure"], sku_mapping_records(db, sku, record.get("category") or ()), snapshot["source"]["parameter_columns"], record["leading_image_headings"])
            record["source_structure"].update({crop["anchor_path"]: True for crop in manifest["crops"]
                                               if crop.get("mapping_source") == "nearest_heading" and crop["anchor_path"]})
            manifests.append(manifest)
            _update_step(db, task_id, "extract_visuals", "running", index * 100 / len(PILOT_SKUS), f"已裁切 {index}/{len(PILOT_SKUS)}")
        pilot_manifest = root / "pilot_manifest.json"
        pilot_manifest.write_text(json.dumps({"items": manifests}, ensure_ascii=False, indent=2), encoding="utf-8")
        visual_snapshot_path(task_id).write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        _update_step(db, task_id, "locate_long_images", "completed", 100)
        _update_step(db, task_id, "extract_visuals", "completed", 100)
        _update_step(db, task_id, "review_pilot", "running", 0, "等待人工确认试跑裁图；尚未写入飞书")
        config = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
        config.summary_json = json.dumps({
            "phase": "review_pilot", "pilot_manifest": str(pilot_manifest),
            "pilot_skus": list(PILOT_SKUS), "crop_count": sum(len(item["crops"]) for item in manifests),
            "feishu_write_count": 0,
        }, ensure_ascii=False)
        task.status, task.review_file, task.updated_at = TaskStatus.AWAITING_REVIEW.value, str(pilot_manifest), datetime.now()
        db.commit()
    except Exception as error:
        db.rollback()
        if task:
            task.status, task.updated_at = TaskStatus.FAILED.value, datetime.now()
            _update_step(db, task_id, "extract_visuals", "failed", 0, error=str(error))
            db.commit()
    finally:
        db.close()


def visual_review(db, task_id: str) -> dict[str, Any]:
    from schemas.task import Task, TaskConfigSnapshot

    task = db.get(Task, task_id)
    config = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not task or not config or config.task_type != "product_detail_visual_sync":
        raise ValueError("分级图片任务不存在")
    summary = json.loads(config.summary_json or "{}")
    manifest_path = Path(summary.get("pilot_manifest") or "")
    if not manifest_path.is_file():
        return {"phase": summary.get("phase", "pilot_extract"), "items": []}
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    snapshot_file = visual_snapshot_path(task_id)
    if snapshot_file.is_file():
        snapshot = json.loads(snapshot_file.read_text(encoding="utf-8"))
        columns = snapshot.get("source", {}).get("parameter_columns") or list(dict.fromkeys(
            path for record in snapshot.get("records", []) for path in record.get("values", {})))
        options = {serialize_parameter_path(parse_parameter_path(path)[:level]) for path in columns for level in (1, 2, 3)}
        for item in payload.get("items", []):
            item["field_options"] = sorted(options)
            for crop in item.get("crops", []):
                if crop.get("field_path") not in options:
                    crop["mapping_status"] = "unresolved"
                    crop["field_path"] = ""
    return {"phase": summary.get("phase"), "items": payload.get("items", []), "feishu_write_count": summary.get("feishu_write_count", 0)}


def approve_visual_sync_pilot(db, task_id: str, decisions: list[dict[str, Any]]) -> dict[str, Any]:
    """执行首个写入门禁：只写人工保留的试跑裁图，然后生成试跑参数图。"""
    from collections import defaultdict
    from datetime import datetime

    from components.image_stitcher import ImageStitcher
    from components.lark_client import LarkClient
    from config import settings
    from models.task import TaskStatus
    from features.product_detail.models import ProductRecord, TemplateConfig
    from features.product_detail.renderer import BrowserRenderSession, PageRenderer, image_bytes, output_filename
    from schemas.task import Task, TaskConfigSnapshot
    from features.product_detail.product_detail_service import (
        _hydrated, _insert_attachment_paths, _ordered_paths, _parameter_columns, load_template, reconcile_template,
    )

    task = db.get(Task, task_id)
    config = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not task or not config or config.task_type != "product_detail_visual_sync":
        raise ValueError("分级图片任务不存在")
    summary = json.loads(config.summary_json or "{}")
    if task.status not in {TaskStatus.AWAITING_REVIEW.value, TaskStatus.RUNNING.value} or summary.get("phase") != "review_pilot":
        raise ValueError("任务当前不在试跑审核阶段")
    review = visual_review(db, task_id)
    available = {
        (item["sku"], crop["crop_path"]): crop
        for item in review["items"] for crop in item.get("crops", [])
    }
    approved: list[tuple[str, dict[str, Any]]] = []
    for decision in decisions:
        if decision.get("action") != "keep":
            continue
        key = (str(decision.get("sku") or ""), str(decision.get("crop_path") or ""))
        crop = available.get(key)
        if crop is None:
            raise ValueError("审核决定引用了不存在的裁图")
        crop = dict(crop)
        if crop.get("mapping_status") == "unresolved" and not decision.get("field_path"):
            raise ValueError(f"SKU {key[0]} 的冲突裁图必须人工指定附件字段：{crop.get('start_text') or crop.get('crop_path')}")
        if decision.get("field_path"):
            crop["field_path"] = serialize_parameter_path(parse_parameter_path(decision["field_path"]))
        approved.append((key[0], crop))
    if not approved:
        raise ValueError("至少保留一张试跑裁图")
    snapshot = json.loads(visual_snapshot_path(task_id).read_text(encoding="utf-8"))
    source = snapshot["source"]
    client = LarkClient()
    schemas = client.list_fields(source["base_token"], source["table_id"])
    current_columns, _, _ = _parameter_columns([
        str(item.get("field_name") or item.get("name") or "") for item in schemas
        if str(item.get("type") or "") not in {"attachment", "17"}
    ], {source.get("sku_field", ""), source.get("name_field", ""), source.get("model_field", "")})
    options = {serialize_parameter_path(parse_parameter_path(path)[:level]) for _, path in current_columns for level in (1, 2, 3)}
    if any(crop["field_path"] not in options for _, crop in approved):
        raise ValueError("图片目标已不属于当前飞书参数字段，请重新核对图片归属")
    existing = {
        str(item.get("field_name") or item.get("name") or ""): item
        for item in schemas
    }
    field_paths = sorted({crop["field_path"] for _sku, crop in approved}, key=str.casefold)
    missing_fields = [path for path in field_paths if path not in existing]
    if missing_fields:
        client.create_fields(source["base_token"], source["table_id"], [
            {"name": path, "type": "attachment", "description": f"任务 {task_id} 从参数长图分级提取"}
            for path in missing_fields
        ])
        existing = {
            str(item.get("field_name") or item.get("name") or ""): item
            for item in client.list_fields(source["base_token"], source["table_id"])
        }
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for sku, crop in approved:
        grouped[(sku, crop["field_path"])].append(crop["crop_path"])
    records = {item["sku"]: item for item in snapshot["records"]}
    audit_path = settings.TASKS_DIR / "temp" / task_id / "write_audit.ndjson"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    before_rows = {
        item["record_id"]: item.get("fields") or {}
        for item in client.list_records(
            source["base_token"], source["table_id"], view_id=source["view_id"],
            field_names=["商品编号", *field_paths],
        )
    }
    audit_rows = []
    for (sku, field_path), files in grouped.items():
        record = records[sku]
        old_value = before_rows.get(record["record_id"], {}).get(field_path)
        if old_value:
            raise ValueError(f"SKU {sku} 的附件字段已有值，拒绝覆盖：{field_path}")
        field = existing.get(field_path)
        field_id = str((field or {}).get("field_id") or (field or {}).get("id") or field_path)
        response = client.upload_record_attachments(
            source["base_token"], source["table_id"], record["record_id"], field_id, files,
        )
        audit_rows.append({
            "record_id": record["record_id"], "sku": sku, "field": field_path,
            "old_value": old_value, "written_files": files, "response": response,
            "reason": "人工确认的试跑分级图片", "task_id": task_id,
        })
    after_rows = {
        item["record_id"]: item.get("fields") or {}
        for item in client.list_records(
            source["base_token"], source["table_id"], view_id=source["view_id"],
            field_names=["商品编号", *field_paths],
        )
    }
    for row in audit_rows:
        new_value = after_rows.get(row["record_id"], {}).get(row["field"])
        if not new_value:
            raise RuntimeError(f"附件写后回读为空：{row['sku']} {row['field']}")
        row["new_value"] = new_value
    with audit_path.open("a", encoding="utf-8") as stream:
        for row in audit_rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    attachments_by_sku: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for sku, crop in approved:
        attachments_by_sku[sku][crop["field_path"]].append(crop["crop_path"])
    output_dir = settings.EXPORTS_DIR / task_id / "pilot"
    output_dir.mkdir(parents=True, exist_ok=True)
    template = TemplateConfig.from_dict(load_template(db, "global")["template"])
    renderer = PageRenderer()
    pairs = []
    with BrowserRenderSession(renderer) as session:
        for sku in PILOT_SKUS:
            raw = records[sku]
            attachments = dict(attachments_by_sku.get(sku, {}))
            paths = _insert_attachment_paths(_ordered_paths(set(raw["values"]), raw.get("ordered_paths") or snapshot["global_order"]), set(attachments), source.get("parameter_columns"),
                                            [path for path, visible in (raw.get("source_structure") or {}).items()
                                             if visible is True and len(parse_parameter_path(path)) == 2], raw.get("leading_image_headings"))
            effective_template = _hydrated(reconcile_template(template, paths))
            product = ProductRecord(
                0, sku, raw["product_name"], raw["product_model"], "", {}, {}, raw["values"], attachments,
                raw.get("image_field_aliases") or {},
                raw.get("source_structure") or {},
            )
            pages = session.render_pages(product, effective_template)
            page_paths = []
            for page_index, rendered in enumerate(pages, 1):
                filename = output_filename(product, effective_template.canvas.export_format, page_index if len(pages) > 1 else None)
                path = output_dir / filename
                path.write_bytes(image_bytes(rendered.image, effective_template.canvas.export_format))
                page_paths.append(str(path))
            generated_long = output_dir / f"{sku}_generated_long.jpg"
            ImageStitcher().stitch_images(page_paths, generated_long)
            reference = next(item["long_image_path"] for item in review["items"] if item["sku"] == sku)
            pairs.append({"sku": sku, "source_path": reference, "generated_path": str(generated_long), "pages": page_paths})
    pairs_path = output_dir / "evaluation_pairs.json"
    pairs_path.write_text(json.dumps({"items": pairs}, ensure_ascii=False, indent=2), encoding="utf-8")
    from features.product_detail.source_structure_service import save_source_structure
    from schemas.task import DetailSkuParameter
    for item in review["items"]:
        if "source_structure" in item:
            rows = db.query(DetailSkuParameter).filter(DetailSkuParameter.sku == item["sku"]).all()
            save_source_structure(item["sku"], rows, item)
    _update_step(db, task_id, "review_pilot", "completed", 100, "试跑裁图已人工确认")
    _update_step(db, task_id, "write_attachments", "completed", 100, f"已写入 {len(audit_rows)} 个附件单元格并回读")
    _update_step(db, task_id, "render_images", "completed", 100, "试跑参数图已生成")
    _update_step(db, task_id, "evaluate_images", "running", 0, "等待 Terra 逐 SKU 视觉评测")
    config.summary_json = json.dumps({
        **summary, "phase": "evaluate_pilot", "approved_crop_count": len(approved),
        "created_fields": missing_fields, "feishu_write_count": len(audit_rows),
        "write_audit": str(audit_path), "evaluation_pairs": str(pairs_path),
    }, ensure_ascii=False)
    task.status, task.updated_at = TaskStatus.AWAITING_REVIEW.value, datetime.now()
    db.commit()
    return {"phase": "evaluate_pilot", "pairs": pairs, "created_fields": missing_fields, "write_count": len(audit_rows)}


def run_approve_visual_sync_pilot(task_id: str, decisions: list[dict[str, Any]]) -> None:
    from database import SessionLocal
    from models.task import TaskStatus
    from schemas.task import Task

    db = SessionLocal()
    try:
        approve_visual_sync_pilot(db, task_id, decisions)
    except Exception as error:
        db.rollback()
        task = db.get(Task, task_id)
        if task:
            task.status = TaskStatus.FAILED.value
            db.commit()
        _update_step(db, task_id, "write_attachments", "failed", 0, error=str(error))
    finally:
        db.close()
