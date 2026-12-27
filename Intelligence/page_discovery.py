"""Priority-page discovery for deeper operator collection.

Finds exact URLs for the high-value pages that carry licensing, platform,
provider, payment, promotion and privacy-vendor evidence:

1. Terms and conditions
2. Sportsbook and live betting
3. Slots and provider filters
4. Live casino
5. Payments, deposits and withdrawals
6. Promotions, loyalty and tournaments
7. Privacy and cookie policy

Sources are captured sitemap artifacts and same-site HTML anchors (including
rendered network HTML).  Discovery is deterministic and never invents URLs.
"""
from __future__ import annotations

import html as html_lib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

from Intelligence.capture_restrictions import iter_har_entries
from Intelligence.loyalty import is_loyalty_path
from Intelligence.sitemap_discovery import discover_sitemap_urls, sanitize_sitemap_url

SCHEMA = "page_discovery/1"

_MEDIA_RE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|7z|tar|gz|jpe?g|png|gif|webp|svg|"
    r"ico|mp4|mpeg|mp3|wav|woff2?|ttf|eot|apk|exe|dmg)$",
    re.IGNORECASE,
)
_ANCHOR_RE = re.compile(
    r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
    re.I | re.S,
)
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_LOCALE_RE = re.compile(r"^[a-z]{2}(?:-[a-z]{2,3})?$", re.I)
_CHALLENGE_RE = re.compile(
    r"just a moment|attention required|checking your browser|verify you are human|"
    r"access denied|ddos-guard|service unavailable|restricted country",
    re.I,
)
_SKIP_TOKENS = {
    "login", "signin", "signup", "register", "logout", "account", "search",
    "cart", "checkout", "password", "reset", "affiliate", "affiliates",
}
_SCOPE_FOR_CATEGORY = {
    "terms_conditions": "terms",
    "sportsbook_live_betting": "sports",
    "slots_provider_filter": "casino",
    "live_casino": "casino",
    "payments_deposits_withdrawals": "payments",
    "promotions_loyalty_tournaments": "promotions",
    "privacy_cookie_policy": "terms",
}
PRIORITY_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "priority": 1,
        "category": "terms_conditions",
        "label": "Terms and conditions",
        "what_to_collect": "Legal entity, company ID, permits, restricted countries",
        "scope": "terms",
        "max_urls": 1,
    },
    {
        "priority": 2,
        "category": "sportsbook_live_betting",
        "label": "Sportsbook and live betting",
        "what_to_collect": "Sportsbook platform, data feeds, streaming",
        "scope": "sports",
        "max_urls": 2,
    },
    {
        "priority": 3,
        "category": "slots_provider_filter",
        "label": "Slots and provider filter",
        "what_to_collect": "Game studios and aggregators",
        "scope": "casino",
        "max_urls": 2,
    },
    {
        "priority": 4,
        "category": "live_casino",
        "label": "Live casino",
        "what_to_collect": "Live-dealer suppliers",
        "scope": "casino",
        "max_urls": 2,
    },
    {
        "priority": 5,
        "category": "payments_deposits_withdrawals",
        "label": "Payments, deposits and withdrawals",
        "what_to_collect": "Payment methods, limits, processing times",
        "scope": "payments",
        "max_urls": 2,
    },
    {
        "priority": 6,
        "category": "promotions_loyalty_tournaments",
        "label": "Promotions, loyalty and tournaments",
        "what_to_collect": "Gamification tools, bonuses, campaigns",
        "scope": "promotions",
        "max_urls": 2,
    },
    {
        "priority": 7,
        "category": "privacy_cookie_policy",
        "label": "Privacy and cookie policy",
        "what_to_collect": "KYC, analytics, CRM and payment vendors",
        "scope": "terms",
        "max_urls": 2,
    },
)
_SPEC_BY_CATEGORY = {row["category"]: row for row in PRIORITY_SPECS}


def _tokens(value: str) -> Set[str]:
    return set(_TOKEN_RE.findall((value or "").casefold()))


def _base_host(domain: str) -> str:
    text = str(domain or "").strip().casefold()
    if "://" in text:
        text = urlsplit(text).hostname or ""
    text = text.strip(".")
    return text[4:] if text.startswith("www.") else text


