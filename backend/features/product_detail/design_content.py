"""Table-name drafts and per-record cell drafts for the design workbench."""

from __future__ import annotations

import hashlib
import io
import json
import math
import time
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps

from components.lark_client import LarkClient
from config import settings
from features.shared.parameter_matcher import cell_text
from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path

from . import batch_service as batch
from .renderer import image_layout_key


def _folder(state):
    return settings.TASKS_DIR / "design-content" / batch._digest([state["base_token"], state["table_id"]])


def _draft_file(state, record_id):
    return _folder(state) / (batch._digest(record_id) + ".json" if record_id else "names.json")


def _display_file(state, record_id):
    return _folder(state) / f"{batch._digest(record_id)}-display.json"


def display_names(state, record_id):
    path = _display_file(state, record_id)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _load(state, record_id):
    path = _draft_file(state, record_id)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _save(state, record_id, draft):
    _write_json(_draft_file(state, record_id), draft)


def _write_json(target, draft):
    target.parent.mkdir(parents=True, exist_ok=True)
    if not draft:
        target.unlink(missing_ok=True)
        return
    temp = target.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


def _source_fields(sample):
    schemas = {batch._name(field): field for field in sample.state["schemas"]}
    parameters, _, _ = batch._parameter_columns(sample.state["schemas"], sample.request)
    fields = {}
    for name, path in parameters:
        field = schemas[name]
        kind = str(field.get("ui_type") or field.get("type", "")).lower()
        if kind in {"text", "number", "1", "2"}:
            fields[path] = (field, "number" if kind in {"number", "2"} else "text")
    return fields


def _image_fields(sample):
    return {batch._name(field): field for field in sample.state["schemas"]
            if batch._is_attachment(field) and batch._name(field).startswith(batch.IMAGE_PREFIX)}


def public(sample):
    state, record = sample.state, sample.record
    with batch._table_lock(state):
        cells = _load(state, record["record_id"])
        names = _load(state, None)
    paths = {path: {"value": cells.get(field["id"], {}).get("value", cell_text(sample.fields.get(batch._name(field)))), "kind": kind}
             for path, (field, kind) in _source_fields(sample).items()}
    images = {name: {"count": len(record["input_attachments"].get(name, [])), "draft": False}
              for name in _image_fields(sample)}
    image_keys = {}
    fields_by_id = {field["id"]: batch._name(field) for field in state["schemas"]}
    layout = batch._attachment_layout(record) or {}
    layout_keys = {target: old for old, target in layout.get("sources", {}).items()}
    for asset in record["assets"]:
        name = asset["field_name"]
        if name not in images:
            continue
        tokens = record["input_attachments"][name]
        index = next((i for i, token in enumerate(tokens) if batch._digest([name, token])[:20] == asset["id"]), None)
        if index is not None:
            key = image_layout_key(asset["path"])
            image_keys[key] = {"field": name, "index": index}
            if asset["path"] in layout_keys:
                image_keys[image_layout_key(layout_keys[asset["path"]])] = {"field": name, "index": index}
    for field_id, cell in cells.items():
        name = fields_by_id.get(field_id)
        if cell["kind"] != "image" or name not in images:
            continue
        images[name]["draft"] = True
        for index, edit in cell["images"].items():
            image_keys[image_layout_key(str(_folder(state) / edit["file"]))] = {"field": name, "index": int(index)}
    return {"values": paths, "images": images, "image_keys": image_keys,
            "names": display_names(state, record["record_id"]), "cell_changes": _cell_changes(cells),
            "cell_signature": _signature(cells, "sku"), "name_signature": _signature(names, "names"),
            "name_changes": [{"before": change["before"], "after": change["after"]}
                             for change in names.get("fields", {}).values()]}


def _cell_changes(cells):
    return [{"field": cell["field"], "before": str(cell["before"]) if cell["kind"] != "image" else f"{len(cell['before'])} 张附件",
             "after": cell["value"] if cell["kind"] != "image" else "、".join(
                 f"第 {int(index) + 1} 张 → {image['name']} · {image['width']} px" for index, image in cell["images"].items())}
            for cell in cells.values()]


def _apply_value(record, path, value):
    record.get("mapped_body_values", {}).pop(path, None)
    record.get("reference_values", {}).pop(path, None)
    record["protected_body_fields"] = list(dict.fromkeys([*record.get("protected_body_fields", ()), path]))
    if value.strip() not in {"", "-", "–", "—"}:
        record["values"][path] = value
    else:
        record["values"].pop(path, None)


