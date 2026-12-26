"""Tests for the selective fifth Exa supplier-relationship direction."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from Intelligence.runners.exa_runner import (
    SUPPLIER_RELATIONSHIPS_SCHEMA,
    TECHNOLOGY_AND_SUPPLIER_DIRECTION,
    collect_exa_supplier_research,
)


class ExaSupplierDirectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.raw.mkdir()
        self.path = self.raw / "exa_example.com.json"
        self.path.write_text(json.dumps({
            "schema": "exa_research_raw/1",
            "provider": "exa",
            "domain": "example.com",
            "company_name": "Example",
            "search_type": "deep",
            "collected_at": "2026-12-24T00:00:00+00:00",
            "status": "completed",
            "reason": None,
            "errors": [],
            "total_cost_dollars": 0.04,
            "queries": [{
                "direction": "management",
                "label": "Management",
                "status": "completed",
                "reason": None,
                "results": [],
                "output": {"content": {"summary": "Existing"}, "grounding": []},
                "cost_dollars": 0.01,
            }],
        }), encoding="utf-8")

    @patch("requests.post")
    def test_runs_only_fifth_direction_and_merges_artifact(self, mock_post):
        response = Mock(status_code=200)
        response.json.return_value = {
            "requestId": "req-supplier",
            "results": [{
                "title": "Supplier announcement",
                "url": "https://supplier.example/news",
                "highlights": ["Partnership announcement"],
            }],
            "output": {
                "content": {
                    "summary": "Announced partnership with Example.",
                    "partnerships": [{
                        "supplier": "Example Supplier",
                        "platform_or_product": "PAM",
                        "relationship_type": "PAM partnership",
                        "status": "Announced",
                        "announcement_date": "2026",
                        "evidence_details": "Public announcement.",
                    }],
                },
                "grounding": [{
                    "field": "summary",
                    "confidence": "high",
                    "citations": [{"title": "Announcement", "url": "https://supplier.example/news"}],
                }],
            },
            "costDollars": {"total": 0.02},
        }
        mock_post.return_value = response
        result = collect_exa_supplier_research(
            "example.com",
            self.raw,
            company_name="Example",
            api_key="test-key",
        )
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(result["direction"], TECHNOLOGY_AND_SUPPLIER_DIRECTION["direction"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["directions_requested"], 1)
        request_payload = mock_post.call_args.kwargs["json"]
        self.assertIn("supplier", request_payload["query"].lower())
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        directions = [q["direction"] for q in saved["queries"]]
        self.assertEqual(directions, ["management", "technology_and_supplier_relationships"])
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["total_cost_dollars"], 0.03)
        saved_supplier = saved["queries"][1]
        self.assertEqual(saved_supplier["status"], "completed")
        self.assertEqual(
            saved_supplier["output"]["content"]["partnerships"][0]["supplier"],
            "Example Supplier",
        )

    def test_supplier_output_schema_stays_within_exa_property_limit(self):
        count = 0

        def walk(value):
            nonlocal count
            if isinstance(value, dict):
                props = value.get("properties")
                if isinstance(props, dict):
                    count += len(props)
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

        walk(SUPPLIER_RELATIONSHIPS_SCHEMA)
        self.assertLessEqual(count, 10)
        self.assertEqual(
            SUPPLIER_RELATIONSHIPS_SCHEMA["properties"]["migrations"]["items"]["type"],
            "string",
        )

    @patch("requests.post")
    def test_missing_key_skips_without_network(self, mock_post):
        result = collect_exa_supplier_research(
            "example.com", self.raw, company_name="Example", api_key=""
        )
        mock_post.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "missing_api_key")


if __name__ == "__main__":
    unittest.main()
