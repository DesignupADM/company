import base64
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from stack_evidence import PublicGames, analyze
from stack_evidence.detector import JSON_RULES, RULES

HERE = Path(__file__).resolve().parents[1]
OPT = "https://sdk.optimove.net/v2/websdk/?client=PRIVATE"
SR = "https://widgets.sir.sportradar.com/PRIVATE/widgetloader"


def event(url=OPT, mime="text/javascript", status=200, ref=None, body=""):
    row = {
        "request": {
            "url": url,
            "method": "GET",
            "headers": [{"name": "Authorization", "value": "PRIVATE"}],
            "cookies": [{"name": "id", "value": "PRIVATE"}],
        },
        "response": {"status": status, "content": {"mimeType": mime, "text": body}},
    }
    if ref is not None:
        row["pageref"] = ref
    return row


def signals(result):
    return {s["rule"] for r in result["findings"] for s in r["signals"]}


def found(html):
    return signals(analyze(html, scope="casino"))


class TestEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "sample.har"

    def save(self, rows, **extra):
        self.file.write_text(
            json.dumps({"log": {"entries": rows, **extra}}), encoding="utf-8"
        )
        return self.file

    def test_rule_integrity(self):
        self.assertEqual(len(RULES), len({r["id"] for r in RULES}))
        self.assertTrue(all(r["source"].startswith("https://") for r in RULES))

    def test_csv_matches_canonical_registry(self):
        csv_path = Path(__file__).resolve().parents[1] / "Promofy-Stack-Indicators.csv"
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(
            {row["rule_id"] for row in rows}, {r["id"] for r in RULES}
        )
        self.assertEqual(len(rows), len(RULES))

    def test_every_rule(self):
        for r in RULES:
            k, v = r["kind"], r["pattern"]
            with self.subTest(rule=r["id"]):
                if k == "json":
                    continue
                if k == "path":
                    url = r["sample"]
                    self.assertIn(
                        r["id"], signals(analyze(har=self.save([event(url)])))
                    )
                    continue
                if k == "asset":
                    url = "https://" + v.replace("{segment}", "demo").replace(
                        "{version}", "7.2"
                    )
                    html = f'<script src="{url}"></script>'
                    self.assertIn(
                        r["id"], signals(analyze(har=self.save([event(url)])))
                    )
                elif k == "pair":
                    html = "<script>" + v.replace(" & ", "1;") + "{};</script>"
                elif k == "call":
                    html = f'<script>{v}("demo")</script>'
                elif k == "command":
                    fn, cmd = v.split()
                    html = f"""<button onclick="{fn}('{cmd}')">Go</button>"""
                elif k == "package":
                    html = f"<script type='module'>import S from \"{v}\"</script>"
                elif k == "element":
                    html = f"<{v}></{v}>"
                elif k == "attribute":
                    html = f"<div {v}></div>"
                elif k == "title":
                    html = f'<li data-game-title="{v}"></li>'
                elif k == "studio":
                    html = f'<li data-game-provider="{v.split(",")[0]}"></li>'
                elif k == "credit":
                    html = f"<footer>Powered by <a>{v.split(',')[0]}</a></footer>"
                else:
                    self.fail(k)
                self.assertIn(r["id"], found(html))

    def test_new_host_proxy_and_turnstile_rules(self):
        def request_event(url, method="GET", mime="text/javascript"):
            row = event(url, mime=mime)
            row["request"]["method"] = method
            return row

        rows = [
            request_event(
                "https://4c06.demo.seondfresolver.com/",
                method="POST",
                mime="application/json",
            ),
            request_event("https://static.ads-twitter.com/partner.js"),
            request_event("https://analytics.twitter.com/pixel/loader.js"),
            request_event(
                "https://www.example-casino.test/app-api/ph/capture",
                method="POST",
                mime="application/json",
            ),
            request_event("https://fs.example-casino.test/s/fs.js"),
            request_event("https://fs.example-casino.test/rec/bundle/v2"),
            request_event(
                "https://challenges.cloudflare.com/turnstile/v0/g/demo/api.js"
            ),
        ]
        self.assertTrue(
            {
                "seon_resolver",
                "twitter_ads_hosts",
                "posthog_proxy",
                "fullstory_first_party_proxy",
                "cloudflare_turnstile_api",
            }.issubset(signals(analyze(har=self.save(rows))))
        )
    def test_new_storefront_sdk_and_studio_rules(self):
        rows = [
            event(
                "https://cdn.softswiss.net/i/s4/hacksaw/LeViking94.png",
                mime="image/png",
            ),
            event("https://code.gist.build/web/3.31.1/gist.min.js"),
            event(
                "https://flag.lab.amplitude.com/sdk/v2/flags",
                mime="application/json",
            ),
            event(
                "wss://ws-eu.pusher.com/app/demo?protocol=7",
                mime="text/plain",
                status=101,
            ),
        ]
        got = signals(analyze(har=self.save(rows)))
        self.assertTrue(
            {
                "softswiss_cdn",
                "gist_web_loader",
                "amplitude_hosts",
                "pusher_realtime",
            }.issubset(got)
        )
        self.assertIn("studio_amatic", found('<li data-game-provider="AMATIC"></li>'))
        self.assertIn("studio_belatra", found('<li data-game-provider="Belatra"></li>'))

    def test_new_first_party_and_frontend_rules(self):
        html = (
            '<link href="/cdn/libs/css/fontawesome-5.13.0.min.css" rel="stylesheet">'
            '<link rel="preconnect" href="https://fpcdn.io">'
            '<script src="/miscellaneous/Comm100SharedJs"></script>'
            '<script src="https://vue.example.com/livechat.ashx?siteId=310"></script>'
        )
        got = found(html)
        self.assertIn("font_awesome_assets", got)
        self.assertIn("comm100_first_party", got)
        self.assertIn("fingerprint_hosts", got)
        self.assertEqual(
            signals(analyze(
                har=self.save([event(
                    "https://www.datadoghq-browser-agent.com/eu1/v5/datadog-rum.js"
                )])
            )) & {"datadog_browser_rum"},
            {"datadog_browser_rum"},
        )

    def test_json_storefront_catalogue_rules(self):
        producer_body = [
            {"id": 1, "name": "EVOLUTION", "displayName": "EVOLUTION", "private": "PRIVATE"},
            {"id": 2, "name": "AMATIC", "displayName": "AMATIC"},
            {"id": 3, "name": "TINY", "displayName": "TINY"},
            {"id": 4, "name": "BELATRA", "displayName": "Belatra"},
        ]
        lobby_body = [{
            "lobbyGames": [
                {
                    "game": {
                        "title": "Sweet Bonanza",
                        "producer": {"displayName": "PRAGMATIC PLAY"},
                        "private": "PRIVATE",
                    }
                },
                {
                    "game": {
                        "title": "Le Viking",
                        "producer": {"displayName": "HACKSAW"},
                    }
                },
            ]
        }]
        rows = [
            event(
                "https://lussurio1.com/api/front/producer/list",
                mime="application/json;charset=utf-8",
                body=json.dumps(producer_body),
            ),
            event(
                "https://lussurio1.com/api/front/lobby?country=en",
                mime="application/json;charset=utf-8",
                body=json.dumps(lobby_body),
            ),
        ]
        result = analyze(har=self.save(rows), scope="home")
        summary = result["json_catalogue"]
        self.assertEqual(
            set(summary["rules"]),
            {rule["id"] for _, rule in JSON_RULES},
        )
        self.assertEqual(summary["records"], 6)
        self.assertIn("PRAGMATIC PLAY", summary["suppliers"])
        self.assertEqual(
            summary["pairs"],
            [
                {"supplier": "HACKSAW", "title": "Le Viking"},
                {"supplier": "PRAGMATIC PLAY", "title": "Sweet Bonanza"},
            ],
        )
        by_provider = {row["provider"]: row for row in result["findings"]}
        self.assertEqual(by_provider["Evolution"]["state"], "supplier_label")
        self.assertEqual(by_provider["AMATIC"]["state"], "supplier_label")
        self.assertEqual(by_provider["Belatra"]["state"], "supplier_label")
        self.assertEqual(by_provider["Pragmatic Play"]["state"], "catalogue_pair")
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_repeat_asset(self):
        r = analyze(f'<script src="{OPT}"></script>', self.save([event(), event()]))
        self.assertEqual(len(r["findings"]), 1)
        self.assertEqual(r["findings"][0]["state"], "asset_delivered")
        self.assertNotIn("PRIVATE", json.dumps(r))
        self.assertEqual(r["primary_providers"], {})

    def test_failed_or_wrong_type(self):
        r = analyze(
            har=self.save(
                [event(status=n) for n in (0, 301, 402, 403, 500, 204, 206)]
                + [
                    event(mime="text/html"),
                    event(mime="application/json"),
                    {**event(), "_resourceType": "image"},
                ]
            )
        )
        self.assertFalse(r["findings"])

    def test_revalidation(self):
        r = analyze(har=self.save([event(status=304)]))
        self.assertEqual(r["findings"][0]["state"], "asset_revalidated")

    def test_redirect_followed_marks_pixel_as_redirect_not_failed(self):
        redirect = event(
            url="https://cnv.event.prod.bidr.io/log/cnv?ord=1",
            status=303,
        )
        redirect["response"]["redirectURL"] = (
            "https://cnv.event.prod.bidr.io/log/cnv?ord=1&_bee_ppp=1"
        )
        final = event(
            url="https://cnv.event.prod.bidr.io/log/cnv?ord=1&_bee_ppp=1",
            status=200,
            mime="image/gif",
        )
        r = analyze(har=self.save([redirect, final]))
        self.assertEqual(r["findings"][0]["state"], "redirect_followed")
        self.assertNotIn("bidr_conversion", r["excluded_assets"])
        self.assertNotIn("asset_not_successful", r["warnings"])

    def test_unfollowed_redirect_is_excluded(self):
        redirect = event(
            url="https://cnv.event.prod.bidr.io/log/cnv?ord=2",
            status=303,
        )
        redirect["response"]["redirectURL"] = (
            "https://cnv.event.prod.bidr.io/log/cnv?ord=2&_bee_ppp=1"
        )
        r = analyze(har=self.save([redirect]))
        self.assertEqual(r["findings"], [])
        self.assertIn("asset_redirected", r["warnings"])
        self.assertIn("redirect_not_followed", r["excluded_assets"]["bidr_conversion"])

    def test_unknown_type(self):
        self.assertEqual(
            analyze(har=self.save([event(mime="")]))["findings"][0]["state"],
            "untyped_response",
        )

    def test_domain_negative(self):
        for url in [
            "https://sdk.optimove.net.example/v2/websdk/",
            "https://sdk.optimove.net@invalid.example/v2/websdk/",
            "https://example.invalid/?url=" + OPT,
            "https://sdk.optimove.net/v2/websdk/other",
            "https://example.invalid/sdk.js",
            "data:text/html," + OPT,
        ]:
            self.assertFalse(found(f'<script src="{url}"></script>'))

    def test_staging_and_case(self):
        self.assertFalse(
            found(
                '<script src="https://widgets-static.int.databet.cloud/bootstrap.js"></script>'
            )
        )
        self.assertEqual(
            found('<script src="//SDK.OPTIMOVE.NET/v2/websdk/"></script>'), {"opti"}
        )

    def test_decoys(self):
        self.assertFalse(
            found("""<script type="application/json">_smartico.init("x")</script>
        <pre>Powered by Kambi</pre><p>We interviewed Optimove and NetEnt.</p>
        <script>/* exponea.start() */ let x = "braze.initialize()"; // _smartico.init()
        </script><a href="https://sdk.optimove.net/v2/websdk/">Vendor</a>
        <template><script>_smartico.init()</script></template>""")
        )

    def test_missing_secondary_evidence(self):
        self.assertFalse(found('<script>window.fasttrackbrand="PRIVATE"</script>'))
        self.assertFalse(
            found(
                '<script>window.fasttrackbrand="x"</script><script>window.fasttrack={}</script>'
            )
        )

    def test_module_separation(self):
        self.assertEqual(
            found("<script>_smartico . init ('a'); _smartico.dp('dp:inbox')</script>"),
            {"sm_init", "sm_inbox"},
        )
        self.assertEqual(found("<script>_smartico.dp('dp:gf')</script>"), {"sm_gf"})
        self.assertEqual(signals(analyze(har=self.save([event(SR)]))), {"sr"})
        self.assertEqual(
            found("<footer>Powered by Kambi Odds Feed+</footer>"),
            {"credit_kambi_odds_feed"},
        )
        self.assertEqual(
            found("<footer>Powered by Kambi</footer>"), {"credit_kambi_vendor_only"}
        )

    def test_games_scoped(self):
        html = '<div data-game-provider="Play’n GO" data-game-title="Reactoonz™"></div>'
        self.assertFalse(analyze(html)["findings"])
        self.assertEqual(
            analyze(html, scope="casino")["findings"][0]["state"], "catalogue_pair"
        )
        self.assertFalse(found('<div data-provider="Evolution">Ordinary text</div>'))
        self.assertEqual(
            analyze('<img class="provider-logo" alt="Evolution">', scope="casino")[
                "findings"
            ][0]["state"],
            "filter_label",
        )

    def test_conflicting_pair(self):
        r = analyze(
            scope="casino",
            catalogue=[{"supplier": "NetEnt", "title": "Gonzo’s Quest Megaways"}],
        )
        self.assertTrue(r["conflicting_pairs"])
        self.assertFalse(r["findings"])

    def test_exact_title(self):
        for title, vendor in [
            ("Gonzo's Quest", "NetEnt"),
            ("Gonzo's Quest Megaways", "Red Tiger"),
            ("Aviator", "SPRIBE"),
        ]:
            r = analyze(scope="casino", catalogue=[{"title": title}])["findings"][0]
            self.assertEqual((r["provider"], r["state"]), (vendor, "title_hint"))
        self.assertFalse(
            analyze(scope="casino", catalogue=[{"title": "Aviator promo text"}])[
                "findings"
            ]
        )

    def test_isolate_page(self):
        path = self.save([event(ref="first"), event(SR, ref="second"), event(SR)])
        with self.assertRaises(ValueError):
            analyze(har=path)
        self.assertEqual(signals(analyze(har=path, page_ref="first")), {"opti"})
        with self.assertRaises(ValueError):
            analyze(har=path, page_ref="unknown")

    def test_embedded_body(self):
        body = json.dumps(
            {
                "data": {
                    "items": [
                        {
                            "product": {"name": "Pragmatic Play"},
                            "name": "Gates of Olympus",
                            "unrelated": "PRIVATE",
                        }
                    ]
                }
            }
        )
        for encoded in (True, False):
            r = event(
                "https://example.invalid/catalogue", "application/json", body=body
            )
            if encoded:
                r["response"]["content"].update(
                    text=base64.b64encode(body.encode()).decode(), encoding="base64"
                )
            path = self.save([r])
            self.assertFalse(analyze(har=path, scope="casino")["findings"])
            got = analyze(
                har=path,
                scope="casino",
                public_games=PublicGames(0, "data.items", "product"),
            )
            self.assertNotIn("PRIVATE", json.dumps(got))
            self.assertEqual(got["findings"][0]["state"], "catalogue_pair")

    def test_invalid_selection(self):
        path = self.save([event()])
        with self.assertRaises(ValueError):
            analyze(har=path, scope="casino", public_games=PublicGames(0))
        with self.assertRaises(ValueError):
            analyze(har=path, scope="casino", public_games=PublicGames(1))
        with self.assertRaises(ValueError):
            analyze(har=path, public_games=PublicGames(0))

    def test_restrictions(self):
        got = analyze("<script>braze.initialize()</script>", self.file, restricted=True)
        self.assertFalse(got["findings"])

    def test_bad_archive(self):
        self.file.write_text('{"log":{"entries": [PRIVATE]}')
        p = subprocess.run(
            [sys.executable, "-m", "stack_evidence", "--har", str(self.file)],
            capture_output=True,
            check=False,
        )
        self.assertEqual(p.returncode, 2)
        self.assertNotIn(b"PRIVATE", p.stdout + p.stderr)

    def test_fixture(self):
        base = HERE / "examples"
        r = analyze(
            (base / "page.html.txt").read_text(encoding="utf8"),
            base / "page.har",
            scope="casino",
            public_games=PublicGames(2, supplier="product"),
        )
        self.assertEqual(
            r, json.loads((base / "expected.json").read_text(encoding="utf8"))
        )
