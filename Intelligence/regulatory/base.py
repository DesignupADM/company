"""Normalized regulatory source adapter base helpers."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

SCHEMA = "regulatory_raw/1"
REGULATORY_ANALYZER_SCHEMA = "regulatory/1"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_domain(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if "://" in text:
        try:
            host = (urlsplit(text).hostname or "").lower()
        except ValueError:
            return ""
    else:
        host = text.split("/", 1)[0]
    host = host.strip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def compact_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def names_match(candidate_names: Sequence[str], target_names: Sequence[str]) -> bool:
    if not candidate_names or not target_names:
        return False
    cands = [compact_name(item) for item in candidate_names if compact_name(item)]
    for target in target_names:
        target_compact = compact_name(target)
        if not target_compact or len(target_compact) < 4:
            continue
        for cand in cands:
            if cand == target_compact:
                return True
            # Conservative containment for suffix/legal-form variations only.
            # Require meaningful length on both sides and similar scale so a
            # one-character trading name like "n" cannot match every target.
            shorter, longer = (cand, target_compact) if len(cand) <= len(target_compact) else (target_compact, cand)
            if len(shorter) >= 8 and len(shorter) / max(1, len(longer)) >= 0.75 and shorter in longer:
                return True
    return False


def domain_matches(candidate_domains: Sequence[Any], target_domain: str) -> bool:
    target = normalize_domain(target_domain)
    if not target:
        return False
    for raw in candidate_domains:
        candidate = normalize_domain(raw)
        if not candidate:
            continue
        if candidate == target or candidate.endswith("." + target):
            return True
        if target.endswith("." + candidate):
            return True
    return False


def make_license_record(
    *,
    source_id: str,
    source_name: str,
    jurisdiction: str,
    holder_name: str,
    license_number: Optional[str] = None,
    license_type: str = "",
    activities: Optional[Sequence[str]] = None,
    status: str = "",
    domains: Optional[Sequence[str]] = None,
    brand_names: Optional[Sequence[str]] = None,
    issue_date: Optional[str] = None,
    expiry_date: Optional[str] = None,
    source_url: str = "",
    entity_match_basis: str = "unmatched",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    observed = now_iso()
    return {
        "source_id": source_id,
        "source_name": source_name,
        "jurisdiction": jurisdiction,
        "holder_name": str(holder_name or "").strip(),
        "license_number": (str(license_number).strip() if license_number else None),
        "license_type": str(license_type or "").strip(),
        "activities": [str(item) for item in (activities or []) if str(item or "").strip()][:25],
        "status": str(status or "").strip(),
        "domains": sorted({normalize_domain(item) for item in (domains or []) if normalize_domain(item)})[:100],
        "brand_names": sorted({str(item).strip() for item in (brand_names or []) if str(item or "").strip()})[:50],
        "issue_date": issue_date,
        "expiry_date": expiry_date,
        "source_url": source_url,
        "observed_at": observed,
        "evidence_state": "regulatory_verification",
        "verification_status": "official_register_match" if entity_match_basis in {"domain", "company_name"} else "unverified",
        "source_confidence": "high",
        "entity_match_confidence": "high" if entity_match_basis == "domain" else (
            "medium" if entity_match_basis in {"company_name", "register_search_result"} else "low"
        ),
        "entity_match_basis": entity_match_basis,
        "review_required": entity_match_basis in {"unmatched", "register_search_result"},
        "metadata": metadata or {},
    }


def adapter_result(
    *,
    source_id: str,
    source_name: str,
    jurisdiction: str,
    source_url: str,
    status: str,
    records: Optional[List[Dict[str, Any]]] = None,
    reason: Optional[str] = None,
    warnings: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    return {
        "source_id": source_id,
        "source_name": source_name,
        "jurisdiction": jurisdiction,
        "source_url": source_url,
        "status": status,
        "reason": reason,
        "record_count": len(records or []),
        "records": records or [],
        "warnings": sorted(set(warnings or [])),
        "collected_at": now_iso(),
    }
