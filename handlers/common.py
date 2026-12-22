# -*- coding: utf-8 -*-
"""消息处理公共层：通道状态、群回复与图片 OCR、台账后台补写。

通道实例由 main 在启动时经 set_channel() 注入，各处理器统一经
get_channel() 访问；回复/图片识别等横切能力集中在两个 async 帮助函数，
供 handlers 下各业务处理器以 common._reply_text(...) 形式调用。
"""
import asyncio
import logging
import re
import time
import traceback
from pathlib import Path
from typing import Any

import config
from core import im_channel
from ledger import excel_store, smartsheet_sync
from ocr import ocr_tencent

logger = logging.getLogger("recharge_bot")

_channel: im_channel.IMChannel | None = None


def get_channel() -> im_channel.IMChannel | None:
    return _channel


def set_channel(ch: im_channel.IMChannel | None) -> None:
    global _channel
    _channel = ch


def _log_exception(context: str) -> None:
    logger.error("%s 发生异常:\n%s", context, traceback.format_exc())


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


class ImageTexts(list):
    """OCR 文本列表，附带每张图片保存到本地的路径（与文本下标一一对应）。"""

    def __init__(self, texts: list[str], paths: list[str]) -> None:
        super().__init__(texts)
        self.paths = paths


async def _image_texts(
    msg: dict[str, Any],
    image_infos: list[dict[str, Any]],
) -> list[str] | None:
    """返回每张图片的 OCR 文本；任一张失败时已回复用户并返回 None。"""
    channel = _channel
    if channel is None:
        return None
    texts: list[str] = []
    paths: list[str] = []
    for info in image_infos:
        url = str(info.get("url") or "")
        saved_path = ""
        try:
            # OCR 是同步调用，必须丢进线程池执行，否则会冻结事件循环。
            buffer = await asyncio.wait_for(
                channel.download_image(url, info.get("aeskey")),
                timeout=_DOWNLOAD_TIMEOUT,
            )
            try:
                incoming_dir = Path(config.BASE_DIR) / "output" / "incoming"
                incoming_dir.mkdir(parents=True, exist_ok=True)
                target = incoming_dir / f"{time.strftime('%Y%m%d_%H%M%S')}_{len(texts)}_{time.time_ns() % 1000000}.png"
                target.write_bytes(buffer)
                saved_path = str(target)
            except Exception:
                saved_path = ""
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
        paths.append(saved_path)
    return ImageTexts(texts, paths)


def _fmt_money(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)
