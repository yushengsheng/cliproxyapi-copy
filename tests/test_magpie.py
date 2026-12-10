import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from cliproxy_config.browser import BrowserUnavailable, _capture_state, browser_main, read_builtin, read_native
from cliproxy_config.crypto import ConfigError
from cliproxy_config.gateway import (_request, fetch_models, magpie_url, make_connection,
                                     open_magpie_login, read_magpie, test_model)
from cliproxy_config.magpie import api_address, capture_script
from model_fixtures import model_row


class MagpieGatewayTests(unittest.TestCase):
    def test_pages_and_explicit_api_addresses_only_allow_https_or_explicit_loopback(self):
        self.assertEqual(magpie_url('http://127.0.0.1:51595'), 'http://127.0.0.1:51595/')
        self.assertEqual(magpie_url('https://fixture.invalid/proxy/'), 'https://fixture.invalid/proxy/')
        self.assertEqual(api_address('http://[::1]:3425'), 'http://[::1]:3425/v1')
        self.assertEqual(api_address('https://fixture.invalid/proxy/v1/'), 'https://fixture.invalid/proxy/v1')
        for value in ('http://fixture.invalid/', 'http://127.0.0.1.attacker.invalid',
                      'http://user@127.0.0.1:3425', 'https://fixture.invalid/?k=private',
                      'http://127.0.0.1:0/', 'https://fixture.invalid/\nprivate'):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                magpie_url(value)

    def test_explicit_gateway_and_client_key_skip_management_login(self):
        with mock.patch('cliproxy_config.gateway.fetch_models', return_value=({'id': 'model'},)) as fetch, \
             mock.patch('cliproxy_config.browser.read_builtin') as browser:
            gateway = read_magpie('http://127.0.0.1:51595', '内置登录窗口',
                                  base_url='https://fixture.invalid/proxy', api_key='fixture-client')
        fetch.assert_called_once_with('https://fixture.invalid/proxy/v1', 'fixture-client', source='magpie')
        browser.assert_not_called()
        self.assertEqual(gateway.source, 'magpie')
        self.assertNotIn('fixture-client', repr(gateway))

    def test_remote_management_proxy_does_not_turn_remote_loopback_into_local_gateway(self):
        for base in ('', 'http://127.0.0.1:3425/v1'):
            with self.subTest(base=base), \
                 mock.patch('cliproxy_config.browser.read_builtin', return_value={
                     'keys': ['fixture-client'], 'base_url': base}), \
                 mock.patch('cliproxy_config.gateway.fetch_models') as fetch:
                with self.assertRaisesRegex(ConfigError, 'API 基础地址'):
                    read_magpie('http://127.0.0.1:51595/', '内置登录窗口')
                fetch.assert_not_called()

    def test_captured_public_gateway_and_key_are_used_together(self):
        with mock.patch('cliproxy_config.browser.read_builtin', return_value={
                'keys': ['fixture-client', 'fixture-client'], 'base_url': 'https://fixture.invalid/v1'}) as browser, \
             mock.patch('cliproxy_config.gateway.fetch_models', return_value=({'id': 'model'},)):
            result = read_magpie('http://127.0.0.1:51595/', '内置登录窗口')
        self.assertEqual(result.keys, ('fixture-client',))
        self.assertEqual(result.base_url, 'https://fixture.invalid/v1')
        self.assertTrue(browser.call_args.kwargs['need_base'])
        self.assertTrue(browser.call_args.kwargs['need_key'])

    def test_partial_explicit_inputs_and_native_browser_handoff(self):
        with mock.patch('cliproxy_config.browser.read_native', return_value={'keys': ['fixture-client']}) as browser, \
             mock.patch('cliproxy_config.gateway.fetch_models', return_value=({'id': 'model'},)):
            result = read_magpie('http://127.0.0.1:51595/', 'Chrome', base_url='https://fixture.invalid')
        self.assertFalse(browser.call_args.kwargs['need_base'])
        self.assertEqual(result.source, 'magpie')
        with mock.patch('cliproxy_config.browser.read_native', side_effect=BrowserUnavailable('fallback')), \
             mock.patch('cliproxy_config.browser.read_builtin') as builtin, self.assertRaises(BrowserUnavailable):
            read_magpie('http://127.0.0.1:51595/', 'Chrome', base_url='https://fixture.invalid')
        builtin.assert_not_called()
        with mock.patch('cliproxy_config.browser.read_builtin', return_value={
                'keys': [], 'base_url': 'https://fixture.invalid'}), \
             mock.patch('cliproxy_config.gateway.fetch_models', return_value=({'id': 'model'},)):
            result = read_magpie('http://127.0.0.1:51595/', '内置登录窗口', api_key='fixture-explicit')
            self.assertEqual(result.keys, ('fixture-explicit',))

    def test_missing_and_masked_client_keys_have_actionable_safe_errors(self):
        for keys in ([], ['sk-magpie-key-…masked'], ['***'], ['bad\nkey']):
            with self.subTest(keys=keys), mock.patch('cliproxy_config.browser.read_builtin',
                    return_value={'keys': keys}), mock.patch('cliproxy_config.gateway.fetch_models') as fetch:
                with self.assertRaisesRegex(ConfigError, '普通客户端'):
                    read_magpie('http://127.0.0.1:51595/', '内置登录窗口', base_url='https://fixture.invalid')
                fetch.assert_not_called()

    def test_empty_or_denied_keys_are_skipped_and_largest_actual_directory_stays_with_its_key(self):
        one, most = ({'id': 'account-a/model'},), ({'id': 'account-b/model-a'}, {'id': 'account-b/model-b'})
        with mock.patch('cliproxy_config.browser.read_builtin', return_value={
                'keys': ['empty', 'denied', 'one', 'most']}), \
             mock.patch('cliproxy_config.gateway.fetch_models', side_effect=[
                (), ConfigError('HTTP 403：fixed denial'), one, most]) as fetch:
            gateway = read_magpie('https://fixture.invalid/magpie/admin/', '内置登录窗口',
                                  base_url='https://fixture.invalid/magpie/v1')
        self.assertEqual(gateway.keys, ('most', 'one'))
        self.assertEqual(gateway.models, most)
        self.assertNotIn(one[0], gateway.models)
        self.assertEqual([call.args[1] for call in fetch.call_args_list], ['empty', 'denied', 'one', 'most'])

    def test_all_empty_or_unauthorized_keys_report_only_a_fixed_scope_explanation(self):
        for results in ([(), (), (), ()], [ConfigError('HTTP 401：private-one'),
                ConfigError('HTTP 403：private-two'), (), ()]):
            with self.subTest(kind=type(results[0]).__name__), \
                 mock.patch('cliproxy_config.browser.read_builtin', return_value={'keys': ['a', 'b', 'c', 'd']}), \
                 mock.patch('cliproxy_config.gateway.fetch_models', side_effect=results):
                with self.assertRaisesRegex(ConfigError, '模型、账号范围') as raised:
                    read_magpie('https://fixture.invalid/', '内置登录窗口', base_url='https://fixture.invalid/v1')
                self.assertNotIn('private-', str(raised.exception))

    def test_explicit_key_never_falls_back_to_other_browser_authorizations(self):
        with mock.patch('cliproxy_config.browser.read_builtin', return_value={
                'keys': ['other-client'], 'base_url': 'https://fixture.invalid/v1'}) as browser, \
             mock.patch('cliproxy_config.gateway.fetch_models', return_value=()) as fetch:
            with self.assertRaisesRegex(ConfigError, '均未返回'):
                read_magpie('https://fixture.invalid/', '内置登录窗口', api_key='explicit-client')
        self.assertFalse(browser.call_args.kwargs['need_key'])
        fetch.assert_called_once_with('https://fixture.invalid/v1', 'explicit-client', source='magpie')

    def test_browser_candidates_and_directory_reads_are_bounded_to_eight(self):
        with mock.patch('cliproxy_config.browser.read_builtin', return_value={
                'keys': [f'client-{index}' for index in range(20)]}), \
             mock.patch('cliproxy_config.gateway.fetch_models', return_value=({'id': 'scoped/model'},)) as fetch:
            gateway = read_magpie('https://fixture.invalid/', '内置登录窗口', base_url='https://fixture.invalid/v1')
        self.assertEqual(fetch.call_count, 8)
        self.assertEqual(gateway.keys, tuple(f'client-{index}' for index in range(8)))

    def test_empty_catalog_is_a_valid_empty_scope_and_does_not_request_native_capabilities(self):
        with mock.patch('cliproxy_config.gateway._request', return_value={'data': []}) as request:
            self.assertEqual(fetch_models('https://fixture.invalid/v1', 'scoped-client', source='magpie'), ())
        self.assertEqual(request.call_count, 1)

    def test_all_enabled_dialogue_models_are_retained_and_native_capabilities_are_merged_by_id(self):
        native = model_row('claude/claude-fixture')['codex']
        listing = [{'id': 'claude/claude-fixture', 'owned_by': 'claude'},
                   {'id': 'gemini/gemini-fixture', 'owned_by': 'gemini'},
                   {'id': 'custom/qwen-fixture', 'owned_by': 'custom'}]
        with mock.patch('cliproxy_config.gateway._request', side_effect=[
                {'data': listing}, {'models': [native]}]) as request:
            result = fetch_models('https://fixture.invalid/v1', 'fixture-key', source='magpie')
        self.assertEqual([row['id'] for row in result], sorted(row['id'] for row in listing))
        self.assertEqual(result[0]['codex'], native)
        self.assertNotIn('codex', result[1])
        self.assertEqual(request.call_args_list[1].args[2], '/codex/models?client_version=0.166.0')

    def test_ordinary_catalog_real_capabilities_cover_models_hidden_from_existing_codex_picker(self):
        from cliproxy_config.agents import prepare_import
        listing = [{'id': 'claude/a', 'context_window': 200000, 'supported_reasoning_levels': []},
                   {'id': 'gemini/b', 'context_window': 1000000,
                    'supported_reasoning_levels': [{'effort': 'high'}], 'default_reasoning_level': 'high',
                    'modalities': ['text', 'image']},
                   {'id': 'custom/c', 'context_window': 128000, 'reasoning_levels': ['low', 'high']}]
        with mock.patch('cliproxy_config.gateway._request', side_effect=[
                {'data': listing}, {'models': [{'slug': 'claude/a', 'context_window': 200000,
                    'supported_reasoning_levels': [], 'base_instructions': 'fixture instructions'}]}]):
            result = fetch_models('http://127.0.0.1:3425/v1', 'fixture-client', source='magpie')
        payload = make_connection('http://127.0.0.1:3425/v1', 'fixture-client', result,
                                  'gemini/b', source='magpie')
        plan = prepare_import('codex', payload)
        self.assertEqual(set(plan.accepted), {'claude/a', 'gemini/b', 'custom/c'})
        self.assertFalse(plan.skipped)
        self.assertEqual(result[0]['codex']['base_instructions'], 'fixture instructions')
        self.assertEqual(result[2]['codex']['input_modalities'], ['text', 'image'])
        self.assertEqual(payload['catalog']['models'][2]['context_window'], 1000000)
        self.assertEqual(payload['model_settings']['model_reasoning_effort'], 'high')

    def test_missing_native_catalog_does_not_invent_context_or_reasoning(self):
        with mock.patch('cliproxy_config.gateway._request', side_effect=[
                {'data': [{'id': 'custom/model', 'private': 'must-not-migrate'}]}, {}]):
            result = fetch_models('https://fixture.invalid/v1', 'fixture-key', source='magpie')
        payload = make_connection('https://fixture.invalid/v1', 'fixture-key', result,
                                  'custom/model', require_capabilities=False, source='magpie')
        self.assertEqual(payload['source'], 'magpie')
        self.assertEqual(payload['catalog']['models'], [{'slug': 'custom/model'}])
        with self.assertRaises(ConfigError):
            make_connection('https://fixture.invalid/v1', 'fixture-key', result,
                            'custom/model', source='magpie')

    def test_ordinary_capabilities_include_codex_client_coding_tools_without_claiming_remote_features(self):
        listing = [{'id': 'synthetic/non-gpt', 'context_window': 123456,
                    'supported_reasoning_levels': [{'effort': 'high'}]}]
        with mock.patch('cliproxy_config.gateway._request', side_effect=[{'data': listing}, {}]):
            models = fetch_models('https://fixture.invalid/v1', 'fixture-key', source='magpie')
        row = models[0]['codex']
        self.assertEqual(row['context_window'], 123456)
        self.assertEqual(row['supported_reasoning_levels'], [{'effort': 'high', 'description': 'high'}])
        self.assertEqual(row['display_name'], listing[0]['id'])
        self.assertEqual(row['base_instructions'], 'You are a coding assistant.')
        self.assertEqual(row['shell_type'], 'unified_exec')
        self.assertEqual(row['experimental_supported_tools'], [])
        self.assertFalse(row['support_verbosity'])
        self.assertEqual(row['visibility'], 'list')
        self.assertTrue(row['supported_in_api'])
        self.assertEqual(row['priority'], 0)
        self.assertEqual(row['truncation_policy'], {'mode': 'tokens', 'limit': 10000})
        self.assertNotIn('input_modalities', row)
        self.assertEqual(row['apply_patch_tool_type'], 'freeform')
        self.assertNotIn('supports_parallel_tool_calls', row)
        self.assertNotIn('supports_search_tool', row)
        self.assertNotIn('default_reasoning_level', row)
        self.assertNotIn('description', listing[0]['supported_reasoning_levels'][0])

    def test_explicit_disabled_client_tools_are_never_enabled_by_fallback(self):
        listing = [{'id': 'custom/no-tools', 'context_window': 100000,
                    'supported_reasoning_levels': [], 'shell_type': 'disabled',
                    'apply_patch_tool_type': None, 'base_instructions': ''}]
        with mock.patch('cliproxy_config.gateway._request', side_effect=[{'data': listing}, {}]):
            models = fetch_models('https://fixture.invalid/v1', 'fixture-key', source='magpie')
        row = models[0]['codex']
        self.assertEqual(row['shell_type'], 'disabled')
        self.assertIsNone(row['apply_patch_tool_type'])
        self.assertEqual(row['base_instructions'], '')

    def test_ordinary_authoritative_client_metadata_and_native_rows_are_preserved(self):
        native = model_row('native/complete')['codex']
        fields = {'display_name': 'Server model', 'shell_type': 'shell_command',
                  'visibility': 'hide', 'supported_in_api': False, 'priority': 17,
                  'support_verbosity': True, 'truncation_policy': {'mode': 'bytes', 'limit': 2345},
                  'experimental_supported_tools': ['server-tool'],
                  'model_messages': {'instructions_template': 'Server instructions'},
                  'apply_patch_tool_type': 'freeform', 'input_modalities': ['text']}
        listing = [{'id': 'native/complete'}, {'id': 'other/custom', 'context_window': 200000,
                    'supported_reasoning_levels': [], **fields}]
        with mock.patch('cliproxy_config.gateway._request', side_effect=[{'data': listing}, {'models': [native]}]):
            models = fetch_models('https://fixture.invalid/v1', 'fixture-key', source='magpie')
        self.assertEqual(models[0]['codex'], native)
        row = models[1]['codex']
        for field, value in fields.items():
            self.assertEqual(row[field], value)
        self.assertNotIn('base_instructions', row)

    def test_bad_or_duplicate_native_catalog_is_rejected(self):
        for native in ({}, [{'slug': 'x'}, {'slug': 'x'}], [None]):
            with self.subTest(native=native), mock.patch('cliproxy_config.gateway._request', side_effect=[
                    {'data': [{'id': 'custom/model'}]}, {'models': native}]), self.assertRaises(ConfigError):
                fetch_models('https://fixture.invalid/v1', 'key', source='magpie')

    def test_browser_results_only_transfer_client_keys_and_validated_api_address(self):
        result = _capture_state({'status': 'ok', 'keys': ['fixture-client'],
            'base_url': 'https://fixture.invalid', 'managementKey': 'fixture-management',
            'accounts': [{'token': 'fixture-oauth'}], 'cookie': 'fixture-cookie'}, source='magpie')
        self.assertEqual(result, {'status': 'ok', 'keys': ['fixture-client'],
                                  'base_url': 'https://fixture.invalid/v1'})
        self.assertEqual(_capture_state({'status': 'ok', 'keys': [], 'base_url': 'https://user@fixture.invalid'},
                                       source='magpie'), {'status': 'ok', 'keys': []})

    def test_loopback_transport_is_only_enabled_for_explicit_magpie_calls(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"data":[]}'
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch('cliproxy_config.gateway.urllib.request.build_opener', return_value=opener) as build:
            with self.assertRaises(ConfigError):
                _request('http://127.0.0.1:3425/v1', 'fixture-client', '/models')
            build.assert_not_called()
            _request('http://127.0.0.1:3425/v1', 'fixture-client', '/models', allow_loopback=True)
        proxy = build.call_args.args[0]
        self.assertEqual(proxy.proxies, {})
        payload = make_connection('http://127.0.0.1:3425/v1', 'fixture-client', [model_row('custom/model')],
                                  'custom/model', source='magpie')
        with mock.patch('cliproxy_config.gateway._request', return_value={'status': 'completed',
                'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'OK'}]}]}) as request:
            test_model(payload, 'responses')
        self.assertTrue(request.call_args.kwargs['allow_loopback'])


class MagpieBrowserLifecycleTests(unittest.TestCase):
    def setUp(self):
        available = mock.patch('cliproxy_config.browser._local_magpie_available', return_value=True)
        available.start()
        self.addCleanup(available.stop)

    def test_login_entry_only_opens_management_without_model_requests(self):
        with mock.patch('cliproxy_config.browser.read_builtin', return_value={'status': 'closed'}) as browser, \
             mock.patch('cliproxy_config.gateway.fetch_models') as fetch:
            self.assertIsNone(open_magpie_login('http://127.0.0.1:51595'))
        browser.assert_called_once_with('http://127.0.0.1:51595/', 'http://127.0.0.1:51595',
                                        source='magpie', login_only=True)
        fetch.assert_not_called()

    def test_login_only_child_flag_and_normal_close(self):
        child = mock.Mock()
        def launch(arguments, **kwargs):
            Path(arguments[4]).write_text(json.dumps({'status': 'closed', 'keys': ['fixture-management']}))
            return child
        with mock.patch('cliproxy_config.browser.sys.frozen', True, create=True), \
             mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch) as process:
            result = read_builtin('http://127.0.0.1:51595/', 'http://127.0.0.1:51595',
                                   source='magpie', login_only=True)
        self.assertIn('--login-only', process.call_args.args[0])
        self.assertEqual(result, {'status': 'closed'})
        child.wait.assert_called_once_with(timeout=3)

    def test_login_only_worker_installs_no_capture_and_returns_no_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            output = root / 'result.json'
            webview = mock.MagicMock()
            with mock.patch.dict(sys.modules, {'webview': webview}), \
                 mock.patch('cliproxy_config.browser.Path.home', return_value=root), \
                 mock.patch('cliproxy_config.browser._reader_script') as reader:
                browser_main(['http://127.0.0.1:51595/', 'http://127.0.0.1:51595', str(output),
                              '--magpie', '--login-only'])
            reader.assert_not_called()
            webview.create_window.return_value.evaluate_js.assert_not_called()
            self.assertEqual(webview.start.call_args.args, ())
            self.assertEqual(json.loads(output.read_bytes()), {'status': 'closed'})
            self.assertTrue(webview.start.call_args.kwargs['storage_path'].endswith('magpie-browser-data'))

    def test_frozen_reader_passes_magpie_flags_without_management_data(self):
        def launch(arguments, **kwargs):
            output = Path(arguments[4])
            output.write_text(json.dumps({'status': 'ok', 'keys': ['fixture-client'],
                'base_url': 'https://fixture.invalid', 'managementKey': 'fixture-management'}))
            return mock.Mock()
        with mock.patch('cliproxy_config.browser.sys.frozen', True, create=True), \
             mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch) as process:
            result = read_builtin('http://127.0.0.1:51595/', 'http://127.0.0.1:51595',
                                   source='magpie', need_base=False, need_key=True)
        arguments = process.call_args.args[0]
        self.assertEqual(arguments[:2], [sys.executable, '--browser-reader'])
        self.assertEqual(arguments[5:], ['--magpie', 'known-api', 'need-key'])
        self.assertEqual(result, {'status': 'ok', 'keys': ['fixture-client'],
                                  'base_url': 'https://fixture.invalid/v1'})

    def test_cancel_retains_only_the_fixed_magpie_hint(self):
        def launch(arguments, **kwargs):
            Path(arguments[5]).write_text(json.dumps({'status': 'cancelled',
                'reason': 'magpie_api_required', 'managementKey': 'fixture-management',
                'message': 'fixture-private'}))
            return mock.Mock()
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch), \
             self.assertRaisesRegex(ConfigError, '实际 API 基础地址') as error:
            read_builtin('http://127.0.0.1:51595/', 'http://127.0.0.1:51595', source='magpie')
        self.assertNotIn('fixture-management', str(error.exception))
        self.assertNotIn('fixture-private', str(error.exception))

    def test_magpie_worker_uses_separate_storage_and_whitelists_the_child_result(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            output = root / 'result.json'
            webview = mock.MagicMock()
            window = webview.create_window.return_value
            window.evaluate_js.return_value = {'status': 'ok', 'keys': ['fixture-client'],
                'base_url': 'https://fixture.invalid', 'managementKey': 'fixture-management'}
            event = mock.Mock()
            event.wait.side_effect = [False, True]
            webview.start.side_effect = lambda capture, **options: capture()
            with mock.patch.dict(sys.modules, {'webview': webview}), \
                 mock.patch('cliproxy_config.browser.Path.home', return_value=root), \
                 mock.patch('cliproxy_config.browser.threading.Event', return_value=event):
                browser_main(['http://127.0.0.1:51595/', 'http://127.0.0.1:51595', str(output),
                              '--magpie', 'known-api', 'need-key'])
            self.assertIn('Magpie', webview.create_window.call_args.args[0])
            self.assertTrue(webview.start.call_args.kwargs['storage_path'].endswith('magpie-browser-data'))
            self.assertEqual(json.loads(output.read_bytes()), {'status': 'ok', 'keys': ['fixture-client'],
                'base_url': 'https://fixture.invalid/v1'})
            self.assertNotIn('fixture-management', output.read_text())
            if os.name == 'posix':
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_external_reader_uses_magpie_script_and_its_own_cleanup_slot(self):
        with mock.patch('cliproxy_config.browser.sys.platform', 'darwin'), \
             mock.patch('cliproxy_config.browser._native_eval', side_effect=[{}, {'status': 'ok',
                'keys': ['fixture-client'], 'base_url': 'https://fixture.invalid',
                'managementKey': 'fixture-management'}, {}]) as evaluate:
            result = read_native('http://127.0.0.1:51595/', 'Chrome', 'http://127.0.0.1:51595', source='magpie')
        self.assertIn('__magpieImportCapture', evaluate.call_args_list[1].args[2])
        self.assertIn('__magpieImportCapture?.cleanup', evaluate.call_args.args[2])
        self.assertNotIn('managementKey', result)


@unittest.skipUnless(os.environ.get('CLIPROXY_CODEX_TEST_CLI'), 'Explicit official Codex CLI not provided')
class MagpieOfficialCatalogTests(unittest.TestCase):
    def test_fallback_catalog_loads_in_official_model_list_without_default_fallback(self):
        from cliproxy_config.agents import commit_agent_import, prepare_agent_import
        cli = Path(os.environ['CLIPROXY_CODEX_TEST_CLI']).resolve(strict=True)
        with tempfile.TemporaryDirectory(prefix='magpie-official-catalog-') as folder:
            root = Path(folder).resolve()
            profile = root / 'profile'
            listing = [{'id': 'claude/synthetic', 'context_window': 200000, 'supported_reasoning_levels': []},
                       {'id': 'gemini/synthetic', 'context_window': 1000000,
                        'supported_reasoning_levels': [{'effort': 'high'}]},
                       {'id': 'custom/synthetic', 'context_window': 128000, 'reasoning_levels': ['low', 'high']}]
            with mock.patch('cliproxy_config.gateway._request', side_effect=[{'data': listing}, {}]):
                models = fetch_models('http://127.0.0.1:9/v1', 'synthetic-key', source='magpie')
            payload = make_connection('http://127.0.0.1:9/v1', 'synthetic-key', models,
                                      listing[0]['id'], source='magpie')
            prepared = prepare_agent_import('codex', profile, payload)
            commit_agent_import(prepared, backup=False)
            environment = {key: value for key, value in os.environ.items()
                           if key in ('PATH', 'SystemRoot', 'WINDIR', 'LANG')}
            environment.update(HOME=str(root), USERPROFILE=str(root), CODEX_HOME=str(profile),
                               APPDATA=str(root / 'appdata'), LOCALAPPDATA=str(root / 'localappdata'),
                               TMPDIR=str(root), TEMP=str(root), TMP=str(root))
            process = subprocess.Popen([str(cli), 'app-server', '--stdio'], cwd=root, env=environment,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            events, errors, received = queue.Queue(), [], []

            def read_stream(stream, name):
                for line in stream:
                    events.put((name, line))
                events.put((name, None))

            readers = [threading.Thread(target=read_stream, args=(stream, name), daemon=True)
                       for stream, name in ((process.stdout, 'out'), (process.stderr, 'err'))]
            for reader in readers:
                reader.start()

            def send(message):
                process.stdin.write((json.dumps(message) + '\n').encode())
                process.stdin.flush()

            def response(identifier):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        name, line = events.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    if name == 'err' and line:
                        errors.append(line)
                    elif name == 'out' and line:
                        value = json.loads(line)
                        received.append(value)
                        if value.get('id') == identifier:
                            return value
                    if process.poll() is not None:
                        break
                self.fail('Official CLI did not answer the synthetic catalog RPC')

            try:
                send({'id': 1, 'method': 'initialize', 'params': {
                    'clientInfo': {'name': 'magpie-catalog-fixture', 'version': '1'}}})
                self.assertIn('result', response(1))
                send({'method': 'initialized', 'params': {}})
                send({'id': 2, 'method': 'model/list', 'params': {}})
                result = response(2)
                self.assertNotIn('error', result)
                self.assertEqual({row['model'] for row in result['result']['data']},
                                 {row['id'] for row in listing})
                self.assertFalse(any(message.get('method') == 'configWarning' for message in received))
                self.assertNotIn(b'Invalid configuration', b''.join(errors))
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                for reader in readers:
                    reader.join(timeout=1)
                process.stdin.close()
                process.stdout.close()
                process.stderr.close()


@unittest.skipUnless(shutil.which('node'), 'Node.js unavailable')
class MagpieCaptureTests(unittest.TestCase):
    def capture(self, responses, *, steps=(), page='http://127.0.0.1:51595/',
                origin='http://127.0.0.1:51595', copy_responses=None, **options):
        fixture = {'script': capture_script(origin, **options), 'copyResponses': copy_responses or {},
                   'responses': responses, 'steps': steps, 'page': page}
        process = subprocess.run([shutil.which('node'), str(Path(__file__).with_name('magpie_capture_fixture.cjs'))],
            input=json.dumps(fixture), capture_output=True, text=True, timeout=5)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn('fixture-management', process.stdout)
        self.assertNotIn('fixture-oauth', process.stdout)
        result = json.loads(process.stdout)
        self.assertTrue(result['cleanup'])
        self.assertTrue(result['stateRemoved'])
        self.assertTrue(result['secretsCleared'])
        self.assertTrue(result['hooksPreserved'])
        return result

    def responses(self, **settings):
        return {'/api/settings': {'body': {'publicURL': 'https://fixture.invalid', **settings}},
                '/api/caller-keys': {'body': {'keys': [{'id': 'plain', 'secret': 'fixture-client'}]}}}

    def test_same_origin_reads_only_return_normal_enabled_client_keys(self):
        responses = self.responses()
        responses['/api/settings']['body']['managementKey'] = 'fixture-management'
        responses['/api/settings']['body']['token'] = 'fixture-oauth'
        responses['/api/caller-keys']['body']['keys'].extend([
            {'id': 'admin', 'secret': 'fixture-management', 'admin': 'any'},
            {'id': 'browser', 'secret': 'fixture-oauth', 'browser': True},
            {'id': 'off', 'secret': 'disabled-client', 'off': True},
            {'id': 'readonly', 'secret': 'readonly-client', 'readOnly': True},
            {'id': 'expired', 'secret': 'expired-client', 'expires': '2000-01-01T00:00:00Z'},
            {'id': 'invalid-expiry', 'secret': 'invalid-expiry-client', 'expires': 123},
            {'id': 'masked', 'secret': 'sk-magpie-key-…masked'}])
        result = self.capture(responses)
        self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client'],
            'base_url': 'https://fixture.invalid/v1'})
        self.assertTrue(all(row['method'] == 'GET' and row['credentials'] == 'same-origin'
                            and row['redirect'] == 'error' for row in result['requests']))

    def test_provider_gateway_metadata_supplies_public_url_without_upstream_credentials(self):
        responses = self.responses(publicURL='')
        responses['/api/providers'] = {'body': {
            'gateway': {'url': 'http://127.0.0.1:3425', 'publicURL': 'https://fixture.invalid/proxy'},
            'providers': [{'id': 'upstream', 'key': 'fixture-oauth', 'managementKey': 'fixture-management'}]}}
        result = self.capture(responses)
        self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client'],
            'base_url': 'https://fixture.invalid/proxy/v1'})

    def test_proxy_reported_loopback_is_not_exported(self):
        responses = self.responses(publicURL='', gateway='http://127.0.0.1:3425')
        result = self.capture(responses)
        self.assertEqual(result['result'], {'status': 'failed', 'reason': 'magpie_api_required'})
        self.assertNotIn('3425', json.dumps(result))
        result = self.capture(responses, need_base=False)
        self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client']})

    def test_masked_only_real_schema_collects_bounded_existing_keys_with_unrestricted_first(self):
        origin, prefix = 'https://fixture.invalid', '/magpie/admin'
        rows = [
            {'id': 'restricted', 'name': 'restricted', 'masked': '…one', 'models': ['provider/*']},
            {'id': 'all', 'name': 'all', 'masked': '…two', 'models': [], 'aliases': {}, 'mcp': [],
             'maxConcurrency': 0, 'spend': {}},
            {'id': 'account', 'masked': '…three', 'accounts': ['provider/account']},
            {'id': 'another', 'masked': '…four'}]
        responses = {prefix + '/api/settings': {'body': {'publicURL': origin + '/magpie'}},
            prefix + '/api/providers': {'body': {'gateway': {'publicURL': origin + '/magpie'}}},
            prefix + '/api/caller-keys': {'body': {'keys': rows}}}
        result = self.capture(responses, origin=origin, prefix=prefix, page=origin + prefix + '/',
            copy_responses={row['id']: {'body': {'keys': rows, 'secret': 'fixture-' + row['id']}} for row in rows})
        self.assertEqual(result['result'], {'status': 'ok',
            'keys': ['fixture-all', 'fixture-another', 'fixture-account', 'fixture-restricted'],
            'base_url': origin + '/magpie/v1'})
        posts = [row for row in result['requests'] if row['method'] == 'POST']
        self.assertEqual([row['copy_id'] for row in posts], ['all', 'another', 'account', 'restricted'])
        self.assertEqual(posts[0]['path'], prefix + '/api/caller-keys/copy-key')
        self.assertEqual(posts[0]['content_type'], 'application/json')
        self.assertEqual(posts[0]['credentials'], 'same-origin')
        self.assertEqual(posts[0]['redirect'], 'error')

    def test_restricted_candidates_use_stable_scope_width_order_and_copy_each_only_once(self):
        rows = [{'id': 'small', 'masked': '…one', 'models': ['m1']},
            {'id': 'wide', 'masked': '…two', 'models': ['m1', 'm2', 'm3']},
            {'id': 'same-width', 'masked': '…three', 'models': ['m1']}]
        responses = self.responses()
        responses['/api/caller-keys'] = {'body': {'keys': rows}}
        result = self.capture(responses, copy_responses={row['id']: {'body': {
            'keys': rows, 'secret': 'fixture-' + row['id']}} for row in rows},
            steps=[{'op': 'advance'} for _ in range(5)])
        self.assertEqual(result['result']['keys'], ['fixture-wide', 'fixture-small', 'fixture-same-width'])
        self.assertEqual([row['copy_id'] for row in result['requests'] if row['method'] == 'POST'],
            ['wide', 'small', 'same-width'])

    def test_successful_collection_never_reads_more_than_eight_existing_keys(self):
        rows = [{'id': str(index), 'masked': '…masked', 'models': ['limited']} for index in range(20)]
        responses = self.responses()
        responses['/api/caller-keys'] = {'body': {'keys': rows}}
        result = self.capture(responses, copy_responses={row['id']: {'body': {
            'keys': rows, 'secret': 'fixture-' + row['id']}} for row in rows})
        self.assertEqual(result['result']['keys'], [f'fixture-{index}' for index in range(8)])
        self.assertEqual(len([row for row in result['requests'] if row['method'] == 'POST']), 8)

    def test_forbidden_keys_are_never_copied(self):
        rows = [{'id': 'admin', 'admin': 'any'}, {'id': 'off', 'off': True},
            {'id': 'expired', 'expires': '2000-01-01T00:00:00Z'}, {'id': 'browser', 'browser': True},
            {'id': 'readonly', 'readOnly': True}, {'id': 'bad-expiry', 'expires': 123}]
        responses = self.responses()
        responses['/api/caller-keys']['body'] = {'keys': rows}
        result = self.capture(responses)
        self.assertEqual(result['result'], {'status': 'failed', 'reason': 'magpie_key_required'})
        self.assertFalse(any(row['method'] == 'POST' for row in result['requests']))

    def test_each_copy_rechecks_latest_metadata_when_an_earlier_copy_changes_later_keys(self):
        initial = [{'id': name, 'masked': '…masked'} for name in ('a', 'b', 'c')]
        changed_rows = [
            [{'id': 'b', 'admin': 'any'}], [{'id': 'b', 'off': True}],
            [{'id': 'b', 'readOnly': True}], [{'id': 'b', 'browser': True}],
            [{'id': 'b', 'expires': '2000-01-01T00:00:00Z'}],
            [{'id': 'b'}, {'id': 'b', 'admin': 'any'}],
        ]
        for changed in changed_rows:
            updated = [initial[0], *changed, initial[2]]
            responses = self.responses()
            responses['/api/caller-keys'] = {'body': {'keys': initial}}
            with self.subTest(changed=changed):
                result = self.capture(responses, copy_responses={
                    'a': {'body': {'keys': updated, 'secret': 'fixture-a'}},
                    'b': {'body': {'keys': updated, 'secret': 'fixture-management'}},
                    'c': {'body': {'keys': updated, 'secret': 'fixture-c'}},
                })
            self.assertEqual(result['result']['keys'], ['fixture-a', 'fixture-c'])
            self.assertEqual([row['copy_id'] for row in result['requests'] if row['method'] == 'POST'], ['a', 'c'])

    def test_a_later_key_pushed_outside_the_latest_bounded_candidates_is_not_copied(self):
        initial = [{'id': 'a', 'masked': '…a'},
            {'id': 'b', 'masked': '…b', 'models': ['limited']},
            {'id': 'c', 'masked': '…c', 'models': ['limited']}]
        updated = [initial[0], *[{'id': f'new-{index}', 'masked': '…new'} for index in range(8)], *initial[1:]]
        responses = self.responses()
        responses['/api/caller-keys'] = {'body': {'keys': initial}}
        result = self.capture(responses, copy_responses={
            'a': {'body': {'keys': updated, 'secret': 'fixture-a'}},
            'b': {'body': {'keys': updated, 'secret': 'fixture-management'}},
            'c': {'body': {'keys': updated, 'secret': 'fixture-management'}},
        })
        self.assertEqual(result['result']['keys'], ['fixture-a'])
        self.assertEqual([row['copy_id'] for row in result['requests'] if row['method'] == 'POST'], ['a'])

    def test_copy_response_rechecks_id_permissions_and_expiry_before_returning_secret(self):
        for row in ({'id': 'other'}, {'id': 'plain', 'admin': 'any'}, {'id': 'plain', 'off': True},
                    {'id': 'plain', 'expires': '2000-01-01T00:00:00Z'}):
            responses = self.responses()
            responses['/api/caller-keys']['body'] = {'keys': [{'id': 'plain', 'masked': '…masked'}]}
            with self.subTest(row=row):
                result = self.capture(responses, copy_responses={'plain': {'body': {
                    'keys': [row], 'secret': 'fixture-management'}}})
            self.assertEqual(result['result'], {'status': 'failed', 'reason': 'invalid_config'})
            self.assertEqual(len([r for r in result['requests'] if r['method'] == 'POST']), 1)

    def test_copy_failures_return_fixed_terminal_reasons_and_do_not_repeat_forever(self):
        for response, reason in (({'status': 403}, 'permission_denied'),
                ({'status': 404}, 'unsupported_api'), ({'status': 500}, 'service_unavailable'),
                ({'reject': True}, 'connection_failed'),
                ({'body': {'secret': 'fixture-management'}}, 'invalid_config')):
            responses = self.responses()
            responses['/api/caller-keys']['body'] = {'keys': [{'id': 'plain', 'masked': '…masked'}]}
            with self.subTest(reason=reason):
                result = self.capture(responses, copy_responses={'plain': response},
                    steps=[{'op': 'advance'} for _ in range(10)])
            self.assertEqual(result['result'], {'status': 'failed', 'reason': reason})
            self.assertEqual(len([r for r in result['requests'] if r['method'] == 'POST']), 1)

    def test_foreign_copy_response_never_exports_its_secret(self):
        responses = self.responses()
        responses['/api/caller-keys']['body'] = {'keys': [{'id': 'plain', 'masked': '…masked'}]}
        result = self.capture(responses, copy_responses={'plain': {
            'url': 'https://other.invalid/api/caller-keys/copy-key',
            'body': {'keys': [{'id': 'plain'}], 'secret': 'fixture-management'}}})
        self.assertEqual(result['result'], {'status': 'failed', 'reason': 'invalid_config'})

    def test_ambiguous_copy_response_cannot_relabel_an_admin_secret(self):
        responses = self.responses()
        responses['/api/caller-keys']['body'] = {'keys': [{'id': 'plain', 'masked': '…masked'}]}
        result = self.capture(responses, copy_responses={'plain': {'body': {
            'keys': [{'id': 'plain', 'admin': 'any'}, {'id': 'plain'}],
            'secret': 'fixture-management'}}})
        self.assertEqual(result['result'], {'status': 'failed', 'reason': 'invalid_config'})

    def test_copy_requests_remain_bounded_when_existing_keys_all_fail(self):
        rows = [{'id': str(index), 'masked': '…masked'} for index in range(20)]
        responses = self.responses()
        responses['/api/caller-keys']['body'] = {'keys': rows}
        result = self.capture(responses, copy_responses={str(index): {'status': 500} for index in range(20)},
            steps=[{'op': 'advance'} for _ in range(10)])
        self.assertEqual(result['result'], {'status': 'failed', 'reason': 'service_unavailable'})
        self.assertEqual(len([r for r in result['requests'] if r['method'] == 'POST']), 8)

    def test_reauthentication_does_not_repeat_the_same_copy_indefinitely(self):
        responses = self.responses()
        responses['/api/caller-keys']['body'] = {'keys': [{'id': 'plain', 'masked': '…masked'}]}
        result = self.capture(responses, copy_responses={'plain': {'status': 401}}, steps=[
            {'path': '/api/state', 'response': {'body': {'settings': {}}}},
            *[{'op': 'advance'} for _ in range(10)]])
        self.assertEqual(result['result'], {'status': 'failed', 'reason': 'magpie_key_required'})
        self.assertEqual(len([r for r in result['requests'] if r['method'] == 'POST']), 2)

    def test_explicit_key_does_not_copy_or_replace_any_client_key(self):
        result = self.capture(self.responses(), need_key=False)
        self.assertEqual(result['result'], {'status': 'ok', 'keys': [],
            'base_url': 'https://fixture.invalid/v1'})
        self.assertFalse(any('/caller-keys' in row['path'] for row in result['requests']))

    def test_login_after_three_unauthorized_rounds_resumes_one_bounded_authenticated_run(self):
        paths = ('/api/settings', '/api/providers', '/api/caller-keys')
        denied = {path: {'status': 401} for path in paths}
        ready = self.responses()
        ready['/api/providers'] = {'body': {'gateway': {'publicURL': 'https://fixture.invalid'}}}
        ready['/api/caller-keys'] = {'body': {'keys': [{'id': 'plain', 'masked': '…masked'}]}}
        steps = [{'op': 'advance'}, {'op': 'advance'}, {'op': 'advance'},
            {'path': '/api/state', 'response': {'body': {'settings': {}}}, 'responses': ready},
            *[{'op': 'advance'} for _ in range(8)]]
        result = self.capture(denied, steps=steps, copy_responses={'plain': {
            'body': {'keys': [{'id': 'plain'}], 'secret': 'fixture-client'}}})
        self.assertEqual(result['snapshots'][2], {'status': 'waiting', 'reason': 'login_required'})
        self.assertEqual(result['snapshots'][3], {'status': 'waiting', 'reason': 'login_required'})
        self.assertEqual(result['result']['status'], 'ok')
        self.assertEqual(result['result']['keys'], ['fixture-client'])
        self.assertEqual(len([r for r in result['requests'] if r['method'] == 'POST']), 1)
        self.assertLessEqual(len(result['requests']), 26)

    def test_cleanup_allows_a_new_capture_and_preserves_later_scripts_hooks(self):
        rows = [{'id': 'plain', 'masked': '…masked'}]
        responses = self.responses()
        responses['/api/caller-keys'] = {'body': {'keys': rows}}
        result = self.capture(responses, copy_responses={'plain': {'body': {
            'keys': rows, 'secret': 'fixture-client'}}}, steps=[{'op': 'restart'}, {'op': 'replace_hooks'}])
        self.assertEqual([snapshot['status'] for snapshot in result['snapshots']], ['ok', 'ok', 'ok'])
        self.assertEqual(len([r for r in result['requests'] if r['method'] == 'POST']), 2)

    def test_foreign_origin_and_redirected_responses_cannot_supply_credentials(self):
        result = self.capture(self.responses(), page='https://other.invalid/')
        self.assertEqual(result['requests'], [])
        for path in ('/api/settings', '/api/caller-keys'):
            responses = self.responses()
            responses[path]['url'] = 'https://other.invalid' + path
            result = self.capture(responses)
            self.assertNotEqual(result['result']['status'], 'ok')
