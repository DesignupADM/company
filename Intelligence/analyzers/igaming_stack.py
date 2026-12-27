"""iGaming technology evidence analyzer (L1-L3 processing).

Wraps the offline ``stack_evidence`` engine (Promofy-Stack-Kit) and adds the
pipeline concerns required by the research:

  L1  Documented integration matching  - exact public asset / inline JS /
      component / credit / game-row rules (308 rules, 159 providers,
      including 2 generic storefront JSON catalogue extractors).
  L2  Game catalogue classification    - approved public catalogue rows or one
      reviewed public JSON listing in the HAR (casino scope only).
  L3  Evidence reconciliation          - aggregates by capture/provider/role
      and compares against the previous snapshot (no AI).
  L4  Commercial verification          - emitted only as a review queue; this
      analyzer never calls AI models, never replays traffic and never writes to
      a CRM.

Raw HTML/HAR files are read locally and never copied into the result.  Only
registry IDs, provider/role names, evidence states and counts are returned.

Manifest (optional) - ``<raw_dir>/capture_manifest.json``::

    {
      "defaults": {"scope": "other"},
      "catalogue_file": "catalogue.json",
      "captures": {
        "network_example.com.har": {
          "scope": "casino",
          "restricted": false,
          "page_ref": null,
          "observed_at": "2026-12-23T10:00:00Z",
          "public_games": {
            "entry": 2,
            "list_path": "games",
            "supplier": "product",
            "title": "name"
          }
        }
      }
    }

``catalogue.json`` is a list of already-reviewed public rows with only
``supplier`` and ``title`` keys.  A single reviewed public JSON listing in the
HAR is selected per capture through ``public_games`` (never reuse an entry
index across unrelated HAR files).
"""
from __future__ import annotations

import json
import logging
import re
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from Intelligence.loyalty import is_loyalty_path
from Intelligence.capture_restrictions import (
    assess_har,
    empty_app_shell,
    iter_har_entries,
)

logger = logging.getLogger(__name__)

SCHEMA = "igaming_stack/1"
_MANIFEST_NAME = "capture_manifest.json"
_DEFAULT_CATALOGUE = "catalogue.json"
_HTML_BUDGET = 16 * 1024 * 1024  # matches stack_evidence detector BUDGET
_HAR_LOG_PREFIX_RE = re.compile(rb'^\s*(?:\xef\xbb\xbf)?\{\s*"log"\s*:')
_HAR_COPY_CHUNK = 1024 * 1024
_SCOPE_CHOICES = ("home", "casino", "sports", "promotions", "loyalty", "terms", "payments", "other")
_PUBLIC_GAME_KEYS = {"entry", "list_path", "supplier", "title"}

# Business-function grouping for review and reporting.
_ROLE_CATEGORY = {
    "engagement_sdk": "crm_engagement",
    "onsite_messaging": "crm_engagement",
    "web_messaging": "crm_engagement",
    "inbox": "crm_engagement",
    "web_tracking": "crm_engagement",
    "personalization": "crm_engagement",
    "web_push": "crm_engagement",
    "engagement": "crm_engagement",
    "gamification": "gamification_loyalty",
    "loyalty": "gamification_loyalty",
    "platform": "platform_pam_sportsbook",
    "pam": "platform_pam_sportsbook",
    "casino_platform": "platform_pam_sportsbook",
    "platform_sdk": "platform_pam_sportsbook",
    "sportsbook": "platform_pam_sportsbook",
    "sportsbook_ui": "platform_pam_sportsbook",
    "sports_widget": "platform_pam_sportsbook",
    "odds_feed": "platform_pam_sportsbook",
    "sports_data": "platform_pam_sportsbook",
    "aggregation": "game_distribution",
    "game_distribution": "game_distribution",
    "live_casino": "game_content",
    "game_content": "game_content",
    "feature_flags": "analytics",
    "performance_monitoring": "observability",
    "remote_config": "platform_services",
    "search": "platform_services",
    "realtime_database": "platform_services",
    "realtime_messaging": "platform_services",
    "media_cdn": "infrastructure",
    "edge_trace": "infrastructure",
    "crypto_onramp": "payments",
    "mini_app_auth": "identity_auth",
    "bot_protection": "security",
    "affiliate_tracking": "affiliate_marketing",
    "click_fraud_protection": "fraud_device_intelligence",
    "localization": "platform_services",
    "rum_observability": "observability",
    "log_observability": "observability",
    "user_research": "analytics",
    "frontend_framework": "frontend_tooling",
    "frontend_assets": "frontend_tooling",
    "experimentation": "analytics",
    "headless_cms": "platform_services",
    "cloud_api": "infrastructure",
    "animation": "frontend_tooling",
    "licensing_authority": "compliance_kyc",
    "jackpot_provider": "game_content",
    "customer_support": "customer_support",
    "product_analytics": "analytics",
    "tag_container": "analytics",
    "google_tag": "analytics",
    "payment_ui": "payments_ui",
    "identity_kyc": "compliance_kyc",
    "error_monitoring": "observability",
    "device_fingerprinting": "fraud_device_intelligence",
    "advertising_pixel": "analytics",
    "advertising_analytics": "analytics",
    "advertising_network": "analytics",
    "session_replay": "analytics",
    "conversion_tracking": "analytics",
    "web_analytics": "analytics",
    "vendor_only": "unclassified_vendor",
}

