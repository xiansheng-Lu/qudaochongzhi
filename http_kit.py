# -*- coding: utf-8 -*-
"""本地 HTTP 服务公用小工具：解析请求、写响应（仅用标准库 asyncio 流）。

供 rpa_adapter（机器人本地回调）与 im_gateway（自建网关）共用。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

_REASONS = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    500: "Internal Server Error",
    502: "Bad Gateway",
}


class HttpRequestError(Exception):
    """请求本身不合法（可直接按 status 回错误响应）。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


async def read_http_request(
    reader: asyncio.StreamReader,
    timeout: float = 10.0,
    max_body: int = 5 * 1024 * 1024,
) -> tuple[str, str, dict[str, str], bytes]:
    """读取一个 HTTP 请求，返回 (method, path, headers, body)；path 不含查询串。"""
    try:
        header_block = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"), timeout=timeout
        )
    except asyncio.LimitOverrunError:
        raise HttpRequestError(413, "header too large")
    except asyncio.IncompleteReadError:
        raise HttpRequestError(400, "incomplete request")
    lines = header_block.decode("utf-8", errors="replace").split("\r\n")
    parts = (lines[0] if lines else "").split(" ")
    method = parts[0].upper() if parts else ""
    target = parts[1] if len(parts) > 1 else ""
    path = target.split("?", 1)[0]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    try:
        length = int(headers.get("content-length", "0") or 0)
    except ValueError:
        raise HttpRequestError(400, "invalid content-length")
    if length < 0:
        raise HttpRequestError(400, "invalid content-length")
    if length > max_body:
        raise HttpRequestError(413, "body too large")
    body = b""
    if length:
        body = await asyncio.wait_for(reader.readexactly(length), timeout=timeout)
    return method, path, headers, body


def json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def parse_json_body(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8")) if body else {}
    except (ValueError, UnicodeDecodeError):
        raise ValueError("invalid json")


async def write_http_response(
    writer: asyncio.StreamWriter,
    status: int,
    body: bytes = b"",
    content_type: str = "application/json; charset=utf-8",
) -> None:
    head = (
        f"HTTP/1.1 {status} {_REASONS.get(status, 'OK')}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("utf-8")
    writer.write(head + body)
    await writer.drain()


async def write_json_response(
    writer: asyncio.StreamWriter, status: int, payload: Any
) -> None:
    await write_http_response(writer, status, json_bytes(payload))
