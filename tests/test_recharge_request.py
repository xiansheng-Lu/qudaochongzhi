# -*- coding: utf-8 -*-
"""充值需求识别回归测试。"""
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import config
from ledger import excel_exporter, excel_store, smartsheet_sync
from recharge import image_fields, recharge_request


MESSAGE_ONE = """【充值】
渠道合作方:云赢内循环
客户名称：一盏灯
收款金额：80000
充值金额：79200
充值账号ID：
91932114        29700
91431017        19800
91431030        9900
91071050        9900
94208478        9900
对客政策：内循对私8.5%
打款截图:
打款人：相艳廷
备注：
"""

MESSAGE_TWO = """【充值】
渠道合作方:福建云赢
客户名称：一盏灯
收款金额：0
充值金额：20500
充值账号ID：93315212
对客政策：内循对公4%
打款截图:
打款人：
备注：垫款充值，周一对公回款
"""

MESSAGE_THREE = """渠道合作方：声势数智
客户主体：嘉兴深维智画
充值主体：中江县凯江镇丽姐家具店(个体工商户)
充值ID：91937194
收款金额：0
广告金额： 2000
服务费：0
对外打款金额：1,904.76
充值投放渠道：ADQ
政策：渠道政策2万消耗内40%，后续续费不区分单店全国都7%，对客新客政策全国5%单店7.5%
打款方：
打款截图：
备注：2万额度已用完，政策7%，抵扣备款
"""

PAYMENT_ONE = """转账
交易已受理，请查询余额和交易明细
相艳廷向您转账
-50,000.00
交易时间
2026-11-01 10:54:35
收款人 杨加丽
收款账号 6217001930005244941
收款银行 中国建设银行
付款账户
"""

PAYMENT_TWO = """交易成功
2026-11-01 10:57:12
收款方户名 杨加丽
收款方账号 6217001930005244941
收款方开户行 中国建设银行
转账金额
¥30,000.00
付款方户名
相艳廷
付款方账户 6228480018820017371
汇款流水号 1101110190A0447220000532
备注 转账
"""


class RechargeRequestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._orig_xlsx = config.LEDGER_XLSX_PATH
        config.LEDGER_XLSX_PATH = os.path.join(cls._tmp.name, "requests.xlsx")
        excel_store.ensure_workbook()
        seed = Path(__file__).resolve().parents[1] / "output" / "customer_seed.json"
        for record in json.loads(seed.read_text(encoding="utf-8")):
            excel_store.upsert_customer_account(
                record["account_id"],
                record["customer_name"],
                record["entity_name"],
                source="种子",
            )

    @classmethod
    def tearDownClass(cls) -> None:
        config.LEDGER_XLSX_PATH = cls._orig_xlsx
        cls._tmp.cleanup()

    def test_message_one_multi_account(self) -> None:
        requests = recharge_request.parse_requests(MESSAGE_ONE)
        self.assertEqual(len(requests), 5)
        self.assertEqual(
            [r.account_id for r in requests],
            ["91932114", "91431017", "91431030", "91071050", "94208478"],
        )
        self.assertEqual(
            [r.recharge_amount for r in requests],
            [Decimal("29700.00"), Decimal("19800.00"), Decimal("9900.00"), Decimal("9900.00"), Decimal("9900.00")],
        )
        self.assertEqual(requests[0].policy_value, "1.085")
        self.assertEqual(requests[0].order_amount_cash, Decimal("27373.27"))
        recharge_request.resolve_customers(requests)
        self.assertTrue(all(r.entity_name == "连云港江禾月商贸有限公司" for r in requests))

    def test_dedup_recent_ledger_within_window(self) -> None:
        original = config.LEDGER_XLSX_PATH
        with tempfile.TemporaryDirectory() as tmp:
            config.LEDGER_XLSX_PATH = os.path.join(tmp, "dedup_test.xlsx")
            try:
                excel_store.ensure_workbook()
                entry = {
                    "account_id": "86389816",
                    "recharge_amount_coin": "10000.00",
                    "order_amount_cash": "10000.00",
                    "customer_policy": "1",
                    "internal_policy": "1.005",
                    "parse_status": "待核对",
                }
                created = excel_store.append_entries([dict(entry)])[0]
                # 数值等价写法视为同一需求，命中原条目
                hit = excel_store.find_recent_duplicate({
                    "account_id": "86389816",
                    "recharge_amount_coin": "10000",
                    "order_amount_cash": "10000",
                    "customer_policy": "1",
                    "internal_policy": "1.005",
                })
                self.assertIsNotNone(hit)
                self.assertEqual(hit["entry_id"], created["entry_id"])
                # 金额、政策、账户任一不同不命中
                self.assertIsNone(excel_store.find_recent_duplicate({**entry, "order_amount_cash": "9000.00"}))
                self.assertIsNone(excel_store.find_recent_duplicate({**entry, "internal_policy": "1.035"}))
                self.assertIsNone(excel_store.find_recent_duplicate({**entry, "account_id": "99999999"}))
                # 超出 10 分钟窗口不命中
                excel_store.update_entry(created["entry_id"], {"created_at": "2020-01-01 00:00:00"})
                self.assertIsNone(excel_store.find_recent_duplicate(entry, window_minutes=10))
            finally:
                config.LEDGER_XLSX_PATH = original

    def test_numbered_separator_blocks(self) -> None:
        text = "===== 1 =====\n" + MESSAGE_TWO + "\n===== 2 =====\n" + MESSAGE_THREE
        requests = recharge_request.parse_requests(text)
        self.assertEqual(len(requests), 2)
        self.assertEqual([r.account_id for r in requests], ["93315212", "91937194"])

    def test_message_two_single_account(self) -> None:
        requests = recharge_request.parse_requests(MESSAGE_TWO)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.account_id, "93315212")
        self.assertEqual(request.policy_value, "1.04")
        self.assertEqual(request.order_amount_cash, Decimal("19711.54"))
        recharge_request.resolve_customers(requests)
        self.assertEqual(request.entity_name, "山东福安清真食品集团股份有限公司")

    def test_message_three_aliases_and_policy(self) -> None:
        requests = recharge_request.parse_requests(MESSAGE_THREE)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.account_id, "91937194")
        self.assertEqual(request.platform, "ADQ")
        self.assertEqual(request.recharge_amount, Decimal("2000.00"))
        self.assertEqual(request.outbound_payment_amount, Decimal("1904.76"))
        self.assertEqual(request.service_fee_amount, Decimal("0.00"))
        self.assertTrue(request.policy_ambiguous)
        recharge_request.resolve_customers(requests)
        self.assertEqual(request.customer_name, "QD深维智画")
        self.assertTrue(any("不一致" in warning for warning in request.warnings))

    def test_receipt_screenshot_parsed(self) -> None:
        text = """充值成功
投放平台：ADQ
账户ID 91932114
充值金额 ¥29,700.00
充值订单号 gdt-t-1-73953924-91932114-219407013097-99
充值时间 2026-11-0110:54:35"""
        self.assertTrue(image_fields.is_receipt_screenshot(text))
        self.assertFalse(image_fields.is_payment_screenshot(text))
        fields = image_fields.parse_receipt_text(text)
        self.assertEqual(fields["platform"], "ADQ")
        self.assertEqual(fields["account_id"], "91932114")
        self.assertEqual(fields["amount"], "29700.00")
        self.assertEqual(fields["order_no"], "gdt-t-1-73953924-91932114-219407013097-99")
        self.assertEqual(fields["time"], "2026-11-01 10:54:35")
        self.assertEqual(fields["status"], "充值成功")

    def test_payment_screenshots_and_merge(self) -> None:
        self.assertTrue(image_fields.is_payment_screenshot(PAYMENT_ONE))
        self.assertTrue(image_fields.is_payment_screenshot(PAYMENT_TWO))
        summary = recharge_request.merge_payments([PAYMENT_ONE, PAYMENT_TWO])
        self.assertEqual(summary.count, 2)
        self.assertEqual(summary.total, Decimal("80000.00"))
        self.assertEqual(summary.payer, "相艳廷")
        self.assertEqual(summary.paying_entity, "杨加丽")
        self.assertEqual(summary.received_at, "2026-11-01 10:54:35")
        self.assertEqual(len(summary.vouchers), 1)

    def test_multi_screenshots_unequal_accounts_merged_as_order_payment(self) -> None:
        requests = recharge_request.parse_requests(MESSAGE_ONE)
        recharge_request.resolve_customers(requests)
        payments = recharge_request.merge_payments([PAYMENT_ONE, PAYMENT_TWO])
        blocked, warnings = recharge_request.validate_requests(requests, payments)
        self.assertFalse(blocked, warnings)
        self.assertEqual(warnings, [])
        entry0 = recharge_request.to_ledger_entry(requests[0], payments, attach_payment=True)
        self.assertEqual(entry0.received_amount, Decimal("80000.00"))
        self.assertEqual(entry0.payer, "相艳廷")
        self.assertEqual(entry0.paying_entity, "杨加丽")
        self.assertEqual(entry0.received_at, "2026-11-01 10:54:35")
        entry1 = recharge_request.to_ledger_entry(requests[1], payments, attach_payment=False)
        self.assertIsNone(entry1.received_amount)
        self.assertIn("打款截图合计 80000.00", entry1.remark)

    def test_two_accounts_two_payments_mapped_per_row(self) -> None:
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
备注：逐行回填验证"""
        requests = recharge_request.parse_requests(msg)
        recharge_request.resolve_customers(requests)
        payments = recharge_request.merge_payments([PAYMENT_ONE, PAYMENT_TWO])
        blocked, warnings = recharge_request.validate_requests(requests, payments)
        self.assertFalse(blocked, warnings)
        entry0 = recharge_request.to_ledger_entry(
            requests[0], payments, attach_payment=True, payment_item=payments.items[0]
        )
        entry1 = recharge_request.to_ledger_entry(
            requests[1], payments, attach_payment=True, payment_item=payments.items[1]
        )
        self.assertEqual(entry0.account_id, "91932114")
        self.assertEqual(entry0.received_amount, Decimal("50000.00"))
        self.assertEqual(entry0.payer, "相艳廷")
        self.assertEqual(entry0.paying_entity, "杨加丽")
        self.assertEqual(entry0.received_at, "2026-11-01 10:54:35")
        self.assertEqual(entry1.account_id, "91431017")
        self.assertEqual(entry1.received_amount, Decimal("30000.00"))
        self.assertEqual(entry1.payer, "相艳廷")
        self.assertEqual(entry1.paying_entity, "杨加丽")
        self.assertEqual(entry1.received_at, "2026-11-01 10:57:12")

    def test_defaults_service_fee_and_ticket_no(self) -> None:
        for request in recharge_request.parse_requests(MESSAGE_ONE):
            self.assertEqual(request.service_fee_amount, Decimal("0.00"))
            self.assertEqual(request.ticket_no, "渠道")
        msg = """【充值】
