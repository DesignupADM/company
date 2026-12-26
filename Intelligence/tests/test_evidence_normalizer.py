"""Tests for the shared normalized evidence layer."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.evidence_normalizer import (
    build_normalized_evidence,
    normalize_url,
    summarize_normalized_evidence,
)

RAW_HTML_SECRET = "RAW_HTML_SECRET_MARKER"
COOKIE_SECRET = "COOKIE_SECRET_MARKER"
QUERY_SECRET = "QUERY_SECRET_MARKER"
HEADER_SECRET = "HEADER_SECRET_MARKER"


class EvidenceNormalizerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "data" / "example.com" / "raw"
        self.raw.mkdir(parents=True)

    def _har(self):
        token_path = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
        return {
            "log": {
                "entries": [
                    {
                        "request": {
                            "method": "GET",
                            "url": (
                                "https://www.example.com/casino/launch?token=" + QUERY_SECRET
                                + "&visitorGuid=" + QUERY_SECRET
                            ),
                            "headers": [{"name": "Cookie", "value": COOKIE_SECRET}],
                        },
                        "response": {
                            "status": 200,
                            "headers": [{"name": "set-cookie", "value": COOKIE_SECRET}],
                            "content": {"mimeType": "text/html", "text": HEADER_SECRET},
                        },
                    },
                    {
                        "request": {
                            "method": "POST",
                            "url": f"https://tracker.example/pixel/{token_path}?apiKey={QUERY_SECRET}",
                        },
                        "response": {
                            "status": 200,
                            "content": {"mimeType": "image/gif"},
                        },
                    },
                ]
            }
        }

    def test_normalizes_redacts_and_never_copies_raw_content(self):
        (self.raw / "network_example.com.html").write_text(
            "<html><head><title>Example Casino</title></head><body>"
            + RAW_HTML_SECRET
            + '<a href="/casino">Casino</a></body></html>',
            encoding="utf-8",
        )
        (self.raw / "network_example.com.har").write_text(
            json.dumps(self._har()), encoding="utf-8"
        )
        (self.raw / "example.com__robots.txt_abc123.html").write_text(
            "User-agent: *\nDisallow:", encoding="utf-8"
        )
        (self.raw / "network_challenge.com.html").write_text(
            "<html><head><title>Just a moment...</title></head><body></body></html>",
            encoding="utf-8",
        )
        result = build_normalized_evidence(self.raw, domain="example.com")
        serialized = json.dumps(result)
        for secret in (RAW_HTML_SECRET, COOKIE_SECRET, QUERY_SECRET, HEADER_SECRET):
            self.assertNotIn(secret, serialized)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["summary"]["robots_files_ignored"], 1)
        self.assertEqual(result["summary"]["restricted_captures"], 1)
        self.assertIn("casino", result["summary"]["scopes"])
        self.assertIn("home", result["summary"]["scopes"])

        records = result["records"]
        self.assertTrue(records)
        self.assertTrue(all(record["evidence_id"].startswith("ev_") for record in records))
        external = [r for r in records if r["host"] == "tracker.example"]
        self.assertEqual(len(external), 1)
        self.assertFalse(external[0]["first_party"])
        self.assertEqual(external[0]["path"], "/pixel/[REDACTED]")
        self.assertEqual(external[0]["query_keys"], ["apiKey"])
        self.assertTrue(external[0]["redacted"])
        first = [r for r in records if r["host"] == "www.example.com"]
        self.assertTrue(first)
        self.assertEqual(first[0]["query_keys"], ["token", "visitorGuid"])
        self.assertTrue(first[0]["first_party"])

        summary = summarize_normalized_evidence(result)
        self.assertEqual(summary["summary"]["captures"], 3)
        self.assertNotIn("records", summary)
        self.assertNotIn(RAW_HTML_SECRET, json.dumps(summary))

    def test_blocked_response_header_marks_capture_restricted(self):
        har = {
            "log": {
                "entries": [{
                    "request": {"method": "GET", "url": "https://primebet.link/en/"},
                    "response": {
                        "status": 200,
                        "headers": [{
                            "name": "x-mb-geo",
                            "value": "country=GB hard=false blocked=true timeGated=true",
                        }],
                        "content": {"mimeType": "text/html"},
                    },
                }]
            }
        }
        (self.raw / "network_primebet.link.har").write_text(
            json.dumps(har), encoding="utf-8"
        )
        (self.raw / "network_primebet.link.html").write_text(
            "<html><head><title>Primebet</title></head><body></body></html>",
            encoding="utf-8",
        )
        result = build_normalized_evidence(self.raw, domain="primebet.link")
        capture = next(
            row for row in result["captures"] if row["capture_id"] == "network_primebet.link"
        )
        self.assertTrue(capture["restricted"])
        self.assertEqual(capture["content_status"], "restricted")
        self.assertEqual(capture["restriction_signals"][0]["country"], "GB")
        self.assertIn("geo_blocked_response_header", capture["warnings"])
        self.assertIn("geo_blocked_response_header", result["warnings"])
        self.assertEqual(result["summary"]["restricted_captures"], 1)

    def test_normalize_url_keeps_only_keys(self):
        parsed = normalize_url("https://Example.com/a/b?token=SECRET&x=1")
        self.assertEqual(parsed["host"], "example.com")
        self.assertEqual(parsed["path"], "/a/b")
        self.assertEqual(parsed["query_keys"], ["token", "x"])
        self.assertNotIn("SECRET", json.dumps(parsed))

    def test_missing_raw_dir_returns_not_collected(self):
        missing = build_normalized_evidence(self.raw.parent / "missing", domain="example.com")
        self.assertEqual(missing["status"], "not_collected")
        self.assertEqual(missing["records"], [])


if __name__ == "__main__":
    unittest.main()
