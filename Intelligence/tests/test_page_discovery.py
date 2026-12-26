"""Tests for prioritized high-value page discovery."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.page_discovery import discover_priority_pages
from Intelligence.scope_discovery import build_scope_plan

BETLIVE_PAGES = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://www.betlive.com/ka/home</loc></url>
  <url><loc>https://www.betlive.com/ka/sport</loc></url>
  <url><loc>https://betlive.com/ka/slots</loc></url>
  <url><loc>https://betlive.com/ka/slots/PragmaticPlay</loc></url>
  <url><loc>https://betlive.com/ka/slots/PragmaticPlay/GatesofOlympus</loc></url>
  <url><loc>https://betlive.com/ka/info/terms/general</loc></url>
  <url><loc>https://betlive.com/ka/info/content/privacy</loc></url>
  <url><loc>https://betlive.com/ka/info/content/cookies</loc></url>
  <url><loc>https://betlive.com/ka/casino/live-roulette</loc></url>
  <url><loc>https://betlive.com/ka/payments?token=SECRET</loc></url>
</urlset>
"""


class PriorityPageDiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "data" / "betlive.com" / "raw"
        self.raw.mkdir(parents=True)
        (self.raw / "betlive.com__sitemap-pages_abc.html").write_text(
            BETLIVE_PAGES, encoding="utf-8"
        )
        (self.raw / "network_betlive.com.html").write_text(
            "<html><body>"
            '<a href="/ka/sport/prematch">Sport</a>'
            '<a href="/ka/sport/live">Live Sport</a>'
            '<a href="/ka/promotions">Promotions</a>'
            '<a href="/ka/promotions/11">Promo 11</a>'
            '<a href="/ka/vip">VIP</a>'
            "</body></html>",
            encoding="utf-8",
        )

    def test_discovers_all_priority_categories_and_excludes_game_details(self):
        plan = discover_priority_pages(self.raw, "betlive.com")
        by_category = {
            row["category"]: row for row in plan["priorities"]
        }
        self.assertEqual(plan["schema"], "page_discovery/1")
        self.assertEqual(plan["summary"]["categories_found"], 7)
        self.assertEqual(plan["summary"]["categories_missing"], 0)
        self.assertEqual(
            [row["category"] for row in plan["priorities"]],
            [
                "terms_conditions",
                "sportsbook_live_betting",
                "slots_provider_filter",
                "live_casino",
                "payments_deposits_withdrawals",
                "promotions_loyalty_tournaments",
                "privacy_cookie_policy",
            ],
        )
        self.assertEqual(
            by_category["terms_conditions"]["selected_targets"][0]["url"],
            "https://betlive.com/ka/info/terms/general",
        )
        sports_urls = [
            row["url"] for row in by_category["sportsbook_live_betting"]["selected_targets"]
        ]
        self.assertTrue(any(url.endswith("/ka/sport/prematch") for url in sports_urls))
        self.assertTrue(any(url.endswith("/ka/sport/live") for url in sports_urls))
        slot_urls = [
            row["url"] for row in by_category["slots_provider_filter"]["selected_targets"]
        ]
        self.assertIn("https://betlive.com/ka/slots", slot_urls)
        self.assertIn("https://betlive.com/ka/slots/PragmaticPlay", slot_urls)
        self.assertFalse(any("GatesofOlympus" in url for url in slot_urls))
        self.assertEqual(
            by_category["live_casino"]["selected_targets"][0]["url"],
            "https://betlive.com/ka/casino/live-roulette",
        )
        self.assertEqual(
            by_category["payments_deposits_withdrawals"]["selected_targets"][0]["url"],
            "https://betlive.com/ka/payments",
        )
        promo_urls = [
            row["url"] for row in by_category["promotions_loyalty_tournaments"]["selected_targets"]
        ]
        self.assertTrue(any(url.endswith("/ka/promotions") for url in promo_urls))
        privacy_urls = [
            row["url"] for row in by_category["privacy_cookie_policy"]["selected_targets"]
        ]
        self.assertEqual(
            privacy_urls,
            [
                "https://betlive.com/ka/info/content/privacy",
                "https://betlive.com/ka/info/content/cookies",
            ],
        )
        self.assertNotIn("SECRET", json.dumps(plan))

    def test_missing_payments_route_disallowed_by_robots_is_labelled_login_required(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        raw = Path(tmp.name) / "data" / "betlive.com" / "raw"
        raw.mkdir(parents=True)
        (raw / "betlive.com__robots.txt_abc.html").write_text(
            "User-agent: *\nDisallow: /ka/account\nDisallow: /ka/payments\n",
            encoding="utf-8",
        )
        plan = discover_priority_pages(raw, "betlive.com")
        payments = next(
            row for row in plan["priorities"]
            if row["category"] == "payments_deposits_withdrawals"
        )
        self.assertEqual(payments["status"], "login_required_or_private")
        self.assertTrue(payments["requires_login"])
        self.assertIn("/ka/payments", payments["robots_disallowed_paths"])
        self.assertIn("login required", payments["access_note"])
        self.assertEqual(
            plan["login_required_categories"],
            ["payments_deposits_withdrawals"],
        )

    def test_scope_plan_includes_priority_targets_and_metadata(self):
        results = {
            "igaming_stack": {"findings": []},
            "contextual_evidence": {},
            "entity_resolution": {},
        }
        plan = build_scope_plan("betlive.com", self.raw, results)
        self.assertIn("page_discovery", plan)
        self.assertEqual(plan["page_discovery"]["summary"]["categories_found"], 7)
        self.assertIn(
            "terms_conditions", plan["pass_a"]["priority_categories_found"]
        )
        targets = plan["pass_b"]["targets"]
        self.assertLessEqual(len(targets), 12)
        by_url = {row["url"]: row for row in targets}
        by_path = {row["url"].split("://", 1)[1].split("/", 1)[1] if "://" in row["url"] and "/" in row["url"].split("://", 1)[1] else row["url"]: row for row in targets}
        terms = by_path["ka/info/terms/general"]
        self.assertEqual(terms["page_priority"], 1)
        self.assertEqual(terms["page_category"], "terms_conditions")
        self.assertEqual(terms["scope"], "terms")
        self.assertEqual(
            terms["what_to_collect"],
            "Legal entity, company ID, permits, restricted countries",
        )
        self.assertIn("priority_page:terms_conditions", terms["triggers"])
        payments = by_path["ka/payments"]
        self.assertEqual(payments["scope"], "payments")
        self.assertEqual(payments["page_priority"], 5)
        self.assertTrue(any(
            row["page_category"] == "slots_provider_filter" for row in targets
        ))

        # Once captured by path, priority targets are not re-queued.
        captured = {row["url"] for row in targets if row.get("page_priority")}
        replan = build_scope_plan(
            "betlive.com",
            self.raw,
            results,
            normalized_evidence={
                "captures": [
                    {
                        "capture_id": f"capture-{idx}",
                        "scope": "other",
                        "page_url": url.split("?", 1)[0],
                        "restricted": False,
                        "auxiliary": False,
                    }
                    for idx, url in enumerate(captured)
                ],
                "summary": {},
            },
        )
        replan_urls = {row["url"] for row in replan["pass_b"]["targets"]}
        self.assertFalse(captured & replan_urls)


if __name__ == "__main__":
    unittest.main()
