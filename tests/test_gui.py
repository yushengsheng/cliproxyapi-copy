from pathlib import Path
import os
import tempfile
import threading
import time
from types import MethodType, SimpleNamespace
import unittest
from unittest import mock

from cliproxy_config.agents import AGENTS
from cliproxy_config.crypto import ConfigError, decrypt, encrypt
from cliproxy_config.gateway import Gateway, make_connection
from cliproxy_config.gui import API_TARGET_LABEL, TARGET_LABELS, App, main
from cliproxy_config.model_selection import ModelSelection
from test_config import PASSWORD
from model_fixtures import model_row


class ModelTreeProjectionTests(unittest.TestCase):
    class Variable:
        def __init__(self, value=''):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    class Tree:
        def __init__(self):
            self.rows = {}
            self.visible = ()
            self.focused = ''
            self.highlighted = ()
            self.calls = []
            self.scroll = .25
            self.focus_reads = 0
            self.selection_reads = 0

        def insert(self, parent, position, *, iid, **options):
            self.calls.append(('insert', iid))
            if iid in self.rows:
                raise AssertionError('Duplicate model row')
            self.rows[iid] = options
            self.visible += (iid,)

        def delete(self, *items):
            self.calls.append(('delete', items))
            for item in items:
                del self.rows[item]
            self.visible = tuple(item for item in self.visible if item not in items)
            self.highlighted = tuple(item for item in self.highlighted if item not in items)
            if self.focused in items:
                self.focused = ''

        def item(self, item, **options):
            self.calls.append(('item', item))
            self.rows[item].update(options)

        def set_children(self, parent, *items):
            self.calls.append(('set_children', items))
            if any(item not in self.rows for item in items):
                raise AssertionError('Unknown visible model row')
            self.visible = items

        def focus(self, item=None):
            if item is not None:
                self.focused = item
            else:
                self.focus_reads += 1
            return self.focused

        def selection(self):
            self.selection_reads += 1
            return self.highlighted

        def selection_remove(self, *items):
            self.highlighted = tuple(item for item in self.highlighted if item not in items)

        def selection_set(self, item):
            self.highlighted = (item,)

        def exists(self, item):
            return item in self.rows

        def focus_set(self):
            pass

        def yview(self):
            return (self.scroll, 1.0)

        def yview_moveto(self, position):
            self.scroll = position

    def setUp(self):
        from cliproxy_config.model_selection import ModelSelection
        rows = tuple({'id': f'model-{index}', 'owned_by': 'even-owner' if index % 2 == 0 else 'odd-owner'}
                     for index in range(12))
        selection = ModelSelection()
        selection.use_gateway(Gateway('https://fixture.invalid/v1', ('fixture-key',), rows))
        self.app = SimpleNamespace(selection=selection, search=self.Variable(), tree=self.Tree(),
            count=self.Variable(), model=self.Variable(), defaults=mock.Mock(), empty=mock.Mock(),
            busy=False, _clear_preview=mock.Mock(), keys=mock.Mock(), key_choice=self.Variable(),
            _tree_models=None, _tree_search=(), _tree_visible=(), _tree_tags={},
            _tree_selected=set(), _tree_query=None)
        for name in ('_render_models', '_selection_changed', '_toggle', '_toggle_keyboard',
                     '_select_all', '_source_changed'):
            setattr(self.app, name, MethodType(getattr(App, name), self.app))

    def assert_no_rebuild(self):
        self.assertFalse(any(name in ('insert', 'delete') for name, _ in self.app.tree.calls))

    def test_first_visible_rows_are_already_in_order_without_resetting_the_projection(self):
        self.app.search.set('not-found')
        self.app._render_models()
        self.app.search.set('even-owner')
        self.app._render_models()
        expected = tuple(str(index) for index in range(0, 12, 2))
        self.assertEqual(self.app.tree.visible, expected)
        self.assertEqual(self.app.tree.calls, [('insert', item) for item in expected])
        self.assertEqual(self.app.tree.focus_reads, 0)
        self.assertEqual(self.app.tree.selection_reads, 0)
        self.app.tree.calls.clear()
        self.app.search.set('')
        self.app._render_models()
        self.assertIn(('set_children', tuple(str(index) for index in range(12))), self.app.tree.calls)

    def test_one_toggle_updates_one_row_and_preserves_order_scroll_and_default(self):
        self.app._render_models()
        self.app.tree.calls.clear()
        self.app._toggle('8')
        self.assertEqual(self.app.tree.calls, [('item', '8')])
        self.assertEqual(self.app.tree.rows['8']['values'][0], '☑')
        self.assertEqual(self.app.tree.rows['8']['tags'], ('checked',))
        self.assertEqual(self.app.tree.visible, tuple(str(index) for index in range(12)))
        self.assertEqual(self.app.tree.scroll, .25)
        self.assertEqual(self.app.model.get(), 'model-8')
        self.assertEqual(self.app.tree.focus(), '8')

    def test_search_reuses_rows_preserves_checks_and_clears_hidden_keyboard_focus(self):
        self.app._render_models()
        self.app._toggle('3')
        self.app.tree.calls.clear()
        self.app.search.set('even-owner')
        self.app._render_models()
        self.assert_no_rebuild()
        self.assertEqual(self.app.tree.visible, tuple(str(index) for index in range(0, 12, 2)))
        self.assertEqual(self.app.tree.focus(), '')
        self.assertEqual(self.app.tree.selection(), ())
        self.app._toggle_keyboard(None)
        self.assertEqual(self.app.selection.selected, {'model-3'})
        for position, item in enumerate(self.app.tree.visible):
            self.assertEqual(self.app.tree.rows[item]['tags'], ('odd' if position % 2 else 'even',))
        self.app.search.set('')
        self.app._render_models()
        self.assert_no_rebuild()
        self.assertEqual(self.app.tree.rows['3']['values'][0], '☑')
        self.assertEqual(self.app.model.get(), 'model-3')

    def test_select_all_under_filter_updates_hidden_rows_and_keeps_full_choices(self):
        self.app._render_models()
        self.app.search.set('even-owner')
        self.app._render_models()
        self.app._select_all(True)
        self.assertEqual(len(self.app.selection.selected), 12)
        self.assertEqual(self.app.defaults.tk.call.call_args.args,
                         (self.app.defaults._w, 'configure', '-values', self.app.selection.choices))
        self.assertTrue(all(row['values'][0] == '☑' for row in self.app.tree.rows.values()))
        self.app._select_all(False)
        self.app.search.set('')
        self.app._render_models()
        for position, item in enumerate(self.app.tree.visible):
            self.assertEqual(self.app.tree.rows[item]['values'][0], '☐')
            self.assertEqual(self.app.tree.rows[item]['tags'], ('odd' if position % 2 else 'even',))
        self.assertEqual(self.app.model.get(), '')

    def test_filtered_source_creates_rows_on_demand_and_cleans_detached_rows(self):
        self.app.search.set('model-1')
        self.app._render_models()
        self.assertEqual(set(self.app.tree.rows), {'1', '10', '11'})
        self.app.search.set('')
        self.app._render_models()
        self.assertEqual(len(self.app.tree.rows), 12)
        self.app.search.set('even-owner')
        self.app._render_models()
        self.app._source_changed()
        self.assertEqual(self.app.tree.rows, {})
        self.assertEqual(self.app.tree.visible, ())
        for index in range(20):
            rows = ({'id': f'replacement-{index}', 'owned_by': 'even-owner'},)
            self.app.selection.use_gateway(Gateway('https://fixture.invalid/v1', ('fixture-key',), rows))
            self.app._render_models()
            self.assertEqual(self.app.tree.rows['0']['values'][1], f'replacement-{index}')
            self.assertEqual(set(self.app.tree.rows), {'0'})

    def test_equivalent_search_does_not_change_tree_projection(self):
        self.app._render_models()
        self.app.search.set(' EVEN-OWNER ')
        self.app._render_models()
        self.app.tree.calls.clear()
        self.app.search.set('even-owner')
        self.app._render_models()
        self.assertEqual(self.app.tree.calls, [])

    def test_default_choices_use_native_tcl_lists_for_special_model_names(self):
        import tkinter
        tcl = tkinter.Tcl()
        tcl.eval('proc fixture_combo {operation option values} {set ::fixture_choices $values}')
        self.app.defaults = SimpleNamespace(tk=tcl, _w='fixture_combo')
        names = ('model with spaces', 'model{braces}', r'model\backslash', '模型中文',
                 'model"quote', '[set ::unexpected 1]')
        rows = tuple({'id': name, 'owned_by': 'fixture'} for name in names)
        self.app.selection.use_gateway(Gateway('https://fixture.invalid/v1', ('fixture-key',), rows))
        self.app._render_models()
        self.app._select_all(True)
        self.assertEqual(tcl.splitlist(tcl.getvar('fixture_choices')), names)
        self.assertEqual(tcl.eval('info exists ::unexpected'), '0')
        self.app._toggle('2')
        self.assertEqual(tcl.splitlist(tcl.getvar('fixture_choices')), names[:2] + names[3:])


class DesktopErrorHandlingTests(unittest.TestCase):
    def test_cli_self_check_uses_disposable_preferences(self):
        import io
        with mock.patch('sys.argv', ['launch.py', '--self-check']), \
             mock.patch('cliproxy_config.gui.App') as create, \
             mock.patch('cliproxy_config.self_check.run_self_check', return_value={'status': 'ok'}), \
             mock.patch('sys.stdout', new_callable=io.StringIO):
            main()
        preferences = create.call_args.kwargs['preferences_path']
        self.assertEqual(preferences.name, 'preferences.json')
        self.assertFalse(preferences.parent.exists())
        create.return_value.withdraw.assert_called_once()
        create.return_value.destroy.assert_called_once()
        create.return_value.mainloop.assert_not_called()

    def test_unreadable_configuration_is_reported_before_preview_or_import(self):
        for method, preparation in ((App._preview, 'preview_agent'),
                                    (App._apply, 'prepare_agent_import')):
            with self.subTest(operation=method.__name__):
                app = mock.Mock(busy=False, result_window=None)
                app._agent_id.return_value = 'codex'
                app._target.return_value = Path(tempfile.gettempdir()) / 'fixture-client'
                def run(worker, done, status, failed=None, **options):
                    try:
                        value = worker()
                    except ConfigError as error:
                        app._error(str(error))
                    else:
                        done(value)
                app._run.side_effect = run
                with mock.patch('cliproxy_config.gui.' + preparation,
                                side_effect=PermissionError('private fixture detail')):
                    method(app)
                app._error.assert_called_once_with('无法读取目标软件配置，请检查目录权限和文件状态。')
                app._password.assert_not_called()
                app._backup_location.assert_not_called()
                app._run.assert_called_once()
                self.assertFalse(app.busy)

    def test_invalid_saved_directory_falls_back_to_home(self):
        app = mock.Mock(preferences={'export_directory': 'fixture-directory'})
        home = Path(tempfile.gettempdir()) / 'fixture-home'
        for failure in (OSError('unavailable'), RuntimeError('unknown home'), ValueError('invalid')):
            with self.subTest(error=type(failure).__name__), \
                 mock.patch('cliproxy_config.gui.Path.home', return_value=home), \
                 mock.patch('cliproxy_config.gui.Path.expanduser', side_effect=failure):
                self.assertEqual(App._initial_directory(app, 'export'), str(home))
        with mock.patch('cliproxy_config.gui.Path.is_dir', side_effect=OSError('unavailable')):
            self.assertEqual(App._initial_directory(app, 'export'), str(Path.home()))


