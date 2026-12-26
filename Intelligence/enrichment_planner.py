"""Selective enrichment planner and reusable lookup cache.

Deterministic detections are free; paid research (Exa, additional regulator
calls, supplier research) should only be triggered for specific unresolved gaps.
The planner consumes already-derived analyzer/provider/catalogue/entity outputs
and returns a bounded, reviewable action list with cost classes, priorities,
cache hits and explicit "preserve unresolved" decisions.

It never performs network calls and never sends raw capture content anywhere.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from Intelligence.regulatory.routing import adapter_for_jurisdiction

SCHEMA = "enrichment_plan/1"
DEFAULT_CACHE_PATH = Path("data/enrichment_cache.json")
_MAX_ACTIONS = 60


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _compact(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def load_enrichment_cache(path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path is not None else DEFAULT_CACHE_PATH
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": "enrichment_cache/1", "games": {}, "providers": {}}
    if not isinstance(loaded, dict):
        return {"schema": "enrichment_cache/1", "games": {}, "providers": {}}
    loaded.setdefault("schema", "enrichment_cache/1")
    if not isinstance(loaded.get("games"), dict):
        loaded["games"] = {}
    if not isinstance(loaded.get("providers"), dict):
        loaded["providers"] = {}
    return loaded


def save_enrichment_cache(cache: Dict[str, Any], path: Optional[Path] = None) -> Path:
    target = Path(path) if path is not None else DEFAULT_CACHE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(cache, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return target


def lookup_cached_game(title: Any, cache: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(cache, dict):
        return None
    games = cache.get("games") if isinstance(cache.get("games"), dict) else {}
    key = _norm(title)
    if not key:
        return None
    for cache_key, value in games.items():
        if _norm(cache_key) == key or _compact(cache_key) == _compact(title):
            if isinstance(value, dict) and value.get("provider"):
                return value
    return None


def lookup_cached_provider(label: Any, cache: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(cache, dict):
        return None
    providers = cache.get("providers") if isinstance(cache.get("providers"), dict) else {}
    key = _norm(label)
    compact = _compact(label)
    if not key:
        return None
    for cache_key, value in providers.items():
        if _norm(cache_key) == key or _compact(cache_key) == compact:
            if isinstance(value, dict) and value.get("provider"):
                return value
    return None


def _action(
    *,
    kind: str,
    priority: str,
    cost_class: str,
    reason: str,
    targets: Iterable[Any],
    recommended_direction: Optional[str] = None,
    requires_approval: bool = False,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    target_list = list(targets)
    return {
        "action_id": f"{kind}:{_compact('|'.join(str(t) for t in target_list[:3]))[:80] or 'batch'}",
        "kind": kind,
        "priority": priority,
        "cost_class": cost_class,
        "reason": reason,
        "targets": target_list[:25],
        "target_count": len(target_list),
        "recommended_direction": recommended_direction,
        "requires_approval": bool(requires_approval),
        "metadata": metadata or {},
    }


def build_enrichment_plan(
    domain: str,
    results: Dict[str, Any],
    *,
    provider_resolution: Optional[Dict[str, Any]] = None,
    catalogue_resolution: Optional[Dict[str, Any]] = None,
    entity_resolution: Optional[Dict[str, Any]] = None,
    coverage: Optional[Dict[str, Any]] = None,
    scope_plan: Optional[Dict[str, Any]] = None,
    cache: Optional[Dict[str, Any]] = None,
    cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return a deterministic, selective research plan."""
    results = results if isinstance(results, dict) else {}
    provider_resolution = provider_resolution if isinstance(provider_resolution, dict) else (
        results.get("provider_resolution") if isinstance(results.get("provider_resolution"), dict) else {}
    )
    catalogue_resolution = catalogue_resolution if isinstance(catalogue_resolution, dict) else {}
    entity_resolution = entity_resolution if isinstance(entity_resolution, dict) else (
        results.get("entity_resolution") if isinstance(results.get("entity_resolution"), dict) else {}
    )
    coverage = coverage if isinstance(coverage, dict) else {}
    if cache is None:
        cache = load_enrichment_cache(cache_path)
    cache = cache if isinstance(cache, dict) else {"games": {}, "providers": {}}

    actions: List[Dict[str, Any]] = []
    cache_hits: List[Dict[str, Any]] = []
    preserve_unresolved: List[Dict[str, Any]] = []

    # --- Unresolved game cards -------------------------------------------
    contextual = results.get("contextual_evidence") if isinstance(results.get("contextual_evidence"), dict) else {}
    unresolved_games: Dict[str, Dict[str, Any]] = {}
    for card in contextual.get("game_cards") or []:
        if not isinstance(card, dict) or card.get("registry_provider"):
            continue
        title = str(card.get("title") or "").strip()
        if not title:
            continue
        key = _norm(title)
        entry = unresolved_games.setdefault(key, {
            "title": title,
            "game_ids": [],
            "provider_codes": [],
            "artwork_files": [],
            "candidates": [],
            "occurrences": 0,
        })
        entry["occurrences"] += 1
        if card.get("game_id") and str(card["game_id"]) not in entry["game_ids"]:
            entry["game_ids"].append(str(card["game_id"]))
        if card.get("provider_code") and str(card["provider_code"]) not in entry["provider_codes"]:
            entry["provider_codes"].append(str(card["provider_code"]))
        if card.get("artwork_file") and str(card["artwork_file"]) not in entry["artwork_files"]:
            entry["artwork_files"].append(str(card["artwork_file"]))
        resolution = card.get("catalogue_resolution") if isinstance(card.get("catalogue_resolution"), dict) else {}
        if resolution.get("candidates") and not entry["candidates"]:
            entry["candidates"] = resolution["candidates"][:5]

    untracked_unresolved = []
    for entry in unresolved_games.values():
        cached = lookup_cached_game(entry["title"], cache)
        if cached:
            cache_hits.append({"type": "game", "title": entry["title"], "provider": cached.get("provider")})
            actions.append(_action(
                kind="reuse_cached_game_mapping",
                priority="low",
                cost_class="free",
                reason="Unresolved game title has a previously reviewed cached mapping.",
                targets=[entry["title"]],
                metadata={"provider": cached.get("provider"), "cache_source": cached.get("source")},
            ))
            continue
        if entry["candidates"]:
            actions.append(_action(
                kind="review_ambiguous_game_candidate",
                priority="medium",
                cost_class="free",
                reason="Fuzzy title candidates are ambiguous; human review required before attribution.",
                targets=[entry["title"]],
                requires_approval=True,
                metadata={"candidates": entry["candidates"]},
            ))
            preserve_unresolved.append({
                "type": "game",
                "title": entry["title"],
                "reason": "ambiguous_fuzzy_candidates",
                "candidates": entry["candidates"],
            })
            continue
        if entry["game_ids"] or entry["provider_codes"] or entry["artwork_files"]:
            untracked_unresolved.append(entry)
        else:
            preserve_unresolved.append({"type": "game", "title": entry["title"], "reason": "insufficient_identifiers"})

    if untracked_unresolved:
        # Batch unresolved high-value games (with ids/artwork) into one targeted
        # research request rather than paying per card.
        prioritized = sorted(
            untracked_unresolved,
            key=lambda row: (
                0 if row["provider_codes"] else 1,
                0 if row["game_ids"] else 1,
                row["title"].casefold(),
            ),
        )
        actions.append(_action(
            kind="research_unresolved_games",
            priority="medium",
            cost_class="paid_exa",
            reason="Operator catalogue cards have game ids/artwork but no canonical registry match; research the shared game catalogue once.",
            targets=[
                {
                    "title": row["title"],
                    "game_ids": row["game_ids"][:3],
                    "provider_codes": row["provider_codes"][:3],
                    "artwork_files": row["artwork_files"][:3],
                }
                for row in prioritized
            ],
            recommended_direction="catalogue_lookup",
            requires_approval=True,
            metadata={"batch_size": len(prioritized)},
        ))

    # --- Unknown provider labels -----------------------------------------
    unknown_providers = []
    for name, row in (provider_resolution.get("providers") or {}).items():
        if not isinstance(row, dict):
            continue
        if row.get("in_registry") or row.get("kind") != "unresolved_provider":
            continue
        cached = lookup_cached_provider(name, cache)
        if cached:
            cache_hits.append({"type": "provider", "label": name, "provider": cached.get("provider")})
            actions.append(_action(
                kind="reuse_cached_provider_mapping",
                priority="low",
                cost_class="free",
                reason="Unknown operator provider label has a reviewed cached mapping.",
                targets=[name],
                metadata={"provider": cached.get("provider"), "cache_source": cached.get("source")},
            ))
        else:
            unknown_providers.append(name)
    if unknown_providers:
        actions.append(_action(
            kind="research_unknown_provider",
            priority="medium",
            cost_class="paid_exa",
            reason="Provider labels are not in the canonical registry; research once and propose candidate rules.",
            targets=sorted(unknown_providers)[:25],
            recommended_direction="provider_identification",
            requires_approval=True,
            metadata={"registry_version": provider_resolution.get("registry_version")},
        ))

    # --- Coverage / restricted site --------------------------------------
    coverage_status = str(coverage.get("status") or "")
    if coverage_status in {"restricted", "incomplete", "no_substantive_pages"}:
        actions.append(_action(
            kind="targeted_public_supplier_research",
            priority="high",
            cost_class="paid_exa",
            reason="Public site capture is restricted/incomplete; supplement with targeted public supplier disclosures and case studies.",
            targets=[f"coverage:{coverage_status}"],
            recommended_direction="technology_and_supplier_relationships",
            requires_approval=True,
            metadata={
                "restricted_captures": coverage.get("restricted_captures", 0),
                "substantive_page_coverage": coverage.get("substantive_page_coverage"),
            },
        ))
    elif coverage_status == "partial":
        actions.append(_action(
            kind="review_partial_coverage",
            priority="low",
            cost_class="free",
            reason="Some captures were partial/restricted; confirm whether missing scopes are material before enrichment.",
            targets=["coverage:partial"],
            metadata={"substantive_page_coverage": coverage.get("substantive_page_coverage")},
        ))

    # --- Licence claims lacking official verification --------------------
    # Do not propose lookups for regulator adapters already queried in this run.
    already_queried_sources = set()
    regulatory_result = results.get("regulatory") if isinstance(results.get("regulatory"), dict) else {}
    for item in regulatory_result.get("source_results") or []:
        if not isinstance(item, dict):
            continue
        source_id = str(item.get("source_id") or "").strip()
        status = str(item.get("status") or "").strip()
        if source_id and status in {"completed", "no_match", "unavailable", "error", "skipped"}:
            already_queried_sources.add(source_id)
    claimed_licences = []
    for row in entity_resolution.get("licenses") or []:
        if not isinstance(row, dict):
            continue
        if row.get("source_type") == "official_regulatory_register":
            continue
        if str(row.get("verification_status") or "") == "official_register_match":
            continue
        if row.get("license_number") or row.get("authority") or row.get("jurisdiction"):
            claimed_licences.append(row)
    if claimed_licences:
        routed: Dict[str, List[Dict[str, Any]]] = {}
        unrouted = []
        for row in claimed_licences:
            source_id = (
                adapter_for_jurisdiction(row.get("authority"))
                or adapter_for_jurisdiction(row.get("jurisdiction"))
            )
            if source_id:
                routed.setdefault(source_id, []).append({
                    "holder_name": row.get("holder_name"),
                    "license_number": row.get("license_number"),
                    "jurisdiction": row.get("jurisdiction"),
                    "authority": row.get("authority"),
                })
            else:
                unrouted.append({
                    "holder_name": row.get("holder_name"),
                    "license_number": row.get("license_number"),
                    "jurisdiction": row.get("jurisdiction"),
                    "authority": row.get("authority"),
                })
        for source_id, rows in sorted(routed.items()):
            if source_id in already_queried_sources:
                preserve_unresolved.append({
                    "type": "regulatory_claim",
                    "source_id": source_id,
                    "reason": "source_already_queried_this_run",
                    "claims": rows[:10],
                })
                continue
            actions.append(_action(
                kind="regulatory_lookup",
                priority="high",
                cost_class="free",
                reason="Licence claim from external research has no official register match yet; select the relevant regulator adapter.",
                targets=[source_id],
                requires_approval=True,
                metadata={"source_id": source_id, "claims": rows[:10]},
            ))
        if unrouted:
            actions.append(_action(
                kind="review_unrouted_licence_claims",
                priority="low",
                cost_class="free",
                reason="Licence claims exist but no reviewed regulator adapter matches their jurisdiction/authority.",
                targets=[row.get("jurisdiction") or row.get("authority") or "unknown" for row in unrouted[:10]],
                requires_approval=True,
                metadata={"claims": unrouted[:10]},
            ))

    # --- Corporate identity conflicts / unresolved entity ----------------
    entity_warnings = set(entity_resolution.get("warnings") or [])
    if "legal_entity_not_resolved" in entity_warnings:
        actions.append(_action(
            kind="entity_verification",
            priority="high",
            cost_class="paid_exa",
            reason="Primary legal entity was not resolved from available evidence; verify registered entity before attributing claims.",
            targets=[f"domain:{domain}"],
            recommended_direction="company_profile",
            requires_approval=True,
        ))
    if entity_resolution.get("excluded_research_claims"):
        preserve_unresolved.append({
            "type": "excluded_research_claims",
            "reason": "contaminated_same_name_claims_preserved_as_excluded",
            "count": len(entity_resolution.get("excluded_research_claims") or []),
        })

    # --- Ambiguous/generic technical signals -----------------------------
    for name, row in (provider_resolution.get("providers") or {}).items():
        if not isinstance(row, dict):
            continue
        if row.get("in_registry") and row.get("integration_confidence") == "low" and not row.get("first_party_observation"):
            preserve_unresolved.append({
                "type": "provider_signal",
                "provider": name,
                "reason": "low_confidence_generic_signal",
            })

    # --- Fifth Exa direction: supplier/technology relationships -----------
    existing_directions = set(
        ((results.get("exa_research") or {}).get("directions") or {}).keys()
        if isinstance(results.get("exa_research"), dict)
        and isinstance((results.get("exa_research") or {}).get("directions"), dict)
        else []
    )
    supplier_providers = []
    for name, row in (provider_resolution.get("providers") or {}).items():
        if not isinstance(row, dict) or not row.get("in_registry"):
            continue
        stages = row.get("relationship_stages") if isinstance(row.get("relationship_stages"), dict) else {}
        roles = set(row.get("roles") or [])
        is_supplier_role = bool(roles & {"game_content", "game_distribution", "live_casino", "platform", "pam", "sportsbook", "gamification"})
        if is_supplier_role and stages.get("technical_delivery") != "observed":
            supplier_providers.append(name)
        elif row.get("kind") == "unresolved_provider":
            supplier_providers.append(name)
    supplier_requested = False
    supplier_reasons = []
    if supplier_providers and "technology_and_supplier_relationships" not in existing_directions:
        supplier_requested = True
        supplier_reasons.append("supplier_evidence_is_catalogue_or_disclosure_only")
    if coverage_status in {"restricted", "incomplete", "no_substantive_pages"} and "technology_and_supplier_relationships" not in existing_directions:
        supplier_requested = True
        supplier_reasons.append("public_site_restricted_or_incomplete")
    if not supplier_requested and supplier_providers and "technology_and_supplier_relationships" not in existing_directions:
        # Selective: only when there are concrete supplier roles without technical proof.
        supplier_requested = bool(supplier_providers)

    research_requests = []
    if supplier_requested:
        research_requests.append({
            "direction": "technology_and_supplier_relationships",
            "provider": "exa",
            "selective": True,
            "reason": "; ".join(supplier_reasons) or "supplier_relationship_gap",
            "targets": sorted(set(supplier_providers))[:25],
            "requires_approval": True,
            "focus": [
                "PAM and sportsbook partnerships",
                "CRM and gamification implementations",
                "game aggregation agreements",
                "supplier case studies",
                "technology migrations",
                "commercial announcements",
            ],
        })

    priority_order = {"high": 0, "medium": 1, "low": 2}
    actions.sort(key=lambda row: (priority_order.get(row["priority"], 3), row["kind"], row["action_id"]))
    actions = actions[:_MAX_ACTIONS]

    by_kind: Dict[str, int] = {}
    by_cost: Dict[str, int] = {}
    by_priority: Dict[str, int] = {}
    for row in actions:
        by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1
        by_cost[row["cost_class"]] = by_cost.get(row["cost_class"], 0) + 1
        by_priority[row["priority"]] = by_priority.get(row["priority"], 0) + 1
    deterministic_providers = sum(
        1 for row in (provider_resolution.get("providers") or {}).values()
        if isinstance(row, dict) and row.get("in_registry") and row.get("relationship_stages", {}).get("technical_delivery") == "observed"
    )
    matched_cards = 0
    if isinstance(catalogue_resolution, dict):
        matched_cards = int(catalogue_resolution.get("matched") or 0)
    else:
        matched_cards = int((((contextual.get("game_cards_summary") or {}) if isinstance(contextual.get("game_cards_summary"), dict) else {}).get("matched_registry_cards") or 0))

    return {
        "schema": SCHEMA,
        "domain": str(domain or "").strip().lower(),
        "generated_at": _now_iso(),
        "policy": {
            "deterministic_first": True,
            "deterministic_providers_no_paid_research": deterministic_providers,
            "matched_games_no_paid_research": matched_cards,
            "paid_actions_require_review": True,
            "fifth_exa_direction_selective": True,
        },
        "summary": {
            "actions_total": len(actions),
            "paid_actions": sum(1 for row in actions if row["cost_class"] == "paid_exa"),
            "network_optional_actions": sum(1 for row in actions if row["cost_class"] == "network_optional"),
            "free_actions": sum(1 for row in actions if row["cost_class"] == "free"),
            "by_kind": dict(sorted(by_kind.items())),
            "by_cost_class": dict(sorted(by_cost.items())),
            "by_priority": dict(sorted(by_priority.items())),
            "cache_hits": len(cache_hits),
            "preserved_unresolved": len(preserve_unresolved),
            "supplier_relationship_research_requested": bool(research_requests),
            "already_queried_regulatory_sources": sorted(already_queried_sources),
        },
        "actions": actions,
        "research_requests": research_requests,
        "cache": {
            "games_entries": len(cache.get("games") or {}),
            "providers_entries": len(cache.get("providers") or {}),
            "hits": cache_hits[:50],
            "pending_review_targets": {
                "games": sorted({row["title"] for row in untracked_unresolved})[:50],
                "providers": sorted(unknown_providers)[:50],
            },
        },
        "preserved_unresolved": preserve_unresolved[:100],
        "warnings": [],
        "review_required": bool(actions),
    }
