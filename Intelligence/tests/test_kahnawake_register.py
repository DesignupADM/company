"""Tests for the full Kahnawà:ke Gaming Commission register scraper."""
import contextlib
import copy
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import kahnawake_register
from Intelligence.regulatory.kahnawake_register import (
    LAND_BASED_LICENSEES_URL,
    LOGO_CERTIFICATE_PROGRAM_URL,
    PARSER_VERSION,
    PERMIT_HOLDERS_URL,
    UNLICENSED_URLS_URL,
    WP_API_BASE,
    SourceUnavailable,
    ValidationError,
    build_kahnawake_index,
    compute_kahnawake_changes,
    compute_kahnawake_content_hash,
    parse_kahnawake_register_payload,
    parse_kahnawake_notice,
    parse_kahnawake_source_payload,
    parse_land_based_licensees_page,
    parse_logo_certificate_program_page,
    parse_permit_holders_page,
    parse_unlicensed_urls_page,
    refresh_kahnawake_register,
    render_kahnawake_register_text,
    validate_kahnawake_register,
)


DEFAULT_CPA_ROWS = [
    ("3-102-936774 SRL", ""),
    (
        "Aveazure SRL",
        '<a href="https://www.slotsmines.com">https://www.slotsmines.com</a> '
        '<a href="http://gamingcommission.ca/interactiveURL.htm"></a>',
    ),
    (
        "Baytree Interactive Limited",
        '<a href="https://www.gamingclub.com/">https://www.gamingclub.com</a>',
    ),
    (
        "Baytree Interactive Limited",
        '<a href="https://www.rubyfortune.com/">https://www.rubyfortune.com</a>',
    ),
    ("Brazo Tech Ltd.", ""),
    ("Kanovera Limited", ""),
    (
        "Locale Gaming SRL",
        '<a href="https://locale.example/en">https://locale.example/en</a>',
    ),
    (
        "Locale Gaming SRL",
        '<a href="https://locale.example/fr">https://locale.example/fr</a>',
    ),
]

DEFAULT_UNLICENSED_ROWS = [
    ("https://www.nusabet.com", "December 9, 2026"),
    ("https://orionstake.com", "November 6, 2024"),
]


def _permit_html(rows=None, *, stated="four"):
    rows = DEFAULT_CPA_ROWS if rows is None else rows
    row_html = "".join(
        f"<tr><td>{operator}</td><td>{url_cell}</td></tr>"
        for operator, url_cell in rows
    )
    return f"""<!doctype html>
<html><body><main>
<h1>Permit Holders</h1>
<p>Presently, the Commission issues {stated} types of licenses under its
<em><a href="http://gamingcommission.ca/regulations.pdf">Regulations concerning Interactive Gaming</a></em>:</p>
<ol>
<li><strong>Interactive Gaming Licence (“IGL”)</strong>: Issued to an approved hosting
facility in Kahnawà:ke. Only one IGL may be issued at any given time. Since 1999,
<strong>Mohawk Internet Technologies</strong> has held the sole IGL issued by the Commission.</li>
<li><strong>Client Provider Authorization (“CPA”)</strong>: Issued to approved entities
that want to provide interactive gaming services from the hosting facility.</li>
<li><strong>Key Person Licence (“KPL”)</strong>: Issued to at least one person who performs
managerial or operational functions. The Commission considers KPL information confidential.</li>
<li><strong>Casino Software Provider Authorization (“CSPA”)</strong>: The holder of a valid
CSPA is entitled to locate and operate interactive gaming equipment at the co-location
facility and license casino software to a third-party online gaming operator.</li>
<li><strong>Live Dealer Studio Authorization (“LDSA”)</strong>: The holder of a valid
LDSA is entitled to operate a Live Dealer Studio and conduct live dealer games.</li>
</ol>
<p>The following list of Operators and their URLs have been certified by the
Kahnawà:ke Gaming Commission. Please note that not all URLs are accessible in all
jurisdictions. For further information consult the URL’s Terms &amp; Conditions.
<em><strong> Updated September 28, 2023.</strong></em></p>
<h2>List of Interactive Permit Holders</h2>
<figure id="cspa"><table><thead><tr>
<th>CASINO SOFTWARE PROVIDER AUTHORIZATION HOLDER</th>
</tr></thead><tbody>
<tr><td>VSTechnology Limited</td></tr>
<tr><td>Relax Gaming International Limited</td></tr>
</tbody></table></figure>
<figure id="phTable"><table><thead><tr><th>OPERATOR</th><th>URL</th></tr></thead>
<tbody>{row_html}</tbody></table></figure>
</main></body></html>"""


def _unlicensed_html(rows=None):
    rows = DEFAULT_UNLICENSED_ROWS if rows is None else rows
    row_html = "".join(
        f"<tr><td>{url}</td><td>{date_text}</td></tr>" for url, date_text in rows
    )
    return f"""<!doctype html>
<html><body><main>
<h1>Identified Unlicensed URLs</h1>
<p>The Kahnawake Gaming Commission (KGC) wishes to alert the public to the existence
of unauthorized URLs falsely claiming to be licensed, affiliated, authorized, approved
or regulated by the KGC.</p>
<figure id="phTable"><table><thead><tr><th>URL</th><th>NOTICE DATE</th></tr></thead>
<tbody>{row_html}</tbody></table></figure>
</main></body></html>"""


def _land_based_html():
    return """<!doctype html>
<html><body><main>
<h1>Licensees</h1>
<p>The Commission issues Poker Room Licences under its Regulations concerning Poker
Rooms and Electronic Gaming Device Licences under its Regulations concerning
Electronic Gaming Devices to approved Land Based Gaming Facilities operating within
the Mohawk Territory of Kahnawà:ke.</p>
<p>The following is a list of all Poker Room and Electronic Gaming Device License
holders authorized to operate within the Mohawk Territory of Kahnawà:ke.</p>
<hr>
<p><strong>The Office Poker Club</strong> (Poker Room licensee)<br>
Plaza 138, Route 138, P.O. Box 2374<br>
Mohawk Territory of Kahnawà:ke, Quebec, J0L 1B0<br>
Telephone: <a href="tel:5144771744">(514) 477-1744</a><br>
Email: <a href="mailto:officepokerclubkahnawake@gmail.com">theoffice.kahnawake@gmail.com</a></p>
<hr>
<p><strong>Playground Poker Club</strong> (Poker Room licensee) /
<strong>Playground</strong> (Electronic Gaming Device licensee)<br>
Route 138, P.O. Box 2040, Mohawk Territory of Kahnawà:ke, Quebec J0L 1B0<br>
Telephone: <a href="tel:(514)%20700-0300">(514) 700-0300</a><br>
<a href="tel:(450)%20635-7653">(450) 635-7653</a> or
<a href="tel:1%20(855)%20685-7653">1 (855) 685-7653</a><br>
Email: <a href="mailto:info@playgroundpoker.ca">info@playgroundpoker.ca</a><br>
<a rel="noreferrer" href="http://www.playgroundpoker.ca/" target="_blank">www.playgroundpoker.ca</a></p>
<hr>
<p><strong>River Run Poker</strong> (Poker Room licensee)<br>
2000B Rte 138, Mohawk Territory of Kahnawà:ke, Quebec J0L 1B0<br>
Telephone: <a href="tel:(514)%20700-0300">(438) 238-3001</a><br>
Email: <a href="mailto:info@riverrunpoker.com">info@riverrunpoker.com</a></p>
</main></body></html>"""


def _logo_html():
    return """<!doctype html>
<html><body><main>
<h1>Logo Certificate Program</h1>
<p>Effective January 15, 2010, the following image is the official logo for the
Kahnawà:ke Gaming Commission:</p>
<figure class="wp-block-image"><img src="/wp-content/uploads/2023/07/kgc-logo-desktop.png" alt=""></figure>
<p>This logo is linked to a Logo Certification Program which will enable players to
verify that a site bearing the Commission’s logo is properly licensed by clicking on
the logo itself.</p>
<p>Drawing from the information in the Commission’s database, a player can confirm
whether a site has a valid permit and verify important details about the website.</p>
<figure class="wp-block-image"><img src="/wp-content/uploads/2026/12/Screenshot.png" alt=""></figure>
</main></body></html>"""


def _post(
    post_id,
    title,
    content_html,
    date_text,
    *,
    categories=None,
    tags=None,
    slug="notice",
    modified=None,
):
    date_iso = date_text
    return {
        "id": post_id,
        "date": date_iso,
        "date_gmt": date_iso,
        "modified": modified or date_iso,
        "modified_gmt": modified or date_iso,
        "slug": slug,
        "status": "publish",
        "type": "post",
        "link": f"https://gamingcommission.ca/{slug}/",
        "guid": {"rendered": f"https://gamingcommission.ca/?p={post_id}"},
        "title": {"rendered": title},
        "content": {"rendered": content_html},
        "excerpt": {"rendered": ""},
        "categories": list(categories or [4]),
        "tags": list(tags or [11]),
    }


