"""V2 合并的内部字段溯源账本与反查表产物。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from models.task import Parameter
from features.parameter_extraction.parameter_normalizer import (
    normalize_parameter_hierarchy,
    normalize_parameter_text,
    normalize_parameter_value,
)
from features.shared.parameter_path import serialize_parameter_path


TRACEABILITY_VERSION = 1


def _mapping_path(item: object, prefix: str) -> str:
    return serialize_parameter_path([
        getattr(item, f"{prefix}一级"),
        getattr(item, f"{prefix}二级"),
        getattr(item, f"{prefix}参数名称"),
    ])


@dataclass(frozen=True)
class SourceParameter:
    """一条输入参数的可持久化来源证据。"""

    original_id: str
    source_file: str
    sku: str
    source_type: str
    original_path: str
    value: str
    primary: str
    secondary: str
    name: str
    position: int
    source_order: int

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "SourceParameter":
        return cls(**value)

    def as_parameter(self) -> Parameter:
        return Parameter(
            一级=self.primary,
            二级=self.secondary,
            参数名称=self.name,
            参数值=self.value,
            是否新增=self.source_type == "additional",
            人工保留=True,
        )


@dataclass(frozen=True)
class TraceableParameter:
    parameter: Parameter
    original_ids: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "parameter": self.parameter.model_dump(),
            "original_ids": list(self.original_ids),
        }

    @classmethod
    def from_dict(cls, value: dict) -> "TraceableParameter":
        return cls(
            parameter=Parameter.model_validate(value["parameter"]),
            original_ids=tuple(str(item) for item in value["original_ids"]),
        )


def source_parameters_from_markdown(
    *,
    source_file: str,
    sku: str,
    source_type: str,
    source_order: int,
    markdown: str,
    allow_empty_values: bool = False,
) -> list[SourceParameter]:
    """以稳定的“输入顺序 + 行序”生成可恢复 ID。"""
    from features.parameter_extraction.markdown_merge_service import parse_markdown, parameter_path

    parameters = parse_markdown(
        markdown,
        source_label=source_file,
        allow_empty_values=allow_empty_values,
    )
    return [
        SourceParameter(
            original_id=f"F{source_order:03d}-P{position:03d}",
            source_file=source_file,
            sku=sku,
            source_type=source_type,
            original_path=parameter_path(item),
            value=item.参数值,
            primary=item.一级,
            secondary=item.二级,
            name=item.参数名称,
            position=position,
            source_order=source_order,
        )
        for position, item in enumerate(parameters, start=1)
    ]


def traceable_from_source(records: list[SourceParameter]) -> list[TraceableParameter]:
    return [TraceableParameter(item.as_parameter(), (item.original_id,)) for item in records]


def serialize_traceable_markdown(parameters: list[TraceableParameter]) -> str:
    from features.parameter_extraction.markdown_merge_service import parameter_path

    return "\n".join(
        f"{parameter_path(item.parameter)}:{item.parameter.参数值} "
        f"<!-- original_id=[{','.join(item.original_ids)}] -->"
        for item in parameters
    )


def serialize_public_markdown(parameters: list[TraceableParameter]) -> str:
    from features.parameter_extraction.markdown_merge_service import serialize_markdown

    return serialize_markdown([item.parameter for item in parameters])


def merge_additional_traceable_parameters(
    stage_one: list[TraceableParameter],
    additional_records: list[SourceParameter],
    mappings: list[object],
) -> list[TraceableParameter]:
    """新增字段映射到已有行时转移 ID，否则按原 V2 规则插入新行。"""
    from features.parameter_extraction.markdown_merge_service import parameter_path

    result = list(stage_one)
    allowed_primary = {item.parameter.一级 for item in result}
    target_by_source = {
        _mapping_path(item, "来源").casefold(): _mapping_path(item, "标准")
        for item in mappings
        if item.启用映射
    }
    for record in additional_records:
        source_key = record.original_path.casefold()
        target_path = target_by_source.get(source_key, record.original_path)
        target_index = next(
            (index for index, item in enumerate(result)
             if parameter_path(item.parameter).casefold() == target_path.casefold()),
            None,
        )
        if target_index is not None:
            target = result[target_index]
            result[target_index] = TraceableParameter(
                target.parameter,
                target.original_ids + (record.original_id,),
            )
            continue
        parameter = record.as_parameter()
        if parameter.一级 not in allowed_primary:
            raise ValueError(f"新增参数“{parameter.参数名称}”的一级未归入阶段一已有一级")
        same_secondary = [
            index for index, item in enumerate(result)
            if item.parameter.一级.casefold() == parameter.一级.casefold()
            and item.parameter.二级.casefold() == parameter.二级.casefold()
        ]
        same_primary = [
            index for index, item in enumerate(result)
            if item.parameter.一级.casefold() == parameter.一级.casefold()
        ]
        if not same_primary:
            raise ValueError(f"新增参数一级不在阶段一结果中：{parameter.一级}")
        result.insert(
            (same_secondary[-1] if same_secondary else same_primary[-1]) + 1,
            TraceableParameter(parameter, (record.original_id,)),
        )
    return result


def apply_traceability_mappings(
    parameters: list[TraceableParameter],
    ledger: list[SourceParameter],
    mappings: list[object],
) -> list[TraceableParameter]:
    """将后续同义映射的来源 ID 转移到标准字段，并移除无来源新增行。"""
    from features.parameter_extraction.markdown_merge_service import parameter_path

    by_source: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for record in ledger:
        by_source[(record.source_file, record.sku, record.original_path.casefold())].append(record.original_id)
    targets = {
        (item.来源文件, item.来源SKU, _mapping_path(item, "来源").casefold()):
        _mapping_path(item, "标准")
        for item in mappings
        if item.启用映射
        and _mapping_path(item, "来源").casefold()
        != _mapping_path(item, "标准").casefold()
    }
    id_to_target = {
        original_id: target
        for source_key, target in targets.items()
        for original_id in by_source.get(source_key, [])
    }
    if not id_to_target:
        return parameters
    moved: dict[str, list[str]] = defaultdict(list)
    retained: list[TraceableParameter] = []
    for item in parameters:
        keep_ids: list[str] = []
        for original_id in item.original_ids:
            target = id_to_target.get(original_id)
            if target and target.casefold() != parameter_path(item.parameter).casefold():
                moved[target.casefold()].append(original_id)
            else:
                keep_ids.append(original_id)
        if keep_ids:
            retained.append(TraceableParameter(item.parameter, tuple(keep_ids)))
    result: list[TraceableParameter] = []
    for item in retained:
        extra_ids = tuple(moved.pop(parameter_path(item.parameter).casefold(), []))
        result.append(TraceableParameter(item.parameter, item.original_ids + extra_ids))
    if moved:
        missing = "、".join(sorted(moved)[:3])
        raise ValueError(f"字段映射指向不存在的最终字段：{missing}")
    return result


def validate_final_traceability(
    parameters: list[TraceableParameter],
    ledger: list[SourceParameter],
    *,
    expected_paths_by_id: dict[str, str] | None = None,
    deleted_ids: set[str] | None = None,
) -> dict:
    """确保来源 ID 唯一进入最终字段或删除审计，且基准字段未被改写。"""
    from features.parameter_extraction.markdown_merge_service import parameter_path

    by_id = {item.original_id: item for item in ledger}
    if len(by_id) != len(ledger):
        raise ValueError("溯源账本存在重复 original_id")
    deleted_ids = deleted_ids or set()
    unknown_deleted = deleted_ids - set(by_id)
    if unknown_deleted:
        raise ValueError(f"删除审计引用未知 ID：{sorted(unknown_deleted)[0]}")
    seen: dict[str, int] = {}
    base_positions: list[tuple[int, int]] = []
    for row_index, item in enumerate(parameters, start=1):
        for original_id in item.original_ids:
            if original_id in deleted_ids:
                raise ValueError(f"已删除 ID 仍出现在最终字段：{original_id}")
            record = by_id.get(original_id)
            if record is None:
                raise ValueError(f"最终字段引用未知 ID：{original_id}")
            if original_id in seen:
                raise ValueError(f"ID {original_id} 映射到多个最终字段")
            seen[original_id] = row_index
            if record.source_type == "base_sku":
                expected_path = (expected_paths_by_id or {}).get(
                    original_id, record.original_path
                )
                if parameter_path(item.parameter) != expected_path or item.parameter.参数值 != record.value:
                    raise ValueError(f"基准字段被改写：{record.original_id}")
                base_positions.append((record.position, row_index))
    missing = sorted(set(by_id) - set(seen) - deleted_ids)
    if missing:
        raise ValueError(f"最终字段遗漏 ID：{'、'.join(missing[:8])}")
    if base_positions != sorted(base_positions):
        raise ValueError("基准字段相对顺序被改变")
    return {
        "passed": True,
        "input_id_count": len(ledger),
        "covered_id_count": len(seen),
        "deleted_id_count": len(deleted_ids),
        "output_row_count": len(parameters),
    }


def build_traceability_workbook(
    parameters_by_category: dict[str, list[TraceableParameter]],
    ledger_by_category: dict[str, list[SourceParameter]],
    output_path: Path,
    *,
    removals_by_category: dict[str, list[dict]] | None = None,
) -> Path:
    """生成每个分类一个 Sheet 的字段反查表，隐藏内部 ID 审计列。"""
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    header_fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    table_border = Border(
        left=Side(style="thin", color="A6A6A6"),
        right=Side(style="thin", color="A6A6A6"),
        top=Side(style="thin", color="A6A6A6"),
        bottom=Side(style="thin", color="A6A6A6"),
    )

    for category, parameters in parameters_by_category.items():
        sheet = workbook.create_sheet(_safe_sheet_name(category, workbook.sheetnames))
        ledger = ledger_by_category.get(category, [])
        by_id = {item.original_id: item for item in ledger}
        sources = _ordered_sources(ledger)

        for column, value in enumerate(["一级", "二级", "统一参数名称"], start=1):
            sheet.cell(1, column, value)
            sheet.merge_cells(start_row=1, start_column=column, end_row=2, end_column=column)
        column = 4
        source_columns: dict[tuple[str, str], int] = {}
        for source_file, sku, source_type in sources:
            label = "新增字段" if source_type == "additional" else f"SKU：{sku}"
            if source_type == "additional" and source_file:
                label = f"新增字段：{source_file}"
            sheet.cell(1, column, label)
            sheet.merge_cells(start_row=1, start_column=column, end_row=1, end_column=column + 1)
            sheet.cell(2, column, "原始完整路径")
            sheet.cell(2, column + 1, "参数值")
            source_columns[(source_file, sku)] = column
            column += 2
        audit_column = column
        sheet.cell(1, audit_column, "original_id")
        sheet.merge_cells(start_row=1, start_column=audit_column, end_row=2, end_column=audit_column)
        status_column = audit_column + 1
        source_column = audit_column + 2
        sheet.cell(1, status_column, "字段状态")
        sheet.merge_cells(start_row=1, start_column=status_column, end_row=2, end_column=status_column)
        sheet.cell(1, source_column, "合并新增来源")
        sheet.merge_cells(start_row=1, start_column=source_column, end_row=2, end_column=source_column)

        for row in (1, 2):
            for cell in sheet[row]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        for item in parameters:
            parameter = item.parameter
            row = sheet.max_row + 1
            sheet.cell(row, 1, parameter.一级)
            sheet.cell(row, 2, parameter.二级)
            sheet.cell(row, 3, parameter.参数名称)
            grouped: dict[tuple[str, str], list[SourceParameter]] = defaultdict(list)
            for original_id in item.original_ids:
                record = by_id.get(original_id)
                if record:
                    grouped[(record.source_file, record.sku)].append(record)
            for key, records in grouped.items():
                target_column = source_columns[key]
                sheet.cell(row, target_column, "\n".join(record.original_path for record in records))
                sheet.cell(row, target_column + 1, "\n".join(record.value for record in records))
            sheet.cell(row, audit_column, ",".join(item.original_ids))
            has_base = any(
                by_id.get(original_id) and by_id[original_id].source_type == "base_sku"
                for original_id in item.original_ids
            )
            sheet.cell(row, status_column, "原有" if has_base else "新增")
            source_labels = [
                f"{by_id[original_id].sku} / {by_id[original_id].source_file}"
                for original_id in item.original_ids
                if original_id in by_id and by_id[original_id].source_type != "base_sku"
            ]
            sheet.cell(row, source_column, "\n".join(dict.fromkeys(source_labels)))
            for cell in sheet[row]:
                cell.alignment = Alignment(vertical="top", wrap_text=True)

        # 仅合并连续的同层级值：一级按值分组，二级必须同时属于同一一级。
        _merge_repeated_hierarchy_cells(sheet)
        _apply_table_borders(sheet, table_border)

        widths = [18, 22, 24] + [42, 48] * len(sources) + [28, 12, 34]
        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width
        sheet.column_dimensions[get_column_letter(audit_column)].hidden = True
        sheet.freeze_panes = "D3"
        sheet.auto_filter.ref = f"A2:{get_column_letter(audit_column)}{max(sheet.max_row, 2)}"
        sheet.sheet_view.showGridLines = False

    removal_rows = [
        {"分类": category, **item}
        for category, items in (removals_by_category or {}).items()
        for item in items
    ]
    if removal_rows:
        sheet = workbook.create_sheet("删除审计")
        headers = ["分类", "original_id", "来源 SKU", "来源文件", "原始完整路径", "参数值", "目标路径", "删除原因"]
        sheet.append(headers)
        for item in removal_rows:
            sheet.append([
                item.get("分类", ""), item.get("original_id", ""), item.get("sku", ""),
                item.get("source_file", ""), item.get("original_path", ""), item.get("value", ""),
                item.get("target_path", ""), item.get("reason", ""),
            ])
        for cell in sheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        for index, width in enumerate([18, 16, 18, 32, 42, 42, 42, 28], start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = f"A1:H{max(sheet.max_row, 1)}"
        sheet.sheet_view.showGridLines = False

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    workbook.close()
    return output_path


def _merge_repeated_hierarchy_cells(sheet: openpyxl.worksheet.worksheet.Worksheet) -> None:
    def merge_group(start: int, end: int, column: int) -> None:
        if end <= start:
            return
        sheet.merge_cells(start_row=start, start_column=column, end_row=end, end_column=column)
        sheet.cell(start, column).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    last_row = sheet.max_row
    primary_start = 3
    while primary_start <= last_row:
        primary = sheet.cell(primary_start, 1).value
        primary_end = primary_start
        while primary_end < last_row and sheet.cell(primary_end + 1, 1).value == primary:
            primary_end += 1
        merge_group(primary_start, primary_end, 1)

        secondary_start = primary_start
        while secondary_start <= primary_end:
            secondary = sheet.cell(secondary_start, 2).value
            secondary_end = secondary_start
            while secondary_end < primary_end and sheet.cell(secondary_end + 1, 2).value == secondary:
                secondary_end += 1
            merge_group(secondary_start, secondary_end, 2)
            secondary_start = secondary_end + 1
        primary_start = primary_end + 1


def _apply_table_borders(
    sheet: openpyxl.worksheet.worksheet.Worksheet,
    border: Border,
) -> None:
    """为对比表保留框线，并将合并单元格的边框扩展到整个合并区域。"""
    for row in sheet.iter_rows(
        min_row=1,
        max_row=sheet.max_row,
        min_col=1,
        max_col=sheet.max_column,
    ):
        for cell in row:
            if not isinstance(cell, MergedCell):
                cell.border = border

    # openpyxl 将合并区域的边框存储在左上角单元格；显式格式化可将框线写入区域四周。
    for merged_range in sheet.merged_cells.ranges:
        merged_range.format()


def _ordered_sources(ledger: list[SourceParameter]) -> list[tuple[str, str, str]]:
    seen: set[tuple[str, str]] = set()
    result: list[tuple[str, str, str]] = []
    for item in sorted(ledger, key=lambda value: (value.source_order, value.position)):
        key = (item.source_file, item.sku)
        if key not in seen:
            seen.add(key)
            result.append((item.source_file, item.sku, item.source_type))
    return result


def _safe_sheet_name(category: str, existing: list[str]) -> str:
    candidate = str(category).strip() or "未命名分类"
    for character in '[]:*?/\\':
        candidate = candidate.replace(character, "_")
    candidate = candidate[:31]
    if candidate not in existing:
        return candidate
    suffix = 2
    while f"{candidate[:28]}_{suffix}" in existing:
        suffix += 1
    return f"{candidate[:28]}_{suffix}"
