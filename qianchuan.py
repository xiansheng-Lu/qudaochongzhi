# -*- coding: utf-8 -*-
"""
千川开放平台 API 封装（V1 模拟版本）

V1 阶段不申请真实开放接口，使用模拟数据让全流程跑通。
V2 接入真实 API 时，只需把 _mock_* 方法替换为 open.oceanengine.com 的 HTTP 调用。
"""
import random
import time
from typing import Any


# ========== 模拟数据生成 ==========

_MOCK_ACCOUNTS: dict[str, float] = {
    # account_id -> 当前余额（初始模拟值）
    "1234567": 12300.0,
    "8888888": 56789.5,
    "9999999": 3200.0,
}


def _mock_query_balance(account_id: str) -> float | None:
    """
    模拟千川余额查询。
    返回 None 表示账户不存在或无权限。
    """
    # 如果 account_id 在预设表里，返回预设余额 + 随机波动
    if account_id in _MOCK_ACCOUNTS:
        base = _MOCK_ACCOUNTS[account_id]
        return round(base + random.uniform(-10, 10), 2)

    # 不在预设表里的，随机生成一个合理的余额（70% 概率有值）
    if random.random() < 0.7:
        return round(random.uniform(500, 200000), 2)

    return None  # 模拟账户不存在


# ========== 公共接口 ==========

def query_account_balance(account_id: str) -> float | None:
    """
    查询千川广告账户余额。

    V1: 本地模拟数据。
    V2: 替换为 open_api/2/agent/advertiser_info/query/ + 钱包余额接口。

    返回: 余额（元），或 None 表示账户不存在/无权限。
    """
    # 模拟网络延迟
    time.sleep(random.uniform(0.1, 0.3))
    return _mock_query_balance(account_id)


def validate_amount(amount: float) -> tuple[bool, str]:
    """
    校验充值金额是否合法。

    返回: (是否合法, 提示信息)
    """
    import config

    if amount <= 0:
        return False, "充值金额必须大于 0"
    if amount < config.MIN_RECHARGE_AMOUNT:
        return False, f"充值金额过低，千川最低充值 ¥{config.MIN_RECHARGE_AMOUNT:,.0f}"
    if amount > config.MAX_RECHARGE_AMOUNT:
        return False, f"充值金额超过上限 ¥{config.MAX_RECHARGE_AMOUNT:,.0f}"

    return True, "OK"
