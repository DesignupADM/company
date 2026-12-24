"""Tests for the sanitized network-summary analyzer."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.analyzers import network_summary_analyze


class NetworkSummaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "data" / "example.com" / "raw"
        self.raw.mkdir(parents=True)

    def test_aggregates_hosts_without_paths_queries_headers_or_bodies(self):
        har = {
            "log": {
                "entries": [
                    {
                        "request": {
                            "method": "GET",
                            "url": "https://example.com/private/path?token=SECRET_QUERY",
                            "headers": [{"name": "Cookie", "value": "SECRET_COOKIE"}],
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "text/html", "text": "SECRET_BODY"},
                            "headers": [{"name": "Set-Cookie", "value": "SECRET_RESPONSE"}],
                        },
                    },
                    {
                        "request": {
                            "method": "GET",
                            "url": "https://cdn.example.net/assets/app.js?x=SECRET_OTHER",
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "application/javascript", "text": "SECRET_JS"},
                        },
                    },
                ]
            }
        }
        (self.raw / "network_example.com.har").write_text(
            json.dumps(har), encoding="utf-8"
        )
        # Single-entry HarCaptureExtension format.
        (self.raw / "example.com_page.har").write_text(
            json.dumps({
                "request": {"method": "GET", "url": "https://cdn.example.net/other.js"},
                "response": {"status": 404, "content": {"mimeType": "text/plain"}},
            }),
            encoding="utf-8",
        )

        result = network_summary_analyze(self.raw)
        serialized = json.dumps(result)

        self.assertEqual(result["files_parsed"], 2)
        self.assertEqual(result["total_entries"], 3)
        self.assertEqual(result["first_party_hosts"][0]["host"], "example.com")
        self.assertEqual(result["external_host_count"], 1)
        self.assertEqual(result["external_hosts"][0]["host"], "cdn.example.net")
        self.assertEqual(result["external_hosts"][0]["requests"], 2)
        self.assertEqual(result["failed_requests"][0]["path"], "/other.js")
        self.assertEqual(result["failed_requests"][0]["status"], "404")
        for secret in (
            "SECRET_QUERY",
            "SECRET_COOKIE",
            "SECRET_BODY",
            "SECRET_RESPONSE",
            "SECRET_JS",
            "SECRET_OTHER",
            "/private/path",
        ):
            self.assertNotIn(secret, serialized)

    def test_malformed_har_is_counted_as_error(self):
        (self.raw / "bad.har").write_text("{not-json", encoding="utf-8")
        result = network_summary_analyze(self.raw)
        self.assertEqual(result["files_error"], 1)
        self.assertEqual(result["total_entries"], 0)

    def test_aborted_status_is_included_in_failed_requests(self):
        (self.raw / "network_example.com.har").write_text(
            json.dumps({
                "log": {
                    "entries": [{
                        "request": {
                            "method": "POST",
                            "url": "https://example.com/app-api/flags/?token=SECRET",
                        },
                        "response": {"status": -1, "content": {"mimeType": ""}},
                    }]
                }
            }),
            encoding="utf-8",
        )
        result = network_summary_analyze(self.raw)
        self.assertEqual(result["aborted_request_count"], 1)
        self.assertEqual(result["failed_requests"][0]["status"], "-1")
        self.assertEqual(result["failed_requests"][0]["path"], "/app-api/flags/")
        self.assertNotIn("SECRET", json.dumps(result))

    def test_failed_request_opaque_path_tokens_are_redacted(self):
        token = "A" * 120
        (self.raw / "network_example.com.har").write_text(
            json.dumps({
                "log": {
                    "entries": [{
                        "request": {
                            "method": "GET",
                            "url": f"https://example.com/cdn-cgi/challenge-platform/h/g/pat/{token}?apiKey=SECRET",
                        },
                        "response": {"status": 401, "content": {"mimeType": "text/plain"}},
                    }]
                }
            }),
            encoding="utf-8",
        )
        result = network_summary_analyze(self.raw)
        path = result["failed_requests"][0]["path"]
        self.assertIn("[REDACTED]", path)
        self.assertNotIn(token, path)
        self.assertNotIn("SECRET", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
