"""Normalize company report JSON into relational Supabase tables.

The immutable derived report stays in ``company_reports.report`` (JSONB) for
audit/replay. These tables expose typed, indexed, latest-per-company rows for
web-app tables, filters and joins.

CLI::

    # Normalize all latest reports already stored in Supabase
    PYTHONPATH=. python -m Intelligence.normalized_store --backfill

    # Only one domain / dry run counts
    PYTHONPATH=. python -m Intelligence.normalized_store --backfill --domain example.com
    PYTHONPATH=. python -m Intelligence.normalized_store --backfill --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

NORMALIZATION_VERSION = "normalized_company_schema/1"

# Tables whose rows are latest-per-company and are deleted/reinserted on sync.
CHILD_TABLES = [
    "company_technologies",
    "company_providers",
    "company_entities",
    "company_brands",
    "company_domains",
    "company_licenses",
    "company_regulatory_records",
    "company_regulatory_checks",
    "company_enforcement_actions",
    "company_people",
    "company_funding_rounds",
    "company_relationships",
    "company_research_directions",
    "company_research_claims",
    "company_web_infrastructure",
    "company_games",
    "company_provider_listings",
    "company_igaming_findings",
]
DIMENSION_TABLES = ["technologies", "providers"]
INSERT_CHUNK_SIZE = 250


# ---------------------------------------------------------------------------
# Small safe conversion helpers
# ---------------------------------------------------------------------------


def _d(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _l(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    text = str(value).strip()
    return text or None


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y"}
    return bool(value)


def _bool_or_none(value: Any) -> Optional[bool]:
    if value is None:
        return None
    return _bool(value)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _str_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        if isinstance(value, str) and value.strip():
            return [value.strip()]
        return []
    result: List[str] = []
    seen = set()
    for item in value:
        text = _text(item)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _slug(value: Any) -> str:
    text = _text(value) or "unknown"
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:120] or "unknown"


def _fingerprint(*parts: Any, length: int = 24) -> str:
    payload = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:length]


def _timestamp(value: Any) -> Optional[str]:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _generated_at(report: Dict[str, Any], fallback: Optional[str] = None) -> Optional[str]:
    metadata = _d(report.get("metadata"))
    return _timestamp(metadata.get("generated_at") or report.get("generated_at") or fallback)


# ---------------------------------------------------------------------------
# Per-section row builders
# ---------------------------------------------------------------------------


def _provider_lookup(report: Dict[str, Any]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    providers = _d(_d(report.get("provider_resolution")).get("providers"))
    by_name: Dict[str, Dict[str, Any]] = {}
    by_lower: Dict[str, Dict[str, Any]] = {}
    for key, value in providers.items():
        if not isinstance(value, dict):
            continue
        enriched = {**value, "_map_key": key}
        by_name[str(key)] = enriched
        for name in (key, value.get("name"), value.get("canonical_name")):
            if name:
                by_lower.setdefault(str(name).lower(), enriched)
        for alias in _l(value.get("aliases")):
            if alias:
                by_lower.setdefault(str(alias).lower(), enriched)
    return by_name, by_lower


def _technology_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
    observed_at: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    tech_stack = _d(report.get("tech_stack"))
    detected = _str_list(tech_stack.get("detected_technologies"))
    signals = _d(tech_stack.get("signals"))
    signal_lower = {str(key).lower(): value for key, value in signals.items()}
    igaming_summary = _d(_d(report.get("igaming_stack")).get("provider_summary"))
    igaming_lower = {str(key).lower(): value for key, value in igaming_summary.items()}
    _, providers_by_name = _provider_lookup(report)
    now = _now()
    dimensions: Dict[str, Dict[str, Any]] = {}
    rows: List[Dict[str, Any]] = []
    seen = set()
    for tech_name in detected:
        slug = _slug(tech_name)
        if slug in seen:
            continue
        seen.add(slug)
        provider = providers_by_name.get(tech_name.lower(), {})
        signal_entries = signal_lower.get(tech_name.lower()) or []
        signal_entries = _l(signal_entries)
        signal_sources = sorted({
            str(item.get("source"))
            for item in signal_entries
            if isinstance(item, dict) and item.get("source")
        })
        igaming_entry = _d(igaming_lower.get(tech_name.lower()))
        categories = _str_list(igaming_entry.get("categories"))
        roles = _str_list(provider.get("roles"))
        components = [c for c in _str_list(provider.get("components")) if c != "technology_detection"]
        category = None
        for candidate in (roles[:1] + components[:1] + categories[:1]):
            if candidate:
                category = candidate
                break
        confidence = _text(provider.get("confidence") or provider.get("source_confidence")) or "medium"
        evidence_count = _int(provider.get("evidence_count"), len(signal_entries))
        if provider and evidence_count <= 0:
            evidence_count = len(signal_entries)
        display_name = tech_name
        vendor = _text(provider.get("canonical_name") or provider.get("name"))
        if vendor and vendor.lower() == display_name.lower():
            vendor = None
        review_required = _bool(provider.get("review_required")) if provider else False
        dimensions[slug] = {
            "slug": slug,
            "name": display_name,
            "category": category,
            "vendor": vendor,
            "last_seen_at": now,
        }
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "technology_slug": slug,
            "name": display_name,
            "category": category,
            "vendor": vendor,
            "confidence": confidence,
            "evidence_count": evidence_count,
            "signal_sources": signal_sources,
            "scopes": _str_list(provider.get("scopes")) or _str_list(igaming_entry.get("scopes")),
            "review_required": review_required,
            "observed_at": observed_at,
            "updated_at": now,
        })
    return list(dimensions.values()), rows


def _provider_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
    observed_at: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    providers = _d(_d(report.get("provider_resolution")).get("providers"))
    now = _now()
    dimensions: Dict[str, Dict[str, Any]] = {}
    rows: List[Dict[str, Any]] = []
    seen = set()
    for key, payload in providers.items():
        if not isinstance(payload, dict):
            continue
        name = _text(payload.get("name")) or _text(key) or "Unknown"
        provider_id = _text(payload.get("provider_id")) or f"provider_{_slug(name)}"
        slug = _slug(provider_id)
        if slug in seen:
            slug = f"{slug}-{_fingerprint(name)[:6]}"
        seen.add(slug)
        canonical_name = _text(payload.get("canonical_name"))
        kind = _text(payload.get("kind"))
        in_registry = _bool(payload.get("in_registry"))
        roles = _str_list(payload.get("roles"))
        components = _str_list(payload.get("components"))
        markets = _str_list(payload.get("markets"))
        stages = _d(payload.get("relationship_stages"))
        dimensions[slug] = {
            "slug": slug,
            "name": name,
            "canonical_name": canonical_name,
            "kind": kind,
            "in_registry": in_registry,
            "roles": roles,
            "components": components,
            "markets": markets,
            "last_seen_at": now,
        }
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "provider_slug": slug,
            "provider_id": _text(payload.get("provider_id")),
            "name": name,
            "canonical_name": canonical_name,
            "kind": kind,
            "deployment_status": _text(payload.get("deployment_status")),
            "confidence": _text(payload.get("confidence") or payload.get("source_confidence")),
            "evidence_count": _int(payload.get("evidence_count")),
            "in_registry": in_registry,
            "relationship_technical_delivery": _text(stages.get("technical_delivery")),
            "relationship_catalogue_observation": _text(stages.get("catalogue_observation")),
            "relationship_operator_disclosure": _text(stages.get("operator_disclosure")),
            "relationship_named_game_attribution": _text(stages.get("named_game_attribution")),
            "relationship_external_claim": _text(stages.get("external_claim")),
            "relationship_commercial_contract": _text(stages.get("commercial_contract")),
            "roles": roles,
            "components": components,
            "scopes": _str_list(payload.get("scopes")),
            "markets": markets,
            "sources": _str_list(payload.get("sources")),
            "evidence_states": _str_list(payload.get("evidence_states")),
            "review_required": _bool(payload.get("review_required")),
            "observed_at": observed_at,
            "updated_at": now,
        })
    return list(dimensions.values()), rows


def _entity_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
    domain: str,
) -> List[Dict[str, Any]]:
    entity_resolution = _d(report.get("entity_resolution"))
    entities = [item for item in _l(entity_resolution.get("entities")) if isinstance(item, dict)]
    primary = _d(entity_resolution.get("primary_entity"))
    if primary and not any(_bool(item.get("is_primary")) for item in entities):
        entities.insert(0, primary)
    now = _now()
    rows: List[Dict[str, Any]] = []
    seen = set()
    for item in entities:
        name = _text(item.get("name")) or _text(item.get("legal_name"))
        if not name:
            continue
        entity_id = _text(item.get("entity_id")) or f"{domain}:{_slug(name)}"
        if entity_id in seen:
            continue
        seen.add(entity_id)
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "entity_id": entity_id,
            "name": name,
            "normalized_name": _text(item.get("normalized_name")),
            "role": _text(item.get("role")),
            "is_primary": _bool(item.get("is_primary")),
            "website_operator": _bool_or_none(item.get("website_operator")),
            "jurisdictions": _str_list(item.get("jurisdictions")),
            "aliases": _str_list(item.get("aliases")),
            "registration_numbers": _str_list(item.get("registration_numbers")),
            "source_url": _text(item.get("source_url")),
            "source_confidence": _text(item.get("source_confidence")),
            "entity_match_confidence": _text(item.get("entity_match_confidence")),
            "operator_match_basis": _text(item.get("operator_match_basis")),
            "review_required": _bool(item.get("review_required")),
            "evidence_count": _int(item.get("evidence_count")),
            "updated_at": now,
        })
    return rows


def _brand_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> List[Dict[str, Any]]:
    brands = _l(_d(report.get("entity_resolution")).get("brands"))
    now = _now()
    rows = []
    seen = set()
    for item in brands:
        text = _text(item)
        if not text or text in seen:
            continue
        seen.add(text)
        match = re.match(r"^(.*?)\s*\(([^()]*)\)\s*$", text)
        brand_name = _text(match.group(1)) if match else text
        domain_hint = _text(match.group(2)) if match else None
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "brand": text,
            "brand_name": brand_name,
            "domain_hint": domain_hint,
            "updated_at": now,
        })
    return rows


def _domain_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
    domain: str,
) -> List[Dict[str, Any]]:
    values = _str_list(_d(report.get("entity_resolution")).get("domains"))
    if domain and domain not in values:
        values.append(domain)
    now = _now()
    return [
        {
            "company_id": company_id,
            "report_id": report_id,
            "domain": value.lower().strip("."),
            "is_primary": value.lower().strip(".") == domain.lower().strip("."),
            "updated_at": now,
        }
        for value in values
        if value
    ]


def _license_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    entity_resolution = _d(report.get("entity_resolution"))
    regulatory = _d(report.get("regulatory"))
    now = _now()
    combined = []
    combined.extend([item for item in _l(entity_resolution.get("licenses")) if isinstance(item, dict)])
    combined.extend([item for item in _l(entity_resolution.get("regulatory_matches")) if isinstance(item, dict)])
    combined.extend([item for item in _l(regulatory.get("records")) if isinstance(item, dict)])

    merged: Dict[str, Dict[str, Any]] = {}
    for item in combined:
        holder_name = _text(item.get("holder_name"))
        authority = _text(item.get("authority") or item.get("source_name"))
        license_number = _text(item.get("license_number"))
        license_type = _text(item.get("license_type"))
        jurisdiction = _text(item.get("jurisdiction"))
        status = _text(item.get("status"))
        source_url = _text(item.get("source_url"))
        fingerprint = _fingerprint(
            "license",
            holder_name,
            authority,
            license_number,
            license_type,
            jurisdiction,
        )
        verification_status = _text(item.get("verification_status"))
        source_type = _text(item.get("source_type"))
        official = (
            verification_status == "official_register_match"
            or source_type == "official_regulatory_register"
        )
        row = merged.get(fingerprint)
        if row is None:
            row = {
                "company_id": company_id,
                "report_id": report_id,
                "license_fingerprint": fingerprint,
                "holder_entity_id": _text(item.get("holder_entity_id")),
                "holder_name": holder_name,
                "authority": authority,
                "jurisdiction": jurisdiction,
                "license_number": license_number,
                "license_type": license_type,
                "status": status,
                "issue_date": _text(item.get("issue_date")),
                "expiry_date": _text(item.get("expiry_date")),
                "activities": _str_list(item.get("activities")),
                "source_id": _text(item.get("source_id")),
                "source_type": source_type,
                "source_url": source_url,
                "evidence_state": _text(item.get("evidence_state")),
                "verification_status": verification_status,
                "official_match": official,
                "source_confidence": _text(item.get("source_confidence")),
                "entity_match_confidence": _text(item.get("entity_match_confidence")),
                "review_required": _bool(item.get("review_required")),
                "details": _text(item.get("details")),
                "updated_at": now,
            }
            merged[fingerprint] = row
        else:
            row["official_match"] = bool(row["official_match"] or official)
            for key in ("holder_entity_id", "source_id", "source_url", "issue_date", "expiry_date", "details"):
                if not row.get(key):
                    row[key] = _text(item.get(key))
            row["activities"] = sorted(set(row.get("activities") or []) | set(_str_list(item.get("activities"))))
            if not row.get("verification_status") and verification_status:
                row["verification_status"] = verification_status
    license_rows = list(merged.values())

    regulatory_rows: List[Dict[str, Any]] = []
    seen_reg = set()
    for item in _l(regulatory.get("records")):
        if not isinstance(item, dict):
            continue
        fingerprint = _fingerprint(
            "reg",
            item.get("source_id"),
            item.get("holder_name"),
            item.get("license_number"),
            item.get("license_type"),
            item.get("jurisdiction"),
            item.get("status"),
        )
        if fingerprint in seen_reg:
            continue
        seen_reg.add(fingerprint)
        regulatory_rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "record_fingerprint": fingerprint,
            "source_id": _text(item.get("source_id")),
            "source_name": _text(item.get("source_name")),
            "jurisdiction": _text(item.get("jurisdiction")),
            "holder_name": _text(item.get("holder_name")),
            "holder_entity_id": _text(item.get("holder_entity_id")),
            "license_number": _text(item.get("license_number")),
            "license_type": _text(item.get("license_type")),
            "status": _text(item.get("status")),
            "activities": _str_list(item.get("activities")),
            "domains": _str_list(item.get("domains")),
            "brand_names": _str_list(item.get("brand_names")),
            "issue_date": _text(item.get("issue_date")),
            "expiry_date": _text(item.get("expiry_date")),
            "source_url": _text(item.get("source_url")),
            "evidence_state": _text(item.get("evidence_state")),
            "verification_status": _text(item.get("verification_status")),
            "entity_match_basis": _text(item.get("entity_match_basis")),
            "entity_match_confidence": _text(item.get("entity_match_confidence")),
            "source_confidence": _text(item.get("source_confidence")),
            "review_required": _bool(item.get("review_required")),
            "collected_at": _timestamp(item.get("observed_at") or item.get("collected_at")),
            "updated_at": now,
        })
    return license_rows, regulatory_rows


def _regulatory_check_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> List[Dict[str, Any]]:
    regulatory_plan = _d(report.get("regulatory_plan"))
    regulatory = _d(report.get("regulatory"))
    combined: Dict[str, Dict[str, Any]] = {}
    for source in (
        _l(regulatory_plan.get("inquiries")) + _l(regulatory.get("inquiries"))
    ):
        if not isinstance(source, dict):
            continue
        source_id = _text(source.get("source_id"))
        if not source_id:
            continue
        combined[source_id] = source
    now = _now()
    rows = []
    for source_id, item in combined.items():
        auth = _d(item.get("source_authenticity"))
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "source_id": source_id,
            "source_name": _text(item.get("source_name")),
            "jurisdiction": _text(item.get("jurisdiction")),
            "status": _text(item.get("status")),
            "reason": _text(item.get("reason")),
            "source_url": _text(item.get("source_url")),
            "source_authenticity_status": _text(auth.get("status")),
            "source_verified": _bool_or_none(auth.get("verified")),
            "updated_at": now,
        })
    return rows


def _enforcement_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> List[Dict[str, Any]]:
    actions = _l(_d(report.get("entity_resolution")).get("enforcement_actions"))
    now = _now()
    rows = []
    seen = set()
    for item in actions:
        if not isinstance(item, dict):
            continue
        fingerprint = _fingerprint(
            "enforcement",
            item.get("authority"),
            item.get("holder_name"),
            item.get("date"),
            item.get("action_type"),
            item.get("summary"),
        )
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "action_fingerprint": fingerprint,
            "holder_name": _text(item.get("holder_name")),
            "authority": _text(item.get("authority")),
            "action_type": _text(item.get("action_type")),
            "action_date": _text(item.get("date")),
            "amount": _text(item.get("amount")),
            "status": _text(item.get("status")),
            "findings": _text(item.get("findings")),
            "summary": _text(item.get("summary")),
            "source_url": _text(item.get("source_url")),
            "source_type": _text(item.get("source_type")),
            "attributed_to": _str_list(item.get("attributed_to")),
            "evidence_state": _text(item.get("evidence_state")),
            "verification_status": _text(item.get("verification_status")),
            "source_confidence": _text(item.get("source_confidence")),
            "review_required": _bool(item.get("review_required")),
            "updated_at": now,
        })
    return rows


def _people_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> List[Dict[str, Any]]:
    people = _l(_d(report.get("entity_resolution")).get("people"))
    now = _now()
    rows = []
    seen = set()
    for item in people:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"))
        if not name:
            continue
        person_id = _text(item.get("person_id")) or _fingerprint(
            "person", item.get("entity_id"), name, item.get("role")
        )
        if person_id in seen:
            continue
        seen.add(person_id)
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "person_id": person_id,
            "entity_id": _text(item.get("entity_id")),
            "name": name,
            "role": _text(item.get("role")),
            "status": _text(item.get("status")),
            "details": _text(item.get("details")),
            "is_current": _bool_or_none(item.get("is_current")),
            "decision_maker_candidate": _bool_or_none(item.get("decision_maker_candidate")),
            "linkedin_url": _text(item.get("linkedin_url")),
            "source_url": _text(item.get("source_url")),
            "source_type": _text(item.get("source_type")),
            "evidence_state": _text(item.get("evidence_state")),
            "verification_status": _text(item.get("verification_status")),
            "source_confidence": _text(item.get("source_confidence")),
            "entity_match_confidence": _text(item.get("entity_match_confidence")),
            "review_required": _bool(item.get("review_required")),
            "last_verified_at": _timestamp(item.get("last_verified_at")),
            "updated_at": now,
        })
    return rows


def _funding_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> List[Dict[str, Any]]:
    funding = _d(_d(report.get("entity_resolution")).get("funding"))
    rounds = _l(funding.get("funding_rounds"))
    now = _now()
    rows = []
    seen = set()
    for item in rounds:
        if not isinstance(item, dict):
            continue
        fingerprint = _fingerprint(
            "funding", item.get("round"), item.get("date"), item.get("amount"), item.get("source_url")
        )
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "round_fingerprint": fingerprint,
            "round_name": _text(item.get("round") or item.get("round_name")),
            "amount": _text(item.get("amount")),
            "announced_date": _text(item.get("date") or item.get("announced_date")),
            "details": _text(item.get("details")),
            "investors": _str_list(item.get("investors")),
            "source_url": _text(item.get("source_url")),
            "evidence_state": _text(item.get("evidence_state")),
            "verification_status": _text(item.get("verification_status")),
            "review_required": _bool(item.get("review_required")),
            "updated_at": now,
        })
    return rows


def _relationship_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> List[Dict[str, Any]]:
    relationships = _l(_d(report.get("entity_resolution")).get("relationships"))
    now = _now()
    rows = []
    seen = set()
    for item in relationships:
        if not isinstance(item, dict):
            continue
        fingerprint = _fingerprint(
            "relationship",
            item.get("source_entity_id"),
            item.get("target"),
            item.get("type"),
            item.get("market_scope"),
            item.get("source_url"),
        )
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "relationship_fingerprint": fingerprint,
            "source_entity_id": _text(item.get("source_entity_id")),
            "target": _text(item.get("target")),
            "relation_type": _text(item.get("type") or item.get("relation_type")),
            "market_scope": _text(item.get("market_scope")),
            "source_url": _text(item.get("source_url")),
            "source_type": _text(item.get("source_type")),
            "evidence_ref": _text(item.get("evidence_ref")),
            "matching_rule": _text(item.get("matching_rule")),
            "evidence_state": _text(item.get("evidence_state")),
            "verification_status": _text(item.get("verification_status")),
            "source_confidence": _text(item.get("source_confidence")),
            "entity_match_confidence": _text(item.get("entity_match_confidence")),
            "review_required": _bool(item.get("review_required")),
            "updated_at": now,
        })
    return rows


def _research_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    directions = _d(_d(report.get("exa_research")).get("directions"))
    now = _now()
    direction_rows = []
    claim_rows = []
    seen_claims = set()
    for direction, payload in directions.items():
        if not isinstance(payload, dict):
            continue
        direction_text = _text(payload.get("direction")) or _text(direction) or "unknown"
        direction_rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "direction": direction_text,
            "label": _text(payload.get("label")),
            "status": _text(payload.get("status")),
            "reason": _text(payload.get("reason")),
            "result_count": _int(payload.get("result_count")),
            "source_count": _int(payload.get("source_count")),
            "cost_dollars": _float(payload.get("cost_dollars")),
            "search_time_ms": _int(payload.get("search_time_ms"), 0) if payload.get("search_time_ms") is not None else None,
            "review_required": _bool(payload.get("review_required")),
            "updated_at": now,
        })
        for claim in _l(payload.get("claims")):
            if not isinstance(claim, dict):
                continue
            field = _text(claim.get("field")) or "unknown"
            value = _text(claim.get("value"))
            fingerprint = _fingerprint("claim", direction_text, field, value)
            if (direction_text, fingerprint) in seen_claims:
                continue
            seen_claims.add((direction_text, fingerprint))
            claim_rows.append({
                "company_id": company_id,
                "report_id": report_id,
                "direction": direction_text,
                "field": field,
                "claim_fingerprint": fingerprint,
                "value": value,
                "confidence": _text(claim.get("confidence")),
                "evidence_state": _text(claim.get("evidence_state")),
                "review_required": _bool(claim.get("review_required")),
                "citations": _json_safe(_l(claim.get("citations"))),
                "updated_at": now,
            })
    return direction_rows, claim_rows


def _json_ld_types(value: Any) -> List[str]:
    types: List[str] = []
    if isinstance(value, dict):
        raw = value.get("@type")
        if isinstance(raw, str):
            types.append(raw)
        elif isinstance(raw, list):
            types.extend(str(item) for item in raw if item)
        for child in value.values():
            if isinstance(child, (dict, list)):
                types.extend(_json_ld_types(child))
    elif isinstance(value, list):
        for child in value:
            types.extend(_json_ld_types(child))
    return sorted(set(item for item in types if item))


def _web_infrastructure_row(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> Dict[str, Any]:
    seo = _d(report.get("seo_content"))
    meta = _d(seo.get("meta"))
    og = _d(seo.get("og_tags"))
    headings = _d(seo.get("headings"))
    dns = _d(report.get("dns_infra"))
    infra = _d(dns.get("infra"))
    tls = _d(infra.get("tls"))
    issuer = _d(tls.get("issuer"))
    now = _now()
    return {
        "company_id": company_id,
        "report_id": report_id,
        "page_title": _text(seo.get("page_title")),
        "meta_description": _text(meta.get("description")),
        "og_title": _text(og.get("og:title") or og.get("title")),
        "og_description": _text(og.get("og:description") or og.get("description")),
        "h1": _str_list(headings.get("h1")),
        "h2": _str_list(headings.get("h2")),
        "json_ld_types": _json_ld_types(seo.get("json_ld")),
        "has_a": _bool_or_none(infra.get("has_a")),
        "has_aaaa": _bool_or_none(infra.get("has_aaaa")),
        "has_ns": _bool_or_none(infra.get("has_ns")),
        "has_tls": _bool_or_none(infra.get("has_tls")),
        "has_spf": _bool_or_none(infra.get("has_spf")),
        "has_dmarc": _bool_or_none(infra.get("has_dmarc")),
        "has_mail_exchange": _bool_or_none(infra.get("has_mail_exchange")),
        "dns_providers": _str_list(infra.get("dns_providers")),
        "edge_providers": _str_list(infra.get("edge_providers")),
        "mail_providers": _str_list(infra.get("mail_providers")),
        "nameservers": _str_list(infra.get("nameservers")),
        "ip_addresses": _str_list(infra.get("ip_addresses")),
        "mail_exchanges": _str_list(infra.get("mail_exchanges")),
        "tls_issuer_organization": _text(issuer.get("organizationName")),
        "tls_issuer_common_name": _text(issuer.get("commonName")),
        "tls_protocol": _text(tls.get("protocol")),
        "tls_cipher": _text(tls.get("cipher")),
        "tls_not_before": _timestamp(tls.get("not_before")),
        "tls_not_after": _timestamp(tls.get("not_after")),
        "tls_days_until_expiry": (
            _int(tls.get("days_until_expiry")) if tls.get("days_until_expiry") is not None else None
        ),
        "updated_at": now,
    }


def _game_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> List[Dict[str, Any]]:
    cards = _l(_d(report.get("contextual_evidence")).get("game_cards"))
    now = _now()
    rows = []
    seen = set()
    for item in cards:
        if not isinstance(item, dict):
            continue
        fingerprint = _fingerprint(
            "game",
            item.get("title"),
            item.get("game_id"),
            item.get("provider"),
            item.get("provider_code"),
            item.get("scope"),
            item.get("page_url"),
        )
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "game_fingerprint": fingerprint,
            "title": _text(item.get("title")),
            "canonical_title": _text(item.get("canonical_title")),
            "game_id": _text(item.get("game_id")),
            "canonical_game_id": _text(item.get("canonical_game_id")),
            "provider": _text(item.get("provider") or item.get("registry_provider")),
            "provider_code": _text(item.get("provider_code")),
            "scope": _text(item.get("scope")),
            "market_scope": _text(item.get("market_scope")),
            "page_url": _text(item.get("page_url")),
            "launch_path": _text(item.get("launch_path")),
            "artwork_file": _text(item.get("artwork_file")),
            "confidence": _text(item.get("confidence") or item.get("source_confidence")),
            "in_registry": _bool_or_none(item.get("in_registry")),
            "review_required": _bool(item.get("review_required")),
            "evidence_state": _text(item.get("evidence_state")),
            "match_basis": _text(item.get("match_basis") or item.get("matching_rule")),
            "updated_at": now,
        })
    return rows


def _provider_listing_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> List[Dict[str, Any]]:
    listings = _l(_d(report.get("contextual_evidence")).get("provider_listings"))
    now = _now()
    rows = []
    seen = set()
    for item in listings:
        if not isinstance(item, dict):
            continue
        fingerprint = _fingerprint(
            "listing",
            item.get("provider"),
            item.get("label"),
            item.get("scope"),
            item.get("listing_type"),
            item.get("page_url"),
            item.get("link_path"),
        )
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "listing_fingerprint": fingerprint,
            "provider": _text(item.get("registry_provider") or item.get("provider")),
            "label": _text(item.get("label") or item.get("provider_label")),
            "scope": _text(item.get("scope")),
            "listing_type": _text(item.get("listing_type")),
            "context": _text(item.get("context")),
            "page_url": _text(item.get("page_url")),
            "link_host": _text(item.get("link_host")),
            "link_path": _text(item.get("link_path")),
            "confidence": _text(item.get("confidence") or item.get("source_confidence")),
            "in_registry": _bool_or_none(item.get("in_registry")),
            "review_required": _bool(item.get("review_required")),
            "evidence_state": _text(item.get("evidence_state")),
            "matching_rule": _text(item.get("matching_rule")),
            "updated_at": now,
        })
    return rows


def _igaming_finding_rows(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
) -> List[Dict[str, Any]]:
    findings = _l(_d(report.get("igaming_stack")).get("findings"))
    now = _now()
    rows = []
    seen = set()
    for item in findings:
        if not isinstance(item, dict):
            continue
        rules = sorted({
            str(signal.get("rule"))
            for signal in _l(item.get("signals"))
            if isinstance(signal, dict) and signal.get("rule")
        })
        rule_text = ",".join(rules) or None
        fingerprint = _fingerprint(
            "finding",
            item.get("provider"),
            item.get("component"),
            item.get("category"),
            item.get("state"),
            item.get("scope"),
            item.get("capture_id"),
            rule_text,
        )
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        rows.append({
            "company_id": company_id,
            "report_id": report_id,
            "finding_fingerprint": fingerprint,
            "provider": _text(item.get("provider")),
            "component": _text(item.get("component")),
            "category": _text(item.get("category")),
            "state": _text(item.get("state")),
            "scope": _text(item.get("scope")),
            "rule": rule_text,
            "capture_id": _text(item.get("capture_id")),
            "review_required": _bool(item.get("review_required")),
            "updated_at": now,
        })
    return rows


# ---------------------------------------------------------------------------
# Full payload builder
# ---------------------------------------------------------------------------


def build_normalized_payload(
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
    *,
    domain: Optional[str] = None,
    company_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Build all normalized table rows for one report snapshot."""
    if not isinstance(report, dict):
        raise ValueError("report must be a JSON object")
    resolved_domain = str(domain or report.get("domain") or "").strip().lower().rstrip(".")
    if not resolved_domain:
        raise ValueError("report is missing domain")
    observed_at = _generated_at(report)
    tech_dimensions, tech_rows = _technology_rows(report, company_id, report_id, observed_at)
    provider_dimensions, provider_rows = _provider_rows(report, company_id, report_id, observed_at)
    license_rows, regulatory_rows = _license_rows(report, company_id, report_id)
    direction_rows, claim_rows = _research_rows(report, company_id, report_id)

    tables: Dict[str, List[Dict[str, Any]]] = {
        "technologies": tech_dimensions,
        "providers": provider_dimensions,
        "company_technologies": tech_rows,
        "company_providers": provider_rows,
        "company_entities": _entity_rows(report, company_id, report_id, resolved_domain),
        "company_brands": _brand_rows(report, company_id, report_id),
        "company_domains": _domain_rows(report, company_id, report_id, resolved_domain),
        "company_licenses": license_rows,
        "company_regulatory_records": regulatory_rows,
        "company_regulatory_checks": _regulatory_check_rows(report, company_id, report_id),
        "company_enforcement_actions": _enforcement_rows(report, company_id, report_id),
        "company_people": _people_rows(report, company_id, report_id),
        "company_funding_rounds": _funding_rows(report, company_id, report_id),
        "company_relationships": _relationship_rows(report, company_id, report_id),
        "company_research_directions": direction_rows,
        "company_research_claims": claim_rows,
        "company_web_infrastructure": [_web_infrastructure_row(report, company_id, report_id)],
        "company_games": _game_rows(report, company_id, report_id),
        "company_provider_listings": _provider_listing_rows(report, company_id, report_id),
        "company_igaming_findings": _igaming_finding_rows(report, company_id, report_id),
    }
    overview = build_company_overview_payload(
        report,
        company_id=company_id,
        report_id=report_id,
        domain=resolved_domain,
        company_name=company_name,
        counts={
            "detected_technology_count": len(tech_rows),
            "provider_count": len(provider_rows),
            "official_license_count": sum(1 for row in license_rows if row.get("official_match")),
        },
        observed_at=observed_at,
    )
    return {"tables": tables, "company_overview": overview}


