# -*- coding: utf-8 -*-
"""台账核算与结构化需求发布。

职责：
1. 按账户ID从本地台账定位全部匹配行（同一账户多行全部处理）；
2. 以「应充值金额（币）」为基准，用 recharge_ledger 固定公式核算
   「下单金额（现金）」与「对外打款金额」是否正确；
3. 核算通过时生成结构化充值需求文本，供登记后自动推送到内部发布群。

本模块只做定位、核算与文本生成，不发送消息、不写台账，便于独立测试。
政策乘数的换算与状态常量集中于此，供 handlers 复用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from ledger import excel_store
from ledger.recharge_ledger import cash_from_coin, outbound_from_coin, parse_money, round_money


STATUS_PENDING = "待核算"
STATUS_AUDITED = "已核算"
STATUS_PUBLISHED = "已发布"
STATUS_VERIFIED = "已复核"


_PUBLISHED_STATUSES = (STATUS_PUBLISHED, STATUS_VERIFIED)


@dataclass
class FieldCheck:
    label: str
    expected: Decimal | None
    actual: Decimal | None
    ok: bool
    reason: str = ""


@dataclass
class AuditItem:
    entry_id: str
    account_id: str
    customer_name: str
    ok: bool
    checks: list[FieldCheck] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    publish_fields: dict[str, str] = field(default_factory=dict)
    backfill: dict[str, str] = field(default_factory=dict)
    source: dict[str, Any] = field(default_factory=dict)


def filter_publishable(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按处理状态拦截已发布/已复核的行，返回（可发布行，被拦截行）。"""
    publishable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for entry in entries:
        status = str(entry.get("workflow_status") or "").strip()
        if status in _PUBLISHED_STATUSES:
            skipped.append(entry)
        else:
            publishable.append(entry)
    return publishable, skipped


