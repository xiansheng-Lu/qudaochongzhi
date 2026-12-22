# -*- coding: utf-8 -*-
"""自建 IM 网关：机器人 ↔ 企微 PC Hook 之间的中间层。

机器人侧（对应 rpa_adapter.py 的 RPA_BASE_URL）：
  POST /send_text      {"group_id", "content", "mention_ids"}
  POST /send_image     {"group_id", "image_base64", "filename"}
  POST /download_image {"url", "aeskey"} -> 图片字节
  请求头 X-RPA-Token 必须等于 RPA_TOKEN。

底层通讯侧（Transport，当前实现为 WxWorkHookTransport / Wecome PC Hook）：
  - 出站：send_text / send_image / download_image 交给 Transport 实现；
  - 入站：Transport 收到群消息后调用 ImGateway.emit_inbound(统一消息结构)，
    POST 到机器人回调地址（RPA_CALLBACK_HOST:PORT + RPA_CALLBACK_PATH，同样带 X-RPA-Token）。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import urllib.request
from typing import Any

import config
from channels import http_kit

logger = logging.getLogger("recharge_bot.im_gateway")

_MAX_BODY_BYTES = 5 * 1024 * 1024
_READ_TIMEOUT = 10
_SEND_TIMEOUT = 15
_DOWNLOAD_TIMEOUT = 30
_CALLBACK_TIMEOUT = 15


class Transport:
    """底层通讯适配接口：PC Hook 等真实接入实现这组方法。"""

    def bind_gateway(self, gateway: "ImGateway") -> None:
        """网关启动时注入自身引用；需要主动上报入站消息的 Transport 保存它并调 emit_inbound。"""
        self._gateway = gateway

    async def start(self) -> None:
        """启动 Transport 自带的后台任务（如 Hook 回调监听）；不需要的可不覆盖。"""
        return None

    async def stop(self) -> None:
        """停止 Transport 的后台任务并释放资源；不需要的可不覆盖。"""
        return None

    async def send_text(
        self, group_id: str, content: str, mention_ids: list[str] | None = None
    ) -> None:
        raise NotImplementedError

    async def send_image(self, group_id: str, image_bytes: bytes, filename: str) -> None:
        raise NotImplementedError

    async def download_image(self, url: str, aeskey: str | None = None) -> bytes:
        raise NotImplementedError


class ImGateway:
    """网关 HTTP 服务：对上给机器人提供收发接口，对下走 Transport。"""

    def __init__(
        self,
        host: str,
        port: int,
        token: str,
        bot_callback_url: str,
        transport: Transport,
        callback_timeout: int = _CALLBACK_TIMEOUT,
    ) -> None:
        self.host = str(host)
        self.port = int(port)
        self.token = str(token or "")
        self.bot_callback_url = str(bot_callback_url or "")
        self.transport = transport
        self.callback_timeout = int(callback_timeout)
        self._server: asyncio.AbstractServer | None = None

    @property
    def address(self) -> tuple[str, int]:
        if self._server and self._server.sockets:
            sockname = self._server.sockets[0].getsockname()
            return str(sockname[0]), int(sockname[1])
        return self.host, self.port

    async def start(self) -> None:
        if self._server is not None:
            return
        self.transport.bind_gateway(self)
        self._server = await asyncio.start_server(
            self._handle_connection, self.host, self.port
        )
        await self.transport.start()
        host, port = self.address
        logger.info(
            "IM 网关已启动 http://%s:%d -> 机器人回调 %s（底层通道 %s）",
            host, port, self.bot_callback_url, type(self.transport).__name__,
        )

    async def stop(self) -> None:
        if self._server is None:
            return
        try:
            await self.transport.stop()
        finally:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            logger.info("IM 网关已停止")

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await self._serve_request(reader, writer)
        except (asyncio.TimeoutError, ConnectionError):
            pass
        except Exception:
            logger.error("IM 网关请求处理异常", exc_info=True)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _serve_request(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            method, path, headers, body = await http_kit.read_http_request(
                reader, timeout=_READ_TIMEOUT, max_body=_MAX_BODY_BYTES
            )
        except http_kit.HttpRequestError as exc:
            await http_kit.write_json_response(writer, exc.status, {"ok": False, "error": str(exc)})
            return
        if headers.get("x-rpa-token", "") != self.token:
            await http_kit.write_json_response(writer, 401, {"ok": False, "error": "invalid token"})
            return
        try:
            await self._route(method, path, body, writer)
        except ValueError as exc:
            await http_kit.write_json_response(writer, 400, {"ok": False, "error": str(exc)})
        except LookupError as exc:
            await http_kit.write_json_response(writer, 404, {"ok": False, "error": str(exc)})
        except Exception as exc:
            logger.error("IM 网关处理 %s 失败", path, exc_info=True)
            await http_kit.write_json_response(writer, 502, {"ok": False, "error": str(exc)})

    async def _route(
        self,
        method: str,
        path: str,
        body: bytes,
        writer: asyncio.StreamWriter,
    ) -> None:
        if path in {"/send_text", "/send_image", "/download_image"}:
            if method != "POST":
                await http_kit.write_json_response(writer, 405, {"ok": False, "error": "method not allowed"})
                return
            payload = self._json_object(body)
            if path == "/send_text":
                await self._handle_send_text(payload, writer)
            elif path == "/send_image":
                await self._handle_send_image(payload, writer)
            else:
                await self._handle_download_image(payload, writer)
            return

        await http_kit.write_json_response(writer, 404, {"ok": False, "error": "not found"})

    @staticmethod
    def _json_object(body: bytes) -> dict[str, Any]:
        parsed = http_kit.parse_json_body(body)
        if not isinstance(parsed, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return parsed

    async def _handle_send_text(
        self, payload: dict[str, Any], writer: asyncio.StreamWriter
    ) -> None:
        group_id = str(payload.get("group_id") or "").strip()
        content = str(payload.get("content") or "")
        mention_ids = payload.get("mention_ids") or []
        if not group_id or not content:
            raise ValueError("发送文本需要 group_id 与 content")
        await self.transport.send_text(group_id, content, mention_ids)
        await http_kit.write_json_response(writer, 200, {"ok": True})

    async def _handle_send_image(
        self, payload: dict[str, Any], writer: asyncio.StreamWriter
    ) -> None:
        group_id = str(payload.get("group_id") or "").strip()
        encoded = str(payload.get("image_base64") or "")
        filename = str(payload.get("filename") or "image.png")
        if not group_id or not encoded:
            raise ValueError("发送图片需要 group_id 与 image_base64")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("image_base64 不是合法 base64")
        await self.transport.send_image(group_id, data, filename)
        await http_kit.write_json_response(writer, 200, {"ok": True})

    async def _handle_download_image(
        self, payload: dict[str, Any], writer: asyncio.StreamWriter
    ) -> None:
        url = str(payload.get("url") or "").strip()
        aeskey = payload.get("aeskey")
        if not url:
            raise ValueError("下载图片需要 url")
        data = await asyncio.wait_for(
            self.transport.download_image(url, None if aeskey is None else str(aeskey)),
            timeout=_DOWNLOAD_TIMEOUT,
        )
        await http_kit.write_http_response(writer, 200, data, "application/octet-stream")

    async def emit_inbound(self, message: dict[str, Any]) -> bool:
        """把归一化的群消息转发到机器人本地回调地址；返回是否投递成功。"""

        def _post() -> int:
            data = http_kit.json_bytes(message)
            request = urllib.request.Request(
                self.bot_callback_url,
                data=data,
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "X-RPA-Token": self.token,
                },
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=self.callback_timeout) as response:
                return int(response.status)

        try:
            status = await asyncio.to_thread(_post)
            return 200 <= status < 300
        except Exception as exc:
            logger.error(
                "网关转发群消息到机器人失败 url=%s msg_id=%s err=%s",
                self.bot_callback_url, message.get("msg_id", ""), exc,
            )
            return False


def build_transport() -> Transport:
    """构建底层通道：Wecome PC Hook。"""
    from channels.wxwork_hook_transport import WxWorkHookTransport

    return WxWorkHookTransport()


def build_gateway(
    transport: Transport | None = None,
    host: str | None = None,
    port: int | None = None,
) -> ImGateway:
    """按当前配置构建网关；未传 transport 时使用 PC Hook 底层通道。"""
    if not config.RPA_TOKEN:
        raise RuntimeError("缺少 RPA_TOKEN，网关无法鉴权，请先在 .env 配置")
    callback_url = (
        f"http://{config.RPA_CALLBACK_HOST}:{config.RPA_CALLBACK_PORT}"
        f"{config.RPA_CALLBACK_PATH}"
    )
    if transport is None:
        transport = build_transport()
    return ImGateway(
        host=config.GATEWAY_HOST if host is None else host,
        port=config.GATEWAY_PORT if port is None else int(port),
        token=config.RPA_TOKEN,
        bot_callback_url=callback_url,
        transport=transport,
    )


async def _run_standalone() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    gateway = build_gateway()
    await gateway.start()
    host, port = gateway.address
    print(
        f"网关已启动: http://{host}:{port}"
        f"（底层通道 {type(gateway.transport).__name__}，机器人回调 {gateway.bot_callback_url}）"
    )
    print("Ctrl+C 停止")
    try:
        await asyncio.Event().wait()
    finally:
        await gateway.stop()


if __name__ == "__main__":
    try:
        asyncio.run(_run_standalone())
    except KeyboardInterrupt:
        pass
