"""Tests for JSON-LD and contextual provider-listing evidence extraction."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.analyzers.contextual_evidence import analyze


class ContextualEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Use the operator domain whose provider-code mapping (BS -> Betsoft)
        # is explicitly reviewed/scoped in provider_code_mappings.json.
        self.raw = Path(tmp.name) / "data" / "betus.com.pa" / "raw"
        self.raw.mkdir(parents=True)

    def test_extracts_json_ld_and_contextual_studio_listings(self):
        html = (
            "<html><head><title>Example Casino</title>"
            '<script type="application/ld+json">'
            + json.dumps({
                "@context": "https://schema.org",
                "@graph": [{
                    "@type": "Organization",
                    "name": "Example Casino",
                    "legalName": "Example Operator Limited",
                    "url": "https://example.com/",
                    "address": {"addressLocality": "Malta", "addressCountry": "MT"},
                }],
            })
            + "</script></head><body>"
            "<p>Here are the studios behind the games:</p><ul>"
            '<li><a href="/en-gb/playtech">Playtech</a></li>'
            '<li><a href="/en-gb/games/search?studioSlugs=red_tiger">Red Tiger</a></li>'
            '<li><a href="/en-gb/games/search?studioSlugs=unknown_studio">Unknown Studio</a></li>'
            "</ul>"
            "<section><p>Our Providers</p>"
            '<a href="/games-by-provider/100"><img alt="EVOLUTION" '
            'src="https://cdn.example/ps1/EVOLUTION.svg"></a>'
            '<a href="/games-by-provider/101"><img alt="AMATIC" '
            'src="https://cdn.example/ps1/AMATIC.svg"></a>'
            '<a href="/games-by-provider/102"><img alt="UNKNOWNSTUDIO" '
            'src="https://cdn.example/ps1/UNKNOWNSTUDIO.svg"></a>'
            '<a href="/providers">See All</a>'
            "</section></body></html>"
        )
        (self.raw / "network_example.com.html").write_text(html, encoding="utf-8")
        (self.raw / "casumo.com__robots.txt_abc123.html").write_text(
            "User-agent: *\nDisallow: /", encoding="utf-8"
        )
        (self.raw / "network_challenge.com.html").write_text(
            "<html><head><title>Just a moment...</title></head><body></body></html>",
            encoding="utf-8",
        )
        result = analyze(self.raw)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["json_ld_summary"]["entity_count"], 1)
        entity = result["structured_entities"][0]
        self.assertEqual(entity["legal_name"], "Example Operator Limited")
        self.assertEqual(entity["address"]["addressLocality"], "Malta")
        self.assertEqual(result["totals"]["robots_files_ignored"], 1)
        self.assertEqual(result["totals"]["restricted_pages_skipped"], 1)
        self.assertEqual(result["totals"]["substantive_pages"], 1)

        by_label = {row["provider_label"]: row for row in result["provider_listings"]}
        self.assertEqual(by_label["Playtech"]["registry_provider"], "Playtech")
        self.assertTrue(by_label["Playtech"]["in_registry"])
        self.assertEqual(by_label["Red Tiger"]["registry_provider"], "Red Tiger")
        self.assertIsNone(by_label["Unknown Studio"]["registry_provider"])
        self.assertFalse(by_label["Unknown Studio"]["in_registry"])
        self.assertEqual(by_label["EVOLUTION"]["registry_provider"], "Evolution")
        self.assertEqual(by_label["EVOLUTION"]["listing_type"], "provider_logo_grid")
        self.assertEqual(by_label["AMATIC"]["registry_provider"], "AMATIC")
        self.assertTrue(by_label["AMATIC"]["in_registry"])
        self.assertEqual(by_label["AMATIC"]["listing_type"], "provider_logo_grid")
        self.assertFalse(by_label["UNKNOWNSTUDIO"]["in_registry"])
        self.assertNotIn("See All", by_label)
        for row in by_label.values():
            self.assertEqual(row["evidence_state"], "operator_disclosure")
            self.assertTrue(row["review_required"])
            self.assertTrue(row["not_game_catalogue_evidence"])
        self.assertIn("Playtech", result["provider_summary"])
        self.assertIn("Evolution", result["provider_summary"])
        self.assertTrue(result["evidence_ledger"])
        self.assertTrue(all(
            row["source_type"] in {"operator_website", "operator_marketing_page"}
            for row in result["evidence_ledger"]
        ))

    def test_extracts_game_cards_provider_codes_and_provider_filters(self):
        html = (
            "<html><head><title>BetUS</title></head><body>"
            '<a class="cgame" href="https://example.com/online-casino/launch/?provider=DRG&amp;game=1347&amp;playMode=Real" '
            'aria-label="Play Wilderness Wolves">'
            '<img class="cgame__img" src="https://fuse.example/media/Wilderness-Wolves.png" '
            'alt="Wilderness Wolves Game Cover"></a>'
            '<a class="cgame" href="/online-casino/launch/?game=24290&amp;partner=DC" '
            'aria-label="Play Zombolics">'
            '<img src="https://fuse.example/media/Zombolics.png" alt="Zombolics Game Cover"></a>'
            '<a class="cgame" href="/online-casino/launch/?provider=BS&amp;game=877" '
            'aria-label="Play Ultimate Golden Dragon">'
            '<img src="https://fuse.example/media/Golde-Dragon.png" alt="Ultimate Golden Dragon Game Cover"></a>'
            '<a href="/online-casino/?provider=BS">Betsoft <span>222</span></a>'
            '<a href="/online-casino/live-dealer/?provider=FreshDeck">PLAY NOW</a>'
            '<a href="/online-casino/launch/?provider=DRG&amp;game=1347">Play Now</a>'
            "</body></html>"
        )
        (self.raw / "network_example.com.html").write_text(html, encoding="utf-8")
        result = analyze(self.raw)
        cards = {row["title"]: row for row in result["game_cards"]}
        self.assertEqual(cards["Wilderness Wolves"]["registry_provider"], "Dragon Gaming")
        self.assertEqual(cards["Wilderness Wolves"]["match_basis"], "title_rule")
        self.assertEqual(cards["Zombolics"]["registry_provider"], "Onlyplay")
        self.assertEqual(cards["Ultimate Golden Dragon"]["registry_provider"], "Betsoft")
        self.assertEqual(cards["Ultimate Golden Dragon"]["match_basis"], "provider_code_rule")
        self.assertEqual(cards["Ultimate Golden Dragon"]["provider_code"], "BS")
        self.assertEqual(cards["Wilderness Wolves"]["artwork_file"], "Wilderness-Wolves.png")
        self.assertEqual(cards["Wilderness Wolves"]["evidence_state"], "catalogue_observation")
        summary = result["game_cards_summary"]
        self.assertEqual(summary["cards_found"], 3)
        self.assertEqual(summary["matched_registry_cards"], 3)
        self.assertEqual(summary["unresolved_cards"], 0)
        self.assertEqual(
            summary["providers"],
            ["Betsoft", "Dragon Gaming", "Onlyplay"],
        )
        filters = {row["label"]: row for row in result["provider_filters"]}
        self.assertEqual(set(filters), {"Betsoft"})
        self.assertEqual(filters["Betsoft"]["registry_provider"], "Betsoft")
        self.assertEqual(filters["Betsoft"]["reported_count"], 222)
        self.assertEqual(result["provider_filter_summary"]["reported_count_sum"], 222)
        self.assertEqual(
            [row["title"] for row in result["game_cards"]],
            ["Wilderness Wolves", "Zombolics", "Ultimate Golden Dragon"],
        )

    def test_flags_structured_data_domain_mismatch(self):
        html = (
            "<html><head><title>Primebet</title>"
            '<script type="application/ld+json">'
            + json.dumps({
                "@context": "https://schema.org",
                "@type": "Organization",
                "name": "Primebet",
                "url": "https://primebet.io",
                "logo": "https://primebet.io/brand/primebet/icon-512.png",
            })
            + "</script></head><body><h1>Primebet</h1></body></html>"
        )
        (self.raw / "network_primebet.link.har").write_text(
            json.dumps({"log": {"entries": [{
                "request": {"method": "GET", "url": "https://primebet.link/en/"},
                "response": {"status": 200, "content": {"mimeType": "text/html"}},
            }]}}),
            encoding="utf-8",
        )
        (self.raw / "network_primebet.link.html").write_text(html, encoding="utf-8")
        result = analyze(self.raw)
        self.assertEqual(result["json_ld_summary"]["domain_mismatch_count"], 1)
        entity = result["structured_entities"][0]
        self.assertTrue(entity["domain_mismatch"])
        self.assertEqual(entity["expected_domain"], "primebet.link")
        self.assertEqual(entity["declared_domain"], "primebet.io")
        self.assertEqual(
            entity["domain_mismatch_type"], "structured_data_domain_mismatch"
        )
        self.assertIn("structured_data_domain_mismatch", result["warnings"])
        self.assertEqual(len(result["structured_domain_mismatches"]), 1)

        # Same-domain structured data is not flagged.
        matching = html.replace("https://primebet.io", "https://www.primebet.link")
        (self.raw / "network_primebet.link.html").write_text(matching, encoding="utf-8")
        clean = analyze(self.raw)
        self.assertEqual(clean["json_ld_summary"]["domain_mismatch_count"], 0)
        self.assertFalse(clean["structured_entities"][0]["domain_mismatch"])
        self.assertNotIn("structured_data_domain_mismatch", clean["warnings"])

    def test_provider_path_cards_and_game_tiles_are_separated(self):
        html = (
            "<html><head><title>Slots</title></head><body>"
            '<a href="/ka/slots/Playson"><img alt="Playson" src="/img/playson.png"></a>'
            '<a href="/ka/slots/HacksawGaming"><img alt="Hacksaw" src="/img/hacksaw.png"></a>'
            '<a href="/ka/slots/Yggdrasil"><img alt="Yggdrasil" src="/img/ygg.png"></a>'
            '<a href="/ka/slots"><img alt="SLOT" src="/img/slots.svg"></a>'
            '<game-card><div class="overlay"><img '
            'alt="PragmaticPlay-ის სლოტი Gates of Olympus - ითამაშე ახლა" '
            'src="https://cdn.example/gates.png"></div>'
            '<div class="vendor-service-name"> Pragmatic Play </div></game-card>'
            "</body></html>"
        )
        (self.raw / "network_example.com.html").write_text(html, encoding="utf-8")
        result = analyze(self.raw)
        listings = {row["provider_label"]: row for row in result["provider_listings"]}
        self.assertIn("Playson", listings)
        self.assertEqual(listings["Playson"]["registry_provider"], "Playson")
        self.assertEqual(listings["Playson"]["listing_type"], "provider_path_card")
        self.assertIn("Hacksaw", listings)
        self.assertEqual(listings["Hacksaw"]["registry_provider"], "Hacksaw Gaming")
        self.assertEqual(listings["Yggdrasil"]["registry_provider"], "Yggdrasil Gaming")
        self.assertTrue(all(
            row.get("operator_listing_status") == "listed_by_operator_not_technically_confirmed"
            for row in result["provider_listings"]
        ))
        cards = {row["title"]: row for row in result["game_cards"]}
        self.assertIn("Gates of Olympus", cards)
        self.assertEqual(cards["Gates of Olympus"]["registry_provider"], "Pragmatic Play")
        self.assertNotIn("Playson", cards)
        self.assertNotIn("SLOT", cards)

    def test_extracts_terms_legal_entity_company_id_and_permits(self):
        html = (
            "<html><head><title>Terms</title></head><body>"
            "<p>შპს „ბეთლაივის“ (ს/ნ 404983238) სისტემურ-ელექტრონული "
            "თამაშობების ორგანიზება ნებართვა #19-11/010 და #19-10/003.</p>"
            "<p>ასაკობრივი შეზღუდვა 25 წლამდე.</p>"
            "</body></html>"
        )
        raw = Path(self.raw.parent.parent) / "betlive.com" / "raw"
        raw.mkdir(parents=True, exist_ok=True)
        (raw / "network_betlive.com__terms.html").write_text(html, encoding="utf-8")
        result = analyze(raw)
        terms = result["terms_findings"]
        self.assertEqual(terms["pages_checked"], 1)
        self.assertIn("404983238", terms["company_ids"])
        self.assertTrue(terms["checks"]["has_company_id"])
        self.assertTrue(terms["checks"]["has_legal_entity_mention"])
        self.assertTrue(any("ბეთლაივის" in item for item in terms["legal_entity_mentions"]))
        self.assertIn("19-11/010", terms["permit_numbers"])
        self.assertIn("19-10/003", terms["permit_numbers"])
        self.assertTrue(terms["restriction_mentions"])

    def test_embedded_catalogue_and_game_tiles_exclude_app_store_links(self):
        embedded = (
            "<html><head><title>Slots</title></head><body>"
            "<script>window.__remixContext = "
            + json.dumps({"games": [{
                "id": "uuid-1",
                "gameName": "Big Bass Splash",
                "gameProvider": "Pragmatic Play:48",
                "gameURL": "/all-games/big-bass-splash/",
            }]})
            + ";</script>"
            '<a href="https://play.google.com/store/apps/details?id=com.example.app">'
            '<img alt="Download in Google Play" src="/google-play-button.png"></a>'
            "</body></html>"
        )
        (self.raw / "network_example.com.html").write_text(embedded, encoding="utf-8")
        live = (
            "<html><head><title>Live Casino</title></head><body>"
            '<div data-testid="game-tile">'
            '<img data-testid="game-tile-logo" alt="Live Demo Roulette" '
            'src="https://cdn.example/live-demo.png">'
            "</div>"
            "<p>Our live casino features games from licensed providers, "
            "including Evolution, Pragmatic Play Live and Playtech.</p>"
            "</body></html>"
        )
        (self.raw / "network_example.com__live-casino.html").write_text(live, encoding="utf-8")
        result = analyze(self.raw)
        cards = {row["title"]: row for row in result["game_cards"]}
        self.assertIn("Big Bass Splash", cards)
        self.assertEqual(cards["Big Bass Splash"]["registry_provider"], "Pragmatic Play")
        self.assertEqual(cards["Big Bass Splash"]["provider_code"], "48")
        self.assertEqual(cards["Big Bass Splash"]["launch_path"], "/all-games/big-bass-splash/")
        self.assertIn("Live Demo Roulette", cards)
        self.assertNotIn("Download in Google Play", cards)
        listings = {row["registry_provider"]: row for row in result["provider_listings"] if row.get("registry_provider")}
        self.assertIn("Evolution", listings)
        self.assertIn("Pragmatic Play", listings)
        self.assertIn("Playtech", listings)

    def test_robots_only_returns_restricted_status(self):
        (self.raw / "example.com__robots.txt_abc123.html").write_text(
            "User-agent: *\nDisallow:", encoding="utf-8"
        )
        result = analyze(self.raw)
        self.assertEqual(result["status"], "restricted")
        self.assertEqual(result["reason"], "no_substantive_pages")
        self.assertEqual(result["totals"]["substantive_pages"], 0)


if __name__ == "__main__":
    unittest.main()
