"""Tests for the PlayCity Ukraine (UA) gambling licence register flow."""
import contextlib
import copy
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import ukraine_register
from Intelligence.regulatory.ukraine_register import (
    EXCLUDED_SECTIONS,
    INCLUDED_SECTIONS,
    MANIFEST_SCHEMA,
    PLAY_CITY_URL,
    SOURCE_ID,
    SourceUnavailable,
    ValidationError,
    build_ukraine_index,
    compute_ukraine_changes,
    compute_ukraine_content_hash,
    fetch_ukraine_payload,
    main,
    parse_ukraine_register_payload,
    parse_ukraine_register_page_html,
    parse_ukraine_register_text,
    parse_ukraine_source_payload,
    refresh_ukraine_register,
    render_ukraine_register_text,
    validate_ukraine_register,
)
from Intelligence.regulatory.routing import (
    OFFICIAL_SOURCES,
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import (
    PlayCityAdapter,
    UkraineAdapter,
    UkrainePlayCityAdapter,
    UkrainePlaycityAdapter,
    get_adapters,
)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-26T12:00:00+00:00"
DRIVE_FILE_ID = "1nJZ74uzmWzxZsERaVv29QsEYURWweAAk"
REGISTER_LINK = f"https://drive.google.com/file/d/{DRIVE_FILE_ID}/view"

HEADING_LAND_CASINO = (
    "Інформація щодо наявності у суб’єкта господарювання права на "
    "провадження діяльності з організації та проведення азартних ігор "
    "у гральних закладах казино"
)
HEADING_POKER = (
    "Інформація щодо наявності у суб’єкта господарювання права на "
    "провадження діяльності з організації та проведення азартних ігор "
    "у покер у мережі Інтернет"
)
HEADING_CASINO = (
    "Інформація щодо наявності у суб’єкта господарювання права на "
    "провадження діяльності з організації та проведення азартних ігор "
    "казино у мережі Інтернет"
)
HEADING_BOOKMAKING = (
    "Інформація щодо наявності у суб’єкта господарювання права на "
    "провадження діяльності з організації та проведення букмекерської "
    "діяльності"
)
HEADING_BOOKMAKER_OUTLETS = (
    "Інформація щодо виданих ліцензій на букмекерський пункт"
)
HEADING_GAMBLING_SERVICES = (
    "Інформація щодо наявності у суб’єкта господарювання права на "
    "провадження діяльності з надання послуг у сфері організації та "
    "проведення азартних ігор"
)
HEADING_PREMISES = (
    "Інформація про видані дозволи, що підтверджують відповідність "
    "приміщення для організації та проведення азартних ігор у "
    "гральному закладі вимогам, встановленим Законом України"
)

NOISE_HEADER = (
    "№ з/п Найменування юридичної особи Ідентифікацій ний код "
    "Місцезнаходження Рішення про видачу ліцензії Дата видачі ліцензії "
    "Бренд організатора азартних ігор Вебсайт/ мобільний додаток"
)


def _fixture_text() -> str:
    return "\n".join([
        "ІНФОРМАЦІЯ ЩОДО НАЯВНОСТІ У СУБ’ЄКТІВ ГОСПОДАРЮВАННЯ ЛІЦЕНЗІЙ ТА ДОЗВОЛІВ",
        "",
        HEADING_LAND_CASINO,
        NOISE_HEADER,
        "1",
        "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «КАЗИНО ЛЕНД»",
        "12345678 01001, м. Київ, вул. Тестова, будинок 1",
        "10.01.2021 № 1 15.01.21 LAND land-casino.ua",
        "",
        HEADING_POKER,
        NOISE_HEADER,
        "1",
        "ТОВАРИСТВО З",
        "ОБМЕЖЕНОЮ",
        "ВІДПОВІДАЛЬНІСТЮ",
        "«ВБЕТ УКРАЇНА»",
        "43904440 03035, м. Київ, вул. Мокра, будинок 14-Б",
        "31.05.2021 № 315",
        "внесено зміни",
        "рішеннями від",
        "08.08.2023 № 146;",
        "01.07.2025 № 26-Р",
        "03.06.21",
        "vbet vbet.ua/ Vbet (Android, iOS)",
        "припинено дію ліцензії у зв’язку з",
        "закінченням її строку дії з 03.06.2026",
        "12.05.2026 № 184-Р 18.05.26",
        "2",
        "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ПОКЕРМАТЧ.ЮА»",
        "44123042 01001, м. Київ, вул. Михайлівська, будинок 21, квартира 23",
        "25.06.2021 № 386 05.07.21",
        "ПокерМатч, PokerMatch pokermatch.ua",
        "ліцензію анульовано",
        "рішенням від",
        "08.08.2023",
        "№ 92",
        "ліцензію",
        "анульовано",
        "09.08.2023",
        "",
        HEADING_CASINO,
        NOISE_HEADER,
        "1",
        "ТОВАРИСТВО З",
        "ОБМЕЖЕНОЮ",
        "ВІДПОВІДАЛЬНІСТЮ",
        "«СПЕЙСИКС»",
        "43635954",
        "04112, м. Київ, вул. Сікорського Ігоря авіаконструктора, будинок 8, офіс 5",
        "02.02.2021 № 34 08.02.21",
        "КОСМОЛОТ /",
        "СOSMOLOT",
        "cosmolot.ua/",
        "Cosmolot (Android, iOS)",
        "припинено дію ліцензії у зв’язку з",
        "закінченням її строку дії з 08.02.2026",
        "14.01.2026 № 11-Р 28.01.26",
        "припинено дію ліцензії",
        "рішенням Агентства",
        "ПлейСіті від 22.04.2026",
        "№ 139-Р",
        "припинено дію",
        "ліцензії",
        "22.04.2026",
        "дію рішення від 22.04.2026 № 139-Р",
        "зупинено з 24.04.2026 на підставі ухвали",
        "Київського окружного адміністративного",
        "суду від 24.04.2026 у справі №",
        "320/16898/26",
        "2",
        "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «СЛОТС Ю.ЕЙ.»",
        "43846231 03150, місто Київ, вул. Ділова, будинок 6",
        "12.04.2021 № 150",
        "внесено зміни рішенням",
        "від 29.02.2024 № 108,",
        "05.12.2024 № 583",
        "26.04.21",
        "Betking",
        "betking.com.ua/",
        "BETKING",
        "(Android, iOS)припинено дію ліцензії у зв’язку з",
        "закінченням її строку дії з 26.04.2026",
        "25.03.2026 № 82-Р,",
        "внесено зміни рішенням",
        "від 07.05.2026 № 174-Р",
        "09.04.26",
        "betking.com.ua/",
        "Betking: слоти",
        "казино і ставки",
        "(Android, iOS)",
        "31.08.2023 № 245",
        "внесено зміни рішенням",
        "від 17.12.2024 № 600",
        "15.09.23",
        "777 777.ua/ 777 (Android, iOS)припинено дію ліцензії рішенням Агентства",
        "ПлейСіті від 27.10.2026",
        "№ 456-Р",
        "припинено дію",
        "ліцензії",
        "28.10.2026",
        "",
        HEADING_BOOKMAKING,
        NOISE_HEADER,
        "1",
        "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ВБЕТ УКРАЇНА»",
        "43904440 03035, м. Київ, вул. Мокра, будинок 14-Б",
        "18.01.2022 № 15 внесено",
        "зміни рішенням від",
        "08.08.2023 № 147;",
        "01.07.2025 № 26-Р",
        "31.01.22 VBET VBET.UA/ VBET (Android, iOS)",
        "2",
        "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «КРАУНТЕК»",
        "46339925 01011, місто Київ, вул. Рибальська, будинок 2, офіс 317",
        "29.10.2026 № 460-Р 03.11.26 BETKINGS",
        "betkings.com.ua /",
        "BETKINGS",
        "казино, слоти,",
        "ставки (IOS),",
        "BETKINGS",
        "(Android)",
        "",
        HEADING_BOOKMAKER_OUTLETS,
        NOISE_HEADER,
        "1",
        "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ВИКЛЮЧЕНИЙ БУКМЕКЕР»",
        "87654321 01001, м. Київ, вул. Тестова, будинок 2",
        "10.01.2021 № 2 15.01.21 OUTLET outlet.example",
        "",
        HEADING_GAMBLING_SERVICES,
        NOISE_HEADER,
        "1",
        "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «СЕРВІС»",
        "87654322 01001, м. Київ, вул. Тестова, будинок 3",
        "10.01.2021 № 3 15.01.21 SERVICE service.example",
        "",
        HEADING_PREMISES,
        NOISE_HEADER,
        "1",
        "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ПРИМІЩЕННЯ»",
        "87654323 01001, м. Київ, вул. Тестова, будинок 4",
        "10.01.2021 № 4 15.01.21 PREMISES premises.example",
    ])


def _page_html(*, link=REGISTER_LINK, token="REGISTER_SECRET_TOKEN") -> str:
    return (
        "<!doctype html><html><head>"
        "<title>Державне агентство України ПлейСіті | "
        "Державне агентство з контролю сфери азартних ігор та лотерей</title>"
        f'<meta name="csrf-token" content="{token}">'
        "</head><body>"
        "<p>Шукайте інформацію про ліцензії у реєстрі</p>"
        f'<a href="{link}">Переглянути інформацію</a>'
        "</body></html>"
    )


def _payload(text=None, *, html=None, link=REGISTER_LINK, **document):
    doc = {
        "url": link,
        "title": "ІНФОРМАЦІЯ ЩОДО НАЯВНОСТІ У СУБ’ЄКТІВ ГОСПОДАРЮВАННЯ ЛІЦЕНЗІЙ ТА ДОЗВОЛІВ",
        "text": text if text is not None else _fixture_text(),
        "sha256": "a" * 64,
        "byte_length": 12345,
        "page_count": 106,
        "content_type": "application/pdf",
        "http_status": 200,
        "extraction_mode": "provided_text",
    }
    doc.update(document)
    return {
        "source_url": PLAY_CITY_URL,
        "retrieved_at": RETRIEVED_AT,
        "page": {
            "url": PLAY_CITY_URL,
            "html": html if html is not None else _page_html(link=link),
            "sha256": "b" * 64,
            "byte_length": 1234,
            "content_type": "text/html; charset=utf-8",
            "http_status": 200,
        },
        "register_link": {
            "href_raw": link,
            "url": link,
            "text": "Переглянути інформацію",
            "drive_file_id": DRIVE_FILE_ID if DRIVE_FILE_ID in link else None,
        },
        "document": doc,
        "requests": [
            {"kind": "register_page", "url": PLAY_CITY_URL, "status": "ok"},
            {"kind": "licence_register_document", "url": link, "status": "ok"},
        ],
    }


def _index(text=None):
    return build_ukraine_index(
        parse_ukraine_source_payload(_payload(text), now=NOW)
    )


class UkrainePageAndPdfParsingTests(unittest.TestCase):
    def test_parse_register_page_follows_drive_register_link(self):
        page = parse_ukraine_register_page_html(_page_html())
        self.assertIn("Державне агентство України ПлейСіті", page["title"])
        self.assertEqual(page["drive_file_id"], DRIVE_FILE_ID)
        self.assertEqual(page["register_link"]["url"], REGISTER_LINK)

    def test_page_errors(self):
        with self.assertRaises(ValidationError):
            parse_ukraine_register_page_html("")
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_register_page_html("Just a moment... enable JavaScript")
        self.assertIn("challenge_detected", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_register_page_html("<html><body>unrelated</body></html>")
        self.assertIn("unexpected_page", str(ctx.exception))
        page = parse_ukraine_register_page_html(
            _page_html(link="https://example.com/not-a-register")
        )
        self.assertIsNone(page["register_link"])

    def test_pdf_extractor_rejects_invalid_payload(self):
        with self.assertRaises(SourceUnavailable):
            ukraine_register._extract_pdf_text(b"")
        with self.assertRaises(SourceUnavailable) as ctx:
            ukraine_register._extract_pdf_text(b"not a pdf")
        self.assertIn("invalid_pdf_payload", str(ctx.exception))


class UkraineRegisterTextTests(unittest.TestCase):
    def test_sections_filtered_and_original_wording_preserved(self):
        parsed = parse_ukraine_register_text(_fixture_text())
        self.assertEqual(parsed["entry_count"], 6)
        self.assertEqual(
            [(s["section_key"], s["included"], s["row_count"]) for s in parsed["sections"]],
            [
                ("land_based_casino", False, 0),
                ("online_poker", True, 2),
                ("online_casino", True, 2),
                ("bookmaking", True, 2),
                ("bookmaker_outlet_licences", False, 0),
                ("gambling_services", False, 0),
                ("premises_compliance_permits", False, 0),
            ],
        )
        self.assertEqual(
            parsed["excluded_section_keys"],
            ["land_based_casino", "bookmaker_outlet_licences", "gambling_services", "premises_compliance_permits"],
        )
        self.assertEqual(parsed["warnings"], [])
        companies = {row["company_id"] for row in parsed["entries"]}
        self.assertNotIn("12345678", companies)
        self.assertNotIn("87654321", companies)
        self.assertNotIn("87654322", companies)
        self.assertNotIn("87654323", companies)

        poker = parsed["entries"][0]
        self.assertEqual(poker["section_key"], "online_poker")
        self.assertEqual(poker["row_number"], 1)
        self.assertEqual(poker["holder_name"], "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ВБЕТ УКРАЇНА»")
        self.assertEqual(poker["legal_form"], "LLC")
        self.assertEqual(poker["company_id"], "43904440")
        self.assertEqual(poker["location"], "03035, м. Київ, вул. Мокра, будинок 14-Б")
        self.assertEqual(poker["decision_number"], "315")
        self.assertEqual(poker["decision_date"], "2021-05-31")
        self.assertEqual(poker["issue_date"], "2021-06-03")
        self.assertEqual(
            [(d["kind"], d["date_raw"], d["number"]) for d in poker["decisions"]],
            [
                ("issuing_decision", "31.05.2021", "315"),
                ("amendment_decision", "08.08.2023", "146"),
                ("amendment_decision", "01.07.2025", "26-Р"),
                ("termination_or_suspension_decision", "12.05.2026", "184-Р"),
            ],
        )
        self.assertEqual(poker["brand_names"], ["vbet"])
        self.assertEqual(poker["domain_names"], ["vbet.ua"])
        self.assertIn("припинено дію ліцензії", poker["status_wording"])
        self.assertIn("закінченням її строку дії з 03.06.2026", poker["original_wording"])

    def test_court_suspension_and_multi_cycle_row(self):
        parsed = parse_ukraine_register_text(_fixture_text())
        entries = {
            (row["section_key"], row["row_number"]): row
            for row in parsed["entries"]
        }
        cosmolot = entries[("online_casino", 1)]
        self.assertEqual(cosmolot["brand_names"], ["КОСМОЛОТ", "СOSMOLOT", "Cosmolot"])
        self.assertEqual(cosmolot["domain_names"], ["cosmolot.ua"])
        self.assertIn("ухвали", cosmolot["original_wording"])
        self.assertIn("320/16898/26", cosmolot["original_wording"])
        self.assertEqual(
            [(d["kind"], d["number"]) for d in cosmolot["decisions"]],
            [
                ("issuing_decision", "34"),
                ("termination_or_suspension_decision", "11-Р"),
                ("termination_or_suspension_decision", "139-Р"),
            ],
        )

        slots = entries[("online_casino", 2)]
        self.assertEqual(slots["company_id"], "43846231")
        self.assertEqual(slots["domain_names"], ["777.ua", "betking.com.ua"])
        self.assertIn("Betking", slots["brand_names"])
        self.assertEqual(len(slots["decisions"]), 8)
        self.assertEqual(
            [d["number"] for d in slots["decisions"]],
            ["150", "108", "583", "82-Р", "174-Р", "245", "600", "456-Р"],
        )
        self.assertEqual(
            [d["date_raw"] for d in slots["issue_dates"]],
            ["26.04.21", "09.04.26", "15.09.23"],
        )
        self.assertIn("припинено дію ліцензії", slots["status_wording"])
        self.assertEqual(slots["warnings"], [])

    def test_bookmaking_and_invalid_rows_errors(self):
        parsed = parse_ukraine_register_text(_fixture_text())
        bookmaking = [
            row for row in parsed["entries"]
            if row["section_key"] == "bookmaking"
        ]
        self.assertEqual(len(bookmaking), 2)
        self.assertEqual(bookmaking[0]["company_id"], "43904440")
        self.assertEqual(bookmaking[0]["brand_names"], ["VBET"])
        self.assertEqual(bookmaking[0]["domain_names"], ["vbet.ua"])
        self.assertEqual(
            [d["kind"] for d in bookmaking[0]["decisions"]],
            [
                "issuing_decision",
                "amendment_decision",
                "amendment_decision",
            ],
        )
        self.assertEqual(bookmaking[1]["brand_names"], ["BETKINGS"])
        self.assertEqual(bookmaking[1]["domain_names"], ["betkings.com.ua"])

        with self.assertRaises(ValidationError):
            parse_ukraine_register_text("")
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_register_text("Just a moment... enable JavaScript")
        self.assertIn("challenge_detected", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_register_text("no section headings here")
        self.assertIn("no_sections", str(ctx.exception))
        broken = _fixture_text().replace("43635954", "not-an-id")
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_register_text(broken)
        self.assertIn("missing_company_id", str(ctx.exception))
        minimal = "\n".join([
            HEADING_POKER,
            "1",
            "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «БЕЗ РІШЕННЯ»",
            "12345679 01001, м. Київ, вул. Тестова, будинок 1",
            "no decision here",
        ])
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_register_text(minimal)
        self.assertIn("missing_decision", str(ctx.exception))


class UkraineSourceAndIndexTests(unittest.TestCase):
    def test_source_payload_and_index(self):
        source = parse_ukraine_source_payload(_payload(), now=NOW)
        self.assertEqual(source["source_url"], PLAY_CITY_URL)
        self.assertEqual(source["entry_count"], 6)
        self.assertEqual(source["operator_count"], 5)
        self.assertEqual(source["register_link"]["drive_file_id"], DRIVE_FILE_ID)
        self.assertTrue(source["documents"]["register_page"]["present"])
        self.assertTrue(source["documents"]["licence_register_pdf"]["present"])
        self.assertEqual(source["documents"]["licence_register_pdf"]["page_count"], 106)
        self.assertEqual(source["documents"]["licence_register_pdf"]["included_sections"], list(INCLUDED_SECTIONS))

        index = build_ukraine_index(source)
        self.assertEqual(index["schema"], "ukraine_register/1")
        self.assertEqual(index["source_id"], SOURCE_ID)
        self.assertEqual(index["source_code"], "UA")
        self.assertEqual(index["jurisdiction"], "Ukraine")
        self.assertEqual(index["filter"]["included_scope"], list(INCLUDED_SECTIONS))
        self.assertEqual(index["filter"]["excluded_scope"], list(EXCLUDED_SECTIONS))
        self.assertEqual(index["filter"]["raw_licence_entries"], 6)
        self.assertEqual(index["filter"]["included_licence_entries"], 6)
        counts = index["counts"]
        self.assertEqual(counts["operators"], 5)
        self.assertEqual(counts["licences"], 6)
        self.assertEqual(counts["online_poker_licences"], 2)
        self.assertEqual(counts["online_casino_licences"], 2)
        self.assertEqual(counts["bookmaking_licences"], 2)
        self.assertEqual(counts["operators_with_multiple_licences"], 1)
        self.assertEqual(counts["licence_domains"], 7)
        self.assertEqual(counts["unique_domains"], 6)
        self.assertEqual(counts["domains_with_multiple_licences"], 1)
        self.assertEqual(counts["total_decision_references"], 21)
        self.assertEqual(counts["licences_with_original_wording"], 6)
        self.assertEqual(counts["licences_with_review_required"], 0)
        self.assertEqual(validate_ukraine_register(index), [])
        text = render_ukraine_register_text(index)
        self.assertIn("PlayCity Ukraine", text)
        self.assertIn("ВБЕТ УКРАЇНА", text)
        self.assertIn("Original status wording:", text)
        self.assertIn("SCOPE FILTER SUMMARY", text)

    def test_payload_validation(self):
        with self.assertRaises(ValidationError):
            parse_ukraine_source_payload({})
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_source_payload(_payload(html="<html>bad</html>"))
        self.assertIn("unexpected_page", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_source_payload({
                "page": {
                    "url": "https://spoof.example/",
                    "html": _page_html(),
                },
                "document": {"text": _fixture_text()},
            })
        self.assertIn("unexpected_page_host", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_source_payload({
                "source_url": PLAY_CITY_URL,
                "page": {
                    "url": PLAY_CITY_URL,
                    "html": _page_html(link="https://example.com/file.pdf"),
                },
                "document": {"text": _fixture_text()},
            })
        self.assertIn("missing_register_link", str(ctx.exception))
        page_with_drive = _page_html(link="https://drive.google.com/file/d/SPOOF/view")
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_source_payload({
                "page": {"url": PLAY_CITY_URL, "html": page_with_drive},
                "document": {
                    "url": "https://spoof.example/file.pdf",
                    "text": _fixture_text(),
                },
            })
        self.assertIn("unexpected_document_host", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_ukraine_source_payload({
                "page": {"url": PLAY_CITY_URL, "html": _page_html()},
                "document": {
                    "url": REGISTER_LINK,
                    "pdf_bytes": b"not a pdf",
                },
            })
        self.assertIn("invalid_pdf_payload", str(ctx.exception))
        with self.assertRaises(ValidationError):
            parse_ukraine_register_payload({
                "page": {"url": PLAY_CITY_URL, "html": _page_html()},
                "document": {"url": REGISTER_LINK, "text": ""},
            })

    def test_hash_ignores_metadata_and_detects_wording_or_decision_changes(self):
        source1 = parse_ukraine_source_payload(_payload(), now=NOW)
        payload2 = _payload()
        payload2["retrieved_at"] = "2026-12-27T12:00:00+00:00"
        payload2["page"]["sha256"] = "c" * 64
        payload2["document"]["sha256"] = "d" * 64
        source2 = parse_ukraine_source_payload(payload2, now=NOW)
        hash1, components1 = compute_ukraine_content_hash(source1)
        hash2, _ = compute_ukraine_content_hash(source2)
        self.assertEqual(hash1, hash2)
        self.assertIn("scope", components1)
        self.assertIn("entries", components1)

        changed_text = _fixture_text().replace(
            "припинено дію ліцензії у зв’язку з\nзакінченням її строку дії з 03.06.2026",
            "припинено дію ліцензії у зв’язку з\nзакінченням її строку дії з 03.06.2027",
        )
        changed_source = parse_ukraine_source_payload(_payload(changed_text), now=NOW)
        self.assertNotEqual(hash1, compute_ukraine_content_hash(changed_source)[0])
        changed_decision = parse_ukraine_source_payload(
            _payload(_fixture_text().replace("12.05.2026 № 184-Р", "12.05.2026 № 199-Р")),
            now=NOW,
        )
        self.assertNotEqual(
            hash1, compute_ukraine_content_hash(changed_decision)[0]
        )
        added_text = _fixture_text().replace(
            "vbet vbet.ua/ Vbet (Android, iOS)",
            "vbet vbet.ua/ extra.ua Vbet (Android, iOS)",
        )
        added_source = parse_ukraine_source_payload(_payload(added_text), now=NOW)
        self.assertNotEqual(hash1, compute_ukraine_content_hash(added_source)[0])


class UkraineValidationTests(unittest.TestCase):
    def test_validation_rejects_corrupt_index(self):
        index = _index()
        broken = copy.deepcopy(index)
        broken["counts"]["licences"] = 99
        with self.assertRaises(ValidationError) as ctx:
            validate_ukraine_register(broken)
        self.assertIn("count_mismatch", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["section_key"] = "slot_machine_halls"
        with self.assertRaises(ValidationError) as ctx:
            validate_ukraine_register(broken)
        self.assertIn("unexpected_section", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["decisions"] = []
        broken["licences"][0]["decision_count"] = 0
        with self.assertRaises(ValidationError) as ctx:
            validate_ukraine_register(broken)
        self.assertIn("missing_issuing_decision", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["issue_date"] = "03.06.21"
        with self.assertRaises(ValidationError) as ctx:
            validate_ukraine_register(broken)
        self.assertIn("invalid_date", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["websites"][0]["domain"] = "other.ua"
        with self.assertRaises(ValidationError) as ctx:
            validate_ukraine_register(broken)
        self.assertIn("domain_mismatch", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["operator_id"] = "missing"
        with self.assertRaises(ValidationError) as ctx:
            validate_ukraine_register(broken)
        self.assertIn("missing_operator_reference", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["tables"]["licence_register_pdf"]["present"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_ukraine_register(broken)
        self.assertIn("missing_required_page", str(ctx.exception))

    def test_drop_ratio_and_decrease_warning(self):
        full = _index()
        # Build a minimal valid subset with one poker row only.
        smaller = _index(
            "\n".join([
                HEADING_POKER,
                "1",
                "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ВБЕТ УКРАЇНА»",
                "43904440 03035, м. Київ, вул. Мокра, будинок 14-Б",
                "31.05.2021 № 315",
                "03.06.21",
                "vbet vbet.ua/ Vbet (Android, iOS)",
            ])
        )
        with self.assertRaises(ValidationError) as ctx:
            validate_ukraine_register(smaller, full, max_drop_ratio=0.2)
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(validate_ukraine_register(full, full), [])
        # A smaller complete fixture with only the poker section stays within
        # an 80% threshold and emits decrease warnings.
        reduced = _index(
            "\n".join([
                HEADING_POKER,
                "1",
                "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ВБЕТ УКРАЇНА»",
                "43904440 03035, м. Київ, вул. Мокра, будинок 14-Б",
                "31.05.2021 № 315",
                "03.06.21",
                "vbet vbet.ua/ Vbet (Android, iOS)",
                "2",
                "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ПОКЕРМАТЧ.ЮА»",
                "44123042 01001, м. Київ, вул. Михайлівська, будинок 21",
                "25.06.2021 № 386 05.07.21",
                "ПокерМатч, PokerMatch pokermatch.ua",
            ])
        )
        warnings = validate_ukraine_register(reduced, full, max_drop_ratio=0.8)
        self.assertTrue(any(item.startswith("count_decreased:") for item in warnings))


class UkraineChangesTests(unittest.TestCase):
    def test_changes_report_detail_added_removed(self):
        previous = _index()
        changed_text = _fixture_text().replace(
            "припинено дію ліцензії у зв’язку з\nзакінченням її строку дії з 03.06.2026",
            "припинено дію ліцензії у зв’язку з\nзакінченням її строку дії з 03.06.2027",
        ).replace(
            "будинок 2, офіс 317",
            "будинок 3, офіс 317",
        )
        current = _index(changed_text)
        changes = compute_ukraine_changes(previous, current)
        self.assertTrue(changes["has_previous"])
        self.assertGreaterEqual(changes["licence_detail_change_count"], 2)
        added_text = _fixture_text() + "\n" + HEADING_POKER + "\n3\n" + "\n".join([
            "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «НОВИЙ ОПЕРАТОР»",
            "55555555 01001, м. Київ, вул. Нова, будинок 1",
            "01.01.2027 № 99-Р 05.01.27 NEW new.ua",
        ])
        current2 = _index(added_text)
        changes2 = compute_ukraine_changes(previous, current2)
        self.assertEqual(changes2["licences_added"], 1)
        self.assertEqual(changes2["operators_added"], 1)
        self.assertEqual(changes2["domains_added"], ["new.ua"])
        removed_text = _fixture_text().replace(
            "\n2\nТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «КРАУНТЕК»\n"
            "46339925 01011, місто Київ, вул. Рибальська, будинок 2, офіс 317\n"
            "29.10.2026 № 460-Р 03.11.26 BETKINGS\n"
            "betkings.com.ua /\n"
            "BETKINGS\n"
            "казино, слоти,\n"
            "ставки (IOS),\n"
            "BETKINGS\n"
            "(Android)\n",
            "",
        )
        current3 = _index(removed_text)
        changes3 = compute_ukraine_changes(previous, current3)
        self.assertEqual(changes3["licences_removed"], 1)
        self.assertEqual(changes3["operators_removed"], 1)


class UkraineFetchTests(unittest.TestCase):
    def test_fetch_follows_link_sanitizes_page_and_falls_back_download_url(self):
        calls = []
        pdf_bytes = b"%PDF-1.4 fake pdf bytes"
        candidate_1 = (
            "https://drive.usercontent.google.com/uc?id="
            f"{DRIVE_FILE_ID}&export=download"
        )
        candidate_2 = (
            "https://drive.google.com/uc?export=download&confirm=t&id="
            f"{DRIVE_FILE_ID}"
        )

        def fake_get(url, *, timeout):
            calls.append(url)
            if url == PLAY_CITY_URL:
                return _page_html(token="SECRET_TOKEN").encode("utf-8"), {
                    "content-type": "text/html; charset=utf-8"
                }, 200
            if url == candidate_1:
                return b"<html>google drive confirmation</html>", {
                    "content-type": "text/html"
                }, 200
            if url == candidate_2:
                return pdf_bytes, {"content-type": "application/pdf"}, 200
            raise AssertionError(url)

        with mock.patch.object(ukraine_register, "_http_get_once", fake_get), \
                mock.patch.object(
                    ukraine_register,
                    "_extract_pdf_text",
                    return_value=(_fixture_text(), 106, "Register title"),
                ) as extract_mock, \
                mock.patch.object(ukraine_register.time, "sleep"):
            payload = fetch_ukraine_payload(
                timeout=5, request_delay=0.5, max_retries=0
            )
        self.assertEqual(calls, [PLAY_CITY_URL, candidate_1, candidate_2])
        self.assertNotIn("SECRET_TOKEN", payload["page"]["html"])
        self.assertIn("[redacted]", payload["page"]["html"])
        self.assertNotIn("SECRET_TOKEN", json.dumps(payload))
        self.assertEqual(payload["register_link"]["drive_file_id"], DRIVE_FILE_ID)
        self.assertEqual(payload["document"]["url"], REGISTER_LINK)
        self.assertEqual(payload["document"]["download_url"], candidate_2)
        self.assertEqual(payload["document"]["page_count"], 106)
        self.assertEqual(payload["document"]["title"], "Register title")
        self.assertEqual(payload["document"]["sha256"], ukraine_register._sha256_bytes(pdf_bytes))
        self.assertEqual(len(payload["requests"]), 2)
        self.assertEqual(payload["document"]["text"], _fixture_text())
        extract_mock.assert_called_once_with(pdf_bytes, layout=False)

    def test_fetch_retries_and_rejects_bad_responses(self):
        page_bytes = _page_html().encode("utf-8")
        pdf_bytes = b"%PDF-1.4 fake pdf bytes"
        candidate_1 = (
            "https://drive.usercontent.google.com/uc?id="
            f"{DRIVE_FILE_ID}&export=download"
        )
        candidate_2 = (
            "https://drive.google.com/uc?export=download&confirm=t&id="
            f"{DRIVE_FILE_ID}"
        )
        state = {"page_calls": 0, "pdf_calls": 0}

        def retry_get(url, *, timeout):
            if url == PLAY_CITY_URL:
                state["page_calls"] += 1
                if state["page_calls"] == 1:
                    return b"busy", {"retry-after": "0"}, 503
                return page_bytes, {"content-type": "text/html"}, 200
            state["pdf_calls"] += 1
            if state["pdf_calls"] == 1:
                return b"busy", {"retry-after": "0"}, 429
            return pdf_bytes, {"content-type": "application/pdf"}, 200

        with mock.patch.object(ukraine_register, "_http_get_once", retry_get), \
                mock.patch.object(
                    ukraine_register,
                    "_extract_pdf_text",
                    return_value=(_fixture_text(), 106, None),
                ), \
                mock.patch.object(ukraine_register.time, "sleep") as sleep_mock:
            payload = fetch_ukraine_payload(
                timeout=5, request_delay=0.0, max_retries=1
            )
        self.assertEqual(payload["document"]["text"], _fixture_text())
        self.assertGreaterEqual(sleep_mock.call_count, 2)

        with mock.patch.object(
            ukraine_register, "_http_get_once",
            lambda url, timeout: (b"<html>challenge</html>", {"content-type": "text/html"}, 200),
        ):
            with self.assertRaises(SourceUnavailable):
                fetch_ukraine_payload(request_delay=0.0, max_retries=0)

        with mock.patch.object(
            ukraine_register, "_http_get_once",
            lambda url, timeout: (b"Just a moment... enable JavaScript", {"content-type": "text/html"}, 200),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_ukraine_payload(request_delay=0.0, max_retries=0)
        self.assertIn("invalid_page", str(ctx.exception))

        def no_link_get(url, *, timeout):
            return b"<html><title>PlayCity</title><body>no links</body></html>", {
                "content-type": "text/html"
            }, 200

        with mock.patch.object(ukraine_register, "_http_get_once", no_link_get):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_ukraine_payload(request_delay=0.0, max_retries=0)
        self.assertIn("missing_register_link", str(ctx.exception))

        def html_only_get(url, *, timeout):
            if url == PLAY_CITY_URL:
                return page_bytes, {"content-type": "text/html"}, 200
            return b"<html>not pdf</html>", {"content-type": "text/html"}, 200

        with mock.patch.object(ukraine_register, "_http_get_once", html_only_get), \
                mock.patch.object(ukraine_register.time, "sleep"):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_ukraine_payload(request_delay=0.0, max_retries=0)
        self.assertIn("unexpected_html_response", str(ctx.exception))

        def pdf_get(url, *, timeout):
            if url == PLAY_CITY_URL:
                return page_bytes, {"content-type": "text/html"}, 200
            return pdf_bytes, {"content-type": "application/pdf"}, 200

        with mock.patch.object(ukraine_register, "_http_get_once", pdf_get), \
                mock.patch.object(
                    ukraine_register,
                    "_extract_pdf_text",
                    side_effect=SourceUnavailable("pdf_parser_unavailable"),
                ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_ukraine_payload(request_delay=0.0, max_retries=0)
        self.assertIn("pdf_extraction_failed", str(ctx.exception))


class UkrainePublishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "ukraine"

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        result = refresh_ukraine_register(
            output_root=self.root,
            payload=_payload(),
            keep_raw=True,
            now=NOW,
        )
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["counts"]["operators"], 5)
        self.assertEqual(result["counts"]["licences"], 6)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], MANIFEST_SCHEMA)
        self.assertEqual(latest["source_id"], SOURCE_ID)
        self.assertEqual(latest["snapshot_id"], result["snapshot_id"])
        self.assertEqual(latest["observation_count"], 1)
        snapshot_dir = self.root / result["snapshot_ref"]
        self.assertTrue((snapshot_dir / "ukraine_register.json").is_file())
        self.assertTrue((snapshot_dir / "ukraine_register.txt").is_file())
        self.assertTrue((snapshot_dir / "manifest.json").is_file())
        raw_dir = snapshot_dir / "raw"
        self.assertTrue((raw_dir / "register_page.html").is_file())
        self.assertTrue((raw_dir / "extracted_text" / "licence_register.txt").is_file())
        self.assertTrue((raw_dir / "documents.json").is_file())
        self.assertTrue((raw_dir / "requests.json").is_file())
        html = (raw_dir / "register_page.html").read_text(encoding="utf-8")
        self.assertNotIn("REGISTER_SECRET_TOKEN", html)
        self.assertIn("[redacted]", html)
        index = json.loads(
            (snapshot_dir / "ukraine_register.json").read_text(encoding="utf-8")
        )
        self.assertEqual(index["counts"]["licences"], 6)
        text = (snapshot_dir / "ukraine_register.txt").read_text(encoding="utf-8")
        self.assertIn("ВБЕТ УКРАЇНА", text)
        lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0])["status"], "published")

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_ukraine_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        self.assertEqual(first["status"], "published")
        payload2 = _payload()
        payload2["retrieved_at"] = "2026-12-27T12:00:00+00:00"
        payload2["page"]["sha256"] = "c" * 64
        payload2["document"]["sha256"] = "d" * 64
        payload2["document"]["title"] = "Register title updated"
        second = refresh_ukraine_register(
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
        first = refresh_ukraine_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        changed_text = _fixture_text().replace(
            "припинено дію ліцензії у зв’язку з\nзакінченням її строку дії з 03.06.2026",
            "припинено дію ліцензії у зв’язку з\nзакінченням її строку дії з 03.06.2027",
        )
        second = refresh_ukraine_register(
            output_root=self.root,
            payload=_payload(changed_text),
            now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertTrue(second["changes"]["has_previous"])
        self.assertGreater(second["changes"]["licence_detail_change_count"], 0)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_ukraine_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        with self.assertRaises(SourceUnavailable):
            refresh_ukraine_register(
                output_root=self.root,
                fetcher=lambda: (_ for _ in ()).throw(SourceUnavailable("fetch_failed")),
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        with self.assertRaises(ValidationError):
            refresh_ukraine_register(
                output_root=self.root,
                payload={"page": {"url": PLAY_CITY_URL, "html": "bad"}},
                now=datetime(2026, 12, 27, 12, 1, tzinfo=timezone.utc),
            )
        minimal = "\n".join([
            HEADING_POKER,
            "1",
            "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ВБЕТ УКРАЇНА»",
            "43904440 03035, м. Київ, вул. Мокра, будинок 14-Б",
            "31.05.2021 № 315",
            "03.06.21",
            "vbet vbet.ua/ Vbet (Android, iOS)",
        ])
        with self.assertRaises(ValidationError) as ctx:
            refresh_ukraine_register(
                output_root=self.root,
                payload=_payload(minimal),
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
        self.assertEqual(output["counts"]["operators"], 5)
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


class UkraineAdapterTests(unittest.TestCase):
    def _collect(self, company_names, domain="example.ua", text=None):
        return UkraineAdapter().collect(
            domain,
            company_names,
            text=text if text is not None else _fixture_text(),
        )

    def test_adapter_matches_by_company_id_name_and_domain(self):
        self.assertIs(UkraineAdapter, UkrainePlaycityAdapter)
        self.assertIs(UkraineAdapter, UkrainePlayCityAdapter)
        self.assertIs(UkraineAdapter, PlayCityAdapter)
        by_id = self._collect(["43904440"])
        self.assertEqual(by_id["status"], "completed")
        self.assertEqual(by_id["record_count"], 2)
        self.assertEqual(
            sorted(record["metadata"]["section_key"] for record in by_id["records"]),
            ["bookmaking", "online_poker"],
        )
        for record in by_id["records"]:
            self.assertEqual(record["metadata"]["company_id"], "43904440")
            self.assertEqual(record["metadata"]["matched_by"], "company_id")
            self.assertEqual(record["holder_name"], "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ «ВБЕТ УКРАЇНА»")
            self.assertEqual(record["entity_match_basis"], "company_id")
            self.assertEqual(record["source_url"], PLAY_CITY_URL)
            self.assertEqual(record["domains"], ["vbet.ua"])
            self.assertTrue(record["metadata"]["decisions"])
        poker_record = next(
            record for record in by_id["records"]
            if record["metadata"]["section_key"] == "online_poker"
        )
        self.assertIn(
            "припинено дію ліцензії",
            poker_record["metadata"]["status_wording"],
        )

        by_domain = self._collect([], domain="cosmolot.ua")
        self.assertEqual(by_domain["record_count"], 1)
        self.assertEqual(by_domain["records"][0]["metadata"]["matched_by"], "domain")
        self.assertEqual(by_domain["records"][0]["metadata"]["company_id"], "43635954")
        self.assertEqual(by_domain["records"][0]["entity_match_basis"], "domain")
        self.assertIn("ухвали", by_domain["records"][0]["metadata"]["original_wording"])

        by_name = self._collect(["ПОКЕРМАТЧ.ЮА"])
        self.assertEqual(by_name["record_count"], 1)
        self.assertEqual(by_name["records"][0]["metadata"]["matched_by"], "company_name")
        self.assertEqual(by_name["records"][0]["issue_date"], "2021-07-05")

        no_match = self._collect(["НЕІСНУЮЧА КОМПАНІЯ"], domain="unknown.ua")
        self.assertEqual(no_match["status"], "no_match")
        self.assertEqual(no_match["record_count"], 0)

    def test_adapter_handles_unavailable_and_parse_failures(self):
        with mock.patch(
            "Intelligence.regulatory.ukraine_register.fetch_ukraine_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = UkraineAdapter().collect("example.ua", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])
        broken = UkraineAdapter().collect(
            "example.ua", [], text="empty text without sections"
        )
        self.assertEqual(broken["status"], "unavailable")

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity("ukraine_playcity", PLAY_CITY_URL)
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["status"], "official_domain_verified")
        spoof = source_authenticity(
            "ukraine_playcity", "https://spoof.example/"
        )
        self.assertFalse(spoof["verified"])
        self.assertEqual(spoof["status"], "source_domain_mismatch")
        self.assertIn("ukraine_playcity", OFFICIAL_SOURCES)
        self.assertTrue(any(
            getattr(adapter, "source_id", None) == "ukraine_playcity"
            for adapter in get_adapters()
        ))
        plan = build_regulatory_plan(
            "example.ua",
            {
                "exa_research": {
                    "directions": {
                        "licenses": {
                            "content": {
                                "licenses": [{
                                    "authority": "PlayCity",
                                    "jurisdiction": "Ukraine",
                                    "license_number": "315",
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
        self.assertIn("ukraine_playcity", plan["selected_source_ids"])
        plan_alias = build_regulatory_plan(
            "example.ua",
            {"exa_research": {"directions": {}}, "entity_resolution": {}},
            entity_resolution={},
            company_name="Example",
        )
        self.assertNotIn("ukraine_playcity", plan_alias["selected_source_ids"])


if __name__ == "__main__":
    unittest.main()
