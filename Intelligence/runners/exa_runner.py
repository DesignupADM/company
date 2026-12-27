"""External company research collection stage using the Exa search API.

Runs four focused Deep Search directions around the company name and domain
and writes a bounded, sanitized raw artifact for the ``exa_research`` analyzer:

    data/<domain>/raw/exa_<domain>.json

Directions:
  - management: founders, executives, board, owners and key managers
  - funding: funding rounds, investors, ownership and financial disclosures
  - licenses: gambling/gaming/financial licenses, registrations and regulators
  - company_profile: legal entity, registration, HQ, brands, markets, news

Security and evidence boundary:
  - EXA_API_KEY is read from the environment or git-ignored project .env files
    and is never written to the artifact or logs.
  - Only public company facts are requested. Page text is not requested; only
    bounded highlights plus Exa's structured output and field-level grounding
    are stored under raw/.
  - Failures are isolated per direction with fixed reason codes. A missing API
    key writes ``status: "skipped"`` / ``reason: "missing_api_key"`` and never
    calls the network.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

RAW_SCHEMA = "exa_research_raw/1"
DEFAULT_API_BASE = "https://api.exa.ai"
DEFAULT_SEARCH_TYPE = "deep"
DEFAULT_NUM_RESULTS = 6
DEFAULT_TIMEOUT_SECONDS = 120

# Search types that support outputSchema + structured synthesis.
ALLOWED_SEARCH_TYPES = {
    "auto",
    "deep-lite",
    "deep",
    "instant",
    "fast",
    "deep-reasoning",
}

MAX_RAW_RESULTS = 10
MAX_RAW_HIGHLIGHTS_PER_RESULT = 3
MAX_RAW_HIGHLIGHT_CHARS = 1200
MAX_RAW_GROUNDING = 120
MAX_RAW_CITATIONS_PER_CLAIM = 5
MAX_RAW_STRING_CHARS = 2000
MAX_RAW_LIST_ITEMS = 40
MAX_RAW_DEPTH = 5

SYSTEM_PROMPT = (
    "You are a careful corporate research assistant. Return only facts "
    "explicitly supported by public sources. Prefer official company pages, "
    "government or regulator registers, securities filings, and reputable "
    "press. Distinguish current from historical roles, avoid guessing, do not "
    "merge people or entities with similar names, and include dates and "
    "jurisdictions when known. Leave fields empty or omit items when evidence "
    "is insufficient."
)

MANAGEMENT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Brief source-grounded summary of the company's leadership and ownership.",
        },
        "people": {
            "type": "array",
            "maxItems": 15,
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Full name of the person."},
                    "role": {"type": "string", "description": "Current or historical role/title at the company."},
                    "details": {
                        "type": "string",
                        "description": "Dates, ownership stake or other verified context; empty if unknown.",
                    },
                },
            },
        },
    },
}

FUNDING_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Brief source-grounded summary of funding, investors and financial backing.",
        },
        "funding_rounds": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "properties": {
                    "round": {"type": "string", "description": "Round or financing type, e.g. Seed, Series A, debt."},
                    "amount": {"type": "string", "description": "Amount with currency if reported."},
                    "date": {"type": "string", "description": "Announcement date or year if reported."},
                    "investors": {
                        "type": "array",
                        "maxItems": 15,
                        "items": {"type": "string"},
                        "description": "Named investors in the round.",
                    },
                    "details": {"type": "string", "description": "Other verified context; empty if unknown."},
                },
            },
        },
        "known_investors": {
            "type": "array",
            "maxItems": 20,
            "items": {"type": "string"},
            "description": "Investors or owners reported for the company.",
        },
    },
}

LICENSES_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Brief source-grounded summary of licenses, registrations and regulatory status.",
        },
        "licenses": {
            "type": "array",
            "maxItems": 20,
            "items": {
                "type": "object",
                "properties": {
                    "authority": {"type": "string", "description": "Issuing regulator or licensing authority."},
                    "jurisdiction": {"type": "string", "description": "Country, state or territory of the license."},
                    "license_type": {"type": "string", "description": "Type of license, permit or registration."},
                    "license_number": {"type": "string", "description": "Published license or registration number if any."},
                    "status": {"type": "string", "description": "Active, pending, revoked, expired or unknown."},
                    "details": {"type": "string", "description": "Dates, conditions or enforcement notes; empty if unknown."},
                },
            },
        },
    },
}

PROFILE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Brief source-grounded summary of the company's corporate identity and activities.",
        },
        "legal_name": {"type": "string", "description": "Registered legal entity name if reported."},
        "registration_number": {"type": "string", "description": "Company registration number if published."},
        "incorporation_jurisdiction": {"type": "string", "description": "Country or jurisdiction of incorporation."},
        "headquarters": {"type": "string", "description": "Headquarters location if reported."},
        "founded": {"type": "string", "description": "Founding year or date if reported."},
        "ownership": {"type": "string", "description": "Parent company, group or ownership structure if reported."},
        "brands": {
            "type": "array",
            "maxItems": 15,
            "items": {"type": "string"},
            "description": "Known brands or products operated by the company.",
        },
        "markets": {
            "type": "array",
            "maxItems": 15,
            "items": {"type": "string"},
            "description": "Markets, countries or customer segments served.",
        },
        "recent_developments": {
            "type": "array",
            "maxItems": 15,
            "items": {"type": "string"},
            "description": "Recent corporate developments, partnerships or announcements with dates when known.",
        },
    },
}

SUPPLIER_RELATIONSHIPS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Brief source-grounded summary of technology and supplier relationships.",
        },
        "partnerships": {
            "type": "array",
            "maxItems": 20,
            "items": {
                "type": "object",
                "properties": {
                    "supplier": {"type": "string", "description": "Supplier, platform or technology vendor name."},
                    "platform_or_product": {"type": "string", "description": "Product, module or integration named in the source."},
                    "relationship_type": {
                        "type": "string",
                        "description": "e.g. PAM partnership, sportsbook partnership, CRM/gamification implementation, game aggregation, technology migration, case study.",
                    },
                    "status": {"type": "string", "description": "Announced, live, case study, historical or unknown."},
                    "announcement_date": {"type": "string", "description": "Announcement date or year if reported."},
                    "evidence_details": {"type": "string", "description": "Concise verified detail from the public source; empty if unknown."},
                },
            },
        },
        "migrations": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "string",
                "description": "Technology or supplier migration with dates and source details.",
            },
        },
        "commercial_notes": {
            "type": "array",
            "maxItems": 15,
            "items": {"type": "string"},
        },
    },
}

TECHNOLOGY_AND_SUPPLIER_DIRECTION: Dict[str, Any] = {
    "direction": "technology_and_supplier_relationships",
    "label": "Technology and supplier relationships",
    "query_template": (
        "Find publicly announced technology and supplier relationships for {entity}: "
        "PAM and sportsbook partnerships, CRM and gamification implementations, game "
        "aggregation agreements, supplier case studies, technology migrations and "
        "commercial announcements. Include supplier names, products, dates and source "
        "citations; distinguish announcements from live/commercial contracts and do "
        "not infer relationships from similar names."
    ),
    "output_schema": SUPPLIER_RELATIONSHIPS_SCHEMA,
}

RESEARCH_DIRECTIONS: List[Dict[str, Any]] = [
    {
        "direction": "management",
        "label": "Management and leadership",
        "query_template": (
            "Find the founders, current executives, board members, owners and key "
            "managers of {entity}. Return full names, current roles or titles, and "
            "brief verified details from public sources. Do not include people "
            "solely associated with other companies with a similar name."
        ),
        "output_schema": MANAGEMENT_SCHEMA,
    },
    {
        "direction": "funding",
        "label": "Funding and financial backers",
        "query_template": (
            "Find funding rounds, investors, parent or subsidiary ownership, "
            "financial disclosures, revenue or valuation for {entity}. Include "
            "round type, amount and currency, announcement date, and named "
            "investors from public sources. Distinguish company-level funding "
            "from funding of other entities with similar names."
        ),
        "output_schema": FUNDING_SCHEMA,
    },
    {
        "direction": "licenses",
        "label": "Licenses and regulatory registrations",
        "query_template": (
            "Find gambling, gaming, sports betting, lottery, financial services "
            "and other operating licenses or regulatory registrations held or "
            "applied for by {entity}. Include the issuing authority, jurisdiction, "
            "license type, license or registration number if published, status, "
            "and relevant dates from public sources. Distinguish the company from "
            "other entities with similar names."
        ),
        "output_schema": LICENSES_SCHEMA,
    },
    {
        "direction": "company_profile",
        "label": "Company profile and other details",
        "query_template": (
            "Find corporate identity and registration details for {entity}: legal "
            "entity name, registration number, incorporation jurisdiction, "
            "headquarters, founding year, ownership or parent company, brands, "
            "products, target markets, and recent corporate developments or "
            "partnerships. Include dates where known and use only public sources."
        ),
        "output_schema": PROFILE_SCHEMA,
    },
]


def _load_env_file(env_path: Path) -> None:
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _load_project_env() -> None:
    """Load EXA_* values from git-ignored project .env files if present."""
    if os.environ.get("COMPANY_SCRAPERS_DISABLE_DOTENV"):
        return
    root = Path(__file__).resolve().parents[2]
    for env_path in (root / ".env", root / "company_scrapers" / ".env"):
        _load_env_file(env_path)


def _normalize_domain(domain: str) -> str:
    value = (domain or "").strip()
    if not value:
        return ""
    parsed = urllib.parse.urlsplit(value if "://" in value else f"//{value}")
    return (parsed.hostname or "").lower().rstrip(".")


def _safe_filename(domain: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "_", _normalize_domain(domain)) or "unknown"


def _parse_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if value is None:
        return default
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if parsed < minimum or parsed > maximum:
        return default
    return parsed


def _truncate(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _bound_value(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _truncate(value, MAX_RAW_STRING_CHARS)
    if depth >= MAX_RAW_DEPTH:
        return None
    if isinstance(value, list):
        return [_bound_value(item, depth + 1) for item in value[:MAX_RAW_LIST_ITEMS]]
    if isinstance(value, dict):
        result: Dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= MAX_RAW_LIST_ITEMS:
                break
            result[_truncate(key, 100)] = _bound_value(item, depth + 1)
        return result
    return _truncate(value, MAX_RAW_STRING_CHARS)


def _direction_query(direction: Dict[str, Any], company_name: str, domain: str) -> str:
    entity = f"{company_name} ({domain})" if company_name and company_name != domain else domain
    return str(direction["query_template"]).format(entity=entity)


def _build_request(
    direction: Dict[str, Any],
    company_name: str,
    domain: str,
    search_type: str,
    num_results: int,
) -> Dict[str, Any]:
    return {
        "query": _direction_query(direction, company_name, domain),
        "type": search_type,
        "numResults": num_results,
        "systemPrompt": SYSTEM_PROMPT,
        "contents": {"highlights": {"maxCharacters": MAX_RAW_HIGHLIGHT_CHARS}},
        "outputSchema": direction["output_schema"],
    }


def _api_error_reason(status_code: Optional[int]) -> str:
    if status_code in (401, 403):
        return "provider_auth_error"
    if status_code == 402:
        return "provider_payment_required"
    if status_code == 400:
        return "provider_bad_request"
    if status_code == 429:
        return "provider_rate_limited"
    if status_code and status_code >= 500:
        return "provider_unavailable"
    return "provider_request_failed"


def _call_exa_search(
    payload: Dict[str, Any],
    api_key: str,
    base_url: str,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    import requests

    endpoint = base_url.rstrip("/") + "/search"
    headers = {
        "x-api-key": api_key,
        "Content-Type": "application/json",
    }
    last_status: Optional[int] = None
    for attempt in range(2):
        try:
            response = requests.post(
                endpoint, headers=headers, json=payload, timeout=timeout
            )
        except Exception as exc:  # noqa: BLE001 - never expose request details
            if attempt == 0:
                time.sleep(1)
                continue
            raise RuntimeError("provider_timeout") from exc
        last_status = response.status_code
        if response.status_code in (429, 500, 502, 503, 504) and attempt == 0:
            time.sleep(1)
            continue
        if response.status_code >= 400:
            raise RuntimeError(_api_error_reason(response.status_code))
        try:
            data = response.json()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("provider_response_invalid") from exc
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise RuntimeError("provider_response_invalid")
        return data
    raise RuntimeError(_api_error_reason(last_status))


def _normalize_results(raw_results: Any) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    if not isinstance(raw_results, list):
        return results
    for item in raw_results[:MAX_RAW_RESULTS]:
        if not isinstance(item, dict):
            continue
        url = _truncate(item.get("url") or "", 600).strip()
        title = _truncate(item.get("title") or "", 300).strip()
        if not url and not title:
            continue
        highlights: List[str] = []
        raw_highlights = item.get("highlights")
        if isinstance(raw_highlights, str):
            raw_highlights = [raw_highlights]
        if isinstance(raw_highlights, list):
            for highlight in raw_highlights[:MAX_RAW_HIGHLIGHTS_PER_RESULT]:
                if isinstance(highlight, str) and highlight.strip():
                    highlights.append(_truncate(highlight.strip(), MAX_RAW_HIGHLIGHT_CHARS))
        published = item.get("publishedDate") or item.get("published_date")
        results.append({
            "title": title,
            "url": url,
            "published_date": _truncate(published, 60) if published else None,
            "highlights": highlights,
        })
    return results


def _normalize_grounding(raw_grounding: Any) -> List[Dict[str, Any]]:
    grounding: List[Dict[str, Any]] = []
    if not isinstance(raw_grounding, list):
        return grounding
    for entry in raw_grounding[:MAX_RAW_GROUNDING]:
        if not isinstance(entry, dict):
            continue
        field = _truncate(entry.get("field") or "", 200).strip()
        if not field:
            continue
        citations: List[Dict[str, str]] = []
        raw_citations = entry.get("citations")
        if isinstance(raw_citations, list):
            for citation in raw_citations:
                if not isinstance(citation, dict):
                    continue
                url = _truncate(citation.get("url") or "", 500).strip()
                if not url:
                    continue
                citations.append({
                    "title": _truncate(citation.get("title") or "", 200),
                    "url": url,
                })
                if len(citations) >= MAX_RAW_CITATIONS_PER_CLAIM:
                    break
        confidence = str(entry.get("confidence") or "").strip().lower()
        if confidence not in ("low", "medium", "high"):
            confidence = "unknown"
        grounding.append({
            "field": field,
            "confidence": confidence,
            "citations": citations,
        })
    return grounding


def _extract_cost(data: Dict[str, Any]) -> Optional[float]:
    raw_cost = data.get("costDollars")
    if not isinstance(raw_cost, dict):
        return None
    total = raw_cost.get("total")
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    return round(float(total), 6)


def _normalize_codes(values: Any) -> List[str]:
    codes = set()
    if isinstance(values, list):
        for value in values:
            if isinstance(value, str) and value.strip():
                codes.add(_truncate(value.strip(), 80))
    return sorted(codes)


def _normalize_direction_response(data: Dict[str, Any]) -> Dict[str, Any]:
    output = data.get("output") if isinstance(data.get("output"), dict) else {}
    content = output.get("content")
    if isinstance(content, str):
        content = {"summary": content}
    if not isinstance(content, dict):
        content = {}
    warning_codes = sorted({
        str(item.get("code"))
        for item in (data.get("warnings") or [])
        if isinstance(item, dict) and item.get("code")
    }) if isinstance(data.get("warnings"), list) else []
    notice_codes = sorted({
        str(item.get("code"))
        for item in (data.get("notices") or [])
        if isinstance(item, dict) and item.get("code")
    }) if isinstance(data.get("notices"), list) else []
    search_time = data.get("searchTime")
    if isinstance(search_time, bool) or not isinstance(search_time, (int, float)):
        search_time = None
    request_id = data.get("requestId")
    return {
        "request_id": _truncate(request_id, 120) if request_id else None,
        "results": _normalize_results(data.get("results")),
        "output": {
            "content": _bound_value(content),
            "grounding": _normalize_grounding(output.get("grounding")),
        },
        "warning_codes": _normalize_codes(warning_codes),
        "notice_codes": _normalize_codes(notice_codes),
        "cost_dollars": _extract_cost(data),
        "search_time_ms": search_time,
    }


def collect_exa_supplier_research(
    domain: str,
    raw_dir: Path,
    *,
    company_name: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    search_type: Optional[str] = None,
    num_results: Optional[int] = None,
    timeout: Optional[int] = None,
) -> Dict[str, Any]:
    """Selectively run only the fifth supplier-relationship direction.

    Merges the result into an existing ``exa_<domain>.json`` artifact without
    re-running or re-billing the four baseline directions.
    """
    _load_project_env()
    host = _normalize_domain(domain)
    if not host:
        raise ValueError("Invalid domain")
    raw_dir = Path(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    company = (company_name or host).strip() or host
    resolved_key = (
        api_key if api_key is not None else os.environ.get("EXA_API_KEY", "")
    ).strip()
    if not resolved_key:
        return {
            "status": "skipped",
            "reason": "missing_api_key",
            "direction": TECHNOLOGY_AND_SUPPLIER_DIRECTION["direction"],
            "directions_completed": 0,
            "directions_requested": 1,
            "total_cost_dollars": None,
        }
    resolved_base = (
        base_url or os.environ.get("EXA_API_BASE") or DEFAULT_API_BASE
    ).strip()
    requested_type = (
        search_type or os.environ.get("EXA_SEARCH_TYPE") or DEFAULT_SEARCH_TYPE
    ).strip().lower()
    resolved_type = requested_type if requested_type in ALLOWED_SEARCH_TYPES else DEFAULT_SEARCH_TYPE
    resolved_num_results = (
        num_results if num_results is not None else _parse_int(
            os.environ.get("EXA_NUM_RESULTS"), DEFAULT_NUM_RESULTS, 1, 100
        )
    )
    resolved_timeout = (
        timeout if timeout is not None else _parse_int(
            os.environ.get("EXA_TIMEOUT_SECONDS"), DEFAULT_TIMEOUT_SECONDS, 5, 600
        )
    )
    path = raw_dir / f"exa_{_safe_filename(host)}.json"
    payload: Dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded
        except Exception:  # noqa: BLE001
            payload = {}
    payload.setdefault("schema", RAW_SCHEMA)
    payload.setdefault("provider", "exa")
    payload["domain"] = host
    payload["company_name"] = company
    payload["search_type"] = resolved_type
    queries = [q for q in (payload.get("queries") or []) if isinstance(q, dict)]
    direction = TECHNOLOGY_AND_SUPPLIER_DIRECTION
    request = _build_request(
        direction, company, host, resolved_type, resolved_num_results,
    )
    entry: Dict[str, Any] = {
        "direction": direction["direction"],
        "label": direction["label"],
        "query": request["query"],
        "status": "error",
        "reason": None,
        "request_id": None,
        "results": [],
        "output": {"content": {}, "grounding": []},
        "warning_codes": [],
        "notice_codes": [],
        "cost_dollars": None,
        "search_time_ms": None,
    }
    try:
        data = _call_exa_search(
            request, api_key=resolved_key, base_url=resolved_base, timeout=resolved_timeout,
        )
        normalized = _normalize_direction_response(data)
        entry.update(normalized)
        entry["status"] = "completed"
        entry["reason"] = None
    except Exception as exc:  # noqa: BLE001 - fixed safe reasons only
        reason = str(exc)
        entry["reason"] = reason if reason.startswith("provider_") else "provider_request_failed"
    queries = [
        q for q in queries
        if q.get("direction") != direction["direction"]
    ] + [entry]
    payload["queries"] = queries
    payload["collected_at"] = datetime.now(timezone.utc).isoformat()
    completed = sum(1 for q in queries if q.get("status") == "completed")
    failed = len(queries) - completed
    payload["status"] = "completed" if failed == 0 else ("partial" if completed else "error")
    payload["reason"] = None if failed == 0 else next(
        (q.get("reason") for q in queries if q.get("reason")), "provider_request_failed"
    )
    payload["errors"] = sorted({
        str(q.get("reason")) for q in queries if q.get("reason")
    })
    costs = [q.get("cost_dollars") for q in queries if isinstance(q.get("cost_dollars"), (int, float))]
    payload["total_cost_dollars"] = round(sum(costs), 6) if costs else None
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return {
        "status": entry["status"],
        "reason": entry["reason"],
        "direction": direction["direction"],
        "raw_file": path.name,
        "directions_requested": 1,
        "directions_completed": 1 if entry["status"] == "completed" else 0,
        "total_cost_dollars": entry.get("cost_dollars"),
    }


def collect_exa_research(
    domain: str,
    raw_dir: Path,
    *,
    company_name: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    search_type: Optional[str] = None,
    num_results: Optional[int] = None,
    timeout: Optional[int] = None,
    include_supplier_relationships: bool = False,
    plan: Optional[Dict[str, Any]] = None,
    directions: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Collect Exa external company research and write the raw artifact.

    ``plan`` may be an adaptive plan from ``Intelligence.exa_planner``; only
    its selected directions are requested and previously collected unselected
    directions are preserved in the raw artifact. Passing ``directions``
    explicitly overrides planning. Direct calls without either preserve the
    legacy all-four-directions behavior.

    The function isolates per-direction failures and always writes
    ``raw/exa_<domain>.json`` with explicit status/reason metadata. It never
    stores the API key. Missing API keys skip without network calls.
    """
    _load_project_env()
    host = _normalize_domain(domain)
    if not host:
        raise ValueError("Invalid domain")
    raw_dir = Path(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    company = (company_name or host).strip() or host

    resolved_key = (
        api_key if api_key is not None else os.environ.get("EXA_API_KEY", "")
    ).strip()
    resolved_base = (
        base_url or os.environ.get("EXA_API_BASE") or DEFAULT_API_BASE
    ).strip()
    requested_type = (
        search_type or os.environ.get("EXA_SEARCH_TYPE") or DEFAULT_SEARCH_TYPE
    ).strip().lower()
    resolved_type = (
        requested_type if requested_type in ALLOWED_SEARCH_TYPES else DEFAULT_SEARCH_TYPE
    )
    resolved_num_results = (
        num_results
        if num_results is not None
        else _parse_int(
            os.environ.get("EXA_NUM_RESULTS"), DEFAULT_NUM_RESULTS, 1, 100
        )
    )
    resolved_timeout = (
        timeout
        if timeout is not None
        else _parse_int(
            os.environ.get("EXA_TIMEOUT_SECONDS"),
            DEFAULT_TIMEOUT_SECONDS,
            5,
            600,
        )
    )

    path = raw_dir / f"exa_{_safe_filename(host)}.json"
    collected_at = datetime.now(timezone.utc).isoformat()
    specs_by_name = {
        direction["direction"]: direction
        for direction in [*RESEARCH_DIRECTIONS, TECHNOLOGY_AND_SUPPLIER_DIRECTION]
    }
    requested_names: Optional[List[str]] = None
    if directions is not None:
        requested_names = [str(name) for name in directions]
    elif isinstance(plan, dict):
        raw_names = plan.get("request_directions") or plan.get("selected_direction_names")
        if raw_names is None and isinstance(plan.get("selected_directions"), list):
            raw_names = [
                row.get("direction")
                for row in plan["selected_directions"]
                if isinstance(row, dict)
            ]
        if raw_names is not None:
            requested_names = [str(name) for name in raw_names]

    if requested_names is None:
        directions_to_run = list(RESEARCH_DIRECTIONS)
        if include_supplier_relationships:
            directions_to_run.append(TECHNOLOGY_AND_SUPPLIER_DIRECTION)
    else:
        directions_to_run = []
        seen_names = set()
        for name in requested_names:
            if name in seen_names or name not in specs_by_name:
                continue
            seen_names.add(name)
            directions_to_run.append(specs_by_name[name])
    plan_applied = requested_names is not None
    plan_summary = None
    if isinstance(plan, dict):
        plan_summary = {
            key: plan.get(key)
            for key in (
                "schema",
                "mode",
                "counts",
                "selected_direction_names",
                "skipped_directions",
                "estimated_cost_dollars",
                "budget",
            )
            if key in plan
        }

    if not directions_to_run:
        planned_reason = "planner_no_paid_research"
        if path.is_file():
            logger.info("Exa research skipped by planner; preserving existing raw artifact")
            return {
                "status": "skipped",
                "reason": planned_reason,
                "raw_file": path.name,
                "search_type": resolved_type,
                "directions_requested": 0,
                "directions_completed": 0,
                "directions_failed": 0,
                "total_cost_dollars": None,
                "planned_directions": [],
                "plan_applied": True,
            }
        payload = {
            "schema": RAW_SCHEMA,
            "provider": "exa",
            "domain": host,
            "company_name": company,
            "search_type": resolved_type,
            "collected_at": collected_at,
            "status": "skipped",
            "reason": planned_reason,
            "queries": [],
            "errors": [],
            "total_cost_dollars": None,
        }
        if plan_summary is not None:
            payload["research_plan"] = plan_summary
        path.write_text(
            json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
        )
        logger.info("Exa research skipped by planner: no paid directions selected")
        return {
            "status": "skipped",
            "reason": planned_reason,
            "raw_file": path.name,
            "search_type": resolved_type,
            "directions_requested": 0,
            "directions_completed": 0,
            "directions_failed": 0,
            "total_cost_dollars": None,
            "planned_directions": [],
            "plan_applied": True,
        }

    if not resolved_key:
        payload = {
            "schema": RAW_SCHEMA,
            "provider": "exa",
            "domain": host,
            "company_name": company,
            "search_type": resolved_type,
            "collected_at": collected_at,
            "status": "skipped",
            "reason": "missing_api_key",
            "queries": [],
            "errors": [],
            "total_cost_dollars": None,
        }
        if plan_summary is not None:
            payload["research_plan"] = plan_summary
        path.write_text(
            json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
        )
        logger.warning("Exa research skipped: EXA_API_KEY is not configured")
        return {
            "status": "skipped",
            "reason": "missing_api_key",
            "raw_file": path.name,
            "search_type": resolved_type,
            "directions_requested": len(directions_to_run),
            "directions_completed": 0,
            "directions_failed": 0,
            "total_cost_dollars": None,
            "planned_directions": [d["direction"] for d in directions_to_run],
            "plan_applied": plan_applied,
        }

    selected_names = {direction["direction"] for direction in directions_to_run}
    existing_queries: List[Dict[str, Any]] = []
    if plan_applied and path.is_file():
        try:
            existing_payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing_payload, dict):
                existing_queries = [
                    query
                    for query in (existing_payload.get("queries") or [])
                    if isinstance(query, dict)
                    and query.get("direction") not in selected_names
                ]
        except Exception:  # noqa: BLE001
            existing_queries = []

    queries: List[Dict[str, Any]] = []

    for direction in directions_to_run:
        request = _build_request(
            direction,
            company,
            host,
            resolved_type,
            resolved_num_results,
        )
        entry: Dict[str, Any] = {
            "direction": direction["direction"],
            "label": direction["label"],
            "query": request["query"],
            "status": "error",
            "reason": None,
            "request_id": None,
            "results": [],
            "output": {"content": {}, "grounding": []},
            "warning_codes": [],
            "notice_codes": [],
            "cost_dollars": None,
            "search_time_ms": None,
        }
        try:
            data = _call_exa_search(
                request,
                api_key=resolved_key,
                base_url=resolved_base,
                timeout=resolved_timeout,
            )
            normalized = _normalize_direction_response(data)
            entry.update(normalized)
            entry["status"] = "completed"
            entry["reason"] = None
            logger.info("Exa direction %s completed", direction["direction"])
        except Exception as exc:  # noqa: BLE001 - fixed safe reason codes only
            reason = str(exc)
            if not reason.startswith("provider_"):
                reason = "provider_request_failed"
            entry["reason"] = reason
            logger.warning("Exa direction %s failed (%s)", direction["direction"], reason)
        queries.append(entry)

    if existing_queries:
        direction_order = {
            direction["direction"]: index
            for index, direction in enumerate(
                [*RESEARCH_DIRECTIONS, TECHNOLOGY_AND_SUPPLIER_DIRECTION]
            )
        }
        queries = existing_queries + queries
        queries.sort(key=lambda query: direction_order.get(query.get("direction"), 99))

    completed_count = sum(1 for query in queries if query.get("status") == "completed")
    failed_count = sum(1 for query in queries if query.get("status") == "error")
    failed_reasons = [
        str(query.get("reason"))
        for query in queries
        if query.get("status") == "error" and query.get("reason")
    ]
    if completed_count == len(queries):
        status = "completed"
        reason: Optional[str] = None
    elif completed_count > 0:
        status = "partial"
        reason = next(
            (query.get("reason") for query in queries if query.get("reason")),
            "partial_exa_research",
        )
    else:
        status = "error"
        reason = failed_reasons[0] if failed_reasons else "provider_request_failed"

    costs = [
        float(query["cost_dollars"])
        for query in queries
        if isinstance(query.get("cost_dollars"), (int, float))
        and not isinstance(query.get("cost_dollars"), bool)
    ]
    total_cost_value = round(sum(costs), 6) if costs else None
    payload = {
        "schema": RAW_SCHEMA,
        "provider": "exa",
        "domain": host,
        "company_name": company,
        "search_type": resolved_type,
        "collected_at": collected_at,
        "status": status,
        "reason": reason,
        "queries": queries,
        "errors": sorted({str(item) for item in failed_reasons}),
        "total_cost_dollars": total_cost_value,
    }
    if plan_summary is not None:
        payload["research_plan"] = plan_summary
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return {
        "status": status,
        "reason": reason,
        "raw_file": path.name,
        "search_type": resolved_type,
        "directions_requested": len(directions_to_run),
        "directions_completed": completed_count,
        "directions_failed": failed_count,
        "total_cost_dollars": total_cost_value,
        "planned_directions": [d["direction"] for d in directions_to_run],
        "plan_applied": plan_applied,
    }
