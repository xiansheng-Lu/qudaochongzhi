# -*- coding: utf-8 -*-
"""充值台账 Excel 导出模块。"""
from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import recharge_ledger


# 样式常量与 output/渠道充值台账_2026-11_复刻.xlsx 保持一致（2026-12-15 同步）。
_CELL_FONT = Font(name="微软雅黑", size=11)
_TICKET_CHANNEL_FONT = Font(name="微软雅黑", size=11, color="FFDE322C")
_HEADER_FONT = Font(name="微软雅黑", size=12, bold=True)
_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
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


_AMOUNT_COLUMNS = {col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1) if key in recharge_ledger._AMOUNT_KEYS}
_ACCOUNT_ID_COLUMN = next(col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1) if key == "account_id")
_TICKET_NO_COLUMN = next(col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1) if key == "ticket_no")


def render_ledger_xlsx(entries: list[dict[str, Any]]) -> bytes:
    """把台账记录渲染为完整 Excel 台账，返回字节流。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "充值台账"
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
        cell.font = _HEADER_FONT
        cell.fill = PatternFill("solid", fgColor=_FIELD_FILLS[col_idx - 1])
        cell.alignment = _CENTER
        cell.border = _BORDER
        ws.column_dimensions[get_column_letter(col_idx)].width = _WIDTHS[col_idx - 1]

    for row_idx, entry in enumerate(entries, start=3):
        ws.row_dimensions[row_idx].height = _ROW_HEIGHT_DATA
        for col_idx, value in enumerate(recharge_ledger.row_values(entry), start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.font = _CELL_FONT
            cell.alignment = _CENTER
            cell.border = _BORDER
            if col_idx in _DATA_FILLS:
                cell.fill = PatternFill("solid", fgColor=_DATA_FILLS[col_idx])
            if col_idx == _TICKET_NO_COLUMN and value == "渠道":
                cell.font = _TICKET_CHANNEL_FONT
            if col_idx == _ACCOUNT_ID_COLUMN and value:
                cell.number_format = "@"
            elif col_idx in _AMOUNT_COLUMNS and value not in (None, ""):
                cell.number_format = _MONEY_FORMAT

    # 同一笔打款覆盖多个账户时，到款金额、到款时间按 payment_group 纵向合并展示
    merge_columns = [
        col for col, (_label, key) in enumerate(recharge_ledger.LEDGER_FIELDS, start=1)
        if key in ("received_amount", "received_at")
    ]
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
        if end > idx:
            for col in merge_columns:
                ws.merge_cells(
                    start_row=idx + 3, start_column=col,
                    end_row=end + 3, end_column=col,
                )
                for r in range(idx + 3, end + 4):
                    cell = ws.cell(row=r, column=col)
                    cell.font = _CELL_FONT
                    cell.alignment = _CENTER
                    cell.border = _BORDER
                    if col in _AMOUNT_COLUMNS:
                        cell.number_format = _MONEY_FORMAT
        idx = end + 1

    ws.freeze_panes = "A3"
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
