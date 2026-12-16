# -*- coding: utf-8 -*-
"""渠道充值台账机器人 — 内部群需求识别与台账登记。

基于 wecom-aibot-sdk 长连接。当前只做：
1. 识别群内充值需求文字或图片 OCR 文字；
2. 解析客户打款截图中的到款字段；
3. 写入新台账并同步维护 Excel。
"""
import asyncio
import logging
import os
import re
import sys
import time
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import config
import database
import excel_exporter
import ocr_tencent
import recharge_detector
import recharge_request
import receipt_verify
import smartsheet_sync

from wecom_aibot_sdk import WSClient, WSAuthFailureError, WSReconnectExhaustedError


_LOG_TO_FILE = os.getenv("LOG_TO_FILE", "true").strip().lower() not in {
    "0", "false", "no", "off",
}
_LOG_FILE = Path(os.getenv("LOG_FILE", str(Path(__file__).parent / "bot_run.log")))
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_BACKUP_COUNT = 3
_handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
if _LOG_TO_FILE:
    _handlers.insert(
        0,
        RotatingFileHandler(
            _LOG_FILE, maxBytes=_LOG_MAX_BYTES, backupCount=_LOG_BACKUP_COUNT, encoding="utf-8"
        ),
    )
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=_handlers,
)
logger = logging.getLogger("recharge_bot")


_client: WSClient | None = None
_stop_event: asyncio.Event | None = None


def _log_exception(context: str) -> None:
    logger.error("%s 发生异常:\n%s", context, traceback.format_exc())


_LOCK_FILE = Path(config.DB_PATH).with_suffix(".lock")
_lock_handle = None


