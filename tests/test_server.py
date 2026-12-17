"""Run against a real loopback server with isolated data and no browser."""
import csv
import io
import json
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, unquote

from server import App


NAME = "作品 #1.html"
IMPORT_URL = "/api/import?name=" + quote(NAME)
WORK = b"""<script id="bench-meta" type="application/json">
{"channel":"Studio","model":"A","answer_A":12,"answer_B":33,"allocation":[3,4,5]}
</script><button onclick="this.innerText=1">0</button>"""


class ServerTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(directory)
        demo = root / "examples" / "entries"
        demo.mkdir(parents=True)
        (demo / NAME).write_bytes(WORK.replace(b"Studio", b"Demo"))
        self.app = self.enterContext(App(root=root))
        self.thread = threading.Thread(target=self.app.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.app.shutdown)

    def request(self, path, body=None, status=200):
        headers = {"Origin": self.app.origin, "X-AI-Bench": "1"}
        if isinstance(body, dict):
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        conn = HTTPConnection(*self.app.server_address, timeout=3)
        try:
            conn.request("GET" if body is None else "POST", path, body, headers)
            response = conn.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, raw[:300])
            return response.headers, raw
        finally:
            conn.close()

    def api(self, path, body=None, status=200):
        return json.loads(self.request(path, body, status)[1])

    def start_provider(self, handler):
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def model_catalog(self):
        calls = []

        class Catalog(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.command, self.path, self.headers.get("Authorization")))
                status = {"/redirect/models": 302, "/denied/models": 401}.get(self.path, 200)
                payload = {"data": [{"id": "z-model"}, {}, {"id": " "}, {"id": None},
                                    {"id": "org/a-model"}, {"id": "z-model"}]}
                if status != 200 or self.path == "/invalid/models":
                    payload = {"error": "private upstream detail " + self.headers.get("Authorization", "")}
                reply = json.dumps(payload).encode()
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/elsewhere/models")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            do_POST = do_GET

            def log_message(self, *args):
                pass

        return self.start_provider(Catalog), calls

    def test_auto_board_and_separate_demo_reviews(self):
        self.assertEqual(self.api("/api/board?mode=auto")["mode"], "demo")
        self.assertEqual(self.api("/api/board")["entries"], [])
        self.api("/api/save?mode=demo", {"reviews": {NAME: {"visual": 10}},
                                          "ground_truth": {"A": 12, "B": 33}})
        self.assertEqual(self.api(IMPORT_URL, WORK), {"added": NAME})
        live = self.api("/api/board?mode=auto")
        self.assertEqual(live["mode"], "live")
        self.assertEqual(live["ground_truth"], {"A": 35, "B": 35})
        self.assertIsNone(live["entries"][0]["total"])
        self.assertEqual(live["entries"][0]["channel"], "Studio")
        demo = self.api("/api/board?mode=demo")
        self.assertEqual(demo["entries"][0]["total"], 10)
        self.assertEqual(demo["entries"][0]["channel"], "Demo")
        headers, raw = self.request("/api/export?mode=demo")
        self.assertIn("AI_Bench_示例榜单.csv", unquote(headers["Content-Disposition"]))
        _, row = csv.reader(io.StringIO(raw.decode("utf-8-sig")))
        self.assertEqual(row[2], "Demo")
        self.assertEqual(row[9], "正确")
        self.assertEqual(row[13], "10")

    def test_import_keeps_original_and_returns_sandboxed_html(self):
        self.api(IMPORT_URL, WORK)
        self.assertIn("已存在", self.api(IMPORT_URL, b"<p>new</p>", 400)["error"])
        headers, html = self.request("/work?name=" + quote(NAME))
        self.assertEqual(html, WORK)
        self.assertEqual(headers.get_content_type(), "text/html")
        policy = headers["Content-Security-Policy"].split("; ")
        self.assertIn("sandbox allow-scripts", policy)
        self.assertIn("default-src 'none'", policy)
        self.assertIn("script-src 'unsafe-inline'", policy)

    def test_scoring_and_export(self):
        self.api(IMPORT_URL, WORK)
        self.api("/api/import?name=other.html", b"<p>other</p>")
        self.api("/api/save", {"reviews": {NAME: {"reasoning": 8, "visual": 9}},
                               "ground_truth": {"A": 12, "B": 35}})
        self.assertEqual(self.api("/api/board")["entries"][0]["total"], 17)
        headers, raw = self.request("/api/export")
        self.assertIn("AI_Bench_榜单.csv", unquote(headers["Content-Disposition"]))
        header, first, second = csv.reader(io.StringIO(raw.decode("utf-8-sig")))
        self.assertEqual(len(header), 15)
        self.assertEqual(first[:4], ["1", NAME, "Studio", "A"])
        self.assertEqual(first[6:], ["12", "正确", "33", "错误", "3 / 4 / 5", "8", "9", "17", "正常"])
        self.assertEqual(second[1], "other.html")
        self.assertEqual(second[11:], ["", "", "", "格式违规"])

    def test_stop_service(self):
        self.assertEqual(self.api("/api/stop", {}), {"stopped": True})
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())

    def test_question_changes_and_reset(self):
        original = self.app.live.entries.parent / "测试题.txt"
        original.write_text("第一题", encoding="utf-8-sig")
        self.assertEqual(self.api("/api/question"), {"source": "file", "text": "第一题"})
        self.assertEqual(self.api("/api/question", {"text": "新题目"}),
                         {"source": "custom", "text": "新题目"})
        self.api("/api/question", {"text": "   "}, 400)
        self.assertEqual(original.read_text(encoding="utf-8-sig"), "第一题")
        original.write_text("文件已更新", encoding="utf-8")
        self.assertEqual(self.api("/api/question")["text"], "新题目")
        self.assertEqual(self.api("/api/question/reset", {}), {"source": "file", "text": "文件已更新"})

    def test_discover_models_before_saving(self):
        origin, calls = self.model_catalog()
        for protocol, endpoint in (("chat", "chat/completions"), ("responses", "responses/")):
            payload = {"protocol": protocol, "api_url": origin + "/gateway/v1/" + endpoint,
                       "api_key": "local-test-key"}
            self.assertEqual(self.api("/api/providers/models", payload), {"models": ["z-model", "org/a-model"]})
        self.assertEqual(calls, [("GET", "/gateway/v1/models", "Bearer local-test-key")] * 2)
        self.assertEqual(self.api("/api/providers")["providers"], [])
        self.assertEqual(self.api("/api/tasks")["tasks"], [])

    def test_discover_models_validates_before_request(self):
        origin, calls = self.model_catalog()
        payload = {"api_url": origin + "/v1/responses"}
        self.api("/api/providers/models", payload, 400)
        self.api("/api/providers/models", dict(payload, api_key="local-test-key", protocol="chat"), 400)
        self.assertEqual(calls, [])

    def test_discover_models_edit_keeps_existing_configuration(self):
        origin, calls = self.model_catalog()
        url = origin + "/v1/chat/completions"
        provider = self.api("/api/providers", {"name": "本地", "api_url": url, "api_key": "saved-key",
                                                "models": ["manual-model"]})["provider"]
        edit = {"id": provider["id"], "api_url": url}
        changed = dict(edit, api_url=origin + "/another/v1/chat/completions")
        self.api("/api/providers/models", edit)
        self.api("/api/providers/models", changed, 400)
        self.api("/api/providers/models", dict(changed, api_key="temporary-key"))
        self.api("/api/providers/models", dict(edit, api_key=""))
        self.assertEqual(calls, [("GET", "/v1/models", "Bearer saved-key"),
                                 ("GET", "/another/v1/models", "Bearer temporary-key"),
                                 ("GET", "/v1/models", "Bearer saved-key")])
        self.assertEqual(self.api("/api/providers")["providers"], [provider])

    def test_discover_models_reports_errors_without_following_redirects_or_echoing_details(self):
        origin, calls = self.model_catalog()
        for prefix in ("redirect", "denied", "invalid"):
            with self.subTest(prefix=prefix):
                payload = {"api_url": f"{origin}/{prefix}/responses", "api_key": "local-test-key"}
                error = self.api("/api/providers/models", payload, 400)
                self.assertTrue(error["error"])
                self.assertNotIn("private upstream detail", str(error))
                self.assertNotIn(payload["api_key"], str(error))
        self.assertEqual([call[1] for call in calls], ["/redirect/models", "/denied/models", "/invalid/models"])

    def test_provider_to_board_and_rollover(self):
        calls = []

        class Model(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, self.headers.get("Authorization"), body))
                text = "<!doctype html><html><head>" + WORK.decode() + "</html>"
                payload = ({"choices": [{"message": {"content": text}}]} if self.path.endswith("/chat/completions")
                           else {"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]})
                reply = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *args):
                pass

        origin = self.start_provider(Model)
        root = self.app.live.entries.parent
        (root / "测试题.txt").write_text("本地测试甲", encoding="utf-8")
        self.api(IMPORT_URL, WORK)
        before = self.api("/api/daily")
        self.assertEqual(before["count"], 0)
        filed = []
        for i, protocol in enumerate(["chat", "responses"]):
            endpoint = "/v1/" + ("chat/completions" if i == 0 else "responses")
            payload = {"name": "测试渠道" + str(i), "protocol": protocol,
                       "api_url": origin + endpoint,
                       "api_key": "local-dummy-for-integration", "models": ["test-1"], "enabled": True}
            provider = self.api("/api/providers", payload)["provider"]
            self.assertTrue(provider["has_key"])
            self.assertNotIn(payload["api_key"], str(self.api("/api/providers")))
            self.assertNotIn("api_key", provider)
            task = self.api("/api/tasks", {"name": "用例" + str(i), "provider_id": provider["id"],
                                           "model": "test-1", "schedule": "manual", "enabled": True,
                                           "prompt": None})["task"]
            self.assertEqual(len(calls), i)
            self.api("/api/tasks/run", {"id": task["id"]})
            deadline = time.monotonic() + 7
            while time.monotonic() < deadline:
                current = next(t for t in self.api("/api/tasks")["tasks"] if t["id"] == task["id"])
                if current["status"] in ("success", "failed"):
                    break
                time.sleep(0.05)
            self.assertEqual(current["status"], "success", current.get("last_error"))
            self.assertEqual(len(calls), i + 1)
            self.assertEqual(calls[i][:2], (endpoint, "Bearer " + payload["api_key"]))
            expected = ["本地测试甲", "本地测试乙"][i]
            self.assertIn(expected, json.dumps(calls[i][2], ensure_ascii=False))
            self.assertNotIn("ground_truth", str(calls[i][2]))
            self.assertEqual(calls[i][2]["model"], "test-1")
            filename = current["filename"]
            filed.append(filename)
            self.api("/api/question", {"text": "本地测试乙"})
            self.assertEqual(self.api("/api/question?name=" + quote(filename))["text"], expected)
            self.api("/api/tasks/delete", {"id": task["id"]})
            self.api("/api/providers/delete", {"id": provider["id"]})
        self.assertEqual(self.api("/api/providers")["providers"], [])
        self.assertEqual(self.api("/api/tasks")["tasks"], [])
        status = self.api("/api/daily")
        self.assertEqual(status["count"], 2)
        self.assertNotEqual(before["revision"], status["revision"])
        board = self.api("/api/board?mode=auto")
        self.assertEqual(board["mode"], "daily")
        self.assertEqual(board["date"], status["date"])
        self.assertEqual({e["channel"] for e in board["entries"]}, {"测试渠道0", "测试渠道1"})
        self.assertEqual({e["model"] for e in board["entries"]}, {"test-1"})
        self.assertEqual({e["answer_A"] for e in board["entries"]}, {12})
        _, html = self.request("/work?mode=daily&name=" + quote(filed[0]))
        self.assertIn(b"bench-meta", html)
        self.api("/api/save?mode=daily", {"reviews": {filed[0]: {"visual": 8}}})
        headers, output = self.request("/api/export?mode=daily")
        self.assertIn(status["date"], unquote(headers["Content-Disposition"]))
        table = list(csv.reader(io.StringIO(output.decode("utf-8-sig"))))
        self.assertEqual(len(table), 3)
        self.assertEqual(table[1][1], filed[0])
        self.assertEqual(table[1][13], "8")
        self.assertEqual(self.api("/api/board")["entries"][0]["filename"], NAME)
        old = self.app.runner.runs.day_root()
        cache = old / "previews"
        cache.mkdir(exist_ok=True)
        (cache / "example.png").write_bytes(b"for cleanup")
        tomorrow = self.app.runner.runs.today() + timedelta(days=1)
        with patch.object(self.app.runner.runs, "today", return_value=tomorrow):
            self.app.runner.runs.cleanup()
            self.assertFalse(old.exists())
            self.assertEqual(self.api("/api/board?mode=daily")["entries"], [])
            self.assertEqual(self.api("/api/board?mode=auto")["mode"], "live")
            self.assertEqual(self.api("/api/daily")["count"], 0)
            self.assertEqual(self.api("/api/board?mode=demo")["entries"][0]["filename"], NAME)
            self.assertEqual(self.api("/api/question")["text"], "本地测试乙")


if __name__ == "__main__":
    unittest.main()
