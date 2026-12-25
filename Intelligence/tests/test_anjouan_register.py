"""Tests for the full Anjouan Gaming Authority register scraper."""
import contextlib
import copy
import io
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import anjouan_register
from Intelligence.regulatory.anjouan_register import (
    LICENSE_REGISTER_URL,
    PARSER_VERSION,
    REVOKED_LICENCES_URL,
    SUSPENDED_LICENCES_URL,
    SourceUnavailable,
    ValidationError,
    build_anjouan_index,
    compute_anjouan_changes,
    compute_anjouan_content_hash,
    fetch_anjouan_payload,
    main,
    parse_anjouan_page_html,
    parse_anjouan_register_payload,
    parse_anjouan_source_payload,
    refresh_anjouan_register,
    render_anjouan_register_text,
    validate_anjouan_register,
)
from Intelligence.regulatory.sources import AnjouanAdapter


DEFAULT_REGISTER_ROWS = [
    {
        "company": "Alpha Gaming Ltd",
        "status": "valid",
        "number": "ALSI-202501001-FI1",
        "type": "b2c",
        "issued": "2025-01-01",
        "expiry": "2027-01-01",
        "domains": "alpha.com, www.alpha-bet.com",
    },
    {
        "company": "Beta Holdings SRL",
        "status": "valid",
        "number": "ALSI-202502002-FI2",
        "type": "b2b & b2c",
        "issued": "2025-02-02",
        "expiry": "2027-02-02",
        "domains": "shared.example, beta.example",
    },
    {
        "company": "Gamma White Label Ltd",
        "status": "valid",
        "number": "ALSI-202503003-FI3",
        "type": "b2c, b2b & whitelabeling",
        "issued": "2025-03-03",
        "expiry": "2027-03-03",
        "domains": "white.example, shared.example",
    },
    {
        "company": "Alpha Gaming Ltd",
        "status": "valid",
        "number": "ALSI-202504004-FI1",
        "type": "b2c",
        "issued": "2025-04-04",
        "expiry": "2027-04-04",
        "domains": "alpha2.com",
    },
    {
        "company": "Delta No Domain Ltd",
        "status": "expired",
        "number": "ALSI-202505005-FI1",
        "type": "b2b",
        "issued": "2023-05-05",
        "expiry": "2025-05-05",
        "domains": "",
    },
]

DEFAULT_SUSPENDED_ROWS = [
    {
        "company": "Alpha Gaming Ltd",
        "status": "suspended",
        "date": "08-Sep-26",
        "number": "ALSI-202501001-FI1",
        "type": "b2c",
        "domains": "alpha.com, www.alpha-bet.com",
        "reason": "Failure to participate in ADR",
    },
    {
        "company": "Historical Suspended Ltd",
        "status": "suspended",
        "date": "2026-05-01",
        "number": "ALSI-OLD-1",
        "type": "b2b",
        "domains": "old.example",
        "reason": "Non-payment of regulatory fees",
    },
]

DEFAULT_REVOKED_ROWS = [
    {
        "company": "Beta Holdings SRL",
        "status": "revoked",
        "date": "2026-07-10",
        "number": "ALSI-202502002-FI2",
        "type": "b2b & b2c",
        "domains": "shared.example, beta.example",
        "reason": "Illegal sublicensing",
    },
    {
        "company": "Gamma White Label Limited",
        "status": "revoked",
        "date": "2026-06-09",
        "number": "ALSI-202503003-FI3",
        "type": "b2c",
        "domains": "white.example",
        "reason": "Fraud",
    },
    {
        "company": "Delta No Domain Ltd",
        "status": "revoked",
        "date": "2030-01-01",
        "number": "ALSI-202505005-FI1",
        "type": "b2b",
        "domains": "",
        "reason": "Persistent non-compliance",
    },
]

SCRIPT_IDS = {
    "license_register": "ag-licence-data",
    "suspended_licences": "ag-suspended-data",
    "revoked_licences": "ag-revoked-data",
}
PAGE_TITLES = {
    "license_register": "License Register | Anjouan Gaming",
    "suspended_licences": "Suspended Licences | Anjouan Gaming",
    "revoked_licences": "Revoked Licences | Anjouan Gaming",
}
PAGE_URLS = {
    "license_register": LICENSE_REGISTER_URL,
    "suspended_licences": SUSPENDED_LICENCES_URL,
    "revoked_licences": REVOKED_LICENCES_URL,
}


def _page_html(
    kind,
    rows,
    *,
    title=None,
    canonical=None,
    modified="2026-12-01T00:00:00+00:00",
    comment="",
):
    script_id = SCRIPT_IDS[kind]
    return (
        "<!doctype html><html><head>"
        f"<title>{title or PAGE_TITLES[kind]}</title>"
        f'<link rel="canonical" href="{canonical or PAGE_URLS[kind]}">'
        f'<meta property="article:modified_time" content="{modified}">'
        "</head><body>"
        f'<script type="application/json" id="{script_id}">'
        + json.dumps(rows)
        + "</script>"
        f"{comment}</body></html>"
    )


