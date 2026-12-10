from contextlib import contextmanager
import base64
from copy import deepcopy
import hashlib
import itertools
import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import tomlkit

from cliproxy_config import codex_legacy as legacy
from cliproxy_config.crypto import ConfigError
from cliproxy_config.gateway import make_connection
from model_fixtures import model_row


RUNTIME = b'''from __future__ import annotations
def main():
    profile = SUPPORT / "profile"
    provider = {"base_url": "http://127.0.0.1:43210/v1", "wire_api": "responses"}
    shared = ProfileSync(SUPPORT, BASE, profile, provider)
    status = {}
    stop = None
    def sync_loop():
        pass
'''
SYNC = b'''from __future__ import annotations
from collections.abc import Mapping
import copy
_MISSING = object()
def _isolated(path):
    return bool(path and path[0] == "model")
def _has_isolated_child(value, path):
    return _isolated(path) or isinstance(value, Mapping) and any(_has_isolated_child(v,path+(str(k),)) for k,v in value.items())
def _replace_common(container, key, value, path):
    if _isolated(path):
        return
    current = container.get(key, _MISSING)
    if value is _MISSING:
        if _has_isolated_child(current, path):
            for child in list(current):
                _replace_common(current, child, _MISSING, path+(str(child),))
        elif key in container:
            del container[key]
        return
    if isinstance(value, Mapping) and isinstance(current, Mapping):
        for child in set(current) | set(value):
            _replace_common(current, child, value.get(child, _MISSING), path+(str(child),))
        return
    replacement = copy.deepcopy(value)
    if isinstance(replacement, Mapping):
        for child in list(replacement):
            if _isolated(path+(str(child),)):
                del replacement[child]
    container[key] = replacement
'''


