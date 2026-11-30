# -*- coding: utf-8 -*-
"""
千川充值全流程 Mock 验证脚本
==========================================
不连接企微服务器，用 MockClient 模拟 WSClient 的全部对外收发能力，
按真机抓包确认的帧结构驱动 main.py 的真实业务处理函数，验证完整闭环：

  快进指令 -> 余额校验(模拟) -> 确认卡 -> 确认创建 -> 指引卡/执行卡
  -> 开始执行 -> 单聊截图归档 -> 状态转已完成 -> 通知卡 -> 查询核验

数据与凭证全部隔离在 mock_run/ 目录，不污染正式数据库。
运行: python scripts/mock_flow.py
"""
import asyncio
import shutil
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any

# 允许脚本从 scripts/ 目录运行时仍能 import 根目录的业务模块
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# ========== 1. 在 import 业务模块前隔离存储路径 ==========

import config

MOCK_DIR = Path(__file__).parent / "mock_run"
if MOCK_DIR.exists():
    shutil.rmtree(MOCK_DIR)
MOCK_DIR.mkdir(parents=True)
config.DB_PATH = str(MOCK_DIR / "recharge_orders.db")
config.EVIDENCE_DIR = str(MOCK_DIR / "evidence")

import database
import main

# 测试用固定身份
USERID = "mock_user_001"
GROUP_CHATID = "wr_mock_group_001"

# 检查结果收集器: (检查项, 是否通过, 说明)
CHECK_RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, passed: bool, detail: str = "") -> None:
    """记录一项检查结果"""
    CHECK_RESULTS.append((name, passed, detail))
    flag = "[PASS]" if passed else "[FAIL]"
    print(f"  {flag} {name}" + (f" -- {detail}" if detail else ""))


# ========== 2. Mock 企微机器人客户端 ==========

class MockClient:
    """
    模拟 wecom_aibot_sdk.WSClient 的对外方法。
    所有出站消息留痕到 outbox，供步骤断言与内容展示。
    """

    def __init__(self) -> None:
        self.outbox: list[tuple[str, Any]] = []

    async def reply(self, frame: dict[str, Any], body: dict[str, Any]) -> None:
        self.outbox.append(("reply", body))

    async def reply_template_card(self, frame: dict[str, Any], card: dict[str, Any]) -> None:
        self.outbox.append(("reply_card", card))

    async def send_message(self, target: str, body: dict[str, Any]) -> None:
        self.outbox.append(("send", body))

    async def update_template_card(self, frame: dict[str, Any], card: dict[str, Any]) -> None:
        self.outbox.append(("update_card", card))

    async def download_file(self, url: str, aeskey: str | None = None) -> dict[str, Any]:
        # 返回一个最小合法 PNG（1x1 像素）的字节，模拟 SDK 解密后的素材
        png_bytes = bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
            "890000000d49444154789c6360000002000100ffff03000006000557bfab4400"
            "00000049454e44ae426082"
        )
        return {"buffer": png_bytes, "filename": "mock_evidence.png"}


# ========== 3. 真机帧结构构造器 ==========

def _req_id() -> str:
    return f"mock_req_{uuid.uuid4().hex[:16]}"


def text_frame(chatid: str, chattype: str, content: str) -> dict[str, Any]:
    """构造文本消息帧（结构与真机 aibot_msg_callback 一致）"""
    body: dict[str, Any] = {
        "msgid": uuid.uuid4().hex,
        "aibotid": config.BOT_ID,
        "chattype": chattype,
        "from": {"userid": USERID},
        "msgtype": "text",
        "response_url": "https://qyapi.weixin.qq.com/mock-response-url",
        "text": {"content": content},
    }
    if chatid:
        body["chatid"] = chatid
    return {"cmd": "aibot_msg_callback", "headers": {"req_id": _req_id()}, "body": body}


def card_event_frame(chatid: str, event_key: str, task_id: str) -> dict[str, Any]:
    """构造模板卡片按钮事件帧（结构与真机 aibot_event_callback 一致）"""
    return {
        "cmd": "aibot_event_callback",
        "headers": {"req_id": _req_id()},
        "body": {
            "msgid": uuid.uuid4().hex,
            "aibotid": config.BOT_ID,
            "chatid": chatid,
            "chattype": "group",
            "from": {"userid": USERID},
            "msgtype": "event",
            "response_url": "https://qyapi.weixin.qq.com/mock-response-url",
            "event": {
                "eventtype": "template_card_event",
                "template_card_event": {
                    "card_type": "button_interaction",
                    "event_key": event_key,
                    "task_id": task_id,
                },
            },
        },
    }