def build_company_overview_payload(
    report: Dict[str, Any],
    *,
    company_id: str,
    report_id: Optional[str],
    domain: str,
    company_name: Optional[str] = None,
    counts: Optional[Dict[str, int]] = None,
    observed_at: Optional[str] = None,
) -> Dict[str, Any]:
    entity_resolution = _d(report.get("entity_resolution"))
    primary = _d(entity_resolution.get("primary_entity"))
    coverage = _d(report.get("coverage"))
    readiness = _d(report.get("readiness"))
    exa = _d(report.get("exa_research"))
    ai = _d(report.get("ai_analysis"))
    counts = counts or {}
    jurisdictions = _str_list(primary.get("jurisdictions"))
    if not jurisdictions:
        for entity in _l(entity_resolution.get("entities")):
            if isinstance(entity, dict):
                jurisdictions.extend(_str_list(entity.get("jurisdictions")))
        jurisdictions = sorted(set(jurisdictions))
    resolved_name = (
        _text(company_name)
        or _text(entity_resolution.get("company_name"))
        or _text(primary.get("name"))
        or domain
    )
    return {
        "id": company_id,
        "domain": domain,
        "company_name": resolved_name,
        "website_url": f"https://{domain}",
        "primary_entity": _text(primary.get("name")),
        "primary_entity_id": _text(primary.get("entity_id")),
        "primary_entity_role": _text(primary.get("role")),
        "operator_match_basis": _text(primary.get("operator_match_basis")),
        "website_operator": _bool_or_none(primary.get("website_operator")),
        "jurisdictions": jurisdictions,
        "source_confidence": _text(primary.get("source_confidence")),
        "entity_match_confidence": _text(primary.get("entity_match_confidence")),
        "coverage_status": _text(coverage.get("status")),
        "coverage_ratio": _float(coverage.get("substantive_page_coverage")),
        "substantive_pages_completed": _int(coverage.get("substantive_pages_completed")),
        "substantive_pages_total": _int(coverage.get("substantive_pages_total")),
        "partial_captures": _int(coverage.get("partial_captures")),
        "restricted_captures": _int(coverage.get("restricted_captures")),
        "incomplete_captures": _int(coverage.get("incomplete_captures")),
        "readiness_status": _text(readiness.get("status")),
        "readiness_ready": _bool_or_none(readiness.get("ready")),
        "readiness_reasons": _str_list(readiness.get("reasons")),
        "detected_technology_count": _int(counts.get("detected_technology_count"), 0),
        "provider_count": _int(counts.get("provider_count"), 0),
        "official_license_count": _int(counts.get("official_license_count"), 0),
        "review_required": _bool(
            entity_resolution.get("review_required")
            or _d(report.get("provider_resolution")).get("review_required")
            or _d(report.get("regulatory")).get("review_required")
        ),
        "exa_status": _text(exa.get("status")),
        "ai_status": _text(ai.get("status")),
        "latest_report_id": report_id,
        "latest_report_generated_at": observed_at,
        "updated_at": _now(),
    }


