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

    def test_distinct_official_permits_are_not_collapsed_by_holder(self):
        results = {
            "exa_research": {
                "directions": {
                    "company_profile": {"content": {"legal_name": "შპს ფულ ჰაუსი"}},
                    "licenses": {"content": {"licenses": [
                        {"authority": "Revenue Service Georgia", "jurisdiction": "Georgia", "license_number": "19-10/001", "license_type": "Online casino", "status": "Active", "details": "Held by შპს ფულ ჰაუსი"},
                        {"authority": "Revenue Service Georgia", "jurisdiction": "Georgia", "license_number": "19-11/001", "license_type": "Online slots", "status": "Active", "details": "Held by შპს ფულ ჰაუსი"},
                    ]}},
                }
            },
            "regulatory": {"records": [
                {"source_id": "georgia_revenue_service", "source_name": "Georgia Revenue Service", "jurisdiction": "Georgia", "holder_name": "შპს ფულ ჰაუსი", "license_number": "19-10/001", "license_type": "Online casino", "status": "listed", "source_url": "https://www.rs.ge/GamblingBusiness", "verification_status": "official_register_match"},
                {"source_id": "georgia_revenue_service", "source_name": "Georgia Revenue Service", "jurisdiction": "Georgia", "holder_name": "შპს ფულ ჰაუსი", "license_number": "19-04/90", "license_type": "Land-based casino", "status": "listed", "source_url": "https://www.rs.ge/GamblingBusiness", "verification_status": "official_register_match"},
            ]},
        }
        result = build_entity_resolution("Crocobet", "crocobet.com", results)
        numbers = {row["license_number"] for row in result["licenses"]}
        self.assertIn("19-04/90", numbers)
        self.assertIn("19-10/001", numbers)
        self.assertIn("19-11/001", numbers)
        self.assertEqual(
            sum(1 for row in result["licenses"] if row["license_number"] == "19-10/001"), 1
        )
        self.assertEqual(
            sum(1 for row in result["licenses"] if row["license_number"] == "19-04/90"), 1
        )

    def test_structured_domain_mismatch_is_warned_and_ledgered(self):
        results = {
            "exa_research": {},
            "contextual_evidence": {
                "structured_entities": [{
                    "name": "Primebet",
                    "url": "https://primebet.io",
                    "page_url": "https://primebet.link/en/",
                    "expected_domain": "primebet.link",
                    "declared_domain": "primebet.io",
                    "domain_mismatch": True,
                    "domain_mismatch_field": "url",
                }],
                "structured_domain_mismatches": [{
                    "name": "Primebet",
                    "url": "https://primebet.io",
                    "page_url": "https://primebet.link/en/",
                    "expected_domain": "primebet.link",
                    "declared_domain": "primebet.io",
                    "domain_mismatch_field": "url",
                }],
            },
        }
        result = build_entity_resolution("Primebet", "primebet.link", results)
        self.assertIn("structured_data_domain_mismatch", result["warnings"])
        self.assertTrue(any(
            row.get("claim_type") == "structured_domain_mismatch"
            for row in result["evidence_ledger"]
        ))

    def test_extract_legal_entities_preserves_parenthesized_names(self):
        entities = extract_legal_entities(
            "Held by Grosvenor Casinos (GC) Limited; Rank Interactive (Gibraltar) Limited; "
            "Rank Nemo (Twenty-Five) Limited; Recro Limited."
        )
        self.assertIn("Grosvenor Casinos (GC) Limited", entities)
        self.assertIn("Rank Interactive (Gibraltar) Limited", entities)
        self.assertIn("Rank Nemo (Twenty-Five) Limited", entities)
        self.assertNotIn("GC) Limited", entities)
        self.assertNotIn("Gibraltar) Limited", entities)
        self.assertNotIn("Twenty-Five) Limited", entities)

    def test_domain_licence_holder_is_website_operator_and_settlement_attributed(self):
        results = {
            "exa_research": {
                "directions": {
                    "company_profile": {
                        "content": {
                            "legal_name": "Grosvenor Casinos Limited",
                            "registration_number": "00877080 (Companies House, UK)",
                            "incorporation_jurisdiction": "United Kingdom (England)",
                        }
                    },
                    "licenses": {
                        "content": {
                            "licenses": [
                                {
                                    "authority": "UK Gambling Commission",
                                    "jurisdiction": "United Kingdom (Great Britain)",
                                    "license_number": "057924-R-334666-007 (account 57924, Rank Interactive (Gibraltar) Limited)",
                                    "license_type": "Remote operating licence",
                                    "status": "Active",
                                    "details": "Covers grosvenorcasinos.com; company no. 120385.",
                                },
                                {
                                    "authority": "UK Gambling Commission",
                                    "jurisdiction": "United Kingdom (Great Britain)",
                                    "license_number": "000614-N-103221-019 (account 614, Grosvenor Casinos Limited)",
                                    "license_type": "Non-remote casino",
                                    "status": "Active",
                                    "details": "Company 00877080. Subject of UKGC public statement 7 Oct 2026: AML and social-responsibility breaches; £5,012,261 payment in lieu of penalty.",
                                },
                                {
                                    "authority": "UK Gambling Commission",
                                    "jurisdiction": "United Kingdom (Great Britain)",
                                    "license_number": "034161-N-315520-015 (account 34161, Grosvenor Casinos (GC) Limited)",
                                    "license_type": "Non-remote casino",
                                    "status": "Active",
                                    "details": "Named in the Oct 2026 UKGC settlement alongside Grosvenor Casinos Limited and Gaming Group Limited.",
                                },
                                {
                                    "authority": "UK Gambling Commission",
                                    "jurisdiction": "United Kingdom (Great Britain)",
                                    "license_number": "033465-N-314972-010 (account 33465, Gaming Group Limited)",
                                    "license_type": "Non-remote casino",
                                    "status": "Active",
                                    "details": "Named in the Oct 2026 UKGC settlement.",
                                },
                            ]
                        },
                        "claims": [{
                            "field": "licenses[1].details",
                            "citations": [{
                                "url": "https://www.gamblingcommission.gov.uk/public-register/public-statement/detail/grosvenor"
                            }],
                        }],
                    },
                }
            },
            "regulatory": {
                "records": [
                    {
                        "source_id": "ukgc",
                        "source_name": "Gambling Commission (UKGC)",
                        "jurisdiction": "United Kingdom (Great Britain)",
                        "holder_name": "Rank Interactive (Gibraltar) Limited",
                        "license_number": "057924-R-334666-007",
                        "license_type": "Remote",
                        "activities": ["Casino"],
                        "status": "Active",
                        "domains": ["grosvenorcasinos.com"],
                        "source_url": "https://gamblingcommission.gov.uk/public-register/business/detail/57924",
                        "verification_status": "official_register_match",
                        "metadata": {"account_number": "57924"},
                    },
                    {
                        "source_id": "ukgc",
                        "source_name": "Gambling Commission (UKGC)",
                        "jurisdiction": "United Kingdom (Great Britain)",
                        "holder_name": "Unrelated (Gibraltar) Limited",
                        "license_number": "064577-R-339254-003",
                        "license_type": "Remote",
                        "activities": ["Gambling Software"],
                        "status": "Active",
                        "domains": [],
                        "source_url": "https://gamblingcommission.gov.uk/public-register/business/detail/64577",
                        "verification_status": "official_register_match",
                        "metadata": {"account_number": "64577"},
                    },
                ]
            },
        }
        result = build_entity_resolution("Grosvenor Casinos", "grosvenorcasinos.com", results)
        primary = result["primary_entity"]
        self.assertEqual(primary["name"], "Rank Interactive (Gibraltar) Limited")
        self.assertEqual(primary["operator_match_basis"], "official_register_domain")
        self.assertIn("120385", " ".join(primary["registration_numbers"]))
        self.assertNotIn("00877080", " ".join(primary["registration_numbers"]))
        by_name = {row["name"]: row for row in result["entities"]}
        self.assertIn("00877080", " ".join(by_name["Grosvenor Casinos Limited"]["registration_numbers"]))

        action = result["enforcement_actions"][0]
        self.assertEqual(action["date"], "2026-10-07")
        self.assertEqual(action["amount"], "£5,012,261")
        self.assertIn("Grosvenor Casinos Limited", action["attributed_to"])
        self.assertIn("Grosvenor Casinos (GC) Limited", action["attributed_to"])
        self.assertIn("Gaming Group Limited", action["attributed_to"])
        self.assertNotIn("Rank Interactive (Gibraltar) Limited", action["attributed_to"])
        # Unrelated official holder must not be substring-matched to a bracketed fragment.
        unrelated = [
            row for row in result["licenses"]
            if row.get("holder_name") == "Unrelated (Gibraltar) Limited"
        ]
        self.assertTrue(unrelated)
        self.assertEqual(unrelated[0]["holder_entity_id"], "")
        self.assertIn("official_license_holder_unmatched", result["warnings"])

    def test_terms_findings_add_candidate_entities_and_jurisdictions(self):
        results = {
            "contextual_evidence": {
                "terms_findings": {
                    "pages_checked": 2,
                    "company_ids": ["C77858"],
                    "legal_entity_mentions": [],
                    "latin_legal_entity_mentions": [
                        "Fairness Statement United Kingdom Recro Limited",
                        "Gibraltar Gambling Commissioner. Jocularis Limited",
                        "Oikeudenmukaisuuslausuma Finland Jocularis Ltd",
                        "Recro Limited",
                    ],
                }
            }
        }
        result = build_entity_resolution("Casumo", "casumo.com", results)
        by_name = {row["name"]: row for row in result["entities"]}
        self.assertIn("Recro Limited", by_name)
        self.assertEqual(by_name["Recro Limited"]["jurisdictions"], ["United Kingdom"])
        self.assertEqual(by_name["Jocularis Limited"]["jurisdictions"], ["Gibraltar"])
        self.assertEqual(by_name["Jocularis Ltd"]["jurisdictions"], ["Finland"])
        self.assertEqual(result["terms_company_ids"], ["C77858"])
        self.assertIn(
            "contextual_evidence.terms_findings",
            by_name["Recro Limited"]["source_fields"],
        )

    def test_extract_legal_entities_ignores_regulators(self):
        entities = extract_legal_entities(
            "Held by Recro Limited; Malta Gaming Authority; Example B.V. (Curaçao)."
        )
        self.assertIn("Recro Limited", entities)
        self.assertIn("Example B.V", entities)
        self.assertFalse(any("Authority" in item for item in entities))


if __name__ == "__main__":
    unittest.main()
