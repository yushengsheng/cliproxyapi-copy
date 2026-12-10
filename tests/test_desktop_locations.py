"""Desktop resolution never reads or writes the machine's actual desktop."""
import ctypes
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import uuid

from cliproxy_config import desktop_locations as locations
from cliproxy_config.crypto import ConfigError


class _Function:
    def __init__(self, action):
        self.action = action

    def __call__(self, *arguments):
        return self.action(*arguments)


class _WindowsAPI:
    def __init__(self, text, *, folder_result=0, initialize_result=0, allocate=True):
        self.buffer = ctypes.create_unicode_buffer(text)
        self.folder_result, self.initialize_result = folder_result, initialize_result
        self.allocate = allocate
        self.released, self.uninitialized, self.located = [], 0, 0
        self.guid, self.flags, self.token = None, None, None
        self.SHGetKnownFolderPath = _Function(self.locate)
        self.CoInitializeEx = _Function(lambda reserved, flags: self.initialize_result)
        self.CoUninitialize = _Function(self.uninitialize)
        self.CoTaskMemFree = _Function(lambda pointer: self.released.append(pointer.value))

    def locate(self, guid, flags, token, output):
        self.located += 1
        self.guid = uuid.UUID(bytes_le=ctypes.string_at(guid, 16))
        self.flags, self.token = flags, token
        if self.allocate:
            ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.cast(self.buffer, ctypes.c_void_p)
        return self.folder_result

    def uninitialize(self):
        self.uninitialized += 1

    def load(self, name, **options):
        if name not in {"shell32", "ole32"}:
            raise AssertionError("unexpected DLL")
        return self


class DesktopLocationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "isolated-home"
        self.home.mkdir()

    def test_non_native_or_isolated_home_never_queries_the_actual_desktop(self):
        with mock.patch.object(locations, "_known_folder_desktop", side_effect=AssertionError("no native lookup")):
            self.assertEqual(locations.windows_desktop(self.home, {}, "win32"), self.home / "Desktop")
            with mock.patch.object(locations.sys, "platform", "win32"), mock.patch.object(Path, "home", return_value=self.root / "different-user"):
                self.assertEqual(locations.windows_desktop(self.home, {}, "win32"), self.home / "Desktop")
        self.assertFalse((self.home / "Desktop").exists())

    def test_injected_onedrive_and_custom_desktops_are_authoritative_without_creating_them(self):
        for folder in (self.root / "OneDrive/Desktop", self.root / "custom-location"):
            with self.subTest(location=folder.name):
                result = locations.windows_desktop(self.home, {}, "win32", resolver=lambda: folder)
                self.assertEqual(result, folder)
                self.assertFalse(folder.exists())

    def test_real_windows_user_calls_native_known_folder(self):
        desktop = self.root / "redirected-desktop"
        environment = {"USERPROFILE": str(self.home)}
        with mock.patch.object(locations.sys, "platform", "win32"), mock.patch.object(Path, "home", return_value=self.home), \
                mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(locations, "_known_folder_desktop", return_value=str(desktop)) as query:
            self.assertEqual(locations.windows_desktop(self.home, dict(environment), "win32"), desktop)
            query.assert_called_once_with()
        self.assertFalse(desktop.exists())

    def test_real_home_with_conflicting_or_missing_profile_environment_is_refused(self):
        with mock.patch.object(locations.sys, "platform", "win32"), mock.patch.object(Path, "home", return_value=self.home), \
                mock.patch.dict(os.environ, {"USERPROFILE": str(self.home)}, clear=True), \
                mock.patch.object(locations, "_known_folder_desktop", side_effect=AssertionError("no ambiguous lookup")):
            for environment in ({}, {"USERPROFILE": str(self.root / "another-user")}):
                with self.assertRaises(ConfigError):
                    locations.windows_desktop(self.home, environment, "win32")

    def test_native_failure_does_not_fall_back_to_a_guessed_desktop_or_disclose_values(self):
        with mock.patch.object(locations.sys, "platform", "win32"), mock.patch.object(Path, "home", return_value=self.home), \
                mock.patch.dict(os.environ, {"USERPROFILE": str(self.home)}, clear=True), \
                mock.patch.object(locations, "_known_folder_desktop", side_effect=OSError("fixture-private-value")):
            with self.assertRaises(ConfigError) as caught:
                locations.windows_desktop(self.home, dict(os.environ), "win32")
        self.assertNotIn("fixture-private-value", str(caught.exception))
        self.assertFalse((self.home / "Desktop").exists())

    def test_empty_relative_invalid_or_failed_resolver_results_are_fixed_safe_errors(self):
        for value in (None, "", "relative-desktop", self.root / ".." / "different", str(self.root) + "\nprivate", b"bytes"):
            with self.subTest(kind=type(value).__name__), self.assertRaises(ConfigError) as caught:
                locations.windows_desktop(self.home, {}, "win32", resolver=lambda: value)
            self.assertEqual(str(caught.exception), locations._FAILED)
        with self.assertRaises(ConfigError) as caught:
            locations.windows_desktop(self.home, {}, resolver=lambda: (_ for _ in ()).throw(OSError("fixture-secret")))
        self.assertNotIn("fixture-secret", str(caught.exception))

    def test_known_folder_uses_desktop_guid_and_releases_com_memory(self):
        native = _WindowsAPI(str(self.root / "redirected"))
        self.assertEqual(locations._known_folder_desktop(loader=native.load), str(self.root / "redirected"))
        self.assertEqual(native.guid, uuid.UUID(locations._DESKTOP))
        self.assertEqual(native.flags, 0)
        self.assertIsNone(native.token)
        self.assertEqual(len(native.released), 1)
        self.assertEqual(native.uninitialized, 1)

    def test_com_allocation_is_released_on_hresult_failure_or_empty_result(self):
        for values in ({"folder_result": 0x80004005}, {"folder_result": -2147467259}, {}, {"allocate": False}):
            native = _WindowsAPI("", **values)
            with self.subTest(values=values), self.assertRaises(ConfigError):
                locations._known_folder_desktop(loader=native.load)
            self.assertEqual(len(native.released), int(native.allocate))
            self.assertEqual(native.uninitialized, 1)

    def test_preinitialized_com_modes_balance_only_our_own_initialization(self):
        for code, expected in ((1, 1), (locations._RPC_E_CHANGED_MODE, 0), (-2147417850, 0)):
            native = _WindowsAPI(str(self.root / "desktop"), initialize_result=code)
            self.assertEqual(locations._known_folder_desktop(loader=native.load), str(self.root / "desktop"))
            self.assertEqual(native.uninitialized, expected)
            self.assertEqual(len(native.released), 1)
        native = _WindowsAPI("", initialize_result=0x80004005)
        with self.assertRaises(ConfigError):
            locations._known_folder_desktop(loader=native.load)
        self.assertEqual(native.located, 0)
        self.assertEqual(native.released, [])
        self.assertEqual(native.uninitialized, 0)

    def test_redirected_desktop_creation_inventory_and_numbering_preserve_selected_identity(self):
        from cliproxy_config import codex_api
        import test_codex_api as fixtures
        fixture = fixtures.WindowsCodexAPITests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        desktop = fixture.root / "redirected OneDrive/desktop"
        desktop.mkdir(parents=True)
        reserved = desktop / "codex api1.vbs"
        reserved.write_text("fixture unrelated existing entry", encoding="utf-16")
        reserved_before = reserved.read_bytes()
        resolved = (fixture.exe.parent, fixture.exe, fixture.cli)
        arguments = {"home": fixture.home, "platform": "win32", "environment": fixture.environment}
        with mock.patch.object(locations, "windows_desktop", return_value=desktop) as locate, \
                mock.patch.object(codex_api, "_official_application", return_value=resolved), \
                mock.patch.object(codex_api, "_windows_application", return_value=resolved), \
                mock.patch.object(codex_api, "_runtime_command", return_value=[str(fixture.root / "Config helper.exe")]), \
                mock.patch.object(codex_api.subprocess, "Popen", side_effect=AssertionError("no client launch")), \
                mock.patch.object(codex_api.subprocess, "run", side_effect=AssertionError("no external process")):
            first = codex_api.create_codex_api(**arguments, new_instance=True)
            self.assertEqual(first.name, "Codex API2")
            self.assertEqual(first.launcher.parent, desktop)
            self.assertEqual(codex_api.list_codex_api_clients(**arguments), (first,))
            self.assertEqual(codex_api.discover_codex_api(**arguments), first)
            second = codex_api.create_codex_api(**arguments, new_instance=True)
            self.assertEqual(second.name, "Codex API3")
            self.assertEqual(second.launcher.parent, desktop)
            self.assertNotEqual(first.client_id, second.client_id)
            self.assertEqual(codex_api.list_codex_api_clients(**arguments), (first, second))
            ambiguous = codex_api.discover_codex_api(**arguments)
            self.assertTrue(ambiguous.installed)
            self.assertFalse(ambiguous.available)
            self.assertIsNone(ambiguous.directory)
            second_before = second.manifest.read_bytes()
            selected = codex_api.create_codex_api(**arguments, client=first)
            self.assertEqual(selected.client_id, first.client_id)
            self.assertEqual(selected.directory, first.directory)
            self.assertEqual(selected.launcher, first.launcher)
            self.assertEqual(second.manifest.read_bytes(), second_before)
            self.assertTrue(locate.called)
        self.assertFalse((fixture.home / "Desktop").exists())
        self.assertEqual(reserved.read_bytes(), reserved_before)


if __name__ == "__main__":
    unittest.main()
