"""本机供应商配置、模型请求、任务调度与当日作品管理。"""
from __future__ import annotations

import base64
import ctypes
import http.client
import json
import os
import queue
import re
import secrets
import shutil
import socket
import ssl
import tempfile
import threading
import urllib.error
import urllib.request
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from bench_data import _metadata

MAX_PROMPT_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_MODEL_LIST_BYTES = 2 * 1024 * 1024
MAX_HTML_BYTES = 8 * 1024 * 1024
GENERATION_PATHS = {"chat": "/chat/completions", "responses": "/responses"}
DELIVERY = (
    "\n\n【本次 API 交付方式，优先于上述题目中的保存路径和回复格式】"
    "请仅在回复中返回完整的 UTF-8 单文件 HTML 源码，从 <!doctype html> 开始，到 </html> 结束。"
    "不要尝试访问本机文件、保存文件或只回复文件名，评测台将自动收录源码。"
    "所有资源须内嵌。若题目要求 bench-meta，请按实际求解结果填写。"
)


class ProviderError(ValueError):
    """可直接展示给评测人员的错误。"""


def _atomic(path, text):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                         dir=path.parent, prefix=".bench-", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def _write(path, data):
    _atomic(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _prompt(value):
    if not isinstance(value, str) or not value.strip():
        raise ProviderError("测试题内容不能为空")
    if len(value.encode()) > MAX_PROMPT_BYTES:
        raise ProviderError("测试题不能超过 256 KB")
    return value


class ProblemStore:
    """自定义测试题覆盖默认题目，恢复时原文件保持不变。"""

    def __init__(self, root):
        self.default_path = Path(root) / "测试题.txt"
        self.override_path = Path(root) / "题目覆盖.txt"
        self._lock = threading.RLock()

    @property
    def source(self):
        return "custom" if self.override_path.is_file() else "file"

    def read(self):
        with self._lock:
            path = self.override_path if self.source == "custom" else self.default_path
            try:
                return _prompt(path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError) as exc:
                raise ProviderError(f"无法读取 {path.name}，请检查文件和 UTF-8 编码。") from exc

    def save(self, text):
        with self._lock:
            _atomic(self.override_path, _prompt(text))

    def reset(self):
        with self._lock:
            self.override_path.unlink(missing_ok=True)


def _endpoint(value):
    if not isinstance(value, str):
        raise ProviderError("请填写完整 API 地址")
    value = value.strip()
    try:
        url = urlsplit(value)
        host = url.hostname
        if (not host or url.username is not None or url.query or url.fragment or url.port == 0
                or "\\" in value or re.search(r"[\x00-\x20\x7F]", value)):
            raise ValueError
        if url.scheme != "https" and not (url.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
            raise ValueError
    except ValueError as exc:
        raise ProviderError("请填写不含密钥、账号、查询参数或片段的完整 HTTPS 地址，本机可用 HTTP。") from exc
    return value


def _dpapi(data, encrypt):
    """使用当前 Windows 用户密钥保护凭据，不允许弹出交互窗口。"""
    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.addressof(buf))
    dest = Blob()
    crypt = ctypes.windll.crypt32
    operation = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    if not operation(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dest)):
        raise ProviderError("Windows 无法处理本机凭据，请在原用户环境下重新配置密钥。")
    try:
        return ctypes.string_at(dest.data, dest.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dest.data))


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,64}", value):
        raise ProviderError("ID 格式不正确")
    return value


def _name(value, kind):
    if not isinstance(value, str) or not value.strip() or len(value) > 240:
        raise ProviderError(f"{kind}不能为空且不超过 240 个字符")
    return value.strip()


@dataclass(frozen=True)
class ProviderConfig:
    id: str
    name: str
    api_url: str
    api_key: str = field(repr=False)
    protocol: str = "chat"
    models: tuple[str, ...] = ()
    enabled: bool = True
    timeout: int = 600

    def __post_init__(self):
        _identifier(self.id)
        object.__setattr__(self, "name", _name(self.name, "供应商名称"))
        object.__setattr__(self, "api_url", _endpoint(self.api_url))
        if self.protocol not in ("chat", "responses"):
            raise ProviderError("协议必须是 chat 或 responses")
        if not isinstance(self.api_key, str) or not re.fullmatch("[!-~]+", self.api_key):
            raise ProviderError("请填写有效的 API 密钥")
        if not isinstance(self.models, (list, tuple)) or not self.models:
            raise ProviderError("请至少选择一个模型")
        models = dict.fromkeys(_name(m, "模型名") for m in self.models)
        object.__setattr__(self, "models", tuple(models))
        if type(self.enabled) is not bool or type(self.timeout) not in (float, int) or not 1 <= self.timeout <= 600:
            raise ProviderError("请检查启用状态和请求超时，超时须在 1 到 600 秒之间")

    def public_dict(self):
        data = asdict(self)
        data.pop("api_key")
        return dict(data, models=list(self.models), has_key=True)


