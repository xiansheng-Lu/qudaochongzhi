# -*- coding: utf-8 -*-
"""自建网关与本地模拟环境回归测试。

1. GatewayContractTest：网关对机器人的收发出站契约、鉴权与模拟注入接口；
2. FullChainSimTest：模拟企微底层 + 网关 + 真实机器人 main() 全链路
   （外部群需求 → 登记台账 → 核算发布 → 回执核验）。
"""
import asyncio
import base64
import json
import os
import socket
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

os.environ["LOG_TO_FILE"] = "false"

import config
import main
from channels import http_kit, im_gateway
from handlers import common as handler_common
from ledger import excel_store
from ocr import ocr_tencent
from scripts import local_sim


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http(
    method: str,
    url: str,
    payload: dict | None = None,
    token: str | None = "gw-token",
) -> tuple[int, bytes, str]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token is not None:
        headers["X-RPA-Token"] = token
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), ""


class GatewayContractTest(unittest.TestCase):
    def test_outbound_contract_auth_and_simulation(self) -> None:
        async def scenario() -> None:
            captured: list[tuple[dict[str, str], dict]] = []

            async def fake_bot(reader, writer) -> None:
                try:
                    _method, _path, headers, body = await http_kit.read_http_request(reader)
                    captured.append((headers, json.loads(body.decode("utf-8"))))
                    await http_kit.write_json_response(writer, 200, {"ok": True})
                except Exception:
                    pass
                finally:
                    try:
                        writer.close()
                        await writer.wait_closed()
                    except Exception:
                        pass

            bot_server = await asyncio.start_server(fake_bot, "127.0.0.1", 0)
            bot_port = bot_server.sockets[0].getsockname()[1]
            transport = im_gateway.SimulatedWecomTransport("sim-bot")
            gateway = im_gateway.ImGateway(
                host="127.0.0.1",
                port=0,
                token="gw-token",
                bot_callback_url=f"http://127.0.0.1:{bot_port}/rpa/events",
                transport=transport,
                bot_account_id="sim-bot",
            )
            await gateway.start()
            port = gateway.address[1]
            base = f"http://127.0.0.1:{port}"
            try:
                # 鉴权：缺令牌/错令牌 401
                status, _body, _ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/send_text",
                    {"group_id": "g1", "content": "hi"}, None,
                )
                self.assertEqual(status, 401)
                status, _body, _ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/send_text",
                    {"group_id": "g1", "content": "hi"}, "wrong",
                )
                self.assertEqual(status, 401)

                # send_text -> 记录到模拟群 outbox
                status, body, _ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/send_text",
                    {"group_id": "g1", "content": "你好", "mention_ids": ["u1"]},
                )
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)["ok"])
                self.assertEqual(transport.outbox[-1]["type"], "text")
                self.assertEqual(transport.outbox[-1]["group_id"], "g1")
                self.assertEqual(transport.outbox[-1]["content"], "你好")
                self.assertEqual(transport.outbox[-1]["mention_ids"], ["u1"])

                # send_image -> 解码并记录
                encoded = base64.b64encode(b"img-bytes").decode("ascii")
                status, _body, _ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/send_image",
                    {"group_id": "g1", "image_base64": encoded, "filename": "pic.png"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(transport.outbox[-1]["type"], "image")
                self.assertEqual(transport.outbox[-1]["filename"], "pic.png")
                self.assertEqual(transport.outbox[-1]["size"], len(b"img-bytes"))

                # 发送参数缺失 -> 400；未知媒体下载 -> 404
                status, _body, _ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/send_text", {"group_id": "g1", "content": ""}
                )
                self.assertEqual(status, 400)
                status, _body, _ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/download_image", {"url": "sim://media/missing"}
                )
                self.assertEqual(status, 404)

                # 模拟注入：带 @机器人 与图片，转发到机器人回调
                image_payload = {
                    "group_id": "ext-1",
                    "sender_id": "u-a",
                    "content": "@机器人 充值",
                    "images": [{
                        "filename": "shot.png",
                        "content_base64": base64.b64encode(b"raw-shot").decode("ascii"),
                    }],
                }
                status, body, _ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/sim/messages", image_payload
                )
                self.assertEqual(status, 200)
                result = json.loads(body)
                self.assertTrue(result["ok"])
                self.assertEqual(len(captured), 1)
                headers, forwarded = captured[0]
                self.assertEqual(headers.get("x-rpa-token"), "gw-token")
                self.assertEqual(forwarded["channel"], "wecom-rpa")
                self.assertEqual(forwarded["group_id"], "ext-1")
                self.assertEqual(forwarded["sender_id"], "u-a")
                self.assertEqual(forwarded["mention_ids"], ["sim-bot"])
                self.assertTrue(forwarded["msg_id"])
                self.assertEqual(forwarded["images"][0]["url"], result["image_urls"][0])

                # download_image 取回模拟图片原始字节
                status, body, ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/download_image",
                    {"url": forwarded["images"][0]["url"], "aeskey": ""},
                )
                self.assertEqual(status, 200)
                self.assertEqual(body, b"raw-shot")
                self.assertEqual(ctype, "application/octet-stream")

                # 模拟不 @机器人：mention_ids 为空
                status, body, _ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/sim/messages",
                    {"group_id": "ext-1", "sender_id": "u-a", "content": "hi", "mention_bot": False},
                )
                self.assertEqual(status, 200)
                self.assertEqual(captured[-1][1]["mention_ids"], [])

                # 查看 outbox 与清空
                status, body, _ctype = await asyncio.to_thread(
                    _http, "GET", f"{base}/sim/outbox", None
                )
                self.assertEqual(status, 200)
                self.assertEqual(len(json.loads(body)["messages"]), 2)
                status, _body, _ctype = await asyncio.to_thread(
                    _http, "POST", f"{base}/sim/reset", {}
                )
                self.assertEqual(status, 200)
                self.assertEqual(transport.outbox, [])
            finally:
                await gateway.stop()
                bot_server.close()
                await bot_server.wait_closed()

        asyncio.run(scenario())


class FullChainSimTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._saved_config = {
            name: getattr(config, name)
            for name in (
                "LEDGER_XLSX_PATH", "GROUP_REGISTRY_PATH", "SMARTSHEET_WEBHOOK_URL",
                "RPA_TOKEN", "RPA_BOT_ACCOUNT_ID", "RPA_BASE_URL",
                "RPA_CALLBACK_HOST", "RPA_CALLBACK_PORT", "RPA_CALLBACK_PATH",
                "RPA_PUBLISH_GROUP_ID", "GATEWAY_HOST", "GATEWAY_PORT",
                "TENCENT_OCR_ENABLED",
            )
        }
        self._orig_channel = handler_common.get_channel()
        self._orig_sheet_dirty = handler_common._smartsheet_dirty
        self._orig_seen = main._seen_msg_ids.copy()
        self._orig_lock_handle = main._lock_handle
        self._orig_recognize = ocr_tencent.recognize_image_bytes
        main._seen_msg_ids.clear()

        callback_port = _free_port()
        gateway_port = _free_port()
        registry_path = os.path.join(self._tmp.name, "groups.json")
        Path(registry_path).write_text(
            json.dumps({"groups": local_sim.SIM_GROUPS}, ensure_ascii=False),
            encoding="utf-8",
        )
        config.LEDGER_XLSX_PATH = os.path.join(self._tmp.name, "ledger.xlsx")
        config.GROUP_REGISTRY_PATH = registry_path
        config.SMARTSHEET_WEBHOOK_URL = ""
        config.RPA_TOKEN = "sim-token"
        config.RPA_BOT_ACCOUNT_ID = "sim-bot"
        config.RPA_BASE_URL = f"http://127.0.0.1:{gateway_port}"
        config.RPA_CALLBACK_HOST = "127.0.0.1"
        config.RPA_CALLBACK_PORT = callback_port
        config.RPA_CALLBACK_PATH = "/rpa/events"
        config.RPA_PUBLISH_GROUP_ID = ""
        config.GATEWAY_HOST = "127.0.0.1"
        config.GATEWAY_PORT = gateway_port
        config.TENCENT_OCR_ENABLED = False

        def fake_recognize(image_bytes: bytes):
            prefix = local_sim.SIM_OCR_PREFIX
            if image_bytes.startswith(prefix):
                return image_bytes[len(prefix):].decode("utf-8", errors="replace")
            return None

        ocr_tencent.recognize_image_bytes = fake_recognize
        excel_store.ensure_workbook()
        excel_store.upsert_customer_account(
            "86389816", "翡翠王朝", "云南翡翠王朝网络科技有限公司", source="种子"
        )

    def tearDown(self) -> None:
        handle = main._lock_handle
        if handle is not None and handle is not self._orig_lock_handle:
            try:
                handle.close()
            except Exception:
                pass
        main._lock_handle = self._orig_lock_handle
        for name, value in self._saved_config.items():
            setattr(config, name, value)
        handler_common.set_channel(self._orig_channel)
        handler_common._smartsheet_dirty = self._orig_sheet_dirty
        main._seen_msg_ids.clear()
        main._seen_msg_ids.update(self._orig_seen)
        ocr_tencent.recognize_image_bytes = self._orig_recognize
        self._tmp.cleanup()

    def test_full_chain_demand_publish_receipt(self) -> None:
        async def scenario() -> None:
            bot_task = asyncio.create_task(main.main())
            try:
                await local_sim._wait_port(
                    config.RPA_CALLBACK_HOST, config.RPA_CALLBACK_PORT, bot_task
                )
                transport = im_gateway.SimulatedWecomTransport(config.RPA_BOT_ACCOUNT_ID)
                gateway = im_gateway.build_gateway(transport=transport)
                await gateway.start()
                try:
                    # 未 @机器人：不处理
                    result = await local_sim.sim_send(
                        local_sim.SIM_EXT_GROUP, local_sim.SIM_EXT_SENDER,
                        local_sim.DEMAND_TEMPLATE, mention_bot=False,
                    )
                    self.assertTrue(result["ok"])
                    await asyncio.sleep(0.3)
                    self.assertEqual(transport.outbox, [])
                    self.assertEqual(excel_store.list_entries(), [])

                    # 外部需求群 @机器人 发需求 -> 登记台账
                    result = await local_sim.sim_send(
                        local_sim.SIM_EXT_GROUP, local_sim.SIM_EXT_SENDER,
                        local_sim.DEMAND_TEMPLATE,
                    )
                    self.assertTrue(result["ok"])
                    idx, messages = await local_sim.wait_outbox(
                        lambda item: item.get("content") == "已登记台账", 0
                    )
                    self.assertEqual(messages[idx]["group_id"], local_sim.SIM_EXT_GROUP)
                    entries = excel_store.list_entries()
                    self.assertEqual(len(entries), 1)
                    entry = entries[0]
                    self.assertEqual(entry["account_id"], "86389816")
                    self.assertEqual(entry["recharge_amount_coin"], "10000.00")
                    self.assertEqual(entry["order_amount_cash"], "10000.00")
                    self.assertEqual(entry["outbound_payment_amount"], "9950.25")
                    self.assertEqual(entry["workflow_status"], "")

                    # 内部发布群：核算并发布 -> 标记已发布并发送结构化充值单
                    before = len(await local_sim.sim_outbox())
                    result = await local_sim.sim_send(
                        local_sim.SIM_OPS_GROUP, local_sim.SIM_OPS_SENDER,
                        "核算并发布 86389816",
                    )
                    self.assertTrue(result["ok"])
                    idx_pub, messages = await local_sim.wait_outbox(
                        lambda item: "实际充值金额：9950.25" in str(item.get("content", "")),
                        before,
                    )
                    self.assertEqual(messages[idx_pub]["group_id"], local_sim.SIM_OPS_GROUP)
                    self.assertIn("渠道合作方：福建云赢", messages[idx_pub]["content"])
                    self.assertEqual(excel_store.list_entries()[0]["workflow_status"], "已发布")

                    # 内部发布群：回执截图（模拟 OCR）-> 核验通过并标记已复核
                    before = len(await local_sim.sim_outbox())
                    result = await local_sim.sim_send(
                        local_sim.SIM_OPS_GROUP, local_sim.SIM_OPS_SENDER,
                        "", images=[local_sim.sim_image_item(local_sim.RECEIPT_TEXT)],
                    )
                    self.assertTrue(result["ok"])
                    idx_ok, messages = await local_sim.wait_outbox(
                        lambda item: "核验金额、账户无误" in str(item.get("content", "")),
                        before,
                    )
                    self.assertIn("应充值 10000.00", messages[idx_ok]["content"])
                    self.assertEqual(excel_store.list_entries()[0]["workflow_status"], "已复核")
                finally:
                    await local_sim.stop_stack(gateway, bot_task)
            finally:
                if not bot_task.done():
                    bot_task.cancel()
                    try:
                        await bot_task
                    except (asyncio.CancelledError, Exception):
                        pass

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
