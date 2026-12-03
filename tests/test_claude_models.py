from copy import deepcopy
import unittest

from cliproxy_config.claude_models import (
    MODEL_ID_FIELD, accepts_model_id, catalog_mapping, metadata_error, model_entry, resolve_model,
)


PREFIX = "claude-fable-5-dd-"


class ClaudeModelTests(unittest.TestCase):
    def test_native_routes_and_family_aliases_follow_client_name_check(self):
        for name in ("claude-sonnet-4-6", "provider/claude-opus-4-6", "anthropic/custom-route",
                     "sonnet", "opus-4.6", "haiku", "fable-5", "mythos", "CLAUDE-CUSTOM"):
            with self.subTest(name=name):
                self.assertTrue(accepts_model_id(name))
                self.assertEqual(resolve_model({"slug": name}), name)
        self.assertEqual(model_entry({"slug": "claude-sonnet", "context_window": 1000000}),
                         {"name": "claude-sonnet", "supports1m": True, "prefer1m": True})

    def test_one_entry_prefers_1m_only_when_supported_without_changing_routes(self):
        native = 'gemini-fixture'
        route = PREFIX + native[::-1]
        for context in (0, 200000, 999999, 1000000, 1048576, True, '1000000', None):
            row = {'slug': native, MODEL_ID_FIELD: route, 'context_window': context}
            original = deepcopy(row)
            entry = model_entry(row)
            supported = type(context) is int and context >= 1000000
            with self.subTest(context=context):
                self.assertEqual(entry['name'], route)
                self.assertEqual(entry['labelOverride'], native)
                self.assertEqual(entry['supports1m'], supported)
                if supported:
                    self.assertTrue(entry['prefer1m'])
                else:
                    self.assertNotIn('prefer1m', entry)
                self.assertNotIn('[1m]', entry['name'])
                self.assertEqual(row, original)

    def test_other_provider_names_are_rejected_even_with_claude_prefix(self):
        for token in ("gpt", "gemini", "grok", "qwen", "deepseek", "openai", "codex", "glm",
                      "kimi", "mistral", "llama", "doubao", "nova-", "phi4", "ds-", "dpsk"):
            with self.subTest(token=token):
                name = "claude-" + token + "-test"
                self.assertFalse(accepts_model_id(name))
                self.assertEqual(resolve_model({"slug": name}), "")
        for value in (None, 1, True, [], {}, "", "model", "claude with-space", "claude\nmodel",
                      "claude\x7fmodel", "claude\ud800", "claude-" + "x" * 1024):
            with self.subTest(value=repr(value)):
                self.assertFalse(accepts_model_id(value))

    def test_discovered_unicode_alias_matches_by_id_without_changing_inputs(self):
        names = ["gpt-6", "厂商/视觉🧭", "claude-sonnet"]
        rows = [{"id": "claude-sonnet", "display_name": "different display label"},
                {"id": PREFIX + names[1][::-1]}, {"id": "claude-unrelated"},
                {"id": PREFIX + names[0][::-1]}]
        before = deepcopy((names, rows))
        self.assertEqual(catalog_mapping(names, rows), {
            "claude-sonnet": "claude-sonnet", "厂商/视觉🧭": PREFIX + "🧭觉视/商厂",
            "gpt-6": PREFIX + "6-tpg"})
        self.assertEqual((names, rows), before)

    def test_unmatched_names_and_unverified_prefixes_are_not_guessed(self):
        self.assertEqual(catalog_mapping(["gpt-6", "gemini-pro"], [
            {"id": "claude-opus-4-5-dd-6-tpg"}, {"id": "claude-random-alias"},
            {"id": "gpt-6"}, {"id": PREFIX + "different"[::-1]}]), {})
        self.assertEqual(catalog_mapping(["claude-sonnet"], []), {})
        self.assertEqual(catalog_mapping(["claude-sonnet"], [
            {"id": PREFIX + "claude-sonnet"[::-1]}]), {})

    def test_duplicate_and_ambiguous_routes_fail_without_echoing_server_data(self):
        native = "anthropic/claude-sonnet"
        cases = [([native], [{"id": native}, {"id": PREFIX + native[::-1]}]),
                 (["gpt-6"], [{"id": PREFIX + "6-tpg"}, {"id": PREFIX + "6-tpg"}]),
                 (["gpt-6", PREFIX + "6-tpg"], [{"id": PREFIX + "6-tpg"}])]
        for names, rows in cases:
            with self.subTest(names=names):
                with self.assertRaisesRegex(ValueError, "重复或冲突"):
                    catalog_mapping(names, rows)
        for rows in ([{"id": "secret-value\n"}], [None], [{"id": []}], {}, [{"id": "x"}] * 2049):
            with self.subTest(rows_type=type(rows).__name__):
                with self.assertRaises(ValueError) as error:
                    catalog_mapping(["gpt-6"], rows)
                self.assertNotIn("secret-value", str(error.exception))
        for names in ("gpt-6", None, ["gpt-6", "gpt-6"], [None], [[]]):
            with self.subTest(names_type=type(names).__name__):
                with self.assertRaises(ValueError):
                    catalog_mapping(names, [])

    def test_valid_route_metadata_is_shared_by_resolver_and_display_entry(self):
        row = {"slug": "gpt-6", MODEL_ID_FIELD: PREFIX + "6-tpg", "context_window": 1048576}
        before = deepcopy(row)
        self.assertEqual(metadata_error(row), "")
        self.assertEqual(resolve_model(row), PREFIX + "6-tpg")
        self.assertEqual(model_entry(row), {"name": PREFIX + "6-tpg", "supports1m": True,
                                           "prefer1m": True, "labelOverride": "gpt-6"})
        self.assertEqual(row, before)
        self.assertEqual(metadata_error({"slug": "claude-sonnet", MODEL_ID_FIELD: "claude-sonnet"}), "")
        self.assertNotIn("labelOverride", model_entry({"slug": "claude-sonnet", MODEL_ID_FIELD: "claude-sonnet"}))

    def test_route_metadata_cannot_redirect_to_another_real_model(self):
        for route in (PREFIX + "gemini-pro"[::-1], "claude-sonnet", "claude-random-alias",
                      "claude-opus-4-5-dd-6-tpg", None, False, 123, [], {}, "gpt-6", "",
                      PREFIX + "6-tpg\n", "claude-" + "x" * 1024):
            with self.subTest(route=repr(route)):
                row = {"slug": "gpt-6", MODEL_ID_FIELD: route}
                self.assertTrue(metadata_error(row))
                self.assertEqual(resolve_model(row), "")
                with self.assertRaises(ValueError):
                    model_entry(row)
        self.assertEqual(resolve_model(None), "")
        self.assertTrue(metadata_error({MODEL_ID_FIELD: "claude-sonnet"}))


if __name__ == "__main__":
    unittest.main()
