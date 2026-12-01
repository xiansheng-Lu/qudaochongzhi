# -*- coding: utf-8 -*-
"""
模板卡片构造函数 — 企微 aibot 长连接 template_card 消息体生成

依据官方 aibot-node-sdk 可用示例与文档 path/101463：
- button_interaction: button_list 位于卡片顶层（非 button_selection 嵌套）
- text_notice: 明细字段为 keyname/value
- multiple_interaction: 下拉项使用 question_key/title，select_list 顶层
"""
from typing import Any


# 状态码到中文文案的统一映射（卡片与文本回复共用）
STATUS_TEXT = {
    "pending": "待确认",
    "confirmed": "已确认",
    "executing": "执行中",
    "completed": "已完成",
    "failed": "执行失败",
    "cancelled": "已取消",
}

PLATFORM_TEXT = {
    "dy_qianchuan": "抖音千川",
    "xhs_ads": "小红书聚光",
}

def order_detail_markdown(order: dict[str, Any]) -> str:
    """
    充值单详情的 markdown 文本版。

    事件帧（按钮点击）上既不能被动 reply 卡片（846605），也不能主动推送卡片（42045），
    因此「查看详情」按钮只能推送 markdown 文本。字段与 order_detail_card 保持一致。
    """
    status_text = STATUS_TEXT.get(order["status"], order["status"])
    platform_text = PLATFORM_TEXT.get(order["platform"], order["platform"])
    lines = [
        f"> **充值单 {order['order_id']}**",
        f"> 状态：`{status_text}`",
        f"> 客户：{order['customer_name']}",
        f"> 平台：{platform_text}",
        f"> 账户ID：{order['account_id']}",
        f"> 充值金额：**¥{order['recharge_amount']:,.2f}**",
    ]
    if order.get("balance_before") is not None:
        lines.append(f"> 充值前余额：¥{order['balance_before']:,.2f}")
    if order.get("evidence_path"):
        lines.append("> 凭证：已上传归档")
    if order.get("fail_reason"):
        lines.append(f"> 失败原因：{order['fail_reason']}")
    lines.append(f"> 发起人：{order.get('requester', '')}")
    lines.append(f"> 创建时间：{order['created_at']}")
    return "\n".join(lines)


