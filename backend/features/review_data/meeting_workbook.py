"""会议审核 Excel 契约；决策校验在 field_review，来源清单以服务端为准。"""
from __future__ import annotations

from collections import defaultdict
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZipFile, BadZipFile

import openpyxl
from openpyxl.drawing.image import Image
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

OLD_HEADERS = ["原字段序号", "原参数字段", "最新参数字段", "原始示例参数值", "处理方式", "参数图", "主图详情路径", "备注"]
HEADERS = [*OLD_HEADERS[:-1], "疑问", "备注"]
ACTIONS = ("映射", "拆分映射", "合并映射", "忽略")
MARKER = "lark-meeting-review-v2"
SYSTEM = "_系统信息"
DETAIL = "来源明细"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def _literal(sheet, values):
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"  # 用户文本不得变成 Excel 公式。


def _style(sheet, widths):
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor="1E3A5F")
        cell.font = Font(color="FFFFFF", bold=True)
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[openpyxl.utils.get_column_letter(index)].width = width
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.fill = PatternFill("solid", fgColor="EFF6FF" if cell.column in (3, 5, 8) else "F8FAFC")


def write_meeting_workbook(export: dict, destination: Path) -> Path:
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    grouped = defaultdict(list)
    selected = set(export.get("selected_ids") or [field["id"] for field in export["fields"]])
    for field in export["fields"]:
        if field["id"] not in selected:
            continue
        grouped[(field["major"], field["minor"])].append(field)
    sheets = {}
    for index, (scope, fields) in enumerate(grouped.items(), 1):
        name = re.sub(r"[\[\]:*?/\\]", "_", scope[1])[:25] or "小类"
        name = f"{index}_{name}"
        sheet = workbook.create_sheet(name)
        sheets[name] = list(scope)
        _literal(sheet, HEADERS)
        by_id = {item["id"]: item for item in fields}
        for number in export["orders"][json.dumps(list(scope), ensure_ascii=False)]:
            field = by_id[number]
            sample = field["sample"]
            for decision in field.get("prefill") or [{"target": field["source"], "action": "映射", "note": ""}]:
                _literal(sheet, [number, field["source"], decision["target"], sample["value"],
                                 decision["action"] or "映射", "原图缺失", sample["detail_path"], "", ""])
                row = sheet.max_row
                image_path = sample.get("image_path")
                if image_path and Path(image_path).is_file():
                    # 每次从独立字节流嵌入，保存完整图片数据，仅调整显示尺寸。
                    image = Image(BytesIO(Path(image_path).read_bytes()))
                    scale = min(240 / image.width, 250 / image.height, 1)
                    image.width, image.height = image.width * scale, image.height * scale
                    sheet.cell(row, 6, "")
                    sheet.add_image(image, f"F{row}")
                    sheet.row_dimensions[row].height = max(60, image.height * .75 + 8)
                else:
                    sheet.row_dimensions[row].height = 60
                question_path = (field.get("question") or {}).get("rendered_path")
                if question_path:
                    if not Path(question_path).is_file():
                        raise ValueError(f"原字段 {number} 的疑问图片不存在，请重新保存疑问")
                    question = Image(question_path)
                    scale = min(360 / question.width, 520 / question.height, 1)
                    question.width, question.height = question.width * scale, question.height * scale
                    sheet.add_image(question, f"H{row}")
                    sheet.row_dimensions[row].height = max(sheet.row_dimensions[row].height, question.height * .75 + 8)
        _style(sheet, [12, 42, 42, 38, 15, 36, 48, 52, 34])
        validation = DataValidation(type="list", formula1='"' + ",".join(ACTIONS) + '"', allow_blank=True)
        validation.errorTitle, validation.error = "请选择处理方式", "映射、拆分映射、合并映射或忽略"
        validation.showErrorMessage, validation.errorStyle = True, "stop"
        sheet.add_data_validation(validation)
        validation.add("E2:E1048576")
    detail = workbook.create_sheet(DETAIL)
    _literal(detail, ["原字段序号", "产品大类", "产品小类", "SKU", "原始参数值", "主图详情路径", "样例"])
    for field in export["fields"]:
        if field["id"] not in selected:
            continue
        for occurrence in field["occurrences"]:
            _literal(detail, [field["id"], field["major"], field["minor"], occurrence["sku"],
                              occurrence["value"], occurrence["detail_path"],
                              "主表原图" if occurrence == field["sample"] else ""])
    _style(detail, [12, 22, 22, 26, 60, 60, 15])
    system = workbook.create_sheet(SYSTEM)
    metadata = {"format": MARKER, "task_id": export["task_id"], "export_id": export["export_id"],
                "baseline": export["baseline"], "sheets": sheets, "selected_ids": sorted(selected),
                "fields": [{key: f[key] for key in ("id", "source", "major", "minor")} for f in export["fields"] if f["id"] in selected]}
    _literal(system, ["键", "值"])
    for key, value in metadata.items():
        # 清单逐条保存，避免 Excel 单元格 32767 字符上限。
        if key == "fields":
            for field in value:
                _literal(system, ["field", json.dumps(field, ensure_ascii=False)])
        else:
            _literal(system, [key, json.dumps(value, ensure_ascii=False)])
    system.sheet_state = "hidden"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp")
    try:
        workbook.save(temporary)
        temporary.replace(destination)
    finally:
        workbook.close()
        temporary.unlink(missing_ok=True)
    return destination


