import unittest
from pathlib import Path

from examples.worker_adapter import process_capture
from stack_evidence import analyze


class IntegrationTests(unittest.TestCase):
    def test_combined_primitive_signals(self):
        page = """<script>window.fasttrackbrand = "placeholder"; window.fasttrack = {};
        new window.FastTrackLoader();</script>
        <script type="module">import { feature } from '@softconstruct/betchain-core-client/hooks';</script>
        <databet-widget></databet-widget>
        <div data-sr-widget="matchTrackerPlus"></div>"""
        out = analyze(page, scope="sports")
        self.assertEqual(
            {x["component"] for x in out["findings"]},
            {"onsite_messaging", "platform_sdk", "sports_widget"},
        )
        self.assertEqual(out["primary_providers"], {})

    def test_comparison_not_assignment(self):
        self.assertFalse(
            analyze(
                "<script>if (window.fasttrackbrand===1 && window.fasttrack===1) {}</script>"
            )["findings"]
        )

    def test_empty_or_restricted(self):
        row = {
            "capture_id": "synthetic",
            "brand_market_id": "unit",
            "observed_at": "2026-12-23",
            "scope": "home",
            "rendered_text": "",
            "access": "public_ok",
        }
        self.assertEqual(process_capture(row)["outcome"], "incomplete")
        self.assertEqual(
            process_capture({**row, "access": "challenge"})["reason"],
            "access_restricted",
        )

    def test_adapter_end_to_end(self):
        root = Path(__file__).resolve().parents[1] / "examples"
        out = process_capture(
            {
                "capture_id": "synthetic",
                "brand_market_id": "unit",
                "observed_at": "2026-12-23",
                "scope": "casino",
                "rendered_text": (root / "page.html.txt").read_text(encoding="utf8"),
                "har_path": root / "page.har",
                "access": "public_ok",
                "approved_public_listing": {"entry": 2, "supplier": "product"},
            }
        )
        self.assertEqual(out["outcome"], "review_observations")
        self.assertEqual(len(out["evidence"]["findings"]), 9)
        self.assertEqual(len({r["provider"] for r in out["evidence"]["findings"]}), 8)
        self.assertEqual(
            out["evidence"]["excluded_assets"], {"fast_track": ["asset_not_successful"]}
        )

    def test_no_data_body_scan(self):
        cases = [
            "<script type='application/ld+json'>_smartico.init()</script>",
            "<div>Sweet Bonanza</div>",
            "<a href='https://lib.rewards.tech/loader/fasttrack-crm.js'>demo</a>",
            "<footer>Powered by our in-house team with Kambi experience</footer>",
        ]
        for page in cases:
            self.assertFalse(analyze(page, scope="casino")["findings"])
