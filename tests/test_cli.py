"""Entry routing uses fake handlers; no app, browser or API client is started."""
import builtins
from contextlib import contextmanager
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

from cliproxy_config import cli
from cliproxy_config.crypto import ConfigError


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def without_gui_imports():
    original = builtins.__import__
    def load(name, *args, **kwargs):
        if name in {"gui", "cliproxy_config.gui", "tkinter", "tkinterdnd2"}:
            raise AssertionError("background success imported the interface")
        return original(name, *args, **kwargs)
    with mock.patch("builtins.__import__", side_effect=load):
        yield


class CLITests(unittest.TestCase):
    def test_importing_dispatcher_loads_no_gui_or_domain_modules(self):
        code = '''import importlib.abc
import sys
sys.path.insert(0, ROOT)
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.',1)[0] in {'tkinter','tkinterdnd2'} or fullname in {
            'cliproxy_config.gui','cliproxy_config.browser','cliproxy_config.codex_api','cliproxy_config.crypto'}:
            raise AssertionError('dispatcher imported a domain module')
sys.meta_path.insert(0,Guard())
import cliproxy_config.cli
print('lightweight dispatcher imported')
'''.replace("ROOT", repr(str(ROOT)))
        result = subprocess.run([sys.executable, "-B", "-I", "-c", code], capture_output=True,
                                text=True, timeout=10, check=True)
        self.assertEqual(result.stdout.strip(), "lightweight dispatcher imported")

    def test_browser_reader_preserves_all_arguments_without_loading_gui(self):
        arguments = ["fixture-page", "fixture-origin", "fixture-result", "--magpie", "known-api", "need-key", "--login-only"]
        handler = mock.Mock()
        with mock.patch.dict(sys.modules, {"cliproxy_config.browser": SimpleNamespace(browser_main=handler)}), \
                mock.patch.object(sys, "argv", ["helper", "--browser-reader", *arguments]), without_gui_imports():
            cli.main()
        handler.assert_called_once_with(arguments)

    def test_api_launch_success_calls_only_bound_handler_without_gui(self):
        manifest = "fixture-manifest.json"
        handler = mock.Mock()
        with mock.patch.dict(sys.modules, {"cliproxy_config.codex_api": SimpleNamespace(run_managed_client=handler)}), \
                mock.patch.object(sys, "argv", ["helper", "--codex-api-launch", manifest]), without_gui_imports():
            cli.main()
        handler.assert_called_once_with(Path(manifest))

    def test_api_argument_errors_keep_existing_message_and_do_not_import_backend(self):
        for arguments in (["--codex-api-launch"], ["--codex-api-launch", "one", "two"]):
            with self.subTest(argument_count=len(arguments)), mock.patch.object(sys, "argv", ["helper", *arguments]), \
                    mock.patch.dict(sys.modules, {"cliproxy_config.codex_api": None}), without_gui_imports():
                with self.assertRaises(SystemExit) as caught:
                    cli.main()
            self.assertEqual(str(caught.exception), "请提供 Codex API 启动配置。")

    def test_api_failure_shows_existing_dialog_and_never_runs_twice(self):
        error_type = type("FixtureTclError", (Exception,), {})
        show = mock.Mock()
        handler = mock.Mock(side_effect=ConfigError("fixture launch failure"))
        with mock.patch.dict(sys.modules, {
                "cliproxy_config.codex_api": SimpleNamespace(run_managed_client=handler),
                "tkinter": SimpleNamespace(TclError=error_type, messagebox=SimpleNamespace(showerror=show))}), \
                mock.patch.object(sys, "argv", ["helper", "--codex-api-launch", "fixture"]):
            with self.assertRaises(SystemExit) as caught:
                cli.main()
        self.assertEqual(str(caught.exception), "fixture launch failure")
        show.assert_called_once_with("Codex API 无法启动", "fixture launch failure")
        handler.assert_called_once_with(Path("fixture"))

    def test_unavailable_error_dialog_preserves_launch_error(self):
        handler = mock.Mock(side_effect=ConfigError("fixture launch failure"))
        error_type = type("FixtureTclError", (Exception,), {})
        for module in (None, SimpleNamespace(TclError=error_type, messagebox=SimpleNamespace(showerror=mock.Mock(side_effect=error_type)))):
            with self.subTest(dialog_available=module is not None), mock.patch.dict(sys.modules, {
                    "cliproxy_config.codex_api": SimpleNamespace(run_managed_client=handler), "tkinter": module}), \
                    mock.patch.object(sys, "argv", ["helper", "--codex-api-launch", "fixture"]):
                with self.assertRaisesRegex(SystemExit, "fixture launch failure"):
                    cli.main()

    def test_normal_gui_help_and_self_check_delegate_unchanged(self):
        for arguments in ([], ["--help"], ["--self-check", "--self-check-report", "fixture-report"],
                          ["--management-url", "fixture-management"]):
            handler = mock.Mock()
            original = ["helper", *arguments]
            with self.subTest(arguments=arguments), mock.patch.dict(sys.modules, {
                    "cliproxy_config.gui": SimpleNamespace(main=handler)}), mock.patch.object(sys, "argv", original):
                cli.main()
                self.assertEqual(sys.argv, original)
            handler.assert_called_once_with()

    def test_both_executable_and_package_entrypoints_use_dispatcher(self):
        for entry in ("executable", "package"):
            handler = mock.Mock()
            with self.subTest(entry=entry), mock.patch.dict(sys.modules, {
                    "cliproxy_config.cli": SimpleNamespace(main=handler)}), without_gui_imports():
                if entry == "executable":
                    runpy.run_path(str(ROOT / "launch.py"), run_name="__main__")
                else:
                    runpy.run_module("cliproxy_config", run_name="__main__")
            handler.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
