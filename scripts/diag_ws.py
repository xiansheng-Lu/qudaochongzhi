# -*- coding: utf-8 -*-
"""
裸 WebSocket 诊断脚本（不依赖 SDK）
目的：一锤定音判断企微服务器是否把群消息推送到当前 bot 连接，
并在收到消息时自动回一条 markdown，验证回复链路。
所有帧实时写入 diag.log。
"""
import asyncio
import json
from datetime import datetime

import websockets

BOT_ID = "aibCjnnCxUHOaZVzQddPK8E9qY-BxUDQ5Gw"
BOT_SECRET = "[REDACTED]"
LOG = "diag.log"


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


async def main() -> None:
    open(LOG, "w", encoding="utf-8").close()
    log("诊断启动，连接 wss://openws.work.weixin.qq.com ...")
    ws = await websockets.connect("wss://openws.work.weixin.qq.com", ping_interval=None)
    log("WebSocket 已建立")

    await ws.send(json.dumps({
        "cmd": "aibot_subscribe",
        "headers": {"req_id": "diag_sub_001"},
        "body": {"bot_id": BOT_ID, "secret": BOT_SECRET},
    }))

    frame_no = 0
    heartbeat = 0
    while True:
        # 15 秒无帧则写一次存活标记，证明脚本和连接都在跑
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=15)
        except asyncio.TimeoutError:
            heartbeat += 1
            log(f"存活标记#{heartbeat}（15s 无任何帧，连接仍在等待）")
            continue

        frame_no += 1
        try:
            frame = json.loads(raw)
        except json.JSONDecodeError:
            log(f"帧#{frame_no} 非JSON: {raw[:120]}")
            continue

        cmd = frame.get("cmd", "(无cmd字段)")
        # 订阅回执
        if "errcode" in frame and "cmd" not in frame:
            log(f"订阅回执: errcode={frame.get('errcode')} errmsg={frame.get('errmsg')}")
            continue

        log(f"===== 帧#{frame_no} cmd={cmd} =====")
        log("完整内容: " + json.dumps(frame, ensure_ascii=False))

        # 收到业务消息：自动回 markdown，验证回复链路
        if cmd == "aibot_msg_callback":
            body = frame.get("body", {})
            chattype = body.get("chattype")
            msgtype = body.get("msgtype")
            req_id = frame.get("headers", {}).get("req_id", "")
            log(f">>> 收到业务消息 chattype={chattype} msgtype={msgtype} req_id={req_id}")

            reply = {
                "cmd": "aibot_respond_msg",
                "headers": {"req_id": req_id},
                "body": {
                    "msgtype": "markdown",
                    "markdown": {"content": "**诊断成功**：机器人已收到你的消息，回复链路正常。"},
                },
            }
            await ws.send(json.dumps(reply))
            log(">>> 已自动回复 markdown，等待服务端回执...")
            ack_raw = await asyncio.wait_for(ws.recv(), timeout=10)
            log("回复回执: " + ack_raw)

        elif cmd == "aibot_event_callback":
            log(">>> 收到事件回调（可能是卡片按钮/进入会话）")


if __name__ == "__main__":
    asyncio.run(main())
