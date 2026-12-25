"""Tests for the full MGA register scraper and local snapshot index."""
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import mga_register
from Intelligence.regulatory.mga_register import (
    PARSER_VERSION,
    SourceUnavailable,
    ValidationError,
    main,
    parse_mga_enforcement_register,
    parse_mga_list_records,
    parse_mga_register_payload,
    parse_mga_source_payload,
    parse_mga_verification_page,
    refresh_mga_register,
)

GUID_A = "11111111-1111-4111-8111-111111111111"
GUID_B = "22222222-2222-4222-8222-222222222222"


def _card(
    guid,
    name,
    auth,
    registration,
    *,
    status="Licensed",
    auth_type="Type 1 Gaming Service",
    address="1 Test Street, Valletta, Malta",
    email="info@example.com",
    telephone="+356 12345678",
):
    return {
        "company_name": name,
        "registration_number": registration,
        "authorisation_number": auth,
        "authorisation_type": auth_type,
        "status": status,
        "registered_address": address,
        "termination_date": "N/A",
        "telephone": telephone,
        "email": email,
        "seal_url": (
            "https://authorisation.mga.org.mt/verification.aspx"
            f"?company={guid}"
        ),
        "table": [
            ["Reg. No.", registration],
            ["Authorisation Number", auth],
            ["Authorisation type", auth_type],
            ["Status", status],
            ["Registered Address", address],
            ["Termination Date", "N/A"],
            ["Entity Telephone Number", telephone],
            ["General Email Address", email],
        ],
    }


def _verification_html(
    name,
    licence_status="Licensed",
    *,
    licences=None,
    game_types=None,
    adrs=None,
    urls=None,
    email=("compliance", "example", "com"),
    contact="+356 12345678",
    address="1, Test Street, Valletta, VLT 1000, Malta",
    sandbox=None,
    nonce="nonce-1",
    extra_section="",
):
    licences = licences or [
        {
            "number": "MGA/B2C/111/2020",
            "type": "B2C - Gaming Service Licence",
            "class_type": "Service (B2C)",
            "status": "Licensed",
        }
    ]
    game_types = game_types if game_types is not None else [
        {
            "licence": licences[0]["number"],
            "game_type": "Type 2 Gaming Services",
            "providers": [
                "Scout Ltd. MGA/B2B/386/2017",
                "Other Provider Ltd. RN/10/2021",
            ],
            "verticals": ["Fixed Odd Betting, including Live Betting", "Controlled Skill Games"],
        }
    ]
    adrs = adrs if adrs is not None else ["eCOGRA Limited", "casinoreviews.com"]
    urls = urls if urls is not None else [
        {"raw": "http://www.example.com", "href": "http://www.example.com"},
        {"raw": "https://example.org/games", "href": "https://example.org/games"},
    ]

    email_html = ""
    if email:
        local, domain, tld = email
        email_html = (
            '<script type="text/javascript">'
            f'create_mail("{local}", "{domain}", "{tld}");'
            "</script>"
        )
    website_html = ""
    if urls:
        items = "".join(
            f'<li><a href="{item["href"]}">{item["raw"]}</a></li>' for item in urls
        )
        website_html = f"<ul>{items}</ul>"
    url_row = (
        '<tr><th class="seal-content-label">Website Urls:</th>'
        f"<td>{website_html}</td></tr>"
        if urls
        else ""
    )

    licence_rows = "".join(
        f"<tr><td>{item['number']}</td><td>{item['type']}</td>"
        f"<td>{item['class_type']}</td><td>{item['status']}</td></tr>"
        for item in licences
    )
    game_type_rows = ""
    for item in game_types:
        providers = "<br />".join(f"• {value}" for value in item.get("providers") or [])
        verticals = "<br />".join(f"• {value}" for value in item.get("verticals") or [])
        game_type_rows += (
            f"<tr><td>{item['licence']}</td><td>{item['game_type']}</td>"
            f"<td>{providers}</td><td>{verticals}</td></tr>"
        )
    adr_table = ""
    if adrs:
        adr_rows = "".join(
            f"<tr><td>{'<br />'.join(adrs)}</td></tr>"
            for _ in [0]
        )
        adr_table = (
            '<table id="x_tblADRS"><caption>ADRs</caption>'
            "<tr><th>Approved ADRs</th></tr>"
            f"{adr_rows}</table>"
        )
    sandbox_table = ""
    if sandbox:
        rows = "".join(
            f"<tr><td>{number}</td><td>{approval}</td></tr>"
            for number, approval in sandbox
        )
        sandbox_table = (
            '<table id="x_tblSandboxParticipation">'
            "<caption>Sandbox Participation</caption>"
            "<tr><th>Licence Number</th><th>Approval Date</th></tr>"
            f"{rows}</table>"
        )

    return f"""<!doctype html>
<html><head><title>Dynamic Seal Of Authorisation</title>
<script>window.__cf_token = "{nonce}";</script></head>
<body>
<h1>Dynamic Seal Of Authorisation</h1>
<table>
  <tr><th class="seal-content-label">Licensee Information:</th><td>{name}</td></tr>
  <tr><th class="seal-content-label">Address:</th><td>{address}</td></tr>
  <tr><th class="seal-content-label">Email Address:</th><td>{email_html}</td></tr>
  <tr><th class="seal-content-label">Contact No.:</th><td>{contact}</td></tr>
  <tr><th class="seal-content-label">Status Of Licence:</th><td>{licence_status}</td></tr>
  {url_row}
  <tr><td>
    <table id="x_tblLicenses"><caption>Licenses</caption>
      <tr><th>Licence Number</th><th>Licence Type</th><th>Class Type</th><th>Status</th></tr>
      {licence_rows}
    </table>
    <table id="x_tblGameTypesTable"><caption>Game Types</caption>
      <tr><th>Licence Number</th><th>Game Type Approved</th>
      <th>Service Providers Approved</th><th>Vertical Approved</th></tr>
      {game_type_rows}
    </table>
    {adr_table}
    {sandbox_table}
    {extra_section}
  </td></tr>
</table>
</body></html>"""