class ProviderStore:
    def __init__(self, root):
        self.path = Path(root) / "providers.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _read(self):
        if not self.path.exists():
            return {}
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))["providers"]
            providers = {}
            for key, row in rows.items():
                if "protected" in row:
                    if os.name != "nt":
                        raise ProviderError("仅原 Windows 用户可以读取这些密钥")
                    secret = _dpapi(base64.b64decode(row.pop("protected")), False)
                    row["api_key"] = secret.decode()
                provider = ProviderConfig(**row)
                if key != provider.id:
                    raise ValueError
                providers[key] = provider
            return providers
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ProviderError("无法读取 providers.json，请在原账户下检查供应商配置。") from exc

    def _write(self, providers):
        rows = {}
        for key, provider in providers.items():
            row = asdict(provider)
            if os.name == "nt":
                raw = row.pop("api_key").encode()
                row["protected"] = base64.b64encode(_dpapi(raw, True)).decode()
            rows[key] = row
        _write(self.path, {"version": 1, "providers": rows})

    def list_public(self):
        with self._lock:
            return [p.public_dict() for p in self._read().values()]

    def get(self, provider_id):
        with self._lock:
            try:
                return self._read()[_identifier(provider_id)]
            except KeyError as exc:
                raise ProviderError("未找到供应商") from exc

    def discover_models(self, payload):
        """List available models without saving provider settings or starting a run."""
        if not isinstance(payload, dict):
            raise ProviderError("请填写供应商 API 地址")
        provider_id = payload.get("id")
        old = self.get(provider_id) if provider_id else None
        api_url = _endpoint(payload.get("api_url"))
        if "protocol" in payload and payload["protocol"] not in ("chat", "responses"):
            raise ProviderError("协议必须是 chat 或 responses")
        api_key = payload.get("api_key")
        if not api_key:
            if old and old.api_url == api_url:
                api_key = old.api_key
            else:
                raise ProviderError("请填写 API Key。编辑供应商时，只有 API 地址未更改才能沿用已保存密钥。")
        return list_models(api_url, api_key, payload.get("protocol"))

    def save(self, payload):
        if not isinstance(payload, dict):
            raise ProviderError("请填写供应商配置")
        with self._lock:
            providers = self._read()
            key = _identifier(payload.get("id") or secrets.token_hex(8))
            old = providers.get(key)
            fields = asdict(old) if old else {"id": key}
            fields.update({k: payload[k] for k in ProviderConfig.__dataclass_fields__
                           if k in payload and k not in ("api_key", "id")})
            if payload.get("api_key"):
                fields["api_key"] = payload["api_key"]
            elif not old or _endpoint(fields["api_url"]) != old.api_url:
                raise ProviderError("新增供应商或变更 API 地址时须填写密钥")
            try:
                provider = ProviderConfig(**fields)
            except TypeError as exc:
                raise ProviderError("请完整填写供应商名称、API 地址和模型") from exc
            providers[key] = provider
            self._write(providers)
            return provider.public_dict()

    def remove(self, provider_id):
        with self._lock:
            providers = self._read()
            if not providers.pop(_identifier(provider_id), None):
                raise ProviderError("未找到供应商")
            self._write(providers)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _provider_headers(api_key, *, stream=False):
    """Identify the application consistently for discovery and generation."""
    return {
        "User-Agent": "AI-Bench/1.0",
        "Authorization": "Bearer " + api_key,
        "Accept": "text/event-stream, application/json" if stream else "application/json",
    }


def _catalog_error(error):
    """Only report known errors. Provider diagnostics can contain credentials."""
    status = error.code
    if error.headers.get("cf-mitigated", "").lower() == "challenge":
        return "站点要求交互验证，请确认供应商提供的 API 入口。"
    if status == 403:
        try:
            body = json.loads(error.read(8192))
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            body = None
        if isinstance(body, dict) and body.get("error_code") in (1010, "1010"):
            return "Cloudflare 1010 拒绝了客户端请求，请向供应商确认 API 访问策略。"
        return "站点拒绝访问，请检查密钥分组、模型列表权限和 API 访问策略。"
    if 300 <= status < 400:
        return "站点要求跳转，请按供应商文档填写最终 API 地址。"
    if status == 401:
        return "密钥验证失败，请检查该站点的 API Key 是否有效。"
    if status in (404, 405):
        return "找不到可用的模型列表接口，请核对 API 地址和版本前缀。"
    if status == 429:
        return "请求过于频繁或额度受限，请稍后再试。"
    if status >= 500:
        return "供应商服务暂时异常，请稍后再试。"
    return "请检查供应商的 API 地址和模型列表权限。"


