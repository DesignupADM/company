"""Tests for central provider resolution."""
import unittest

from Intelligence.provider_resolution import build_provider_resolution


class ProviderResolutionTests(unittest.TestCase):
    def _results(self):
        return {
            "tech_stack": {
                "detected_technologies": ["piwik-pro", "comm100", "font-awesome"],
            },
            "igaming_stack": {
                "findings": [
                    {
                        "provider": "Optimove",
                        "component": "engagement_sdk",
                        "category": "crm_engagement",
                        "state": "asset_delivered",
                        "scope": "home",
                        "capture_id": "network_example.com",
                        "signals": [{"rule": "optimove_sdk"}],
                    }
                ],
                "json_catalogue": {
                    "records": 2,
                    "suppliers": ["NetEnt", "Unknown Supplier"],
                },
            },
            "contextual_evidence": {
                "provider_listings": [{
                    "provider_label": "Playtech",
                    "registry_provider": "Playtech",
                    "provider": "Playtech",
                    "in_registry": True,
                    "listing_type": "marketing_studio_list",
                    "page_url": "https://example.com/studios",
                    "scope": "casino",
                    "market_scope": "global",
                    "observed_at": "2026-12-24T00:00:00+00:00",
                }, {
                    "provider_label": "Providers",
                    "registry_provider": None,
                    "listing_type": "studio_directory_link",
                    "page_url": "https://example.com/providers",
                }],
                "game_cards": [{
                    "title": "Zombolics",
                    "provider_code": "",
                    "registry_provider": "Onlyplay",
                    "match_basis": "title_rule",
                    "page_url": "https://example.com/casino",
                    "scope": "casino",
                    "market_scope": "global",
                    "observed_at": "2026-12-24T00:00:00+00:00",
                    "catalogue_resolution": {"status": "matched", "basis": "exact_title_alias", "canonical_game_id": "game_zombolics"},
                }],
                "provider_filters": [{
                    "label": "Betsoft",
                    "registry_provider": "Betsoft",
                    "reported_count": 12,
                    "filter_path": "/casino",
                    "page_url": "https://example.com/casino",
                }],
            },
            "exa_research": {
                "directions": {
                    "company_profile": {
                        "status": "completed",
                        "content": {
                            "summary": "Example works with Optimove as its CRM partner.",
                            "recent_developments": ["Announced partnership with ONLYPLAY for game aggregation."],
                        },
                        "claims": [{
                            "field": "summary",
                            "citations": [{"url": "https://news.example/partnership"}],
                        }],
                    }
                }
            },
        }

    def test_merges_canonical_providers_and_separates_relationship_stages(self):
        result = build_provider_resolution("example.com", self._results())
        providers = result["providers"]
        self.assertIn("Piwik PRO", providers)
        self.assertIn("Comm100", providers)
        self.assertIn("Font Awesome", providers)
        self.assertIn("Optimove", providers)
        self.assertIn("Playtech", providers)
        self.assertIn("Onlyplay", providers)
        self.assertIn("Betsoft", providers)
        self.assertIn("NetEnt", providers)
        self.assertNotIn("Providers", providers)
        self.assertIn("Unknown Supplier", providers)
        self.assertFalse(providers["Unknown Supplier"]["in_registry"])
        self.assertEqual(providers["Unknown Supplier"]["kind"], "unresolved_provider")

        optimove = providers["Optimove"]
        self.assertEqual(optimove["relationship_stages"]["technical_delivery"], "observed")
        self.assertEqual(optimove["relationship_stages"]["external_claim"], "observed")
        self.assertEqual(optimove["relationship_stages"]["commercial_contract"], "unverified")
        self.assertEqual(optimove["deployment_status"], "technically_observed")
        self.assertIn("exa_research", optimove["sources"])
        self.assertEqual(
            optimove["integration_confidence"],
            "high",
        )

        onlyplay = providers["Onlyplay"]
        self.assertEqual(onlyplay["relationship_stages"]["catalogue_observation"], "observed")
        self.assertEqual(onlyplay["relationship_stages"]["named_game_attribution"], "observed")
        self.assertEqual(onlyplay["relationship_stages"]["technical_delivery"], "not_observed")
        self.assertEqual(onlyplay["deployment_status"], "catalogue_observed")

        playtech = providers["Playtech"]
        self.assertEqual(playtech["relationship_stages"]["operator_disclosure"], "observed")
        self.assertEqual(playtech["deployment_status"], "operator_disclosed")
        self.assertNotEqual(playtech["integration_confidence"], "high")

        self.assertEqual(result["summary"]["commercial_contract_verified"], 0)
        self.assertTrue(result["review_required"])
        self.assertTrue(any("commercial" in item for item in result["limitations"]))

    def test_unresolved_provider_labels_are_bounded_and_reviewable(self):
        result = build_provider_resolution("example.com", self._results())
        unresolved = [
            row for row in result["providers"].values() if row["kind"] == "unresolved_provider"
        ]
        self.assertTrue(any(row["name"] == "Unknown Supplier" for row in unresolved))
        self.assertEqual(result["summary"]["unresolved_provider_labels"], len(unresolved))
        self.assertTrue(all(row["review_required"] for row in unresolved))

    def test_operator_listed_studios_and_blocked_sports_widget_lead(self):
        results = {
            "igaming_stack": {
                "findings": [{
                    "provider": "Sportradar",
                    "component": "sports_widget",
                    "category": "platform_pam_sportsbook",
                    "state": "request_blocked",
                    "signals": [{"rule": "sr", "observations": ["http_403"]}],
                }]
            },
            "contextual_evidence": {
                "provider_listings": [
                    {
                        "provider_label": "Playson",
                        "registry_provider": "Playson",
                        "listing_type": "provider_path_card",
                        "page_url": "https://example.com/slots",
                        "scope": "casino",
                        "market_scope": "en",
                        "evidence_state": "operator_disclosure",
                    },
                    {
                        "provider_label": "Hacksaw",
                        "registry_provider": "Hacksaw Gaming",
                        "listing_type": "provider_path_card",
                        "page_url": "https://example.com/slots",
                        "scope": "casino",
                        "market_scope": "en",
                        "evidence_state": "operator_disclosure",
                    },
                ],
                "game_cards": [],
                "provider_filters": [],
            },
        }
        result = build_provider_resolution("example.com", results)
        playson = result["providers"]["Playson"]
        self.assertEqual(playson["kind"], "game_supplier")
        self.assertEqual(playson["deployment_status"], "operator_disclosed")
        self.assertEqual(
            playson["operator_listing_status"],
            "listed_by_operator_not_technically_confirmed",
        )
        self.assertEqual(
            playson["relationship_stages"]["technical_delivery"], "not_observed"
        )
        self.assertIn("Hacksaw Gaming", result["providers"])
        sportradar = result["providers"]["Sportradar"]
        self.assertEqual(sportradar["deployment_status"], "request_blocked")
        self.assertTrue(sportradar["blocked_request_observed"])
        self.assertEqual(
            sportradar["relationship_stages"]["technical_delivery"],
            "attempted_blocked",
        )
        self.assertEqual(
            sportradar["relationship_stages"]["commercial_contract"], "unverified"
        )


if __name__ == "__main__":
    unittest.main()
