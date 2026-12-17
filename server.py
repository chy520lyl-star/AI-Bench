"""Local, single-directory AI Bench server. Run with py -3 server.py --open."""
import argparse
import hashlib
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from bench_data import Bench, export_csv
from bench_thumbnails import CSP, ThumbnailQueue
from provider_runner import ProviderRunner

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PANEL_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; frame-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/bench.css": ("bench.css", "text/css; charset=utf-8"),
    "/bench.js": ("bench.js", "text/javascript; charset=utf-8"),
    "/bench-mint.ico": ("bench-mint.ico", "image/x-icon"),
    **{f"/icons/{p.name}": (f"icons/{p.name}", "image/svg+xml")
       for p in (ROOT / "icons").glob("*.svg")},
}


def check_name(name):
    if (not name or name in {".", ".."} or Path(name).suffix.lower() != ".html"
            or any(ch in name for ch in '/\\:*?"<>|') or not name.strip()
            or any(ord(ch) < 32 for ch in name)
            or (sys.platform == "win32" and os.path.isreserved(name))):
        raise ValueError("请使用合法的单个 .html 文件名")
    return name


def import_work(folder, name, raw):
    """Publish one complete UTF-8 file, never replace another entry."""
    if not raw:
        raise ValueError("不能添加空文件")
    try:
        raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("请用 UTF-8 编码保存作品") from exc
    with tempfile.TemporaryDirectory(dir=folder) as directory:
        tmp = Path(directory) / "upload.tmp"
        tmp.write_bytes(raw)
        try:
            os.link(tmp, folder / check_name(name))
        except FileExistsError as exc:
            raise ValueError(f"{name} 已存在，请改名后再添加") from exc


