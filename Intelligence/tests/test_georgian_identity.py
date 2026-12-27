"""Cross-script permit matching must have independent name and ID support."""
import unittest

from Intelligence.ai_summary import build_short_summary
from Intelligence.entity_resolution import build_entity_resolution


class GeorgianIdentityTests(unittest.TestCase):
    def setUp(self):
        self.profile = {
            "legal_name": 'Example LLC (Georgian: შპს "მაგალითი")',
            "registration_number": "123456789 (Georgian identification/VAT number)",
            "incorporation_jurisdiction": "Georgia",
        }
        self.row = {
            "holder_name": "შპს მაგალითი", "license_number": "19-10/222",
            "source_id": "georgia_revenue_service", "jurisdiction": "Georgia",
            "source_url": "https://www.rs.ge/GamblingBusiness",
            "verification_status": "official_register_match",
            "metadata": {"company_id": "123456789", "company_id_type": "legal_entity"},
        }

    def resolve(self, *rows):
        return build_entity_resolution("Example", "example.com", {
            "exa_research": {"directions": {"company_profile": {"content": self.profile}}},
            "regulatory": {"records": list(rows)},
        })

    def test_native_alias_matches_without_domain_inference(self):
        result = self.resolve(self.row, dict(self.row, license_number="19-11/222"))
        primary = result["primary_entity"]
        self.assertEqual(primary["aliases"], ["შპს მაგალითი"])
        self.assertFalse(primary["website_operator"])
        self.assertEqual(len(result["licenses"]), 2)
        for permit in result["licenses"]:
            self.assertEqual(permit["holder_entity_id"], primary["entity_id"])
            self.assertEqual(permit["holder_company_id"], "123456789")
            self.assertEqual(permit["verification_status"], "official_register_match")
        summary = build_short_summary({"entity_resolution": result})
        self.assertIn("Example LLC (შპს მაგალითი)", summary)
        self.assertNotIn("(website operator)", summary)

    def test_ineligible_records(self):
        for change in (
            {"metadata": {}},
            {"metadata": {"company_id": "123456789", "company_id_type": "person"}},
            {"holder_name": "შპს სხვა"},
            {"source_url": "https://www.rs.ge.example.com/"},
            {"jurisdiction": "Estonia"},
            {"source_authenticity": {"verified": False}},
            {"review_required": True},
            {"verification_status": "unverified"},
        ):
            with self.subTest(change=change):
                result = self.resolve({**self.row, **change})
                self.assertFalse(result["licenses"][0]["holder_entity_id"])
                self.assertFalse(result["primary_entity"]["aliases"])

    def test_conflicting_register_ids_block_both_rows(self):
        other = dict(self.row, metadata=dict(self.row["metadata"], company_id="987654321"))
        for rows in [(self.row, other), (other, self.row)]:
            result = self.resolve(*rows)
            self.assertIn("conflicting_georgian_company_identity", result["warnings"])
            self.assertFalse(any(row["holder_entity_id"] for row in result["licenses"]))

    def test_subsidiary_id_does_not_match_parent(self):
        self.profile["registration_number"] = "987654321; subsidiary Junior LLC registry code 123456789"
        result = self.resolve(self.row)
        self.assertFalse(result["licenses"][0]["holder_entity_id"])
        self.assertEqual(result["primary_entity"]["registration_numbers"], ["987654321"])

    def test_no_alias_or_wrong_country(self):
        self.profile["incorporation_jurisdiction"] = "Estonia"
        self.assertFalse(self.resolve(self.row)["licenses"][0]["holder_entity_id"])
        self.profile.update(incorporation_jurisdiction="Georgia", legal_name="Example LLC")
        self.assertFalse(self.resolve(self.row)["licenses"][0]["holder_entity_id"])