def _acquire_single_instance_lock() -> bool:
    """同一台账只允许一个机器人实例：双实例会互踢连接并双写台账。"""
    global _lock_handle
    handle = open(_LOCK_FILE, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _lock_handle = handle
    return True


_excel_dirty = False
_smartsheet_dirty = False


def _sync_ledger_xlsx() -> bool:
    """把 SQLite 台账同步为 Excel。失败不抛错：置脏标记，看门狗每 30 秒重试。"""
    global _excel_dirty
    try:
        excel_exporter.write_ledger_xlsx(database.list_ledger_entries(), config.LEDGER_XLSX_PATH)
        _excel_dirty = False
        return True
    except Exception:
        _excel_dirty = True
        _log_exception("excel_sync")
        return False


def _sync_smartsheet_pending() -> tuple[bool, int]:
    """把尚未同步到在线智能表格的台账行补写进去。失败置脏标记由看门狗重试。"""
    global _smartsheet_dirty
    if not smartsheet_sync.is_enabled():
        _smartsheet_dirty = False
        return True, 0
    synced = 0
    pending = [
        entry for entry in database.list_ledger_entries()
        if not entry.get("smartsheet_record_id")
    ]
    try:
        for entry in pending:
            record_id = smartsheet_sync.push_entry(entry)
            # 推送成功但未返回 record_id 时写占位符，避免重复补写；后续更新需真实 record_id
            database.update_ledger_entry(
                entry["entry_id"], {"smartsheet_record_id": record_id or "-"}
            )
            synced += 1
            logger.info("在线台账已同步条目 %s record_id=%s", entry["entry_id"], record_id)
    except Exception:
        _smartsheet_dirty = True
        _log_exception("smartsheet_sync")
        return False, synced
    _smartsheet_dirty = False
    return True, synced


def _extract_text(frame: dict[str, Any]) -> dict[str, Any]:
    body = frame.get("body", {})
    return {
        "userid": body.get("from", {}).get("userid", ""),
        "chatid": body.get("chatid", ""),
        "chattype": body.get("chattype", "single"),
        "content": body.get("text", {}).get("content", ""),
        "image_infos": [],
    }


def _strip_mention(content: str) -> str:
    return re.sub(r"^@[^\s@]+\s*", "", content).strip()


_DOWNLOAD_TIMEOUT = 30
_OCR_TIMEOUT = 30
_REPLY_TIMEOUT = 15
_PROCESS_TIMEOUT = 120
_DEDUP_WINDOW_MINUTES = 10
_DEDUP_OVERRIDE_KEYWORD = "确认新单"


async def _reply_text(client: WSClient, frame: dict[str, Any], content: str) -> None:
    try:
        await asyncio.wait_for(
            client.reply(frame, {
                "msgtype": "markdown",
                "markdown": {"content": content},
            }),
            timeout=_REPLY_TIMEOUT,
        )
    except asyncio.TimeoutError:
        # 回复超时说明 WebSocket 已静默卡死（半开连接，send 永久挂起且不抛错，
        # SDK 自身的断线重连感知不到）。必须主动触发重连，否则整个机器人假死。
        logger.error("回复超时 %ds，判定连接卡死，触发重连", _REPLY_TIMEOUT)
        if _stop_event is not None:
            _stop_event.set()


async def _image_texts(
    client: WSClient,
    frame: dict[str, Any],
    image_infos: list[dict[str, Any]],
) -> list[str] | None:
    """返回每张图片的 OCR 文本；任一张失败时已回复用户并返回 None。"""
    texts: list[str] = []
    for info in image_infos:
        try:
            # OCR 是同步调用，必须丢进线程池执行，否则会冻结事件循环
            # （表现：心跳停止、后续所有消息堵死）。
            downloaded = await asyncio.wait_for(
                client.download_file(info["url"], info.get("aeskey")),
                timeout=_DOWNLOAD_TIMEOUT,
            )
            buffer = downloaded["buffer"]
            try:
                incoming_dir = Path(__file__).parent / "output" / "incoming"
                incoming_dir.mkdir(parents=True, exist_ok=True)
                (incoming_dir / f"{time.strftime('%Y%m%d_%H%M%S')}_{len(texts)}.png").write_bytes(buffer)
            except Exception:
                _log_exception("save_incoming_image")
            text = await asyncio.wait_for(
                asyncio.to_thread(
                    ocr_tencent.recognize_image_bytes, buffer
                ),
                timeout=_OCR_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.error("图片下载或 OCR 超时 url=%s", info.get("url", ""))
            await _reply_text(client, frame, "图片识别超时，请重新发送打款截图。")
            return None
        except Exception:
            _log_exception("image_ocr")
            await _reply_text(client, frame, "图片下载或识别失败，请重新发送打款截图。")
            return None
        if not text:
            logger.error("打款截图 OCR 未返回文字 url=%s", info.get("url", ""))
            await _reply_text(client, frame, "打款截图识别失败，请重新发送打款截图。")
            return None
        texts.append(text)
    return texts


def _fmt_money(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


def _format_ledger_reply(
    saved: list[dict[str, Any]],
    warnings: list[str],
    excel_note: str,
    smartsheet_note: str = "",
) -> str:
    """登记成功后的群回复：条目、客户、平台、各账户金额与政策、到款状态。"""
    first = saved[0]
    ids = "、".join(item["entry_id"] for item in saved)
    lines = [f"**已登记 {len(saved)} 条**：{ids}"]
    customer = first.get("customer_name") or ""
    entity = first.get("entity_name") or ""
    if customer:
        lines.append(f"客户：{customer}（{entity}）" if entity else f"客户：{customer}")
    lines.append(f"平台：{first.get('platform') or '待确认'}")

    for item in saved:
        prefix = f"{item['entry_id']}｜" if len(saved) > 1 else ""
        outbound = item.get("outbound_payment_amount")
        outbound_text = (
            f"对外打款 {_fmt_money(outbound)}"
            if outbound not in (None, "")
            else "对外打款 待确认"
        )
        lines.append(
            f"{prefix}账户 {item.get('account_id') or ''}"
            f"｜应充值 {_fmt_money(item.get('recharge_amount_coin'))} 币"
            f"｜下单现金 {_fmt_money(item.get('order_amount_cash'))}"
            f"｜{outbound_text}"
        )

    policies = [f"对客 {first.get('customer_policy') or '待确认'}"]
    internal = first.get("internal_policy") or ""
    policies.append(f"对内 {internal}" if internal else "对内 未填")
    lines.append("政策：" + "｜".join(policies))

    paid = [item for item in saved if item.get("received_amount") not in (None, "", 0)]
    if paid:
        for item in paid:
            parts = [f"到款 {_fmt_money(item['received_amount'])}"]
            if item.get("received_at"):
                parts.append(f"时间 {item['received_at']}")
            if item.get("payer"):
                parts.append(f"打款人 {item['payer']}")
            if item.get("paying_entity"):
                parts.append(f"到款主体 {item['paying_entity']}")
            line = "，".join(parts)
            if len(paid) == len(saved):
                if len(saved) > 1:
                    line = f"{line}（账户 {item.get('account_id') or ''}）"
            elif len(saved) > 1:
                line = f"{line}，整单共用（台账合并显示）"
            lines.append(line)
    elif first.get("paying_entity") == "回款":
        lines.append("到款：暂未到账（垫款后到，到款主体记“回款”）")
    else:
        lines.append("到款：暂未到账")

    remark = (first.get("remark") or "").strip()
    if len(saved) == 1 and remark:
        lines.append(f"备注：{remark}")
    if warnings:
        lines.append("提醒：" + "；".join(warnings))
    if excel_note:
        lines.append(excel_note.lstrip("；"))
    if smartsheet_note:
        lines.append(smartsheet_note)
    return "\n".join(lines)


async def _register_requests(
    client: WSClient,
    frame: dict[str, Any],
    userid: str,
    source_text: str,
    image_infos: list[dict[str, Any]] | None = None,
) -> None:
    requests = recharge_request.parse_requests(source_text)
    if not requests:
        return

    recharge_request.resolve_customers(requests)
    image_texts = await _image_texts(client, frame, image_infos or [])
    if image_texts is None:
        return
    payments = recharge_request.merge_payments(image_texts)
    blocked, warnings = recharge_request.validate_requests(requests, payments)

    warning_text = "；".join(warnings)

    if blocked:
        await _reply_text(
            client,
            frame,
            f"已识别 {len(requests)} 条充值需求，暂不登记：{warning_text or '信息不完整'}。",
        )
        return

    saved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    per_account_payments = payments.count > 1 and payments.count == len(requests)
    try:
        for idx, request in enumerate(requests):
            if per_account_payments:
                entry = recharge_request.to_ledger_entry(
                    request,
                    payments,
                    attach_payment=True,
                    payment_item=payments.items[idx],
                )
            else:
                entry = recharge_request.to_ledger_entry(
                    request,
                    payments,
                    attach_payment=(idx == 0 and payments.count > 0),
                )
            data = entry.to_dict()
            data["requester"] = userid
            duplicate = None
            if _DEDUP_OVERRIDE_KEYWORD not in source_text:
                duplicate = database.find_recent_ledger_duplicate(
                    data, window_minutes=_DEDUP_WINDOW_MINUTES
                )
            if duplicate:
                skipped.append(duplicate)
                continue
            saved.append(database.create_ledger_entry(data))
    except Exception:
        _log_exception("register_requests")
        await _reply_text(client, frame, "需求已识别，但台账写入失败，请联系管理员查看日志。")
        return

    # 整单共用一笔打款（一张或多张截图）覆盖多个账户时，多行共享同一个 payment_group，
    # 用于 Excel 把到款金额、到款时间合并单元格展示。
    if (
        saved
        and not per_account_payments
        and payments.count > 0
        and len(saved) > 1
        and saved[0].get("received_amount")
    ):
        group_id = saved[0]["entry_id"]
        for item in saved:
            updated = database.update_ledger_entry(
                item["entry_id"], {"payment_group": group_id}
            )
            if updated:
                item.update(updated)

    # 数据库提交即登记成功；Excel 是派生视图，同步失败只标记重试，不影响回执
    excel_note = ""
    if saved and not _sync_ledger_xlsx():
        logger.warning("Excel 同步失败，已标记每 30 秒自动重试")
        excel_note = "；Excel 台账同步失败，已标记每 30 秒自动重试"

    smartsheet_note = ""
    if saved and smartsheet_sync.is_enabled():
        online_ok, online_count = await asyncio.to_thread(_sync_smartsheet_pending)
        if online_ok:
            logger.info("在线台账已同步 %d 条", online_count)
        else:
            logger.warning("在线台账同步失败，已标记每 30 秒自动重试")
            smartsheet_note = "在线台账同步失败，已标记每 30 秒自动重试"

    saved_ids = "、".join(item["entry_id"] for item in saved)
    skipped_ids = "、".join(item["entry_id"] for item in skipped)

    if not saved:
        await _reply_text(
            client, frame,
            f"该需求已于 {_DEDUP_WINDOW_MINUTES} 分钟内登记过（条目 {skipped_ids}），本次未重复登记。"
            f"如需再登记一单相同需求，请在需求中加一行「{_DEDUP_OVERRIDE_KEYWORD}」后重发。",
        )
        logger.info("重复需求已跳过 %d 条, 原条目=%s", len(skipped), skipped_ids)
        return

    reply = _format_ledger_reply(saved, warnings, excel_note, smartsheet_note)
    if skipped:
        reply += (
            f"\n另 {len(skipped)} 条与 {_DEDUP_WINDOW_MINUTES} 分钟内已登记的需求重复，"
            f"未重复登记（条目 {skipped_ids}）"
        )
    await _reply_text(client, frame, reply)
    logger.info("台账已登记 %d 条, account=%s", len(saved), requests[0].account_id)


def _is_user_mapped(userid: str) -> bool:
    if not userid:
        return False
    name = database.get_user_name(userid)
    return bool(name) and name != userid


async def _try_register_name(client: WSClient, frame: dict[str, Any], userid: str, text: str) -> None:
    candidate = text.strip()
    if recharge_detector.has_charge_hint(candidate) or re.search(r"\d{3,}", candidate):
        await _reply_text(
            client, frame,
            "首次使用请回复你的姓名（1-20字）用于登记，例如：陆文龙。\n"
            "充值需求请用文字写清账户、端口和金额后重新 @机器人 发送。",
        )
        return
    if 1 <= len(candidate) <= 20:
        database.set_user_name(userid, candidate)
        logger.info("发起人已登记 userid=%s name=%s", userid, candidate)
        await _reply_text(client, frame, f"已登记你的姓名：**{candidate}**")
    else:
        await _reply_text(client, frame, "首次使用请回复你的姓名（1-20字）用于登记，例如：陆文龙")


async def _handle_non_demand_images(
    client: WSClient,
    frame: dict[str, Any],
    image_infos: list[dict[str, Any]],
) -> None:
    """没有充值需求文字但带了图片时的处理：识别是否为充值成功回执并解析字段。"""
    image_texts = await _image_texts(client, frame, image_infos)
    if image_texts is None:
        return
    import image_fields

    replies: list[str] = []
    for text in image_texts:
        logger.info("图片 OCR 原文:\n%s", text)
        if image_fields.is_receipt_screenshot(text):
            records = image_fields.parse_receipt_records(text)
            if records:
                entries = database.list_ledger_entries()
                ok, matched, issues = receipt_verify.verify_receipt_records(records, entries)
                if ok:
                    logger.info(
                        "回执核验通过 %d 条, 台账条目=%s",
                        len(matched),
                        "、".join(entry.get("entry_id", "") for _record, entry in matched),
                    )
                    lines_ok = [f"**回执核验无误**（{len(matched)} 条）"]
                    for record, entry in matched:
                        lines_ok.append(
                            f"账户 {record.get('account_id', '')}"
                            f"｜支出 {_fmt_money(record.get('amount'))}"
                            f"｜对应 {entry.get('entry_id', '')}"
                        )
                    replies.append("\n".join(lines_ok))
                else:
                    lines_out = [
                        f"**回执核验有差异**（匹配 {len(matched)}/{len(records)} 条）："
                    ]
                    for record, entry in matched:
                        lines_out.append(
                            f"- 已匹配：账户 {record.get('account_id', '')}"
                            f"｜支出 {_fmt_money(record.get('amount'))}"
                            f"｜对应 {entry.get('entry_id', '')}"
                        )
                    for issue in issues:
                        lines_out.append(f"- {issue}")
                    lines_out.append("识别结果可能受截图清晰度影响，请核对后重发清晰原图。")
                    replies.append("\n".join(lines_out))
            else:
                fields = image_fields.parse_receipt_text(text)
                parts = [
                    f"平台 {fields['platform']}" if fields["platform"] else "",
                    f"账户 {fields['account_id']}" if fields["account_id"] else "",
                    f"充值金额 {fields['amount']}" if fields["amount"] else "",
                    f"订单号 {fields['order_no']}" if fields["order_no"] else "",
                    f"时间 {fields['time']}" if fields["time"] else "",
                    f"状态 {fields['status']}" if fields["status"] else "",
                ]
                detail = "；".join(part for part in parts if part) or "未识别到回执字段"
                replies.append(f"已识别为充值成功回执：{detail}。回执核验尚未接入，本次仅做解析。")
        else:
            replies.append(
                "仅收到图片，未识别为充值成功回执，也未识别到文字充值需求。"
                "发充值需求请用文字写清账户、端口和金额并 @机器人；发打款截图请与需求文字放在同一条消息。"
            )
    await _reply_text(client, frame, "\n".join(replies))


async def _process_text_message(
    client: WSClient,
    frame: dict[str, Any],
    override_info: dict[str, Any] | None,
) -> None:
    info = override_info if override_info is not None else _extract_text(frame)
    userid = info["userid"]
    text = _strip_mention(info["content"])
    logger.info("收到文本 userid=%s chattype=%s text=%s", userid, info.get("chattype", ""), text)
    if not text:
        return
    requests = recharge_request.parse_requests(text)
    if requests:
        await _register_requests(client, frame, userid, text, info.get("image_infos"))
    elif info.get("image_infos"):
        await _handle_non_demand_images(client, frame, info["image_infos"])
    elif not _is_user_mapped(userid):
        await _try_register_name(client, frame, userid, text)


async def handle_text_message(frame: dict[str, Any], override_info: dict[str, Any] | None = None) -> None:
    client = _client
    if client is None:
        return
    try:
        # 单条消息处理总超时兜底：任何未知卡死点也不会让消息无限挂起
        await asyncio.wait_for(
            _process_text_message(client, frame, override_info),
            timeout=_PROCESS_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.error("单条消息处理超过 %ds 已放弃，等待用户重发", _PROCESS_TIMEOUT)
        await _reply_text(client, frame, "处理超时，请重新发送该充值需求。")
    except Exception:
        _log_exception("handle_text_message")


async def handle_mixed_message(frame: dict[str, Any]) -> None:
    client = _client
    if client is None:
        return
    body = frame.get("body", {})
    userid = body.get("from", {}).get("userid", "")
    chattype = body.get("chattype", "unknown")
    items = (body.get("mixed", {}) or {}).get("msg_item", []) or []
    text_parts: list[str] = []
    images: list[dict[str, Any]] = []
    for item in items:
        if item.get("msgtype") == "text":
            text_parts.append(item.get("text", {}).get("content", "") or "")
        elif item.get("msgtype") == "image":
            image = item.get("image", {}) or {}
            if image:
                images.append(image)

    combined = _strip_mention("".join(text_parts)).strip()
    if combined:
        await handle_text_message(frame, {
            "userid": userid, "chatid": body.get("chatid", ""),
            "chattype": chattype, "content": combined, "image_infos": images,
        })
        return
    if images:
        await _handle_non_demand_images(client, frame, images)


async def handle_image_message(frame: dict[str, Any]) -> None:
    client = _client
    if client is None:
        return
    body = frame.get("body", {})
    image = body.get("image", {}) or {}
    if image:
        await _handle_non_demand_images(client, frame, [image])
        return
    await _reply_text(
        client, frame,
        "仅收到图片，未识别到文字充值需求。请用文字写清账户、端口和金额后 @机器人 发送。",
    )


def _on_connected() -> None:
    logger.info("WebSocket 已连接")


def _on_authenticated() -> None:
    global _last_sdk_activity, _session_started_at
    _last_sdk_activity = time.monotonic()
    _session_started_at = time.monotonic()
    logger.info("认证成功，机器人就绪 bot_id=%s", config.BOT_ID)


class _SdkLogger:
    """接管 SDK 日志（SDK 默认用 print 打 stdout，不是 logging）。

    - 每次调用刷新存活时间戳：心跳（DEBUG）是唯一可靠的连接存活信号；
    - 同时转发到标准 logging 落文件，事后可查连接层细节；
    - DEBUG 心跳只刷时间戳不落日志，避免每 30 秒刷屏。
    """

    def __init__(self) -> None:
        self._log = logging.getLogger("recharge_bot.sdk")

    @staticmethod
    def _touch() -> None:
        global _last_sdk_activity
        _last_sdk_activity = time.monotonic()

    @staticmethod
    def _text(message: Any, args: tuple[Any, ...]) -> str:
        extra = " ".join(str(a) for a in args)
        return f"{message} {extra}".rstrip()

    def debug(self, message: Any, *args: Any) -> None:
        self._touch()
        self._log.debug(self._text(message, args))

    def info(self, message: Any, *args: Any) -> None:
        self._touch()
        self._log.info(self._text(message, args))

    def warn(self, message: Any, *args: Any) -> None:
        self._touch()
        self._log.warning(self._text(message, args))

    def error(self, message: Any, *args: Any) -> None:
        self._touch()
        self._log.error(self._text(message, args))


# 连接静默死亡时：心跳和日志全部停止且不抛异常（SDK 自身感知不到）。
# 看门狗盯 SDK 日志活动（心跳 30s 一次），超过 90s 无活动判定假死强制重连。
_WATCHDOG_INTERVAL = 30
_WATCHDOG_STALE = 90
_last_sdk_activity: float = time.monotonic()

# 重连退避：5s 起逐级翻倍，30s 封顶；认证后稳定存活超 60s 则归零（下次断线仍 5s 快连）
_RECONNECT_BASE = 5
_RECONNECT_MAX = 30
_STABLE_SESSION_SECONDS = 60
_session_started_at: float | None = None


async def _watchdog_loop() -> None:
    while True:
        await asyncio.sleep(_WATCHDOG_INTERVAL)
        if _excel_dirty:
            _sync_ledger_xlsx()
        if _smartsheet_dirty:
            await asyncio.to_thread(_sync_smartsheet_pending)
        idle = time.monotonic() - _last_sdk_activity
        if idle > _WATCHDOG_STALE:
            logger.error(
                "SDK 已 %.0fs 无任何活动（心跳停止），判定连接假死，触发重连", idle
            )
            if _stop_event is not None:
                _stop_event.set()
            return


def _on_disconnected(reason: str = "") -> None:
    logger.warning("连接断开: %s", reason)
    if _stop_event is not None:
        _stop_event.set()


def _on_error(error: Exception) -> None:
    logger.error("WebSocket 错误: %s", error)
    if isinstance(error, (WSAuthFailureError, WSReconnectExhaustedError)) and _stop_event is not None:
        _stop_event.set()


def _safe(handler):
    async def wrapper(frame: dict[str, Any]) -> None:
        try:
            await handler(frame)
        except Exception:
            _log_exception(handler.__name__)
    return wrapper


async def _run_bot_once() -> None:
    global _client, _stop_event, _session_started_at
    _stop_event = asyncio.Event()
    _session_started_at = None
    _client = WSClient(
        bot_id=config.BOT_ID,
        secret=config.BOT_SECRET,
        logger=_SdkLogger(),
        # SDK 内部重连必须关闭（0）：否则服务端踢线时 SDK 内部重连与外层主循环
        # 重连同时建新连接，互相触发"New connection established"踢线，5 秒一次死循环。
        # 重连决策权统一收归 main() 外层循环：正常断线靠 disconnected 事件，
        # 静默假死靠心跳看门狗。
        max_reconnect_attempts=0,
        max_auth_failure_attempts=-1,
    )
    _client.on("connected", _on_connected)
    _client.on("authenticated", _on_authenticated)
    _client.on("disconnected", _on_disconnected)
    _client.on("error", _on_error)
    _client.on("message.text", handle_text_message)
    _client.on("message.image", _safe(handle_image_message))
    _client.on("message.mixed", _safe(handle_mixed_message))
    logger.info("事件注册完成，启动长连接...")
    watchdog = asyncio.create_task(_watchdog_loop())
    try:
        await _client.connect()
        logger.info("连接已建立，进入运行态，等待消息...")
        await _stop_event.wait()
    finally:
        watchdog.cancel()


async def main() -> None:
    global _smartsheet_dirty
    logger.info("=" * 50)
    logger.info("渠道充值台账机器人")
    logger.info("=" * 50)
    if not _acquire_single_instance_lock():
        logger.error(
            "已有另一个机器人实例在运行（锁文件 %s 被占用），本进程退出", _LOCK_FILE
        )
        return
    try:
        config.validate_credentials()
    except RuntimeError as e:
        logger.error("配置检查失败: %s", e)
        return

    database.init_db()
    if not _sync_ledger_xlsx():
        logger.warning("初始 Excel 台账同步失败，将在后台每 30 秒重试")
    logger.info("台账就绪 db=%s xlsx=%s", config.DB_PATH, config.LEDGER_XLSX_PATH)
    if smartsheet_sync.is_enabled():
        _smartsheet_dirty = True
        logger.info("在线台账（智能表格）同步已启用，未同步行将在后台补齐")
    logger.info("在内部群 @机器人 发送充值需求即可登记台账")

    def _on_loop_exception(loop, context):
        logger.error("事件循环未捕获异常: %s", context.get("message", context))

    asyncio.get_running_loop().set_exception_handler(_on_loop_exception)
    retry_count = 0
    while True:
        try:
            await _run_bot_once()
        except KeyboardInterrupt:
            logger.info("收到中断信号，退出")
            break
        except Exception:
            _log_exception("bot_main_loop")
        if (
            _session_started_at is not None
            and time.monotonic() - _session_started_at >= _STABLE_SESSION_SECONDS
        ):
            retry_count = 0
        delay = min(_RECONNECT_BASE * (2 ** retry_count), _RECONNECT_MAX)
        retry_count += 1
        logger.warning("机器人运行循环结束，%d 秒后重建连接（连续第 %d 次）...", delay, retry_count)
        try:
            if _client is not None:
                await _client.disconnect()
        except Exception:
            pass
        _client = None
        await asyncio.sleep(delay)


if __name__ == "__main__":
    asyncio.run(main())
