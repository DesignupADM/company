"""Sitemap discovery helpers for scoped public-page collection.

Scrapy captures robots.txt and sitemap XML responses into ``raw/`` using the
same session, proxy and capture extensions as normal pages.  This module reads
those local artifacts (no network I/O), parses URL sets and sitemap indexes,
and returns sanitized exact URLs for scope discovery / Pass B collection.

Only public sitemap URLs are retained.  Sensitive query keys such as tokens,
session IDs, email addresses and visitor identifiers are dropped before any
URL enters derived plans or reports.
"""
from __future__ import annotations

import gzip
import html as html_lib
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

SCHEMA = "sitemap_discovery/1"

_SENSITIVE_QUERY_KEYS = {
    "apikey", "api_key", "key", "token", "access_token", "secret", "password",
    "session", "sessionid", "session_id", "visitorguid", "visitorid",
    "visitor_id", "user_id", "userid", "uid", "uuid", "request_uuid",
    "transactionid", "cntr_transactionid", "email", "gclid", "fbclid",
    "cuid", "cid", "sid", "siteid", "site_id", "visitor_guid",
    "auth", "authorization", "code", "reset_token", "ref_token",
}
_LOC_RE = re.compile(r"<loc[^>]*>\s*(.*?)\s*</loc>", re.I | re.S)
_ROBOTS_SITEMAP_RE = re.compile(r"(?im)^\s*sitemap\s*:\s*(\S+)\s*$")
_MAX_FILE_BYTES = 10 * 1024 * 1024


def sanitize_sitemap_url(raw_url: Any) -> Optional[str]:
    """Return a safe absolute http(s) URL, dropping sensitive query keys."""
    text = str(raw_url or "").strip()
    if not text or len(text) > 4096:
        return None
    try:
        parsed = urlsplit(html_lib.unescape(text))
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or parsed.username or parsed.password:
        return None
    try:
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:
        return None
    safe_pairs = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        clean_key = str(key or "").strip()
        if not clean_key or clean_key.casefold() in _SENSITIVE_QUERY_KEYS:
            continue
        clean_value = str(value or "").strip()
        if len(clean_key) > 80 or len(clean_value) > 160:
            continue
        if "@" in clean_value or "://" in clean_value or any(ch.isspace() for ch in clean_value):
            continue
        safe_pairs.append((clean_key, clean_value))
    path = parsed.path or "/"
    query = urlencode(safe_pairs, doseq=True)
    return urlunsplit((scheme, host + port, path, query, ""))


def _local_tag(tag: Any) -> str:
    return str(tag or "").rsplit("}", 1)[-1].casefold()


def parse_sitemap_bytes(
    payload: Any,
    *,
    max_locations: int = 10000,
) -> Dict[str, Any]:
    """Parse a sitemap URL set or sitemap index XML payload."""
    result: Dict[str, Any] = {
        "kind": "unknown",
        "locations": [],
        "warnings": [],
    }
    if isinstance(payload, str):
        raw = payload.encode("utf-8", errors="replace")
    elif isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
    else:
        result["warnings"].append("invalid_sitemap_payload")
        return result
    if not raw.strip():
        result["warnings"].append("empty_sitemap_payload")
        return result
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:  # noqa: BLE001
            result["warnings"].append("sitemap_gzip_invalid")
            return result
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    stripped = text.lstrip().casefold()
    if "sitemapindex" in stripped[:2048]:
        result["kind"] = "sitemapindex"
    elif "urlset" in stripped[:2048]:
        result["kind"] = "urlset"
    locations: List[str] = []
    seen = set()
    try:
        root = ET.fromstring(text)
        if _local_tag(root.tag) == "sitemapindex":
            result["kind"] = "sitemapindex"
            nodes = [node for node in list(root) if _local_tag(node.tag) == "sitemap"]
        elif _local_tag(root.tag) == "urlset":
            result["kind"] = "urlset"
            nodes = [node for node in list(root) if _local_tag(node.tag) == "url"]
        else:
            nodes = []
            result["warnings"].append("unexpected_sitemap_root")
        for node in nodes:
            loc = ""
            for child in list(node):
                if _local_tag(child.tag) == "loc":
                    loc = " ".join((child.text or "").split())
                    break
            if not loc:
                continue
            cleaned = sanitize_sitemap_url(loc)
            if not cleaned:
                result["warnings"].append("invalid_sitemap_location")
                continue
            if cleaned in seen:
                continue
            seen.add(cleaned)
            locations.append(cleaned)
            if len(locations) >= max_locations:
                result["warnings"].append("sitemap_location_limit_reached")
                break
    except ET.ParseError:
        result["warnings"].append("sitemap_xml_parse_error")
        # Tolerate simple malformed-but-readable captures.
        for match in _LOC_RE.finditer(text):
            cleaned = sanitize_sitemap_url(match.group(1))
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            locations.append(cleaned)
            if len(locations) >= max_locations:
                break
    result["locations"] = locations
    return result


