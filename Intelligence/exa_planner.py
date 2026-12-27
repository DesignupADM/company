"""Adaptive, evidence-driven Exa research planner.

Decides which Exa research directions to run based on existing evidence,
conflicts, freshness, commercial value and a bounded per-company budget.

The planner is deterministic and performs no paid API calls. It is designed to
replace the legacy mandatory four-direction stage while preserving a
``legacy_four_directions`` compatibility mode.

Schema: ``exa_research_plan/1``
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

SCHEMA = "exa_research_plan/1"
DEFAULT_MAX_REQUESTS = 6
DEFAULT_ESTIMATED_COST_PER_REQUEST = 0.015
DEFAULT_COMMERCIAL_PRIORITY = "normal"
MODES = {"adaptive", "legacy_four_directions"}

# Only directions currently implemented by the runner are selectable.
# Additional backlog directions are added here as their schemas land.
DIRECTION_POLICIES: Dict[str, Dict[str, Any]] = {
    "management": {
        "label": "Management and leadership",
        "priority": "critical",
        "freshness_days": 60,
        "default_tier": "L2",
        "keywords": ("management", "people", "person", "executive", "founder", "owner", "board"),
    },
    "funding": {
        "label": "Funding and financial backers",
        "priority": "high",
        "freshness_days": 90,
        "default_tier": "L1",
        "keywords": ("funding", "investor", "financial", "valuation", "revenue"),
    },
    "licenses": {
        "label": "Licenses and regulatory registrations",
        "priority": "critical",
        "freshness_days": 30,
        "default_tier": "L2",
        "keywords": ("licen", "regulat", "holder", "authority"),
    },
    "company_profile": {
        "label": "Company profile and other details",
        "priority": "critical",
        "freshness_days": 180,
        "default_tier": "L2",
        "keywords": ("entity", "ownership", "corporate", "parent", "legal"),
    },
    "technology_and_supplier_relationships": {
        "label": "Technology and supplier relationships",
        "priority": "critical",
        "freshness_days": 30,
        "default_tier": "L2",
        "keywords": ("supplier", "provider", "technology", "platform", "pam", "sportsbook", "crm"),
    },
}
BASELINE_DIRECTIONS = ["management", "funding", "licenses", "company_profile"]
SUPPORTED_DIRECTIONS = BASELINE_DIRECTIONS + ["technology_and_supplier_relationships"]
PRIORITY_SCORES = {"critical": 100, "high": 70, "medium": 40, "low": 10}
COMMERCIAL_MULTIPLIERS = {"high": 1.25, "normal": 1.0, "low": 0.75}
CONFLICT_WORDS = (
    "conflict",
    "mismatch",
    "discrepan",
    "ambiguous",
    "inconsistent",
    "contradict",
    "duplicate",
    "multiple",
)
CRITICAL_SUPPLIER_CAPABILITIES = {
    "pam": ("pam", "player account", "player_account", "platform_account"),
    "sportsbook": ("sportsbook", "sports book", "betting_engine", "betting engine"),
    "crm": ("crm", "customer relationship"),
    "gamification": ("gamification", "loyalty", "bonus_engine"),
    "game_aggregation": ("aggregation", "aggregator", "game_content", "game_aggregator"),
}


# ---------------------------------------------------------------------------
# Environment / small helpers
# ---------------------------------------------------------------------------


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
    if os.environ.get("COMPANY_SCRAPERS_DISABLE_DOTENV"):
        return
    root = Path(__file__).resolve().parents[1]
    for env_path in (root / ".env", root / "company_scrapers" / ".env"):
        _load_env_file(env_path)


def _d(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _l(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _norm_domain(value: Any) -> str:
    return str(value or "").strip().lower().rstrip(".")


def _safe_filename(domain: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "_", domain) or "unknown"


def _parse_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    if value is None or value == "":
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _parse_dt(value: Any) -> Optional[datetime]:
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
    return dt.astimezone(timezone.utc)


def _resolve_mode(explicit: Optional[str], config: Optional[Dict[str, Any]]) -> str:
    candidate = (
        explicit
        or _d(config).get("mode")
        or os.environ.get("EXA_RESEARCH_MODE")
        or "adaptive"
    )
    text = str(candidate).strip().lower()
    return text if text in MODES else "adaptive"


# ---------------------------------------------------------------------------
# Evidence extraction
# ---------------------------------------------------------------------------


def _collect_known_entities(
    evidence: Dict[str, Any],
    known_entities: Optional[Sequence[Any]] = None,
) -> List[Dict[str, Any]]:
    entities: List[Dict[str, Any]] = []
    seen = set()

    def add(value: Any) -> None:
        if isinstance(value, dict):
            name = str(value.get("name") or "").strip()
            entity_id = str(value.get("entity_id") or "").strip()
            if not name and not entity_id:
                return
            key = entity_id.casefold() or name.casefold()
            if key in seen:
                return
            seen.add(key)
            entities.append({
                "name": name or None,
                "entity_id": entity_id or None,
                "role": value.get("role"),
                "jurisdictions": [
                    str(item).strip()
                    for item in _l(value.get("jurisdictions"))
                    if str(item).strip()
                ][:20],
            })
        else:
            name = str(value or "").strip()
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                entities.append({"name": name, "entity_id": None, "role": None, "jurisdictions": []})

    for item in _l(known_entities):
        add(item)
    entity_resolution = _d(evidence.get("entity_resolution"))
    add(entity_resolution.get("primary_entity"))
    for entity in _l(entity_resolution.get("entities")):
        add(entity)
    return entities[:25]


def _previous_direction_states(
    evidence: Dict[str, Any],
    existing_exa_raw: Optional[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    states: Dict[str, Dict[str, Any]] = {}

    def merge(direction: Any, payload: Any, fallback_time: Any = None) -> None:
        name = str(direction or "").strip()
        if not name:
            return
        data = payload if isinstance(payload, dict) else {}
        status = str(data.get("status") or "").strip().lower() or None
        reason = data.get("reason")
        collected = (
            data.get("collected_at")
            or data.get("generated_at")
            or data.get("observed_at")
            or data.get("last_observed_at")
            or data.get("last_researched_at")
            or fallback_time
        )
        timestamp = _parse_dt(collected)
        current = states.get(name)
        candidate = {
            "status": status,
            "reason": reason,
            "collected_at": timestamp,
            "cost_dollars": data.get("cost_dollars"),
        }
        if current is None:
            states[name] = candidate
            return
        cur_dt = current.get("collected_at")
        if timestamp and (cur_dt is None or timestamp >= cur_dt):
            states[name] = candidate
        elif cur_dt is None and current.get("status") is None:
            states[name] = candidate

    if isinstance(existing_exa_raw, dict):
        top_collected = existing_exa_raw.get("collected_at")
        for query in _l(existing_exa_raw.get("queries")):
            if isinstance(query, dict):
                merge(query.get("direction"), query, top_collected)

    exa = _d(evidence.get("exa_research"))
    fallback = (
        _d(evidence.get("metadata")).get("generated_at")
        or exa.get("collected_at")
        or evidence.get("generated_at")
    )
    directions = exa.get("directions")
    if isinstance(directions, dict):
        for key, payload in directions.items():
            merge(_d(payload).get("direction") or key, payload, fallback)
    elif isinstance(directions, list):
        for payload in directions:
            if isinstance(payload, dict):
                merge(payload.get("direction"), payload, fallback)

    research_rows = evidence.get("research_directions")
    if isinstance(research_rows, dict):
        for key, payload in research_rows.items():
            merge(_d(payload).get("direction") or key, payload, fallback)
    elif isinstance(research_rows, list):
        for payload in research_rows:
            if isinstance(payload, dict):
                merge(payload.get("direction"), payload, fallback)

    return states


def _warnings_and_conflicts(evidence: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    texts: List[str] = []
    conflict_reasons: List[str] = []
    for section_name in ("entity_resolution", "provider_resolution", "regulatory", "exa_research"):
        section = _d(evidence.get(section_name))
        texts.extend(str(item) for item in _l(section.get("warnings")) if item)
        limits = section.get("limitations")
        if isinstance(limits, list):
            texts.extend(str(item) for item in limits if item)
    for claim in _l(_d(evidence.get("entity_resolution")).get("excluded_research_claims")):
        if isinstance(claim, dict):
            reason = claim.get("reason")
            if reason:
                texts.append(str(reason))
    # Keep warnings deterministic and bounded.
    unique_texts = sorted({text.strip() for text in texts if text and text.strip()})[:100]
    for text in unique_texts:
        low = text.lower()
        if any(word in low for word in CONFLICT_WORDS):
            conflict_reasons.append(text)
    return unique_texts, conflict_reasons


def _has_direction_conflict(direction: str, conflict_texts: Sequence[str]) -> Optional[str]:
    keywords = DIRECTION_POLICIES.get(direction, {}).get("keywords", ())
    for text in conflict_texts:
        low = text.lower()
        if any(keyword in low for keyword in keywords):
            return text
    return None


def _supplier_baseline(evidence: Dict[str, Any]) -> Dict[str, Any]:
    provider_resolution = _d(evidence.get("provider_resolution"))
    providers = _d(provider_resolution.get("providers"))
    coverage = _d(evidence.get("coverage"))
    return {
        "has_baseline": isinstance(provider_resolution.get("providers"), dict) and bool(providers),
        "provider_count": len(providers),
        "coverage_status": coverage.get("status"),
        "missing_capabilities": [],
    }


def _missing_supplier_capabilities(evidence: Dict[str, Any]) -> List[str]:
    providers = _d(_d(evidence.get("provider_resolution")).get("providers"))
    if not providers:
        return []
    observed_parts: List[str] = []
    for payload in providers.values():
        if not isinstance(payload, dict):
            continue
        observed_parts.append(str(payload.get("kind") or ""))
        observed_parts.append(str(payload.get("name") or ""))
        for key in ("roles", "components", "categories"):
            observed_parts.extend(str(item) for item in _l(payload.get(key)) if item)
    observed = " ".join(observed_parts).lower().replace("-", "_")
    missing: List[str] = []
    for capability, terms in CRITICAL_SUPPLIER_CAPABILITIES.items():
        if not any(term.replace(" ", " ") in observed for term in terms):
            missing.append(capability)
    return missing


def _missing_reason(direction: str, evidence: Dict[str, Any]) -> Optional[str]:
    entity = _d(evidence.get("entity_resolution"))
    regulatory = _d(evidence.get("regulatory"))

    if direction == "management":
        if not _l(entity.get("people")):
            return "missing_management"
        return None
    if direction == "funding":
        rounds = _l(_d(entity.get("funding")).get("funding_rounds"))
        if not rounds:
            return "missing_funding"
        return None
    if direction == "licenses":
        licenses = _l(entity.get("licenses"))
        records = _l(regulatory.get("records"))
        matches = _l(entity.get("regulatory_matches"))
        if not (licenses or records or matches):
            return "missing_license_evidence"
        return None
    if direction == "company_profile":
        primary = _d(entity.get("primary_entity"))
        entities = [item for item in _l(entity.get("entities")) if isinstance(item, dict)]
        if not (primary.get("name") or any(item.get("name") for item in entities)):
            return "missing_legal_entity"
        return None
    if direction == "technology_and_supplier_relationships":
        baseline = _supplier_baseline(evidence)
        if not baseline["has_baseline"]:
            return None
        missing = _missing_supplier_capabilities(evidence)
        baseline["missing_capabilities"] = missing
        if missing:
            return "missing_critical_supplier_categories"
        status = str(baseline.get("coverage_status") or "").lower()
        if status in {"restricted", "incomplete", "partial"}:
            return "restricted_coverage_supplier_gap"
        return None
    return None


def _tier_for(direction: str, reason: Optional[str], selected: bool) -> str:
    if not selected:
        return "L0"
    policy = DIRECTION_POLICIES.get(direction, {})
    tier = str(policy.get("default_tier") or "L2")
    if reason and "conflict" in reason:
        return "L3"
    return tier


def _freshness_days(direction: str, config: Optional[Dict[str, Any]]) -> float:
    overrides = _d(_d(config).get("freshness_days"))
    if direction in overrides:
        parsed = _parse_float(overrides.get(direction))
        if parsed is not None and parsed > 0:
            return parsed
    return float(DIRECTION_POLICIES.get(direction, {}).get("freshness_days") or 90)


def _resolve_budget(
    budget: Optional[Dict[str, Any]],
    config: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    budget = _d(budget)
    config = _d(config)
    _load_project_env()
    max_requests = _parse_int(
        budget.get("max_requests", config.get("max_requests", os.environ.get("EXA_MAX_REQUESTS_PER_COMPANY"))),
        DEFAULT_MAX_REQUESTS,
    )
    if max_requests is None:
        max_requests = DEFAULT_MAX_REQUESTS
    max_cost = _parse_float(
        budget.get("max_cost_dollars", config.get("max_cost_dollars", os.environ.get("EXA_MAX_COST_PER_COMPANY")))
    )
    cost_per_request = _parse_float(
        budget.get(
            "estimated_cost_per_request",
            config.get("estimated_cost_per_request", os.environ.get("EXA_ESTIMATED_COST_PER_REQUEST")),
        )
    )
    if cost_per_request is None or cost_per_request < 0:
        cost_per_request = DEFAULT_ESTIMATED_COST_PER_REQUEST
    used_requests = max(0, _parse_int(budget.get("used_requests"), 0) or 0)
    used_cost = max(0.0, _parse_float(budget.get("used_cost_dollars")) or 0.0)
    available_requests = max(0, max_requests - used_requests)
    if max_cost is not None:
        remaining_cost = max(0.0, max_cost - used_cost)
        if cost_per_request > 0:
            by_cost = int(remaining_cost // cost_per_request)
        else:
            by_cost = available_requests
        available_requests = min(available_requests, by_cost)
    return {
        "max_requests": max_requests,
        "max_cost_dollars": max_cost,
        "estimated_cost_per_request": round(cost_per_request, 6),
        "used_requests": used_requests,
        "used_cost_dollars": round(used_cost, 6),
        "available_requests": available_requests,
    }


# ---------------------------------------------------------------------------
# Main planner
# ---------------------------------------------------------------------------


def build_exa_research_plan(
    company_name: str,
    domain: str,
    *,
    evidence: Optional[Dict[str, Any]] = None,
    existing_report: Optional[Dict[str, Any]] = None,
    existing_exa_raw: Optional[Dict[str, Any]] = None,
    known_entities: Optional[Sequence[Any]] = None,
    budget: Optional[Dict[str, Any]] = None,
    commercial_priority: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a deterministic Exa research plan for one company."""
    _load_project_env()
    host = _norm_domain(domain)
    if not host:
        raise ValueError("domain is required")
    company = str(company_name or host).strip() or host
    merged_evidence: Dict[str, Any] = {}
    if isinstance(existing_report, dict):
        merged_evidence.update(existing_report)
    if isinstance(evidence, dict):
        merged_evidence.update(evidence)
    config = _d(config)
    resolved_mode = _resolve_mode(mode, config)
    current_time = (now or datetime.now(timezone.utc))
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    current_time = current_time.astimezone(timezone.utc)
    priority_label = str(
        commercial_priority
        or config.get("commercial_priority")
        or merged_evidence.get("commercial_priority")
        or DEFAULT_COMMERCIAL_PRIORITY
    ).strip().lower()
    if priority_label not in COMMERCIAL_MULTIPLIERS:
        priority_label = DEFAULT_COMMERCIAL_PRIORITY
    commercial_multiplier = COMMERCIAL_MULTIPLIERS[priority_label]

    warnings, conflict_texts = _warnings_and_conflicts(merged_evidence)
    # Only treat a direction as cached/fresh when the actual raw Exa artifact
    # is present in the current workspace. Historical derived claims in
    # Supabase cannot satisfy the analyzer if the raw queries are missing.
    previous_states = (
        _previous_direction_states(merged_evidence, existing_exa_raw)
        if isinstance(existing_exa_raw, dict)
        else {}
    )
    budget_state = _resolve_budget(budget, config)
    entities = _collect_known_entities(merged_evidence, known_entities)

    candidates: List[Tuple[int, int, Dict[str, Any]]] = []
    skipped: List[Dict[str, Any]] = []

    if resolved_mode == "legacy_four_directions":
        for order, direction in enumerate(BASELINE_DIRECTIONS):
            policy = DIRECTION_POLICIES[direction]
            selected = {
                "direction": direction,
                "label": policy["label"],
                "priority": policy["priority"],
                "tier": policy["default_tier"],
                "reason": "legacy_mode",
                "freshness_days": _freshness_days(direction, config),
                "previous_status": _d(previous_states.get(direction)).get("status"),
                "previous_collected_at": None,
                "age_days": None,
                "estimated_cost_dollars": budget_state["estimated_cost_per_request"],
                "commercial_value": priority_label,
                "score": 1000 - order,
            }
            candidates.append((-1000 + order, 0, selected))
        for direction in SUPPORTED_DIRECTIONS:
            if direction in BASELINE_DIRECTIONS:
                continue
            policy = DIRECTION_POLICIES[direction]
            skipped.append({
                "direction": direction,
                "label": policy["label"],
                "priority": policy["priority"],
                "tier": "L0",
                "reason": "legacy_mode_skips_selective_direction",
                "freshness_days": _freshness_days(direction, config),
            })
    else:
        for order, direction in enumerate(SUPPORTED_DIRECTIONS):
            policy = DIRECTION_POLICIES[direction]
            previous = _d(previous_states.get(direction))
            previous_status = previous.get("status")
            previous_dt = previous.get("collected_at")
            age_days = (
                round((current_time - previous_dt).total_seconds() / 86400.0, 3)
                if isinstance(previous_dt, datetime)
                else None
            )
            ttl = _freshness_days(direction, config)
            gap_reason = _missing_reason(direction, merged_evidence)
            conflict_text = _has_direction_conflict(direction, conflict_texts)
            selected_reason: Optional[str] = None
            conflict_metadata = None

            if conflict_text and direction != "technology_and_supplier_relationships":
                selected_reason = "conflicting_evidence"
                conflict_metadata = conflict_text
            elif gap_reason:
                selected_reason = gap_reason
            elif previous_status == "completed":
                if age_days is None:
                    selected_reason = "refresh_timestamp_unknown"
                elif age_days > ttl:
                    selected_reason = "stale_evidence"
                else:
                    skipped.append({
                        "direction": direction,
                        "label": policy["label"],
                        "priority": policy["priority"],
                        "tier": "L0",
                        "reason": "fresh_evidence",
                        "freshness_days": ttl,
                        "previous_status": previous_status,
                        "age_days": age_days,
                    })
                    continue
            elif direction == "technology_and_supplier_relationships":
                # selective direction only runs when deterministic baseline
                # reveals a capability/coverage gap; handled by gap_reason above.
                skipped.append({
                    "direction": direction,
                    "label": policy["label"],
                    "priority": policy["priority"],
                    "tier": "L0",
                    "reason": "no_deterministic_supplier_gap",
                    "freshness_days": ttl,
                    "previous_status": previous_status,
                    "age_days": age_days,
                })
                continue
            else:
                skipped.append({
                    "direction": direction,
                    "label": policy["label"],
                    "priority": policy["priority"],
                    "tier": "L0",
                    "reason": "existing_evidence_sufficient",
                    "freshness_days": ttl,
                    "previous_status": previous_status,
                    "age_days": age_days,
                })
                continue

            tier = _tier_for(direction, selected_reason, True)
            base_score = PRIORITY_SCORES.get(policy["priority"], 40)
            if selected_reason.startswith("conflicting"):
                base_score += 25
            elif selected_reason.startswith("missing"):
                base_score += 5
            elif selected_reason.startswith("stale") or selected_reason.startswith("refresh"):
                base_score += 10
            score = round(base_score * commercial_multiplier, 2)
            selected = {
                "direction": direction,
                "label": policy["label"],
                "priority": policy["priority"],
                "tier": tier,
                "reason": selected_reason,
                "freshness_days": ttl,
                "previous_status": previous_status,
                "previous_collected_at": (
                    previous_dt.isoformat() if isinstance(previous_dt, datetime) else None
                ),
                "age_days": age_days,
                "estimated_cost_dollars": budget_state["estimated_cost_per_request"],
                "commercial_value": priority_label,
                "score": score,
            }
            if conflict_metadata:
                selected["conflict_detail"] = str(conflict_metadata)[:300]
            candidates.append((-score, order, selected))

    # Apply budget by highest commercial/evidence score, preserving policy order
    # for execution of the selected subset.
    candidates.sort(key=lambda item: (item[0], item[1]))
    allowed = budget_state["available_requests"]
    selected_entries: List[Dict[str, Any]] = []
    budget_skipped: List[Dict[str, Any]] = []
    for index, (_, _, decision) in enumerate(candidates):
        if len(selected_entries) < allowed:
            selected_entries.append(decision)
        else:
            budget_skipped.append({
                "direction": decision["direction"],
                "label": decision["label"],
                "priority": decision["priority"],
                "tier": "L0",
                "reason": "budget_cap",
                "freshness_days": decision["freshness_days"],
                "would_tier": decision["tier"],
                "would_reason": decision["reason"],
                "score": decision["score"],
            })
    order_index = {name: idx for idx, name in enumerate(SUPPORTED_DIRECTIONS)}
    selected_entries.sort(key=lambda item: order_index.get(item["direction"], 99))
    skipped.extend(budget_skipped)
    skipped.sort(key=lambda item: order_index.get(item["direction"], 99))

    estimated_cost = round(
        len(selected_entries) * budget_state["estimated_cost_per_request"], 6
    )
    remaining_requests = max(0, allowed - len(selected_entries))
    provider_baseline = _supplier_baseline(merged_evidence)
    provider_baseline["missing_capabilities"] = _missing_supplier_capabilities(merged_evidence)
    plan = {
        "schema": SCHEMA,
        "domain": host,
        "company_name": company,
        "mode": resolved_mode,
        "generated_at": current_time.isoformat(),
        "commercial_priority": priority_label,
        "known_entities": entities,
        "policy": {
            "deterministic_first": True,
            "legacy_four_directions_available": True,
            "direction_policies": {
                name: {
                    "label": policy["label"],
                    "priority": policy["priority"],
                    "freshness_days": _freshness_days(name, config),
                    "default_tier": policy["default_tier"],
                }
                for name, policy in DIRECTION_POLICIES.items()
            },
        },
        "evidence_summary": {
            "known_entity_count": len(entities),
            "people_count": len(_l(_d(merged_evidence.get("entity_resolution")).get("people"))),
            "funding_round_count": len(
                _l(_d(_d(merged_evidence.get("entity_resolution")).get("funding")).get("funding_rounds"))
            ),
            "license_claim_count": len(_l(_d(merged_evidence.get("entity_resolution")).get("licenses"))),
            "regulatory_record_count": len(_l(_d(merged_evidence.get("regulatory")).get("records"))),
            "provider_baseline": provider_baseline,
            "coverage_status": _d(merged_evidence.get("coverage")).get("status"),
            "warning_count": len(warnings),
            "conflict_count": len(conflict_texts),
        },
        "budget": {
            **budget_state,
            "planned_requests": len(selected_entries),
            "remaining_requests_after_plan": remaining_requests,
            "estimated_plan_cost_dollars": estimated_cost,
        },
        "selected_directions": selected_entries,
        "skipped_directions": skipped,
        "selected_direction_names": [row["direction"] for row in selected_entries],
        "request_directions": [row["direction"] for row in selected_entries],
        "counts": {
            "evaluated": len(SUPPORTED_DIRECTIONS),
            "selected": len(selected_entries),
            "skipped": len(skipped),
            "paid_requests": len(selected_entries),
        },
        "estimated_cost_dollars": estimated_cost,
    }
    return plan


