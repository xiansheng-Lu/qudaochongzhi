# -*- coding: utf-8 -*-
"""充值完成通知（发往外部需求群）文案生成。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


def _coin_text(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        number = Decimal(text)
    except InvalidOperation:
        return text
    return format(number.quantize(Decimal("0.01")).normalize(), "f")


def format_customer_notice(
    entries: list[dict[str, Any]],
    with_image: bool = True,
) -> str:
    """按核验命中的台账条目生成外部群「充值完成」文案。"""
    customers: list[str] = []
    accounts: list[tuple[str, str]] = []
    total = Decimal("0.00")
    for entry in entries:
        customer = str(entry.get("customer_name") or "").strip()
        if customer and customer not in customers:
            customers.append(customer)
        account_id = str(entry.get("account_id") or "").strip()
        coin_text = _coin_text(entry.get("recharge_amount_coin"))
        if account_id:
            accounts.append((account_id, coin_text))
        try:
            total += Decimal(str(entry.get("recharge_amount_coin") or "0"))
        except (InvalidOperation, ValueError):
            pass
    lines = ["【充值完成通知】"]
    if customers:
        lines.append("客户：" + "、".join(customers))
    lines.append("充值账号ID及金额（币）：")
    for account_id, coin_text in accounts:
        lines.append(f"{account_id}        {coin_text}")
    lines.append(f"合计充值：{_coin_text(total)}")
    lines.append("已完成充值，回执截图见下方。" if with_image else "已完成充值，请查收。")
    return "\n".join(lines)