_SCOPE_KEYWORDS = {
    "casino": ("casino", "slot", "slots", "games", "game", "livecasino"),
    "sports": ("sports", "sport", "sportsbook", "betting", "odds"),
    "promotions": ("promotions", "promotion", "promos", "promo", "bonus", "bonuses", "offers"),
    "loyalty": ("loyalty", "loyalty", "rewards", "reward", "vip", "gamification"),
    "terms": ("uslovi", "terms", "conditions", "legal"),
    "payments": ("nacinuplate", "payments", "payment", "deposit", "deposits", "withdraw", "withdrawals", "cashier", "wallet", "banking", "payout"),
    "home": ("home", "index", "homepage"),
}

_CHALLENGE_TITLE_RE = re.compile(
    r"\b(?:"
    r"just a moment|attention required|checking your browser|"
    r"verify you are human|one more step|access denied|ddos-guard|"
    r"service unavailable|restricted country"
    r")\b",
    re.IGNORECASE,
)
_CHALLENGE_MARKERS = (
    "cf_chl_opt",
    'id="challenge-form"',
    "challenge-error-text",
    "cf-browser-verification",
)
# Challenge widgets/JSD script references can legitimately be embedded in a
# full rendered page (e.g. Cloudflare's JSD snippet includes
# "/cdn-cgi/challenge-platform/scripts/jsd/main.js" on normal pages), so only
# treat these as restriction markers on compact challenge-sized documents.
_CHALLENGE_WIDGET_MARKERS = (
    "challenge-platform",
    "cf-chl-widget",
    "cf-chl-",
)
_RESTRICTED_IFRAME_RE = re.compile(
    r"<iframe\b[^>]*\bsrc\s*=\s*[\"'][^\"']*"
    r"(?:countryblock|country-block|geoblock|geo-block)"
    r"[^\"']*[\"']",
    re.IGNORECASE,
)
_ACCESS_RESTRICTION_RE = re.compile(
    r"<title[^>]*>\s*403\s*</title>|"
    r"not available in your country|"
    r"not available in your region|"
    r"due to regulatory requirements|"
    r"due to geolocation|"
    r"website is not available",
    re.IGNORECASE,
)

_LIMITATIONS = [
    "Passive public evidence only: no script execution, request replay or infrastructure probing.",
    "No match in a capture is not evidence that a provider is absent.",
    "Repeated observations across captures are not independent commercial sources.",
    "Primary provider / commercial relationship assignment always requires human review.",
]


# ---------------------------------------------------------------------------
# Lazy engine loading
# ---------------------------------------------------------------------------

def _load_engine():
    """Import ``stack_evidence`` from the sibling Promofy-Stack-Kit package.

    Returns (module, error_reason).  The module is imported lazily so a missing
    dependency (e.g. ijson) never breaks the rest of the pipeline.
    """
    try:
        import stack_evidence  # type: ignore
        return stack_evidence, None
    except Exception:
        pass

    kit_dir = Path(__file__).resolve().parents[2] / "Promofy-Stack-Kit"
    if (kit_dir / "stack_evidence").is_dir():
        try:
            import sys

            if str(kit_dir) not in sys.path:
                sys.path.insert(0, str(kit_dir))
            import stack_evidence  # type: ignore
            return stack_evidence, None
        except Exception as exc:  # noqa: BLE001
            logger.warning("stack_evidence import failed: %s", type(exc).__name__)
            return None, "stack_evidence_unavailable"
    return None, "stack_evidence_unavailable"


def _registry_metadata(stack) -> Dict[str, Any]:
    try:
        from stack_evidence.detector import RULES, VERSION  # type: ignore

        return {
            "name": "promofy-stack-evidence",
            "version": VERSION,
            "rule_count": len(RULES),
            "provider_count": len({
                r["provider"] for r in RULES if r.get("kind") != "json"
            }),
        }
    except Exception:  # noqa: BLE001
        return {"name": "promofy-stack-evidence", "version": None,
                "rule_count": None, "provider_count": None}


# ---------------------------------------------------------------------------
# Manifest / catalogue helpers
# ---------------------------------------------------------------------------

def _read_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _load_manifest(raw_dir: Path) -> Tuple[Dict[str, Any], List[str]]:
    path = raw_dir / _MANIFEST_NAME
    if not path.is_file():
        return {}, []
    try:
        data = _read_json(path)
    except Exception:  # noqa: BLE001 - never echo raw file content
        return {}, ["manifest_invalid"]
    if not isinstance(data, dict):
        return {}, ["manifest_invalid"]
    return data, []