def image_frame(userid: str) -> dict[str, Any]:
    """构造单聊图片消息帧（真机图片回调仅单聊会推送）"""
    return {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": _req_id()},
        "body": {
            "msgid": uuid.uuid4().hex,
            "aibotid": config.BOT_ID,
            "chattype": "single",
            "from": {"userid": userid},
            "msgtype": "image",
            "response_url": "https://qyapi.weixin.qq.com/mock-response-url",
            "image": {
                "media_id": "mock_media_001",
                "url": "https://mock.example.com/evidence.png",
                "aeskey": "mock_aeskey",
            },
        },
    }


# ========== 4. 出站消息展示 ==========

def _as_card(payload: Any) -> dict[str, Any] | None:
    """
    归一化取卡片体，兼容两种出站形态：
    - reply_template_card/update_template_card: payload 本身就是 card（含 card_type）
    - send_message/reply: payload 是消息体（msgtype=template_card，卡片在 template_card 字段）
    """
    if not isinstance(payload, dict):
        return None
    if "card_type" in payload:
        return payload
    if payload.get("msgtype") == "template_card":
        return payload["template_card"]
    return None


def dump_outbox(client: MockClient, title: str) -> None:
    """打印本步骤机器人的全部出站消息摘要"""
    print(f"\n--- {title}：机器人出站 {len(client.outbox)} 条 ---")
    for kind, payload in client.outbox:
        if isinstance(payload, dict) and payload.get("msgtype") == "markdown":
            print(f"  [{kind}] markdown: {payload['markdown']['content'][:80]}")
        else:
            card = _as_card(payload)
            if card:
                title_text = card.get("main_title", {}).get("title", "")
                buttons = [b.get("text", "") for b in card.get("button_list", [])]
                print(f"  [{kind}] 卡片({card.get('card_type')}): {title_text}"
                      + (f" | 按钮: {buttons}" if buttons else ""))
            else:
                print(f"  [{kind}] {payload}")


def last_card(client: MockClient) -> dict[str, Any]:
    """取 outbox 中最后一张卡片的卡片体"""
    for _, payload in reversed(client.outbox):
        card = _as_card(payload)
        if card:
            return card
    raise AssertionError("outbox 中没有卡片消息")


# ========== 5. 全流程驱动 ==========