def apply(sample, record, edit=None):
    state = sample.state
    with batch._table_lock(state):
        cells = _load(state, record["record_id"])
        names = display_names(state, record["record_id"])
    paths_by_id = {field["id"]: path for path, (field, _) in _source_fields(sample).items()}
    images_by_id = {field["id"]: name for name, field in _image_fields(sample).items()}
    for field_id, cell in cells.items():
        if cell["kind"] != "image":
            path = paths_by_id.get(field_id)
            if not path:
                continue
            _apply_value(record, path, cell["value"])
            continue
        name = images_by_id.get(field_id)
        if not name:
            continue
        anchor = name.removeprefix(batch.IMAGE_PREFIX)
        for index, image_draft in cell["images"].items():
            index = int(index)
            path = str(_folder(state) / image_draft["file"])
            previous = cell["before"][index] if index < len(cell["before"]) else None
            asset = next((asset for asset in record["assets"] if previous and
                          asset["id"] == batch._digest([name, previous])[:20]), None)
            if asset:
                asset.update(path=path, decision="keep", image_error="")
            else:
                asset = dict(id=batch._digest([field_id, index])[:20], path=path, origin="existing", field_name=name,
                             anchor=anchor, title=name, decision="keep", image_error="", score=None,
                             source_box=None, captions=[])
                slot = next((i for i, other in enumerate(record["assets"]) if other["field_name"] == name), len(record["assets"]))
                record["assets"].insert(slot, asset)
    if edit and edit["kind"] == "value" and edit["path"] in _source_fields(sample):
        _apply_value(record, edit["path"], edit["value"])
    if edit and edit["kind"] == "name" and edit["value"].strip():
        path, name = _display_change(sample, edit["path"], edit["value"])
        names[path] = name
    return names


def _display_change(sample, path, value):
    parts = parse_parameter_path(path)
    key = serialize_parameter_path(parts)
    name = value.strip()
    if not name or len(name) > 100 or "\r" in name or "\n" in name:
        raise ValueError("名称需为 1 至 100 个字符")
    if key not in field_paths(sample):
        raise ValueError("该名称没有对应的飞书字段")
    return key, name


def save_display_name(sample, path, value):
    key, name = _display_change(sample, path, value)
    state, record_id = sample.state, sample.record["record_id"]
    with batch._table_lock(state):
        names = display_names(state, record_id)
        if name == parse_parameter_path(key)[-1]:
            names.pop(key, None)
        else:
            names[key] = name
        _write_json(_display_file(state, record_id), names)
    return public(sample)


def field_paths(sample):
    schemas = sample.state["schemas"]
    parameters, _, _ = batch._parameter_columns(schemas, sample.request)
    paths = [path for _, path in parameters]
    for field in schemas:
        name = batch._name(field)
        if name.startswith((batch.IMAGE_PREFIX, batch.CAPTION_PREFIX)):
            paths.append(name.split("｜", 1)[1])
    options = {}
    for path in paths:
        try:
            parts = parse_parameter_path(path)
        except ValueError:
            continue
        for depth in range(1, min(len(parts), 3) + 1):
            options[serialize_parameter_path(parts[:depth])] = parts[:depth]
    return options


def public_names(sample):
    names = _load(sample.state, None)
    return {"paths": field_paths(sample), "names": names.get("names", {}),
            "signature": _signature(names, "names"), "partial": bool(names.get("started")),
            "changes": list(names.get("fields", {}).values())}


def _rename_plan(sample, names, prior):
    state = sample.state
    schemas = state["schemas"]
    parameters, _, _ = batch._parameter_columns(schemas, sample.request)
    paths = dict(parameters)
    updates, occupied, prefixes = {}, {}, {}
    matched_names = set()
    for field in schemas:
        field_id = field["id"]
        actual = batch._name(field)
        old = prior.get(field_id, {}).get("before", actual)
        prefix = next((value for value in (batch.IMAGE_PREFIX, batch.CAPTION_PREFIX) if old.startswith(value)), "")
        path = old.removeprefix(prefix) if prefix else paths.get(actual)
        target = old
        if path:
            try:
                parts = parse_parameter_path(path)
            except ValueError:
                parts = ()
            original_paths = [serialize_parameter_path(parts[:i]) for i in range(1, min(len(parts), 3) + 1)]
            if len(original_paths) == len(parts):
                matched_names.update(names.keys() & set(original_paths))
            renamed = [names.get(key, part) for key, part in zip(original_paths, parts)] if len(parts) <= 3 else list(parts)
            for i in range(1, len(parts) + 1):
                original = parts[:i]
                resulting = tuple(renamed[:i])
                if prefixes.setdefault(resulting, original) != original:
                    raise ValueError(f"名称重名：{' / '.join(resulting)}")
            if renamed != list(parts):
                target = prefix + serialize_parameter_path(renamed)
        if target.casefold() in occupied:
            raise ValueError(f"重名字段：{target}")
        occupied[target.casefold()] = field_id
        if target != old:
            updates[field_id] = {"before": old, "after": target, "type": field["type"]}
    if names.keys() - matched_names:
        raise ValueError("该名称没有对应的飞书字段")
    return updates


