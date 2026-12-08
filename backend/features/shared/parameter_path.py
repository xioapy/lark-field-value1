"""参数层级路径的统一转义、解析与规范化。"""

from __future__ import annotations

from collections.abc import Iterable

from features.parameter_extraction.parameter_normalizer import normalize_parameter_hierarchy, normalize_parameter_text


PATH_SEPARATOR = "."
PATH_SEPARATOR_CHARS = {".", "．", "。"}
PATH_ESCAPE = "\\"


def escape_path_segment(value: object, *, level: int | None = None) -> str:
    """规范化并转义单个路径层级，不把层级内容误当成完整路径。"""
    if level == 1:
        normalized = normalize_parameter_hierarchy("一级", value)
    elif level == 2:
        normalized = normalize_parameter_hierarchy("二级", value)
    else:
        normalized = normalize_parameter_text(value)
    escaped: list[str] = []
    for char in normalized:
        if char == PATH_ESCAPE or char in PATH_SEPARATOR_CHARS:
            escaped.append(PATH_ESCAPE)
        escaped.append(char)
    return "".join(escaped)


def serialize_parameter_path(parts: Iterable[object]) -> str:
    """把原始层级值编码为可逆的点分路径。"""
    values = list(parts)
    normalized = [
        escape_path_segment(value, level=index)
        for index, value in enumerate(values, start=1)
    ]
    if not normalized or not all(normalized):
        raise ValueError("参数路径存在空层级")
    return PATH_SEPARATOR.join(normalized)


def parse_parameter_path(value: object) -> tuple[str, ...]:
    """解析路径；未转义点号分层，反斜杠转义点号与反斜杠本身。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError("参数路径为空")

    parts: list[str] = []
    current: list[str] = []
    escaped = False
    for char in text:
        if escaped:
            if char != PATH_ESCAPE and char not in PATH_SEPARATOR_CHARS:
                raise ValueError(f"参数路径包含不支持的转义：\\{char}")
            current.append(char)
            escaped = False
        elif char == PATH_ESCAPE:
            escaped = True
        elif char in PATH_SEPARATOR_CHARS:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if escaped:
        raise ValueError("参数路径末尾存在不完整的转义符")
    parts.append("".join(current))

    normalized = tuple(
        normalize_parameter_hierarchy("一级", part) if index == 1
        else normalize_parameter_hierarchy("二级", part) if index == 2
        else normalize_parameter_text(part)
        for index, part in enumerate(parts, start=1)
    )
    if not all(normalized):
        raise ValueError("参数路径存在空层级")
    return normalized


def normalize_parameter_path(value: object) -> str:
    """把已序列化路径解析后重新编码为规范形式。"""
    return serialize_parameter_path(parse_parameter_path(value))