class SourceAndClientRoutingTests(unittest.TestCase):
    Variable = ModelTreeProjectionTests.Variable

    def source_app(self, source='Magpie'):
        url = 'http://127.0.0.1:51595/' if source == 'Magpie' else 'https://fixture.invalid/management.html#/'
        app = SimpleNamespace(busy=False, source=self.Variable(source), url=self.Variable(url),
            browser=self.Variable('内置登录窗口'), magpie_base_url=self.Variable('https://fixture.invalid/v1'),
            magpie_api_key=self.Variable('fixture-magpie-key'), _api_client=None, _source_changed=mock.Mock(), _run=mock.Mock())
        app._source_id = MethodType(App._source_id, app)
        return app

    def test_magpie_source_uses_explicit_api_settings_and_preserves_cli_reader(self):
        for source in ('Magpie', 'CLIProxyAPI'):
            with self.subTest(source=source):
                app = self.source_app(source)
                gateway = object()
                with mock.patch('cliproxy_config.gui.read_magpie', return_value=gateway) as magpie, \
                     mock.patch('cliproxy_config.gui.read_browser', return_value=gateway) as cli:
                    App._fetch(app)
                    result = app._run.call_args.args[0]()
                self.assertIs(result[0], gateway)
                if source == 'Magpie':
                    magpie.assert_called_once_with('http://127.0.0.1:51595/', '内置登录窗口',
                        base_url='https://fixture.invalid/v1', api_key='fixture-magpie-key')
                    cli.assert_not_called()
                else:
                    cli.assert_called_once_with('https://fixture.invalid/management.html#/', '内置登录窗口')
                    magpie.assert_not_called()

    def test_magpie_external_browser_falls_back_only_once(self):
        from cliproxy_config.browser import BrowserUnavailable
        app = self.source_app()
        app.browser.set('Chrome')
        gateway = object()
        with mock.patch('cliproxy_config.gui.read_magpie', side_effect=[BrowserUnavailable('fixture'), gateway]) as reader:
            App._fetch(app)
            result = app._run.call_args.args[0]()
        self.assertEqual(result, (gateway, '内置登录窗口'))
        self.assertEqual([call.args[1] for call in reader.call_args_list], ['Chrome', '内置登录窗口'])

    def test_magpie_login_uses_one_worker_and_keeps_current_models(self):
        app = self.source_app()
        app.status = self.Variable()
        app.selection = SimpleNamespace(selected={'fixture-model'})
        with mock.patch('cliproxy_config.gui.open_magpie_login') as login:
            App._open_magpie_login(app)
            login.assert_not_called()
            app._run.call_args.args[0]()
            app._run.call_args.args[1](None)
        login.assert_called_once_with('http://127.0.0.1:51595/')
        self.assertEqual(app.selection.selected, {'fixture-model'})
        app._source_changed.assert_not_called()
        app._run.assert_called_once()

    def test_preferences_keep_source_addresses_separate_and_never_store_magpie_key(self):
        import json
        with tempfile.TemporaryDirectory() as folder:
            app = self.source_app()
            app._source_addresses = {'cliproxyapi': 'https://fixture.invalid/management.html#/', 'magpie': ''}
            app.preferences = {'magpie_api_key': 'discard-old-value'}
            app._api_client = SimpleNamespace(client_id='fixture-2')
            app.preferences_path = Path(folder).resolve() / 'preferences.json'
            for field in ('backup_enabled', 'backup_encrypted', 'export_encrypted'):
                setattr(app, field, self.Variable(True))
            self.assertTrue(App._save_preferences(app))
            saved = json.loads(app.preferences_path.read_text(encoding='utf-8'))
            self.assertEqual(saved['source'], 'magpie')
            self.assertEqual(saved['url'], 'https://fixture.invalid/management.html#/')
            self.assertEqual(saved['magpie_url'], 'http://127.0.0.1:51595/')
            self.assertEqual(saved['magpie_base_url'], 'https://fixture.invalid/v1')
            self.assertEqual(saved['api_client_id'], 'fixture-2')
            self.assertNotIn('magpie_api_key', saved)
            self.assertNotIn('fixture-magpie-key', app.preferences_path.read_text(encoding='utf-8'))

    def test_invalid_saved_magpie_addresses_do_not_persist_url_credentials(self):
        import json
        with tempfile.TemporaryDirectory() as folder:
            app = self.source_app()
            app.url.set('http://127.0.0.1:51595/?key=fixture-query-secret')
            app.magpie_base_url.set('https://fixture.invalid/v1?key=fixture-query-secret')
            app._source_addresses = {'cliproxyapi': '', 'magpie': ''}
            app.preferences = {}
            app.preferences_path = Path(folder).resolve() / 'preferences.json'
            for field in ('backup_enabled', 'backup_encrypted', 'export_encrypted'):
                setattr(app, field, self.Variable(True))
            self.assertTrue(App._save_preferences(app))
            serialized = app.preferences_path.read_text(encoding='utf-8')
            self.assertNotIn('fixture-query-secret', serialized)
            self.assertEqual(json.loads(serialized)['magpie_base_url'], '')

    def test_source_switch_restores_address_and_clears_explicit_key(self):
        app = self.source_app('CLIProxyAPI')
        app.url.set('https://fixture.invalid/management.html#/')
        app._active_source = 'cliproxyapi'
        app._source_addresses = {'cliproxyapi': '', 'magpie': 'http://127.0.0.1:51595/'}
        app._sync_source_controls = mock.Mock()
        app.source.set('Magpie')
        App._source_kind_changed(app)
        self.assertEqual(app.url.get(), 'http://127.0.0.1:51595/')
        self.assertEqual(app.magpie_api_key.get(), '')
        app.source.set('CLIProxyAPI')
        App._source_kind_changed(app)
        self.assertEqual(app.url.get(), 'https://fixture.invalid/management.html#/')

    def test_magpie_key_refresh_uses_magpie_catalog(self):
        gateway = SimpleNamespace(base_url='https://fixture.invalid/v1', keys=('fixture-key',), source='magpie')
        app = SimpleNamespace(busy=False, keys=mock.Mock(), model=self.Variable(), defaults=mock.Mock(),
            selection=mock.Mock(gateway=gateway), _render_models=mock.Mock(), _clear_preview=mock.Mock(),
            _run=mock.Mock())
        app.keys.current.return_value = 0
        app.selection.switch_key.return_value = True
        with mock.patch('cliproxy_config.gui.fetch_models', return_value=()) as fetch:
            App._key_changed(app)
            app._run.call_args.args[0]()
        fetch.assert_called_once_with('https://fixture.invalid/v1', 'fixture-key', source='magpie')

    def test_unavailable_api_client_does_not_change_official_directory(self):
        app = self.client_app('official-fixture')
        App._api_client_ready(app, SimpleNamespace(available=False, directory=Path('api-fixture'), notes=('未创建。',)))
        self.assertEqual(app.directory.get(), 'official-fixture')
        App._api_client_ready(app, SimpleNamespace(available=True, directory=Path('api-fixture'), notes=('已发现。',)))
        self.assertEqual(app.directory.get(), 'api-fixture')
        self.assertEqual(app.agent.get(), API_TARGET_LABEL)
        self.assertEqual(app._original_codex_directory, 'official-fixture')

    def client_app(self, directory):
        app = SimpleNamespace(agent=self.Variable(AGENTS['codex'].label),
            directory=self.Variable(str(directory)), status=self.Variable(), api_client_name=self.Variable(),
            _active_target=AGENTS['codex'].label, _original_codex_directory='', _api_client=None,
            _api_clients=(), _api_client_choices={}, _api_selection_required=False, api_client_choice=self.Variable(),
            api_client_combo=mock.Mock(), target_choice=self.Variable(), _target_api_choices={}, agent_combo=mock.Mock(),
            backup_enabled=self.Variable(False), backup_encrypted=self.Variable(False),
            preferences={}, busy=False, _error=mock.Mock(), _run=mock.Mock(),
            _clear_preview=mock.Mock(), _discover_api_client=mock.Mock(), _sync_login_controls=mock.Mock())
        app._agent_id = MethodType(App._agent_id, app)
        app._target = MethodType(App._target, app)
        app._api_display_name = MethodType(App._api_display_name, app)
        app._api_identity = App._api_identity
        app._payload_reader = lambda: app._payload
        for name in ('_api_context', '_set_api_clients', '_remember_api_client', '_choose_api_client',
                     '_api_selection_needed', '_api_client_changed', '_api_client_ready', '_sync_target_choices',
                     '_operation_context'):
            setattr(app, name, MethodType(getattr(App, name), app))
        return app

    def test_api_target_has_distinct_label_and_reuses_codex_adapter(self):
        self.assertEqual(TARGET_LABELS[:2], (AGENTS['codex'].label, API_TARGET_LABEL))
        self.assertEqual(len(TARGET_LABELS), len(AGENTS) + 1)
        app = self.client_app('official-fixture')
        app.agent.set(API_TARGET_LABEL)
        self.assertEqual(app._agent_id(), 'codex')

    def test_api_and_official_targets_restore_their_own_directories(self):
        with tempfile.TemporaryDirectory() as folder:
            official, api = (Path(folder).resolve() / name for name in ('official', 'api'))
            app = self.client_app(official)
            client = SimpleNamespace(available=True, directory=api, notes=(), launcher=Path('Codex API.app'))
            App._api_client_ready(app, client)
            self.assertEqual(app._target(), api)
            self.assertEqual(app.api_client_name.get(), '当前客户端：Codex API')
            app.agent.set(AGENTS['codex'].label)
            App._agent_changed(app)
            self.assertEqual(app._target(), official)
            app.agent.set(API_TARGET_LABEL)
            App._agent_changed(app)
            self.assertEqual(app._target(), api)
            app._discover_api_client.assert_not_called()

    def test_missing_api_target_prepares_client_before_configuration_import(self):
        from cliproxy_config.agents import prepare_import
        with tempfile.TemporaryDirectory() as folder:
            app = self.client_app(Path(folder).resolve() / 'official')
            app.agent.set(API_TARGET_LABEL)
            App._agent_changed(app)
            app._discover_api_client.assert_called_once()
            App._api_client_ready(app, SimpleNamespace(available=False, directory=None, notes=()))
            self.assertEqual(app.agent.get(), API_TARGET_LABEL)
            self.assertEqual(app.directory.get(), '')
            app.busy, app.result_window = False, None
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app._payload, app._password, app._backup_location = mock.Mock(return_value=payload), mock.Mock(), mock.Mock()
            app._prepare_api_import = mock.Mock()
            app._error, app._run = mock.Mock(), mock.Mock()
            with mock.patch('cliproxy_config.gui.prepare_agent_import') as prepare:
                App._apply(app)
                app._payload.assert_not_called()
                worker, done = app._run.call_args.args[:2]
                done(worker())
            prepare.assert_not_called()
            app._payload.assert_called_once()
            self.assertIsNotNone(prepare_import('codex', payload).payload)
            app._prepare_api_import.assert_called_once()
            app._password.assert_not_called()
            app._backup_location.assert_not_called()
            app._run.assert_called_once()
            app._error.assert_not_called()

    def api_import_app(self, directory, payload):
        app = self.client_app(directory)
        app.agent.set(API_TARGET_LABEL)
        app._active_target = API_TARGET_LABEL
        app._original_codex_directory = str(directory)
        app.directory.set('')
        app.busy, app.result_window = False, None
        app._payload = mock.Mock(return_value=payload)
        app._error, app._password, app._backup_location = mock.Mock(), mock.Mock(), mock.Mock()
        app.backup_enabled = self.Variable(False)
        app.model = self.Variable(payload['model'])
        app._save_preferences = mock.Mock(return_value=True)
        app._show_import_result = mock.Mock()
        app._prepare_api_import = MethodType(App._prepare_api_import, app)
        app._api_client_ready = MethodType(App._api_client_ready, app)
        app._apply = MethodType(App._apply, app)
        app.selection = SimpleNamespace(selected={payload['model']})

        def run(worker, done, status, failed=None, *, clear_password=True):
            self.assertFalse(app.busy, 'workers must remain sequential')
            app.busy = True
            try:
                result = worker()
            except ConfigError as error:
                app.busy = False
                (failed or app._error)(str(error))
                return
            app.busy = False
            done(result)
        app._run = mock.Mock(side_effect=run)
        return app

    def test_normal_api_import_creates_compatible_client_and_continues_for_both_sources(self):
        from cliproxy_config.agents import prepare_import
        for source in ('cliproxyapi', 'magpie'):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as folder:
                official, api = (Path(folder).resolve() / name for name in ('official', 'api'))
                payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                    [model_row('claude-fixture')], 'claude-fixture', source=source)
                app = self.api_import_app(official, payload)
                unavailable = SimpleNamespace(available=False, directory=None, installed=False,
                    notes=('未发现可用入口。',))
                ready = SimpleNamespace(available=True, directory=api, notes=(), launcher=Path('Codex API.app'))
                prepared = SimpleNamespace(plan=prepare_import('codex', payload), directory=api, recovered=False)
                with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=()) as discover, \
                     mock.patch('cliproxy_config.gui.create_codex_api', return_value=ready) as create, \
                     mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import', return_value=prepared) as prepare, \
                     mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import', return_value=None) as commit:
                    app._apply()
                discover.assert_called_once_with()
                create.assert_called_once_with(new_instance=True, base_directory=official)
                prepare.assert_called_once_with(ready, payload)
                commit.assert_called_once_with(prepared, None, backup=False, backup_path=None)
                self.assertEqual(app._run.call_count, 4)
                self.assertFalse(app.busy)
                self.assertEqual(app.agent.get(), API_TARGET_LABEL)
                self.assertEqual(app.directory.get(), str(api))
                self.assertEqual(app._original_codex_directory, str(official))
                self.assertEqual(app.selection.selected, {'claude-fixture'})
                self.assertEqual(app._show_import_result.call_args.kwargs['target_label'], API_TARGET_LABEL)
                app._password.assert_not_called()
                app._backup_location.assert_not_called()
                app._error.assert_not_called()

    def test_normal_api_import_uses_discovered_client_without_creating_again(self):
        from cliproxy_config.agents import prepare_import
        with tempfile.TemporaryDirectory() as folder:
            official, api = (Path(folder).resolve() / name for name in ('official', 'api'))
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app = self.api_import_app(official, payload)
            ready = SimpleNamespace(available=True, directory=api, notes=())
            prepared = SimpleNamespace(plan=prepare_import('codex', payload), directory=api, recovered=False)
            with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=(ready,)), \
                 mock.patch('cliproxy_config.gui.create_codex_api') as create, \
                 mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import', return_value=prepared), \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import', return_value=None) as commit:
                app._apply()
            create.assert_not_called()
            commit.assert_called_once()

    def test_api_preparation_failures_preserve_reason_and_never_import_to_official_target(self):
        for phase in ('discovery', 'creation'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                official = Path(folder).resolve() / 'official'
                payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                    [model_row('claude-fixture')], 'claude-fixture')
                app = self.api_import_app(official, payload)
                unavailable = SimpleNamespace(available=False, directory=None, notes=())
                failure = ConfigError('未找到已安装的 Codex，请指定本体。')
                with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients',
                        side_effect=failure if phase == 'discovery' else None, return_value=()), \
                     mock.patch('cliproxy_config.gui.create_codex_api', side_effect=failure) as create, \
                     mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import') as prepare, \
                     mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import') as commit:
                    app._apply()
                if phase == 'discovery':
                    create.assert_not_called()
                app._error.assert_called_once_with(str(failure))
                prepare.assert_not_called()
                commit.assert_not_called()
                self.assertEqual(app.directory.get(), '')
                self.assertEqual(app.agent.get(), API_TARGET_LABEL)
                self.assertEqual(app.selection.selected, {'claude-fixture'})
                self.assertFalse(app.busy)

    def test_empty_or_incompatible_selection_does_not_create_client(self):
        with tempfile.TemporaryDirectory() as folder:
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('gpt-image-1')], 'gpt-image-1')
            app = self.api_import_app(Path(folder).resolve() / 'official', payload)
            with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=()) as discover, \
                 mock.patch('cliproxy_config.gui.create_codex_api') as create:
                app._apply()
                app._payload.side_effect = ConfigError('请先勾选模型。')
                app._apply()
            discover.assert_not_called()
            create.assert_not_called()
            self.assertEqual(app._run.call_count, 2)
            app._show_import_result.assert_called_once()
            app._error.assert_called_once_with('请先勾选模型。')

    def test_unsupported_legacy_entry_requires_explicit_client_creation(self):
        app = self.client_app('official-fixture')
        app.agent.set(API_TARGET_LABEL)
        App._api_client_ready(app, SimpleNamespace(available=False, directory=None, installed=True, legacy=True,
            notes=('旧入口不兼容。',)))
        self.assertIn('旧入口不兼容', app.status.get())
        self.assertIn('不能安全适配', app.status.get())
        self.assertIn('显式创建', app.status.get())
        self.assertIn('不会自动创建', app.status.get())
        self.assertEqual(app.directory.get(), '')

    def test_unsupported_legacy_cannot_trigger_automatic_creation_or_another_client_import(self):
        for source in ('cliproxyapi', 'magpie'):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                    [model_row('claude-fixture')], 'claude-fixture', source=source)
                app = self.api_import_app(root / 'official', payload)
                unsupported = SimpleNamespace(available=False, installed=True, legacy=True, managed=False,
                    directory=root / 'old-profile', launcher=root / 'Codex API.app', notes=('旧后台版本不支持。',))
                with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=(unsupported,)), \
                     mock.patch('cliproxy_config.gui.create_codex_api') as create, \
                     mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import') as prepare, \
                     mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import') as commit:
                    app._apply()
                create.assert_not_called()
                prepare.assert_not_called()
                commit.assert_not_called()
                self.assertIn('旧后台版本不支持', app._error.call_args.args[0])
                self.assertIn('不会自动创建或切换', app._error.call_args.args[0])
                self.assertEqual(app.directory.get(), '')
                self.assertEqual(app.selection.selected, {'claude-fixture'})

    def opening_api_app(self, directory):
        app = self.client_app(directory / 'official')
        client = SimpleNamespace(available=True, installed=True, managed=True,
            directory=directory / 'api', notes=(), launcher=directory / 'Codex API（配置助手）.app')
        App._api_client_ready(app, client)
        app.busy = False
        app._error, app._run = mock.Mock(), mock.Mock()
        app._api_client_ready = MethodType(App._api_client_ready, app)
        app.selection = SimpleNamespace(selected={'fixture-model'})
        return app, client

    def test_discovery_refreshes_explicit_managed_binding_without_switching_to_legacy(self):
        with tempfile.TemporaryDirectory() as folder:
            app, bound = self.opening_api_app(Path(folder).resolve())
            current = SimpleNamespace(**vars(bound))
            with mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client', return_value=current) as refresh, \
                 mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=()) as discover:
                App._discover_api_client(app)
                result = app._run.call_args.args[0]()
                app._run.call_args.args[1](result)
            refresh.assert_called_once_with(bound)
            discover.assert_called_once_with()
            self.assertIs(app._api_client, current)
            self.assertEqual(app.directory.get(), str(bound.directory))
            self.assertEqual(app.selection.selected, {'fixture-model'})

    def test_bound_discovery_failure_preserves_identity_and_directory(self):
        for failure in ('unavailable', 'different-client'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                app, bound = self.opening_api_app(root)
                current = SimpleNamespace(**vars(bound))
                if failure == 'unavailable':
                    current.available = False
                    current.notes = ('绑定入口已消失。',)
                else:
                    current.directory = root / 'other-profile'
                    current.launcher = root / 'other-client.app'
                with mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client', return_value=current), \
                     mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=()) as discover, \
                     mock.patch('cliproxy_config.gui.create_codex_api') as create:
                    App._discover_api_client(app)
                    result = app._run.call_args.args[0]()
                    app._run.call_args.args[1](result)
                discover.assert_called_once_with()
                create.assert_not_called()
                self.assertIs(app._api_client, current if failure == 'unavailable' else bound)
                self.assertEqual(app.directory.get(), str(bound.directory))
                self.assertIn('未切换到其他客户端', app._error.call_args.args[0])
                if failure == 'unavailable':
                    with self.assertRaises(ConfigError):
                        app._target()

    def test_first_discovery_without_binding_uses_default_existing_client(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app = self.client_app(root / 'official')
            app.busy, app._run = False, mock.Mock()
            app._api_client_ready = MethodType(App._api_client_ready, app)
            client = SimpleNamespace(available=True, installed=True, legacy=True, managed=False,
                directory=root / 'old-profile', launcher=root / 'Codex API.app', notes=())
            with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=(client,)) as discover, \
                 mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client') as refresh:
                App._discover_api_client(app)
                result = app._run.call_args.args[0]()
                app._run.call_args.args[1](result)
            discover.assert_called_once_with()
            refresh.assert_not_called()
            self.assertIs(app._api_client, client)
            self.assertEqual(app.api_client_name.get(), '当前客户端：Codex API（原有入口）')

    def test_open_api_client_refreshes_bound_identity_and_supports_legacy_or_managed(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), tempfile.TemporaryDirectory() as folder:
                app, client = self.opening_api_app(Path(folder).resolve())
                client.legacy, client.managed = legacy, not legacy
                with mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client', return_value=client) as refresh, \
                     mock.patch('cliproxy_config.gui.api_client_facade.validate_api_client') as validate, \
                     mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=()) as discover, \
                     mock.patch('cliproxy_config.gui.launch_codex_api') as launch:
                    App._open_api_client(app)
                    launch.assert_not_called()
                    result = app._run.call_args.args[0]()
                    app._run.call_args.args[1](result)
                refresh.assert_called_once_with(client)
                discover.assert_not_called()
                validate.assert_called_once_with(client)
                launch.assert_called_once_with(client)
                app._run.assert_called_once()
                app._error.assert_not_called()
                self.assertEqual(app.agent.get(), API_TARGET_LABEL)
                self.assertEqual(app.directory.get(), str(client.directory))
                self.assertEqual(app.selection.selected, {'fixture-model'})
                self.assertIn(client.launcher.stem, app.status.get())
                if legacy:
                    self.assertIn('原有入口', app.status.get())
                self.assertIn('已请求打开', app.status.get())

    def test_open_api_client_rejects_unavailable_or_different_bound_identity(self):
        for kind in ('unavailable', 'different-directory', 'different-launcher'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                app, client = self.opening_api_app(root)
                actual = SimpleNamespace(**vars(client))
                if kind == 'unavailable':
                    actual.available = False
                elif kind == 'different-directory':
                    actual.directory = root / 'other-api'
                else:
                    actual.launcher = root / 'other-launcher.app'
                with mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client', return_value=actual), \
                     mock.patch('cliproxy_config.gui.api_client_facade.validate_api_client') as validate, \
                     mock.patch('cliproxy_config.gui.launch_codex_api') as launch:
                    App._open_api_client(app)
                    with self.assertRaises(ConfigError):
                        app._run.call_args.args[0]()
                validate.assert_not_called()
                launch.assert_not_called()
                self.assertEqual(app.directory.get(), str(client.directory))
                self.assertEqual(app.selection.selected, {'fixture-model'})

    def test_open_api_client_requires_imported_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            app, client = self.opening_api_app(Path(folder).resolve())
            with mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client', return_value=client), \
                 mock.patch('cliproxy_config.gui.api_client_facade.validate_api_client',
                     side_effect=ConfigError('请先向当前客户端导入模型。')) as validate, \
                 mock.patch('cliproxy_config.gui.launch_codex_api') as launch:
                App._open_api_client(app)
                with self.assertRaisesRegex(ConfigError, '请先.*导入模型'):
                    app._run.call_args.args[0]()
            validate.assert_called_once_with(client)
            launch.assert_not_called()

    def test_open_api_client_preserves_safe_facade_validation_reason(self):
        with tempfile.TemporaryDirectory() as folder:
            app, client = self.opening_api_app(Path(folder).resolve())
            with mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client', return_value=client), \
                 mock.patch('cliproxy_config.gui.api_client_facade.validate_api_client',
                     side_effect=ConfigError('当前客户端的权威模型源不可用。')), \
                 mock.patch('cliproxy_config.gui.launch_codex_api') as launch:
                App._open_api_client(app)
                with self.assertRaisesRegex(ConfigError, '权威模型源不可用'):
                    app._run.call_args.args[0]()
            launch.assert_not_called()

    def test_open_api_client_without_verified_target_only_shows_guidance(self):
        app = self.client_app('official-fixture')
        app.busy = False
        app._error, app._run = mock.Mock(), mock.Mock()
        with mock.patch('cliproxy_config.gui.launch_codex_api') as launch:
            App._open_api_client(app)
            app._error.assert_called_once_with('请先选择 Codex API（独立客户端）目标。')
            app._error.reset_mock()
            app.agent.set(API_TARGET_LABEL)
            app.directory.set('')
            App._open_api_client(app)
            app._error.assert_called_once_with('请先一键导入模型，完成独立入口创建和配置后再打开。')
            app.busy = True
            app._error.reset_mock()
            App._open_api_client(app)
        app._run.assert_not_called()
        app._error.assert_not_called()
        launch.assert_not_called()

    def legacy_import_app(self, directory, payload):
        app = self.api_import_app(directory / 'official', payload)
        client = SimpleNamespace(available=True, installed=True, managed=False, legacy=True,
            directory=directory / 'original-api', launcher=directory / 'Codex API.app', notes=())
        App._api_client_ready(app, client)
        return app, client

    def test_existing_client_import_uses_facade_and_keeps_real_name_for_all_results(self):
        from cliproxy_config.agents import prepare_import
        for source in ('cliproxyapi', 'magpie'):
            for result in ('success', 'failure', 'empty'):
                with self.subTest(source=source, result=result), tempfile.TemporaryDirectory() as folder:
                    model = 'gpt-image-1' if result == 'empty' else 'claude-fixture'
                    payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                        [model_row(model)], model, source=source)
                    app, client = self.legacy_import_app(Path(folder).resolve(), payload)
                    prepared = SimpleNamespace(client=client, directory=client.directory,
                        plan=prepare_import('codex', payload), recovered=False)
                    failure = ConfigError('当前客户端写入失败。') if result == 'failure' else None
                    with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import', return_value=prepared) as prepare, \
                         mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import', side_effect=failure) as commit, \
                         mock.patch('cliproxy_config.gui.prepare_agent_import') as native_prepare, \
                         mock.patch('cliproxy_config.gui.commit_agent_import') as native_commit, \
                         mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=()) as discover, \
                         mock.patch('cliproxy_config.gui.create_codex_api') as create:
                        app._apply()
                    prepare.assert_called_once_with(client, payload)
                    if result == 'empty':
                        commit.assert_not_called()
                    else:
                        commit.assert_called_once_with(prepared, None, backup=False, backup_path=None)
                    native_prepare.assert_not_called()
                    native_commit.assert_not_called()
                    discover.assert_not_called()
                    create.assert_not_called()
                    self.assertEqual(app.api_client_name.get(), '当前客户端：Codex API（原有入口）')
                    self.assertEqual(app._show_import_result.call_args.kwargs['client_name'], 'Codex API（原有入口）')
                    self.assertEqual(app.selection.selected, {model})

    def test_api_backup_cancellation_never_commits_compatibility_changes(self):
        from cliproxy_config.agents import prepare_import
        for cancel in ('password', 'location'):
            with self.subTest(cancel=cancel), tempfile.TemporaryDirectory() as folder:
                payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                    [model_row('claude-fixture')], 'claude-fixture')
                app, client = self.legacy_import_app(Path(folder).resolve(), payload)
                app.backup_enabled = self.Variable(True)
                app.backup_encrypted = self.Variable(cancel == 'password')
                app._password.return_value = None
                app._backup_location.return_value = None
                prepared = SimpleNamespace(client=client, directory=client.directory,
                    plan=prepare_import('codex', payload), recovered=False)
                with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import', return_value=prepared), \
                     mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import') as commit:
                    app._apply()
                commit.assert_not_called()
                app._run.assert_called_once()
                self.assertEqual(app.selection.selected, {'claude-fixture'})

    def test_api_preview_uses_bound_client_facade_and_real_name(self):
        with tempfile.TemporaryDirectory() as folder:
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app, client = self.legacy_import_app(Path(folder).resolve(), payload)
            app.preview, app.preview_window = mock.Mock(), mock.Mock()
            with mock.patch('cliproxy_config.gui.api_client_facade.preview_api_client', return_value='masked preview') as preview, \
                 mock.patch('cliproxy_config.gui.preview_agent') as native:
                App._preview(app)
            preview.assert_called_once_with(client, payload)
            native.assert_not_called()
            self.assertIn('Codex API（原有入口）', app.preview_window.title.call_args.args[0])
            self.assertIn('当前客户端：Codex API（原有入口）', app.preview.insert.call_args.args[1])

    def test_api_restore_dispatches_to_bound_client_facade(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app, client = self.legacy_import_app(root, payload)
            app._initial_directory = mock.Mock(return_value=str(root))
            app._backup_location.return_value = root / 'before-restore.cproxybackup'
            prepared = object()
            with mock.patch('cliproxy_config.gui.filedialog.askopenfilename', return_value=str(root / 'selected.cproxybackup')), \
                 mock.patch('cliproxy_config.gui.read_bytes', return_value=b'fixture-backup'), \
                 mock.patch('cliproxy_config.gui.is_encrypted', return_value=False), \
                 mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_restore', return_value=prepared) as prepare, \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_restore', return_value=root / 'saved') as commit, \
                 mock.patch('cliproxy_config.gui.prepare_agent_restore') as native_prepare, \
                 mock.patch('cliproxy_config.gui.commit_agent_restore') as native_commit:
                App._restore(app)
            prepare.assert_called_once_with(client, b'fixture-backup', None)
            commit.assert_called_once_with(prepared, None, backup_path=root / 'before-restore.cproxybackup')
            native_prepare.assert_not_called()
            native_commit.assert_not_called()
            self.assertIn('Codex API（原有入口）', app.status.get())

    def test_api_target_rejects_old_login_and_source_switch_actions(self):
        for mode in ('oauth', 'cliproxyapi', 'magpie'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                    [model_row('claude-fixture')], 'claude-fixture')
                app, client = self.legacy_import_app(Path(folder).resolve(), payload)
                with mock.patch('cliproxy_config.gui.api_client_facade.validate_api_login') as validate, \
                     mock.patch('cliproxy_config.gui.api_client_facade.switch_api_login') as switch, \
                     mock.patch('cliproxy_config.gui.validate_codex_login') as native_validate, \
                     mock.patch('cliproxy_config.gui.switch_codex_login') as native_switch:
                    App._switch_login(app, mode)
                validate.assert_not_called()
                switch.assert_not_called()
                native_validate.assert_not_called()
                native_switch.assert_not_called()
                app._run.assert_not_called()
                self.assertIn('只保留最近导入的来源', app._error.call_args.args[0])

    def test_api_export_protects_authoritative_files_outside_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app, client = self.legacy_import_app(root, payload)
            app.export_encrypted, app.preferences = self.Variable(False), {}
            app._initial_directory = mock.Mock(return_value=str(root))
            authority = root / 'authority/models.json'
            with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename', return_value=str(authority)), \
                 mock.patch('cliproxy_config.gui.api_client_facade.api_protected_files', return_value={authority}) as protected, \
                 mock.patch('cliproxy_config.gui.protected_agent_files') as native:
                App._export(app)
            protected.assert_called_once_with(client)
            native.assert_not_called()
            app._error.assert_called_once_with('不能用导出文件覆盖客户端配置。')
            app._run.assert_not_called()

    def test_result_titles_keep_captured_client_name_for_success_failure_and_skips(self):
        from cliproxy_config.agents import prepare_import
        with tempfile.TemporaryDirectory() as folder:
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app, client = self.legacy_import_app(Path(folder).resolve(), payload)
            app.result_window, app.result_tree = mock.Mock(), mock.Mock()
            app.result_window.winfo_exists.return_value = True
            app.result_tree.get_children.return_value = ()
            app.result_summary, app.result_detail = self.Variable(), self.Variable()
            plan = prepare_import('codex', payload)
            for result, error in ((plan, None), (plan, 'fixture failure'), (SimpleNamespace(accepted=(), skipped=()), None)):
                with self.subTest(error=error, accepted=bool(result.accepted)):
                    App._show_import_result(app, 'codex', result, error=error, target_label=API_TARGET_LABEL,
                        directory=client.directory, client_name='Codex API（原有入口）')
                    self.assertIn('Codex API（原有入口）', app.result_window.title.call_args.args[0])
                    self.assertIn('当前客户端：Codex API（原有入口）', app.result_summary.get())
                    replacement = '已替换此客户端原来的来源、模型和密钥，只保留本次导入。'
                    self.assertEqual(replacement in app.result_summary.get(), bool(result.accepted) and not error)
            App._show_import_result(app, 'codex', plan, target_label=AGENTS['codex'].label,
                directory=Path(folder).resolve() / 'official', client_name='')
            self.assertNotIn(replacement, app.result_summary.get())

    def test_api_target_rejects_an_unverified_or_official_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            official, api = (Path(folder).resolve() / name for name in ('official', 'api'))
            app = self.client_app(official)
            App._api_client_ready(app, SimpleNamespace(available=True, directory=api, notes=()))
            app.directory.set(str(official))
            with self.assertRaises(ConfigError):
                app._target()
            app._api_client.directory = official
            with self.assertRaises(ConfigError):
                app._target()

    def test_export_cannot_overwrite_inactive_magpie_claude_profile(self):
        from cliproxy_config.agents import agent_files
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder).resolve()
            app = SimpleNamespace(busy=False, _payload=mock.Mock(return_value={}),
                export_encrypted=self.Variable(False), preferences={}, _initial_directory=mock.Mock(return_value=str(directory)),
                agent=self.Variable(AGENTS['claude'].label),
                _agent_id=mock.Mock(return_value='claude'), _target=mock.Mock(return_value=directory),
                _error=mock.Mock(), _run=mock.Mock())
            destination = directory / agent_files('claude', 'magpie')[0]
            with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename', return_value=str(destination)):
                App._export(app)
            app._error.assert_called_once_with('不能用导出文件覆盖客户端配置。')
            app._run.assert_not_called()

    def test_client_creation_uses_single_worker_and_always_requests_new_instance(self):
        app = self.client_app(Path('/fixture/official'))
        app.busy, app._run = False, mock.Mock()
        with mock.patch('cliproxy_config.gui.create_codex_api') as create:
            App._create_api_client(app)
            create.assert_not_called()
            app._run.call_args.args[0]()
        create.assert_called_once_with(new_instance=True, base_directory=Path('/fixture/official'))
        app._run.assert_called_once()

    def test_relocating_application_updates_only_the_selected_client(self):
        with tempfile.TemporaryDirectory() as folder:
            app, client = self.opening_api_app(Path(folder).resolve())
            application = Path('/fixture/Codex.app')
            with mock.patch('cliproxy_config.gui.create_codex_api') as create:
                App._create_api_client(app, application)
                app._run.call_args.args[0]()
            create.assert_called_once_with(client=client, application=application)

    def numbered_client(self, root, number, *, available=True):
        return SimpleNamespace(client_id=f'fixture-{number}', name=f'Codex API{number}',
            directory=root / f'api-{number}', launcher=root / f'Codex API{number}.app',
            available=available, installed=True, managed=True, legacy=False, notes=())

    def test_multiple_clients_are_listed_without_implicit_selection_or_creation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app = self.client_app(root / 'official')
            clients = tuple(self.numbered_client(root, n) for n in (1, 2, 3))
            with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=clients), \
                 mock.patch('cliproxy_config.gui.create_codex_api') as create:
                App._discover_api_client(app)
                app._run.call_args.args[1](app._run.call_args.args[0]())
            self.assertIsNone(app._api_client)
            self.assertEqual(app.api_client_choice.get(), '')
            self.assertEqual(tuple(app._api_client_choices), ('Codex API1', 'Codex API2', 'Codex API3'))
            self.assertEqual(app.directory.get(), '')
            self.assertEqual(app.agent.get(), API_TARGET_LABEL)
            self.assertEqual(app._original_codex_directory, str(root / 'official'))
            self.assertIn('请选择', app.status.get())
            create.assert_not_called()

    def test_client_selection_binds_its_directory_and_keeps_original_target_separate(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app = self.client_app(root / 'official')
            first, second = (self.numbered_client(root, n) for n in (1, 2))
            app._set_api_clients((first, second))
            app.api_client_choice.set('Codex API2')
            app._api_client_changed()
            self.assertIs(app._api_client, second)
            self.assertEqual(app._target(), second.directory)
            self.assertEqual(app.preferences['api_client_id'], second.client_id)
            app.agent.set(AGENTS['codex'].label)
            App._agent_changed(app)
            self.assertEqual(app.directory.get(), str(root / 'official'))
            app.agent.set(API_TARGET_LABEL)
            App._agent_changed(app)
            self.assertEqual(app._target(), second.directory)

    def test_saved_client_id_selects_only_that_instance_or_requires_a_new_choice(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            first, second = (self.numbered_client(root, n) for n in (1, 2))
            for saved, expected in ((second.client_id, second), ('fixture-missing', None)):
                with self.subTest(saved=saved):
                    app = self.client_app(root / 'official')
                    app.preferences['api_client_id'] = saved
                    with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=(first, second)):
                        App._discover_api_client(app)
                        app._run.call_args.args[1](app._run.call_args.args[0]())
                    self.assertIs(app._api_client, expected)
                    if expected is None:
                        self.assertIn('未切换到其他客户端', app.status.get())
                        self.assertEqual(app.directory.get(), '')

    def test_import_with_multiple_unselected_clients_never_creates_or_commits(self):
        for source in ('cliproxyapi', 'magpie'):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                    [model_row('claude-fixture')], 'claude-fixture', source=source)
                app = self.api_import_app(root / 'official', payload)
                clients = tuple(self.numbered_client(root, n) for n in (1, 2))
                with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=clients), \
                     mock.patch('cliproxy_config.gui.create_codex_api') as create, \
                     mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import') as prepare, \
                     mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import') as commit:
                    app._apply()
                self.assertIsNone(app._api_client)
                self.assertEqual(app.directory.get(), '')
                self.assertEqual(len(app._api_client_choices), 2)
                self.assertIn('请选择', app.status.get())
                create.assert_not_called()
                prepare.assert_not_called()
                commit.assert_not_called()

    def test_unavailable_selected_instance_cannot_fall_back_or_create_another(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app = self.api_import_app(root / 'official', payload)
            selected = self.numbered_client(root, 2, available=False)
            app._api_client_ready(selected)
            with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients',
                            return_value=(self.numbered_client(root, 1),)), \
                 mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client', return_value=selected) as refresh, \
                 mock.patch('cliproxy_config.gui.create_codex_api') as create:
                app._apply()
            refresh.assert_called_once_with(selected)
            create.assert_not_called()
            self.assertIs(app._api_client, selected)
            self.assertEqual(app.directory.get(), str(selected.directory))
            app._error.assert_called_once()

    def test_each_new_client_click_requests_another_numbered_instance(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app = self.api_import_app(root / 'official', payload)
            clients = tuple(self.numbered_client(root, n) for n in (1, 2, 3))
            with mock.patch('cliproxy_config.gui.create_codex_api', side_effect=clients) as create, \
                 mock.patch('cliproxy_config.gui.launch_codex_api') as launch:
                for _ in clients:
                    App._create_api_client(app)
            self.assertEqual(create.call_args_list, [mock.call(new_instance=True, base_directory=root / 'official')] * 3)
            self.assertIs(app._api_client, clients[2])
            self.assertEqual(app.api_client_choice.get(), 'Codex API3')
            self.assertEqual(len(app._api_client_choices), 3)
            launch.assert_not_called()
            app._show_import_result.assert_not_called()

    def test_relocation_without_selection_never_creates_a_new_client(self):
        app = self.client_app(Path('/fixture/official'))
        with mock.patch('cliproxy_config.gui.create_codex_api') as create, \
             mock.patch('cliproxy_config.gui.filedialog.askdirectory') as choose:
            App._choose_codex_application(app)
            App._create_api_client(app, Path('/fixture/Codex.app'))
        create.assert_not_called()
        choose.assert_not_called()
        app._run.assert_not_called()
        self.assertEqual(app._error.call_count, 2)

    def test_relocation_dialog_cannot_apply_to_a_changed_client_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app, _ = self.opening_api_app(root)
            first, second = (self.numbered_client(root, n) for n in (1, 2))
            app._api_client_ready(first)
            app._create_api_client = mock.Mock()

            def select(**options):
                app._api_client_ready(second)
                return '/fixture/Codex.app'

            with mock.patch('cliproxy_config.gui.sys.platform', 'darwin'), \
                 mock.patch('cliproxy_config.gui.filedialog.askdirectory', side_effect=select):
                App._choose_codex_application(app)
            app._create_api_client.assert_not_called()
            self.assertIs(app._api_client, second)
            self.assertIn('选择已改变', app._error.call_args.args[0])

    def test_refresh_completion_cannot_replace_a_selection_made_after_start(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app = self.client_app(root / 'official')
            first, second = (self.numbered_client(root, n) for n in (1, 2))
            app._api_client_ready(first)
            with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=(first, second)), \
                 mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client', return_value=first):
                App._discover_api_client(app)
                result = app._run.call_args.args[0]()
                app._api_client_ready(second)
                app._run.call_args.args[1](result)
            self.assertIs(app._api_client, second)
            self.assertEqual(app.directory.get(), str(second.directory))
            self.assertEqual(app.api_client_choice.get(), 'Codex API2')

    def test_new_client_completion_cannot_replace_a_selection_made_after_start(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app = self.client_app(root / 'official')
            first, second, created = (self.numbered_client(root, n) for n in (1, 2, 3))
            app._api_client_ready(first)
            with mock.patch('cliproxy_config.gui.create_codex_api', return_value=created):
                App._create_api_client(app)
                result = app._run.call_args.args[0]()
                app._api_client_ready(second)
                app._run.call_args.args[1](result)
            self.assertIs(app._api_client, second)
            self.assertEqual(app.directory.get(), str(second.directory))
            self.assertIn('Codex API3', app._api_client_choices)

    def test_preview_keeps_captured_target_and_client_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app = self.api_import_app(root / 'official', payload)
            first, second = (self.numbered_client(root, n) for n in (1, 2))
            app._api_client_ready(first)
            app.preview, app.preview_window = mock.Mock(), mock.Mock()

            def preview(client, content):
                app._api_client_ready(second)
                app.agent.set(AGENTS['codex'].label)
                return 'masked preview'

            with mock.patch('cliproxy_config.gui.api_client_facade.preview_api_client', side_effect=preview) as render:
                App._preview(app)
            render.assert_called_once_with(first, payload)
            app.preview_window.title.assert_not_called()
            app.preview.insert.assert_not_called()
            self.assertIn('未显示旧目标的预览', app.status.get())

    def test_selected_unavailable_client_still_targets_api_instead_of_original(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app = self.client_app(root / 'official')
            client = self.numbered_client(root, 2, available=False)
            app._set_api_clients((client,))
            app.api_client_choice.set('Codex API2（不可用）')
            app._api_client_changed()
            self.assertEqual(app.agent.get(), API_TARGET_LABEL)
            self.assertIs(app._api_client, client)
            self.assertEqual(app.directory.get(), str(client.directory))
            self.assertEqual(app._original_codex_directory, str(root / 'official'))
            with self.assertRaises(ConfigError):
                app._target()

    def test_import_completion_keeps_captured_instance_and_does_not_change_new_selection(self):
        from cliproxy_config.agents import prepare_import
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('gpt-image-1'), model_row('claude-fixture')], 'gpt-image-1')
            app = self.api_import_app(root / 'official', payload)
            first, second = (self.numbered_client(root, n) for n in (1, 2))
            app._api_client_ready(first)
            app._run = mock.Mock()
            prepared = SimpleNamespace(client=first, directory=first.directory,
                plan=prepare_import('codex', payload), recovered=False)
            self.assertTrue(prepared.plan.default_changed)
            with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import', return_value=prepared), \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import', return_value=None) as commit:
                app._apply()
                worker, done = app._run.call_args.args[:2]
                done(worker())
                worker, done = app._run.call_args.args[:2]
                app._api_client_ready(second)
                app.model.set('second-current-model')
                done(worker())
            commit.assert_called_once_with(prepared, None, backup=False, backup_path=None)
            self.assertIs(app._api_client, second)
            self.assertEqual(app.directory.get(), str(second.directory))
            self.assertEqual(app.model.get(), 'second-current-model')
            self.assertEqual(app._show_import_result.call_args.kwargs['client_name'], 'Codex API1')
            self.assertEqual(app._show_import_result.call_args.kwargs['directory'], first.directory)

    def test_preparation_completion_cannot_resume_import_after_client_selection_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app = self.api_import_app(root / 'official', payload)
            prepared_client, selected_client = (self.numbered_client(root, n) for n in (1, 2))
            app._run, app._apply = mock.Mock(), mock.Mock()
            with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=()), \
                 mock.patch('cliproxy_config.gui.create_codex_api', return_value=prepared_client):
                app._prepare_api_import()
                result = app._run.call_args.args[0]()
                app._api_client_ready(selected_client)
                app._run.call_args.args[1](result)
            self.assertIs(app._api_client, selected_client)
            self.assertIn('Codex API1', app._api_client_choices)
            self.assertEqual(app.directory.get(), str(selected_client.directory))
            app._apply.assert_not_called()

    def test_open_completion_never_rebinds_a_newly_selected_instance(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app, _ = self.opening_api_app(root)
            first, second = (self.numbered_client(root, n) for n in (1, 2))
            app._api_client_ready(first)
            with mock.patch('cliproxy_config.gui.api_client_facade.refresh_api_client', return_value=first), \
                 mock.patch('cliproxy_config.gui.api_client_facade.validate_api_client'), \
                 mock.patch('cliproxy_config.gui.launch_codex_api') as launch:
                App._open_api_client(app)
                worker, done = app._run.call_args.args[:2]
                app._api_client_ready(second)
                done(worker())
            launch.assert_called_once_with(first)
            self.assertIs(app._api_client, second)
            self.assertEqual(app.directory.get(), str(second.directory))
            self.assertIn('Codex API1', app.status.get())

    def test_restore_completion_reports_captured_instance_after_selection_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                [model_row('claude-fixture')], 'claude-fixture')
            app = self.api_import_app(root / 'official', payload)
            first, second = (self.numbered_client(root, n) for n in (1, 2))
            app._api_client_ready(first)
            app._run, app._initial_directory = mock.Mock(), mock.Mock(return_value=str(root))
            app._backup_location.return_value = root / 'before-restore.cproxybackup'
            prepared = object()
            with mock.patch('cliproxy_config.gui.filedialog.askopenfilename', return_value=str(root / 'chosen.cproxybackup')), \
                 mock.patch('cliproxy_config.gui.read_bytes', return_value=b'fixture'), \
                 mock.patch('cliproxy_config.gui.is_encrypted', return_value=False), \
                 mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_restore', return_value=prepared) as prepare, \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_restore', return_value=root / 'saved') as commit:
                App._restore(app)
                worker, done = app._run.call_args.args[:2]
                done(worker())
                worker, done = app._run.call_args.args[:2]
                app._api_client_ready(second)
                done(worker())
            prepare.assert_called_once_with(first, b'fixture', None)
            commit.assert_called_once_with(prepared, None, backup_path=root / 'before-restore.cproxybackup')
            self.assertIs(app._api_client, second)
            self.assertEqual(app.directory.get(), str(second.directory))
            self.assertIn('Codex API1 恢复完成', app.status.get())

    def deletion_app(self, root):
        payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
            [model_row('claude-fixture')], 'claude-fixture')
        app = self.api_import_app(root / 'official', payload)
        first, second = (self.numbered_client(root, n) for n in (1, 2))
        app._api_client_ready(first)
        app._set_api_clients((first, second))
        plan = SimpleNamespace(client=first, client_id=first.client_id, name=first.name,
            kind='managed', scope_summary='固定删除范围', needs_quit=False, running_pids=(), keep_history=False)
        result = SimpleNamespace(client_id=first.client_id, name=first.name,
            moved_count=3, retained_count=0, notes=('已移入受限撤销区。',), recoverable=True)
        return app, first, second, plan, result

    def test_deletion_requires_api_target_and_a_specific_selection(self):
        app = self.client_app(Path('/fixture/official'))
        with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete') as prepare:
            App._delete_api_client(app)
            app.agent.set(API_TARGET_LABEL)
            App._delete_api_client(app)
            app.busy = True
            App._delete_api_client(app)
        prepare.assert_not_called()
        app._run.assert_not_called()
        self.assertEqual(app._error.call_count, 2)

    def test_delete_cancel_keeps_client_and_shows_the_complete_scope_once(self):
        with tempfile.TemporaryDirectory() as folder:
            app, first, second, plan, result = self.deletion_app(Path(folder).resolve())
            with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete', return_value=plan) as prepare, \
                 mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete',
                            return_value='内容移入受限撤销区，应用内没有恢复按钮。'), \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_delete') as commit, \
                 mock.patch('cliproxy_config.gui.messagebox.askyesno', return_value=False) as confirm:
                App._delete_api_client(app)
            prepare.assert_called_once_with(first, keep_history=False)
            commit.assert_not_called()
            confirm.assert_called_once()
            message = confirm.call_args.args[1]
            for text in (first.name, '入口', '专属 API 配置', '聊天记录与项目列表',
                         '项目源码', '配置助手源码', '原 ChatGPT', '共享通用配置', '规则', '技能',
                         '其他客户端', '受限撤销区', '无法在本程序内撤销'):
                self.assertIn(text, message)
            self.assertEqual(confirm.call_args.kwargs['default'], 'no')
            self.assertIs(app._api_client, first)
            self.assertEqual(app.directory.get(), str(first.directory))
            self.assertEqual(app.preferences['api_client_id'], first.client_id)
            self.assertEqual(app.selection.selected, {'claude-fixture'})
            self.assertEqual(app._run.call_count, 1)

    def test_delete_commits_the_prepared_plan_and_clears_only_its_binding(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app, first, second, plan, result = self.deletion_app(root)
            with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete', return_value=plan), \
                 mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete', return_value='固定安全预览'), \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_delete', return_value=result) as commit, \
                 mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=(second,)), \
                 mock.patch('cliproxy_config.gui.messagebox.askyesno', return_value=True):
                App._delete_api_client(app)
            commit.assert_called_once_with(plan)
            self.assertEqual(app._run.call_count, 2)
            self.assertFalse(app.busy)
            self.assertIsNone(app._api_client)
            self.assertEqual(app.agent.get(), API_TARGET_LABEL)
            self.assertEqual(app.directory.get(), '')
            self.assertEqual(app.api_client_choice.get(), '')
            self.assertEqual(tuple(app._api_client_choices), (second.name,))
            self.assertNotIn('api_client_id', app.preferences)
            self.assertTrue(app.preferences['api_client_selection_required'])
            self.assertTrue(app._api_selection_required)
            self.assertIsNone(app._choose_api_client((second,)))
            self.assertEqual(app._original_codex_directory, str(root / 'official'))
            self.assertEqual(app.selection.selected, {'claude-fixture'})
            app._clear_preview.assert_called_once()
            self.assertIn('受限撤销区', app.status.get())

    def test_running_client_or_task_blocks_delete_without_confirmation_or_killing(self):
        for needs_quit, pids in ((True, ()), (False, (12345,))):
            with self.subTest(needs_quit=needs_quit, has_pid=bool(pids)), tempfile.TemporaryDirectory() as folder:
                app, first, second, plan, result = self.deletion_app(Path(folder).resolve())
                plan.needs_quit, plan.running_pids = needs_quit, pids
                with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete', return_value=plan), \
                     mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete', return_value='固定安全预览'), \
                     mock.patch('cliproxy_config.gui.api_client_facade.commit_api_delete') as commit, \
                     mock.patch('cliproxy_config.gui.messagebox.askyesno') as confirm:
                    App._delete_api_client(app)
                commit.assert_not_called()
                confirm.assert_not_called()
                self.assertIs(app._api_client, first)
                self.assertIn('先完全退出所选客户端', app._error.call_args.args[0])
                self.assertNotIn('12345', app._error.call_args.args[0])

    def test_delete_prepare_or_commit_failure_keeps_binding_and_preferences(self):
        for phase in ('prepare', 'commit'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                app, first, second, plan, result = self.deletion_app(Path(folder).resolve())
                failure = ConfigError('客户端状态已变化，请重新核对。')
                with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete',
                                side_effect=failure if phase == 'prepare' else None, return_value=plan), \
                     mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete', return_value='固定安全预览'), \
                     mock.patch('cliproxy_config.gui.api_client_facade.commit_api_delete', side_effect=failure), \
                     mock.patch('cliproxy_config.gui.messagebox.askyesno', return_value=True):
                    App._delete_api_client(app)
                self.assertIs(app._api_client, first)
                self.assertEqual(app.directory.get(), str(first.directory))
                self.assertEqual(app.preferences['api_client_id'], first.client_id)
                self.assertFalse(app._api_selection_required)
                self.assertIn('当前选择保持不变', app._error.call_args.args[0])
                self.assertIn(str(failure), app._error.call_args.args[0])

    def test_delete_refuses_a_plan_for_another_client(self):
        with tempfile.TemporaryDirectory() as folder:
            app, first, second, plan, result = self.deletion_app(Path(folder).resolve())
            plan.client_id = second.client_id
            with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete', return_value=plan), \
                 mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete', return_value='固定安全预览'), \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_delete') as commit, \
                 mock.patch('cliproxy_config.gui.messagebox.askyesno') as confirm:
                App._delete_api_client(app)
            commit.assert_not_called()
            confirm.assert_not_called()
            self.assertIs(app._api_client, first)
            self.assertIn('身份不一致', app._error.call_args.args[0])

    def test_delete_preparation_cannot_confirm_after_selection_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            app, first, second, plan, result = self.deletion_app(Path(folder).resolve())
            app._run = mock.Mock()
            with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete', return_value=plan), \
                 mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete', return_value='固定安全预览'), \
                 mock.patch('cliproxy_config.gui.messagebox.askyesno') as confirm:
                App._delete_api_client(app)
                worker, done = app._run.call_args.args[:2]
                value = worker()
                app._api_client_ready(second)
                done(value)
            confirm.assert_not_called()
            self.assertEqual(app._run.call_count, 1)
            self.assertIs(app._api_client, second)
            self.assertIn('未删除任何内容', app.status.get())

    def test_delete_confirmation_cannot_commit_after_selection_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            app, first, second, plan, result = self.deletion_app(Path(folder).resolve())

            def confirm(*args, **options):
                app._api_client_ready(second)
                return True

            with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete', return_value=plan), \
                 mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete', return_value='固定安全预览'), \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_delete') as commit, \
                 mock.patch('cliproxy_config.gui.messagebox.askyesno', side_effect=confirm):
                App._delete_api_client(app)
            commit.assert_not_called()
            self.assertIs(app._api_client, second)

    def test_delete_completion_never_clears_a_newly_selected_client(self):
        with tempfile.TemporaryDirectory() as folder:
            app, first, second, plan, result = self.deletion_app(Path(folder).resolve())
            app._run = mock.Mock()
            with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete', return_value=plan), \
                 mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete', return_value='固定安全预览'), \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_delete', return_value=result) as commit, \
                 mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=(second,)), \
                 mock.patch('cliproxy_config.gui.messagebox.askyesno', return_value=True):
                App._delete_api_client(app)
                worker, done = app._run.call_args.args[:2]
                done(worker())
                worker, done = app._run.call_args.args[:2]
                app._api_client_ready(second)
                app.last_import_plan, app.last_import_outcome = 'later-plan', 'success'
                app._clear_preview.reset_mock()
                done(worker())
            commit.assert_called_once_with(plan)
            self.assertIs(app._api_client, second)
            self.assertEqual(app.directory.get(), str(second.directory))
            self.assertEqual(app.preferences['api_client_id'], second.client_id)
            self.assertFalse(app._api_selection_required)
            self.assertEqual(app.last_import_plan, 'later-plan')
            app._clear_preview.assert_not_called()

    def test_successful_delete_stays_successful_when_inventory_refresh_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            app, first, second, plan, result = self.deletion_app(Path(folder).resolve())
            result.retained_count = 2
            with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete', return_value=plan), \
                 mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete', return_value='固定安全预览'), \
                 mock.patch('cliproxy_config.gui.api_client_facade.commit_api_delete', return_value=result), \
                 mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', side_effect=RuntimeError('fixture-private-detail')), \
                 mock.patch('cliproxy_config.gui.messagebox.askyesno', return_value=True):
                App._delete_api_client(app)
            self.assertIsNone(app._api_client)
            app._error.assert_not_called()
            self.assertIn('列表刷新失败', app.status.get())
            self.assertNotIn('fixture-private-detail', app.status.get())
            self.assertIn('保留 2 项源码、共享资料或无法确认归属的内容。', app.status.get())
            self.assertEqual(app.api_client_choice.get(), '')

    def test_deleted_binding_requires_explicit_choice_before_any_further_import(self):
        for count in (0, 1, 2):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
                    [model_row('claude-fixture')], 'claude-fixture')
                app = self.api_import_app(root / 'official', payload)
                app._api_selection_required = True
                clients = tuple(self.numbered_client(root, n) for n in range(1, count + 1))
                with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=clients), \
                     mock.patch('cliproxy_config.gui.create_codex_api') as create, \
                     mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import') as prepare:
                    app._apply()
                create.assert_not_called()
                prepare.assert_not_called()
                self.assertIsNone(app._api_client)
                self.assertEqual(app.directory.get(), '')
                self.assertIsNone(app._choose_api_client(clients))
                if clients:
                    app.api_client_choice.set(clients[0].name)
                    app._api_client_changed()
                    self.assertIs(app._api_client, clients[0])
                    self.assertFalse(app._api_selection_required)

    def test_managed_launcher_dispatches_before_creating_gui(self):
        with mock.patch('sys.argv', ['fixture', '--codex-api-launch', '/fixture/manifest.json']), \
             mock.patch('cliproxy_config.codex_api.run_managed_client') as launch, \
             mock.patch('cliproxy_config.gui.App') as create_gui:
            main()
        launch.assert_called_once_with(Path('/fixture/manifest.json'))
        create_gui.assert_not_called()

    def test_managed_launcher_reports_actionable_failure_without_main_window(self):
        with mock.patch('sys.argv', ['fixture', '--codex-api-launch', '/fixture/manifest.json']), \
             mock.patch('cliproxy_config.codex_api.run_managed_client', side_effect=ConfigError('请先导入模型。')), \
             mock.patch('cliproxy_config.gui.messagebox.showerror') as show_error, \
             mock.patch('cliproxy_config.gui.App') as create_gui:
            with self.assertRaises(SystemExit):
                main()
        show_error.assert_called_once_with('Codex API 无法启动', '请先导入模型。')
        create_gui.assert_not_called()


class PreparedWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.ui_thread = threading.get_ident()
        helper = SourceAndClientRoutingTests()
        self.payload = make_connection('https://fixture.invalid/v1', 'fixture-key',
            [model_row('first'), model_row('second')], 'first')
        self.app = helper.api_import_app(self.root / 'official', self.payload)
        self.client = helper.numbered_client(self.root, 1)
        self.app._api_client_ready(self.client)
        self.app.selection = ModelSelection()
        self.app.selection.use_connection(self.payload)
        self.app._payload_reader = MethodType(App._payload_reader, self.app)
        self.app._run = mock.Mock()
        self.app.preview, self.app.preview_window = mock.Mock(), mock.Mock()
        self.app._initial_directory = mock.Mock(return_value=str(self.root))
        self.app._backup_location.return_value = self.root / 'before-restore.cproxybackup'
        ui_thread = self.ui_thread

        class UIValue(ModelTreeProjectionTests.Variable):
            def get(value):
                if threading.get_ident() != ui_thread:
                    raise AssertionError('worker read a Tk value')
                return super().get()

            def set(value, content):
                if threading.get_ident() != ui_thread:
                    raise AssertionError('worker changed a Tk value')
                super().set(content)

        for name in ('agent', 'directory', 'backup_enabled', 'backup_encrypted', 'status', 'model'):
            setattr(self.app, name, UIValue(getattr(self.app, name).get()))

    def tearDown(self):
        self.temp.cleanup()

    def worker_result(self, call=None):
        worker = (call or self.app._run.call_args).args[0]
        results, errors = [], []

        def execute():
            try:
                results.append(worker())
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=execute)
        thread.start()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        if errors:
            raise errors[0]
        return results[0]

    def background(self):
        self.assertNotEqual(threading.get_ident(), self.ui_thread)

    def test_payload_reader_preserves_the_initial_selection_and_imported_options(self):
        self.payload['provider_settings']['stream_idle_timeout_ms'] = 300000
        self.app.selection.use_connection(self.payload)
        reader = self.app._payload_reader()
        self.app.selection.toggle('first')
        self.app.selection.default_model = 'second'
        result = reader()
        self.assertEqual(result, self.payload)
        result['catalog']['models'][0]['context_window'] = 1
        self.assertNotEqual(self.app.selection.gateway.models[0]['codex']['context_window'], 1)

    def test_preview_preparation_is_queued_and_reads_no_tk_values_in_worker(self):
        def render(client, payload):
            self.background()
            self.assertIs(client, self.client)
            self.assertEqual(payload, self.payload)
            return 'masked preview'

        with mock.patch('cliproxy_config.gui.api_client_facade.preview_api_client', side_effect=render) as preview:
            App._preview(self.app)
            preview.assert_not_called()
            call = self.app._run.call_args
            self.assertFalse(call.kwargs['clear_password'])
            value = self.worker_result(call)
            call.args[1](value)
        self.app.preview_window.deiconify.assert_called_once()

    def test_apply_queues_prepare_then_commits_the_captured_selection(self):
        from cliproxy_config.agents import prepare_import
        prepared = SimpleNamespace(client=self.client, directory=self.client.directory,
            plan=prepare_import('codex', self.payload), recovered=False)

        def prepare(client, payload):
            self.background()
            self.assertEqual(payload, self.payload)
            return prepared

        def commit(*args, **options):
            self.background()
            return None

        with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import', side_effect=prepare) as inspect, \
             mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import', side_effect=commit) as write:
            self.app._apply()
            inspect.assert_not_called()
            self.app._backup_location.assert_not_called()
            self.app.selection.toggle('first')
            call = self.app._run.call_args
            value = self.worker_result(call)
            call.args[1](value)
            write.assert_not_called()
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
        write.assert_called_once_with(prepared, None, backup=False, backup_path=None)
        self.assertEqual(self.app._run.call_count, 2)

    def test_encrypted_restore_reads_and_decrypts_in_workers_and_prompts_on_ui_thread(self):
        from cliproxy_config.crypto import decode_document
        content = encrypt({'kind': 'backup', 'files': {}}, PASSWORD).encode()
        prepared = object()

        def read(*args):
            self.background()
            return content

        def password(*args, **options):
            self.assertEqual(threading.get_ident(), self.ui_thread)
            return PASSWORD

        def prepare(client, data, secret):
            self.background()
            self.assertIs(client, self.client)
            self.assertEqual(decode_document(data, secret)['kind'], 'backup')
            return prepared

        with mock.patch('cliproxy_config.gui.filedialog.askopenfilename', return_value=str(self.root / 'chosen.cproxybackup')), \
             mock.patch('cliproxy_config.gui.read_bytes', side_effect=read), \
             mock.patch('cliproxy_config.gui.simpledialog.askstring', side_effect=password) as prompt, \
             mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_restore', side_effect=prepare) as inspect, \
             mock.patch('cliproxy_config.gui.api_client_facade.commit_api_restore', return_value=self.root / 'saved') as commit:
            App._restore(self.app)
            prompt.assert_not_called()
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
            prompt.assert_called_once()
            inspect.assert_not_called()
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
            commit.assert_not_called()
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
        commit.assert_called_once_with(prepared, PASSWORD, backup_path=self.root / 'before-restore.cproxybackup')
        self.assertEqual(self.app._run.call_count, 3)

    def test_login_validation_is_queued_before_password_and_backup_dialogs(self):
        self.app.agent.set(AGENTS['codex'].label)
        self.app.directory.set(str(self.root / 'official'))
        self.app.backup_enabled.set(True)
        self.app.backup_encrypted.set(True)
        self.app._password.return_value = PASSWORD

        def validate(*args):
            self.background()

        with mock.patch('cliproxy_config.gui.validate_codex_login', side_effect=validate) as inspect, \
             mock.patch('cliproxy_config.gui.switch_codex_login', return_value=None) as commit:
            App._switch_login(self.app, 'oauth')
            inspect.assert_not_called()
            self.app._password.assert_not_called()
            self.app._backup_location.assert_not_called()
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
            self.app._password.assert_called_once_with('设置备份密码')
            commit.assert_not_called()
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
        commit.assert_called_once_with(self.root / 'official', 'oauth', PASSWORD,
            backup=True, backup_path=self.root / 'before-restore.cproxybackup')

    def test_changed_target_after_prepare_never_asks_for_password_or_commits(self):
        from cliproxy_config.agents import prepare_import
        self.app.backup_enabled.set(True)
        self.app.backup_encrypted.set(True)
        prepared = SimpleNamespace(client=self.client, directory=self.client.directory,
            plan=prepare_import('codex', self.payload), recovered=False)
        with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import', return_value=prepared), \
             mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import') as commit:
            self.app._apply()
            call = self.app._run.call_args
            result = self.worker_result(call)
            other = SourceAndClientRoutingTests().numbered_client(self.root, 2)
            self.app._api_client_ready(other)
            call.args[1](result)
        self.app._password.assert_not_called()
        self.app._backup_location.assert_not_called()
        commit.assert_not_called()
        self.assertEqual(self.app._run.call_count, 1)

    def test_encrypted_restore_failure_after_password_never_backs_up_or_commits(self):
        content = encrypt({'kind': 'backup', 'files': {}}, PASSWORD).encode()
        with mock.patch('cliproxy_config.gui.filedialog.askopenfilename', return_value=str(self.root / 'chosen.cproxybackup')), \
             mock.patch('cliproxy_config.gui.read_bytes', return_value=content), \
             mock.patch('cliproxy_config.gui.simpledialog.askstring', return_value=PASSWORD), \
             mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_restore', side_effect=ConfigError('备份无法使用。')), \
             mock.patch('cliproxy_config.gui.api_client_facade.commit_api_restore') as commit:
            App._restore(self.app)
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
            with self.assertRaisesRegex(ConfigError, '备份无法使用'):
                self.worker_result()
        self.app._backup_location.assert_not_called()
        commit.assert_not_called()
        self.assertEqual(self.app._run.call_count, 2)

    def test_first_client_creation_reuses_the_captured_payload(self):
        from cliproxy_config.agents import prepare_import
        self.app._api_client = None
        self.app.directory.set('')
        self.app.preferences.pop('api_client_id', None)
        prepared = SimpleNamespace(client=self.client, directory=self.client.directory,
            plan=prepare_import('codex', self.payload), recovered=False)
        with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=()), \
             mock.patch('cliproxy_config.gui.create_codex_api', return_value=self.client), \
             mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import', return_value=prepared) as inspect, \
             mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import', return_value=None):
            self.app._apply()
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
            call = self.app._run.call_args
            value = self.worker_result(call)
            self.app.selection.toggle('first')
            call.args[1](value)
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
            call = self.app._run.call_args
            call.args[1](self.worker_result(call))
        inspect.assert_called_once_with(self.client, self.payload)

    def test_polling_adds_only_three_checks_before_the_existing_80ms_schedule(self):
        Variable = ModelTreeProjectionTests.Variable
        callbacks, delays, targets = [], [], []

        def after(delay, callback):
            delays.append(delay)
            callbacks.append(callback)

        app = SimpleNamespace(busy=False, widgets=[], status=Variable(), password=Variable(),
            confirm=Variable(), progress=mock.Mock(), after=after)
        done = mock.Mock()

        class DeferredThread:
            def __init__(self, *, target, daemon):
                targets.append(target)

            def start(self):
                pass

        with mock.patch('cliproxy_config.gui.threading.Thread', DeferredThread):
            App._run(app, lambda: 'ready', done, 'pending')
            App._run(app, mock.Mock(), mock.Mock(), 'second task must not start')
            self.assertEqual(len(targets), 1)
            for _ in range(5):
                callbacks.pop(0)()
            self.assertEqual(delays, [8, 16, 24, 32, 80, 80])
            targets[0]()
            callbacks.pop(0)()
        done.assert_called_once_with('ready')
        self.assertFalse(app.busy)

    def test_intermediate_run_preserves_password_and_final_run_clears_it(self):
        Variable = ModelTreeProjectionTests.Variable
        callbacks = []
        app = SimpleNamespace(busy=False, widgets=[], status=Variable(), password=Variable(PASSWORD),
            confirm=Variable(PASSWORD), progress=mock.Mock(), _error=mock.Mock(),
            after=lambda delay, callback: callbacks.append(callback))

        class ImmediateThread:
            def __init__(self, *, target, daemon):
                self.target = target

            def start(self):
                self.target()

        with mock.patch('cliproxy_config.gui.threading.Thread', ImmediateThread):
            App._run(app, lambda: None, mock.Mock(), 'prepare', clear_password=False)
            callbacks.pop(0)()
            self.assertEqual(app.password.get(), PASSWORD)
            self.assertEqual(app.confirm.get(), PASSWORD)
            def failed_prepare():
                raise ConfigError('准备失败。')
            App._run(app, failed_prepare, mock.Mock(), 'prepare', clear_password=False)
            callbacks.pop(0)()
            app._error.assert_called_once_with('准备失败。')
            self.assertEqual(app.password.get(), PASSWORD)
            self.assertEqual(app.confirm.get(), PASSWORD)
            App._run(app, lambda: None, mock.Mock(), 'commit')
            callbacks.pop(0)()
        self.assertEqual(app.password.get(), '')
        self.assertEqual(app.confirm.get(), '')


class DesktopFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.app = App(preferences_path=self.root / 'preferences.json')
        self.app.withdraw()
        mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename', side_effect=lambda **kw: str(self.root / kw.get('initialfile','backup.cproxybackup'))).start()
        self.error = mock.patch('cliproxy_config.gui.messagebox.showerror').start()
        self.gateway = Gateway('https://fixture.invalid/v1', ('fixture-key',),
            (model_row('claude-first'), model_row('claude-second')))

    def tearDown(self):
        self.app.destroy()
        mock.patch.stopall()
        self.temp.cleanup()

    def complete(self):
        deadline = time.monotonic() + 10
        while self.app.busy and time.monotonic() < deadline:
            self.app.update()
            time.sleep(.01)
        self.app.update()
        self.assertFalse(self.app.busy)

    def test_startup_inventory_lists_concrete_targets_without_selecting_or_creating(self):
        from cliproxy_config.codex_api import ClientStatus
        clients = tuple(ClientStatus(directory=self.root / f'api-{n}', launcher=self.root / f'Codex API{n}.app',
            available=True, installed=True, managed=True, name=f'Codex API{n}', client_id=f'fixture-{n}')
            for n in (1, 2))
        original = self.app.directory.get()
        with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=clients), \
             mock.patch('cliproxy_config.gui.create_codex_api') as create, \
             mock.patch('cliproxy_config.gui.launch_codex_api') as launch:
            self.app._load_api_target_choices()
            self.complete()
        self.assertIn('Codex API1', self.app.agent_combo.cget('values'))
        self.assertIn('Codex API2', self.app.agent_combo.cget('values'))
        self.assertEqual(self.app.agent_combo.get(), AGENTS['codex'].label)
        self.assertEqual(self.app.directory.get(), original)
        self.assertIsNone(self.app._api_client)
        create.assert_not_called()
        launch.assert_not_called()
        self.error.assert_not_called()

    def test_concrete_target_and_client_selectors_bind_the_same_instance(self):
        from cliproxy_config.codex_api import ClientStatus
        first, second = tuple(ClientStatus(directory=self.root / f'api-{n}', launcher=self.root / f'Codex API{n}.app',
            available=True, installed=True, managed=True, name=f'Codex API{n}', client_id=f'fixture-{n}')
            for n in (1, 2))
        original = self.app.directory.get()
        self.app._set_api_clients((first, second))
        self.app.agent_combo.set('Codex API2')
        self.app.agent_combo.event_generate('<<ComboboxSelected>>')
        self.assertEqual(self.app._target(), second.directory)
        self.assertIs(self.app._api_client, second)
        self.assertEqual(self.app.api_client_combo.get(), 'Codex API2')
        self.assertEqual(self.app.agent_combo.get(), 'Codex API2')
        self.app.api_client_combo.set('Codex API1')
        self.app.api_client_combo.event_generate('<<ComboboxSelected>>')
        self.assertEqual(self.app._target(), first.directory)
        self.assertEqual(self.app.agent_combo.get(), 'Codex API1')
        self.app.agent_combo.set(AGENTS['codex'].label)
        self.app.agent_combo.event_generate('<<ComboboxSelected>>')
        self.assertEqual(self.app.directory.get(), original)
        self.assertEqual(str(self.app.directory_entry.cget('state')), 'normal')
        self.error.assert_not_called()

    @unittest.skipIf(os.name == 'nt', 'macOS bundle fixtures')
    def test_concrete_api2_target_writes_only_its_real_fixture_profile_for_both_sources(self):
        import test_codex_api as fixtures
        fixture = fixtures.CodexAPITests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.app()
        first, second = (fixture.create(new_instance=True) for _ in range(2))
        first_config = (first.directory / 'config.toml').read_bytes()
        self.app._set_api_clients((first, second))
        self.app.agent_combo.set('Codex API2')
        self.app.agent_combo.event_generate('<<ComboboxSelected>>')
        self.app.backup_enabled.set(False)
        for source in ('cliproxyapi', 'magpie'):
            with self.subTest(source=source):
                payload = make_connection('https://fixture.invalid/v1', 'fixture-key-' + source,
                    [model_row('gpt-fixture-' + source)], 'gpt-fixture-' + source, source=source)
                self.app.selection.use_connection(payload)
                self.app._render_models()
                self.app._select_all(True)
                self.app._apply()
                self.complete()
                config = (second.directory / 'config.toml').read_text()
                self.assertIn('gpt-fixture-' + source, config)
                self.assertEqual((first.directory / 'config.toml').read_bytes(), first_config)
                self.assertEqual(self.app.agent_combo.get(), 'Codex API2')
                self.assertIn('Codex API2', self.app.result_summary.get())
                self.assertEqual(self.app.last_import_outcome, 'success')
        self.assertNotIn('gpt-fixture-cliproxyapi', config)
        self.error.assert_not_called()

    def test_missing_or_busy_target_selection_never_rebinds_another_client(self):
        from cliproxy_config.codex_api import ClientStatus
        first, second = tuple(ClientStatus(directory=self.root / f'api-{n}', launcher=self.root / f'Codex API{n}.app',
            available=True, installed=True, managed=True, name=f'Codex API{n}', client_id=f'fixture-{n}')
            for n in (1, 2))
        self.app._set_api_clients((first, second))
        self.app._api_client_ready(first)
        self.app.busy = True
        self.app.agent_combo.set('Codex API2')
        self.app.agent_combo.event_generate('<<ComboboxSelected>>')
        self.app.busy = False
        self.assertEqual(self.app.agent_combo.get(), 'Codex API1')
        self.assertIs(self.app._api_client, first)
        self.app.agent_combo.set('Codex API3')
        self.app.agent_combo.event_generate('<<ComboboxSelected>>')
        self.assertEqual(self.app.agent_combo.get(), 'Codex API1')
        self.assertIs(self.app._api_client, first)
        self.error.assert_called_once()

    def fetch(self):
        self.app.url.set('https://fixture.invalid/management.html#/')
        with mock.patch('cliproxy_config.gui.read_browser', return_value=self.gateway):
            self.app._fetch()
            self.complete()

    def test_reads_all_models_then_only_exports_checked_models(self):
        self.fetch()
        self.assertEqual(len(self.app.tree.get_children()), 2)
        self.assertFalse(self.app.selection.selected)
        self.app._toggle('1')
        self.assertEqual(self.app.model.get(), 'claude-second')
        self.app.search.set('claude-first')
        self.assertEqual(self.app.selection.selected, {'claude-second'})
        self.assertEqual([r['slug'] for r in self.app._payload()['catalog']['models']], ['claude-second'])
        self.app._select_all(True)
        self.assertEqual(self.app.selection.selected, {'claude-first', 'claude-second'})
        self.app._toggle('1')
        self.assertEqual(self.app.model.get(), 'claude-first')
        self.app.password.set(PASSWORD)
        self.app.confirm.set(PASSWORD)
        self.app.directory.set(str(self.root / 'client'))
        export = self.root / 'selected.cproxy'
        with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename', return_value=str(export)):
            self.app._export()
            self.complete()
        self.assertEqual([r['slug'] for r in decrypt(export.read_bytes(), PASSWORD)['catalog']['models']], ['claude-first'])
        self.error.assert_not_called()

    def test_browser_address_and_failed_refresh_clear_old_credentials(self):
        self.fetch()
        self.app._select_all(True)
        self.app.browser.set('Chrome')
        self.assertFalse(hasattr(self.app, 'profile'))
        self.assertIsNone(self.app.selection.gateway)
        self.assertFalse(self.app.selection.selected)
        self.fetch()
        with mock.patch('cliproxy_config.gui.read_browser', side_effect=ConfigError('fixture')):
            self.app._fetch()
            self.complete()
        self.assertIsNone(self.app.selection.gateway)
        self.assertEqual(self.app.key_choice.get(), '')
        self.assertFalse(self.app.keys.cget('values'))

    def test_four_agents_can_apply_to_temp_directories_and_preview_hides_keys(self):
        self.fetch()
        self.app._select_all(True)
        for agent, definition in AGENTS.items():
            with self.subTest(agent=agent):
                directory = self.root / agent
                self.app.agent.set(definition.label)
                self.app.directory.set(str(directory))
                self.app._preview()
                self.complete()
                self.assertNotIn('fixture-key', self.app.preview.get('1.0', 'end'))
                self.app.password.set(PASSWORD)
                self.app.confirm.set(PASSWORD)
                self.app._apply()
                self.complete()
                self.assertTrue(all((directory / name).is_file() for name in definition.files))
        self.error.assert_not_called()

    def test_encrypted_import_preserves_capabilities_and_connection_options(self):
        rows = [model_row('custom', context=1000000, tool_mode='direct', use_responses_lite=False)]
        payload = make_connection('https://fixture.invalid/v1', 'fixture-key', rows, 'custom')
        payload['model_settings'].update(model_reasoning_effort='high', model_auto_compact_token_limit=800000)
        payload['provider_settings']['stream_idle_timeout_ms'] = 300000
        source = self.root / 'capabilities.cproxy'
        source.write_text(encrypt(payload, PASSWORD), encoding='utf-8')
        with mock.patch('cliproxy_config.gui.filedialog.askopenfilename', return_value=str(source)), \
             mock.patch('cliproxy_config.gui.simpledialog.askstring', return_value=PASSWORD):
            self.app._import_file()
            self.complete()
        self.assertEqual(self.app._payload(), payload)
        with mock.patch('cliproxy_config.gui.fetch_models') as fetch:
            self.app._key_changed()
        fetch.assert_not_called()
        self.assertEqual(self.app._payload(), payload)
        self.app._preview()
        self.complete()
        self.assertNotIn('fixture-key', self.app.preview.get('1.0', 'end'))
        self.app._source_changed()
        self.assertIsNone(self.app.selection.imported_payload)
        self.error.assert_not_called()

    def test_imported_magpie_node_updates_source_and_preserves_selected_models(self):
        import json
        payload = make_connection('http://127.0.0.1:3425/v1', 'fixture-magpie-key',
            [model_row('gemini-fixture')], 'gemini-fixture', source='magpie')
        self.app._import_content(json.dumps(payload))
        self.complete()
        self.assertEqual(self.app.source.get(), 'Magpie')
        self.assertEqual(self.app.selection.selected, {'gemini-fixture'})
        self.assertEqual(self.app.model.get(), 'gemini-fixture')
        self.assertEqual(self.app._payload(), payload)
        self.assertEqual(self.app.proxy_login_button.cget('text'), '使用 Magpie')
        self.error.assert_not_called()

    def test_default_window_fits_all_controls(self):
        self.app._api_client = SimpleNamespace(available=True, directory=self.root / 'api', client_id='fixture-layout')
        for source in ('CLIProxyAPI', 'Magpie'):
            for target in (AGENTS['codex'].label, API_TARGET_LABEL):
                with self.subTest(source=source, target=target):
                    self.app.source.set(source)
                    self.app.agent.set(target)
                    self.app._agent_changed()
                    self.app.update_idletasks()
                    self.assertLessEqual(self.app.winfo_reqheight(), self.app.minsize()[1])
                    self.assertLessEqual(self.app.winfo_reqwidth(), self.app.minsize()[0])
                    self.assertEqual(str(self.app.open_api_button.cget('state')),
                                     'normal' if target == API_TARGET_LABEL else 'disabled')
                    self.assertEqual(str(self.app.delete_api_button.cget('state')),
                                     'normal' if target == API_TARGET_LABEL else 'disabled')
                    self.assertEqual(str(self.app.api_client_combo.cget('state')), 'readonly')
                    self.assertEqual(bool(self.app.login_controls.winfo_manager()), target != API_TARGET_LABEL)

    def test_delete_api_client_in_hidden_window_clears_selection_without_selecting_another(self):
        import json
        clients = tuple(SimpleNamespace(client_id=f'fixture-{number}', name=f'Codex API{number}',
            available=True, installed=True, managed=True, legacy=False, notes=(),
            directory=self.root / f'api-{number}', launcher=self.root / f'Codex API{number}.app')
            for number in (1, 2))
        first, second = clients
        self.app.directory.set(str(self.root / 'official'))
        self.app._api_client_ready(first)
        self.app._set_api_clients(clients)
        self.assertEqual(str(self.app.delete_api_button.cget('state')), 'normal')
        plan = SimpleNamespace(client=first, client_id=first.client_id, name=first.name,
            needs_quit=False, running_pids=(), keep_history=False)
        result = SimpleNamespace(client_id=first.client_id, name=first.name,
            moved_count=3, retained_count=0, notes=('已移入受限撤销区。',), recoverable=True)
        with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_delete', return_value=plan) as prepare, \
             mock.patch('cliproxy_config.gui.api_client_facade.preview_api_delete', return_value='固定安全预览'), \
             mock.patch('cliproxy_config.gui.api_client_facade.commit_api_delete', return_value=result) as commit, \
             mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=(second,)), \
             mock.patch('cliproxy_config.gui.messagebox.askyesno', return_value=True) as confirm:
            self.app._delete_api_client()
            self.complete()
            self.app._discover_api_client()
            self.complete()
        prepare.assert_called_once_with(first, keep_history=False)
        commit.assert_called_once_with(plan)
        confirm.assert_called_once()
        self.assertEqual(self.app.agent.get(), API_TARGET_LABEL)
        self.assertIsNone(self.app._api_client)
        self.assertEqual(self.app.directory.get(), '')
        self.assertEqual(self.app.api_client_choice.get(), '')
        self.assertEqual(str(self.app.delete_api_button.cget('state')), 'disabled')
        self.assertEqual(str(self.app.directory_entry.cget('state')), 'readonly')
        self.assertEqual(tuple(self.app.api_client_combo.cget('values')), (second.name,))
        self.assertNotIn(first.name, self.app.agent_combo.cget('values'))
        self.assertIn(second.name, self.app.agent_combo.cget('values'))
        self.assertEqual(self.app.agent_combo.get(), API_TARGET_LABEL)
        saved = json.loads(self.app.preferences_path.read_text(encoding='utf-8'))
        self.assertNotIn('api_client_id', saved)
        self.assertTrue(saved['api_client_selection_required'])
        self.assertFalse(first.directory.exists())
        self.assertFalse(first.launcher.exists())
        self.error.assert_not_called()

    def test_discovery_selects_explicit_api_target_and_keeps_official_files(self):
        from cliproxy_config.agents import prepare_import
        self.fetch()
        self.app._select_all(True)
        official, api = self.root / 'official', self.root / 'api'
        official.mkdir()
        original = b'model = "keep-original"\n'
        (official / 'config.toml').write_bytes(original)
        self.app.directory.set(str(official))
        client = SimpleNamespace(available=True, directory=api, notes=(), launcher=self.root / 'Codex API.app', legacy=True)
        with mock.patch('cliproxy_config.gui.api_client_facade.list_codex_api_clients', return_value=(client,)):
            self.app._discover_api_client()
            self.complete()
        self.assertIn(API_TARGET_LABEL, self.app.agent_combo.cget('values'))
        self.assertEqual(self.app.agent.get(), API_TARGET_LABEL)
        self.assertEqual(str(self.app.directory_entry.cget('state')), 'readonly')
        self.assertEqual(str(self.app.directory_button.cget('state')), 'disabled')
        self.assertIn('Codex API', self.app.api_client_name.get())
        self.app.agent.set(AGENTS['codex'].label)
        self.app.agent_combo.event_generate('<<ComboboxSelected>>')
        self.assertEqual(self.app.directory.get(), str(official))
        self.assertEqual(str(self.app.directory_entry.cget('state')), 'normal')
        self.app.agent.set(API_TARGET_LABEL)
        self.app.agent_combo.event_generate('<<ComboboxSelected>>')
        self.assertEqual(self.app.directory.get(), str(api))
        self.assertEqual(str(self.app.directory_entry.cget('state')), 'readonly')
        with mock.patch('cliproxy_config.gui.api_client_facade.preview_api_client', return_value='fixture masked preview') as preview:
            self.app._preview()
            self.complete()
        preview.assert_called_once_with(client, self.app._payload())
        self.assertIn(API_TARGET_LABEL, self.app.preview_window.title())
        self.assertIn('Codex API（原有入口）', self.app.preview_window.title())
        self.assertIn(f'配置目录：{api}', self.app.preview.get('1.0', 'end'))
        self.assertNotIn('fixture-key', self.app.preview.get('1.0', 'end'))
        self.app.backup_enabled.set(False)
        prepared = SimpleNamespace(client=client, plan=prepare_import('codex', self.app._payload()),
                                   directory=api, recovered=False)
        with mock.patch('cliproxy_config.gui.api_client_facade.prepare_api_import', return_value=prepared), \
             mock.patch('cliproxy_config.gui.api_client_facade.commit_api_import', return_value=None) as commit:
            self.app._apply()
            self.complete()
        commit.assert_called_once_with(prepared, None, backup=False, backup_path=None)
        # Switching the current target must not relabel the completed import.
        self.app.agent.set(AGENTS['codex'].label)
        self.app.agent_combo.event_generate('<<ComboboxSelected>>')
        self.assertEqual(self.app.directory.get(), str(official))
        self.assertEqual(str(self.app.directory_entry.cget('state')), 'normal')
        self.assertFalse(api.exists())
        self.assertEqual(list(official.iterdir()), [official / 'config.toml'])
        self.assertEqual((official / 'config.toml').read_bytes(), original)
        self.assertIn(API_TARGET_LABEL, self.app.result_window.title())
        self.assertIn(f'目标软件：{API_TARGET_LABEL}', self.app.result_summary.get())
        self.assertIn(f'配置目录：{api}', self.app.result_summary.get())
        self.assertIn('当前客户端：Codex API（原有入口）', self.app.result_summary.get())
        self.error.assert_not_called()

    def test_api_failure_and_empty_results_keep_the_explicit_target(self):
        from cliproxy_config.agents import prepare_import
        self.fetch()
        self.app._select_all(True)
        plan = prepare_import('codex', self.app._payload())
        for result, error in ((plan, 'fixture failure'), (SimpleNamespace(accepted=(), skipped=()), None)):
            with self.subTest(error=error):
                self.app._show_import_result('codex', result, error=error,
                    target_label=API_TARGET_LABEL, directory=self.root / 'api', client_name='Codex API（原有入口）')
                self.assertIn(API_TARGET_LABEL, self.app.result_window.title())
                self.assertIn('Codex API（原有入口）', self.app.result_window.title())
                self.assertIn(f'配置目录：{self.root / "api"}', self.app.result_summary.get())
                self.assertNotIn('已导入', self.app.result_summary.get())

    def test_default_combo_values_and_keyboard_indices_are_current_for_special_names(self):
        names = ('model with spaces', 'model{braces}', r'model\backslash', '模型中文', 'model"quote')
        self.app.selection.use_gateway(Gateway('https://fixture.invalid/v1', ('fixture-key',),
                                              tuple(model_row(name) for name in names)))
        self.app._select_all(True)
        self.assertEqual(self.app.defaults.cget('values'), names)
        for index, name in enumerate(names):
            self.app.defaults.current(index)
            self.assertEqual(self.app.model.get(), name)
            self.assertEqual(self.app.selection.default_model, name)
        self.app._toggle('2')
        self.assertEqual(self.app.defaults.cget('values'), names[:2] + names[3:])
        self.app.defaults.current(2)
        self.assertEqual(self.app.model.get(), names[3])

