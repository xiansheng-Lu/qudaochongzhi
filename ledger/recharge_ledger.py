# -*- coding: utf-8 -*-
"""渠道充值台账字段定义与需求解析。"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

from recharge import recharge_detector


LEDGER_GROUPS: list[tuple[str, int, int]] = [
    ("客户下单（运营填）", 0, 12),
    ("到款情况（财务填）", 13, 17),
    ("退款情况（财务填）", 18, 22),
]

LEDGER_FIELDS: list[tuple[str, str]] = [
    ("下单日期", "order_date"),
    ("投放平台", "platform"),
    ("端口（渠道-端口）", "channel_port"),
    ("客户名称", "customer_name"),
    ("主体名称", "entity_name"),
    ("账户ID", "account_id"),
    ("对客政策", "customer_policy"),
    ("下单金额（现金）", "order_amount_cash"),
    ("应充值金额（币）", "recharge_amount_coin"),
    ("对外打款金额", "outbound_payment_amount"),
    ("服务费金额（现金）", "service_fee_amount"),
    ("提单号", "ticket_no"),
    ("对内政策", "internal_policy"),
    ("撤资留抵金额", "offset_amount"),
    ("到款金额", "received_amount"),
    ("到款时间", "received_at"),
    ("打款人", "payer"),
    ("到款主体", "paying_entity"),
    ("退款金额（现金）", "refund_amount"),
    ("渠道收款账户", "channel_collection_account"),
    ("收款账号", "collection_account_no"),
    ("开户行", "bank_name"),
    ("备注", "remark"),
]

_AMOUNT_KEYS = {
    "order_amount_cash", "recharge_amount_coin", "outbound_payment_amount",
    "service_fee_amount", "offset_amount", "received_amount", "refund_amount",
}

# ===== 固定计算公式（2026-12-15 定稿，经复刻版台账 12 行真实数据逐行验证）=====
# 政策列统一存乘数形式：点位 8.5% -> 乘数 1.085，0% -> 1。点位数值可变，公式固定不变。
#
# 应充值金额（币） = 下单金额（现金） x (1 + 对客政策点位)   即 现金 x 政策乘数
# 下单金额（现金） = 应充值金额（币） / (1 + 对客政策点位)   即 币 / 政策乘数
# 对外打款金额     = 应充值金额（币） / (1 + 对内政策点位)   即 币 / 对内乘数
#
# 约束一：对外打款必须从"币"出发用对内政策计算，不得用对客政策，也不得从下单金额串算
#         （下单金额已四舍五入，串算会产生分币误差：18248.85x1.085/1.035=19130.44，真值 19800.00/1.035=19130.43）。
# 约束二：结果一律保留两位小数、四舍五入（ROUND_HALF_UP）。
MONEY_QUANT = Decimal("0.01")


def round_money(value: Decimal) -> Decimal:
    """金额统一保留两位小数、四舍五入。"""
    return value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def coin_from_cash(cash_amount: Optional[Decimal], policy_value: str) -> Optional[Decimal]:
    """应充值金额（币）= 下单金额（现金）x 对客政策乘数。"""
    if cash_amount is None or not policy_value:
        return None
    return round_money(cash_amount * Decimal(policy_value))


def cash_from_coin(recharge_amount: Optional[Decimal], policy_value: str) -> Optional[Decimal]:
    """下单金额（现金）= 应充值金额（币）/ 对客政策乘数。"""
    if recharge_amount is None or not policy_value:
        return None
    return round_money(recharge_amount / Decimal(policy_value))


def outbound_from_coin(
    recharge_amount: Optional[Decimal], internal_policy_value: str
) -> Optional[Decimal]:
    """对外打款金额 = 应充值金额（币）/ 对内政策乘数。"""
    if recharge_amount is None or not internal_policy_value:
        return None
    return round_money(recharge_amount / Decimal(internal_policy_value))


@dataclass
class LedgerEntry:
    """一条渠道充值台账记录。字段与完整台账表头一一对应。"""
    entry_id: str = ""
    order_date: str = ""
    platform: str = ""
    channel_port: str = ""
    customer_name: str = ""
    entity_name: str = ""
    account_id: str = ""
    customer_policy: str = ""
    order_amount_cash: Optional[Decimal] = None
    recharge_amount_coin: Optional[Decimal] = None
    outbound_payment_amount: Optional[Decimal] = None
    service_fee_amount: Optional[Decimal] = None
    ticket_no: str = ""
    internal_policy: str = ""
    offset_amount: Optional[Decimal] = None
    received_amount: Optional[Decimal] = None
    received_at: str = ""
    payer: str = ""
    paying_entity: str = ""
    refund_amount: Optional[Decimal] = None
    channel_collection_account: str = ""
    collection_account_no: str = ""
    bank_name: str = ""
    remark: str = ""
    source_text: str = ""
    requester: str = ""
    parse_status: str = "待核对"
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in _AMOUNT_KEYS:
            value = data.get(key)
            data[key] = str(value) if value is not None else None
        return data


def _clean(value: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).strip("：:；;，,")


def _labeled(text: str, *labels: str) -> Optional[str]:
    """按中文标签取值，只取同一行的内容。"""
    for label in labels:
        match = re.compile(rf"(?:{re.escape(label)})\s*[：:]\s*([^\r\n]+)").search(text)
        if match:
            return _clean(match.group(1))
    return None


def _money(value: Optional[str]) -> Optional[Decimal]:
    if value is None:
        return None
    cleaned = re.sub(r"[¥￥,，\s元块]", "", str(value))
    match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not match:
        return None
    try:
        return Decimal(match.group(0)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


parse_money = _money


def _platform_label(text: str, channel_port: str) -> str:
    """只按需求文字标平台：有单号标代运营，否则有渠道标渠道。"""
    if "代运营" in text or re.search(r"(?:订单号|单号)\s*[：:]", text):
        return "代运营"
    if _labeled(text, "投放平台", "平台"):
        return _labeled(text, "投放平台", "平台")
    if channel_port:
        return "渠道"
    return "待确认"


def build_entry_from_text(
    text: str,
    requester: str = "",
    order_date: Optional[str] = None,
) -> tuple[LedgerEntry, Any]:
    """解析内部群充值需求，生成待核对台账记录。

    只按显式标签写入对应字段，不做截图类型推断，不把打款截图写入退款字段。
    """
    intent = recharge_detector.detect(text)
    if not intent.matched:
        return LedgerEntry(), intent

    channel_port = _labeled(text, "渠道合作方", "渠道端口", "端口") or ""
    customer_policy = _labeled(text, "对客政策", "政策") or ""
    order_amount = _money(_labeled(text, "下单金额", "充值金额")) or _money(str(intent.amount) if intent.amount is not None else None)
    recharge_amount = _money(_labeled(text, "应充值金额", "应充值")) or order_amount

    entry = LedgerEntry(
        order_date=order_date or datetime.now().strftime("%Y-%m-%d"),
        platform=_platform_label(text, channel_port),
        channel_port=channel_port,
        customer_name=_labeled(text, "客户名称", "客户") or intent.customer_name or "",
        entity_name=_labeled(text, "主体名称", "营业执照名称", "执照名称") or "",
        account_id=_labeled(text, "充值账号ID", "账户ID", "账户号", "账号ID") or intent.account_id or "",
        customer_policy=customer_policy,
        order_amount_cash=order_amount,
        recharge_amount_coin=recharge_amount,
        source_text=text,
        requester=requester,
    )
    return entry, intent


def row_values(entry: dict[str, Any]) -> list[Any]:
    """把台账记录转成 Excel 行，顺序与 LEDGER_FIELDS 一致。"""
    values: list[Any] = []
    for _label, key in LEDGER_FIELDS:
        value = entry.get(key)
        if key in _AMOUNT_KEYS and value not in (None, ""):
            value = float(Decimal(str(value)))
        values.append(value if value is not None else None)
    return values
