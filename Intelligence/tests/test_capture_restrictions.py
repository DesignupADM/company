"""Regression cases for mixed public documents and restricted HAR entries."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.analyzers import igaming_stack_analyze
from Intelligence.capture_restrictions import assess_har
from Intelligence.coverage import build_coverage
from Intelligence.evidence_normalizer import build_normalized_evidence


def entry(url="https://example.com/", kind="document", challenge=False, status=200):
    headers = [{"name": "cf-mitigated", "value": "challenge"}] if challenge else []
    return {"_resourceType": kind, "pageref": "page_1",
            "request": {"method": "GET", "url": url},
            "response": {"status": status, "headers": headers,
                         "content": {"mimeType": "text/html; charset=UTF-8"}}}


class MixedCaptureTests(unittest.TestCase):
    def analyze(self, entries, title="Example"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        raw = Path(tmp.name) / "example.com" / "raw"
        raw.mkdir(parents=True)
        (raw / "network_example.com.har").write_text(json.dumps({"log": {"entries": entries}}))
        (raw / "network_example.com.html").write_text(f"<html><title>{title}</title><body>Example</body></html>")
        stack = igaming_stack_analyze(raw)
        normalized = build_normalized_evidence(raw)
        coverage = build_coverage("example.com", raw, {"igaming_stack": stack})
        return stack, normalized, coverage

    def test_challenged_fetch_does_not_discard_successful_endpoint(self):
        stack, normalized, coverage = self.analyze([
            entry(), entry("https://example.com/private", "fetch", True, 403),
            entry("https://pixel.sitescout.com/up/demo", "image"),
        ])
        self.assertIn("SiteScout", stack["provider_summary"])
        self.assertEqual(coverage["substantive_pages_completed"], 1)
        self.assertEqual(coverage["partial_captures"], 1)
        self.assertEqual(normalized["captures"][0]["content_status"], "partial")
        self.assertNotIn("/private", json.dumps(normalized))

    def test_challenged_endpoint_never_counts_as_delivery(self):
        for status in (200, 403):
            with self.subTest(status=status):
                stack, normalized, _ = self.analyze([
                    entry(), entry("https://pixel.sitescout.com/up/demo", "fetch", True, status),
                ])
                self.assertNotIn("SiteScout", stack["provider_summary"])
                self.assertNotIn("sitescout", json.dumps(normalized))
                self.assertEqual(stack["captures"][0]["excluded_request_count"], 1)

    def test_successful_retry_excludes_earlier_page_activity(self):
        stack, normalized, coverage = self.analyze([
            entry(challenge=True, status=403), entry("https://pixel.sitescout.com/up/demo", "image"),
            entry("https://www.example.com/"),
        ])
        self.assertEqual(coverage["substantive_pages_completed"], 1)
        self.assertIn("document_recovered", stack["warnings"])
        self.assertNotIn("SiteScout", stack["provider_summary"])
        self.assertEqual(normalized["captures"][0]["excluded_request_count"], 2)

    def test_unrelated_or_uncertain_document_cannot_clear_restriction(self):
        frame = entry()
        frame["request"]["headers"] = [{"name": "Sec-Fetch-Dest", "value": "iframe"}]
        for later in (frame, entry("https://frame.example.org/"), entry("https://example.com/other"),
                      entry(status=403), dict(entry(), pageref="page_2"), entry(kind="xhr")):
            with self.subTest(later=later):
                result = assess_har([entry(challenge=True, status=403), later], "example.com")
                self.assertTrue(result.restricted)

    def test_geo_or_challenge_html_remains_restricted(self):
        geo = entry(kind="fetch")
        geo["response"]["headers"] = [{"name": "x-geo-blocked", "value": "true"}]
        self.assertTrue(assess_har([entry(), geo, entry()], "example.com").restricted)
        stack, normalized, _ = self.analyze([entry(), entry(kind="script", challenge=True)], "Just a moment...")
        self.assertTrue(stack["captures"][0]["coverage"]["restricted"])
        self.assertTrue(normalized["captures"][0]["restricted"])
