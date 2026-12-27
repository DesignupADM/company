import unittest

from Intelligence.ai_summary import build_short_summary
from Intelligence.entity_resolution import build_entity_resolution


def permit(holder="Example Interactive Limited", number="012345-R-123456-002", **kwargs):
    return {
        "source_id": "ukgc", "source_url": "https://register.example/12345",
        "domains": ["www.example.com"], "holder_name": holder,
        "license_number": number, "status": "Active",
        "verification_status": "official_register_match",
        "metadata": {"account_number": "12345"}, **kwargs,
    }


def resolve(rows, claims=None):
    return build_entity_resolution("Example", "example.com", {
        "regulatory": {"records": rows},
        "exa_research": {"directions": {
            "company_profile": {"content": {"legal_name": "Example Holdings Limited"}},
            "licenses": {"content": {"licenses": claims or []}},
        }},
    })


class OperatorMatchingTests(unittest.TestCase):
    def test_conflict_is_independent_of_register_order(self):
        rows = [permit(), permit("Second Interactive Limited")]
        for records in (rows, rows[::-1]):
            result = resolve(records)
            self.assertIn("conflicting_domain_license_holders", result["warnings"])
            self.assertFalse(result["primary_entity"]["website_operator"])
            self.assertTrue(result["primary_entity"]["review_required"])
            ids = {row["holder_entity_id"] for row in result["licenses"]}
            self.assertEqual(len(ids), 2)
            self.assertNotIn(result["primary_entity"]["entity_id"], ids)
            text = build_short_summary({"entity_resolution": result})
            self.assertIn("website operator unresolved", text)
            self.assertNotIn("(website operator)", text)

    def test_missing_holder_does_not_inherit_primary(self):
        result = resolve([permit("")])
        self.assertFalse(result["primary_entity"]["website_operator"])
        self.assertEqual(result["licenses"][0]["holder_entity_id"], "")
        self.assertEqual(result["licenses"][0]["holder_name"], "")

    def test_historical_and_unverified_records_do_not_choose_operator(self):
        result = resolve([permit("Former Limited", status="Revoked"),
                          permit("Unverified Limited", verification_status="unverified"),
                          permit()])
        primary = result["primary_entity"]
        self.assertEqual(primary["name"], "Example Interactive Limited")
        self.assertEqual(primary["source_url"], "https://register.example/12345")
        self.assertNotIn("company_profile.legal_name", primary["source_fields"])
        self.assertIn("inactive_official_permit", result["warnings"])

    def test_same_account_different_permits_and_versions(self):
        claim = {"license_number": "012345-N-654321-001 and 012345-R-123456-001 (account 12345)",
                 "details": "Held by Example Interactive Limited"}
        result = resolve([permit(number="012345-N-654321-001"), permit()], [claim])
        checks = {row["license_number"]: row["verification_status"] for row in result["licenses"]}
        self.assertEqual(checks, {
            "012345-N-654321-001": "official_register_match",
            "012345-R-123456-001": "unverified",
            "012345-R-123456-002": "official_register_match",
        })

    def test_conflicting_status_keeps_both_records(self):
        result = resolve([permit(), permit(status="Suspended")])
        self.assertIn("conflicting_official_permit_status", result["warnings"])
        self.assertEqual(len(result["licenses"]), 2)
        text = build_short_summary({"entity_resolution": result})
        self.assertIn("status: Active", text)
        self.assertIn("status: Suspended", text)

    def test_distinct_non_latin_holders(self):
        result = resolve([permit("შპს ერთი"), permit("შპს ორი")])
        ids = {row["holder_entity_id"] for row in result["licenses"]}
        self.assertEqual(len(ids), 2)
        self.assertNotIn("", ids)
