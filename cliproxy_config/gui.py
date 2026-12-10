"""Native desktop workflow: browser source, selected models, native agent adapters."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
import datetime as dt
from pathlib import Path
import queue
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk

from tkinterdnd2 import DND_FILES, DND_TEXT, TkinterDnD

from . import VERSION
from .agents import (AGENTS, PI_PROVIDER, commit_agent_import, commit_agent_restore, default_directory,
                     prepare_agent_import, prepare_agent_restore, prepare_import, preview_agent, protected_agent_files)
from .config import atomic_write, read_bytes, switch_codex_login, validate_codex_login, validate_connection
from .crypto import (ConfigError, MAX_FILE_BYTES, decode_document, encode_document, is_encrypted)
from .browser import BROWSERS, BrowserUnavailable
from .gateway import fetch_models, magpie_url, management_url, open_magpie_login, read_browser, read_magpie, test_model
from .model_selection import ModelSelection
from .codex_api import create_codex_api, launch_codex_api
from . import codex_api as api_client_facade
from .magpie import api_address as magpie_api_address

TITLE = "CLIProxyAPI 配置助手"
# One quiet light palette for the main window and every dialog.
BG, CARD, LINE, FIELD_LINE, TEXT, MUTED, FAINT = (
    "#f3f5f8", "#ffffff", "#e3e8ee", "#d3dae3", "#1f2937", "#6b7280", "#a3abb7")
ACCENT, ACCENT_HOVER, ACCENT_PRESSED, ACCENT_DISABLED = "#2563eb", "#1d4ed8", "#1e40af", "#a9c0f3"
ACCENT_SOFT, SELECTED, STRIPE, HOVER = "#eef4ff", "#dbe6fd", "#f8fafc", "#f2f5f9"
SUCCESS, DANGER = "#15803d", "#b91c1c"
EMPTY_HINT = "尚未获取模型\n点击「获取全部模型」，或把模型节点文件拖入窗口"
SOURCES = {"CLIProxyAPI": "cliproxyapi", "Magpie": "magpie"}
MAGPIE_ADDRESS = "http://127.0.0.1:51595/"
API_TARGET_LABEL = "Codex API（独立客户端）"
TARGET_LABELS = (AGENTS["codex"].label, API_TARGET_LABEL,
                 *(definition.label for key, definition in AGENTS.items() if key != "codex"))
UNSUPPORTED_LEGACY_HINT = ("原有 Codex API 后台当前不能安全适配。请显式创建兼容客户端或选择其他入口；"
                           "不会自动创建或切换到其他客户端。")


def _read_preparation(worker, message):
    try:
        return worker()
    except OSError:
        raise ConfigError(message) from None


class App(TkinterDnD.Tk):
    def __init__(self, management_address="", preferences_path=None):
        super().__init__()
        self.title(f"{TITLE} · {VERSION}")
        self.geometry("1040x800")
        self.minsize(960, 720)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.busy = False
        self.widgets = []
        self.selection = ModelSelection()
        self._tree_models = None
        self._tree_search = ()
        self._tree_visible = ()
        self._tree_tags = {}
        self._tree_selected = set()
        self._tree_query = None
        self.result_window = None
        self.last_import_plan = None
        self.last_import_outcome = None
        self.last_codex_recovery = False
        self.preferences_path = preferences_path or Path.home() / ".config/cliproxyapi-config/preferences.json"
        try:
            preferences = json.loads(read_bytes(self.preferences_path, 65536))
            if not isinstance(preferences, dict):
                preferences = {}
        except (ConfigError, OSError, ValueError):
            preferences = {}
        self.preferences = preferences
        # Older versions remembered Brave/Chrome before a permission-free entry existed.
        browser = preferences.get("browser", BROWSERS[0]) if preferences.get("browser_access_version") == 1 else BROWSERS[0]
        browser = browser if browser in BROWSERS else BROWSERS[0]
        source = preferences.get("source", "cliproxyapi") if not management_address else "cliproxyapi"
        source = source if source in SOURCES.values() else "cliproxyapi"
        self._active_source = source
        self._source_addresses = {
            "cliproxyapi": str(preferences.get("url", "")),
            "magpie": str(preferences.get("magpie_url", MAGPIE_ADDRESS)),
        }
        self.source = tk.StringVar(value=next(label for label, key in SOURCES.items() if key == source))
        self.url = tk.StringVar(value=management_address or self._source_addresses[source])
        self.magpie_base_url = tk.StringVar(value=str(preferences.get("magpie_base_url", "")))
        self.magpie_api_key = tk.StringVar()
        self.browser = tk.StringVar(value=browser)
        self.backup_enabled = tk.BooleanVar(value=preferences.get("backup_enabled", True) is not False)
        self.backup_encrypted = tk.BooleanVar(value=preferences.get("backup_encrypted", True) is not False)
        self.export_encrypted = tk.BooleanVar(value=preferences.get("export_encrypted", True) is not False)
        self.key_choice = tk.StringVar()
        self.search = tk.StringVar()
        self.model = tk.StringVar()
        self.agent = tk.StringVar(value=AGENTS["codex"].label)
        self.target_choice = tk.StringVar(value=self.agent.get())
        self._target_api_choices = {}
        self.directory = tk.StringVar()
        self._active_target = self.agent.get()
        self._original_codex_directory = ""
        self._api_client = None
        self._api_selection_required = preferences.get("api_client_selection_required") is True
        self._api_clients = ()
        self._api_client_choices = {}
        self.api_client_choice = tk.StringVar()
        self.api_client_name = tk.StringVar(value="尚未选择独立客户端")
        self.password = tk.StringVar()
        self.confirm = tk.StringVar()
        self.count = tk.StringVar(value="尚未获取模型")
        self.status = tk.StringVar(value="从网页登录获取模型，或导入已有节点文件。")
        self._layout()
        try:
            self.directory.set(str(default_directory("codex")))
            self._original_codex_directory = self.directory.get()
        except ConfigError as error:
            # An invalid CODEX_HOME must not prevent the window from opening.
            self.status.set(str(error) + "请手动选择配置目录。")
        self.status.trace_add("write", lambda *_: self.status_label.configure(foreground=TEXT))
        self.url.trace_add("write", self._source_changed)
        self.source.trace_add("write", self._source_kind_changed)
        self.magpie_base_url.trace_add("write", self._magpie_address_changed)
        self.magpie_api_key.trace_add("write", self._source_changed)
        self.browser.trace_add("write", self._browser_changed)
        self.search.trace_add("write", lambda *_: self._render_models())
        self.model.trace_add("write", self._default_changed)
        self.directory.trace_add("write", lambda *_: self._clear_preview())
        self.agent.trace_add("write", lambda *_: self._sync_login_controls())

    def _button(self, parent, text, command, primary=False):
        widget = ttk.Button(parent, text=text, command=command, style="Primary.TButton" if primary else "TButton")
        self.widgets.append(widget)
        return widget

    def _entry(self, parent, variable, **options):
        widget = ttk.Entry(parent, textvariable=variable, **options)
        self.widgets.append(widget)
        return widget

    def _combo(self, parent, variable, values=(), **options):
        widget = ttk.Combobox(parent, textvariable=variable, values=values, state="readonly", **options)
        self.widgets.append(widget)
        return widget

    def _check(self, parent, text, variable):
        widget = ttk.Checkbutton(parent, text=text, variable=variable)
        self.widgets.append(widget)
        return widget

    def _style(self):
        mac = sys.platform == "darwin"
        family, size = ("PingFang SC", 13) if mac else ("Microsoft YaHei UI", 10)
        self.fonts = {"body": (family, size), "small": (family, size - 1), "bold": (family, size, "bold"),
                      "title": (family, size + 6, "bold"), "mono": ("Menlo" if mac else "Consolas", size - 1)}
        self.option_add("*Font", self.fonts["body"])
        for option, value in (("background", CARD), ("foreground", TEXT),
                              ("selectBackground", SELECTED), ("selectForeground", TEXT)):
            self.option_add("*TCombobox*Listbox." + option, value)
        self.configure(background=BG)
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", background=BG, foreground=TEXT, font=self.fonts["body"], bordercolor=LINE,
                        lightcolor=BG, darkcolor=BG, troughcolor=BG, focuscolor=ACCENT, insertcolor=TEXT,
                        selectbackground=SELECTED, selectforeground=TEXT)
        style.configure("Card.TFrame", background=CARD)
        for name, options in (("Card.TLabel", {"background": CARD}),
                              ("Muted.TLabel", {"foreground": MUTED, "font": self.fonts["small"]}),
                              ("CardMuted.TLabel", {"background": CARD, "foreground": MUTED, "font": self.fonts["small"]}),
                              ("Section.TLabel", {"background": CARD, "font": self.fonts["bold"]}),
                              ("Heading.TLabel", {"font": self.fonts["bold"]}),
                              ("Title.TLabel", {"font": self.fonts["title"]}),
                              ("Badge.TLabel", {"background": ACCENT_SOFT, "foreground": ACCENT,
                                                "font": self.fonts["small"], "padding": (8, 2)}),
                              ("Empty.TLabel", {"background": CARD, "foreground": FAINT})):
            style.configure(name, **options)

        def flat(name, base, hover, pressed, disabled, **options):
            # clam bevels with light/dark colors; matching them to the face keeps buttons flat.
            style.configure(name, background=base, lightcolor=base, darkcolor=base, **options)
            states = [("disabled", disabled), ("pressed", pressed), ("active", hover)]
            style.map(name, background=states, lightcolor=states, darkcolor=states)
        flat("TButton", CARD, HOVER, "#e6ebf1", BG, foreground=TEXT, bordercolor=FIELD_LINE, padding=(10, 4), width=0)
        style.map("TButton", foreground=[("disabled", FAINT)])
        flat("Primary.TButton", ACCENT, ACCENT_HOVER, ACCENT_PRESSED, ACCENT_DISABLED,
             foreground="white", bordercolor=ACCENT, font=self.fonts["bold"])
        style.map("Primary.TButton", foreground=[("disabled", "#eef3fd")], bordercolor=[
            ("disabled", ACCENT_DISABLED), ("pressed", ACCENT_PRESSED), ("active", ACCENT_HOVER)])
        focus = [("focus", ACCENT)]
        field = {"fieldbackground": CARD, "bordercolor": FIELD_LINE, "lightcolor": CARD, "darkcolor": CARD,
                 "padding": (8, 4)}
        style.configure("TEntry", **field)
        style.map("TEntry", bordercolor=focus, lightcolor=focus, fieldbackground=[("disabled", BG)],
                  foreground=[("disabled", FAINT)])
        style.configure("TCombobox", **field, background=CARD, arrowcolor=MUTED)
        style.map("TCombobox", bordercolor=focus, lightcolor=focus,
                  fieldbackground=[("disabled", BG), ("readonly", CARD)],
                  background=[("disabled", BG), ("active", HOVER), ("readonly", CARD)],
                  selectbackground=[("readonly", CARD)], selectforeground=[("readonly", TEXT)],
                  foreground=[("disabled", FAINT)], arrowcolor=[("disabled", FAINT)])
        checked = [("disabled", "selected", ACCENT_DISABLED), ("selected", ACCENT)]
        style.configure("TCheckbutton", background=CARD, indicatorbackground=CARD, indicatorforeground="white",
                        upperbordercolor=FIELD_LINE, lowerbordercolor=FIELD_LINE)
        style.map("TCheckbutton", background=[("active", CARD)], foreground=[("disabled", FAINT)],
                  indicatorbackground=checked + [("disabled", BG), ("pressed", HOVER)],
                  upperbordercolor=checked, lowerbordercolor=checked)
        rowheight = tkfont.Font(self, font=self.fonts["body"]).metrics("linespace") + 12
        # Drop the treeview's own field border; each list sits inside a bordered card frame.
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("Treeview", background=CARD, fieldbackground=CARD, foreground=TEXT, rowheight=rowheight)
        style.map("Treeview", background=[("selected", SELECTED)], foreground=[("selected", TEXT)])
        style.configure("Treeview.Heading", background=STRIPE, foreground=MUTED, font=self.fonts["small"],
                        bordercolor=LINE, lightcolor=STRIPE, darkcolor=STRIPE, relief="flat", padding=(8, 5))
        style.map("Treeview.Heading", background=[("active", HOVER)], lightcolor=[("active", HOVER)],
                  darkcolor=[("active", HOVER)])
        for orient in ("Vertical", "Horizontal"):
            thumb = [("active", "#c5cdd8")]
            style.configure(orient + ".TScrollbar", background="#d9dfe7", troughcolor=CARD, bordercolor=CARD,
                            lightcolor="#d9dfe7", darkcolor="#d9dfe7", arrowcolor=MUTED, gripcount=0)
            style.map(orient + ".TScrollbar", background=thumb, lightcolor=thumb, darkcolor=thumb)
        style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor="#e5eaf1", bordercolor=CARD,
                        lightcolor=ACCENT, darkcolor=ACCENT, thickness=4)

    def _bordered(self, parent):
        return tk.Frame(parent, background=CARD, highlightthickness=1, highlightbackground=LINE, highlightcolor=LINE)

    def _card(self, parent, title, note="", expand=False, **pack):
        border = self._bordered(parent)
        border.pack(fill="both" if expand else "x", expand=expand, **pack)
        body = ttk.Frame(border, style="Card.TFrame", padding=(14, 8, 14, 10))
        body.pack(fill="both", expand=True)
        head = ttk.Frame(body, style="Card.TFrame")
        head.pack(fill="x", pady=(0, 8))
        tk.Frame(head, background=ACCENT, width=3, height=15).pack(side="left", padx=(0, 8))
        ttk.Label(head, text=title, style="Section.TLabel").pack(side="left")
        if note:
            ttk.Label(head, text=note, style="CardMuted.TLabel").pack(side="left", padx=(12, 0))
        return body, head

    def _text(self, parent, **options):
        border = self._bordered(parent)
        text = tk.Text(border, relief="flat", borderwidth=0, highlightthickness=0, background=CARD, foreground=TEXT,
                       insertbackground=TEXT, selectbackground=SELECTED, selectforeground=TEXT,
                       font=self.fonts["mono"], padx=12, pady=10, **options)
        return border, text

    def _layout(self):
        self._style()
        # Pack the status bar and the bottom card first so a short window squeezes only the model list.
        bar = tk.Frame(self, background=CARD)
        bar.pack(side="bottom", fill="x")
        tk.Frame(bar, background=LINE, height=1).pack(fill="x")
        status = ttk.Frame(bar, style="Card.TFrame", padding=(20, 8))
        status.pack(fill="x")
        self.status_label = ttk.Label(status, textvariable=self.status, style="Card.TLabel", wraplength=880,
                                      justify="left")
        self.status_label.pack(side="left", fill="x", expand=True)
        status.bind("<Configure>", lambda event: self.status_label.configure(wraplength=max(event.width - 220, 320)))
        self.progress = ttk.Progressbar(status, mode="indeterminate", length=120)
        shell = ttk.Frame(self, padding=(16, 14, 16, 12))
        shell.pack(fill="both", expand=True)
        header = ttk.Frame(shell)
        header.pack(fill="x", pady=(0, 10))
        ttk.Label(header, text=VERSION, style="Badge.TLabel").pack(side="right", anchor="n")
        ttk.Label(header, text=TITLE, style="Title.TLabel").pack(anchor="w")
        ttk.Label(header, text="获取或导入模型 → 勾选 → 一键配置到常用软件", style="Muted.TLabel").pack(anchor="w")

        body, _ = self._card(shell, "模型来源", "选择 CLIProxyAPI 或 Magpie 登录获取，也可导入、粘贴或拖入模型节点。",
                             pady=(0, 10))
        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(fill="x")
        self._combo(row, self.source, tuple(SOURCES), width=12).pack(side="left", padx=(0, 8))
        self._entry(row, self.url).pack(side="left", fill="x", expand=True)
        self._combo(row, self.browser, BROWSERS, width=12).pack(side="left", padx=(8, 0))
        self.fetch_button = self._button(row, "获取全部模型", self._fetch, True)
        self.fetch_button.pack(side="left", padx=(8, 0))
        self._button(row, "导入模型", self._import).pack(side="left", padx=(8, 0))
        self.magpie_controls = ttk.Frame(body, style="Card.TFrame")
        ttk.Label(self.magpie_controls, text="API 地址（可选）", style="Card.TLabel").pack(side="left", padx=(0, 8))
        self._entry(self.magpie_controls, self.magpie_base_url, width=20).pack(side="left", fill="x", expand=True)
        ttk.Label(self.magpie_controls, text="客户端密钥", style="Card.TLabel").pack(side="left", padx=(12, 8))
        self._entry(self.magpie_controls, self.magpie_api_key, show="•", width=20).pack(side="left", fill="x", expand=True)
        self._button(self.magpie_controls, "登录 Magpie", self._open_magpie_login).pack(side="left", padx=(8, 0))
        self._sync_source_controls()

        body, _ = self._card(shell, "配置到软件", "导入前完全退出目标软件，完成后重开并新建会话。", side="bottom", pady=(10, 0))
        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="目标软件", style="Card.TLabel").pack(side="left", padx=(0, 10))
        self.agent_combo = self._combo(row, self.target_choice, TARGET_LABELS, width=24)
        self.agent_combo.pack(side="left")
        self.agent_combo.bind("<<ComboboxSelected>>", self._target_choice_changed)
        ttk.Label(row, text="默认模型", style="Card.TLabel").pack(side="left", padx=(20, 10))
        self.defaults = self._combo(row, self.model)
        self.defaults.pack(side="left", fill="x", expand=True)
        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text="配置目录", style="Card.TLabel").pack(side="left", padx=(0, 10))
        self.directory_entry = self._entry(row, self.directory)
        self.directory_entry.pack(side="left", fill="x", expand=True)
        self.directory_button = self._button(row, "更改", self._choose_directory)
        self.directory_button.pack(side="left", padx=(8, 0))
        self.login_controls = ttk.Frame(row, style="Card.TFrame")
        self.login_controls.pack(side="left", padx=(8, 0))
        self._button(self.login_controls, "使用 OAuth 登录", lambda: self._switch_login("oauth")).pack(side="left")
        self.proxy_login_button = self._button(self.login_controls,
            "使用 Magpie" if self._source_id() == "magpie" else "使用 CLIProxyAPI",
            lambda: self._switch_login(self._source_id()))
        self.proxy_login_button.pack(side="left", padx=(6, 0))
        self.api_controls = ttk.Frame(body, style="Card.TFrame")
        self.api_controls.pack(fill="x", pady=(8, 0))
        ttk.Label(self.api_controls, text="Codex API", style="Card.TLabel").pack(side="left", padx=(0, 10))
        self.api_client_combo = self._combo(self.api_controls, self.api_client_choice, width=22)
        self.api_client_combo.pack(side="left")
        self.api_client_combo.bind("<<ComboboxSelected>>", self._api_client_changed)
        self._button(self.api_controls, "刷新", self._discover_api_client).pack(side="left", padx=(6, 0))
        self._button(self.api_controls, "新建客户端", self._create_api_client).pack(side="left", padx=(6, 0))
        self._button(self.api_controls, "指定本体…", self._choose_codex_application).pack(side="left", padx=(6, 0))
        self.open_api_button = self._button(self.api_controls, "打开客户端", self._open_api_client)
        self.open_api_button.pack(side="left", padx=(6, 0))
        self.open_api_button.configure(state="disabled")
        self.delete_api_button = self._button(self.api_controls, "删除客户端", self._delete_api_client)
        self.delete_api_button.pack(side="left", padx=(6, 0))
        self.delete_api_button.configure(state="disabled")
        self.api_client_description = ttk.Label(body, textvariable=self.api_client_name, style="CardMuted.TLabel")
        self.api_client_description.pack(fill="x", pady=(5, 0))
        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(fill="x", pady=(10, 0))
        self.action_controls = row
        self._check(row, "备份旧配置", self.backup_enabled).pack(side="left")
        self._check(row, "加密备份", self.backup_encrypted).pack(side="left", padx=(12, 0))
        self._button(row, "恢复备份", self._restore).pack(side="left", padx=(12, 0))
        self._button(row, "一键导入", self._apply, True).pack(side="right")
        for text, command in (("复制接口信息", self._copy_access), ("实测默认模型", self._test), ("预览配置", self._preview)):
            self._button(row, text, command).pack(side="right", padx=(0, 6))

        body, head = self._card(shell, "选择模型", expand=True)
        self._entry(head, self.search, width=22).pack(side="right")
        ttk.Label(head, text="搜索", style="Card.TLabel").pack(side="right", padx=(16, 8))
        self.keys = self._combo(head, self.key_choice, width=22)
        self.keys.pack(side="right")
        self.keys.bind("<<ComboboxSelected>>", self._key_changed)
        ttk.Label(head, text="客户端密钥", style="Card.TLabel").pack(side="right", padx=(0, 8))
        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(side="bottom", fill="x", pady=(10, 0))
        self._button(row, "全选", lambda: self._select_all(True)).pack(side="left")
        self._button(row, "取消勾选", lambda: self._select_all(False)).pack(side="left", padx=(8, 0))
        ttk.Label(row, textvariable=self.count, style="CardMuted.TLabel").pack(side="left", padx=(12, 0))
        self._button(row, "导出模型", self._export).pack(side="right")
        self._check(row, "加密导出", self.export_encrypted).pack(side="right", padx=(0, 12))
        frame = self._bordered(body)
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(frame, columns=("selected", "model", "owner"), show="headings", selectmode="browse", height=3)
        for column, text, width in (("selected", "勾选", 60), ("model", "模型名称", 610), ("owner", "来源", 150)):
            self.tree.heading(column, text=text, anchor="center" if column == "selected" else "w")
            self.tree.column(column, width=width, minwidth=50, stretch=column == "model",
                             anchor="center" if column == "selected" else "w")
        self.tree.tag_configure("odd", background=STRIPE)
        self.tree.tag_configure("checked", background=ACCENT_SOFT)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.empty = ttk.Label(frame, text=EMPTY_HINT, style="Empty.TLabel", justify="center")
        self.empty.place(relx=.5, rely=.55, anchor="center")
        self.tree.bind("<Button-1>", self._toggle_click)
        self.tree.bind("<space>", self._toggle_keyboard)
        for widget in (self, self.tree):
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self._drop_files)

        self.preview_window = tk.Toplevel(self, background=BG)
        self.preview_window.title("连接配置预览 · 密钥已隐藏")
        self.preview_window.geometry("800x560")
        self.preview_window.withdraw()
        self.preview_window.protocol("WM_DELETE_WINDOW", self.preview_window.withdraw)
        border, self.preview = self._text(self.preview_window, wrap="none", state="disabled")
        border.pack(fill="both", expand=True, padx=14, pady=14)
        preview_scroll = ttk.Scrollbar(border, orient="vertical", command=self.preview.yview)
        preview_horizontal = ttk.Scrollbar(border, orient="horizontal", command=self.preview.xview)
        self.preview.configure(yscrollcommand=preview_scroll.set, xscrollcommand=preview_horizontal.set)
        preview_scroll.pack(side="right", fill="y")
        preview_horizontal.pack(side="bottom", fill="x")
        self.preview.pack(fill="both", expand=True)

    def _agent_id(self):
        if self.agent.get() == API_TARGET_LABEL:
            return "codex"
        return next(key for key, value in AGENTS.items() if value.label == self.agent.get())

    def _clear_preview(self):
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.configure(state="disabled")

    def _default_changed(self, *_):
        self.selection.default_model = self.model.get()
        self._clear_preview()

    def _source_id(self):
        return SOURCES.get(self.source.get(), "cliproxyapi")

    def _sync_source_controls(self):
        magpie = self._source_id() == "magpie"
        if hasattr(self, "proxy_login_button"):
            self.proxy_login_button.configure(text="使用 Magpie" if magpie else "使用 CLIProxyAPI")
        if magpie:
            self.magpie_controls.pack(fill="x", pady=(8, 0))
        else:
            self.magpie_controls.pack_forget()

    def _source_kind_changed(self, *_):
        self._source_addresses[self._active_source] = self.url.get()
        self._active_source = self._source_id()
        self.magpie_api_key.set("")
        self.url.set(self._source_addresses[self._active_source])
        self._sync_source_controls()

    def _magpie_address_changed(self, *_):
        self.magpie_api_key.set("")
        self._source_changed()

    def _open_magpie_login(self):
        if self.busy:
            return
        url = self.url.get()
        self._run(lambda: open_magpie_login(url),
                  lambda _: self.status.set("Magpie 登录窗口已关闭，可获取全部模型刷新目录。"),
                  "请在内置 Magpie 窗口管理账号，完成后关闭窗口…")

    def _source_changed(self, *_):
        self.selection.clear()
        self.key_choice.set("")
        self.keys.configure(values=())
        self.model.set("")
        self.defaults.configure(values=())
        self._render_models()
        self._clear_preview()

    def _browser_changed(self, *_):
        self._source_changed()

    def _render_models(self):
        rows = self.selection.models
        query = self.search.get().strip().lower()
        if rows is not self._tree_models:
            if self._tree_tags:
                self.tree.delete(*(str(index) for index in self._tree_tags))
            self._tree_models = rows
            self._tree_search = tuple((row["id"] + " " + row["owned_by"]).lower() for row in rows)
            self._tree_visible = ()
            self._tree_tags = {}
            self._tree_selected = set()
            self._tree_query = None
        visible = self._tree_visible
        if query != self._tree_query:
            visible = tuple(index for index, text in enumerate(self._tree_search) if not query or query in text)
        visibility_changed = visible != self._tree_visible
        changed = self.selection.selected ^ self._tree_selected
        if visibility_changed or changed:
            had_rows = bool(self._tree_tags)
            positions = {index: position for position, index in enumerate(visible)}
            for index, row in enumerate(rows):
                if index not in positions and index not in self._tree_tags:
                    continue
                if row["id"] not in changed and (not visibility_changed or index not in positions):
                    continue
                checked = row["id"] in self.selection.selected
                tag = "checked" if checked else "odd" if positions.get(index, index) % 2 else "even"
                values = ("☑" if checked else "☐", row["id"], row["owned_by"])
                if index not in self._tree_tags:
                    self.tree.insert("", "end", iid=str(index), values=values, tags=(tag,))
                elif row["id"] in changed:
                    self.tree.item(str(index), values=values, tags=(tag,))
                elif index in positions and self._tree_tags[index] != tag:
                    self.tree.item(str(index), tags=(tag,))
                self._tree_tags[index] = tag
            if visibility_changed and had_rows:
                shown = {str(index) for index in visible}
                focused = self.tree.focus()
                if focused and focused not in shown:
                    self.tree.focus("")
                hidden_selection = tuple(item for item in self.tree.selection() if item not in shown)
                if hidden_selection:
                    self.tree.selection_remove(*hidden_selection)
                self.tree.set_children("", *(str(index) for index in visible))
        self._tree_visible = visible
        self._tree_selected = set(self.selection.selected)
        self._tree_query = query
        self.count.set(f"共 {len(rows)} 个 · 已勾选 {len(self.selection.selected)} 个" if rows else "尚未获取模型")
        if visible:
            self.empty.place_forget()
        else:
            self.empty.configure(text="没有匹配的模型" if rows else EMPTY_HINT)
            self.empty.place(relx=.5, rely=.55, anchor="center")

    def _selection_changed(self):
        position = self.tree.yview()[0]
        if self._tree_models is not self.selection.models or self._tree_selected != self.selection.selected:
            # Pass the tuple as a native Tcl list instead of stringifying every model in Python.
            self.defaults.tk.call(self.defaults._w, "configure", "-values", self.selection.choices)
        if self.model.get() != self.selection.default_model:
            self.model.set(self.selection.default_model)
        self._render_models()
        self.tree.yview_moveto(position)
        self._clear_preview()

    def _toggle(self, item):
        if self.busy or not item or not self.selection.gateway:
            return
        self.selection.toggle(self.selection.models[int(item)]["id"])
        self._selection_changed()
        self.tree.focus_set()
        if self.tree.exists(item):
            self.tree.focus(item)
            self.tree.selection_set(item)

    def _toggle_click(self, event):
        if self.tree.identify_region(event.x, event.y) == "cell":
            self._toggle(self.tree.identify_row(event.y))
            return "break"

    def _toggle_keyboard(self, _):
        self._toggle(self.tree.focus())
        return "break"

    def _select_all(self, enabled):
        if self.selection.gateway:
            self.selection.select_all(enabled)
            self._selection_changed()

    def _save_preferences(self):
        self._source_addresses[self._source_id()] = self.url.get()
        addresses = {}
        for source, validator in (("cliproxyapi", management_url), ("magpie", magpie_url)):
            value = self._source_addresses[source]
            try:
                normalized = validator(value)
                addresses[source] = normalized.split("#", 1)[0] if source == "magpie" else value
            except ConfigError:
                addresses[source] = "" if source == "cliproxyapi" else MAGPIE_ADDRESS
        base_url = self.magpie_base_url.get().strip()
        try:
            base_url = magpie_api_address(base_url) if base_url else ""
        except ConfigError:
            base_url = ""
        self.preferences.update(url=addresses["cliproxyapi"], magpie_url=addresses["magpie"],
            magpie_base_url=base_url, source=self._source_id(), browser=self.browser.get(), browser_access_version=1,
            backup_enabled=self.backup_enabled.get(), backup_encrypted=self.backup_encrypted.get(),
            export_encrypted=self.export_encrypted.get())
        client_id = getattr(self._api_client, "client_id", "")
        if client_id:
            self.preferences["api_client_id"] = client_id
        if getattr(self, "_api_selection_required", False):
            self.preferences["api_client_selection_required"] = True
        else:
            self.preferences.pop("api_client_selection_required", None)
        self.preferences.pop("profile", None)
        self.preferences.pop("magpie_api_key", None)
        try:
            atomic_write(self.preferences_path, json.dumps(self.preferences, ensure_ascii=False).encode("utf-8"))
            return True
        except (ConfigError, OSError):
            return False

    def _initial_directory(self, kind):
        value = self.preferences.get(kind + "_directory")
        if isinstance(value, str):
            try:
                directory = Path(value).expanduser()
                if directory.is_dir():
                    return str(directory)
            except (OSError, RuntimeError, ValueError):
                pass
        return str(Path.home())

    def _remember_path(self, kind, path):
        self.preferences[kind + "_directory"] = str(path.parent)
        self.preferences[kind + "_filename"] = path.name
        saved = self._save_preferences()
        if not saved:
            self.status.set("所选路径已在本次会话记住；偏好文件无法写入，下次打开可能无法保留。")
        return saved

    def _fetch(self):
        if self.busy:
            return
        url, browser, source = self.url.get(), self.browser.get(), self._source_id()
        base_url, api_key = self.magpie_base_url.get(), self.magpie_api_key.get()
        self._source_changed()
        def work():
            def read(selected_browser):
                return (read_magpie(url, selected_browser, base_url=base_url, api_key=api_key)
                        if source == "magpie" else read_browser(url, selected_browser))
            try:
                return read(browser), browser
            except BrowserUnavailable:
                if browser == BROWSERS[0]:
                    raise
                return read(BROWSERS[0]), BROWSERS[0]
        def done(result):
            gateway, used_browser = result
            if used_browser != browser:
                self.browser.set(used_browser)
            self.selection.use_gateway(gateway)
            self.keys.configure(values=[f"密钥 {i + 1} · 尾号 {key[-4:]}" for i, key in enumerate(gateway.keys)])
            self.keys.current(0)
            self._render_models()
            saved = self._save_preferences()
            self.status.set(("外部浏览器读取受限，已切换到内置窗口。" if used_browser != browser else "") +
                            f"已读取 {len(gateway.models)} 个模型，请勾选需要的模型。" +
                            ("" if saved else "偏好无法保存，请检查偏好文件权限。"))
        self._run(work, done, "请在登录窗口完成后台登录；外部浏览器读取受限时会自动打开内置窗口…")

    def _key_changed(self, _=None):
        if self.busy:
            return
        index = self.keys.current()
        if not self.selection.switch_key(index):
            return
        gateway = self.selection.gateway
        self.model.set("")
        self.defaults.configure(values=())
        self._render_models()
        self._clear_preview()
        def done(rows):
            self.selection.use_models(rows)
            self._render_models()
            self.status.set("已按所选密钥重新获取模型，请重新勾选。")
        self._run(lambda: (fetch_models(gateway.base_url, gateway.keys[index], source="magpie")
                           if gateway.source == "magpie" else fetch_models(gateway.base_url, gateway.keys[index])),
                  done, "正在验证所选密钥并获取模型…")

    def _agent_changed(self, _=None):
        if self._active_target == AGENTS["codex"].label:
            self._original_codex_directory = self.directory.get()
        self._active_target = self.agent.get()
        if self.agent.get() == API_TARGET_LABEL:
            client = self._api_client
            self.directory.set(str(client.directory) if client and client.directory is not None else "")
            self._clear_preview()
            if not self.directory.get():
                self._discover_api_client()
            return
        try:
            original = self._original_codex_directory if self._agent_id() == "codex" else ""
            self.directory.set(original or str(default_directory(self._agent_id())))
        except ConfigError as error:
            self.directory.set("")
            self._error(str(error))
        self._clear_preview()

    def _sync_target_choices(self):
        # Display a concrete client while keeping the existing adapter category
        # and captured import identity independent of editable UI labels.
        self._target_api_choices = {}
        for label, client in self._api_client_choices.items():
            if label in TARGET_LABELS:
                label += "（API 客户端）"
            self._target_api_choices[label] = client
        self.agent_combo.configure(values=(*TARGET_LABELS[:2], *self._target_api_choices, *TARGET_LABELS[2:]))
        current = self.agent.get()
        if current == API_TARGET_LABEL:
            identity = self._api_identity(self._api_client)
            current = next((label for label, client in self._target_api_choices.items()
                            if identity is not None and self._api_identity(client) == identity), current)
        self.target_choice.set(current)

    def _target_choice_changed(self, _=None):
        if self.busy:
            self._sync_target_choices()
            return
        choice = self.target_choice.get()
        client = self._target_api_choices.get(choice)
        if client is not None:
            self._api_client_ready(client)
            self._clear_preview()
        elif choice in TARGET_LABELS:
            self.agent.set(choice)
            self._agent_changed()
        else:
            self._sync_target_choices()
            self._error("所选客户端不在当前列表中，请刷新后重新选择。")

    def _load_api_target_choices(self):
        if self.busy:
            return
        def done(clients):
            self._set_api_clients(clients)
            self.status.set("可在目标软件中选择具体 API 客户端，或点击新建客户端。")
        self._run(api_client_facade.list_codex_api_clients, done, "正在读取本地 API 客户端列表…",
                  failed=lambda _: self.status.set("本地客户端列表读取失败，可点击刷新重试。"))

    def _sync_login_controls(self):
        self._sync_target_choices()
        api_target = self.agent.get() == API_TARGET_LABEL
        self.directory_entry.configure(state="readonly" if api_target else "normal")
        self.directory_button.configure(state="disabled" if api_target else "normal")
        self.open_api_button.configure(state="normal" if api_target else "disabled")
        self.delete_api_button.configure(state="normal" if api_target and getattr(self._api_client, "client_id", "")
                                         else "disabled")
        if self._agent_id() == "codex":
            if api_target:
                self.login_controls.pack_forget()
            else:
                self.login_controls.pack(side="left", padx=(8, 0))
            self.api_controls.pack(fill="x", pady=(8, 0), before=self.action_controls)
            self.api_client_description.pack(fill="x", pady=(5, 0), before=self.action_controls)
        else:
            self.login_controls.pack_forget()
            self.api_controls.pack_forget()
            self.api_client_description.pack_forget()

    @staticmethod
    def _api_identity(client):
        if client is None:
            return None
        client_id = getattr(client, "client_id", "")
        if client_id:
            return client_id
        return (getattr(client, "launcher", None), getattr(client, "directory", None))

    def _api_context(self):
        return self.agent.get(), self._api_identity(self._api_client)

    def _set_api_clients(self, clients):
        clients = tuple(clients)
        bound = self._api_client
        if bound is not None and all(self._api_identity(item) != self._api_identity(bound) for item in clients):
            clients = (*clients, bound)
        self._api_clients = clients
        self._api_client_choices = {}
        for client in self._api_clients:
            label = self._api_display_name(client)
            if not client.available:
                label += "（不可用）"
            self._api_client_choices[label] = client
        self.api_client_combo.configure(values=tuple(self._api_client_choices))
        current = self._api_identity(self._api_client)
        label = next((label for label, client in self._api_client_choices.items()
                      if current is not None and self._api_identity(client) == current), "")
        self.api_client_choice.set(label)
        self._sync_target_choices()

    def _remember_api_client(self, client):
        identity = self._api_identity(client)
        clients = [existing for existing in self._api_clients if self._api_identity(existing) != identity]
        self._set_api_clients((*clients, client))

    def _api_client_changed(self, _=None):
        if self.busy:
            return
        client = self._api_client_choices.get(self.api_client_choice.get())
        if client is not None:
            self._api_client_ready(client)
            self._clear_preview()

    def _choose_api_client(self, clients):
        if self._api_selection_required:
            return None
        preferred = self._api_identity(self._api_client) or self.preferences.get("api_client_id", "")
        if preferred:
            return next((client for client in clients if self._api_identity(client) == preferred), None)
        return clients[0] if len(clients) == 1 else None

    def _api_selection_needed(self, clients):
        if self._api_client or self.preferences.get("api_client_id"):
            message = "之前选择的 API 客户端不可用，请在客户端列表中重新选择；未切换到其他客户端。"
        elif clients:
            message = "请选择客户端下拉列表中的目标后再导入。"
        else:
            message = ("尚未选择独立客户端；请显式新建客户端后再导入。" if self._api_selection_required else
                       "尚未创建独立客户端；一键导入将新建编号客户端并继续。")
        self.status.set(message)
        if self.agent.get() == API_TARGET_LABEL and self._api_client is None:
            self.directory.set("")
            self.api_client_name.set("请选择独立客户端" if clients else "尚未创建独立客户端")

    def _api_client_ready(self, client):
        notes = " ".join(client.notes)
        self._remember_api_client(client)
        identified = getattr(client, "client_id", "") or getattr(client, "launcher", None)
        self._api_client = client if identified or client.available and client.directory is not None else None
        if (client.available and client.directory is not None) or identified:
            self._api_selection_required = False
            self.preferences.pop("api_client_selection_required", None)
            if self._active_target == AGENTS["codex"].label:
                self._original_codex_directory = self.directory.get()
            self._active_target = API_TARGET_LABEL
            self.agent.set(API_TARGET_LABEL)
            if getattr(client, "client_id", ""):
                self.preferences["api_client_id"] = client.client_id
        if client.available and client.directory is not None:
            self._api_client = client
            self.directory.set(str(client.directory))
            name = self._api_display_name(client)
            self.api_client_name.set("当前客户端：" + name)
            self._set_api_clients(self._api_clients)
            self.status.set("目标软件已选择 Codex API（独立客户端）；当前客户端：" + name + "。" + notes)
        else:
            self._api_client = client if identified else None
            self._set_api_clients(self._api_clients)
            if identified:
                self.api_client_name.set("当前客户端：" + self._api_display_name(client) + "（不可用）")
                if self.agent.get() == API_TARGET_LABEL:
                    self.directory.set(str(client.directory) if client.directory else "")
                hint = UNSUPPORTED_LEGACY_HINT if getattr(client, "legacy", False) else (
                    "当前客户端不可用；请重新定位本体或显式新建客户端。")
                self.status.set((notes + " " if notes else "") + hint)
                return
            unsupported_legacy = (getattr(client, "installed", False) and getattr(client, "legacy", False)
                                  and not client.available)
            if unsupported_legacy:
                self.api_client_name.set("当前客户端：" + self._api_display_name(client))
                if self.agent.get() == API_TARGET_LABEL:
                    self.directory.set("")
                self.status.set((notes + " " if notes else "") + UNSUPPORTED_LEGACY_HINT)
                return
            self.api_client_name.set("需创建兼容入口" if getattr(client, "installed", False)
                                     else "尚未创建独立客户端")
            if self.agent.get() == API_TARGET_LABEL:
                self.directory.set("")
            self.status.set((notes + " " if notes else "") +
                "一键导入将自动发现或创建兼容的独立入口并继续，已有入口保留。")

    def _api_display_name(self, client=None):
        client = self._api_client if client is None else client
        launcher = getattr(client, "launcher", None)
        name = getattr(client, "name", "") or (Path(launcher).stem if launcher else "Codex API")
        return name + ("（原有入口）" if getattr(client, "legacy", False) and "原有入口" not in name else "")

    def _discover_api_client(self):
        if self.busy:
            return
        bound = self._api_client
        if self.agent.get() != API_TARGET_LABEL:
            if self._active_target == AGENTS["codex"].label:
                self._original_codex_directory = self.directory.get()
            self._active_target = API_TARGET_LABEL
            self.agent.set(API_TARGET_LABEL)
            self.directory.set(str(bound.directory) if bound and bound.directory is not None else "")
        context = self._api_context()

        def work():
            clients = api_client_facade.list_codex_api_clients()
            current = api_client_facade.refresh_api_client(bound) if bound else None
            return clients, current

        def done(result):
            clients, current = result
            self._set_api_clients(clients)
            if self._api_context() != context:
                self.status.set("客户端列表已刷新；当前选择已改变，未切换客户端。")
                return
            if bound:
                client = current
                same_client = (self._api_identity(client) == self._api_identity(bound)
                    and client.directory is not None and client.launcher is not None
                    and bound.directory is not None and bound.launcher is not None
                    and Path(client.directory).resolve() == Path(bound.directory).resolve()
                    and Path(client.launcher).resolve() == Path(bound.launcher).resolve())
                if not client.available or not same_client:
                    if same_client:
                        self._api_client_ready(client)
                    notes = " ".join(client.notes)
                    self._error((notes + " " if notes else "当前绑定的 API 客户端无法确认。") +
                                "原有选择和目录已保留，未切换到其他客户端。")
                    return
            else:
                client = self._choose_api_client(clients)
            if client is not None:
                self._api_client_ready(client)
            else:
                self._api_selection_needed(clients)

        self._run(work, done, "正在刷新 Codex API 客户端列表…")

    def _create_api_client(self, application=None):
        if self.busy:
            return
        bound = self._api_client
        if application is not None and bound is None:
            self._error("请先选择需要重新定位本体的 API 客户端。")
            return
        context = self._api_context()
        original = (self.directory.get() if self.agent.get() == AGENTS["codex"].label
                    else self._original_codex_directory)

        def done(client):
            if self._api_context() != context:
                self._remember_api_client(client)
                self.status.set(self._api_display_name(client) + " 已准备；当前选择已改变，未切换客户端。")
                return
            self._api_client_ready(client)

        worker = (lambda: create_codex_api(client=bound, application=application)) if application is not None else (
            lambda: create_codex_api(new_instance=True, base_directory=Path(original) if original else None))
        self._run(worker, done, "正在重新定位当前客户端本体…" if application is not None
                  else "正在新建编号 Codex API 客户端…")

    def _open_api_client(self):
        if self.busy:
            return
        if self.agent.get() != API_TARGET_LABEL:
            self._error("请先选择 Codex API（独立客户端）目标。")
            return
        try:
            target = self._target()
        except ConfigError:
            self._error("请先一键导入模型，完成独立入口创建和配置后再打开。")
            return
        bound_client = self._api_client
        context = self._api_context()

        def work():
            client = api_client_facade.refresh_api_client(bound_client)
            if (not client.installed or not client.available
                    or client.directory is None or client.launcher is None):
                raise ConfigError("当前绑定的 API 客户端不可用，请重新发现或一键导入模型。")
            if (self._api_identity(client) != self._api_identity(bound_client)
                    or Path(client.directory).resolve() != target.resolve() or bound_client.launcher is None
                    or Path(client.launcher).resolve() != Path(bound_client.launcher).resolve()):
                raise ConfigError("API 客户端身份与当前选择不一致，请重新发现后再打开。")
            api_client_facade.validate_api_client(client)
            launch_codex_api(client)
            return client

        def done(client):
            if self._api_context() == context:
                self._api_client_ready(client)
            self.status.set("已请求打开客户端：" + self._api_display_name(client) + "。")

        self._run(work, done, "正在核对当前 API 客户端和已导入配置…")

    def _delete_api_client(self):
        if self.busy:
            return
        client = self._api_client
        client_id = getattr(client, "client_id", "")
        if self.agent.get() != API_TARGET_LABEL or not client_id:
            self._error("请先在 Codex API 目标中选择要删除的具体客户端。")
            return
        context = self._api_context()
        name = self._api_display_name(client)

        def failed(error):
            self._error("删除客户端未完成，当前选择保持不变。\n" + error)

        def committed(value):
            result, clients = value
            if result.client_id != client_id:
                self._error("删除结果与所选客户端身份不一致，请刷新列表核对；未切换当前选择。")
                return
            if self._api_identity(self._api_client) == client_id:
                self._api_client = None
                self._api_selection_required = True
                self.preferences["api_client_selection_required"] = True
                self.api_client_name.set("尚未选择独立客户端，请重新选择或新建")
                if self.agent.get() == API_TARGET_LABEL:
                    self.directory.set("")
                self._clear_preview()
                self.last_import_plan = self.last_import_outcome = None
                if getattr(self, "result_window", None) is not None:
                    self.result_window.withdraw()
            if self.preferences.get("api_client_id") == client_id:
                self.preferences.pop("api_client_id", None)
            remaining = self._api_clients if clients is None else clients
            self._set_api_clients(item for item in remaining if self._api_identity(item) != client_id)
            self._sync_login_controls()
            saved = self._save_preferences()
            summary = name + " 已删除。" + " ".join(result.notes)
            if result.retained_count:
                summary += f"\n保留 {result.retained_count} 项源码、共享资料或无法确认归属的内容。"
            if clients is None:
                summary += "\n客户端列表刷新失败，请点击刷新；未自动选择其他客户端。"
            if not saved:
                summary += "\n保存选择偏好失败，下次请重新核对客户端。"
            self.status.set(summary)

        def prepared(value):
            plan, preview = value
            if self._api_context() != context:
                self.status.set("客户端选择已改变，本次未删除任何内容。")
                return
            if plan.client_id != client_id:
                self._error("删除预览与所选客户端身份不一致，未删除任何内容。")
                return
            if plan.needs_quit or plan.running_pids:
                self._error("请先完全退出所选客户端：" + name + "，并结束该客户端正在执行的任务，再重试删除。")
                return
            message = ("客户端：" + name + "\n\n将移除：此客户端入口、专属 API 配置、聊天记录与项目列表。"
                "\n保留：项目源码、配置助手源码、原 ChatGPT、共享通用配置、规则、技能及其他客户端。\n\n"
                + preview + "\n\n删除后无法在本程序内撤销，恢复方式以以上预览说明为准。是否继续？")
            if not messagebox.askyesno("删除 API 客户端", message, icon="warning", default="no", parent=self):
                self.status.set("已取消删除客户端：" + name + "。")
                return
            if self._api_context() != context:
                self.status.set("客户端选择已改变，本次未删除任何内容。")
                return

            def commit():
                result = api_client_facade.commit_api_delete(plan)
                try:
                    clients = api_client_facade.list_codex_api_clients()
                except Exception:
                    # Deletion has finished; a failed refresh must not report it as failed.
                    clients = None
                return result, clients

            self._run(commit, committed, "正在删除所选 API 客户端…", failed=failed)

        def prepare():
            plan = api_client_facade.prepare_api_delete(client, keep_history=False)
            return plan, api_client_facade.preview_api_delete(plan)

        self._run(prepare, prepared, "正在核对所选客户端的删除范围…", failed=failed)

    def _prepare_api_import(self, *, payload=None):
        if self.busy:
            return
        original = self._original_codex_directory
        bound = self._api_client
        context = self._api_context()
        preferred_id = self.preferences.get("api_client_id", "")
        selection_required = self._api_selection_required

        def usable(client):
            if not client.available or client.directory is None:
                return False
            path = Path(client.directory)
            if not path.is_absolute():
                return False
            return not original or path.resolve() != Path(original).expanduser().resolve()

        def work():
            clients = api_client_facade.list_codex_api_clients()
            if bound:
                client = api_client_facade.refresh_api_client(bound)
                if (self._api_identity(client) != self._api_identity(bound)
                        or client.directory != bound.directory or client.launcher != bound.launcher):
                    raise ConfigError("当前绑定的 API 客户端身份无法确认，未切换到其他客户端。")
            elif selection_required:
                return clients, None
            elif preferred_id:
                client = next((item for item in clients if self._api_identity(item) == preferred_id), None)
            else:
                client = clients[0] if len(clients) == 1 else None
            if client is None:
                if clients or preferred_id:
                    return clients, None
                client = create_codex_api(new_instance=True, base_directory=Path(original) if original else None)
            if (getattr(client, "installed", False) and getattr(client, "legacy", False)
                    and not client.available):
                notes = " ".join(client.notes)
                raise ConfigError((notes + " " if notes else "") + UNSUPPORTED_LEGACY_HINT)
            if not usable(client):
                notes = " ".join(client.notes)
                raise ConfigError("未能准备可用的 Codex API 独立客户端。" + notes)
            return clients, client

        def done(result):
            clients, client = result
            self._set_api_clients(clients)
            if client is not None:
                self._remember_api_client(client)
            if self._api_context() != context:
                self.status.set("独立客户端已准备，目标软件已更改，本次未继续导入。")
                return
            if client is None:
                self._api_selection_needed(clients)
                return
            self._api_client_ready(client)
            if payload is None:
                self._apply()
            else:
                self._apply(payload=payload)

        self._run(work, done, "正在准备 Codex API 独立客户端，完成后继续导入…")

    def _choose_codex_application(self):
        if self.busy:
            return
        if self._api_client is None:
            self._error("请先选择需要重新定位本体的 API 客户端。")
            return
        context = self._api_context()
        if sys.platform == "darwin":
            selected = filedialog.askdirectory(parent=self, title="选择已安装的 Codex.app", initialdir="/Applications")
        else:
            selected = filedialog.askopenfilename(parent=self, title="选择已安装的 Codex 可执行文件",
                filetypes=[("Codex 可执行文件", "*.exe"), ("所有文件", "*")])
        if selected:
            if self._api_context() != context:
                self._error("客户端选择已改变，请为当前客户端重新指定本体。")
                return
            self._create_api_client(Path(selected))

    def _choose_directory(self):
        current = Path(self.directory.get().strip()).expanduser()
        value = filedialog.askdirectory(parent=self, initialdir=str(current if current.is_dir() else Path.home()))
        if value:
            self.directory.set(value)

    def _target(self):
        path = Path(self.directory.get()).expanduser()
        if not self.directory.get().strip() or not path.is_absolute():
            if self.agent.get() == API_TARGET_LABEL:
                raise ConfigError("请先发现或创建可用的 Codex API 独立客户端。")
            raise ConfigError("请选择有效的绝对配置目录。")
        if self.agent.get() == API_TARGET_LABEL:
            client = self._api_client
            if (not client or not client.available or client.directory is None
                    or path.resolve() != Path(client.directory).resolve()
                    or (self._original_codex_directory
                        and path.resolve() == Path(self._original_codex_directory).expanduser().resolve())):
                raise ConfigError("Codex API 目标与独立客户端配置目录不一致，请重新发现或创建客户端。")
        return path.absolute()

    def _payload(self):
        return self.selection.payload()

    def _payload_reader(self):
        selection = self.selection
        # Catalogs are owned read-only views; only selection state changes in the UI.
        snapshot = ModelSelection(gateway=selection.gateway, imported_payload=selection.imported_payload,
            selected=set(selection.selected), key_index=selection.key_index, default_model=selection.default_model)
        return snapshot.payload

    def _operation_context(self):
        return (self.agent.get(), self.directory.get(),
                self._api_identity(self._api_client) if self.agent.get() == API_TARGET_LABEL else None)

    def _password(self, title="设置加密密码"):
        if not self.password.get() and not self.confirm.get():
            dialog = PasswordDialog(self, title)
            if dialog.result is None:
                return None
            return dialog.result
        password = self.password.get()
        if len(password) < 8 or len(password.encode("utf-8")) > 1024 or password != self.confirm.get():
            raise ConfigError("请输入至少 8 个字符的密码，且两次输入必须相同，不能超过 1024 字节。")
        return password

    def _preview(self):
        if self.busy:
            return
        try:
            target_label = self.agent.get()
            target = self._target()
            api_target = target_label == API_TARGET_LABEL
            client = self._api_client if api_target else None
            client_name = self._api_display_name(client) if api_target else ""
            agent, reader, context = self._agent_id(), self._payload_reader(), self._operation_context()
        except (ConfigError, OSError) as error:
            self._error(str(error) if isinstance(error, ConfigError) else '无法读取目标软件配置，请检查目录权限和文件状态。')
            return

        def work():
            payload = reader()
            return (api_client_facade.preview_api_client(client, payload) if api_target
                    else preview_agent(agent, target, payload))

        def done(text):
            if self._operation_context() != context:
                self.status.set("目标选择已改变，本次未显示旧目标的预览。")
                return
            self._clear_preview()
            self.preview_window.title("预览配置 · " + target_label + (" · " + client_name if client_name else ""))
            self.preview.configure(state="normal")
            identity = f"目标软件：{target_label}\n"
            if client_name:
                identity += "当前客户端：" + client_name + "\n"
            self.preview.insert("1.0", identity + f"配置目录：{target}\n\n" + text)
            self.preview.configure(state="disabled")
            self.preview_window.deiconify()
            self.preview_window.lift()
            self.status.set("预览包含可导入模型和跳过原因，密钥已隐藏。")

        self._run(lambda: _read_preparation(work, "无法读取目标软件配置，请检查目录权限和文件状态。"),
                  done, "正在准备配置预览…", clear_password=False)

    def _test(self):
        try:
            agent = self._agent_id()
            plan = prepare_import(agent, self._payload())
            if plan.payload is None:
                self._show_import_result(agent, plan)
                return
            if plan.default_changed:
                reason = next(row.reason for row in plan.skipped if row.name == plan.requested_default)
                raise ConfigError(f"默认模型 {plan.requested_default} 无法用于当前软件：{reason}\n"
                                  "请先选择可导入的默认模型，或完成一键导入后再实测。")
        except ConfigError as error:
            self._error(str(error))
            return
        protocol = AGENTS[agent].protocol
        self._run(lambda: test_model(plan.payload, protocol, agent=agent), self.status.set,
                  f"正在实测 {plan.default_model}，可能消耗少量模型额度…")

    def _show_import_result(self, agent, plan, backup=None, error=None, recovered=False,
                            *, target_label=None, directory=None, client_name=None):
        target_label = target_label or self.agent.get()
        directory = directory if directory is not None else self.directory.get()
        if client_name is None:
            client_name = self._api_display_name() if target_label == API_TARGET_LABEL and self._api_client else ""
        self.last_import_plan = plan
        self.last_import_outcome = "failed" if error else "success" if plan.accepted else "empty"
        if error:
            summary = f"配置导入失败，未标记任何模型为成功；跳过 {len(plan.skipped)} 个。\n{error}"
        elif plan.accepted:
            summary = f"配置已导入 {len(plan.accepted)} 个，跳过 {len(plan.skipped)} 个。请重开目标软件并新建会话。"
            if target_label == API_TARGET_LABEL:
                summary += "\n已替换此客户端原来的来源、模型和密钥，只保留本次导入。"
            if plan.default_changed:
                summary += f"\n原默认模型 {plan.requested_default} 不兼容，已改用 {plan.default_model}。"
            if agent == "codex" and recovered:
                summary += "\n检测到本地 Codex 配置异常，已自动修复后导入。"
            summary += "\n备份：" + str(backup) if backup else "\n本次未备份旧配置。"
            summary += "\n已写入配置，未进行联网调用测试；实际可用性取决于上游接口、授权与额度。"
            if agent == "pi":
                summary += (f"\npi：保留其他来源的账号与默认选择，以及思考偏好。输入 /model 选择 {PI_PROVIDER} 下的模型；"
                            "Ctrl+P 保留原切换范围并加入导入模型，原来未限制时仍可切换全部可用模型。")
            if agent == "siyuan":
                summary += "\n思源笔记：已同步自定义 API 和全部已选模型；重启思源后可在 AI 设置中切换模型。"
        else:
            summary = f"没有可导入的模型，已跳过 {len(plan.skipped)} 个，未修改任何配置。"
        summary += f"\n目标软件：{target_label}"
        if client_name:
            summary += "\n当前客户端：" + client_name
        summary += f"\n配置目录：{directory}"
        self.status.set(summary.splitlines()[0] + ("详见导入结果。" if plan.accepted or plan.skipped else ""))
        if self.result_window is None or not self.result_window.winfo_exists():
            self.result_window = tk.Toplevel(self, background=BG)
            self.result_window.geometry("960x540")
            self.result_window.minsize(760, 400)
            self.result_window.protocol("WM_DELETE_WINDOW", self.result_window.withdraw)
            shell, _ = self._card(self.result_window, "导入结果", expand=True, padx=14, pady=14)
            self.result_summary = tk.StringVar()
            summary_label = ttk.Label(shell, textvariable=self.result_summary, style="Card.TLabel", wraplength=880)
            summary_label.pack(anchor="w", pady=(0, 12))
            footer = ttk.Frame(shell, style="Card.TFrame")
            footer.pack(side="bottom", fill="x", pady=(10, 0))
            frame = self._bordered(shell)
            frame.pack(fill="both", expand=True)
            self.result_tree = ttk.Treeview(frame, columns=("model", "result", "reason"), show="headings", selectmode="browse")
            self.result_tree.tag_configure("success", foreground=SUCCESS)
            self.result_tree.tag_configure("skipped", foreground=MUTED)
            self.result_tree.tag_configure("failed", foreground=DANGER)
            for column, title, width in (("model", "模型", 260), ("result", "结果", 80), ("reason", "说明", 680)):
                self.result_tree.heading(column, text=title)
                self.result_tree.column(column, width=width, minwidth=70, stretch=column == "reason")
            vertical = ttk.Scrollbar(frame, orient="vertical", command=self.result_tree.yview)
            horizontal = ttk.Scrollbar(frame, orient="horizontal", command=self.result_tree.xview)
            self.result_tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
            self.result_tree.grid(row=0, column=0, sticky="nsew")
            vertical.grid(row=0, column=1, sticky="ns")
            horizontal.grid(row=1, column=0, sticky="ew")
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(0, weight=1)
            self.result_detail = tk.StringVar(value="选择模型可查看完整说明。")
            detail_label = ttk.Label(footer, textvariable=self.result_detail, style="CardMuted.TLabel", wraplength=880)
            detail_label.pack(anchor="w")
            def wrap(event):
                summary_label.configure(wraplength=max(event.width - 28, 300))
                detail_label.configure(wraplength=max(event.width - 28, 300))
            shell.bind("<Configure>", wrap)
            def detail(_):
                selected = self.result_tree.selection()
                if selected:
                    values = self.result_tree.item(selected[0], "values")
                    self.result_detail.set(f"{values[0]}：{values[2]}")
            self.result_tree.bind("<<TreeviewSelect>>", detail)
            self.result_close = ttk.Button(footer, text="关闭", command=self.result_window.withdraw)
            self.result_close.pack(anchor="e", pady=(8, 0))
        self.result_window.title("导入结果 · " + target_label + (" · " + client_name if client_name else ""))
        self.result_summary.set(summary)
        self.result_detail.set("选择模型可查看完整说明。")
        self.result_tree.delete(*self.result_tree.get_children())
        for name in plan.accepted:
            self.result_tree.insert("", "end", values=(name, "未导入" if error else "已导入",
                error or "已写入配置，未进行联网调用测试。"), tags=("failed" if error else "success",))
        for row in plan.skipped:
            self.result_tree.insert("", "end", values=(row.name, "已跳过", row.reason), tags=("skipped",))
        self.result_window.deiconify()
        self.result_window.lift()

    def _backup_location(self, agent):
        name = f"{agent}-{dt.datetime.now():%Y%m%d-%H%M%S}.cproxybackup"
        selected = filedialog.asksaveasfilename(parent=self, title="保存原配置备份",
            initialdir=self._initial_directory("backup"), initialfile=name,
            defaultextension=".cproxybackup", filetypes=[("配置备份", "*.cproxybackup")])
        if not selected:
            return None
        path = Path(selected).absolute()
        self._remember_path("backup", path)
        return path

    def _apply(self, *, payload=None):
        if self.busy:
            return
        self.last_codex_recovery = False
        if self.result_window is not None:
            self.result_window.withdraw()
        try:
            agent, target_label = self._agent_id(), self.agent.get()
            api_target = target_label == API_TARGET_LABEL
            client = self._api_client if api_target else None
            needs_client = api_target and (not client or not client.available or client.directory is None)
            target = None if needs_client else self._target()
            context = self._operation_context()
            reader = self._payload_reader() if payload is None else lambda: payload
            backup, encrypted = self.backup_enabled.get(), self.backup_encrypted.get()
        except (ConfigError, OSError) as error:
            self._error(str(error) if isinstance(error, ConfigError) else '无法读取目标软件配置，请检查目录权限和文件状态。')
            return

        def work():
            connection = reader()
            if needs_client:
                return None, prepare_import(agent, connection), connection
            prepared = (api_client_facade.prepare_api_import(client, connection) if api_target
                        else prepare_agent_import(agent, target, connection))
            return prepared, prepared.plan, connection

        def prepared_done(value):
            prepared, plan, connection = value
            if self._operation_context() != context:
                self.status.set("目标选择已改变，本次未继续导入。")
                return
            if needs_client:
                if plan.payload is None:
                    self._show_import_result(agent, plan, target_label=target_label, directory="")
                else:
                    self._prepare_api_import(payload=connection)
                return
            client_name = self._api_display_name(getattr(prepared, "client", client)) if api_target else ""
            if plan.payload is None:
                self._show_import_result(agent, plan, target_label=target_label, directory=prepared.directory,
                                         client_name=client_name)
                return
            recovered = prepared.recovered
            self.last_codex_recovery = recovered
            try:
                password = self._password("设置备份密码") if backup and encrypted else None
                if backup and encrypted and password is None:
                    return
                location = self._backup_location(agent) if backup else None
                if backup and location is None:
                    return
            except (ConfigError, OSError) as error:
                self._error(str(error) if isinstance(error, ConfigError) else "无法读取目标软件配置，请检查目录权限和文件状态。")
                return
            if self._operation_context() != context:
                self.status.set("目标选择已改变，本次未继续导入。")
                return

            def done(path):
                saved = self._save_preferences()
                if plan.default_changed and self._operation_context() == context:
                    self.model.set(plan.default_model)
                self._show_import_result(agent, plan, backup=path, recovered=recovered,
                    target_label=target_label, directory=prepared.directory, client_name=client_name)
                if not saved:
                    self.status.set(self.status.get() + "\n保存路径偏好失败，下次可能无法记住。")

            self._run(lambda: (api_client_facade.commit_api_import(prepared, password, backup=backup, backup_path=location)
                               if api_target else commit_agent_import(prepared, password, backup=backup, backup_path=location)),
                done, f"正在导入 {len(plan.accepted)} 个兼容模型，跳过 {len(plan.skipped)} 个…",
                failed=lambda error: self._show_import_result(agent, plan, error=error, recovered=recovered,
                    target_label=target_label, directory=prepared.directory, client_name=client_name))

        self._run(lambda: _read_preparation(work, "无法读取目标软件配置，请检查目录权限和文件状态。"),
                  prepared_done, "正在检查所选模型和目标配置…", clear_password=False)

    def _switch_login(self, mode):
        if self.busy:
            return
        try:
            if self._agent_id() != "codex":
                raise ConfigError("登录方式切换目前仅支持 GPT / Codex。")
            if self.agent.get() == API_TARGET_LABEL:
                raise ConfigError("独立 API 客户端只保留最近导入的来源，请重新导入所需来源。OAuth 登录请使用 GPT / Codex 目标。")
            target, context = self._target(), self._operation_context()
            backup, encrypted = self.backup_enabled.get(), self.backup_encrypted.get()
        except (ConfigError, OSError) as error:
            self._error(str(error) if isinstance(error, ConfigError) else '无法读取 Codex 配置，请检查目录权限。')
            return

        def prepared(_):
            if self._operation_context() != context:
                self.status.set("目标选择已改变，本次未切换登录方式。")
                return
            try:
                password = self._password("设置备份密码") if backup and encrypted else None
                if backup and encrypted and password is None:
                    return
                location = self._backup_location("codex") if backup else None
                if backup and location is None:
                    return
            except (ConfigError, OSError) as error:
                self._error(str(error) if isinstance(error, ConfigError) else "无法读取 Codex 配置，请检查目录权限。")
                return
            if self._operation_context() != context:
                self.status.set("目标选择已改变，本次未切换登录方式。")
                return
            label = {"oauth": "OAuth 官方登录", "cliproxyapi": "CLIProxyAPI", "magpie": "Magpie"}[mode]

            def done(path):
                self._clear_preview()
                summary = "已切换为" + label + "配置。请重开 GPT / Codex 并新建会话。"
                if mode == "oauth":
                    summary += "未登录或登录失效时，请在客户端完成官方登录。"
                summary += "\n备份：" + str(path) if path else "\n本次未备份旧配置。"
                if not self._save_preferences():
                    summary += "\n保存路径偏好失败，下次可能无法记住。"
                self.status.set(summary)

            self._run(lambda: switch_codex_login(target, mode, password, backup=backup, backup_path=location),
                      done, "正在切换为" + label + "配置…")

        self._run(lambda: _read_preparation(lambda: validate_codex_login(target, mode),
                    "无法读取 Codex 配置，请检查目录权限。"),
                  prepared, "正在检查登录方式和目标配置…", clear_password=False)

    def _restore(self):
        if self.busy:
            return
        try:
            agent, target = self._agent_id(), self._target()
            target_label = self.agent.get()
            api_target = target_label == API_TARGET_LABEL
            client = self._api_client if api_target else None
            context = self._operation_context()
            client_name = self._api_display_name(client) if api_target else target_label
            selected = filedialog.askopenfilename(parent=self, title="选择配置备份",
                initialdir=self._initial_directory("backup"), filetypes=[("配置备份", "*.cproxybackup *.json"), ("所有文件", "*")])
            if not selected:
                return
            selected_path = Path(selected).absolute()
        except (ConfigError, OSError) as error:
            self._error(str(error) if isinstance(error, ConfigError) else "无法读取备份文件。")
            return

        def prepare(content, password):
            return (api_client_facade.prepare_api_restore(client, content, password) if api_target
                    else prepare_agent_restore(agent, target, content, password))

        def prepared_done(prepared, password):
            if self._operation_context() != context:
                self.status.set("目标选择已改变，本次未恢复备份。")
                return
            try:
                location = self._backup_location(agent)
                if location is None:
                    return
                if location.resolve() == selected_path.resolve():
                    raise ConfigError("恢复前的备份不能覆盖正在恢复的备份文件，请选择其他文件名。")
            except (ConfigError, OSError) as error:
                self._error(str(error) if isinstance(error, ConfigError) else "无法读取备份文件。")
                return
            if self._operation_context() != context:
                self.status.set("目标选择已改变，本次未恢复备份。")
                return
            self._run(lambda: (api_client_facade.commit_api_restore(prepared, password, backup_path=location)
                               if api_target else commit_agent_restore(prepared, password, backup_path=location)),
                lambda path: self.status.set(client_name + " 恢复完成。恢复前的状态已保存：" + str(path)), "正在恢复备份…")

        def loaded(value):
            content, encrypted, prepared = value
            if self._operation_context() != context:
                self.status.set("目标选择已改变，本次未恢复备份。")
                return
            if not encrypted:
                prepared_done(prepared, None)
                return
            password = simpledialog.askstring(TITLE, "输入备份的解密密码", show="•", parent=self)
            if password is None:
                return
            self._run(lambda: _read_preparation(lambda: prepare(content, password), "无法读取备份文件。"),
                lambda value: prepared_done(value, password), "正在解密并检查备份…", clear_password=False)

        def load():
            content = read_bytes(selected_path, MAX_FILE_BYTES)
            encrypted = is_encrypted(content)
            return content, encrypted, None if encrypted else prepare(content, None)

        self._run(lambda: _read_preparation(load, "无法读取备份文件。"), loaded,
                  "正在读取并检查备份…", clear_password=False)

    def _export(self):
        if self.busy:
            return
        try:
            payload = self._payload()
            encrypted = self.export_encrypted.get()
            previous = self.preferences.get("export_filename", "模型节点")
            if not isinstance(previous, str) or not previous:
                previous = "模型节点"
            initialfile = Path(previous).stem + (".cproxy" if encrypted else ".json")
            selected = filedialog.asksaveasfilename(parent=self, title="导出所选模型",
                initialdir=self._initial_directory("export"),
                initialfile=initialfile,
                defaultextension=".cproxy" if encrypted else ".json",
                filetypes=[("加密模型节点", "*.cproxy")] if encrypted else [("明文模型节点（包含 API 密钥）", "*.json")])
            if not selected:
                return
            target = Path(selected).absolute()
            directory = self._target()
            protected = (api_client_facade.api_protected_files(self._api_client) if self.agent.get() == API_TARGET_LABEL
                         else {directory / name for name in protected_agent_files(self._agent_id())})
            if target.resolve() in {p.resolve() for p in protected}:
                raise ConfigError("不能用导出文件覆盖客户端配置。")
            password = self._password("设置导出密码") if encrypted else None
            if encrypted and password is None:
                return
        except ConfigError as error:
            self._error(str(error))
            return
        def done(_):
            saved = self._remember_path("export", target)
            self.status.set(("已加密导出：" if encrypted else "已明文导出（包含 API 密钥，请妥善保存）：") + str(target) +
                            ("" if saved else "保存路径偏好失败，下次可能无法记住。"))
        self._run(lambda: atomic_write(target, encode_document(payload, password).encode("utf-8")),
                  done, "正在导出所选模型…")

    def _import(self):
        if self.busy:
            return
        if getattr(self, "import_window", None) and self.import_window.winfo_exists():
            self.import_window.lift()
            return
        window = self.import_window = tk.Toplevel(self, background=BG)
        window.title("导入模型")
        window.geometry("720x460")
        window.minsize(640, 400)
        window.transient(self)
        frame, _ = self._card(window, "导入模型", expand=True, padx=14, pady=14)
        ttk.Label(frame, text="从网页获取，或导入程序导出的加密 / 明文节点。", style="CardMuted.TLabel").pack(anchor="w")
        row = ttk.Frame(frame, style="Card.TFrame")
        row.pack(fill="x", pady=12)
        self._button(row, "网页获取", lambda: (window.destroy(), self._fetch())).pack(side="left")
        self._button(row, "选择文件…", self._import_file).pack(side="left", padx=8)
        self._button(row, "粘贴剪贴板", self._paste_import).pack(side="left")
        ttk.Label(frame, text="将节点信息粘贴到下方，也可直接拖入一个文件：", style="Card.TLabel").pack(anchor="w")
        border, self.import_text = self._text(frame, height=8, width=1, wrap="word")
        border.pack(fill="both", expand=True, pady=8)
        scroll = ttk.Scrollbar(border, orient="vertical", command=self.import_text.yview)
        self.import_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.import_text.pack(fill="both", expand=True)
        self.import_text.drop_target_register(DND_FILES, DND_TEXT)
        self.import_text.dnd_bind("<<Drop:DND_Files>>", self._drop_files)
        self.import_text.dnd_bind("<<Drop:DND_Text>>", self._drop_text)
        row = ttk.Frame(frame, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="加密文件自动询问密码，密码不会保存。", style="CardMuted.TLabel").pack(side="left")
        self._button(row, "导入模型", lambda: self._import_content(self.import_text.get("1.0", "end")), True).pack(side="right")

    def _paste_import(self):
        if self.busy:
            return
        try:
            text = self.clipboard_get()
            if len(text.encode("utf-8")) > MAX_FILE_BYTES:
                raise ConfigError("剪贴板内容过大。")
            self.import_text.delete("1.0", "end")
            self.import_text.insert("1.0", text)
        except (tk.TclError, ConfigError):
            self._error("剪贴板没有有效的节点文本，或内容过大。")

    def _import_file(self, path=None):
        if self.busy:
            return
        selected = path or filedialog.askopenfilename(parent=self, title="导入模型节点",
            filetypes=[("模型节点", "*.cproxy *.json"), ("所有文件", "*")])
        if not selected:
            return
        try:
            self._import_content(read_bytes(Path(selected).expanduser().absolute(), MAX_FILE_BYTES))
        except (ConfigError, OSError):
            self._error("无法读取所选节点文件，请检查路径、权限及文件大小。")

    def _drop_files(self, event):
        if self.busy:
            return "none"
        try:
            paths = self.tk.splitlist(event.data)
            if len(paths) != 1:
                raise ConfigError("请一次拖入一个模型节点文件。")
            self._import_file(paths[0])
        except (ConfigError, tk.TclError) as error:
            self._error(str(error))
        return "copy"

    def _drop_text(self, event):
        self._import_content(event.data)
        return "copy"

    def _import_content(self, content):
        if self.busy:
            return
        try:
            encrypted = is_encrypted(content)
            password = simpledialog.askstring(TITLE, "输入模型节点的解密密码", show="•", parent=self) if encrypted else None
            if encrypted and password is None:
                return
        except ConfigError as error:
            self._error(str(error))
            return
        def done(payload):
            source = payload.get("source", "cliproxyapi")
            self.source.set(next(label for label, key in SOURCES.items() if key == source))
            self.selection.use_connection(payload)
            self.keys.configure(values=("导入节点的客户端密钥",))
            self.keys.current(0)
            self._selection_changed()
            if getattr(self, "import_window", None) and self.import_window.winfo_exists():
                self.import_window.destroy()
            self.status.set("已导入模型节点，可调整勾选后配置目标软件。")
        self._run(lambda: validate_connection(decode_document(content, password)), done, "正在读取模型节点…")

    def _copy_access(self):
        try:
            payload = self._payload()
        except ConfigError as error:
            self._error(str(error))
            return
        text = json.dumps({"接口地址（OpenAI 兼容）": payload["base_url"],
            "接口地址（Anthropic 兼容）": payload["base_url"][:-3], "API 密钥": payload["api_key"],
            "默认模型": payload["model"], "已选模型": [r["slug"] for r in payload["catalog"]["models"]]}, ensure_ascii=False, indent=2)
        self.clipboard_clear()
        self.clipboard_append(text)
        self.status.set("接口地址、完整密钥和所选模型已复制。请只粘贴到你信任的软件设置中。")

    def _error(self, message):
        self.status.set(message)
        self.status_label.configure(foreground=DANGER)
        messagebox.showerror(TITLE, message, parent=self)

    def _run(self, worker, done, status, failed=None, *, clear_password=True):
        if self.busy:
            return
        self.busy = True
        self.widgets = [widget for widget in self.widgets if widget.winfo_exists()]
        states = [(widget, widget.cget("state")) for widget in self.widgets]
        for widget, _ in states:
            widget.configure(state="disabled")
        self.status.set(status)
        self.progress.pack(side="right", padx=(16, 0))
        self.progress.start(14)
        result = queue.Queue()
        def work():
            try:
                result.put((True, worker()))
            except ConfigError as error:
                result.put((False, str(error)))
            except OSError:
                result.put((False, "文件操作失败，请检查目录权限、磁盘空间和文件状态。"))
            except Exception:
                result.put((False, "操作失败，请检查后台或目标软件的配置格式。"))
        poll_interval = 8
        def poll():
            nonlocal poll_interval
            try:
                success, value = result.get_nowait()
            except queue.Empty:
                poll_interval = poll_interval + 8 if poll_interval < 32 else 80
                self.after(poll_interval, poll)
                return
            self.busy = False
            self.progress.stop()
            self.progress.pack_forget()
            for widget, state in states:
                if widget.winfo_exists():
                    widget.configure(state=state)
            if clear_password:
                self.password.set("")
                self.confirm.set("")
            if success:
                done(value)
            else:
                if failed:
                    failed(value)
                else:
                    self._error(value)
        threading.Thread(target=work, daemon=True).start()
        self.after(poll_interval, poll)

    def _close(self):
        if self.busy:
            self.status.set("当前操作尚未完成，请等待后再关闭。")
            return
        self._save_preferences()
        self.selection.clear()
        self.password.set("")
        self.confirm.set("")
        self.magpie_api_key.set("")
        self.destroy()


class PasswordDialog(simpledialog.Dialog):
    def body(self, master):
        ttk.Label(master, text="至少 8 个字符；密码不保存，请妥善保管。").grid(row=0, columnspan=2, pady=(0, 10))
        ttk.Label(master, text="密码").grid(row=1, column=0, sticky="w")
        self.first = ttk.Entry(master, show="•", width=30)
        self.first.grid(row=1, column=1, padx=8, pady=5)
        ttk.Label(master, text="确认密码").grid(row=2, column=0, sticky="w")
        self.second = ttk.Entry(master, show="•", width=30)
        self.second.grid(row=2, column=1, padx=8, pady=5)
        return self.first

    def validate(self):
        value = self.first.get()
        if len(value) < 8 or len(value.encode("utf-8")) > 1024 or value != self.second.get():
            messagebox.showerror(TITLE, "密码至少 8 个字符、不能超过 1024 字节，且两次输入须相同。", parent=self)
            return False
        return True

    def apply(self):
        self.result = self.first.get()


def main():
    if sys.argv[1:2] in (["--codex-api-launch"], ["--browser-reader"]):
        from .cli import main as cli_main
        cli_main()
        return
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--management-url", default="")
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--self-check-report", type=Path)
    options = parser.parse_args()
    preferences = tempfile.TemporaryDirectory(prefix="cliproxy-check-preferences-") if options.self_check else nullcontext()
    with preferences as check_directory:
        try:
            app = App(management_address=options.management_url,
                      preferences_path=Path(check_directory) / "preferences.json" if check_directory else None)
        except (tk.TclError, RuntimeError):
            raise SystemExit("桌面组件无法启动，请使用包含 Tk 的 Python 3.11 以上环境。") from None
        if options.self_check:
            from .self_check import run_self_check
            app.withdraw()
            failed = False
            try:
                report = run_self_check(app)
            except Exception as error:
                failed = True
                report = {"version": VERSION, "error": str(error)}
            finally:
                app.destroy()
            if options.self_check_report:
                options.self_check_report.parent.mkdir(parents=True, exist_ok=True)
                options.self_check_report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(report, ensure_ascii=False))
            if failed:
                raise SystemExit(1)
        else:
            app.after(0, app._load_api_target_choices)
            app.mainloop()