class CodexLoginFlowTests(unittest.TestCase):
    setUp = DesktopFlowTests.setUp
    tearDown = DesktopFlowTests.tearDown
    complete = DesktopFlowTests.complete

    def prepare(self):
        from cliproxy_config.agents import apply_agent
        directory = self.root / 'login-client'
        payload = make_connection(self.gateway.base_url, 'fixture-key', list(self.gateway.models), 'claude-second')
        apply_agent('codex', directory, payload, backup=False)
        self.app.directory.set(str(directory))
        return directory

    def test_both_buttons_switch_without_fetching_or_selecting_models(self):
        import tomllib
        from cliproxy_config.config import FILES, PROVIDER, atomic_write
        directory = self.prepare()
        atomic_write(directory / 'auth.json', b'{"tokens":"keep-oauth"}')
        self.assertIsNone(self.app.selection.gateway)
        self.app.backup_enabled.set(False)
        with mock.patch.object(self.app, '_payload', side_effect=AssertionError('no model request')), \
             mock.patch.object(self.app, '_password', side_effect=AssertionError('no encryption')), \
             mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename', side_effect=AssertionError('no backup')):
            for mode, provider in (('oauth', 'openai'), ('cliproxyapi', PROVIDER)):
                self.app._switch_login(mode)
                self.complete()
                document = tomllib.loads((directory / FILES[0]).read_text(encoding='utf-8'))
                self.assertEqual(document['model_provider'], provider)
                self.assertIn('新建会话', self.app.status.get())
        self.assertEqual((directory / 'auth.json').read_bytes(), b'{"tokens":"keep-oauth"}')
        self.error.assert_not_called()

    def test_cancelled_password_or_backup_location_keeps_current_mode(self):
        from cliproxy_config.config import _snapshot
        directory = self.prepare()
        before = _snapshot(directory)
        with mock.patch.object(self.app, '_password', return_value=None), \
             mock.patch.object(self.app, '_backup_location', side_effect=AssertionError('password cancelled')):
            self.app._switch_login('oauth')
            self.complete()
        self.assertEqual(_snapshot(directory), before)
        self.app.backup_encrypted.set(False)
        with mock.patch.object(self.app, '_backup_location', return_value=None):
            self.app._switch_login('oauth')
            self.complete()
        self.assertEqual(_snapshot(directory), before)
        self.assertFalse(self.app.busy)

    def test_encrypted_switch_backup_can_restore_the_proxy(self):
        from cliproxy_config.config import _snapshot, restore_backup
        directory = self.prepare()
        before = _snapshot(directory)
        self.app.password.set(PASSWORD)
        self.app.confirm.set(PASSWORD)
        destination = self.root / 'login-before.cproxybackup'
        with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename', return_value=str(destination)):
            self.app._switch_login('oauth')
            self.complete()
        self.assertIn(str(destination), self.app.status.get())
        self.assertNotEqual(_snapshot(directory), before)
        restore_backup(directory, destination.read_bytes(), PASSWORD)
        self.assertEqual(_snapshot(directory), before)
        self.error.assert_not_called()

    def test_unavailable_proxy_is_rejected_before_password_or_save_dialog(self):
        self.app.directory.set(str(self.root / 'not-imported'))
        with mock.patch.object(self.app, '_password', side_effect=AssertionError('validate first')), \
             mock.patch.object(self.app, '_backup_location', side_effect=AssertionError('validate first')):
            self.app._switch_login('cliproxyapi')
            self.complete()
        self.assertIn('先一键导入', self.app.status.get())
        self.assertFalse(self.app.busy)
        self.assertFalse((self.root / 'not-imported').exists())

    def test_controls_are_only_shown_for_codex_and_fit_minimum_width(self):
        self.app.update_idletasks()
        self.assertEqual(self.app.login_controls.winfo_manager(), 'pack')
        self.assertLessEqual(self.app.winfo_reqwidth(), self.app.minsize()[0])
        self.assertLessEqual(self.app.winfo_reqheight(), self.app.minsize()[1])
        for agent in AGENTS:
            self.app.agent.set(AGENTS[agent].label)
            self.app.update_idletasks()
            self.assertEqual(self.app.login_controls.winfo_manager(), 'pack' if agent == 'codex' else '')
            self.assertEqual(str(self.app.open_api_button.cget('state')), 'disabled')
        self.app._switch_login('oauth')
        self.complete()
        self.assertIn('仅支持 GPT / Codex', self.app.status.get())


