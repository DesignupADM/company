"""Shared normalized evidence layer built once from raw public captures.

All analyzers and post-processing modules should consume the same normalized
view of a capture instead of independently re-interpreting raw files.  The
normalizer is deliberately conservative about what it retains:

* It NEVER copies raw HTML, HAR headers, cookies, request/response bodies or
  query values into the normalized output.
* URLs are reduced to host + redacted path + query *keys* only.
* Every observation has a stable ``evidence_id`` derived from its capture and
  normalized coordinates, so findings can reference it later.

The output is a bounded JSON-serialisable structure written to
``analysis/evidence_normalized.json`` and consumed by provider/catalogue
resolution, scope discovery, enrichment planning and the AI projection.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import parse_qsl, urlsplit

from Intelligence.loyalty import is_loyalty_path
from Intelligence.capture_restrictions import (
    assess_har,
    empty_app_shell,
)

SCHEMA = "evidence_normalized/1"

_OPAQUE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_~+=.-]{32,}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,}$")
_LOCALE_RE = re.compile(r"^[a-z]{2}(?:-[a-z]{2,3})?$", re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_CHALLENGE_RE = re.compile(
    r"\b(?:just a moment|attention required|checking your browser|"
    r"verify you are human|one more step|access denied|ddos-guard|"
    r"service unavailable|restricted country)\b",
    re.I,
)
_MAX_HAR_ENTRIES_PER_CAPTURE = 800
_MAX_RECORDS = 3000
_MAX_PATH = 400

_SCOPE_KEYWORDS = (
    ("payments", ("nacinuplate", "payments", "payment", "deposit", "deposits", "withdraw", "withdrawals", "withdrawal", "cashier", "wallet", "banking", "payout")),
    ("terms", ("uslovi", "terms", "conditions", "legal", "privacy", "cookie", "cookies", "subprocessor")),
    ("promotions", ("promotion", "promotions", "promos", "bonus", "bonuses", "offer", "offers", "promo")),
    ("sports", ("sports", "sport", "sportsbook", "betting", "odds")),
    ("loyalty", ("loyalty", "vip", "rewards", "gamification")),
    ("casino", ("casino", "slot", "slots", "games", "livecasino", "live-casino")),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _redact_path(path: str) -> str:
    parts: List[str] = []
    for segment in (path or "/").split("/"):
        if (
            segment
            and not segment.endswith(
                (".js", ".css", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".ico")
            )
            and (_UUID_RE.match(segment) or _OPAQUE_PATH_SEGMENT_RE.match(segment))
        ):
            parts.append("[REDACTED]")
        else:
            parts.append(segment)
    return ("/".join(parts) or "/")[:_MAX_PATH]


def normalize_url(raw_url: Any) -> Dict[str, Any]:
    """Return host + redacted path + query *keys* only (never query values)."""
    if not isinstance(raw_url, str) or not raw_url.strip() or len(raw_url) > 16384:
        return {}
    try:
        parsed = urlsplit(raw_url.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return {}
    if not host:
        return {}
    query_keys = sorted({
        str(key)[:80]
        for key, _value in parse_qsl(parsed.query, keep_blank_values=True)
        if str(key)
    })[:25]
    return {
        "scheme": (parsed.scheme or "https").lower(),
        "host": host,
        "path": _redact_path(parsed.path or "/"),
        "query_keys": query_keys,
        "has_query": bool(parsed.query),
        "query_redacted": bool(parsed.query),
    }


def redact_source_url(raw_url: Any) -> str:
    """Return scheme://host/path only; query values never enter evidence."""
    parts = normalize_url(raw_url)
    if not parts:
        return ""
    return f"{parts['scheme']}://{parts['host']}{parts['path']}"


def _base_domain(value: str) -> str:
    host = str(value or "").strip().lower().split(":", 1)[0].strip(".")
    return host[4:] if host.startswith("www.") else host


def _is_first_party(host: str, domain: str) -> bool:
    if not host or not domain:
        return False
    return host == domain or host.endswith("." + domain)