@unittest.skipIf(os.name == "nt", "existing macOS launcher uses POSIX profile locks")
class LegacyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.support = self.root / "support"
        self.profile = self.support / "profile"
        self.profile.mkdir(parents=True)
        self.launcher = self.root / "Codex API.app"
        (self.launcher / "Contents/MacOS").mkdir(parents=True)
        (self.launcher / "Contents/MacOS/CodexAPI").write_bytes(b"synthetic; never run")
        (self.launcher / "Contents/Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": "local.codex.api-launcher", "CFBundleExecutable": "CodexAPI",
            "CodexAPISupport": str(self.support)}))
        (self.support / "runtime.py").write_bytes(RUNTIME)
        (self.support / "profile_sync.py").write_bytes(SYNC)
        self.original = ('model="old"\nmodel_provider="magpie"\nmodel_catalog_json=' + json.dumps(str(self.profile / "models.json")) +
            '\n[model_providers.magpie]\nname="Old bridge"\nbase_url="http://127.0.0.1:43210/v1"\nwire_api="responses"\n'
            'requires_openai_auth=false\n'
            '[models.new_thread]\nmodel="old"\nreasoning_effort="medium"\n').encode()
        (self.profile / "config.toml").write_bytes(self.original)
        (self.profile / "models.json").write_text('{"models":[{"slug":"old"}]}')
        (self.support / "desktop").mkdir()
        (self.support / "desktop/history.marker").write_text("keep")
        self.client = SimpleNamespace(launcher=self.launcher, directory=self.profile)
        hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in {"runtime.py": RUNTIME, "profile_sync.py": SYNC}.items()}
        self.patch = mock.patch.object(legacy, "ORIGINAL_HASHES", hashes)
        self.patch.start()
        self.service_events = []
        @contextmanager
        def pause(layout):
            self.service_events.append("pause")
            try:
                yield
            finally:
                self.service_events.append("resume")
        self.pause = mock.patch.object(legacy, "_paused_service", side_effect=pause)
        self.pause.start()

    def tearDown(self):
        self.pause.stop()
        self.patch.stop()
        self.temp.cleanup()

    def payload(self, source="magpie", names=("one", "two")):
        return make_connection("https://fixture.invalid/" + source + "/v1", "synthetic-" + source,
                               [model_row(name) for name in names], names[0], source=source)

    def install(self, source="magpie", **kwargs):
        prepared = legacy.prepare_import(self.client, self.payload(source))
        return legacy.commit_import(prepared, **kwargs)

    def test_prepare_and_supported_are_static_and_write_nothing(self):
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with mock.patch.object(legacy.subprocess, "run", side_effect=AssertionError("no service or network")):
            self.assertTrue(legacy.supported(self.launcher, self.profile))
            prepared = legacy.prepare_import(self.client, self.payload())
            self.assertEqual(prepared.directory, self.profile)
            self.assertFalse(prepared.recovered)
            self.assertEqual(prepared.plan.accepted, ("one", "two"))
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertFalse((self.profile / legacy.OVERLAY).exists())

    def test_first_import_patches_verified_runtime_and_preserves_entry_and_history(self):
        original_info = (self.launcher / "Contents/Info.plist").read_bytes()
        backup = self.install()
        self.assertTrue(backup.is_file())
        self.assertEqual(self.service_events, ["pause", "resume"])
        self.assertEqual((self.launcher / "Contents/Info.plist").read_bytes(), original_info)
        self.assertEqual((self.support / "desktop/history.marker").read_text(), "keep")
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        self.assertEqual(config["model_provider"], "magpie")
        self.assertEqual(config["model_catalog_json"], str(self.profile / "models.json"))
        self.assertEqual(config["models"]["new_thread"]["model"], "one")
        self.assertTrue(legacy.supported(self.launcher, self.profile))
        legacy.validate(self.client)
        compile((self.support / "runtime.py").read_bytes(), "synthetic-runtime", "exec")
        compile((self.support / "profile_sync.py").read_bytes(), "synthetic-sync", "exec")
        marker = json.loads((self.support / legacy.COMPAT).read_bytes())
        self.assertEqual(set(marker["originals"]), {"runtime.py", "profile_sync.py"})
        self.assertNotIn("synthetic-magpie", (self.profile / legacy.STATE).read_text())

    def test_second_source_replaces_previous_credentials_without_service_restart(self):
        self.install(backup=False)
        self.service_events.clear()
        self.install("cliproxyapi", backup=False)
        self.assertEqual(self.service_events, [])
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        self.assertEqual(config["model_provider"], "magpie")
        self.assertEqual(config["model_providers"]["magpie"]["name"], "CLIProxyAPI")
        self.assertFalse((self.profile / legacy.codex_files('magpie')[1]).exists())
        self.assertEqual(set(config['model_providers']), {'magpie'})
        state = json.loads((self.profile / legacy.STATE).read_bytes())
        self.assertEqual(set(state['sources']), {'cliproxyapi'})
        self.assertNotIn('fallback', state)
        with self.assertRaisesRegex(ConfigError, '重新导入'):
            legacy.switch_login(self.client, "magpie", backup=False)
        self.install('magpie', backup=False)
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        self.assertEqual(config["model_providers"]["magpie"]["name"], "Magpie")
        self.assertEqual(self.service_events, [])

    def test_reimport_uses_latest_model_instead_of_old_native_selection(self):
        self.install(backup=False)
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        config["models"]["new_thread"]["model"] = "two"
        config["models"]["new_thread"]["reasoning_effort"] = "high"
        (self.profile / "config.toml").write_text(tomlkit.dumps(config))
        legacy.commit_import(legacy.prepare_import(self.client, self.payload('magpie', ('new',))), backup=False)
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        self.assertEqual(config["model"], "new")
        self.assertEqual(config['models']['new_thread']['model'], 'new')
        self.assertEqual([row['slug'] for row in json.loads((self.profile/'models.json').read_bytes())['models']], ['new'])

    def test_restore_original_model_backup_keeps_only_the_verified_compatibility_patch(self):
        backup = self.install()
        prepared = legacy.prepare_restore(self.client, backup.read_bytes())
        legacy.commit_restore(prepared)
        self.assertEqual((self.profile / "config.toml").read_bytes(), self.original)
        self.assertFalse((self.profile / legacy.OVERLAY).exists())
        self.assertFalse((self.profile / legacy.STATE).exists())
        self.assertTrue((self.support / legacy.COMPAT).is_file())
        self.assertTrue(legacy.supported(self.launcher, self.profile))
        legacy.validate(self.client)
        self.assertEqual(self.service_events, ["pause", "resume"])

    def test_restore_replaces_current_source_in_both_orders(self):
        for first, second in (("magpie", "cliproxyapi"), ("cliproxyapi", "magpie")):
            with self.subTest(first=first):
                # Independent baselines prevent a previous subtest's source history
                # from changing which snapshot is being restored.
                self.temp.cleanup()
                self.pause.stop()
                self.patch.stop()
                self.setUp()
                self.install(first, backup=False)
                backup = self.install(second)
                legacy.commit_restore(legacy.prepare_restore(self.client, backup.read_bytes()))
                self.assertFalse((self.profile / legacy.codex_files(second)[1]).exists())
                self.assertEqual((self.profile / legacy.codex_files(first)[1]).read_text(), 'synthetic-' + first)
                state = json.loads((self.profile / legacy.STATE).read_bytes())
                self.assertEqual(set(state["sources"]), {first})
                self.assertEqual(state["active"], first)
                legacy.validate(self.client)

    def test_restore_replaces_later_models_and_key_with_the_saved_source(self):
        self.install("cliproxyapi", backup=False)
        old_other = self.install("magpie")
        updated = self.payload("cliproxyapi", ("latest",))
        updated["api_key"] = "synthetic-latest"
        legacy.commit_import(legacy.prepare_import(self.client, updated), backup=False)
        legacy.commit_restore(legacy.prepare_restore(self.client, old_other.read_bytes()))
        self.assertEqual(json.loads((self.profile / legacy.STATE).read_bytes())["sources"]["cliproxyapi"]["model"], "one")
        self.assertEqual((self.profile / legacy.codex_files('cliproxyapi')[1]).read_text(), 'synthetic-cliproxyapi')
        self.assertFalse((self.profile / legacy.codex_files('magpie')[1]).exists())

    def test_restore_recovers_saved_native_selection_and_preserves_current_common_settings(self):
        self.install("cliproxyapi", backup=False)
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        config["models"]["new_thread"]["model"] = "two"
        config["models"]["new_thread"]["reasoning_effort"] = "high"
        (self.profile / "config.toml").write_text(tomlkit.dumps(config))
        other_backup = self.install("magpie")
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        config["theme"] = "keep-new-setting"
        (self.profile / "config.toml").write_text(tomlkit.dumps(config))
        legacy.commit_restore(legacy.prepare_restore(self.client, other_backup.read_bytes()))
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        self.assertEqual(config["theme"], "keep-new-setting")
        self.assertEqual(config["model"], "two")
        self.assertEqual(config["model_reasoning_effort"], "high")
        self.assertEqual(json.loads((self.profile / legacy.STATE).read_bytes())["active"], "cliproxyapi")

    def test_explicit_restore_of_saved_source_works_after_original_bridge_restore(self):
        first_backup = self.install("cliproxyapi")
        second_backup = self.install("magpie")
        legacy.commit_restore(legacy.prepare_restore(self.client, first_backup.read_bytes()))
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        config["theme"] = "keep-after-restore"
        (self.profile / "config.toml").write_text(tomlkit.dumps(config))
        legacy.commit_restore(legacy.prepare_restore(self.client, second_backup.read_bytes()))
        self.assertTrue((self.profile / legacy.OVERLAY).exists())
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        self.assertEqual(config["theme"], "keep-after-restore")
        self.assertEqual(config["model_providers"]["magpie"]["name"], "CLIProxyAPI")
        self.assertEqual(config["model"], "one")
        legacy.validate(self.client)

    def test_restore_rejects_inactive_source_settings_injection(self):
        self.install("magpie", backup=False)
        old_source = json.loads((self.profile / legacy.OVERLAY).read_bytes())
        self.install("cliproxyapi", backup=False)
        backup = self.install("cliproxyapi")
        document = json.loads(backup.read_bytes())
        state = json.loads(base64.b64decode(document["files"][legacy.STATE]["data"]))
        state['sources']['magpie'] = old_source
        state["sources"]["magpie"]["model_settings"] = {"approval_policy": "never"}
        document["files"][legacy.STATE]["data"] = base64.b64encode(json.dumps(state).encode()).decode()
        with self.assertRaises(ConfigError):
            legacy.prepare_restore(self.client, json.dumps(document))

    def install_previous_compatibility(self):
        original = {'runtime.py': RUNTIME, 'profile_sync.py': SYNC}
        patched = legacy._patched(original, previous=True)
        marker = {'owner': legacy.OWNER, 'version': 1, 'identity': legacy._layout(self.launcher,self.profile).identity,
                  'originals': {name: {'data': base64.b64encode(raw).decode(), 'mode': 0o600,
                      'sha256': hashlib.sha256(raw).hexdigest()} for name, raw in original.items()},
                  'patched': {name: hashlib.sha256(raw).hexdigest() for name, raw in patched.items()}}
        for name, raw in patched.items():
            (self.support/name).write_bytes(raw)
        (self.support/legacy.COMPAT).write_text(json.dumps(marker))
        return marker

    def test_known_previous_patch_is_upgraded_transactionally_without_changing_hook(self):
        previous = self.install_previous_compatibility()
        hook = (self.support/legacy.HOOK).read_bytes()
        self.assertTrue(legacy.supported(self.launcher,self.profile))
        self.assertEqual(self.service_events, [])
        self.install(backup=False)
        self.assertEqual(self.service_events, ['pause','resume'])
        marker = json.loads((self.support/legacy.COMPAT).read_bytes())
        self.assertEqual(marker['originals'], previous['originals'])
        self.assertNotEqual(marker['patched']['profile_sync.py'], previous['patched']['profile_sync.py'])
        self.assertEqual((self.support/legacy.HOOK).read_bytes(), hook)
        self.assertTrue(legacy._compatibility(legacy._layout(self.launcher,self.profile))['installed'])

    def test_unknown_previous_patch_edit_is_not_upgraded(self):
        self.install_previous_compatibility()
        with (self.support/'profile_sync.py').open('ab') as stream:
            stream.write(b'\n# user edit\n')
        before = {p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertFalse(legacy.supported(self.launcher,self.profile))
        with self.assertRaises(ConfigError):
            legacy.prepare_import(self.client,self.payload())
        self.assertEqual(before,{p:p.read_bytes() for p in before})
        self.assertEqual(self.service_events,[])

    def test_project_predicate_and_initial_projection_are_isolated(self):
        module = SimpleNamespace(private=legacy._hook()['private'])
        sync = SYNC + b'''\nclass ProfileSync:
    def _private_projection(self, document, base, models, initial=False):
        document['model_provider']='magpie'
'''
        patched = legacy._patched({'runtime.py':RUNTIME,'profile_sync.py':sync})
        namespace = {}
        with mock.patch.dict('sys.modules',{'cliproxyapi_legacy_hook':module}):
            exec(compile(patched['profile_sync.py'],'synthetic-projection','exec'),namespace)
        self.assertTrue(namespace['_isolated'](('projects','private-repository')))
        self.assertFalse(namespace['_isolated'](('theme',)))
        instance = namespace['ProfileSync']()
        initial = {'projects': {'pro-project': {'trust_level':'trusted'}}}
        instance._private_projection(initial,{},[],initial=True)
        self.assertNotIn('projects',initial)
        local = {'projects': {'local-project': {'trust_level':'trusted'}}}
        instance._private_projection(local,{},[],initial=False)
        self.assertIn('local-project',local['projects'])

    def test_import_cleans_old_owned_catalogs_keys_and_login_history(self):
        stale = [legacy.codex_files('cliproxyapi')[1],legacy.codex_files('cliproxyapi')[2],
                 legacy.codex_files('magpie')[2],legacy.LOGIN_STATE_FILE]
        for name in stale:
            (self.profile/name).write_bytes(b'old-source-marker')
        self.install('magpie',backup=False)
        for name in stale:
            self.assertFalse((self.profile/name).exists())
        state = json.loads((self.profile/legacy.STATE).read_bytes())
        self.assertEqual(set(state['sources']),{'magpie'})
        self.assertNotIn('fallback',state)

    def test_previous_six_file_backup_restores_one_active_source(self):
        self.install('cliproxyapi',backup=False)
        backup = self.install('magpie')
        value = json.loads(backup.read_bytes())
        value['files'] = {name:value['files'][name] for name in legacy._PREVIOUS_FILES}
        legacy.commit_restore(legacy.prepare_restore(self.client,json.dumps(value)),backup_path=self.root/'undo.cproxybackup')
        state = json.loads((self.profile/legacy.STATE).read_bytes())
        self.assertEqual(set(state['sources']),{'cliproxyapi'})
        self.assertFalse((self.profile/legacy.codex_files('magpie')[1]).exists())

    def test_restore_original_bridge_rejects_conflicting_route_or_login_fields(self):
        backup = self.install()
        baseline = {name:(self.profile/name).read_bytes() for name in legacy.FILES if (self.profile/name).exists()}
        for field,value in (('profile','stale'),('openai_base_url','https://fixture.invalid/v1'),
                            ('forced_login_method','chatgpt')):
            with self.subTest(field=field):
                document = json.loads(backup.read_bytes())
                config = tomlkit.parse(base64.b64decode(document['files']['config.toml']['data']).decode())
                config[field] = value
                document['files']['config.toml']['data'] = base64.b64encode(tomlkit.dumps(config).encode()).decode()
                with self.assertRaises(ConfigError):
                    legacy.prepare_restore(self.client,json.dumps(document))
                self.assertEqual(baseline,{name:(self.profile/name).read_bytes() for name in baseline})

    def test_restore_original_bridge_rejects_invalid_catalog_before_writes(self):
        backup = self.install()
        document = json.loads(backup.read_bytes())
        document['files']['models.json']['data'] = base64.b64encode(b'not-json').decode()
        with self.assertRaises(ConfigError):
            legacy.prepare_restore(self.client,json.dumps(document))
        self.assertEqual(json.loads((self.profile/legacy.STATE).read_bytes())['active'],'magpie')

    def test_oversized_combined_source_state_is_rejected_before_writes(self):
        self.install("magpie", backup=False)
        payload = self.payload("cliproxyapi")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        # Each input remains valid while the combined state exceeds the bound.
        first = legacy.prepare_import(self.client, payload)
        limit = len(first.desired[legacy.STATE]["data"]) - 1
        self.assertGreater(limit, len(first.desired[legacy.OVERLAY]["data"]))
        with mock.patch.object(legacy, "MAX_LOCAL_BYTES", limit):
            with self.assertRaisesRegex(ConfigError, "大小限制"):
                legacy.prepare_import(self.client, payload)
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_import_removes_conflicting_top_level_route_fields(self):
        with (self.profile / "config.toml").open("ab") as stream:
            stream.write(b'\n')
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        config.update(openai_base_url="https://old.invalid/v1", model_catalog_url="https://old.invalid/models", profile="stale")
        (self.profile / "config.toml").write_text(tomlkit.dumps(config))
        self.install(backup=False)
        config = tomlkit.parse((self.profile / "config.toml").read_text())
        for name in ("openai_base_url", "model_catalog_url", "profile"):
            self.assertNotIn(name, config)

    def test_auth_and_service_files_are_protected_from_export(self):
        paths = legacy.protected_files(self.client)
        self.assertIn(self.profile / "auth.json", paths)
        self.assertIn(Path.home()/'.codex/.codex-api-shared-settings.lock',paths)
        self.assertTrue(all(p.is_absolute() for p in paths))

    def test_original_bridge_explicitly_disables_openai_auth(self):
        self.assertEqual(legacy.prepare_import(self.client, self.payload()).plan.accepted, ("one", "two"))
        for value in (True, "false", 0):
            with self.subTest(value=value):
                config = tomlkit.parse(self.original.decode())
                config["model_providers"]["magpie"]["requires_openai_auth"] = value
                (self.profile / "config.toml").write_text(tomlkit.dumps(config))
                with self.assertRaisesRegex(ConfigError, "原后台线路"):
                    legacy.prepare_import(self.client, self.payload())
        self.assertFalse((self.support / legacy.COMPAT).exists())
        self.assertEqual(self.service_events, [])

    def service(self, *, loaded=True, bootstrap_fail=False, kickstart_fail=False, crash=False):
        state = {"loaded": loaded, "starts": 0, "bootstraps": 0, "calls": []}
        def command(*args):
            state["calls"].append(args[0])
            code, output = 0, b""
            if args[0] == "print":
                code = 0 if state["loaded"] else 1
                identity = ("path = " + str(self.root / "owned.plist") + "\nprogram = " + str(Path(sys.executable).resolve())
                    + "\narguments = {\n" + str(Path(sys.executable).resolve()) + "\n" + str(self.support / "runtime.py") + "\n}\n").encode()
                output = identity + (b"state = running\npid = 321\n" if not (crash and state["starts"] == 1) else b"state = waiting\n")
            elif args[0] == "bootout":
                state["loaded"] = False
            elif args[0] == "bootstrap":
                state["bootstraps"] += 1
                code = int(bootstrap_fail and state["bootstraps"] == 1)
                state["loaded"] = not code
            elif args[0] == "kickstart":
                state["starts"] += 1
                code = int(kickstart_fail and state["starts"] == 1)
            return SimpleNamespace(returncode=code, stdout=output,
                                   stderr=b"Could not find service" if code and args[0] == "print" else b"")
        return state, command

    @contextmanager
    def real_pause(self, command):
        self.pause.stop()
        (self.root / "owned.plist").write_bytes(plistlib.dumps({"Label":legacy.SERVICE,
            "ProgramArguments":[str(Path(sys.executable).resolve()),str(self.support / "runtime.py")]}))
        ticks = itertools.count(0, .25)
        with mock.patch.object(legacy, "_service_plist", return_value=self.root / "owned.plist"), \
                mock.patch.object(legacy, "_sessions_idle", return_value=True), \
                mock.patch.object(legacy, "_launchctl", side_effect=command), \
                mock.patch.object(legacy.time, "sleep"), \
                mock.patch.object(legacy.time, "monotonic", side_effect=lambda: next(ticks)):
            yield

    def test_unloaded_service_refuses_first_install_without_starting_it(self):
        prepared = legacy.prepare_import(self.client, self.payload())
        state, command = self.service(loaded=False)
        with self.real_pause(command):
            with self.assertRaisesRegex(ConfigError, "尚未加载"):
                legacy.commit_import(prepared, backup=False)
        self.assertEqual(state["calls"], ["print"])
        self.assertEqual((self.support / "runtime.py").read_bytes(), RUNTIME)
        self.assertEqual((self.profile / "config.toml").read_bytes(), self.original)

    def test_body_error_keeps_original_error_after_successful_service_resume(self):
        _, command = self.service()
        with self.real_pause(command):
            with self.assertRaisesRegex(ConfigError, "specific commit error"):
                with legacy._paused_service(legacy._layout(self.launcher, self.profile)):
                    raise ConfigError("specific commit error")

    def test_foreign_loaded_service_path_program_or_arguments_never_gets_controlled(self):
        for field in ("path", "program", "arguments"):
            with self.subTest(field=field):
                state, real = self.service()
                def command(*args):
                    result = real(*args)
                    if args[0] == "print" and not result.returncode:
                        if field == "path":
                            result.stdout = result.stdout.replace(str(self.root / "owned.plist").encode(), b"foreign.plist")
                        elif field == "program":
                            result.stdout = result.stdout.replace(b"program = ", b"program = foreign-")
                        else:
                            result.stdout = result.stdout.replace(str(self.support / "runtime.py").encode(), b"foreign-runtime")
                    return result
                with self.real_pause(command), self.assertRaises(ConfigError):
                    with legacy._paused_service(legacy._layout(self.launcher, self.profile)):
                        self.fail("foreign job entered the lease")
                self.assertEqual(set(state["calls"]), {"print"})

    def test_loaded_identity_is_checked_again_immediately_before_bootout(self):
        state, real = self.service()
        prints = 0
        def command(*args):
            nonlocal prints
            result = real(*args)
            if args[0] == "print":
                prints += 1
                if prints > 1:
                    result.stdout = result.stdout.replace(b"program = ", b"program = foreign-")
            return result
        with self.real_pause(command), self.assertRaises(ConfigError):
            with legacy._paused_service(legacy._layout(self.launcher, self.profile)):
                self.fail("drifted job entered the lease")
        self.assertEqual(set(state["calls"]), {"print"})

    def test_definition_changed_during_loaded_probe_is_rejected_before_any_control(self):
        state, real = self.service()
        def command(*args):
            result = real(*args)
            if args[0] == "print":
                path = self.root / "owned.plist"
                path.chmod(0o600 if path.stat().st_mode & 0o777 != 0o600 else 0o640)
            return result
        with self.real_pause(command), self.assertRaises(ConfigError):
            with legacy._paused_service(legacy._layout(self.launcher, self.profile)):
                self.fail("probe used a changed definition")
        self.assertEqual(set(state["calls"]), {"print"})

    def test_bootstrap_identity_drift_is_rejected_before_kickstart(self):
        state, real = self.service()
        def command(*args):
            result = real(*args)
            if args[0] == "print" and state["bootstraps"]:
                result.stdout = result.stdout.replace(b"program = ", b"program = foreign-")
            return result
        with self.real_pause(command), self.assertRaises(ConfigError):
            with legacy._paused_service(legacy._layout(self.launcher, self.profile)):
                pass
        self.assertEqual([name for name in state["calls"] if name != "print"], ["bootout", "bootstrap"])

    def test_paused_definition_mode_drift_is_not_used_to_restart_a_job(self):
        state, command = self.service()
        with self.real_pause(command), self.assertRaises(ConfigError):
            with legacy._paused_service(legacy._layout(self.launcher, self.profile)):
                path = self.root / "owned.plist"
                path.chmod(0o600 if path.stat().st_mode & 0o777 != 0o600 else 0o640)
        self.assertEqual([name for name in state["calls"] if name != "print"], ["bootout"])

    def test_successful_import_restores_only_its_verified_job(self):
        state, command = self.service()
        prepared = legacy.prepare_import(self.client, self.payload())
        with self.real_pause(command):
            legacy.commit_import(prepared, backup=False)
        self.assertEqual([name for name in state["calls"] if name != "print"], ["bootout", "bootstrap", "kickstart"])
        self.assertTrue(state["loaded"])

    def test_failed_new_service_is_rolled_back_and_original_service_verified(self):
        for failure in ("bootstrap_fail", "kickstart_fail", "crash"):
            with self.subTest(failure=failure):
                prepared = legacy.prepare_import(self.client, self.payload())
                state, command = self.service(**{failure: True})
                with self.real_pause(command):
                    with self.assertRaisesRegex(ConfigError, "撤回并恢复"):
                        legacy.commit_import(prepared, backup=False)
                self.assertEqual((self.profile / "config.toml").read_bytes(), self.original)
                self.assertEqual((self.support / "runtime.py").read_bytes(), RUNTIME)
                self.assertFalse((self.support / legacy.HOOK).exists())
                self.assertTrue(state["loaded"])

    def test_windows_never_claims_legacy_entry(self):
        with mock.patch.object(legacy.os, "name", "nt"):
            self.assertFalse(legacy.supported(self.launcher, self.profile))

    def test_unknown_script_never_installs_or_pauses_service(self):
        (self.support / "runtime.py").write_bytes(RUNTIME + b"# user change\n")
        self.assertFalse(legacy.supported(self.launcher, self.profile))
        with self.assertRaises(ConfigError):
            legacy.prepare_import(self.client, self.payload())
        self.assertEqual(self.service_events, [])

    def test_modified_owned_hook_is_not_trusted(self):
        self.install(backup=False)
        (self.support / legacy.HOOK).write_text("raise RuntimeError('untrusted')")
        self.assertFalse(legacy.supported(self.launcher, self.profile))
        with self.assertRaises(ConfigError):
            legacy.prepare_import(self.client, self.payload())

    def test_prepare_commit_cas_preserves_concurrent_profile_edit(self):
        prepared = legacy.prepare_import(self.client, self.payload())
        (self.profile / "config.toml").write_bytes(self.original + b"# user edit\n")
        with self.assertRaises(ConfigError):
            legacy.commit_import(prepared, backup=False)
        self.assertTrue((self.profile / "config.toml").read_bytes().endswith(b"# user edit\n"))
        self.assertEqual((self.support / "runtime.py").read_bytes(), RUNTIME)
        self.assertFalse((self.support / legacy.COMPAT).exists())
        self.assertEqual(self.service_events, ["pause", "resume"])

    @contextmanager
    def held_profile_lock(self, release_after=None):
        acquired, release = threading.Event(), threading.Event()
        def hold():
            with legacy._hook()["profile_lock"](self.profile):
                acquired.set()
                release.wait(6)
        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(acquired.wait(1))
        timer = threading.Timer(release_after, release.set) if release_after is not None else None
        if timer:
            timer.start()
        try:
            yield
        finally:
            release.set()
            if timer:
                timer.cancel()
                timer.join()
            thread.join(1)
            self.assertFalse(thread.is_alive())

    def test_prepare_waits_for_short_projection_lock_without_writing_config(self):
        with self.held_profile_lock(.05):
            before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
            started = time.monotonic()
            prepared = legacy.prepare_import(self.client, self.payload())
            self.assertGreaterEqual(time.monotonic() - started, .025)
            self.assertEqual(prepared.plan.accepted, ("one", "two"))
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.assertEqual(self.service_events, [])

    def test_long_projection_lock_has_bounded_read_timeout_and_releases_attempts(self):
        with self.held_profile_lock():
            started = time.monotonic()
            with self.assertRaisesRegex(ConfigError, "正在更新目录"):
                legacy.prepare_import(self.client, self.payload())
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 2.5)
            self.assertLess(elapsed, 3.75)
        with legacy._profile_lock(self.profile):
            pass
        self.assertEqual(self.service_events, [])

    def test_prepare_waits_through_observed_desktop_projection_duration(self):
        with self.held_profile_lock(.7):
            before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
            started = time.monotonic()
            prepared = legacy.prepare_import(self.client, self.payload())
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertEqual(prepared.plan.accepted, ("one", "two"))
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.assertEqual(self.service_events, [])

    def test_prepare_waits_through_longer_desktop_projection_without_writes(self):
        with self.held_profile_lock(1.2):
            before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
            prepared = legacy.prepare_import(self.client, self.payload())
            self.assertEqual(prepared.plan.accepted, ("one", "two"))
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.assertEqual(self.service_events, [])

    def test_commit_waits_for_short_projection_lock_and_context_errors_release_it(self):
        self.install(backup=False)
        prepared = legacy.prepare_import(self.client, self.payload("cliproxyapi"))
        with self.held_profile_lock(.05):
            legacy.commit_import(prepared, backup=False)
        self.assertEqual(json.loads((self.profile / legacy.OVERLAY).read_bytes())["source"], "cliproxyapi")
        with self.assertRaisesRegex(RuntimeError, "body error"):
            with legacy._profile_lock(self.profile):
                raise RuntimeError("body error")
        with legacy._hook()["profile_lock"](self.profile, blocking=False):
            pass

    def test_failed_profile_commit_rolls_back_the_compatibility_install(self):
        prepared = legacy.prepare_import(self.client, self.payload())
        real_commit = legacy._commit
        def fail(directory, *args, **kwargs):
            if directory == self.profile:
                raise ConfigError("synthetic write failure")
            return real_commit(directory, *args, **kwargs)
        with mock.patch.object(legacy, "_commit", side_effect=fail):
            with self.assertRaises(ConfigError):
                legacy.commit_import(prepared, backup=False)
        self.assertEqual((self.support / "runtime.py").read_bytes(), RUNTIME)
        self.assertEqual((self.support / "profile_sync.py").read_bytes(), SYNC)
        self.assertFalse((self.support / legacy.HOOK).exists())
        self.assertFalse((self.support / legacy.COMPAT).exists())
        self.assertEqual((self.profile / "config.toml").read_bytes(), self.original)

    def test_foreign_backup_and_executable_auth_reference_are_refused(self):
        backup = self.install()
        foreign = json.loads(backup.read_bytes())
        foreign["directory"] = str(self.root / "other")
        with self.assertRaises(ConfigError):
            legacy.prepare_restore(self.client, json.dumps(foreign))
        overlay = json.loads((self.profile / legacy.OVERLAY).read_bytes())
        overlay["provider_definition"]["auth"] = {"command": "untrusted", "args": []}
        (self.profile / legacy.OVERLAY).write_text(json.dumps(overlay))
        with self.assertRaises(ConfigError):
            legacy.validate(self.client)

    def test_preview_hides_secrets_and_oauth_is_explicitly_inapplicable(self):
        text = legacy.preview(self.client, self.payload())
        self.assertNotIn("synthetic-magpie", text)
        self.assertNotIn("fixture.invalid", text)
        with self.assertRaisesRegex(ConfigError, "OAuth"):
            legacy.validate_login(self.client, "oauth")

    def test_patched_isolation_covers_new_thread_and_all_private_routes(self):
        patched = legacy._patched({"runtime.py": RUNTIME, "profile_sync.py": SYNC})
        import types,sys
        helper = types.ModuleType("cliproxyapi_legacy_hook")
        helper.__dict__.update(legacy._hook())
        with mock.patch.dict(sys.modules, {"cliproxyapi_legacy_hook": helper}):
            namespace = {}
            exec(compile(patched["profile_sync.py"], "synthetic-sync", "exec"), namespace)
        private = namespace["_isolated"]
        for path in [("model_provider",), ("model_providers", "magpie"), ("openai_base_url",),
                     ("models", "new_thread", "model"), ("models", "new_thread", "reasoning_effort")]:
            self.assertTrue(private(path))
        self.assertFalse(private(("models", "new_thread", "show_picker")))
        for replacement in (namespace["_MISSING"], "changed", {}):
            document = {"models": {"new_thread": {"model": "api-choice", "reasoning_effort": "high", "show_picker": True}, "common": True}}
            namespace["_replace_common"](document, "models", replacement, ("models",))
            self.assertEqual(document["models"], {"new_thread": {"model": "api-choice", "reasoning_effort": "high"}})


