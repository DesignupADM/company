"""Reusable game catalogue resolution against canonical provider/game registries.

The extraction analyzer records passive operator observations (game cards,
launch links, provider labels, filter links).  This module is the single place
that turns those observations into canonical provider/game attributions.

Resolution order is intentionally conservative:

1. Explicit provider attribution or canonical game id already present.
2. Operator/catalogue-scoped provider integration code mapping.
3. Exact game-title match against the reusable game registry.
4. Normalized artwork filename/directory match against game aliases.
5. High-confidence fuzzy candidate match, only when unique.
6. Otherwise unresolved (with review candidates) -- never a guessed provider.

Mappings learned once in ``game_registry.json`` apply to every operator, while
operator-specific codes live in ``provider_code_mappings.json`` and are never
assumed global.
"""
from __future__ import annotations

import difflib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA = "catalogue_resolution/1"

REGISTRY_DIR = (
    Path(__file__).resolve().parents[1]
    / "Promofy-Stack-Kit"
    / "stack_evidence"
)
_RULES_PATH = REGISTRY_DIR / "rules.json"
_GAME_REGISTRY_PATH = REGISTRY_DIR / "game_registry.json"
_PROVIDER_REGISTRY_PATH = REGISTRY_DIR / "provider_registry.json"
_CODE_MAPPINGS_PATH = REGISTRY_DIR / "provider_code_mappings.json"

_FUZZY_CANDIDATE_THRESHOLD = 0.78
_FUZZY_MATCH_THRESHOLD = 0.92


