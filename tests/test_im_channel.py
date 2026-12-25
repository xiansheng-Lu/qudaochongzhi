# -*- coding: utf-8 -*-
"""自研 IM 通道回归测试：群注册表、消息归一化、RPA 收发与消息分发闸门。"""
import asyncio
import base64
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ["LOG_TO_FILE"] = "false"

import config
import main
from channels import rpa_adapter
from core import im_channel
from handlers import common as handler_common
from handlers import publish as publish_handler
from ledger import excel_store, group_registry, user_store

BOT_ID = "bot-account"
EXT_GROUP = "ext-recharge-group"
EXT_SENDER = "ext-sender-1"
OPS_GROUP = "ops-publish-group"
OPS_SENDER = "ops-sender-1"

MSG_REGISTER = """渠道合作方：福建云赢
客户名称：翡翠王朝
投放平台：ADQ
充值账号ID：86389816
充值金额：10000
对客政策：0%
对内政策：0.5%
服务费金额：500
提单号：TD20261217001"""

RECEIPT_TEXT = """资金账户记录
2026-12-16 14:00:00
云南翡翠王朝网络科技有限公司
86389816
子账号
gdt-k-33-123456-86389816-215699540678-94
服务商转账(转出)
支出
10,000.00"""


def _write_registry(path: str, groups: list[dict]) -> None:
    Path(path).write_text(
        json.dumps({"groups": groups}, ensure_ascii=False), encoding="utf-8"
    )


def _default_groups() -> list[dict]:
    return [
        {
            "group_id": EXT_GROUP,
            "group_type": "external",
            "enabled": True,
            "purpose": "recharge_request",
            "allow_senders": [EXT_SENDER],
        },
        {
            "group_id": OPS_GROUP,
            "group_type": "internal",
            "enabled": True,
            "purpose": "publish_order",
            "allow_senders": [OPS_SENDER],
        },
    ]


class GroupRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_registry = config.GROUP_REGISTRY_PATH
        self._orig_publish = config.RPA_PUBLISH_GROUP_ID
        self.path = os.path.join(self._tmp.name, "groups.json")
        config.GROUP_REGISTRY_PATH = self.path
        config.RPA_PUBLISH_GROUP_ID = ""

    def tearDown(self) -> None:
        config.GROUP_REGISTRY_PATH = self._orig_registry
        config.RPA_PUBLISH_GROUP_ID = self._orig_publish
        self._tmp.cleanup()

    def test_unregistered_disabled_and_purpose_gating(self) -> None:
        _write_registry(self.path, _default_groups() + [
            {"group_id": "disabled_group", "group_type": "external", "enabled": False,
             "purpose": "recharge_request", "allow_senders": ["u"]},
            {"group_id": "internal_wrong_type", "group_type": "internal", "enabled": True,
             "purpose": "recharge_request", "allow_senders": ["u"]},
            {"group_id": "empty_allow", "group_type": "external", "enabled": True,
             "purpose": "recharge_request", "allow_senders": []},
        ])
        self.assertIsNone(group_registry.get_group("not-registered"))
        self.assertIsNone(group_registry.get_group("disabled_group"))
        self.assertTrue(group_registry.is_recharge_group(EXT_GROUP))
        self.assertFalse(group_registry.is_recharge_group(OPS_GROUP))
        self.assertFalse(group_registry.is_recharge_group("internal_wrong_type"))
        self.assertTrue(group_registry.is_sender_allowed(EXT_GROUP, EXT_SENDER))
        self.assertFalse(group_registry.is_sender_allowed(EXT_GROUP, "someone-else"))
        self.assertFalse(group_registry.is_sender_allowed("empty_allow", "u"))

    def test_publish_group_resolution(self) -> None:
        _write_registry(self.path, _default_groups())
        self.assertEqual(group_registry.get_publish_group_id(), OPS_GROUP)
        config.RPA_PUBLISH_GROUP_ID = "ops-override"
        self.assertEqual(group_registry.get_publish_group_id(), "ops-override")

    def test_validate_reports_problems(self) -> None:
        problems = group_registry.validate()
        self.assertTrue(any("群注册表不存在" in item for item in problems))
        _write_registry(self.path, [])
        problems = group_registry.validate()
        self.assertTrue(any("没有已启用的 recharge_request 群" in item for item in problems))
        self.assertTrue(any("未配置充值发布群" in item for item in problems))
        _write_registry(self.path, _default_groups())
        self.assertEqual(group_registry.validate(), [])

    def test_validate_rejects_wrong_group_type_and_empty_whitelist(self) -> None:
        _write_registry(self.path, [
            {"group_id": "bad_ext", "group_type": "internal", "enabled": True,
             "purpose": "recharge_request", "allow_senders": []},
            {"group_id": OPS_GROUP, "group_type": "internal", "enabled": True,
             "purpose": "publish_order", "allow_senders": [OPS_SENDER]},
        ])
        problems = group_registry.validate()
        self.assertTrue(any("group_type 应为 external" in item for item in problems))
        self.assertTrue(any("未配置 allow_senders" in item for item in problems))


class MessageNormalizationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_bot_id = config.RPA_BOT_ACCOUNT_ID
        config.RPA_BOT_ACCOUNT_ID = BOT_ID

    def tearDown(self) -> None:
        config.RPA_BOT_ACCOUNT_ID = self._orig_bot_id

    def test_normalize_message_defaults_and_images(self) -> None:
        raw = {
            "group_id": " g1 ",
            "mention_ids": "bot",
            "images": [
                "http://example/1.png",
                {"url": "", "aeskey": "x"},
                {"file_url": "http://example/2.png", "file_aeskey": "k"},
            ],
        }
        message = im_channel.normalize_message(raw)
        self.assertEqual(message["group_id"], "g1")
        self.assertEqual(message["sender_id"], "")
        self.assertEqual(message["content"], "")
        self.assertEqual(message["msg_id"], "")
        self.assertEqual(message["mention_ids"], ["bot"])
        self.assertEqual(
            message["images"],
            [
                {"url": "http://example/1.png", "aeskey": ""},
                {"url": "http://example/2.png", "aeskey": "k"},
            ],
        )

    def test_mentioned_bot_uses_configured_bot_account_id(self) -> None:
        message = im_channel.normalize_message({"mention_ids": [BOT_ID]})
        self.assertTrue(im_channel.mentioned_bot(message))
        self.assertFalse(im_channel.mentioned_bot(
            im_channel.normalize_message({"mention_ids": ["other"]})
        ))
        config.RPA_BOT_ACCOUNT_ID = ""
        self.assertFalse(im_channel.mentioned_bot(message))

    def test_normalize_event_vendor_aliases(self) -> None:
        payload = {
            "chatid": "wr123@chatroom",
            "chattype": "group",
            "from": {"userid": "u-1"},
            "sender_name": "张三",
            "at_list": [{"userid": BOT_ID}],
            "msgid": "m-1",
            "text": {"content": "@机器人 充值"},
            "image_infos": [{"url": "http://img/1", "aeskey": "aes"}],
            "time": "2026-12-17 16:00:00",
        }
        message = rpa_adapter.normalize_event(payload)
        self.assertEqual(message["channel"], "wecom-rpa")
        self.assertEqual(message["group_id"], "wr123@chatroom")
        self.assertEqual(message["sender_id"], "u-1")
        self.assertEqual(message["sender_name"], "张三")
        self.assertEqual(message["mention_ids"], [BOT_ID])
        self.assertEqual(message["msg_id"], "m-1")
        self.assertEqual(message["content"], "@机器人 充值")
        self.assertEqual(message["images"], [{"url": "http://img/1", "aeskey": "aes"}])
        self.assertEqual(message["timestamp"], "2026-12-17 16:00:00")

    def test_normalize_event_nested_data(self) -> None:
        payload = {
            "group_type": "external",
            "data": {"group_id": "g2", "sender_id": "u2", "content": "hi", "msg_id": "m2"},
        }
        message = rpa_adapter.normalize_event(payload)
        self.assertEqual(message["group_id"], "g2")
        self.assertEqual(message["sender_id"], "u2")
        self.assertEqual(message["content"], "hi")
        self.assertEqual(message["group_type"], "external")


class _FakeRpaApiHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []
    fail_paths: set[str] = set()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        _FakeRpaApiHandler.requests.append({
            "path": self.path,
            "payload": payload,
            "token": self.headers.get("X-RPA-Token", ""),
        })
        if self.path in _FakeRpaApiHandler.fail_paths:
            body = json.dumps({"ok": False, "errcode": 40001, "errmsg": "denied"}).encode("utf-8")
        elif self.path == "/download_image":
            encoded = base64.b64encode(b"image-bytes").decode("ascii")
            body = json.dumps({"ok": True, "base64": encoded}).encode("utf-8")
        else:
            body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args) -> None:
        return None


class RpaOutboundTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeRpaApiHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        _FakeRpaApiHandler.requests = []
        _FakeRpaApiHandler.fail_paths = set()
        self.channel = rpa_adapter.WecomRpaChannel(
            base_url=f"http://127.0.0.1:{self.port}",
            token="rpa-token",
            callback_host="127.0.0.1",
            callback_port=0,
            callback_path="/rpa/events",
        )

    def test_send_text_posts_group_content_and_token(self) -> None:
        asyncio.run(self.channel.send_text("ext_1", "hello", ["u1"]))
        self.assertEqual(len(_FakeRpaApiHandler.requests), 1)
        request = _FakeRpaApiHandler.requests[0]
        self.assertEqual(request["path"], "/send_text")
        self.assertEqual(request["token"], "rpa-token")
        self.assertEqual(
            request["payload"],
            {"group_id": "ext_1", "content": "hello", "mention_ids": ["u1"]},
        )

    def test_send_text_requires_group_and_content(self) -> None:
        with self.assertRaises(ValueError):
            asyncio.run(self.channel.send_text("", "hello"))
        with self.assertRaises(ValueError):
            asyncio.run(self.channel.send_text("ext_1", ""))

    def test_send_text_raises_on_business_error(self) -> None:
        _FakeRpaApiHandler.fail_paths = {"/send_text"}
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(self.channel.send_text("ext_1", "hello"))
        self.assertIn("40001", str(ctx.exception))

    def test_send_image_encodes_base64(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image_path = os.path.join(tmp, "pic.png")
            Path(image_path).write_bytes(b"png-data")
            asyncio.run(self.channel.send_image("ext_1", image_path))
        request = _FakeRpaApiHandler.requests[0]
        self.assertEqual(request["path"], "/send_image")
        self.assertEqual(request["payload"]["group_id"], "ext_1")
        self.assertEqual(request["payload"]["filename"], "pic.png")
        self.assertEqual(
            base64.b64decode(request["payload"]["image_base64"]), b"png-data"
        )

    def test_download_image_decodes_base64(self) -> None:
        data = asyncio.run(self.channel.download_image("http://img/1", "aes"))
        self.assertEqual(data, b"image-bytes")
        request = _FakeRpaApiHandler.requests[0]
        self.assertEqual(request["path"], "/download_image")
        self.assertEqual(request["payload"], {"url": "http://img/1", "aeskey": "aes"})


def _post(url: str, payload: dict | None, token: str, method: str = "POST") -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "X-RPA-Token": token},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {}


class RpaInboundTest(unittest.TestCase):
    def test_callback_validates_token_and_dispatches_normalized_message(self) -> None:
        async def scenario() -> None:
            channel = rpa_adapter.WecomRpaChannel(
                base_url="http://127.0.0.1:1",
                token="secret-token",
                callback_host="127.0.0.1",
                callback_port=0,
                callback_path="/rpa/events",
            )
            received: list[dict] = []
            done = asyncio.Event()

            async def handler(msg: dict) -> None:
                received.append(msg)
                done.set()

            await channel.on_message(handler)
            await channel.start()
            try:
                host, port = channel.callback_address
                url = f"http://{host}:{port}/rpa/events"
                payload = {
                    "group_id": EXT_GROUP,
                    "group_type": "external",
                    "sender_id": EXT_SENDER,
                    "sender_name": "客户对接人",
                    "mention_ids": [BOT_ID],
                    "msg_id": "rpa-msg-1",
                    "content": "@业务号 充值",
                    "images": [{"url": "http://img/1", "aeskey": "k"}],
                    "timestamp": "2026-12-17 16:00:00",
                }
                status, _body = await asyncio.to_thread(_post, url, payload, "wrong-token")
                self.assertEqual(status, 401)
                status, _body = await asyncio.to_thread(
                    _post, f"http://{host}:{port}/other", payload, "secret-token"
                )
                self.assertEqual(status, 404)
                status, _body = await asyncio.to_thread(
                    _post, url, None, "secret-token", "GET"
                )
                self.assertEqual(status, 405)
                status, body = await asyncio.to_thread(_post, url, payload, "secret-token")
                self.assertEqual(status, 200)
                self.assertTrue(body.get("ok"))
                await asyncio.wait_for(done.wait(), timeout=2)
                self.assertEqual(len(received), 1)
                msg = received[0]
                self.assertEqual(msg["channel"], "wecom-rpa")
                self.assertEqual(msg["group_id"], EXT_GROUP)
                self.assertEqual(msg["sender_id"], EXT_SENDER)
                self.assertEqual(msg["mention_ids"], [BOT_ID])
                self.assertEqual(msg["msg_id"], "rpa-msg-1")
                self.assertEqual(msg["content"], "@业务号 充值")
                self.assertEqual(msg["images"], [{"url": "http://img/1", "aeskey": "k"}])
            finally:
                await channel.stop()

        asyncio.run(scenario())


