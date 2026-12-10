"""Embedded legacy and managed writers cooperate only inside synthetic homes."""
import ast
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import tomlkit

from cliproxy_config import codex_api_runtime as runtime, codex_legacy as legacy
from test_codex_legacy import RUNTIME, SYNC


LEGACY_CLASS = b'''
class ProfileSync(_ManagedSync):
    def _private_projection(self, document, base, models, initial=False):
        if initial:
            for key in _PROJECTION_PRIVATE:
                document.pop(key, None)
            document['sqlite_home'] = str(self.profile)
            document['log_dir'] = str(self.profile / 'log')

    def setup_initial(self, catalog=None):
        self.profile.mkdir(parents=True, exist_ok=True)
        path = self.profile / 'config.toml'
        if not path.exists():
            base = tomlkit.parse((self.base_home / 'config.toml').read_text())
            api = deepcopy(base)
            self._private_projection(api, base, [], initial=True)
            path.write_text(tomlkit.dumps(api))
            _fingerprints(_common(base), (), self.state['baseline'])
        return self._once()

    def _once(self):
        counts = dict(base_updates=0, api_updates=0, links=0, conflicts=0, errors=0)
        self._sync_config(counts)
        self._sync_links(counts)
        self._save()
        return {'status': 'error' if counts['errors'] else 'conflict' if counts['conflicts'] else 'ok', 'counts': counts}

    def sync_once(self):
        return self._once()
'''


