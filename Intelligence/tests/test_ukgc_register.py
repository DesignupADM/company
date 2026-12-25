"""Tests for the full UKGC register scraper and local snapshot index."""
import contextlib
import io
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from Intelligence.regulatory.ukgc_register import (
    PARSER_VERSION,
    SourceUnavailable,
    ValidationError,
    main,
    parse_ukgc_register,
    refresh_ukgc_register,
)


def _zip_with_csv(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _base_tables():
    return {
        "business-licence-register-businesses.csv": (
            "Account Number,Licence Account Name\n"
            '"61549","Recro Limited"\n'
            '"1","Other Ltd"\n'
        ),
        "business-licence-register-domain-names.csv": (
            "Account Number,Domain Name,Status\n"
            '"61549","casumo.com","Active"\n'
            '"61549","https://www.heyspin.com/","White Label"\n'
            '"1","other.com","Inactive"\n'
        ),
        "business-licence-register-trading-names.csv": (
            "Account Number,Trading Name,Status\n"
            '"61549","Casumo","Active"\n'
            '"1","Other","Inactive"\n'
        ),
        "business-licence-register-licences.csv": (
            "Account Number,Licence Number,Status,Type,Activity,Start Date,End Date\n"
            '"61549","061549-R-336718-003","Active","Remote","Casino","2023-12-21T00:00:00.000Z",""\n'
            '"61549","061549-R-336718-003","Active","Remote","General Betting Standard - Real Event","2023-04-14T00:00:00.000Z",""\n'
            '"1","000001-R-000000-001","Surrendered","Remote","Casino","2020-01-01T00:00:00.000Z","2024-01-01T00:00:00.000Z"\n'
        ),
        "business-licence-register-addresses.csv": (
            "Account Number,Address Line 1,Address Line 2,City,Postcode,Country\n"
            '"61549","1 Test Street","","London","EC1A 1AA","United Kingdom"\n'
            '"1","2 Other Road","","Leeds","LS1 1AA","United Kingdom"\n'
        ),
    }


def _zip(tables=None):
    return _zip_with_csv(tables or _base_tables())


class UkgcRegisterParsingTests(unittest.TestCase):
    def test_parse_joins_tables_preserves_white_label_and_activity_dates(self):
        index = parse_ukgc_register(_zip())
        self.assertEqual(index["schema"], "ukgc_register/1")
        self.assertEqual(index["counts"]["businesses"], 2)
        self.assertEqual(index["counts"]["unique_licences"], 2)
        self.assertEqual(index["counts"]["licence_activities"], 3)
        self.assertEqual(index["counts"]["domains"], 3)
        self.assertEqual(index["counts"]["active_domains"], 1)
        self.assertEqual(index["counts"]["inactive_domains"], 1)
        self.assertEqual(index["counts"]["white_label_domains"], 1)
        self.assertEqual(index["counts"]["accounts_with_white_label_domains"], 1)
        self.assertEqual(index["white_label_accounts"], ["61549"])

        recro = next(item for item in index["businesses"] if item["account_number"] == "61549")
        self.assertEqual(recro["licence_account_name"], "Recro Limited")
        self.assertEqual(recro["white_label_domains"], ["heyspin.com"])
        domains = {item["host"]: item for item in recro["domains"]}
        self.assertTrue(domains["www.heyspin.com"]["is_white_label"])
        self.assertEqual(domains["www.heyspin.com"]["raw"], "https://www.heyspin.com/")
        self.assertEqual(domains["www.heyspin.com"]["domain"], "heyspin.com")
        self.assertEqual(domains["casumo.com"]["status"], "Active")

        self.assertEqual(len(recro["licences"]), 1)
        licence = recro["licences"][0]
        self.assertEqual(licence["licence_number"], "061549-R-336718-003")
        self.assertEqual(licence["status"], "Active")
        self.assertEqual(licence["type"], "Remote")
        self.assertEqual([activity["activity"] for activity in licence["activities"]], [
            "Casino",
            "General Betting Standard - Real Event",
        ])
        self.assertEqual(licence["activities"][0]["start_date"], "2023-12-21")
        self.assertIsNone(licence["activities"][0]["end_date"])
        self.assertEqual(recro["addresses"][0]["postcode"], "EC1A 1AA")
        self.assertEqual(recro["trading_names"][0]["trading_name"], "Casumo")

    def test_parse_preserves_path_entries_on_same_host(self):
        tables = _base_tables()
        tables["business-licence-register-domain-names.csv"] = (
            tables["business-licence-register-domain-names.csv"]
            + '"1","bluecross.org.uk/lottery","Active"\n'
            + '"1","bluecross.org.uk/raffle","Active"\n'
        )
        index = parse_ukgc_register(_zip(tables))
        other = next(item for item in index["businesses"] if item["account_number"] == "1")
        paths = sorted(
            domain["path"]
            for domain in other["domains"]
            if domain["host"] == "bluecross.org.uk"
        )
        self.assertEqual(paths, ["/lottery", "/raffle"])
        self.assertEqual(index["counts"]["domains"], 5)

    def test_parse_rejects_missing_table_and_missing_headers(self):
        tables = _base_tables()
        tables.pop("business-licence-register-licences.csv")
        with self.assertRaises(ValidationError) as ctx:
            parse_ukgc_register(_zip(tables))
        self.assertIn("missing_required_table:licences", str(ctx.exception))

        tables = _base_tables()
        tables["business-licence-register-domain-names.csv"] = (
            "Account Number,Domain Name\n"
            '"61549","casumo.com"\n'
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_ukgc_register(_zip(tables))
        self.assertIn("missing_headers:domain-names:Status", str(ctx.exception))


class UkgcRegisterPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "ukgc"
        self.zip_path = Path(self.tmp.name) / "ukgc.zip"
        self.zip_path.write_bytes(_zip())

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_json_and_txt_snapshot_with_manifest(self):
        now = datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc)
        summary = refresh_ukgc_register(
            output_root=self.root,
            zip_path=self.zip_path,
            now=now,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["observation_count"], 1)
        self.assertTrue(Path(summary["files"]["index_json"]).is_file())
        self.assertTrue(Path(summary["files"]["index_txt"]).is_file())
        self.assertTrue(Path(summary["files"]["manifest"]).is_file())

        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], "ukgc_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "ukgc")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["content_hash_algorithm"], "sha256")
        self.assertEqual(len(latest["content_hash"]), 64)
        self.assertEqual(latest["retrieved_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(latest["counts"]["white_label_domains"], 1)
        self.assertEqual(latest["snapshot_ref"], summary["snapshot_ref"])

        index = json.loads(Path(summary["files"]["index_json"]).read_text(encoding="utf-8"))
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["counts"]["businesses"], 2)
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        self.assertIn("Account 61549 | Recro Limited", text)
        self.assertIn("061549-R-336718-003 | Active | Remote", text)
        self.assertIn("Domain: www.heyspin.com [White Label] [WHITE LABEL]", text)
        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(run_lines), 1)
        self.assertEqual(json.loads(run_lines[0])["status"], "published")

    def test_refresh_same_content_is_idempotent_and_updates_observation_time(self):
        first = refresh_ukgc_register(
            output_root=self.root,
            zip_path=self.zip_path,
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        second = refresh_ukgc_register(
            output_root=self.root,
            zip_path=self.zip_path,
            now=datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["observation_count"], 2)
        snapshots = list((self.root / "snapshots").iterdir())
        self.assertEqual(len(snapshots), 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(latest["first_published_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["last_observed_at"], "2026-12-25T09:00:00+00:00")
        self.assertEqual(latest["retrieved_at"], "2026-12-25T08:30:00+00:00")
        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["status"] for line in run_lines], ["published", "unchanged"])

    def test_refresh_changed_content_publishes_new_snapshot_with_changes(self):
        first = refresh_ukgc_register(
            output_root=self.root,
            zip_path=self.zip_path,
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        changed = _base_tables()
        changed["business-licence-register-businesses.csv"] += '"2","New Operator Ltd"\n'
        changed["business-licence-register-licences.csv"] = (
            changed["business-licence-register-licences.csv"].replace(
                '"61549","061549-R-336718-003","Active"',
                '"61549","061549-R-336718-003","Suspended"',
                1,
            )
            + '"2","000002-R-000000-001","Active","Remote","Casino","2025-01-01T00:00:00.000Z",""\n'
        )
        changed["business-licence-register-domain-names.csv"] = (
            changed["business-licence-register-domain-names.csv"].replace(
                '"61549","casumo.com","Active"',
                '"61549","casumo.com","White Label"',
            )
            + '"2","new.example","Active"\n'
        )
        changed_zip_path = Path(self.tmp.name) / "ukgc-changed.zip"
        changed_zip_path.write_bytes(_zip(changed))
        second = refresh_ukgc_register(
            output_root=self.root,
            zip_path=changed_zip_path,
            now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["businesses_added"], 1)
        self.assertEqual(changes["licences_added"], 1)
        self.assertEqual(changes["licences_removed"], 0)
        self.assertTrue(any(
            row["licence_number"] == "061549-R-336718-003"
            and row["from"] == "Active" and row["to"] == "Suspended"
            for row in changes["licence_status_changes"]
        ))
        self.assertTrue(any(
            row["domain"] == "casumo.com" and row["from"] == "Active" and row["to"] == "White Label"
            for row in changes["domain_status_changes"]
        ))
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["first_published_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])

    def test_validation_failure_leaves_previous_snapshot_intact(self):
        first = refresh_ukgc_register(
            output_root=self.root,
            zip_path=self.zip_path,
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        tiny = {
            "business-licence-register-businesses.csv": "Account Number,Licence Account Name\n",
            "business-licence-register-domain-names.csv": "Account Number,Domain Name,Status\n",
            "business-licence-register-trading-names.csv": "Account Number,Trading Name,Status\n",
            "business-licence-register-licences.csv": (
                "Account Number,Licence Number,Status,Type,Activity,Start Date,End Date\n"
            ),
        }
        tiny_zip = Path(self.tmp.name) / "tiny.zip"
        tiny_zip.write_bytes(_zip(tiny))
        with self.assertRaises(ValidationError) as ctx:
            refresh_ukgc_register(
                output_root=self.root,
                zip_path=tiny_zip,
                now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
            )
        self.assertIn("empty_table", str(ctx.exception))
        self.assertEqual((self.root / "latest.json").read_text(encoding="utf-8"), latest_before)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertFalse((self.root / ".staging").exists() and any((self.root / ".staging").iterdir()))
        failed_files = list((self.root / "failed").glob("*.json"))
        self.assertEqual(len(failed_files), 1)
        self.assertEqual(first["status"], "published")
        self.assertEqual(
            json.loads(failed_files[0].read_text(encoding="utf-8"))["status"],
            "failed",
        )

    def test_unusual_drop_rejected_against_previous_snapshot(self):
        refresh_ukgc_register(
            output_root=self.root,
            zip_path=self.zip_path,
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        smaller = _base_tables()
        smaller["business-licence-register-businesses.csv"] = (
            "Account Number,Licence Account Name\n"
            '"61549","Recro Limited"\n'
        )
        smaller["business-licence-register-domain-names.csv"] = (
            "Account Number,Domain Name,Status\n"
            '"61549","casumo.com","Active"\n'
        )
        smaller["business-licence-register-trading-names.csv"] = (
            "Account Number,Trading Name,Status\n"
            '"61549","Casumo","Active"\n'
        )
        smaller["business-licence-register-licences.csv"] = (
            "Account Number,Licence Number,Status,Type,Activity,Start Date,End Date\n"
            '"61549","061549-R-336718-003","Active","Remote","Casino","2023-12-21T00:00:00.000Z",""\n'
        )
        smaller["business-licence-register-addresses.csv"] = (
            "Account Number,Address Line 1,Address Line 2,City,Postcode,Country\n"
            '"61549","1 Test Street","","London","EC1A 1AA","United Kingdom"\n'
        )
        smaller_zip = Path(self.tmp.name) / "smaller.zip"
        smaller_zip.write_bytes(_zip(smaller))
        with self.assertRaises(ValidationError) as ctx:
            refresh_ukgc_register(
                output_root=self.root,
                zip_path=smaller_zip,
                now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
                max_drop_ratio=0.2,
            )
        self.assertIn("unusual_drop", str(ctx.exception))

    def test_fetch_failure_keeps_latest_snapshot(self):
        first = refresh_ukgc_register(
            output_root=self.root,
            zip_path=self.zip_path,
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        def failing_fetcher(url, timeout):
            raise SourceUnavailable("fetch_failed")

        with self.assertRaises(SourceUnavailable):
            refresh_ukgc_register(
                output_root=self.root,
                fetcher=failing_fetcher,
                now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
            )
        self.assertEqual((self.root / "latest.json").read_text(encoding="utf-8"), latest_before)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(first["status"], "published")

    def test_cli_outputs_published_summary(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([
                "--output-root", str(self.root),
                "--zip-path", str(self.zip_path),
            ])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "published")
        self.assertTrue((self.root / "latest.json").is_file())


if __name__ == "__main__":
    unittest.main()
