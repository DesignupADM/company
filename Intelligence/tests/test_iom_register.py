"""Tests for the Isle of Man GSC register comparison flow."""
import base64
import contextlib
import copy
import html
import io
import json
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import iom_register
from Intelligence.regulatory.iom_register import (
    CURRENT_PROFILES_URL,
    FORMER_HOLDERS_URL,
    PARSER_VERSION,
    SourceUnavailable,
    ValidationError,
    build_iom_index,
    compute_iom_changes,
    compute_iom_content_hash,
    discover_iom_download_link,
    fetch_iom_payload,
    main,
    parse_iom_current_download_xlsx,
    parse_iom_former_download_xlsx,
    parse_iom_former_html,
    parse_iom_profiles_html,
    parse_iom_register_payload,
    parse_iom_source_payload,
    refresh_iom_register,
    render_iom_register_text,
    validate_iom_register,
)
from Intelligence.regulatory.routing import (
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import IOMAdapter

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-25T12:00:00+00:00"
MODIFIED = "29th October 2026"
CURRENT_XLSX_URL = (
    "https://www.isleofmangsc.com/media/wjon3xj2/"
    "26-10-28-current-ogra-licence-holders.xlsx"
)
FORMER_XLSX_URL = (
    "https://www.isleofmangsc.com/media/hc1jr2at/"
    "26-10-28-former-ogra-licence-holders.xlsx"
)


def _excel_serial(iso_date):
    year, month, day = map(int, iso_date.split("-"))
    return (date(year, month, day) - date(1899, 12, 30)).days


def _make_xlsx(
    sheets,
    *,
    hidden_sheets=None,
):
    """Build a minimal XLSX workbook.

    ``sheets`` is a list of (name, rows), each row a list of cell values.
    ``hidden_sheets`` is an optional list of (name, rows) added as hidden.
    """
    hidden_sheets = hidden_sheets or []

    def cell_xml(col_index, row_index, value):
        col = ""
        n = col_index + 1
        while n:
            n, rem = divmod(n - 1, 26)
            col = chr(65 + rem) + col
        ref = f"{col}{row_index}"
        if value is None:
            return ""
        if isinstance(value, (int, float)):
            return f'<c r="{ref}"><v>{value}</v></c>'
        text = html.escape(str(value), quote=False)
        return (
            f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
            f"{text}</t></is></c>"
        )

    def sheet_xml(rows):
        row_xml = []
        for row_index, row in enumerate(rows, 1):
            cells = "".join(
                cell_xml(col_index, row_index, value)
                for col_index, value in enumerate(row)
            )
            row_xml.append(f'<row r="{row_index}">{cells}</row>')
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main"><sheetData>'
            + "".join(row_xml)
            + "</sheetData></worksheet>"
        )

    all_sheets = [(name, rows, "visible") for name, rows in sheets]
    all_sheets.extend((name, rows, "hidden") for name, rows in hidden_sheets)
    sheet_tags = []
    rels = []
    for index, (name, _rows, state) in enumerate(all_sheets, 1):
        state_attr = f' state="{state}"' if state != "visible" else ""
        sheet_tags.append(
            f'<sheet name="{html.escape(name)}" sheetId="{index}"'
            f'{state_attr} r:id="rId{index}"/>'
        )
        rels.append(
            f'<Relationship Id="rId{index}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/worksheet" '
            f'Target="worksheets/sheet{index}.xml"/>'
        )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/'
        '2006/main" xmlns:r="http://schemas.openxmlformats.org/'
        'officeDocument/2006/relationships"><sheets>'
        + "".join(sheet_tags)
        + "</sheets></workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
        '2006/relationships">'
        + "".join(rels)
        + "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        for index, (_name, rows, _state) in enumerate(all_sheets, 1):
            archive.writestr(
                f"xl/worksheets/sheet{index}.xml", sheet_xml(rows)
            )
    return buffer.getvalue()


CURRENT_DOWNLOAD_ROWS = [
    ["Name", "Firm Status", "Initial Licence Date", "Licence Type"],
    ["Alpha Gaming Ltd", "Licenced", _excel_serial("2024-01-01"), "Full"],
    ["Beta Holdings Ltd", "Licenced", _excel_serial("2025-05-10"), "Software Supply"],
    ["Download Only Ltd", "Licenced", _excel_serial("2024-06-01"), "Network Services"],
    ["HGIM Ltd", "Licenced", _excel_serial("2022-01-04"), "Software Supply"],
]

FORMER_DOWNLOAD_ROWS = [
    ["Operator Name", "Licence Valid From", "Licence valid to", "Licence Status"],
    ["Former One Ltd", _excel_serial("2020-01-01"), _excel_serial("2021-01-01"), "Surrendered"],
    ["Former Two Ltd", _excel_serial("2021-02-02"), _excel_serial("2023-02-02"), "Cancelled"],
    ["Former Conflict Ltd", _excel_serial("2022-03-03"), _excel_serial("2024-03-03"), "Cancelled"],
    ["Former Download Only Ltd", _excel_serial("2023-05-05"), _excel_serial("2024-05-05"), "Surrendered"],
    ["RoBET Limited", _excel_serial("2019-09-09"), _excel_serial("2020-09-09"), "Surrendered"],
    ["RoBET Limited", _excel_serial("2022-12-20"), _excel_serial("2024-04-15"), "Surrendered"],
]

