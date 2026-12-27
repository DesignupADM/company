import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Intelligence.ai_summary import run_ai_summary
from Intelligence.readiness import assess_readiness
from Intelligence.report_builder import build_final_report


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.coverage = dict(collection_success=True, substantive_pages_completed=4,
                             status="complete", substantive_page_coverage=1,
                             complete_scopes=["home", "terms"])
        self.entity = dict(primary_entity=dict(name="Example", website_operator=True,
                                               entity_match_confidence="high"))
        self.results = dict(coverage=self.coverage, entity_resolution=self.entity)

    def check_status(self, expected):
        check = assess_readiness(self.results)
        self.assertEqual(check["status"], expected)
        self.assertEqual(check["ready"], expected == "complete")
        self.assertEqual(bool(check["reasons"]), expected != "complete")

    def test_complete(self):
        self.check_status("complete")

    def test_partial_despite_collection_success(self):
        self.coverage.update(status="partial", missing_scopes=["loyalty"],
                             restricted_captures=4, substantive_page_coverage=.8571)
        self.check_status("partial")
        self.assertIn("loyalty", str(assess_readiness(self.results)["reasons"]))

    def test_coverage_threshold(self):
        self.coverage["substantive_page_coverage"] = .9499
        self.check_status("partial")
        self.coverage["substantive_page_coverage"] = .95
        self.check_status("complete")

    def test_missing_legal_scope(self):
        self.coverage["complete_scopes"] = ["home"]
        self.check_status("partial")

    def test_no_pages(self):
        self.coverage.clear()
        self.check_status("failed")

    def test_identity(self):
        self.entity.clear()
        self.check_status("requires_review")

    def test_licence(self):
        self.entity["licenses"] = [{"verification_status": "unverified"}]
        self.check_status("requires_review")

    def test_ai_status(self):
        self.results["ai_analysis"] = {"status": "skipped"}
        self.check_status("partial")
        self.results["ai_analysis"]["status"] = "error"
        self.check_status("failed")

    def test_persisted_analyzer_error(self):
        self.results["tech_stack"] = {"error": ""}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "final_report.json"
            build_final_report("example.com", self.results, path, failed_stages={"scrapy"})
            check = json.loads(path.read_text())["readiness"]
            self.assertEqual(check["failed_stages"], ["scrapy", "tech_stack"])
            self.assertEqual(check["status"], "failed")

    @patch("Intelligence.ai_summary._call_deepseek", return_value={"content": "Test"})
    def test_text_notice(self, mock_call):
        self.results["ai_analysis"] = {"status": "pending"}
        self.coverage["missing_scopes"] = ["loyalty"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            report = build_final_report("example.com", self.results, path / "final_report.json")
            meta = run_ai_summary(report, path, company_name="Example", api_key="fixture")
            self.assertEqual(meta["status"], "completed")
            text = (path / "company_intelligence.txt").read_text()
            self.assertIn("Report readiness is partial", text)
            self.assertIn("Missing scopes include loyalty", text)
            self.assertNotIn("summary is unavailable", text)
