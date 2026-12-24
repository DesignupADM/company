"""Tests for DNS/TLS infrastructure collection and analysis."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Intelligence.analyzers import dns_infra_analyze
from Intelligence.runners.infra_runner import collect_dns


class DnsInfraTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.raw.mkdir(parents=True)

    def test_analyze_dns_and_tls_metadata(self):
        (self.raw / "dns_example.com.json").write_text(
            json.dumps({
                "domain": "example.com",
                "Records": [
                    {"Type": "A", "Rdata": {"IP": "1.2.3.4"}},
                    {"Type": "AAAA", "Rdata": {"IP": "2001:db8::1"}},
                    {"Type": "MX", "Rdata": {"Preference": 10, "Exchange": "mx.example.com"}},
                    {"Type": "TXT", "Rdata": {"TxtData": ["v=spf1 include:_spf.example.com ~all"]}},
                    {"Type": "TXT", "Name": "_dmarc.example.com", "Rdata": {"TxtData": ["v=DMARC1; p=quarantine"]}},
                    {"Type": "NS", "Rdata": {"NS": "darl.ns.cloudflare.com"}},
                    {"Type": "CNAME", "Rdata": {"CNAME": "edge.example.net"}},
                ],
            }),
            encoding="utf-8",
        )
        (self.raw / "tls_example.com.json").write_text(
            json.dumps({
                "domain": "example.com",
                "protocol": "TLSv1.3",
                "cipher": "TLS_AES_128_GCM_SHA256",
                "cipher_bits": 128,
                "issuer": {"commonName": "Example CA"},
                "subject": {"commonName": "example.com"},
                "not_before": "2026-01-01T00:00:00+00:00",
                "not_after": "2027-01-01T00:00:00+00:00",
                "days_until_expiry": 9,
                "san": ["example.com"],
            }),
            encoding="utf-8",
        )

        result = dns_infra_analyze(self.raw)
        records = result["records"]["dns_example.com"]
        infra = result["infra"]

        self.assertEqual(records["mx"][0]["exchange"], "mx.example.com")
        self.assertEqual(records["aaaa"], ["2001:db8::1"])
        self.assertTrue(infra["has_mail_exchange"])
        self.assertEqual(infra["mail_exchanges"], ["mx.example.com"])
        self.assertTrue(infra["has_spf"])
        self.assertTrue(infra["has_dmarc"])
        self.assertIn("Cloudflare", infra["dns_providers"])
        self.assertEqual(infra["edge_providers"], [])
        self.assertEqual(infra["cname_targets"], ["edge.example.net"])
        self.assertTrue(infra["has_tls"])
        self.assertEqual(infra["tls"]["protocol"], "TLSv1.3")
        self.assertIn("tls_example.com", result["tls"])

    def test_fastly_edge_ip_ranges_are_classified(self):
        (self.raw / "dns_example.com.json").write_text(
            json.dumps({
                "domain": "example.com",
                "Records": [
                    {"Type": "A", "Rdata": {"IP": "151.101.65.242"}},
                    {"Type": "AAAA", "Rdata": {"IP": "2a04:4e42:600::498"}},
                ],
            }),
            encoding="utf-8",
        )
        result = dns_infra_analyze(self.raw)
        self.assertEqual(result["infra"]["edge_providers"], ["Fastly"])

    @patch("Intelligence.runners.infra_runner._doh_answers")
    def test_collect_dns_writes_expected_shape(self, mock_answers):
        def answers(name, record_type, timeout=10.0):
            if record_type == "A":
                return [{"type": 1, "TTL": 60, "name": "example.com.", "data": "1.2.3.4"}]
            if record_type == "MX":
                return [{"type": 15, "TTL": 60, "name": "example.com.", "data": "10 mail.example.com."}]
            if record_type == "TXT" and name.startswith("_dmarc."):
                return [{"type": 16, "TTL": 60, "name": name + ".", "data": '"v=DMARC1; p=none"'}]
            return []

        mock_answers.side_effect = answers
        path = collect_dns("example.com", self.raw)
        self.assertEqual(path.name, "dns_example.com.json")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["domain"], "example.com")
        types = [record["Type"] for record in saved["Records"]]
        self.assertIn("A", types)
        self.assertIn("MX", types)
        self.assertIn("TXT", types)
        mx = next(record for record in saved["Records"] if record["Type"] == "MX")
        self.assertEqual(mx["Rdata"]["Exchange"], "mail.example.com")


if __name__ == "__main__":
    unittest.main()