class UnifiedDesktopFlowTests(unittest.TestCase):
    setUp = DesktopFlowTests.setUp
    tearDown = DesktopFlowTests.tearDown
    complete = DesktopFlowTests.complete
    fetch = DesktopFlowTests.fetch
    def test_plain_text_paste_and_file_drop_preserve_model_metadata(self):
        import json
        from types import SimpleNamespace
        from cliproxy_config.crypto import encode_document
        payload=make_connection(self.gateway.base_url,'fixture-key',list(self.gateway.models),'claude-second')
        self.app._import()
        with mock.patch.object(self.app,'clipboard_get',return_value=encode_document(payload)):
            self.app._paste_import()
        self.app._import_content(self.app.import_text.get('1.0','end'))
        self.complete()
        self.assertEqual(self.app._payload(),payload)
        source=self.root/'含 空格的节点.json'
        source.write_text(encode_document(payload),encoding='utf-8')
        self.app._select_all(False)
        self.app._drop_files(SimpleNamespace(data=self.app.tk.call('list',str(source))))
        self.complete()
        self.assertEqual(self.app.selection.selected,{'claude-first','claude-second'})
        self.assertEqual(self.app._payload(),payload)
        self.error.assert_not_called()

    def test_invalid_or_cancelled_import_keeps_existing_selection(self):
        self.fetch();self.app._select_all(True)
        original=self.app._payload()
        self.app._import_content('{broken')
        self.assertEqual(self.app._payload(),original)
        self.error.reset_mock()
        with mock.patch('cliproxy_config.gui.simpledialog.askstring',return_value=None):
            self.app._import_content(encrypt(original,PASSWORD))
        self.assertEqual(self.app._payload(),original)
        self.assertFalse(self.app.busy)
        with mock.patch('cliproxy_config.gui.simpledialog.askstring',return_value='wrong-password'):
            self.app._import_content(encrypt(original,PASSWORD));self.complete()
        self.assertEqual(self.app._payload(),original)

    def test_plain_export_and_no_backup_import_do_not_ask_for_password(self):
        from cliproxy_config.crypto import decode_document
        self.fetch();self.app._select_all(True)
        self.app.export_encrypted.set(False)
        destination=self.root/'chosen exports'/'models.json'
        with mock.patch.object(self.app,'_password',side_effect=AssertionError('must not ask')), \
             mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename',return_value=str(destination)):
            self.app._export();self.complete()
        self.assertEqual(decode_document(destination.read_bytes()),self.app._payload())
        self.app.backup_enabled.set(False)
        directory=self.root/'no-backup-client';self.app.directory.set(str(directory))
        with mock.patch.object(self.app,'_password',side_effect=AssertionError('must not ask')), \
             mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename',side_effect=AssertionError('no backup dialog')):
            self.app._apply();self.complete()
        self.assertTrue((directory/'config.toml').is_file())
        self.assertFalse((directory/'cliproxy-config-backups').exists())
        self.error.assert_not_called()

    def test_codex_import_repairs_broken_config_before_writing(self):
        import tomllib
        from cliproxy_config.config import FILES, PROVIDER, atomic_write
        self.fetch();self.app._select_all(True)
        self.app.agent.set(AGENTS['codex'].label)
        directory = self.root / 'broken-codex'
        atomic_write(directory / FILES[0], b'[broken')
        atomic_write(directory / 'auth.json', b'{"tokens":"keep-oauth"}')
        self.app.directory.set(str(directory))
        self.app.backup_enabled.set(False)
        self.app._apply();self.complete()
        parsed = tomllib.loads((directory / FILES[0]).read_text(encoding='utf-8'))
        self.assertEqual(parsed['model_provider'], PROVIDER)
        self.assertEqual((directory / 'auth.json').read_bytes(), b'{"tokens":"keep-oauth"}')
        self.assertIn('已自动修复后导入', self.app.result_summary.get())
        self.assertEqual(self.app.last_import_outcome, 'success')
        self.error.assert_not_called()

    def test_remembers_both_paths_across_restart_without_saving_keys(self):
        import json
        self.fetch();self.app._select_all(True)
        self.app.export_encrypted.set(False);self.app.backup_encrypted.set(False)
        exported=self.root/'export dir'/'models.json'
        backup=self.root/'backup dir'/'before.cproxybackup'
        with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename',return_value=str(exported)):
            self.app._export();self.complete()
        self.app.directory.set(str(self.root/'client'))
        with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename',return_value=str(backup)):
            self.app._apply();self.complete()
        saved=(self.root/'preferences.json').read_text(encoding='utf-8')
        self.assertNotIn('fixture-key',saved)
        self.assertNotIn(PASSWORD,saved)
        self.assertNotIn('profile',json.loads(saved))
        restarted=App(preferences_path=self.root/'preferences.json');restarted.withdraw()
        try:
            self.assertEqual(restarted._initial_directory('export'),str(exported.parent))
            self.assertEqual(restarted._initial_directory('backup'),str(backup.parent))
            self.assertFalse(restarted.export_encrypted.get())
            self.assertFalse(restarted.backup_encrypted.get())
        finally:restarted.destroy()
        self.error.assert_not_called()

    def test_cancelled_backup_destination_does_not_write_configuration(self):
        self.fetch();self.app._select_all(True)
        self.app.backup_encrypted.set(False)
        target=self.root/'cancelled-client';self.app.directory.set(str(target))
        with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename',return_value=''):
            self.app._apply()
            self.complete()
        self.assertFalse(target.exists())
        self.assertFalse(self.app.busy)
        self.error.assert_not_called()


    def test_malformed_legacy_backup_does_not_write_or_prompt_for_saving(self):
        import json
        self.app.agent.set(AGENTS['claude-code'].label)
        target=self.root/'invalid-backup-target';self.app.directory.set(str(target))
        source=self.root/'broken.cproxybackup'
        source.write_text(json.dumps({'kind':'backup','version':1,'agent':'claude',
            'directory':str(target),'files':[{}]}),encoding='utf-8')
        with mock.patch('cliproxy_config.gui.filedialog.askopenfilename',return_value=str(source)), \
             mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename',side_effect=AssertionError('must not save')):
            self.app._restore()
            self.complete()
        self.assertFalse(target.exists())
        self.error.assert_called_once()


