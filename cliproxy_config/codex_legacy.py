"""Persistent imports for the verified, existing Codex API desktop entry."""
from __future__ import annotations

import ast
import base64
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import time
from types import SimpleNamespace
import urllib.parse

import tomlkit

from .codex_legacy_hook import SOURCE, implementation
from .config import (LOGIN_STATE_FILE, MAX_LOCAL_BYTES, MODEL_SETTINGS, PROVIDER, MAGPIE_PROVIDER, _backup_states, _commit, _same_states,
                     _snapshot, codex_files, render_config, safe_path)
from .config import read_bytes
from .crypto import ConfigError, decode_document
from .launchd_service import ServiceIdentityError, check_definition, owned_job, service_identity
from .model_support import plan_import, plan_summary

OWNER = "cliproxyapi-config.legacy-overlay"
OVERLAY = "cliproxyapi-import-overlay.json"
STATE = "cliproxyapi-import-sources.json"
HOOK = "cliproxyapi_legacy_hook.py"
COMPAT = "cliproxyapi-legacy-compat.json"
SERVICE = "local.codex.api"
ORIGINAL_HASHES = {
    "runtime.py": "3e7c593428fd2ecf0da5104b285afdbfb191488ab41ea4fbbef037abdef40d2c",
    "profile_sync.py": "15d2bb415d8d3d18b52621b03f68698f16ad638d639b9fd4c3249b8b5999c3c1",
}
COMPAT_FILES = ("runtime.py", "profile_sync.py", HOOK, COMPAT)
_PREVIOUS_FILES = ("config.toml", "models.json", OVERLAY, STATE,
                   codex_files("cliproxyapi")[1], codex_files("magpie")[1])
FILES = (*_PREVIOUS_FILES, codex_files("cliproxyapi")[2], codex_files("magpie")[2], LOGIN_STATE_FILE)
_READ_LOCK_TIMEOUT = 3.0
_WRITE_LOCK_TIMEOUT = 2.0


@lru_cache(maxsize=1)
def _hook():
    return implementation()


def _json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, repr=False)
class Layout:
    launcher: Path
    directory: Path
    support: Path
    identity: str
    info_hash: str


@dataclass(frozen=True, repr=False)
class Prepared:
    layout: Layout
    before: dict = field(repr=False)
    desired: dict = field(repr=False)
    compatibility: dict = field(repr=False)
    plan: object = None
    recovered: bool = False
    source: str = "cliproxyapi"

    @property
    def directory(self):
        return self.layout.directory


def _layout(launcher, profile):
    launcher, profile = Path(launcher).expanduser().absolute(), Path(profile).expanduser().absolute()
    safe_path(profile)
    info_path = launcher / "Contents/Info.plist"
    safe_path(info_path)
    if info_path.stat().st_size > 65536:
        raise ValueError
    raw = info_path.read_bytes()
    info = plistlib.loads(raw)
    if info.get("CFBundleIdentifier") != "local.codex.api-launcher" or info.get("CFBundleExecutable") != "CodexAPI":
        raise ValueError
    support = Path(info["CodexAPISupport"])
    safe_path(support)
    if not support.is_absolute() or profile != support / "profile" or not (launcher / "Contents/MacOS/CodexAPI").is_file():
        raise ValueError
    identity = _digest((str(launcher.resolve()) + "\0" + str(profile)).encode("utf-8"))
    return Layout(launcher, profile, support, identity, _digest(raw))


_SYNC_LOOP = '''def sync_loop():
    def load_catalog():
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(provider['base_url'] + '/models', timeout=90) as result:
            listing = json.loads(result.read(4 * 1024 * 1024))
        with opener.open(provider['base_url'] + '/codex/models', timeout=90) as result:
            native = json.loads(result.read(4 * 1024 * 1024))
        return build_catalog(shared.base_home, listing.get('data', []), native)
    _legacy.run(shared, status, stop, load_catalog)
'''


