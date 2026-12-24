"""Tests for the sequential operator CSV batch runner."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from Intelligence.batch_runner import (
    load_operator_rows,
    main,
    normalize_domain,
    run_batch,
)


class BatchRunnerTests(unittest.TestCase):
    def test_normalize_domain_accepts_urls_and_hosts(self):
        self.assertEqual(normalize_domain("https://Example.COM/path?q=1"), "example.com")
        self.assertEqual(normalize_domain("Sub.Example.com."), "sub.example.com")
        self.assertEqual(normalize_domain("   "), "")
        self.assertEqual(normalize_domain("not a host"), "")

    def test_load_operator_rows_header_aliases_and_deduplication(self):
        rows = load_operator_rows(
            io.StringIO(
                "Operator Name,Website\n"
                "Acme,https://www.acme.example/home\n"
                "Acme duplicate,www.acme.example/other\n"
                "Beta,b.example\n"
            )
        )
        self.assertEqual(
            rows,
            [
                {"company_name": "Acme", "domain": "www.acme.example"},
                {"company_name": "Beta", "domain": "b.example"},
            ],
        )

    def test_load_operator_rows_single_column_and_no_header(self):
        self.assertEqual(
            load_operator_rows(io.StringIO("# comment\nfirst.example\n\nsecond.example\n")),
            [
                {"company_name": "first.example", "domain": "first.example"},
                {"company_name": "second.example", "domain": "second.example"},
            ],
        )
        rows = load_operator_rows(io.StringIO("Gamma,https://gamma.example\nDelta,delta.example\n"))
        self.assertEqual(
            rows,
            [
                {"company_name": "Gamma", "domain": "gamma.example"},
                {"company_name": "Delta", "domain": "delta.example"},
            ],
        )

    def test_load_operator_rows_rejects_header_without_domain(self):
        with self.assertRaises(ValueError):
            load_operator_rows(io.StringIO("company_name,notes\nAcme,todo\n"))

    def test_run_batch_is_sequential_isolates_errors_and_writes_summary(self):
        calls = []
        report = {
            "tech_stack": {"detected_technologies": ["cloudflare"]},
            "igaming_stack": {
                "findings": [{"provider": "BETBY"}],
                "provider_summary": {"BETBY": {"components": ["sportsbook"]}},
                "history": {
                    "comparison": {
                        "comparable_scopes": ["home"],
                        "new_components": [{"provider": "BETBY"}],
                        "state_changes": [],
                        "no_longer_observed": [],
                    }
                },
            },
            "exa_research": {"status": "completed"},
            "ai_analysis": {"status": "completed"},
        }

        def fake_runner(**kwargs):
            calls.append(kwargs)
            if kwargs["domain"] == "bad.example":
                raise RuntimeError("boom")
            return report

        with tempfile.TemporaryDirectory() as tmp:
            summary_path = Path(tmp) / "summary.json"
            summary = run_batch(
                [
                    {"company_name": "Acme", "domain": "acme.example"},
                    {"company_name": "Bad", "domain": "bad.example"},
                    {"company_name": "Gamma", "domain": "gamma.example"},
                ],
                run_scrapy_first=False,
                collect_infra=False,
                run_ai_analysis=False,
                collect_exa=False,
                analyzers=["igaming_stack"],
                summary_path=summary_path,
                runner=fake_runner,
            )
            written = json.loads(summary_path.read_text(encoding="utf-8"))

        self.assertEqual([call["domain"] for call in calls], [
            "acme.example", "bad.example", "gamma.example"
        ])
        self.assertTrue(all(call["run_scrapy_first"] is False for call in calls))
        self.assertTrue(all(call["collect_exa"] is False for call in calls))
        self.assertTrue(all(call["analyzers"] == ["igaming_stack"] for call in calls))
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["completed"], 2)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary, written)
        self.assertEqual(summary["results"][0]["igaming_providers"], ["BETBY"])
        self.assertEqual(
            summary["results"][0]["stack_changes"],
            {
                "comparable_scopes": ["home"],
                "new_components": 1,
                "state_changes": 0,
                "no_longer_observed": 0,
            },
        )
        self.assertEqual(summary["results"][1]["status"], "error")
        self.assertEqual(summary["results"][1]["error"], "RuntimeError")

    def test_main_dry_run_and_pipeline_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "operators.csv"
            csv_path.write_text("company_name,domain\nAcme,acme.example\n", encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main([str(csv_path), "--dry-run"])
            payload = json.loads(stdout.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(payload["rows"], [
                {"company_name": "Acme", "domain": "acme.example"}
            ])

            with patch(
                "Intelligence.batch_runner.run_batch",
                return_value={"total": 1, "completed": 1, "failed": 0, "results": []},
            ) as mock_run:
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    code = main(
                        [
                            str(csv_path),
                            "--no-exa",
                            "--analyzers",
                            "igaming_stack",
                            "--summary",
                            str(Path(tmp) / "summary.json"),
                        ]
                    )
            self.assertEqual(code, 0)
            kwargs = mock_run.call_args.kwargs
            self.assertEqual(kwargs["collect_exa"], False)
            self.assertEqual(kwargs["analyzers"], ["igaming_stack"])
            self.assertEqual(
                kwargs["summary_path"], Path(tmp) / "summary.json"
            )


if __name__ == "__main__":
    unittest.main()