def locate_entries(account_ids: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """按账户ID定位台账全部匹配行，返回（命中行，未找到的账户ID）。"""
    entries = excel_store.list_entries()
    matched: list[dict[str, Any]] = []
    found: set[str] = set()
    for entry in entries:
        account_id = str(entry.get("account_id") or "").strip()
        if account_id in account_ids:
            matched.append(entry)
            found.add(account_id)
    missing = [account_id for account_id in account_ids if account_id not in found]
    return matched, missing


def policy_to_percent(policy_value: Any) -> str:
    """把台账里的乘数（如 1.085）显示为政策百分比（如 8.5%）；1 显示为 0%。"""
    text = str(policy_value or "").strip()
    if not text:
        return ""
    try:
        pct = (Decimal(text) - Decimal("1")) * Decimal("100")
    except (InvalidOperation, ValueError):
        return text
    return format(pct.normalize(), "f") + "%"


def _money(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    return parse_money(str(value))


def _valid_multiplier(value: Any) -> Decimal | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return number if number > 0 else None


def _display_money(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text


def audit_entry(entry: dict[str, Any]) -> AuditItem:
    """按固定公式核算一条台账行，生成结构化结果与发布字段。"""
    account_id = str(entry.get("account_id") or "").strip()
    entry_id = str(entry.get("entry_id") or "").strip()
    customer_name = str(entry.get("customer_name") or "").strip()
    issues: list[str] = []
    checks: list[FieldCheck] = []
    backfill: dict[str, str] = {}
    outbound_display = ""

    coin = _money(entry.get("recharge_amount_coin"))
    customer_policy = _valid_multiplier(entry.get("customer_policy"))
    internal_policy = _valid_multiplier(entry.get("internal_policy"))

    if coin is None:
        issues.append("台账未填应充值金额（币），无法核算")
    if customer_policy is None:
        issues.append("台账对客政策缺失或无效，无法核算下单金额（现金）")
    if internal_policy is None:
        issues.append("台账对内政策缺失或无效，无法核算对外打款金额")

    if coin is None or customer_policy is None:
        checks.append(FieldCheck("下单金额（现金）", None, _money(entry.get("order_amount_cash")), False, "缺少核算依据"))
    else:
        expected = cash_from_coin(coin, format(customer_policy, "f"))
        actual = _money(entry.get("order_amount_cash"))
        if actual is None:
            # 老账户/运营补政策后，台账空白派生金额按公式自动补算并在发布前回填
            checks.append(FieldCheck("下单金额（现金）", expected, None, True, "台账未填，核算时按公式自动回填"))
            backfill["order_amount_cash"] = format(expected, "f")
        else:
            actual = round_money(actual)
            ok = expected == actual
            if not ok:
                issues.append(f"下单金额（现金）应为 {expected}，台账为 {actual}")
            checks.append(FieldCheck("下单金额（现金）", expected, actual, ok))

    if coin is None or internal_policy is None:
        checks.append(FieldCheck("对外打款金额", None, _money(entry.get("outbound_payment_amount")), False, "缺少核算依据"))
    else:
        expected = outbound_from_coin(coin, format(internal_policy, "f"))
        outbound_display = _display_money(expected)
        actual = _money(entry.get("outbound_payment_amount"))
        if actual is None:
            checks.append(FieldCheck("对外打款金额", expected, None, True, "台账未填，核算时按公式自动回填"))
            backfill["outbound_payment_amount"] = format(expected, "f")
        else:
            actual = round_money(actual)
            ok = expected == actual
            if not ok:
                issues.append(f"对外打款金额应为 {expected}，台账为 {actual}")
            checks.append(FieldCheck("对外打款金额", expected, actual, ok))

    publish_fields = {
        "渠道合作方": str(entry.get("channel_port") or "").strip(),
        "客户名称": customer_name,
        "投放平台": str(entry.get("platform") or "").strip(),
        "充值账号ID": account_id,
        "实际充值金额": outbound_display,
        "对客政策": policy_to_percent(entry.get("customer_policy")),
        "对内政策": policy_to_percent(entry.get("internal_policy")),
    }

    return AuditItem(
        entry_id=entry_id,
        account_id=account_id,
        customer_name=customer_name,
        ok=not issues,
        checks=checks,
        issues=issues,
        publish_fields=publish_fields,
        backfill=backfill,
        source=dict(entry),
    )


def format_audit_report(
    items: list[AuditItem],
    blocked: bool,
) -> str:
    """生成核算结果说明；核算通过时直接给通过条数，差异时列出明细。"""
    lines: list[str] = []
    for item in items:
        head = f"{item.entry_id}｜{item.customer_name}｜{item.account_id}"
        if item.ok:
            lines.append(f"{head}：核算无误")
        else:
            lines.append(f"{head}：核算有差异")
            for issue in item.issues:
                lines.append(f"  - {issue}")
    if blocked:
        lines.append("存在核算差异或缺失，已阻断发布，请在台账补齐政策或修正金额后等待自动发布。")
    elif items:
        lines.append(f"核算通过 {len(items)} 条，已发布充值需求。")
    return "\n".join(lines)


def _display_amount(value: Any) -> str:
    if value in (None, ""):
        return ""
    amount = _money(value)
    if amount is None:
        return str(value).strip()
    return _display_money(amount)


def _entry_payment_images(entry: dict[str, Any]) -> list[str]:
    raw = str(entry.get("payment_images") or "").strip()
    if not raw:
        return []
    paths: list[str] = []
    for part in raw.split("|"):
        path = part.strip()
        if path and path not in paths:
            paths.append(path)
    return paths


def format_publish_group(group: dict[str, Any]) -> str:
    """渲染单张【充值】结构化充值单（一客户一单、多账户合并）。"""
    lines = [
        "【充值】",
        f"渠道合作方：{group.get('channel_port', '')}",
        f"客户名称：{group.get('customer_name', '')}",
    ]
    if group.get("received_any"):
        lines.append(f"收款金额：{_display_money(round_money(group['received_total']))}")
    if group.get("coin_any"):
        lines.append(f"充值金额：{_display_money(round_money(group['coin_total']))}")
    lines.append("充值账号ID：")
    for account_id, amount in group.get("accounts", []):
        lines.append(f"{account_id}        {amount}")
    lines.append("")
    lines.append(f"对客政策：{group.get('policy_text', '')}")
    if group.get("payment_images"):
        lines.append("打款截图：")
    return "\n".join(lines)


def build_publish_groups(items: list[AuditItem]) -> list[dict[str, Any]]:
    """按（渠道合作方、客户名称、对客政策）分组，从台账字段反推结构化充值单。

    同组多账户合并为一单；不同客户/渠道/政策拆单。字段缺失时对应行自然省略
    （如无到款金额不输出「收款金额」，无打款截图不输出「打款截图：」）。
    """
    groups: list[dict[str, Any]] = []
    index: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in items:
        source = item.source or {}
        channel = str(source.get("channel_port") or item.publish_fields.get("渠道合作方") or "").strip()
        customer = str(
            source.get("customer_name") or item.customer_name or item.publish_fields.get("客户名称") or ""
        ).strip()
        policy_raw = str(source.get("customer_policy") or "").strip()
        key = (channel, customer, policy_raw)
        group = index.get(key)
        if group is None:
            policy_text = policy_to_percent(policy_raw) if policy_raw else ""
            if not policy_text:
                policy_text = str(item.publish_fields.get("对客政策") or "")
            group = {
                "channel_port": channel,
                "customer_name": customer,
                "policy_text": policy_text,
                "received_total": Decimal("0.00"),
                "coin_total": Decimal("0.00"),
                "received_any": False,
                "coin_any": False,
                "accounts": [],
                "payment_images": [],
                "entry_ids": [],
            }
            index[key] = group
            groups.append(group)

        received = _money(source.get("received_amount"))
        if received is not None:
            group["received_total"] += received
            group["received_any"] = True
        coin = _money(source.get("recharge_amount_coin"))
        if coin is not None:
            group["coin_total"] += coin
            group["coin_any"] = True
        account_id = str(source.get("account_id") or item.account_id or "").strip()
        group["accounts"].append((account_id, _display_amount(source.get("recharge_amount_coin"))))
        for path in _entry_payment_images(source):
            if path not in group["payment_images"]:
                group["payment_images"].append(path)
        if item.entry_id:
            group["entry_ids"].append(item.entry_id)

    for group in groups:
        group["text"] = format_publish_group(group)
    return groups


def format_publish_message(items: list[AuditItem]) -> str:
    """把核算通过的行生成结构化充值单文本（可能包含多张单，空行分隔）。"""
    return "\n\n".join(group["text"] for group in build_publish_groups(items))