渠道合作方：福建云赢
客户名称：翡翠王朝
投放平台：ADQ
充值账号ID：86389816
充值金额：10000
对客政策：0%
对内政策：0.5%
服务费金额：500
提单号：TD20261215001"""
        request = recharge_request.parse_requests(msg)[0]
        self.assertEqual(request.service_fee_amount, Decimal("500"))
        self.assertEqual(request.ticket_no, "TD20261215001")

    def test_fund_account_receipt_records_parsed(self) -> None:
        text = """资金账户记录
2026-11-01 12:32:26
连云港江禾月商贸有限公司
91071050
子账号
gdt-k-33-83518817-91071050-215699540678-94
服务商转账(转出)
支出
9,900.00
资金账户记录
2026-11-01 12:24:39
连云港江禾月商贸有限公司
91431017
子账号
gdt-k-33-83518817-91431017-215699096353-68
服务商转账(转出)
支出
19,800.00"""
        self.assertTrue(image_fields.is_receipt_screenshot(text))
        records = image_fields.parse_receipt_records(text)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["time"], "2026-11-01 12:32:26")
        self.assertEqual(records[0]["account_id"], "91071050")
        self.assertEqual(records[0]["amount"], "9900.00")
        self.assertEqual(records[0]["direction"], "支出")
        self.assertEqual(records[1]["account_id"], "91431017")
        self.assertEqual(records[1]["amount"], "19800.00")

    def test_receipt_verify_against_ledger(self) -> None:
        from ledger import receipt_verify

        entity = "连云港江禾月商贸有限公司"
        entries = [
            {"entry_id": "LD-1", "entity_name": entity, "account_id": "91932114", "recharge_amount_coin": "29700.00"},
            {"entry_id": "LD-2", "entity_name": entity, "account_id": "91431017", "recharge_amount_coin": "19800.00"},
            {"entry_id": "LD-3", "entity_name": entity, "account_id": "91431030", "recharge_amount_coin": "9900.00"},
            {"entry_id": "LD-4", "entity_name": entity, "account_id": "91071050", "recharge_amount_coin": "9900.00"},
            {"entry_id": "LD-5", "entity_name": entity, "account_id": "94208478", "recharge_amount_coin": "9900.00"},
        ]
        records = [
            {"account_id": "91071050", "amount": "9900.00", "direction": "支出", "company": entity},
            {"account_id": "94208478", "amount": "9900.00", "direction": "支出", "company": entity},
            {"account_id": "91431030", "amount": "9900.00", "direction": "支出", "company": entity},
            {"account_id": "91431017", "amount": "19800.00", "direction": "支出", "company": entity},
            {"account_id": "91932114", "amount": "29700.00", "direction": "支出", "company": entity},
        ]
        ok, matched, issues = receipt_verify.verify_receipt_records(records, entries)
        self.assertTrue(ok)
        self.assertEqual(len(matched), 5)
        self.assertEqual(issues, [])
        self.assertEqual([entry["entry_id"] for _record, entry in matched], ["LD-4", "LD-5", "LD-3", "LD-2", "LD-1"])

        bad_amount = [dict(record) for record in records]
        bad_amount[0]["amount"] = "906.00"
        ok, matched, issues = receipt_verify.verify_receipt_records(bad_amount, entries)
        self.assertFalse(ok)
        self.assertEqual(len(matched), 4)
        self.assertTrue(any("无对应记录" in issue for issue in issues))

        bad_entity = [dict(record) for record in records]
        bad_entity[0]["company"] = "其他主体有限公司"
        ok, matched, issues = receipt_verify.verify_receipt_records(bad_entity, entries)
        self.assertFalse(ok)
        self.assertEqual(len(matched), 4)
        self.assertTrue(any("不一致" in issue and "其他主体有限公司" in issue for issue in issues))

        no_entity_company = [dict(record) for record in records]
        no_entity_company[0]["company"] = ""
        ok, matched, issues = receipt_verify.verify_receipt_records(no_entity_company, entries)
        self.assertFalse(ok)
        self.assertTrue(any("未识别到客户主体" in issue for issue in issues))

        entries_without_entity = [dict(entry) for entry in entries]
        entries_without_entity[3]["entity_name"] = ""
        ok, matched, issues = receipt_verify.verify_receipt_records([records[0]], [entries_without_entity[3]])
        self.assertFalse(ok)
        self.assertTrue(any("未登记主体名称，无法核对" in issue for issue in issues))

        bad_direction = [dict(record) for record in records]
        bad_direction[0]["direction"] = "收入"
        ok, matched, issues = receipt_verify.verify_receipt_records(bad_direction, entries)
        self.assertFalse(ok)
        self.assertTrue(any("方向不是支出" in issue for issue in issues))

    def test_payment_time_without_space_normalized(self) -> None:
        fields = image_fields.parse_payment_text(
            "交易时间 2026-11-0110:54\n转账金额 80000.00\n付款方户名 相艳廷\n收款人 杨加丽"
        )
        self.assertEqual(fields["received_at"], "2026-11-01 10:54")
        self.assertEqual(fields["payer"], "相艳廷")
        self.assertEqual(fields["paying_entity"], "杨加丽")

    def test_message_three_policy_warning(self) -> None:
        requests = recharge_request.parse_requests(MESSAGE_THREE)
        recharge_request.resolve_customers(requests)
        payments = recharge_request.merge_payments([])
        blocked, warnings = recharge_request.validate_requests(requests, payments)
        self.assertFalse(blocked)
        self.assertTrue(any("多档比例" in warning for warning in warnings))

    def test_cash_to_coin_with_policy(self) -> None:
        text = """【充值】
