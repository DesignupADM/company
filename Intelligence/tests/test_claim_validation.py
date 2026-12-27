import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Intelligence.ai_summary import run_ai_summary
from Intelligence.claim_validation import validate_claims
from Intelligence.readiness import assess_readiness


class ClaimValidationTests(unittest.TestCase):
    def setUp(self):
        self.report = {
            "domain": "example.com",
            "coverage": {"status": "complete", "collection_success": True,
                         "substantive_pages_completed": 3, "substantive_page_coverage": 1,
                         "complete_scopes": ["terms"], "restricted_captures": 0},
            "entity_resolution": {
                "primary_entity": {"name": "Example Limited", "website_operator": True,
                                   "entity_match_confidence": "high"},
                "regulatory_matches": [{
                    "holder_name": "Example Limited", "license_number": "000001-R-123456-002",
                    "status": "Active", "verification_status": "official_register_match",
                    "source_url": "https://register.example/1",
                }],
                "enforcement_actions": [{"date": "2025-01-01"}],
            },
            "contextual_evidence": {"totals": {"game_cards": 12}},
            "provider_resolution": {"providers": {
                "Studio": {"roles": ["game_content"],
                           "relationship_stages": {"technical_delivery": "observed"}},
                "Odds Co": {"roles": ["sportsbook"], "aliases": ["OddsCo"],
                            "relationship_stages": {"technical_delivery": "not_observed"}},
                "Bet Co": {"roles": ["sportsbook"],
                           "relationship_stages": {"technical_delivery": "observed"}},
            }},
        }

    def codes(self, text):
        return [row["code"] for row in validate_claims(text, self.report)["findings"]]

    def test_supported_and_qualified(self):
        self.assertEqual(self.codes(
            "The website operator is Example Limited. Example Limited: 000001-R-123456-002 active.\n"
            "Sportsbook powered by Bet Co. 12 game cards. No confirmed partnership.\n"
            "OddsCo is a passive reference. Commercial contracts are unverified."
        ), [])

    def test_negative_commercial_statements(self):
        self.assertEqual(self.codes(
            "There is no evidence of a confirmed partnership. OddsCo is not a confirmed partner."
        ), [])

    def test_permit_and_operator(self):
        self.assertEqual(self.codes("The website operator is Parent Ltd."), ["operator_mismatch"])
        self.assertEqual(self.codes("Parent Ltd (website operator)"), ["operator_mismatch"])
        self.assertEqual(self.codes("Parent Ltd: 000001-R-123456-002"), ["permit_holder_needs_review"])
        self.assertEqual(self.codes("Example Limited 000001-R-123456-001"), ["unsupported_ukgc_permit"])
        self.assertEqual(self.codes("Example Limited 000001-R-123456-002 expired"), ["permit_status_mismatch"])

    def test_supplier(self):
        self.assertEqual(self.codes("Sportsbook provider: Missing Ltd"), ["unknown_supplier"])
        self.assertEqual(self.codes("OddsCo powers the sportsbook."), ["supplier_delivery_unconfirmed"])
        self.assertEqual(self.codes("Sportsbook supplied by Studio."), ["supplier_role_mismatch"])

    def test_contradictions(self):
        self.report["coverage"]["status"] = "partial"
        self.assertEqual(self.codes("Full coverage. No enforcement actions. 32 game cards. 3 restricted captures."),
                         ["coverage_overstated", "enforcement_denied", "count_mismatch", "count_mismatch"])

    def test_no_validation_blocks_release(self):
        self.assertTrue(assess_readiness(self.report)["ready"])
        self.report["ai_analysis"] = {"status": "completed"}
        self.assertEqual(assess_readiness(self.report)["status"], "requires_review")

    @patch("Intelligence.ai_summary._call_deepseek", return_value={
        "content": "COMPANY SNAPSHOT\nExample signed an exclusive contract with FictionalVendor."
    })
    def test_flagged_generation_retains_draft_and_blocks_release(self, _provider):
        self.report["readiness"] = assess_readiness(self.report)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            meta = run_ai_summary(self.report, path, company_name="Example", api_key="fixture")
            saved = json.loads((path / "ai_analysis.json").read_text())
            self.assertEqual(saved, meta)
            check = meta["claim_validation"]
            self.assertEqual(check["findings"][0]["line"], 2)
            self.assertEqual(check["findings"][0]["code"], "unsupported_commercial_relationship")
            self.assertNotIn("FictionalVendor", json.dumps(check))
            self.report["ai_analysis"] = meta
            self.assertEqual(assess_readiness(self.report)["status"], "requires_review")
            self.assertIn("AI narrative requires review", (path / "company_intelligence.txt").read_text())
