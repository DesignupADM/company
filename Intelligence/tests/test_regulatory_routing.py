"""Tests for jurisdiction-aware regulatory routing and status reconciliation."""
import unittest

from Intelligence.regulatory.routing import (
    STATUS_VOCABULARY,
    build_regulatory_plan,
    reconcile_regulatory_claims,
    source_authenticity,
)


class RegulatoryRoutingTests(unittest.TestCase):
    def _results(self):
        return {
            "exa_research": {
                "directions": {
                    "licenses": {
                        "status": "completed",
                        "content": {
                            "licenses": [{
                                "authority": "Malta Gaming Authority",
                                "jurisdiction": "Malta",
                                "license_number": "MGA/B2C/217/2012",
                                "license_type": "B2C",
                                "status": "Active",
                            }, {
                                "authority": "Spelinspektionen",
                                "jurisdiction": "Sweden",
                                "license_number": "23Si773",
                                "license_type": "B2C",
                                "status": "Active",
                            }],
                        },
                    },
                    "company_profile": {
                        "status": "completed",
                        "content": {
                            "recent_developments": [
                                "Operator confirmed its market exit from Germany in 2024."
                            ],
                        },
                    },
                }
            },
            "entity_resolution": {
                "primary_entity": {"name": "Casumo Services Limited", "jurisdictions": ["Malta"]},
                "entities": [{
                    "name": "Casumo Services Limited",
                    "is_primary": True,
                    "jurisdictions": ["Malta"],
                }],
                "brands": ["Casumo"],
                "licenses": [],
            },
        }

    def test_plan_selects_only_claimed_jurisdiction_adapters(self):
        results = self._results()
        plan = build_regulatory_plan(
            "casumo.com",
            results,
            entity_resolution=results["entity_resolution"],
            company_name="Casumo",
        )
        self.assertEqual(
            plan["selected_source_ids"], ["mga", "spelinspektionen"]
        )
        inquiries = {row["source_id"]: row for row in plan["inquiries"]}
        self.assertEqual(inquiries["mga"]["status"], "selected")
        self.assertEqual(inquiries["spelinspektionen"]["status"], "selected")
        self.assertEqual(inquiries["ukgc"]["status"], "jurisdiction_not_queried")
        self.assertEqual(inquiries["curacao_cga"]["status"], "jurisdiction_not_queried")
        self.assertIn("Casumo Services Limited", plan["candidate_entities"])
        self.assertTrue(plan["claimed_licences"])
        self.assertIn("jurisdiction_not_queried", plan["status_vocabulary"])
        self.assertEqual(plan["status_vocabulary"], list(STATUS_VOCABULARY))

    def test_candidate_entities_include_registration_identifiers(self):
        results = {
            "exa_research": {"directions": {}},
            "entity_resolution": {
                "primary_entity": {
                    "name": "Full House LLC",
                    "jurisdictions": ["Georgia"],
                    "registration_numbers": [
                        "405143303 (Georgian identification/VAT number)"
                    ],
                },
                "entities": [{
                    "name": "Full House LLC",
                    "is_primary": True,
                    "jurisdictions": ["Georgia"],
                }],
                "brands": ["Crocobet"],
                "licenses": [],
            },
        }
        plan = build_regulatory_plan(
            "crocobet.com", results,
            entity_resolution=results["entity_resolution"],
            company_name="Crocobet",
        )
        self.assertIn(
            "405143303 (Georgian identification/VAT number)",
            plan["candidate_entities"],
        )
        self.assertIn("405143303", plan["candidate_entities"])
        self.assertIn("georgia_revenue_service", plan["selected_source_ids"])

    def test_plan_without_claims_marks_all_registers_not_queried(self):
        plan = build_regulatory_plan(
            "example.com",
            {"exa_research": {"directions": {}}, "entity_resolution": {}},
            entity_resolution={},
            company_name="Example",
        )
        self.assertEqual(plan["selected_source_ids"], [])
        self.assertTrue(all(row["status"] == "jurisdiction_not_queried" for row in plan["inquiries"]))

    def test_source_authenticity_verifies_official_domains(self):
        verified = source_authenticity("mga", "https://mgalicenseeregister.mga.org.mt/")
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["status"], "official_domain_verified")
        mismatch = source_authenticity("mga", "https://spoof.example/register")
        self.assertFalse(mismatch["verified"])
        self.assertEqual(mismatch["status"], "source_domain_mismatch")
        unknown = source_authenticity("custom", "https://regulator.example/")
        self.assertEqual(unknown["status"], "unknown_source_metadata")

    def test_reconcile_distinguishes_claim_match_missing_and_unavailable(self):
        results = self._results()
        plan = build_regulatory_plan(
            "casumo.com",
            results,
            entity_resolution=results["entity_resolution"],
            company_name="Casumo",
        )
        records = [{
            "source_id": "mga",
            "holder_name": "Casumo Services Limited",
            "license_number": "MGA/B2C/217/2012",
            "jurisdiction": "Malta",
            "status": "Active",
            "source_url": "https://mgalicenseeregister.mga.org.mt/",
            "verification_status": "official_register_match",
            "review_required": False,
        }]
        reconciliation = reconcile_regulatory_claims(
            plan,
            records=records,
            source_results=[{"source_id": "mga", "status": "completed", "source_url": "https://mgalicenseeregister.mga.org.mt/"}],
            results=results,
        )
        codes = {row["status"] for row in reconciliation["statuses"]}
        self.assertIn("licence_claimed", codes)
        self.assertIn("official_record_matched", codes)
        self.assertIn("jurisdiction_not_queried", codes)
        self.assertIn("market_exit_documented", codes)
        self.assertIn("status_counts", reconciliation)

        unavailable = reconcile_regulatory_claims(
            plan,
            records=[],
            source_results=[{
                "source_id": "mga",
                "status": "unavailable",
                "reason": "fetch_failed",
                "source_url": "https://mgalicenseeregister.mga.org.mt/",
            }],
        )
        unavailable_codes = {row["status"] for row in unavailable["statuses"]}
        self.assertIn("register_unavailable", unavailable_codes)

        # No match after querying a selected register for a claimed licence.
        no_match_plan = {
            "selected_source_ids": ["mga"],
            "claimed_licences": plan["claimed_licences"],
            "inquiries": [],
        }
        no_match = reconcile_regulatory_claims(
            no_match_plan,
            records=[],
            source_results=[{
                "source_id": "mga",
                "status": "no_match",
                "source_url": "https://mgalicenseeregister.mga.org.mt/",
            }],
        )
        self.assertIn(
            "official_record_not_found",
            {row["status"] for row in no_match["statuses"]},
        )

    def test_terms_findings_select_ukgc_and_mga_by_company_ids(self):
        results = {
            "contextual_evidence": {
                "terms_findings": {
                    "pages_checked": 2,
                    "company_ids": ["C77858"],
                    "latin_legal_entity_mentions": [
                        "Fairness Statement United Kingdom Recro Limited",
                        "Gibraltar Gambling Commissioner. Jocularis Limited",
                    ],
                }
            }
        }
        from Intelligence.entity_resolution import build_entity_resolution

        entity = build_entity_resolution("Casumo", "casumo.com", results)
        plan = build_regulatory_plan(
            "casumo.com",
            results,
            entity_resolution=entity,
            company_name="Casumo",
        )
        self.assertIn("ukgc", plan["selected_source_ids"])
        self.assertIn("mga", plan["selected_source_ids"])
        self.assertIn("Recro Limited", plan["candidate_entities"])
        self.assertIn("C77858", plan["candidate_entities"])
        mga = next(row for row in plan["inquiries"] if row["source_id"] == "mga")
        self.assertEqual(mga["status"], "selected")
        self.assertIn("terms_company_id:C77858", mga["reason"])

    def test_enforcement_keyword_requires_verified_official_source(self):
        plan = {"selected_source_ids": ["mga"], "claimed_licences": [], "inquiries": []}
        records = [{
            "source_id": "mga",
            "holder_name": "Example Ltd",
            "license_number": "MGA/1",
            "status": "Licence revoked",
            "source_url": "https://mgalicenseeregister.mga.org.mt/",
            "verification_status": "official_register_match",
        }]
        reconciled = reconcile_regulatory_claims(plan, records=records, source_results=[])
        self.assertIn(
            "enforcement_action_confirmed",
            {row["status"] for row in reconciled["statuses"]},
        )
        spoofed = reconcile_regulatory_claims(
            plan,
            records=[{**records[0], "source_url": "https://spoof.example/mga"}],
            source_results=[],
        )
        self.assertNotIn(
            "enforcement_action_confirmed",
            {row["status"] for row in spoofed["statuses"]},
        )


if __name__ == "__main__":
    unittest.main()