渠道合作方:测试
客户名称：一盏灯
已打款：20000现金
充值账号ID：91932114
对客政策：2%
"""
        requests = recharge_request.parse_requests(text)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.account_id, "91932114")
        self.assertEqual(request.order_amount_cash, Decimal("20000.00"))
        self.assertEqual(request.recharge_amount, Decimal("20400.00"))

    def test_coin_to_cash_with_policy(self) -> None:
        text = """【充值】
渠道合作方:测试
客户名称：一盏灯
充值金额：20000币
充值账号ID：91932114
对客政策：2%
"""
        requests = recharge_request.parse_requests(text)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.recharge_amount, Decimal("20000.00"))
        self.assertEqual(request.order_amount_cash, Decimal("19607.84"))

    def test_outbound_from_internal_policy(self) -> None:
        text = """【充值】
渠道合作方:测试
客户名称：一盏灯
充值金额：20000
充值账号ID：91932114
对客政策：2%
对内政策：3.5%
"""
        requests = recharge_request.parse_requests(text)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.recharge_amount, Decimal("20000.00"))
        self.assertEqual(request.order_amount_cash, Decimal("19607.84"))
        self.assertEqual(request.outbound_payment_amount, Decimal("19323.67"))
        self.assertEqual(request.internal_policy_value, "1.035")

    def test_empty_label_line_does_not_swallow_next_label(self) -> None:
        text = """渠道合作方:福建云赢