def _base_posts():
    return [
        _post(
            2989,
            "KANOVERA LIMITED – VOLUNTARY SUSPENSION OF CLIENT PROVIDER AUTHORIZATION",
            "<p>ADVISORY NOTICE (MOHAWK TERRITORY OF KAHNAWAKE – December 10, 2026) – "
            "Pursuant to a formal request submitted to the Commission by Kanovera Limited "
            "(“Kanovera”), the Client Provider Authorization held by Kanovera was "
            "voluntarily suspended effective December 2, 2026 (the “effective date”).</p>",
            "2026-12-10T18:38:14",
            categories=[4],
            tags=[11, 17],
            slug="kanovera-limited-voluntary-suspension",
        ),
        _post(
            2375,
            "BRAZO TECH LTD. – VOLUNTARY SUSPENSION OF CLIENT PROVIDER AUTHORIZATION",
            "<p>ADVISORY NOTICE (MOHAWK TERRITORY OF KAHNAWAKE – July 14, 2025) – "
            "Pursuant to a formal request submitted to the Commission by Brazo Tech Ltd. "
            "(“Brazotech”), the Client Provider Authorization held by Brazotech was "
            "voluntarily suspended effective July 9, 2025 (the “effective date”). The "
            "following online gaming site must cease offering interactive gaming: "
            "<a href=\"https://www.brazino777.io\">https://www.brazino777.io</a>.</p>",
            "2025-07-14T18:45:00",
            categories=[4],
            tags=[11, 17],
            slug="brazo-tech-voluntary-suspension",
        ),
        _post(
            2024,
            "VIP ENTERTAINMENT TECHNOLOGIES INC. – SUSPENSION OF CLIENT PROVIDER AUTHORIZATION",
            "<p>ADVISORY NOTICE (MOHAWK TERRITORY OF KAHNAWAKE – November 14, 2024) – "
            "Pursuant to a Show Cause Notice issued to Vip Entertainment Technologies Inc., "
            "the Client Provider Authorization held by VIP was suspended effective "
            "November 13, 2024. The following site must cease: "
            "<a href=\"https://www.vipbets.com\">https://www.vipbets.com</a></p>",
            "2024-11-14T17:00:00",
            categories=[1],
            tags=[11],
            slug="vip-entertainment-suspension",
        ),
        _post(
            2979,
            "UNLICENSED ONLINE GAMING SITE OPERATED BY NUSABET",
            "<p>ADVISORY NOTICE (MOHAWK TERRITORY OF KAHNAWAKE – December 9, 2026) "
            "Take notice that the following online gaming site operated as NUSABET is "
            "without proper authority: <a href=\"https://www.nusabet.com\">https://www.nusabet.com</a>. "
            "This site is not authorized, licensed, or regulated by the Commission.</p>"
            "<p><a href=\"/wp-content/uploads/2026/12/Advisory-Notice-NUSABET-Dec-9-2026.pdf\">"
            "PDF notice</a></p>",
            "2026-12-09T20:17:27",
            categories=[4],
            tags=[11],
            slug="unlicensed-nusabet",
        ),
        _post(
            388,
            "RIVER RUN POKER RECEIVES LICENSE FOR POKER ROOM",
            "<p>(MOHAWK TERRITORY OF KAHNAWÀ:KE – June 29, 2023) — The Commission wishes "
            "to advise that River Run Poker completed the licensing process and was issued "
            "a Poker Room License authorizing River Run Poker to operate a poker room.</p>",
            "2023-06-29T19:31:00",
            categories=[5],
            tags=[11],
            slug="river-run-poker-license",
        ),
        _post(
            1690,
            "RIVER RUN POKER APPROVED FOR TEMPORARY CLOSURE",
            "<p>(MOHAWK TERRITORY OF KAHNAWÀ:KE – January 31, 2024) — The Commission "
            "approved a Request for Temporary Closure submitted by River Run Poker. As a "
            "result, River Run Poker is not permitted to operate unless and until the "
            "Poker Room Licence is fully reinstated.</p>",
            "2024-02-02T19:27:00",
            categories=[5],
            tags=[11],
            slug="river-run-temporary-closure",
        ),
        _post(
            320,
            "RAFFLE REGULATIONS—REMINDER TO THE COMMUNITY",
            "<p>The KGC wishes to remind the Community that the Raffle Regulations provide "
            "rules for raffles within the Territory.</p>",
            "2023-07-05T18:00:00",
            categories=[5],
            tags=[11],
            slug="raffle-regulations",
        ),
        _post(
            755,
            "2022 Dispute Resolution Summary",
            "<p>The Commission has issued its 2022 Dispute Resolution Summary.</p>",
            "2023-02-01T18:00:00",
            categories=[4],
            tags=[11],
            slug="2022-dispute-resolution-summary",
        ),
        _post(
            427,
            "APPOINTMENT OF COMMISSIONER",
            "<p>The Commission wishes to announce that a new Commissioner was appointed.</p>",
            "2022-06-01T18:00:00",
            categories=[5],
            tags=[12],
            slug="appointment-of-commissioner",
        ),
        _post(
            862,
            "Kahnawà:ke and Jersey Regulators Sign Mutual Cooperation Agreement",
            "<p>The KGC and the Jersey Gambling Commission signed a Memorandum of "
            "Understanding to cooperate on gambling regulation.</p>",
            "2015-09-01T18:00:00",
            categories=[4],
            tags=[13],
            slug="jersey-agreement",
        ),
        _post(
            825,
            "Steven William Strongberry",
            "<p>Take notice that an individual using the name “Steven William Strongberry” "
            "and associated companies are not now and have never been licensed by the "
            "Commission. Any claims to the contrary are false.</p>",
            "2018-10-18T18:00:00",
            categories=[4],
            tags=[11],
            slug="steven-william-strongberry",
        ),
    ]


def _base_categories():
    return [
        {"id": 1, "name": "Uncategorized", "slug": "uncategorized", "count": 1},
        {"id": 4, "name": "Interactive Gaming", "slug": "interactive-gaming", "count": 6},
        {"id": 5, "name": "Land Based Gaming", "slug": "land-based-gaming", "count": 4},
        {"id": 15, "name": "Announcements", "slug": "announcements", "count": 0},
    ]


def _base_tags():
    return [
        {"id": 11, "name": "Advisory Notice", "slug": "advisory-notice", "count": 8},
        {"id": 12, "name": "Immediate Release", "slug": "immediate-release", "count": 1},
        {"id": 13, "name": "Press Release", "slug": "press-release", "count": 1},
        {"id": 17, "name": "Licensing", "slug": "licensing", "count": 2},
    ]


def _base_pages_metadata():
    return [
        {
            "id": 232,
            "slug": "permit-holders",
            "date": "2023-08-07T18:24:42",
            "modified": "2026-12-18T19:15:12",
            "link": PERMIT_HOLDERS_URL,
            "title": {"rendered": "Permit Holders"},
        },
        {
            "id": 3000,
            "slug": "unlicensed-urls",
            "date": "2026-12-18T19:04:13",
            "modified": "2026-12-21T18:31:47",
            "link": UNLICENSED_URLS_URL,
            "title": {"rendered": "Identified Unlicensed URLs"},
        },
        {
            "id": 324,
            "slug": "licensees",
            "date": "2023-08-10T19:57:43",
            "modified": "2026-12-08T19:43:50",
            "link": LAND_BASED_LICENSEES_URL,
            "title": {"rendered": "Licensees"},
        },
        {
            "id": 222,
            "slug": "logo-certificate-program",
            "date": "2023-08-07T18:24:42",
            "modified": "2026-12-21T18:29:35",
            "link": LOGO_CERTIFICATE_PROGRAM_URL,
            "title": {"rendered": "Logo Certificate Program"},
        },
    ]


def _base_payload():
    posts = _base_posts()
    return {
        "source_url": PERMIT_HOLDERS_URL,
        "pages": {
            "permit_holders": {"url": PERMIT_HOLDERS_URL, "html": _permit_html()},
            "unlicensed_urls": {"url": UNLICENSED_URLS_URL, "html": _unlicensed_html()},
            "land_based_licensees": {
                "url": LAND_BASED_LICENSEES_URL,
                "html": _land_based_html(),
            },
            "logo_certificate_program": {
                "url": LOGO_CERTIFICATE_PROGRAM_URL,
                "html": _logo_html(),
            },
        },
        "wp_posts": posts,
        "wp_categories": _base_categories(),
        "wp_tags": _base_tags(),
        "wp_pages": _base_pages_metadata(),
        "wp_posts_meta": {
            "api_url": WP_API_BASE + "/posts",
            "total_pages": 1,
            "total": len(posts),
        },
    }


