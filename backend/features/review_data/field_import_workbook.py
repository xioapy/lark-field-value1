"""三段字段流程共享的宽表 Excel 契约。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

from features.shared.parameter_path import serialize_parameter_path


FORMAT_MARKER = "lark-field-value-import-v1"
METADATA_SHEET = "_系统信息"
SCHEMA_SHEET = "_字段定义"
EVIDENCE_SHEET = "排序证据"
REVIEW_SHEET = "字段审核"


def _text(value: object) -> str:
    return str(value or "").strip()


def _safe_sheet_name(value: str) -> str:
    name = re.sub(r"[\[\]:*?/\\]", "_", _text(value))[:31]
    return name or "SKU数据"


@dataclass
class ImportField:
    primary: str
    secondary: str
    name: str
    sample_value: str = ""
    is_new: bool = False
    coverage: int = 0
    median_position: float = 0
    confidence: float = 1
    conflict_evidence: str = ""
    reference_value: str = ""

    @property
    def path(self) -> str:
        return serialize_parameter_path([self.primary, self.secondary, self.name])


@dataclass
class ImportRecord:
    record_id: str
    sku: str
    values: dict[str, str] = field(default_factory=dict)


@dataclass
class FieldImportData:
    table_id: str
    table_name: str
    view_id: str
    view_name: str
    sku_field: str
    fields: list[ImportField]
    records: list[ImportRecord]
    source_task_id: str = ""
    lark_url: str = ""


def write_field_import_workbook(data: FieldImportData, output_path: Path) -> Path:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = _safe_sheet_name(data.table_name)
    sheet.append(["record_id", data.sku_field, *[item.path for item in data.fields]])
    for record in data.records:
        sheet.append([
            record.record_id,
            record.sku,
            *[record.values.get(item.path, "") for item in data.fields],
        ])
    sheet.column_dimensions["A"].hidden = True
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.sheet_view.showGridLines = False
    header_fill = PatternFill("solid", fgColor="1E3A5F")
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    sheet.column_dimensions["B"].width = 22
    for index in range(3, len(data.fields) + 3):
        sheet.column_dimensions[openpyxl.utils.get_column_letter(index)].width = 28

    schema = workbook.create_sheet(SCHEMA_SHEET)
    schema.append([
        "顺序", "一级", "二级", "参数名称", "完整路径", "首个非空示例值",
        "是否新增", "覆盖SKU数", "位置中位数", "排序置信度", "冲突证据", "新增参数参考值",
    ])
    for index, item in enumerate(data.fields, start=1):
        schema.append([
            index, item.primary, item.secondary, item.name, item.path,
            item.sample_value, item.is_new, item.coverage, item.median_position,
            item.confidence, item.conflict_evidence, item.reference_value,
        ])
    schema.sheet_state = "hidden"

    metadata = workbook.create_sheet(METADATA_SHEET)
    metadata.append(["键", "值"])
    values: list[tuple[str, object]] = [
        ("格式标识", FORMAT_MARKER),
        ("来源任务 ID", data.source_task_id),
        ("飞书 URL", data.lark_url),
        ("数据表 ID", data.table_id),
        ("数据表名称", data.table_name),
        ("视图 ID", data.view_id),
        ("视图名称", data.view_name),
        ("SKU 字段", data.sku_field),
        ("生成时间", datetime.now().isoformat()),
    ]
    for key, value in values:
        metadata.append([key, value])
    metadata.sheet_state = "hidden"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    workbook.close()
    return output_path


def read_field_import_workbook(path: str | Path) -> FieldImportData:
    source = Path(path)
    if not source.is_file() or source.suffix.casefold() != ".xlsx":
        raise ValueError("方便填写参数导入数据必须是有效的 .xlsx 文件")
    workbook = openpyxl.load_workbook(source, data_only=True)
    try:
        if METADATA_SHEET not in workbook.sheetnames or SCHEMA_SHEET not in workbook.sheetnames:
            raise ValueError("导入数据缺少系统信息或字段定义")
        metadata = {
            _text(row[0]): _text(row[1])
            for row in workbook[METADATA_SHEET].iter_rows(min_row=2, values_only=True)
            if row and _text(row[0])
        }
        if metadata.get("格式标识") != FORMAT_MARKER:
            raise ValueError("导入数据格式标识无效")
        schema_sheet = workbook[SCHEMA_SHEET]
        headers = [_text(cell.value) for cell in schema_sheet[1]]
        fields: list[ImportField] = []
        for row in schema_sheet.iter_rows(min_row=2, values_only=True):
            values = dict(zip(headers, row))
            if not _text(values.get("完整路径")):
                continue
            fields.append(ImportField(
                primary=_text(values.get("一级")),
                secondary=_text(values.get("二级")),
                name=_text(values.get("参数名称")),
                sample_value=_text(values.get("首个非空示例值")),
                is_new=_is_explicit_true(values.get("是否新增")),
                coverage=int(values.get("覆盖SKU数") or 0),
                median_position=float(values.get("位置中位数") or 0),
                confidence=float(values.get("排序置信度") or 0),
                conflict_evidence=_text(values.get("冲突证据")),
                reference_value=_text(values.get("新增参数参考值")),
            ))
        visible = [name for name in workbook.sheetnames if not name.startswith("_") and name != EVIDENCE_SHEET and name != REVIEW_SHEET]
        if len(visible) != 1:
            raise ValueError("导入数据必须且只能包含一个 SKU 数据 Sheet")
        sheet = workbook[visible[0]]
        row_headers = [_text(cell.value) for cell in sheet[1]]
        if len(row_headers) < 2 or row_headers[0] != "record_id":
            raise ValueError("SKU 数据 Sheet 缺少 record_id 与 SKU 列")
        records: list[ImportRecord] = []
        field_paths = {item.path for item in fields}
        for row in sheet.iter_rows(min_row=2, values_only=True):
            record_id = _text(row[0] if row else "")
            sku = _text(row[1] if len(row) > 1 else "")
            if not record_id or not sku:
                continue
            records.append(ImportRecord(
                record_id=record_id,
                sku=sku,
                values={
                    header: _text(value)
                    for header, value in zip(row_headers[2:], row[2:])
                    if header in field_paths and _text(value)
                },
            ))
        if not fields or not records:
            raise ValueError("导入数据没有字段定义或有效 SKU 记录")
        return FieldImportData(
            table_id=metadata.get("数据表 ID", ""),
            table_name=metadata.get("数据表名称", visible[0]),
            view_id=metadata.get("视图 ID", ""),
            view_name=metadata.get("视图名称", ""),
            sku_field=metadata.get("SKU 字段", "商品编号"),
            fields=fields,
            records=records,
            source_task_id=metadata.get("来源任务 ID", ""),
            lark_url=metadata.get("飞书 URL", ""),
        )
    finally:
        workbook.close()


def _is_explicit_true(value: object) -> bool:
    """兼容人工编辑导入表后写入的 TRUE/FALSE 文本。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return str(value or "").strip().upper() in {"TRUE", "是", "1", "Y", "YES"}


