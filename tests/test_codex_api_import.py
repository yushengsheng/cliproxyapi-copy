"""A managed API profile retains one imported source; ordinary Codex keeps both."""
import base64
import json
import os
from pathlib import Path, PureWindowsPath
import stat
import tempfile
import unittest
from unittest import mock

import tomlkit

from cliproxy_config import agents, codex_api_import as api, config
from cliproxy_config.crypto import ConfigError, decode_document, is_encrypted
from cliproxy_config.gateway import make_connection
from model_fixtures import model_row


PASSWORD = "fixture-backup-password"


class ManagedAPIImportTests(unittest.TestCase):
    def test_validation_rejects_catalog_or_credentials_of_another_profile(self):
        api.commit_import(api.prepare_import(self.directory,self.payload()),backup=False)
        path = self.directory/'config.toml'
        baseline = path.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
        for target in ('catalog','auth'):
            with self.subTest(target=target):
                document = tomlkit.parse(baseline.decode())
                if target == 'catalog':
                    document['model_catalog_json'] = str(self.homes[2]/config.FILES[2])
                else:
                    document['model_providers'][config.PROVIDER]['auth'] = config.credential_auth(self.homes[2])
                # tomlkit preserves CRLF. Text-mode Windows writes would turn
                # those separators into CRCRLF before ownership was checked.
                path.write_bytes(tomlkit.dumps(document).encode('utf-8'))
                with self.assertRaisesRegex(ConfigError,'指向有误'):
                    api.validate(self.directory)
                self.assert_isolated()
        path.write_bytes(baseline)
        api.validate(self.directory)

    def test_windows_paths_and_encoded_auth_keep_ownership_checks_for_lf_and_crlf(self):
        directory = PureWindowsPath("C:/Users/Fixture Space ' 名称/Codex API1/profile")
        other = directory.parent.parent / 'Codex API2/profile'
        with mock.patch.object(config.sys, 'platform', 'win32'), \
                mock.patch.dict(config.os.environ, {'SystemRoot': 'C:\\Windows'}):
            for source in ('cliproxyapi', 'magpie'):
                states = api._render({}, self.payload(source), directory)
                files = config.codex_files(source)
                provider = config.MAGPIE_PROVIDER if source == 'magpie' else config.PROVIDER
                for newline in ('\n', '\r\n'):
                    with self.subTest(source=source, newline=repr(newline)):
                        raw = states['config.toml']['data'].decode('utf-8').replace('\r\n', '\n').replace('\n', newline).encode('utf-8')
                        current = dict(states, **{'config.toml': {'data': raw, 'mode': 0o600}})
                        document = tomlkit.parse(raw.decode('utf-8'))
                        self.assertEqual(document['model_catalog_json'], str(directory / files[2]))
                        auth = document['model_providers'][provider]['auth']
                        self.assertTrue(auth['command'].endswith('\\powershell.exe'))
                        self.assertEqual(list(auth['args'][:4]), ['-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand'])
                        script = base64.b64decode(auth['args'][4]).decode('utf-16le')
                        self.assertIn(str(directory / files[1]).replace("'", "''"), script)
                        self.assertEqual(api._payload_from_states(current, directory, strict=True)['source'], source)
                        for target in ('catalog', 'auth'):
                            with self.subTest(target=target):
                                changed = tomlkit.parse(raw.decode('utf-8'))
                                if target == 'catalog':
                                    changed['model_catalog_json'] = str(other / files[2])
                                else:
                                    changed['model_providers'][provider]['auth'] = config.credential_auth(other, source=source)
                                foreign = dict(current, **{'config.toml': {
                                    'data': tomlkit.dumps(changed).encode('utf-8'), 'mode': 0o600}})
                                with self.assertRaisesRegex(ConfigError, '指向有误'):
                                    api._payload_from_states(foreign, directory, strict=True)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.homes = [self.root / name for name in ("original", "api-1", "api-2", "api-3")]
        for number, home in enumerate(self.homes):
            home.mkdir()
            (home / "config.toml").write_text('''approval_policy="on-request"
model="seed-model"
model_provider="openai"
[models.new_thread]
model="seed-model"
reasoning_effort="high"
show_picker=true
[projects.fixture-project]
trust_level="trusted"
''')
            for name in ("auth.json", "session_index.jsonl", "state.sqlite"):
                (home / name).write_text("fixture private " + str(number) + " " + name)
            for name in ("sessions", "projects", "desktop"):
                (home / name).mkdir()
                (home / name / "marker").write_text("fixture private " + str(number) + " " + name)
        self.directory = self.homes[1]
        self.others_before = {home: self.tree(home) for home in self.homes if home != self.directory}
        self.private_before = self.private()

    @staticmethod
    def tree(directory):
        return {str(path.relative_to(directory)): (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
                for path in directory.rglob("*") if path.is_file()}

    def private(self):
        return {name: (self.directory / name).read_bytes() for name in
                ("auth.json", "session_index.jsonl", "state.sqlite", "sessions/marker", "projects/marker", "desktop/marker")}

    def assert_isolated(self):
        self.assertEqual(self.private_before, self.private())
        self.assertEqual(self.others_before, {home: self.tree(home) for home in self.homes if home != self.directory})
        self.assertEqual(self.read()["projects"]["fixture-project"]["trust_level"], "trusted")

    def payload(self, source="cliproxyapi", names=None, *, key=None):
        names = names or (source + "-one", source + "-two")
        return make_connection("https://fixture.invalid/" + source + "/v1", key or "fixture-secret-" + source,
                               [model_row(name) for name in names], names[0], source=source)

    def read(self):
        return tomlkit.parse((self.directory / "config.toml").read_text())

    def apply(self, source="cliproxyapi", names=None, **kwargs):
        return api.commit_import(api.prepare_import(self.directory, self.payload(source, names)), **kwargs)

    def assert_active(self, source, names, *, key=None):
        own = config.codex_files(source)
        other = config.codex_files("magpie" if source == "cliproxyapi" else "cliproxyapi")
        provider = config.MAGPIE_PROVIDER if source == "magpie" else config.PROVIDER
        document = self.read()
        self.assertEqual(document["model_provider"], provider)
        self.assertEqual(document["model"], names[0])
        self.assertEqual(document["models"]["new_thread"]["model"], names[0])
        self.assertEqual(document["model_catalog_json"], str(self.directory / own[2]))
        self.assertEqual(set(document["model_providers"]), {provider})
        self.assertEqual((self.directory / own[1]).read_text(), key or "fixture-secret-" + source)
        self.assertEqual([row["slug"] for row in json.loads((self.directory / own[2]).read_bytes())["models"]], list(names))
        self.assertFalse((self.directory / other[1]).exists())
        self.assertFalse((self.directory / other[2]).exists())
        self.assertFalse((self.directory / config.LOGIN_STATE_FILE).exists())
        self.assertEqual(api.validate(self.directory)["model"], names[0])
        self.assert_isolated()

    def test_cli_magpie_cli_and_reverse_keep_only_the_last_source(self):
        for sources in (("cliproxyapi", "magpie", "cliproxyapi"), ("magpie", "cliproxyapi", "magpie")):
            with self.subTest(sources=sources):
                previous = ()
                for index, source in enumerate(sources):
                    names = (source + "-round-" + str(index),)
                    self.apply(source, names, backup=False)
                    self.assert_active(source, names)
                    rendered = (self.directory / "config.toml").read_text()
                    catalog = (self.directory / config.codex_files(source)[2]).read_text()
                    for old in previous:
                        self.assertNotIn(old, rendered)
                        self.assertNotIn(old, catalog)
                    previous += names

    def test_same_source_update_removes_previous_models_key_and_login_state(self):
        self.apply("magpie", ("magpie-old", "magpie-removed"), backup=False)
        (self.directory / config.LOGIN_STATE_FILE).write_text('{"version":1,"old":"fixture-stale"}')
        payload = self.payload("magpie", ("magpie-latest",), key="fixture-latest-key")
        api.commit_import(api.prepare_import(self.directory, payload), backup=False)
        self.assert_active("magpie", ("magpie-latest",), key="fixture-latest-key")

    def test_preview_hides_old_and_new_keys_and_never_writes(self):
        self.apply(backup=False)
        before = self.tree(self.root)
        payload = self.payload("magpie")
        with mock.patch.object(api, "_commit", side_effect=AssertionError("preview must not commit")):
            text = api.preview(self.directory, payload)
        self.assertIn("仅预览", text)
        self.assertNotIn("fixture-secret-cliproxyapi", text)
        self.assertNotIn(payload["api_key"], text)
        self.assertEqual(before, self.tree(self.root))

    def test_skip_all_reads_no_target_and_writes_nothing(self):
        self.apply(backup=False)
        before = self.tree(self.root)
        payload = make_connection("https://fixture.invalid/v1", "fixture-skipped-key",
                                  [model_row("text-embedding-fixture")], "text-embedding-fixture")
        with mock.patch.object(api, "_snapshot", side_effect=AssertionError("skip all must not read a target")):
            prepared = api.prepare_import(self.directory, payload)
            self.assertIsNone(prepared.plan.payload)
            self.assertIn("没有可导入", api.preview(self.directory, payload))
            with self.assertRaisesRegex(ConfigError, "没有可导入"):
                api.commit_import(prepared)
        self.assertEqual(before, self.tree(self.root))

    def test_backup_contains_complete_both_source_union_and_restore_keeps_only_saved_active(self):
        for source in ("cliproxyapi", "magpie"):
            prepared = agents.prepare_agent_import("codex", self.directory, self.payload(source))
            agents.commit_agent_import(prepared, backup=False)
        before = config._snapshot(self.directory, api.FILES)
        self.assertTrue(all(before[name] is not None for name in api.FILES))
        backup = self.apply("cliproxyapi", ("cli-replacement",))
        document = decode_document(backup.read_bytes())
        self.assertEqual(set(document["files"]), set(api.FILES))
        document.pop("directory")
        document.pop("agent")
        document.pop("source", None)
        self.assertEqual(config._backup_states(document, api.FILES), before)
        current = self.read()
        current["approval_policy"] = "never"
        current["features"] = {"fixture-current-feature": True}
        current["models"]["new_thread"]["show_picker"] = False
        (self.directory / "config.toml").write_text(tomlkit.dumps(current))
        restore = api.prepare_restore(self.directory, backup.read_bytes())
        api.commit_restore(restore)
        self.assert_active("magpie", ("magpie-one", "magpie-two"))
        current = self.read()
        self.assertEqual(current["approval_policy"], "never")
        self.assertTrue(current["features"]["fixture-current-feature"])
        self.assertFalse(current["models"]["new_thread"]["show_picker"])

    def test_prepare_restore_is_read_only_and_rejects_other_profile(self):
        self.apply(backup=False)
        backup = self.apply("magpie")
        before = self.tree(self.root)
        prepared = api.prepare_restore(self.directory, backup.read_bytes())
        self.assertEqual(prepared.directory, self.directory)
        for home in self.homes:
            if home != self.directory:
                with self.assertRaisesRegex(ConfigError, "不属于"):
                    api.prepare_restore(home, backup.read_bytes())
        self.assertEqual(before, self.tree(self.root))

    def test_encrypted_restore_preserves_current_common_settings_and_encrypts_undo(self):
        self.apply(backup=False)
        backup = self.apply("magpie", password=PASSWORD)
        self.assertTrue(is_encrypted(backup.read_bytes()))
        before = self.tree(self.root)
        with self.assertRaises(ConfigError):
            api.prepare_restore(self.directory, backup.read_bytes(), "fixture-wrong-password")
        self.assertEqual(before, self.tree(self.root))
        document = self.read()
        document["approval_policy"] = "untrusted"
        (self.directory / "config.toml").write_text(tomlkit.dumps(document))
        prepared = api.prepare_restore(self.directory, backup.read_bytes(), PASSWORD)
        undo = api.commit_restore(prepared, PASSWORD)
        self.assertTrue(is_encrypted(undo.read_bytes()))
        self.assert_active("cliproxyapi", ("cliproxyapi-one", "cliproxyapi-two"))
        self.assertEqual(self.read()["approval_policy"], "untrusted")

    def test_restoring_before_first_import_removes_owned_routes_and_keeps_current_settings(self):
        backup = self.apply()
        current = self.read()
        current["approval_policy"] = "never"
        (self.directory / "config.toml").write_text(tomlkit.dumps(current))
        api.commit_restore(api.prepare_restore(self.directory, backup.read_bytes()))
        current = self.read()
        self.assertNotIn("model", current)
        self.assertNotIn("model_provider", current)
        self.assertEqual(current["approval_policy"], "never")
        for name in api.FILES:
            if name != "config.toml":
                self.assertFalse((self.directory / name).exists())
        self.assert_isolated()

    def test_new_source_write_failure_after_old_key_deletion_restores_bytes_and_modes(self):
        self.apply(backup=False)
        if os.name != "nt":
            for number, name in enumerate(api.FILES):
                path = self.directory / name
                if path.exists():
                    path.chmod(0o640 if number % 2 else 0o600)
        before = config._snapshot(self.directory, api.FILES)
        original = config.atomic_write
        failed = False
        def fail(path, content, mode=0o600):
            nonlocal failed
            if path == self.directory / config.MAGPIE_FILES[1] and not failed:
                self.assertFalse((self.directory / config.FILES[1]).exists())
                failed = True
                raise OSError("fixture new-source write failure")
            return original(path, content, mode)
        with mock.patch.object(config, "atomic_write", side_effect=fail):
            with self.assertRaisesRegex(ConfigError, "已自动撤回"):
                self.apply("magpie", backup=False)
        self.assertTrue(failed)
        self.assertEqual(config._snapshot(self.directory, api.FILES), before)
        self.assert_isolated()

    def test_inactive_key_concurrent_edit_is_in_union_cas_and_preserved(self):
        self.apply(backup=False)
        inactive = self.directory / config.MAGPIE_FILES[1]
        inactive.write_text("fixture-inactive-before")
        prepared = api.prepare_import(self.directory, self.payload("cliproxyapi", ("cli-update",)))
        inactive.write_text("fixture-user-concurrent-edit")
        before = self.tree(self.root)
        with self.assertRaises(ConfigError):
            api.commit_import(prepared, backup=False)
        self.assertEqual(before, self.tree(self.root))
        self.assert_isolated()

    def test_backup_cannot_overwrite_inactive_source_key_or_auth(self):
        self.apply(backup=False)
        before = self.tree(self.root)
        for name in (config.MAGPIE_FILES[1], config.MAGPIE_FILES[2], "auth.json"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ConfigError, "备份不能覆盖"):
                    self.apply("magpie", backup_path=self.directory / name)
        self.assertEqual(before, self.tree(self.root))

    def test_switch_cannot_revive_deleted_source_and_same_source_is_noop(self):
        self.apply(backup=False)
        self.apply("magpie", backup=False)
        before = self.tree(self.root)
        self.assertIsNone(api.switch_login(self.directory, "magpie"))
        for mode in ("cliproxyapi", "oauth"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ConfigError, "最近导入"):
                api.switch_login(self.directory, mode)
        self.assertEqual(before, self.tree(self.root))

    def test_ordinary_codex_import_still_retains_both_sources(self):
        ordinary = self.root / "ordinary-codex"
        for source in ("cliproxyapi", "magpie", "cliproxyapi"):
            prepared = agents.prepare_agent_import("codex", ordinary, self.payload(source))
            agents.commit_agent_import(prepared, backup=False)
        document = tomlkit.parse((ordinary / "config.toml").read_text())
        self.assertEqual(document["model_provider"], config.PROVIDER)
        self.assertIn(config.PROVIDER, document["model_providers"])
        self.assertIn(config.MAGPIE_PROVIDER, document["model_providers"])
        for source in ("cliproxyapi", "magpie"):
            for name in config.codex_files(source)[1:]:
                self.assertTrue((ordinary / name).is_file())
        self.assert_isolated()


if __name__ == "__main__":
    unittest.main()
