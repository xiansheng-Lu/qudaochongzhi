# -*- coding: utf-8 -*-
"""PC Hook 通道测试：回调字段归一化、过滤规则、本地回调监听、发送接口组包。"""
import asyncio
import json
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from unittest import mock

import config
from channels import im_gateway
from channels import wxwork_hook_transport as hook_transport
from channels.wxwork_hook_transport import WxWorkHookTransport, normalize_hook_event

GROUP_ID = "98139866799437"
SELF_USER = "1688856937966107"

IMAGE_CONTENT = {
    "aes_key": "de97b539f643117fb0c22501fb83aee5",
    "auth_key": "",
    "cdn_key": "306b020102046430620201000204a5dd2a1b02030f4dfa0204743d949d02046b24f754042435656364303765362d373932332d343234372d386464362d61313362643662316432313302031028000203024a800410276e036c0bb3fa804e75ea5cdc305c470201010201000400",
    "img_type": 1,
    "md5": "276e036c0bb3fa804e75ea5cdc305c47",
    "size": 150130,
    "source_type": 2,
    "url": "",
}


PERSON_IMAGE_CONTENT = {
    "aes_key": "e1f982c2866dbeab67f428c694195b7b",
    "auth_key": "v1_7ade3f258fd1f711459bee81de5c1933ab048c93d1a5baca43ab60b646ec2eb5",
    "cdn_key": "",
    "img_type": 2,
    "md5": "3add0b89b0ed12f6af5a9d0321186f01",
    "size": 20482,
    "source_type": 1,
    "url": "https://imunion.weixin.qq.com/cgi-bin/mmae-bin/tpdownloadmedia?param=v1_demo",
}


def image_payload(**overrides):
    payload = text_payload(msg_id="1017314", msg_type=14, content=dict(IMAGE_CONTENT))
    payload.update(overrides)
    return payload


def text_payload(**overrides):
    payload = {
        "at_list": [],
        "content": "测试",
        "is_pc_msg": 1,
        "is_self_msg": 0,
        "msg_id": "1017270",
        "msg_type": 2,
        "port": 1273,
        "self_user_id": SELF_USER,
        "sender": "u_ops",
        "time_stamp": 1797583089,
        "type": 100,
        "user_id": f"R:{GROUP_ID}",
        "waiter_id": "",
    }
    payload.update(overrides)
    return payload


class FakeGateway:
    def __init__(self):
        self.messages = []

    async def emit_inbound(self, message):
        self.messages.append(message)
        return True


