# -*- coding: utf-8 -*-
"""企微 Hook 回调抓包工具（试用与对接阶段使用）。

在本地起一个 HTTP 服务，先把厂商推来的原始回调原样落盘，用于确认字段口径：
- POST 任一路径（约定的 /hook/events）都会把请求体保存下来并返回 200 JSON；
- 落盘：<out>/events.jsonl（逐条追加，含接收时间、路径、报文）与
  <out>/NNN_时间戳.json（能解析 JSON 时格式化保存，否则保存原文）。

启动：
    python scripts/hook_capture.py
    python scripts/hook_capture.py --port 19210 --path /hook/events --out output/hook_samples

服务一直运行，Ctrl+C 结束。把 Wecome 工具里的 Webhook 回调地址填成
http://127.0.0.1:19210/hook/events 即可开始抓包。
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 19210
DEFAULT_PATH = "/hook/events"
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "output" / "hook_samples"


class EventSink:
    """把回调报文顺序落盘；线程安全，供多线程 HTTP 服务调用。"""

    def __init__(self, out_dir: Path | str) -> None:
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl_path = self.out_dir / "events.jsonl"
        self._lock = threading.Lock()
        self._seq = self._count_existing()

    def _count_existing(self) -> int:
        if not self.jsonl_path.exists():
            return 0
        count = 0
        with self.jsonl_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.strip():
                    count += 1
        return count

    def save(self, path: str, headers: dict[str, str], body: bytes) -> tuple[int, Path]:
        now = datetime.now()
        text = body.decode("utf-8", errors="replace")
        try:
            parsed: Any = json.loads(text) if text.strip() else None
        except ValueError:
            parsed = None
        with self._lock:
            self._seq += 1
            seq = self._seq
            stamp = now.strftime("%Y%m%d_%H%M%S_%f")[:-3]
            sample_path = self.out_dir / f"{seq:03d}_{stamp}.json"
            if parsed is not None:
                sample_path.write_text(
                    json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            else:
                sample_path.write_text(text, encoding="utf-8")
            record = {
                "seq": seq,
                "received_at": now.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                "method": "POST",
                "path": path,
                "content_type": headers.get("content-type", ""),
                "sample_file": sample_path.name,
                "parsed": parsed is not None,
                "body": parsed if parsed is not None else text,
            }
            with self.jsonl_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return seq, sample_path


def _build_handler(sink: EventSink, path: str) -> type[BaseHTTPRequestHandler]:
    class CaptureHandler(BaseHTTPRequestHandler):
        server_version = "WecomHookCapture/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # 关掉默认访问日志，改为自己打印摘要
            return None

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            route = self.path.split("?", 1)[0]
            if route in ("/", "/health"):
                self._send(
                    200,
                    {
                        "status": "capture running",
                        "post_path": path,
                        "out_dir": str(sink.out_dir),
                    },
                )
                return
            self._send(404, {"success": False, "message": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            route = self.path.split("?", 1)[0]
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                length = 0
            body = self.rfile.read(length) if length > 0 else b""
            headers = {key.lower(): value for key, value in self.headers.items()}
            seq, sample_path = sink.save(route, headers, body)
            preview = body.decode("utf-8", errors="replace").replace("\n", " ")
            if route != path:
                print(f"[{seq:03d}] 注意：收到非约定路径 {route}", flush=True)
            print(f"[{seq:03d}] POST {route} {len(body)}B -> {sample_path.name}")
            print(f"      {preview[:220]}", flush=True)
            self._send(200, {"code": 0, "msg": "ok"})

    return CaptureHandler


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    path: str = DEFAULT_PATH,
    out_dir: Path | str = DEFAULT_OUT,
) -> ThreadingHTTPServer:
    """创建并绑定监听（不启动事件循环），便于测试用端口 0。"""
    sink = EventSink(out_dir)
    handler = _build_handler(sink, path)
    server = ThreadingHTTPServer((host, int(port)), handler)
    server.capture_sink = sink  # type: ignore[attr-defined]
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="企微 Hook 回调抓包工具")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--path", default=DEFAULT_PATH)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()

    server = create_server(args.host, args.port, args.path, args.out)
    host, port = server.server_address[:2]
    sink: EventSink = server.capture_sink  # type: ignore[attr-defined]
    print(f"抓包服务已启动：http://{host}:{port}{args.path}")
    print(f"报文保存目录：{sink.out_dir}")
    print("按 Ctrl+C 结束。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
