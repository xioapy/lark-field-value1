"""Editable parameter-chart styles, layered over the existing template."""

from __future__ import annotations

import math
import re
import html
import json
from dataclasses import replace

from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path


TEXT = {"font_family": "font", "font_size": (8, 100), "font_weight": (100, 900),
        "letter_spacing": (-5, 30), "line_height": (8, 240), "text_align": ("left", "center", "right"),
        "color": "color"}
PREFIX = {"prefix_mode": ("none", "dot", "square", "dash", "text"),
          "prefix_text": "prefix", "prefix_gap": (0, 100)}
BOX = {"box_width": (0, 800), "x_offset": (0, 360), "space_before": (0, 200), "space_after": (0, 200)}
ROW_LAYOUT = {"flow": ("compact", "full"), "gap": (0, 200), "vertical_gap": (0, 200),
              "horizontal_gap": (0, 200), "max_per_row": (1, 6), "snap": ("start", "center", "end"),
              "align": ("top", "baseline", "center", "bottom")}
PROPERTIES = {
    "canvas": {
        "page_height": (0, 10000), "margin_top": (0, 300), "margin_bottom": (0, 300),
        "margin_left": (0, 300), "margin_right": (0, 300),
        "background_mode": ("auto", "fixed"), "background": "color",
    },
    "title": {**TEXT, **BOX, **PREFIX},
    "section": {**TEXT, **PREFIX, "background": "color", "min_height": (0, 200), "inset": (0, 360),
                "text_inset": (0, 100), "space_before": (0, 200), "space_after": (0, 200),
                "group_after": (0, 200), "first_image_gap": (0, 200)},
    "row": {**BOX, **ROW_LAYOUT, "min_height": (0, 300)},
    "label": {**TEXT, **BOX, **PREFIX},
    "content": {**TEXT, **BOX, **PREFIX, "wrap": ("auto", "single"), "value_mode": ("text", "image"),
                "asset_id": "asset", "image_width": (20, 800)},
    "image": {"space_before": (0, 200), "space_after": (0, 200),
              "device_space_before": (0, 200), "device_space_after": (0, 200)},
    "caption": {**TEXT, "space_before": (0, 200), "space_after": (0, 200), "vertical_gap": (0, 200)},
    "divider": {"placement": ("hidden", "after", "around"), "width": (1, 20), "color": "color",
                "style": ("solid", "dashed", "dotted"), "space_before": (0, 100), "space_after": (0, 100)},
}
CONDITIONAL_ROLES = {"section", "image", "caption", "divider"}


def selector(rule):
    return rule.get("role"), rule.get("path", ""), rule.get("content", "all"), rule.get("position", "any")


def validate_rules(raw):
    if not isinstance(raw, list) or len(raw) > 300:
        raise ValueError("模板最多支持 300 条样式规则")
    rules = {}
    for rule in raw:
        if not isinstance(rule, dict):
            raise ValueError("样式规则格式无效")
        role, path, content, position = selector(rule)
        if not isinstance(role, str) or role not in PROPERTIES or not isinstance(path, str) or len(path) > 1000:
            raise ValueError("样式规则对象无效")
        if path:
            if role == "canvas":
                raise ValueError("画布设置适用于整张参数图")
            path = serialize_parameter_path(parse_parameter_path(path))
        if (content not in ("all", "image", "mixed", "text") or position not in ("any", "before", "after")
                or role not in CONDITIONAL_ROLES and (content != "all" or position != "any")):
            raise ValueError("样式规则的适用条件无效")
        values = rule.get("values")
        if not isinstance(values, dict):
            raise ValueError("缺少样式值")
        if role == "divider" and content == "text" and values.get("placement") == "around":
            raise ValueError("仅文字区块没有可以包围的图片")
        if role == "content" and {"value_mode", "asset_id", "image_width"} & values.keys() and (
                not path or len(parse_parameter_path(path)) != 3):
            raise ValueError("请先选择具体参数字段再设置固定图片")
        if role == "content" and values.get("value_mode") == "image" and not values.get("asset_id"):
            raise ValueError("请为固定图片选择素材")
        for key, value in values.items():
            limit = PROPERTIES[role].get(key)
            if limit == "color":
                valid = isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value)
            elif limit == "asset":
                valid = isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
            elif limit == "font":
                valid = isinstance(value, str) and 0 < len(value) <= 180 and not any(ord(ch) < 32 for ch in value)
            elif limit == "prefix":
                valid = isinstance(value, str) and len(value) <= 40 and not any(ord(ch) < 32 for ch in value)
            elif limit and isinstance(limit[0], str):
                valid = value in limit
            else:
                valid = (limit and type(value) in {int, float} and math.isfinite(value)
                         and limit[0] <= value <= limit[1])
                if valid and key == "max_per_row":
                    valid = value == int(value)
            if not valid:
                raise ValueError(f"样式值超出允许范围：{key}")
        if values:
            rules.setdefault((role, path, content, position), {}).update(values)
    return [{"role": role, "path": path, "content": content, "position": position, "values": values}
            for (role, path, content, position), values in rules.items()]


