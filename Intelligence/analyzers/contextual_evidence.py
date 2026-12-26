"""Contextual public evidence analyzer.

Recovers information that is already present in static operator HTML but was
missed by asset/script-only detection:

* JSON-LD structured entities (organization names, URLs, addresses, identifiers)
* Contextual provider listings (explicit studio/provider directory links or a
  public "studios behind the games" list)

Contextual studio listings are deliberately kept separate from technical
integration evidence and specific game-catalogue evidence: they are recorded as
``operator_disclosure`` with ``review_required=True`` and may not establish a
commercial relationship by themselves.
"""
from __future__ import annotations

import html as html_lib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse, urlsplit

from Intelligence.evidence import dedupe_evidence, make_evidence, summarize_evidence
from Intelligence.evidence_normalizer import redact_source_url
from Intelligence.catalogue_resolution import (
    apply_resolution_to_card,
    load_registries,
    operator_code_map,
    resolve_game_card,
    summarize_game_cards,
)

SCHEMA = "contextual_evidence/1"

_RULES_PATH = (
    Path(__file__).resolve().parents[2]
    / "Promofy-Stack-Kit"
    / "stack_evidence"
    / "rules.json"
)

_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.I | re.S)
_JSON_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
_LINK_RE = re.compile(
    r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
    re.I | re.S,
)
_TAG_RE = re.compile(r"<[^>]+>")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_CHALLENGE_TITLE_RE = re.compile(
    r"just a moment|attention required|checking your browser|verify you are human|"
    r"access denied|access restricted|ddos-guard|forbidden|not available in your country|"
    r"service unavailable|restricted country|^(?:403|restricted)$",
    re.I,
)
_CONTEXT_PHRASE_RE = re.compile(
    r"studios?\s+behind\s+the\s+games|game\s+studios?|software\s+providers?|"
    r"game\s+providers?|studio\s+(?:list|directory)|providers?\s+we\s+(?:work|partner)\s+with|"
    r"studio\s+partners?",
    re.I,
)
_EXPLICIT_QUERY_KEYS = {
    "studioslugs", "providerslugs", "studioslug", "providerslug",
    "provider", "studio", "providerid", "studioid",
}
_EXPLICIT_PATH_RE = re.compile(r"/(?:studios?|providers?|game-providers?|software-providers?)(?:/|$)", re.I)
_LOCALE_RE = re.compile(r"^[a-z]{2}(?:-[a-z]{2,3})?$", re.I)
_IGNORED_HOSTS = {
    "facebook.com", "twitter.com", "x.com", "instagram.com", "linkedin.com",
    "youtube.com", "gambleaware.org", "begambleaware.org", "gamstop.co.uk",
    "gamblingcommission.gov.uk", "w3.org",
}
_GENERIC_LINK_LABELS = {
    "see all", "view all", "show all", "see more", "view more", "load more",
    "more", "all", "all providers", "all studios", "all games", "learn more",
    "read more", "details", "explore", "explore all", "next", "previous",
    "back", "close", "home", "play now", "play", "launch", "start", "spin",
    "play for fun", "play for real", "full game details", "providers",
    "provider", "studios", "studio", "games", "game",
}
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.I | re.S)
_ANCHOR_FULL_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.I | re.S)
_IMG_INNER_RE = re.compile(r"<img\b([^>]*)>", re.I | re.S)
_ATTR_RE = re.compile(r'([a-zA-Z0-9_:-]+)\s*=\s*["\']([^"\']*)["\']', re.S)
_LAUNCH_PATH_RE = re.compile(r"/(?:launch|play|game|casino-games?)(?:/|$)", re.I)
_PROVIDER_FILTER_QUERY_KEYS = {
    "provider", "providers", "studio", "studios", "providercode", "studiocode",
    "providerid", "studioid", "studioSlugs".lower(), "providerslugs",
}
_GENERIC_CARD_TITLES = {
    "now", "play", "play now", "launch", "start", "spin", "open",
    "play for fun", "play for real", "full game details", "details",
}
_GENERIC_FILTER_LABELS = {
    "play now", "play", "now", "play for fun", "play for real", "launch",
    "see all", "view all", "show all", "filter", "all", "all providers",
    "learn more", "details", "more",
}


def _provider_from_artwork_path(
    image_path: str,
    studio_by_label: Dict[str, str],
    studio_by_compact: Dict[str, str],
    provider_codes: Dict[str, str],
) -> Optional[str]:
    """Infer studio from artwork directory/filename hints (e.g. /betSoft/...)."""
    if not image_path:
        return None
    segments = [html_lib.unescape(unquote(seg)) for seg in image_path.strip("/").split("/") if seg]
    for segment in segments[:-1]:
        candidates = [segment] + re.split(r"[-_.\s]+", segment)
        for candidate in candidates:
            match = (
                studio_by_label.get(_norm_label(candidate))
                or studio_by_compact.get(_compact(candidate))
                or provider_codes.get(_compact(candidate))
            )
            if match:
                return match
    if not segments:
        return None
    stem = Path(segments[-1]).stem
    tokens = [tok for tok in re.split(r"[-_.\s]+", stem) if tok]
    for token in reversed(tokens[-2:]):
        match = (
            studio_by_label.get(_norm_label(token))
            or studio_by_compact.get(_compact(token))
            or provider_codes.get(_compact(token))
        )
        if match:
            return match
    compact_stem = _compact(stem)
    for alias_compact, provider in studio_by_compact.items():
        if len(alias_compact) >= 5 and compact_stem.endswith(alias_compact):
            return provider
    return None
