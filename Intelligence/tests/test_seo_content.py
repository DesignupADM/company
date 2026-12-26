"""Tests for SEO content domain-mismatch detection."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.analyzers.seo_content import analyze


class SeoContentDomainTests(unittest.TestCase):
    def test_flags_canonical_og_url_and_json_ld_domain_mismatch(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        raw = Path(tmp.name) / "data" / "primebet.link" / "raw"
        raw.mkdir(parents=True)
        ld = json.dumps({
            "@context": "https://schema.org",
            "@type": "Organization",
            "name": "Primebet",
            "url": "https://primebet.io",
        })
        (raw / "network_primebet.link.html").write_text(
            "<html><head><title>Primebet</title>"
            '<link rel="canonical" href="https://primebet.io/en/">'
            '<meta property="og:url" content="https://primebet.io/en/">'
            f'<script type="application/ld+json">{ld}</script>'
            '<script type="application/ld+json">'
            + json.dumps({
                "@context": "https://schema.org",
                "@type": "Organization",
                "name": "Primebet",
                "sameAs": [
                    "https://www.facebook.com/primebet",
                    "https://www.linkedin.com/company/primebet",
                ],
            })
            + "</script>"
            "</head><body></body></html>",
            encoding="utf-8",
        )
        result = analyze(raw)
        self.assertEqual(result["warnings"], ["seo_domain_mismatch"])
        fields = {row["field"] for row in result["domain_mismatches"]}
        self.assertEqual(fields, {"canonical", "og:url", "json_ld.url"})
        for row in result["domain_mismatches"]:
            self.assertEqual(row["expected_domain"], "primebet.link")
            self.assertEqual(row["declared_domain"], "primebet.io")
            self.assertEqual(row["mismatch_type"], "seo_domain_mismatch")

    def test_matching_domain_is_not_flagged(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        raw = Path(tmp.name) / "data" / "primebet.link" / "raw"
        raw.mkdir(parents=True)
        (raw / "network_primebet.link.html").write_text(
            "<html><head><title>Primebet</title>"
            '<link rel="canonical" href="https://www.primebet.link/en/">'
            '<meta property="og:url" content="https://primebet.link/en/">'
            "</head><body></body></html>",
            encoding="utf-8",
        )
        result = analyze(raw)
        self.assertEqual(result["domain_mismatches"], [])
        self.assertEqual(result["warnings"], [])


if __name__ == "__main__":
    unittest.main()
