"""Tests for the Belgian Gaming Commission online licence-list register flow."""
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

from Intelligence.regulatory import belgium_register
from Intelligence.regulatory.belgium_register import (
    BELGIUM_LICENCES_URL,
    DATASET_CLASSES,
    PAGE_URLS,
    PARSER_VERSION,
    SourceUnavailable,
    ValidationError,
    build_belgium_index,
    compute_belgium_changes,
    compute_belgium_content_hash,
    fetch_belgium_payload,
    main,
    parse_belgium_dataset,
    parse_belgium_page_html,
    parse_belgium_register_payload,
    parse_belgium_source_payload,
    refresh_belgium_register,
    render_belgium_register_text,
    validate_belgium_register,
)
from Intelligence.regulatory.routing import (
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import BelgiumAdapter

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-25T12:00:00+00:00"
LAST_UPDATE = "11/07/2024"


def _esc(value):
    return html.escape(str(value), quote=True)


def _row(
    dossier,
    operator,
    establishment,
    website,
    *,
    decision="2020-01-02 09:00:00.0",
    expiration="2030-01-02 09:00:00.0",
    publication="2020-01-05 00:00:00.0",
):
    return {
        "website": website,
        "dossierId": dossier,
        "establishment": establishment,
        "publicationDate": publication,
        "operator": operator,
        "decisionDate": decision,
        "expirationDate": expiration,
    }


def _default_rows():
    return {
        "a_plus": [
            _row(
                "8104", "SA/NV CASINO DE SPA", "Casino de Spa",
                "www.casino777.be",
                decision="2017-01-01 00:00:00.0",
                expiration="2032-01-01 00:00:00.0",
                publication="2017-01-05 00:00:00.0",
            ),
            _row(
                "20635", "SA/NV GAMBLING MANAGEMENT", "Casino de Namur",
                "www.circus-casino.be,www.pokerstars.be",
                decision="2019-12-11 09:00:00.0",
                expiration="2034-12-11 09:00:00.0",
                publication="2019-12-12 00:00:00.0",
            ),
        ],
        "b_plus": [
            _row(
                "3320", "SA/NV TK", "Madison Casino", "www.madisoncasino.be",
            ),
            _row(
                "3619", "SRL/BV PEPPERMILL MAASMECHELEN",
                "Peppermill Casino", "www.peppermillcasino.be",
            ),
            _row(
                "3864", "SRL/BV PEPPERMILL GENK", "PEPPERMILL CASINO",
                "www.peppermillcasino.be",
            ),
            _row(
                "4031", "SA/NV CIRCUS BELGIUM", "Circus Casino Boncelles",
                "www.circus-dice.be",
            ),
        ],
        "f1_plus": [
            _row(
                "117638", "SA/NV CASINO DE SPA", "CASINO DE SPA SA/NV",
                "www.bet777.be",
            ),
            _row(
                "124893", "SA/NV CIRCUS BELGIUM", "CIRCUS BELGIUM SA/NV",
                "www.circus-sport.be",
            ),
            _row(
                "116764", "SA/NV SAGEVAS", "SAGEVAS SA/NV",
                "www.betssonsports.be ",
            ),
        ],
    }


def _created_for(class_key):
    return {
        "a_plus": "Fri Dec 25 06:31:31 CET 2026",
        "b_plus": "Fri Dec 25 06:31:32 CET 2026",
        "f1_plus": "Fri Dec 25 06:31:33 CET 2026",
    }[class_key]


def _dataset_text(class_key, rows=None, *, created=None):
    metadata = DATASET_CLASSES[class_key]
    data_rows = _default_rows()[class_key] if rows is None else rows
    return json.dumps({
        "created": created or _created_for(class_key),
        "data": data_rows,
    }, ensure_ascii=False)


def _landing_html(*, comment=""):
    links = "".join(
        f'<li><a href="{_esc(PAGE_URLS[key])}">{_esc(title)}</a></li>'
        for key, title in (
            ("a_plus", "Casinos (licence A - A+)"),
            ("b_plus", "Slot machine arcades (licence B - B+)"),
            ("f1_plus", "Betting (licence F1 - F2 - F1+)"),
        )
    )
    return (
        "<!doctype html><html lang=\"en\"><head>"
        "<title>Licences | Gaming Commission</title>"
        f'<link rel="canonical" href="{_esc(BELGIUM_LICENCES_URL)}">'
        '<meta name="description" content="Licence overview and active lists.">'
        "</head><body><main><h1>Licences</h1>"
        "<p>In Belgium, organising games of chance or betting requires a licence.</p>"
        f"<ul>{links}</ul>"
        '<p><a href="https://www.gamingcommission.be/en/operators/licences/cafes-licence-c">Cafés (licence C)</a></p>'
        f"<p>Last update: {LAST_UPDATE}</p>"
        "</main>"
        f"{comment}</body></html>"
    )


def _detail_html(class_key, *, table_url=None, include_link=True, comment=""):
    metadata = DATASET_CLASSES[class_key]
    marker = metadata["licence_class"]
    title = metadata["title"].split(" (")[0]
    link_block = ""
    if include_link:
        link = table_url if table_url is not None else metadata["table_url"]
        link_block = f'<p><a href="{_esc(link)}">active list</a></p>'
    return (
        "<!doctype html><html lang=\"en\"><head>"
        f"<title>{_esc(title)} (licence {marker}) | Gaming Commission</title>"
        f'<link rel="canonical" href="{_esc(PAGE_URLS[class_key])}">'
        f'<meta name="description" content="{_esc(title)} licence {marker} page.">'
        "</head><body><main>"
        f"<h1>{_esc(title)} (licence {marker})</h1>"
        f"<p>You can find the list of all active {_esc(marker)} licences here.</p>"
        f"{link_block}"
        f"<p>Last update: {LAST_UPDATE}</p>"
        "</main>"
        f"{comment}</body></html>"
    )


def _base_payload(
    *,
    rows_by_class=None,
    created_by_class=None,
    comments_by_page=None,
    titles_by_page=None,
    dataset_overrides=None,
    page_overrides=None,
):
    rows_data = _default_rows() if rows_by_class is None else rows_by_class
    created = created_by_class or {}
    comments = comments_by_page or {}
    pages = {
        "licences": {
            "url": BELGIUM_LICENCES_URL,
            "html": _landing_html(comment=comments.get("licences", "")),
        },
    }
    for class_key in ("a_plus", "b_plus", "f1_plus"):
        pages[class_key] = {
            "url": PAGE_URLS[class_key],
            "html": _detail_html(
                class_key,
                comment=comments.get(class_key, ""),
            ),
        }
    if page_overrides:
        for key, value in page_overrides.items():
            pages[key].update(value)
    datasets = {}
    for class_key in ("a_plus", "b_plus", "f1_plus"):
        metadata = DATASET_CLASSES[class_key]
        datasets[class_key] = {
            "url": metadata["rows_url"],
            "page_url": metadata["page_url"],
            "content": _dataset_text(
                class_key,
                rows_data.get(class_key),
                created=created.get(class_key),
            ),
        }
    if dataset_overrides:
        for key, value in dataset_overrides.items():
            datasets[key] = value
    return {
        "source_url": BELGIUM_LICENCES_URL,
        "retrieved_at": RETRIEVED_AT,
        "pages": pages,
        "datasets": datasets,
    }


class BelgiumPageParsingTests(unittest.TestCase):
    def test_parse_landing_page_metadata_links_and_update(self):
        parsed = parse_belgium_page_html(
            _landing_html(), source_url=BELGIUM_LICENCES_URL, page_key="licences"
        )
        self.assertEqual(parsed["kind"], "source_page")
        self.assertEqual(parsed["title"], "Licences | Gaming Commission")
        self.assertEqual(parsed["heading"], "Licences")
        self.assertEqual(parsed["canonical_url"], BELGIUM_LICENCES_URL)
        self.assertEqual(parsed["last_update_text"], LAST_UPDATE)
        self.assertEqual(parsed["warnings"], [])
        anchor_urls = {item["url"] for item in parsed["anchors"]}
        for page_key in ("a_plus", "b_plus", "f1_plus"):
            self.assertIn(PAGE_URLS[page_key], anchor_urls)
        self.assertEqual(parsed["online_table_url"], None)
        self.assertEqual(parsed["rows_url"], None)
        self.assertEqual(len(parsed["data_sha256"]), 64)

    def test_parse_detail_page_extracts_online_table_and_rows_urls(self):
        for class_key in ("a_plus", "b_plus", "f1_plus"):
            with self.subTest(class_key=class_key):
                parsed = parse_belgium_page_html(
                    _detail_html(class_key),
                    source_url=PAGE_URLS[class_key],
                    page_key=class_key,
                )
                metadata = DATASET_CLASSES[class_key]
                self.assertEqual(
                    parsed["online_table_url"], metadata["table_url"]
                )
                self.assertEqual(parsed["rows_url"], metadata["rows_url"])
                self.assertEqual(parsed["last_update_text"], LAST_UPDATE)
                self.assertEqual(parsed["warnings"], [])

    def test_parse_page_errors_and_missing_online_link_warning(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_page_html("", page_key="a_plus")
        self.assertIn("empty_page:a_plus", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_page_html(
                "<html><title>Just a moment...</title></html>",
                page_key="a_plus",
            )
        self.assertIn("challenge_detected:a_plus", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_page_html(
                "<html><body>unexpected content</body></html>",
                page_key="a_plus",
            )
        self.assertIn("unexpected_page:a_plus", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_page_html(_landing_html(), page_key="unknown")
        self.assertIn("unknown_page_key:unknown", str(ctx.exception))

        parsed = parse_belgium_page_html(
            _detail_html("a_plus", include_link=False),
            source_url=PAGE_URLS["a_plus"],
            page_key="a_plus",
        )
        self.assertIsNone(parsed["online_table_url"])
        self.assertIsNone(parsed["rows_url"])
        self.assertEqual(
            parsed["warnings"], ["missing_online_list_link:APLUS"]
        )

        parsed = parse_belgium_page_html(
            _detail_html(
                "f1_plus",
                table_url=(
                    "https://data.gamingcommission.be/licenses/FAPLUS/"
                    "latest/table.html?lang=en"
                ),
            ),
            source_url=PAGE_URLS["f1_plus"],
            page_key="f1_plus",
        )
        self.assertEqual(
            parsed["rows_url"],
            "https://data.gamingcommission.be/licenses/FAPLUS/latest/rows.json",
        )


class BelgiumDatasetParsingTests(unittest.TestCase):
    def test_parse_dataset_rows_dates_and_multi_domain_website(self):
        text = _dataset_text("a_plus")
        parsed = parse_belgium_dataset(
            text,
            licence_class_key="a_plus",
            dataset_url=DATASET_CLASSES["a_plus"]["rows_url"],
            page_url=PAGE_URLS["a_plus"],
        )
        self.assertEqual(parsed["licence_class"], "A+")
        self.assertEqual(parsed["dataset_key"], "APLUS")
        self.assertEqual(parsed["row_count"], 2)
        self.assertEqual(parsed["created_raw"], _created_for("a_plus"))
        self.assertEqual(parsed["created_utc"], "2026-12-25T05:31:31+00:00")
        self.assertEqual(parsed["warnings"], [])
        self.assertEqual(len(parsed["data_sha256"]), 64)
        first, second = parsed["rows"]
        self.assertEqual(first["dossier_id"], "8104")
        self.assertEqual(first["licence_identifier"], "8104")
        self.assertEqual(first["operator_name"], "SA/NV CASINO DE SPA")
        self.assertEqual(first["establishment"], "Casino de Spa")
        self.assertEqual(first["decision_date"], "2017-01-01")
        self.assertEqual(first["expiration_date"], "2032-01-01")
        self.assertEqual(first["publication_date"], "2017-01-05")
        self.assertEqual(first["decision_date_raw"], "2017-01-01 00:00:00.0")
        self.assertEqual(first["status"], "listed_as_active")
        self.assertEqual(first["website_status"], "parsed_domains")
        self.assertEqual(first["domains"][0]["host"], "www.casino777.be")
        self.assertEqual(first["domains"][0]["domain"], "casino777.be")
        self.assertEqual(first["domains"][0]["url"], "https://www.casino777.be")
        self.assertEqual(first["source_url"], DATASET_CLASSES["a_plus"]["rows_url"])
        self.assertEqual(first["source_page_url"], PAGE_URLS["a_plus"])
        self.assertEqual(second["website_raw"], "www.circus-casino.be,www.pokerstars.be")
        self.assertEqual(
            [item["domain"] for item in second["domains"]],
            ["circus-casino.be", "pokerstars.be"],
        )
        self.assertEqual(second["domain_names"], [
            "circus-casino.be", "pokerstars.be"
        ])
        self.assertFalse(second["review_required"])

    def test_parse_dataset_accepts_object_and_rows_and_cleans_whitespace(self):
        rows = _default_rows()["f1_plus"]
        parsed_obj = parse_belgium_dataset(
            {"created": _created_for("f1_plus"), "data": rows},
            licence_class_key="f1_plus",
        )
        parsed_rows = parse_belgium_dataset(
            {"created": _created_for("f1_plus"), "rows": rows},
            licence_class_key="f1_plus",
        )
        self.assertEqual(
            parsed_obj["data_sha256"], parsed_rows["data_sha256"]
        )
        trailing = parsed_obj["rows"][2]
        self.assertEqual(trailing["operator_name"], "SA/NV SAGEVAS")
        self.assertEqual(trailing["website_raw"], "www.betssonsports.be")
        self.assertEqual(trailing["domains"][0]["domain"], "betssonsports.be")
        self.assertEqual(
            trailing["raw_fields"]["website"], "www.betssonsports.be "
        )

    def test_parse_dataset_warnings_review_for_bad_rows(self):
        rows = [_row(
            "1", "TEST OP", "", "bad",
            decision="2030-01-01 00:00:00.0",
            expiration="2020-01-01 00:00:00.0",
            publication="not-a-date",
        )]
        parsed = parse_belgium_dataset(
            {"created": _created_for("a_plus"), "data": rows},
            licence_class_key="a_plus",
        )
        row = parsed["rows"][0]
        self.assertTrue(row["review_required"])
        self.assertEqual(row["website_status"], "non_domain_value")
        self.assertEqual(row["domains"], [])
        self.assertEqual(row["domain_names"], [])
        self.assertEqual(row["decision_date"], "2030-01-01")
        self.assertEqual(row["expiration_date"], "2020-01-01")
        self.assertIsNone(row["publication_date"])
        for reason in (
            "missing_establishment",
            "invalid_website_value",
            "invalid_date:publication_date",
            "invalid_date_range",
        ):
            self.assertIn(reason, row["review_reasons"])
        warnings = parsed["warnings"]
        self.assertTrue(any(item.startswith("missing_establishment:a_plus:1") for item in warnings))
        self.assertTrue(any(item.startswith("invalid_website_value:a_plus:1") for item in warnings))
        self.assertTrue(any(item.startswith("invalid_date:a_plus:1:publication_date") for item in warnings))
        self.assertIn("invalid_date_range:a_plus:1", warnings)

        missing_website = parse_belgium_dataset(
            {"created": _created_for("a_plus"), "data": [
                _row("2", "NO SITE", "Somewhere", "")
            ]},
            licence_class_key="a_plus",
        )
        row = missing_website["rows"][0]
        self.assertEqual(row["website_status"], "not_published")
        self.assertIn("missing_website", row["review_reasons"])
        self.assertIn("missing_website:a_plus:2", missing_website["warnings"])

    def test_parse_dataset_errors(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_dataset("not json", licence_class_key="a_plus")
        self.assertIn("invalid_json:APLUS", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_dataset(
                {"created": _created_for("a_plus")},
                licence_class_key="a_plus",
            )
        self.assertIn("missing_data:APLUS", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_dataset(
                {"created": _created_for("a_plus"), "data": []},
                licence_class_key="a_plus",
            )
        self.assertIn("empty_table:APLUS", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_dataset(
                {"created": _created_for("a_plus"), "data": ["bad"]},
                licence_class_key="a_plus",
            )
        self.assertIn("invalid_row:APLUS:1", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_dataset(
                {"created": _created_for("a_plus"), "data": [
                    _row("", "OP", "EST", "www.example.be")
                ]},
                licence_class_key="a_plus",
            )
        self.assertIn("empty_identifier:APLUS:dossierId:1", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_dataset(
                {"created": _created_for("a_plus"), "data": [
                    _row("1", "", "EST", "www.example.be")
                ]},
                licence_class_key="a_plus",
            )
        self.assertIn("empty_identifier:APLUS:operator:1", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_dataset(
                {"created": _created_for("a_plus"), "data": [
                    _row("1", "OP", "EST", "www.example.be"),
                    _row("1", "OP2", "EST", "www.example2.be"),
                ]},
                licence_class_key="a_plus",
            )
        self.assertIn("duplicate_identifier:APLUS:dossierId:1", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_dataset(
                _dataset_text("a_plus"), licence_class_key="unknown"
            )
        self.assertIn("unexpected_licence_class:unknown", str(ctx.exception))

        parsed = parse_belgium_dataset(
            {"data": _default_rows()["a_plus"]},
            licence_class_key="a_plus",
        )
        self.assertIsNone(parsed["created_raw"])
        self.assertIsNone(parsed["created_utc"])

        unparseable_created = parse_belgium_dataset(
            {"created": "unknown timestamp", "data": _default_rows()["a_plus"]},
            licence_class_key="a_plus",
        )
        self.assertTrue(any(
            item.startswith("unparseable_dataset_created:APLUS:")
            for item in unparseable_created["warnings"]
        ))


class BelgiumSourceAndIndexTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_belgium_register_payload(payload or _base_payload(), now=NOW)

    def test_source_payload_parses_pages_and_class_documents(self):
        source = parse_belgium_source_payload(_base_payload(), now=NOW)
        self.assertEqual(source["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(len(source["rows"]), 9)
        self.assertEqual(source["warnings"], [])
        docs = source["documents"]
        self.assertEqual(docs["source_pages"]["page_count"], 4)
        self.assertEqual(
            docs["source_pages"]["rows_urls"],
            {
                "a_plus": DATASET_CLASSES["a_plus"]["rows_url"],
                "b_plus": DATASET_CLASSES["b_plus"]["rows_url"],
                "f1_plus": DATASET_CLASSES["f1_plus"]["rows_url"],
            },
        )
        self.assertEqual(
            docs["source_pages"]["online_table_urls"],
            {
                "a_plus": DATASET_CLASSES["a_plus"]["table_url"],
                "b_plus": DATASET_CLASSES["b_plus"]["table_url"],
                "f1_plus": DATASET_CLASSES["f1_plus"]["table_url"],
            },
        )
        self.assertEqual(docs["a_plus"]["row_count"], 2)
        self.assertEqual(docs["b_plus"]["row_count"], 4)
        self.assertEqual(docs["f1_plus"]["row_count"], 3)
        self.assertEqual(
            docs["a_plus"]["source_created_utc"], "2026-12-25T05:31:31+00:00"
        )
        self.assertEqual(
            docs["a_plus"]["source_created_raw"], _created_for("a_plus")
        )
        self.assertEqual(len(docs["a_plus"]["sha256"]), 64)
        self.assertEqual(len(docs["a_plus"]["data_sha256"]), 64)

    def test_build_index_groups_operators_licences_and_domains(self):
        index = self._index()
        self.assertEqual(index["schema"], "belgium_register/1")
        self.assertEqual(index["source_id"], "belgium_gc")
        self.assertEqual(index["source_code"], "BE")
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        self.assertEqual(index["filter"]["scope"], "online_licence_lists")
        self.assertTrue(index["filter"]["applied"])
        self.assertEqual(index["filter"]["included_licence_classes"], [
            "a_plus", "b_plus", "f1_plus"
        ])
        self.assertEqual(index["filter"]["included_licence_class_labels"], [
            "A+", "B+", "F1+"
        ])
        self.assertEqual(index["filter"]["excluded_licence_classes"], [
            "a", "b", "c", "d", "e", "f1", "f2"
        ])
        self.assertEqual(index["counts"], {
            "source_pages": 4,
            "datasets": 3,
            "a_plus_licences": 2,
            "b_plus_licences": 4,
            "f1_plus_licences": 3,
            "licences": 9,
            "operators": 7,
            "licence_domains": 10,
            "unique_domains": 9,
            "operators_with_multiple_licences": 2,
            "operators_with_multiple_classes": 2,
            "domains_with_multiple_operators": 1,
            "domains_with_multiple_licences": 1,
            "licences_with_multiple_domains": 1,
            "licences_without_domain": 0,
            "licences_with_review_required": 0,
            "operators_with_review_required": 0,
        })
        self.assertEqual(index["warnings"], [])
        self.assertEqual(index["status_counts"]["licences"], {
            "listed_as_active": 9
        })
        self.assertEqual(index["status_counts"]["licence_classes"], {
            "a_plus": 2, "b_plus": 4, "f1_plus": 3
        })
        operators = {
            item["operator_name"]: item for item in index["operators"]
        }
        spa = operators["SA/NV CASINO DE SPA"]
        self.assertTrue(spa["operator_id"].startswith("be-operator-"))
        self.assertEqual(spa["licence_count"], 2)
        self.assertEqual(spa["licence_classes"], ["A+", "F1+"])
        self.assertEqual(spa["licence_class_keys"], ["a_plus", "f1_plus"])
        self.assertEqual(spa["licence_numbers"], ["117638", "8104"])
        self.assertEqual(spa["domain_names"], ["bet777.be", "casino777.be"])
        self.assertEqual(
            [item["licence_class"] for item in spa["licences"]],
            ["A+", "F1+"],
        )
        self.assertEqual(spa["establishments"], ["CASINO DE SPA SA/NV", "Casino de Spa"])
        circus = operators["SA/NV CIRCUS BELGIUM"]
        self.assertEqual(circus["licence_classes"], ["B+", "F1+"])
        peppermill = [
            item for item in index["operators"]
            if "PEPPERMILL" in item["operator_name"]
        ]
        self.assertEqual(len(peppermill), 2)
        licences = {item["dossier_id"]: item for item in index["licences"]}
        multi_domain = licences["20635"]
        self.assertEqual(multi_domain["licence_class"], "A+")
        self.assertEqual(multi_domain["operator_name"], "SA/NV GAMBLING MANAGEMENT")
        self.assertEqual(multi_domain["website_raw"], "www.circus-casino.be,www.pokerstars.be")
        self.assertEqual(multi_domain["domain_names"], [
            "circus-casino.be", "pokerstars.be"
        ])
        self.assertEqual(len(multi_domain["domains"]), 2)
        self.assertEqual(multi_domain["domains"][0]["raw_url"], "www.circus-casino.be")
        self.assertEqual(multi_domain["domains"][0]["url"], "https://www.circus-casino.be")
        self.assertEqual(multi_domain["status"], "listed_as_active")
        self.assertEqual(multi_domain["decision_date"], "2019-12-11")
        self.assertEqual(multi_domain["expiration_date"], "2034-12-11")
        self.assertEqual(multi_domain["publication_date"], "2019-12-12")
        trailing = next(
            item for item in index["licences"] if item["dossier_id"] == "116764"
        )
        self.assertEqual(trailing["website_raw"], "www.betssonsports.be")
        self.assertEqual(trailing["domain_names"], ["betssonsports.be"])
        shared = next(
            item for item in index["domains"]
            if item["domain"] == "peppermillcasino.be"
        )
        self.assertEqual(shared["licence_count"], 2)
        self.assertEqual(shared["operator_count"], 2)
        self.assertEqual(shared["link_count"], 2)
        self.assertTrue(shared["is_multi_operator"])
        self.assertTrue(shared["is_multi_licence"])
        self.assertEqual(shared["hosts"], ["www.peppermillcasino.be"])
        self.assertEqual(shared["operator_names"], [
            "SRL/BV PEPPERMILL GENK",
            "SRL/BV PEPPERMILL MAASMECHELEN",
        ])
        self.assertEqual(shared["licence_classes"], ["B+"])
        self.assertEqual(len(index["licence_domains"]), 10)
        self.assertEqual(validate_belgium_register(index), [])
        text = render_belgium_register_text(index)
        for marker in (
            "OPERATORS AND LICENCES",
            "DOMAINS",
            "SCOPE FILTER SUMMARY",
            "SA/NV CASINO DE SPA",
            "Licence A+ dossier=8104",
            "Licence F1+ dossier=117638",
            "Website field: www.circus-casino.be,www.pokerstars.be",
            "peppermillcasino.be | licences=2 | operators=2",
            "Included classes: A+, B+, F1+",
            "Excluded classes: A, B, C, D, E, F1, F2",
            "Datasets: APLUS, BPLUS, FAPLUS",
        ):
            self.assertIn(marker, text)

    def test_source_payload_errors(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_source_payload("not a dict")
        self.assertIn("invalid_payload", str(ctx.exception))

        payload = _base_payload()
        payload["pages"].pop("a_plus")
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_source_payload(payload)
        self.assertIn("missing_page:a_plus", str(ctx.exception))

        payload = _base_payload()
        payload["pages"]["a_plus"]["html"] = _landing_html()
        # Missing A+ marker.
        payload["pages"]["a_plus"]["html"] = (
            "<html><body>Licences without marker</body></html>"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_source_payload(payload)
        self.assertIn("unexpected_page:a_plus", str(ctx.exception))

        payload = _base_payload()
        payload["pages"]["a_plus"]["url"] = "https://evil.example/page"
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_source_payload(payload)
        self.assertIn("unexpected_page_host:a_plus:evil.example", str(ctx.exception))

        payload = _base_payload()
        payload["pages"]["licences"]["html"] = _landing_html().replace(
            PAGE_URLS["a_plus"], "https://www.gamingcommission.be/en/operators/licences/other"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_source_payload(payload)
        self.assertIn("missing_subpage_link:a_plus", str(ctx.exception))

        payload = _base_payload()
        payload["pages"]["a_plus"]["html"] = _detail_html(
            "a_plus", include_link=False
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_source_payload(payload)
        self.assertIn("missing_online_list_link:APLUS", str(ctx.exception))

        payload = _base_payload()
        payload["datasets"].pop("b_plus")
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_source_payload(payload)
        self.assertIn("missing_document:b_plus", str(ctx.exception))

        payload = _base_payload()
        payload["datasets"]["a_plus"]["content"] = "{not json"
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_source_payload(payload)
        self.assertIn("invalid_json:APLUS", str(ctx.exception))

        payload = _base_payload()
        payload["datasets"]["a_plus"]["url"] = "https://evil.example/rows.json"
        with self.assertRaises(ValidationError) as ctx:
            parse_belgium_source_payload(payload)
        self.assertIn("unexpected_dataset_host:a_plus:evil.example", str(ctx.exception))

        payload = _base_payload()
        payload["datasets"]["a_plus"]["url"] = (
            "https://data.gamingcommission.be/licenses/APLUS/latest/other.json"
        )
        source = parse_belgium_source_payload(payload)
        self.assertTrue(any(
            item.startswith("dataset_url_mismatch:a_plus:")
            for item in source["warnings"]
        ))

        payload = _base_payload()
        payload["datasets"]["a_plus"] = {
            "url": DATASET_CLASSES["a_plus"]["rows_url"],
            "created": _created_for("a_plus"),
            "data": _default_rows()["a_plus"],
        }
        source = parse_belgium_source_payload(payload)
        self.assertEqual(len(source["rows"]), 9)

    def test_content_hash_ignores_cosmetics_created_and_row_order(self):
        source = parse_belgium_source_payload(_base_payload(), now=NOW)
        first_hash, components = compute_belgium_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {"documents", "scope", "licences"})
        rows = _default_rows()
        reversed_rows = {
            key: list(reversed(value)) for key, value in rows.items()
        }
        payload = _base_payload(
            rows_by_class=reversed_rows,
            created_by_class={
                key: "Mon Dec 28 07:00:00 CET 2026"
                for key in ("a_plus", "b_plus", "f1_plus")
            },
            comments_by_page={
                "licences": "\n<!-- cosmetic landing wrapper -->",
                "a_plus": "\n<!-- cosmetic detail wrapper -->",
            },
        )
        payload["retrieved_at"] = "2026-12-26T00:00:00+00:00"
        second_source = parse_belgium_source_payload(payload, now=NOW)
        second_hash, second_components = compute_belgium_content_hash(second_source)
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        changed_rows = _default_rows()
        changed_rows["a_plus"][0]["website"] = "www.casino-new.be"
        changed_rows["b_plus"][0]["expirationDate"] = "2035-01-02 09:00:00.0"
        third_hash, third_components = compute_belgium_content_hash(
            parse_belgium_source_payload(
                _base_payload(rows_by_class=changed_rows), now=NOW
            )
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(third_components["licences"], components["licences"])
        self.assertEqual(third_components["documents"], components["documents"])

        added_rows = _default_rows()
        added_rows["b_plus"].append(_row(
            "9999", "NEW OP", "New Hall", "www.new-op.be"
        ))
        fourth_hash, fourth_components = compute_belgium_content_hash(
            parse_belgium_source_payload(
                _base_payload(rows_by_class=added_rows), now=NOW
            )
        )
        self.assertNotEqual(fourth_hash, first_hash)
        self.assertNotEqual(
            fourth_components["documents"], components["documents"]
        )


class BelgiumValidationTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_belgium_register_payload(payload or _base_payload(), now=NOW)

    def test_validate_rejects_corrupt_index(self):
        cases = []
        index = self._index()
        index["counts"]["licences"] = 99
        cases.append((index, "count_mismatch:licences"))

        index = self._index()
        index["tables"]["source_pages"]["present"] = False
        cases.append((index, "missing_required_page:source_pages"))

        index = self._index()
        index["tables"]["a_plus"]["present"] = False
        cases.append((index, "missing_required_page:a_plus"))

        index = self._index()
        index["filter"]["applied"] = False
        cases.append((index, "missing_filter_metadata"))

        index = self._index()
        index["filter"]["included_licence_classes"] = ["a_plus"]
        cases.append((index, "invalid_filter_included_classes"))

        index = self._index()
        index["filter"]["included_licence_class_labels"] = ["A+"]
        cases.append((index, "invalid_filter_included_labels"))

        index = self._index()
        index["filter"]["excluded_licence_classes"] = ["a", "b"]
        cases.append((index, "invalid_filter_excluded_classes"))

        index = self._index()
        index["licences"][0]["status"] = "active"
        cases.append((index, "unexpected_status:licences:"))

        index = self._index()
        index["licences"][0]["licence_class_key"] = "a"
        cases.append((index, "unexpected_licence_class:licences:"))

        index = self._index()
        index["licences"][0]["decision_date"] = "2020/01/01"
        cases.append((index, "invalid_date:licences:"))

        index = self._index()
        index["operators"].append(copy.deepcopy(index["operators"][0]))
        cases.append((index, "duplicate_identifier:operators:"))

        index = self._index()
        index["licences"].append(copy.deepcopy(index["licences"][0]))
        cases.append((index, "duplicate_identifier:licences:"))

        index = self._index()
        index["licences"][0]["domains"][0]["domain"] = "wrong.example"
        cases.append((index, "domain_mismatch:licences:"))

        index = self._index()
        index["licence_domains"][0]["operator_id"] = "be-operator-missing"
        cases.append((index, "operator_id_mismatch:licence_domains:"))

        index = self._index()
        index["domains"][0]["link_count"] = 99
        cases.append((index, "link_count_mismatch:domains:"))

        index = self._index()
        index["domains"][0]["is_multi_operator"] = True
        cases.append((index, "multi_operator_flag_mismatch:domains:"))

        index = self._index()
        index["tables"]["a_plus"]["row_count"] = 99
        cases.append((index, "row_count_mismatch:a_plus"))

        index = self._index()
        index["operators"][0]["licence_ids"] = []
        cases.append((index, "licence_id_mismatch:operators:"))

        for candidate, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(ValidationError) as ctx:
                    validate_belgium_register(candidate)
                self.assertIn(expected, str(ctx.exception))

    def test_validate_drop_ratio_and_decrease_warning(self):
        previous = self._index()
        rows = _default_rows()
        smaller_rows = {
            key: [value[0]] for key, value in rows.items()
        }
        current = self._index(_base_payload(rows_by_class=smaller_rows))
        self.assertEqual(current["counts"]["licences"], 3)
        with self.assertRaises(ValidationError) as ctx:
            validate_belgium_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:", str(ctx.exception))
        warnings = validate_belgium_register(
            current, previous, max_drop_ratio=0.95
        )
        self.assertTrue(any(
            item.startswith("count_decreased:licences:9->3")
            for item in warnings
        ))


class BelgiumFetchTests(unittest.TestCase):
    def test_fetch_payload_requests_pages_then_datasets_in_order(self):
        payload = _base_payload()
        responses = {}
        for entry in payload["pages"].values():
            responses[entry["url"]] = (
                entry["html"].encode("utf-8"),
                {"content-type": "text/html; charset=utf-8"},
                200,
            )
        for class_key, entry in payload["datasets"].items():
            responses[entry["url"]] = (
                entry["content"].encode("utf-8"),
                {"content-type": "application/json"},
                200,
            )
        calls = []

        def fake_http(url, *, timeout):
            calls.append(url)
            return responses[url]

        sleep_calls = []
        with mock.patch.object(
            belgium_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            belgium_register.time, "sleep", side_effect=sleep_calls.append
        ):
            fetched = fetch_belgium_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls, [
            BELGIUM_LICENCES_URL,
            PAGE_URLS["a_plus"],
            PAGE_URLS["b_plus"],
            PAGE_URLS["f1_plus"],
            DATASET_CLASSES["a_plus"]["rows_url"],
            DATASET_CLASSES["b_plus"]["rows_url"],
            DATASET_CLASSES["f1_plus"]["rows_url"],
        ])
        self.assertEqual(sleep_calls, [0.5] * 6)
        self.assertEqual(len(fetched["requests"]), 7)
        self.assertEqual(
            [item["kind"] for item in fetched["requests"]],
            [
                "source_page", "source_page", "source_page", "source_page",
                "licence_dataset", "licence_dataset", "licence_dataset",
            ],
        )
        index = parse_belgium_register_payload(fetched, now=NOW)
        self.assertEqual(index["counts"]["licences"], 9)
        self.assertEqual(index["counts"]["operators"], 7)
        validate_belgium_register(index)

    def test_fetch_retries_and_rejects_bad_responses(self):
        page_bytes = _landing_html().encode("utf-8")
        responses = [
            (b"", {"retry-after": "0.01"}, 429),
            (page_bytes, {"content-type": "text/html; charset=utf-8"}, 200),
        ]

        def fake_http(url, *, timeout):
            return responses.pop(0)

        sleep_calls = []
        with mock.patch.object(
            belgium_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            belgium_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            payload, headers, status = belgium_register._fetch_bytes_with_retries(
                BELGIUM_LICENCES_URL,
                timeout=5,
                max_retries=2,
                label="page:licences",
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload, page_bytes)
        self.assertEqual(sleep_calls, [0.01])

        with mock.patch.object(
            belgium_register,
            "_http_get_once",
            return_value=(
                b"<html><title>Just a moment...</title></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                belgium_register._fetch_bytes_with_retries(
                    BELGIUM_LICENCES_URL,
                    timeout=5,
                    max_retries=0,
                    label="page:licences",
                )
        self.assertIn("challenge_detected:page:licences", str(ctx.exception))

        with mock.patch.object(
            belgium_register,
            "_http_get_once",
            return_value=(
                b"<html>hello</html>",
                {"content-type": "application/json"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                belgium_register._fetch_bytes_with_retries(
                    DATASET_CLASSES["a_plus"]["rows_url"],
                    timeout=5,
                    max_retries=0,
                    expect="json",
                    label="dataset:a_plus",
                )
        self.assertIn("unexpected_response:dataset:a_plus", str(ctx.exception))

        with mock.patch.object(
            belgium_register,
            "_http_get_once",
            return_value=(
                b"{not json",
                {"content-type": "application/json"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                belgium_register._fetch_bytes_with_retries(
                    DATASET_CLASSES["a_plus"]["rows_url"],
                    timeout=5,
                    max_retries=0,
                    expect="json",
                    label="dataset:a_plus",
                )
        self.assertIn("invalid_json:dataset:a_plus", str(ctx.exception))

        with mock.patch.object(
            belgium_register,
            "_http_get_once",
            return_value=(b"not found", {"content-type": "text/html"}, 404),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                belgium_register._fetch_bytes_with_retries(
                    BELGIUM_LICENCES_URL,
                    timeout=5,
                    max_retries=0,
                    label="page:licences",
                )
        self.assertIn("http_404:page:licences", str(ctx.exception))

    def test_fetch_fails_on_missing_links_and_invalid_dataset(self):
        payload = _base_payload()

        def make_http(overrides):
            responses = {}
            for entry in payload["pages"].values():
                responses[entry["url"]] = (
                    entry["html"].encode("utf-8"),
                    {"content-type": "text/html"},
                    200,
                )
            for entry in payload["datasets"].values():
                responses[entry["url"]] = (
                    entry["content"].encode("utf-8"),
                    {"content-type": "application/json"},
                    200,
                )
            responses.update(overrides)

            def fake_http(url, *, timeout):
                return responses[url]

            return fake_http

        with mock.patch.object(
            belgium_register,
            "_http_get_once",
            side_effect=make_http({
                PAGE_URLS["a_plus"]: (
                    _detail_html("a_plus", include_link=False).encode("utf-8"),
                    {"content-type": "text/html"},
                    200,
                )
            }),
        ), mock.patch.object(belgium_register.time, "sleep"):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_belgium_payload(timeout=5, request_delay=0, max_retries=0)
        self.assertIn("missing_online_list_link:APLUS", str(ctx.exception))

        landing_missing = _landing_html().replace(
            PAGE_URLS["b_plus"], "https://www.gamingcommission.be/en/operators/licences/other"
        )
        with mock.patch.object(
            belgium_register,
            "_http_get_once",
            side_effect=make_http({
                BELGIUM_LICENCES_URL: (
                    landing_missing.encode("utf-8"),
                    {"content-type": "text/html"},
                    200,
                )
            }),
        ), mock.patch.object(belgium_register.time, "sleep"):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_belgium_payload(timeout=5, request_delay=0, max_retries=0)
        self.assertIn("missing_subpage_link:b_plus", str(ctx.exception))

        with mock.patch.object(
            belgium_register,
            "_http_get_once",
            side_effect=make_http({
                DATASET_CLASSES["f1_plus"]["rows_url"]: (
                    b'{"created": "Fri Dec 25 06:31:33 CET 2026"}',
                    {"content-type": "application/json"},
                    200,
                )
            }),
        ), mock.patch.object(belgium_register.time, "sleep"):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_belgium_payload(timeout=5, request_delay=0, max_retries=0)
        self.assertIn("invalid_dataset:f1_plus:", str(ctx.exception))


class BelgiumPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "belgium"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        summary = refresh_belgium_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
            keep_raw=True,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["counts"]["licences"], 9)
        self.assertEqual(summary["counts"]["operators"], 7)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], "belgium_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "belgium_gc")
        self.assertEqual(latest["source_code"], "BE")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents", "scope", "licences"
        })
        self.assertEqual(latest["source_url"], BELGIUM_LICENCES_URL)
        self.assertIn(DATASET_CLASSES["a_plus"]["rows_url"], latest["source_urls"])
        self.assertIn(PAGE_URLS["a_plus"], latest["source_urls"])
        self.assertTrue(latest["files"]["raw_dir"])
        raw_dir = self.root / latest["files"]["raw_dir"]
        for filename in (
            "pages/licences.html",
            "pages/a_plus.html",
            "pages/b_plus.html",
            "pages/f1_plus.html",
            "pages.json",
            "datasets/a_plus.json",
            "datasets/b_plus.json",
            "datasets/f1_plus.json",
            "datasets.json",
            "requests.json",
        ):
            self.assertTrue((raw_dir / filename).is_file(), filename)
        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["counts"]["licences"], 9)
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        for marker in (
            "OPERATORS AND LICENCES",
            "SCOPE FILTER SUMMARY",
            "SA/NV CASINO DE SPA",
            "Included classes: A+, B+, F1+",
            "Excluded classes: A, B, C, D, E, F1, F2",
        ):
            self.assertIn(marker, text)
        self.assertEqual(
            [
                json.loads(line)["status"]
                for line in (self.root / "runs.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
            ],
            ["published"],
        )
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_belgium_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        rows = _default_rows()
        reversed_rows = {
            key: list(reversed(value)) for key, value in rows.items()
        }
        payload = _base_payload(
            rows_by_class=reversed_rows,
            created_by_class={
                key: "Mon Dec 28 07:00:00 CET 2026"
                for key in ("a_plus", "b_plus", "f1_plus")
            },
            comments_by_page={
                "licences": "\n<!-- cosmetic -->",
                "b_plus": "\n<!-- cosmetic -->",
            },
        )
        payload["retrieved_at"] = "2026-12-25T12:30:00+00:00"
        second = refresh_belgium_register(
            output_root=self.root,
            payload=payload,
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
        first = refresh_belgium_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        changed_rows = _default_rows()
        changed_rows["a_plus"][0]["website"] = "www.casino-new.be"
        changed_rows["a_plus"][0]["decisionDate"] = "2020-02-02 09:00:00.0"
        changed_rows["b_plus"].append(_row(
            "9999", "NEW OP", "New Hall", "www.new-op.be"
        ))
        second = refresh_belgium_register(
            output_root=self.root,
            payload=_base_payload(rows_by_class=changed_rows),
            now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["licences_added"], 1)
        self.assertEqual(changes["operators_added"], 1)
        self.assertEqual(changes["licences_removed"], 0)
        self.assertGreaterEqual(changes["licence_date_change_count"], 1)
        self.assertGreaterEqual(changes["licence_domain_change_count"], 1)
        self.assertEqual(changes["domains_added"], ["casino-new.be", "new-op.be"])
        self.assertEqual(changes["domains_removed"], ["casino777.be"])
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])
        self.assertEqual(second["counts"]["licences"], 10)
        self.assertEqual(second["counts"]["operators"], 8)
        self.assertEqual(second["counts"]["b_plus_licences"], 5)

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_belgium_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        smaller_rows = {
            key: [value[0]] for key, value in _default_rows().items()
        }
        with self.assertRaises(ValidationError) as ctx:
            refresh_belgium_register(
                output_root=self.root,
                payload=_base_payload(rows_by_class=smaller_rows),
                now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
                max_drop_ratio=0.2,
            )
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        broken = _base_payload()
        broken["datasets"].pop("a_plus")
        with self.assertRaises(ValidationError) as ctx:
            refresh_belgium_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertIn("missing_document:a_plus", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        def failing_fetcher():
            raise SourceUnavailable("fetch_failed:page:licences")

        with self.assertRaises(SourceUnavailable):
            refresh_belgium_register(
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

    def test_cli_payload_json(self):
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
        output = json.loads(stdout.getvalue())
        self.assertEqual(output["status"], "published")
        self.assertEqual(output["counts"]["licences"], 9)

        bad_path = Path(self.tmp.name) / "bad.json"
        bad_path.write_text(
            json.dumps({"source_url": BELGIUM_LICENCES_URL}),
            encoding="utf-8",
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(bad_path),
            ])
        self.assertEqual(code, 1)
        error = json.loads(stderr.getvalue())
        self.assertEqual(error["status"], "failed")


class BelgiumAdapterTests(unittest.TestCase):
    def test_adapter_matches_shared_domain_to_both_operators(self):
        result = BelgiumAdapter().collect(
            "www.peppermillcasino.be", [], payload=_base_payload()
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 2)
        names = sorted(item["holder_name"] for item in result["records"])
        self.assertEqual(names, [
            "SRL/BV PEPPERMILL GENK",
            "SRL/BV PEPPERMILL MAASMECHELEN",
        ])
        for record in result["records"]:
            self.assertEqual(record["source_id"], "belgium_gc")
            self.assertEqual(record["jurisdiction"], "Belgium")
            self.assertEqual(record["license_number"] in {"3864", "3619"}, True)
            self.assertEqual(record["license_type"], "Online slot machine arcade licence (B+)")
            self.assertEqual(record["activities"], ["B+"])
            self.assertEqual(record["status"], "listed_as_active")
            self.assertEqual(record["domains"], ["peppermillcasino.be"])
            self.assertEqual(record["entity_match_basis"], "domain")
            self.assertTrue(record["source_url"].startswith(
                "https://data.gamingcommission.be/licenses/BPLUS/"
            ))
            self.assertEqual(record["metadata"]["licence_class"], "B+")
            self.assertEqual(record["metadata"]["website_raw"], "www.peppermillcasino.be")

    def test_adapter_matches_multi_domain_licence_and_name_with_multiple_classes(self):
        result = BelgiumAdapter().collect(
            "pokerstars.be", [], payload=_base_payload()
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        record = result["records"][0]
        self.assertEqual(record["holder_name"], "SA/NV GAMBLING MANAGEMENT")
        self.assertEqual(record["license_number"], "20635")
        self.assertEqual(record["domains"], [
            "circus-casino.be", "pokerstars.be"
        ])
        self.assertEqual(record["metadata"]["establishment"], "Casino de Namur")
        self.assertEqual(len(record["metadata"]["domains"]), 2)

        by_name = BelgiumAdapter().collect(
            "unrelated.example",
            ["SA/NV CASINO DE SPA"],
            payload=_base_payload(),
        )
        self.assertEqual(by_name["status"], "completed")
        self.assertEqual(by_name["record_count"], 2)
        self.assertEqual(
            sorted(item["license_number"] for item in by_name["records"]),
            ["117638", "8104"],
        )
        self.assertTrue(all(
            item["entity_match_basis"] == "company_name"
            for item in by_name["records"]
        ))
        self.assertEqual(
            sorted(item["activities"][0] for item in by_name["records"]),
            ["A+", "F1+"],
        )
        self.assertEqual(
            sorted(item["issue_date"] for item in by_name["records"]),
            ["2017-01-01", "2020-01-02"],
        )
        self.assertEqual(
            sorted(item["expiry_date"] for item in by_name["records"]),
            ["2030-01-02", "2032-01-01"],
        )

        no_match = BelgiumAdapter().collect(
            "unknown.example", ["Unknown Ltd"], payload=_base_payload()
        )
        self.assertEqual(no_match["status"], "no_match")
        self.assertEqual(no_match["record_count"], 0)

    def test_adapter_preserves_review_warning_for_bad_website(self):
        rows = _default_rows()
        rows["a_plus"][0]["website"] = "bad"
        result = BelgiumAdapter().collect(
            "unrelated.example",
            ["SA/NV CASINO DE SPA"],
            payload=_base_payload(rows_by_class=rows),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 2)
        record = next(
            item for item in result["records"] if item["license_number"] == "8104"
        )
        self.assertTrue(record["review_required"])
        self.assertEqual(record["domains"], [])
        self.assertTrue(record["metadata"]["source_comparison_review_required"])
        self.assertIn("invalid_website_value", record["metadata"]["review_reasons"])
        self.assertTrue(any(
            warning.startswith("invalid_website_value:a_plus:8104")
            for warning in result["warnings"]
        ))

    def test_adapter_offline_pages_and_datasets_and_fetch_failure(self):
        payload = _base_payload()
        result = BelgiumAdapter().collect(
            "casino777.be",
            [],
            pages=payload["pages"],
            datasets=payload["datasets"],
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        self.assertEqual(result["records"][0]["holder_name"], "SA/NV CASINO DE SPA")

        partial = BelgiumAdapter().collect(
            "casino777.be", [], pages=payload["pages"]
        )
        self.assertEqual(partial["status"], "unavailable")
        self.assertIn(
            "pages_and_datasets_required_together_for_offline_collection",
            partial["reason"],
        )

        with mock.patch(
            "Intelligence.regulatory.belgium_register.fetch_belgium_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = BelgiumAdapter().collect("example.com", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])

    def test_adapter_and_routing_authenticity(self):
        for url in (
            BELGIUM_LICENCES_URL,
            PAGE_URLS["a_plus"],
            DATASET_CLASSES["a_plus"]["rows_url"],
        ):
            with self.subTest(url=url):
                verified = source_authenticity("belgium_gc", url)
                self.assertTrue(verified["verified"])
                self.assertEqual(verified["status"], "official_domain_verified")
        spoof = source_authenticity(
            "belgium_gc", "https://spoof.example/licences"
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
                                    "authority": "Gaming Commission",
                                    "jurisdiction": "Belgium",
                                    "license_number": "A+ 8104",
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
        self.assertEqual(plan["selected_source_ids"], ["belgium_gc"])

        plan_aliases = build_regulatory_plan(
            "example.com",
            {"exa_research": {"directions": {}}, "entity_resolution": {}},
            entity_resolution={},
            company_name="Example",
        )
        self.assertNotIn("belgium_gc", plan_aliases["selected_source_ids"])


if __name__ == "__main__":
    unittest.main()
