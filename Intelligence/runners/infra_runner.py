"""Infrastructure collection stage: public DNS records and TLS metadata.

Collects only public, derived infrastructure metadata for a domain:
  - DNS records (A, AAAA, MX, TXT, NS, CNAME, plus _dmarc TXT) via DNS-over-HTTPS
  - TLS certificate metadata from a direct TLS handshake on port 443

Raw response bodies are never stored. Results are written into
``data/<domain>/raw/dns_<domain>.json`` and ``tls_<domain>.json`` for the
``dns_infra`` analyzer.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import ssl
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_DOH_ENDPOINTS = (
    "https://cloudflare-dns.com/dns-query",
    "https://dns.google/resolve",
)
_DNS_TYPE_CODES = {
    "A": 1,
    "NS": 2,
    "CNAME": 5,
    "MX": 15,
    "TXT": 16,
    "AAAA": 28,
}


def normalize_domain(domain: str) -> str:
    """Return a lower-case hostname without scheme, path or port."""
    value = (domain or "").strip()
    if not value:
        return ""
    parsed = urllib.parse.urlsplit(value if "://" in value else f"//{value}")
    return (parsed.hostname or "").lower().rstrip(".")


def _safe_filename(domain: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "_", normalize_domain(domain)) or "unknown"


def _doh_answers(name: str, record_type: str, timeout: float = 10.0) -> List[Dict[str, Any]]:
    params = urllib.parse.urlencode({"name": name, "type": record_type})
    last_error: Optional[Exception] = None
    for endpoint in _DOH_ENDPOINTS:
        request = urllib.request.Request(
            f"{endpoint}?{params}",
            headers={
                "Accept": "application/dns-json",
                "User-Agent": "company-intelligence/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
            if payload.get("Status") not in (0, None):
                continue
            answers = payload.get("Answer") or []
            expected = _DNS_TYPE_CODES.get(record_type)
            return [
                answer
                for answer in answers
                if isinstance(answer, dict)
                and (expected is None or answer.get("type") == expected)
            ]
        except Exception as exc:  # noqa: BLE001 - retry next resolver
            last_error = exc
    if last_error:
        raise last_error
    return []


def _parse_txt(data: str) -> List[str]:
    value = (data or "").strip()
    if not value:
        return []
    if value.startswith('"'):
        chunks = re.findall(r'"((?:[^"\\]|\\.)*)"', value)
        if chunks:
            return [chunk.replace('\\"', '"') for chunk in chunks]
    return [value.strip('"')]


def _parse_mx(data: str) -> Dict[str, Any]:
    parts = (data or "").split(None, 1)
    if len(parts) == 2:
        try:
            preference = int(parts[0])
        except ValueError:
            preference = 0
        return {"Preference": preference, "Exchange": parts[1].rstrip(".")}
    return {"Preference": 0, "Exchange": (data or "").rstrip(".")}


def collect_dns(domain: str, raw_dir: Path, timeout: float = 10.0) -> Path:
    """Collect public DNS records and write ``raw/dns_<domain>.json``."""
    host = normalize_domain(domain)
    if not host:
        raise ValueError("Invalid domain")
    raw_dir.mkdir(parents=True, exist_ok=True)

    records: List[Dict[str, Any]] = []
    for record_type in ("A", "AAAA", "MX", "TXT", "NS", "CNAME"):
        answers = _doh_answers(host, record_type, timeout=timeout)
        for answer in answers:
            data = str(answer.get("data", ""))
            record: Dict[str, Any] = {
                "Type": record_type,
                "TTL": answer.get("TTL"),
                "Name": str(answer.get("name", host)).rstrip("."),
                "Rdata": {},
            }
            if record_type in ("A", "AAAA"):
                record["Rdata"] = {"IP": data}
            elif record_type == "MX":
                record["Rdata"] = _parse_mx(data)
            elif record_type == "TXT":
                record["Rdata"] = {"TxtData": _parse_txt(data)}
            elif record_type in ("NS", "CNAME"):
                record["Rdata"] = {record_type: data.rstrip(".")}
            records.append(record)

    # DMARC lives under _dmarc.<domain>; include it so the analyzer can flag it.
    dmarc_name = f"_dmarc.{host}"
    for answer in _doh_answers(dmarc_name, "TXT", timeout=timeout):
        records.append({
            "Type": "TXT",
            "TTL": answer.get("TTL"),
            "Name": dmarc_name,
            "Rdata": {"TxtData": _parse_txt(str(answer.get("data", "")))},
        })

    payload = {
        "domain": host,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "source": "dns-over-https",
        "Records": records,
    }
    path = raw_dir / f"dns_{_safe_filename(host)}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _normalize_cert_name(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    result: Dict[str, Any] = {}
    for item in value or []:
        if isinstance(item, (list, tuple)):
            for part in item:
                if isinstance(part, (list, tuple)) and len(part) == 2:
                    result[str(part[0])] = part[1]
    return result


def _cert_date(value: str) -> Optional[str]:
    if not value:
        return None
    try:
        return datetime.fromtimestamp(
            ssl.cert_time_to_seconds(value), tz=timezone.utc
        ).isoformat()
    except (ValueError, TypeError):
        return None


def collect_tls(domain: str, raw_dir: Path, timeout: float = 10.0) -> Path:
    """Collect TLS certificate metadata and write ``raw/tls_<domain>.json``."""
    host = normalize_domain(domain)
    if not host:
        raise ValueError("Invalid domain")
    raw_dir.mkdir(parents=True, exist_ok=True)

    context = ssl.create_default_context()
    with socket.create_connection((host, 443), timeout=timeout) as sock:
        with context.wrap_socket(sock, server_hostname=host) as tls_sock:
            protocol = tls_sock.version()
            cipher = tls_sock.cipher()
            cert = tls_sock.getpeercert() or {}

    not_before = _cert_date(cert.get("notBefore", ""))
    not_after = _cert_date(cert.get("notAfter", ""))
    days_until_expiry = None
    if not_after:
        days_until_expiry = int(
            (
                datetime.fromisoformat(not_after) - datetime.now(timezone.utc)
            ).total_seconds()
            // 86400
        )
    san = [
        value
        for entry in cert.get("subjectAltName", ()) or ()
        if isinstance(entry, (list, tuple)) and len(entry) == 2
        for value in (entry[1],)
    ]

    payload = {
        "domain": host,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "protocol": protocol,
        "cipher": cipher[0] if cipher else None,
        "cipher_bits": cipher[2] if cipher and len(cipher) > 2 else None,
        "subject": _normalize_cert_name(cert.get("subject")),
        "issuer": _normalize_cert_name(cert.get("issuer")),
        "not_before": not_before,
        "not_after": not_after,
        "days_until_expiry": days_until_expiry,
        "san": san,
    }
    path = raw_dir / f"tls_{_safe_filename(host)}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path


def collect_infrastructure(domain: str, raw_dir: Path) -> Dict[str, Any]:
    """Run DNS and TLS collection, isolating per-source failures."""
    result: Dict[str, Any] = {
        "domain": normalize_domain(domain),
        "dns_file": None,
        "tls_file": None,
        "errors": [],
    }
    try:
        result["dns_file"] = collect_dns(domain, raw_dir).name
    except Exception as exc:  # noqa: BLE001 - keep pipeline resilient
        logger.warning("DNS collection failed for %s (%s)", domain, type(exc).__name__)
        result["errors"].append("dns_collection_failed")

    try:
        result["tls_file"] = collect_tls(domain, raw_dir).name
    except Exception as exc:  # noqa: BLE001 - keep pipeline resilient
        logger.warning("TLS collection failed for %s (%s)", domain, type(exc).__name__)
        result["errors"].append("tls_collection_failed")
    return result