def _enforcement_html(entries=None):
    entries = entries if entries is not None else [
        {
            "year": 2026,
            "date": "16/09/2026",
            "title": "Suspension of Authorisation for Alpha Gaming Limited (C 11111)",
            "body": (
                "The Malta Gaming Authority decided to suspend authorisation "
                "bearing reference number MGA/B2C/111/2020 issued to Alpha Gaming "
                "Limited. Details are available in the official notice."
            ),
            "link": "/notices/alpha.pdf",
        },
        {
            "year": 2026,
            "date": "13/11/2026",
            "title": "Cancellation of Authorisation for Historical Limited (C 99999)",
            "body": "The Malta Gaming Authority cancelled historical authorisation MGA/B2C/999/2010.",
            "link": None,
        },
    ]
    sections = []
    by_year = {}
    for entry in entries:
        by_year.setdefault(entry["year"], []).append(entry)
    counter = 0
    for year in sorted(by_year, reverse=True):
        rows = [f'<h4 id="{year}">{year}</h4>']
        for entry in by_year[year]:
            counter += 1
            body_id = f"faq-accordion-body-{year}-{counter}"
            heading_id = f"faq-accordion-heading-{year}-{counter}"
            link_html = (
                f'<a href="{entry["link"]}">View decision</a>'
                if entry.get("link")
                else ""
            )
            rows.append(
                f'<button id="{heading_id}" data-accordion-target="#{body_id}">'
                f'<span>{entry["date"]} {entry["title"]}</span></button>'
            )
            rows.append(
                f'<div id="{body_id}"><div class="prose max-w-none">'
                f"<p>{entry['body']}</p>{link_html}</div></div>"
            )
        sections.append(f"<section>{''.join(rows)}</section>")
    return (
        "<html><head><title>Enforcement Register</title></head><body>"
        "<h1>Enforcement Register</h1>"
        + "".join(sections)
        + "</body></html>"
    )