def _norm_scope_hint(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in {"home", "casino", "sports", "promotions", "loyalty", "terms", "payments", "other"} else ""


def infer_scope(url: str, stem: str, domain: str = "") -> str:
    """Infer page scope from URL path and capture filename."""
    try:
        path = urlsplit(url or "").path or ""
    except ValueError:
        path = ""
    path_tokens = set(re.findall(r"[a-z0-9]+", (path or "").casefold()))
    if is_loyalty_path(path_tokens):
        return "loyalty"
    for scope, keywords in _SCOPE_KEYWORDS:
        if path_tokens & set(keywords):
            return scope
    tokens = set(re.findall(r"[a-z0-9]+", (path + " " + stem).casefold()))
    if domain:
        tokens.discard(domain.casefold())
    tokens -= path_tokens
    if is_loyalty_path(tokens):
        return "loyalty"
    for scope, keywords in _SCOPE_KEYWORDS:
        if tokens & set(keywords):
            return scope
    cleaned = (path or "/").strip("/").casefold()
    if not cleaned or cleaned in {"home", "index"} or "network_" in stem.casefold() or re.search(
        r"(?:^|_)home(?:$|_)", stem.casefold()
    ):
        return "home"
    return "other"


def _market_scope(url: str) -> str:
    try:
        segments = (urlsplit(url or "").path or "").split("/")
    except ValueError:
        segments = []
    for segment in segments:
        if _LOCALE_RE.match(segment):
            return segment.lower()
    return "global"


def _har_entries(data: Any) -> List[Dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    log = data.get("log")
    if isinstance(log, dict) and isinstance(log.get("entries"), list):
        return [entry for entry in log["entries"] if isinstance(entry, dict)]
    if "request" in data or "response" in data:
        return [data]
    return []


def _first_document_url(entries: Iterable[Dict[str, Any]]) -> str:
    first_any = ""
    for entry in entries:
        request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
        response = entry.get("response") if isinstance(entry.get("response"), dict) else {}
        content = response.get("content") if isinstance(response.get("content"), dict) else {}
        url = request.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        if not first_any:
            first_any = url
        resource_type = str(entry.get("_resourceType") or "").lower()
        mime = str(content.get("mimeType") or "").lower()
        if resource_type == "document" or "text/html" in mime:
            return url
    return first_any


def _page_url_from_stem(domain: str, stem: str) -> str:
    parts = stem.split("__", 1)
    suffix = parts[1] if len(parts) == 2 else ""
    if not suffix:
        return f"https://{domain}/"
    suffix = re.sub(r"_[0-9a-f]{6,32}$", "", suffix)
    suffix = suffix.replace("_", "/").strip("/")
    return f"https://{domain}/{suffix}" if suffix else f"https://{domain}/"


def _is_robots(stem: str, html: str = "") -> bool:
    if "robots" in stem.casefold():
        return True
    head = (html or "").lstrip()[:200].casefold()
    return head.startswith("user-agent:") and "<html" not in head


def _is_restricted(html: str) -> bool:
    if not html:
        return False
    head = html[:262144]
    title_match = _TITLE_RE.search(head)
    if title_match:
        title = re.sub(r"\s+", " ", _TAG_RE.sub(" ", title_match.group(1))).strip()
        if _CHALLENGE_RE.search(title):
            return True
        # A real title with appended challenge markup is a real page.
        return False
    low = head[:50000].casefold()
    if "cf_chl_opt" in low or 'id="challenge-form"' in low or "challenge-error-text" in low:
        return True
    if "<iframe" in low and ("countryblock" in low or "restricted" in low):
        return True
    return False


def _manifest_entry(manifest: Dict[str, Any], filename: str, stem: str) -> Dict[str, Any]:
    entries = manifest.get("captures") if isinstance(manifest.get("captures"), dict) else {}
    for key in (filename, stem):
        value = entries.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _stable_id(*parts: Any) -> str:
    joined = "|".join(str(part or "") for part in parts)
    return "ev_" + hashlib.sha1(joined.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _mime_resource_type(mime: str, resource_type: str = "") -> str:
    if resource_type:
        return resource_type[:40]
    mime = (mime or "").lower()
    if "html" in mime:
        return "document"
    if "javascript" in mime or "ecmascript" in mime:
        return "script"
    if "css" in mime:
        return "stylesheet"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith(("font/", "application/font")):
        return "font"
    if "json" in mime or "xml" in mime or "x-www-form-urlencoded" in mime:
        return "xhr"
    return "other"


def build_normalized_evidence(
    raw_dir: Path,
    *,
    domain: Optional[str] = None,
    generated_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build bounded, redacted normalized evidence records from ``raw_dir``."""
    raw_dir = Path(raw_dir)
    domain = (domain or raw_dir.parent.name or "").strip().lower().rstrip(".")
    generated = generated_at or _now_iso()
    warnings: set = set()
    if not raw_dir.is_dir():
        return {
            "schema": SCHEMA,
            "domain": domain,
            "generated_at": generated,
            "status": "not_collected",
            "reason": "raw_dir_missing",
            "summary": {
                "captures": 0,
                "evidence_records": 0,
                "first_party_hosts": 0,
                "third_party_hosts": 0,
                "scopes": [],
                "restricted_captures": 0,
                "robots_files_ignored": 0,
            },
            "captures": [],
            "records": [],
            "warnings": ["raw_dir_missing"],
        }

    manifest: Dict[str, Any] = {}
    manifest_path = raw_dir / "capture_manifest.json"
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except Exception:  # noqa: BLE001
            warnings.add("manifest_parse_error")

    html_files = {path.stem: path for path in sorted(raw_dir.glob("*.html"))}
    har_files = {path.stem: path for path in sorted(raw_dir.glob("*.har"))}
    stems = sorted(set(html_files) | set(har_files))

    captures: List[Dict[str, Any]] = []
    records: List[Dict[str, Any]] = []
    seen_record_keys: set = set()
    hosts: Counter = Counter()
    scopes: Counter = Counter()

    def add_record(record: Dict[str, Any]) -> None:
        if len(records) >= _MAX_RECORDS:
            warnings.add("evidence_record_budget_reached")
            return
        key = (
            record.get("capture_id"),
            record.get("host"),
            record.get("path"),
            record.get("method"),
            record.get("http_status"),
            record.get("resource_type"),
            record.get("evidence_type"),
        )
        if key in seen_record_keys:
            return
        seen_record_keys.add(key)
        records.append(record)

    for stem in stems:
        html_path = html_files.get(stem)
        har_path = har_files.get(stem)
        html = ""
        try:
            if html_path is not None:
                html = html_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            warnings.add("html_unreadable")
            html = ""

        entries: List[Dict[str, Any]] = []
        if har_path is not None:
            try:
                data = json.loads(har_path.read_text(encoding="utf-8", errors="ignore"))
                entries = _har_entries(data)
            except Exception:  # noqa: BLE001 - never surface raw content
                warnings.add("har_parse_error")
                entries = []

        entry_manifest = _manifest_entry(manifest, har_path.name if har_path else stem, stem)
        robots = _is_robots(stem, html)
        restrictions = assess_har(entries, domain)
        header_signals = restrictions.signals
        if restrictions.excluded:
            entries = [entry for i, entry in enumerate(entries) if i not in restrictions.excluded]
        restricted = (
            bool(entry_manifest.get("restricted"))
            or _is_restricted(html)
            or restrictions.restricted
            or (bool(header_signals) and not html.strip())
        )
        if robots:
            content_status = "auxiliary"
        elif restricted:
            content_status = "restricted"
        elif empty_app_shell(html):
            content_status = "incomplete"
        elif html_path is not None and not html_path.exists():
            content_status = "incomplete"
        elif html_path is None and not entries:
            content_status = "incomplete"
        elif (html_path is None and entries) or restrictions.excluded:
            content_status = "partial"
        else:
            content_status = "complete"

        url = ""
        if isinstance(entry_manifest.get("page_url"), str):
            url = entry_manifest["page_url"]
        if not url:
            url = _first_document_url(entries) or _page_url_from_stem(domain, stem)
        url_parts = normalize_url(url)
        if not url_parts:
            url_parts = {"host": domain, "path": "/", "query_keys": [], "has_query": False, "query_redacted": False}
        url = redact_source_url(url) or f"https://{domain}/"
        scope = (
            _norm_scope_hint(entry_manifest.get("scope"))
            or infer_scope(url, stem, domain)
        )
        market = str(entry_manifest.get("market_scope") or _market_scope(url))[:40]
        try:
            mtime = max(
                [path.stat().st_mtime for path in (html_path, har_path) if path is not None and path.exists()]
                or []
            )
            observed_at = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        except (OSError, ValueError):
            observed_at = generated
        if isinstance(entry_manifest.get("observed_at"), str):
            observed_at = entry_manifest["observed_at"]

        capture_id = stem
        artifact_refs = [path.name for path in (html_path, har_path) if path is not None]
        capture_evidence_id = _stable_id(domain, capture_id, "capture")
        captures.append({
            "capture_id": capture_id,
            "evidence_id": capture_evidence_id,
            "scope": scope,
            "market_scope": market,
            "page_url": url,
            "page_host": url_parts.get("host", ""),
            "page_path": url_parts.get("path", "/"),
            "artifact_refs": artifact_refs,
            "content_status": content_status,
            "restricted": restricted,
            "restriction_signals": header_signals,
            "auxiliary": robots,
            "observed_at": observed_at,
            "html_title": _document_title(html) if html else "",
            "har_entry_count": len(entries),
            "excluded_request_count": len(restrictions.excluded),
            "warnings": restrictions.warnings(),
        })
        if header_signals:
            warnings.update(restrictions.warnings())
        if not robots:
            scopes[scope] += 1

        if html_path is not None and not robots and not restricted:
            doc_record = {
                "evidence_id": _stable_id(domain, capture_id, "document", url_parts.get("host"), url_parts.get("path")),
                "capture_id": capture_id,
                "source_page": url,
                "page_scope": scope,
                "market_scope": market,
                "artifact_ref": html_path.name,
                "host": url_parts.get("host") or domain,
                "path": url_parts.get("path") or "/",
                "query_keys": url_parts.get("query_keys", []),
                "method": "GET",
                "http_status": "captured",
                "resource_type": "document",
                "evidence_type": "document_capture",
                "first_party": _is_first_party(url_parts.get("host") or domain, domain),
                "redacted": bool(url_parts.get("query_redacted")),
                "observed_at": observed_at,
                "collection_status": content_status,
                "source_type": "public_web_capture",
            }
            add_record(doc_record)
            if doc_record["host"]:
                hosts[doc_record["host"]] += 1

        for entry in entries[:_MAX_HAR_ENTRIES_PER_CAPTURE]:
            request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            response = entry.get("response") if isinstance(entry.get("response"), dict) else {}
            content = response.get("content") if isinstance(response.get("content"), dict) else {}
            raw_url = request.get("url")
            parsed = normalize_url(raw_url)
            if not parsed:
                continue
            host = parsed["host"]
            method = str(request.get("method") or "GET").upper()[:12]
            status = response.get("status")
            status_key = str(status) if isinstance(status, (int, str)) else "unknown"
            mime = str(content.get("mimeType") or "").split(";", 1)[0].strip().lower()[:80]
            resource_type = _mime_resource_type(mime, str(entry.get("_resourceType") or "").lower())
            first_party = _is_first_party(host, domain)
            record = {
                "evidence_id": _stable_id(
                    domain, capture_id, "request", host, parsed["path"], method, status_key, resource_type
                ),
                "capture_id": capture_id,
                "source_page": url,
                "page_scope": scope,
                "market_scope": market,
                "artifact_ref": har_path.name if har_path else "",
                "host": host,
                "path": parsed["path"],
                "query_keys": parsed["query_keys"],
                "method": method,
                "http_status": status_key,
                "mime_type": mime,
                "resource_type": resource_type[:40],
                "evidence_type": "network_request",
                "first_party": first_party,
                "redacted": bool(parsed["query_redacted"]),
                "observed_at": observed_at,
                "collection_status": content_status,
                "source_type": "public_web_capture",
            }
            add_record(record)
            hosts[host] += 1

    first_party_hosts = sorted(
        host for host in hosts if _is_first_party(host, domain)
    )
    third_party_hosts = sorted(
        host for host in hosts if not _is_first_party(host, domain)
    )
    restricted_count = sum(1 for cap in captures if cap["restricted"])
    robots_count = sum(1 for cap in captures if cap["auxiliary"])
    status = "completed" if any(not cap["auxiliary"] for cap in captures) else "no_substantive_pages"
    return {
        "schema": SCHEMA,
        "domain": domain,
        "generated_at": generated,
        "status": status,
        "summary": {
            "captures": len(captures),
            "substantive_captures": sum(1 for cap in captures if not cap["auxiliary"] and not cap["restricted"]),
            "evidence_records": len(records),
            "first_party_hosts": len(first_party_hosts),
            "third_party_hosts": len(third_party_hosts),
            "scopes": sorted(scopes),
            "scope_counts": dict(sorted(scopes.items())),
            "restricted_captures": restricted_count,
            "robots_files_ignored": robots_count,
            "hosts_total": len(hosts),
        },
        "captures": captures,
        "records": records,
        "warnings": sorted(warnings),
    }


def _document_title(html: str) -> str:
    match = _TITLE_RE.search(html[:262144])
    if not match:
        return ""
    text = re.sub(r"\s+", " ", _TAG_RE.sub(" ", match.group(1))).strip()
    return text[:200]


def summarize_normalized_evidence(normalized: Any) -> Dict[str, Any]:
    """Small report-safe summary for final reports and AI projection."""
    if not isinstance(normalized, dict):
        return {}
    summary = normalized.get("summary") if isinstance(normalized.get("summary"), dict) else {}
    return {
        "schema": normalized.get("schema", SCHEMA),
        "domain": normalized.get("domain"),
        "generated_at": normalized.get("generated_at"),
        "status": normalized.get("status"),
        "summary": {
            key: summary.get(key)
            for key in (
                "captures",
                "substantive_captures",
                "evidence_records",
                "first_party_hosts",
                "third_party_hosts",
                "scopes",
                "scope_counts",
                "restricted_captures",
                "robots_files_ignored",
                "hosts_total",
            )
            if key in summary
        },
        "warnings": list(normalized.get("warnings") or [])[:20],
    }