class CompatibleImportFlowTests(unittest.TestCase):
    setUp = DesktopFlowTests.setUp
    tearDown = DesktopFlowTests.tearDown
    complete = DesktopFlowTests.complete
    fetch = DesktopFlowTests.fetch

    def test_cross_vendor_route_keeps_true_name_through_preview_import_and_probe(self):
        import json
        from cliproxy_config.agents import CLAUDE_PROFILE
        native = 'gpt-desktop-fixture'
        route = 'claude-fable-5-dd-' + native[::-1]
        self.gateway = Gateway(self.gateway.base_url, self.gateway.keys,
                               (model_row(native, claude_model_id=route),))
        self.fetch()
        self.app._select_all(True)
        self.app.agent.set(AGENTS['claude'].label)
        target = self.root / 'cross-vendor-client'
        self.app.directory.set(str(target))
        self.app.backup_enabled.set(False)
        self.app._preview()
        self.complete()
        preview = self.app.preview.get('1.0', 'end')
        self.assertIn(native, preview)
        self.assertNotIn('fixture-key', preview)
        self.app._apply()
        self.complete()
        self.assertEqual(self.app.model.get(), native)
        self.assertEqual(self.app.last_import_plan.accepted, (native,))
        profile = json.loads((target / CLAUDE_PROFILE).read_bytes())
        self.assertEqual(profile['inferenceModels'][0]['name'], route)
        self.assertEqual(profile['inferenceModels'][0]['labelOverride'], native)
        with mock.patch('cliproxy_config.gui.test_model', return_value='已实测') as probe:
            self.app._test()
            self.complete()
        self.assertEqual(probe.call_args.args[0]['model'], native)
        self.assertEqual(probe.call_args.args[1], 'messages')
        self.assertEqual(probe.call_args.kwargs, {'agent': 'claude'})
        self.assertEqual(self.app.selection.payload()['catalog']['models'][0]['claude_model_id'], route)
        self.error.assert_not_called()

    def test_invalid_existing_configuration_is_rejected_before_backup_dialogs(self):
        self.fetch()
        self.app._select_all(True)
        self.app.agent.set(AGENTS['claude-code'].label)
        target = self.root / 'invalid-existing-client'
        target.mkdir()
        original = b'{broken'
        (target / 'settings.json').write_bytes(original)
        self.app.directory.set(str(target))
        with mock.patch.object(self.app, '_password', side_effect=AssertionError('validate first')), \
             mock.patch.object(self.app, '_backup_location', side_effect=AssertionError('validate first')):
            self.app._apply()
            self.complete()
        self.assertFalse(self.app.busy)
        self.assertEqual((target / 'settings.json').read_bytes(), original)
        self.error.assert_called_once()

    def mixed_selection(self):
        rows = (model_row('gpt-image-fixture'), model_row('gpt-vision', input_modalities=['text', 'image']),
                model_row('claude-vision'), model_row('text-embedding-fixture'))
        self.gateway = Gateway(self.gateway.base_url, self.gateway.keys, rows)
        self.fetch()
        self.app._select_all(True)
        self.app.agent.set(AGENTS['claude'].label)
        self.app.directory.set(str(self.root / 'claude-client'))

    def test_all_selected_import_reports_each_model_and_exports_keep_full_selection(self):
        import json
        from cliproxy_config.agents import CLAUDE_PROFILE
        from cliproxy_config.crypto import decode_document
        self.mixed_selection()
        selected = set(self.app.selection.selected)
        self.app._preview()
        self.complete()
        preview = self.app.preview.get('1.0', 'end')
        self.assertIn('可导入 1 个，跳过 3 个', preview)
        self.assertIn('Images API', preview)
        self.assertIn('改用 claude-vision', preview)
        self.assertNotIn('fixture-key', preview)
        self.app.backup_enabled.set(False)
        with mock.patch('cliproxy_config.gateway._request', side_effect=AssertionError('no paid requests')):
            self.app._apply()
            self.complete()
        self.assertEqual(self.app.last_import_outcome, 'success')
        self.assertEqual(self.app.model.get(), 'claude-vision')
        self.assertEqual(self.app.selection.selected, selected)
        records = {values[0]: values[1:] for item in self.app.result_tree.get_children()
                   for values in [self.app.result_tree.item(item, 'values')]}
        self.assertEqual(records['claude-vision'][0], '已导入')
        self.assertIn('未进行联网调用', records['claude-vision'][1])
        self.assertEqual(records['gpt-image-fixture'][0], '已跳过')
        self.assertIn('Images API', records['gpt-image-fixture'][1])
        self.assertIn('缺少 Claude 桌面兼容路由', records['gpt-vision'][1])
        self.assertIn('向量', records['text-embedding-fixture'][1])
        self.assertIn('已改用 claude-vision', self.app.result_summary.get())
        profile = json.loads((self.root / 'claude-client' / CLAUDE_PROFILE).read_bytes())
        self.assertEqual([r['name'] for r in profile['inferenceModels']], ['claude-vision'])
        for encrypted in (False, True):
            self.app.export_encrypted.set(encrypted)
            self.app.password.set(PASSWORD)
            self.app.confirm.set(PASSWORD)
            destination = self.root / ('all.cproxy' if encrypted else 'all.json')
            with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename', return_value=str(destination)):
                self.app._export()
                self.complete()
            payload = decode_document(destination.read_bytes(), PASSWORD if encrypted else None)
            self.assertEqual({row['slug'] for row in payload['catalog']['models']}, selected)
        self.error.assert_not_called()

    def test_all_incompatible_skip_password_backup_and_configuration_writes(self):
        self.gateway = Gateway(self.gateway.base_url, self.gateway.keys, (model_row('gpt-image-fixture'),))
        self.fetch()
        self.app._select_all(True)
        target = self.root / 'must-not-exist'
        self.app.directory.set(str(target))
        with mock.patch.object(self.app, '_password', side_effect=AssertionError('no password')), \
             mock.patch.object(self.app, '_backup_location', side_effect=AssertionError('no backup')), \
             mock.patch('cliproxy_config.gui.commit_agent_import', side_effect=AssertionError('no writes')), \
             mock.patch('cliproxy_config.gui.test_model', side_effect=AssertionError('no paid request')):
            self.app._apply()
            self.complete()
            self.app._test()
        self.assertEqual(self.app.last_import_outcome, 'empty')
        self.assertIn('未修改任何配置', self.app.result_summary.get())
        self.assertFalse(target.exists())
        self.assertFalse(self.app.busy)
        self.error.assert_not_called()

    def test_missing_codex_catalog_is_allowed_for_claude_then_reported_for_codex(self):
        self.gateway = Gateway(self.gateway.base_url, self.gateway.keys,
                               ({'id': 'claude-custom', 'owned_by': 'fixture'},))
        self.fetch()
        self.app._select_all(True)
        self.app.backup_enabled.set(False)
        self.app.agent.set(AGENTS['claude'].label)
        self.app.directory.set(str(self.root / 'claude'))
        self.app._apply()
        self.complete()
        self.assertEqual(self.app.last_import_outcome, 'success')
        self.app.agent.set(AGENTS['codex'].label)
        target = self.root / 'codex'
        self.app.directory.set(str(target))
        self.app._apply()
        self.complete()
        self.assertEqual(self.app.last_import_outcome, 'empty')
        self.assertIn('原生上下文', self.app.last_import_plan.skipped[0].reason)
        self.assertFalse(target.exists())

    def test_incompatible_default_is_never_silently_substituted_for_a_paid_probe(self):
        self.mixed_selection()
        with mock.patch('cliproxy_config.gui.test_model') as probe:
            self.app._test()
        probe.assert_not_called()
        self.assertEqual(self.app.model.get(), 'gpt-image-fixture')
        self.error.assert_called_once()
        self.assertIn('请先选择', self.app.status.get())

    def test_write_failure_reports_no_success_and_does_not_change_default(self):
        self.mixed_selection()
        self.app.backup_enabled.set(False)
        with mock.patch('cliproxy_config.gui.commit_agent_import', side_effect=ConfigError('模拟写入失败')):
            self.app._apply()
            self.complete()
        self.assertEqual(self.app.last_import_outcome, 'failed')
        self.assertEqual(self.app.model.get(), 'gpt-image-fixture')
        records = [self.app.result_tree.item(item, 'values') for item in self.app.result_tree.get_children()]
        self.assertNotIn('已导入', [row[1] for row in records])
        self.assertEqual(records[0][1:], ('未导入', '模拟写入失败'))
        self.assertFalse((self.root / 'claude-client').exists())

    def test_result_details_and_close_button_remain_visible_at_minimum_size(self):
        from cliproxy_config.agents import prepare_import
        self.mixed_selection()
        plan = prepare_import('claude', self.app._payload())
        self.app._show_import_result('claude', plan)
        self.app.result_window.geometry('760x400')
        self.app.update()
        window = self.app.result_window
        button = self.app.result_close
        bottom = button.winfo_rooty() - window.winfo_rooty() + button.winfo_height()
        self.assertTrue(button.winfo_ismapped())
        self.assertLessEqual(bottom, window.winfo_height())
        self.assertGreater(self.app.result_tree.winfo_height(), 30)
        button.invoke()
        self.assertEqual(window.state(), 'withdrawn')


