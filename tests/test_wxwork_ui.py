# -*- coding: utf-8 -*-
"""UI 自动化底层通道测试：解析原语、尾部增量、只读发送、轮询管线与网关通道选择。"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

import config
from channels import im_gateway, ui_transport, wxwork_ui
from channels.wxwork_ui import ChatMessage, OcrLine
from ledger import group_registry


def line(text, x0, y0, x1, y1, score=0.9):
    return OcrLine(text=text, x0=x0, y0=y0, x1=x1, y1=y1, score=score)


REGISTRY = {
    "groups": [
        {
            "group_id": "ext_demo",
            "group_type": "external",
            "enabled": True,
            "purpose": "recharge_request",
            "chat_title": "充值需求测试群",
            "allow_senders": ["王小明"],
        },
        {
            "group_id": "ops_demo",
            "group_type": "internal",
            "enabled": True,
            "purpose": "publish_order",
            "chat_title": "内部发布群",
            "allow_senders": ["运营小李"],
        },
    ]
}


class NoiseAndTitleTest(unittest.TestCase):
    def test_filter_noise_drops_tall_watermark_and_low_score(self):
        lines = [
            line("充值账号ID：88001234", 350, 100, 560, 120, 0.92),
            line("陆文龙@易联文化9680", 352, 226, 507, 285, 0.85),  # 斜向水印，框高 59
            line("低置信度碎片", 350, 140, 460, 160, 0.3),
        ]
        clean = wxwork_ui.filter_noise(lines)
        self.assertEqual([item.text for item in clean], ["充值账号ID：88001234"])

    def test_filter_noise_keyword(self):
        lines = [
            line("正常正文", 350, 100, 440, 118, 0.9),
            line("LuWenLong", 350, 140, 440, 158, 0.9),
        ]
        clean = wxwork_ui.filter_noise(lines, watermark_keywords=["luwenlong"])
        self.assertEqual([item.text for item in clean], ["正常正文"])

    def test_merge_rows_merges_split_boxes_on_same_row(self):
        rows = wxwork_ui.merge_rows([
            line("查看", 591, 106, 625, 123),
            line("详情", 627, 106, 660, 123),
            line("下一行", 591, 140, 650, 157),
        ])
        self.assertEqual([row.text for row in rows], ["查看详情", "下一行"])
        self.assertEqual(rows[0].x0, 591)
        self.assertEqual(rows[0].x1, 660)

    def test_detect_title_and_match(self):
        layout = wxwork_ui.UiLayout.infer(1235, 740)
        lines = [
            line("群聊数据统计 12.15", 590, 100, 700, 117),
            line("充值需求测试群 (5)", 323, 27, 480, 50),
        ]
        self.assertEqual(wxwork_ui.detect_chat_title(lines, layout), "充值需求测试群 (5)")
        matched = wxwork_ui.match_chat_title(
            "充值需求测试群 (5)", [("ext_demo", "充值需求测试群"), ("ops_demo", "内部发布群")]
        )
        self.assertEqual(matched, ("ext_demo", "充值需求测试群"))
        self.assertIsNone(wxwork_ui.match_chat_title("别的群", [("ext_demo", "充值需求测试群")]))
        self.assertEqual(wxwork_ui.normalize_chat_title(" 内部发布群（12） "), "内部发布群")


class ParseChatAreaTest(unittest.TestCase):
    def setUp(self):
        self.layout = wxwork_ui.UiLayout.infer(1235, 740)

    def test_extracts_others_message_with_sender(self):
        lines = [
            line("充值需求测试群", 323, 27, 420, 50),
            line("9:53", 735, 70, 770, 88),
            line("王小明", 370, 100, 425, 117),
            line("充值账号ID：88001234", 370, 121, 560, 139),
            line("订单金额：1000", 370, 141, 500, 159),
            line("我自己发的消息", 1010, 180, 1150, 198),
            line("纯文本消息", 370, 240, 470, 258),
        ]
        messages = wxwork_ui.parse_chat_area(lines, self.layout)
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0].sender, "王小明")
        self.assertEqual(messages[0].text, "充值账号ID：88001234\n订单金额：1000")
        self.assertEqual(messages[1].sender, "")
        self.assertEqual(messages[1].text, "纯文本消息")

    def test_ignores_lines_outside_chat_area(self):
        lines = [
            line("会话列表里的文字", 120, 200, 280, 218),
            line("输入区草稿", 400, 650, 520, 668),
        ]
        self.assertEqual(wxwork_ui.parse_chat_area(lines, self.layout), [])


class ChatTailTrackerTest(unittest.TestCase):
    @staticmethod
    def _msg(sender, text, y=0):
        return ChatMessage(sender=sender, text=text, y0=y, y1=y + 18)

    def test_baseline_then_incremental(self):
        tracker = wxwork_ui.ChatTailTracker()
        a, b, c = self._msg("甲", "A"), self._msg("甲", "B"), self._msg("乙", "C")
        self.assertEqual(tracker.update("g1", [a]), [])
        self.assertEqual([m.text for m in tracker.update("g1", [a, b])], ["B"])
        self.assertEqual(tracker.update("g1", [a, b]), [])
        self.assertEqual([m.text for m in tracker.update("g1", [a, b, c])], ["C"])

    def test_identical_repeat_is_reported_once(self):
        tracker = wxwork_ui.ChatTailTracker()
        first = self._msg("甲", "收到")
        self.assertEqual(tracker.update("g1", [first]), [])
        second = self._msg("甲", "收到")
        self.assertEqual(tracker.update("g1", [first, second]), [])

    def test_scroll_replay_does_not_reemit(self):
        tracker = wxwork_ui.ChatTailTracker()
        x, a, b = self._msg("甲", "旧1"), self._msg("甲", "旧2"), self._msg("甲", "旧3")
        self.assertEqual(tracker.update("g1", [x, a, b]), [])
        self.assertEqual(tracker.update("g1", [a, b]), [])
        # 滚回顶部看到更早的消息：均已在基线里，不得重复上报
        self.assertEqual(tracker.update("g1", [x, a, b]), [])

    def test_groups_are_independent(self):
        tracker = wxwork_ui.ChatTailTracker()
        m1, m2 = self._msg("甲", "A"), self._msg("乙", "B")
        self.assertEqual(tracker.update("g1", [m1]), [])
        self.assertEqual(tracker.update("g2", [m2]), [])
        self.assertEqual([m.text for m in tracker.update("g1", [m1, self._msg("甲", "A2")])], ["A2"])


class UnifiedMessageTest(unittest.TestCase):
    def test_mention_detection_and_fields(self):
        original = config.RPA_BOT_ACCOUNT_ID
        config.RPA_BOT_ACCOUNT_ID = "渠道充值-小易"
        try:
            group = {"group_id": "ext_demo", "group_type": "external"}
            message = wxwork_ui.build_unified_message(
                group, "王小明", "@渠道充值-小易 充值账号ID：88001234",
                "ui-ext_demo-1", bot_names=["渠道充值-小易"],
            )
            self.assertEqual(message["channel"], "wecom-ui")
            self.assertEqual(message["group_id"], "ext_demo")
            self.assertEqual(message["sender_id"], "王小明")
            self.assertEqual(message["mention_ids"], ["渠道充值-小易"])
            self.assertEqual(message["msg_id"], "ui-ext_demo-1")
            plain = wxwork_ui.build_unified_message(group, "王小明", "普通消息", "ui-ext_demo-2",
                                                    bot_names=["渠道充值-小易"])
            self.assertEqual(plain["mention_ids"], [])
        finally:
            config.RPA_BOT_ACCOUNT_ID = original


class UiTransportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.registry_path = self.dir / "group_registry.json"
        self.registry_path.write_text(json.dumps(REGISTRY, ensure_ascii=False), encoding="utf-8")
        self.orig_registry = config.GROUP_REGISTRY_PATH
        self.orig_transport = config.GATEWAY_TRANSPORT
        self.orig_token = config.RPA_TOKEN
        self.orig_bot = config.RPA_BOT_ACCOUNT_ID
        self.orig_poll = config.WECOM_UI_POLL_INTERVAL
        self.orig_allow = config.WECOM_UI_ALLOW_INPUT
        config.GROUP_REGISTRY_PATH = str(self.registry_path)
        self.dryrun = self.dir / "dryrun.jsonl"

    def tearDown(self):
        config.GROUP_REGISTRY_PATH = self.orig_registry
        config.GATEWAY_TRANSPORT = self.orig_transport
        config.RPA_TOKEN = self.orig_token
        config.RPA_BOT_ACCOUNT_ID = self.orig_bot
        config.WECOM_UI_POLL_INTERVAL = self.orig_poll
        config.WECOM_UI_ALLOW_INPUT = self.orig_allow
        self.tmp.cleanup()

    def test_readonly_send_records_without_input(self):
        transport = ui_transport.WxWorkUiTransport(poll_interval=1.0, allow_input=False)
        self.assertEqual(transport._chat_title("ext_demo"), "充值需求测试群")
        with mock.patch.object(ui_transport, "_DRY_RUN_LOG", self.dryrun), \
                mock.patch.object(wxwork_ui, "send_text_now") as send_now:
            asyncio.run(transport.send_text("ext_demo", "已登记台账 LD-1"))
            send_now.assert_not_called()
        record = json.loads(self.dryrun.read_text(encoding="utf-8").strip())
        self.assertEqual(record["group_id"], "ext_demo")
        self.assertEqual(record["chat_title"], "充值需求测试群")
        self.assertEqual(record["content"], "已登记台账 LD-1")

    def test_unknown_group_or_missing_title_rejected(self):
        transport = ui_transport.WxWorkUiTransport(allow_input=False)
        with self.assertRaises(ValueError):
            asyncio.run(transport.send_text("no_such_group", "x"))

    def test_image_operations_not_implemented(self):
        transport = ui_transport.WxWorkUiTransport(allow_input=False)
        with self.assertRaises(NotImplementedError):
            asyncio.run(transport.send_image("ext_demo", b"123", "a.png"))
        with self.assertRaises(LookupError):
            asyncio.run(transport.download_image("ui://image/1"))

    def test_allow_input_send_calls_ui_layer(self):
        transport = ui_transport.WxWorkUiTransport(allow_input=True)
        fake_window = wxwork_ui.WecomWindow(hwnd=1, left=0, top=0, width=1235, height=740)
        with mock.patch.object(wxwork_ui, "find_main_window", return_value=fake_window), \
                mock.patch.object(wxwork_ui, "send_text_now", return_value=True) as send_now:
            asyncio.run(transport.send_text("ops_demo", "发布内容"))
        send_now.assert_called_once()
        args = send_now.call_args[0]
        self.assertEqual(args[1], "内部发布群")
        self.assertEqual(args[2], "发布内容")

    def test_poll_once_emits_unified_message_and_skips_unchanged_frame(self):
        transport = ui_transport.WxWorkUiTransport(
            poll_interval=1.0, allow_input=False, bot_names=["渠道充值-小易"],
            watermark_keywords=[],
        )
        fake_window = wxwork_ui.WecomWindow(hwnd=1, left=0, top=0, width=1235, height=740)
        layout = wxwork_ui.UiLayout.infer(1235, 740)
        image = Image.new("RGB", (layout.width, layout.height), (245, 245, 245))
        ocr_lines = [
            line("充值需求测试群", 323, 27, 430, 50),
            line("王小明", 370, 100, 425, 117),
            line("@渠道充值-小易 充值账号ID：88001234", 370, 121, 640, 139),
        ]
        emitted = []

        class FakeGateway:
            async def emit_inbound(self, message):
                emitted.append(message)
                return True

        async def run():
            transport._gateway = FakeGateway()
            transport._loop = asyncio.get_running_loop()
            with mock.patch.object(wxwork_ui, "find_main_window", return_value=fake_window), \
                    mock.patch.object(wxwork_ui, "capture_window", return_value=image), \
                    mock.patch.object(wxwork_ui, "ocr_image", return_value=ocr_lines) as ocr:
                await asyncio.to_thread(transport._poll_once)
                await asyncio.to_thread(transport._poll_once)  # 画面未变，跳过 OCR
                return ocr.call_count

        original_bot = config.RPA_BOT_ACCOUNT_ID
        config.RPA_BOT_ACCOUNT_ID = "渠道充值-小易"
        try:
            ocr_calls = asyncio.run(run())
        finally:
            config.RPA_BOT_ACCOUNT_ID = original_bot
        self.assertEqual(ocr_calls, 1)
        # 首次看到该会话只建立基线，不上报历史消息
        self.assertEqual(emitted, [])

    def test_poll_once_reports_only_new_tail(self):
        transport = ui_transport.WxWorkUiTransport(
            poll_interval=1.0, allow_input=False, bot_names=["渠道充值-小易"],
            watermark_keywords=[],
        )
        fake_window = wxwork_ui.WecomWindow(hwnd=1, left=0, top=0, width=1235, height=740)
        layout = wxwork_ui.UiLayout.infer(1235, 740)
        image = Image.new("RGB", (layout.width, layout.height), (245, 245, 245))
        base_lines = [
            line("充值需求测试群", 323, 27, 430, 50),
            line("王小明", 370, 100, 425, 117),
            line("先到的旧需求", 370, 121, 520, 139),
        ]
        new_lines = base_lines + [
            line("王小明", 370, 160, 425, 177),
            line("@渠道充值-小易 充值账号ID：88001234", 370, 180, 640, 198),
        ]
        emitted = []

        class FakeGateway:
            async def emit_inbound(self, message):
                emitted.append(message)
                return True

        frames = iter([base_lines, new_lines])

        async def run():
            transport._gateway = FakeGateway()
            transport._loop = asyncio.get_running_loop()
            with mock.patch.object(wxwork_ui, "find_main_window", return_value=fake_window), \
                    mock.patch.object(wxwork_ui, "capture_window", return_value=image), \
                    mock.patch.object(wxwork_ui, "ocr_image", side_effect=lambda *a, **k: next(frames)):
                await asyncio.to_thread(transport._poll_once)
                transport._last_frame_key = None  # 模拟下一帧画面变化
                await asyncio.to_thread(transport._poll_once)

        original_bot = config.RPA_BOT_ACCOUNT_ID
        config.RPA_BOT_ACCOUNT_ID = "渠道充值-小易"
        try:
            asyncio.run(run())
        finally:
            config.RPA_BOT_ACCOUNT_ID = original_bot
        self.assertEqual(len(emitted), 1)
        message = emitted[0]
        self.assertEqual(message["group_id"], "ext_demo")
        self.assertEqual(message["group_type"], "external")
        self.assertEqual(message["sender_id"], "王小明")
        self.assertEqual(message["mention_ids"], ["渠道充值-小易"])
        self.assertIn("充值账号ID：88001234", message["content"])
        self.assertTrue(message["msg_id"].startswith("ui-ext_demo-"))


class GatewayTransportSelectionTest(unittest.TestCase):
    def setUp(self):
        self.orig = (config.GATEWAY_TRANSPORT, config.RPA_TOKEN, config.RPA_BOT_ACCOUNT_ID)
        config.RPA_TOKEN = "test-token"
        config.RPA_BOT_ACCOUNT_ID = "bot-a"

    def tearDown(self):
        config.GATEWAY_TRANSPORT, config.RPA_TOKEN, config.RPA_BOT_ACCOUNT_ID = self.orig

    def test_select_ui_transport(self):
        config.GATEWAY_TRANSPORT = "ui"
        gateway = im_gateway.build_gateway()
        self.assertIsInstance(gateway.transport, ui_transport.WxWorkUiTransport)

    def test_select_sim_transport(self):
        config.GATEWAY_TRANSPORT = "sim"
        gateway = im_gateway.build_gateway()
        self.assertIsInstance(gateway.transport, im_gateway.SimulatedWecomTransport)

    def test_unknown_transport_rejected(self):
        config.GATEWAY_TRANSPORT = "nope"
        with self.assertRaises(RuntimeError):
            im_gateway.build_gateway()


if __name__ == "__main__":
    unittest.main()