_PROVIDER_LOGO_SRC_RE = re.compile(
    r"(?:/ps\d*/|/phs\d*/|/providers?/|/provider[-_]?logos?/|/vendor[-_]?logos?/)",
    re.I,
)


def _norm_label(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _compact(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _load_registry_indexes(domain: str) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, str], Dict[str, str], Dict[str, str]]:
    """Return studio/title indexes and operator-scoped provider codes."""
    regs = load_registries()
    studio_by_label = dict(regs.get("studio_by_norm") or {})
    studio_by_compact = dict(regs.get("studio_by_compact") or {})
    title_by_label: Dict[str, str] = {}
    title_by_compact: Dict[str, str] = {}
    for game in regs.get("games") or []:
        if not isinstance(game, dict):
            continue
        provider = str(game.get("provider") or "").strip()
        if not provider:
            continue
        for alias in [game.get("title")] + list(game.get("aliases") or []):
            if not alias:
                continue
            title_by_label.setdefault(_norm_label(alias), provider)
            title_by_compact.setdefault(_compact(alias), provider)
    # Provider integration codes are operator/catalogue-scoped.  A studio rule
    # code is only an unscoped hint and is not automatically attributed.
    provider_codes = operator_code_map(domain, regs)
    game_providers = {
        name for name, row in (regs.get("provider_index") or {}).items()
        if isinstance(row, dict)
        and set(row.get("roles") or []) & {"game_content", "game_distribution", "live_casino"}
    }
    return (
        studio_by_label,
        studio_by_compact,
        title_by_label,
        title_by_compact,
        provider_codes,
        game_providers,
    )


def _clean_text(value: str) -> str:
    text = _TAG_RE.sub(" ", value or "")
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _match_provider_label(
    label: str,
    by_label: Dict[str, str],
    by_compact: Dict[str, str],
) -> Optional[str]:
    compact = _compact(label)
    match = by_label.get(_norm_label(label)) or by_compact.get(compact)
    if match or len(compact) < 4:
        return match
    # Provider logo grids commonly abbreviate studio names (NOLIMIT -> Nolimit City).
    for alias_compact, provider in by_compact.items():
        if len(alias_compact) >= len(compact) and alias_compact.startswith(compact):
            if len(compact) / max(1, len(alias_compact)) >= 0.6:
                return provider
    return None


def _attrs(text: str) -> Dict[str, str]:
    return {
        key.lower(): html_lib.unescape(value).strip()
        for key, value in _ATTR_RE.findall(text or "")
    }


def _clean_game_title(value: Any) -> str:
    text = _clean_text(str(value or ""))
    text = re.sub(r"^play\s+", "", text, flags=re.I)
    text = re.sub(r"\s+game\s+cover$", "", text, flags=re.I)
    return text.strip(" -–—|:")[:160]


