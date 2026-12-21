# -*- coding: utf-8 -*-
"""本地模拟运行：不采购企微底层通讯时，用模拟群完成全链路演练。

组成（三者都在本进程内跑，端口均为本机回环）：
- 模拟企微底层：im_gateway.SimulatedWecomTransport
- 自建网关：im_gateway.ImGateway
- 业务机器人：main.main()（真实 Excel 台账与全部业务处理）

用法：
  python scripts/local_sim.py demo     一键演示：外部群发需求 → 登记台账 → 核算发布 → 回执核验
  python scripts/local_sim.py serve    常驻模拟环境，用 curl 向 /sim/messages 模拟群消息

说明：
- 数据完全隔离在 output/sim/：不读写真实台账 recharge_ledger.xlsx，不推在线智能表格；
- 模拟截图用字节标记 SIM_OCR:<文本> 代替真实图片，本进程把标记还原为 OCR 文本，不调腾讯云 OCR；
- 入口：python scripts/local_sim.py demo | serve
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BASE_DIR = Path(__file__).resolve().parents[1]
SIM_DIR = BASE_DIR / "output" / "sim"

SIM_TOKEN_DEFAULT = "sim-token"
SIM_BOT_ACCOUNT = "sim-bot"
SIM_EXT_GROUP = "ext_recharge_001"
SIM_EXT_SENDER = "external_user_a"
SIM_OPS_GROUP = "ops_recharge_publish"
SIM_OPS_SENDER = "ops_user_a"

SIM_GROUPS = [
    {
        "group_id": SIM_EXT_GROUP,
        "group_type": "external",
        "enabled": True,
        "purpose": "recharge_request",
        "allow_senders": [SIM_EXT_SENDER],
    },
    {
        "group_id": SIM_OPS_GROUP,
        "group_type": "internal",
        "enabled": True,
        "purpose": "publish_order",
        "allow_senders": [SIM_OPS_SENDER],
    },
]

SIM_OCR_PREFIX = b"SIM_OCR:"

DEMAND_TEMPLATE = """下单日期：2026-12-17
投放平台：ADQ
渠道合作方：福建云赢
客户名称：翡翠王朝
充值账号ID：86389816
对客政策：0%
充值金额：10000
对内政策：0.5%"""

RECEIPT_TEXT = """资金账户记录
2026-12-16 14:00:00
云南翡翠王朝网络科技有限公司
86389816
子账号
gdt-k-33-123456-86389816-215699540678-94
服务商转账(转出)
支出
10,000.00"""


def bootstrap_env() -> dict[str, str]:
    """在导入 config 之前设置隔离的模拟环境变量（覆盖 .env 中的生产配置）。"""
    SIM_DIR.mkdir(parents=True, exist_ok=True)
    callback_port = int(os.environ.get("SIM_CALLBACK_PORT") or 18080)
    gateway_port = int(os.environ.get("SIM_GATEWAY_PORT") or 19000)
    token = os.environ.get("SIM_RPA_TOKEN") or SIM_TOKEN_DEFAULT
    settings = {
        "LEDGER_XLSX_PATH": str(SIM_DIR / "recharge_ledger.xlsx"),
        "SMARTSHEET_WEBHOOK_URL": "",
        "LOG_TO_FILE": "false",
        "RPA_TOKEN": token,
        "RPA_BOT_ACCOUNT_ID": SIM_BOT_ACCOUNT,
        "RPA_BASE_URL": f"http://127.0.0.1:{gateway_port}",
        "RPA_CALLBACK_HOST": "127.0.0.1",
        "RPA_CALLBACK_PORT": str(callback_port),
        "RPA_CALLBACK_PATH": "/rpa/events",
        "GROUP_REGISTRY_PATH": str(SIM_DIR / "group_registry.json"),
        "RPA_PUBLISH_GROUP_ID": "",
        "GATEWAY_HOST": "127.0.0.1",
        "GATEWAY_PORT": str(gateway_port),
        "TENCENT_OCR_ENABLED": "false",
    }
    os.environ.update(settings)
    (SIM_DIR / "group_registry.json").write_text(
        json.dumps({"groups": SIM_GROUPS}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return settings


def _clear_sim_data() -> None:
    for name in (
        "recharge_ledger.xlsx",
        "recharge_ledger.xlsx.tmp",
        "recharge_ledger.lock",
        "pending_ledger_entries.json",
        "user_map.json",
        "chat_target.json",
    ):
        try:
            (SIM_DIR / name).unlink()
        except FileNotFoundError:
            pass


def install_sim_ocr() -> None:
    """用标记还原代替真实 OCR：截图字节 = SIM_OCR_PREFIX + 文本。"""
    from ocr import ocr_tencent

    def recognize_image_bytes(image_bytes: bytes) -> str | None:
        if image_bytes.startswith(SIM_OCR_PREFIX):
            return image_bytes[len(SIM_OCR_PREFIX):].decode("utf-8", errors="replace")
        return None

    ocr_tencent.recognize_image_bytes = recognize_image_bytes


def sim_image_item(text: str, filename: str = "receipt.png") -> dict[str, str]:
    data = SIM_OCR_PREFIX + text.encode("utf-8")
    return {
        "filename": filename,
        "content_base64": base64.b64encode(data).decode("ascii"),
    }


def _gateway_call(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    import config

    url = f"http://{config.GATEWAY_HOST}:{config.GATEWAY_PORT}{path}"
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-RPA-Token": config.RPA_TOKEN,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = {"error": body}
        parsed["http_status"] = exc.code
        return parsed


async def sim_send(
    group_id: str,
    sender_id: str,
    content: str = "",
    images: list[dict[str, str]] | None = None,
    mention_bot: bool = True,
    sender_name: str = "",
    msg_id: str = "",
) -> dict[str, Any]:
    payload = {
        "group_id": group_id,
        "sender_id": sender_id,
        "sender_name": sender_name or sender_id,
        "content": content,
        "mention_bot": mention_bot,
        "images": images or [],
    }
    if msg_id:
        payload["msg_id"] = msg_id
    return await asyncio.to_thread(_gateway_call, "POST", "/sim/messages", payload)


async def sim_outbox() -> list[dict[str, Any]]:
    data = await asyncio.to_thread(_gateway_call, "GET", "/sim/outbox", None)
    return list(data.get("messages") or [])


async def wait_outbox(
    predicate,
    start_index: int,
    timeout: float = 15.0,
) -> tuple[int, list[dict[str, Any]]]:
    """等待 outbox 从 start_index 起出现满足条件的消息，返回（下标, 全部消息）。"""
    deadline = time.monotonic() + timeout
    messages: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        messages = await sim_outbox()
        for index in range(start_index, len(messages)):
            if predicate(messages[index]):
                return index, messages
        await asyncio.sleep(0.1)
    raise TimeoutError(f"等待模拟群发送记录超时：{messages[start_index:]}")


async def _wait_port(host: str, port: int, bot_task: asyncio.Task, timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if bot_task.done():
            error = None if bot_task.cancelled() else bot_task.exception()
            raise RuntimeError(f"机器人启动失败：{error or '进程已退出（请检查上方日志）'}")
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=0.5
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return
        except Exception:
            await asyncio.sleep(0.1)
    raise RuntimeError(f"等待机器人回调端口 {host}:{port} 超时（是否被占用？可改 SIM_CALLBACK_PORT）")


async def start_stack(fresh: bool = True):
    """启动模拟环境：准备隔离台账 → 启动机器人 → 启动模拟网关。"""
    if fresh:
        _clear_sim_data()
    import config
    import main
    from channels import im_gateway
    from ledger import excel_store

    excel_store.ensure_workbook()
    seed = BASE_DIR / "output" / "customer_seed.json"
    if seed.exists():
        for record in json.loads(seed.read_text(encoding="utf-8")):
            if excel_store.get_customer_account(record["account_id"]) is None:
                excel_store.upsert_customer_account(
                    record["account_id"], record["customer_name"], record["entity_name"], source="种子"
                )

    bot_task = asyncio.create_task(main.main())
    try:
        await _wait_port(config.RPA_CALLBACK_HOST, config.RPA_CALLBACK_PORT, bot_task)
    except Exception:
        bot_task.cancel()
        raise
    transport = im_gateway.SimulatedWecomTransport(config.RPA_BOT_ACCOUNT_ID)
    gateway = im_gateway.build_gateway(transport=transport)
    await gateway.start()
    return gateway, transport, bot_task


async def stop_stack(gateway, bot_task) -> None:
    await gateway.stop()
    bot_task.cancel()
    try:
        await bot_task
    except (asyncio.CancelledError, Exception):
        pass


def _print_block(prefix: str, text: str) -> None:
    for line in text.splitlines() or [""]:
        print(f"{prefix}{line}")


async def run_demo() -> None:
    bootstrap_env()
    install_sim_ocr()
    import config
    from ledger import excel_store

    print("=" * 60)
    print("本地模拟全链路演示（模拟企微底层 + 自建网关 + 业务机器人）")
    print(f"模拟台账：{config.LEDGER_XLSX_PATH}")
    print(f"网关：http://{config.GATEWAY_HOST}:{config.GATEWAY_PORT}   机器人回调：http://{config.RPA_CALLBACK_HOST}:{config.RPA_CALLBACK_PORT}{config.RPA_CALLBACK_PATH}")
    print("=" * 60)

    gateway, _transport, bot_task = await start_stack(fresh=True)
    try:
        # 步骤 1：外部需求群发充值需求
        before = len(await sim_outbox())
        result = await sim_send(SIM_EXT_GROUP, SIM_EXT_SENDER, DEMAND_TEMPLATE)
        if not result.get("ok"):
            raise RuntimeError(f"模拟消息注入失败：{result}")
        index, messages = await wait_outbox(
            lambda item: item.get("type") == "text" and item.get("content") == "已登记台账",
            start_index=before,
        )
        print("[1] 外部需求群 external_user_a @机器人 发送充值需求")
        _print_block("    机器人回复：", messages[index]["content"])
        entry = excel_store.list_entries()[-1]
        print(
            f"    台账新增：{entry['entry_id']}｜账户 {entry['account_id']}｜应充值 "
            f"{entry['recharge_amount_coin']}｜状态「{entry['workflow_status'] or '空'}」"
        )

        # 步骤 2：内部充值发布群发核算并发布指令
        before = len(await sim_outbox())
        result = await sim_send(SIM_OPS_GROUP, SIM_OPS_SENDER, "核算并发布 86389816")
        if not result.get("ok"):
            raise RuntimeError(f"模拟消息注入失败：{result}")
        idx_report, messages = await wait_outbox(
            lambda item: "核算通过" in str(item.get("content", "")),
            start_index=before,
        )
        idx_publish, messages = await wait_outbox(
            lambda item: "实际充值金额：9950.25" in str(item.get("content", "")),
            start_index=before,
        )
        print("[2] 内部充值发布群 ops_user_a @机器人 发送「核算并发布 86389816」")
        print("    核算回复：")
        _print_block("      ", messages[idx_report]["content"])
        print(f"    发布到充值群（{messages[idx_publish]['group_id']}）的充值单：")
        _print_block("      ", messages[idx_publish]["content"])
        entry = excel_store.list_entries()[-1]
        print(f"    台账状态更新为「{entry['workflow_status']}」")

        # 步骤 3：内部充值发布群发回执截图（模拟 OCR）
        before = len(await sim_outbox())
        result = await sim_send(
            SIM_OPS_GROUP,
            SIM_OPS_SENDER,
            "",
            images=[sim_image_item(RECEIPT_TEXT)],
        )
        if not result.get("ok"):
            raise RuntimeError(f"模拟消息注入失败：{result}")
        idx_ok, messages = await wait_outbox(
            lambda item: "核验金额、账户无误" in str(item.get("content", "")),
            start_index=before,
        )
        print("[3] 内部充值发布群 ops_user_a @机器人 发送回执截图（模拟 OCR）")
        print("    机器人回复：")
        _print_block("      ", messages[idx_ok]["content"])
        entry = excel_store.list_entries()[-1]
        print(f"    台账状态更新为「{entry['workflow_status']}」")
        print("=" * 60)
        print("演示完成：需求登记 → 核算发布 → 回执核验 全链路通过（模拟数据在 output/sim/）")
    finally:
        await stop_stack(gateway, bot_task)


async def run_serve(fresh: bool = False) -> None:
    settings = bootstrap_env()
    install_sim_ocr()
    import config

    gateway, _transport, bot_task = await start_stack(fresh=fresh)
    print("=" * 60)
    print("本地模拟环境已就绪（Ctrl+C 退出）")
    print(f"模拟台账：{config.LEDGER_XLSX_PATH}")
    print(f"网关地址：http://{config.GATEWAY_HOST}:{config.GATEWAY_PORT}")
    print(f"机器人回调：http://{config.RPA_CALLBACK_HOST}:{config.RPA_CALLBACK_PORT}{config.RPA_CALLBACK_PATH}")
    print("请求头统一带：X-RPA-Token: " + settings["RPA_TOKEN"])
    print("-" * 60)
    print("模拟外部需求群发文字（示例）：")
    print(
        'curl -X POST http://127.0.0.1:%s/sim/messages -H "Content-Type: application/json" '
        '-H "X-RPA-Token: %s" -d @- <<\'JSON\'\n'
        '  {"group_id": "%s", "sender_id": "%s", "content": "下单日期：2026-12-17\\n投放平台：ADQ\\n渠道合作方：福建云赢\\n'
        '客户名称：翡翠王朝\\n充值账号ID：86389816\\n对客政策：0%%\\n充值金额：10000\\n对内政策：0.5%%"}\n'
        'JSON'
        % (config.GATEWAY_PORT, settings["RPA_TOKEN"], SIM_EXT_GROUP, SIM_EXT_SENDER)
    )
    print("模拟内部发布群发指令：group_id=%s sender_id=%s content=核算并发布 86389816" % (SIM_OPS_GROUP, SIM_OPS_SENDER))
    print("查看机器人发出的消息：curl -H \"X-RPA-Token: %s\" http://127.0.0.1:%s/sim/outbox" % (settings["RPA_TOKEN"], config.GATEWAY_PORT))
    print("清空模拟记录：curl -X POST -H \"X-RPA-Token: %s\" http://127.0.0.1:%s/sim/reset" % (settings["RPA_TOKEN"], config.GATEWAY_PORT))
    print("=" * 60)
    try:
        await asyncio.Event().wait()
    finally:
        await stop_stack(gateway, bot_task)


def main() -> None:
    parser = argparse.ArgumentParser(description="本地模拟环境：模拟企微底层 + 自建网关 + 业务机器人")
    parser.add_argument("action", nargs="?", choices=("demo", "serve"), default="demo")
    parser.add_argument("--fresh", action="store_true", help="serve 前清空 output/sim 下的模拟台账与队列")
    args = parser.parse_args()
    try:
        if args.action == "demo":
            asyncio.run(run_demo())
        else:
            asyncio.run(run_serve(fresh=args.fresh))
    except KeyboardInterrupt:
        print("\n已退出模拟环境")


if __name__ == "__main__":
    main()
