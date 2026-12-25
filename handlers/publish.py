# -*- coding: utf-8 -*-
"""内部充值发布群处理器：核算发布指令与回执截图核验。

对 common 的横切能力一律经 common._reply_text(...) 等属性访问调用；
姓名登记相关能力复用 handlers.recharge 中的实现，不做本地绑定。
"""
import asyncio
import logging
from pathlib import Path
from typing import Any

from handlers import common, recharge
from ledger import excel_store, notify_store, receipt_verify
from recharge import charge_publish, chat_target, customer_notify

logger = logging.getLogger("recharge_bot")


_pending_publish_accounts: set[str] = set()


def mark_pending_publish(account_ids: Any) -> None:
    """登记或台账补写成功后，把账户加入待自动发布集合。"""
    for account_id in account_ids:
        aid = str(account_id or "").strip()
        if aid:
            _pending_publish_accounts.add(aid)


def has_pending_publish() -> bool:
    return bool(_pending_publish_accounts)


async def publish_for_accounts(account_ids: list[str]) -> bool:
    """核算指定账户的台账行：通过则自动发布结构化充值需求并标记状态，否则阻断留待重试。"""
    entries, _ = charge_publish.locate_entries(account_ids)
    if not entries:
        return False
    publishable, _skipped = charge_publish.filter_publishable(entries)
    if not publishable:
        return True

    publish_group = chat_target.get_publish_group_id()
    channel = common.get_channel()
    if not publish_group or channel is None:
        return False

    items = [charge_publish.audit_entry(entry) for entry in publishable]
    blocked = any(not item.ok for item in items)
    if blocked:
        report = charge_publish.format_audit_report(items, blocked=True)
        try:
            await asyncio.wait_for(
                chat_target.send_markdown(
                    channel, publish_group, "自动核算未通过，暂未发布充值需求：\n" + report
                ),
                timeout=common._REPLY_TIMEOUT,
            )
        except Exception:
            common._log_exception("publish_blocked_notice")
            return False
        logger.info("自动核算未通过，已阻断发布：账户=%s", account_ids)
        return False

    # 运营补齐政策后，台账空白的派生金额在发布前按公式回填
    backfill_failed: list[str] = []
    for item in items:
        if not item.backfill or not item.entry_id:
            continue
        try:
            excel_store.update_entry(item.entry_id, item.backfill)
        except Exception:
            common._log_exception("backfill_publish_amounts")
            backfill_failed.append(item.entry_id)
    if backfill_failed:
        return False

    groups = charge_publish.build_publish_groups(items)
    image_failed: list[str] = []
    try:
        for group in groups:
            await asyncio.wait_for(
                chat_target.send_markdown(channel, publish_group, group["text"]),
                timeout=common._REPLY_TIMEOUT,
            )
            for path in group.get("payment_images", []):
                if not Path(path).exists():
                    image_failed.append(path)
                    continue
                try:
                    await asyncio.wait_for(
                        channel.send_image(publish_group, path),
                        timeout=common._REPLY_TIMEOUT,
                    )
                except Exception:
                    common._log_exception("charge_publish_image")
                    image_failed.append(path)
        logger.info(
            "充值需求已自动发布到充值群 group_id=%s, %d 条, %d 单",
            publish_group, len(items), len(groups),
        )
    except asyncio.TimeoutError:
        common._log_exception("publish_timeout")
        return False
    except Exception:
        common._log_exception("charge_publish_send")
        return False

    entry_ids = [item.entry_id for item in items if item.entry_id]
    try:
        updated = excel_store.mark_status(entry_ids, charge_publish.STATUS_PUBLISHED)
        logger.info("自动核算通过，已标记发布状态 %d 条: %s", len(updated), "、".join(updated))
    except Exception:
        common._log_exception("mark_published_status")
        return False

    if image_failed:
        logger.warning("自动发布时 %d 张打款截图转发失败：%s", len(image_failed), "、".join(image_failed))
    return True


async def flush_pending_publish() -> bool:
    """处理待自动发布账户；成功的移出集合，阻断或失败的留待后台复查。"""
    if not _pending_publish_accounts:
        return False
    accounts = sorted(_pending_publish_accounts)
    ok = await publish_for_accounts(accounts)
    if ok:
        for account_id in accounts:
            _pending_publish_accounts.discard(account_id)
    return ok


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
        common._log_exception("learn_mapping_from_receipt")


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
        common._log_exception("mark_receipt_verified")


