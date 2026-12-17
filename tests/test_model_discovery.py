"""模型路径与生成请求都使用同一台临时本机供应商。"""
import http.client
import io
import json
import socket
import ssl
import threading
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from provider_runner import ProviderConfig, ProviderError, list_models, request_model


KEY = "local-catalog-test-key"
PRIVATE = "private upstream detail " + KEY
CATALOG = (200, {"data": [{"id": "demo"}, {"id": KEY}, {"id": "demo"}]})
PAGE = (200, b"<!doctype html><html><body>Model directory</body></html>", "text/html")
BLOCKED = (403, {"error_code": 1010, "error_name": "browser_signature_banned",
                 "status": 403, "detail": PRIVATE}, "application/json")


class ModelDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.routes = {"/models": CATALOG, "/v1/models": CATALOG}

        class Provider(BaseHTTPRequestHandler):
            def do_GET(handler):
                handler.rfile.read(int(handler.headers.get("Content-Length", 0)))
                self.calls.append((handler.command, handler.path, handler.headers.get("User-Agent"),
                                   handler.headers.get("Authorization")))
                status, payload, *mime = self.routes.get(handler.path, (500, {"error": PRIVATE}))
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                handler.send_response(status)
                handler.send_header("Content-Type", mime[0] if mime else "application/json")
                handler.send_header("Content-Length", str(len(raw)))
                if status == 302:
                    handler.send_header("Location", "/redirected")
                if len(mime) > 1:
                    handler.send_header("cf-mitigated", mime[1])
                handler.end_headers()
                handler.wfile.write(raw)

            do_POST = do_GET

            def log_message(self, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Provider))
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}"

    def discover(self, path="/responses"):
        return list_models(self.origin + path, KEY, timeout=3)

    def generate(self, path="/responses", protocol="responses"):
        config = ProviderConfig("local", "本机", self.origin + path, KEY, protocol, ("demo",), timeout=3)
        return request_model(config, "test", model="demo")

    def assert_requests(self, *paths):
        calls = self.calls.copy()
        self.calls.clear()
        self.assertEqual(calls, [(method, path, "AI-Bench/1.0", "Bearer " + KEY)
                                 for method, path in paths])

    def safe_error(self, action, *args):
        with self.assertRaises(ProviderError) as caught:
            action(*args)
        message = str(caught.exception)
        self.assertNotIn(KEY, message)
        self.assertNotIn("private upstream detail", message)
        return message

    def test_direct_catalog_never_changes_result_format(self):
        for path, catalog in (("/responses", "/models"), ("/v1/responses", "/v1/models"),
                              ("/custom/chat/completions/", "/custom/models")):
            with self.subTest(path=path):
                self.routes[catalog] = CATALOG
                self.assertEqual(self.discover(path), {"models": ["demo"]})
                self.assert_requests(("GET", catalog))

    def test_root_html_fallback_preserves_generation_path_and_headers(self):
        self.routes["/models"] = PAGE
        for path, protocol, reply in (("/responses", "responses", {"output_text": "ok"}),
                                      ("/chat/completions", "chat",
                                       {"choices": [{"message": {"content": "ok"}}]})):
            with self.subTest(protocol=protocol):
                self.routes[path] = (200, reply)
                self.assertEqual(self.discover(path), {"models": ["demo"], "catalog_path": "/v1/models"})
                self.assertEqual(self.generate(path, protocol), "ok")
                self.assert_requests(("GET", "/models"), ("GET", "/v1/models"), ("POST", path))

    def test_root_404_and_405_allow_one_versioned_lookup(self):
        for status in (404, 405):
            with self.subTest(status=status):
                self.routes["/models"] = (status, {"error": PRIVATE})
                self.assertEqual(self.discover(), {"models": ["demo"], "catalog_path": "/v1/models"})
                self.assert_requests(("GET", "/models"), ("GET", "/v1/models"))

    def test_explicit_prefix_never_guesses_another_catalog(self):
        for path, catalog in (("/v1/responses", "/v1/models"),
                              ("/custom/chat/completions", "/custom/models")):
            for reply in (PAGE, (404, {"error": PRIVATE})):
                with self.subTest(path=path, status=reply[0]):
                    self.routes[catalog] = reply
                    self.safe_error(self.discover, path)
                    self.assert_requests(("GET", catalog))

    def test_auth_limits_server_failures_and_invalid_data_do_not_retry(self):
        for status in (401, 403, 429, 503):
            with self.subTest(status=status):
                self.routes["/models"] = (status, {"error": PRIVATE})
                message = self.safe_error(self.discover)
                self.assertIn(str(status), message)
                self.assertNotIn("1010", message)
                self.assert_requests(("GET", "/models"))
        for payload in ({"data": []}, {"error": PRIVATE}, PRIVATE.encode()):
            with self.subTest(payload_type=type(payload).__name__):
                self.routes["/models"] = (200, payload)
                self.safe_error(self.discover)
                self.assert_requests(("GET", "/models"))

    def test_redirects_are_rejected_for_get_and_post(self):
        self.routes["/models"] = self.routes["/responses"] = (302, {"error": PRIVATE})
        self.safe_error(self.discover)
        self.safe_error(self.generate)
        self.assert_requests(("GET", "/models"), ("POST", "/responses"))

    def test_generation_route_errors_suggest_version_without_replaying_post(self):
        for path, protocol in (("/responses", "responses"), ("/chat/completions", "chat")):
            for reply, hint in (((405, {"error": PRIVATE}), "405"), ((404, PAGE[1]), "404"),
                                (PAGE, "网页"), ((200, PAGE[1], "text/plain"), "网页")):
                with self.subTest(path=path, hint=hint):
                    self.routes[path] = reply
                    message = self.safe_error(self.generate, path, protocol)
                    self.assertIn(hint, message)
                    self.assertIn("/v1" + path, message)
                    self.assert_requests(("POST", path))

    def test_generation_respects_version_and_valid_json_regardless_of_content_type(self):
        for path in ("/v1/responses", "/custom/responses"):
            self.routes[path] = (405, {"error": PRIVATE})
            message = self.safe_error(self.generate, path)
            self.assertIn("POST", message)
            self.assertNotIn("/v1", message)
            self.assert_requests(("POST", path))
        self.routes["/responses"] = (200, {"output_text": "ok"}, "text/html")
        self.assertEqual(self.generate(), "ok")
        self.assert_requests(("POST", "/responses"))
        self.routes["/responses"] = (200, PAGE[1], "text/html", "challenge")
        self.assertIn("交互验证", self.safe_error(self.generate))
        self.assert_requests(("POST", "/responses"))

    def test_generation_transport_errors_are_specific_private_and_never_replayed(self):
        for reason, hint in ((socket.gaierror(PRIVATE), "DNS"), (TimeoutError(PRIVATE), "超时"),
                             (ssl.SSLCertVerificationError(PRIVATE), "证书"), (ssl.SSLError(PRIVATE), "TLS"),
                             (ConnectionRefusedError(PRIVATE), "拒绝"), (ConnectionResetError(PRIVATE), "重置"),
                             (http.client.RemoteDisconnected(PRIVATE), "断开"), (OSError(PRIVATE), "中断")):
            for error in (reason, URLError(reason)):
                with self.subTest(reason=type(reason).__name__, error=type(error).__name__), \
                        patch("provider_runner.urllib.request.build_opener") as opener:
                    opener.return_value.open.side_effect = error
                    self.assertIn(hint, self.safe_error(self.generate))
                    opener.return_value.open.assert_called_once()

    def test_503_reports_unavailability_and_retry_delay_without_replaying(self):
        self.routes["/responses"] = (503, {"error": {"type": "api_error",
                                                    "message": "Service temporarily unavailable"}})
        message = self.safe_error(self.generate)
        self.assertIn("HTTP 503", message)
        self.assertIn("暂时不可用", message)
        self.assertIn("核对模型", message)
        self.assert_requests(("POST", "/responses"))
        for code, hint in (("model_unavailable", "当前模型"), ("no_available_accounts", "上游渠道"),
                           ("overloaded_error", "繁忙"), (PRIVATE, "生成服务")):
            headers = Message()
            headers["Content-Type"] = "application/json; charset=utf-8"
            headers["Retry-After"] = "20"
            body = json.dumps({"error": {"code": code, "message": PRIVATE}}).encode()
            error = HTTPError(self.origin + "/responses", 503, PRIVATE, headers, io.BytesIO(body))
            with self.subTest(code=code), patch("provider_runner.urllib.request.build_opener") as opener:
                opener.return_value.open.side_effect = error
                message = self.safe_error(self.generate)
                self.assertIn(hint, message)
                self.assertIn("20 秒", message)
                self.assertTrue(error.closed)
                opener.return_value.open.assert_called_once()

    def test_disconnect_before_and_after_sending_to_proxy_are_distinguished(self):
        def simulate(request, timeout):
            request.set_proxy("127.0.0.1:1234", "https")
            raise error

        config = ProviderConfig("local", "模拟", "https://example.invalid/v1/responses",
                                KEY, "responses", ("demo",), timeout=3)
        for error, hint in ((URLError(http.client.RemoteDisconnected(PRIVATE)), "尚未发送题目"),
                            (http.client.RemoteDisconnected(PRIVATE), "无法确认供应商是否已处理")):
            with self.subTest(hint=hint), patch("provider_runner.urllib.request.build_opener") as opener:
                opener.return_value.open.side_effect = simulate
                message = self.safe_error(lambda: request_model(config, "test", model="demo"))
                self.assertIn(hint, message)
                opener.return_value.open.assert_called_once()

    def test_html_error_or_plain_text_1010_is_not_a_cloudflare_json_error(self):
        for body, mime in ((PAGE[1], PAGE[2]), (b"1010", "text/plain"),
                           (b'{"error_code":1010', "application/json")):
            with self.subTest(mime=mime):
                self.routes["/models"] = (403, body, mime)
                message = self.safe_error(self.discover)
                self.assertIn("403", message)
                self.assertNotIn("1010", message)
                self.assert_requests(("GET", "/models"))

    def test_cloudflare_1010_is_recognized_and_not_retried(self):
        self.routes["/models"] = BLOCKED
        message = self.safe_error(self.discover)
        self.assertIn("Cloudflare", message)
        self.assertIn("1010", message)
        self.assert_requests(("GET", "/models"))

    def test_interactive_challenge_page_does_not_trigger_version_retry(self):
        for status in (200, 403, 404, 405):
            with self.subTest(status=status):
                self.routes["/models"] = (status, PAGE[1], PAGE[2], "challenge")
                message = self.safe_error(self.discover)
                self.assertIn("验证", message)
                self.assert_requests(("GET", "/models"))

    def test_failed_fallback_reports_last_status_without_more_requests(self):
        self.routes["/models"] = PAGE
        for reply in (BLOCKED, (401, {"error": PRIVATE}), (404, {"error": PRIVATE}), PAGE):
            with self.subTest(status=reply[0]):
                self.routes["/v1/models"] = reply
                message = self.safe_error(self.discover)
                if reply == BLOCKED:
                    self.assertIn("1010", message)
                elif reply[0] != 200:
                    self.assertIn(str(reply[0]), message)
                self.assert_requests(("GET", "/models"), ("GET", "/v1/models"))

    def test_oversized_error_body_is_not_read_in_full(self):
        stream = io.BytesIO(b" " * (3 * 1024 * 1024) + json.dumps(BLOCKED[1]).encode())
        headers = Message()
        headers["Content-Type"] = "application/json"
        error = HTTPError(self.origin + "/models", 403, PRIVATE, headers, stream)
        with patch("provider_runner.urllib.request.build_opener") as opener, \
                patch.object(stream, "read", wraps=stream.read) as read:
            opener.return_value.open.side_effect = error
            message = self.safe_error(self.discover)
            self.assertNotIn("1010", message)
            self.assertIn("403", message)
            self.assertTrue(read.called)
            for call in read.call_args_list:
                self.assertTrue(call.args and 0 < call.args[0] < 3 * 1024 * 1024)
            opener.return_value.open.assert_called_once()


if __name__ == "__main__":
    unittest.main()
