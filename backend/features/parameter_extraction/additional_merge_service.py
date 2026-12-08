"""第二阶段新增参数的确定性合并。"""

from __future__ import annotations

from models.task import Parameter
from features.parameter_extraction.markdown_merge_service import FieldMapping, parameter_path
from features.parameter_extraction.parameter_normalizer import (
    normalize_parameter_hierarchy,
    normalize_parameter_text,
    normalize_parameter_value,
)
from features.shared.parameter_path import serialize_parameter_path


def mapping_source_path(mapping: FieldMapping) -> str:
    return serialize_parameter_path([
        mapping.来源一级, mapping.来源二级, mapping.来源参数名称,
    ])


def merge_additional_parameters(
    stage_one: list[Parameter],
    additional_rows: list[dict],
    mappings: list[FieldMapping],
) -> list[Parameter]:
    """不重写阶段一结果，只插入真正新增字段。"""
    result = [item.model_copy(deep=True) for item in stage_one]
    allowed_primary = {item.一级 for item in result}
    existing_paths = {parameter_path(item).casefold() for item in result}
    mapped_sources = {
        mapping_source_path(mapping).casefold()
        for mapping in mappings
        if mapping.启用映射
    }

    for row in additional_rows:
        primary = normalize_parameter_hierarchy("一级", row.get("一级"))
        secondary = normalize_parameter_hierarchy("二级", row.get("二级"))
        name = normalize_parameter_text(row.get("参数名称"))
        value = normalize_parameter_value(row.get("参数值"))
        if not primary or primary not in allowed_primary:
            raise ValueError(f"新增参数“{name or '未命名'}”的一级未归入阶段一已有一级")
        if not secondary or not name:
            raise ValueError(f"新增参数存在空二级或参数名称：{row}")
        candidate = Parameter(
            一级=primary,
            二级=secondary,
            参数名称=name,
            参数值=value,
            是否新增=True,
            人工保留=True,
        )
        path_key = parameter_path(candidate).casefold()
        if path_key in existing_paths or path_key in mapped_sources:
            continue

        same_secondary = [
            index for index, item in enumerate(result)
            if item.一级.casefold() == primary.casefold()
            and item.二级.casefold() == secondary.casefold()
        ]
        same_primary = [
            index for index, item in enumerate(result)
            if item.一级.casefold() == primary.casefold()
        ]
        if same_secondary:
            insert_at = same_secondary[-1] + 1
        elif same_primary:
            insert_at = same_primary[-1] + 1
        else:
            raise ValueError(f"新增参数一级不在阶段一结果中：{primary}")
        result.insert(insert_at, candidate)
        existing_paths.add(path_key)
    return result


def remove_mapped_additional_duplicates(
    parameters: list[Parameter],
    mappings: list[FieldMapping],
    *,
    additional_sku: str = "新增参数表",
) -> list[Parameter]:
    """最终映射补全后，移除已插入但后来确认与标准字段同义的新增行。"""
    redundant_paths = {
        mapping_source_path(mapping).casefold()
        for mapping in mappings
        if mapping.启用映射
        and mapping.来源SKU == additional_sku
        and mapping_source_path(mapping).casefold()
        != serialize_parameter_path([
            mapping.标准一级, mapping.标准二级, mapping.标准参数名称,
        ]).casefold()
    }
    if not redundant_paths:
        return parameters
    return [
        item
        for item in parameters
        if not (
            item.是否新增
            and parameter_path(item).casefold() in redundant_paths
        )
    ]