@unittest.skipIf(os.name == "nt", "deployed macOS hook uses fcntl")
class HookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.profile = Path(self.temp.name).resolve()
        self.hook = legacy._hook()
        (self.profile / "config.toml").write_text('model="two"\nmodel_reasoning_effort="high"\n')
        (self.profile / "magpie-config.key").write_text("synthetic-client")
        self.value = {"owner": legacy.OWNER, "version": 1, "source": "magpie",
            "provider_definition": {"name": "Magpie", "base_url": "https://fixture.invalid/v1", "wire_api": "responses",
                "auth": {"command": "/bin/cat", "args": [str(self.profile / "magpie-config.key")]}},
            "catalog": {"models": [{"slug": "one"}, {"slug": "two"}]}, "model": "one", "model_settings": {"model_reasoning_effort": "low"}}

    def tearDown(self):
        self.temp.cleanup()

    def shared(self):
        profile = self.profile
        class Shared:
            provider_definition = {"name": "old"}
            def update_catalog(self, catalog):
                (profile / "models.json").write_text(json.dumps(catalog))
            setup_initial = update_catalog
            def sync_once(self):
                return {"status": "ok"}
        return Shared()

    def test_overlay_survives_sixty_second_refresh_without_resetting_native_choice(self):
        (self.profile / legacy.OVERLAY).write_text(json.dumps(self.value))
        shared = self.shared()
        stop = mock.Mock()
        stop.is_set.side_effect = [False, False, False, True]
        loader = mock.Mock(side_effect=AssertionError("old gateway must not overwrite overlay"))
        status = {}
        with mock.patch('time.monotonic', side_effect=[0, 61, 122]):
            self.hook["Overlay"](self.profile, self.profile, {"name": "old"}).run(shared, status, stop, loader)
        self.assertEqual(shared.provider_definition, self.value["provider_definition"])
        self.assertEqual(status["model_count"], 2)
        self.assertTrue(status["profile_ready"])
        self.assertEqual(tomlkit.parse((self.profile / "config.toml").read_text())["model"], "two")
        self.assertEqual(tomlkit.parse((self.profile / "config.toml").read_text())["model_reasoning_effort"], "high")
        loader.assert_not_called()

    def test_removing_overlay_restores_constructor_provider_and_forces_old_catalog(self):
        path = self.profile / legacy.OVERLAY
        path.write_text(json.dumps(self.value))
        shared = self.shared()
        stop = mock.Mock()
        stop.is_set.side_effect = [False, False, True]
        stop.wait.side_effect = lambda _: path.unlink(missing_ok=True)
        loader = mock.Mock(return_value={"models": [{"slug": "old"}]})
        status = {}
        self.hook["Overlay"](self.profile, self.profile, {"name": "old"}).run(shared, status, stop, loader)
        self.assertEqual(shared.provider_definition, {"name": "old"})
        loader.assert_called_once()
        self.assertEqual(status["model_count"], 1)

    def test_invalid_overlay_never_falls_back_and_overwrites_imported_directory(self):
        (self.profile / legacy.OVERLAY).write_text('{"owner":"unknown"}')
        (self.profile / "models.json").write_text('{"models":[{"slug":"keep"}]}')
        stop = mock.Mock()
        stop.is_set.side_effect = [False, True]
        loader = mock.Mock()
        status = {}
        self.hook["Overlay"](self.profile, self.profile, {}).run(self.shared(), status, stop, loader)
        loader.assert_not_called()
        self.assertFalse(status["profile_ready"])
        self.assertEqual(json.loads((self.profile / "models.json").read_text())["models"], [{"slug": "keep"}])

    def test_profile_flock_excludes_simultaneous_projection_and_import(self):
        with self.hook["profile_lock"](self.profile):
            with self.assertRaises(BlockingIOError):
                with self.hook["profile_lock"](self.profile, blocking=False):
                    self.fail("concurrent projection")

    def test_model_settings_are_a_typed_whitelist_even_without_effort_metadata(self):
        for settings in ({"approval_policy": "never"}, {"model_provider": "untrusted"},
                         {"model_providers": {}}, {"mcp_servers": {}}, {"model_context_window": True},
                         {"model_context_window": -1}, {"model_reasoning_effort": "invented"}):
            with self.subTest(settings=settings):
                value = deepcopy(self.value)
                value["model_settings"] = settings
                with self.assertRaises(ValueError):
                    self.hook["validate_overlay"](value, self.profile)

    def test_http_is_only_allowed_for_magpie_loopback_and_url_controls_are_rejected(self):
        for source, address, valid in (("magpie", "http://127.0.0.1:43210/v1", True),
                ("cliproxyapi", "http://127.0.0.1:43210/v1", False),
                ("magpie", "http://fixture.invalid/v1", False),
                ("magpie", "https://fixture.invalid/v1?query=bad", False),
                ("magpie", "https://fixture.invalid/v1#bad", False),
                ("magpie", "https://name@fixture.invalid/v1", False),
                ("magpie", "https://fixture.invalid/\nv1", False)):
            with self.subTest(source=source, valid=valid):
                value = deepcopy(self.value)
                value["source"] = source
                value["provider_definition"]["base_url"] = address
                value["provider_definition"]["auth"]["args"] = [str(self.profile / legacy.codex_files(source)[1])]
                if valid:
                    self.hook["validate_overlay"](value, self.profile)
                else:
                    with self.assertRaises(ValueError):
                        self.hook["validate_overlay"](value, self.profile)


if __name__ == "__main__":
    unittest.main()