客户名称：一盏灯
收款金额：0
充值金额：20500
充值账号ID：93315212
对客政策：内循对公4%
打款截图:
打款人：
备注：垫款充值，周一对公回款"""
        requests = recharge_request.parse_requests(text)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.payer, "")
        self.assertEqual(request.remark, "垫款充值，周一对公回款")
        self.assertEqual(request.account_id, "93315212")
        self.assertEqual(request.recharge_amount, Decimal("20500.00"))
        self.assertEqual(request.order_amount_cash, Decimal("19711.54"))
        self.assertEqual(request.service_fee_amount, Decimal("0.00"))
        self.assertEqual(request.ticket_no, "渠道")
        self.assertEqual(request.platform, "")
        self.assertIsNone(request.outbound_payment_amount)
        self.assertEqual(request.declared_received, Decimal("0.00"))
        entry = recharge_request.to_ledger_entry(request, recharge_request.merge_payments([]))
        self.assertEqual(entry.platform, "待确认")
        self.assertEqual(entry.payer, "")
        self.assertIsNone(entry.received_amount)
        self.assertEqual(entry.remark, "垫款充值，周一对公回款")
        self.assertEqual(entry.paying_entity, "回款")

    def test_advance_with_repayment_screenshot_keeps_huikuan_entity(self) -> None:
        text = """渠道合作方:福建云赢
客户名称：一盏灯
收款金额：20500
充值金额：20500
充值账号ID：93315212
对客政策：内循对公4%
备注：垫款充值，周一对公回款"""
        requests = recharge_request.parse_requests(text)
        requests[0].source_text = text
        payments = recharge_request.PaymentSummary(
            total=Decimal("20500.00"),
            payer="相艳廷",
            paying_entity="杨加丽",
            received_at="2026-11-02 09:30",
            count=1,
        )
        entry = recharge_request.to_ledger_entry(requests[0], payments, attach_payment=True)
        self.assertEqual(entry.paying_entity, "回款")
        self.assertEqual(entry.payer, "相艳廷")
        self.assertEqual(entry.received_amount, Decimal("20500.00"))

    def test_upfront_payment_keeps_paying_entity_name(self) -> None:
        text = """渠道合作方:福建云赢
