# -*- coding: utf-8 -*-
"""客户打款截图字段解析。"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Optional

from ledger.recharge_ledger import parse_money, round_money


_RECEIPT_HINTS = ("账户ID", "广告账户", "订单号", "充值成功", "消耗", "充值结果",
                  "账户记录", "资金账户", "服务商转账")
_DATETIME = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}\s*\d{1,2}:\d{2}(?::\d{2})?")
_DATETIME_PARTS = re.compile(
    r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s*(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?"
)


def _lines(text: str) -> list[str]:
    return [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]


def _value_after(lines: list[str], label: str, start: int = 0, end: Optional[int] = None) -> Optional[str]:
    end = len(lines) if end is None else end
    for idx in range(start, min(end, len(lines))):
        line = lines[idx].strip()
        if line.startswith(label):
            inline = line[len(label):].strip().lstrip("：:").strip()
            if inline:
                return inline
        if line.rstrip("：:") == label and idx + 1 < end:
            return lines[idx + 1]
    return None


def _normalize_datetime(value: Optional[str]) -> str:
    if not value:
        return ""
    match = _DATETIME_PARTS.search(value)
    if not match:
        return value.replace("/", "-").strip()
    year, month, day, hour, minute, second = match.groups()
    text = f"{int(year):04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}"
    if second is not None:
        text += f":{int(second):02d}"
    return text


def _amount_from_text(lines: list[str]) -> Optional[str]:
    transfer_value = _value_after(lines, "转账金额")
    if transfer_value:
        return transfer_value
    for idx, line in enumerate(lines):
        if "向您转账" in line:
            match = re.search(r"-?[¥￥]?\s*[\d,]+\.\d{2}", line)
            if match:
                return match.group(0)
            if idx + 1 < len(lines):
                match = re.search(r"-?[¥￥]?\s*[\d,]+\.\d{2}", lines[idx + 1])
                if match:
                    return match.group(0)
    for line in lines:
        match = re.search(r"[¥￥]\s*[\d,]+\.\d{2}", line)
        if match:
            return match.group(0)
    return None


def _payer_from_text(lines: list[str]) -> Optional[str]:
    value = _value_after(lines, "付款方户名") or _value_after(lines, "付款人")
    if value:
        return value
    for line in lines:
        match = re.search(r"([\u4e00-\u9fa5]{2,12})向您转账", line)
        if match:
            return match.group(1)
    return None


def _payee_from_text(lines: list[str]) -> Optional[str]:
    for label in ("收款人", "收款方户名"):
        value = _value_after(lines, label)
        if value:
            return value
    for line in lines:
        # 手机银行转账回单常见写法：「转给陈双金」
        match = re.search(r"转给\s*([\u4e00-\u9fa5A-Za-z0-9·]{2,20})", line)
        if match:
            return match.group(1).strip()
    return None


def _time_from_text(lines: list[str]) -> str:
    value = _value_after(lines, "交易时间")
    if value:
        return _normalize_datetime(value)
    for line in lines:
        match = _DATETIME.search(line)
        if match:
            return match.group(0)
    return ""


def parse_payment_text(text: str) -> dict[str, str | None]:
    """解析客户打款截图 OCR 文本。"""
    lines = _lines(text)
    amount = parse_money(_amount_from_text(lines))
    return {
        "received_amount": str(abs(amount)) if amount is not None else None,
        "received_at": _time_from_text(lines),
        "payer": _payer_from_text(lines),
        "paying_entity": _payee_from_text(lines),
        "voucher_no": _value_after(lines, "汇款流水号"),
    }


def is_payment_screenshot(text: str) -> bool:
    """识别客户打款截图，并与充值回执分开。"""
    if not text:
        return False
    if any(hint in text for hint in _RECEIPT_HINTS):
        return False
    lines = _lines(text)
    has_time = "交易时间" in text or any(_DATETIME.search(line) for line in lines)
    has_amount = (
        "转账金额" in text
        or "向您转账" in text
        or any(re.search(r"[¥￥]\s*[\d,]+\.\d{2}", line) for line in lines)
    )
    has_person = any(
        hint in text
        for hint in ("付款方", "付款账户", "向您转账", "收款人", "收款方户名")
    )
    return has_time and has_amount and has_person
_PLATFORM_NAMES = (
    "腾讯广告", "ADQ", "广点通", "巨量引擎", "巨量千川", "千川", "抖音",
    "磁力引擎", "快手", "百度营销", "阿里妈妈", "万相台",
)


def is_receipt_screenshot(text: str) -> bool:
    """识别充值成功回执截图（与客户打款截图互斥）。"""
    if not text:
        return False
    return any(hint in text for hint in _RECEIPT_HINTS)


def _receipt_value(lines: list[str], labels: tuple[str, ...]) -> Optional[str]:
    for label in labels:
        value = _value_after(lines, label)
        if value:
            return value.strip()
    return None


def _receipt_platform(lines: list[str], raw: str) -> str:
    value = _receipt_value(lines, ("充值平台", "投放平台", "平台"))
    if value:
        return value
    for name in _PLATFORM_NAMES:
        if name.lower() in raw.lower():
            return name
    return ""


def _receipt_account(lines: list[str], raw: str) -> str:
    value = _receipt_value(lines, ("充值账户ID", "充值账号ID", "广告账户ID", "账户ID", "账户 ID", "充值账户", "广告账户", "账户"))
    if value:
        match = re.search(r"\d{5,20}", value)
        if match:
            return match.group(0)
    match = re.search(r"(?:账户|账号)\s*(?:ID|id)?\s*[：:]?\s*(\d{5,20})", raw)
    return match.group(1) if match else ""


def _receipt_amount(lines: list[str]) -> Optional[str]:
    value = _receipt_value(lines, ("充值金额", "到账金额", "充值数量", "充值面额", "支付金额", "充值余额", "金额"))
    if not value:
        return None
    amount = parse_money(value)
    if amount is None:
        return None
    return format(round_money(abs(amount)), "f")


def _receipt_order_no(lines: list[str]) -> str:
    value = _receipt_value(lines, ("充值订单号", "订单号", "充值单号", "交易单号", "流水号", "充值流水号"))
    if not value:
        return ""
    match = re.search(r"[A-Za-z0-9][A-Za-z0-9_-]{5,}", value)
    return match.group(0) if match else value


def _receipt_time(lines: list[str]) -> str:
    value = _receipt_value(lines, ("充值时间", "到账时间", "支付时间", "创建时间", "完成时间", "交易时间", "时间"))
    if value:
        return _normalize_datetime(value)
    for line in lines:
        if _DATETIME.search(line):
            return _normalize_datetime(line)
    return ""


def _receipt_status(raw: str) -> str:
    if "充值成功" in raw:
        return "充值成功"
    if "充值失败" in raw or "失败" in raw:
        return "充值失败"
    if "处理中" in raw or "充值中" in raw:
        return "处理中"
    if "成功" in raw:
        return "成功"
    return ""


def parse_receipt_text(text: str) -> dict[str, str]:
    """解析充值成功回执截图 OCR 文本中的关键字段。"""
    lines = _lines(text)
    raw = text or ""
    return {
        "platform": _receipt_platform(lines, raw),
        "account_id": _receipt_account(lines, raw),
        "amount": _receipt_amount(lines) or "",
        "order_no": _receipt_order_no(lines),
        "time": _receipt_time(lines),
        "status": _receipt_status(raw),
    }
def parse_receipt_records(text: str) -> list[dict[str, str]]:
    """解析 ADQ 资金账户记录类回执（一张图内多条记录，每条含时间/主体/账户/金额/流水号）。"""
    if not text:
        return []
    lines = _lines(text)
    starts = [i for i, line in enumerate(lines) if "账户记录" in line]
    if not starts:
        return []
    records: list[dict[str, str]] = []
    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
        block = lines[start + 1:end]
        time_value = ""
        company = ""
        account = ""
        serial = ""
        amount = ""
        direction = "支出" if any("支出" in line for line in block) else ""
        kind = "服务商转账(转出)" if any("服务商转账" in line for line in block) else ""
        for line in block:
            if not time_value and _DATETIME.search(line):
                time_value = _normalize_datetime(line)
                continue
            if not company and "公司" in line and len(line) <= 30:
                company = line
                continue
            if not account and re.fullmatch(r"\d{7,12}", line):
                account = line
                continue
            if not serial and re.search(r"[A-Za-z][A-Za-z0-9+=-]{15,}", line):
                serial = line
                continue
            if not amount:
                money = re.search(r"[¥￥]?\s*([0-9][0-9,]*\.\d{2})", line)
                if money:
                    amount = money.group(1).replace(",", "")
        if not account and serial:
            runs = re.findall(r"(?<!\d)(\d{8})(?!\d)", serial)
            account = runs[-1] if runs else ""
        if any((time_value, account, amount, serial)):
            records.append({
                "time": time_value,
                "company": company,
                "account_id": account,
                "kind": kind,
                "direction": direction,
                "amount": amount,
                "serial": serial,
            })
    return records
