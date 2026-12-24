"""Tests for reusable game/provider catalogue resolution."""
import unittest

from Intelligence.catalogue_resolution import (
    load_registries,
    resolve_contextual_result,
    resolve_game_card,
    resolve_provider_code,
)


class CatalogueResolutionTests(unittest.TestCase):
    def setUp(self):
        self.regs = load_registries()

    def test_operator_scoped_provider_code_only_applies_to_mapped_operator(self):
        card = {
            "title": "Ultimate Golden Dragon",
            "provider_code": "BS",
            "game_id": "877",
            "artwork_file": "Golde-Dragon.png",
            "artwork_slug": "Golde-Dragon",
            "match_basis": "artwork_provider_hint",
            "registry_provider": "Dragon Gaming",
        }
        mapped = resolve_game_card(card, "betus.com.pa", self.regs)
        self.assertEqual(mapped["status"], "matched")
        self.assertEqual(mapped["provider"], "Betsoft")
        self.assertEqual(mapped["basis"], "operator_provider_code")
        other = resolve_game_card(card, "example.com", self.regs)
        self.assertNotEqual(other["provider"], "Betsoft")
        provider, scoped = resolve_provider_code("BS", "betus.com.pa", self.regs)
        self.assertEqual(provider, "Betsoft")
        self.assertTrue(scoped)
        provider, scoped = resolve_provider_code("BS", "other.example", self.regs)
        self.assertIsNone(provider)
        self.assertFalse(scoped)

    def test_exact_title_alias_and_artwork_alias(self):
        title = resolve_game_card({"title": "Wilderness Wolves"}, "any.example", self.regs)
        self.assertEqual(title["provider"], "Dragon Gaming")
        self.assertEqual(title["basis"], "exact_title_alias")
        self.assertTrue(title["canonical_game_id"].startswith("game_"))
        artwork = resolve_game_card({
            "title": "Unknown local label",
            "artwork_file": "Gonzos-Quest-Megaways.png",
            "artwork_slug": "Gonzos-Quest-Megaways",
        }, "any.example", self.regs)
        self.assertEqual(artwork["provider"], "Red Tiger")
        self.assertEqual(artwork["basis"], "artwork_alias")

    def test_conflicting_operator_code_and_title_is_ambiguous(self):
        resolution = resolve_game_card({
            "title": "Wilderness Wolves",
            "provider_code": "BS",
        }, "betus.com.pa", self.regs)
        self.assertEqual(resolution["status"], "ambiguous")
        self.assertIsNone(resolution["provider"])
        self.assertEqual(resolution["conflict"]["type"], "provider_code_title_conflict")

    def test_fuzzy_title_match_is_unique_or_ambiguous(self):
        fuzzy = resolve_game_card({"title": "Gates of Olympuss"}, "example.com", self.regs)
        self.assertEqual(fuzzy["status"], "matched")
        self.assertEqual(fuzzy["provider"], "Pragmatic Play")
        self.assertEqual(fuzzy["basis"], "fuzzy_title_candidate")
        unresolved = resolve_game_card({"title": "Totally Unknown Slot"}, "example.com", self.regs)
        self.assertEqual(unresolved["status"], "unresolved")
        self.assertIsNone(unresolved["provider"])

    def test_contextual_result_resolution_is_idempotent_and_summarised(self):
        contextual = {
            "game_cards": [{
                "title": "Zombolics",
                "provider_code": "",
                "match_basis": "title_rule",
                "registry_provider": "Onlyplay",
                "catalogue_resolution": {
                    "status": "matched",
                    "basis": "exact_title_alias",
                    "provider": "Onlyplay",
                    "canonical_game_id": "game_zombolics",
                },
            }],
            "provider_filters": [{"label": "Unknown Studio", "registry_provider": None}],
            "provider_listings": [],
        }
        result = resolve_contextual_result(contextual, "example.com", self.regs)
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["unresolved"], 0)
        self.assertEqual(result["resolution_basis_counts"], {"exact_title_alias": 1})
        self.assertEqual(contextual["game_cards"][0]["registry_provider"], "Onlyplay")


if __name__ == "__main__":
    unittest.main()