def _is_web_page(raw, media_type):
    prefix = raw.removeprefix(b"\xef\xbb\xbf").lstrip()[:16].lower()
    return media_type == "text/html" or prefix.startswith((b"<!doctype html", b"<html"))


def _read_catalog(opener, url, headers, timeout, *, allow_version_retry):
    """Return None only for a missing unversioned route or a web page."""
    request = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.headers.get("cf-mitigated", "").lower() == "challenge":
                raise ProviderError("模型列表接口要求交互验证，请确认供应商提供的 API 入口。")
            raw = response.read(MAX_MODEL_LIST_BYTES + 1)
            media_type = response.headers.get_content_type()
    except urllib.error.HTTPError as exc:
        with exc:
            if (allow_version_retry and exc.code in (404, 405)
                    and exc.headers.get("cf-mitigated", "").lower() != "challenge"):
                return None
            message = _catalog_error(exc)
        raise ProviderError(f"获取模型列表失败，HTTP {exc.code}。{message}") from None
    except ProviderError:
        raise
    except (OSError, ValueError, http.client.HTTPException) as exc:
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise ProviderError("获取模型列表超时，请稍后重试。") from None
        raise ProviderError("获取模型列表时连接失败，请检查地址和网络。") from None
    if len(raw) > MAX_MODEL_LIST_BYTES:
        raise ProviderError("供应商返回的模型列表超过 2 MB 限制")
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError, RecursionError):
        if _is_web_page(raw, media_type):
            if allow_version_retry:
                return None
            raise ProviderError("模型列表接口返回了网页，请核对供应商的 API 地址和版本前缀。") from None
        raise ProviderError("供应商返回的模型列表不是有效 JSON") from None
    if not isinstance(payload, dict):
        raise ProviderError("供应商响应中没有 OpenAI-compatible 的 data 模型列表")
    return payload


def list_models(api_url, api_key, protocol=None, *, timeout=15):
    """Fetch the OpenAI-compatible model catalog for a full generation URL."""
    api_url = _endpoint(api_url)
    if not isinstance(api_key, str) or not re.fullmatch("[!-~]+", api_key):
        raise ProviderError("请填写有效的 API Key")
    parsed = urlsplit(api_url)
    path = parsed.path.rstrip("/")
    if protocol is None:
        protocol = next((name for name, suffix in GENERATION_PATHS.items() if path.endswith(suffix)), None)
    if protocol not in GENERATION_PATHS or not path.endswith(GENERATION_PATHS[protocol]):
        raise ProviderError("API 地址需要以所选协议的 /chat/completions 或 /responses 结尾")
    model_path = path.removesuffix(GENERATION_PATHS[protocol]) + "/models"
    opener = urllib.request.build_opener(_NoRedirect)
    headers = _provider_headers(api_key)
    payload = _read_catalog(opener, parsed._replace(path=model_path).geturl(), headers, timeout,
                            allow_version_retry=model_path == "/models")
    used_v1 = payload is None
    if used_v1:
        payload = _read_catalog(opener, parsed._replace(path="/v1/models").geturl(), headers,
                                timeout, allow_version_retry=False)
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ProviderError("供应商响应中没有 OpenAI-compatible 的 data 模型列表")
    models = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        model = row["id"].strip()
        # Each ID must round-trip through the editable comma/newline-separated field.
        if (not model or len(model) > 240 or re.search(r"[,，\x00-\x1f\x7f\ud800-\udfff]", model)
                or model == api_key or (len(api_key) >= 8 and api_key in model)):
            continue
        models[model] = None
    if not models:
        raise ProviderError("没有获取到有效的模型 ID，请检查接口权限。")
    result = {"models": list(models)}
    if used_v1:
        result["catalog_path"] = "/v1/models"
    return result


def extract_text(payload, protocol):
    if not isinstance(payload, dict):
        raise ProviderError("供应商响应必须是 JSON 对象")
    if protocol == "chat":
        choices = payload.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str) and content.strip():
                return content
            blocks = content if isinstance(content, list) else []
        else:
            blocks = []
    else:
        if payload.get("status") in ("failed", "incomplete", "cancelled"):
            raise ProviderError("模型未完成生成，请检查供应商输出长度限制和任务状态")
        if isinstance(payload.get("output_text"), str) and payload["output_text"].strip():
            return payload["output_text"]
        output = payload.get("output") or []
        blocks = [block for item in output if isinstance(item, dict) and
                  item.get("type", "message") == "message" and isinstance(item.get("content"), list)
                  for block in item["content"]] if isinstance(output, list) else []
    text = "".join(b["text"] for b in blocks if isinstance(b, dict) and isinstance(b.get("text"), str)
                   and b.get("type", "text") in ("text", "output_text"))
    if not text.strip():
        raise ProviderError("供应商响应中没有可用的文本输出")
    return text


