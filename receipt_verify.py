# -*- coding: utf-8 -*-
"""充值回执与台账核验。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from recharge_ledger import parse_money, round_money


def verify_receipt_records(
    records: list[dict[str, str]],
    entries: list[dict[str, Any]],
) -> tuple[bool, list[tuple[dict[str, str], dict[str, Any]]], list[str]]:
    """逐条核对资金账户回执与台账。

    核验口径：每条回执必须为支出方向，且能在台账中按「账户ID + 应充值金额（币）」
    找到尚未被其他回执记录占用的同一条记录；全部匹配才算核验通过。
    """
    if not records:
        return False, [], ["未识别到回执记录"]

    issues: list[str] = []
    remaining = list(entries)
    matched: list[tuple[dict[str, str], dict[str, Any]]] = []

    for index, record in enumerate(records, start=1):
        account_id = (record.get("account_id") or "").strip()
        amount = parse_money(record.get("amount") or "")
        if not account_id or amount is None:
            issues.append(f"回执第 {index} 条信息不完整（账户或金额缺失）")
            continue
        if record.get("direction") and record["direction"] != "支出":
            issues.append(f"回执第 {index} 条方向不是支出（账户 {account_id}）")
            continue
        amount = round_money(Decimal(amount))
        target = None
        for entry in remaining:
            entry_amount = parse_money(entry.get("recharge_amount_coin") or "")
            if (
                (entry.get("account_id") or "").strip() == account_id
                and entry_amount is not None
                and round_money(Decimal(entry_amount)) == amount
            ):
                target = entry
                break
        if target is None:
            issues.append(
                f"回执第 {index} 条（账户 {account_id}，金额 {amount}）在台账中无对应记录"
            )
            continue
        remaining.remove(target)
        matched.append((record, target))

    return not issues, matched, issues
