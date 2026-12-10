"""Reversibly remove only proven, inactive API-client artifacts.

No recursive removal is used: unknown files and project directories stay in
place, including when they are inside a client's otherwise private profile.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import hashlib
import csv
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import uuid

import tomlkit

from .config import CODEX_FILES, MAGPIE_CODEX_FILES, safe_path
from .crypto import ConfigError
from .codex_api_runtime import _SHARED, launch_lock

_CHANGED = "客户端内容或归属在确认期间发生变化，请重新准备删除；未删除其他资料。"
_RUNNING = "所选 API 客户端仍在运行或有任务，请先正常退出该客户端后重试。"
_UNSAFE = "无法安全确认所选客户端的删除范围，未删除任何资料。"
_LIMIT = 8 * 1024 * 1024
_MAX_ENTRIES = 60000
_QUARANTINE_OWNER = {"owner": "cliproxyapi-config.codex-api-delete", "version": 1}
_PROJECT_NAMES = frozenset({".git", ".hg", ".svn", "worktrees", "workspaces"})
_PROJECT_MARKERS = frozenset({"package.json", "pyproject.toml", "Cargo.toml", "go.mod",
                              "CMakeLists.txt", "pom.xml", "build.gradle"})
_PATH_KEYS = frozenset({"cwd", "project_path", "projectPath", "workspace_path", "workspacePath",
                        "worktree_path", "worktreePath", "projectRoots", "workspaceRoots",
                        "project_root", "workspace_root", "worktree_root", "projects",
                        "electron-saved-workspace-folders", "electron-active-workspace-roots"})
_PROFILE_FILES = frozenset((*CODEX_FILES, *MAGPIE_CODEX_FILES, "auth.json", "models.json",
    "history.jsonl", "session_index.jsonl", ".codex-global-state.json", ".codex-global-state.json.backup",
    "version.json", "models_cache.json", "internal_storage.json"))
_HISTORY_FILES = frozenset({"history.jsonl", "session_index.jsonl", ".codex-global-state.json",
                            ".codex-global-state.json.backup", "internal_storage.json"})
_DESKTOP_FILES = frozenset({"Preferences", "Local State", "TransportSecurity", "Network Persistent State",
    "DIPS", "DIPS-wal", "DIPS-shm", "Cookies", "Cookies-journal", "Trust Tokens", "Trust Tokens-journal",
    "QuotaManager", "QuotaManager-journal", "SharedStorage", "SharedStorage-wal", "SharedStorage-shm",
    "SingletonCookie", "SingletonLock", "SingletonSocket", "DevToolsActivePort", "First Run",
    "Last Version", "Secure Preferences", "NetworkDataMigrated", "chrome_debug.log"})
_DESKTOP_DIRS = frozenset({"Cache", "Code Cache", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache",
    "DawnCache", "ShaderCache", "GrShaderCache", "Local Storage", "Session Storage", "IndexedDB",
    "WebStorage", "shared_proto_db", "Service Worker", "Network", "blob_storage", "Crashpad"})


@dataclass(frozen=True)
class _Snapshot:
    path: Path = field(repr=False)
    identity: tuple = field(repr=False)
    parents: tuple = field(repr=False)


@dataclass(frozen=True)
class PreparedAPIDelete:
    client: object = field(repr=False)
    name: str
    client_id: str
    kind: str
    scope_summary: str
    needs_quit: bool
    running_pids: tuple[int, ...] = field(repr=False)
    keep_history: bool = False
    _snapshots: tuple[_Snapshot, ...] = field(default=(), repr=False)
    _roots: tuple[Path, ...] = field(default=(), repr=False)
    _sources: tuple[Path, ...] = field(default=(), repr=False)
    _retained: int = field(default=0, repr=False)
    _spec: object = field(default=None, repr=False)
    _identity: tuple = field(default=(), repr=False)
    _quarantine_parent: Path | None = field(default=None, repr=False)
    _log_parents: tuple = field(default=(), repr=False)

    @property
    def summary(self):
        return self.scope_summary


@dataclass(frozen=True)
class APIDeleteResult:
    name: str
    client_id: str
    moved_count: int
    retained_count: int
    notes: tuple[str, ...]
    recoverable: bool = True
    quarantine_path: Path | None = field(default=None, repr=False)


def _exists(path):
    return path.exists() or path.is_symlink()


def _inside(path, root):
    return path == root or root in path.parents


def _regular(path):
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _read_json(path):
    if not _regular(path) or path.stat().st_size > _LIMIT:
        return None
    try:
        return json.loads(path.read_bytes())
    except (ValueError, UnicodeError, OSError, RecursionError):
        return None


def _walk(root):
    """Bounded inventory; never traverse links, reparse points, or source roots."""
    if not root.is_dir() or root.is_symlink() or _junction(root):
        return
    count = 0
    pending = [root]
    while pending:
        current = pending.pop()
        for path in sorted(current.iterdir()):
            count += 1
            if count > _MAX_ENTRIES:
                raise ConfigError("客户端资料过多，无法安全自动清理；未删除任何资料。")
            yield path
            if (path.is_dir() and not path.is_symlink() and not _junction(path)
                    and path.name not in _PROJECT_NAMES and not _source_marker(path)):
                pending.append(path)


def _junction(path):
    try:
        info = path.lstat()
        return bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    except OSError:
        return False


def _source_marker(path):
    return (path.name in _PROJECT_NAMES or any((path / name).exists()
            for name in {".git", ".hg", ".svn"} | _PROJECT_MARKERS))


def _path_values(value, selected=False):
    result = set()
    if isinstance(value, dict):
        for key, child in value.items():
            if selected and isinstance(key, str) and Path(key).is_absolute():
                result.add(Path(key).resolve())
            result.update(_path_values(child, selected or key in _PATH_KEYS))
    elif isinstance(value, list):
        for child in value:
            result.update(_path_values(child, selected))
    elif selected and isinstance(value, str):
        candidate = Path(value)
        if candidate.is_absolute() and not any(ord(c) < 32 for c in value):
            result.add(candidate.resolve())
    return result


def _source_paths(profile):
    """Read path metadata only; chat bodies and credentials are never returned."""
    paths = set()
    config = profile / "config.toml"
    if _regular(config) and config.stat().st_size <= _LIMIT:
        try:
            value = tomlkit.parse(config.read_text(encoding="utf-8"))
            for path in value.get("projects", {}):
                if isinstance(path, str) and Path(path).is_absolute():
                    paths.add(Path(path).resolve())
        except (ValueError, TypeError, OSError):
            raise ConfigError("无法核验客户端的项目路径，未删除任何资料。") from None
    for name in (".codex-global-state.json", ".codex-global-state.json.backup", "internal_storage.json"):
        path = profile / name
        if _regular(path):
            value = _read_json(path)
            if value is None:
                raise ConfigError("无法核验客户端的项目路径记录，未删除任何资料。")
            paths.update(_path_values(value))
    for folder in (profile / "sessions", profile / "archived_sessions"):
        for path in _walk(folder):
            if _regular(path) and path.suffix == ".jsonl" and path.name.startswith("rollout-"):
                try:
                    with path.open("rb") as stream:
                        row = json.loads(stream.readline(_LIMIT + 1))
                    if isinstance(row, dict) and row.get("type") == "session_meta":
                        paths.update(_path_values(row.get("payload")))
                except (OSError, ValueError, UnicodeError):
                    # Unreadable rollout metadata cannot establish a safe scope.
                    raise ConfigError("无法核验客户端的会话项目路径，未删除任何资料。") from None
    for db in profile.glob("*.sqlite"):
        if not _regular(db) or not re.fullmatch(r"(?:state|logs)_\d+\.sqlite", db.name):
            continue
        try:
            # immutable avoids creating a journal while preparing a deletion.
            # Read a private copy when WAL exists; immutable alone would ignore
            # newer cwd records, while opening the live database could write SHM.
            scratch = tempfile.TemporaryDirectory(prefix="codex-api-delete-index-")
            copied = Path(scratch.name) / db.name
            originals = [db] + [path for path in (Path(str(db) + "-wal"),) if _exists(path)]
            for original in originals:
                if not _regular(original):
                    raise ConfigError(_UNSAFE)
                before = _fingerprint(original)
                destination = copied if original == db else Path(str(copied) + "-wal")
                shutil.copyfile(original, destination)
                os.chmod(destination, 0o600)
                if _fingerprint(original) != before:
                    raise ConfigError(_CHANGED)
            connection = sqlite3.connect(copied.as_uri() + "?mode=ro", uri=True)
            try:
                tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if len(tables) > 128:
                    raise ConfigError("项目索引超过核验范围，未删除任何资料。")
                for (table,) in tables:
                    quoted = '"' + table.replace('"', '""') + '"'
                    columns = [row[1] for row in connection.execute("PRAGMA table_info(" + quoted + ")")]
                    selected = [name for name in columns if name in _PATH_KEYS]
                    for name in selected:
                        column = '"' + name.replace('"', '""') + '"'
                        rows = connection.execute("SELECT " + column + " FROM " + quoted + " LIMIT 60001").fetchall()
                        if len(rows) > _MAX_ENTRIES:
                            raise ConfigError("项目索引超过核验范围，未删除任何资料。")
                        for (value,) in rows:
                            paths.update(_path_values(value, True))
            finally:
                connection.close()
                scratch.cleanup()
        except sqlite3.Error:
            raise ConfigError("无法核验客户端的项目索引，未删除任何资料。") from None
    return tuple(sorted(paths))


def _protected(path, sources, roots):
    # Check physical source markers as well as recorded cwd paths, but never
    # resolve a shared link and accidentally classify its target for deletion.
    # A historic cwd can be the user's home or '/'. Those external ancestors
    # are already outside our allowlist and must not hide this client's files.
    embedded = [source for source in sources if any(source != root and _inside(source, root) for root in roots)]
    if any(_inside(path, source) for source in embedded):
        return True
    for root in roots:
        if _inside(path, root):
            current = path if path.is_dir() and not path.is_symlink() and not _junction(path) else path.parent
            while _inside(current, root):
                if _source_marker(current):
                    return True
                if current == root:
                    break
                current = current.parent
    return False


def _session_file(path):
    if not _regular(path) or not re.fullmatch(r"rollout-.+\.jsonl", path.name):
        return False
    try:
        with path.open("rb") as stream:
            row = json.loads(stream.readline(_LIMIT + 1))
        return isinstance(row, dict) and row.get("type") == "session_meta"
    except (OSError, ValueError, UnicodeError):
        return False


def _backup_file(path):
    if path.suffix != ".cproxybackup":
        return False
    value = _read_json(path)
    return isinstance(value, dict) and (value.get("format") == "cliproxy-config" or value.get("kind") == "backup")


def _collect_profile(profile, keep_history=False):
    sources = _source_paths(profile)
    artifacts, preserved = [], []
    for path in _walk(profile):
        if path.is_dir() and not path.is_symlink() and not _junction(path):
            if (_protected(path, sources, (profile,)) or path.relative_to(profile).parts[0]
                    not in {"sessions", "archived_sessions", "cliproxy-config-backups", "log"}):
                preserved.append(path)
            continue
        relative = path.relative_to(profile)
        known = (len(relative.parts) == 1 and (path.name in _PROFILE_FILES
                 or re.fullmatch(r"(?:state|logs)_\d+\.sqlite(?:-wal|-shm)?", path.name)))
        history = path.name in _HISTORY_FILES or bool(re.fullmatch(r"(?:state|logs)_\d+\.sqlite(?:-wal|-shm)?", path.name))
        if relative.parts[0] in {"sessions", "archived_sessions"}:
            known, history = _session_file(path), True
        elif relative.parts[0] == "cliproxy-config-backups":
            known = _backup_file(path)
        elif relative.parts[0] == "log":
            known = _regular(path) and path.name in {"codex-tui.log", "codex-app-server.log", "codex-desktop.log"}
        if len(relative.parts) == 1 and path.name in _SHARED:
            # Client-side links only. Plain shared directories/copies are not
            # owned solely because they occupy a familiar name.
            known = path.is_symlink() or _junction(path)
        if (_protected(path, sources, (profile,)) or not known or keep_history and history
                or path.is_symlink() and path.name not in _SHARED):
            preserved.append(path)
        else:
            artifacts.append(path)
    return tuple(artifacts), tuple(preserved), sources


def _desktop_file(path, desktop):
    relative = path.relative_to(desktop)
    if len(relative.parts) == 1:
        return path.name in _DESKTOP_FILES
    if relative.parts[0] not in _DESKTOP_DIRS:
        return False
    name = path.name
    return bool(name in _DESKTOP_FILES or name in {"CURRENT", "LOCK", "LOG", "LOG.old", "index", "the-real-index"}
                or re.fullmatch(r"(?:[0-9]+\.(?:ldb|log)|MANIFEST-[0-9]+|data_[0-9]+|[0-9a-f]{8,}(?:_[0-9]+)?|[0-9a-f-]{36})", name)
                or relative.parts[0] == "Crashpad" and path.suffix == ".dmp")


def _collect_desktop(desktop, sources=()):
    artifacts, preserved = [], []
    for path in _walk(desktop):
        if path.is_dir() and not path.is_symlink() and not _junction(path):
            if (_protected(path, sources, (desktop,)) or path.relative_to(desktop).parts[0] not in _DESKTOP_DIRS):
                preserved.append(path)
            continue
        if not _protected(path, sources, (desktop,)) and _desktop_file(path, desktop) and not _junction(path):
            # Electron singleton entries are links; moving them never follows
            # their socket/cookie targets.
            if not path.is_symlink() or path.name in {"SingletonCookie", "SingletonLock", "SingletonSocket"}:
                artifacts.append(path)
                continue
        preserved.append(path)
    return tuple(artifacts), tuple(preserved)


def _launcher_artifacts(launcher, executable_name="launcher"):
    """Recognized bundle metadata only, including its explicitly named icon."""
    from .codex_api import _metadata
    info = _metadata(launcher / "Contents/Info.plist", plist=True)
    names = {"Contents/Info.plist", "Contents/MacOS/" + executable_name,
             "Contents/PkgInfo", "Contents/_CodeSignature/CodeResources", ".DS_Store",
             "Contents/.DS_Store", "Contents/Resources/.DS_Store"}
    icon = info.get("CFBundleIconFile")
    if (isinstance(icon, str) and icon not in {".", ".."} and icon
            and Path(icon).name == icon and not any(c in icon for c in "/\\")
            and not any(ord(c) < 32 for c in icon)):
        names.add("Contents/Resources/" + icon)
        if not icon.lower().endswith(".icns"):
            names.add("Contents/Resources/" + icon + ".icns")
    artifacts, preserved = [], []
    known_dirs = {launcher / name for name in ("Contents", "Contents/MacOS", "Contents/Resources", "Contents/_CodeSignature")}
    for path in _walk(launcher):
        if path.is_dir() and not path.is_symlink() and not _junction(path):
            if path not in known_dirs:
                preserved.append(path)
            continue
        if str(path.relative_to(launcher)) in names and _regular(path) and not _protected(path, (), (launcher,)):
            artifacts.append(path)
        else:
            preserved.append(path)
    return tuple(artifacts), tuple(preserved)


def _fingerprint(path):
    info = path.lstat()
    kind = stat.S_IFMT(info.st_mode)
    if stat.S_ISLNK(info.st_mode) or _junction(path):
        digest = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    elif stat.S_ISREG(info.st_mode):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        digest = digest.hexdigest()
    else:
        raise ConfigError(_UNSAFE)
    after = path.lstat()
    identity = (info.st_dev, info.st_ino, kind, info.st_size, info.st_mtime_ns, stat.S_IMODE(info.st_mode), digest)
    if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise ConfigError(_CHANGED)
    return identity


def _parent_identity(path):
    parents = []
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or parent.is_symlink() or _junction(parent):
            raise ConfigError(_UNSAFE)
        parents.append((parent, info.st_dev, info.st_ino))
    return tuple(parents)


def _snapshot(path):
    return _Snapshot(path, _fingerprint(path), _parent_identity(path))


def _check_snapshot(row):
    if _parent_identity(row.path) != row.parents or _fingerprint(row.path) != row.identity:
        raise ConfigError(_CHANGED)


def _managed_identity(client):
    from . import codex_api
    if not client.managed or client.legacy or client.manifest is None:
        raise ConfigError(_UNSAFE)
    current = codex_api._managed_status(client.manifest)
    if (current.launcher != client.launcher or current.directory != client.directory
            or current.client_id != client.client_id):
        raise ConfigError(_CHANGED)
    value = codex_api._validate_manifest(client.manifest)
    roots = (client.manifest.parent, client.launcher)
    base = Path(value["base_directory"])
    # Never let metadata authorize removal of the original home or another
    # client's root, even when a forged relative layout appears plausible.
    if any(_inside(base, root) or _inside(root, base) for root in roots):
        raise ConfigError(_UNSAFE)
    if client.launcher == Path(value["application"]) or _inside(Path(value["application"]), client.manifest.parent):
        raise ConfigError(_UNSAFE)
    identity_paths = [client.manifest, client.launcher]
    if value["platform"] == "darwin":
        identity_paths = [client.manifest, client.launcher / "Contents/Info.plist", client.launcher / "Contents/MacOS/launcher"]
    return value, tuple(_snapshot(path) for path in identity_paths)


def _process_records():
    """Keep full command lines local; callers receive only matching PIDs."""
    try:
        if os.name == "nt":
            result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine,ExecutablePath | ConvertTo-Json -Compress"],
                capture_output=True, text=True, timeout=8)
            if result.returncode:
                raise ValueError
            rows = json.loads(result.stdout)
            rows = [rows] if isinstance(rows, dict) else rows
            return [(int(row["ProcessId"]), int(row["ParentProcessId"]), row.get("CommandLine") or "",
                     row.get("ExecutablePath") or "") for row in rows]
        result = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=5)
        if result.returncode:
            raise ValueError
        rows = []
        for line in result.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) == 3:
                rows.append((int(parts[0]), int(parts[1]), parts[2], ""))
        return rows
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        raise ConfigError("无法核验客户端运行状态，请先退出客户端后重试。") from None


def _running_pids(client, value):
    rows = _process_records()
    found = set()
    manifest = str(client.manifest)
    desktop = str(Path(value["user_data"]))
    bootstrap = str(client.launcher / "Contents/MacOS/launcher") if value["platform"] == "darwin" else str(client.launcher)
    def raw_argument(command, prefix, argument):
        # ps renders argv with spaces without shell quoting on macOS. Match the
        # complete known argument and its boundary, never a path prefix.
        pattern = re.escape(prefix) + r"[\"']?" + re.escape(argument) + r"(?:[\"']?(?:\s|$))"
        return bool(re.search(pattern, command))
    for pid, parent, command, executable in rows:
        try:
            if value["platform"] == "win32":
                # Quotes may surround a whole argument or just its value. A
                # Windows path cannot contain a quote; preserve its backslashes.
                args = [token.replace('"', '') for token in re.findall(r'(?:[^"\s]|"[^"]*")+', command)]
                args = [arg.replace("/", "\\").casefold() if not arg.startswith("--") else arg for arg in args]
                expected_manifest = manifest.replace("/", "\\").casefold()
                expected_bootstrap = bootstrap.replace("/", "\\").casefold()
                expected_desktop = desktop.replace("/", "\\").casefold()
            else:
                args = shlex.split(command)
                expected_manifest, expected_bootstrap, expected_desktop = manifest, bootstrap, desktop
        except ValueError:
            args = []
        own_supervisor = any(arg in {"--codex-api-launch", "--codex-api-manifest"} and index + 1 < len(args)
                             and args[index + 1] == expected_manifest for index, arg in enumerate(args))
        own_supervisor = own_supervisor or raw_argument(command, "--codex-api-launch ", manifest) or raw_argument(command, "--codex-api-manifest ", manifest)
        own_bootstrap = bool(args and args[0] == expected_bootstrap)
        own_desktop = any(arg.startswith("--user-data-dir=") and
                         (arg[len("--user-data-dir="):].replace("/", "\\").casefold() if value["platform"] == "win32"
                          else arg[len("--user-data-dir="):]) == expected_desktop for arg in args)
        own_desktop = own_desktop or any(arg == "--user-data-dir" and index + 1 < len(args)
                        and args[index + 1] == expected_desktop for index, arg in enumerate(args))
        own_desktop = own_desktop or raw_argument(command, "--user-data-dir=", desktop)
        if own_supervisor or own_bootstrap or own_desktop:
            found.add(pid)
    # Child app-server / renderers can still own open profile files.
    for _ in range(len(rows) + 1):
        children = {pid for pid, parent, _, _ in rows if parent in found}
        if children <= found:
            break
        found.update(children)
    return tuple(sorted(found))


def _legacy_adapter():
    from . import codex_legacy_delete
    return codex_legacy_delete


def prepare_api_delete(client, *, keep_history=False):
    from .codex_api import ClientStatus
    if not isinstance(client, ClientStatus) or not client.installed or not client.client_id or type(keep_history) is not bool:
        raise ConfigError(_UNSAFE)
    try:
        if client.legacy and not client.managed:
            adapter = _legacy_adapter()
            spec = adapter.prepare_delete(client, keep_history=keep_history)
            roots = tuple(Path(path) for path in spec.roots)
            sources = tuple(Path(path) for path in spec.source_paths)
            artifacts = tuple(Path(path) for path in spec.artifacts)
            retained = len(spec.preserve_paths)
            pids, needs_quit = tuple(spec.running_pids), bool(spec.needs_quit)
            identity, parent = (), client.launcher.parent
            service = getattr(spec, "_service", None)
            log_parents = []
            for path in sorted(set(service.logs)) if service is not None else ():
                if ".." in path.parts or not any(_inside(path, root) for root in roots):
                    raise ConfigError(_UNSAFE)
                log_parents.append((path, _parent_identity(path) if path.parent.exists() else None))
        else:
            value, identity = _managed_identity(client)
            support, profile = client.manifest.parent, client.directory
            roots = (support, client.launcher)
            files, preserved, sources = _collect_profile(profile, keep_history)
            artifacts = list(files)
            if not keep_history:
                desktop_files, desktop_kept = _collect_desktop(Path(value["user_data"]), sources)
                artifacts.extend(desktop_files)
                preserved += desktop_kept
            elif Path(value["user_data"]).exists():
                preserved += (Path(value["user_data"]),)
            support_known = {"profile", "desktop", "client.json", "sync-status.json", "shared-settings-state.json", "launch.lock"}
            preserved += tuple(path for path in support.iterdir() if path.name not in support_known)
            artifacts.extend(path for path in (client.manifest, support / "sync-status.json", support / "shared-settings-state.json") if _exists(path))
            if value["platform"] == "darwin":
                bundle_files, bundle_kept = _launcher_artifacts(client.launcher)
                artifacts.extend(bundle_files)
                preserved += bundle_kept
            else:
                artifacts.append(client.launcher)
            pids = _running_pids(client, value)
            needs_quit, spec, retained = bool(pids), None, len(preserved)
            parent = client.launcher.parent
            log_parents = []
        safe_path(parent)
        if any(_inside(parent, root) for root in roots):
            raise ConfigError(_UNSAFE)
        snapshots = []
        for path in sorted(set(artifacts)):
            if not path.is_absolute() or ".." in path.parts or not _exists(path):
                raise ConfigError(_UNSAFE)
            if not any(_inside(path, root) for root in roots):
                raise ConfigError(_UNSAFE)
            # Legacy adapter and managed allowlists both get the same final
            # source guard. Never allow ancestor trees as artifacts.
            if _protected(path, sources, roots):
                retained += 1
                continue
            snapshots.append(_snapshot(path))
        if spec is None and not {row.path for row in identity} <= {row.path for row in snapshots}:
            raise ConfigError(_UNSAFE)
        if any(row.identity[0] != parent.stat().st_dev for row in snapshots):
            raise ConfigError("客户端资料跨越磁盘，无法安全执行可撤回清理；未移动任何资料。")
        summary = ("移除所选客户端入口、专属配置和凭据；保留其历史记录。" if keep_history else
                   "移除所选客户端入口、专属配置、凭据、历史对话及项目列表。")
        return PreparedAPIDelete(client, client.name or "Codex API", client.client_id,
            "legacy" if spec is not None else "managed", summary, needs_quit, pids, keep_history,
            tuple(snapshots), roots, sources, retained, spec, identity, parent, tuple(log_parents))
    except ConfigError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        raise ConfigError(_UNSAFE) from None


def preview_api_delete(prepared):
    if not isinstance(prepared, PreparedAPIDelete):
        raise ConfigError(_UNSAFE)
    return (prepared.scope_summary + "\n实际项目源码、工作树、共享技能及原 ChatGPT 配置不删除；无法确认的文件原位保留。"
            "\n移除内容保存在本机受限撤销区，可按移除记录恢复；应用内没有恢复按钮，且此操作不是安全擦除。")


def was_removed_entry(launcher, support):
    """Suppress only the old singleton placeholder left by retained unknowns."""
    root = Path(launcher).parent / ".codex-api-removed"
    if root.is_symlink() or not root.is_dir():
        return False
    if _read_json(root / "owner.json") != _QUARANTINE_OWNER:
        return False
    launcher = Path(launcher)
    if (launcher.is_symlink() or not launcher.is_dir() or _exists(launcher / "Contents/Info.plist")
            or _exists(launcher / "Contents/MacOS/launcher") or _exists(launcher / "Contents/MacOS/CodexAPI")):
        return False
    try:
        for folder in sorted(root.iterdir())[:4096]:
            if folder.is_symlink() or not re.fullmatch(r"[0-9a-f]{32}", folder.name):
                continue
            value = _read_json(folder / "removed-client.json")
            if (isinstance(value, dict) and value.get("owner") == "cliproxyapi-config.codex-api-delete"
                    and value.get("version") == 1 and value.get("launcher") == str(launcher)
                    and value.get("complete") is True
                    and value.get("shell_identity") == [launcher.stat().st_dev, launcher.stat().st_ino]):
                return True
    except OSError:
        return False
    return False


def _verify(prepared):
    if prepared.kind == "legacy":
        _legacy_adapter().verify(prepared._spec)
    else:
        value, identity = _managed_identity(prepared.client)
        if identity != prepared._identity:
            raise ConfigError(_CHANGED)
        if _running_pids(prepared.client, value):
            raise ConfigError(_RUNNING)
    fresh_sources = _source_paths(prepared.client.directory)
    sources = tuple(set(prepared._sources) | set(fresh_sources))
    for row in prepared._snapshots:
        _check_snapshot(row)
        if _protected(row.path, sources, prepared._roots):
            raise ConfigError(_CHANGED)


def _refresh_closed_service_logs(prepared):
    """Only exact declared logs may change as the verified job shuts down."""
    if not prepared._log_parents:
        return prepared
    _legacy_adapter().verify(prepared._spec)
    sources = tuple(set(prepared._sources) | set(_source_paths(prepared.client.directory)))
    old = {row.path: row for row in prepared._snapshots}
    logs = dict(prepared._log_parents)
    snapshots = []
    for row in prepared._snapshots:
        if row.path in logs:
            continue
        _check_snapshot(row)
        if _protected(row.path, sources, prepared._roots):
            raise ConfigError(_CHANGED)
        snapshots.append(row)
    for path, parents in prepared._log_parents:
        if _protected(path, sources, prepared._roots):
            if path in old:
                raise ConfigError(_CHANGED)
            continue
        if not _exists(path):
            continue
        if (parents is None or not _regular(path) or _junction(path)
                or _parent_identity(path) != parents):
            raise ConfigError(_CHANGED)
        snapshots.append(_snapshot(path))
    return replace(prepared, _snapshots=tuple(sorted(snapshots, key=lambda row: row.path)), _sources=sources)


def _move(source, destination):
    os.rename(source, destination)


def _restrict_quarantine(path, *, windows=None):
    windows = os.name == "nt" if windows is None else windows
    if not windows:
        os.chmod(path, 0o700)
        return
    # No developer mode or symlink privilege is needed. Set a private DACL on
    # the quarantine before any credentials are moved into it.
    try:
        identity = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                                  capture_output=True, text=True, timeout=5)
        row = next(csv.reader(identity.stdout.splitlines()))
        sid = row[-1]
        if identity.returncode or not re.fullmatch(r"S-1-[0-9-]+", sid):
            raise ValueError
        result = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r",
                                 "*" + sid + ":(OI)(CI)F", "*S-1-5-18:(OI)(CI)F"],
                                capture_output=True, text=True, timeout=8)
        if result.returncode:
            raise ValueError
        hidden = subprocess.run(["attrib", "+H", str(path)], capture_output=True, text=True, timeout=5)
        if hidden.returncode:
            raise ValueError
    except (OSError, ValueError, IndexError, StopIteration, subprocess.SubprocessError):
        raise ConfigError("无法建立受限的本机撤销区，未移动任何资料。") from None


def _empty_dirs(prepared):
    # rmdir succeeds only for empty directories. Never recurse through instances
    # or ascend beyond the selected client's exact roots.
    directories = set()
    for row in prepared._snapshots:
        for parent in row.path.parents:
            if any(_inside(parent, root) for root in prepared._roots):
                directories.add(parent)
            else:
                break
    for path in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        if path.name in {"instances", "worktrees", "workspaces"}:
            continue
        try:
            path.rmdir()
        except OSError:
            pass


def _transaction(prepared):
    _verify(prepared)
    parent = prepared._quarantine_parent
    root = parent / ".codex-api-removed"
    safe_path(root)
    created_root = not root.exists()
    if root.exists() and (not root.is_dir() or os.name != "nt" and
            (root.stat().st_uid != os.getuid() or stat.S_IMODE(root.stat().st_mode) & 0o077)):
        raise ConfigError(_UNSAFE)
    root.mkdir(mode=0o700, exist_ok=True)
    if created_root:
        descriptor = os.open(root / "owner.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(_QUARANTINE_OWNER, stream)
    elif _read_json(root / "owner.json") != _QUARANTINE_OWNER:
        raise ConfigError(_UNSAFE)
    _restrict_quarantine(root)
    transaction = root / uuid.uuid4().hex
    transaction.mkdir(mode=0o700)
    moved = []
    try:
        if any(row.identity[0] != transaction.stat().st_dev for row in prepared._snapshots):
            raise ConfigError("客户端资料跨越磁盘，无法安全执行可撤回清理；未移动任何资料。")
        # The record contains paths and hashes, never file contents or keys. It
        # stays private on this computer and is not part of the UI preview.
        record = {"version": 1, "client_id": prepared.client_id, "items": [
            {"original": str(row.path), "stored": str(index), "sha256": row.identity[-1]}
            for index, row in enumerate(prepared._snapshots)]}
        descriptor = os.open(transaction / "removal.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        for index, row in enumerate(prepared._snapshots):
            _check_snapshot(row)
            if _protected(row.path, prepared._sources, prepared._roots):
                raise ConfigError(_CHANGED)
            destination = transaction / str(index)
            # Register intent first: an OS rename can succeed immediately before
            # an interruption/error is delivered to Python.
            moved.append((row, destination))
            _move(row.path, destination)
            if _fingerprint(destination) != row.identity:
                raise ConfigError(_CHANGED)
        marker = {"owner": "cliproxyapi-config.codex-api-delete", "version": 1,
                  "launcher": str(prepared.client.launcher), "client_id": prepared.client_id, "complete": True}
        if prepared.client.launcher.is_dir() and not prepared.client.launcher.is_symlink():
            info = prepared.client.launcher.lstat()
            marker["shell_identity"] = [info.st_dev, info.st_ino]
        descriptor = os.open(transaction / "removed-client.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(marker, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException as error:
        failed = False
        for row, destination in reversed(moved):
            try:
                if not _exists(destination):
                    if not _exists(row.path) or _fingerprint(row.path) != row.identity:
                        failed = True
                    continue
                if _exists(row.path) or _fingerprint(destination) != row.identity:
                    failed = True
                    continue
                try:
                    _move(destination, row.path)
                except BaseException:
                    # Treat an interrupted *successful* rollback as restored.
                    if _exists(destination) or not _exists(row.path) or _fingerprint(row.path) != row.identity:
                        failed = True
            except OSError:
                failed = True
        if failed:
            raise ConfigError("移除未完成，部分内容保留在本机撤销区；未覆盖并发新增文件，请按移除记录恢复。") from None
        try:
            (transaction / "removed-client.json").unlink(missing_ok=True)
            (transaction / "removal.json").unlink(missing_ok=True)
            transaction.rmdir()
            if created_root and set(root.iterdir()) == {root / "owner.json"}:
                (root / "owner.json").unlink()
                root.rmdir()
        except OSError:
            pass
        if isinstance(error, ConfigError):
            raise error
        raise ConfigError("移除失败，已撤回本次移动；未删除其他资料。") from None
    _empty_dirs(prepared)
    notes = ("所选客户端已移除，内容保存在本机受限撤销区，可按移除记录恢复。",
             "实际项目源码、共享资料和其他客户端均保留。")
    if prepared._retained:
        notes += ("无法确认归属的文件已在原位置保留。",)
    return APIDeleteResult(prepared.name, prepared.client_id, len(moved), prepared._retained, notes,
                           quarantine_path=transaction)


def _registration_eligible(prepared):
    """Never alter the host registry for isolated fixtures or custom roots."""
    if sys.platform != "darwin":
        return False
    client = prepared.client
    home = Path.home().resolve()
    launcher = client.launcher
    if launcher is None or launcher.suffix.lower() != ".app" or launcher.parent not in {
            Path("/Applications"), home / "Applications"}:
        return False
    if prepared.kind == "legacy":
        return (prepared._spec is not None and client.directory is not None
                and (home / "Library/Application Support") in client.directory.parents)
    family = home / "Library/Application Support/CLIProxyAPI-Config/Codex API"
    manifest = client.manifest
    return (manifest is not None and manifest.name == "client.json"
            and (manifest.parent == family or manifest.parent.parent == family / "instances"))


def _registration_call(action, launcher):
    try:
        from . import launcher_registration
        return bool(getattr(launcher_registration, action)(launcher))
    except Exception:
        # System integration is best effort; never sacrifice profile rollback
        # or expose a subprocess failure in a user-visible deletion error.
        return False


def _launcher_restored(prepared):
    try:
        rows = [row for row in prepared._snapshots if _inside(row.path, prepared.client.launcher)]
        if not rows:
            return False
        for row in rows:
            _check_snapshot(row)
        return True
    except (OSError, ConfigError):
        return False


@contextmanager
def _registration_lease(prepared):
    if not _registration_eligible(prepared):
        yield None
        return
    if not _launcher_restored(prepared):
        raise ConfigError(_CHANGED)
    removed = _registration_call("unregister_macos_app", prepared.client.launcher)
    try:
        yield removed
    except BaseException as error:
        # A failed unregister can still have reached the OS. Restore only this
        # exact URL after its original owned bundle bytes were restored.
        if _launcher_restored(prepared):
            restored = _registration_call("register_macos_app", prepared.client.launcher)
            if not restored and isinstance(error, ConfigError):
                raise ConfigError(str(error) + " 客户端入口的系统登记尚未确认，可从应用程序目录打开。") from None
        raise


def _registered_transaction(prepared):
    with _registration_lease(prepared) as unregistered:
        result = _transaction(prepared)
        if unregistered is False:
            result = replace(result, notes=(*result.notes, "客户端已移除，但系统应用目录缓存清理未确认。"))
        return result


def commit_api_delete(prepared):
    if not isinstance(prepared, PreparedAPIDelete) or not prepared._snapshots:
        raise ConfigError(_UNSAFE)
    if prepared.needs_quit or prepared.running_pids:
        raise ConfigError(_RUNNING)
    try:
        _verify(prepared)
        if prepared.kind == "legacy":
            # Rollback occurs inside this lease so its error path sees restored
            # launchd metadata before bringing the exact original job back.
            with _legacy_adapter().service_pause(prepared._spec):
                return _registered_transaction(_refresh_closed_service_logs(prepared))
        # A supervisor holds this lock for its entire lifetime. Process matching
        # remains a second guard for an orphaned desktop after supervisor exit.
        with launch_lock(prepared.client.manifest.parent, "win32" if os.name == "nt" else "darwin"):
            return _registered_transaction(prepared)
    except ConfigError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        raise ConfigError(_UNSAFE) from None
