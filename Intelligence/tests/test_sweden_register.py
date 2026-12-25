"""Tests for the Spelinspektionen (Sweden) filtered workbook register flow."""
import base64
import contextlib
import copy
import html
import io
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import sweden_register
from Intelligence.regulatory.routing import (
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import SwedenAdapter
from Intelligence.regulatory.sweden_register import (
    EXPORT_XLSX_URL,
    PARSER_VERSION,
    REGISTER_PAGE_URL,
    SourceUnavailable,
    ValidationError,
    build_sweden_index,
    compute_sweden_changes,
    compute_sweden_content_hash,
    fetch_sweden_payload,
    main,
    parse_sweden_register_html,
    parse_sweden_register_payload,
    parse_sweden_source_payload,
    parse_sweden_workbook_xlsx,
    refresh_sweden_register,
    render_sweden_register_text,
    validate_sweden_register,
)

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-25T12:00:00+00:00"
MODIFIED = "2025-04-14 08:53:11"

HEADERS = [
    "Adress 1", "Adress 2", "Aktör", "Butiks-ID", "Inlösar-ID", "Land",
    "Licens fr.o.m", "Licens t.o.m", "Licenstyp", "Notering",
    "Noteringstyp", "Noteringswebbadress", "Platsadress 1",
    "Platsadress 2", "Platsland", "Platsnamn", "Platspostnr", "Platsstad",
    "Postnr", "Stad", "Status", "Webbadress",
]


def _row(
    operator,
    identifier,
    licence_type,
    *,
    valid_from="2023-01-01",
    valid_to="2028-01-01",
    status="Aktiv",
    website="",
    address="1 Test Street",
    country="Malta",
    postcode="TPO 0001",
    city="Sliema",
):
    values = {header: "" for header in HEADERS}
    values.update({
        "Adress 1": address,
        "Aktör": operator,
        "Inlösar-ID": identifier,
        "Land": country,
        "Licens fr.o.m": valid_from,
        "Licens t.o.m": valid_to,
        "Licenstyp": licence_type,
        "Postnr": postcode,
        "Stad": city,
        "Status": status,
        "Webbadress": website,
    })
    return values


DEFAULT_DATA_ROWS = [
    _row(
        "Operator One AB", "1001", "Kommersiellt online",
        website="www.alpha.se/sv",
    ),
    _row(
        "Operator One AB", "1002", "Kommersiellt vadhållning",
        website="alpha.se",
    ),
    _row(
        "Operator Two Ltd", "2001", "Kommersiellt online",
        valid_from="2024-01-01", valid_to="",
        website="App: GGPoker",
    ),
    _row(
        "Operator Two Ltd", "2002", "Kommersiellt vadhållning",
        valid_from="2024-01-01", valid_to="2027-01-01",
        website="beta.example",
    ),
    _row(
        "Operator Three AB", "3001", "Kommersiellt online",
        valid_from="2025-01-01", valid_to="2030-01-01",
        status="Avstängd", website="gamma.se",
    ),
    _row(
        "Casino Excluded AB", "9001", "Landbaserat kasinospel",
        website="casino.example",
    ),
    _row(
        "Lottery Excluded AB", "9002", "Statligt lotteri",
        website="lottery.example",
    ),
    _row(
        "Software Excluded AB", "9003", "Spelprogramvara",
        website="software.example",
    ),
]


def _worksheet_xml(rows, shared_strings, shared_map, *, use_shared=True):
    row_xml = []
    for row_index, row in enumerate(rows, 1):
        cells = []
        for col_index, value in enumerate(row):
            if value is None or value == "":
                continue
            col = ""
            n = col_index + 1
            while n:
                n, rem = divmod(n - 1, 26)
                col = chr(65 + rem) + col
            ref = f"{col}{row_index}"
            if isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            elif use_shared:
                if value not in shared_map:
                    shared_map[value] = len(shared_strings)
                    shared_strings.append(value)
                cells.append(
                    f'<c r="{ref}" t="s"><v>{shared_map[value]}</v></c>'
                )
            else:
                cells.append(
                    f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
                    f"{html.escape(str(value), quote=False)}</t></is></c>"
                )
        row_xml.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/'
        'spreadsheetml/2006/main"><sheetData>'
        + "".join(row_xml)
        + "</sheetData></worksheet>"
    )


