# -*- coding: utf-8 -*-
"""自研 IM 渠道的 RPA / 协议服务适配实现（channel=wecom-rpa）。

对端（FlowBot / WorkTool / 协议服务或转发网关）需要提供两组 HTTP 能力：

1. 入站：把外部群 / 内部群消息 POST 到本进程的本地回调地址
   http://{RPA_CALLBACK_HOST}:{RPA_CALLBACK_PORT}{RPA_CALLBACK_PATH}
   请求头携带 X-RPA-Token；请求体为 JSON（统一结构或带别名的原始字段）。
2. 出站：本进程调用 RPA 服务接口（请求头同样携带 X-RPA-Token）
   - POST {RPA_BASE_URL}/send_text       JSON: {"group_id", "content", "mention_ids"}
   - POST {RPA_BASE_URL}/send_image      JSON: {"group_id", "image_base64", "filename"}
   - POST {RPA_BASE_URL}/download_image  JSON: {"url", "aeskey"} -> 图片字节或 {"base64": "..."}

回调接口只监听本机回环地址（默认 127.0.0.1），不是企微官方 Webhook。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import urllib.request
from pathlib import Path
from typing import Any

import config
from channels import http_kit
from core import im_channel

logger = logging.getLogger("recharge_bot.rpa_adapter")

_MAX_BODY_BYTES = 5 * 1024 * 1024
_HTTP_TIMEOUT = 15
_DOWNLOAD_TIMEOUT = 30
_READ_TIMEOUT = 10


def _text(value: Any) -> str:
    if value in (None, ""):
        return ""
    return str(value).strip()


def _pick(body: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in body and body[key] not in (None, ""):
            return body[key]
    return None


def _sender_id(body: dict[str, Any]) -> str:
    value = _pick(body, "sender_id", "senderId", "userid", "from_user", "external_userid")
    if value is None:
        source = body.get("from")
        if isinstance(source, dict):
            value = source.get("userid") or source.get("id") or source.get("user_id")
        else:
            value = source
    return _text(value)


def _mention_ids(body: dict[str, Any]) -> list[str]:
    value = _pick(body, "mention_ids", "mentionIds", "at_list", "mentioned_ids", "at_users")
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        found = (item.get("userid") or item.get("id")) if isinstance(item, dict) else item
        text = _text(found)
        if text:
            result.append(text)
    return result


def _image_list(body: dict[str, Any]) -> list[dict[str, str]]:
    value = _pick(body, "images", "image_infos", "imageInfos", "image", "media")
    if value is None:
        return []
    raw = value if isinstance(value, list) else [value]
    images: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            if item.strip():
                images.append({"url": item.strip(), "aeskey": ""})
            continue
        if not isinstance(item, dict):
            continue
        url = _text(_pick(item, "url", "file_url", "image_url", "download_url"))
        aeskey = _text(_pick(item, "aeskey", "aes_key", "file_aeskey"))
        if url:
            images.append({"url": url, "aeskey": aeskey})
    return images


def _content(body: dict[str, Any]) -> str:
    value = _pick(body, "content", "text", "body")
    if isinstance(value, dict):
        value = value.get("content") or value.get("text") or ""
    return "" if value is None else str(value)


def normalize_event(payload: dict[str, Any]) -> dict[str, Any]:
    """把 RPA 转发来的原始事件转成统一消息结构。"""
    body = payload if isinstance(payload, dict) else {}
    nested = body.get("data")
    if isinstance(nested, dict):
        merged = dict(nested)
        for key, value in body.items():
            if key != "data" and key not in merged:
                merged[key] = value
        body = merged
    raw = {
        "channel": im_channel.CHANNEL_WECOM_RPA,
        "group_id": _pick(body, "group_id", "groupId", "chat_id", "chatId", "room_id", "roomid", "chatid"),
        "group_type": _pick(body, "group_type", "groupType", "chat_type", "chattype"),
        "sender_id": _sender_id(body),
        "sender_name": _pick(body, "sender_name", "senderName", "from_name", "nickname"),
        "mention_ids": _mention_ids(body),
        "msg_id": _pick(body, "msg_id", "msgId", "message_id", "msgid", "id"),
        "content": _content(body),
        "images": _image_list(body),
        "timestamp": _pick(body, "timestamp", "time", "create_time"),
    }
    return im_channel.normalize_message(raw)


def _post_json(
    url: str,
    payload: dict[str, Any],
    token: str,
    timeout: int = _HTTP_TIMEOUT,
) -> tuple[bytes, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-RPA-Token": token,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
        content_type = response.headers.get("Content-Type", "")
    return body, content_type


def _raise_if_failed(body: bytes, action: str) -> None:
    text = body.decode("utf-8", errors="replace").strip()
    if not text.startswith("{"):
        return
    try:
        parsed = json.loads(text)
    except ValueError:
        return
    if not isinstance(parsed, dict):
        return
    ok = parsed.get("ok")
    errcode = parsed.get("errcode", parsed.get("code", 0))
    if errcode in (None, 0, "0", "") and ok is not False:
        return
    message = parsed.get("errmsg") or parsed.get("message") or parsed.get("msg") or text
    raise RuntimeError(f"RPA 接口 {action} 失败: errcode={errcode} {message}")


def _decode_download(body: bytes, content_type: str) -> bytes:
    text = body.decode("utf-8", errors="replace").strip()
    is_json = content_type.lower().startswith("application/json") or text.startswith("{")
    if is_json:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            _raise_if_failed(body, "download_image")
            encoded = (
                parsed.get("image_base64") or parsed.get("base64") or parsed.get("data")
            )
            if isinstance(encoded, str) and encoded.strip():
                return base64.b64decode(encoded)
            raise RuntimeError(f"RPA 接口 download_image 未返回图片数据: {text[:200]}")
    if not body:
        raise RuntimeError("RPA 接口 download_image 返回空内容")
    return body


class WecomRpaChannel(im_channel.IMChannel):
    """自研 IM 渠道实现：本地 HTTP 回调收消息，RPA HTTP 接口发消息/下载图片。"""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        callback_host: str | None = None,
        callback_port: int | None = None,
        callback_path: str | None = None,
    ) -> None:
        self.base_url = str(
            config.RPA_BASE_URL if base_url is None else base_url
        ).rstrip("/")
        self.token = str(config.RPA_TOKEN if token is None else token)
        self.callback_host = str(
            config.RPA_CALLBACK_HOST if callback_host is None else callback_host
        )
        self.callback_port = int(
            config.RPA_CALLBACK_PORT if callback_port is None else callback_port
        )
        self.callback_path = self._normalize_path(
            config.RPA_CALLBACK_PATH if callback_path is None else callback_path
        )
        self._handler: im_channel.MessageHandler | None = None
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _normalize_path(value: Any) -> str:
        text = str(value or "/rpa/events").strip() or "/rpa/events"
        if not text.startswith("/"):
            text = "/" + text
        return text

    async def on_message(self, handler: im_channel.MessageHandler) -> None:
        self._handler = handler

    @property
    def callback_address(self) -> tuple[str, int]:
        if self._server and self._server.sockets:
            sockname = self._server.sockets[0].getsockname()
            return str(sockname[0]), int(sockname[1])
        return self.callback_host, self.callback_port

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_connection, self.callback_host, self.callback_port
        )
        host, port = self.callback_address
        logger.info("RPA 本地回调服务已启动 http://%s:%d%s", host, port, self.callback_path)

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        await self._server.wait_closed()
        self._server = None
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        logger.info("RPA 本地回调服务已停止")

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await self._serve_request(reader, writer)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            pass
        except Exception:
            logger.error("RPA 回调处理异常", exc_info=True)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _serve_request(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        async def _error(status: int, error: str) -> None:
            await http_kit.write_json_response(writer, status, {"ok": False, "error": error})

        try:
            method, path, headers, body = await http_kit.read_http_request(
                reader, timeout=_READ_TIMEOUT, max_body=_MAX_BODY_BYTES
            )
        except http_kit.HttpRequestError as exc:
            await _error(exc.status, str(exc))
            return
        if method != "POST":
            await _error(405, "method not allowed")
            return
        if path != self.callback_path:
            await _error(404, "not found")
            return
        if headers.get("x-rpa-token", "") != self.token:
            await _error(401, "invalid token")
            return
        if not body:
            await _error(400, "empty body")
            return
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            await _error(400, "invalid json")
            return
        message = normalize_event(payload)
        if not message["group_id"]:
            await _error(400, "missing group_id")
            return
        self._dispatch(message)
        await http_kit.write_json_response(
            writer, 200, {"ok": True, "msg_id": message["msg_id"]}
        )

    def _dispatch(self, message: dict[str, Any]) -> None:
        handler = self._handler
        if handler is None:
            logger.warning("未注册消息处理函数，事件已丢弃 msg_id=%s", message.get("msg_id"))
            return

        async def runner() -> None:
            try:
                await handler(message)
            except Exception:
                logger.error("消息处理函数异常 msg_id=%s", message.get("msg_id"), exc_info=True)

        task = asyncio.create_task(runner())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send_text(
        self, group_id: str, text: str, mention_ids: list[str] | None = None
    ) -> None:
        payload = {
            "group_id": str(group_id or "").strip(),
            "content": str(text or ""),
            "mention_ids": [str(item) for item in (mention_ids or [])],
        }
        if not payload["group_id"] or not payload["content"]:
            raise ValueError("发送文本需要 group_id 与 content")
        body, _content_type = await asyncio.to_thread(
            _post_json, f"{self.base_url}/send_text", payload, self.token, _HTTP_TIMEOUT
        )
        _raise_if_failed(body, "send_text")

    async def send_image(self, group_id: str, image_path: str) -> None:
        target = str(group_id or "").strip()
        if not target:
            raise ValueError("发送图片需要 group_id")
        path = Path(image_path)
        data = await asyncio.to_thread(path.read_bytes)
        payload = {
            "group_id": target,
            "image_base64": base64.b64encode(data).decode("ascii"),
            "filename": path.name,
        }
        body, _content_type = await asyncio.to_thread(
            _post_json, f"{self.base_url}/send_image", payload, self.token, _HTTP_TIMEOUT
        )
        _raise_if_failed(body, "send_image")

    async def download_image(self, url: str, aeskey: str | None = None) -> bytes:
        target = str(url or "").strip()
        if not target:
            raise ValueError("下载图片需要 url")
        body, content_type = await asyncio.to_thread(
            _post_json,
            f"{self.base_url}/download_image",
            {"url": target, "aeskey": str(aeskey or "")},
            self.token,
            _DOWNLOAD_TIMEOUT,
        )
        return _decode_download(body, content_type)


def build_channel() -> WecomRpaChannel:
    """按当前配置构建 RPA 渠道实例。"""
    return WecomRpaChannel()
