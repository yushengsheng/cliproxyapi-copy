"""Pure ownership checks for a launchd definition and its loaded job."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import plistlib
import re


class ServiceIdentityError(ValueError):
    """Fixed category only: never include launchd output or definition values."""


@dataclass(frozen=True, repr=False)
class ServiceIdentity:
    path: Path
    arguments: tuple[str, ...]
    raw: bytes = field(repr=False)
    mode: int | None = None


@dataclass(frozen=True, repr=False)
class LoadedJob:
    running: bool
    pid: int | None


def service_identity(path, raw, *, label, runtime_script, mode=None):
    try:
        path = Path(path)
        if not path.is_absolute() or not isinstance(raw, bytes) or len(raw) > 65536:
            raise ValueError
        value = plistlib.loads(raw)
        arguments = value.get("ProgramArguments")
        if (value.get("Label") != label or not isinstance(arguments, list) or len(arguments) != 2
                or any(not isinstance(arg, str) or not arg or any(ord(c) < 32 for c in arg) for arg in arguments)
                or arguments[1] != str(runtime_script) or not Path(arguments[0]).is_absolute()
                or mode is not None and (type(mode) is not int or mode & ~0o777)):
            raise ValueError
        return ServiceIdentity(path, tuple(arguments), raw, mode)
    except (ValueError, TypeError, KeyError, AttributeError, plistlib.InvalidFileException):
        raise ServiceIdentityError("后台定义无法确认。") from None


def check_definition(identity, raw, mode):
    if raw != identity.raw or identity.mode is not None and mode != identity.mode:
        raise ServiceIdentityError("后台定义已变化。")


def _text(value):
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value or "")


def owned_job(result, identity):
    """Return None only for an explicitly absent job; reject foreign/unknown jobs."""
    raw, error = _text(result.stdout), _text(getattr(result, "stderr", ""))
    if len(raw) + len(error) > 1024 * 1024:
        raise ServiceIdentityError("后台状态无法确认。")
    if result.returncode:
        message = (raw + error).lower()
        if "could not find service" in message or "could not find specified service" in message:
            return None
        raise ServiceIdentityError("后台状态无法确认。")
    if identity is None:
        raise ServiceIdentityError("后台归属无法确认。")
    values = {}
    for name in ("path", "program"):
        matches = re.findall(r"(?m)^\s*" + name + r" = (.+?)\s*$", raw)
        values[name] = matches[0] if len(matches) == 1 else None
    blocks = re.findall(r"(?ms)^\s*arguments = \{\s*\n(.*?)^\s*\}", raw)
    arguments = tuple(line.strip() for line in blocks[0].splitlines() if line.strip()) if len(blocks) == 1 else ()
    if (values["path"] != str(identity.path) or values["program"] != identity.arguments[0]
            or arguments != identity.arguments):
        raise ServiceIdentityError("后台归属无法确认。")
    pids = re.findall(r"(?m)^\s*pid = ([1-9][0-9]{0,11})\s*$", raw)
    pid = int(pids[0]) if len(pids) == 1 else None
    running = bool(re.search(r"(?m)^\s*state = running\s*$", raw) and pid is not None)
    return LoadedJob(running, pid)