# ---------------------------------------------------------------------------
# Supabase sync
# ---------------------------------------------------------------------------


def _response_data(response: Any) -> List[Dict[str, Any]]:
    data = getattr(response, "data", None)
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        return [data]
    return []


def _chunks(rows: List[Dict[str, Any]], size: int = INSERT_CHUNK_SIZE) -> Iterable[List[Dict[str, Any]]]:
    for index in range(0, len(rows), size):
        yield rows[index : index + size]


def sync_normalized_report(
    client: Any,
    report: Dict[str, Any],
    company_id: str,
    report_id: Optional[str],
    *,
    domain: Optional[str] = None,
    company_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Replace latest normalized rows for one company from a report snapshot."""
    try:
        payload = build_normalized_payload(
            report,
            company_id,
            report_id,
            domain=domain,
            company_name=company_name,
        )
    except ValueError as exc:
        return {"status": "error", "reason": "invalid_report", "error": str(exc)}

    tables = payload["tables"]
    summary: Dict[str, Any] = {
        "status": "synced",
        "version": NORMALIZATION_VERSION,
        "tables": {table: len(rows) for table, rows in tables.items()},
        "errors": [],
    }
    try:
        for dimension in DIMENSION_TABLES:
            rows = tables.get(dimension) or []
            if rows:
                for chunk in _chunks(rows):
                    client.table(dimension).upsert(chunk, on_conflict="slug").execute()
        for table in CHILD_TABLES:
            rows = tables.get(table) or []
            client.table(table).delete().eq("company_id", company_id).execute()
            if rows:
                for chunk in _chunks(rows):
                    client.table(table).insert(chunk).execute()
        overview = payload["company_overview"]
        overview.pop("id", None)
        client.table("companies").update(overview).eq("id", company_id).execute()
        if report_id:
            client.table("company_reports").update({
                "normalized_at": overview.get("updated_at"),
                "normalization_version": NORMALIZATION_VERSION,
            }).eq("id", report_id).execute()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Normalized sync failed for company %s", company_id)
        summary["status"] = "error"
        summary["error"] = f"{type(exc).__name__}: {exc}"
        summary["errors"].append(summary["error"])
    return summary


def _latest_rows_by_domain(rows: List[Dict[str, Any]], domain: Optional[str] = None) -> List[Dict[str, Any]]:
    latest: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        row_domain = str(row.get("domain") or "")
        if domain and row_domain != domain:
            continue
        generated = str(row.get("generated_at") or "")
        current = latest.get(row_domain)
        if current is None or generated >= str(current.get("generated_at") or ""):
            latest[row_domain] = row
    return sorted(latest.values(), key=lambda item: str(item.get("domain") or ""))


def backfill_normalized_reports(
    *,
    client: Any = None,
    domain: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Populate normalized tables from latest ``company_reports`` rows."""
    if client is None:
        from Intelligence.supabase_store import get_supabase_client

        url, key = (os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_PUBLISHABLE_KEY", ""))
        if not url or not key:
            from Intelligence.supabase_store import get_supabase_credentials

            url, key = get_supabase_credentials()
        if not url or not key:
            return {
                "schema": NORMALIZATION_VERSION,
                "status": "skipped",
                "reason": "missing_config",
            }
        client = get_supabase_client()

    rows: List[Dict[str, Any]] = []
    start = 0
    while True:
        query = client.table("company_reports").select(
            "id,company_id,domain,generated_at,report"
        ).range(start, start + 499)
        if domain:
            query = query.eq("domain", domain.strip().lower())
        response = query.execute()
        batch = _response_data(response)
        rows.extend(batch)
        if len(batch) < 500:
            break
        start += 500
    latest_rows = _latest_rows_by_domain(rows, domain.strip().lower() if domain else None)

    company_names: Dict[str, str] = {}
    try:
        companies = _response_data(client.table("companies").select("id,company_name").execute())
        company_names = {str(row.get("id")): row.get("company_name") for row in companies}
    except Exception:  # noqa: BLE001
        company_names = {}

    results = []
    counts = {"processed": 0, "synced": 0, "error": 0, "skipped": 0}
    for row in latest_rows:
        report = row.get("report")
        company_id = row.get("company_id")
        report_id = row.get("id")
        record = {
            "domain": row.get("domain"),
            "report_id": report_id,
            "company_id": company_id,
        }
        if not isinstance(report, dict) or not company_id:
            counts["skipped"] += 1
            record["status"] = "skipped"
            record["reason"] = "missing_report_or_company"
            results.append(record)
            continue
        if dry_run:
            payload = build_normalized_payload(
                report,
                str(company_id),
                str(report_id) if report_id else None,
                domain=row.get("domain"),
                company_name=company_names.get(str(company_id)),
            )
            counts["processed"] += 1
            counts["synced"] += 1
            record.update({
                "status": "dry_run",
                "tables": {table: len(rows) for table, rows in payload["tables"].items()},
            })
            results.append(record)
            continue
        result = sync_normalized_report(
            client,
            report,
            str(company_id),
            str(report_id) if report_id else None,
            domain=row.get("domain"),
            company_name=company_names.get(str(company_id)),
        )
        counts["processed"] += 1
        if result.get("status") == "synced":
            counts["synced"] += 1
        else:
            counts["error"] += 1
        record.update(result)
        results.append(record)

    return {
        "schema": NORMALIZATION_VERSION,
        "status": "completed" if counts["error"] == 0 else "partial",
        "dry_run": dry_run,
        "total": len(latest_rows),
        **counts,
        "results": results,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Populate normalized relational company intelligence tables in Supabase"
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Normalize the latest stored report for every domain",
    )
    parser.add_argument("--domain", default=None, help="Limit backfill to one domain")
    parser.add_argument("--dry-run", action="store_true", help="Build/count rows without writing")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.backfill:
        parser.error("provide --backfill")
        return 2
    result = backfill_normalized_reports(domain=args.domain, dry_run=args.dry_run)
    import sys

    print(json.dumps(result, indent=2, default=str), file=sys.stdout if result.get("status") != "skipped" else sys.stderr)
    return 0 if result.get("status") in {"completed", "skipped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