class WorkflowStabilityTests(unittest.TestCase):
    setUp = DesktopFlowTests.setUp
    tearDown = DesktopFlowTests.tearDown
    complete = DesktopFlowTests.complete
    fetch = DesktopFlowTests.fetch

    def test_progress_and_dialog_controls_recover_when_a_running_dialog_is_closed(self):
        import threading
        ready = threading.Event()
        self.app._import()
        buttons = [widget for widget in self.app.widgets if str(widget).startswith(str(self.app.import_window))]
        self.assertEqual(len(buttons), 4)
        try:
            self.app._run(lambda: ready.wait(5), lambda _: self.app.status.set('完成'), '处理中')
            self.assertTrue(self.app.busy)
            self.assertEqual(self.app.progress.winfo_manager(), 'pack')
            self.assertTrue(all(str(widget.cget('state')) == 'disabled' for widget in buttons))
            self.app.import_window.destroy()
        finally:
            ready.set()
        self.complete()
        self.assertEqual(self.app.progress.winfo_manager(), '')
        self.assertEqual(self.app.status.get(), '完成')
        self.app._run(lambda: True, lambda _: self.app.status.set('再次完成'), '再次运行')
        self.complete()
        self.assertEqual(self.app.status.get(), '再次完成')
        self.assertTrue(all(widget.winfo_exists() for widget in self.app.widgets))
        self.error.assert_not_called()

    def test_worker_failure_stops_progress_and_restores_the_controls(self):
        def fail():
            raise ConfigError('模拟失败')
        states = [(widget, str(widget.cget('state'))) for widget in self.app.widgets]
        self.app._run(fail, lambda _: self.fail('must not succeed'), '处理中')
        self.complete()
        self.assertEqual(self.app.progress.winfo_manager(), '')
        for widget, state in states:
            self.assertEqual(str(widget.cget('state')), state)
        self.error.assert_called_once()

    def test_export_does_not_overwrite_codex_account_credentials(self):
        self.fetch()
        self.app._select_all(True)
        self.app.export_encrypted.set(False)
        target = self.root / 'client'
        target.mkdir()
        self.app.directory.set(str(target))
        auth = target / 'auth.json'
        auth.write_bytes(b'{"fixture":"existing-account"}')
        with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename', return_value=str(auth)):
            self.app._export()
        self.assertEqual(auth.read_bytes(), b'{"fixture":"existing-account"}')
        self.assertFalse(self.app.busy)
        self.error.assert_called_once()

    def test_corrupted_export_filename_preference_falls_back_to_default(self):
        self.fetch()
        self.app._select_all(True)
        self.app.export_encrypted.set(False)
        self.app.preferences['export_filename'] = {'invalid': True}
        with mock.patch('cliproxy_config.gui.filedialog.asksaveasfilename', return_value='') as choose:
            self.app._export()
        self.assertEqual(choose.call_args.kwargs['initialfile'], '模型节点.json')
        self.error.assert_not_called()

    def test_invalid_codex_home_does_not_prevent_opening_the_window(self):
        with mock.patch('cliproxy_config.gui.default_directory', side_effect=ConfigError('CODEX_HOME 无效')):
            app = App(preferences_path=self.root / 'invalid-home-prefs.json')
        try:
            app.withdraw()
            app.update_idletasks()
            self.assertEqual(app.directory.get(), '')
            self.assertIn('手动选择配置目录', app.status.get())
        finally:
            app.destroy()
        self.error.assert_not_called()


class PermissionFreeBrowserTests(unittest.TestCase):
    setUp = DesktopFlowTests.setUp
    tearDown = DesktopFlowTests.tearDown
    complete = DesktopFlowTests.complete

    def test_legacy_browser_preference_defaults_to_builtin_without_losing_paths(self):
        import json
        for browser in ('Brave', 'Chrome'):
            with self.subTest(browser=browser):
                self.app.destroy()
                path=self.root/'preferences.json'
                path.write_text(json.dumps({'browser':browser,'url':'https://fixture.invalid',
                    'backup_directory':str(self.root),'export_directory':str(self.root)}),encoding='utf-8')
                self.app=App(preferences_path=path);self.app.withdraw()
                self.assertEqual(self.app.browser.get(),'内置登录窗口')
                self.assertEqual(self.app._initial_directory('backup'),str(self.root))
                self.assertEqual(self.app._initial_directory('export'),str(self.root))
                self.app.browser.set(browser)
                self.assertTrue(self.app._save_preferences())
                self.app.destroy()
                self.app=App(preferences_path=path);self.app.withdraw()
                self.assertEqual(self.app.browser.get(),browser)
        self.error.assert_not_called()

    def test_permission_denied_opens_builtin_without_an_error_dialog_and_remembers_it(self):
        import json
        from cliproxy_config.browser import BrowserUnavailable
        self.app.url.set('https://fixture.invalid')
        self.app.browser.set('Chrome')
        with mock.patch('cliproxy_config.gui.read_browser',side_effect=[BrowserUnavailable('denied'),self.gateway]) as reader:
            self.app._fetch();self.complete()
        self.assertEqual(reader.call_args_list,[mock.call('https://fixture.invalid','Chrome'),
                                               mock.call('https://fixture.invalid','内置登录窗口')])
        self.assertEqual(self.app.browser.get(),'内置登录窗口')
        self.assertIs(self.app.selection.gateway,self.gateway)
        self.assertEqual(len(self.app.tree.get_children()),2)
        self.assertEqual(json.loads((self.root/'preferences.json').read_text(encoding='utf-8'))['browser'],'内置登录窗口')
        self.error.assert_not_called()

    def test_backend_failure_or_cancellation_does_not_open_another_window(self):
        self.app.url.set('https://fixture.invalid')
        self.app.browser.set('Brave')
        for message in ('HTTP 401：客户端密钥无效。','后台标签页已关闭，已取消网页获取。'):
            with self.subTest(message=message),mock.patch('cliproxy_config.gui.read_browser',side_effect=ConfigError(message)) as reader:
                self.app._fetch();self.complete()
                reader.assert_called_once_with('https://fixture.invalid','Brave')
                self.assertIsNone(self.app.selection.gateway)

    def test_builtin_failure_does_not_retry_or_switch_to_external_browser(self):
        from cliproxy_config.browser import BrowserUnavailable
        self.app.url.set('https://fixture.invalid')
        self.assertEqual(self.app.browser.get(),'内置登录窗口')
        with mock.patch('cliproxy_config.gui.read_browser',side_effect=BrowserUnavailable('fixture')) as reader:
            self.app._fetch();self.complete()
        reader.assert_called_once_with('https://fixture.invalid','内置登录窗口')
        self.error.assert_called_once()


if __name__ == '__main__':
    unittest.main()
