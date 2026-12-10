"""Share common Codex settings while keeping API identity and history separate.

The three-way, hash-only synchronization follows the already deployed dual
desktop implementation. It runs only while our API desktop supervisor is alive.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from collections.abc import Mapping

import tomlkit

from .crypto import ConfigError

_MISSING = object()
# Provider tables can themselves contain credentials; none cross the boundary.
_PRIVATE = frozenset({
    "model", "model_provider", "model_providers", "model_catalog_json", "profile", "profiles",
    "openai_base_url", "model_catalog_url",
    "sqlite_home", "log_dir", "forced_login_method", "forced_chatgpt_workspace_id",
    "model_reasoning_effort", "model_reasoning_summary", "model_verbosity",
    "model_context_window", "model_auto_compact_token_limit", "cli_auth_credentials_store", "projects",
})
_SHARED = ("skills", "rules", "AGENTS.md", "AGENTS.override.md", "agents", "hooks.json", "plugins", "vendor_imports")
_FILES = frozenset({"AGENTS.md", "AGENTS.override.md", "hooks.json"})
_LIMIT = 4 * 1024 * 1024
_SYNC_LOCK_TIMEOUT = 3.0


SHARED_SETTINGS_LOCK_SOURCE = r'''from contextlib import contextmanager as _codex_api_contextmanager
import errno as _codex_api_errno
import os as _codex_api_os
from pathlib import Path as _codex_api_Path
import stat as _codex_api_stat
import time as _codex_api_time

_CODEX_API_SETTINGS_LOCK_TIMEOUT = 3.0

class _CodexAPISettingsLockError(RuntimeError):
    pass

@_codex_api_contextmanager
def _codex_api_settings_lock(base_home, timeout=None):
    base_home = _codex_api_Path(base_home)
    timeout = _CODEX_API_SETTINGS_LOCK_TIMEOUT if timeout is None else timeout
    base_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = base_home / ".codex-api-shared-settings.lock"
    if path.is_symlink():
        raise _CodexAPISettingsLockError("通用设置同步锁无效。")
    descriptor = _codex_api_os.open(path, _codex_api_os.O_CREAT | _codex_api_os.O_RDWR | getattr(_codex_api_os, "O_NOFOLLOW", 0), 0o600)
    locked = False
    try:
        info = _codex_api_os.fstat(descriptor)
        if not _codex_api_stat.S_ISREG(info.st_mode) or hasattr(_codex_api_os, "getuid") and info.st_uid != _codex_api_os.getuid():
            raise _CodexAPISettingsLockError("通用设置同步锁无效。")
        if _codex_api_os.name == "nt":
            import msvcrt as _codex_api_msvcrt
            if info.st_size == 0:
                _codex_api_os.write(descriptor, b"\0")
            def lock():
                _codex_api_os.lseek(descriptor, 0, _codex_api_os.SEEK_SET)
                _codex_api_msvcrt.locking(descriptor, _codex_api_msvcrt.LK_NBLCK, 1)
            def unlock():
                _codex_api_os.lseek(descriptor, 0, _codex_api_os.SEEK_SET)
                _codex_api_msvcrt.locking(descriptor, _codex_api_msvcrt.LK_UNLCK, 1)
        else:
            import fcntl as _codex_api_fcntl
            _codex_api_os.fchmod(descriptor, 0o600)
            def lock():
                _codex_api_fcntl.flock(descriptor, _codex_api_fcntl.LOCK_EX | _codex_api_fcntl.LOCK_NB)
            def unlock():
                _codex_api_fcntl.flock(descriptor, _codex_api_fcntl.LOCK_UN)
        deadline = _codex_api_time.monotonic() + timeout
        while True:
            try:
                lock()
                locked = True
                break
            except OSError as error:
                if error.errno not in (_codex_api_errno.EACCES, _codex_api_errno.EAGAIN):
                    raise
                remaining = deadline - _codex_api_time.monotonic()
                if remaining <= 0:
                    raise _CodexAPISettingsLockError("其他 API 客户端正在同步通用设置，请稍后重试。") from None
                _codex_api_time.sleep(min(.01, remaining))
        yield
    finally:
        try:
            if locked:
                unlock()
        finally:
            _codex_api_os.close(descriptor)
'''

_SHARED_LOCK_NAMESPACE = {"__name__": "codex_api_shared_settings_lock"}
exec(compile(SHARED_SETTINGS_LOCK_SOURCE, "<codex-api-shared-settings-lock>", "exec"), _SHARED_LOCK_NAMESPACE)


@contextmanager
def _settings_lock(base_home: Path):
    """Serialize cooperating API profiles that update the same original home."""
    try:
        with _SHARED_LOCK_NAMESPACE["_codex_api_settings_lock"](base_home, _SYNC_LOCK_TIMEOUT):
            yield
    except _SHARED_LOCK_NAMESPACE["_CodexAPISettingsLockError"] as error:
        raise ConfigError(str(error)) from None


def augment_legacy_sync(tree: ast.Module) -> int:
    """Embed our lock around the verified legacy writer methods; execute no input."""
    if any(isinstance(node, ast.FunctionDef) and node.name == "_codex_api_settings_lock" for node in tree.body):
        raise ValueError("Shared settings lock was already embedded")
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "ProfileSync"]
    methods = [node for cls in classes for node in cls.body if isinstance(node, ast.FunctionDef)
               and node.name in {"setup_initial", "sync_once"}]
    for method in methods:
        if not method.args.args:
            raise ValueError("Legacy sync instance parameter is missing")
        body = method.body
        docstring = body[:1] if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str) else []
        call = ast.Call(func=ast.Name(id="_codex_api_settings_lock", ctx=ast.Load()),
                        args=[ast.Attribute(value=ast.Name(id=method.args.args[0].arg, ctx=ast.Load()),
                                            attr="base_home", ctx=ast.Load())], keywords=[])
        guarded = ast.With(items=[ast.withitem(context_expr=call, optional_vars=None)], body=body[len(docstring):])
        method.body = [*docstring, guarded]
    if methods:
        index = min(tree.body.index(cls) for cls in classes)
        tree.body[index:index] = ast.parse(SHARED_SETTINGS_LOCK_SOURCE).body
        ast.fix_missing_locations(tree)
    return len(methods)


def _read(path: Path):
    if path.is_symlink():
        raise ConfigError("共享配置文件被替换，已停止同步。")
    try:
        if path.stat().st_size > _LIMIT:
            raise ConfigError("共享配置超过大小限制。")
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write(path: Path, raw: bytes, expected) -> bool:
    """Do not overwrite a setting changed after it was read."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if _read(path) != expected:
        return False
    descriptor, name = tempfile.mkstemp(prefix=".codex-api-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        if _read(path) != expected:
            return False
        os.replace(name, path)
        return True
    finally:
        Path(name).unlink(missing_ok=True)


def _private(path):
    return bool(path and (path[0] in _PRIVATE or
                len(path) >= 3 and path[:2] == ("models", "new_thread") and path[2] in ("model", "reasoning_effort")))


def _common(value, path=()):
    result = {}
    for key, child in value.items():
        child_path = (*path, key)
        if _private(child_path):
            continue
        projected = _common(child, child_path) if isinstance(child, Mapping) else deepcopy(child)
        if child_path in (("models",), ("models", "new_thread")) and isinstance(projected, Mapping) and not projected:
            continue
        result[key] = projected
    return result


def _plain(value):
    if value is _MISSING:
        return {"missing": True}
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    if hasattr(value, "unwrap"):
        value = value.unwrap()
    if hasattr(value, "isoformat"):
        return {"toml_type": type(value).__name__, "value": value.isoformat()}
    return value


def _hash(value):
    tagged = {"missing": True} if value is _MISSING else {"value": _plain(value)}
    raw = json.dumps(tagged, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _fingerprints(value, path, result):
    if value is _MISSING:
        return
    result[_hash(path)] = _hash(value)
    if isinstance(value, Mapping):
        for key, child in value.items():
            _fingerprints(child, (*path, key), result)


def _has_private(value, path):
    return _private(path) or isinstance(value, Mapping) and any(_has_private(v, (*path, k)) for k, v in value.items())


def _replace_at(container, key, value, path):
    if _private(path):
        return True
    current = container.get(key, _MISSING)
    if value is _MISSING:
        if isinstance(current, Mapping) and _has_private(current, path):
            for child in list(current):
                _replace_at(current, child, _MISSING, (*path, child))
        else:
            container.pop(key, None)
    elif isinstance(value, Mapping) and isinstance(current, Mapping):
        accepted = True
        for child in set(current) | set(value):
            accepted = _replace_at(current, child, value.get(child, _MISSING), (*path, child)) and accepted
        return accepted
    elif isinstance(current, Mapping) and _has_private(current, path):
        return False
    else:
        container[key] = deepcopy(value)
    return True


def _replace(document, path, value):
    current = document
    for key in path[:-1]:
        current = current[key]
    return _replace_at(current, path[-1], value, path)


class ProfileSync:
    """Return fixed statuses and counts; never return private config values."""

    def __init__(self, support: Path, base_home: Path, profile: Path, *, platform=None):
        self.support, self.base_home, self.profile = map(Path, (support, base_home, profile))
        if self.base_home.resolve() == self.profile.resolve():
            raise ConfigError("API 配置目录必须独立于原客户端。")
        self.platform = platform or os.sys.platform
        self.state_path = self.support / "shared-settings-state.json"
        self.state = {"version": 1, "baseline": {}, "links": {}}
        raw = _read(self.state_path)
        if raw is not None:
            try:
                state = json.loads(raw)
                if state.get("version") != 1 or not isinstance(state["baseline"], dict) or not isinstance(state["links"], dict):
                    raise ValueError
                if not all(isinstance(k, str) and len(k) == 64 and isinstance(v, str) and len(v) == 64
                           for k, v in state["baseline"].items()):
                    raise ValueError
                if not all(k in _SHARED and isinstance(v, dict) and v.get("mode") in ("link", "copy")
                           and isinstance(v.get("hash"), str) for k, v in state["links"].items()):
                    raise ValueError
                self.state = state
            except (ValueError, TypeError, KeyError):
                raise ConfigError("共享设置同步记录损坏，未覆盖现有设置。") from None
        self._state_raw = raw
        self._config_cache = None

    def _save(self):
        raw = (json.dumps(self.state, sort_keys=True) + "\n").encode("utf-8")
        if raw != self._state_raw:
            if not _write(self.state_path, raw, self._state_raw):
                raise ConfigError("共享设置同步记录正在更新，请稍后重试。")
            self._state_raw = raw

    def initialize(self):
        """Seed only a new profile. Existing API routing always survives."""
        self.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        base_raw = _read(self.base_home / "config.toml")
        api_path = self.profile / "config.toml"
        if _read(api_path) is None:
            base = tomlkit.parse(base_raw.decode("utf-8")) if base_raw else tomlkit.document()
            api = deepcopy(base)
            for key in _PRIVATE:
                api.pop(key, None)
            new_thread = api.get("models", {}).get("new_thread", {})
            if isinstance(new_thread, Mapping):
                for key in ("model", "reasoning_effort"):
                    new_thread.pop(key, None)
            # Histories, logs and app databases must never point at the Pro side.
            api["sqlite_home"] = str(self.profile)
            api["log_dir"] = str(self.profile / "log")
            if not _write(api_path, tomlkit.dumps(api).encode("utf-8"), None):
                raise ConfigError("独立 API 配置正在更新，请稍后重试。")
            _fingerprints(_common(base), (), self.state["baseline"])
        return self.sync_once()

    def _merge(self, left, right, path, out_left, out_right, baseline, counts):
        old = self.state["baseline"].get(_hash(path), _hash(_MISSING))
        left_hash, right_hash = _hash(left), _hash(right)
        if left_hash == right_hash:
            _fingerprints(left, path, baseline)
            return
        if isinstance(left, Mapping) and isinstance(right, Mapping):
            for key in set(left) | set(right):
                self._merge(left.get(key, _MISSING), right.get(key, _MISSING), (*path, key),
                            out_left, out_right, baseline, counts)
            return
        if path and (left_hash == old or right_hash == old):
            to_left = left_hash == old
            value = right if to_left else left
            if not _replace(out_left if to_left else out_right, path, value):
                counts["conflicts"] += 1
                return
            _fingerprints(value, path, baseline)
            counts["base_updates" if to_left else "api_updates"] += 1
            return
        counts["conflicts"] += 1

    def _agreed_baseline(self, left, right, path, result):
        if _hash(left) == _hash(right):
            _fingerprints(left, path, result)
            return
        old = self.state["baseline"]
        if _hash(path) in old:
            result[_hash(path)] = old[_hash(path)]
        if isinstance(left, Mapping) and isinstance(right, Mapping):
            for key in set(left) | set(right):
                self._agreed_baseline(left.get(key, _MISSING), right.get(key, _MISSING), (*path, key), result)
        else:
            visible = {}
            _fingerprints(left, path, visible)
            _fingerprints(right, path, visible)
            for key in visible:
                if key in old:
                    result[key] = old[key]

    def _sync_config(self, counts):
        left_path, right_path = self.base_home / "config.toml", self.profile / "config.toml"
        left_raw, right_raw = _read(left_path), _read(right_path)
        if right_raw is None:
            counts["errors"] += 1
            return
        pair = (left_raw, right_raw)
        if self._config_cache is not None and pair == self._config_cache[0] and self.state == self._config_cache[1]:
            # Keep the same read/CAS boundary on idle cycles. Only the pure
            # TOML projection and merge are reusable; filesystem checks are not.
            if _read(left_path) != left_raw or _read(right_path) != right_raw:
                counts["conflicts"] += 1
                return
            return self._config_cache[0]
        left = tomlkit.parse(left_raw.decode("utf-8")) if left_raw else tomlkit.document()
        right = tomlkit.parse(right_raw.decode("utf-8"))
        result_left, result_right, baseline = deepcopy(left), deepcopy(right), {}
        self._merge(_common(left), _common(right), (), result_left, result_right, baseline, counts)
        left_out, right_out = tomlkit.dumps(result_left).encode("utf-8"), tomlkit.dumps(result_right).encode("utf-8")
        if _read(left_path) != left_raw or _read(right_path) != right_raw:
            counts["conflicts"] += 1
            return
        wrote_left = left_out != (left_raw or b"")
        if wrote_left and not _write(left_path, left_out, left_raw):
            counts["conflicts"] += 1
            return
        if right_out != right_raw and not _write(right_path, right_out, right_raw):
            if wrote_left:
                if left_raw is not None:
                    _write(left_path, left_raw, left_out)
                elif _read(left_path) == left_out:
                    left_path.unlink()
            counts["conflicts"] += 1
            return
        # Rebuild parents too: otherwise a later whole-table deletion could be
        # mistaken for a new table after a successful leaf-level merge.
        baseline = {}
        self._agreed_baseline(_common(result_left), _common(result_right), (), baseline)
        self.state["baseline"] = baseline
        return (left_out if wrote_left else left_raw, right_out)

    def _junction(self, target, source):
        code = "New-Item -ItemType Junction -Path '" + str(target).replace("'", "''") + "' -Target '" + str(source).replace("'", "''") + "' -ErrorAction Stop | Out-Null"
        import base64
        result = subprocess.run(["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                                 base64.b64encode(code.encode("utf-16le")).decode("ascii")],
                                capture_output=True, timeout=10)
        return result.returncode == 0

    @staticmethod
    def _linked(target, source):
        if target.is_symlink() or getattr(target, "is_junction", lambda: False)():
            return target.resolve() == source.resolve()
        # Python 3.11 does not expose is_junction on Windows.
        try:
            return target.exists() and source.exists() and os.path.samefile(target, source)
        except OSError:
            return False

    def _sync_links(self, counts):
        for name in _SHARED:
            source, target = self.base_home / name, self.profile / name
            record = self.state["links"].get(name)
            if self._linked(target, source):
                source_raw = _read(source.resolve()) if name in _FILES else None
                digest = _hash(source_raw.hex() if source_raw is not None else None) if name in _FILES else "directory"
                self.state["links"][name] = {"mode": "link", "hash": digest}
                continue
            if not target.exists() and not target.is_symlink():
                try:
                    target.symlink_to(source, target_is_directory=name not in _FILES)
                    source_raw = _read(source.resolve()) if name in _FILES else None
                    digest = _hash(source_raw.hex() if source_raw is not None else None) if name in _FILES else "directory"
                    self.state["links"][name] = {"mode": "link", "hash": digest}
                    counts["links"] += 1
                    continue
                except OSError:
                    if self.platform != "win32":
                        raise
                    if name not in _FILES:
                        if source.is_dir() and self._junction(target, source):
                            self.state["links"][name] = {"mode": "link", "hash": "directory"}
                            counts["links"] += 1
                        elif source.exists():
                            counts["errors"] += 1
                        continue
                    source_raw = _read(source.resolve()) if source.is_file() else None
                    if source_raw is not None and _write(target, source_raw, None):
                        self.state["links"][name] = {"mode": "copy", "hash": _hash(source_raw.hex())}
                    continue
            if name not in _FILES or target.is_symlink() or not record or not target.is_file():
                counts["conflicts"] += 1
                continue
            # Windows copies and atomically replaced rule files use the same
            # three-way rule as TOML: update one side only when the other is old.
            # Only these explicitly shared rule files may follow the Pro side's
            # existing symlink. Atomic replacement must update its target.
            source_file = source.resolve()
            source_raw, target_raw = _read(source_file), _read(target)
            sh, th, old = _hash(source_raw.hex() if source_raw is not None else None), _hash(target_raw.hex()), record["hash"]
            if sh == th:
                record["hash"] = sh
            elif source_raw is None and th == old and record["mode"] == "copy":
                if _read(source_file) is None and _read(target) == target_raw:
                    target.unlink()
                    record["hash"] = sh
                else:
                    counts["conflicts"] += 1
            elif th == old and source_raw is not None and _write(target, source_raw, target_raw):
                record["hash"] = sh
            elif sh == old and _write(source_file, target_raw, source_raw):
                record["hash"] = th
            else:
                counts["conflicts"] += 1

    def sync_once(self):
        counts = {"base_updates": 0, "api_updates": 0, "links": 0, "conflicts": 0, "errors": 0}
        try:
            with _settings_lock(self.base_home):
                if _read(self.state_path) != self._state_raw:
                    self._config_cache = None
                pair = self._sync_config(counts)
                self._sync_links(counts)
                self._save()
                if (pair is not None and all(raw is None or len(raw) <= _LIMIT for raw in pair)
                        and not counts["errors"] and not counts["conflicts"]
                        and _read(self.state_path) == self._state_raw):
                    if self._config_cache is None or pair != self._config_cache[0] or self.state != self._config_cache[1]:
                        self._config_cache = (pair, deepcopy(self.state))
                else:
                    self._config_cache = None
        except Exception:
            self._config_cache = None
            counts["errors"] += 1
        return {"status": "error" if counts["errors"] else "conflict" if counts["conflicts"] else "ok", "counts": counts}


@contextmanager
def launch_lock(support: Path, platform: str):
    """Hold a user-private launch lock throughout the supervised instance."""
    path = support / "launch.lock"
    if path.is_symlink():
        raise ConfigError("API 客户端启动锁无效。")
    with path.open("a+b") as stream:
        os.chmod(path, 0o600)
        try:
            if platform == "win32":
                import msvcrt
                if stream.tell() == 0:
                    stream.write(b"\0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ConfigError("此独立 API 客户端已在运行。") from None
        try:
            yield
        finally:
            if platform == "win32":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
