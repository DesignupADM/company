"""Exa external-research analyzer — normalize provider research into claims.

Reads the bounded raw artifact written by
``Intelligence/runners/exa_runner.py`` (``raw/exa_<domain>.json``) and emits
structured, evidence-tagged company research for the ``exa_research`` section:

  - management: people and roles
  - funding: funding rounds, investors and financial backing
  - licenses: licenses, registrations and regulators
  - company_profile: corporate identity, brands, markets and developments

Evidence rules:
  - Every grounded field is an external claim, never a primary-verified fact:
    ``cited_external_claim`` when it carries at least one citation, otherwise
    ``uncited_external_claim``. All claims are marked ``review_required``.
  - Provider confidence is preserved per claim (``low`` / ``medium`` / ``high``
    / ``unknown``).
  - Raw page highlights stay under raw/ and are never copied into this
    derived analyzer output or the AI summary digest.
  - Missing artifacts, skipped collection, malformed JSON and direction errors
    return explicit fixed status/reason codes without leaking raw input.
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

SCHEMA = "exa_research/1"
RAW_SCHEMA = "exa_research_raw/1"

MAX_STRING_CHARS = 600
MAX_LIST_ITEMS = 25
MAX_DICT_KEYS = 30
MAX_VALUE_DEPTH = 4
MAX_CLAIMS_PER_DIRECTION = 60
MAX_CITATIONS_PER_CLAIM = 5
MAX_SOURCES_PER_DIRECTION = 15
MAX_QUERY_CHARS = 600

LIMITATIONS = [
    "Exa research is third-party external web research, not primary-source verification; all claims require human review.",
    "Synthesized results may be incomplete, outdated or misattributed; confidence and citations are reported per grounding field where supplied.",
    "Coverage depends on Exa's index and the configured research queries; an empty result is not evidence that a fact does not exist.",
    "External research cannot establish commercial relationships or regulatory status without authoritative confirmation.",
    "Raw page highlights remain under raw/ and are excluded from derived analysis and the AI summary stage.",
]

_PATH_TOKEN_RE = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def _truncate(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _base_result() -> Dict[str, Any]:
    return {
        "schema": SCHEMA,
        "provider": "exa",
        "domain": "",
        "company_name": "",
        "status": "not_collected",
        "reason": None,
        "search_type": None,
        "collected_at": None,
        "source_file": None,
        "directions": {},
        "summary": {
            "directions_requested": 0,
            "directions_completed": 0,
            "directions_failed": 0,
            "directions_skipped": 0,
            "claims_total": 0,
            "cited_claims": 0,
            "uncited_claims": 0,
            "confidence_counts": {},
            "evidence_state_counts": {},
            "source_count": 0,
            "total_cost_dollars": None,
        },
        "warnings": [],
        "limitations": list(LIMITATIONS),
        "review_required": False,
    }


def _bound_value(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _truncate(value, MAX_STRING_CHARS)
    if depth >= MAX_VALUE_DEPTH:
        return None
    if isinstance(value, list):
        return [
            _bound_value(item, depth + 1) for item in value[:MAX_LIST_ITEMS]
        ]
    if isinstance(value, dict):
        result: Dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= MAX_DICT_KEYS:
                break
            result[_truncate(key, 100)] = _bound_value(item, depth + 1)
        return result
    return _truncate(value, MAX_STRING_CHARS)


def _resolve_path(content: Any, path: str) -> Tuple[Any, bool]:
    if not isinstance(content, (dict, list)) or not path:
        return None, False
    if path == "content":
        return content, True
    normalized = path[8:] if path.startswith("content.") else path
    current: Any = content
    for match in _PATH_TOKEN_RE.finditer(normalized):
        key, index = match.group(1), match.group(2)
        if key is not None:
            if not isinstance(current, dict) or key not in current:
                return None, False
            current = current[key]
        else:
            if not isinstance(current, list):
                return None, False
            position = int(index)
            if position >= len(current):
                return None, False
            current = current[position]
    return current, True


def _normalize_citations(raw_citations: Any) -> List[Dict[str, str]]:
    citations: List[Dict[str, str]] = []
    if not isinstance(raw_citations, list):
        return citations
    seen = set()
    for citation in raw_citations:
        if not isinstance(citation, dict):
            continue
        url = str(citation.get("url") or "").strip()
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        citations.append({
            "title": _truncate(citation.get("title") or "", 200),
            "url": _truncate(url, 500),
        })
        if len(citations) >= MAX_CITATIONS_PER_CLAIM:
            break
    return citations


def _normalize_claims(content: Any, raw_grounding: Any) -> List[Dict[str, Any]]:
    claims: List[Dict[str, Any]] = []
    if not isinstance(raw_grounding, list):
        return claims
    seen_fields = set()
    for entry in raw_grounding[:MAX_CLAIMS_PER_DIRECTION]:
        if not isinstance(entry, dict):
            continue
        field = str(entry.get("field") or "").strip()
        if not field or field in seen_fields:
            continue
        seen_fields.add(field)
        citations = _normalize_citations(entry.get("citations"))
        confidence = str(entry.get("confidence") or "").strip().lower()
        if confidence not in ("low", "medium", "high"):
            confidence = "unknown"
        value, resolved = _resolve_path(content, field)
        claims.append({
            "field": _truncate(field, 200),
            "value": _bound_value(value) if resolved else None,
            "confidence": confidence,
            "citations": citations,
            "evidence_state": (
                "cited_external_claim" if citations else "uncited_external_claim"
            ),
            "review_required": True,
        })
    return claims


def _normalize_codes(values: Any) -> List[str]:
    codes = set()
    if isinstance(values, list):
        for value in values:
            if isinstance(value, str) and value.strip():
                codes.add(_truncate(value.strip(), 80))
    return sorted(codes)


def _build_sources(raw_query: Dict[str, Any], claims: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    sources: List[Dict[str, Any]] = []
    seen = set()

    def add(title: Any, url: Any, published: Any = None) -> None:
        if not isinstance(url, str):
            return
        url = url.strip()
        if not url.startswith(("http://", "https://")) or url in seen:
            return
        seen.add(url)
        sources.append({
            "title": _truncate(title or "", 200),
            "url": _truncate(url, 500),
            "published_date": _truncate(published, 60) if published else None,
        })

    raw_results = raw_query.get("results")
    if isinstance(raw_results, list):
        for result in raw_results:
            if isinstance(result, dict):
                add(result.get("title"), result.get("url"), result.get("published_date"))
    for claim in claims:
        for citation in claim.get("citations", []):
            add(citation.get("title"), citation.get("url"))
    return sources[:MAX_SOURCES_PER_DIRECTION]


def _normalize_direction(raw_query: Any, index: int) -> Dict[str, Any]:
    raw = raw_query if isinstance(raw_query, dict) else {}
    direction = _truncate(raw.get("direction") or f"direction_{index}", 80)
    label = _truncate(raw.get("label") or direction, 160)
    status = str(raw.get("status") or "error").strip().lower()
    if status not in ("completed", "error", "skipped"):
        status = "error"
    reason = raw.get("reason")
    reason = _truncate(reason, 120) if reason else None

    output = raw.get("output") if isinstance(raw.get("output"), dict) else {}
    raw_content = output.get("content")
    if status == "completed":
        if isinstance(raw_content, str):
            raw_content = {"summary": raw_content}
        if not isinstance(raw_content, dict):
            raw_content = {}
        content = _bound_value(raw_content)
    else:
        content = {}
    claims = (
        _normalize_claims(content, output.get("grounding"))
        if status == "completed"
        else []
    )
    sources = _build_sources(raw, claims) if status == "completed" else []

    warnings = set()
    if status == "error":
        warnings.add("exa_direction_failed")
    elif status == "completed":
        uncited = sum(
            1 for claim in claims
            if claim["evidence_state"] == "uncited_external_claim"
        )
        if claims and uncited:
            warnings.add("uncited_external_claims")
        if content and not claims:
            warnings.add("missing_grounding")
        if not content:
            warnings.add("missing_structured_output")
    else:
        warnings.add("exa_direction_skipped")

    cost = raw.get("cost_dollars")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        cost = None
    else:
        cost = round(float(cost), 6)
    search_time = raw.get("search_time_ms")
    if isinstance(search_time, bool) or not isinstance(search_time, (int, float)):
        search_time = None
    raw_results = raw.get("results") if isinstance(raw.get("results"), list) else []
    result_count = sum(1 for result in raw_results if isinstance(result, dict))

    return {
        "direction": direction,
        "label": label,
        "query": _truncate(raw.get("query") or "", MAX_QUERY_CHARS),
        "status": status,
        "reason": reason,
        "result_count": result_count,
        "source_count": len(sources),
        "sources": sources,
        "content": content,
        "claims": claims,
        "evidence_state_counts": dict(sorted(
            Counter(claim["evidence_state"] for claim in claims).items()
        )),
        "confidence_counts": dict(sorted(
            Counter(claim["confidence"] for claim in claims).items()
        )),
        "warnings": sorted(warnings),
        "warning_codes": _normalize_codes(raw.get("warning_codes")),
        "notice_codes": _normalize_codes(raw.get("notice_codes")),
        "cost_dollars": cost,
        "search_time_ms": search_time,
        "review_required": bool(claims or content),
    }


def _select_raw_file(raw_dir: Path) -> Optional[Path]:
    candidates = sorted(raw_dir.glob("exa_*.json"))
    if not candidates:
        return None
    try:
        return max(candidates, key=lambda path: (path.stat().st_mtime, path.name))
    except OSError:
        return candidates[-1]


def analyze(raw_dir: Path) -> Dict[str, Any]:
    """Analyze the Exa research raw artifact from ``raw_dir``."""
    raw_dir = Path(raw_dir)
    result = _base_result()
    raw_file = _select_raw_file(raw_dir)
    if raw_file is None:
        result.update({
            "status": "not_collected",
            "reason": "no_exa_artifact",
            "warnings": ["exa_research_not_collected"],
        })
        return result

    result["source_file"] = raw_file.name
    try:
        data = json.loads(raw_file.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - never surface raw parse details
        result.update({
            "status": "error",
            "reason": "invalid_raw_artifact",
            "warnings": ["exa_raw_artifact_invalid"],
        })
        return result
    if not isinstance(data, dict):
        result.update({
            "status": "error",
            "reason": "invalid_raw_artifact",
            "warnings": ["exa_raw_artifact_invalid"],
        })
        return result

    domain = _truncate(data.get("domain") or raw_dir.parent.name, 255)
    result.update({
        "domain": domain,
        "company_name": _truncate(data.get("company_name") or domain, 255),
        "search_type": _truncate(data.get("search_type") or "", 40) or None,
        "collected_at": _truncate(data.get("collected_at") or "", 60) or None,
    })

    raw_status = str(data.get("status") or "").strip().lower()
    raw_reason = data.get("reason")
    raw_reason = _truncate(raw_reason, 120) if raw_reason else None
    if raw_status == "skipped":
        result.update({
            "status": "skipped",
            "reason": raw_reason or "missing_api_key",
            "warnings": ["exa_research_skipped"],
        })
        return result

    raw_queries = data.get("queries") if isinstance(data.get("queries"), list) else []
    directions: Dict[str, Any] = {}
    for index, raw_query in enumerate(raw_queries):
        section = _normalize_direction(raw_query, index)
        key = section["direction"] or f"direction_{index}"
        if key in directions:
            key = f"{key}_{index}"
            section["direction"] = key
        directions[key] = section
    result["directions"] = directions

    warnings = set()
    if not directions:
        status = "error"
        reason = raw_reason or "empty_raw_artifact"
        warnings.add("exa_raw_artifact_empty")
    else:
        completed = sum(
            1 for section in directions.values()
            if section["status"] == "completed"
        )
        failed = sum(
            1 for section in directions.values()
            if section["status"] == "error"
        )
        skipped = sum(
            1 for section in directions.values()
            if section["status"] == "skipped"
        )
        if completed == len(directions):
            status = "completed"
            reason = None
        elif completed > 0:
            status = "partial"
            first_error = next(
                (
                    section.get("reason")
                    for section in directions.values()
                    if section["status"] != "completed" and section.get("reason")
                ),
                None,
            )
            reason = raw_reason or first_error or "partial_exa_research"
        elif skipped == len(directions):
            status = "skipped"
            reason = raw_reason or "missing_api_key"
        else:
            status = "error"
            first_error = next(
                (
                    section.get("reason")
                    for section in directions.values()
                    if section.get("reason")
                ),
                None,
            )
            reason = raw_reason or first_error or "provider_request_failed"

        for section in directions.values():
            warnings.update(section.get("warnings", []))
        if status == "partial":
            warnings.add("partial_exa_research")
        if status == "error":
            warnings.add("exa_research_failed")

    all_claims = [
        claim
        for section in directions.values()
        for claim in section.get("claims", [])
    ]
    evidence_counts = dict(sorted(
        Counter(claim["evidence_state"] for claim in all_claims).items()
    ))
    confidence_counts = dict(sorted(
        Counter(claim["confidence"] for claim in all_claims).items()
    ))
    costs = [
        section["cost_dollars"]
        for section in directions.values()
        if isinstance(section.get("cost_dollars"), (int, float))
    ]
    total_cost = round(sum(costs), 6) if costs else None
    unique_sources = {
        source["url"]
        for section in directions.values()
        for source in section.get("sources", [])
        if source.get("url")
    }

    result.update({
        "status": status,
        "reason": reason,
        "warnings": sorted(warnings),
        "review_required": bool(
            all_claims or any(section.get("content") for section in directions.values())
        ),
        "summary": {
            "directions_requested": len(raw_queries),
            "directions_completed": sum(
                1 for section in directions.values()
                if section["status"] == "completed"
            ),
            "directions_failed": sum(
                1 for section in directions.values()
                if section["status"] == "error"
            ),
            "directions_skipped": sum(
                1 for section in directions.values()
                if section["status"] == "skipped"
            ),
            "claims_total": len(all_claims),
            "cited_claims": sum(
                1 for claim in all_claims
                if claim["evidence_state"] == "cited_external_claim"
            ),
            "uncited_claims": sum(
                1 for claim in all_claims
                if claim["evidence_state"] == "uncited_external_claim"
            ),
            "confidence_counts": confidence_counts,
            "evidence_state_counts": evidence_counts,
            "source_count": len(unique_sources),
            "total_cost_dollars": total_cost,
        },
    })
    return result
