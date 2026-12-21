# -*- coding: utf-8 -*-
"""充值台账 Excel 样式与渲染模块。

- `new_ledger_workbook()`：创建带两行表头、列宽、冻结窗格的空台账工作簿；
- `write_entry_row()`：按台账样式写入一行数据；
- `merge_payment_rows()`：同批共用打款的多行合并到款金额、到款时间单元格；
- `add_mapping_sheet()`：新增「客户映射」工作表（账户ID、客户简称、主体名称、来源、更新时间）；
- `render_ledger_xlsx()`：按记录列表整表渲染（模板生成与测试用）。
"""
from __future__ import annotations

import io
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from ledger import recharge_ledger


# 样式常量与 output/渠道充值台账_2026-11_复刻.xlsx 保持一致（2026-12-16 逐格核对补齐）。
_CELL_FONT = Font(name="微软雅黑", size=11, color="FF000000")
_TICKET_CHANNEL_FONT = Font(name="微软雅黑", size=11, color="FFDE322C")
_PLATFORM_FONT = Font(name="微软雅黑", size=11, bold=True, color="FFFFFFFF")
_HEADER_FONT = Font(name="微软雅黑", size=12, bold=True, color="FF000000")
_HEADER_RED_FONT = Font(name="微软雅黑", size=12, bold=True, color="FFFF0000")
_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
_LEFT = Alignment(horizontal="left", vertical="center")
_THIN = Side(style="thin", color="BFBFBF")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)

# 第一行分组条底色：客户下单 / 到款情况 / 退款情况
_GROUP_FILLS = ("FF99BEFF", "FFFFC000", "FFFF9C99")
# 第二行表头逐列底色（23 列，与复刻版逐列一致）
_FIELD_FILLS = [
    "FFFFE270", "FFFFE270", "FFFFE270", "FFFFE270", "FFFFE270",
    "FFFFE270", "FFFFE270", "FFFFC9C7", "FFFFE270", "FFFFC9C7",
    "FFFFFFFF", "FFFFE270", "FFFFE270", "FFFFC000", "FFFFC000",
    "FFFFC000", "FFFFC000", "FFFFC000", "FFFF9C99", "FFFF9C99",
    "FFFF9C99", "FFFF9C99", "FFFF9C99",
]
# 数据行沿用复刻版：下单金额、对外打款金额两列带粉色底
_DATA_FILLS = {8: "FFFFC9C7", 10: "FFFFC9C7"}
# 列宽与复刻版一致
_WIDTHS = [
    20.75, 19.5, 24.25, 77.5, 67.0, 36.5, 21.5, 31.5, 30.0, 29.75, 35.25,
    26.75, 22.25, 25.25, 34.5, 34.5, 49.0, 25.25, 29.0, 25.25, 25.25, 25.25, 25.25,
]
_ROW_HEIGHT_HEADER = 37.5
_ROW_HEIGHT_DATA = 44.0
_MONEY_FORMAT = "#,##0.00"

LEDGER_SHEET_TITLE = "充值台账"
MAPPING_SHEET_TITLE = "客户映射"
MAPPING_HEADERS = ["账户ID", "客户简称", "主体名称", "来源", "更新时间"]
MAPPING_WIDTHS = [18.0, 22.0, 42.0, 10.0, 20.0]


_AMOUNT_COLUMNS = {col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1) if key in recharge_ledger._AMOUNT_KEYS}
_POLICY_COLUMNS = {col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1) if key in ("customer_policy", "internal_policy")}
_ACCOUNT_ID_COLUMN = next(col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1) if key == "account_id")
_TICKET_NO_COLUMN = next(col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1) if key == "ticket_no")
_PAYING_ENTITY_COLUMN = next(col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1) if key == "paying_entity")
# 复刻版表头红字列：对客政策、应充值金额（币）、对内政策
_HEADER_RED_COLUMNS = {7, 9, 13}
_PAYMENT_MERGE_COLUMNS = [
    col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1)
    if key in ("received_amount", "received_at")
]


def _cell_value(col_idx: int, value: Any) -> Any:
    """政策乘数按数值写入（复刻版为数值），避免 Excel 把数字识别为文本。"""
    if col_idx in _POLICY_COLUMNS and isinstance(value, str):
        try:
            return float(Decimal(value))
        except (InvalidOperation, ValueError):
            return value
    return value


def _apply_entry_cell_style(cell, col_idx: int, value: Any) -> None:
    """数据行单元格样式（与复刻版一致）。"""
    cell.font = _CELL_FONT
    cell.alignment = _CENTER
    cell.border = _BORDER
    cell.fill = PatternFill(fill_type=None)
    if col_idx in _DATA_FILLS:
        cell.fill = PatternFill("solid", fgColor=_DATA_FILLS[col_idx])
    if col_idx == 2:
        cell.font = _PLATFORM_FONT
        cell.fill = PatternFill("solid", fgColor="FF45B076")
    elif col_idx == _TICKET_NO_COLUMN:
        if value == "渠道":
            cell.font = _TICKET_CHANNEL_FONT
            cell.fill = PatternFill("solid", fgColor="FFFFE9E8")
        elif value not in (None, ""):
            cell.fill = PatternFill("solid", fgColor="FFFFFFFF")
    elif col_idx == _PAYING_ENTITY_COLUMN and value not in (None, ""):
        cell.fill = PatternFill("solid", fgColor="FFEBEBEB" if value == "回款" else "FFD6E5FF")
    if col_idx == _ACCOUNT_ID_COLUMN:
        cell.number_format = "@"
    elif col_idx in _AMOUNT_COLUMNS:
        cell.number_format = _MONEY_FORMAT


