import json
import os
from pathlib import Path
import plistlib
import shlex
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import tomlkit

from cliproxy_config import codex_api
from cliproxy_config.codex_api_runtime import ProfileSync, launch_lock
from cliproxy_config.crypto import ConfigError


@unittest.skipIf(os.name == "nt", "macOS bundle and POSIX lock fixtures")
class CodexAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-api- 中文' 空格-")
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.apps = self.home / "Applications"
        self.apps.mkdir(parents=True)
        self.environment = {"CLIPROXY_CODEX_APPLICATIONS": str(self.apps)}
        self.base = self.home / ".codex"
        self.base.mkdir()
        (self.base / "config.toml").write_text('model = "official-model"\nmodel_provider = "openai"\napproval_policy = "on-request"\n[mcp_servers.example]\ncommand = "original"\n', encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def app(self, name="Codex.app", identifier="com.openai.codex"):
        app = self.apps / name
        (app / "Contents/MacOS").mkdir(parents=True)
        (app / "Contents/Resources/codex-cli/bin").mkdir(parents=True)
        (app / "Contents/MacOS/Codex").write_bytes(b"synthetic executable; never run")
        (app / "Contents/Resources/codex-cli/bin/codex").write_bytes(b"synthetic cli; never run")
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier, "CFBundleExecutable": "Codex"}))
        return app

    def discover(self, **kwargs):
        return codex_api.discover_codex_api(home=self.home, platform="darwin", environment=self.environment, **kwargs)

    def create(self, **kwargs):
        return codex_api.create_codex_api(home=self.home, platform="darwin", environment=self.environment, **kwargs)

    def legacy(self, name="Codex API.app"):
        app = self.apps / name
        (app / "Contents/MacOS").mkdir(parents=True)
        (app / "Contents/MacOS/CodexAPI").write_bytes(b"synthetic native launcher; never run")
        support = self.root / (name + " support")
        (support / "profile").mkdir(parents=True)
        (support / "profile/config.toml").write_text('model_provider="magpie"\n')
        (support / "desktop.py").write_text("raise RuntimeError('must not execute discovered scripts')")
        # Discovery must not read the legacy connection configuration at all.
        (support / "config.json").write_bytes(b"not JSON; protected fixture")
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": "local.codex.api-launcher", "CodexAPISupport": str(support),
            "CFBundleExecutable": "CodexAPI"}))
        return app, support

    def test_static_legacy_discovery_never_executes_or_reads_connection_config(self):
        app, support = self.legacy()
        before = {p: p.read_bytes() for p in support.rglob("*") if p.is_file()}
        with mock.patch.object(codex_api.subprocess, "run", side_effect=AssertionError("no subprocess")):
            status = self.discover()
        self.assertEqual(status.launcher, app)
        self.assertEqual(status.directory, support / "profile")
        self.assertTrue(status.installed)
        self.assertFalse(status.available)
        self.assertFalse(status.managed)
        self.assertIn("覆盖模型配置", "".join(status.notes))
        self.assertIn("创建", "".join(status.notes))
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_legacy_entry_can_coexist_with_explicitly_created_managed_entry(self):
        self.app()
        legacy, support = self.legacy()
        before = {p: p.read_bytes() for root in (legacy, support) for p in root.rglob("*") if p.is_file()}
        status = self.discover()
        self.assertFalse(status.available)
        with mock.patch.object(codex_api.subprocess, "Popen", side_effect=AssertionError("creation does not launch desktops")):
            created = self.create()
        self.assertTrue(created.managed and created.available)
        self.assertEqual(created.launcher.name, "Codex API（配置助手）.app")
        self.assertNotEqual(created.directory, support / "profile")
        # Discovery must not silently change the user's old icon into the
        # separately created client when its original backend is unsupported.
        discovered = self.discover()
        self.assertEqual(discovered.launcher, legacy)
        self.assertTrue(discovered.legacy)
        self.assertFalse(discovered.available)
        self.assertEqual(codex_api.refresh_api_client(created), created)
        self.assertEqual(self.create(), created)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        info = plistlib.loads((created.launcher / "Contents/Info.plist").read_bytes())
        self.assertEqual(info["CFBundleDisplayName"], "Codex API（配置助手）")

    def test_supported_original_icon_is_preferred_and_owned_create_still_refreshes_its_entry(self):
        self.app()
        legacy, support = self.legacy()
        owned = self.create()
        before = (support / "config.json").read_bytes()
        adapter = SimpleNamespace(supported=mock.Mock(return_value=True))
        with mock.patch.object(codex_api, "_legacy_module", return_value=adapter), \
                mock.patch.object(codex_api, "discover_codex_api", wraps=codex_api.discover_codex_api) as discover:
            original = self.discover()
            self.assertTrue(original.available and original.legacy)
            self.assertFalse(original.managed)
            self.assertEqual(original.launcher, legacy)
            discover.reset_mock()
            self.assertEqual(self.create(), owned)
            discover.assert_not_called()
            self.assertEqual(codex_api.refresh_api_client(owned), owned)
            self.assertEqual(codex_api.refresh_api_client(original), original)
        self.assertEqual((support / "config.json").read_bytes(), before)

    def test_only_a_unique_supported_legacy_entry_is_selected(self):
        first, _ = self.legacy()
        self.legacy("Other API.app")
        adapter = SimpleNamespace(supported=mock.Mock(side_effect=lambda app, profile: app == first))
        with mock.patch.object(codex_api, "_legacy_module", return_value=adapter):
            self.assertEqual(self.discover().launcher, first)
            adapter.supported.side_effect = None
            adapter.supported.return_value = True
            ambiguous = self.discover()
        self.assertTrue(ambiguous.installed)
        self.assertFalse(ambiguous.available)
        self.assertIsNone(ambiguous.directory)

    def test_refresh_never_discovers_a_different_entry_after_the_bound_launcher_changes(self):
        app, support = self.legacy()
        adapter = SimpleNamespace(supported=mock.Mock(return_value=True))
        with mock.patch.object(codex_api, "_legacy_module", return_value=adapter):
            bound = self.discover()
            info_path = app / "Contents/Info.plist"
            info = plistlib.loads(info_path.read_bytes())
            other = self.root / "different-support"
            (other / "profile").mkdir(parents=True)
            (other / "profile/config.toml").write_text('model_provider="magpie"\n')
            info["CodexAPISupport"] = str(other)
            info_path.write_bytes(plistlib.dumps(info))
            with mock.patch.object(codex_api, "discover_codex_api", side_effect=AssertionError("no global rediscovery")):
                refreshed = codex_api.refresh_api_client(bound)
                self.assertFalse(refreshed.available)
                self.assertEqual(refreshed.launcher, app)
                self.assertEqual(refreshed.directory, support / "profile")
                with self.assertRaises(ConfigError):
                    codex_api.prepare_api_import(bound, {})

    def test_unknown_or_changed_entry_cannot_be_opened_from_a_claimed_status(self):
        app, support = self.legacy()
        claimed = codex_api.ClientStatus(support / "profile", app, True, True)
        with mock.patch.object(codex_api.subprocess, "run", side_effect=AssertionError("no launch")), \
                self.assertRaises(ConfigError):
            codex_api.launch_codex_api(claimed)

    def test_managed_facade_import_switch_restore_and_preview_use_the_bound_profile(self):
        from cliproxy_config.config import FILES, MAGPIE_FILES
        from cliproxy_config.gateway import make_connection
        from model_fixtures import model_row
        self.app()
        client = self.create()

        def payload(source):
            name = "synthetic/" + source
            return make_connection("https://fixture.invalid/v1", "synthetic-import-key", [model_row(name)], name, source=source)

        before = (client.directory / "config.toml").read_bytes()
        prepared = codex_api.prepare_api_import(client, payload("cliproxyapi"))
        self.assertEqual(prepared.client, client)
        self.assertEqual(prepared.directory, client.directory)
        self.assertEqual(prepared.plan.accepted, ("synthetic/cliproxyapi",))
        self.assertFalse(prepared.recovered)
        self.assertEqual((client.directory / "config.toml").read_bytes(), before)
        preview = codex_api.preview_api_client(client, payload("cliproxyapi"))
        self.assertNotIn("synthetic-import-key", preview)
        self.assertIn("synthetic/cliproxyapi", preview)
        codex_api.commit_api_import(prepared, backup=False)
        self.assertIsNone(codex_api.validate_api_client(client))
        second = codex_api.prepare_api_import(client, payload("magpie"))
        backup = codex_api.commit_api_import(second)
        with self.assertRaisesRegex(ConfigError, "最近导入"):
            codex_api.validate_api_login(client, "cliproxyapi")
        self.assertFalse((client.directory / FILES[1]).exists())
        codex_api.switch_api_login(client, "magpie", backup=False)
        codex_api.validate_api_client(client)
        protected = codex_api.api_protected_files(client)
        for name in (*FILES, *MAGPIE_FILES, "auth.json"):
            self.assertIn(client.directory / name, protected)
        self.assertTrue(all(path.is_absolute() for path in protected))
        restored = codex_api.prepare_api_restore(client, backup.read_bytes())
        self.assertEqual(restored.client, client)
        self.assertEqual(restored.directory, client.directory)
        codex_api.commit_api_restore(restored)
        self.assertFalse((client.directory / MAGPIE_FILES[1]).exists())
        codex_api.validate_api_client(client)

    def test_legacy_facade_delegates_without_installing_or_writing_during_prepare(self):
        app, support = self.legacy()
        profile = support / "profile"
        native_import = SimpleNamespace(directory=profile, plan=mock.sentinel.plan, recovered=False)
        native_restore = SimpleNamespace(directory=profile)
        adapter = SimpleNamespace(**{name: mock.Mock() for name in (
            "prepare_import", "commit_import", "preview", "validate", "prepare_restore", "commit_restore",
            "validate_login", "switch_login", "protected_files")}, supported=mock.Mock(return_value=True))
        adapter.prepare_import.return_value = native_import
        adapter.prepare_restore.return_value = native_restore
        adapter.preview.return_value = "safe preview"
        adapter.protected_files.return_value = {profile / "models.json", support / "import-overlay.json"}
        before = {path: path.read_bytes() for path in support.rglob("*") if path.is_file()}
        with mock.patch.object(codex_api, "_legacy_module", return_value=adapter), \
                mock.patch.object(codex_api, "discover_codex_api", wraps=codex_api.discover_codex_api) as discover:
            client = self.discover()
            discover.reset_mock()
            prepared = codex_api.prepare_api_import(client, mock.sentinel.payload)
            self.assertEqual(prepared.client, client)
            self.assertIs(prepared.plan, mock.sentinel.plan)
            self.assertFalse(prepared.recovered)
            self.assertEqual(codex_api.preview_api_client(client, mock.sentinel.payload), "safe preview")
            codex_api.validate_api_client(client)
            codex_api.validate_api_login(client, "magpie")
            restore = codex_api.prepare_api_restore(client, b"synthetic-backup", "password")
            self.assertEqual(before, {path: path.read_bytes() for path in before})
            destination = self.root / "backup.cproxybackup"
            codex_api.commit_api_import(prepared, "password", backup=False, backup_path=destination)
            adapter.commit_import.assert_called_once_with(native_import, "password", backup=False, backup_path=destination)
            codex_api.commit_api_restore(restore, "password", backup_path=destination)
            adapter.commit_restore.assert_called_once_with(native_restore, "password", backup_path=destination)
            codex_api.switch_api_login(client, "cliproxyapi", "password", backup=False, backup_path=destination)
            adapter.switch_login.assert_called_once_with(client, "cliproxyapi", "password", backup=False, backup_path=destination)
            self.assertEqual(codex_api.api_protected_files(client), adapter.protected_files.return_value)
            with mock.patch.object(codex_api.subprocess, "run") as opened:
                codex_api.launch_codex_api(client)
            opened.assert_called_once_with(["/usr/bin/open", str(app)], capture_output=True, timeout=10, check=True)
            discover.assert_not_called()
        adapter.prepare_import.assert_called_once_with(client, mock.sentinel.payload)
        adapter.preview.assert_called_once_with(client, mock.sentinel.payload)
        adapter.validate.assert_called_once_with(client)
        adapter.validate_login.assert_called_once_with(client, "magpie")
        adapter.prepare_restore.assert_called_once_with(client, b"synthetic-backup", "password")

    def test_prepared_api_work_cannot_commit_after_the_launcher_identity_changes(self):
        app, support = self.legacy()
        native = SimpleNamespace(directory=support / "profile", plan=mock.sentinel.plan, recovered=False)
        adapter = SimpleNamespace(supported=mock.Mock(return_value=True), prepare_import=mock.Mock(return_value=native),
                                  commit_import=mock.Mock(), prepare_restore=mock.Mock(return_value=native), commit_restore=mock.Mock())
        with mock.patch.object(codex_api, "_legacy_module", return_value=adapter):
            client = self.discover()
            prepared = codex_api.prepare_api_import(client, {})
            restore = codex_api.prepare_api_restore(client, b"backup")
            (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "unrelated.application"}))
            with self.assertRaises(ConfigError):
                codex_api.commit_api_import(prepared, backup=False)
            with self.assertRaises(ConfigError):
                codex_api.commit_api_restore(restore)
        adapter.commit_import.assert_not_called()
        adapter.commit_restore.assert_not_called()

    def test_numbered_instances_have_separate_profiles_desktops_locks_and_bundles(self):
        self.app()
        original = (self.base / "config.toml").read_bytes()
        first = self.create(new_instance=True, base_directory=self.base)
        second = self.create(new_instance=True, base_directory=self.base)
        self.assertEqual((first.name, second.name), ("Codex API1", "Codex API2"))
        self.assertNotEqual(first.client_id, second.client_id)
        self.assertNotEqual(first.directory, second.directory)
        self.assertNotEqual(first.manifest.parent, second.manifest.parent)
        records = [json.loads(client.manifest.read_text()) for client in (first, second)]
        self.assertTrue(all(record["version"] == 2 and record["base_directory"] == str(self.base) for record in records))
        self.assertNotEqual(records[0]["user_data"], records[1]["user_data"])
        self.assertNotEqual(records[0]["bundle_id"], records[1]["bundle_id"])
        with launch_lock(first.manifest.parent, "darwin"), launch_lock(second.manifest.parent, "darwin"):
            pass
        self.assertEqual((self.base / "config.toml").read_bytes(), original)
        found = codex_api.list_codex_api_clients(home=self.home, platform="darwin", environment=self.environment)
        self.assertEqual(found, (first, second))
        self.assertFalse(self.discover().available)

    def test_v1_and_original_entry_remain_in_the_multi_client_inventory(self):
        self.app()
        old, _ = self.legacy()
        singleton = self.create()
        numbered = self.create(new_instance=True, base_directory=self.base)
        clients = codex_api.list_codex_api_clients(home=self.home, platform="darwin", environment=self.environment)
        self.assertEqual(len(clients), 3)
        self.assertEqual({entry.launcher for entry in clients}, {old, singleton.launcher, numbered.launcher})
        self.assertTrue(all(entry.client_id and entry.name for entry in clients))
        self.assertEqual(json.loads(singleton.manifest.read_text())["version"], 1)
        self.assertEqual(codex_api.refresh_api_client(singleton), singleton)

    def test_automatic_numbering_reserves_existing_icons_and_unrecognized_files(self):
        self.app()
        legacy, _ = self.legacy("Codex API1.app")
        occupied = self.apps / "codex api2.app"
        occupied.write_text("unrelated user file")
        created = self.create(new_instance=True, base_directory=self.base)
        self.assertEqual(created.name, "Codex API3")
        self.assertTrue(legacy.is_dir())
        self.assertEqual(occupied.read_text(), "unrelated user file")
        before = created.manifest.read_bytes()
        with self.assertRaises(ConfigError):
            self.create(new_instance=True, name="codex api3", base_directory=self.base)
        self.assertEqual(created.manifest.read_bytes(), before)
        for name in ("../outside", "bad/name", "NUL", "trailing.", "bad:label", " "):
            with self.subTest(name=name), self.assertRaises(ConfigError):
                self.create(new_instance=True, name=name, base_directory=self.base)

    def test_refresh_only_the_explicit_instance_after_official_application_moves(self):
        app = self.app()
        first = self.create(new_instance=True, base_directory=self.base)
        second = self.create(new_instance=True, base_directory=self.base)
        marker = second.directory / "private-marker"
        marker.write_text("keep second profile")
        before = second.manifest.read_bytes()
        moved = app.with_name("Moved Codex.app")
        app.rename(moved)
        with mock.patch.object(codex_api, "list_codex_api_clients", side_effect=AssertionError("bound refresh needs no global inventory")):
            refreshed = self.create(client=first, application=moved)
        self.assertEqual((refreshed.client_id, refreshed.name, refreshed.directory),
                         (first.client_id, first.name, first.directory))
        self.assertTrue(refreshed.available)
        self.assertFalse(codex_api.refresh_api_client(second).available)
        self.assertEqual(second.manifest.read_bytes(), before)
        self.assertEqual(marker.read_text(), "keep second profile")

    def test_same_labels_at_different_paths_have_stable_disambiguated_identity(self):
        first, _ = self.legacy()
        second, _ = self.legacy("Other API.app")
        duplicate = self.root / "elsewhere/Codex API.app"
        duplicate.parent.mkdir()
        second.rename(duplicate)
        adapter = SimpleNamespace(supported=mock.Mock(return_value=True))
        with mock.patch.object(codex_api, "_legacy_module", return_value=adapter):
            with mock.patch.object(codex_api, "_mac_candidates", return_value=[first, duplicate]):
                clients = codex_api.list_codex_api_clients(home=self.home, platform="darwin", environment=self.environment)
            with mock.patch.object(codex_api, "_mac_candidates", return_value=[duplicate, first]):
                self.assertEqual(codex_api.list_codex_api_clients(home=self.home, platform="darwin", environment=self.environment), clients)
            self.assertEqual(len({client.client_id for client in clients}), 2)
            self.assertEqual(len({client.name for client in clients}), 2)
            self.assertTrue(all(client.name.startswith("Codex API · ") for client in clients))
            self.assertEqual(codex_api.refresh_api_client(clients[0]), clients[0])

    def test_an_api_profile_cannot_become_another_instances_shared_base(self):
        self.app()
        first = self.create(new_instance=True, base_directory=self.base)
        with self.assertRaisesRegex(ConfigError, "原 ChatGPT"):
            self.create(new_instance=True, base_directory=first.directory)
        with self.assertRaises(ConfigError):
            self.create(new_instance=True, base_directory=Path("relative-original"))
        second = self.create(new_instance=True, base_directory=self.base)
        record = json.loads(second.manifest.read_text())
        record["base_directory"] = str(first.directory)
        second.manifest.write_text(json.dumps(record))
        self.assertFalse(codex_api.refresh_api_client(second).available)
        with self.assertRaises(ConfigError):
            self.create(client=second)
        self.assertTrue(codex_api.refresh_api_client(first).available)

    def test_inherited_api_home_uses_the_recorded_original_shared_base(self):
        self.app()
        first = self.create(new_instance=True, base_directory=self.base)
        environment = dict(self.environment, CODEX_HOME=str(first.directory))
        second = codex_api.create_codex_api(home=self.home, platform="darwin", environment=environment, new_instance=True)
        self.assertEqual(json.loads(second.manifest.read_text())["base_directory"], str(self.base))
        self.assertNotEqual(second.directory, first.directory)

    def test_failed_new_instance_creation_preserves_existing_instance_and_user_data(self):
        self.app()
        first = self.create(new_instance=True, base_directory=self.base)
        marker = first.directory / "history-marker"
        marker.write_text("keep")
        before = {path: path.read_bytes() for path in first.manifest.parent.rglob("*") if path.is_file()}
        with mock.patch.object(codex_api, "_new_file", side_effect=OSError("synthetic creation failure")):
            with self.assertRaises(ConfigError):
                self.create(new_instance=True, base_directory=self.base)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertFalse((self.apps / "Codex API2.app").exists())
        self.assertEqual(len(list(first.manifest.parent.parent.iterdir())), 1)

    def test_unavailable_tampered_instance_stays_listed_with_the_same_stable_id(self):
        self.app()
        first = self.create(new_instance=True, base_directory=self.base)
        (first.launcher / "Contents/MacOS/launcher").write_text("untrusted replacement")
        clients = codex_api.list_codex_api_clients(home=self.home, platform="darwin", environment=self.environment)
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0].client_id, first.client_id)
        self.assertEqual(clients[0].name, first.name)
        self.assertFalse(clients[0].available)
        with self.assertRaises(ConfigError):
            self.create(client=first)

    def test_missing_icon_reserves_its_persistent_instance_name_and_identity(self):
        self.app()
        first = self.create(new_instance=True, base_directory=self.base)
        import shutil
        shutil.rmtree(first.launcher)
        clients = codex_api.list_codex_api_clients(home=self.home, platform="darwin", environment=self.environment)
        self.assertEqual((clients[0].client_id, clients[0].name), (first.client_id, first.name))
        self.assertFalse(clients[0].available)
        second = self.create(new_instance=True, base_directory=self.base)
        self.assertEqual(second.name, "Codex API2")
        self.assertTrue(first.directory.is_dir())

    def test_changed_bundle_executable_is_not_opened_as_the_bound_instance(self):
        self.app()
        client = self.create(new_instance=True, base_directory=self.base)
        info_path = client.launcher / "Contents/Info.plist"
        info = plistlib.loads(info_path.read_bytes())
        info["CFBundleExecutable"] = "different-program"
        info_path.write_bytes(plistlib.dumps(info))
        self.assertFalse(codex_api.refresh_api_client(client).available)
        with mock.patch.object(codex_api.subprocess, "run", side_effect=AssertionError("do not open changed bundle")), \
                self.assertRaises(ConfigError):
            codex_api.launch_codex_api(client)

    def test_api_backup_cannot_replace_its_manifest_bootstrap_or_shared_sync_lock(self):
        from cliproxy_config.gateway import make_connection
        from model_fixtures import model_row
        self.app()
        client = self.create(new_instance=True, base_directory=self.base)
        payload = make_connection("https://fixture.invalid/v1", "synthetic-key",
                                  [model_row("synthetic")], "synthetic")
        prepared = codex_api.prepare_api_import(client, payload)
        protected = (client.manifest, client.launcher / "Contents/Info.plist",
                     client.launcher / "Contents/MacOS/launcher", self.base / ".codex-api-shared-settings.lock")
        for path in protected:
            before = path.read_bytes() if path.exists() else None
            with self.subTest(protected=path.name), self.assertRaisesRegex(ConfigError, "备份不能覆盖"):
                codex_api.commit_api_import(prepared, backup_path=path)
            self.assertEqual(path.read_bytes() if path.exists() else None, before)
        self.assertFalse((client.directory / "linux-manager-cliproxyapi.key").exists())

    def test_managed_import_holds_common_settings_lock_for_the_complete_transaction(self):
        from cliproxy_config import codex_api_import, codex_api_runtime
        from cliproxy_config.gateway import make_connection
        from model_fixtures import model_row
        self.app()
        client = self.create(new_instance=True, base_directory=self.base)
        payload = make_connection("https://fixture.invalid/v1", "synthetic-key", [model_row("synthetic")], "synthetic")
        prepared = codex_api.prepare_api_import(client, payload)
        original = codex_api_import.commit_import

        def commit(*args, **kwargs):
            with mock.patch.object(codex_api_runtime, "_SYNC_LOCK_TIMEOUT", 0), self.assertRaises(ConfigError):
                with codex_api_runtime._settings_lock(self.base):
                    self.fail("transaction did not hold shared settings lock")
            return original(*args, **kwargs)

        with mock.patch.object(codex_api_import, "commit_import", side_effect=commit) as checked:
            codex_api.commit_api_import(prepared, backup=False)
        checked.assert_called_once()
        self.assertIsNone(codex_api.validate_api_client(client))

    def test_competing_common_sync_blocks_import_and_restore_without_entering_writes(self):
        from cliproxy_config import codex_api_import, codex_api_runtime
        from cliproxy_config.gateway import make_connection
        from model_fixtures import model_row
        self.app()
        client = self.create(new_instance=True, base_directory=self.base)
        payload = make_connection("https://fixture.invalid/v1", "synthetic-key", [model_row("synthetic")], "synthetic")
        backup = codex_api.commit_api_import(codex_api.prepare_api_import(client, payload))
        prepared = codex_api.prepare_api_import(client, payload)
        restore = codex_api.prepare_api_restore(client, backup.read_bytes())
        before = (client.directory / "config.toml").read_bytes()
        with codex_api_runtime._settings_lock(self.base), mock.patch.object(codex_api_runtime, "_SYNC_LOCK_TIMEOUT", 0), \
                mock.patch.object(codex_api_import, "commit_import") as imported, \
                mock.patch.object(codex_api_import, "commit_restore") as restored:
            with self.assertRaises(ConfigError):
                codex_api.commit_api_import(prepared, backup=False)
            with self.assertRaises(ConfigError):
                codex_api.commit_api_restore(restore)
        imported.assert_not_called()
        restored.assert_not_called()
        self.assertEqual((client.directory / "config.toml").read_bytes(), before)

    def test_overwrite_import_changes_only_the_selected_api_instance(self):
        from cliproxy_config.config import FILES, MAGPIE_FILES
        from cliproxy_config.gateway import make_connection
        from model_fixtures import model_row
        self.app()
        first = self.create(new_instance=True, base_directory=self.base)
        second = self.create(new_instance=True, base_directory=self.base)
        pro_before = (self.base / "config.toml").read_bytes()

        def payload(source, model, key):
            return make_connection("https://fixture.invalid/v1", key, [model_row(model)], model, source=source)

        codex_api.commit_api_import(codex_api.prepare_api_import(first, payload("cliproxyapi", "first", "synthetic-first")), backup=False)
        codex_api.commit_api_import(codex_api.prepare_api_import(second, payload("magpie", "second", "synthetic-second")), backup=False)
        before = {path: path.read_bytes() for path in second.directory.rglob("*") if path.is_file()}
        codex_api.commit_api_import(codex_api.prepare_api_import(first, payload("magpie", "replacement", "synthetic-replacement")), backup=False)
        self.assertFalse((first.directory / FILES[1]).exists())
        self.assertEqual((first.directory / MAGPIE_FILES[1]).read_text(), "synthetic-replacement")
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertEqual((second.directory / MAGPIE_FILES[1]).read_text(), "synthetic-second")
        self.assertEqual((self.base / "config.toml").read_bytes(), pro_before)

    def test_shared_base_change_while_waiting_for_lock_does_not_enter_import(self):
        from contextlib import contextmanager
        from cliproxy_config import codex_api_import
        from cliproxy_config.gateway import make_connection
        from model_fixtures import model_row
        self.app()
        client = self.create(new_instance=True, base_directory=self.base)
        payload = make_connection("https://fixture.invalid/v1", "synthetic-key", [model_row("synthetic")], "synthetic")
        prepared = codex_api.prepare_api_import(client, payload)
        before = (client.directory / "config.toml").read_bytes()

        @contextmanager
        def moved_base(_base):
            value = json.loads(client.manifest.read_text())
            value["base_directory"] = str(self.root / "different-original-home")
            client.manifest.write_text(json.dumps(value))
            yield

        with mock.patch.object(codex_api, "_settings_lock", side_effect=moved_base), \
                mock.patch.object(codex_api_import, "commit_import") as commit:
            with self.assertRaisesRegex(ConfigError, "共享源"):
                codex_api.commit_api_import(prepared, backup=False)
        commit.assert_not_called()
        self.assertEqual((client.directory / "config.toml").read_bytes(), before)

    def test_alternate_launcher_name_conflict_is_preserved(self):
        self.app()
        self.legacy()
        alternate = self.apps / "Codex API（配置助手）.app"
        alternate.mkdir()
        marker = alternate / "user-content.txt"
        marker.write_text("keep alternate entry")
        with self.assertRaisesRegex(ConfigError, "名称已被占用"):
            self.create()
        self.assertEqual(marker.read_text(), "keep alternate entry")
        support, _ = codex_api._locations(self.home, "darwin", self.environment)
        self.assertFalse(support.exists())

    def test_unknown_default_launcher_is_preserved_when_creating_distinct_owned_entry(self):
        self.app()
        unknown = self.app("Codex API.app", "unrelated.application")
        before = (unknown / "Contents/Info.plist").read_bytes()
        created = self.create()
        self.assertEqual(created.launcher.name, "Codex API（配置助手）.app")
        self.assertTrue(created.managed and created.available)
        self.assertEqual((unknown / "Contents/Info.plist").read_bytes(), before)

    def test_multiple_existing_api_entries_are_not_silently_selected(self):
        self.legacy()
        self.legacy("Other API.app")
        status = self.discover()
        self.assertTrue(status.installed)
        self.assertFalse(status.available)
        self.assertIsNone(status.directory)
        with self.assertRaises(ConfigError):
            self.create()

    def test_same_name_is_not_identity_and_is_never_overwritten(self):
        app = self.app("Codex API.app", "unrelated.application")
        before = (app / "Contents/Info.plist").read_bytes()
        self.assertFalse(self.discover().available)
        with self.assertRaises(ConfigError):
            self.create()
        self.assertEqual(before, (app / "Contents/Info.plist").read_bytes())

    def test_create_separates_profiles_and_history_and_preserves_original_bytes(self):
        self.app()
        original = (self.base / "config.toml").read_bytes()
        (self.base / "AGENTS.md").write_text("shared rule")
        (self.base / "skills").mkdir()
        (self.base / "private-login-fixture.json").write_text("must never copy")
        status = self.create()
        self.assertTrue(status.managed and status.available)
        self.assertNotEqual(status.directory, self.base)
        self.assertEqual(self.discover(), status)
        config = tomlkit.parse((status.directory / "config.toml").read_text())
        self.assertNotIn("model", config)
        self.assertNotIn("model_provider", config)
        self.assertEqual(config["approval_policy"], "on-request")
        self.assertEqual(config["sqlite_home"], str(status.directory))
        self.assertTrue((status.directory / "skills").is_symlink())
        self.assertEqual((status.directory / "AGENTS.md").read_text(), "shared rule")
        self.assertFalse((status.directory / "private-login-fixture.json").exists())
        self.assertEqual(original, (self.base / "config.toml").read_bytes())
        self.assertEqual(status, self.create())

    def test_source_launcher_quotes_spaces_unicode_and_shell_metacharacters(self):
        self.app()
        runtime = [str(self.root / "python '$()"), str(self.root / "launch ' &.py")]
        with mock.patch.object(codex_api, "_runtime_command", return_value=runtime), \
                mock.patch.object(codex_api.host_platform, "machine", return_value="arm64"):
            status = self.create()
        script = (status.launcher / "Contents/MacOS/launcher").read_text()
        self.assertEqual(shlex.split(script.splitlines()[1])[1:],
                         ["/usr/bin/arch", "-arm64", *runtime, "--codex-api-launch", str(status.manifest)])

    def test_installed_official_app_is_preferred_over_spotlight_installer_copy(self):
        installed = self.app("ChatGPT.app")
        mounted = self.app(self.root / "Volumes/Installer/Codex.app")
        with mock.patch.object(codex_api, "_mac_candidates", return_value=[mounted, installed]):
            chosen, _, _ = codex_api._official_application(self.home, "darwin", self.environment)
        self.assertEqual(chosen, installed)

    def test_spotlight_copy_is_fallback_only_when_no_installed_official_app_exists(self):
        mounted = self.app(self.root / "Volumes/Installer/Codex.app")
        with mock.patch.object(codex_api, "_mac_candidates", return_value=[mounted]):
            chosen, _, _ = codex_api._official_application(self.home, "darwin", self.environment)
        self.assertEqual(chosen, mounted)

    def test_multiple_official_apps_inside_installation_roots_still_require_selection(self):
        first = self.app("ChatGPT.app")
        second = self.app("Codex.app")
        mounted = self.app(self.root / "Volumes/Installer/Codex.app")
        with mock.patch.object(codex_api, "_mac_candidates", return_value=[mounted, first, second]):
            with self.assertRaisesRegex(ConfigError, "发现多个官方"):
                codex_api._official_application(self.home, "darwin", self.environment)

    def test_explicit_official_app_is_honored_even_outside_installation_roots(self):
        self.app("ChatGPT.app")
        mounted = self.app(self.root / "Volumes/Installer/Codex.app")
        with mock.patch.object(codex_api, "_mac_candidates", side_effect=AssertionError("explicit selection needs no inventory")):
            chosen, _, _ = codex_api._official_application(self.home, "darwin", self.environment, mounted)
        self.assertEqual(chosen, mounted)

    def test_missing_official_app_never_installs_or_starts_anything(self):
        with mock.patch.object(codex_api.subprocess, "Popen", side_effect=AssertionError("no launch")):
            with self.assertRaises(ConfigError):
                self.create()
        self.assertFalse((self.apps / "Codex API.app").exists())

    def test_wrong_bundle_and_missing_bundled_cli_are_not_accepted(self):
        app = self.app(identifier="unrelated.application")
        with self.assertRaises(ConfigError):
            self.create(application=app)
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.openai.codex", "CFBundleExecutable": "Codex"}))
        (app / "Contents/Resources/codex-cli/bin/codex").unlink()
        with self.assertRaises(ConfigError):
            self.create(application=app)

    def test_preexisting_unowned_support_directory_is_preserved(self):
        self.app()
        support, _ = codex_api._locations(self.home, "darwin", self.environment)
        support.mkdir(parents=True)
        marker = support / "user-data.txt"
        marker.write_text("keep")
        with self.assertRaises(ConfigError):
            self.create()
        self.assertEqual(marker.read_text(), "keep")

    def test_failure_rolls_back_only_new_entry_and_support(self):
        self.app()
        original = (self.base / "config.toml").read_bytes()
        support, launcher = codex_api._locations(self.home, "darwin", self.environment)
        with mock.patch.object(codex_api, "_new_file", side_effect=OSError("synthetic denied")):
            with self.assertRaises(ConfigError):
                self.create()
        self.assertFalse(support.exists())
        self.assertFalse(launcher.exists())
        self.assertEqual(original, (self.base / "config.toml").read_bytes())

    def test_modified_managed_launcher_is_not_executed_or_overwritten(self):
        self.app()
        status = self.create()
        script = status.launcher / "Contents/MacOS/launcher"
        script.write_text("changed by user")
        self.assertFalse(self.discover().available)
        with self.assertRaises(ConfigError):
            self.create()
        self.assertEqual(script.read_text(), "changed by user")

    def test_windows_entry_uses_separate_shell_execute_arguments(self):
        exe = self.root / "Codex.exe"
        cli = self.root / "resources/codex.exe"
        cli.parent.mkdir()
        exe.write_bytes(b"fixture")
        cli.write_bytes(b"fixture")
        env = {"LOCALAPPDATA": str(self.home / "AppData/Local")}
        with mock.patch.object(codex_api, "_official_application", return_value=(exe.parent, exe, cli)), \
                mock.patch.object(codex_api, "_windows_application", return_value=(exe.parent, exe, cli)), \
                mock.patch.object(codex_api, "_runtime_command", return_value=[str(self.root / "Config helper.exe")]):
            status = codex_api.create_codex_api(home=self.home, platform="win32", environment=env)
            discovered = codex_api.discover_codex_api(home=self.home, platform="win32", environment=env)
        body = status.launcher.read_text(encoding="utf-16")
        self.assertIn("app.ShellExecute", body)
        self.assertIn("--codex-api-launch", body)
        self.assertNotIn("cmd.exe", body)
        self.assertNotIn("powershell", body)
        self.assertTrue(status.managed)
        self.assertEqual(discovered, status)

    def test_managed_discovery_rechecks_official_bundle_identity(self):
        app = self.app()
        status = self.create()
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "other.application", "CFBundleExecutable": "Codex"}))
        self.assertFalse(self.discover().available)
        with mock.patch.object(codex_api.sys, "platform", "darwin"), \
                mock.patch.object(codex_api.subprocess, "Popen", side_effect=AssertionError("must not execute replaced application")):
            with self.assertRaises(ConfigError):
                codex_api.run_managed_client(status.manifest)

    def test_runtime_uses_current_official_cli_instead_of_manifest_executable(self):
        app = self.app()
        status = self.create()
        document = json.loads(status.manifest.read_text())
        document["executable"] = str(self.root / "untrusted-binary")
        document["cli_path"] = str(self.root / "obsolete-cli")
        status.manifest.write_text(json.dumps(document))
        cli = app / "Contents/Resources/codex-cli/bin/codex"
        cli.unlink()
        new_cli = app / "Contents/Resources/codex"
        new_cli.write_bytes(b"updated cli; never execute")
        config = tomlkit.parse((status.directory / "config.toml").read_text())
        config["model_provider"] = "synthetic-gateway"
        config["model_providers"] = {"synthetic-gateway": {"wire_api": "responses"}}
        (status.directory / "config.toml").write_text(tomlkit.dumps(config))
        process = mock.Mock()
        process.poll.side_effect = [None, 0]
        with mock.patch.object(codex_api.sys, "platform", "darwin"), \
                mock.patch.object(codex_api.subprocess, "Popen", return_value=process) as start, \
                mock.patch.object(codex_api.time, "sleep"):
            codex_api.run_managed_client(status.manifest)
        self.assertEqual(start.call_args.args[0][0], str(app / "Contents/MacOS/Codex"))
        self.assertEqual(start.call_args.kwargs["env"]["CODEX_CLI_PATH"], str(new_cli))

    def test_owned_entry_refresh_relocates_official_app_and_helper_without_touching_data(self):
        app = self.app()
        status = self.create()
        desktop_marker = status.directory.parent / "desktop/user-history.txt"
        desktop_marker.write_text("keep desktop data")
        before_config = (status.directory / "config.toml").read_bytes()
        before_sync = (status.directory.parent / "shared-settings-state.json").read_bytes()
        moved = app.with_name("Moved Codex.app")
        app.rename(moved)
        self.assertFalse(self.discover().available)
        helper = [str(self.root / "relocated helper"), str(self.root / "new launch.py")]
        with mock.patch.object(codex_api, "_runtime_command", return_value=helper):
            refreshed = self.create(application=moved)
        self.assertTrue(refreshed.available)
        manifest = json.loads(status.manifest.read_text())
        self.assertEqual(manifest["application"], str(moved))
        command = shlex.split((status.launcher / "Contents/MacOS/launcher").read_text().splitlines()[1])[1:]
        self.assertEqual(command, ["/usr/bin/arch", "-" + codex_api.host_platform.machine(),
                                   *helper, "--codex-api-launch", str(status.manifest)])
        self.assertEqual(before_config, (status.directory / "config.toml").read_bytes())
        self.assertEqual(before_sync, (status.directory.parent / "shared-settings-state.json").read_bytes())
        self.assertEqual(desktop_marker.read_text(), "keep desktop data")

    def test_refresh_lost_write_reply_restores_both_owned_files_and_preserves_profile(self):
        self.app()
        status = self.create()
        bootstrap = status.launcher / "Contents/MacOS/launcher"
        before_manifest, before_bootstrap = status.manifest.read_bytes(), bootstrap.read_bytes()
        before_config = (status.directory / "config.toml").read_bytes()
        real_replace = codex_api._replace_owned
        def lost_reply(path, raw, expected, mode):
            real_replace(path, raw, expected, mode)
            if path == status.manifest and raw != before_manifest:
                raise OSError("synthetic lost acknowledgment")
        with mock.patch.object(codex_api, "_runtime_command", return_value=[str(self.root / "new-helper")]), \
                mock.patch.object(codex_api, "_replace_owned", side_effect=lost_reply):
            with self.assertRaises(ConfigError):
                self.create()
        self.assertEqual(status.manifest.read_bytes(), before_manifest)
        self.assertEqual(bootstrap.read_bytes(), before_bootstrap)
        self.assertEqual((status.directory / "config.toml").read_bytes(), before_config)
        self.assertTrue(self.discover().available)

    def test_child_environment_excludes_running_chat_and_provider_identity(self):
        document = {"directory": "independent-profile", "user_data": "independent-desktop", "cli_path": "bundled-cli"}
        env = codex_api._launch_environment(document, {
            "HOME": "base", "Path": "windows-system-path", "SystemRoot": "windows-root",
            "CODEX_HOME": "old", "CODEX_THREAD_ID": "old-chat", "OPENAI_API_KEY": "synthetic-private"})
        self.assertEqual(env["CODEX_HOME"], "independent-profile")
        self.assertEqual(env["CODEX_ELECTRON_USER_DATA_PATH"], "independent-desktop")
        self.assertEqual(env["CODEX_CLI_PATH"], "bundled-cli")
        self.assertEqual(env["Path"], "windows-system-path")
        self.assertNotIn("CODEX_THREAD_ID", env)
        self.assertNotIn("OPENAI_API_KEY", env)

    def test_runtime_does_not_launch_an_unconfigured_api_profile(self):
        self.app()
        status = self.create()
        with mock.patch.object(codex_api.sys, "platform", "darwin"), \
                mock.patch.object(codex_api.subprocess, "Popen", side_effect=AssertionError("must not start official login")):
            with self.assertRaisesRegex(ConfigError, "先.*导入模型"):
                codex_api.run_managed_client(status.manifest)

    def test_supervisor_only_starts_its_owned_isolated_process(self):
        self.app()
        status = self.create()
        config_path = status.directory / "config.toml"
        config = tomlkit.parse(config_path.read_text())
        config["model_provider"] = "synthetic-gateway"
        config["model_providers"] = {"synthetic-gateway": {"wire_api": "responses"}}
        config_path.write_text(tomlkit.dumps(config))
        process = mock.Mock()
        process.poll.side_effect = [None, None, 0]
        with mock.patch.object(codex_api.sys, "platform", "darwin"), \
                mock.patch.object(codex_api.subprocess, "Popen", return_value=process) as start, \
                mock.patch.object(codex_api.time, "sleep"):
            codex_api.run_managed_client(status.manifest)
        command = start.call_args.args[0]
        self.assertIn("--user-data-dir=" + str(status.directory.parent / "desktop"), command)
        self.assertEqual(start.call_args.kwargs["env"]["CODEX_HOME"], str(status.directory))
        process.terminate.assert_not_called()

    def configured_status(self):
        self.app()
        status = self.create()
        path = status.directory / "config.toml"
        doc = tomlkit.parse(path.read_text())
        doc["model_provider"] = "synthetic-gateway"
        doc["model_providers"] = {"synthetic-gateway": {"wire_api": "responses"}}
        path.write_text(tomlkit.dumps(doc))
        return status

    def test_status_file_write_failure_does_not_orphan_live_child(self):
        status = self.configured_status()
        process = mock.Mock()
        process.poll.side_effect = [None, None, None, 0]
        with mock.patch.object(codex_api.sys, "platform", "darwin"), \
                mock.patch.object(codex_api.subprocess, "Popen", return_value=process), \
                mock.patch.object(codex_api, "_new_file", side_effect=OSError("status unavailable")), \
                mock.patch.object(codex_api.time, "sleep") as sleep:
            codex_api.run_managed_client(status.manifest)
        self.assertEqual(sleep.call_count, 3)
        process.terminate.assert_not_called()

    def test_unexpected_supervisor_failure_cleans_up_only_its_new_child(self):
        status = self.configured_status()
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch.object(codex_api.sys, "platform", "darwin"), \
                mock.patch.object(codex_api.subprocess, "Popen", return_value=process), \
                mock.patch.object(codex_api.time, "sleep", side_effect=[None, RuntimeError("synthetic supervisor failure")]):
            with self.assertRaises(ConfigError):
                codex_api.run_managed_client(status.manifest)
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=10)
        process.kill.assert_not_called()

    def test_duplicate_supervisor_is_locked_without_starting_another_instance(self):
        self.app()
        status = self.create()
        with launch_lock(status.manifest.parent, "darwin"):
            with self.assertRaises(ConfigError):
                with launch_lock(status.manifest.parent, "darwin"):
                    self.fail("duplicate lock")


class WindowsCodexAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-api-windows- 中文' 空格-")
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.exe = self.root / "installed/Codex.exe"
        self.cli = self.root / "installed/resources/codex.exe"
        self.cli.parent.mkdir(parents=True)
        self.exe.write_bytes(b"synthetic desktop; never run")
        self.cli.write_bytes(b"synthetic cli; never run")
        self.environment = {"LOCALAPPDATA": str(self.home / "AppData/Local")}

    def tearDown(self):
        self.temp.cleanup()

    def test_windows_numbered_instances_are_separate_and_discovered_without_executing_entries(self):
        old = self.home / "Desktop/codex api1.vbs"
        old.parent.mkdir()
        old.write_text("unrelated user launcher", encoding="utf-16")
        resolved = (self.exe.parent, self.exe, self.cli)
        with mock.patch.object(codex_api, "_official_application", return_value=resolved), \
                mock.patch.object(codex_api, "_windows_application", return_value=resolved), \
                mock.patch.object(codex_api, "_runtime_command", return_value=[str(self.root / "Config helper.exe")]), \
                mock.patch.object(codex_api.subprocess, "Popen", side_effect=AssertionError("creation never starts a client")):
            first = codex_api.create_codex_api(home=self.home, platform="win32", environment=self.environment, new_instance=True)
            second = codex_api.create_codex_api(home=self.home, platform="win32", environment=self.environment, new_instance=True)
            self.assertEqual((first.name, second.name), ("Codex API2", "Codex API3"))
            self.assertNotEqual(first.directory, second.directory)
            self.assertNotEqual(first.client_id, second.client_id)
            with mock.patch.object(codex_api.subprocess, "run", side_effect=AssertionError("static entry inventory")):
                clients = codex_api.list_codex_api_clients(home=self.home, platform="win32", environment=self.environment)
            self.assertEqual(clients, (first, second))
            original_second = second.manifest.read_bytes()
            self.assertEqual(codex_api.create_codex_api(home=self.home, platform="win32", environment=self.environment,
                                                      client=first).client_id, first.client_id)
            self.assertEqual(second.manifest.read_bytes(), original_second)
            with self.assertRaises(ConfigError):
                codex_api.create_codex_api(home=self.home, platform="win32", environment=self.environment,
                                          new_instance=True, base_directory=first.directory)
        self.assertEqual(old.read_text(encoding="utf-16"), "unrelated user launcher")

    def test_windows_untrusted_desktop_manifest_pointer_is_not_read(self):
        desktop = self.home / "Desktop"
        desktop.mkdir()
        unrelated = self.root / "unrelated/client.json"
        suspicious = desktop / "Unknown.vbs"
        suspicious.write_text("' CLIProxyAPIConfigManifest: " + json.dumps(str(unrelated)) + "\n",
                              encoding="utf-16")
        with mock.patch.object(codex_api, "_metadata", side_effect=AssertionError("no foreign metadata reads")), \
                mock.patch.object(codex_api.subprocess, "run", side_effect=AssertionError("no unknown script execution")):
            clients = codex_api.list_codex_api_clients(home=self.home, platform="win32", environment=self.environment)
        self.assertEqual(clients, ())

    def test_windows_creation_discovery_and_tamper_detection(self):
        resolved = (self.exe.parent, self.exe, self.cli)
        with mock.patch.object(codex_api, "_official_application", return_value=resolved), \
                mock.patch.object(codex_api, "_windows_application", return_value=resolved), \
                mock.patch.object(codex_api, "_runtime_command", return_value=[str(self.root / "Config helper.exe")]):
            status = codex_api.create_codex_api(home=self.home, platform="win32", environment=self.environment)
            self.assertTrue(status.available and status.managed)
            self.assertEqual(codex_api.discover_codex_api(home=self.home, platform="win32", environment=self.environment), status)
            body = status.launcher.read_text(encoding="utf-16")
            self.assertIn("app.ShellExecute", body)
            self.assertIn("--codex-api-launch", body)
            self.assertNotIn("cmd.exe", body)
            status.launcher.write_text("user replacement", encoding="utf-16")
            found = codex_api.discover_codex_api(home=self.home, platform="win32", environment=self.environment)
            self.assertFalse(found.available)
            with self.assertRaises(ConfigError):
                codex_api.create_codex_api(home=self.home, platform="win32", environment=self.environment)
            self.assertEqual(status.launcher.read_text(encoding="utf-16"), "user replacement")

    def test_windows_official_identity_comes_from_static_version_metadata(self):
        result = mock.Mock(returncode=0, stdout=json.dumps({"product": "Codex", "company": "OpenAI"}))
        with mock.patch.object(codex_api.subprocess, "run", return_value=result) as run:
            app, exe, cli = codex_api._windows_application(self.exe)
        self.assertEqual((app, exe, cli), (self.exe.parent, self.exe, self.cli))
        self.assertIn("-EncodedCommand", run.call_args.args[0])
        result.stdout = json.dumps({"product": "Codex", "company": "Other vendor"})
        with mock.patch.object(codex_api.subprocess, "run", return_value=result):
            with self.assertRaises(ValueError):
                codex_api._windows_application(self.exe)

    def test_windows_external_same_name_is_preserved_beside_owned_entry(self):
        old = self.home / "Desktop/Codex API.vbs"
        old.parent.mkdir()
        old.write_text("unrelated existing launcher")
        resolved = (self.exe.parent, self.exe, self.cli)
        with mock.patch.object(codex_api, "_official_application", return_value=resolved), \
                mock.patch.object(codex_api, "_windows_application", return_value=resolved), \
                mock.patch.object(codex_api, "_runtime_command", return_value=[str(self.root / "Config helper.exe")]):
            status = codex_api.create_codex_api(home=self.home, platform="win32", environment=self.environment)
            found = codex_api.discover_codex_api(home=self.home, platform="win32", environment=self.environment)
        self.assertEqual(old.read_text(), "unrelated existing launcher")
        self.assertEqual(status.launcher.name, "Codex API（配置助手）.vbs")
        self.assertTrue(status.managed and status.available)
        self.assertEqual(found, status)

    @unittest.skipUnless(os.name == "nt", "native Windows file locking")
    def test_native_windows_duplicate_launch_lock(self):
        with launch_lock(self.root, "win32"):
            with self.assertRaises(ConfigError):
                with launch_lock(self.root, "win32"):
                    self.fail("duplicate API supervisor")


class SharedSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.base = self.root / "base"
        self.profile = self.root / "support/profile"
        self.base.mkdir()
        self.profile.parent.mkdir()
        self.base_path = self.base / "config.toml"
        self.api_path = self.profile / "config.toml"
        self.base_path.write_text('model="official"\nmodel_provider="openai"\napproval_policy="on-request"\n[model_providers.private]\napi_key="synthetic-private-value"\n[mcp_servers.sample]\ncommand="base"\n')
        self.sync = ProfileSync(self.profile.parent, self.base, self.profile)
        self.assertEqual(self.sync.initialize()["status"], "ok")

    def tearDown(self):
        self.temp.cleanup()

    def edit(self, path, **changes):
        doc = tomlkit.parse(path.read_text())
        doc.update(changes)
        path.write_text(tomlkit.dumps(doc))

    def config(self, path):
        return tomlkit.parse(path.read_text())

    def test_initial_projection_never_copies_providers_or_authentication(self):
        api = self.config(self.api_path)
        self.assertNotIn("model_providers", api)
        self.assertNotIn("synthetic-private-value", self.api_path.read_text())
        state = self.sync.state_path.read_text()
        self.assertNotIn("approval_policy", state)
        self.assertNotIn("synthetic-private-value", state)
        self.assertTrue(all(len(k) == 64 and len(v) == 64 for k, v in json.loads(state)["baseline"].items()))

    def test_common_changes_merge_both_directions_and_private_fields_stay_local(self):
        self.edit(self.base_path, approval_policy="never", model="different-pro-model")
        self.edit(self.api_path, sandbox_mode="workspace-write", model="api-model", model_provider="magpie")
        result = self.sync.sync_once()
        self.assertEqual(result["status"], "ok")
        base, api = self.config(self.base_path), self.config(self.api_path)
        self.assertEqual(api["approval_policy"], "never")
        self.assertEqual(base["sandbox_mode"], "workspace-write")
        self.assertEqual(base["model"], "different-pro-model")
        self.assertEqual(api["model"], "api-model")
        self.assertEqual(base["model_provider"], "openai")
        self.assertEqual(api["model_provider"], "magpie")

    def test_conflicting_leaf_is_preserved_while_unrelated_change_merges(self):
        self.edit(self.base_path, approval_policy="never", sandbox_mode="read-only")
        self.edit(self.api_path, approval_policy="untrusted")
        result = self.sync.sync_once()
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(self.config(self.base_path)["approval_policy"], "never")
        self.assertEqual(self.config(self.api_path)["approval_policy"], "untrusted")
        self.assertEqual(self.config(self.api_path)["sandbox_mode"], "read-only")
        self.assertEqual(self.sync.sync_once()["status"], "conflict")

    def test_deletion_of_unchanged_shared_table_propagates(self):
        doc = self.config(self.base_path)
        del doc["mcp_servers"]
        self.base_path.write_text(tomlkit.dumps(doc))
        self.assertEqual(self.sync.sync_once()["status"], "ok")
        self.assertNotIn("mcp_servers", self.config(self.api_path))

    def test_whole_table_deletion_after_a_leaf_merge_is_not_resurrected(self):
        base = self.config(self.base_path)
        base["mcp_servers"]["sample"]["command"] = "new command"
        self.base_path.write_text(tomlkit.dumps(base))
        self.assertEqual(self.sync.sync_once()["status"], "ok")
        api = self.config(self.api_path)
        del api["mcp_servers"]
        self.api_path.write_text(tomlkit.dumps(api))
        self.assertEqual(self.sync.sync_once()["status"], "ok")
        self.assertNotIn("mcp_servers", self.config(self.base_path))
        self.assertNotIn("mcp_servers", self.config(self.api_path))

    def test_nested_new_thread_routing_stays_local_but_other_model_settings_merge(self):
        self.edit(self.base_path, openai_base_url="official-url", model_catalog_url="official-catalog",
                  models={"new_thread": {"model": "official", "reasoning_effort": "high", "show_picker": True}, "default_sort": "name"})
        self.edit(self.api_path, openai_base_url="api-url", model_catalog_url="api-catalog",
                  models={"new_thread": {"model": "api", "reasoning_effort": "low"}})
        self.assertEqual(self.sync.sync_once()["status"], "ok")
        api, base = self.config(self.api_path), self.config(self.base_path)
        self.assertEqual(api["openai_base_url"], "api-url")
        self.assertEqual(base["model_catalog_url"], "official-catalog")
        self.assertEqual(api["models"]["new_thread"]["model"], "api")
        self.assertEqual(api["models"]["new_thread"]["reasoning_effort"], "low")
        self.assertEqual(base["models"]["new_thread"]["model"], "official")
        self.assertTrue(api["models"]["new_thread"]["show_picker"])
        del base["models"]
        self.base_path.write_text(tomlkit.dumps(base))
        self.assertEqual(self.sync.sync_once()["status"], "ok")
        api = self.config(self.api_path)
        self.assertEqual(api["models"]["new_thread"]["model"], "api")
        self.assertNotIn("default_sort", api["models"])
        self.assertNotIn("show_picker", api["models"]["new_thread"])

    def test_sync_survives_supervisor_restart_using_hash_baseline(self):
        self.edit(self.api_path, approval_policy="never")
        restarted = ProfileSync(self.profile.parent, self.base, self.profile)
        self.assertEqual(restarted.sync_once()["status"], "ok")
        self.assertEqual(self.config(self.base_path)["approval_policy"], "never")

    def test_malformed_config_and_state_are_preserved(self):
        self.base_path.write_text('bad = "unterminated')
        before = self.api_path.read_bytes()
        self.assertEqual(self.sync.sync_once()["status"], "error")
        self.assertEqual(before, self.api_path.read_bytes())
        self.sync.state_path.write_text("invalid")
        with self.assertRaises(ConfigError):
            ProfileSync(self.profile.parent, self.base, self.profile)
        self.assertEqual(self.sync.state_path.read_text(), "invalid")

    def test_skill_and_rule_links_share_one_source_without_history_links(self):
        (self.base / "skills").mkdir()
        (self.base / "skills/example.md").write_text("skill")
        (self.base / "AGENTS.md").write_text("rule")
        self.assertEqual(self.sync.sync_once()["status"], "ok")
        self.assertEqual((self.profile / "skills/example.md").read_text(), "skill")
        self.assertEqual((self.profile / "AGENTS.md").read_text(), "rule")
        for name in ("sessions", "projects", "auth.json", "state.sqlite"):
            self.assertFalse((self.profile / name).exists())

    def test_unmanaged_existing_shared_entry_is_not_replaced(self):
        link = self.profile / "AGENTS.md"
        link.unlink(missing_ok=True)
        link.write_text("independent user rule")
        self.sync.state["links"].pop("AGENTS.md")
        self.assertEqual(self.sync.sync_once()["status"], "conflict")
        self.assertEqual(link.read_text(), "independent user rule")

    def test_atomic_rule_replacement_updates_target_without_replacing_pro_symlink(self):
        shared_rule = self.root / "global-rule.md"
        shared_rule.write_text("base rule")
        try:
            (self.base / "AGENTS.md").symlink_to(shared_rule)
        except OSError:
            self.skipTest("creating a Pro-side file symlink requires Windows developer mode")
        self.assertEqual(self.sync.sync_once()["status"], "ok")
        api_rule = self.profile / "AGENTS.md"
        api_rule.unlink()
        api_rule.write_text("api edit")
        self.assertEqual(self.sync.sync_once()["status"], "ok")
        self.assertEqual(shared_rule.read_text(), "api edit")
        self.assertTrue((self.base / "AGENTS.md").is_symlink())

    def test_rule_replaced_before_first_poll_uses_initial_content_baseline(self):
        fresh = self.root / "fresh/profile"
        fresh.parent.mkdir()
        (self.base / "AGENTS.md").write_text("base rule")
        sync = ProfileSync(fresh.parent, self.base, fresh)
        self.assertEqual(sync.initialize()["status"], "ok")
        target = fresh / "AGENTS.md"
        target.unlink(missing_ok=True)
        target.write_text("new rule")
        self.assertEqual(sync.sync_once()["status"], "ok")
        self.assertEqual((self.base / "AGENTS.md").read_text(), "new rule")

    def test_windows_shared_file_copy_fallback_is_bidirectional(self):
        # Use a fresh profile to exercise Windows without symlink privileges.
        profile = self.root / "windows/profile"
        profile.parent.mkdir()
        (self.base / "AGENTS.md").write_text("old rule")
        sync = ProfileSync(profile.parent, self.base, profile, platform="win32")
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("not permitted")):
            self.assertEqual(sync.initialize()["status"], "ok")
        target = profile / "AGENTS.md"
        self.assertFalse(target.is_symlink())
        target.write_text("api rule")
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("not permitted")):
            self.assertEqual(sync.sync_once()["status"], "ok")
        self.assertEqual((self.base / "AGENTS.md").read_text(), "api rule")
        (self.base / "AGENTS.md").write_text("base rule")
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("not permitted")):
            self.assertEqual(sync.sync_once()["status"], "ok")
        self.assertEqual(target.read_text(), "base rule")
        (self.base / "AGENTS.md").unlink()
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("not permitted")):
            self.assertEqual(sync.sync_once()["status"], "ok")
        self.assertFalse(target.exists())

    def test_windows_copy_deletion_preserves_concurrently_changed_api_rule(self):
        profile = self.root / "windows/profile"
        profile.parent.mkdir()
        source = self.base / "AGENTS.md"
        source.write_text("old rule")
        sync = ProfileSync(profile.parent, self.base, profile, platform="win32")
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("not permitted")):
            self.assertEqual(sync.initialize()["status"], "ok")
        target = profile / "AGENTS.md"
        source.unlink()
        target.write_text("api user edit")
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("not permitted")):
            self.assertEqual(sync.sync_once()["status"], "conflict")
        self.assertEqual(target.read_text(), "api user edit")

    def test_precommit_concurrent_edit_does_not_get_overwritten(self):
        from cliproxy_config import codex_api_runtime as runtime
        original_write = runtime._write
        self.edit(self.api_path, approval_policy="never")
        def race(path, raw, expected):
            if path == self.base_path:
                self.base_path.write_text('approval_policy="untrusted"\n')
            return original_write(path, raw, expected)
        with mock.patch.object(runtime, "_write", side_effect=race):
            self.assertEqual(self.sync.sync_once()["status"], "conflict")
        self.assertEqual(self.config(self.base_path)["approval_policy"], "untrusted")


if __name__ == "__main__":
    unittest.main()
