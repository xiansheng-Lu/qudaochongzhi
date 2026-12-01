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
# V2 收敛后不再引入千川 mock（充值由运营在第三方平台完成）
# import qianchuan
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

        # 简单指令优先（#帮助 / #查询 / #我的 等）
        cmd, arg = _parse_simple_command(text)
        if cmd:
            await _handle_simple_command(client, frame, userid, chatid, cmd, arg)
            return

        # 自然语言充值识别（最后一道关卡，不命中即静默忽略）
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
        await _reply_text(client, frame, cards.order_detail_markdown(order))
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
        await _reply_text(client, frame, cards.order_detail_markdown(order))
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

    # V2 收敛：不再做凭证归档，直接走 OCR 识别登记新单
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