# ---------------------------------------------------------------------------
# Planner context loader for the pipeline
# ---------------------------------------------------------------------------


def load_exa_planner_context(
    domain: str,
    raw_dir: Path | str,
    analysis_dir: Path | str,
    *,
    use_supabase_history: Optional[bool] = None,
) -> Dict[str, Any]:
    """Load local/historical evidence for the planner without paid calls."""
    _load_project_env()
    host = _norm_domain(domain)
    raw_root = Path(raw_dir)
    analysis_root = Path(analysis_dir)
    existing_raw: Optional[Dict[str, Any]] = None
    evidence: Dict[str, Any] = {}

    raw_path = raw_root / f"exa_{_safe_filename(host)}.json"
    if raw_path.is_file():
        try:
            loaded = json.loads(raw_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_raw = loaded
        except Exception:  # noqa: BLE001
            existing_raw = None

    local_candidates = [
        analysis_root / "final_report.json",
        analysis_root / "exa_research.json",
    ]
    for candidate in local_candidates:
        if not candidate.is_file():
            continue
        try:
            loaded = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(loaded, dict):
            continue
        if candidate.name == "exa_research.json":
            evidence.setdefault("exa_research", loaded)
        else:
            evidence = loaded
            break

    if not evidence:
        flag = os.environ.get("EXA_PLANNER_USE_SUPABASE_HISTORY", "1")
        use_history = flag.strip().lower() not in {"0", "false", "no", "off"}
        if use_supabase_history is not None:
            use_history = bool(use_supabase_history)
        if use_history:
            try:
                from Intelligence.supabase_store import (
                    fetch_latest_report,
                    get_supabase_credentials,
                )

                url, key = get_supabase_credentials()
                if url and key:
                    historical = fetch_latest_report(host)
                    if isinstance(historical, dict):
                        evidence = historical
            except Exception as exc:  # noqa: BLE001 - history is optional
                logger.debug("Exa planner history lookup skipped (%s)", type(exc).__name__)

    known_entities = _collect_known_entities(evidence)
    return {
        "evidence": evidence,
        "existing_report": evidence or None,
        "existing_exa_raw": existing_raw,
        "known_entities": known_entities,
        "raw_exa_path": str(raw_path) if raw_path.is_file() else None,
    }


def write_exa_plan(
    plan: Dict[str, Any],
    raw_dir: Path | str,
    *,
    domain: str,
) -> Path:
    root = Path(raw_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"research_plan_exa_{_safe_filename(_norm_domain(domain))}.json"
    path.write_text(json.dumps(plan, indent=2, sort_keys=True, default=str), encoding="utf-8")
    return path
