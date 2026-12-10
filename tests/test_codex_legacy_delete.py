"""Legacy removal tests touch only temporary fixtures and fake launchd jobs."""
import json
import os
from pathlib import Path
import plistlib
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

from cliproxy_config import codex_api, codex_api_delete as engine, codex_legacy as legacy
from cliproxy_config import codex_legacy_delete as delete
from cliproxy_config.crypto import ConfigError
import test_codex_legacy as legacy_fixtures


@unittest.skipIf(os.name == "nt", "legacy launcher and service are macOS-only")
class LegacyDeleteTests(unittest.TestCase):
    def setUp(self):
        self.fixture = legacy_fixtures.LegacyTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.root, self.profile, self.support = self.fixture.root, self.fixture.profile, self.fixture.support
        self.client = codex_api.ClientStatus(self.profile, self.fixture.launcher, True, True,
                                             legacy=True, name="Fixture API", client_id="legacy:fixture")
        self.plist = self.root / "agents/local.codex.api.plist"
        self.plist.parent.mkdir()
        self.arguments = [str(Path(sys.executable).resolve()), str(self.support / "runtime.py")]
        self.plist.write_bytes(plistlib.dumps({"Label": legacy.SERVICE, "ProgramArguments": self.arguments}))
        self.loaded, self.calls = True, []
        self.patch = mock.patch.object(delete, "_service_plist_path", return_value=self.plist)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.process = mock.patch.object(delete, "_process_snapshot", return_value={os.getpid(): (0, "fixture-independent-helper")})
        self.process.start()
        self.addCleanup(self.process.stop)
        self.service = mock.patch.object(delete, "_launchctl", side_effect=self.launchctl)
        self.service.start()
        self.addCleanup(self.service.stop)
        self.shared = self.root / "original-shared"
        self.shared.mkdir()
        (self.shared / "SKILL.md").write_text("fixture shared skill")
        (self.profile / "skills").symlink_to(self.shared, target_is_directory=True)
        self.source = self.profile / "workspaces/fixture-project"
        self.source.mkdir(parents=True)
        (self.source / ".git").mkdir()
        (self.source / "source.py").write_text("fixture project source")
        sessions = self.profile / "sessions"
        sessions.mkdir()
        self.rollout = sessions / "rollout-fixture.jsonl"
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(self.source)}}) + "\n")
        (self.profile / "session_index.jsonl").write_text("fixture project list metadata")
        (self.profile / "unknown.txt").write_text("keep unknown data")
        (self.support / "desktop/Preferences").write_text("fixture desktop preferences")
        self.manager = self.support / "manager-project"
        self.manager.mkdir()
        (self.manager / "pyproject.toml").write_text("fixture manager source")
        (self.support / "config.json").write_text(json.dumps({"source_root": str(self.manager)}))

    def launchctl(self, *args):
        self.calls.append(args)
        if args[0] == "print":
            if not self.loaded:
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"Could not find service")
            body = ("path = " + str(self.plist) + "\nprogram = " + self.arguments[0] + "\narguments = {\n"
                    + "\n".join(self.arguments) + "\n}\nstate = running\npid = 4242\n")
            return SimpleNamespace(returncode=0, stdout=body.encode(), stderr=b"")
        if args[0] == "bootout":
            self.loaded = False
        elif args[0] == "bootstrap":
            self.loaded = True
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    def tree(self):
        result = {}
        for path in self.root.rglob("*"):
            if path.is_symlink():
                result[path] = ("link", os.readlink(path))
            elif path.is_file():
                result[path] = path.read_bytes()
        return result

    def official(self):
        app = self.root / "Official.app"
        (app / "Contents/MacOS").mkdir(parents=True)
        (app / "Contents/Resources/codex-cli/bin").mkdir(parents=True)
        (app / "Contents/MacOS/Codex").write_text("fixture executable; never started")
        (app / "Contents/Resources/codex-cli/bin/codex").write_text("fixture cli; never started")
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.openai.codex", "CFBundleExecutable": "Codex"}))
        return app / "Contents/MacOS/Codex"

    def test_prepare_is_read_only_and_excludes_sources_unknown_data_and_shared_targets(self):
        before = self.tree()
        spec = delete.prepare_delete(self.client)
        self.assertEqual(before, self.tree())
        self.assertFalse(spec.needs_quit)
        self.assertIn(self.plist, spec.artifacts)
        self.assertIn(self.rollout, spec.artifacts)
        self.assertIn(self.profile / "skills", spec.artifacts)
        self.assertIn(self.source, spec.source_paths)
        self.assertIn(self.manager, spec.source_paths)
        self.assertNotIn(self.profile / "unknown.txt", spec.artifacts)
        self.assertFalse(any(self.source == path or self.source in path.parents for path in spec.artifacts))
        self.assertFalse(any(self.shared == path or self.shared in path.parents for path in spec.artifacts))
        self.assertNotIn(self.profile, spec.artifacts)
        self.assertNotIn(self.support, spec.artifacts)
        self.assertTrue(all(call[0] == "print" for call in self.calls))

    def test_keep_history_retains_chat_indices_and_desktop_userdata(self):
        spec = delete.prepare_delete(self.client, keep_history=True)
        self.assertNotIn(self.rollout, spec.artifacts)
        self.assertNotIn(self.profile / "session_index.jsonl", spec.artifacts)
        self.assertNotIn(self.support / "desktop/Preferences", spec.artifacts)

    def test_verified_legacy_state_and_service_logs_are_not_also_preserved(self):
        known = [self.profile / name for name in (legacy.OVERLAY, legacy.STATE, ".cliproxyapi-import.lock")]
        for path in known:
            path.write_text("fixture legacy state")
        log = self.support / "fixture-service.log"
        log.write_text("fixture service log")
        value = plistlib.loads(self.plist.read_bytes())
        value["StandardOutPath"] = str(log)
        self.plist.write_bytes(plistlib.dumps(value))
        before = self.tree()
        spec = delete.prepare_delete(self.client)
        self.assertTrue(set(known + [log]) <= set(spec.artifacts))
        self.assertFalse(set(spec.artifacts) & set(spec.preserve_paths))
        self.assertIn(self.profile / "unknown.txt", spec.preserve_paths)
        self.assertFalse(any(path == self.source or self.source in path.parents for path in spec.artifacts))
        self.assertEqual(before, self.tree())

    def test_external_historic_cwd_does_not_protect_the_whole_client(self):
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(Path('/'))}}) + "\n")
        spec = delete.prepare_delete(self.client)
        self.assertIn(self.profile / "config.toml", spec.artifacts)
        self.assertIn(self.rollout, spec.artifacts)

    def test_missing_unloaded_service_needs_no_control_and_can_be_removed(self):
        self.plist.unlink()
        self.loaded = False
        spec = delete.prepare_delete(self.client)
        self.assertIsNone(spec._service)
        self.assertFalse(spec.needs_quit)
        with delete.service_pause(spec):
            delete.verify(spec)
        self.assertFalse(any(call[0] != "print" for call in self.calls))

    def test_official_api_userdata_and_parent_chain_identify_self_hosting_only(self):
        executable = self.official()
        rows = {100: (1, str(executable)), 200: (1, str(executable) + " --user-data-dir=" + str(self.support / "desktop")),
                201: (200, "fixture-api-worker"), 300: (1, str(executable) + " --user-data-dir=" + str(self.root / "other-desktop"))}
        with mock.patch.object(delete, "_process_snapshot", return_value=rows), mock.patch.object(delete.os, "getpid", return_value=201):
            status = delete.target_processes(self.client)
        self.assertEqual(status.pids, (200, 201))
        self.assertTrue(status.self_hosting)
        self.assertFalse(status.unknown)

    def test_running_or_self_hosting_process_blocks_service_control(self):
        spec = delete.prepare_delete(self.client)
        for status in (delete.ProcessStatus((123,)), delete.ProcessStatus(self_hosting=True), delete.ProcessStatus(unknown=True)):
            with self.subTest(status=status):
                with mock.patch.object(delete, "target_processes", return_value=status):
                    with self.assertRaises(ConfigError):
                        with delete.service_pause(spec):
                            self.fail("a running client cannot enter deletion")
        self.assertFalse(any(call[0] != "print" for call in self.calls))

    def test_active_and_unreadable_session_events_block_deletion(self):
        spec = delete.prepare_delete(self.client)
        with self.rollout.open("a") as stream:
            stream.write(json.dumps({"payload": {"type": "task_started"}}) + "\n")
        self.assertFalse(delete.sessions_idle(spec))
        with self.assertRaises(ConfigError):
            with delete.service_pause(spec):
                self.fail("active session")
        with self.rollout.open("a") as stream:
            stream.write(json.dumps({"payload": {"type": "task_complete"}}) + "\n")
        self.assertTrue(delete.sessions_idle(spec))
        self.rollout.write_text("unreadable fixture event")
        self.assertFalse(delete.sessions_idle(spec))

    def test_service_pause_unloads_only_exact_job_and_verify_allows_paused_job(self):
        spec = delete.prepare_delete(self.client)
        with delete.service_pause(spec):
            self.assertFalse(self.loaded)
            delete.verify(spec)
        self.assertFalse(self.loaded)
        controls = [call for call in self.calls if call[0] != "print"]
        self.assertEqual(controls, [("bootout", spec._service.target)])

    def test_service_pause_restores_exact_job_on_transaction_failure(self):
        spec = delete.prepare_delete(self.client)
        with self.assertRaisesRegex(RuntimeError, "fixture transaction failure"):
            with delete.service_pause(spec):
                raise RuntimeError("fixture transaction failure")
        self.assertTrue(self.loaded)
        controls = [call for call in self.calls if call[0] != "print"]
        self.assertEqual([call[0] for call in controls], ["bootout", "bootstrap", "kickstart"])
        self.assertEqual(controls[-1][1], spec._service.target)

    def test_forged_service_arguments_or_changed_backend_are_refused(self):
        before = self.tree()
        value = plistlib.loads(self.plist.read_bytes())
        value["ProgramArguments"] = [self.arguments[0], str(self.root / "unrelated-manager.py")]
        self.plist.write_bytes(plistlib.dumps(value))
        with self.assertRaises(ConfigError):
            delete.prepare_delete(self.client)
        self.assertFalse(any(call[0] != "print" for call in self.calls))
        self.plist.write_bytes(before[self.plist])
        spec = delete.prepare_delete(self.client)
        with (self.support / "runtime.py").open("ab") as stream:
            stream.write(b"# concurrent fixture change\n")
        with self.assertRaises(ConfigError):
            delete.verify(spec)

    def test_service_symlink_and_unavailable_process_inventory_are_refused(self):
        saved = self.root / "saved-service.plist"
        self.plist.rename(saved)
        self.plist.symlink_to(saved)
        with self.assertRaises(ConfigError):
            delete.prepare_delete(self.client)
        self.plist.unlink()
        saved.rename(self.plist)
        with mock.patch.object(delete, "_process_snapshot", side_effect=OSError("fixture unavailable")):
            spec = delete.prepare_delete(self.client)
            self.assertTrue(spec.needs_quit)
            with self.assertRaises(ConfigError):
                with delete.service_pause(spec):
                    self.fail("unknown process ownership")
        self.assertFalse(any(call[0] != "print" for call in self.calls))

    def test_loaded_job_must_match_registered_plist_and_exact_arguments(self):
        real = self.launchctl
        def other(*args):
            result = real(*args)
            if args[0] == "print" and not result.returncode:
                result.stdout = result.stdout.replace(self.arguments[1].encode(), b"unrelated-manager")
            return result
        with mock.patch.object(delete, "_launchctl", side_effect=other):
            spec = delete.prepare_delete(self.client)
            self.assertTrue(spec.needs_quit)
            with self.assertRaises(ConfigError):
                with delete.service_pause(spec):
                    self.fail("foreign job")
        self.assertFalse(any(call[0] != "print" for call in self.calls))

    def test_restore_drift_after_bootstrap_never_kickstarts_a_foreign_job(self):
        spec = delete.prepare_delete(self.client)
        original = self.launchctl
        drifted = False
        def drift(*args):
            nonlocal drifted
            result = original(*args)
            if args[0] == "bootstrap":
                drifted = True
            if args[0] == "print" and drifted:
                result.stdout = result.stdout.replace(b"program = ", b"program = foreign-")
            return result
        with mock.patch.object(delete, "_launchctl", side_effect=drift), self.assertRaises(ConfigError):
            with delete.service_pause(spec):
                raise RuntimeError("fixture transaction failure")
        self.assertEqual([call[0] for call in self.calls if call[0] != "print"], ["bootout", "bootstrap"])

    def test_definition_mode_change_after_prepare_is_refused_without_service_control(self):
        spec = delete.prepare_delete(self.client)
        self.plist.chmod(0o600 if self.plist.stat().st_mode & 0o777 != 0o600 else 0o640)
        with self.assertRaises(ConfigError):
            with delete.service_pause(spec):
                self.fail("changed definition entered the lease")
        self.assertFalse(any(call[0] != "print" for call in self.calls))

    def test_engine_moves_only_owned_fixture_files_and_preserves_sources_and_shared_data(self):
        prepared = engine.prepare_api_delete(self.client)
        self.assertFalse(prepared.needs_quit)
        result = engine.commit_api_delete(prepared)
        self.assertGreater(result.moved_count, 0)
        self.assertFalse(self.loaded)
        self.assertFalse(self.rollout.exists())
        self.assertFalse(self.plist.exists())
        self.assertTrue(self.plist.parent.is_dir())
        self.assertEqual((self.source / "source.py").read_text(), "fixture project source")
        self.assertEqual((self.shared / "SKILL.md").read_text(), "fixture shared skill")
        self.assertEqual((self.profile / "unknown.txt").read_text(), "keep unknown data")
        self.assertTrue((self.manager / "pyproject.toml").exists())

    def test_unknown_project_inside_launcher_bundle_is_preserved(self):
        project = self.client.launcher / "Contents/Resources/local-project"
        (project / ".git").mkdir(parents=True)
        (project / "source.py").write_text("fixture user source")
        prepared = engine.prepare_api_delete(self.client)
        engine.commit_api_delete(prepared)
        self.assertEqual((project / "source.py").read_text(), "fixture user source")

    def test_engine_rolls_files_back_before_restoring_the_service(self):
        prepared = engine.prepare_api_delete(self.client)
        before = self.tree()
        real = engine._move
        failed = False
        def fail(source, destination):
            nonlocal failed
            if source == self.profile / "config.toml" and not failed:
                failed = True
                raise OSError("fixture rename failure")
            return real(source, destination)
        with mock.patch.object(engine, "_move", side_effect=fail):
            with self.assertRaises(ConfigError):
                engine.commit_api_delete(prepared)
        self.assertTrue(failed)
        self.assertEqual(before, self.tree())
        self.assertTrue(self.loaded)


if __name__ == "__main__":
    unittest.main()