def _load_catalogue(raw_dir: Path, manifest: Dict[str, Any]) -> Tuple[Optional[List[Dict[str, Any]]], List[str]]:
    """Load reviewed normalized public catalogue rows (supplier/title only)."""
    rel = manifest.get("catalogue_file", _DEFAULT_CATALOGUE)
    if not isinstance(rel, str) or not rel or Path(rel).is_absolute():
        return None, ["catalogue_invalid_path"]
    candidate = (raw_dir / rel).resolve()
    try:
        candidate.relative_to(raw_dir.resolve())
    except ValueError:
        return None, ["catalogue_invalid_path"]
    if not candidate.is_file():
        return None, []
    try:
        rows = _read_json(candidate)
    except Exception:  # noqa: BLE001
        return None, ["catalogue_invalid"]
    if not isinstance(rows, list) or len(rows) > 30000:
        return None, ["catalogue_invalid"]
    projected: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            return None, ["catalogue_invalid"]
        entry = {}
        for key in ("supplier", "title"):
            value = row.get(key)
            if value is not None and not isinstance(value, str):
                return None, ["catalogue_invalid"]
            entry[key] = value
        if not (entry.get("supplier") or entry.get("title")):
            continue
        projected.append(entry)
    return projected, []


def _manifest_entry(manifest: Dict[str, Any], stem: str) -> Dict[str, Any]:
    captures = manifest.get("captures")
    if not isinstance(captures, dict):
        return {}
    for key in (stem + ".har", stem + ".html", stem):
        entry = captures.get(key)
        if isinstance(entry, dict):
            return entry
    return {}


def _tokenize(value: str) -> List[str]:
    return [t for t in re.split(r"[^a-z0-9]+", value.lower()) if t]


def _infer_scope(stem: str, domain: str) -> str:
    """Infer page scope from a capture filename, ignoring the domain tokens."""
    stem_lower = stem.lower()
    domain_lower = domain.lower()
    variants = {
        domain_lower,
        domain_lower.replace(".", "_"),
        domain_lower.replace("-", "_"),
        domain_lower.replace(":", "_"),
        domain_lower.replace("_", "."),
    }
    if domain_lower and not domain_lower.startswith("www."):
        variants.add("www." + domain_lower)
    starts_with_domain = any(
        variant and stem_lower.startswith(variant) for variant in variants
    )
    cleaned = stem_lower
    # Prefer filename metadata after "__" (scope/subkind/path) so a subdomain
    # like promotion.betlive.com does not force a VIP/loyalty page into the
    # promotions bucket.
    if "__" in stem_lower:
        _host_part, cleaned = stem_lower.split("__", 1)
    else:
        for variant in variants:
            if variant:
                cleaned = cleaned.replace(variant, " ")
    tokens = _tokenize(cleaned)
    if is_loyalty_path(set(tokens)):
        return "loyalty"
    for scope, keywords in _SCOPE_KEYWORDS.items():
        if any(token in keywords for token in tokens):
            return scope
    if "network" in tokens:
        return "home"
    # HarCaptureExtension stores the homepage as "<domain>_<uid>.har" with no
    # path segment; treat that (and any remaining hex uid tokens) as home.
    if starts_with_domain and (
        not tokens or all(re.fullmatch(r"[0-9a-f]{6,32}", t) for t in tokens)
    ):
        return "home"
    return "other"


def _looks_restricted(html: str) -> bool:
    """Detect obvious anti-bot challenge pages (conservative markers)."""
    if not html:
        return False
    head = html[:262144]
    title_matches = list(re.finditer(r"<title[^>]*>(.*?)</title>", head, re.I | re.S))
    first_title = ""
    if title_matches:
        first_title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", title_matches[0].group(1))).strip()
    if first_title:
        if _CHALLENGE_TITLE_RE.search(first_title):
            return True
        # A real page title means later embedded challenge markup (for example
        # an appended Cloudflare challenge shell/template) must not discard a
        # substantive capture. Still honour explicit geo/regulatory notices.
        if _RESTRICTED_IFRAME_RE.search(head) or _ACCESS_RESTRICTION_RE.search(head):
            return True
        if len(html) < 50000 and any(
            marker in head.lower() for marker in _CHALLENGE_WIDGET_MARKERS
        ):
            return True
        return False
    if _RESTRICTED_IFRAME_RE.search(head):
        return True
    if _ACCESS_RESTRICTION_RE.search(head):
        return True
    low = head.lower()
    if any(marker in low for marker in _CHALLENGE_MARKERS):
        return True
    # Challenge widgets can legitimately be embedded (e.g. login Turnstile) in
    # a full rendered page, so only treat these as restriction markers on
    # compact challenge-sized documents.
    if len(html) < 50000 and any(
        marker in low for marker in _CHALLENGE_WIDGET_MARKERS
    ):
        return True
    return False


# ---------------------------------------------------------------------------
# Capture discovery
# ---------------------------------------------------------------------------

@dataclass
class _Capture:
    capture_id: str
    html_path: Optional[Path]
    har_path: Optional[Path]
    scope: str
    restricted: bool
    page_ref: Optional[str]
    public_games: Optional[Dict[str, Any]]
    observed_at: str