class _FakeChannel(im_channel.IMChannel):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def on_message(self, handler) -> None:
        self.handler = handler

    async def send_text(self, group_id, text, mention_ids=None) -> None:
        self.sent.append((group_id, text))

    async def send_image(self, group_id, image_path) -> None:
        return None

    async def download_image(self, url, aeskey=None) -> bytes:
        return b"image"


class MainDispatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_xlsx = config.LEDGER_XLSX_PATH
        self._orig_webhook = config.SMARTSHEET_WEBHOOK_URL
        self._orig_registry = config.GROUP_REGISTRY_PATH
        self._orig_bot_id = config.RPA_BOT_ACCOUNT_ID
        self._orig_publish_group = config.RPA_PUBLISH_GROUP_ID
        self._orig_channel = handler_common.get_channel()
        self._orig_sheet_dirty = handler_common._smartsheet_dirty
        self._orig_seen = main._seen_msg_ids.copy()
        config.LEDGER_XLSX_PATH = os.path.join(self._tmp.name, "ledger.xlsx")
        config.SMARTSHEET_WEBHOOK_URL = ""
        config.RPA_BOT_ACCOUNT_ID = BOT_ID
        config.RPA_PUBLISH_GROUP_ID = ""
        registry_path = os.path.join(self._tmp.name, "groups.json")
        _write_registry(registry_path, _default_groups())
        config.GROUP_REGISTRY_PATH = registry_path
        main._seen_msg_ids.clear()
        publish_handler._pending_publish_accounts.clear()
        excel_store.ensure_workbook()
        seed = Path(__file__).resolve().parents[1] / "output" / "customer_seed.json"
        for record in json.loads(seed.read_text(encoding="utf-8")):
            excel_store.upsert_customer_account(
                record["account_id"], record["customer_name"], record["entity_name"], source="种子"
            )
        self.channel = _FakeChannel()
        handler_common.set_channel(self.channel)
        self._seq = 0

    def tearDown(self) -> None:
        config.LEDGER_XLSX_PATH = self._orig_xlsx
        config.SMARTSHEET_WEBHOOK_URL = self._orig_webhook
        config.GROUP_REGISTRY_PATH = self._orig_registry
        config.RPA_BOT_ACCOUNT_ID = self._orig_bot_id
        config.RPA_PUBLISH_GROUP_ID = self._orig_publish_group
        handler_common.set_channel(self._orig_channel)
        handler_common._smartsheet_dirty = self._orig_sheet_dirty
        main._seen_msg_ids.clear()
        main._seen_msg_ids.update(self._orig_seen)
        self._tmp.cleanup()

    def _msg(
        self,
        text: str,
        sender: str = EXT_SENDER,
        group: str = EXT_GROUP,
        images: list[dict] | None = None,
        mention_ids: list[str] | None = None,
        msg_id: str | None = None,
    ) -> dict:
        self._seq += 1
        return im_channel.normalize_message({
            "channel": "wecom-rpa",
            "group_id": group,
            "group_type": "external" if group == EXT_GROUP else "internal",
            "sender_id": sender,
            "sender_name": "测试",
            "mention_ids": [BOT_ID] if mention_ids is None else mention_ids,
            "msg_id": msg_id or f"dispatch-msg-{self._seq}",
            "content": text,
            "images": images or [],
            "timestamp": "2026-12-17 16:00:00",
        })

    def _send(self, msg: dict) -> None:
        asyncio.run(main.handle_im_message(msg))

    def _seed_publishable_entry(self) -> str:
        saved = excel_store.append_entries([{
            "order_date": "2026-12-17",
            "platform": "ADQ",
            "channel_port": "福建云赢",
            "customer_name": "翡翠王朝",
            "entity_name": "云南翡翠王朝网络科技有限公司",
            "account_id": "86389816",
            "customer_policy": "1",
            "order_amount_cash": "10000.00",
            "recharge_amount_coin": "10000.00",
            "outbound_payment_amount": "9950.25",
            "service_fee_amount": "500.00",
            "ticket_no": "渠道",
            "internal_policy": "1.005",
        }])
        return saved[0]["entry_id"]

    def test_unregistered_group_and_missing_mention_are_ignored(self) -> None:
        self._send(self._msg(MSG_REGISTER, group="unknown-group"))
        self.assertEqual(self.channel.sent, [])
        self.assertEqual(len(excel_store.list_entries()), 0)
        self._send(self._msg(MSG_REGISTER, mention_ids=[]))
        self.assertEqual(self.channel.sent, [])
        self.assertEqual(len(excel_store.list_entries()), 0)

    def test_non_whitelisted_sender_is_blocked_with_notice(self) -> None:
        self._send(self._msg(MSG_REGISTER, sender="stranger"))
        self.assertEqual(len(self.channel.sent), 1)
        self.assertIn("尚未登记为本群授权的充值对接人", self.channel.sent[0][1])
        self.assertIn("本次未执行", self.channel.sent[0][1])
        self.assertEqual(len(excel_store.list_entries()), 0)

    def test_duplicate_msg_id_processed_once(self) -> None:
        first = self._msg(MSG_REGISTER, msg_id="dup-1")
        second = self._msg(MSG_REGISTER, msg_id="dup-1")
        self._send(first)
        self._send(second)
        self.assertEqual([text for group, text in self.channel.sent if group == EXT_GROUP], ["已登记台账"])
        self.assertEqual(len([text for group, text in self.channel.sent if group == OPS_GROUP]), 1)
        self.assertIn("【充值】", [text for group, text in self.channel.sent if group == OPS_GROUP][0])
        self.assertEqual(len(excel_store.list_entries()), 1)

    def test_external_group_does_not_verify_receipts(self) -> None:
        entry_id = self._seed_publishable_entry()
        original_images = handler_common._image_texts

        async def fake_images(msg, image_infos):
            return [RECEIPT_TEXT]

        handler_common._image_texts = fake_images
        try:
            self._send(self._msg(
                "", sender=EXT_SENDER, group=EXT_GROUP, images=[{"url": "fake"}]
            ))
            reply = self.channel.sent[-1][1]
            self.assertIn("仅收到图片，未识别到文字充值需求", reply)
            self.assertNotIn("核验金额、账户无误", reply)
            self.assertEqual(excel_store.list_entries()[0]["workflow_status"], "")

            self._send(self._msg(
                "", sender=OPS_SENDER, group=OPS_GROUP, images=[{"url": "fake"}]
            ))
            reply = self.channel.sent[-1][1]
            self.assertIn("核验金额、账户无误", reply)
            self.assertIn(entry_id, reply)
            self.assertEqual(excel_store.list_entries()[0]["workflow_status"], "已复核")
        finally:
            handler_common._image_texts = original_images

    def test_auto_publish_after_register_and_ignore_manual_command(self) -> None:
        self._send(self._msg(MSG_REGISTER, group=EXT_GROUP, sender=EXT_SENDER))
        texts = [text for _group, text in self.channel.sent]
        self.assertEqual(len(texts), 2)
        self.assertEqual(texts[0], "已登记台账")
        self.assertIn("【充值】", texts[1])
        self.assertIn("渠道合作方：福建云赢", texts[1])
        self.assertIn("充值账号ID：\n86389816        10000", texts[1])
        self.assertIn("对客政策：0%", texts[1])
        self.assertEqual(self.channel.sent[1][0], OPS_GROUP)
        self.assertEqual(excel_store.list_entries()[0]["workflow_status"], "已发布")
        # 运营无需发指令；即使发了旧指令也不会再次发布充值需求
        before = len([text for _g, text in self.channel.sent if "【充值】" in text])
        self._send(self._msg("核算并发布 86389816", sender=OPS_SENDER, group=OPS_GROUP))
        self.assertEqual(len([text for _g, text in self.channel.sent if "【充值】" in text]), before)
        self.assertEqual(excel_store.list_entries()[0]["workflow_status"], "已发布")

    def test_external_group_casual_text_does_not_register_name(self) -> None:
        self._send(self._msg("你好", sender=EXT_SENDER, group=EXT_GROUP))
        self.assertEqual(self.channel.sent, [])
        self.assertEqual(user_store.get_user_name(EXT_SENDER), EXT_SENDER)

    def test_demand_in_publish_group_is_not_registered(self) -> None:
        self._send(self._msg(MSG_REGISTER, sender=OPS_SENDER, group=OPS_GROUP))
        self.assertEqual(len(excel_store.list_entries()), 0)
        self.assertFalse(any("已登记台账" in text for _group, text in self.channel.sent))


if __name__ == "__main__":
    unittest.main()
