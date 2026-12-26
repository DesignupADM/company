"""Tests for the selective enrichment planner and lookup cache."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.enrichment_planner import build_enrichment_plan


class EnrichmentPlannerTests(unittest.TestCase):
    def test_plans_targeted_actions_and_uses_cache(self):
        results = {
            "contextual_evidence": {
                "game_cards": [
                    {
                        "title": "Unknown Slot A",
                        "game_id": "101",
                        "provider_code": "XY",
                        "artwork_file": "unknown-slot-a.png",
                        "catalogue_resolution": {"status": "unresolved", "candidates": []},
                    },
                    {
                        "title": "Cached Slot",
                        "game_id": "102",
                        "catalogue_resolution": {"status": "unresolved", "candidates": []},
                    },
                    {
                        "title": "Ambiguous Slot",
                        "game_id": "103",
                        "catalogue_resolution": {
                            "status": "ambiguous",
                            "candidates": [{"title": "Maybe A", "provider": "P1", "score": 0.84}],
                        },
                    },
                ]
            },
            "exa_research": {"directions": {"management": {"status": "completed"}}},
        }
        provider_resolution = {
            "providers": {
                "Betsoft": {
                    "in_registry": True,
                    "kind": "game_supplier",
                    "roles": ["game_content"],
                    "relationship_stages": {"technical_delivery": "not_observed"},
                    "integration_confidence": "medium",
                    "first_party_observation": True,
                },
                "Mystery Studio": {
                    "in_registry": False,
                    "kind": "unresolved_provider",
                    "roles": [],
                    "relationship_stages": {},
                },
            }
        }
        entity_resolution = {
            "licenses": [{
                "holder_name": "Example Ltd",
                "authority": "Malta Gaming Authority",
                "jurisdiction": "Malta",
                "license_number": "MGA/B2C/1/2024",
                "source_type": "third_party_research",
                "verification_status": "unverified",
            }],
            "warnings": [],
            "excluded_research_claims": [],
        }
        cache = {"games": {"Cached Slot": {"provider": "Cached Studio", "source": "reviewed"}}, "providers": {}}
        plan = build_enrichment_plan(
            "example.com",
            results,
            provider_resolution=provider_resolution,
            catalogue_resolution={"matched": 0},
            entity_resolution=entity_resolution,
            coverage={"status": "restricted", "restricted_captures": 2, "substantive_page_coverage": 0.0},
            cache=cache,
        )
        kinds = {row["kind"] for row in plan["actions"]}
        self.assertIn("reuse_cached_game_mapping", kinds)
        self.assertIn("review_ambiguous_game_candidate", kinds)
        self.assertIn("research_unresolved_games", kinds)
        self.assertIn("research_unknown_provider", kinds)
        self.assertIn("targeted_public_supplier_research", kinds)
        self.assertIn("regulatory_lookup", kinds)
        self.assertEqual(plan["summary"]["cache_hits"], 1)
        self.assertTrue(any(row["selective"] for row in plan["research_requests"]))
        research = next(row for row in plan["actions"] if row["kind"] == "research_unresolved_games")
        self.assertEqual(research["priority"], "medium")
        self.assertTrue(research["requires_approval"])
        self.assertEqual(research["target_count"], 1)
        self.assertEqual(research["targets"][0]["title"], "Unknown Slot A")
        self.assertTrue(plan["policy"]["deterministic_first"])
        self.assertTrue(plan["policy"]["fifth_exa_direction_selective"])
        self.assertTrue(any(row["status"] if "status" in row else True for row in plan["preserved_unresolved"]))
        regulator = next(row for row in plan["actions"] if row["kind"] == "regulatory_lookup")
        self.assertEqual(regulator["targets"], ["mga"])
        json.dumps(plan)

    def test_already_queried_regulatory_sources_are_not_proposed_again(self):
        results = {
            "regulatory": {
                "source_results": [
                    {"source_id": "mga", "status": "no_match"},
                    {"source_id": "georgia_revenue_service", "status": "completed"},
                ]
            },
            "exa_research": {"directions": {}},
            "contextual_evidence": {"game_cards": []},
        }
        entity_resolution = {
            "licenses": [
                {
                    "holder_name": "Example Ltd",
                    "authority": "Malta Gaming Authority",
                    "jurisdiction": "Malta",
                    "license_number": "MGA/1",
                    "source_type": "third_party_research",
                    "verification_status": "unverified",
                },
                {
                    "holder_name": "Example Ltd",
                    "authority": "Revenue Service of Georgia",
                    "jurisdiction": "Georgia",
                    "license_number": "19-10/003",
                    "source_type": "third_party_research",
                    "verification_status": "unverified",
                },
            ],
            "warnings": [],
        }
        plan = build_enrichment_plan(
            "example.com",
            results,
            provider_resolution={"providers": {}},
            catalogue_resolution={},
            entity_resolution=entity_resolution,
            coverage={"status": "complete"},
            cache={"games": {}, "providers": {}},
        )
        regulatory_actions = [
            row for row in plan["actions"] if row["kind"] == "regulatory_lookup"
        ]
        self.assertEqual(regulatory_actions, [])
        self.assertEqual(
            plan["summary"]["already_queried_regulatory_sources"],
            ["georgia_revenue_service", "mga"],
        )
        skipped = [
            row for row in plan["preserved_unresolved"]
            if row.get("reason") == "source_already_queried_this_run"
        ]
        self.assertEqual(
            {row["source_id"] for row in skipped}, {"mga", "georgia_revenue_service"}
        )

    def test_matched_deterministic_providers_skip_paid_research(self):
        results = {"exa_research": {"directions": {}}, "contextual_evidence": {"game_cards": []}}
        provider_resolution = {
            "providers": {
                "Google": {
                    "in_registry": True,
                    "kind": "technology_provider",
                    "roles": ["tag_container"],
                    "relationship_stages": {"technical_delivery": "observed"},
                    "integration_confidence": "high",
                    "first_party_observation": True,
                }
            }
        }
        plan = build_enrichment_plan(
            "example.com",
            results,
            provider_resolution=provider_resolution,
            catalogue_resolution={"matched": 3},
            entity_resolution={"licenses": [], "warnings": []},
            coverage={"status": "complete", "substantive_page_coverage": 1.0},
            cache={"games": {}, "providers": {}},
        )
        self.assertEqual(plan["policy"]["deterministic_providers_no_paid_research"], 1)
        self.assertEqual(plan["policy"]["matched_games_no_paid_research"], 3)
        self.assertFalse(plan["summary"]["supplier_relationship_research_requested"])
        self.assertEqual(plan["summary"]["paid_actions"], 0)

    def test_cache_file_round_trip(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache_path = Path(tmp.name) / "cache.json"
        cache_path.write_text(json.dumps({
            "schema": "enrichment_cache/1",
            "games": {"Cached Slot": {"provider": "Cached Studio"}},
            "providers": {},
        }), encoding="utf-8")
        plan = build_enrichment_plan(
            "example.com",
            {"contextual_evidence": {"game_cards": [{"title": "Cached Slot"}]}},
            provider_resolution={"providers": {}},
            catalogue_resolution={},
            entity_resolution={"licenses": [], "warnings": []},
            coverage={"status": "complete"},
            cache_path=cache_path,
        )
        self.assertEqual(plan["cache"]["games_entries"], 1)
        self.assertEqual(plan["summary"]["cache_hits"], 1)


if __name__ == "__main__":
    unittest.main()