def _base_payload(nonce="nonce-1"):
    card_a1 = _card(GUID_A, "Alpha Gaming Limited", "MGA/B2C/111/2020", "C 11111")
    card_a2 = _card(
        GUID_A,
        "Alpha Gaming Limited",
        "MGA/B2B/222/2021",
        "C 11111",
        auth_type="Type 2 Gaming Service",
    )
    card_b = _card(
        GUID_B,
        "Beta Games Limited",
        "MGA/CRP/333/2019",
        "C 22222",
        status="Suspended",
    )
    pages = {
        GUID_A: _verification_html(
            "Alpha Gaming Limited",
            licences=[
                {
                    "number": "MGA/B2C/111/2020",
                    "type": "B2C - Gaming Service Licence",
                    "class_type": "Service (B2C)",
                    "status": "Licensed",
                },
                {
                    "number": "MGA/B2C/111/2020-01",
                    "type": "B2C - Gaming Service Licence",
                    "class_type": "Historical",
                    "status": "Surrendered",
                },
            ],
            game_types=[
                {
                    "licence": "MGA/B2C/111/2020",
                    "game_type": "Type 2 Gaming Services",
                    "providers": [
                        "Scout Ltd. MGA/B2B/386/2017",
                        "Other Provider Ltd. RN/10/2021",
                    ],
                    "verticals": [
                        "Fixed Odd Betting, including Live Betting",
                        "Controlled Skill Games",
                    ],
                }
            ],
            sandbox=[("MGA/B2C/111/2020", "2/24/2023")],
            nonce=nonce,
        ),
        GUID_B: _verification_html(
            "Beta Games Limited",
            licence_status="Suspended",
            licences=[
                {
                    "number": "MGA/CRP/333/2019",
                    "type": "B2C - Gaming Service Licence",
                    "class_type": "Service (B2C)",
                    "status": "Suspended",
                }
            ],
            game_types=[],
            adrs=[],
            urls=[{"raw": "https://beta.example.net", "href": "https://beta.example.net"}],
            email=None,
            contact="",
            nonce=nonce,
        ),
    }
    return {
        "licensee_register": [card_a1, card_a2, card_b],
        "verification_pages": pages,
        "enforcement_register": _enforcement_html(),
    }


