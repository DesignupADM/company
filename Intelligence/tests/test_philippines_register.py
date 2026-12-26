"""Tests for the PAGCOR Philippines (PH) accredited administrators flow."""
import contextlib
import copy
import io
import json
import tempfile
import textwrap
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import philippines_register
from Intelligence.regulatory.philippines_register import (
    ACCREDITATION_TYPE,
    ACCREDITATION_TYPE_KEY,
    EXCLUDED_SCOPE,
    INCLUDED_SCOPE,
    MANIFEST_SCHEMA,
    PHILIPPINES_PAGCOR_URL,
    SOURCE_ID,
    SourceUnavailable,
    ValidationError,
    build_philippines_index,
    compute_philippines_changes,
    compute_philippines_content_hash,
    fetch_philippines_payload,
    main,
    parse_philippines_pagcor_text,
    parse_philippines_register_payload,
    parse_philippines_source_payload,
    refresh_philippines_register,
    render_philippines_register_text,
    validate_philippines_register,
)
from Intelligence.regulatory.routing import (
    OFFICIAL_SOURCES,
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import (
    PAGCORAdapter,
    PagcorAdapter,
    PhilippinesAdapter,
    PhilippinesPAGCORAdapter,
    get_adapters,
)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-26T12:00:00+00:00"

_CENTERS = {
    "admin": 24,
    "games": 55,
    "main_brand": 83,
    "root": 105,
    "sub_brand": 130,
    "main_domain": 163,
    "sub_domain": 202,
    "additional": 232,
}


def _rows():
    return [
        {
            "row": 1,
            "admin": "AB LEISURE EXPONENT, INC. (ABLE)",
            "games": ["Traditional Bingo Games"],
            "main_brand": "BingoPlus",
            "root": "Plus",
            "sub_brands": ["BingoPlus Poker", "PeryaPlus", "SpinPlus", "SlotPlus"],
            "main_domain": ["bingoplus.ph"],
            "sub_domain": ["peryaplus.net", "spinplusph.com"],
            "additional": ["bingoplus.com", "lucky.bingoplus.com"],
        },
        {
            "row": 2,
            "admin": "BB WAVE INC. (BB Wave)",
            "games": [
                "Electronic Casino Games",
                "Electronic Bingo Games",
                "Sports Betting",
                "Numeric Games",
                "*Specialty Games",
                "*Traditional Bingo Games",
            ],
            "main_brand": "789Bingo",
            "root": "789",
            "sub_brands": ["789Games", "789betup", "789Fun", "789Play", "789BETbingo", "TG789"],
            "main_domain": ["www.789bingo.com"],
            "sub_domain": ["789games.com", "789play.com", "tg789.ph"],
            "additional": ["www.789.com"],
        },
        {
            "row": 3,
            "admin": (
                "GLOBALX DIGITAL CORPORATION (GLOBALX) "
                "(With Temporary Suspension of Operations effective "
                "November 01, 2026 to December 31, 2026)"
            ),
            "games": ["Specialty Games"],
            "main_brand": "Karera Live",
            "root": "Karera Live",
            "sub_brands": [],
            "main_domain": ["karera.live"],
            "sub_domain": [],
            "additional": [],
        },
        {
            "row": 4,
            "admin": (
                "KIRSCHNER GAMES INTERNATIONAL, INC. (KGI) "
                "(With suspension of Accreditation effective November 1, 2026, "
                "until further notice)"
            ),
            "games": ["Electronic Casino Games", "*Electronic Bingo Games"],
            "main_brand": "Fastwin",
            "root": "Fast",
            "sub_brands": ["Fastspin"],
            "main_domain": ["www.fastwin.ph"],
            "sub_domain": [],
            "additional": [],
        },
        {
            "row": 5,
            "admin": "GREYGOOSE CASINO GAMING CORPORATION (Grey Goose)",
            "games": ["Electronic Casino Games"],
            "main_brand": None,
            "root": None,
            "sub_brands": [],
            "main_domain": [],
            "sub_domain": [],
            "additional": [],
        },
        {
            "row": 6,
            "admin": "KAIZEN GAMING PHILIPPINES INC. (KAIZEN)",
            "games": [
                "Traditional Bingo Games",
                "Electronic Bingo Games",
                "Electronic Casino Games",
                "Sports Betting",
                "Specialty Games",
                "Numeric Games",
                "Online Poker Games",
            ],
            "main_brand": None,
            "root": "Betano",
            "sub_brands": [],
            "main_domain": ["Betano.ph"],
            "sub_domain": [],
            "additional": [],
        },
        {
            "row": 7,
            "admin": (
                "TIGER RESORT, LEISURE AND ENTERTAINMENT, INC. (doing business "
                "under the Name and Style of OKADA MANILA)"
            ),
            "games": ["Electronic Bingo Games", "Electronic Casino Games", "Sports Betting"],
            "main_brand": "Okada Online",
            "root": "OKADA",
            "sub_brands": ["OKADA PLAY"],
            "main_domain": ["okadaonline.com"],
            "sub_domain": ["okadaplay.com"],
            "additional": ["okadaplay.ph", "okadaplay.com.ph"],
        },
        {
            "row": 8,
            "admin": "SKYHAWK HOLDINGS CORP. (Skyhawk)",
            "games": ["*Online Poker Games"],
            "main_brand": "All In",
            "root": "All In",
            "sub_brands": ["Allinbet.ph"],
            "main_domain": [],
            "sub_domain": [],
            "additional": [],
        },
        {
            "row": 9,
            "admin": "TRIPLE DIAMOND GAMING INCORPORATED (TDGI)",
            "games": ["Specialty Games"],
            "main_brand": "Fiesta Fruit Game: Apple to Apple",
            "root": "Fiesta Fruit Game: Apple to Apple",
            "sub_brands": [],
            "main_domain": [],
            "sub_domain": [],
            "additional": [],
        },
        {
            "row": 10,
            "admin": "ENIGMA SOFTWARE SOLUTIONS, INC. (Enigma)",
            "games": ["Electronic Casino Games", "*Sports Betting"],
            "main_brand": "Patokgame",
            "root": "Patok",
            "sub_brands": ["Patokgames"],
            "main_domain": ["patokgame.ph"],
            "sub_domain": [],
            "additional": ["patokgame.ph", "patokgame.com"],
        },
        {
            "row": 11,
            "admin": "GAMEMASTER INTEGRATED, INC. (GII)",
            "games": ["Online Poker Games"],
            "main_brand": "BingoPlus Poker",
            "root": "Plus",
            "sub_brands": ["Bingo Plus", "Arena Plus", "PeryaPlus", "SpinPlus", "SlotPlus"],
            "main_domain": ["bingopluspoker.ph"],
            "sub_domain": ["bingoplus.ph", "arenaplus.ph", "peryaplus.net", "spinplusph.com", "slotplus.ph"],
            "additional": ["tournamentplus.com", "texasplus.ph"],
        },
        {
            "row": 12,
            "admin": "XN SOLUTIONS INC. (Xn Solutions)",
            "games": ["Electronic Casino Games", "Specialty Games", "Numeric Games"],
            "main_brand": "MegaPerya",
            "root": "Mega",
            "sub_brands": ["Megaaraw", "MegaRaffle", "MegaJD"],
            "main_domain": ["megaperya.com"],
            "sub_domain": ["megaaraw.com", "www.megaraffle.ph", "megajd.com"],
            "additional": ["megapremyo.com", "megakingdom88.com", "megakingdom88.com"],
        },
    ]


def _wrap(value, width):
    if not value:
        return []
    return textwrap.wrap(value, width=width, break_long_words=False) or [value]


def _put_token(chars, center, text):
    start = max(0, int(round(center - len(text) / 2.0)))
    for index, ch in enumerate(text):
        if start + index >= len(chars):
            chars.extend(" " * (start + index + 1 - len(chars)))
        if chars[start + index] != " " and chars[start + index] != ch:
            raise AssertionError(f"fixture token overlap at {start + index}")
        chars[start + index] = ch


def _layout_text(rows=None, *, as_of="December 15, 2026"):
    rows = list(rows if rows is not None else _rows())
    lines = [
        " " * 47 + (
            "List of PAGCOR-Accredited Gaming System Administrators and "
            "Registered Brands and Domain Names/URLs as of "
            f"{as_of}:"
        ),
        "",
        "NO.         GAMING SYSTEM                     GAME OFFERING                  MAIN BRAND             ROOT WORD                 SUB BRAND                        MAIN DOMAIN                          SUB-DOMAIN                         ADDITIONAL URL",
        "            ADMINISTRATOR                                                      (Max of 1)                                       (Max of 6)",
        "",
    ]
    for row in rows:
        columns = {
            "admin": _wrap(row.get("admin"), 28),
            "games": list(row.get("games") or []),
            "main_brand": _wrap(row.get("main_brand"), 18),
            "root": _wrap(row.get("root"), 16),
            "sub_brand": list(row.get("sub_brands") or []),
            "main_domain": list(row.get("main_domain") or []),
            "sub_domain": list(row.get("sub_domain") or []),
            "additional": list(row.get("additional") or []),
        }
        height = max([len(values) for values in columns.values()] + [1])
        row_lines = []
        for index in range(height):
            chars = [" " * 260][0]
            chars = list(chars)
            if index == 0:
                chars[1] = str(row["row"])
            for name, values in columns.items():
                if index < len(values):
                    _put_token(chars, _CENTERS[name], values[index])
            row_lines.append("".join(chars).rstrip())
        lines.extend(row_lines)
        lines.append("")
    lines.extend([
        " " * 110 + "NOTHING FOLLOWS",
        " " * 6 + "Note:",
        " " * 6 + "* GAME OFFERINGS THAT HAVE YET TO COMMENCE COMMERCIAL OPERATIONS.",
        "",
        " " * 100 + "Page 1 of 3",
    ])
    return "\n".join(lines) + "\n"


def _payload(rows=None, *, as_of="December 15, 2026"):
    return {
        "source_url": PHILIPPINES_PAGCOR_URL,
        "retrieved_at": RETRIEVED_AT,
        "document": {
            "url": PHILIPPINES_PAGCOR_URL,
            "text": _layout_text(rows, as_of=as_of),
            "sha256": "a" * 64,
            "byte_length": 1234,
            "content_type": "application/pdf",
            "http_status": 200,
            "page_count": 3,
            "extraction_mode": "provided_text",
        },
    }


def _index(rows=None):
    return build_philippines_index(
        parse_philippines_source_payload(_payload(rows), now=NOW)
    )


class PhilippinesParsingTests(unittest.TestCase):
    def test_parse_layout_preserves_rows_suspensions_brands_and_stars(self):
        parsed = parse_philippines_pagcor_text(_layout_text(), source_url=PHILIPPINES_PAGCOR_URL)
        self.assertEqual(parsed["entry_count"], 12)
        self.assertEqual(parsed["as_of_text"], "December 15, 2026")
        self.assertEqual(parsed["as_of_date"], "2026-12-15")
        self.assertEqual(parsed["page_count"], 3)
        self.assertTrue(parsed["nothing_follows"])
        self.assertEqual(
            parsed["footnotes"],
            ["* GAME OFFERINGS THAT HAVE YET TO COMMENCE COMMERCIAL OPERATIONS."],
        )
        by_row = {row["row_number"]: row for row in parsed["rows"]}
        row1 = by_row[1]
        self.assertEqual(row1["operator_name"], "AB LEISURE EXPONENT, INC. (ABLE)")
        self.assertEqual(row1["legal_name"], "AB LEISURE EXPONENT, INC.")
        self.assertEqual(row1["aliases"], ["ABLE"])
        self.assertEqual(row1["main_brand"], "BingoPlus")
        self.assertEqual(row1["root_word"], "Plus")
        self.assertEqual(
            row1["sub_brands"],
            ["BingoPlus Poker", "PeryaPlus", "SpinPlus", "SlotPlus"],
        )
        self.assertEqual(row1["domain_names"], ["bingoplus.com", "bingoplus.ph", "lucky.bingoplus.com", "peryaplus.net", "spinplusph.com"])
        self.assertEqual(
            [w["source_column"] for w in row1["websites"]],
            ["main_domain", "sub_domain", "sub_domain", "additional_url", "additional_url"],
        )
        self.assertEqual(row1["status"], "accredited")
        self.assertIsNone(row1["suspension_note_raw"])
        self.assertFalse(row1["review_required"])

        row2 = by_row[2]
        starred = {
            offer["name"]: offer["not_yet_commercial_operations"]
            for offer in row2["game_offerings"]
        }
        self.assertTrue(starred["Specialty Games"])
        self.assertTrue(starred["Traditional Bingo Games"])
        self.assertFalse(starred["Sports Betting"])
        self.assertIn("*Specialty Games", row2["game_offerings_raw"])

        row3 = by_row[3]
        self.assertEqual(row3["status"], "temporary_suspension_of_operations")
        self.assertIn("Temporary Suspension", row3["suspension_note_raw"])
        self.assertEqual(row3["suspension_effective_date"], "2026-11-01")
        self.assertEqual(row3["suspension_end_date_raw"], "December 31, 2026")
        self.assertEqual(row3["suspension_end_date"], "2026-12-31")
        self.assertFalse(row3["suspension_until_further_notice"])
        self.assertTrue(row3["review_required"])
        self.assertIn("suspension_note_present", row3["review_reasons"])
        self.assertEqual(row3["operator_name"], "GLOBALX DIGITAL CORPORATION (GLOBALX)")
        self.assertEqual(row3["aliases"], ["GLOBALX"])

        row4 = by_row[4]
        self.assertEqual(row4["status"], "suspension_of_accreditation")
        self.assertEqual(row4["suspension_effective_date"], "2026-11-01")
        self.assertIsNone(row4["suspension_end_date"])
        self.assertTrue(row4["suspension_until_further_notice"])
        self.assertEqual(row4["operator_name"], "KIRSCHNER GAMES INTERNATIONAL, INC. (KGI)")
        self.assertIn("*Electronic Bingo Games", row4["game_offerings_raw"])

    def test_parse_missing_brands_domains_and_dba_text(self):
        parsed = parse_philippines_pagcor_text(_layout_text())
        by_row = {row["row_number"]: row for row in parsed["rows"]}
        row5 = by_row[5]
        self.assertIsNone(row5["main_brand"])
        self.assertIsNone(row5["root_word"])
        self.assertEqual(row5["websites"], [])
        self.assertEqual(row5["website_status"], "no_websites_published")
        self.assertIn("missing_main_brand", row5["review_reasons"])
        self.assertIn("missing_registered_domains", row5["review_reasons"])
        row6 = by_row[6]
        self.assertIsNone(row6["main_brand"])
        self.assertEqual(row6["root_word"], "Betano")
        self.assertIn("missing_main_brand", row6["review_reasons"])
        self.assertEqual(row6["websites"][0]["host"], "betano.ph")
        row7 = by_row[7]
        self.assertEqual(
            row7["legal_name"],
            "TIGER RESORT, LEISURE AND ENTERTAINMENT, INC.",
        )
        self.assertEqual(row7["dba_name"], "OKADA MANILA")
        self.assertEqual(row7["aliases"], ["OKADA MANILA"])
        row8 = by_row[8]
        self.assertEqual(row8["sub_brands"], ["Allinbet.ph"])
        self.assertEqual(row8["websites"], [])
        self.assertEqual(row8["domain_names"], [])
        self.assertIn("missing_registered_domains", row8["review_reasons"])
        row9 = by_row[9]
        self.assertEqual(row9["main_brand"], "Fiesta Fruit Game: Apple to Apple")
        self.assertEqual(row9["root_word"], "Fiesta Fruit Game: Apple to Apple")
        row10 = by_row[10]
        self.assertEqual(row10["websites"][0]["domain"], "patokgame.ph")
        self.assertEqual(len(row10["duplicate_websites"]), 1)
        self.assertTrue(any(
            warning.startswith("duplicate_website_value:")
            for warning in row10["warnings"]
        ))
        row12 = by_row[12]
        self.assertEqual(len(row12["duplicate_websites"]), 1)
        self.assertIn("megaraffle.ph", row12["domain_names"])
        self.assertEqual(row12["websites"][-1]["host"], "megakingdom88.com")

    def test_parse_real_pdf_layout_snippet_with_blank_and_double_spaces(self):
        text = (
            "List of PAGCOR-Accredited Gaming System Administrators and Registered Brands and Domain Names/URLs as of December 15, 2026:\n"
            "\n"
            "             GLOBALX DIGITAL\n"
            "        CORPORATION (GLOBALX)                   Specialty Games                Karera Live            Karera Live                                                  karera.live\n"
            " 16      (With Temporary Suspension  of\n"
            "\n"
            "        Operations effective November 01,\n"
            "           2026 to December 31, 2026)\n"
            "                                                                                                                           Page 4 of 14\n"
            "\n"
            "       TIGER RESORT, LEISURE AND            Electronic Bingo Games                                                                                                                                                                        okadaplay.ph\n"
            " 49    ENTERTAINMENT, INC. (doing           Electronic Casino Games           Okada Online              OKADA                  OKADA PLAY                      okadaonline.com                       okadaplay.com                     okadaplay.com.ph\n"
            "       business under the Name and Style         Sports Betting                                                                                                                                                                           okadaplay.jp\n"
            "              of OKADA MANILA)                  Specialty Games                                                                                                                                                                           okadaplay.vip\n"
            "\n"
            "      Note:\n"
            "      * GAME OFFERINGS THAT HAVE YET TO COMMENCE COMMERCIAL OPERATIONS.\n"
        )
        parsed = parse_philippines_pagcor_text(text)
        by_row = {row["row_number"]: row for row in parsed["rows"]}
        self.assertEqual(set(by_row), {16, 49})
        self.assertIn("Temporary Suspension of Operations", by_row[16]["suspension_note_raw"])
        self.assertEqual(by_row[16]["suspension_end_date"], "2026-12-31")
        self.assertEqual(by_row[49]["dba_name"], "OKADA MANILA")
        self.assertEqual(
            by_row[49]["domain_names"],
            [
                "okadaonline.com", "okadaplay.com", "okadaplay.com.ph",
                "okadaplay.jp", "okadaplay.ph", "okadaplay.vip",
            ],
        )

    def test_parse_errors_for_empty_challenge_orphan_and_duplicates(self):
        with self.assertRaises(ValidationError):
            parse_philippines_pagcor_text("")
        with self.assertRaises(ValidationError) as ctx:
            parse_philippines_pagcor_text("Just a moment... enable JavaScript and cookies")
        self.assertIn("challenge_detected", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_philippines_pagcor_text("random text without title")
        self.assertIn("unexpected_document", str(ctx.exception))
        short_title = (
            "List of PAGCOR-Accredited Gaming System Administrators and "
            "Registered Brands and Domain Names/URLs as of December 15, 2026:\n"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_philippines_pagcor_text(short_title)
        self.assertIn("empty_table", str(ctx.exception))
        duplicate = _layout_text([_rows()[0], _rows()[0]])
        with self.assertRaises(ValidationError) as ctx:
            parse_philippines_pagcor_text(duplicate)
        self.assertIn("duplicate_row_number", str(ctx.exception))


class PhilippinesSourceAndIndexTests(unittest.TestCase):
    def test_source_payload_and_index_shape(self):
        source = parse_philippines_source_payload(_payload(), now=NOW)
        self.assertEqual(source["entry_count"], 12)
        self.assertEqual(source["as_of_date"], "2026-12-15")
        self.assertEqual(source["documents"]["operator_pdf"]["row_count"], 12)
        index = build_philippines_index(source)
        self.assertEqual(index["schema"], "philippines_register/1")
        self.assertEqual(index["source_id"], SOURCE_ID)
        self.assertEqual(index["source_code"], "PH")
        self.assertEqual(index["jurisdiction"], "Philippines")
        self.assertEqual(index["filter"]["included_scope"], list(INCLUDED_SCOPE))
        self.assertEqual(index["filter"]["excluded_scope"], list(EXCLUDED_SCOPE))
        self.assertEqual(index["counts"]["raw_operator_entries"], 12)
        self.assertEqual(index["counts"]["operators"], 12)
        self.assertEqual(index["counts"]["licences"], 12)
        self.assertEqual(index["counts"]["licences_with_suspension_note"], 2)
        self.assertEqual(index["counts"]["suspended_licences"], 2)
        self.assertEqual(index["counts"]["temporary_suspension_licences"], 1)
        self.assertEqual(index["counts"]["suspension_of_accreditation_licences"], 1)
        self.assertEqual(index["counts"]["licences_without_domain"], 3)
        self.assertEqual(index["counts"]["licence_domains"], len(index["licence_domains"]))
        self.assertGreater(index["counts"]["domains_with_multiple_operators"], 0)
        self.assertTrue(any(
            domain["domain"] == "bingoplus.ph" and domain["is_multi_operator"]
            for domain in index["domains"]
        ))
        self.assertEqual(validate_philippines_register(index), [])
        operator = next(
            item for item in index["operators"]
            if item["operator_name"] == "AB LEISURE EXPONENT, INC. (ABLE)"
        )
        self.assertEqual(operator["row_numbers"], [1])
        self.assertEqual(operator["licence_count"], 1)
        self.assertEqual(operator["domains"], sorted([
            "bingoplus.ph", "bingoplus.com", "lucky.bingoplus.com",
            "peryaplus.net", "spinplusph.com",
        ]))
        licence = next(item for item in index["licences"] if item["row_number"] == 3)
        self.assertEqual(licence["licence_type"], ACCREDITATION_TYPE)
        self.assertEqual(licence["licence_type_key"], ACCREDITATION_TYPE_KEY)
        self.assertIsNone(licence["license_number"])
        self.assertEqual(licence["suspension_status"], "temporary_suspension_of_operations")
        text = render_philippines_register_text(index)
        self.assertIn("PAGCOR Philippines", text)
        self.assertIn("GLOBALX DIGITAL CORPORATION", text)
        self.assertIn("Temporary Suspension", text)
        self.assertIn("Included scope", text)
        self.assertIn("Excluded scope", text)

    def test_source_payload_validation_and_injected_pdf_bytes(self):
        with self.assertRaises(ValidationError):
            parse_philippines_source_payload({"source_url": PHILIPPINES_PAGCOR_URL})
        with self.assertRaises(ValidationError) as ctx:
            parse_philippines_source_payload({
                "document": {
                    "url": "https://spoof.example/pagcor.pdf",
                    "text": _layout_text(),
                }
            })
        self.assertIn("unexpected_document_host", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_philippines_source_payload({
                "document": {
                    "url": PHILIPPINES_PAGCOR_URL,
                    "pdf_bytes": "not a pdf",
                }
            })
        self.assertIn("invalid_pdf", str(ctx.exception))
        with mock.patch.object(
            philippines_register, "_extract_pdf_text",
            return_value=(_layout_text(), 3),
        ):
            source = parse_philippines_source_payload({
                "document": {
                    "url": PHILIPPINES_PAGCOR_URL,
                    "pdf_bytes": b"%PDF-1.7 fake",
                    "http_status": 200,
                }
            }, now=NOW)
        self.assertEqual(source["entry_count"], 12)
        self.assertEqual(source["documents"]["operator_pdf"]["page_count"], 3)

    def test_hash_ignores_as_of_and_row_order_but_changes_with_suspension(self):
        source1 = parse_philippines_source_payload(_payload(as_of="December 15, 2026"), now=NOW)
        source2 = parse_philippines_source_payload(_payload(as_of="December 16, 2026"), now=NOW)
        hash1, components1 = compute_philippines_content_hash(source1)
        hash2, components2 = compute_philippines_content_hash(source2)
        self.assertEqual(hash1, hash2)
        self.assertEqual(components1, components2)
        self.assertIn("operators", components1)
        reversed_source = copy.deepcopy(source1)
        reversed_source["rows"] = list(reversed(reversed_source["rows"]))
        self.assertEqual(
            compute_philippines_content_hash(reversed_source)[0], hash1
        )
        changed = copy.deepcopy(source1)
        changed["rows"][2]["suspension_note_raw"] = "(With suspension of Accreditation effective November 1, 2026)"
        changed["rows"][2]["status"] = "suspension_of_accreditation"
        self.assertNotEqual(
            compute_philippines_content_hash(changed)[0], hash1
        )
        rows = _rows()
        rows[0]["main_domain"] = ["bingoplus.example"]
        changed_rows_hash = compute_philippines_content_hash(
            parse_philippines_source_payload(_payload(rows), now=NOW)
        )[0]
        self.assertNotEqual(changed_rows_hash, hash1)

    def test_parse_register_payload_tolerates_text_at_top_level(self):
        payload = {
            "source_url": PHILIPPINES_PAGCOR_URL,
            "retrieved_at": RETRIEVED_AT,
            "text": _layout_text(),
        }
        index = parse_philippines_register_payload(payload, now=NOW)
        self.assertEqual(index["counts"]["licences"], 12)


class PhilippinesValidationTests(unittest.TestCase):
    def test_validation_rejects_corrupt_index(self):
        index = _index()
        broken = copy.deepcopy(index)
        broken["counts"]["licences"] = 999
        with self.assertRaises(ValidationError) as ctx:
            validate_philippines_register(broken)
        self.assertIn("count_mismatch", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["status"] = "temporary_suspension_of_operations"
        with self.assertRaises(ValidationError) as ctx:
            validate_philippines_register(broken)
        self.assertIn("missing_suspension_note", str(ctx.exception))

        broken = copy.deepcopy(index)
        broken["licences"][0]["websites"][0]["domain"] = "wrong.example"
        with self.assertRaises(ValidationError) as ctx:
            validate_philippines_register(broken)
        self.assertIn("domain_mismatch", str(ctx.exception))

    def test_validation_drop_ratio_and_decrease_warning(self):
        full = _index()
        smaller_rows = [_rows()[0]]
        smaller = _index(smaller_rows)
        with self.assertRaises(ValidationError) as ctx:
            validate_philippines_register(smaller, full, max_drop_ratio=0.2)
        self.assertIn("unusual_drop", str(ctx.exception))
        warnings = validate_philippines_register(full, full, max_drop_ratio=0.2)
        self.assertEqual(warnings, [])
        # A partial drop within the allowed threshold is surfaced as a warning.
        two_rows = _index(_rows()[:11])
        warnings = validate_philippines_register(
            two_rows, full, max_drop_ratio=0.5
        )
        self.assertTrue(any(item.startswith("count_decreased:") for item in warnings))

    def test_validation_rejects_corrupt_suspension_and_duplicates(self):
        index = _index()
        broken = copy.deepcopy(index)
        broken["licences"][0]["suspension_note_raw"] = "(With suspension)"
        broken["licences"][0]["status"] = "accredited"
        with self.assertRaises(ValidationError) as ctx:
            validate_philippines_register(broken)
        self.assertIn("unexpected_suspension_note", str(ctx.exception))
        broken = copy.deepcopy(index)
        broken["licences"][1]["row_number"] = broken["licences"][0]["row_number"]
        with self.assertRaises(ValidationError) as ctx:
            validate_philippines_register(broken)
        self.assertIn("duplicate_row_number", str(ctx.exception))


class PhilippinesChangesTests(unittest.TestCase):
    def test_changes_report_added_suspended_and_domain_changes(self):
        previous = _index()
        rows = _rows()
        rows[2]["admin"] = "GLOBALX DIGITAL CORPORATION (GLOBALX)"
        rows[2]["main_domain"] = ["karera-new.live"]
        current = _index(rows)
        changes = compute_philippines_changes(previous, current)
        self.assertTrue(changes["has_previous"])
        self.assertGreater(changes["licence_suspension_change_count"], 0)
        self.assertGreater(changes["licence_website_change_count"], 0)
        self.assertIn("karera-new.live", changes["domains_added"])
        self.assertEqual(len(changes["licence_detail_changes"]), 1)
        self.assertEqual(
            changes["licence_detail_changes"][0]["row_number"], 3
        )

    def test_changes_added_and_removed(self):
        previous = _index()
        rows = _rows()[:11]
        current = _index(rows)
        changes = compute_philippines_changes(previous, current)
        self.assertEqual(changes["licences_removed"], 1)
        self.assertEqual(changes["operators_removed"], 1)
        self.assertGreater(changes["domains_removed_count"], 0)


class PhilippinesFetchTests(unittest.TestCase):
    def test_fetch_payload_requests_pdf_and_extracts_text(self):
        response_bytes = b"%PDF-1.7 fake pdf bytes"
        with mock.patch.object(
            philippines_register,
            "_http_get_once",
            return_value=(
                response_bytes,
                {"content-type": "application/pdf", "content-length": str(len(response_bytes))},
                200,
            ),
        ) as request_mock, mock.patch.object(
            philippines_register,
            "_extract_pdf_text",
            return_value=(_layout_text(), 3),
        ) as extract_mock:
            payload = fetch_philippines_payload(request_delay=0.0)
        request_mock.assert_called_once()
        self.assertEqual(
            request_mock.call_args.args[0], PHILIPPINES_PAGCOR_URL
        )
        extract_mock.assert_called_once_with(response_bytes, layout=True)
        self.assertEqual(payload["document"]["url"], PHILIPPINES_PAGCOR_URL)
        self.assertEqual(payload["document"]["http_status"], 200)
        self.assertEqual(payload["document"]["content_type"], "application/pdf")
        self.assertEqual(payload["document"]["page_count"], 3)
        self.assertEqual(payload["requests"][0]["byte_length"], len(response_bytes))
        self.assertEqual(
            parse_philippines_pagcor_text(payload["document"]["text"])["entry_count"],
            12,
        )

    def test_fetch_retries_and_rejects_bad_responses(self):
        response_bytes = b"%PDF-1.7 fake pdf bytes"
        with mock.patch.object(
            philippines_register,
            "_http_get_once",
            side_effect=[
                philippines_register._RateLimited(0.01),
                (response_bytes, {"content-type": "application/pdf"}, 200),
            ],
        ) as request_mock, mock.patch.object(
            philippines_register.time, "sleep"
        ) as sleep_mock, mock.patch.object(
            philippines_register,
            "_extract_pdf_text",
            return_value=(_layout_text(), 3),
        ):
            payload = fetch_philippines_payload(max_retries=1)
        self.assertEqual(request_mock.call_count, 2)
        sleep_mock.assert_called_once_with(0.01)
        self.assertEqual(payload["document"]["sha256"], philippines_register._sha256_bytes(response_bytes))

        with mock.patch.object(
            philippines_register,
            "_http_get_once",
            return_value=(b"<html>Just a moment... enable JavaScript</html>", {"content-type": "text/html"}, 200),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_philippines_payload(max_retries=0)
        self.assertIn("challenge_detected", str(ctx.exception))

        with mock.patch.object(
            philippines_register,
            "_http_get_once",
            return_value=(b"not a pdf", {"content-type": "application/pdf"}, 200),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_philippines_payload(max_retries=0)
        self.assertIn("invalid_pdf_payload", str(ctx.exception))

        with mock.patch.object(
            philippines_register,
            "_http_get_once",
            return_value=(b"", {"content-type": "application/pdf"}, 503),
        ), mock.patch.object(philippines_register.time, "sleep"):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_philippines_payload(max_retries=0)
        self.assertIn("http_503", str(ctx.exception))

        with self.assertRaises(SourceUnavailable):
            philippines_register._extract_pdf_text(b"")
        with self.assertRaises(SourceUnavailable):
            philippines_register._extract_pdf_text(b"not a pdf")

    def test_fetch_extraction_and_parse_failures_are_bounded(self):
        response_bytes = b"%PDF-1.7 fake pdf bytes"
        with mock.patch.object(
            philippines_register,
            "_http_get_once",
            return_value=(response_bytes, {"content-type": "application/pdf"}, 200),
        ), mock.patch.object(
            philippines_register,
            "_extract_pdf_text",
            side_effect=SourceUnavailable("pdf_parser_unavailable"),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_philippines_payload(max_retries=0)
        self.assertIn("pdf_extraction_failed", str(ctx.exception))
        with mock.patch.object(
            philippines_register,
            "_http_get_once",
            return_value=(response_bytes, {"content-type": "application/pdf"}, 200),
        ), mock.patch.object(
            philippines_register,
            "_extract_pdf_text",
            return_value=("not the expected document", 1),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_philippines_payload(max_retries=0)
        self.assertIn("invalid_pdf", str(ctx.exception))


class PhilippinesPublishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "philippines"

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        payload = _payload()
        payload["document"]["pdf_bytes"] = b"%PDF-1.7 fake bytes"
        result = refresh_philippines_register(
            output_root=self.root,
            payload=payload,
            keep_raw=True,
            now=NOW,
        )
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["counts"]["licences"], 12)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], MANIFEST_SCHEMA)
        self.assertEqual(latest["source_id"], SOURCE_ID)
        self.assertEqual(latest["snapshot_id"], result["snapshot_id"])
        self.assertEqual(latest["fetch_mode"], "payload")
        self.assertEqual(latest["observation_count"], 1)
        snapshot_dir = self.root / result["snapshot_ref"]
        self.assertTrue((snapshot_dir / "philippines_register.json").is_file())
        self.assertTrue((snapshot_dir / "philippines_register.txt").is_file())
        self.assertTrue((snapshot_dir / "manifest.json").is_file())
        raw_dir = snapshot_dir / "raw"
        self.assertTrue((raw_dir / "extracted_text" / "operator_pdf.txt").is_file())
        self.assertTrue((raw_dir / "pdf" / "operator_pdf.pdf").is_file())
        self.assertTrue((raw_dir / "documents.json").is_file())
        index = json.loads((snapshot_dir / "philippines_register.json").read_text(encoding="utf-8"))
        self.assertEqual(index["counts"]["operators"], 12)
        self.assertIn("GLOBALX DIGITAL CORPORATION", (snapshot_dir / "philippines_register.txt").read_text(encoding="utf-8"))
        lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0])["status"], "published")

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_philippines_register(
            output_root=self.root,
            payload=_payload(as_of="December 15, 2026"),
            now=NOW,
        )
        self.assertEqual(first["status"], "published")
        second = refresh_philippines_register(
            output_root=self.root,
            payload=_payload(as_of="December 16, 2026"),
            now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["observation_count"], 2)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(latest["content_hash"], first["content_hash"])
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)

    def test_refresh_changed_content_publishes_changes(self):
        first = refresh_philippines_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        rows = _rows()
        rows[2]["admin"] = "GLOBALX DIGITAL CORPORATION (GLOBALX)"
        rows[2]["main_domain"] = ["karera-new.live"]
        second = refresh_philippines_register(
            output_root=self.root,
            payload=_payload(rows, as_of="December 20, 2026"),
            now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertTrue(second["changes"]["has_previous"])
        self.assertGreater(second["changes"]["licence_suspension_change_count"], 0)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_philippines_register(
            output_root=self.root, payload=_payload(), now=NOW
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        with self.assertRaises(SourceUnavailable):
            refresh_philippines_register(
                output_root=self.root,
                fetcher=lambda: (_ for _ in ()).throw(SourceUnavailable("fetch_failed")),
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        with self.assertRaises(ValidationError):
            refresh_philippines_register(
                output_root=self.root,
                payload={"document": {"url": PHILIPPINES_PAGCOR_URL, "text": "bad"}},
                now=datetime(2026, 12, 27, 12, 1, tzinfo=timezone.utc),
            )
        with self.assertRaises(ValidationError) as ctx:
            refresh_philippines_register(
                output_root=self.root,
                payload=_payload([_rows()[0]]),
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
        self.assertEqual(output["counts"]["licences"], 12)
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


class PhilippinesAdapterTests(unittest.TestCase):
    def test_adapter_matches_by_domain_name_and_suspension_metadata(self):
        self.assertIs(PhilippinesAdapter, PAGCORAdapter)
        self.assertIs(PhilippinesAdapter, PagcorAdapter)
        self.assertIs(PhilippinesAdapter, PhilippinesPAGCORAdapter)
        text = _layout_text()
        by_domain = PhilippinesAdapter().collect("https://okadaonline.com/", [], text=text)
        self.assertEqual(by_domain["status"], "completed")
        self.assertEqual(by_domain["record_count"], 1)
        record = by_domain["records"][0]
        self.assertEqual(record["holder_name"], "TIGER RESORT, LEISURE AND ENTERTAINMENT, INC. (doing business under the Name and Style of OKADA MANILA)")
        self.assertEqual(record["metadata"]["legal_name"], "TIGER RESORT, LEISURE AND ENTERTAINMENT, INC.")
        self.assertEqual(record["metadata"]["dba_name"], "OKADA MANILA")
        self.assertEqual(record["entity_match_basis"], "domain")
        self.assertEqual(record["metadata"]["row_number"], 7)
        self.assertIsNone(record["license_number"])
        self.assertEqual(record["license_type"], ACCREDITATION_TYPE)

        by_name = PhilippinesAdapter().collect(
            "not-listed.example",
            ["KAIZEN GAMING PHILIPPINES INC."],
            text=text,
        )
        self.assertEqual(by_name["status"], "completed")
        self.assertEqual(by_name["records"][0]["holder_name"], "KAIZEN GAMING PHILIPPINES INC. (KAIZEN)")
        self.assertEqual(by_name["records"][0]["entity_match_basis"], "company_name")

        suspended = PhilippinesAdapter().collect("karera.live", [], text=text)
        self.assertEqual(suspended["record_count"], 1)
        suspended_record = suspended["records"][0]
        self.assertTrue(suspended_record["review_required"])
        self.assertEqual(suspended_record["status"], "temporary_suspension_of_operations")
        self.assertEqual(suspended_record["metadata"]["suspension_end_date"], "2026-12-31")
        self.assertIn("suspension_note_present", suspended_record["metadata"]["review_reasons"])

        shared_domain = PhilippinesAdapter().collect("bingoplus.ph", [], text=text)
        self.assertEqual(shared_domain["record_count"], 2)
        no_match = PhilippinesAdapter().collect("not-listed.example", ["Not Listed"], text=text)
        self.assertEqual(no_match["status"], "no_match")
        self.assertEqual(no_match["record_count"], 0)

    def test_adapter_handles_unavailable_and_parse_failures(self):
        with mock.patch(
            "Intelligence.regulatory.philippines_register.fetch_philippines_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = PhilippinesAdapter().collect("example.ph", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])
        broken = PhilippinesAdapter().collect("example.ph", [], text="<html>Just a moment...</html>")
        self.assertEqual(broken["status"], "unavailable")
        self.assertIn("challenge_detected", broken["reason"])

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity("philippines_pagcor", PHILIPPINES_PAGCOR_URL)
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["status"], "official_domain_verified")
        spoof = source_authenticity("philippines_pagcor", "https://spoof.example/pagcor.pdf")
        self.assertFalse(spoof["verified"])
        self.assertEqual(spoof["status"], "source_domain_mismatch")
        self.assertIn("philippines_pagcor", OFFICIAL_SOURCES)
        self.assertTrue(any(
            getattr(adapter, "source_id", None) == "philippines_pagcor"
            for adapter in get_adapters()
        ))
        plan = build_regulatory_plan(
            "example.ph",
            {
                "exa_research": {
                    "directions": {
                        "licenses": {
                            "content": {
                                "licenses": [{
                                    "authority": "PAGCOR",
                                    "jurisdiction": "Philippines",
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
        self.assertIn("philippines_pagcor", plan["selected_source_ids"])
        plan_aliases = build_regulatory_plan(
            "example.ph",
            {"exa_research": {"directions": {}}, "entity_resolution": {}},
            entity_resolution={},
            company_name="Example",
        )
        self.assertNotIn("philippines_pagcor", plan_aliases["selected_source_ids"])


if __name__ == "__main__":
    unittest.main()
