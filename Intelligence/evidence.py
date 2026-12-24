"""Shared evidence-record model for derived intelligence claims.

Every observation that can influence a customer-facing intelligence profile
should be traceable to a bounded evidence record.  Records deliberately store
only identifiers, URLs, normalized claims and confidence metadata -- never raw
HTML, HAR bodies, headers, cookies or secrets.

The model also separates two different confidence questions:

* ``source_confidence``       -- how trustworthy/clear is the source claim?
* ``entity_match_confidence`` -- how certain are we the claim belongs to the
                                researched legal entity rather than a
                                same-named company or brand?

A single ``confidence`` value is retained as the conservative overall label.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = "evidence/1"

CONFIDENCE_LEVELS = ("low", "medium", "high", "unknown")

EVIDENCE_STATES = (
    "technical_observation",
    "endpoint_observation",
    "catalogue_observation",
    "operator_disclosure",
    "regulatory_verification",
    "provider_disclosure",
    "corporate_registry_record",
    "cited_external_claim",
    "uncited_external_claim",
    "inferred_relationship",
)

SOURCE_TYPES = (
    "operator_website",
    "operator_marketing_page",
    "operator_legal_document",
    "public_web_capture",
    "official_regulatory_register",
    "official_corporate_registry",
    "provider_website",
    "provider_announcement",
    "third_party_research",
    "internal_analysis",
)

VERIFICATION_STATUSES = (
    "verified_primary_source",
    "official_register_match",
    "unverified",
    "conflicting",
    "rejected",
)

RELATIONSHIP_TYPES = (
    "owns_company",
    "operates_brand",
    "holds_license",
    "operates_domain",
    "subsidiary_of",
    "uses_provider",
    "related_entity_infrastructure",
    "acquired_company",
)

MAX_STRING = 600
MAX_LIST = 25


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _trim(value: Any, limit: int = MAX_STRING) -> Any:
    if isinstance(value, str):
        text = value.strip()
        return text if len(text) <= limit else text[: limit - 3] + "..."
    return value


def _bounded(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _trim(value)
    if depth >= 3:
        return _trim(str(value))
    if isinstance(value, list):
        return [_bounded(item, depth + 1) for item in value[:MAX_LIST]]
    if isinstance(value, tuple):
        return [_bounded(item, depth + 1) for item in list(value)[:MAX_LIST]]
    if isinstance(value, dict):
        result: Dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= MAX_LIST:
                break
            result[_trim(str(key), 100)] = _bounded(item, depth + 1)
        return result
    return _trim(str(value))


def normalize_confidence(value: Any, default: str = "unknown") -> str:
    text = str(value or "").strip().lower()
    return text if text in CONFIDENCE_LEVELS else default


def conservative_confidence(*values: Any) -> str:
    """Return the weakest known confidence among values (unknown is ignored)."""
    order = {"low": 1, "medium": 2, "high": 3}
    known = [normalize_confidence(v) for v in values]
    known = [v for v in known if v in order]
    if not known:
        return "unknown"
    return min(known, key=lambda item: order[item])


def make_evidence(
    *,
    entity_id: str = "",
    claim_type: str,
    claim_value: Any,
    source_url: str = "",
    source_type: str,
    observed_at: Optional[str] = None,
    published_at: Optional[str] = None,
    market_scope: str = "global",
    evidence_state: str = "inferred_relationship",
    verification_status: str = "unverified",
    matching_rule: str = "",
    confidence: Any = None,
    source_confidence: Any = None,
    entity_match_confidence: Any = None,
    review_required: bool = True,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a bounded, JSON-serialisable evidence record.

    Unknown enum values are normalized to safe defaults rather than raising so
    a new analyzer cannot break the pipeline while its vocabulary evolves.
    """
    source_conf = normalize_confidence(source_confidence if source_confidence is not None else confidence)
    entity_conf = normalize_confidence(entity_match_confidence)
    overall = normalize_confidence(
        confidence if confidence is not None else conservative_confidence(source_conf, entity_conf)
    )
    state = evidence_state if evidence_state in EVIDENCE_STATES else "inferred_relationship"
    source = source_type if source_type in SOURCE_TYPES else "internal_analysis"
    status = (
        verification_status
        if verification_status in VERIFICATION_STATUSES
        else "unverified"
    )
    record: Dict[str, Any] = {
        "entity_id": _trim(str(entity_id or ""), 200),
        "claim_type": _trim(str(claim_type or ""), 120),
        "claim_value": _bounded(claim_value),
        "source_url": _trim(str(source_url or ""), 500),
        "source_type": source,
        "observed_at": observed_at or _now_iso(),
        "published_at": published_at or None,
        "market_scope": _trim(str(market_scope or "global"), 80),
        "evidence_state": state,
        "verification_status": status,
        "matching_rule": _trim(str(matching_rule or ""), 160),
        "confidence": overall,
        "source_confidence": source_conf,
        "entity_match_confidence": entity_conf,
        "review_required": bool(review_required),
    }
    if metadata:
        record["metadata"] = _bounded(metadata)
    return record


def dedupe_evidence(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    output: List[Dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        key = (
            record.get("entity_id"),
            record.get("claim_type"),
            json_key(record.get("claim_value")),
            record.get("source_url"),
            record.get("evidence_state"),
            record.get("market_scope"),
        )
        if key in seen:
            continue
        seen.add(key)
        output.append(record)
    return output


def json_key(value: Any) -> str:
    import json

    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        return str(value)


def summarize_evidence(records: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    states: Dict[str, int] = {}
    sources: Dict[str, int] = {}
    verification: Dict[str, int] = {}
    review_required = 0
    total = 0
    for record in records:
        if not isinstance(record, dict):
            continue
        total += 1
        state = str(record.get("evidence_state") or "unknown")
        source = str(record.get("source_type") or "unknown")
        status = str(record.get("verification_status") or "unknown")
        states[state] = states.get(state, 0) + 1
        sources[source] = sources.get(source, 0) + 1
        verification[status] = verification.get(status, 0) + 1
        if record.get("review_required"):
            review_required += 1
    return {
        "total": total,
        "review_required": review_required,
        "evidence_state_counts": dict(sorted(states.items())),
        "source_type_counts": dict(sorted(sources.items())),
        "verification_status_counts": dict(sorted(verification.items())),
    }


def slugify(value: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").casefold()).strip("-")
    return text or "unknown"
