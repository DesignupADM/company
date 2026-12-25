"""Tests for the iGaming Ontario directory / AGCO separation flow."""
import contextlib
import copy
import html
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import ontario_register
from Intelligence.regulatory.ontario_register import (
    AGCO_OPERATORS_URL,
    ONTARIO_OPERATORS_URL,
    PARSER_VERSION,
    SourceUnavailable,
    ValidationError,
    build_ontario_index,
    compute_ontario_changes,
    compute_ontario_content_hash,
    fetch_ontario_payload,
    main,
    parse_agco_page_html,
    parse_ontario_operators_html,
    parse_ontario_register_payload,
    parse_ontario_source_payload,
    refresh_ontario_register,
    render_ontario_register_text,
    validate_ontario_register,
)
from Intelligence.regulatory.routing import (
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import OntarioAdapter

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-25T12:00:00+00:00"
MODIFIED = "2026-12-07T15:33:05-05:00"
AGCO_STATEMENT = (
    "A directory of all fully registered and authorized Operators and their "
    "igaming sites is available via the iGaming Ontario website."
)

OPERATORS = [
    {
        "name": "Operator One Ltd",
        "sites": [
            {
                "brand": "Alpha Casino",
                "display": "Play Alpha Casino",
                "url": "https://www.alpha.example/en/home?src=on",
                "offerings": ["Casino", "Sports Betting"],
                "logo": "/sites/default/files/alpha.png",
            },
            {
                "brand": "Beta Sports",
                "display": "Play Beta Sports",
                "url": "https://beta.example/on",
                "offerings": ["Sports Betting"],
                "logo": "/sites/default/files/beta.png",
            },
        ],
    },
    {
        "name": "Operator Two Inc.",
        "sites": [{
            "brand": "Shared Site",
            "display": "Play Shared Site",
            "url": "https://shared.example/",
            "offerings": ["Poker", "Casino"],
            "logo": "/sites/default/files/shared-two.png",
        }],
    },
    {
        "name": "Operator Three LLC",
        "sites": [{
            "brand": "Shared CA",
            "display": "Play Shared CA",
            "url": "https://www.shared.example/ca",
            "offerings": ["Casino"],
            "logo": "/sites/default/files/shared-three.png",
        }],
    },
]

AGCO_REGISTRATIONS = [
    {
        "company_name": "Operator One Ltd",
        "registration_number": "ON-REG-001",
        "registration_type": "Internet Gaming Operator",
        "registration_status": "Active",
        "effective_date": "2022-04-04",
        "expiry_date": "2029-04-04",
        "domains": ["alpha.example"],
    },
    {
        "company_name": "Operator Two Inc.",
        "registration_number": "ON-REG-002",
        "registration_type": "Internet Gaming Operator",
        "registration_status": "Suspended",
        "effective_date": "2022-04-04",
        "expiry_date": "2029-04-04",
        "domains": ["shared.example"],
    },
    {
        "company_name": "Ghost AGCO Ltd",
        "registration_number": "ON-REG-003",
        "registration_type": "Internet Gaming Operator",
        "registration_status": "Active",
        "effective_date": "2023-01-01",
        "expiry_date": "2030-01-01",
        "domains": ["ghost.example"],
    },
]


def _directory_html(
    operators=None,
    *,
    declared_operators=3,
    declared_sites=4,
    comment="",
    title="Operators | iGaming Ontario",
    canonical=ONTARIO_OPERATORS_URL,
    modified=MODIFIED,
):
    operators = OPERATORS if operators is None else operators
    blocks = []
    for operator in operators:
        items = []
        for site in operator["sites"]:
            offerings = "".join(
                f"<li>{html.escape(value)}</li>"
                for value in site.get("offerings") or []
            )
            aria = "Play " + site["brand"]
            if site.get("offerings"):
                aria += ", " + ", ".join(site["offerings"])
            logo = site.get("logo") or ""
            items.append(
                '<li class="operator-item">'
                f'<a href="{html.escape(site["url"])}" class="operator-item__link" '
                f'aria-label="{html.escape(aria)}">'
                '<div class="views-field views-field-field-logo-1"><div class="field-content">'
                f'<img loading="lazy" src="{html.escape(logo)}" alt="" />'
                '</div></div>'
                '<div class="views-field views-field-field-offerings"><div class="field-content">'
                f'<div class="item-list"><ul>{offerings}</ul></div>'
                '</div></div>'
                '<div class="views-field views-field-title-1">'
                f'<span class="field-content">{html.escape(site.get("display") or ("Play " + site["brand"]))}</span>'
                '</div></a></li>'
            )
        blocks.append(
            f'<div><h3>{html.escape(operator["name"])}</h3>'
            f'<ul class="operator-list-operators">{"".join(items)}</ul></div>'
        )
    summary = ""
    if declared_operators is not None or declared_sites is not None:
        counts = []
        if declared_operators is not None:
            counts.append(
                f'<p class="regulated-operators-summary__count">'
                f'Number of Operators: {declared_operators}</p>'
            )
        if declared_sites is not None:
            counts.append(
                f'<p class="regulated-operators-summary__count">'
                f'Number of Gaming Websites: {declared_sites}</p>'
            )
        summary = (
            '<section class="regulated-operators-summary">'
            '<div class="regulated-operators-summary__intro">'
            '<h2>Use this directory of all iGaming sites offered by regulated '
            'Operators contracted by iGaming Ontario.</h2></div>'
            f'{"".join(counts)}</section>'
        )
    return (
        "<!doctype html><html><head>"
        f"<title>{html.escape(title)}</title>"
        f'<link rel="canonical" href="{canonical}">'
        f'<meta property="article:modified_time" content="{modified}">'
        "</head><body>"
        "<h1>What sites are regulated for play in Ontario?</h1>"
        f"{summary}"
        '<div class="view view-regulated-sites">'
        + "".join(blocks)
        + f"</div>{comment}</body></html>"
    )


def _agco_html(
    *,
    statement=AGCO_STATEMENT,
    directory_url="https://igamingontario.ca/en/player/regulated-igaming-market",
    table_rows=None,
    comment="",
    title="List of Registered Internet Gaming Operators | Alcohol and Gaming Commission of Ontario",
):
    statement_html = html.escape(statement)
    statement_html = statement_html.replace(
        "iGaming Ontario website",
        f'<a href="{directory_url}">iGaming Ontario website</a>',
    )
    table_html = ""
    if table_rows is not None:
        headers = table_rows[0]
        body = "".join(
            "<tr>" + "".join(f"<td>{html.escape(str(cell))}</td>" for cell in row)
            + "</tr>"
            for row in table_rows[1:]
        )
        table_html = (
            "<table><thead><tr>"
            + "".join(f"<th>{html.escape(str(cell))}</th>" for cell in headers)
            + f"</tr></thead><tbody>{body}</tbody></table>"
        )
    return (
        "<!doctype html><html><head>"
        f"<title>{html.escape(title)}</title>"
        f'<link rel="canonical" href="{AGCO_OPERATORS_URL}">'
        "</head><body><main>"
        "<h1>List of Registered Internet Gaming Operators</h1>"
        f"<article><p>{statement_html}</p>{table_html}</article>"
        f"</main>{comment}</body></html>"
    )


def _base_payload(
    *,
    operators=None,
    declared_operators=3,
    declared_sites=4,
    agco_html=None,
    agco_registrations=None,
    comment="",
    directory_url=None,
):
    return {
        "source_url": ONTARIO_OPERATORS_URL,
        "agco_url": AGCO_OPERATORS_URL,
        "retrieved_at": RETRIEVED_AT,
        "pages": {
            "igaming_ontario_directory": {
                "url": directory_url or ONTARIO_OPERATORS_URL,
                "html": _directory_html(
                    operators,
                    declared_operators=declared_operators,
                    declared_sites=declared_sites,
                    comment=comment,
                ),
            },
            "agco_operator_register_page": {
                "url": AGCO_OPERATORS_URL,
                "html": agco_html or _agco_html(comment=comment),
            },
        },
        "agco_registrations": list(agco_registrations or []),
    }


class OntarioParsingTests(unittest.TestCase):
    def test_parse_directory_preserves_operators_sites_offerings_and_summary(self):
        parsed = parse_ontario_operators_html(
            _directory_html(), source_url=ONTARIO_OPERATORS_URL
        )
        self.assertEqual(parsed["title"], "Operators | iGaming Ontario")
        self.assertEqual(parsed["canonical_url"], ONTARIO_OPERATORS_URL)
        self.assertEqual(parsed["page_modified_at"], MODIFIED)
        self.assertEqual(
            parsed["heading"], "What sites are regulated for play in Ontario?"
        )
        self.assertIn("contracted by iGaming Ontario", parsed["intro_text"])
        self.assertEqual(parsed["declared_operator_count"], 3)
        self.assertEqual(parsed["declared_gaming_website_count"], 4)
        self.assertEqual(len(parsed["operators"]), 3)
        self.assertEqual(len(parsed["sites"]), 4)

        one = parsed["operators"][0]
        self.assertEqual(one["operator_name"], "Operator One Ltd")
        self.assertTrue(one["directory_present"])
        self.assertEqual(one["directory_presence"]["listed"], True)
        self.assertEqual(one["site_count"], 2)
        self.assertEqual(one["domain_names"], ["alpha.example", "beta.example"])
        self.assertEqual(
            one["offerings"], ["Casino", "Sports Betting"]
        )
        alpha = one["sites"][0]
        self.assertEqual(alpha["brand_name"], "Alpha Casino")
        self.assertEqual(alpha["display_title"], "Play Alpha Casino")
        self.assertEqual(alpha["url"], "https://www.alpha.example/en/home?src=on")
        self.assertEqual(alpha["host"], "www.alpha.example")
        self.assertEqual(alpha["domain"], "alpha.example")
        self.assertEqual(alpha["path"], "/en/home")
        self.assertEqual(alpha["query"], "src=on")
        self.assertEqual(alpha["offerings"], ["Casino", "Sports Betting"])
        self.assertEqual(parsed["warnings"], [])

    def test_parse_directory_handles_missing_and_invalid_structures(self):
        parsed = parse_ontario_operators_html(
            _directory_html(declared_operators=None, declared_sites=None)
        )
        self.assertIsNone(parsed["declared_operator_count"])
        self.assertIn("declared_operator_count_missing", parsed["warnings"])
        self.assertIn("declared_gaming_website_count_missing", parsed["warnings"])

        challenge = (
            "<html><head><title>Just a moment...</title></head>"
            "<body>Enable JavaScript and cookies to continue</body></html>"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_ontario_operators_html(challenge)
        self.assertIn(
            "challenge_detected:igaming_ontario_directory", str(ctx.exception)
        )

        with self.assertRaises(ValidationError) as ctx:
            parse_ontario_operators_html("<html><body>empty</body></html>")
        self.assertIn("empty_table:igaming_ontario_directory", str(ctx.exception))

        duplicate = _directory_html([OPERATORS[0], OPERATORS[0]])
        with self.assertRaises(ValidationError) as ctx:
            parse_ontario_operators_html(duplicate)
        self.assertIn(
            "duplicate_identifier:igaming_ontario_directory:operator:",
            str(ctx.exception),
        )

    def test_parse_agco_page_records_statement_link_and_optional_table(self):
        parsed = parse_agco_page_html(
            _agco_html(), source_url=AGCO_OPERATORS_URL
        )
        self.assertEqual(
            parsed["title"],
            "List of Registered Internet Gaming Operators | Alcohol and Gaming "
            "Commission of Ontario",
        )
        self.assertEqual(parsed["heading"], "List of Registered Internet Gaming Operators")
        self.assertEqual(parsed["statement"], AGCO_STATEMENT)
        self.assertEqual(
            parsed["directory_link_url"],
            "https://igamingontario.ca/en/player/regulated-igaming-market",
        )
        self.assertFalse(parsed["has_operator_listing"])
        self.assertEqual(parsed["operator_records"], [])
        self.assertIn(
            "agco_operator_registration_list_not_published", parsed["warnings"]
        )

        with_table = parse_agco_page_html(_agco_html(table_rows=[
            [
                "Operator Name", "Registration Number", "Registration Status",
                "Registration Type", "Effective Date", "Expiry Date",
            ],
            [
                "Operator One Ltd", "ON-REG-001", "Active",
                "Internet Gaming Operator", "2022-04-04", "2029-04-04",
            ],
        ]))
        self.assertTrue(with_table["has_operator_listing"])
        self.assertEqual(len(with_table["operator_records"]), 1)
        record = with_table["operator_records"][0]
        self.assertEqual(record["company_name"], "Operator One Ltd")
        self.assertEqual(record["registration_number"], "ON-REG-001")
        self.assertEqual(record["registration_status"], "Active")
        self.assertEqual(record["effective_date"], "2022-04-04")
        self.assertEqual(record["expiry_date"], "2029-04-04")
        self.assertNotIn(
            "agco_operator_registration_list_not_published", with_table["warnings"]
        )


class OntarioIndexTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_ontario_register_payload(
            payload or _base_payload(), now=NOW
        )

    def test_build_index_keeps_directory_presence_separate_from_agco_details(self):
        index = self._index()
        self.assertEqual(index["schema"], "ontario_register/1")
        self.assertEqual(index["source_code"], "ON")
        self.assertEqual(index["source_id"], "igaming_ontario")
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        counts = index["counts"]
        self.assertEqual(counts["declared_operators"], 3)
        self.assertEqual(counts["declared_gaming_websites"], 4)
        self.assertEqual(counts["operators"], 3)
        self.assertEqual(counts["sites"], 4)
        self.assertEqual(counts["unique_domains"], 3)
        self.assertEqual(counts["domains_with_multiple_sites"], 1)
        self.assertEqual(counts["domains_with_multiple_operators"], 1)
        self.assertEqual(counts["offering_links"], 6)
        self.assertEqual(counts["agco_registration_records"], 0)
        self.assertEqual(counts["operators_with_agco_registration"], 0)
        self.assertEqual(counts["operators_without_agco_registration"], 3)
        self.assertEqual(counts["disagreements"], 0)
        coverage = index["agco_coverage"]
        self.assertFalse(coverage["has_operator_listing"])
        self.assertEqual(
            coverage["registration_details_status"], "not_published_on_agco_page"
        )
        self.assertEqual(coverage["directory_link_url"], (
            "https://igamingontario.ca/en/player/regulated-igaming-market"
        ))
        self.assertTrue(coverage["statement"])
        self.assertIn(
            "agco_operator_registration_list_not_published", index["warnings"]
        )
        for operator in index["operators"]:
            self.assertTrue(operator["directory_present"])
            self.assertTrue(operator["directory_listed"])
            self.assertEqual(operator["directory_presence"]["listed"], True)
            self.assertEqual(
                operator["agco_registration_status"],
                "not_published_on_agco_page",
            )
            self.assertIsNone(operator["agco_registered"])
            self.assertIsNone(operator["agco_registration"])
            self.assertEqual(operator["agco_registrations"], [])
        shared = next(
            item for item in index["domains"] if item["domain"] == "shared.example"
        )
        self.assertTrue(shared["is_multi_operator"])
        self.assertTrue(shared["is_multi_site"])
        self.assertEqual(
            shared["operator_names"], ["Operator Three LLC", "Operator Two Inc."]
        )
        self.assertEqual(shared["hosts"], ["shared.example", "www.shared.example"])
        self.assertTrue(validate_ontario_register(index) == [])

        text = render_ontario_register_text(index)
        for marker in (
            "CONTRACTED OPERATORS AND DIRECTORY SITES",
            "AGCO REGISTRATION COVERAGE (SEPARATE FROM DIRECTORY)",
            "AGCO REGISTRATION RECORDS",
            "DOMAINS (DIRECTORY SITES)",
            "DISAGREEMENTS (REVIEW REQUIRED)",
            "Operator One Ltd",
            "Alpha Casino",
            "not_published_on_agco_page",
        ):
            self.assertIn(marker, text)

    def test_build_index_with_structured_agco_registrations_and_review(self):
        index = self._index(_base_payload(
            agco_registrations=AGCO_REGISTRATIONS
        ))
        counts = index["counts"]
        self.assertEqual(counts["agco_registration_records"], 3)
        self.assertEqual(counts["agco_matched_registrations"], 2)
        self.assertEqual(counts["agco_unmatched_registrations"], 1)
        self.assertEqual(counts["operators_with_agco_registration"], 2)
        self.assertEqual(counts["operators_without_agco_registration"], 1)
        self.assertEqual(counts["disagreements"], 3)
        self.assertEqual(counts["operators_with_disagreements"], 2)
        by_name = {item["operator_name"]: item for item in index["operators"]}
        one = by_name["Operator One Ltd"]
        self.assertTrue(one["directory_present"])
        self.assertEqual(one["agco_registration_status"], "matched")
        self.assertTrue(one["agco_registered"])
        self.assertEqual(one["agco_registration_numbers"], ["ON-REG-001"])
        self.assertEqual(
            one["agco_registration"]["registration_status"], "Active"
        )
        self.assertFalse(one["review_required"])

        two = by_name["Operator Two Inc."]
        self.assertTrue(two["directory_present"])
        self.assertTrue(two["agco_registered"])
        self.assertEqual(two["agco_registration"]["registration_status"], "Suspended")
        self.assertTrue(two["review_required"])
        self.assertIn("agco_registration_not_active", two["disagreement_types"])

        three = by_name["Operator Three LLC"]
        self.assertTrue(three["directory_present"])
        self.assertFalse(three["agco_registered"])
        self.assertEqual(three["agco_registration_status"], "not_found_in_agco_source")
        self.assertTrue(three["review_required"])
        self.assertIn(
            "directory_operator_not_in_agco_registrations",
            three["disagreement_types"],
        )
        ghost = next(
            item for item in index["agco_registrations"]
            if item["company_name"] == "Ghost AGCO Ltd"
        )
        self.assertEqual(ghost["matched_directory_operator_ids"], [])
        self.assertTrue(ghost["review_required"])
        self.assertIn(
            "agco_registration_not_in_directory", {
                item["type"] for item in index["disagreements"]
            }
        )
        coverage = index["agco_coverage"]
        self.assertEqual(
            coverage["registration_details_status"],
            "structured_agco_registrations_supplied",
        )
        self.assertEqual(coverage["supplied_agco_registration_count"], 3)
        self.assertNotIn(
            "agco_operator_registration_list_not_published", index["warnings"]
        )
        self.assertTrue(validate_ontario_register(index) == [])

    def test_directory_declared_count_mismatch_is_reviewed(self):
        index = self._index(_base_payload(
            declared_operators=99,
            declared_sites=88,
        ))
        self.assertEqual(index["counts"]["declared_operators"], 99)
        self.assertEqual(index["counts"]["declared_gaming_websites"], 88)
        self.assertEqual(index["counts"]["disagreements"], 2)
        self.assertEqual({
            item["type"] for item in index["disagreements"]
        }, {
            "directory_declared_operator_count_mismatch",
            "directory_declared_site_count_mismatch",
        })
        self.assertTrue(validate_ontario_register(index) == [])

    def test_agco_page_table_records_are_preserved_separately(self):
        agco_html = _agco_html(table_rows=[
            [
                "Operator Name", "Registration Number", "Registration Status",
                "Registration Type", "Effective Date", "Expiry Date",
            ],
            [
                "Operator One Ltd", "ON-REG-001", "Active",
                "Internet Gaming Operator", "2022-04-04", "2029-04-04",
            ],
            [
                "Operator Two Inc.", "ON-REG-002", "Active",
                "Internet Gaming Operator", "2022-04-04", "2029-04-04",
            ],
        ])
        index = self._index(_base_payload(agco_html=agco_html))
        self.assertEqual(index["counts"]["agco_registration_records"], 2)
        self.assertEqual(index["counts"]["agco_matched_registrations"], 2)
        self.assertEqual(index["counts"]["operators_with_agco_registration"], 2)
        self.assertEqual(index["counts"]["disagreements"], 1)
        three = next(
            item for item in index["operators"]
            if item["operator_name"] == "Operator Three LLC"
        )
        self.assertTrue(three["review_required"])
        self.assertTrue(index["agco_coverage"]["has_operator_listing"])
        self.assertTrue(validate_ontario_register(index) == [])

    def test_content_hash_ignores_cosmetic_changes_and_site_order(self):
        source = parse_ontario_source_payload(_base_payload(
            agco_registrations=AGCO_REGISTRATIONS
        ), now=NOW)
        first_hash, components = compute_ontario_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {
            "documents", "operators", "agco_page_records", "agco_registrations",
        })
        reordered = copy.deepcopy(OPERATORS)
        reordered[0]["sites"] = list(reversed(reordered[0]["sites"]))
        cosmetic = _base_payload(
            operators=list(reversed(reordered)),
            agco_registrations=list(reversed(AGCO_REGISTRATIONS)),
            comment="\n<!-- cosmetic wrapper -->",
            directory_url="https://example.com/changed",
        )
        cosmetic["pages"]["igaming_ontario_directory"]["sha256"] = "f" * 64
        second_hash, second_components = compute_ontario_content_hash(
            parse_ontario_source_payload(cosmetic, now=NOW)
        )
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        changed_operators = copy.deepcopy(OPERATORS)
        changed_operators[0]["sites"][0]["offerings"] = ["Casino"]
        changed = _base_payload(
            operators=changed_operators,
            agco_registrations=AGCO_REGISTRATIONS,
        )
        third_hash, third_components = compute_ontario_content_hash(
            parse_ontario_source_payload(changed, now=NOW)
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(third_components["operators"], components["operators"])
        self.assertEqual(
            third_components["agco_registrations"],
            components["agco_registrations"],
        )


class OntarioValidationTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_ontario_register_payload(
            payload or _base_payload(), now=NOW
        )

    def test_validate_rejects_corrupt_index(self):
        index = self._index()
        index["counts"]["operators"] = 999
        with self.assertRaises(ValidationError) as ctx:
            validate_ontario_register(index)
        self.assertIn("count_mismatch:operators", str(ctx.exception))

        index = self._index()
        index["tables"]["agco_operator_register_page"]["present"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_ontario_register(index)
        self.assertIn(
            "missing_required_page:agco_operator_register_page", str(ctx.exception)
        )

        index = self._index()
        index["operators"][0]["directory_presence"]["listed"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_ontario_register(index)
        self.assertIn("missing_directory_presence:", str(ctx.exception))

        index = self._index()
        index["agco_coverage"] = {}
        with self.assertRaises(ValidationError) as ctx:
            validate_ontario_register(index)
        self.assertIn("missing_agco_separation_evidence", str(ctx.exception))

        index = self._index()
        index["sites"][0]["operator_id"] = "on-operator-missing"
        with self.assertRaises(ValidationError) as ctx:
            validate_ontario_register(index)
        self.assertIn("operator_id_mismatch:sites:", str(ctx.exception))

        index = self._index(_base_payload(
            agco_registrations=AGCO_REGISTRATIONS
        ))
        index["disagreements"][0]["review_required"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_ontario_register(index)
        self.assertIn("disagreement_without_review:", str(ctx.exception))

        index = self._index(_base_payload(
            agco_registrations=AGCO_REGISTRATIONS
        ))
        ghost_disagreement = next(
            item for item in index["disagreements"]
            if item["type"] == "agco_registration_not_in_directory"
        )
        ghost_disagreement["holder_id"] = "on-agco-reg-missing"
        with self.assertRaises(ValidationError) as ctx:
            validate_ontario_register(index)
        self.assertIn("missing_registration_reference:", str(ctx.exception))

    def test_validate_rejects_drop_ratio_and_reports_decrease(self):
        previous = self._index()
        current = parse_ontario_register_payload(
            _base_payload(operators=OPERATORS[:1]), now=NOW
        )
        with self.assertRaises(ValidationError) as ctx:
            validate_ontario_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:", str(ctx.exception))
        warnings = validate_ontario_register(current, previous, max_drop_ratio=0.95)
        self.assertTrue(any(
            item.startswith("count_decreased:") for item in warnings
        ))


class OntarioFetchTests(unittest.TestCase):
    def test_fetch_retries_and_rejects_challenge_or_bad_content(self):
        directory_bytes = _directory_html().encode("utf-8")
        responses = [
            (b"", {"retry-after": "0.01"}, 429),
            (directory_bytes, {"content-type": "text/html; charset=UTF-8"}, 200),
        ]

        def fake_http(url, *, timeout):
            return responses.pop(0)

        sleep_calls = []
        with mock.patch.object(
            ontario_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            ontario_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            text, headers, status, raw = ontario_register._fetch_page_with_retries(
                ONTARIO_OPERATORS_URL,
                timeout=5,
                max_retries=2,
                label="page:igaming_ontario_directory",
            )
        self.assertEqual(status, 200)
        self.assertEqual(raw, directory_bytes)
        self.assertEqual(sleep_calls, [0.01])

        with mock.patch.object(
            ontario_register,
            "_http_get_once",
            return_value=(
                b"<html><title>Just a moment...</title></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                ontario_register._fetch_page_with_retries(
                    ONTARIO_OPERATORS_URL,
                    timeout=5,
                    max_retries=0,
                    label="page:igaming_ontario_directory",
                )
        self.assertIn(
            "challenge_detected:page:igaming_ontario_directory",
            str(ctx.exception),
        )

        with mock.patch.object(
            ontario_register,
            "_http_get_once",
            return_value=(b"{}", {"content-type": "application/json"}, 200),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                ontario_register._fetch_page_with_retries(
                    ONTARIO_OPERATORS_URL,
                    timeout=5,
                    max_retries=0,
                    label="page:igaming_ontario_directory",
                )
        self.assertIn(
            "unexpected_content_type:page:igaming_ontario_directory",
            str(ctx.exception),
        )

    def test_fetch_payload_requests_directory_then_agco_page(self):
        responses = {
            ONTARIO_OPERATORS_URL: (
                _directory_html().encode("utf-8"),
                {"content-type": "text/html; charset=UTF-8"},
                200,
            ),
            AGCO_OPERATORS_URL: (
                _agco_html().encode("utf-8"),
                {"content-type": "text/html; charset=UTF-8"},
                200,
            ),
        }
        calls = []

        def fake_http(url, *, timeout):
            calls.append(url)
            return responses[url]

        sleep_calls = []
        with mock.patch.object(
            ontario_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            ontario_register.time, "sleep", side_effect=sleep_calls.append
        ):
            fetched = fetch_ontario_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls, [ONTARIO_OPERATORS_URL, AGCO_OPERATORS_URL])
        self.assertEqual(sleep_calls, [0.5])
        self.assertEqual(len(fetched["requests"]), 2)
        self.assertEqual(
            set(fetched["pages"]),
            {"igaming_ontario_directory", "agco_operator_register_page"},
        )
        index = parse_ontario_register_payload(fetched, now=NOW)
        self.assertEqual(index["counts"]["operators"], 3)
        validate_ontario_register(index)


class OntarioPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "ontario"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        summary = refresh_ontario_register(
            output_root=self.root,
            payload=_base_payload(agco_registrations=AGCO_REGISTRATIONS),
            now=NOW,
            keep_raw=True,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["counts"]["operators"], 3)
        self.assertEqual(summary["counts"]["sites"], 4)
        self.assertEqual(summary["counts"]["disagreements"], 3)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], "ontario_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "igaming_ontario")
        self.assertEqual(latest["source_code"], "ON")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents", "operators", "agco_page_records", "agco_registrations",
        })
        self.assertEqual(latest["source_url"], ONTARIO_OPERATORS_URL)
        self.assertEqual(latest["agco_source_url"], AGCO_OPERATORS_URL)
        self.assertEqual(latest["agco_coverage"]["has_operator_listing"], False)
        raw_dir = self.root / latest["files"]["raw_dir"]
        self.assertTrue(
            (raw_dir / "pages" / "igaming_ontario_directory.html").is_file()
        )
        self.assertTrue(
            (raw_dir / "pages" / "agco_operator_register_page.html").is_file()
        )
        self.assertTrue((raw_dir / "pages.json").is_file())
        self.assertTrue((raw_dir / "requests.json").is_file())
        self.assertTrue((raw_dir / "agco_registrations.json").is_file())

        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["counts"]["operators"], 3)
        self.assertEqual(
            index["operators"][0]["agco_registration_status"], "matched"
        )
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        for marker in (
            "CONTRACTED OPERATORS AND DIRECTORY SITES",
            "AGCO REGISTRATION COVERAGE (SEPARATE FROM DIRECTORY)",
            "Operator One Ltd",
            "Alpha Casino",
            "ON-REG-001",
            "DISAGREEMENTS (REVIEW REQUIRED)",
        ):
            self.assertIn(marker, text)
        self.assertEqual(
            [json.loads(line)["status"] for line in (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()],
            ["published"],
        )
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_ontario_register(
            output_root=self.root,
            payload=_base_payload(agco_registrations=AGCO_REGISTRATIONS),
            now=NOW,
        )
        reordered = copy.deepcopy(OPERATORS)
        reordered[0]["sites"] = list(reversed(reordered[0]["sites"]))
        cosmetic = _base_payload(
            operators=list(reversed(reordered)),
            agco_registrations=list(reversed(AGCO_REGISTRATIONS)),
            comment="\n<!-- cosmetic -->",
            directory_url="https://example.com/changed",
        )
        cosmetic["pages"]["igaming_ontario_directory"]["sha256"] = "e" * 64
        second = refresh_ontario_register(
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
        first = refresh_ontario_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        operators = copy.deepcopy(OPERATORS)
        operators[0]["sites"][0]["offerings"] = ["Casino"]
        operators.append({
            "name": "New Operator Ltd",
            "sites": [{
                "brand": "New Site",
                "display": "Play New Site",
                "url": "https://new.example/on",
                "offerings": ["Bingo"],
                "logo": "",
            }],
        })
        second = refresh_ontario_register(
            output_root=self.root,
            payload=_base_payload(
                operators=operators,
                declared_operators=4,
                declared_sites=5,
                agco_registrations=AGCO_REGISTRATIONS,
            ),
            now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["operators_added"], 1)
        self.assertEqual(changes["sites_added"], 1)
        self.assertEqual(changes["site_change_count"], 1)
        self.assertEqual(changes["agco_registrations_added"], 3)
        self.assertGreaterEqual(changes["disagreements_added_count"], 2)
        self.assertEqual(changes["operator_agco_status_change_count"], 3)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_ontario_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        smaller = _base_payload(operators=OPERATORS[:1], declared_operators=1, declared_sites=2)
        with self.assertRaises(ValidationError) as ctx:
            refresh_ontario_register(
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
        broken["pages"].pop("agco_operator_register_page")
        with self.assertRaises(ValidationError) as ctx:
            refresh_ontario_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertIn("missing_page:agco_operator_register_page", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        def failing_fetcher():
            raise SourceUnavailable("fetch_failed:page:igaming_ontario_directory")

        with self.assertRaises(SourceUnavailable):
            refresh_ontario_register(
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

    def test_cli_payload_path(self):
        payload_path = Path(self.tmp.name) / "payload.json"
        payload_path.write_text(
            json.dumps(_base_payload(agco_registrations=AGCO_REGISTRATIONS)),
            encoding="utf-8",
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 0)
        output = json.loads(stdout.getvalue())
        self.assertEqual(output["status"], "published")
        self.assertEqual(output["counts"]["operators"], 3)
        self.assertEqual(output["counts"]["agco_registration_records"], 3)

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


class OntarioAdapterTests(unittest.TestCase):
    def test_adapter_directory_only_matches_domain_and_keeps_agco_separate(self):
        result = OntarioAdapter().collect(
            "alpha.example",
            [],
            html=_directory_html(),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        record = result["records"][0]
        self.assertEqual(record["holder_name"], "Operator One Ltd")
        self.assertIsNone(record["license_number"])
        self.assertEqual(record["status"], "directory_listed")
        self.assertEqual(
            record["domains"], ["alpha.example", "beta.example"]
        )
        self.assertEqual(
            record["brand_names"], ["Alpha Casino", "Beta Sports"]
        )
        self.assertEqual(
            record["activities"], ["Casino", "Sports Betting"]
        )
        self.assertTrue(record["metadata"]["directory_present"])
        self.assertEqual(
            record["metadata"]["agco_registration_status"],
            "not_checked_offline",
        )
        self.assertIn("agco_source_not_available_offline", result["warnings"])

    def test_adapter_full_comparison_separates_directory_and_agco_details(self):
        result = OntarioAdapter().collect(
            "shared.example",
            [],
            html=_directory_html(),
            agco_html=_agco_html(),
            agco_registrations=AGCO_REGISTRATIONS,
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 2)
        by_name = {
            item["holder_name"]: item for item in result["records"]
        }
        two = by_name["Operator Two Inc."]
        self.assertEqual(two["license_number"], "ON-REG-002")
        self.assertTrue(two["metadata"]["directory_present"])
        self.assertEqual(two["metadata"]["agco_registration_status"], "matched")
        self.assertEqual(
            two["metadata"]["agco_registrations"][0]["registration_status"],
            "Suspended",
        )
        self.assertTrue(two["review_required"])
        three = by_name["Operator Three LLC"]
        self.assertIsNone(three["license_number"])
        self.assertTrue(three["metadata"]["directory_present"])
        self.assertEqual(
            three["metadata"]["agco_registration_status"],
            "not_found_in_agco_source",
        )
        self.assertTrue(three["review_required"])
        self.assertEqual(
            three["metadata"]["agco_coverage"]["registration_details_status"],
            "structured_agco_registrations_supplied",
        )

        one = OntarioAdapter().collect(
            "unmatched.example",
            ["Operator One Ltd"],
            html=_directory_html(),
            agco_html=_agco_html(),
            agco_registrations=AGCO_REGISTRATIONS,
        )
        self.assertEqual(one["status"], "completed")
        self.assertEqual(one["records"][0]["license_number"], "ON-REG-001")
        self.assertFalse(one["records"][0]["review_required"])

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity("igaming_ontario", ONTARIO_OPERATORS_URL)
        self.assertTrue(verified["verified"])
        agco = source_authenticity("igaming_ontario", AGCO_OPERATORS_URL)
        self.assertTrue(agco["verified"])
        spoof = source_authenticity(
            "igaming_ontario", "https://spoof.example/operators"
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
                                    "authority": "Alcohol and Gaming Commission of Ontario",
                                    "jurisdiction": "Ontario, Canada",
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
        self.assertIn("igaming_ontario", plan["selected_source_ids"])

        with mock.patch(
            "Intelligence.regulatory.ontario_register.fetch_ontario_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = OntarioAdapter().collect("example.com", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])


if __name__ == "__main__":
    unittest.main()
