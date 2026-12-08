"""保存原图的可见层级证据，字段映射只改变其名称和位置。"""

import hashlib
import json
import re
from pathlib import Path

from config import settings
from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path


def _isolated_heading_at_figure_top(line, figures, lines):
    _, top, _, bottom = line.bbox
    height = bottom - top
    return any(abs(box[1] - top) * 2 <= height and box[3] - bottom >= 2 * height for box in figures) and not any(
        other is not line and other.confidence >= .95 and other.bbox[1] < bottom and other.bbox[3] > top
        for other in lines
    )


def image_only_headings(image, lines, detections, mappings, values, field_paths=()):
    """无文字参数的蓝色图片二级也保留；必须有一级上下文、同级样式及下方图片。"""
    from features.product_detail.visual_attachment_service import (
        _bound_primary_lines, _bound_same_named_secondary, _box, _heading_above_image, _is_blue_heading, _is_image_layout_box,
        _is_primary_heading, _merge_title_fragments, _normalized, _primary_title_bindings,
    )
    has_positions = any("source_position" in rule for rule in mappings)
    available = set(values) | set(field_paths)
    rules = [rule for rule in mappings if rule["target_path"] in available
             and (not has_positions or "source_position" in rule)]
    sources = [(parse_parameter_path(rule["source_path"]), parse_parameter_path(rule["target_path"])) for rule in rules]
    sources = [(source, target) for source, target in sources if len(source) == len(target) == 3]
    parents, known_pairs, names, parameters = {}, set(), set(), set()
    for source, _target in sources:
        parents.setdefault(_normalized(source[0]), (source[0], {source[0]}))
    standard_paths = [parse_parameter_path(path) for path in available]
    standard_paths = [path for path in standard_paths if len(path) == 3]
    for primary, _, _ in standard_paths:
        parents.setdefault(_normalized(primary), (primary, {primary}))
    for source in [*(source for source, _ in sources), *standard_paths]:
        known_pairs.add((_normalized(source[0]), _normalized(source[1])))
        names.update(map(_normalized, source[:2]))
        parameters.add(_normalized(source[2]))
    figures = [_box(item["coordinate"], image.width, image.height) for item in detections if _is_image_layout_box(item)]
    bindings = _primary_title_bindings(available)
    ordered = sorted(_merge_title_fragments(lines, set(bindings)), key=lambda line: (line.bbox[1], line.bbox[0]))
    bound_primary_lines = _bound_primary_lines(image, ordered, detections, bindings)
    peers = [line for line in ordered if line.confidence >= .95 and _normalized(line.text) in names
             and not any(line.bbox[1] < box[3] and line.bbox[3] > box[1] for box in figures)
             and _is_blue_heading(image, line)]
    current, result = "", []
    confirmed_primary = False
    for index, line in enumerate(ordered):
        norm = _normalized(line.text)
        if line.confidence < .95:
            continue
        above = _heading_above_image(image, line, figures, peers)
        if not above and (norm != current or not confirmed_primary):
            continue
        blue = _is_blue_heading(image, line)
        if above:
            if tuple(line.bbox) in bound_primary_lines:
                parents.setdefault(norm, (line.text.strip(), {bindings[norm]}))
                current, confirmed_primary = norm, True
                continue
            if norm in parents and (not blue or not current or norm != current):
                current, confirmed_primary = norm, _is_primary_heading(image, line, detections)
                continue
        if not current or not blue or (current, norm) in known_pairs or (norm in parameters and norm not in names):
            continue
        height = line.bbox[3] - line.bbox[1]
        same_style = [peer for peer in peers if peer is not line and abs(peer.bbox[0] - line.bbox[0]) <= height
                      and .8 * height <= peer.bbox[3] - peer.bbox[1] <= 1.25 * height]
        if not same_style:
            continue
        # 部分模型把整行标题吞进图片框，上沿独立的同名二级仍可确认。
        if not above and (not any(peer.bbox[1] > line.bbox[3] for peer in same_style)
                          or not _isolated_heading_at_figure_top(line, figures, ordered)):
            continue
        end = next((other.bbox[1] for other in ordered[index + 1:]
                    if other.confidence >= .95 and (_normalized(other.text) in names
                                                   or tuple(other.bbox) in bound_primary_lines)
                    and _heading_above_image(image, other, figures, peers)), image.height)
        # 已通过上沿标题验证时，模型框允许比标题早几像素开始，不能再按框顶拒绝。
        if not any(box[1] < end and box[3] > line.bbox[3] for box in figures):
            continue
        original, _ = parents[current]
        source = (original, line.text.strip())
        primary = bindings.get(current) or original
        secondary = _bound_same_named_secondary(*source, primary, bindings) or source[1]
        result.append((line, source, serialize_parameter_path((primary, secondary))))
    return result


