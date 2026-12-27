import unittest

from Intelligence.ai_summary import build_short_summary, _project_entity_resolution
from Intelligence.benchmark import evaluate_case
from Intelligence.claim_validation import validate_claims
from Intelligence.entity_resolution import build_entity_resolution
from Intelligence.readiness import assess_readiness


def permit(market, holder, number, **extra):
    return dict({"jurisdiction": market, "holder_name": holder, "license_number": number,
                 "domains": ["www.example.com"], "source_url": "https://register.example/1",
                 "status": "Active", "verification_status": "official_register_match"}, **extra)


UK = permit("United Kingdom (Great Britain)", "North Limited", "GB-1")
MT = permit("Malta", "South Limited", "MT-1")


def resolve(*rows):
    profile = {"legal_name": "Example Limited (principal operating entity)",
               "registration_number": "Example Limited: C1234; North Limited: C5678"}
    return build_entity_resolution("Example", "example.com", {
        "exa_research": {"directions": {"company_profile": {"content": profile}}},
        "regulatory": {"records": list(rows)},
    }, observed_at="2026-12-26")


class MarketOperatorTests(unittest.TestCase):
    def test_scoped_relationships(self):
        result = resolve(UK, MT, UK)
        self.assertEqual(result["market_operators"], resolve(MT, UK)["market_operators"])
        self.assertFalse(result["primary_entity"]["website_operator"])
        self.assertEqual(result["primary_entity"]["registration_numbers"], ["C1234"])
        self.assertEqual(result["researched_entity"]["name"], "Example Limited")
        self.assertEqual(_project_entity_resolution(result)["market_operators"], result["market_operators"])
        relationships = [r for r in result["relationships"] if r["type"] == "operates_domain"]
        self.assertEqual({r["market_scope"] for r in relationships}, {"United Kingdom", "Malta"})
        self.assertEqual(len(relationships), 2)
        text = build_short_summary({"entity_resolution": result})
        self.assertIn("Registered domain holder (United Kingdom): North Limited", text)
        self.assertIn("Registered domain holder (Malta): South Limited", text)
        self.assertIn("North Limited [C5678]", text)

    def test_conflict_stays_local(self):
        result = resolve(UK, MT, permit("UK", "Other Limited", "GB-2"))
        self.assertIn("conflicting_domain_license_holders", result["warnings"])
        self.assertEqual([m["status"] for m in result["market_operators"]], ["matched", "conflict"])
        self.assertFalse(assess_readiness({"entity_resolution": result})["ready"])
        self.assertEqual([r["market_scope"] for r in result["relationships"]
                          if r["type"] == "operates_domain"], ["Malta"])

    def test_reject_ineligible_domain_rows(self):
        for change in ({"expiry_date": "2026-12-25"}, {"issue_date": "2026-12-27"},
                       {"source_authenticity": {"verified": False}}, {"review_required": True},
                       {"domains": ["other.example.com"]}, {"status": "Revoked"}):
            with self.subTest(change=change):
                self.assertFalse(resolve({**UK, **change})["market_operators"])

    def test_missing_market_requires_review(self):
        result = resolve(dict(UK, jurisdiction=""))
        self.assertFalse(result["primary_entity"]["website_operator"])
        self.assertEqual(result["market_operators"][0]["status"], "requires_review")
        self.assertIn("market_operator_needs_review", result["warnings"])

    def test_market_claims_and_benchmark(self):
        report = {"entity_resolution": resolve(UK, MT)}
        for text in ("UK website operator is North Limited.", "In Malta the site is operated by South Limited."):
            self.assertEqual(validate_claims(text, report)["status"], "passed")
        for text in ("UK website operator is South Limited.", "The site is operated by North Limited."):
            self.assertEqual(validate_claims(text, report)["status"], "requires_review")
        case = {"expected_market_operators": {"United Kingdom": "North Limited", "Malta": "North Limited"}}
        checks = evaluate_case(case, report)["market_operator_checks"]
        self.assertEqual([check["matched"] for check in checks], [True, False])
