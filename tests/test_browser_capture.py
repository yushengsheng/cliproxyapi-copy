"""Run the shared login flow without WebView, real credentials or network."""
import base64
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from unittest import mock

from ruamel.yaml import YAML

from cliproxy_config.agents import AGENTS, CLAUDE_PROFILE, PI_PROVIDER, _siyuan_secret, apply_agent
from cliproxy_config.browser import capture_script
from cliproxy_config.gateway import make_connection, read_browser
from model_fixtures import model_row


NODE = shutil.which('node')
ORIGIN = 'https://fixture.invalid'
MANAGEMENT_KEY = 'fixture-management'
HARNESS = Path(__file__).with_name('browser_capture_fixture.cjs')


def saved_login(version, *, user_agent='fixture-agent', api_base=ORIGIN,
                key=MANAGEMENT_KEY, wrapped=True):
    auth = {'apiBase': api_base, 'managementKey': key, 'fixture_label': '兼容 Ω'}
    document = json.dumps({'state': auth} if wrapped else auth, ensure_ascii=False)
    if version == 'plain':
        return document
    seed = 'cli-proxy-api-webui::secure-storage|fixture.invalid'
    if version == 'v1':
        seed += '|' + user_agent
    mask = seed.encode('utf-8')
    encoded = bytes(value ^ mask[index % len(mask)] for index, value in enumerate(document.encode('utf-8')))
    return f'enc::{version}::' + base64.b64encode(encoded).decode('ascii')