class MgaRegisterParsingTests(unittest.TestCase):
    def test_parse_joins_authorisations_and_verification_details(self):
        index = parse_mga_register_payload(_base_payload())
        self.assertEqual(index["schema"], "mga_register/1")
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        self.assertEqual(index["source_id"], "mga")
        self.assertEqual(index["counts"]["authorisations"], 3)
        self.assertEqual(index["counts"]["licensees"], 2)
        self.assertEqual(index["counts"]["licences"], 3)
        self.assertEqual(index["counts"]["game_type_rows"], 1)
        self.assertEqual(index["counts"]["service_provider_links"], 2)
        self.assertEqual(index["counts"]["domains"], 3)
        self.assertEqual(index["counts"]["unique_domains"], 3)
        self.assertEqual(index["counts"]["licensees_with_domains"], 2)
        self.assertEqual(index["counts"]["adrs"], 2)
        self.assertEqual(index["counts"]["enforcement_entries"], 2)
        self.assertEqual(index["counts"]["matched_enforcement_entries"], 1)
        self.assertEqual(index["counts"]["unmatched_enforcement_entries"], 1)
        self.assertEqual(index["warnings"], [])

        alpha = next(item for item in index["licensees"] if item["company_guid"] == GUID_A)
        self.assertEqual(alpha["company_name"], "Alpha Gaming Limited")
        self.assertEqual(alpha["status"], "Licensed")
        self.assertEqual(alpha["registration_numbers"], ["C 11111"])
        self.assertEqual(alpha["email"], "compliance@example.com")
        self.assertEqual(alpha["telephone"], "+356 12345678")
        self.assertEqual(
            [item["authorisation_number"] for item in alpha["authorisations"]],
            ["MGA/B2B/222/2021", "MGA/B2C/111/2020"],
        )
        self.assertEqual(
            [item["authorisation_type"] for item in alpha["authorisations"]],
            ["Type 2 Gaming Service", "Type 1 Gaming Service"],
        )
        self.assertEqual(
            [item["licence_number"] for item in alpha["licences"]],
            ["MGA/B2C/111/2020", "MGA/B2C/111/2020-01"],
        )
        surrendered = next(
            item for item in alpha["licences"]
            if item["licence_number"] == "MGA/B2C/111/2020-01"
        )
        self.assertEqual(surrendered["status"], "Surrendered")
        game = alpha["game_types"][0]
        self.assertEqual(game["licence_number"], "MGA/B2C/111/2020")
        self.assertEqual(game["game_type"], "Type 2 Gaming Services")
        self.assertEqual(
            [(provider["name"], provider["reference"]) for provider in game["service_providers"]],
            [
                ("Scout Ltd.", "MGA/B2B/386/2017"),
                ("Other Provider Ltd.", "RN/10/2021"),
            ],
        )
        self.assertEqual(
            game["verticals"],
            ["Fixed Odd Betting, including Live Betting", "Controlled Skill Games"],
        )
        self.assertEqual(alpha["adrs"], ["eCOGRA Limited", "casinoreviews.com"])
        self.assertEqual(
            alpha["sandbox_participation"][0]["approval_date"], "2023-02-24"
        )
        urls = {item["host"]: item for item in alpha["website_urls"]}
        self.assertEqual(urls["www.example.com"]["domain"], "example.com")
        self.assertEqual(urls["www.example.com"]["raw"], "http://www.example.com")
        self.assertEqual(urls["example.org"]["path"], "/games")
        self.assertEqual(alpha["domains"], ["example.com", "example.org"])
        self.assertNotIn("domains", alpha["licences"][0])
        self.assertEqual(len(alpha["enforcement_notices"]), 1)
        notice = alpha["enforcement_notices"][0]
        self.assertEqual(notice["published_date"], "2026-09-16")
        self.assertIn("authorisation_number:MGA/B2C/111/2020", notice["match_basis"])
        self.assertIn("registration_number:C11111", notice["match_basis"])
        self.assertEqual(alpha["status"], "Licensed")

        beta = next(item for item in index["licensees"] if item["company_guid"] == GUID_B)
        self.assertEqual(beta["status"], "Suspended")
        self.assertIsNone(beta["email"])
        self.assertEqual(beta["domains"], ["beta.example.net"])
        self.assertEqual(beta["enforcement_notices"], [])

        matched_entry = next(
            entry for entry in index["enforcement_entries"]
            if entry["matched_licensees"]
        )
        self.assertEqual(matched_entry["links"], [
            "https://www.mga.org.mt/notices/alpha.pdf"
        ])
        self.assertEqual(
            matched_entry["matched_licensees"][0]["company_guid"], GUID_A
        )

    def test_parse_matches_enforcement_by_registration_number_without_overriding_status(self):
        payload = _base_payload()
        payload["enforcement_register"] = _enforcement_html([
            {
                "year": 2025,
                "date": "01/02/2025",
                "title": "Notice regarding Beta Games Limited (C-22222)",
                "body": "Notice without an explicit authorisation reference.",
                "link": None,
            }
        ])
        index = parse_mga_register_payload(payload)
        beta = next(item for item in index["licensees"] if item["company_guid"] == GUID_B)
        self.assertEqual(beta["status"], "Suspended")
        self.assertEqual(len(beta["enforcement_notices"]), 1)
        self.assertEqual(
            beta["enforcement_notices"][0]["match_basis"],
            ["registration_number:C22222"],
        )

    def test_parse_verification_page_supports_missing_optional_sections(self):
        html = _verification_html(
            "Minimal Limited",
            licences=[
                {
                    "number": "MGA/B2C/999/2022",
                    "type": "B2C",
                    "class_type": "Class",
                    "status": "Licensed",
                }
            ],
            game_types=[],
            adrs=[],
            urls=[],
            email=None,
            contact="",
        )
        page = parse_mga_verification_page(html, company_guid=GUID_A)
        self.assertEqual(page["licensee_name"], "Minimal Limited")
        self.assertEqual(len(page["licences"]), 1)
        self.assertEqual(page["game_types"], [])
        self.assertEqual(page["adrs"], [])
        self.assertEqual(page["website_urls"], [])
        self.assertIsNone(page["email"])
        self.assertIsNone(page["contact_number"])

    def test_parse_rejects_missing_or_malformed_sources(self):
        payload = _base_payload()
        payload["verification_pages"].pop(GUID_B)
        with self.assertRaises(ValidationError) as ctx:
            parse_mga_register_payload(payload)
        self.assertIn(f"missing_verification_page:{GUID_B}", str(ctx.exception))

        html = _verification_html("Broken Limited")
        html = html.replace('id="x_tblLicenses"', 'id="x_notLicences"')
        html = html.replace("<caption>Licenses</caption>", "<caption>Other</caption>")
        with self.assertRaises(ValidationError) as ctx:
            parse_mga_verification_page(html, company_guid=GUID_A)
        self.assertIn("missing_licences_table", str(ctx.exception))

        payload = _base_payload()
        payload["enforcement_register"] = "<html><body>no notices</body></html>"
        with self.assertRaises(ValidationError) as ctx:
            parse_mga_register_payload(payload)
        self.assertIn("invalid_enforcement_register", str(ctx.exception))

        cards = [
            _card(GUID_A, "Alpha Gaming Limited", "MGA/B2C/111/2020", "C 11111"),
            _card(GUID_A, "Alpha Gaming Limited", "MGA/B2C/111/2020", "C 11111"),
        ]
        with self.assertRaises(ValidationError) as ctx:
            parse_mga_list_records(cards)
        self.assertIn("duplicate_identifier", str(ctx.exception))

    def test_parse_enforcement_register_preserves_wording_and_duplicate_titles(self):
        entries = [
            {
                "year": 2022,
                "date": "29/11/2022",
                "title": "Cancellation of Authorisation for Duplicate Limited (P COMM 1)",
                "body": "First notice body.",
                "link": None,
            },
            {
                "year": 2022,
                "date": "29/11/2022",
                "title": "Cancellation of Authorisation for Duplicate Limited (P COMM 1)",
                "body": "Second notice body.",
                "link": None,
            },
        ]
        parsed = parse_mga_enforcement_register(_enforcement_html(entries))
        self.assertEqual(len(parsed["entries"]), 2)
        bodies = sorted(entry["body_text"] for entry in parsed["entries"])
        self.assertEqual(bodies, ["First notice body.", "Second notice body."])


