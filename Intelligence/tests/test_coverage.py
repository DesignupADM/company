"""Tests for substantive collection coverage reporting."""
import tempfile
import unittest
from pathlib import Path

from Intelligence.coverage import build_coverage


class CoverageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "data" / "example.com" / "raw"
        self.raw.mkdir(parents=True)

    def test_robots_and_restricted_captures_are_distinguished(self):
        results = {
            "igaming_stack": {
                "captures": [
                    {"capture_id": "example.com__robots.txt_1", "scope": "other",
                     "outcome": "no_match_in_capture", "reason": None, "warnings": [],
                     "coverage": {"restricted": False, "html_processed": True}},
                    {"capture_id": "network_example.com", "scope": "home",
                     "outcome": "review_observations", "reason": None, "warnings": [],
                     "coverage": {"restricted": False, "html_processed": True}},
                    {"capture_id": "network_challenge.com", "scope": "home",
                     "outcome": "incomplete", "reason": "access_restricted",
                     "warnings": ["restricted_capture_skipped"],
                     "coverage": {"restricted": True, "html_processed": False}},
                    {"capture_id": "example.com_promotions_1", "scope": "promotions",
                     "outcome": "no_match_in_capture", "reason": None,
                     "warnings": ["large_inline_omitted"],
                     "coverage": {"restricted": False, "html_processed": True}},
                ]
            }
        }
        coverage = build_coverage("example.com", self.raw, results)
        self.assertEqual(coverage["status"], "partial")
        self.assertEqual(coverage["substantive_pages_total"], 3)
        self.assertEqual(coverage["substantive_pages_completed"], 2)
        self.assertEqual(coverage["restricted_captures"], 1)
        self.assertEqual(coverage["partial_captures"], 1)
        self.assertEqual(coverage["robots_files_ignored"], 1)
        self.assertEqual(coverage["substantive_page_coverage"], 0.6667)
        self.assertTrue(coverage["collection_success"])

    def test_terms_findings_cover_terms_scope_without_capture(self):
        results = {
            "igaming_stack": {
                "captures": [
                    {"capture_id": "network_casumo.com", "scope": "home",
                     "outcome": "review_observations", "reason": None, "warnings": [],
                     "coverage": {"restricted": False, "html_processed": True}},
                    {"capture_id": "casumo.com__fi_bonus-terms_1", "scope": "promotions",
                     "outcome": "review_observations", "reason": None, "warnings": [],
                     "coverage": {"restricted": False, "html_processed": True}},
                ]
            },
            "contextual_evidence": {
                "terms_findings": {
                    "pages_checked": 2,
                    "company_ids": ["C77858"],
                    "checks": {
                        "has_company_id": True,
                        "has_legal_entity_mention": True,
                        "has_permit_reference": False,
                    },
                }
            },
            "scope_discovery": {"pass_a": {}, "pass_b": {}, "intelligence_gaps": []},
            "page_discovery": {"priorities": []},
        }
        coverage = build_coverage("casumo.com", self.raw, results)
        self.assertNotIn("terms", coverage["missing_scopes"])
        self.assertIn("terms", coverage["complete_scopes"])
        self.assertTrue(any("Terms/legal findings" in note for note in coverage["notes"]))

    def test_home_page_only_is_not_full_site_coverage(self):
        results = {
            "igaming_stack": {
                "captures": [{
                    "capture_id": "network_example.com",
                    "scope": "home",
                    "outcome": "review_observations",
                    "reason": None,
                    "warnings": [],
                    "coverage": {"restricted": False, "html_processed": True},
                }]
            },
            "scope_discovery": {
                "pass_a": {"captured_scopes": ["home"], "discovered_link_scopes": []},
                "intelligence_gaps": [
                    {"gap": "catalogue_missing", "scope": "casino"},
                    {"gap": "sportsbook_unidentified", "scope": "sports"},
                ],
                "pass_b": {"targets": [], "unresolved_gaps": []},
            },
        }
        coverage = build_coverage("example.com", self.raw, results)
        self.assertEqual(coverage["status"], "partial")
        self.assertEqual(coverage["capture_page_coverage"], 1.0)
        self.assertLess(coverage["substantive_page_coverage"], 1.0)
        self.assertTrue(coverage["limited_scope"])
        self.assertEqual(coverage["complete_scopes"], ["home"])
        self.assertEqual(
            coverage["expected_scopes"], ["casino", "home", "sports", "terms"]
        )
        self.assertEqual(coverage["missing_scopes"], ["casino", "sports", "terms"])
        self.assertEqual(coverage["substantive_page_coverage"], 0.25)
        self.assertTrue(any("Expected operator scopes not yet captured" in note for note in coverage["notes"]))

    def test_priority_payment_login_route_remains_a_coverage_gap(self):
        results = {
            "igaming_stack": {
                "captures": [{
                    "capture_id": "network_example.com",
                    "scope": "home",
                    "outcome": "review_observations",
                    "reason": None,
                    "warnings": [],
                    "coverage": {"restricted": False, "html_processed": True},
                }]
            },
            "page_discovery": {
                "priorities": [{
                    "priority": 5,
                    "category": "payments_deposits_withdrawals",
                    "label": "Payments, deposits and withdrawals",
                    "scope": "payments",
                    "status": "login_required_or_private",
                    "requires_login": True,
                }]
            },
        }
        coverage = build_coverage("example.com", self.raw, results)
        self.assertIn("payments", coverage["expected_scopes"])
        self.assertIn("payments", coverage["missing_scopes"])
        self.assertTrue(any(
            "Priority page 'Payments, deposits and withdrawals' is login required or private"
            in note for note in coverage["notes"]
        ))

    def test_partial_scope_capture_is_labelled_partly_captured_and_names_page(self):
        results = {
            "igaming_stack": {
                "captures": [
                    {
                        "capture_id": "network_example.com",
                        "scope": "home",
                        "outcome": "review_observations",
                        "reason": None,
                        "warnings": [],
                        "coverage": {"restricted": False, "html_processed": True},
                    },
                    {
                        "capture_id": "example.com__payment-methods_abc123",
                        "scope": "payments",
                        "outcome": "incomplete",
                        "reason": "invalid_capture",
                        "warnings": ["capture_parse_error"],
                        "coverage": {"restricted": False, "html_processed": False},
                    },
                ]
            },
            "page_discovery": {
                "priorities": [{
                    "priority": 5,
                    "category": "payments_deposits_withdrawals",
                    "label": "Payments, deposits and withdrawals",
                    "scope": "payments",
                    "status": "found",
                    "selected_targets": [{"url": "https://example.com/payment-methods"}],
                }]
            },
        }
        coverage = build_coverage("example.com", self.raw, results)
        self.assertEqual(coverage["status"], "partial")
        self.assertIn("payments", coverage["captured_scopes"])
        self.assertIn("payments", coverage["partially_captured_scopes"])
        self.assertNotIn("payments", coverage["missing_scopes"])
        self.assertTrue(coverage["limited_scope"])
        self.assertEqual(
            coverage["partial_scope_pages"]["payments"][0]["page_url"],
            "https://example.com/payment-methods",
        )
        self.assertTrue(any(
            "Partly captured scopes: payments" in note for note in coverage["notes"]
        ))
        self.assertTrue(any(
            "Scope 'payments' is partly captured; missing/incomplete page: "
            "https://example.com/payment-methods (invalid_capture, capture_parse_error)"
            in note for note in coverage["notes"]
        ))

    def test_robots_only_is_not_substantive_coverage(self):
        results = {
            "igaming_stack": {
                "captures": [{
                    "capture_id": "example.com__robots.txt_1",
                    "scope": "other",
                    "outcome": "no_match_in_capture",
                    "reason": None,
                    "warnings": [],
                    "coverage": {"restricted": False, "html_processed": True},
                }]
            }
        }
        coverage = build_coverage("example.com", self.raw, results)
        self.assertEqual(coverage["status"], "no_substantive_pages")
        self.assertEqual(coverage["substantive_pages_total"], 0)
        self.assertEqual(coverage["robots_files_ignored"], 1)
        self.assertFalse(coverage["collection_success"])


if __name__ == "__main__":
    unittest.main()
