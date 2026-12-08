"""提取审核任务启动前的分类与基准 SKU 预检。"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import openpyxl

from features.parameter_extraction.parameter_normalizer import normalize_parameter_text


BASELINE_SUFFIX = re.compile(r"-\s*基准$", re.IGNORECASE)


def normalize_category(value: object) -> str:
    return normalize_parameter_text(value)


def normalize_sku(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if isinstance(value, str):
        return text
    try:
        number = Decimal(text)
        if number == number.to_integral_value():
            return format(number.quantize(Decimal("1")), "f")
    except (InvalidOperation, ValueError):
        pass
    return text


def is_baseline_filename(path_value: object) -> bool:
    if path_value is None:
        return False
    normalized_stem = normalize_parameter_text(Path(str(path_value)).stem)
    return BASELINE_SUFFIX.search(normalized_stem) is not None


def _read_rows(path: Path) -> tuple[list[object], list[tuple[Any, ...]]]:
    if not path.is_file():
        raise ValueError(f"Excel 文件不存在：{path}")
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        worksheet = workbook.active
        first_row = next(worksheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
        headers = list(first_row)
        if not any(value is not None and str(value).strip() for value in headers):
            raise ValueError(f"Excel 文件没有可读取的表头：{path.name}")
        rows = [
            row
            for row in worksheet.iter_rows(min_row=2, values_only=True)
            if row and any(value is not None and str(value).strip() for value in row)
        ]
        return headers, rows
    finally:
        workbook.close()


def _validate_additional_categories(
    add_field_file: str | None,
    sku_categories: list[str],
) -> tuple[list[str], list[str]]:
    if not add_field_file:
        return [], []
    path = Path(add_field_file)
    if not path.exists():
        return [f"新增参数输入不存在：{path}"], []

    category_set = set(sku_categories)
    errors: list[str] = []
    warnings: list[str] = []
    discovered: set[str] = set()
    if path.is_dir():
        for item in sorted(path.iterdir(), key=lambda candidate: candidate.name.casefold()):
            if not item.is_file() or item.suffix.lower() != ".xlsx" or item.name.startswith("~$"):
                continue
            match = re.fullmatch(r"(.+?)\s*-\s*新增参数(?:\d+)?\.xlsx", item.name)
            if not match:
                errors.append(f"新增参数目录文件名不符合“分类 - 新增参数.xlsx”：{item.name}")
                continue
            category = normalize_category(match.group(1))
            if category in discovered:
                errors.append(f"分类 {category} 存在重复新增参数表")
            discovered.add(category)
    else:
        headers, rows = _read_rows(path)
        if "分类" in headers:
            category_index = headers.index("分类")
            for row_number, row in enumerate(rows, start=2):
                category = normalize_category(row[category_index] if category_index < len(row) else None)
                if not category:
                    errors.append(f"新增参数表第 {row_number} 行分类为空")
                else:
                    discovered.add(category)
        elif len(sku_categories) == 1:
            discovered.add(sku_categories[0])
        else:
            errors.append("多分类任务的单个新增参数表必须包含“分类”列")

    unknown = sorted(discovered - category_set)
    if unknown:
        errors.append(f"新增参数表包含典型 SKU 表不存在的分类：{'、'.join(unknown)}")
    missing = [category for category in sku_categories if category not in discovered]
    if missing:
        warnings.append(f"以下分类没有新增参数，将直接沿用第一阶段结果：{'、'.join(missing)}")
    return errors, warnings


def preflight_task(sku_file: str, add_field_file: str | None = None) -> dict[str, Any]:
    headers, rows = _read_rows(Path(sku_file))
    category_header = "分类" if "分类" in headers else "一级" if "一级" in headers else None
    if category_header is None:
        raise ValueError("典型 SKU 表缺少“分类”列")
    sku_header = "sku" if "sku" in headers else "商品编号" if "商品编号" in headers else None
    if sku_header is None:
        raise ValueError("典型 SKU 表缺少“sku”或“商品编号”列")
    image_header = "详情图路径" if "详情图路径" in headers else "参数图路径" if "参数图路径" in headers else None
    if image_header is None:
        raise ValueError("典型 SKU 表缺少“详情图路径”或“参数图路径”列")

    category_index = headers.index(category_header)
    sku_index = headers.index(sku_header)
    image_index = headers.index(image_header)
    grouped: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []
    seen_skus: set[tuple[str, str]] = set()
    for row_number, row in enumerate(rows, start=2):
        category = normalize_category(row[category_index] if category_index < len(row) else None)
        sku = normalize_sku(row[sku_index] if sku_index < len(row) else None)
        image_path = str(row[image_index] or "").strip() if image_index < len(row) else ""
        if not category:
            errors.append(f"典型 SKU 表第 {row_number} 行分类为空")
            continue
        if not sku:
            errors.append(f"典型 SKU 表第 {row_number} 行 SKU 为空")
            continue
        if not image_path:
            errors.append(f"典型 SKU 表第 {row_number} 行图片路径为空")
            continue
        key = (category.casefold(), sku.casefold())
        if key in seen_skus:
            errors.append(f"分类 {category} 中 SKU {sku} 重复")
            continue
        seen_skus.add(key)
        grouped.setdefault(category, []).append({
            "row_index": row_number,
            "category": category,
            "sku": sku,
            "image_path": image_path,
            "image_name": Path(image_path).name,
            "auto_baseline": is_baseline_filename(image_path),
        })

    categories: list[dict[str, Any]] = []
    for category, candidates in grouped.items():
        automatic = [candidate for candidate in candidates if candidate["auto_baseline"]]
        error = None
        auto_selected_sku = None
        if len(automatic) == 1:
            auto_selected_sku = automatic[0]["sku"]
        elif len(automatic) > 1:
            error = f"分类 {category} 检测到多个“- 基准”文件，请人工选择"
        categories.append({
            "category": category,
            "candidates": candidates,
            "auto_selected_sku": auto_selected_sku,
            "requires_selection": auto_selected_sku is None,
            "error": error,
        })

    add_errors, warnings = _validate_additional_categories(add_field_file, list(grouped))
    errors.extend(add_errors)
    return {
        "categories": categories,
        "errors": errors,
        "warnings": warnings,
        "ready": not errors and all(not item["requires_selection"] for item in categories),
    }


def validate_baseline_selection(
    preflight: dict[str, Any],
    requested: dict[str, str] | None,
) -> dict[str, str]:
    """返回完整、规范化的分类到 SKU 基准映射。"""
    requested = requested or {}
    normalized_requested = {
        normalize_category(category): normalize_sku(sku)
        for category, sku in requested.items()
        if normalize_category(category) and normalize_sku(sku)
    }
    resolved: dict[str, str] = {}
    errors = list(preflight.get("errors") or [])
    for item in preflight.get("categories") or []:
        category = item["category"]
        selected = normalized_requested.get(category) or item.get("auto_selected_sku")
        allowed = {candidate["sku"] for candidate in item.get("candidates") or []}
        if not selected:
            errors.append(f"分类 {category} 尚未选择基准 SKU")
        elif selected not in allowed:
            errors.append(f"分类 {category} 的基准 SKU {selected} 不在典型 SKU 表中")
        else:
            resolved[category] = selected
    if errors:
        raise ValueError("；".join(errors))
    return resolved
