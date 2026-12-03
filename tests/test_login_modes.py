from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from cliproxy_config import config
from cliproxy_config.agents import apply_agent
from cliproxy_config.crypto import ConfigError, decode_document, encode_document
from test_config import connection, PASSWORD


class CodexLoginModeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name).resolve() / 'Codex 配置'
        self.payload = connection()
        self.original = (b'# keep comment\nmodel="official-model"\nmodel_reasoning_effort="low"\n'
                         b'cli_auth_credentials_store="keyring"\n'
                         b'[models.new_thread]\nmodel="official-new-thread"\nreasoning_effort="low"\n'
                         b'[mcp_servers.keep]\ncommand="keep"\n'
                         b'[plugins."keep@local"]\nenabled=true\n'
                         b'[model_providers.other]\nbase_url="https://fixture.invalid/v1"\n')
        config.atomic_write(self.directory / config.FILES[0], self.original)
        self.auth = self.directory / 'auth.json'
        config.atomic_write(self.auth, b'{"tokens":{"refresh_token":"fixture-oauth"}}')

    def tearDown(self):
        self.temp.cleanup()

    def document(self):
        return tomllib.loads((self.directory / config.FILES[0]).read_text(encoding='utf-8'))

    def import_proxy(self):
        apply_agent('codex', self.directory, self.payload, backup=False)

    def test_roundtrip_keeps_both_routes_and_never_accesses_oauth_credentials(self):
        auth = self.auth.read_bytes()
        self.import_proxy()
        proxy = self.document()
        key, catalog = [(self.directory / name).read_bytes() for name in config.FILES[1:]]
        reader = config.read_bytes
        def no_auth_read(path, *args, **kwargs):
            self.assertNotEqual(path.name, 'auth.json')
            return reader(path, *args, **kwargs)
        with mock.patch.object(config, 'read_bytes', side_effect=no_auth_read):
            config.switch_codex_login(self.directory, 'oauth', backup=False)
            official = self.document()
            self.assertEqual(official['model_provider'], 'openai')
            self.assertEqual(official['forced_login_method'], 'chatgpt')
            self.assertEqual(official['model'], 'official-model')
            self.assertEqual(official['models']['new_thread']['model'], 'official-new-thread')
            self.assertEqual(official['model_reasoning_effort'], 'low')
            self.assertNotIn('model_catalog_json', official)
            config.switch_codex_login(self.directory, 'cliproxyapi', backup=False)
        self.assertEqual(self.document(), proxy)
        for field in ('mcp_servers', 'plugins', 'model_providers', 'cli_auth_credentials_store'):
            self.assertEqual(official[field], proxy[field])
        self.assertIn('# keep comment', (self.directory / config.FILES[0]).read_text(encoding='utf-8'))
        self.assertEqual([key, catalog], [(self.directory / name).read_bytes() for name in config.FILES[1:]])
        self.assertEqual(self.auth.read_bytes(), auth)
        self.assertNotIn(self.payload['api_key'], (self.directory / config.LOGIN_STATE_FILE).read_text(encoding='utf-8'))

    def test_switch_from_legacy_import_uses_official_defaults_and_can_return(self):
        self.import_proxy()
        (self.directory / config.LOGIN_STATE_FILE).unlink()
        proxy = self.document()
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        official = self.document()
        for key in config.MODEL_SETTINGS | {'model', 'model_catalog_json'}:
            self.assertNotIn(key, official)
        self.assertNotIn('model', official['models']['new_thread'])
        self.assertNotIn('reasoning_effort', official['models']['new_thread'])
        config.switch_codex_login(self.directory, 'cliproxyapi', backup=False)
        self.assertEqual(self.document(), proxy)

    def test_switch_preserves_edits_to_each_mode_and_unrelated_settings(self):
        self.import_proxy()
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        document = config._login_document((self.directory / config.FILES[0]).read_bytes())
        document['model'] = 'updated-official'
        document['model_reasoning_effort'] = 'high'
        document['mcp_servers']['new'] = {'command': 'new'}
        config.atomic_write(self.directory / config.FILES[0], config.tomlkit.dumps(document).encode())
        config.switch_codex_login(self.directory, 'cliproxyapi', backup=False)
        self.assertEqual(self.document()['mcp_servers']['new']['command'], 'new')
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        self.assertEqual(self.document()['model'], 'updated-official')
        self.assertEqual(self.document()['model_reasoning_effort'], 'high')
        before = config._snapshot(self.directory)
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        self.assertEqual(config._snapshot(self.directory), before)

    def test_import_while_official_updates_proxy_without_losing_official_model(self):
        self.import_proxy()
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        self.payload['model'] = 'fixture-second'
        self.import_proxy()
        self.assertNotIn('forced_login_method', self.document())
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        self.assertEqual(self.document()['model'], 'official-model')
        config.switch_codex_login(self.directory, 'cliproxyapi', backup=False)
        self.assertEqual(self.document()['model'], 'fixture-second')

    def test_first_import_clears_official_login_requirement_and_remembers_official_model(self):
        document = config._login_document(self.original)
        document['forced_login_method'] = 'chatgpt'
        config.atomic_write(self.directory / config.FILES[0], config.tomlkit.dumps(document).encode())
        self.assertFalse((self.directory / config.LOGIN_STATE_FILE).exists())
        self.import_proxy()
        self.assertNotIn('forced_login_method', self.document())
        self.assertEqual(self.document()['model_provider'], config.PROVIDER)
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        self.assertEqual(self.document()['forced_login_method'], 'chatgpt')
        self.assertEqual(self.document()['model'], 'official-model')
        self.assertEqual(self.auth.read_bytes(), b'{"tokens":{"refresh_token":"fixture-oauth"}}')

    def test_switch_does_not_require_auth_file_or_change_the_credential_store(self):
        self.auth.unlink()
        self.import_proxy()
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        self.assertFalse(self.auth.exists())
        self.assertEqual(self.document()['cli_auth_credentials_store'], 'keyring')

    def test_profile_selection_cannot_override_mode_and_profile_table_is_retained(self):
        config.atomic_write(self.directory / config.FILES[0], self.original +
            b'[profiles.work]\nmodel_provider="other"\nmodel="other-model"\n')
        self.import_proxy()
        document = config._login_document((self.directory / config.FILES[0]).read_bytes())
        document['profile'] = 'work'
        config.atomic_write(self.directory / config.FILES[0], config.tomlkit.dumps(document).encode())
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        self.assertNotIn('profile', self.document())
        self.assertEqual(self.document()['profiles']['work']['model'], 'other-model')
        config.switch_codex_login(self.directory, 'cliproxyapi', backup=False)
        self.assertEqual(self.document()['model_provider'], config.PROVIDER)

    def test_missing_import_or_broken_configuration_never_writes(self):
        before = config._snapshot(self.directory)
        with self.assertRaisesRegex(ConfigError, '先一键导入'):
            config.switch_codex_login(self.directory, 'cliproxyapi')
        self.assertEqual(config._snapshot(self.directory), before)
        self.import_proxy()
        for name, content, mode in (
            (config.FILES[0], b'[broken', 'oauth'),
            (config.LOGIN_STATE_FILE, b'{broken', 'oauth'),
            (config.FILES[2], b'{"models":[]}', 'cliproxyapi'),
            (config.FILES[1], b'', 'cliproxyapi'),
        ):
            with self.subTest(name=name):
                original = (self.directory / name).read_bytes()
                config.atomic_write(self.directory / name, content)
                before = config._snapshot(self.directory)
                with self.assertRaises(ConfigError):
                    config.switch_codex_login(self.directory, mode)
                self.assertEqual(config._snapshot(self.directory), before)
                self.assertFalse((self.directory / 'cliproxy-config-backups').exists())
                config.atomic_write(self.directory / name, original)

    def test_switch_backup_is_restorable_and_excludes_oauth_credentials(self):
        self.import_proxy()
        before = config._snapshot(self.directory)
        backup = config.switch_codex_login(self.directory, 'oauth', PASSWORD)
        payload = decode_document(backup.read_bytes(), PASSWORD)
        self.assertEqual(set(payload['files']), set(config.CODEX_FILES))
        self.assertNotIn('auth.json', payload['files'])
        official = config._snapshot(self.directory)
        undo = config.restore_backup(self.directory, backup.read_bytes(), PASSWORD)
        self.assertEqual(config._snapshot(self.directory), before)
        config.restore_backup(self.directory, undo.read_bytes(), PASSWORD)
        self.assertEqual(config._snapshot(self.directory), official)
        if sys.platform != 'win32':
            self.assertEqual((self.directory / config.LOGIN_STATE_FILE).stat().st_mode & 0o777, 0o600)

    def test_legacy_three_file_backup_remains_restorable(self):
        self.import_proxy()
        states = config._snapshot(self.directory, config.FILES)
        payload = config._snapshot_payload(states)
        payload['directory'] = str(self.directory)
        config.switch_codex_login(self.directory, 'oauth', backup=False)
        config.restore_backup(self.directory, encode_document(payload))
        self.assertEqual(config._snapshot(self.directory, config.FILES), states)
        self.assertFalse((self.directory / config.LOGIN_STATE_FILE).exists())

    def test_write_failure_rolls_back_config_and_saved_modes(self):
        self.import_proxy()
        # The legacy case creates a new mode record after modifying config.toml.
        (self.directory / config.LOGIN_STATE_FILE).unlink()
        before = config._snapshot(self.directory)
        writer = config.atomic_write
        def fail_record(path, content, mode=0o600):
            if path.name == config.LOGIN_STATE_FILE:
                raise OSError('fixture failure')
            return writer(path, content, mode)
        with mock.patch.object(config, 'atomic_write', side_effect=fail_record):
            with self.assertRaisesRegex(ConfigError, '自动撤回'):
                config.switch_codex_login(self.directory, 'oauth', backup=False)
        self.assertEqual(config._snapshot(self.directory), before)

    def test_concurrent_change_during_backup_is_preserved(self):
        self.import_proxy()
        original_encrypt = config.encrypt
        def race(payload, password):
            result = original_encrypt(payload, password)
            config.atomic_write(self.directory / config.FILES[0], b'model="concurrent-edit"\n')
            return result
        with mock.patch.object(config, 'encrypt', side_effect=race):
            with self.assertRaisesRegex(ConfigError, '其他程序修改'):
                config.switch_codex_login(self.directory, 'oauth', PASSWORD)
        self.assertEqual(self.document()['model'], 'concurrent-edit')

    def test_backup_cannot_overwrite_native_credentials_or_mode_record(self):
        self.import_proxy()
        for name in ('auth.json', config.LOGIN_STATE_FILE):
            with self.subTest(name=name):
                before = config._snapshot(self.directory)
                with self.assertRaisesRegex(ConfigError, '不能覆盖'):
                    config.switch_codex_login(self.directory, 'oauth', backup_path=self.directory / name)
                self.assertEqual(config._snapshot(self.directory), before)


if __name__ == '__main__':
    unittest.main()