def _generation_path_hint(config):
    # Only suggest a version for a bare route. Never replay a billable POST.
    path = GENERATION_PATHS[config.protocol]
    if urlsplit(config.api_url).path.rstrip("/") == path:
        return f"请核对供应商文档，确认生成地址是否应使用 /v1{path}。"
    return "请按供应商文档核对完整生成地址和协议。"


def _connection_error(exc, started, *, tunnel=False):
    """Handle urllib's wrapped socket failures without displaying private details."""
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, TimeoutError):
        return f"供应商响应超时（已等待 {int(time.monotonic() - started)} 秒），请检查网络或调高超时。"
    if isinstance(reason, socket.gaierror):
        return "域名解析失败，请检查供应商域名、DNS 和代理设置。"
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "供应商的 HTTPS 证书验证失败，请核对域名、系统时间和证书。"
    if isinstance(reason, ssl.SSLError):
        return "与供应商的 TLS 连接失败，请检查 HTTPS 地址和代理设置。"
    if isinstance(reason, ConnectionRefusedError):
        return "连接被拒绝，请检查供应商地址、端口和代理设置。"
    if isinstance(reason, http.client.RemoteDisconnected):
        if tunnel and isinstance(exc, urllib.error.URLError):
            return "建立 HTTPS 代理隧道时连接断开，尚未发送题目，请检查代理。"
        return "等待 HTTP 响应头时连接断开，无法确认供应商是否已处理。请先核对用量和模型，再决定是否重试。"
    if isinstance(reason, ConnectionResetError):
        return "连接被对端重置，请检查供应商服务或代理。"
    return "供应商连接中断，请检查网络、代理和供应商服务状态。"


def request_model(config, prompt, *, model, on_progress=None):
    if model not in config.models or not config.enabled:
        raise ProviderError("供应商已停用或模型不在列表中")
    content = _prompt(prompt) + DELIVERY
    if config.protocol == "chat":
        body = {"model": model, "messages": [{"role": "user", "content": content}]}
    else:
        body = {"model": model, "input": content, "stream": True}
    headers = _provider_headers(config.api_key, stream=config.protocol == "responses")
    headers["Content-Type"] = "application/json"
    request = urllib.request.Request(config.api_url, data=json.dumps(body, ensure_ascii=False).encode(),
                                     headers=headers)
    started = time.monotonic()
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=config.timeout) as response:
            media_type = response.headers.get_content_type()
            if response.headers.get("cf-mitigated", "").lower() == "challenge":
                raise ProviderError("生成接口要求交互验证，请确认供应商提供的 API 入口。")
            if config.protocol == "responses" and media_type == "text/event-stream":
                return _read_response_stream(response, api_key=config.api_key, started=started,
                                             timeout=config.timeout, on_progress=on_progress)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        with exc:
            message = _unavailable_error(exc) if exc.code == 503 else _upstream_http_error(exc.code, config)
        raise ProviderError(message) from None
    except (http.client.HTTPException, OSError) as exc:
        tunnel = bool(getattr(request, "_tunnel_host", None))
        raise ProviderError(_connection_error(exc, started, tunnel=tunnel)) from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ProviderError("供应商响应超过 16 MB 限制")
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        if _is_web_page(raw, media_type):
            raise ProviderError("生成接口返回了网页。" + _generation_path_hint(config)) from None
        raise ProviderError("供应商返回的不是有效 JSON") from None
    return extract_text(payload, config.protocol)


def _unavailable_error(error):
    """Translate known 503 details without exposing the response or replaying a POST."""
    prefix = "供应商响应异常（HTTP 503），"
    reason = "生成服务暂时不可用。"
    if error.headers.get("cf-mitigated", "").lower() == "challenge":
        return prefix + "站点要求交互验证，请核对 API 入口。"
    if error.headers.get_content_type() == "application/json":
        try:
            body = json.loads(error.read(8192))
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            body = None
        detail = body.get("error", body) if isinstance(body, dict) else None
        if isinstance(detail, dict):
            code = detail.get("code") or detail.get("type")
            if code in ("model_not_found", "model_not_available", "model_unavailable"):
                reason = "当前模型暂不可用。"
            elif code in ("no_available_channels", "no_available_accounts", "no_available_providers"):
                reason = "暂时没有可用的上游渠道。"
            elif code in ("overloaded_error", "server_overloaded"):
                reason = "生成服务繁忙。"
    message = prefix + reason
    delay = error.headers.get("Retry-After", "").strip()
    if re.fullmatch(r"[0-9]{1,5}", delay) and int(delay) > 0:
        return message + f"供应商建议至少等待 {int(delay)} 秒再试。"
    return message + "请稍后重试，若持续失败可在「编辑任务」中核对模型。"


