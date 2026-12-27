"""Tests for official regulatory source adapters and the regulatory analyzer."""
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from Intelligence.analyzers.regulatory import analyze as regulatory_analyze
from Intelligence.regulatory.sources import (
    AnjouanAdapter,
    CuracaoAdapter,
    EstoniaAdapter,
    MGAAdapter,
    UKGCAdapter,
    parse_curacao_text,
)
from Intelligence.runners.regulatory_runner import collect_regulatory


def _zip_with_csv(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


class RegulatoryAdapterTests(unittest.TestCase):
    def test_ukgc_domain_match_joins_licences_and_domains(self):
        payload = _zip_with_csv({
            "business-licence-register-businesses.csv": (
                "Account Number,Licence Account Name\n"
                '"61549","Recro Limited"\n'
                '"1","Other Ltd"\n'
            ),
            "business-licence-register-domain-names.csv": (
                "Account Number,Domain Name,Status\n"
                '"61549","casumo.com","Active"\n'
                '"1","other.com","Active"\n'
                '"1","casumo.com","Inactive"\n'
                '"61549","old.example","Inactive"\n'
            ),
            "business-licence-register-trading-names.csv": (
                "Account Number,Trading Name,Status\n"
                '"61549","Casumo","Active"\n'
            ),
            "business-licence-register-licences.csv": (
                "Account Number,Licence Number,Status,Type,Activity,Start Date,End Date\n"
                '"61549","061549-R-336718-003","Active","Remote","Casino","2023-12-21T00:00:00.000Z",""\n'
                '"1","000001-R-000000-001","Active","Remote","Casino","2020-01-01T00:00:00.000Z",""\n'
            ),
        })
        result = UKGCAdapter().collect("www.casumo.com", ["Recro Limited"], payload=payload)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        record = result["records"][0]
        self.assertEqual(record["holder_name"], "Recro Limited")
        self.assertEqual(record["license_number"], "061549-R-336718-003")
        self.assertEqual(record["domains"], ["casumo.com"])
        self.assertEqual(record["entity_match_basis"], "domain")
        self.assertEqual(record["issue_date"], "2023-12-21")

    def test_anjouan_live_html_shape_parsing(self):
        rows = [
            {
                "company": "Gravity Unleashed Limitada",
                "status": "valid",
                "number": "ALSI-202506019-FI1",
                "type": "b2c",
                "issued": "2025-06-19",
                "expiry": "2027-06-18",
                "domains": "thrill.com, example.com",
            },
            {
                "company": "Other Ltd",
                "status": "valid",
                "number": "ALSI-1",
                "type": "b2c",
                "issued": "2025-01-01",
                "expiry": "2026-01-01",
                "domains": "other.com",
            },
        ]
        html = (
            "<html><body><script type='application/json' id='ag-licence-data'>"
            + json.dumps(rows)
            + "</script></body></html>"
        )
        result = AnjouanAdapter().collect("thrill.com", [], html=html)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        record = result["records"][0]
        self.assertEqual(record["holder_name"], "Gravity Unleashed Limitada")
        self.assertEqual(record["license_number"], "ALSI-202506019-FI1")
        self.assertEqual(record["domains"], ["example.com", "thrill.com"])
        self.assertEqual(record["evidence_state"], "regulatory_verification")

    def test_estonia_rowspan_table_parsing(self):
        html = (
            "<html><body>"
            '<a data-anchor-id="online" href="#accordion--online">Games of chance online</a>'
            "<table><thead><tr><th>Gambling operator</th><th>Brand</th>"
            "<th colspan='3'>Website</th><th>Licence information</th></tr></thead><tbody>"
            "<tr><td rowspan='2'>OB Holding 1 OÜ</td><td>Olybet</td>"
            "<td colspan='3'><a href='http://www.olybet.ee'>www.olybet.ee</a><br>"
            "<a href='https://olybet.eu'>olybet.eu</a></td>"
            "<td rowspan='2'><a href='https://mtr.ttja.ee/juriidiline_isik/281429'>MTR</a></td></tr>"
            "<tr><td>OlyBet Sports</td></tr>"
            "<tr><td>Other OÜ</td><td>Other</td><td colspan='3'>"
            "<a href='https://other.example'>other.example</a></td><td>MTR</td></tr>"
            "</tbody></table></body></html>"
        )
        result = EstoniaAdapter().collect("olybet.eu", ["OB Holding 1 OÜ"], html=html)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        record = result["records"][0]
        self.assertEqual(record["holder_name"], "OB Holding 1 OÜ")
        self.assertIn("olybet.ee", record["domains"])
        self.assertIn("olybet.eu", record["domains"])
        self.assertEqual(record["brand_names"], ["OlyBet Sports", "Olybet"])
        self.assertEqual(record["activities"], ["Games of chance online"])
        self.assertEqual(record["metadata"]["mtr_url"], "https://mtr.ttja.ee/juriidiline_isik/281429")

    def test_curacao_text_parser_and_mga_rows(self):
        rows = parse_curacao_text(
            "1 | Gravity Unleashed B.V. | OGL/2024/1052/0508 | B2C | "
            "Assessment in progress | 2025-09-02 | 2026-03-02"
        )
        self.assertEqual(rows[0]["license_number"], "OGL/2024/1052/0508")
        self.assertEqual(rows[0]["status"], "Assessment in progress")
        result = CuracaoAdapter().collect(
            "thrill.com", ["Gravity Unleashed B.V."], rows=rows
        )
        self.assertEqual(result["record_count"], 1)
        self.assertEqual(result["records"][0]["entity_match_basis"], "company_name")

        mga = MGAAdapter().collect(
            "casumo.com",
            ["Casumo Services Limited"],
            rows=[{
                "company_name": "Casumo Services Limited",
                "registration_number": "C 55663",
                "authorisation_number": "MGA/B2C/217/2012",
                "authorisation_type": "Type 1",
            }],
        )
        self.assertEqual(mga["status"], "completed")
        self.assertEqual(mga["records"][0]["license_number"], "MGA/B2C/217/2012")
        self.assertEqual(mga["records"][0]["metadata"]["registration_number"], "C 55663")


class RegulatoryRunnerAndAnalyzerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "data" / "example.com" / "raw"
        self.raw.mkdir(parents=True)

    def test_runner_isolates_adapter_failures_and_writes_normalized_artifact(self):
        class GoodAdapter:
            source_id = "good"
            source_name = "Good Register"
            jurisdiction = "Testland"
            source_url = "https://regulator.example/"

            def collect(self, domain, company_names=(), timeout=60):
                return {
                    "source_id": self.source_id,
                    "source_name": self.source_name,
                    "jurisdiction": self.jurisdiction,
                    "source_url": self.source_url,
                    "status": "completed",
                    "reason": None,
                    "records": [{
                        "source_id": "good",
                        "source_name": "Good Register",
                        "jurisdiction": "Testland",
                        "holder_name": "Example Ltd",
                        "license_number": "LIC-9",
                        "status": "Active",
                        "domains": ["example.com"],
                        "source_url": "https://regulator.example/lic-9",
                        "verification_status": "official_register_match",
                        "entity_match_confidence": "high",
                    }],
                    "warnings": [],
                }

        class BadAdapter:
            source_id = "bad"
            source_name = "Bad Register"
            jurisdiction = "Nowhere"
            source_url = "https://bad.example/"

            def collect(self, domain, company_names=(), timeout=60):
                raise RuntimeError("boom SECRET_MARKER")

        payload = collect_regulatory(
            "example.com",
            self.raw,
            company_names=["Example Ltd"],
            adapters=[BadAdapter(), GoodAdapter()],
        )
        self.assertEqual(len(payload["records"]), 1)
        self.assertEqual(payload["source_results"][0]["reason"], "adapter_exception")
        self.assertNotIn("SECRET_MARKER", json.dumps(payload))
        self.assertTrue((self.raw / "regulatory_example.com.json").is_file())

        analyzed = regulatory_analyze(self.raw)
        self.assertEqual(analyzed["status"], "collected")
        self.assertEqual(analyzed["summary"]["record_count"], 1)
        self.assertEqual(analyzed["records"][0]["license_number"], "LIC-9")
        self.assertEqual(analyzed["records"][0]["holder_name"], "Example Ltd")
        self.assertEqual(analyzed["evidence_ledger"][0]["evidence_state"], "regulatory_verification")
        self.assertEqual(analyzed["evidence_ledger"][0]["source_confidence"], "high")

    def test_regulatory_analyzer_handles_missing_and_invalid_artifact(self):
        missing = regulatory_analyze(self.raw)
        self.assertEqual(missing["status"], "not_collected")
        self.assertEqual(missing["reason"], "no_regulatory_artifact")
        bad = self.raw / "regulatory_example.com.json"
        bad.write_text("SECRET_MARKER", encoding="utf-8")
        invalid = regulatory_analyze(self.raw)
        self.assertEqual(invalid["status"], "error")
        self.assertEqual(invalid["reason"], "invalid_regulatory_artifact")
        self.assertNotIn("SECRET_MARKER", json.dumps(invalid))


if __name__ == "__main__":
    unittest.main()
