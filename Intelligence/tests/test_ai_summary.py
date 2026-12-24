"""Tests for the DeepSeek company-intelligence summary stage."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from Intelligence.ai_summary import build_ai_context, run_ai_summary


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
                "registry": {"rule_count": 276, "provider_count": 139},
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
