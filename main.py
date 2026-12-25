# -*- coding: utf-8 -*-
"""渠道充值台账机器人 — 自研 IM 通道驱动（外部需求群 + 内部充值发布群）。

由 im_channel / rpa_adapter 接收已登记群的消息并归一化，本文件只做消息路由与业务处理：
1. 外部充值需求群：识别充值需求文字，解析打款截图，写入 Excel 台账（唯一正本）并累计客户映射，增量推送在线智能表格；
2. 登记成功后自动核算台账并把结构化充值单发送到内部充值发布群，运营无需发指令；
3. 内部充值发布群：识别回执截图并核验台账记录，通过后累计客户映射、标记已复核并通知外部群。

业务处理实现位于 handlers/ 包：common（通道状态与横切能力）、recharge（外部需求群）、
publish（内部发布群）；本文件保留入口装配：日志、单实例锁、消息去重、路由与后台维护。
"""
import asyncio
import logging
import os
import sys
import time
from collections import OrderedDict
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import config
from channels import rpa_adapter
from core import im_channel
from handlers import common, publish, recharge
from ledger import excel_store, group_registry, notify_store, smartsheet_sync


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


_PROCESS_TIMEOUT = 120


async def _route_message(msg: dict[str, Any], group: dict[str, Any]) -> None:
    purpose = group["purpose"]
    if purpose == group_registry.PURPOSE_RECHARGE_REQUEST:
        await recharge._process_recharge_group(msg)
    elif purpose == group_registry.PURPOSE_PUBLISH_ORDER:
        await publish._process_publish_group(msg)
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
        await common._reply_text(msg, "你尚未登记为本群授权的充值对接人，本次未执行，请联系管理员登记或转人工处理。")
        return
    try:
        # 单条消息处理总超时兜底：任何未知卡死点也不会让消息无限挂起
        await asyncio.wait_for(_route_message(msg, group), timeout=_PROCESS_TIMEOUT)
    except asyncio.TimeoutError:
        logger.error("单条消息处理超过 %ds 已放弃 msg_id=%s", _PROCESS_TIMEOUT, msg_id)
        await common._reply_text(msg, "处理超时，请重新发送该充值需求。")
    except Exception:
        common._log_exception("handle_im_message")


def _safe(handler):
    async def wrapper(msg: dict[str, Any]) -> None:
        try:
            await handler(msg)
        except Exception:
            common._log_exception(handler.__name__)
    return wrapper


# 后台维护任务：Excel 待写队列补写、在线台账补推。没有 SDK 长连接，本地回调服务常驻即可。
_MAINTENANCE_INTERVAL = 30


async def _maintenance_loop() -> None:
    while True:
        await asyncio.sleep(_MAINTENANCE_INTERVAL)
        try:
            if excel_store.has_pending():
                flushed = await asyncio.to_thread(common._flush_pending_ledger)
                if flushed:
                    publish.mark_pending_publish(
                        entry.get("account_id") for entry in flushed if entry.get("account_id")
                    )
                    if smartsheet_sync.is_enabled():
                        common._smartsheet_dirty = True
            if common._smartsheet_dirty:
                await asyncio.to_thread(common._sync_smartsheet_pending)
            if publish.has_pending_publish():
                await publish.flush_pending_publish()
            if notify_store.has_pending():
                await publish._flush_pending_customer_notifications()
        except Exception:
            common._log_exception("maintenance_loop")


async def _run_bot_once() -> None:
    channel = rpa_adapter.build_channel()
    common.set_channel(channel)
    await channel.on_message(_safe(handle_im_message))
    await channel.start()
    logger.info("自研 IM 通道已启动（RPA 接口 %s），等待群消息...", config.RPA_BASE_URL)
    try:
        await asyncio.Event().wait()
    finally:
        await channel.stop()
        common.set_channel(None)


async def main() -> None:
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
        common._log_exception("ensure_ledger_workbook")
        logger.warning("Excel 台账初始化检查失败（可能被打开占用），写入时会继续重试: %s", config.LEDGER_XLSX_PATH)
    logger.info("台账就绪 xlsx=%s", config.LEDGER_XLSX_PATH)
    if excel_store.has_pending():
        logger.info("存在待写台账队列，后台任务每 30 秒自动补写")
    if smartsheet_sync.is_enabled():
        common._smartsheet_dirty = True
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
