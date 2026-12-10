"""Standard-library-only source deployed beside the verified legacy runtime.

Keep the source embedded: frozen builds cannot rely on a loose Python source
file, and the old runtime must not import the configuration assistant's GUI.
"""

SOURCE = r'''from contextlib import contextmanager
from copy import deepcopy
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import stat
import time
import urllib.parse

OWNER = "cliproxyapi-config.legacy-overlay"
OVERLAY = "cliproxyapi-import-overlay.json"
LOCK = ".cliproxyapi-import.lock"
KEYS = {"cliproxyapi": "linux-manager-cliproxyapi.key", "magpie": "magpie-config.key"}
PRIVATE = frozenset({"model", "model_provider", "model_providers", "model_catalog_json",
    "profile", "profiles", "openai_base_url", "model_catalog_url", "sqlite_home", "log_dir",
    "forced_login_method", "forced_chatgpt_workspace_id", "model_reasoning_effort",
    "model_reasoning_summary", "model_verbosity", "model_context_window",
    "model_auto_compact_token_limit", "cli_auth_credentials_store"})

def private(path):
    return bool(path and (path[0] in PRIVATE or len(path) >= 3 and
        path[:2] == ("models", "new_thread") and path[2] in ("model", "reasoning_effort")))

@contextmanager
def profile_lock(profile, blocking=True):
    path = Path(profile) / LOCK
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("Invalid import lock")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)

def read_json(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Invalid overlay file")
    try:
        with path.open("rb") as stream:
            raw = stream.read(4 * 1024 * 1024 + 1)
    except FileNotFoundError:
        return None
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Oversized overlay")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Invalid overlay")
    return value

def validate_overlay(value, profile):
    if not isinstance(value, dict) or set(value) != {"owner", "version", "source",
            "provider_definition", "catalog", "model", "model_settings"}:
        raise ValueError("Invalid overlay")
    if value["owner"] != OWNER or type(value["version"]) is not int or value["version"] != 1 or value["source"] not in KEYS:
        raise ValueError("Unsupported overlay")
    provider = value["provider_definition"]
    allowed = {"name", "base_url", "wire_api", "auth", "request_max_retries", "stream_max_retries",
               "stream_idle_timeout_ms", "supports_websockets"}
    if not isinstance(provider, dict) or set(provider) - allowed or provider.get("wire_api") != "responses":
        raise ValueError("Invalid provider")
    if not isinstance(provider.get("name"), str) or not provider["name"] or len(provider["name"]) > 1024 or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in provider["name"]):
        raise ValueError("Invalid provider name")
    for name in allowed - {"name", "base_url", "wire_api", "auth"}:
        if name in provider and not (type(provider[name]) is bool if name == "supports_websockets" else type(provider[name]) is int and 0 <= provider[name] <= 2**31 - 1):
            raise ValueError("Invalid provider setting")
    address = provider.get("base_url", "")
    if not isinstance(address, str) or not address or len(address) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in address):
        raise ValueError("Invalid gateway")
    url = urllib.parse.urlsplit(address)
    try:
        loopback = url.hostname == "localhost" or ipaddress.ip_address(url.hostname or "").is_loopback
    except ValueError:
        loopback = False
    if (url.scheme != "https" and not (value["source"] == "magpie" and url.scheme == "http" and loopback) or not url.hostname
            or url.username or url.password or url.query or url.fragment or url.port == 0
            or not url.path.rstrip("/").endswith("/v1")):
        raise ValueError("Invalid gateway")
    if provider.get("auth") != {"command": "/bin/cat", "args": [str(Path(profile) / KEYS[value["source"]])]}:
        raise ValueError("Invalid credential reference")
    catalog = value["catalog"]
    rows = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2048:
        raise ValueError("Invalid catalog")
    names = []
    for row in rows:
        name = row.get("slug") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name or len(name) > 1024 or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in name) or name in names:
            raise ValueError("Invalid model")
        names.append(name)
    settings = value["model_settings"]
    allowed_settings = {"model_reasoning_effort", "model_reasoning_summary", "model_verbosity",
                        "model_context_window", "model_auto_compact_token_limit"}
    if value["model"] not in names or not isinstance(settings, dict) or set(settings) - allowed_settings:
        raise ValueError("Invalid default model")
    for name, setting in settings.items():
        if name in {"model_reasoning_effort", "model_reasoning_summary", "model_verbosity"}:
            valid = isinstance(setting, str) and 0 < len(setting) <= 64 and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in setting)
        else:
            valid = type(setting) is int and 0 <= setting <= 2**31 - 1
        if not valid:
            raise ValueError("Invalid model setting")
    selected = next(row for row in rows if row["slug"] == value["model"])
    if "model_reasoning_effort" in settings and settings["model_reasoning_effort"] not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
        raise ValueError("Unsupported reasoning effort")
    efforts = selected.get("supported_reasoning_levels", [])
    if "model_reasoning_effort" in settings and isinstance(efforts, list) and efforts:
        if settings["model_reasoning_effort"] not in [row.get("effort") for row in efforts if isinstance(row, dict)]:
            raise ValueError("Unsupported reasoning effort")
    return value

class Overlay:
    def __init__(self, support, profile, provider):
        self.support, self.profile = Path(support), Path(profile)
        self.default_provider = deepcopy(provider)
        self.active = False

    def run(self, shared, status, stop, load_catalog):
        next_catalog = 0.0
        initialized = False
        while not stop.is_set():
            try:
                with profile_lock(self.profile):
                    value = read_json(self.profile / OVERLAY)
                    if value is not None:
                        value = validate_overlay(value, self.profile)
                        key = self.profile / KEYS[value["source"]]
                        if key.is_symlink() or not key.is_file():
                            raise ValueError("Missing imported credential")
                        # Model/effort are deliberately not re-applied here:
                        # a later native menu choice belongs to the user.
                        shared.provider_definition = deepcopy(value["provider_definition"])
                        catalog = value["catalog"]
                        shared.update_catalog(catalog)
                        initialized, self.active = True, True
                        next_catalog = 0.0
                    else:
                        if self.active:
                            shared.provider_definition = deepcopy(self.default_provider)
                            initialized, self.active, next_catalog = False, False, 0.0
                        if time.monotonic() >= next_catalog:
                            catalog = load_catalog()
                            if initialized:
                                shared.update_catalog(catalog)
                            else:
                                shared.setup_initial(catalog)
                                initialized = True
                            next_catalog = time.monotonic() + 60
                    result = shared.sync_once() if initialized else {"status": "error"}
                    status["sync_error"] = ("configuration_" + result["status"]
                        if result.get("status") in {"error", "conflict"} else None)
                    status["model_count"] = len(catalog["models"])
                    status["profile_ready"] = initialized and (self.profile / "config.toml").is_file() and (self.profile / "models.json").is_file()
            except Exception:
                status["sync_error"] = "legacy_overlay_unavailable"
                status["profile_ready"] = False
                next_catalog = 0.0
            stop.wait(1)
'''


def implementation():
    """Load only our embedded, trusted source for adapter validation and tests."""
    namespace = {"__name__": "cliproxyapi_legacy_hook"}
    exec(compile(SOURCE, "<cliproxyapi-legacy-hook>", "exec"), namespace)
    return namespace
