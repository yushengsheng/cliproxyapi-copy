"""Resolve the current Windows desktop without assuming its physical location."""
from __future__ import annotations

import ctypes
from collections.abc import Mapping
import ntpath
import os
from pathlib import Path
import sys
import uuid

from .crypto import ConfigError

_FAILED = "无法确认 Windows 桌面位置，请检查系统桌面设置后重试；未创建入口。"
_DESKTOP = "B4BFCC3A-DB2C-424C-B029-7FE99A87C641"
_RPC_E_CHANGED_MODE = 0x80010106


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


def _known_folder_desktop(*, loader=None):
    """Copy the Known Folder string and release its COM allocation on every path.

    https://learn.microsoft.com/windows/win32/api/shlobj_core/nf-shlobj_core-shgetknownfolderpath
    """
    loader = loader or ctypes.WinDLL
    shell = loader("shell32", use_last_error=True)
    ole = loader("ole32", use_last_error=True)
    initialize = ole.CoInitializeEx
    initialize.argtypes, initialize.restype = [ctypes.c_void_p, ctypes.c_uint32], ctypes.c_long
    uninitialize = ole.CoUninitialize
    uninitialize.argtypes, uninitialize.restype = [], None
    release = ole.CoTaskMemFree
    release.argtypes, release.restype = [ctypes.c_void_p], None
    locate = shell.SHGetKnownFolderPath
    locate.argtypes = [ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.POINTER(ctypes.c_void_p)]
    locate.restype = ctypes.c_long
    pointer, initialized = ctypes.c_void_p(), False
    try:
        result = int(initialize(None, 2)) & 0xFFFFFFFF
        if result in (0, 1):
            initialized = True
        elif result != _RPC_E_CHANGED_MODE:
            raise ConfigError(_FAILED)
        guid = _GUID.from_buffer_copy(uuid.UUID(_DESKTOP).bytes_le)
        if int(locate(ctypes.byref(guid), 0, None, ctypes.byref(pointer))) != 0 or not pointer.value:
            raise ConfigError(_FAILED)
        value = ctypes.wstring_at(pointer.value)
        if not value:
            raise ConfigError(_FAILED)
        return value
    finally:
        try:
            if pointer.value:
                release(pointer)
        finally:
            if initialized:
                uninitialize()


def _path(value):
    if not isinstance(value, (str, os.PathLike)):
        raise ConfigError(_FAILED)
    value = os.fspath(value)
    if (not isinstance(value, str) or not value or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise ConfigError(_FAILED)
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ConfigError(_FAILED)
    return path


def windows_desktop(home: Path, environment: Mapping, platform: str | None = None, *, resolver=None) -> Path:
    """Use Known Folders for the real user; keep isolated home fixtures local.

    A different home never triggers a native query. Tests can supply a resolver
    for redirected desktops without inspecting the computer's actual desktop.
    """
    try:
        home = _path(home)
        if platform not in (None, "win32") or not isinstance(environment, Mapping):
            raise ConfigError(_FAILED)
        if resolver is not None:
            return _path(resolver())
        if sys.platform == "win32" and home == Path.home():
            fields = ("USERPROFILE", "HOMEDRIVE", "HOMEPATH")
            for name in fields:
                expected, supplied = os.environ.get(name), environment.get(name)
                if expected is not None and (not isinstance(supplied, str)
                        or ntpath.normcase(ntpath.normpath(supplied)) != ntpath.normcase(ntpath.normpath(expected))):
                    raise ConfigError(_FAILED)
            return _path(_known_folder_desktop())
        return home / "Desktop"
    except Exception:
        raise ConfigError(_FAILED) from None
