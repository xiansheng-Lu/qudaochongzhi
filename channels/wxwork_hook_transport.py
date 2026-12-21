# -*- coding: utf-8 -*-
"""企微 PC Hook 通道（Transport 实现，GATEWAY_TRANSPORT=hook）。

对端为 Wecome-Work-Hook（企微助手，适配企微 5.0.3.6005）在本机开的 HTTP 服务：
- 入站：Wecome 把收到的消息 POST 到本通道监听的 /hook/events；这里把回调字段归一化
  成项目统一消息结构后交给网关 emit_inbound。
- 出站：调用 Wecome 的 POST /api/message/text（请求体带实例 port 与 "R:群ID"）。

已确认的回调口径（2026-12-18 试用抓包，见 output/hook_samples/）：
- type=100 是消息；type="api_call" 是接口调用日志推送（每次调工具接口都会推），必须忽略；
- 群会话：user_id 形如 "R:98139866799437"，去掉 "R:" 前缀即群 ID；发送接口也要带 "R:"；
- 文本：msg_type=2，content 为文本；sender 是发送者 userid；msg_id 是字符串；
- is_self_msg=1 表示本账号（机器人号）自己发出的消息（含接口发出的消息），默认丢弃防回环；
  仅试用期机器人号=操作人本人账号时，可用 WECOM_HOOK_ACCEPT_SELF=true 打开接收以便单人联调
  （机器人回复的 at_list 为空，不会再次触发业务，不会回环）；正式用独立小号时必须为 false；
- time_stamp 为秒级时间戳；
- @ 机器人：at_list 是 userid 列表（实测 ["1688856937966107"]），content 里带「@显示名 」前缀
  （实测 "@陆文龙 测试"），归一化时去掉正文开头的 @ 前缀再交给业务；
- 图片：msg_type=14，content 是对象（cdn_key/aes_key/size/img_type/md5/url 等），
  下载到本地文件是异步落盘，成功返回不等于文件已写好；这里把下载参数编码成不透明的
  url 引用（wecom-cdn:<base64url JSON>）随消息结构往下传，download_image 时再还原：
  - 企微来源（source_type=2）：POST /api/cdn/vwork-image（cdn_key/aes_key/size/img_type/save_path）；
  - 个人微信来源（source_type=1，实测 2026-12-21 外部群样本：cdn_key 为空、带 url 与 auth_key）：
    POST /api/cdn/vperson-file（url/auth_key/aes_key/size/save_path）。
- 发图片：POST /api/message/image {"port", "user_id", "path"}，path 为本地文件路径。
- 只处理群会话且必须在群注册表里登记；单聊（user_id 不带 R:）与未登记群的消息一律丢弃
  （工具会把该账号的全部会话都推送过来，包括私聊，务必在入口就筛掉）；
- 其它 msg_type 尚未抓样，暂不进入业务。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import tempfile
import time
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import config
from channels import http_kit, im_gateway
from core import im_channel
from ledger import group_registry, user_store

logger = logging.getLogger("recharge_bot.hook_transport")

CHANNEL_WECOM_HOOK = "wecom-hook"

# Wecome 回调 type 字段：100 = 消息，字符串 "api_call" = 接口调用日志
_MSG_EVENT_TYPE = 100
# 文本消息 msg_type
_MSG_TYPE_TEXT = 2
# 图片消息 msg_type（实测 2026-12-18，content 为含 cdn_key/aes_key/size/img_type 的对象）
_MSG_TYPE_IMAGE = 14
_GROUP_SESSION_PREFIX = "R:"
_HTTP_TIMEOUT = 10.0
# 图片下载是异步落盘的：接口返回 success 后轮询目标文件出现且大小吻合
_DOWNLOAD_POLL_INTERVAL = 0.25
_DOWNLOAD_WAIT_SECONDS = 20.0
# 图片引用前缀：wecom-cdn:<base64url(JSON)>，承载 vwork-image 下载所需参数
_IMAGE_REF_PREFIX = "wecom-cdn:"
_MEDIA_TEMP_DIR = Path(tempfile.gettempdir()) / "wecom_hook_media"
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp")


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes"}


def _format_timestamp(raw: Any, now: datetime | None = None) -> str:
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    if seconds <= 0:
        return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M:%S")


def _strip_leading_mentions(content: str, mention_count: int) -> str:
    """去掉正文开头的 @显示名 前缀（at_list 有几个 @ 就尝试去几个）。"""
    text = content
    for _ in range(max(0, mention_count)):
        if not text.startswith("@"):
            break
        parts = text.split(None, 1)
        if len(parts) < 2:
            return ""
        text = parts[1]
    return text


def _match_leading_bot_name(content: str, bot_names: str) -> str | None:
    """at_list 为空时按正文开头的「@机器人显示名」兜底识别 @ 机器人。

    实测外部群里的个人微信成员 @ 机器人时，回调 at_list 为空，正文保留
    「@陆文龙 正文」前缀；命中配置的显示名后返回去掉前缀的正文（可能为空串），
    未命中返回 None。
    """
    names = [
        item.strip()
        for item in str(bot_names or "").replace("，", ",").replace("、", ",").split(",")
        if item.strip()
    ]
    if not names or not content.startswith("@"):
        return None
    for name in names:
        token = "@" + name
        if not content.startswith(token):
            continue
        rest = content[len(token):]
        if rest and not (rest[0].isspace() or rest[0] in "：:，,、"):
            continue  # 例如机器人叫「陆文龙」，正文是「@陆文龙哥 …」不算 @ 机器人
        return rest.lstrip(" \t\r\n：:，,、")
    return None


def _encode_image_ref(content: Any) -> dict[str, str] | None:
    """图片消息 content 对象 → 统一消息图片项（url 承载下载参数，aeskey 单独传）。

    source_type=1 为个人微信来源（cdn_key 为空，带 url/auth_key，走 vperson-file）；
    其它（source_type=2 企微来源）带 cdn_key，走 vwork-image。
    """
    if not isinstance(content, dict):
        return None
    cdn_key = str(content.get("cdn_key") or "").strip()
    aes_key = str(content.get("aes_key") or "").strip()
    size = content.get("size")
    img_type = content.get("img_type")
    if not aes_key or size in (None, "") or img_type in (None, ""):
        return None
    try:
        source_type = int(content.get("source_type") or 0)
    except (TypeError, ValueError):
        source_type = 0
    if not source_type:
        source_type = 2 if cdn_key else 1
    try:
        ref: dict[str, Any] = {
            "source_type": source_type,
            "size": int(size),
            "img_type": int(img_type),
            "md5": str(content.get("md5") or ""),
        }
    except (TypeError, ValueError):
        return None
    if source_type == 1:
        url = str(content.get("url") or "").strip()
        auth_key = str(content.get("auth_key") or "").strip()
        if not url or not auth_key:
            return None
        ref["url"] = url
        ref["auth_key"] = auth_key
    else:
        if not cdn_key:
            return None
        ref["cdn_key"] = cdn_key
    token = base64.urlsafe_b64encode(
        json.dumps(ref, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return {"url": _IMAGE_REF_PREFIX + token, "aeskey": aes_key}


def decode_image_ref(url: str) -> dict[str, Any] | None:
    """还原图像消息里的下载参数；不是本通道的图片引用时返回 None。"""
    text = str(url or "")
    if not text.startswith(_IMAGE_REF_PREFIX):
        return None
    try:
        raw = base64.urlsafe_b64decode(text[len(_IMAGE_REF_PREFIX):].encode("ascii"))
        ref = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(ref, dict):
        return None
    if int(ref.get("source_type") or 2) == 1:
        if not ref.get("url") or not ref.get("auth_key"):
            return None
    elif not ref.get("cdn_key"):
        return None
    return ref


def normalize_hook_event(
    payload: Any,
    now: datetime | None = None,
    accept_self: bool = False,
    self_mention_prefix: str = "",
    bot_names: str = "",
) -> dict[str, Any] | None:
    """Wecome 回调报文 → 项目统一消息结构；不需要处理的报文返回 None。

    返回 None 的情况：非字典、非消息事件（api_call 日志）、本账号自己发的消息
    （accept_self=False 时）、非群会话（user_id 不带 R: 前缀）、未登记群、
    尚未确认口径的消息类型、图片消息缺少下载参数、缺少 msg_id。

    试用期单账号联调：accept_self=True 且 self_mention_prefix 非空时，自己发的、
    以该前缀开头的文本会被视同 @ 了机器人（mention_ids 填发消息账号自己的 userid，
    正文去掉前缀），用于操作人无法在群里 @ 自己的场景。
    """
    if not isinstance(payload, dict):
        return None
    if payload.get("type") != _MSG_EVENT_TYPE:
        return None
    is_self = _is_truthy(payload.get("is_self_msg"))
    if is_self and not accept_self:
        return None
    session = str(payload.get("user_id") or "").strip()
    if not session.startswith(_GROUP_SESSION_PREFIX):
        return None
    group_id = session[len(_GROUP_SESSION_PREFIX):].strip()
    if not group_id:
        return None
    try:
        msg_type = int(payload.get("msg_type") or 0)
    except (TypeError, ValueError):
        msg_type = 0
    if msg_type not in (_MSG_TYPE_TEXT, _MSG_TYPE_IMAGE):
        return None
    raw_msg_id = str(payload.get("msg_id") or "").strip()
    if not raw_msg_id:
        return None

    sender = str(payload.get("sender") or "").strip()
    sender_name = ""
    if sender:
        resolved = user_store.get_user_name(sender)
        sender_name = resolved if resolved != sender else ""

    content = ""
    mention_ids: list[str] = []
    images: list[dict[str, str]] = []
    if msg_type == _MSG_TYPE_TEXT:
        content = str(payload.get("content") or "")
        at_list = payload.get("at_list") or []
        mention_ids = (
            [str(item).strip() for item in at_list if str(item).strip()]
            if isinstance(at_list, list)
            else []
        )
        prefix = str(self_mention_prefix or "")
        if is_self and prefix and content.startswith(prefix):
            rest = content[len(prefix):].lstrip(" \t\r\n：:，,、")
            bot_id = str(payload.get("self_user_id") or "").strip()
            if rest and bot_id:
                content = rest
                mention_ids = [bot_id]
        elif mention_ids:
            content = _strip_leading_mentions(content, len(mention_ids))
        else:
            matched = _match_leading_bot_name(content, bot_names)
            bot_id = str(payload.get("self_user_id") or "").strip()
            if matched is not None and bot_id:
                content = matched
                mention_ids = [bot_id]
    else:
        image = _encode_image_ref(payload.get("content"))
        if image is None:
            return None
        images = [image]

    group = group_registry.get_group(group_id)
    if group is None:
        return None  # 只处理登记过的群；其它群与私聊在入口丢弃

    message = {
        "channel": CHANNEL_WECOM_HOOK,
        "group_id": group_id,
        "group_type": str(group.get("group_type") or ""),
        "sender_id": sender,
        "sender_name": sender_name,
        "mention_ids": mention_ids,
        "msg_id": f"hook-{raw_msg_id}",
        "content": content,
        "images": images,
        "timestamp": _format_timestamp(payload.get("time_stamp"), now),
    }
    return im_channel.normalize_message(message)


def _image_suffix(filename: str, data: bytes) -> str:
    lower = str(filename or "").lower()
    for suffix in _IMAGE_SUFFIXES:
        if lower.endswith(suffix):
            return suffix
    if data.startswith(b"\xff\xd8"):
        return ".jpg"
    if data.startswith(b"\x89PNG"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return ".bin"


def _wait_downloaded(target: Path) -> bytes:
    """vwork-image 是异步落盘的：等文件出现且大小连续两次采样不变后读回。"""
    deadline = time.monotonic() + _DOWNLOAD_WAIT_SECONDS
    last_size = -1
    while True:
        try:
            size = target.stat().st_size if target.exists() else 0
        except OSError:
            size = 0
        if size > 0 and size == last_size:
            try:
                return target.read_bytes()
            except OSError:
                pass
        else:
            last_size = size
        if time.monotonic() >= deadline:
            try:
                target.unlink()
            except OSError:
                pass
            raise TimeoutError(
                f"Wecome 图片下载超过 {int(_DOWNLOAD_WAIT_SECONDS)} 秒仍未落盘: {target.name}"
            )
        time.sleep(_DOWNLOAD_POLL_INTERVAL)


def _post_json(url: str, payload: dict[str, Any], timeout: float = _HTTP_TIMEOUT) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
    try:
        result = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise RuntimeError(f"Wecome 接口返回非 JSON: {body[:200]!r}")
    if not isinstance(result, dict):
        raise RuntimeError(f"Wecome 接口返回格式异常: {result!r}")
    return result


class WxWorkHookTransport(im_gateway.Transport):
    """本机企微客户端 Hook（Wecome-Work-Hook）通道。"""

    simulation_enabled = False

    def __init__(
        self,
        api_base: str | None = None,
        instance_port: int | None = None,
        callback_host: str | None = None,
        callback_port: int | None = None,
        callback_path: str | None = None,
        accept_self: bool | None = None,
        self_mention_prefix: str | None = None,
        bot_names: str | None = None,
    ) -> None:
        self.api_base = str(
            config.WECOM_HOOK_API_BASE if api_base is None else api_base
        ).rstrip("/")
        self.instance_port = int(
            config.WECOM_HOOK_INSTANCE_PORT if instance_port is None else instance_port
        )
        self.callback_host = str(
            config.WECOM_HOOK_CALLBACK_HOST if callback_host is None else callback_host
        )
        self.callback_port = int(
            config.WECOM_HOOK_CALLBACK_PORT if callback_port is None else callback_port
        )
        path = str(
            config.WECOM_HOOK_CALLBACK_PATH if callback_path is None else callback_path
        ).strip() or "/hook/events"
        self.callback_path = path if path.startswith("/") else "/" + path
        self.accept_self = bool(
            config.WECOM_HOOK_ACCEPT_SELF if accept_self is None else accept_self
        )
        self.self_mention_prefix = str(
            config.WECOM_HOOK_SELF_MENTION_PREFIX
            if self_mention_prefix is None else self_mention_prefix
        ).strip()
        self.bot_names = str(
            config.WECOM_HOOK_BOT_NAMES if bot_names is None else bot_names
        ).strip()
        self._gateway: im_gateway.ImGateway | None = None
        self._server: asyncio.AbstractServer | None = None

    # -- 生命周期 ---------------------------------------------------------

    async def start(self) -> None:
        if self.instance_port <= 0:
            raise RuntimeError(
                "未配置 WECOM_HOOK_INSTANCE_PORT（Wecome 界面里当前企微实例的 HTTP 端口，如 1273）"
            )
        self._server = await asyncio.start_server(
            self._handle_conn, self.callback_host, self.callback_port
        )
        logger.info(
            "Hook 通道已启动：回调 http://%s:%s%s（Wecome 接口 %s，实例 port=%s，接收本账号消息=%s%s）",
            self.callback_host, self.callback_port, self.callback_path,
            self.api_base, self.instance_port,
            "是（仅试用单账号联调）" if self.accept_self else "否",
            f"，模拟 @ 前缀={self.self_mention_prefix!r}" if self.self_mention_prefix else "",
        )

    async def stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        logger.info("Hook 通道已停止")

    # -- 入站 -------------------------------------------------------------

    async def _handle_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                method, path, _headers, body = await http_kit.read_http_request(reader)
            except http_kit.HttpRequestError as exc:
                await http_kit.write_json_response(
                    writer, exc.status, {"code": exc.status, "msg": str(exc)}
                )
                return
            if path != self.callback_path:
                await http_kit.write_json_response(
                    writer, 404, {"code": 404, "msg": "not found"}
                )
                return
            if method != "POST":
                await http_kit.write_json_response(
                    writer, 405, {"code": 405, "msg": "method not allowed"}
                )
                return
            try:
                payload = http_kit.parse_json_body(body)
            except ValueError:
                await http_kit.write_json_response(
                    writer, 400, {"code": 400, "msg": "invalid json"}
                )
                return
            message = normalize_hook_event(
                payload,
                accept_self=self.accept_self,
                self_mention_prefix=self.self_mention_prefix,
                bot_names=self.bot_names,
            )
            if message is None:
                # 工具会把账号下所有会话（含私聊）都推过来：被丢弃的回调不落正文，避免私聊内容进日志。
                # 只有已登记群里的、尚未支持的消息类型（如文件/语音）才按 INFO 记原文，方便补口径。
                msg_type_raw = payload.get("msg_type") if isinstance(payload, dict) else None
                try:
                    msg_type_code = int(msg_type_raw or 0)
                except (TypeError, ValueError):
                    msg_type_code = 0
                unsupported = msg_type_code not in (_MSG_TYPE_TEXT, _MSG_TYPE_IMAGE)
                # 图片消息（如个微来源 source_type=1）未通过归一化时也打印原文，便于补口径
                need_sample = unsupported or msg_type_code == _MSG_TYPE_IMAGE
                in_group = (
                    isinstance(payload, dict)
                    and str(payload.get("user_id") or "").startswith(_GROUP_SESSION_PREFIX)
                )
                if (
                    isinstance(payload, dict)
                    and payload.get("type") == _MSG_EVENT_TYPE
                    and need_sample
                    and in_group
                    and group_registry.get_group(str(payload.get("user_id") or "")[2:].strip()) is not None
                ):
                    logger.info(
                        "Hook 通道忽略未支持/未识别的消息类型: %s",
                        json.dumps(payload, ensure_ascii=False)[:2000],
                    )
                else:
                    logger.debug("Hook 通道忽略回调（已过滤，不记录正文）")
                await http_kit.write_json_response(writer, 200, {"code": 0, "msg": "ok"})
                return
            gateway = self._gateway
            delivered = False
            if gateway is not None:
                delivered = await gateway.emit_inbound(message)
            if not message["mention_ids"] and message["content"].lstrip().startswith("@"):
                logger.info(
                    "Hook 通道未解析到 @ 列表，原始回调=%s",
                    json.dumps(payload, ensure_ascii=False)[:3000],
                )
            logger.info(
                "Hook 通道入站 group=%s sender=%s msg_id=%s 投递=%s mention_ids=%s 内容=%s%s",
                message["group_id"], message["sender_id"], message["msg_id"], delivered,
                message["mention_ids"],
                message["content"].replace("\n", " / ")[:160],
                f" [图片 x{len(message['images'])}]" if message["images"] else "",
            )
            await http_kit.write_json_response(writer, 200, {"code": 0, "msg": "ok"})
        except Exception:
            logger.error("Hook 通道处理回调异常", exc_info=True)
            try:
                await http_kit.write_json_response(writer, 500, {"code": 500, "msg": "error"})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    # -- 出站 -------------------------------------------------------------

    async def send_text(
        self, group_id: str, content: str, mention_ids: list[str] | None = None
    ) -> None:
        target = str(group_id or "").strip()
        text = str(content or "")
        if not target or not text:
            raise ValueError("发送文本需要 group_id 与 content")
        if mention_ids:
            raise NotImplementedError("Wecome 通道暂未支持发送时 @ 指定成员（待接口文档确认）")
        user_id = target if target.startswith(_GROUP_SESSION_PREFIX) else _GROUP_SESSION_PREFIX + target
        payload = {"port": self.instance_port, "user_id": user_id, "msg": text}
        result = await asyncio.to_thread(
            _post_json, f"{self.api_base}/api/message/text", payload
        )
        if not result.get("success"):
            raise RuntimeError(f"Wecome 发送文本失败: {result}")
        logger.info(
            "[Hook 通道发送] group=%s 内容=%s", target, text.replace("\n", " / ")[:160]
        )

    async def send_image(self, group_id: str, image_bytes: bytes, filename: str) -> None:
        """发送图片：把字节落到本地临时文件，调 /api/message/image（path 为本地路径）。"""
        target = str(group_id or "").strip()
        data = bytes(image_bytes or b"")
        if not target or not data:
            raise ValueError("发送图片需要 group_id 与图片内容")
        _MEDIA_TEMP_DIR.mkdir(parents=True, exist_ok=True)
        path = _MEDIA_TEMP_DIR / f"send_{uuid.uuid4().hex}{_image_suffix(filename, data)}"
        path.write_bytes(data)
        user_id = target if target.startswith(_GROUP_SESSION_PREFIX) else _GROUP_SESSION_PREFIX + target
        payload = {"port": self.instance_port, "user_id": user_id, "path": str(path)}
        result = await asyncio.to_thread(
            _post_json, f"{self.api_base}/api/message/image", payload
        )
        if not result.get("success"):
            raise RuntimeError(f"Wecome 发送图片失败: {result}")
        logger.info("[Hook 通道发送图片] group=%s file=%s bytes=%d", target, path.name, len(data))

    async def download_image(self, url: str, aeskey: str | None = None) -> bytes:
        """下载群消息里的图片：企微来源调 vwork-image，个人微信来源调 vperson-file，异步落盘后读回。"""
        ref = decode_image_ref(url)
        if ref is None:
            raise LookupError(f"不是 Wecome 图片引用: {str(url)[:80]}")
        key = str(aeskey or "").strip()
        if not key:
            raise LookupError("Wecome 图片引用缺少 aes_key")
        _MEDIA_TEMP_DIR.mkdir(parents=True, exist_ok=True)
        target = _MEDIA_TEMP_DIR / f"recv_{uuid.uuid4().hex}.bin"
        expected = int(ref.get("size") or 0)
        if int(ref.get("source_type") or 2) == 1:
            endpoint = f"{self.api_base}/api/cdn/vperson-file"
            payload = {
                "port": self.instance_port,
                "url": str(ref["url"]),
                "auth_key": str(ref["auth_key"]),
                "aes_key": key,
                "size": expected,
                "save_path": str(target),
            }
        else:
            endpoint = f"{self.api_base}/api/cdn/vwork-image"
            payload = {
                "port": self.instance_port,
                "cdn_key": str(ref["cdn_key"]),
                "aes_key": key,
                "size": expected,
                "img_type": int(ref.get("img_type") or 0),
                "save_path": str(target),
            }
        result = await asyncio.to_thread(_post_json, endpoint, payload)
        if not result.get("success"):
            raise RuntimeError(f"Wecome 下载图片失败: {result}")
        data = await asyncio.to_thread(_wait_downloaded, target)
        logger.info("Hook 通道图片下载完成 bytes=%d md5=%s", len(data), ref.get("md5") or "")
        return data