客户名称：一盏灯
收款金额：20500
充值金额：20500
充值账号ID：93315212
对客政策：内循对公4%"""
        requests = recharge_request.parse_requests(text)
        payments = recharge_request.PaymentSummary(
            total=Decimal("20500.00"),
            payer="相艳廷",
            paying_entity="杨加丽",
            received_at="2026-11-02 09:30",
            count=1,
        )
        entry = recharge_request.to_ledger_entry(requests[0], payments, attach_payment=True)
        self.assertEqual(entry.paying_entity, "杨加丽")

    def test_unmapped_account_keeps_message_values(self) -> None:
        msg = """渠道合作方：声势数智
客户名称：新客户A
充值主体：新客户A科技有限公司
充值账号ID：76543210
广告金额：3000
对客政策：0%
"""
        requests = recharge_request.parse_requests(msg)
        self.assertEqual(len(requests), 1)
        recharge_request.resolve_customers(requests)
        request = requests[0]
        self.assertEqual(request.customer_name, "新客户A")
        self.assertEqual(request.entity_name, "新客户A科技有限公司")
        self.assertTrue(any("76543210 未在客户映射中登记" in w for w in request.warnings))
        payments = recharge_request.merge_payments([])
        blocked, _warnings = recharge_request.validate_requests(requests, payments)
        self.assertFalse(blocked)

    def test_mapping_without_entity_keeps_message_entity(self) -> None:
        original = config.LEDGER_XLSX_PATH
        with tempfile.TemporaryDirectory() as tmp:
            config.LEDGER_XLSX_PATH = os.path.join(tmp, "partial.xlsx")
            try:
                excel_store.ensure_workbook()
                wb = __import__("openpyxl").load_workbook(config.LEDGER_XLSX_PATH)
                ws = wb[excel_exporter.MAPPING_SHEET_TITLE]
                ws.append(["88888888", "仅简称", "", "种子", "2026-12-16 10:00:00"])
                wb.save(config.LEDGER_XLSX_PATH)
                msg = """渠道合作方：福建云赢
客户名称：仅简称
充值主体：消息带出的主体有限公司
充值账号ID：88888888
充值金额：1000
对客政策：0%
"""
                requests = recharge_request.parse_requests(msg)
                recharge_request.resolve_customers(requests)
                request = requests[0]
                self.assertEqual(request.customer_name, "仅简称")
                self.assertEqual(request.entity_name, "消息带出的主体有限公司")
                self.assertEqual(request.warnings, [])
            finally:
                config.LEDGER_XLSX_PATH = original

    def test_learn_from_receipt_accumulates_mapping_and_backfills_entity(self) -> None:
        original = config.LEDGER_XLSX_PATH
        with tempfile.TemporaryDirectory() as tmp:
            config.LEDGER_XLSX_PATH = os.path.join(tmp, "learn.xlsx")
            try:
                excel_store.ensure_workbook()
                entry = {
                    "account_id": "66666666",
                    "customer_name": "",
                    "entity_name": "",
                    "recharge_amount_coin": "2000.00",
                    "order_amount_cash": "2000.00",
                    "customer_policy": "1",
                    "internal_policy": "1.005",
                }
                created = excel_store.append_entries([entry])[0]
                learned = excel_store.learn_from_receipt([{
                    "entry_id": created["entry_id"],
                    "account_id": "66666666",
                    "customer_name": "回执客户",
                    "entity_name": "回执主体有限公司",
                }])
                self.assertEqual(learned, 1)
                mapping = excel_store.get_customer_account("66666666")
                self.assertEqual(mapping["customer_name"], "回执客户")
                self.assertEqual(mapping["entity_name"], "回执主体有限公司")
                self.assertEqual(mapping["source"], "回执")
                rows = excel_store.list_entries()
                self.assertEqual(rows[0]["entity_name"], "回执主体有限公司")
                # 已有非空值不被后续回执覆盖
                excel_store.learn_from_receipt([{
                    "entry_id": created["entry_id"],
                    "account_id": "66666666",
                    "customer_name": "其他客户",
                    "entity_name": "其他主体有限公司",
                }])
                mapping = excel_store.get_customer_account("66666666")
                self.assertEqual(mapping["customer_name"], "回执客户")
                self.assertEqual(mapping["entity_name"], "回执主体有限公司")
                self.assertEqual(excel_store.list_entries()[0]["entity_name"], "回执主体有限公司")
            finally:
                config.LEDGER_XLSX_PATH = original

    def test_order_date_and_ticket_no_parsed(self) -> None:
        msg = """【充值】
