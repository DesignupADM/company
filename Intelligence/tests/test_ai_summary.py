"""Tests for the DeepSeek company-intelligence summary stage."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from Intelligence.ai_summary import (
    SYSTEM_PROMPT,
    build_ai_context,
    build_short_summary,
    run_ai_summary,
)


class AiSummaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.analysis = Path(tmp.name) / "analysis"
        self.report = {
            "domain": "example.com",
            "tech_stack": {
                "detected_technologies": ["angular", "cloudflare"],
                "signals": {
                    "html_scripts": ["<html>RAW_HTML_LEAK_MARKER</html>"],
                    "har_headers": {"cookie": "DEEPSEEK_LEAK_MARKER"},
                    "react": [{"source": "html_script", "matches": ["RAW_HTML_LEAK_MARKER"]}],
                },
            },
            "dns_infra": {
                "records": {"dns_example.com": {"a": ["1.2.3.4"]}},
                "infra": {
                    "has_mail_exchange": True,
                    "mail_exchanges": ["mx.example.com"],
                    "mail_providers": ["Example Mail"],
                    "has_spf": True,
                    "has_dmarc": True,
                    "has_ns": True,
                    "nameservers": ["ns1.example.com"],
                    "dns_providers": ["Example DNS"],
                    "has_a": True,
                    "ip_addresses": ["1.2.3.4"],
                    "has_aaaa": False,
                    "ipv6_addresses": [],
                    "has_cname": False,
                    "cname_targets": [],
                    "has_tls": True,
                    "tls": {
                        "protocol": "TLSv1.3",
                        "cipher": "TLS_AES_128_GCM_SHA256",
                        "issuer": {"commonName": "Example CA"},
                        "not_after": "2027-01-01T00:00:00+00:00",
                        "days_until_expiry": 30,
                    },
                },
            },
            "seo_content": {
                "page_title": "Example",
                "headings": {"h1": ["Welcome"]},
                "meta": {"description": "Example description"},
                "og_tags": {"og:site_name": "Example"},
                "twitter_cards": {"twitter:site": "@example"},
                "json_ld": [],
            },
            "igaming_stack": {
                "schema": "igaming_stack/1",
                "registry": {"rule_count": 308, "provider_count": 159},
                "coverage": {
                    "captures_total": 1,
                    "completed_captures": 1,
                    "restricted_captures": 0,
                    "incomplete_captures": 0,
                    "scopes": ["home"],
                    "catalogue_rows": 0,
                },
                "evidence_state_counts": {"asset_delivered": 1},
                "provider_summary": {"Google": {"components": ["tag_container"]}},
                "findings": [{
                    "capture_id": "network_example.com",
                    "scope": "home",
                    "provider": "Google",
                    "component": "tag_container",
                    "category": "analytics",
                    "state": "asset_delivered",
                    "review_required": True,
                    "signals": [{"rule": "gtm", "observations": ["script_tag"]}],
                }],
                "review_queue": [{
                    "type": "component_observation",
                    "provider": "Google",
                    "component": "tag_container",
                    "state": "asset_delivered",
                    "scope": "home",
                    "next_action": "verify role",
                }],
                "warnings": [],
                "history": {"baseline": True, "comparison": None},
                "limitations": ["Passive evidence only."],
                "captures": [{"capture_id": "network_example.com", "findings": []}],
            },
            "metadata": {
                "generated_at": "2026-12-23T00:00:00+00:00",
                "analyzers_run": ["tech_stack", "dns_infra", "seo_content", "igaming_stack"],
            },
        }

    def test_context_projects_only_derived_report_fields(self):
        context = build_ai_context(self.report, company_name="Example Co")
        serialized = json.dumps(context)

        self.assertNotIn("RAW_HTML_LEAK_MARKER", serialized)
        self.assertNotIn("DEEPSEEK_LEAK_MARKER", serialized)
        self.assertNotIn("html_scripts", serialized)
        self.assertNotIn("har_headers", serialized)
        self.assertNotIn('"captures":', serialized)
        self.assertNotIn('"capture_id": "network_example.com"', json.dumps(context["igaming_stack"].get("captures")))
        self.assertEqual(context["company"]["name"], "Example Co")
        self.assertEqual(context["technology_stack"]["detected_technologies"], ["angular", "cloudflare"])
        self.assertEqual(context["infrastructure"]["mail_exchanges"], ["mx.example.com"])
        self.assertTrue(context["infrastructure"]["has_tls"])
        self.assertEqual(context["igaming_stack"]["findings"][0]["provider"], "Google")

    def test_context_cross_links_matched_hosts_and_failed_paths(self):
        report = {
            "domain": "thrill.com",
            "tech_stack": {
                "detected_technologies": ["fastly", "fastly-bot-protection"],
                "signals": {
                    "fastly": [{"source": "har_header", "name": "x-fs-cd"}],
                    "fastly-bot-protection": [
                        {"source": "har_url", "marker": "_fs-ch-"}
                    ],
                },
            },
            "igaming_stack": {
                "findings": [{
                    "provider": "BETBY",
                    "component": "sportsbook",
                    "state": "redirect_followed",
                    "signals": [{
                        "rule": "betby_bt_renderer",
                        "observations": ["redirect_followed"],
                    }],
                }],
            },
            "network_summary": {
                "total_entries": 4,
                "external_hosts": [
                    {
                        "host": "start26.sptpub.com",
                        "requests": 1,
                        "status_counts": {"200": 1},
                        "mime_types": [["text/javascript", 1]],
                    },
                    {
                        "host": "thrill.sptpub.com",
                        "requests": 1,
                        "status_counts": {"302": 1},
                        "mime_types": [["text/html", 1]],
                    },
                    {
                        "host": "fonts.googleapis.com",
                        "requests": 1,
                        "status_counts": {"200": 1},
                        "mime_types": [["text/css", 1]],
                    },
                ],
                "failed_requests": [{
                    "host": "thrill.com",
                    "path": "/_fs-ch-1T1wmsGaOgGaSxcX/pat",
                    "method": "POST",
                    "status": "401",
                    "count": 1,
                }],
            },
        }
        context = build_ai_context(report, company_name="Thrill")
        network = context["network_observation"]
        by_host = {row["host"]: row for row in network["external_hosts"]}

        for host in ("start26.sptpub.com", "thrill.sptpub.com"):
            self.assertEqual(by_host[host]["matched_providers"], ["BETBY"])
            self.assertEqual(by_host[host]["classification"], "matched")
        self.assertEqual(
            by_host["fonts.googleapis.com"]["classification"], "unclassified"
        )
        self.assertNotIn("matched_providers", by_host["fonts.googleapis.com"])
        self.assertEqual(
            network["matched_hosts"]["thrill.sptpub.com"]["providers"], ["BETBY"]
        )
        failed = network["failed_requests"][0]
        self.assertEqual(
            failed["matched_technologies"], ["fastly-bot-protection"]
        )

    def test_context_cross_links_vendor_subdomains_and_failed_hosts(self):
        report = {
            "domain": "lussurio1.com",
            "igaming_stack": {
                "findings": [
                    {
                        "provider": "Customer.io",
                        "component": "web_tracking",
                        "state": "asset_delivered",
                        "signals": [{"rule": "cio_eu"}],
                    },
                    {
                        "provider": "LiveChat",
                        "component": "customer_support",
                        "state": "asset_delivered",
                        "signals": [{"rule": "livechat"}],
                    },
                    {
                        "provider": "Gist",
                        "component": "onsite_messaging",
                        "state": "redirect_followed",
                        "signals": [{"rule": "gist_web_loader"}],
                    },
                ],
            },
            "network_summary": {
                "total_entries": 5,
                "external_hosts": [
                    {"host": "track-eu.customer.io", "requests": 1,
                     "status_counts": {"-1": 1}, "mime_types": [["x-unknown", 1]]},
                    {"host": "api.livechatinc.com", "requests": 2,
                     "status_counts": {"200": 2}, "mime_types": [["application/javascript", 2]]},
                    {"host": "consumer.cloud.gist.build", "requests": 1,
                     "status_counts": {"200": 1}, "mime_types": [["application/javascript", 1]]},
                ],
                "failed_requests": [{
                    "host": "track-eu.customer.io",
                    "path": "/events/page.gif",
                    "method": "GET",
                    "status": "-1",
                    "count": 1,
                }],
            },
        }
        context = build_ai_context(report, company_name="Lussurio")
        network = context["network_observation"]
        by_host = {row["host"]: row for row in network["external_hosts"]}
        self.assertEqual(by_host["track-eu.customer.io"]["matched_providers"], ["Customer.io"])
        self.assertEqual(by_host["api.livechatinc.com"]["matched_providers"], ["LiveChat"])
        self.assertEqual(by_host["consumer.cloud.gist.build"]["matched_providers"], ["Gist"])
        failed = network["failed_requests"][0]
        self.assertEqual(failed["matched_providers"], ["Customer.io"])

    def test_context_projects_igaming_json_catalogue_summary(self):
        report = {
            "domain": "lussurio1.com",
            "igaming_stack": {
                "findings": [],
                "provider_summary": {},
                "review_queue": [],
                "coverage": {},
                "json_catalogue": {
                    "rules": ["json_storefront_producer_list", "json_storefront_lobby_games"],
                    "records": 439,
                    "unique_suppliers": 113,
                    "suppliers": ["AMATIC", "EVOLUTION"],
                    "unique_titles": 236,
                    "titles": ["Le Viking"],
                    "unique_pairs": 240,
                    "pairs": [{"supplier": "HACKSAW", "title": "Le Viking"}],
                },
            },
        }
        context = build_ai_context(report, company_name="Lussurio")
        json_catalogue = context["igaming_stack"]["json_catalogue"]
        self.assertEqual(json_catalogue["records"], 439)
        self.assertEqual(json_catalogue["unique_pairs"], 240)
        self.assertEqual(
            json_catalogue["pairs"],
            [{"supplier": "HACKSAW", "title": "Le Viking"}],
        )
        self.assertIn("json_catalogue", SYSTEM_PROMPT)

    def test_context_projects_entity_resolution_contextual_regulatory_and_coverage(self):
        report = {
            "domain": "thrill.com",
            "entity_resolution": {
                "schema": "entity_resolution/1",
                "primary_entity": {
                    "entity_id": "thrill.com:gravity-unleashed-limitada",
                    "name": "Gravity Unleashed Limitada",
                    "jurisdictions": ["Costa Rica"],
                    "registration_numbers": ["3-102-923055"],
                },
                "entities": [{
                    "entity_id": "thrill.com:gravity-unleashed-limitada",
                    "name": "Gravity Unleashed Limitada",
                    "is_primary": True,
                }],
                "brands": ["Thrill"],
                "domains": ["thrill.com"],
                "licenses": [{
                    "license_number": "ALSI-202506019-FI1",
                    "holder_name": "Gravity Unleashed Limitada",
                    "verification_status": "official_register_match",
                    "source_url": "https://anjouangaming.com/public-register/license-register/",
                }],
                "relationships": [{
                    "type": "uses_provider",
                    "target": "BETBY",
                    "confidence": "medium",
                }],
                "people": [{
                    "name": "Byron Petzer",
                    "role": "Founder",
                    "status": "current_claimed",
                    "is_current": True,
                    "decision_maker_candidate": True,
                }],
                "funding": {
                    "funding_rounds": [{"round": "Seed", "amount": "EUR 1M"}],
                    "excluded_funding_rounds": [{
                        "round": "Seed (different entity: Thrill Pte Ltd, not thrill.com)",
                        "reason": "unrelated_entity_marker:different entity",
                    }],
                    "excluded_count": 1,
                    "status_notes": [],
                    "known_investors": [],
                },
                "excluded_research_claims": [{
                    "direction": "funding",
                    "field": "funding_rounds[1]",
                    "reason": "unrelated_entity_marker:different entity",
                }],
                "evidence_summary": {"total": 3},
                "warnings": ["unrelated_research_claims_excluded"],
            },
            "contextual_evidence": {
                "schema": "contextual_evidence/1",
                "status": "completed",
                "totals": {"substantive_pages": 1, "robots_files_ignored": 1},
                "provider_summary": {
                    "Playtech": {
                        "provider": "Playtech",
                        "registry_provider": "Playtech",
                        "in_registry": True,
                        "labels": ["Playtech"],
                        "listing_types": ["marketing_studio_list"],
                        "scopes": ["casino"],
                        "markets": ["en-gb"],
                    }
                },
                "structured_entities": [{"name": "Example", "legal_name": "Example Ltd"}],
                "pages": [{"page_url": "https://example.com/", "scope": "home"}],
            },
            "regulatory": {
                "schema": "regulatory/1",
                "status": "collected",
                "summary": {"record_count": 1},
                "records": [{
                    "source_id": "anjouan",
                    "source_name": "Anjouan Gaming Authority",
                    "jurisdiction": "Anjouan",
                    "holder_name": "Gravity Unleashed Limitada",
                    "license_number": "ALSI-202506019-FI1",
                    "status": "valid",
                    "domains": ["thrill.com"],
                    "evidence_state": "regulatory_verification",
                    "verification_status": "official_register_match",
                    "entity_match_basis": "domain",
                    "entity_match_confidence": "high",
                }],
                "source_results": [{"source_id": "anjouan", "status": "completed"}],
            },
            "coverage": {
                "schema": "coverage/1",
                "status": "partial",
                "substantive_pages_total": 2,
                "substantive_pages_completed": 1,
                "restricted_captures": 1,
                "robots_files_ignored": 1,
                "substantive_page_coverage": 0.5,
                "collection_success": True,
            },
            "metadata": {"generated_at": "2026-12-24T00:00:00+00:00"},
        }
        context = build_ai_context(report, company_name="Thrill")
        self.assertEqual(
            context["entity_resolution"]["primary_entity"]["name"],
            "Gravity Unleashed Limitada",
        )
        self.assertEqual(
            context["entity_resolution"]["funding"]["excluded_funding_rounds"][0]["reason"],
            "unrelated_entity_marker:different entity",
        )
        self.assertEqual(context["coverage"]["status"], "partial")
        self.assertEqual(context["contextual_evidence"]["provider_summary"]["Playtech"]["in_registry"], True)
        self.assertEqual(context["regulatory"]["records"][0]["verification_status"], "official_register_match")
        self.assertIn("excluded_funding_rounds", SYSTEM_PROMPT)
        self.assertIn("contextual_evidence", SYSTEM_PROMPT)
        self.assertIn("robots.txt", SYSTEM_PROMPT)
        serialized = json.dumps(context)
        self.assertNotIn("RAW_HTML", serialized)

    @patch("requests.post")
    def test_deepseek_request_writes_txt_and_metadata(self, mock_post):
        response = Mock(status_code=200)
        response.json.return_value = {
            "model": "deepseek-chat",
            "choices": [{"message": {"content": "COMPANY SNAPSHOT\nExample Co\n"}}],
            "usage": {"total_tokens": 42},
        }
        mock_post.return_value = response

        metadata = run_ai_summary(
            self.report,
            self.analysis,
            company_name="Example Co",
            api_key="test-key",
            base_url="https://api.deepseek.com",
        )

        self.assertEqual(metadata["status"], "completed")
        self.assertEqual(metadata["output_file"], "company_intelligence.txt")
        self.assertEqual(metadata["usage"], {"total_tokens": 42})
        txt = (self.analysis / "company_intelligence.txt").read_text(encoding="utf-8")
        self.assertTrue(txt.startswith("SHORT SUMMARY"))
        self.assertIn("COMPANY SNAPSHOT", txt)
        saved = json.loads((self.analysis / "ai_analysis.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "completed")

        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], "https://api.deepseek.com/chat/completions")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(kwargs["json"]["model"], "deepseek-chat")
        prompt_text = json.dumps(kwargs["json"]["messages"])
        self.assertNotIn("RAW_HTML_LEAK_MARKER", prompt_text)
        self.assertNotIn("DEEPSEEK_LEAK_MARKER", prompt_text)

    def test_short_summary_lists_company_permits_lead_studios_tools_unknowns(self):
        report = {
            "domain": "betlive.com",
            "entity_resolution": {
                "primary_entity": {
                    "name": "Betlive LLC",
                    "jurisdictions": ["Georgia"],
                    "registration_numbers": ["404983238 (Georgian identification/VAT code)"],
                    "entity_match_confidence": "medium",
                }
            },
            "regulatory": {
                "records": [{
                    "source_id": "georgia_revenue_service",
                    "license_number": "19-10/003",
                    "license_type": "სისტემურ-ელექტრონული ფორმით სამორინის თამაშობების ორგანიზება",
                    "activities": ["Systemic-electronic casino games"],
                    "metadata": {"permit_class_english": "Systemic-electronic casino games"},
                    "issue_date": "2024-06-27",
                    "expiry_date": "2029-06-26",
                    "status": "listed",
                    "verification_status": "official_register_match",
                }]
            },
            "contextual_evidence": {
                "terms_findings": {
                    "pages_checked": 1,
                    "company_ids": ["404983238", "405323948"],
                    "permit_numbers": ["19-11/010", "19-10/003"],
                    "legal_entity_mentions": ["შპს „ბეთლაივის“"],
                    "latin_legal_entity_mentions": [],
                    "checks": {"has_company_id": True, "has_legal_entity_mention": True, "has_permit_reference": True},
                }
            },
            "igaming_stack": {
                "findings": [{
                    "provider": "Sportradar",
                    "component": "sports_widget",
                    "state": "request_blocked",
                    "signals": [{"rule": "sr", "observations": ["http_403"]}],
                }]
            },
            "provider_resolution": {
                "providers": {
                    "Playson": {
                        "kind": "game_supplier",
                        "operator_listing_status": "listed_by_operator_not_technically_confirmed",
                        "relationship_stages": {"technical_delivery": "not_observed"},
                    },
                    "Amusnet": {
                        "kind": "game_supplier",
                        "operator_listing_status": "not_observed",
                        "relationship_stages": {"technical_delivery": "observed"},
                    },
                    "Veriff": {
                        "kind": "technology_provider",
                        "relationship_stages": {"technical_delivery": "observed"},
                    },
                }
            },
            "coverage": {"status": "partial", "missing_scopes": ["payments"]},
            "page_discovery": {
                "priorities": [{
                    "priority": 5,
                    "category": "payments_deposits_withdrawals",
                    "label": "Payments, deposits and withdrawals",
                    "status": "login_required_or_private",
                    "robots_disallowed_paths": ["/ka/payments"],
                }]
            },
        }
        summary = build_short_summary(report)
        self.assertTrue(summary.startswith("SHORT SUMMARY"))
        self.assertIn("Company: Betlive LLC", summary)
        self.assertIn("19-10/003", summary)
        self.assertIn("Systemic-electronic casino games", summary)
        self.assertIn("expires 2029-06-26", summary)
        self.assertIn("Terms page: confirms company ID 404983238", summary)
        self.assertIn("Sportradar sports_widget request blocked", summary)
        self.assertIn("not proof of sportsbook platform", summary)
        self.assertIn("Playson", summary)
        self.assertIn("listed by operator, not technically confirmed", summary)
        self.assertIn("Veriff", summary)
        self.assertIn("payment vendors unknown", summary)
        self.assertIn("commercial contracts unverified", summary)

    def test_short_summary_groups_permits_by_holder_and_reports_settlement(self):
        report = {
            "domain": "grosvenorcasinos.com",
            "entity_resolution": {
                "primary_entity": {
                    "name": "Rank Interactive (Gibraltar) Limited",
                    "jurisdictions": ["United Kingdom", "Gibraltar"],
                    "registration_numbers": ["120385 (Gibraltar company number)"],
                    "operator_match_basis": "official_register_domain",
                    "website_operator": True,
                    "entity_match_confidence": "high",
                },
                "entities": [
                    {
                        "name": "Rank Interactive (Gibraltar) Limited",
                        "registration_numbers": ["120385 (Gibraltar company number)"],
                    },
                    {
                        "name": "Grosvenor Casinos Limited",
                        "registration_numbers": ["00877080 (Companies House, UK)"],
                    },
                ],
                "enforcement_actions": [{
                    "authority": "UK Gambling Commission",
                    "action_type": "public statement / regulatory settlement",
                    "date": "2026-10-07",
                    "amount": "£5,012,261",
                    "findings": "AML and social-responsibility breaches",
                    "attributed_to": [
                        "Grosvenor Casinos Limited",
                        "Grosvenor Casinos (GC) Limited",
                        "Gaming Group Limited",
                    ],
                    "source_url": "https://www.gamblingcommission.gov.uk/public-register/public-statement/detail/grosvenor",
                    "review_required": True,
                }],
            },
            "regulatory": {
                "records": [
                    {
                        "holder_name": "Rank Interactive (Gibraltar) Limited",
                        "license_number": "057924-R-334666-007",
                        "license_type": "Remote",
                        "activities": ["Casino"],
                        "status": "Active",
                        "issue_date": "2022-03-11",
                        "verification_status": "official_register_match",
                    },
                    {
                        "holder_name": "Grosvenor Casinos Limited",
                        "license_number": "000614-N-103221-019",
                        "license_type": "Non-Remote",
                        "activities": ["Casino 1968 Act"],
                        "status": "Active",
                        "issue_date": "2009-01-01",
                        "verification_status": "official_register_match",
                    },
                ]
            },
            "coverage": {
                "status": "partial",
                "missing_scopes": ["loyalty"],
                "partially_captured_scopes": ["payments"],
                "partial_scope_pages": {
                    "payments": [{
                        "capture_id": "example.com__payment-methods",
                        "page_url": "https://example.com/payment-methods",
                        "reason": "invalid_capture",
                        "warnings": ["capture_parse_error"],
                    }]
                },
            },
        }
        summary = build_short_summary(report)
        self.assertIn(
            "Company: Rank Interactive (Gibraltar) Limited; website operator / official register domain licence holder",
            summary,
        )
        self.assertIn("registration/ID: 120385 (Gibraltar company number)", summary)
        primary_permit = summary.index("Permits: Rank Interactive (Gibraltar) Limited")
        other_permit = summary.index("Permits: Grosvenor Casinos Limited")
        self.assertLess(primary_permit, other_permit)
        self.assertIn("057924-R-334666-007 — Remote: Casino", summary)
        self.assertIn(
            "Permits: Grosvenor Casinos Limited [00877080 (Companies House, UK)]: "
            "000614-N-103221-019 — Non-Remote: Casino 1968 Act",
            summary,
        )
        self.assertIn(
            "Regulatory action: 2026-10-07 UK Gambling Commission public statement / "
            "regulatory settlement; £5,012,261; AML and social-responsibility breaches; "
            "attributed to Grosvenor Casinos Limited, Grosvenor Casinos (GC) Limited, "
            "Gaming Group Limited; not attributed to website operator Rank Interactive (Gibraltar) Limited",
            summary,
        )
        self.assertIn("partly captured scopes: payments", summary)
        self.assertIn(
            "partly captured payments: missing/incomplete page "
            "https://example.com/payment-methods (invalid_capture)",
            summary,
        )

    def test_missing_key_skips_without_calling_api(self):
        with patch("requests.post") as mock_post:
            metadata = run_ai_summary(
                self.report,
                self.analysis,
                company_name="Example Co",
                api_key="",
            )
        mock_post.assert_not_called()
        self.assertEqual(metadata["status"], "skipped")
        self.assertEqual(metadata["reason"], "missing_api_key")
        self.assertFalse((self.analysis / "company_intelligence.txt").exists())

    @patch("requests.post")
    def test_provider_error_uses_fixed_reason(self, mock_post):
        response = Mock(status_code=401)
        mock_post.return_value = response
        metadata = run_ai_summary(
            self.report,
            self.analysis,
            company_name="Example Co",
            api_key="bad-key",
        )
        self.assertEqual(metadata["status"], "error")
        self.assertEqual(metadata["reason"], "provider_auth_error")
        self.assertNotIn("bad-key", json.dumps(metadata))


if __name__ == "__main__":
    unittest.main()