FORMER_PAGE_ROWS = [
    ["Operator Name", "Licence Valid From", "Licence Valid To", "Licence Status"],
    ["Former One Ltd", "01 January 2020", "01 January 2021", "Surrendered"],
    ["Former Two Ltd", "02 Feb 2021", "02 Feb 2023", "Cancelled"],
    ["Former Conflict Ltd", "03 March 2022", "03 March 2024", "Surrendered"],
    ["Former Page Only Ltd", "04 April 2022", "04 April 2023", "Surrendered"],
    ["RoBET Limited", "09 September 2019", "09 September 2020", "Surrendered"],
    ["RoBET Limited", "20 December 2022", "15 April 2024", "Surrendered"],
]

PROFILES = [
    {
        "name": "Alpha Gaming Ltd",
        "status": "Suspended (2 October 2026)",
        "valid_from": "01/01/2024",
        "valid_to": "Current",
        "type": "Full",
        "domains": ["http://www.alpha.example", "http://www.alpha-bet.example"],
    },
    {
        "name": "Beta Holdings Ltd",
        "status": "Active",
        "valid_from": "15/05/2025",
        "valid_to": "Current",
        "type": "Software Supply",
        "domains": ["shared.example"],
        "domains_outside_table": True,
    },
    {
        "name": "Profile Only Ltd",
        "status": "Active",
        "valid_from": "01/06/2026",
        "valid_to": "Current",
        "type": "Network Services",
        "domains": ["shared.example", "only.example"],
        "domains_outside_table": True,
    },
    {
        "name": "HGIM",
        "status": "Active",
        "valid_from": "04/01/2022",
        "valid_to": "Current",
        "type": "Software Supply",
        "domains": ["https://www.hacksaw.example"],
    },
]


def _profiles_page_html(profiles=None, *, comment="", last_updated=MODIFIED):
    profiles = PROFILES if profiles is None else profiles
    items = []
    for profile in profiles:
        domain_links = " ".join(
            f'<a href="{domain}">{domain}</a>'
            for domain in profile.get("domains") or []
        )
        table_domain_row = (
            ""
            if profile.get("domains_outside_table")
            else f"<tr><td><strong>Website Domains</strong></td>"
                 f"<td>{domain_links}</td></tr>"
        )
        outside_domains = (
            f"<p><strong>Website Domains</strong></p><p>{domain_links}</p>"
            if profile.get("domains_outside_table")
            else ""
        )
        items.append(
            "<li><a href=\"javascript:;\" class=\"faq_title\">"
            f"<span class=\"container\">{profile['name']}</span></a>"
            "<div class=\"container\"><div class=\"faq_text\">"
            "<table><tbody>"
            f"<tr><td><strong>Company Name</strong></td><td>{profile['name']}</td></tr>"
            f"<tr><td><strong>Licence Status</strong></td><td>{profile['status']}</td></tr>"
            f"<tr><td><strong>Licence valid From</strong></td><td>{profile['valid_from']}</td></tr>"
            f"<tr><td><strong>Licence Valid to</strong></td><td>{profile['valid_to']}</td></tr>"
            f"<tr><td><strong>OGRA Licence type</strong></td><td>{profile['type']}</td></tr>"
            f"{table_domain_row}"
            "</tbody></table>"
            f"{outside_domains}"
            "</div></div></li>"
        )
    return (
        "<!doctype html><html><head>"
        "<title>GSC Online Gambling Licence Holders</title></head><body>"
        "<h1>Online Gambling Licensee Register</h1>"
        "<p><strong>The companies listed below have been granted an online "
        "gambling licence by the GSC.</strong></p>"
        f"<p><em>Last updated: {last_updated}.</em></p>"
        "<p><a href=\"/media/nsgd2bin/25-08-19-current-ogra-licence-holders.xlsx\">"
        "Software list</a></p>"
        "<p><a href=\"/media/wjon3xj2/26-10-28-current-ogra-licence-holders.xlsx\">"
        "Download current register</a></p>"
        f"<ul class=\"accordion\">{''.join(items)}</ul>"
        f"{comment}</body></html>"
    )


def _former_page_html(rows=None, *, comment=""):
    rows = FORMER_PAGE_ROWS if rows is None else rows
    header = rows[0]
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>"
        for row in rows[1:]
    )
    return (
        "<!doctype html><html><head>"
        "<title>GSC Online Gambling Former Licensees</title></head><body>"
        "<p>The Operators listed below have previously held an Online Gambling "
        "Licence.</p>"
        f"<p>This list was last updated on the {MODIFIED}.</p>"
        "<table><thead><tr>"
        + "".join(f"<th>{cell}</th>" for cell in header)
        + f"</tr></thead><tbody>{body}</tbody></table>"
        "<p><a href=\"/media/hc1jr2at/26-10-28-former-ogra-licence-holders.xlsx\">"
        "Click here to download the current list.</a></p>"
        f"{comment}</body></html>"
    )


