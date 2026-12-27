"""Offline tests for normalized relational table extraction."""
import unittest

from Intelligence.normalized_store import build_normalized_payload


def _sample_report():
    return {
        "domain": "example.com",
        "metadata": {"generated_at": "2026-12-27T10:00:00+00:00"},
        "tech_stack": {
            "detected_technologies": ["react", "cloudflare"],
            "signals": {
                "react": [{"source": "html_script", "matches": ["app.js"]}],
                "cloudflare": [{"source": "response_header", "matches": ["cf-ray"]}],
            },
        },
        "provider_resolution": {
            "review_required": True,
            "providers": {
                "React": {
                    "provider_id": "provider_react",
                    "name": "React",
                    "kind": "technology_provider",
                    "confidence": "high",
                    "evidence_count": 1,
                    "roles": ["frontend_framework"],
                    "components": ["technology_detection"],
                    "sources": ["tech_stack"],
                    "review_required": False,
                    "relationship_stages": {"technical_delivery": "observed"},
                },
                "BETBY": {
                    "provider_id": "provider_betby",
                    "name": "BETBY",
                    "canonical_name": "BETBY",
                    "kind": "game_supplier",
                    "in_registry": True,
                    "confidence": "medium",
                    "evidence_count": 3,
                    "deployment_status": "catalogue_observed",
                    "roles": ["sportsbook"],
                    "components": ["sportsbook"],
                    "sources": ["igaming_stack"],
                    "evidence_states": ["technical_observation"],
                    "markets": ["global"],
                    "scopes": ["home"],
                    "relationship_stages": {
                        "technical_delivery": "observed",
                        "commercial_contract": "unverified",
                    },
                },
            },
        },
        "entity_resolution": {
            "company_name": "Example",
            "review_required": True,
            "primary_entity": {
                "entity_id": "example.com:example-ltd",
                "name": "Example Ltd",
                "role": "primary_operator",
                "is_primary": True,
                "jurisdictions": ["Malta"],
                "registration_numbers": ["C123"],
                "source_confidence": "high",
                "entity_match_confidence": "high",
            },
            "entities": [{
                "entity_id": "example.com:example-ltd",
                "name": "Example Ltd",
                "role": "primary_operator",
                "is_primary": True,
                "jurisdictions": ["Malta"],
            }],
            "brands": ["Example (example.com)"],
            "domains": ["example.com"],
            "licenses": [{
                "holder_name": "Example Ltd",
                "authority": "Malta Gaming Authority",
                "jurisdiction": "Malta",
                "license_number": "MGA/1",
                "license_type": "B2C",
                "status": "Active",
                "activities": ["Casino"],
                "source_url": "https://mga.example/license",
                "verification_status": "unverified",
                "review_required": True,
            }],
            "regulatory_matches": [{
                "source_id": "mga",
                "source_name": "Malta Gaming Authority",
                "holder_name": "Example Ltd",
                "authority": "Malta Gaming Authority",
                "jurisdiction": "Malta",
                "license_number": "MGA/1",
                "license_type": "B2C",
                "status": "Active",
                "verification_status": "official_register_match",
                "source_type": "official_regulatory_register",
                "review_required": False,
            }],
            "regulatory_records": [],
            "people": [{
                "person_id": "example.com:person:jane",
                "name": "Jane Doe",
                "role": "CEO",
                "is_current": True,
                "decision_maker_candidate": True,
                "review_required": True,
            }],
            "funding": {
                "funding_rounds": [{
                    "date": "2025-01-01",
                    "round": "Seed",
                    "amount": "$1M",
                    "investors": ["Fund A"],
                }]
            },
            "relationships": [{
                "source_entity_id": "example.com:example-ltd",
                "target": "Example Brand",
                "type": "operates_brand",
                "market_scope": "global",
            }],
            "enforcement_actions": [{
                "date": "2026-01-01",
                "authority": "Regulator",
                "holder_name": "Example Ltd",
                "action_type": "settlement",
                "amount": "$10k",
                "summary": "Example action",
            }],
        },
        "regulatory": {
            "records": [{
                "source_id": "mga",
                "source_name": "Malta Gaming Authority",
                "jurisdiction": "Malta",
                "holder_name": "Example Ltd",
                "license_number": "MGA/1",
                "license_type": "B2C",
                "status": "Active",
                "verification_status": "official_register_match",
            }],
        },
        "regulatory_plan": {
            "inquiries": [{
                "source_id": "mga",
                "source_name": "Malta Gaming Authority",
                "jurisdiction": "Malta",
                "status": "selected",
                "source_authenticity": {"status": "official_domain_verified", "verified": True},
            }]
        },
        "seo_content": {
            "page_title": "Example Casino",
            "meta": {"description": "Example description"},
            "og_tags": {"og:title": "Example OG"},
            "headings": {"h1": ["Welcome"], "h2": ["Games"]},
            "json_ld": [{"@type": "Organization"}],
        },
        "dns_infra": {
            "infra": {
                "has_a": True,
                "has_tls": True,
                "dns_providers": ["Cloudflare"],
                "mail_providers": ["Google Workspace"],
                "tls": {
                    "protocol": "TLSv1.3",
                    "cipher": "TLS_AES_256_GCM_SHA384",
                    "issuer": {"organizationName": "Example CA", "commonName": "R1"},
                    "not_before": "2026-01-01T00:00:00+00:00",
                    "not_after": "2027-01-01T00:00:00+00:00",
                    "days_until_expiry": 30,
                },
            }
        },
        "contextual_evidence": {
            "game_cards": [{
                "title": "Example Game",
                "provider": "BETBY",
                "game_id": "g1",
                "scope": "casino",
                "confidence": "high",
                "review_required": False,
                "evidence_state": "catalogue_observation",
            }],
            "provider_listings": [{
                "provider": "BETBY",
                "label": "BETBY",
                "scope": "casino",
                "listing_type": "provider_logo_grid",
            }],
        },
        "igaming_stack": {
            "findings": [{
                "provider": "BETBY",
                "component": "sportsbook",
                "category": "sportsbook",
                "state": "reference_only",
                "scope": "home",
                "signals": [{"rule": "betby_widget"}],
                "capture_id": "cap1",
            }]
        },
        "exa_research": {
            "status": "completed",
            "directions": {
                "company_profile": {
                    "label": "Company profile",
                    "status": "completed",
                    "result_count": 2,
                    "source_count": 1,
                    "cost_dollars": 0.01,
                    "claims": [{
                        "field": "summary",
                        "value": "Example is a licensed operator.",
                        "confidence": "high",
                        "evidence_state": "cited_external_claim",
                        "citations": [{"url": "https://example.com"}],
                    }],
                }
            },
        },
        "coverage": {
            "status": "complete",
            "substantive_page_coverage": 1.0,
            "substantive_pages_completed": 3,
            "substantive_pages_total": 3,
        },
        "readiness": {"status": "complete", "ready": True, "reasons": []},
        "ai_analysis": {"status": "completed"},
    }