def _upstream_http_error(status, config):
    if status in (401, 403):
        return f"供应商返回 HTTP {status}，密钥无效、无权限，或请求被站点安全策略拦截。"
    if status == 402:
        return "供应商返回 HTTP 402，账户余额或订阅不足。"
    if status == 404:
        return "供应商返回 HTTP 404，找不到生成接口或指定资源。" + _generation_path_hint(config)
    if status == 405:
        return "供应商返回 HTTP 405，当前地址不接受 POST 请求。" + _generation_path_hint(config)
    if status == 408:
        return "供应商返回 HTTP 408，服务端等待请求超时。"
    if status == 413:
        return "供应商返回 HTTP 413，请求内容超出服务端限制。"
    if status == 422:
        return "供应商返回 HTTP 422，模型、参数或流式请求格式不受支持。"
    if status == 429:
        return "供应商返回 HTTP 429，请求过快或并发、额度受限。"
    if 500 <= status <= 599:
        return f"供应商返回 HTTP {status}，上游服务暂时异常。"
    return f"供应商返回 HTTP {status}，请检查接口地址、协议与权限。"


def _read_response_stream(response, *, api_key, started, timeout, on_progress=None):
    """Read bounded OpenAI-compatible Responses SSE and require a complete response."""
    items = {}
    event_data = []
    total_bytes = 0
    total_delta_chars = 0
    complete = False

    def consume_event():
        nonlocal total_delta_chars, complete
        if not event_data:
            return
        raw = "\n".join(event_data)
        event_data.clear()
        if raw == "[DONE]":
            return
        try:
            event = json.loads(raw)
        except (UnicodeError, ValueError, RecursionError):
            raise ProviderError("供应商的流式响应包含无效 JSON。") from None
        if not isinstance(event, dict):
            raise ProviderError("供应商返回了无法识别的流式响应。")
        kind = event.get("type")
        if kind in ("error", "response.failed"):
            err = event.get("response") if kind == "response.failed" else event
            err = err.get("error") if isinstance(err, dict) else None
            code = err.get("code") if isinstance(err, dict) else event.get("code")
            if (isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,48}", code)
                    and code not in api_key and api_key not in code):
                raise ProviderError(f"供应商在生成期间返回错误（{code}）；请检查上游用量、权限或模型状态。")
            raise ProviderError("供应商在生成期间返回错误；请检查上游用量、权限或模型状态。")
        if kind == "response.incomplete":
            raise ProviderError("供应商生成未完成，可能触发输出长度、时限或用量限制。")
        if kind == "response.output_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise ProviderError("供应商的流式响应格式无效。")
            key = (event.get("output_index", 0), event.get("content_index", 0))
            items[key] = items.get(key, "") + delta
            total_delta_chars += len(delta)
            if on_progress is not None:
                on_progress(total_delta_chars)
        elif kind == "response.output_text.done":
            finalized = event.get("text")
            if not isinstance(finalized, str):
                raise ProviderError("供应商的流式响应格式无效。")
            key = (event.get("output_index", 0), event.get("content_index", 0))
            items[key] = finalized
        elif kind == "response.completed":
            result = event.get("response")
            if not isinstance(result, dict):
                raise ProviderError("供应商未返回完整的 Responses 结果。")
            if result.get("status") in ("failed", "incomplete", "cancelled"):
                raise ProviderError("供应商生成未完成，请检查上游用量限制和模型状态。")
            try:
                return extract_text(result, "responses")
            except ProviderError:
                fallback = "".join(value for _, value in sorted(items.items()))
                if fallback.strip():
                    return fallback
                raise
        return None

    try:
        while True:
            line = response.readline(MAX_RESPONSE_BYTES + 1)
            if not line:
                break
            total_bytes += len(line)
            if total_bytes > MAX_RESPONSE_BYTES:
                raise ProviderError("供应商流式响应超过 16 MB 限制。")
            if line in (b"\n", b"\r\n"):
                result = consume_event()
                if result is not None:
                    complete = True
                    return result
                continue
            try:
                decoded = line.decode("utf-8-sig" if total_bytes == len(line) else "utf-8").rstrip("\r\n")
            except UnicodeError:
                raise ProviderError("供应商的流式响应不是有效 UTF-8。") from None
            if decoded.startswith("data:"):
                event_data.append(decoded[5:].lstrip())
        result = consume_event()
        if result is not None:
            complete = True
            return result
    except (TimeoutError, socket.timeout):
        raise ProviderError(f"供应商流式响应超时（已等待 {int(time.monotonic() - started)} 秒）；可检查网络或调高超时。") from None
    except (ConnectionError, http.client.HTTPException, OSError):
        raise ProviderError(f"已收到 {sum(map(len, items.values()))} 个字符后，供应商连接中断；未完成的内容不会收录。") from None
    if not complete:
        raise ProviderError(f"供应商流式响应提前结束（已收到 {sum(map(len, items.values()))} 个字符，超时设为 {timeout} 秒），没有收到完成事件。")