def _base_payload(
    *,
    profiles=None,
    current_rows=None,
    former_page_rows=None,
    former_rows=None,
    comment="",
    current_xlsx_bytes=None,
    former_xlsx_bytes=None,
    hidden_sheet=None,
):
    current_rows = CURRENT_DOWNLOAD_ROWS if current_rows is None else current_rows
    former_rows = FORMER_DOWNLOAD_ROWS if former_rows is None else former_rows
    former_page_rows = (
        FORMER_PAGE_ROWS if former_page_rows is None else former_page_rows
    )
    current_xlsx = current_xlsx_bytes or _make_xlsx([("Sheet1", current_rows)])
    former_xlsx = former_xlsx_bytes or _make_xlsx(
        [("Sheet2", former_rows)],
        hidden_sheets=hidden_sheet,
    )
    return {
        "source_url": CURRENT_PROFILES_URL,
        "former_url": FORMER_HOLDERS_URL,
        "retrieved_at": RETRIEVED_AT,
        "pages": {
            "current_profiles": {
                "url": CURRENT_PROFILES_URL,
                "html": _profiles_page_html(profiles, comment=comment),
            },
            "former_holders": {
                "url": FORMER_HOLDERS_URL,
                "html": _former_page_html(former_page_rows, comment=comment),
            },
        },
        "downloads": {
            "current": {
                "url": CURRENT_XLSX_URL,
                "filename": "26-10-28-current-ogra-licence-holders.xlsx",
                "bytes": current_xlsx,
            },
            "former": {
                "url": FORMER_XLSX_URL,
                "filename": "26-10-28-former-ogra-licence-holders.xlsx",
                "bytes": former_xlsx,
            },
        },
    }


