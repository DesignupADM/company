"""Integration tests for the orchestration / resolution layer."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.ai_summary import build_ai_context
from Intelligence.run_pipeline import run_pipeline


class PipelineArchitectureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "data" / "betus.com.pa" / "raw"
        self.analysis = Path(tmp.name) / "data" / "betus.com.pa" / "analysis"
        self.raw.mkdir(parents=True)
        (self.raw / "network_betus.com.pa.html").write_text(
            "<html><head><title>BetUS</title></head><body>"
            "<h1>Casino</h1>"
            '<a href="/online-casino/launch/?provider=BS&amp;game=877">'
            '<img src="https://cdn.example/game-images/Ultimate-Golden-Dragon.webp" '
            'alt="Ultimate Golden Dragon"></a>'
            '<a href="/online-casino/live-dealer/">Live Dealer</a>'
            '<a href="/sportsbook/">Sportsbook</a>'
            '<script src="/miscellaneous/Comm100SharedJs"></script>'
            "</body></html>",
            encoding="utf-8",
        )
        (self.raw / "exa_betus.com.pa.json").write_text(json.dumps({
            "schema": "exa_research_raw/1",
            "provider": "exa",
            "domain": "betus.com.pa",
            "company_name": "BetUS",
            "search_type": "deep",
            "collected_at": "2026-12-24T00:00:00+00:00",
            "status": "completed",
            "reason": None,
            "errors": [],
            "total_cost_dollars": 0.01,
            "queries": [{
                "direction": "licenses",
                "label": "Licenses",
                "status": "completed",
                "reason": None,
                "results": [{"title": "Regulator", "url": "https://regulator.example/lic"}],
                "output": {
                    "content": {
                        "summary": "Licensed by the Malta Gaming Authority.",
                        "licenses": [{
                            "authority": "Malta Gaming Authority",
                            "jurisdiction": "Malta",
                            "license_type": "B2C",
                            "license_number": "MGA/B2C/1/2024",
                            "status": "Active",
                            "details": "Held by Example Ltd",
                        }],
                    },
                    "grounding": [{
                        "field": "summary",
                        "confidence": "high",
                        "citations": [{"title": "Regulator", "url": "https://regulator.example/lic"}],
                    }],
                },
            }],
        }), encoding="utf-8")

    def test_pipeline_runs_resolution_layers_and_persists_artifacts(self):
        report = run_pipeline(
            company_name="BetUS",
            domain="betus.com.pa",
            raw_dir=self.raw,
            analysis_dir=self.analysis,
            analyzers=[
                "tech_stack",
                "igaming_stack",
                "contextual_evidence",
                "regulatory",
                "network_summary",
                "exa_research",
            ],
            run_scrapy_first=False,
            collect_infra=False,
            run_ai_analysis=False,
            collect_exa=False,
            collect_regulatory_data=False,
        )
        for filename in (
            "evidence_normalized.json",
            "scope_discovery.json",
            "catalogue_resolution.json",
            "provider_resolution.json",
            "enrichment_plan.json",
            "regulatory_plan.json",
            "entity_resolution.json",
            "coverage.json",
            "final_report.json",
        ):
            self.assertTrue((self.analysis / filename).is_file(), filename)

        normalized = json.loads((self.analysis / "evidence_normalized.json").read_text(encoding="utf-8"))
        self.assertEqual(normalized["schema"], "evidence_normalized/1")
        self.assertTrue(normalized["records"])
        self.assertNotIn('"records"' , json.dumps(report["normalized_evidence"]))

        catalogue = report["catalogue_resolution"]
        self.assertEqual(catalogue["cards_processed"], 1)
        self.assertEqual(catalogue["matched"], 1)
        self.assertEqual(catalogue["providers"], ["Betsoft"])
        self.assertEqual(catalogue["operator_code_mappings_applied"], 1)

        provider_names = report["provider_resolution"]["providers"]
        self.assertIn("Betsoft", provider_names)
        self.assertIn("Comm100", provider_names)
        self.assertEqual(
            provider_names["Betsoft"]["relationship_stages"]["commercial_contract"],
            "unverified",
        )
        self.assertEqual(provider_names["Betsoft"]["deployment_status"], "catalogue_observed")

        plan = report["enrichment_plan"]
        self.assertIn("policy", plan)
        # Malta claim routes only to MGA; unrelated registers stay explicitly unqueried.
        regulatory_plan = report["regulatory_plan"]
        self.assertEqual(regulatory_plan["selected_source_ids"], ["mga"])
        selected = {row["source_id"]: row["status"] for row in regulatory_plan["inquiries"]}
        self.assertEqual(selected["mga"], "selected")
        self.assertEqual(selected["ukgc"], "jurisdiction_not_queried")

        scope = report["scope_discovery"]
        self.assertIn("pass_a", scope)
        self.assertIn("pass_b", scope)
        self.assertIn("intelligence_gaps", scope)

        context = build_ai_context(report, company_name="BetUS")
        self.assertEqual(context["catalogue_resolution"]["matched"], 1)
        self.assertTrue(any(
            row.get("name") == "Betsoft"
            for row in context["provider_resolution"]["providers"]
        ))
        self.assertIn("research_requests", context["enrichment_plan"])
        self.assertEqual(context["regulatory_plan"]["selected_source_ids"], ["mga"])
        serialized = json.dumps(context)
        self.assertNotIn("captures", context)
        self.assertNotIn("RAW_HTML", serialized)


if __name__ == "__main__":
    unittest.main()