def _make_xlsx(
    data_rows,
    *,
    headers=None,
    hidden_data_rows=None,
    use_shared=True,
):
    headers = HEADERS if headers is None else headers
    rows = [headers] + [
        [row.get(header, "") for header in headers]
        for row in data_rows
    ]
    sheets = [("Licenses", rows)]
    if hidden_data_rows is not None:
        hidden_rows = [headers] + [
            [row.get(header, "") for header in headers]
            for row in hidden_data_rows
        ]
        sheets.append(("HiddenTrap", hidden_rows))
    shared_strings = []
    shared_map = {}
    sheet_tags = []
    rels = []
    sheet_xmls = []
    for index, (name, sheet_rows) in enumerate(sheets, 1):
        state = ' state="hidden"' if name == "HiddenTrap" else ""
        sheet_tags.append(
            f'<sheet name="{name}" sheetId="{index}"{state} r:id="rId{index}"/>'
        )
        rels.append(
            f'<Relationship Id="rId{index}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/worksheet" '
            f'Target="worksheets/sheet{index}.xml"/>'
        )
        sheet_xmls.append(
            _worksheet_xml(
                sheet_rows, shared_strings, shared_map, use_shared=use_shared
            )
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
    shared_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">'
        + "".join(
            f'<si><t xml:space="preserve">{html.escape(item, quote=False)}</t></si>'
            for item in shared_strings
        )
        + "</sst>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        if use_shared:
            archive.writestr("xl/sharedStrings.xml", shared_xml)
        for index, xml_text in enumerate(sheet_xmls, 1):
            archive.writestr(f"xl/worksheets/sheet{index}.xml", xml_text)
    return buffer.getvalue()


def _page_html(*, comment="", modified=MODIFIED):
    return (
        "<!doctype html><html lang=\"sv\"><head>"
        "<title> Licensregister</title>"
        f'<link rel="canonical" href="{REGISTER_PAGE_URL}">'
        f'<meta name="article:modified_time" content="{modified}">'
        '<meta name="description" content="Aktiva spellicenser &amp; tillstånd, även spelplatser och webbadresser.">'
        "</head><body>"
        "<div>Vi använder cookies på vår webbplats.</div>"
        "<main><h1>Licensregister</h1>"
        "<p>I licensregistret finns alla aktörer som har giltig licens eller "
        "tillstånd. Här finns även webbadresser till spelsidor för aktörer med "
        "online- eller vadhållningslicens.</p>"
        '<div data-component="license-registry-list" '
        'data-holderdetailpageurl="/licens-o-tillstand/licensregister/licenshallare/"></div>'
        "</main><footer><p>Spelinspektionen footer text.</p></footer>"
        f"{comment}</body></html>"
    )


def _base_payload(
    *,
    data_rows=None,
    workbook_bytes=None,
    page_html=None,
    comment="",
    hidden_data_rows=None,
):
    return {
        "source_url": REGISTER_PAGE_URL,
        "workbook_url": EXPORT_XLSX_URL,
        "retrieved_at": RETRIEVED_AT,
        "pages": {
            "register_page": {
                "url": REGISTER_PAGE_URL,
                "html": page_html or _page_html(comment=comment),
            }
        },
        "downloads": {
            "workbook": {
                "url": EXPORT_XLSX_URL,
                "filename": "spelaktorer.xlsx",
                "bytes": workbook_bytes or _make_xlsx(
                    DEFAULT_DATA_ROWS if data_rows is None else data_rows,
                    hidden_data_rows=hidden_data_rows,
                ),
            }
        },
    }


class SwedenParsingTests(unittest.TestCase):
    def test_parse_register_page_metadata_and_main_intro(self):
        parsed = parse_sweden_register_html(
            _page_html(), source_url=REGISTER_PAGE_URL
        )
        self.assertEqual(parsed["title"], "Licensregister")
        self.assertEqual(parsed["canonical_url"], REGISTER_PAGE_URL)
        self.assertEqual(parsed["page_modified_at"], MODIFIED)
        self.assertEqual(parsed["heading"], "Licensregister")
        self.assertIn("I licensregistret finns alla aktörer", parsed["intro_text"])
        self.assertNotIn("cookies", parsed["intro_text"])
        self.assertNotIn("footer text", parsed["intro_text"])
        self.assertTrue(parsed["has_registry_component"])
        self.assertEqual(parsed["warnings"], [])

        missing_component = parse_sweden_register_html(
            "<html><body><h1>Licensregister</h1></body></html>"
        )
        self.assertIn(
            "license_registry_component_missing", missing_component["warnings"]
        )

        with self.assertRaises(ValidationError) as ctx:
            parse_sweden_register_html(
                "<html><head><title>Just a moment...</title></head>"
                "<body>Enable JavaScript and cookies to continue</body></html>"
            )
        self.assertIn("challenge_detected:register_page", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_sweden_register_html("<html><body>other</body></html>")
        self.assertIn("unexpected_page:register_page", str(ctx.exception))

    def test_parse_workbook_filters_commercial_classes_and_preserves_rows(self):
        payload = _make_xlsx(
            DEFAULT_DATA_ROWS,
            hidden_data_rows=[_row(
                "Hidden Trap AB", "9999", "Kommersiellt online",
                website="hidden.example",
            )],
        )
        parsed = parse_sweden_workbook_xlsx(payload)
        self.assertEqual(parsed["sheet_name"], "Licenses")
        self.assertEqual(parsed["total_rows"], 8)
        self.assertEqual(parsed["filtered_rows"], 5)
        self.assertEqual(parsed["excluded_rows"], 3)
        self.assertEqual(parsed["class_counts_included"], {
            "commercial_betting": 2,
            "commercial_online": 3,
        })
        self.assertEqual(parsed["excluded_class_counts"], {
            "Landbaserat kasinospel": 1,
            "Spelprogramvara": 1,
            "Statligt lotteri": 1,
        })
        self.assertNotIn(
            "Hidden Trap AB",
            [row["operator_name"] for row in parsed["rows"]],
        )
        self.assertEqual(
            parsed["filter"]["included_licence_classes"],
            ["commercial_online", "commercial_betting"],
        )
        first = parsed["rows"][0]
        self.assertEqual(first["operator_name"], "Operator One AB")
        self.assertEqual(first["licence_identifier"], "1001")
        self.assertEqual(first["licence_class"], "commercial_online")
        self.assertEqual(first["licence_type_id"], 20)
        self.assertEqual(first["valid_from"], "2023-01-01")
        self.assertEqual(first["valid_to"], "2028-01-01")
        self.assertEqual(first["status"], "active")
        self.assertEqual(first["website"]["host"], "www.alpha.se")
        self.assertEqual(first["website"]["domain"], "alpha.se")
        self.assertEqual(first["website"]["path"], "/sv")
        self.assertEqual(first["source_row_index"], 1)
        self.assertEqual(first["raw_fields"]["Licenstyp"], "Kommersiellt online")

        invalid = next(
            row for row in parsed["rows"]
            if row["licence_identifier"] == "2001"
        )
        self.assertIsNone(invalid["website"])
        self.assertEqual(invalid["website_status"], "non_domain_value")
        self.assertEqual(invalid["website_raw"], "App: GGPoker")
        self.assertIsNone(invalid["valid_to"])
        self.assertTrue(invalid["is_open_ended"])
        self.assertIn(
            "non_domain_website_value:Operator Two Ltd:App: GGPoker",
            parsed["warnings"],
        )
        suspended = next(
            row for row in parsed["rows"]
            if row["licence_identifier"] == "3001"
        )
        self.assertEqual(suspended["status"], "suspended")
        self.assertEqual(suspended["status_text"], "Avstängd")

    def test_parse_workbook_rejects_bad_payloads_and_empty_filter(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_sweden_workbook_xlsx(b"not a zip")
        self.assertIn("invalid_xlsx_payload", str(ctx.exception))

        bad_headers = _make_xlsx(
            [{"Aktör": "Test", "Licenstyp": "Kommersiellt online"}],
            headers=["Aktör", "Licenstyp"],
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_sweden_workbook_xlsx(bad_headers)
        self.assertIn("missing_headers:workbook:", str(ctx.exception))

        excluded_only = _make_xlsx([
            _row("Casino Only AB", "1", "Landbaserat kasinospel"),
        ])
        with self.assertRaises(ValidationError) as ctx:
            parse_sweden_workbook_xlsx(excluded_only)
        self.assertIn("empty_filtered_table:workbook", str(ctx.exception))


class SwedenIndexTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_sweden_register_payload(payload or _base_payload(), now=NOW)

    def test_build_index_groups_commercial_licences_and_domains(self):
        index = self._index()
        self.assertEqual(index["schema"], "sweden_register/1")
        self.assertEqual(index["source_code"], "SE")
        self.assertEqual(index["source_id"], "spelinspektionen")
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        counts = index["counts"]
        self.assertEqual(counts["workbook_total_rows"], 8)
        self.assertEqual(counts["workbook_filtered_rows"], 5)
        self.assertEqual(counts["workbook_excluded_rows"], 3)
        self.assertEqual(counts["operators"], 3)
        self.assertEqual(counts["licences"], 5)
        self.assertEqual(counts["licence_domains"], 4)
        self.assertEqual(counts["unique_domains"], 3)
        self.assertEqual(counts["domains_with_multiple_licences"], 1)
        self.assertEqual(counts["domains_with_multiple_operators"], 0)
        self.assertEqual(counts["commercial_online_licences"], 3)
        self.assertEqual(counts["commercial_betting_licences"], 2)
        self.assertEqual(counts["active_licences"], 4)
        self.assertEqual(counts["inactive_or_other_status_licences"], 1)
        self.assertEqual(counts["licences_without_domain"], 1)
        self.assertEqual(counts["licences_without_expiry"], 1)
        self.assertEqual(counts["licences_with_non_domain_website_value"], 1)
        self.assertEqual(counts["licences_with_review_required"], 1)
        self.assertEqual(counts["operators_with_review_required"], 1)
        filter_meta = index["filter"]
        self.assertTrue(filter_meta["applied"])
        self.assertEqual(filter_meta["workbook_excluded_rows"], 3)
        self.assertEqual(
            filter_meta["included_licence_classes"],
            ["commercial_online", "commercial_betting"],
        )
        self.assertEqual(filter_meta["class_counts_all"], {
            "Kommersiellt online": 3,
            "Kommersiellt vadhållning": 2,
            "Landbaserat kasinospel": 1,
            "Spelprogramvara": 1,
            "Statligt lotteri": 1,
        })
        one = next(
            operator for operator in index["operators"]
            if operator["operator_name"] == "Operator One AB"
        )
        self.assertEqual(one["licence_count"], 2)
        self.assertEqual(one["licence_numbers"], ["1001", "1002"])
        self.assertEqual(one["domain_names"], ["alpha.se"])
        self.assertEqual(
            one["licence_classes"],
            ["commercial_betting", "commercial_online"],
        )
        online = next(
            licence for licence in one["licences"]
            if licence["licence_identifier"] == "1001"
        )
        self.assertEqual(online["licence_class"], "commercial_online")
        self.assertEqual(online["licence_type_text"], "Kommersiellt online")
        self.assertEqual(online["domains"][0]["raw"], "www.alpha.se/sv")
        self.assertEqual(online["domains"][0]["path"], "/sv")
        self.assertEqual(online["source_row_indexes"], [1])
        alpha = next(
            domain for domain in index["domains"]
            if domain["domain"] == "alpha.se"
        )
        self.assertEqual(alpha["licence_count"], 2)
        self.assertEqual(alpha["operator_count"], 1)
        self.assertEqual(alpha["link_count"], 2)
        self.assertTrue(alpha["is_multi_licence"])
        self.assertFalse(alpha["is_multi_operator"])
        self.assertEqual(
            alpha["licence_classes"],
            ["commercial_betting", "commercial_online"],
        )
        two = next(
            operator for operator in index["operators"]
            if operator["operator_name"] == "Operator Two Ltd"
        )
        self.assertTrue(two["review_required"])
        online_two = next(
            licence for licence in two["licences"]
            if licence["licence_identifier"] == "2001"
        )
        self.assertEqual(online_two["domains"], [])
        self.assertTrue(online_two["is_open_ended"])
        self.assertTrue(online_two["review_required"])
        self.assertEqual(
            online_two["website_status_counts"], {"non_domain_value": 1}
        )
        three = next(
            operator for operator in index["operators"]
            if operator["operator_name"] == "Operator Three AB"
        )
        self.assertEqual(three["licences"][0]["status"], "suspended")
        self.assertTrue(validate_sweden_register(index) == [])

        text = render_sweden_register_text(index)
        for marker in (
            "OPERATORS AND LICENCES",
            "DOMAINS",
            "WORKBOOK FILTER SUMMARY",
            "Total workbook rows: 8",
            "Included commercial rows: 5",
            "Excluded rows: 3",
            "Operator One AB",
            "Kommersiellt vadhållning",
            "Non-domain website value: App: GGPoker",
        ):
            self.assertIn(marker, text)

    def test_content_hash_ignores_cosmetic_and_row_order_changes(self):
        source = parse_sweden_source_payload(_base_payload(), now=NOW)
        first_hash, components = compute_sweden_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {
            "documents", "workbook_summary", "workbook_rows",
        })
        cosmetic_payload = _base_payload(
            data_rows=list(reversed(DEFAULT_DATA_ROWS)),
            comment="\n<!-- cosmetic wrapper -->",
        )
        cosmetic_payload["pages"]["register_page"]["url"] = "https://example.com/changed"
        cosmetic_payload["pages"]["register_page"]["sha256"] = "f" * 64
        cosmetic_payload["downloads"]["workbook"]["url"] = "https://example.com/changed.xlsx"
        second_hash, second_components = compute_sweden_content_hash(
            parse_sweden_source_payload(cosmetic_payload, now=NOW)
        )
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        changed_rows = copy.deepcopy(DEFAULT_DATA_ROWS)
        changed_rows[0]["Webbadress"] = "www.alpha-new.se"
        changed = _base_payload(data_rows=changed_rows)
        third_hash, third_components = compute_sweden_content_hash(
            parse_sweden_source_payload(changed, now=NOW)
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(
            third_components["workbook_rows"], components["workbook_rows"]
        )
        self.assertEqual(
            third_components["workbook_summary"],
            components["workbook_summary"],
        )

        excluded_added = copy.deepcopy(DEFAULT_DATA_ROWS)
        excluded_added.append(_row(
            "Another Excluded AB", "9004", "Allmännytta bingo",
            website="bingo.example",
        ))
        fourth_hash, fourth_components = compute_sweden_content_hash(
            parse_sweden_source_payload(
                _base_payload(data_rows=excluded_added), now=NOW
            )
        )
        self.assertNotEqual(fourth_hash, first_hash)
        self.assertNotEqual(
            fourth_components["workbook_summary"],
            components["workbook_summary"],
        )
        self.assertEqual(
            fourth_components["workbook_rows"],
            components["workbook_rows"],
        )


class SwedenValidationTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_sweden_register_payload(payload or _base_payload(), now=NOW)

    def test_validate_rejects_corrupt_index(self):
        index = self._index()
        index["counts"]["licences"] = 99
        with self.assertRaises(ValidationError) as ctx:
            validate_sweden_register(index)
        self.assertIn("count_mismatch:licences", str(ctx.exception))

        index = self._index()
        index["tables"]["workbook"]["present"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_sweden_register(index)
        self.assertIn("missing_required_page:workbook", str(ctx.exception))

        index = self._index()
        index["filter"]["applied"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_sweden_register(index)
        self.assertIn("missing_filter_metadata", str(ctx.exception))

        index = self._index()
        index["licences"][0]["licence_class"] = "land_based_casino"
        with self.assertRaises(ValidationError) as ctx:
            validate_sweden_register(index)
        self.assertIn("unexpected_licence_class:licences:", str(ctx.exception))

        index = self._index()
        index["licences"][0]["domains"][0]["domain"] = "wrong.example"
        with self.assertRaises(ValidationError) as ctx:
            validate_sweden_register(index)
        self.assertIn("domain_mismatch:licences:", str(ctx.exception))

        index = self._index()
        index["licence_domains"][0]["operator_id"] = "se-operator-missing"
        with self.assertRaises(ValidationError) as ctx:
            validate_sweden_register(index)
        self.assertIn("operator_id_mismatch:licence_domains:", str(ctx.exception))

        index = self._index()
        index["licences"].append(copy.deepcopy(index["licences"][0]))
        with self.assertRaises(ValidationError) as ctx:
            validate_sweden_register(index)
        self.assertIn("duplicate_identifier:licences:", str(ctx.exception))

    def test_validate_rejects_drop_ratio_and_reports_decrease(self):
        previous = self._index()
        current = parse_sweden_register_payload(
            _base_payload(data_rows=DEFAULT_DATA_ROWS[:2]), now=NOW
        )
        with self.assertRaises(ValidationError) as ctx:
            validate_sweden_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:", str(ctx.exception))
        warnings = validate_sweden_register(current, previous, max_drop_ratio=0.95)
        self.assertTrue(any(
            item.startswith("count_decreased:") for item in warnings
        ))


class SwedenFetchTests(unittest.TestCase):
    def test_fetch_retries_and_rejects_challenge_or_invalid_xlsx(self):
        page_bytes = _page_html().encode("utf-8")
        responses = [
            (b"", {"retry-after": "0.01"}, 429),
            (page_bytes, {"content-type": "text/html; charset=utf-8"}, 200),
        ]

        def fake_http(url, *, timeout):
            return responses.pop(0)

        sleep_calls = []
        with mock.patch.object(
            sweden_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            sweden_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            payload, headers, status = sweden_register._fetch_bytes_with_retries(
                REGISTER_PAGE_URL,
                timeout=5,
                max_retries=2,
                label="page:register_page",
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload, page_bytes)
        self.assertEqual(sleep_calls, [0.01])

        with mock.patch.object(
            sweden_register,
            "_http_get_once",
            return_value=(
                b"<html><title>Just a moment...</title></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                sweden_register._fetch_bytes_with_retries(
                    REGISTER_PAGE_URL,
                    timeout=5,
                    max_retries=0,
                    label="page:register_page",
                )
        self.assertIn("challenge_detected:page:register_page", str(ctx.exception))

        with mock.patch.object(
            sweden_register,
            "_http_get_once",
            return_value=(b"<html>not xlsx</html>", {"content-type": "text/html"}, 200),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                sweden_register._fetch_bytes_with_retries(
                    EXPORT_XLSX_URL,
                    timeout=5,
                    max_retries=0,
                    expect_xlsx=True,
                    label="download:workbook",
                )
        self.assertIn("unexpected_response:download:workbook", str(ctx.exception))

    def test_fetch_payload_requests_page_then_workbook(self):
        workbook = _make_xlsx(DEFAULT_DATA_ROWS)
        responses = {
            REGISTER_PAGE_URL: (
                _page_html().encode("utf-8"),
                {"content-type": "text/html; charset=utf-8"},
                200,
            ),
            EXPORT_XLSX_URL: (
                workbook,
                {
                    "content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "content-disposition": 'attachment; filename="spelaktorer_2026-12-25.xlsx"',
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
            sweden_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            sweden_register.time, "sleep", side_effect=sleep_calls.append
        ):
            fetched = fetch_sweden_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls, [REGISTER_PAGE_URL, EXPORT_XLSX_URL])
        self.assertEqual(sleep_calls, [0.5])
        self.assertEqual(len(fetched["requests"]), 2)
        self.assertEqual(
            fetched["downloads"]["workbook"]["filename"],
            "spelaktorer_2026-12-25.xlsx",
        )
        self.assertEqual(fetched["downloads"]["workbook"]["bytes"], workbook)
        index = parse_sweden_register_payload(fetched, now=NOW)
        self.assertEqual(index["counts"]["licences"], 5)
        validate_sweden_register(index)


class SwedenPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "sweden"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        summary = refresh_sweden_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
            keep_raw=True,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["counts"]["workbook_total_rows"], 8)
        self.assertEqual(summary["counts"]["workbook_filtered_rows"], 5)
        self.assertEqual(summary["counts"]["licences"], 5)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], "sweden_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "spelinspektionen")
        self.assertEqual(latest["source_code"], "SE")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents", "workbook_summary", "workbook_rows",
        })
        self.assertEqual(latest["source_url"], REGISTER_PAGE_URL)
        self.assertEqual(latest["workbook_url"], EXPORT_XLSX_URL)
        self.assertEqual(latest["filter"]["workbook_excluded_rows"], 3)
        self.assertTrue(latest["files"]["raw_dir"])
        raw_dir = self.root / latest["files"]["raw_dir"]
        self.assertTrue((raw_dir / "pages" / "register_page.html").is_file())
        self.assertTrue((raw_dir / "downloads" / "workbook.xlsx").is_file())
        self.assertTrue((raw_dir / "pages.json").is_file())
        self.assertTrue((raw_dir / "downloads.json").is_file())
        self.assertTrue((raw_dir / "requests.json").is_file())
        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["counts"]["licences"], 5)
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        for marker in (
            "OPERATORS AND LICENCES",
            "WORKBOOK FILTER SUMMARY",
            "Operator One AB",
            "Kommersiellt vadhållning",
            "Excluded rows: 3",
        ):
            self.assertIn(marker, text)
        self.assertEqual(
            [json.loads(line)["status"] for line in (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()],
            ["published"],
        )
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_sweden_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        cosmetic = _base_payload(
            data_rows=list(reversed(DEFAULT_DATA_ROWS)),
            comment="\n<!-- cosmetic -->",
        )
        cosmetic["pages"]["register_page"]["url"] = "https://example.com/changed"
        cosmetic["pages"]["register_page"]["sha256"] = "e" * 64
        second = refresh_sweden_register(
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

    def test_refresh_changed_content_publishes_changes(self):
        first = refresh_sweden_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        changed_rows = copy.deepcopy(DEFAULT_DATA_ROWS)
        changed_rows[0]["Webbadress"] = "www.alpha-new.se"
        changed_rows[2]["Licens t.o.m"] = "2028-12-31"
        changed_rows[4]["Status"] = "Aktiv"
        changed_rows.append(_row(
            "Operator Four AB", "4001", "Kommersiellt online",
            website="delta.se",
        ))
        second = refresh_sweden_register(
            output_root=self.root,
            payload=_base_payload(data_rows=changed_rows),
            now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["operators_added"], 1)
        self.assertEqual(changes["licences_added"], 1)
        self.assertGreaterEqual(changes["licence_status_change_count"], 1)
        self.assertGreaterEqual(changes["licence_date_change_count"], 1)
        self.assertGreaterEqual(changes["licence_domains_added_count"], 2)
        self.assertGreaterEqual(changes["licence_domains_removed_count"], 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_sweden_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        smaller = _base_payload(data_rows=DEFAULT_DATA_ROWS[:2])
        with self.assertRaises(ValidationError) as ctx:
            refresh_sweden_register(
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
        broken["pages"].pop("register_page")
        with self.assertRaises(ValidationError) as ctx:
            refresh_sweden_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertIn("missing_page:register_page", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        def failing_fetcher():
            raise SourceUnavailable("fetch_failed:page:register_page")

        with self.assertRaises(SourceUnavailable):
            refresh_sweden_register(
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

    def test_cli_payload_json_with_base64_workbook(self):
        payload = _base_payload()
        serializable = copy.deepcopy(payload)
        workbook_entry = serializable["downloads"]["workbook"]
        workbook_entry["base64"] = base64.b64encode(
            workbook_entry.pop("bytes")
        ).decode("ascii")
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
        self.assertEqual(output["counts"]["licences"], 5)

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


class SwedenAdapterTests(unittest.TestCase):
    def test_adapter_matches_domain_to_commercial_licences(self):
        result = SwedenAdapter().collect(
            "alpha.se",
            [],
            html=_page_html(),
            workbook=_make_xlsx(DEFAULT_DATA_ROWS),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 2)
        numbers = sorted(item["license_number"] for item in result["records"])
        self.assertEqual(numbers, ["1001", "1002"])
        for record in result["records"]:
            self.assertEqual(record["holder_name"], "Operator One AB")
            self.assertEqual(record["domains"], ["alpha.se"])
            self.assertEqual(record["entity_match_basis"], "domain")
            self.assertIn(
                record["metadata"]["licence_class"],
                {"commercial_online", "commercial_betting"},
            )
            self.assertFalse(record["metadata"]["source_comparison_review_required"])
        betting = next(
            item for item in result["records"]
            if item["license_number"] == "1002"
        )
        self.assertEqual(betting["metadata"]["licence_class"], "commercial_betting")
        self.assertEqual(betting["license_type"], "Kommersiellt vadhållning")

    def test_adapter_name_match_preserves_review_for_non_domain_website(self):
        result = SwedenAdapter().collect(
            "unknown.example",
            ["Operator Two Ltd"],
            html=_page_html(),
            workbook=_make_xlsx(DEFAULT_DATA_ROWS),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 2)
        online = next(
            item for item in result["records"]
            if item["license_number"] == "2001"
        )
        self.assertEqual(online["domains"], [])
        self.assertTrue(online["review_required"])
        self.assertEqual(
            online["metadata"]["website_status_counts"],
            {"non_domain_value": 1},
        )
        betting = next(
            item for item in result["records"]
            if item["license_number"] == "2002"
        )
        self.assertEqual(betting["domains"], ["beta.example"])
        self.assertFalse(betting["review_required"])
        self.assertIn(
            "non_domain_website_value:Operator Two Ltd:App: GGPoker",
            result["warnings"],
        )

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity("spelinspektionen", REGISTER_PAGE_URL)
        self.assertTrue(verified["verified"])
        workbook = source_authenticity(
            "spelinspektionen", EXPORT_XLSX_URL
        )
        self.assertTrue(workbook["verified"])
        spoof = source_authenticity(
            "spelinspektionen", "https://spoof.example/registry"
        )
        self.assertFalse(spoof["verified"])

        plan = build_regulatory_plan(
            "example.com",
            {
                "exa_research": {
                    "directions": {
                        "licenses": {
                            "content": {
                                "licenses": [{
                                    "authority": "Spelinspektionen",
                                    "jurisdiction": "Sweden",
                                    "license_number": "23Si773",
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
        self.assertIn("spelinspektionen", plan["selected_source_ids"])

        with mock.patch(
            "Intelligence.regulatory.sweden_register.fetch_sweden_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = SwedenAdapter().collect("example.com", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])


if __name__ == "__main__":
    unittest.main()