def save_name(sample, path, name, *, table_only=False):
    parts = parse_parameter_path(path)
    if len(parts) > 3 or len(name.strip()) > 100 or "\n" in name or "\r" in name:
        raise ValueError("名称需为 1 至 100 个字符")
    state = sample.state
    with batch._table_lock(state):
        prior = _load(state, None)
        if prior.get("started"):
            raise ValueError("已有部分名称写回，请完成原有写回后再修改")
        names = prior.get("names", {})
        key = serialize_parameter_path(parts)
        replacement = parse_parameter_path(serialize_parameter_path([*parts[:-1], name.strip()]))[-1]
        if replacement == parts[-1]:
            names.pop(key, None)
        else:
            names[key] = replacement
        fields = _rename_plan(sample, names, prior.get("fields", {}))
        if names and not fields:
            raise ValueError("该标题没有对应的飞书字段")
        _save(state, None, {"names": names, "fields": fields} if fields else {})
    return public_names(sample) if table_only else public(sample)


def _stage_image(state, source, filename, width):
    with Image.open(io.BytesIO(source)) as raw:
        if raw.format not in {"PNG", "JPEG", "WEBP"} or raw.width * raw.height > batch.PIXEL_LIMIT:
            raise ValueError("请上传符合像素限制的 PNG、JPG 或 WebP 图片")
        image = ImageOps.exif_transpose(raw).convert("RGBA")
        height = max(1, round(image.height * width / image.width))
        if width * height > batch.PIXEL_LIMIT:
            raise ValueError("缩放后的图片超过像素限制")
        data = io.BytesIO()
        image.resize((width, height), Image.Resampling.LANCZOS).save(data, format="PNG")
    if data.tell() > 20 * 1024 * 1024:
        raise ValueError("缩放后的图片超过 20 MB")
    name = batch._digest([hashlib.sha256(source).hexdigest(), width]) + ".png"
    folder = _folder(state)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    if not target.exists():
        temp = target.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temp.write_bytes(data.getvalue())
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    return {"name": filename, "file": name, "width": width}


def save_cell(sample, kind, *, path="", value="", field="", index=0, image_bytes=b"", filename="", width=800):
    state, record = sample.state, sample.record
    record_id = record["record_id"]
    with batch._table_lock(state):
        draft = _load(state, record_id)
        if any(cell.get("desired") is not None for cell in draft.values()):
            raise ValueError("已有待核验的写回，请先重试原有写回")
        if kind == "value":
            if path not in _source_fields(sample):
                raise ValueError("该参数没有可编辑的飞书文本或数字字段")
            schema, cell_kind = _source_fields(sample)[path]
            name = batch._name(schema)
            before = draft.get(schema["id"], {}).get("before", cell_text(sample.fields.get(name)))
            if cell_kind == "number" and value and not math.isfinite(float(value)):
                raise ValueError("请输入有效数字")
            if value == before:
                draft.pop(schema["id"], None)
            else:
                draft[schema["id"]] = {"kind": cell_kind, "field": name, "path": path, "before": before, "value": value}
        else:
            schema = _image_fields(sample).get(field)
            if not schema:
                raise ValueError("该图片没有可编辑的飞书附件字段")
            before = record["input_attachments"].get(field, [])
            if not 0 <= index < max(1, len(before)):
                raise ValueError("所选附件位置已变化，请刷新后核对")
            cell = draft.setdefault(schema["id"], {"kind": "image", "field": field, "before": before, "images": {}})
            if before != cell["before"]:
                raise ValueError("飞书附件已变化，请重新核对")
            cell["images"][str(index)] = _stage_image(state, image_bytes, filename, width)
        _save(state, record_id, draft)
    return public(sample)


def _signature(draft, scope):
    if scope == "names":
        return batch._digest(draft.get("fields", {}))
    return batch._digest({key: {name: value for name, value in cell.items() if name != "desired"}
                          for key, cell in draft.items()})


def publish(sample, scope, signature):
    state, record = sample.state, sample.record
    client = LarkClient()
    base, table, record_id = state["base_token"], state["table_id"], record["record_id"]
    with batch._table_lock(state):
        if signature != _signature(_load(state, None if scope == "names" else record_id), scope):
            raise ValueError("草稿已有更新，请刷新后重新确认")
        if scope == "names":
            _publish_names(client, state)
        else:
            _publish_cells(client, state, record_id, record["sku"])


