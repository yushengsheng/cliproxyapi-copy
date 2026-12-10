"""Native-reader lifecycle and a real local WebKit login/response capture."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from cliproxy_config.browser import (BrowserUnavailable, _capture_state, _native_eval,
                                     _InitialPageLoad, _local_magpie_available,
                                     browser_main, read_builtin, read_native)
from cliproxy_config.crypto import ConfigError


class BrowserStateTests(unittest.TestCase):
    def test_magpie_terminal_failure_is_sanitized_and_not_retried_as_login(self):
        failed = {'status': 'failed', 'reason': 'magpie_key_required',
                  'keys': ['fixture-private'], 'message': 'fixture-private'}
        self.assertEqual(_capture_state(failed, source='magpie'),
                         {'status': 'failed', 'reason': 'magpie_key_required'})
        self.assertEqual(_capture_state({'status': 'failed', 'reason': 'fixture-private'}, source='magpie'),
                         {'status': 'failed', 'reason': 'invalid_config'})
        self.assertEqual(_capture_state(failed)['status'], 'waiting')
        with mock.patch('cliproxy_config.browser.sys.platform', 'darwin'), \
             mock.patch('cliproxy_config.browser._native_eval', side_effect=[{}, failed, {}]):
            with self.assertRaisesRegex(ConfigError, '普通客户端 Key') as error:
                read_native('https://fixture.invalid/admin/', 'Chrome', 'https://fixture.invalid', source='magpie')
        self.assertNotIsInstance(error.exception, BrowserUnavailable)
        self.assertNotIn('fixture-private', str(error.exception))

    def test_builtin_reports_terminal_magpie_failure_without_cancel_or_extra_window(self):
        def launch(arguments, **kwargs):
            Path(arguments[5]).write_text('{"status":"failed","reason":"magpie_key_required","message":"fixture-private"}')
            return mock.Mock()
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch) as process:
            with self.assertRaisesRegex(ConfigError, '普通客户端 Key') as error:
                read_builtin('https://fixture.invalid/admin/', 'https://fixture.invalid', source='magpie')
        self.assertNotIn('已取消', str(error.exception))
        self.assertNotIn('fixture-private', str(error.exception))
        process.assert_called_once()

    def test_magpie_worker_commits_terminal_failure_and_closes_its_capture_window(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            output = root / 'result.json'
            webview = mock.MagicMock()
            window = webview.create_window.return_value
            window.evaluate_js.return_value = {'status': 'failed', 'reason': 'magpie_key_required',
                                               'keys': ['fixture-private']}
            event = mock.Mock()
            event.wait.side_effect = [False, True]
            webview.start.side_effect = lambda capture, **kwargs: capture()
            with mock.patch.dict(sys.modules, {'webview': webview}), \
                 mock.patch('cliproxy_config.browser.Path.home', return_value=root), \
                 mock.patch('cliproxy_config.browser.threading.Event', return_value=event):
                browser_main(['https://fixture.invalid/admin/', 'https://fixture.invalid', str(output), '--magpie'])
            self.assertEqual(json.loads(output.read_bytes()), {'status': 'failed', 'reason': 'magpie_key_required'})
            window.destroy.assert_called_once()
            self.assertNotIn('fixture-private', output.read_text())

    def test_capture_result_only_returns_client_keys_or_known_reason_codes(self):
        result = _capture_state({'status': 'ok', 'keys': ['fixture-client'],
                                 'managementKey': 'fixture-management', 'cookie': 'fixture-cookie'})
        self.assertEqual(result, {'status': 'ok', 'keys': ['fixture-client']})
        self.assertEqual(_capture_state({'status': 'waiting', 'reason': 'invalid_storage',
                                         'message': 'fixture-private'}),
                         {'status': 'waiting', 'reason': 'invalid_storage'})
        for reason in ('fixture-private', {'token': 'fixture-private'}, None):
            self.assertEqual(_capture_state({'reason': reason}), {'status': 'waiting'})
        for keys in (None, [''], ['fixture\nclient'], [{}], ['x' * 8193], ['x'] * 257):
            self.assertEqual(_capture_state({'status': 'ok', 'keys': keys}), {'status': 'ok', 'keys': []})

    def test_both_readers_strip_extra_fields_before_returning(self):
        result = {'status': 'ok', 'keys': ['fixture-client'], 'managementKey': 'fixture-management'}
        def launch(args, **kwargs):
            Path(args[-1]).write_text(json.dumps(result), encoding='utf-8')
            return mock.Mock()
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch):
            self.assertEqual(read_builtin('https://fixture.invalid', 'https://fixture.invalid'),
                             {'status': 'ok', 'keys': ['fixture-client']})
        with mock.patch('cliproxy_config.browser.sys.platform', 'darwin'), \
             mock.patch('cliproxy_config.browser._native_eval', side_effect=[{}, result, {}]):
            self.assertEqual(read_native('https://fixture.invalid', 'Chrome', 'https://fixture.invalid'),
                             {'status': 'ok', 'keys': ['fixture-client']})

    def test_builtin_reports_safe_reason_instead_of_exposing_page_messages(self):
        for reason, expected in (('unsupported_storage', '保存格式'), ('login_required', '可能已失效'),
                                 ('service_unavailable', '无需反复重新登录'),
                                 ('permission_denied', '访问限制'),
                                 ('connection_failed', '网络'), ('unsupported_api', '配置接口')):
            def launch(args, **kwargs):
                Path(args[-1]).write_text(json.dumps({'status': 'cancelled', 'reason': reason,
                    'message': 'fixture-private'}), encoding='utf-8')
                return mock.Mock()
            with self.subTest(reason=reason), \
                 mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch):
                with self.assertRaisesRegex(ConfigError, expected) as error:
                    read_builtin('https://fixture.invalid', 'https://fixture.invalid')
                self.assertNotIn('fixture-private', str(error.exception))

    def test_native_reader_retains_safe_reason_until_the_tab_is_closed(self):
        with mock.patch('cliproxy_config.browser.sys.platform', 'darwin'), \
             mock.patch('cliproxy_config.browser.time.sleep'), \
             mock.patch('cliproxy_config.browser._native_eval', side_effect=[{},
                 {'status': 'waiting', 'reason': 'service_unavailable'}, {'status': 'closed'}, {}]):
            with self.assertRaisesRegex(ConfigError, '无需反复重新登录'):
                read_native('https://fixture.invalid', 'Chrome', 'https://fixture.invalid')

    def test_known_backend_errors_do_not_open_another_login_window_after_timeout(self):
        with mock.patch('cliproxy_config.browser.sys.platform', 'darwin'), \
             mock.patch('cliproxy_config.browser.time.sleep'), \
             mock.patch('cliproxy_config.browser.time.monotonic', side_effect=[0, 0, 181]), \
             mock.patch('cliproxy_config.browser._native_eval', side_effect=[{},
                 {'status': 'waiting', 'reason': 'service_unavailable'}, {}]):
            with self.assertRaisesRegex(ConfigError, '无需反复重新登录') as error:
                read_native('https://fixture.invalid', 'Chrome', 'https://fixture.invalid')
            self.assertNotIsInstance(error.exception, BrowserUnavailable)
        with mock.patch('cliproxy_config.browser.sys.platform', 'darwin'), \
             mock.patch('cliproxy_config.browser.time.sleep'), \
             mock.patch('cliproxy_config.browser.time.monotonic', side_effect=[0, 0, 181]), \
             mock.patch('cliproxy_config.browser._native_eval', side_effect=[{}, {'status': 'waiting'}, {}]):
            with self.assertRaises(BrowserUnavailable):
                read_native('https://fixture.invalid', 'Chrome', 'https://fixture.invalid')

    def test_native_window_worker_only_writes_sanitized_results(self):
        for success in (False, True):
            with self.subTest(success=success), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                output = root / 'result.json'
                webview = mock.MagicMock()
                window = webview.create_window.return_value
                waiting = {'status': 'waiting', 'reason': 'unsupported_storage', 'message': 'fixture-private'}
                results = [waiting]
                if success:
                    results.append({'status': 'ok', 'keys': ['fixture-client'],
                                    'managementKey': 'fixture-management'})
                window.evaluate_js.side_effect = results
                event = mock.Mock()
                event.wait.side_effect = [False] * len(results) + [True]
                webview.start.side_effect = lambda capture, **kwargs: capture()
                with mock.patch.dict(sys.modules, {'webview': webview}), \
                     mock.patch('cliproxy_config.browser.threading.Event', return_value=event):
                    browser_main(['https://fixture.invalid/management.html', 'https://fixture.invalid',
                                  str(output), str(root / 'browser-data')])
                expected = ({'status': 'ok', 'keys': ['fixture-client']} if success else
                            {'status': 'cancelled', 'reason': 'unsupported_storage'})
                self.assertEqual(json.loads(output.read_bytes()), expected)
                if os.name == 'posix':
                    self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                self.assertNotIn('fixture-management', output.read_text())
                self.assertNotIn('fixture-private', output.read_text())
                self.assertIn('保存格式', window.set_title.call_args.args[0])

    def test_frozen_builtin_uses_the_same_browser_reader_entrypoint(self):
        def launch(args, **kwargs):
            Path(args[-1]).write_text('{"status":"ok","keys":["fixture-client"]}', encoding='utf-8')
            return mock.Mock()
        with mock.patch('cliproxy_config.browser.sys.frozen', True, create=True), \
             mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch) as process:
            self.assertEqual(read_builtin('https://fixture.invalid', 'https://fixture.invalid')['keys'],
                             ['fixture-client'])
            self.assertEqual(process.call_args.args[0][:2], [sys.executable, '--browser-reader'])


class BrowserReaderTests(unittest.TestCase):
    def test_native_reader_resets_and_cleans_up_on_success_and_failure(self):
        with mock.patch('cliproxy_config.browser.sys.platform', 'darwin'), \
             mock.patch('cliproxy_config.browser._native_eval', side_effect=[{}, {'status':'ok','keys':['client']}, {}]) as execute:
            self.assertEqual(read_native('https://fixture.invalid/management.html','Brave','https://fixture.invalid')['keys'], ['client'])
            self.assertIn('cleanup', execute.call_args.args[2])
            self.assertTrue(execute.call_args_list[0].kwargs['open_if_missing'])
        with mock.patch('cliproxy_config.browser.sys.platform', 'darwin'), \
             mock.patch('cliproxy_config.browser._native_eval', side_effect=[{}, {'status':'closed'}, {}]) as execute:
            with self.assertRaisesRegex(ConfigError, '取消'):
                read_native('https://fixture.invalid/management.html','Chrome','https://fixture.invalid')
            self.assertIn('cleanup', execute.call_args.args[2])

    def test_applescript_uses_arguments_and_hides_browser_error_details(self):
        with mock.patch('cliproxy_config.browser.subprocess.run', return_value=mock.Mock(returncode=0, stdout='{"status":"ok","keys":[]}')) as run:
            self.assertEqual(_native_eval('https://fixture.invalid/management.html','Chrome','some_script()')['status'],'ok')
            args=run.call_args.args[0]
            self.assertEqual(args[0], '/usr/bin/osascript')
            self.assertIn('some_script()', args)
            self.assertNotIn('some_script()', run.call_args.kwargs['input'])
        with mock.patch('cliproxy_config.browser.subprocess.run', return_value=mock.Mock(returncode=1,stderr='secret')):
            with self.assertRaises(BrowserUnavailable) as result:
                _native_eval('https://fixture.invalid','Brave','some_script()')
            self.assertNotIn('secret',str(result.exception))

    def test_cancel_and_missing_runtime_are_distinguished(self):
        def launch(args,**kw):
            Path(args[-1]).write_text('{"status":"cancelled"}', encoding='utf-8')
            return mock.Mock()
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch):
            with self.assertRaisesRegex(ConfigError, '已取消'):
                read_builtin('https://fixture.invalid','https://fixture.invalid')
        with mock.patch('cliproxy_config.browser.subprocess.Popen', return_value=mock.Mock()):
            with self.assertRaisesRegex(ConfigError, '无法启动'):
                read_builtin('https://fixture.invalid','https://fixture.invalid')

    def test_malformed_native_and_builtin_results_have_clear_errors(self):
        with mock.patch('cliproxy_config.browser.subprocess.run', return_value=mock.Mock(returncode=0, stdout='[]')):
            with self.assertRaises(BrowserUnavailable):
                _native_eval('https://fixture.invalid/management.html', 'Chrome', 'script()')
        for value in ('[]', '{broken'):
            def launch(args, **kwargs):
                Path(args[-1]).write_text(value, encoding='utf-8')
                return mock.Mock()
            with self.subTest(value=value), mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch):
                with self.assertRaisesRegex(ConfigError, '无效数据'):
                    read_builtin('https://fixture.invalid', 'https://fixture.invalid')

    @unittest.skipUnless(sys.platform == 'darwin', 'Real WebKit integration requires macOS')
    def test_real_webview_reads_xhr_and_fetch_without_a_cli_or_extension(self):
        for transport in ('xhr','fetch','saved-login','obfuscated-login','obfuscated-login-v2','fetch-url','subpath'):
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary).resolve()
                method = ("const x=new XMLHttpRequest();x.open('GET','/v0/management/config');"
                          "x.setRequestHeader('Authorization','Bearer fixture-management');x.send();") if transport=='xhr' else (
                          "fetch('/v0/management/config',{headers:{Authorization:'Bearer fixture-management'}});")
                prefix = '/proxy' if transport == 'subpath' else ''
                if transport == 'fetch-url':
                    method = "fetch(new URL('/v0/management/config',location.origin),{headers:{Authorization:'Bearer fixture-management'}});"
                if prefix:
                    method = method.replace('/v0/management/config', prefix+'/v0/management/config')
                    method = "fetch('/v0/management/config',{headers:{Authorization:'Bearer fixture-management'}});" + method
                if transport in ('saved-login','obfuscated-login','obfuscated-login-v2'):
                    legacy = transport == 'obfuscated-login'
                    mask = "'cli-proxy-api-webui::secure-storage|'+location.host" + ("+'|'+navigator.userAgent" if legacy else '')
                    version = 'v1' if legacy else 'v2'
                    method = """let data=JSON.stringify({state:{apiBase:location.origin,managementKey:'fixture-management'}});
                    OBFUSCATE
                    localStorage.setItem('cli-proxy-auth',data);""".replace('OBFUSCATE',
                        f"const mask=new TextEncoder().encode({mask});"
                        "const bytes=new TextEncoder().encode(data);"
                        f"data='enc::{version}::'+btoa(String.fromCharCode(...bytes.map((n,i)=>n^mask[i%mask.length])));"
                        if transport.startswith('obfuscated-login') else '')
                class Handler(BaseHTTPRequestHandler):
                    def do_GET(self):
                        self.send_response(200)
                        if self.path.startswith((prefix+'/v0/management/',prefix+'/v8/management/')):
                            self.send_header('Content-Type','application/json');self.end_headers()
                            self.wfile.write(b'{"access":{"api-keys":["fixture-client"]},"management":{"secret-key":"never-export"}}')
                        elif prefix and self.path.startswith('/v0/management/'):
                            self.send_header('Content-Type','application/json');self.end_headers()
                            self.wfile.write(b'{"api-keys":["wrong-scope-client"]}')
                        else:
                            self.send_header('Content-Type','text/html');self.end_headers()
                            body=method if transport in ('saved-login','obfuscated-login','obfuscated-login-v2') else 'setTimeout(()=>{'+method+'},1500);'
                            self.wfile.write(('<title>Local browser test</title><script>'+body+'</script>').encode())
                    def log_message(self,*args): pass
                server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
                thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                origin='http://127.0.0.1:'+str(server.server_port)
                output=root/'result.json'
                try:
                    result=subprocess.run([sys.executable,'-m','cliproxy_config.browser',
                        origin+prefix+'/management.html#/config',origin,str(output),str(root/'browser-data')],
                        capture_output=True,timeout=20)
                    self.assertEqual(result.returncode,0,result.stderr.decode()[-500:])
                    self.assertEqual(json.loads(output.read_bytes()),{'status':'ok','keys':['fixture-client']})
                    self.assertNotIn('never-export',output.read_text(encoding='utf-8'))
                    self.assertEqual(output.stat().st_mode & 0o777,0o600)
                finally:
                    server.shutdown();server.server_close();thread.join(timeout=2)


class InitialPageLoadTests(unittest.TestCase):
    def guard(self):
        window = mock.Mock()
        window.events.loaded.is_set.return_value = False
        finished = mock.Mock()
        finished.wait.return_value = False
        failed = mock.Mock()
        return _InitialPageLoad(window, 'https://fixture.invalid/login#entry', finished, failed), window, finished, failed

    def test_missing_initial_load_expires_without_evaluating_javascript(self):
        guard, window, finished, failed = self.guard()
        with mock.patch('cliproxy_config.browser.time.monotonic', side_effect=[0, 15.01]):
            guard.on_shown()
        failed.assert_called_once_with()
        window.evaluate_js.assert_not_called()
        self.assertTrue(guard.failed)
        guard.on_response(SimpleNamespace(url='https://fixture.invalid/login', status_code=500))
        failed.assert_called_once()

    def test_loaded_login_form_has_no_login_time_limit(self):
        guard, window, finished, failed = self.guard()
        guard.on_loaded()
        with mock.patch('cliproxy_config.browser.time.monotonic', return_value=1000) as clock:
            guard.on_shown()
        clock.assert_called_once()
        failed.assert_not_called()
        window.load_html.assert_not_called()

    def test_closed_window_wakes_watchdog_without_late_failure(self):
        guard, window, finished, failed = self.guard()
        def close(_):
            guard.cancel()
            return True
        finished.wait.side_effect = close
        guard.on_shown()
        failed.assert_not_called()
        window.load_html.assert_not_called()

    def test_native_login_status_and_api_errors_do_not_replace_the_login_page(self):
        guard, _, _, failed = self.guard()
        for url, status in [('https://fixture.invalid/login', 401), ('https://fixture.invalid/login', 403),
                            ('https://fixture.invalid/api/state', 401), ('https://fixture.invalid/api/state', 500),
                            ('https://other.invalid/login', 500)]:
            guard.on_response(SimpleNamespace(url=url, status_code=status))
        failed.assert_not_called()
        guard.on_response(SimpleNamespace(url='https://fixture.invalid/login', status_code=503))
        failed.assert_called_once()

    def test_only_exact_http_loopback_endpoint_gets_an_unauthenticated_tcp_probe(self):
        connection = mock.MagicMock()
        with mock.patch('cliproxy_config.browser.socket.create_connection', return_value=connection) as connect:
            self.assertTrue(_local_magpie_available('http://127.0.0.1:51595/'))
            connect.assert_called_once_with(('127.0.0.1', 51595), timeout=3)
            connection.__exit__.assert_called_once()
        for page in ('https://127.0.0.1:51595/', 'http://fixture.invalid/', 'https://fixture.invalid/'):
            with self.subTest(page=page), mock.patch('cliproxy_config.browser.socket.create_connection') as connect:
                self.assertTrue(_local_magpie_available(page))
                connect.assert_not_called()
        with mock.patch('cliproxy_config.browser.socket.create_connection', side_effect=ConnectionRefusedError('fixture-private')):
            self.assertFalse(_local_magpie_available('http://127.0.0.1:51595/'))

    def test_refused_local_magpie_connection_returns_fixed_reason_without_opening_window(self):
        for login_only in (False, True):
            with self.subTest(login_only=login_only), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary).resolve() / 'result.json'
                webview = mock.MagicMock()
                args = ['http://127.0.0.1:51595/', 'http://127.0.0.1:51595', str(output), '--magpie']
                if login_only:
                    args.append('--login-only')
                with mock.patch.dict(sys.modules, {'webview': webview}), \
                        mock.patch('cliproxy_config.browser._local_magpie_available', return_value=False), \
                        mock.patch('cliproxy_config.browser._reader_script') as reader:
                    browser_main(args)
                self.assertEqual(json.loads(output.read_bytes()), {'status': 'waiting', 'reason': 'magpie_connection_failed'})
                webview.create_window.assert_not_called()
                reader.assert_not_called()
                self.assertNotIn('127.0.0.1', output.read_text())

    def test_parent_reports_fixed_page_and_connection_failures_for_both_modes(self):
        for login_only in (False, True):
            for reason, expected in (('page_load_failed', '后台页面未能加载'),
                                     ('magpie_connection_failed', '本地后台未运行或地址已过期')):
                def child(arguments, **kwargs):
                    Path(arguments[5]).write_text(json.dumps({'status': 'cancelled', 'reason': reason,
                                                              'message': 'fixture-private', 'cookie': 'fixture-cookie'}))
                    return mock.Mock()
                with self.subTest(login_only=login_only, reason=reason), \
                        mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=child):
                    with self.assertRaisesRegex(ConfigError, expected) as error:
                        read_builtin('http://127.0.0.1:51595/', 'http://127.0.0.1:51595', source='magpie', login_only=login_only)
                    self.assertNotIn('fixture-private', str(error.exception))
                    self.assertNotIn('fixture-cookie', str(error.exception))

    def test_worker_preserves_failure_until_user_closes_both_window_modes(self):
        class Hook:
            def __init__(self):
                self.callbacks = []
                self.set = False
            def __iadd__(self, callback):
                self.callbacks.append(callback)
                return self
            def is_set(self):
                return self.set
            def emit(self, *args):
                self.set = True
                for callback in self.callbacks:
                    callback(*args)
        for login_only in (False, True):
            with self.subTest(login_only=login_only), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                output = root / 'result.json'
                webview = mock.MagicMock()
                window = webview.create_window.return_value
                window.events = SimpleNamespace(shown=Hook(), loaded=Hook(), response_received=Hook(), closed=Hook())
                def start(*args, **kwargs):
                    window.events.response_received.emit(SimpleNamespace(url='https://fixture.invalid/login', status_code=503,
                                                                          headers={'private': 'fixture-private'}))
                    if args:
                        args[0]()
                    window.destroy.assert_not_called()
                    window.events.closed.emit()
                webview.start.side_effect = start
                args = ['https://fixture.invalid/login', 'https://fixture.invalid', str(output), '--magpie']
                if login_only:
                    args.append('--login-only')
                with mock.patch.dict(sys.modules, {'webview': webview}), \
                        mock.patch('cliproxy_config.browser.Path.home', return_value=root):
                    browser_main(args)
                self.assertEqual(json.loads(output.read_bytes()), {'status': 'cancelled', 'reason': 'page_load_failed'})
                window.load_html.assert_called_once()
                window.evaluate_js.assert_not_called()
                html = window.load_html.call_args.args[0]
                self.assertIn('关闭此窗口', html)
                self.assertNotIn('fixture.invalid', html)
                self.assertNotIn('fixture-private', html)
                window.destroy.assert_not_called()


class BrowserResultLifecycleTests(unittest.TestCase):
    def test_wait_error_reaps_the_owned_helper_without_exposing_exception(self):
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch('cliproxy_config.browser.subprocess.Popen', return_value=process), \
                mock.patch('cliproxy_config.browser._wait_browser_result',
                           side_effect=OSError('fixture-private')):
            with self.assertRaisesRegex(ConfigError, '无法启动内置登录窗口') as error:
                read_builtin('https://fixture.invalid/', 'https://fixture.invalid')
        self.assertNotIn('fixture-private', str(error.exception))
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=5)

    def test_interrupted_wait_reaps_only_its_actual_child(self):
        launch = subprocess.Popen
        children = []
        def own_child(*args, **kwargs):
            child = launch([sys.executable, '-c', 'import time; time.sleep(30)'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            children.append(child)
            return child
        try:
            with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=own_child), \
                    mock.patch('cliproxy_config.browser._wait_browser_result', side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    read_builtin('https://fixture.invalid/', 'https://fixture.invalid')
            self.assertIsNotNone(children[0].poll())
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)

    def test_committed_result_gets_three_seconds_to_exit_naturally(self):
        process = mock.Mock()
        def launch(arguments, **kwargs):
            Path(arguments[5]).write_text('{"status":"ok","keys":["fixture-client"]}')
            return process
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch):
            self.assertEqual(read_builtin('https://fixture.invalid/', 'https://fixture.invalid'),
                             {'status': 'ok', 'keys': ['fixture-client']})
        process.wait.assert_called_once_with(timeout=3)
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    def test_committed_failure_reaps_hung_helper_and_preserves_fixed_reason(self):
        process = mock.Mock()
        process.wait.side_effect = [subprocess.TimeoutExpired('fixture', 3), 0]
        def launch(arguments, **kwargs):
            Path(arguments[5]).write_text(json.dumps({'status': 'cancelled', 'reason': 'page_load_failed',
                                                     'message': 'fixture-private'}))
            return process
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch):
            with self.assertRaisesRegex(ConfigError, '后台页面未能加载') as error:
                read_builtin('https://fixture.invalid/', 'https://fixture.invalid', source='magpie', login_only=True)
        self.assertNotIn('fixture-private', str(error.exception))
        self.assertEqual(process.wait.call_args_list, [mock.call(timeout=3), mock.call(timeout=5)])
        process.terminate.assert_called_once()
        process.kill.assert_not_called()

    def test_committed_result_kills_only_its_helper_when_terminate_is_insufficient(self):
        process = mock.Mock()
        process.wait.side_effect = [subprocess.TimeoutExpired('fixture', 3), subprocess.TimeoutExpired('fixture', 5), 0]
        def launch(arguments, **kwargs):
            Path(arguments[5]).write_text('{"status":"ok","keys":["fixture-client"]}')
            return process
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch):
            self.assertEqual(read_builtin('https://fixture.invalid/', 'https://fixture.invalid')['keys'], ['fixture-client'])
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(process.wait.call_args_list, [mock.call(timeout=3), mock.call(timeout=5), mock.call(timeout=5)])

    def test_login_only_has_no_deadline_before_the_user_closes_and_commits(self):
        process = mock.Mock()
        pending = {'polls': 0}
        def launch(arguments, **kwargs):
            output = Path(arguments[5])
            def wait(*, timeout):
                if timeout == .2:
                    pending['polls'] += 1
                    if pending['polls'] == 4:
                        output.write_text('{"status":"closed"}')
                    raise subprocess.TimeoutExpired('fixture', timeout)
                self.assertEqual(timeout, 3)
                return 0
            process.wait.side_effect = wait
            return process
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch), \
                mock.patch('cliproxy_config.browser.time.monotonic', side_effect=AssertionError('login-only has no total clock')):
            self.assertEqual(read_builtin('https://fixture.invalid/', 'https://fixture.invalid', source='magpie', login_only=True),
                             {'status': 'closed'})
        self.assertEqual(pending['polls'], 4)
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    def test_regular_capture_still_stops_at_its_total_three_hundred_second_deadline(self):
        process = mock.Mock()
        process.wait.side_effect = [subprocess.TimeoutExpired('fixture', .2), 0]
        with mock.patch('cliproxy_config.browser.subprocess.Popen', return_value=process), \
                mock.patch('cliproxy_config.browser.time.monotonic', side_effect=[0, 0, 301]):
            with self.assertRaisesRegex(ConfigError, '等待登录超时'):
                read_builtin('https://fixture.invalid/', 'https://fixture.invalid')
        process.terminate.assert_called_once()
        process.kill.assert_not_called()
        self.assertEqual(process.wait.call_args_list, [mock.call(timeout=.2), mock.call(timeout=5)])

    def test_child_exit_and_result_commit_during_poll_need_no_extra_grace_wait(self):
        process = mock.Mock()
        def launch(arguments, **kwargs):
            def wait(*, timeout):
                Path(arguments[5]).write_text('{"status":"closed"}')
                return 0
            process.wait.side_effect = wait
            return process
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch):
            self.assertEqual(read_builtin('https://fixture.invalid/', 'https://fixture.invalid', source='magpie', login_only=True),
                             {'status': 'closed'})
        process.wait.assert_called_once_with(timeout=.2)
        process.terminate.assert_not_called()

    def test_exit_race_after_grace_still_reaps_without_losing_result(self):
        process = mock.Mock()
        process.wait.side_effect = [subprocess.TimeoutExpired('fixture', 3), 0]
        process.terminate.side_effect = ProcessLookupError('already exited')
        def launch(arguments, **kwargs):
            Path(arguments[5]).write_text('{"status":"ok","keys":["fixture-client"]}')
            return process
        with mock.patch('cliproxy_config.browser.subprocess.Popen', side_effect=launch):
            self.assertEqual(read_builtin('https://fixture.invalid/', 'https://fixture.invalid')['keys'], ['fixture-client'])
        process.wait.assert_has_calls([mock.call(timeout=3), mock.call(timeout=5)])
