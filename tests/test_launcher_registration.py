"""Launcher registration uses isolated files and mocked OS registration only."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest import mock

from cliproxy_config import codex_api, codex_api_delete as deletion
from cliproxy_config import launcher_registration as registration
from cliproxy_config.crypto import ConfigError
import test_codex_api_delete as deletion_fixtures


@unittest.skipIf(os.name == "nt", "macOS app and POSIX fixture construction")
class DeletionRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = deletion_fixtures.APIDeleteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.addCleanup(self.fixture.doCleanups)

    def test_isolated_delete_does_not_touch_host_registration(self):
        client = self.fixture.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        self.assertFalse(deletion._registration_eligible(prepared))
        with mock.patch.object(deletion, "_registration_call") as registration:
            codex_api.commit_api_delete(prepared)
        registration.assert_not_called()

    def test_gate_requires_native_macos_standard_apps_and_actual_home_manifest(self):
        client = self.fixture.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        with mock.patch.object(deletion.sys, "platform", "darwin"), \
                mock.patch.object(deletion.Path, "home", return_value=self.fixture.home):
            self.assertTrue(deletion._registration_eligible(prepared))
            outside = replace(client, launcher=self.fixture.root / "Custom/API.app")
            self.assertFalse(deletion._registration_eligible(replace(prepared, client=outside)))
            outside = replace(client, manifest=self.fixture.root / "client.json")
            self.assertFalse(deletion._registration_eligible(replace(prepared, client=outside)))
        with mock.patch.object(deletion.sys, "platform", "linux"):
            self.assertFalse(deletion._registration_eligible(prepared))

    def test_success_unregisters_only_selected_url_before_any_file_move(self):
        client = self.fixture.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        events = []
        original = deletion._move
        def registration(action, launcher):
            self.assertEqual(launcher, client.launcher)
            events.append(action)
            return True
        def move(source, destination):
            self.assertEqual(events, ["unregister_macos_app"])
            original(source, destination)
        with mock.patch.object(deletion, "_registration_eligible", return_value=True), \
                mock.patch.object(deletion, "_registration_call", side_effect=registration), \
                mock.patch.object(deletion, "_move", side_effect=move):
            result = codex_api.commit_api_delete(prepared)
        self.assertEqual(events, ["unregister_macos_app"])
        self.assertFalse(client.manifest.exists())
        self.assertFalse(any("缓存清理未确认" in note for note in result.notes))

    def test_unregister_failure_keeps_successful_file_removal_and_adds_fixed_note(self):
        client = self.fixture.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        with mock.patch.object(deletion, "_registration_eligible", return_value=True), \
                mock.patch.object(deletion, "_registration_call", return_value=False) as registration:
            result = codex_api.commit_api_delete(prepared)
        registration.assert_called_once_with("unregister_macos_app", client.launcher)
        self.assertFalse(client.manifest.exists())
        self.assertIn("客户端已移除，但系统应用目录缓存清理未确认。", result.notes)

    def test_changed_bundle_before_registration_lease_is_not_unregistered(self):
        client = self.fixture.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        (client.launcher / "Contents/Info.plist").write_bytes(b"concurrent replacement")
        with mock.patch.object(deletion, "_registration_eligible", return_value=True), \
                mock.patch.object(deletion, "_registration_call") as registered, self.assertRaises(ConfigError):
            with deletion._registration_lease(prepared):
                self.fail("changed bundle cannot enter system registration")
        registered.assert_not_called()

    def test_failed_delete_reregisters_only_after_original_bundle_restored(self):
        client = self.fixture.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        original = deletion._move
        events = []
        moves = 0
        def move(source, destination):
            nonlocal moves
            moves += 1
            if moves == 3:
                raise OSError("fixture rename failure")
            original(source, destination)
        def registration(action, launcher):
            events.append((action, launcher))
            if action == "register_macos_app":
                self.assertTrue(deletion._launcher_restored(prepared))
            return True
        with mock.patch.object(deletion, "_registration_eligible", return_value=True), \
                mock.patch.object(deletion, "_registration_call", side_effect=registration), \
                mock.patch.object(deletion, "_move", side_effect=move), self.assertRaises(ConfigError):
            codex_api.commit_api_delete(prepared)
        self.assertEqual(events, [("unregister_macos_app", client.launcher), ("register_macos_app", client.launcher)])
        self.assertTrue(client.manifest.exists())

    def test_failed_delete_does_not_register_concurrently_replaced_bundle(self):
        client = self.fixture.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        info = client.launcher / "Contents/Info.plist"
        original = deletion._move
        moves = 0
        def move(source, destination):
            nonlocal moves
            moves += 1
            if moves == 1:
                self.assertEqual(source, info)
                original(source, destination)
                info.write_bytes(b"concurrent application metadata")
            elif moves == 2:
                raise OSError("fixture failure")
            else:
                original(source, destination)
        with mock.patch.object(deletion, "_registration_eligible", return_value=True), \
                mock.patch.object(deletion, "_registration_call", return_value=True) as registration, \
                mock.patch.object(deletion, "_move", side_effect=move), self.assertRaises(ConfigError):
            codex_api.commit_api_delete(prepared)
        registration.assert_called_once_with("unregister_macos_app", client.launcher)
        self.assertEqual(info.read_bytes(), b"concurrent application metadata")

    def test_restore_registration_failure_is_fixed_and_preserves_original_failure(self):
        client = self.fixture.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        with mock.patch.object(deletion, "_registration_eligible", return_value=True), \
                mock.patch.object(deletion, "_registration_call", side_effect=[True, False]), \
                mock.patch.object(deletion, "_move", side_effect=OSError("private raw diagnostic")), \
                self.assertRaises(ConfigError) as caught:
            codex_api.commit_api_delete(prepared)
        self.assertIn("已撤回", str(caught.exception))
        self.assertIn("系统登记尚未确认", str(caught.exception))
        self.assertNotIn("private raw", str(caught.exception))
        self.assertTrue(client.manifest.exists())

    def test_legacy_unregisters_after_exact_service_is_paused(self):
        fixture = self.fixture.legacy_fixture()
        prepared = codex_api.prepare_api_delete(fixture.client)
        def registration(action, launcher):
            self.assertEqual(action, "unregister_macos_app")
            self.assertFalse(fixture.loaded)
            self.assertEqual(launcher, fixture.client.launcher)
            return True
        with mock.patch.object(deletion, "_registration_eligible", return_value=True), \
                mock.patch.object(deletion, "_registration_call", side_effect=registration) as registered:
            codex_api.commit_api_delete(prepared)
        registered.assert_called_once()
        self.assertFalse(fixture.loaded)


@unittest.skipIf(os.name == "nt", "macOS app fixture construction")
class CreationRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = deletion_fixtures.APIDeleteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.addCleanup(self.fixture.doCleanups)

    def test_new_create_registers_after_complete_validated_transaction(self):
        captured = []
        def after_creation(status, home, platform, environment):
            self.assertTrue(status.available)
            self.assertEqual(codex_api.refresh_api_client(status), status)
            self.assertTrue((status.directory / "config.toml").is_file())
            self.assertTrue((status.manifest.parent / "desktop").is_dir())
            self.assertTrue((status.launcher / "Contents/Info.plist").is_file())
            self.assertTrue((status.launcher / "Contents/MacOS/launcher").is_file())
            captured.append(status)
            return status
        with mock.patch.object(codex_api, "_register_created_launcher", side_effect=after_creation):
            client = self.fixture.create(new_instance=True)
        self.assertEqual(captured, [client])

    def test_explicit_relocation_registers_only_after_selected_manifest_updated(self):
        client = self.fixture.create(new_instance=True)
        other = self.fixture.create(new_instance=True)
        application = self.fixture.apps / "Moved Codex.app"
        shutil.copytree(self.fixture.apps / "Codex.app", application)
        before = (client.directory / "config.toml").read_bytes()
        other_manifest = other.manifest.read_bytes()
        def after_refresh(status, home, platform, environment):
            self.assertEqual(status.client_id, client.client_id)
            self.assertEqual(json.loads(status.manifest.read_bytes())["application"], str(application))
            self.assertEqual((status.directory / "config.toml").read_bytes(), before)
            return status
        with mock.patch.object(codex_api, "_register_created_launcher", side_effect=after_refresh) as registered:
            refreshed = self.fixture.create(client=client, application=application)
        registered.assert_called_once()
        self.assertEqual(refreshed.client_id, client.client_id)
        self.assertEqual(other.manifest.read_bytes(), other_manifest)

    def test_registration_failure_retains_created_profile_available_status_and_binding(self):
        with mock.patch.object(codex_api.Path, "home", return_value=self.fixture.home), \
                mock.patch.object(codex_api.sys, "platform", "darwin"), \
                mock.patch.object(registration, "register_macos_app", return_value=False) as registered:
            client = self.fixture.create(new_instance=True)
        registered.assert_called_once_with(client.launcher)
        self.assertTrue(client.available)
        self.assertTrue(client.manifest.is_file())
        self.assertTrue((client.directory / "config.toml").is_file())
        self.assertTrue((client.manifest.parent / "desktop").is_dir())
        self.assertIn("入口已创建，但启动台登记未确认；可从应用程序目录打开。", client.notes)
        current = codex_api.refresh_api_client(client)
        self.assertEqual(current.client_id, client.client_id)
        self.assertTrue(current.available)

    def test_registration_failure_after_refresh_retains_profile_and_can_retry_unchanged_entry(self):
        client = self.fixture.create(new_instance=True)
        before = (client.directory / "config.toml").read_bytes()
        with mock.patch.object(codex_api.Path, "home", return_value=self.fixture.home), \
                mock.patch.object(codex_api.sys, "platform", "darwin"), \
                mock.patch.object(registration, "register_macos_app", return_value=False) as registered:
            refreshed = self.fixture.create(client=client)
            retried = self.fixture.create(client=refreshed)
        self.assertEqual(registered.call_count, 2)
        self.assertEqual(retried.client_id, client.client_id)
        self.assertTrue(retried.available)
        self.assertEqual((client.directory / "config.toml").read_bytes(), before)

    def test_isolated_creation_discovery_and_readonly_refresh_never_register(self):
        with mock.patch.object(registration, "register_macos_app") as registered:
            client = self.fixture.create(new_instance=True)
            self.fixture.clients()
            codex_api.refresh_api_client(client)
        registered.assert_not_called()
        with mock.patch.object(codex_api, "_register_created_launcher", side_effect=AssertionError("read only")):
            self.fixture.clients()
            self.assertEqual(codex_api.refresh_api_client(client).client_id, client.client_id)

    def test_failed_creation_never_registers_partial_bundle(self):
        with mock.patch.object(codex_api, "_managed_status", side_effect=ValueError("fixture validation failure")), \
                mock.patch.object(codex_api, "_register_created_launcher") as registered, self.assertRaises(ConfigError):
            self.fixture.create(new_instance=True)
        registered.assert_not_called()
        self.assertEqual(list(self.fixture.apps.glob("Codex API*.app")), [])

    def test_icon_failure_does_not_block_registration_or_delete_existing_data(self):
        client = self.fixture.create(new_instance=True)
        before = (client.directory / "config.toml").read_bytes()
        with mock.patch.object(codex_api.Path, "home", return_value=self.fixture.home), \
                mock.patch.object(codex_api.sys, "platform", "darwin"), \
                mock.patch.object(codex_api, "_add_owned_mac_icon", side_effect=OSError("private diagnostic")), \
                mock.patch.object(registration, "register_macos_app", return_value=True) as registered:
            status = codex_api._register_created_launcher(client, self.fixture.home, "darwin", self.fixture.environment)
        registered.assert_called_once_with(client.launcher)
        self.assertTrue(status.available)
        self.assertEqual((client.directory / "config.toml").read_bytes(), before)
        self.assertFalse(any("private diagnostic" in note for note in status.notes))


@unittest.skipIf(os.name == "nt", "macOS app fixture construction")
class RegistrationCommandTests(unittest.TestCase):
    def setUp(self):
        self.fixture = deletion_fixtures.APIDeleteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.addCleanup(self.fixture.doCleanups)
        self.client = self.fixture.create(new_instance=True)

    def test_single_url_commands_do_not_open_apps_or_reset_global_registry(self):
        with mock.patch.object(registration.sys, "platform", "darwin"), \
                mock.patch.object(registration.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            self.assertTrue(registration.register_macos_app(self.client.launcher))
            self.assertTrue(registration.unregister_macos_app(self.client.launcher))
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [str(registration._LSREGISTER), "-f", str(self.client.launcher)],
            [str(registration._LSREGISTER), "-u", str(self.client.launcher)]])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(call.kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)

    def test_wrong_platform_invalid_bundle_timeout_and_command_failure_return_false(self):
        with mock.patch.object(registration.sys, "platform", "linux"), \
                mock.patch.object(registration.subprocess, "run") as run:
            self.assertFalse(registration.register_macos_app(self.client.launcher))
            run.assert_not_called()
        for error in (OSError("private diagnostic"), subprocess.TimeoutExpired("synthetic", 10)):
            with mock.patch.object(registration.sys, "platform", "darwin"), \
                    mock.patch.object(registration.subprocess, "run", side_effect=error):
                self.assertFalse(registration.register_macos_app(self.client.launcher))
        with mock.patch.object(registration.sys, "platform", "darwin"), \
                mock.patch.object(registration.subprocess, "run", return_value=SimpleNamespace(returncode=1)):
            self.assertFalse(registration.unregister_macos_app(self.client.launcher))


if __name__ == "__main__":
    unittest.main()
