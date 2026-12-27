"""Tests for the adaptive Exa research planner and selective runner."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from Intelligence.exa_planner import build_exa_research_plan
from Intelligence.runners.exa_runner import collect_exa_research
from Intelligence.run_pipeline import run_pipeline


def _complete_evidence():
    return {
        "metadata": {"generated_at": "2026-12-26T00:00:00+00:00"},
        "entity_resolution": {
            "primary_entity": {"name": "Example Ltd", "entity_id": "example.com:example-ltd"},
            "entities": [{"name": "Example Ltd", "entity_id": "example.com:example-ltd"}],
            "people": [{"name": "Jane Doe", "role": "CEO"}],
            "funding": {"funding_rounds": [{"round": "Seed", "amount": "$1M"}]},
            "licenses": [{
                "holder_name": "Example Ltd",
                "authority": "Malta Gaming Authority",
                "jurisdiction": "Malta",
                "license_number": "MGA/1",
                "verification_status": "unverified",
            }],
            "warnings": [],
        },
        "regulatory": {"records": [{"source_id": "mga", "holder_name": "Example Ltd"}]},
        "provider_resolution": {
            "providers": {
                "Kambi": {
                    "kind": "game_supplier",
                    "roles": ["sportsbook"],
                    "components": ["sportsbook"],
                },
                "Optimove": {
                    "kind": "technology_provider",
                    "roles": ["crm"],
                    "components": ["crm"],
                },
                "Example PAM": {
                    "kind": "technology_provider",
                    "roles": ["pam"],
                    "components": ["player_account_management"],
                },
                "Bonus Engine": {
                    "kind": "technology_provider",
                    "roles": ["gamification"],
                    "components": ["gamification"],
                },
                "Aggregator": {
                    "kind": "game_supplier",
                    "roles": ["game_aggregation"],
                    "components": ["game_aggregator"],
                },
            }
        },
        "coverage": {"status": "complete"},
        "exa_research": {
            "status": "completed",
            "directions": {
                "management": {"status": "completed"},
                "funding": {"status": "completed"},
                "licenses": {"status": "completed"},
                "company_profile": {"status": "completed"},
                "technology_and_supplier_relationships": {"status": "completed"},
            },
        },
    }


class ExaPlannerTests(unittest.TestCase):
    def test_blank_company_selects_four_baseline_directions_deterministically(self):
        now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        plan = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence={},
            now=now,
        )
        plan2 = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence={},
            now=now,
        )
        self.assertEqual(plan, plan2)
        self.assertEqual(plan["schema"], "exa_research_plan/1")
        self.assertEqual(
            plan["selected_direction_names"],
            ["management", "funding", "licenses", "company_profile"],
        )
        self.assertEqual(plan["counts"]["paid_requests"], 4)
        self.assertNotIn(
            "technology_and_supplier_relationships",
            plan["selected_direction_names"],
        )
        self.assertTrue(all(row["tier"].startswith("L") for row in plan["selected_directions"]))
        self.assertTrue(
            any(
                row["direction"] == "technology_and_supplier_relationships"
                and row["reason"] == "no_deterministic_supplier_gap"
                for row in plan["skipped_directions"]
            )
        )
        self.assertTrue(plan["skipped_directions"])

    def test_complete_fresh_evidence_returns_zero_paid_requests(self):
        now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        raw = {
            "collected_at": "2026-12-26T00:00:00+00:00",
            "queries": [
                {"direction": "management", "status": "completed"},
                {"direction": "funding", "status": "completed"},
                {"direction": "licenses", "status": "completed"},
                {"direction": "company_profile", "status": "completed"},
                {"direction": "technology_and_supplier_relationships", "status": "completed"},
            ],
        }
        plan = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence=_complete_evidence(),
            existing_exa_raw=raw,
            now=now,
        )
        self.assertEqual(plan["selected_direction_names"], [])
        self.assertEqual(plan["counts"]["paid_requests"], 0)
        self.assertEqual(plan["estimated_cost_dollars"], 0)
        reasons = {row["direction"]: row["reason"] for row in plan["skipped_directions"]}
        self.assertEqual(reasons["management"], "fresh_evidence")
        self.assertEqual(reasons["licenses"], "fresh_evidence")
        self.assertEqual(reasons["technology_and_supplier_relationships"], "fresh_evidence")
        self.assertTrue(all(row["tier"] == "L0" for row in plan["skipped_directions"]))

    def test_missing_or_conflicting_license_selects_licenses(self):
        evidence = _complete_evidence()
        evidence["entity_resolution"]["licenses"] = []
        evidence["regulatory"]["records"] = []
        evidence["entity_resolution"]["regulatory_matches"] = []
        plan = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence=evidence,
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        licenses = next(row for row in plan["selected_directions"] if row["direction"] == "licenses")
        self.assertEqual(licenses["reason"], "missing_license_evidence")
        self.assertEqual(licenses["tier"], "L2")

        conflicting = _complete_evidence()
        conflicting["entity_resolution"]["warnings"] = [
            "Conflicting licence holder evidence between two sources"
        ]
        plan = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence=conflicting,
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        licenses = next(row for row in plan["selected_directions"] if row["direction"] == "licenses")
        self.assertEqual(licenses["reason"], "conflicting_evidence")
        self.assertEqual(licenses["tier"], "L3")

    def test_missing_supplier_capabilities_selects_supplier_direction(self):
        evidence = _complete_evidence()
        evidence["provider_resolution"]["providers"] = {
            "Some CDN": {"kind": "technology_provider", "roles": ["cdn"], "components": ["cdn"]}
        }
        plan = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence=evidence,
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        supplier = next(
            row
            for row in plan["selected_directions"]
            if row["direction"] == "technology_and_supplier_relationships"
        )
        self.assertEqual(supplier["reason"], "missing_critical_supplier_categories")
        self.assertIn("pam", plan["evidence_summary"]["provider_baseline"]["missing_capabilities"])

    def test_budget_cap_prioritizes_high_value_directions_and_records_skip_reason(self):
        plan = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence={},
            budget={"max_requests": 2},
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        self.assertEqual(len(plan["selected_direction_names"]), 2)
        self.assertEqual(plan["budget"]["planned_requests"], 2)
        budget_skipped = [row for row in plan["skipped_directions"] if row["reason"] == "budget_cap"]
        self.assertEqual(len(budget_skipped), 2)
        self.assertTrue(all(row["would_reason"].startswith("missing_") for row in budget_skipped))

        cost_capped = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence={},
            budget={"max_requests": 6, "max_cost_dollars": 0.02},
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        self.assertEqual(len(cost_capped["selected_direction_names"]), 1)
        self.assertLessEqual(cost_capped["estimated_cost_dollars"], 0.02)

        low_value = build_exa_research_plan(
            "Example Co", "example.com", evidence={}, commercial_priority="low",
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        high_value = build_exa_research_plan(
            "Example Co", "example.com", evidence={}, commercial_priority="high",
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        self.assertEqual(high_value["commercial_priority"], "high")
        self.assertGreater(
            high_value["selected_directions"][0]["score"],
            low_value["selected_directions"][0]["score"],
        )

    def test_legacy_mode_still_runs_all_four_baseline_directions(self):
        plan = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence=_complete_evidence(),
            mode="legacy_four_directions",
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        self.assertEqual(
            plan["selected_direction_names"],
            ["management", "funding", "licenses", "company_profile"],
        )
        self.assertTrue(all(row["reason"] == "legacy_mode" for row in plan["selected_directions"]))


class SelectiveExaRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.raw.mkdir(parents=True)

    def _mock_response(self, payload):
        response = Mock(status_code=200)
        response.json.return_value = {
            "requestId": "req-1",
            "results": [],
            "output": {
                "content": {"summary": "ok"},
                "grounding": [{
                    "field": "summary",
                    "confidence": "high",
                    "citations": [{"title": "Source", "url": "https://example.com"}],
                }],
            },
            "costDollars": {"total": 0.01},
            "searchTime": 100,
        }
        return response

    @patch("requests.post")
    def test_plan_subset_merges_existing_directions_and_skips_unselected(self, mock_post):
        existing = {
            "schema": "exa_research_raw/1",
            "provider": "exa",
            "domain": "example.com",
            "company_name": "Example Co",
            "search_type": "deep",
            "collected_at": "2026-12-20T00:00:00+00:00",
            "status": "completed",
            "queries": [
                {
                    "direction": "management",
                    "label": "Management",
                    "status": "completed",
                    "output": {"content": {"summary": "old management"}, "grounding": []},
                }
            ],
        }
        (self.raw / "exa_example.com.json").write_text(json.dumps(existing), encoding="utf-8")
        mock_post.side_effect = lambda url, headers=None, json=None, timeout=None: self._mock_response(json)

        evidence = _complete_evidence()
        evidence["entity_resolution"]["licenses"] = []
        evidence["regulatory"]["records"] = []
        evidence["entity_resolution"]["regulatory_matches"] = []
        plan = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence=evidence,
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        self.assertEqual(plan["selected_direction_names"], ["licenses"])
        result = collect_exa_research(
            "example.com",
            self.raw,
            company_name="Example Co",
            api_key="test-key",
            plan=plan,
        )
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(result["directions_requested"], 1)
        self.assertTrue(result["plan_applied"])
        saved = json.loads((self.raw / "exa_example.com.json").read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(query["direction"] for query in saved["queries"]),
            ["licenses", "management"],
        )
        self.assertIn("research_plan", saved)

    @patch("requests.post")
    def test_empty_plan_skips_without_network_and_preserves_existing_raw(self, mock_post):
        existing = {
            "schema": "exa_research_raw/1",
            "provider": "exa",
            "domain": "example.com",
            "company_name": "Example Co",
            "status": "completed",
            "collected_at": "2026-12-26T00:00:00+00:00",
            "queries": [{"direction": "management", "status": "completed"}],
        }
        path = self.raw / "exa_example.com.json"
        path.write_text(json.dumps(existing), encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        plan = build_exa_research_plan(
            "Example Co",
            "example.com",
            evidence=_complete_evidence(),
            existing_exa_raw=existing,
            now=datetime(2026, 12, 27, tzinfo=timezone.utc),
        )
        self.assertEqual(plan["selected_direction_names"], [])
        result = collect_exa_research(
            "example.com",
            self.raw,
            company_name="Example Co",
            api_key="test-key",
            plan=plan,
        )
        mock_post.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "planner_no_paid_research")
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    @patch("requests.post")
    def test_pipeline_uses_adaptive_plan_and_no_network_when_evidence_fresh(self, mock_post):
        analysis = Path(self.raw).parent / "analysis"
        analysis.mkdir(parents=True)
        now_iso = datetime.now(timezone.utc).isoformat()
        evidence = _complete_evidence()
        evidence["domain"] = "example.com"
        evidence["company_name"] = "Example Co"
        evidence["metadata"]["generated_at"] = now_iso
        evidence["exa_research"]["collected_at"] = now_iso
        (analysis / "final_report.json").write_text(json.dumps(evidence), encoding="utf-8")
        raw_exa = {
            "schema": "exa_research_raw/1",
            "provider": "exa",
            "domain": "example.com",
            "company_name": "Example Co",
            "status": "completed",
            "collected_at": now_iso,
            "queries": [
                {
                    "direction": direction,
                    "label": direction,
                    "status": "completed",
                    "output": {"content": {"summary": direction}, "grounding": []},
                }
                for direction in (
                    "management",
                    "funding",
                    "licenses",
                    "company_profile",
                    "technology_and_supplier_relationships",
                )
            ],
        }
        (self.raw / "exa_example.com.json").write_text(json.dumps(raw_exa), encoding="utf-8")
        with patch.dict(os.environ, {"EXA_API_KEY": "test-key"}, clear=False):
            report = run_pipeline(
                company_name="Example Co",
                domain="example.com",
                raw_dir=self.raw,
                analysis_dir=analysis,
                analyzers=["exa_research"],
                run_scrapy_first=False,
                collect_infra=False,
                run_ai_analysis=False,
                collect_exa=True,
            )
        mock_post.assert_not_called()
        self.assertTrue((self.raw / "research_plan_exa_example.com.json").is_file())
        self.assertEqual(report["exa_research"]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
