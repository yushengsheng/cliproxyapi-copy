"""Read-only deletion ownership and a lease for the one legacy API service.

The deletion engine owns all file moves and rollback. This module never removes
files or terminates desktop processes; a live or self-hosting client blocks it.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import time

from . import codex_legacy as legacy
from .config import read_bytes, safe_path
from .crypto import ConfigError
from .launchd_service import ServiceIdentityError, check_definition, owned_job, service_identity

_RUNNING = "原 API 客户端仍在运行或有任务，请从其他入口正常退出该客户端后重新准备删除。"
_UNSAFE = "无法安全确认原 API 入口或专用后台归属，未停止服务或删除资料。"
_CHANGED = "原 API 入口或后台文件已变化，请重新准备删除。"
_BACKEND = frozenset({"runtime.py", "profile_sync.py", "bridge.py", "catalog.py", "desktop.py", legacy.HOOK,
                      legacy.COMPAT, "config.json"})


@dataclass(frozen=True, repr=False)
class _Service:
    path: Path
    arguments: tuple[str, ...]
    target: str
    raw: bytes = field(repr=False)
    mode: int = 0o600
    logs: tuple[Path, ...] = ()


@dataclass(frozen=True, repr=False)
class ProcessStatus:
    pids: tuple[int, ...] = ()
    self_hosting: bool = False
    unknown: bool = False

    @property
    def running_pids(self):
        return self.pids


@dataclass(frozen=True, repr=False)
class LegacyDeleteSpec:
    client: object
    artifacts: tuple[Path, ...]
    preserve_paths: tuple[Path, ...]
    source_paths: tuple[Path, ...]
    needs_quit: bool
    running_pids: tuple[int, ...]
    notes: tuple[str, ...]
    roots: tuple[Path, ...]
    quarantine_parent: Path
    keep_history: bool = False
    _layout: object = field(default=None, repr=False)
    _compatibility: object = field(default=None, repr=False)
    _service: _Service | None = field(default=None, repr=False)


def _layout(client):
    if isinstance(client, LegacyDeleteSpec):
        client = client.client
    layout, compatibility = legacy._bound(client)
    original = Path.home() / ".codex"
    if any(path == original or path in original.parents or original in path.parents
           for path in (layout.support, layout.directory)):
        raise ConfigError(_UNSAFE)
    return layout, compatibility


def _service_plist_path():
    return Path.home() / "Library/LaunchAgents" / (legacy.SERVICE + ".plist")


def _service_definition(layout):
    path = _service_plist_path()
    safe_path(path)
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 65536:
        raise ConfigError(_UNSAFE)
    raw = path.read_bytes()
    try:
        value = plistlib.loads(raw)
        identity = service_identity(path, raw, label=legacy.SERVICE, runtime_script=layout.support / "runtime.py",
                                    mode=stat.S_IMODE(path.stat().st_mode))
        if not Path(identity.arguments[0]).is_file():
            raise ValueError
        logs = tuple(Path(value[key]) for key in ("StandardOutPath", "StandardErrorPath")
                     if isinstance(value.get(key), str) and Path(value[key]).is_absolute()
                     and layout.support in Path(value[key]).parents)
    except (ValueError, TypeError, KeyError, plistlib.InvalidFileException):
        raise ConfigError(_UNSAFE) from None
    return _Service(path, identity.arguments, "gui/" + str(os.getuid()) + "/" + legacy.SERVICE,
                    raw, stat.S_IMODE(path.stat().st_mode), logs)


def _launchctl(*arguments):
    return subprocess.run(["/bin/launchctl", *arguments], capture_output=True, timeout=10)


def _text(value):
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value or "")


def _job(service, *, running=False):
    target = service.target if service else "gui/" + str(os.getuid()) + "/" + legacy.SERVICE
    try:
        identity = None
        if service is not None:
            identity = service_identity(service.path, service.raw, label=legacy.SERVICE,
                runtime_script=Path(service.arguments[1]), mode=service.mode)
            if identity.arguments != service.arguments:
                raise ServiceIdentityError("后台归属无法确认。")
            check_definition(identity, read_bytes(service.path, 65536), stat.S_IMODE(service.path.stat().st_mode))
        job = owned_job(_launchctl("print", target), identity)
        if identity is not None:
            check_definition(identity, read_bytes(service.path, 65536), stat.S_IMODE(service.path.stat().st_mode))
        return job is not None and (job.running if running else True)
    except (ServiceIdentityError, OSError, ValueError, ConfigError, subprocess.SubprocessError):
        raise ConfigError(_UNSAFE) from None


def _process_snapshot():
    result = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, timeout=10)
    if result.returncode:
        raise ValueError
    rows = {}
    for line in _text(result.stdout).splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows[int(parts[0])] = (int(parts[1]), parts[2])
    return rows


def _word(command, value):
    escaped = re.escape(str(value))
    return bool(re.search(r"(?:^|\s)(?:" + escaped + r'|"' + escaped + r'"|\x27' + escaped + r"\x27)(?:\s|$)", command))


def _desktop_argument(command, desktop):
    escaped = re.escape(str(desktop))
    return bool(re.search(r"(?:^|\s)--user-data-dir(?:=|\s)(?:" + escaped + r'|"' + escaped
                          + r'"|\x27' + escaped + r"\x27)(?:\s|$)", command))


def _official_process(command):
    match = re.match(r'^["\x27]?(.*?\.app/Contents/MacOS/[^\s"\x27]+)["\x27]?(?:\s|$)', command)
    if not match:
        return False
    try:
        from .codex_api import _mac_application
        executable = Path(match.group(1))
        _, expected, _ = _mac_application(executable.parents[2])
        return expected.resolve() == executable.resolve()
    except (ValueError, OSError, KeyError, IndexError, TypeError):
        return False


def target_processes(client_or_spec):
    """Return only matching API process IDs; never expose commands or values."""
    try:
        layout, _ = _layout(client_or_spec)
        rows = _process_snapshot()
        known, uncertain = set(), set()
        for pid, (_, command) in rows.items():
            if _desktop_argument(command, layout.support / "desktop"):
                (known if _official_process(command) else uncertain).add(pid)
            if (_word(command, layout.launcher / "Contents/MacOS/CodexAPI")
                    or _word(command, layout.support / "desktop.py")):
                known.add(pid)
        descendants = set(known)
        while True:
            added = {pid for pid, (parent, _) in rows.items() if parent in descendants} - descendants
            if not added:
                break
            descendants.update(added)
        unknown = bool(uncertain - descendants)
        descendants.update(uncertain)
        ancestors, current = set(), os.getpid()
        while current and current not in ancestors:
            ancestors.add(current)
            current = rows.get(current, (0, ""))[0]
        return ProcessStatus(tuple(sorted(descendants)), bool(ancestors & descendants), unknown)
    except Exception:
        return ProcessStatus(unknown=True)


def sessions_idle(client_or_spec):
    """Read bounded session event types only; unknown or active tasks block removal."""
    try:
        layout, _ = _layout(client_or_spec)
        return legacy._sessions_idle(layout.directory)
    except Exception:
        return False


def _launcher_artifacts(layout):
    raw = (layout.launcher / "Contents/Info.plist").read_bytes()
    info = plistlib.loads(raw)
    names = {"Contents/Info.plist", "Contents/MacOS/CodexAPI", "Contents/PkgInfo", ".DS_Store",
             "Contents/_CodeSignature/CodeResources"}
    icon = info.get("CFBundleIconFile")
    if isinstance(icon, str) and icon and Path(icon).name == icon:
        names.add("Contents/Resources/" + icon)
        if not Path(icon).suffix:
            names.add("Contents/Resources/" + icon + ".icns")
    directories = {"Contents", "Contents/MacOS", "Contents/Resources", "Contents/_CodeSignature"}
    artifacts, preserved = [], []
    pending = [layout.launcher]
    count = 0
    while pending:
        for path in pending.pop().iterdir():
            count += 1
            if count > 512:
                raise ConfigError(_UNSAFE)
            relative = str(path.relative_to(layout.launcher))
            if path.is_dir() and not path.is_symlink():
                if relative in directories:
                    pending.append(path)
                else:
                    preserved.append(path)
            elif relative in names:
                artifacts.append(path)
            else:
                preserved.append(path)
    # Concrete files leave unknown additions and mixed bundle parents in place.
    return artifacts, preserved


def _collect_data(layout, keep_history):
    from .codex_api_delete import _collect_desktop, _collect_profile, _protected, _read_json
    artifacts, preserved, sources = _collect_profile(layout.directory, keep_history)
    artifacts, preserved, sources = list(artifacts), list(preserved), set(sources)
    config = _read_json(layout.support / "config.json")
    if isinstance(config, dict) and isinstance(config.get("source_root"), str):
        source = Path(config["source_root"]).expanduser()
        if source.is_absolute():
            sources.add(source.absolute())
    if not keep_history:
        desktop, retained = _collect_desktop(layout.support / "desktop", tuple(sources))
        artifacts.extend(desktop)
        preserved.extend(retained)
    elif (layout.support / "desktop").exists():
        preserved.append(layout.support / "desktop")
    for name in (*legacy.FILES, ".cliproxyapi-import.lock"):
        path = layout.directory / name
        if path.exists() and not path.is_symlink() and path.is_file():
            if _protected(path, tuple(sources), (layout.directory,)):
                preserved.append(path)
            else:
                artifacts.append(path)
    return artifacts, preserved, sources


def prepare_delete(client, *, keep_history=False):
    try:
        layout, compatibility = _layout(client)
        service = _service_definition(layout)
        artifacts, preserved, sources = _collect_data(layout, keep_history)
        launcher, retained = _launcher_artifacts(layout)
        artifacts.extend(launcher)
        preserved.extend(retained)
        for name in _BACKEND:
            path = layout.support / name
            if path.exists() and not path.is_symlink() and path.is_file():
                artifacts.append(path)
        cache = layout.support / "__pycache__"
        if cache.is_dir() and not cache.is_symlink():
            for path in cache.iterdir():
                if path.is_file() and not path.is_symlink() and any(path.name.startswith(name[:-3] + ".cpython-") and path.suffix == ".pyc"
                    for name in _BACKEND if name.endswith(".py")):
                    artifacts.append(path)
                else:
                    preserved.append(path)
        known = {*_BACKEND, "profile", "desktop", "__pycache__"}
        preserved.extend(path for path in layout.support.iterdir() if path.name not in known)
        if service:
            artifacts.append(service.path)
            artifacts.extend(path for path in service.logs if path.is_file() and not path.is_symlink())
        safe, blocked = [], []
        from .codex_api_delete import _protected
        for path in artifacts:
            if _protected(path, tuple(sources), (layout.support, layout.launcher)):
                blocked.append(path)
            else:
                safe.append(path)
        preserved.extend(blocked)
        # The generic collector cannot recognize legacy-only state and logs.
        # Once verified here, those exact files belong to one side of the plan.
        safe_paths = set(safe)
        preserved_paths = set(preserved) - safe_paths
        status, idle = target_processes(client), sessions_idle(client)
        notes = []
        if status.self_hosting:
            notes.append("当前会话由待删除客户端承载，必须从其他入口执行最终删除。")
        if preserved_paths:
            notes.append("源码、共享资料和未知条目保留在原路径。")
        uncertain_service = False
        try:
            _job(service)
        except Exception:
            uncertain_service = True
            notes.append("专用后台当前归属或状态尚未确认。")
        return LegacyDeleteSpec(client, tuple(sorted(safe_paths)), tuple(sorted(preserved_paths)), tuple(sorted(sources)),
            bool(status.pids or status.self_hosting or status.unknown or not idle or uncertain_service), status.pids,
            tuple(notes), (layout.support, layout.launcher, *((service.path,) if service else ())),
            layout.support.parent, keep_history,
            layout, compatibility["before"], service)
    except ConfigError:
        raise
    except Exception:
        raise ConfigError(_UNSAFE) from None


def verify(spec):
    try:
        layout, compatibility = _layout(spec.client)
        if layout != spec._layout or not legacy._same_states(compatibility["before"], spec._compatibility):
            raise ConfigError(_CHANGED)
        service = _service_definition(layout)
        if service != spec._service:
            raise ConfigError(_CHANGED)
        status = target_processes(spec)
        if status.pids or status.self_hosting or status.unknown or not sessions_idle(spec):
            raise ConfigError(_RUNNING)
        _job(service)  # Both this exact loaded job and an unloaded job are valid.
    except ConfigError:
        raise
    except Exception:
        raise ConfigError(_UNSAFE) from None


@contextmanager
def service_pause(spec):
    """Unload only the verified idle job; engine rolls files back before errors."""
    verify(spec)
    service = spec._service
    loaded = _job(service)
    paused = False
    try:
        if loaded:
            paused = True
            if _launchctl("bootout", service.target).returncode:
                raise ConfigError("无法安全卸载原 API 专用后台，未继续删除。")
            deadline = time.monotonic() + 5
            while _job(service):
                if time.monotonic() >= deadline:
                    raise ConfigError("原 API 专用后台尚未停止，未继续删除。")
                time.sleep(.05)
        yield
    except BaseException:
        if paused:
            try:
                current = _service_definition(spec._layout)
                if current != service:
                    raise ValueError
                if not _job(service):
                    if _launchctl("bootstrap", "gui/" + str(os.getuid()), str(service.path)).returncode:
                        raise ValueError
                if not _job(service):
                    raise ValueError
                if _launchctl("kickstart", service.target).returncode:
                    raise ValueError
                deadline = time.monotonic() + 3
                while not _job(service, running=True):
                    if time.monotonic() >= deadline:
                        raise ValueError
                    time.sleep(.05)
            except Exception:
                raise ConfigError("删除未完成，已保留撤销资料；原 API 专用后台恢复尚未确认。") from None
        raise
