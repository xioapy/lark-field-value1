"""飞书视图为基线，仅叠加明确保存的位置覆盖。"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict

from sqlalchemy.dialects.sqlite import insert

from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path
from schemas.task import ProductDetailOrderSettings

IMAGE_PREFIX = "图片｜"
KINDS = {"primary": 1, "secondary": 2, "field": 3}


def scope_key(scope, state, record):
    if scope == "global":
        parts = [scope]
    elif scope == "minor":
        if len(record.get("category") or []) != 2 or not all(record["category"]):
            raise ValueError("请先指定 SKU 的大类和小类")
        parts = [scope, *record["category"]]
    elif scope == "sku":
        parts = [scope, state["base_token"], state["table_id"], record["record_id"]]
    else:
        raise ValueError("无效的排序范围")
    return json.dumps(parts, ensure_ascii=False)


def load(db, key):
    row = db.get(ProductDetailOrderSettings, key)
    return {"version": row.version, **json.loads(row.payload_json)} if row else {
        "version": 0, "rules": [], "image_paths": [], "apply_global": None,
    }


def layers(db, state, record):
    result = {"global": load(db, scope_key("global", state, record))}
    result["minor"] = (load(db, scope_key("minor", state, record))
                       if len(record.get("category") or []) == 2 and all(record["category"])
                       else {"version": 0, "rules": [], "image_paths": [], "apply_global": None})
    result["sku"] = load(db, scope_key("sku", state, record))
    return result


def image_paths(settings):
    return list(dict.fromkeys(path for layer in settings.values() for path in layer.get("image_paths", [])))


def effective_rules(settings):
    enabled = settings["sku"].get("apply_global")
    if enabled is None:
        enabled = settings["minor"].get("apply_global")
    result = []
    for scope in ("global", "minor", "sku"):
        if scope == "global" and enabled is False:
            continue
        for rule in settings[scope].get("rules", []):
            if not rule.get("enabled", True):
                continue
            identity = (rule["kind"], rule["path"], rule.get("asset_id", ""))
            result = [old for old in result if (old["kind"], old["path"], old.get("asset_id", "")) != identity]
            result.append({**rule, "scope": scope})
    return result


def _path(value):
    return serialize_parameter_path(parse_parameter_path(value))


def _after_own_primary(placement, target, path):
    return placement == "after" and target == path[:1]


def validate(payload, scope, record, columns, previous=None):
    paths = list(dict.fromkeys(_path(path) for path in payload.get("image_paths", [])))
    if len(paths) > 100 or any(len(parse_parameter_path(path)) > 3 for path in paths):
        raise ValueError("图片字段最多100个，路径必须为一级、二级或三级")
    known = set(columns) | set(paths) | {a["anchor"] for a in record.get("assets", []) if a.get("anchor")}
    known |= {serialize_parameter_path(parse_parameter_path(path)[:level]) for path in list(known) for level in (1, 2)}
    pictures = set(paths) | {a["anchor"] for a in record.get("assets", []) if a.get("anchor")}
    rules, identities = [], set()
    if len(payload.get("rules", [])) > 500:
        raise ValueError("排序规则最多500条")
    for raw in payload.get("rules", []):
        if any({**raw, "enabled": True} == {"target_asset_id": "", **old, "enabled": True}
               for old in (previous or {}).get("rules", [])):
            identity = (raw["kind"], raw["path"], raw.get("asset_id", ""))
            if identity in identities:
                raise ValueError("同一排序对象只能保存一个位置")
            identities.add(identity)
            rules.append(dict(raw))
            continue
        kind, path = raw["kind"], _path(raw["path"])
        target = _path(raw["target"]) if raw.get("target") else ""
        placement = raw["placement"]
        parts = parse_parameter_path(path)
        if kind not in {*KINDS, "image"} or (kind in KINDS and len(parts) != KINDS[kind]):
            raise ValueError("排序对象的路径层级不正确")
        if path not in known:
            raise ValueError(f"排序对象不存在，请先增加图片字段：{path}")
        if placement not in {"before", "after", "start", "end"}:
            raise ValueError("无效的插入位置")
        if scope == "global" and (kind == "field" or not any(
                parse_parameter_path(image)[:len(parts)] == parts for image in pictures)):
            raise ValueError("全局范围仅保存图片位置及含图片的一级、二级顺序")
        asset_id = raw.get("asset_id") or ""
        target_asset_id = raw.get("target_asset_id") or ""
        if target_asset_id and kind != "image":
            raise ValueError("只有图片可以引用参照图片")
        if asset_id and (scope != "sku" or kind != "image" or not any(
                a["id"] == asset_id and a.get("anchor") == path for a in record.get("assets", []))):
            raise ValueError("单张图片只能在当前 SKU 范围调整")
        if kind == "image":
            if path not in pictures:
                raise ValueError("请选择已有或新增的图片字段")
            if target_asset_id:
                if scope != "sku" or not asset_id or placement not in {"before", "after"} or target_asset_id == asset_id or not any(
                        a["id"] == target_asset_id and a.get("anchor") == path for a in record.get("assets", [])):
                    raise ValueError("同字段图片顺序请选择当前 SKU 的另一张图片")
                target = path
            elif placement in {"before", "after"} and not _after_own_primary(
                    placement, parse_parameter_path(target) if target else (), parts):
                if target not in columns or len(parse_parameter_path(target)) != 3:
                    raise ValueError("图片前后位置必须选择一个标准参数字段")
                # 图片归属独立保存；这里仅在所属一级内安排位置。
                if parse_parameter_path(target)[0] != parts[0]:
                    raise ValueError("图片不能跨一级排序，请先修改图片归属")
            else:
                target = target or serialize_parameter_path(parts[:min(2, len(parts))])
                if len(parse_parameter_path(target)) > 2 or parse_parameter_path(target)[0] != parts[0]:
                    raise ValueError("标题后或末尾位置请选择所属一级下的标题")
                if target not in known:
                    raise ValueError("图片插入标题不存在")
        elif placement in {"before", "after"}:
            other = parse_parameter_path(target) if target else ()
            if target not in known or len(other) != len(parts) or parts[:-1] != other[:-1] or path == target:
                raise ValueError("请选择同层级、同父标题的其他字段作为位置")
        identity = (kind, path, asset_id)
        if identity in identities:
            raise ValueError("同一排序对象只能保存一个位置")
        identities.add(identity)
        rules.append({"kind": kind, "path": path, "target": target,
                      "placement": placement, "asset_id": asset_id, "target_asset_id": target_asset_id,
                      "enabled": raw.get("enabled", True)})
    graph = {}
    for rule in rules:
        if not rule.get("enabled", True) or rule["placement"] not in {"before", "after"}:
            continue
        if rule["kind"] == "image" and not rule.get("target_asset_id"):
            continue
        left = (rule["kind"], rule.get("asset_id") or rule["path"])
        right = (rule["kind"], rule.get("target_asset_id") or rule["target"])
        if rule["placement"] == "after":
            left, right = right, left
        graph.setdefault(left, set()).add(right)
        graph.setdefault(right, set())
    while graph:
        incoming = {node for children in graph.values() for node in children}
        roots = set(graph) - incoming
        if not roots:
            raise ValueError("位置规则互相矛盾形成循环，请修改后再预览")
        graph = {node: children for node, children in graph.items() if node not in roots}
    return {"rules": rules, "image_paths": paths, "apply_global": payload.get("apply_global")}


def save(db, key, version, payload):
    values = {"version": version + 1, "payload_json": json.dumps(payload, ensure_ascii=False)}
    if version == 0:
        changed = db.execute(insert(ProductDetailOrderSettings).values(scope_key=key, **values)
                             .on_conflict_do_nothing()).rowcount
    else:
        changed = db.query(ProductDetailOrderSettings).filter_by(scope_key=key, version=version).update(values)
    if not changed:
        db.rollback()
        raise ValueError("排序设置已被更新，请重新打开后编辑")


def view_paths(names, columns, assets):
    """只把参数和输入图片列投影进布局；不改变隐藏字段是否参与生成。"""
    available = set(columns)
    pictures = {asset["anchor"] for asset in assets if asset.get("anchor")}
    field_images = {asset.get("field_name"): asset["anchor"] for asset in assets if asset.get("anchor")}
    result = []
    for name in names:
        if name in field_images:
            path = field_images[name]
        elif name.startswith(IMAGE_PREFIX):
            try:
                path = _path(name.removeprefix(IMAGE_PREFIX))
            except ValueError:
                continue
            if len(parse_parameter_path(path)) > 3:
                continue
        else:
            try:
                path = _path(name)
            except ValueError:
                continue
            if path not in available:
                continue
        if len(parse_parameter_path(path)) == 1:
            parts = parse_parameter_path(path)
            path = serialize_parameter_path((parts[0], parts[0]))
        if path not in result:
            result.append(path)
    return result


def _grouped(paths):
    groups = {}
    for path in paths:
        parts = parse_parameter_path(path)
        groups.setdefault(parts[0], {}).setdefault(parts[:2], []).append(path)
    return list(dict.fromkeys(path for sections in groups.values() for fields in sections.values() for path in fields))


def visible_source_headings(record):
    structure = record.get("source_structure") or {}
    return [path for path in record.get("source_heading_order", structure)
            if structure.get(path) is True and len(parse_parameter_path(path)) == 2]


def place_source_image_sections(paths, headings, image_sections, text_sections, overridden=()):
    """纯图片二级紧随原图中的上个二级，使用映射后的分组定位。"""
    pictures = {parts for path in image_sections if len(parts := parse_parameter_path(path)) == 2}
    if not pictures or not headings:
        return paths, set()
    groups = {}
    for path in paths:
        groups.setdefault(parse_parameter_path(path)[:2], []).append(path)
    ordered = list(groups)
    visible_sections = text_sections | pictures
    fixed = set(overridden)
    previous = {}
    placed = set()
    for heading in headings:
        parts = parse_parameter_path(heading)
        if len(parts) != 2 or parts not in groups or parts not in visible_sections:
            continue
        primary = parts[0]
        if (parts in pictures and parts not in text_sections and heading not in fixed
                and (anchor := previous.get(primary)) is not None and anchor != parts):
            ordered.remove(parts)
            ordered.insert(ordered.index(anchor) + 1, parts)
            placed.add(heading)
        previous[primary] = parts
    return [path for parts in ordered for path in groups[parts]], placed


def _visible_picture_columns(names, assets):
    columns = {}
    for asset in assets:
        field = asset.get("field_name")
        if field not in names:
            field = IMAGE_PREFIX + asset["anchor"]
        if field in names:
            columns.setdefault(field, []).append(asset)
    return columns


def _column_image_positions(record, names, columns, pictures, with_text):
    values = {**record.get("values", {}), **record.get("mapped_body_values", {})}
    text_fields = (set(columns) & set(values)) - set(record.get("colored_paths", ()))
    view_text = {}
    for name in names:
        try:
            path = _path(name)
        except ValueError:
            continue
        if path in text_fields:
            view_text[name] = path
    previous = None
    following = {}
    next_field = None
    for name in reversed(names):
        if name in view_text:
            next_field = view_text[name]
        following[name] = next_field
    positions, native_starts = [], set()
    earlier_pictures = set()
    picture_counts = {}
    for assets in pictures.values():
        for anchor in {a["anchor"] for a in assets}:
            picture_counts[anchor] = picture_counts.get(anchor, 0) + 1
    for name in names:
        if name in view_text:
            previous = view_text[name]
            earlier_pictures.clear()
        for asset in pictures.get(name, ()):
            anchor = asset["anchor"]
            parts = parse_parameter_path(anchor)
            next_name = following[name]
            before = parse_parameter_path(previous) if previous else ()
            after = parse_parameter_path(next_name) if next_name else ()
            single_column = picture_counts[anchor] == 1
            earlier_in_primary = any(path[0] == parts[0] and path != parts and
                                     (len(path) > 1 or path[0] not in native_starts) for path in earlier_pictures)
            earlier_pictures.add(parts)
            if (single_column and len(parts) == 1 and before[:1] != parts and after[:1] == parts
                    and not earlier_in_primary):
                native_starts.add(anchor)
                continue
            if (single_column and len(parts) == 2 and before[:2] != parts and after[:2] == parts
                    and not earlier_in_primary):
                continue
            if (single_column and len(parts) == 2 and parts not in with_text and before[:2] != after[:2]
                    and parts[:1] in {before[:1], after[:1]}):
                continue
            target = previous or next_name
            if target:
                rule = {"kind": "image", "path": anchor, "target": target,
                        "placement": "after" if previous else "before", "scope": "view"}
                if not single_column:
                    rule["asset_id"] = asset["id"]
                if rule not in positions:
                    positions.append(rule)
    return positions, native_starts


def place_written_picture_columns(names, layouts, pictures, captions):
    """按审核图安置刚写回的图片列，其他列沿用当前视图相对顺序。"""
    fields = {}
    for name in names:
        try:
            path = _path(name)
        except ValueError:
            continue
        if len(parse_parameter_path(path)) == 3 and not name.startswith((IMAGE_PREFIX, "图注｜")):
            fields[path] = name
    index_by_path = {path: index for index, path in enumerate(fields)}
    before, after, predecessors = defaultdict(set), defaultdict(set), defaultdict(set)
    in_layout = {}
    for layout in layouts:
        previous_fields, previous_images = set(), set()
        for kind, key in layout:
            if kind == "parameter" and key in index_by_path:
                previous_fields.add(index_by_path[key])
                for image in previous_images:
                    after[image].add(index_by_path[key])
            elif kind == "image" and key in pictures and key not in previous_images:
                predecessors[key].update(previous_images)
                before[key].update(previous_fields)
                previous_images.add(key)
                in_layout[key] = None
    slots = {}
    for picture in in_layout:
        low = max(before[picture], default=-1) + 1
        high = min(after[picture], default=len(fields))
        if low <= high and (before[picture] or after[picture]):
            slots[picture] = high if after[picture] else low
    conflicting = set()
    for picture, earlier in predecessors.items():
        for other in earlier:
            if picture in slots and other in slots and (slots[other] > slots[picture] or picture in predecessors[other]):
                conflicting.update((picture, other))
    groups = defaultdict(list)
    for picture, slot in slots.items():
        if picture not in conflicting:
            groups[slot].append(picture)
    ordered_groups = {}
    for slot, group in groups.items():
        remaining = group.copy()
        order = []
        while remaining:
            first = next((picture for picture in remaining if predecessors[picture].isdisjoint(remaining)), None)
            if first is None:
                break
            remaining.remove(first)
            order.append(first)
        if not remaining:
            ordered_groups[slot] = order
    moved = {field for group in ordered_groups.values() for image in group for field in (image, captions.get(image)) if field}
    result = [name for name in names if name not in moved]
    parameters = list(fields.values())
    for slot, group in sorted(ordered_groups.items(), reverse=True):
        last = slot == len(parameters)
        index = result.index(parameters[slot - 1 if last else slot]) + last
        result[index:index] = [name for picture in group for name in (picture, captions.get(picture)) if name]
    return result


def resolve(record, columns, settings):
    from .crop_policy import text_sections

    source_assets = record.get("assets")
    if source_assets is None:
        source_assets = [{"anchor": path, "field_name": IMAGE_PREFIX + path, "decision": "keep"}
                         for path in record.get("attachments") or record.get("source_attachments") or {}]
    assets = [a for a in source_assets if a.get("anchor") and a.get("decision") not in {"exclude", "use_existing"}]
    names = record.get("view_fields", [])
    from_view = record.get("image_order_from_view")
    pictures = _visible_picture_columns(names, assets) if from_view else {}
    visible_anchors = {asset["anchor"] for matches in pictures.values() for asset in matches}
    active_names = [name for name in names if not name.startswith(IMAGE_PREFIX) or name in pictures] if from_view else names
    baseline = view_paths(active_names, columns, assets)
    paths = _grouped([*baseline, *columns, *record.get("values", {})])
    picture_paths = []
    for asset in assets:
        parts = parse_parameter_path(asset["anchor"])
        heading = serialize_parameter_path(parts[:2] if len(parts) > 1 else (parts[0], parts[0]))
        if not any(parse_parameter_path(path)[:2] == parse_parameter_path(heading) for path in paths):
            paths.append(heading)
        picture_paths.append(asset["anchor"])
    paths = _grouped(paths)
    baseline_sections = {parse_parameter_path(path)[:2] for path in baseline}
    with_text = text_sections(record)
    leading = list(dict.fromkeys(
        asset["anchor"] for asset in sorted(assets, key=lambda asset: (asset.get("source_box") or [0, 0])[1])
        if asset.get("decision") == "keep" and len(parts := parse_parameter_path(asset["anchor"])) == 2
        and parts not in baseline_sections and parts not in with_text
        and (parts[0].casefold() == parts[1].casefold()
             or (parts[0] == "技术参数" and asset.get("source_leading_image")))
    ))
    for heading in reversed(leading):
        primary = parse_parameter_path(heading)[0]
        index = next(i for i, path in enumerate(paths) if parse_parameter_path(path)[0] == primary)
        paths = [*paths[:index], heading, *(path for path in paths[index:] if path != heading)]
    rules = effective_rules(settings)
    warnings, positions = [], []
    for rule in rules:
        if rule["kind"] == "image":
            if rule["path"] in visible_anchors:
                continue
            if rule.get("asset_id") and not any(asset.get("id") == rule["asset_id"] for asset in assets):
                if rule["path"] in picture_paths:
                    warnings.append(f"单张图片排序待确认：{rule['path']} 的图片身份已变化，请重新选择")
            if rule.get("target") and _after_own_primary(
                    rule["placement"], parse_parameter_path(rule["target"]), parse_parameter_path(rule["path"])):
                positions.append({**rule, "placement": "start"})
            else:
                positions.append(rule)
            continue
        parts = parse_parameter_path(rule["path"])
        block = [path for path in paths if parse_parameter_path(path)[:len(parts)] == parts]
        if not block:
            continue
        remaining = [path for path in paths if path not in block]
        target = parse_parameter_path(rule["target"]) if rule["target"] else ()
        if rule["placement"] in {"before", "after"}:
            indices = [i for i, path in enumerate(remaining) if parse_parameter_path(path)[:len(target)] == target]
            if not indices:
                warnings.append(f"排序位置待确认：{rule['path']} 的参照 {rule['target']} 不存在")
                continue
            index = min(indices) if rule["placement"] == "before" else max(indices) + 1
        else:
            siblings = [i for i, path in enumerate(remaining) if parse_parameter_path(path)[:len(parts)-1] == parts[:-1]]
            index = (min(siblings) if rule["placement"] == "start" else max(siblings) + 1) if siblings else len(remaining)
        paths = remaining[:index] + block + remaining[index:]
    paths, source_placed = place_source_image_sections(
        paths, visible_source_headings(record), picture_paths,
        with_text, visible_anchors | {rule["path"] for rule in rules if rule["kind"] == "secondary"},
    )
    for heading in dict.fromkeys(picture_paths):
        parts = parse_parameter_path(heading)
        if len(parts) == 1:
            located = any(parse_parameter_path(path)[0] == parts[0] for path in [*baseline, *columns])
            located |= any(rule["path"] == heading for rule in rules)
            if not located:
                warnings.append(f"图片排序位置待确认：{heading}，请指定插入位置")
            continue
        if len(parts) != 2 or any(len(parse_parameter_path(path)) == 3 and parse_parameter_path(path)[:2] == parts for path in columns):
            continue
        located = any(parse_parameter_path(path)[:2] == parts for path in baseline)
        located |= heading in source_placed or heading in leading or any(rule["path"] == heading or (rule["kind"] == "primary" and rule["path"] == parts[0]) for rule in rules)
        if not located:
            warnings.append(f"图片排序位置待确认：{heading}，请指定插入位置")
    # 可见的附件列也能精确决定二级内的图片位置。
    explicit = {rule["path"] for rule in positions}
    view_pictures = []
    for name in active_names:
        if name.startswith(IMAGE_PREFIX):
            try:
                heading = _path(name.removeprefix(IMAGE_PREFIX))
                if len(parse_parameter_path(heading)) <= 3:
                    view_pictures.append(heading)
            except ValueError:
                continue
    for heading in dict.fromkeys([*picture_paths, *view_pictures]):
        if heading in explicit or heading in visible_anchors:
            continue
        field_name = next((a.get("field_name") for a in assets if a["anchor"] == heading and a.get("field_name") in names), None)
        if field_name is None and IMAGE_PREFIX + heading in names:
            field_name = IMAGE_PREFIX + heading
        if field_name:
            position = names.index(field_name)
            size = min(2, len(parse_parameter_path(heading)))
            following = [path for path in names[position + 1:] if path in columns and
                         parse_parameter_path(path)[:size] == parse_parameter_path(heading)[:size]]
            if following:
                previous = [path for path in names[:position] if path in columns and
                            parse_parameter_path(path)[:size] == parse_parameter_path(heading)[:size]]
                if size == 1 and not previous:
                    positions.insert(0, {"kind": "image", "path": heading, "target": heading, "placement": "start", "scope": "view"})
                else:
                    positions.insert(0, {"kind": "image", "path": heading, "target": following[0], "placement": "before", "scope": "view"})
            elif len(parse_parameter_path(heading)) >= 2:
                positions.insert(0, {"kind": "image", "path": heading, "target": serialize_parameter_path(parse_parameter_path(heading)[:2]),
                                     "placement": "end", "scope": "view"})
    view_positions, native_starts = _column_image_positions(record, names, columns, pictures, with_text)
    for primary in native_starts:
        placeholder = serialize_parameter_path((primary, primary))
        if placeholder not in picture_paths and any(
                parse_parameter_path(path)[:1] == (primary,) and path != placeholder for path in paths):
            # The primary image belongs to the first real section's pagination block.
            paths = [path for path in paths if path != placeholder]
    return paths, [*positions, *view_positions], list(dict.fromkeys(warnings))


def freeze(db, state, record):
    from .batch_service import _included_assets
    record["order_settings"] = layers(db, state, record)
    record["order_image_paths"] = image_paths(record["order_settings"])
    record["view_fields"] = list(state.get("view_fields", record.get("view_fields", [])))
    record["view_ordered"] = True
    record["image_order_from_view"] = True
    record["order_columns"] = list(state["columns"])
    ordered_record = {**record, "assets": list(_included_assets(record))} if "assets" in record else record
    paths, _, warnings = resolve(ordered_record, state["columns"], record["order_settings"])
    record["ordered_paths"], record["order_issues"] = paths, warnings


def arrange_images(product, template, record, positions):
    """用仅存在于渲染内存的图片行插入，不创建伪造的文字参数或飞书列。"""
    from features.product_detail.models import FieldConfig, SectionConfig
    relatives = [rule for rule in positions if rule.get("target_asset_id")]
    direct = [rule for rule in positions if not rule.get("target_asset_id")]
    defaults = []
    for anchor in dict.fromkeys(rule["path"] for rule in relatives):
        parent = serialize_parameter_path(parse_parameter_path(anchor)[:2])
        base = next((rule for rule in reversed(direct) if rule["path"] == anchor and not rule.get("asset_id")),
                    {"kind": "image", "path": anchor, "target": parent, "placement": "start"})
        defaults.extend({**base, "asset_id": a["id"]} for a in record.get("assets", []) if a.get("anchor") == anchor)
    assignments = {}
    for rule in sorted([*defaults, *direct], key=lambda item: bool(item.get("asset_id"))):
        anchor = rule["path"]
        images = product.attachments.get(anchor, [])
        if rule.get("asset_id"):
            asset = next((a for a in record.get("assets", []) if a["id"] == rule["asset_id"] and a.get("anchor") == anchor), None)
            images = [path for path in images if asset and path in {asset.get("path"), asset.get("device_crop"), asset.get("caption_image")}]
        for path in images:
            assignments[(anchor, path)] = rule
    grouped = {}
    for (anchor, path), rule in assignments.items():
        identity = (anchor, rule["target"], rule["placement"], rule.get("asset_id", ""))
        grouped.setdefault(identity, []).append(path)
    applied = []
    asset_fields = {}
    for index, ((anchor, target, placement, _asset), images) in enumerate(grouped.items()):
        parts = parse_parameter_path(target)
        if len(parts) == 1 and placement in {"start", "end"}:
            if placement == "start" and anchor == target and not _asset:
                continue
            indices = [i for i, item in enumerate(template.sections) if item.primary == parts[0]]
            if indices:
                section = SectionConfig(key=f"@image-section:{index}", primary=parts[0], title=parts[0])
                insertion = min(indices) if placement == "start" else max(indices) + 1
                template.sections.insert(insertion, section)
            else:
                section = None
        else:
            section = next((s for s in template.sections if (s.primary, s.title) == parts[:2]), None)
        if section is None:
            record.setdefault("order_issues", []).append(f"图片排序位置待确认：{anchor} 的参照 {target} 不存在")
            continue
        if placement in {"start", "end"} and anchor == target and not _asset and not section.fields:
            continue
        field_index = next((i for i, field in enumerate(section.fields) if field.key == target), None)
        if placement in {"before", "after"} and field_index is None:
            record.setdefault("order_issues", []).append(f"图片排序位置待确认：{anchor} 的参照 {target} 不存在")
            continue
        key = f"@image-order:{index}"
        insertion = (field_index + (placement == "after")) if field_index is not None and placement in {"before", "after"} else (0 if placement == "start" else len(section.fields))
        # 同一位置的多图沿用源顺序，不因逐条插入反转。
        while insertion < len(section.fields) and section.fields[insertion].key in applied:
            insertion += 1
        section.fields.insert(insertion, FieldConfig(key=key, label=""))
        if _asset:
            asset_fields[_asset] = (section, key)
        applied.append(key)
        product.attachments[key] = images
        product.positioned_image_anchors[key] = anchor
        product.attachments[anchor] = [path for path in product.attachments[anchor] if path not in images]
        for i, field in enumerate(section.fields):
            field.order = i
    # 移走所有图片后，原图片分组不再生成空标题。
    for rule in relatives:
        source = asset_fields.get(rule["asset_id"])
        target = asset_fields.get(rule["target_asset_id"])
        if not source or not target:
            record.setdefault("order_issues", []).append(f"单张图片排序待确认：{rule['path']} 的参照图片不可用")
            continue
        source_section, source_key = source
        target_section, target_key = target
        field = next(field for field in source_section.fields if field.key == source_key)
        source_section.fields.remove(field)
        insertion = next(i for i, field in enumerate(target_section.fields) if field.key == target_key) + (rule["placement"] == "after")
        target_section.fields.insert(insertion, field)
        asset_fields[rule["asset_id"]] = (target_section, source_key)
    for i, section in enumerate(template.sections):
        section.order = i
        for j, field in enumerate(section.fields):
            field.order = j
    return product, template


def signature(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def context(db, task_id, record_id, revision, draft=None):
    import copy
    from . import batch_service as batch
    state = batch.batch_store.metadata(db, task_id)
    records = batch.batch_store.records(db, task_id, [record_id])
    if not records or records[0]["revision"] != revision:
        raise ValueError("SKU 版本已变化，请重新打开排序编辑器")
    record = records[0]
    client = batch.LarkClient()
    view = batch.detail.view_field_order(client, state["request"].get("lark_url", ""),
        state["base_token"], state["table_id"], state.get("view_id") or state.get("color_view_id"))
    state["view_fields"] = view
    freeze(db, state, record)
    settings = record["order_settings"]
    versions = {scope: layer["version"] for scope, layer in settings.items()}
    if draft:
        record["image_order_from_view"] = False
        scope = draft["scope"]
        scope_key(scope, state, record)
        if draft.get("versions") != versions:
            raise ValueError("全局、小类或 SKU 排序已变化，请重新打开后编辑")
        settings = copy.deepcopy(settings)
        settings[scope].update(validate(draft, scope, record, state["columns"], settings[scope]))
        record["order_settings"] = settings
        record["order_image_paths"] = image_paths(settings)
    paths, positions, warnings = resolve(record, state["columns"], settings)
    record["ordered_paths"], record["order_issues"] = paths, warnings
    return state, record, settings, versions, view, paths, positions


def preview(db, task_id, record_id, revision, draft=None):
    from . import batch_service as batch, caption_replacements
    state, record, settings, versions, view, paths, positions = context(db, task_id, record_id, revision, draft)
    template = record.get("template_override") or batch.detail.load_template(db)["template"]
    record["caption_replacements"] = caption_replacements.load(db)
    product, effective, _ = batch._batch_render_input(record, template)
    html = batch.PageRenderer().html(product, effective).html
    nodes = []
    seen = set()
    for path in paths:
        parts = parse_parameter_path(path)
        for level, kind in ((1, "primary"), (2, "secondary"), (3, "field")):
            if len(parts) < level:
                continue
            current = serialize_parameter_path(parts[:level])
            if (kind, current) not in seen:
                seen.add((kind, current))
                nodes.append({"kind": kind, "path": current})
    pictures = list(dict.fromkeys([*(a["anchor"] for a in record["assets"] if a.get("anchor")), *image_paths(settings)]))
    nodes.extend({"kind": "image", "path": path} for path in pictures)
    ordered_visible = _view_order(view, paths, positions, record)
    sign = signature({"revision": revision, "view": view, "new_view": ordered_visible,
                      "versions": versions, "settings": settings})
    return {"settings": settings, "versions": versions, "nodes": nodes,
            "assets": [{"id": a["id"], "anchor": a.get("anchor"), "title": a.get("title")} for a in record["assets"]],
            "html": html, "issues": record.get("order_issues", []), "ordered_paths": paths,
            "view_before": view, "view_after": ordered_visible, "signature": sign,
            "category": record.get("category", []), "revision": revision}


def _view_order(view, paths, positions, record):
    """只替换视图中现有参数/图片的槽位，其余列及隐藏状态保持。"""
    field_images = {a.get("field_name"): a["anchor"] for a in record["assets"] if a.get("anchor")}
    ranked = []
    for offset, name in enumerate(view):
        image = field_images.get(name)
        if not image and name.startswith(IMAGE_PREFIX):
            try:
                image = _path(name.removeprefix(IMAGE_PREFIX))
            except ValueError:
                continue
        if image:
            parts = parse_parameter_path(image)
            indices = [i for i, path in enumerate(paths) if parse_parameter_path(path)[:len(parts)] == parts]
            rank = min(indices, default=len(paths)) - .25
            rule = next((rule for rule in reversed(positions) if rule["path"] == image and not rule.get("asset_id")), None)
            if rule:
                target = parse_parameter_path(rule["target"])
                indices = [i for i, path in enumerate(paths) if parse_parameter_path(path)[:len(target)] == target]
                if indices:
                    rank = min(indices) - .25 if rule["placement"] in {"before", "start"} else max(indices) + .25
        else:
            try:
                normalized = _path(name)
            except ValueError:
                continue
            if normalized not in paths:
                continue
            rank = paths.index(normalized)
        ranked.append((rank, offset, name))
    replacements = iter(name for _, _, name in sorted(ranked))
    relevant = {name for _, _, name in ranked}
    return [next(replacements) if name in relevant else name for name in view]


def reserve(db, task_id, record_id, payload, *, sync_view=False):
    from . import batch_service as batch
    with batch._lock(task_id):
        checked = preview(db, task_id, record_id, payload["revision"], payload)
        if not payload.get("signature") or payload["signature"] != checked["signature"]:
            raise ValueError("预览后字段、视图或排序已变化，请重新预览")
        state, record, settings, versions, view, paths, _ = context(db, task_id, record_id, payload["revision"], payload)
        if view != checked["view_before"] or versions != checked["versions"]:
            raise ValueError("预览后视图或排序已变化，请重新预览")
        if state.get("operation") or not batch._can_edit_template(record):
            raise ValueError("任务正在处理或记录已有写回进度，请完成后再调整排序")
        if checked["issues"]:
            raise ValueError("请先处理排序预览中的待确认位置")
        scope = payload["scope"]
        save(db, scope_key(scope, state, record), versions[scope], {
            key: settings[scope][key] for key in ("rules", "image_paths", "apply_global")})
        # 首次写入取得 SQLite 写锁后再核对全部继承层，避免其他任务抢先更新全局规则。
        db.expire_all()
        latest = layers(db, state, record)
        if any(latest[name]["version"] != value + (name == scope) for name, value in versions.items()):
            db.rollback()
            raise ValueError("全局、小类或 SKU 排序已变化，请重新打开后编辑")
        if sync_view:
            if any(rule.get("asset_id") for rule in effective_rules(settings)):
                raise ValueError("单张图片顺序不能转换为列顺序，请先使用图片字段整体排序")
            client = batch.LarkClient()
            view_id = state.get("view_id") or state.get("color_view_id")
            if not view_id:
                query = batch.detail.parse_qs(batch.detail.urlsplit(state["request"]["lark_url"]).query)
                view_id = query.get("view", [""])[0]
            if not view_id:
                raise ValueError("请使用明确指定视图的链接同步顺序")
            if client.view_visible_fields(state["base_token"], state["table_id"], view_id) != view:
                raise ValueError("飞书视图已被修改，请重新预览")
            client.set_view_visible_fields(state["base_token"], state["table_id"], view_id, checked["view_after"])
            actual = client.view_visible_fields(state["base_token"], state["table_id"], view_id)
            if actual != checked["view_after"]:
                raise ValueError("飞书列顺序尚未核实，请刷新视图后重新预览；本地审核版本未修改")
            state["view_fields"] = actual
        freeze(db, state, record)
        if not sync_view:
            record["image_order_from_view"] = False
        record.update(status="preparing", approved_revision=None, revision=record["revision"] + 1, issues=[])
        state.update(operation="render", operation_ids=[record_id], error="", records=[record])
        batch._save(db, task_id, state, record, selected_only=True)
    return {"accepted": True, "revision": record["revision"], "scope": scope}
