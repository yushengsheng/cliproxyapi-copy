"""Read an authenticated browser's management response, never a client's credentials."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import ipaddress
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request

import truststore

from .config import MAX_LOCAL_BYTES, effective_model_settings, validate_connection
from .claude_models import MODEL_ID_FIELD, catalog_mapping, resolve_model
from .crypto import ConfigError
from .model_support import DISCOVERY_FIELDS, codex_capability_error


@dataclass(frozen=True)
class Gateway:
    base_url: str
    keys: tuple[str, ...] = field(repr=False)
    models: tuple[dict, ...] = ()
    source: str = "cliproxyapi"


def management_url(value: str) -> tuple[str, str]:
    try:
        value = value.strip()
        parsed = urllib.parse.urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.port == 0
                or parsed.username or parsed.password or parsed.query
                or any(ord(c) < 33 for c in value)):
            raise ValueError()
        path = parsed.path.rstrip("/")
        if path.endswith("/management.html"):
            path = path[:-len("/management.html")]
        elif path:
            raise ValueError()
        root = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
        return root + "/management.html#/config", root + "/v1"
    except ValueError:
        raise ConfigError("请输入完整的 HTTPS 后台地址，例如 https://服务器:端口/management.html#/。") from None


def read_browser(url: str, browser: str) -> Gateway:
    page, base_url = management_url(url)
    from .browser import BROWSERS, read_builtin, read_native
    if browser not in BROWSERS:
        raise ConfigError("请选择内置登录窗口、Brave 或 Chrome。")
    parsed = urllib.parse.urlsplit(base_url)
    origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    config = read_builtin(page, origin) if browser == BROWSERS[0] else read_native(page, browser, origin)
    keys = config.get("keys")
    if (not isinstance(keys, list) or not keys or len(keys) > 256
            or any(not isinstance(k, str) or not k or len(k) > 8192
                   or any(ord(c) < 33 for c in k) for k in keys)):
        raise ConfigError("后台未配置有效的客户端 API 密钥。请在后台添加后再获取。")
    keys = tuple(dict.fromkeys(keys))
    return Gateway(base_url, keys, fetch_models(base_url, keys[0]))


def magpie_url(value: str) -> str:
    from .magpie import management_page
    return management_page(value)


def read_magpie(url: str, browser: str, *, base_url="", api_key="") -> Gateway:
    from .magpie import read_gateway
    return read_gateway(url, browser, base_url=base_url, api_key=api_key)


def open_magpie_login(url: str) -> None:
    from .magpie import open_login
    open_login(url)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_error_hint(error: urllib.error.HTTPError) -> str:
    hints = {401: "客户端密钥无效", 403: "没有访问权限", 404: "接口或所选模型不存在",
             429: "服务端拒绝请求，可能涉及额度、限速或请求内容，需检查服务端诊断",
             503: "上游授权不可用，可能处于冷却或登录已失效"}
    hint = hints.get(error.code, "服务调用失败")
    detail = {}
    try:
        content = error.read(16385) if error.fp is not None else b""
        document = json.loads(content) if len(content) <= 16384 else {}
        if isinstance(document, dict):
            value = document.get("error", document)
            if isinstance(value, dict):
                detail = value
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        pass
    codes = [detail.get(field) for field in ("status", "code", "type")]
    if error.code == 429 and "RESOURCE_EXHAUSTED" in codes:
        hint = "上游返回 RESOURCE_EXHAUSTED，可能涉及额度、限速或请求内容，需检查服务端诊断"
    elif error.code in (429, 503) and "auth_unavailable" in codes:
        hint = "上游授权暂不可用，需检查服务端凭据状态"

    # Only bounded numeric delays are displayable; messages and other headers
    # can contain credentials, account names or upstream addresses.
    delays = [(error.headers or {}).get("Retry-After"), detail.get("retry_after_seconds"), detail.get("retry_after")]
    for value in delays:
        if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 5:
            value = int(value)
        if type(value) is int and 0 <= value <= 86400:
            hint += f"；服务端建议 {value} 秒后重试"
            break
    return hint


def _request(base_url: str, key: str, path: str, body: dict | None = None, *, allow_not_found=False,
             anthropic=False, allow_loopback=False) -> dict:
    # Validate origin and headers before constructing an authenticated request.
    base_url = base_url.rstrip("/")
    if not base_url.endswith("/v1"):
        raise ConfigError("接口地址必须以 /v1 结尾。")
    # Connection validation is shared by saved nodes and both live sources.
    from .config import _url
    _url(base_url, allow_loopback=allow_loopback)
    if not key or len(key) > 8192 or any(ord(c) < 33 for c in key):
        raise ConfigError("客户端 API 密钥无效。")
    headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    # Native discovery and Codex capabilities must keep their original IDs.
    # Only the separate Anthropic catalog requests the server's desktop aliases.
    if anthropic or path == "/messages":
        headers["anthropic-version"] = "2023-06-01"
    request = urllib.request.Request(base_url + path,
        data=None if body is None else json.dumps(body).encode("utf-8"), headers=headers)
    handlers = [_NoRedirect(), urllib.request.HTTPSHandler(context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT))]
    host = urllib.parse.urlsplit(base_url).hostname
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if loopback:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=45) as response:
            content = response.read(MAX_LOCAL_BYTES + 1)
        if len(content) > MAX_LOCAL_BYTES:
            raise ValueError()
        result = json.loads(content)
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except urllib.error.HTTPError as error:
        try:
            if allow_not_found and error.code == 404:
                return {}
            raise ConfigError(f"HTTP {error.code}：{_http_error_hint(error)}。后台模型目录不代表实际调用一定可用。") from None
        finally:
            error.close()
    except (OSError, ValueError, TypeError, RecursionError):
        raise ConfigError("连接失败：请检查网络、系统信任的 HTTPS 证书及后台地址。") from None


def fetch_models(base_url: str, key: str, *, source="cliproxyapi") -> tuple[dict, ...]:
    if source == "magpie":
        from .magpie import fetch_catalog
        return fetch_catalog(base_url, key)
    if source != "cliproxyapi":
        raise ConfigError("不支持的模型来源。")
    rows = _request(base_url, key, "/models").get("data")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2048:
        raise ConfigError("服务器没有返回有效的模型列表。")
    models = {}
    for row in rows:
        name = row.get("id") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name or len(name) > 1024 or any(ord(c) < 32 for c in name):
            raise ConfigError("服务器模型列表包含无效名称。")
        owner = row.get("owned_by", "unknown")
        models[name] = {"id": name, "owned_by": owner if isinstance(owner, str) else "unknown"}
        models[name].update({field: deepcopy(row[field]) for field in DISCOVERY_FIELDS if field in row})
    # CLIProxyAPI exposes native Codex capabilities only with client_version.
    # This schema supports extended reasoning levels; no local client data is read.
    catalog = _request(base_url, key, "/models?client_version=0.153.0", allow_not_found=True).get("models", [])
    if not isinstance(catalog, list) or len(catalog) > 2048:
        raise ConfigError("后台模型能力目录格式不正确。")
    seen = set()
    for row in catalog:
        name = row.get("slug") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name or name in seen:
            raise ConfigError("后台模型能力目录包含无效或重复的模型。")
        seen.add(name)
        if name in models:
            models[name]["codex"] = deepcopy(row)
    try:
        aliases = _request(base_url, key, "/models", anthropic=True, allow_not_found=True).get("data", [])
        mapping = catalog_mapping(models, aliases)
    except (ConfigError, ValueError, TypeError):
        # Desktop compatibility is optional. Other clients keep the native
        # catalog; desktop import explains missing routes for individual rows.
        mapping = {}
    for name, alias in mapping.items():
        models[name][MODEL_ID_FIELD] = alias
    return tuple(models[key] for key in sorted(models))


def make_connection(base_url: str, key: str, models: list[dict], default: str, *, require_capabilities=True,
                    source="cliproxyapi") -> dict:
    if source not in {"cliproxyapi", "magpie"}:
        raise ConfigError("不支持的模型来源。")
    catalog = []
    for row in models:
        native = row.get("codex")
        if not isinstance(native, dict) or native.get("slug") != row.get("id"):
            native = {"slug": row.get("id")}
        error = codex_capability_error(native)
        if require_capabilities and error:
            raise ConfigError(error)
        native = deepcopy(native)
        native.update({field: deepcopy(row[field]) for field in DISCOVERY_FIELDS if field in row and field not in native})
        catalog.append(native)
    payload = {"kind": "connection", "version": 1, "base_url": base_url,
        "api_key": key, "model": default, "catalog": {"models": catalog}, "model_settings": {},
        "provider_settings": {"supports_websockets": False}}
    if source == "magpie":
        payload["source"] = source
    payload = validate_connection(payload)
    payload["model_settings"] = effective_model_settings(payload)
    return payload


def test_model(payload: dict, protocol: str, *, agent: str | None = None) -> str:
    validate_connection(payload)
    model = payload["model"]
    request_model = model
    if agent == "claude":
        row = next(row for row in payload["catalog"]["models"] if row["slug"] == model)
        request_model = resolve_model(row)
        if not request_model:
            raise ConfigError("所选模型缺少 Claude 桌面兼容路由，请重新获取模型后再试。")
    if protocol == "messages":
        path, body = "/messages", {"model": request_model, "max_tokens": 32,
            "messages": [{"role": "user", "content": "Reply only OK."}]}
    elif protocol == "chat":
        path, body = "/chat/completions", {"model": model, "max_tokens": 32,
            "messages": [{"role": "user", "content": "Reply only OK."}]}
    elif protocol == "responses":
        path, body = "/responses", {"model": model, "max_output_tokens": 2048, "input": "Reply only OK."}
        effort = effective_model_settings(payload).get("model_reasoning_effort")
        if effort:
            body["reasoning"] = {"effort": effort}
    else:
        raise ConfigError("不支持的接口协议。")
    request_options = {"allow_loopback": True} if payload.get("source") == "magpie" else {}
    result = _request(payload["base_url"], payload["api_key"], path, body, **request_options)
    if protocol == "responses":
        output = result.get("output")
        valid = result.get("status") == "completed" and isinstance(output, list) and any(
            isinstance(item, dict) and item.get("type") == "message"
            and isinstance(item.get("content"), list) and any(
                isinstance(part, dict) and part.get("type") == "output_text"
                and isinstance(part.get("text"), str) and part["text"].strip()
                for part in item["content"]) for item in output)
    elif protocol == "messages":
        content = result.get("content")
        valid = (result.get("type") == "message" and result.get("stop_reason") in ("end_turn", "stop_sequence")
                 and isinstance(content, list) and any(isinstance(part, dict) and part.get("type") == "text"
                     and isinstance(part.get("text"), str) and part["text"].strip() for part in content))
    else:
        choices = result.get("choices")
        valid = isinstance(choices, list) and any(
            isinstance(choice, dict) and choice.get("finish_reason") == "stop"
            and isinstance(choice.get("message"), dict)
            and isinstance(choice["message"].get("content"), str)
            and choice["message"]["content"].strip() for choice in choices)
    if not valid:
        raise ConfigError("服务器返回了未完成或无效的模型响应，尚不能确认该模型可用。")
    return f"{model} · {protocol} 接口调用成功"
