# -*- coding: utf-8 -*-
"""群内结构化充值需求解析与客户消歧。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from ledger import excel_store
from ledger.recharge_ledger import (
    LedgerEntry,
    cash_from_coin,
    coin_from_cash,
    outbound_from_coin,
    parse_money,
    round_money,
)
from recharge import recharge_detector


_LABELS: dict[str, tuple[str, ...]] = {
    "order_date": ("下单日期",),
    "channel_port": ("渠道合作方", "渠道端口", "端口", "渠道"),
    "customer_name": ("客户名称", "客户主体", "客户"),
    "entity_name": ("充值主体", "主体名称", "客户名称（主体）"),
    "received_amount": ("收款金额", "到款金额"),
    "cash_amount": ("下单金额", "已打款", "打款金额"),
    "recharge_amount": ("充值金额", "广告金额"),
    "outbound_payment_amount": ("对外打款金额",),
    "service_fee_amount": ("服务费金额", "服务费"),
    "platform": ("充值投放渠道", "投放平台", "平台"),
    "policy": ("对客政策", "政策"),
    "internal_policy": ("对内政策", "内部政策", "平台政策"),
    "payer": ("打款人", "打款方"),
    "ticket_no": ("提单号",),
    "remark": ("备注",),
}

_ACCOUNT_LABEL_WORDS = (
    r"充值账号ID|充值ID|账户ID|账户号|充值账号|账号ID|广告账户ID|广告账户|千川\s*ID|ADQ\s*ID"
)
# 行首账户标签：允许平台前缀（千川账户ID / ADQ账户ID / 腾讯广告账户ID 等）
_ACCOUNT_LINE = re.compile(
    rf"^\s*(?P<prefix>[\u4e00-\u9fa5A-Za-z]{{0,10}})?\s*(?P<label>{_ACCOUNT_LABEL_WORDS})\s*[：:]?\s*(?P<tail>.*)$",
    re.IGNORECASE,
)
_ACCOUNT_PAIR = re.compile(r"(?<!\d)(\d{5,20})\s+([0-9][0-9,]*(?:\.\d+)?)")
_ACCOUNT_SINGLE = re.compile(r"(?<!\d)(\d{5,20})(?!\d)")
_LABEL_LINE = re.compile(r"^\s*[^：:\n]{1,14}\s*[：:]")

_NUMBER_PATTERN = r"\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
# 自然写法金额行：充值20,000.00币 / 充值：20000 / 充2万币 / 20,000币
_NATURAL_AMOUNT_LINE = re.compile(
    rf"^\s*(?:充值|加款|充钱|充|加)\s*[：:]?\s*[¥￥]?\s*(?P<num>{_NUMBER_PATTERN})\s*"
    rf"(?P<unit>万|w|W|千|k|K)?\s*(?P<suffix>币|元|块|块钱)?\s*$"
)
_BARE_COIN_AMOUNT_LINE = re.compile(
    rf"^\s*[¥￥]?\s*(?P<num>{_NUMBER_PATTERN})\s*(?P<unit>万|w|W|千|k|K)?\s*币\s*$"
)
# 行内自然写法（账户ID 与「充值20000币」写在同一行时）
_NATURAL_AMOUNT_INLINE = re.compile(
    rf"(?:充值|加款|充钱|充|加)\s*[：:]?\s*[¥￥]?\s*(?P<num>{_NUMBER_PATTERN})\s*"
    rf"(?P<unit>万|w|W|千|k|K)?\s*(?P<suffix>币|元|块|块钱)?"
)


def _platform_from_account_label(text: str) -> str:
    """从账户标签前缀识别平台：千川系 → 千川，腾讯系 → ADQ。"""
    cleaned = re.sub(r"\s+", "", text or "").upper()
    if "千川" in cleaned:
        return "千川"
    if "ADQ" in cleaned or "AQD" in cleaned or "腾讯广告" in cleaned or "广点通" in cleaned:
        return "ADQ"
    return ""


def _amount_from_natural_match(match: re.Match | None) -> Decimal | None:
    if match is None:
        return None
    raw = (match.group("num") or "").replace(",", "").replace("，", "")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    unit = (match.group("unit") or "").lower()
    if unit in ("万", "w"):
        value *= Decimal("10000")
    elif unit in ("千", "k"):
        value *= Decimal("1000")
    if value <= 0:
        return None
    return round_money(value)


def _natural_amount_line(line: str) -> Decimal | None:
    """识别自然写法充值金额行（如「充值20,000.00币」）；普通标签行不在此处理。"""
    text = re.sub(r"@\S+", "", line or "").strip().strip("。.，,；; ")
    if not text:
        return None
    match = _NATURAL_AMOUNT_LINE.match(text) or _BARE_COIN_AMOUNT_LINE.match(text)
    if match is not None:
        return _amount_from_natural_match(match)
    if _LABEL_LINE.match(text):
        return None
    return _amount_from_natural_match(_NATURAL_AMOUNT_INLINE.search(text))


def _natural_customer_name(block: str) -> str:
    """自然写法：首行没有标签的短文本视为客户名称（如「知予慕禾」）。"""
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _ACCOUNT_LINE.match(line) or _natural_amount_line(line) or _LABEL_LINE.match(line):
            return ""
        cleaned = re.sub(r"@\S+", "", line).strip().strip("：:，,。 ")
        if not cleaned:
            continue
        if (
            2 <= len(cleaned) <= 30
            and not re.search(r"\d{3,}", cleaned)
            and not any(
                token in cleaned
                for token in ("充值", "加款", "需求", "模板", "账户", "账号", "ID", "【", "】", "#")
            )
        ):
            return cleaned
        return ""
    return ""

# 台账默认值：服务费未提及补 0.00；提单号未提及先补“渠道”
_DEFAULT_SERVICE_FEE = Decimal("0.00")
_DEFAULT_TICKET_NO = "渠道"

# 到款主体口径：钱先到填打款截图里的主体/个人名；垫款（备款）后到的统一记“回款”
_ADVANCE_HINTS = ("垫款", "备款", "垫资")
_ADVANCE_RECEIVING_ENTITY = "回款"


def is_advance_request(request: "RechargeRequest") -> bool:
    text = f"{request.remark}\n{request.source_text}"
    return any(hint in text for hint in _ADVANCE_HINTS)


def _service_fee(raw: str) -> Decimal:
    amount = parse_money(raw)
    return _DEFAULT_SERVICE_FEE if amount is None else amount


@dataclass
class RechargeRequest:
    order_date: str = ""
    channel_port: str = ""
    customer_name: str = ""
    entity_name: str = ""
    account_id: str = ""
    account_amount: Decimal | None = None
    declared_received: Decimal | None = None
    cash_amount: Decimal | None = None
    recharge_amount: Decimal | None = None
    outbound_payment_amount: Decimal | None = None
    service_fee_amount: Decimal | None = None
    platform: str = ""
    policy_value: str = ""
    policy_raw: str = ""
    policy_ambiguous: bool = False
    internal_policy_value: str = ""
    payer: str = ""
    ticket_no: str = ""
    remark: str = ""
    source_text: str = ""
    order_amount_cash: Decimal | None = None
    natural_format: bool = False
    declared_coin: Decimal | None = None
    outbound_declared: bool = False
    warnings: list[str] = field(default_factory=list)


@dataclass
class PaymentSummary:
    total: Decimal = Decimal("0.00")
    payer: str = ""
    paying_entity: str = ""
    received_at: str = ""
    vouchers: list[str] = field(default_factory=list)
    count: int = 0
    warnings: list[str] = field(default_factory=list)
    items: list["PaymentSummary"] = field(default_factory=list)


def _split_blocks(text: str) -> list[str]:
    # 分隔行：纯等号行（=====），或带编号的等号行（===== 1 =====）
    parts = re.split(
        r"(?:^|\n)\s*(?:={3,}\s*\d{0,4}\s*={3,}|={5,})\s*(?:\n|$)",
        (text or "").strip(),
    )
    return [part.strip() for part in parts if part.strip()]


def _block_value(block: str, labels: tuple[str, ...]) -> str:
    for label in labels:
        match = re.search(
            rf"(?:^|\n)\s*{re.escape(label)}[ \t]*[：:][ \t]*([^\n]*)",
            block,
        )
        if match:
            value = match.group(1).strip()
            value = re.sub(r"@\S+", "", value).strip()
            if value:
                return value
    return ""


def _account_items(block: str) -> tuple[list[tuple[str, Decimal | None, str]], list[str], bool]:
    """解析账户行。

    支持两种写法：
    - 模板写法：`充值账号ID：` 后跟多行「账户ID 金额」；
    - 自然写法：`千川账户ID：188...` / `ADQ账户ID：123...`，金额可写在同一行或紧跟在
      该账户后面的「充值20,000.00币」行。
    返回 ([(账户ID, 金额, 平台)], 提醒列表, 是否自然写法)。
    """
    items: list[list[Any]] = []
    warnings: list[str] = []
    natural_used = False
    in_group = False
    group_platform = ""
    loose_amounts: list[Decimal] = []

    def attach_amount(amount: Decimal) -> None:
        targets = [item for item in items if item[1] is None]
        if len(targets) == 1:
            targets[0][1] = amount
        elif len(targets) > 1:
            warnings.append("多个账户仅提供了一个充值金额，请分别写明每个账户的充值金额")
        else:
            warnings.append("检测到未归属账户的充值金额，请确认")

    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        account_match = _ACCOUNT_LINE.match(line)
        if account_match:
            prefix = account_match.group("prefix") or ""
            label = account_match.group("label") or ""
            platform = _platform_from_account_label(prefix + label)
            if platform:
                natural_used = True
            tail = (account_match.group("tail") or "").strip()
            pair = _ACCOUNT_PAIR.search(tail) if tail else None
            if pair:
                items.append([pair.group(1), parse_money(pair.group(2)), platform])
            else:
                single = _ACCOUNT_SINGLE.search(tail) if tail else None
                if single:
                    tail_amount = _natural_amount_line(tail[single.end():])
                    if tail_amount is not None:
                        natural_used = True
                    items.append([single.group(1), tail_amount, platform])
            in_group = True
            group_platform = platform
            continue

        amount = _natural_amount_line(line)
        if amount is not None:
            natural_used = True
            if in_group:
                attach_amount(amount)
            else:
                loose_amounts.append(amount)
            continue

        if _LABEL_LINE.match(line):
            in_group = False
            continue
        if not in_group:
            continue
        pair = _ACCOUNT_PAIR.search(line)
        if pair:
            items.append([pair.group(1), parse_money(pair.group(2)), group_platform])
            continue
        single = _ACCOUNT_SINGLE.search(line)
        if single:
            rest = (line[:single.start()] + line[single.end():]).strip()
            rest_amount = _natural_amount_line(rest)
            if rest_amount is not None:
                natural_used = True
            items.append([single.group(1), rest_amount, group_platform])

    if loose_amounts:
        targets = [item for item in items if item[1] is None]
        if len(loose_amounts) == 1 and len(targets) == 1:
            targets[0][1] = loose_amounts[0]
        elif len(targets) > 1:
            warnings.append("多个账户仅提供了一个充值金额，请分别写明每个账户的充值金额")
        else:
            warnings.append("检测到未归属账户的充值金额，请确认")

    result = [(str(item[0]), item[1], str(item[2])) for item in items]
    return result, warnings, natural_used


def normalize_policy(raw: str) -> tuple[str, bool, str]:
    text = (raw or "").strip()
    if not text:
        return "", False, ""
    percents = re.findall(r"(\d+(?:\.\d+)?)\s*%", text)
    if len(percents) != 1:
        return "", len(percents) > 1, text
    value = Decimal("1") + Decimal(percents[0]) / Decimal("100")
    return format(value.normalize(), "f"), False, text


def normalize_order_date(raw: str) -> str:
    """下单日期归一化为 YYYY-MM-DD；未写或无法识别时返回空串（登记时取当天）。"""
    match = re.search(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", raw or "")
    if not match:
        return ""
    year, month, day = (int(part) for part in match.groups())
    return f"{year:04d}-{month:02d}-{day:02d}"


def parse_requests(text: str) -> list[RechargeRequest]:
    requests: list[RechargeRequest] = []
    for block in _split_blocks(text):
        if not recharge_detector.has_charge_hint(block):
            continue
        values = {key: _block_value(block, labels) for key, labels in _LABELS.items()}
        accounts, account_warnings, natural_used = _account_items(block)
        if not values["customer_name"] and not values["entity_name"]:
            natural_customer = _natural_customer_name(block)
            if natural_customer:
                values["customer_name"] = natural_customer
                natural_used = True
        order_date = normalize_order_date(values["order_date"])
        policy_value, policy_ambiguous, policy_raw = normalize_policy(values["policy"])
        internal_policy_value, _internal_ambiguous, _internal_raw = normalize_policy(values["internal_policy"])
        declared_received = parse_money(values["received_amount"])
        cash_amount = parse_money(values["cash_amount"])
        block_recharge = parse_money(values["recharge_amount"])
        declared_outbound = parse_money(values["outbound_payment_amount"])

        if not accounts:
            recharge_amount = (
                block_recharge
                if block_recharge is not None
                else coin_from_cash(cash_amount, policy_value)
            )
            order_amount_cash = (
                cash_amount
                if cash_amount is not None
                else cash_from_coin(recharge_amount, policy_value)
            )
            outbound_payment_amount = declared_outbound or outbound_from_coin(
                recharge_amount, internal_policy_value
            )
            request = RechargeRequest(
                order_date=order_date,
                channel_port=values["channel_port"],
                customer_name=values["customer_name"],
                entity_name=values["entity_name"],
                declared_received=declared_received,
                cash_amount=cash_amount,
                recharge_amount=recharge_amount,
                outbound_payment_amount=outbound_payment_amount,
                service_fee_amount=_service_fee(values["service_fee_amount"]),
                platform=values["platform"],
                policy_value=policy_value,
                policy_raw=policy_raw,
                policy_ambiguous=policy_ambiguous,
                internal_policy_value=internal_policy_value,
                payer=values["payer"],
                ticket_no=values["ticket_no"] or _DEFAULT_TICKET_NO,
                remark=values["remark"],
                source_text=block,
                order_amount_cash=order_amount_cash,
                natural_format=natural_used,
                declared_coin=block_recharge,
                outbound_declared=declared_outbound is not None,
            )
            request.warnings.append("未识别到充值账户ID")
            request.warnings.extend(account_warnings)
            requests.append(request)
            continue

        for account_id, account_amount, account_platform in accounts:
            platform = account_platform or values["platform"]
            recharge_amount = (
                account_amount
                if account_amount is not None
                else (
                    block_recharge
                    if block_recharge is not None
                    else coin_from_cash(cash_amount, policy_value)
                )
            )
            order_amount_cash = (
                cash_amount
                if cash_amount is not None
                else cash_from_coin(recharge_amount, policy_value)
            )
            outbound_payment_amount = declared_outbound or outbound_from_coin(
                recharge_amount, internal_policy_value
            )
            request = RechargeRequest(
                order_date=order_date,
                channel_port=values["channel_port"],
                customer_name=values["customer_name"],
                entity_name=values["entity_name"],
                account_id=account_id,
                account_amount=account_amount,
                declared_received=declared_received,
                cash_amount=cash_amount,
                recharge_amount=recharge_amount,
                outbound_payment_amount=outbound_payment_amount,
                service_fee_amount=_service_fee(values["service_fee_amount"]),
                platform=platform,
                policy_value=policy_value,
                policy_raw=policy_raw,
                policy_ambiguous=policy_ambiguous,
                internal_policy_value=internal_policy_value,
                payer=values["payer"],
                ticket_no=values["ticket_no"] or _DEFAULT_TICKET_NO,
                remark=values["remark"],
                source_text=block,
                order_amount_cash=order_amount_cash,
                natural_format=natural_used,
                declared_coin=account_amount if account_amount is not None else block_recharge,
                outbound_declared=declared_outbound is not None,
            )
            if account_platform and values["platform"] and account_platform != values["platform"]:
                request.warnings.append(
                    f"账户 {account_id} 标注平台「{account_platform}」与投放平台「{values['platform']}」不一致，已按账户标注登记"
                )
            request.warnings.extend(account_warnings)
            requests.append(request)
    return requests


def resolve_customers(requests: list[RechargeRequest]) -> None:
    """按账户ID查 Excel「客户映射」补全客户简称与主体名称。

    映射中已有非空值以映射为准，消息里写了不同值只提示不阻断；
    映射缺项或未建档时保留消息自带值，空项留给回执核验自动累计。
    """
    for request in requests:
        row = excel_store.resolve_account(request.account_id) if request.account_id else None
        if row is None:
            if request.account_id:
                request.warnings.append(f"账户ID {request.account_id} 未在客户映射中登记")
            continue
        mapped_customer = row["customer_name"]
        mapped_entity = row["entity_name"]
        if mapped_customer:
            if request.customer_name and request.customer_name != mapped_customer:
                request.warnings.append(
                    f"消息客户名称「{request.customer_name}」与客户映射「{mapped_customer}」不一致，请确认"
                )
            request.customer_name = mapped_customer
        if mapped_entity:
            if request.entity_name and request.entity_name != mapped_entity:
                request.warnings.append(
                    f"消息主体「{request.entity_name}」与客户映射「{mapped_entity}」不一致，请确认"
                )
            request.entity_name = mapped_entity


def apply_ledger_policies(requests: list[RechargeRequest]) -> None:
    """按账户ID从台账历史回填对客/对内政策，并按最终政策重算派生金额。

    规则：
    - 台账历史有该账户有效政策时以历史为准（消息写了不同值只提醒不采用）；
    - 历史没有时沿用消息里写的政策；两者都没有则保持缺省（待运营在台账补充）；
    - 客户显式填写的充值金额（币）/下单金额（现金）/对外打款金额不被覆盖；
      缺失的派生金额按固定公式补算。
    """
    if not requests:
        return
    policies = excel_store.find_account_policies([r.account_id for r in requests if r.account_id])
    for request in requests:
        if not request.account_id:
            continue
        history = policies.get(request.account_id, {})
        hist_customer = history.get("customer_policy", "")
        hist_internal = history.get("internal_policy", "")
        if hist_customer:
            if request.policy_value and request.policy_value != hist_customer:
                request.warnings.append("消息对客政策与台账历史不一致，已按台账历史政策登记")
            request.policy_value = hist_customer
        if hist_internal:
            if request.internal_policy_value and request.internal_policy_value != hist_internal:
                request.warnings.append("消息对内政策与台账历史不一致，已按台账历史政策登记")
            request.internal_policy_value = hist_internal

        customer_policy = request.policy_value
        internal_policy = request.internal_policy_value
        if request.declared_coin is not None:
            request.recharge_amount = round_money(request.declared_coin)
            if request.cash_amount is not None:
                request.order_amount_cash = round_money(request.cash_amount)
            elif customer_policy:
                request.order_amount_cash = cash_from_coin(request.recharge_amount, customer_policy)
        elif request.cash_amount is not None:
            request.order_amount_cash = round_money(request.cash_amount)
            request.recharge_amount = (
                coin_from_cash(request.cash_amount, customer_policy) if customer_policy else None
            )
        elif request.recharge_amount is not None and customer_policy:
            request.order_amount_cash = cash_from_coin(request.recharge_amount, customer_policy)

        if not request.outbound_declared:
            if request.recharge_amount is not None and internal_policy:
                request.outbound_payment_amount = outbound_from_coin(
                    request.recharge_amount, internal_policy
                )
            else:
                request.outbound_payment_amount = None


def parse_payment_items(payment_texts: list[str]) -> tuple[list[PaymentSummary], list[str]]:
    """逐张解析打款截图：返回每张截图的到款摘要（按图片顺序）与跳过原因。"""
    from recharge import image_fields

    items: list[PaymentSummary] = []
    warnings: list[str] = []
    for text in payment_texts:
        if not image_fields.is_payment_screenshot(text):
            warnings.append("有图片未识别为打款截图，已跳过")
            continue
        fields = image_fields.parse_payment_text(text)
        amount = parse_money(fields.get("received_amount"))
        if amount is None:
            warnings.append("打款截图未识别到金额")
            continue
        item = PaymentSummary(
            total=round_money(amount),
            payer=fields.get("payer") or "",
            paying_entity=fields.get("paying_entity") or "",
            received_at=fields.get("received_at") or "",
        )
        if fields.get("voucher_no"):
            item.vouchers.append(fields["voucher_no"])
        items.append(item)
    return items, warnings


def merge_payments(payment_texts: list[str]) -> PaymentSummary:
    items, warnings = parse_payment_items(payment_texts)
    summary = PaymentSummary(warnings=list(warnings), items=items)
    for item in items:
        summary.total += item.total
        summary.count += 1
        if item.payer and not summary.payer:
            summary.payer = item.payer
        if item.paying_entity and not summary.paying_entity:
            summary.paying_entity = item.paying_entity
        if item.received_at and not summary.received_at:
            summary.received_at = item.received_at
        if item.vouchers:
            summary.vouchers.extend(item.vouchers)
    summary.total = round_money(summary.total)
    return summary


def validate_requests(
    requests: list[RechargeRequest],
    payments: PaymentSummary,
) -> tuple[bool, list[str]]:
    warnings: list[str] = []
    blocked = False

    if not requests:
        return True, ["未识别到充值需求"]

    for request in requests:
        if not request.account_id:
            warnings.append("缺少充值账户ID")
            blocked = True
        if request.recharge_amount is None:
            warnings.append("缺少充值金额")
            blocked = True
        warnings.extend(request.warnings)

    declared = requests[0].declared_received
    if declared and declared > Decimal("0"):
        if payments.count == 0:
            warnings.append("声明了收款金额但未提供打款截图")
            blocked = True
        elif payments.total != declared:
            warnings.append(f"打款截图合计 {payments.total} 与收款金额 {declared} 不一致")
            blocked = True

    grouped: dict[str, set[str]] = {}
    for request in requests:
        if request.customer_name and request.entity_name:
            grouped.setdefault(request.customer_name, set()).add(request.entity_name)
    for customer_name, entities in grouped.items():
        if len(entities) > 1:
            warnings.append(f"客户「{customer_name}」对应多个主体，请确认")
            blocked = True

    for request in requests:
        if request.policy_ambiguous:
            warnings.append("政策包含多档比例，不自动计算，请确认本单适用档位")

    unique = list(dict.fromkeys(warnings))
    return blocked, unique


def to_ledger_entry(
    request: RechargeRequest,
    payments: PaymentSummary,
    attach_payment: bool = False,
    payment_item: PaymentSummary | None = None,
) -> LedgerEntry:
    row_payment = (
        payment_item
        if payment_item is not None
        else (payments if attach_payment and payments.count else None)
    )
    remark_parts = [part for part in (request.remark, *request.warnings) if part]
    if request.policy_ambiguous and request.policy_raw:
        remark_parts.append(f"政策原文：{request.policy_raw}")
    if row_payment and row_payment.vouchers:
        remark_parts.append("打款流水号：" + "、".join(row_payment.vouchers))
    if not attach_payment and payments.count:
        remark_parts.append(f"打款截图合计 {payments.total}")

    paying_entity = row_payment.paying_entity if row_payment and row_payment.paying_entity else ""
    if is_advance_request(request):
        paying_entity = _ADVANCE_RECEIVING_ENTITY

    return LedgerEntry(
        order_date=request.order_date or datetime.now().strftime("%Y-%m-%d"),
        platform=request.platform or "待确认",
        channel_port=request.channel_port,
        customer_name=request.customer_name,
        entity_name=request.entity_name,
        account_id=request.account_id,
        customer_policy=request.policy_value or "待确认",
        order_amount_cash=request.order_amount_cash,
        recharge_amount_coin=request.recharge_amount,
        outbound_payment_amount=request.outbound_payment_amount,
        service_fee_amount=request.service_fee_amount,
        ticket_no=request.ticket_no,
        internal_policy=request.internal_policy_value,
        received_amount=row_payment.total if row_payment else None,
        received_at=row_payment.received_at if row_payment else "",
        payer=row_payment.payer if row_payment and row_payment.payer else request.payer,
        paying_entity=paying_entity,
        remark="；".join(remark_parts),
        source_text=request.source_text,
        parse_status="待核对",
    )
