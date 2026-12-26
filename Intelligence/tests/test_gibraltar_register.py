"""Tests for the Gambling Division Gibraltar (GI) register flow."""
import contextlib
import copy
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from Intelligence.regulatory import gibraltar_register
from Intelligence.regulatory.gibraltar_register import (
    EXCLUDED_SECTIONS,
    GIBRALTAR_REGISTER_URL,
    INCLUDED_SECTIONS,
    MANIFEST_SCHEMA,
    SOURCE_ID,
    SourceUnavailable,
    ValidationError,
    build_gibraltar_index,
    compute_gibraltar_changes,
    compute_gibraltar_content_hash,
    fetch_gibraltar_payload,
    main,
    parse_gibraltar_brands_pdf_text,
    parse_gibraltar_licence_holders_html,
    parse_gibraltar_register_payload,
    parse_gibraltar_source_payload,
    refresh_gibraltar_register,
    render_gibraltar_register_text,
    validate_gibraltar_register,
)
from Intelligence.regulatory.routing import (
    OFFICIAL_SOURCES,
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import (
    GIAdapter,
    GibraltarAdapter,
    GibraltarGDAdapter,
    GibraltarGamblingDivisionAdapter,
    get_adapters,
)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-26T12:00:00+00:00"


def _pdf_url(name):
    return (
        "https://gamblingdivision.gov.gi/uploads/Licence%20Holders%20Docs/"
        + quote(name)
    )


def _row(number, holder, licence_types, pdf_name=None):
    return {
        "number": number,
        "holder": holder,
        "licence_types": list(licence_types),
        "pdf_name": pdf_name,
    }


def _sections():
    return {
        "B2C Remote Gambling Operators": [
            _row(
                1,
                "LC International Limited & ElectraWorks Limited (Entain Group)",
                ["Bookmaker (B2C)", "Gaming Operator (B2C)", "Betting Intermediary (B2C)"],
                "Entain.pdf",
            ),
            _row(
                2,
                "Jocularis Limited (t/a Casumo)",
                ["Gaming Operator (B2C)", "Bookmaker (B2C)"],
                "Jocularis.pdf",
            ),
            _row(
                3,
                "Bet Ahoy (Gibraltar) Limited",
                ["Gaming & Betting (B2C)"],
                "Bet Ahoy.pdf",
            ),
            _row(
                4,
                "Wire Action Markets Limited (WagerWire)",
                ["Betting Intermediary (B2C)"],
                "UNDER CONSTRUCTION.pdf",
            ),
            _row(
                5,
                "BV (Gibraltar) Limited",
                ["Bookmaker (B2C)", "Gaming Operator (B2C)"],
                "BetVictor.pdf",
            ),
            _row(
                6,
                "Platinum Gaming Limited (Kindred Group)",
                ["Gaming Operator (B2C)", "Bookmaker (B2C)"],
                "Platinum Gaming.pdf",
            ),
        ],
        "B2C Non-Remote Operator": [
            _row(
                1,
                "Casino (Gibraltar) Limited",
                ["B2C Non-Remote (Land Based)"],
                None,
            ),
        ],
        "B2B Remote Gambling Operators": [
            _row(
                1,
                "Markor Technology Limited (t/a Casimba)",
                ["Gambling Services (B2B)"],
                "Markor.pdf",
            ),
            _row(
                2,
                "LNW Gaming Gibraltar Limited (formerly SG Digital (Gibraltar) Limited)",
                ["Gambling Services (B2B)"],
                "LnW.pdf",
            ),
            _row(
                3,
                "Thrilltech (Gibraltar) Limited",
                ["Software Supplier (B2B)"],
                "UNDER CONSTRUCTION.pdf",
            ),
            _row(
                4,
                "IGT (Gibraltar) Limited (incorporating GTECH (Gibraltar) Limited)",
                ["Gambling Services (B2B)"],
                "IGT.pdf",
            ),
        ],
        "Gambling Operators Support Services": [
            _row(1, "Tipico Services Limited", ["Marketing/Affiliate Services"], None),
            _row(2, "SBI Digital Marketing Limited", ["Marketing/Affiliate Services"], None),
        ],
    }


def _page_html(sections=None, *, as_of="25th September 2025"):
    sections = sections or _sections()
    parts = [
        "<!doctype html><html><head>",
        "<title>Licensing Requirements | Gambling Division</title>",
        f'<meta name="description" content="As at {as_of} the licensed operators are listed here.">',
        "</head><body><section id='content'>",
        "<h1>Licence Holders</h1><p>Register of Licence Holders</p>",
    ]
    for title, rows in sections.items():
        parts.append(f"<details><summary>{title}</summary><table><tbody>")
        for row in rows:
            pdf_name = row.get("pdf_name")
            if pdf_name:
                pdf_link = (
                    '<br /><a href="https://gamblingdivision.gov.gi/uploads/'
                    f'Licence Holders Docs/{pdf_name}" target="_blank">'
                    "Approved Brands</a>"
                )
            else:
                pdf_link = ""
            parts.append(
                "<tr>"
                f"<td>&nbsp;{row['number']}</td>"
                f"<td>&nbsp;{row['holder']}{pdf_link}</td>"
                "<td>" + "<br />".join(row["licence_types"]) + "</td>"
                "</tr>"
            )
        parts.append("</tbody></table></details>")
    parts.append("</section></body></html>")
    return "".join(parts)


def _pdf_texts():
    return {
        "Entain.pdf": (
            "Entain Plc\n"
            "LC International & Electraworks Limited\n"
            "Suite 6, Atlantic Suites\n"
            "Europort Avenue\n"
            "Gibraltar\n"
            "GX11 1AA\n"
            "Telephone: +350 20078700\n"
            "www.entaingroup.com\n"
            "LC International Limited Licences\n"
            "B2C Remote Bookmaker’s Licence RGL No. 010\n"
            "B2C Remote Gaming Licence RGL No. 012\n"
            "Electraworks Limited Licences\n"
            "B2C Remote Gaming Licence RGL No. 050\n"
            "B2C Remote Bookmaker’s Licence RGL No. 051\n"
            "LC International Limited Brands\n"
            "Ladbrokes    Coral    Gala Bingo    Gala Casino    Gala Spins\n"
            "ElectraWorks Limited Brands\n"
            "BlackRush Casino (NZ)    Bwin    Coral    Foxy (NZ)\n"
            "Party Casino    Premium    Sportingbet\n"
            "Content as from 09/11/26\n"
        ),
        "Jocularis.pdf": (
            "Jocularis Limited (T/A Casumo & Dunder)\n"
            "Unit 3.14\n"
            "World Trade Center\n"
            "6 Bayside Road\n"
            "Gibraltar\n"
            "GX11 1AA\n"
            "www.casumo.com\n"
            "Licences\n"
            "B2C Remote Gaming Licence RGL No.126\n"
            "B2C Remote Bookmaker’s Licence RGL No.127\n"
            "Brands\n"
            "Casumo\n"
            "Content as from 11/08/26\n"
        ),
        "Bet Ahoy.pdf": (
            "Bet Ahoy (Gibraltar) Limited\n"
            "Gibraltar\n"
            "GX11 1AA\n"
            "Licences\n"
            "B2C Gaming (RGL 182)\n"
            "(RGL 181)\n"
            "*Effective 1st January 2027*\n"
        ),
        "UNDER CONSTRUCTION.pdf": "",
        "BetVictor.pdf": (
            "BV (Gibraltar) Limited\n"
            "Suite 2.01\n"
            "World Trade Center\n"
            "Bayside Road\n"
            "Gibraltar\n"
            "Telephone: +350 20041313\n"
            "www.betvictor.com\n"
            "Licences\n"
            "B2C Remote Bookmaker’s Licence RGL No. 001\n"
            "B2C Remote Gaming Licence RGL No. 014\n"
            "Brands\n"
            "BetVictor    BetVictor Casino    BetVictor Slots\n"
            "BetVictor Sports    The Spin Room\n"
            "Whitelabels*\n"
            "Heart Bingo    talkSPORT BET    Parimatch\n"
            "Betano    SmoothSpins    AlphiBet\n"
            "*Whitelabels - approved licenced gambling facilities provided by the Gibraltar licence holder Content as from 03/07/26\n"
        ),
        "Platinum Gaming.pdf": (
            "Platinum Gaming Limited (Kindred Group)\n"
            "4th Floor\n"
            "World Trade Center\n"
            "Bayside Road\n"
            "Gibraltar\n"
            "GX11 1AA\n"
            "Telephone: +350 20044000\n"
            "www.unibet.co.uk\n"
            "www.32Red.com\n"
            "Licences\n"
            "B2C Remote Gaming Licence RGL No.91\n"
            "B2C Remote Bookmaker’s Licence RGL No.92\n"
            "Brands\n"
            "32Red    Unibet    uk.bingo.com\n"
            "Content as from 10/08/26\n"
        ),
        "Markor.pdf": (
            "Markor Technology Limited (MTL) t/a Casimba Gaming\n"
            "Suite 811\n"
            "Europort\n"
            "Gibraltar\n"
            "GX11 1AA\n"
            "www.markortech.com\n"
            "www.casimbagaming.com\n"
            "Licences\n"
            "B2B Gambling Services RGL No. 152\n"
            "Content as from 10/08/26\n"
        ),
        "LnW.pdf": (
            "LNW Gaming Gibraltar Limited\n"
            "Suite 4.1\n"
            "International House\n"
            "Bell Lane\n"
            "Gibraltar\n"
            "GX11 1AA\n"
            "www.lnw.com\n"
            "Licences\n"
            "B2B Gambling Services RGL No.073\n"
            "Content as from 12/08/26\n"
        ),
        "IGT.pdf": (
            "IGT (Gibraltar) Limited\n"
            "37 / 6 Line Wall Road\n"
            "Gibraltar\n"
            "GX11 1AA\n"
            "www.igt.com\n"
            "Licences\n"
            "B2B Gambling Services RGL No.090\n"
            "Content as from 10/08/26\n"
        ),
    }


def _documents(pdf_texts=None):
    texts = pdf_texts if pdf_texts is not None else _pdf_texts()
    documents = {}
    for name, text in texts.items():
        url = _pdf_url(name)
        documents[url] = {
            "url": url,
            "text": text,
            "sha256": "a" * 64,
            "byte_length": len(text.encode("utf-8")),
            "content_type": "application/pdf",
            "http_status": 200,
            "page_count": 1,
            "extraction_mode": "provided_text",
        }
    return documents


def _payload(sections=None, pdf_texts=None, *, as_of="25th September 2025"):
    return {
        "source_url": GIBRALTAR_REGISTER_URL,
        "retrieved_at": RETRIEVED_AT,
        "page": {
            "url": GIBRALTAR_REGISTER_URL,
            "html": _page_html(sections, as_of=as_of),
            "sha256": "b" * 64,
            "byte_length": 1234,
            "content_type": "text/html",
            "http_status": 200,
        },
        "documents": _documents(pdf_texts),
    }


def _index(sections=None, pdf_texts=None, as_of="25th September 2025"):
    return build_gibraltar_index(
        parse_gibraltar_source_payload(
            _payload(sections, pdf_texts, as_of=as_of), now=NOW
        )
    )


class GibraltarPdfParsingTests(unittest.TestCase):
    def test_parse_entain_multientity_document(self):
        parsed = parse_gibraltar_brands_pdf_text(_pdf_texts()["Entain.pdf"])
        self.assertEqual(parsed["document_title"], "Entain Plc")
        self.assertIn("LC International & Electraworks Limited", parsed["header_lines"])
        self.assertEqual(
            parsed["address"],
            "Suite 6, Atlantic Suites, Europort Avenue, Gibraltar, GX11 1AA",
        )
        self.assertEqual(parsed["telephone"], "+350 20078700")
        self.assertEqual([item["domain"] for item in parsed["websites"]], ["entaingroup.com"])
        self.assertEqual(parsed["content_as_from_text"], "09/11/26")
        self.assertEqual(parsed["content_as_from_date"], "2026-11-09")
        self.assertEqual(len(parsed["licences"]), 4)
        self.assertEqual(
            [item["licence_number"] for item in parsed["licences"]],
            ["010", "012", "050", "051"],
        )
        self.assertEqual(
            [item["entity_name"] for item in parsed["licences"]],
            [
                "LC International Limited",
                "LC International Limited",
                "Electraworks Limited",
                "Electraworks Limited",
            ],
        )
        self.assertIn("Ladbrokes", parsed["brands"])
        self.assertIn("Party Casino", parsed["brands"])
        self.assertIn("Coral", parsed["brands"])
        self.assertEqual(len(parsed["entities"]), 2)
        self.assertEqual(
            parsed["entities"][0]["entity_name"], "LC International Limited"
        )
        self.assertEqual(
            parsed["entities"][0]["brands"],
            ["Ladbrokes", "Coral", "Gala Bingo", "Gala Casino", "Gala Spins"],
        )

    def test_parse_betvictor_whitelabel_and_platinum_brand_only_domain(self):
        betvictor = parse_gibraltar_brands_pdf_text(
            _pdf_texts()["BetVictor.pdf"]
        )
        self.assertEqual(
            betvictor["brands"],
            [
                "BetVictor", "BetVictor Casino", "BetVictor Slots",
                "BetVictor Sports", "The Spin Room",
            ],
        )
        self.assertEqual(
            betvictor["whitelabels"],
            [
                "Heart Bingo", "talkSPORT BET", "Parimatch",
                "Betano", "SmoothSpins", "AlphiBet",
            ],
        )
        self.assertIn("Whitelabels - approved licenced gambling facilities", betvictor["whitelabel_note"])
        self.assertEqual(betvictor["content_as_from_date"], "2026-07-03")
        self.assertEqual(betvictor["websites"][0]["domain"], "betvictor.com")

        platinum = parse_gibraltar_brands_pdf_text(
            _pdf_texts()["Platinum Gaming.pdf"]
        )
        self.assertEqual([w["domain"] for w in platinum["websites"]], ["unibet.co.uk", "32red.com"])
        self.assertIn("uk.bingo.com", platinum["brands"])
        self.assertNotIn(
            "uk.bingo.com",
            {w["domain"] for w in platinum["websites"]},
        )
        self.assertEqual(platinum["telephone"], "+350 20044000")

    def test_parse_bet_ahoy_effective_note_and_markor_lnw(self):
        bet_ahoy = parse_gibraltar_brands_pdf_text(_pdf_texts()["Bet Ahoy.pdf"])
        self.assertEqual(
            [item["licence_number"] for item in bet_ahoy["licences"]],
            ["182", "181"],
        )
        self.assertEqual(bet_ahoy["licences"][0]["licence_type_raw"], "B2C Gaming")
        self.assertIsNone(bet_ahoy["licences"][1]["licence_type_raw"])
        self.assertIn("missing_licence_type:181", bet_ahoy["warnings"])
        self.assertEqual(bet_ahoy["effective_date"], "2027-01-01")
        self.assertIn("Effective 1st January 2027", bet_ahoy["effective_note_raw"])
        self.assertEqual(bet_ahoy["brands"], [])
        self.assertEqual(bet_ahoy["brands_status"], "brands_not_published")

        markor = parse_gibraltar_brands_pdf_text(_pdf_texts()["Markor.pdf"])
        self.assertEqual(
            [item["domain"] for item in markor["websites"]],
            ["markortech.com", "casimbagaming.com"],
        )
        self.assertEqual(markor["licences"][0]["licence_number"], "152")
        lnw = parse_gibraltar_brands_pdf_text(_pdf_texts()["LnW.pdf"])
        self.assertEqual(lnw["document_title"], "LNW Gaming Gibraltar Limited")
        self.assertEqual(lnw["licences"][0]["licence_number"], "073")
        self.assertEqual(lnw["licences"][0]["licence_type_raw"], "B2B Gambling Services")
        self.assertEqual(lnw["brands_status"], "brands_not_published")

    def test_parse_empty_and_invalid_pdf_texts(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_gibraltar_brands_pdf_text(_pdf_texts()["UNDER CONSTRUCTION.pdf"])
        self.assertIn("empty_document_text", str(ctx.exception))
        with self.assertRaises(ValidationError):
            parse_gibraltar_brands_pdf_text("")


class GibraltarHtmlParsingTests(unittest.TestCase):
    def test_parse_register_page_sections_rows_aliases_and_exclusions(self):
        page = parse_gibraltar_licence_holders_html(_page_html())
        self.assertEqual(
            [(item["section_key"], item["row_count"], item["included"], item["excluded"])
             for item in page["sections"]],
            [
                ("b2c_remote", 6, True, False),
                ("b2c_non_remote", 1, True, False),
                ("b2b_remote", 4, True, False),
                ("support_services", 2, False, True),
            ],
        )
        self.assertEqual(page["entry_count"], 11)
        self.assertEqual(page["excluded_entry_count"], 2)
        self.assertEqual(page["as_of_text"], "25 September 2025")
        self.assertEqual(page["as_of_date"], "2025-09-25")
        self.assertEqual(page["as_of_source"], "meta_description")
        self.assertEqual(len(page["approved_brands_pdf_urls"]), 9)
        by_section = {}
        for entry in page["entries"]:
            by_section[(entry["section_key"], entry["row_number"])] = entry
        entain = by_section[("b2c_remote", 1)]
        self.assertEqual(
            entain["operator_name"],
            "LC International Limited & ElectraWorks Limited (Entain Group)",
        )
        self.assertEqual(entain["licence_types"], [
            "Bookmaker (B2C)", "Gaming Operator (B2C)", "Betting Intermediary (B2C)",
        ])
        self.assertEqual(
            entain["licence_type_keys"],
            ["bookmaker_b2c", "gaming_operator_b2c", "betting_intermediary_b2c"],
        )
        self.assertEqual(
            entain["approved_brands_pdf_url"], _pdf_url("Entain.pdf")
        )
        self.assertIsNone(by_section[("b2c_non_remote", 1)]["approved_brands_pdf_url"])
        self.assertEqual(
            by_section[("b2c_non_remote", 1)]["licence_type_keys"],
            ["b2c_non_remote_land_based"],
        )
        self.assertEqual(
            by_section[("b2b_remote", 3)]["licence_type_keys"],
            ["software_supplier_b2b"],
        )

    def test_parse_holder_names_nested_parentheses(self):
        parsed = gibraltar_register._parse_holder_name(
            "LNW Gaming Gibraltar Limited (formerly SG Digital (Gibraltar) Limited)"
        )
        self.assertEqual(parsed["legal_name"], "LNW Gaming Gibraltar Limited")
        self.assertEqual(parsed["former_names"], ["SG Digital (Gibraltar) Limited"])
        self.assertIn("SG Digital (Gibraltar) Limited", parsed["aliases"])
        igt = gibraltar_register._parse_holder_name(
            "IGT (Gibraltar) Limited (incorporating GTECH (Gibraltar) Limited)"
        )
        self.assertEqual(igt["legal_name"], "IGT (Gibraltar) Limited")
        self.assertIn("incorporating GTECH (Gibraltar) Limited", igt["aliases"])
        casumo = gibraltar_register._parse_holder_name(
            "Jocularis Limited (t/a Casumo)"
        )
        self.assertEqual(casumo["trading_names"], ["Casumo"])
        self.assertIn("Casumo", casumo["aliases"])
        group = gibraltar_register._parse_holder_name(
            "Virtual Global Digital Services Limited (Evoke / 888)"
        )
        self.assertIn("Evoke", group["aliases"])
        self.assertIn("888", group["aliases"])

    def test_parse_errors_for_missing_page_and_challenge(self):
        with self.assertRaises(ValidationError):
            parse_gibraltar_licence_holders_html("")
        with self.assertRaises(ValidationError) as ctx:
            parse_gibraltar_licence_holders_html(
                "<html>Just a moment... enable JavaScript and cookies</html>"
            )
        self.assertIn("challenge_detected", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_gibraltar_licence_holders_html("<html><body>no tables</body></html>")
        self.assertIn("empty_register", str(ctx.exception))


class GibraltarSourceAndIndexTests(unittest.TestCase):
    def test_source_payload_and_index_shape(self):
        source = parse_gibraltar_source_payload(_payload(), now=NOW)
        self.assertEqual(source["entry_count"], 11)
        self.assertEqual(source["excluded_entry_count"], 2)
        self.assertEqual(
            len(source["documents"]["approved_brands_pdf"]), 9
        )
        index = build_gibraltar_index(source)
        self.assertEqual(index["schema"], "gibraltar_register/1")
        self.assertEqual(index["source_id"], SOURCE_ID)
        self.assertEqual(index["source_code"], "GI")
        self.assertEqual(index["jurisdiction"], "Gibraltar")
        self.assertEqual(index["filter"]["included_sections"], list(INCLUDED_SECTIONS))
        self.assertEqual(index["filter"]["excluded_sections"], list(EXCLUDED_SECTIONS))
        self.assertEqual(index["filter"]["raw_operator_entries"], 13)
        self.assertEqual(index["filter"]["included_operator_entries"], 11)
        self.assertEqual(index["filter"]["excluded_operator_entries"], 2)
        counts = index["counts"]
        self.assertEqual(counts["operators"], 11)
        self.assertEqual(counts["b2c_remote_operators"], 6)
        self.assertEqual(counts["b2c_non_remote_operators"], 1)
        self.assertEqual(counts["b2b_remote_operators"], 4)
        self.assertEqual(counts["holders_with_approved_brands_pdf"], 10)
        self.assertEqual(counts["holders_without_approved_brands_pdf"], 1)
        self.assertEqual(counts["approved_brands_documents"], 9)
        self.assertEqual(counts["documents_with_text"], 8)
        self.assertEqual(counts["holders_with_document_empty"], 2)
        self.assertEqual(counts["holders_with_document_not_listed"], 1)
        self.assertEqual(counts["licences"], 15)
        self.assertEqual(counts["holders_with_whitelabels"], 1)
        self.assertEqual(counts["whitelabel_entries"], 6)
        self.assertEqual(counts["brand_entries"], 20)
        self.assertEqual(counts["licence_domains"], 9)
        self.assertEqual(counts["unique_domains"], 9)
        self.assertEqual(counts["operators_with_review_required"], 3)
        self.assertEqual(validate_gibraltar_register(index), [])
        self.assertTrue(index["excluded_entries"])
        self.assertTrue(all(
            item["section_key"] == "support_services"
            for item in index["excluded_entries"]
        ))
        text = render_gibraltar_register_text(index)
        self.assertIn("Gambling Division Gibraltar", text)
        self.assertIn("LC International Limited", text)
        self.assertIn("brand_domain_established=false", text)
        self.assertIn("Excluded sections", text)

    def test_operator_licences_brands_domains_and_no_brand_domain_inference(self):
        index = _index()
        by_section_row = {
            (item["section_key"], item["row_number"]): item
            for item in index["operators"]
        }
        entain = by_section_row[("b2c_remote", 1)]
        self.assertEqual(entain["legal_name"], "LC International Limited & ElectraWorks Limited")
        self.assertEqual(entain["aliases"], ["Entain Group"])
        self.assertEqual(entain["licence_numbers"], ["010", "012", "050", "051"])
        self.assertEqual(entain["licence_count"], 4)
        self.assertTrue(all(item["licence_scope"] == "b2c" for item in entain["licences"]))
        self.assertEqual(len(entain["brands_by_entity"]), 2)
        self.assertEqual(entain["domain_names"], ["entaingroup.com"])
        self.assertEqual(
            entain["address"],
            "Suite 6, Atlantic Suites, Europort Avenue, Gibraltar, GX11 1AA",
        )
        self.assertEqual(entain["telephone"], "+350 20078700")
        self.assertEqual(entain["content_as_from_date"], "2026-11-09")
        self.assertEqual(entain["approved_brands_document_status"], "parsed")

        casumo = by_section_row[("b2c_remote", 2)]
        self.assertEqual(casumo["legal_name"], "Jocularis Limited")
        self.assertEqual(casumo["trading_names"], ["Casumo"])
        self.assertIn("Casumo", casumo["aliases"])
        self.assertEqual(casumo["brand_names"], ["Casumo"])
        self.assertEqual(casumo["domain_names"], ["casumo.com"])
        self.assertEqual(casumo["pdf_document_title"], "Jocularis Limited (T/A Casumo & Dunder)")
        self.assertEqual(casumo["licence_numbers"], ["126", "127"])

        platinum = by_section_row[("b2c_remote", 6)]
        self.assertEqual(platinum["domain_names"], ["32red.com", "unibet.co.uk"])
        self.assertIn("uk.bingo.com", platinum["brand_names"])
        self.assertNotIn("uk.bingo.com", platinum["domain_names"])
        self.assertFalse(any(
            link["brand_domain_established"]
            for link in index["licence_domains"]
        ))
        self.assertTrue(all(
            link["domain_scope"] == "holder_website_published_in_pdf"
            for link in index["licence_domains"]
        ))

        bet_ahoy = by_section_row[("b2c_remote", 3)]
        self.assertEqual(bet_ahoy["approved_brands_document_status"], "parsed")
        self.assertEqual(bet_ahoy["effective_date"], "2027-01-01")
        self.assertIn("missing_licence_type", bet_ahoy["review_reasons"])
        self.assertIn("no_brands_published", bet_ahoy["review_reasons"])
        self.assertEqual(len(bet_ahoy["licences"]), 2)
        self.assertIsNone(bet_ahoy["licences"][1]["licence_type_raw"])

        wire = by_section_row[("b2c_remote", 4)]
        self.assertEqual(wire["approved_brands_document_status"], "empty_document")
        self.assertIn("approved_brands_pdf_empty", wire["review_reasons"])
        self.assertEqual(wire["websites"], [])
        self.assertEqual(wire["website_status"], "document_no_text")

        non_remote = by_section_row[("b2c_non_remote", 1)]
        self.assertIsNone(non_remote["approved_brands_pdf_url"])
        self.assertEqual(non_remote["approved_brands_document_status"], "not_listed")
        self.assertFalse(non_remote["review_required"])
        self.assertEqual(non_remote["scope_group"], "B2C")
        self.assertEqual(non_remote["licences"], [])

        markor = by_section_row[("b2b_remote", 1)]
        self.assertEqual(markor["trading_names"], ["Casimba"])
        self.assertEqual(markor["domain_names"], ["casimbagaming.com", "markortech.com"])
        self.assertEqual(markor["licence_numbers"], ["152"])
        self.assertEqual(markor["licences"][0]["licence_scope"], "b2b")

        lnw = by_section_row[("b2b_remote", 2)]
        self.assertEqual(lnw["legal_name"], "LNW Gaming Gibraltar Limited")
        self.assertEqual(lnw["former_names"], ["SG Digital (Gibraltar) Limited"])
        self.assertEqual(lnw["domain_names"], ["lnw.com"])

        shared_docs = [
            item for item in index["licence_domains"]
            if item["domain"] == "casimbagaming.com"
        ]
        self.assertEqual(len(shared_docs), 1)
        self.assertEqual(shared_docs[0]["licence_ids"], [markor["licences"][0]["licence_id"]])

    def test_source_payload_validation_and_document_statuses(self):
        with self.assertRaises(ValidationError):
            parse_gibraltar_source_payload({"source_url": GIBRALTAR_REGISTER_URL})
        with self.assertRaises(ValidationError) as ctx:
            parse_gibraltar_source_payload({
                "page": {
                    "url": "https://spoof.example/licence-holders",
                    "html": _page_html(),
                },
                "documents": _documents(),
            })
        self.assertIn("unexpected_page_host", str(ctx.exception))

        payload = _payload()
        del payload["documents"][_pdf_url("Entain.pdf")]
        payload["documents"][_pdf_url("Markor.pdf")] = {
            "url": _pdf_url("Markor.pdf"),
            "status": "unavailable",
            "reason": "fetch_failed",
        }
        payload["documents"][_pdf_url("LnW.pdf")] = {
            "url": _pdf_url("LnW.pdf"),
            "pdf_bytes": "not a pdf",
        }
        source = parse_gibraltar_source_payload(payload, now=NOW)
        docs = source["documents"]["approved_brands_pdf"]
        self.assertNotIn(_pdf_url("Entain.pdf"), docs)
        self.assertEqual(docs[_pdf_url("Markor.pdf")]["status"], "unavailable")
        self.assertEqual(docs[_pdf_url("LnW.pdf")]["status"], "invalid_document")
        self.assertIn("invalid_pdf", docs[_pdf_url("LnW.pdf")]["reason"])
        self.assertTrue(any(
            warning.startswith("approved_brands_document_missing:")
            for warning in source["warnings"]
        ))

    def test_hash_ignores_dates_and_byte_metadata_but_changes_content(self):
        source1 = parse_gibraltar_source_payload(_payload(), now=NOW)
        source2 = parse_gibraltar_source_payload(
            _payload(as_of="26th September 2025"), now=NOW
        )
        payload3 = _payload()
        for entry in payload3["documents"].values():
            entry["sha256"] = "c" * 64
            entry["byte_length"] = 999
        source3 = parse_gibraltar_source_payload(payload3, now=NOW)
        hash1, components1 = compute_gibraltar_content_hash(source1)
        self.assertEqual(hash1, compute_gibraltar_content_hash(source2)[0])
        self.assertEqual(hash1, compute_gibraltar_content_hash(source3)[0])
        self.assertIn("operators", components1)
        self.assertIn("scope", components1)

        texts = _pdf_texts()
        texts["Entain.pdf"] = texts["Entain.pdf"].replace(
            "Content as from 09/11/26", "Content as from 10/11/26"
        )
        same_content = parse_gibraltar_source_payload(
            _payload(pdf_texts=texts), now=NOW
        )
        self.assertEqual(
            hash1, compute_gibraltar_content_hash(same_content)[0]
        )
        texts = _pdf_texts()
        texts["Entain.pdf"] = texts["Entain.pdf"].replace(
            "Ladbrokes", "Ladbrokes New"
        )
        changed = parse_gibraltar_source_payload(
            _payload(pdf_texts=texts), now=NOW
        )
        self.assertNotEqual(
            hash1, compute_gibraltar_content_hash(changed)[0]
        )

    def test_parse_register_payload_tolerates_top_level_html_and_text_docs(self):
        payload = {
            "source_url": GIBRALTAR_REGISTER_URL,
            "html": _page_html(),
            "documents": {
                name: text
                for name, text in [
                    (_pdf_url("Entain.pdf"), _pdf_texts()["Entain.pdf"]),
                    (_pdf_url("Jocularis.pdf"), _pdf_texts()["Jocularis.pdf"]),
                    (_pdf_url("Bet Ahoy.pdf"), _pdf_texts()["Bet Ahoy.pdf"]),
                    (_pdf_url("UNDER CONSTRUCTION.pdf"), _pdf_texts()["UNDER CONSTRUCTION.pdf"]),
                    (_pdf_url("BetVictor.pdf"), _pdf_texts()["BetVictor.pdf"]),
                    (_pdf_url("Platinum Gaming.pdf"), _pdf_texts()["Platinum Gaming.pdf"]),
                    (_pdf_url("Markor.pdf"), _pdf_texts()["Markor.pdf"]),
                    (_pdf_url("LnW.pdf"), _pdf_texts()["LnW.pdf"]),
                    (_pdf_url("IGT.pdf"), _pdf_texts()["IGT.pdf"]),
                ]
            },
        }
        index = parse_gibraltar_register_payload(payload, now=NOW)
        self.assertEqual(index["counts"]["operators"], 11)


class GibraltarValidationTests(unittest.TestCase):
    def test_validation_rejects_corrupt_index(self):
        index = _index()
        broken = copy.deepcopy(index)
        broken["counts"]["licences"] = 999
        with self.assertRaises(ValidationError) as ctx:
            validate_gibraltar_register(broken)
        self.assertIn("count_mismatch", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["operators"][0]["licence_type_keys"] = []
        broken["operators"][0]["brand_count"] = 99
        with self.assertRaises(ValidationError) as ctx:
            validate_gibraltar_register(broken)
        self.assertIn("brand_count_mismatch", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licence_domains"][0]["domain"] = "wrong.example"
        with self.assertRaises(ValidationError) as ctx:
            validate_gibraltar_register(broken)
        self.assertIn("domain_mismatch", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licence_domains"][0]["brand_domain_established"] = True
        with self.assertRaises(ValidationError) as ctx:
            validate_gibraltar_register(broken)
        self.assertIn("brand_domain_flag_invalid", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["operator_id"] = "missing"
        with self.assertRaises(ValidationError) as ctx:
            validate_gibraltar_register(broken)
        self.assertIn("missing_operator_reference", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["licence_scope"] = "other"
        with self.assertRaises(ValidationError) as ctx:
            validate_gibraltar_register(broken)
        self.assertIn("invalid_licence_scope", str(ctx.exception))

    def test_validation_drop_ratio_and_decrease_warning(self):
        full = _index()
        sections = _sections()
        # Keep only one holder with full PDF content to trigger a drop.
        sections["B2C Remote Gambling Operators"] = [
            sections["B2C Remote Gambling Operators"][1]
        ]
        smaller = _index(sections)
        with self.assertRaises(ValidationError) as ctx:
            validate_gibraltar_register(smaller, full, max_drop_ratio=0.2)
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(validate_gibraltar_register(full, full), [])
        # Drop one holder but keep enough data for the 50% threshold warning.
        sections = _sections()
        sections["B2C Remote Gambling Operators"] = sections["B2C Remote Gambling Operators"][:5]
        reduced = _index(sections)
        warnings = validate_gibraltar_register(
            reduced, full, max_drop_ratio=0.5
        )
        self.assertTrue(any(item.startswith("count_decreased:") for item in warnings))


class GibraltarChangesTests(unittest.TestCase):
    def test_changes_report_brand_website_and_licence_changes(self):
        previous = _index()
        texts = _pdf_texts()
        texts["Jocularis.pdf"] = texts["Jocularis.pdf"].replace(
            "Casumo\n", "Casumo Dunder\n"
        )
        texts["Markor.pdf"] = texts["Markor.pdf"].replace(
            "www.markortech.com", "www.markor-new.com"
        )
        sections = _sections()
        current = _index(sections, texts)
        payload = _payload(sections, texts)
        payload["documents"][_pdf_url("IGT.pdf")] = {
            "url": _pdf_url("IGT.pdf"),
            "status": "unavailable",
            "reason": "fetch_failed",
        }
        current = parse_gibraltar_register_payload(payload, now=NOW)
        changes = compute_gibraltar_changes(previous, current)
        self.assertTrue(changes["has_previous"])
        self.assertGreater(changes["operator_brand_change_count"], 0)
        self.assertGreater(changes["operator_website_change_count"], 0)
        self.assertGreater(changes["operator_detail_change_count"], 0)
        self.assertGreater(changes["operator_document_change_count"], 0)
        self.assertIn("markor-new.com", changes["domains_added"])
        self.assertIn("markortech.com", changes["domains_removed"])

    def test_changes_added_and_removed_operator_and_licence(self):
        previous = _index()
        sections = _sections()
        sections["B2B Remote Gambling Operators"] = [
            item for item in sections["B2B Remote Gambling Operators"]
            if item["number"] != 4
        ]
        current = _index(sections)
        changes = compute_gibraltar_changes(previous, current)
        self.assertEqual(changes["operators_removed"], 1)
        self.assertEqual(changes["licences_removed"], 1)
        self.assertGreater(changes["domains_removed_count"], 0)


class GibraltarFetchTests(unittest.TestCase):
    def _small_page(self):
        return (
            "<html><head><title>Licence Holders</title>"
            '<meta name="description" content="As at 25th September 2025 the licensed operators are listed here.">'
            "</head><body>"
            "<details><summary>B2C Remote Gambling Operators</summary><table><tbody>"
            "<tr><td>1</td><td>Jocularis Limited (t/a Casumo)<br />"
            f'<a href="https://gamblingdivision.gov.gi/uploads/Licence Holders Docs/Jocularis.pdf">Approved Brands</a></td>'
            "<td>Gaming Operator&nbsp;(B2C)</td></tr>"
            "</tbody></table></details>"
            "</body></html>"
        )

    def test_fetch_payload_requests_page_and_unique_pdfs(self):
        page_html = self._small_page()
        page_bytes = page_html.encode("utf-8")
        pdf_bytes = b"%PDF-1.7 fake pdf bytes"
        seen_urls = []

        def fake_get_once(url, *, timeout, expect_pdf=False):
            seen_urls.append((url, expect_pdf))
            if not expect_pdf:
                return page_bytes, {"content-type": "text/html"}, 200
            return pdf_bytes, {"content-type": "application/pdf"}, 200

        with mock.patch.object(
            gibraltar_register, "_http_get_once", side_effect=fake_get_once
        ), mock.patch.object(
            gibraltar_register.time, "sleep"
        ) as sleep_mock, mock.patch.object(
            gibraltar_register,
            "_extract_pdf_text",
            return_value=(_pdf_texts()["Jocularis.pdf"], 1),
        ) as extract_mock:
            payload = fetch_gibraltar_payload(request_delay=0.5)
        self.assertEqual(len(seen_urls), 2)
        self.assertEqual(seen_urls[0], (GIBRALTAR_REGISTER_URL, False))
        self.assertEqual(
            seen_urls[1], (_pdf_url("Jocularis.pdf"), True)
        )
        # No delay before the first PDF; page metadata and document text are returned.
        sleep_mock.assert_not_called()
        extract_mock.assert_called_once_with(pdf_bytes, layout=True)
        doc = payload["documents"][_pdf_url("Jocularis.pdf")]
        self.assertEqual(doc["status"], "provided")
        self.assertEqual(doc["page_count"], 1)
        self.assertEqual(doc["sha256"], gibraltar_register._sha256_bytes(pdf_bytes))
        self.assertEqual(payload["page"]["url"], GIBRALTAR_REGISTER_URL)
        self.assertEqual(len(payload["requests"]), 2)

    def test_fetch_handles_document_failures_and_retries(self):
        page_html = self._small_page().replace(
            "Gaming Operator&nbsp;(B2C)</td></tr>",
            "Gaming Operator&nbsp;(B2C)</td></tr>"
            "</tbody></table></details>"
            "<details><summary>B2B Remote Gambling Operators</summary><table><tbody>"
            "<tr><td>1</td><td>Markor Technology Limited (t/a Casimba)<br />"
            f'<a href="https://gamblingdivision.gov.gi/uploads/Licence Holders Docs/Markor.pdf">Approved Brands</a></td>'
            "<td>Gambling Services&nbsp;(B2B)</td></tr>",
        )
        page_bytes = page_html.encode("utf-8")

        def fake_get_once(url, *, timeout, expect_pdf=False):
            if not expect_pdf:
                return page_bytes, {"content-type": "text/html"}, 200
            if "Jocularis" in url:
                raise gibraltar_register._RateLimited(0.01)
            if "Markor" in url:
                return b"not a pdf", {"content-type": "application/pdf"}, 200
            raise AssertionError(url)

        with mock.patch.object(
            gibraltar_register, "_http_get_once", side_effect=fake_get_once
        ), mock.patch.object(
            gibraltar_register.time, "sleep"
        ) as sleep_mock:
            payload = fetch_gibraltar_payload(
                request_delay=0.0, max_retries=1
            )
        docs = payload["documents"]
        # The rate-limited PDF retries and succeeds on the second attempt only if
        # the fake returns data; here it always raises, so it becomes unavailable.
        self.assertEqual(docs[_pdf_url("Jocularis.pdf")]["status"], "unavailable")
        self.assertEqual(docs[_pdf_url("Markor.pdf")]["status"], "unavailable")
        self.assertGreaterEqual(sleep_mock.call_count, 1)

    def test_fetch_rejects_bad_page_types_and_challenges(self):
        with mock.patch.object(
            gibraltar_register,
            "_http_get_once",
            return_value=(b"<html>Just a moment...</html>", {"content-type": "text/html"}, 200),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_gibraltar_payload(max_retries=0)
        self.assertIn("challenge_detected", str(ctx.exception))
        with mock.patch.object(
            gibraltar_register,
            "_http_get_once",
            return_value=(b"{}", {"content-type": "application/json"}, 200),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_gibraltar_payload(max_retries=0)
        self.assertIn("unexpected_content_type", str(ctx.exception))
        with self.assertRaises(SourceUnavailable):
            gibraltar_register._extract_pdf_text(b"")
        with self.assertRaises(SourceUnavailable):
            gibraltar_register._extract_pdf_text(b"not a pdf")


class GibraltarPublishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "gibraltar"

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        payload = _payload()
        payload["documents"][_pdf_url("Entain.pdf")]["pdf_bytes"] = b"%PDF-1.7 fake"
        result = refresh_gibraltar_register(
            output_root=self.root,
            payload=payload,
            keep_raw=True,
            now=NOW,
        )
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["counts"]["operators"], 11)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], MANIFEST_SCHEMA)
        self.assertEqual(latest["source_id"], SOURCE_ID)
        self.assertEqual(latest["snapshot_id"], result["snapshot_id"])
        self.assertEqual(latest["observation_count"], 1)
        snapshot_dir = self.root / result["snapshot_ref"]
        self.assertTrue((snapshot_dir / "gibraltar_register.json").is_file())
        self.assertTrue((snapshot_dir / "gibraltar_register.txt").is_file())
        self.assertTrue((snapshot_dir / "manifest.json").is_file())
        raw_dir = snapshot_dir / "raw"
        self.assertTrue((raw_dir / "register_page.html").is_file())
        self.assertTrue((raw_dir / "pdf_text").is_dir())
        self.assertTrue(list((raw_dir / "pdf_text").glob("*.txt")))
        self.assertTrue(list((raw_dir / "pdf").glob("*.pdf")))
        self.assertTrue((raw_dir / "documents.json").is_file())
        index = json.loads(
            (snapshot_dir / "gibraltar_register.json").read_text(encoding="utf-8")
        )
        self.assertEqual(index["counts"]["operators"], 11)
        self.assertIn(
            "LC International Limited",
            (snapshot_dir / "gibraltar_register.txt").read_text(encoding="utf-8"),
        )
        lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0])["status"], "published")

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_gibraltar_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        self.assertEqual(first["status"], "published")
        payload2 = _payload(as_of="26th September 2025")
        for entry in payload2["documents"].values():
            entry["sha256"] = "d" * 64
        texts = _pdf_texts()
        texts["Entain.pdf"] = texts["Entain.pdf"].replace(
            "Content as from 09/11/26", "Content as from 10/11/26"
        )
        payload2["documents"] = _documents(texts)
        second = refresh_gibraltar_register(
            output_root=self.root,
            payload=payload2,
            now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["observation_count"], 2)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)

    def test_refresh_changed_content_publishes_changes(self):
        first = refresh_gibraltar_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        texts = _pdf_texts()
        texts["Jocularis.pdf"] = texts["Jocularis.pdf"].replace(
            "Casumo\n", "Casumo New\n"
        )
        second = refresh_gibraltar_register(
            output_root=self.root,
            payload=_payload(pdf_texts=texts),
            now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertTrue(second["changes"]["has_previous"])
        self.assertGreater(second["changes"]["operator_brand_change_count"], 0)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_gibraltar_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        with self.assertRaises(SourceUnavailable):
            refresh_gibraltar_register(
                output_root=self.root,
                fetcher=lambda: (_ for _ in ()).throw(SourceUnavailable("fetch_failed")),
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        with self.assertRaises(ValidationError):
            refresh_gibraltar_register(
                output_root=self.root,
                payload={"page": {"url": GIBRALTAR_REGISTER_URL, "html": "bad"}},
                now=datetime(2026, 12, 27, 12, 1, tzinfo=timezone.utc),
            )
        sections = _sections()
        sections["B2C Remote Gambling Operators"] = [
            sections["B2C Remote Gambling Operators"][1]
        ]
        sections["B2B Remote Gambling Operators"] = []
        sections["B2C Non-Remote Operator"] = []
        with self.assertRaises(ValidationError) as ctx:
            refresh_gibraltar_register(
                output_root=self.root,
                payload=_payload(sections=sections),
                now=datetime(2026, 12, 27, 12, 2, tzinfo=timezone.utc),
            )
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(len(list((self.root / "failed").glob("*.json"))), 3)
        self.assertEqual(first["status"], "published")

    def test_cli_payload_json(self):
        payload_path = Path(self.root.parent) / "payload.json"
        payload_path.write_text(json.dumps(_payload()), encoding="utf-8")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 0)
        output = json.loads(stdout.getvalue())
        self.assertEqual(output["status"], "published")
        self.assertEqual(output["counts"]["operators"], 11)
        bad_path = Path(self.root.parent) / "bad.json"
        bad_path.write_text("not json", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(bad_path),
            ])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stderr.getvalue())["status"], "failed")


class GibraltarAdapterTests(unittest.TestCase):
    def _collect(self, domain, names, **kwargs):
        return GibraltarAdapter().collect(
            domain, names,
            html=_page_html(),
            documents=_documents(),
            **kwargs,
        )

    def test_adapter_matches_by_domain_name_and_alias(self):
        self.assertIs(GibraltarAdapter, GibraltarGamblingDivisionAdapter)
        self.assertIs(GibraltarAdapter, GibraltarGDAdapter)
        self.assertIs(GibraltarAdapter, GIAdapter)
        by_domain = self._collect("https://casumo.com/", [])
        self.assertEqual(by_domain["status"], "completed")
        self.assertEqual(by_domain["record_count"], 1)
        record = by_domain["records"][0]
        self.assertEqual(record["holder_name"], "Jocularis Limited (t/a Casumo)")
        self.assertEqual(record["entity_match_basis"], "domain")
        self.assertEqual(record["license_number"], "126")
        self.assertEqual(record["domains"], ["casumo.com"])
        self.assertEqual(record["brand_names"], ["Casumo"])
        self.assertIn("Jocularis Limited (T/A Casumo & Dunder)", record["metadata"]["pdf_document_title"])
        self.assertEqual(len(record["metadata"]["licences"]), 2)

        by_name = self._collect("not-listed.example", ["LC International Limited"])
        self.assertEqual(by_name["status"], "completed")
        self.assertEqual(by_name["records"][0]["holder_name"], "LC International Limited & ElectraWorks Limited (Entain Group)")
        self.assertEqual(by_name["records"][0]["entity_match_basis"], "company_name")
        self.assertEqual(len(by_name["records"][0]["metadata"]["licences"]), 4)

        by_trading_name = self._collect("not-listed.example", ["Casumo"])
        self.assertEqual(by_trading_name["record_count"], 1)
        self.assertEqual(by_trading_name["records"][0]["metadata"]["legal_name"], "Jocularis Limited")

        by_former_name = self._collect("not-listed.example", ["SG Digital (Gibraltar) Limited"])
        self.assertEqual(by_former_name["record_count"], 1)
        self.assertEqual(by_former_name["records"][0]["metadata"]["legal_name"], "LNW Gaming Gibraltar Limited")

        brand_only = self._collect("not-listed.example", ["uk.bingo.com"])
        self.assertEqual(brand_only["status"], "no_match")
        brand_domain = self._collect("uk.bingo.com", [])
        self.assertEqual(brand_domain["status"], "no_match")

        whitelabel = self._collect("betvictor.com", [])
        self.assertEqual(whitelabel["record_count"], 1)
        self.assertEqual(whitelabel["records"][0]["metadata"]["whitelabel_names"][0], "Heart Bingo")
        self.assertFalse(whitelabel["records"][0]["metadata"]["review_reasons"])

        empty_doc = self._collect("not-listed.example", ["Wire Action Markets Limited"])
        self.assertEqual(empty_doc["record_count"], 1)
        self.assertTrue(empty_doc["records"][0]["review_required"])
        self.assertEqual(empty_doc["records"][0]["metadata"]["approved_brands_document_status"], "empty_document")

        non_remote = self._collect("not-listed.example", ["Casino (Gibraltar) Limited"])
        self.assertEqual(non_remote["record_count"], 1)
        self.assertIsNone(non_remote["records"][0]["license_number"])
        self.assertEqual(non_remote["records"][0]["metadata"]["section_key"], "b2c_non_remote")

        no_match = self._collect("not-listed.example", ["Not Listed"])
        self.assertEqual(no_match["status"], "no_match")

    def test_adapter_handles_unavailable_and_parse_failures(self):
        with mock.patch(
            "Intelligence.regulatory.gibraltar_register.fetch_gibraltar_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = GibraltarAdapter().collect("example.gi", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])
        broken = GibraltarAdapter().collect(
            "example.gi", [], html="<html>Just a moment...</html>", documents={}
        )
        self.assertEqual(broken["status"], "unavailable")
        self.assertIn("challenge_detected", broken["reason"])

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity(
            "gibraltar_gambling_division", GIBRALTAR_REGISTER_URL
        )
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["status"], "official_domain_verified")
        spoof = source_authenticity(
            "gibraltar_gambling_division", "https://spoof.example/licence-holders"
        )
        self.assertFalse(spoof["verified"])
        self.assertEqual(spoof["status"], "source_domain_mismatch")
        self.assertIn("gibraltar_gambling_division", OFFICIAL_SOURCES)
        self.assertTrue(any(
            getattr(adapter, "source_id", None) == "gibraltar_gambling_division"
            for adapter in get_adapters()
        ))
        plan = build_regulatory_plan(
            "example.gi",
            {
                "exa_research": {
                    "directions": {
                        "licenses": {
                            "content": {
                                "licenses": [{
                                    "authority": "Gambling Division Gibraltar",
                                    "jurisdiction": "Gibraltar",
                                    "license_number": "RGL 012",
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
        self.assertIn(
            "gibraltar_gambling_division", plan["selected_source_ids"]
        )
        plan_aliases = build_regulatory_plan(
            "example.gi",
            {"exa_research": {"directions": {}}, "entity_resolution": {}},
            entity_resolution={},
            company_name="Example",
        )
        self.assertNotIn(
            "gibraltar_gambling_division", plan_aliases["selected_source_ids"]
        )


if __name__ == "__main__":
    unittest.main()