@unittest.skipIf(os.name == "nt", "deployed macOS hook uses fcntl")
class LegacySharedLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.base = self.root / "original"
        self.base.mkdir()
        (self.base / "config.toml").write_text('''model="original-model"
model_provider="openai"
approval_policy="on-request"
[projects.original]
trust_level="trusted"
[model_providers.original]
api_key="fixture-original-only"
''')
        (self.base / "AGENTS.md").write_text("fixture global rule")
        (self.base / "skills").mkdir()
        (self.base / "skills/SKILL.md").write_text("fixture global skill")
        original = {"runtime.py": RUNTIME, "profile_sync.py": SYNC + LEGACY_CLASS}
        self.patched = legacy._patched(original)
        self.previous = legacy._patched(original, previous=True)
        self.namespace = {"_ManagedSync": runtime.ProfileSync, "_PROJECTION_PRIVATE": runtime._PRIVATE - {"projects"},
                          "tomlkit": tomlkit, "deepcopy": deepcopy, "_fingerprints": runtime._fingerprints,
                          "_common": runtime._common}
        hook = SimpleNamespace(private=legacy._hook()["private"])
        with mock.patch.dict("sys.modules", {"cliproxyapi_legacy_hook": hook}):
            exec(compile(self.patched["profile_sync.py"], "synthetic-legacy-sync", "exec"), self.namespace)

    def instance(self, identifier, *, old=False):
        support = self.root / identifier
        support.mkdir()
        cls = self.namespace["ProfileSync"] if old else runtime.ProfileSync
        instance = cls(support, self.base, support / "profile")
        result = instance.setup_initial() if old else instance.initialize()
        self.assertEqual(result["status"], "ok")
        initial = tomlkit.parse((instance.profile / "config.toml").read_text())
        self.assertNotIn("projects", initial)
        initial.update(model=identifier + "-model", model_provider=identifier)
        initial["projects"] = {identifier: {"trust_level": "untrusted"}}
        initial["model_providers"] = {identifier: {"api_key": "fixture-only-" + identifier}}
        (instance.profile / "config.toml").write_text(tomlkit.dumps(initial))
        for name in ("auth.json", "session_index.jsonl", "models.json", "local.key"):
            (instance.profile / name).write_text("fixture-private-" + identifier)
        (instance.profile / "sessions").mkdir()
        (instance.profile / "sessions/marker").write_text(identifier)
        return instance

    def test_legacy_and_three_managed_profiles_serialize_without_losing_common_edits(self):
        instances = [self.instance("legacy", old=True), *(self.instance("api-" + str(number)) for number in range(1, 4))]
        private = {}
        for number, instance in enumerate(instances):
            path = instance.profile / "config.toml"
            config = tomlkit.parse(path.read_text())
            private[path] = {key: config[key].unwrap() for key in ("projects", "model_providers")}
            config["fixture_setting_" + str(number)] = number
            path.write_text(tomlkit.dumps(config))
        private_files = {path: path.read_bytes() for instance in instances for path in instance.profile.rglob("*")
                         if path.is_file() and path.name in {"auth.json", "session_index.jsonl", "models.json", "local.key", "marker"}}
        start, mutex = threading.Barrier(4), threading.Lock()
        active = maximum = 0
        original_sync = runtime.ProfileSync._sync_config
        def observe(instance, counts):
            nonlocal active, maximum
            with mutex:
                active += 1
                maximum = max(maximum, active)
            try:
                time.sleep(.025)
                original_sync(instance, counts)
            finally:
                with mutex:
                    active -= 1
        def run(instance):
            start.wait(timeout=2)
            return instance.sync_once()
        with mock.patch.object(runtime.ProfileSync, "_sync_config", observe):
            with ThreadPoolExecutor(max_workers=4) as executor:
                results = list(executor.map(run, instances))
        self.assertTrue(all(result["status"] == "ok" for result in results))
        self.assertEqual(maximum, 1)
        for _ in range(3):
            for instance in instances:
                self.assertEqual(instance.sync_once()["status"], "ok")
        for home in [self.base, *(instance.profile for instance in instances)]:
            config = tomlkit.parse((home / "config.toml").read_text())
            for number in range(4):
                self.assertEqual(config["fixture_setting_" + str(number)], number)
        for path, expected in private.items():
            config = tomlkit.parse(path.read_text())
            self.assertEqual(expected, {key: config[key].unwrap() for key in expected})
        self.assertEqual(private_files, {path: path.read_bytes() for path in private_files})
        self.assertEqual(set(tomlkit.parse((self.base / "config.toml").read_text())["projects"]), {"original"})

    def test_initial_and_later_projects_stay_local_while_rules_and_skills_share(self):
        old = self.instance("legacy", old=True)
        managed = self.instance("api-1")
        (old.profile / "AGENTS.md").write_text("legacy-edited shared rule")
        (old.profile / "skills/SKILL.md").write_text("legacy-edited shared skill")
        for instance in (old, managed):
            self.assertEqual(instance.sync_once()["status"], "ok")
        for home in (self.base, old.profile, managed.profile):
            self.assertEqual((home / "AGENTS.md").read_text(), "legacy-edited shared rule")
            self.assertEqual((home / "skills/SKILL.md").read_text(), "legacy-edited shared skill")
        for home, name in ((self.base, "original"), (old.profile, "legacy"), (managed.profile, "api-1")):
            self.assertEqual(set(tomlkit.parse((home / "config.toml").read_text())["projects"]), {name})

    def test_embedded_and_managed_locks_are_nonreentrant_and_time_out_in_both_directions(self):
        old = self.instance("legacy", old=True)
        managed = self.instance("api-1")
        self.namespace["_CODEX_API_SETTINGS_LOCK_TIMEOUT"] = .04
        lock = self.namespace["_codex_api_settings_lock"]
        error = self.namespace["_CodexAPISettingsLockError"]
        with runtime._settings_lock(self.base):
            for method in (old.setup_initial, old.sync_once):
                with self.assertRaises(error):
                    method()
        with lock(self.base):
            with self.assertRaises(error):
                with lock(self.base):
                    self.fail("the common lock must not reenter")
            with mock.patch.object(runtime, "_SYNC_LOCK_TIMEOUT", .04):
                self.assertEqual(managed.sync_once()["status"], "error")
        self.assertEqual(old.sync_once()["status"], "ok")
        self.assertEqual(managed.sync_once()["status"], "ok")

    def test_embedded_lock_closes_after_a_writer_exception(self):
        lock = self.namespace["_codex_api_settings_lock"]
        with self.assertRaisesRegex(RuntimeError, "fixture failure"):
            with lock(self.base):
                raise RuntimeError("fixture failure")
        with runtime._settings_lock(self.base):
            pass

    def test_previous_patch_and_hook_remain_unchanged_and_helper_is_stdlib_only(self):
        self.assertNotIn(b"_codex_api_settings_lock", self.previous["profile_sync.py"])
        self.assertIn(b"_codex_api_settings_lock", self.patched["profile_sync.py"])
        self.assertEqual(self.patched[legacy.HOOK], self.previous[legacy.HOOK])
        tree = ast.parse(runtime.SHARED_SETTINGS_LOCK_SOURCE)
        imports = {node.module if isinstance(node, ast.ImportFrom) else alias.name
                   for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                   for alias in node.names}
        self.assertEqual(imports - {"contextlib", "errno", "os", "pathlib", "stat", "time", "fcntl", "msvcrt"}, set())

    def test_ast_adapter_preserves_signatures_and_docs_and_refuses_double_wrapping(self):
        tree = ast.parse('''class ProfileSync:
    def __init__(self, base):
        self.base_home = base
    def setup_initial(self, value=1):
        """Initial setup documentation."""
        return value
    def sync_once(self):
        """Sync documentation."""
        return 2
''')
        self.assertEqual(runtime.augment_legacy_sync(tree), 2)
        namespace = {}
        exec(compile(tree, "standalone-stdlib-legacy-lock", "exec"), namespace)
        instance = namespace["ProfileSync"](self.base)
        self.assertEqual(instance.setup_initial(value=7), 7)
        self.assertEqual(instance.sync_once(), 2)
        self.assertEqual(instance.sync_once.__doc__, "Sync documentation.")
        with self.assertRaises(ValueError):
            runtime.augment_legacy_sync(tree)


if __name__ == "__main__":
    unittest.main()
