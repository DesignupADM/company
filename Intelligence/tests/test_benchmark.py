"""Tests for the labelled operator benchmark harness."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.benchmark import evaluate_dataset, load_reports


class BenchmarkTests(unittest.TestCase):
    def _report(self, domain, provider, entity_name, license_number, forbidden_in_entities=False):
        entities = [{
            "entity_id": f"{domain}:{entity_name}",
            "name": entity_name,
            "is_primary": True,
            "evidence_count": 1,
        }]
        if forbidden_in_entities:
            entities.append({
                "entity_id": f"{domain}:wrong",
                "name": "Thrill Pte Ltd",
                "is_primary": False,
                "evidence_count": 1,
            })
        return {
            "domain": domain,
            "igaming_stack": {
                "findings": [{"provider": provider, "component": "sdk", "state": "asset_delivered"}],
                "provider_summary": {provider: {}},
            },
            "contextual_evidence": {"provider_summary": {}},
            "entity_resolution": {
                "primary_entity": {"name": entity_name, "entity_id": f"{domain}:{entity_name}"},
                "entities": entities,
                "licenses": [{
                    "license_number": license_number,
                    "source_url": "https://regulator.example/lic",
                }],
                "funding": {
                    "funding_rounds": [{"round": "Seed", "details": "Relevant round"}],
                    "excluded_funding_rounds": [{"round": "Unrelated Thrill Group round"}],
                    "excluded_count": 1,
                },
                "relationships": [],
                "people": [],
                "evidence_ledger": [
                    {
                        "claim_type": "uses_provider",
                        "claim_value": {"provider": provider},
                        "entity_id": f"{domain}:{entity_name}",
                    },
                    {
                        "claim_type": "legal_entity",
                        "claim_value": entity_name,
                        "entity_id": f"{domain}:{entity_name}",
                    },
                    {
                        "claim_type": "holds_license",
                        "claim_value": license_number,
                        "entity_id": f"{domain}:{entity_name}",
                    },
                ],
            },
            "coverage": {
                "status": "complete",
                "substantive_pages_completed": 2,
                "substantive_pages_total": 2,
                "substantive_page_coverage": 1.0,
                "robots_files_ignored": 1,
                "partial_captures": 0,
                "restricted_captures": 0,
            },
        }

    def test_evaluate_dataset_scores_precision_recall_and_contamination(self):
        dataset = {
            "name": "fixture",
            "targets": {
                "provider_precision_min": 0.95,
                "licence_and_entity_matching_precision_min": 0.98,
                "cross_entity_contamination_rate_max": 0.01,
                "evidence_reference_coverage_min": 1.0,
                "collection_success_rate_min": 0.9,
            },
            "cases": [{
                "domain": "example.com",
                "company_name": "Example",
                "expected_providers": ["Optimove"],
                "expected_primary_entity": "Example Ltd",
                "expected_legal_entities": ["Example Ltd"],
                "expected_licenses": ["LIC/2024/001"],
                "forbidden_entities": ["Thrill Pte Ltd"],
            }],
        }
        reports = {
            "example.com": self._report("example.com", "Optimove", "Example Ltd", "LIC/2024/001")
        }
        result = evaluate_dataset(dataset, reports)
        metrics = result["metrics"]
        self.assertEqual(metrics["provider_precision"], 1.0)
        self.assertEqual(metrics["provider_recall"], 1.0)
        self.assertEqual(metrics["entity_precision"], 1.0)
        self.assertEqual(metrics["license_precision"], 1.0)
        self.assertEqual(metrics["cross_entity_contamination_rate"], 0.0)
        self.assertEqual(metrics["evidence_reference_coverage"], 1.0)
        self.assertEqual(metrics["collection_success_rate"], 1.0)
        self.assertTrue(result["all_automated_targets_passed"])

    def test_contamination_detected_when_forbidden_entity_is_included(self):
        dataset = {
            "name": "fixture",
            "cases": [{
                "domain": "example.com",
                "expected_providers": ["Optimove"],
                "forbidden_entities": ["Thrill Pte Ltd"],
            }],
        }
        reports = {
            "example.com": self._report(
                "example.com", "Optimove", "Example Ltd", "LIC/1",
                forbidden_in_entities=True,
            )
        }
        result = evaluate_dataset(dataset, reports)
        self.assertEqual(result["metrics"]["cross_entity_contamination_rate"], 1.0)
        self.assertEqual(result["cases"][0]["cross_entity_contamination"]["matches"], ["Thrill Pte Ltd"])

    def test_load_reports_reads_domain_final_reports(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        target = root / "example.com" / "analysis" / "final_report.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps({"domain": "example.com", "marker": 1}), encoding="utf-8")
        reports = load_reports(root)
        self.assertIn("example.com", reports)
        self.assertEqual(reports["example.com"]["marker"], 1)


if __name__ == "__main__":
    unittest.main()