def write_field_review_workbook(
    data: FieldImportData,
    output_path: Path,
    *,
    include_flags: bool,
) -> Path:
    workbook = openpyxl.Workbook()
    review = workbook.active
    review.title = REVIEW_SHEET
    headers = ["一级", "二级", "参数名称", "参数值"]
    if include_flags:
        headers.extend(["是否新增", "人工保留"])
    review.append(headers)
    for item in data.fields:
        row: list[Any] = [item.primary, item.secondary, item.name, item.sample_value]
        if include_flags:
            row.extend([item.is_new, True])
        review.append(row)
    review.freeze_panes = "A2"
    review.auto_filter.ref = review.dimensions
    review.sheet_view.showGridLines = False
    for cell in review[1]:
        cell.fill = PatternFill("solid", fgColor="1E3A5F")
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for index, width in enumerate([18, 22, 28, 48, 12, 12][:len(headers)], start=1):
        review.column_dimensions[openpyxl.utils.get_column_letter(index)].width = width

    evidence = workbook.create_sheet(EVIDENCE_SHEET)
    evidence.append(["建议位置", "字段名", "覆盖 SKU 数", "位置中位数", "排序置信度", "冲突证据"])
    for index, item in enumerate(data.fields, start=1):
        evidence.append([
            index, item.path, item.coverage, item.median_position,
            round(item.confidence, 4), item.conflict_evidence,
        ])
    evidence.freeze_panes = "A2"
    evidence.auto_filter.ref = evidence.dimensions
    for index, width in enumerate([12, 48, 14, 14, 14, 64], start=1):
        evidence.column_dimensions[openpyxl.utils.get_column_letter(index)].width = width

    metadata = workbook.create_sheet(METADATA_SHEET)
    metadata.append(["键", "值"])
    metadata.append(["来源任务 ID", data.source_task_id])
    metadata.append(["数据表 ID", data.table_id])
    metadata.append(["视图 ID", data.view_id])
    metadata.append(["生成时间", datetime.now().isoformat()])
    metadata.sheet_state = "hidden"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    workbook.close()
    return output_path


def import_data_summary(data: FieldImportData) -> dict[str, Any]:
    return {
        "table_id": data.table_id,
        "table_name": data.table_name,
        "view_id": data.view_id,
        "view_name": data.view_name,
        "sku_count": len(data.records),
        "field_count": len(data.fields),
        "new_field_count": sum(item.is_new for item in data.fields),
        "fields": [item.path for item in data.fields],
    }