def _norm(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _compact(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _slug(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").casefold()).strip("-")


def _normalize_domain(domain: Any) -> str:
    text = str(domain or "").strip().lower().rstrip(".")
    if text.startswith("www."):
        text = text[4:]
    return text


def _load_json(path: Path, fallback: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


@lru_cache(maxsize=8)
def _load_registries_cached(registry_dir: str) -> Dict[str, Any]:
    root = Path(registry_dir)
    rules = _load_json(root / "rules.json", [])
    game_registry = _load_json(root / "game_registry.json", {"games": []})
    provider_registry = _load_json(root / "provider_registry.json", {"providers": []})
    code_mappings = _load_json(root / "provider_code_mappings.json", {"global": {}, "operators": {}})

    if not isinstance(game_registry, dict) or not isinstance(game_registry.get("games"), list):
        game_registry = {"games": []}
    if not isinstance(provider_registry, dict) or not isinstance(provider_registry.get("providers"), list):
        provider_registry = {"providers": []}
    if not isinstance(code_mappings, dict):
        code_mappings = {"global": {}, "operators": {}}
    if not isinstance(rules, list):
        rules = []

    # Fallback to rules.json when derived registries are absent.
    providers = list(provider_registry.get("providers") or [])
    games = list(game_registry.get("games") or [])
    if not providers:
        providers = _providers_from_rules(rules)
    if not games:
        games = _games_from_rules(rules)

    provider_by_norm: Dict[str, str] = {}
    provider_by_compact: Dict[str, str] = {}
    studio_by_norm: Dict[str, str] = {}
    studio_by_compact: Dict[str, str] = {}
    provider_index: Dict[str, Dict[str, Any]] = {}
    for row in providers:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        provider_index[name] = row
        provider_by_norm[_norm(name)] = name
        provider_by_compact[_compact(name)] = name
        aliases = [name] + [str(a) for a in (row.get("aliases") or [])]
        studio_aliases = [name] + [str(a) for a in (row.get("studio_aliases") or row.get("aliases") or [])]
        for alias in aliases:
            if _norm(alias):
                provider_by_norm.setdefault(_norm(alias), name)
            if _compact(alias):
                provider_by_compact.setdefault(_compact(alias), name)
        for alias in studio_aliases:
            if _norm(alias):
                studio_by_norm.setdefault(_norm(alias), name)
            if _compact(alias):
                studio_by_compact.setdefault(_compact(alias), name)

    game_by_alias_norm: Dict[str, Dict[str, Any]] = {}
    game_by_alias_compact: Dict[str, Dict[str, Any]] = {}
    game_by_artwork: Dict[str, Dict[str, Any]] = {}
    game_by_id: Dict[str, Dict[str, Any]] = {}
    for row in games:
        if not isinstance(row, dict):
            continue
        provider = resolve_provider_name(str(row.get("provider") or ""), {"provider_by_norm": provider_by_norm, "provider_by_compact": provider_by_compact}) or str(row.get("provider") or "")
        normalized_row = {**row, "provider": provider}
        if row.get("id"):
            game_by_id[str(row["id"])] = normalized_row
        titles = [str(row.get("title") or "")] + [str(a) for a in (row.get("aliases") or [])]
        for alias in titles:
            if _norm(alias):
                game_by_alias_norm.setdefault(_norm(alias), normalized_row)
            if _compact(alias):
                game_by_alias_compact.setdefault(_compact(alias), normalized_row)
        slugs = [str(row.get("title") or "")] + [str(a) for a in (row.get("aliases") or [])] + [str(s) for s in (row.get("artwork_slugs") or [])]
        for slug in slugs:
            for key in (_compact(slug), _slug(slug)):
                if key:
                    game_by_artwork.setdefault(key, normalized_row)

    operator_codes_raw = code_mappings.get("operators") if isinstance(code_mappings.get("operators"), dict) else {}
    operator_codes = {
        _normalize_domain(domain): {str(code).strip().casefold(): str(provider) for code, provider in (mapping or {}).items() if str(code).strip()}
        for domain, mapping in operator_codes_raw.items()
        if isinstance(mapping, dict)
    }
    global_codes = {
        str(code).strip().casefold(): str(provider)
        for code, provider in (code_mappings.get("global") or {}).items()
        if str(code).strip()
    }
    # Keep registry studio codes only as an explicitly unconfirmed hint.  They
    # are NOT applied automatically without an operator-scoped mapping.
    rule_codes: Dict[str, Dict[str, str]] = {}
    for row in rules:
        if not isinstance(row, dict) or row.get("kind") != "studio":
            continue
        provider = str(row.get("provider") or "").strip()
        for code in row.get("codes") or []:
            if isinstance(code, str) and code.strip() and provider:
                rule_codes.setdefault(provider, {})[code.strip().casefold()] = provider

    return {
        "rules": rules,
        "providers": providers,
        "games": games,
        "provider_index": provider_index,
        "provider_by_norm": provider_by_norm,
        "provider_by_compact": provider_by_compact,
        "studio_by_norm": studio_by_norm,
        "studio_by_compact": studio_by_compact,
        "game_by_alias_norm": game_by_alias_norm,
        "game_by_alias_compact": game_by_alias_compact,
        "game_by_artwork": game_by_artwork,
        "game_by_id": game_by_id,
        "operator_codes": operator_codes,
        "global_codes": global_codes,
        "rule_codes": rule_codes,
        "code_mappings": code_mappings,
    }


def _providers_from_rules(rules: List[Any]) -> List[Dict[str, Any]]:
    providers: Dict[str, Dict[str, Any]] = {}
    for row in rules:
        if not isinstance(row, dict) or row.get("kind") == "json":
            continue
        name = str(row.get("provider") or "").strip()
        if not name:
            continue
        item = providers.setdefault(name, {"id": "provider_" + _norm(name).replace(" ", "_"), "name": name, "aliases": [], "studio_aliases": [], "roles": [], "rule_ids": []})
        if name not in item["aliases"]:
            item["aliases"].append(name)
        if row.get("role") and row["role"] not in item["roles"]:
            item["roles"].append(row["role"])
        item["rule_ids"].append(row.get("id"))
        if row.get("kind") in ("studio", "title", "credit"):
            for alias in str(row.get("pattern") or "").split(","):
                alias = alias.strip()
                if alias and alias not in item["aliases"]:
                    item["aliases"].append(alias)
                if alias and row.get("kind") in ("studio", "credit") and alias not in item["studio_aliases"]:
                    item["studio_aliases"].append(alias)
    return [providers[name] for name in sorted(providers)]


def _games_from_rules(rules: List[Any]) -> List[Dict[str, Any]]:
    games = []
    for row in rules:
        if not isinstance(row, dict) or row.get("kind") != "title":
            continue
        aliases = [a.strip() for a in str(row.get("pattern") or "").split(",") if a.strip()]
        if not aliases:
            continue
        games.append({
            "id": "game_" + _norm(aliases[0]).replace(" ", "_"),
            "title": aliases[0],
            "provider": row.get("provider") or "",
            "aliases": aliases,
            "artwork_slugs": [_slug(aliases[0])],
            "source": row.get("source") or "",
        })
    return games


def load_registries(registry_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load cached registries (safe to call from any analyzer)."""
    return _load_registries_cached(str(Path(registry_dir) if registry_dir else REGISTRY_DIR))


def clear_registry_cache() -> None:
    _load_registries_cached.cache_clear()


def resolve_provider_name(label: Any, registries: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Resolve a label/stub to a canonical provider name when safe."""
    if not isinstance(label, str) or not label.strip():
        return None
    regs = registries or load_registries()
    text = label.strip()
    compact = _compact(text)
    if not compact:
        return None
    match = regs["provider_by_norm"].get(_norm(text)) or regs["provider_by_compact"].get(compact)
    if match:
        return match
    if len(compact) < 4:
        return None
    # Provider logos often abbreviate studio names (NOLIMIT -> Nolimit City).
    best = None
    best_ratio = 0.0
    for alias_compact, provider in regs["provider_by_compact"].items():
        if len(alias_compact) < len(compact):
            continue
        if alias_compact.startswith(compact):
            ratio = len(compact) / max(1, len(alias_compact))
            if ratio >= 0.6 and ratio > best_ratio:
                best = provider
                best_ratio = ratio
    return best


def resolve_studio_label(label: Any, registries: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Resolve a studio/provider display label (studio aliases first)."""
    if not isinstance(label, str) or not label.strip():
        return None
    regs = registries or load_registries()
    compact = _compact(label)
    match = regs["studio_by_norm"].get(_norm(label)) or regs["studio_by_compact"].get(compact)
    if match:
        return match
    return resolve_provider_name(label, regs)


def operator_code_map(domain: Any, registries: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Return operator-scoped code mappings (plus any reviewed global map)."""
    regs = registries or load_registries()
    normalized = _normalize_domain(domain)
    operators = regs["operator_codes"]
    mapping = dict(regs.get("global_codes") or {})
    if normalized in operators:
        mapping.update(operators[normalized])
    else:
        # Allow registrable parent-domain lookup only when explicitly mapped.
        for key, value in operators.items():
            if normalized.endswith("." + key):
                mapping.update(value)
                break
    return mapping


def resolve_provider_code(code: Any, domain: Any, registries: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], bool]:
    """Return (provider, operator_scoped) for a provider code."""
    if not isinstance(code, str) or not code.strip():
        return None, False
    regs = registries or load_registries()
    key = code.strip().casefold()
    scoped = operator_code_map(domain, regs)
    if key in scoped:
        return scoped[key], True
    if key in (regs.get("global_codes") or {}):
        return regs["global_codes"][key], False
    return None, False


def _fuzzy_candidates(title: str, registries: Dict[str, Any], limit: int = 5) -> List[Dict[str, Any]]:
    compact = _compact(title)
    if len(compact) < 4:
        return []
    scored: List[Tuple[float, Dict[str, Any]]] = []
    seen_game_ids = set()
    for game in registries["games"]:
        if not isinstance(game, dict):
            continue
        game_id = str(game.get("id") or game.get("title") or "")
        if game_id in seen_game_ids:
            continue
        best = 0.0
        for alias in [game.get("title")] + list(game.get("aliases") or []):
            candidate = _compact(alias)
            if not candidate:
                continue
            if candidate == compact:
                best = 1.0
                break
            score = difflib.SequenceMatcher(None, compact, candidate).ratio()
            if score > best:
                best = score
        if best >= _FUZZY_CANDIDATE_THRESHOLD:
            seen_game_ids.add(game_id)
            scored.append((best, game))
    scored.sort(key=lambda item: (-item[0], str(item[1].get("title") or "")))
    output = []
    for score, game in scored[:limit]:
        output.append({
            "game_id": game.get("id"),
            "title": game.get("title"),
            "provider": game.get("provider"),
            "score": round(score, 3),
        })
    return output


def resolve_game_card(
    card: Dict[str, Any],
    domain: str,
    registries: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve a single extracted game card into a canonical attribution."""
    regs = registries or load_registries()
    card = card if isinstance(card, dict) else {}
    title = str(card.get("title") or "").strip()
    artwork_file = str(card.get("artwork_file") or "").strip()
    artwork_slug = str(card.get("artwork_slug") or "").strip()
    artwork_path = str(card.get("artwork_path") or "").strip()
    provider_code = str(card.get("provider_code") or "").strip()
    existing_basis = str(card.get("match_basis") or "")
    existing_provider = resolve_provider_name(card.get("registry_provider"), regs) or (str(card.get("registry_provider") or "").strip() or None)

    explicit_provider = resolve_provider_name(
        card.get("explicit_provider") or card.get("supplier") or "", regs
    )
    canonical_game = None
    explicit_game_id = str(card.get("canonical_game_id") or "").strip()
    if explicit_game_id and explicit_game_id in regs["game_by_id"]:
        canonical_game = regs["game_by_id"][explicit_game_id]

    title_game = (
        regs["game_by_alias_norm"].get(_norm(title))
        or regs["game_by_alias_compact"].get(_compact(title))
    )
    artwork_game = None
    if artwork_slug:
        artwork_game = (
            regs["game_by_artwork"].get(_compact(artwork_slug))
            or regs["game_by_artwork"].get(_slug(artwork_slug))
        )
    if not artwork_game and artwork_file:
        stem = Path(artwork_file).stem
        artwork_game = (
            regs["game_by_artwork"].get(_compact(stem))
            or regs["game_by_artwork"].get(_slug(stem))
        )
    if not artwork_game and artwork_path:
        for segment in reversed([s for s in str(artwork_path).split("/") if s]):
            candidate = Path(segment).stem if "." in segment else segment
            artwork_game = (
                regs["game_by_artwork"].get(_compact(candidate))
                or regs["game_by_artwork"].get(_slug(candidate))
            )
            if artwork_game:
                break

    code_provider, code_scoped = resolve_provider_code(provider_code, domain, regs) if provider_code else (None, False)
    explicit_scoped_mapping = None
    if provider_code and code_provider and code_scoped:
        explicit_scoped_mapping = {
            "code": provider_code,
            "provider": code_provider,
            "domain": _normalize_domain(domain),
        }

    candidates = _fuzzy_candidates(title, regs) if title else []
    resolution_status = "unresolved"
    resolution_basis = ""
    provider: Optional[str] = None
    game = title_game or artwork_game or canonical_game
    conflict: Optional[Dict[str, Any]] = None

    # 1. Explicit canonical id/provider attribution.
    if canonical_game:
        provider = resolve_provider_name(canonical_game.get("provider"), regs) or canonical_game.get("provider")
        resolution_status = "matched"
        resolution_basis = "canonical_game_id"
    elif explicit_provider:
        provider = explicit_provider
        resolution_status = "matched"
        resolution_basis = "explicit_provider_attribution"
    else:
        # 2. Operator-scoped provider code + exact title cross-check.
        strongly_scoped = bool(explicit_scoped_mapping)
        if strongly_scoped and title_game:
            title_provider = resolve_provider_name(title_game.get("provider"), regs) or title_game.get("provider")
            if title_provider and code_provider and _norm(title_provider) != _norm(code_provider):
                conflict = {
                    "type": "provider_code_title_conflict",
                    "provider_code": provider_code,
                    "code_provider": code_provider,
                    "title_provider": title_provider,
                    "title": title,
                }
                provider = None
                resolution_status = "ambiguous"
                resolution_basis = "operator_code_title_conflict"
            else:
                provider = title_provider or code_provider
                resolution_status = "matched"
                resolution_basis = "operator_provider_code_and_title"
        elif strongly_scoped and code_provider:
            provider = code_provider
            resolution_status = "matched"
            resolution_basis = "operator_provider_code"
        elif title_game:
            provider = resolve_provider_name(title_game.get("provider"), regs) or title_game.get("provider")
            resolution_status = "matched"
            resolution_basis = "exact_title_alias"
        elif artwork_game:
            provider = resolve_provider_name(artwork_game.get("provider"), regs) or artwork_game.get("provider")
            resolution_status = "matched"
            resolution_basis = "artwork_alias"
        elif existing_provider and existing_basis in {
            "artwork_provider_hint", "provider_code_rule",
            "artwork_title_rule", "title_rule", "operator_provider_field",
        }:
            provider = existing_provider
            resolution_status = "matched"
            resolution_basis = "existing_extraction_hint"
        elif candidates:
            top = candidates[0]
            second = candidates[1] if len(candidates) > 1 else None
            unique_top = (
                top["score"] >= _FUZZY_MATCH_THRESHOLD
                and (
                    second is None
                    or second["score"] < top["score"] - 0.03
                    or _norm(second.get("provider")) == _norm(top.get("provider"))
                )
            )
            if unique_top:
                provider = resolve_provider_name(top.get("provider"), regs) or top.get("provider")
                resolution_status = "matched"
                resolution_basis = "fuzzy_title_candidate"
                game = regs["game_by_id"].get(str(top.get("game_id") or ""))
            else:
                provider = None
                resolution_status = "ambiguous"
                resolution_basis = "fuzzy_candidates_need_review"

    if provider and game is None:
        # Link to canonical game row when the resolved provider and title match.
        if title_game and _norm(title_game.get("provider")) == _norm(provider):
            game = title_game

    confidence = "high" if resolution_status == "matched" and resolution_basis in {
        "canonical_game_id", "explicit_provider_attribution",
        "operator_provider_code_and_title", "operator_provider_code", "exact_title_alias",
    } else "medium" if resolution_status == "matched" else "low"

    return {
        "status": resolution_status,
        "basis": resolution_basis or "unresolved",
        "provider": provider,
        "canonical_game_id": str(game.get("id") or "") if isinstance(game, dict) else "",
        "canonical_title": str(game.get("title") or "") if isinstance(game, dict) else "",
        "candidates": candidates,
        "conflict": conflict,
        "operator_code_mapping": explicit_scoped_mapping,
        "provider_code_unscoped_hint": bool(provider_code and not code_provider and provider_code.casefold() in {
            code for mapping in regs.get("rule_codes", {}).values() for code in mapping
        }),
        "confidence": confidence,
        "review_required": resolution_status != "matched" or bool(conflict),
    }


def apply_resolution_to_card(
    card: Dict[str, Any],
    resolution: Dict[str, Any],
) -> Dict[str, Any]:
    """Update a contextual game-card dict with resolved canonical fields."""
    if not isinstance(card, dict):
        return card
    provider = resolution.get("provider")
    card["catalogue_resolution"] = resolution
    card["canonical_game_id"] = resolution.get("canonical_game_id") or card.get("canonical_game_id") or ""
    card["canonical_title"] = resolution.get("canonical_title") or card.get("canonical_title") or ""
    if provider:
        card["registry_provider"] = provider
        card["provider"] = provider
        card["in_registry"] = True
        card["confidence"] = "high" if resolution.get("confidence") == "high" else "medium"
    else:
        if resolution.get("status") == "ambiguous":
            card["registry_provider"] = None
            card["provider"] = card.get("provider_code") or resolution.get("candidates", [{}])[0].get("provider") or ""
            card["in_registry"] = False
            card["confidence"] = "low"
        else:
            card["registry_provider"] = None
            card["provider"] = card.get("provider_code") or ""
            card["in_registry"] = False
            card["confidence"] = "low"
    if resolution.get("basis") != "existing_extraction_hint":
        legacy_basis = {
            "exact_title_alias": "title_rule",
            "operator_provider_code_and_title": "title_rule",
            "operator_provider_code": "provider_code_rule",
            "artwork_alias": "artwork_title_rule",
            "fuzzy_title_candidate": "fuzzy_title_candidate",
            "canonical_game_id": card.get("match_basis") or "title_rule",
            "explicit_provider_attribution": "explicit_provider_attribution",
        }.get(resolution.get("basis"))
        if legacy_basis and provider:
            card["match_basis"] = legacy_basis
    card["review_required"] = bool(resolution.get("review_required"))
    return card


def summarize_game_cards(cards: List[Dict[str, Any]]) -> Dict[str, Any]:
    matched = [card for card in cards if isinstance(card, dict) and card.get("registry_provider")]
    providers = sorted({str(card.get("registry_provider")) for card in matched})
    basis_counts: Dict[str, int] = {}
    resolution_basis_counts: Dict[str, int] = {}
    resolution_status_counts: Dict[str, int] = {}
    fuzzy_candidates = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        legacy = card.get("match_basis")
        if legacy:
            basis_counts[str(legacy)] = basis_counts.get(str(legacy), 0) + 1
        resolution = card.get("catalogue_resolution") if isinstance(card.get("catalogue_resolution"), dict) else {}
        status = str(resolution.get("status") or ("matched" if card.get("registry_provider") else "unresolved"))
        resolution_status_counts[status] = resolution_status_counts.get(status, 0) + 1
        basis = str(resolution.get("basis") or "")
        if basis:
            resolution_basis_counts[basis] = resolution_basis_counts.get(basis, 0) + 1
        if resolution.get("status") == "ambiguous" and resolution.get("candidates"):
            fuzzy_candidates.append({
                "title": card.get("title"),
                "candidates": resolution.get("candidates")[:3],
            })
    return {
        "cards_found": len(cards),
        "unique_titles": len({_norm(card.get("title")) for card in cards if isinstance(card, dict)}),
        "matched_registry_cards": len(matched),
        "unresolved_cards": len(cards) - len(matched),
        "providers": providers,
        "match_basis_counts": dict(sorted(basis_counts.items())),
        "resolution_status_counts": dict(sorted(resolution_status_counts.items())),
        "resolution_basis_counts": dict(sorted(resolution_basis_counts.items())),
        "game_registry_matches": sum(1 for card in cards if isinstance(card, dict) and card.get("canonical_game_id")),
        "operator_code_mappings_applied": sum(
            1 for card in cards
            if isinstance(card, dict)
            and isinstance(card.get("catalogue_resolution"), dict)
            and card["catalogue_resolution"].get("operator_code_mapping")
        ),
        "ambiguous_candidates": fuzzy_candidates[:25],
    }


def resolve_contextual_result(
    contextual: Dict[str, Any],
    domain: str,
    registries: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve all game cards/filters/listings in a contextual analyzer result."""
    if not isinstance(contextual, dict):
        return {"schema": SCHEMA, "domain": domain, "cards_processed": 0}
    regs = registries or load_registries()
    cards = contextual.get("game_cards") if isinstance(contextual.get("game_cards"), list) else []
    resolved_cards = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        existing = card.get("catalogue_resolution")
        if isinstance(existing, dict) and existing.get("basis"):
            # Already resolved during extraction; keep the original basis
            # (operator code vs exact title) instead of collapsing it to
            # "canonical_game_id" on a second pass.
            resolved_cards.append(card)
            continue
        resolution = resolve_game_card(card, domain, regs)
        resolved_cards.append(apply_resolution_to_card(card, resolution))
    contextual["game_cards"] = resolved_cards
    contextual["game_cards_summary"] = summarize_game_cards(resolved_cards)

    # Provider filters/listings also benefit from canonical alias resolution.
    filters = contextual.get("provider_filters") if isinstance(contextual.get("provider_filters"), list) else []
    for row in filters:
        if isinstance(row, dict) and not row.get("registry_provider"):
            provider = resolve_provider_name(row.get("label"), regs)
            if not provider and row.get("filter_path"):
                provider, _ = resolve_provider_code(row.get("label"), domain, regs)
            if provider:
                row["registry_provider"] = provider
                row["provider"] = provider
                row["in_registry"] = True
    listings = contextual.get("provider_listings") if isinstance(contextual.get("provider_listings"), list) else []
    for row in listings:
        if not isinstance(row, dict):
            continue
        provider = row.get("registry_provider") or resolve_studio_label(row.get("provider_label") or row.get("label"), regs)
        if provider and provider != row.get("provider"):
            row["registry_provider"] = provider
            row["provider"] = provider
            row["in_registry"] = True

    # Rebuild provider summary so benchmark/entity consumers see canonical names.
    provider_summary = contextual.get("provider_summary")
    if isinstance(provider_summary, dict) and listings:
        grouped: Dict[str, Dict[str, Any]] = {}
        for listing in listings:
            if not isinstance(listing, dict):
                continue
            key_name = str(listing.get("registry_provider") or listing.get("provider_label") or listing.get("provider") or "")
            if not key_name:
                continue
            group = grouped.setdefault(key_name, {
                "provider": key_name,
                "registry_provider": listing.get("registry_provider"),
                "in_registry": bool(listing.get("in_registry")),
                "labels": set(),
                "pages": set(),
                "listing_types": set(),
                "scopes": set(),
                "markets": set(),
            })
            group["labels"].add(str(listing.get("provider_label") or ""))
            if listing.get("page_url"):
                group["pages"].add(str(listing.get("page_url")))
            if listing.get("listing_type"):
                group["listing_types"].add(str(listing.get("listing_type")))
            if listing.get("scope"):
                group["scopes"].add(str(listing.get("scope")))
            if listing.get("market_scope"):
                group["markets"].add(str(listing.get("market_scope")))
        contextual["provider_summary"] = {
            key: {
                **group,
                "labels": sorted(x for x in group["labels"] if x),
                "pages": sorted(group["pages"]),
                "listing_types": sorted(group["listing_types"]),
                "scopes": sorted(group["scopes"]),
                "markets": sorted(group["markets"]),
                "confidence": "low",
                "review_required": True,
                "not_game_catalogue_evidence": True,
            }
            for key, group in sorted(grouped.items())
        }

    filter_matched = [row for row in filters if isinstance(row, dict) and row.get("registry_provider")]
    contextual["provider_filter_summary"] = {
        "filters_found": len(filters),
        "matched_registry_filters": len(filter_matched),
        "providers": sorted({str(row.get("registry_provider")) for row in filter_matched}),
        "reported_count_sum": sum(
            row.get("reported_count") for row in filters
            if isinstance(row, dict) and isinstance(row.get("reported_count"), int)
        ),
    }

    summary = contextual.get("game_cards_summary") or summarize_game_cards(resolved_cards)
    return {
        "schema": SCHEMA,
        "domain": _normalize_domain(domain),
        "registry": "game_registry/1",
        "cards_processed": len(resolved_cards),
        "matched": summary.get("matched_registry_cards", 0),
        "unresolved": summary.get("unresolved_cards", 0),
        "providers": summary.get("providers", []),
        "resolution_status_counts": summary.get("resolution_status_counts", {}),
        "resolution_basis_counts": summary.get("resolution_basis_counts", {}),
        "game_registry_matches": summary.get("game_registry_matches", 0),
        "operator_code_mappings_applied": summary.get("operator_code_mappings_applied", 0),
        "ambiguous_candidates": summary.get("ambiguous_candidates", []),
        "provider_filters": {
            "filters_found": len(filters),
            "matched_registry_filters": len(filter_matched),
            "providers": sorted({str(row.get("registry_provider")) for row in filter_matched}),
        },
        "provider_listings_matched": sum(1 for row in listings if isinstance(row, dict) and row.get("in_registry")),
    }
