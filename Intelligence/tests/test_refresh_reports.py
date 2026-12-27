import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Intelligence.analyzers.contextual_evidence import extract_json_ld_entities
from Intelligence.entity_resolution import build_entity_resolution
from Intelligence.refresh_reports import refresh
from Intelligence.readiness import assess_readiness


class RefreshTests(unittest.TestCase):
    def test_self_published_casino_name_is_only_a_candidate(self):
        html = """<script type="application/ld+json">
            {"@type":"Casino","name":"Example","legalName":"Example Holdings Limited",
             "url":"https://www.example.com/"}</script>"""
        rows, *_ = extract_json_ld_entities(html, page_url="https://example.com/", page_file="home.html")
        def resolve(items):
            return build_entity_resolution("Example", "example.com", {
                "contextual_evidence": {"structured_entities": items}
            })
        result = resolve(rows)
        primary = result["primary_entity"]
        self.assertEqual(primary["name"], "Example Holdings Limited")
        self.assertTrue(primary["review_required"])
        self.assertFalse(primary["website_operator"])
        self.assertEqual(primary["operator_match_basis"], "operator_disclosure")
        for changed in ({"domain_mismatch": True}, {"declared_domain": "another.example"},
                        {"name": "Other Brand"}):
            self.assertEqual(resolve([{**rows[0], **changed}])["primary_entity"]["name"], "Example")
        conflict = resolve(rows + [dict(rows[0], legal_name="Other Holdings Limited")])
        self.assertIn("conflicting_structured_legal_names", conflict["warnings"])

    def test_failed_readiness_is_not_an_analyzer_failure(self):
        self.assertEqual(assess_readiness({"readiness": {"status": "failed"}})["failed_stages"], [])

    @patch("Intelligence.refresh_reports.run_pipeline")
    def test_offline_non_overwriting_batch(self, pipeline):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "example.com"
            (data / "raw").mkdir(parents=True)
            (data / "raw/home.html").write_text("fixture")
            (data / "analysis").mkdir()
            original = data / "analysis/final_report.json"
            original.write_text("{}")
            def generate(*args, **kwargs):
                report = {"domain": "example.com", "coverage": {"substantive_pages_completed": 0,
                          "substantive_pages_total": 1, "substantive_page_coverage": 0},
                          "readiness": assess_readiness({})}
                folder = kwargs["analysis_dir"]
                folder.mkdir(parents=True)
                (folder / "final_report.json").write_text(json.dumps(report))
                return report
            pipeline.side_effect = generate
            dataset = {"cases": [{"domain": "example.com", "company_name": "Example"},
                                 {"domain": "missing.example", "company_name": "Missing"}]}
            output = root / "batch"
            manifest = refresh(dataset, root, output)
            self.assertEqual(manifest["errors"], {"missing.example": "missing_raw_captures"})
            self.assertEqual(original.read_text(), "{}")
            self.assertIn("example.com", (output / "comparison.md").read_text())
            for key in ("run_scrapy_first", "collect_infra", "run_ai_analysis", "collect_exa",
                        "collect_regulatory_data", "collect_supplier_research"):
                self.assertIs(pipeline.call_args.kwargs[key], False)
            with self.assertRaises(FileExistsError):
                refresh(dataset, root, output)
