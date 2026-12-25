# -*- coding: utf-8 -*-
"""SOP 补齐回归：政策历史回填、结构化充值单、回执核验与外部群通知。"""
import asyncio
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

os.environ["LOG_TO_FILE"] = "false"

import config
import main
from core import im_channel
from handlers import common as handler_common
from handlers import publish as publish_handler
from ledger import excel_store, notify_store, receipt_verify
from recharge import charge_publish, image_fields, recharge_request

BOT_ID = "bot-account"
EXT_GROUP = "ext-recharge-group"
EXT_SENDER = "ext-sender-1"
OPS_GROUP = "ops-publish-group"
OPS_SENDER = "ops-sender-1"

RECEIPT_OCR_5 = """资金账户记录
2026-11-01 12:32:26
连云港江禾月商贸有限公司
91071050
子账号
gdt-t-33-83538817-91071050-215699540678-94
服务商转账(转出)
支出
9,900.00
转账
资金账户记录
2026-11-01 12:25:11
连云港江禾月商贸有限公司
94208478
子账号
gdt-t-33-83538817-94208478-215699107060-19
服务商转账(转出)
支出
9,900.00
转账
资金账户记录
2026-11-01 12:24:52
连云港江禾月商贸有限公司
91431030
子账号
gdt-t-33-83538817-91431030-215699088392-29
服务商转账(转出)
支出
9,900.00
转账
资金账户记录
2026-11-01 12:24:39
连云港江禾月商贸有限公司
91431017
子账号
gdt-t-33-83538817-91431017-215699066353-83
服务商转账(转出)
支出
19,800.00
转账
资金账户记录
2026-11-01 12:07:09
连云港江禾月商贸有限公司
91932114
子账号
gdt-t-33-83538817-91932114-215698021462-54
服务商转账(转出)
支出
29,700.00
转账"""


def make_entry(account_id: str, coin: str, **overrides) -> dict:
    entry = {
        "order_date": "2026-11-01",
        "platform": "ADQ",
        "channel_port": "云赢内循环",
        "customer_name": "一盏灯",
        "entity_name": "连云港江禾月商贸有限公司",
        "account_id": account_id,
        "customer_policy": "1.085",
        "order_amount_cash": str((Decimal(coin) / Decimal("1.085")).quantize(Decimal("0.01"))),
        "recharge_amount_coin": coin,
        "outbound_payment_amount": str((Decimal(coin) / Decimal("1.035")).quantize(Decimal("0.01"))),
        "service_fee_amount": "0.00",
        "ticket_no": "渠道",
        "internal_policy": "1.035",
        "received_amount": "",
        "received_at": "",
        "payer": "",
        "paying_entity": "",
        "remark": "",
        "created_at": "2026-11-01 09:00:00",
    }
    entry.update(overrides)
    return entry


class _FakeChannel(im_channel.IMChannel):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.replies: list[str] = []
        self.images: list[tuple[str, str]] = []
        self.fail_groups: set[str] = set()
        self.fail_structured = False

    async def on_message(self, handler) -> None:
        return None

    async def send_text(self, group_id, text, mention_ids=None) -> None:
        if group_id in self.fail_groups:
            raise RuntimeError("send_text failed")
        if self.fail_structured and text.startswith("【充值】"):
            raise RuntimeError("structured send failed")
        self.sent.append((group_id, text))
        self.replies.append(text)

    async def send_image(self, group_id, image_path) -> None:
        if group_id in self.fail_groups:
            raise RuntimeError("send_image failed")
        self.images.append((group_id, image_path))

    async def download_image(self, url, aeskey=None) -> bytes:
        return b"fake-image"


class SopUpgradeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_xlsx = config.LEDGER_XLSX_PATH
        self._orig_webhook = config.SMARTSHEET_WEBHOOK_URL
        self._orig_registry = config.GROUP_REGISTRY_PATH
        self._orig_bot_id = config.RPA_BOT_ACCOUNT_ID
        self._orig_publish_group = config.RPA_PUBLISH_GROUP_ID
        self._orig_channel = handler_common.get_channel()
        self._orig_sheet_dirty = handler_common._smartsheet_dirty
        self._orig_image_texts = handler_common._image_texts
        self._orig_seen = main._seen_msg_ids.copy()
        main._seen_msg_ids.clear()
        publish_handler._pending_publish_accounts.clear()
        config.LEDGER_XLSX_PATH = os.path.join(self._tmp.name, "sop.xlsx")
        config.SMARTSHEET_WEBHOOK_URL = ""
        config.RPA_BOT_ACCOUNT_ID = BOT_ID
        config.RPA_PUBLISH_GROUP_ID = ""
        registry_path = os.path.join(self._tmp.name, "groups.json")
        Path(registry_path).write_text(
            json.dumps(
                {
                    "groups": [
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
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        config.GROUP_REGISTRY_PATH = registry_path
        excel_store.ensure_workbook()
        self.channel = _FakeChannel()
        handler_common.set_channel(self.channel)
        self._seq = 0
        for account_id, customer, entity in [
            ("91071050", "一盏灯", "连云港江禾月商贸有限公司"),
            ("77777777", "一盏灯", "连云港江禾月商贸有限公司"),
            ("86389816", "翡翠王朝", "云南翡翠王朝网络科技有限公司"),
            ("91932114", "一盏灯", "连云港江禾月商贸有限公司"),
            ("91431017", "一盏灯", "连云港江禾月商贸有限公司"),
            ("91431030", "一盏灯", "连云港江禾月商贸有限公司"),
            ("94208478", "一盏灯", "连云港江禾月商贸有限公司"),
        ]:
            excel_store.upsert_customer_account(account_id, customer, entity, source="种子")

    def tearDown(self) -> None:
        config.LEDGER_XLSX_PATH = self._orig_xlsx
        config.SMARTSHEET_WEBHOOK_URL = self._orig_webhook
        config.GROUP_REGISTRY_PATH = self._orig_registry
        config.RPA_BOT_ACCOUNT_ID = self._orig_bot_id
        config.RPA_PUBLISH_GROUP_ID = self._orig_publish_group
        handler_common.set_channel(self._orig_channel)
        handler_common._smartsheet_dirty = self._orig_sheet_dirty
        handler_common._image_texts = self._orig_image_texts
        main._seen_msg_ids.clear()
        main._seen_msg_ids.update(self._orig_seen)
        self._tmp.cleanup()

    def _msg(self, text: str, sender: str = EXT_SENDER, group: str = EXT_GROUP,
             images: list[dict] | None = None) -> dict:
        self._seq += 1
        return im_channel.normalize_message({
            "channel": "wecom-rpa",
            "group_id": group,
            "group_type": "external" if group == EXT_GROUP else "internal",
            "sender_id": sender,
            "sender_name": "测试",
            "mention_ids": [BOT_ID],
            "msg_id": f"sop-msg-{self._seq}",
            "content": text,
            "images": images or [],
            "timestamp": "2026-12-22 10:00:00",
        })

    def _send(self, text: str, **kwargs) -> None:
        asyncio.run(main.handle_im_message(self._msg(text, **kwargs)))

    def _last_reply(self, group: str) -> str:
        return [text for gid, text in self.channel.sent if gid == group][-1]

    def _send_images(self, texts: list[str], paths: list[str], **kwargs) -> None:
        images = [{"url": f"fake-{i}", "aeskey": ""} for i in range(len(texts))]

        async def fake_image_texts(msg, image_infos):
            return handler_common.ImageTexts(texts, paths)

        handler_common._image_texts = fake_image_texts
        try:
            asyncio.run(main.handle_im_message(self._msg("", images=images, **kwargs)))
        finally:
            handler_common._image_texts = self._orig_image_texts

    # ---------- 模块 A：政策历史回填 ----------

    def test_policy_history_autofills_and_skips_pending_row(self) -> None:
        excel_store.append_entries([
            make_entry("91071050", "20000", customer_policy="1.085", internal_policy="1.035"),
            make_entry("91071050", "9900", customer_policy="待确认", internal_policy=""),
        ])
        message = """客户名称：一盏灯
投放平台：ADQ
充值账号ID：91071050
充值金额：20000"""
        self._send(message)
        reply = self._last_reply(EXT_GROUP)
        self.assertEqual(reply, "已登记台账")
        self.assertIn("自动核算未通过", self._last_reply(OPS_GROUP))
        entries = excel_store.list_entries()
        latest = entries[-1]
        self.assertEqual(latest["customer_policy"], "1.085")
        self.assertEqual(latest["internal_policy"], "1.035")
        self.assertEqual(latest["order_amount_cash"], "18433.18")
        self.assertEqual(latest["outbound_payment_amount"], "19323.67")
        self.assertEqual(latest["source_group_id"], EXT_GROUP)
        self.assertEqual(latest["requester"], EXT_SENDER)

    def test_policy_conflict_history_wins_and_warns(self) -> None:
        excel_store.append_entries([make_entry("91071050", "20000")])
        text = """客户名称：一盏灯
投放平台：ADQ
充值账号ID：91071050
充值金额：1085
对客政策：5%
对内政策：2%"""
        requests = recharge_request.parse_requests(text)
        recharge_request.resolve_customers(requests)
        recharge_request.apply_ledger_policies(requests)
        request = requests[0]
        self.assertEqual(request.policy_value, "1.085")
        self.assertEqual(request.internal_policy_value, "1.035")
        self.assertTrue(any("台账历史" in warning for warning in request.warnings))
        self.assertEqual(request.order_amount_cash, Decimal("1000.00"))
        self.assertEqual(request.outbound_payment_amount, Decimal("1048.31"))

    def test_new_account_policy_pending_then_ops_fill_and_backfill(self) -> None:
        self._send("""渠道合作方：云赢内循环
客户名称：一盏灯
投放平台：ADQ
充值账号ID：77777777
充值金额：10850""")
        self.assertEqual(self._last_reply(EXT_GROUP), "已登记台账")
        self.assertIn("自动核算未通过", self._last_reply(OPS_GROUP))
        entry = excel_store.list_entries()[-1]
        self.assertEqual(entry["customer_policy"], "待确认")
        self.assertEqual(entry["internal_policy"], "")
        self.assertEqual(entry["order_amount_cash"], "")
        self.assertEqual(entry["outbound_payment_amount"], "")
        self.assertEqual(entry["workflow_status"], "")
        # 运营在台账补充政策后，后台复查自动补算并发布，无需发任何指令
        excel_store.update_entry(entry["entry_id"], {
            "customer_policy": "1.085", "internal_policy": "1.035",
        })
        self.assertTrue(asyncio.run(publish_handler.flush_pending_publish()))
        texts = [text for _group, text in self.channel.sent if _group == OPS_GROUP]
        self.assertTrue(any("【充值】" in text and "充值金额：10850" in text for text in texts))
        saved = excel_store.list_entries()[-1]
        self.assertEqual(saved["order_amount_cash"], "10000.00")
        self.assertEqual(saved["outbound_payment_amount"], "10483.09")
        self.assertEqual(saved["workflow_status"], "已发布")
        self.assertFalse(publish_handler.has_pending_publish())

    # ---------- 模块 B：结构化充值单 ----------

    def test_structured_order_matches_sample_and_groups(self) -> None:
        rows = [
            make_entry("91932114", "29700", received_amount="30000.00",
                       payment_images="C:/img/a.png|C:/img/a.png", entry_id="LD-1"),
            make_entry("91431017", "19800", payment_images="C:/img/a.png", entry_id="LD-2"),
            make_entry("91431030", "9900", entry_id="LD-3"),
            make_entry("91071050", "9900", entry_id="LD-4"),
            make_entry("94208478", "9900", received_amount="50000.00", entry_id="LD-5"),
        ]
        groups = charge_publish.build_publish_groups(
            [charge_publish.audit_entry(row) for row in rows]
        )
        self.assertEqual(len(groups), 1)
        expected = "\n".join([
            "【充值】",
            "渠道合作方：云赢内循环",
            "客户名称：一盏灯",
            "收款金额：80000",
            "充值金额：79200",
            "充值账号ID：",
            "91932114        29700",
            "91431017        19800",
            "91431030        9900",
            "91071050        9900",
            "94208478        9900",
            "",
            "对客政策：8.5%",
            "打款截图：",
        ])
        self.assertEqual(groups[0]["text"], expected)
        self.assertEqual(groups[0]["payment_images"], ["C:/img/a.png"])
        self.assertEqual(groups[0]["entry_ids"], ["LD-1", "LD-2", "LD-3", "LD-4", "LD-5"])

        # 不同客户/对客政策拆单；无到款/无截图时对应行自然省略
        other = make_entry("86389816", "10000", channel_port="福建云赢", customer_name="翡翠王朝",
                           customer_policy="1", internal_policy="1.005",
                           order_amount_cash="10000.00", outbound_payment_amount="9950.25",
                           entry_id="LD-6")
        split = charge_publish.build_publish_groups([
            charge_publish.audit_entry(rows[0]),
            charge_publish.audit_entry(other),
        ])
        self.assertEqual(len(split), 2)
        self.assertNotIn("收款金额", split[1]["text"])
        self.assertNotIn("打款截图", split[1]["text"])
        self.assertIn("对客政策：0%", split[1]["text"])

    def test_publish_sends_images_to_internal_group_and_marks_after_success(self) -> None:
        image_path = Path(self._tmp.name) / "payment.png"
        image_path.write_bytes(b"png")
        saved = excel_store.append_entries([
            make_entry("86389816", "10000", channel_port="福建云赢", customer_name="翡翠王朝",
                       customer_policy="1", internal_policy="1.005",
                       order_amount_cash="10000.00", outbound_payment_amount="9950.25",
                       payment_images=str(image_path), source_group_id=EXT_GROUP),
        ])
        publish_handler.mark_pending_publish(["86389816"])
        self.assertTrue(asyncio.run(publish_handler.flush_pending_publish()))
        self.assertEqual(self.channel.sent[0][0], OPS_GROUP)
        self.assertIn("【充值】", self.channel.sent[0][1])
        self.assertIn("打款截图：", self.channel.sent[0][1])
        self.assertIn((OPS_GROUP, str(image_path)), self.channel.images)
        self.assertEqual(excel_store.list_entries()[0]["workflow_status"], "已发布")
        self.assertEqual(saved[0]["entry_id"], excel_store.list_entries()[0]["entry_id"])

    def test_publish_failure_keeps_status_unpublished(self) -> None:
        excel_store.append_entries([
            make_entry("86389816", "10000", channel_port="福建云赢", customer_name="翡翠王朝",
                       customer_policy="1", internal_policy="1.005",
                       order_amount_cash="10000.00", outbound_payment_amount="9950.25"),
        ])
        self.channel.fail_structured = True
        publish_handler.mark_pending_publish(["86389816"])
        self.assertFalse(asyncio.run(publish_handler.flush_pending_publish()))
        self.assertEqual(excel_store.list_entries()[0]["workflow_status"], "")
        self.assertTrue(publish_handler.has_pending_publish())

    # ---------- 模块 C：回执核验 ----------

    def test_receipt_ocr_fixture_parses_and_verifies(self) -> None:
        records = image_fields.parse_receipt_records(RECEIPT_OCR_5)
        self.assertEqual(len(records), 5)
        by_account = {record["account_id"]: record for record in records}
        self.assertEqual(by_account["91932114"]["amount"], "29700.00")
        self.assertEqual(by_account["91431017"]["amount"], "19800.00")
        self.assertEqual(by_account["91071050"]["amount"], "9900.00")
        self.assertTrue(all(record["direction"] == "支出" for record in records))
        self.assertTrue(all(record["company"] == "连云港江禾月商贸有限公司" for record in records))
        saved = excel_store.append_entries([
            make_entry("91932114", "29700"),
            make_entry("91431017", "19800"),
            make_entry("91431030", "9900"),
            make_entry("91071050", "9900"),
            make_entry("94208478", "9900"),
        ])
        excel_store.mark_status([row["entry_id"] for row in saved], "已发布")
        ok, matched, issues = receipt_verify.verify_receipt_records(
            records, excel_store.list_entries()
        )
        self.assertTrue(ok, issues)
        self.assertEqual(len(matched), 5)

    def test_receipt_prefers_unverified_and_blocks_all_verified(self) -> None:
        old = make_entry("91071050", "9900", received_amount="")
        new = make_entry("91071050", "9900", received_amount="")
        saved = excel_store.append_entries([old, new])
        excel_store.mark_status([saved[0]["entry_id"]], "已复核")
        excel_store.mark_status([saved[1]["entry_id"]], "已发布")
        records = image_fields.parse_receipt_records(RECEIPT_OCR_5)
        record = next(rec for rec in records if rec["account_id"] == "91071050")
        ok, matched, issues = receipt_verify.verify_receipt_records(
            [record], excel_store.list_entries()
        )
        self.assertTrue(ok, issues)
        self.assertEqual(matched[0][1]["entry_id"], saved[1]["entry_id"])
        # 全部已复核时明确拒绝，避免重复核验/重复通知
        excel_store.mark_status([saved[1]["entry_id"]], "已复核")
        ok2, _matched2, issues2 = receipt_verify.verify_receipt_records(
            [record], excel_store.list_entries()
        )
        self.assertFalse(ok2)
        self.assertTrue(any("已复核" in issue for issue in issues2))

    # ---------- 模块 D：外部群通知 ----------

    def _receipt_text(self, account_id: str, amount: str, company: str, account_name: str) -> str:
        return f"""资金账户记录
2026-12-22 10:05:00
{company}
{account_id}
子账号
gdt-t-33-123456-{account_id}-215699540678-94
服务商转账(转出)
支出
{amount}"""

    def test_verify_success_notifies_external_group_with_receipt_image(self) -> None:
        receipt_img = Path(self._tmp.name) / "receipt.png"
        receipt_img.write_bytes(b"receipt-png")
        saved = excel_store.append_entries([
            make_entry("86389816", "10000", channel_port="福建云赢", customer_name="翡翠王朝",
                       entity_name="云南翡翠王朝网络科技有限公司",
                       customer_policy="1", internal_policy="1.005",
                       order_amount_cash="10000.00", outbound_payment_amount="9950.25",
                       source_group_id=EXT_GROUP, requester=EXT_SENDER),
        ])
        excel_store.mark_status([saved[0]["entry_id"]], "已发布")
        receipt = self._receipt_text("86389816", "10,000.00", "云南翡翠王朝网络科技有限公司", "翡翠王朝")
        self._send_images([receipt], [str(receipt_img)], sender=OPS_SENDER, group=OPS_GROUP)
        self.assertEqual(self.channel.images, [(EXT_GROUP, str(receipt_img))])
        notices = [text for group, text in self.channel.sent if group == EXT_GROUP]
        self.assertEqual(len(notices), 1)
        self.assertIn("【充值完成通知】", notices[0])
        self.assertIn("翡翠王朝", notices[0])
        self.assertIn("86389816", notices[0])
        self.assertIn("10000", notices[0])
        self.assertIn("回执截图见下方", notices[0])
        reply = self.channel.replies[-1]
        self.assertIn("核验金额、账户无误", reply)
        self.assertIn("已通知外部群（1 条）", reply)
        updated = excel_store.list_entries()[0]
        self.assertEqual(updated["workflow_status"], "已复核")
        self.assertTrue(updated["notified_at"])

    def test_notify_failure_queues_and_flush_retries(self) -> None:
        receipt_img = Path(self._tmp.name) / "receipt2.png"
        receipt_img.write_bytes(b"receipt-png")
        saved = excel_store.append_entries([
            make_entry("86389816", "10000", channel_port="福建云赢", customer_name="翡翠王朝",
                       entity_name="云南翡翠王朝网络科技有限公司",
                       customer_policy="1", internal_policy="1.005",
                       order_amount_cash="10000.00", outbound_payment_amount="9950.25",
                       source_group_id=EXT_GROUP, requester=EXT_SENDER),
        ])
        excel_store.mark_status([saved[0]["entry_id"]], "已发布")
        receipt = self._receipt_text("86389816", "10,000.00", "云南翡翠王朝网络科技有限公司", "翡翠王朝")
        self.channel.fail_groups = {EXT_GROUP}
        self._send_images([receipt], [str(receipt_img)], sender=OPS_SENDER, group=OPS_GROUP)
        self.assertIn("已排队重试", self.channel.replies[-1])
        self.assertTrue(notify_store.has_pending())
        self.assertEqual(excel_store.list_entries()[0]["notified_at"], "")
        # 通道恢复后后台补发
        self.channel.fail_groups = set()
        sent = asyncio.run(publish_handler._flush_pending_customer_notifications())
        self.assertEqual(sent, 1)
        self.assertFalse(notify_store.has_pending())
        self.assertIn((EXT_GROUP, str(receipt_img)), self.channel.images)
        notices = [text for group, text in self.channel.sent if group == EXT_GROUP]
        self.assertTrue(any("【充值完成通知】" in text for text in notices))
        self.assertTrue(excel_store.list_entries()[0]["notified_at"])

    def test_image_texts_returns_saved_paths(self) -> None:
        orig_base = config.BASE_DIR
        orig_ocr = handler_common.ocr_tencent.recognize_image_bytes
        config.BASE_DIR = Path(self._tmp.name)

        def fake_recognize(data):
            return "OCR文本"

        handler_common.ocr_tencent.recognize_image_bytes = fake_recognize
        try:
            result = asyncio.run(handler_common._image_texts(
                self._msg("x", images=[{"url": "fake"}]),
                [{"url": "fake", "aeskey": ""}],
            ))
        finally:
            handler_common.ocr_tencent.recognize_image_bytes = orig_ocr
            config.BASE_DIR = orig_base
        self.assertEqual(list(result), ["OCR文本"])
        self.assertTrue(hasattr(result, "paths"))
        self.assertEqual(len(result.paths), 1)
        self.assertTrue(Path(result.paths[0]).exists())


if __name__ == "__main__":
    unittest.main()
