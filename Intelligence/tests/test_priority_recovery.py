"""Regression cases for public-page recovery and legal evidence boundaries."""
import json
import tempfile
import unittest
from pathlib import Path

from Intelligence.ai_summary import build_short_summary
from Intelligence.analyzers import contextual_evidence, regulatory
from Intelligence.analyzers.tech_stack import TECH_FINGERPRINTS
from Intelligence.coverage import build_coverage
from Intelligence.scope_discovery import build_scope_plan


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.raw = Path(temp.name) / "example.com" / "raw"
        self.raw.mkdir(parents=True)

    def test_localized_links_from_public_config(self):
        (self.raw / "network_example.com.html").write_text('<a href="/sr/pocetna">Home</a>')
        entry = {
            "request": {"url": "https://example.com/iParameters.json"},
            "response": {"status": 200, "content": {"text": json.dumps([
                "https://blog.example.com/static/opsti_uslovi/index.php",
                "https://blog.example.com/static/nacinuplate/index.php",
                "https://unrelated.example/static/nacinuplate/index.php",
            ])}},
        }
        (self.raw / "network_example.com.har").write_text(json.dumps(entry))
        targets = build_scope_plan("example.com", self.raw, {})["pass_b"]["targets"]
        self.assertEqual({row["scope"] for row in targets}, {"terms", "payments"})
        self.assertTrue(all(row["url"].endswith("?locale=sr") and "blog.example.com" in row["url"]
                            for row in targets))

    def test_lobbies_instead_of_policy_pages(self):
        paths = ["sports", "live-rtp", "sportsbook-policy", "casino", "casino/category/slots"]
        (self.raw / "network_example.com.html").write_text(
            "".join(f'<a href="/{path}">link</a>' for path in paths))
        targets = build_scope_plan("example.com", self.raw, {})["pass_b"]["targets"]
        self.assertEqual({row["url"] for row in targets},
                         {"https://example.com/" + path for path in ["sports", "casino", "casino/category/slots"]})

    def test_shell_is_not_terms_and_disclosure_keeps_its_source(self):
        (self.raw / "terms.html").write_text('<body><div id="root"></div><script>load()</script></body>')
        (self.raw / "home.html").write_text(
            "<footer>Site is operated by Example Limitada, registration number: 3-102-923055</footer>")
        result = contextual_evidence.analyze(self.raw)
        self.assertEqual(result["terms_findings"]["pages_checked"], 0)
        self.assertEqual(result["operator_disclosures"][0]["page_file"], "home.html")
        self.assertIn("Example Limitada (3-102-923055)", build_short_summary({"contextual_evidence": result}))

    def test_labelled_ids_keep_leading_zeros_and_separate_tax_and_permit(self):
        result = contextual_evidence.extract_terms_findings(
            "MAX BET DOO BEOGRAD matičnim brojem 07854293, PIB 102233977. "
            "Call 123456789. Example B.V. registration no. HE421735. OGL/2024/687/0427",
            page_url="", page_file="terms.html")
        self.assertEqual(result["company_ids"], ["07854293", "HE421735"])
        self.assertEqual(result["tax_ids"], ["102233977"])
        self.assertEqual(result["permit_numbers"], ["OGL/2024/687/0427"])
        self.assertIn("MAX BET DOO BEOGRAD", result["latin_legal_entity_mentions"])

    def test_certificate_needs_domain_number_holder_and_registration(self):
        (self.raw / "latest.json").write_text(json.dumps({"files": {"index_json": "index.json"}}))
        row = dict(licence_number="OGL/2024/1052/0508", company_registration_number="165275",
                   licensee_name="Gravity Unleashed B.V.", status="assessment_in_progress")
        for field in [None, "licence_number", "company_registration_number", "licensee_name"]:
            record = {**row, field: "wrong"} if field else row
            (self.raw / "index.json").write_text(json.dumps({"licensees": [{"licences": [record]}]}))
            self.assertFalse(regulatory._certificate_matches("other-thrill.com", self.raw))
            matches = regulatory._certificate_matches("thrill.com", self.raw)
            self.assertEqual(len(matches), int(field is None))
            if matches:
                self.assertTrue(matches[0]["review_required"])
                self.assertEqual(matches[0]["status"], "assessment_in_progress")

    def test_block_and_catalogue_summary(self):
        summary = build_short_summary({
            "igaming_stack": {"captures": [{"restriction_signals": [
                {"type": "geo_blocked_header", "country": "GB"}]}]},
            "provider_resolution": {"providers": {
                "Studio": {"kind": "mixed", "roles": ["game_content"],
                           "relationship_stages": {"catalogue_observation": "observed"}},
                "React": {"kind": "technology_provider", "relationship_stages": {"technical_delivery": "observed"}},
            }},
        })
        self.assertIn("access block observed in GB", summary)
        self.assertIn("catalogue mentions: Studio", summary)
        self.assertNotIn("Key tools: React", summary)

    def test_vue_substring_is_not_framework_evidence(self):
        self.assertFalse(any(p.search("Bellevue") for p in TECH_FINGERPRINTS["vue"]))
        self.assertTrue(any(p.search("vue.global.js") for p in TECH_FINGERPRINTS["vue"]))

    def test_missing_category_is_reported_with_completed_scope(self):
        coverage = build_coverage("example.com", self.raw, {
            "page_discovery": {"priorities": [{"category": "live_casino", "status": "not_found", "scope": "casino"}]},
            "igaming_stack": {"captures": [{"capture_id": "slots", "scope": "casino", "status": "complete",
                                            "content_status": "complete", "html_file": "slots.html"}]},
        })
        self.assertEqual(coverage["missing_priority_pages"], ["live_casino"])
        self.assertNotIn("casino", coverage["missing_scopes"])
