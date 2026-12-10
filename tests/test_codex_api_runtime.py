"""Multi-profile synchronization uses only temporary, synthetic client homes."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

import tomlkit

from cliproxy_config import codex_api_runtime as runtime


class MultipleProfileSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.base = self.root / "original"
        self.base.mkdir()
        self.base_config = self.base / "config.toml"
        self.base_config.write_text('''model="original-model"
model_provider="openai"
approval_policy="on-request"
openai_base_url="original-route"
model_catalog_json="original-catalog"
[model_providers.original]
api_key="fixture-original-credential"
[models.new_thread]
model="original-model"
reasoning_effort="high"
show_picker=true
[projects.original-project]
trust_level="trusted"
[mcp_servers.example]
command="fixture-tool"
''')
        for name in runtime._SHARED:
            path = self.base / name
            if name in runtime._FILES:
                path.write_text("fixture shared " + name)
            else:
                path.mkdir()
                (path / "shared.txt").write_text("fixture shared " + name)
        (self.base / "skills/one").mkdir()
        (self.base / "skills/one/SKILL.md").write_text("first global skill")
        (self.base / "skills/nested/two").mkdir(parents=True)
        (self.base / "skills/nested/two/SKILL.md").write_text("second global skill")
        self._private_files(self.base, "original")
        self.syncs = []
        for number in range(1, 4):
            support = self.root / ("api-" + str(number))
            support.mkdir()
            profile = support / "profile"
            sync = runtime.ProfileSync(support, self.base, profile)
            self.assertEqual(sync.initialize()["status"], "ok")
            initial = self.read(profile)
            self.assertNotIn("projects", initial)
            initial.update(model="api-model-" + str(number), model_provider="provider-" + str(number),
                           openai_base_url="api-route-" + str(number),
                           model_catalog_json=str(profile / "models.json"))
            initial["model_providers"] = {"local": {"api_key": "fixture-api-" + str(number)}}
            initial["projects"] = {"api-project-" + str(number): {"trust_level": "untrusted"}}
            initial["models"]["new_thread"]["model"] = "api-model-" + str(number)
            initial["models"]["new_thread"]["reasoning_effort"] = "low"
            self.write(profile, initial)
            self._private_files(profile, "api-" + str(number))
            self.syncs.append(sync)
        self.homes = [self.base, *(sync.profile for sync in self.syncs)]
        self.private_before = self.private_snapshot()

    def _private_files(self, home, identifier):
        for name in ("auth.json", "session_index.jsonl", "history.jsonl", "state.sqlite", "models.json", "local.key"):
            (home / name).write_text("fixture private " + identifier + " " + name)
        for directory in ("sessions", "projects"):
            (home / directory).mkdir()
            (home / directory / "private.txt").write_text("fixture private " + identifier)

    @staticmethod
    def read(home):
        return tomlkit.parse((home / "config.toml").read_text())

    @staticmethod
    def write(home, config):
        (home / "config.toml").write_text(tomlkit.dumps(config))

    def edit(self, home, **values):
        config = self.read(home)
        config.update(values)
        self.write(home, config)

    def converge(self):
        for _ in range(3):
            for sync in self.syncs:
                self.assertEqual(sync.sync_once()["status"], "ok")

    def private_snapshot(self):
        result = {}
        for home in self.homes:
            config = self.read(home)
            result[(home, "routing")] = {name: deepcopy(config[name]).unwrap() if hasattr(config[name], "unwrap") else config[name]
                for name in runtime._PRIVATE if name in config}
            result[(home, "new-thread")] = {name: config["models"]["new_thread"][name]
                for name in ("model", "reasoning_effort")}
            for name in ("auth.json", "session_index.jsonl", "history.jsonl", "state.sqlite", "models.json", "local.key",
                         "sessions/private.txt", "projects/private.txt"):
                path = home / name
                self.assertFalse(path.is_symlink())
                result[(home, name)] = path.read_bytes()
        return result

    def test_original_and_three_api_profiles_exchange_common_settings_both_directions(self):
        self.edit(self.base, approval_policy="never", ui_theme="fixture-dark")
        self.converge()
        for home in self.homes:
            self.assertEqual(self.read(home)["approval_policy"], "never")
            self.assertEqual(self.read(home)["ui_theme"], "fixture-dark")
        self.edit(self.syncs[0].profile, sandbox_mode="workspace-write")
        self.edit(self.syncs[1].profile, features={"fixture_feature": True})
        third = self.read(self.syncs[2].profile)
        third["mcp_servers"]["example"]["args"] = ["fixture-option"]
        third["models"]["new_thread"]["show_picker"] = False
        self.write(self.syncs[2].profile, third)
        self.converge()
        common = runtime._common(self.read(self.base))
        self.assertEqual(common["sandbox_mode"], "workspace-write")
        self.assertTrue(common["features"]["fixture_feature"])
        for home in self.homes:
            self.assertEqual(runtime._common(self.read(home)), common)
        self.assertEqual(self.private_before, self.private_snapshot())

    def test_all_global_rule_skill_plugin_agent_and_hook_entries_share_content(self):
        editor = self.syncs[1].profile
        for name in runtime._SHARED:
            path = editor / name
            path = path if name in runtime._FILES else path / "shared.txt"
            path.write_text("edited through API 2 " + name)
        (editor / "skills/one/SKILL.md").write_text("changed global skill")
        (editor / "skills/nested/two/SKILL.md").write_text("changed nested skill")
        self.converge()
        for home in self.homes:
            for name in runtime._SHARED:
                path = home / name
                path = path if name in runtime._FILES else path / "shared.txt"
                self.assertEqual(path.read_text(), "edited through API 2 " + name)
            self.assertEqual((home / "skills/one/SKILL.md").read_text(), "changed global skill")
            self.assertEqual((home / "skills/nested/two/SKILL.md").read_text(), "changed nested skill")
        self.assertEqual(self.private_before, self.private_snapshot())

    def test_linked_global_skill_roots_remain_shared(self):
        external = self.root / "global-skills"
        external.mkdir()
        (external / "SKILL.md").write_text("linked global skill")
        try:
            (self.base / "skills/linked").symlink_to(external, target_is_directory=True)
        except OSError:
            self.skipTest("creating a skill link requires Windows developer mode")
        (self.syncs[2].profile / "skills/linked/SKILL.md").write_text("edited linked skill")
        for home in self.homes:
            self.assertEqual((home / "skills/linked/SKILL.md").read_text(), "edited linked skill")
        self.assertEqual((external / "SKILL.md").read_text(), "edited linked skill")

    def test_conflicting_common_edits_remain_visible_without_replacing_private_state(self):
        self.edit(self.syncs[0].profile, approval_policy="never")
        self.edit(self.syncs[1].profile, approval_policy="untrusted")
        self.assertEqual(self.syncs[0].sync_once()["status"], "ok")
        self.assertEqual(self.syncs[1].sync_once()["status"], "conflict")
        self.assertEqual(self.read(self.base)["approval_policy"], "never")
        self.assertEqual(self.read(self.syncs[1].profile)["approval_policy"], "untrusted")
        self.assertEqual(self.syncs[2].sync_once()["status"], "ok")
        self.assertEqual(self.read(self.syncs[2].profile)["approval_policy"], "never")
        self.assertEqual(self.private_before, self.private_snapshot())

    def test_simultaneous_api_syncs_serialize_common_writes_without_losing_updates(self):
        for number, sync in enumerate(self.syncs, 1):
            self.edit(sync.profile, **{"fixture_setting_" + str(number): number})
        start = threading.Barrier(3)
        active = maximum = 0
        mutex = threading.Lock()
        original = runtime.ProfileSync._sync_config
        def observe(sync, counts):
            nonlocal active, maximum
            with mutex:
                active += 1
                maximum = max(maximum, active)
            try:
                time.sleep(.03)
                return original(sync, counts)
            finally:
                with mutex:
                    active -= 1
        def run(sync):
            start.wait(timeout=2)
            return sync.sync_once()
        with mock.patch.object(runtime.ProfileSync, "_sync_config", observe):
            with ThreadPoolExecutor(max_workers=3) as executor:
                results = list(executor.map(run, self.syncs))
        self.assertTrue(all(result["status"] == "ok" for result in results))
        self.assertEqual(maximum, 1)
        self.converge()
        for home in self.homes:
            for number in range(1, 4):
                self.assertEqual(self.read(home)["fixture_setting_" + str(number)], number)
        self.assertEqual(self.private_before, self.private_snapshot())

    def test_private_new_thread_routes_survive_a_common_parent_type_change(self):
        self.edit(self.base, models="fixture-scalar", ui_theme="fixture-new-theme")
        for sync in self.syncs:
            self.assertEqual(sync.sync_once()["status"], "conflict")
            config = self.read(sync.profile)
            self.assertEqual(config["models"]["new_thread"]["model"], self.private_before[(sync.profile, "new-thread")]["model"])
            self.assertEqual(config["models"]["new_thread"]["reasoning_effort"], "low")
            self.assertEqual(config["ui_theme"], "fixture-new-theme")

    def test_common_lock_timeout_is_bounded_and_does_not_change_configs(self):
        before = {home: (home / "config.toml").read_bytes() for home in self.homes}
        with runtime._settings_lock(self.base):
            with mock.patch.object(runtime, "_SYNC_LOCK_TIMEOUT", .04):
                result = self.syncs[0].sync_once()
        self.assertEqual(result["status"], "error")
        self.assertEqual(before, {home: (home / "config.toml").read_bytes() for home in self.homes})
        self.assertEqual(self.syncs[0].sync_once()["status"], "ok")

    def test_sync_records_are_separate_and_contain_only_common_fingerprints(self):
        self.converge()
        self.assertEqual(len({sync.state_path for sync in self.syncs}), 3)
        for sync in self.syncs:
            raw = sync.state_path.read_text()
            self.assertNotIn("fixture-original-credential", raw)
            self.assertNotIn("fixture-api-", raw)
            state = json.loads(raw)
            self.assertTrue(all(len(key) == 64 and len(value) == 64 for key, value in state["baseline"].items()))


class ProfileSyncCacheTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MultipleProfileSyncTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.converge()
        self.sync = self.fixture.syncs[0]

    def test_idle_skips_projection_but_retains_lock_reads_links_and_save(self):
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse, \
                mock.patch.object(runtime, "deepcopy", wraps=deepcopy) as copying, \
                mock.patch.object(self.sync, "_merge", wraps=self.sync._merge) as merge, \
                mock.patch.object(runtime, "_read", wraps=runtime._read) as read, \
                mock.patch.object(runtime, "_settings_lock", wraps=runtime._settings_lock) as lock, \
                mock.patch.object(self.sync, "_sync_links", wraps=self.sync._sync_links) as links, \
                mock.patch.object(self.sync, "_save", wraps=self.sync._save) as save:
            for _ in range(3):
                self.assertEqual(self.sync.sync_once()["status"], "ok")
        parse.assert_not_called()
        merge.assert_not_called()
        copying.assert_not_called()
        self.assertEqual(lock.call_count, 3)
        self.assertEqual(links.call_count, 3)
        self.assertEqual(save.call_count, 3)
        for path in (self.fixture.base_config, self.sync.profile / "config.toml", self.sync.state_path):
            self.assertGreaterEqual(sum(call.args[0] == path for call in read.call_args_list), 6)
        self.assertEqual(self.fixture.private_before, self.fixture.private_snapshot())

    def test_either_config_content_change_invalidates_and_resumes_bidirectional_merge(self):
        for number, home in enumerate((self.fixture.base, self.sync.profile)):
            self.fixture.edit(home, **{"cache_test_" + str(number): "changed"})
            with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
                self.assertEqual(self.sync.sync_once()["status"], "ok")
                self.assertEqual(parse.call_count, 2)
                parse.reset_mock()
                self.assertEqual(self.sync.sync_once()["status"], "ok")
                parse.assert_not_called()
            for target in (self.fixture.base, self.sync.profile):
                self.assertEqual(self.fixture.read(target)["cache_test_" + str(number)], "changed")
        self.assertEqual(self.fixture.private_before, self.fixture.private_snapshot())

    def test_in_memory_baseline_and_link_state_are_independent_cache_keys(self):
        for section, key, changed in (("baseline", next(iter(self.sync.state["baseline"])), "0" * 64),
                                     ("links", "rules", {"mode": "link", "hash": "changed"})):
            expected = deepcopy(self.sync.state[section][key])
            self.sync.state[section][key] = changed
            with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
                self.assertEqual(self.sync.sync_once()["status"], "ok")
            self.assertEqual(parse.call_count, 2)
            self.assertEqual(self.sync.state[section][key], expected)

    def test_external_state_file_change_never_uses_or_publishes_stale_cache(self):
        original = self.sync.state_path.read_bytes()
        changed = json.loads(original)
        changed["baseline"][next(iter(changed["baseline"]))] = "0" * 64
        self.sync.state_path.write_text(json.dumps(changed))
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            for _ in range(2):
                self.assertEqual(self.sync.sync_once()["status"], "ok")
            self.assertEqual(parse.call_count, 4)
        self.assertIsNone(self.sync._config_cache)
        self.sync.state_path.write_bytes(original)
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            self.assertEqual(self.sync.sync_once()["status"], "ok")
            self.assertEqual(parse.call_count, 2)
            parse.reset_mock()
            self.assertEqual(self.sync.sync_once()["status"], "ok")
            parse.assert_not_called()

    def test_parse_error_and_save_error_discard_cache_until_full_success(self):
        original = self.fixture.base_config.read_bytes()
        self.fixture.base_config.write_text("[invalid\n")
        self.assertEqual(self.sync.sync_once()["status"], "error")
        self.assertIsNone(self.sync._config_cache)
        self.fixture.base_config.write_bytes(original)
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            self.assertEqual(self.sync.sync_once()["status"], "ok")
            self.assertEqual(parse.call_count, 2)
        with mock.patch.object(self.sync, "_save", side_effect=OSError("fixture write failure")):
            self.assertEqual(self.sync.sync_once()["status"], "error")
        self.assertIsNone(self.sync._config_cache)
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            self.assertEqual(self.sync.sync_once()["status"], "ok")
            self.assertEqual(parse.call_count, 2)

    def test_idle_fast_path_keeps_second_read_cas_and_retries_after_conflict(self):
        original_read = runtime._read
        original_api = (self.sync.profile / "config.toml").read_bytes()
        reads = 0
        def concurrent(path):
            nonlocal reads
            if path == self.fixture.base_config:
                reads += 1
                if reads == 2:
                    self.fixture.base_config.write_bytes(original_read(path) + b"\n# concurrent edit\n")
            return original_read(path)
        with mock.patch.object(runtime, "_read", side_effect=concurrent):
            self.assertEqual(self.sync.sync_once()["status"], "conflict")
        self.assertIsNone(self.sync._config_cache)
        self.assertEqual((self.sync.profile / "config.toml").read_bytes(), original_api)
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            self.assertEqual(self.sync.sync_once()["status"], "ok")
        self.assertEqual(parse.call_count, 2)

    def test_link_conflict_does_not_publish_an_otherwise_successful_config_cache(self):
        original = self.sync._sync_links
        def conflict(counts):
            original(counts)
            counts["conflicts"] += 1
        with mock.patch.object(self.sync, "_sync_links", side_effect=conflict), \
                mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            self.assertEqual(self.sync.sync_once()["status"], "conflict")
            self.assertIsNone(self.sync._config_cache)
            self.assertEqual(self.sync.sync_once()["status"], "conflict")
            self.assertEqual(parse.call_count, 2)
        self.assertEqual(self.sync.sync_once()["status"], "ok")

    def test_common_conflict_repeats_full_merge_without_losing_either_edit(self):
        self.fixture.edit(self.fixture.base, approval_policy="never")
        self.fixture.edit(self.sync.profile, approval_policy="untrusted")
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            for _ in range(2):
                self.assertEqual(self.sync.sync_once()["status"], "conflict")
                self.assertIsNone(self.sync._config_cache)
        self.assertEqual(parse.call_count, 4)
        self.assertEqual(self.fixture.read(self.fixture.base)["approval_policy"], "never")
        self.assertEqual(self.fixture.read(self.sync.profile)["approval_policy"], "untrusted")

    def test_config_write_cas_failure_discards_cache_and_retries_latest_bytes(self):
        self.fixture.edit(self.fixture.base, approval_policy="never")
        original_write = runtime._write
        api_path = self.sync.profile / "config.toml"
        def fail_config(path, *args):
            return False if path == api_path else original_write(path, *args)
        with mock.patch.object(runtime, "_write", side_effect=fail_config):
            self.assertEqual(self.sync.sync_once()["status"], "conflict")
        self.assertIsNone(self.sync._config_cache)
        self.assertEqual(self.fixture.read(self.sync.profile)["approval_policy"], "on-request")
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            self.assertEqual(self.sync.sync_once()["status"], "ok")
        self.assertEqual(parse.call_count, 2)
        self.assertEqual(self.fixture.read(self.sync.profile)["approval_policy"], "never")

    def test_rule_updates_are_checked_and_persisted_during_idle_config_cache_hits(self):
        before = self.sync.state_path.read_bytes()
        source = self.fixture.base / "AGENTS.md"
        source.write_text("changed synthetic shared rule")
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            self.assertEqual(self.sync.sync_once()["status"], "ok")
            parse.assert_not_called()
        self.assertNotEqual(self.sync.state_path.read_bytes(), before)
        self.assertEqual((self.sync.profile / "AGENTS.md").read_text(), source.read_text())
        self.assertEqual(self.fixture.private_before, self.fixture.private_snapshot())

    def test_private_config_changes_invalidate_without_serializing_credentials(self):
        document = self.fixture.read(self.sync.profile)
        document["model"] = "changed-private-model"
        document["model_providers"]["local"]["api_key"] = "synthetic-new-private-credential"
        self.fixture.write(self.sync.profile, document)
        with mock.patch.object(runtime.tomlkit, "parse", wraps=tomlkit.parse) as parse:
            self.assertEqual(self.sync.sync_once()["status"], "ok")
            self.assertEqual(parse.call_count, 2)
        self.assertEqual(self.fixture.read(self.fixture.base)["model"], "original-model")
        self.assertEqual(self.fixture.read(self.sync.profile)["model"], "changed-private-model")
        self.assertNotIn("synthetic-new-private-credential", self.sync.state_path.read_text())


if __name__ == "__main__":
    unittest.main()
