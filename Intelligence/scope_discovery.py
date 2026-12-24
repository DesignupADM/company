"""Two-pass intelligent scope discovery and targeted collection planning.

Pass A collects the public homepage/navigation/sitemap information.  This
module performs a lightweight deterministic assessment of what was captured and
which intelligence scopes are still missing, then proposes a bounded Pass B
list of specific URLs to collect only when they can contribute missing
intelligence.  It never crawls or makes network requests itself.
"""
from __future__ import annotations

import html as html_lib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

from Intelligence.evidence_normalizer import build_normalized_evidence

SCHEMA = "scope_discovery/1"

_SCOPES: Tuple[Tuple[str, Set[str]], ...] = (
    ("casino", {"casino", "slot", "slots", "game", "games", "livecasino"}),
    ("sports", {"sports", "sport", "sportsbook", "betting", "odds"}),
    ("promotions", {"promotions", "promotion", "promo", "promos", "bonus", "bonuses", "offers", "offer"}),
    ("loyalty", {"loyalty", "vip", "rewards", "reward", "gamification"}),
    ("terms", {"terms", "conditions", "condition", "legal", "privacy", "cookie", "cookies", "subprocessor", "subprocessors"}),
)
_SKIP_TOKENS = {
    "login", "signin", "signup", "register", "logout", "account", "deposit",
    "withdraw", "withdrawal", "affiliate", "affiliates", "search", "cart",
    "checkout", "password", "reset",
}
_LOW_PRIORITY_TOKENS = {
    "guide", "guides", "news", "blog", "article", "articles", "review",
    "reviews", "how", "learn",
}
_MEDIA_RE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|7z|tar|gz|jpe?g|png|gif|webp|svg|"
    r"ico|mp4|mpeg|mp3|wav|woff2?|ttf|eot|apk|exe|dmg)$",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_ANCHOR_RE = re.compile(
    r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
    re.I | re.S,
)
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.I | re.S)
_CHALLENGE_RE = re.compile(
    r"just a moment|attention required|checking your browser|verify you are human|"
    r"access denied|ddos-guard|service unavailable|restricted country",
    re.I,
)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tokens(value: str) -> Set[str]:
    return set(_TOKEN_RE.findall((value or "").lower()))


def _base_domain(value: Any) -> str:
    text = str(value or "").strip().lower()
    if "://" in text:
        host = (urlsplit(text).hostname or "").lower()
    else:
        host = text.split("/", 1)[0].split(":", 1)[0]
    host = host.rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _canonical_url(url: str) -> str:
    try:
        parsed = urlsplit(str(url or ""))
        host = (parsed.hostname or "").lower().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        port = f":{parsed.port}" if parsed.port else ""
        path = parsed.path or "/"
        if len(path) > 1:
            path = path.rstrip("/")
        return urlunsplit((parsed.scheme or "https", host + port, path, "", ""))
    except ValueError:
        return ""


