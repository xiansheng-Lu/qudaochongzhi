# -*- coding: utf-8 -*-
"""企微智能表格（在线台账）同步：通过工作表「接收外部数据」Webhook 新增/更新记录。

字段 ID 来自智能表格开启「接收外部数据」时给出的示例数据，顺序与
recharge_ledger.LEDGER_FIELDS 的 23 列一一对应；列名或顺序调整时只改这里。
"""
from __future__ import annotations

import json
import time
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any

import config
from ledger.recharge_ledger import LEDGER_FIELDS

_TIMEOUT = 10

# 与 LEDGER_FIELDS 顺序严格对应：下单日期、投放平台、端口、客户名称、主体名称、
# 账户ID、对客政策、下单现金、应充值币、对外打款、服务费、提单号、对内政策、
# 撤资留抵金额、到款金额、到款时间、打款人、到款主体、退款金额、渠道收款账户、
# 收款账号、开户行、备注
FIELD_IDS: list[str] = [
    "f04Gwj", "ftQMc5", "ftk5Tx", "ffFwIh", "fn8TJd", "fK6b0i",
    "fruvDv", "fjNtsC", "f7D520", "ftbUGP", "fu7Vao", "fc9psF",
    "f8KE4Q", "fnlzba", "fxnT9Y", "f58lF6", "fnEUg3", "fcY3by",
    "fIa49X", "fMj4XT", "fsdB0i", "f87w7z", "fhzjJu",
]

_AMOUNT_KEYS = {
    "order_amount_cash", "recharge_amount_coin", "outbound_payment_amount",
    "service_fee_amount", "offset_amount", "received_amount", "refund_amount",
}


def is_enabled() -> bool:
    return bool(config.SMARTSHEET_WEBHOOK_URL)


def _cell_text(key: str, value: Any) -> str:
    if value in (None, ""):
        return ""
    if key in _AMOUNT_KEYS:
        try:
            return f"{Decimal(str(value)):.2f}"
        except InvalidOperation:
            return str(value)
    return str(value)


def build_values(entry: dict[str, Any]) -> dict[str, str]:
    """把一条台账记录转成 Webhook values（字段ID -> 文本）。"""
    if len(FIELD_IDS) != len(LEDGER_FIELDS):
        raise RuntimeError("智能表格字段映射数量与台账列数不一致")
    return {
        field_id: _cell_text(key, entry.get(key))
        for (_label, key), field_id in zip(LEDGER_FIELDS, FIELD_IDS)
    }


def _post(payload: dict[str, Any]) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        config.SMARTSHEET_WEBHOOK_URL,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
        body = response.read().decode("utf-8")
    return json.loads(body) if body else {}


def _post_retry(payload: dict[str, Any], attempts: int = 2) -> dict[str, Any]:
    """企微接口偶发 SSL 连接被对端关闭，立即重试一次；仍失败交给外层 30 秒重试。"""
    last_error: Exception | None = None
    for index in range(attempts):
        try:
            return _post(payload)
        except Exception as exc:
            last_error = exc
            if index + 1 < attempts:
                time.sleep(1.0)
    raise last_error


def _check(resp: dict[str, Any]) -> None:
    errcode = resp.get("errcode", 0)
    if errcode not in (0, None):
        raise RuntimeError(
            f"智能表格接口报错 errcode={errcode} errmsg={resp.get('errmsg', '')}"
        )


def _extract_record_id(resp: dict[str, Any]) -> str:
    for key in ("add_records", "records", "add"):
        items = resp.get(key)
        if isinstance(items, list) and items and isinstance(items[0], dict):
            record_id = items[0].get("record_id") or items[0].get("recordId") or ""
            if record_id:
                return str(record_id)
    return ""


def push_entry(entry: dict[str, Any]) -> str:
    """新增一行，返回企微 record_id（后续更新用）；失败抛异常。"""
    resp = _post_retry({"add_records": [{"values": build_values(entry)}]})
    _check(resp)
    return _extract_record_id(resp)


def update_entry(record_id: str, entry: dict[str, Any]) -> None:
    """按 record_id 整行覆盖更新（Webhook 只能更新自己写入的记录）。"""
    if not record_id:
        raise ValueError("缺少 record_id")
    resp = _post_retry({
        "update_records": [{"record_id": record_id, "values": build_values(entry)}]
    })
    _check(resp)