下单日期：2026/11/1
渠道合作方：福建云赢
客户名称：翡翠王朝
投放平台：ADQ
充值账号ID：86389816
充值金额：10000
对客政策：0%
对内政策：0.5%
提单号：202611010001"""
        requests = recharge_request.parse_requests(msg)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].order_date, "2026-11-01")
        recharge_request.resolve_customers(requests)
        payments = recharge_request.merge_payments([])
        entry = recharge_request.to_ledger_entry(requests[0], payments)
        self.assertEqual(entry.order_date, "2026-11-01")
        self.assertEqual(entry.ticket_no, "202611010001")
        self.assertEqual(entry.platform, "ADQ")
        self.assertEqual(str(entry.outbound_payment_amount), "9950.25")
        # 未写下单日期时沿用登记当天；日期写法兼容横杠与斜杠
        plain = recharge_request.parse_requests("""【充值】
渠道合作方：福建云赢
客户名称：翡翠王朝
投放平台：ADQ
充值账号ID：86389816
充值金额：10000
对客政策：0%
对内政策：0.5%""")[0]
        self.assertEqual(plain.order_date, "")
        entry_plain = recharge_request.to_ledger_entry(plain, payments)
        self.assertRegex(entry_plain.order_date, r"^\d{4}-\d{2}-\d{2}$")
        dash = recharge_request.parse_requests(msg.replace("2026/11/1", "2026-11-01"))[0]
        self.assertEqual(dash.order_date, "2026-11-01")

    def test_natural_qianchuan_message_parsed(self) -> None:
        msg = "知予慕禾\n千川账户ID：1883278207191067\n充值20,000.00币"
        requests = recharge_request.parse_requests(msg)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.customer_name, "知予慕禾")
        self.assertEqual(request.platform, "千川")
        self.assertEqual(request.account_id, "1883278207191067")
        self.assertEqual(request.recharge_amount, Decimal("20000.00"))
        self.assertTrue(request.natural_format)
        blocked, warnings = recharge_request.validate_requests(
            requests, recharge_request.PaymentSummary()
        )
        self.assertFalse(blocked)
        self.assertEqual(warnings, [])
        entry = recharge_request.to_ledger_entry(request, recharge_request.PaymentSummary())
        self.assertEqual(entry.platform, "千川")
        self.assertEqual(entry.customer_name, "知予慕禾")
        self.assertEqual(entry.customer_policy, "待确认")
        self.assertEqual(entry.ticket_no, "渠道")

    def test_natural_adq_message_parsed(self) -> None:
        msg = "客户：知予慕禾\nADQ账户ID：1234567890\n充值 5,000币"
        requests = recharge_request.parse_requests(msg)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.customer_name, "知予慕禾")
        self.assertEqual(request.platform, "ADQ")
        self.assertEqual(request.account_id, "1234567890")
        self.assertEqual(request.recharge_amount, Decimal("5000.00"))
        self.assertTrue(request.natural_format)

    def test_natural_mixed_platform_accounts_parsed(self) -> None:
        msg = (
            "知予慕禾\n"
            "千川账户ID：1883278207191067\n充值20,000.00币\n"
            "ADQ账户ID：1234567890\n充值10,000币"
        )
        requests = recharge_request.parse_requests(msg)
        self.assertEqual(len(requests), 2)
        self.assertEqual([r.platform for r in requests], ["千川", "ADQ"])
        self.assertEqual(
            [r.account_id for r in requests],
            ["1883278207191067", "1234567890"],
        )
        self.assertEqual(
            [r.recharge_amount for r in requests],
            [Decimal("20000.00"), Decimal("10000.00")],
        )
        self.assertEqual([r.customer_name for r in requests], ["知予慕禾", "知予慕禾"])
        blocked, _warnings = recharge_request.validate_requests(
            requests, recharge_request.PaymentSummary()
        )
        self.assertFalse(blocked)

    def test_natural_multi_account_single_amount_blocked(self) -> None:
        msg = "知予慕禾\n千川账户ID：1883278207191067\nADQ账户ID：1234567890\n充值30,000币"
        requests = recharge_request.parse_requests(msg)
        self.assertEqual(len(requests), 2)
        self.assertEqual([r.recharge_amount for r in requests], [None, None])
        blocked, warnings = recharge_request.validate_requests(
            requests, recharge_request.PaymentSummary()
        )
        self.assertTrue(blocked)
        self.assertIn("缺少充值金额", warnings)
        self.assertIn("多个账户仅提供了一个充值金额，请分别写明每个账户的充值金额", warnings)

    def test_bank_transfer_receipt_parsed(self) -> None:
        text = """转账记录查询
