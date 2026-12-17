"""Offline first-frame rendering for AI Bench. Only cache misses need Playwright."""

import hashlib
import logging
import sys
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Lock, Thread


# Use the same response policy for the interactive preview and the cover.
CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data: blob:; "
    "media-src data: blob:; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
)
_ORIGIN = "https://bench.invalid/"


def _render(browser, html: bytes, scale: int) -> bytes:
    # Use a top-level sandbox for stable CSS dimensions even with 2x emulation.
    def serve(route):
        if route.request.url == _ORIGIN:
            route.fulfill(content_type="text/html; charset=utf-8", body=html,
                          headers={"Content-Security-Policy": CSP})
        else:
            route.abort()

    # A separate context discards each entry's DOM, scripts and storage.
    with browser.new_context(viewport={"width": 1280, "height": 720},
                             device_scale_factor=scale, offline=True,
                             service_workers="block", accept_downloads=False) as context:
        context.route("**/*", serve)
        page = context.new_page()
        page.set_default_timeout(4500)
        page.goto(_ORIGIN)
        page.wait_for_timeout(500)
        return page.screenshot(type="png")


class ThumbnailQueue:
    """Share duplicate requests and use Playwright on one worker thread only."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self._jobs = Queue()
        self._pending: dict[Path, Future] = {}
        self._lock = Lock()
        self._closed = False
        Thread(target=self._run, name="bench-covers", daemon=True).start()

    def get(self, html: bytes, scale: int = 1) -> Path | None:
        if scale not in (1, 2):
            return None
        path = self.cache_dir / f"{hashlib.sha256(html).hexdigest()}-{scale}x.png"
        with self._lock:
            if self._closed:
                return None
            if path.is_file():
                return path
            job = self._pending.get(path)
            if job is None:
                job = self._pending[path] = Future()
                self._jobs.put((path, html, scale))
        return job.result()

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                for job in self._pending.values():
                    job.set_result(None)
                self._pending.clear()
                self._jobs.put(None)

    def _run(self):
        with ExitStack() as stack:
            browser = None
            while True:
                try:
                    item = self._jobs.get(timeout=20 if browser else None)
                except Empty:
                    # Release Edge after the batch has finished.
                    try:
                        stack.close()
                    except Exception:
                        logging.exception("无法释放截图浏览器")
                    browser = None
                    continue
                if item is None or self._closed:
                    return
                path, html, scale = item
                result = None
                try:
                    if browser is None or not browser.is_connected():
                        from playwright.sync_api import sync_playwright

                        stack.close()
                        driver = stack.enter_context(sync_playwright())
                        browser = stack.enter_context(driver.chromium.launch(
                            channel="msedge" if sys.platform == "win32" else None,
                            chromium_sandbox=True, headless=True, timeout=10000,
                        ))
                    png = _render(browser, html, scale)
                    if self._closed:
                        return
                    self.cache_dir.mkdir(parents=True, exist_ok=True)
                    # Readers must never see a partially written image.
                    with TemporaryDirectory(dir=self.cache_dir) as directory:
                        temp = Path(directory) / "cover.png"
                        temp.write_bytes(png)
                        temp.replace(path)
                    result = path
                except Exception as exc:
                    if not self._closed:
                        logging.warning("无法生成封面 %s（%s）", path.name, exc)
                finally:
                    with self._lock:
                        job = self._pending.pop(path, None)
                        if job is not None:
                            job.set_result(result)