def recognize_source_structure(image, lines, detections, mapping_records, values, field_paths=()):
    from features.product_detail.visual_attachment_service import (
        _box, _heading_above_image, _is_image_layout_box, _merge_title_fragments,
        _normalized, _table_row_evidence,
    )

    sources = {}
    has_sku_positions = any("source_position" in record for record in mapping_records)
    for record in mapping_records:
        if record["target_path"] not in values or (has_sku_positions and "source_position" not in record):
            continue
        source = parse_parameter_path(record["source_path"])
        if len(source) == 3:
            sources.setdefault(source, set()).add(record["target_path"])
    primary_names = {_normalized(p[0]): p[0] for p in sources}
    secondary_names = {(_normalized(p[0]), _normalized(p[1])): p[1] for p in sources}
    for key in values:
        path = parse_parameter_path(key)
        if len(path) == 3:
            primary, secondary = map(_normalized, path[:2])
            primary_names.setdefault(primary, path[0])
            secondary_names.setdefault((primary, secondary), path[1])
    figures = [_box(item["coordinate"], image.width, image.height) for item in detections if _is_image_layout_box(item)]
    titles = set(primary_names) | {key[1] for key in secondary_names}
    ordered = sorted(_merge_title_fragments(lines, titles), key=lambda line: (line.bbox[1], line.bbox[0]))
    peers = [line for line in ordered if _normalized(line.text) in titles
             and not any(line.bbox[1] < box[3] and line.bbox[3] > box[1] for box in figures)]
    headings = []
    primary = ""
    for line in ordered:
        norm = _normalized(line.text)
        if line.confidence < 0.95 or norm not in titles or not _heading_above_image(image, line, figures, peers):
            continue
        if primary and (primary, norm) in secondary_names:
            path = (primary_names[primary], secondary_names[(primary, norm)])
        elif norm in primary_names:
            primary = norm
            path = (primary_names[norm],)
        else:
            continue
        headings.append((path, line))

    result = {}
    table_rows = _table_row_evidence(lines, values)
    for source, targets in sources.items():
        primary_hits = [line for path, line in headings if path == source[:1]]
        secondary_hits = [line for path, line in headings if path == source[:2]]
        uncertain_title = any(_normalized(line.text) == _normalized(source[1]) and line.confidence < 0.95 for line in ordered)
        if source[0] == source[1] and primary_hits and not uncertain_title:
            result[serialize_parameter_path(source[:2])] = bool(secondary_hits)
        if source[1] != source[2]:
            continue
        hits = secondary_hits or (primary_hits if source[0] == source[1] else [])
        if not hits:
            continue
        title = hits[0]
        end = min((line.bbox[1] for path, line in headings
                   if line.bbox[1] > title.bbox[1] and path != source[:2]), default=image.height)
        content = [line for line in ordered if title.bbox[3] <= line.bbox[1] < end
                   and not any(line.bbox[1] < box[3] and line.bbox[3] > box[1] for box in figures)]
        labels = [line for line in content if _normalized(re.split(r"[:：]", line.text, maxsplit=1)[0]) == _normalized(source[2])]
        if labels:
            if all(line.confidence >= 0.95 for line in labels):
                result[serialize_parameter_path(source)] = True
        elif len(targets) == 1:
            target = next(iter(targets))
            value = re.sub(r"\s+", "", values.get(target, ""))
            text = re.sub(r"\s+", "", "".join(line.text for line in content if line.confidence >= 0.95))
            if (value and value in text) or any(row["field_path"] == target and title.bbox[3] <= row["coordinate"][1] < end for row in table_rows):
                result[serialize_parameter_path(source)] = False
    image_titles = image_only_headings(image, lines, detections, mapping_records, values, field_paths)
    visible_titles = [(path, line) for path, line in headings if len(path) == 2]
    visible_titles.extend((source, line) for line, source, _anchor in image_titles)
    ordered_result = {serialize_parameter_path(path): True for path, line in
                      sorted(visible_titles, key=lambda item: item[1].bbox[1])}
    ordered_result.update(result)
    return ordered_result


