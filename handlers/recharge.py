# -*- coding: utf-8 -*-
"""外部充值需求群处理器：模板解析、打款截图收集与台账登记。

对 common 的横切能力（回复、图片 OCR、在线台账补写）一律经
common._reply_text(...) 等属性访问调用，保证测试可按需 monkeypatch。
"""
import asyncio
import logging
import re
import time
from datetime import datetime
from typing import Any

from handlers import common
from ledger import excel_store, group_registry, smartsheet_sync, user_store
from recharge import recharge_detector, recharge_request

logger = logging.getLogger("recharge_bot")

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
# 自然写法（未声明收款金额，如「知予慕禾 / 千川账户ID：xxx / 充值20000币」）同样使用上述窗口：
# 客户通常紧接着发打款截图（实测可能超过 10 秒）；没发截图则到点按无截图登记。
# (group_id, sender_id) -> {"msg", "sender_id", "text", "images", "wake", "task"}
_pending_recharge: dict[tuple[str, str], dict[str, Any]] = {}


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
    recharge_request.apply_ledger_policies(requests)
    image_texts = await common._image_texts(msg, image_infos or [])
    if image_texts is None:
        return
    image_paths = [path for path in (getattr(image_texts, "paths", []) or []) if path]
    payments = recharge_request.merge_payments(image_texts)
    blocked, warnings = recharge_request.validate_requests(requests, payments)

    warning_text = "；".join(warnings)

    if blocked:
        await common._reply_text(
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
            data["source_group_id"] = msg.get("group_id", "")
            if image_paths:
                data["payment_images"] = "|".join(image_paths)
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
        common._log_exception("register_requests")
        await common._reply_text(msg, "需求已识别，但台账写入失败，请联系管理员查看日志。")
        return

    skipped_ids = "、".join(item["entry_id"] for item in skipped)
    if not saved:
        await common._reply_text(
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
        ledger_note = "Excel 台账暂被占用，已进入待写队列，文件释放后自动补写并发布充值需求"
    except Exception:
        common._log_exception("register_requests")
        await common._reply_text(msg, "需求已识别，但台账写入失败，请联系管理员查看日志。")
        return

    smartsheet_note = ""
    if smartsheet_sync.is_enabled() and not ledger_note:
        online_ok, online_count = await asyncio.to_thread(common._sync_smartsheet_pending)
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
    await common._reply_text(msg, reply)
    logger.info("台账已登记 %d 条, account=%s, 条目=%s", len(saved), requests[0].account_id, "、".join(item["entry_id"] for item in saved))
    if not ledger_note:
        from handlers import publish
        publish.mark_pending_publish(item["account_id"] for item in saved)
        await publish.flush_pending_publish()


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


def _is_user_mapped(userid: str) -> bool:
    if not userid:
        return False
    name = user_store.get_user_name(userid)
    return bool(name) and name != userid


async def _try_register_name(msg: dict[str, Any], userid: str, text: str) -> None:
    candidate = text.strip()
    if recharge_detector.has_charge_hint(candidate) or re.search(r"\d{3,}", candidate):
        await common._reply_text(
            msg,
            "首次使用请回复你的姓名（1-20字）用于登记，例如：陆文龙。\n"
            "充值需求请按固定模板写清下单日期、投放平台、渠道合作方、客户名称、充值账号ID、对客政策、充值金额、对内政策后重新 @机器人 发送。",
        )
        return
    if 1 <= len(candidate) <= 20:
        user_store.set_user_name(userid, candidate)
        logger.info("发起人已登记 userid=%s name=%s", userid, candidate)
        await common._reply_text(msg, f"已登记你的姓名：{candidate}")
    else:
        await common._reply_text(msg, "首次使用请回复你的姓名（1-20字）用于登记，例如：陆文龙")


def _needs_image_collection(requests: list[Any]) -> bool:
    """声明了收款金额的模板必须有打款截图才能登记，需等待后续图片消息。

    自然写法的需求通常不带收款金额，客户会在文字后紧跟着发打款截图，因此也进入等图窗口；
    模板显式写了收款金额 0，或属于垫款/备款需求时不等待。
    """
    if not requests:
        return False
    declared = requests[0].declared_received
    if declared is not None:
        return bool(declared > 0)
    natural = any(getattr(request, "natural_format", False) for request in requests)
    if not natural:
        return False
    return not any(recharge_request.is_advance_request(request) for request in requests)


async def _collect_recharge_images(key: tuple[str, str], pending: dict[str, Any]) -> None:
    """等同一发送者补发打款截图，窗口结束后用已收集的图片一起登记。"""
    quiet_gap = float(pending.get("quiet_gap", _IMAGE_COLLECT_QUIET_GAP))
    started = time.monotonic()
    hard_deadline = started + float(pending.get("hard_cap", _IMAGE_COLLECT_HARD_CAP))
    deadline = started + float(pending.get("first_wait", _IMAGE_COLLECT_FIRST_WAIT))
    seen = 0
    try:
        while True:
            count = len(pending["images"])
            now = time.monotonic()
            if count > seen:
                seen = count
                deadline = min(now + quiet_gap, hard_deadline)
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
        "first_wait": _IMAGE_COLLECT_FIRST_WAIT,
        "hard_cap": _IMAGE_COLLECT_HARD_CAP,
        "quiet_gap": _IMAGE_COLLECT_QUIET_GAP,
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
    text = common._strip_mention(msg.get("content", ""))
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
            await common._reply_text(
                msg,
                "未识别到充值需求，请按以下任一格式重发并 @机器人：\n"
                "① 模板：客户名称、投放平台、充值账号ID、充值金额、对客政策（如「客户名称：一盏灯 / 投放平台：ADQ / 充值账号ID：91071050 / 充值金额：1085 / 对客政策：8.5%」）；\n"
                "② 简写：第一行客户名称，下面写「千川账户ID：xxx」或「ADQ账户ID：xxx」，再写「充值20000币」。",
            )
        else:
            await common._reply_text(
                msg,
                "仅收到图片，未识别到文字充值需求。请先用文字写明充值需求（模板或简写：客户名称、千川/ADQ账户ID、充值金额）并 @机器人，"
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
