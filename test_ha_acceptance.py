# -*- coding: utf-8 -*-
"""高可用改造验收测试：走完整消息处理链路（临时库/临时 Excel，不碰在用台账）。"""
import asyncio
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

import openpyxl

os.environ["LOG_TO_FILE"] = "false"

import config
import excel_exporter
import excel_store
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
        self._orig_xlsx = config.LEDGER_XLSX_PATH
        self._orig_webhook = config.SMARTSHEET_WEBHOOK_URL
        self._orig_client = main._client
        self._orig_sheet_dirty = main._smartsheet_dirty
        config.LEDGER_XLSX_PATH = os.path.join(self._tmp.name, "acceptance.xlsx")
        # 验收测试只碰临时台账，禁止把测试行推到真实在线台账
        config.SMARTSHEET_WEBHOOK_URL = ""
        excel_store.ensure_workbook()
        seed = Path(__file__).parent / "output" / "customer_seed.json"
        for record in json.loads(seed.read_text(encoding="utf-8")):
            excel_store.upsert_customer_account(
                record["account_id"], record["customer_name"], record["entity_name"], source="种子"
            )
        self.client = _FakeClient()
        main._client = self.client

    def tearDown(self) -> None:
        config.LEDGER_XLSX_PATH = self._orig_xlsx
        config.SMARTSHEET_WEBHOOK_URL = self._orig_webhook
        main._client = self._orig_client
        main._smartsheet_dirty = self._orig_sheet_dirty
        self._tmp.cleanup()

    def _send(self, text: str) -> None:
        asyncio.run(main.handle_text_message(_frame(text)))

    def _count(self) -> int:
        return len(excel_store.list_entries())

    def _send_with_images(self, text: str, image_texts: list[str]) -> None:
        original_images = main._image_texts

        async def fake_images(client, frame, image_infos):
            return image_texts

        main._image_texts = fake_images
        try:
            asyncio.run(main.handle_text_message(
                _frame(text),
                {
                    "userid": "wouqikCAAAEKbvfDx3sWwkvuHumxTMog",
                    "chatid": "acceptance-chat",
                    "chattype": "group",
                    "content": text,
                    "image_infos": [{"url": "fake"}],
                },
            ))
        finally:
            main._image_texts = original_images

    def test_a_register_dedup_and_override(self) -> None:
        # 1. 正常登记
        self._send(MSG_FULL)
        reply = self.client.replies[-1]
        self.assertEqual(reply, "已登记台账")
        self.assertNotIn("应充值", reply)
        self.assertNotIn("LD-", reply)
        self.assertEqual(self._count(), 1)
        self.assertTrue(os.path.exists(config.LEDGER_XLSX_PATH))
        entry_id = excel_store.list_entries()[0]["entry_id"]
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
        self.assertTrue(reply.startswith("已登记"))
        self.assertEqual(self._count(), 2)

    def test_b_blocked_when_receipt_declared_without_screenshot(self) -> None:
        self._send(MSG_NO_SCREENSHOT)
        reply = self.client.replies[-1]
        self.assertIn("暂不登记", reply)
        self.assertIn("声明了收款金额但未提供打款截图", reply)
        self.assertEqual(self._count(), 0)

    def test_c_excel_busy_queues_and_auto_flushes(self) -> None:
        original_save = excel_store._save_wb

        def busy(wb, backup=True):
            raise excel_store.LedgerWriteError("模拟 Excel 被占用")

        excel_store._save_wb = busy
        try:
            self._send(MSG_FULL)
        finally:
            excel_store._save_wb = original_save
        reply = self.client.replies[-1]
        self.assertIn("已登记台账", reply)
        self.assertIn("暂被占用", reply)
        self.assertIn("自动补写", reply)
        # 文件被占用期间先排队，尚未落进台账
        self.assertTrue(excel_store.has_pending())
        self.assertEqual(self._count(), 0)
        # 看门狗补写路径：Excel 释放后写入台账、清空队列，且只分配一个条目编号
        flushed = excel_store.flush_pending()
        self.assertEqual(len(flushed), 1)
        self.assertTrue(flushed[0]["entry_id"].startswith("LD-"))
        self.assertFalse(excel_store.has_pending())
        self.assertEqual(self._count(), 1)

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
        self._send_with_images(msg, [payment])
        entries = excel_store.list_entries()
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["received_amount"], "80000.00")
        self.assertEqual(entries[0]["received_at"], "2026-11-01 10:54")
        self.assertEqual(entries[1]["received_amount"], "")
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

    def test_h_receipt_verified_reply_is_short(self) -> None:
        self._send(MSG_FULL)
        receipt = """资金账户记录
2026-12-16 14:00:00
云南翡翠王朝网络科技有限公司
86389816
子账号
gdt-k-33-123456-86389816-215699540678-94
服务商转账(转出)
支出
10,000.00"""
        self._send_with_images("小易", [receipt])
        reply = self.client.replies[-1]
        lines = reply.splitlines()
        self.assertEqual(lines[0], "核验金额、账户无误")
        self.assertEqual(len(lines), 2)
        self.assertIn("LD-", lines[1])
        self.assertIn("翡翠王朝", lines[1])
        self.assertIn("86389816", lines[1])
        self.assertIn("10000.00", lines[1])
        # 回执里的公司名不覆盖客户映射中已登记的主体
        mapping = excel_store.get_customer_account("86389816")
        self.assertEqual(mapping["entity_name"], "云南翡翠王朝网络科技有限公司")
        self.assertEqual(mapping["customer_name"], "翡翠王朝")

    def test_i_receipt_without_ledger_entity_is_not_confirmed(self) -> None:
        msg = """渠道合作方：福建云赢
投放平台：ADQ
充值账号ID：77777777
充值金额：5000
对客政策：0%
对内政策：0.5%
备注：新账户未登记主体验证"""
        self._send(msg)
        reply = self.client.replies[-1]
        self.assertIn("已登记台账", reply)
        self.assertIn("77777777 未在客户映射中登记", reply)
        entry = excel_store.list_entries()[0]
        self.assertEqual(entry["entity_name"], "")
        receipt = """资金账户记录
2026-12-16 15:00:00
测试主体科技有限公司
77777777
子账号
gdt-k-33-123456-77777777-215699540678-94
服务商转账(转出)
支出
5,000.00"""
        self._send_with_images("小易", [receipt])
        reply = self.client.replies[-1]
        self.assertIn("回执核验有差异", reply)
        self.assertIn("未登记主体名称，无法核对客户主体", reply)
        self.assertNotIn("核验金额、账户无误", reply)
        # 主体无法核对时不自动累计映射，也不改写台账
        self.assertIsNone(excel_store.get_customer_account("77777777"))
        self.assertEqual(excel_store.list_entries()[0]["entity_name"], "")

    def test_k_policy_numeric_and_reference_style(self) -> None:
        self._send(MSG_FULL.replace("提单号：TD20261215001\n", ""))
        wb = openpyxl.load_workbook(config.LEDGER_XLSX_PATH)
        ws = wb[excel_exporter.LEDGER_SHEET_TITLE]
        # 政策乘数落表为数值（与复刻版一致），不是文本
        self.assertIn(type(ws["G3"].value), (int, float))
        self.assertEqual(float(ws["G3"].value), 1.0)
        self.assertIsInstance(ws["M3"].value, float)
        self.assertEqual(ws["M3"].value, 1.005)
        # 空金额单元格也预置两位小数格式
        self.assertEqual(ws["N3"].number_format, "#,##0.00")
        self.assertEqual(ws["O3"].number_format, "#,##0.00")
        self.assertEqual(ws["J3"].number_format, "#,##0.00")
        # 复刻版样式要点：投放平台绿底加粗白字、渠道提单号红字浅红底、表头政策列红字
        self.assertTrue(ws["B3"].font.bold)
        self.assertEqual(ws["B3"].fill.fgColor.rgb, "FF45B076")
        self.assertEqual(ws["B3"].font.color.rgb, "FFFFFFFF")
        self.assertEqual(ws["L3"].font.color.rgb, "FFDE322C")
        self.assertEqual(ws["L3"].fill.fgColor.rgb, "FFFFE9E8")
        self.assertEqual(ws["G2"].font.color.rgb, "FFFF0000")
        self.assertEqual(ws["I2"].font.color.rgb, "FFFF0000")
        self.assertEqual(ws["M2"].font.color.rgb, "FFFF0000")
        self.assertEqual(ws["A2"].font.color.rgb, "FF000000")

    def test_j_receipt_with_wrong_entity_is_not_confirmed(self) -> None:
        self._send(MSG_FULL)
        receipt = """资金账户记录
2026-12-16 15:10:00
福建云赢科技有限公司
86389816
子账号
gdt-k-33-123456-86389816-215699540678-94
服务商转账(转出)
支出
10,000.00"""
        self._send_with_images("小易", [receipt])
        reply = self.client.replies[-1]
        self.assertIn("回执核验有差异", reply)
        self.assertIn("客户主体「福建云赢科技有限公司」与台账主体「云南翡翠王朝网络科技有限公司」不一致", reply)
        self.assertNotIn("核验金额、账户无误", reply)


if __name__ == "__main__":
    unittest.main()
