"""Browser coverage for the local provider and automatic-evaluation UI.

The model call is replaced with a local deterministic function.  The browser still
uses the same temporary :class:`server.App` and Edge setup as ``test_ui.py``.
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from provider_runner import ProviderError
from server import App

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:  # pragma: no cover - exercised by the skip condition
    sync_playwright = None


QUESTION = "浏览器自动化默认题目\n请返回单文件 HTML。"
GENERATED_HTML = """<!doctype html>
<html><head><title>本机模拟供应商作品</title></head>
<body><main id="generated">local provider result</main></body></html>
"""


@unittest.skipUnless(
    sys.platform == "win32" and sync_playwright,
    "Requires Playwright + Microsoft Edge",
)
class AutomationBrowserTests(unittest.TestCase):
    """Exercise the automation dialog without an external network or API key."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "测试题.txt").write_text(QUESTION, encoding="utf-8-sig")
        self.started = threading.Event()
        self.progress_release = threading.Event()
        self.release = threading.Event()
        self.addCleanup(self.progress_release.set)
        self.addCleanup(self.release.set)
        self.prompts = []

        def fake_request_model(config, prompt, *, model, on_progress=None):
            # ProviderRunner executes this in its worker thread.  Holding the
            # event open lets the browser observe the queued/running state before
            # the result is published and the daily board is polled.
            self.prompts.append((config.name, model, prompt))
            self.started.set()
            if not self.progress_release.wait(5):
                raise ProviderError("测试未释放模拟正文")
            if on_progress:
                on_progress(7)
                on_progress(72)
            if not self.release.wait(8):
                raise ProviderError("测试模型等待超时")
            return GENERATED_HTML

        self.model_patch = self.enterContext(
            patch("provider_runner.request_model", side_effect=fake_request_model)
        )
        self.app = self.enterContext(App(root=self.root))
        self.service = threading.Thread(
            target=self.app.serve_forever, args=(0.03,), daemon=True
        )
        self.service.start()
        self.addCleanup(self.service.join, 3)
        self.addCleanup(self.app.shutdown)

        engine = self.enterContext(sync_playwright())
        browser = self.enterContext(
            engine.chromium.launch(channel="msedge", chromium_sandbox=True)
        )
        self.page = browser.new_page(viewport={"width": 1350, "height": 850})
        self.page.set_default_timeout(8000)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    def test_catalog_fallback_keeps_generation_url_and_manual_models(self):
        paths = []

        class Catalog(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                if self.path == "/models":
                    mime, body = "text/html", b"<!doctype html><title>Dashboard</title>"
                elif self.path == "/v1/models":
                    mime, body = "application/json", b'{"data":[{"id":"shared"},{"id":"new"}]}'
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        catalog = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Catalog))
        threading.Thread(target=catalog.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(catalog.shutdown)
        self.page.goto(self.app.origin)
        self.page.locator('.actions [data-do="automation"]').click()
        self.page.locator('[data-op="newProvider"]').click()
        form = self.page.locator("#providerForm").locator
        form('[name="api_key"]').fill("local-test-key")
        original = "manual, shared\n"
        form("#providerModels").fill(original)
        for protocol, path in (("responses", "/responses"), ("chat", "/chat/completions")):
            with self.subTest(protocol=protocol):
                url = f"http://127.0.0.1:{catalog.server_port}{path}"
                form('[name="protocol"]').select_option(protocol)
                form('[name="api_url"]').fill(url)
                form('[data-op="fetchModels"]').click()
                expect(form("#modelStatus")).to_contain_text("获取到 2 个模型，新增 1 个")
                expect(form("#modelStatus")).to_contain_text("本次未列出 1 个原有模型（manual），已保留")
                expect(form("#modelStatus")).to_contain_text("已从 /v1/models 获取，生成地址未修改")
                expect(form("#modelStatus")).to_contain_text("/v1" + path)
                expect(form('[name="api_url"]')).to_have_value(url)
                expect(form("#providerModels")).to_have_value("manual\nshared\nnew")
                form('[data-op="undoFetch"]').click()
                expect(form("#providerModels")).to_have_value(original)
                expect(form('[name="api_url"]')).to_have_value(url)
                expect(form("#modelStatus")).to_have_text("已恢复获取前的模型列表。")
        long_id = "a" * 80
        original = f"{long_id},alpha,alpha，beta,hidden-id,shared"
        form("#providerModels").fill(original)
        form('[data-op="fetchModels"]').click()
        expect(form("#modelStatus")).to_contain_text("本次未列出 4 个原有模型")
        expect(form("#modelStatus")).to_contain_text("a" * 28 + "…、alpha、beta 等")
        expect(form("#modelStatus")).not_to_contain_text("hidden-id")
        expect(form("#providerModels")).to_have_value(f"{long_id}\nalpha\nbeta\nhidden-id\nshared\nnew")
        form('[data-op="undoFetch"]').click()
        expect(form("#providerModels")).to_have_value(original)
        self.assertEqual(paths, ["/models", "/v1/models"] * 3)
        self.assertEqual(self.app.runner.providers.list_public(), [])
        self.assertEqual(self.errors, [])

    def test_question_provider_manual_run_and_snapshot(self):
        page = self.page
        q = page.locator
        catalog_calls = []

        class Catalog(BaseHTTPRequestHandler):
            def do_GET(self):
                catalog_calls.append((self.path, self.headers.get("Authorization")))
                payload = json.dumps({"object": "list", "data": [
                    {"id": "auto-model"}, {"id": "mock-model"}, {"id": "auto-model"}
                ]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        catalog = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Catalog))
        threading.Thread(target=catalog.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(catalog.shutdown)
        page.goto(self.app.origin)
        q(".floating [data-do=tools]").click()
        expect(q("#toolsPanel")).to_be_visible()

        # Open the automation dialog and verify the default file-backed question.
        q('#toolsPanel [data-do="automation"]').click()
        expect(q("#automation")).to_be_visible()
        q('.automation-tabs [data-atab="question"]').click()
        expect(q("#questionText")).to_have_value(QUESTION)
        expect(q("#questionSource")).to_have_text("来源：file")

        # Save a temporary override, then use the explicit reset action.  The
        # native confirmation is accepted here because this is the destructive
        # part of the UI flow being tested.
        changed = QUESTION + "\n这是一次临时覆盖。"
        q("#questionText").fill(changed)
        q("#questionForm button.primary").click()
        expect(q("#questionText")).to_have_value(changed)
        expect(q("#questionSource")).to_have_text("来源：custom")
        page.once("dialog", lambda dialog: dialog.accept())
        q('[data-op="resetQuestion"]').click()
        expect(q("#questionText")).to_have_value(QUESTION)
        expect(q("#questionSource")).to_have_text("来源：file")
        self.assertEqual((self.root / "测试题.txt").read_text(encoding="utf-8-sig"), QUESTION)

        # Only the catalog is served over loopback. Generation is mocked above.
        q('.automation-tabs [data-atab="providers"]').click()
        q('[data-op="newProvider"]').click()
        provider = q("#providerForm")
        expect(q("#providerListView")).to_be_hidden()
        expect(provider).to_be_visible()
        expect(provider.locator('[name="timeout"]')).to_have_value("600")
        provider.locator('input[name="name"]').fill("本机模拟供应商")
        provider.locator('input[name="api_url"]').fill(
            f"http://127.0.0.1:{catalog.server_port}/gateway/v1/chat/completions"
        )
        provider.locator('input[name="api_key"]').fill("local-test-key")
        original_models = "mock-model, mock-model\n"
        provider.locator('textarea[name="models"]').fill(original_models)

        # Discovering models uses only the local mock catalog. It merges with
        # hand-entered IDs, deduplicates, and does not save the provider.
        provider.locator('[data-op="fetchModels"]').click()
        expect(provider.locator("#providerModels")).to_have_value("mock-model\nauto-model")
        expect(provider.locator("#modelStatus")).to_contain_text("获取到 2 个模型")
        expect(provider.locator("#modelStatus")).not_to_contain_text("本次未列出")
        expect(provider.locator("#modelStatus")).not_to_contain_text("生成地址未修改")
        expect(provider.locator('[data-op="undoFetch"]')).to_be_visible()
        self.assertEqual(catalog_calls, [("/gateway/v1/models", "Bearer local-test-key")])
        self.assertEqual(self.app.runner.providers.list_public(), [])
        provider.locator('[data-op="undoFetch"]').click()
        expect(provider.locator("#providerModels")).to_have_value(original_models)
        provider.locator('[data-op="fetchModels"]').click()
        expect(provider.locator("#providerModels")).to_have_value("mock-model\nauto-model")
        provider.locator("#providerModels").fill("mock-model\nauto-model，manual-after-fetch")
        expect(provider.locator('[data-op="undoFetch"]')).to_be_hidden()
        provider.locator("button.primary").click()
        expect(q("#providerListView")).to_be_visible()
        expect(provider).to_be_hidden()
        expect(q("#providersList")).to_contain_text("本机模拟供应商")
        expect(q("#providersList")).to_contain_text("mock-model")
        self.assertNotIn("local-test-key", q("#providersList").inner_text())
        self.assertEqual(self.app.runner.providers.list_public()[0]["models"],
                         ["mock-model", "auto-model", "manual-after-fetch"])

        q('[data-op="editProvider"]').first.click()
        expect(q("#providerListView")).to_be_hidden()
        expect(provider).to_be_visible()
        expect(provider.locator('[name="api_key"]')).to_have_value("")
        provider.locator('[data-op="fetchModels"]').click()
        expect(provider.locator("#modelStatus")).to_contain_text("新增 0 个")
        expect(provider.locator("#modelStatus")).to_contain_text("本次未列出 1 个原有模型（manual-after-fetch）")
        self.assertEqual(catalog_calls, [("/gateway/v1/models", "Bearer local-test-key")] * 3)
        provider.locator('[name="api_url"]').fill(f"http://127.0.0.1:{catalog.server_port}/custom")
        expect(provider.locator('[name="api_key"]')).to_have_attribute("required", "")
        provider.locator('[name="api_key"]').fill("local-test-key")
        provider.locator('[data-op="fetchModels"]').click()
        expect(provider.locator("#modelStatus")).to_contain_text("可手动填写")
        expect(provider.locator("#providerModels")).to_have_value("mock-model\nauto-model\nmanual-after-fetch")
        self.assertEqual(len(catalog_calls), 3)
        provider.locator('.context [data-op="cancelProvider"]').click()
        expect(q("#providerListView")).to_be_visible()
        expect(provider).to_be_hidden()

        # Create a manual task and use the in-form "save and run" action.
        q('.automation-tabs [data-atab="tasks"]').click()
        q('[data-op="newTask"]').click()
        task = q("#taskForm")
        expect(q("#taskListView")).to_be_hidden()
        expect(task).to_be_visible()
        task.locator('input[name="name"]').fill("浏览器自动化手动任务")
        task.locator('select[name="provider_id"]').select_option(index=0)
        task.locator('select[name="model"]').select_option("auto-model")
        task.locator('select[name="schedule"]').select_option("manual")
        page.once("dialog", lambda dialog: dialog.accept())
        task.locator('button[type="submit"][value="run"]').click()
        expect(q("#taskListView")).to_be_visible()
        expect(task).to_be_hidden()
        expect(q("#tasksList")).to_contain_text("浏览器自动化手动任务")
        self.assertTrue(self.started.wait(5), "the mocked provider was not called")
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.prompts[0][1], "auto-model")
        self.assertTrue(self.prompts[0][2].startswith(QUESTION))

        # Live task polling first reports that no response text has arrived yet.
        expect(q("#tasksList")).to_contain_text("尚未收到正文", timeout=8000)
        self.progress_release.set()

        # Then it reports cumulative response text without disturbing an unsaved
        # task form while today's run list refreshes.
        expect(q("#tasksList")).to_contain_text("已接收正文 72 字符", timeout=8000)
        q('.automation-tabs [data-atab="today"]').click()
        expect(q("#runsList")).to_contain_text("已接收正文 72 字符", timeout=8000)
        q('.automation-tabs [data-atab="tasks"]').click()
        q('[data-op="newTask"]').click()
        draft = q("#taskForm")
        draft.locator('[name="name"]').fill("未保存草稿")
        draft.locator('[name="provider_id"]').select_option(index=1)
        draft.locator('[name="model"]').select_option("auto-model")
        draft.locator('[name="schedule"]').select_option("interval")
        draft.locator('[name="follow"]').uncheck()
        draft.locator('[name="prompt"]').fill("保留这份未保存的题目")
        q('.automation-tabs [data-atab="today"]').click()
        q('#dailyPanel [data-op="refreshTasks"]').click()
        q('.automation-tabs [data-atab="tasks"]').click()
        expect(q("#taskForm")).to_be_visible()
        expect(draft.locator('[name="name"]')).to_have_value("未保存草稿")
        expect(draft.locator('[name="provider_id"]')).to_have_value(
            self.app.runner.providers.list_public()[0]["id"]
        )
        expect(draft.locator('[name="model"]')).to_have_value("auto-model")
        expect(draft.locator('[name="schedule"]')).to_have_value("interval")
        expect(draft.locator('[name="follow"]')).not_to_be_checked()
        expect(draft.locator('[name="prompt"]')).to_have_value("保留这份未保存的题目")

        # Release the worker and let the page's polling discover the generated
        # daily entry.  The successful run switches the board to today's mode.
        release_time = time.monotonic()
        self.release.set()
        expect(q("#dailySummary")).to_be_visible(timeout=12000)
        expect(q("#board article")).to_have_count(1, timeout=12000)
        self.assertLess(time.monotonic() - release_time, 12)
        q('.automation-tabs [data-atab="today"]').click()
        expect(q("#taskCompletion")).to_be_visible()
        expect(q("#taskCompletion")).to_contain_text("1")
        expect(q("#taskCompletion")).to_contain_text("成功")
        expect(q("#runsList .run-status")).to_contain_text("已完成")
        expect(q("#runsList")).to_contain_text("已接收正文 72 字符")
        # Completion stays easy to find when moving between task settings and
        # today's run record, instead of disappearing with a short-lived toast.
        q('.automation-tabs [data-atab="tasks"]').click()
        expect(q("#taskCompletion")).to_be_visible()
        q('.automation-tabs [data-atab="today"]').click()
        expect(q("#taskCompletion")).to_be_visible()

        # Open the generated work and fetch the persisted prompt snapshot from
        # the real daily entry endpoint, rather than merely checking UI text.
        if q("#automation").is_visible():
            q('#automation [data-do="close"]').click()
        if q("#toolsPanel").is_visible():
            page.keyboard.press("Escape")
            expect(q("#toolsPanel")).to_be_hidden()
        card = q("#board article").first
        expect(card.locator(".cover img")).to_have_class("ready", timeout=24000)
        card.locator(".cover").click()
        expect(q("#preview")).to_be_visible()
        generated_work = page.frame_locator("#stage iframe")
        expect(generated_work.locator("#generated")).to_have_text("local provider result")
        expect(q("#preview aside details summary")).to_have_text("查看本次测试题")
        q("#preview aside details summary").click()
        expect(q("#preview aside details pre")).to_contain_text(QUESTION)

        self.assertEqual(self.errors, [])

    def configure_local_tasks(self, models):
        provider = self.app.runner.providers.save({
            "name": "本机状态测试供应商",
            "api_url": "http://127.0.0.1:9/v1/chat/completions",
            "protocol": "chat", "api_key": "local-test-key",
            "models": models, "enabled": True, "timeout": 10,
        })
        return [self.app.runner.save_task({
            "name": "状态测试 " + model, "provider_id": provider["id"],
            "model": model, "schedule": "manual", "enabled": True, "prompt": None,
        }) for model in models]

    def open_tasks(self):
        q = self.page.locator
        self.page.goto(self.app.origin)
        q(".floating [data-do=tools]").click()
        q('#toolsPanel [data-do="automation"]').click()
        q('.automation-tabs [data-atab="tasks"]').click()
        return q

    def test_provider_and_task_lists_open_separate_forms_and_return(self):
        self.configure_local_tasks(["separate-view-model"])
        for index in range(9):
            self.app.runner.providers.save({
                "name": f"本机滚动测试供应商 {index}",
                "api_url": f"http://127.0.0.1:9/provider-{index}/v1/chat/completions",
                "protocol": "chat", "api_key": "local-test-key",
                "models": [f"provider-model-{index}"], "enabled": True, "timeout": 10,
            })
        q = self.open_tasks()

        q('.automation-tabs [data-atab="providers"]').click()
        expect(q("#providersList .item")).to_have_count(10)
        provider_layout = q(".automation-body").evaluate("""body => {
            const list = body.querySelector('#providersList');
            const footer = body.querySelector('.provider-footer');
            const before = footer.getBoundingClientRect().top;
            list.scrollTop = list.scrollHeight;
            return {scrollable:list.scrollHeight > list.clientHeight,
                footerBefore:before, footerAfter:footer.getBoundingClientRect().top};
        }""")
        self.assertTrue(provider_layout["scrollable"])
        self.assertEqual(provider_layout["footerBefore"], provider_layout["footerAfter"])
        provider_form = q("#providerForm")
        expect(q("#providerListView")).to_be_visible()
        expect(provider_form).to_be_hidden()
        q('#providerListView [data-op="newProvider"]').click()
        expect(q("#providerListView")).to_be_hidden()
        expect(provider_form).to_be_visible()
        provider_form.locator('.context [data-op="cancelProvider"]').click()
        expect(provider_form).to_be_hidden()
        expect(q("#providerListView")).to_be_visible()

        q('[data-op="editProvider"]').first.click()
        expect(q("#providerListView")).to_be_hidden()
        expect(provider_form).to_be_visible()
        provider_form.locator('.context [data-op="cancelProvider"]').click()
        expect(q("#providerListView")).to_be_visible()

        q('.automation-tabs [data-atab="tasks"]').click()
        task_form = q("#taskForm")
        expect(q("#taskListView")).to_be_visible()
        expect(task_form).to_be_hidden()
        q('#taskListView [data-op="newTask"]').click()
        expect(q("#taskListView")).to_be_hidden()
        expect(task_form).to_be_visible()
        task_form.locator('.context [data-op="cancelTask"]').click()
        expect(task_form).to_be_hidden()
        expect(q("#taskListView")).to_be_visible()

        q('[data-op="editTask"]').click()
        expect(q("#taskListView")).to_be_hidden()
        expect(task_form).to_be_visible()
        task_form.locator('.context [data-op="cancelTask"]').click()
        expect(q("#taskListView")).to_be_visible()
        self.assertEqual(self.errors, [])

    def test_task_catalog_check_does_not_save_or_generate(self):
        tasks = self.configure_local_tasks(["old-model", "current-model"])
        q = self.open_tasks()
        q('[data-op="editTask"]').first.click()
        form = q("#taskForm")
        check = form.locator('[data-op="checkTaskModel"]')
        status = form.locator("#taskModelStatus")
        model = form.locator('[name="model"]')
        with patch("provider_runner.list_models", return_value={"models": ["current-model"]}) as catalog:
            check.click()
            expect(status).to_contain_text("本次未列出")
            expect(status).to_contain_text("current-model")
            expect(model).to_have_value("old-model")
            expect(form.locator('[name="name"]')).to_have_value("状态测试 old-model")
            model.select_option("current-model")
            expect(status).to_be_empty()
            check.click()
            expect(status).to_contain_text("未测试生成")
            self.assertEqual(catalog.call_count, 2)
            catalog.side_effect = ProviderError("列表查询超时")
            check.click()
            expect(status).to_contain_text("列表查询超时")
            expect(check).to_be_enabled()
        self.assertEqual(self.app.runner.list_tasks(), tasks)
        self.model_patch.assert_not_called()
        self.assertEqual(self.errors, [])

    def test_task_selection_runs_only_chosen_tasks_and_footer_stays_visible(self):
        created = self.configure_local_tasks([f"selection-model-{index}" for index in range(12)])
        requested_models = []

        def respond(config, prompt, *, model, on_progress=None):
            requested_models.append(model)
            return GENERATED_HTML

        self.model_patch.side_effect = respond
        q = self.open_tasks()
        task_list = q("#tasksList")
        expect(task_list.locator(".run-row")).to_have_count(12)
        task_list.locator(f'input[data-id="{created[0]["id"]}"]').check()
        expect(q("#taskSelectionCount")).to_have_text("已选 1 个可运行任务，共 12 个可选")
        expect(q('[data-op="runSelectedTasks"]')).to_have_text("运行已选任务（1）")

        self.page.once("dialog", lambda dialog: dialog.accept())
        q('[data-op="runSelectedTasks"]').click()
        expect(task_list.locator('.run-status[data-status="success"]')).to_have_count(1, timeout=8000)
        self.assertEqual(requested_models, ["selection-model-0"])
        expect(q("#taskSelectionCount")).to_have_text("已选 0 个可运行任务，共 12 个可选")

        q('[data-op="selectAllTasks"]').click()
        expect(task_list.locator('input.task-select:checked')).to_have_count(12)
        expect(q("#taskSelectionCount")).to_have_text("已选 12 个可运行任务，共 12 个可选")
        q('[data-op="clearSelectedTasks"]').click()
        expect(task_list.locator('input.task-select:checked')).to_have_count(0)

        geometry = q(".automation-body").evaluate("""body => {
            const list = body.querySelector('#tasksList');
            const footer = body.querySelector('.task-footer');
            const before = footer.getBoundingClientRect().top;
            list.scrollTop = list.scrollHeight;
            return {
                scrollable: list.scrollHeight > list.clientHeight,
                footerTopBefore: before,
                footerTopAfter: footer.getBoundingClientRect().top,
                bodyBottom: body.getBoundingClientRect().bottom,
                footerBottom: footer.getBoundingClientRect().bottom
            };
        }""")
        self.assertTrue(geometry["scrollable"])
        self.assertEqual(geometry["footerTopBefore"], geometry["footerTopAfter"])
        self.assertLessEqual(geometry["footerBottom"], geometry["bodyBottom"] + 1)
        self.assertEqual(self.errors, [])

    def test_batch_completion_distinguishes_success_and_failure_and_stays_visible(self):
        self.configure_local_tasks(["success-model", "error-model"])

        def respond(config, prompt, *, model, on_progress=None):
            if model == "error-model":
                raise ProviderError("本机模拟失败原因")
            return GENERATED_HTML

        self.model_patch.side_effect = respond
        q = self.open_tasks()
        q('[data-op="selectAllTasks"]').click()
        expect(q('#tasksList input.task-select:checked')).to_have_count(2)
        self.page.once("dialog", lambda dialog: dialog.accept())
        q('[data-op="runSelectedTasks"]').click()
        expect(q("#taskCompletion .completion-title")).to_have_text("评测结束，部分任务失败")
        expect(q("#taskCompletion .completion-summary")).to_contain_text("1 个成功")
        expect(q("#taskCompletion .completion-summary")).to_contain_text("1 个失败")
        expect(q("#taskCompletion .completion-summary")).to_contain_text("失败任务：状态测试 error-model")
        expect(q("#runsList .run-status[data-status=success]")).to_contain_text("已完成")
        expect(q("#runsList .run-status[data-status=failed]")).to_contain_text("失败")
        expect(q("#runsList .run-error")).to_contain_text("本机模拟失败原因")

        # The status summary remains visible in the dialog across tabs and
        # moves into the page when the dialog closes.
        q('.automation-tabs [data-atab="providers"]').click()
        expect(q("#taskCompletion")).to_be_visible()
        self.page.set_viewport_size({"width": 320, "height": 740})
        mobile_layout = q("#taskCompletion").evaluate("""element => ({
            columns: getComputedStyle(element).gridTemplateColumns.split(" ").length,
            summaryWidth: element.querySelector(".completion-summary").getBoundingClientRect().width,
            buttonTop: element.querySelector("[data-do='completionResults']").getBoundingClientRect().top,
            summaryTop: element.querySelector(".completion-summary").getBoundingClientRect().top
        })""")
        self.assertEqual(mobile_layout["columns"], 3)
        self.assertGreaterEqual(mobile_layout["summaryWidth"], 120)
        self.assertGreater(mobile_layout["buttonTop"], mobile_layout["summaryTop"])
        q('#automation [data-do="close"]').click()
        expect(q("main>#taskCompletion")).to_be_visible()
        self.assertEqual(q("#taskCompletion").evaluate(
            "element => getComputedStyle(element).position"), "sticky")
        self.assertEqual(self.errors, [])

    def test_cancelled_run_is_reported_as_cancelled(self):
        self.configure_local_tasks(["slow-model"])
        self.progress_release.set()

        def wait_for_cancel(config, prompt, *, model, on_progress=None):
            self.started.set()
            if on_progress:
                on_progress(9)
            self.release.wait(8)
            return GENERATED_HTML

        self.model_patch.side_effect = wait_for_cancel
        q = self.open_tasks()
        self.page.once("dialog", lambda dialog: dialog.accept())
        q('#tasksList [data-op="runTask"]').click()
        self.assertTrue(self.started.wait(5))
        q('#tasksList [data-op="cancelTaskRun"]').click()
        expect(q("#taskCompletion .completion-title")).to_have_text("评测已取消")
        expect(q("#taskCompletion .completion-summary")).to_contain_text("1 个取消")
        expect(q("#runsList .run-status[data-status=cancelled]")).to_contain_text("已取消")
        self.release.set()
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
