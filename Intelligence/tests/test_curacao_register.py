"""Tests for the full Curaçao Gaming Authority register scraper."""
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import curacao_register
from Intelligence.regulatory.curacao_register import (
    PARSER_VERSION,
    SourceUnavailable,
    ValidationError,
    build_curacao_index,
    compute_curacao_changes,
    compute_curacao_content_hash,
    discover_curacao_pdf_links,
    main,
    parse_curacao_certificates_text,
    parse_curacao_enforcement_text,
    parse_curacao_land_based_text,
    parse_curacao_online_gaming_text,
    parse_curacao_register_payload,
    parse_curacao_source_payload,
    refresh_curacao_register,
    render_curacao_register_text,
    validate_curacao_register,
)

PAGE_URL = "https://www.cga.cw/en/133i348441001"
OGL_URL = (
    "https://gamingcontrol.spin-cdn.com/media/license_registry/"
    "20261223_20261223_ogl_registry.pdf"
)
ENF_URL = (
    "https://gamingcontrol.spin-cdn.com/media/license_registry/"
    "20261112_20261112_enforcement_register.pdf"
)
LAND_URL = (
    "https://gamingcontrol.spin-cdn.com/media/license_registry/"
    "20261112_11122026_land_based_casino_registry.pdf"
)
CERT_URL = (
    "https://gamingcontrol.spin-cdn.com/media/license_registry/"
    "20260831_20260831_list_of_certificates_holder_acc_art_517_lok.pdf"
)


def _register_page_html():
    return f"""<!doctype html>
<html><body>
<h1>License register</h1>
<a href="{LAND_URL}">Landbased casinos</a>
<a href="{OGL_URL}">Online gaming licenses</a>
<a href="{CERT_URL}">Certificates</a>
<a href="{ENF_URL}">Enforcement register</a>
<a href="https://example.com/other.pdf">Other document</a>
</body></html>"""


def _online_text(rows=None, *, updated="December 23, 2026", pages=1):
    rows = rows if rows is not None else [
        (
            "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
            "24-Sep-25 24-Mar-26 Assessment in progress"
        ),
        (
            "2 OGL/2024/001/0002 Beta Gaming N.V. B2B 654321 "
            "16-Dec-26 16-Jun-27"
        ),
        (
            "3 OGL/2024/001/0003 Gamma Gaming N.V. B2C 777777 "
            "24-Mar-26 Revoked as of November 5, 2026 at the request of the operator"
        ),
        (
            "4 OGL/2024/001/0004 Delta Gaming N.V. B2C 888888 "
            "24-Mar-26 Expired. Re-evaluating in administrative appeal."
        ),
        (
            "5 OGL/2024/001/0005 Epsilon Gaming N.V. B2C 999999 "
            "24-Mar-26 Reoked as of December 1, 2026"
        ),
        (
            "6 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
            "24-Mar-26 Indefinite"
        ),
    ]
    lines = [
        "Curaçao Gaming Authority - Online Gaming License Registry",
        "Licenses Granted under the New Online Gaming Policy (Effective November 15, 2023)",
        "# License number Licensee Company type Company registration number Issued Expires Status license",
    ]
    for page in range(1, pages + 1):
        if page > 1:
            lines.extend([
                "===PAGE===",
                "Curaçao Gaming Authority - Online Gaming License Registry",
                "# License number Licensee Company type Company registration number Issued Expires Status license",
            ])
        if page == 1:
            lines.extend(rows)
        lines.append(
            f"Last updated {updated} Page {page} of {pages}"
        )
    return "\n".join(lines) + "\n"


def _enforcement_text(rows=None, *, updated="November 12, 2026", pages=1):
    rows = rows if rows is not None else [
        (
            "1. OGL/2024/001/0003 Gamma Gaming N.V. 777777 "
            "November 5, 2026 Revoked"
        ),
        (
            "2. OGL/2024/001/0001 Alpha Gaming N.V. 123456 "
            "November 25 ,2025 Revoked"
        ),
        (
            "3. OGL/2024/999/0001 Bellona N.V. 120860 "
            "June 25, 2025 Not extended by the CGA"
        ),
    ]
    lines = [
        "Enforcement Register",
        "License number Licensee Company registration",
        "number Effective From Status",
    ]
    for page in range(1, pages + 1):
        if page > 1:
            lines.extend([
                "===PAGE===",
                "Enforcement Register",
                "License number Licensee Company registration",
                "number Effective From Status",
            ])
        if page == 1:
            lines.extend(rows)
        lines.append(f"Last updated {updated} Page {page} of {pages}")
    return "\n".join(lines) + "\n"


def _land_based_text(rows=None, *, updated="November 12, 2026"):
    rows = rows if rows is not None else [
        (
            "       CV/001/2026              PB Hotel Operating         PB Casino Operating           "
            "Sunscape Curaçao Resort,            Princess Casino             May 14, 2026                "
            "May 14, 2029\n"
            "                                N.V.                       N.V.                          "
            "Spa & Casino\n"
        ),
        (
            "       CV/002/01/2022           San Marco N.V.             Curaçao Downtown              "
            "San Marco Hotel & Casino            Curaçao Downtown            December 7, 2022            "
            "December 7, 2025            Assessment in\n"
            "                                                           Casino N.V.                   "
            "                                    Casino                                              "
            "                                progress\n"
        ),
    ]
    return (
        "          Curaçao Gaming Authority – Land - Based Casinos License Registry\n\n"
        "        Licensee number         Licensee                   Casino - Operator             "
        "Hotel name                          Casino Name                 Issued                      "
        "Expires                     Status\n"
        + "".join(rows)
        + f"\n                   Last updated {updated}\n"
    )


def _certificates_text(rows=None, *, updated="August 31, 2026"):
    rows = rows if rows is not None else [
        (
            "                        1.   CGA/TSL/2026/     05       Gaming Associates Europe LTD       "
            "                 Test Labs                    May 27,2026                May 27, 2029\n"
        ),
        (
            "                        2.   CGA/  ADR/2025/04          Resolvo Curaçao N.V                "
            "                 Alternative Dispute          January 16, 2026           January 16, 2029\n"
            "                                                                                                            "
            "Resolution\n"
        ),
        (
            "                        3.   CGA/ADR/2025/      06      ADR Curaçao B.V.                   "
            "                 Alternative Dispute          January 16, 2026           January 16, 2029\n"
            "                                                                                                            "
            "Resolution\n"
        ),
    ]
    return (
        "                  List of Certificate Holders according to article 5.17 of "
        "the National Ordinance on Games of Chance (LOK)\n\n"
        "                             Certificate number         Certificate holder                  "
        "Purpose:                     Effective From:            Expires on:\n"
        + "".join(rows)
        + f"\n                                                                                                                                                                            "
        f"Last updated {updated}\n"
    )


