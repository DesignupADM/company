"""Tests for sitemap-driven scope discovery."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.scope_discovery import build_scope_plan, discover_scope_links
from Intelligence.sitemap_discovery import (
    discover_sitemap_urls,
    extract_declared_sitemaps,
    parse_sitemap_bytes,
    sanitize_sitemap_url,
)

URLSET = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://crocobet.com/</loc></url>
  <url><loc>https://crocobet.com/sport/pre-match?lang=ka</loc></url>
  <url><loc>https://crocobet.com/sport/live?lang=ka&amp;defaultSportId=-3</loc></url>
  <url><loc>https://crocobet.com/slots?primaryFilter=main&amp;tertiaryFilter=all</loc></url>
  <url><loc>https://crocobet.com/casino?primaryFilter=main&amp;quaternaryFilter=all</loc></url>
  <url><loc>https://crocobet.com/poker</loc></url>
  <url><loc>https://crocobet.com/promos/promos-main</loc></url>
  <url><loc>https://crocobet.com/slots?primaryFilter=main&amp;secondaryFilter=egt</loc></url>
</urlset>
"""
INDEX = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://crocobet.com/sitemap-casino.xml</loc></sitemap>
  <sitemap><loc>https://crocobet.com/sitemap-sports.xml</loc></sitemap>
</sitemapindex>
"""


class SitemapParsingTests(unittest.TestCase):
    def test_parse_urlset_and_sitemap_index(self):
        parsed = parse_sitemap_bytes(URLSET)
        self.assertEqual(parsed["kind"], "urlset")
        self.assertEqual(len(parsed["locations"]), 8)
        self.assertIn("https://crocobet.com/sport/pre-match?lang=ka", parsed["locations"])
        self.assertTrue(all("token=" not in loc for loc in parsed["locations"]))
        index = parse_sitemap_bytes(INDEX)
        self.assertEqual(index["kind"], "sitemapindex")
        self.assertEqual(
            index["locations"],
            [
                "https://crocobet.com/sitemap-casino.xml",
                "https://crocobet.com/sitemap-sports.xml",
            ],
        )

    def test_parse_gzip_and_sanitize_query(self):
        parsed = parse_sitemap_bytes(gzip.compress(URLSET.encode("utf-8")))
        self.assertEqual(parsed["kind"], "urlset")
        self.assertEqual(len(parsed["locations"]), 8)
        self.assertEqual(
            sanitize_sitemap_url("https://crocobet.com/casino?lang=ka&token=SECRET&sid=1"),
            "https://crocobet.com/casino?lang=ka",
        )
        self.assertIsNone(sanitize_sitemap_url("javascript:alert(1)"))


class SitemapRawDiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "data" / "crocobet.com" / "raw"
        self.raw.mkdir(parents=True)
        (self.raw / "crocobet.com__robots.txt_abc123.html").write_text(
            "User-agent: *\nDisallow:\n\nSitemap: https://crocobet.com/sitemap.xml\n",
            encoding="utf-8",
        )
        (self.raw / "crocobet.com__sitemap.xml_abc123.html").write_text(
            URLSET, encoding="utf-8"
        )

    def test_reads_robots_and_sitemap_urls(self):
        robots = extract_declared_sitemaps(self.raw, "crocobet.com")
        self.assertEqual(robots["sitemaps"], ["https://crocobet.com/sitemap.xml"])
        result = discover_sitemap_urls(self.raw, "crocobet.com")
        self.assertEqual(result["declared_sitemaps"], ["https://crocobet.com/sitemap.xml"])
        self.assertEqual(result["sitemap_files"][0]["kind"], "urlset")
        self.assertEqual(len(result["urls"]), 8)
        self.assertNotIn("SECRET_TOKEN", json.dumps(result))
        self.assertEqual(result["schema"], "sitemap_discovery/1")

    def test_scope_discovery_uses_exact_sitemap_urls(self):
        links = discover_scope_links(self.raw, "crocobet.com")
        self.assertEqual(links["sports"][0]["subkind"], "sportsbook")
        self.assertIn(
            "https://crocobet.com/sport/pre-match?lang=ka",
            [row["url"] for row in links["sports"]],
        )
        self.assertIn(
            "https://crocobet.com/casino?primaryFilter=main&quaternaryFilter=all",
            [row["url"] for row in links["casino"]],
        )
        self.assertIn(
            "https://crocobet.com/slots?primaryFilter=main&secondaryFilter=egt",
            [row["url"] for row in links["casino"]],
        )
        self.assertTrue(
            all(row["source"] == "sitemap" for rows in links.values() for row in rows)
        )

        results = {
            "igaming_stack": {"findings": []},
            "contextual_evidence": {},
            "entity_resolution": {
                "primary_entity": {"name": "Full House LLC"},
                "licenses": [{"license_number": "19-10/001"}],
            },
        }
        plan = build_scope_plan("crocobet.com", self.raw, results)
        self.assertEqual(plan["pass_a"]["sitemap_urls_total"], 8)
        self.assertEqual(
            plan["pass_a"]["sitemap_scopes"], ["casino", "promotions", "sports"]
        )
        self.assertEqual(plan["sitemap"]["urls_total"], 8)
        self.assertIn("casino", plan["sitemap"]["urls_by_scope"])
        target_urls = {row["url"] for row in plan["pass_b"]["targets"]}
        self.assertIn(
            "https://crocobet.com/casino?primaryFilter=main&quaternaryFilter=all",
            target_urls,
        )
        self.assertTrue(any(
            url.startswith("https://crocobet.com/sport/") for url in target_urls
        ))
        self.assertIn("https://crocobet.com/promos/promos-main", target_urls)
        self.assertTrue(
            any(row.get("discovered_via") == "sitemap" for row in plan["pass_b"]["targets"])
        )
        self.assertTrue(all("SECRET_TOKEN" not in url for url in target_urls))


if __name__ == "__main__":
    unittest.main()
