from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts import build


class BuildTests(unittest.TestCase):
    def test_windows_executable_has_the_same_product_and_file_version(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(build, "ROOT", Path(temp)):
            path = build.windows_version_file()
            source = path.read_text(encoding='utf-8')
            self.assertIn("'FileVersion', '" + build.VERSION + "'", source)
            self.assertIn("'ProductVersion', '" + build.VERSION + "'", source)
            self.assertIn("CLIProxyAPI-Config.exe", source)
            compile(source, str(path), 'eval')

    def test_macos_minimum_matches_bundled_library_requirements(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp)
            for name in ("python.dylib", "tkdnd.dylib"):
                (bundle / name).write_bytes(bytes.fromhex("cffaedfe"))
            (bundle / "readme.txt").write_text("fixture", encoding="utf-8")
            def inspect(command, **kwargs):
                if command[-1].endswith("tkdnd.dylib"):
                    return mock.Mock(stdout="cmd LC_BUILD_VERSION\nminos 14.0\n")
                return mock.Mock(stdout="cmd LC_VERSION_MIN_MACOSX\ncmdsize 16\nversion 10.15\n")
            with mock.patch.object(build.subprocess, "run", side_effect=inspect):
                self.assertEqual(build.minimum_macos_version(bundle), "14.0")

    def test_mac_archive_name_matches_requested_architecture(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bundle = root / "dist/CLIProxyAPI-Config.app"
            info = bundle / "Contents/Info.plist"
            info.parent.mkdir(parents=True)
            info.write_bytes(plistlib.dumps({}))
            with mock.patch.object(build, "ROOT", root), \
                 mock.patch.object(build.sys, "platform", "darwin"), \
                 mock.patch.object(build.sys, "argv", ["build.py", "--target-arch", "universal2"]), \
                 mock.patch.object(build.platform, "machine", return_value="arm64"), \
                 mock.patch.object(build, "macos_tkdnd_data", return_value=[
                     (root / "osx-arm64", "tkinterdnd2/tkdnd/osx-arm64"),
                     (root / "osx-x64", "tkinterdnd2/tkdnd/osx-x64")]), \
                 mock.patch.object(build, "ensure_static_crypto"), \
                 mock.patch.object(build, "run") as run, mock.patch("builtins.print"):
                build.main()
            self.assertTrue(run.call_args.args[0][-1].endswith(f"macOS-universal2-{build.VERSION}.zip"))
            command = run.call_args_list[0].args[0]
            for name in ("osx-arm64", "osx-x64"):
                self.assertIn(str(root / name) + ":tkinterdnd2/tkdnd/" + name, command)

    def test_native_builds_use_package_hooks_and_keep_metadata_and_licenses(self):
        for target in ("darwin", "win32"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                info = root / "dist/CLIProxyAPI-Config.app/Contents/Info.plist"
                info.parent.mkdir(parents=True)
                info.write_bytes(plistlib.dumps({}))
                (root / "dist/CLIProxyAPI-Config").mkdir()
                with mock.patch.object(build, "ROOT", root), \
                     mock.patch.object(build.sys, "platform", target), \
                     mock.patch.object(build.sys, "argv", ["build.py"]), \
                     mock.patch.object(build, "ensure_static_crypto"), \
                     mock.patch.object(build, "macos_tkdnd_data") as supplementary, \
                     mock.patch.object(build.shutil, "copy2"), \
                     mock.patch.object(build, "run") as run, mock.patch("builtins.print"):
                    build.main()
                command = run.call_args_list[0].args[0]
                self.assertNotIn("--collect-all", command)
                self.assertNotIn("--strip", command)
                self.assertIn("webview.__pyinstaller", command)
                self.assertIn("--exclude-module", command)
                excluded = [command[index + 1] for index, value in enumerate(command) if value == "--exclude-module"]
                compiler_modules = {"cffi.verifier", "cffi.recompiler", "cffi.ffiplatform", "cffi._shimmed_dist_utils"}
                self.assertEqual(set(excluded), {"webview.__pyinstaller"} | (compiler_modules if target == "win32" else set()))
                self.assertTrue({"cffi", "cffi.api", "cffi.cparser", "_cffi_backend", "pycparser", "clr_loader"}.isdisjoint(excluded))
                for package in ("tkinterdnd2", "pywebview", "pyinstaller", "cryptography"):
                    position = command.index(package)
                    self.assertEqual(command[position - 1], "--copy-metadata")
                self.assertIn(str(root / "third_party_licenses") + ":licenses", command)
                self.assertTrue(any(value.endswith(":licenses/CPython") for value in command))
                supplementary.assert_not_called()

    def test_cffi_abi_calls_work_without_optional_compiler_modules(self):
        script = '''import importlib.abc
import sys

class RuntimeOnly(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in ("cffi.verifier", "cffi.recompiler", "cffi.ffiplatform", "cffi._shimmed_dist_utils") or fullname.split(".", 1)[0] in ("setuptools", "distutils"):
            raise AssertionError("ABI mode imported a compiler module: " + fullname)

sys.meta_path.insert(0, RuntimeOnly())
from cffi import FFI
ffi = FFI()
ffi.cdef("int abs(int);")
library = ffi.dlopen("msvcrt.dll" if sys.platform == "win32" else None)
assert library.abs(-42) == 42
print("ABI runtime ok")
'''
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run([sys.executable, "-I", "-c", script], cwd=temporary,
                                    capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ABI runtime ok")

    def test_explicit_mac_target_only_supplements_resources_when_different_from_host(self):
        for host in ("arm64", "x86_64"):
            for target in ("arm64", "x86_64"):
                with self.subTest(host=host, target=target), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    info = root / "dist/CLIProxyAPI-Config.app/Contents/Info.plist"
                    info.parent.mkdir(parents=True)
                    info.write_bytes(plistlib.dumps({}))
                    resource_name = "osx-" + ("x64" if target == "x86_64" else target)
                    resource = str(root / resource_name) + ":tkinterdnd2/tkdnd/" + resource_name
                    with mock.patch.object(build, "ROOT", root), \
                         mock.patch.object(build.sys, "platform", "darwin"), \
                         mock.patch.object(build.sys, "argv", ["build.py", "--target-arch", target]), \
                         mock.patch.object(build.platform, "machine", return_value=host), \
                         mock.patch.object(build, "ensure_static_crypto"), \
                         mock.patch.object(build, "macos_tkdnd_data", return_value=[
                             (root / resource_name, "tkinterdnd2/tkdnd/" + resource_name)]) as supplementary, \
                         mock.patch.object(build, "run") as run, mock.patch("builtins.print"):
                        build.main()
                    command = run.call_args_list[0].args[0]
                    if target == host:
                        supplementary.assert_not_called()
                        self.assertNotIn(resource, command)
                    else:
                        supplementary.assert_called_once_with((target,))
                        self.assertIn(resource, command)

    def test_universal_drag_and_drop_follows_the_tcl_version_for_both_architectures(self):
        for tcl_version in ("8.6", "9.0"):
            with self.subTest(tcl_version=tcl_version), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                for name in ("osx-arm64", "osx-arm64-tcl9", "osx-x64"):
                    (root / name).mkdir()
                tkinter = mock.Mock()
                tkinter.Tcl.return_value.eval.return_value = tcl_version
                package = mock.Mock()
                package.locate_file.return_value = root
                with mock.patch.dict(sys.modules, {"tkinter": tkinter}), \
                     mock.patch.object(build, "distribution", return_value=package):
                    data = build.macos_tkdnd_data(("arm64", "x86_64"))
                names = ["osx-arm64-tcl9" if tcl_version.startswith("9") else "osx-arm64", "osx-x64"]
                self.assertEqual(data, [(root / name, "tkinterdnd2/tkdnd/" + name) for name in names])
                tkinter.Tcl.return_value.eval.assert_called_once_with("info tclversion")

    def test_universal_build_rejects_missing_drag_and_drop_architecture(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "osx-arm64").mkdir()
            tkinter = mock.Mock()
            tkinter.Tcl.return_value.eval.return_value = "8.6"
            package = mock.Mock()
            package.locate_file.return_value = root
            with mock.patch.dict(sys.modules, {"tkinter": tkinter}), \
                 mock.patch.object(build, "distribution", return_value=package), \
                 self.assertRaisesRegex(SystemExit, "缺少对应架构"):
                build.macos_tkdnd_data(("arm64", "x86_64"))


if __name__ == "__main__":
    unittest.main()
