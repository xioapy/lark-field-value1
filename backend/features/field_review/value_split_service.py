"""把误放在一个参数值中的多组“名称:值”展开为任务内参数。"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

from models.task import Parameter
from features.shared.parameter_matcher import parameter_key
from features.shared.parameter_path import serialize_parameter_path


_BOUNDARY = re.compile(r"[,，;；\n]\s*(?=[^,，;；\n:：]{1,40}[:：])")


def parse_named_values(value: str) -> list[tuple[str, str]]:
    parts = _BOUNDARY.split(str(value or "").strip())
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in parts:
        separator = re.search(r"[:：]", part)
        if separator is None:
            raise ValueError(f"无法拆分参数值片段：{part}")
        name, content = part[:separator.start()].strip(), part[separator.end():].strip()
        if not name or not content or any(mark in name for mark in ".。\\"):
            raise ValueError(f"参数名称或参数值为空/无效：{part}")
        if name.casefold() in seen:
            raise ValueError(f"拆分后出现重复参数名称：{name}")
        seen.add(name.casefold())
        result.append((name, content))
    if not result:
        raise ValueError("参数值中没有可拆分的名称和值")
    return result


def parse_split_values(value: str, rule: dict[str, Any]) -> list[tuple[str, str]]:
    if rule.get("type") != "table":
        if rule.get("type"):
            raise ValueError("不支持的拆分类型")
        return parse_named_values(value)
    try:
        table = json.loads(value)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("表格参数值不是合法 JSON") from error
    rows = table.get("rows") if isinstance(table, dict) and table.get("type") == "table" else None
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], list) or not rows[0]:
        raise ValueError("表格 rows 必须是非空二维数组")
    width = len(rows[0])
    if any(not isinstance(row, list) or len(row) != width or any(not isinstance(cell, str) for cell in row) for row in rows):
        raise ValueError("表格每行必须有相同列数，单元格必须是文字")
    skip_rows, skip_columns = rule.get("skip_rows"), rule.get("skip_columns")
    name_column, value_column = rule.get("name_column"), rule.get("value_column")
    if (any(type(number) is not int or number < 0 for number in (skip_rows, skip_columns, name_column, value_column))
            or skip_rows >= len(rows) or skip_columns >= width
            or not skip_columns <= name_column < width or not skip_columns <= value_column < width
            or name_column == value_column):
        raise ValueError("跳过行列数或名称/值列无效")
    names = rule.get("names", {})
    if not isinstance(names, dict) or any(not isinstance(key, str) or not isinstance(name, str) for key, name in names.items()):
        raise ValueError("参数名称修改规则无效")
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows[skip_rows:]:
        original = row[name_column].strip()
        name = names.get(original, original).strip()
        content = row[value_column].strip()
        if not original or not name or not content:
            raise ValueError("表格拆分后存在空的参数名称或参数值")
        if name.casefold() in seen:
            raise ValueError(f"拆分后出现重复参数名称：{name}")
        seen.add(name.casefold())
        result.append((name, content))
    return result


def split_parameters(parameters: Iterable[Parameter | dict[str, Any]], rules: dict[str, dict[str, Any]]) -> list[Parameter]:
    normalized = {str(source).casefold(): rule for source, rule in rules.items()}
    expanded: list[Parameter] = []
    for raw in parameters:
        parameter = raw if isinstance(raw, Parameter) else Parameter.model_validate(raw)
        source = parameter_key(parameter)
        rule = normalized.get(source.casefold())
        if not rule:
            expanded.append(parameter)
            continue
        primary = str(rule.get("primary") or "").strip()
        secondary = str(rule.get("secondary") or "").strip()
        if not primary or not secondary:
            raise ValueError(f"{source}：拆分时必须填写一级标题和二级标题")
        try:
            pairs = parse_split_values(parameter.参数值, rule)
        except ValueError as error:
            raise ValueError(f"{source}：{error}") from error
        for name, value in pairs:
            serialize_parameter_path([primary, secondary, name])
            expanded.append(parameter.model_copy(update={
                "一级": primary, "二级": secondary, "参数名称": name, "参数值": value,
            }))
    return expanded
