"""Register one owned macOS application without opening it or resetting menus."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

_LSREGISTER = Path('/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister')


def _update(launcher, option):
    if sys.platform != 'darwin':
        return False
    path = Path(launcher).expanduser().absolute()
    if (path.suffix.lower() != '.app' or path.is_symlink() or not path.is_dir()
            or not (path/'Contents/Info.plist').is_file()
            or (path/'Contents/Info.plist').is_symlink()):
        return False
    try:
        result = subprocess.run([str(_LSREGISTER), option, str(path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def register_macos_app(launcher):
    return _update(launcher, '-f')


def unregister_macos_app(launcher):
    return _update(launcher, '-u')
