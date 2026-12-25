"""Tests for the Tobique Gaming Commission (TGC) register and seal flow."""
import contextlib
import copy
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import tgc_register
from Intelligence.regulatory.routing import source_authenticity
from Intelligence.regulatory.sources import TobiqueAdapter
from Intelligence.regulatory.tgc_register import (
    PARSER_VERSION,
    REGISTER_URL,
    SourceBlocked,
    SourceUnavailable,
    VALIDATE_URL,
    ValidationError,
    build_tgc_index,
    compute_tgc_changes,
    compute_tgc_content_hash,
    discover_tgc_seal_in_html,
    fetch_tgc_payload,
    main,
    parse_tgc_register_html,
    parse_tgc_register_payload,
    parse_tgc_seal_script,
    parse_tgc_source_payload,
    parse_tgc_validation_html,
    refresh_tgc_register,
    render_tgc_register_text,
    validate_tgc_register,
    verify_tgc_seal,
)

MODIFIED = "2025-04-01T09:12:43+00:00"
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-25T12:00:00+00:00"
AS_OF = "2026-12-25"

SEAL_SCRIPT_URL = (
    "https://4c6e9265-d33a-4598-ae31-560b4d03a3a9.seals.thetgc.ca/tfn-seal.js"
)
SEAL_ID = "1c8ff20ea1712b8513edd14cec08428a01b1671a452286042271f2e680436a167836c9cdfbec02bbd3b93094f5735c7e"
STAMP = "046b708a4f900979ecfe94440c8765f0"

DEFAULT_ROWS = [
    ["Alpha Gaming Ltd", "2027-06-30", "B2C"],
    ["Alpha Gaming Ltd", "2027-06-30", "B2B"],
    ["Beta Holdings SRL", "2027-01-15", "B2C"],
    ["Gamma Expired Ltd", "2025-12-31", "B2C"],
    ["Delta Digital S.R.L.", "2028-05-01", "B2B"],
    ["Zeta Shared Ltd", "2027-08-01", "B2C"],
]


def _register_html(
    rows=None,
    *,
    title="License Holders - Tobique Gaming Commission",
    canonical=REGISTER_URL,
    modified=MODIFIED,
    comment="",
):
    rows = DEFAULT_ROWS if rows is None else rows
    body_rows = "".join(
        "<tr>"
        + "".join(f"<td>{cell}</td>" for cell in row)
        + "</tr>"
        for row in rows
    )
    return (
        "<!doctype html><html><head>"
        f"<title>{title}</title>"
        f'<link rel="canonical" href="{canonical}">'
        f'<meta property="article:modified_time" content="{modified}">'
        "</head><body>"
        "<h1>License Holders</h1>"
        "<p>The companies listed below have been granted a remote gambling "
        "licence by the Tobique Gaming Commission.</p>"
        "<p>The list outlines:</p>"
        '<table class="dataframe"><thead><tr>'
        "<th>Company Name</th><th>License Expiration Date</th>"
        "<th>License Type</th>"
        f"</tr></thead><tbody>{body_rows}</tbody></table>"
        f"{comment}</body></html>"
    )


def _operator_page_html(script_url=SEAL_SCRIPT_URL, *, direct_link=None):
    direct = (
        f'<a href="{direct_link}">Verify seal</a>' if direct_link else ""
    )
    return (
        "<!doctype html><html><body><footer>"
        '<div id="tfn-4c6e9265-d33a-4598-ae31-560b4d03a3a9" '
        'data-tfn-seal-id="4c6e9265-d33a-4598-ae31-560b4d03a3a9" '
        'data-tfn-image-size="256"></div>'
        f'<script src="{script_url}"></script>{direct}'
        "</footer></body></html>"
    )


def _seal_script(seal_id=SEAL_ID, stamp=STAMP, *, base="https://validate.tobiquefirstnation.ca"):
    return (
        "'use strict';var pieces=['<a href=\""
        + base
        + "/validate?domain=',location.host,"
        + repr("&seal_id=" + seal_id + "&stamp=" + stamp)
        + "];var asset='"
        + SEAL_SCRIPT_URL.rsplit("/tfn-seal.js", 1)[0]
        + "/sealassets/"
        + stamp
        + "-"
        + seal_id
        + "-c2VhbC5wbmc%3D?status=valid';"
    )


def _validation_html(
    company="Alpha Gaming Ltd",
    *,
    licence_number="0000163",
    licence_type="B2C",
    expiry="2027-06-30",
    status="VALID",
    websites="alpha.example, www.alpha.example",
    address="1 Test Street",
):
    return (
        "<!doctype html><html><head><title>Tobique Validation</title></head>"
        "<body><h1>Tobique Gaming Commission Validation Page</h1>"
        "<table>"
        f"<tr><td>Company Name</td><td>{company}</td></tr>"
        f"<tr><td>License Number</td><td>{licence_number}</td></tr>"
        f"<tr><td>License Type</td><td>{licence_type}</td></tr>"
        f"<tr><td>License Expiration Date</td><td>{expiry}</td></tr>"
        f"<tr><td>Operating status</td><td>{status}</td></tr>"
        f"<tr><td>Registered Websites</td><td>{websites}</td></tr>"
        f"<tr><td>Address</td><td>{address}</td></tr>"
        "</table></body></html>"
    )


def _validation_url(domain="alpha.example", *, seal_id=SEAL_ID, stamp=STAMP):
    return (
        f"{VALIDATE_URL}?domain={domain}&seal_id={seal_id}&stamp={stamp}"
    )


def _verification(
    domain,
    company="Alpha Gaming Ltd",
    *,
    licence_type="B2C",
    expiry="2027-06-30",
    websites=None,
    status="VALID",
    validation_url=None,
    licence_number="0000163",
    checked_at=RETRIEVED_AT,
    seal_id=SEAL_ID,
    stamp=STAMP,
):
    return {
        "domain": domain,
        "validation_url": validation_url or _validation_url(
            domain, seal_id=seal_id, stamp=stamp
        ),
        "seal_id": seal_id,
        "stamp": stamp,
        "status": status,
        "company_name": company,
        "licence_number": licence_number,
        "licence_type": licence_type,
        "expiry_date": expiry,
        "registered_websites": (
            [domain] if websites is None else websites
        ),
        "checked_at": checked_at,
    }