def extract_html(text):
    start = re.search(r"<!doctype\s+html\b|<html(?=[\s>])", text, re.I)
    ends = list(re.finditer(r"</html\s*>", text, re.I))
    if not start or not ends or start.start() > ends[-1].start():
        raise ProviderError("模型输出缺少完整的 HTML 文档，可能已被截断")
    html = text[start.start():ends[-1].end()]
    if not re.search(r"<html(?=[\s>])", html, re.I):
        raise ProviderError("模型输出缺少 HTML 根标签")
    if len(html.encode()) > MAX_HTML_BYTES:
        raise ProviderError("模型作品超过 8 MB 限制")
    return html


def ensure_metadata(html, *, channel, model):
    # 仅采用真实作答，供应商与模型以本次请求的配置为准。缺失作答仍显示格式违规。
    meta = _metadata(html.encode())
    meta = {k: meta[k] for k in ("answer_A", "answer_B", "allocation") if meta[k] is not None}
    meta.update(channel=channel, model=model)
    data = json.dumps(meta, ensure_ascii=False).replace("<", r"\u003c")
    tag = '<script type="application/json" id="bench-meta">' + data + "</script>"
    old = re.compile(r"""<script\b(?=[^>]*\bid\s*=\s*(?:"bench-meta"|'bench-meta'|bench-meta(?=[\s>])))[^>]*>.*?</script\s*>""", re.I | re.S)
    html = old.sub("", html)
    start = re.search(r"<head(?:\s[^>]*)?>", html, re.I) or re.search(r"<html(?:\s[^>]*)?>", html, re.I)
    if not start:
        raise ProviderError("作品缺少合法的 HTML 根标签")
    return html[:start.end()] + tag + html[start.end():]


def _link(path):
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


class DailyRunStore:
    """每个自然日有独立的作品、题目、封面和评分目录。"""
    marker = ".ai-bench-day"

    def __init__(self, root, *, clock=None):
        self.root = Path(root).resolve() / "runs"
        self.clock = clock or (lambda: datetime.now().astimezone())
        self._lock = threading.RLock()
        self.root.mkdir(parents=True, exist_ok=True)
        self.cleanup()

    def today(self):
        return self.clock().date()

    def _owns(self, folder):
        marker = folder / self.marker
        return (not _link(folder) and not _link(marker) and marker.is_file()
                and marker.read_bytes() == ("AI Bench v1 " + folder.name + "\n").encode())

    def _check_root(self):
        if _link(self.root) or self.root.resolve() != self.root:
            raise ProviderError("runs 目录不能是链接或目录联接")

    def day_root(self):
        with self._lock:
            self._check_root()
            path = self.root / self.today().isoformat()
            if _link(path):
                raise ProviderError("今日目录不能是链接或目录联接")
            path.mkdir(exist_ok=True)
            if not self._owns(path):
                if any(path.iterdir()):
                    raise ProviderError("今日目录含其他文件，未被评测台接管")
                _atomic(path / self.marker, "AI Bench v1 " + path.name + "\n")
            for name in ("entries", "previews", "prompts", "scores.json"):
                if _link(path / name):
                    raise ProviderError("今日目录含链接，请检查后重试")
            return path

    @staticmethod
    def _safe_tree(folder):
        # 拒绝含软链、目录联接、未知顶层文件的目录，保留可能属于用户的资料。
        allowed = {"entries", "previews", "prompts", "scores.json", DailyRunStore.marker}
        for item in folder.iterdir():
            if item.name not in allowed or _link(item):
                return False
            if item.is_dir() and any(_link(child) or child.is_dir() for child in item.iterdir()):
                return False
        return True

    def cleanup(self):
        with self._lock:
            self._check_root()
            today = self.today().isoformat()
            for item in self.root.iterdir():
                if item.name >= today or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", item.name):
                    continue
                try:
                    date.fromisoformat(item.name)
                    if (item.is_dir() and self._owns(item) and item.resolve().parent == self.root
                            and self._safe_tree(item)):
                        shutil.rmtree(item)
                except (ValueError, OSError):
                    # 缩略图或作品可能暂时处于打开状态，下一轮再清理。
                    continue

    def snapshot(self, provider_id, model, prompt):
        with self._lock:
            day = self.day_root()
            stem = re.sub(r"[^-\w.]+", "_", f"{provider_id}_{model}")[:72]
            name = self.clock().strftime("%H%M%S_") + stem + "_" + secrets.token_hex(6) + ".html"
            prompts = day / "prompts"
            prompts.mkdir(exist_ok=True)
            _atomic(prompts / (name + ".txt"), prompt)
            return day / "entries" / name

    def publish(self, path, html):
        with self._lock:
            if path.parent != self.day_root() / "entries":
                raise ProviderError("已跨过本机午夜，昨日测试的返回内容已丢弃")
            path.parent.mkdir(exist_ok=True)
            _atomic(path, html)


