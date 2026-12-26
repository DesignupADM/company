"""Tests for the iGaming stack evidence analyzer and its pipeline integration."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from Intelligence.analyzers import igaming_stack_analyze
from Intelligence.run_pipeline import run_pipeline

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "Promofy-Stack-Kit" / "examples"


class IgamingStackAnalyzerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.domain = "example.com"
        self.raw = self.root / "data" / self.domain / "raw"
        self.analysis = self.root / "data" / self.domain / "analysis"
        self.raw.mkdir(parents=True)

    def _install_fixture(self):
        shutil.copy(EXAMPLES / "page.har", self.raw / "network_example.com.har")
        shutil.copy(EXAMPLES / "page.html.txt", self.raw / "network_example.com.html")

    def test_fixture_l1_l2_matches_engine_expected(self):
        self._install_fixture()
        (self.raw / "capture_manifest.json").write_text(
            json.dumps({
                "captures": {
                    "network_example.com.har": {
                        "scope": "casino",
                        "public_games": {"entry": 2, "supplier": "product"},
                    }
                }
            }),
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        expected = json.loads((EXAMPLES / "expected.json").read_text(encoding="utf-8"))

        capture = result["captures"][0]
        self.assertEqual(capture["outcome"], "review_observations")
        self.assertEqual(capture["findings"], expected["findings"])
        self.assertEqual(capture["coverage"], expected["coverage"])
        self.assertEqual(capture["excluded_assets"], expected["excluded_assets"])
        self.assertEqual(capture["conflicting_pairs"], expected["conflicting_pairs"])

        # Aggregated view: 9 findings for 8 providers, no primary assignment.
        self.assertEqual(len(result["findings"]), 9)
        self.assertEqual(len(result["provider_summary"]), 8)
        self.assertEqual(result["captures"][0]["primary_providers"], {})
        self.assertEqual(
            result["provider_summary"]["Smartico"]["components"],
            ["engagement_sdk", "gamification"],
        )
        self.assertEqual(result["evidence_state_counts"]["catalogue_pair"], 3)
        self.assertEqual(result["excluded_assets"], {"fast_track": ["asset_not_successful"]})
        self.assertEqual(result["registry"]["rule_count"], 308)
        self.assertEqual(result["registry"]["provider_count"], 159)
        self.assertEqual(result["history"]["baseline"], True)
        self.assertEqual(result["layers"]["L4_commercial_verification"]["ai_calls"], 0)

    def test_thrill_betby_and_originals_loader_rules(self):
        har = {
            "log": {
                "entries": [
                    {
                        "request": {
                            "method": "GET",
                            "url": "https://thrill.sptpub.com/bt-renderer.min.js",
                        },
                        "response": {
                            "status": 302,
                            "redirectURL": "https://start26.sptpub.com/bt-renderer.min.js",
                            "content": {"mimeType": "text/html"},
                        },
                    },
                    {
                        "request": {
                            "method": "GET",
                            "url": "https://start26.sptpub.com/bt-renderer.min.js",
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "text/javascript"},
                        },
                    },
                    {
                        "request": {
                            "method": "GET",
                            "url": "https://cdn.originals.thrill-games.com/v1.1.0/game-loader.js",
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "text/javascript"},
                        },
                    },
                    {
                        "request": {
                            "method": "GET",
                            "url": "https://cdn.originals.thrill-games.com/v1.1.0/assets/chunk.js",
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "text/javascript"},
                        },
                    },
                    {
                        "request": {
                            "method": "GET",
                            "url": "https://evilsptpub.com/bt-renderer.min.js",
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "text/javascript"},
                        },
                    },
                    {
                        "request": {
                            "method": "GET",
                            "url": "https://cdn.originals.thrill-games.com.evil.test/v1.1.0/game-loader.js",
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "text/javascript"},
                        },
                    },
                ]
            }
        }
        (self.raw / "network_example.com.har").write_text(
            json.dumps(har), encoding="utf-8"
        )
        result = igaming_stack_analyze(self.raw)
        by_provider = {f["provider"]: f for f in result["findings"]}
        self.assertEqual(set(by_provider), {"BETBY", "Thrill Originals"})
        betby = by_provider["BETBY"]
        self.assertEqual(betby["component"], "sportsbook")
        self.assertEqual(betby["state"], "redirect_followed")
        self.assertEqual(
            [s["rule"] for s in betby["signals"]], ["betby_bt_renderer"]
        )
        originals = by_provider["Thrill Originals"]
        self.assertEqual(originals["component"], "game_content")
        self.assertEqual(originals["state"], "asset_delivered")
        self.assertEqual(
            [s["rule"] for s in originals["signals"]], ["thrill_originals_loader"]
        )

    def test_scope_inference_from_filename_and_network_capture(self):
        (self.raw / "network_example.com.html").write_text(
            "<html><body><script>_smartico.init('x')</script></body></html>",
            encoding="utf-8",
        )
        (self.raw / "example.com_casino_abcd1234.html").write_text(
            "<html><body><div data-game-provider='NetEnt' data-game-title='Starburst'></div></body></html>",
            encoding="utf-8",
        )
        # HarCaptureExtension names the homepage <domain>_<uid>.html.
        (self.raw / "example.com_deadbeef.html").write_text(
            "<html><body><script>_smartico.init('x')</script></body></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        by_id = {c["capture_id"]: c for c in result["captures"]}
        self.assertEqual(by_id["network_example.com"]["scope"], "home")
        self.assertEqual(by_id["example.com_deadbeef"]["scope"], "home")
        self.assertEqual(by_id["example.com_casino_abcd1234"]["scope"], "casino")
        # Game rows only count in casino scope.
        providers = {f["provider"] for f in result["findings"] if f["capture_id"] == "network_example.com"}
        self.assertEqual(providers, {"Smartico"})
        casino = [f for f in result["findings"] if f["capture_id"] == "example.com_casino_abcd1234"]
        self.assertEqual(casino[0]["provider"], "NetEnt")
        self.assertEqual(casino[0]["state"], "catalogue_pair")

    def test_har_capture_extension_single_entry_is_supported(self):
        raw_har = self.raw / "example.com_abcd1234.har"
        entry = {
            "pageref": "page_deadbeef",
            "startedDateTime": "2026-12-23T10:00:00.000000Z",
            "request": {"method": "GET", "url": "https://example.com/"},
            "response": {
                "status": 200,
                "content": {"mimeType": "text/html", "text": "<html></html>"},
            },
            "cache": {},
            "timings": {},
        }
        original = json.dumps(entry, indent=2)
        raw_har.write_text(original, encoding="utf-8")
        (self.raw / "example.com_abcd1234.html").write_text(
            "<html><body><script>_smartico.init('x')</script></body></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["capture_id"], "example.com_abcd1234")
        self.assertEqual(capture["scope"], "home")
        self.assertNotEqual(capture["outcome"], "incomplete")
        self.assertNotIn("capture_parse_error", capture["warnings"])
        self.assertEqual([f["provider"] for f in capture["findings"]], ["Smartico"])
        # Raw capture artifacts are never rewritten; wrapping is temporary.
        self.assertEqual(raw_har.read_text(encoding="utf-8"), original)

    def test_challenge_page_is_restricted_not_classified(self):
        (self.raw / "network_example.com.html").write_text(
            "<html><head><title>Just a moment...</title></head>"
            "<body><div id='cf-chl-widget'></div><script>_smartico.init('x')</script></body></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["reason"], "access_restricted")
        self.assertEqual(capture["outcome"], "incomplete")
        self.assertEqual(capture["findings"], [])
        self.assertIn("restricted_capture_skipped", result["warnings"])
        self.assertEqual(result["coverage"]["restricted_captures"], 1)
        self.assertEqual(result["findings"], [])

    def test_rendered_page_with_cloudflare_jsd_snippet_is_classified(self):
        # Cloudflare's JSD injection references /cdn-cgi/challenge-platform/
        # inside ordinary fully rendered pages (e.g. olybet.eu). Only compact
        # challenge documents should be treated as restricted.
        filler = "<!-- page content -->" * 3000
        (self.raw / "network_example.com.html").write_text(
            "<html><body>"
            + filler
            + "<script>var u='/cdn-cgi/challenge-platform/scripts/jsd/main.js';</script>"
            + "<script>_smartico.init('x')</script>"
            + "</body></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertNotEqual(capture["reason"], "access_restricted")
        self.assertNotIn("restricted_capture_skipped", result["warnings"])
        self.assertEqual([f["provider"] for f in capture["findings"]], ["Smartico"])

    def test_country_block_iframe_is_restricted(self):
        (self.raw / "network_example.com.html").write_text(
            "<html><body><iframe src='https://countryblock.example/'>"
            "</iframe></body></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["outcome"], "incomplete")
        self.assertEqual(capture["reason"], "access_restricted")
        self.assertEqual(capture["findings"], [])
        self.assertIn("restricted_capture_skipped", result["warnings"])

    def test_regulatory_restriction_page_is_restricted(self):
        (self.raw / "network_example.com.html").write_text(
            "<html><head><title>403</title></head><body>"
            "<div>Website is not available</div>"
            "<div>Due to regulatory requirements Example.com is not available in your country</div>"
            "</body></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["outcome"], "incomplete")
        self.assertEqual(capture["reason"], "access_restricted")
        self.assertEqual(result["coverage"]["restricted_captures"], 1)

    def test_catalogue_rows_conflict_and_title_hint(self):
        (self.raw / "network_example.com.html").write_text("<html></html>", encoding="utf-8")
        (self.raw / "catalogue.json").write_text(
            json.dumps([
                {"supplier": "NetEnt", "title": "Gonzo’s Quest Megaways"},
                {"title": "Aviator"},
            ]),
            encoding="utf-8",
        )
        (self.raw / "capture_manifest.json").write_text(
            json.dumps({"defaults": {"scope": "casino"}}), encoding="utf-8"
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["outcome"], "review_conflict")
        self.assertEqual(capture["conflicting_pairs"], [["studio_netent", "title_gonzo_s_quest_megaways"]])
        # The conflicting row is withheld; the unmatched title still yields a hint.
        self.assertEqual(
            [(f["provider"], f["state"]) for f in capture["findings"]],
            [("SPRIBE", "title_hint")],
        )
        self.assertEqual(result["coverage"]["catalogue_rows"], 2)
        self.assertTrue(any(item["type"] == "conflicting_pair" for item in result["review_queue"]))

    def test_catalogue_rows_only_apply_to_casino_scope(self):
        (self.raw / "network_example.com.html").write_text("<html></html>", encoding="utf-8")
        (self.raw / "catalogue.json").write_text(
            json.dumps([{"title": "Aviator"}]), encoding="utf-8"
        )
        result = igaming_stack_analyze(self.raw)
        self.assertEqual(result["findings"], [])
        self.assertIn("catalogue_scope_ignored", result["warnings"])

    def test_history_reconciliation_new_component_and_missing(self):
        html = self.raw / "network_example.com.html"
        html.write_text(
            "<html><body><script>_smartico.init('x')</script></body></html>",
            encoding="utf-8",
        )
        first = igaming_stack_analyze(self.raw)
        self.assertTrue(first["history"]["baseline"])
        self.assertIsNone(first["history"]["comparison"])

        html.write_text(
            "<html><body><script>_smartico.init('x'); braze.initialize('k')</script></body></html>",
            encoding="utf-8",
        )
        second = igaming_stack_analyze(self.raw)
        comparison = second["history"]["comparison"]
        self.assertIsNotNone(comparison)
        self.assertEqual(comparison["comparable_scopes"], ["home"])
        self.assertEqual(
            comparison["new_components"],
            [{"scope": "home", "provider": "Braze", "component": "engagement_sdk",
              "states": ["reference_only"]}],
        )
        self.assertTrue(any(t["task"] == "new_component_observed" for t in comparison["review_tasks"]))

        html.write_text("<html><body><p>empty</p></body></html>", encoding="utf-8")
        third = igaming_stack_analyze(self.raw)
        comparison = third["history"]["comparison"]
        self.assertEqual(comparison["new_components"], [])
        missing = {(m["provider"], m["component"]) for m in comparison["no_longer_observed"]}
        self.assertIn(("Braze", "engagement_sdk"), missing)
        self.assertIn(("Smartico", "engagement_sdk"), missing)
        self.assertTrue(any(t["task"] == "previously_observed_not_in_current"
                            for t in comparison["review_tasks"]))

    def test_invalid_public_games_config_returns_fixed_reason(self):
        self._install_fixture()
        (self.raw / "capture_manifest.json").write_text(
            json.dumps({
                "captures": {
                    "network_example.com.har": {
                        "scope": "casino",
                        "public_games": {"entry": 2, "unexpected_field": True},
                    }
                }
            }),
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["outcome"], "incomplete")
        self.assertEqual(capture["reason"], "invalid_capture_config")
        self.assertEqual(capture["warnings"], ["manifest_config_invalid"])
        self.assertEqual(capture["findings"], [])
        self.assertEqual(result["findings"], [])

    def test_geolocation_service_unavailable_page_is_restricted(self):
        (self.raw / "network_example.com.html").write_text(
            "<html><head><title>Service Unavailable</title></head><body>"
            "<p>We are unable to serve you right now due to geolocation.</p>"
            "<script>_smartico.init('x')</script></body></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["outcome"], "incomplete")
        self.assertEqual(capture["reason"], "access_restricted")
        self.assertEqual(capture["findings"], [])
        self.assertIn("restricted_capture_skipped", result["warnings"])

    def test_blocked_response_header_restricts_capture(self):
        har = {
            "log": {
                "entries": [{
                    "request": {"method": "GET", "url": "https://primebet.link/en/"},
                    "response": {
                        "status": 200,
                        "headers": [{
                            "name": "x-mb-geo",
                            "value": (
                                "country=GB hard=false blocked=true timeGated=true "
                                "tz=Europe/London officeHours=false popup=false"
                            ),
                        }],
                        "content": {"mimeType": "text/html"},
                    },
                }]
            }
        }
        (self.raw / "network_example.com.har").write_text(
            json.dumps(har), encoding="utf-8"
        )
        (self.raw / "network_example.com.html").write_text(
            "<html><head><title>Example</title></head><body>"
            "<script>_smartico.init('x')</script></body></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["outcome"], "incomplete")
        self.assertEqual(capture["reason"], "access_restricted")
        self.assertTrue(capture["coverage"]["restricted"])
        self.assertEqual(capture["findings"], [])
        self.assertIn("geo_blocked_response_header", capture["warnings"])
        self.assertEqual(capture["restriction_signals"][0]["country"], "GB")
        self.assertTrue(capture["restriction_signals"][0]["blocked"])
        self.assertEqual(result["coverage"]["restricted_captures"], 1)

    def test_single_entry_byte_repr_blocked_header_is_detected(self):
        entry = {
            "request": {"method": "GET", "url": "https://primebet.link/en/"},
            "response": {
                "status": 200,
                "headers": [{
                    "name": "x-mb-geo",
                    "value": (
                        "[b'country=GB hard=false blocked=true timeGated=true "
                        "tz=Europe/London officeHours=false popup=false']"
                    ),
                }],
                "content": {"mimeType": "text/html"},
            },
        }
        (self.raw / "example.com_abcd1234.har").write_text(
            json.dumps(entry), encoding="utf-8"
        )
        (self.raw / "example.com_abcd1234.html").write_text(
            "<html><head><title>Example</title></head></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["reason"], "access_restricted")
        self.assertIn("geo_blocked_response_header", capture["warnings"])

    def test_blocked_provider_widget_request_is_reported_as_lead(self):
        har = {
            "log": {
                "entries": [{
                    "request": {
                        "method": "GET",
                        "url": "https://widgets.sir.sportradar.com/d23b64/widgetloader",
                    },
                    "response": {
                        "status": 403,
                        "headers": [],
                        "content": {"mimeType": "x-unknown"},
                    },
                }]
            }
        }
        (self.raw / "network_example.com.har").write_text(
            json.dumps(har), encoding="utf-8"
        )
        (self.raw / "network_example.com.html").write_text(
            "<html><head><title>Live</title></head><body></body></html>",
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        sportradar = [f for f in result["findings"] if f["provider"] == "Sportradar"]
        self.assertEqual(len(sportradar), 1)
        self.assertEqual(sportradar[0]["component"], "sports_widget")
        self.assertEqual(sportradar[0]["state"], "request_blocked")
        self.assertEqual(
            sportradar[0]["signals"][0]["observations"], ["http_403"]
        )
        self.assertIn("blocked_provider_request_observed", result["warnings"])
        self.assertEqual(result["evidence_state_counts"].get("request_blocked"), 1)

    def test_manifest_restricted_flag_skips_classification(self):
        self._install_fixture()
        (self.raw / "capture_manifest.json").write_text(
            json.dumps({
                "captures": {
                    "network_example.com.har": {
                        "scope": "casino",
                        "restricted": True,
                    }
                }
            }),
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["outcome"], "incomplete")
        self.assertEqual(capture["reason"], "access_restricted")
        self.assertEqual(capture["findings"], [])
        self.assertEqual(result["coverage"]["restricted_captures"], 1)

    def test_invalid_har_is_incomplete_without_leaking_content(self):
        (self.raw / "network_example.com.har").write_text(
            '{"log":{"entries": [PRIVATE_SECRET]}', encoding="utf-8"
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["outcome"], "incomplete")
        self.assertEqual(capture["reason"], "invalid_capture")
        self.assertEqual(capture["findings"], [])
        self.assertNotIn("PRIVATE_SECRET", json.dumps(result))

    def test_multi_page_har_requires_page_ref(self):
        rows = [
            {"pageref": "a", "request": {"url": "https://example.invalid/1"},
             "response": {"status": 200, "content": {"mimeType": "text/html"}}},
            {"pageref": "b", "request": {"url": "https://example.invalid/2"},
             "response": {"status": 200, "content": {"mimeType": "text/html"}}},
        ]
        (self.raw / "network_example.com.har").write_text(
            json.dumps({"log": {"entries": rows}}), encoding="utf-8"
        )
        result = igaming_stack_analyze(self.raw)
        self.assertEqual(result["captures"][0]["outcome"], "incomplete")

        (self.raw / "capture_manifest.json").write_text(
            json.dumps({"captures": {"network_example.com.har": {"page_ref": "a"}}}),
            encoding="utf-8",
        )
        result = igaming_stack_analyze(self.raw)
        self.assertNotEqual(result["captures"][0]["outcome"], "incomplete")

    def test_pipeline_integration_and_outputs(self):
        self._install_fixture()
        (self.raw / "capture_manifest.json").write_text(
            json.dumps({
                "captures": {
                    "network_example.com.har": {
                        "scope": "casino",
                        "public_games": {"entry": 2, "supplier": "product"},
                    }
                }
            }),
            encoding="utf-8",
        )
        report = run_pipeline(
            company_name="Example",
            domain=self.domain,
            raw_dir=self.raw,
            analyzers=["igaming_stack"],
            run_scrapy_first=False,
            analysis_dir=self.analysis,
            collect_infra=False,
            run_ai_analysis=False,
        )
        self.assertEqual(len(report["igaming_stack"]["findings"]), 9)
        self.assertTrue((self.analysis / "igaming_stack.json").is_file())
        self.assertTrue((self.analysis / "final_report.json").is_file())
        history_files = list((self.analysis / "history" / "igaming_stack").glob("*.json"))
        self.assertEqual(len(history_files), 1)

    def test_payments_scope_and_kambi_widget_marker(self):
        html = (
            "<html><head><title>Payment Methods</title></head><body>"
            '<div id="KambiBC" kambi-api="C3"></div>'
            "</body></html>"
        )
        entry = {
            "request": {"method": "GET", "url": "https://example.com/payments"},
            "response": {"status": 200, "headers": []},
        }
        (self.raw / "example.com__payments_abc123.html").write_text(html, encoding="utf-8")
        (self.raw / "example.com__payments_abc123.har").write_text(
            json.dumps(entry), encoding="utf-8"
        )
        result = igaming_stack_analyze(self.raw)
        capture = result["captures"][0]
        self.assertEqual(capture["scope"], "payments")
        self.assertNotEqual(capture["reason"], "invalid_capture")
        self.assertNotIn("capture_parse_error", capture["warnings"])
        self.assertTrue(any(
            finding.get("provider") == "Kambi"
            and finding.get("component") == "sportsbook"
            and finding.get("state") == "reference_only"
            for finding in capture["findings"]
        ))


if __name__ == "__main__":
    unittest.main()
