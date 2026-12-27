"""Tests for two-pass scope discovery."""
import tempfile
import unittest
from pathlib import Path

from Intelligence.scope_discovery import build_scope_plan, discover_scope_links


class ScopeDiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "data" / "example.com" / "raw"
        self.raw.mkdir(parents=True)
        (self.raw / "network_example.com.html").write_text(
            "<html><head><title>Example</title></head><body>"
            '<a href="/casino">Casino</a>'
            '<a href="/casino-guide/">Casino Guide</a>'
            '<a href="/live-casino">Live Casino</a>'
            '<a href="/sportsbook">Sportsbook</a>'
            '<a href="/promotions?token=SECRET_QUERY">Promotions</a>'
            '<a href="/vip">VIP</a>'
            '<a href="/privacy-policy">Privacy Policy</a>'
            '<a href="/login/casino">Login</a>'
            '<a href="https://external.example/casino">External</a>'
            "</body></html>",
            encoding="utf-8",
        )

    def test_discovers_primary_product_links_and_drops_query_values(self):
        links = discover_scope_links(self.raw, "example.com")
        casino_urls = [row["url"] for row in links["casino"]]
        self.assertIn("https://example.com/casino", casino_urls)
        self.assertTrue(all("SECRET_QUERY" not in url and "?" not in url for url in casino_urls))
        self.assertEqual(links["sports"][0]["url"], "https://example.com/sportsbook")
        self.assertEqual(links["promotions"][0]["url"], "https://example.com/promotions")
        self.assertEqual(links["loyalty"][0]["url"], "https://example.com/vip")
        self.assertTrue(any(row["subkind"] == "privacy" for row in links["terms"]))
        self.assertTrue(any(row["subkind"] == "live_dealer" for row in links["casino"]))

    def test_nested_loyalty_is_targeted_once_and_recognized_after_capture(self):
        from Intelligence.analyzers.igaming_stack import _infer_scope
        from Intelligence.evidence_normalizer import infer_scope

        url = "https://example.com/promotions/poker/loyalty-club"
        (self.raw / "network_example.com.html").write_text(
            '<a href="/promotions">Promotions</a><a href="/promotions/poker">Poker</a>'
            '<a href="/promotions/poker/loyalty-club"></a>'
            '<a href="/login/loyalty">Private</a>'
        )
        captures = [{"scope": "promotions", "page_url": "https://example.com/promotions"}]
        captures.append({"scope": "promotions", "page_url": "https://example.com/promotions/poker"})
        evidence = {"captures": captures}
        plan = build_scope_plan("example.com", self.raw, {}, normalized_evidence=evidence)
        targets = plan["pass_b"]["targets"]
        self.assertEqual([(t["url"], t["scope"]) for t in targets], [(url, "loyalty")])
        self.assertEqual(targets[0]["page_priority"], 6)
        stem = "example.com__promotions_poker_loyalty_club_abcdef12"
        self.assertEqual(_infer_scope(stem, "example.com"), "loyalty")
        self.assertEqual(infer_scope(url, stem), "loyalty")
        self.assertEqual(infer_scope("", stem), "loyalty")
        captures.append({"scope": "loyalty", "page_url": url})
        refreshed = build_scope_plan("example.com", self.raw, {}, normalized_evidence=evidence)
        self.assertFalse(refreshed["pass_b"]["needs_collection"])

    def test_builds_pass_b_targets_only_for_missing_intelligence(self):
        results = {
            "igaming_stack": {
                "findings": [{
                    "provider": "Google",
                    "component": "tag_container",
                    "category": "analytics",
                    "state": "asset_delivered",
                }],
                "provider_summary": {"Google": {}},
            },
            "contextual_evidence": {
                "game_cards_summary": {"cards_found": 0, "matched_registry_cards": 0},
                "provider_filter_summary": {"filters_found": 0},
                "provider_listings": [],
            },
            "entity_resolution": {"licenses": [{"license_number": "LIC-1"}], "primary_entity": {"name": "Example Ltd"}},
        }
        plan = build_scope_plan("example.com", self.raw, results)
        self.assertTrue(plan["pass_b"]["needs_collection"])
        target_urls = {row["url"] for row in plan["pass_b"]["targets"]}
        self.assertIn("https://example.com/sportsbook", target_urls)
        self.assertIn("https://example.com/vip", target_urls)
        self.assertIn("https://example.com/promotions", target_urls)
        # Analytics exists and entity/licence data exists, so those gaps are not raised.
        gap_codes = {row["gap"] for row in plan["intelligence_gaps"]}
        self.assertNotIn("analytics_subprocessor_attribution_missing", gap_codes)
        self.assertNotIn("legal_entity_or_licensing_information_missing", gap_codes)
        self.assertIn("sportsbook_platform_unidentified", gap_codes)
        self.assertEqual(plan["collection_policy"]["store_network_capture_by_scope"], True)
        # All targets bounded and query-free.
        self.assertLessEqual(len(plan["pass_b"]["targets"]), 8)
        self.assertTrue(all("?" not in row["url"] for row in plan["pass_b"]["targets"]))

    def test_already_captured_targets_are_not_recollected(self):
        # Capture all scope pages by adding scoped filenames.
        for scope, name in (
            ("casino", "casino"),
            ("sports", "sportsbook"),
            ("promotions", "promotions"),
            ("loyalty", "vip"),
            ("terms", "privacy-policy"),
        ):
            (self.raw / f"example.com__{name}_abc123.html").write_text(
                f"<html><head><title>{scope}</title></head><body></body></html>",
                encoding="utf-8",
            )
        results = {"igaming_stack": {"findings": []}, "contextual_evidence": {}, "entity_resolution": {}}
        plan = build_scope_plan("example.com", self.raw, results)
        already = [
            row for row in plan["pass_b"]["unresolved_gaps"]
            if row.get("status") == "already_captured"
        ]
        self.assertTrue(already)
        self.assertNotIn("https://example.com/casino", {row["url"] for row in plan["pass_b"]["targets"]})


if __name__ == "__main__":
    unittest.main()
