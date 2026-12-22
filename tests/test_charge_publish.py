# -*- coding: utf-8 -*-
"""台账核算、发布格式、状态标记与群标识的回归测试。"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

import config
from ledger import excel_store
from recharge import charge_publish as cp
from recharge import chat_target


def make_entry(
    account_id: str,
    customer_name: str,
    coin: str,
    cash: str,
    outbound: str,
    customer_policy: str,
    internal_policy: str,
    channel_port: str = "福建云赢",
    platform: str = "ADQ",
    entry_id: str = "",
) -> dict:
    return {
        "entry_id": entry_id,
        "account_id": account_id,
        "customer_name": customer_name,
        "recharge_amount_coin": coin,
        "order_amount_cash": cash,
        "outbound_payment_amount": outbound,
        "customer_policy": customer_policy,
        "internal_policy": internal_policy,
        "channel_port": channel_port,
        "platform": platform,
    }


class AuditEntryTest(unittest.TestCase):
    def test_five_accounts_mixed_amounts_and_policies(self) -> None:
        cases = [
            make_entry("91932114", "一盏灯", "29700", "27373.27", "28695.65", "1.085", "1.035"),
            make_entry("91431017", "一盏灯", "19800", "18248.85", "19130.43", "1.085", "1.035"),
            make_entry("93315212", "一盏灯", "20500", "19711.54", "19806.76", "1.04", "1.035"),
            make_entry("91937194", "嘉兴深维智画", "2000", "1904.76", "1869.16", "1.05", "1.07"),
            make_entry("86389816", "翡翠王朝", "10000", "10000", "9950.25", "1", "1.005"),
        ]
        results = [cp.audit_entry(entry) for entry in cases]
        self.assertTrue(all(item.ok for item in results), [item.issues for item in results])

    def test_wrong_outbound_is_blocked_with_expected_value(self) -> None:
        entry = make_entry("86389816", "翡翠王朝", "10000", "10000", "9999.99", "1", "1.005")
        item = cp.audit_entry(entry)
        self.assertFalse(item.ok)
        self.assertTrue(any("9950.25" in issue for issue in item.issues))

    def test_wrong_cash_is_blocked_with_expected_value(self) -> None:
        entry = make_entry("91932114", "一盏灯", "29700", "27000", "28695.65", "1.085", "1.035")
        item = cp.audit_entry(entry)
        self.assertFalse(item.ok)
        self.assertTrue(any("27373.27" in issue for issue in item.issues))

    def test_no_coin_cannot_audit(self) -> None:
        entry = make_entry("86389816", "翡翠王朝", "", "10000", "9950.25", "1", "1.005")
        item = cp.audit_entry(entry)
        self.assertFalse(item.ok)
        self.assertTrue(any("应充值金额" in issue for issue in item.issues))

    def test_invalid_policy_cannot_audit(self) -> None:
        entry = make_entry("86389816", "翡翠王朝", "10000", "10000", "9950.25", "待确认", "1.005")
        item = cp.audit_entry(entry)
        self.assertFalse(item.ok)
        self.assertTrue(any("对客政策" in issue for issue in item.issues))


class PolicyAndMessageTest(unittest.TestCase):
    def test_policy_to_percent(self) -> None:
        self.assertEqual(cp.policy_to_percent("1.085"), "8.5%")
        self.assertEqual(cp.policy_to_percent("1"), "0%")
        self.assertEqual(cp.policy_to_percent("1.005"), "0.5%")

    def test_publish_message_matches_screenshot_format(self) -> None:
        entry = make_entry("86389816", "翡翠王朝", "10000", "10000", "9950.25", "1", "1.005")
        message = cp.format_publish_message([cp.audit_entry(entry)])
        self.assertIn("【充值】", message)
        self.assertIn("渠道合作方：福建云赢", message)
        self.assertIn("客户名称：翡翠王朝", message)
        self.assertIn("充值金额：10000", message)
        self.assertIn("充值账号ID：\n86389816        10000", message)
        self.assertNotIn("投放平台", message)
        self.assertNotIn("实际充值金额", message)
        self.assertNotIn("对内政策", message)
        self.assertIn("对客政策：0%", message)
        self.assertNotIn("收款金额", message)
        self.assertNotIn("打款截图", message)

    def test_parse_publish_command(self) -> None:
        one = cp.parse_publish_command("核算并发布 86389816")
        self.assertIsNotNone(one)
        self.assertEqual(one.account_ids, ["86389816"])
        many = cp.parse_publish_command("@机器人 核算 91932114 91431017 91932114")
        self.assertIsNotNone(many)
        self.assertEqual(many.account_ids, ["91932114", "91431017"])
        self.assertIsNone(cp.parse_publish_command("充值 86389816 100元"))

    def test_parse_republish_override(self) -> None:
        cmd = cp.parse_publish_command("重新发布 86389816")
        self.assertIsNotNone(cmd)
        self.assertTrue(cmd.republish)
        normal = cp.parse_publish_command("核算并发布 86389816")
        self.assertFalse(normal.republish)

    def test_filter_publishable_by_status(self) -> None:
        published = make_entry("86389816", "翡翠王朝", "10000", "10000", "9950.25", "1", "1.005", entry_id="LD-1")
        verified = make_entry("91932114", "一盏灯", "29700", "27373.27", "28695.65", "1.085", "1.035", entry_id="LD-2")
        fresh = make_entry("91431017", "一盏灯", "5000", "4608.29", "4830.92", "1.085", "1.035", entry_id="LD-3")
        published["workflow_status"] = cp.STATUS_PUBLISHED
        verified["workflow_status"] = cp.STATUS_VERIFIED
        fresh["workflow_status"] = ""
        ok, skipped = cp.filter_publishable([published, verified, fresh])
        self.assertEqual([e["entry_id"] for e in ok], ["LD-3"])
        self.assertEqual([e["entry_id"] for e in skipped], ["LD-1", "LD-2"])

    def test_filter_publishable_republish_override(self) -> None:
        published = make_entry("86389816", "翡翠王朝", "10000", "10000", "9950.25", "1", "1.005", entry_id="LD-1")
        published["workflow_status"] = cp.STATUS_PUBLISHED
        ok, skipped = cp.filter_publishable([published], republish=True)
        self.assertEqual(len(ok), 1)
        self.assertEqual(skipped, [])

    def test_skip_notice_mentions_override(self) -> None:
        entry = make_entry("86389816", "翡翠王朝", "10000", "10000", "9950.25", "1", "1.005", entry_id="LD-1")
        entry["workflow_status"] = cp.STATUS_VERIFIED
        notice = cp.format_skip_notice([entry])
        self.assertIn("未重复发布", notice)
        self.assertIn("重新发布", notice)

    def test_audit_report_blocks_on_diff(self) -> None:
        entry = make_entry("86389816", "翡翠王朝", "10000", "10000", "9999.99", "1", "1.005")
        item = cp.audit_entry(entry)
        report = cp.format_audit_report([item], [], blocked=True)
        self.assertIn("已阻断发布", report)


class LedgerIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_xlsx = config.LEDGER_XLSX_PATH
        config.LEDGER_XLSX_PATH = os.path.join(self._tmp.name, "ledger.xlsx")
        excel_store.ensure_workbook()

    def tearDown(self) -> None:
        config.LEDGER_XLSX_PATH = self._orig_xlsx
        self._tmp.cleanup()

    def test_locate_entries_all_rows_of_same_account(self) -> None:
        excel_store.append_entries([
            make_entry("86389816", "翡翠王朝", "10000", "10000", "9950.25", "1", "1.005"),
            make_entry("86389816", "翡翠王朝", "20000", "20000", "19900.50", "1", "1.005"),
            make_entry("91932114", "一盏灯", "29700", "27373.27", "28695.65", "1.085", "1.035"),
        ])
        matched, missing = cp.locate_entries(["86389816", "00000000"])
        self.assertEqual(len(matched), 2)
        self.assertEqual(missing, ["00000000"])

    def test_mark_status_survives_reload(self) -> None:
        saved = excel_store.append_entries([
            make_entry("86389816", "翡翠王朝", "10000", "10000", "9950.25", "1", "1.005")
        ])
        entry_id = saved[0]["entry_id"]
        excel_store.mark_status([entry_id], cp.STATUS_PUBLISHED)
        rows = excel_store.list_entries()
        self.assertEqual(rows[0]["workflow_status"], cp.STATUS_PUBLISHED)

    def test_end_to_end_publish_flow(self) -> None:
        excel_store.append_entries([
            make_entry("86389816", "翡翠王朝", "10000", "10000", "9950.25", "1", "1.005"),
            make_entry("91932114", "一盏灯", "29700", "27373.27", "28695.65", "1.085", "1.035"),
        ])
        command = cp.parse_publish_command("核算并发布 86389816 91932114")
        entries, missing = cp.locate_entries(command.account_ids)
        items = [cp.audit_entry(entry) for entry in entries]
        blocked = any(not item.ok for item in items)
        self.assertFalse(blocked)
        self.assertEqual(missing, [])
        excel_store.mark_status([item.entry_id for item in items], cp.STATUS_PUBLISHED)
        message = cp.format_publish_message(items)
        self.assertEqual(message.count("【充值】"), 2)
        self.assertEqual(len([line for line in message.splitlines() if "：" in line]), 10)
        statuses = [row["workflow_status"] for row in excel_store.list_entries()]
        self.assertEqual(statuses, [cp.STATUS_PUBLISHED, cp.STATUS_PUBLISHED])


class _RecordingChannel:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_text(self, group_id, text, mention_ids=None) -> None:
        self.sent.append((group_id, text))


class ChatTargetTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_registry = config.GROUP_REGISTRY_PATH
        self._orig_publish = config.RPA_PUBLISH_GROUP_ID
        registry_path = os.path.join(self._tmp.name, "groups.json")
        Path(registry_path).write_text(
            json.dumps({
                "groups": [
                    {"group_id": "ext_1", "group_type": "external", "enabled": True,
                     "purpose": "recharge_request", "allow_senders": ["u1"]},
                    {"group_id": "ops_publish", "group_type": "internal", "enabled": True,
                     "purpose": "publish_order", "allow_senders": ["u2"]},
                ]
            },
            ensure_ascii=False),
            encoding="utf-8",
        )
        config.GROUP_REGISTRY_PATH = registry_path
        config.RPA_PUBLISH_GROUP_ID = ""

    def tearDown(self) -> None:
        config.GROUP_REGISTRY_PATH = self._orig_registry
        config.RPA_PUBLISH_GROUP_ID = self._orig_publish
        self._tmp.cleanup()

    def test_publish_group_from_registry_and_config_override(self) -> None:
        self.assertEqual(chat_target.get_publish_group_id(), "ops_publish")
        config.RPA_PUBLISH_GROUP_ID = "ops_override"
        self.assertEqual(chat_target.get_publish_group_id(), "ops_override")

    def test_send_markdown_sends_plain_text_to_publish_group(self) -> None:
        channel = _RecordingChannel()
        ok = asyncio.run(chat_target.send_markdown(channel, "", "结构化充值单"))
        self.assertTrue(ok)
        self.assertEqual(channel.sent, [("ops_publish", "结构化充值单")])


if __name__ == "__main__":
    unittest.main()
