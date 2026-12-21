# -*- coding: utf-8 -*-
"""向充值发布群发送结构化充值单的统一出口。

发送目标来自配置与群注册表，不再依赖“最近一次收到消息的群”：
- 优先 RPA_PUBLISH_GROUP_ID（充值群 ID）；
- 未配置时取群注册表中已启用的 purpose=publish_order 群。

所有回复统一按纯文本发送（channel.send_text），不保留 markdown 专用发送路径。
"""
from __future__ import annotations

import logging
from typing import Any

from ledger import group_registry

logger = logging.getLogger("recharge_bot.chat_target")


def get_publish_group_id() -> str:
    """解析充值发布群 ID，未配置时返回空串。"""
    return group_registry.get_publish_group_id()


async def send_markdown(channel: Any, group_id: str, content: str) -> bool:
    """向指定群发送文本（纯文本）；group_id 为空时发到配置的充值发布群。"""
    target = str(group_id or "").strip() or get_publish_group_id()
    if not target or not content:
        return False
    await channel.send_text(target, content)
    logger.info("已发送文本到群 group_id=%s 字数=%d", target, len(content))
    return True
