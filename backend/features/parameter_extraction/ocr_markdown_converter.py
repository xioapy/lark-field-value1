"""将 OCR 标题树确定性转换为生产管线使用的严格参数 Markdown。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import Any, Iterable

from features.parameter_extraction.markdown_merge_service import parse_markdown, serialize_markdown
from features.parameter_extraction.parameter_normalizer import (
    normalize_compatibility_text,
    normalize_parameter_hierarchy,
    normalize_parameter_text,
    normalize_parameter_value,
)
from features.shared.parameter_path import serialize_parameter_path


INLINE_PARAMETER_NAMES = ("单E1速率", "码型")
PARAMETER_PATTERN = re.compile(r"^(?P<name>[^:：]+?)\s*[:：]\s*(?P<value>.+)$")
TRAILING_INSTANCE_PATTERN = re.compile(r"^(?P<base>.*\D)(?P<number>\d+)$")


class OcrMarkdownConversionError(ValueError):
    """OCR Markdown 无法无歧义地转换为严格参数路径。"""


@dataclass(frozen=True)
class ParameterLine:
    primary: str
    secondary: str
    name: str
    value: str
    source_index: int

    @property
    def path(self) -> str:
        return serialize_parameter_path([self.primary, self.secondary, self.name])


def _nfkc(value: Any) -> str:
    return normalize_compatibility_text(value)


def _item_texts(item: dict[str, Any]) -> Iterable[str]:
    text = item.get("text")
    if isinstance(text, str) and text.strip():
        yield text.strip()
    for footnote in item.get("image_footnote") or []:
        if isinstance(footnote, str) and footnote.strip():
            yield footnote.strip()


def _normalized_line(
    primary: str,
    secondary: str,
    name: str,
    value: str,
    source_index: int,
) -> ParameterLine:
    normalized_primary = normalize_parameter_hierarchy("一级", _nfkc(primary))
    normalized_secondary = normalize_parameter_hierarchy("二级", _nfkc(secondary))
    normalized_name = normalize_parameter_text(_nfkc(name))
    normalized_value = normalize_parameter_value(_nfkc(value))
    if not normalized_primary or not normalized_secondary or not normalized_name:
        raise OcrMarkdownConversionError(f"第 {source_index + 1} 个 OCR 项存在空层级或空参数名称")
    if not normalized_value:
        raise OcrMarkdownConversionError(
            f"第 {source_index + 1} 个 OCR 项参数值为空："
            f"{normalized_primary}.{normalized_secondary}.{normalized_name}"
        )
    return ParameterLine(
        primary=normalized_primary,
        secondary=normalized_secondary,
        name=normalized_name,
        value=normalized_value,
        source_index=source_index,
    )


def build_initial_lines(
    items: list[dict[str, Any]],
) -> tuple[list[ParameterLine], list[dict[str, Any]]]:
    primary = ""
    secondary = ""
    lines: list[ParameterLine] = []
    ignored: list[dict[str, Any]] = []
    for source_index, item in enumerate(items):
        if item.get("type") == "title":
            title = _nfkc(item.get("text"))
            level = item.get("text_level")
            if level == 1:
                primary, secondary = title, ""
            elif level == 2:
                secondary = title
            continue
        for text in _item_texts(item):
            match = PARAMETER_PATTERN.match(_nfkc(text))
            if not match:
                continue
            if not primary or not secondary:
                ignored.append({
                    "source_index": source_index,
                    "text": text,
                    "reason": "missing_primary_or_secondary_title",
                })
                continue
            lines.append(_normalized_line(
                primary,
                secondary,
                match.group("name"),
                match.group("value"),
                source_index,
            ))
    if not lines:
        raise OcrMarkdownConversionError("OCR 标题树中没有可转换的参数")
    return lines, ignored


def split_inline_parameters(
    lines: list[ParameterLine],
    inline_names: tuple[str, ...] = INLINE_PARAMETER_NAMES,
) -> tuple[list[ParameterLine], list[dict[str, Any]]]:
    result: list[ParameterLine] = []
    diagnostics: list[dict[str, Any]] = []
    for line in lines:
        matches: list[tuple[int, int, str]] = []
        for inline_name in map(_nfkc, inline_names):
            for match in re.finditer(rf"{re.escape(inline_name)}\s*[:：]", line.value):
                matches.append((match.start(), match.end(), inline_name))
        matches.sort(key=lambda item: item[0])
        if not matches:
            result.append(line)
            continue
        first_value = line.value[:matches[0][0]].strip()
        if not first_value:
            raise OcrMarkdownConversionError(f"粘连参数拆分后原字段值为空：{line.path}")
        generated = [replace(line, value=normalize_parameter_value(first_value))]
        for index, (_, value_start, inline_name) in enumerate(matches):
            value_end = matches[index + 1][0] if index + 1 < len(matches) else len(line.value)
            inline_value = normalize_parameter_value(line.value[value_start:value_end].strip())
            if not inline_value:
                raise OcrMarkdownConversionError(
                    f"粘连参数拆分后字段值为空：{line.primary}.{line.secondary}.{inline_name}"
                )
            generated.append(replace(line, name=normalize_parameter_text(inline_name), value=inline_value))
        result.extend(generated)
        diagnostics.append({
            "original_path": line.path,
            "generated_paths": [item.path for item in generated],
        })
    return result, diagnostics


def _path_key(line: ParameterLine) -> tuple[str, str, str]:
    return line.primary.casefold(), line.secondary.casefold(), line.name.casefold()


def _scope_key(line: ParameterLine) -> tuple[str, str]:
    return line.primary.casefold(), line.secondary.casefold()


def _instance_groups(
    scope_lines: list[ParameterLine],
    path_counts: Counter[tuple[str, str, str]],
) -> list[list[ParameterLine]]:
    by_base: dict[str, list[ParameterLine]] = defaultdict(list)
    first_position: dict[str, int] = {}
    seen_names: set[str] = set()
    for position, line in enumerate(scope_lines):
        if path_counts[_path_key(line)] != 1:
            continue
        normalized_name = _nfkc(line.name)
        match = TRAILING_INSTANCE_PATTERN.match(normalized_name)
        if not match or normalized_name.casefold() in seen_names:
            continue
        seen_names.add(normalized_name.casefold())
        base = match.group("base").casefold()
        by_base[base].append(replace(line, name=normalized_name))
        first_position.setdefault(base, position)
    return [
        by_base[base]
        for base in sorted(by_base, key=lambda item: first_position[item])
        if len(by_base[base]) >= 2
    ]


def repair_duplicate_paths(
    lines: list[ParameterLine],
) -> tuple[list[ParameterLine], list[dict[str, Any]]]:
    path_counts: Counter[tuple[str, str, str]] = Counter(map(_path_key, lines))
    scopes: dict[tuple[str, str], list[ParameterLine]] = defaultdict(list)
    for line in lines:
        scopes[_scope_key(line)].append(line)
    replacements: dict[int, ParameterLine] = {}
    diagnostics: list[dict[str, Any]] = []
    reserved_paths = {_path_key(line) for line in lines if path_counts[_path_key(line)] == 1}
    for scope_lines in scopes.values():
        duplicate_names: list[str] = []
        seen: set[str] = set()
        for line in scope_lines:
            key = _path_key(line)
            if path_counts[key] > 1 and key[2] not in seen:
                seen.add(key[2])
                duplicate_names.append(key[2])
        candidate_groups = _instance_groups(scope_lines, path_counts)
        for duplicate_name in duplicate_names:
            occurrences = [line for line in scope_lines if line.name.casefold() == duplicate_name]
            candidate = next((group for group in candidate_groups if len(group) == len(occurrences)), None)
            original_path = occurrences[0].path
            if candidate is None:
                raise OcrMarkdownConversionError(
                    f"重复路径 {original_path} 有 {len(occurrences)} 条记录，"
                    "但同一二级下找不到数量一致的唯一数字实例组"
                )
            generated_keys: set[tuple[str, str, str]] = set()
            mappings: list[dict[str, str]] = []
            for occurrence, instance in zip(occurrences, candidate, strict=True):
                repaired = replace(
                    occurrence,
                    name=normalize_parameter_text(f"{instance.name}{occurrence.name}"),
                )
                repaired_key = _path_key(repaired)
                if repaired_key in reserved_paths or repaired_key in generated_keys:
                    raise OcrMarkdownConversionError(f"重复路径修复后与已有字段冲突：{repaired.path}")
                generated_keys.add(repaired_key)
                replacements[id(occurrence)] = repaired
                mappings.append({
                    "source_path": occurrence.path,
                    "instance_path": instance.path,
                    "final_path": repaired.path,
                })
            reserved_paths.update(generated_keys)
            diagnostics.append({
                "original_path": original_path,
                "candidate_instance_paths": [item.path for item in candidate],
                "mappings": mappings,
            })
    repaired = [replacements.get(id(line), line) for line in lines]
    final_counts = Counter(map(_path_key, repaired))
    duplicate = next((line.path for line in repaired if final_counts[_path_key(line)] > 1), None)
    if duplicate:
        raise OcrMarkdownConversionError(f"转换后仍存在重复路径：{duplicate}")
    return repaired, diagnostics


def convert_ocr_items(items: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    """转换标题优化项，并以生产解析器验证、规范化最终 Markdown。"""
    initial, ignored = build_initial_lines(items)
    split_lines, inline_splits = split_inline_parameters(initial)
    final_lines, instance_repairs = repair_duplicate_paths(split_lines)
    raw_markdown = "\n".join(f"{line.path}:{line.value}" for line in final_lines)
    parameters = parse_markdown(raw_markdown, source_label="OCR 转换结果")
    markdown = serialize_markdown(parameters)
    return markdown, {
        "initial_parameter_count": len(initial),
        "final_parameter_count": len(parameters),
        "ignored_items": ignored,
        "inline_splits": inline_splits,
        "instance_repairs": instance_repairs,
        "validation": "passed",
    }