_ACTIVE = ("queued", "running")


def _next(task, now):
    if not task["enabled"] or task["schedule"] == "manual":
        return None
    if task["schedule"] == "daily":
        hour, minute = map(int, task["run_at"].split(":"))
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
    else:
        target = now + timedelta(minutes=task["interval_minutes"])
    return target.isoformat()


class ProviderRunner:
    """持久化任务配置。活动任务不会重叠，错过多轮只调度一次。"""

    def __init__(self, root, *, max_workers=2, clock=None):
        self.providers = ProviderStore(root)
        self.problems = ProblemStore(root)
        self.runs = DailyRunStore(root, clock=clock)
        self._clock = self.runs.clock
        self._lock = threading.RLock()
        self._path = Path(root) / "tasks.json"
        self._tasks = self._load()
        self._jobs = queue.Queue()
        self._active = {}
        self._started = {}
        self._received = {}
        self._closed = threading.Event()
        self._threads = [threading.Thread(target=self._worker, daemon=True, name=f"bench-model-{i}")
                         for i in range(max_workers)]
        self._threads.append(threading.Thread(target=self._schedule, daemon=True, name="bench-schedule"))
        for worker in self._threads:
            worker.start()

    def _load(self):
        if not self._path.exists():
            return {}
        try:
            tasks = json.loads(self._path.read_text(encoding="utf-8"))["tasks"]
            for key, row in tasks.items():
                if _identifier(key) != row["id"] or row["schedule"] not in ("manual", "daily", "interval"):
                    raise ValueError
                if row["status"] in _ACTIVE:
                    row.update(status="failed", last_error="上次运行被中断，请检查后手动重试。")
                if row.get("next_run_at"):
                    datetime.fromisoformat(row["next_run_at"])
            return tasks
        except (KeyError, ValueError, TypeError, AttributeError, OSError) as exc:
            raise ProviderError("tasks.json 无效，请备份后修复。") from exc

    def list_tasks(self):
        with self._lock:
            now = time.monotonic()
            result = []
            for task in self._tasks.values():
                row = task.copy()
                key = task["id"]
                if key in self._started:
                    row["elapsed_seconds"] = round(max(0, now - self._started[key]))
                if key in self._received:
                    row["received_chars"] = self._received[key]
                result.append(row)
            return result

    def _update(self, key, task):
        tasks = self._tasks.copy()
        if task is None:
            del tasks[key]
        else:
            tasks[key] = task
        _write(self._path, {"version": 1, "tasks": tasks})
        self._tasks = tasks
        return task.copy() if task else None

    def _get(self, key):
        try:
            return self._tasks[_identifier(key)]
        except KeyError as exc:
            raise ProviderError("未找到任务") from exc

    def save_task(self, payload):
        if not isinstance(payload, dict):
            raise ProviderError("任务配置必须为对象")
        with self._lock:
            key = _identifier(payload.get("id") or secrets.token_hex(8))
            old = self._tasks.get(key, {})
            if key in self._active:
                raise ProviderError("请先取消当前运行再修改任务")
            merged = old | payload
            config = self.providers.get(merged.get("provider_id"))
            model = merged.get("model")
            if model not in config.models:
                raise ProviderError("所选模型不在供应商配置中")
            schedule = merged.get("schedule", "manual")
            enabled = merged.get("enabled", schedule == "manual")
            if schedule not in ("manual", "daily", "interval") or type(enabled) is not bool:
                raise ProviderError("请检查任务的运行方式和启用状态")
            at = merged.get("run_at") or "09:00"
            if not isinstance(at, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", at):
                raise ProviderError("请设置有效的每日运行时间")
            minutes = merged.get("interval_minutes", 60)
            if type(minutes) is not int or not 1 <= minutes <= 525600:
                raise ProviderError("间隔须为 1 至 525600 的整数分钟")
            custom = merged.get("prompt")
            if custom is not None:
                _prompt(custom)
            now = self._clock()
            task = dict(id=key, name=_name(merged.get("name") or model, "任务名"),
                        provider_id=config.id, model=model, schedule=schedule,
                        run_at=at, interval_minutes=minutes, enabled=enabled, prompt=custom,
                        created_at=old.get("created_at", now.isoformat()), status="idle", last_run_at=None,
                        last_error="", filename=None, prompt_file=None)
            if all(old.get(k) == task[k] for k in ("provider_id", "model", "prompt")):
                for k in ("status", "last_run_at", "last_error", "filename", "prompt_file",
                          "elapsed_seconds", "received_chars"):
                    task[k] = old.get(k)
            task["next_run_at"] = _next(task, now)
            return self._update(key, task)

    def remove_provider(self, provider_id):
        with self._lock:
            if any(t["provider_id"] == provider_id for t in self._tasks.values()):
                raise ProviderError("请先删除或转移此供应商关联的任务")
            self.providers.remove(provider_id)

    def remove_task(self, key):
        with self._lock:
            self._get(key)
            if key in self._active:
                raise ProviderError("请先取消当前运行再删除任务")
            self._update(key, None)

    def run_task(self, key, *, automatic=False):
        with self._lock:
            task = self._get(key)
            if self._closed.is_set() or key in self._active:
                raise ProviderError("当前任务已在运行或服务正在停止")
            if not task["enabled"]:
                raise ProviderError("任务已停用")
            config = self.providers.get(task["provider_id"])
            if not config.enabled or task["model"] not in config.models:
                raise ProviderError("供应商已停用或模型不在列表中")
            prompt = task["prompt"] or self.problems.read()
            path = self.runs.snapshot(config.id, task["model"], prompt)
            now = self._clock()
            task = dict(task, status="queued", last_run_at=now.isoformat(), last_error="", filename=None,
                        prompt_file="prompts/" + path.name + ".txt", elapsed_seconds=0, received_chars=0)
            if automatic:
                task["next_run_at"] = _next(task, now)
            result = self._update(key, task)
            token = self._active[key] = object()
            self._started[key] = time.monotonic()
            self._received[key] = 0
            self._jobs.put((key, token, path, prompt, config))
            return result

    def cancel(self, key):
        with self._lock:
            task = self._get(key)
            if key not in self._active:
                return False
            self._update(key, dict(task, status="cancelled", last_error="已取消本次运行"))
            self._active.pop(key)
            self._finish_progress(key)
            return True

    def _finish_progress(self, key):
        """Persist final runtime and output size before forgetting live progress."""
        started = self._started.pop(key, None)
        received = self._received.pop(key, 0)
        task = self._get(key)
        self._update(key, dict(task,
                               elapsed_seconds=round(max(0, time.monotonic() - started)) if started else task.get("elapsed_seconds", 0),
                               received_chars=received))

    def _report_progress(self, key, token, received):
        with self._lock:
            if self._active.get(key) is token:
                self._received[key] = received

    def _worker(self):
        while not self._closed.is_set():
            job = self._jobs.get()
            if job is None:
                return
            key, token, path, prompt, config = job
            try:
                with self._lock:
                    if self._active.get(key) is not token:
                        continue
                    if path.parent.parent.name != self.runs.today().isoformat():
                        raise ProviderError("队列已跨过本机午夜，昨日测试未发送。")
                    task = self._update(key, dict(self._get(key), status="running"))
                    if self.providers.get(task["provider_id"]) != config:
                        raise ProviderError("排队期间供应商配置已变更，请重新运行")
                text = request_model(config, prompt, model=task["model"],
                                     on_progress=lambda received: self._report_progress(key, token, received))
                html = ensure_metadata(extract_html(text), channel=config.name, model=task["model"])
                with self._lock:
                    if self._active.get(key) is not token:
                        continue
                    self.runs.publish(path, html)
                    self._update(key, dict(self._get(key), status="success", filename=path.name))
                    self._finish_progress(key)
                    self._active.pop(key)
            except Exception as exc:
                # 不把上游返回正文、密钥、网络故障原文写入任务历史。
                message = str(exc) if isinstance(exc, ProviderError) else "运行失败，请检查网络、模型响应与目录权限。"
                with self._lock:
                    if self._active.get(key) is token:
                        self._active.pop(key)
                        failed = dict(self._get(key), status="failed", last_error=message)
                        try:
                            self._update(key, failed)
                            self._finish_progress(key)
                        except OSError:
                            self._tasks[key] = failed

    def tick(self):
        with self._lock:
            now = self._clock()
            for key, task in list(self._tasks.items()):
                due = task.get("next_run_at")
                if (not due or not task["enabled"] or task["schedule"] == "manual"
                        or datetime.fromisoformat(due) > now):
                    continue
                if key in self._active:
                    self._update(key, dict(task, next_run_at=_next(task, now)))
                    continue
                try:
                    self.run_task(key, automatic=True)
                except ProviderError as exc:
                    self._update(key, dict(task, status="failed", last_error=str(exc),
                                           next_run_at=_next(task, now)))

    def _schedule(self):
        cleaned = self._clock()
        while not self._closed.wait(2):
            try:
                now = self._clock()
                if now.date() != cleaned.date() or now - cleaned >= timedelta(minutes=10):
                    self.runs.cleanup()
                    cleaned = now
                self.tick()
            except (OSError, ValueError):
                continue

    def close(self, wait=False):
        with self._lock:
            self._closed.set()
            self._active.clear()
            for _ in self._threads:
                self._jobs.put(None)
        if wait:
            for worker in self._threads:
                worker.join(timeout=2)