class MgaRegisterFetchTests(unittest.TestCase):
    def test_verification_fetch_retries_rate_limit_then_caches(self):
        valid_html = _verification_html("Alpha Gaming Limited")
        calls = []
        responses = [
            mga_register._RateLimited(0.01),
            (valid_html, {}),
        ]

        def fake_http_get(url, *, timeout):
            calls.append(url)
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with tempfile.TemporaryDirectory() as tmp:
            sleep_calls = []
            with mock.patch.object(mga_register, "_http_get_once", side_effect=fake_http_get), \
                    mock.patch.object(
                        mga_register.time, "sleep", side_effect=lambda value: sleep_calls.append(value)
                    ), \
                    contextlib.redirect_stderr(io.StringIO()):
                pages = mga_register.fetch_mga_verification_pages(
                    [GUID_A],
                    timeout=5,
                    request_delay=0,
                    max_retries=1,
                    cache_dir=tmp,
                )
            self.assertEqual(list(pages), [GUID_A])
            self.assertEqual(len(calls), 2)
            self.assertEqual(sleep_calls, [1.0])  # clamped minimum backoff
            cached = Path(tmp) / f"{GUID_A}.html"
            self.assertTrue(cached.is_file())
            self.assertEqual(cached.read_text(encoding="utf-8"), valid_html)

            # A cached page is reused without another HTTP request.
            calls.clear()
            with mock.patch.object(mga_register, "_http_get_once", side_effect=fake_http_get), \
                    contextlib.redirect_stderr(io.StringIO()):
                reused = mga_register.fetch_mga_verification_pages(
                    [GUID_A],
                    timeout=5,
                    request_delay=0,
                    max_retries=1,
                    cache_dir=tmp,
                )
            self.assertEqual(reused, {GUID_A: valid_html})
            self.assertEqual(calls, [])

    def test_verification_fetch_stops_on_cloudflare_challenge(self):
        challenge = (
            "<html><head><title>Just a moment...</title></head>"
            "<body>Enable JavaScript and cookies to continue</body></html>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                mga_register,
                "_http_get_once",
                return_value=(challenge, {}),
            ):
                with self.assertRaises(SourceUnavailable) as ctx:
                    mga_register.fetch_mga_verification_pages(
                        [GUID_A],
                        timeout=5,
                        request_delay=0,
                        max_retries=3,
                        cache_dir=tmp,
                    )
            self.assertIn("challenge_detected", str(ctx.exception))
            self.assertFalse((Path(tmp) / f"{GUID_A}.html").exists())


class MgaRegisterPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "mga"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_json_and_txt_snapshot_with_manifest(self):
        now = datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc)
        summary = refresh_mga_register(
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
        self.assertEqual(latest["schema"], "mga_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "mga")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["content_hash_algorithm"], "sha256")
        self.assertEqual(len(latest["content_hash"]), 64)
        self.assertEqual(latest["component_hashes"].keys(), {
            "licensee_register", "verification_pages", "enforcement_register"
        })
        self.assertEqual(latest["retrieved_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(latest["counts"]["licensees"], 2)
        self.assertEqual(latest["snapshot_ref"], summary["snapshot_ref"])
        self.assertEqual(latest["files"]["raw_dir"], f"{latest['snapshot_ref']}/raw")

        raw_dir = self.root / latest["files"]["raw_dir"]
        self.assertTrue((raw_dir / "licensee_register.json").is_file())
        self.assertTrue((raw_dir / "enforcement_register.html").is_file())
        self.assertTrue((raw_dir / "verification_pages" / f"{GUID_A}.html").is_file())

        index = json.loads(Path(summary["files"]["index_json"]).read_text(encoding="utf-8"))
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["snapshot"]["content_hash"], latest["content_hash"])
        self.assertEqual(index["counts"]["authorisations"], 3)
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        self.assertIn(f"Licensee {GUID_A} | Alpha Gaming Limited", text)
        self.assertIn("Licence: MGA/B2C/111/2020 | Licensed", text)
        self.assertIn("Website URL: http://www.example.com", text)
        self.assertIn("ENFORCEMENT REGISTER", text)
        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(run_lines), 1)
        self.assertEqual(json.loads(run_lines[0])["status"], "published")
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_same_canonical_content_is_idempotent_across_dynamic_tokens(self):
        first = refresh_mga_register(
            output_root=self.root,
            payload=_base_payload(nonce="token-1"),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        second = refresh_mga_register(
            output_root=self.root,
            payload=_base_payload(nonce="token-2"),
            now=datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["observation_count"], 2)
        self.assertEqual(second["content_hash"], first["content_hash"])
        snapshots = list((self.root / "snapshots").iterdir())
        self.assertEqual(len(snapshots), 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(latest["first_published_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["last_observed_at"], "2026-12-25T09:00:00+00:00")
        self.assertEqual(latest["retrieved_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["last_run_id"], second["run_id"])
        run_lines = (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [json.loads(line)["status"] for line in run_lines],
            ["published", "unchanged"],
        )

    def test_refresh_changed_content_publishes_new_snapshot_with_changes(self):
        first = refresh_mga_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        changed = _base_payload()
        changed["licensee_register"][2]["status"] = "Licensed"
        changed["verification_pages"][GUID_B] = _verification_html(
            "Beta Games Limited",
            licence_status="Licensed",
            licences=[
                {
                    "number": "MGA/CRP/333/2019",
                    "type": "B2C - Gaming Service Licence",
                    "class_type": "Service (B2C)",
                    "status": "Licensed",
                }
            ],
            game_types=[],
            adrs=[],
            urls=[
                {"raw": "https://beta.example.net", "href": "https://beta.example.net"},
                {"raw": "https://new.example.net", "href": "https://new.example.net"},
            ],
            email=None,
            contact="",
        )
        changed["enforcement_register"] = _enforcement_html([
            {
                "year": 2026,
                "date": "16/09/2026",
                "title": "Suspension of Authorisation for Alpha Gaming Limited (C 11111)",
                "body": (
                    "The Malta Gaming Authority decided to suspend authorisation "
                    "bearing reference number MGA/B2C/111/2020 issued to Alpha Gaming "
                    "Limited. Details are available in the official notice."
                ),
                "link": "/notices/alpha.pdf",
            },
            {
                "year": 2026,
                "date": "13/11/2026",
                "title": "Cancellation of Authorisation for Historical Limited (C 99999)",
                "body": "The Malta Gaming Authority cancelled historical authorisation MGA/B2C/999/2010.",
                "link": None,
            },
            {
                "year": 2027,
                "date": "01/01/2027",
                "title": "New Enforcement Notice for New Limited (C 88888)",
                "body": "New notice.",
                "link": None,
            },
        ])
        second = refresh_mga_register(
            output_root=self.root,
            payload=changed,
            now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["authorisations_added"], 0)
        self.assertEqual(changes["licensees_added"], 0)
        self.assertTrue(any(
            row["company_guid"] == GUID_B
            and row["from"] == "Suspended" and row["to"] == "Licensed"
            for row in changes["licence_status_changes"]
        ))
        self.assertTrue(any(
            row["authorisation_number"] == "MGA/CRP/333/2019"
            and row["from"] == "Suspended" and row["to"] == "Licensed"
            for row in changes["authorisation_status_changes"]
        ))
        self.assertEqual(changes["domains_added_count"], 1)
        self.assertIn("new.example.net", changes["domains_added"][0])
        self.assertEqual(changes["enforcement_entries_added_count"], 1)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["first_published_at"], "2026-12-25T08:30:00+00:00")
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])

    def test_validation_failure_leaves_previous_snapshot_intact(self):
        first = refresh_mga_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        smaller = _base_payload()
        smaller["licensee_register"] = [smaller["licensee_register"][0]]
        smaller["verification_pages"] = {GUID_A: smaller["verification_pages"][GUID_A]}
        with self.assertRaises(ValidationError) as ctx:
            refresh_mga_register(
                output_root=self.root,
                payload=smaller,
                now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
                max_drop_ratio=0.2,
            )
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual((self.root / "latest.json").read_text(encoding="utf-8"), latest_before)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertFalse((self.root / ".staging").exists())
        failed_files = list((self.root / "failed").glob("*.json"))
        self.assertEqual(len(failed_files), 1)
        failed = json.loads(failed_files[0].read_text(encoding="utf-8"))
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["previous_snapshot"], first["snapshot_id"])

    def test_parse_failure_leaves_previous_snapshot_intact(self):
        refresh_mga_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        broken = _base_payload()
        broken["verification_pages"].pop(GUID_B)
        with self.assertRaises(ValidationError) as ctx:
            refresh_mga_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
            )
        self.assertIn("missing_verification_page", str(ctx.exception))
        self.assertEqual((self.root / "latest.json").read_text(encoding="utf-8"), latest_before)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(len(list((self.root / "failed").glob("*.json"))), 1)

    def test_fetch_failure_keeps_latest_snapshot(self):
        first = refresh_mga_register(
            output_root=self.root,
            payload=_base_payload(),
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        def failing_fetcher():
            raise SourceUnavailable("challenge_detected:verification:test")

        with self.assertRaises(SourceUnavailable):
            refresh_mga_register(
                output_root=self.root,
                fetcher=failing_fetcher,
                now=datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc),
            )
        self.assertEqual((self.root / "latest.json").read_text(encoding="utf-8"), latest_before)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(first["status"], "published")
        failed = json.loads(
            next((self.root / "failed").glob("*.json")).read_text(encoding="utf-8")
        )
        self.assertEqual(failed["reason"], "challenge_detected:verification:test")

    def test_fetcher_payload_is_published_with_fetcher_mode(self):
        payload = _base_payload()
        summary = refresh_mga_register(
            output_root=self.root,
            fetcher=lambda: payload,
            now=datetime(2026, 12, 25, 8, 30, tzinfo=timezone.utc),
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
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "published")
        self.assertTrue((self.root / "latest.json").is_file())
        self.assertEqual(payload["counts"]["licensees"], 2)


if __name__ == "__main__":
    unittest.main()