def publish_names(state, signature):
    with batch._table_lock(state):
        if signature != _signature(_load(state, None), "names"):
            raise ValueError("字段改名清单已有更新，请重新检查")
        _publish_names(LarkClient(), state)


def _publish_names(client, state):
    base, table = state["base_token"], state["table_id"]
    draft = _load(state, None)
    changes = draft.get("fields", {})
    if not changes:
        raise ValueError("没有待写回的名称草稿")
    existing = {field["id"]: field for field in client.list_fields(base, table)}
    all_names = {batch._name(field).casefold(): field_id for field_id, field in existing.items()}
    for field_id, change in changes.items():
        field = existing.get(field_id, {})
        present = batch._name(field)
        if (field.get("type") != change["type"] or present not in {change["before"], change["after"]}
                or (present == change["after"] and not draft.get("started"))):
            raise ValueError(f"飞书字段已变化：{change['before']}")
        if all_names.get(change["after"].casefold(), field_id) != field_id:
            raise ValueError(f"飞书字段重名：{change['after']}")
    draft["started"] = True
    _save(state, None, draft)
    for field_id, change in changes.items():
        if batch._name(existing[field_id]) != change["after"]:
            client.rename_bitable_field(base, table, field_id, change["before"], change["after"])
    confirmed = {field["id"]: batch._name(field) for field in client.list_fields(base, table)}
    if any(confirmed.get(field_id) != change["after"] for field_id, change in changes.items()):
        raise ValueError("部分名称尚未回读确认，请重试写回")
    renames = draft.get("names", {})
    for path in _folder(state).glob("*-display.json"):
        existing_names = json.loads(path.read_text(encoding="utf-8"))
        names = {}
        for key, label in existing_names.items():
            parts = parse_parameter_path(key)
            renamed = [renames.get(serialize_parameter_path(parts[:index + 1]), part) for index, part in enumerate(parts)]
            names[serialize_parameter_path(renamed)] = label
        if names != existing_names:
            _write_json(path, names)
    _save(state, None, {})


def _publish_cells(client, state, record_id, sku):
    base, table = state["base_token"], state["table_id"]
    draft = _load(state, record_id)
    if not draft:
        raise ValueError("没有待写回的 SKU 草稿")
    schemas = {field["id"]: field for field in client.list_fields(base, table)}

    def pending():
        fields = client.get_record(base, table, record_id).get("fields") or {}
        if batch._source_identity(fields, state["request"])["sku"] != sku:
            raise ValueError("飞书记录的 SKU 已发生变化")
        remaining = {}
        for field_id, cell in draft.items():
            field = schemas.get(field_id, {})
            name = batch._name(field)
            kind = str(field.get("ui_type") or field.get("type", "")).lower()
            compatible = {"text": {"text", "1"}, "number": {"number", "2"}, "image": {"attachment", "17"}}
            if kind not in compatible[cell["kind"]]:
                raise ValueError(f"飞书字段已变化：{cell['field']}")
            actual = batch._tokens(fields.get(name)) if cell["kind"] == "image" else cell_text(fields.get(name))
            if "desired" in cell:
                desired = cell["desired"]
                if cell["kind"] == "number":
                    try:
                        if actual and desired is not None and float(actual) == desired:
                            continue
                    except ValueError:
                        pass
                if actual == (desired if desired is not None else ""):
                    continue
            if actual != cell["before"]:
                raise ValueError(f"飞书单元格已变化：{name}")
            remaining[name] = cell
        return remaining

    updates = pending()
    for cell in updates.values():
        if "desired" in cell:
            continue
        value = cell.get("value")
        if cell["kind"] == "image":
            value = list(cell["before"])
            for index, edit in sorted(cell["images"].items(), key=lambda item: int(item[0])):
                token = client.upload_attachment_image(base, _folder(state) / edit["file"])
                value[int(index):int(index) + 1] = [token]
        if cell["kind"] == "number":
            value = float(value) if value else None
        cell["desired"] = value
        _save(state, record_id, draft)
    updates = pending()
    if updates:
        desired = {name: [{"file_token": token} for token in cell["desired"]] if cell["kind"] == "image" else cell["desired"]
                   for name, cell in updates.items()}
        client.update_attachment_fields(base, table, record_id, desired)
        for delay in (0, 1, 2, 4):
            if delay:
                time.sleep(delay)
            if not pending():
                break
        else:
            raise ValueError("部分单元格尚未回读确认，请重试写回")
    _save(state, record_id, {})