def _same_site(url: str, base: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    host = host[4:] if host.startswith("www.") else host
    return bool(host and base and (host == base or host.endswith("." + base)))


def _classify_scope(path_tokens: Set[str], text_tokens: Set[str]) -> Optional[str]:
    for scope, keywords in _SCOPES:
        if path_tokens & keywords:
            return scope
    for scope, keywords in _SCOPES:
        if text_tokens & keywords:
            return scope
    return None


def _best_link_target(url: str, scope: str, anchor_text: str = "") -> Tuple[tuple, str]:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ((9, 9, 9, 999), url)
    path_tokens = _tokens(parsed.path)
    keywords = dict(_SCOPES)[scope]
    score = (
        0 if (path_tokens & keywords) else 1,
        1 if (path_tokens & _LOW_PRIORITY_TOKENS) else 0,
        len(path_tokens),
        len(url),
    )
    clean = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
    return (score, clean)


def discover_scope_links(raw_dir: Path, domain: str) -> Dict[str, List[Dict[str, Any]]]:
    """Extract same-site candidate URLs per scope from captured HTML."""
    raw_dir = Path(raw_dir)
    base = _base_domain(domain)
    best: Dict[str, Dict[str, Tuple[tuple, Dict[str, Any]]]] = {}
    seen: Set[str] = set()
    for html_path in sorted(raw_dir.glob("*.html")):
        stem = html_path.stem
        if "robots" in stem.casefold():
            continue
        try:
            text = html_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not text or _CHALLENGE_RE.search(text[:4096]) and len(text) < 20000:
            continue
        clean = _SCRIPT_STYLE_RE.sub(" ", text)
        page_host = base
        if html_path.name.startswith("network_"):
            candidate_domain = html_path.stem.removeprefix("network_").split("_", 1)[0]
            page_host = _base_domain(candidate_domain) or base
        for match in _ANCHOR_RE.finditer(clean):
            href = html_lib.unescape(match.group(1)).strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
                continue
            resolved = urljoin(f"https://{page_host}/", href)
            parsed = urlsplit(resolved)
            if parsed.scheme not in ("http", "https"):
                continue
            if not _same_site(resolved, page_host) and not _same_site(resolved, base):
                continue
            path = parsed.path or "/"
            if path == "/" or _MEDIA_RE.search(path):
                continue
            path_tokens = _tokens(path)
            if path_tokens & _SKIP_TOKENS:
                continue
            anchor_text = re.sub(r"\s+", " ", _TAG_RE.sub(" ", match.group(2))).strip()
            text_tokens = _tokens(anchor_text)
            scope = _classify_scope(path_tokens, text_tokens)
            if not scope:
                continue
            # Navigation targets keep only scheme/host/path; query values are
            # dropped so visitor/session identifiers never enter plans or AI.
            clean_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
            key = f"{scope}|{clean_url}"
            if key in seen:
                continue
            seen.add(key)
            score, normalized_url = _best_link_target(clean_url, scope, anchor_text)
            normalized_url = _canonical_url(normalized_url) or normalized_url
            subkind = "other"
            if "live" in path_tokens:
                subkind = "live_dealer"
            elif "cookie" in path_tokens or "cookies" in path_tokens:
                subkind = "cookies"
            elif "privacy" in path_tokens:
                subkind = "privacy"
            elif "terms" in path_tokens or "conditions" in path_tokens or "legal" in path_tokens:
                subkind = "terms"
            target = {
                "url": normalized_url,
                "scope": scope,
                "subkind": subkind,
                "anchor_text": anchor_text[:160],
                "source_page_file": html_path.name,
            }
            scope_bucket = best.setdefault(scope, {})
            current = scope_bucket.get(normalized_url)
            if current is None or score < current[0]:
                scope_bucket[normalized_url] = (score, target)
    result: Dict[str, List[Dict[str, Any]]] = {}
    for scope, targets in best.items():
        ordered = sorted(targets.values(), key=lambda item: (item[0], item[1]["url"]))
        result[scope] = [item[1] for item in ordered[:8]]
    return result


def _categories_from_igaming(igaming: Dict[str, Any]) -> Tuple[Set[str], Set[str], Set[str], bool]:
    categories: Set[str] = set()
    components: Set[str] = set()
    providers: Set[str] = set()
    for row in igaming.get("findings") or []:
        if not isinstance(row, dict):
            continue
        if row.get("category"):
            categories.add(str(row["category"]))
        if row.get("component"):
            components.add(str(row["component"]))
        if row.get("provider"):
            providers.add(str(row["provider"]))
    has_json_catalogue = bool(igaming.get("json_catalogue"))
    return categories, components, providers, has_json_catalogue


def build_scope_plan(
    domain: str,
    raw_dir: Path,
    results: Optional[Dict[str, Any]] = None,
    *,
    normalized_evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Assess captured scopes and produce Pass B targets for missing intelligence."""
    results = results if isinstance(results, dict) else {}
    raw_dir = Path(raw_dir)
    normalized = normalized_evidence if isinstance(normalized_evidence, dict) else build_normalized_evidence(raw_dir, domain=domain)
    captures = normalized.get("captures") if isinstance(normalized.get("captures"), list) else []
    captured_scopes = sorted({
        str(cap.get("scope") or "other")
        for cap in captures
        if isinstance(cap, dict) and not cap.get("auxiliary")
    })
    complete_scopes = sorted({
        str(cap.get("scope") or "other")
        for cap in captures
        if isinstance(cap, dict) and not cap.get("auxiliary") and not cap.get("restricted")
    })
    restricted_scopes = sorted({
        str(cap.get("scope") or "other")
        for cap in captures
        if isinstance(cap, dict) and cap.get("restricted")
    })
    captured_urls = {
        _canonical_url(str(cap.get("page_url") or ""))
        for cap in captures
        if isinstance(cap, dict) and cap.get("page_url")
    }

    igaming = results.get("igaming_stack") if isinstance(results.get("igaming_stack"), dict) else {}
    contextual = results.get("contextual_evidence") if isinstance(results.get("contextual_evidence"), dict) else {}
    entity = results.get("entity_resolution") if isinstance(results.get("entity_resolution"), dict) else {}
    categories, components, _providers, has_json_catalogue = _categories_from_igaming(igaming)
    game_categories = {"game_content", "game_distribution"}
    has_game_suppliers = bool(categories & game_categories) or bool(
        components & {"game_content", "game_distribution", "live_casino", "catalogue_pair"}
    ) or bool((contextual.get("game_cards_summary") or {}).get("matched_registry_cards"))
    provider_filters = contextual.get("provider_filter_summary") if isinstance(contextual.get("provider_filter_summary"), dict) else {}
    cards = contextual.get("game_cards_summary") if isinstance(contextual.get("game_cards_summary"), dict) else {}
    has_catalogue = bool(
        has_json_catalogue
        or provider_filters.get("filters_found")
        or cards.get("cards_found")
    )
    has_live_dealer = "live_casino" in categories or "live_dealer" in components or any(
        isinstance(row, dict) and row.get("listing_type") == "live_dealer"
        for row in (contextual.get("provider_listings") or [])
    )
    has_sportsbook = bool(categories & {"platform_pam_sportsbook"}) or bool(
        components & {"sportsbook", "sportsbook_ui", "sports_widget", "odds_feed", "sports_data"}
    )
    has_crm = "crm_engagement" in categories
    has_gamification = "gamification_loyalty" in categories
    has_analytics = bool(categories & {"analytics", "advertising_analytics"})
    has_licensing = bool(entity.get("licenses")) or bool(entity.get("primary_entity"))

    gaps: List[Dict[str, Any]] = []

    def add_gap(code: str, scope: str, subkind: str, priority: str, trigger: str) -> None:
        gaps.append({
            "gap": code,
            "scope": scope,
            "subkind": subkind,
            "priority": priority,
            "trigger": trigger,
        })

    if not has_game_suppliers:
        add_gap(
            "casino_game_suppliers_missing", "casino", "casino_lobby", "high",
            "no_game_content_or_live_game_supplier_evidence_observed",
        )
    if not has_catalogue:
        add_gap(
            "catalogue_or_provider_filters_missing", "casino", "slots", "medium",
            "no_provider_filter_or_catalogue_card_observed",
        )
    if not has_live_dealer:
        add_gap(
            "live_dealer_suppliers_unidentified", "casino", "live_dealer", "medium",
            "no_live_casino_supplier_evidence_observed",
        )
    if not has_sportsbook:
        add_gap(
            "sportsbook_platform_unidentified", "sports", "sportsbook", "high",
            "no_sportsbook_platform_signal_observed",
        )
    if not has_crm:
        add_gap(
            "crm_engagement_evidence_missing", "promotions", "promotions", "medium",
            "no_crm_or_engagement_component_observed",
        )
    if not has_gamification:
        add_gap(
            "gamification_evidence_missing", "loyalty", "loyalty", "medium",
            "no_gamification_or_loyalty_component_observed",
        )
    if not has_analytics:
        add_gap(
            "analytics_subprocessor_attribution_missing", "terms", "privacy_cookies", "low",
            "no_analytics_or_tracking_vendor_observed_for_subprocessor_attribution",
        )
    if not has_licensing:
        add_gap(
            "legal_entity_or_licensing_information_missing", "terms", "terms", "high",
            "no_entity_or_licence_claim_resolved",
        )

    links = discover_scope_links(raw_dir, domain)
    targets: List[Dict[str, Any]] = []
    targeted_urls: Dict[str, Dict[str, Any]] = {}
    unresolved_gaps: List[Dict[str, Any]] = []

    def pick_url(scope: str, subkind: str) -> Optional[Dict[str, Any]]:
        candidates = links.get(scope) or []
        if not candidates:
            return None
        if subkind == "live_dealer":
            for row in candidates:
                if row.get("subkind") == "live_dealer":
                    return row
        if subkind == "privacy_cookies":
            for row in candidates:
                if row.get("subkind") in {"privacy", "cookies"}:
                    return row
        if subkind in {"live_dealer", "privacy_cookies"}:
            return None
        for pref in ("terms", "casino", "sports", "other"):
            for row in candidates:
                if row.get("subkind") == pref:
                    return row
        return candidates[0]

    for gap in gaps:
        candidate = pick_url(gap["scope"], gap["subkind"])
        if not candidate:
            unresolved_gaps.append({
                **gap,
                "status": "no_discovered_url",
            })
            continue
        url = candidate["url"]
        if _canonical_url(url) in captured_urls:
            unresolved_gaps.append({
                **gap,
                "status": "already_captured",
                "url": url,
            })
            continue
        existing = targeted_urls.get(url)
        if existing:
            existing["triggers"].append(gap["gap"])
            existing["priorities"].add(gap["priority"])
            continue
        priority = gap["priority"]
        row = {
            "url": url,
            "scope": gap["scope"],
            "subkind": gap["subkind"],
            "priority": priority,
            "triggers": [gap["gap"]],
            "priorities": {priority},
            "anchor_text": candidate.get("anchor_text", ""),
        }
        targeted_urls[url] = row

    priority_order = {"high": 0, "medium": 1, "low": 2}
    for row in targeted_urls.values():
        priorities = sorted(row.pop("priorities"), key=lambda p: priority_order.get(p, 3))
        row["priority"] = priorities[0] if priorities else "medium"
        row["triggers"] = sorted(set(row["triggers"]))
        targets.append(row)
    targets.sort(key=lambda row: (priority_order.get(row["priority"], 3), row["scope"], row["url"]))
    targets = targets[:8]

    return {
        "schema": SCHEMA,
        "domain": str(domain or "").strip().lower(),
        "generated_at": _now_iso(),
        "pass_a": {
            "captured_scopes": captured_scopes,
            "complete_scopes": complete_scopes,
            "restricted_scopes": restricted_scopes,
            "captured_urls_count": len(captured_urls),
            "discovered_link_scopes": sorted(links),
            "discovered_link_counts": {scope: len(rows) for scope, rows in sorted(links.items())},
        },
        "intelligence_gaps": gaps,
        "pass_b": {
            "needs_collection": bool(targets),
            "targets": targets,
            "target_count": len(targets),
            "max_targets": 8,
            "unresolved_gaps": unresolved_gaps[:30],
        },
        "collection_policy": {
            "static_html_first": True,
            "rendered_capture_per_scope": True,
            "avoid_full_browser_for_every_url": True,
            "store_network_capture_by_scope": True,
        },
        "summary": {
            "captured_scopes": len(captured_scopes),
            "gaps": len(gaps),
            "targets": len(targets),
            "unresolved_gaps": len(unresolved_gaps),
        },
        "review_required": bool(targets),
    }