def new_ledger_workbook() -> Workbook:
    """创建带两行表头的空台账工作簿（只有「充值台账」一个工作表）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = LEDGER_SHEET_TITLE
    ws.row_dimensions[1].height = _ROW_HEIGHT_HEADER
    ws.row_dimensions[2].height = _ROW_HEIGHT_HEADER

    for group_idx, (name, start, end) in enumerate(recharge_ledger.LEDGER_GROUPS):
        ws.merge_cells(start_row=1, start_column=start + 1, end_row=1, end_column=end + 1)
        cell = ws.cell(row=1, column=start + 1, value=name)
        cell.font = _HEADER_FONT
        cell.fill = PatternFill("solid", fgColor=_GROUP_FILLS[group_idx])
        cell.alignment = _CENTER
        cell.border = _BORDER

    for col_idx, (label, _key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1):
        cell = ws.cell(row=2, column=col_idx, value=label)
        cell.font = _HEADER_RED_FONT if col_idx in _HEADER_RED_COLUMNS else _HEADER_FONT
        cell.fill = PatternFill("solid", fgColor=_FIELD_FILLS[col_idx - 1])
        cell.alignment = _CENTER
        cell.border = _BORDER
        ws.column_dimensions[get_column_letter(col_idx)].width = _WIDTHS[col_idx - 1]

    ws.freeze_panes = "A3"
    return wb


def write_entry_row(ws, row_idx: int, entry: dict[str, Any]) -> None:
    """按台账数据行样式把一条记录写入指定行（23 个业务列）。

    合并单元格区域内的非左上角单元格只补样式、不写值，避免覆盖合并内容。
    """
    ws.row_dimensions[row_idx].height = _ROW_HEIGHT_DATA
    for col_idx, value in enumerate(recharge_ledger.row_values(entry), start=1):
        cell = ws.cell(row=row_idx, column=col_idx)
        if isinstance(cell, MergedCell):
            _apply_entry_cell_style(cell, col_idx, value)
            continue
        cell.value = _cell_value(col_idx, value)
        _apply_entry_cell_style(cell, col_idx, cell.value)


def merge_payment_rows(ws, start_row: int, end_row: int) -> None:
    """同一笔打款覆盖多行时，到款金额、到款时间纵向合并（值保留在首行）。"""
    if end_row <= start_row:
        return
    for col in _PAYMENT_MERGE_COLUMNS:
        ws.merge_cells(start_row=start_row, start_column=col, end_row=end_row, end_column=col)
        for r in range(start_row, end_row + 1):
            cell = ws.cell(row=r, column=col)
            _apply_entry_cell_style(cell, col, cell.value)


def add_mapping_sheet(wb) -> None:
    """新增「客户映射」工作表（已存在则跳过）。"""
    if MAPPING_SHEET_TITLE in wb.sheetnames:
        return
    ws = wb.create_sheet(MAPPING_SHEET_TITLE)
    ws.row_dimensions[1].height = 28.0
    for col_idx, label in enumerate(MAPPING_HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=label)
        cell.font = _HEADER_FONT
        cell.fill = PatternFill("solid", fgColor="FFD9E1F2")
        cell.alignment = _CENTER
        cell.border = _BORDER
        ws.column_dimensions[get_column_letter(col_idx)].width = MAPPING_WIDTHS[col_idx - 1]
    ws.freeze_panes = "A2"


def write_mapping_row(ws, row_idx: int, values: list[Any]) -> None:
    """按客户映射样式写入一行。"""
    for col_idx, value in enumerate(values, start=1):
        cell = ws.cell(row=row_idx, column=col_idx, value=value)
        cell.font = _CELL_FONT
        cell.alignment = _LEFT
        cell.border = _BORDER
        if col_idx == 1 and value:
            cell.number_format = "@"


def render_ledger_xlsx(entries: list[dict[str, Any]]) -> bytes:
    """把台账记录渲染为完整 Excel 台账，返回字节流（模板生成与测试用）。"""
    wb = new_ledger_workbook()
    ws = wb[LEDGER_SHEET_TITLE]

    for row_idx, entry in enumerate(entries, start=3):
        write_entry_row(ws, row_idx, entry)

    # 同一笔打款覆盖多个账户时，到款金额、到款时间按 payment_group 纵向合并展示
    idx = 0
    while idx < len(entries):
        group_id = entries[idx].get("payment_group") or ""
        if not group_id:
            idx += 1
            continue
        end = idx
        while (
            end + 1 < len(entries)
            and (entries[end + 1].get("payment_group") or "") == group_id
        ):
            end += 1
        merge_payment_rows(ws, idx + 3, end + 3)
        idx = end + 1

    if entries:
        ws.auto_filter.ref = f"A2:{get_column_letter(len(recharge_ledger.LEDGER_FIELDS))}{2 + len(entries)}"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def write_ledger_xlsx(entries: list[dict[str, Any]], path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(render_ledger_xlsx(entries))
    return target