class NormalizeTest(unittest.TestCase):
    def setUp(self):
        self.get_group = mock.Mock(return_value={"group_type": "external"})
        patches = [
            mock.patch.object(hook_transport.group_registry, "get_group", self.get_group),
            mock.patch.object(hook_transport.user_store, "get_user_name", return_value="运营小李"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_self_message_ignored(self):
        payload = text_payload(is_self_msg=1, sender=SELF_USER)
        self.assertIsNone(normalize_hook_event(payload))

    def test_self_message_accepted_in_trial_mode(self):
        payload = text_payload(is_self_msg=1, sender=SELF_USER)
        message = normalize_hook_event(payload, accept_self=True)
        self.assertIsNotNone(message)
        self.assertEqual(message["sender_id"], SELF_USER)
        self.assertEqual(message["group_id"], GROUP_ID)

    def test_self_mention_prefix_simulates_mention(self):
        payload = text_payload(is_self_msg=1, sender=SELF_USER, content="小易：账户ID：123")
        message = normalize_hook_event(payload, accept_self=True, self_mention_prefix="小易")
        self.assertEqual(message["mention_ids"], [SELF_USER])
        self.assertEqual(message["content"], "账户ID：123")

    def test_self_mention_prefix_not_matched_keeps_empty_mentions(self):
        payload = text_payload(is_self_msg=1, sender=SELF_USER, content="测试")
        message = normalize_hook_event(payload, accept_self=True, self_mention_prefix="小易")
        self.assertEqual(message["mention_ids"], [])
        self.assertEqual(message["content"], "测试")
        payload = text_payload(is_self_msg=1, sender=SELF_USER, content="小易")
        message = normalize_hook_event(payload, accept_self=True, self_mention_prefix="小易")
        self.assertEqual(message["mention_ids"], [])
        self.assertEqual(message["content"], "小易")

    def test_api_call_event_ignored(self):
        payload = {"type": "api_call", "api_name": "获取登录状态", "port": 1273,
                   "user_id": SELF_USER, "response_data": {"data": {"status": 1}}, "time_stamp": 1797583073}
        self.assertIsNone(normalize_hook_event(payload))

    def test_group_text_message_normalized(self):
        payload = text_payload(
            msg_id="2001", content="账户ID：12345", at_list=[SELF_USER], sender="u_ops",
        )
        message = normalize_hook_event(payload)
        self.assertIsNotNone(message)
        self.assertEqual(message["channel"], "wecom-hook")
        self.assertEqual(message["group_id"], GROUP_ID)
        self.assertEqual(message["group_type"], "external")
        self.assertEqual(message["sender_id"], "u_ops")
        self.assertEqual(message["sender_name"], "运营小李")
        self.assertEqual(message["mention_ids"], [SELF_USER])
        self.assertEqual(message["msg_id"], "hook-2001")
        self.assertEqual(message["content"], "账户ID：12345")
        self.assertEqual(message["images"], [])
        expected_ts = datetime.fromtimestamp(1797583089).strftime("%Y-%m-%d %H:%M:%S")
        self.assertEqual(message["timestamp"], expected_ts)

    def test_real_mention_sample_strips_display_prefix(self):
        # 2026-12-18 实测样本：同事 @陆文龙 发送「测试」
        payload = text_payload(
            msg_id="1017299",
            at_list=[SELF_USER],
            content="@陆文龙 测试",
            sender="1688855836568540",
            is_self_msg=0,
        )
        message = normalize_hook_event(payload)
        self.assertIsNotNone(message)
        self.assertEqual(message["content"], "测试")
        self.assertEqual(message["mention_ids"], [SELF_USER])
        self.assertEqual(message["sender_id"], "1688855836568540")
        self.assertEqual(message["group_id"], GROUP_ID)

    def test_external_member_at_with_empty_at_list_matches_bot_name(self):
        # 2026-12-21 实测样本：外部群个人微信成员 @陆文龙，at_list 为空，正文带 @显示名前缀
        payload = text_payload(
            msg_id="1017680",
            at_list=[],
            content="@陆文龙 【充值】\n充值账号ID：\n91071050 1000",
            sender="7881299499352363",
            is_self_msg=0,
        )
        message = normalize_hook_event(payload, bot_names="陆文龙")
        self.assertIsNotNone(message)
        self.assertEqual(message["mention_ids"], [SELF_USER])
        self.assertEqual(message["content"], "【充值】\n充值账号ID：\n91071050 1000")

    def test_bot_name_fallback_requires_configured_name_and_leading_at(self):
        payload = text_payload(at_list=[], content="@张三 你好")
        message = normalize_hook_event(payload, bot_names="陆文龙,小易")
        self.assertEqual(message["mention_ids"], [])
        self.assertEqual(message["content"], "@张三 你好")
        # 没有配置显示名时不做文本兜底
        payload = text_payload(at_list=[], content="@陆文龙 你好")
        message = normalize_hook_event(payload)
        self.assertEqual(message["mention_ids"], [])
        # 显示名后紧跟其他字（@陆文龙哥）不算 @ 机器人；只 @ 不带正文则正文为空
        self.assertEqual(normalize_hook_event(text_payload(content="@陆文龙哥 你好"), bot_names="陆文龙")["mention_ids"], [])
        only_at = normalize_hook_event(text_payload(content="@陆文龙"), bot_names="陆文龙")
        self.assertEqual(only_at["mention_ids"], [SELF_USER])
        self.assertEqual(only_at["content"], "")

    def test_multiple_mentions_stripped_in_order(self):
        payload = text_payload(
            at_list=[SELF_USER, "1688855836568540"],
            content="@陆文龙 @运营小李 账户ID：123",
        )
        message = normalize_hook_event(payload)
        self.assertEqual(message["content"], "账户ID：123")
        self.assertEqual(message["mention_ids"], [SELF_USER, "1688855836568540"])
        # 只 @ 不带正文 → 正文为空，交给业务层按缺失字段处理
        payload = text_payload(at_list=[SELF_USER], content="@陆文龙")
        self.assertEqual(normalize_hook_event(payload)["content"], "")

    def test_unregistered_group_ignored(self):
        self.get_group.return_value = None
        self.assertIsNone(normalize_hook_event(text_payload()))
        self.get_group.assert_called_with(GROUP_ID)

    def test_private_chat_ignored(self):
        # 工具会把单聊也推过来（user_id 为对方 userid，不带 R:）
        self.assertIsNone(normalize_hook_event(text_payload(user_id="1688855836568540")))
        self.get_group.assert_not_called()

    def test_non_group_session_ignored(self):
        self.assertIsNone(normalize_hook_event(text_payload(user_id="u_ops")))
        self.assertIsNone(normalize_hook_event(text_payload(user_id="R:")))

    def test_non_text_ignored_until_sample_confirmed(self):
        self.assertIsNone(normalize_hook_event(text_payload(msg_type=3)))

    def test_image_message_normalized(self):
        message = normalize_hook_event(image_payload())
        self.assertIsNotNone(message)
        self.assertEqual(message["content"], "")
        self.assertEqual(message["mention_ids"], [])
        self.assertEqual(message["msg_id"], "hook-1017314")
        self.assertEqual(len(message["images"]), 1)
        image = message["images"][0]
        self.assertTrue(image["url"].startswith("wecom-cdn:"))
        self.assertEqual(image["aeskey"], IMAGE_CONTENT["aes_key"])
        ref = hook_transport.decode_image_ref(image["url"])
        self.assertEqual(ref["cdn_key"], IMAGE_CONTENT["cdn_key"])
        self.assertEqual(ref["size"], 150130)
        self.assertEqual(ref["img_type"], 1)
        self.assertEqual(ref["md5"], IMAGE_CONTENT["md5"])

    def test_image_message_without_download_params_ignored(self):
        broken = dict(IMAGE_CONTENT)
        broken["cdn_key"] = ""
        self.assertIsNone(normalize_hook_event(image_payload(content=broken)))
        self.assertIsNone(normalize_hook_event(image_payload(content="[图片]")))
        self.assertIsNone(hook_transport._encode_image_ref({"cdn_key": "k", "aes_key": "a", "size": "x", "img_type": 1}))
        self.assertIsNone(hook_transport.decode_image_ref("http://example.com/a.jpg"))
        self.assertIsNone(hook_transport.decode_image_ref("wecom-cdn:%%%"))

    def test_person_image_message_normalized(self):
        # 2026-12-21 实测样本：外部群个人微信成员发图，source_type=1、cdn_key 为空、带 url/auth_key
        message = normalize_hook_event(image_payload(msg_id="1017694", content=dict(PERSON_IMAGE_CONTENT)))
        self.assertIsNotNone(message)
        self.assertEqual(len(message["images"]), 1)
        image = message["images"][0]
        self.assertTrue(image["url"].startswith("wecom-cdn:"))
        self.assertEqual(image["aeskey"], PERSON_IMAGE_CONTENT["aes_key"])
        ref = hook_transport.decode_image_ref(image["url"])
        self.assertEqual(ref["source_type"], 1)
        self.assertEqual(ref["url"], PERSON_IMAGE_CONTENT["url"])
        self.assertEqual(ref["auth_key"], PERSON_IMAGE_CONTENT["auth_key"])
        self.assertEqual(ref["size"], 20482)
        self.assertNotIn("cdn_key", ref)
        # 个微来源缺少 url/auth_key 时忽略
        for key in ("url", "auth_key"):
            broken = dict(PERSON_IMAGE_CONTENT)
            broken[key] = ""
            self.assertIsNone(normalize_hook_event(image_payload(content=broken)))
        self.assertIsNone(hook_transport.decode_image_ref("wecom-cdn:" + "e30"))  # 空 JSON 对象

    def test_missing_msg_id_ignored(self):
        self.assertIsNone(normalize_hook_event(text_payload(msg_id="")))

    def test_non_dict_ignored(self):
        self.assertIsNone(normalize_hook_event(["not", "dict"]))
        self.assertIsNone(normalize_hook_event(None))


class TransportTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = WxWorkHookTransport(
            api_base="http://127.0.0.1:8888",
            instance_port=1273,
            callback_host="127.0.0.1",
            callback_port=0,
            callback_path="/hook/events",
        )
        self.gateway = FakeGateway()
        self.transport.bind_gateway(self.gateway)
        await self.transport.start()
        self.port = self.transport._server.sockets[0].getsockname()[1]
        patches = [
            mock.patch.object(hook_transport.group_registry, "get_group", return_value={"group_type": "external"}),
            mock.patch.object(hook_transport.user_store, "get_user_name", return_value="运营小李"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def asyncTearDown(self):
        await self.transport.stop()

    async def _post(self, payload, path="/hook/events", raw=False):
        data = payload if raw else json.dumps(payload, ensure_ascii=False).encode("utf-8")

        def _send():
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.port}{path}",
                data=data,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status, json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        return await asyncio.to_thread(_send)

    async def test_inbound_text_delivered_others_ignored(self):
        status, body = await self._post(text_payload(msg_id="3001", content="你好"))
        self.assertEqual(status, 200)
        self.assertEqual(body, {"code": 0, "msg": "ok"})
        self.assertEqual(len(self.gateway.messages), 1)
        self.assertEqual(self.gateway.messages[0]["msg_id"], "hook-3001")

        status, _ = await self._post({"type": "api_call", "api_name": "获取登录状态"})
        self.assertEqual(status, 200)
        status, _ = await self._post(text_payload(is_self_msg=1, sender=SELF_USER))
        self.assertEqual(status, 200)
        self.assertEqual(len(self.gateway.messages), 1)

    async def test_wrong_path_404_and_invalid_json_400(self):
        status, _ = await self._post(text_payload(), path="/other")
        self.assertEqual(status, 404)
        status, _ = await self._post(b"{not json", raw=True)
        self.assertEqual(status, 400)
        self.assertEqual(self.gateway.messages, [])

    async def test_send_text_payload_and_errors(self):
        with mock.patch.object(hook_transport, "_post_json", return_value={"success": True}) as post:
            await self.transport.send_text(GROUP_ID, "已登记台账，条目编号 LD-1")
        post.assert_called_once()
        args, _ = post.call_args
        self.assertEqual(args[0], "http://127.0.0.1:8888/api/message/text")
        self.assertEqual(args[1], {"port": 1273, "user_id": f"R:{GROUP_ID}", "msg": "已登记台账，条目编号 LD-1"})

        with mock.patch.object(hook_transport, "_post_json", return_value={"success": True}) as post:
            await self.transport.send_text(f"R:{GROUP_ID}", "已带前缀")
        self.assertEqual(post.call_args[0][1]["user_id"], f"R:{GROUP_ID}")

        with mock.patch.object(hook_transport, "_post_json", return_value={"success": False, "message": "缺少参数: port"}):
            with self.assertRaises(RuntimeError):
                await self.transport.send_text(GROUP_ID, "x")

        with self.assertRaises(NotImplementedError):
            await self.transport.send_text(GROUP_ID, "x", mention_ids=["u1"])

    async def test_download_image_calls_vwork_image_and_reads_file(self):
        ref = hook_transport._encode_image_ref(IMAGE_CONTENT)
        raw = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
        calls = []

        def fake_post(url, payload, timeout=10.0):
            calls.append((url, payload))
            from pathlib import Path
            Path(payload["save_path"]).write_bytes(raw)
            return {"success": True}

        with mock.patch.object(hook_transport, "_post_json", side_effect=fake_post):
            data = await self.transport.download_image(ref["url"], ref["aeskey"])
        self.assertEqual(data, raw)
        self.assertEqual(len(calls), 1)
        url, payload = calls[0]
        self.assertEqual(url, "http://127.0.0.1:8888/api/cdn/vwork-image")
        self.assertEqual(payload["port"], 1273)
        self.assertEqual(payload["cdn_key"], IMAGE_CONTENT["cdn_key"])
        self.assertEqual(payload["aes_key"], IMAGE_CONTENT["aes_key"])
        self.assertEqual(payload["size"], 150130)
        self.assertEqual(payload["img_type"], 1)
        self.assertTrue(payload["save_path"].endswith(".bin"))

    async def test_download_person_image_calls_vperson_file_and_reads_file(self):
        ref = hook_transport._encode_image_ref(PERSON_IMAGE_CONTENT)
        raw = b"\xff\xd8\xff\xe0fake-person-jpeg"
        calls = []

        def fake_post(url, payload, timeout=10.0):
            calls.append((url, payload))
            from pathlib import Path
            Path(payload["save_path"]).write_bytes(raw)
            return {"success": True}

        with mock.patch.object(hook_transport, "_post_json", side_effect=fake_post):
            data = await self.transport.download_image(ref["url"], ref["aeskey"])
        self.assertEqual(data, raw)
        self.assertEqual(len(calls), 1)
        url, payload = calls[0]
        self.assertEqual(url, "http://127.0.0.1:8888/api/cdn/vperson-file")
        self.assertEqual(payload["port"], 1273)
        self.assertEqual(payload["url"], PERSON_IMAGE_CONTENT["url"])
        self.assertEqual(payload["auth_key"], PERSON_IMAGE_CONTENT["auth_key"])
        self.assertEqual(payload["aes_key"], PERSON_IMAGE_CONTENT["aes_key"])
        self.assertEqual(payload["size"], 20482)
        self.assertTrue(payload["save_path"].endswith(".bin"))
        self.assertNotIn("cdn_key", payload)

    async def test_download_image_rejects_bad_ref_and_missing_key(self):
        with self.assertRaises(LookupError):
            await self.transport.download_image("http://example.com/a.jpg")
        ref = hook_transport._encode_image_ref(IMAGE_CONTENT)
        with self.assertRaises(LookupError):
            await self.transport.download_image(ref["url"], "")
        with mock.patch.object(hook_transport, "_post_json", return_value={"success": False, "message": "x"}):
            with self.assertRaises(RuntimeError):
                await self.transport.download_image(ref["url"], ref["aeskey"])

    async def test_send_image_posts_message_image(self):
        from pathlib import Path
        with mock.patch.object(hook_transport, "_post_json", return_value={"success": True}) as post:
            await self.transport.send_image(GROUP_ID, b"\x89PNG\r\n\x1a\nimg", "a.png")
        post.assert_called_once()
        url, payload = post.call_args[0]
        self.assertEqual(url, "http://127.0.0.1:8888/api/message/image")
        self.assertEqual(payload["port"], 1273)
        self.assertEqual(payload["user_id"], f"R:{GROUP_ID}")
        self.assertTrue(payload["path"].endswith(".png"))
        self.assertTrue(Path(payload["path"]).exists())
        Path(payload["path"]).unlink()

        with mock.patch.object(hook_transport, "_post_json", return_value={"success": False, "message": "x"}):
            with self.assertRaises(RuntimeError):
                await self.transport.send_image(GROUP_ID, b"img", "b.jpg")
        with self.assertRaises(ValueError):
            await self.transport.send_image(GROUP_ID, b"", "c.jpg")

    async def test_accept_self_transport_delivers_own_message(self):
        transport = WxWorkHookTransport(
            api_base="http://127.0.0.1:8888",
            instance_port=1273,
            callback_host="127.0.0.1",
            callback_port=0,
            callback_path="/hook/events",
            accept_self=True,
        )
        transport.bind_gateway(self.gateway)
        await transport.start()
        try:
            port = transport._server.sockets[0].getsockname()[1]
            data = json.dumps(text_payload(is_self_msg=1, sender=SELF_USER, msg_id="4001"), ensure_ascii=False).encode("utf-8")

            def _send():
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/hook/events", data=data,
                    headers={"Content-Type": "application/json; charset=utf-8"}, method="POST",
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status

            self.assertEqual(await asyncio.to_thread(_send), 200)
            self.assertEqual([m["msg_id"] for m in self.gateway.messages], ["hook-4001"])
        finally:
            await transport.stop()

    async def test_start_requires_instance_port(self):
        transport = WxWorkHookTransport(instance_port=0, callback_port=0)
        with self.assertRaises(RuntimeError):
            await transport.start()


class GatewaySelectionTest(unittest.TestCase):
    def test_build_transport_hook(self):
        with mock.patch.object(config, "GATEWAY_TRANSPORT", "hook"), \
                mock.patch.object(config, "WECOM_HOOK_INSTANCE_PORT", 1273):
            transport = im_gateway.build_transport()
        self.assertIsInstance(transport, WxWorkHookTransport)
        self.assertEqual(transport.instance_port, 1273)


if __name__ == "__main__":
    unittest.main()
