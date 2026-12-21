# -*- coding: utf-8 -*-
"""渠道充值台账机器人 — 自研 IM 通道驱动（外部需求群 + 内部充值发布群）。

由 im_channel / rpa_adapter 接收已登记群的消息并归一化，本文件只做消息路由与业务处理：
1. 外部充值需求群：识别充值需求文字，解析打款截图，写入 Excel 台账（唯一正本）并累计客户映射，增量推送在线智能表格；
2. 内部充值发布群：响应「核算并发布 + 账户ID」，核算通过后把结构化充值单发送到充值发布群；
3. 内部充值发布群：识别回执截图并核验台账记录，通过后累计客户映射、标记已复核。
"""
import asyncio
import logging
import os
import re
import sys
import time
import traceback
from collections import OrderedDict
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import charge_publish
import chat_target
import config
import excel_store
import group_registry
import im_channel
import ocr_tencent
import rpa_adapter
import recharge_detector
import recharge_request
import receipt_verify
import smartsheet_sync
import user_store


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


_channel: im_channel.IMChannel | None = None


def _log_exception(context: str) -> None:
    logger.error("%s 发生异常:\n%s", context, traceback.format_exc())


_LOCK_FILE = Path(config.LEDGER_XLSX_PATH).with_suffix(".lock")
_lock_handle = None


def _acquire_single_instance_lock() -> bool:
    """同一台账只允许一个机器人实例：双实例会互相抢消息并双写台账。"""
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


_smartsheet_dirty = False


