"""Offline regression tests for the benchmark CLI and entity replay."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from Intelligence.benchmark import check_baseline, main


class RegressionTests(unittest.TestCase):
    def test_baseline_requires_comparable_results(self):
        baseline = {"mode": "entity_replay", "minimum": {"accuracy": 0.9},
                    "maximum": {"contamination": 0}}
        result = {"mode": "entity_replay", "metrics": {"accuracy": 0.9, "contamination": 0},
                  "missing_reports": []}
        self.assertEqual(check_baseline(result, baseline), [])
        result["metrics"] = {"contamination": 0.1}
        result["missing_reports"] = ["missing.example"]
        self.assertEqual(len(check_baseline(result, baseline)), 3)
        result["mode"] = "saved_reports"
        with self.assertRaises(ValueError):
            check_baseline(result, baseline)

    def test_replay_cli_detects_holder_regression_without_private_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = []
            for index, name in enumerate(("North Limited", "South Limited"), 1):
                domain = f"site{index}.example"
                number = f"LIC-{index}"
                cases.append({"domain": domain, "company_name": "Example",
                              "expected_primary_entity": name,
                              "expected_permit_holders": {number: name}})
                report = {"domain": domain, "regulatory": {"records": [{
                    "holder_name": name, "domains": [domain], "license_number": number,
                    "jurisdiction": "Malta",
                    "source_url": f"https://register.example/{index}",
                    "verification_status": "official_register_match", "status": "Active",
                }]}}
                path = root / domain / "analysis" / "final_report.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps(report))
            dataset = root / "cases.json"
            dataset.write_text(json.dumps({"cases": cases, "targets": {"permit_holder_accuracy_min": 1}}))
            baseline = root / "baseline.json"
            baseline.write_text(json.dumps({"mode": "entity_replay", "minimum": {
                "permit_holder_accuracy": 1, "primary_entity_accuracy": 1}}))
            output = root / "result.json"
            args = ["--dataset", str(dataset), "--reports-root", str(root), "--output",
                    str(output), "--replay-entities", "--baseline", str(baseline)]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(args), 0)
                self.assertEqual(json.loads(output.read_text())["metrics"]["permit_holder_matches"], 2)
                self.assertNotIn("entity_resolution", json.loads(path.read_text()))
                report["regulatory"]["records"][0]["license_number"] = "LIC-20"
                path.write_text(json.dumps(report))
                self.assertEqual(main(args), 1)
                result = json.loads(output.read_text())
                self.assertEqual(result["metrics"]["permit_holder_matches"], 1)
                self.assertIn("permit_holder_accuracy", result["regressions"][0])
