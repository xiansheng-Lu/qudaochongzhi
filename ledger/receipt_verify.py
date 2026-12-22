# -*- coding: utf-8 -*-
"""充值回执与台账核验。"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from ledger.recharge_ledger import parse_money, round_money


def _norm_name(value: Any) -> str:
    text = str(value or "")
    text = re.sub(r"\s+", "", text)
    return text.replace("（", "(").replace("）", ")")


def verify_receipt_records(
    records: list[dict[str, str]],
    entries: list[dict[str, Any]],
) -> tuple[bool, list[tuple[dict[str, str], dict[str, Any]]], list[str]]:
    """逐条核对资金账户回执与台账。

    核验口径：每条回执必须为支出方向，且同时满足三项才匹配成功：
    1. 回执上的公司名称（客户主体）与台账「主体名称」一致；
    2. 账户ID一致；
    3. 回执金额与台账「应充值金额（币）」一致。
    同一条台账记录只能被一条回执记录占用；全部匹配才算核验通过。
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
        company = str(record.get("company") or "").strip()
        if not company:
            issues.append(f"回执第 {index} 条未识别到客户主体（公司名称），无法核对")
            continue
        amount = round_money(Decimal(amount))
        indexed: list[tuple[int, dict[str, Any]]] = []
        for position, entry in enumerate(remaining):
            if (entry.get("account_id") or "").strip() != account_id:
                continue
            entry_amount = parse_money(entry.get("recharge_amount_coin") or "")
            if entry_amount is None:
                continue
            if round_money(Decimal(entry_amount)) == amount:
                indexed.append((position, entry))
        candidates = [entry for _position, entry in indexed]
        if not candidates:
            issues.append(
                f"回执第 {index} 条（账户 {account_id}，金额 {amount}）在台账中无对应记录"
            )
            continue

        def _priority(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
            position, entry = item
            status = str(entry.get("workflow_status") or "").strip()
            verified = 0 if status != "已复核" else 1
            published = 0 if status == "已发布" else 1
            return (verified, published, -position)

        ordered = [entry for _position, entry in sorted(indexed, key=_priority)]
        unverified = [
            entry for entry in ordered
            if str(entry.get("workflow_status") or "").strip() != "已复核"
        ]
        if not unverified:
            issues.append(
                f"回执第 {index} 条（账户 {account_id}，金额 {amount}）对应台账记录已复核，不重复核验"
            )
            continue
        target = next(
            (entry for entry in ordered if _norm_name(entry.get("entity_name")) == _norm_name(company)),
            None,
        )
        if target is None:
            named = [entry for entry in ordered if str(entry.get("entity_name") or "").strip()]
            if named:
                issues.append(
                    f"回执第 {index} 条（账户 {account_id}，金额 {amount}）客户主体「{company}」"
                    f"与台账主体「{named[0].get('entity_name', '')}」不一致"
                )
            else:
                entry_id = ordered[0].get("entry_id", "")
                issues.append(
                    f"回执第 {index} 条（账户 {account_id}，金额 {amount}）对应台账条目 {entry_id} "
                    "未登记主体名称，无法核对客户主体"
                )
            continue
        remaining.remove(target)
        matched.append((record, target))

    return not issues, matched, issues
