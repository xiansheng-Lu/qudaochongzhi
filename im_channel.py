# -*- coding: utf-8 -*-
"""自研 IM 渠道统一接口与归一化消息结构。

所有接入方式（RPA / 协议服务 / 其它 IM）都实现同一个 IMChannel；
渠道收到群消息后统一转换为如下结构再交给业务处理函数：

{
    "channel": "wecom-rpa",
    "group_id": "ext_group_001",
    "group_type": "external",
    "sender_id": "external_user_xxx",
    "sender_name": "客户对接人",
    "mention_ids": ["bot_account_id"],
    "msg_id": "rpa_msg_202612170001",
    "content": "@业务号 账户ID：12345678 ...",
    "images": [{"url": "...", "aeskey": "..."}],
    "timestamp": "2026-12-17 16:00:00"
}

说明：
- 消息回调是自研机器人进程与本系统之间的本地接口，不是企微官方 Webhook；
- 回复统一按纯文本发送（send_text），不保留 markdown 专用发送路径。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Awaitable, Callable

import config

MessageHandler = Callable[[dict[str, Any]], Awaitable[None]]

CHANNEL_WECOM_RPA = "wecom-rpa"


def _image_item(raw: Any) -> dict[str, str] | None:
    if isinstance(raw, str):
        url = raw.strip()
        return {"url": url, "aeskey": ""} if url else None
    if not isinstance(raw, dict):
        return None
    url = str(raw.get("url") or raw.get("file_url") or raw.get("image_url") or "").strip()
    aeskey = str(raw.get("aeskey") or raw.get("aes_key") or raw.get("file_aeskey") or "")
    if not url:
        return None
    return {"url": url, "aeskey": aeskey}


def normalize_message(raw: dict[str, Any]) -> dict[str, Any]:
    """补齐统一消息结构的缺省字段，过滤无效图片项。"""
    source = raw if isinstance(raw, dict) else {}
    images_raw = source.get("images") or []
    if isinstance(images_raw, dict):
        images_raw = [images_raw]
    images = [item for item in (_image_item(entry) for entry in images_raw) if item]
    mentions_raw = source.get("mention_ids") or []
    if isinstance(mentions_raw, str):
        mentions_raw = [mentions_raw]
    mentions = [str(item).strip() for item in mentions_raw if str(item).strip()]
    return {
        "channel": str(source.get("channel") or ""),
        "group_id": str(source.get("group_id") or "").strip(),
        "group_type": str(source.get("group_type") or "").strip(),
        "sender_id": str(source.get("sender_id") or "").strip(),
        "sender_name": str(source.get("sender_name") or "").strip(),
        "mention_ids": mentions,
        "msg_id": str(source.get("msg_id") or "").strip(),
        "content": str(source.get("content") or ""),
        "images": images,
        "timestamp": str(source.get("timestamp") or ""),
    }


def mentioned_bot(message: dict[str, Any]) -> bool:
    """消息是否 @ 了本机器人（按配置的机器人账号 ID 判断）。"""
    bot_account_id = str(config.RPA_BOT_ACCOUNT_ID or "").strip()
    if not bot_account_id:
        return False
    return bot_account_id in (message.get("mention_ids") or [])


class IMChannel(ABC):
    """自研 IM 渠道抽象：收发消息、下载图片统一走这一组接口。"""

    @abstractmethod
    async def on_message(self, handler: MessageHandler) -> None:
        """注册收到群消息后的处理函数；handler 接收归一化消息结构。"""

    @abstractmethod
    async def send_text(
        self, group_id: str, text: str, mention_ids: list[str] | None = None
    ) -> None:
        """向群内发送纯文本，可 @ 指定成员。"""

    @abstractmethod
    async def send_image(self, group_id: str, image_path: str) -> None:
        """向群内发送本地图片。"""

    @abstractmethod
    async def download_image(self, url: str, aeskey: str | None = None) -> bytes:
        """下载群消息里的图片，返回图片字节交给 OCR。"""

    async def start(self) -> None:
        """启动渠道（如本地回调服务）；不需要启动逻辑的渠道无需覆盖。"""

    async def stop(self) -> None:
        """停止渠道并释放资源；无需清理的渠道无需覆盖。"""