def extract_declared_sitemaps(raw_dir: Path, domain: str) -> Dict[str, Any]:
    """Read Sitemap directives from captured robots.txt artifacts."""
    raw_dir = Path(raw_dir)
    domain = str(domain or "").strip().lower()
    sitemaps: List[str] = []
    seen = set()
    robots_files: List[str] = []
    warnings: List[str] = []
    for path in sorted(raw_dir.iterdir()) if raw_dir.is_dir() else []:
        if not path.is_file():
            continue
        name = path.name.casefold()
        if "robots" not in name or path.suffix.casefold() not in {".html", ".txt"}:
            continue
        try:
            if path.stat().st_size > 1_000_000:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            warnings.append(f"robots_unreadable:{path.name[:120]}")
            continue
        if "<html" in text[:500].casefold():
            continue
        robots_files.append(path.name)
        base = f"https://{domain}/robots.txt" if domain else path.as_uri()
        for match in _ROBOTS_SITEMAP_RE.finditer(text):
            resolved = sanitize_sitemap_url(urljoin(base, match.group(1).strip()))
            if not resolved or resolved in seen:
                continue
            seen.add(resolved)
            sitemaps.append(resolved)
    return {
        "robots_files": sorted(set(robots_files)),
        "sitemaps": sitemaps[:50],
        "warnings": sorted(set(warnings)),
    }


def _looks_like_sitemap_file(path: Path) -> bool:
    name = path.name.casefold()
    if path.suffix.casefold() not in {".html", ".xml", ".txt"}:
        return False
    if "robots" in name:
        return False
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return False
        head = path.read_bytes()[:4096].decode("utf-8", errors="ignore").casefold()
    except OSError:
        return False
    return (
        "sitemap" in name
        or "urlset" in head
        or "sitemapindex" in head
    )


def discover_sitemap_urls(
    raw_dir: Path,
    domain: str,
    *,
    max_urls: int = 12000,
) -> Dict[str, Any]:
    """Read captured sitemap artifacts and return sanitized exact URLs."""
    raw_dir = Path(raw_dir)
    robots = extract_declared_sitemaps(raw_dir, domain)
    urls: List[str] = []
    seen = set()
    index_children: List[str] = []
    index_seen = set()
    sitemap_files: List[Dict[str, Any]] = []
    warnings = list(robots.get("warnings") or [])
    if raw_dir.is_dir():
        for path in sorted(raw_dir.iterdir()):
            if not path.is_file() or not _looks_like_sitemap_file(path):
                continue
            try:
                payload = path.read_bytes()
            except OSError:
                warnings.append(f"sitemap_unreadable:{path.name[:120]}")
                continue
            parsed = parse_sitemap_bytes(payload, max_locations=max_urls)
            kind = parsed.get("kind") or "unknown"
            locations = list(parsed.get("locations") or [])
            sitemap_files.append({
                "file": path.name,
                "kind": kind,
                "location_count": len(locations),
            })
            warnings.extend(parsed.get("warnings") or [])
            if kind == "sitemapindex":
                for loc in locations:
                    if loc in index_seen:
                        continue
                    index_seen.add(loc)
                    index_children.append(loc)
            elif kind == "urlset":
                for loc in locations:
                    if loc in seen:
                        continue
                    seen.add(loc)
                    urls.append(loc)
                    if len(urls) >= max_urls:
                        warnings.append("sitemap_url_limit_reached")
                        break
            if len(urls) >= max_urls:
                break
    return {
        "schema": SCHEMA,
        "domain": str(domain or "").strip().lower(),
        "declared_sitemaps": list(robots.get("sitemaps") or []),
        "robots_files": list(robots.get("robots_files") or []),
        "sitemap_files": sitemap_files,
        "sitemap_index_children": index_children,
        "urls": urls,
        "warnings": sorted(set(warnings)),
    }
