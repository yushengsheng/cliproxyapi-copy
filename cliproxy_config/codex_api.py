"""Discover independent Codex API entries and create an owned local launcher."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import platform as host_platform
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

import tomlkit

from .client import configuration_directory
from .config import safe_path
from .crypto import ConfigError
from .codex_api_runtime import ProfileSync, _settings_lock, launch_lock

_OWNER = "cliproxyapi-config.codex-api"
_BUNDLE_ID = "local.cliproxyapi.codex-api"
_EXTERNAL_BUNDLE_ID = "local.codex.api-launcher"
_MAX_METADATA = 65536
_API_ICON = "CodexAPI.icns"


def _mac_icon_bytes(application):
    try:
        info = _metadata(Path(application) / "Contents/Info.plist", plist=True)
        name = info.get("CFBundleIconFile")
        if not isinstance(name, str) or not name or Path(name).name != name or name in (".", ".."):
            return None
        name = name if Path(name).suffix else name + ".icns"
        path = Path(application) / "Contents/Resources" / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
            return None
        raw = path.read_bytes()
        return raw if raw.startswith(b"icns") else None
    except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
        return None


def _add_owned_mac_icon(status):
    """Fill an absent icon without replacing a user-supplied icon or profile."""
    if not status.managed or status.manifest is None:
        return
    status = _require_api_client(status)
    value = _validate_manifest(status.manifest)
    path = status.launcher / "Contents/Info.plist"
    before = path.read_bytes()
    info = plistlib.loads(before)
    if (value['launcher'] != str(status.launcher) or value['directory'] != str(status.directory)
            or info.get('CFBundleIdentifier') != value.get('bundle_id', _BUNDLE_ID)
            or info.get('CFBundleExecutable') != 'launcher'
            or info.get('CLIProxyAPIConfigManifest') != str(status.manifest)):
        raise ConfigError("客户端入口身份已变化，未修改图标或其他应用。")
    if info.get("CFBundleIconFile") or info.get("CFBundleIconName"):
        return
    raw = _mac_icon_bytes(value["application"])
    if raw is None:
        return
    resources = status.launcher / "Contents/Resources"
    safe_path(resources)
    icon = resources / _API_ICON
    if icon.exists() or icon.is_symlink():
        return
    created_directory = not resources.exists()
    resources.mkdir(mode=0o700, exist_ok=True)
    info["CFBundleIconFile"] = _API_ICON
    written = plistlib.dumps(info)
    mode = stat.S_IMODE(path.stat().st_mode)
    created = False
    try:
        _new_file(icon, raw)
        created = True
        _replace_owned(path, written, before, mode)
    except Exception:
        try:
            if path.read_bytes() == written:
                _replace_owned(path, before, written, mode)
            current = plistlib.loads(path.read_bytes())
            if created and current.get("CFBundleIconFile") != _API_ICON and icon.read_bytes() == raw:
                icon.unlink()
            if created_directory:
                resources.rmdir()
        except (OSError, ValueError, ConfigError):
            pass
        raise


def _register_created_launcher(status, home, platform, environment):
    # Simulated homes must never populate the real user's system launcher.
    if (platform != "darwin" or sys.platform != "darwin"
            or Path(home).resolve() != Path.home().resolve()):
        return status
    try:
        _add_owned_mac_icon(status)
    except (OSError, ValueError, TypeError, ConfigError, plistlib.InvalidFileException):
        pass
    try:
        from .launcher_registration import register_macos_app
        _require_api_client(status)
        registered = register_macos_app(status.launcher)
    except (OSError, ValueError, TypeError, ConfigError, plistlib.InvalidFileException):
        registered = False
    note = ("系统应用入口已登记，可在启动台搜索客户端名称。" if registered else
            "入口已创建，但启动台登记未确认；可从应用程序目录打开。")
    return replace(status, notes=(*status.notes, note))


@dataclass(frozen=True)
class ClientStatus:
    directory: Path | None = None
    launcher: Path | None = None
    installed: bool = False
    available: bool = False
    notes: tuple[str, ...] = ()
    managed: bool = False
    manifest: Path | None = None
    legacy: bool = False
    name: str = ""
    client_id: str = ""


@dataclass(frozen=True)
class PreparedAPIImport:
    client: ClientStatus
    native: object = field(repr=False)

    @property
    def directory(self):
        return self.native.directory

    @property
    def plan(self):
        return self.native.plan

    @property
    def recovered(self):
        return self.native.recovered


@dataclass(frozen=True)
class PreparedAPIRestore:
    client: ClientStatus
    native: object = field(repr=False)

    @property
    def directory(self):
        return self.native.directory


def _metadata(path, *, plist=False):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_METADATA:
        raise ValueError
    with path.open("rb") as stream:
        raw = stream.read(_MAX_METADATA + 1)
    if len(raw) > _MAX_METADATA:
        raise ValueError
    value = plistlib.loads(raw) if plist else json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError
    return value


def _absolute(value):
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError
    return path


def _client_id(kind, path, instance=""):
    value = str(Path(path).resolve()) + "\0" + instance
    return kind + ":" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _client_name(value):
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or len(value) > 80 or value in {".", ".."}
            or value.endswith((".", " ")) or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF
                                                     or c in '/\\:*?"<>|' for c in value)
            or value.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *("COM" + str(i) for i in range(1, 10)),
                                               *("LPT" + str(i) for i in range(1, 10))}):
        raise ConfigError("客户端名称应为有效的简短文件名，不能包含路径或系统保留字符。")
    return value


def _locations(home, platform, environment):
    if platform == "darwin":
        support = home / "Library/Application Support/CLIProxyAPI-Config/Codex API"
        launcher = home / "Applications/Codex API.app"
    elif platform == "win32":
        local = Path(environment.get("LOCALAPPDATA") or home / "AppData/Local")
        support = local / "CLIProxyAPI-Config/Codex API"
        from .desktop_locations import windows_desktop
        launcher = windows_desktop(home, environment, platform) / "Codex API.vbs"
    else:
        raise ConfigError("独立 Codex API 入口仅支持 macOS 和 Windows。")
    return support, launcher


def _app_roots(home, environment):
    # Tests can supply isolated roots through the existing public environment arg.
    override = environment.get("CLIPROXY_CODEX_APPLICATIONS")
    return [Path(override)] if override else [Path("/Applications"), home / "Applications"]


def _mac_candidates(home, environment):
    found = []
    for root in _app_roots(home, environment):
        try:
            for entry in root.iterdir():
                if entry.suffix.lower() == ".app":
                    found.append(entry)
                elif entry.is_dir() and not entry.is_symlink() and not entry.name.startswith("."):
                    found.extend(entry.glob("*.app"))
        except OSError:
            pass
    if not environment.get("CLIPROXY_CODEX_APPLICATIONS") and sys.platform == "darwin":
        query = ' || '.join('kMDItemCFBundleIdentifier == "' + identifier + '"'
                            for identifier in ("com.openai.codex", _BUNDLE_ID + "*", _EXTERNAL_BUNDLE_ID))
        try:
            result = subprocess.run(["/usr/bin/mdfind", query], capture_output=True, text=True, timeout=3)
            if result.returncode == 0:
                found.extend(Path(line) for line in result.stdout.splitlines()[:128] if line.endswith(".app"))
        except (OSError, subprocess.SubprocessError):
            pass
    unique = {}
    for candidate in found:
        try:
            unique.setdefault(candidate.resolve(strict=True), candidate)
        except (OSError, RuntimeError):
            continue
    return list(unique.values())


def _validate_manifest(path):
    path = Path(path)
    safe_path(path)
    value = _metadata(path)
    if (value.get("owner") != _OWNER or type(value.get("version")) is not int
            or value["version"] not in (1, 2) or value.get("platform") not in ("darwin", "win32")):
        raise ValueError
    support = path.parent
    if value["version"] == 2:
        instance = value.get("instance_id")
        if (not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance)
                or support.name != instance or support.parent.name != "instances"
                or value.get("bundle_id") != _BUNDLE_ID + "." + instance):
            raise ValueError
        _client_name(value.get("name"))
    for key, expected in (("directory", support / "profile"), ("user_data", support / "desktop")):
        if _absolute(value[key]) != expected or expected.is_symlink():
            raise ValueError
    base = _absolute(value["base_directory"])
    family = support.parent.parent if value["version"] == 2 else support
    if (base.resolve() == (support / "profile").resolve() or _api_profile(base)
            or base.resolve() == (family / "profile").resolve()
            or base.name == "profile" and base.parent.parent.resolve() == (family / "instances").resolve()):
        raise ValueError
    _absolute(value["launcher"])
    _absolute(value["application"])
    _absolute(value["executable"])
    if value.get("cli_path") is not None:
        _absolute(value["cli_path"])
    return value


def _managed_status(manifest):
    value = _validate_manifest(manifest)
    launcher, directory = Path(value["launcher"]), Path(value["directory"])
    if value["platform"] == "darwin":
        info = _metadata(launcher / "Contents/Info.plist", plist=True)
        if (info.get("CFBundleIdentifier") != value.get("bundle_id", _BUNDLE_ID)
                or info.get("CFBundleExecutable") != "launcher"
                or info.get("CLIProxyAPIConfigManifest") != str(manifest)):
            raise ValueError
        executable = launcher / "Contents/MacOS/launcher"
    elif not launcher.is_file():
        raise ValueError
    else:
        executable = launcher
    if executable.is_symlink() or executable.stat().st_size > _MAX_METADATA:
        raise ValueError
    if hashlib.sha256(executable.read_bytes()).hexdigest() != value.get("launcher_sha256"):
        raise ValueError
    try:
        _installed_application(value)
        available = directory.is_dir()
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, plistlib.InvalidFileException):
        available = False
    notes = ["本工具管理的独立 API 入口；聊天和项目与原入口分开。"]
    if not available:
        notes.append("官方 Codex 已移动、更新安装目录或无法确认身份，请重新定位已安装的程序。")
    try:
        sync = _metadata(Path(manifest).parent / "sync-status.json")
        if sync.get("status") in ("conflict", "error"):
            notes.append("通用设置同步存在冲突或读取失败，原有值已保留，请处理后重试。")
    except (OSError, ValueError, TypeError):
        pass
    return ClientStatus(directory, launcher, True, available,
                        tuple(notes), True, Path(manifest), name=value.get("name", launcher.stem),
                        client_id=_client_id("managed", manifest, value.get("instance_id", "v1")))


def _legacy_module():
    from . import codex_legacy
    return codex_legacy


def _api_module():
    from . import codex_api_import
    return codex_api_import


def prepare_api_delete(client, *, keep_history=False):
    from .codex_api_delete import prepare_api_delete as prepare
    return prepare(client, keep_history=keep_history)


def preview_api_delete(prepared):
    from .codex_api_delete import preview_api_delete as preview
    return preview(prepared)


def commit_api_delete(prepared):
    from .codex_api_delete import commit_api_delete as commit
    return commit(prepared)


def _legacy_status(application):
    application = _absolute(str(application))
    if application.is_symlink() or application.suffix.lower() != ".app":
        raise ValueError
    info = _metadata(application / "Contents/Info.plist", plist=True)
    executable = application / "Contents/MacOS/CodexAPI"
    if (info.get("CFBundleIdentifier") != _EXTERNAL_BUNDLE_ID
            or info.get("CFBundleExecutable") != "CodexAPI"
            or executable.is_symlink() or not executable.is_file()):
        raise ValueError
    support = _absolute(info["CodexAPISupport"])
    directory = support / "profile"
    if (support.is_symlink() or directory.is_symlink() or not directory.is_dir()
            or (directory / "config.toml").is_symlink() or not (directory / "config.toml").is_file()):
        raise ValueError
    try:
        available = bool(_legacy_module().supported(application, directory))
    except (ImportError, OSError, ValueError, TypeError, KeyError, ConfigError):
        available = False
    notes = (("已发现原有 Codex API 入口；导入将更新此入口的持久模型配置，保留聊天和项目。",)
             if available else ("已发现原有 Codex API 入口，其后台会管理并覆盖模型配置。",
                "尚不能安全适配此入口；可创建独立受管入口，已有程序和数据保持不变。"))
    return ClientStatus(directory, application, True, available, notes, legacy=True, name=application.stem,
                        client_id=_client_id("legacy", application, str(directory.resolve())))


def _sort_clients(clients):
    counts = {}
    for client in clients:
        counts[client.name.casefold()] = counts.get(client.name.casefold(), 0) + 1
    clients = [replace(client, name=client.name + " · " + client.client_id.split(":")[-1][:6])
               if counts[client.name.casefold()] > 1 else client for client in clients]
    def order(client):
        natural = tuple((1, int(part)) if part.isdigit() else (0, part.casefold())
                        for part in re.split(r"(\d+)", client.name))
        return natural, client.client_id
    return tuple(sorted(clients, key=order))


def list_codex_api_clients(*, home=None, platform=None, environment=None):
    """List recognized entries using metadata only, including unavailable ones."""
    home = Path(home or Path.home()).absolute()
    platform, environment = platform or sys.platform, os.environ if environment is None else environment
    try:
        support, expected = _locations(home, platform, environment)
    except ConfigError:
        return ()
    manifests = {}
    candidates = []
    root_manifest = support / "client.json"
    if root_manifest.exists() or root_manifest.is_symlink():
        manifests[root_manifest] = None
    instances = support / "instances"
    if instances.is_dir() and not instances.is_symlink():
        for folder in sorted(instances.iterdir()):
            manifest = folder / "client.json"
            if not folder.is_symlink() and folder.is_dir() and (manifest.exists() or manifest.is_symlink()):
                manifests[manifest] = None
    if platform == "darwin":
        for application in _mac_candidates(home, environment):
            try:
                info = _metadata(application / "Contents/Info.plist", plist=True)
                identifier = info.get("CFBundleIdentifier", "")
                if identifier == _EXTERNAL_BUNDLE_ID:
                    candidates.append(_legacy_status(application))
                elif isinstance(identifier, str) and (identifier == _BUNDLE_ID or identifier.startswith(_BUNDLE_ID + ".")):
                    manifests.setdefault(_absolute(info["CLIProxyAPIConfigManifest"]), application)
            except (OSError, ValueError, TypeError, KeyError, ConfigError, plistlib.InvalidFileException):
                continue
    elif platform == "win32":
        desktop = expected.parent
        if desktop.is_dir():
            for launcher in desktop.glob("*.vbs"):
                try:
                    if launcher.is_symlink() or launcher.stat().st_size > _MAX_METADATA:
                        continue
                    first = launcher.read_text(encoding="utf-16").splitlines()[0]
                    marker = "' CLIProxyAPIConfigManifest: "
                    if not first.startswith(marker):
                        continue
                    manifest = _absolute(json.loads(first[len(marker):]))
                    if manifest != root_manifest and not (manifest.parent.parent == instances and manifest.name == "client.json"):
                        continue
                    manifests.setdefault(manifest, launcher)
                except (OSError, ValueError, TypeError, IndexError, UnicodeError):
                    continue
    for manifest, discovered_launcher in manifests.items():
        try:
            client = _managed_status(manifest)
            if discovered_launcher is not None and client.launcher != discovered_launcher:
                continue
            candidates.append(client)
        except (OSError, ValueError, TypeError, KeyError, ConfigError, plistlib.InvalidFileException):
            instance = manifest.parent.name if re.fullmatch(r"[0-9a-f]{32}", manifest.parent.name) else "v1"
            launcher, label, managed = discovered_launcher, "无法识别的 API 入口", False
            try:
                value = _validate_manifest(manifest)
                launcher = Path(value["launcher"])
                label, managed = value.get("name", launcher.stem), True
            except (OSError, ValueError, TypeError, KeyError, ConfigError, plistlib.InvalidFileException):
                if launcher is not None:
                    label = launcher.stem
            candidates.append(ClientStatus(installed=True, manifest=manifest, managed=managed,
                directory=manifest.parent / "profile", launcher=launcher, name=label,
                client_id=_client_id("managed", manifest, instance),
                notes=("API 入口记录无法安全识别，未执行或修改该入口。",)))
    from .codex_api_delete import was_removed_entry
    if not candidates and (expected.exists() or expected.is_symlink()) and not was_removed_entry(expected, support):
        candidates.append(ClientStatus(launcher=expected, installed=True, name=expected.stem,
            client_id=_client_id("unknown", expected), notes=("存在同名入口，无法确认其配置位置；未执行或覆盖。",)))
    unique = {client.client_id: client for client in candidates}
    return _sort_clients(unique.values())


def discover_codex_api(*, home=None, platform=None, environment=None):
    """Compatibility discovery; multiple entries always require explicit choice."""
    clients = list_codex_api_clients(home=home, platform=platform, environment=environment)
    legacy = [client for client in clients if client.legacy]
    supported = [client for client in legacy if client.available]
    if len(supported) == 1:
        return supported[0]
    if len(legacy) == 1:
        return legacy[0]
    if len(clients) == 1:
        return clients[0]
    if clients:
        return ClientStatus(installed=True, notes=("发现多个 API 客户端，请明确选择要使用的入口。",))
    return ClientStatus(notes=("未发现独立 Codex API 入口；可基于已安装的 Codex 创建。",))


def refresh_api_client(client: ClientStatus) -> ClientStatus:
    """Recheck only the selected entry; never substitute another discovered one."""
    try:
        if not isinstance(client, ClientStatus) or not client.installed or client.directory is None or client.launcher is None:
            raise ValueError
        if client.legacy and not client.managed and client.manifest is None:
            current = _legacy_status(client.launcher)
        elif client.managed and not client.legacy and client.manifest is not None:
            current = _managed_status(client.manifest)
        else:
            raise ValueError
        if (current.launcher != client.launcher or current.directory != client.directory
                or current.managed != client.managed or current.legacy != client.legacy
                or current.manifest != client.manifest or client.client_id and current.client_id != client.client_id):
            raise ValueError
        return replace(current, name=client.name or current.name)
    except (OSError, ValueError, TypeError, KeyError, ConfigError, plistlib.InvalidFileException):
        if not isinstance(client, ClientStatus):
            return ClientStatus(notes=("所选 API 入口无效，请重新选择。",))
        return replace(client, available=False, notes=("所选 API 入口已变化或无法确认身份，请重新选择；未切换到其他入口。",))


def _require_api_client(client):
    current = refresh_api_client(client)
    if not current.available:
        raise ConfigError("所选 API 入口不可用或身份已变化，请重新发现并选择此入口。")
    return current


def prepare_api_import(client, payload):
    client = _require_api_client(client)
    native = (_legacy_module().prepare_import(client, payload) if client.legacy
              else _api_module().prepare_import(client.directory, payload))
    return PreparedAPIImport(client, native)


def _prepared_client(prepared, expected_type):
    if not isinstance(prepared, expected_type):
        raise ConfigError("API 导入或恢复的准备结果无效，请重新操作。")
    client = _require_api_client(prepared.client)
    if Path(prepared.directory).absolute() != client.directory:
        raise ConfigError("API 准备结果与已选择入口不一致，请重新操作。")
    return client


def commit_api_import(prepared, password=None, *, backup=True, backup_path=None):
    client = _prepared_client(prepared, PreparedAPIImport)
    if backup:
        _check_api_backup(client, backup_path)
    if client.legacy:
        return _legacy_module().commit_import(prepared.native, password, backup=backup, backup_path=backup_path)
    base = Path(_validate_manifest(client.manifest)["base_directory"])
    with _settings_lock(base):
        _prepared_client(prepared, PreparedAPIImport)
        if Path(_validate_manifest(client.manifest)["base_directory"]) != base:
            raise ConfigError("所选客户端的共享源在等待期间发生变化，请重新准备。")
        return _api_module().commit_import(prepared.native, password, backup=backup, backup_path=backup_path)


def preview_api_client(client, payload):
    client = _require_api_client(client)
    return (_legacy_module().preview(client, payload) if client.legacy
            else _api_module().preview(client.directory, payload))


def validate_api_client(client):
    client = _require_api_client(client)
    if client.legacy:
        _legacy_module().validate(client)
    else:
        _api_module().validate(client.directory)


def prepare_api_restore(client, content, password=None):
    client = _require_api_client(client)
    native = (_legacy_module().prepare_restore(client, content, password) if client.legacy
              else _api_module().prepare_restore(client.directory, content, password))
    return PreparedAPIRestore(client, native)


def commit_api_restore(prepared, password=None, *, backup_path=None):
    client = _prepared_client(prepared, PreparedAPIRestore)
    _check_api_backup(client, backup_path)
    if client.legacy:
        return _legacy_module().commit_restore(prepared.native, password, backup_path=backup_path)
    base = Path(_validate_manifest(client.manifest)["base_directory"])
    with _settings_lock(base):
        _prepared_client(prepared, PreparedAPIRestore)
        if Path(_validate_manifest(client.manifest)["base_directory"]) != base:
            raise ConfigError("所选客户端的共享源在等待期间发生变化，请重新准备。")
        return _api_module().commit_restore(prepared.native, password, backup_path=backup_path)


def validate_api_login(client, mode):
    client = _require_api_client(client)
    return (_legacy_module().validate_login(client, mode) if client.legacy
            else _api_module().validate_login(client.directory, mode))


def switch_api_login(client, mode, password=None, *, backup=True, backup_path=None):
    client = _require_api_client(client)
    if backup:
        _check_api_backup(client, backup_path)
    if client.legacy:
        return _legacy_module().switch_login(client, mode, password, backup=backup, backup_path=backup_path)
    return _api_module().switch_login(client.directory, mode, password, backup=backup, backup_path=backup_path)


def api_protected_files(client):
    client = _require_api_client(client)
    paths = {Path(path) for path in (_legacy_module().protected_files(client) if client.legacy
                                    else _api_module().protected_files(client.directory))}
    if not client.legacy:
        value = _validate_manifest(client.manifest)
        paths.update((client.manifest, client.launcher, client.manifest.parent / "launch.lock",
                      Path(value["base_directory"]) / ".codex-api-shared-settings.lock"))
        if client.launcher.suffix.lower() == ".app":
            paths.update((client.launcher / "Contents/Info.plist", client.launcher / "Contents/MacOS/launcher"))
    if not client.legacy and client.launcher.suffix.lower() == ".app":
        paths.add(client.launcher / "Contents/Resources" / _API_ICON)
        info = _metadata(client.launcher / "Contents/Info.plist", plist=True)
        icon = info.get("CFBundleIconFile")
        if isinstance(icon, str) and icon and Path(icon).name == icon and icon not in (".", ".."):
            paths.add(client.launcher / "Contents/Resources" / icon)
            if not Path(icon).suffix:
                paths.add(client.launcher / "Contents/Resources" / (icon + ".icns"))
    if any(not path.is_absolute() for path in paths):
        raise ConfigError("API 入口的保护路径无效，未继续操作。")
    return paths


def _check_api_backup(client, backup_path):
    if backup_path is not None and Path(backup_path).expanduser().absolute().resolve() in {
            path.resolve() for path in api_protected_files(client)}:
        raise ConfigError("备份不能覆盖所选 API 客户端的配置、启动入口或同步锁。")


def _mac_application(path):
    path = Path(path).expanduser().resolve(strict=True)
    info = _metadata(path / "Contents/Info.plist", plist=True)
    name = info.get("CFBundleExecutable")
    if (path.suffix.lower() != ".app" or info.get("CFBundleIdentifier") != "com.openai.codex"
            or not isinstance(name, str) or Path(name).name != name):
        raise ValueError
    executable = path / "Contents/MacOS" / name
    if not executable.is_file():
        raise ValueError
    cli = next((p for p in (path / "Contents/Resources/codex-cli/bin/codex",
                            path / "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
                            path / "Contents/Resources/codex") if p.is_file()), None)
    if cli is None:
        raise ValueError
    return path, executable, cli


def _windows_application(path):
    path = Path(path).expanduser().resolve(strict=True)
    if not path.is_file() or path.name.lower() != "codex.exe":
        raise ValueError
    literal = str(path).replace("'", "''")
    code = "$v=[Diagnostics.FileVersionInfo]::GetVersionInfo('" + literal + "');@{product=$v.ProductName;company=$v.CompanyName}|ConvertTo-Json -Compress"
    import base64
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                             base64.b64encode(code.encode("utf-16le")).decode("ascii")],
                            capture_output=True, text=True, timeout=10)
    metadata = json.loads(result.stdout) if result.returncode == 0 else {}
    if str(metadata.get("product", "")).lower() != "codex" or "openai" not in str(metadata.get("company", "")).lower():
        raise ValueError
    cli = next((p for p in (path.parent / "resources/codex-cli/bin/codex.exe",
                            path.parent / "resources/codex-cli/codex.exe", path.parent / "resources/codex.exe")
                if p.is_file()), None)
    if cli is None:
        raise ValueError
    return path.parent, path, cli


def _installed_application(value):
    # Re-parse the official bundle after every update. Manifest executable and
    # CLI fields are informational and are never treated as executable authority.
    if value["platform"] == "darwin":
        return _mac_application(Path(value["application"]))
    return _windows_application(Path(value["application"]) / "Codex.exe")


def _official_application(home, platform, environment, application=None):
    if platform == "darwin":
        candidates = [Path(application)] if application is not None else _mac_candidates(home, environment)
        resolve = _mac_application
    else:
        resolve = _windows_application
        local = Path(environment.get("LOCALAPPDATA") or home / "AppData/Local")
        candidates = [Path(application)] if application is not None else [
            local / "Programs/Codex/Codex.exe", local / "Programs/OpenAI/Codex/Codex.exe",
            Path(environment.get("ProgramFiles") or "C:/Program Files") / "Codex/Codex.exe",
        ]
        if application is None and sys.platform == "win32":
            code = "Get-AppxPackage '*Codex*' | ForEach-Object { Join-Path $_.InstallLocation 'app/Codex.exe'; Join-Path $_.InstallLocation 'Codex.exe' }"
            try:
                found = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", code],
                                       capture_output=True, text=True, timeout=10)
                if found.returncode == 0:
                    candidates.extend(Path(line) for line in found.stdout.splitlines()[:64] if line.strip())
            except (OSError, subprocess.SubprocessError):
                pass
    matches, installed = {}, {}
    roots = _app_roots(home, environment) if platform == "darwin" and application is None else []
    for candidate in candidates:
        try:
            result = resolve(candidate)
            identity = result[1].resolve()
            matches.setdefault(identity, result)
            if any(result[0].is_relative_to(root.resolve()) for root in roots):
                installed.setdefault(identity, result)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, plistlib.InvalidFileException):
            pass
    # Spotlight also lists mounted installers and backup copies. They are a
    # fallback only when the configured installation roots have no valid app.
    matches = installed or matches
    if len(matches) == 1:
        return next(iter(matches.values()))
    if len(matches) > 1:
        raise ConfigError("发现多个官方 Codex 程序，请明确选择要使用的本体，避免配置错误版本。")
    raise ConfigError("未发现可用的官方 Codex 桌面程序及内置 CLI，请选择已安装的程序；本工具不会下载安装。")


def _runtime_command():
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).absolute())]
    executable = Path(sys.executable).absolute()
    if sys.platform == "win32" and executable.with_name("pythonw.exe").is_file():
        executable = executable.with_name("pythonw.exe")
    return [str(executable), str(Path(__file__).resolve().parents[1] / "launch.py")]


def _new_file(path, raw, mode=0o600):
    created = False
    try:
        with Path(path).open("xb") as stream:
            created = True
            stream.write(raw)
        os.chmod(path, mode)
    except Exception:
        if created:
            Path(path).unlink(missing_ok=True)
        raise


def _launcher_bytes(manifest, platform):
    command = [*_runtime_command(), "--codex-api-launch", str(manifest)]
    if platform == "darwin":
        # Match the existing source launcher: Finder can run shell bundles under
        # Rosetta while the active Python environment has native-only wheels.
        command = ["/usr/bin/arch", "-" + host_platform.machine(), *command]
        return ("#!/bin/sh\nexec " + shlex.join(command) + "\n").encode("utf-8")
    def vb(value):
        return '"' + value.replace('"', '""') + '"'
    body = "' CLIProxyAPIConfigManifest: " + json.dumps(str(manifest), ensure_ascii=False) + "\r\n"
    body += 'Set app = CreateObject("Shell.Application")\r\napp.ShellExecute ' + vb(command[0]) + ", " + vb(subprocess.list2cmdline(command[1:])) + ', "", "open", 0\r\n'
    return body.encode("utf-16")


def _replace_owned(path, raw, expected, mode):
    if path.is_symlink() or path.read_bytes() != expected:
        raise ConfigError("独立入口正在被其他程序修改，已停止更新。")
    descriptor, name = tempfile.mkstemp(prefix=".codex-api-update-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, mode)
        if path.is_symlink() or path.read_bytes() != expected:
            raise ConfigError("独立入口正在被其他程序修改，已停止更新。")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _refresh_managed(status, home, platform, environment, application, base_directory):
    """Refresh only an intact owned bootstrap; preserve all profile/user data."""
    manifest = status.manifest
    value = _validate_manifest(manifest)
    current = _managed_status(manifest)
    if (value["platform"] != platform or current.launcher != status.launcher
            or current.directory != status.directory or status.client_id and current.client_id != status.client_id):
        raise ConfigError("所选客户端身份已变化，未更新其他入口。")
    if base_directory is not None and Path(base_directory).resolve() != Path(value["base_directory"]).resolve():
        raise ConfigError("已有独立入口的共享源目录保持不变；请勿将 API 目录当作原客户端目录。")
    if application is not None:
        installed = _official_application(home, platform, environment, application)
    else:
        try:
            installed = _installed_application(value)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, plistlib.InvalidFileException):
            installed = _official_application(home, platform, environment)
    app, executable, cli = installed
    launcher = Path(value["launcher"])
    bootstrap = launcher / "Contents/MacOS/launcher" if platform == "darwin" else launcher
    before_manifest, before_bootstrap = manifest.read_bytes(), bootstrap.read_bytes()
    if json.loads(before_manifest) != value or hashlib.sha256(before_bootstrap).hexdigest() != value["launcher_sha256"]:
        raise ConfigError("独立入口正在被其他程序修改，已停止更新。")
    launcher_raw = _launcher_bytes(manifest, platform)
    value.update(application=str(app), executable=str(executable), cli_path=str(cli),
                 launcher_sha256=hashlib.sha256(launcher_raw).hexdigest())
    manifest_raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if before_manifest == manifest_raw and before_bootstrap == launcher_raw:
        return _managed_status(manifest)
    try:
        _replace_owned(bootstrap, launcher_raw, before_bootstrap, 0o700 if platform == "darwin" else 0o600)
        _replace_owned(manifest, manifest_raw, before_manifest, 0o600)
    except Exception:
        # A write may have completed before its caller observed an error. Restore
        # only bytes still exactly equal to this attempted update.
        for target, old, written, mode in ((manifest, before_manifest, manifest_raw, 0o600),
                (bootstrap, before_bootstrap, launcher_raw, 0o700 if platform == "darwin" else 0o600)):
            try:
                if old != written and target.read_bytes() == written:
                    _replace_owned(target, old, written, mode)
            except (OSError, ConfigError):
                pass
        raise ConfigError("更新独立入口失败；已有配置、模型和聊天数据均保留，请检查入口后重试。") from None
    return _managed_status(manifest)


def _base_for_client(home, platform, environment, base_directory, clients):
    base = (Path(base_directory).expanduser() if base_directory is not None
            else configuration_directory(home, environment))
    if not base.is_absolute() or any(ord(c) < 32 for c in str(base)):
        raise ConfigError("原客户端配置目录必须是有效的绝对路径。")
    profiles = {client.directory.resolve(): client for client in clients if client.directory is not None}
    if base.resolve() in profiles:
        current = profiles[base.resolve()]
        if base_directory is not None or not current.managed or current.manifest is None:
            raise ConfigError("共享源必须是原 ChatGPT 配置目录，不能使用任何 API 客户端的配置目录。")
        base = Path(_validate_manifest(current.manifest)["base_directory"])
    root, _ = _locations(home, platform, environment)
    if (_api_profile(base) or base.resolve() == (root / "profile").resolve()
            or base.name == "profile" and base.parent.parent.resolve() == (root / "instances").resolve()):
        raise ConfigError("共享源必须是原 ChatGPT 配置目录，不能使用任何 API 客户端的配置目录。")
    return base


def _api_profile(path):
    path = Path(path).resolve()
    if path.name != "profile":
        return False
    manifest = path.parent / "client.json"
    if manifest.exists() or manifest.is_symlink():
        try:
            value = _metadata(manifest)
            if value.get("owner") == _OWNER and value.get("directory") == str(path):
                return True
        except (OSError, ValueError, TypeError):
            return True
    return (path.parent / "runtime.py").is_file() and (path.parent / "profile_sync.py").is_file()


def create_codex_api(*, home=None, platform=None, environment=None, application=None, base_directory=None,
                     name=None, new_instance=False, client=None):
    home = Path(home or Path.home()).absolute()
    platform, environment = platform or sys.platform, os.environ if environment is None else environment
    root, default_launcher = _locations(home, platform, environment)
    if client is not None:
        if new_instance or name is not None:
            raise ConfigError("刷新已有客户端时不能同时创建或更名。")
        current = refresh_api_client(client)
        if not current.managed or current.legacy or current.manifest is None:
            raise ConfigError("所选入口不是可重新定位本体的受管客户端，未切换到其他入口。")
        try:
            refreshed = _refresh_managed(current, home, platform, environment, application, base_directory)
        except ConfigError:
            raise
        except Exception:
            raise ConfigError("无法安全更新所选客户端；未修改其他入口。") from None
        return _register_created_launcher(refreshed, home, platform, environment)
    if name is not None and not new_instance:
        raise ConfigError("自定义名称只用于新建独立客户端。")
    manifest = root / "client.json"
    if not new_instance and (manifest.exists() or manifest.is_symlink()):
        try:
            refreshed = _refresh_managed(_managed_status(manifest), home, platform, environment, application, base_directory)
        except ConfigError:
            raise
        except Exception:
            raise ConfigError("无法安全更新已有入口；配置和聊天数据均保留，请重新发现后重试。") from None
        return _register_created_launcher(refreshed, home, platform, environment)
    clients = list_codex_api_clients(home=home, platform=platform, environment=environment)
    base = _base_for_client(home, platform, environment, base_directory, clients)
    app, executable, cli = _official_application(home, platform, environment, application)
    if new_instance:
        existing = {entry.launcher.stem.casefold() for entry in clients if entry.launcher is not None}
        occupied = ({entry.name.casefold() for entry in default_launcher.parent.iterdir()}
                    if default_launcher.parent.is_dir() else set())
        if name is None:
            number = 1
            while ("Codex API" + str(number)).casefold() in existing or any(
                    ("Codex API" + str(number) + suffix).casefold() in occupied
                    for suffix in (".app", ".vbs")):
                number += 1
            label = "Codex API" + str(number)
        else:
            label = _client_name(name)
            if (label.casefold() in existing or (label + default_launcher.suffix).casefold() in occupied):
                raise ConfigError("客户端名称已被占用，请换一个名称。")
        launcher = default_launcher.with_name(label + default_launcher.suffix)
        identifier = uuid.uuid4().hex
        support = root / "instances" / identifier
    else:
        label = "Codex API"
        support, launcher = root, default_launcher
        if clients:
            launcher = launcher.with_name("Codex API（配置助手）" + launcher.suffix)
            label = launcher.stem
        identifier = None
    if launcher.exists() or launcher.is_symlink():
        raise ConfigError("要创建的独立入口名称已被占用，未覆盖任何已有入口。")
    if support.exists() or support.is_symlink():
        raise ConfigError("独立入口目录已存在且不属于本次创建，未覆盖已有内容。")
    if new_instance and (root.is_symlink() or (root / "instances").is_symlink()):
        raise ConfigError("客户端实例目录无法安全使用，未写入文件。")
    safe_path(support)
    safe_path(launcher)
    root_existed, instances_existed = root.exists(), (root / "instances").exists()
    support.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    launcher.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    created_support = created_launcher = False
    try:
        support.mkdir(mode=0o700)
        created_support = True
        (support / "desktop").mkdir(mode=0o700)
        shared = ProfileSync(support, base, support / "profile", platform=platform)
        status = shared.initialize()
        if status["status"] != "ok":
            raise ConfigError("无法安全共享现有技能或通用配置，未创建客户端入口。")
        manifest = support / "client.json"
        launcher_raw = _launcher_bytes(manifest, platform)
        document = {"version": 2 if new_instance else 1, "owner": _OWNER, "platform": platform, "launcher": str(launcher),
                    "application": str(app), "executable": str(executable), "cli_path": str(cli),
                    "directory": str(support / "profile"), "user_data": str(support / "desktop"),
                    "base_directory": str(base), "launcher_sha256": hashlib.sha256(launcher_raw).hexdigest()}
        if new_instance:
            document.update(instance_id=identifier, name=label, bundle_id=_BUNDLE_ID + "." + identifier)
        _new_file(manifest, (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        if platform == "darwin":
            launcher.mkdir(mode=0o700)
            created_launcher = True
            contents = launcher / "Contents"
            (contents / "MacOS").mkdir(parents=True)
            info = {"CFBundleIdentifier": document.get("bundle_id", _BUNDLE_ID), "CFBundleName": label,
                    "CFBundleDisplayName": label, "CFBundleExecutable": "launcher", "CFBundlePackageType": "APPL",
                    "CFBundleVersion": "1", "CLIProxyAPIConfigManifest": str(manifest)}
            icon = _mac_icon_bytes(app)
            if icon is not None:
                (contents / "Resources").mkdir(mode=0o700)
                _new_file(contents / "Resources" / _API_ICON, icon)
                info["CFBundleIconFile"] = _API_ICON
            _new_file(contents / "Info.plist", plistlib.dumps(info))
            _new_file(contents / "MacOS/launcher", launcher_raw, 0o700)
        else:
            _new_file(launcher, launcher_raw)
            created_launcher = True
        status = _managed_status(manifest)
    except Exception:
        if created_launcher:
            if platform == "darwin":
                shutil.rmtree(launcher)
            else:
                launcher.unlink(missing_ok=True)
        if created_support:
            shutil.rmtree(support)
        if new_instance:
            for folder, existed in ((root / "instances", instances_existed), (root, root_existed)):
                if not existed:
                    try:
                        folder.rmdir()
                    except OSError:
                        pass
        raise ConfigError("创建独立入口失败，已撤回本次新建内容；请检查目录权限及现有配置。") from None
    return _register_created_launcher(status, home, platform, environment)


def launch_codex_api(status: ClientStatus):
    status = _require_api_client(status)
    try:
        if status.launcher.suffix.lower() == ".app":
            subprocess.run(["/usr/bin/open", str(status.launcher)], capture_output=True, timeout=10, check=True)
        elif status.launcher.suffix.lower() == ".vbs":
            subprocess.Popen(["wscript.exe", str(status.launcher)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            raise ConfigError("客户端入口格式不受支持。")
    except (OSError, subprocess.SubprocessError):
        raise ConfigError("无法打开独立 API 入口，请检查程序位置及系统权限。") from None


def _launch_environment(value, current):
    # Agent, app-server and provider variables inherited from a running chat
    # could accidentally reconnect the new desktop to that chat's backend.
    allowed = {"HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SHELL",
               "SystemRoot", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
               "ProgramFiles", "ProgramFiles(x86)", "ComSpec", "__CF_USER_TEXT_ENCODING", "SSH_AUTH_SOCK"}
    allowed = {key.upper() for key in allowed}
    environment = {key: child for key, child in current.items() if key.upper() in allowed}
    environment["CODEX_HOME"] = value["directory"]
    environment["CODEX_ELECTRON_USER_DATA_PATH"] = value["user_data"]
    environment["CODEX_CLI_PATH"] = value["cli_path"]
    environment["CODEX_APP_SERVER_FORCE_CLI"] = "1"
    return environment


def run_managed_client(manifest_path):
    """Supervise only the instance we start, without installing any service."""
    try:
        path = Path(manifest_path)
        value = _validate_manifest(path)
        if value["platform"] != sys.platform:
            raise ConfigError("此客户端入口不适用于当前系统。")
        status = _managed_status(path)
        if not status.available:
            raise ConfigError("原 Codex 程序已移动或卸载，请重新定位。")
        app, executable, cli = _installed_application(value)
        value = dict(value, application=str(app), executable=str(executable), cli_path=str(cli))
        with launch_lock(path.parent, value["platform"]):
            profile = Path(value["directory"])
            config = tomlkit.parse((profile / "config.toml").read_text(encoding="utf-8"))
            provider = config.get("model_provider")
            if not provider or provider == "openai" or provider not in config.get("model_providers", {}):
                raise ConfigError("请先向独立 API 客户端导入模型，再打开此入口。")
            shared = ProfileSync(path.parent, Path(value["base_directory"]), profile, platform=value["platform"])
            result = shared.sync_once()
            if result["status"] != "ok":
                raise ConfigError("通用配置存在冲突或无法同步，请先处理同步问题。")
            process = subprocess.Popen([value["executable"], "--user-data-dir=" + value["user_data"]],
                env=_launch_environment(value, os.environ), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                time.sleep(1)
                if process.poll() is not None:
                    raise ConfigError("独立客户端未保持运行，请核对 Codex 版本的隔离启动兼容性。")
                last_status = None
                while process.poll() is None:
                    result = shared.sync_once()
                    if result["status"] != last_status:
                        # The status file is optional: inability to write it must
                        # not release the lock and orphan a live API instance.
                        status_path = path.parent / "sync-status.json"
                        raw = json.dumps({"status": result["status"], "counts": result["counts"]}).encode("utf-8")
                        try:
                            if status_path.exists():
                                _replace_owned(status_path, raw, status_path.read_bytes(), 0o600)
                            else:
                                _new_file(status_path, raw)
                        except (OSError, ConfigError):
                            pass
                        last_status = result["status"]
                    time.sleep(1)
            except BaseException:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                raise
    except ConfigError:
        raise
    except Exception:
        raise ConfigError("无法启动独立 API 客户端，未修改原客户端入口。") from None