def _base_payload():
    return {
        "register_page_url": PAGE_URL,
        "register_page": _register_page_html(),
        "pdf_links": {
            "online_gaming": OGL_URL,
            "enforcement": ENF_URL,
            "land_based": LAND_URL,
            "certificates": CERT_URL,
        },
        "documents": {
            "online_gaming": {
                "url": OGL_URL,
                "text": _online_text(),
                "sha256": "a" * 64,
                "page_count": 1,
            },
            "enforcement": {
                "url": ENF_URL,
                "text": _enforcement_text(),
                "sha256": "b" * 64,
                "page_count": 1,
            },
            "land_based": {
                "url": LAND_URL,
                "text": _land_based_text(),
                "sha256": "c" * 64,
                "page_count": 1,
            },
            "certificates": {
                "url": CERT_URL,
                "text": _certificates_text(),
                "sha256": "d" * 64,
                "page_count": 1,
            },
        },
    }


class CuracaoRegisterParsingTests(unittest.TestCase):
    def test_parse_online_gaming_preserves_status_wording_and_duplicate_rows(self):
        parsed = parse_curacao_online_gaming_text(_online_text())
        self.assertEqual(parsed["source_updated_date"], "2026-12-23")
        self.assertEqual(parsed["source_updated_text"], "December 23, 2026")
        self.assertEqual(parsed["page_count"], 1)
        rows = parsed["rows"]
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[0]["licence_number"], "OGL/2024/001/0001")
        self.assertEqual(rows[0]["status_text"], "Assessment in progress")
        self.assertEqual(rows[0]["status"], "assessment_in_progress")
        self.assertEqual(rows[0]["issued_date"], "2025-09-24")
        self.assertEqual(rows[0]["expires_date"], "2026-03-24")
        self.assertEqual(rows[1]["status_text"], "")
        self.assertEqual(rows[1]["status"], "unspecified")
        self.assertEqual(rows[2]["status"], "revoked")
        self.assertEqual(rows[2]["status_effective_date"], "2026-11-05")
        self.assertIn("at the request of the operator", rows[2]["status_text"])
        self.assertIsNone(rows[2]["expires_date"])
        self.assertEqual(rows[3]["status"], "expired_under_administrative_appeal")
        self.assertEqual(rows[4]["status"], "revoked")
        self.assertEqual(rows[4]["status_effective_date"], "2026-12-01")
        # Duplicate licence rows are preserved rather than collapsed.
        self.assertEqual(rows[5]["licence_number"], "OGL/2024/001/0001")
        self.assertEqual(rows[5]["status_text"], "Indefinite")
        self.assertEqual(rows[5]["issued_date"], "2026-03-24")

    def test_parse_online_gaming_handles_multipage_headers_and_footers(self):
        text = _online_text(pages=2)
        lines = text.splitlines()
        # Move the last row onto page 2 to exercise repeated headers/footers.
        row = lines.pop(8)
        footer_index = lines.index("Last updated December 23, 2026 Page 1 of 2")
        lines.insert(footer_index + 4, row)
        parsed = parse_curacao_online_gaming_text("\n".join(lines))
        self.assertEqual(parsed["page_count"], 2)
        self.assertEqual(len(parsed["rows"]), 6)

    def test_parse_online_gaming_rejects_malformed_and_incomplete_input(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_online_gaming_text("")
        self.assertIn("empty_text", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_online_gaming_text(
                "no headers\nLast updated December 23, 2026 Page 1 of 1\n"
            )
        self.assertIn("missing_headers:online_gaming", str(ctx.exception))

        bad = _online_text().replace(
            "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456",
            "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C notanumber",
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_online_gaming_text(bad)
        self.assertIn("malformed_online_row:1", str(ctx.exception))

        skipped = _online_text().replace("2 OGL/2024/001/0002", "3 OGL/2024/001/0002")
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_online_gaming_text(skipped)
        self.assertIn("non_sequential_row_index", str(ctx.exception))

        missing_updated = _online_text().replace(
            "Last updated December 23, 2026 Page 1 of 1", ""
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_online_gaming_text(missing_updated)
        self.assertIn("missing_last_updated:online_gaming", str(ctx.exception))

        incomplete = _online_text(pages=2).replace(
            "Last updated December 23, 2026 Page 2 of 2", ""
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_online_gaming_text(incomplete)
        self.assertIn("incomplete_pagination:online_gaming", str(ctx.exception))

    def test_parse_enforcement_preserves_wrapped_status_and_date_typos(self):
        parsed = parse_curacao_enforcement_text(_enforcement_text())
        self.assertEqual(parsed["source_updated_date"], "2026-11-12")
        self.assertEqual(parsed["page_count"], 1)
        entries = parsed["entries"]
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["licence_number"], "OGL/2024/001/0003")
        self.assertEqual(entries[0]["effective_from_date"], "2026-11-05")
        self.assertEqual(entries[0]["status"], "revoked")
        self.assertEqual(entries[1]["effective_from_date"], "2025-11-25")
        self.assertEqual(entries[1]["effective_from_text"], "November 25 ,2025")
        self.assertEqual(entries[2]["status"], "not_extended")
        self.assertEqual(entries[2]["status_text"], "Not extended by the CGA")

        wrapped = _enforcement_text().replace(
            "2. OGL/2024/001/0001 Alpha Gaming N.V. 123456 "
            "November 25 ,2025 Revoked",
            "2. OGL/2024/001/0001 Alpha Gaming N.V. 123456 "
            "November 25 ,2025 Not extended by the\nCGA",
        )
        parsed_wrapped = parse_curacao_enforcement_text(wrapped)
        self.assertEqual(
            parsed_wrapped["entries"][1]["status_text"], "Not extended by the CGA"
        )
        self.assertEqual(parsed_wrapped["entries"][1]["status"], "not_extended")

    def test_parse_enforcement_rejects_malformed_input(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_enforcement_text(
                "Enforcement Register\nLast updated November 12, 2026 Page 1 of 1\n"
            )
        self.assertIn("missing_headers:enforcement", str(ctx.exception))

        bad = _enforcement_text().replace("November 5, 2026 Revoked", "Revoked")
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_enforcement_text(bad)
        self.assertIn("malformed_enforcement_row:1", str(ctx.exception))

        skipped = _enforcement_text().replace(
            "2. OGL/2024/001/0001", "3. OGL/2024/001/0001"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_enforcement_text(skipped)
        self.assertIn("non_sequential_row_index:enforcement", str(ctx.exception))

    def test_parse_land_based_layout_assigns_wrapped_cells_to_columns(self):
        parsed = parse_curacao_land_based_text(_land_based_text())
        self.assertEqual(parsed["source_updated_date"], "2026-11-12")
        rows = parsed["rows"]
        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first["licence_number"], "CV/001/2026")
        self.assertEqual(first["licensee_name"], "PB Hotel Operating N.V.")
        self.assertEqual(first["casino_operator"], "PB Casino Operating N.V.")
        self.assertEqual(
            first["hotel_name"], "Sunscape Curaçao Resort, Spa & Casino"
        )
        self.assertEqual(first["casino_name"], "Princess Casino")
        self.assertEqual(first["issued_date"], "2026-05-14")
        self.assertEqual(first["expires_date"], "2029-05-14")
        self.assertEqual(first["status_text"], "")
        self.assertEqual(first["status"], "unspecified")
        self.assertEqual(first["domains"], [])
        self.assertIn("separate_certificate_evidence", first["domain_status"])
        second = rows[1]
        self.assertEqual(second["licence_number"], "CV/002/01/2022")
        self.assertEqual(second["casino_operator"], "Curaçao Downtown Casino N.V.")
        self.assertEqual(second["casino_name"], "Curaçao Downtown Casino")
        self.assertEqual(second["status_text"], "Assessment in progress")
        self.assertEqual(second["status"], "assessment_in_progress")

    def test_parse_land_based_rejects_missing_headers_and_bad_rows(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_land_based_text("Last updated November 12, 2026\n")
        self.assertIn("missing_headers:land_based", str(ctx.exception))

        bad = _land_based_text().replace("CV/001/2026", "BAD/001/2026")
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_land_based_text(bad)
        self.assertIn("unexpected_line:land_based", str(ctx.exception))

        bad_date = _land_based_text().replace("May 14, 2026", "14/05/2026")
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_land_based_text(bad_date)
        self.assertIn("invalid_date:land_based:1:issued", str(ctx.exception))

    def test_parse_certificates_handles_split_numbers_wrapped_cells_and_masking(self):
        parsed = parse_curacao_certificates_text(_certificates_text())
        self.assertEqual(parsed["source_updated_date"], "2026-08-31")
        rows = parsed["rows"]
        self.assertEqual(len(rows), 3)
        first = rows[0]
        self.assertEqual(first["certificate_number"], "CGA/TSL/2026/05")
        self.assertEqual(first["certificate_holder"], "Gaming Associates Europe LTD")
        self.assertEqual(first["purpose_text"], "Test Labs")
        self.assertEqual(first["purpose"], "test_labs")
        self.assertEqual(first["effective_from_date"], "2026-05-27")
        self.assertEqual(first["expires_on_date"], "2029-05-27")
        self.assertIs(first["domain_evidence"], False)
        second = rows[1]
        self.assertEqual(second["certificate_number"], "CGA/ADR/2025/04")
        self.assertEqual(second["certificate_holder"], "Resolvo Curaçao N.V")
        self.assertEqual(second["purpose_text"], "Alternative Dispute Resolution")
        self.assertEqual(second["purpose"], "alternative_dispute_resolution")
        third = rows[2]
        self.assertEqual(third["certificate_number"], "CGA/ADR/2025/06")
        self.assertEqual(third["certificate_holder"], "ADR Curaçao B.V.")

    def test_parse_certificates_rejects_malformed_input(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_certificates_text("Last updated August 31, 2026\n")
        self.assertIn("missing_headers:certificates", str(ctx.exception))

        bad = _certificates_text().replace("CGA/TSL/2026/     05", "BAD/TSL/2026/05")
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_certificates_text(bad)
        self.assertIn("invalid_certificate_number", str(ctx.exception))

        skipped = _certificates_text().replace(
            "2.   CGA/  ADR/2025/04", "4.   CGA/  ADR/2025/04"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_certificates_text(skipped)
        self.assertIn("non_sequential_row_index:certificates", str(ctx.exception))

    def test_discover_pdf_links_maps_labels_and_filenames(self):
        links = discover_curacao_pdf_links(_register_page_html())
        self.assertEqual(links, {
            "land_based": LAND_URL,
            "online_gaming": OGL_URL,
            "certificates": CERT_URL,
            "enforcement": ENF_URL,
        })
        relative = discover_curacao_pdf_links(
            '<a href="/media/20260101_ogl_registry.pdf">Online gaming licenses</a>'
            '<a href="/media/enforcement_register.pdf">Enforcement register</a>',
            base_url=PAGE_URL,
        )
        self.assertEqual(
            relative["online_gaming"],
            "https://www.cga.cw/media/20260101_ogl_registry.pdf",
        )
        self.assertEqual(
            relative["enforcement"],
            "https://www.cga.cw/media/enforcement_register.pdf",
        )
        with self.assertRaises(ValidationError) as ctx:
            discover_curacao_pdf_links("")
        self.assertIn("invalid_register_page", str(ctx.exception))

    def test_parse_source_payload_requires_online_and_enforcement_documents(self):
        payload = _base_payload()
        payload["documents"].pop("online_gaming")
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_source_payload(payload)
        self.assertIn("missing_document:online_gaming", str(ctx.exception))

        payload = _base_payload()
        payload["documents"].pop("enforcement")
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_source_payload(payload)
        self.assertIn("missing_document:enforcement", str(ctx.exception))

        payload = _base_payload()
        payload["documents"].pop("land_based")
        payload["documents"].pop("certificates")
        source = parse_curacao_source_payload(payload)
        self.assertEqual(source["warnings"], [
            "optional_document_missing:certificates",
            "optional_document_missing:land_based",
        ])
        index = build_curacao_index(source)
        self.assertEqual(index["counts"]["land_based_licences"], 0)
        self.assertEqual(index["counts"]["certificate_holders"], 0)
        self.assertFalse(index["tables"]["land_based"]["present"])
        self.assertFalse(index["tables"]["certificates"]["present"])
        self.assertEqual(validate_curacao_register(index), [])

    def test_parse_source_payload_discovers_links_from_register_page(self):
        payload = _base_payload()
        payload.pop("pdf_links")
        source = parse_curacao_source_payload(payload)
        self.assertEqual(source["documents"]["online_gaming"]["url"], OGL_URL)
        self.assertEqual(source["documents"]["enforcement"]["url"], ENF_URL)
        self.assertEqual(source["documents"]["land_based"]["url"], LAND_URL)
        self.assertEqual(source["documents"]["certificates"]["url"], CERT_URL)

    def test_parse_source_payload_rejects_page_count_mismatch(self):
        payload = _base_payload()
        payload["documents"]["online_gaming"]["page_count"] = 2
        with self.assertRaises(ValidationError) as ctx:
            parse_curacao_source_payload(payload)
        self.assertIn("page_count_mismatch:online_gaming", str(ctx.exception))


class CuracaoRegisterMatchingAndHashTests(unittest.TestCase):
    def test_enforcement_matches_by_explicit_licence_and_flags_conflicts(self):
        index = parse_curacao_register_payload(_base_payload())
        self.assertEqual(index["counts"]["online_gaming_rows"], 6)
        self.assertEqual(index["counts"]["online_gaming_licensees"], 5)
        self.assertEqual(index["counts"]["online_gaming_unique_licences"], 5)
        self.assertEqual(index["counts"]["enforcement_entries"], 3)
        self.assertEqual(index["counts"]["matched_enforcement_entries"], 2)
        self.assertEqual(index["counts"]["unmatched_enforcement_entries"], 1)
        self.assertEqual(index["counts"]["enforcement_entries_with_conflicts"], 1)
        self.assertEqual(index["counts"]["domains"], 0)
        self.assertEqual(index["domain_linking"]["domains_published"], False)
        self.assertEqual(
            index["domain_linking"]["required_evidence"],
            "separate_certificate_evidence",
        )
        self.assertEqual(index["warnings"], [])

        entries = index["enforcement_entries"]
        gamma_match = entries[0]
        self.assertEqual(gamma_match["match_status"], "matched")
        self.assertFalse(gamma_match["review_required"])
        self.assertEqual(len(gamma_match["matches"]), 1)
        self.assertEqual(gamma_match["matches"][0]["register"], "online_gaming")
        self.assertEqual(gamma_match["matches"][0]["row_index"], 3)
        self.assertEqual(
            gamma_match["matches"][0]["match_basis"],
            ["licence_number", "company_registration_number"],
        )
        self.assertEqual(gamma_match["matches"][0]["conflicts"], [])
        self.assertFalse(gamma_match["register_status_overridden"])

        alpha_entry = entries[1]
        self.assertEqual(alpha_entry["match_status"], "matched_with_conflicts")
        self.assertTrue(alpha_entry["review_required"])
        self.assertEqual(len(alpha_entry["matches"]), 2)
        for match in alpha_entry["matches"]:
            self.assertIn("status_conflict", match["conflicts"])
            self.assertIn("licence_number", match["match_basis"])
            self.assertIn("company_registration_number", match["match_basis"])
        self.assertEqual(entries[2]["match_status"], "unmatched")
        self.assertEqual(entries[2]["matches"], [])

        alpha = next(
            licensee for licensee in index["licensees"]
            if licensee["company_registration_number"] == "123456"
        )
        self.assertEqual(len(alpha["licences"]), 2)
        self.assertEqual(alpha["domains"], [])
        self.assertIn("separate_certificate_evidence", alpha["domain_status"])
        # Register status is preserved verbatim and never overridden by enforcement.
        self.assertEqual(alpha["licences"][0]["status"], "assessment_in_progress")
        self.assertEqual(alpha["licences"][1]["status"], "indefinite")
        self.assertEqual(len(alpha["licences"][0]["enforcement_matches"]), 1)
        self.assertEqual(
            alpha["licences"][0]["enforcement_matches"][0]["conflicts"],
            ["status_conflict"],
        )

    def test_enforcement_registration_fallback_flags_licence_and_name_conflicts(self):
        payload = _base_payload()
        payload["documents"]["enforcement"]["text"] = _enforcement_text([
            (
                "1. OGL/2024/999/9999 Different Name N.V. 123456 "
                "November 25, 2025 Revoked"
            )
        ])
        index = parse_curacao_register_payload(payload)
        entry = index["enforcement_entries"][0]
        self.assertEqual(entry["match_status"], "matched_with_conflicts")
        self.assertEqual(len(entry["matches"]), 2)
        for match in entry["matches"]:
            self.assertEqual(match["match_basis"], ["company_registration_number"])
            self.assertIn("licence_number_mismatch", match["conflicts"])
            self.assertIn("licensee_name_mismatch", match["conflicts"])
            self.assertIn("status_conflict", match["conflicts"])

    def test_enforcement_flags_effective_date_conflicts_and_period_bounds(self):
        payload = _base_payload()
        payload["documents"]["online_gaming"]["text"] = _online_text([
            (
                "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
                "24-Sep-25 24-Mar-26 Revoked as of November 5, 2026"
            )
        ])
        payload["documents"]["enforcement"]["text"] = _enforcement_text([
            (
                "1. OGL/2024/001/0001 Alpha Gaming N.V. 123456 "
                "November 6, 2026 Revoked"
            )
        ])
        index = parse_curacao_register_payload(payload)
        match = index["enforcement_entries"][0]["matches"][0]
        self.assertIn("effective_date_mismatch", match["conflicts"])
        self.assertIn("effective_after_expiry", match["conflicts"])

        payload["documents"]["enforcement"]["text"] = _enforcement_text([
            (
                "1. OGL/2024/001/0001 Alpha Gaming N.V. 123456 "
                "September 1, 2025 Revoked"
            )
        ])
        index = parse_curacao_register_payload(payload)
        match = index["enforcement_entries"][0]["matches"][0]
        self.assertIn("effective_before_issued", match["conflicts"])
        self.assertIn("effective_date_mismatch", match["conflicts"])

    def test_enforcement_matches_land_based_by_licence_number(self):
        payload = _base_payload()
        payload["documents"]["enforcement"]["text"] = _enforcement_text([
            (
                "1. CV/001/2026 PB Hotel Operating N.V. 123456 "
                "May 14, 2026 Revoked"
            )
        ])
        index = parse_curacao_register_payload(payload)
        entry = index["enforcement_entries"][0]
        self.assertEqual(entry["match_status"], "matched_with_conflicts")
        self.assertEqual(entry["matches"][0]["register"], "land_based")
        self.assertEqual(entry["matches"][0]["row_index"], 1)
        self.assertIn("status_conflict", entry["matches"][0]["conflicts"])
        land_row = index["land_based_licences"][0]
        self.assertEqual(len(land_row["enforcement_matches"]), 1)
        self.assertEqual(land_row["status"], "unspecified")

    def test_canonical_hash_covers_parsed_content_and_document_dates(self):
        source = parse_curacao_source_payload(_base_payload())
        hash_one, components = compute_curacao_content_hash(source)
        self.assertEqual(len(hash_one), 64)
        self.assertEqual(set(components), {
            "documents",
            "online_gaming",
            "enforcement",
            "land_based",
            "certificates",
        })

        payload = _base_payload()
        payload["documents"]["online_gaming"]["sha256"] = "f" * 64
        payload["documents"]["online_gaming"]["url"] = "https://example.com/new.pdf"
        source_two = parse_curacao_source_payload(payload)
        hash_two, _ = compute_curacao_content_hash(source_two)
        self.assertEqual(hash_two, hash_one)

        payload = _base_payload()
        payload["documents"]["online_gaming"]["text"] = _online_text(
            updated="December 24, 2026"
        )
        source_three = parse_curacao_source_payload(payload)
        hash_three, components_three = compute_curacao_content_hash(source_three)
        self.assertNotEqual(hash_three, hash_one)
        self.assertNotEqual(components_three["documents"], components["documents"])
        self.assertEqual(
            components_three["online_gaming"], components["online_gaming"]
        )

        payload = _base_payload()
        payload["documents"]["online_gaming"]["text"] = _online_text([
            (
                "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
                "24-Sep-25 24-Mar-26 Indefinite"
            )
        ])
        source_four = parse_curacao_source_payload(payload)
        hash_four, components_four = compute_curacao_content_hash(source_four)
        self.assertNotEqual(hash_four, hash_one)
        self.assertNotEqual(
            components_four["online_gaming"], components["online_gaming"]
        )

    def test_validation_rejects_domains_count_mismatches_and_missing_tables(self):
        index = parse_curacao_register_payload(_base_payload())
        self.assertEqual(validate_curacao_register(index), [])

        with_domain = json.loads(json.dumps(index))
        with_domain["licensees"][0]["domains"] = ["example.com"]
        with self.assertRaises(ValidationError) as ctx:
            validate_curacao_register(with_domain)
        self.assertIn("unexpected_domains_in_register", str(ctx.exception))

        bad_count = json.loads(json.dumps(index))
        bad_count["counts"]["online_gaming_rows"] = 999
        with self.assertRaises(ValidationError) as ctx:
            validate_curacao_register(bad_count)
        self.assertIn("count_mismatch:online_gaming_rows", str(ctx.exception))

        missing_table = json.loads(json.dumps(index))
        missing_table["tables"]["enforcement"]["present"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_curacao_register(missing_table)
        self.assertIn("missing_required_document:enforcement", str(ctx.exception))

        bad_domain_meta = json.loads(json.dumps(index))
        bad_domain_meta["domain_linking"]["domains_published"] = True
        with self.assertRaises(ValidationError) as ctx:
            validate_curacao_register(bad_domain_meta)
        self.assertIn("invalid_domain_linking_metadata", str(ctx.exception))

    def test_validation_drop_ratio_and_decrease_warnings(self):
        previous = parse_curacao_register_payload(_base_payload())
        smaller_payload = _base_payload()
        smaller_payload["documents"]["online_gaming"]["text"] = _online_text([
            (
                "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
                "24-Sep-25 24-Mar-26 Assessment in progress"
            ),
            (
                "2 OGL/2024/001/0002 Beta Gaming N.V. B2B 654321 "
                "16-Dec-26 16-Jun-27"
            ),
            (
                "3 OGL/2024/001/0003 Gamma Gaming N.V. B2C 777777 "
                "24-Mar-26 Revoked as of November 5, 2026 at the request of the operator"
            ),
            (
                "4 OGL/2024/001/0004 Delta Gaming N.V. B2C 888888 "
                "24-Mar-26 Expired. Re-evaluating in administrative appeal."
            ),
            (
                "5 OGL/2024/001/0005 Epsilon Gaming N.V. B2C 999999 "
                "24-Mar-26 Reoked as of December 1, 2026"
            ),
        ])
        smaller = parse_curacao_register_payload(smaller_payload)
        warnings = validate_curacao_register(smaller, previous, max_drop_ratio=0.2)
        self.assertIn("count_decreased:online_gaming_rows:6->5", warnings)

        tiny_payload = _base_payload()
        tiny_payload["documents"]["online_gaming"]["text"] = _online_text([
            (
                "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
                "24-Sep-25 24-Mar-26 Assessment in progress"
            )
        ])
        tiny = parse_curacao_register_payload(tiny_payload)
        with self.assertRaises(ValidationError) as ctx:
            validate_curacao_register(tiny, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:online_gaming_rows", str(ctx.exception))

    def test_changes_between_snapshots_cover_all_document_types(self):
        previous = parse_curacao_register_payload(_base_payload())
        changed_payload = _base_payload()
        changed_payload["documents"]["online_gaming"]["text"] = _online_text([
            (
                "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
                "24-Sep-25 24-Mar-26 Indefinite"
            ),
            (
                "2 OGL/2024/001/0002 Beta Gaming N.V. B2B 654321 "
                "16-Dec-26 16-Jun-28"
            ),
            (
                "3 OGL/2024/001/0003 Gamma Gaming N.V. B2C 777777 "
                "24-Mar-26 Revoked as of November 5, 2026 at the request of the operator"
            ),
            (
                "4 OGL/2024/001/0004 Delta Gaming N.V. B2C 888888 "
                "24-Mar-26 Expired. Re-evaluating in administrative appeal."
            ),
            (
                "5 OGL/2024/001/0005 Epsilon Gaming N.V. B2C 999999 "
                "24-Mar-26 Reoked as of December 1, 2026"
            ),
            (
                "6 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
                "24-Mar-26 Indefinite"
            ),
        ], updated="December 24, 2026")
        changed_payload["documents"]["enforcement"]["text"] = _enforcement_text([
            (
                "1. OGL/2024/001/0003 Gamma Gaming N.V. 777777 "
                "November 5, 2026 Revoked"
            ),
            (
                "2. OGL/2024/001/0001 Alpha Gaming N.V. 123456 "
                "November 25 ,2025 Revoked"
            ),
            (
                "3. OGL/2024/999/0001 Bellona N.V. 120860 "
                "June 25, 2025 Not extended by the CGA"
            ),
            (
                "4. OGL/2024/001/0002 Beta Gaming N.V. 654321 "
                "December 1, 2026 Revoked"
            ),
        ])
        changed_payload["documents"]["land_based"]["text"] = _land_based_text([
            (
                "       CV/001/2026              PB Hotel Operating         PB Casino Operating           "
                "Sunscape Curaçao Resort,            Princess Casino             May 14, 2026                "
                "May 14, 2029\n"
                "                                N.V.                       N.V.                          "
                "Spa & Casino\n"
            ),
            (
                "       CV/002/01/2022           San Marco N.V.             Curaçao Downtown              "
                "San Marco Hotel & Casino            Curaçao Downtown            December 7, 2022            "
                "December 7, 2025            Expired\n"
                "                                                           Casino N.V.                   "
                "                                    Casino\n"
            ),
        ])
        changed_payload["documents"]["certificates"]["text"] = _certificates_text([
            (
                "                        1.   CGA/TSL/2026/     05       Gaming Associates Europe LTD       "
                "                 Test Labs                    May 27,2026                May 27, 2029\n"
            ),
            (
                "                        2.   CGA/  ADR/2025/04          Resolvo Curaçao N.V                "
                "                 Alternative Dispute          January 16, 2026           January 16, 2029\n"
                "                                                                                                            "
                "Resolution\n"
            ),
            (
                "                        3.   CGA/ADR/2025/      06      ADR Curaçao B.V.                   "
                "                 Alternative Dispute          January 16, 2026           January 16, 2029\n"
                "                                                                                                            "
                "Resolution\n"
            ),
            (
                "                        4.   CGA/TSL/2026/06            New Test Lab                       "
                "                 Test Labs                    June 1, 2026               June 1, 2029\n"
            ),
        ])
        current = parse_curacao_register_payload(changed_payload)
        changes = compute_curacao_changes(previous, current)
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["counts_delta"]["online_gaming_rows"], 0)
        self.assertEqual(changes["counts_delta"]["enforcement_entries"], 1)
        self.assertEqual(changes["counts_delta"]["certificate_holders"], 1)
        self.assertEqual(changes["licences_added"], 0)
        self.assertEqual(changes["licences_removed"], 0)
        self.assertEqual(changes["licence_status_change_count"], 1)
        self.assertEqual(
            changes["licence_status_changes"][0]["from"],
            "Assessment in progress",
        )
        self.assertEqual(changes["licence_status_changes"][0]["to"], "Indefinite")
        self.assertEqual(changes["expiry_change_count"], 1)
        self.assertEqual(changes["expiry_changes"][0]["from"], "2027-06-16")
        self.assertEqual(changes["expiry_changes"][0]["to"], "2028-06-16")
        self.assertEqual(changes["enforcement_entries_added_count"], 1)
        self.assertEqual(
            changes["enforcement_entries_added"][0]["licence_number"],
            "OGL/2024/001/0002",
        )
        self.assertEqual(changes["land_based_status_change_count"], 1)
        self.assertEqual(changes["certificate_holders_added"], 1)
        self.assertEqual(
            changes["documents_updated"],
            [{
                "kind": "online_gaming",
                "from_present": True,
                "to_present": True,
                "from_source_updated_date": "2026-12-23",
                "to_source_updated_date": "2026-12-24",
            }],
        )

    def test_render_text_includes_all_sections_and_domain_note(self):
        index = parse_curacao_register_payload(_base_payload())
        text = render_curacao_register_text(index)
        self.assertIn("Curaçao Gaming Authority (CGA) Licence Register", text)
        self.assertIn("ONLINE GAMING LICENCES", text)
        self.assertIn("ENFORCEMENT REGISTER", text)
        self.assertIn("LAND-BASED CASINO LICENCES", text)
        self.assertIn("CERTIFICATE HOLDERS (ARTICLE 5.17 LOK)", text)
        self.assertIn("Domains: []", text)
        self.assertIn("separate certificate evidence", text)
        self.assertIn("OGL/2024/001/0001", text)
        self.assertIn("Status: Assessment in progress [assessment_in_progress]", text)
        self.assertIn("Not extended by the CGA", text)
        self.assertIn("CGA/TSL/2026/05", text)


class CuracaoRegisterFetchTests(unittest.TestCase):
    def test_http_get_maps_429_retry_after_and_challenge_errors(self):
        import urllib.error

        rate_error = urllib.error.HTTPError(
            PAGE_URL,
            429,
            "Too Many Requests",
            {"Retry-After": "2.5"},
            io.BytesIO(b""),
        )
        with mock.patch.object(
            curacao_register.urllib.request,
            "urlopen",
            side_effect=rate_error,
        ):
            with self.assertRaises(curacao_register._RateLimited) as ctx:
                curacao_register._http_get_bytes_once(PAGE_URL, timeout=5)
        self.assertEqual(ctx.exception.retry_after, 2.5)

        challenge = (
            b"<html><head><title>Just a moment...</title></head>"
            b"<body>Enable JavaScript and cookies to continue</body></html>"
        )
        challenge_error = urllib.error.HTTPError(
            PAGE_URL,
            403,
            "Forbidden",
            {},
            io.BytesIO(challenge),
        )
        with mock.patch.object(
            curacao_register.urllib.request,
            "urlopen",
            side_effect=challenge_error,
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                curacao_register._http_get_bytes_once(PAGE_URL, timeout=5)
        self.assertIn("challenge_detected:http_403", str(ctx.exception))

        server_error = urllib.error.HTTPError(
            PAGE_URL,
            500,
            "Server Error",
            {},
            io.BytesIO(b"error"),
        )
        with mock.patch.object(
            curacao_register.urllib.request,
            "urlopen",
            side_effect=server_error,
        ):
            with self.assertRaises(curacao_register._FetchFailed) as ctx:
                curacao_register._http_get_bytes_once(PAGE_URL, timeout=5)
        self.assertIn("http_500", str(ctx.exception))

    def test_fetch_retries_rate_limit_with_backoff_then_succeeds(self):
        calls = []
        responses = [
            curacao_register._RateLimited(0.01),
            (b"%PDF-1.4 ok", {"content-type": "application/pdf"}),
        ]

        def fake_http(url, *, timeout, expect_pdf=False):
            calls.append((url, expect_pdf))
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        sleep_calls = []
        with mock.patch.object(
            curacao_register, "_http_get_bytes_once", side_effect=fake_http
        ), mock.patch.object(
            curacao_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            payload, headers = curacao_register._fetch_bytes_with_retries(
                OGL_URL,
                timeout=5,
                expect_pdf=True,
                max_retries=2,
                label="pdf:online_gaming",
            )
        self.assertEqual(payload, b"%PDF-1.4 ok")
        self.assertEqual(headers["content-type"], "application/pdf")
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleep_calls, [1.0])  # clamped minimum backoff

        responses[:] = [
            curacao_register._RateLimited(2.5),
            (b"%PDF-1.4 ok", {}),
        ]
        sleep_calls.clear()
        with mock.patch.object(
            curacao_register, "_http_get_bytes_once", side_effect=fake_http
        ), mock.patch.object(
            curacao_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            curacao_register._fetch_bytes_with_retries(
                OGL_URL,
                timeout=5,
                expect_pdf=True,
                max_retries=2,
                label="pdf:online_gaming",
            )
        self.assertEqual(sleep_calls, [2.5])

    def test_fetch_stops_on_rate_limit_exhaustion_and_challenges(self):
        sleep_calls = []
        with mock.patch.object(
            curacao_register,
            "_http_get_bytes_once",
            side_effect=curacao_register._RateLimited(None),
        ), mock.patch.object(
            curacao_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SourceUnavailable) as ctx:
                curacao_register._fetch_bytes_with_retries(
                    PAGE_URL,
                    timeout=5,
                    max_retries=2,
                    label="register_page",
                )
        self.assertIn("rate_limited:register_page", str(ctx.exception))
        self.assertEqual(sleep_calls, [15.0, 30.0])

        challenge = (
            b"<html><head><title>Just a moment...</title></head>"
            b"<body>Enable JavaScript and cookies to continue</body></html>"
        )
        with mock.patch.object(
            curacao_register,
            "_http_get_bytes_once",
            return_value=(challenge, {}),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                curacao_register._fetch_bytes_with_retries(
                    PAGE_URL,
                    timeout=5,
                    max_retries=2,
                    label="register_page",
                )
        self.assertIn("challenge_detected:register_page", str(ctx.exception))

        with mock.patch.object(
            curacao_register,
            "_http_get_bytes_once",
            return_value=(b"<html>not a pdf</html>", {}),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                curacao_register._fetch_bytes_with_retries(
                    OGL_URL,
                    timeout=5,
                    expect_pdf=True,
                    max_retries=2,
                    label="pdf:online_gaming",
                )
        self.assertIn("unexpected_response:pdf:online_gaming:not_pdf", str(ctx.exception))

        with mock.patch.object(
            curacao_register,
            "_http_get_bytes_once",
            return_value=(challenge, {}),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                curacao_register._fetch_bytes_with_retries(
                    OGL_URL,
                    timeout=5,
                    expect_pdf=True,
                    max_retries=2,
                    label="pdf:online_gaming",
                )
        self.assertIn("challenge_detected:pdf:online_gaming", str(ctx.exception))

    def test_fetch_curacao_payload_discovers_and_downloads_sequentially(self):
        pdf_map = {
            OGL_URL: b"%PDF-1.4 online",
            ENF_URL: b"%PDF-1.4 enforcement",
            LAND_URL: b"%PDF-1.4 land_based",
            CERT_URL: b"%PDF-1.4 certificates",
        }
        calls = []

        def fake_http(url, *, timeout, expect_pdf=False):
            calls.append((url, expect_pdf))
            if url == PAGE_URL:
                return _register_page_html().encode("utf-8"), {}
            return pdf_map[url], {}

        def fake_extract(pdf_bytes, *, layout=False):
            if b"online" in pdf_bytes:
                return _online_text(), 1
            if b"enforcement" in pdf_bytes:
                return _enforcement_text(), 1
            if b"land_based" in pdf_bytes:
                return _land_based_text(), 1
            return _certificates_text(), 1

        sleep_calls = []
        with mock.patch.object(
            curacao_register, "_http_get_bytes_once", side_effect=fake_http
        ), mock.patch.object(
            curacao_register, "_extract_pdf_text", side_effect=fake_extract
        ), mock.patch.object(
            curacao_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            payload = curacao_register.fetch_curacao_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls, [
            (PAGE_URL, False),
            (OGL_URL, True),
            (ENF_URL, True),
            (LAND_URL, True),
            (CERT_URL, True),
        ])
        self.assertEqual(sleep_calls, [0.5, 0.5, 0.5])
        self.assertEqual(payload["register_page_url"], PAGE_URL)
        self.assertEqual(payload["pdf_links"], {
            "land_based": LAND_URL,
            "online_gaming": OGL_URL,
            "certificates": CERT_URL,
            "enforcement": ENF_URL,
        })
        self.assertEqual(set(payload["documents"]), {
            "online_gaming", "enforcement", "land_based", "certificates"
        })
        online = payload["documents"]["online_gaming"]
        self.assertEqual(online["url"], OGL_URL)
        self.assertEqual(online["sha256"], curacao_register._sha256_bytes(pdf_map[OGL_URL]))
        self.assertEqual(online["byte_length"], len(pdf_map[OGL_URL]))
        self.assertEqual(online["page_count"], 1)
        self.assertEqual(online["extraction_mode"], "plain")
        self.assertEqual(online["text"], _online_text())
        self.assertEqual(online["pdf_bytes"], pdf_map[OGL_URL])
        self.assertEqual(
            payload["documents"]["land_based"]["extraction_mode"], "layout"
        )

    def test_fetch_curacao_payload_requires_online_and_enforcement_links(self):
        html = (
            f'<a href="{OGL_URL}">Online gaming licenses</a>'
            f'<a href="{LAND_URL}">Landbased casinos</a>'
        )
        with mock.patch.object(
            curacao_register,
            "_http_get_bytes_once",
            return_value=(html.encode("utf-8"), {}),
        ), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SourceUnavailable) as ctx:
                curacao_register.fetch_curacao_payload(
                    timeout=5, request_delay=0, max_retries=1
                )
        self.assertIn("missing_pdf_link:enforcement", str(ctx.exception))

    def test_fetch_curacao_payload_allows_missing_optional_documents(self):
        html = (
            f'<a href="{OGL_URL}">Online gaming licenses</a>'
            f'<a href="{ENF_URL}">Enforcement register</a>'
        )
        pdf_map = {
            OGL_URL: b"%PDF-1.4 online",
            ENF_URL: b"%PDF-1.4 enforcement",
        }

        def fake_http(url, *, timeout, expect_pdf=False):
            if url == PAGE_URL:
                return html.encode("utf-8"), {}
            return pdf_map[url], {}

        def fake_extract(pdf_bytes, *, layout=False):
            if b"online" in pdf_bytes:
                return _online_text(), 1
            return _enforcement_text(), 1

        with mock.patch.object(
            curacao_register, "_http_get_bytes_once", side_effect=fake_http
        ), mock.patch.object(
            curacao_register, "_extract_pdf_text", side_effect=fake_extract
        ), mock.patch.object(
            curacao_register.time, "sleep"
        ), contextlib.redirect_stderr(io.StringIO()):
            payload = curacao_register.fetch_curacao_payload(
                timeout=5, request_delay=0, max_retries=1
            )
        self.assertEqual(set(payload["documents"]), {"online_gaming", "enforcement"})
        source = parse_curacao_source_payload(payload)
        self.assertEqual(source["warnings"], [
            "optional_document_missing:certificates",
            "optional_document_missing:land_based",
        ])

    def test_extract_pdf_text_rejects_empty_and_non_pdf_payloads(self):
        with self.assertRaises(SourceUnavailable) as ctx:
            curacao_register._extract_pdf_text(b"")
        self.assertIn("empty_pdf_payload", str(ctx.exception))
        with self.assertRaises(SourceUnavailable) as ctx:
            curacao_register._extract_pdf_text(b"<html>not a pdf</html>")
        self.assertIn("invalid_pdf_payload", str(ctx.exception))


class CuracaoRegisterPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "curacao"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_json_and_txt_snapshot_with_manifest(self):
        now = datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc)
        summary = refresh_curacao_register(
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
        self.assertEqual(latest["schema"], "curacao_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "curacao_cga")
        self.assertEqual(latest["source_code"], "CW")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["content_hash_algorithm"], "sha256")
        self.assertEqual(len(latest["content_hash"]), 64)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents",
            "online_gaming",
            "enforcement",
            "land_based",
            "certificates",
        })
        self.assertEqual(latest["retrieved_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(latest["counts"]["online_gaming_rows"], 6)
        self.assertEqual(latest["counts"]["online_gaming_licensees"], 5)
        self.assertEqual(latest["counts"]["enforcement_entries"], 3)
        self.assertEqual(latest["counts"]["land_based_licences"], 2)
        self.assertEqual(latest["counts"]["certificate_holders"], 3)
        self.assertEqual(latest["counts"]["domains"], 0)
        self.assertEqual(latest["snapshot_ref"], summary["snapshot_ref"])
        self.assertEqual(latest["files"]["raw_dir"], f"{latest['snapshot_ref']}/raw")
        self.assertEqual(latest["source_url"], PAGE_URL)
        self.assertIn(OGL_URL, latest["source_urls"])
        self.assertIn(ENF_URL, latest["source_urls"])
        self.assertEqual(latest["source_documents"]["online_gaming"]["sha256"], "a" * 64)

        raw_dir = self.root / latest["files"]["raw_dir"]
        self.assertTrue((raw_dir / "register_page.html").is_file())
        self.assertTrue((raw_dir / "pdf_links.json").is_file())
        self.assertTrue((raw_dir / "documents.json").is_file())
        self.assertTrue((raw_dir / "extracted_text" / "online_gaming.txt").is_file())
        self.assertTrue((raw_dir / "extracted_text" / "certificates.txt").is_file())

        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["schema"], "curacao_register/1")
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["snapshot"]["content_hash"], latest["content_hash"])
        self.assertEqual(index["counts"]["online_gaming_rows"], 6)
        self.assertEqual(index["domain_linking"]["domains_published"], False)
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        self.assertIn("ONLINE GAMING LICENCES", text)
        self.assertIn("OGL/2024/001/0001", text)
        self.assertIn("ENFORCEMENT REGISTER", text)
        self.assertIn("LAND-BASED CASINO LICENCES", text)
        self.assertIn("CERTIFICATE HOLDERS (ARTICLE 5.17 LOK)", text)
        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(run_lines), 1)
        self.assertEqual(json.loads(run_lines[0])["status"], "published")
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_curacao_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        payload = _base_payload()
        payload["documents"]["online_gaming"]["sha256"] = "e" * 64
        payload["documents"]["online_gaming"]["url"] = "https://example.com/updated.pdf"
        second = refresh_curacao_register(
            output_root=self.root,
            payload=payload,
            now=datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["observation_count"], 2)
        self.assertEqual(second["content_hash"], first["content_hash"])
        snapshots = list((self.root / "snapshots").iterdir())
        self.assertEqual(len(snapshots), 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(latest["first_published_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["last_observed_at"], "2026-12-25T09:00:00+00:00")
        self.assertEqual(latest["retrieved_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["last_run_id"], second["run_id"])
        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [json.loads(line)["status"] for line in run_lines],
            ["published", "unchanged"],
        )

    def test_refresh_changed_content_publishes_new_snapshot_with_changes(self):
        first = refresh_curacao_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        changed = _base_payload()
        changed["documents"]["online_gaming"]["text"] = _online_text([
            (
                "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
                "24-Sep-25 24-Mar-26 Indefinite"
            ),
            (
                "2 OGL/2024/001/0002 Beta Gaming N.V. B2B 654321 "
                "16-Dec-26 16-Jun-28"
            ),
            (
                "3 OGL/2024/001/0003 Gamma Gaming N.V. B2C 777777 "
                "24-Mar-26 Revoked as of November 5, 2026 at the request of the operator"
            ),
            (
                "4 OGL/2024/001/0004 Delta Gaming N.V. B2C 888888 "
                "24-Mar-26 Expired. Re-evaluating in administrative appeal."
            ),
            (
                "5 OGL/2024/001/0005 Epsilon Gaming N.V. B2C 999999 "
                "24-Mar-26 Reoked as of December 1, 2026"
            ),
            (
                "6 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
                "24-Mar-26 Indefinite"
            ),
        ], updated="December 24, 2026")
        changed["documents"]["enforcement"]["text"] = _enforcement_text([
            (
                "1. OGL/2024/001/0003 Gamma Gaming N.V. 777777 "
                "November 5, 2026 Revoked"
            ),
            (
                "2. OGL/2024/001/0001 Alpha Gaming N.V. 123456 "
                "November 25 ,2025 Revoked"
            ),
            (
                "3. OGL/2024/999/0001 Bellona N.V. 120860 "
                "June 25, 2025 Not extended by the CGA"
            ),
            (
                "4. OGL/2024/001/0002 Beta Gaming N.V. 654321 "
                "December 1, 2026 Revoked"
            ),
        ])
        changed["documents"]["land_based"]["text"] = _land_based_text([
            (
                "       CV/001/2026              PB Hotel Operating         PB Casino Operating           "
                "Sunscape Curaçao Resort,            Princess Casino             May 14, 2026                "
                "May 14, 2029\n"
                "                                N.V.                       N.V.                          "
                "Spa & Casino\n"
            ),
            (
                "       CV/002/01/2022           San Marco N.V.             Curaçao Downtown              "
                "San Marco Hotel & Casino            Curaçao Downtown            December 7, 2022            "
                "December 7, 2025            Expired\n"
                "                                                           Casino N.V.                   "
                "                                    Casino\n"
            ),
        ])
        changed["documents"]["certificates"]["text"] = _certificates_text([
            (
                "                        1.   CGA/TSL/2026/     05       Gaming Associates Europe LTD       "
                "                 Test Labs                    May 27,2026                May 27, 2029\n"
            ),
            (
                "                        2.   CGA/  ADR/2025/04          Resolvo Curaçao N.V                "
                "                 Alternative Dispute          January 16, 2026           January 16, 2029\n"
                "                                                                                                            "
                "Resolution\n"
            ),
            (
                "                        3.   CGA/ADR/2025/      06      ADR Curaçao B.V.                   "
                "                 Alternative Dispute          January 16, 2026           January 16, 2029\n"
                "                                                                                                            "
                "Resolution\n"
            ),
            (
                "                        4.   CGA/TSL/2026/06            New Test Lab                       "
                "                 Test Labs                    June 1, 2026               June 1, 2029\n"
            ),
        ])
        second = refresh_curacao_register(
            output_root=self.root,
            payload=changed,
            now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["licence_status_change_count"], 1)
        self.assertEqual(changes["expiry_change_count"], 1)
        self.assertEqual(changes["enforcement_entries_added_count"], 1)
        self.assertEqual(changes["land_based_status_change_count"], 1)
        self.assertEqual(changes["certificate_holders_added"], 1)
        self.assertEqual(
            changes["documents_updated"][0]["kind"], "online_gaming"
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["first_published_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])

    def test_validation_failure_leaves_previous_snapshot_intact(self):
        first = refresh_curacao_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        smaller = _base_payload()
        smaller["documents"]["online_gaming"]["text"] = _online_text([
            (
                "1 OGL/2024/001/0001 Alpha Gaming N.V. B2C 123456 "
                "24-Sep-25 24-Mar-26 Assessment in progress"
            )
        ])
        smaller["documents"]["enforcement"]["text"] = _enforcement_text([
            (
                "1. OGL/2024/001/0001 Alpha Gaming N.V. 123456 "
                "November 25 ,2025 Revoked"
            )
        ])
        with self.assertRaises(ValidationError) as ctx:
            refresh_curacao_register(
                output_root=self.root,
                payload=smaller,
                now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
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
        refresh_curacao_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        broken = _base_payload()
        broken["documents"].pop("enforcement")
        with self.assertRaises(ValidationError) as ctx:
            refresh_curacao_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
            )
        self.assertIn("missing_document:enforcement", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(len(list((self.root / "failed").glob("*.json"))), 1)

    def test_fetch_failure_keeps_latest_snapshot(self):
        first = refresh_curacao_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        def failing_fetcher():
            raise SourceUnavailable("challenge_detected:register_page")

        with self.assertRaises(SourceUnavailable):
            refresh_curacao_register(
                output_root=self.root,
                fetcher=failing_fetcher,
                now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(first["status"], "published")
        failed = json.loads(
            next((self.root / "failed").glob("*.json")).read_text(encoding="utf-8")
        )
        self.assertEqual(failed["reason"], "challenge_detected:register_page")

    def test_optional_documents_missing_publishes_with_warnings(self):
        payload = _base_payload()
        payload["documents"].pop("land_based")
        payload["documents"].pop("certificates")
        summary = refresh_curacao_register(
            output_root=self.root,
            payload=payload,
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["warnings"], [
            "optional_document_missing:certificates",
            "optional_document_missing:land_based",
        ])
        self.assertEqual(summary["counts"]["land_based_licences"], 0)
        self.assertEqual(summary["counts"]["certificate_holders"], 0)
        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertFalse(index["tables"]["land_based"]["present"])
        self.assertFalse(index["tables"]["certificates"]["present"])
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        self.assertIn("land_based: not present", text)
        self.assertIn("certificates: not present", text)

    def test_fetcher_payload_is_published_with_fetcher_mode(self):
        payload = _base_payload()
        summary = refresh_curacao_register(
            output_root=self.root,
            fetcher=lambda: payload,
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(summary["status"], "published")
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["fetch_mode"], "fetcher")

    def test_cli_payload_path_outputs_published_summary(self):
        payload_path = Path(self.tmp.name) / "payload.json"
        payload_path.write_text(
            json.dumps(_base_payload(), ensure_ascii=False), encoding="utf-8"
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "published")
        self.assertTrue((self.root / "latest.json").is_file())
        self.assertEqual(payload["counts"]["online_gaming_rows"], 6)

    def test_cli_failure_returns_nonzero(self):
        payload = _base_payload()
        payload["documents"].pop("online_gaming")
        payload_path = Path(self.tmp.name) / "broken.json"
        payload_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 1)
        error = json.loads(stderr.getvalue())
        self.assertEqual(error["status"], "failed")
        self.assertIn("missing_document:online_gaming", error["reason"])


if __name__ == "__main__":
    unittest.main()