def merge_rules(base, overrides):
    combined = {selector(rule): dict(rule["values"]) for rule in base}
    for rule in overrides:
        combined.setdefault(selector(rule), {}).update(rule["values"])
    return [{"role": role, "path": path, "content": content, "position": position, "values": values}
            for (role, path, content, position), values in combined.items()]


def _matching_values(rules, role, parts, content, position):
    matches = []
    for rule in rules:
        target_role, target_path, target_content, target_position = selector(rule)
        if target_role != role or target_content not in {"all", content} or target_position not in {"any", position}:
            continue
        target = parse_parameter_path(target_path) if target_path else ()
        if parts[:len(target)] == target:
            matches.append((len(target), int(target_content != "all") + int(target_position != "any"),
                            target_content != "all", rule["values"]))
    values = {}
    for _, _, _, rule_values in sorted(matches, key=lambda match: match[:3]):
        values.update(rule_values)
    return values


def style_for(template, role, path="", content="all", position="any"):
    rules = template.design.get("rules", [])
    sku_rules = template.design.get("sku_rules", [])
    if not rules and not sku_rules:
        return {}
    parts = parse_parameter_path(path) if path else ()
    values = _matching_values(rules, role, parts, content, position)
    values.update(_matching_values(sku_rules, role, parts, content, position))
    return values


def canvas_for(template):
    values = style_for(template, "canvas")
    return replace(template.canvas, **{key: value for key, value in values.items() if key != "background_mode"})


CSS_NAMES = {"font_size": "font-size", "font_weight": "font-weight", "letter_spacing": "letter-spacing",
             "color": "color", "background": "background", "min_height": "min-height", "text_inset": "padding-inline",
             "space_before": "margin-top", "space_after": "margin-bottom", "font_family": "font-family",
             "line_height": "line-height", "text_align": "text-align", "x_offset": "margin-left", "box_width": "width"}


def css(values, scale, *, names=None):
    names = names or CSS_NAMES
    properties = []
    for key, value in values.items():
        if key not in names:
            continue
        if key == "font_family":
            value = html.escape(json.dumps(value, ensure_ascii=False), quote=True) + ",'Microsoft YaHei UI',sans-serif"
        elif key == "box_width" and value == 0:
            value = "auto"
        elif isinstance(value, (int, float)) and key != "font_weight":
            value = f"{value * scale:g}px"
        properties.append(f"{names[key]}:{value} !important;")
    return "".join(properties)


def row_layout(legacy, style):
    layout = {**legacy, **{key: style[key] for key in ROW_LAYOUT.keys() & legacy.keys() if key in style}}
    if "flow" in style:
        layout["compact"] = style["flow"] == "compact"
    return layout
