"""Tests for the tech-stack analyzer HAR handling."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.analyzers import tech_stack_analyze


class TechStackAnalyzerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.raw.mkdir(parents=True)

    def test_single_entry_har_headers_are_detected(self):
        entry = {
            "pageref": "page_deadbeef",
            "request": {"method": "GET", "url": "https://example.com/"},
            "response": {
                "status": 200,
                "headers": [
                    {"name": "server", "value": "cloudflare"},
                    {"name": "cf-ray", "value": "abc123-HEL"},
                ],
            },
        }
        (self.raw / "example.com_deadbeef.har").write_text(
            json.dumps(entry), encoding="utf-8"
        )
        (self.raw / "example.com_deadbeef.html").write_text(
            "<html><head><title>Example</title></head></html>", encoding="utf-8"
        )

        result = tech_stack_analyze(self.raw)

        self.assertIn("cloudflare", result["detected_technologies"])
        self.assertIn("har_headers", result["signals"])
        self.assertNotIn("har_error", result["signals"])

    def test_signals_do_not_store_raw_html(self):
        html = (
            "<html><head><title>Example</title></head><body>"
            "<script>window.React = {}; RAW_HTML_LEAK_MARKER</script>"
            "<script src='https://example.com/app.js'></script>"
            "</body></html>"
        )
        (self.raw / "example.com_deadbeef.html").write_text(html, encoding="utf-8")

        result = tech_stack_analyze(self.raw)
        serialized = json.dumps(result["signals"])

        self.assertNotIn("RAW_HTML_LEAK_MARKER", serialized)
        self.assertNotIn("<html", serialized)
        self.assertEqual(
            result["signals"]["html_scripts"], ["https://example.com/app.js"]
        )
        self.assertIn("react", result["detected_technologies"])

    def test_html_attribute_marker_detects_angular_without_storing_markup(self):
        html = '<html><body><app-root ng-version="20.3.1">RAW</app-root></body></html>'
        (self.raw / "example.com_deadbeef.html").write_text(html, encoding="utf-8")

        result = tech_stack_analyze(self.raw)
        self.assertIn("angular", result["detected_technologies"])
        self.assertNotIn("RAW", json.dumps(result["signals"]))
        self.assertNotIn("<html", json.dumps(result["signals"]))

    def test_har_url_paths_detect_frontend_architecture(self):
        har = {
            "log": {
                "entries": [
                    {
                        "request": {"method": "GET", "url": "https://mfe.example.com/landing/remoteEntry.mjs?token=SECRET"},
                        "response": {"status": 200, "content": {"mimeType": "application/javascript"}},
                    },
                    {
                        "request": {"method": "GET", "url": "https://example.com/node_modules_ngrx_store_fesm2022.abc.js"},
                        "response": {"status": 200, "content": {"mimeType": "application/javascript"}},
                    },
                    {
                        "request": {"method": "GET", "url": "https://example.com/rtk-query_esm.js"},
                        "response": {"status": 200, "content": {"mimeType": "application/javascript"}},
                    },
                    {
                        "request": {"method": "GET", "url": "https://example.com/assets/animations/lottie/spin.json"},
                        "response": {"status": 200, "content": {"mimeType": "application/json"}},
                    },
                    {
                        "request": {"method": "GET", "url": "https://example.com/node_modules_swiper_swiper_mjs.abc.js"},
                        "response": {"status": 200, "content": {"mimeType": "application/javascript"}},
                    },
                    {
                        "request": {"method": "GET", "url": "https://example.com/twitch/live-buttons"},
                        "response": {"status": 200, "content": {"mimeType": "application/json"}},
                    },
                ]
            }
        }
        (self.raw / "network_example.com.har").write_text(
            json.dumps(har), encoding="utf-8"
        )
        result = tech_stack_analyze(self.raw)
        for tech in ("module-federation", "ngrx", "rtk-query", "lottie", "swiper", "twitch"):
            self.assertIn(tech, result["detected_technologies"])
        self.assertNotIn("SECRET", json.dumps(result["signals"]))

    def test_sveltekit_and_fastly_fingerprints(self):
        har = {
            "log": {
                "entries": [
                    {
                        "serverIPAddress": "151.101.1.242",
                        "request": {
                            "method": "GET",
                            "url": "https://example.com/_app/immutable/entry/start.abc.js",
                        },
                        "response": {
                            "status": 200,
                            "headers": [
                                {"name": "x-fs-cd", "value": "token"},
                            ],
                            "content": {"mimeType": "text/javascript"},
                        },
                    },
                    {
                        "serverIPAddress": "2a04:4e42::498",
                        "request": {
                            "method": "GET",
                            "url": "https://example.com/_fs-ch-1T1wms/challenge.js",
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
        (self.raw / "network_example.com.html").write_text(
            '<html><head><link rel="stylesheet" href="/_app/immutable/assets/0.css">'
            '</head><body><script src="/_fs-ch-1T1wms/challenge.js"></script>'
            "</body></html>",
            encoding="utf-8",
        )
        result = tech_stack_analyze(self.raw)
        detected = result["detected_technologies"]
        self.assertIn("sveltekit", detected)
        self.assertIn("fastly", detected)
        self.assertIn("fastly-bot-protection", detected)
        self.assertIn("har_header", [s.get("source") for s in result["signals"]["fastly"]])
        self.assertIn("har_server_ip", [s.get("source") for s in result["signals"]["fastly"]])
        self.assertIn("har_url", [s.get("source") for s in result["signals"]["sveltekit"]])
        self.assertIn(
            {"source": "har_url", "marker": "_fs-ch-"},
            result["signals"]["fastly-bot-protection"],
        )
        self.assertNotIn("example.com", json.dumps(result["signals"]["fastly"]))

    def test_detects_onetrust_new_relic_and_survicate(self):
        har = {
            "log": {
                "entries": [
                    {
                        "request": {"method": "GET", "url": "https://cdn-ukwest.onetrust.com/scripttemplates/otSDKStub.js"},
                        "response": {"status": 200, "content": {"mimeType": "application/javascript"}},
                    },
                    {
                        "request": {"method": "GET", "url": "https://js-agent.newrelic.com/nr-1234.min.js"},
                        "response": {"status": 200, "content": {"mimeType": "application/javascript"}},
                    },
                    {
                        "request": {"method": "GET", "url": "https://survey.survicate.com/events"},
                        "response": {"status": 200, "content": {"mimeType": "application/json"}},
                    },
                ]
            }
        }
        (self.raw / "network_example.com.har").write_text(json.dumps(har), encoding="utf-8")
        result = tech_stack_analyze(self.raw)
        for tech in ("onetrust", "new-relic", "survicate"):
            self.assertIn(tech, result["detected_technologies"])
        serialized = json.dumps(result["signals"])
        self.assertNotIn("cdn-ukwest.onetrust.com", serialized)
        self.assertNotIn("js-agent.newrelic.com", serialized)


if __name__ == "__main__":
    unittest.main()
