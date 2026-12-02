# -*- coding: utf-8 -*-
"""
渠道充值自动化系统 — 企微 AI 机器人主程序
==========================================

最简链路：识别充值需求 → 生成工单入表 → 渲染 Excel → 推送到运营群。
充值由运营在第三方平台人工完成，机器人不参与下游充值与归档。

基于 wecom-aibot-sdk（WSClient 长连接模式）。
运行: python -u main.py
"""
import asyncio
import json
import logging
import os
import re
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

import config
import database
import ocr_tencent
import recharge_detector
import excel_exporter

from wecom_aibot_sdk import WSClient, WSAuthFailureError, WSReconnectExhaustedError


# ========== 日志配置 ==========
# 默认同时写文件与 stdout（UTF-8 保证 Windows 中文正常）。
# 容器里设 LOG_TO_FILE=false 即可只写 stdout，交给 docker logs 收集。
_LOG_TO_FILE = os.getenv("LOG_TO_FILE", "true").strip().lower() not in {
    "0", "false", "no", "off",
}
_LOG_FILE = Path(os.getenv("LOG_FILE", str(Path(__file__).parent / "bot_run.log")))
_log_handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
if _LOG_TO_FILE:
    # 追加模式：保留历史日志，进程崩溃/重启后的现场可追溯
    _log_handlers.insert(0, logging.FileHandler(_LOG_FILE, mode="a", encoding="utf-8"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=_log_handlers,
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
    被动回复一条 markdown 文本消息（复用入站帧的 req_id）。
    注意：aibot 长连接的普通回复不支持 msgtype=text，文本统一用 markdown 承载。
    """
    await client.reply(frame, {
        "msgtype": "markdown",
        "markdown": {"content": content},
    })


async def handle_text_message(frame: dict[str, Any], override_info: dict[str, Any] | None = None) -> None:
    """处理文本消息：剥离 @ 标记后识别充值需求，命中即生成工单推送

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

        logger.info("收到文本 userid=%s chatid=%s chattype=%s text=%s", userid, chatid, chattype, text)

        if not text:
            return

        is_mapped = _is_user_mapped(userid)
        intent = recharge_detector.detect(text)
        if intent.matched:
            await _dispatch_workorder(client, frame, userid, chatid, chattype, text, intent)
        elif not is_mapped:
            # 未收录用户的非充值消息：当作姓名自助登记
            # 企微 AI 机器人消息帧只带 userid 不带姓名，故首次使用需用户自报姓名，机器人自动录入
            await _try_register_name(client, frame, userid, text)
        # 已收录用户的非充值消息则静默，避免在群里随意插话
    except Exception:
        _log_exception("handle_text_message")


# ========== 发起人姓名自助登记 ==========

def _is_user_mapped(userid: str) -> bool:
    """userid 是否已收录到 user_map（即有真实姓名映射，而非原样返回 userid）"""
    if not userid:
        return False
    name = database.get_user_name(userid)
    return bool(name) and name != userid


async def _try_register_name(client: WSClient, frame: dict[str, Any], userid: str, text: str) -> None:
    """未收录用户回复非充值内容时，将其当作姓名自助登记。

    企微 AI 机器人消息帧只带 userid 不带姓名，首次使用需用户自报姓名；
    机器人收到未收录用户的非充值消息即自动录入映射，无需管理员手动操作。
    """
    candidate = text.strip()

    # 充值需求不能被当成姓名登记。即使本次识别未命中，也只提示补姓名，
    # 绝不把整句话录进 user_map。
    if recharge_detector.has_charge_hint(candidate) or re.search(r"\d{3,}", candidate):
        await _reply_text(
            client, frame,
            "首次使用请回复你的姓名（1-20字）用于登记，例如：陆文龙。\n"
            "充值需求请用文字写清平台、账户和金额后重新 @机器人 发送。",
        )
        return

    if 1 <= len(candidate) <= 20:
        database.set_user_name(userid, candidate)
        logger.info("用户自助登记姓名 userid=%s name=%s", userid, candidate)
        await _reply_text(
            client, frame,
            f"已登记你的姓名：**{candidate}**\n下次发起充值时，工单发起人将显示你的姓名。",
        )
    else:
        await _reply_text(
            client, frame,
            "首次使用请回复你的姓名（1-20字）用于登记，例如：陆文龙",
        )


# ========== 工单回执渲染 ==========

def _render_workorder_receipt(
    order: dict[str, Any], dispatched: bool = True, requester_mapped: bool = True
) -> str:
    """
    渲染 GitHub 风格工单回执 markdown。

    仅使用企微 AI 机器人真机验证支持的语法：标题 / 表格 / 引用块 / 加粗。
    注意：<font color> 标签不被支持（会原样显示为文本），故不使用颜色。
    平台展示名复用 excel_exporter.PLATFORM_LABEL，与 Excel 工单保持一致。

    :param order: database.create_order / get_order 返回的订单字典
    :param dispatched: 是否已推送到运营群，影响底部提示语
    """
    platform_label = excel_exporter.PLATFORM_LABEL.get(
        order.get("platform", ""), order.get("platform", "")
    )
    amount = order.get("recharge_amount", 0) or 0

    rows = [
        ("客户", order.get("customer_name", "")),
        ("平台", platform_label),
        ("账户", str(order.get("account_id", "") or "")),
        ("金额", f"¥{amount:,.2f}"),
        ("发起人", database.get_user_name(order.get("requester", ""))),
        ("创建时间", order.get("created_at", "")),
    ]
    table_lines = ["| 项目 | 内容 |", "| --- | --- |"]
    for label, value in rows:
        table_lines.append(f"| {label} | {value} |")
    table = "\n".join(table_lines)

    if dispatched:
        tip = "> 已推送到运营群，充值运营将根据工单前往第三方平台充值。"
    else:
        tip = "> 工单已生成，但未推送到运营群（目标群未配置），请联系管理员在 config.py 填入 WORKORDER_DISPATCH_CHATID。"
    remark = order.get("remark", "")
    if remark:
        tip += f"\n> 注：{remark}"
    if not requester_mapped:
        tip += "\n> 首次使用请回复你的姓名（例如：陆文龙），下次工单发起人将显示你的姓名。"

    # 紧凑型：表格后紧跟引用块，无分割线无多余空行，降低消息高度
    return (
        f"## 充值工单 {order['order_id']}\n\n"
        f"{table}\n"
        f"{tip}"
    )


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
    """
    requester_mapped = _is_user_mapped(userid)
    # 缺失字段仅写入备注，不阻塞推送——运营拿到工单后可人工补全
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
            requester=userid,
            remark=remark,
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
        await _reply_text(client, frame, _render_workorder_receipt(order, dispatched=False, requester_mapped=requester_mapped))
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

    # 推送成功 → 回复发起人 GitHub 风格工单回执
    await _reply_text(client, frame, _render_workorder_receipt(order, requester_mapped=requester_mapped))
    logger.info("工单已生成并推送 order_id=%s target=%s missing=%s", order_id, target, missing)


# ========== 截图 OCR 识别 ==========

async def _try_ocr_recharge(
    client: WSClient,
    frame: dict[str, Any],
    userid: str,
    chatid: str,
    chattype: str,
    image_info: dict[str, Any],
) -> None:
    """下载图片 → 腾讯云 OCR 识别 → 命中充值语义则生成工单推送"""
    try:
        # SDK 下载并自动 AES 解密，返回 {"buffer": bytes, "filename": ...}
        result = await client.download_file(image_info["url"], image_info.get("aeskey"))
    except Exception as e:
        logger.error("图片下载失败:\n%s", traceback.format_exc())
        await _reply_text(client, frame, f"图片下载失败：{e}。素材有时效，请重新发送截图。")
        return

    text = ocr_tencent.recognize_image_bytes(result["buffer"])
    if not text:
        await _reply_text(
            client, frame,
            "图片下载成功，但 OCR 未能识别出文字。请确认截图清晰且包含中文充值信息。",
        )
        return

    intent = recharge_detector.detect(text)
    if not intent.matched:
        await _reply_text(
            client, frame,
            f"图片识别到文字但未能判定为充值需求。\n"
            f"识别原文:\n{text[:200]}\n"
            f"如确为充值单，请补充平台/账户/金额信息后重发，或改用文字 @机器人 告知。",
        )
        logger.info("OCR 识别到文字但未命中充值语义 text=%s", text[:100])
        return

    logger.info("OCR 识别命中充值意图 platform=%s amount=%.2f", intent.platform, intent.amount)
    await _dispatch_workorder(client, frame, userid, chatid, chattype, source_text=text, intent=intent)


async def handle_mixed_message(frame: dict[str, Any]) -> None:
    """处理图文混排消息（群聊 @机器人 + 图片时服务器推送 msgtype=mixed）

    mixed 结构: body.mixed.msg_item[]，每项 {msgtype: "text"/"image", text: {...}, image: {...}}
    """
    client = _client
    if client is None:
        return

    body = frame.get("body", {})
    userid = body.get("from", {}).get("userid", "")
    chatid = body.get("chatid", "")
    chattype = body.get("chattype", "unknown")
    mixed = body.get("mixed", {}) or {}
    items = mixed.get("msg_item", []) or []

    logger.info("收到 mixed 消息 chattype=%s chatid=%s userid=%s items_count=%d",
                chattype, chatid, userid, len(items))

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

    # 场景 1：mixed 里有文本 → 走文本识别；文本未命中且有图片时再 OCR 兜底
    if combined_text:
        text_info = {
            "userid": userid,
            "chatid": chatid,
            "chattype": chattype,
            "content": combined_text,
        }
        await handle_text_message(frame, override_info=text_info)
        if has_image:
            intent = recharge_detector.detect(combined_text)
            if not intent.matched:
                await _try_ocr_recharge(client, frame, userid, chatid, chattype, first_image)
        return

    # 场景 2：mixed 里只有图片 → 直接 OCR
    if has_image:
        await _try_ocr_recharge(client, frame, userid, chatid, chattype, first_image)
        return

    logger.info("mixed 消息无文本也无有效图片，跳过")


async def handle_image_message(frame: dict[str, Any]) -> None:
    """收到图片 → OCR 识别，命中充值语义则生成工单推送"""
    client = _client
    if client is None:
        return

    body = frame.get("body", {})
    userid = body.get("from", {}).get("userid", "")
    image_info = body.get("image", {}) or {}
    chattype = body.get("chattype", "unknown")
    chatid = body.get("chatid", "")

    logger.info("收到图片 chattype=%s chatid=%s userid=%s media_id=%s",
                chattype, chatid, userid, image_info.get("media_id", ""))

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

    _client.on("connected", _on_connected)
    _client.on("authenticated", _on_authenticated)
    _client.on("disconnected", _on_disconnected)
    _client.on("error", _on_error)
    # 文本 handler 内部已有精细异常处理；图片和 mixed 用通用包装器兜底
    _client.on("message.text", handle_text_message)
    _client.on("message.image", _safe(handle_image_message))
    _client.on("message.mixed", _safe(handle_mixed_message))

    logger.info("事件注册完成，启动长连接...")
    await _client.connect()
    logger.info("连接已建立，进入运行态，等待消息...")
    # 正常运行时永不触发；SDK 放弃重连时由 _on_error set，结束本次运行以便外层重建
    await _stop_event.wait()


async def main() -> None:
    """启动机器人（外层守护：单次运行结束或异常后自动重建连接）"""
    logger.info("=" * 50)
    logger.info("渠道充值自动化系统 — 企微 AI 机器人")
    logger.info("=" * 50)

    try:
        config.validate_credentials()
    except RuntimeError as e:
        logger.error("配置检查失败: %s", e)
        return

    database.init_db()
    logger.info("数据库就绪: %s", config.DB_PATH)
    logger.info("在企微群里 @机器人 发送充值需求即可生成工单")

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