async def run() -> None:
    database.init_db()
    mock_client = MockClient()
    main._client = mock_client  # 注入，替换真实 WSClient

    print("=" * 60)
    print("千川充值全流程 Mock 验证（数据隔离目录: mock_run/）")
    print("=" * 60)

    # ---------- 步骤 1：群聊快进指令，期望收到确认卡 ----------
    print("\n[步骤1] 群聊发送快进指令（模拟千川余额查询）")
    await main.handle_text_message(text_frame(
        GROUP_CHATID, "group",
        "@渠道充值助手 #充值 平台=千川 客户=测试广告公司 账户=1234567 金额=5000",
    ))
    dump_outbox(mock_client, "步骤1")

    confirm_card = last_card(mock_client)
    task_id = confirm_card.get("task_id", "")
    card_rows = {row["keyname"]: row["value"]
                 for row in confirm_card.get("horizontal_content_list", [])}
    check("步骤1 收到按钮型确认卡", confirm_card.get("card_type") == "button_interaction")
    check("步骤1 确认卡带 task_id", bool(task_id), task_id)
    check("步骤1 余额已由 mock 接口查询并回填", "当前余额" in card_rows, card_rows.get("当前余额", ""))
    check("步骤1 充值金额正确", card_rows.get("充值金额") == "¥5,000.00", card_rows.get("充值金额", ""))
    check("步骤1 账户ID正确", card_rows.get("账户ID") == "1234567")
    step1_outbox_count = len(mock_client.outbox)

    # ---------- 步骤 2：点击「确认创建」，期望建单并下发指引/执行卡 ----------
    print("\n[步骤2] 点击确认卡按钮「确认创建」")
    mock_client.outbox.clear()
    await main.handle_template_card_event(
        card_event_frame(GROUP_CHATID, "btn_confirm", task_id)
    )
    dump_outbox(mock_client, "步骤2")

    kinds = [k for k, _ in mock_client.outbox]
    order = database.find_orders_by_customer("测试广告公司", limit=1)[0]
    order_id = order["order_id"]
    check("步骤2 原确认卡被更新为回执", "update_card" in kinds)
    check("步骤2 主动推送 2 张新卡(指引+执行)", kinds.count("send") == 2, str(kinds))
    check("步骤2 数据库已建单", bool(order_id), order_id)
    check("步骤2 初始状态为 confirmed", order["status"] == "confirmed", order["status"])
    check("步骤2 mock 余额已写入账单", order["balance_before"] is not None,
          f"balance_before={order['balance_before']}")

    # ---------- 步骤 3：点击「开始执行充值」，期望状态转执行中 ----------
    print("\n[步骤3] 点击执行卡按钮「开始执行充值」")
    mock_client.outbox.clear()
    await main.handle_template_card_event(
        card_event_frame(GROUP_CHATID, f"exec_start_{order_id}", f"exec_{order_id}")
    )
    dump_outbox(mock_client, "步骤3")

    order = database.get_order(order_id)
    check("步骤3 状态流转为 executing", order["status"] == "executing", order["status"])
    check("步骤3 执行时间已记录", bool(order["executing_at"]), order["executing_at"] or "空")

    # ---------- 步骤 3.5：执行中同账户再次发起，期望被并发规则拦截 ----------
    print("\n[步骤3.5] 同一账户在执行中再次发起充值（并发冲突拦截）")
    mock_client.outbox.clear()
    await main.handle_text_message(text_frame(
        GROUP_CHATID, "group",
        "@渠道充值助手 #充值 平台=千川 客户=测试广告公司 账户=1234567 金额=2000",
    ))
    blocked = any(
        p.get("msgtype") == "markdown" and "已有未完成" in p["markdown"]["content"]
        for _, p in mock_client.outbox
    )
    check("步骤3.5 同账户未完成单被拦截", blocked)
    second_orders = database.find_orders_by_customer("测试广告公司", limit=5)
    check("步骤3.5 拦截后未产生新账单", len(second_orders) == 1, f"账单数={len(second_orders)}")

    # ---------- 步骤 4：单聊发送截图，期望归档并转已完成 ----------
    print("\n[步骤4] 在单聊窗口发送充值成功截图")
    mock_client.outbox.clear()
    await main.handle_image_message(image_frame(USERID))
    dump_outbox(mock_client, "步骤4")

    order = database.get_order(order_id)
    evidence_path = Path(order["evidence_path"]) if order["evidence_path"] else None
    check("步骤4 凭证文件真实落盘", evidence_path is not None and evidence_path.exists(),
          str(evidence_path))
    check("步骤4 状态流转为 completed", order["status"] == "completed", order["status"])
    check("步骤4 完成时间已记录", bool(order["completed_at"]), order["completed_at"] or "空")
    notify_cards = [_as_card(p) for _, p in mock_client.outbox if _as_card(p)]
    check("步骤4 已下发客户通知模板卡",
          any(c and c.get("card_type") == "button_interaction" for c in notify_cards))

    # ---------- 步骤 5：查询类指令 ----------
    print("\n[步骤5] 查询指令验证（#查询 / #我的充值）")
    mock_client.outbox.clear()
    await main.handle_text_message(text_frame("", "single", f"#查询 {order_id}"))
    detail_card = last_card(mock_client)
    check("步骤5 #查询 返回详情卡", detail_card.get("card_type") == "text_notice")

    mock_client.outbox.clear()
    await main.handle_text_message(text_frame("", "single", "#我的充值"))
    my_list = [p for k, p in mock_client.outbox if p.get("msgtype") == "markdown"]
    check("步骤5 #我的充值 返回列表", bool(my_list) and order_id in my_list[0]["markdown"]["content"])

    # ---------- 步骤 6：终态核验（状态机日志 + 目录结构） ----------
    print("\n[步骤6] 终态核验：状态机流转日志与文件结构")
    with sqlite3.connect(config.DB_PATH) as conn:
        logs = conn.execute(
            "SELECT from_state, to_state, remark FROM state_log WHERE order_id = ? ORDER BY id",
            (order_id,),
        ).fetchall()
    chain = " -> ".join(to_state for _, to_state, _ in logs)
    print("  状态流转链: " + chain)
    check("步骤6 流转链完整(confirmed->executing->completed)",
          chain == "confirmed -> executing -> completed", chain)

    evidence_files = list(Path(config.EVIDENCE_DIR).rglob("*.*"))
    check("步骤6 evidence 目录存在 1 个凭证文件", len(evidence_files) == 1,
          str([f.name for f in evidence_files]))

    # ========== 汇总 ==========
    print("\n" + "=" * 60)
    total = len(CHECK_RESULTS)
    passed = sum(1 for _, ok, _ in CHECK_RESULTS if ok)
    print(f"Mock 全流程结果: {passed}/{total} 项通过")
    print("=" * 60)
    if passed != total:
        failed = [name for name, ok, _ in CHECK_RESULTS if not ok]
        print("未通过项: " + "；".join(failed))
        raise SystemExit(1)
    print("全部通过，千川充值业务闭环在 mock 环境下端到端跑通。")
    print(f"数据库: {config.DB_PATH}")
    print(f"凭证目录: {config.EVIDENCE_DIR}")


if __name__ == "__main__":
    asyncio.run(run())