async def _send_notification(
    channel: Any,
    group_id: str,
    text: str,
    image_paths: list[str] | None = None,
) -> bool:
    """向外部群发送回执截图 + 通知文案；先发图再发文本，避免重试时文案重复。"""
    target = str(group_id or "").strip()
    if channel is None or not target or not text:
        return False
    try:
        for path in image_paths or []:
            if path and Path(path).exists():
                await asyncio.wait_for(
                    channel.send_image(target, path),
                    timeout=common._REPLY_TIMEOUT,
                )
        await asyncio.wait_for(
            channel.send_text(target, text),
            timeout=common._REPLY_TIMEOUT,
        )
        return True
    except Exception:
        common._log_exception("customer_notify_send")
        return False


async def _notify_customer_groups(
    matched: list[tuple[dict[str, Any], dict[str, Any]]],
    receipt_image_path: str = "",
) -> str:
    """回执核验通过后，按台账来源群分组发送充值完成通知；失败入队等待重试。"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for _record, entry in matched:
        group_id = str(entry.get("source_group_id") or "").strip()
        if not group_id:
            continue
        grouped.setdefault(group_id, []).append(entry)
    if not grouped:
        return ""
    channel = common.get_channel()
    has_image = bool(receipt_image_path and Path(receipt_image_path).exists())
    notes: list[str] = []
    for group_id, entries in grouped.items():
        text = customer_notify.format_customer_notice(entries, with_image=has_image)
        image_paths = [receipt_image_path] if has_image else []
        entry_ids = [str(entry.get("entry_id") or "") for entry in entries if entry.get("entry_id")]
        ok = await _send_notification(channel, group_id, text, image_paths)
        if ok:
            try:
                excel_store.mark_notified(entry_ids)
            except Exception:
                common._log_exception("mark_notified")
            notes.append(f"已通知外部群（{len(entries)} 条）")
            continue
        try:
            notify_store.enqueue(notify_store.make_task(group_id, text, image_paths, entry_ids))
            notes.append(f"通知外部群失败（{len(entries)} 条），已排队重试")
        except Exception:
            common._log_exception("enqueue_customer_notify")
            notes.append(f"通知外部群失败（{len(entries)} 条），请人工转发")
    return "；".join(notes)


async def _flush_pending_customer_notifications() -> int:
    """后台补发外部群通知队列，成功则写通知时间并移除任务。"""
    channel = common.get_channel()
    if channel is None:
        return 0
    sent = 0
    for task in notify_store.list_tasks():
        task_id = str(task.get("task_id") or "")
        group_id = str(task.get("group_id") or "").strip()
        text = str(task.get("text") or "")
        if not group_id or not text:
            notify_store.remove(task_id)
            continue
        ok = await _send_notification(channel, group_id, text, task.get("image_paths") or [])
        if not ok:
            notify_store.bump_attempt(task_id)
            continue
        try:
            excel_store.mark_notified(task.get("entry_ids") or [])
        except Exception:
            common._log_exception("mark_notified")
        notify_store.remove(task_id)
        sent += 1
    if sent:
        logger.info("外部群充值完成通知队列已补发 %d 条", sent)
    return sent


async def _handle_non_demand_images(
    msg: dict[str, Any],
    image_infos: list[dict[str, Any]],
) -> None:
    """没有充值需求文字但带了图片时的处理：识别是否为充值成功回执并解析字段。"""
    image_texts = await common._image_texts(msg, image_infos)
    if image_texts is None:
        return
    image_paths = list(getattr(image_texts, "paths", []) or [])
    from recharge import image_fields

    replies: list[str] = []
    for index, text in enumerate(image_texts):
        image_path = image_paths[index] if index < len(image_paths) else ""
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
                            f"｜应充值 {common._fmt_money(entry.get('recharge_amount_coin'))}"
                        )
                    notice_note = await _notify_customer_groups(matched, image_path)
                    if notice_note:
                        lines_ok.append(notice_note)
                    replies.append("\n".join(lines_ok))
                else:
                    lines_out = [
                        f"回执核验有差异（匹配 {len(matched)}/{len(records)} 条）："
                    ]
                    for record, entry in matched:
                        lines_out.append(
                            f"- 已匹配：账户 {record.get('account_id', '')}"
                            f"｜支出 {common._fmt_money(record.get('amount'))}"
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
    await common._reply_text(msg, "\n".join(dict.fromkeys(replies)))


async def _process_publish_group(msg: dict[str, Any]) -> None:
    """内部充值发布群：处理核算发布指令与回执截图核验。"""
    sender_id = msg["sender_id"]
    text = common._strip_mention(msg.get("content", ""))
    logger.info(
        "收到充值发布群消息 group_id=%s sender_id=%s msg_id=%s text=%s",
        msg["group_id"], sender_id, msg.get("msg_id", ""), text,
    )
    if msg.get("images"):
        await _handle_non_demand_images(msg, msg["images"])
        return
    if text and not recharge._is_user_mapped(sender_id):
        await recharge._try_register_name(msg, sender_id, text)
