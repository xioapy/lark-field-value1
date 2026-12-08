"""按最终二级顺序选择设备截图或完整区间截图。"""

from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path


def has_parameter_value(value):
    return str(value if value is not None else "").strip() not in {"", "-", "—", "–"}


def text_sections(record):
    values = {**record.get("values", {}), **record.get("mapped_body_values", {})}
    references = record.get("reference_values", {})
    colored = set(record.get("colored_paths", ()))
    return {parts[:2] for path, value in values.items() if path not in colored and value != references.get(path)
            and has_parameter_value(value)
            and len(parts := parse_parameter_path(path)) == 3}


def device_image_sections(record):
    from .order_service import resolve

    empty = {scope: {"rules": []} for scope in ("global", "minor", "sku")}
    paths, _, _ = resolve(record, record.get("order_columns") or record.get("ordered_paths") or list(record.get("values", {})),
                          record.get("order_settings") or empty)
    with_text = text_sections(record)
    sections = list(dict.fromkeys(parse_parameter_path(path)[:2] for path in paths))
    result = set()
    for parts in sections:
        if parts[:1] != ("技术参数",):
            continue
        if parts in with_text:
            break
        if len(parts) == 2 and parts[0] != parts[1]:
            result.add(serialize_parameter_path(parts))
    return result
