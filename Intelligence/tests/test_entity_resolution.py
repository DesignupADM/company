"""Tests for company entity resolution and contamination filtering."""
import unittest

from Intelligence.entity_resolution import build_entity_resolution, extract_legal_entities


class EntityResolutionTests(unittest.TestCase):
    def _exa(self):
        return {
            "directions": {
                "company_profile": {
                    "content": {
                        "legal_name": "Example Operator Limited (operator of example.com); related Example Holdings B.V.",
                        "ownership": "Example Operator Limited is 100% owned by Example Holdings B.V.",
                        "brands": ["Example Casino"],
                        "registration_number": "CRN 12345 (Example Operator Limited)",
                        "incorporation_jurisdiction": "Malta (principal entity Example Operator Limited)",
                        "summary": "Example Operator Limited operates example.com.",
                    },
                    "claims": [{
                        "field": "legal_name",
                        "citations": [{"url": "https://register.example/entity"}],
                    }],
                    "sources": [{"url": "https://register.example/entity"}],
                },
                "licenses": {
                    "content": {
                        "licenses": [
                            {
                                "authority": "Example Regulator",
                                "jurisdiction": "Malta",
                                "license_number": "LIC-001",
                                "license_type": "B2C",
                                "status": "Active",
                                "details": "Held by Example Operator Limited (reg. 12345).",
                            },
                            {
                                "authority": "Other Regulator",
                                "jurisdiction": "Spain",
                                "license_number": "LIC-002",
                                "license_type": "B2C",
                                "status": "Active",
                                "details": "Held by Suertia Interactiva, S.A. (partner licensee).",
                            },
                        ]
                    },
                    "claims": [{
                        "field": "licenses",
                        "citations": [{"url": "https://regulator.example/licenses"}],
                    }],
                    "sources": [{"url": "https://regulator.example/licenses"}],
                },
                "funding": {
                    "content": {
                        "funding_rounds": [
                            {
                                "round": "Seed",
                                "amount": "EUR 1M",
                                "date": "2024",
                                "details": "Real round for example.com",
                                "investors": ["Good Investor"],
                            },
                            {
                                "round": "Seed (different entity: Example Dating App, not example.com)",
                                "amount": "USD 5M",
                                "date": "2015",
                                "details": "Unrelated company.",
                                "investors": ["Unrelated Fund"],
                            },
                            {
                                "round": "No public funding rounds found for Example",
                                "amount": "Not disclosed / none reported",
                                "date": "2026",
                                "details": "No public round.",
                                "investors": [],
                            },
                        ],
                        "known_investors": ["Good Investor"],
                    },
                    "sources": [{"url": "https://funding.example/"}],
                },
                "management": {
                    "content": {
                        "people": [
                            {
                                "name": "Current Person",
                                "role": "Chief Executive Officer (since 2024)",
                                "details": "Previously worked elsewhere.",
                            },
                            {
                                "name": "Former Person",
                                "role": "Co-founder (2012-2020)",
                                "details": "Left the company.",
                            },
                            {
                                "name": "Transitioning Person",
                                "role": "Group CEO (Jan 2023 - 31 Dec 2026); transitioning to advisory role",
                                "details": "Will step down.",
                            },
                        ]
                    },
                    "sources": [{"url": "https://team.example/"}],
                },
            }
        }

    def test_resolves_entities_license_holders_and_funding_quarantine(self):
        results = {
            "exa_research": self._exa(),
            "igaming_stack": {
                "findings": [{
                    "capture_id": "network_example.com",
                    "scope": "home",
                    "provider": "Optimove",
                    "component": "engagement_sdk",
                    "state": "asset_delivered",
                }]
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
                    "market_scope": "en-gb",
                    "observed_at": "2026-12-24T00:00:00+00:00",
                    "matching_rule": "contextual_studio_listing",
                }]
            },
            "regulatory": {
                "records": [{
                    "source_id": "example_reg",
                    "source_name": "Example Regulator",
                    "jurisdiction": "Malta",
                    "holder_name": "Example Operator Limited",
                    "license_number": "LIC-001",
                    "status": "Active",
                    "domains": ["example.com"],
                    "source_url": "https://regulator.example/lic-001",
                    "verification_status": "official_register_match",
                }]
            },
        }
        result = build_entity_resolution("Example", "example.com", results)
        self.assertEqual(result["primary_entity"]["name"], "Example Operator Limited")
        entity_names = [row["name"] for row in result["entities"]]
        self.assertIn("Example Holdings B.V", entity_names)
        self.assertIn("Suertia Interactiva, S.A", entity_names)
        self.assertEqual(result["primary_entity"]["jurisdictions"], ["Malta"])

        # Holder with comma + legal suffix must not be misattributed to primary.
        by_number = {row["license_number"]: row for row in result["licenses"]}
        self.assertEqual(by_number["LIC-002"]["holder_name"], "Suertia Interactiva, S.A")
        self.assertEqual(by_number["LIC-001"]["verification_status"], "official_register_match")

        # Unrelated same-name funding is quarantined.
        self.assertEqual(len(result["funding"]["funding_rounds"]), 1)
        self.assertEqual(result["funding"]["funding_rounds"][0]["investors"], ["Good Investor"])
        self.assertEqual(result["funding"]["excluded_count"], 1)
        self.assertEqual(
            result["funding"]["excluded_funding_rounds"][0]["reason"],
            "unrelated_entity_marker:different entity",
        )
        self.assertTrue(result["funding"]["status_notes"])

        types = {row["type"] for row in result["relationships"]}
        self.assertTrue({"owns_company", "subsidiary_of", "holds_license", "uses_provider"} <= types)
        providers = {
            row["target"] for row in result["relationships"] if row["type"] == "uses_provider"
        }
        self.assertEqual(providers, {"Optimove", "Playtech"})

        people = {row["name"]: row for row in result["people"]}
        self.assertEqual(people["Current Person"]["status"], "current_claimed")
        self.assertTrue(people["Current Person"]["decision_maker_candidate"])
        self.assertEqual(people["Former Person"]["status"], "former")
        self.assertFalse(people["Former Person"]["decision_maker_candidate"])
        self.assertEqual(people["Transitioning Person"]["status"], "transitioning")
        self.assertTrue(result["warnings"])
        self.assertTrue(result["evidence_ledger"])

    def test_extract_legal_entities_ignores_regulators(self):
        entities = extract_legal_entities(
            "Held by Recro Limited; Malta Gaming Authority; Example B.V. (Curaçao)."
        )
        self.assertIn("Recro Limited", entities)
        self.assertIn("Example B.V", entities)
        self.assertFalse(any("Authority" in item for item in entities))


if __name__ == "__main__":
    unittest.main()