def _patched(originals, *, previous=False):
    runtime = ast.parse(originals["runtime.py"])
    main = next(n for n in runtime.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    replacement = ast.parse(_SYNC_LOOP).body[0]
    found_shared = found_loop = False
    body = []
    for node in main.body:
        body.append(node)
        if isinstance(node, ast.Assign) and any(isinstance(n, ast.Name) and n.id == "shared" for n in node.targets):
            body.append(ast.parse("_legacy = _LegacyOverlay(SUPPORT, profile, provider)").body[0])
            found_shared = True
        if isinstance(node, ast.FunctionDef) and node.name == "sync_loop":
            body[-1] = replacement
            found_loop = True
    if not found_shared or not found_loop:
        raise ValueError
    main.body = body
    runtime.body.insert(0, ast.ImportFrom(module="cliproxyapi_legacy_hook", names=[ast.alias(name="Overlay", asname="_LegacyOverlay")], level=0))
    sync = ast.parse(originals["profile_sync.py"])
    isolated = next(n for n in sync.body if isinstance(n, ast.FunctionDef) and n.name == "_isolated")
    isolated.body = ast.parse("return _import_private(path)" if previous else
                             'return bool(path and path[0] == "projects") or _import_private(path)').body
    if not previous:
        projection = next((node for node in ast.walk(sync) if isinstance(node, ast.FunctionDef)
                           and node.name == "_private_projection"), None)
        if projection is not None:
            projection.body.insert(0, ast.parse('if initial:\n    document.pop("projects", None)').body[0])
    replace = next((n for n in sync.body if isinstance(n, ast.FunctionDef) and n.name == "_replace_common"), None)
    if replace is not None:
        guard = ast.parse('''if isinstance(current, Mapping) and _has_isolated_child(current, path) and not isinstance(value, Mapping):
    for child in list(current):
        _replace_common(current, child, _MISSING, path + (str(child),))
    return
''').body[0]
        index = next(i for i, n in enumerate(replace.body) if isinstance(n, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "replacement" for t in n.targets))
        replace.body.insert(index, guard)
    sync.body.insert(0, ast.ImportFrom(module="cliproxyapi_legacy_hook", names=[ast.alias(name="private", asname="_import_private")], level=0))
    if not previous:
        from .codex_api_runtime import augment_legacy_sync
        augment_legacy_sync(sync)
    # Future imports must remain first after a possible module docstring.
    for tree in (runtime, sync):
        futures = [n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "__future__"]
        tree.body = futures + [n for n in tree.body if n not in futures]
        ast.fix_missing_locations(tree)
    return {"runtime.py": (ast.unparse(runtime) + "\n").encode("utf-8"),
            "profile_sync.py": (ast.unparse(sync) + "\n").encode("utf-8"), HOOK: SOURCE.encode("utf-8")}


def _compatibility(layout):
    before = _snapshot(layout.support, COMPAT_FILES)
    original = {name: before[name]["data"] for name in ORIGINAL_HASHES if before[name] is not None}
    if len(original) != 2:
        raise ValueError
    if all(_digest(original[name]) == expected for name, expected in ORIGINAL_HASHES.items()):
        if before[COMPAT] is not None or before[HOOK] is not None:
            raise ValueError
        patched = _patched(original)
        marker = {"owner": OWNER, "version": 1, "identity": layout.identity,
            "originals": {name: {"data": base64.b64encode(raw).decode("ascii"),
                "mode": before[name]["mode"], "sha256": _digest(raw)} for name, raw in original.items()},
            "patched": {name: _digest(raw) for name, raw in patched.items()}}
        desired = dict(before)
        desired.update({name: {"data": raw, "mode": before[name]["mode"] if before[name] else 0o600}
                        for name, raw in patched.items()})
        desired[COMPAT] = {"data": _json(marker), "mode": 0o600}
        return {"installed": False, "before": before, "desired": desired}
    marker = json.loads(before[COMPAT]["data"]) if before[COMPAT] else {}
    if marker.get("owner") != OWNER or marker.get("version") != 1 or marker.get("identity") != layout.identity:
        raise ValueError
    saved = marker.get("originals", {})
    if set(saved) != set(ORIGINAL_HASHES):
        raise ValueError
    original = {}
    for name, expected in ORIGINAL_HASHES.items():
        row = saved[name]
        raw = base64.b64decode(row["data"], validate=True)
        if _digest(raw) != expected or row.get("sha256") != expected or type(row.get("mode")) is not int or row["mode"] & ~0o777:
            raise ValueError
        original[name] = raw
    patched = _patched(original)
    if marker.get("patched") != {name: _digest(raw) for name, raw in patched.items()}:
        previous = _patched(original, previous=True)
        if (marker.get("patched") != {name: _digest(raw) for name, raw in previous.items()}
                or any(before[name] is None or before[name]["data"] != raw for name, raw in previous.items())):
            raise ValueError
        marker["patched"] = {name: _digest(raw) for name, raw in patched.items()}
        desired = dict(before)
        desired.update({name: _row(raw, before[name]) for name, raw in patched.items()})
        desired[COMPAT] = _row(_json(marker), before[COMPAT])
        return {"installed": False, "before": before, "desired": desired}
    if any(before[name] is None or before[name]["data"] != raw for name, raw in patched.items()):
        raise ValueError
    return {"installed": True, "before": before, "desired": before}


def supported(launcher, profile):
    try:
        if os.name == "nt" or launcher is None or profile is None or Path(launcher).suffix.lower() != ".app":
            return False
        _compatibility(_layout(launcher, profile))
        return True
    except Exception:
        return False


def _bound(client):
    try:
        layout = _layout(client.launcher, client.directory)
        compat = _compatibility(layout)
        return layout, compat
    except Exception:
        raise ConfigError("原 Codex API 入口或后台版本无法安全识别，未修改已有文件。") from None


def _state(before):
    raw = before[STATE]
    if raw is None:
        return {"owner": OWNER, "version": 1, "active": None, "sources": {}}
    try:
        value = json.loads(raw["data"])
    except (ValueError, TypeError):
        raise ConfigError("原 API 客户端的来源记录无法识别。") from None
    if (not isinstance(value, dict) or set(value) - {"owner", "version", "active", "sources", "fallback"}
            or value.get("owner") != OWNER or type(value.get("version")) is not int or value["version"] != 1
            or value.get("active") not in (None, "magpie", "cliproxyapi")
            or not isinstance(value.get("sources"), dict) or set(value["sources"]) - {"magpie", "cliproxyapi"}):
        raise ConfigError("原 API 客户端的来源记录无法识别。")
    return value


def _overlay(payload, directory, original):
    config = tomlkit.parse(render_config(original, payload, directory, "darwin").decode("utf-8"))
    for key in ("openai_base_url", "model_catalog_url", "profile", "forced_login_method", "forced_chatgpt_workspace_id"):
        config.pop(key, None)
    source = payload.get("source", "cliproxyapi")
    provider_id = MAGPIE_PROVIDER if source == "magpie" else PROVIDER
    definition = config["model_providers"][provider_id].unwrap()
    config["model_provider"] = "magpie"
    config["model_catalog_json"] = str(directory / "models.json")
    config["model_providers"]["magpie"] = deepcopy(definition)
    for owned in (PROVIDER, MAGPIE_PROVIDER):
        config["model_providers"].pop(owned, None)
    overlay = {"owner": OWNER, "version": 1, "source": source, "provider_definition": definition,
               "catalog": deepcopy(payload["catalog"]), "model": payload["model"],
               "model_settings": deepcopy(payload["model_settings"])}
    _hook()["validate_overlay"](overlay, directory)
    return overlay, tomlkit.dumps(config).encode("utf-8")


def _remember_current(state, before, directory):
    if before[OVERLAY] is None or before["config.toml"] is None:
        return
    previous = _hook()["validate_overlay"](json.loads(before[OVERLAY]["data"]), directory)
    config = tomlkit.parse(before["config.toml"]["data"].decode("utf-8"))
    names = {row["slug"] for row in previous["catalog"]["models"]}
    nested = config.get("models", {}).get("new_thread", {})
    selected = nested.get("model") if isinstance(nested, dict) else None
    selected = selected if selected in names else config.get("model")
    if selected in names:
        previous["model"] = selected
        previous["model_settings"] = {key: config[key].unwrap() if hasattr(config[key], "unwrap") else config[key]
                                      for key in MODEL_SETTINGS if key in config}
        row = next(row for row in previous["catalog"]["models"] if row["slug"] == selected)
        supported = {item.get("effort") for item in row.get("supported_reasoning_levels", []) if isinstance(item, dict)}
        supported = supported or {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
        if isinstance(nested, dict) and nested.get("reasoning_effort") in supported:
            previous["model_settings"]["model_reasoning_effort"] = nested["reasoning_effort"]
        elif previous["model_settings"].get("model_reasoning_effort") not in supported:
            previous["model_settings"].pop("model_reasoning_effort", None)
    _hook()["validate_overlay"](previous, directory)
    state["sources"][previous["source"]] = previous


def _row(raw, old=None):
    return old if old and old["data"] == raw else {"data": raw, "mode": 0o600}


def _checked(prepared):
    if any(row is not None and len(row["data"]) > MAX_LOCAL_BYTES for row in prepared.desired.values()):
        raise ConfigError("来源目录或备份状态超过大小限制，未写入任何配置；请减少所选模型后重试。")
    return prepared


@contextmanager
def _profile_lock(directory, *, timeout=_READ_LOCK_TIMEOUT):
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(_hook()["profile_lock"](directory, blocking=False))
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ConfigError("原 API 后台正在更新目录，请稍后重新准备导入。") from None
                time.sleep(min(.01, remaining))
        yield


def _profile_snapshot(directory):
    with _profile_lock(directory):
        return _snapshot(directory, FILES)


def prepare_import(client, payload):
    layout, compat = _bound(client)
    plan = plan_import("codex", payload, "responses")
    before = _profile_snapshot(layout.directory)
    if plan.payload is None:
        return Prepared(layout, before, before, compat, plan)
    value = plan.payload
    try:
        _validate_states(before, layout.directory)
        overlay, config = _overlay(value, layout.directory, before["config.toml"]["data"] if before["config.toml"] else None)
        state = {"owner": OWNER, "version": 1, "active": overlay["source"], "sources": {overlay["source"]: overlay}}
        desired = {name: None for name in FILES}
        data = {"config.toml": config, "models.json": _json(overlay["catalog"]),
                OVERLAY: _json(overlay), STATE: _json(state), codex_files(overlay["source"])[1]: value["api_key"].encode("utf-8")}
        desired.update({name: _row(raw, before[name]) for name, raw in data.items()})
        return _checked(Prepared(layout, before, desired, compat, plan, source=overlay["source"]))
    except ConfigError:
        raise
    except Exception:
        raise ConfigError("无法准备原 API 客户端的导入，未写入配置。") from None


def _sessions_idle(profile):
    total = 0
    files = list((profile / "sessions").rglob("*.jsonl"))
    if len(files) > 2048:
        return False
    for path in files:
        if path.is_symlink():
            return False
        active = 0
        with path.open("rb") as stream:
            for raw in stream:
                total += len(raw)
                if total > 128 * 1024 * 1024 or len(raw) > 4 * 1024 * 1024:
                    return False
                item = json.loads(raw)
                event = item.get("payload", {}).get("type")
                if event == "task_started":
                    active += 1
                elif event in ("task_complete", "turn_aborted"):
                    active = max(0, active - 1)
        if active:
            return False
    return True


def _service_plist(layout):
    path = Path.home() / "Library/LaunchAgents" / (SERVICE + ".plist")
    safe_path(path)
    if path.stat().st_size > 65536:
        raise ValueError
    identity = service_identity(path, path.read_bytes(), label=SERVICE, runtime_script=layout.support / "runtime.py")
    if not Path(identity.arguments[0]).is_file():
        raise ValueError
    return path


def _service_identity(layout):
    path = _service_plist(layout)
    identity = service_identity(path, read_bytes(path, 65536), label=SERVICE,
                                runtime_script=layout.support / "runtime.py", mode=stat.S_IMODE(path.stat().st_mode))
    if not Path(identity.arguments[0]).is_file():
        raise ValueError
    return identity


def _launchctl(*arguments):
    return subprocess.run(["/bin/launchctl", *arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)


def _owned_job(target, identity):
    try:
        check_definition(identity, read_bytes(identity.path, 65536), stat.S_IMODE(identity.path.stat().st_mode))
        job = owned_job(_launchctl("print", target), identity)
        check_definition(identity, read_bytes(identity.path, 65536), stat.S_IMODE(identity.path.stat().st_mode))
        return job
    except (ServiceIdentityError, OSError, ValueError, ConfigError, subprocess.SubprocessError):
        raise ConfigError("无法验证原 API 后台归属或状态，未控制其他服务。") from None


def _stop_service(target, identity):
    if _owned_job(target, identity) is None:
        return
    if _launchctl("bootout", target).returncode != 0:
        raise ConfigError("无法安全暂停原 API 后台，未应用兼容更新。")
    deadline = time.monotonic() + 10
    while _owned_job(target, identity) is not None:
        if time.monotonic() >= deadline:
            raise ConfigError("原 API 后台尚未停止，未修改后台脚本。")
        time.sleep(.1)


def _resume_service(plist, target, identity):
    if Path(plist) != identity.path:
        raise ConfigError("无法验证原 API 后台归属或状态，未控制其他服务。")
    if (_owned_job(target, identity) is None and
            _launchctl("bootstrap", "gui/" + str(os.getuid()), str(plist)).returncode != 0):
        raise ConfigError("原 API 后台未能重新加载；已保留兼容备份。")
    if _owned_job(target, identity) is None:
        raise ConfigError("原 API 后台未能重新加载；已保留兼容备份。")
    if _launchctl("kickstart", target).returncode != 0:
        raise ConfigError("原 API 后台未能重新启动；已保留兼容备份。")
    deadline, running = time.monotonic() + 5, 0
    while time.monotonic() < deadline:
        job = _owned_job(target, identity)
        if job is not None and job.running:
            running += 1
            if running >= 2:
                return
        else:
            running = 0
        time.sleep(.2)
    raise ConfigError("原 API 后台重新启动后未保持运行；已保留兼容备份。")


@contextmanager
def _paused_service(layout):
    try:
        identity = _service_identity(layout)
        plist = identity.path
        if not _sessions_idle(layout.directory):
            raise ConfigError("原 API 客户端存在进行中的任务，暂不更新后台；请完成任务后重试。")
        target = "gui/" + str(os.getuid()) + "/" + SERVICE
        loaded = _owned_job(target, identity) is not None
    except ConfigError:
        raise
    except Exception:
        raise ConfigError("无法验证原 API 后台归属或空闲状态，未更改后台。") from None
    if not loaded:
        raise ConfigError("原 API 后台尚未加载，请先从原 Codex API 入口打开后台后再导入；未修改文件或启动其他服务。")
    state = {"loaded": True, "paused": False, "resumed": False, "plist": plist, "target": target, "identity": identity}
    try:
        state["paused"] = True
        _stop_service(target, identity)
        yield state
    finally:
        if state["paused"]:
            # Even an interrupted bootout may have succeeded. Inspect this
            # exact job before restoring it; never start a different service.
            _resume_service(plist, target, identity)
            state["resumed"] = True


def _verify_prepared(prepared):
    now = _layout(prepared.layout.launcher, prepared.directory)
    if now != prepared.layout or not _same_states(_snapshot(now.support, COMPAT_FILES), prepared.compatibility["before"]):
        raise ConfigError("API 入口或兼容脚本在预览后发生变化，请重新准备。")


def _commit_prepared(prepared, password, *, backup=True, backup_path=None):
    _verify_prepared(prepared)
    first = not prepared.compatibility["installed"]
    @contextmanager
    def unchanged_service():
        yield
    service_state = None
    installed = committed = False
    try:
        with _paused_service(prepared.layout) if first else unchanged_service() as service_state:
            _verify_prepared(prepared)
            with _profile_lock(prepared.directory, timeout=_WRITE_LOCK_TIMEOUT):
                try:
                    if first:
                        _commit(prepared.layout.support, prepared.compatibility["before"], prepared.compatibility["desired"], None,
                                COMPAT_FILES, "codex-legacy-compat", backup=False)
                        installed = True
                    result = _commit(prepared.directory, prepared.before, prepared.desired, password, FILES,
                                   "codex-legacy", backup=backup, backup_path=backup_path,
                                   source=prepared.source, protected_files=_protected(prepared.layout))
                    committed = True
                except Exception:
                    if installed:
                        _commit(prepared.layout.support, prepared.compatibility["desired"], prepared.compatibility["before"], None,
                                COMPAT_FILES, "codex-legacy-compat", backup=False)
                        installed = False
                    raise
        return result
    except Exception:
        # If reloading the newly patched service itself failed, restore only
        # exact bytes belonging to this import before retrying the original job.
        if first and service_state and service_state.get("paused") and not service_state.get("resumed"):
            try:
                _stop_service(service_state["target"], service_state["identity"])
                with _profile_lock(prepared.directory, timeout=_WRITE_LOCK_TIMEOUT):
                    if committed:
                        _commit(prepared.directory, prepared.desired, prepared.before, None, FILES, "codex-legacy", backup=False)
                    if installed:
                        _commit(prepared.layout.support, prepared.compatibility["desired"], prepared.compatibility["before"], None,
                                COMPAT_FILES, "codex-legacy-compat", backup=False)
                _resume_service(service_state["plist"], service_state["target"], service_state["identity"])
            except Exception:
                raise ConfigError("后台更新未完成，已保留可验证备份；原后台恢复尚未确认，请停止重试并检查。") from None
            raise ConfigError("后台重载失败，本次更改已撤回并恢复原后台。") from None
        raise


def commit_import(prepared, password=None, *, backup=True, backup_path=None):
    if prepared.plan is not None and prepared.plan.payload is None:
        raise ConfigError("没有可导入的模型，未修改任何配置。\n" + plan_summary(prepared.plan))
    return _commit_prepared(prepared, password, backup=backup, backup_path=backup_path)


def preview(client, payload):
    prepared = prepare_import(client, payload)
    text = plan_summary(prepared.plan)
    if prepared.plan.payload is not None:
        text += "\n原 Codex API 入口：" + "、".join(prepared.plan.accepted)
        text += "\n接口：Responses；密钥已隐藏。替换原来的来源、模型和密钥，只保留本次导入；对话与项目保留。"
    return text


def _validate_states(desired, directory):
    active = None
    if desired[OVERLAY]:
        value = _hook()["validate_overlay"](json.loads(desired[OVERLAY]["data"]), directory)
        active = value["source"]
        key = desired[codex_files(value["source"])[1]]
        if key is None:
            raise ConfigError("备份缺少导入来源的独立凭据。")
        text = key["data"].decode("utf-8")
        if not 1 <= len(text) <= 8192 or any(ord(c) < 33 or ord(c) == 127 for c in text):
            raise ConfigError("来源的独立凭据格式无效。")
        if desired["config.toml"] is None or desired["models.json"] is None:
            raise ConfigError("缺少原入口的配置或权威模型目录。")
        config = tomlkit.parse(desired["config.toml"]["data"].decode("utf-8"))
        if (config.get("model_provider") != "magpie" or config.get("model_catalog_json") != str(directory / "models.json")
                or config.get("model") not in {r["slug"] for r in value["catalog"]["models"]}
                or config.get("model_providers", {}).get("magpie") != value["provider_definition"]
                or json.loads(desired["models.json"]["data"]) != value["catalog"]):
            raise ConfigError("备份的活动线路与权威目录不一致。")
    else:
        _fallback_record(desired, directory)
    if desired[STATE]:
        state = _state(desired)
        if state.get("active") != active or active is not None and active not in state["sources"]:
            raise ConfigError("来源记录与活动线路不一致。")
        for source, value in state["sources"].items():
            if source != value.get("source"):
                raise ConfigError("来源记录与模型目录不一致。")
            _hook()["validate_overlay"](value, directory)
        if "fallback" in state:
            _fallback_states(state["fallback"], directory)
    elif active is not None:
        raise ConfigError("缺少当前来源的状态记录。")


def _apply_saved(value, raw, directory):
    config = tomlkit.parse(raw.decode("utf-8")) if raw else tomlkit.document()
    for key in MODEL_SETTINGS | {"profile", "openai_base_url", "model_catalog_url", "forced_login_method", "forced_chatgpt_workspace_id"}:
        config.pop(key, None)
    config.update(model=value["model"], model_provider="magpie", model_catalog_json=str(directory / "models.json"))
    config.update(value["model_settings"])
    config.setdefault("model_providers", tomlkit.table())["magpie"] = deepcopy(value["provider_definition"])
    for owned in (PROVIDER, MAGPIE_PROVIDER):
        config["model_providers"].pop(owned, None)
    thread = config.get("models", {}).get("new_thread", {})
    if isinstance(thread, dict) and "new_thread" in config.get("models", {}):
        thread["model"] = value["model"]
        thread.pop("reasoning_effort", None)
    return tomlkit.dumps(config).encode("utf-8")


def _fallback_config(current, reference, directory):
    if reference is None:
        raise ConfigError("备份缺少原后台线路，无法安全恢复。")
    original = tomlkit.parse(reference["data"].decode("utf-8"))
    conflicts = {"profile", "openai_base_url", "model_catalog_url", "forced_login_method", "forced_chatgpt_workspace_id"}
    if conflicts.intersection(original):
        raise ConfigError("原后台备份包含冲突的路由或登录设置，未应用恢复。")
    config = tomlkit.parse(current["data"].decode("utf-8")) if current else tomlkit.document()
    for key in MODEL_SETTINGS | {"model", "model_provider", "model_catalog_json", "profile",
            "openai_base_url", "model_catalog_url", "forced_login_method", "forced_chatgpt_workspace_id"}:
        config.pop(key, None)
        if key in original:
            config[key] = deepcopy(original[key])
    _validate_fallback_provider(original, directory)
    config["model_catalog_json"] = str(directory / "models.json")
    config.setdefault("model_providers", tomlkit.table())["magpie"] = deepcopy(original["model_providers"]["magpie"])
    for owned in (PROVIDER, MAGPIE_PROVIDER):
        config["model_providers"].pop(owned, None)
    target_thread = config.get("models", {}).get("new_thread", {})
    saved_thread = original.get("models", {}).get("new_thread", {})
    if isinstance(target_thread, dict):
        for key in ("model", "reasoning_effort"):
            target_thread.pop(key, None)
    if isinstance(saved_thread, dict) and any(key in saved_thread for key in ("model", "reasoning_effort")):
        config.setdefault("models", tomlkit.table()).setdefault("new_thread", tomlkit.table()).update(
            {key: deepcopy(saved_thread[key]) for key in ("model", "reasoning_effort") if key in saved_thread})
    # Restore exact original formatting when no unrelated setting changed.
    if config.unwrap() == original.unwrap():
        return reference["data"]
    return tomlkit.dumps(config).encode("utf-8")


def _validate_fallback_provider(config, directory):
    provider = config.get("model_providers", {}).get("magpie")
    if (config.get("model_provider") != "magpie" or config.get("model_catalog_json") != str(directory / "models.json")
            or not isinstance(provider, dict) or set(provider) - {"name", "base_url", "wire_api", "supports_websockets", "requires_openai_auth"}
            or "requires_openai_auth" in provider and provider["requires_openai_auth"] is not False
            or provider.get("wire_api") != "responses" or "auth" in provider):
        raise ConfigError("备份的原后台线路不属于此独立客户端。")
    try:
        address = provider.get("base_url", "")
        if not isinstance(address, str) or any(ord(c) <= 32 or ord(c) == 127 for c in address):
            raise ValueError
        url = urllib.parse.urlsplit(address)
        loopback = url.hostname == "localhost" or ipaddress.ip_address(url.hostname or "").is_loopback
        if (url.scheme != "http" or not loopback or not url.port or url.username or url.password
                or url.path.rstrip("/") != "/v1" or url.query or url.fragment):
            raise ValueError
    except (ValueError, TypeError):
        raise ConfigError("备份的原后台线路无法安全识别。") from None


def _fallback_record(states, directory):
    if not states["config.toml"] or not states["models.json"]:
        raise ConfigError("原后台配置和目录尚未就绪，请先从原入口打开后台。")
    original = tomlkit.parse(states["config.toml"]["data"].decode("utf-8"))
    _validate_fallback_provider(original, directory)
    projected = tomlkit.document()
    for key in MODEL_SETTINGS | {"model", "model_provider", "model_catalog_json"}:
        if key in original:
            projected[key] = deepcopy(original[key])
    projected["model_providers"] = {"magpie": deepcopy(original["model_providers"]["magpie"])}
    nested = original.get("models", {}).get("new_thread", {})
    if isinstance(nested, dict):
        settings = {key: deepcopy(nested[key]) for key in ("model", "reasoning_effort") if key in nested}
        if settings:
            projected["models"] = {"new_thread": settings}
    value = {"config": tomlkit.dumps(projected), "catalog": json.loads(states["models.json"]["data"])}
    _fallback_states(value, directory)
    return value


def _fallback_states(value, directory):
    if not isinstance(value, dict) or set(value) != {"config", "catalog"} or not isinstance(value["config"], str):
        raise ConfigError("原后台回退记录无法识别。")
    config = tomlkit.parse(value["config"])
    allowed = MODEL_SETTINGS | {"model", "model_provider", "model_catalog_json", "model_providers", "models"}
    if set(config) - allowed or set(config.get("model_providers", {})) != {"magpie"}:
        raise ConfigError("原后台回退记录包含无关配置。")
    models = config.get("models", {})
    if (not isinstance(models, dict) or set(models) - {"new_thread"}
            or not isinstance(models.get("new_thread", {}), dict)
            or set(models.get("new_thread", {})) - {"model", "reasoning_effort"}):
        raise ConfigError("原后台回退模型记录无法识别。")
    _validate_fallback_provider(config, directory)
    rows = value["catalog"].get("models") if isinstance(value["catalog"], dict) else None
    if not isinstance(rows, list) or not rows or config.get("model") not in {row.get("slug") for row in rows if isinstance(row, dict)}:
        raise ConfigError("原后台回退模型目录无法识别。")
    return {"config.toml": {"data": value["config"].encode("utf-8"), "mode": 0o600},
            "models.json": {"data": _json(value["catalog"]), "mode": 0o600}}


def prepare_restore(client, content, password=None):
    layout, compat = _bound(client)
    payload = decode_document(content, password)
    if payload.pop("directory", None) != str(layout.directory) or payload.pop("agent", None) != "codex-legacy":
        raise ConfigError("该备份不属于当前原 API 客户端。")
    source = payload.pop("source", "cliproxyapi")
    if source not in ("magpie", "cliproxyapi"):
        raise ConfigError("备份来源不受支持。")
    try:
        if set(payload.get("files", {})) == set(_PREVIOUS_FILES):
            payload = dict(payload, files={**payload["files"], **{name: None for name in FILES if name not in _PREVIOUS_FILES}})
        saved = _backup_states(payload, FILES)
        _validate_states(saved, layout.directory)
        before = _profile_snapshot(layout.directory)
        _validate_states(before, layout.directory)
        previous = _state(saved)
        _remember_current(previous, saved, layout.directory)
        desired = {name: None for name in FILES}
        target = previous.get("active")
        chosen = previous["sources"].get(target)
        if chosen is not None:
            source = target
            desired["config.toml"] = _row(_apply_saved(chosen, before["config.toml"]["data"], layout.directory), before["config.toml"])
            desired[OVERLAY] = _row(_json(chosen), before[OVERLAY])
            desired["models.json"] = _row(_json(chosen["catalog"]), before["models.json"])
            desired[codex_files(source)[1]] = saved[codex_files(source)[1]]
            state = {"owner": OWNER, "version": 1, "active": source, "sources": {source: chosen}}
            desired[STATE] = _row(_json(state), before[STATE])
        else:
            desired["config.toml"] = _row(_fallback_config(before["config.toml"], saved["config.toml"], layout.directory), before["config.toml"])
            desired["models.json"] = saved["models.json"]
        _validate_states(desired, layout.directory)
    except ConfigError:
        raise
    except Exception:
        raise ConfigError("原 API 客户端备份内容损坏，未应用恢复。") from None
    return _checked(Prepared(layout, before, desired, compat, source=source))


def commit_restore(prepared, password=None, *, backup_path=None):
    return _commit_prepared(prepared, password, backup_path=backup_path)


def validate(client):
    layout, compat = _bound(client)
    if not compat["installed"]:
        raise ConfigError("请先向原 Codex API 入口导入一次模型。")
    states = _profile_snapshot(layout.directory)
    try:
        _validate_states(states, layout.directory)
    except ConfigError:
        raise
    except Exception:
        raise ConfigError("原 API 客户端的导入配置无法安全识别。") from None
    if states[OVERLAY] is None:
        try:
            config = tomlkit.parse(states["config.toml"]["data"].decode("utf-8"))
            models = json.loads(states["models.json"]["data"])
            if (config.get("model_provider") != "magpie" or config.get("model_catalog_json") != str(layout.directory / "models.json")
                    or not isinstance(config.get("model_providers", {}).get("magpie"), dict)
                    or not isinstance(models.get("models"), list) or not models["models"]):
                raise ValueError
        except Exception:
            raise ConfigError("原后台目录尚未就绪，请从原入口重新打开后台后重试。") from None


def _prepare_switch(client, mode):
    if mode == "oauth":
        raise ConfigError("原 Codex API 是独立 API 客户端；OAuth 请使用原 Pro 入口，旧聊天保持不变。")
    if mode not in ("magpie", "cliproxyapi"):
        raise ConfigError("不支持的模型来源。")
    layout, compat = _bound(client)
    before = _profile_snapshot(layout.directory)
    _validate_states(before, layout.directory)
    state = _state(before)
    _remember_current(state, before, layout.directory)
    if mode != state.get("active"):
        raise ConfigError("API 客户端只保留最近导入的来源，切换来源请重新导入。")
    value = state["sources"].get(mode)
    if value is None:
        raise ConfigError("请先导入此来源的模型，再切换。")
    _hook()["validate_overlay"](value, layout.directory)
    if before[codex_files(mode)[1]] is None:
        raise ConfigError("此来源的独立凭据不存在，请重新导入。")
    original = before["config.toml"]["data"] if before["config.toml"] else b""
    config = _apply_saved(value, original, layout.directory)
    state["active"] = mode
    state["sources"][mode] = value
    desired = dict(before)
    desired.update({name: _row(raw, before[name]) for name, raw in {"config.toml": config,
        "models.json": _json(value["catalog"]), OVERLAY: _json(value), STATE: _json(state)}.items()})
    _validate_states(desired, layout.directory)
    return _checked(Prepared(layout, before, desired, compat, source=mode))


def validate_login(client, mode):
    _prepare_switch(client, mode)


def switch_login(client, mode, password=None, *, backup=True, backup_path=None):
    return _commit_prepared(_prepare_switch(client, mode), password, backup=backup, backup_path=backup_path)


def _protected(layout):
    return frozenset({*(layout.directory / name for name in FILES),
                      *(layout.support / name for name in COMPAT_FILES),
                      layout.directory / ".cliproxyapi-import.lock", layout.support / "config.json",
                      layout.directory / "auth.json",
                      Path.home() / ".codex/.codex-api-shared-settings.lock",
                      Path.home() / "Library/LaunchAgents" / (SERVICE + ".plist"),
                      layout.launcher / "Contents/Info.plist", layout.launcher / "Contents/MacOS/CodexAPI"})


def protected_files(client):
    layout, _ = _bound(client)
    return _protected(layout)
