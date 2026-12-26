"""Central provider resolution across technical, catalogue, contextual and research evidence.

The detection engine (``Promofy-Stack-Kit``) remains a deterministic observation
engine.  This module merges every observation of the same provider into one
canonical record so technical SDK delivery, operator disclosures, catalogue game
attribution and external research claims do not appear as conflicting duplicate
providers.

Relationship stages are kept separate from identification confidence:

* ``technical_delivery``      - client asset/endpoint observed on the site
* ``catalogue_observation``   - operator game card / storefront catalogue row
* ``operator_disclosure``     - operator-published studio list/filter mention
* ``named_game_attribution``  - game title/artwork/code linked to a studio
* ``external_claim``          - third-party research mentions a relationship
* ``commercial_contract``     - always ``unverified`` from passive signals

Passive evidence never proves a commercial contract; every provider record
requires review.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from Intelligence.catalogue_resolution import (
    load_registries,
    resolve_provider_name,
    resolve_studio_label,
)
from Intelligence.evidence import normalize_confidence

SCHEMA = "provider_resolution/1"

_GENERIC_LABELS = {
    "providers", "provider", "studios", "studio", "games", "game", "see all",
    "view all", "show all", "play now", "play", "now", "all", "all providers",
    "all studios", "filter", "launch", "spin", "more", "details", "learn more",
    "read more", "home", "casino", "sportsbook", "promotions", "loyalty",
    "terms", "support", "live chat", "login", "sign up",
}
_SUPPLIER_CONTEXT_RE = re.compile(
    r"\b(?:partner(?:ship|ed|s)?|integrat\w*|powered\s+by|supplier|provider|"
    r"agreement|collaborat\w*|case\s+study|platform\s+with|migration)\b",
    re.I,
)
_TECH_DISPLAY_NAMES = {
    "amazon-cloudfront": "Amazon CloudFront",
    "cloudflare-cdn": "Cloudflare",
    "font-awesome": "Font Awesome",
    "piwik-pro": "Piwik PRO",
    "jquery": "jQuery",
    "vue": "Vue.js",
    "google-tag-manager": "Google Tag Manager",
    "onetrust": "OneTrust",
    "new-relic": "New Relic",
    "survicate": "Survicate",
    "react": "React",
    "angular": "Angular",
}
_GAME_ROLES = {"game_content", "game_distribution", "live_casino", "jackpot_provider"}
_TECH_EVIDENCE_STATES = {"asset_delivered", "asset_revalidated", "endpoint_observed", "redirect_followed"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _display_tech_name(tech: str, registries: Dict[str, Any]) -> str:
    key = str(tech or "").strip().lower()
    if key in _TECH_DISPLAY_NAMES:
        return _TECH_DISPLAY_NAMES[key]
    resolved = resolve_provider_name(key, registries)
    if resolved:
        return resolved
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", key) if part) or key


def _provider_kind(provider_row: Dict[str, Any], tech_names: set) -> str:
    roles = set(provider_row.get("roles") or [])
    has_game = bool(roles & _GAME_ROLES)
    has_tech = bool(tech_names) or bool(roles - _GAME_ROLES - {"licensing_authority"})
    if has_game and has_tech:
        return "mixed"
    if has_game:
        return "game_supplier"
    if has_tech:
        return "technology_provider"
    if roles and roles <= {"licensing_authority"}:
        return "authority"
    if provider_row:
        return "technology_provider"
    return "unresolved_provider"


def _iter_exa_texts(exa: Any) -> Iterable[Tuple[str, str, str]]:
    """Yield (direction, text, citation_url) from bounded Exa content."""
    if not isinstance(exa, dict):
        return
    directions = exa.get("directions") if isinstance(exa.get("directions"), dict) else {}
    for name, section in directions.items():
        if not isinstance(section, dict) or section.get("status") != "completed":
            continue
        content = section.get("content") if isinstance(section.get("content"), dict) else {}
        parts: List[str] = []
        for key in ("summary", "recent_developments", "ownership", "details"):
            value = content.get(key)
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, str):
                        parts.append(item)
                    elif isinstance(item, dict):
                        parts.append(" ".join(str(v) for v in item.values() if isinstance(v, str)))
        text = " ".join(parts)[:24000]
        if not text.strip():
            continue
        citation = ""
        claims = section.get("claims") if isinstance(section.get("claims"), list) else []
        for claim in claims:
            if not isinstance(claim, dict):
                continue
            for item in claim.get("citations") or []:
                if isinstance(item, dict) and isinstance(item.get("url"), str):
                    citation = item["url"]
                    break
            if citation:
                break
        yield str(name), text, citation


def _mentions_provider(text: str, provider: str, aliases: List[str]) -> bool:
    candidates = [provider] + [a for a in aliases if a and len(a) >= 5]
    for candidate in candidates:
        if len(candidate) < 5:
            continue
        pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(candidate) + r"(?![A-Za-z0-9])", re.I)
        for match in pattern.finditer(text):
            window = text[max(0, match.start() - 140): match.end() + 140]
            if _SUPPLIER_CONTEXT_RE.search(window):
                return True
    return False


def _make_observation(
    *,
    provider: str,
    source: str,
    component: str,
    evidence_state: str,
    detail: Dict[str, Any],
    source_url: str = "",
    observed_at: str = "",
    page_scope: str = "",
    market_scope: str = "global",
    source_confidence: str = "medium",
    entity_match_confidence: str = "medium",
    review_required: bool = True,
) -> Dict[str, Any]:
    return {
        "provider": provider,
        "source": source,
        "component": component,
        "evidence_state": evidence_state,
        "source_url": source_url,
        "observed_at": observed_at or "",
        "page_scope": page_scope or "",
        "market_scope": market_scope or "global",
        "source_confidence": normalize_confidence(source_confidence, "medium"),
        "entity_match_confidence": normalize_confidence(entity_match_confidence, "medium"),
        "review_required": bool(review_required),
        "detail": detail,
    }


def _is_generic_label(label: str) -> bool:
    norm = _norm(label)
    return not norm or norm in _GENERIC_LABELS or len(norm) < 2


def build_provider_resolution(
    domain: str,
    results: Dict[str, Any],
    *,
    normalized_evidence: Optional[Dict[str, Any]] = None,
    catalogue: Optional[Dict[str, Any]] = None,
    observed_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve all provider observations into canonical provider records."""
    registries = load_registries()
    results = results if isinstance(results, dict) else {}
    observed = observed_at or _now_iso()
    observations: List[Dict[str, Any]] = []
    unresolved_labels: Dict[str, Dict[str, Any]] = {}
    warnings: set = set()

    def add_observation(
        provider: str,
        *,
        source: str,
        component: str,
        evidence_state: str,
        detail: Dict[str, Any],
        source_url: str = "",
        page_scope: str = "",
        market_scope: str = "global",
        source_confidence: str = "medium",
        entity_match_confidence: str = "medium",
        review_required: bool = True,
        observed_at_value: str = "",
    ) -> None:
        canonical = resolve_provider_name(provider, registries)
        if not canonical and provider:
            canonical = resolve_studio_label(provider, registries) or provider.strip()
        if not canonical or _is_generic_label(canonical):
            return
        observations.append(_make_observation(
            provider=canonical,
            source=source,
            component=component,
            evidence_state=evidence_state,
            detail=detail,
            source_url=source_url,
            observed_at=observed_at_value or observed,
            page_scope=page_scope,
            market_scope=market_scope,
            source_confidence=source_confidence,
            entity_match_confidence=entity_match_confidence,
            review_required=review_required,
        ))

    # 1. iGaming deterministic findings (game rows, assets, endpoints, credits).
    igaming = results.get("igaming_stack") if isinstance(results.get("igaming_stack"), dict) else {}
    for finding in igaming.get("findings") or []:
        if not isinstance(finding, dict):
            continue
        provider = str(finding.get("provider") or "").strip()
        if not provider:
            continue
        state = str(finding.get("state") or "unknown")
        component = str(finding.get("component") or "component")
        signals = finding.get("signals") if isinstance(finding.get("signals"), list) else []
        rule_ids = [
            str(signal.get("rule"))
            for signal in signals
            if isinstance(signal, dict) and signal.get("rule")
        ][:10]
        if state in _TECH_EVIDENCE_STATES:
            evidence_state = "technical_observation"
            source_conf = "high"
        elif state in {"request_blocked", "endpoint_blocked"}:
            evidence_state = "technical_observation"
            source_conf = "medium"
        elif state in {"endpoint_observed"}:
            evidence_state = "endpoint_observation"
            source_conf = "high"
        elif state in {"catalogue_pair", "json_catalogue_row"}:
            evidence_state = "catalogue_observation"
            source_conf = "high"
        elif state in {"title_hint"}:
            evidence_state = "catalogue_observation"
            source_conf = "medium"
        elif state in {"supplier_label", "attribution_text"}:
            evidence_state = "operator_disclosure"
            source_conf = "medium"
        else:
            evidence_state = "inferred_relationship"
            source_conf = "low"
        provider_kind_hint = "game_supplier" if str(finding.get("category") or "") == "game_content" else ""
        add_observation(
            provider,
            source="igaming_stack",
            component=component,
            evidence_state=evidence_state,
            detail={
                "state": state,
                "category": finding.get("category"),
                "scope": finding.get("scope"),
                "capture_id": finding.get("capture_id"),
                "rules": rule_ids,
                "kind_hint": provider_kind_hint,
            },
            page_scope=str(finding.get("scope") or ""),
            source_confidence=source_conf,
            entity_match_confidence="high",
        )

    # JSON storefront catalogue rows (matched/unknown supplier labels).
    json_catalogue = igaming.get("json_catalogue") if isinstance(igaming.get("json_catalogue"), dict) else {}
    for supplier in json_catalogue.get("suppliers") or []:
        label = str(supplier or "").strip()
        if not label or _is_generic_label(label):
            continue
        canonical = resolve_studio_label(label, registries)
        if canonical:
            add_observation(
                canonical,
                source="igaming_stack.json_catalogue",
                component="storefront_catalogue",
                evidence_state="catalogue_observation",
                detail={"supplier_label": label, "records": json_catalogue.get("records")},
                source_confidence="high",
                entity_match_confidence="medium",
            )
        else:
            unresolved_labels.setdefault(label, {
                "label": label,
                "sources": [],
                "occurrences": 0,
            })
            unresolved_labels[label]["sources"].append("igaming_stack.json_catalogue")
            unresolved_labels[label]["occurrences"] += 1

    # 2. Technology detector detections.
    tech = results.get("tech_stack") if isinstance(results.get("tech_stack"), dict) else {}
    tech_provider_names: Dict[str, set] = {}
    for raw_name in tech.get("detected_technologies") or []:
        display = _display_tech_name(str(raw_name), registries)
        canonical = resolve_provider_name(display, registries) or display
        tech_provider_names.setdefault(canonical, set()).add(str(raw_name))
        add_observation(
            canonical,
            source="tech_stack",
            component="technology_detection",
            evidence_state="technical_observation",
            detail={"technology": str(raw_name)},
            source_confidence="medium",
            entity_match_confidence="high",
        )

    # 3. Contextual operator disclosures (studio listings, filters, game cards).
    contextual = results.get("contextual_evidence") if isinstance(results.get("contextual_evidence"), dict) else {}
    for listing in contextual.get("provider_listings") or []:
        if not isinstance(listing, dict):
            continue
        label = str(listing.get("provider_label") or listing.get("label") or "").strip()
        if _is_generic_label(label):
            continue
        provider = (
            resolve_studio_label(listing.get("registry_provider"), registries)
            or resolve_studio_label(label, registries)
        )
        if not provider:
            unresolved_labels.setdefault(label, {"label": label, "sources": [], "occurrences": 0})
            unresolved_labels[label]["sources"].append("contextual_provider_listing")
            unresolved_labels[label]["occurrences"] += 1
            continue
        add_observation(
            provider,
            source="contextual_evidence.provider_listing",
            component=str(listing.get("listing_type") or "provider_listing"),
            evidence_state="operator_disclosure",
            detail={
                "label": label,
                "in_registry": bool(listing.get("in_registry")),
                "not_game_catalogue_evidence": True,
            },
            source_url=str(listing.get("page_url") or ""),
            page_scope=str(listing.get("scope") or ""),
            market_scope=str(listing.get("market_scope") or "global"),
            source_confidence="medium",
            entity_match_confidence="medium",
            observed_at_value=str(listing.get("observed_at") or ""),
        )
    for card in contextual.get("game_cards") or []:
        if not isinstance(card, dict):
            continue
        provider = resolve_provider_name(card.get("registry_provider"), registries)
        if not provider:
            continue
        resolution = card.get("catalogue_resolution") if isinstance(card.get("catalogue_resolution"), dict) else {}
        add_observation(
            provider,
            source="contextual_evidence.game_card",
            component="catalogue_game_card",
            evidence_state="catalogue_observation",
            detail={
                "title": card.get("title"),
                "game_id": card.get("game_id"),
                "provider_code": card.get("provider_code"),
                "match_basis": card.get("match_basis"),
                "canonical_game_id": card.get("canonical_game_id") or resolution.get("canonical_game_id"),
                "not_proof_of_playability": True,
            },
            source_url=str(card.get("page_url") or ""),
            page_scope=str(card.get("scope") or ""),
            market_scope=str(card.get("market_scope") or "global"),
            source_confidence="high",
            entity_match_confidence="medium",
            observed_at_value=str(card.get("observed_at") or ""),
        )
    for row in contextual.get("provider_filters") or []:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or "").strip()
        if _is_generic_label(label):
            continue
        provider = resolve_provider_name(row.get("registry_provider"), registries) or resolve_provider_name(label, registries)
        if not provider:
            unresolved_labels.setdefault(label, {"label": label, "sources": [], "occurrences": 0})
            unresolved_labels[label]["sources"].append("contextual_provider_filter")
            unresolved_labels[label]["occurrences"] += 1
            continue
        add_observation(
            provider,
            source="contextual_evidence.provider_filter",
            component="provider_filter_link",
            evidence_state="operator_disclosure",
            detail={
                "label": label,
                "reported_count": row.get("reported_count"),
                "filter_path": row.get("filter_path"),
            },
            source_url=str(row.get("page_url") or ""),
            source_confidence="high",
            entity_match_confidence="medium",
            observed_at_value=str(row.get("observed_at") or ""),
        )

    # 4. External research: supplier/technology relationship mentions only.
    exa = results.get("exa_research") if isinstance(results.get("exa_research"), dict) else {}
    exa_texts = list(_iter_exa_texts(exa))
    if exa_texts:
        # Restrict scanning to registry names/aliases and observed providers.
        observed_so_far = {row["provider"] for row in observations}
        for provider_row in registries.get("providers") or []:
            if not isinstance(provider_row, dict):
                continue
            provider = str(provider_row.get("name") or "").strip()
            if not provider or len(provider) < 5 and provider not in observed_so_far:
                continue
            aliases = [str(a) for a in (provider_row.get("aliases") or [])]
            for direction, text, citation in exa_texts:
                if not _mentions_provider(text, provider, aliases):
                    continue
                add_observation(
                    provider,
                    source="exa_research",
                    component="supplier_relationship_claim",
                    evidence_state="cited_external_claim" if citation else "uncited_external_claim",
                    detail={"direction": direction, "claim": "supplier_relationship_mention"},
                    source_url=citation,
                    source_confidence="medium" if citation else "low",
                    entity_match_confidence="low",
                )
                break
        # Also capture observed provider mentions even if alias <5 chars.
        for provider in sorted(observed_so_far):
            if any(row["provider"] == provider and row["source"] == "exa_research" for row in observations):
                continue
            provider_row = registries.get("provider_index", {}).get(provider) or {}
            aliases = [str(a) for a in (provider_row.get("aliases") or [])]
            for direction, text, citation in exa_texts:
                if not _mentions_provider(text, provider, aliases):
                    continue
                add_observation(
                    provider,
                    source="exa_research",
                    component="supplier_relationship_claim",
                    evidence_state="cited_external_claim" if citation else "uncited_external_claim",
                    detail={"direction": direction, "claim": "supplier_relationship_mention"},
                    source_url=citation,
                    source_confidence="medium" if citation else "low",
                    entity_match_confidence="low",
                )
                break

    # Normalized evidence contributes capture/scope provenance (no bodies).
    normalized_summary = None
    if isinstance(normalized_evidence, dict):
        summary = normalized_evidence.get("summary") if isinstance(normalized_evidence.get("summary"), dict) else {}
        normalized_summary = {
            "evidence_records": summary.get("evidence_records", 0),
            "first_party_hosts": summary.get("first_party_hosts", 0),
            "third_party_hosts": summary.get("third_party_hosts", 0),
            "scopes": summary.get("scopes", []),
        }

    # Merge observations into canonical provider records.
    by_provider: Dict[str, List[Dict[str, Any]]] = {}
    for observation in observations:
        by_provider.setdefault(observation["provider"], []).append(observation)

    providers: Dict[str, Dict[str, Any]] = {}
    for provider_name in sorted(by_provider):
        rows = by_provider[provider_name]
        registry_row = registries.get("provider_index", {}).get(provider_name) or {}
        tech_names = tech_provider_names.get(provider_name, set())
        # De-duplicate identical observation coordinates.
        unique_rows = []
        seen_keys = set()
        for row in rows:
            key = (
                row["source"], row["component"], row["evidence_state"],
                row["source_url"], json.dumps(row["detail"], sort_keys=True, default=str),
            )
            if key in seen_keys:
                continue
            seen_keys.add(key)
            unique_rows.append(row)
        rows = unique_rows

        sources = sorted({row["source"] for row in rows})
        evidence_states = sorted({row["evidence_state"] for row in rows})
        components = sorted({row["component"] for row in rows if row["component"]})
        scopes = sorted({row["page_scope"] for row in rows if row.get("page_scope")})
        markets = sorted({row["market_scope"] for row in rows if row.get("market_scope")})
        pages = sorted({row["source_url"] for row in rows if row.get("source_url") and row["source_url"].startswith("http")})
        technical_states = {
            "technical_observation", "endpoint_observation",
        }
        has_technical = any(
            row["source"] in {"igaming_stack", "tech_stack"}
            and row["evidence_state"] in technical_states
            and not (
                isinstance(row.get("detail"), dict)
                and row["detail"].get("state") in {"request_blocked", "endpoint_blocked"}
            )
            for row in rows
        )
        has_terminal_technical = any(
            row["source"] == "igaming_stack"
            and isinstance(row.get("detail"), dict)
            and row["detail"].get("state") in _TECH_EVIDENCE_STATES
            for row in rows
        )
        has_blocked_request = any(
            row["source"] == "igaming_stack"
            and isinstance(row.get("detail"), dict)
            and row["detail"].get("state") in {"request_blocked", "endpoint_blocked"}
            for row in rows
        )
        has_catalogue = any(
            row["evidence_state"] == "catalogue_observation"
            or (isinstance(row.get("detail"), dict) and row["detail"].get("state") in {"catalogue_pair", "json_catalogue_row"})
            for row in rows
        )
        has_operator_disclosure = any(row["evidence_state"] == "operator_disclosure" for row in rows)
        has_named_game = any(
            isinstance(row.get("detail"), dict)
            and (row["detail"].get("canonical_game_id") or row["detail"].get("match_basis") in {"title_rule", "provider_code_rule", "artwork_title_rule"})
            for row in rows
        )
        has_external = any(row["evidence_state"] in {"cited_external_claim", "uncited_external_claim"} for row in rows)

        if has_terminal_technical:
            deployment_status = "technically_observed"
        elif has_technical and rows and any(row["source"] == "tech_stack" for row in rows):
            deployment_status = "technically_observed"
        elif has_blocked_request:
            deployment_status = "request_blocked"
        elif has_catalogue:
            deployment_status = "catalogue_observed"
        elif has_operator_disclosure:
            deployment_status = "operator_disclosed"
        elif has_external:
            deployment_status = "external_claim_only"
        else:
            deployment_status = "observed_unclassified"

        if has_terminal_technical:
            integration_confidence = "high"
        elif has_technical or has_catalogue:
            integration_confidence = "medium"
        else:
            integration_confidence = "low"
        source_conf = "high" if any(row["source_confidence"] == "high" for row in rows) else (
            "medium" if any(row["source_confidence"] == "medium" for row in rows) else "low"
        )
        entity_conf = "high" if any(row["entity_match_confidence"] == "high" for row in rows) else (
            "medium" if any(row["entity_match_confidence"] == "medium" for row in rows) else "low"
        )
        kind = _provider_kind(registry_row, tech_names)
        if registry_row.get("roles") and set(registry_row["roles"]) <= _GAME_ROLES:
            kind = "game_supplier"
        elif registry_row.get("roles") and not set(registry_row["roles"]) & _GAME_ROLES:
            kind = "technology_provider"

        stages = {
            "technical_delivery": (
                "observed" if has_technical or has_terminal_technical else (
                    "attempted_blocked" if has_blocked_request else "not_observed"
                )
            ),
            "catalogue_observation": "observed" if has_catalogue else "not_observed",
            "operator_disclosure": "observed" if has_operator_disclosure else "not_observed",
            "named_game_attribution": "observed" if has_named_game else "not_observed",
            "external_claim": "observed" if has_external else "not_observed",
            "commercial_contract": "unverified",
        }
        providers[provider_name] = {
            "provider_id": str(registry_row.get("id") or "provider_" + _norm(provider_name).replace(" ", "_")),
            "name": provider_name,
            "canonical_name": provider_name,
            "aliases": sorted(set(registry_row.get("aliases") or []) | tech_names),
            "in_registry": bool(registry_row),
            "kind": kind,
            "roles": list(registry_row.get("roles") or []),
            "components": components,
            "sources": sources,
            "evidence_states": evidence_states,
            "observations": rows[:200],
            "evidence_refs": [
                f"{row['source']}:{row['component']}:{row['evidence_state']}"
                for row in rows[:60]
            ],
            "relationship_stages": stages,
            "deployment_status": deployment_status,
            "operator_listing_status": (
                "listed_by_operator_not_technically_confirmed"
                if has_operator_disclosure and not has_terminal_technical
                else "not_observed"
            ),
            "blocked_request_observed": has_blocked_request,
            "integration_confidence": integration_confidence,
            "source_confidence": source_conf,
            "entity_match_confidence": entity_conf,
            "confidence": "low" if "low" in {source_conf, entity_conf} else (
                "medium" if "medium" in {source_conf, entity_conf} else "high"
            ),
            "first_party_observation": any(row["source"] in {
                "igaming_stack", "tech_stack", "contextual_evidence.provider_listing",
                "contextual_evidence.game_card", "contextual_evidence.provider_filter",
            } for row in rows),
            "pages": pages[:50],
            "scopes": scopes,
            "markets": markets,
            "evidence_count": len(rows),
            "review_required": True,
        }

    # Unresolved provider labels for the enrichment planner (bounded).
    for label, info in list(unresolved_labels.items())[:100]:
        sources = sorted(set(info["sources"]))
        providers.setdefault(label, {
            "provider_id": "provider_unresolved_" + _norm(label).replace(" ", "_"),
            "name": label,
            "canonical_name": None,
            "aliases": [label],
            "in_registry": False,
            "kind": "unresolved_provider",
            "roles": [],
            "components": sources,
            "sources": sources,
            "evidence_states": ["operator_disclosure"],
            "observations": [],
            "evidence_refs": [f"{source}:unresolved_label" for source in sources],
            "relationship_stages": {
                "technical_delivery": "not_observed",
                "catalogue_observation": "not_observed",
                "operator_disclosure": "observed",
                "named_game_attribution": "not_observed",
                "external_claim": "not_observed",
                "commercial_contract": "unverified",
            },
            "deployment_status": "operator_disclosed",
            "operator_listing_status": "listed_by_operator_not_technically_confirmed",
            "blocked_request_observed": False,
            "integration_confidence": "low",
            "source_confidence": "medium",
            "entity_match_confidence": "low",
            "confidence": "low",
            "first_party_observation": True,
            "pages": [],
            "scopes": [],
            "markets": [],
            "evidence_count": info.get("occurrences", 0),
            "review_required": True,
        })

    matched = [row for row in providers.values() if row.get("in_registry")]
    technical = [row for row in providers.values() if row["relationship_stages"]["technical_delivery"] == "observed"]
    catalogue_only = [
        row for row in providers.values()
        if row.get("in_registry")
        and row["deployment_status"] in {"catalogue_observed", "operator_disclosed"}
    ]
    kinds: Dict[str, int] = {}
    for row in providers.values():
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
    source_counts: Dict[str, int] = {}
    for observation in observations:
        source_counts[observation["source"]] = source_counts.get(observation["source"], 0) + 1

    return {
        "schema": SCHEMA,
        "domain": str(domain or "").strip().lower(),
        "generated_at": observed,
        "registry_version": _rules_version(),
        "summary": {
            "providers_total": len(providers),
            "canonical_registry_providers": len(matched),
            "unresolved_provider_labels": sum(
                1 for row in providers.values() if row.get("kind") == "unresolved_provider"
            ),
            "technical_observation": len(technical),
            "catalogue_or_disclosure_only": len(catalogue_only),
            "commercial_contract_verified": 0,
            "by_kind": dict(sorted(kinds.items())),
            "observations": len(observations),
            "observation_sources": dict(sorted(source_counts.items())),
            "normalized_evidence": normalized_summary,
        },
        "providers": providers,
        "warnings": sorted(warnings) + (["commercial_contracts_never_verified_from_passive_evidence"] if providers else []),
        "limitations": [
            "Passive public observations identify deployed or disclosed components, not execution/volume or commercial contract status.",
            "Game cards and storefront catalogue rows are operator catalogue observations; they do not prove live playability or licence scope.",
            "Operator disclosures and external claims remain separate evidence states and require human review.",
        ],
        "review_required": bool(providers),
    }


def _rules_version() -> str:
    try:
        import hashlib
        path = Path(__file__).resolve().parents[1] / "Promofy-Stack-Kit" / "stack_evidence" / "rules.json"
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""