def extract_game_cards(
    html: str,
    *,
    domain: str,
    page_url: str,
    page_file: str,
    scope: str,
    market_scope: str,
    observed_at: str,
    studio_by_label: Dict[str, str],
    studio_by_compact: Dict[str, str],
    title_by_label: Dict[str, str],
    title_by_compact: Dict[str, str],
    provider_codes: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Extract operator game cards/launch links from static HTML."""
    if not html:
        return []
    clean = _SCRIPT_STYLE_RE.sub(" ", html)
    cards: List[Dict[str, Any]] = []
    seen = set()
    for match in _ANCHOR_FULL_RE.finditer(clean):
        attrs = _attrs(match.group(1))
        href = html_lib.unescape(html_lib.unescape(attrs.get("href") or "")).strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        inner = match.group(2) or ""
        img_match = _IMG_INNER_RE.search(inner)
        img_attrs = _attrs(img_match.group(1)) if img_match else {}
        try:
            resolved = urlparse(href if "://" in href or href.startswith("//") else urljoin(page_url, href))
            parsed_relative = urlsplit(href)
            query = parse_qs(parsed_relative.query)
        except ValueError:
            continue
        path = parsed_relative.path or "/"
        card_path = bool(
            _LAUNCH_PATH_RE.search(path)
            or re.search(r"/(?:game-info|casino-games?|slots?|live-dealer)(?:/|$)", path, re.I)
        )
        has_image = bool(img_match and (img_attrs.get("alt") or img_attrs.get("src")))
        if not query and not card_path:
            continue
        if not any(
            key.casefold() in {"game", "gameid", "id", "gametype"}
            for key in query
        ) and not card_path:
            continue
        title = _clean_game_title(
            attrs.get("aria-label")
            or attrs.get("data-content-piece")
            or img_attrs.get("alt")
            or _clean_text(inner)
        )
        if (
            not title
            or len(title) < 2
            or title.casefold() in _GENERIC_CARD_TITLES
        ):
            continue
        game_id = ""
        for key in ("game", "gameId", "game_id", "id"):
            values = query.get(key) or query.get(key.lower())
            if values and str(values[0]).strip():
                game_id = str(values[0]).strip()[:80]
                break
        if not game_id:
            fuse_id = attrs.get("data-fuse-id") or ""
            m = re.search(r"(\d{2,})$", fuse_id)
            if m:
                game_id = m.group(1)
        provider_code = ""
        for key in ("provider", "providerCode", "studio", "studioCode"):
            values = query.get(key) or query.get(key.lower())
            if values and str(values[0]).strip():
                provider_code = str(values[0]).strip()[:80]
                break
        partner = ""
        values = query.get("partner")
        if values:
            partner = str(values[0]).strip()[:80]
        # Ignore ordinary navigation links that happen to carry an id param.
        if not (
            _LAUNCH_PATH_RE.search(path)
            or (card_path and has_image)
            or game_id
            or provider_code
        ):
            continue
        img_src = html_lib.unescape(
            img_attrs.get("src") or img_attrs.get("data-src")
            or (img_attrs.get("srcset") or "").split(" ", 1)[0]
        )
        artwork_file = ""
        artwork_slug = ""
        if img_src:
            try:
                artwork_file = Path(urlsplit(img_src).path).name[:200]
                artwork_slug = Path(artwork_file).stem[:160]
            except ValueError:
                artwork_file = artwork_slug = ""
        # Directory-based artwork hints (e.g. /casino/game-images/betSoft/...)
        # are resolved first as a weak hint; catalogue_resolution then applies
        # the canonical title/code/artwork sequence and scoped mappings.
        hint_provider = None
        artwork_path = ""
        if img_src:
            try:
                artwork_path = urlsplit(img_src).path
                hint_provider = _provider_from_artwork_path(
                    artwork_path,
                    studio_by_label,
                    studio_by_compact,
                    provider_codes,
                )
            except ValueError:
                hint_provider = None
        raw_card: Dict[str, Any] = {
            "title": title,
            "game_id": game_id,
            "provider_code": provider_code,
            "partner": partner,
            "registry_provider": hint_provider,
            "provider": hint_provider or provider_code or "",
            "in_registry": bool(hint_provider),
            "match_basis": "artwork_provider_hint" if hint_provider else None,
            "artwork_file": artwork_file,
            "artwork_slug": artwork_slug,
            "artwork_path": artwork_path,
            "launch_path": path[:240],
            "launch_query": {
                k: str((query.get(k) or [""])[0])[:80]
                for k in ("game", "gametype", "provider", "partner", "playMode", "t")
                if k in query
            },
            "page_url": page_url,
            "page_file": page_file,
            "scope": scope,
            "market_scope": market_scope,
            "observed_at": observed_at,
            "source_type": "operator_website",
            "evidence_state": "catalogue_observation",
            "verification_status": "unverified",
            "matching_rule": "game_card_title_artwork_provider_code",
            "confidence": "medium" if hint_provider else "low",
            "source_confidence": "high",
            "entity_match_confidence": "medium",
            "review_required": True,
        }
        resolution = resolve_game_card(raw_card, domain)
        apply_resolution_to_card(raw_card, resolution)
        raw_card.pop("artwork_path", None)
        key = (page_file, _compact(title), game_id, provider_code)
        if key in seen:
            continue
        seen.add(key)
        cards.append(raw_card)
    return cards[:250]


def extract_provider_filters(
    html: str,
    *,
    page_url: str,
    page_file: str,
    observed_at: str,
    studio_by_label: Dict[str, str],
    studio_by_compact: Dict[str, str],
    provider_codes: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Extract provider/studio filter links with optional displayed counts."""
    if not html:
        return []
    clean = _SCRIPT_STYLE_RE.sub(" ", html)
    filters: List[Dict[str, Any]] = []
    seen = set()
    for match in _ANCHOR_FULL_RE.finditer(clean):
        attrs = _attrs(match.group(1))
        href = html_lib.unescape(html_lib.unescape(attrs.get("href") or "")).strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        try:
            query = parse_qs(urlsplit(href).query)
        except ValueError:
            continue
        relevant_keys = [
            key for key in query
            if key.casefold() in _PROVIDER_FILTER_QUERY_KEYS
            or "provider" in key.casefold() or "studio" in key.casefold()
        ]
        if not relevant_keys:
            continue
        label = _clean_text(match.group(2) or "")
        count = None
        m = re.match(r"^(.*?)\s*[\(\[]?(\d[\d,]*)\)?\]?\s*$", label)
        if m:
            label = m.group(1).strip(" -–—|")
            try:
                count = int(m.group(2).replace(",", ""))
            except ValueError:
                count = None
        if (
            not label
            or len(label) > 120
            or _norm_label(label) in _GENERIC_FILTER_LABELS
        ):
            continue
        provider = _match_provider_label(label, studio_by_label, studio_by_compact)
        basis = "filter_label" if provider else ""
        if not provider:
            for key in relevant_keys:
                for raw_value in query.get(key, []):
                    raw_text = str(raw_value)
                    provider = (
                        _match_provider_label(raw_text, studio_by_label, studio_by_compact)
                        or provider_codes.get(raw_text.casefold())
                        or provider_codes.get(_compact(raw_text))
                    )
                    if provider:
                        basis = "filter_slug"
                        break
                if provider:
                    break
        key = (page_file, _norm_label(label), provider or "", count)
        if key in seen:
            continue
        seen.add(key)
        filters.append({
            "label": label,
            "registry_provider": provider,
            "provider": provider or label,
            "in_registry": bool(provider),
            "match_basis": basis or None,
            "reported_count": count,
            "filter_path": urlsplit(href).path[:240] or "/",
            "page_url": page_url,
            "page_file": page_file,
            "observed_at": observed_at,
            "source_type": "operator_website",
            "evidence_state": "operator_disclosure",
            "verification_status": "unverified",
            "matching_rule": "provider_filter_link",
            "confidence": "medium" if provider else "low",
            "source_confidence": "high",
            "entity_match_confidence": "medium",
            "review_required": True,
        })
    return filters[:250]


def _base_domain(host: str) -> str:
    host = (host or "").lower().strip(".")
    parts = [part for part in host.split(".") if part]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _host_from_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return (urlsplit(text).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _domain_matches_host(declared_host: str, expected_host: str) -> bool:
    declared = str(declared_host or "").lower().rstrip(".").removeprefix("www.")
    expected = str(expected_host or "").lower().rstrip(".").removeprefix("www.")
    if not declared or not expected:
        return True
    return (
        declared == expected
        or declared.endswith("." + expected)
        or expected.endswith("." + declared)
    )


def _is_ignored_host(host: str, page_host: str, domain: str) -> bool:
    host = host.lower().strip(".")
    if not host:
        return False
    if host == page_host or host == domain or host.endswith("." + domain):
        return False
    base = _base_domain(host)
    if base == _base_domain(domain) or base in _IGNORED_HOSTS:
        return True
    return False


def _page_url(raw_dir: Path, stem: str, html: str, domain: str) -> str:
    har_path = raw_dir / f"{stem}.har"
    if har_path.is_file():
        try:
            data = json.loads(har_path.read_text(encoding="utf-8", errors="ignore"))
            entries = data.get("log", {}).get("entries") if isinstance(data, dict) else None
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        url = entry.get("request", {}).get("url")
                        if isinstance(url, str) and url.startswith(("http://", "https://")):
                            return redact_source_url(url) or url
            elif isinstance(data, dict):
                url = data.get("request", {}).get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    return redact_source_url(url) or url
        except Exception:  # noqa: BLE001 - fall back to filename metadata
            pass
    # Filename convention: domain__<market>_<scope>_<uid> or domain_<uid>.
    parts = stem.split("__", 1)
    suffix = parts[1] if len(parts) == 2 else stem.lstrip(".")
    suffix = re.sub(r"_[0-9a-f]{6,32}$", "", suffix)
    suffix = suffix.replace("_", "/").strip("/")
    return f"https://www.{domain}/{suffix}" if suffix else f"https://{domain}/"


def _market_scope(url: str, stem: str) -> str:
    try:
        path = urlsplit(url).path
    except ValueError:
        path = ""
    for segment in path.split("/"):
        if _LOCALE_RE.match(segment):
            return segment.lower()
    for segment in stem.split("_"):
        if _LOCALE_RE.match(segment) and "-" in segment:
            return segment.lower()
    return "global"


def _page_scope(url: str, stem: str) -> str:
    low = (url + " " + stem).casefold()
    if re.search(r"term|condition|legal", low):
        return "terms"
    if re.search(r"promotion|bonus|offer", low):
        return "promotions"
    if re.search(r"sports|sportbook", low):
        return "sports"
    if re.search(r"slot|casino|live-casino|games", low):
        return "casino"
    try:
        path = urlsplit(url).path.strip("/")
    except ValueError:
        path = ""
    if not path or path in {"en-gb", "en-us", "home", "index"} or re.search(r"(?:^|_)home(?:$|_)", stem):
        return "home"
    return "other"


def _is_robots_file(stem: str, html: str) -> bool:
    if "robots" in stem.casefold():
        return True
    head = (html or "").lstrip()[:200].casefold()
    return head.startswith("user-agent:") and "<html" not in head


def _is_challenge(html: str) -> bool:
    title_match = _TITLE_RE.search(html[:262144] or "")
    if title_match and _CHALLENGE_TITLE_RE.search(_clean_text(title_match.group(1))):
        return True
    low = (html or "")[:50000].casefold()
    if "just a moment" in low and ("challenge-platform" in low or "cf_chl_opt" in low):
        return True
    return False


def _flatten_json_ld(value: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(value, list):
        for item in value:
            yield from _flatten_json_ld(item)
    elif isinstance(value, dict):
        yield value
        graph = value.get("@graph")
        if isinstance(graph, (list, dict)):
            yield from _flatten_json_ld(graph)


def _types_for(node: Dict[str, Any]) -> List[str]:
    raw = node.get("@type")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [str(item) for item in raw if isinstance(item, str)]
    return []


def _small_scalar(value: Any, limit: int = 300) -> Any:
    if isinstance(value, str):
        text = re.sub(r"\s+", " ", value).strip()
        return text if len(text) <= limit else text[: limit - 3] + "..."
    if isinstance(value, (int, float, bool)):
        return value
    return None


def _normalize_address(value: Any) -> Any:
    if isinstance(value, str):
        return _small_scalar(value, 300)
    if isinstance(value, dict):
        fields = {}
        for key in (
            "streetAddress", "addressLocality", "addressRegion",
            "postalCode", "addressCountry",
        ):
            if key in value:
                scalar = _small_scalar(value.get(key), 160)
                if scalar is not None:
                    fields[key] = scalar
        return fields
    return None


def extract_json_ld_entities(
    html: str, *, page_url: str, page_file: str
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int, int, Counter]:
    """Return entities, evidence-ready claims, block/error counts and type counts."""
    entities: List[Dict[str, Any]] = []
    claims: List[Dict[str, Any]] = []
    blocks = 0
    errors = 0
    type_counts: Counter = Counter()
    for match in _JSON_LD_RE.finditer(html or ""):
        blocks += 1
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001
            errors += 1
            continue
        for node in _flatten_json_ld(parsed):
            types = _types_for(node)
            if not types:
                continue
            for type_name in types:
                type_counts[type_name] += 1
            org_types = {
                "Organization", "Corporation", "LocalBusiness",
                "OnlineBusiness", "NewsMediaOrganization", "Brand",
            }
            if not org_types.intersection(types):
                continue
            name = _small_scalar(
                node.get("name") or node.get("legalName") or node.get("brand"), 200
            )
            legal_name = _small_scalar(node.get("legalName"), 200)
            if not (name or legal_name):
                continue
            same_as = node.get("sameAs")
            if isinstance(same_as, str):
                same_as = [same_as]
            same_as = [
                str(item)[:300] for item in (same_as or [])
                if isinstance(item, str) and item.startswith(("http://", "https://"))
            ][:10]
            parent = node.get("parentOrganization")
            parent_name = None
            if isinstance(parent, dict):
                parent_name = _small_scalar(parent.get("name"), 200)
            elif isinstance(parent, str):
                parent_name = _small_scalar(parent, 200)
            entity_url = _small_scalar(node.get("url"), 400)
            expected_host = _host_from_url(page_url)
            declared_host = _host_from_url(entity_url)
            domain_mismatch = bool(
                declared_host
                and expected_host
                and not _domain_matches_host(declared_host, expected_host)
            )
            entity = {
                "types": types,
                "name": name,
                "legal_name": legal_name,
                "url": entity_url,
                "logo": _small_scalar(node.get("logo"), 400) if isinstance(node.get("logo"), str) else None,
                "same_as": same_as,
                "address": _normalize_address(node.get("address")),
                "founding_date": _small_scalar(node.get("foundingDate"), 80),
                "identifier": _small_scalar(node.get("identifier"), 160)
                if isinstance(node.get("identifier"), (str, int)) else None,
                "parent_organization": parent_name,
                "page_url": page_url,
                "page_file": page_file,
                "expected_domain": expected_host or None,
                "declared_domain": declared_host or None,
                "domain_mismatch": domain_mismatch,
                "domain_mismatch_type": (
                    "structured_data_domain_mismatch" if domain_mismatch else None
                ),
                "domain_mismatch_field": "url" if domain_mismatch else None,
                "source_type": "operator_website",
                "evidence_state": "operator_disclosure",
                "review_required": True,
            }
            entities.append(entity)
            if name or legal_name:
                claims.append({
                    "claim_type": "structured_organization",
                    "claim_value": {
                        "name": name,
                        "legal_name": legal_name,
                        "url": entity["url"],
                        "address": entity["address"],
                        "founding_date": entity["founding_date"],
                    },
                    "source_url": page_url,
                    "matching_rule": "json_ld_organization",
                })
    return entities[:60], claims[:60], blocks, errors, type_counts


def extract_provider_listings(
    html: str,
    *,
    domain: str,
    page_url: str,
    page_file: str,
    scope: str,
    market_scope: str,
    observed_at: str,
    by_label: Dict[str, str],
    by_compact: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Extract contextual studio/provider listings from static HTML links."""
    if not html:
        return []
    clean = _SCRIPT_STYLE_RE.sub(" ", html)
    page_host = (urlsplit(page_url).hostname or "").lower().strip(".")
    root = _base_domain(page_host or domain)
    listings: List[Dict[str, Any]] = []
    seen = set()
    for match in _LINK_RE.finditer(clean):
        href = html_lib.unescape(match.group(1)).strip()
        label = _clean_text(match.group(2))
        if not href or not label or len(label) > 160:
            continue
        if _norm_label(label) in _GENERIC_LINK_LABELS:
            continue
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        try:
            parsed = urlsplit(href if "://" in href or href.startswith("//") else "https://placeholder.invalid" + (href if href.startswith("/") else "/" + href))
            host = (parsed.hostname or "").lower().strip(".")
            path = parsed.path or "/"
            query = parse_qs(parsed.query)
        except ValueError:
            continue
        if href.startswith("//") or "://" in href:
            if not host:
                continue
        else:
            host = page_host
            path = href.split("?", 1)[0]
            query = parse_qs(href.split("?", 1)[1]) if "?" in href else {}
        if _is_ignored_host(host, page_host, domain):
            continue
        if host and root and _base_domain(host) not in {root, _base_domain(domain)}:
            continue
        explicit_key = any(
            key in _EXPLICIT_QUERY_KEYS for key in (k.casefold() for k in query.keys())
        )
        explicit_path = bool(_EXPLICIT_PATH_RE.search(path))
        preceding = _clean_text(clean[max(0, match.start() - 6000):match.start()])
        context_match = _CONTEXT_PHRASE_RE.search(preceding[-4000:])
        if not (explicit_key or explicit_path or context_match):
            continue
        # For contextual marketing lists, require a known studio label or an
        # explicit studio/provider filter query/path; avoids harvesting every
        # link near generic prose.
        provider = _match_provider_label(label, by_label, by_compact)
        if not provider:
            slug_values = []
            for key, values in query.items():
                if key.casefold() in {"studioslugs", "providerslugs", "studioslug", "providerslug"}:
                    slug_values.extend(values)
            for slug in slug_values:
                provider = _match_provider_label(slug, by_label, by_compact)
                if provider:
                    break
        if not provider and not (explicit_key or explicit_path):
            continue
        # Avoid nav/footer social links that happen to sit in a large window.
        if not provider and _base_domain(host) not in {root, _base_domain(domain)}:
            continue
        listing_type = "studio_filter" if explicit_key else (
            "studio_directory_link" if explicit_path else "marketing_studio_list"
        )
        if explicit_key:
            context_phrase = "explicit_studio_filter_query"
        elif context_match:
            context_phrase = context_match.group(0).casefold()
        else:
            context_phrase = "studio_provider_path"
        key = (page_file, _norm_label(label), provider or "") if not explicit_key else (
            page_file, _compact(label), provider or _compact(label), path
        )
        if key in seen:
            continue
        seen.add(key)
        listing = {
            "provider_label": label,
            "label": label,
            "registry_provider": provider,
            "provider": provider or label,
            "in_registry": bool(provider),
            "listing_type": listing_type,
            "context": context_phrase,
            "link_host": host,
            "link_path": path[:300],
            "page_url": page_url,
            "page_file": page_file,
            "scope": scope,
            "market_scope": market_scope,
            "observed_at": observed_at,
            "source_type": "operator_marketing_page",
            "evidence_state": "operator_disclosure",
            "verification_status": "unverified",
            "matching_rule": "contextual_studio_listing",
            "confidence": "low",
            "source_confidence": "medium",
            "entity_match_confidence": "medium",
            "review_required": True,
            "not_game_catalogue_evidence": True,
        }
        listings.append(listing)
    return listings


def extract_provider_logos(
    html: str,
    *,
    domain: str,
    page_url: str,
    page_file: str,
    scope: str,
    market_scope: str,
    observed_at: str,
    by_label: Dict[str, str],
    by_compact: Dict[str, str],
    game_providers: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """Extract provider/studio logo grids (e.g. operator "Our providers" rows)."""
    if not html:
        return []
    clean = _SCRIPT_STYLE_RE.sub(" ", html)
    page_host = (urlsplit(page_url).hostname or "").lower().strip(".")
    root = _base_domain(page_host or domain)
    listings: List[Dict[str, Any]] = []
    seen = set()
    for match in _IMG_TAG_RE.finditer(clean):
        attrs = {
            key.lower(): html_lib.unescape(value).strip()
            for key, value in _ATTR_RE.findall(match.group(0))
        }
        label = _clean_text(attrs.get("alt") or "")
        if not label or len(label) > 120 or _norm_label(label) in _GENERIC_LINK_LABELS:
            continue
        src = attrs.get("src") or attrs.get("data-src") or ""
        srcset = attrs.get("srcset") or ""
        source_text = src + " " + srcset
        provider = _match_provider_label(label, by_label, by_compact)
        logo_path = bool(_PROVIDER_LOGO_SRC_RE.search(source_text))
        if provider and game_providers is not None and provider not in game_providers and not logo_path:
            # Payment/support logos such as PayPal are provider brands but not
            # game studios; keep them out of studio/provider-listing evidence.
            provider = None
        if not provider and not logo_path:
            continue
        url_value = src.split(" ", 1)[0] if src else ""
        try:
            parsed = urlsplit(url_value)
            host = (parsed.hostname or "").lower().strip(".")
            path = parsed.path or "/"
        except ValueError:
            host, path = "", "/"
        if host and root and _is_ignored_host(host, page_host, domain):
            continue
        key = (page_file, _compact(label), provider or "")
        if key in seen:
            continue
        seen.add(key)
        listings.append({
            "provider_label": label,
            "label": label,
            "registry_provider": provider,
            "provider": provider or label,
            "in_registry": bool(provider),
            "listing_type": "provider_logo_grid",
            "context": "provider_logo_asset",
            "link_host": host,
            "link_path": path[:300],
            "page_url": page_url,
            "page_file": page_file,
            "scope": scope,
            "market_scope": market_scope,
            "observed_at": observed_at,
            "source_type": "operator_marketing_page",
            "evidence_state": "operator_disclosure",
            "verification_status": "unverified",
            "matching_rule": "contextual_provider_logo_grid",
            "confidence": "low",
            "source_confidence": "medium",
            "entity_match_confidence": "medium",
            "review_required": True,
            "not_game_catalogue_evidence": True,
        })
    return listings


def analyze(raw_dir: Path) -> Dict[str, Any]:
    raw_dir = Path(raw_dir)
    domain = raw_dir.parent.name.lower().rstrip(".")
    now = datetime.now(timezone.utc).isoformat()
    (
        by_label,
        by_compact,
        title_by_label,
        title_by_compact,
        provider_codes,
        game_providers,
    ) = _load_registry_indexes(domain)
    warnings: set = set()
    pages: List[Dict[str, Any]] = []
    structured_entities: List[Dict[str, Any]] = []
    structured_domain_mismatches: List[Dict[str, Any]] = []
    provider_listings: List[Dict[str, Any]] = []
    game_cards: List[Dict[str, Any]] = []
    provider_filters: List[Dict[str, Any]] = []
    evidence_records: List[Dict[str, Any]] = []
    json_ld_blocks = 0
    json_ld_parse_errors = 0
    structured_type_counts: Counter = Counter()

    if not raw_dir.is_dir():
        return {
            "schema": SCHEMA,
            "domain": domain,
            "status": "not_collected",
            "reason": "raw_dir_missing",
            "pages": [],
            "structured_entities": [],
            "provider_listings": [],
            "provider_summary": {},
            "warnings": ["raw_dir_missing"],
            "evidence_summary": summarize_evidence([]),
            "evidence_ledger": [],
            "review_required": False,
        }

    for html_path in sorted(raw_dir.glob("*.html")):
        try:
            html = html_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            warnings.add("html_unreadable")
            continue
        stem = html_path.stem
        url = _page_url(raw_dir, stem, html, domain)
        scope = _page_scope(url, stem)
        market = _market_scope(url, stem)
        observed = datetime.fromtimestamp(
            html_path.stat().st_mtime, tz=timezone.utc
        ).isoformat()
        page_row: Dict[str, Any] = {
            "page_file": html_path.name,
            "page_url": url,
            "scope": scope,
            "market_scope": market,
            "observed_at": observed,
            "json_ld_blocks": 0,
            "provider_listing_count": 0,
            "game_card_count": 0,
            "provider_filter_count": 0,
            "skipped_reason": None,
        }
        if _is_robots_file(stem, html):
            page_row["skipped_reason"] = "robots_txt_not_substantive_page"
            pages.append(page_row)
            continue
        if _is_challenge(html):
            page_row["skipped_reason"] = "access_restricted"
            warnings.add("restricted_capture_skipped")
            pages.append(page_row)
            continue
        if len(html) > 16 * 1024 * 1024:
            page_row["skipped_reason"] = "html_over_budget"
            warnings.add("html_over_budget")
            pages.append(page_row)
            continue

        entities, claims, blocks, errors, type_counts = extract_json_ld_entities(
            html, page_url=url, page_file=html_path.name
        )
        json_ld_blocks += blocks
        json_ld_parse_errors += errors
        structured_type_counts.update(type_counts)
        structured_entities.extend(entities)
        page_mismatches = [
            entity for entity in entities
            if entity.get("domain_mismatch")
        ]
        structured_domain_mismatches.extend(page_mismatches)
        if page_mismatches:
            warnings.add("structured_data_domain_mismatch")
        page_row["json_ld_blocks"] = blocks
        page_row["structured_data_domain_mismatch_count"] = len(page_mismatches)
        for claim in claims:
            evidence_records.append(make_evidence(
                entity_id="",
                claim_type=claim["claim_type"],
                claim_value=claim["claim_value"],
                source_url=claim["source_url"],
                source_type="operator_website",
                observed_at=observed,
                market_scope=market,
                evidence_state="operator_disclosure",
                verification_status="unverified",
                matching_rule=claim["matching_rule"],
                confidence="medium",
                source_confidence="high",
                entity_match_confidence="medium",
                review_required=True,
            ))

        listings = extract_provider_listings(
            html,
            domain=domain,
            page_url=url,
            page_file=html_path.name,
            scope=scope,
            market_scope=market,
            observed_at=observed,
            by_label=by_label,
            by_compact=by_compact,
        )
        listings.extend(extract_provider_logos(
            html,
            domain=domain,
            page_url=url,
            page_file=html_path.name,
            scope=scope,
            market_scope=market,
            observed_at=observed,
            by_label=by_label,
            by_compact=by_compact,
            game_providers=game_providers,
        ))
        provider_listings.extend(listings)
        page_row["provider_listing_count"] = len(listings)

        cards = extract_game_cards(
            html,
            domain=domain,
            page_url=url,
            page_file=html_path.name,
            scope=scope,
            market_scope=market,
            observed_at=observed,
            studio_by_label=by_label,
            studio_by_compact=by_compact,
            title_by_label=title_by_label,
            title_by_compact=title_by_compact,
            provider_codes=provider_codes,
        )
        game_cards.extend(cards)
        page_row["game_card_count"] = len(cards)
        filters = extract_provider_filters(
            html,
            page_url=url,
            page_file=html_path.name,
            observed_at=observed,
            studio_by_label=by_label,
            studio_by_compact=by_compact,
            provider_codes=provider_codes,
        )
        provider_filters.extend(filters)
        page_row["provider_filter_count"] = len(filters)
        for card in cards:
            evidence_records.append(make_evidence(
                entity_id="",
                claim_type="catalogue_game_card",
                claim_value={
                    "title": card["title"],
                    "game_id": card["game_id"],
                    "provider": card["registry_provider"],
                    "provider_code": card["provider_code"],
                    "artwork_file": card["artwork_file"],
                    "match_basis": card["match_basis"],
                },
                source_url=card["page_url"],
                source_type="operator_website",
                observed_at=card["observed_at"],
                market_scope=card["market_scope"],
                evidence_state="catalogue_observation",
                verification_status="unverified",
                matching_rule="game_card_title_artwork_provider_code",
                confidence=card["confidence"],
                source_confidence="high",
                entity_match_confidence="medium",
                review_required=True,
            ))
        for row in filters:
            evidence_records.append(make_evidence(
                entity_id="",
                claim_type="catalogue_provider_filter",
                claim_value={
                    "label": row["label"],
                    "provider": row["registry_provider"],
                    "reported_count": row["reported_count"],
                    "filter_path": row["filter_path"],
                },
                source_url=row["page_url"],
                source_type="operator_website",
                observed_at=row["observed_at"],
                market_scope=market,
                evidence_state="operator_disclosure",
                verification_status="unverified",
                matching_rule="provider_filter_link",
                confidence=row["confidence"],
                source_confidence="high",
                entity_match_confidence="medium",
                review_required=True,
            ))
        for listing in listings:
            evidence_records.append(make_evidence(
                entity_id="",
                claim_type="contextual_provider_listing",
                claim_value={
                    "provider": listing["provider"],
                    "provider_label": listing["provider_label"],
                    "in_registry": listing["in_registry"],
                    "listing_type": listing["listing_type"],
                    "not_game_catalogue_evidence": True,
                },
                source_url=listing["page_url"],
                source_type="operator_marketing_page",
                observed_at=listing["observed_at"],
                market_scope=listing["market_scope"],
                evidence_state="operator_disclosure",
                verification_status="unverified",
                matching_rule=listing.get("matching_rule") or "contextual_studio_listing",
                confidence="low",
                source_confidence="medium",
                entity_match_confidence="medium",
                review_required=True,
            ))
        pages.append(page_row)

    # Deduplicate structured entities by name/legal_name/page and listings by provider/page.
    deduped_entities = []
    seen_entities = set()
    for entity in structured_entities:
        key = (
            _norm_label(entity.get("name")),
            _norm_label(entity.get("legal_name")),
            entity.get("page_url"),
        )
        if key in seen_entities:
            continue
        seen_entities.add(key)
        deduped_entities.append(entity)

    grouped: Dict[str, Dict[str, Any]] = {}
    for listing in provider_listings:
        key_name = listing["registry_provider"] or listing["provider_label"]
        group = grouped.setdefault(key_name, {
            "provider": key_name,
            "registry_provider": listing["registry_provider"],
            "in_registry": listing["in_registry"],
            "labels": set(),
            "pages": set(),
            "listing_types": set(),
            "scopes": set(),
            "markets": set(),
            "confidence": "low",
        })
        group["labels"].add(listing["provider_label"])
        group["pages"].add(listing["page_url"])
        group["listing_types"].add(listing["listing_type"])
        group["scopes"].add(listing["scope"])
        group["markets"].add(listing["market_scope"])
    provider_summary = {}
    for key_name, group in sorted(grouped.items()):
        provider_summary[key_name] = {
            "provider": group["provider"],
            "registry_provider": group["registry_provider"],
            "in_registry": group["in_registry"],
            "labels": sorted(group["labels"]),
            "pages": sorted(group["pages"]),
            "listing_types": sorted(group["listing_types"]),
            "scopes": sorted(group["scopes"]),
            "markets": sorted(group["markets"]),
            "confidence": "low",
            "review_required": True,
            "not_game_catalogue_evidence": True,
        }

    # Deduplicate identical game cards across captures (e.g. Scrapy HTML and
    # rendered network HTML of the same homepage).
    unique_cards = []
    seen_cards = set()
    for card in game_cards:
        key = (
            _compact(card.get("title")),
            str(card.get("game_id") or ""),
            str(card.get("provider_code") or ""),
            str(card.get("registry_provider") or ""),
        )
        if key in seen_cards:
            continue
        seen_cards.add(key)
        unique_cards.append(card)
    game_cards = unique_cards

    matched_cards = [card for card in game_cards if card.get("registry_provider")]
    card_providers = sorted({card["registry_provider"] for card in matched_cards})
    game_cards_summary = summarize_game_cards(game_cards)
    provider_filter_summary = {
        "filters_found": len(provider_filters),
        "matched_registry_filters": sum(1 for row in provider_filters if row.get("registry_provider")),
        "providers": sorted({
            row["registry_provider"] for row in provider_filters if row.get("registry_provider")
        }),
        "reported_count_sum": sum(
            row["reported_count"] for row in provider_filters
            if isinstance(row.get("reported_count"), int)
        ),
    }
    evidence_records = dedupe_evidence(evidence_records)
    status = "completed" if pages else "not_collected"
    reason = None if pages else "no_html_pages"
    if pages and all(page.get("skipped_reason") for page in pages):
        status = "restricted"
        reason = "no_substantive_pages"

    return {
        "schema": SCHEMA,
        "domain": domain,
        "status": status,
        "reason": reason,
        "pages": pages,
        "json_ld_summary": {
            "blocks": json_ld_blocks,
            "parse_errors": json_ld_parse_errors,
            "type_counts": dict(sorted(structured_type_counts.items())),
            "entity_count": len(deduped_entities),
            "domain_mismatch_count": len(structured_domain_mismatches),
        },
        "structured_entities": deduped_entities[:60],
        "structured_domain_mismatches": structured_domain_mismatches[:30],
        "provider_listings": provider_listings[:250],
        "provider_summary": provider_summary,
        "game_cards": game_cards[:250],
        "game_cards_summary": game_cards_summary,
        "provider_filters": provider_filters[:250],
        "provider_filter_summary": provider_filter_summary,
        "totals": {
            "substantive_pages": sum(1 for page in pages if not page.get("skipped_reason")),
            "robots_files_ignored": sum(1 for page in pages if page.get("skipped_reason") == "robots_txt_not_substantive_page"),
            "restricted_pages_skipped": sum(1 for page in pages if page.get("skipped_reason") == "access_restricted"),
            "provider_listings": len(provider_listings),
            "structured_entities": len(deduped_entities),
            "game_cards": len(game_cards),
            "provider_filters": len(provider_filters),
        },
        "warnings": sorted(warnings),
        "limitations": [
            "Contextual studio links/operator marketing lists are supplier mentions, not proof of a commercial relationship or game-catalogue integration.",
            "JSON-LD and contextual HTML evidence is self-published by the operator and requires review.",
            "Structured-data URLs on a different domain from the captured page are flagged as review mismatches, not treated as verified operator domains.",
        ],
        "evidence_summary": summarize_evidence(evidence_records),
        "evidence_ledger": evidence_records[:500],
        "review_required": bool(provider_listings or deduped_entities),
    }
