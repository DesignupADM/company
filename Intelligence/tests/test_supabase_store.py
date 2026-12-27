"""Offline tests for Supabase report persistence."""
import io
import json
import os
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from Intelligence.supabase_store import (
    build_report_records,
    build_report_summary,
    discover_report_paths,
    fetch_latest_report,
    get_latest_report_row,
    get_supabase_credentials,
    main,
    save_report_to_supabase,
    sync_reports_to_supabase,
)


class _FakeResponse:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    def __init__(self, client, table_name, operation="select", payload=None, on_conflict=None):
        self.client = client
        self.table_name = table_name
        self.operation = operation
        self.payload = payload
        self.on_conflict = on_conflict
        self.filters = []
        self._desc = False
        self._limit = None

    def select(self, *_args, **_kwargs):
        self.operation = "select"
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def order(self, field, desc=False):
        self._order_field = field
        self._desc = desc
        return self

    def limit(self, value):
        self._limit = value
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def execute(self):
        rows = self.client.tables.setdefault(self.table_name, [])
        if self.operation == "upsert":
            payloads = self.payload if isinstance(self.payload, list) else [self.payload]
            result = [
                self.client._upsert_row(self.table_name, payload, self.on_conflict)
                for payload in payloads
            ]
            return _FakeResponse(result)
        if self.operation == "insert":
            payloads = self.payload if isinstance(self.payload, list) else [self.payload]
            result = []
            for payload in payloads:
                row = dict(payload)
                row.setdefault("id", str(uuid.uuid4()))
                rows.append(row)
                result.append(dict(row))
            return _FakeResponse(result)
        if self.operation == "update":
            result = []
            for row in rows:
                if all(row.get(key) == value for key, value in self.filters):
                    row.update(self.payload)
                    result.append(dict(row))
            return _FakeResponse(result)
        if self.operation == "delete":
            kept = []
            removed = []
            for row in rows:
                if all(row.get(key) == value for key, value in self.filters):
                    removed.append(dict(row))
                else:
                    kept.append(row)
            self.client.tables[self.table_name] = kept
            return _FakeResponse(removed)
        selected = [
            dict(row)
            for row in rows
            if all(row.get(key) == value for key, value in self.filters)
        ]
        if self._limit is not None:
            selected = selected[: self._limit]
        return _FakeResponse(selected)


class _FakeTable:
    def __init__(self, client, name):
        self.client = client
        self.name = name

    def upsert(self, payload, on_conflict=None):
        return _FakeQuery(self.client, self.name, "upsert", payload, on_conflict)

    def insert(self, payload):
        return _FakeQuery(self.client, self.name, "insert", payload)

    def update(self, payload):
        return _FakeQuery(self.client, self.name, "update", payload)

    def delete(self):
        return _FakeQuery(self.client, self.name, "delete")

    def select(self, *_args, **_kwargs):
        return _FakeQuery(self.client, self.name, "select")


class _FakeClient:
    def __init__(self):
        self.tables = {"companies": [], "company_reports": []}

    def table(self, name):
        self.tables.setdefault(name, [])
        return _FakeTable(self, name)

    def _upsert_row(self, table_name, payload, on_conflict):
        rows = self.tables.setdefault(table_name, [])
        key_fields = [field.strip() for field in (on_conflict or "").split(",") if field.strip()]
        existing = None
        for row in rows:
            if key_fields and all(row.get(field) == payload.get(field) for field in key_fields):
                existing = row
                break
        if existing is not None:
            existing.update(payload)
            return dict(existing)
        row = dict(payload)
        row.setdefault("id", str(uuid.uuid4()))
        rows.append(row)
        return dict(row)


def _sample_report():
    return {
        "domain": "example.com",
        "company_name": "Example",
        "entity_resolution": {
            "company_name": "Example",
            "primary_entity": {"name": "Example Holdings Ltd"},
        },
        "tech_stack": {
            "detected_technologies": ["cloudflare", "react"],
            "signals": {},
        },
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
        "contextual_evidence": {"provider_summary": {"Betsoft": {}}},
        "regulatory": {"records": [{"id": 1}]},
        "provider_resolution": {"providers": {"BETBY": {}, "Cloudflare": {}}},
        "coverage": {"status": "complete", "substantive_page_coverage": 1.0},
        "exa_research": {"status": "completed"},
        "ai_analysis": {"status": "completed"},
        "readiness": {"status": "complete", "ready": True},
        "metadata": {"generated_at": "2026-12-27T10:00:00+00:00", "analyzers_run": ["tech_stack"]},
    }