def mapped_source_structure(structure, mappings, field_paths=(), leading_headings=None):
    from features.product_detail.visual_attachment_service import _bound_same_named_secondary, _normalized, _primary_title_bindings

    original_structure = structure
    structure = {key.casefold(): value for key, value in structure.items()}
    candidates = {}
    has_sku_positions = any("source_position" in record for record in mappings)
    for record in mappings:
        if has_sku_positions and "source_position" not in record:
            continue
        source, target = parse_parameter_path(record["source_path"]), parse_parameter_path(record["target_path"])
        if len(source) != 3 or len(target) != 3:
            continue
        for level in (2, 3):
            key = serialize_parameter_path(source[:level]).casefold()
            if key in structure:
                candidates.setdefault(serialize_parameter_path(target[:level]), set()).add(structure[key])
    # 纯图片二级没有三级文字映射：只映射唯一的一级，保留原图二级名称。
    eligible = [rule for rule in mappings if not has_sku_positions or "source_position" in rule]
    field_paths = tuple(field_paths)
    current_secondaries = {tuple(part.casefold() for part in parts[:2]): serialize_parameter_path(parts[:2])
                           for path in field_paths if len(parts := parse_parameter_path(path)) >= 2}
    current_primaries = {parse_parameter_path(path)[0].casefold(): parse_parameter_path(path)[0]
                         for path in field_paths}
    bindings = _primary_title_bindings(field_paths)

    def unmapped_parent(title):
        return current_primaries.get(title.casefold()) or bindings.get(_normalized(title)) or (title if not mappings else "")

    def image_group(source, primary):
        return primary, _bound_same_named_secondary(*source, primary, bindings) or source[1]

    for key, visible in original_structure.items():
        source = parse_parameter_path(key)
        if visible is not True or len(source) != 2:
            continue
        source_key = tuple(part.casefold() for part in source)
        if any(
                tuple(part.casefold() for part in parse_parameter_path(rule["source_path"])[:2]) ==
                source_key for rule in eligible):
            continue
        if target := current_secondaries.get(source_key):
            candidates.setdefault(target, set()).add(True)
            continue
        parents = {parse_parameter_path(rule["target_path"])[0] for rule in eligible
                   if parse_parameter_path(rule["source_path"])[0].casefold() == source[0].casefold()}
        # 原图已使用当前标准一级时，纯图片二级不依赖历史文字字段映射。
        if not parents and (parent := unmapped_parent(source[0])):
            parents = {parent}
        if len(parents) == 1:
            candidates.setdefault(serialize_parameter_path(image_group(source, next(iter(parents)))), set()).add(True)
    # 原图标题的出现顺序也随映射保留，纯图片分组据此插入相邻文字分组之间。
    order, seen_primaries, leading = {}, set(), []
    for index, key in enumerate(original_structure):
        source = parse_parameter_path(key)
        targets = [parse_parameter_path(rule["target_path"])[:len(source)] for rule in eligible
                   if tuple(part.casefold() for part in parse_parameter_path(rule["source_path"])[:len(source)]) ==
                   tuple(part.casefold() for part in source)]
        if not targets and len(source) == 2:
            if target := current_secondaries.get(tuple(part.casefold() for part in source)):
                targets = [parse_parameter_path(target)]
            else:
                targets = [image_group(source, parse_parameter_path(rule["target_path"])[0]) for rule in eligible
                           if parse_parameter_path(rule["source_path"])[0].casefold() == source[0].casefold()]
            if not targets and (parent := unmapped_parent(source[0])):
                targets = [image_group(source, parent)]
        for target in targets:
            order.setdefault(serialize_parameter_path(target), index)
        if len(source) == 2 and original_structure[key] is True and source[0].casefold() not in seen_primaries:
            seen_primaries.add(source[0].casefold())
            if source[0].casefold() == source[1].casefold():
                leading.extend(serialize_parameter_path(target) for target in targets
                               if len(target) == 2 and target[0].casefold() == target[1].casefold())
    # 合并映射给出矛盾证据时保留展示，交人工确认。
    paths = [path for path in sorted(candidates, key=lambda path: order.get(path, len(order))) if len(candidates[path]) == 1]
    # 原一级的首个可见二级与其同名时，图片总览紧随映射后的一级，其余分组相对顺序不变。
    for path in leading:
        if path in paths:
            index = next(i for i, item in enumerate(paths) if parse_parameter_path(item)[0] == parse_parameter_path(path)[0])
            paths.remove(path)
            paths.insert(index, path)
    if leading_headings is not None:
        leading_headings[:] = list(dict.fromkeys(path for path in leading
                                                if path in paths and candidates[path] == {True}))
    return {path: next(iter(candidates[path])) for path in paths}


def _signature(rows):
    payload = sorted((row.source_task_id, row.source_path, row.parameter_value or "", row.position) for row in rows)
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def _evidence_path(sku):
    from .data_source import tasks_dir
    return tasks_dir() / "temp" / "source-structure" / (hashlib.sha256(sku.encode()).hexdigest() + ".json")


def save_source_structure(sku, rows, manifest, *, image_path=""):
    if not rows or not manifest.get("source_path") or "source_structure" not in manifest:
        return
    path = _evidence_path(sku)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"catalog_signature": _signature(rows), "source_path": manifest["source_path"], "image_path": image_path,
        "source_sha256": hashlib.sha256(Path(manifest["source_path"]).read_bytes()).hexdigest(),
        "structure": manifest["source_structure"]}, ensure_ascii=False), encoding="utf-8")


def load_source_structure(sku, rows):
    try:
        evidence = json.loads(_evidence_path(sku).read_text(encoding="utf-8"))
        if (evidence["catalog_signature"] == _signature(rows)
                and evidence["source_sha256"] == hashlib.sha256(Path(evidence["source_path"]).read_bytes()).hexdigest()):
            return evidence["structure"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}