class App(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, port=0, root=ROOT):
        super().__init__((HOST, port), Handler)
        self.origin = f"http://{HOST}:{self.server_port}"
        self.identity = hashlib.sha256(os.path.normcase(str(root.resolve())).encode()).hexdigest()
        self.live = Bench(root)
        self.demo = Bench(root / "examples") if (root / "examples/entries").is_dir() else None
        self.runner = ProviderRunner(root)
        self._day_lock = threading.Lock()
        self._day = self._day_covers = None
        self.covers = ThumbnailQueue(root / "previews")

    def daily(self):
        """Keep generated files, scores and even cache misses inside their calendar day."""
        with self._day_lock:
            folder = self.runner.runs.day_root()
            if self._day is None or self._day.entries.parent != folder:
                if self._day_covers is not None:
                    self._day_covers.close()
                self._day = Bench(folder)
                self._day_covers = ThumbnailQueue(folder / "previews")
            return self._day, self._day_covers

    def daily_status(self):
        bench, _ = self.daily()
        files = sorted(p.name for p in bench.entries.glob("*.html") if p.is_file() and not p.is_symlink())
        revision = hashlib.sha256(json.dumps(files).encode()).hexdigest()[:24]
        return {"date": bench.entries.parent.name, "count": len(files), "revision": revision}

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def server_close(self):
        if hasattr(self, "runner"):
            self.runner.close(wait=False)
        if getattr(self, "_day_covers", None):
            self._day_covers.close()
        if hasattr(self, "covers"):
            self.covers.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server: App

    def log_message(self, fmt, *args):
        if sys.stderr and not str(args[1] if len(args) > 1 else "").startswith("2"):
            super().log_message(fmt, *args)

    def send(self, data, mime="application/json; charset=utf-8", status=200,
             *, policy=PANEL_CSP, attachment=None, cache=False):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=86400, immutable" if cache else "no-store")
        self.send_header("Content-Security-Policy", policy)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        if attachment:
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(attachment))
        self.end_headers()
        self.wfile.write(data)

    def question(self, name=None):
        if name:
            folder = self.server.runner.runs.day_root() / "prompts"
            path = folder / (check_name(name) + ".txt")
            if path.is_symlink() or not path.is_file():
                raise ValueError("未找到当天的题目快照")
            return self.send({"text": path.read_text(encoding="utf-8-sig"), "source": "snapshot"})
        problems = self.server.runner.problems
        return self.send({"text": problems.read(), "source": problems.source})

    def automation(self, path, payload):
        if not isinstance(payload, dict):
            raise ValueError("请提交有效的配置")
        runner = self.server.runner
        if path == "/api/question":
            runner.problems.save(payload.get("text"))
            return self.question()
        if path == "/api/question/reset":
            runner.problems.reset()
            return self.question()
        if path == "/api/providers":
            return self.send({"provider": runner.providers.save(payload)})
        if path == "/api/providers/models":
            return self.send(runner.providers.discover_models(payload))
        if path == "/api/tasks":
            return self.send({"task": runner.save_task(payload)})
        identifier = payload.get("id")
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("请指定要操作的供应商或任务")
        if path == "/api/providers/delete":
            runner.remove_provider(identifier)
        elif path == "/api/tasks/run":
            return self.send({"task": runner.run_task(identifier)})
        elif path == "/api/tasks/delete":
            runner.remove_task(identifier)
        elif path == "/api/tasks/cancel":
            runner.cancel(identifier)
        else:
            return self.send({"error": "未知操作"}, status=404)
        return self.send({"ok": True})

    def dispatch(self):
        app = self.server
        if ("http://" + self.headers.get("Host", "")) != app.origin:
            return self.send({"error": "仅限本机评测台访问"}, status=403)
        url = urlsplit(self.path)
        path = url.path
        params = parse_qs(url.query)
        mode = params.get("mode", ["live"])[0]
        bench = app.demo if mode == "demo" else app.live
        covers = app.covers
        if mode == "daily":
            bench, covers = app.daily()
            if params.get("date", [bench.entries.parent.name])[0] != bench.entries.parent.name:
                raise ValueError("今日作品已换日，请刷新榜单")
        if bench is None or mode not in ("live", "demo", "auto", "daily"):
            raise ValueError("未找到对应的作品集")
        name = params.get("name", [""])[0]
        if self.command == "GET":
            if path in STATIC:
                file, mime = STATIC[path]
                return self.send((ROOT / file).read_bytes(), mime)
            if path == "/api/id":
                return self.send({"ai_bench": app.identity})
            if path == "/api/question":
                return self.question(name)
            if path == "/api/providers":
                return self.send({"providers": app.runner.providers.list_public()})
            if path == "/api/tasks":
                return self.send({"tasks": app.runner.list_tasks()})
            if path == "/api/daily":
                return self.send(app.daily_status())
            if path == "/api/board":
                if mode == "auto":
                    mode = "live"
                    if app.daily_status()["count"]:
                        bench, _ = app.daily()
                        mode = "daily"
                state = bench.snapshot()
                if params.get("mode") == ["auto"] and not state["entries"] and app.demo:
                    bench = app.demo
                    mode = "demo"
                    state = bench.snapshot()
                if mode == "daily":
                    state["date"] = bench.entries.parent.name
                return self.send(dict(state, mode=mode,
                                      has_demo=bool(app.demo), folder=str(app.live.entries)))
            if path in ("/work", "/cover"):
                file = bench.entries / check_name(name)
                if file.is_symlink() or not file.is_file():
                    raise FileNotFoundError
                html = file.read_bytes()
                if path == "/work":
                    if params.get("bridge") == ["1"]:
                        html += (b'<script>addEventListener("keydown",e=>{if(e.key==="Escape")'
                                 b'parent.postMessage("bench:exit","*")},true)</script>')
                    return self.send(html, "text/html; charset=utf-8", policy=CSP)
                scale = 2 if params.get("scale") == ["2"] else 1
                png = covers.get(html, scale)
                if not png:
                    return self.send({"error": "预览未能生成"}, status=503)
                return self.send(png.read_bytes(), "image/png",
                                 cache=mode != "daily" and params.get("v") == [hashlib.sha256(html).hexdigest()])
            if path == "/api/export":
                title = "AI_Bench_示例榜单.csv" if bench is app.demo else "AI_Bench_榜单.csv"
                if mode == "daily":
                    title = f"AI_Bench_今日作品_{bench.entries.parent.name}.csv"
                return self.send(export_csv(**bench.snapshot()), "text/csv; charset=utf-8", attachment=title)
        else:
            if (self.headers.get("Origin", app.origin) != app.origin
                    or self.headers.get("X-AI-Bench") != "1"):
                return self.send({"error": "请从本机评测台操作"}, status=403)
            size = int(self.headers.get("Content-Length", 0))
            if not 0 <= size <= 128 * 1024 * 1024:
                raise ValueError("文件过大，请直接复制到 entries 目录")
            if path != "/api/import" and size > 2 * 1024 * 1024:
                raise ValueError("提交的配置过大")
            self.connection.settimeout(30)
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("文件接收不完整，请重试")
            if path.startswith(("/api/tasks", "/api/providers", "/api/question")):
                return self.automation(path, json.loads(raw or b"{}"))
            if path == "/api/save":
                bench.save(json.loads(raw))
                return self.send({"saved": True})
            if path == "/api/import" and mode == "live":
                import_work(app.live.entries, name, raw)
                return self.send({"added": name})
            if path == "/api/stop":
                self.send({"stopped": True})
                app.shutdown()
                return
        self.send({"error": "未找到请求的内容"}, status=404)

    def do_GET(self):
        try:
            self.dispatch()
        except (ConnectionError, TimeoutError):
            pass
        except FileNotFoundError:
            self.send({"error": "文件已移出，请刷新作品"}, status=404)
        except (OSError, ValueError, RecursionError) as exc:
            self.send({"error": str(exc)}, status=400)

    do_POST = do_GET


def running(port):
    conn = http.client.HTTPConnection(HOST, port, timeout=0.6)
    try:
        conn.request("GET", "/api/id")
        identity = hashlib.sha256(os.path.normcase(str(ROOT)).encode()).hexdigest()
        return json.loads(conn.getresponse().read(512)) == {"ai_bench": identity}
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="AI Bench · 模型评测台")
    parser.add_argument("--open", action="store_true", help="启动后打开默认浏览器")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    for port in range(args.port, min(args.port + 100, 65536)):
        try:
            app = App(port)
        except OSError as exc:
            if exc.errno not in (48, 98, 10048, 10013):
                raise
            if not running(port):
                continue
            url = f"http://{HOST}:{port}/"
            print("AI_Bench 已在运行", url, flush=True)
            if args.open:
                webbrowser.open(url)
            return
        with app:
            print(f"AI Bench · 模型评测台  {app.origin}/\n作品目录  {app.live.entries}", flush=True)
            if args.open:
                threading.Timer(0.2, webbrowser.open, args=(app.origin + "/",)).start()
            try:
                app.serve_forever(poll_interval=0.2)
            except KeyboardInterrupt:
                pass
            return
    raise OSError("附近没有空闲端口，请使用 --port 指定其他端口")


if __name__ == "__main__":
    main()