class IomParsingTests(unittest.TestCase):
    def test_discover_download_links_prefers_newest_dated_file(self):
        current = discover_iom_download_link(
            _profiles_page_html(), "current", page_url=CURRENT_PROFILES_URL
        )
        self.assertEqual(current["url"], CURRENT_XLSX_URL)
        self.assertEqual(
            current["filename"], "26-10-28-current-ogra-licence-holders.xlsx"
        )
        former = discover_iom_download_link(
            _former_page_html(), "former", page_url=FORMER_HOLDERS_URL
        )
        self.assertEqual(former["url"], FORMER_XLSX_URL)
        self.assertIsNone(discover_iom_download_link(
            "<html><body>none</body></html>",
            "current",
            page_url=CURRENT_PROFILES_URL,
        ))

    def test_parse_profiles_preserves_status_dates_types_and_domains(self):
        parsed = parse_iom_profiles_html(
            _profiles_page_html(), source_url=CURRENT_PROFILES_URL
        )
        self.assertEqual(parsed["title"], "GSC Online Gambling Licence Holders")
        self.assertEqual(parsed["last_updated_text"], MODIFIED)
        self.assertEqual(parsed["last_updated_date"], "2026-10-29")
        self.assertEqual(parsed["download_url"], CURRENT_XLSX_URL)
        rows = parsed["rows"]
        self.assertEqual(len(rows), 4)
        alpha = rows[0]
        self.assertEqual(alpha["company_name"], "Alpha Gaming Ltd")
        self.assertEqual(alpha["status_text"], "Suspended (2 October 2026)")
        self.assertEqual(alpha["status"], "suspended")
        self.assertEqual(alpha["status_effective_date"], "2026-10-02")
        self.assertEqual(alpha["valid_from"], "2024-01-01")
        self.assertEqual(alpha["valid_to_text"], "Current")
        self.assertIsNone(alpha["valid_to"])
        self.assertTrue(alpha["is_current"])
        self.assertEqual(alpha["ogra_licence_type"], "Full")
        self.assertEqual(
            alpha["domain_names"], ["alpha-bet.example", "alpha.example"]
        )
        self.assertEqual(
            alpha["domains"][0]["host"], "www.alpha.example"
        )
        beta = rows[1]
        self.assertEqual(beta["domain_names"], ["shared.example"])
        self.assertEqual(beta["status"], "active")
        hgim = rows[3]
        self.assertEqual(hgim["company_name"], "HGIM")
        self.assertEqual(hgim["domain_names"], ["hacksaw.example"])

        bad = _profiles_page_html([{
            **PROFILES[0],
            "valid_from": "not-a-date",
            "status": "Active",
        }])
        parsed_bad = parse_iom_profiles_html(bad)
        self.assertIn("invalid_valid_from:Alpha Gaming Ltd", parsed_bad["warnings"])
        with self.assertRaises(ValidationError) as ctx:
            parse_iom_profiles_html("<html><body>empty</body></html>")
        self.assertIn("empty_table:current_profiles", str(ctx.exception))

    def test_parse_former_page_and_xlsx_rows_with_dates_and_duplicates(self):
        former_page = parse_iom_former_html(
            _former_page_html(), source_url=FORMER_HOLDERS_URL
        )
        self.assertEqual(former_page["title"], "GSC Online Gambling Former Licensees")
        self.assertEqual(former_page["last_updated_date"], "2026-10-29")
        self.assertEqual(former_page["download_url"], FORMER_XLSX_URL)
        rows = former_page["rows"]
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[0]["company_name"], "Former One Ltd")
        self.assertEqual(rows[0]["valid_from"], "2020-01-01")
        self.assertEqual(rows[0]["valid_to"], "2021-01-01")
        self.assertEqual(rows[0]["status"], "surrendered")
        self.assertEqual(rows[1]["status"], "cancelled")
        robet = [row for row in rows if row["company_name"] == "RoBET Limited"]
        self.assertEqual(len(robet), 2)
        self.assertEqual(robet[0]["valid_from"], "2019-09-09")
        self.assertEqual(robet[1]["valid_from"], "2022-12-20")

        current_wb = parse_iom_current_download_xlsx(
            _make_xlsx([("Sheet1", CURRENT_DOWNLOAD_ROWS)]),
            source_url=CURRENT_XLSX_URL,
        )
        self.assertEqual(len(current_wb["rows"]), 4)
        self.assertEqual(current_wb["sheet_name"], "Sheet1")
        self.assertEqual(current_wb["rows"][0]["valid_from"], "2024-01-01")
        self.assertEqual(current_wb["rows"][0]["status_text"], "Licenced")
        self.assertEqual(current_wb["rows"][0]["status"], "active")

        former_wb = parse_iom_former_download_xlsx(
            _make_xlsx(
                [("Sheet2", FORMER_DOWNLOAD_ROWS)],
                hidden_sheets=[("hiddenSheet", [["Wrong", 1, 2, "Surrendered"]])],
            ),
            source_url=FORMER_XLSX_URL,
        )
        self.assertEqual(former_wb["sheet_name"], "Sheet2")
        self.assertEqual(len(former_wb["rows"]), 6)
        self.assertEqual(former_wb["rows"][0]["valid_from"], "2020-01-01")
        self.assertEqual(former_wb["rows"][0]["valid_to"], "2021-01-01")
        self.assertNotIn("Wrong", [row["company_name"] for row in former_wb["rows"]])

    def test_parse_xlsx_rejects_bad_payloads_and_headers(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_iom_current_download_xlsx(b"not a zip")
        self.assertIn("invalid_xlsx_payload", str(ctx.exception))

        bad_headers = _make_xlsx([("Sheet1", [
            ["Name", "Firm Status", "Initial Licence Date", "Wrong"],
            ["Alpha", "Licenced", _excel_serial("2024-01-01"), "Full"],
        ])])
        with self.assertRaises(ValidationError) as ctx:
            parse_iom_current_download_xlsx(bad_headers)
        self.assertIn("missing_headers:current_download:", str(ctx.exception))

        error = "<html><head><title>Just a moment...</title></head>" \
                "<body>Enable JavaScript and cookies to continue</body></html>"
        with self.assertRaises(ValidationError) as ctx:
            parse_iom_profiles_html(error)
        self.assertIn("challenge_detected:current_profiles", str(ctx.exception))


class IomIndexTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_iom_register_payload(
            payload or _base_payload(), now=NOW
        )

    def test_build_index_compares_all_sources_and_reviews_disagreements(self):
        index = self._index()
        self.assertEqual(index["schema"], "iom_register/1")
        self.assertEqual(index["source_code"], "IOM")
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        counts = index["counts"]
        self.assertEqual(counts["download_licences"], 4)
        self.assertEqual(counts["profile_licences"], 4)
        self.assertEqual(counts["former_page_holders"], 6)
        self.assertEqual(counts["former_download_holders"], 6)
        self.assertEqual(counts["licensees"], 6)
        self.assertEqual(counts["matched_current_holders"], 2)
        self.assertEqual(counts["download_only_holders"], 2)
        self.assertEqual(counts["profile_only_holders"], 2)
        self.assertEqual(counts["former_holders"], 7)
        self.assertEqual(counts["matched_former_holders"], 5)
        self.assertEqual(counts["former_page_only_holders"], 1)
        self.assertEqual(counts["former_download_only_holders"], 1)
        self.assertEqual(counts["current_former_overlaps"], 0)
        self.assertEqual(counts["active_licensees"], 5)
        self.assertEqual(counts["suspended_licensees"], 1)
        self.assertEqual(counts["domains"], 6)
        self.assertEqual(counts["unique_domains"], 5)
        self.assertEqual(counts["domains_with_multiple_holders"], 1)
        self.assertEqual(counts["disagreements"], 9)
        self.assertEqual(counts["disagreements_current"], 6)
        self.assertEqual(counts["disagreements_former"], 3)
        self.assertEqual(counts["current_holders_with_disagreements"], 6)
        self.assertEqual(counts["former_holders_with_disagreements"], 3)

        by_name = {
            item["company_name"]: item for item in index["licensees"]
        }
        alpha = by_name["Alpha Gaming Ltd"]
        self.assertEqual(alpha["status"], "suspended")
        self.assertEqual(alpha["download_status"], "active")
        self.assertEqual(alpha["profile_status"], "suspended")
        self.assertIn("status_mismatch", alpha["disagreement_types"])
        self.assertTrue(alpha["review_required"])
        self.assertEqual(
            alpha["domains"][0]["raw"], "http://www.alpha.example"
        )
        beta = by_name["Beta Holdings Ltd"]
        self.assertIn("licence_valid_from_mismatch", beta["disagreement_types"])
        self.assertEqual(beta["download_valid_from"], "2025-05-10")
        self.assertEqual(beta["profile_valid_from"], "2025-05-15")
        self.assertFalse(beta["review_required"] is False)
        download_only = by_name["Download Only Ltd"]
        self.assertTrue(download_only["download_present"])
        self.assertFalse(download_only["profile_present"])
        self.assertIn(
            "download_only_not_in_profile", download_only["disagreement_types"]
        )
        profile_only = by_name["Profile Only Ltd"]
        self.assertIn(
            "profile_only_not_in_download", profile_only["disagreement_types"]
        )
        hgim = by_name["HGIM"]
        hgim_ltd = by_name["HGIM Ltd"]
        self.assertEqual(hgim["profile_present"], True)
        self.assertEqual(hgim["download_present"], False)
        self.assertEqual(hgim_ltd["download_present"], True)
        self.assertEqual(hgim_ltd["profile_present"], False)
        hgim_disagreement = next(
            item for item in index["disagreements"]
            if item["company_name"] in {"HGIM", "HGIM Ltd"}
            and item["type"] == "profile_only_not_in_download"
        )
        self.assertEqual(
            hgim_disagreement["details"]["possible_matches"][0]["company_name"],
            "HGIM Ltd",
        )
        former_download_only = next(
            item for item in index["former_holders"]
            if item["company_name"] == "Former Download Only Ltd"
        )
        self.assertTrue(former_download_only["download_present"])
        self.assertFalse(former_download_only["page_present"])
        self.assertIn(
            "former_download_only_not_in_page",
            former_download_only["disagreement_types"],
        )
        former_conflict = next(
            item for item in index["former_holders"]
            if item["company_name"] == "Former Conflict Ltd"
        )
        self.assertIn("status_mismatch", former_conflict["disagreement_types"])
        robet = [
            item for item in index["former_holders"]
            if item["company_name"] == "RoBET Limited"
        ]
        self.assertEqual(len(robet), 2)
        self.assertTrue(all(
            item["page_present"] and item["download_present"] for item in robet
        ))
        self.assertTrue(all(not item["review_required"] for item in robet))

        shared = next(
            item for item in index["domains"] if item["domain"] == "shared.example"
        )
        self.assertTrue(shared["is_multi_holder"])
        self.assertEqual(
            shared["holder_names"], ["Beta Holdings Ltd", "Profile Only Ltd"]
        )
        link = next(
            item for item in index["licence_domains"]
            if item["domain"] == "alpha.example"
        )
        self.assertEqual(link["source_url"], CURRENT_PROFILES_URL)
        self.assertTrue(link["review_required"])
        self.assertTrue(validate_iom_register(index) == [])

        text = render_iom_register_text(index)
        for marker in (
            "CURRENT HOLDERS (RECONCILED DOWNLOAD + PROFILES)",
            "CURRENT DOWNLOAD ROWS",
            "CURRENT PROFILE ROWS",
            "FORMER HOLDERS (RECONCILED PAGE + DOWNLOAD)",
            "DISAGREEMENTS (REVIEW REQUIRED)",
            "status_mismatch",
            "Alpha Gaming Ltd",
            "Former Conflict Ltd",
        ):
            self.assertIn(marker, text)

    def test_type_mismatch_and_current_former_overlap_are_flagged(self):
        current_rows = copy.deepcopy(CURRENT_DOWNLOAD_ROWS)
        current_rows[2][3] = "Full"
        profiles = copy.deepcopy(PROFILES)
        profiles.append({
            "name": "Former One Ltd",
            "status": "Active",
            "valid_from": "01/01/2026",
            "valid_to": "Current",
            "type": "Full",
            "domains": ["overlap.example"],
        })
        current_rows.append([
            "Former One Ltd",
            "Licenced",
            _excel_serial("2026-01-01"),
            "Full",
        ])
        index = self._index(_base_payload(
            profiles=profiles,
            current_rows=current_rows,
        ))
        beta = next(
            item for item in index["licensees"]
            if item["company_name"] == "Beta Holdings Ltd"
        )
        self.assertIn("licence_type_mismatch", beta["disagreement_types"])
        overlap = next(
            item for item in index["disagreements"]
            if item["type"] == "listed_current_and_former"
        )
        self.assertEqual(overlap["scope"], "current_vs_former")
        self.assertEqual(overlap["company_name"], "Former One Ltd")
        self.assertEqual(index["counts"]["current_former_overlaps"], 1)
        former_one = next(
            item for item in index["former_holders"]
            if item["company_name"] == "Former One Ltd"
        )
        self.assertIn("listed_current_and_former", former_one["disagreement_types"])
        current_overlap = next(
            item for item in index["licensees"]
            if item["company_name"] == "Former One Ltd"
        )
        self.assertEqual(
            current_overlap["former_holder_ids"], [former_one["holder_id"]]
        )
        validate_iom_register(index)

    def test_content_hash_ignores_cosmetic_changes_and_row_order(self):
        source = parse_iom_source_payload(_base_payload(), now=NOW)
        first_hash, components = compute_iom_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {
            "documents", "current_profiles", "current_download",
            "former_page", "former_download",
        })
        cosmetic = _base_payload(
            profiles=list(reversed(PROFILES)),
            current_rows=[CURRENT_DOWNLOAD_ROWS[0]] + list(reversed(CURRENT_DOWNLOAD_ROWS[1:])),
            former_page_rows=[FORMER_PAGE_ROWS[0]] + list(reversed(FORMER_PAGE_ROWS[1:])),
            former_rows=[FORMER_DOWNLOAD_ROWS[0]] + list(reversed(FORMER_DOWNLOAD_ROWS[1:])),
            comment="\n<!-- cosmetic wrapper -->",
            hidden_sheet=[("TrapSheet", [["Wrong", 1, 2, "Surrendered"]])],
        )
        cosmetic["pages"]["current_profiles"]["url"] = "https://example.com/current"
        cosmetic["pages"]["former_holders"]["url"] = "https://example.com/former"
        cosmetic["downloads"]["current"]["url"] = "https://example.com/current.xlsx"
        cosmetic["pages"]["current_profiles"]["sha256"] = "f" * 64
        second_hash, second_components = compute_iom_content_hash(
            parse_iom_source_payload(cosmetic, now=NOW)
        )
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        changed_profiles = copy.deepcopy(PROFILES)
        changed_profiles[0]["status"] = "Active"
        changed_payload = _base_payload(profiles=changed_profiles)
        third_hash, third_components = compute_iom_content_hash(
            parse_iom_source_payload(changed_payload, now=NOW)
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(
            third_components["current_profiles"],
            components["current_profiles"],
        )
        self.assertEqual(
            third_components["current_download"],
            components["current_download"],
        )


class IomValidationTests(unittest.TestCase):
    def _index(self):
        return parse_iom_register_payload(_base_payload(), now=NOW)

    def test_validate_rejects_corrupt_index(self):
        index = self._index()
        index["counts"]["licensees"] = 999
        with self.assertRaises(ValidationError) as ctx:
            validate_iom_register(index)
        self.assertIn("count_mismatch:licensees", str(ctx.exception))

        index = self._index()
        index["tables"]["current_download"]["present"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_iom_register(index)
        self.assertIn("missing_required_page:current_download", str(ctx.exception))

        index = self._index()
        index["licensees"][0]["registry"] = "wrong"
        with self.assertRaises(ValidationError) as ctx:
            validate_iom_register(index)
        self.assertIn("invalid_registry:licensees:", str(ctx.exception))

        index = self._index()
        index["disagreements"][0]["review_required"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_iom_register(index)
        self.assertIn("disagreement_without_review:", str(ctx.exception))

        index = self._index()
        index["licence_domains"][0]["domain"] = "orphan.example"
        with self.assertRaises(ValidationError) as ctx:
            validate_iom_register(index)
        self.assertIn("domain_mismatch:licence_domains:", str(ctx.exception))

        index = self._index()
        index["disagreements"][0]["holder_id"] = "iom-holder-missing"
        with self.assertRaises(ValidationError) as ctx:
            validate_iom_register(index)
        self.assertIn("missing_holder_reference:disagreements:", str(ctx.exception))

    def test_validate_rejects_drop_ratio_and_reports_decrease(self):
        previous = self._index()
        short_payload = _base_payload(
            profiles=PROFILES[:2],
            current_rows=CURRENT_DOWNLOAD_ROWS[:3],
        )
        current = parse_iom_register_payload(short_payload, now=NOW)
        with self.assertRaises(ValidationError) as ctx:
            validate_iom_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:", str(ctx.exception))
        warnings = validate_iom_register(current, previous, max_drop_ratio=0.95)
        self.assertTrue(any(
            item.startswith("count_decreased:") for item in warnings
        ))


class IomFetchTests(unittest.TestCase):
    def test_fetch_retries_and_rejects_bad_xlsx_or_challenge(self):
        current_html = _profiles_page_html().encode("utf-8")
        former_html = _former_page_html().encode("utf-8")
        xlsx = _make_xlsx([("Sheet1", CURRENT_DOWNLOAD_ROWS)])
        responses = [
            (b"", {"retry-after": "0.01"}, 429),
            (current_html, {"content-type": "text/html; charset=UTF-8"}, 200),
        ]

        def fake_http(url, *, timeout):
            return responses.pop(0)

        sleep_calls = []
        with mock.patch.object(
            iom_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            iom_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            payload, headers, status = iom_register._fetch_bytes_with_retries(
                CURRENT_PROFILES_URL,
                timeout=5,
                max_retries=2,
                label="page:current_profiles",
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload, current_html)
        self.assertEqual(sleep_calls, [0.01])

        with mock.patch.object(
            iom_register,
            "_http_get_once",
            return_value=(b"<html>blocked</html>", {"content-type": "text/html"}, 200),
        ) as http_mock:
            # Page fetch accepts arbitrary HTML; challenge pages are detected
            # by the parser. XLSX fetches reject HTML payloads immediately.
            with self.assertRaises(SourceUnavailable) as ctx:
                iom_register._fetch_bytes_with_retries(
                    CURRENT_XLSX_URL,
                    timeout=5,
                    max_retries=0,
                    expect_xlsx=True,
                    label="download:current",
                )
        self.assertIn("unexpected_response:download:current", str(ctx.exception))

        with mock.patch.object(
            iom_register,
            "_http_get_once",
            return_value=(
                b"<html><title>Just a moment...</title></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                iom_register._fetch_bytes_with_retries(
                    CURRENT_PROFILES_URL,
                    timeout=5,
                    max_retries=0,
                    label="page:current_profiles",
                )
        self.assertIn("challenge_detected:page:current_profiles", str(ctx.exception))

    def test_fetch_payload_requests_pages_and_downloads_in_order(self):
        current_xlsx = _make_xlsx([("Sheet1", CURRENT_DOWNLOAD_ROWS)])
        former_xlsx = _make_xlsx([("Sheet2", FORMER_DOWNLOAD_ROWS)])
        responses = {
            CURRENT_PROFILES_URL: (
                _profiles_page_html().encode("utf-8"),
                {"content-type": "text/html; charset=UTF-8"},
                200,
            ),
            CURRENT_XLSX_URL: (
                current_xlsx,
                {
                    "content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                },
                200,
            ),
            FORMER_HOLDERS_URL: (
                _former_page_html().encode("utf-8"),
                {"content-type": "text/html; charset=UTF-8"},
                200,
            ),
            FORMER_XLSX_URL: (
                former_xlsx,
                {
                    "content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                },
                200,
            ),
        }
        calls = []

        def fake_http(url, *, timeout):
            calls.append(url)
            return responses[url]

        sleep_calls = []
        with mock.patch.object(
            iom_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            iom_register.time, "sleep", side_effect=sleep_calls.append
        ):
            fetched = fetch_iom_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls, [
            CURRENT_PROFILES_URL, CURRENT_XLSX_URL,
            FORMER_HOLDERS_URL, FORMER_XLSX_URL,
        ])
        self.assertEqual(sleep_calls, [0.5, 0.5, 0.5])
        self.assertEqual(len(fetched["requests"]), 4)
        self.assertEqual(
            fetched["downloads"]["current"]["bytes"], current_xlsx
        )
        index = parse_iom_register_payload(fetched, now=NOW)
        self.assertEqual(index["counts"]["licensees"], 6)
        validate_iom_register(index)

        with mock.patch.object(
            iom_register,
            "_http_get_once",
            return_value=(
                b"<html><body>no download link</body></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_iom_payload(timeout=5, request_delay=0, max_retries=0)
        self.assertIn("download_link_missing:current", str(ctx.exception))


class IomPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "iom"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        summary = refresh_iom_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
            keep_raw=True,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["counts"]["licensees"], 6)
        self.assertEqual(summary["counts"]["disagreements"], 9)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], "iom_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "iom")
        self.assertEqual(latest["source_code"], "IOM")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents", "current_profiles", "current_download",
            "former_page", "former_download",
        })
        self.assertEqual(latest["source_url"], CURRENT_PROFILES_URL)
        self.assertEqual(latest["former_holders_url"], FORMER_HOLDERS_URL)
        self.assertIn(CURRENT_XLSX_URL, latest["source_urls"])
        self.assertIn(FORMER_XLSX_URL, latest["source_urls"])
        self.assertTrue(latest["files"]["raw_dir"])
        raw_dir = self.root / latest["files"]["raw_dir"]
        self.assertTrue((raw_dir / "pages" / "current_profiles.html").is_file())
        self.assertTrue((raw_dir / "pages" / "former_holders.html").is_file())
        self.assertTrue((raw_dir / "downloads" / "current.xlsx").is_file())
        self.assertTrue((raw_dir / "downloads" / "former.xlsx").is_file())
        self.assertTrue((raw_dir / "pages.json").is_file())
        self.assertTrue((raw_dir / "downloads.json").is_file())
        self.assertTrue((raw_dir / "requests.json").is_file())

        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["counts"]["disagreements"], 9)
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        for marker in (
            "CURRENT HOLDERS (RECONCILED DOWNLOAD + PROFILES)",
            "FORMER HOLDERS (RECONCILED PAGE + DOWNLOAD)",
            "DISAGREEMENTS (REVIEW REQUIRED)",
            "status_mismatch",
            "Former Conflict Ltd",
        ):
            self.assertIn(marker, text)
        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [json.loads(line)["status"] for line in run_lines], ["published"]
        )
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_iom_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        cosmetic = _base_payload(
            profiles=list(reversed(PROFILES)),
            current_rows=[CURRENT_DOWNLOAD_ROWS[0]] + list(reversed(CURRENT_DOWNLOAD_ROWS[1:])),
            former_page_rows=[FORMER_PAGE_ROWS[0]] + list(reversed(FORMER_PAGE_ROWS[1:])),
            former_rows=[FORMER_DOWNLOAD_ROWS[0]] + list(reversed(FORMER_DOWNLOAD_ROWS[1:])),
            comment="\n<!-- cosmetic -->",
            hidden_sheet=[("TrapSheet", [["Wrong", 1, 2, "Surrendered"]])],
        )
        cosmetic["pages"]["current_profiles"]["url"] = "https://example.com/changed"
        cosmetic["pages"]["current_profiles"]["sha256"] = "e" * 64
        second = refresh_iom_register(
            output_root=self.root,
            payload=cosmetic,
            now=datetime(2026, 12, 25, 13, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["observation_count"], 2)
        self.assertEqual(second["content_hash"], first["content_hash"])
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(latest["first_published_at"], RETRIEVED_AT)
        self.assertEqual(latest["last_observed_at"], "2026-12-25T13:00:00+00:00")
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(
            [json.loads(line)["status"] for line in (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()],
            ["published", "unchanged"],
        )

    def test_refresh_changed_content_publishes_changes(self):
        first = refresh_iom_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        profiles = copy.deepcopy(PROFILES)
        profiles[0]["status"] = "Active"
        profiles[1]["domains"].append("new.example")
        current_rows = copy.deepcopy(CURRENT_DOWNLOAD_ROWS)
        current_rows.append([
            "New Holder Ltd", "Licenced", _excel_serial("2026-01-01"), "Full"
        ])
        former_page = copy.deepcopy(FORMER_PAGE_ROWS)
        former_page.append([
            "New Former Ltd", "01 January 2026", "01 January 2027", "Surrendered"
        ])
        second = refresh_iom_register(
            output_root=self.root,
            payload=_base_payload(
                profiles=profiles,
                current_rows=current_rows,
                former_page_rows=former_page,
            ),
            now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["current_holders_added"], 1)
        self.assertGreaterEqual(changes["domain_links_added_count"], 1)
        self.assertGreaterEqual(changes["former_holders_added"], 1)
        self.assertGreaterEqual(changes["disagreements_removed_count"], 1)
        self.assertGreaterEqual(changes["disagreements_added_count"], 1)
        self.assertEqual(changes["current_holder_status_change_count"], 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_iom_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        smaller = _base_payload(
            profiles=PROFILES[:2],
            current_rows=CURRENT_DOWNLOAD_ROWS[:3],
        )
        with self.assertRaises(ValidationError) as ctx:
            refresh_iom_register(
                output_root=self.root,
                payload=smaller,
                now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
                max_drop_ratio=0.2,
            )
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        broken = _base_payload()
        broken["pages"].pop("former_holders")
        with self.assertRaises(ValidationError) as ctx:
            refresh_iom_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertIn("missing_page:former_holders", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        def failing_fetcher():
            raise SourceUnavailable("fetch_failed:page:current_profiles")

        with self.assertRaises(SourceUnavailable):
            refresh_iom_register(
                output_root=self.root,
                fetcher=failing_fetcher,
                now=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(len(list((self.root / "failed").glob("*.json"))), 3)
        self.assertEqual(first["status"], "published")

    def test_cli_payload_json_with_base64_downloads(self):
        payload = _base_payload()
        serializable = copy.deepcopy(payload)
        for key in ("current", "former"):
            entry = serializable["downloads"][key]
            entry["base64"] = base64.b64encode(entry.pop("bytes")).decode("ascii")
        payload_path = Path(self.tmp.name) / "payload.json"
        payload_path.write_text(json.dumps(serializable), encoding="utf-8")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 0)
        output = json.loads(stdout.getvalue())
        self.assertEqual(output["status"], "published")
        self.assertEqual(output["counts"]["disagreements"], 9)

        bad_path = Path(self.tmp.name) / "bad.json"
        bad_path.write_text(json.dumps({"pages": {}}), encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(bad_path),
            ])
        self.assertEqual(code, 1)
        error = json.loads(stderr.getvalue())
        self.assertEqual(error["status"], "failed")


class IomAdapterTests(unittest.TestCase):
    def test_adapter_profiles_only_matches_domain_and_former_name(self):
        result = IOMAdapter().collect(
            "alpha.example",
            [],
            html=_profiles_page_html(),
            former_html=_former_page_html(),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        record = result["records"][0]
        self.assertEqual(record["holder_name"], "Alpha Gaming Ltd")
        self.assertIsNone(record["license_number"])
        self.assertEqual(record["status"], "suspended")
        self.assertIn("alpha.example", record["domains"])
        self.assertIn("alpha-bet.example", record["domains"])
        self.assertEqual(record["metadata"]["comparison_scope"], "profiles_only_offline")
        self.assertIn("offline_comparison_sources_missing", result["warnings"])

        former = IOMAdapter().collect(
            "unknown.example",
            ["Former One Ltd"],
            html=_profiles_page_html(),
            former_html=_former_page_html(),
        )
        self.assertEqual(former["status"], "completed")
        self.assertEqual(former["record_count"], 1)
        former_record = former["records"][0]
        self.assertTrue(former_record["metadata"]["former_holder"])
        self.assertEqual(former_record["status"], "surrendered")
        self.assertEqual(former_record["source_url"], FORMER_HOLDERS_URL)

    def test_adapter_full_comparison_links_profile_domains_and_reviews(self):
        result = IOMAdapter().collect(
            "shared.example",
            [],
            html=_profiles_page_html(),
            former_html=_former_page_html(),
            current_xlsx=_make_xlsx([("Sheet1", CURRENT_DOWNLOAD_ROWS)]),
            former_xlsx=_make_xlsx([("Sheet2", FORMER_DOWNLOAD_ROWS)]),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 2)
        names = sorted(item["holder_name"] for item in result["records"])
        self.assertEqual(names, ["Beta Holdings Ltd", "Profile Only Ltd"])
        beta = next(
            item for item in result["records"]
            if item["holder_name"] == "Beta Holdings Ltd"
        )
        self.assertEqual(beta["domains"], ["shared.example"])
        self.assertTrue(beta["review_required"])
        self.assertIn("licence_valid_from_mismatch", beta["metadata"]["disagreement_types"])
        self.assertTrue(any(
            item.startswith("source_comparison_disagreements_require_review:")
            for item in result["warnings"]
        ))

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity("iom", CURRENT_PROFILES_URL)
        self.assertTrue(verified["verified"])
        former = source_authenticity("iom", FORMER_HOLDERS_URL)
        self.assertTrue(former["verified"])
        spoof = source_authenticity("iom", "https://spoof.example/register")
        self.assertFalse(spoof["verified"])

        plan = build_regulatory_plan(
            "example.com",
            {
                "exa_research": {
                    "directions": {
                        "licenses": {
                            "content": {
                                "licenses": [{
                                    "authority": "Isle of Man Gambling Supervision Commission",
                                    "jurisdiction": "Isle of Man",
                                    "license_number": "",
                                }]
                            }
                        }
                    }
                },
                "entity_resolution": {},
            },
            entity_resolution={},
            company_name="Example Ltd",
        )
        self.assertIn("iom", plan["selected_source_ids"])

        with mock.patch(
            "Intelligence.regulatory.iom_register.fetch_iom_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = IOMAdapter().collect("example.com", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])


if __name__ == "__main__":
    unittest.main()
