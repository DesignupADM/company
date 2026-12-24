"""Tests for the Exa external company-research stage."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from Intelligence.ai_summary import MAX_CONTEXT_CHARS, SYSTEM_PROMPT, build_ai_context
from Intelligence.analyzers.exa_research import (
    MAX_CLAIMS_PER_DIRECTION,
    MAX_LIST_ITEMS,
    MAX_STRING_CHARS,
    analyze as exa_research_analyze,
)
from Intelligence.report_builder import build_final_report
from Intelligence.run_pipeline import run_pipeline
from Intelligence.runners.exa_runner import (
    MAX_RAW_HIGHLIGHT_CHARS,
    RESEARCH_DIRECTIONS,
    collect_exa_research,
)

RAW_HIGHLIGHT_SECRET = "RAW_HIGHLIGHT_SECRET_MARKER"

_PROVIDER_CONTENT = {
    "management": {
        "summary": "Management summary",
        "people": [{"name": "Jane Doe", "role": "CEO", "details": "Founder"}],
    },
    "funding": {
        "summary": "Funding summary",
        "funding_rounds": [{
            "round": "Seed",
            "amount": "$1M",
            "date": "2025-03",
            "investors": ["Angel One"],
            "details": "Led by Angel One",
        }],
        "known_investors": ["Angel One"],
    },
    "licenses": {
        "summary": "Licensing summary",
        "licenses": [{
            "authority": "Example Authority",
            "jurisdiction": "MT",
            "license_type": "Gaming",
            "license_number": "LIC-123",
            "status": "Active",
            "details": "Issued 2024",
        }],
    },
    "company_profile": {
        "summary": "Profile summary",
        "legal_name": "Example Ltd",
        "registration_number": "C123",
        "incorporation_jurisdiction": "Malta",
        "headquarters": "Malta",
        "founded": "2015",
        "ownership": "Example Group",
        "brands": ["Brand A"],
        "markets": ["EU"],
        "recent_developments": ["Partnered with X"],
    },
}

_PROVIDER_GROUNDING = {
    "management": [
        {
            "field": "summary",
            "confidence": "high",
            "citations": [{"title": "Team", "url": "https://example.com/team"}],
        },
        {
            "field": "people[0].name",
            "confidence": "high",
            "citations": [{"title": "Team", "url": "https://example.com/team"}],
        },
    ],
    "funding": [{
        "field": "summary",
        "confidence": "high",
        "citations": [{"title": "Funding", "url": "https://news.example.org/funding"}],
    }],
    "licenses": [{
        "field": "summary",
        "confidence": "high",
        "citations": [{"title": "Regulator", "url": "https://regulator.example.org/license"}],
    }],
    "company_profile": [{
        "field": "summary",
        "confidence": "medium",
        "citations": [{"title": "About", "url": "https://example.com/about"}],
    }],
}


def _direction_from_query(query: str) -> str:
    text = (query or "").lower()
    if "founders" in text:
        return "management"
    if "funding rounds" in text:
        return "funding"
    if "operating licenses" in text:
        return "licenses"
    if "corporate identity" in text:
        return "company_profile"
    return "management"


def _provider_payload(direction: str) -> dict:
    return {
        "requestId": f"req-{direction}",
        "results": [
            {
                "title": f"{direction} result",
                "url": f"https://source.example/{direction}",
                "publishedDate": "2026-02-01T00:00:00.000Z",
                "highlights": ["h" * 3000, "second", "third", "fourth"],
            },
            {
                "title": "Second source",
                "url": f"https://source.example/{direction}/2",
                "publishedDate": "2026-03-01T00:00:00.000Z",
                "highlights": [],
            },
        ],
        "output": {
            "content": _PROVIDER_CONTENT[direction],
            "grounding": _PROVIDER_GROUNDING[direction],
        },
        "costDollars": {"total": 0.012},
        "searchTime": 1500,
        "warnings": [{
            "code": "IGNORED_FIELD",
            "path": "/startCrawlDate",
            "message": "ignored",
        }],
        "notices": [{
            "code": "RESTRICTIONS_RELAXED",
            "path": "/query",
            "message": "relaxed",
        }],
    }


def _ok_response(payload: dict) -> Mock:
    response = Mock(status_code=200)
    response.json.return_value = _provider_payload(_direction_from_query(payload["query"]))
    return response


def _count_schema_properties(schema: object) -> int:
    if not isinstance(schema, dict):
        return 0
    count = 0
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for subschema in properties.values():
            count += 1
            count += _count_schema_properties(subschema)
    items = schema.get("items")
    if isinstance(items, dict):
        count += _count_schema_properties(items)
    return count


def _assert_arrays_have_items(test: unittest.TestCase, schema: object) -> None:
    if isinstance(schema, dict):
        if schema.get("type") == "array":
            test.assertIn("items", schema)
        for value in schema.values():
            _assert_arrays_have_items(test, value)
    elif isinstance(schema, list):
        for value in schema:
            _assert_arrays_have_items(test, value)


def _sample_raw_artifact() -> dict:
    return {
        "schema": "exa_research_raw/1",
        "provider": "exa",
        "domain": "example.com",
        "company_name": "Example Co",
        "search_type": "deep",
        "collected_at": "2026-12-24T00:00:00+00:00",
        "status": "completed",
        "reason": None,
        "errors": [],
        "total_cost_dollars": 0.048,
        "queries": [
            {
                "direction": "management",
                "label": "Management and leadership",
                "query": "Find the founders of Example Co",
                "status": "completed",
                "reason": None,
                "request_id": "req-1",
                "results": [
                    {
                        "title": "Official team",
                        "url": "https://example.com/team",
                        "published_date": "2026-01-01",
                        "highlights": [RAW_HIGHLIGHT_SECRET],
                    },
                    {
                        "title": "Press",
                        "url": "https://news.example.org/jane",
                        "published_date": "2026-01-02",
                        "highlights": [RAW_HIGHLIGHT_SECRET],
                    },
                ],
                "output": {
                    "content": {
                        "summary": "Leadership summary",
                        "people": [{
                            "name": "Jane Doe",
                            "role": "CEO",
                            "details": "Appointed 2020",
                        }],
                    },
                    "grounding": [
                        {
                            "field": "summary",
                            "confidence": "high",
                            "citations": [
                                {"title": "Official team", "url": "https://example.com/team"},
                                {"title": "Bad", "url": "javascript:alert(1)"},
                            ],
                        },
                        {
                            "field": "people[0].name",
                            "confidence": "high",
                            "citations": [{"title": "Official team", "url": "https://example.com/team"}],
                        },
                        {
                            "field": "people[0].role",
                            "confidence": "medium",
                            "citations": [{"title": "Press", "url": "https://news.example.org/jane"}],
                        },
                        {
                            "field": "people[0].details",
                            "confidence": "low",
                            "citations": [],
                        },
                        {
                            "field": "people[99].name",
                            "confidence": "high",
                            "citations": [],
                        },
                        {
                            "field": "summary",
                            "confidence": "high",
                            "citations": [],
                        },
                        "not-a-grounding-entry",
                    ],
                },
                "warning_codes": ["IGNORED_FIELD"],
                "notice_codes": ["RESTRICTIONS_RELAXED"],
                "cost_dollars": 0.012,
                "search_time_ms": 1234,
            },
            {
                "direction": "funding",
                "label": "Funding and financial backers",
                "query": "Find funding rounds for Example Co",
                "status": "completed",
                "reason": None,
                "request_id": "req-2",
                "results": [{
                    "title": "Funding",
                    "url": "https://news.example.org/funding",
                    "published_date": "2026-01-03",
                    "highlights": [RAW_HIGHLIGHT_SECRET],
                }],
                "output": {
                    "content": _PROVIDER_CONTENT["funding"],
                    "grounding": [
                        {
                            "field": "summary",
                            "confidence": "high",
                            "citations": [{"title": "Funding", "url": "https://news.example.org/funding"}],
                        },
                        {
                            "field": "funding_rounds[0].amount",
                            "confidence": "medium",
                            "citations": [{"title": "Funding", "url": "https://news.example.org/funding"}],
                        },
                        {
                            "field": "funding_rounds[0].round",
                            "confidence": "high",
                            "citations": [],
                        },
                    ],
                },
                "warning_codes": [],
                "notice_codes": [],
                "cost_dollars": 0.012,
                "search_time_ms": 1100,
            },
            {
                "direction": "licenses",
                "label": "Licenses and regulatory registrations",
                "query": "Find operating licenses for Example Co",
                "status": "completed",
                "reason": None,
                "request_id": "req-3",
                "results": [{
                    "title": "Regulator",
                    "url": "https://regulator.example.org/license",
                    "published_date": "2026-01-04",
                    "highlights": [RAW_HIGHLIGHT_SECRET],
                }],
                "output": {
                    "content": _PROVIDER_CONTENT["licenses"],
                    "grounding": [
                        {
                            "field": "summary",
                            "confidence": "high",
                            "citations": [{"title": "Regulator", "url": "https://regulator.example.org/license"}],
                        },
                        {
                            "field": "licenses[0].license_number",
                            "confidence": "high",
                            "citations": [{"title": "Regulator", "url": "https://regulator.example.org/license"}],
                        },
                        {
                            "field": "licenses[0].authority",
                            "confidence": "medium",
                            "citations": [{"title": "Regulator", "url": "https://regulator.example.org/license"}],
                        },
                    ],
                },
                "warning_codes": [],
                "notice_codes": [],
                "cost_dollars": 0.012,
                "search_time_ms": 900,
            },
            {
                "direction": "company_profile",
                "label": "Company profile and other details",
                "query": "Find corporate identity for Example Co",
                "status": "completed",
                "reason": None,
                "request_id": "req-4",
                "results": [
                    {
                        "title": "About",
                        "url": "https://example.com/about",
                        "published_date": "2026-01-05",
                        "highlights": [RAW_HIGHLIGHT_SECRET],
                    },
                    {
                        "title": "Registry",
                        "url": "https://registry.example.org/co",
                        "published_date": "2026-01-06",
                        "highlights": [RAW_HIGHLIGHT_SECRET],
                    },
                ],
                "output": {
                    "content": _PROVIDER_CONTENT["company_profile"],
                    "grounding": [
                        {
                            "field": "summary",
                            "confidence": "high",
                            "citations": [{"title": "About", "url": "https://example.com/about"}],
                        },
                        {
                            "field": "legal_name",
                            "confidence": "high",
                            "citations": [{"title": "About", "url": "https://example.com/about"}],
                        },
                        {
                            "field": "registration_number",
                            "confidence": "low",
                            "citations": [{"title": "Registry", "url": "https://registry.example.org/co"}],
                        },
                        {
                            "field": "brands[0]",
                            "confidence": "medium",
                            "citations": [{"title": "About", "url": "https://example.com/about"}],
                        },
                    ],
                },
                "warning_codes": [],
                "notice_codes": [],
                "cost_dollars": 0.012,
                "search_time_ms": 800,
            },
        ],
    }


class ExaRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.raw.mkdir(parents=True)

    def test_missing_key_skips_without_network_and_writes_artifact(self):
        with patch("requests.post") as mock_post:
            result = collect_exa_research(
                "example.com",
                self.raw,
                company_name="Example Co",
                api_key="",
            )
        mock_post.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "missing_api_key")
        path = self.raw / "exa_example.com.json"
        self.assertTrue(path.is_file())
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "skipped")
        self.assertEqual(saved["reason"], "missing_api_key")
        self.assertEqual(saved["queries"], [])
        self.assertNotIn("EXA_API_KEY", path.read_text(encoding="utf-8"))

    @patch("requests.post")
    def test_collect_runs_four_directions_and_sanitizes_raw(self, mock_post):
        mock_post.side_effect = lambda url, headers=None, json=None, timeout=None: _ok_response(json)
        result = collect_exa_research(
            "example.com",
            self.raw,
            company_name="Example Co",
            api_key="test-exa-key",
            base_url="https://api.exa.ai",
            search_type="deep",
            num_results=5,
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["directions_completed"], 4)
        self.assertEqual(mock_post.call_count, 4)

        expected_props = {
            "management": 5,
            "funding": 8,
            "licenses": 8,
            "company_profile": 10,
        }
        for call in mock_post.call_args_list:
            args, kwargs = call
            payload = kwargs["json"]
            self.assertEqual(args[0], "https://api.exa.ai/search")
            self.assertEqual(kwargs["headers"]["x-api-key"], "test-exa-key")
            self.assertEqual(payload["type"], "deep")
            self.assertEqual(payload["numResults"], 5)
            self.assertEqual(payload["contents"]["highlights"]["maxCharacters"], MAX_RAW_HIGHLIGHT_CHARS)
            self.assertIn("Example Co (example.com)", payload["query"])
            self.assertTrue(payload["systemPrompt"])
            direction = _direction_from_query(payload["query"])
            self.assertEqual(
                _count_schema_properties(payload["outputSchema"]),
                expected_props[direction],
            )
            self.assertLessEqual(_count_schema_properties(payload["outputSchema"]), 10)
            _assert_arrays_have_items(self, payload["outputSchema"])

        path = self.raw / "exa_example.com.json"
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("test-exa-key", text)
        saved = json.loads(text)
        self.assertEqual(saved["schema"], "exa_research_raw/1")
        self.assertEqual(saved["status"], "completed")
        self.assertTrue(saved["collected_at"])
        self.assertEqual(saved["search_type"], "deep")
        self.assertEqual(saved["total_cost_dollars"], 0.048)
        self.assertEqual([q["direction"] for q in saved["queries"]], [
            direction["direction"] for direction in RESEARCH_DIRECTIONS
        ])
        management = saved["queries"][0]
        self.assertEqual(management["warning_codes"], ["IGNORED_FIELD"])
        self.assertEqual(management["notice_codes"], ["RESTRICTIONS_RELAXED"])
        self.assertEqual(management["cost_dollars"], 0.012)
        self.assertEqual(management["search_time_ms"], 1500)
        self.assertEqual(management["request_id"], "req-management")
        self.assertEqual(management["output"]["content"]["summary"], "Management summary")
        self.assertEqual(
            management["output"]["grounding"][0]["citations"][0]["url"],
            "https://example.com/team",
        )
        highlights = management["results"][0]["highlights"]
        self.assertEqual(len(highlights), 3)
        self.assertEqual(len(highlights[0]), MAX_RAW_HIGHLIGHT_CHARS)
        self.assertNotIn("RAW_HIGHLIGHT_SECRET", text)

    @patch("requests.post")
    def test_partial_failure_isolates_direction_and_reports_reason(self, mock_post):
        def side_effect(url, headers=None, json=None, timeout=None):
            if "funding rounds" in json["query"].lower():
                return Mock(status_code=401)
            return _ok_response(json)

        mock_post.side_effect = side_effect
        with patch("time.sleep"):
            result = collect_exa_research(
                "example.com",
                self.raw,
                company_name="Example Co",
                api_key="secret-key",
            )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["reason"], "provider_auth_error")
        self.assertEqual(result["directions_completed"], 3)
        self.assertEqual(result["directions_failed"], 1)
        self.assertEqual(result["total_cost_dollars"], 0.036)
        saved = json.loads((self.raw / "exa_example.com.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "partial")
        self.assertEqual(saved["errors"], ["provider_auth_error"])
        statuses = {q["direction"]: q["status"] for q in saved["queries"]}
        self.assertEqual(statuses["funding"], "error")
        self.assertEqual(statuses["management"], "completed")
        self.assertEqual(statuses["licenses"], "completed")
        self.assertEqual(statuses["company_profile"], "completed")
        funding = next(q for q in saved["queries"] if q["direction"] == "funding")
        self.assertEqual(funding["reason"], "provider_auth_error")
        self.assertEqual(funding["output"]["content"], {})
        self.assertNotIn("secret-key", json.dumps(saved))

    @patch("requests.post")
    def test_rate_limited_retries_once_then_fails_with_fixed_reason(self, mock_post):
        mock_post.return_value = Mock(status_code=429)
        with patch("time.sleep"):
            result = collect_exa_research(
                "example.com",
                self.raw,
                company_name="Example Co",
                api_key="test-key",
            )
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["reason"], "provider_rate_limited")
        self.assertEqual(mock_post.call_count, 8)
        saved = json.loads((self.raw / "exa_example.com.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["errors"], ["provider_rate_limited"])
        self.assertEqual({q["status"] for q in saved["queries"]}, {"error"})

    @patch("requests.post")
    def test_env_configuration_is_used(self, mock_post):
        mock_post.side_effect = lambda url, headers=None, json=None, timeout=None: _ok_response(json)
        with patch.dict(
            os.environ,
            {
                "EXA_API_KEY": "env-key",
                "EXA_API_BASE": "https://api.eu.exa.ai",
                "EXA_SEARCH_TYPE": "auto",
                "EXA_NUM_RESULTS": "3",
                "EXA_TIMEOUT_SECONDS": "30",
            },
            clear=False,
        ):
            result = collect_exa_research(
                "example.com",
                self.raw,
                company_name="Example Co",
            )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(mock_post.call_count, 4)
        args, kwargs = mock_post.call_args_list[0]
        self.assertEqual(args[0], "https://api.eu.exa.ai/search")
        self.assertEqual(kwargs["headers"]["x-api-key"], "env-key")
        self.assertEqual(kwargs["timeout"], 30)
        self.assertEqual(kwargs["json"]["type"], "auto")
        self.assertEqual(kwargs["json"]["numResults"], 3)


class ExaAnalyzerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.raw.mkdir(parents=True)

    def _write(self, data: dict) -> None:
        (self.raw / "exa_example.com.json").write_text(
            json.dumps(data), encoding="utf-8"
        )

    def test_normalizes_directions_claims_grounding_and_excludes_highlights(self):
        self._write(_sample_raw_artifact())
        result = exa_research_analyze(self.raw)
        serialized = json.dumps(result)

        self.assertEqual(result["schema"], "exa_research/1")
        self.assertEqual(result["provider"], "exa")
        self.assertEqual(result["domain"], "example.com")
        self.assertEqual(result["company_name"], "Example Co")
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(result["reason"])
        self.assertTrue(result["review_required"])
        self.assertEqual(result["source_file"], "exa_example.com.json")
        self.assertEqual(result["search_type"], "deep")
        self.assertEqual(result["collected_at"], "2026-12-24T00:00:00+00:00")
        self.assertNotIn(RAW_HIGHLIGHT_SECRET, serialized)
        self.assertNotIn('"highlights"', serialized)
        self.assertEqual(sorted(result["directions"]), [
            "company_profile", "funding", "licenses", "management",
        ])

        management = result["directions"]["management"]
        self.assertEqual(management["status"], "completed")
        self.assertEqual(management["result_count"], 2)
        self.assertEqual(management["source_count"], 2)
        self.assertEqual(management["source_count"], len(management["sources"]))
        self.assertEqual(set(management["sources"][0]), {
            "title", "url", "published_date",
        })
        self.assertEqual(management["warning_codes"], ["IGNORED_FIELD"])
        self.assertEqual(management["notice_codes"], ["RESTRICTIONS_RELAXED"])
        self.assertEqual(management["cost_dollars"], 0.012)
        self.assertEqual(management["search_time_ms"], 1234)
        self.assertIn("uncited_external_claims", management["warnings"])

        claims = management["claims"]
        self.assertEqual(len(claims), 5)
        by_field = {claim["field"]: claim for claim in claims}
        self.assertEqual(by_field["summary"]["value"], "Leadership summary")
        self.assertEqual(by_field["summary"]["confidence"], "high")
        self.assertEqual(by_field["summary"]["evidence_state"], "cited_external_claim")
        self.assertTrue(by_field["summary"]["review_required"])
        self.assertEqual(by_field["summary"]["citations"], [{
            "title": "Official team",
            "url": "https://example.com/team",
        }])
        self.assertEqual(by_field["people[0].role"]["value"], "CEO")
        self.assertEqual(by_field["people[0].role"]["confidence"], "medium")
        self.assertEqual(by_field["people[0].details"]["evidence_state"], "uncited_external_claim")
        self.assertEqual(by_field["people[0].details"]["citations"], [])
        self.assertIsNone(by_field["people[99].name"]["value"])
        self.assertEqual(by_field["people[99].name"]["evidence_state"], "uncited_external_claim")

        funding = result["directions"]["funding"]
        funding_claims = {claim["field"]: claim for claim in funding["claims"]}
        self.assertEqual(funding_claims["funding_rounds[0].amount"]["value"], "$1M")
        self.assertEqual(funding_claims["funding_rounds[0].round"]["evidence_state"], "uncited_external_claim")

        profile = result["directions"]["company_profile"]
        self.assertEqual(profile["content"]["legal_name"], "Example Ltd")
        self.assertEqual(profile["content"]["brands"], ["Brand A"])
        profile_claims = {claim["field"]: claim for claim in profile["claims"]}
        self.assertEqual(profile_claims["brands[0]"]["value"], "Brand A")

        summary = result["summary"]
        self.assertEqual(summary["directions_requested"], 4)
        self.assertEqual(summary["directions_completed"], 4)
        self.assertEqual(summary["directions_failed"], 0)
        self.assertEqual(summary["directions_skipped"], 0)
        self.assertEqual(summary["claims_total"], 15)
        self.assertEqual(summary["cited_claims"], 12)
        self.assertEqual(summary["uncited_claims"], 3)
        self.assertEqual(summary["source_count"], 6)
        self.assertEqual(summary["total_cost_dollars"], 0.048)
        self.assertEqual(summary["evidence_state_counts"], {
            "cited_external_claim": 12,
            "uncited_external_claim": 3,
        })
        self.assertEqual(result["warnings"], ["uncited_external_claims"])
        self.assertTrue(result["limitations"])

    def test_bounds_large_content_and_grounding(self):
        self._write({
            "schema": "exa_research_raw/1",
            "domain": "example.com",
            "company_name": "Example Co",
            "status": "completed",
            "queries": [{
                "direction": "management",
                "query": "q",
                "status": "completed",
                "results": [],
                "output": {
                    "content": {
                        "summary": "A" * 5000,
                        "items": ["B" * 500] * 100,
                    },
                    "grounding": [
                        {
                            "field": f"field_{index}",
                            "confidence": "high",
                            "citations": [{
                                "title": "Source",
                                "url": f"https://example.com/{index}",
                            }],
                        }
                        for index in range(100)
                    ],
                },
                "cost_dollars": 0.01,
            }],
        })
        result = exa_research_analyze(self.raw)
        section = result["directions"]["management"]
        self.assertLessEqual(len(section["content"]["summary"]), MAX_STRING_CHARS)
        self.assertEqual(len(section["content"]["items"]), MAX_LIST_ITEMS)
        self.assertLessEqual(len(section["content"]["items"][0]), MAX_STRING_CHARS)
        self.assertEqual(len(section["claims"]), MAX_CLAIMS_PER_DIRECTION)
        self.assertEqual(result["status"], "completed")

    def test_missing_grounding_and_missing_structured_output_warnings(self):
        self._write({
            "schema": "exa_research_raw/1",
            "domain": "example.com",
            "company_name": "Example Co",
            "status": "completed",
            "queries": [
                {
                    "direction": "management",
                    "query": "q1",
                    "status": "completed",
                    "results": [],
                    "output": {
                        "content": {"summary": "Claim without grounding"},
                        "grounding": [],
                    },
                },
                {
                    "direction": "funding",
                    "query": "q2",
                    "status": "completed",
                    "results": [],
                    "output": {"content": {}, "grounding": []},
                },
            ],
        })
        result = exa_research_analyze(self.raw)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["review_required"])
        management = result["directions"]["management"]
        funding = result["directions"]["funding"]
        self.assertIn("missing_grounding", management["warnings"])
        self.assertTrue(management["review_required"])
        self.assertIn("missing_structured_output", funding["warnings"])
        self.assertFalse(funding["review_required"])
        self.assertIn("missing_grounding", result["warnings"])
        self.assertEqual(result["summary"]["claims_total"], 0)

    def test_partial_failure_propagates_reason_and_warnings(self):
        self._write({
            "schema": "exa_research_raw/1",
            "domain": "example.com",
            "company_name": "Example Co",
            "status": "partial",
            "reason": "provider_auth_error",
            "queries": [
                {
                    "direction": "management",
                    "query": "q1",
                    "status": "completed",
                    "results": [{
                        "title": "Team",
                        "url": "https://example.com/team",
                    }],
                    "output": {
                        "content": {"summary": "Leadership"},
                        "grounding": [{
                            "field": "summary",
                            "confidence": "high",
                            "citations": [{"title": "Team", "url": "https://example.com/team"}],
                        }],
                    },
                    "cost_dollars": 0.012,
                },
                {
                    "direction": "funding",
                    "query": "q2",
                    "status": "error",
                    "reason": "provider_auth_error",
                    "results": [],
                    "output": {"content": {}, "grounding": []},
                },
            ],
        })
        result = exa_research_analyze(self.raw)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["reason"], "provider_auth_error")
        self.assertIn("partial_exa_research", result["warnings"])
        self.assertIn("exa_direction_failed", result["warnings"])
        self.assertEqual(result["summary"]["directions_completed"], 1)
        self.assertEqual(result["summary"]["directions_failed"], 1)
        self.assertEqual(result["summary"]["total_cost_dollars"], 0.012)
        self.assertEqual(result["directions"]["funding"]["reason"], "provider_auth_error")
        self.assertFalse(result["directions"]["funding"]["review_required"])
        self.assertEqual(result["directions"]["management"]["review_required"], True)

    def test_not_collected_skipped_and_invalid_artifacts(self):
        empty = exa_research_analyze(self.raw)
        self.assertEqual(empty["status"], "not_collected")
        self.assertEqual(empty["reason"], "no_exa_artifact")
        self.assertEqual(empty["warnings"], ["exa_research_not_collected"])
        self.assertFalse(empty["review_required"])

        self._write({
            "schema": "exa_research_raw/1",
            "domain": "example.com",
            "company_name": "Example Co",
            "status": "skipped",
            "reason": "missing_api_key",
            "queries": [],
        })
        skipped = exa_research_analyze(self.raw)
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual(skipped["reason"], "missing_api_key")
        self.assertEqual(skipped["warnings"], ["exa_research_skipped"])
        self.assertFalse(skipped["review_required"])

        bad_path = self.raw / "exa_example.com.json"
        bad_path.write_text("not-json-SECRET_MARKER", encoding="utf-8")
        invalid = exa_research_analyze(self.raw)
        self.assertEqual(invalid["status"], "error")
        self.assertEqual(invalid["reason"], "invalid_raw_artifact")
        self.assertEqual(invalid["warnings"], ["exa_raw_artifact_invalid"])
        self.assertNotIn("SECRET_MARKER", json.dumps(invalid))

        bad_path.write_text("[]", encoding="utf-8")
        non_dict = exa_research_analyze(self.raw)
        self.assertEqual(non_dict["status"], "error")
        self.assertEqual(non_dict["reason"], "invalid_raw_artifact")
        self.assertNotIn(RAW_HIGHLIGHT_SECRET, json.dumps(non_dict))


class ExaReportAndAiIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.raw.mkdir(parents=True)
        self.analysis = Path(tmp.name) / "analysis"

    def _write_sample(self) -> dict:
        (self.raw / "exa_example.com.json").write_text(
            json.dumps(_sample_raw_artifact()), encoding="utf-8"
        )
        return exa_research_analyze(self.raw)

    def test_report_builder_includes_exa_research(self):
        analyzers = {"exa_research": self._write_sample()}
        report = build_final_report(
            "example.com",
            analyzers,
            self.analysis / "final_report.json",
        )
        self.assertEqual(report["exa_research"]["status"], "completed")
        self.assertIn("exa_research", report["metadata"]["analyzers_run"])
        saved = json.loads((self.analysis / "final_report.json").read_text(encoding="utf-8"))
        self.assertEqual(
            saved["exa_research"]["directions"]["management"]["claims"][0]["field"],
            "summary",
        )

    def test_ai_context_projects_exa_claims_without_raw_highlights(self):
        report = {
            "domain": "example.com",
            "exa_research": self._write_sample(),
        }
        context = build_ai_context(report, company_name="Example Co")
        exa = context["exa_research"]
        self.assertEqual(exa["status"], "completed")
        self.assertEqual(exa["search_type"], "deep")
        self.assertEqual(exa["summary"]["claims_total"], 15)
        management = exa["directions"]["management"]
        self.assertEqual(management["status"], "completed")
        self.assertEqual(management["source_count"], 2)
        self.assertEqual(management["content"]["people"][0]["name"], "Jane Doe")
        claim = management["claims"][0]
        self.assertEqual(claim["field"], "summary")
        self.assertNotIn("value", claim)
        self.assertEqual(claim["citations"][0]["url"], "https://example.com/team")
        serialized = json.dumps(context)
        self.assertNotIn(RAW_HIGHLIGHT_SECRET, serialized)
        self.assertNotIn('"highlights":', serialized)
        self.assertIn("EXTERNAL RESEARCH (EXA)", SYSTEM_PROMPT)
        self.assertIn("exa_research is third-party external web research", SYSTEM_PROMPT)

    def test_ai_context_stays_bounded_with_large_exa_content(self):
        huge = {
            "domain": "example.com",
            "exa_research": {
                "status": "completed",
                "summary": {"claims_total": 1},
                "warnings": [],
                "limitations": ["x"],
                "directions": {
                    "management": {
                        "status": "completed",
                        "query": "q",
                        "content": {
                            "summary": "X" * 100000,
                            "items": ["Y" * 1000] * 200,
                        },
                        "source_count": 1,
                        "warnings": [],
                        "claims": [
                            {
                                "field": f"field_{index}",
                                "confidence": "high",
                                "evidence_state": "cited_external_claim",
                                "citations": [
                                    {"title": "T" * 500, "url": "https://example.com/" + "u" * 500}
                                    for _ in range(5)
                                ],
                            }
                            for index in range(200)
                        ],
                    }
                },
            },
        }
        context = build_ai_context(huge)
        serialized = json.dumps(context)
        self.assertLessEqual(len(serialized), MAX_CONTEXT_CHARS)
        self.assertIn("exa_research", context)


class ExaPipelineIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.analysis = Path(tmp.name) / "analysis"

    @patch("requests.post")
    def test_pipeline_collects_and_analyzes_exa_research(self, mock_post):
        mock_post.side_effect = lambda url, headers=None, json=None, timeout=None: _ok_response(json)
        with patch.dict(
            os.environ,
            {
                "EXA_API_KEY": "test-exa-key",
                "EXA_SEARCH_TYPE": "deep",
                "EXA_NUM_RESULTS": "4",
            },
            clear=False,
        ):
            report = run_pipeline(
                company_name="Example Co",
                domain="example.com",
                raw_dir=self.raw,
                analyzers=["exa_research"],
                run_scrapy_first=False,
                analysis_dir=self.analysis,
                collect_infra=False,
                run_ai_analysis=False,
                collect_exa=True,
            )
        self.assertEqual(mock_post.call_count, 4)
        self.assertEqual(report["exa_research"]["status"], "completed")
        self.assertEqual(report["exa_research"]["summary"]["directions_completed"], 4)
        self.assertTrue((self.analysis / "exa_research.json").is_file())
        self.assertTrue((self.analysis / "final_report.json").is_file())
        self.assertTrue((self.raw / "exa_example.com.json").is_file())
        self.assertIn("exa_research", report["metadata"]["analyzers_run"])
        saved = json.loads((self.analysis / "final_report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["exa_research"]["status"], "completed")

    @patch("requests.post")
    def test_pipeline_skips_exa_collection_when_disabled(self, mock_post):
        report = run_pipeline(
            company_name="Example Co",
            domain="example.com",
            raw_dir=self.raw,
            analyzers=["exa_research"],
            run_scrapy_first=False,
            analysis_dir=self.analysis,
            collect_infra=False,
            run_ai_analysis=False,
            collect_exa=False,
        )
        mock_post.assert_not_called()
        self.assertFalse((self.raw / "exa_example.com.json").exists())
        self.assertEqual(report["exa_research"]["status"], "not_collected")
        self.assertEqual(report["exa_research"]["reason"], "no_exa_artifact")

    @patch("requests.post")
    def test_pipeline_does_not_collect_exa_when_analyzer_not_selected(self, mock_post):
        report = run_pipeline(
            company_name="Example Co",
            domain="example.com",
            raw_dir=self.raw,
            analyzers=[],
            run_scrapy_first=False,
            analysis_dir=self.analysis,
            collect_infra=False,
            run_ai_analysis=False,
            collect_exa=True,
        )
        mock_post.assert_not_called()
        self.assertFalse((self.raw / "exa_example.com.json").exists())
        self.assertEqual(report["exa_research"], {})

    @patch("requests.post")
    def test_pipeline_missing_key_skips_without_network(self, mock_post):
        with patch.dict(os.environ, {"EXA_API_KEY": ""}, clear=False):
            report = run_pipeline(
                company_name="Example Co",
                domain="example.com",
                raw_dir=self.raw,
                analyzers=["exa_research"],
                run_scrapy_first=False,
                analysis_dir=self.analysis,
                collect_infra=False,
                run_ai_analysis=False,
                collect_exa=True,
            )
        mock_post.assert_not_called()
        self.assertEqual(report["exa_research"]["status"], "skipped")
        self.assertEqual(report["exa_research"]["reason"], "missing_api_key")
        self.assertTrue((self.raw / "exa_example.com.json").is_file())


if __name__ == "__main__":
    unittest.main()
