# -*- coding: utf-8 -*-
"""外部群“文字模板 + 紧随其后的打款截图”合并登记测试。

企微里文字与图片是两条独立消息：模板先到、截图紧随其后。声明了收款金额的模板会先挂起，
等待同一发送者在同群补发的图片，窗口结束后一起登记。
"""
import asyncio
import unittest

import handlers.recharge as recharge_handler
from handlers import common as handler_common

TEXT = """客户名称：翡翠王朝
充值账号ID：86389816
充值金额：10000
收款金额：10000
对客政策：0%"""

NATURAL_TEXT = """知予慕禾
千川账户ID：1883278207191067
充值20,000.00币"""


def make_msg(content="", images=None, sender="u-ext", group="g-ext", msg_id="m"):
    return {
        "channel": "wecom-hook",
        "group_id": group,
        "group_type": "external",
        "sender_id": sender,
        "sender_name": "",
        "mention_ids": ["bot"],
        "msg_id": msg_id,
        "content": content,
        "images": images or [],
        "timestamp": "2026-12-18 17:30:00",
    }


def img_msg(index=0, **kwargs):
    return make_msg(images=[{"url": f"wecom-cdn:ref{index}", "aeskey": "k"}], **kwargs)


class RechargeImageCollectTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.captured = []
        self.replies = []
        self._orig_register = recharge_handler._register_requests
        self._orig_reply = handler_common._reply_text
        self._orig_waits = (
            recharge_handler._IMAGE_COLLECT_FIRST_WAIT,
            recharge_handler._IMAGE_COLLECT_QUIET_GAP,
            recharge_handler._IMAGE_COLLECT_HARD_CAP,
        )
        recharge_handler._IMAGE_COLLECT_FIRST_WAIT = 0.3
        recharge_handler._IMAGE_COLLECT_QUIET_GAP = 0.1
        recharge_handler._IMAGE_COLLECT_HARD_CAP = 1.0
        recharge_handler._pending_recharge.clear()

        async def fake_register(msg, sender_id, text, image_infos=None):
            self.captured.append({
                "msg": msg,
                "sender_id": sender_id,
                "text": text,
                "images": list(image_infos or []),
            })

        async def fake_reply(msg, content):
            self.replies.append(content)

        recharge_handler._register_requests = fake_register
        handler_common._reply_text = fake_reply

    async def asyncTearDown(self):
        for pending in list(recharge_handler._pending_recharge.values()):
            pending["task"].cancel()
        recharge_handler._pending_recharge.clear()
        recharge_handler._register_requests = self._orig_register
        handler_common._reply_text = self._orig_reply
        (
            recharge_handler._IMAGE_COLLECT_FIRST_WAIT,
            recharge_handler._IMAGE_COLLECT_QUIET_GAP,
            recharge_handler._IMAGE_COLLECT_HARD_CAP,
        ) = self._orig_waits

    async def _wait_captured(self, count=1, timeout=2.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while len(self.captured) < count and loop.time() < deadline:
            await asyncio.sleep(0.01)
        return len(self.captured) >= count

    async def test_template_then_image_registers_with_image(self):
        await recharge_handler._process_recharge_group(make_msg(content=TEXT, msg_id="t1"))
        self.assertEqual(self.captured, [])
        await asyncio.sleep(0.05)
        await recharge_handler._process_recharge_group(img_msg(0, msg_id="i1"))
        self.assertTrue(await self._wait_captured())
        self.assertEqual(self.captured[0]["sender_id"], "u-ext")
        self.assertEqual(len(self.captured[0]["images"]), 1)
        self.assertEqual(self.captured[0]["images"][0]["url"], "wecom-cdn:ref0")
        self.assertIn("86389816", self.captured[0]["text"])
        self.assertEqual(recharge_handler._pending_recharge, {})

    async def test_template_without_image_registers_after_first_wait(self):
        await recharge_handler._process_recharge_group(make_msg(content=TEXT, msg_id="t2"))
        self.assertTrue(await self._wait_captured())
        self.assertEqual(self.captured[0]["images"], [])

    async def test_multiple_images_all_attach_before_quiet_gap(self):
        await recharge_handler._process_recharge_group(make_msg(content=TEXT, msg_id="t3"))
        await asyncio.sleep(0.05)
        await recharge_handler._process_recharge_group(img_msg(0, msg_id="i2"))
        await asyncio.sleep(0.04)
        await recharge_handler._process_recharge_group(img_msg(1, msg_id="i3"))
        self.assertTrue(await self._wait_captured())
        self.assertEqual(
            [item["url"] for item in self.captured[0]["images"]],
            ["wecom-cdn:ref0", "wecom-cdn:ref1"],
        )

    async def test_image_without_pending_replies_hint(self):
        await recharge_handler._process_recharge_group(img_msg(0, msg_id="i4"))
        self.assertEqual(self.captured, [])
        self.assertEqual(len(self.replies), 1)
        self.assertIn("仅收到图片", self.replies[0])

    async def test_new_template_supersedes_pending(self):
        await recharge_handler._process_recharge_group(make_msg(content=TEXT, msg_id="t4"))
        await asyncio.sleep(0.02)
        await recharge_handler._process_recharge_group(make_msg(content=TEXT + "\n备注：第二版", msg_id="t5"))
        await recharge_handler._process_recharge_group(img_msg(0, msg_id="i5"))
        self.assertTrue(await self._wait_captured())
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.captured), 1)
        self.assertIn("第二版", self.captured[0]["text"])
        self.assertEqual(len(self.captured[0]["images"]), 1)

    async def test_natural_message_then_image_registers_with_image(self):
        await recharge_handler._process_recharge_group(make_msg(content=NATURAL_TEXT, msg_id="n1"))
        self.assertEqual(self.captured, [])
        await asyncio.sleep(0.05)
        await recharge_handler._process_recharge_group(img_msg(0, msg_id="n2"))
        self.assertTrue(await self._wait_captured())
        self.assertEqual(len(self.captured[0]["images"]), 1)
        self.assertIn("1883278207191067", self.captured[0]["text"])

    async def test_natural_message_without_image_registers_after_wait(self):
        await recharge_handler._process_recharge_group(make_msg(content=NATURAL_TEXT, msg_id="n3"))
        self.assertTrue(await self._wait_captured())
        self.assertEqual(self.captured[0]["images"], [])

    async def test_image_from_other_sender_not_attached(self):
        await recharge_handler._process_recharge_group(make_msg(content=TEXT, msg_id="t6"))
        await asyncio.sleep(0.05)
        await recharge_handler._process_recharge_group(img_msg(0, sender="u-other", msg_id="i6"))
        self.assertTrue(await self._wait_captured())
        self.assertEqual(self.captured[0]["images"], [])
        self.assertEqual(len(self.replies), 1)
        self.assertIn("仅收到图片", self.replies[0])


if __name__ == "__main__":
    unittest.main()
