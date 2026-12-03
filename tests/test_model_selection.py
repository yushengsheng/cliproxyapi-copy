from copy import deepcopy
import unittest

from cliproxy_config.crypto import ConfigError
from cliproxy_config.gateway import Gateway, make_connection
from cliproxy_config.model_selection import ModelSelection
from model_fixtures import model_row


class ModelSelectionTests(unittest.TestCase):
    def setUp(self):
        self.rows = (model_row('second'), model_row('first'))
        self.gateway = Gateway('https://fixture.invalid/v1', ('fixture-one', 'fixture-two'), self.rows)
        self.selection = ModelSelection()

    def test_selection_keeps_catalog_order_and_replaces_only_unselected_default(self):
        self.selection.use_gateway(self.gateway)
        self.selection.toggle('first')
        self.assertEqual(self.selection.default_model, 'first')
        self.selection.select_all(True)
        self.assertEqual(self.selection.choices, ('second', 'first'))
        self.assertEqual(self.selection.default_model, 'first')
        self.selection.toggle('first')
        payload = self.selection.payload()
        self.assertEqual(payload['model'], 'second')
        self.assertEqual([row['slug'] for row in payload['catalog']['models']], ['second'])
        self.selection.toggle('unknown')
        self.assertEqual(self.selection.selected, {'second'})
        self.selection.select_all(False)
        self.assertEqual(self.selection.default_model, '')
        with self.assertRaises(ConfigError):
            self.selection.payload()

    def test_import_roundtrip_keeps_metadata_and_options_without_aliasing_input(self):
        rows = [model_row('second', claude_model_id='claude-fable-5-dd-dnoces'), self.rows[1]]
        payload = make_connection(self.gateway.base_url, 'fixture-one', rows, 'second')
        payload['provider_settings']['stream_idle_timeout_ms'] = 300000
        payload['model_settings'].update(model_reasoning_effort='high', model_context_window=200000)
        expected = deepcopy(payload)
        self.selection.use_connection(payload)
        payload['catalog']['models'][0]['context_window'] = 1
        self.assertEqual(self.selection.payload(), expected)
        exported = self.selection.payload()
        exported['catalog']['models'][0]['context_window'] = 2
        self.assertEqual(self.selection.payload(), expected)
        self.selection.default_model = 'first'
        changed = self.selection.payload()
        self.assertEqual(changed['provider_settings'], expected['provider_settings'])
        self.assertEqual(changed['model_settings']['model_reasoning_effort'], 'medium')
        self.assertNotIn('model_context_window', changed['model_settings'])
        self.assertNotIn('fixture-one', repr(self.selection))

    def test_key_switch_preserves_same_key_selection_and_clears_before_refresh(self):
        payload = make_connection(self.gateway.base_url, 'fixture-one', list(self.rows), 'first')
        self.selection.use_connection(payload)
        before = self.selection.payload()
        self.assertFalse(self.selection.switch_key(0))
        self.assertEqual(self.selection.payload(), before)
        self.selection.use_gateway(self.gateway)
        self.selection.select_all(True)
        self.assertFalse(self.selection.switch_key(9))
        self.assertEqual(self.selection.choices, ('second', 'first'))
        self.assertTrue(self.selection.switch_key(1))
        self.assertEqual(self.selection.key_index, 1)
        self.assertFalse(self.selection.models)
        self.assertFalse(self.selection.selected)
        self.assertIsNone(self.selection.imported_payload)
        with self.assertRaises(ConfigError):
            self.selection.payload()
        self.selection.use_models(self.rows)
        self.selection.toggle('first')
        self.assertEqual(self.selection.payload()['api_key'], 'fixture-two')

    def test_new_source_and_clear_drop_previous_credentials_options_and_default(self):
        payload = make_connection(self.gateway.base_url, 'fixture-one', list(self.rows), 'first')
        self.selection.use_connection(payload)
        other = Gateway('https://other.invalid/v1', ('fixture-new',), (model_row('third'),))
        self.selection.use_gateway(other)
        self.assertEqual(self.selection.default_model, '')
        self.assertFalse(self.selection.selected)
        self.assertIsNone(self.selection.imported_payload)
        self.selection.toggle('third')
        self.assertEqual(self.selection.payload()['api_key'], 'fixture-new')
        self.selection.clear()
        self.assertIsNone(self.selection.gateway)
        self.assertEqual(self.selection.key_index, -1)
        self.assertFalse(self.selection.selected)


if __name__ == '__main__':
    unittest.main()
