"""Tests for the GGL Germany whitelist online licence flow."""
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

from Intelligence.regulatory import germany_register
from Intelligence.regulatory.germany_register import (
    EXPLICITLY_EXCLUDED_LICENCE_TYPES,
    GERMANY_WHITELIST_URL,
    INCLUDED_LICENCE_TYPE_KEYS,
    INCLUDED_LICENCE_TYPE_ORDER,
    PARSER_VERSION,
    SourceUnavailable,
    ValidationError,
    build_germany_index,
    compute_germany_changes,
    compute_germany_content_hash,
    fetch_germany_payload,
    main,
    parse_germany_register_payload,
    parse_germany_source_payload,
    parse_germany_whitelist_html,
    refresh_germany_register,
    render_germany_register_text,
    validate_germany_register,
)
from Intelligence.regulatory.routing import (
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import GermanyAdapter

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-25T12:00:00+00:00"
GGL_AUTHORITY = "Gemeinsame Glücksspielbehörde der Länder (GGL)"
STATE_AUTHORITY = "Glücksspielaufsichtsbehörde des Landes"


def _esc(value):
    return html.escape(str(value), quote=True)


def _fields_html(fields):
    if not fields:
        return ""
    rows = []
    for label, value in fields.items():
        lines = str(value).split("\n")
        rendered = "<br />".join(
            f'<span class="ggl-wl-check-to-highlight">{_esc(line)}</span>'
            for line in lines
        )
        rows.append(
            "<tr><th style=\"vertical-align: top;\">"
            f"{_esc(label)}:</th><td>{rendered}</td></tr>"
        )
    return "<table>" + "".join(rows) + "</table>"


def _website_html(spec):
    website = spec["website"]
    meta_parts = []
    raw_meta = spec.get("meta")
    if raw_meta is None:
        if spec.get("first"):
            meta_parts.append((
                "Erstmaliges Erlaubnisdatum", spec.get("first")
            ))
        if spec.get("subsequent"):
            meta_parts.append((
                "Folgeerlaubnisdatum", spec.get("subsequent")
            ))
    else:
        meta_parts = list(raw_meta)
    meta_html = ""
    if meta_parts:
        divs = "".join(
            f'<div>{_esc(label)}:<br /><span class="ggl-wl-check-to-highlight">'
            f"{_esc(value)}</span></div>"
            for label, value in meta_parts
        )
        meta_html = f'<div class="el-meta">{divs}</div>'
    return (
        '<div class="uk-margin">'
        '<div class="el-title">'
        f'<span class="ggl-wl-check-to-highlight">{_esc(website)}</span>'
        "</div>"
        f"{meta_html}</div>"
    )


def _section_html(section):
    licence_type = section["type"]
    fields = section.get("fields") or {}
    websites = section.get("websites")
    right_html = ""
    if websites:
        blocks = "".join(_website_html(website) for website in websites)
        right_html = (
            '<div class="right uk-width-1-1 uk-width-1-2@m">'
            '<div class="uk-grid uk-grid-column-small">'
            '<div class="uk-width-1-1">'
            "<h4>Internetseite(n)</h4>"
            '<div class="uk-column-1-1 uk-column-1-2@s ">'
            f"{blocks}</div></div></div></div>"
        )
    return (
        '<div class="uk-grid uk-grid-column-small">'
        '<div class="left uk-margin uk-width-1-1 uk-width-1-2@m">'
        f'<h3 class="uk-text-bold">{_esc(licence_type)}</h3>'
        f"{_fields_html(fields)}</div>"
        f"{right_html}</div>"
    )


def _entry_html(spec):
    name = spec["name"]
    sections = spec.get("sections") or []
    pdf_trap = ""
    if spec.get("pdf_trap"):
        pdf_trap = (
            '<div gglwhitelist-accordion-item-pdf style="background-color: #f6f7f9;">'
            '<div class="left"><h3 class="uk-text-bold">Online-Casinospiele</h3>'
            '<div class="right"><div class="uk-margin"><div class="el-title">'
            '<span class="ggl-wl-check-to-highlight">decoy.de</span>'
            "</div></div></div></div></div>"
        )
    return (
        f'<li gglwhitelist-g-ids="{_esc(spec.get("group_ids", "5"))}" '
        f'gglwhitelist-r-ids="{_esc(spec.get("region_ids", "2"))}" '
        f'gglwhitelist-search-words="{_esc(spec.get("search_words", name))}">'
        '<a class="uk-accordion-title" href>'
        f'<span class="ggl-wl-check-to-highlight">{_esc(name)}</span>'
        '<i class="fas fa-caret-down show-closed"></i>'
        "</a>"
        '<div class="uk-accordion-content">'
        + "".join(_section_html(section) for section in sections)
        + "</div>"
        f"{pdf_trap}</li>"
    )


def _page_html(
    entries,
    *,
    last_updated="30.11.2026",
    stand="30. November 2026",
    comment="",
):
    return (
        '<!doctype html><html lang="de-de"><head>'
        "<title>Whitelist: Übersicht der erlaubten Glücksspielanbieter | GGL</title>"
        f'<link rel="canonical" href="{_esc(GERMANY_WHITELIST_URL)}">'
        '<meta name="description" content="Amtliche Whitelist der GGL.">'
        "</head><body><main><h1>Whitelist</h1>"
        f"<p>Zuletzt aktualisiert am: {_esc(last_updated)}</p>"
        "<ul>" + "".join(_entry_html(entry) for entry in entries) + "</ul>"
        f"<p>Stand: {_esc(stand)}</p>"
        "</main>"
        f"{comment}</body></html>"
    )


def _fields(
    address="Teststraße 1\n12345 Teststadt\nDeutschland",
    *,
    sales_channel=None,
    area="länderübergreifend",
    authority=GGL_AUTHORITY,
    locations=None,
):
    values = {"Adresse": address}
    if sales_channel is not None:
        values["Vertriebsweg"] = sales_channel
    if area is not None:
        values["Vertriebsgebiet"] = area
    if locations is not None:
        values["Standorte"] = locations
    if authority is not None:
        values["Zuständigkeit"] = authority
    return values


def _default_entries():
    return [
        {
            "name": "888 Germany Limited",
            "group_ids": "3,5,6,7",
            "search_words": "888 Germany Limited 888.de 888poker.de",
            "pdf_trap": True,
            "sections": [
                {
                    "type": "Online-Poker",
                    "fields": _fields(),
                    "websites": [
                        {"website": "888.de", "first": "24.01.2023"},
                        {"website": "888poker.de", "first": "24.01.2023"},
                    ],
                },
                {
                    "type": "Sportwetten",
                    "fields": _fields(sales_channel="online"),
                    "websites": [
                        {
                            "website": "888sport.de",
                            "first": "30.06.2021",
                            "subsequent": "15.12.2022",
                        }
                    ],
                },
                {
                    "type": "Virtuelle Automatenspiele",
                    "fields": _fields(),
                    "websites": [
                        {"website": "888.de", "first": "20.03.2023"},
                        {"website": "888slots.de", "first": "20.03.2023"},
                        {"website": "mrgreen.de", "first": "20.03.2023"},
                    ],
                },
                {
                    "type": "Online-Casinospiele",
                    "fields": _fields(
                        area="Schleswig-Holstein",
                        authority=STATE_AUTHORITY,
                    ),
                    "websites": [
                        {"website": "casino.example.de", "first": "18.09.2024"}
                    ],
                },
            ],
        },
        {
            "name": "Tipico Karlsruhe Limited",
            "group_ids": "3,5,6",
            "sections": [
                {
                    "type": "Online-Casinospiele",
                    "fields": _fields(
                        area="Schleswig-Holstein",
                        authority=STATE_AUTHORITY,
                    ),
                    "websites": [
                        {"website": "sh-games.tipico.de", "first": "18.09.2024"}
                    ],
                },
                {
                    "type": "Sportwetten",
                    "fields": _fields(sales_channel="online/stationär"),
                    "websites": [
                        {
                            "website": "original-wetten.de",
                            "first": "26.02.2021",
                            "subsequent": "09.12.2022",
                        }
                    ],
                },
                {
                    "type": "Virtuelle Automatenspiele",
                    "fields": _fields(),
                    "websites": [
                        {"website": "games.tipico.de", "first": "31.01.2023"},
                        {"website": "original-slots.de", "first": "31.01.2023"},
                    ],
                },
            ],
        },
        {
            "name": "Tipico Games Limited",
            "group_ids": "6",
            "sections": [
                {
                    "type": "Virtuelle Automatenspiele",
                    "fields": _fields(),
                    "websites": [
                        {"website": "games.tipico.de", "first": "06.10.2022"},
                        {"website": "goldrummel.de", "first": "06.10.2022"},
                    ],
                }
            ],
        },
        {
            "name": "Cyan Blue International Limited",
            "group_ids": "5",
            "sections": [
                {
                    "type": "Sportwetten",
                    "fields": _fields(sales_channel="online"),
                    "websites": [
                        {"website": "pokerstars.de/sports", "first": "01.02.2021"}
                    ],
                }
            ],
        },
        {
            "name": "Reel Germany Limited",
            "group_ids": "6",
            "sections": [
                {
                    "type": "Virtuelle Automatenspiele",
                    "fields": _fields(),
                    "websites": [
                        {"website": "pokerstars.de/vegas", "first": "01.03.2021"}
                    ],
                }
            ],
        },
        {
            "name": "Pferdebetrieb Example GmbH",
            "group_ids": "8",
            "sections": [
                {
                    "type": "Pferdewetten im Internet",
                    "fields": _fields(),
                    "websites": [
                        {
                            "website": "trotto.de",
                            "first": "30.09.2016",
                            "subsequent": "27.12.2022",
                        }
                    ],
                }
            ],
        },
        {
            "name": "Lottery Only Example e.V.",
            "group_ids": "4",
            "sections": [
                {
                    "type": "Soziallotterien",
                    "fields": _fields(authority=GGL_AUTHORITY),
                    "websites": [
                        {"website": "aktion-mensch.de", "first": "01.01.2020"}
                    ],
                }
            ],
        },
        {
            "name": "Land Casino Example GmbH",
            "group_ids": "2",
            "sections": [
                {
                    "type": "Casinospiele in Spielbanken",
                    "fields": _fields(
                        area="Baden-Württemberg",
                        authority=STATE_AUTHORITY,
                        locations="Baden-Baden, Stuttgart",
                    ),
                    "websites": [],
                }
            ],
        },
    ]


def _payload(
    entries=None,
    *,
    last_updated="30.11.2026",
    stand="30. November 2026",
    comment="",
    retrieved_at=RETRIEVED_AT,
):
    data = _default_entries() if entries is None else entries
    return {
        "source_url": GERMANY_WHITELIST_URL,
        "retrieved_at": retrieved_at,
        "page": {
            "url": GERMANY_WHITELIST_URL,
            "html": _page_html(
                data,
                last_updated=last_updated,
                stand=stand,
                comment=comment,
            ),
        },
    }


class GermanyPageParsingTests(unittest.TestCase):
    def test_parse_page_entries_sections_websites_permit_dates_and_exclusions(self):
        parsed = parse_germany_whitelist_html(
            _page_html(_default_entries()), source_url=GERMANY_WHITELIST_URL
        )
        self.assertEqual(parsed["title"], (
            "Whitelist: Übersicht der erlaubten Glücksspielanbieter | GGL"
        ))
        self.assertEqual(parsed["canonical_url"], GERMANY_WHITELIST_URL)
        self.assertEqual(parsed["description"], "Amtliche Whitelist der GGL.")
        self.assertEqual(parsed["last_updated_text"], "30.11.2026")
        self.assertEqual(parsed["last_updated_date"], "2026-11-30")
        self.assertEqual(parsed["stand_text"], "30. November 2026")
        self.assertEqual(parsed["entry_count"], 8)
        self.assertEqual(parsed["unique_operator_name_count"], 8)
        self.assertEqual(parsed["included_entry_count"], 6)
        self.assertEqual(parsed["excluded_entry_count"], 2)
        self.assertEqual(parsed["included_section_count"], 9)
        self.assertEqual(parsed["excluded_section_count"], 4)
        self.assertEqual(parsed["included_type_counts"], {
            "Online-Poker": 1,
            "Pferdewetten im Internet": 1,
            "Sportwetten": 3,
            "Virtuelle Automatenspiele": 4,
        })
        self.assertEqual(parsed["excluded_type_counts"], {
            "Casinospiele in Spielbanken": 1,
            "Online-Casinospiele": 2,
            "Soziallotterien": 1,
        })
        self.assertEqual(parsed["warnings"], [])
        self.assertEqual(len(parsed["data_sha256"]), 64)
        entries = {entry["operator_name"]: entry for entry in parsed["entries"]}
        self.assertEqual(set(entries), {
            "888 Germany Limited", "Tipico Karlsruhe Limited",
            "Tipico Games Limited", "Cyan Blue International Limited",
            "Reel Germany Limited", "Pferdebetrieb Example GmbH",
            "Lottery Only Example e.V.", "Land Casino Example GmbH",
        })
        self.assertEqual(entries["888 Germany Limited"]["whitelist_group_ids"], [
            "3", "5", "6", "7"
        ])
        self.assertEqual(entries["888 Germany Limited"]["whitelist_region_ids"], ["2"])
        # PDF/print duplicate must not leak into parsed sections/websites.
        all_types = [
            section["licence_type"]
            for entry in parsed["entries"]
            for section in entry["sections"]
        ]
        self.assertEqual(all_types.count("Online-Casinospiele"), 2)
        self.assertNotIn("decoy.de", [
            website["website_raw"]
            for entry in parsed["entries"]
            for section in entry["sections"]
            for website in section["websites"]
        ])
        poker = entries["888 Germany Limited"]["sections"][0]
        self.assertEqual(poker["licence_type"], "Online-Poker")
        self.assertEqual(poker["licence_type_key"], "online_poker")
        self.assertEqual(poker["licence_type_english"], "Online poker")
        self.assertEqual(poker["fields"]["Vertriebsgebiet"], "länderübergreifend")
        self.assertEqual(poker["fields"]["Zuständigkeit"], GGL_AUTHORITY)
        self.assertEqual(poker["authority"], "ggl")
        self.assertEqual(len(poker["websites"]), 2)
        self.assertEqual(poker["websites"][0]["website_raw"], "888.de")
        self.assertEqual(poker["websites"][0]["host"], "888.de")
        self.assertEqual(poker["websites"][0]["domain"], "888.de")
        self.assertEqual(poker["websites"][0]["url"], "https://888.de")
        self.assertEqual(poker["websites"][0]["first_permit_dates"], ["2023-01-24"])
        self.assertEqual(poker["websites"][0]["subsequent_permit_dates"], [])
        sport = next(
            section for section in entries["888 Germany Limited"]["sections"]
            if section["licence_type"] == "Sportwetten"
        )
        self.assertEqual(sport["sales_channel"], "online")
        self.assertEqual(sport["websites"][0]["subsequent_permit_dates"], ["2022-12-15"])
        self.assertEqual(
            sport["websites"][0]["subsequent_permit_dates_raw"], ["15.12.2022"]
        )
        excluded = next(
            section for section in entries["888 Germany Limited"]["sections"]
            if section["licence_type"] == "Online-Casinospiele"
        )
        self.assertFalse(excluded["included"])
        self.assertEqual(
            excluded["excluded_reason"], "explicitly_excluded_licence_type"
        )
        self.assertEqual(excluded["authority"], "state")
        tipico = entries["Tipico Karlsruhe Limited"]
        tipico_sport = next(
            section for section in tipico["sections"]
            if section["licence_type"] == "Sportwetten"
        )
        self.assertEqual(tipico_sport["sales_channel"], "online_and_stationary")
        self.assertEqual(tipico_sport["websites"][0]["website_raw"], "original-wetten.de")
        path_entry = entries["Cyan Blue International Limited"]["sections"][0]
        path_website = path_entry["websites"][0]
        self.assertEqual(path_website["website_raw"], "pokerstars.de/sports")
        self.assertEqual(path_website["url"], "https://pokerstars.de/sports")
        self.assertEqual(path_website["host"], "pokerstars.de")
        self.assertEqual(path_website["domain"], "pokerstars.de")
        self.assertEqual(path_website["path"], "/sports")

    def test_parse_page_supports_comma_separated_subsequent_dates(self):
        entries = [{
            "name": "Multi Date Limited",
            "sections": [{
                "type": "Sportwetten",
                "fields": _fields(),
                "websites": [{
                    "website": "tipwin.de",
                    "first": "09.10.2020",
                    "subsequent": "27.12.2022, 09.01.2024",
                }],
            }],
        }]
        page = parse_germany_whitelist_html(_page_html(entries))
        website = page["entries"][0]["sections"][0]["websites"][0]
        self.assertEqual(website["first_permit_dates"], ["2020-10-09"])
        self.assertEqual(website["subsequent_permit_dates"], [
            "2022-12-27", "2024-01-09"
        ])
        self.assertEqual(
            website["subsequent_permit_dates_raw"],
            ["27.12.2022, 09.01.2024"],
        )
        self.assertEqual(len(website["permit_meta"]), 2)
        self.assertEqual(
            website["permit_meta"][1]["key"], "subsequent_permit_date"
        )

    def test_parse_page_warnings_for_missing_invalid_websites_and_dates(self):
        entries = [{
            "name": "Edge Operator GmbH",
            "sections": [
                {
                    "type": "Sportwetten",
                    "fields": _fields(),
                    "websites": [],
                },
                {
                    "type": "Virtuelle Automatenspiele",
                    "fields": _fields(),
                    "websites": [
                        {"website": "bad"},
                        {"website": "nodates.de", "meta": []},
                        {"website": "good.de", "first": "01.01.2023"},
                        {
                            "website": "baddate.de",
                            "meta": [("Erstmaliges Erlaubnisdatum", "32.13.2020")],
                        },
                    ],
                },
            ],
        }]
        page = parse_germany_whitelist_html(_page_html(entries))
        sections = page["entries"][0]["sections"]
        missing = sections[0]
        self.assertEqual(missing["websites"], [])
        self.assertIn("missing_websites", missing["warnings"])
        self.assertIn("missing_websites", missing["review_reasons"])
        virtual = sections[1]
        self.assertEqual(
            [item["website_raw"] for item in virtual["websites"]],
            ["nodates.de", "good.de", "baddate.de"],
        )
        self.assertEqual(virtual["invalid_websites"], ["bad"])
        self.assertTrue(any(
            item.startswith("invalid_website_value:Edge Operator GmbH:"
                            "Virtuelle Automatenspiele:bad")
            for item in virtual["warnings"]
        ))
        self.assertTrue(any(
            item.startswith("missing_permit_dates:Edge Operator GmbH:"
                            "Virtuelle Automatenspiele:nodates.de")
            for item in virtual["warnings"]
        ))
        self.assertTrue(any(
            item.startswith("invalid_permit_date:Edge Operator GmbH:"
                            "Virtuelle Automatenspiele:baddate.de:")
            for item in virtual["warnings"]
        ))
        self.assertIn("invalid_website_value", virtual["review_reasons"])
        self.assertIn("missing_permit_dates", virtual["review_reasons"])
        self.assertIn("invalid_permit_date", virtual["review_reasons"])
        self.assertEqual(virtual["websites"][1]["first_permit_dates"], ["2023-01-01"])
        self.assertEqual(virtual["websites"][2]["first_permit_dates"], [])

    def test_parse_page_unknown_licence_type_and_errors(self):
        unknown_entries = [{
            "name": "Unknown Type Ltd",
            "sections": [{
                "type": "Future Online Game",
                "fields": _fields(),
                "websites": [{"website": "future.de", "first": "01.01.2024"}],
            }],
        }]
        page = parse_germany_whitelist_html(_page_html(unknown_entries))
        self.assertEqual(page["excluded_type_counts"], {"Future Online Game": 1})
        self.assertTrue(any(
            item.startswith("unknown_licence_type:Unknown Type Ltd:")
            for item in page["warnings"]
        ))

        with self.assertRaises(ValidationError) as ctx:
            parse_germany_whitelist_html("")
        self.assertIn("empty_page:whitelist_page", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_germany_whitelist_html(
                "<html><title>Just a moment...</title></html>"
            )
        self.assertIn("challenge_detected:whitelist_page", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_germany_whitelist_html("<html><body>no whitelist</body></html>")
        self.assertIn("unexpected_page:whitelist_page", str(ctx.exception))

        marker_only = (
            '<html><body><div gglwhitelist-g-ids="1"></div></body></html>'
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_germany_whitelist_html(marker_only)
        self.assertIn("empty_table:whitelist_page", str(ctx.exception))

        missing_name = (
            '<html><body><ul><li gglwhitelist-g-ids="5">'
            '<a class="uk-accordion-title" href><span></span></a>'
            '<div class="uk-accordion-content"></div></li></ul></body></html>'
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_germany_whitelist_html(missing_name)
        self.assertIn("empty_identifier:whitelist:operator_name:1", str(ctx.exception))

        missing_content = (
            '<html><body><ul><li gglwhitelist-g-ids="5">'
            '<a class="uk-accordion-title" href>'
            '<span class="ggl-wl-check-to-highlight">No Content Ltd</span>'
            "</a></li></ul></body></html>"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_germany_whitelist_html(missing_content)
        self.assertIn("missing_accordion_content:1:No Content Ltd", str(ctx.exception))

        missing_type = (
            '<html><body><ul><li gglwhitelist-g-ids="5">'
            '<a class="uk-accordion-title" href>'
            '<span class="ggl-wl-check-to-highlight">No Type Ltd</span>'
            '</a><div class="uk-accordion-content">'
            '<div class="uk-grid uk-grid-column-small">'
            '<div class="left"><h3 class="uk-text-bold"></h3></div>'
            "</div></div></li></ul></body></html>"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_germany_whitelist_html(missing_type)
        self.assertIn(
            "empty_identifier:whitelist:licence_type:1:1", str(ctx.exception)
        )


class GermanySourceAndIndexTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_germany_register_payload(payload or _payload(), now=NOW)

    def test_source_payload_parses_page_document_and_metadata(self):
        source = parse_germany_source_payload(_payload(), now=NOW)
        self.assertEqual(source["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(source["entry_count"], 8)
        self.assertEqual(source["unique_operator_name_count"], 8)
        self.assertEqual(source["included_entry_count"], 6)
        self.assertEqual(source["excluded_entry_count"], 2)
        self.assertEqual(source["warnings"], [])
        doc = source["documents"]["whitelist_page"]
        self.assertEqual(doc["kind"], "whitelist_page")
        self.assertTrue(doc["present"])
        self.assertEqual(doc["url"], GERMANY_WHITELIST_URL)
        self.assertEqual(doc["last_updated_text"], "30.11.2026")
        self.assertEqual(doc["last_updated_date"], "2026-11-30")
        self.assertEqual(doc["entry_count"], 8)
        self.assertEqual(doc["included_section_count"], 9)
        self.assertEqual(doc["excluded_section_count"], 4)
        self.assertEqual(len(doc["sha256"]), 64)
        self.assertEqual(len(doc["data_sha256"]), 64)

    def test_build_index_filters_and_groups_online_licences(self):
        index = self._index()
        self.assertEqual(index["schema"], "germany_register/1")
        self.assertEqual(index["source_id"], "germany_ggl")
        self.assertEqual(index["source_code"], "DE")
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        self.assertTrue(index["filter"]["applied"])
        self.assertEqual(index["filter"]["scope"], "ggl_whitelist_online_licence_types")
        self.assertEqual(index["filter"]["included_licence_type_keys"], list(
            INCLUDED_LICENCE_TYPE_KEYS
        ))
        self.assertEqual(index["filter"]["included_licence_types"], list(
            INCLUDED_LICENCE_TYPE_ORDER
        ))
        self.assertEqual(index["filter"]["explicitly_excluded_licence_types"], list(
            EXPLICITLY_EXCLUDED_LICENCE_TYPES
        ))
        self.assertEqual(index["filter"]["excluded_type_counts"], {
            "Casinospiele in Spielbanken": 1,
            "Online-Casinospiele": 2,
            "Soziallotterien": 1,
        })
        self.assertEqual(index["filter"]["included_type_counts"], {
            "Online-Poker": 1,
            "Pferdewetten im Internet": 1,
            "Sportwetten": 3,
            "Virtuelle Automatenspiele": 4,
        })
        self.assertEqual(index["counts"], {
            "raw_operator_entries": 8,
            "raw_operator_unique_names": 8,
            "included_operator_entries": 6,
            "excluded_operator_entries": 2,
            "included_licence_sections": 9,
            "excluded_licence_sections": 4,
            "operators": 6,
            "licences": 9,
            "sports_betting_licences": 3,
            "virtual_slots_licences": 4,
            "online_poker_licences": 1,
            "internet_horse_betting_licences": 1,
            "operators_with_multiple_licence_types": 2,
            "licence_domains": 14,
            "unique_domains": 11,
            "unique_websites": 12,
            "domains_with_multiple_operators": 2,
            "domains_with_multiple_licences": 3,
            "operators_with_multiple_websites": 3,
            "licences_without_website": 0,
            "licences_with_multiple_websites": 4,
            "licences_with_review_required": 0,
            "operators_with_review_required": 0,
        })
        self.assertEqual(index["warnings"], [])
        self.assertEqual(index["status_counts"]["licences"], {"whitelisted": 9})
        self.assertEqual(index["status_counts"]["licence_types"], {
            "sports_betting": 3,
            "virtual_slots": 4,
            "online_poker": 1,
            "internet_horse_betting": 1,
        })
        operators = {item["operator_name"]: item for item in index["operators"]}
        self.assertNotIn("Lottery Only Example e.V.", operators)
        self.assertNotIn("Land Casino Example GmbH", operators)
        self.assertEqual(len(operators), 6)
        self.assertEqual(set(operators["888 Germany Limited"]["licence_types"]), {
            "Online-Poker", "Sportwetten", "Virtuelle Automatenspiele"
        })
        self.assertEqual(operators["888 Germany Limited"]["licence_count"], 3)
        self.assertEqual(operators["888 Germany Limited"]["domain_names"], [
            "888.de", "888poker.de", "888slots.de", "888sport.de", "mrgreen.de"
        ])
        self.assertEqual(operators["888 Germany Limited"]["website_count"], 5)
        licences = {
            (item["operator_name"], item["licence_type_key"]): item
            for item in index["licences"]
        }
        poker = licences[("888 Germany Limited", "online_poker")]
        self.assertTrue(poker["licence_id"].startswith("de-licence-"))
        self.assertEqual(poker["status"], "whitelisted")
        self.assertEqual(poker["authority"], "ggl")
        self.assertEqual(poker["website_status"], "websites_published")
        self.assertEqual(poker["first_permit_dates"], ["2023-01-24"])
        self.assertEqual(len(poker["websites"]), 2)
        self.assertEqual(poker["websites"][0]["website_raw"], "888.de")
        self.assertEqual(poker["websites"][0]["url"], "https://888.de")
        sport = licences[("888 Germany Limited", "sports_betting")]
        self.assertEqual(sport["sales_channel"], "online")
        self.assertEqual(sport["websites"][0]["subsequent_permit_dates"], ["2022-12-15"])
        virtual = licences[("888 Germany Limited", "virtual_slots")]
        self.assertEqual(len(virtual["websites"]), 3)
        horse = licences[("Pferdebetrieb Example GmbH", "internet_horse_betting")]
        self.assertEqual(horse["websites"][0]["domain"], "trotto.de")
        self.assertEqual(horse["websites"][0]["subsequent_permit_dates"], ["2022-12-27"])
        pokerstars = next(
            item for item in index["licences"]
            if item["operator_name"] == "Cyan Blue International Limited"
        )
        self.assertEqual(pokerstars["websites"][0]["website_raw"], "pokerstars.de/sports")
        self.assertEqual(pokerstars["websites"][0]["url"], "https://pokerstars.de/sports")
        self.assertEqual(pokerstars["websites"][0]["path"], "/sports")
        shared = next(
            item for item in index["domains"] if item["domain"] == "games.tipico.de"
        )
        self.assertEqual(shared["licence_count"], 2)
        self.assertEqual(shared["operator_count"], 2)
        self.assertEqual(shared["link_count"], 2)
        self.assertTrue(shared["is_multi_operator"])
        self.assertTrue(shared["is_multi_licence"])
        self.assertEqual(shared["operator_names"], [
            "Tipico Games Limited", "Tipico Karlsruhe Limited"
        ])
        pokerstars_domain = next(
            item for item in index["domains"] if item["domain"] == "pokerstars.de"
        )
        self.assertEqual(pokerstars_domain["licence_count"], 2)
        self.assertEqual(pokerstars_domain["operator_count"], 2)
        self.assertEqual(pokerstars_domain["link_count"], 2)
        self.assertEqual(pokerstars_domain["operator_names"], [
            "Cyan Blue International Limited", "Reel Germany Limited"
        ])
        domain_888 = next(
            item for item in index["domains"] if item["domain"] == "888.de"
        )
        self.assertEqual(domain_888["licence_count"], 2)
        self.assertEqual(domain_888["operator_count"], 1)
        self.assertTrue(domain_888["is_multi_licence"])
        self.assertFalse(domain_888["is_multi_operator"])
        self.assertEqual(validate_germany_register(index), [])
        text = render_germany_register_text(index)
        for marker in (
            "OPERATORS, LICENCES AND WEBSITES",
            "DOMAINS",
            "SCOPE FILTER SUMMARY",
            "888 Germany Limited",
            "Licence Sportwetten [sports_betting]",
            "Website: 888sport.de",
            "Website: pokerstars.de/sports",
            "games.tipico.de | licences=2 | operators=2",
            "Included licence types: Sportwetten, Virtuelle Automatenspiele, Online-Poker, Pferdewetten im Internet",
            "Excluded Online-Casinospiele: 2",
            "Excluded Soziallotterien: 1",
        ):
            self.assertIn(marker, text)

    def test_index_warnings_and_review_for_missing_invalid_data(self):
        entries = _default_entries()
        entries[0]["sections"][1]["websites"] = []
        entries[0]["sections"][2]["websites"].append({"website": "bad"})
        entries[0]["sections"][2]["websites"].append({"website": "nodates.de", "meta": []})
        payload = _payload(entries)
        index = self._index(payload)
        licences = {
            (item["operator_name"], item["licence_type_key"]): item
            for item in index["licences"]
        }
        sport = licences[("888 Germany Limited", "sports_betting")]
        self.assertEqual(sport["website_status"], "no_websites_published")
        self.assertTrue(sport["review_required"])
        self.assertIn("missing_websites", sport["review_reasons"])
        self.assertTrue(any(
            warning.startswith("missing_websites:888 Germany Limited:Sportwetten")
            for warning in index["warnings"]
        ))
        virtual = licences[("888 Germany Limited", "virtual_slots")]
        self.assertEqual(virtual["website_status"], "websites_published")
        self.assertEqual(virtual["invalid_websites"], ["bad"])
        self.assertTrue(virtual["review_required"])
        self.assertIn("invalid_website_value", virtual["review_reasons"])
        self.assertIn("missing_permit_dates", virtual["review_reasons"])
        self.assertTrue(any(
            warning.startswith("missing_permit_dates:888 Germany Limited:"
                               "Virtuelle Automatenspiele:nodates.de")
            for warning in index["warnings"]
        ))
        self.assertEqual(index["counts"]["licences_without_website"], 1)
        self.assertEqual(index["counts"]["licences_with_review_required"], 2)
        self.assertEqual(index["counts"]["operators_with_review_required"], 1)
        self.assertEqual(index["counts"]["licence_domains"], 14)
        self.assertEqual(index["counts"]["unique_domains"], 11)
        self.assertEqual(index["counts"]["unique_websites"], 12)
        operator = next(
            item for item in index["operators"]
            if item["operator_name"] == "888 Germany Limited"
        )
        self.assertTrue(operator["review_required"])

    def test_source_payload_errors_and_build_errors(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_germany_source_payload("not a dict")
        self.assertIn("invalid_payload", str(ctx.exception))

        payload = _payload()
        payload.pop("page")
        with self.assertRaises(ValidationError) as ctx:
            parse_germany_source_payload(payload)
        self.assertIn("missing_page:whitelist_page", str(ctx.exception))

        payload = _payload()
        payload["page"]["url"] = "https://evil.example/whitelist"
        with self.assertRaises(ValidationError) as ctx:
            parse_germany_source_payload(payload)
        self.assertIn("unexpected_page_host:whitelist_page:evil.example", str(ctx.exception))

        payload = _payload()
        payload["page"]["html"] = "<html><body>no whitelist</body></html>"
        with self.assertRaises(ValidationError) as ctx:
            parse_germany_source_payload(payload)
        self.assertIn("unexpected_page:whitelist_page", str(ctx.exception))

        payload = _payload()
        payload["page"]["html"] = (
            "<html><body><marquee>gglwhitelist-g-ids</marquee></body></html>"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_germany_source_payload(payload)
        self.assertIn("empty_table:whitelist_page", str(ctx.exception))

        duplicate_entries = [
            {
                "name": "Duplicate Operator GmbH",
                "sections": [{
                    "type": "Sportwetten",
                    "fields": _fields(),
                    "websites": [{"website": "dup1.de", "first": "01.01.2023"}],
                }],
            },
            {
                "name": "Duplicate Operator GmbH",
                "sections": [{
                    "type": "Sportwetten",
                    "fields": _fields(),
                    "websites": [{"website": "dup2.de", "first": "01.01.2023"}],
                }],
            },
        ]
        source = parse_germany_source_payload(_payload(duplicate_entries), now=NOW)
        with self.assertRaises(ValidationError) as ctx:
            build_germany_index(source)
        self.assertIn("duplicate_identifier:licences:", str(ctx.exception))

        duplicate_websites = [{
            "name": "Duplicate Website GmbH",
            "sections": [
                {
                    "type": "Sportwetten",
                    "fields": _fields(),
                    "websites": [{"website": "same.de", "first": "01.01.2023"}],
                },
                {
                    "type": "Virtuelle Automatenspiele",
                    "fields": _fields(),
                    "websites": [{"website": "same.de", "first": "01.01.2023"}],
                },
            ],
        }]
        source = parse_germany_source_payload(_payload(duplicate_websites), now=NOW)
        index = build_germany_index(source)
        self.assertEqual(index["counts"]["licence_domains"], 2)
        self.assertEqual(index["counts"]["unique_domains"], 1)
        self.assertEqual(index["counts"]["domains_with_multiple_licences"], 1)

    def test_content_hash_ignores_cosmetics_order_and_last_updated(self):
        source = parse_germany_source_payload(_payload(), now=NOW)
        first_hash, components = compute_germany_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {"documents", "scope", "operators"})
        entries = list(reversed(_default_entries()))
        for entry in entries:
            entry["search_words"] = "changed search words"
            entry["sections"] = list(reversed(entry["sections"]))
            for section in entry["sections"]:
                if section.get("websites"):
                    section["websites"] = list(reversed(section["websites"]))
        cosmetic_payload = _payload(
            entries,
            last_updated="31.12.2026",
            stand="31. Dezember 2026",
            comment="\n<!-- cosmetic wrapper -->",
            retrieved_at="2026-12-26T00:00:00+00:00",
        )
        second_source = parse_germany_source_payload(cosmetic_payload, now=NOW)
        second_hash, second_components = compute_germany_content_hash(second_source)
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        changed_entries = _default_entries()
        changed_entries[0]["sections"][1]["fields"]["Adresse"] = "Neue Adresse 2"
        changed_entries[0]["sections"][1]["websites"][0]["first"] = "01.07.2021"
        changed_entries[0]["sections"][1]["websites"][0]["subsequent"] = (
            "15.12.2022, 09.01.2024"
        )
        third_hash, third_components = compute_germany_content_hash(
            parse_germany_source_payload(
                _payload(changed_entries), now=NOW
            )
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(third_components["operators"], components["operators"])
        self.assertEqual(third_components["documents"], components["documents"])

        added_entries = _default_entries()
        added_entries[0]["sections"][1]["websites"].append(
            {"website": "888-new.de", "first": "02.02.2024"}
        )
        fourth_hash, fourth_components = compute_germany_content_hash(
            parse_germany_source_payload(_payload(added_entries), now=NOW)
        )
        self.assertNotEqual(fourth_hash, first_hash)
        self.assertNotEqual(fourth_components["operators"], components["operators"])

        excluded_changed = _default_entries()
        excluded_changed[6]["sections"][0]["websites"].append(
            {"website": "extra-lottery.de", "first": "01.01.2021"}
        )
        fifth_hash, fifth_components = compute_germany_content_hash(
            parse_germany_source_payload(
                _payload(excluded_changed), now=NOW
            )
        )
        # Excluded-only row changes keep included operators identical, but the
        # page document summary already captures type/count totals only; adding
        # a website inside an already-excluded section is out of included scope.
        self.assertEqual(fifth_hash, first_hash)
        self.assertEqual(fifth_components["operators"], components["operators"])

        added_excluded = _default_entries()
        added_excluded.append({
            "name": "New Lottery Org",
            "sections": [{
                "type": "Sparlotterien",
                "fields": _fields(authority=STATE_AUTHORITY),
                "websites": [],
            }],
        })
        sixth_hash, sixth_components = compute_germany_content_hash(
            parse_germany_source_payload(
                _payload(added_excluded), now=NOW
            )
        )
        self.assertNotEqual(sixth_hash, first_hash)
        self.assertNotEqual(sixth_components["documents"], components["documents"])
        self.assertEqual(sixth_components["operators"], components["operators"])


class GermanyValidationTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_germany_register_payload(payload or _payload(), now=NOW)

    def test_validate_rejects_corrupt_index(self):
        cases = []

        def add(mutator, expected):
            candidate = self._index()
            mutator(candidate)
            cases.append((candidate, expected))

        add(lambda index: index["counts"].__setitem__("operators", 99),
            "count_mismatch:operators")
        add(lambda index: index["tables"]["whitelist_page"].__setitem__("present", False),
            "missing_required_page:whitelist_page")
        add(lambda index: index["filter"].__setitem__("applied", False),
            "missing_filter_metadata")
        add(lambda index: index["filter"].__setitem__("included_licence_type_keys", []),
            "invalid_filter_included_keys")
        add(lambda index: index["filter"].__setitem__("included_licence_types", []),
            "invalid_filter_included_types")
        add(lambda index: index["filter"].__setitem__("explicitly_excluded_licence_types", []),
            "invalid_filter_excluded_types")
        add(lambda index: index["filter"].__setitem__("included_operator_entries", 99),
            "entry_count_mismatch:filter")
        add(lambda index: index["filter"].__setitem__("included_licence_sections", 99),
            "section_count_mismatch:filter_included")
        add(lambda index: index["filter"]["excluded_type_counts"].__setitem__("Soziallotterien", 99),
            "section_count_mismatch:filter_excluded")
        add(lambda index: index["tables"]["whitelist_page"].__setitem__("entry_count", 99),
            "entry_count_mismatch:whitelist_page")
        add(lambda index: index["licences"][0].__setitem__("status", "active"),
            "unexpected_status:licences:")
        add(lambda index: index["licences"][0].__setitem__("licence_type", "Lotteries"),
            "unexpected_licence_type:licences:")
        add(lambda index: index["licences"][0].__setitem__("licence_type_key", "wrong"),
            "licence_type_key_mismatch:licences:")
        add(lambda index: index["licences"][0].__setitem__("fields", "bad"),
            "invalid_fields:licences:")
        add(lambda index: index["licences"][0].__setitem__("website_count", 99),
            "website_count_mismatch:licences:")
        add(lambda index: index["licences"][0]["websites"][0].__setitem__("domain", "wrong.example"),
            "domain_mismatch:licences:")
        add(lambda index: index["licences"][0].__setitem__("first_permit_dates", ["2020/01/01"]),
            "invalid_date:licences:")
        add(lambda index: index["operators"].append(copy.deepcopy(index["operators"][0])),
            "duplicate_identifier:operators:")
        add(lambda index: index["licences"].append(copy.deepcopy(index["licences"][0])),
            "duplicate_identifier:licences:")
        add(lambda index: index["licence_domains"][0].__setitem__("operator_id", "de-operator-missing"),
            "operator_id_mismatch:licence_domains:")
        add(lambda index: index["domains"][0].__setitem__("link_count", 99),
            "link_count_mismatch:domains:")
        add(lambda index: index["domains"][0].__setitem__("is_multi_operator", True),
            "multi_operator_flag_mismatch:domains:")
        add(lambda index: index["filter"]["included_type_counts"].__setitem__("Sportwetten", 99),
            "included_type_count_mismatch:Sportwetten")
        for candidate, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(ValidationError) as ctx:
                    validate_germany_register(candidate)
                self.assertIn(expected, str(ctx.exception))

    def test_validate_drop_ratio_and_decrease_warning(self):
        previous = self._index()
        entries = [{
            "name": "Small Fixture GmbH",
            "sections": [
                {
                    "type": licence_type,
                    "fields": _fields(),
                    "websites": [{
                        "website": f"small-{index}.de",
                        "first": "01.01.2023",
                    }],
                }
                for index, licence_type in enumerate(INCLUDED_LICENCE_TYPE_ORDER, 1)
            ],
        }]
        current = self._index(_payload(entries))
        self.assertEqual(current["counts"]["operators"], 1)
        self.assertEqual(current["counts"]["licences"], 4)
        with self.assertRaises(ValidationError) as ctx:
            validate_germany_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:", str(ctx.exception))
        warnings = validate_germany_register(
            current, previous, max_drop_ratio=0.95
        )
        self.assertTrue(any(
            item.startswith("count_decreased:operators:6->1")
            for item in warnings
        ))


class GermanyFetchTests(unittest.TestCase):
    def test_fetch_payload_requests_page_and_returns_metadata(self):
        page_html = _page_html(_default_entries())
        payload_bytes = page_html.encode("utf-8")
        calls = []

        def fake_http(url, *, timeout):
            calls.append(url)
            return (
                payload_bytes,
                {"content-type": "text/html; charset=utf-8"},
                200,
            )

        with mock.patch.object(
            germany_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(germany_register.time, "sleep") as sleep_mock:
            fetched = fetch_germany_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls, [GERMANY_WHITELIST_URL])
        sleep_mock.assert_not_called()
        self.assertEqual(len(fetched["requests"]), 1)
        self.assertEqual(fetched["requests"][0]["kind"], "source_page")
        self.assertEqual(fetched["page"]["url"], GERMANY_WHITELIST_URL)
        self.assertEqual(fetched["page"]["html"], page_html)
        self.assertEqual(fetched["page"]["sha256"], (
            __import__("hashlib").sha256(payload_bytes).hexdigest()
        ))
        index = parse_germany_register_payload(fetched, now=NOW)
        self.assertEqual(index["counts"]["operators"], 6)
        validate_germany_register(index)

    def test_fetch_retries_and_rejects_bad_responses(self):
        page_bytes = _page_html(_default_entries()).encode("utf-8")
        responses = [
            (b"", {"retry-after": "0.01"}, 429),
            (page_bytes, {"content-type": "text/html; charset=utf-8"}, 200),
        ]

        def fake_http(url, *, timeout):
            return responses.pop(0)

        sleep_calls = []
        with mock.patch.object(
            germany_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            germany_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            payload, headers, status = germany_register._fetch_html_with_retries(
                GERMANY_WHITELIST_URL,
                timeout=5,
                max_retries=2,
                label="page:whitelist",
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload, page_bytes)
        self.assertEqual(sleep_calls, [0.01])

        with mock.patch.object(
            germany_register,
            "_http_get_once",
            return_value=(
                b"<html><title>Just a moment...</title></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                germany_register._fetch_html_with_retries(
                    GERMANY_WHITELIST_URL, timeout=5, max_retries=0,
                    label="page:whitelist",
                )
        self.assertIn("challenge_detected:page:whitelist", str(ctx.exception))

        with mock.patch.object(
            germany_register,
            "_http_get_once",
            return_value=(
                b"<html>hello</html>",
                {"content-type": "application/json"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                germany_register._fetch_html_with_retries(
                    GERMANY_WHITELIST_URL, timeout=5, max_retries=0,
                    label="page:whitelist",
                )
        self.assertIn("unexpected_content_type:page:whitelist", str(ctx.exception))

        with mock.patch.object(
            germany_register,
            "_http_get_once",
            return_value=(b"not found", {"content-type": "text/html"}, 404),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                germany_register._fetch_html_with_retries(
                    GERMANY_WHITELIST_URL, timeout=5, max_retries=0,
                    label="page:whitelist",
                )
        self.assertIn("http_404:page:whitelist", str(ctx.exception))

        with mock.patch.object(
            germany_register,
            "_http_get_once",
            return_value=(
                b"<html><body>not whitelist</body></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_germany_payload(timeout=5, max_retries=0)
        self.assertIn("invalid_page:whitelist:", str(ctx.exception))


class GermanyPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "germany"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        summary = refresh_germany_register(
            output_root=self.root,
            payload=_payload(),
            now=NOW,
            keep_raw=True,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["counts"]["operators"], 6)
        self.assertEqual(summary["counts"]["licences"], 9)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], "germany_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "germany_ggl")
        self.assertEqual(latest["source_code"], "DE")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents", "scope", "operators"
        })
        self.assertEqual(latest["source_url"], GERMANY_WHITELIST_URL)
        self.assertTrue(latest["files"]["raw_dir"])
        raw_dir = self.root / latest["files"]["raw_dir"]
        self.assertTrue((raw_dir / "pages" / "whitelist.html").is_file())
        self.assertTrue((raw_dir / "page.json").is_file())
        self.assertTrue((raw_dir / "requests.json").is_file())
        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["counts"]["licences"], 9)
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        for marker in (
            "OPERATORS, LICENCES AND WEBSITES",
            "SCOPE FILTER SUMMARY",
            "888 Germany Limited",
            "Website: 888sport.de",
            "Excluded Online-Casinospiele: 2",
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
        first = refresh_germany_register(
            output_root=self.root,
            payload=_payload(),
            now=NOW,
        )
        entries = list(reversed(_default_entries()))
        for entry in entries:
            entry["sections"] = list(reversed(entry["sections"]))
        payload = _payload(
            entries,
            last_updated="31.12.2026",
            stand="31. Dezember 2026",
            comment="\n<!-- cosmetic wrapper -->",
            retrieved_at="2026-12-25T12:30:00+00:00",
        )
        second = refresh_germany_register(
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
        first = refresh_germany_register(
            output_root=self.root,
            payload=_payload(),
            now=NOW,
        )
        changed_entries = _default_entries()
        changed_entries[0]["sections"][1]["fields"]["Adresse"] = "Neue Adresse 2"
        changed_entries[0]["sections"][1]["websites"][0]["first"] = "01.07.2021"
        changed_entries[0]["sections"][1]["websites"].append(
            {"website": "888-new.de", "first": "02.02.2024"}
        )
        changed_entries.append({
            "name": "New Online Operator GmbH",
            "sections": [{
                "type": "Online-Poker",
                "fields": _fields(),
                "websites": [{"website": "new-poker.de", "first": "01.05.2024"}],
            }],
        })
        second = refresh_germany_register(
            output_root=self.root,
            payload=_payload(changed_entries),
            now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["operators_added"], 1)
        self.assertEqual(changes["licences_added"], 1)
        self.assertEqual(changes["licences_removed"], 0)
        self.assertGreaterEqual(changes["licence_detail_change_count"], 1)
        self.assertGreaterEqual(changes["licence_website_change_count"], 1)
        self.assertEqual(changes["domains_added"], ["888-new.de", "new-poker.de"])
        self.assertEqual(changes["domains_removed"], [])
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])
        self.assertEqual(second["counts"]["operators"], 7)
        self.assertEqual(second["counts"]["licences"], 10)
        self.assertEqual(second["counts"]["online_poker_licences"], 2)
        self.assertEqual(second["counts"]["unique_domains"], 13)

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_germany_register(
            output_root=self.root,
            payload=_payload(),
            now=NOW,
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        entries = [{
            "name": "Small Fixture GmbH",
            "sections": [
                {
                    "type": licence_type,
                    "fields": _fields(),
                    "websites": [{
                        "website": f"small-{index}.de",
                        "first": "01.01.2023",
                    }],
                }
                for index, licence_type in enumerate(INCLUDED_LICENCE_TYPE_ORDER, 1)
            ],
        }]
        with self.assertRaises(ValidationError) as ctx:
            refresh_germany_register(
                output_root=self.root,
                payload=_payload(entries),
                now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
                max_drop_ratio=0.2,
            )
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        broken = _payload()
        broken.pop("page")
        with self.assertRaises(ValidationError) as ctx:
            refresh_germany_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertIn("missing_page:whitelist_page", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        def failing_fetcher():
            raise SourceUnavailable("fetch_failed:page:whitelist")

        with self.assertRaises(SourceUnavailable):
            refresh_germany_register(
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
            json.dumps(_payload(), ensure_ascii=False), encoding="utf-8"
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
            json.dumps({"source_url": GERMANY_WHITELIST_URL}),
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


class GermanyAdapterTests(unittest.TestCase):
    def test_adapter_matches_shared_and_multi_licence_domains(self):
        payload = _payload()
        tipico = GermanyAdapter().collect(
            "games.tipico.de", [], payload=payload
        )
        self.assertEqual(tipico["status"], "completed")
        self.assertEqual(tipico["record_count"], 2)
        self.assertEqual(sorted(item["holder_name"] for item in tipico["records"]), [
            "Tipico Games Limited", "Tipico Karlsruhe Limited"
        ])
        for record in tipico["records"]:
            self.assertEqual(record["source_id"], "germany_ggl")
            self.assertEqual(record["jurisdiction"], "Germany")
            self.assertIsNone(record["license_number"])
            self.assertEqual(record["license_type"], "Virtuelle Automatenspiele")
            self.assertEqual(record["activities"], ["Virtual slots"])
            self.assertEqual(record["status"], "whitelisted")
            self.assertIn("games.tipico.de", record["domains"])
            self.assertEqual(record["entity_match_basis"], "domain")
            self.assertIsNone(record["issue_date"])
            self.assertIsNone(record["expiry_date"])
            self.assertEqual(record["metadata"]["licence_type_key"], "virtual_slots")
            self.assertEqual(record["metadata"]["authority"], "ggl")

        pokerstars = GermanyAdapter().collect(
            "pokerstars.de", [], payload=payload
        )
        self.assertEqual(pokerstars["status"], "completed")
        self.assertEqual(pokerstars["record_count"], 2)
        paths = sorted(
            record["metadata"]["websites"][0]["path"]
            for record in pokerstars["records"]
        )
        self.assertEqual(paths, ["/sports", "/vegas"])
        self.assertEqual(
            sorted(record["license_type"] for record in pokerstars["records"]),
            ["Sportwetten", "Virtuelle Automatenspiele"],
        )

        eight_eight = GermanyAdapter().collect(
            "888.de", [], payload=payload
        )
        self.assertEqual(eight_eight["status"], "completed")
        self.assertEqual(eight_eight["record_count"], 2)
        self.assertEqual(
            sorted(record["license_type"] for record in eight_eight["records"]),
            ["Online-Poker", "Virtuelle Automatenspiele"],
        )

    def test_adapter_name_match_returns_all_included_licences(self):
        result = GermanyAdapter().collect(
            "unrelated.example",
            ["888 Germany Limited"],
            payload=_payload(),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 3)
        by_type = {item["license_type"]: item for item in result["records"]}
        self.assertEqual(set(by_type), {
            "Online-Poker", "Sportwetten", "Virtuelle Automatenspiele"
        })
        poker = by_type["Online-Poker"]
        self.assertEqual(poker["metadata"]["licence_type_english"], "Online poker")
        self.assertEqual(poker["domain_names"] if "domain_names" in poker else poker["domains"], [
            "888.de", "888poker.de"
        ])
        self.assertEqual(poker["metadata"]["first_permit_dates"], ["2023-01-24"])
        sport = by_type["Sportwetten"]
        self.assertEqual(sport["metadata"]["sales_channel"], "online")
        self.assertEqual(
            sport["metadata"]["websites"][0]["subsequent_permit_dates"],
            ["2022-12-15"],
        )
        excluded_only = GermanyAdapter().collect(
            "aktion-mensch.de", [], payload=_payload()
        )
        self.assertEqual(excluded_only["status"], "no_match")
        self.assertEqual(excluded_only["record_count"], 0)
        unknown = GermanyAdapter().collect(
            "unknown.example", ["Unknown Ltd"], payload=_payload()
        )
        self.assertEqual(unknown["status"], "no_match")

    def test_adapter_preserves_review_warning_and_offline_html(self):
        entries = _default_entries()
        entries[0]["sections"][1]["websites"] = []
        payload = _payload(entries)
        review = GermanyAdapter().collect(
            "unrelated.example",
            ["888 Germany Limited"],
            payload=payload,
        )
        self.assertEqual(review["status"], "completed")
        record = next(
            item for item in review["records"]
            if item["license_type"] == "Sportwetten"
        )
        self.assertTrue(record["review_required"])
        self.assertEqual(record["domains"], [])
        self.assertTrue(record["metadata"]["source_comparison_review_required"])
        self.assertIn("missing_websites", record["metadata"]["review_reasons"])
        self.assertTrue(any(
            warning.startswith("missing_websites:888 Germany Limited:Sportwetten")
            for warning in review["warnings"]
        ))

        html_result = GermanyAdapter().collect(
            "888.de",
            [],
            html=_page_html(_default_entries()),
        )
        self.assertEqual(html_result["status"], "completed")
        self.assertEqual(html_result["record_count"], 2)

        with mock.patch(
            "Intelligence.regulatory.germany_register.fetch_germany_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = GermanyAdapter().collect("example.com", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity("germany_ggl", GERMANY_WHITELIST_URL)
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["status"], "official_domain_verified")
        spoof = source_authenticity(
            "germany_ggl", "https://spoof.example/whitelist"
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
                                    "authority": "Gemeinsame Glücksspielbehörde der Länder (GGL)",
                                    "jurisdiction": "Germany",
                                    "license_number": None,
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
        self.assertEqual(plan["selected_source_ids"], ["germany_ggl"])

        plan_aliases = build_regulatory_plan(
            "example.com",
            {"exa_research": {"directions": {}}, "entity_resolution": {}},
            entity_resolution={},
            company_name="Example",
        )
        self.assertNotIn("germany_ggl", plan_aliases["selected_source_ids"])


if __name__ == "__main__":
    unittest.main()