转给陈双金
- ¥ 20,000.00
收款账户 6226 0808 9040 0192
收款银行 招商银行
付款账户 6214 **** **** 8427
转账附言 转账
转账渠道 手机银行
转账方式 电子银行转账
转账完成
2026-12-21 09:16:15"""
        self.assertTrue(image_fields.is_payment_screenshot(text))
        fields = image_fields.parse_payment_text(text)
        self.assertEqual(fields["received_amount"], "20000.00")
        self.assertEqual(fields["received_at"], "2026-12-21 09:16:15")
        self.assertEqual(fields["paying_entity"], "陈双金")
        self.assertIsNone(fields["payer"])

    def test_smartsheet_values_mapping_and_format(self) -> None:
        entry = {
            "entry_id": "LD-20261216-099",
            "order_date": "2026-12-16",
            "platform": "ADQ",
            "channel_port": "云赢内循环",
            "customer_name": "一盏灯",
            "entity_name": "连云港江禾月商贸有限公司",
            "account_id": "91932114",
            "customer_policy": "1.085",
            "order_amount_cash": "27373.27",
            "recharge_amount_coin": 29700,
            "outbound_payment_amount": None,
            "service_fee_amount": "0",
            "ticket_no": "渠道",
            "internal_policy": "1.035",
            "received_amount": None,
            "received_at": "",
            "payer": "相艳廷",
            "paying_entity": "回款",
            "remark": "整单打款",
        }
        values = smartsheet_sync.build_values(entry)
        self.assertEqual(len(values), 23)
        self.assertEqual(len(smartsheet_sync.FIELD_IDS), 23)
        self.assertEqual(values["f04Gwj"], "2026-12-16")
        self.assertEqual(values["ftQMc5"], "ADQ")
        self.assertEqual(values["ftk5Tx"], "云赢内循环")
        self.assertEqual(values["ffFwIh"], "一盏灯")
        self.assertEqual(values["fn8TJd"], "连云港江禾月商贸有限公司")
        self.assertEqual(values["fK6b0i"], "91932114")
        self.assertEqual(values["fruvDv"], "1.085")
        self.assertEqual(values["fjNtsC"], "27373.27")
        self.assertEqual(values["f7D520"], "29700.00")
        self.assertEqual(values["ftbUGP"], "")
        self.assertEqual(values["fu7Vao"], "0.00")
        self.assertEqual(values["fc9psF"], "渠道")
        self.assertEqual(values["f8KE4Q"], "1.035")
        self.assertEqual(values["fnlzba"], "")
        self.assertEqual(values["fxnT9Y"], "")
        self.assertEqual(values["f58lF6"], "")
        self.assertEqual(values["fnEUg3"], "相艳廷")
        self.assertEqual(values["fcY3by"], "回款")
        self.assertEqual(values["fhzjJu"], "整单打款")
        self.assertTrue(all(isinstance(v, str) for v in values.values()))
        self.assertNotIn("entry_id", json.dumps(values, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
