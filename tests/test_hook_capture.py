# -*- coding: utf-8 -*-
"""回调抓包工具测试：落盘格式、JSON/非 JSON 报文、健康检查。"""
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from scripts import hook_capture


class HookCaptureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = hook_capture.create_server("127.0.0.1", 0, "/hook/events", self.tmp.name)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)

    def _post(self, path, body):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_post_json_saved_and_acknowledged(self):
        payload = {"msgid": "m1", "content": "账户ID：123", "at_list": ["bot"]}
        status, response = self._post("/hook/events", json.dumps(payload).encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(response, {"code": 0, "msg": "ok"})

        out = Path(self.tmp.name)
        lines = (out / "events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["path"], "/hook/events")
        self.assertTrue(record["parsed"])
        self.assertEqual(record["body"], payload)
        sample = json.loads((out / record["sample_file"]).read_text(encoding="utf-8"))
        self.assertEqual(sample, payload)

    def test_non_json_body_saved_raw(self):
        status, _ = self._post("/hook/events", "纯文本回调".encode("utf-8"))
        self.assertEqual(status, 200)
        out = Path(self.tmp.name)
        record = json.loads((out / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertFalse(record["parsed"])
        self.assertEqual(record["body"], "纯文本回调")
        self.assertEqual((out / record["sample_file"]).read_text(encoding="utf-8"), "纯文本回调")

    def test_sequence_increases_and_health(self):
        self._post("/hook/events", b"{}")
        self._post("/hook/events", b"{}")
        out = Path(self.tmp.name)
        lines = (out / "events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["seq"] for line in lines], [1, 2])
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(health["status"], "capture running")


if __name__ == "__main__":
    unittest.main()