class KahnawakeRegisterParsingTests(unittest.TestCase):
    def test_parse_permit_holders_preserves_categories_tables_and_rows(self):
        parsed = parse_permit_holders_page(_permit_html())
        self.assertEqual(parsed["title"], "Permit Holders")
        self.assertEqual(parsed["source_updated_text"], "September 28, 2023")
        self.assertEqual(parsed["source_updated_date"], "2023-09-28")
        self.assertEqual(parsed["stated_licence_category_count"], 4)
        self.assertIn(
            "licence_category_count_mismatch:stated=4:listed=5",
            parsed["warnings"],
        )
        self.assertEqual(
            [item["code"] for item in parsed["licence_categories"]],
            ["IGL", "CPA", "KPL", "CSPA", "LDSA"],
        )
        self.assertEqual(
            parsed["licence_categories"][0]["name"], "Interactive Gaming Licence"
        )
        self.assertIn("confidential", parsed["licence_categories"][2]["description"])

        self.assertEqual(len(parsed["igl_holders"]), 1)
        igl = parsed["igl_holders"][0]
        self.assertEqual(igl["operator_name"], "Mohawk Internet Technologies")
        self.assertEqual(igl["licence_category"], "IGL")
        self.assertEqual(igl["source_basis"], "licence_category_description")
        self.assertTrue(igl["holder_id"].startswith("igl-"))
        self.assertIn("Since 1999", igl["raw_evidence"])

        self.assertEqual(
            [h["operator_name"] for h in parsed["cspa_holders"]],
            ["VSTechnology Limited", "Relax Gaming International Limited"],
        )
        self.assertEqual(
            [h["licence_category"] for h in parsed["cspa_holders"]],
            ["CSPA", "CSPA"],
        )

        rows = parsed["cpa_rows"]
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0]["operator_name"], "3-102-936774 SRL")
        self.assertIsNone(rows[0]["normalized_url"])
        self.assertEqual(rows[0]["ignored_empty_anchors"], [])
        self.assertEqual(rows[1]["operator_name"], "Aveazure SRL")
        self.assertEqual(rows[1]["domain"], "slotsmines.com")
        self.assertEqual(rows[1]["path"], "")
        self.assertEqual(
            rows[1]["ignored_empty_anchors"],
            ["http://gamingcommission.ca/interactiveURL.htm"],
        )
        # Display text and href differences are both preserved.
        self.assertEqual(rows[2]["display_url"], "https://www.gamingclub.com")
        self.assertEqual(rows[2]["href"], "https://www.gamingclub.com/")
        self.assertEqual(rows[2]["domain"], "gamingclub.com")
        self.assertEqual(rows[2]["path"], "/")
        # Locale paths keep separate rows while sharing one matching domain.
        self.assertEqual(rows[6]["domain"], "locale.example")
        self.assertEqual(rows[6]["path"], "/en")
        self.assertEqual(rows[7]["path"], "/fr")
        self.assertEqual(rows[6]["holder_id"], rows[7]["holder_id"])
        self.assertTrue(rows[1]["holder_id"].startswith("cpa-"))
        self.assertEqual(rows[3]["operator_name"], "Baytree Interactive Limited")

    def test_parse_permit_holders_normalizes_stated_count_and_holder_ids(self):
        parsed = parse_permit_holders_page(_permit_html(stated="five"))
        self.assertEqual(parsed["stated_licence_category_count"], 5)
        self.assertNotIn(
            "licence_category_count_mismatch:stated=5:listed=5",
            parsed["warnings"],
        )
        again = parse_permit_holders_page(_permit_html(stated="5"))
        self.assertEqual(parsed["cpa_rows"], again["cpa_rows"])

    def test_parse_permit_holders_rejects_missing_or_empty_structure(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_permit_holders_page("<html><body><main><h1>Permit Holders</h1></main></body></html>")
        self.assertIn("empty_licence_categories", str(ctx.exception))

        html = _permit_html()
        no_cspa = html.replace("CASINO SOFTWARE PROVIDER AUTHORIZATION HOLDER", "OTHER")
        with self.assertRaises(ValidationError) as ctx:
            parse_permit_holders_page(no_cspa)
        self.assertIn("missing_table:cspa", str(ctx.exception))

        no_cpa = html.replace("<th>OPERATOR</th><th>URL</th>", "<th>OTHER</th><th>VALUE</th>")
        with self.assertRaises(ValidationError) as ctx:
            parse_permit_holders_page(no_cpa)
        self.assertIn("missing_table:cpa", str(ctx.exception))

        empty_cpa = html.replace(
            "<tbody>" + "".join(
                f"<tr><td>{operator}</td><td>{url_cell}</td></tr>"
                for operator, url_cell in DEFAULT_CPA_ROWS
            ) + "</tbody>",
            "<tbody></tbody>",
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_permit_holders_page(empty_cpa)
        self.assertIn("empty_table:cpa", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_permit_holders_page("<html><body><main></main></body></html>")
        self.assertIn("missing_title:permit_holders", str(ctx.exception))

    def test_parse_unlicensed_urls_page(self):
        parsed = parse_unlicensed_urls_page(_unlicensed_html())
        self.assertEqual(parsed["title"], "Identified Unlicensed URLs")
        rows = parsed["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["url"], "https://www.nusabet.com")
        self.assertEqual(rows[0]["domain"], "nusabet.com")
        self.assertEqual(rows[0]["host"], "www.nusabet.com")
        self.assertEqual(rows[0]["notice_date_text"], "December 9, 2026")
        self.assertEqual(rows[0]["notice_date"], "2026-12-09")
        self.assertEqual(rows[1]["domain"], "orionstake.com")
        self.assertEqual(rows[1]["notice_date"], "2024-11-06")

        with self.assertRaises(ValidationError) as ctx:
            parse_unlicensed_urls_page(
                "<html><body><main><h1>Identified Unlicensed URLs</h1></main></body></html>"
            )
        self.assertIn("missing_table:unlicensed_urls", str(ctx.exception))

        bad = _unlicensed_html([("", "December 9, 2026")])
        with self.assertRaises(ValidationError) as ctx:
            parse_unlicensed_urls_page(bad)
        self.assertIn("empty_url:unlicensed_urls:1", str(ctx.exception))

    def test_parse_land_based_licensees_preserves_contacts_and_licences(self):
        parsed = parse_land_based_licensees_page(_land_based_html())
        self.assertEqual(parsed["title"], "Licensees")
        facilities = parsed["licensees"]
        self.assertEqual(len(facilities), 3)
        office, playground, river = facilities

        self.assertEqual(office["facility_name"], "The Office Poker Club")
        self.assertEqual(
            [(c["name"], c["licence_type"]) for c in office["licences"]],
            [("The Office Poker Club", "poker_room")],
        )
        self.assertEqual(office["email_addresses"], ["theoffice.kahnawake@gmail.com"])
        self.assertEqual(
            office["email_links"][0]["href"],
            "mailto:officepokerclubkahnawake@gmail.com",
        )
        self.assertEqual(
            office["email_links"][0]["display"], "theoffice.kahnawake@gmail.com"
        )
        self.assertIn("Plaza 138", office["address"])
        self.assertEqual(office["telephone_numbers"], ["(514) 477-1744"])

        self.assertEqual(
            playground["facility_name"], "Playground Poker Club / Playground"
        )
        self.assertEqual(
            [c["licence_type"] for c in playground["licences"]],
            ["poker_room", "electronic_gaming_device"],
        )
        self.assertEqual(len(playground["telephone_numbers"]), 3)
        self.assertEqual(
            playground["website_domains"], ["playgroundpoker.ca"]
        )
        self.assertEqual(
            playground["websites"][0]["href"],
            "http://www.playgroundpoker.ca/",
        )
        self.assertEqual(playground["websites"][0]["domain"], "playgroundpoker.ca")

        # Visible number differs from the source tel: href; both are preserved.
        self.assertEqual(river["telephone_numbers"], ["(438) 238-3001"])
        self.assertEqual(river["telephone_links"][0]["href"], "tel:(514)%20700-0300")
        self.assertEqual(river["email_addresses"], ["info@riverrunpoker.com"])
        self.assertEqual(
            [c["licence_type"] for c in river["licences"]], ["poker_room"]
        )

        with self.assertRaises(ValidationError) as ctx:
            parse_land_based_licensees_page(
                "<html><body><main><h1>Licensees</h1></main></body></html>"
            )
        self.assertIn("empty_table:land_based_licensees", str(ctx.exception))

    def test_parse_logo_certificate_program_page(self):
        parsed = parse_logo_certificate_program_page(_logo_html())
        self.assertEqual(parsed["title"], "Logo Certificate Program")
        self.assertEqual(parsed["effective_date_text"], "January 15, 2010")
        self.assertEqual(parsed["effective_date"], "2010-01-15")
        self.assertEqual(len(parsed["images"]), 2)
        self.assertIn(
            "https://gamingcommission.ca/wp-content/uploads/2023/07/kgc-logo-desktop.png",
            parsed["images"],
        )
        self.assertIsNone(parsed["certificate_lookup_endpoint"])
        self.assertIn("does not publish a structured list", parsed["note"])

        with self.assertRaises(ValidationError) as ctx:
            parse_logo_certificate_program_page(
                "<html><body><main><p>No title</p></main></body></html>"
            )
        self.assertIn("missing_title:logo_certificate_program", str(ctx.exception))


class KahnawakeNoticeTests(unittest.TestCase):
    def test_parse_notice_preserves_metadata_content_links_and_domains(self):
        post = _base_posts()[3]
        categories = {item["id"]: item for item in _base_categories()}
        tags = {item["id"]: item for item in _base_tags()}
        notice = parse_kahnawake_notice(
            post, categories_by_id=categories, tags_by_id=tags
        )
        self.assertEqual(notice["notice_id"], "wp-post-2979")
        self.assertEqual(
            notice["title"], "UNLICENSED ONLINE GAMING SITE OPERATED BY NUSABET"
        )
        self.assertEqual(notice["published_date"], "2026-12-09")
        self.assertEqual(notice["categories"], [4])
        self.assertEqual(notice["category_names"], ["Interactive Gaming"])
        self.assertEqual(notice["tag_names"], ["Advisory Notice"])
        self.assertEqual(notice["notice_type"], "unlicensed_alert")
        self.assertIn("<p>", notice["body_html"])
        self.assertIn("not authorized, licensed, or regulated", notice["body_text"])
        self.assertEqual(notice["referenced_domains"], ["nusabet.com"])
        self.assertEqual(
            [item["kind"] for item in notice["links"]], ["external", "pdf"]
        )
        self.assertEqual(
            notice["pdf_links"],
            [
                "https://gamingcommission.ca/wp-content/uploads/2026/12/"
                "Advisory-Notice-NUSABET-Dec-9-2026.pdf"
            ],
        )
        self.assertEqual(notice["matched_holders"] if "matched_holders" in notice else [], [])
        self.assertIsNone(notice["effective_date"])

    def test_parse_notice_preserves_miscategorised_permit_notice(self):
        post = _base_posts()[2]
        notice = parse_kahnawake_notice(post)
        self.assertEqual(notice["categories"], [1])
        self.assertEqual(notice["notice_type"], "permit_action")
        self.assertEqual(notice["permit_action"], "suspension")
        self.assertEqual(notice["permit_scope"], "interactive")
        self.assertEqual(notice["effective_date"], "2024-11-13")
        self.assertEqual(notice["effective_date_text"], "November 13, 2024")
        self.assertFalse(notice["effective_immediately"])
        self.assertEqual(notice["referenced_domains"], ["vipbets.com"])

    def test_permit_action_classification_uses_title_priority(self):
        cases = [
            (
                "VIP POKER ENTERPRISES LICENCE SUSPENDED",
                "The Commission decided to issue a Notice of Immediate Suspension. "
                "Show Cause as to why the licence should not be revoked.",
                "suspension",
                "land_based",
            ),
            (
                "MAGIC PALACE: EGD LICENCE INVALIDATED",
                "The MCK had terminated its contractual agreement with Magic Palace. "
                "The EGD Operator's Licence is invalid.",
                "invalidation",
                "land_based",
            ),
            (
                "RIVER RUN POKER APPROVED FOR TEMPORARY CLOSURE",
                "The licensee is not permitted to operate unless and until the Poker "
                "Room Licence is fully reinstated.",
                "temporary_closure_approved",
                "land_based",
            ),
            (
                "SNAKE’S POKER DECLARED DORMANT",
                "The licensee is not permitted to operate unless reinstated.",
                "declared_dormant",
                "land_based",
            ),
            (
                "KANOVERA LIMITED – VOLUNTARY SUSPENSION OF CLIENT PROVIDER AUTHORIZATION",
                "The Client Provider Authorization was voluntarily suspended effective "
                "December 2, 2026.",
                "voluntary_suspension",
                "interactive",
            ),
            (
                "AUTHORIZATIONS VOLUNTARILY TERMINATED",
                "Salmon River Technologies Limited and Lynton Limited have both "
                "voluntarily terminated their Client Provider Authorizations.",
                "voluntary_termination",
                "interactive",
            ),
            (
                "DECISION TO REFUSE PERMIT",
                "The Commission decided Mr. Example was unsuitable to be licensed as "
                "a Key Person.",
                "refusal",
                "key_person",
            ),
            (
                "VIP POKER ENTERPRISES LICENCE REINSTATED",
                "Effective October 1, 2014, VIP's Poker Room Licence has been reinstated.",
                "reinstatement",
                "land_based",
            ),
        ]
        for title, body, action, scope in cases:
            with self.subTest(title=title):
                info = kahnawake_register._classify_permit_action(title, body)
                self.assertIsNotNone(info)
                self.assertEqual(info["permit_action"], action)
                self.assertEqual(info["permit_scope"], scope)
        self.assertIsNone(kahnawake_register._classify_permit_action(
            "NEW FEE STRUCTURE FOR LICENSED DOMAINS",
            "The fee structure is based on the number of domains under a Client "
            "Provider Authorization.",
        ))
        self.assertIsNone(kahnawake_register._classify_permit_action(
            "APPLICATION FOR POKER ROOM LICENSE",
            "The Commission will receive applications for a Poker Room Licence.",
        ))

    def test_effective_date_extraction_formats(self):
        cases = [
            (
                "Voluntary suspension",
                "The Client Provider Authorization was voluntarily suspended effective "
                "July 9, 2025 (the “effective date”).",
                "2025-07-09",
            ),
            (
                "Termination",
                "The authorization was terminated effective 31 December, 2016 "
                "(the “effective date”).",
                "2016-12-31",
            ),
            (
                "Multi-entity termination",
                "The voluntary terminations were effective at 12:00 (noon) EST on "
                "September 1, 2016 (the “effective date”).",
                "2016-09-01",
            ),
            (
                "Suspension effective on",
                "The suspension of the licence was effective on June 12, 2014.",
                "2014-06-12",
            ),
            (
                "Date before effective date phrase",
                "The licence ended on 5 July 2023 (the effective date).",
                "2023-07-05",
            ),
        ]
        for title, body, expected in cases:
            with self.subTest(title=title):
                date_value, text, immediate = kahnawake_register._extract_effective_date(
                    title, body
                )
                self.assertEqual(date_value, expected)
                self.assertTrue(text)
                self.assertFalse(immediate)
        date_value, text, immediate = kahnawake_register._extract_effective_date(
            "Invalidation", "The EGD licence is invalid, effective immediately."
        )
        self.assertIsNone(date_value)
        self.assertIsNone(text)
        self.assertTrue(immediate)
        self.assertEqual(
            kahnawake_register._extract_effective_date("No date", "No date here."),
            (None, None, False),
        )

    def test_notice_type_classification(self):
        cases = [
            (
                "2022 Dispute Resolution Summary",
                "<p>Summary of disputes.</p>",
                "summary_report",
            ),
            (
                "APPOINTMENT OF COMMISSIONER",
                "<p>The Commission announces an appointment.</p>",
                "appointment",
            ),
            (
                "FRAUDULENT USE OF KGC LOGO AND CERTIFICATE",
                "<p>The KGC does not license or regulate Cyber-Bets.</p>",
                "unlicensed_alert",
            ),
            (
                "RAFFLE REGULATIONS—REMINDER TO THE COMMUNITY",
                "<p>The Raffle Regulations apply.</p>",
                "regulatory_update",
            ),
            (
                "Kahnawà:ke and Jersey Regulators Sign Mutual Cooperation Agreement",
                "<p>The regulators signed a Memorandum of Understanding.</p>",
                "announcement",
            ),
            (
                "UNAUTHORIZED AND FALSE FACEBOOK ADVERTISEMENTS TARGET PLAYGROUND",
                "<p>Ads falsely indicate Playground offers online gaming. Playground is "
                "not licensed under the Regulations concerning Interactive Gaming.</p>",
                "unlicensed_alert",
            ),
        ]
        for index, (title, html, expected) in enumerate(cases):
            with self.subTest(title=title):
                notice = parse_kahnawake_notice(
                    _post(100 + index, title, html, "2024-01-01T00:00:00")
                )
                self.assertEqual(notice["notice_type"], expected)

    def test_parse_notice_rejects_missing_identifiers(self):
        post = _post(1, "Title", "<p>Body</p>", "2024-01-01T00:00:00")
        post.pop("id")
        with self.assertRaises(ValidationError) as ctx:
            parse_kahnawake_notice(post)
        self.assertIn("invalid_post:id", str(ctx.exception))
        post = _post(2, "", "<p>Body</p>", "2024-01-01T00:00:00")
        with self.assertRaises(ValidationError) as ctx:
            parse_kahnawake_notice(post)
        self.assertIn("empty_notice_title:2", str(ctx.exception))
        post = _post(3, "Title", "", "2024-01-01T00:00:00")
        with self.assertRaises(ValidationError) as ctx:
            parse_kahnawake_notice(post)
        self.assertIn("empty_notice_body:3", str(ctx.exception))


class KahnawakeMatchingAndHashTests(unittest.TestCase):
    def _index(self):
        return parse_kahnawake_register_payload(_base_payload())

    def test_build_index_joins_holders_tables_notices_and_conflicts(self):
        index = self._index()
        self.assertEqual(index["schema"], "kahnawake_register/1")
        self.assertEqual(index["source_id"], "kahnawake_kgc")
        self.assertEqual(index["source_code"], "KH")
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        counts = index["counts"]
        self.assertEqual(counts["licence_categories"], 5)
        self.assertEqual(counts["igl_holders"], 1)
        self.assertEqual(counts["cspa_holders"], 2)
        self.assertEqual(counts["cpa_rows"], 8)
        self.assertEqual(counts["cpa_licensees"], 6)
        self.assertEqual(counts["licensees"], 9)
        self.assertEqual(counts["certified_urls"], 5)
        self.assertEqual(counts["certified_domains"], 4)
        self.assertEqual(counts["cpa_licensees_without_url"], 3)
        self.assertEqual(counts["land_based_licensees"], 3)
        self.assertEqual(counts["land_based_licences"], 4)
        self.assertEqual(counts["unlicensed_urls"], 2)
        self.assertEqual(counts["notices"], 11)
        self.assertEqual(counts["permit_action_notices"], 5)
        self.assertEqual(counts["interactive_permit_action_notices"], 3)
        self.assertEqual(counts["unlicensed_alert_notices"], 2)
        self.assertEqual(counts["matched_notices"], 5)
        self.assertEqual(counts["notices_with_conflicts"], 3)
        self.assertEqual(counts["matched_permit_holders"], 2)
        self.assertEqual(counts["permit_holder_status_conflicts"], 2)
        self.assertEqual(counts["matched_land_based_licensees"], 1)
        self.assertEqual(counts["land_based_status_conflicts"], 1)
        self.assertEqual(counts["unlicensed_url_conflicts"], 0)
        self.assertIn(
            "licence_category_count_mismatch:stated=4:listed=5",
            index["warnings"],
        )
        self.assertIn(
            "register_stated_update_older_than_wordpress_modified:2023-09-28->2026-12-18",
            index["warnings"],
        )
        self.assertEqual(
            index["permit_register"]["wordpress_modified_at"],
            "2026-12-18T19:15:12",
        )

        by_category = {}
        for holder in index["licensees"]:
            by_category.setdefault(holder["licence_category"], []).append(holder)
        self.assertEqual(
            [h["operator_name"] for h in by_category["IGL"]],
            ["Mohawk Internet Technologies"],
        )
        self.assertEqual(
            [h["operator_name"] for h in by_category["CSPA"]],
            ["VSTechnology Limited", "Relax Gaming International Limited"],
        )
        self.assertEqual(len(by_category["CPA"]), 6)
        baytree = next(
            h for h in by_category["CPA"] if h["operator_name"] == "Baytree Interactive Limited"
        )
        self.assertEqual(baytree["row_indexes"], [3, 4])
        self.assertEqual(baytree["domains"], ["gamingclub.com", "rubyfortune.com"])
        self.assertEqual(len(baytree["urls"]), 2)
        locale = next(
            h for h in by_category["CPA"] if h["operator_name"] == "Locale Gaming SRL"
        )
        self.assertEqual(locale["row_indexes"], [7, 8])
        self.assertEqual(locale["domains"], ["locale.example"])
        self.assertEqual([u["path"] for u in locale["urls"]], ["/en", "/fr"])

        brazo = next(
            h for h in index["licensees"] if h["operator_name"] == "Brazo Tech Ltd."
        )
        self.assertTrue(brazo["permit_status_conflict"])
        self.assertEqual(brazo["permit_status"], "listed")
        self.assertFalse(brazo["register_status_overridden"])
        self.assertEqual(brazo["effective_status_from_notices"], "suspended")
        self.assertEqual(len(brazo["permit_notices"]), 1)
        self.assertEqual(brazo["latest_permit_notice"]["wordpress_id"], 2375)
        self.assertTrue(brazo["review_required"])
        kanovera = next(
            h for h in index["licensees"] if h["operator_name"] == "Kanovera Limited"
        )
        self.assertTrue(kanovera["permit_status_conflict"])
        self.assertEqual(kanovera["latest_permit_notice"]["effective_date"], "2026-12-02")
        self.assertEqual(kanovera["latest_permit_notice"]["permit_action"], "voluntary_suspension")
        # VIP is not in the current register, so no holder match or conflict.
        vip = next(n for n in index["notices"] if n["wordpress_id"] == 2024)
        self.assertEqual(vip["match_status"], "unmatched")
        self.assertEqual(vip["matched_holders"], [])
        self.assertFalse(vip["review_required"])
        self.assertFalse(vip["register_status_overridden"])

        river = next(
            f for f in index["land_based_licensees"] if f["facility_name"] == "River Run Poker"
        )
        self.assertTrue(river["permit_status_conflict"])
        self.assertEqual(river["effective_status_from_notices"], "temporary_closure")
        self.assertFalse(river["register_status_overridden"])
        self.assertEqual(len(river["permit_notices"]), 2)
        self.assertEqual(river["permit_notices"][-1]["wordpress_id"], 1690)
        issuance = next(n for n in index["notices"] if n["wordpress_id"] == 388)
        closure = next(n for n in index["notices"] if n["wordpress_id"] == 1690)
        self.assertEqual(issuance["match_status"], "matched")
        self.assertFalse(issuance["review_required"])
        self.assertEqual(issuance["matched_land_based_facility_indexes"], [3])
        self.assertEqual(closure["match_status"], "matched_with_conflicts")
        self.assertTrue(closure["review_required"])
        self.assertEqual(closure["permit_action"], "temporary_closure_approved")
        self.assertTrue(
            closure["matched_land_based_facilities"][0]["register_status_conflict"]
        )

        nusabet_notice = next(n for n in index["notices"] if n["wordpress_id"] == 2979)
        self.assertEqual(nusabet_notice["match_status"], "matched")
        self.assertEqual(nusabet_notice["matched_unlicensed_domains"], ["nusabet.com"])
        self.assertEqual(nusabet_notice["matched_unlicensed_url_row_indexes"], [1])
        self.assertEqual(nusabet_notice["pdf_links"], [
            "https://gamingcommission.ca/wp-content/uploads/2026/12/"
            "Advisory-Notice-NUSABET-Dec-9-2026.pdf"
        ])
        self.assertFalse(nusabet_notice["review_required"])

        self.assertEqual(index["notices"][0]["wordpress_id"], 2989)
        self.assertEqual(index["unlicensed_urls"][0]["notice_date"], "2026-12-09")
        # Land-based website domains are not mixed into certified domains.
        self.assertEqual(locale["domains"], ["locale.example"])
        self.assertNotIn("playgroundpoker.ca", {
            d for row in index["cpa_rows"] for d in [row.get("domain")] if d
        })
        self.assertTrue(validate_kahnawake_register(index) == [])

    def test_domain_matching_and_unlicensed_conflict(self):
        payload = _base_payload()
        payload["wp_posts"].append(
            _post(
                3001,
                "NOTICE ABOUT A CERTIFIED DOMAIN",
                "<p>Visit <a href=\"https://www.rubyfortune.com/\">the site</a> for "
                "further details.</p>",
                "2026-12-11T00:00:00",
                categories=[15],
                slug="certified-domain-notice",
            )
        )
        payload["pages"]["unlicensed_urls"]["html"] = _unlicensed_html([
            ("https://www.rubyfortune.com", "December 11, 2026"),
            ("https://orionstake.com", "November 6, 2024"),
        ])
        index = build_kahnawake_index(parse_kahnawake_source_payload(payload))
        notice = next(n for n in index["notices"] if n["wordpress_id"] == 3001)
        self.assertEqual(notice["match_status"], "matched")
        holder_match = notice["matched_holders"][0]
        self.assertEqual(holder_match["operator_name"], "Baytree Interactive Limited")
        self.assertIn("domain", holder_match["match_basis"])
        self.assertEqual(
            notice["matched_certified_domains"][0]["domain"], "rubyfortune.com"
        )
        row = index["unlicensed_urls"][0]
        self.assertTrue(row["currently_certified"])
        self.assertTrue(row["review_required"])
        self.assertEqual(
            row["matched_certified_domains"][0]["operator_name"],
            "Baytree Interactive Limited",
        )
        self.assertEqual(index["counts"]["unlicensed_url_conflicts"], 1)
        self.assertFalse(row["register_status_overridden"])
        validate_kahnawake_register(index)

    def test_reinstatement_supersedes_suspension_without_conflict(self):
        payload = _base_payload()
        payload["wp_posts"].append(
            _post(
                2998,
                "BRAZO TECH LTD. – REINSTATEMENT OF CLIENT PROVIDER AUTHORIZATION",
                "<p>ADVISORY NOTICE (MOHAWK TERRITORY OF KAHNAWAKE – January 5, 2026) – "
                "The Client Provider Authorization held by Brazo Tech Ltd. was reinstated "
                "effective January 1, 2026.</p>",
                "2026-01-05T18:00:00",
                categories=[4],
                tags=[11],
                slug="brazo-reinstatement",
            )
        )
        index = build_kahnawake_index(parse_kahnawake_source_payload(payload))
        brazo = next(
            h for h in index["licensees"] if h["operator_name"] == "Brazo Tech Ltd."
        )
        self.assertFalse(brazo["permit_status_conflict"])
        self.assertEqual(brazo["effective_status_from_notices"], "reinstated")
        self.assertEqual(brazo["latest_permit_notice"]["wordpress_id"], 2998)
        self.assertEqual(index["counts"]["permit_holder_status_conflicts"], 1)
        reinstatement = next(n for n in index["notices"] if n["wordpress_id"] == 2998)
        self.assertEqual(reinstatement["match_status"], "matched")
        self.assertFalse(reinstatement["review_required"])
        self.assertEqual(reinstatement["effective_date"], "2026-01-01")
        old_suspension = next(n for n in index["notices"] if n["wordpress_id"] == 2375)
        self.assertEqual(old_suspension["match_status"], "matched")
        self.assertFalse(old_suspension["review_required"])
        validate_kahnawake_register(index)

    def test_content_hash_is_canonical_and_component_scoped(self):
        payload = _base_payload()
        source = parse_kahnawake_source_payload(payload)
        first_hash, components = compute_kahnawake_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {
            "documents",
            "permit_holders",
            "unlicensed_urls",
            "land_based",
            "logo_certificate_program",
            "notices",
            "wordpress_metadata",
        })

        reordered = _base_payload()
        reordered["wp_posts"] = list(reversed(reordered["wp_posts"]))
        reordered["pages"]["permit_holders"]["html"] += "\n<!-- cosmetic wrapper -->"
        reordered["pages"]["permit_holders"]["sha256"] = "f" * 64
        reordered["pages"]["permit_holders"]["url"] = "https://example.com/conditional"
        second_hash, second_components = compute_kahnawake_content_hash(
            parse_kahnawake_source_payload(reordered)
        )
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        changed_permit = _base_payload()
        changed_permit["pages"]["permit_holders"]["html"] = _permit_html([
            *DEFAULT_CPA_ROWS,
            (
                "New Operator Ltd.",
                '<a href="https://new.example/">https://new.example/</a>',
            ),
        ])
        third_hash, third_components = compute_kahnawake_content_hash(
            parse_kahnawake_source_payload(changed_permit)
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(third_components["permit_holders"], components["permit_holders"])
        self.assertEqual(third_components["notices"], components["notices"])

        changed_post = _base_payload()
        changed_post["wp_posts"][0]["content"]["rendered"] += "<p>Updated wording.</p>"
        fourth_hash, fourth_components = compute_kahnawake_content_hash(
            parse_kahnawake_source_payload(changed_post)
        )
        self.assertNotEqual(fourth_hash, first_hash)
        self.assertNotEqual(fourth_components["notices"], components["notices"])
        self.assertEqual(fourth_components["permit_holders"], components["permit_holders"])

    def test_source_parse_optional_pages_missing_warns(self):
        payload = _base_payload()
        for kind in ("unlicensed_urls", "land_based_licensees", "logo_certificate_program"):
            payload["pages"].pop(kind)
        source = parse_kahnawake_source_payload(payload)
        self.assertIn("optional_page_missing:unlicensed_urls", source["warnings"])
        self.assertIn("optional_page_missing:land_based_licensees", source["warnings"])
        self.assertIn("optional_page_missing:logo_certificate_program", source["warnings"])
        index = build_kahnawake_index(source)
        self.assertEqual(index["counts"]["unlicensed_urls"], 0)
        self.assertEqual(index["counts"]["land_based_licensees"], 0)
        self.assertFalse(index["tables"]["unlicensed_urls"]["present"])
        self.assertFalse(index["tables"]["land_based_licensees"]["present"])
        self.assertFalse(index["tables"]["logo_certificate_program"]["present"])
        validate_kahnawake_register(index)


class KahnawakeValidationTests(unittest.TestCase):
    def _index(self):
        return parse_kahnawake_register_payload(_base_payload())

    def test_validate_rejects_corrupt_index(self):
        index = self._index()
        index["counts"]["cpa_rows"] = 999
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("count_mismatch:cpa_rows", str(ctx.exception))

        index = self._index()
        index["licensees"][0]["register_status_overridden"] = True
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("invalid_register_status_overridden", str(ctx.exception))

        index = self._index()
        index["notices"][0]["notice_type"] = "unknown"
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("invalid_notice_type", str(ctx.exception))

        index = self._index()
        index["notices"][0]["matched_holders"] = [{
            "holder_id": "cpa-missing",
            "operator_name": "Missing",
            "licence_category": "CPA",
            "register_status_overridden": False,
        }]
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("missing_holder_reference", str(ctx.exception))

        index = self._index()
        index["notices"][0]["register_status_overridden"] = True
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("invalid_register_status_overridden", str(ctx.exception))

        index = self._index()
        index["cpa_rows"][0]["domain"] = "orphan.example"
        index["cpa_rows"][0]["normalized_url"] = "https://orphan.example/"
        index["cpa_rows"][0]["display_url"] = "https://orphan.example/"
        index["cpa_rows"][0]["href"] = "https://orphan.example/"
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("domain_mismatch", str(ctx.exception))

        index = self._index()
        index["tables"]["permit_holders"]["present"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("missing_required_page:permit_holders", str(ctx.exception))

    def test_validate_rejects_duplicate_holder_and_bad_row_indexes(self):
        index = self._index()
        index["licensees"].append(copy.deepcopy(index["licensees"][0]))
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("duplicate_identifier:licensees", str(ctx.exception))

        index = self._index()
        index["cpa_rows"][0]["row_index"] = 99
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("invalid_row_index:cpa_rows", str(ctx.exception))

        index = self._index()
        index["notices"][0]["effective_date"] = "not-a-date"
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(index)
        self.assertIn("invalid_effective_date", str(ctx.exception))

    def test_validate_drop_ratio_and_decrease_warning(self):
        previous = self._index()
        short_payload = _base_payload()
        short_payload["pages"]["permit_holders"]["html"] = _permit_html([
            DEFAULT_CPA_ROWS[1],
            DEFAULT_CPA_ROWS[2],
            DEFAULT_CPA_ROWS[4],
        ])
        current = build_kahnawake_index(parse_kahnawake_source_payload(short_payload))
        with self.assertRaises(ValidationError) as ctx:
            validate_kahnawake_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:cpa_rows", str(ctx.exception))

        warnings = validate_kahnawake_register(current, previous, max_drop_ratio=0.95)
        self.assertIn("count_decreased:cpa_rows:8->3", warnings)


class KahnawakeRegisterFetchTests(unittest.TestCase):
    def test_http_get_maps_429_retry_after_and_challenge_errors(self):
        import urllib.error

        rate_error = urllib.error.HTTPError(
            PERMIT_HOLDERS_URL,
            429,
            "Too Many Requests",
            {"Retry-After": "2.5"},
            io.BytesIO(b""),
        )
        with mock.patch.object(
            kahnawake_register.urllib.request,
            "urlopen",
            side_effect=rate_error,
        ):
            with self.assertRaises(kahnawake_register._RateLimited) as ctx:
                kahnawake_register._http_get_bytes_once(PERMIT_HOLDERS_URL, timeout=5)
        self.assertEqual(ctx.exception.retry_after, 2.5)

        challenge = (
            b"<html><head><title>Just a moment...</title></head>"
            b"<body>Enable JavaScript and cookies to continue</body></html>"
        )
        challenge_error = urllib.error.HTTPError(
            PERMIT_HOLDERS_URL,
            403,
            "Forbidden",
            {},
            io.BytesIO(challenge),
        )
        with mock.patch.object(
            kahnawake_register.urllib.request,
            "urlopen",
            side_effect=challenge_error,
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                kahnawake_register._http_get_bytes_once(PERMIT_HOLDERS_URL, timeout=5)
        self.assertIn("challenge_detected:http_403", str(ctx.exception))

        server_error = urllib.error.HTTPError(
            PERMIT_HOLDERS_URL,
            500,
            "Server Error",
            {},
            io.BytesIO(b"error"),
        )
        with mock.patch.object(
            kahnawake_register.urllib.request,
            "urlopen",
            side_effect=server_error,
        ):
            with self.assertRaises(kahnawake_register._FetchFailed) as ctx:
                kahnawake_register._http_get_bytes_once(PERMIT_HOLDERS_URL, timeout=5)
        self.assertIn("http_500", str(ctx.exception))

    def test_fetch_retries_rate_limit_with_backoff_then_succeeds(self):
        calls = []
        responses = [
            kahnawake_register._RateLimited(0.01),
            (b'[{"id": 1}]', {"content-type": "application/json; charset=UTF-8"}),
        ]

        def fake_http(url, *, timeout, accept=""):
            calls.append((url, accept))
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        sleep_calls = []
        with mock.patch.object(
            kahnawake_register, "_http_get_bytes_once", side_effect=fake_http
        ), mock.patch.object(
            kahnawake_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            raw, headers = kahnawake_register._fetch_bytes_with_retries(
                WP_API_BASE + "/posts?per_page=100&page=1",
                timeout=5,
                max_retries=2,
                label="posts:page_1",
                expect_json=True,
            )
        self.assertEqual(raw, b'[{"id": 1}]')
        self.assertEqual(headers["content-type"], "application/json; charset=UTF-8")
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleep_calls, [1.0])

        responses[:] = [
            kahnawake_register._RateLimited(2.5),
            (b"[]", {"content-type": "application/json"}),
        ]
        sleep_calls.clear()
        with mock.patch.object(
            kahnawake_register, "_http_get_bytes_once", side_effect=fake_http
        ), mock.patch.object(
            kahnawake_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            kahnawake_register._fetch_bytes_with_retries(
                WP_API_BASE + "/posts?per_page=100&page=1",
                timeout=5,
                max_retries=2,
                label="posts:page_1",
                expect_json=True,
            )
        self.assertEqual(sleep_calls, [2.5])

    def test_fetch_stops_on_rate_limit_challenge_and_wrong_content_type(self):
        sleep_calls = []
        with mock.patch.object(
            kahnawake_register,
            "_http_get_bytes_once",
            side_effect=kahnawake_register._RateLimited(None),
        ), mock.patch.object(
            kahnawake_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SourceUnavailable) as ctx:
                kahnawake_register._fetch_bytes_with_retries(
                    PERMIT_HOLDERS_URL,
                    timeout=5,
                    max_retries=2,
                    label="page:permit_holders",
                )
        self.assertIn("rate_limited:page:permit_holders", str(ctx.exception))
        self.assertEqual(sleep_calls, [15.0, 30.0])

        challenge = (
            b"<html><head><title>Just a moment...</title></head>"
            b"<body>Enable JavaScript and cookies to continue</body></html>"
        )
        with mock.patch.object(
            kahnawake_register,
            "_http_get_bytes_once",
            return_value=(challenge, {}),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                kahnawake_register._fetch_bytes_with_retries(
                    PERMIT_HOLDERS_URL,
                    timeout=5,
                    max_retries=2,
                    label="page:permit_holders",
                )
        self.assertIn("challenge_detected:page:permit_holders", str(ctx.exception))

        with mock.patch.object(
            kahnawake_register,
            "_http_get_bytes_once",
            return_value=(b"<html>not the expected page</html>", {"content-type": "text/html"}),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                kahnawake_register._fetch_bytes_with_retries(
                    PERMIT_HOLDERS_URL,
                    timeout=5,
                    max_retries=2,
                    label="page:permit_holders",
                    expected_marker="permit holders",
                )
        self.assertIn("unexpected_response:page:permit_holders", str(ctx.exception))

        with mock.patch.object(
            kahnawake_register,
            "_http_get_bytes_once",
            return_value=(b"<html>challenge</html>", {"content-type": "text/html"}),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                kahnawake_register._fetch_bytes_with_retries(
                    WP_API_BASE + "/posts",
                    timeout=5,
                    max_retries=2,
                    label="posts:page_1",
                    expect_json=True,
                )
        self.assertIn("unexpected_content_type:posts:page_1", str(ctx.exception))

    def test_fetch_wp_collection_paginates_and_validates_json(self):
        pages = [
            ([{"id": 1}, {"id": 2}], {"x-wp-totalpages": "2", "x-wp-total": "3"}),
            ([{"id": 3}], {"x-wp-totalpages": "2", "x-wp-total": "3"}),
        ]
        requested = []

        def fake_fetch(url, *, timeout, max_retries, label):
            requested.append((url, label))
            data, headers = pages.pop(0)
            return data, headers, {"url": url}

        sleep_calls = []
        with mock.patch.object(
            kahnawake_register, "_fetch_json_collection", side_effect=fake_fetch
        ), mock.patch.object(
            kahnawake_register.time, "sleep", side_effect=sleep_calls.append
        ):
            items, meta, requests = kahnawake_register._fetch_wp_collection(
                WP_API_BASE + "/posts",
                timeout=5,
                request_delay=0.5,
                max_retries=1,
                label="posts",
            )
        self.assertEqual([item["id"] for item in items], [1, 2, 3])
        self.assertEqual(meta["total_pages"], 2)
        self.assertEqual(meta["total"], 3)
        self.assertEqual(meta["fetched_pages"], 2)
        self.assertEqual(len(requests), 2)
        self.assertEqual(len(requested), 2)
        self.assertIn("page=1", requested[0][0])
        self.assertIn("page=2", requested[1][0])
        self.assertEqual(sleep_calls, [0.5])

    def test_fetch_payload_requests_pages_and_wordpress_in_order(self):
        payload = _base_payload()
        posts_json = json.dumps(payload["wp_posts"]).encode("utf-8")
        categories_json = json.dumps(payload["wp_categories"]).encode("utf-8")
        tags_json = json.dumps(payload["wp_tags"]).encode("utf-8")
        pages_json = json.dumps(payload["wp_pages"]).encode("utf-8")
        calls = []

        def fake_http(url, *, timeout, accept=""):
            calls.append(url)
            if url == PERMIT_HOLDERS_URL:
                return _permit_html().encode("utf-8"), {"content-type": "text/html"}
            if url == UNLICENSED_URLS_URL:
                return _unlicensed_html().encode("utf-8"), {"content-type": "text/html"}
            if url == LAND_BASED_LICENSEES_URL:
                return _land_based_html().encode("utf-8"), {"content-type": "text/html"}
            if url == LOGO_CERTIFICATE_PROGRAM_URL:
                return _logo_html().encode("utf-8"), {"content-type": "text/html"}
            if url.startswith(WP_API_BASE + "/posts") and "page=1" in url:
                headers = {
                    "content-type": "application/json; charset=UTF-8",
                    "x-wp-totalpages": "1",
                    "x-wp-total": str(len(payload["wp_posts"])),
                }
                return posts_json, headers
            if url.startswith(WP_API_BASE + "/categories"):
                return categories_json, {
                    "content-type": "application/json",
                    "x-wp-totalpages": "1",
                    "x-wp-total": str(len(payload["wp_categories"])),
                }
            if url.startswith(WP_API_BASE + "/tags"):
                return tags_json, {
                    "content-type": "application/json",
                    "x-wp-totalpages": "1",
                    "x-wp-total": str(len(payload["wp_tags"])),
                }
            if url.startswith(WP_API_BASE + "/pages"):
                return pages_json, {
                    "content-type": "application/json",
                    "x-wp-totalpages": "1",
                    "x-wp-total": str(len(payload["wp_pages"])),
                }
            raise AssertionError(f"unexpected url {url}")

        sleep_calls = []
        with mock.patch.object(
            kahnawake_register, "_http_get_bytes_once", side_effect=fake_http
        ), mock.patch.object(
            kahnawake_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            fetched = kahnawake_register.fetch_kahnawake_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls[0], PERMIT_HOLDERS_URL)
        self.assertEqual(calls[1], UNLICENSED_URLS_URL)
        self.assertEqual(calls[2], LAND_BASED_LICENSEES_URL)
        self.assertEqual(calls[3], LOGO_CERTIFICATE_PROGRAM_URL)
        self.assertIn("/posts", calls[4])
        self.assertIn("/categories", calls[5])
        self.assertIn("/tags", calls[6])
        self.assertIn("/pages", calls[7])
        self.assertEqual(sleep_calls, [0.5] * 7)
        self.assertEqual(set(fetched["pages"]), {
            "permit_holders",
            "unlicensed_urls",
            "land_based_licensees",
            "logo_certificate_program",
        })
        self.assertEqual(len(fetched["wp_posts"]), len(payload["wp_posts"]))
        self.assertEqual(fetched["source_url"], PERMIT_HOLDERS_URL)
        self.assertEqual(fetched["wp_posts_meta"]["total"], len(payload["wp_posts"]))
        self.assertTrue(fetched["pages"]["permit_holders"]["sha256"])
        source = parse_kahnawake_source_payload(fetched)
        index = build_kahnawake_index(source)
        self.assertEqual(index["counts"]["cpa_rows"], 8)
        self.assertEqual(index["counts"]["notices"], 11)
        validate_kahnawake_register(index)

        with mock.patch.object(
            kahnawake_register,
            "_http_get_bytes_once",
            return_value=(b"[]", {"content-type": "application/json"}),
        ), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SourceUnavailable) as ctx:
                kahnawake_register.fetch_kahnawake_payload(
                    timeout=5, request_delay=0, max_retries=0
                )
        self.assertIn("unexpected_response:page:permit_holders", str(ctx.exception))


class KahnawakeRegisterPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "kahnawake"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_json_and_txt_snapshot_with_manifest(self):
        now = datetime(2026, 12, 25, 10, 45, tzinfo=timezone.utc)
        summary = refresh_kahnawake_register(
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
        self.assertEqual(latest["schema"], "kahnawake_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "kahnawake_kgc")
        self.assertEqual(latest["source_code"], "KH")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["content_hash_algorithm"], "sha256")
        self.assertEqual(len(latest["content_hash"]), 64)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents",
            "permit_holders",
            "unlicensed_urls",
            "land_based",
            "logo_certificate_program",
            "notices",
            "wordpress_metadata",
        })
        self.assertEqual(latest["retrieved_at"], "2026-12-25T10:45:00+00:00")
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(latest["counts"]["cpa_rows"], 8)
        self.assertEqual(latest["counts"]["cpa_licensees"], 6)
        self.assertEqual(latest["counts"]["licensees"], 9)
        self.assertEqual(latest["counts"]["notices"], 11)
        self.assertEqual(latest["counts"]["permit_holder_status_conflicts"], 2)
        self.assertEqual(latest["counts"]["land_based_status_conflicts"], 1)
        self.assertEqual(latest["snapshot_ref"], summary["snapshot_ref"])
        self.assertEqual(latest["files"]["raw_dir"], f"{latest['snapshot_ref']}/raw")
        self.assertEqual(latest["source_url"], PERMIT_HOLDERS_URL)
        for url in (
            PERMIT_HOLDERS_URL,
            UNLICENSED_URLS_URL,
            LAND_BASED_LICENSEES_URL,
            LOGO_CERTIFICATE_PROGRAM_URL,
            WP_API_BASE + "/posts",
            WP_API_BASE + "/pages",
        ):
            self.assertIn(url, latest["source_urls"])
        self.assertTrue(
            latest["source_documents"]["permit_holders"]["sha256"]
        )
        self.assertEqual(
            latest["source_documents"]["permit_holders"]["wordpress_modified_at"],
            "2026-12-18T19:15:12",
        )

        raw_dir = self.root / latest["files"]["raw_dir"]
        for kind in (
            "permit_holders",
            "unlicensed_urls",
            "land_based_licensees",
            "logo_certificate_program",
        ):
            self.assertTrue((raw_dir / "pages" / f"{kind}.html").is_file())
        self.assertTrue((raw_dir / "pages.json").is_file())
        self.assertTrue((raw_dir / "wordpress" / "posts.json").is_file())
        self.assertTrue((raw_dir / "wordpress" / "categories.json").is_file())
        self.assertTrue((raw_dir / "wordpress" / "tags.json").is_file())
        self.assertTrue((raw_dir / "wordpress" / "pages.json").is_file())
        self.assertTrue((raw_dir / "requests.json").is_file())

        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["schema"], "kahnawake_register/1")
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["snapshot"]["content_hash"], latest["content_hash"])
        self.assertEqual(len(index["cpa_rows"]), 8)
        self.assertEqual(len(index["notices"]), 11)
        self.assertEqual(index["counts"]["permit_holder_status_conflicts"], 2)
        self.assertIn(
            "licence_category_count_mismatch:stated=4:listed=5",
            index["warnings"],
        )
        self.assertEqual(index["logo_certificate_program"]["effective_date"], "2010-01-15")
        self.assertIsNone(index["logo_certificate_program"]["certificate_lookup_endpoint"])

        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        for marker in (
            "LICENCE CATEGORIES",
            "INTERACTIVE PERMIT HOLDERS",
            "IGL HOLDER(S)",
            "CSPA HOLDER(S)",
            "CPA LICENSEES AND CERTIFIED URLS",
            "CPA ROWS (PUBLISHED ORDER)",
            "UNLICENSED URLS",
            "LAND-BASED LICENSEES",
            "LOGO CERTIFICATE PROGRAM",
            "NOTICES (WORD PRESS POSTS, NEWEST FIRST)",
            "WARNINGS",
            "KANOVERA LIMITED",
            "suspended",
        ):
            self.assertIn(marker, text)

        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(run_lines), 1)
        self.assertEqual(json.loads(run_lines[0])["status"], "published")
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_kahnawake_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 10, 45, tzinfo=timezone.utc),
        )
        payload = _base_payload()
        payload["pages"]["permit_holders"]["html"] += "\n<!-- cosmetic -->"
        payload["pages"]["permit_holders"]["sha256"] = "e" * 64
        payload["pages"]["permit_holders"]["url"] = "https://example.com/updated"
        payload["wp_posts"] = list(reversed(payload["wp_posts"]))
        second = refresh_kahnawake_register(
            output_root=self.root,
            payload=payload,
            now=datetime(2026, 12, 25, 11, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["observation_count"], 2)
        self.assertEqual(second["content_hash"], first["content_hash"])
        snapshots = list((self.root / "snapshots").iterdir())
        self.assertEqual(len(snapshots), 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(latest["first_published_at"], "2026-12-25T10:45:00+00:00")
        self.assertEqual(latest["last_observed_at"], "2026-12-25T11:00:00+00:00")
        self.assertEqual(latest["retrieved_at"], "2026-12-25T10:45:00+00:00")
        self.assertEqual(latest["last_run_id"], second["run_id"])
        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [json.loads(line)["status"] for line in run_lines],
            ["published", "unchanged"],
        )

    def test_refresh_changed_content_publishes_new_snapshot_with_changes(self):
        first = refresh_kahnawake_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 10, 45, tzinfo=timezone.utc),
        )
        changed = _base_payload()
        changed_rows = list(DEFAULT_CPA_ROWS)
        changed_rows[2] = (
            "Baytree Interactive Limited",
            '<a href="https://www.gamingclub-new.com/">https://www.gamingclub-new.com/</a>',
        )
        changed["pages"]["permit_holders"]["html"] = _permit_html(changed_rows)
        # Same row count but one URL changed.
        changed["wp_posts"].append(
            _post(
                3000,
                "BRAZO TECH LTD. – REINSTATEMENT OF CLIENT PROVIDER AUTHORIZATION",
                "<p>ADVISORY NOTICE (MOHAWK TERRITORY OF KAHNAWAKE – December 20, 2026) – "
                "The Client Provider Authorization held by Brazo Tech Ltd. was reinstated "
                "effective December 15, 2026.</p>",
                "2026-12-20T18:00:00",
                categories=[4],
                tags=[11],
                slug="brazo-reinstatement",
            )
        )
        changed["wp_posts_meta"]["total"] = len(changed["wp_posts"])
        second = refresh_kahnawake_register(
            output_root=self.root,
            payload=changed,
            now=datetime(2026, 12, 26, 10, 45, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["counts_delta"]["notices"], 1)
        self.assertEqual(changes["notices_added_count"], 1)
        self.assertEqual(changes["notices_added"][0]["notice_id"], "wp-post-3000")
        self.assertEqual(changes["cpa_rows_removed_count"], 1)
        self.assertEqual(changes["cpa_rows_added_count"], 1)
        self.assertEqual(changes["domains_removed_count"], 1)
        self.assertEqual(changes["domains_added_count"], 1)
        self.assertEqual(changes["domains_added"][0]["domain"], "gamingclub-new.com")
        self.assertEqual(changes["permit_holder_conflicts_resolved"], [
            next(
                h["holder_id"]
                for h in json.loads(
                    Path(first["files"]["index_json"]).read_text(encoding="utf-8")
                )["licensees"]
                if h["operator_name"] == "Brazo Tech Ltd."
            )
        ])
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["first_published_at"], "2026-12-25T10:45:00+00:00")
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])
        index = json.loads(
            Path(second["files"]["index_json"]).read_text(encoding="utf-8")
        )
        brazo = next(
            h for h in index["licensees"] if h["operator_name"] == "Brazo Tech Ltd."
        )
        self.assertFalse(brazo["permit_status_conflict"])
        self.assertEqual(brazo["effective_status_from_notices"], "reinstated")

    def test_validation_failure_leaves_previous_snapshot_intact(self):
        first = refresh_kahnawake_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 10, 45, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        smaller = _base_payload()
        smaller["pages"]["permit_holders"]["html"] = _permit_html([
            DEFAULT_CPA_ROWS[1],
            DEFAULT_CPA_ROWS[2],
            DEFAULT_CPA_ROWS[4],
        ])
        with self.assertRaises(ValidationError) as ctx:
            refresh_kahnawake_register(
                output_root=self.root,
                payload=smaller,
                now=datetime(2026, 12, 26, 10, 45, tzinfo=timezone.utc),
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
        refresh_kahnawake_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 10, 45, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        broken = _base_payload()
        broken["pages"].pop("permit_holders")
        with self.assertRaises(ValidationError) as ctx:
            refresh_kahnawake_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 26, 10, 45, tzinfo=timezone.utc),
            )
        self.assertIn("missing_page:permit_holders", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(len(list((self.root / "failed").glob("*.json"))), 1)

    def test_fetch_failure_keeps_latest_snapshot(self):
        first = refresh_kahnawake_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 10, 45, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        def failing_fetcher():
            raise SourceUnavailable("challenge_detected:page:permit_holders")

        with self.assertRaises(SourceUnavailable):
            refresh_kahnawake_register(
                output_root=self.root,
                fetcher=failing_fetcher,
                now=datetime(2026, 12, 26, 10, 45, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(first["status"], "published")
        failed = json.loads(
            next((self.root / "failed").glob("*.json")).read_text(encoding="utf-8")
        )
        self.assertEqual(failed["reason"], "challenge_detected:page:permit_holders")

    def test_optional_pages_missing_publishes_with_warnings(self):
        payload = _base_payload()
        for kind in ("unlicensed_urls", "land_based_licensees", "logo_certificate_program"):
            payload["pages"].pop(kind)
        summary = refresh_kahnawake_register(
            output_root=self.root,
            payload=payload,
            now=datetime(2026, 12, 25, 10, 45, tzinfo=timezone.utc),
        )
        self.assertEqual(summary["status"], "published")
        self.assertIn("optional_page_missing:unlicensed_urls", summary["warnings"])
        self.assertIn("optional_page_missing:land_based_licensees", summary["warnings"])
        self.assertIn("optional_page_missing:logo_certificate_program", summary["warnings"])
        self.assertEqual(summary["counts"]["unlicensed_urls"], 0)
        self.assertEqual(summary["counts"]["land_based_licensees"], 0)
        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertFalse(index["tables"]["unlicensed_urls"]["present"])
        self.assertFalse(index["tables"]["land_based_licensees"]["present"])
        self.assertFalse(index["tables"]["logo_certificate_program"]["present"])
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        self.assertIn("LOGO CERTIFICATE PROGRAM\nnot present", text)

    def test_fetcher_payload_is_published_with_fetcher_mode(self):
        payload = _base_payload()
        summary = refresh_kahnawake_register(
            output_root=self.root,
            fetcher=lambda: payload,
            now=datetime(2026, 12, 25, 10, 45, tzinfo=timezone.utc),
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
            code = kahnawake_register.main([
                "--output-root", str(self.root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "published")
        self.assertTrue((self.root / "latest.json").is_file())
        self.assertEqual(payload["counts"]["cpa_rows"], 8)

    def test_cli_failure_returns_nonzero(self):
        payload = _base_payload()
        payload["pages"].pop("permit_holders")
        payload_path = Path(self.tmp.name) / "broken.json"
        payload_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = kahnawake_register.main([
                "--output-root", str(self.root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 1)
        error = json.loads(stderr.getvalue())
        self.assertEqual(error["status"], "failed")
        self.assertIn("missing_page:permit_holders", error["reason"])


if __name__ == "__main__":
    unittest.main()