def _discover_captures(raw_dir: Path, manifest: Dict[str, Any]) -> List[_Capture]:
    domain = raw_dir.parent.name
    defaults = manifest.get("defaults") if isinstance(manifest.get("defaults"), dict) else {}
    default_scope = defaults.get("scope")
    if default_scope not in _SCOPE_CHOICES:
        default_scope = None

    hars = {p.stem: p for p in sorted(raw_dir.glob("*.har")) if p.is_file()}
    htmls = {p.stem: p for p in sorted(raw_dir.glob("*.html")) if p.is_file()}

    captures: List[_Capture] = []
    for stem in sorted(set(hars) | set(htmls)):
        html_path = htmls.get(stem)
        har_path = hars.get(stem)
        entry = _manifest_entry(manifest, stem)

        scope = entry.get("scope")
        if scope not in _SCOPE_CHOICES:
            scope = default_scope or _infer_scope(stem, domain)

        ts_source = html_path or har_path
        observed_at = entry.get("observed_at")
        if not isinstance(observed_at, str) or not observed_at:
            mtime = ts_source.stat().st_mtime if ts_source and ts_source.exists() else None
            observed_at = (
                datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
                if mtime is not None
                else datetime.now(timezone.utc).isoformat()
            )

        page_ref = entry.get("page_ref")
        if not isinstance(page_ref, str) or not page_ref:
            page_ref = None

        public_games = entry.get("public_games")
        if not isinstance(public_games, dict):
            public_games = None

        restricted = entry.get("restricted") is True

        captures.append(
            _Capture(
                capture_id=stem,
                html_path=html_path,
                har_path=har_path,
                scope=scope,
                restricted=restricted,
                page_ref=page_ref,
                public_games=public_games,
                observed_at=observed_at,
            )
        )
    return captures


# ---------------------------------------------------------------------------
# Per-capture execution
# ---------------------------------------------------------------------------

def _build_public_games(stack, config: Dict[str, Any]):
    if not set(config) <= _PUBLIC_GAME_KEYS or "entry" not in config:
        raise ValueError("invalid public_games configuration")
    return stack.PublicGames(**config)


def _read_html(path: Optional[Path]) -> str:
    if path is None:
        return ""
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        return fh.read(_HTML_BUDGET + 1)


def _prepare_har(har_path: Path) -> Tuple[str, Optional[tempfile.TemporaryDirectory]]:
    """Return a HAR path the engine can stream as a standard ``log.entries``.

    ``HarCaptureExtension`` writes one HAR entry per file rather than a full
    HAR log. Wrap such entries in a temporary standard HAR without modifying
    the raw capture artifact; the engine still streams from disk.
    """
    with open(har_path, "rb") as fh:
        head = fh.read(4096)
    if _HAR_LOG_PREFIX_RE.match(head):
        return str(har_path), None

    temp_dir = tempfile.TemporaryDirectory(prefix="igaming_stack_har_")
    wrapped = Path(temp_dir.name) / har_path.name
    try:
        with open(har_path, "rb") as src, open(wrapped, "wb") as dst:
            dst.write(b'{"log":{"version":"1.2","entries":[')
            while True:
                chunk = src.read(_HAR_COPY_CHUNK)
                if not chunk:
                    break
                dst.write(chunk)
            dst.write(b"]}}")
    except Exception:
        temp_dir.cleanup()
        raise
    return str(wrapped), temp_dir


