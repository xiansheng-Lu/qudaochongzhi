# -*- coding: utf-8 -*-
"""
渠道充值自动化系统 — 企微 AI 机器人主程序
==========================================

基于 wecom-aibot-sdk（WSClient 长连接模式），在内部企微群中实现充值单全流程管理。
V1 使用模拟千川余额查询，全流程跑通后再接入真实开放 API。

真实消息帧结构（抓包验证）：
{
  "cmd": "aibot_msg_callback",
  "headers": {"req_id": "..."},
  "body": {
    "chattype": "group" | "single",
    "chatid": "群ID（仅群聊）",
    "from": {"userid": "成员ID"},
    "msgtype": "text" | "image",
    "text": {"content": "@渠道充值助手  实际内容"},
    "image": {"media_id": "...", "url": "...", "aeskey": "..."}
  }
}

运行: python main.py
"""
import asyncio
import json
import logging
import re
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

import config
import cards
import database
import ocr_tencent
import qianchuan
import recharge_detector
import excel_exporter

from wecom_aibot_sdk import WSClient, WSAuthFailureError, WSReconnectExhaustedError


# ========== 日志配置（同时输出到控制台和文件，UTF-8 保证 Windows 中文正常） ==========

LOG_FILE = Path(__file__).parent / "bot_run.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        # 追加模式：保留历史日志，进程崩溃/重启后的现场可追溯
        logging.FileHandler(LOG_FILE, mode="a", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("recharge_bot")


def _log_exception(context: str) -> None:
    """记录完整异常堆栈到日志"""
    logger.error("%s 发生异常:\n%s", context, traceback.format_exc())


# ========== 运行时状态 ==========

# WSClient 全局引用（事件 handler 需要用它调用 reply 等方法）
_client: WSClient | None = None

# 致命错误信号：SDK 放弃重连时 set，外层守护循环据此销毁旧连接并重建
_stop_event: asyncio.Event | None = None

# 分步引导会话: {session_key: {"step": 2, "platform": "dy_qianchuan"}}
_sessions: dict[str, dict[str, Any]] = {}

# 确认卡待创建数据: {task_id: 充值参数}，按钮点击回调时凭 task_id 取回
_pending_creates: dict[str, dict[str, Any]] = {}

# 预登记确认卡（方案 A）：自然语言/OCR 识别后先发确认卡，用户确认才入表
# _pending_confirms: {task_id: {"intent": RechargeIntent, "source_text": str, "userid": str,
#                  "chatid": str, "chattype": str, "waiting_for": None|"amount"|"account", "created_at": datetime}}
_pending_confirms: dict[str, dict[str, Any]] = {}
# userid → task_id 反向索引，用户回复修正文本时定位待确认记录（每人同时仅一条待确认）
_pending_confirms_by_user: dict[str, str] = {}

# 预登记确认卡有效期（秒），超时自动丢弃，避免僵尸记录堆积
_PENDING_CONFIRM_TTL = 1800


def _session_key(userid: str, chatid: str = "") -> str:
    """群聊按 群+人 隔离，私聊统一 private"""
    return f"{userid}:{chatid or 'private'}"


def _new_task_id() -> str:
    """生成卡片 task_id（毫秒时间戳，14 字符，满足企微最长 32 字节限制）"""
    return f"t{int(datetime.now().timestamp() * 1000)}"


def _get_pending_confirm(task_id: str) -> dict[str, Any] | None:
    """取待确认记录，过期（超过 TTL）则清理并返回 None"""
    record = _pending_confirms.get(task_id)
    if not record:
        return None
    age = (datetime.now() - record["created_at"]).total_seconds()
    if age > _PENDING_CONFIRM_TTL:
        _discard_pending_confirm(task_id)
        return None
    return record


def _discard_pending_confirm(task_id: str) -> None:
    """清理一条待确认记录（含反向索引）"""
    record = _pending_confirms.pop(task_id, None)
    if record:
        _pending_confirms_by_user.pop(record.get("userid", ""), None)


# ========== 帧解析辅助 ==========

def _extract_text(frame: dict[str, Any]) -> dict[str, str]:
    """从文本消息帧提取标准字段"""
    body = frame.get("body", {})
    raw_content = body.get("text", {}).get("content", "")
    return {
        "userid": body.get("from", {}).get("userid", ""),
        "chatid": body.get("chatid", ""),
        "chattype": body.get("chattype", "single"),
        "content": raw_content,
    }


def _strip_mention(content: str) -> str:
    """
    去掉群消息开头的 @机器人 标记。
    群里实际内容形如：'@渠道充值助手  群消息测试'（@后可能有多个空格）
    私聊没有 mention，正则不匹配，原样返回。
    """
    return re.sub(r"^@[^\s@]+\s*", "", content).strip()


def _extract_card_event(frame: dict[str, Any]) -> tuple[str, str, str, str]:
    """
    从模板卡片事件帧提取 (task_id, button_key, userid, chatid)。
    依据真机抓包（aibot_event_callback）的真实结构：
      body.chatid、body.from.userid 位于 body 顶层；
      按钮标识位于 body.event.template_card_event.event_key。
    """
    body = frame.get("body", {}) or {}
    tce = body.get("event", {}).get("template_card_event", {}) or {}
    task_id = tce.get("task_id", "")
    button_key = tce.get("event_key", "")
    userid = body.get("from", {}).get("userid", "")
    chatid = body.get("chatid", "")
    return task_id, button_key, userid, chatid


# ========== 回复辅助 ==========

async def _reply_text(client: WSClient, frame: dict[str, Any], content: str) -> None:
    """
    被动回复一条文本消息（复用入站帧的 req_id）。
    注意：aibot 长连接的普通回复 aibot_respond_msg 不支持 msgtype=text，
    文本统一用 markdown 类型承载（依据官方文档 path/101463）。
    仅适用于消息回调帧（aibot_msg_callback），事件回调帧请用 _send_text_to_chat。
    """
    await client.reply(frame, {
        "msgtype": "markdown",
        "markdown": {"content": content},
    })


def _chat_target(chatid: str, userid: str) -> str:
    """主动推送的目标会话：群聊用 chatid，单聊 chatid 为空时用 userid"""
    return chatid or userid


async def _send_text_to_chat(client: WSClient, chatid: str, userid: str, content: str) -> None:
    """
    主动推送 markdown 到指定会话（aibot_send_msg）。
    卡片按钮事件帧（aibot_event_callback）的 req_id 不允许被动回复（会报 846605），
    因此事件处理中所有新发消息都走主动推送。
    """
    await client.send_message(_chat_target(chatid, userid), {
        "msgtype": "markdown",
        "markdown": {"content": content},
    })


async def _send_card_to_chat(client: WSClient, chatid: str, userid: str, card: dict[str, Any]) -> None:
    """主动推送一张模板卡片到指定会话（aibot_send_msg），用于卡片事件回调后的新卡片"""
    await client.send_message(_chat_target(chatid, userid), {
        "msgtype": "template_card",
        "template_card": card,
    })


# ========== 指令解析 ==========

# 平台别名到内部编码
PLATFORM_ALIASES = {
    "千川": "dy_qianchuan", "抖音": "dy_qianchuan", "dy": "dy_qianchuan",
    "qianchuan": "dy_qianchuan",
    "小红书": "xhs_ads", "聚光": "xhs_ads", "xhs": "xhs_ads",
}


def _parse_fast_command(text: str) -> dict[str, str] | None:
    """
    解析快进指令: #充值 平台=千川 客户=XX 账户=123 金额=5000
    入参 text 已去掉 @mention。返回 dict 或 None。
    """
    if not text.startswith("#充值"):
        return None

    result: dict[str, str] = {}
    for part in text.split()[1:]:  # 跳过 "#充值" 本身
        if "=" in part:
            k, v = part.split("=", 1)
        elif ":" in part:
            k, v = part.split(":", 1)
        else:
            continue
        result[k.strip()] = v.strip()

    if result.get("平台") in PLATFORM_ALIASES:
        result["platform"] = PLATFORM_ALIASES[result["平台"]]

    required = {"platform", "客户", "账户", "金额"}
    return result if required.issubset(result.keys()) else None


def _parse_simple_command(text: str) -> tuple[str, str]:
    """
    解析简单指令，返回 (指令名, 参数)。
    例如 '#查询 RC-001' → ('查询', 'RC-001')
    """
    if not text.startswith("#"):
        return "", ""
    parts = text.split(maxsplit=1)
    cmd = parts[0].lstrip("#")
    arg = parts[1].strip() if len(parts) > 1 else ""
    return cmd, arg


def _parse_order_id(text: str) -> str:
    """
    从文本中解析充值单编号（格式 RC-YYYYMMDD-NNN），找不到返回空串。
    用于"带订单号归档"：用户发截图时附带 RC-XXX，可精确归档到指定单（支持代充场景）。
    """
    if not text:
        return ""
    m = re.search(r"RC-\d{8}-\d{3,}", text, re.IGNORECASE)
    return m.group(0).upper() if m else ""


# ========== 文本消息主入口 ==========

async def handle_text_message(frame: dict[str, Any], override_info: dict[str, Any] | None = None) -> None:
    """处理文本消息（message.text 事件）

    :param frame: WebSocket 原始帧
    :param override_info: mixed handler 传入的强制覆盖信息，跳过 _extract_text 解析
    """
    client = _client
    if client is None:
        return

    try:
        info = override_info if override_info else _extract_text(frame)
        userid = info["userid"]
        chatid = info["chatid"]
        text = _strip_mention(info["content"])
        chattype = info.get("chattype", "group")

        logger.info("收到文本 userid=%s chatid=%s chattype=%s text=%s", userid, chatid, info["chattype"], text)

        if not text:
            await _reply_text(client, frame, "你好，我是渠道充值助手。发送 #帮助 查看可用指令。")
            return

        # 0. 预登记确认卡字段修正追问（最高优先级）：
        #    用户点了"金额不对/账户不对"后，机器人等待其下一条文本作为新值。
        #    此状态下任何文本都按字段值处理（不再走指令/自然语言识别），避免误判。
        pc_task_id = _pending_confirms_by_user.get(userid)
        if pc_task_id:
            pc_record = _get_pending_confirm(pc_task_id)
            if pc_record and pc_record.get("waiting_for"):
                await _apply_field_correction(client, frame, pc_record, pc_task_id, text)
                return
            if not pc_record:
                # 记录已过期，清理反向索引
                _pending_confirms_by_user.pop(userid, None)

        # 1. 快进指令优先
        fast = _parse_fast_command(text)
        if fast:
            await _handle_fast_recharge(client, frame, userid, chatid, fast)
            return

        # 2. 简单指令
        cmd, arg = _parse_simple_command(text)
        if cmd:
            await _handle_simple_command(client, frame, userid, chatid, cmd, arg)
            return

        # 4. 分步引导中的文本输入
        session = _sessions.get(_session_key(userid, chatid))
        if session:
            await _handle_session_step(client, frame, userid, chatid, session, text)
            return

        # 5. 自然语言充值识别（最后一道关卡，不命中即静默忽略）
        #    命中后直接生成工单并推送运营群（单笔即时推送），不再走确认卡流程
        intent = recharge_detector.detect(text)
        if intent.matched:
            await _dispatch_workorder(client, frame, userid, chatid, info["chattype"], text, intent)
            return

        # 6. 兜底：只有用户明确 @ 了机器人但什么都没说 → 打招呼；否则静默
        if not text.strip():
            await _reply_text(client, frame, "你好，我是渠道充值助手。发送 #帮助 查看可用指令。")
    except Exception:
        _log_exception("handle_text_message")
        try:
            await _reply_text(client, frame, "处理消息时发生异常，请联系管理员查看 bot_run.log")
        except Exception:
            logger.error("异常兜底回复也失败了:\n%s", traceback.format_exc())


# ========== 充值工单推送（识别 → 入表 → 生成 Excel → 推送运营群） ==========

async def _dispatch_workorder(
    client: WSClient,
    frame: dict[str, Any],
    userid: str,
    chatid: str,
    chattype: str,
    source_text: str,
    intent: "recharge_detector.RechargeIntent",
) -> None:
    """
    识别到充值需求后：生成工单入表 → 渲染单笔 Excel → 推送到运营群。
    充值运营根据工单前往第三方平台充值，机器人不参与下游充值与归档流程。

    与旧的预登记确认卡流程互斥：命中识别后直接走本链路，不再发确认卡。
    """
    # 计算缺失字段（仅写入备注，不阻塞推送——运营拿到工单后可人工补全）
    missing: list[str] = []
    if not intent.platform:
        missing.append("平台")
    if not intent.account_id:
        missing.append("账户")
    if not intent.amount:
        missing.append("金额")
    if not intent.customer_name:
        missing.append("客户")
    remark = f"工单推送，缺失字段: {', '.join(missing)}" if missing else ""

    # 入表生成工单（parse_method=workorder 标记来源，便于后续统计）
    try:
        order = database.create_order(
            customer_name=intent.customer_name or "(待补充)",
            platform=intent.platform or "(待补充)",
            account_id=intent.account_id or "(待补充)",
            recharge_amount=intent.amount or 0.0,
            balance_before=None,
            requester=userid,
            remark=remark,
            initial_status="pending",
            source_text=source_text,
            parse_method="workorder",
            chatid=chatid,
            chattype=chattype,
        )
    except Exception:
        _log_exception("dispatch_workorder_create_order")
        await _reply_text(client, frame, "识别到充值需求，但生成工单失败，请联系管理员查看日志。")
        return

    order_id = order["order_id"]

    # 未启用推送或未配置目标群：工单已入表，但只回复发起人、不推送
    target = config.WORKORDER_DISPATCH_CHATID
    if not config.WORKORDER_DISPATCH_ENABLED or not target:
        await _reply_text(
            client, frame,
            f"充值工单已生成：{order_id}\n"
            f"客户：{order['customer_name']}  金额：¥{order['recharge_amount']:,.2f}\n"
            f"（未配置目标群 chatid，工单未推送，请联系管理员在 config.py 填入 WORKORDER_DISPATCH_CHATID）",
        )
        logger.info("工单已生成但未推送（目标群未配置）order_id=%s", order_id)
        return

    # 渲染 Excel → 上传素材 → 推送目标群
    try:
        xlsx_bytes = excel_exporter.render_workorder_xlsx(order)
        filename = f"{order_id}.xlsx"
        upload = await client.upload_media(xlsx_bytes, type="file", filename=filename)
        media_id = upload.get("media_id")
        if not media_id:
            raise RuntimeError(f"上传素材未返回 media_id: {upload}")
        await client.send_media_message(target, "file", media_id)
    except Exception:
        _log_exception("dispatch_workorder_push")
        await _reply_text(
            client, frame,
            f"充值工单 {order_id} 已生成，但推送到运营群失败，请联系管理员查看日志。",
        )
        return

    # 推送成功 → 回复发起人回执
    await _reply_text(
        client, frame,
        f"充值工单已生成并推送到运营群：{order_id}\n"
        f"客户：{order['customer_name']}  金额：¥{order['recharge_amount']:,.2f}\n"
        f"充值运营将根据工单前往第三方平台充值。",
    )
    logger.info("工单已生成并推送 order_id=%s target=%s missing=%s", order_id, target, missing)


# ========== 自然语言登记（群聊监听） ==========

_PLATFORM_LABEL = {
    "dy_qianchuan": "抖音千川",
    "xhs_ads": "小红书聚光",
}


async def _handle_natural_recharge(
    client: WSClient,
    frame: dict[str, Any],
    userid: str,
    chatid: str,
    source_text: str,
    intent: "recharge_detector.RechargeIntent",
    chattype: str = "group",
) -> None:
    """
    识别到自然语言充值需求 → 发预登记确认卡 → 用户确认后才入表（方案 A）。

    设计:
      - 识别到充值意图后不直接入表，先发一张【预登记确认卡】展示 4 个字段
      - 用户核对无误点"确认登记"才真正 create_order；点"金额不对/账户不对"则追问修正
      - 并发拦截（同账户未完成单）延迟到用户确认时再查，避免误拦截修正场景
      - 入口同时支持：群聊 @机器人 自然语言 / 单聊窗口发图（OCR）/ 群聊图文混排
    """
    # 每人同时仅一条待确认：若已有未完成的，丢弃旧的
    old_task_id = _pending_confirms_by_user.get(userid)
    if old_task_id:
        _discard_pending_confirm(old_task_id)

    task_id = _new_task_id()
    _pending_confirms[task_id] = {
        "intent": intent,
        "source_text": source_text,
        "userid": userid,
        "chatid": chatid,
        "chattype": chattype,
        "waiting_for": None,
        "created_at": datetime.now(),
    }
    _pending_confirms_by_user[userid] = task_id

    card = cards.preconfirm_card(
        customer=intent.customer_name or "",
        platform=intent.platform or "",
        account_id=intent.account_id or "",
        amount=intent.amount or 0.0,
        task_id=task_id,
    )
    try:
        await client.reply_template_card(frame, card)
    except Exception:
        _log_exception("reply_preconfirm_card")
        _discard_pending_confirm(task_id)
        await _reply_text(client, frame, "识别到充值需求，但发送确认卡失败，请联系管理员查看日志。")
        return

    logger.info("预登记确认卡已发 task_id=%s userid=%s platform=%s account=%s amount=%s missing=%s",
                task_id, userid, intent.platform, intent.account_id, intent.amount, intent.missing)


async def _finalize_preconfirm(
    client: WSClient,
    frame: dict[str, Any],
    task_id: str,
    record: dict[str, Any],
) -> None:
    """用户点"确认登记" → 校验并发 → 入表 → 原地更新原卡为待核对卡（事件帧走 update_template_card 独立通道）"""
    intent = record["intent"]
    account_id = intent.account_id or ""
    userid = record["userid"]
    chatid = record["chatid"]

    # 并发拦截：确认时再查一次（修正账户后可能与已有单冲突）
    if account_id and database.has_executing_order(account_id):
        await _send_text_to_chat(client, chatid, userid,
                                 f"注意：账户 {account_id} 已有未完成的充值单，请先完成或取消再登记。本次已取消。")
        _discard_pending_confirm(task_id)
        return

    customer = intent.customer_name or "(待补充客户)"
    platform = intent.platform or "(待补充平台)"
    amount = intent.amount or 0.0
    # 重新计算缺失字段（用户可能修正过）
    missing: list[str] = []
    if not intent.platform:
        missing.append("平台")
    if not intent.account_id:
        missing.append("账户")
    if not intent.amount:
        missing.append("金额")
    if not intent.customer_name:
        missing.append("客户")
    remark = f"自然语言登记，缺失字段: {', '.join(missing)}" if missing else ""

    try:
        order = database.create_order(
            customer_name=customer,
            platform=platform,
            account_id=account_id or "(待补充账户)",
            recharge_amount=amount,
            balance_before=None,  # 自然语言登记不查真实余额
            requester=userid,
            remark=remark,
            initial_status="pending",
            source_text=record["source_text"],
            parse_method="natural",
            chatid=chatid,
            chattype=record["chattype"],
        )
    except Exception:
        _log_exception("finalize_preconfirm_create_order")
        await _send_text_to_chat(client, chatid, userid, "登记充值单时发生异常，请联系管理员。")
        return

    _discard_pending_confirm(task_id)

    # 原地把预登记确认卡更新为「待核对卡」。
    # 事件帧不能被动 reply（会报 846605），但 update_template_card 走独立通道 RESPONSE_UPDATE，可在事件帧内调用。
    # 待核对卡与原卡同为 button_interaction，card_type 一致，避免 42045 card_action Missing。
    try:
        await client.update_template_card(frame, cards.pending_review_card(order, task_id))
        logger.info("预登记确认完成（原卡已原地更新为待核对卡） order_id=%s platform=%s amount=%.2f missing=%s",
                    order["order_id"], platform, amount, missing)
    except Exception:
        # update 失败时回退 markdown 回执，保证用户有反馈；错误栈写入日志用于定位
        _log_exception("finalize_preconfirm_update_card")
        platform_label = _PLATFORM_LABEL.get(platform, platform)
        lines = [
            f"> **充值单已登记**  `{order['order_id']}`",
            f"> ",
            f"> - 客户：{customer}",
            f"> - 平台：{platform_label}",
            f"> - 账户：{account_id or '(待补充)'}",
            f"> - 金额：**¥{amount:,.2f}**",
        ]
        if missing:
            lines.append(f"> ")
            lines.append(f"> _系统未能自动识别：{', '.join(missing)}，请人工核对后补全_")
        await _send_text_to_chat(client, chatid, userid, "\n".join(lines))


async def _handle_preconfirm_button(
    client: WSClient,
    frame: dict[str, Any],
    task_id: str,
    button_key: str,
    userid: str,
    chatid: str,
) -> None:
    """预登记确认卡的 4 个按钮回调（事件帧，只能主动推送）"""
    record = _get_pending_confirm(task_id)
    if not record:
        await _send_text_to_chat(client, chatid, userid,
                                 "该确认卡已过期（超过 30 分钟未操作），请重新发送充值需求。")
        return

    if button_key.startswith("pc_confirm"):
        await _finalize_preconfirm(client, frame, task_id, record)
    elif button_key.startswith("pc_cancel"):
        _discard_pending_confirm(task_id)
        await _send_text_to_chat(client, chatid, userid, "已取消本次登记。")
    elif button_key.startswith("pc_fix_amount"):
        record["waiting_for"] = "amount"
        await _send_text_to_chat(client, chatid, userid,
                                 "请回复正确的充值金额（纯数字，如 47500 或 5000.50）：")
        logger.info("预登记等待金额修正 task_id=%s", task_id)
    elif button_key.startswith("pc_fix_account"):
        record["waiting_for"] = "account"
        await _send_text_to_chat(client, chatid, userid,
                                 "请回复正确的账户ID（纯数字）：")
        logger.info("预登记等待账户修正 task_id=%s", task_id)
    else:
        await _send_text_to_chat(client, chatid, userid, "未识别的确认卡操作。")


def _action_order_id(button_key: str) -> str:
    """
    从 "action:RC-XXXX" 格式的按钮 key 中解析 order_id。
    状态流转卡的 task_id 不是 order_id（必须与原卡一致），因此按钮 key 统一携带 order_id 供回调查单。
    """
    return button_key.split(":", 1)[1] if ":" in button_key else ""


async def _handle_pending_review_button(
    client: WSClient,
    frame: dict[str, Any],
    task_id: str,
    button_key: str,
    userid: str,
    chatid: str,
) -> None:
    """
    待核对卡按钮回调：pending -> confirmed / cancelled，并用 update_template_card 原地变卡。
    与待核对卡同为 button_interaction，同类型更新不报 42045。
    """
    order_id = _action_order_id(button_key)
    order = database.get_order(order_id) if order_id else None
    if not order:
        await _send_text_to_chat(client, chatid, userid, f"充值单不存在或已失效：{order_id}")
        return

    if button_key.startswith("pr_approve"):
        if order["status"] != "pending":
            await _send_text_to_chat(client, chatid, userid,
                f"充值单 {order_id} 当前状态为「{cards.STATUS_TEXT.get(order['status'], order['status'])}」，无法核对通过。")
            return
        if not database.transition_status(order_id, "confirmed", userid):
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 状态流转失败。")
            return
        try:
            await client.update_template_card(frame, cards.confirmed_recharge_card(order, task_id))
            logger.info("待核对通过 order_id=%s -> confirmed", order_id)
        except Exception:
            _log_exception("pr_approve_update_card")
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 已确认，请前往平台充值。")

    elif button_key.startswith("pr_cancel"):
        if not database.transition_status(order_id, "cancelled", userid, "业务核对取消"):
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 取消失败（可能已处理）。")
            return
        try:
            await client.update_template_card(frame, cards.cancelled_card(order, task_id))
            logger.info("待核对取消 order_id=%s -> cancelled", order_id)
        except Exception:
            _log_exception("pr_cancel_update_card")
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 已取消。")


async def _handle_confirmed_recharge_button(
    client: WSClient,
    frame: dict[str, Any],
    task_id: str,
    button_key: str,
    userid: str,
    chatid: str,
) -> None:
    """
    待充值卡按钮回调：confirmed -> executing / cancelled，用 update_template_card 原地变卡。
    """
    order_id = _action_order_id(button_key)
    order = database.get_order(order_id) if order_id else None
    if not order:
        await _send_text_to_chat(client, chatid, userid, f"充值单不存在或已失效：{order_id}")
        return

    if button_key.startswith("cr_start"):
        if order["status"] != "confirmed":
            await _send_text_to_chat(client, chatid, userid,
                f"充值单 {order_id} 当前状态为「{cards.STATUS_TEXT.get(order['status'], order['status'])}」，无法开始充值。")
            return
        if not database.transition_status(order_id, "executing", userid):
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 状态流转失败。")
            return
        try:
            await client.update_template_card(frame, cards.executing_card(order, task_id))
            logger.info("待充值开始 order_id=%s -> executing", order_id)
        except Exception:
            _log_exception("cr_start_update_card")
            await _send_text_to_chat(client, chatid, userid,
                f"充值单 {order_id} 已开始执行。充值完成后请在群里 @机器人 或单聊发送充值成功截图。")

    elif button_key.startswith("cr_cancel"):
        if not database.transition_status(order_id, "cancelled", userid, "待充值阶段取消"):
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 取消失败（可能已处理）。")
            return
        try:
            await client.update_template_card(frame, cards.cancelled_card(order, task_id))
            logger.info("待充值取消 order_id=%s -> cancelled", order_id)
        except Exception:
            _log_exception("cr_cancel_update_card")
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 已取消。")


async def _apply_field_correction(
    client: WSClient,
    frame: dict[str, Any],
    record: dict[str, Any],
    task_id: str,
    text: str,
) -> None:
    """用户回复的文本作为待修正字段的新值，更新后重发确认卡（消息帧可被动回复卡片）"""
    field = record["waiting_for"]
    intent = record["intent"]

    if field == "amount":
        cleaned = re.sub(r"[^\d.]", "", text)
        try:
            val = float(cleaned)
        except ValueError:
            await _reply_text(client, frame, f"金额格式不对，你发的是 '{text}'，请回复纯数字（如 47500）。")
            return
        if val <= 0:
            await _reply_text(client, frame, "金额必须大于 0，请重新回复。")
            return
        intent.amount = val
        logger.info("金额已修正 task_id=%s amount=%s", task_id, val)
    elif field == "account":
        cleaned = re.sub(r"[^\d]", "", text)
        if not cleaned:
            await _reply_text(client, frame, "账户ID应该是纯数字，请重新回复。")
            return
        intent.account_id = cleaned
        logger.info("账户已修正 task_id=%s account=%s", task_id, cleaned)
    else:
        # 不应到达，保险处理
        record["waiting_for"] = None
        return

    record["waiting_for"] = None

    # 重发确认卡：企微要求 task_id 全局唯一（重复会报 42014），故必须用新 task_id。
    # 先发卡片，成功后再把记录从旧 task_id 迁移到新 task_id；
    # 失败时保留旧记录（intent 已更新），用户仍可点旧卡的"确认登记"完成（金额已是新值）。
    new_task_id = _new_task_id()
    card = cards.preconfirm_card(
        customer=intent.customer_name or "",
        platform=intent.platform or "",
        account_id=intent.account_id or "",
        amount=intent.amount or 0.0,
        task_id=new_task_id,
    )
    try:
        await client.reply_template_card(frame, card)
    except Exception:
        _log_exception("reply_preconfirm_card_after_fix")
        cur = f"¥{intent.amount:,.2f}" if field == "amount" else (intent.account_id or "")
        await _reply_text(client, frame,
                          f"字段已更新（{field}={cur}），但重发确认卡失败。"
                          f"你仍可点击原卡片的「确认登记」完成登记（已使用更新后的值）。")
        return

    # 发送成功，迁移记录到新 task_id
    rec = _pending_confirms.pop(task_id, None)
    if rec:
        _pending_confirms[new_task_id] = rec
        _pending_confirms_by_user[rec["userid"]] = new_task_id
    logger.info("确认卡已重发 old_task=%s new_task=%s", task_id, new_task_id)


# ========== 快进模式 ==========

async def _handle_fast_recharge(
    client: WSClient,
    frame: dict[str, Any],
    userid: str,
    chatid: str,
    params: dict[str, str],
) -> None:
    """#充值 平台=千川 客户=XX 账户=123 金额=5000 → 校验后发确认卡"""
    platform = params["platform"]
    customer = params["客户"]
    account_id = params["账户"]

    try:
        amount = float(params["金额"])
    except ValueError:
        await _reply_text(client, frame, f"金额格式不对，你发的是 '{params['金额']}'，应该是纯数字。")
        return

    ok, msg = qianchuan.validate_amount(amount)
    if not ok:
        await _reply_text(client, frame, f"校验失败：{msg}")
        return

    if database.has_executing_order(account_id):
        await _reply_text(client, frame, f"账户 {account_id} 已有未完成的充值单，请先完成或取消再发起。")
        return

    # 模拟查余额（同步 sleep 很短，V1 可接受；V2 改真实 HTTP 时再异步化）
    balance = None
    if platform == "dy_qianchuan":
        balance = qianchuan.query_account_balance(account_id)
        if balance is None:
            await _reply_text(client, frame, f"千川账户 {account_id} 查询不到余额（可能不存在或无权限），请确认账户ID。")
            return

    order_id = database.generate_order_id()
    task_id = _new_task_id()

    _pending_creates[task_id] = {
        "customer": customer,
        "platform": platform,
        "account_id": account_id,
        "amount": amount,
        "balance": balance,
        "userid": userid,
        "chatid": chatid,
        "order_id": order_id,
    }

    card = cards.confirm_order_card(
        order_id=order_id,
        customer=customer,
        platform=platform,
        account_id=account_id,
        amount=amount,
        balance=balance,
        task_id=task_id,
    )
    await client.reply_template_card(frame, card)
    logger.info("快进指令已发确认卡 order_id=%s task_id=%s", order_id, task_id)


# ========== 简单指令 ==========

async def _handle_simple_command(
    client: WSClient,
    frame: dict[str, Any],
    userid: str,
    chatid: str,
    cmd: str,
    arg: str,
) -> None:
    """处理 #帮助/#查询/#我的充值/#指引/#取消/#失败/#充值"""

    if cmd == "帮助":
        help_text = (
            "> **渠道充值助手 · 指令清单**\n"
            "> \n"
            "> - `#充值` — 分步引导创建充值单\n"
            "> - `#充值 平台=千川 客户=XX 账户=ID 金额=N` — 快进模式一步到位\n"
            "> - `#查询 RC-XXX` 或客户名 — 查询充值单详情\n"
            "> - `#我的充值` — 查看近 7 天的充值单\n"
            "> - `#指引 RC-XXX` — 重新获取平台操作指引\n"
            "> - `#取消 RC-XXX` — 取消充值单\n"
            "> - `#失败 RC-XXX 原因` — 标记执行失败\n"
            "> \n"
            "> 也可直接 @我 发送充值需求文字或截图，自动识别并登记"
        )
        await _reply_text(client, frame, help_text)
        return

    if cmd == "查询":
        if not arg:
            await _reply_text(client, frame, "用法：#查询 充值单编号 或 客户名称")
            return
        await _do_query(client, frame, arg)
        return

    if cmd == "我的充值":
        orders = database.find_my_orders(userid, days=7)
        if not orders:
            await _reply_text(client, frame, "你近 7 天没有充值单。")
            return
        lines = ["> **近 7 天充值单**", "> "]
        for o in orders[:10]:
            status_text = cards.STATUS_TEXT.get(o["status"], o["status"])
            lines.append(f"> - `[{status_text}]` {o['order_id']}　{o['customer_name']}　**¥{o['recharge_amount']:,.2f}**")
        await _reply_text(client, frame, "\n".join(lines))
        return

    if cmd == "指引":
        if not arg:
            await _reply_text(client, frame, "用法：#指引 充值单编号")
            return
        order = database.get_order(arg)
        if not order:
            await _reply_text(client, frame, f"没找到充值单 {arg}")
            return
        await client.reply_template_card(frame, cards.guide_card(
            order_id=order["order_id"],
            platform=order["platform"],
            account_id=order["account_id"],
            amount=order["recharge_amount"],
        ))
        return

    if cmd == "取消":
        if not arg:
            await _reply_text(client, frame, "用法：#取消 充值单编号")
            return
        order = database.get_order(arg)
        if not order:
            await _reply_text(client, frame, f"没找到充值单 {arg}")
            return
        if database.transition_status(arg, "cancelled", userid, remark="运营主动取消"):
            await _reply_text(client, frame, f"充值单 {arg} 已取消。")
        else:
            await _reply_text(client, frame, f"当前状态（{cards.STATUS_TEXT.get(order['status'], order['status'])}）不允许取消。")
        return

    if cmd == "失败":
        parts = arg.split(maxsplit=1)
        order_id = parts[0] if parts else ""
        reason = parts[1] if len(parts) > 1 else ""
        if not order_id:
            await _reply_text(client, frame, "用法：#失败 RC-XXX 失败原因")
            return
        order = database.get_order(order_id)
        if not order:
            await _reply_text(client, frame, f"没找到充值单 {order_id}")
            return
        if database.transition_status(order_id, "failed", userid, remark=reason):
            await _reply_text(client, frame, f"充值单 {order_id} 已标记失败。原因：{reason or '未填写'}")
        else:
            await _reply_text(client, frame, f"当前状态（{cards.STATUS_TEXT.get(order['status'], order['status'])}）不允许标记失败。")
        return

    if cmd == "充值":
        # 纯 #充值（快进解析失败时落到这里）→ 分步引导
        await _start_stepwise_guide(client, frame, userid, chatid)
        return

    await _reply_text(client, frame, f"未知指令 #{cmd}。发送 #帮助 查看可用指令。")


async def _do_query(client: WSClient, frame: dict[str, Any], keyword: str) -> None:
    """按编号或客户名查询"""
    if keyword.upper().startswith("RC-"):
        order = database.get_order(keyword.upper())
        if not order:
            await _reply_text(client, frame, f"没找到充值单 {keyword.upper()}")
            return
        await client.reply_template_card(frame, cards.order_detail_card(order))
        return

    orders = database.find_orders_by_customer(keyword, limit=5)
    if not orders:
        await _reply_text(client, frame, f"没找到客户包含「{keyword}」的充值单。")
        return
    lines = [f"> **客户「{keyword}」最近 {len(orders)} 笔**", "> "]
    for o in orders:
        status_text = cards.STATUS_TEXT.get(o["status"], o["status"])
        lines.append(f"> - `[{status_text}]` {o['order_id']}　**¥{o['recharge_amount']:,.2f}**")
    await _reply_text(client, frame, "\n".join(lines))


# ========== 分步引导 ==========

async def _start_stepwise_guide(client: WSClient, frame: dict[str, Any], userid: str, chatid: str) -> None:
    """第一步：发平台选择按钮卡"""
    card = cards.button_card(
        title="请选择充值平台",
        desc="也可以直接用快进格式：#充值 平台=千川 客户=XX 账户=ID 金额=N",
        buttons=[
            {"text": "抖音千川", "key": "select_platform_qianchuan"},
            {"text": "小红书聚光", "key": "select_platform_xhs"},
        ],
        task_id="guide_platform",
    )
    _sessions[_session_key(userid, chatid)] = {"step": 1, "platform": None}
    await client.reply_template_card(frame, card)


async def _handle_session_step(
    client: WSClient,
    frame: dict[str, Any],
    userid: str,
    chatid: str,
    session: dict[str, Any],
    text: str,
) -> None:
    """第二步：接收 '客户名 账户ID 金额' 文本，校验后发确认卡"""
    if session.get("step") != 2:
        _sessions.pop(_session_key(userid, chatid), None)
        await _reply_text(client, frame, "会话已过期，请重新发送 #充值")
        return

    platform = session["platform"]
    parts = text.split()
    if len(parts) < 3:
        await _reply_text(client, frame, "请用空格分隔 3 个字段：客户名称 账户ID 金额\n示例：XX广告 1234567 5000")
        return

    customer, account_id, amount_text = parts[0], parts[1], parts[2]
    try:
        amount = float(amount_text)
    except ValueError:
        await _reply_text(client, frame, f"金额格式不对，第三个字段应该是数字，你发的是 '{amount_text}'")
        return

    ok, msg = qianchuan.validate_amount(amount)
    if not ok:
        await _reply_text(client, frame, f"校验失败：{msg}")
        return

    if database.has_executing_order(account_id):
        await _reply_text(client, frame, f"账户 {account_id} 已有未完成的充值单，请先完成或取消再发起。")
        return

    balance = None
    if platform == "dy_qianchuan":
        balance = qianchuan.query_account_balance(account_id)
        if balance is None:
            await _reply_text(client, frame, f"千川账户 {account_id} 查询不到余额，请确认账户ID。")
            return

    order_id = database.generate_order_id()
    task_id = _new_task_id()

    _pending_creates[task_id] = {
        "customer": customer,
        "platform": platform,
        "account_id": account_id,
        "amount": amount,
        "balance": balance,
        "userid": userid,
        "chatid": chatid,
        "order_id": order_id,
    }
    _sessions.pop(_session_key(userid, chatid), None)

    await client.reply_template_card(frame, cards.confirm_order_card(
        order_id=order_id,
        customer=customer,
        platform=platform,
        account_id=account_id,
        amount=amount,
        balance=balance,
        task_id=task_id,
    ))


# ========== 模板卡片按钮事件 ==========

async def handle_template_card_event(frame: dict[str, Any]) -> None:
    """处理模板卡片按钮点击（event.template_card_event）"""
    client = _client
    if client is None:
        return

    # 首次联调时打印完整事件帧，确认官方真实结构
    logger.info("卡片事件原始帧: %s", frame)

    task_id, button_key, userid, chatid = _extract_card_event(frame)
    logger.info("卡片点击 task_id=%s button_key=%s userid=%s", task_id, button_key, userid)

    # ---- 预登记确认卡（方案 A）：pc_ 前缀按钮优先处理 ----
    if button_key.startswith("pc_"):
        await _handle_preconfirm_button(client, frame, task_id, button_key, userid, chatid)
        return

    # ---- 待核对卡：pr_ 前缀按钮（pending -> confirmed / cancelled）----
    if button_key.startswith("pr_"):
        await _handle_pending_review_button(client, frame, task_id, button_key, userid, chatid)
        return

    # ---- 待充值卡：cr_ 前缀按钮（confirmed -> executing / cancelled）----
    if button_key.startswith("cr_"):
        await _handle_confirmed_recharge_button(client, frame, task_id, button_key, userid, chatid)
        return

    # ---- 分步引导：选平台 ----
    if button_key == "select_platform_qianchuan":
        _sessions[_session_key(userid, chatid)] = {"step": 2, "platform": "dy_qianchuan"}
        await _send_text_to_chat(client, chatid, userid, "已选择抖音千川。请发送（空格分隔）：客户名称 账户ID 充值金额\n示例：XX广告 1234567 5000")
        return

    if button_key == "select_platform_xhs":
        _sessions[_session_key(userid, chatid)] = {"step": 2, "platform": "xhs_ads"}
        await _send_text_to_chat(client, chatid, userid, "已选择小红书聚光。请发送（空格分隔）：客户名称 账户ID 充值金额\n示例：XX广告 1234567 5000")
        return

    # ---- 确认卡：确认/修改/取消 ----
    pending = _pending_creates.get(task_id)

    if button_key == "btn_confirm" and pending:
        order = database.create_order(
            customer_name=pending["customer"],
            platform=pending["platform"],
            account_id=pending["account_id"],
            recharge_amount=pending["amount"],
            balance_before=pending["balance"],
            requester=pending["userid"],
            initial_status="confirmed",
        )
        _pending_creates.pop(task_id, None)
        order_id = order["order_id"]

        # 5 秒内更新原确认卡为纯展示回执，防止重复点击
        # NOTE: 企微 aibot update_template_card 要求更新后的 card_type 必须与原卡（button_interaction）一致，
        # 换成 text_notice 会报 42045 Template_Card card_action Missing or Invalid。暂时跳过，后续重构卡片模板统一成 button_interaction。
        # await client.update_template_card(frame, cards.confirmed_receipt_card(task_id, order_id))
        _ = task_id  # 占位，避免 lint 警告

        # 推送指引卡 + 执行操作卡（事件帧须走主动推送，不能被动 reply）
        # NOTE: send_message 主动推送 template_card 在群聊里报 42045 card_action Missing，
        # 暂用 markdown 文本代替，后续调研 send_message 卡片格式要求。
        platform_label = {"dy_qianchuan": "抖音千川", "xhs_ads": "小红书聚光"}.get(order["platform"], order["platform"])
        guide_md = (
            f"> **充值单已创建**  `{order_id}`\n"
            f"> \n"
            f"> - 客户：{order['customer_name']}　平台：{platform_label}\n"
            f"> - 账户：{order['account_id']}　金额：**¥{order['recharge_amount']:,.2f}**\n"
            f"> \n"
            f"> **千川充值操作步骤**\n"
            f"> 1. 登录千川广告后台\n"
            f"> 2. 左侧菜单 → 财务中心 → 账户充值\n"
            f"> 3. 确认充值账户 = `{order['account_id']}`\n"
            f"> 4. 输入充值金额 = ¥{order['recharge_amount']:,.0f}\n"
            f"> 5. 完成支付后，在**单聊窗口**把充值成功截图发给我归档\n"
            f"> \n"
            f"> 完成后群里发 `#执行 {order_id}` 开始执行，或 `#取消 {order_id}` 作废"
        )
        await _reply_text(client, frame, guide_md)
        logger.info("充值单已创建并下发指引 order_id=%s", order_id)
        return

    if button_key == "btn_modify" and pending:
        _pending_creates.pop(task_id, None)
        # 同 btn_confirm：update_template_card 类型校验暂时跳过
        # await client.update_template_card(frame, cards.notice_card(...))
        await _send_text_to_chat(client, chatid, userid, "好的，请重新发送：客户名称 账户ID 充值金额（空格分隔）")
        return

    if button_key == "btn_cancel" and pending:
        _pending_creates.pop(task_id, None)
        # 同 btn_confirm：update_template_card 类型校验暂时跳过
        return

    # ---- 执行阶段按钮 ----
    if button_key.startswith("exec_start_"):
        order_id = button_key[len("exec_start_"):]
        if database.transition_status(order_id, "executing", userid, remark="运营开始执行"):
            # update_template_card 类型校验暂时跳过（同上）
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 状态更新为【执行中】。完成后请在与我的单聊窗口发送充值成功截图，即可自动归档（群聊图片不会触发识别）。")
        else:
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 状态流转失败，当前状态可能已变更，可用 #查询 {order_id} 确认。")
        return

    if button_key.startswith("exec_cancel_"):
        order_id = button_key[len("exec_cancel_"):]
        if database.transition_status(order_id, "cancelled", userid, remark="运营在操作卡上取消"):
            # update_template_card 类型校验暂时跳过（同上）
            await _send_text_to_chat(client, chatid, userid, f"充值单 {order_id} 已取消。")
        return

    # ---- 完成通知卡按钮 ----
    if button_key == "btn_copy_template":
        order = database.get_order(task_id)
        if order:
            platform_text = cards.PLATFORM_TEXT.get(order["platform"], order["platform"])
            template = (
                f"您好 {order['customer_name']}，您的{platform_text}账户 {order['account_id']} "
                f"充值 ¥{order['recharge_amount']:,.2f} 已到账，如需查询随时联系。"
            )
            await _send_text_to_chat(client, chatid, userid, f"客户通知模板（请手动复制发送）：\n\n{template}")
        return

    if button_key == "btn_query_detail":
        order = database.get_order(task_id)
        if order:
            await _send_text_to_chat(client, chatid, userid, cards.order_detail_markdown(order))
        return

    # ---- 状态流转卡「查看详情」按钮：detail:RC-XXXX（按 order_id 查单）----
    # 事件帧不能推送卡片（42045），故详情用 markdown 文本
    if button_key.startswith("detail:"):
        order = database.get_order(_action_order_id(button_key))
        if order:
            await _send_text_to_chat(client, chatid, userid, cards.order_detail_markdown(order))
        return

    await _send_text_to_chat(client, chatid, userid, f"未识别的按钮操作：{button_key}（task_id={task_id}）")


# ========== 图片消息：自然语言 OCR 识别 + 凭证归档 ==========

async def _try_ocr_recharge(
    client: WSClient,
    frame: dict[str, Any],
    userid: str,
    chatid: str,
    chattype: str,
    image_info: dict[str, Any],
) -> None:
    """
    运营在单聊窗口发截图，OCR 识别图中充值需求 → 命中则登记入表 → 回一句话回执。

    只有在运营名下没有【执行中】的充值单（即不是发凭证截图完成流程）时才走这个分支。
    """
    try:
        # SDK 下载并自动 AES 解密，返回 {"buffer": bytes, "filename": ...}
        result = await client.download_file(image_info["url"], image_info.get("aeskey"))
    except Exception as e:
        logger.error("图片下载失败:\n%s", traceback.format_exc())
        await _reply_text(client, frame, f"图片下载失败：{e}。素材有时效，请重新发送截图。")
        return

    # OCR 识别
    text = ocr_tencent.recognize_image_bytes(result["buffer"])
    if not text:
        await _reply_text(
            client, frame,
            "图片下载成功，但 OCR 未能识别出文字。请确认截图清晰且包含中文充值信息。",
        )
        return

    intent = recharge_detector.detect(text)
    if not intent.matched:
        # 识别器命中关键词但信息不足，或完全没命中充值语义
        await _reply_text(
            client, frame,
            f"图片识别到文字但未能判定为充值需求。\n"
            f"识别原文:\n{text[:200]}\n"
            f"如确为充值单，请补充平台/账户/金额信息后重发，或改用文字 @机器人 告知。",
        )
        logger.info("OCR 识别到文字但未命中充值语义 text=%s", text[:100])
        return

    # 命中 → 生成工单并推送运营群
    logger.info("OCR 识别命中充值意图 platform=%s amount=%.2f", intent.platform, intent.amount)
    await _dispatch_workorder(client, frame, userid, chatid, chattype, source_text=text, intent=intent)


async def handle_mixed_message(frame: dict[str, Any]) -> None:
    """处理图文混排消息（群聊 @机器人 + 图片时服务器推送 msgtype=mixed）

    mixed 结构: body.mixed.item[] 数组，每项 {type: "text"/"image"/"emoji", content: "..."}
    """
    client = _client
    if client is None:
        return

    body = frame.get("body", {})
    userid = body.get("from", {}).get("userid", "")
    chatid = body.get("chatid", "")
    chattype = body.get("chattype", "unknown")
    mixed = body.get("mixed", {}) or {}
    # 企微 aibot mixed 消息真实结构：mixed.msg_item[]，每项 {msgtype: "text"/"image", text: {...}, image: {...}}
    items = mixed.get("msg_item", []) or []

    logger.info("收到 mixed 消息 chattype=%s chatid=%s userid=%s items_count=%d frame=%s",
                chattype, chatid, userid, len(items),
                json.dumps(frame, ensure_ascii=False)[:500])

    # DEBUG：打印完整 mixed 结构，确认企微真实字段名（item vs items 等）
    logger.info("mixed.raw keys=%s data=%s", list(mixed.keys()),
                json.dumps(mixed, ensure_ascii=False)[:800])

    # 拆分文本和图片子项
    text_parts: list[str] = []
    image_parts: list[dict[str, Any]] = []
    for item in items:
        item_msgtype = item.get("msgtype", "")
        if item_msgtype == "text":
            content = item.get("text", {}).get("content", "") or ""
            text_parts.append(content)
        elif item_msgtype == "image":
            image_info = item.get("image", {}) or {}
            if image_info:
                image_parts.append(image_info)

    combined_text = _strip_mention("".join(text_parts)).strip()
    has_image = len(image_parts) > 0
    first_image = image_parts[0] if image_parts else {}

    logger.info("mixed 拆分结果 text=%r has_image=%s image_count=%d",
                combined_text[:100], has_image, len(image_parts))

    # 优先归档：mixed 带图片时，尝试把图片当作充值回执归档。
    # 触发条件（满足其一）：文本带订单号 RC-XXXX（精确/代充归档），或文本不是新充值需求
    # 且发起人有执行中订单。命中则处理完直接返回，不再走新单识别。
    # 以 # 开头的指令不参与归档（如 #查询 RC-XXX 应走查询而非归档）。
    if has_image and not combined_text.lstrip().startswith("#"):
        order_id_hint = _parse_order_id(combined_text)
        intent = recharge_detector.detect(combined_text) if combined_text else None
        if order_id_hint or (intent is None or not intent.matched):
            if await _try_archive_with_hint(client, frame, userid, chatid, chattype, first_image, combined_text):
                return

    # 场景 1：mixed 里有文本 → 走文本路由（可能命中自然语言充值或命令）
    if combined_text:
        # 补齐 _extract_text 返回的标准字段格式
        text_info = {
            "userid": userid,
            "chatid": chatid,
            "chattype": chattype,
            "content": combined_text,
        }
        await handle_text_message(frame, override_info=text_info)
        # 如果同时有图片，顺便做 OCR 兜底（自然语言未命中时多一次机会）
        if has_image:
            intent = recharge_detector.detect(combined_text)
            if not intent.matched:
                await _try_ocr_recharge(client, frame, userid, chatid, chattype, first_image)
        return

    # 场景 2：mixed 里只有图片（没有文本）→ 直接 OCR
    if has_image:
        await _try_ocr_recharge(client, frame, userid, chatid, chattype, first_image)
        return

    logger.info("mixed 消息无文本也无有效图片，跳过")


async def _try_archive_with_hint(
    client: WSClient,
    frame: dict[str, Any],
    userid: str,
    chatid: str,
    chattype: str,
    image_info: dict[str, Any],
    text_hint: str,
) -> bool:
    """
    尝试把图片归档到充值单并流转为 completed。

    返回 True 表示已处理（归档成功，或已明确告知用户无法归档的原因），调用方不应再回退到 OCR；
    返回 False 表示未匹配到任何执行中订单，调用方应回退到 OCR 识别新充值需求。

    关联优先级（解决多人/代充场景的串单问题）：
      1. 文本中带订单号 RC-XXXX → 精确归档到该单（代充人凭单号也能归档，不要求是发起人本人）
      2. 无订单号 → 按发起人查找其最新一笔 executing 订单（兼容"谁发需求谁归档"的默认场景）
    """
    order_id_hint = _parse_order_id(text_hint)

    # 优先级 1：带订单号 → 精确归档
    if order_id_hint:
        order = database.get_order(order_id_hint)
        if not order:
            await _reply_text(client, frame, f"未找到充值单 {order_id_hint}，无法归档。请确认编号是否正确。")
            return True
        if order["status"] != "executing":
            await _reply_text(client, frame,
                f"充值单 {order_id_hint} 当前状态为「{cards.STATUS_TEXT.get(order['status'], order['status'])}」，"
                f"只有【执行中】的充值单才能上传回执归档。")
            return True
        target_order = order
    else:
        # 优先级 2：无订单号 → 按发起人找最新一笔执行中单
        target_order = database.find_active_order_by_requester(userid)
        if not target_order:
            return False

    order_id = target_order["order_id"]

    # 下载图片并落盘归档
    evidence_dir = Path(config.EVIDENCE_DIR) / order_id
    evidence_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    file_path = evidence_dir / f"evidence_{timestamp}.png"

    try:
        result = await client.download_file(image_info["url"], image_info.get("aeskey"))
        file_path.write_bytes(result["buffer"])
    except Exception as e:
        logger.error("图片下载失败:\n%s", traceback.format_exc())
        await _reply_text(client, frame, f"图片下载失败：{e}。素材有时效，请重新发送截图。")
        return True

    database.update_evidence(order_id, str(file_path))
    if not database.transition_status(order_id, "completed", userid, remark="凭证上传，自动完成"):
        await _reply_text(client, frame, f"凭证已保存到 {file_path}，但充值单 {order_id} 状态更新失败（可能已在终态）。")
        return True

    await _reply_text(
        client, frame,
        f"充值单 {order_id} 已完成。\n"
        f"凭证已归档：{file_path}\n"
        f"当前状态：【已完成】",
    )
    await client.reply_template_card(frame, cards.notify_template_card(target_order))
    logger.info("凭证归档完成 order_id=%s path=%s 关联方式=%s",
                order_id, file_path, "订单号" if order_id_hint else "发起人")
    return True


async def handle_image_message(frame: dict[str, Any]) -> None:
    """收到图片 → 优先按订单号/发起人归档执行中订单 → 未匹配则 OCR 识别新充值需求"""
    client = _client
    if client is None:
        return

    body = frame.get("body", {})
    userid = body.get("from", {}).get("userid", "")
    image_info = body.get("image", {}) or {}
    chattype = body.get("chattype", "unknown")
    chatid = body.get("chatid", "")
    # 图片帧可能附带文本描述（部分客户端），作为订单号提示；纯图片则为空，回退按发起人匹配
    text_hint = (body.get("text", {}) or {}).get("content", "") or ""

    logger.info("收到图片 chattype=%s chatid=%s userid=%s media_id=%s",
                chattype, chatid, userid, image_info.get("media_id", ""))

    # 优先归档：带订单号精确归档，否则按发起人匹配执行中单
    if await _try_archive_with_hint(client, frame, userid, chatid, chattype, image_info, text_hint):
        return

    # 未匹配到执行中订单 → 当作充值需求截图，走 OCR 识别登记
    await _try_ocr_recharge(client, frame, userid, chatid, chattype, image_info)


# ========== 连接事件 ==========

def _on_connected() -> None:
    logger.info("WebSocket 已连接")


def _on_authenticated() -> None:
    logger.info("认证成功，机器人就绪 bot_id=%s", config.BOT_ID)


def _on_disconnected(reason: str = "") -> None:
    logger.warning("连接断开: %s", reason)


def _on_error(error: Exception) -> None:
    logger.error("WebSocket 错误: %s", error)
    # 重连耗尽 / 认证失败耗尽：SDK 不再自动重连，通知外层销毁旧连接并重建
    if isinstance(error, (WSAuthFailureError, WSReconnectExhaustedError)):
        logger.error("检测到致命错误，触发外层连接重建")
        if _stop_event is not None:
            _stop_event.set()


def _safe(handler):
    """通用异常包装器：保证 handler 抛错时完整堆栈落盘，不被 SDK 静默吞掉"""
    async def wrapper(frame: dict[str, Any]) -> None:
        try:
            await handler(frame)
        except Exception:
            _log_exception(handler.__name__)
    return wrapper


# ========== 主入口 ==========

async def _run_bot_once() -> None:
    """单次运行：建立连接并阻塞，直到致命错误触发或被中断"""
    global _client, _stop_event
    _stop_event = asyncio.Event()

    # max_reconnect_attempts=-1 / max_auth_failure_attempts=-1：永不放弃重连，
    # 网络抖动或临时认证失败恢复后自动重连，避免累计失败后机器人永久离线
    _client = WSClient(
        bot_id=config.BOT_ID,
        secret=config.BOT_SECRET,
        max_reconnect_attempts=-1,
        max_auth_failure_attempts=-1,
    )

    # 直接传 handler（该 SDK 的 on() 返回 self，不能当装饰器用）
    _client.on("connected", _on_connected)
    _client.on("authenticated", _on_authenticated)
    _client.on("disconnected", _on_disconnected)
    _client.on("error", _on_error)
    # 文本 handler 内部已有精细异常处理；卡片和图片用通用包装器兜底
    _client.on("message.text", handle_text_message)
    _client.on("message.image", _safe(handle_image_message))
    _client.on("message.mixed", _safe(handle_mixed_message))
    # V2 收敛后不再使用模板卡片按钮交互，解除事件注册
    # 原注册：_client.on("event.template_card_event", _safe(handle_template_card_event))

    logger.info("事件注册完成，启动长连接...")
    await _client.connect()
    logger.info("连接已建立，进入运行态，等待消息或致命错误...")
    # 正常运行时永不触发；SDK 放弃重连时由 _on_error set，结束本次运行以便外层重建
    await _stop_event.wait()


async def main() -> None:
    """启动机器人（外层守护：单次运行结束或异常后自动重建连接）"""
    logger.info("=" * 50)
    logger.info("渠道充值自动化系统 — 企微 AI 机器人")
    logger.info("=" * 50)

    database.init_db()
    logger.info("数据库就绪: %s", config.DB_PATH)
    Path(config.EVIDENCE_DIR).mkdir(exist_ok=True)
    logger.info("凭证目录: %s/", config.EVIDENCE_DIR)
    logger.info("在企微群里 @机器人 发送 #帮助 开始测试")

    # 全局捕获事件循环中未处理的 task 异常，避免静默丢失、便于排查崩溃根因
    def _on_loop_exception(loop, context):
        logger.error("事件循环未捕获异常: %s", context.get("message", context))
        exc = context.get("exception")
        if exc is not None:
            logger.error(
                "异常详情:\n%s",
                "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
            )

    asyncio.get_running_loop().set_exception_handler(_on_loop_exception)

    while True:
        try:
            await _run_bot_once()
        except KeyboardInterrupt:
            logger.info("收到中断信号，退出")
            break
        except Exception:
            _log_exception("bot_main_loop")
        logger.warning("机器人运行循环结束，5 秒后重建连接...")
        try:
            if _client is not None:
                await _client.disconnect()
        except Exception:
            pass
        _client = None
        await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
