from copy import deepcopy
import json
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest import mock

from cliproxy_config import config
from cliproxy_config.agents import (AGENTS, PI_PROVIDER, agent_files, apply_agent,
                                    restore_agent)
from cliproxy_config.crypto import ConfigError, decode_document, encode_document
from cliproxy_config.gateway import make_connection
from cliproxy_config.model_selection import ModelSelection
from model_fixtures import model_row


def connection(source="cliproxyapi"):
    return make_connection("http://127.0.0.1:3425/v1" if source == "magpie" else "https://fixture.invalid/v1",
                           "fixture-" + source, [model_row("claude-fixture")], "claude-fixture", source=source)


class SourceConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()

    def tearDown(self):
        self.temp.cleanup()

    def test_loopback_http_requires_magpie_and_survives_portable_roundtrip(self):
        payload = connection("magpie")
        self.assertEqual(decode_document(encode_document(payload)), payload)
        self.assertNotIn("source", connection())
        for address in ("http://127.0.0.1:3425/v1", "http://localhost:3425/v1", "http://[::1]:3425/v1"):
            local = dict(payload, base_url=address)
            config.validate_connection(local)
            local.pop("source")
            with self.assertRaises(ConfigError):
                config.validate_connection(local)
        for address in ("http://192.0.2.1:3425/v1", "http://localhost.invalid/v1",
                        "http://user:password@localhost/v1", "http://localhost/v1?key=fixture",
                        "http://localhost/v1#fragment"):
            with self.subTest(address=address), self.assertRaises(ConfigError):
                config.validate_connection(dict(payload, base_url=address))
        with self.assertRaises(ConfigError):
            config.validate_connection(dict(payload, source="unknown"))

    def test_codex_sources_retain_separate_credentials_switching_and_restore(self):
        directory = self.root / "codex"
        config.atomic_write(directory / "auth.json", b'{"oauth":"fixture-original"}')
        apply_agent("codex", directory, connection(), backup=False)
        cli_key = (directory / config.FILES[1]).read_bytes()
        backup = apply_agent("codex", directory, connection("magpie"))
        self.assertEqual((directory / config.FILES[1]).read_bytes(), cli_key)
        self.assertEqual((directory / config.MAGPIE_FILES[1]).read_bytes(), b"fixture-magpie")
        self.assertEqual((directory / "auth.json").read_bytes(), b'{"oauth":"fixture-original"}')
        document = tomllib.loads((directory / "config.toml").read_text())
        self.assertEqual(document["model_provider"], config.MAGPIE_PROVIDER)
        self.assertIn(config.PROVIDER, document["model_providers"])
        self.assertEqual(document["model_providers"][config.MAGPIE_PROVIDER]["name"], "Magpie")
        for mode, provider in (("cliproxyapi", config.PROVIDER), ("magpie", config.MAGPIE_PROVIDER),
                               ("oauth", "openai"), ("magpie", config.MAGPIE_PROVIDER)):
            config.switch_codex_login(directory, mode, backup=False)
            self.assertEqual(tomllib.loads((directory / "config.toml").read_text())["model_provider"], provider)
        undo = restore_agent("codex", directory, backup.read_bytes())
        self.assertFalse((directory / config.MAGPIE_FILES[1]).exists())
        self.assertEqual((directory / config.FILES[1]).read_bytes(), cli_key)
        restore_agent("codex", directory, undo.read_bytes())
        self.assertEqual((directory / config.MAGPIE_FILES[1]).read_bytes(), b"fixture-magpie")

    def test_magpie_write_failure_rolls_back_without_touching_cli_source(self):
        directory = self.root / "rollback"
        apply_agent("codex", directory, connection(), backup=False)
        before = config._snapshot(directory)
        original = config.atomic_write
        failed = False

        def fail_catalog(path, content, mode=0o600):
            nonlocal failed
            if path.name == config.MAGPIE_FILES[2] and not failed:
                failed = True
                raise OSError("fixture write failure")
            return original(path, content, mode)

        with mock.patch.object(config, "atomic_write", side_effect=fail_catalog):
            with self.assertRaises(ConfigError):
                apply_agent("codex", directory, connection("magpie"), backup=False)
        self.assertEqual(config._snapshot(directory), before)
        self.assertFalse((directory / config.MAGPIE_FILES[1]).exists())

    def test_backup_cannot_overwrite_either_sources_managed_files(self):
        for agent in ("codex", "claude"):
            with self.subTest(agent=agent):
                directory = self.root / agent
                apply_agent(agent, directory, connection(), backup=False)
                original_files = agent_files(agent)
                before = config._snapshot(directory, original_files)
                for name in original_files:
                    with self.subTest(protected=name), self.assertRaisesRegex(ConfigError, "备份不能覆盖"):
                        apply_agent(agent, directory, connection("magpie"), backup_path=directory / name)
                    self.assertEqual(config._snapshot(directory, original_files), before)
                apply_agent(agent, directory, connection("magpie"), backup=False)
                magpie_files = agent_files(agent, "magpie")
                magpie_before = config._snapshot(directory, magpie_files)
                with self.assertRaisesRegex(ConfigError, "备份不能覆盖"):
                    apply_agent(agent, directory, connection(), backup_path=directory / magpie_files[1])
                self.assertEqual(config._snapshot(directory, magpie_files), magpie_before)

    def test_import_keeps_magpies_existing_native_provider(self):
        directory = self.root / "native-magpie"
        original = b'[model_providers.magpie]\nname="Existing Magpie"\nbase_url="https://keep.invalid/v1"\n'
        config.atomic_write(directory / "config.toml", original)
        apply_agent("codex", directory, connection("magpie"), backup=False)
        document = tomllib.loads((directory / "config.toml").read_text())
        self.assertEqual(document["model_providers"]["magpie"]["base_url"], "https://keep.invalid/v1")
        self.assertEqual(document["model_provider"], config.MAGPIE_PROVIDER)

    def test_magpie_import_restore_for_existing_targets(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                directory = self.root / agent
                backup = apply_agent(agent, directory, connection("magpie"))
                files = agent_files(agent, "magpie")
                self.assertTrue(all((directory / name).is_file() for name in files))
                rendered = b"\n".join((directory / name).read_bytes() for name in files)
                self.assertIn(b"claude-fixture", rendered)
                restore_agent(agent, directory, backup.read_bytes())
                self.assertFalse(any((directory / name).exists() for name in files))

    def test_pi_restore_only_removes_magpie_and_preserves_later_oauth(self):
        directory = self.root / "pi"
        apply_agent("pi", directory, connection(), backup=False)
        backup = apply_agent("pi", directory, connection("magpie"))
        auth = json.loads((directory / "auth.json").read_bytes())
        auth["new-oauth"] = {"type": "oauth", "refresh": "fixture-refreshed"}
        config.atomic_write(directory / "auth.json", json.dumps(auth).encode())
        restore_agent("pi", directory, backup.read_bytes())
        restored = json.loads((directory / "auth.json").read_bytes())
        self.assertIn(PI_PROVIDER, restored)
        self.assertEqual(restored["new-oauth"], auth["new-oauth"])
        self.assertNotIn("magpie-config", restored)

    def test_selection_preserves_magpie_source_when_imported_and_refreshed(self):
        payload = connection("magpie")
        expected = deepcopy(payload)
        selection = ModelSelection()
        selection.use_connection(payload)
        selection.use_models(selection.models)
        self.assertEqual(selection.payload(), expected)
        self.assertEqual(selection.gateway.source, "magpie")
        self.assertNotIn("fixture-magpie", repr(selection))


if __name__ == "__main__":
    unittest.main()