class NormalizedStoreTests(unittest.TestCase):
    def test_build_payload_maps_report_to_relational_rows(self):
        payload = build_normalized_payload(
            _sample_report(),
            "company-1",
            "report-1",
        )
        tables = payload["tables"]
        self.assertEqual(tables["company_technologies"][0]["name"], "react")
        self.assertEqual(tables["company_technologies"][0]["category"], "frontend_framework")
        self.assertEqual(sorted(row["name"] for row in tables["providers"]), ["BETBY", "React"])
        self.assertEqual(tables["company_providers"][0]["provider_slug"], "provider-react")
        self.assertEqual(tables["company_entities"][0]["entity_id"], "example.com:example-ltd")
        self.assertEqual(tables["company_brands"][0]["brand_name"], "Example")
        self.assertEqual(tables["company_brands"][0]["domain_hint"], "example.com")
        self.assertEqual(len(tables["company_licenses"]), 1)
        self.assertTrue(tables["company_licenses"][0]["official_match"])
        self.assertEqual(len(tables["company_regulatory_records"]), 1)
        self.assertEqual(tables["company_people"][0]["name"], "Jane Doe")
        self.assertEqual(tables["company_funding_rounds"][0]["round_name"], "Seed")
        self.assertEqual(tables["company_relationships"][0]["relation_type"], "operates_brand")
        self.assertEqual(tables["company_enforcement_actions"][0]["action_type"], "settlement")
        self.assertEqual(tables["company_research_directions"][0]["direction"], "company_profile")
        self.assertEqual(len(tables["company_research_claims"]), 1)
        self.assertEqual(tables["company_web_infrastructure"][0]["page_title"], "Example Casino")
        self.assertEqual(tables["company_games"][0]["provider"], "BETBY")
        self.assertEqual(tables["company_provider_listings"][0]["provider"], "BETBY")
        self.assertEqual(tables["company_igaming_findings"][0]["rule"], "betby_widget")
        overview = payload["company_overview"]
        self.assertEqual(overview["company_name"], "Example")
        self.assertEqual(overview["primary_entity"], "Example Ltd")
        self.assertEqual(overview["detected_technology_count"], 2)
        self.assertEqual(overview["provider_count"], 2)
        self.assertEqual(overview["official_license_count"], 1)
        self.assertEqual(overview["jurisdictions"], ["Malta"])
        self.assertTrue(overview["readiness_ready"])


if __name__ == "__main__":
    unittest.main()
