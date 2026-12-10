"""Synthetic deletion fixtures; no desktop, real profile or service is used."""
from dataclasses import FrozenInstanceError, replace
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from cliproxy_config import codex_api, codex_api_delete as deletion
from cliproxy_config.codex_api_runtime import launch_lock
from cliproxy_config.crypto import ConfigError


@unittest.skipIf(os.name == "nt", "POSIX fixture app and symlink construction")
class APIDeleteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="api-delete-fixture-")
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.apps = self.home / "Applications"
        self.base = self.home / ".codex"
        self.base.mkdir(parents=True)
        (self.base / "config.toml").write_text('model_provider="openai"\n')
        (self.base / "skills").mkdir()
        (self.base / "skills/shared.txt").write_text("must survive")
        (self.base / "AGENTS.md").write_text("shared instructions")
        app = self.apps / "Codex.app"
        (app / "Contents/MacOS").mkdir(parents=True)
        (app / "Contents/Resources/codex-cli/bin").mkdir(parents=True)
        (app / "Contents/MacOS/Codex").write_bytes(b"synthetic; do not run")
        (app / "Contents/Resources/codex-cli/bin/codex").write_bytes(b"synthetic; do not run")
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.openai.codex", "CFBundleExecutable": "Codex"}))
        self.environment = {"CLIPROXY_CODEX_APPLICATIONS": str(self.apps)}
        self.processes = mock.patch.object(deletion, "_process_records", return_value=[])
        self.processes.start()
        self.addCleanup(self.processes.stop)

    def tearDown(self):
        self.temp.cleanup()

    def create(self, **kwargs):
        return codex_api.create_codex_api(home=self.home, platform="darwin", environment=self.environment, **kwargs)

    def clients(self):
        return codex_api.list_codex_api_clients(home=self.home, platform="darwin", environment=self.environment)

    def session(self, client, cwd=None, name="rollout-fixture.jsonl"):
        folder = client.directory / "sessions/2026/01/01"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(cwd or self.root / "project")}}) + "\n")
        return path

    def legacy_fixture(self):
        from test_codex_legacy_delete import LegacyDeleteTests
        fixture = LegacyDeleteTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_prepare_readonly_preview_safe_frozen_and_commit_hides_entry(self):
        client = self.create(new_instance=True)
        (client.directory / "auth.json").write_text('{"synthetic_secret":"never preview"}')
        session = self.session(client)
        before = {path: path.read_bytes() for path in client.manifest.parent.rglob("*") if path.is_file() and not path.is_symlink()}
        prepared = codex_api.prepare_api_delete(client)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertFalse(prepared.needs_quit)
        self.assertEqual(prepared.client_id, client.client_id)
        with self.assertRaises(FrozenInstanceError):
            prepared.kind = "wrong"
        preview = codex_api.preview_api_delete(prepared)
        self.assertNotIn("never preview", preview)
        self.assertNotIn(str(client.directory), preview)
        self.assertIn("不是安全擦除", preview)
        result = codex_api.commit_api_delete(prepared)
        self.assertTrue(result.recoverable)
        self.assertFalse(client.manifest.exists())
        self.assertFalse(session.exists())
        self.assertEqual(self.clients(), ())
        self.assertTrue((result.quarantine_path / "removal.json").is_file())
        self.assertTrue(all(path.suffix not in {".app", ".vbs"} and path.name != "client.json" for path in result.quarantine_path.iterdir()))
        self.assertEqual((self.base / "skills/shared.txt").read_text(), "must survive")
        self.assertEqual((self.base / "AGENTS.md").read_text(), "shared instructions")

    def test_v1_parent_instances_other_client_unknown_and_sources_stay(self):
        old = self.create()
        other = self.create(new_instance=True)
        support = old.manifest.parent
        unknown = support / "unknown"
        unknown.mkdir()
        (unknown / "mine.txt").write_text("user-owned")
        project = old.directory / "my-project"
        project.mkdir()
        (project / "pyproject.toml").write_text("[project]")
        (project / "config.toml").write_text("actual project")
        worktree = old.directory / "worktrees/branch"
        worktree.mkdir(parents=True)
        (worktree / "source.py").write_text("print('stay')")
        snapshot = {path: path.read_bytes() for path in other.manifest.parent.rglob("*") if path.is_file() and not path.is_symlink()}
        result = codex_api.commit_api_delete(codex_api.prepare_api_delete(old))
        self.assertGreater(result.retained_count, 0)
        self.assertEqual((unknown / "mine.txt").read_text(), "user-owned")
        self.assertTrue((project / "config.toml").exists())
        self.assertTrue((worktree / "source.py").exists())
        self.assertTrue((support / "instances").exists())
        self.assertEqual(snapshot, {path: path.read_bytes() for path in snapshot})
        self.assertEqual([item.client_id for item in self.clients()], [other.client_id])

    def test_v1_unknown_bundle_stays_without_placeholder_rediscovery(self):
        client = self.create()
        unknown = client.launcher / "user-unknown.txt"
        unknown.write_text("keep original path")
        result = codex_api.commit_api_delete(codex_api.prepare_api_delete(client))
        self.assertTrue(unknown.exists())
        self.assertGreater(result.retained_count, 0)
        self.assertEqual(self.clients(), ())
        # A new metadata-bearing application at that path must be visible as
        # unknown again, even while the old removal record is retained.
        info = client.launcher / "Contents/Info.plist"
        info.parent.mkdir(parents=True)
        info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "some.other.app"}))
        self.assertTrue(self.clients()[0].installed)

    def test_unknown_default_app_without_removal_proof_remains_visible(self):
        expected = self.apps / "Codex API.app"
        expected.mkdir()
        (expected / "user-unknown.txt").write_text("unknown")
        clients = self.clients()
        self.assertEqual(len(clients), 1)
        self.assertFalse(clients[0].available)
        self.assertEqual(clients[0].launcher, expected)

    def test_legacy_unknown_residual_uses_same_removal_index_as_managed(self):
        fixture = self.legacy_fixture()
        launcher = self.apps / "Codex API.app"
        fixture.client.launcher.rename(launcher)
        fixture.client = replace(fixture.client, launcher=launcher)
        unknown = launcher / "user-unknown.txt"
        unknown.write_text("legacy unknown")
        self.assertTrue(any(client.legacy for client in self.clients()))
        result = codex_api.commit_api_delete(codex_api.prepare_api_delete(fixture.client))
        self.assertTrue(unknown.exists())
        self.assertEqual(result.quarantine_path.parent, self.apps / ".codex-api-removed")
        self.assertEqual(self.clients(), ())

    def test_legacy_shutdown_may_update_or_create_only_exact_declared_logs(self):
        from cliproxy_config import codex_legacy_delete as adapter
        for existed in (True, False):
            with self.subTest(existed=existed):
                fixture = self.legacy_fixture()
                log = fixture.support / "service-output.log"
                if existed:
                    log.write_text("before shutdown\n")
                info = plistlib.loads(fixture.plist.read_bytes())
                # Repeated stdout/stderr targets must be captured just once.
                info.update(StandardOutPath=str(log), StandardErrorPath=str(log))
                fixture.plist.write_bytes(plistlib.dumps(info))
                prepared = codex_api.prepare_api_delete(fixture.client)
                original = fixture.launchctl
                def shutdown(*args):
                    result = original(*args)
                    if args[0] == "bootout":
                        with log.open("a") as stream:
                            stream.write("normal service shutdown\n")
                    return result
                with mock.patch.object(adapter, "_launchctl", side_effect=shutdown):
                    result = codex_api.commit_api_delete(prepared)
                self.assertFalse(log.exists())
                self.assertFalse(fixture.loaded)
                record = json.loads((result.quarantine_path / "removal.json").read_bytes())
                rows = [row for row in record["items"] if row["original"] == str(log)]
                self.assertEqual(len(rows), 1)
                self.assertIn("normal service shutdown", (result.quarantine_path / rows[0]["stored"]).read_text())

    def test_legacy_shutdown_nonlog_changes_still_reject_and_restore_exact_job(self):
        from cliproxy_config import codex_legacy_delete as adapter
        for category in ("config", "database", "desktop"):
            with self.subTest(category=category):
                fixture = self.legacy_fixture()
                log = fixture.support / "service-output.log"
                log.write_text("before\n")
                info = plistlib.loads(fixture.plist.read_bytes())
                info["StandardOutPath"] = str(log)
                fixture.plist.write_bytes(plistlib.dumps(info))
                if category == "config":
                    target = fixture.profile / "config.toml"
                elif category == "desktop":
                    target = fixture.support / "desktop/Preferences"
                else:
                    target = fixture.profile / "state_5.sqlite"
                    connection = sqlite3.connect(target)
                    try:
                        connection.execute("CREATE TABLE threads(cwd TEXT)")
                        connection.commit()
                    finally:
                        connection.close()
                prepared = codex_api.prepare_api_delete(fixture.client)
                original = fixture.launchctl
                def shutdown(*args):
                    result = original(*args)
                    if args[0] == "bootout":
                        log.write_text("normal shutdown\n")
                        if category == "database":
                            connection = sqlite3.connect(target)
                            try:
                                connection.execute("INSERT INTO threads VALUES (?)", (str(self.root),))
                                connection.commit()
                            finally:
                                connection.close()
                        else:
                            with target.open("a") as stream:
                                stream.write("\n# concurrent change\n")
                    return result
                with mock.patch.object(adapter, "_launchctl", side_effect=shutdown), self.assertRaises(ConfigError):
                    codex_api.commit_api_delete(prepared)
                self.assertTrue(fixture.loaded)
                self.assertTrue(fixture.client.launcher.exists())
                self.assertTrue(target.exists())
                controls = [call[0] for call in fixture.calls if call[0] != "print"]
                self.assertEqual(controls, ["bootout", "bootstrap", "kickstart"])

    def test_legacy_log_refresh_failure_rolls_back_before_exact_service_recovery(self):
        from cliproxy_config import codex_legacy_delete as adapter
        fixture = self.legacy_fixture()
        log = fixture.support / "service-output.log"
        log.write_text("before\n")
        info = plistlib.loads(fixture.plist.read_bytes())
        info["StandardOutPath"] = str(log)
        fixture.plist.write_bytes(plistlib.dumps(info))
        prepared = codex_api.prepare_api_delete(fixture.client)
        before = {row.path: os.readlink(row.path) if row.path.is_symlink() else row.path.read_bytes()
                  for row in prepared._snapshots if row.path != log}
        original = fixture.launchctl
        def shutdown(*args):
            result = original(*args)
            if args[0] == "bootout":
                log.write_text("normal shutdown\n")
            return result
        real_move = deletion._move
        moves = 0
        def fail_once(source, destination):
            nonlocal moves
            moves += 1
            if moves == 3:
                raise OSError("fixture failure")
            real_move(source, destination)
        with mock.patch.object(adapter, "_launchctl", side_effect=shutdown), \
                mock.patch.object(deletion, "_move", side_effect=fail_once), self.assertRaises(ConfigError):
            codex_api.commit_api_delete(prepared)
        self.assertTrue(fixture.loaded)
        self.assertEqual(before, {path: os.readlink(path) if path.is_symlink() else path.read_bytes() for path in before})
        self.assertEqual(log.read_text(), "normal shutdown\n")

    def test_root_and_home_cwd_do_not_hide_owned_but_embedded_source_is_protected(self):
        client = self.create(new_instance=True)
        self.session(client, Path("/"), "rollout-root.jsonl")
        self.session(client, self.home, "rollout-home.jsonl")
        nested = client.directory / "sessions/embedded"
        nested.mkdir()
        protected = nested / "rollout-real-project.jsonl"
        protected.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(nested)}}) + "\n")
        prepared = codex_api.prepare_api_delete(client)
        moved = {row.path for row in prepared._snapshots}
        self.assertIn(client.directory / "config.toml", moved)
        self.assertNotIn(protected, moved)
        codex_api.commit_api_delete(prepared)
        self.assertTrue(protected.exists())

    def test_config_and_sqlite_paths_protect_in_profile_project(self):
        client = self.create(new_instance=True)
        project = client.directory / "log/embedded"
        project.mkdir(parents=True)
        protected = project / "codex-tui.log"
        protected.write_text("actual source regardless of suffix")
        with (client.directory / "config.toml").open("a") as stream:
            stream.write('\n[projects.' + json.dumps(str(project)) + ']\ntrust_level="trusted"\n')
        db = client.directory / "state_5.sqlite"
        connection = sqlite3.connect(db)
        connection.execute("CREATE TABLE threads (cwd TEXT)")
        connection.execute("INSERT INTO threads VALUES (?)", (str(project),))
        connection.commit()
        connection.close()
        codex_api.commit_api_delete(codex_api.prepare_api_delete(client))
        self.assertEqual(protected.read_text(), "actual source regardless of suffix")
        self.assertFalse(db.exists())

    def test_global_metadata_alias_paths_protect_embedded_source(self):
        client = self.create(new_instance=True)
        embedded = client.directory / "log/project"
        embedded.mkdir(parents=True)
        source = embedded / "codex-tui.log"
        source.write_text("source despite metadata-looking filename")
        alias = self.root / "alias"
        alias.symlink_to(embedded, target_is_directory=True)
        (client.directory / ".codex-global-state.json").write_text(json.dumps({"projects": {str(alias): {"name": "fixture"}}}))
        codex_api.commit_api_delete(codex_api.prepare_api_delete(client))
        self.assertTrue(source.exists())

    def test_sqlite_wal_cwd_protection_reads_copy_without_source_writes(self):
        client = self.create(new_instance=True)
        project = client.directory / "log/project"
        project.mkdir(parents=True)
        protected = project / "codex-tui.log"
        protected.write_text("keep")
        db = client.directory / "state_5.sqlite"
        connection = sqlite3.connect(db)
        self.addCleanup(connection.close)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE threads(cwd TEXT)")
        connection.execute("INSERT INTO threads VALUES (?)", (str(project),))
        connection.commit()
        before = {path: path.read_bytes() for path in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm"))}
        prepared = codex_api.prepare_api_delete(client)
        self.assertNotIn(protected, {row.path for row in prepared._snapshots})
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_workspaces_container_does_not_protect_unrelated_profile_metadata(self):
        client = self.create(new_instance=True)
        workspace = client.directory / "workspaces/project"
        workspace.mkdir(parents=True)
        source = workspace / "main.py"
        source.write_text("keep")
        session = self.session(client)
        prepared = codex_api.prepare_api_delete(client)
        paths = {row.path for row in prepared._snapshots}
        self.assertIn(client.directory / "config.toml", paths)
        self.assertIn(session, paths)
        codex_api.commit_api_delete(prepared)
        self.assertTrue(source.exists())

    def test_keep_history_preserves_sessions_index_db_and_desktop(self):
        client = self.create(new_instance=True)
        session = self.session(client)
        (client.directory / "history.jsonl").write_text("history")
        desktop = client.manifest.parent / "desktop/Preferences"
        desktop.write_text("{}")
        codex_api.commit_api_delete(codex_api.prepare_api_delete(client, keep_history=True))
        self.assertTrue(session.exists())
        self.assertTrue((client.directory / "history.jsonl").exists())
        self.assertTrue(desktop.exists())
        self.assertFalse(client.manifest.exists())

    def test_unknown_session_and_desktop_file_are_preserved(self):
        client = self.create(new_instance=True)
        folder = client.directory / "sessions"
        folder.mkdir()
        unknown = folder / "rollout-mine.jsonl"
        unknown.write_text('{"type":"something else"}\n')
        desktop = client.manifest.parent / "desktop"
        (desktop / "unknown.txt").write_text("mine")
        cache = desktop / "Cache/Cache_Data"
        cache.mkdir(parents=True)
        (cache / "0123456789abcdef_0").write_bytes(b"cache")
        (cache / "source.py").write_text("keep")
        result = codex_api.commit_api_delete(codex_api.prepare_api_delete(client))
        self.assertTrue(unknown.exists())
        self.assertTrue((desktop / "unknown.txt").exists())
        self.assertTrue((cache / "source.py").exists())
        self.assertFalse((cache / "0123456789abcdef_0").exists())
        self.assertGreater(result.retained_count, 0)

    def test_unrecognized_logs_and_unowned_quarantine_directory_remain(self):
        client = self.create(new_instance=True)
        folder = client.directory / "log"
        folder.mkdir()
        unknown = folder / "user-code.log"
        unknown.write_text("unknown")
        quarantine = self.apps / ".codex-api-removed"
        quarantine.mkdir(mode=0o700)
        (quarantine / "unknown.txt").write_text("user-owned")
        with self.assertRaises(ConfigError):
            codex_api.commit_api_delete(codex_api.prepare_api_delete(client))
        self.assertTrue(client.manifest.exists())
        self.assertTrue(unknown.exists())
        self.assertEqual((quarantine / "unknown.txt").read_text(), "user-owned")

    def test_symlinks_never_followed_and_unknown_link_preserved(self):
        client = self.create(new_instance=True)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "config.toml").write_text("external")
        (client.directory / "mystery").symlink_to(outside, target_is_directory=True)
        (client.directory / "auth.json").symlink_to(outside / "config.toml")
        codex_api.commit_api_delete(codex_api.prepare_api_delete(client))
        self.assertTrue((client.directory / "mystery").is_symlink())
        self.assertTrue((client.directory / "auth.json").is_symlink())
        self.assertEqual((outside / "config.toml").read_text(), "external")

    def test_running_pids_and_launch_lock_both_block(self):
        client = self.create(new_instance=True)
        value = json.loads(client.manifest.read_bytes())
        rows = [(77, 1, 'python --codex-api-launch ' + str(client.manifest), ""),
                (78, 77, "renderer", ""), (90, 1, 'Codex --user-data-dir=/unrelated', "")]
        with mock.patch.object(deletion, "_process_records", return_value=rows):
            prepared = codex_api.prepare_api_delete(client)
        self.assertEqual(prepared.running_pids, (77, 78))
        with self.assertRaisesRegex(ConfigError, "仍在运行"):
            codex_api.commit_api_delete(prepared)
        idle = codex_api.prepare_api_delete(client)
        with launch_lock(client.manifest.parent, "darwin"), self.assertRaisesRegex(ConfigError, "运行"):
            codex_api.commit_api_delete(idle)
        self.assertTrue(client.manifest.exists())

    def test_new_process_after_prepare_blocks_without_killing(self):
        client = self.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        command = 'Codex ' + json.dumps('--user-data-dir=' + str(client.manifest.parent / "desktop"))
        with mock.patch.object(deletion, "_process_records", return_value=[(70, 1, command, "")]), \
                self.assertRaisesRegex(ConfigError, "仍在运行"):
            codex_api.commit_api_delete(prepared)
        self.assertTrue(client.manifest.exists())

    def test_changed_identity_file_or_new_source_marker_refuses(self):
        for mode in ("manifest", "file", "source"):
            with self.subTest(mode=mode):
                client = self.create(new_instance=True)
                session = self.session(client)
                prepared = codex_api.prepare_api_delete(client)
                if mode == "manifest":
                    value = json.loads(client.manifest.read_bytes())
                    value["name"] += " changed"
                    client.manifest.write_text(json.dumps(value))
                elif mode == "file":
                    session.write_text("changed")
                else:
                    (session.parent / ".git").mkdir()
                with self.assertRaises(ConfigError):
                    codex_api.commit_api_delete(prepared)
                self.assertTrue(client.launcher.exists())

    def test_move_failure_rolls_back_all_moved_files(self):
        client = self.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        before = {row.path: os.readlink(row.path) if row.path.is_symlink() else row.path.read_bytes() for row in prepared._snapshots}
        original = deletion._move
        count = 0
        def fail_once(source, destination):
            nonlocal count
            count += 1
            if count == 3:
                raise OSError("synthetic failure containing sensitive text")
            original(source, destination)
        with mock.patch.object(deletion, "_move", side_effect=fail_once), self.assertRaisesRegex(ConfigError, "已撤回") as caught:
            codex_api.commit_api_delete(prepared)
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertEqual(before, {path: os.readlink(path) if path.is_symlink() else path.read_bytes() for path in before})

    def test_successful_rename_followed_by_exception_rolls_back_and_keeps_no_unrecorded_slot(self):
        client = self.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        before = {row.path: os.readlink(row.path) if row.path.is_symlink() else row.path.read_bytes() for row in prepared._snapshots}
        original = deletion._move
        calls = 0
        def interrupted(source, destination):
            nonlocal calls
            calls += 1
            original(source, destination)
            if calls in {1, 2}:  # exercise an interrupted move and rollback
                raise OSError("after rename")
        with mock.patch.object(deletion, "_move", side_effect=interrupted), self.assertRaisesRegex(ConfigError, "已撤回"):
            codex_api.commit_api_delete(prepared)
        self.assertEqual(before, {path: os.readlink(path) if path.is_symlink() else path.read_bytes() for path in before})
        self.assertFalse(list(prepared._quarantine_parent.glob(".codex-api-removed/*")))

    def test_declared_bundle_icon_owned_metadata_removed_unknown_bundle_stays(self):
        client = self.create(new_instance=True)
        info_path = client.launcher / "Contents/Info.plist"
        info = plistlib.loads(info_path.read_bytes())
        info["CFBundleIconFile"] = "AppIcon"
        info_path.write_bytes(plistlib.dumps(info))
        resources = client.launcher / "Contents/Resources"
        resources.mkdir()
        (resources / "AppIcon.icns").write_bytes(b"icns synthetic")
        (client.launcher / "Contents/PkgInfo").write_bytes(b"APPL????")
        codex_api.commit_api_delete(codex_api.prepare_api_delete(client))
        self.assertFalse(client.launcher.exists())
        other = self.create(new_instance=True)
        extra = other.launcher / "Contents/user-source.py"
        extra.write_text("mine")
        result = codex_api.commit_api_delete(codex_api.prepare_api_delete(other))
        self.assertTrue(extra.exists())
        self.assertGreater(result.retained_count, 0)

    def test_windows_quoted_commands_match_only_exact_selected_client(self):
        client = SimpleNamespace(manifest=Path(r"C:\Users\Name With Space\API1\client.json"), launcher=Path(r"C:\Users\Name With Space\Desktop\API1.vbs"))
        desktop = r"C:\Users\Name With Space\API1\desktop"
        value = {"platform": "win32", "user_data": desktop}
        rows = [(10, 1, '"C:\\Program Files\\Codex.exe" "--user-data-dir=' + desktop + '"', ""),
                (11, 10, "renderer", ""),
                (20, 1, 'python --codex-api-launch "' + str(client.manifest) + '"', ""),
                (30, 1, 'Codex --user-data-dir="' + desktop + '-other"', ""),
                (40, 1, 'Codex --user-data-dir="' + desktop.lower() + '"', "")]
        with mock.patch.object(deletion, "_process_records", return_value=rows):
            self.assertEqual(deletion._running_pids(client, value), (10, 11, 20, 40))

    def test_windows_quarantine_uses_user_acl_and_hidden_without_developer_mode(self):
        responses = [SimpleNamespace(returncode=0, stdout='"fixture-user","S-1-5-21-100"\n'),
                     SimpleNamespace(returncode=0, stdout=""), SimpleNamespace(returncode=0, stdout="")]
        with mock.patch.object(deletion.subprocess, "run", side_effect=responses) as run:
            deletion._restrict_quarantine(self.root, windows=True)
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(calls[0], ["whoami", "/user", "/fo", "csv", "/nh"])
        self.assertIn("/inheritance:r", calls[1])
        self.assertIn("*S-1-5-21-100:(OI)(CI)F", calls[1])
        self.assertEqual(calls[2], ["attrib", "+H", str(self.root)])
        with mock.patch.object(deletion.subprocess, "run", side_effect=OSError("sensitive account details")), \
                self.assertRaises(ConfigError) as caught:
            deletion._restrict_quarantine(self.root, windows=True)
        self.assertNotIn("sensitive", str(caught.exception))

    def test_cross_volume_scope_is_rejected_before_creating_quarantine(self):
        client = self.create(new_instance=True)
        target = client.directory / "auth.json"
        target.write_text("{}")
        original = deletion._snapshot
        def other_volume(path):
            row = original(path)
            if path == target:
                return replace(row, identity=(row.identity[0] + 1, *row.identity[1:]))
            return row
        with mock.patch.object(deletion, "_snapshot", side_effect=other_volume), self.assertRaisesRegex(ConfigError, "跨越磁盘"):
            codex_api.prepare_api_delete(client)
        self.assertFalse((self.apps / ".codex-api-removed").exists())
        self.assertTrue(target.exists())

    def test_new_unknown_files_during_commit_remain_at_original_path(self):
        client = self.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        unknown = client.directory / "concurrent-source.txt"
        original = deletion._move
        def concurrent(source, destination):
            unknown.write_text("concurrent")
            original(source, destination)
        with mock.patch.object(deletion, "_move", side_effect=concurrent):
            codex_api.commit_api_delete(prepared)
        self.assertEqual(unknown.read_text(), "concurrent")

    def test_new_project_marker_mid_transaction_rolls_back_before_source_move(self):
        client = self.create(new_instance=True)
        session = self.session(client)
        prepared = codex_api.prepare_api_delete(client)
        original = deletion._move
        calls = 0
        def new_project(source, destination):
            nonlocal calls
            calls += 1
            original(source, destination)
            if calls == 1:
                (session.parent / ".git").mkdir()
        with mock.patch.object(deletion, "_move", side_effect=new_project), self.assertRaises(ConfigError):
            codex_api.commit_api_delete(prepared)
        self.assertTrue(session.exists())
        self.assertTrue(client.manifest.exists())
        self.assertTrue((session.parent / ".git").exists())

    def test_rollback_does_not_overwrite_concurrent_original(self):
        client = self.create(new_instance=True)
        prepared = codex_api.prepare_api_delete(client)
        original = deletion._move
        count = 0
        first = None
        def concurrent(source, destination):
            nonlocal count, first
            count += 1
            if count == 1:
                first = source
                original(source, destination)
            elif count == 2:
                first.write_text("concurrent replacement")
                raise OSError("fail")
            else:
                original(source, destination)
        with mock.patch.object(deletion, "_move", side_effect=concurrent), self.assertRaisesRegex(ConfigError, "未覆盖"):
            codex_api.commit_api_delete(prepared)
        self.assertEqual(first.read_text(), "concurrent replacement")

    def test_official_app_missing_does_not_prevent_owned_delete(self):
        client = self.create(new_instance=True)
        (self.apps / "Codex.app/Contents/Info.plist").unlink()
        self.assertFalse(codex_api.refresh_api_client(client).available)
        codex_api.commit_api_delete(codex_api.prepare_api_delete(client))
        self.assertFalse(client.manifest.exists())

    def test_unknown_claim_and_parent_symlink_are_refused(self):
        client = self.create(new_instance=True)
        with self.assertRaises(ConfigError):
            codex_api.prepare_api_delete(replace(client, client_id="wrong"))
        with self.assertRaises(ConfigError):
            codex_api.prepare_api_delete(replace(client, managed=False))
        prepared = codex_api.prepare_api_delete(client)
        original = client.directory
        original.rename(original.with_name("renamed-profile"))
        original.symlink_to(original.with_name("renamed-profile"), target_is_directory=True)
        with self.assertRaises(ConfigError):
            codex_api.commit_api_delete(prepared)


if __name__ == "__main__":
    unittest.main()
