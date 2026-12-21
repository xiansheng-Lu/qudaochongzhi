# -*- coding: utf-8 -*-
"""内部充值发布群处理器：核算发布指令与回执截图核验。

对 common 的横切能力一律经 common._reply_text(...) 等属性访问调用；
姓名登记相关能力复用 handlers.recharge 中的实现，不做本地绑定。
"""
import asyncio
import logging
from typing import Any

from handlers import common, recharge
from ledger import excel_store, receipt_verify
from recharge import charge_publish, chat_target

logger = logging.getLogger("recharge_bot")


async def _run_charge_publish(
    msg: dict[str, Any],
    command: charge_publish.PublishCommand,
) -> None:
    """核算指定账户的台账行：通过则主动发布结构化需求到充值发布群并标记状态，否则阻断。"""
    entries, missing = charge_publish.locate_entries(command.account_ids)
    if not entries:
        await common._reply_text(msg, "未在台账找到这些账户ID：" + "、".join(command.account_ids))
        return

    publishable, skipped = charge_publish.filter_publishable(entries, republish=command.republish)
    if not publishable:
        await common._reply_text(msg, charge_publish.format_skip_notice(skipped))
        logger.info("全部单据已被状态拦截，未发布：账户=%s", command.account_ids)
        return

    items = [charge_publish.audit_entry(entry) for entry in publishable]
    blocked = any(not item.ok for item in items)
    report = charge_publish.format_audit_report(items, missing, blocked=blocked, skipped=skipped)
    await common._reply_text(msg, report)
    if blocked:
        logger.info("核算未通过，已阻断发布：账户=%s", command.account_ids)
        return

    publish_group = chat_target.get_publish_group_id()
    if not publish_group:
        await common._reply_text(
            msg, "核算通过，但未配置充值发布群（群注册表 publish_order 群或 RPA_PUBLISH_GROUP_ID），已阻断发布。"
        )
        return

    entry_ids = [item.entry_id for item in items if item.entry_id]
    updated = excel_store.mark_status(entry_ids, charge_publish.STATUS_PUBLISHED)
    logger.info("核算通过，已标记发布状态 %d 条: %s", len(updated), "、".join(updated))

    content = charge_publish.format_publish_message(items)
    try:
        await asyncio.wait_for(
            chat_target.send_markdown(common.get_channel(), publish_group, content),
            timeout=common._REPLY_TIMEOUT,
        )
        logger.info("充值需求已发布到充值群 group_id=%s, %d 条", publish_group, len(items))
    except asyncio.TimeoutError:
        await common._reply_text(msg, "核算通过，但发布到充值群超时，请检查通道后重试。")
    except Exception:
        common._log_exception("charge_publish_send")
        await common._reply_text(msg, "核算通过，但发布到充值群失败，请联系管理员查看日志。")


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


async def _handle_non_demand_images(
    msg: dict[str, Any],
    image_infos: list[dict[str, Any]],
) -> None:
    """没有充值需求文字但带了图片时的处理：识别是否为充值成功回执并解析字段。"""
    image_texts = await common._image_texts(msg, image_infos)
    if image_texts is None:
        return
    from recharge import image_fields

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
                            f"｜应充值 {common._fmt_money(entry.get('recharge_amount_coin'))}"
                        )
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
    command = charge_publish.parse_publish_command(text)
    if command is not None:
        await _run_charge_publish(msg, command)
        return
    if msg.get("images"):
        await _handle_non_demand_images(msg, msg["images"])
        return
    if text and not recharge._is_user_mapped(sender_id):
        await recharge._try_register_name(msg, sender_id, text)