def read_meeting_workbook(content: bytes) -> tuple[dict, list[dict]]:
    if not content or len(content) > MAX_UPLOAD_BYTES:
        raise ValueError("会议 Excel 为空或超过 50 MB")
    try:
        with ZipFile(BytesIO(content)) as archive:
            if len(archive.infolist()) > 20000 or sum(item.file_size for item in archive.infolist()) > 300 * 1024 * 1024:
                raise ValueError("会议 Excel 解压后过大")
        workbook = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
    except (BadZipFile, KeyError, OSError) as error:
        raise ValueError("不是有效的会议 Excel") from error
    try:
        if SYSTEM not in workbook.sheetnames:
            raise ValueError("缺少会议表系统信息，请使用本任务导出的模板")
        metadata = {}
        for key, value in workbook[SYSTEM].iter_rows(min_row=2, max_col=2, values_only=True):
            if key != "field":
                try:
                    metadata[key] = json.loads(value)
                except (TypeError, ValueError) as error:
                    raise ValueError("会议表系统信息无效") from error
        if metadata.get("format") not in {MARKER, "lark-meeting-review-v1"} or not isinstance(metadata.get("sheets"), dict):
            raise ValueError("会议表格式版本无效")
        headers = HEADERS if metadata["format"] == MARKER else OLD_HEADERS
        rows = []
        for name, scope in metadata["sheets"].items():
            if name not in workbook.sheetnames:
                raise ValueError(f"缺少小类工作表：{name}")
            sheet = workbook[name]
            if list(next(sheet.iter_rows(max_row=1, max_col=len(headers), values_only=True))) != headers:
                raise ValueError(f"{name} 表头与会议模板不一致")
            for cells in sheet.iter_rows(min_row=2, max_col=len(headers)):
                values = [cell.value for cell in cells]
                if not any(value not in (None, "") for value in values):
                    continue
                if any(cell.data_type == "f" for cell in cells):
                    raise ValueError(f"{name} 第 {cells[0].row} 行不能使用公式")
                rows.append({"id": values[0], "source": str(values[1] or "").strip(),
                             "target": str(values[2] or "").strip(), "action": str(values[4] or "").strip(),
                             "note": str(values[-1] or "").strip(), "scope": scope,
                             "location": f"{name} 第 {cells[0].row} 行"})
                if len(rows) > 20000:
                    raise ValueError("会议表超过 20000 行")
        return metadata, rows
    finally:
        workbook.close()