def _validate_config(cap: _Capture, catalogue_rows: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    """Return a fixed config error code, or None when config is usable."""
    if cap.public_games is not None:
        if not set(cap.public_games) <= _PUBLIC_GAME_KEYS or "entry" not in cap.public_games:
            return "invalid_capture_config"
        entry = cap.public_games.get("entry")
        if isinstance(entry, bool) or not isinstance(entry, int) or entry < 0:
            return "invalid_capture_config"
        if cap.har_path is None:
            return "invalid_capture_config"
        if cap.scope != "casino":
            return "invalid_capture_config"
        if catalogue_rows:
            return "invalid_capture_config"
    if cap.page_ref is not None and cap.har_path is None:
        return "invalid_capture_config"
    return None


def _blocked_provider_findings(
    stack,
    har_path: Optional[Path],
    existing_findings: List[Dict[str, Any]],
    excluded: set[int],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Report failed provider asset/widget requests without overstating them."""
    if har_path is None:
        return [], []
    try:
        from stack_evidence.detector import match_asset, match_html_path  # type: ignore
    except Exception:  # noqa: BLE001
        return [], []
    existing = {
        (str(item.get("provider") or ""), str(item.get("component") or ""))
        for item in existing_findings
        if isinstance(item, dict)
    }
    findings: List[Dict[str, Any]] = []
    warnings: set = set()
    seen = set()
    for index, entry in enumerate(iter_har_entries(Path(har_path))):
        if index in excluded:
            continue
        request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
        response = entry.get("response") if isinstance(entry.get("response"), dict) else {}
        status = response.get("status")
        if not isinstance(status, int) or status < 400:
            continue
        url = request.get("url")
        method = str(request.get("method") or "GET").upper()
        if not isinstance(url, str) or method not in {"GET", "POST"}:
            continue
        rules = list(match_asset(url)) + list(match_html_path(url))
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            provider = str(rule.get("provider") or "").strip()
            component = str(rule.get("role") or "component").strip() or "component"
            if not provider:
                continue
            if component not in {
                "sportsbook", "sports_widget", "sportsbook_ui",
                "sports_data", "odds_feed",
            }:
                continue
            key = (provider, component, str(rule.get("id") or ""))
            if key in seen:
                continue
            seen.add(key)
            if (provider, component) in existing:
                continue
            existing.add((provider, component))
            findings.append({
                "provider": provider,
                "component": component,
                "category": _category_for(component),
                "state": "request_blocked",
                "signals": [{
                    "rule": str(rule.get("id") or ""),
                    "observations": [f"http_{status}"],
                }],
                "review_required": True,
                "note": str(rule.get("limit") or "Request was blocked or failed; do not infer delivery."),
            })
            warnings.add("blocked_provider_request_observed")
    return findings, sorted(warnings)


_HTML_PLATFORM_WIDGETS = (
    {
        "rule": "kambi_widget",
        "provider": "Kambi",
        "component": "sportsbook",
        "pattern": re.compile(
            r'id=["\']KambiBC["\']|kambi-api\s*=', re.IGNORECASE
        ),
        "note": (
            "Kambi Sportsbook widget mount element observed in page markup; "
            "passive reference only, not proof of a live commercial contract."
        ),
    },
)


def _html_platform_widget_findings(
    html_text: str,
    existing_findings: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not html_text:
        return []
    existing = {
        (str(row.get("provider") or ""), str(row.get("component") or ""))
        for row in existing_findings
        if isinstance(row, dict)
    }
    findings: List[Dict[str, Any]] = []
    for marker in _HTML_PLATFORM_WIDGETS:
        key = (marker["provider"], marker["component"])
        if key in existing:
            continue
        if not marker["pattern"].search(html_text):
            continue
        findings.append({
            "provider": marker["provider"],
            "component": marker["component"],
            "category": _category_for(marker["component"]),
            "state": "reference_only",
            "signals": [{
                "rule": marker["rule"],
                "observations": ["component_attribute"],
            }],
            "review_required": True,
            "note": marker["note"],
        })
    return findings


def _run_capture(
    cap: _Capture,
    stack,
    catalogue_rows: Optional[List[Dict[str, Any]]],
) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "capture_id": cap.capture_id,
        "scope": cap.scope,
        "observed_at": cap.observed_at,
        "files": {
            "html": cap.html_path.name if cap.html_path else None,
            "har": cap.har_path.name if cap.har_path else None,
        },
        "outcome": "incomplete",
        "reason": None,
        "coverage": None,
        "warnings": [],
        "restriction_signals": [],
        "excluded_assets": {},
        "conflicting_pairs": [],
        "findings": [],
        "primary_providers": {},
    }

    config_error = _validate_config(cap, catalogue_rows)
    if config_error:
        base["reason"] = "invalid_capture_config"
        base["warnings"] = ["manifest_config_invalid"]
        return base

    restrictions = assess_har(
        iter_har_entries(cap.har_path) if cap.har_path else (),
        cap.har_path.parent.parent.name if cap.har_path else "",
    )
    restricted = cap.restricted or restrictions.restricted
    if restrictions.signals:
        base["restriction_signals"] = restrictions.signals
        base["warnings"] = restrictions.warnings()
        base["excluded_request_count"] = len(restrictions.excluded)
    html_text = ""
    try:
        if not restricted:
            html_text = _read_html(cap.html_path)
            if len(html_text) > _HTML_BUDGET:
                base["reason"] = "invalid_capture"
                base["warnings"] = ["html_over_budget"]
                return base
            if _looks_restricted(html_text) or (restrictions.signals and not html_text.strip()):
                restricted = True
    except Exception:  # noqa: BLE001 - never echo raw content
        base["reason"] = "invalid_capture"
        base["warnings"] = ["html_unreadable"]
        return base

    temp_dir = None
    try:
        public_games = (
            _build_public_games(stack, cap.public_games)
            if cap.public_games is not None and not restricted
            else None
        )
        catalogue = (
            catalogue_rows
            if cap.scope == "casino" and catalogue_rows and not restricted else None
        )
        har_arg = None
        if not restricted and cap.har_path is not None:
            har_arg, temp_dir = _prepare_har(cap.har_path)
        result = stack.analyze(
            html="" if restricted else html_text,
            har=har_arg,
            excluded_entries=restrictions.excluded,
            scope=cap.scope,
            page_ref=cap.page_ref,
            catalogue=catalogue,
            public_games=public_games,
            restricted=restricted,
        )
    except Exception as exc:  # noqa: BLE001 - raw exceptions can contain capture data
        logger.debug("igaming_stack capture %s raised %s", cap.capture_id, type(exc).__name__)
        base["reason"] = "invalid_capture"
        base["warnings"] = ["capture_parse_error"]
        return base
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()

    base["coverage"] = result.get("coverage", {})
    result_findings = list(result.get("findings", []) or [])
    if not restricted:
        widget_findings = _html_platform_widget_findings(html_text, result_findings)
        if widget_findings:
            result_findings.extend(widget_findings)
    blocked_findings, blocked_warnings = (
        _blocked_provider_findings(stack, cap.har_path, result_findings, restrictions.excluded)
        if not restricted else ([], [])
    )
    if blocked_findings:
        result_findings.extend(blocked_findings)
    base["warnings"] = sorted(
        set(base.get("warnings") or [])
        | set(result.get("warnings", []))
        | set(blocked_warnings)
    )
    base["excluded_assets"] = result.get("excluded_assets", {})
    base["conflicting_pairs"] = result.get("conflicting_pairs", [])
    base["findings"] = result_findings
    base["primary_providers"] = result.get("primary_providers", {})
    if isinstance(result.get("json_catalogue"), dict):
        base["json_catalogue"] = result["json_catalogue"]

    coverage = base["coverage"] or {}
    if restricted:
        base["outcome"] = "incomplete"
        base["reason"] = "access_restricted"
    elif empty_app_shell(html_text):
        base["outcome"] = "incomplete"
        base["reason"] = "empty_app_shell"
    elif not coverage.get("html_processed") and not coverage.get("har"):
        base["outcome"] = "incomplete"
        base["reason"] = "empty_capture"
    elif base["conflicting_pairs"]:
        base["outcome"] = "review_conflict"
    elif base["findings"]:
        base["outcome"] = "review_observations"
    else:
        base["outcome"] = "no_match_in_capture"
    return base


# ---------------------------------------------------------------------------
# Aggregation (L1/L2 output shaping)
# ---------------------------------------------------------------------------

def _category_for(role: str) -> str:
    return _ROLE_CATEGORY.get(role, "other")


def _aggregate(captures: List[Dict[str, Any]]) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []
    warnings: set = set()
    excluded: Dict[str, set] = defaultdict(set)
    conflicts: List[Dict[str, Any]] = []

    for cap in captures:
        warnings.update(cap.get("warnings", []))
        for rule_id, reasons in (cap.get("excluded_assets") or {}).items():
            excluded[rule_id].update(reasons or [])
        for pair in cap.get("conflicting_pairs") or []:
            conflicts.append({
                "capture_id": cap["capture_id"],
                "scope": cap["scope"],
                "pair": list(pair),
            })
        for finding in cap.get("findings") or []:
            findings.append({
                "capture_id": cap["capture_id"],
                "scope": cap["scope"],
                "provider": finding["provider"],
                "component": finding["component"],
                "category": _category_for(finding["component"]),
                "state": finding["state"],
                "signals": finding.get("signals", []),
                "review_required": bool(finding.get("review_required", True)),
            })

    # Provider-level summary across captures.
    grouped: Dict[str, Dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for f in findings:
        g = grouped[f["provider"]]
        g["components"].add(f["component"])
        g["categories"].add(f["category"])
        g["states"].add(f["state"])
        g["scopes"].add(f["scope"])
        g["captures"].add(f["capture_id"])
        for signal in f.get("signals", []):
            g["rules"].add(signal.get("rule", ""))

    provider_summary = {
        provider: {key: sorted(value) for key, value in data.items()}
        for provider, data in sorted(grouped.items())
    }

    categories: Dict[str, set] = defaultdict(set)
    for provider, data in provider_summary.items():
        for category in data["categories"]:
            categories[category].add(provider)

    state_counts = Counter(f["state"] for f in findings)

    review_queue: List[Dict[str, Any]] = []
    for f in findings:
        review_queue.append({
            "type": "component_observation",
            "capture_id": f["capture_id"],
            "scope": f["scope"],
            "provider": f["provider"],
            "component": f["component"],
            "category": f["category"],
            "state": f["state"],
            "rule_ids": sorted({s.get("rule", "") for s in f.get("signals", [])}),
            "review_required": True,
            "next_action": "verify role, deployment and scope before any relationship record",
        })
    for conflict in conflicts:
        review_queue.append({
            "type": "conflicting_pair",
            "capture_id": conflict["capture_id"],
            "scope": conflict["scope"],
            "pair": conflict["pair"],
            "review_required": True,
            "next_action": "inspect the two studio/title rules that disagreed",
        })

    return {
        "findings": findings,
        "provider_summary": provider_summary,
        "categories": {k: sorted(v) for k, v in sorted(categories.items())},
        "evidence_state_counts": dict(sorted(state_counts.items())),
        "warnings": sorted(warnings),
        "excluded_assets": {k: sorted(v) for k, v in sorted(excluded.items())},
        "conflicting_pairs": conflicts,
        "review_queue": review_queue,
    }


# ---------------------------------------------------------------------------
# L3: snapshot + reconciliation
# ---------------------------------------------------------------------------

def _history_dir(analysis_dir: Path) -> Path:
    return analysis_dir / "history" / "igaming_stack"


def _load_latest_snapshot(history_dir: Path) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    if not history_dir.is_dir():
        return None, None
    for path in sorted(history_dir.glob("*.json"), reverse=True):
        try:
            snap = _read_json(path)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(snap, dict) and snap.get("schema") == SCHEMA:
            return path.name, snap
    return None, None


def _build_snapshot(result: Dict[str, Any], generated_at: str) -> Dict[str, Any]:
    capture_rows = []
    for cap in result["captures"]:
        coverage = cap.get("coverage") or {}
        complete = bool(cap.get("outcome") != "incomplete" and not coverage.get("restricted"))
        capture_rows.append({
            "capture_id": cap["capture_id"],
            "scope": cap["scope"],
            "outcome": cap["outcome"],
            "restricted": bool(coverage.get("restricted")),
            "html_processed": bool(coverage.get("html_processed")),
            "har_considered": bool(coverage.get("har")),
            "complete": complete,
        })
    return {
        "schema": SCHEMA,
        "generated_at": generated_at,
        "registry_version": (result.get("registry") or {}).get("version"),
        "captures": capture_rows,
        "findings": [
            {
                "capture_id": f["capture_id"],
                "scope": f["scope"],
                "provider": f["provider"],
                "component": f["component"],
                "state": f["state"],
            }
            for f in result["findings"]
        ],
        "conflicting_pairs": [c["pair"] for c in result["conflicting_pairs"]],
    }


def _complete_scopes(snapshot: Dict[str, Any]) -> set:
    return {
        c["scope"]
        for c in snapshot.get("captures", [])
        if c.get("complete") and not c.get("restricted")
    }


def _finding_map(snapshot: Dict[str, Any], scopes: set) -> Dict[Tuple[str, str, str], set]:
    mapping: Dict[Tuple[str, str, str], set] = defaultdict(set)
    for f in snapshot.get("findings", []):
        if f.get("scope") in scopes:
            mapping[(f["scope"], f["provider"], f["component"])].add(f["state"])
    return mapping


def _reconcile(previous: Dict[str, Any], current: Dict[str, Any]) -> Dict[str, Any]:
    comparable = sorted(_complete_scopes(previous) & _complete_scopes(current))
    prev_map = _finding_map(previous, set(comparable))
    curr_map = _finding_map(current, set(comparable))

    new_components = [
        {"scope": key[0], "provider": key[1], "component": key[2], "states": sorted(states)}
        for key, states in sorted(curr_map.items())
        if key not in prev_map
    ]
    no_longer_observed = [
        {"scope": key[0], "provider": key[1], "component": key[2], "states": sorted(states)}
        for key, states in sorted(prev_map.items())
        if key not in curr_map
    ]
    state_changes = []
    for key in sorted(set(prev_map) & set(curr_map)):
        if prev_map[key] != curr_map[key]:
            state_changes.append({
                "scope": key[0],
                "provider": key[1],
                "component": key[2],
                "previous_states": sorted(prev_map[key]),
                "current_states": sorted(curr_map[key]),
            })

    prev_conflicts = {tuple(p) for p in previous.get("conflicting_pairs", [])}
    curr_conflicts = {tuple(p) for p in current.get("conflicting_pairs", [])}

    review_tasks: List[Dict[str, Any]] = []
    for item in new_components:
        review_tasks.append({
            "task": "new_component_observed",
            **item,
            "note": "Requires corroboration before any relationship record.",
        })
    for item in state_changes:
        review_tasks.append({"task": "evidence_state_changed", **item})
    for item in no_longer_observed:
        review_tasks.append({
            "task": "previously_observed_not_in_current",
            **item,
            "note": "Possible change only; repeat a comparable capture before any churn conclusion.",
        })
    for pair in sorted(curr_conflicts - prev_conflicts):
        review_tasks.append({"task": "new_conflicting_pair", "pair": list(pair)})

    return {
        "comparable_scopes": comparable,
        "new_components": new_components,
        "state_changes": state_changes,
        "no_longer_observed": no_longer_observed,
        "new_conflicts": [list(p) for p in sorted(curr_conflicts - prev_conflicts)],
        "resolved_conflicts": [list(p) for p in sorted(prev_conflicts - curr_conflicts)],
        "review_tasks": review_tasks,
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def analyze(
    raw_dir: Path,
    *,
    analysis_dir: Optional[Path] = None,
    write_history: bool = True,
) -> Dict[str, Any]:
    """Analyze ``data/<domain>/raw/`` for iGaming technology evidence.

    Args:
        raw_dir: Path to the raw artifact directory (``.html``/``.har`` pairs).
        analysis_dir: Where the L3 history snapshots are stored.  Defaults to
            the sibling ``analysis`` directory of ``raw_dir``.
        write_history: Persist a snapshot and compare with the previous one.

    Returns:
        A dictionary containing aggregated findings, provider summary,
        evidence states, review queue, warnings/exclusions and history
        reconciliation.  Raw HTML/HAR content is never included.
    """
    raw_dir = Path(raw_dir)
    empty: Dict[str, Any] = {
        "schema": SCHEMA,
        "registry": {"name": "promofy-stack-evidence", "version": None,
                     "rule_count": None, "provider_count": None},
        "layers": {
            "L1_documented_integration_matching": {"status": "complete", "ai_calls": 0},
            "L2_game_catalogue_classification": {"status": "not_applicable", "ai_calls": 0},
            "L3_evidence_reconciliation": {"status": "complete", "ai_calls": 0},
            "L4_commercial_verification": {"status": "review_queue_only", "ai_calls": 0},
        },
        "coverage": {
            "captures_total": 0, "completed_captures": 0,
            "restricted_captures": 0, "incomplete_captures": 0,
            "scopes": [], "catalogue_rows": 0, "public_listing_selectors": 0,
            "capture_ids": [],
        },
        "findings": [],
        "provider_summary": {},
        "categories": {},
        "evidence_state_counts": {},
        "warnings": [],
        "excluded_assets": {},
        "conflicting_pairs": [],
        "review_queue": [],
        "history": {"enabled": bool(write_history)},
        "captures": [],
        "limitations": list(_LIMITATIONS),
    }

    stack, error = _load_engine()
    if stack is None:
        empty["error"] = error
        return empty

    manifest, manifest_warnings = _load_manifest(raw_dir)
    catalogue_rows, catalogue_warnings = _load_catalogue(raw_dir, manifest)
    captures = _discover_captures(raw_dir, manifest)

    result: Dict[str, Any] = {
        "schema": SCHEMA,
        "registry": _registry_metadata(stack),
        "layers": {},
        "coverage": {},
        "findings": [],
        "provider_summary": {},
        "categories": {},
        "evidence_state_counts": {},
        "warnings": [],
        "excluded_assets": {},
        "conflicting_pairs": [],
        "review_queue": [],
        "history": {"enabled": bool(write_history)},
        "captures": [],
        "limitations": list(_LIMITATIONS),
    }

    if not captures:
        result["layers"] = empty["layers"]
        result["coverage"] = empty["coverage"]
        result["warnings"] = sorted(set(manifest_warnings + catalogue_warnings))
        return result

    capture_results = [
        _run_capture(cap, stack, catalogue_rows if cap.scope == "casino" else None)
        for cap in captures
    ]
    result["captures"] = capture_results

    aggregated = _aggregate(capture_results)
    result.update(aggregated)

    json_catalogues = [
        cap.get("json_catalogue")
        for cap in capture_results
        if isinstance(cap.get("json_catalogue"), dict)
    ]
    if json_catalogues:
        rules_used = set()
        suppliers = set()
        titles = set()
        pairs = set()
        records = 0
        for item in json_catalogues:
            rules_used.update(str(rule_id) for rule_id in (item.get("rules") or []) if rule_id)
            records += int(item.get("records") or 0)
            suppliers.update(str(name) for name in (item.get("suppliers") or []) if name)
            titles.update(str(name) for name in (item.get("titles") or []) if name)
            for pair in item.get("pairs") or []:
                if isinstance(pair, dict) and pair.get("supplier") and pair.get("title"):
                    pairs.add((str(pair["supplier"]), str(pair["title"])))
        result["json_catalogue"] = {
            "rules": sorted(rules_used),
            "records": records,
            "unique_suppliers": len(suppliers),
            "suppliers": sorted(suppliers)[:500],
            "unique_titles": len(titles),
            "titles": sorted(titles)[:500],
            "unique_pairs": len(pairs),
            "pairs": [
                {"supplier": supplier, "title": title}
                for supplier, title in sorted(pairs)[:500]
            ],
        }

    extra_warnings = set(manifest_warnings + catalogue_warnings)
    if catalogue_rows and any(cap.scope != "casino" for cap in captures):
        extra_warnings.add("catalogue_scope_ignored")
    result["warnings"] = sorted(set(result["warnings"]) | extra_warnings)

    completed = sum(1 for c in capture_results if c["outcome"] != "incomplete")
    restricted_count = sum(
        1 for c in capture_results
        if c["outcome"] == "incomplete" and c.get("reason") == "access_restricted"
    )
    public_listing_selectors = sum(1 for cap in captures if cap.public_games is not None)
    result["coverage"] = {
        "captures_total": len(capture_results),
        "completed_captures": completed,
        "restricted_captures": restricted_count,
        "incomplete_captures": len(capture_results) - completed,
        "scopes": sorted({cap.scope for cap in captures}),
        "catalogue_rows": len(catalogue_rows or []),
        "public_listing_selectors": public_listing_selectors,
        "capture_ids": [cap.capture_id for cap in captures],
    }
    if json_catalogues:
        result["coverage"]["json_catalogue_records"] = int(
            (result.get("json_catalogue") or {}).get("records") or 0
        )

    casino_applied = any(cap.scope == "casino" for cap in captures)
    catalogue_applied = casino_applied or bool(json_catalogues)
    reconciliation = "complete"
    history: Dict[str, Any] = {"enabled": bool(write_history)}

    if write_history:
        history_dir = _history_dir(Path(analysis_dir) if analysis_dir else raw_dir.parent / "analysis")
        generated_at = _now_iso()
        snapshot = _build_snapshot(result, generated_at)

        prev_name, previous = _load_latest_snapshot(history_dir)
        comparison = _reconcile(previous, snapshot) if previous is not None else None

        history_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        saved_name = f"{stamp}.json"
        counter = 1
        while (history_dir / saved_name).exists():
            saved_name = f"{stamp}_{counter}.json"
            counter += 1
        with open(history_dir / saved_name, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh, indent=2, sort_keys=True)

        history = {
            "enabled": True,
            "snapshot_saved": saved_name,
            "previous_snapshot": prev_name,
            "previous_generated_at": previous.get("generated_at") if previous else None,
            "baseline": previous is None,
            "comparison": comparison,
        }
    else:
        reconciliation = "skipped"

    result["history"] = history
    result["layers"] = {
        "L1_documented_integration_matching": {
            "status": "complete",
            "engine": "stack_evidence",
            "ai_calls": 0,
        },
        "L2_game_catalogue_classification": {
            "status": "applied" if catalogue_applied else "not_applicable",
            "catalogue_rows": len(catalogue_rows or []),
            "public_listing_selectors": public_listing_selectors,
            "json_catalogue_records": int(
                (result.get("json_catalogue") or {}).get("records") or 0
            ) if json_catalogues else 0,
            "ai_calls": 0,
        },
        "L3_evidence_reconciliation": {
            "status": reconciliation,
            "baseline": history.get("baseline"),
            "ai_calls": 0,
        },
        "L4_commercial_verification": {
            "status": "review_queue_only",
            "ai_calls": 0,
            "note": "No external or AI calls; use review_queue for selective follow-up.",
        },
    }
    return result
