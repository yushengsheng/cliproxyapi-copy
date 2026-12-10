"""Dispatch background helpers before importing the desktop interface.

Executable and package entries call this directly. ``gui.main`` forwards its
two historical background flags here until those direct callers migrate; all
background argument and error handling stays in this module.
"""
from __future__ import annotations

from pathlib import Path
import sys


def _show_api_error(message):
    try:
        from tkinter import TclError, messagebox
    except ImportError:
        return
    try:
        messagebox.showerror("Codex API 无法启动", message)
    except TclError:
        pass


def main():
    arguments = sys.argv[1:]
    if arguments[:1] == ["--browser-reader"]:
        from .browser import browser_main
        browser_main(arguments[1:])
        return
    if arguments[:1] == ["--codex-api-launch"]:
        if len(arguments) != 2:
            raise SystemExit("请提供 Codex API 启动配置。")
        from .codex_api import run_managed_client
        from .crypto import ConfigError
        try:
            run_managed_client(Path(arguments[1]))
        except ConfigError as error:
            _show_api_error(str(error))
            raise SystemExit(str(error)) from None
        return
    from .gui import main as gui_main
    gui_main()