class SupabaseStoreTests(unittest.TestCase):
    def test_credentials_prefer_secret_and_respect_disable_dotenv(self):
        with patch.dict(
            os.environ,
            {
                "COMPANY_SCRAPERS_DISABLE_DOTENV": "1",
                "SUPABASE_URL": "https://example.supabase.co",
                "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_x",
                "SUPABASE_SECRET_KEY": "sb_secret_y",
            },
            clear=False,
        ):
            self.assertEqual(
                get_supabase_credentials(),
                ("https://example.supabase.co", "sb_secret_y"),
            )

    def test_build_records_includes_summary_and_ai_narrative(self):
        with tempfile.TemporaryDirectory() as tmp:
            analysis_dir = Path(tmp)
            (analysis_dir / "company_intelligence.txt").write_text(
                "COMPANY SNAPSHOT\nExample", encoding="utf-8"
            )
            company, report = build_report_records(
                _sample_report(),
                analysis_dir=analysis_dir,
                source_path=analysis_dir / "final_report.json",
            )
        self.assertEqual(company["domain"], "example.com")
        self.assertEqual(company["company_name"], "Example")
        self.assertEqual(company["primary_entity"], "Example Holdings Ltd")
        self.assertEqual(company["readiness_status"], "complete")
        self.assertTrue(company["readiness_ready"])
        self.assertEqual(report["generated_at"], "2026-12-27T10:00:00+00:00")
        self.assertEqual(report["ai_status"], "completed")
        self.assertIn("COMPANY SNAPSHOT", report["ai_summary"])
        self.assertEqual(report["summary"]["detected_technologies"], ["cloudflare", "react"])
        self.assertEqual(report["summary"]["provider_names"], ["BETBY", "Cloudflare"])
        self.assertEqual(report["summary"]["igaming_finding_count"], 1)
        self.assertEqual(report["summary"]["stack_changes"]["new_components"], 1)
        self.assertEqual(len(report["report_sha256"]), 64)

    def test_summary_tolerates_missing_sections(self):
        summary = build_report_summary({"domain": "minimal.example"})
        self.assertEqual(summary["detected_technologies"], [])
        self.assertIsNone(summary["readiness_ready"])
        self.assertEqual(summary["igaming_finding_count"], 0)
        self.assertEqual(summary["provider_names"], [])

    def test_save_report_upserts_company_and_report_idempotently(self):
        client = _FakeClient()
        first = save_report_to_supabase(_sample_report(), client=client)
        second = save_report_to_supabase(_sample_report(), client=client)
        self.assertEqual(first["status"], "saved")
        self.assertEqual(second["status"], "saved")
        self.assertEqual(len(client.tables["companies"]), 1)
        self.assertEqual(len(client.tables["company_reports"]), 1)
        self.assertEqual(
            client.tables["company_reports"][0]["company_id"],
            client.tables["companies"][0]["id"],
        )
        self.assertEqual(client.tables["company_reports"][0]["domain"], "example.com")

    def test_remote_storage_metadata_is_stored_and_fetched(self):
        report = _sample_report()
        report["storage"] = {
            "bunny": {
                "status": "completed",
                "bucket": "companyintel",
                "prefix": "",
                "s3_prefix": "data/example.com/",
                "total_files": 12,
                "uploaded": 10,
                "unchanged": 2,
                "bytes_total": 123456,
            }
        }
        client = _FakeClient()
        result = save_report_to_supabase(report, client=client)
        self.assertEqual(result["status"], "saved")
        row = client.tables["company_reports"][0]
        self.assertEqual(row["s3_bucket"], "companyintel")
        self.assertEqual(row["s3_prefix"], "data/example.com/")
        self.assertEqual(row["artifact_count"], 12)
        self.assertEqual(row["artifact_bytes"], 123456)
        self.assertEqual(row["summary"]["s3_bucket"], "companyintel")
        self.assertEqual(row["summary"]["s3_prefix"], "data/example.com/")
        latest = get_latest_report_row("example.com", client=client)
        self.assertEqual(latest["domain"], "example.com")
        fetched = fetch_latest_report("example.com", client=client)
        self.assertEqual(fetched["domain"], "example.com")

    def test_save_report_skips_without_configuration(self):
        with patch.dict(
            os.environ,
            {"COMPANY_SCRAPERS_DISABLE_DOTENV": "1", "SUPABASE_URL": "", "SUPABASE_PUBLISHABLE_KEY": ""},
            clear=False,
        ):
            result = save_report_to_supabase(_sample_report())
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "missing_config")

    def test_discover_and_sync_reports_dry_run_and_cli(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "data"
        analysis = root / "example.com" / "analysis"
        analysis.mkdir(parents=True)
        report_path = analysis / "final_report.json"
        report_path.write_text(json.dumps(_sample_report()), encoding="utf-8")
        (analysis / "company_intelligence.txt").write_text("summary", encoding="utf-8")
        # refresh reports are excluded unless requested
        refresh = root / "refreshes" / "run1" / "example.com" / "analysis"
        refresh.mkdir(parents=True)
        (refresh / "final_report.json").write_text(json.dumps(_sample_report()), encoding="utf-8")

        paths = discover_report_paths(root)
        self.assertEqual(paths, [report_path])
        self.assertEqual(len(discover_report_paths(root, include_refreshes=True)), 2)

        dry = sync_reports_to_supabase(paths, dry_run=True)
        self.assertEqual(dry["total"], 1)
        self.assertEqual(dry["saved"], 1)
        self.assertEqual(dry["results"][0]["status"], "dry_run")
        self.assertTrue(dry["results"][0]["ai_summary_present"])

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main(["--sync", "--data-root", str(root), "--dry-run"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["saved"], 1)


if __name__ == "__main__":
    unittest.main()