def _base_payload(
    rows=None,
    *,
    seal_verifications=None,
    comment="",
    modified=MODIFIED,
    requested_html=None,
):
    return {
        "source_url": REGISTER_URL,
        "retrieved_at": RETRIEVED_AT,
        "as_of_date": AS_OF,
        "pages": {
            "license_holders": {
                "url": REGISTER_URL,
                "html": requested_html or _register_html(
                    rows, modified=modified, comment=comment
                ),
            }
        },
        "seal_verifications": list(seal_verifications or []),
    }


def _cloudflare_challenge_html():
    return (
        "<!DOCTYPE html><html><head><title>Just a moment...</title></head>"
        "<body><noscript>Enable JavaScript and cookies to continue</noscript>"
        "<script>window._cf_chl_opt = {cType: 'managed'};</script>"
        "</body></html>"
    )


def _aws_challenge_html():
    return (
        "<!DOCTYPE html><html><head><title></title>"
        '<script src="https://x.token.awswaf.com/challenge.js"></script>'
        "</head><body><div>Let's confirm you are human</div>"
        "<script>window.awsWafCookieDomainList=[];window.gokuProps={};"
        "AwsWafIntegration.getToken();</script></body></html>"
    )


class TgcRegisterParsingTests(unittest.TestCase):
    def test_parse_register_preserves_holder_type_and_expiry_rows(self):
        parsed = parse_tgc_register_html(
            _register_html(),
            source_url=REGISTER_URL,
            retrieved_at=RETRIEVED_AT,
        )
        self.assertEqual(parsed["title"], "License Holders - Tobique Gaming Commission")
        self.assertEqual(parsed["canonical_url"], REGISTER_URL)
        self.assertEqual(parsed["page_modified_at"], MODIFIED)
        self.assertEqual(parsed["heading"], "License Holders")
        self.assertEqual(len(parsed["rows"]), 6)
        rows = parsed["rows"]
        self.assertEqual(rows[0]["company_name"], "Alpha Gaming Ltd")
        self.assertEqual(rows[0]["licence_type_text"], "B2C")
        self.assertEqual(rows[0]["licence_type_tokens"], ["b2c"])
        self.assertTrue(rows[0]["is_b2c"])
        self.assertFalse(rows[0]["is_b2b"])
        self.assertEqual(rows[0]["expiry_date"], "2027-06-30")
        self.assertIsNone(rows[0]["licence_number"])
        self.assertEqual(
            rows[0]["licence_number_source"], "not_published_in_register"
        )
        self.assertEqual(rows[1]["licence_type_tokens"], ["b2b"])
        self.assertTrue(rows[1]["is_b2b"])
        self.assertEqual(rows[4]["company_name"], "Delta Digital S.R.L.")
        self.assertEqual(parsed["warnings"], [])

    def test_parse_register_handles_missing_values_and_rejects_bad_structure(self):
        rows = copy.deepcopy(DEFAULT_ROWS)
        rows[0][1] = ""
        rows[0][2] = ""
        parsed = parse_tgc_register_html(_register_html(rows))
        row = parsed["rows"][0]
        self.assertIsNone(row["expiry_date"])
        self.assertIn(
            "missing_expiry_date:license_holders:Alpha Gaming Ltd",
            parsed["warnings"],
        )
        self.assertIn(
            "missing_licence_type:license_holders:Alpha Gaming Ltd",
            parsed["warnings"],
        )

        bad_date = copy.deepcopy(DEFAULT_ROWS)
        bad_date[0][1] = "not-a-date"
        with self.assertRaises(ValidationError) as ctx:
            parse_tgc_register_html(_register_html(bad_date))
        self.assertIn("invalid_date:license_holders:1:expiry_date", str(ctx.exception))

        empty_company = copy.deepcopy(DEFAULT_ROWS)
        empty_company[0][0] = ""
        with self.assertRaises(ValidationError) as ctx:
            parse_tgc_register_html(_register_html(empty_company))
        self.assertIn(
            "empty_identifier:license_holders:company_name:1", str(ctx.exception)
        )

        duplicate = copy.deepcopy(DEFAULT_ROWS)
        duplicate[1] = list(duplicate[0])
        with self.assertRaises(ValidationError) as ctx:
            parse_tgc_register_html(_register_html(duplicate))
        self.assertIn("duplicate_identifier:license_holders:", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_tgc_register_html("<html><body>no table</body></html>")
        self.assertIn("missing_table:license_holders", str(ctx.exception))

        no_headers = _register_html().replace(
            "<th>Company Name</th>", "<th>Other</th>"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_tgc_register_html(no_headers)
        self.assertIn("missing_headers:license_holders", str(ctx.exception))

        empty_table = _register_html(rows=[])
        with self.assertRaises(ValidationError) as ctx:
            parse_tgc_register_html(empty_table)
        self.assertIn("empty_table:license_holders", str(ctx.exception))

    def test_parse_register_detects_cloudflare_block_and_retains_evidence(self):
        with self.assertRaises(SourceBlocked) as ctx:
            parse_tgc_register_html(
                _cloudflare_challenge_html(),
                source_url=REGISTER_URL,
                retrieved_at=RETRIEVED_AT,
                status_code=403,
                headers={"cf-mitigated": "challenge", "server": "cloudflare"},
            )
        evidence = ctx.exception.evidence
        self.assertEqual(ctx.exception.reason, "challenge_detected:cloudflare")
        self.assertEqual(evidence["blocker"], "cloudflare")
        self.assertEqual(evidence["http_status"], 403)
        self.assertEqual(evidence["url"], REGISTER_URL)
        self.assertEqual(evidence["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(len(evidence["content_sha256"]), 64)
        self.assertIn("Just a moment", evidence["raw_html"])
        self.assertTrue(evidence["manual_review_required"])

        normal = _register_html(
            comment='<script>/* cdn-cgi/challenge-platform/scripts/jsd/main.js */</script>'
        )
        parsed = parse_tgc_register_html(normal)
        self.assertEqual(len(parsed["rows"]), 6)


class TgcSealTests(unittest.TestCase):
    def test_discover_seal_script_and_direct_validation_link(self):
        discovered = discover_tgc_seal_in_html(_operator_page_html())
        self.assertEqual(discovered["seal_script_urls"], [SEAL_SCRIPT_URL])
        self.assertEqual(discovered["validation_links"], [])

        link = _validation_url("alpha.example")
        direct = discover_tgc_seal_in_html(
            _operator_page_html(direct_link=link.replace("&", "&amp;"))
        )
        self.assertEqual(len(direct["validation_links"]), 1)
        item = direct["validation_links"][0]
        self.assertEqual(item["domain"], "alpha.example")
        self.assertEqual(item["seal_id"], SEAL_ID)
        self.assertEqual(item["stamp"], STAMP)

    def test_parse_seal_script_and_build_validation_url(self):
        parsed = parse_tgc_seal_script(
            _seal_script(
                seal_id="a" * 64,
                stamp="b" * 32,
                base="https://validate.thetgc.ca",
            )
        )
        self.assertEqual(parsed["seal_id"], "a" * 64)
        self.assertEqual(parsed["stamp"], "b" * 32)
        self.assertEqual(
            parsed["validation_base_url"], "https://validate.thetgc.ca/validate"
        )
        url = tgc_register.build_tgc_validation_url(
            "www.Alpha.Example",
            "a" * 64,
            "b" * 32,
            base_url="https://validate.thetgc.ca",
        )
        self.assertEqual(
            url,
            "https://validate.thetgc.ca/validate?domain=www.alpha.example"
            f"&seal_id={'a' * 64}&stamp={'b' * 32}",
        )
        fallback = tgc_register.build_tgc_validation_url(
            "alpha.example",
            "abc",
            base_url="https://spoof.example/validate",
        )
        self.assertTrue(fallback.startswith(VALIDATE_URL + "?"))

    def test_parse_validation_page_and_blocked_validation_evidence(self):
        parsed = parse_tgc_validation_html(
            _validation_html(),
            url=_validation_url("alpha.example"),
            domain="alpha.example",
            retrieved_at=RETRIEVED_AT,
        )
        self.assertEqual(parsed["status"], "valid")
        self.assertEqual(parsed["status_text"], "VALID")
        self.assertEqual(parsed["company_name"], "Alpha Gaming Ltd")
        self.assertEqual(parsed["licence_number"], "0000163")
        self.assertEqual(parsed["licence_type_tokens"], ["b2c"])
        self.assertEqual(parsed["expiry_date"], "2027-06-30")
        self.assertEqual(parsed["registered_websites"], ["alpha.example"])
        self.assertEqual(parsed["address"], "1 Test Street")

        warning = parse_tgc_validation_html(
            _validation_html(status="WARNING")
        )
        self.assertEqual(warning["status"], "warning")
        invalid = parse_tgc_validation_html(
            _validation_html(status="INVALID")
        )
        self.assertEqual(invalid["status"], "invalid")

        with self.assertRaises(SourceBlocked) as ctx:
            parse_tgc_validation_html(
                _aws_challenge_html(),
                url=_validation_url("alpha.example"),
                domain="alpha.example",
                retrieved_at=RETRIEVED_AT,
                status_code=202,
                headers={"x-amzn-waf-action": "challenge"},
            )
        evidence = ctx.exception.evidence
        self.assertEqual(evidence["blocker"], "aws_waf")
        self.assertEqual(evidence["http_status"], 202)
        self.assertEqual(evidence["domain"], "alpha.example")
        self.assertEqual(len(evidence["content_sha256"]), 64)

    def test_verify_tgc_seal_offline_and_live_fetcher(self):
        record = verify_tgc_seal(
            "alpha.example",
            page_html=_operator_page_html(),
            seal_script_html=_seal_script(),
            validation_html=_validation_html(),
            now=NOW,
        )
        self.assertEqual(record["verification_status"], "valid")
        self.assertEqual(record["status"], "valid")
        self.assertEqual(record["company_name"], "Alpha Gaming Ltd")
        self.assertEqual(record["licence_number"], "0000163")
        self.assertTrue(
            tgc_register._is_official_validation_url(record["validation_url"])
        )
        self.assertEqual(record["checked_at"], "2026-12-25T12:00:00+00:00")

        no_seal = verify_tgc_seal(
            "alpha.example", page_html="<html><body>no seal</body></html>", now=NOW
        )
        self.assertEqual(no_seal["verification_status"], "no_seal_found")
        self.assertFalse(no_seal["review_required"])

        blocked = verify_tgc_seal(
            "alpha.example",
            page_html=_operator_page_html(),
            seal_script_html=_seal_script(),
            validation_html=_aws_challenge_html(),
            now=NOW,
        )
        self.assertEqual(blocked["verification_status"], "blocked")
        self.assertEqual(blocked["status"], "blocked")
        self.assertTrue(blocked["review_required"])
        self.assertTrue(blocked["manual_review_required"])
        self.assertEqual(blocked["evidence"]["blocker"], "aws_waf")
        self.assertEqual(blocked["evidence"]["retrieved_at"], "2026-12-25T12:00:00+00:00")
        self.assertEqual(len(blocked["evidence"]["content_sha256"]), 64)

        calls = []

        def fake_fetcher(url, *, timeout):
            calls.append(url)
            if url == "https://alpha.example/":
                return _operator_page_html(), {"content-type": "text/html"}, 200
            if url == SEAL_SCRIPT_URL:
                return _seal_script(), {"content-type": "text/javascript"}, 200
            if url.startswith("https://validate.tobiquefirstnation.ca/validate"):
                return _validation_html(), {"content-type": "text/html"}, 200
            raise AssertionError(url)

        live = verify_tgc_seal("alpha.example", fetcher=fake_fetcher, now=NOW)
        self.assertEqual(live["verification_status"], "valid")
        self.assertEqual(calls[0], "https://alpha.example/")
        self.assertEqual(calls[1], SEAL_SCRIPT_URL)
        self.assertTrue(calls[2].startswith("https://validate.tobiquefirstnation.ca/validate"))

        def blocked_fetcher(url, *, timeout):
            calls.append(url)
            if url == "https://alpha.example/":
                return _operator_page_html(), {"content-type": "text/html"}, 200
            if url == SEAL_SCRIPT_URL:
                return _seal_script(), {"content-type": "text/javascript"}, 200
            return b"", {"x-amzn-waf-action": "challenge", "content-type": "text/html"}, 202

        blocked_live = verify_tgc_seal(
            "alpha.example", fetcher=blocked_fetcher, now=NOW
        )
        self.assertEqual(blocked_live["verification_status"], "blocked")
        self.assertEqual(blocked_live["evidence"]["http_status"], 202)
        self.assertEqual(blocked_live["evidence"]["blocker"], "aws_waf")


class TgcIndexTests(unittest.TestCase):
    def _index(self, seals=None):
        return parse_tgc_register_payload(
            _base_payload(seal_verifications=seals),
            now=NOW,
        )

    def test_build_index_without_seals_keeps_domains_unlinked(self):
        index = self._index()
        self.assertEqual(index["schema"], "tgc_register/1")
        self.assertEqual(index["source_code"], "TGC")
        self.assertEqual(index["as_of_date"], AS_OF)
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        counts = index["counts"]
        self.assertEqual(counts["licensees"], 5)
        self.assertEqual(counts["licences"], 6)
        self.assertEqual(counts["b2b_licences"], 2)
        self.assertEqual(counts["b2c_licences"], 4)
        self.assertEqual(counts["active_licences"], 5)
        self.assertEqual(counts["expired_licences"], 1)
        self.assertEqual(counts["expiry_dates_present"], 6)
        self.assertEqual(counts["licence_numbers_published"], 0)
        self.assertEqual(counts["missing_licence_numbers"], 6)
        self.assertEqual(counts["domains"], 0)
        self.assertEqual(counts["unique_domains"], 0)
        self.assertEqual(counts["seal_verifications"], 0)
        self.assertTrue(index["domain_linking"]["requires_verified_seal"])
        self.assertFalse(index["domain_linking"]["domains_published"])
        self.assertEqual(
            index["domain_linking"]["domain_status"], "requires_verified_seal"
        )
        alpha = next(
            item for item in index["licensees"]
            if item["company_name"] == "Alpha Gaming Ltd"
        )
        self.assertEqual(len(alpha["licences"]), 2)
        self.assertEqual(alpha["licences"][0]["licence_number"], None)
        self.assertEqual(alpha["licences"][0]["status"], "active")
        self.assertEqual(alpha["domains"], [])
        gamma = next(
            item for item in index["licensees"]
            if item["company_name"] == "Gamma Expired Ltd"
        )
        self.assertEqual(gamma["licences"][0]["status"], "expired")
        self.assertTrue(validate_tgc_register(index) == [])
        text = render_tgc_register_text(index)
        for marker in (
            "LICENSEES AND LICENCES",
            "DOMAINS (VERIFIED SEALS ONLY)",
            "verified seal required",
            "SEAL VERIFICATIONS",
            "Alpha Gaming Ltd",
            "number=not published",
        ):
            self.assertIn(marker, text)

    def test_verified_seals_link_domains_and_blocked_seals_do_not(self):
        seals = [
            _verification("alpha.example"),
            _verification(
                "shared.example",
                "Beta Holdings SRL",
                expiry="2027-01-15",
                licence_number="0000200",
            ),
            _verification(
                "shared.example",
                "Zeta Shared Ltd",
                expiry="2027-08-01",
                licence_number="0000300",
                seal_id="d" * 64,
                stamp="e" * 32,
            ),
            _verification("delta.example", "Delta Digital S.R.L.", status="WARNING"),
            _verification("delta2.example", "Delta Digital S.R.L.", status="INVALID"),
            {
                "domain": "blocked.example",
                "validation_url": _validation_url("blocked.example"),
                "response_html": _aws_challenge_html(),
                "http_status": 202,
                "headers": {"x-amzn-waf-action": "challenge"},
                "checked_at": RETRIEVED_AT,
            },
            _verification(
                "spoof.example",
                validation_url="https://spoof.example/validate?domain=spoof.example&seal_id=x",
            ),
        ]
        index = self._index(seals)
        counts = index["counts"]
        self.assertEqual(counts["verified_seal_verifications"], 3)
        self.assertEqual(counts["warning_seal_verifications"], 1)
        self.assertEqual(counts["invalid_seal_verifications"], 1)
        self.assertEqual(counts["blocked_seal_verifications"], 1)
        self.assertEqual(counts["rejected_seal_verifications"], 1)
        self.assertEqual(counts["domains"], 3)
        self.assertEqual(counts["unique_domains"], 2)
        self.assertEqual(counts["domains_with_multiple_holders"], 1)
        self.assertEqual(counts["manual_review_seal_verifications"], 1)

        alpha = next(
            item for item in index["licensees"]
            if item["company_name"] == "Alpha Gaming Ltd"
        )
        alpha_b2c = next(
            item for item in alpha["licences"]
            if "b2c" in item["licence_type_tokens"]
        )
        alpha_b2b = next(
            item for item in alpha["licences"]
            if "b2b" in item["licence_type_tokens"]
        )
        self.assertEqual(alpha_b2c["verified_licence_numbers"], ["0000163"])
        self.assertEqual(alpha_b2c["domain_names"], ["alpha.example"])
        self.assertEqual(alpha["domains"], ["alpha.example"])
        self.assertEqual(alpha_b2b["domain_names"], [])
        link = next(
            item for item in index["licence_domains"]
            if item["domain"] == "alpha.example"
        )
        self.assertEqual(link["licence_number"], "0000163")
        self.assertEqual(link["licence_number_source"], "verified_seal")
        self.assertEqual(link["verification_status"], "verified")
        self.assertTrue(
            link["validation_url"].startswith("https://validate.thetgc.ca/validate?")
        )
        self.assertFalse(link["review_required"])

        shared = next(
            item for item in index["domains"] if item["domain"] == "shared.example"
        )
        self.assertEqual(shared["holder_count"], 2)
        self.assertTrue(shared["is_multi_holder"])
        self.assertTrue(shared["has_verified_seal"])
        self.assertEqual(
            shared["holder_names"],
            ["Beta Holdings SRL", "Zeta Shared Ltd"],
        )

        self.assertFalse(any(
            item["domain"] in {
                "delta.example", "delta2.example", "blocked.example", "spoof.example",
            }
            for item in index["licence_domains"]
        ))
        blocked = next(
            record for record in index["seal_verifications"]
            if record["domain"] == "blocked.example"
        )
        self.assertEqual(blocked["verification_status"], "blocked")
        self.assertTrue(blocked["review_required"])
        self.assertTrue(blocked["manual_review_required"])
        self.assertEqual(blocked["evidence"]["blocker"], "aws_waf")
        self.assertEqual(blocked["evidence"]["http_status"], 202)
        self.assertEqual(len(blocked["evidence"]["content_sha256"]), 64)
        spoof = next(
            record for record in index["seal_verifications"]
            if record["domain"] == "spoof.example"
        )
        self.assertEqual(spoof["verification_status"], "rejected")
        self.assertIn("unofficial_validation_source", spoof["rejection_reasons"])
        self.assertTrue(validate_tgc_register(index) == [])

    def test_seal_matching_rejections_and_conflicts(self):
        seals = [
            _verification(
                "wrongholder.example",
                "Unknown Holder Ltd",
            ),
            _verification(
                "wrongsite.example",
                "Beta Holdings SRL",
                expiry="2027-01-15",
                websites=["beta.example"],
            ),
            _verification(
                "wrongtype.example",
                "Beta Holdings SRL",
                licence_type="B2B",
                expiry="2027-01-15",
            ),
            _verification(
                "wrongexpiry.example",
                "Beta Holdings SRL",
                expiry="2028-01-15",
            ),
            {
                **_verification("ambiguous.example", "Alpha Gaming Ltd"),
                "licence_type": "",
                "licence_type_text": "",
            },
            _verification(
                "expired.example",
                "Gamma Expired Ltd",
                expiry="2025-12-31",
            ),
        ]
        index = self._index(seals)
        by_domain = {
            record["domain"]: record
            for record in index["seal_verifications"]
        }
        self.assertEqual(by_domain["wrongholder.example"]["verification_status"], "rejected")
        self.assertIn(
            "holder_not_in_register",
            by_domain["wrongholder.example"]["rejection_reasons"],
        )
        self.assertEqual(by_domain["wrongsite.example"]["verification_status"], "rejected")
        self.assertIn(
            "domain_not_in_registered_websites",
            by_domain["wrongsite.example"]["rejection_reasons"],
        )
        self.assertEqual(by_domain["wrongtype.example"]["verification_status"], "rejected")
        self.assertIn(
            "licence_type_mismatch",
            by_domain["wrongtype.example"]["rejection_reasons"],
        )
        self.assertEqual(
            by_domain["wrongexpiry.example"]["verification_status"],
            "verified_with_conflicts",
        )
        self.assertIn("expiry_date_mismatch", by_domain["wrongexpiry.example"]["conflicts"])
        self.assertEqual(
            by_domain["ambiguous.example"]["verification_status"],
            "verified_with_conflicts",
        )
        self.assertIn("licence_type_ambiguous", by_domain["ambiguous.example"]["conflicts"])
        self.assertEqual(
            len(by_domain["ambiguous.example"]["matched_licence_ids"]), 2
        )
        self.assertEqual(
            by_domain["expired.example"]["verification_status"],
            "verified_with_conflicts",
        )
        self.assertIn(
            "register_entry_expired_at_observation",
            by_domain["expired.example"]["conflicts"],
        )
        linked_domains = {
            item["domain"] for item in index["licence_domains"]
        }
        self.assertEqual(linked_domains, {
            "wrongexpiry.example", "ambiguous.example", "expired.example",
        })
        self.assertTrue(validate_tgc_register(index) == [])

    def test_content_hash_ignores_cosmetic_changes_and_row_order(self):
        source = parse_tgc_source_payload(_base_payload())
        first_hash, components = compute_tgc_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {
            "documents", "license_holders", "seal_verifications",
        })
        cosmetic = _base_payload(
            rows=list(reversed(DEFAULT_ROWS)),
            comment="\n<!-- cosmetic wrapper -->",
        )
        cosmetic["pages"]["license_holders"]["url"] = "https://example.com/changed"
        cosmetic["pages"]["license_holders"]["sha256"] = "f" * 64
        second_hash, second_components = compute_tgc_content_hash(
            parse_tgc_source_payload(cosmetic)
        )
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        changed_rows = copy.deepcopy(DEFAULT_ROWS)
        changed_rows[0][1] = "2028-01-01"
        changed = _base_payload(rows=changed_rows)
        third_hash, third_components = compute_tgc_content_hash(
            parse_tgc_source_payload(changed)
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(
            third_components["license_holders"], components["license_holders"]
        )
        self.assertEqual(
            third_components["seal_verifications"],
            components["seal_verifications"],
        )

        seal_payload = _base_payload(seal_verifications=[_verification("alpha.example")])
        fourth_hash, fourth_components = compute_tgc_content_hash(
            parse_tgc_source_payload(seal_payload)
        )
        self.assertNotEqual(fourth_hash, first_hash)
        self.assertNotEqual(
            fourth_components["seal_verifications"],
            components["seal_verifications"],
        )


class TgcValidationTests(unittest.TestCase):
    def _index(self, seals=None):
        return parse_tgc_register_payload(
            _base_payload(seal_verifications=seals), now=NOW
        )

    def test_validate_rejects_corrupt_index(self):
        index = self._index()
        index["counts"]["licences"] = 99
        with self.assertRaises(ValidationError) as ctx:
            validate_tgc_register(index)
        self.assertIn("count_mismatch:licences", str(ctx.exception))

        index = self._index()
        index["licensees"][0]["licences"][0]["licence_number"] = "0000001"
        with self.assertRaises(ValidationError) as ctx:
            validate_tgc_register(index)
        self.assertIn("unexpected_licence_number:licences:", str(ctx.exception))

        index = self._index()
        index["licensees"][0]["licences"][0]["status"] = "expired"
        with self.assertRaises(ValidationError) as ctx:
            validate_tgc_register(index)
        self.assertIn("invalid_status:licences:", str(ctx.exception))

        index = self._index()
        index["tables"]["license_holders"]["present"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_tgc_register(index)
        self.assertIn("missing_required_page:license_holders", str(ctx.exception))

        index = self._index()
        index["domain_linking"]["requires_verified_seal"] = False
        with self.assertRaises(ValidationError) as ctx:
            validate_tgc_register(index)
        self.assertIn("invalid_domain_linking_policy", str(ctx.exception))

        index = self._index([
            {
                "domain": "blocked.example",
                "validation_url": _validation_url("blocked.example"),
                "response_html": _aws_challenge_html(),
                "http_status": 202,
                "headers": {"x-amzn-waf-action": "challenge"},
            }
        ])
        index["seal_verifications"][0]["evidence"].pop("content_sha256")
        with self.assertRaises(ValidationError) as ctx:
            validate_tgc_register(index)
        self.assertIn("incomplete_blocked_evidence:", str(ctx.exception))

        index = self._index([_verification("alpha.example")])
        index["seal_verifications"][0]["validation_url"] = "https://spoof.example/validate"
        with self.assertRaises(ValidationError) as ctx:
            validate_tgc_register(index)
        self.assertIn("unofficial_validation_source:", str(ctx.exception))

    def test_validate_rejects_drop_ratio_and_reports_decrease(self):
        previous = self._index()
        short_rows = [DEFAULT_ROWS[0], DEFAULT_ROWS[2], DEFAULT_ROWS[3], DEFAULT_ROWS[4]]
        current = parse_tgc_register_payload(
            _base_payload(rows=short_rows), now=NOW
        )
        with self.assertRaises(ValidationError) as ctx:
            validate_tgc_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:licences", str(ctx.exception))
        warnings = validate_tgc_register(current, previous, max_drop_ratio=0.95)
        self.assertIn("count_decreased:licences:6->4", warnings)


class TgcFetchTests(unittest.TestCase):
    def test_fetch_page_detects_challenge_and_retries_rate_limit(self):
        with mock.patch.object(
            tgc_register,
            "_http_get_once",
            return_value=(
                _cloudflare_challenge_html().encode("utf-8"),
                {"cf-mitigated": "challenge", "content-type": "text/html"},
                403,
            ),
        ):
            with self.assertRaises(SourceBlocked) as ctx:
                tgc_register._fetch_page_with_retries(
                    REGISTER_URL, timeout=5, max_retries=2
                )
        self.assertEqual(ctx.exception.reason, "challenge_detected:cloudflare")
        self.assertEqual(ctx.exception.evidence["http_status"], 403)
        self.assertEqual(ctx.exception.evidence["blocker"], "cloudflare")
        self.assertIn("Just a moment", ctx.exception.evidence["raw_html"])

        with mock.patch.object(
            tgc_register,
            "_http_get_once",
            return_value=(
                b"",
                {"x-amzn-waf-action": "challenge", "content-type": "text/html"},
                202,
            ),
        ):
            with self.assertRaises(SourceBlocked) as ctx:
                tgc_register._fetch_page_with_retries(
                    VALIDATE_URL, timeout=5, max_retries=2
                )
        self.assertEqual(ctx.exception.reason, "challenge_detected:aws_waf")
        self.assertEqual(ctx.exception.evidence["http_status"], 202)

        good = _register_html().encode("utf-8")
        responses = [
            (b"", {"retry-after": "0.01"}, 429),
            (good, {"content-type": "text/html; charset=UTF-8"}, 200),
        ]

        def fake_http(url, *, timeout):
            return responses.pop(0)

        sleep_calls = []
        with mock.patch.object(
            tgc_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            tgc_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            text, headers, status, raw = tgc_register._fetch_page_with_retries(
                REGISTER_URL, timeout=5, max_retries=2
            )
        self.assertEqual(status, 200)
        self.assertEqual(raw, good)
        self.assertIn("Alpha Gaming Ltd", text)
        self.assertEqual(headers["content-type"], "text/html; charset=UTF-8")
        self.assertEqual(sleep_calls, [0.01])

        with mock.patch.object(
            tgc_register,
            "_http_get_once",
            return_value=(b"<html>unexpected</html>", {"content-type": "text/html"}, 200),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                tgc_register._fetch_page_with_retries(
                    REGISTER_URL, timeout=5, max_retries=0
                )
        self.assertIn("unexpected_response:page:license_holders", str(ctx.exception))

        with mock.patch.object(
            tgc_register,
            "_http_get_once",
            return_value=(b"{}", {"content-type": "application/json"}, 200),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                tgc_register._fetch_page_with_retries(
                    REGISTER_URL, timeout=5, max_retries=0
                )
        self.assertIn("unexpected_content_type:page:license_holders", str(ctx.exception))

    def test_fetch_payload_returns_page_metadata(self):
        html = _register_html().encode("utf-8")
        with mock.patch.object(
            tgc_register,
            "_http_get_once",
            return_value=(html, {"content-type": "text/html; charset=UTF-8"}, 200),
        ):
            fetched = fetch_tgc_payload(timeout=5, max_retries=0)
        page = fetched["pages"]["license_holders"]
        self.assertEqual(page["url"], REGISTER_URL)
        self.assertEqual(page["http_status"], 200)
        self.assertEqual(len(page["sha256"]), 64)
        self.assertEqual(len(fetched["requests"]), 1)
        index = parse_tgc_register_payload(fetched, now=NOW)
        self.assertEqual(index["counts"]["licences"], 6)
        validate_tgc_register(index)


class TgcPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "tgc"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        summary = refresh_tgc_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
            keep_raw=True,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["counts"]["licences"], 6)
        self.assertEqual(summary["counts"]["domains"], 0)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], "tgc_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "tgc")
        self.assertEqual(latest["source_code"], "TGC")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["retrieved_at"], "2026-12-25T12:00:00+00:00")
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents", "license_holders", "seal_verifications",
        })
        self.assertEqual(latest["source_url"], REGISTER_URL)
        self.assertIn(REGISTER_URL, latest["source_urls"])
        self.assertTrue(latest["files"]["raw_dir"])
        raw_dir = self.root / latest["files"]["raw_dir"]
        self.assertTrue((raw_dir / "pages" / "license_holders.html").is_file())
        self.assertTrue((raw_dir / "pages.json").is_file())
        self.assertTrue((raw_dir / "requests.json").is_file())
        self.assertTrue((raw_dir / "seal_verifications.json").is_file())

        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["schema"], "tgc_register/1")
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["counts"]["licences"], 6)
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        for marker in (
            "LICENSEES AND LICENCES",
            "DOMAINS (VERIFIED SEALS ONLY)",
            "SEAL VERIFICATIONS",
            "Alpha Gaming Ltd",
            "verified seal required",
        ):
            self.assertIn(marker, text)
        self.assertEqual(
            [json.loads(line)["status"] for line in (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()],
            ["published"],
        )
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_with_verified_and_blocked_seals(self):
        seals = [
            _verification("alpha.example"),
            {
                "domain": "blocked.example",
                "validation_url": _validation_url("blocked.example"),
                "response_html": _aws_challenge_html(),
                "http_status": 202,
                "headers": {"x-amzn-waf-action": "challenge"},
                "checked_at": RETRIEVED_AT,
            },
        ]
        summary = refresh_tgc_register(
            output_root=self.root,
            payload=_base_payload(seal_verifications=seals),
            now=NOW,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["counts"]["verified_seal_verifications"], 1)
        self.assertEqual(summary["counts"]["blocked_seal_verifications"], 1)
        self.assertEqual(summary["counts"]["domains"], 1)
        self.assertEqual(len(summary["blocked_evidence"]), 1)
        blocked = summary["blocked_evidence"][0]
        self.assertTrue((self.root / blocked["evidence_json"]).is_file())
        self.assertTrue((self.root / blocked["evidence_html"]).is_file())
        evidence = json.loads(
            (self.root / blocked["evidence_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(evidence["blocker"], "aws_waf")
        self.assertEqual(evidence["http_status"], 202)
        self.assertEqual(len(evidence["content_sha256"]), 64)
        queue_lines = (self.root / "manual_review_queue.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(queue_lines), 1)
        queue = json.loads(queue_lines[0])
        self.assertEqual(queue["kind"], "seal_verification_blocked")
        self.assertEqual(queue["domain"], "blocked.example")
        self.assertEqual(queue["status"], "open")
        self.assertTrue(queue["review_required"])
        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(
            index["seal_verifications"][1]["verification_status"], "blocked"
        )
        self.assertTrue(index["licence_domains"][0]["validation_url"].startswith("https://validate.thetgc.ca/"))

    def test_refresh_blocked_register_retains_evidence_and_queues_review(self):
        payload = {
            "source_url": REGISTER_URL,
            "retrieved_at": RETRIEVED_AT,
            "pages": {
                "license_holders": {
                    "url": REGISTER_URL,
                    "html": _cloudflare_challenge_html(),
                    "http_status": 403,
                    "headers": {
                        "cf-mitigated": "challenge",
                        "server": "cloudflare",
                        "content-type": "text/html",
                    },
                }
            },
        }
        with self.assertRaises(SourceBlocked) as ctx:
            refresh_tgc_register(
                output_root=self.root, payload=payload, now=NOW
            )
        self.assertEqual(ctx.exception.reason, "challenge_detected:cloudflare")
        self.assertFalse((self.root / "latest.json").exists())
        blocked_files = sorted((self.root / "blocked").glob("*"))
        self.assertEqual(len(blocked_files), 2)
        evidence_json = next(path for path in blocked_files if path.suffix == ".json")
        evidence_html = next(path for path in blocked_files if path.suffix == ".html")
        evidence = json.loads(evidence_json.read_text(encoding="utf-8"))
        self.assertEqual(evidence["blocker"], "cloudflare")
        self.assertEqual(evidence["http_status"], 403)
        self.assertEqual(evidence["kind"], "register_refresh")
        self.assertEqual(evidence["raw_html_file"], f"blocked/{evidence_html.name}")
        self.assertIn("Just a moment", evidence_html.read_text(encoding="utf-8"))
        self.assertEqual(len(evidence["content_sha256"]), 64)

        queue_lines = (self.root / "manual_review_queue.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(queue_lines), 1)
        queue = json.loads(queue_lines[0])
        self.assertEqual(queue["kind"], "register_blocked")
        self.assertEqual(queue["status"], "open")
        self.assertEqual(queue["url"], REGISTER_URL)
        self.assertEqual(queue["blocker"], "cloudflare")
        self.assertTrue(queue["review_required"])
        failed = json.loads(
            next((self.root / "failed").glob("*.json")).read_text(encoding="utf-8")
        )
        self.assertEqual(failed["status"], "blocked")
        self.assertEqual(failed["blocker"], "cloudflare")
        run_log = json.loads(
            (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()[0]
        )
        self.assertEqual(run_log["status"], "blocked")

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_tgc_register(
            output_root=self.root,
            payload=_base_payload(seal_verifications=[_verification("alpha.example")]),
            now=NOW,
        )
        second_payload = _base_payload(
            rows=list(reversed(DEFAULT_ROWS)),
            comment="\n<!-- cosmetic -->",
            seal_verifications=[_verification("alpha.example")],
        )
        second_payload["pages"]["license_holders"]["url"] = "https://example.com/changed"
        second_payload["pages"]["license_holders"]["sha256"] = "e" * 64
        second = refresh_tgc_register(
            output_root=self.root,
            payload=second_payload,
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
        self.assertEqual(
            [json.loads(line)["status"] for line in (self.root / "runs.jsonl").read_text(encoding="utf-8").splitlines()],
            ["published", "unchanged"],
        )

    def test_refresh_changed_content_publishes_changes(self):
        first = refresh_tgc_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        changed_rows = copy.deepcopy(DEFAULT_ROWS)
        changed_rows[2][1] = "2026-12-01"
        changed_seals = [_verification("alpha.example")]
        second = refresh_tgc_register(
            output_root=self.root,
            payload=_base_payload(
                rows=changed_rows,
                seal_verifications=changed_seals,
            ),
            now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["licence_expiry_change_count"], 1)
        self.assertEqual(changes["licence_expiry_changes"][0]["company_name"], "Beta Holdings SRL")
        self.assertEqual(changes["licence_status_change_count"], 1)
        self.assertEqual(changes["seal_verifications_added_count"], 1)
        self.assertEqual(changes["domain_links_added_count"], 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])
        self.assertEqual(latest["counts"]["expired_licences"], 2)

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_tgc_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        smaller = _base_payload(rows=DEFAULT_ROWS[:2])
        with self.assertRaises(ValidationError) as ctx:
            refresh_tgc_register(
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
        broken["pages"].pop("license_holders")
        with self.assertRaises(ValidationError) as ctx:
            refresh_tgc_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertIn("missing_page:license_holders", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        def failing_fetcher():
            raise SourceUnavailable("fetch_failed:page:license_holders")

        with self.assertRaises(SourceUnavailable):
            refresh_tgc_register(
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

    def test_fetcher_blocked_keeps_previous_snapshot(self):
        refresh_tgc_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        def blocked_fetcher():
            evidence = tgc_register._blocked_evidence(
                url=REGISTER_URL,
                raw_html=_cloudflare_challenge_html(),
                status_code=403,
                headers={"cf-mitigated": "challenge"},
                blocker="cloudflare",
                reason="challenge_detected:cloudflare",
                retrieved_at=RETRIEVED_AT,
                kind="register_refresh",
            )
            raise SourceBlocked("challenge_detected:cloudflare", evidence=evidence)

        with self.assertRaises(SourceBlocked):
            refresh_tgc_register(
                output_root=self.root,
                fetcher=blocked_fetcher,
                now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(len(list((self.root / "blocked").glob("*.json"))), 1)
        self.assertEqual(len((self.root / "manual_review_queue.jsonl").read_text(encoding="utf-8").splitlines()), 1)

    def test_fetcher_mode_and_cli_payload(self):
        payload = _base_payload(seal_verifications=[_verification("alpha.example")])
        summary = refresh_tgc_register(
            output_root=self.root,
            fetcher=lambda: payload,
            seal_verifications=[],
            now=NOW,
        )
        self.assertEqual(summary["status"], "published")
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["fetch_mode"], "fetcher")

        payload_path = Path(self.tmp.name) / "payload.json"
        payload_path.write_text(json.dumps(payload), encoding="utf-8")
        other_root = Path(self.tmp.name) / "tgc-cli"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([
                "--output-root", str(other_root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 0)
        output = json.loads(stdout.getvalue())
        self.assertEqual(output["status"], "published")
        self.assertEqual(output["counts"]["domains"], 1)

        blocked_payload = {
            "source_url": REGISTER_URL,
            "pages": {
                "license_holders": {
                    "url": REGISTER_URL,
                    "html": _cloudflare_challenge_html(),
                    "http_status": 403,
                    "headers": {"cf-mitigated": "challenge"},
                }
            },
        }
        blocked_path = Path(self.tmp.name) / "blocked.json"
        blocked_path.write_text(json.dumps(blocked_payload), encoding="utf-8")
        blocked_root = Path(self.tmp.name) / "tgc-blocked"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main([
                "--output-root", str(blocked_root),
                "--payload-path", str(blocked_path),
            ])
        self.assertEqual(code, 1)
        error = json.loads(stderr.getvalue())
        self.assertEqual(error["status"], "failed")
        self.assertIn("challenge_detected:cloudflare", error["reason"])
        self.assertTrue((blocked_root / "manual_review_queue.jsonl").is_file())


class TgcAdapterTests(unittest.TestCase):
    def test_adapter_matches_by_name_without_linking_unverified_domain(self):
        result = TobiqueAdapter().collect(
            "alpha.example",
            ["Alpha Gaming Ltd"],
            html=_register_html(),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 2)
        record = next(
            item for item in result["records"]
            if item["license_number"] is None
            and item["metadata"]["is_b2c"]
        )
        self.assertIsNone(record["license_number"])
        self.assertEqual(record["domains"], [])
        self.assertEqual(record["expiry_date"], "2027-06-30")
        self.assertFalse(record["metadata"]["verified_seal"])
        self.assertTrue(
            record["metadata"]["domain_linking"]["requires_verified_seal"]
        )
        self.assertIn(
            "domain_not_linked_without_verified_seal", result["warnings"]
        )

    def test_adapter_links_domain_only_with_verified_seal(self):
        result = TobiqueAdapter().collect(
            "alpha.example",
            [],
            html=_register_html(),
            seal_verification=_verification("alpha.example"),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        record = result["records"][0]
        self.assertEqual(record["holder_name"], "Alpha Gaming Ltd")
        self.assertEqual(record["license_number"], "0000163")
        self.assertEqual(record["domains"], ["alpha.example"])
        self.assertEqual(record["entity_match_basis"], "domain")
        self.assertTrue(record["metadata"]["verified_seal"])
        self.assertEqual(
            record["metadata"]["verified_seal_links"][0]["verification_status"],
            "verified",
        )

        blocked = TobiqueAdapter().collect(
            "alpha.example",
            [],
            html=_register_html(),
            seal_verification={
                "domain": "alpha.example",
                "validation_url": _validation_url("alpha.example"),
                "response_html": _aws_challenge_html(),
                "http_status": 202,
                "headers": {"x-amzn-waf-action": "challenge"},
            },
        )
        self.assertEqual(blocked["status"], "no_match")
        self.assertIn(
            "seal_verification_blocked:alpha.example", blocked["warnings"]
        )

    def test_adapter_blocked_register_returns_unavailable(self):
        result = TobiqueAdapter().collect(
            "alpha.example",
            [],
            html=_cloudflare_challenge_html(),
        )
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("challenge_detected:cloudflare", result["reason"])
        self.assertIn("blocked_requires_manual_review", result["warnings"])

    def test_tgc_routing_source_authenticity(self):
        verified = source_authenticity(
            "tgc",
            "https://validate.thetgc.ca/validate?domain=alpha.example&seal_id=x",
        )
        self.assertTrue(verified["verified"])
        seal_asset = source_authenticity(
            "tgc", "https://x.seals.thetgc.ca/tfn-seal.js"
        )
        self.assertTrue(seal_asset["verified"])
        mismatch = source_authenticity("tgc", "https://spoof.example/validate")
        self.assertFalse(mismatch["verified"])


if __name__ == "__main__":
    unittest.main()
