# -*- coding: utf-8 -*-
"""群注册表：外部充值需求群、内部充值发布群与发送者白名单。

配置文件路径来自 config.GROUP_REGISTRY_PATH（默认项目根 group_registry.json），结构：

{
  "groups": [
    {
      "group_id": "ext_recharge_001",
      "group_type": "external",
      "enabled": true,
      "purpose": "recharge_request",
      "allow_senders": ["external_user_a"]
    },
    {
      "group_id": "ops_recharge_publish",
      "group_type": "internal",
      "enabled": true,
      "purpose": "publish_order",
      "allow_senders": ["ops_user_a"]
    }
  ]
}

规则：
- 未登记或 enabled=false 的群不处理；
- 只有 purpose=recharge_request 且 group_type=external 的群解析充值需求；
- purpose=publish_order 的群处理核算发布指令与回执核验，并接收结构化充值单；
- 发送者必须在 allow_senders 白名单内，不在白名单只回复提示、不执行。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import config

logger = logging.getLogger("recharge_bot.group_registry")

PURPOSE_RECHARGE_REQUEST = "recharge_request"
PURPOSE_PUBLISH_ORDER = "publish_order"
PURPOSES = (PURPOSE_RECHARGE_REQUEST, PURPOSE_PUBLISH_ORDER)

GROUP_TYPE_EXTERNAL = "external"
GROUP_TYPE_INTERNAL = "internal"
GROUP_TYPES = (GROUP_TYPE_EXTERNAL, GROUP_TYPE_INTERNAL)


def _registry_path() -> Path:
    return Path(config.GROUP_REGISTRY_PATH)


def _normalize(entry: dict[str, Any]) -> dict[str, Any]:
    senders = entry.get("allow_senders") or []
    if not isinstance(senders, list):
        senders = []
    return {
        "group_id": str(entry.get("group_id") or "").strip(),
        "group_type": str(entry.get("group_type") or "").strip(),
        "enabled": bool(entry.get("enabled", True)),
        "purpose": str(entry.get("purpose") or "").strip(),
        "allow_senders": [str(sender).strip() for sender in senders if str(sender).strip()],
        # UI 通道（截屏识别）用：群聊在企微客户端里显示的会话标题
        "chat_title": str(entry.get("chat_title") or "").strip(),
    }


def list_groups() -> list[dict[str, Any]]:
    """读取全部已登记群（含 disabled）；文件缺失或损坏时返回空列表。"""
    path = _registry_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("群注册表无法解析: %s", path, exc_info=True)
        return []
    raw = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    groups = [_normalize(entry) for entry in raw if isinstance(entry, dict)]
    return [group for group in groups if group["group_id"]]


def get_group(group_id: str) -> dict[str, Any] | None:
    """按群 ID 取已启用的登记项；未登记或已停用时返回 None。"""
    target = str(group_id or "").strip()
    if not target:
        return None
    for group in list_groups():
        if group["group_id"] == target:
            return group if group["enabled"] else None
    return None


def is_recharge_group(group_id: str) -> bool:
    group = get_group(group_id)
    return bool(
        group
        and group["purpose"] == PURPOSE_RECHARGE_REQUEST
        and group["group_type"] == GROUP_TYPE_EXTERNAL
    )


def is_sender_allowed(group_id: str, sender_id: str) -> bool:
    group = get_group(group_id)
    if group is None:
        return False
    return str(sender_id or "").strip() in group["allow_senders"]


def get_publish_group_id() -> str:
    """充值发布群：优先 RPA_PUBLISH_GROUP_ID，否则取注册表里已启用的 publish_order 群。"""
    configured = str(config.RPA_PUBLISH_GROUP_ID or "").strip()
    if configured:
        return configured
    for group in list_groups():
        if group["enabled"] and group["purpose"] == PURPOSE_PUBLISH_ORDER:
            return group["group_id"]
    return ""


def validate() -> list[str]:
    """启动前校验群注册表，返回问题列表；空列表表示配置可用。"""
    path = _registry_path()
    if not path.exists():
        return [f"群注册表不存在: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"群注册表无法解析: {path} ({exc})"]
    raw = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return ["群注册表缺少 groups 列表"]

    problems: list[str] = []
    seen: set[str] = set()
    recharge_enabled = 0
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            problems.append(f"groups[{index}] 不是对象")
            continue
        group_id = str(entry.get("group_id") or "").strip()
        if not group_id:
            problems.append(f"groups[{index}] 缺少 group_id")
            continue
        if group_id in seen:
            problems.append(f"群 {group_id} 重复登记")
            continue
        seen.add(group_id)
        purpose = str(entry.get("purpose") or "").strip()
        if purpose not in PURPOSES:
            problems.append(f"群 {group_id} purpose 无效: {purpose!r}")
        group_type = str(entry.get("group_type") or "").strip()
        if group_type not in GROUP_TYPES:
            problems.append(f"群 {group_id} group_type 无效: {group_type!r}")
        enabled = bool(entry.get("enabled", True))
        senders = entry.get("allow_senders")
        if senders is not None and not isinstance(senders, list):
            problems.append(f"群 {group_id} allow_senders 必须是列表")
            senders = []
        if enabled and purpose == PURPOSE_RECHARGE_REQUEST:
            if group_type != GROUP_TYPE_EXTERNAL:
                problems.append(f"充值需求群 {group_id} 的 group_type 应为 external")
            if not senders:
                problems.append(f"充值需求群 {group_id} 未配置 allow_senders，任何发送者都无法触发")
            recharge_enabled += 1
    if recharge_enabled == 0:
        problems.append("没有已启用的 recharge_request 群")
    if not get_publish_group_id():
        problems.append("未配置充值发布群（群注册表 publish_order 群或 RPA_PUBLISH_GROUP_ID）")
    if str(config.GATEWAY_TRANSPORT or "").strip().lower() == "ui":
        for entry in raw:
            if not isinstance(entry, dict) or not bool(entry.get("enabled", True)):
                continue
            group_id = str(entry.get("group_id") or "").strip()
            if group_id and not str(entry.get("chat_title") or "").strip():
                problems.append(f"UI 通道下群 {group_id} 必须配置 chat_title（企微客户端里的会话标题）")
    return problems


def chat_title_candidates() -> list[tuple[str, str]]:
    """UI 通道用：返回已启用且配置了 chat_title 的 (group_id, chat_title) 列表。"""
    result: list[tuple[str, str]] = []
    for group in list_groups():
        if group["enabled"] and group["chat_title"]:
            result.append((group["group_id"], group["chat_title"]))
    return result
