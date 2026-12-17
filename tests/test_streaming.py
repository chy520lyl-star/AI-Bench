"""本地模拟 Responses/Chat 供应商，验证流式进度与任务隔离。"""
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from provider_runner import ProviderConfig, ProviderError, ProviderRunner, request_model

API_KEY = "local-stream-test-secret"
HTML = "<!doctype html><html><head></head><body>本地流测试</body></html>"


def event_bytes(name, payload):
    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return f"event: {name}\ndata: {data}\n\n".encode("utf-8")


def write_chunk(handler, raw):
    handler.wfile.write(f"{len(raw):X}\r\n".encode("ascii") + raw + b"\r\n")
    handler.wfile.flush()


class StreamingTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.handler = None

        class LocalProvider(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "LocalTest"
            sys_version = ""

            def do_POST(inner):
                length = int(inner.headers.get("Content-Length", "0"))
                body = json.loads(inner.rfile.read(length) or b"{}")
                record = {"path": inner.path, "headers": dict(inner.headers), "body": body}
                self.requests.append(record)
                if self.handler is not None:
                    self.handler(inner, record)
                else:
                    reply = json.dumps({"output_text": "fallback response"}).encode()
                    inner.send_response(200)
                    inner.send_header("Content-Type", "application/json")
                    inner.send_header("Content-Length", str(len(reply)))
                    inner.end_headers()
                    inner.wfile.write(reply)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), LocalProvider)
        self.server.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.server.handle_error = lambda request, client_address: None
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.thread.join, 2)

    def config(self, endpoint="/v1/responses", *, protocol="responses", timeout=2):
        return ProviderConfig("local", "本地模拟", self.origin + endpoint, API_KEY,
                              protocol=protocol, models=("local-model",), timeout=timeout)

    @staticmethod
    def sse_start(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()

    @staticmethod
    def sse_event(handler, name, payload):
        write_chunk(handler, event_bytes(name, payload))

    @staticmethod
    def sse_end(handler):
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()

    def wait_task(self, runner, task_id, state, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = next(row for row in runner.list_tasks() if row["id"] == task_id)
            if task["status"] == state:
                return task
            time.sleep(0.01)
        self.fail(f"task did not reach {state}")

    def wait_received(self, runner, task_id, chars, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = next(row for row in runner.list_tasks() if row["id"] == task_id)
            if task["received_chars"] == chars:
                return task
            time.sleep(0.01)
        self.fail(f"task did not report {chars} received characters")

    def test_responses_sse_progress_and_completed_text(self):
        self.handler = lambda h, r: (
            self.sse_start(h),
            self.sse_event(h, "response.output_text.delta",
                           {"type": "response.output_text.delta", "delta": "hello"}),
            self.sse_event(h, "response.output_text.delta",
                           {"type": "response.output_text.delta", "delta": " world"}),
            self.sse_event(h, "response.output_text.done",
                           {"type": "response.output_text.done", "text": "hello world"}),
            self.sse_event(h, "response.completed",
                           {"type": "response.completed", "response": {"status": "completed"}}),
            self.sse_end(h),
        )
        progress = []
        result = request_model(self.config(), "prompt", model="local-model",
                               on_progress=progress.append)
        self.assertEqual(result, "hello world")
        self.assertTrue(progress)
        self.assertEqual(progress[-1], len(result))
        self.assertEqual(sorted(progress), progress)
        self.assertTrue(self.requests[0]["body"]["stream"])
        self.assertEqual(self.requests[0]["headers"]["Authorization"], "Bearer " + API_KEY)

    def test_json_responses_fallback_and_chat_remain_non_streaming(self):
        def json_reply(handler, record):
            if record["path"].endswith("/chat/completions"):
                result = {"choices": [{"message": {"content": "chat fallback"}}]}
            else:
                result = {"output_text": "responses fallback"}
            raw = json.dumps(result).encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)

        self.handler = json_reply
        self.assertEqual(request_model(self.config(), "p", model="local-model"),
                         "responses fallback")
        self.assertTrue(self.requests[0]["body"]["stream"])
        self.assertEqual(request_model(self.config("/v1/chat/completions", protocol="chat"),
                                       "p", model="local-model"), "chat fallback")
        self.assertNotIn("stream", self.requests[1]["body"])
        self.assertEqual(ProviderConfig("x", "x", self.origin + "/v1/responses", API_KEY,
                                        models=("m",)).timeout, 600)

    def test_upstream_error_is_sanitized_and_partial_stream_is_rejected(self):
        def failures(handler, record):
            if record["path"] == "/v1/error":
                raw = ("upstream echoed " + API_KEY).encode()
                handler.send_response(503)
                handler.send_header("Content-Length", str(len(raw)))
                handler.end_headers()
                handler.wfile.write(raw)
                return
            self.sse_start(handler)
            self.sse_event(handler, "response.output_text.delta",
                           {"type": "response.output_text.delta", "delta": HTML})
            self.sse_end(handler)

        self.handler = failures
        for endpoint in ("/v1/error", "/v1/truncated"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ProviderError) as caught:
                    request_model(self.config(endpoint), "p", model="local-model")
                message = str(caught.exception)
                self.assertNotIn(API_KEY, message)
                self.assertNotIn("upstream echoed", message)
                self.assertNotIn(HTML, message)
                self.assertTrue(any(word in message for word in ("错误", "响应", "流", "连接", "超时", "异常")))

    def test_interrupted_and_timed_out_streams_are_sanitized(self):
        def interruptions(handler, record):
            self.sse_start(handler)
            if record["path"] == "/v1/interrupt":
                write_chunk(handler, event_bytes("response.output_text.delta",
                                                  {"delta": "partial"}))
                handler.connection.shutdown(1)
                handler.connection.close()
                return
            write_chunk(handler, event_bytes("response.output_text.delta",
                                              {"delta": API_KEY}))
            time.sleep(1.4)

        self.handler = interruptions
        for endpoint, timeout in (("/v1/interrupt", 2), ("/v1/timeout", 1)):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ProviderError) as caught:
                    request_model(self.config(endpoint, timeout=timeout), "p", model="local-model")
                self.assertNotIn(API_KEY, str(caught.exception))
                self.assertNotIn("partial", str(caught.exception))

    def test_cancel_and_rerun_keep_progress_and_published_result_separate(self):
        first_seen = threading.Event()
        release_first = threading.Event()
        second_seen = threading.Event()
        release_second = threading.Event()
        request_number = 0

        def responses(handler, record):
            nonlocal request_number
            request_number += 1
            self.sse_start(handler)
            if request_number == 1:
                self.sse_event(handler, "response.output_text.delta",
                               {"type": "response.output_text.delta", "delta": "old"})
                first_seen.set()
                release_first.wait(3)
                self.sse_event(handler, "response.output_text.delta",
                               {"type": "response.output_text.delta", "delta": " stale"})
                self.sse_event(handler, "response.completed",
                               {"type": "response.completed",
                                "response": {"status": "completed", "output_text": "old stale"}})
                self.sse_end(handler)
                return
            second_seen.set()
            release_second.wait(3)
            self.sse_event(handler, "response.output_text.delta",
                           {"type": "response.output_text.delta", "delta": HTML})
            self.sse_event(handler, "response.output_text.done",
                           {"type": "response.output_text.done", "text": HTML})
            self.sse_event(handler, "response.completed",
                           {"type": "response.completed",
                            "response": {"status": "completed", "output_text": HTML}})
            self.sse_end(handler)

        self.handler = responses
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "测试题.txt").write_text("local prompt", encoding="utf-8")
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        runner = ProviderRunner(root, max_workers=1, clock=lambda: now)
        self.addCleanup(runner.close, wait=True)
        provider = runner.providers.save({
            "name": "local",
            "api_url": self.origin + "/v1/responses",
            "api_key": API_KEY,
            "protocol": "responses",
            "models": ["local-model"],
            "timeout": 3,
        })
        task = runner.save_task({"provider_id": provider["id"], "model": "local-model",
                                 "enabled": True, "schedule": "manual"})
        runner.run_task(task["id"])
        self.assertTrue(first_seen.wait(2))
        first_progress = self.wait_received(runner, task["id"], len("old"))
        self.assertEqual(first_progress["received_chars"], len("old"))
        self.assertIn("elapsed_seconds", first_progress)
        self.assertTrue(runner.cancel(task["id"]))
        runner.run_task(task["id"])
        queued = next(row for row in runner.list_tasks() if row["id"] == task["id"])
        self.assertEqual(queued["received_chars"], 0)
        release_first.set()
        self.assertTrue(second_seen.wait(3))
        second_progress = next(row for row in runner.list_tasks() if row["id"] == task["id"])
        self.assertEqual(second_progress["status"], "running")
        self.assertEqual(second_progress["received_chars"], 0)
        release_second.set()
        completed = self.wait_task(runner, task["id"], "success")
        self.assertEqual(completed["received_chars"], len(HTML))
        self.assertIn("elapsed_seconds", completed)
        self.assertGreaterEqual(completed["elapsed_seconds"], 0)
        saved_task = runner.save_task({"id": task["id"]})
        self.assertEqual(saved_task["received_chars"], len(HTML))
        self.assertEqual(saved_task["elapsed_seconds"], completed["elapsed_seconds"])
        saved = runner.runs.day_root() / "entries" / completed["filename"]
        self.assertTrue(saved.is_file())
        self.assertIn("local prompt", (runner.runs.day_root() / completed["prompt_file"])
                      .read_text(encoding="utf-8"))
        published = saved.read_text(encoding="utf-8")
        self.assertIn("<!doctype html>", published)
        self.assertIn("<body>本地流测试</body>", published)
        self.assertEqual(request_number, 2)


if __name__ == "__main__":
    unittest.main()
