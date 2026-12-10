"""Owned launcher icons never modify client data or user-supplied artwork."""
import os
from pathlib import Path
import plistlib
import unittest
from unittest import mock

from cliproxy_config import codex_api as api
from cliproxy_config.crypto import ConfigError
import test_codex_api as fixtures


@unittest.skipIf(os.name == 'nt', 'macOS bundle fixtures')
class MacLauncherIconTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CodexAPITests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.application = self.fixture.app()
        self.info = self.application/'Contents/Info.plist'
        self.icon = self.application/'Contents/Resources/Official.icns'
        self.raw_icon = b'icns\x00\x00\x00\x10fixture'
        self.icon.write_bytes(self.raw_icon)
        value = plistlib.loads(self.info.read_bytes())
        value['CFBundleIconFile'] = 'Official'
        self.info.write_bytes(plistlib.dumps(value))

    def create(self):
        return self.fixture.create(application=self.application,new_instance=True)

    @staticmethod
    def tree(directory):
        return {str(path.relative_to(directory)): path.read_bytes()
                for path in directory.rglob('*') if path.is_file() and not path.is_symlink()}

    def test_created_bundle_declares_copied_official_icon_without_registering_fixture(self):
        with mock.patch('cliproxy_config.launcher_registration.register_macos_app',side_effect=AssertionError('no real registration')):
            client = self.create()
        value = plistlib.loads((client.launcher/'Contents/Info.plist').read_bytes())
        self.assertEqual(value['CFBundleIconFile'],api._API_ICON)
        self.assertEqual((client.launcher/'Contents/Resources'/api._API_ICON).read_bytes(),self.raw_icon)
        self.assertEqual(self.icon.read_bytes(),self.raw_icon)
        self.assertIn(client.launcher/'Contents/Resources'/api._API_ICON,api.api_protected_files(client))

    def test_existing_missing_icon_is_filled_with_profile_and_manifest_unchanged(self):
        client = self.create()
        path = client.launcher/'Contents/Info.plist'
        value = plistlib.loads(path.read_bytes());value.pop('CFBundleIconFile');path.write_bytes(plistlib.dumps(value))
        (client.launcher/'Contents/Resources'/api._API_ICON).unlink()
        before = self.tree(client.directory);manifest = client.manifest.read_bytes()
        api._add_owned_mac_icon(client)
        self.assertEqual(before,self.tree(client.directory))
        self.assertEqual(manifest,client.manifest.read_bytes())
        self.assertEqual(plistlib.loads(path.read_bytes())['CFBundleIconFile'],api._API_ICON)

    def test_custom_icon_and_unclaimed_icon_file_are_not_overwritten(self):
        client = self.create();path = client.launcher/'Contents/Info.plist'
        value = plistlib.loads(path.read_bytes());value['CFBundleIconFile']='Custom.icns'
        path.write_bytes(plistlib.dumps(value));before = self.tree(client.launcher)
        api._add_owned_mac_icon(client)
        self.assertEqual(before,self.tree(client.launcher))
        value.pop('CFBundleIconFile');path.write_bytes(plistlib.dumps(value));before = self.tree(client.launcher)
        api._add_owned_mac_icon(client)
        self.assertEqual(before,self.tree(client.launcher))

    def test_icon_metadata_write_failure_rolls_back_only_the_new_icon(self):
        client = self.create();path = client.launcher/'Contents/Info.plist'
        value = plistlib.loads(path.read_bytes());value.pop('CFBundleIconFile');path.write_bytes(plistlib.dumps(value))
        icon = client.launcher/'Contents/Resources'/api._API_ICON;icon.unlink()
        before = path.read_bytes();profile = self.tree(client.directory)
        with mock.patch.object(api,'_replace_owned',side_effect=ConfigError('fixture failure')):
            with self.assertRaises(ConfigError):api._add_owned_mac_icon(client)
        self.assertEqual(path.read_bytes(),before)
        self.assertFalse(icon.exists())
        self.assertEqual(profile,self.tree(client.directory))

    def test_invalid_or_external_source_icon_is_ignored(self):
        for value in ('../Official.icns','/Official.icns'):
            with self.subTest(value=value):
                info=plistlib.loads(self.info.read_bytes());info['CFBundleIconFile']=value
                self.info.write_bytes(plistlib.dumps(info))
                self.assertIsNone(api._mac_icon_bytes(self.application))
        info['CFBundleIconFile']='Official';self.info.write_bytes(plistlib.dumps(info))
        self.icon.write_bytes(b'not-an-icon')
        self.assertIsNone(api._mac_icon_bytes(self.application))

    def test_replaced_unknown_application_is_not_given_an_icon(self):
        client = self.create();path = client.launcher/'Contents/Info.plist'
        value = plistlib.loads(path.read_bytes());value.pop('CFBundleIconFile')
        value['CFBundleIdentifier'] = 'unrelated.fixture.app'
        path.write_bytes(plistlib.dumps(value))
        (client.launcher/'Contents/Resources'/api._API_ICON).unlink()
        before = self.tree(client.launcher)
        with self.assertRaises(ConfigError):api._add_owned_mac_icon(client)
        self.assertEqual(before,self.tree(client.launcher))