def _base_payload(
    *,
    register_rows=None,
    suspended_rows=None,
    revoked_rows=None,
    modified="2026-12-01T00:00:00+00:00",
):
    register_rows = (
        DEFAULT_REGISTER_ROWS if register_rows is None else register_rows
    )
    suspended_rows = (
        DEFAULT_SUSPENDED_ROWS if suspended_rows is None else suspended_rows
    )
    revoked_rows = (
        DEFAULT_REVOKED_ROWS if revoked_rows is None else revoked_rows
    )
    return {
        "source_url": LICENSE_REGISTER_URL,
        "suspended_url": SUSPENDED_LICENCES_URL,
        "revoked_url": REVOKED_LICENCES_URL,
        "pages": {
            "license_register": {
                "url": LICENSE_REGISTER_URL,
                "html": _page_html(
                    "license_register", register_rows, modified=modified
                ),
            },
            "suspended_licences": {
                "url": SUSPENDED_LICENCES_URL,
                "html": _page_html(
                    "suspended_licences", suspended_rows, modified=modified
                ),
            },
            "revoked_licences": {
                "url": REVOKED_LICENCES_URL,
                "html": _page_html(
                    "revoked_licences", revoked_rows, modified=modified
                ),
            },
        },
    }


class AnjouanParsingTests(unittest.TestCase):
    def test_parse_register_preserves_types_dates_and_multidomain_records(self):
        parsed = parse_anjouan_page_html(
            _page_html("license_register", DEFAULT_REGISTER_ROWS),
            "license_register",
        )
        self.assertEqual(parsed["title"], "License Register | Anjouan Gaming")
        self.assertEqual(parsed["canonical_url"], LICENSE_REGISTER_URL)
        self.assertEqual(parsed["page_modified_at"], "2026-12-01T00:00:00+00:00")
        rows = parsed["rows"]
        self.assertEqual(len(rows), 5)

        alpha = rows[0]
        self.assertEqual(alpha["company_name"], "Alpha Gaming Ltd")
        self.assertEqual(alpha["licence_number"], "ALSI-202501001-FI1")
        self.assertEqual(alpha["licence_number_normalized"], "ALSI-202501001-FI1")
        self.assertEqual(alpha["status"], "valid")
        self.assertEqual(alpha["licence_type_text"], "b2c")
        self.assertEqual(alpha["licence_type_tokens"], ["b2c"])
        self.assertTrue(alpha["is_b2c"])
        self.assertFalse(alpha["is_b2b"])
        self.assertFalse(alpha["is_whitelabel"])
        self.assertEqual(alpha["issue_date"], "2025-01-01")
        self.assertEqual(alpha["expiry_date"], "2027-01-01")
        self.assertEqual(
            [item["raw"] for item in alpha["domains"]],
            ["alpha.com", "www.alpha-bet.com"],
        )
        self.assertEqual(alpha["domains"][1]["host"], "www.alpha-bet.com")
        self.assertEqual(alpha["domains"][1]["domain"], "alpha-bet.com")

        beta = rows[1]
        self.assertEqual(beta["licence_type_tokens"], ["b2b", "b2c"])
        self.assertTrue(beta["is_b2b"])
        self.assertTrue(beta["is_b2c"])

        gamma = rows[2]
        self.assertEqual(
            gamma["licence_type_tokens"], ["b2b", "b2c", "whitelabeling"]
        )
        self.assertTrue(gamma["is_whitelabel"])
        self.assertEqual(gamma["licence_type_text"], "b2c, b2b & whitelabeling")

        delta = rows[4]
        self.assertEqual(delta["domains"], [])
        self.assertEqual(delta["expiry_date"], "2025-05-05")

    def test_parse_register_allows_missing_expiry_and_rejects_bad_rows(self):
        rows = [dict(DEFAULT_REGISTER_ROWS[0], expiry="")]
        parsed = parse_anjouan_page_html(
            _page_html("license_register", rows), "license_register"
        )
        row = parsed["rows"][0]
        self.assertIsNone(row["expiry_date"])
        self.assertIn(
            "missing_expiry_date:ALSI-202501001-FI1", parsed["warnings"]
        )

        bad_number = [dict(DEFAULT_REGISTER_ROWS[0], number="")]
        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_page_html(
                _page_html("license_register", bad_number), "license_register"
            )
        self.assertIn("empty_licence_number:license_register:1", str(ctx.exception))

        bad_company = [dict(DEFAULT_REGISTER_ROWS[0], company="")]
        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_page_html(
                _page_html("license_register", bad_company), "license_register"
            )
        self.assertIn("empty_company_name:license_register:1", str(ctx.exception))

        bad_date = [dict(DEFAULT_REGISTER_ROWS[0], issued="not-a-date")]
        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_page_html(
                _page_html("license_register", bad_date), "license_register"
            )
        self.assertIn("invalid_date:license_register:1:issued", str(ctx.exception))

        bad_domain = [dict(DEFAULT_REGISTER_ROWS[0], domains="not a domain")]
        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_page_html(
                _page_html("license_register", bad_domain), "license_register"
            )
        self.assertIn("invalid_domain:", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_page_html(
                "<html><body><p>no data script</p></body></html>",
                "license_register",
            )
        self.assertIn("missing_data_script:license_register", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_page_html(
                "<html><body><script id='ag-licence-data'>not json</script></body></html>",
                "license_register",
            )
        self.assertIn("invalid_json:license_register", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_page_html(
                "<html><head><title>Just a moment...</title></head>"
                "<body>Enable JavaScript and cookies to continue</body></html>",
                "license_register",
            )
        self.assertIn("challenge_detected:license_register", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_page_html(
                _page_html("license_register", []), "license_register"
            )
        self.assertIn("empty_table:license_register", str(ctx.exception))

    def test_parse_suspended_and_revoked_rows_and_date_formats(self):
        suspended = parse_anjouan_page_html(
            _page_html("suspended_licences", DEFAULT_SUSPENDED_ROWS),
            "suspended_licences",
        )
        rows = suspended["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["action"], "suspended")
        self.assertEqual(rows[0]["date_text"], "08-Sep-26")
        self.assertEqual(rows[0]["date"], "2026-09-08")
        self.assertEqual(rows[0]["reason"], "Failure to participate in ADR")
        self.assertEqual(rows[0]["domains"][0]["domain"], "alpha.com")
        self.assertEqual(rows[1]["date"], "2026-05-01")

        revoked = parse_anjouan_page_html(
            _page_html("revoked_licences", DEFAULT_REVOKED_ROWS),
            "revoked_licences",
        )["rows"]
        self.assertEqual(revoked[0]["action"], "revoked")
        self.assertEqual(revoked[0]["date"], "2026-07-10")
        self.assertEqual(revoked[0]["reason"], "Illegal sublicensing")

        missing_date = [dict(DEFAULT_SUSPENDED_ROWS[0], date="")]
        parsed = parse_anjouan_page_html(
            _page_html("suspended_licences", missing_date),
            "suspended_licences",
        )
        self.assertIsNone(parsed["rows"][0]["date"])
        self.assertIn(
            "missing_enforcement_date:suspended_licences:ALSI-202501001-FI1",
            parsed["warnings"],
        )

        mismatched = [dict(DEFAULT_REVOKED_ROWS[0], status="suspended")]
        parsed = parse_anjouan_page_html(
            _page_html("revoked_licences", mismatched), "revoked_licences"
        )
        self.assertIn(
            "enforcement_status_mismatch:revoked_licences:"
            "ALSI-202502002-FI2:suspended",
            parsed["warnings"],
        )

        bad_date = [dict(DEFAULT_REVOKED_ROWS[0], date="31-Feb-26")]
        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_page_html(
                _page_html("revoked_licences", bad_date), "revoked_licences"
            )
        self.assertIn("invalid_date:revoked_licences:1:date", str(ctx.exception))

    def test_parse_source_payload_requires_all_pages_and_unique_numbers(self):
        payload = _base_payload()
        payload["pages"].pop("revoked_licences")
        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_source_payload(payload)
        self.assertIn("missing_page:revoked_licences", str(ctx.exception))

        duplicate = _base_payload(
            register_rows=[
                DEFAULT_REGISTER_ROWS[0],
                dict(DEFAULT_REGISTER_ROWS[1], number="ALSI-202501001-FI1"),
            ]
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_source_payload(duplicate)
        self.assertIn(
            "duplicate_identifier:license_register:ALSI-202501001-FI1",
            str(ctx.exception),
        )

        duplicate_enforcement = _base_payload(
            suspended_rows=[
                DEFAULT_SUSPENDED_ROWS[0],
                dict(DEFAULT_SUSPENDED_ROWS[0], date="2026-10-01"),
            ]
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_anjouan_source_payload(duplicate_enforcement)
        self.assertIn(
            "duplicate_identifier:suspended_licences:ALSI-202501001-FI1",
            str(ctx.exception),
        )

        alias_payload = {
            "license_register_html": _page_html(
                "license_register", DEFAULT_REGISTER_ROWS
            ),
            "suspended_licences_html": _page_html(
                "suspended_licences", DEFAULT_SUSPENDED_ROWS
            ),
            "revoked_licences_html": _page_html(
                "revoked_licences", DEFAULT_REVOKED_ROWS
            ),
        }
        source = parse_anjouan_source_payload(alias_payload)
        self.assertEqual(len(source["license_register"]), 5)
        self.assertEqual(len(source["suspended_licences"]), 2)
        self.assertEqual(len(source["revoked_licences"]), 3)


class AnjouanIndexTests(unittest.TestCase):
    def _index(self):
        return parse_anjouan_register_payload(_base_payload())

    def test_build_index_joins_holders_licences_domains_and_enforcement(self):
        index = self._index()
        self.assertEqual(index["schema"], "anjouan_register/1")
        self.assertEqual(index["source_code"], "AN")
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        counts = index["counts"]
        self.assertEqual(counts["licensees"], 4)
        self.assertEqual(counts["licences"], 5)
        self.assertEqual(counts["valid_licences"], 4)
        self.assertEqual(counts["expired_licences"], 1)
        self.assertEqual(counts["b2b_licences"], 3)
        self.assertEqual(counts["b2c_licences"], 4)
        self.assertEqual(counts["whitelabel_licences"], 1)
        self.assertEqual(counts["domains"], 7)
        self.assertEqual(counts["unique_domains"], 6)
        self.assertEqual(counts["domains_with_multiple_holders"], 1)
        self.assertEqual(counts["licensees_with_multiple_licences"], 1)
        self.assertEqual(counts["suspended_licences"], 2)
        self.assertEqual(counts["revoked_licences"], 3)
        self.assertEqual(counts["enforcement_entries"], 5)
        self.assertEqual(counts["matched_enforcement_entries"], 4)
        self.assertEqual(counts["unmatched_enforcement_entries"], 1)
        self.assertEqual(counts["enforcement_entries_with_conflicts"], 4)
        self.assertEqual(counts["licences_with_enforcement"], 4)
        self.assertEqual(counts["licences_with_enforcement_conflicts"], 3)

        alpha = next(
            item for item in index["licensees"]
            if item["company_name"] == "Alpha Gaming Ltd"
        )
        self.assertTrue(alpha["holder_id"].startswith("an-holder-"))
        self.assertEqual(alpha["registry"], "anjouan")
        self.assertEqual(len(alpha["licences"]), 2)
        self.assertEqual(
            alpha["licence_numbers"],
            ["ALSI-202501001-FI1", "ALSI-202504004-FI1"],
        )
        alpha_suspended = alpha["licences"][0]
        self.assertEqual(alpha_suspended["status"], "valid")
        self.assertEqual(alpha_suspended["enforcement_status"], "suspended")
        self.assertEqual(alpha_suspended["effective_status"], "suspended")
        self.assertTrue(alpha_suspended["register_status_conflict"])
        self.assertFalse(alpha_suspended["register_status_overridden"])
        self.assertTrue(alpha_suspended["review_required"])
        self.assertTrue(alpha["review_required"])
        alpha_other = alpha["licences"][1]
        self.assertIsNone(alpha_other["enforcement_status"])
        self.assertEqual(alpha_other["effective_status"], "valid")

        shared = next(
            item for item in index["domains"] if item["domain"] == "shared.example"
        )
        self.assertEqual(shared["holder_count"], 2)
        self.assertTrue(shared["is_multi_holder"])
        self.assertEqual(
            shared["holder_names"],
            ["Beta Holdings SRL", "Gamma White Label Ltd"],
        )
        self.assertTrue(shared["has_whitelabel_licence"])

        white = next(
            item for item in index["domains"] if item["domain"] == "white.example"
        )
        self.assertTrue(white["has_whitelabel_licence"])
        self.assertEqual(len(white["whitelabel_licence_ids"]), 1)

        alpha_bet = next(
            item for item in index["domains"] if item["domain"] == "alpha-bet.com"
        )
        self.assertEqual(alpha_bet["hosts"], ["www.alpha-bet.com"])

        beta_entry = next(
            entry for entry in index["enforcement_entries"]
            if entry["licence_number"] == "ALSI-202502002-FI2"
        )
        self.assertEqual(beta_entry["action"], "revoked")
        self.assertEqual(beta_entry["match_status"], "matched_with_conflicts")
        self.assertEqual(
            beta_entry["matches"][0]["conflicts"], ["register_status_conflict"]
        )
        self.assertTrue(beta_entry["review_required"])
        self.assertFalse(beta_entry["register_status_overridden"])

        gamma_entry = next(
            entry for entry in index["enforcement_entries"]
            if entry["licence_number"] == "ALSI-202503003-FI3"
        )
        self.assertIn("company_name_mismatch", gamma_entry["matches"][0]["conflicts"])
        self.assertIn("licence_type_mismatch", gamma_entry["matches"][0]["conflicts"])
        self.assertIn("domain_mismatch", gamma_entry["matches"][0]["conflicts"])
        self.assertIn("register_status_conflict", gamma_entry["matches"][0]["conflicts"])
        self.assertEqual(
            gamma_entry["matches"][0]["domains_only_in_register"], ["shared.example"]
        )

        delta_entry = next(
            entry for entry in index["enforcement_entries"]
            if entry["licence_number"] == "ALSI-202505005-FI1"
        )
        self.assertEqual(delta_entry["action"], "revoked")
        self.assertEqual(
            delta_entry["matches"][0]["conflicts"], ["effective_after_expiry"]
        )
        delta = next(
            item for item in index["licensees"]
            if item["company_name"] == "Delta No Domain Ltd"
        )
        self.assertEqual(delta["licences"][0]["enforcement_status"], "revoked")
        self.assertEqual(delta["licences"][0]["effective_status"], "revoked")
        self.assertFalse(delta["licences"][0]["register_status_conflict"])
        self.assertEqual(delta["licences"][0]["domains"], [])

        historical = next(
            entry for entry in index["enforcement_entries"]
            if entry["licence_number"] == "ALSI-OLD-1"
        )
        self.assertEqual(historical["match_status"], "unmatched")
        self.assertFalse(historical["review_required"])
        self.assertEqual(historical["matches"], [])

        links = index["licence_domains"]
        self.assertEqual(len(links), 7)
        alpha_link = next(item for item in links if item["domain"] == "alpha-bet.com")
        self.assertTrue(alpha_link["host"] == "www.alpha-bet.com")
        self.assertTrue(alpha_link["licence_id"].startswith("an-licence-"))
        self.assertTrue(validate_anjouan_register(index) == [])

    def test_revoked_entry_on_valid_register_row_is_conflict_but_not_override(self):
        index = self._index()
        beta = next(
            item for item in index["licensees"]
            if item["company_name"] == "Beta Holdings SRL"
        )
        licence = beta["licences"][0]
        self.assertEqual(licence["status"], "valid")
        self.assertEqual(licence["enforcement_status"], "revoked")
        self.assertEqual(licence["effective_status"], "revoked")
        self.assertFalse(licence["register_status_overridden"])
        self.assertIn("register_status_conflict", licence["enforcement_conflicts"])

    def test_canonical_hash_ignores_cosmetic_and_order_changes(self):
        source = parse_anjouan_source_payload(_base_payload())
        first_hash, components = compute_anjouan_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {
            "documents", "license_register", "suspended_licences",
            "revoked_licences",
        })

        cosmetic = _base_payload()
        cosmetic["pages"]["license_register"]["html"] += "\n<!-- wrapper -->"
        cosmetic["pages"]["license_register"]["url"] = "https://example.com/changed"
        cosmetic["pages"]["license_register"]["sha256"] = "f" * 64
        rows = copy.deepcopy(DEFAULT_REGISTER_ROWS)
        rows[0]["domains"] = "www.alpha-bet.com, alpha.com"
        rows = list(reversed(rows))
        cosmetic["pages"]["license_register"]["html"] = _page_html(
            "license_register", rows
        )
        second_hash, second_components = compute_anjouan_content_hash(
            parse_anjouan_source_payload(cosmetic)
        )
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        changed = _base_payload()
        changed_rows = copy.deepcopy(DEFAULT_REGISTER_ROWS)
        changed_rows[0]["status"] = "expired"
        changed["pages"]["license_register"]["html"] = _page_html(
            "license_register", changed_rows
        )
        third_hash, third_components = compute_anjouan_content_hash(
            parse_anjouan_source_payload(changed)
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(
            third_components["license_register"], components["license_register"]
        )
        self.assertEqual(
            third_components["revoked_licences"], components["revoked_licences"]
        )

    def test_render_text_contains_all_sections(self):
        text = render_anjouan_register_text(self._index())
        for marker in (
            "LICENSEES AND LICENCES",
            "DOMAINS",
            "ENFORCEMENT ENTRIES",
            "Alpha Gaming Ltd",
            "ALSI-202501001-FI1",
            "shared.example",
            "SUSPENDED",
            "REVOKED",
            "Failure to participate in ADR",
        ):
            self.assertIn(marker, text)


class AnjouanValidationTests(unittest.TestCase):
    def _index(self):
        return parse_anjouan_register_payload(_base_payload())

    def test_validate_rejects_corrupt_index(self):
        index = self._index()
        index["counts"]["licences"] = 999
        with self.assertRaises(ValidationError) as ctx:
            validate_anjouan_register(index)
        self.assertIn("count_mismatch:licences", str(ctx.exception))

        index = self._index()
        index["licensees"][0]["licences"][0]["register_status_overridden"] = True
        with self.assertRaises(ValidationError) as ctx:
            validate_anjouan_register(index)
        self.assertIn("invalid_register_status_overridden", str(ctx.exception))

        index = self._index()
        index["tables"]["license_register"]["present"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_anjouan_register(index)
        self.assertIn("missing_required_page:license_register", str(ctx.exception))

        index = self._index()
        index["licensees"][0]["licences"][0]["expiry_date"] = "bad-date"
        with self.assertRaises(ValidationError) as ctx:
            validate_anjouan_register(index)
        self.assertIn("invalid_date:licences:", str(ctx.exception))

        index = self._index()
        index["licensees"][0]["licences"][0]["domains"][0]["domain"] = "wrong.example"
        with self.assertRaises(ValidationError) as ctx:
            validate_anjouan_register(index)
        self.assertIn("domain_mismatch:licences:", str(ctx.exception))

        index = self._index()
        index["enforcement_entries"][0]["matches"][0]["licence_id"] = "an-licence-missing"
        with self.assertRaises(ValidationError) as ctx:
            validate_anjouan_register(index)
        self.assertIn("missing_licence_reference:", str(ctx.exception))

        index = self._index()
        index["licence_domains"][0]["domain"] = "orphan.example"
        with self.assertRaises(ValidationError) as ctx:
            validate_anjouan_register(index)
        self.assertIn("domain_link_mismatch:licence_domains:", str(ctx.exception))

    def test_validate_rejects_duplicates_and_drop_ratio(self):
        index = self._index()
        duplicate = copy.deepcopy(index["licensees"][0]["licences"][0])
        index["licensees"][0]["licences"].append(duplicate)
        index["licensees"][0]["licence_ids"].append(duplicate["licence_id"])
        with self.assertRaises(ValidationError) as ctx:
            validate_anjouan_register(index)
        self.assertIn("duplicate_identifier:licences:", str(ctx.exception))

        previous = self._index()
        short = _base_payload(
            register_rows=[DEFAULT_REGISTER_ROWS[0]],
            suspended_rows=[],
            revoked_rows=[],
        )
        current = parse_anjouan_register_payload(short)
        with self.assertRaises(ValidationError) as ctx:
            validate_anjouan_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:licences", str(ctx.exception))

        warnings = validate_anjouan_register(current, previous, max_drop_ratio=0.95)
        self.assertIn("count_decreased:licences:5->1", warnings)


class AnjouanFetchTests(unittest.TestCase):
    def _challenge(self):
        return (
            b"<html><head><title>Just a moment...</title></head>"
            b"<body>Enable JavaScript and cookies to continue</body></html>"
        )

    def test_http_get_maps_429_retry_after_and_challenge_errors(self):
        rate_error = urllib.error.HTTPError(
            LICENSE_REGISTER_URL,
            429,
            "Too Many Requests",
            {"Retry-After": "2.5"},
            io.BytesIO(b""),
        )
        with mock.patch.object(
            anjouan_register.urllib.request,
            "urlopen",
            side_effect=rate_error,
        ):
            with self.assertRaises(anjouan_register._RateLimited) as ctx:
                anjouan_register._http_get_once(LICENSE_REGISTER_URL, timeout=5)
        self.assertEqual(ctx.exception.retry_after, 2.5)

        challenge_error = urllib.error.HTTPError(
            LICENSE_REGISTER_URL,
            403,
            "Forbidden",
            {},
            io.BytesIO(self._challenge()),
        )
        with mock.patch.object(
            anjouan_register.urllib.request,
            "urlopen",
            side_effect=challenge_error,
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                anjouan_register._http_get_once(LICENSE_REGISTER_URL, timeout=5)
        self.assertIn("challenge_detected:http_403", str(ctx.exception))

        server_error = urllib.error.HTTPError(
            LICENSE_REGISTER_URL,
            500,
            "Server Error",
            {},
            io.BytesIO(b"error"),
        )
        with mock.patch.object(
            anjouan_register.urllib.request,
            "urlopen",
            side_effect=server_error,
        ):
            with self.assertRaises(anjouan_register._FetchFailed) as ctx:
                anjouan_register._http_get_once(LICENSE_REGISTER_URL, timeout=5)
        self.assertIn("http_500", str(ctx.exception))

    def test_fetch_page_retries_rate_limit_then_succeeds(self):
        calls = []
        good = _page_html("license_register", DEFAULT_REGISTER_ROWS).encode("utf-8")
        responses = [
            anjouan_register._RateLimited(0.01),
            (good, {"content-type": "text/html; charset=UTF-8"}),
        ]

        def fake_http(url, *, timeout):
            calls.append(url)
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        sleep_calls = []
        with mock.patch.object(
            anjouan_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            anjouan_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            text, headers, raw = anjouan_register._fetch_page_with_retries(
                "license_register", LICENSE_REGISTER_URL, timeout=5, max_retries=2
            )
        self.assertIn("ag-licence-data", text)
        self.assertEqual(raw, good)
        self.assertEqual(headers["content-type"], "text/html; charset=UTF-8")
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleep_calls, [0.01])

        responses[:] = [
            anjouan_register._RateLimited(2.5),
            (good, {"content-type": "text/html"}),
        ]
        sleep_calls.clear()
        with mock.patch.object(
            anjouan_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            anjouan_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            anjouan_register._fetch_page_with_retries(
                "license_register", LICENSE_REGISTER_URL, timeout=5, max_retries=2
            )
        self.assertEqual(sleep_calls, [2.5])

    def test_fetch_page_stops_on_rate_limit_challenge_and_bad_response(self):
        sleep_calls = []
        with mock.patch.object(
            anjouan_register,
            "_http_get_once",
            side_effect=anjouan_register._RateLimited(None),
        ), mock.patch.object(
            anjouan_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SourceUnavailable) as ctx:
                anjouan_register._fetch_page_with_retries(
                    "license_register",
                    LICENSE_REGISTER_URL,
                    timeout=5,
                    max_retries=2,
                )
        self.assertIn("rate_limited:page:license_register", str(ctx.exception))
        self.assertEqual(sleep_calls, [15.0, 30.0])

        with mock.patch.object(
            anjouan_register,
            "_http_get_once",
            return_value=(self._challenge(), {"content-type": "text/html"}),
        ), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SourceUnavailable) as ctx:
                anjouan_register._fetch_page_with_retries(
                    "license_register",
                    LICENSE_REGISTER_URL,
                    timeout=5,
                    max_retries=2,
                )
        self.assertIn("challenge_detected:page:license_register", str(ctx.exception))

        with mock.patch.object(
            anjouan_register,
            "_http_get_once",
            return_value=(b"<html>not expected</html>", {"content-type": "text/html"}),
        ), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SourceUnavailable) as ctx:
                anjouan_register._fetch_page_with_retries(
                    "license_register",
                    LICENSE_REGISTER_URL,
                    timeout=5,
                    max_retries=2,
                )
        self.assertIn("unexpected_response:page:license_register", str(ctx.exception))

        with mock.patch.object(
            anjouan_register,
            "_http_get_once",
            return_value=(b"{}", {"content-type": "application/json"}),
        ), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SourceUnavailable) as ctx:
                anjouan_register._fetch_page_with_retries(
                    "license_register",
                    LICENSE_REGISTER_URL,
                    timeout=5,
                    max_retries=2,
                )
        self.assertIn(
            "unexpected_content_type:page:license_register", str(ctx.exception)
        )

    def test_fetch_payload_requests_register_then_enforcement_pages(self):
        payload = _base_payload()
        calls = []

        def fake_http(url, *, timeout):
            calls.append(url)
            for kind, data in payload["pages"].items():
                if url == data["url"]:
                    return (
                        data["html"].encode("utf-8"),
                        {"content-type": "text/html; charset=UTF-8"},
                    )
            raise AssertionError(f"unexpected url {url}")

        sleep_calls = []
        with mock.patch.object(
            anjouan_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            anjouan_register.time, "sleep", side_effect=sleep_calls.append
        ):
            fetched = fetch_anjouan_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls, [
            LICENSE_REGISTER_URL,
            SUSPENDED_LICENCES_URL,
            REVOKED_LICENCES_URL,
        ])
        self.assertEqual(sleep_calls, [0.5, 0.5])
        self.assertEqual(set(fetched["pages"]), {
            "license_register", "suspended_licences", "revoked_licences",
        })
        self.assertEqual(fetched["source_url"], LICENSE_REGISTER_URL)
        self.assertEqual(len(fetched["requests"]), 3)
        self.assertEqual(len(fetched["pages"]["license_register"]["sha256"]), 64)
        parsed = parse_anjouan_register_payload(fetched)
        self.assertEqual(parsed["counts"]["licences"], 5)
        validate_anjouan_register(parsed)


class AnjouanPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "anjouan"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_json_txt_manifest_and_raw_artifacts(self):
        now = datetime(2026, 12, 25, 14, 45, tzinfo=timezone.utc)
        summary = refresh_anjouan_register(
            output_root=self.root,
            payload=_base_payload(),
            now=now,
            keep_raw=True,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["observation_count"], 1)
        self.assertTrue(Path(summary["files"]["index_json"]).is_file())
        self.assertTrue(Path(summary["files"]["index_txt"]).is_file())
        self.assertTrue(Path(summary["files"]["manifest"]).is_file())

        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], "anjouan_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "anjouan")
        self.assertEqual(latest["source_code"], "AN")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["content_hash_algorithm"], "sha256")
        self.assertEqual(len(latest["content_hash"]), 64)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents", "license_register", "suspended_licences",
            "revoked_licences",
        })
        self.assertEqual(latest["retrieved_at"], "2026-12-25T14:45:00+00:00")
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(latest["counts"]["licences"], 5)
        self.assertEqual(latest["counts"]["enforcement_entries"], 5)
        self.assertEqual(latest["counts"]["domains"], 7)
        self.assertEqual(latest["snapshot_ref"], summary["snapshot_ref"])
        self.assertEqual(latest["source_url"], LICENSE_REGISTER_URL)
        self.assertEqual(latest["suspended_url"], SUSPENDED_LICENCES_URL)
        self.assertEqual(latest["revoked_url"], REVOKED_LICENCES_URL)
        document_urls = [
            meta["url"] for meta in latest["source_documents"].values()
        ]
        for url in (
            LICENSE_REGISTER_URL, SUSPENDED_LICENCES_URL, REVOKED_LICENCES_URL,
        ):
            self.assertIn(url, latest["source_urls"])
            self.assertIn(url, document_urls)
        self.assertTrue(latest["source_documents"]["license_register"]["sha256"])
        self.assertTrue(latest["source_documents"]["suspended_licences"]["data_sha256"])
        self.assertTrue(latest["files"]["raw_dir"])

        raw_dir = self.root / latest["files"]["raw_dir"]
        for kind in ("license_register", "suspended_licences", "revoked_licences"):
            self.assertTrue((raw_dir / "pages" / f"{kind}.html").is_file())
        self.assertTrue((raw_dir / "pages.json").is_file())
        self.assertTrue((raw_dir / "requests.json").is_file())

        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["schema"], "anjouan_register/1")
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["snapshot"]["content_hash"], latest["content_hash"])
        self.assertEqual(index["counts"]["licences"], 5)
        self.assertEqual(index["counts"]["suspended_licences"], 2)
        self.assertEqual(index["counts"]["revoked_licences"], 3)

        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        for marker in (
            "LICENSEES AND LICENCES",
            "DOMAINS",
            "ENFORCEMENT ENTRIES",
            "Alpha Gaming Ltd",
            "ALSI-202501001-FI1",
            "shared.example",
            "SUSPENDED",
            "REVOKED",
        ):
            self.assertIn(marker, text)

        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(run_lines), 1)
        self.assertEqual(json.loads(run_lines[0])["status"], "published")
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_anjouan_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 14, 45, tzinfo=timezone.utc),
        )
        payload = _base_payload()
        payload["pages"]["license_register"]["html"] += "\n<!-- cosmetic -->"
        payload["pages"]["license_register"]["sha256"] = "e" * 64
        payload["pages"]["license_register"]["url"] = "https://example.com/updated"
        payload["pages"]["license_register"]["html"] = _page_html(
            "license_register",
            list(reversed(copy.deepcopy(DEFAULT_REGISTER_ROWS))),
        )
        second = refresh_anjouan_register(
            output_root=self.root,
            payload=payload,
            now=datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["observation_count"], 2)
        self.assertEqual(second["content_hash"], first["content_hash"])
        snapshots = list((self.root / "snapshots").iterdir())
        self.assertEqual(len(snapshots), 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(latest["first_published_at"], "2026-12-25T14:45:00+00:00")
        self.assertEqual(latest["last_observed_at"], "2026-12-25T15:00:00+00:00")
        self.assertEqual(latest["retrieved_at"], "2026-12-25T14:45:00+00:00")
        self.assertEqual(latest["last_run_id"], second["run_id"])
        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [json.loads(line)["status"] for line in run_lines],
            ["published", "unchanged"],
        )

    def test_refresh_changed_content_publishes_new_snapshot_with_changes(self):
        first = refresh_anjouan_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 14, 45, tzinfo=timezone.utc),
        )
        changed = _base_payload(modified="2026-12-26T00:00:00+00:00")
        changed_rows = copy.deepcopy(DEFAULT_REGISTER_ROWS)
        changed_rows[0]["status"] = "expired"
        changed_rows[0]["domains"] = "alpha-new.example, www.alpha-bet.com"
        changed["pages"]["license_register"]["html"] = _page_html(
            "license_register",
            changed_rows,
            modified="2026-12-26T00:00:00+00:00",
        )
        changed_suspended = copy.deepcopy(DEFAULT_SUSPENDED_ROWS)
        changed_suspended.append({
            "company": "Alpha Gaming Ltd",
            "status": "suspended",
            "date": "2026-12-20",
            "number": "ALSI-202504004-FI1",
            "type": "b2c",
            "domains": "alpha2.com",
            "reason": "New suspension",
        })
        changed["pages"]["suspended_licences"]["html"] = _page_html(
            "suspended_licences",
            changed_suspended,
            modified="2026-12-26T00:00:00+00:00",
        )
        second = refresh_anjouan_register(
            output_root=self.root,
            payload=changed,
            now=datetime(2026, 12, 26, 14, 45, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["licence_status_change_count"], 1)
        self.assertEqual(
            changes["licence_status_changes"][0]["to"], "expired"
        )
        self.assertEqual(changes["licence_effective_status_change_count"], 1)
        self.assertEqual(changes["domains_added_count"], 1)
        self.assertEqual(changes["domains_removed_count"], 1)
        self.assertEqual(changes["enforcement_entries_added_count"], 1)
        self.assertEqual(
            changes["enforcement_entries_added"][0]["licence_number"],
            "ALSI-202504004-FI1",
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["first_published_at"], "2026-12-25T14:45:00+00:00")
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])
        index = json.loads(
            Path(second["files"]["index_json"]).read_text(encoding="utf-8")
        )
        alpha = next(
            item for item in index["licensees"]
            if item["company_name"] == "Alpha Gaming Ltd"
        )
        self.assertEqual(alpha["licences"][1]["effective_status"], "suspended")

    def test_validation_failure_leaves_previous_snapshot_intact(self):
        first = refresh_anjouan_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 14, 45, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        smaller = _base_payload(
            register_rows=[DEFAULT_REGISTER_ROWS[0]],
            suspended_rows=[],
            revoked_rows=[],
        )
        with self.assertRaises(ValidationError) as ctx:
            refresh_anjouan_register(
                output_root=self.root,
                payload=smaller,
                now=datetime(2026, 12, 26, 14, 45, tzinfo=timezone.utc),
                max_drop_ratio=0.2,
            )
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertFalse((self.root / ".staging").exists())
        failed_files = list((self.root / "failed").glob("*.json"))
        self.assertEqual(len(failed_files), 1)
        failed = json.loads(failed_files[0].read_text(encoding="utf-8"))
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["previous_snapshot"], first["snapshot_id"])

    def test_parse_failure_leaves_previous_snapshot_intact(self):
        refresh_anjouan_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 14, 45, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        broken = _base_payload()
        broken["pages"].pop("suspended_licences")
        with self.assertRaises(ValidationError) as ctx:
            refresh_anjouan_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 26, 14, 45, tzinfo=timezone.utc),
            )
        self.assertIn("missing_page:suspended_licences", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(len(list((self.root / "failed").glob("*.json"))), 1)

    def test_fetch_failure_keeps_latest_snapshot(self):
        first = refresh_anjouan_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 14, 45, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        def failing_fetcher():
            raise SourceUnavailable("challenge_detected:page:suspended_licences")

        with self.assertRaises(SourceUnavailable):
            refresh_anjouan_register(
                output_root=self.root,
                fetcher=failing_fetcher,
                now=datetime(2026, 12, 26, 14, 45, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(first["status"], "published")
        failed = json.loads(
            next((self.root / "failed").glob("*.json")).read_text(encoding="utf-8")
        )
        self.assertEqual(
            failed["reason"], "challenge_detected:page:suspended_licences"
        )

    def test_fetcher_mode_and_cli_payload_path(self):
        payload = _base_payload()
        summary = refresh_anjouan_register(
            output_root=self.root,
            fetcher=lambda: payload,
            now=datetime(2026, 12, 25, 14, 45, tzinfo=timezone.utc),
        )
        self.assertEqual(summary["status"], "published")
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["fetch_mode"], "fetcher")

        payload_path = Path(self.tmp.name) / "payload.json"
        payload_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        other_root = Path(self.tmp.name) / "anjouan-cli"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([
                "--output-root", str(other_root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 0)
        output = json.loads(stdout.getvalue())
        self.assertEqual(output["status"], "published")
        self.assertTrue((other_root / "latest.json").is_file())
        self.assertEqual(output["counts"]["licences"], 5)

        broken = _base_payload()
        broken["pages"].pop("revoked_licences")
        broken_path = Path(self.tmp.name) / "broken.json"
        broken_path.write_text(
            json.dumps(broken, ensure_ascii=False), encoding="utf-8"
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main([
                "--output-root", str(other_root),
                "--payload-path", str(broken_path),
            ])
        self.assertEqual(code, 1)
        error = json.loads(stderr.getvalue())
        self.assertEqual(error["status"], "failed")
        self.assertIn("missing_page:revoked_licences", error["reason"])


class AnjouanAdapterTests(unittest.TestCase):
    def test_adapter_reports_suspended_register_match_and_enforcement_only_revocation(self):
        register_html = _page_html("license_register", DEFAULT_REGISTER_ROWS)
        suspended_html = _page_html("suspended_licences", DEFAULT_SUSPENDED_ROWS)
        revoked_rows = [
            {
                "company": "Former Operator Ltd",
                "status": "revoked",
                "date": "2026-06-09",
                "number": "ALSI-OLD-2",
                "type": "b2c",
                "domains": "revoked-only.example",
                "reason": "Fraud",
            }
        ]
        revoked_html = _page_html("revoked_licences", revoked_rows)

        suspended = AnjouanAdapter().collect(
            "alpha.com",
            [],
            html=register_html,
            suspended_html=suspended_html,
            revoked_html=revoked_html,
        )
        self.assertEqual(suspended["status"], "completed")
        self.assertEqual(suspended["record_count"], 1)
        record = suspended["records"][0]
        self.assertEqual(record["license_number"], "ALSI-202501001-FI1")
        self.assertEqual(record["status"], "suspended")
        self.assertTrue(record["review_required"])
        self.assertEqual(
            record["metadata"]["register_status"], "valid"
        )
        self.assertEqual(
            record["metadata"]["enforcement_entries"][0]["action"], "suspended"
        )
        self.assertEqual(record["metadata"]["effective_status"], "suspended")
        self.assertIn("alpha-bet.com", record["domains"])

        revoked = AnjouanAdapter().collect(
            "revoked-only.example",
            [],
            html=register_html,
            suspended_html=suspended_html,
            revoked_html=revoked_html,
        )
        self.assertEqual(revoked["status"], "completed")
        self.assertEqual(revoked["record_count"], 1)
        entry = revoked["records"][0]
        self.assertEqual(entry["holder_name"], "Former Operator Ltd")
        self.assertEqual(entry["license_number"], "ALSI-OLD-2")
        self.assertEqual(entry["status"], "revoked")
        self.assertEqual(entry["source_url"], REVOKED_LICENCES_URL)
        self.assertTrue(entry["metadata"]["enforcement_only"])
        self.assertEqual(entry["metadata"]["reason"], "Fraud")


if __name__ == "__main__":
    unittest.main()
