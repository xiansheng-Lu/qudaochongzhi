# -*- coding: utf-8 -*-
"""
充值工单 Excel 导出模块

将一条充值工单渲染为单笔 xlsx 文件，推送到充值运营群。
运营根据工单前往第三方平台完成充值，机器人不再参与下游充值与归档流程。

字段（列）：订单号 / 客户 / 平台 / 账户ID / 充值金额 / 发起人 / 创建时间
文件名：{order_id}.xlsx（即 RC-YYYYMMDD-NNN.xlsx）
"""
from __future__ import annotations

import io
from typing import Any, Callable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import database

# 平台内部编码 → 显示名
PLATFORM_LABEL = {
    "dy_qianchuan": "抖音千川",
    "xhs_ads": "小红书聚光",
}

# 工单列定义：(列标题, 取值函数, 列宽, 数字格式)
# 取值函数接收订单字典，返回该列要写入的值
_COLUMNS: list[tuple[str, Callable[[dict[str, Any]], Any], int, str | None]] = [
    ("订单号", lambda o: o.get("order_id", ""), 20, None),
    ("客户", lambda o: o.get("customer_name", ""), 18, None),
    ("平台", lambda o: PLATFORM_LABEL.get(o.get("platform", ""), o.get("platform", "")), 14, None),
    ("账户ID", lambda o: str(o.get("account_id", "")), 18, None),
    ("充值金额", lambda o: o.get("recharge_amount", 0) or 0, 14, "¥#,##0.00"),
    ("发起人", lambda o: database.get_user_name(o.get("requester", "")), 30, None),
    ("创建时间", lambda o: o.get("created_at", ""), 20, None),
]

_HEADER_FONT = Font(name="微软雅黑", bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_CELL_FONT = Font(name="微软雅黑", size=11)
_CENTER = Alignment(horizontal="center", vertical="center")
_LEFT = Alignment(horizontal="left", vertical="center")
_THIN = Side(style="thin", color="BFBFBF")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def render_workorder_xlsx(order: dict[str, Any]) -> bytes:
    """
    渲染单笔充值工单为 xlsx，返回文件字节流。

    :param order: database.create_order / get_order 返回的订单字典
    :return: xlsx 文件二进制内容，可直接用于 client.upload_media
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "充值工单"

    # 表头行
    for col_idx, (title, _getter, width, _fmt) in enumerate(_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=title)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = _CENTER
        cell.border = _BORDER
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    # 数据行（单笔工单固定第 2 行）
    for col_idx, (_title, getter, _width, fmt) in enumerate(_COLUMNS, start=1):
        value = getter(order)
        cell = ws.cell(row=2, column=col_idx, value=value)
        cell.font = _CELL_FONT
        cell.alignment = _LEFT if col_idx == 2 else _CENTER  # 客户名左对齐，其余居中
        cell.border = _BORDER
        if fmt:
            cell.number_format = fmt

    # 冻结首行，便于运营查看
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
