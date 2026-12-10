"""Replace the active connection of one independent API client atomically."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import tomlkit

from .agents import PreparedImport, PreparedRestore, _frozen_states
from .config import (CODEX_FILES, MAGPIE_CODEX_FILES, LOGIN_SETTINGS, LOGIN_STATE_FILE,
                     MAGPIE_PROVIDER, MAX_LOCAL_BYTES, MODEL_SETTINGS, PROVIDER, PROVIDER_SETTINGS,
                     _backup_states, _codex_document, _commit, _snapshot, codex_files,
                     connection_source, credential_auth, needs_codex_recovery, render_config, validate_connection)
from .crypto import ConfigError, decode_document
from .model_support import plan_import, plan_summary

FILES = tuple(dict.fromkeys((*CODEX_FILES, *MAGPIE_CODEX_FILES)))
_PROVIDERS = {"cliproxyapi": PROVIDER, "magpie": MAGPIE_PROVIDER}


def _clean_document(raw):
    document, _ = _codex_document(raw)
    providers = document.get("model_providers", {})
    for provider in _PROVIDERS.values():
        providers.pop(provider, None)
    for key in ("openai_base_url", "model_catalog_url", "forced_login_method", "forced_chatgpt_workspace_id"):
        document.pop(key, None)
    return document


def _render(before, payload, directory):
    original = before.get("config.toml")
    document = _clean_document(original["data"] if original else None)
    config = render_config(tomlkit.dumps(document).encode("utf-8"), payload, directory)
    own = codex_files(connection_source(payload))
    content = {"config.toml": config, own[1]: payload["api_key"].encode("utf-8"),
               own[2]: (json.dumps(payload["catalog"], ensure_ascii=False, indent=2) + "\n").encode("utf-8")}
    if any(len(raw) > MAX_LOCAL_BYTES for raw in content.values()):
        raise ConfigError("生成的 API 配置文件过大。")
    return {name: (before[name] if before.get(name) and before[name]["data"] == content[name]
                  else {"data": content[name], "mode": 0o600}) if name in content else None for name in FILES}


def prepare_import(directory, payload):
    directory = Path(directory).expanduser().absolute()
    plan = plan_import("codex", payload, "responses")
    if plan.payload is None:
        return PreparedImport("codex-api", directory, plan, _frozen_states({}), _frozen_states({}), files=FILES)
    before = _snapshot(directory, FILES)
    desired = _render(before, plan.payload, directory)
    original = before["config.toml"]
    return PreparedImport("codex-api", directory, plan, _frozen_states(before), _frozen_states(desired),
                          needs_codex_recovery(original["data"] if original else None), FILES)


def commit_import(prepared, password=None, *, backup=True, backup_path=None):
    if not isinstance(prepared, PreparedImport) or prepared.agent != "codex-api" or prepared.files != FILES:
        raise ConfigError("API 导入准备结果无效，请重新准备。")
    if prepared.plan.payload is None:
        raise ConfigError("没有可导入的模型，未修改任何配置。\n" + plan_summary(prepared.plan))
    return _commit(prepared.directory, prepared.before, prepared.desired, password, FILES, "codex-api",
                   backup=backup, backup_path=backup_path, source=connection_source(prepared.plan.payload),
                   protected_files=("auth.json",))


def preview(directory, payload):
    prepared = prepare_import(directory, payload)
    summary = plan_summary(prepared.plan)
    if prepared.plan.payload is None:
        return "没有可导入的模型，不会修改任何配置。\n" + summary
    masked = replace(prepared.plan, payload=dict(prepared.plan.payload, api_key="<密钥已隐藏>"))
    rendered = _render({}, masked.payload, prepared.directory)
    parts = [str(prepared.directory / name) + "\n" + row["data"].decode("utf-8")
             for name, row in rendered.items() if row is not None]
    return (summary + "\n覆盖当前 API 来源、模型和密钥，只保留本次导入；对话与项目保留。"
            "\n仅预览，未进行联网调用测试。\n\n" + "\n\n".join(parts))


def _payload_from_states(states, directory, *, strict=False):
    try:
        raw = states.get("config.toml")
        document = tomlkit.parse(raw["data"].decode("utf-8")) if raw else {}
        source = next((source for source, provider in _PROVIDERS.items()
                       if document.get("model_provider") == provider), None)
        if source is None:
            return None
        files = codex_files(source)
        key, catalog = states.get(files[1]), states.get(files[2])
        if not key or not catalog:
            raise ConfigError("备份缺少完整的模型来源密钥或目录，请选择完整备份或重新导入。")
        provider = document["model_providers"][_PROVIDERS[source]]
        if strict and (document.get('model_catalog_json') != str(directory / files[2])
                       or provider.get('auth') != credential_auth(directory, source=source)
                       or provider.get('wire_api') != 'responses'):
            raise ConfigError("所选 API 客户端的模型目录或调用凭据指向有误，请重新导入。")
        payload = {"kind": "connection", "version": 1, "source": source,
                   "base_url": provider["base_url"], "api_key": key["data"].decode("utf-8"),
                   "model": document["model"], "catalog": json.loads(catalog["data"]),
                   "model_settings": {key: document[key] for key in MODEL_SETTINGS if key in document},
                   "provider_settings": {key: provider[key] for key in PROVIDER_SETTINGS if key in provider}}
        return validate_connection(payload)
    except ConfigError:
        raise
    except (ValueError, TypeError, KeyError, UnicodeError, tomlkit.exceptions.ParseError, RecursionError):
        raise ConfigError("API 客户端的模型配置不完整，请重新导入。") from None


def _empty_route(before):
    original = before.get("config.toml")
    if not original:
        return {name: None for name in FILES}
    document = _clean_document(original["data"])
    for key in LOGIN_SETTINGS:
        document.pop(key, None)
    nested = document.get("models", {}).get("new_thread", {})
    if isinstance(nested, dict):
        nested.pop("model", None)
        nested.pop("reasoning_effort", None)
    return {name: {"data": tomlkit.dumps(document).encode("utf-8"), "mode": original["mode"]}
            if name == "config.toml" else None for name in FILES}


def prepare_restore(directory, content, password=None):
    directory = Path(directory).expanduser().absolute()
    backup = decode_document(content, password)
    if backup.pop("directory", None) != str(directory) or backup.pop("agent", "codex") not in ("codex-api", "codex"):
        raise ConfigError("该备份不属于当前 API 客户端。")
    source = backup.pop("source", "cliproxyapi")
    if source not in _PROVIDERS:
        raise ConfigError("备份的模型来源不受支持。")
    names = set(backup.get("files", {}))
    files = next((value for value in (FILES, CODEX_FILES, MAGPIE_CODEX_FILES, CODEX_FILES[:3])
                  if names == set(value)), None)
    if files is None:
        raise ConfigError("不是本工具生成的 API 恢复备份。")
    saved = _backup_states(backup, files)
    before = _snapshot(directory, FILES)
    payload = _payload_from_states(saved, directory)
    if payload is None:
        desired = _empty_route(before)
    else:
        plan = plan_import("codex", payload, "responses")
        if plan.payload is None:
            raise ConfigError("备份没有当前客户端可用的对话模型，请重新导入。")
        desired = _render(before, plan.payload, directory)
        source = connection_source(plan.payload)
    return PreparedRestore("codex-api", directory, _frozen_states(before), _frozen_states(desired), FILES, source)


def commit_restore(prepared, password=None, *, backup_path=None):
    if not isinstance(prepared, PreparedRestore) or prepared.agent != "codex-api" or prepared.files != FILES:
        raise ConfigError("API 恢复准备结果无效，请重新准备。")
    return _commit(prepared.directory, prepared.before, prepared.desired, password, FILES, "codex-api",
                   backup_path=backup_path, source=prepared.source, protected_files=("auth.json",))


def validate(directory):
    directory = Path(directory).expanduser().absolute()
    payload = _payload_from_states(_snapshot(directory, FILES), directory, strict=True)
    if payload is None:
        raise ConfigError("请先向所选 API 客户端导入模型。")
    return payload


def validate_login(directory, mode):
    payload = validate(directory)
    if mode != connection_source(payload):
        raise ConfigError("API 客户端只保留最近导入的来源，切换来源请重新导入。")


def switch_login(directory, mode, password=None, *, backup=True, backup_path=None):
    validate_login(directory, mode)
    return None


def protected_files(directory):
    return {Path(directory) / name for name in (*FILES, "auth.json")}
