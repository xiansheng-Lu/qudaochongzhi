# -*- coding: utf-8 -*-
"""高可用改造验收测试：走完整消息处理链路（临时库/临时 Excel，不碰在用台账）。"""
import asyncio
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import openpyxl

os.environ["LOG_TO_FILE"] = "false"

import config
import database
import excel_exporter
import main


MSG_FULL = """渠道合作方：福建云赢
客户名称：翡翠王朝
投放平台：ADQ
充值账号ID：86389816
充值金额：10000
对客政策：0%
对内政策：0.5%
服务费金额：500
提单号：TD20261215001
备注：验收-完整字段"""

MSG_NO_SCREENSHOT = """渠道合作方：福建云赢
客户名称：翡翠王朝
投放平台：ADQ
充值账号ID：86389816
充值金额：10000
收款金额：10000
对客政策：0%
对内政策：0.5%
备注：验收-缺截图"""

MSGS = {
    "86389816": MSG_FULL,
    "91431017": """渠道合作方：云赢内循环
客户名称：一盏灯
投放平台：ADQ
充值账号ID：91431017
充值金额：19800
对客政策：内循对私8.5%
对内政策：3.5%
备注：验收-第二账户""",
}


class _FakeClient:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, frame, body) -> None:
        self.replies.append(body["markdown"]["content"])


def _frame(text: str) -> dict:
    return {
        "body": {
            "from": {"userid": "wouqikCAAAEKbvfDx3sWwkvuHumxTMog"},
            "chatid": "acceptance-chat",
            "chattype": "group",
            "text": {"content": text},
        }
    }


class HaAcceptanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        self._orig_xlsx = config.LEDGER_XLSX_PATH
        self._orig_webhook = config.SMARTSHEET_WEBHOOK_URL
        self._orig_client = main._client
        self._orig_dirty = main._excel_dirty
        self._orig_sheet_dirty = main._smartsheet_dirty
        config.DB_PATH = os.path.join(self._tmp.name, "acceptance.db")
        config.LEDGER_XLSX_PATH = os.path.join(self._tmp.name, "acceptance.xlsx")
        # 验收测试只碰临时库，禁止把测试行推到真实在线台账
        config.SMARTSHEET_WEBHOOK_URL = ""
        database.init_db()
        seed = Path(__file__).parent / "output" / "customer_seed.json"
        for record in json.loads(seed.read_text(encoding="utf-8")):
            database.upsert_customer_account(
                record["account_id"], record["customer_name"], record["entity_name"]
            )
        self.client = _FakeClient()
        main._client = self.client
        main._excel_dirty = False

    def tearDown(self) -> None:
        config.DB_PATH = self._orig_db
        config.LEDGER_XLSX_PATH = self._orig_xlsx
        config.SMARTSHEET_WEBHOOK_URL = self._orig_webhook
        main._client = self._orig_client
        main._excel_dirty = self._orig_dirty
        main._smartsheet_dirty = self._orig_sheet_dirty
        self._tmp.cleanup()

    def _send(self, text: str) -> None:
        asyncio.run(main.handle_text_message(_frame(text)))

    def _count(self) -> int:
        conn = sqlite3.connect(config.DB_PATH)
        try:
            return conn.execute("SELECT COUNT(*) FROM recharge_ledger").fetchone()[0]
        finally:
            conn.close()

    def test_a_register_dedup_and_override(self) -> None:
        # 1. 正常登记
        self._send(MSG_FULL)
        reply = self.client.replies[-1]
        self.assertIn("已登记 1 条", reply)
        self.assertIn("应充值 10000.00 币", reply)
        self.assertIn("下单现金 10000.00", reply)
        self.assertIn("对外打款 9950.25", reply)
        self.assertEqual(self._count(), 1)
        self.assertTrue(os.path.exists(config.LEDGER_XLSX_PATH))
        entry_id = database.list_ledger_entries()[0]["entry_id"]
        # 2. 10 分钟内重发同内容：幂等命中，不重复登记
        self._send(MSG_FULL)
        reply = self.client.replies[-1]
        self.assertIn("已于 10 分钟内登记过", reply)
        self.assertIn(entry_id, reply)
        self.assertIn("未重复登记", reply)
        self.assertEqual(self._count(), 1)
        # 3. 加「确认新单」显式再登记一单
        self._send(MSG_FULL + "\n确认新单")
        reply = self.client.replies[-1]
        self.assertIn("已登记", reply)
        self.assertEqual(self._count(), 2)

    def test_b_blocked_when_receipt_declared_without_screenshot(self) -> None:
        self._send(MSG_NO_SCREENSHOT)
        reply = self.client.replies[-1]
        self.assertIn("暂不登记", reply)
        self.assertIn("声明了收款金额但未提供打款截图", reply)
        self.assertEqual(self._count(), 0)

    def test_c_excel_failure_does_not_block_registration(self) -> None:
        original = excel_exporter.write_ledger_xlsx

        def broken(entries, path):
            raise PermissionError("模拟 Excel 被占用")

        excel_exporter.write_ledger_xlsx = broken
        try:
            self._send(MSG_FULL)
        finally:
            excel_exporter.write_ledger_xlsx = original
        reply = self.client.replies[-1]
        self.assertIn("已登记", reply)
        self.assertIn("Excel 台账同步失败，已标记每 30 秒自动重试", reply)
        self.assertEqual(self._count(), 1)
        self.assertTrue(main._excel_dirty)
        # 看门狗重试路径：Excel 恢复后可同步成功并清脏标记
        self.assertTrue(main._sync_ledger_xlsx())
        self.assertFalse(main._excel_dirty)
        self.assertTrue(os.path.exists(config.LEDGER_XLSX_PATH))

    def test_d_process_timeout_replies(self) -> None:
        original_timeout = main._PROCESS_TIMEOUT
        original_process = main._process_text_message

        async def slow(client, frame, override_info):
            await asyncio.sleep(5)

        main._PROCESS_TIMEOUT = 0.2
        main._process_text_message = slow
        try:
            self._send(MSG_FULL)
        finally:
            main._PROCESS_TIMEOUT = original_timeout
            main._process_text_message = original_process
        self.assertEqual(len(self.client.replies), 1)
        self.assertIn("处理超时，请重新发送该充值需求。", self.client.replies[0])

    def test_f_shared_payment_merges_received_cells(self) -> None:
        msg = """【充值】
渠道合作方：云赢内循环
客户名称：一盏灯
投放平台：ADQ
充值账号ID：
91932114        29700
91431017        19800
收款金额：80000
对客政策：内循对私8.5%
对内政策：3.5%
备注：整单打款合并验证"""
        payment = """交易时间 2026-11-0110:54
转账金额 ¥80,000.00
付款方户名 相艳廷
收款人 杨加丽"""
        original_images = main._image_texts

        async def fake_images(client, frame, image_infos):
            return [payment]

        main._image_texts = fake_images
        try:
            asyncio.run(main.handle_text_message(
                _frame(msg),
                {
                    "userid": "wouqikCAAAEKbvfDx3sWwkvuHumxTMog",
                    "chatid": "acceptance-chat",
                    "chattype": "group",
                    "content": msg,
                    "image_infos": [{"url": "fake"}],
                },
            ))
        finally:
            main._image_texts = original_images
        entries = database.list_ledger_entries()
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["received_amount"], "80000.00")
        self.assertEqual(entries[0]["received_at"], "2026-11-01 10:54")
        self.assertTrue(entries[0]["payment_group"])
        self.assertEqual(entries[0]["payment_group"], entries[1]["payment_group"])
        wb = openpyxl.load_workbook(config.LEDGER_XLSX_PATH)
        ws = wb.active
        merges = {str(m) for m in ws.merged_cells.ranges}
        self.assertIn("O3:O4", merges)
        self.assertIn("P3:P4", merges)
        self.assertEqual(ws["O3"].value, 80000.0)
        self.assertEqual(ws["P3"].value, "2026-11-01 10:54")

    def test_g_render_merge_only_within_group(self) -> None:
        entries = [
            {"entry_id": "LD-1", "account_id": "A", "received_amount": "80000.00",
             "received_at": "2026-11-01 10:54", "payment_group": "LD-1"},
            {"entry_id": "LD-2", "account_id": "B", "payment_group": "LD-1"},
            {"entry_id": "LD-3", "account_id": "C", "received_amount": "5000.00",
             "received_at": "2026-11-02 11:00", "payment_group": ""},
        ]
        data = excel_exporter.render_ledger_xlsx(entries)
        ws = openpyxl.load_workbook(io.BytesIO(data)).active
        merges = {str(m) for m in ws.merged_cells.ranges}
        self.assertIn("O3:O4", merges)
        self.assertIn("P3:P4", merges)
        self.assertNotIn("O5:O5", merges)
        self.assertEqual(ws["O5"].value, 5000.0)

    def test_e_wal_mode_enabled(self) -> None:
        conn = sqlite3.connect(config.DB_PATH)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(mode.lower(), "wal")


if __name__ == "__main__":
    unittest.main()
