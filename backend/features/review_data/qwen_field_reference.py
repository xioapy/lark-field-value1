"""为 Qwen 字段映射读取审核表中的同名字段参考值。"""

from __future__ import annotations

from pathlib import Path

import openpyxl

from features.shared.parameter_matcher import normalize_parameter_key
from features.shared.parameter_path import serialize_parameter_path
from features.parameter_extraction.parameter_normalizer import normalize_parameter_value
from features.review_data.review_artifacts import list_review_workbooks
from features.lark_sync.syncer import is_review_row_retained


REQUIRED_HEADERS = ("一级", "二级", "参数名称", "参数值", "人工保留")


def build_qwen_field_references(
    review_input: str | Path,
    *,
    table_name: str,
    target_fields: list[str],
) -> tuple[str, dict[str, str]]:
    """返回 Excel 文件名品类及飞书目标字段对应的审核值参考。

    ``review_value`` 只会进入 Qwen 提示词，不能作为填写值来源。目录审核表中
    只读取与当前飞书数据表同名的 Excel；单文件审核表则直接使用该文件。
    """
    references = {field: "" for field in target_fields}
    if not target_fields:
        return "", references

    target_by_key = {
        normalize_parameter_key(field).casefold(): field
        for field in target_fields
        if normalize_parameter_key(field)
    }
    workbooks = list_review_workbooks(Path(review_input))
    expected_name = str(table_name or "").strip().casefold()
    matching = [
        path
        for path in workbooks
        if path.stem.strip().casefold() == expected_name
    ]
    selected = matching or (workbooks if len(workbooks) == 1 else [])
    if not selected:
        return "", references

    category = selected[0].stem.strip()
    for path in selected:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = workbook["审核表"] if "审核表" in workbook.sheetnames else workbook.active
            headers = [cell.value for cell in sheet[1]]
            missing = [header for header in REQUIRED_HEADERS if header not in headers]
            if missing:
                raise ValueError(f"审核表 {path.name} 缺少列：{'、'.join(missing)}")
            for row in sheet.iter_rows(min_row=2, values_only=True):
                values = dict(zip(headers, row))
                if not is_review_row_retained(values.get("人工保留")):
                    continue
                source_path = serialize_parameter_path(
                    str(values.get(header) or "").strip()
                    for header in ("一级", "二级", "参数名称")
                ).casefold()
                target_field = target_by_key.get(source_path)
                if target_field is None:
                    continue
                references[target_field] = normalize_parameter_value(
                    values.get("参数值")
                )
        finally:
            workbook.close()
    return category, references
