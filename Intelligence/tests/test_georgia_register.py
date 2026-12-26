"""Tests for the Revenue Service of Georgia (GE) permit register flow."""
import contextlib
import copy
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import georgia_register
from Intelligence.regulatory.georgia_register import (
    API_FIELDS,
    EXCLUDED_PERMIT_CLASS_KEYS,
    GEORGIA_API_ENDPOINT,
    GEORGIA_REGISTER_URL,
    INCLUDED_PERMIT_CLASS_KEYS,
    MANIFEST_SCHEMA,
    SOURCE_ID,
    SourceUnavailable,
    ValidationError,
    build_georgia_index,
    compute_georgia_changes,
    compute_georgia_content_hash,
    fetch_georgia_payload,
    main,
    parse_georgia_register_page_html,
    parse_georgia_register_payload,
    parse_georgia_source_payload,
    refresh_georgia_register,
    render_georgia_register_text,
    validate_georgia_register,
)
from Intelligence.regulatory.routing import (
    OFFICIAL_SOURCES,
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import (
    GEAdapter,
    GeorgiaAdapter,
    GeorgiaRSAdapter,
    GeorgiaRevenueServiceAdapter,
    get_adapters,
)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-26T12:00:00+00:00"

PROMO_CLASS = "წამახალისებელი გათამაშების მოწყობა"
SUPPLY_CLASS = "აზარტული ან/და მომგებიანი თამაშების მიწოდების ნებართვის მიღების შესახებ"
CASINO_CLASS = "სამორინეს მოწყობა"
BETTING_CLASS = "ტოტალიზატორის მოწყობა"
SLOT_HALL_CLASS = "სათამაშო აპარატების სალონის მოწყობა"
LOTTO_CLASS = "ლოტოს მოწყობა"
BINGO_CLASS = "ბინგოს მოწობა"
CLUB_CLASS = "აზარტული კლუბი"
ONLINE_CASINO_CLASS = "სისტემურ-ელექტრონული ფორმით სამორინის თამაშობების ორგანიზება"
ONLINE_SLOT_CLASS = "სისტემურ-ელექტრონული ფორმით სათამაშო აპარატების თამაშობების ორგანიზება"
ONLINE_TOTALIZATOR_CLASS = "სისტემურ-ელექტრონული ფორმით ტოტალიზატორის თამაშობების ორგანიზება"


def _row(
    company_id,
    name,
    permit_class,
    permit_number,
    start="21-12-2026",
    end="20-12-2031",
    address="ქ. თბილისი, სატესტო ქ. N1",
):
    return {
        "SAIDENT_NO": company_id,
        "GAMB_NAME": name,
        "PERMISSION_NAME": permit_class,
        "PERMISSION_NUMBER": permit_number,
        "PERM_START_DATE": start,
        "PERM_END_DATE": end,
        "ADDRESS": address,
    }


def _rows():
    return [
        _row("405844822", "შპს ალტურია", SUPPLY_CLASS, "19-02/80", "22-12-2026", "21-12-2031", "ქ. თბილისი, ჭავჭავაძის გამზ. N60ბ"),
        _row("405844822", "შპს ალტურია", ONLINE_CASINO_CLASS, "19-10/009", "01-05-2026", "30-04-2031", "ქ. თბილისი, ჭავჭავაძის გამზ. N60ბ"),
        _row("405844822", "შპს ალტურია", PROMO_CLASS, "19-03/100", "01-01-2026", "31-12-2026", "ქ. თბილისი"),
        _row("445483076", "შპს პრინცესს ბათუმი", CASINO_CLASS, "19-04/112", "21-12-2026", "20-12-2031", "ქ. ბათუმი, მემედ აბაშიძის ქ. N33"),
        _row("445483076", "შპს პრინცესს ბათუმი", SLOT_HALL_CLASS, "19-06/383", "21-12-2026", "20-12-2031", "ქ. ბათუმი, მემედ აბაშიძის ქ. N33"),
        _row("427720255", "შპს კლუბი ამბასადორი", ONLINE_SLOT_CLASS, "19-11/013", "13-05-2026", "12-05-2031", "გურჯაანის რაიონი, სოფელი კაჭრეთი"),
        _row("01017009715", "ჯულიეტა ამოევა", SLOT_HALL_CLASS, "19-06/382", "11-11-2026", "10-11-2031", "ქ. მარნეული, რუსთაველის ქ. N78"),
        _row("404983238", "შპს ბეთლაივი", ONLINE_TOTALIZATOR_CLASS, "19-12/008", "24-12-2025", "23-12-2030", "ქ. თბილისი, რუსთაველის გამზ. N1"),
        _row("406569440", "შპს რ.მ.გუფი", LOTTO_CLASS, "19-07/22", "09-10-2026", "08-10-2031", "ქ. თბილისი, აბასთუმნის ქ. N1"),
        _row("448430635", "შპს მაქს 07", BINGO_CLASS, "19-08/35", "24-04-2026", "23-04-2031", "ქ. ბათუმი, ზუბალაშვილის N1"),
        _row("406119338", "შპს ლიდერ-ბონუსი", CLUB_CLASS, "19-09/18", "29-10-2026", "27-04-2031", "ქ. თბილისი, კალანდაძის 15ა"),
        _row("402188707", "შპს ლელო 2021", BETTING_CLASS, "19-05/403", "02-11-2026", "01-11-2031", "ქ. მარნეული, აღმაშენებლის ქ. N46"),
        _row("445514998", "შპს როიალ ბათუმი", PROMO_CLASS, "19-03/680", "24-12-2026", "23-12-2027", "ქ. ბათუმი, ფარნავაზ მეფის ქ. N53"),
        _row("999999999", "შპს უცხო", "სხვა ნებართვა", "99-99/1", "01-01-2026", "31-12-2030", "ქ. თბილისი"),
    ]


def _api_response(rows=None):
    rows = list(rows if rows is not None else _rows())
    return {
        "Data": {
            "Fields": list(API_FIELDS),
            "Rows": [[row.get(field, "") for field in API_FIELDS] for row in rows],
        },
        "Summary": {"_Count": len(rows)},
    }


def _page_html(token="TESTTOKEN123"):
    return (
        "<!doctype html><html><head>"
        "<title>www.rs.ge - სათამაშო ბიზნესის ნებართვების რეესტრი</title>"
        "</head><body>"
        f'<form><input name="__RequestVerificationToken" type="hidden" value="{token}" /></form>'
        "<p class='registryInfoBox'>\"ლიცენზიების და ნებართვების შესახებ\" საქართველოს კანონით გათვალისწინებული უწყებრივი სანებართვო რეესტრი</p>"
        "<div id='jsGridGamblingBusiness'></div>"
        "<script src='/Modules/RsGe.Module/scripts/GamblingBusiness.js?v3'></script>"
        "</body></html>"
    )


def _payload(rows=None, *, api_response=None, html=None):
    rows = list(rows if rows is not None else _rows())
    response = api_response if api_response is not None else _api_response(rows)
    return {
        "source_url": GEORGIA_REGISTER_URL,
        "retrieved_at": RETRIEVED_AT,
        "page": {
            "url": GEORGIA_REGISTER_URL,
            "html": html if html is not None else _page_html(),
            "sha256": "a" * 64,
            "byte_length": 1234,
            "content_type": "text/html",
            "http_status": 200,
        },
        "api_response": response,
    }


def _index(rows=None):
    return build_georgia_index(
        parse_georgia_source_payload(_payload(rows), now=NOW)
    )


class GeorgiaPageParsingTests(unittest.TestCase):
    def test_parse_register_page(self):
        page = parse_georgia_register_page_html(_page_html())
        self.assertIn("სათამაშო ბიზნესის ნებართვების რეესტრი", page["title"])
        self.assertIn("უწყებრივი სანებართვო რეესტრი", page["intro_text"])
        self.assertTrue(page["has_api_grid"])
        self.assertTrue(page["antiforgery_token_present"])
        self.assertEqual(page["warnings"], [])

    def test_page_errors(self):
        with self.assertRaises(ValidationError):
            parse_georgia_register_page_html("")
        with self.assertRaises(ValidationError) as ctx:
            parse_georgia_register_page_html("Just a moment... enable JavaScript")
        self.assertIn("challenge_detected", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_georgia_register_page_html("<html><body>no grid</body></html>")
        self.assertIn("unexpected_page", str(ctx.exception))


class GeorgiaClassificationTests(unittest.TestCase):
    def test_all_permit_classes_map_and_filters(self):
        for raw_name, meta in georgia_register._PERMIT_CLASS_META.items():
            result = georgia_register._classify_permit_class(
                raw_name, meta["prefix"] + "/1"
            )
            self.assertEqual(result["permit_class_key"], meta["key"])
            if meta["key"] == "promotional_draws":
                self.assertFalse(result["included"])
                self.assertEqual(result["exclusion_reason"], "promotional_draws")
            else:
                self.assertTrue(result["included"])
                self.assertIn(result["permit_class_key"], INCLUDED_PERMIT_CLASS_KEYS)
        unknown = georgia_register._classify_permit_class("სხვა ნებართვა", "99-99/1")
        self.assertFalse(unknown["included"])
        self.assertFalse(unknown["permit_class_known"])
        self.assertEqual(unknown["exclusion_reason"], "unrelated_permit_class")
        by_prefix = georgia_register._classify_permit_class(
            "variant name", "19-04/999"
        )
        self.assertEqual(by_prefix["permit_class_key"], "casino")
        self.assertTrue(by_prefix["mapped_by_prefix"])

    def test_holder_name_legal_forms(self):
        llc = georgia_register._parse_holder_name("  შპს  ალტურია ")
        self.assertEqual(llc["legal_form_raw"], "შპს")
        self.assertEqual(llc["legal_form"], "LLC")
        self.assertEqual(llc["name_without_legal_form"], "ალტურია")
        self.assertEqual(llc["operator_name"], "შპს ალტურია")
        individual = georgia_register._parse_holder_name("ჯულიეტა ამოევა")
        self.assertIsNone(individual["legal_form"])
        self.assertEqual(individual["name_without_legal_form"], "ჯულიეტა ამოევა")
        jsc = georgia_register._parse_holder_name("სს საქართველოს ბანკი")
        self.assertEqual(jsc["legal_form"], "JSC")
        self.assertEqual(jsc["name_without_legal_form"], "საქართველოს ბანკი")


class GeorgiaSourceAndIndexTests(unittest.TestCase):
    def test_source_payload_and_index_shape(self):
        source = parse_georgia_source_payload(_payload(), now=NOW)
        self.assertEqual(source["entry_count"], 14)
        self.assertEqual(source["included_entry_count"], 11)
        self.assertEqual(source["excluded_entry_count"], 3)
        self.assertEqual(source["api_summary_count"], 14)
        self.assertEqual(len(source["documents"]["permit_api"]["fields"]), len(API_FIELDS))
        index = build_georgia_index(source)
        self.assertEqual(index["schema"], "georgia_register/1")
        self.assertEqual(index["source_id"], SOURCE_ID)
        self.assertEqual(index["source_code"], "GE")
        self.assertEqual(index["jurisdiction"], "Georgia")
        self.assertEqual(index["filter"]["included_scope"], list(INCLUDED_PERMIT_CLASS_KEYS))
        self.assertEqual(index["filter"]["excluded_scope"], list(EXCLUDED_PERMIT_CLASS_KEYS))
        self.assertEqual(index["filter"]["raw_permit_entries"], 14)
        self.assertEqual(index["filter"]["included_permit_entries"], 11)
        self.assertEqual(index["filter"]["excluded_permit_entries"], 3)
        self.assertEqual(
            index["filter"]["excluded_permit_reason_counts"],
            {"promotional_draws": 2, "unrelated_permit_class": 1},
        )
        counts = index["counts"]
        self.assertEqual(counts["operators"], 9)
        self.assertEqual(counts["licences"], 11)
        self.assertEqual(counts["permit_class_types"], 10)
        self.assertEqual(counts["operators_with_multiple_permits"], 2)
        self.assertEqual(counts["operators_with_single_permit"], 7)
        self.assertEqual(counts["legal_entity_operators"], 8)
        self.assertEqual(counts["individual_operators"], 1)
        self.assertEqual(counts["online_permits"], 3)
        self.assertEqual(counts["land_based_permits"], 5)
        self.assertEqual(counts["b2b_supply_permits"], 1)
        self.assertEqual(counts["licence_domains"], 0)
        self.assertEqual(counts["unique_domains"], 0)
        self.assertEqual(index["domains"], [])
        self.assertEqual(index["licence_domains"], [])
        self.assertEqual(
            counts["permit_class_counts"],
            {
                "betting_shop": 1,
                "bingo": 1,
                "casino": 1,
                "gambling_club": 1,
                "gambling_games_supply": 1,
                "lotto": 1,
                "online_casino": 1,
                "online_slot_machines": 1,
                "online_totalizator": 1,
                "slot_machine_hall": 2,
            },
        )
        self.assertEqual(validate_georgia_register(index), [])
        text = render_georgia_register_text(index)
        self.assertIn("Revenue Service of Georgia", text)
        self.assertIn("შპს ალტურია", text)
        self.assertIn("Websites/domains: none published", text)
        self.assertIn("Excluded permit classes", text)

    def test_operators_permits_terms_ids_and_no_domains(self):
        index = _index()
        by_company = {
            item["company_id"]: item for item in index["operators"]
        }
        alturia = by_company["405844822"]
        self.assertEqual(alturia["operator_name"], "შპს ალტურია")
        self.assertEqual(alturia["company_id_type"], "legal_entity")
        self.assertEqual(alturia["legal_form_raw"], "შპს")
        self.assertEqual(alturia["legal_form"], "LLC")
        self.assertEqual(alturia["name_without_legal_form"], "ალტურია")
        self.assertEqual(alturia["permit_count"], 2)
        self.assertEqual(
            alturia["permit_numbers"], ["19-02/80", "19-10/009"]
        )
        self.assertEqual(
            alturia["permit_class_keys"],
            ["gambling_games_supply", "online_casino"],
        )
        supply = next(
            item for item in alturia["permits"]
            if item["permit_class_key"] == "gambling_games_supply"
        )
        self.assertEqual(supply["permit_number_prefix"], "19-02")
        self.assertEqual(supply["permit_number_sequence"], "80")
        self.assertEqual(supply["term_start_date"], "2026-12-22")
        self.assertEqual(supply["term_start_date_raw"], "22-12-2026")
        self.assertEqual(supply["term_end_date"], "2031-12-21")
        self.assertEqual(supply["term_end_date_raw"], "21-12-2031")
        self.assertEqual(supply["term_years"], 5.0)
        self.assertEqual(supply["permit_class_scope"], "b2b_supply")
        self.assertEqual(supply["permit_class_english"], "Supply of gambling and/or winning games")
        self.assertEqual(supply["issue_date"], "2026-12-22")
        self.assertEqual(supply["expiry_date"], "2031-12-21")
        self.assertEqual(supply["status"], "listed")
        self.assertEqual(supply["address"], "ქ. თბილისი, ჭავჭავაძის გამზ. N60ბ")
        online = next(
            item for item in alturia["permits"]
            if item["permit_class_key"] == "online_casino"
        )
        self.assertEqual(online["permit_number_sequence"], "009")
        self.assertEqual(online["permit_class_scope"], "online")

        princess = by_company["445483076"]
        self.assertEqual(princess["permit_count"], 2)
        self.assertEqual(
            princess["permit_class_keys"], ["casino", "slot_machine_hall"]
        )

        individual = by_company["01017009715"]
        self.assertEqual(individual["company_id_type"], "individual_entrepreneur_or_natural_person")
        self.assertIsNone(individual["legal_form"])
        self.assertIsNone(individual["legal_form_raw"])
        self.assertEqual(individual["operator_name"], "ჯულიეტა ამოევა")
        self.assertEqual(individual["permit_count"], 1)

        self.assertNotIn("445514998", by_company)  # promo-only holder excluded
        self.assertNotIn("999999999", by_company)  # unrelated permit excluded
        self.assertNotIn(
            PROMO_CLASS,
            {item["permit_class_raw"] for item in index["licences"]},
        )
        self.assertNotIn(
            "სხვა ნებართვა",
            {item["permit_class_raw"] for item in index["licences"]},
        )
        self.assertTrue(all(
            item["permit_class_key"] in INCLUDED_PERMIT_CLASS_KEYS
            for item in index["licences"]
        ))
        self.assertTrue(all(
            item["domains"] == [] for item in index["operators"]
        ))
        self.assertTrue(any(
            warning.startswith("excluded_unrelated_permit_class:")
            for warning in index["warnings"]
        ))

    def test_invalid_dates_and_variant_terms_are_reviewable(self):
        rows = _rows()
        rows[0]["PERM_START_DATE"] = "31-02-2026"
        rows[1]["PERM_END_DATE"] = "not-a-date"
        rows[3]["PERM_START_DATE"] = "20-12-2031"
        rows[3]["PERM_END_DATE"] = "21-12-2026"
        index = _index(rows)
        by_company = {item["company_id"]: item for item in index["operators"]}
        alturia = by_company["405844822"]
        self.assertTrue(alturia["review_required"])
        permit = next(
            item for item in alturia["permits"]
            if item["permit_number"] == "19-02/80"
        )
        self.assertIsNone(permit["term_start_date"])
        self.assertEqual(permit["term_start_date_raw"], "31-02-2026")
        self.assertIn("invalid_permit_start_date", permit["review_reasons"])
        permit2 = next(
            item for item in alturia["permits"]
            if item["permit_number"] == "19-10/009"
        )
        self.assertIsNone(permit2["term_end_date"])
        self.assertIn("invalid_permit_end_date", permit2["review_reasons"])
        princess = by_company["445483076"]
        self.assertTrue(any(
            "invalid_permit_term_order" in item["review_reasons"]
            for item in princess["permits"]
        ))

    def test_source_payload_validation_and_api_shapes(self):
        with self.assertRaises(ValidationError):
            parse_georgia_source_payload({"source_url": GEORGIA_REGISTER_URL})
        with self.assertRaises(ValidationError) as ctx:
            parse_georgia_source_payload({
                "page": {"url": "https://spoof.example/GamblingBusiness", "html": _page_html()},
                "api_response": _api_response(),
            })
        self.assertIn("unexpected_page_host", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_georgia_source_payload({
                "page": {"url": GEORGIA_REGISTER_URL, "html": _page_html()},
                "api_response": {
                    "Data": {"Fields": ["SAIDENT_NO", "GAMB_NAME"], "Rows": [["1", "x"]]},
                    "Summary": {"_Count": 1},
                },
            })
        self.assertIn("missing_api_fields", str(ctx.exception))
        bad_summary = _api_response()
        bad_summary["Summary"]["_Count"] = 99
        with self.assertRaises(ValidationError) as ctx:
            parse_georgia_source_payload(_payload(api_response=bad_summary))
        self.assertIn("permit_row_count_mismatch", str(ctx.exception))
        bad_row = _api_response()
        bad_row["Data"]["Rows"][0] = bad_row["Data"]["Rows"][0][:-1]
        with self.assertRaises(ValidationError) as ctx:
            parse_georgia_source_payload(_payload(api_response=bad_row))
        self.assertIn("invalid_api_row_width", str(ctx.exception))

        rows_dicts = _rows()
        index = parse_georgia_register_payload({
            "source_url": GEORGIA_REGISTER_URL,
            "html": _page_html(),
            "rows": rows_dicts,
        }, now=NOW)
        self.assertEqual(index["counts"]["licences"], 11)
        api_obj = {
            "fields": list(API_FIELDS),
            "rows": [
                {key: row[key] for key in API_FIELDS}
                for row in rows_dicts
            ],
            "summary_count": len(rows_dicts),
            "endpoint": GEORGIA_API_ENDPOINT,
            "pages_fetched": 1,
        }
        index2 = parse_georgia_register_payload({
            "source_url": GEORGIA_REGISTER_URL,
            "page": {"url": GEORGIA_REGISTER_URL, "html": _page_html()},
            "api": api_obj,
        }, now=NOW)
        self.assertEqual(index2["counts"]["licences"], 11)

    def test_hash_ignores_order_metadata_and_changes_content(self):
        rows = _rows()
        source1 = parse_georgia_source_payload(_payload(rows), now=NOW)
        payload2 = _payload(list(reversed(rows)))
        payload2["api_response"]["Summary"]["_Count"] = len(rows)
        payload2["retrieved_at"] = "2026-12-27T12:00:00+00:00"
        payload2["page"]["sha256"] = "b" * 64
        payload2["api_response"]["Data"]["Fields"] = list(API_FIELDS)
        source2 = parse_georgia_source_payload(payload2, now=NOW)
        hash1, components1 = compute_georgia_content_hash(source1)
        hash2, _ = compute_georgia_content_hash(source2)
        self.assertEqual(hash1, hash2)
        self.assertIn("scope", components1)
        self.assertIn("permits", components1)
        changed_rows = _rows()
        changed_rows[0]["ADDRESS"] = "ახალი მისამართი"
        changed = parse_georgia_source_payload(
            _payload(changed_rows), now=NOW
        )
        self.assertNotEqual(hash1, compute_georgia_content_hash(changed)[0])
        changed_rows = _rows()
        changed_rows[0]["PERM_END_DATE"] = "21-12-2032"
        changed_dates = parse_georgia_source_payload(
            _payload(changed_rows), now=NOW
        )
        self.assertNotEqual(
            hash1, compute_georgia_content_hash(changed_dates)[0]
        )
        # Excluded promotional/unrelated rows remain canonical for change tracking.
        changed_rows = _rows()
        changed_rows[13]["PERMISSION_NAME"] = PROMO_CLASS
        changed_excluded = parse_georgia_source_payload(
            _payload(changed_rows), now=NOW
        )
        self.assertNotEqual(
            hash1, compute_georgia_content_hash(changed_excluded)[0]
        )


class GeorgiaValidationTests(unittest.TestCase):
    def test_validation_rejects_corrupt_index(self):
        index = _index()
        broken = copy.deepcopy(index)
        broken["counts"]["licences"] = 999
        with self.assertRaises(ValidationError) as ctx:
            validate_georgia_register(broken)
        self.assertIn("count_mismatch", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["permit_class_key"] = "promotional_draws"
        with self.assertRaises(ValidationError) as ctx:
            validate_georgia_register(broken)
        self.assertIn("unexpected_permit_class", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["term_start_date"] = "2031-12-22"
        broken["licences"][0]["term_end_date"] = "2026-12-22"
        with self.assertRaises(ValidationError) as ctx:
            validate_georgia_register(broken)
        self.assertIn("invalid_term_order", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["operator_id"] = "missing"
        with self.assertRaises(ValidationError) as ctx:
            validate_georgia_register(broken)
        self.assertIn("missing_operator_reference", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["domains"] = [{"domain": "example.ge"}]
        with self.assertRaises(ValidationError) as ctx:
            validate_georgia_register(broken)
        self.assertIn("unexpected_domains", str(ctx.exception))

    def test_validation_drop_ratio_and_decrease_warning(self):
        full = _index()
        smaller_rows = [_rows()[0], _rows()[1]]
        smaller = _index(smaller_rows)
        with self.assertRaises(ValidationError) as ctx:
            validate_georgia_register(smaller, full, max_drop_ratio=0.2)
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(validate_georgia_register(full, full), [])
        reduced_rows = [
            row for row in _rows()
            if row["PERMISSION_NAME"] != CASINO_CLASS
        ]
        reduced = _index(reduced_rows)
        warnings = validate_georgia_register(
            reduced, full, max_drop_ratio=0.5
        )
        self.assertTrue(any(item.startswith("count_decreased:") for item in warnings))


class GeorgiaChangesTests(unittest.TestCase):
    def test_changes_report_detail_added_removed(self):
        previous = _index()
        rows = _rows()
        rows[0]["ADDRESS"] = "ახალი მისამართი"
        rows[1]["PERM_END_DATE"] = "30-04-2032"
        current = _index(rows)
        changes = compute_georgia_changes(previous, current)
        self.assertTrue(changes["has_previous"])
        self.assertGreaterEqual(changes["licence_detail_change_count"], 2)
        rows = _rows()
        rows = [
            row for row in rows
            if not (row["SAIDENT_NO"] == "402188707")
        ]
        rows.append(_row("555555555", "შპს ახალი კომპანია", CASINO_CLASS, "19-04/999", "01-01-2027", "31-12-2031"))
        current2 = _index(rows)
        changes2 = compute_georgia_changes(previous, current2)
        self.assertEqual(changes2["operators_added"], 1)
        self.assertEqual(changes2["operators_removed"], 1)
        self.assertEqual(changes2["licences_added"], 1)
        self.assertEqual(changes2["licences_removed"], 1)


class GeorgiaFetchTests(unittest.TestCase):
    def test_fetch_pages_through_api_and_sanitizes_token(self):
        rows = _rows()
        response_bytes = json.dumps(_api_response(rows)).encode("utf-8")
        page_bytes = _page_html("SECRET_TOKEN").encode("utf-8")
        calls = []

        class FakeSession:
            def __init__(self, timeout=60):
                self.timeout = timeout

            def get(self, url):
                calls.append(("GET", url, None))
                return page_bytes, {"content-type": "text/html"}, 200

            def post_form(self, url, fields, *, referer):
                fields = list(fields)
                calls.append(("POST", url, fields))
                start = int(dict(fields)["gridData[StartRowIndex]"])
                max_rows = int(dict(fields)["gridData[MaximumRows]"])
                page = rows[start:start + max_rows]
                page_response = _api_response(page)
                # Preserve the total summary count across pages.
                page_response["Summary"]["_Count"] = len(rows)
                return json.dumps(page_response).encode("utf-8"), {
                    "content-type": "application/json; charset=utf-8"
                }, 200

        with mock.patch.object(
            georgia_register, "_GeorgiaHttpSession", FakeSession
        ), mock.patch.object(georgia_register.time, "sleep") as sleep_mock:
            payload = fetch_georgia_payload(page_size=5, request_delay=0.5)
        self.assertEqual(calls[0], ("GET", GEORGIA_REGISTER_URL, None))
        post_calls = [call for call in calls if call[0] == "POST"]
        self.assertEqual(len(post_calls), 3)
        self.assertEqual(post_calls[0][1], GEORGIA_API_ENDPOINT)
        first_fields = dict(post_calls[0][2])
        self.assertEqual(first_fields["gridData[StartRowIndex]"], "0")
        self.assertEqual(first_fields["gridData[MaximumRows]"], "5")
        self.assertEqual(first_fields["__RequestVerificationToken"], "SECRET_TOKEN")
        self.assertEqual(dict(post_calls[1][2])["gridData[StartRowIndex]"], "5")
        self.assertEqual(dict(post_calls[2][2])["gridData[StartRowIndex]"], "10")
        self.assertEqual(sleep_mock.call_count, 2)  # two delays between 3 API pages
        self.assertEqual(payload["api"]["rows_count"], len(rows))
        self.assertEqual(payload["api"]["summary_count"], len(rows))
        self.assertEqual(payload["api"]["pages_fetched"], 3)
        self.assertEqual(len(payload["api"]["rows"]), len(rows))
        self.assertNotIn("SECRET_TOKEN", payload["page"]["html"])
        self.assertIn("[redacted]", payload["page"]["html"])
        self.assertNotIn("SECRET_TOKEN", json.dumps(payload))
        self.assertEqual(len(payload["requests"]), 4)

    def test_fetch_retries_and_rejects_bad_responses(self):
        page_bytes = _page_html("TOKEN").encode("utf-8")
        response_bytes = json.dumps(_api_response()).encode("utf-8")

        class RetrySession:
            def __init__(self, timeout=60):
                self.get_calls = 0
                self.post_calls = 0

            def get(self, url):
                self.get_calls += 1
                if self.get_calls == 1:
                    raise georgia_register._RateLimited(0.01)
                return page_bytes, {"content-type": "text/html"}, 200

            def post_form(self, url, fields, *, referer):
                self.post_calls += 1
                if self.post_calls == 1:
                    return b"error", {"content-type": "text/html"}, 503
                return response_bytes, {"content-type": "application/json"}, 200

        with mock.patch.object(
            georgia_register, "_GeorgiaHttpSession", RetrySession
        ), mock.patch.object(georgia_register.time, "sleep") as sleep_mock:
            payload = fetch_georgia_payload(
                max_retries=1, request_delay=0.0
            )
        self.assertEqual(payload["api"]["rows_count"], len(_rows()))
        self.assertGreaterEqual(sleep_mock.call_count, 2)

        class BadTokenSession:
            def __init__(self, timeout=60):
                pass

            def get(self, url):
                return _page_html("").replace('value=""', 'value=""').encode("utf-8"), {"content-type": "text/html"}, 200

            def post_form(self, url, fields, *, referer):
                raise AssertionError("should not post")

        no_token_html = "<html><body>GamblingBusiness jsGridGamblingBusiness</body></html>"
        with mock.patch.object(
            georgia_register,
            "_GeorgiaHttpSession",
            lambda timeout=60: type("S", (), {
                "get": lambda self, url: (no_token_html.encode(), {"content-type": "text/html"}, 200),
            })(),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_georgia_payload(max_retries=0)
        self.assertIn("missing_antiforgery_token", str(ctx.exception))

        def bad_post_session(body, status=200, content_type="application/json"):
            class S:
                def __init__(self, timeout=60):
                    pass

                def get(self, url):
                    return page_bytes, {"content-type": "text/html"}, 200

                def post_form(self, url, fields, *, referer):
                    return body, {"content-type": content_type}, status

            return S

        with mock.patch.object(
            georgia_register,
            "_GeorgiaHttpSession",
            bad_post_session(b"not json"),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_georgia_payload(max_retries=0)
        self.assertIn("invalid_json", str(ctx.exception))

        bad_shape = json.dumps({"Data": {}, "Summary": {}}).encode()
        with mock.patch.object(
            georgia_register,
            "_GeorgiaHttpSession",
            bad_post_session(bad_shape),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_georgia_payload(max_retries=0)
        self.assertIn("invalid_api_shape", str(ctx.exception))

        with mock.patch.object(
            georgia_register,
            "_GeorgiaHttpSession",
            bad_post_session(b"{}", status=403),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_georgia_payload(max_retries=0)
        self.assertIn("http_403", str(ctx.exception))

        incomplete = _api_response()
        incomplete["Summary"]["_Count"] = 99
        with mock.patch.object(
            georgia_register,
            "_GeorgiaHttpSession",
            bad_post_session(json.dumps(incomplete).encode()),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_georgia_payload(max_retries=0)
        self.assertIn("incomplete_api_rows", str(ctx.exception))


class GeorgiaPublishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "georgia"

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        result = refresh_georgia_register(
            output_root=self.root,
            payload=_payload(),
            keep_raw=True,
            now=NOW,
        )
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["counts"]["operators"], 9)
        self.assertEqual(result["counts"]["licences"], 11)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], MANIFEST_SCHEMA)
        self.assertEqual(latest["source_id"], SOURCE_ID)
        self.assertEqual(latest["snapshot_id"], result["snapshot_id"])
        self.assertEqual(latest["observation_count"], 1)
        snapshot_dir = self.root / result["snapshot_ref"]
        self.assertTrue((snapshot_dir / "georgia_register.json").is_file())
        self.assertTrue((snapshot_dir / "georgia_register.txt").is_file())
        self.assertTrue((snapshot_dir / "manifest.json").is_file())
        raw_dir = snapshot_dir / "raw"
        self.assertTrue((raw_dir / "register_page.html").is_file())
        self.assertTrue((raw_dir / "permit_api_rows.json").is_file())
        self.assertTrue((raw_dir / "documents.json").is_file())
        html = (raw_dir / "register_page.html").read_text(encoding="utf-8")
        self.assertNotIn("TESTTOKEN123", html)
        self.assertIn("[redacted]", html)
        index = json.loads(
            (snapshot_dir / "georgia_register.json").read_text(encoding="utf-8")
        )
        self.assertEqual(index["counts"]["licences"], 11)
        self.assertIn(
            "შპს ალტურია",
            (snapshot_dir / "georgia_register.txt").read_text(encoding="utf-8"),
        )
        lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0])["status"], "published")

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_georgia_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        self.assertEqual(first["status"], "published")
        payload2 = _payload(list(reversed(_rows())))
        payload2["retrieved_at"] = "2026-12-27T12:00:00+00:00"
        payload2["page"]["sha256"] = "c" * 64
        second = refresh_georgia_register(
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
        first = refresh_georgia_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        rows = _rows()
        rows[0]["ADDRESS"] = "ახალი მისამართი"
        second = refresh_georgia_register(
            output_root=self.root,
            payload=_payload(rows),
            now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertTrue(second["changes"]["has_previous"])
        self.assertGreater(second["changes"]["licence_detail_change_count"], 0)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_georgia_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        with self.assertRaises(SourceUnavailable):
            refresh_georgia_register(
                output_root=self.root,
                fetcher=lambda: (_ for _ in ()).throw(SourceUnavailable("fetch_failed")),
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        with self.assertRaises(ValidationError):
            refresh_georgia_register(
                output_root=self.root,
                payload={"page": {"url": GEORGIA_REGISTER_URL, "html": "bad"}},
                now=datetime(2026, 12, 27, 12, 1, tzinfo=timezone.utc),
            )
        with self.assertRaises(ValidationError) as ctx:
            refresh_georgia_register(
                output_root=self.root,
                payload=_payload([_rows()[0], _rows()[1]]),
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
        self.assertEqual(output["counts"]["operators"], 9)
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


class GeorgiaAdapterTests(unittest.TestCase):
    def _collect(self, company_names, domain="example.ge", rows=None):
        return GeorgiaAdapter().collect(
            domain,
            company_names,
            html=_page_html(),
            rows=rows if rows is not None else _rows(),
        )

    def test_adapter_matches_by_company_id_and_georgian_name(self):
        self.assertIs(GeorgiaAdapter, GeorgiaRevenueServiceAdapter)
        self.assertIs(GeorgiaAdapter, GeorgiaRSAdapter)
        self.assertIs(GeorgiaAdapter, GEAdapter)
        by_id = self._collect(["405844822"])
        self.assertEqual(by_id["status"], "completed")
        self.assertEqual(by_id["record_count"], 2)
        self.assertEqual(
            sorted(record["license_number"] for record in by_id["records"]),
            ["19-02/80", "19-10/009"],
        )
        for record in by_id["records"]:
            self.assertEqual(record["metadata"]["company_id"], "405844822")
            self.assertEqual(record["metadata"]["matched_by"], "company_id")
            self.assertEqual(record["holder_name"], "შპს ალტურია")
            self.assertEqual(record["entity_match_basis"], "company_name")
            self.assertEqual(record["status"], "listed")
            self.assertEqual(record["domains"], [])

        by_name = self._collect(["შპს ალტურია"])
        self.assertEqual(by_name["record_count"], 2)
        by_short_name = self._collect(["ალტურია"])
        self.assertEqual(by_short_name["record_count"], 2)
        self.assertEqual(
            by_short_name["records"][0]["metadata"]["matched_by"],
            "company_name",
        )
        individual = self._collect(["ჯულიეტა ამოევა"])
        self.assertEqual(individual["record_count"], 1)
        self.assertEqual(individual["records"][0]["license_number"], "19-06/382")
        self.assertEqual(individual["records"][0]["license_type"], SLOT_HALL_CLASS)
        self.assertEqual(individual["records"][0]["issue_date"], "2026-11-11")
        self.assertEqual(individual["records"][0]["expiry_date"], "2031-11-10")
        self.assertIn("Slot machine hall", individual["records"][0]["activities"])

        no_match = self._collect(["სხვა კომპანია"])
        self.assertEqual(no_match["status"], "no_match")
        no_domain = self._collect([], domain="casumo.com")
        self.assertEqual(no_domain["status"], "no_match")
        promo_only = self._collect(["შპს როიალ ბათუმი"])
        self.assertEqual(promo_only["status"], "no_match")

    def test_adapter_matches_registration_id_and_georgian_alias(self):
        rows = [
            _row(
                "405143303", "შპს ფულ ჰაუსი", CASINO_CLASS, "19-04/90",
                "22-12-2023", "21-12-2028", "ქ. წყალტუბო",
            ),
            _row(
                "405143303", "შპს ფულ ჰაუსი", ONLINE_CASINO_CLASS, "19-10/001",
                "19-06-2024", "21-12-2028", "ქ. თბილისი",
            ),
        ]
        by_id = GeorgiaAdapter().collect(
            "crocobet.com",
            ["Full House LLC", "405143303 (Georgian identification/VAT number)"],
            html=_page_html(), rows=rows,
        )
        self.assertEqual(by_id["status"], "completed")
        self.assertEqual(by_id["record_count"], 2)
        for record in by_id["records"]:
            self.assertEqual(record["metadata"]["company_id"], "405143303")
            self.assertEqual(record["metadata"]["matched_by"], "company_id")
        by_alias = GeorgiaAdapter().collect(
            "crocobet.com",
            ["Full House LLC (Georgian: შპს \"ფულ ჰაუსი\"), trading under the Crocobet trademark"],
            html=_page_html(), rows=rows,
        )
        self.assertEqual(by_alias["status"], "completed")
        self.assertEqual(by_alias["record_count"], 2)
        self.assertEqual(
            by_alias["records"][0]["metadata"]["matched_by"], "company_name"
        )

    def test_adapter_handles_unavailable_and_parse_failures(self):
        with mock.patch(
            "Intelligence.regulatory.georgia_register.fetch_georgia_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = GeorgiaAdapter().collect("example.ge", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])
        broken = GeorgiaAdapter().collect(
            "example.ge", [], html="<html>bad</html>", rows=[]
        )
        self.assertEqual(broken["status"], "unavailable")

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity(
            "georgia_revenue_service", GEORGIA_REGISTER_URL
        )
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["status"], "official_domain_verified")
        spoof = source_authenticity(
            "georgia_revenue_service", "https://spoof.example/GamblingBusiness"
        )
        self.assertFalse(spoof["verified"])
        self.assertEqual(spoof["status"], "source_domain_mismatch")
        self.assertIn("georgia_revenue_service", OFFICIAL_SOURCES)
        self.assertTrue(any(
            getattr(adapter, "source_id", None) == "georgia_revenue_service"
            for adapter in get_adapters()
        ))
        plan = build_regulatory_plan(
            "example.ge",
            {
                "exa_research": {
                    "directions": {
                        "licenses": {
                            "content": {
                                "licenses": [{
                                    "authority": "Revenue Service of Georgia",
                                    "jurisdiction": "Georgia",
                                    "license_number": "19-04/112",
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
            "georgia_revenue_service", plan["selected_source_ids"]
        )
        plan_aliases = build_regulatory_plan(
            "example.ge",
            {"exa_research": {"directions": {}}, "entity_resolution": {}},
            entity_resolution={},
            company_name="Example",
        )
        self.assertNotIn(
            "georgia_revenue_service", plan_aliases["selected_source_ids"]
        )


if __name__ == "__main__":
    unittest.main()