def _same_site(url: str, base_host: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    host = host[4:] if host.startswith("www.") else host
    return bool(host and base_host and (host == base_host or host.endswith("." + base_host)))


def _normalize_url_host(url: str, base_host: str) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url
    host = (parsed.hostname or "").casefold().rstrip(".")
    if host == "www." + base_host:
        port = ""
        try:
            if parsed.port:
                port = f":{parsed.port}"
        except ValueError:
            port = ""
        return urlunsplit((
            (parsed.scheme or "https").lower(),
            base_host + port,
            parsed.path or "/",
            parsed.query,
            "",
        ))
    return url


def _path_segments(path: str) -> List[str]:
    segments = [seg for seg in (path or "/").split("/") if seg]
    if segments and _LOCALE_RE.match(segments[0]):
        segments = segments[1:]
    return [seg.casefold() for seg in segments]


def _provider_filter(query_keys: Set[str]) -> bool:
    return bool(query_keys & {
        "secondaryfilter", "provider", "providers", "studio", "studios",
        "providercode", "studiocode", "providerid", "studioid",
    })


def _classify_priority_url(
    url: str, base_host: str
) -> Optional[Dict[str, Any]]:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").casefold().rstrip(".")
    host = host[4:] if host.startswith("www.") else host
    if not host or not _same_site(url, base_host):
        return None
    path = parsed.path or "/"
    if path == "/" or _MEDIA_RE.search(path):
        return None
    if "robots" in path.casefold() or "sitemap" in path.casefold():
        return None
    segments = _path_segments(path)
    if not segments:
        return None
    tokens = _tokens(path)
    for local, meaning in (("uslovi", "terms"), ("nacinuplate", "payments"),
                           ("uplate", "payments"), ("isplate", "withdrawals"),
                           ("politikaprivatnosti", "privacy"), ("privatnost", "privacy"),
                           ("kladjenje", "sports"), ("kazino", "casino"),
                           ("livecasino", "live"), ("promocije", "promotions")):
        if local in tokens:
            tokens.add(meaning)
    if tokens & _SKIP_TOKENS:
        return None
    # Game launch/detail pages are not category/discovery pages.
    if "game" in segments:
        return None
    query_keys = {
        str(key).casefold()
        for key, _value in parse_qsl(parsed.query, keep_blank_values=True)
        if str(key).strip()
    }
    path_len = len(segments)
    host_penalty = 0 if host == base_host else 2

    # 7. Privacy and cookie policy (check before generic policy terms).
    if tokens & {"privacy", "cookie", "cookies", "gdpr", "ccpa"}:
        score = 0 if "privacy" in tokens else 1
        return {
            "category": "privacy_cookie_policy",
            "score": score + host_penalty,
            "matched_keywords": sorted(tokens & {"privacy", "cookie", "cookies", "gdpr", "ccpa"}),
            "subkind": "privacy" if "privacy" in tokens else "cookies",
        }

    # 1. Terms and conditions.
    if tokens & {"terms", "conditions", "condition", "agreement", "legal"}:
        score = 0 if "terms" in tokens else 1
        if "general" in tokens:
            score = 0
        return {
            "category": "terms_conditions",
            "score": score + host_penalty,
            "matched_keywords": sorted(tokens & {"terms", "conditions", "condition", "agreement", "legal"}),
            "subkind": "terms",
        }

    # Keep a separate slot for loyalty even under /promotions/poker/.
    if is_loyalty_path(tokens):
        return {
            "category": "promotions_loyalty_tournaments",
            "scope": "loyalty",
            "subkind": "loyalty",
            "score": 1 + host_penalty,
            "matched_keywords": ["loyalty"],
        }

    # 5. Payments, deposits and withdrawals.  A deposit-bonus page is a
    # promotion page, not a payment-method/payment-policy page.
    payment_tokens = tokens & {
        "payment", "payments", "deposit", "deposits", "withdraw",
        "withdrawal", "withdrawals", "cashier", "wallet", "banking",
        "payout", "payouts",
    }
    promo_noise = tokens & {
        "bonus", "bonuses", "promo", "promos", "promotion", "promotions",
        "tournament", "tournaments", "loyalty", "vip",
    }
    if payment_tokens and not promo_noise:
        matched = tokens & {
            "payment", "payments", "deposit", "deposits", "withdraw",
            "withdrawal", "withdrawals", "cashier", "wallet", "banking",
            "payout", "payouts",
        }
        score = 0 if matched & {"payments", "payment", "cashier", "wallet"} else 1
        return {
            "category": "payments_deposits_withdrawals",
            "score": score + host_penalty,
            "matched_keywords": sorted(matched),
            "subkind": "payments",
        }

    # 2. Sportsbook and live betting.
    sports_tokens = tokens & {
        "sport", "sports", "sportsbook", "kladjenje", "prematch", "pre", "match",
        "live", "betting", "odds",
    }
    if tokens & {"policy", "rules", "rtp", "predictions"}:
        return None
    if sports_tokens and not (tokens & {"casino", "roulette", "blackjack", "slots", "poker"}):
        if path_len == 1 and tokens & {"sports", "sportsbook", "kladjenje"}:
            score = -1
        elif "virtual" in tokens or "combo" in tokens:
            score = 4
        elif "free" in tokens:
            score = 3
        elif tokens & {"prematch", "pre", "match", "sportsbook", "betting", "odds", "live"}:
            score = 0
        elif tokens & {"sport", "sports"}:
            score = 1
        else:
            score = 2
        return {
            "category": "sportsbook_live_betting",
            "score": score + host_penalty,
            "matched_keywords": sorted(sports_tokens),
            "subkind": "sportsbook",
        }

    # 4. Live casino (exclude sports live pages).
    if "live" in tokens and (
        "casino" in tokens
        or tokens & {"roulette", "blackjack", "dealer", "gameshow", "baccarat", "livecasino"}
    ) and not (tokens & {"sport", "sports", "sportsbook"}):
        return {
            "category": "live_casino",
            "score": 0 if "live" in tokens else 1,
            "matched_keywords": sorted(tokens & {"live", "casino", "roulette", "blackjack", "dealer", "gameshow", "baccarat"}),
            "subkind": "live_dealer",
        }

    # 3. Slots and provider filters.
    if path_len == 1 and tokens & {"casino", "kazino"}:
        return {"category": "slots_provider_filter", "subkind": "casino_lobby",
                "score": 2 + host_penalty, "matched_keywords": ["casino"]}
    if tokens & {"slots", "slot"}:
        provider = _provider_filter(query_keys)
        # /slots/<provider> is a provider filter page; deeper paths are game details.
        if segments[:2] == ["casino", "category"] and path_len == 3 and segments[-1] == "slots":
            path_len = 1
        if path_len >= 3:
            return None
        if path_len == 2 and segments[0] in {"slot", "slots"} and segments[1] not in {"topgames", "top-games", "all"}:
            provider = True
        score = 1 if provider else 0
        if path_len == 2 and segments[1] in {"topgames", "top-games"}:
            score = 2
        return {
            "category": "slots_provider_filter",
            "score": score + host_penalty,
            "matched_keywords": sorted(tokens & {"slots", "slot"} | ({"provider_filter"} if provider else set())),
            "subkind": "provider_filter" if provider else "slots",
        }

    # 6. Promotions, loyalty and tournaments.
    promo_tokens = tokens & {
        "promotions", "promotion", "promos", "promo", "bonus", "bonuses",
        "loyalty", "vip", "tournament", "tournaments", "rewards", "reward",
        "campaign", "campaigns", "gamification",
    }
    if promo_tokens and not (tokens & {"terms", "conditions", "privacy", "cookie", "cookies"}):
        if tokens & {"promotions", "promos", "promotion", "promo"}:
            score = 0
        elif tokens & {"loyalty", "vip", "tournament", "tournaments", "rewards", "gamification"}:
            score = 1
        else:
            score = 2
        scope = "promotions"
        if tokens & {"loyalty", "vip", "tournament", "tournaments", "rewards", "gamification"} and not (
            tokens & {"promotions", "promos", "promotion", "promo"}
        ):
            scope = "loyalty"
        return {
            "category": "promotions_loyalty_tournaments",
            "score": score + host_penalty,
            "matched_keywords": sorted(promo_tokens),
            "subkind": "promotions" if scope == "promotions" else "loyalty",
            "scope": scope,
        }
    return None


def _html_candidates(raw_dir: Path, base_host: str) -> List[Dict[str, str]]:
    candidates: List[Dict[str, str]] = []
    for html_path in sorted(raw_dir.glob("*.html")):
        stem = html_path.stem
        if "robots" in stem.casefold() or "sitemap" in stem.casefold():
            continue
        page_host = base_host
        lowered_stem = stem.casefold()
        if lowered_stem.startswith("network_"):
            host_part = lowered_stem[len("network_"):].split("__", 1)[0]
        elif "__" in lowered_stem:
            host_part = lowered_stem.split("__", 1)[0]
        else:
            host_part = ""
        host_candidate = host_part.split("_", 1)[0]
        if host_candidate and (
            host_candidate == base_host or host_candidate.endswith("." + base_host)
        ):
            page_host = host_candidate
        try:
            text = html_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not text or (_CHALLENGE_RE.search(text[:4096]) and len(text) < 20000):
            continue
        clean = _SCRIPT_STYLE_RE.sub(" ", text)
        for match in _ANCHOR_RE.finditer(clean):
            href = html_lib.unescape(match.group(1)).strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
                continue
            resolved = urljoin(f"https://{page_host}/", href)
            safe = sanitize_sitemap_url(resolved)
            if not safe:
                continue
            label = re.sub(r"\s+", " ", _TAG_RE.sub(" ", match.group(2))).strip()
            candidates.append({
                "url": safe,
                "source": "html_anchor",
                "source_file": html_path.name,
                "anchor_text": label[:160],
            })
    return candidates


def _robots_disallowed_by_category(raw_dir: Path, base_host: str) -> Dict[str, List[str]]:
    """Map robots.txt Disallow paths to priority categories (private/login hints)."""
    mapped: Dict[str, set] = {}
    if not raw_dir.is_dir():
        return {}
    for path in sorted(raw_dir.iterdir()):
        if not path.is_file() or "robots" not in path.name.casefold():
            continue
        if path.suffix.casefold() not in {".html", ".txt"}:
            continue
        try:
            if path.stat().st_size > 1_000_000:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "<html" in text[:500].casefold():
            continue
        for line in text.splitlines():
            match = re.match(r"^\s*disallow\s*:\s*(\S+)", line, re.I)
            if not match:
                continue
            disallowed = match.group(1).strip()
            if not disallowed or disallowed == "/":
                continue
            url = f"https://{base_host}{disallowed}"
            classified = _classify_priority_url(url, base_host)
            if classified:
                mapped.setdefault(classified["category"], set()).add(disallowed)
    return {key: sorted(values)[:10] for key, values in mapped.items()}


def _public_config_links(raw_dir, base_host):
    """Read public help links from a captured site configuration, never JS code."""
    for path in sorted(raw_dir.glob("network_*.har")):
        for entry in iter_har_entries(path):
            url = (entry.get("request") or {}).get("url") or ""
            if not isinstance(url, str) or not url.split("?")[0].endswith("/iParameters.json"):
                continue
            response = entry.get("response") or {}
            if not _same_site(url, base_host) or response.get("status") != 200:
                continue
            text = (response.get("content") or {}).get("text")
            if not isinstance(text, str) or len(text) > 500000:
                continue
            try:
                config = json.loads(text)
            except (ValueError, RecursionError):
                continue
            for link in re.findall(r'https://[a-zA-Z0-9.-]+/static/(?:opsti_uslovi|nacinuplate|politikaprivatnosti)/index[.]php/?(?=")', json.dumps(config)):
                if _same_site(link, base_host):
                    yield {"url": link, "source": "public_config", "source_file": path.name}


def discover_priority_pages(
    raw_dir: Path,
    domain: str,
    *,
    sitemap_data: Optional[Dict[str, Any]] = None,
    captured_urls: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Return prioritized exact URLs for the seven high-value page groups."""
    raw_dir = Path(raw_dir)
    base_host = _base_host(domain)
    if sitemap_data is None:
        sitemap_data = discover_sitemap_urls(raw_dir, domain)
    candidates: List[Dict[str, str]] = []
    for url in sitemap_data.get("urls") or []:
        safe = sanitize_sitemap_url(url)
        if safe:
            safe = _normalize_url_host(safe, base_host)
            candidates.append({"url": safe, "source": "sitemap", "source_file": "sitemap"})
    for candidate in _html_candidates(raw_dir, base_host):
        item = dict(candidate)
        item["url"] = _normalize_url_host(item["url"], base_host)
        candidates.append(item)

    for candidate in _public_config_links(raw_dir, base_host):
        if any("/sr/pocetna" in path.read_text(errors="ignore") for path in raw_dir.glob("*.html")):
            candidate["url"] += "?locale=sr"
        candidates.append(candidate)
    seen = set()
    matched: Dict[str, List[Dict[str, Any]]] = {spec["category"]: [] for spec in PRIORITY_SPECS}
    for candidate in candidates:
        url = candidate["url"]
        if url in seen:
            continue
        seen.add(url)
        classification = _classify_priority_url(url, base_host)
        if not classification:
            continue
        spec = _SPEC_BY_CATEGORY[classification["category"]]
        row = {
            "url": url,
            "scope": classification.get("scope") or spec["scope"],
            "category": spec["category"],
            "priority": spec["priority"],
            "label": spec["label"],
            "what_to_collect": spec["what_to_collect"],
            "subkind": classification["subkind"],
            "source": candidate["source"],
            "source_file": candidate.get("source_file"),
            "anchor_text": candidate.get("anchor_text", ""),
            "matched_keywords": classification["matched_keywords"],
            "score": classification["score"],
        }
        matched[spec["category"]].append(row)

    captured_paths = {
        _canonical_path(url) for url in (captured_urls or set())
        if _canonical_path(url)
    }
    disallowed_by_category = _robots_disallowed_by_category(raw_dir, base_host)
    priorities: List[Dict[str, Any]] = []
    all_targets: List[Dict[str, Any]] = []
    missing: List[str] = []
    login_required: List[str] = []
    for spec in PRIORITY_SPECS:
        rows = matched.get(spec["category"]) or []
        rows.sort(key=lambda row: (row["score"], len(row["url"]), row["url"]))
        limit = int(spec.get("max_urls") or 1)
        selected: List[Dict[str, Any]] = []
        used_urls = set()
        seen_buckets = set()
        for row in rows:
            bucket = (row.get("scope"), row.get("subkind"))
            if bucket in seen_buckets:
                continue
            selected.append(row)
            used_urls.add(row["url"])
            seen_buckets.add(bucket)
            if len(selected) >= limit:
                break
        for row in rows:
            if len(selected) >= limit:
                break
            if row["url"] in used_urls:
                continue
            selected.append(row)
            used_urls.add(row["url"])
        selected_targets = []
        for row in selected:
            item = dict(row)
            item["already_captured"] = _canonical_path(row["url"]) in captured_paths
            selected_targets.append(item)
            all_targets.append(item)
        status = "found" if selected_targets else "not_found"
        requires_login = False
        access_note = None
        robots_paths: List[str] = []
        if not selected_targets:
            robots_paths = list(disallowed_by_category.get(spec["category"]) or [])
            if robots_paths:
                status = "login_required_or_private"
                requires_login = True
                access_note = (
                    "Candidate routes are disallowed in robots.txt as private/account/"
                    "payment routes; likely login required and not collected."
                )
                login_required.append(spec["category"])
            else:
                missing.append(spec["category"])
        priorities.append({
            "priority": spec["priority"],
            "category": spec["category"],
            "label": spec["label"],
            "what_to_collect": spec["what_to_collect"],
            "scope": spec["scope"],
            "status": status,
            "requires_login": requires_login,
            "access_note": access_note,
            "robots_disallowed_paths": robots_paths,
            "candidate_count": len(rows),
            "selected_targets": selected_targets,
            "discovered_urls": [row["url"] for row in rows[:12]],
        })

    all_targets.sort(key=lambda row: (row["priority"], row["score"], row["url"]))
    return {
        "schema": SCHEMA,
        "domain": str(domain or "").strip().lower(),
        "priorities": priorities,
        "targets": all_targets,
        "missing_categories": missing,
        "login_required_categories": login_required,
        "summary": {
            "categories_total": len(PRIORITY_SPECS),
            "categories_found": sum(1 for row in priorities if row["status"] == "found"),
            "categories_missing": len(missing),
            "categories_login_required": len(login_required),
            "targets_found": len(all_targets),
            "targets_not_captured": sum(1 for row in all_targets if not row.get("already_captured")),
        },
    }


def _canonical_path(url: str) -> str:
    try:
        parsed = urlsplit(str(url or ""))
        host = (parsed.hostname or "").casefold().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        path = parsed.path or "/"
        if len(path) > 1:
            path = path.rstrip("/")
        return f"{host}{path}"
    except ValueError:
        return ""