@unittest.skipUnless(NODE, 'Node.js is unavailable; native WebKit integration remains separate')
class BrowserCaptureOfflineTests(unittest.TestCase):
    def capture(self, saved, *, page=ORIGIN + '/management.html', prefix='',
                user_agent='fixture-agent', fallback=False, steps=(), **options):
        fixture = {'script': capture_script(ORIGIN, prefix), 'origin': ORIGIN, 'saved': saved,
                   'page': page, 'user_agent': user_agent, 'fallback': fallback,
                   'steps': steps, **options}
        process = subprocess.run([NODE, str(HARNESS)], input=json.dumps(fixture),
                                 text=True, capture_output=True, timeout=5)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn(MANAGEMENT_KEY, process.stdout)
        self.assertNotIn('fixture-private-management', process.stdout)
        result = json.loads(process.stdout)
        self.assertTrue(result['cleanup'])
        return result

    def test_plain_v1_and_v2_return_only_client_keys(self):
        for version in ('plain', 'v1', 'v2'):
            for wrapped in (False, True):
                with self.subTest(version=version, wrapped=wrapped):
                    result = self.capture(saved_login(version, wrapped=wrapped))
                    self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client']})
                    self.assertEqual(result['requests'], [{'origin': ORIGIN,
                        'path': '/v8/management/config', 'authorized': True,
                        'credentials': 'same-origin', 'redirect': 'error', 'internal': True}])

    def test_v2_does_not_depend_on_user_agent(self):
        result = self.capture(saved_login('v2'), user_agent='different-agent')
        self.assertEqual(result['result']['status'], 'ok')
        result = self.capture(saved_login('v1'), user_agent='different-agent')
        self.assertEqual(result['result'], {'status': 'waiting', 'reason': 'invalid_storage'})
        self.assertEqual(result['requests'], [])

    def test_wrong_origin_does_not_read_saved_login(self):
        result = self.capture(saved_login('v2'), page='https://other.invalid/management.html')
        self.assertEqual(result['result'], {'status': 'wrong_origin'})
        self.assertEqual(result['storageReads'], 0)
        self.assertEqual(result['requests'], [])

    def test_foreign_api_base_cannot_reuse_management_login(self):
        result = self.capture(saved_login('v2', api_base='https://other.invalid'))
        self.assertEqual(result['result'], {'status': 'waiting', 'reason': 'invalid_storage'})
        self.assertEqual(result['requests'], [])

    def test_malformed_or_invalid_saved_login_does_not_send_requests(self):
        values = [('{broken', 'invalid_storage'), ('enc::v2::malformed', 'invalid_storage'),
                  (saved_login('v3'), 'unsupported_storage'), ('x' * 65537, 'invalid_storage'),
                  (saved_login('v2', key=''), 'invalid_storage'),
                  (saved_login('v2', key='fixture\nmanagement'), 'invalid_storage'),
                  (saved_login('v2', key='fixture\x00management'), 'invalid_storage')]
        for index, (saved, reason) in enumerate(values):
            with self.subTest(case=index):
                result = self.capture(saved)
                self.assertEqual(result['result'], {'status': 'waiting', 'reason': reason})
                self.assertEqual(result['requests'], [])

    def test_subpath_and_version_fallback_stay_within_configured_origin(self):
        result = self.capture(saved_login('v2'), prefix='/proxy', fallback=True)
        self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client']})
        self.assertEqual([r['path'] for r in result['requests']],
                         ['/proxy/v8/management/config', '/proxy/v0/management/config'])
        self.assertTrue(all(r['origin'] == ORIGIN and r['authorized'] for r in result['requests']))

    def test_storage_hydrated_after_injection_is_picked_up_on_next_poll(self):
        result = self.capture(None, steps=[{'op': 'saved', 'value': saved_login('v2')}, {'op': 'poll'}])
        self.assertEqual(result['snapshots'][0], {'status': 'waiting', 'reason': 'login_required'})
        self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client']})
        self.assertEqual(result['configRequests'], 1)

    def test_unknown_storage_can_fall_back_to_fetch_string_url_and_request(self):
        for shape in ('string', 'url', 'request'):
            with self.subTest(shape=shape):
                result = self.capture(saved_login('v3'), steps=[{'op': 'fetch', 'input': shape}])
                self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client']})
                self.assertEqual(result['configRequests'], 1)

    def test_inaccessible_storage_can_fall_back_to_xhr_json_and_text(self):
        for json_response in (False, True):
            with self.subTest(json_response=json_response):
                result = self.capture(None, storage_error=True, xhr_json=json_response,
                                      steps=[{'op': 'xhr'}])
                self.assertEqual(result['snapshots'][0]['reason'], 'storage_unavailable')
                self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client']})

    def test_capture_does_not_fetch_config_for_foreign_or_out_of_prefix_traffic(self):
        for url in ('https://other.invalid/proxy/v8/management/models',
                    ORIGIN + '/v8/management/models', ORIGIN + '/proxy/v1/models'):
            with self.subTest(url=url):
                result = self.capture(saved_login('v3'), prefix='/proxy',
                                      steps=[{'op': 'fetch', 'url': url}])
                self.assertEqual(result['configRequests'], 0)
                self.assertEqual(result['result']['reason'], 'unsupported_storage')

    def test_redirected_page_responses_cannot_supply_keys_from_another_origin_or_prefix(self):
        for url in ('https://other.invalid/proxy/v8/management/config',
                    ORIGIN + '/v8/management/config'):
            for transport in ('fetch', 'xhr'):
                with self.subTest(transport=transport, url=url):
                    result = self.capture(saved_login('v3'), prefix='/proxy',
                        responses=[{'status': 404}] * 2, page_response_url=url, xhr_response_url=url,
                        steps=[{'op': transport, 'url': ORIGIN + '/proxy/v8/management/config'}])
                    self.assertEqual(result['result'], {'status': 'waiting', 'reason': 'unsupported_api'})
                    self.assertNotIn('keys', result['result'])

    def test_expired_login_is_not_retried_indefinitely(self):
        for status in (401, 403):
            with self.subTest(status=status):
                result = self.capture(saved_login('v2'), responses=[{'status': status}], steps=[
                    {'op': 'poll'}, {'op': 'advance', 'ms': 30000}, {'op': 'poll'}])
                reason = 'login_required' if status == 401 else 'permission_denied'
                self.assertEqual(result['result'], {'status': 'waiting', 'reason': reason})
                self.assertEqual(result['configRequests'], 1)

    def test_transient_service_failure_retries_with_a_bounded_delay(self):
        result = self.capture(saved_login('v2'), responses=[{'status': 503}, {}], steps=[
            {'op': 'poll'}, {'op': 'advance', 'ms': 3000}, {'op': 'poll'}])
        self.assertEqual(result['snapshots'][0]['reason'], 'service_unavailable')
        self.assertEqual(result['configRequests'], 2)
        self.assertEqual(result['result']['status'], 'ok')
        steps = [{'op': op, **({'ms': 3000} if op == 'advance' else {})}
                 for op in ('advance', 'poll') * 5]
        result = self.capture(saved_login('v2'), responses=[{'status': 503}] * 4, steps=steps)
        self.assertEqual(result['configRequests'], 3)
        self.assertEqual(result['result']['reason'], 'service_unavailable')

    def test_timeout_releases_pending_request_and_can_retry(self):
        for stalled in ({'hang': True}, {'body_hang': True}):
            with self.subTest(phase=next(iter(stalled))):
                result = self.capture(saved_login('v2'), responses=[stalled, {}], steps=[
                    {'op': 'advance', 'ms': 10000}, {'op': 'advance', 'ms': 3000}, {'op': 'poll'}])
                self.assertEqual(result['snapshots'][1]['reason'], 'connection_failed')
                self.assertEqual(result['configRequests'], 2)
                self.assertEqual(result['result']['status'], 'ok')

    def test_stale_saved_key_cannot_replace_newer_authenticated_page_traffic(self):
        result = self.capture(saved_login('v2', key='expired-fixture'),
            responses=[{'status': 401}, {'status': 503}, {}], steps=[{'op': 'fetch'},
                {'op': 'poll'}, {'op': 'advance', 'ms': 3000}, {'op': 'poll'}])
        self.assertEqual([r['authorized'] for r in result['requests'] if r['internal']],
                         [False, True, True])
        self.assertEqual(result['result']['status'], 'ok')

    def test_updated_login_is_not_lost_while_an_old_request_is_pending(self):
        result = self.capture(saved_login('v2', key='expired-fixture'),
            responses=[{'hang': True}, {}], steps=[{'op': 'saved', 'value': saved_login('v2')},
                {'op': 'poll'}, {'op': 'poll'}, {'op': 'advance', 'ms': 10000}])
        self.assertEqual([r['authorized'] for r in result['requests']], [False, True])
        self.assertEqual(result['result']['status'], 'ok')

    def test_restoring_current_login_cancels_a_superseded_pending_login(self):
        result = self.capture(saved_login('v2'), responses=[{'defer': True, 'status': 503},
            {'require_auth': True}], steps=[
                {'op': 'saved', 'value': saved_login('v2', key='expired-fixture')}, {'op': 'poll'},
                {'op': 'saved', 'value': saved_login('v2')}, {'op': 'poll'}, {'op': 'resolve'},
                {'op': 'advance', 'ms': 3000}, {'op': 'poll'}])
        self.assertEqual([r['authorized'] for r in result['requests']], [True, True])
        self.assertEqual(result['result']['status'], 'ok')

    def test_superseded_login_cannot_return_the_previous_account_keys(self):
        for stalled in ('defer', 'body_defer'):
            with self.subTest(phase=stalled):
                result = self.capture(saved_login('v2', key='expired-fixture'),
                    responses=[{stalled: True, 'body': {'api-keys': ['old-fixture-client']}},
                               {'body': {'api-keys': ['fixture-client']}}], steps=[
                        {'op': 'saved', 'value': saved_login('v2')}, {'op': 'poll'}, {'op': 'resolve'}])
                self.assertEqual([r['authorized'] for r in result['requests']], [False, True])
                self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client']})

    def test_delayed_page_fetch_cannot_return_superseded_login_keys(self):
        for deferred in ('page_defer', 'page_body_defer'):
            with self.subTest(phase=deferred):
                result = self.capture(saved_login('v3'), **{deferred: True},
                    page_body={'api-keys': ['old-fixture-client']},
                    responses=[{'hang': True}, {}], steps=[
                        {'op': 'fetch', 'url': ORIGIN + '/v8/management/config',
                         'authorization': 'expired-fixture', 'defer': True},
                        {'op': 'saved', 'value': saved_login('v2')}, {'op': 'poll'},
                        {'op': 'resolve'}, {'op': 'advance', 'ms': 10000}])
                self.assertNotIn('keys', result['snapshots'][4])
                self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client']})

    def test_delayed_page_xhr_cannot_return_superseded_login_keys(self):
        for json_response in (False, True):
            with self.subTest(json_response=json_response):
                result = self.capture(saved_login('v3'), xhr_defer=True, xhr_json=json_response,
                    xhr_body={'api-keys': ['old-fixture-client']},
                    responses=[{'hang': True}, {}], steps=[
                        {'op': 'xhr', 'authorization': 'expired-fixture'},
                        {'op': 'saved', 'value': saved_login('v2')}, {'op': 'poll'},
                        {'op': 'resolve'}, {'op': 'advance', 'ms': 10000}])
                self.assertNotIn('keys', result['snapshots'][4])
                self.assertEqual(result['result'], {'status': 'ok', 'keys': ['fixture-client']})

    def test_authenticated_page_can_recover_through_a_different_api_version(self):
        result = self.capture(saved_login('v2'), responses=[{'status': 403}, {}], steps=[
            {'op': 'fetch', 'url': ORIGIN + '/v0/management/models'}, {'op': 'poll'}])
        self.assertEqual(result['result']['status'], 'ok')
        self.assertEqual([r['path'] for r in result['requests'] if r['internal']],
                         ['/v8/management/config', '/v0/management/config'])

    def test_invalid_config_response_has_a_safe_specific_reason(self):
        for spec in ({'json_error': True}, {'body': {'management': {'secret-key': 'fixture-private-management'}}}):
            with self.subTest(spec=bool(spec.get('json_error'))):
                result = self.capture(saved_login('v2'), responses=[spec])
                self.assertEqual(result['result'], {'status': 'waiting', 'reason': 'invalid_config'})
        result = self.capture(saved_login('v2'), responses=[{'status': 404}] * 2)
        self.assertEqual(result['result']['reason'], 'unsupported_api')

    def test_cleanup_cancels_requests_and_preserves_hooks_installed_by_others(self):
        result = self.capture(saved_login('v2'), responses=[{'defer': True}],
                              steps=[{'op': 'cleanup'}, {'op': 'resolve'}])
        self.assertEqual(result['result']['status'], 'waiting')
        result = self.capture(saved_login('v3'), steps=[{'op': 'other_hooks'}, {'op': 'cleanup'}])
        self.assertTrue(result['cleanup'])

    def test_same_login_result_configures_every_client_without_management_credentials(self):
        native = 'gemini-fixture'
        alias = 'claude-fable-5-dd-' + native[::-1]
        row = model_row(native)
        for version in ('plain', 'v1', 'v2'):
            result = self.capture(saved_login(version))['result']
            with mock.patch('cliproxy_config.browser.read_builtin', return_value=result), \
                 mock.patch('cliproxy_config.gateway._request', side_effect=[
                     {'data': [{'id': native}]}, {'models': [row['codex']]}, {'data': [{'id': alias}]}]):
                gateway = read_browser(ORIGIN + '/management.html', '内置登录窗口')
            connection = make_connection(gateway.base_url, gateway.keys[0], list(gateway.models), native)
            with tempfile.TemporaryDirectory() as temporary:
                for agent, definition in AGENTS.items():
                    with self.subTest(version=version, agent=agent):
                        directory = Path(temporary).resolve() / agent
                        apply_agent(agent, directory, connection, backup=False)
                        files = {name: (directory / name).read_bytes() for name in definition.files}
                        combined = b'\n'.join(files.values())
                        self.assertNotIn(MANAGEMENT_KEY.encode(), combined)
                        self.assertNotIn(b'fixture-private-management', combined)
                        if agent == 'codex':
                            document = tomllib.loads(files['config.toml'].decode())
                            self.assertEqual(document['model'], native)
                            self.assertEqual(files['linux-manager-cliproxyapi.key'].decode().strip(), 'fixture-client')
                            catalog = json.loads(files['linux-manager-cliproxyapi-models.json'])
                            self.assertEqual(catalog['models'][0]['slug'], native)
                        elif agent == 'claude':
                            document = json.loads(files[CLAUDE_PROFILE])
                            self.assertEqual(document['inferenceGatewayApiKey'], 'fixture-client')
                            self.assertEqual(document['inferenceModels'][0]['name'], alias)
                            self.assertEqual(document['inferenceModels'][0]['labelOverride'], native)
                        elif agent == 'claude-code':
                            document = json.loads(files['settings.json'])
                            self.assertEqual(document['env']['ANTHROPIC_AUTH_TOKEN'], 'fixture-client')
                            self.assertEqual(document['model'], native)
                        elif agent == 'pi':
                            self.assertEqual(json.loads(files['auth.json'])[PI_PROVIDER]['key'], 'fixture-client')
                            self.assertEqual(json.loads(files['settings.json'])['defaultModel'], native)
                        elif agent == 'hermes':
                            provider = YAML(typ='safe').load(files['config.yaml'])['providers']['cliproxyapi']
                            self.assertEqual(provider['api_key'], 'fixture-client')
                            self.assertEqual(provider['default_model'], native)
                        elif agent == 'siyuan':
                            provider = json.loads(files['conf/conf.json'])['ai']['providers'][0]
                            self.assertEqual(provider['apiKey'], _siyuan_secret('fixture-client'))
                            self.assertEqual(provider['models'][0]['name'], native)