def _sync_smartsheet_pending() -> tuple[bool, int]:
    """把尚未同步到在线智能表格的台账行补写进去。失败置脏标记由后台任务重试。"""
    global _smartsheet_dirty
    if not smartsheet_sync.is_enabled():
        _smartsheet_dirty = False
        return True, 0
    synced = 0
    try:
        pending = [
            entry for entry in excel_store.list_entries()
            if not entry.get("smartsheet_record_id")
        ]
        for entry in pending:
            record_id = smartsheet_sync.push_entry(entry)
            # 推送成功但未返回 record_id 时写占位符，避免重复补写；后续更新需真实 record_id
            excel_store.update_entry(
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


def _flush_pending_ledger() -> bool:
    """Excel 被占用期间排队的登记行补写；仍被占用时静默等下一轮。"""
    try:
        flushed = excel_store.flush_pending()
    except excel_store.LedgerWriteError:
        logger.warning("待写台账补写失败：Excel 仍被占用，30 秒后重试")
        return False
    except Exception:
        _log_exception("flush_pending_ledger")
        return False
    if flushed:
        logger.info("待写台账队列已补写 %d 条: %s", len(flushed), "、".join(e["entry_id"] for e in flushed))
    return bool(flushed)


def _strip_mention(content: str) -> str:
    return re.sub(r"^\s*(?:@[^\s@]+\s*)+", "", content or "").strip()


_DOWNLOAD_TIMEOUT = 30
_OCR_TIMEOUT = 30
_REPLY_TIMEOUT = 15
_PROCESS_TIMEOUT = 120
_DEDUP_WINDOW_MINUTES = 10
_DEDUP_OVERRIDE_KEYWORD = "确认新单"

# 企微里文字模板与打款截图是两条独立消息：模板先到，截图紧随其后。
# 声明了收款金额的模板先挂起，等同一发送者在该群紧接着发来的图片：
# 首图最多等 30 秒；每收到一张图片，静默期重置为 3 秒；总等待不超过 45 秒。
# 到点后用已收集的图片一起登记（一张都没有则按无截图处理）。同一发送者再发新模板时，
# 旧模板作废（由新模板接管等待）。
_IMAGE_COLLECT_FIRST_WAIT = 30.0
_IMAGE_COLLECT_QUIET_GAP = 3.0
_IMAGE_COLLECT_HARD_CAP = 45.0
# (group_id, sender_id) -> {"msg", "sender_id", "text", "images", "wake", "task"}
_pending_recharge: dict[tuple[str, str], dict[str, Any]] = {}

# 消息级幂等：同一 msg_id 只处理一次（外部群消息可能丢失、重复、乱序）
_MSG_DEDUP_WINDOW_SECONDS = 600
_MSG_DEDUP_MAX = 5000
_seen_msg_ids: "OrderedDict[str, float]" = OrderedDict()


def _is_duplicate_message(msg_id: str) -> bool:
    if not msg_id:
        return False
    now = time.monotonic()
    while len(_seen_msg_ids) >= _MSG_DEDUP_MAX or (
        _seen_msg_ids and now - next(iter(_seen_msg_ids.values())) > _MSG_DEDUP_WINDOW_SECONDS
    ):
        _seen_msg_ids.popitem(last=False)
    if msg_id in _seen_msg_ids:
        return True
    _seen_msg_ids[msg_id] = now
    return False


async def _reply_text(msg: dict[str, Any], content: str) -> None:
    channel = _channel
    if channel is None or not content:
        return
    try:
        await asyncio.wait_for(
            channel.send_text(msg["group_id"], content),
            timeout=_REPLY_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.error(
            "回复超时 %ds group_id=%s msg_id=%s，已放弃本次回复",
            _REPLY_TIMEOUT, msg.get("group_id", ""), msg.get("msg_id", ""),
        )
    except Exception:
        _log_exception("reply_text")


async def _image_texts(
    msg: dict[str, Any],
    image_infos: list[dict[str, Any]],
) -> list[str] | None:
    """返回每张图片的 OCR 文本；任一张失败时已回复用户并返回 None。"""
    channel = _channel
    if channel is None:
        return None
    texts: list[str] = []
    for info in image_infos:
        url = str(info.get("url") or "")
        try:
            # OCR 是同步调用，必须丢进线程池执行，否则会冻结事件循环。
            buffer = await asyncio.wait_for(
                channel.download_image(url, info.get("aeskey")),
                timeout=_DOWNLOAD_TIMEOUT,
            )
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
            logger.error("图片下载或 OCR 超时 url=%s", url)
            await _reply_text(msg, "图片识别超时，请重新发送打款截图。")
            return None
        except Exception:
            _log_exception("image_ocr")
            await _reply_text(msg, "图片下载或识别失败，请重新发送打款截图。")
            return None
        if not text:
            logger.error("打款截图 OCR 未返回文字 url=%s", url)
            await _reply_text(msg, "打款截图识别失败，请重新发送打款截图。")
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
    ledger_note: str,
    smartsheet_note: str = "",
) -> str:
    """登记成功后的群回复：正常只回“已登记台账”，仅在出现需人工留意的提醒或异常时追加说明。"""
    lines = ["已登记台账"]
    if warnings:
        lines.append("提醒：" + "；".join(warnings))
    if ledger_note:
        lines.append(ledger_note)
    if smartsheet_note:
        lines.append(smartsheet_note)
    return "\n".join(lines)


async def _run_charge_publish(
    msg: dict[str, Any],
    command: charge_publish.PublishCommand,
) -> None:
    """核算指定账户的台账行：通过则主动发布结构化需求到充值发布群并标记状态，否则阻断。"""
    entries, missing = charge_publish.locate_entries(command.account_ids)
    if not entries:
        await _reply_text(msg, "未在台账找到这些账户ID：" + "、".join(command.account_ids))
        return

    publishable, skipped = charge_publish.filter_publishable(entries, republish=command.republish)
    if not publishable:
        await _reply_text(msg, charge_publish.format_skip_notice(skipped))
        logger.info("全部单据已被状态拦截，未发布：账户=%s", command.account_ids)
        return

    items = [charge_publish.audit_entry(entry) for entry in publishable]
    blocked = any(not item.ok for item in items)
    report = charge_publish.format_audit_report(items, missing, blocked=blocked, skipped=skipped)
    await _reply_text(msg, report)
    if blocked:
        logger.info("核算未通过，已阻断发布：账户=%s", command.account_ids)
        return

    publish_group = chat_target.get_publish_group_id()
    if not publish_group:
        await _reply_text(
            msg, "核算通过，但未配置充值发布群（群注册表 publish_order 群或 RPA_PUBLISH_GROUP_ID），已阻断发布。"
        )
        return

    entry_ids = [item.entry_id for item in items if item.entry_id]
    updated = excel_store.mark_status(entry_ids, charge_publish.STATUS_PUBLISHED)
    logger.info("核算通过，已标记发布状态 %d 条: %s", len(updated), "、".join(updated))

    content = charge_publish.format_publish_message(items)
    try:
        await asyncio.wait_for(
            chat_target.send_markdown(_channel, publish_group, content),
            timeout=_REPLY_TIMEOUT,
        )
        logger.info("充值需求已发布到充值群 group_id=%s, %d 条", publish_group, len(items))
    except asyncio.TimeoutError:
        await _reply_text(msg, "核算通过，但发布到充值群超时，请检查通道后重试。")
    except Exception:
        _log_exception("charge_publish_send")
        await _reply_text(msg, "核算通过，但发布到充值群失败，请联系管理员查看日志。")


async def _register_requests(
    msg: dict[str, Any],
    sender_id: str,
    source_text: str,
    image_infos: list[dict[str, Any]] | None = None,
) -> None:
    requests = recharge_request.parse_requests(source_text)
    if not requests:
        return

    recharge_request.resolve_customers(requests)
    image_texts = await _image_texts(msg, image_infos or [])
    if image_texts is None:
        return
    payments = recharge_request.merge_payments(image_texts)
    blocked, warnings = recharge_request.validate_requests(requests, payments)

    warning_text = "；".join(warnings)

    if blocked:
        await _reply_text(
            msg,
            f"已识别 {len(requests)} 条充值需求，暂不登记：{warning_text or '信息不完整'}。",
        )
        return

    saved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    per_account_payments = payments.count > 1 and payments.count == len(requests)
    try:
        existing = excel_store.list_entries()
        registered_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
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
            data["requester"] = sender_id
            duplicate = None
            if _DEDUP_OVERRIDE_KEYWORD not in source_text:
                duplicate = excel_store.find_recent_duplicate(
                    data,
                    window_minutes=_DEDUP_WINDOW_MINUTES,
                    entries=existing + saved,
                )
            if duplicate:
                skipped.append(duplicate)
                continue
            data["created_at"] = registered_at
            saved.append(data)
    except Exception:
        _log_exception("register_requests")
        await _reply_text(msg, "需求已识别，但台账写入失败，请联系管理员查看日志。")
        return

    skipped_ids = "、".join(item["entry_id"] for item in skipped)
    if not saved:
        await _reply_text(
            msg,
            f"该需求已于 {_DEDUP_WINDOW_MINUTES} 分钟内登记过（条目 {skipped_ids}），本次未重复登记。"
            f"如需再登记一单相同需求，请在需求中加一行「{_DEDUP_OVERRIDE_KEYWORD}」后重发。",
        )
        logger.info("重复需求已跳过 %d 条, 原条目=%s", len(skipped), skipped_ids)
        return

    # 整单共用一笔打款（一张或多张截图）覆盖多个账户时，本批多行合并到款金额、到款时间单元格展示
    merge_payment = (
        not per_account_payments
        and payments.count > 0
        and len(saved) > 1
        and bool(saved[0].get("received_amount"))
    )

    ledger_note = ""
    try:
        saved = excel_store.append_entries(saved, merge_payment=merge_payment, source="登记")
    except excel_store.LedgerWriteError:
        logger.warning("Excel 台账被占用，%d 条登记转入待写队列", len(saved))
        excel_store.queue_pending(saved, merge_payment=merge_payment)
        ledger_note = "Excel 台账暂被占用，已进入待写队列，文件释放后自动补写"
    except Exception:
        _log_exception("register_requests")
        await _reply_text(msg, "需求已识别，但台账写入失败，请联系管理员查看日志。")
        return

    smartsheet_note = ""
    if smartsheet_sync.is_enabled() and not ledger_note:
        online_ok, online_count = await asyncio.to_thread(_sync_smartsheet_pending)
        if online_ok:
            logger.info("在线台账已同步 %d 条", online_count)
        else:
            logger.warning("在线台账同步失败，已标记每 30 秒自动重试")
            smartsheet_note = "在线台账同步失败，已标记每 30 秒自动重试"

    reply = _format_ledger_reply(saved, warnings, ledger_note, smartsheet_note)
    if skipped:
        reply += (
            f"\n另 {len(skipped)} 条与 {_DEDUP_WINDOW_MINUTES} 分钟内已登记的需求重复，"
            f"未重复登记（条目 {skipped_ids}）"
        )
    await _reply_text(msg, reply)
    logger.info("台账已登记 %d 条, account=%s, 条目=%s", len(saved), requests[0].account_id, "、".join(item["entry_id"] for item in saved))


def _is_user_mapped(userid: str) -> bool:
    if not userid:
        return False
    name = user_store.get_user_name(userid)
    return bool(name) and name != userid


async def _try_register_name(msg: dict[str, Any], userid: str, text: str) -> None:
    candidate = text.strip()
    if recharge_detector.has_charge_hint(candidate) or re.search(r"\d{3,}", candidate):
        await _reply_text(
            msg,
            "首次使用请回复你的姓名（1-20字）用于登记，例如：陆文龙。\n"
            "充值需求请按固定模板写清下单日期、投放平台、渠道合作方、客户名称、充值账号ID、对客政策、充值金额、对内政策后重新 @机器人 发送。",
        )
        return
    if 1 <= len(candidate) <= 20:
        user_store.set_user_name(userid, candidate)
        logger.info("发起人已登记 userid=%s name=%s", userid, candidate)
        await _reply_text(msg, f"已登记你的姓名：{candidate}")
    else:
        await _reply_text(msg, "首次使用请回复你的姓名（1-20字）用于登记，例如：陆文龙")


def _learn_mapping_from_receipt(matched: list[tuple[dict[str, Any], dict[str, Any]]]) -> None:
    """回执核验通过后，把回执上的主体公司名与账户ID自动累计进客户映射，并回填台账缺失主体。"""
    items = [
        {
            "entry_id": entry.get("entry_id", ""),
            "account_id": record.get("account_id") or entry.get("account_id", ""),
            "customer_name": entry.get("customer_name", ""),
            "entity_name": record.get("company", ""),
        }
        for record, entry in matched
    ]
    try:
        learned = excel_store.learn_from_receipt(items)
        if learned:
            logger.info("回执核验通过，客户映射已累计 %d 条", learned)
    except excel_store.LedgerWriteError:
        logger.warning("客户映射回写 Excel 失败（文件被占用），下次核验或登记会继续累计")
    except Exception:
        _log_exception("learn_mapping_from_receipt")


def _mark_receipt_verified(matched: list[tuple[dict[str, Any], dict[str, Any]]]) -> None:
    """回执核验通过后，把对应台账条目标记为已复核。"""
    entry_ids = [entry.get("entry_id", "") for _record, entry in matched if entry.get("entry_id")]
    if not entry_ids:
        return
    try:
        updated = excel_store.mark_status(entry_ids, charge_publish.STATUS_VERIFIED)
        if updated:
            logger.info("回执核验通过，已标记复核状态 %d 条: %s", len(updated), "、".join(updated))
    except excel_store.LedgerWriteError:
        logger.warning("台账状态回写失败（文件被占用），本次标记跳过")
    except Exception:
        _log_exception("mark_receipt_verified")


async def _handle_non_demand_images(
    msg: dict[str, Any],
    image_infos: list[dict[str, Any]],
) -> None:
    """没有充值需求文字但带了图片时的处理：识别是否为充值成功回执并解析字段。"""
    image_texts = await _image_texts(msg, image_infos)
    if image_texts is None:
        return
    import image_fields

    replies: list[str] = []
    for text in image_texts:
        logger.info("图片 OCR 原文:\n%s", text)
        if image_fields.is_receipt_screenshot(text):
            records = image_fields.parse_receipt_records(text)
            if records:
                entries = excel_store.list_entries()
                ok, matched, issues = receipt_verify.verify_receipt_records(records, entries)
                if ok:
                    logger.info(
                        "回执核验通过 %d 条, 台账条目=%s",
                        len(matched),
                        "、".join(entry.get("entry_id", "") for _record, entry in matched),
                    )
                    _learn_mapping_from_receipt(matched)
                    _mark_receipt_verified(matched)
                    lines_ok = ["核验金额、账户无误"]
                    for _record, entry in matched:
                        lines_ok.append(
                            f"- {entry.get('entry_id', '')}｜{entry.get('customer_name', '')}"
                            f"｜{entry.get('account_id', '')}"
                            f"｜应充值 {_fmt_money(entry.get('recharge_amount_coin'))}"
                        )
                    replies.append("\n".join(lines_ok))
                else:
                    lines_out = [
                        f"回执核验有差异（匹配 {len(matched)}/{len(records)} 条）："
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
                "发充值需求请用文字按模板写清账户、端口和金额并 @机器人；发打款截图请与需求文字放在同一条消息。"
            )
    await _reply_text(msg, "\n".join(dict.fromkeys(replies)))


def _needs_image_collection(requests: list[Any]) -> bool:
    """声明了收款金额的模板必须有打款截图才能登记，需等待后续图片消息。"""
    declared = requests[0].declared_received if requests else None
    return bool(declared and declared > 0)


async def _collect_recharge_images(key: tuple[str, str], pending: dict[str, Any]) -> None:
    """等同一发送者补发打款截图，窗口结束后用已收集的图片一起登记。"""
    started = time.monotonic()
    hard_deadline = started + _IMAGE_COLLECT_HARD_CAP
    deadline = started + _IMAGE_COLLECT_FIRST_WAIT
    seen = 0
    try:
        while True:
            count = len(pending["images"])
            now = time.monotonic()
            if count > seen:
                seen = count
                deadline = min(now + _IMAGE_COLLECT_QUIET_GAP, hard_deadline)
            if now >= deadline:
                break
            pending["wake"].clear()
            try:
                await asyncio.wait_for(pending["wake"].wait(), timeout=deadline - now)
            except asyncio.TimeoutError:
                pass
    finally:
        if _pending_recharge.get(key) is pending:
            _pending_recharge.pop(key, None)
    logger.info(
        "充值需求收集打款截图结束 sender=%s 图片=%d 张",
        pending["sender_id"], len(pending["images"]),
    )
    await _register_requests(
        pending["msg"], pending["sender_id"], pending["text"], pending["images"]
    )


def _defer_recharge_with_images(
    msg: dict[str, Any], sender_id: str, text: str, requests: list[Any]
) -> None:
    """把声明了收款金额的模板挂起，交给后台任务收集同一发送者紧接着发来的图片。"""
    key = (msg["group_id"], sender_id)
    previous = _pending_recharge.pop(key, None)
    if previous is not None:
        previous["task"].cancel()
        logger.info("同一发送者新模板到达，旧模板的截图等待已作废 sender=%s", sender_id)
    pending: dict[str, Any] = {
        "msg": msg,
        "sender_id": sender_id,
        "text": text,
        "images": [],
        "wake": asyncio.Event(),
        "task": None,
    }
    _pending_recharge[key] = pending
    pending["task"] = asyncio.create_task(_collect_recharge_images(key, pending))
    logger.info(
        "充值需求已挂起等待打款截图 sender=%s 账户数=%d 最多等 %.0f 秒",
        sender_id, len(requests), _IMAGE_COLLECT_FIRST_WAIT,
    )


async def _process_recharge_group(msg: dict[str, Any]) -> None:
    """外部充值需求群：解析并按固定模板登记充值需求。"""
    sender_id = msg["sender_id"]
    text = _strip_mention(msg.get("content", ""))
    images = msg.get("images") or []
    logger.info(
        "收到充值需求群消息 group_id=%s sender_id=%s msg_id=%s images=%d text=%s",
        msg["group_id"], sender_id, msg.get("msg_id", ""), len(images), text,
    )
    if images:
        pending = _pending_recharge.get((msg["group_id"], sender_id))
        if pending is not None:
            pending["images"].extend(images)
            pending["wake"].set()
            logger.info(
                "充值需求收集到打款截图 sender=%s 累计=%d 张",
                sender_id, len(pending["images"]),
            )
            return
    if text:
        requests = recharge_request.parse_requests(text)
        if requests:
            if not images and _needs_image_collection(requests):
                _defer_recharge_with_images(msg, sender_id, text, requests)
                return
            await _register_requests(msg, sender_id, text, images)
            return
    if images:
        if text:
            await _reply_text(
                msg,
                "未识别到充值需求，请按固定模板重发：下单日期、投放平台、渠道合作方、客户名称、充值账号ID、对客政策、充值金额、对内政策；字段缺失时不猜测。",
            )
        else:
            await _reply_text(
                msg,
                "仅收到图片，未识别到文字充值需求。请用文字按固定模板写明充值需求后 @机器人 发送，"
                "打款截图紧跟在该条需求文字之后发送（30 秒内）。",
            )
        return
    if text and not _is_user_mapped(sender_id):
        # 外部充值需求群里的客户闲聊不应被登记成姓名；仅保留内部群的历史姓名登记行为
        group = group_registry.get_group(msg["group_id"]) or {}
        if group.get("group_type") == group_registry.GROUP_TYPE_INTERNAL:
            await _try_register_name(msg, sender_id, text)
        else:
            logger.debug(
                "外部群非模板文本已忽略 group_id=%s sender_id=%s", msg["group_id"], sender_id
            )


async def _process_publish_group(msg: dict[str, Any]) -> None:
    """内部充值发布群：处理核算发布指令与回执截图核验。"""
    sender_id = msg["sender_id"]
    text = _strip_mention(msg.get("content", ""))
    logger.info(
        "收到充值发布群消息 group_id=%s sender_id=%s msg_id=%s text=%s",
        msg["group_id"], sender_id, msg.get("msg_id", ""), text,
    )
    command = charge_publish.parse_publish_command(text)
    if command is not None:
        await _run_charge_publish(msg, command)
        return
    if msg.get("images"):
        await _handle_non_demand_images(msg, msg["images"])
        return
    if text and not _is_user_mapped(sender_id):
        await _try_register_name(msg, sender_id, text)


async def _route_message(msg: dict[str, Any], group: dict[str, Any]) -> None:
    purpose = group["purpose"]
    if purpose == group_registry.PURPOSE_RECHARGE_REQUEST:
        await _process_recharge_group(msg)
    elif purpose == group_registry.PURPOSE_PUBLISH_ORDER:
        await _process_publish_group(msg)
    else:
        logger.warning("未知群用途已忽略 group_id=%s purpose=%s", group["group_id"], purpose)


async def handle_im_message(raw_msg: dict[str, Any]) -> None:
    """自研 IM 通道消息入口：幂等去重 → 群注册表 → @机器人 → 发送者白名单 → 按群用途路由。"""
    msg = im_channel.normalize_message(raw_msg)
    msg_id = msg["msg_id"]
    if _is_duplicate_message(msg_id):
        logger.info("重复消息已忽略 msg_id=%s", msg_id)
        return
    group = group_registry.get_group(msg["group_id"])
    if group is None:
        logger.debug("未登记群消息已忽略 group_id=%s", msg["group_id"])
        return
    # 文字消息必须 @ 机器人才处理；图片消息（打款截图、充值回执截图）在企微里是独立消息，
    # 本身不带 @，放行给群用途处理器：需求群只并入正在等待截图的模板，发布群做回执核验。
    if not msg.get("images") and not im_channel.mentioned_bot(msg):
        logger.debug("未 @机器人 的消息已忽略 group_id=%s msg_id=%s", msg["group_id"], msg_id)
        return
    sender_id = msg["sender_id"]
    if not group_registry.is_sender_allowed(msg["group_id"], sender_id):
        logger.warning(
            "发送者不在白名单已拒绝 group_id=%s sender_id=%s msg_id=%s",
            msg["group_id"], sender_id, msg_id,
        )
        await _reply_text(msg, "你尚未登记为本群授权的充值对接人，本次未执行，请联系管理员登记或转人工处理。")
        return
    try:
        # 单条消息处理总超时兜底：任何未知卡死点也不会让消息无限挂起
        await asyncio.wait_for(_route_message(msg, group), timeout=_PROCESS_TIMEOUT)
    except asyncio.TimeoutError:
        logger.error("单条消息处理超过 %ds 已放弃 msg_id=%s", _PROCESS_TIMEOUT, msg_id)
        await _reply_text(msg, "处理超时，请重新发送该充值需求。")
    except Exception:
        _log_exception("handle_im_message")


def _safe(handler):
    async def wrapper(msg: dict[str, Any]) -> None:
        try:
            await handler(msg)
        except Exception:
            _log_exception(handler.__name__)
    return wrapper


# 后台维护任务：Excel 待写队列补写、在线台账补推。没有 SDK 长连接，本地回调服务常驻即可。
_MAINTENANCE_INTERVAL = 30


async def _maintenance_loop() -> None:
    global _smartsheet_dirty
    while True:
        await asyncio.sleep(_MAINTENANCE_INTERVAL)
        try:
            if excel_store.has_pending():
                if await asyncio.to_thread(_flush_pending_ledger) and smartsheet_sync.is_enabled():
                    _smartsheet_dirty = True
            if _smartsheet_dirty:
                await asyncio.to_thread(_sync_smartsheet_pending)
        except Exception:
            _log_exception("maintenance_loop")


async def _run_bot_once() -> None:
    global _channel
    channel = rpa_adapter.build_channel()
    _channel = channel
    await channel.on_message(_safe(handle_im_message))
    await channel.start()
    logger.info("自研 IM 通道已启动（RPA 接口 %s），等待群消息...", config.RPA_BASE_URL)
    try:
        await asyncio.Event().wait()
    finally:
        await channel.stop()
        _channel = None


async def main() -> None:
    global _smartsheet_dirty
    logger.info("=" * 50)
    logger.info("渠道充值台账机器人（自研 IM 通道）")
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
    problems = group_registry.validate()
    if problems:
        for problem in problems:
            logger.error("群注册表配置问题: %s", problem)
        return

    try:
        excel_store.ensure_workbook()
    except Exception:
        _log_exception("ensure_ledger_workbook")
        logger.warning("Excel 台账初始化检查失败（可能被打开占用），写入时会继续重试: %s", config.LEDGER_XLSX_PATH)
    logger.info("台账就绪 xlsx=%s", config.LEDGER_XLSX_PATH)
    if excel_store.has_pending():
        logger.info("存在待写台账队列，后台任务每 30 秒自动补写")
    if smartsheet_sync.is_enabled():
        _smartsheet_dirty = True
        logger.info("在线台账（智能表格）同步已启用，未同步行将在后台补齐")
    logger.info(
        "群注册表就绪 充值发布群=%s；在已登记群 @机器人 发送充值需求或核算指令即可处理",
        group_registry.get_publish_group_id(),
    )

    def _on_loop_exception(loop, context):
        logger.error("事件循环未捕获异常: %s", context.get("message", context))

    asyncio.get_running_loop().set_exception_handler(_on_loop_exception)
    maintenance = asyncio.create_task(_maintenance_loop())
    try:
        await _run_bot_once()
    except KeyboardInterrupt:
        logger.info("收到中断信号，退出")
    finally:
        maintenance.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
