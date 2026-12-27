"""Offline regulatory analyzer.

Reads the normalized public-register artifact written by
``Intelligence/runners/regulatory_runner.py`` and emits reviewable licence
records.  It never calls a regulator during analysis.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from Intelligence.evidence import dedupe_evidence, make_evidence, summarize_evidence
from Intelligence.regulatory.base import REGULATORY_ANALYZER_SCHEMA
from Intelligence.regulatory.routing import STATUS_VOCABULARY, source_authenticity

LIMITATIONS = [
    "Regulatory records are snapshots of official public registers at collection time; re-check the register before making decisions.",
    "A register listing does not itself establish ownership of a brand or domain unless the register publishes that link.",
    "Official registers differ in scope and freshness; absence from a register is not proof of unlicensed activity.",
]


def _truncate(value: Any, limit: int = 300) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[: limit - 3] + "..."
    return value


def _normalize_record(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "source_id": _truncate(str(row.get("source_id") or ""), 80),
        "source_name": _truncate(str(row.get("source_name") or ""), 160),
        "jurisdiction": _truncate(str(row.get("jurisdiction") or ""), 120),
        "holder_name": _truncate(str(row.get("holder_name") or ""), 240),
        "license_number": _truncate(row.get("license_number"), 160),
        "license_type": _truncate(str(row.get("license_type") or ""), 240),
        "activities": [
            _truncate(str(item), 120)
            for item in (row.get("activities") or [])[:25]
            if str(item or "").strip()
        ],
        "status": _truncate(str(row.get("status") or ""), 120),
        "domains": [
            _truncate(str(item), 200)
            for item in (row.get("domains") or [])[:100]
            if str(item or "").strip()
        ],
        "brand_names": [
            _truncate(str(item), 160)
            for item in (row.get("brand_names") or [])[:50]
            if str(item or "").strip()
        ],
        "issue_date": row.get("issue_date"),
        "expiry_date": row.get("expiry_date"),
        "source_url": _truncate(str(row.get("source_url") or ""), 500),
        "observed_at": row.get("observed_at"),
        "evidence_state": "regulatory_verification",
        "verification_status": str(row.get("verification_status") or "official_register_match"),
        "source_confidence": "high",
        "entity_match_confidence": str(row.get("entity_match_confidence") or "low"),
        "entity_match_basis": str(row.get("entity_match_basis") or "unmatched"),
        "source_authenticity": source_authenticity(row.get("source_id"), row.get("source_url")),
        "review_required": bool(row.get("review_required", False)),
        "metadata": row.get("metadata") if isinstance(row.get("metadata"), dict) else {},
    }


def _certificate_matches(domain, directory):
    """Require both a reviewed domain certificate and an exact register identity."""
    catalog = Path(__file__).resolve().parents[1] / "regulatory" / "reviewed_certificates.json"
    certificates = [item for item in json.loads(catalog.read_text())
                    if item["domain"] == domain.removeprefix("www.")]
    if not certificates:
        return []
    try:
        index = json.loads((directory / "latest.json").read_text())["files"]["index_json"]
        holders = json.loads((directory / index).read_text())["licensees"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    matches = []
    for cert in certificates:
        for holder in holders:
            for row in holder.get("licences", []):
                if (row.get("licence_number") != cert["license_number"]
                        or row.get("company_registration_number") != cert["company_id"]
                        or row.get("licensee_name", "").casefold() != cert["holder_name"].casefold()):
                    continue
                matches.append(dict(
                    source_id="curacao_cga", source_name="Curaçao Gaming Authority",
                    jurisdiction="Curaçao", domains=[cert["domain"]], source_url=cert["source_url"],
                    holder_name=cert["holder_name"], license_number=cert["license_number"],
                    license_type=row.get("company_type"), status=row.get("status"),
                    observed_at=cert["reviewed"], entity_match_confidence="high",
                    entity_match_basis="domain_certificate_and_register_identity",
                    metadata={**cert, "register_index": index}, review_required=True,
                ))
    return matches


def analyze(raw_dir: Path) -> Dict[str, Any]:
    raw_dir = Path(raw_dir)
    domain = raw_dir.parent.name.lower().rstrip(".")
    base = {
        "schema": REGULATORY_ANALYZER_SCHEMA,
        "domain": domain,
        "status": "not_collected",
        "reason": "no_regulatory_artifact",
        "source_results": [],
        "records": [],
        "plan": None,
        "inquiries": [],
        "claimed_licences": [],
        "reconciliation": {
            "schema": "regulatory_reconciliation/1",
            "status_vocabulary": list(STATUS_VOCABULARY),
            "status_counts": {},
            "statuses": [],
            "source_authenticity": [],
        },
        "summary": {
            "record_count": 0,
            "by_jurisdiction": {},
            "by_status": {},
            "by_source": {},
            "sources_completed": 0,
            "sources_unavailable": 0,
            "source_authenticity_verified": 0,
            "status_counts": {},
        },
        "warnings": [],
        "limitations": list(LIMITATIONS),
        "evidence_summary": summarize_evidence([]),
        "evidence_ledger": [],
        "review_required": False,
    }
    path = raw_dir / f"regulatory_{domain}.json"
    directory = raw_dir.parent.parent / "regulatory" / "curacao"
    if not directory.exists():
        directory = Path(__file__).resolve().parents[2] / "data/regulatory/curacao"
    matches = _certificate_matches(domain, directory)
    if not path.is_file() and not matches:
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except Exception:  # noqa: BLE001 - never echo raw content
        base["status"] = "error"
        base["reason"] = "invalid_regulatory_artifact"
        base["warnings"] = ["regulatory_raw_artifact_invalid"]
        return base
    if not isinstance(raw, dict):
        base["status"] = "error"
        base["reason"] = "invalid_regulatory_artifact"
        base["warnings"] = ["regulatory_raw_artifact_invalid"]
        return base

    raw_records = raw.get("records") if isinstance(raw.get("records"), list) else []
    for match in matches:
        if any(isinstance(row, dict) and row.get("source_id") == "curacao_cga"
               and row.get("license_number") == match["license_number"] for row in raw_records):
            continue
        raw_records.append(match)
        raw["warnings"] = (raw.get("warnings") or []) + ["cga_certificate_current_status_requires_review"]
        # Keep the original collection outcome alongside the offline match.
        attempts = raw.get("source_results") or []
        prior = [row for row in attempts if isinstance(row, dict) and row.get("source_id") == match["source_id"]]
        match["metadata"]["prior_collection_statuses"] = [row.get("status") for row in prior]
        raw["source_results"] = [row for row in attempts if row not in prior] + [
            {**match, "status": "completed", "reason": "reviewed_certificate_and_register", "record_count": 1}]
    records: List[Dict[str, Any]] = []
    evidence_records: List[Dict[str, Any]] = []
    for row in raw_records[:500]:
        if not isinstance(row, dict):
            continue
        record = _normalize_record(row)
        records.append(record)
        evidence_records.append(make_evidence(
            entity_id=str(row.get("holder_entity_id") or ""),
            claim_type="regulatory_license",
            claim_value={
                "source": record["source_id"],
                "authority": record["source_name"],
                "holder": record["holder_name"],
                "license_number": record["license_number"],
                "status": record["status"],
                "jurisdiction": record["jurisdiction"],
                "domains": record["domains"][:10],
            },
            source_url=record["source_url"],
            source_type="official_regulatory_register",
            observed_at=record.get("observed_at") or raw.get("collected_at"),
            market_scope=record["jurisdiction"] or "global",
            evidence_state="regulatory_verification",
            verification_status=record["verification_status"],
            matching_rule=f"regulatory:{record['source_id']}",
            confidence="high" if record["entity_match_confidence"] == "high" else "medium" if record["entity_match_confidence"] == "medium" else "low",
            source_confidence="high",
            entity_match_confidence=record["entity_match_confidence"],
            review_required=record["review_required"],
        ))

    source_results = []
    for item in raw.get("source_results") or []:
        if isinstance(item, dict):
            source_results.append({
                "source_id": item.get("source_id"),
                "source_name": item.get("source_name"),
                "jurisdiction": item.get("jurisdiction"),
                "source_url": item.get("source_url"),
                "status": item.get("status"),
                "reason": item.get("reason"),
                "record_count": item.get("record_count", 0),
                "warnings": list(item.get("warnings") or [])[:10],
                "source_authenticity": source_authenticity(item.get("source_id"), item.get("source_url")),
            })
    reconciliation = raw.get("reconciliation") if isinstance(raw.get("reconciliation"), dict) else {}
    inquiries = [row for row in (raw.get("inquiries") or []) if isinstance(row, dict)][:50]
    plan = raw.get("plan") if isinstance(raw.get("plan"), dict) else None
    claimed_licences = [row for row in (raw.get("claimed_licences") or []) if isinstance(row, dict)][:50]
    status_counts = reconciliation.get("status_counts") if isinstance(reconciliation.get("status_counts"), dict) else {}
    if not status_counts:
        status_counts = {}
        for row in reconciliation.get("statuses") or []:
            if isinstance(row, dict) and row.get("status"):
                key = str(row["status"])
                status_counts[key] = status_counts.get(key, 0) + 1
    warnings = sorted({
        str(item)
        for item in (raw.get("warnings") or [])
        if isinstance(item, str) and item
    })
    for result in source_results:
        warnings.extend(result.get("warnings") or [])
    warnings = sorted(set(warnings))

    by_jurisdiction: Dict[str, int] = {}
    by_status: Dict[str, int] = {}
    by_source: Dict[str, int] = {}
    for record in records:
        for target, key in (
            (by_jurisdiction, record["jurisdiction"] or "unknown"),
            (by_status, (record["status"] or "unknown").casefold()),
            (by_source, record["source_id"] or "unknown"),
        ):
            target[key] = target.get(key, 0) + 1

    status = "collected" if records else "no_match"
    if not records and source_results and all(
        item.get("status") in {"unavailable", "error", "skipped"} for item in source_results
    ):
        status = "unavailable"
    evidence_records = dedupe_evidence(evidence_records)
    base.update({
        "status": status,
        "reason": raw.get("reason"),
        "collected_at": raw.get("collected_at"),
        "source_results": source_results,
        "records": records,
        "plan": plan,
        "inquiries": inquiries,
        "claimed_licences": claimed_licences,
        "reconciliation": {
            "schema": reconciliation.get("schema") or "regulatory_reconciliation/1",
            "status_vocabulary": reconciliation.get("status_vocabulary") or list(STATUS_VOCABULARY),
            "status_counts": dict(sorted(status_counts.items())),
            "statuses": list(reconciliation.get("statuses") or [])[:250],
            "source_authenticity": [
                source_authenticity(item.get("source_id"), item.get("source_url"))
                for item in source_results
            ],
        },
        "summary": {
            "record_count": len(records),
            "by_jurisdiction": dict(sorted(by_jurisdiction.items())),
            "by_status": dict(sorted(by_status.items())),
            "by_source": dict(sorted(by_source.items())),
            "sources_completed": sum(1 for item in source_results if item.get("status") == "completed"),
            "sources_no_match": sum(1 for item in source_results if item.get("status") == "no_match"),
            "sources_unavailable": sum(1 for item in source_results if item.get("status") in {"unavailable", "error"}),
            "source_authenticity_verified": sum(
                1 for item in source_results
                if isinstance(item.get("source_authenticity"), dict) and item["source_authenticity"].get("verified")
            ),
            "status_counts": dict(sorted(status_counts.items())),
        },
        "warnings": warnings,
        "evidence_summary": summarize_evidence(evidence_records),
        "evidence_ledger": evidence_records[:500],
        "review_required": bool(records),
    })
    return base
