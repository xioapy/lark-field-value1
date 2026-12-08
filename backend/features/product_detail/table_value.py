"""Parse the parameter table grid shared by rendering and image extraction."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass


_GROUP_MARKER = re.compile(r"\(\?<(g[1-9][0-9]*)>\)")
_TABLE_TYPE = re.compile(r'"type"\s*:\s*"table"')
_DIAGONAL_HEADER = re.compile(r"行\s*[:：]\s*(.+?)\s*[|｜]\s*列\s*[:：]\s*(.+)", re.DOTALL)


class TableValueError(ValueError):
    pass


@dataclass(frozen=True)
class TableCell:
    text: str
    rowspan: int = 1
    colspan: int = 1


@dataclass(frozen=True)
class ParameterTable:
    columns: int
    rows: list[list[TableCell]]


def parse_table_value(value: str, *, field_path: str = "") -> ParameterTable | None:
    if not value.lstrip().startswith("{"):
        return None

    name = f"表格「{field_path}」" if field_path else "表格"
    try:
        payload = json.loads(value)
    except json.JSONDecodeError as exc:
        if _TABLE_TYPE.search(value):
            raise TableValueError(f"{name}参数不是合法 JSON") from exc
        return None
    if not isinstance(payload, dict) or payload.get("type") != "table":
        return None
    rows = payload.get("rows")
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], list) or not rows[0]:
        raise TableValueError(f"{name} rows 必须是非空二维数组")
    width = len(rows[0])
    if any(not isinstance(row, list) or len(row) != width for row in rows):
        raise TableValueError(f"{name} rows 必须为矩形二维数组，请按原图更新表格 JSON")
    if any(not isinstance(cell, str) for row in rows for cell in row):
        raise TableValueError(f"{name}单元格必须是字符串")

    groups: dict[str, dict[tuple[int, int], str]] = {}
    cells: dict[tuple[int, int], TableCell] = {}
    for row_index, row in enumerate(rows):
        for column_index, text in enumerate(row):
            coordinate = (row_index, column_index)
            marker = _GROUP_MARKER.match(text)
            if marker:
                groups.setdefault(marker[1], {})[coordinate] = text[marker.end():]
                continue
            if coordinate == (0, 0) and (header := _DIAGONAL_HEADER.fullmatch(text.strip())):
                text = f"行：{header[1].strip()}｜列：{header[2].strip()}"
            cells[coordinate] = TableCell(text)

    for group, positions in groups.items():
        start_row, start_col = min(row for row, _ in positions), min(col for _, col in positions)
        rowspan = max(row for row, _ in positions) - start_row + 1
        colspan = max(col for _, col in positions) - start_col + 1
        anchor = (start_row, start_col)
        if len(positions) == 1:
            reason = "只有一个位置"
        elif len(positions) != rowspan * colspan:
            reason = "未完整覆盖矩形"
        elif any(text and pos != anchor for pos, text in positions.items()):
            reason = "覆盖位置带有正文"
        else:
            cells[anchor] = TableCell(positions[anchor], rowspan, colspan)
            continue
        coordinates = "、".join(f"R{row + 1}C{col + 1}" for row, col in sorted(positions))
        raise TableValueError(f"{name}合并组 {group} {reason}（{coordinates}）")

    return ParameterTable(width, [
        [cells[(row, col)] for col in range(width) if (row, col) in cells]
        for row in range(len(rows))
    ])
