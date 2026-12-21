# -*- coding: utf-8 -*-
"""本机企微客户端 UI 自动化通道（Transport 实现，GATEWAY_TRANSPORT=ui）。

工作方式（轻量、不注入、不依赖客户端版本）：
- 入站：后台线程定时截取企业微信主窗口（PrintWindow，最小化也能截）→ 本地 OCR →
  只看「当前打开的会话」，标题匹配到群注册表里的 chat_title 才解析他人消息 →
  通过 ChatTailTracker 只取新出现的尾部消息 → 归一化成统一消息结构 POST 给机器人回调。
- 出站：按群 chat_title 搜索切换会话 → 点输入框 → 剪贴板粘贴 → 回车。
  默认 WECOM_UI_ALLOW_INPUT=false 时只记日志（只读联调模式），不碰键鼠。

边界：
- UI 通道拿不到成员 userid，sender_id 用 OCR 识别到的群成员显示名；群注册表 allow_senders 需填显示名。
- @机器人 通过文本中的「@显示名」判断，显示名配在 WECOM_UI_BOT_NAMES；命中的 mention_ids 写入 RPA_BOT_ACCOUNT_ID。
- 不支持图片消息：群里发来的打款/回执截图目前不会被下载（download_image 抛 LookupError）。
- 需要专门的 Windows 桌面（机器人账号登录企微），轮询与发送共用这一份客户端。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import config
from channels import im_gateway, wxwork_ui
from ledger import group_registry

logger = logging.getLogger("recharge_bot.ui_transport")

_EMIT_TIMEOUT = 15.0
_DRY_RUN_LOG = Path(config.BASE_DIR) / "output" / "ui_dryrun.jsonl"


def _split_names(raw: str) -> list[str]:
    return [item.strip() for item in re.split(r"[,，、;；]", raw or "") if item.strip()]


class WxWorkUiTransport(im_gateway.Transport):
    """基于本机企业微信客户端截图 + OCR 的轻量底层通道。"""

    simulation_enabled = False

    def __init__(
        self,
        poll_interval: float | None = None,
        allow_input: bool | None = None,
        bot_names: Iterable[str] | None = None,
        watermark_keywords: Iterable[str] | None = None,
    ) -> None:
        self.poll_interval = max(1.0, float(
            config.WECOM_UI_POLL_INTERVAL if poll_interval is None else poll_interval
        ))
        self.allow_input = bool(
            config.WECOM_UI_ALLOW_INPUT if allow_input is None else allow_input
        )
        if bot_names is None:
            bot_names = _split_names(config.WECOM_UI_BOT_NAMES)
        self.bot_names = [str(name).strip() for name in bot_names if str(name).strip()]
        if watermark_keywords is None:
            watermark_keywords = _split_names(config.WECOM_UI_WATERMARK_KEYWORDS)
        self.watermark_keywords = [str(word) for word in watermark_keywords if str(word).strip()]

        self._gateway: im_gateway.ImGateway | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tracker = wxwork_ui.ChatTailTracker()
        self._seq = 0
        self._last_frame_key: tuple[int, int, str] | None = None
        self._warned_no_window = False

    # -- 生命周期 ---------------------------------------------------------

    async def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._loop = asyncio.get_running_loop()
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="wxwork-ui-poll", daemon=True)
        self._thread.start()
        target = "已开启（会抢占键鼠焦点）" if self.allow_input else "只读（不发送，仅记录待发）"
        logger.info(
            "UI 通道轮询已启动 interval=%.1fs 输入模式=%s 登记的群标题=%s",
            self.poll_interval, target,
            [title for _gid, title in group_registry.chat_title_candidates()],
        )

    async def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            await asyncio.to_thread(thread.join, 5.0)
        logger.info("UI 通道轮询已停止")

    # -- 入站轮询 ---------------------------------------------------------

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception:
                logger.error("UI 通道轮询异常", exc_info=True)
            self._stop.wait(self.poll_interval)

    def _poll_once(self) -> None:
        win = wxwork_ui.find_main_window()
        if win is None:
            if not self._warned_no_window:
                logger.warning("未找到企业微信主窗口，UI 通道暂不读取（等待客户端启动）")
                self._warned_no_window = True
            return
        self._warned_no_window = False

        layout = wxwork_ui.UiLayout.infer(win.width, win.height)
        image = wxwork_ui.capture_window(win)
        cropped = image.crop(layout.roi())
        digest = hashlib.md5(cropped.tobytes()).hexdigest()
        frame_key = (layout.width, layout.height, digest)
        if frame_key == self._last_frame_key:
            return  # 画面没变化，不重复 OCR
        self._last_frame_key = frame_key

        raw_lines = wxwork_ui.ocr_image(cropped, layout.chat_left, 0)
        lines = wxwork_ui.filter_noise(raw_lines, self.watermark_keywords)
        title = wxwork_ui.detect_chat_title(lines, layout)
        match = wxwork_ui.match_chat_title(title, group_registry.chat_title_candidates())
        if match is None:
            logger.debug("UI 通道：当前会话 [%s] 不在登记群 chat_title 中，跳过", title)
            return
        group_id, chat_title = match
        group = group_registry.get_group(group_id)
        if group is None:
            return
        messages = wxwork_ui.parse_chat_area(lines, layout)
        fresh = self._tracker.update(group_id, messages)
        if not fresh:
            return
        for message in fresh:
            self._seq += 1
            msg_id = f"ui-{group_id}-{self._seq}"
            unified = wxwork_ui.build_unified_message(
                group, message.sender, message.text, msg_id, bot_names=self.bot_names
            )
            delivered = self._emit(unified)
            logger.info(
                "UI 通道入站 group=%s(%s) sender=[%s] msg_id=%s 投递=%s 内容=%s",
                group_id, chat_title, message.sender, msg_id, delivered,
                message.text.replace("\n", " / ")[:160],
            )

    def _emit(self, message: dict[str, Any]) -> bool:
        gateway = self._gateway
        loop = self._loop
        if gateway is None or loop is None:
            logger.error("UI 通道尚未绑定网关或事件循环，消息丢弃 msg_id=%s", message.get("msg_id"))
            return False
        future = asyncio.run_coroutine_threadsafe(gateway.emit_inbound(message), loop)
        try:
            return bool(future.result(timeout=_EMIT_TIMEOUT))
        except Exception:
            logger.error("UI 通道投递机器人回调失败 msg_id=%s", message.get("msg_id"), exc_info=True)
            return False

    # -- 出站 -------------------------------------------------------------

    @staticmethod
    def _chat_title(group_id: str) -> str:
        group = group_registry.get_group(group_id)
        if group is None:
            raise ValueError(f"群 {group_id} 未在群注册表登记或已停用")
        title = str(group.get("chat_title") or "").strip()
        if not title:
            raise ValueError(f"群 {group_id} 未配置 chat_title（企微客户端里的会话标题）")
        return title

    def _record_dry_run(self, action: str, group_id: str, chat_title: str, content: str) -> None:
        entry = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "action": action,
            "group_id": group_id,
            "chat_title": chat_title,
            "content": content,
        }
        try:
            _DRY_RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
            with _DRY_RUN_LOG.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            logger.warning("写 UI 只读发送记录失败: %s", _DRY_RUN_LOG, exc_info=True)

    async def send_text(
        self, group_id: str, content: str, mention_ids: list[str] | None = None
    ) -> None:
        target = str(group_id or "").strip()
        text = str(content or "")
        if not target or not text:
            raise ValueError("发送文本需要 group_id 与 content")
        chat_title = self._chat_title(target)
        if not self.allow_input:
            # 只读联调：不切会话、不动键鼠，只记录本应发送的内容
            self._record_dry_run("send_text", target, chat_title, text)
            logger.info(
                "[UI 通道只读] 未执行真实发送（WECOM_UI_ALLOW_INPUT=false）-> 群=%s(%s) 内容=%s",
                target, chat_title, text.replace("\n", " / ")[:160],
            )
            return

        win = await asyncio.to_thread(wxwork_ui.find_main_window)
        if win is None:
            raise RuntimeError("未找到企业微信主窗口，无法发送文本")
        ok = await asyncio.to_thread(wxwork_ui.send_text_now, win, chat_title, text)
        if not ok:
            raise RuntimeError(f"UI 通道发送失败：未能切换到会话 {chat_title!r}")
        logger.info("[UI 通道发送] group=%s(%s) 内容=%s", target, chat_title, text.replace("\n", " / ")[:160])

    async def send_image(self, group_id: str, image_bytes: bytes, filename: str) -> None:
        raise NotImplementedError("UI 通道暂未实现发送图片（当前业务只发文本回复）")

    async def download_image(self, url: str, aeskey: str | None = None) -> bytes:
        raise LookupError("UI 通道暂未实现图片下载：群内图片消息没有可下载 URL")
