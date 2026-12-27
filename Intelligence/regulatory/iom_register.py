"""Isle of Man Gambling Supervision Commission (GSC / IOM) register flow.

Follows ``igaming-licence-sources.md`` for the Isle of Man direction:

* Read the current Online Gambling Licensee Register page and every individual
  company profile (company name, licence status, valid-from/to dates, OGRA
  licence type and the official website domains published in the profile).
* Read the downloadable current register workbook and compare every row with
  the profile page.
* Read the Former Online Gambling Licence Holders page and downloadable former
  holders workbook, compare them with each other, and compare former holders
  with the current register.
* Preserve all four source views separately and emit explicit, reviewable
  disagreement records instead of silently overwriting one source with another.
* Stage and validate every run before publishing; keep run ID, original URLs,
  UTC retrieval time, content hashes, parser version and snapshot reference in
  a manifest. Repeated identical canonical reads update the observation time
  without creating duplicate snapshots.

Outputs under ``data/regulatory/iom/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/iom_register.json``
    Full joined current/former register index and disagreement ledger.
``snapshots/<snapshot_id>/iom_register.txt``
    Human-readable full listing.
``snapshots/<snapshot_id>/manifest.json``
    Per-snapshot manifest copy.
``failed/<run_id>.json``
    Validation/parse/fetch failures (previous snapshot stays published).
``runs.jsonl``
    Append-only run log.

The scraper uses only the Python standard library, including a small XLSX
reader and an HTML DOM helper; no pandas/openpyxl dependency is required.
"""
from __future__ import annotations

from Intelligence.bunny_storage import PROJECT_ROOT, upload_paths

import argparse
import base64
import copy
import hashlib
import html as html_lib
import io
import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urljoin, urlsplit

INDEX_SCHEMA = "iom_register/1"
MANIFEST_SCHEMA = "iom_refresh_manifest/1"
PARSER_VERSION = "iom_register_parser/1"
SOURCE_ID = "iom"
SOURCE_CODE = "IOM"
SOURCE_NAME = "Isle of Man Gambling Supervision Commission (GSC)"
JURISDICTION = "Isle of Man"

CURRENT_PROFILES_URL = (
    "https://www.isleofmangsc.com/gambling/supervision/"
    "online-gambling-licensee-register/"
)
FORMER_HOLDERS_URL = (
    "https://www.isleofmangsc.com/gambling/supervision/"
    "former-online-gambling-licence-holders/"
)
# Convenience aliases used by the source inventory naming scheme.
IOM_REGISTER_URL = CURRENT_PROFILES_URL
IOM_CURRENT_PROFILES_URL = CURRENT_PROFILES_URL
IOM_LICENSEE_REGISTER_URL = CURRENT_PROFILES_URL
IOM_FORMER_HOLDERS_URL = FORMER_HOLDERS_URL

SOURCE_KINDS = (
    "current_download",
    "current_profiles",
    "former_page",
    "former_download",
)
REQUIRED_SOURCE_KINDS = SOURCE_KINDS
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/iom")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
_DROP_CHECK_KEYS = (
    "download_licences",
    "profile_licences",
    "former_page_holders",
    "former_download_holders",
    "licensees",
    "former_holders",
)
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_IGNORED_LINK_HOSTS = {
    "www.isleofmangsc.com",
    "isleofmangsc.com",
    "www.gov.im",
    "gov.im",
    "motiv8.im",
    "www.gambleaware.org",
    "gambleaware.org",
    "www.gamstop.co.uk",
    "gamstop.co.uk",
}

XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
XLSX_REL_NS = (
    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
)
XLSX_PKG_REL_NS = (
    "{http://schemas.openxmlformats.org/package/2006/relationships}"
)


class SourceUnavailable(RuntimeError):
    """Raised when IOM source pages or downloads cannot be fetched."""


class ValidationError(RuntimeError):
    """Raised when a staged snapshot fails parsing or validation."""


class _RateLimited(Exception):
    def __init__(self, retry_after: Optional[float] = None):
        super().__init__("rate_limited")
        self.retry_after = retry_after


class _FetchFailed(Exception):
    pass


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def _now_utc(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()


def _decode_bytes(payload: Any) -> str:
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload).decode("utf-8", errors="replace")
    if payload is None:
        return ""
    return str(payload)


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _sha256_json(payload: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _stable_id(prefix: str, value: str) -> str:
    return f"{prefix}-{hashlib.sha256(value.encode('utf-8')).hexdigest()[:12]}"


def _normalize_party_name(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold()
    text = re.sub(r"&", " and ", text)
    text = re.sub(r"[^0-9a-z]+", " ", text)
    return _clean_text(text)


def _compact_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _normalize_party_name(value))


def _normalize_field_text(value: Any) -> str:
    return _clean_text(value).casefold()


def _is_iso_date(value: Any) -> bool:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _excel_serial_to_date(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not re.fullmatch(r"\d{5}(?:\.\d+)?", text):
        return None
    try:
        serial = float(text)
    except ValueError:
        return None
    try:
        return (date(1899, 12, 30) + timedelta(days=int(serial))).isoformat()
    except Exception:  # noqa: BLE001
        return None


def _parse_iom_date(
    value: Any,
    *,
    context: str,
    excel_serial: bool = False,
) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, (int, float)):
        text = _clean_text(value)
        if not text:
            return None
    else:
        text = str(value)
    if excel_serial:
        serial_date = _excel_serial_to_date(text)
        if serial_date:
            return serial_date
    if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}(?:[T\s].*)?", text):
        match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", text)
        assert match is not None
        year, month, day = map(int, match.groups())
    elif re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", text):
        day_text, month_text, year_text = text.split("/")
        day, month, year = int(day_text), int(month_text), int(year_text)
    else:
        month_names = (
            r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
            r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
            r"nov(?:ember)?|dec(?:ember)?"
        )
        match = re.fullmatch(
            rf"(\d{{1,2}})(?:st|nd|rd|th)?\s+({month_names})\.?\s*(\d{{2,4}})",
            text,
            re.I,
        )
        if not match:
            match = re.fullmatch(
                rf"({month_names})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})",
                text,
                re.I,
            )
            if not match:
                raise ValidationError(f"invalid_date:{context}:{text[:60]}")
            month = _MONTHS.get(match.group(1)[:3].casefold())
            day = int(match.group(2))
            year = int(match.group(3))
        else:
            day = int(match.group(1))
            month = _MONTHS.get(match.group(2)[:3].casefold())
            year_text = match.group(3)
            year = int(year_text)
            if len(year_text) == 2:
                year = 2000 + year
    if not month:
        raise ValidationError(f"invalid_date:{context}:{text[:60]}")
    try:
        return date(year, month, day).isoformat()
    except ValueError as exc:
        raise ValidationError(f"invalid_date:{context}:{text[:60]}") from exc


def _normalize_iom_status(value: Any) -> Dict[str, Any]:
    raw_text = _clean_text(value)
    if not raw_text:
        return {
            "status_text": "",
            "status": "unknown",
            "status_effective_date": None,
        }
    lowered = raw_text.casefold()
    effective_date = None
    paren_match = re.search(r"\(([^)]+)\)", raw_text)
    if paren_match:
        try:
            effective_date = _parse_iom_date(
                paren_match.group(1),
                context="status_effective_date",
            )
        except ValidationError:
            effective_date = None
    base = _clean_text(re.sub(r"\([^)]*\)", "", raw_text)).casefold()
    if "suspend" in base:
        status = "suspended"
    elif "surrend" in base:
        status = "surrendered"
    elif "cancel" in base:
        status = "cancelled"
    elif "revok" in base:
        status = "revoked"
    elif "lapse" in base:
        status = "lapsed"
    elif "ceased" in base:
        status = "ceased"
    elif "licenc" in base or "licens" in base or "active" in base:
        status = "active"
    elif "inactive" in base:
        status = "inactive"
    else:
        status = _normalize_party_name(base) or "unknown"
    return {
        "status_text": raw_text,
        "status": status,
        "status_effective_date": effective_date,
    }


def _normalize_host_fields(raw: Any) -> Optional[Dict[str, str]]:
    raw_text = _clean_text(raw)
    if not raw_text:
        return None
    candidate = raw_text
    if "://" not in candidate:
        candidate = "http://" + candidate
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname or ""
        path = parsed.path or ""
        scheme = parsed.scheme or ""
    except ValueError:
        return None
    host = hostname.lower().rstrip(".")
    if host and any(ord(ch) > 127 for ch in host):
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    if not host or any(ch.isspace() for ch in host) or "." not in host:
        return None
    match_domain = host[4:] if host.startswith("www.") else host
    if not match_domain:
        return None
    return {
        "raw": raw_text,
        "host": host,
        "domain": match_domain,
        "path": path.rstrip("/") or "",
        "scheme": scheme,
    }


def _parse_domain_text(value: Any) -> List[Dict[str, str]]:
    results: List[Dict[str, str]] = []
    seen: set = set()
    text = _decode_bytes(value)
    for match in re.finditer(
        r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/[^\s,;|<>]*)?",
        text,
        re.I,
    ):
        normalized = _normalize_host_fields(html_lib.unescape(match.group(0)))
        if normalized is None:
            continue
        key = (normalized["host"], normalized["path"])
        if key in seen:
            continue
        seen.add(key)
        results.append(normalized)
    return results


# ---------------------------------------------------------------------------
# Lightweight HTML DOM parser
# ---------------------------------------------------------------------------

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
    "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
    "pre", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
    "ul",
}


class _HtmlNode:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag: str, attrs: Optional[Dict[str, str]] = None) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: List[Any] = []

    def classes(self) -> List[str]:
        return str(self.attrs.get("class") or "").split()

    def get(self, name: str, default: str = "") -> str:
        value = self.attrs.get(name)
        return str(value) if value is not None else default


class _HtmlTreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode("document")
        self.stack: List[_HtmlNode] = [self.root]

    def handle_starttag(
        self, tag: str, attrs: Sequence[Tuple[str, Optional[str]]]
    ) -> None:
        node = _HtmlNode(
            tag.lower(),
            {
                str(key).lower(): (str(value) if value is not None else "")
                for key, value in attrs
            },
        )
        self.stack[-1].children.append(node)
        if node.tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: Sequence[Tuple[str, Optional[str]]]
    ) -> None:
        node = _HtmlNode(
            tag.lower(),
            {
                str(key).lower(): (str(value) if value is not None else "")
                for key, value in attrs
            },
        )
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)


def _parse_html(payload: Any) -> _HtmlNode:
    builder = _HtmlTreeBuilder()
    builder.feed(_decode_bytes(payload))
    builder.close()
    return builder.root


def _iter_nodes(node: _HtmlNode) -> Iterable[_HtmlNode]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        for child in reversed(current.children):
            if isinstance(child, _HtmlNode):
                stack.append(child)


def _find_all(
    node: _HtmlNode,
    tag: Optional[str] = None,
    *,
    class_name: Optional[str] = None,
) -> List[_HtmlNode]:
    result: List[_HtmlNode] = []
    for candidate in _iter_nodes(node):
        if candidate is node:
            continue
        if tag is not None and candidate.tag != tag:
            continue
        if class_name is not None and class_name not in candidate.classes():
            continue
        result.append(candidate)
    return result


def _find_first(
    node: _HtmlNode,
    tag: Optional[str] = None,
    *,
    class_name: Optional[str] = None,
) -> Optional[_HtmlNode]:
    for candidate in _iter_nodes(node):
        if candidate is node:
            continue
        if tag is not None and candidate.tag != tag:
            continue
        if class_name is not None and class_name not in candidate.classes():
            continue
        return candidate
    return None


def _node_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    if not isinstance(node, _HtmlNode):
        return ""
    parts: List[str] = []

    def walk(current: _HtmlNode) -> None:
        for child in current.children:
            if isinstance(child, str):
                parts.append(child)
            elif isinstance(child, _HtmlNode):
                if child.tag in {"script", "style", "noscript"}:
                    continue
                if child.tag in _BLOCK_TAGS:
                    parts.append(" ")
                walk(child)
                if child.tag in _BLOCK_TAGS:
                    parts.append(" ")

    walk(node)
    return _clean_text("".join(parts))


def _node_lines(node: Any) -> List[str]:
    text = _node_text(node).replace("|", "\n")
    return [line for line in (_clean_text(item) for item in text.splitlines()) if line]


# ---------------------------------------------------------------------------
# Download link discovery
# ---------------------------------------------------------------------------

def discover_iom_download_link(
    html: Any,
    kind: str,
    *,
    page_url: str,
) -> Optional[Dict[str, str]]:
    """Find the newest dated register .xlsx link on an IOM page."""
    if kind == "current":
        fragments = ("current-ogra-licence-holders", "current-ogra-license-holders")
    elif kind == "former":
        fragments = ("former-ogra-licence-holders", "former-ogra-license-holders")
    else:
        raise ValidationError(f"unsupported_download_kind:{kind}")
    root = _parse_html(html)
    candidates: List[Dict[str, str]] = []
    for anchor in _find_all(root, "a"):
        href = html_lib.unescape(anchor.get("href").strip())
        if not href:
            continue
        lowered = href.casefold()
        if not any(fragment in lowered for fragment in fragments):
            continue
        if not lowered.split("?", 1)[0].endswith(".xlsx"):
            continue
        absolute = urljoin(page_url, href)
        filename = unquote(urlsplit(absolute).path.rsplit("/", 1)[-1])
        date_match = re.search(r"(\d{2,4})[-_](\d{2})[-_](\d{2})", filename)
        version = ()
        if date_match:
            year_text = date_match.group(1)
            year = int(year_text) if len(year_text) == 4 else 2000 + int(year_text)
            version = (year, int(date_match.group(2)), int(date_match.group(3)))
        candidates.append({
            "url": absolute,
            "filename": filename,
            "version": version,  # type: ignore[dict-item]
            "text": _node_text(anchor),
        })
    if not candidates:
        return None

    def sort_key(item: Dict[str, str]) -> Tuple[int, Any]:
        version = item.get("version") or ()
        return (1 if version else 0, version)

    candidates.sort(key=sort_key, reverse=True)
    best = candidates[0]
    return {
        "url": best["url"],
        "filename": best["filename"],
        "text": best["text"],
    }


# ---------------------------------------------------------------------------
# Page parsing: current profiles and former holders
# ---------------------------------------------------------------------------

def _extract_last_updated(text: str) -> Tuple[Optional[str], Optional[str]]:
    match = re.search(
        r"last\s+updated(?:\s+on)?\s*[:\-]?\s*([^.\n]+)",
        text,
        re.I,
    )
    if not match:
        return None, None
    raw_text = _clean_text(match.group(1))
    raw_text = re.sub(r"^the\s+", "", raw_text, flags=re.I)
    try:
        parsed = _parse_iom_date(raw_text, context="last_updated")
    except ValidationError:
        parsed = None
    return raw_text or None, parsed


def _profile_field(label_text: Any) -> Optional[str]:
    label = _normalize_party_name(label_text)
    if not label:
        return None
    if label == "company name":
        return "company_name"
    if label in {"licence status", "license status"}:
        return "status_text"
    if label in {"licence valid from", "license valid from", "licence valid from date"}:
        return "valid_from_text"
    if label in {"licence valid to", "license valid to", "licence valid to date"}:
        return "valid_to_text"
    if label in {"ogra licence type", "ogra license type", "licence type", "license type"}:
        return "ogra_licence_type"
    if label in {"website domain", "website domains", "website domain s"}:
        return "website_domains"
    return None


def _extract_profile_domains(
    content_node: _HtmlNode,
    *,
    source_url: str,
    table_domain_cells: Sequence[_HtmlNode],
    warnings: List[str],
) -> List[Dict[str, str]]:
    candidates: List[str] = []
    for cell in table_domain_cells:
        candidates.append(_node_text(cell))
        for anchor in _find_all(cell, "a"):
            href = html_lib.unescape(anchor.get("href").strip())
            if href:
                candidates.append(urljoin(source_url, href))
    for anchor in _find_all(content_node, "a"):
        href_raw = html_lib.unescape(anchor.get("href").strip())
        if not href_raw or href_raw.startswith("#"):
            continue
        lowered = href_raw.casefold()
        if lowered.startswith(("javascript:", "mailto:", "tel:")):
            continue
        anchor_text = _node_text(anchor)
        if re.fullmatch(
            r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/\S*)?",
            href_raw,
            re.I,
        ):
            absolute = href_raw if "://" in href_raw else "http://" + href_raw
        else:
            absolute = urljoin(source_url, href_raw)
        parsed = urlsplit(absolute)
        host = (parsed.hostname or "").lower().rstrip(".")
        if host == "protect.checkpoint.com":
            target = None
            for text_value in (href_raw, absolute, anchor_text):
                match = re.search(
                    r"___https?:/?/?([^_]+?)___", text_value, re.I
                )
                if match:
                    target = match.group(1)
                    break
            if target is None:
                text_match = re.search(
                    r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}",
                    anchor_text,
                    re.I,
                )
                if text_match:
                    target = text_match.group(0)
            if target:
                target_domain = _normalize_host_fields(target)
                if target_domain:
                    target_domain["href"] = absolute
                    candidates.append(target_domain["raw"])
                    continue
        path = parsed.path.casefold()
        if host in _IGNORED_LINK_HOSTS:
            if anchor_text and re.search(r"\.[a-z]{2,}", anchor_text, re.I):
                candidates.append(anchor_text)
            continue
        if path.endswith((".xlsx", ".xls", ".pdf", ".doc", ".docx")):
            continue
        if host and ("." in host):
            candidates.append(absolute)
        # Preserve a domain shown as text even if the href differs.
        if anchor_text and re.search(r"\.[a-z]{2,}", anchor_text, re.I):
            candidates.append(anchor_text)
    domains: List[Dict[str, str]] = []
    seen: set = set()
    for candidate in candidates:
        if not _clean_text(candidate):
            continue
        for normalized in _parse_domain_text(candidate):
            if normalized["host"] in _IGNORED_LINK_HOSTS:
                continue
            key = (normalized["host"], normalized["path"])
            if key in seen:
                continue
            seen.add(key)
            domains.append({
                "raw": normalized["raw"],
                "host": normalized["host"],
                "domain": normalized["domain"],
                "path": normalized["path"],
            })
    return domains


def parse_iom_profiles_html(
    html: Any,
    *,
    source_url: str = CURRENT_PROFILES_URL,
) -> Dict[str, Any]:
    """Parse the current Online Gambling Licensee Register profiles."""
    html_text = _decode_bytes(html)
    if not html_text.strip():
        raise ValidationError("empty_page:current_profiles")
    lowered = html_text.casefold()
    if "just a moment..." in lowered or "enable javascript and cookies" in lowered:
        raise ValidationError("challenge_detected:current_profiles")
    root = _parse_html(html_text)
    title_node = _find_first(root, "title")
    title = _node_text(title_node) or None
    body_text = _node_text(root)
    last_updated_text, last_updated_date = _extract_last_updated(body_text)
    download_links: List[Dict[str, str]] = []
    for anchor in _find_all(root, "a"):
        href = html_lib.unescape(anchor.get("href").strip())
        if ".xlsx" not in href.casefold():
            continue
        absolute = urljoin(source_url, href)
        download_links.append({
            "url": absolute,
            "filename": unquote(urlsplit(absolute).path.rsplit("/", 1)[-1]),
            "text": _node_text(anchor),
        })
    main_download = discover_iom_download_link(
        html_text, "current", page_url=source_url
    )
    warnings: List[str] = []
    rows: List[Dict[str, Any]] = []
    for li in _find_all(root, "li"):
        title_node = _find_first(li, "a", class_name="faq_title")
        if title_node is None:
            continue
        content_node = _find_first(li, "div", class_name="faq_text")
        if content_node is None:
            continue
        accordion_title = _node_text(title_node)
        fields: Dict[str, str] = {}
        website_cells: List[_HtmlNode] = []
        for table in _find_all(content_node, "table"):
            for tr in _find_all(table, "tr"):
                cells = [
                    child for child in tr.children
                    if isinstance(child, _HtmlNode) and child.tag in {"td", "th"}
                ]
                if len(cells) < 2:
                    continue
                key = _profile_field(_node_text(cells[0]))
                if not key:
                    continue
                value_text = _node_text(cells[1])
                # Include text from all value cells in case of odd layouts.
                if len(cells) > 2:
                    value_text = _clean_text(
                        " ".join(_node_text(cell) for cell in cells[1:])
                    )
                if key == "website_domains":
                    website_cells.extend(cells[1:])
                elif value_text and key not in fields:
                    fields[key] = value_text
        company_name = _clean_text(fields.get("company_name")) or accordion_title
        if not company_name:
            raise ValidationError(
                f"empty_identifier:current_profiles:company_name:{len(rows) + 1}"
            )
        status_info = _normalize_iom_status(fields.get("status_text"))
        valid_from_raw = _clean_text(fields.get("valid_from_text")) or None
        valid_to_raw = _clean_text(fields.get("valid_to_text")) or None
        valid_from = None
        if valid_from_raw:
            try:
                valid_from = _parse_iom_date(
                    valid_from_raw, context=f"current_profiles:{company_name}:valid_from"
                )
            except ValidationError:
                warnings.append(f"invalid_valid_from:{company_name}")
        if not valid_from_raw:
            warnings.append(f"missing_valid_from:{company_name}")
        valid_to = None
        is_current = False
        if valid_to_raw:
            if valid_to_raw.casefold() in {"current", "present", "ongoing"}:
                is_current = True
            else:
                try:
                    valid_to = _parse_iom_date(
                        valid_to_raw, context=f"current_profiles:{company_name}:valid_to"
                    )
                except ValidationError:
                    warnings.append(f"invalid_valid_to:{company_name}")
        if not valid_to_raw:
            warnings.append(f"missing_valid_to:{company_name}")
        domains = _extract_profile_domains(
            content_node,
            source_url=source_url,
            table_domain_cells=website_cells,
            warnings=warnings,
        )
        rows.append({
            "row_index": len(rows) + 1,
            "company_name": company_name,
            "company_name_normalized": _normalize_party_name(company_name),
            "accordion_title": accordion_title,
            "status_text": status_info["status_text"],
            "status": status_info["status"],
            "status_effective_date": status_info["status_effective_date"],
            "valid_from_text": valid_from_raw,
            "valid_from": valid_from,
            "valid_to_text": valid_to_raw,
            "valid_to": valid_to,
            "is_current": is_current,
            "ogra_licence_type": _clean_text(fields.get("ogra_licence_type")),
            "domains": domains,
            "domain_names": sorted({
                item["domain"] for item in domains if item.get("domain")
            }),
            "source_url": source_url,
        })
    if not rows:
        raise ValidationError("empty_table:current_profiles")
    seen: set = set()
    for row in rows:
        key = row["company_name_normalized"]
        if key in seen:
            raise ValidationError(
                f"duplicate_identifier:current_profiles:{key}"
            )
        seen.add(key)
    return {
        "kind": "current_profiles",
        "url": source_url,
        "rows": rows,
        "title": title,
        "last_updated_text": last_updated_text,
        "last_updated_date": last_updated_date,
        "download_links": download_links,
        "download_url": (main_download or {}).get("url"),
        "download_filename": (main_download or {}).get("filename"),
        "data_sha256": _sha256_json(rows),
        "warnings": sorted(set(warnings)),
    }


def _former_header_map(labels: Sequence[str]) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    for index, raw in enumerate(labels):
        label = _normalize_party_name(raw)
        if not label:
            continue
        if "operator" in label or "name" in label:
            mapping.setdefault("company_name", index)
        elif "valid from" in label or label in {"from", "start"}:
            mapping.setdefault("valid_from", index)
        elif "valid to" in label or label in {"to", "end"}:
            mapping.setdefault("valid_to", index)
        elif "status" in label:
            mapping.setdefault("status_text", index)
    return mapping


def parse_iom_former_html(
    html: Any,
    *,
    source_url: str = FORMER_HOLDERS_URL,
) -> Dict[str, Any]:
    """Parse the Former Online Gambling Licence Holders page table."""
    html_text = _decode_bytes(html)
    if not html_text.strip():
        raise ValidationError("empty_page:former_page")
    lowered = html_text.casefold()
    if "just a moment..." in lowered or "enable javascript and cookies" in lowered:
        raise ValidationError("challenge_detected:former_page")
    root = _parse_html(html_text)
    title_node = _find_first(root, "title")
    title = _node_text(title_node) or None
    body_text = _node_text(root)
    last_updated_text, last_updated_date = _extract_last_updated(body_text)
    main_download = discover_iom_download_link(
        html_text, "former", page_url=source_url
    )
    warnings: List[str] = []
    chosen_table: Optional[_HtmlNode] = None
    header_index = 0
    header_map: Dict[str, int] = {}
    for table in _find_all(root, "table"):
        tr_nodes = _find_all(table, "tr")
        for index, tr in enumerate(tr_nodes[:5]):
            cells = [
                child for child in tr.children
                if isinstance(child, _HtmlNode) and child.tag in {"th", "td"}
            ]
            labels = [_node_text(cell) for cell in cells]
            mapping = _former_header_map(labels)
            if {"company_name", "valid_from", "valid_to", "status_text"} <= set(mapping):
                chosen_table = table
                header_index = index
                header_map = mapping
                break
        if chosen_table is not None:
            break
    if chosen_table is None:
        raise ValidationError(
            "missing_headers:former_page:Operator Name|Licence Valid From|"
            "Licence Valid To|Licence Status"
        )
    rows: List[Dict[str, Any]] = []
    for tr in _find_all(chosen_table, "tr")[header_index + 1:]:
        cells = [
            child for child in tr.children
            if isinstance(child, _HtmlNode) and child.tag in {"td", "th"}
        ]
        if not cells:
            continue
        values = {
            index: _node_text(cell) for index, cell in enumerate(cells)
        }
        if not any(values.values()):
            continue
        company_name = _clean_text(
            values.get(header_map["company_name"], "")
        )
        if not company_name:
            warnings.append(
                f"empty_identifier:former_page:company_name:{len(rows) + 1}"
            )
            continue
        valid_from_text = _clean_text(values.get(header_map["valid_from"], "")) or None
        valid_to_text = _clean_text(values.get(header_map["valid_to"], "")) or None
        status_text = _clean_text(values.get(header_map["status_text"], ""))
        valid_from = None
        valid_to = None
        if valid_from_text:
            try:
                valid_from = _parse_iom_date(
                    valid_from_text,
                    context=f"former_page:{company_name}:valid_from",
                )
            except ValidationError:
                warnings.append(f"invalid_valid_from:former_page:{company_name}")
        if valid_to_text:
            try:
                valid_to = _parse_iom_date(
                    valid_to_text,
                    context=f"former_page:{company_name}:valid_to",
                )
            except ValidationError:
                warnings.append(f"invalid_valid_to:former_page:{company_name}")
        status_info = _normalize_iom_status(status_text)
        rows.append({
            "row_index": len(rows) + 1,
            "company_name": company_name,
            "company_name_normalized": _normalize_party_name(company_name),
            "valid_from_text": valid_from_text,
            "valid_from": valid_from,
            "valid_to_text": valid_to_text,
            "valid_to": valid_to,
            "status_text": status_info["status_text"],
            "status": status_info["status"],
            "status_effective_date": status_info["status_effective_date"],
            "source_url": source_url,
        })
    if not rows:
        raise ValidationError("empty_table:former_page")
    return {
        "kind": "former_page",
        "url": source_url,
        "rows": rows,
        "title": title,
        "last_updated_text": last_updated_text,
        "last_updated_date": last_updated_date,
        "download_url": (main_download or {}).get("url"),
        "download_filename": (main_download or {}).get("filename"),
        "data_sha256": _sha256_json(rows),
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# XLSX reader and register workbook parsing
# ---------------------------------------------------------------------------

def _column_index(cell_ref: str) -> int:
    letters = re.match(r"[A-Z]+", cell_ref.upper())
    if not letters:
        return 0
    value = 0
    for char in letters.group(0):
        value = value * 26 + (ord(char) - ord("A") + 1)
    return value - 1


def _read_xlsx_visible_sheet(payload: bytes) -> Dict[str, Any]:
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise ValidationError("empty_xlsx_payload")
    try:
        archive = zipfile.ZipFile(io.BytesIO(bytes(payload)))
    except Exception as exc:  # noqa: BLE001
        raise ValidationError("invalid_xlsx_payload") from exc
    with archive:
        names = set(archive.namelist())
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in names:
            shared_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in shared_root.findall(XLSX_NS + "si"):
                shared_strings.append(
                    "".join(t.text or "" for t in item.iter(XLSX_NS + "t"))
                )
        sheet_name = "Sheet1"
        sheet_path = "xl/worksheets/sheet1.xml"
        if "xl/workbook.xml" in names:
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            rels: Dict[str, str] = {}
            rels_path = "xl/_rels/workbook.xml.rels"
            if rels_path in names:
                rels_root = ET.fromstring(archive.read(rels_path))
                for rel in rels_root.findall(XLSX_PKG_REL_NS + "Relationship"):
                    rel_id = rel.get("Id")
                    target = rel.get("Target")
                    if rel_id and target:
                        normalized_target = target.lstrip("/")
                        if not normalized_target.startswith("xl/"):
                            normalized_target = "xl/" + normalized_target
                        rels[rel_id] = normalized_target
            sheets = workbook.find(XLSX_NS + "sheets")
            candidates = []
            if sheets is not None:
                for sheet in sheets.findall(XLSX_NS + "sheet"):
                    name = sheet.get("name") or "Sheet"
                    state = (sheet.get("state") or "visible").casefold()
                    rel_id = sheet.get(XLSX_REL_NS + "id")
                    path = rels.get(rel_id or "", "")
                    if path and path in names:
                        candidates.append((state, name, path))
            visible = next(
                (item for item in candidates if item[0] != "hidden" and item[0] != "veryhidden"),
                None,
            )
            if visible is not None:
                _, sheet_name, sheet_path = visible
            elif candidates:
                _, sheet_name, sheet_path = candidates[0]
        if sheet_path not in names:
            worksheet_candidates = sorted(
                name for name in names
                if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
            )
            if not worksheet_candidates:
                raise ValidationError("xlsx_worksheet_missing")
            sheet_path = worksheet_candidates[0]
        worksheet = ET.fromstring(archive.read(sheet_path))
        rows: List[Dict[str, str]] = []
        for row_node in worksheet.iter(XLSX_NS + "row"):
            values: Dict[int, str] = {}
            for cell in row_node.findall(XLSX_NS + "c"):
                ref = cell.get("r") or ""
                col_index = _column_index(ref)
                cell_type = cell.get("t")
                value_node = cell.find(XLSX_NS + "v")
                inline = cell.find(XLSX_NS + "is")
                if cell_type == "s" and value_node is not None and value_node.text is not None:
                    try:
                        value: Any = shared_strings[int(value_node.text)]
                    except (ValueError, IndexError):
                        value = ""
                elif cell_type == "inlineStr" and inline is not None:
                    value = "".join(t.text or "" for t in inline.iter(XLSX_NS + "t"))
                elif value_node is not None and value_node.text is not None:
                    value = value_node.text
                else:
                    value = ""
                values[col_index] = _clean_text(value)
            if not any(values.values()):
                continue
            width = max(values) + 1 if values else 0
            rows.append({
                index: values.get(index, "")
                for index in range(width)
            })
    if not rows:
        raise ValidationError("empty_table:xlsx")
    return {
        "sheet_name": sheet_name,
        "sheet_path": sheet_path,
        "rows": rows,
    }


def _header_index(
    labels: Sequence[str],
    aliases: Dict[str, Tuple[str, ...]],
) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    for index, raw in enumerate(labels):
        normalized = _normalize_party_name(raw)
        if not normalized:
            continue
        for key, words in aliases.items():
            if any(normalized == _normalize_party_name(word) for word in words):
                mapping.setdefault(key, index)
    return mapping


def parse_iom_current_download_xlsx(
    payload: bytes,
    *,
    source_url: str = "",
    warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Parse the current register workbook (Name/Firm Status/Initial Date/Type)."""
    warnings_list = warnings if warnings is not None else []
    workbook = _read_xlsx_visible_sheet(payload)
    rows = workbook["rows"]
    header_row = rows[0]
    labels = [header_row.get(i, "") for i in range(max(header_row) + 1)]
    mapping = _header_index(labels, {
        "company_name": ("name", "operator name", "company name"),
        "status_text": ("firm status", "licence status", "license status", "status"),
        "valid_from": ("initial licence date", "licence valid from", "valid from"),
        "ogra_licence_type": ("licence type", "license type", "ogra licence type"),
    })
    required = {"company_name", "status_text", "valid_from", "ogra_licence_type"}
    if not required <= set(mapping):
        missing = sorted(required - set(mapping))
        raise ValidationError(
            "missing_headers:current_download:" + ",".join(missing)
        )
    normalized_rows: List[Dict[str, Any]] = []
    for values in rows[1:]:
        company_name = _clean_text(
            values.get(mapping["company_name"], "")
        )
        if not company_name:
            if any(_clean_text(value) for value in values.values()):
                raise ValidationError(
                    f"empty_identifier:current_download:company_name:{len(normalized_rows) + 1}"
                )
            continue
        status_text = _clean_text(values.get(mapping["status_text"], ""))
        status_info = _normalize_iom_status(status_text)
        valid_from_raw = _clean_text(values.get(mapping["valid_from"], "")) or None
        valid_from = None
        if valid_from_raw:
            try:
                valid_from = _parse_iom_date(
                    valid_from_raw,
                    context=f"current_download:{company_name}:valid_from",
                    excel_serial=True,
                )
            except ValidationError:
                warnings_list.append(f"invalid_valid_from:current_download:{company_name}")
        if not valid_from_raw:
            warnings_list.append(f"missing_valid_from:current_download:{company_name}")
        normalized_rows.append({
            "row_index": len(normalized_rows) + 1,
            "company_name": company_name,
            "company_name_normalized": _normalize_party_name(company_name),
            "status_text": status_info["status_text"],
            "status": status_info["status"],
            "status_effective_date": status_info["status_effective_date"],
            "valid_from_text": valid_from_raw,
            "valid_from": valid_from,
            "ogra_licence_type": _clean_text(
                values.get(mapping["ogra_licence_type"], "")
            ),
            "source_url": source_url,
        })
    if not normalized_rows:
        raise ValidationError("empty_table:current_download")
    seen: set = set()
    for row in normalized_rows:
        key = row["company_name_normalized"]
        if key in seen:
            raise ValidationError(
                f"duplicate_identifier:current_download:{key}"
            )
        seen.add(key)
    return {
        "kind": "current_download",
        "url": source_url,
        "sheet_name": workbook["sheet_name"],
        "rows": normalized_rows,
        "data_sha256": _sha256_json(normalized_rows),
        "warnings": sorted(set(warnings_list)),
    }


def parse_iom_former_download_xlsx(
    payload: bytes,
    *,
    source_url: str = "",
    warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Parse the former holders workbook (Operator/From/To/Status)."""
    warnings_list = warnings if warnings is not None else []
    workbook = _read_xlsx_visible_sheet(payload)
    rows = workbook["rows"]
    header_row = rows[0]
    labels = [header_row.get(i, "") for i in range(max(header_row) + 1)]
    mapping = _header_index(labels, {
        "company_name": ("operator name", "name", "company name"),
        "valid_from": ("licence valid from", "valid from", "from"),
        "valid_to": ("licence valid to", "valid valid to", "valid to", "to"),
        "status_text": ("licence status", "license status", "status"),
    })
    required = {"company_name", "valid_from", "valid_to", "status_text"}
    if not required <= set(mapping):
        missing = sorted(required - set(mapping))
        raise ValidationError(
            "missing_headers:former_download:" + ",".join(missing)
        )
    normalized_rows: List[Dict[str, Any]] = []
    for values in rows[1:]:
        company_name = _clean_text(values.get(mapping["company_name"], ""))
        if not company_name:
            if any(_clean_text(value) for value in values.values()):
                raise ValidationError(
                    f"empty_identifier:former_download:company_name:{len(normalized_rows) + 1}"
                )
            continue
        valid_from_raw = _clean_text(values.get(mapping["valid_from"], "")) or None
        valid_to_raw = _clean_text(values.get(mapping["valid_to"], "")) or None
        valid_from = None
        valid_to = None
        if valid_from_raw:
            try:
                valid_from = _parse_iom_date(
                    valid_from_raw,
                    context=f"former_download:{company_name}:valid_from",
                    excel_serial=True,
                )
            except ValidationError:
                warnings_list.append(f"invalid_valid_from:former_download:{company_name}")
        if valid_to_raw:
            try:
                valid_to = _parse_iom_date(
                    valid_to_raw,
                    context=f"former_download:{company_name}:valid_to",
                    excel_serial=True,
                )
            except ValidationError:
                warnings_list.append(f"invalid_valid_to:former_download:{company_name}")
        status_info = _normalize_iom_status(
            values.get(mapping["status_text"], "")
        )
        normalized_rows.append({
            "row_index": len(normalized_rows) + 1,
            "company_name": company_name,
            "company_name_normalized": _normalize_party_name(company_name),
            "valid_from_text": valid_from_raw,
            "valid_from": valid_from,
            "valid_to_text": valid_to_raw,
            "valid_to": valid_to,
            "status_text": status_info["status_text"],
            "status": status_info["status"],
            "status_effective_date": status_info["status_effective_date"],
            "source_url": source_url,
        })
    if not normalized_rows:
        raise ValidationError("empty_table:former_download")
    return {
        "kind": "former_download",
        "url": source_url,
        "sheet_name": workbook["sheet_name"],
        "rows": normalized_rows,
        "data_sha256": _sha256_json(normalized_rows),
        "warnings": sorted(set(warnings_list)),
    }


# ---------------------------------------------------------------------------
# Source payload parsing
# ---------------------------------------------------------------------------

def _download_bytes(entry: Any) -> bytes:
    if isinstance(entry, (bytes, bytearray)):
        return bytes(entry)
    if not isinstance(entry, dict):
        raise ValidationError("invalid_download_entry")
    for key in ("bytes", "content", "xlsx_bytes"):
        value = entry.get(key)
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        if isinstance(value, str) and key == "bytes":
            try:
                return base64.b64decode(value, validate=True)
            except Exception:  # noqa: BLE001
                return value.encode("utf-8")
    for key in ("base64", "content_base64", "xlsx_base64", "data_base64"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            try:
                return base64.b64decode(value, validate=True)
            except Exception as exc:  # noqa: BLE001
                raise ValidationError(f"invalid_download_base64:{key}") from exc
    path_value = entry.get("path")
    if path_value:
        try:
            return Path(str(path_value)).read_bytes()
        except OSError as exc:
            raise ValidationError("download_path_unreadable") from exc
    raise ValidationError("missing_download_bytes")


def _page_entry(
    payload: Dict[str, Any],
    *,
    key: str,
    alias: str,
    default_url: str,
    now: Optional[datetime],
) -> Dict[str, Any]:
    pages = payload.get("pages")
    if pages is not None and not isinstance(pages, dict):
        raise ValidationError("invalid_payload:pages")
    pages = pages or {}
    entry = pages.get(key)
    if entry is None and payload.get(alias) is not None:
        entry = payload.get(alias)
    if entry is None:
        raise ValidationError(f"missing_page:{key}")
    retrieved_at = (
        _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    )
    if isinstance(entry, dict):
        url = _clean_text(entry.get("url")) or default_url
        raw_html = entry.get("html")
        if raw_html is None:
            raw_html = entry.get("content")
        if raw_html is None:
            raw_html = entry.get("body")
        meta = {
            "url": url,
            "raw_html": raw_html,
            "sha256": _clean_text(entry.get("sha256")) or None,
            "byte_length": entry.get("byte_length"),
            "content_type": _clean_text(entry.get("content_type")) or None,
            "etag": _clean_text(entry.get("etag")) or None,
            "last_modified": _clean_text(entry.get("last_modified")) or None,
            "http_status": entry.get("http_status"),
            "retrieved_at": _clean_text(entry.get("retrieved_at")) or retrieved_at,
        }
    elif isinstance(entry, (str, bytes, bytearray)):
        meta = {
            "url": default_url,
            "raw_html": entry,
            "sha256": None,
            "byte_length": None,
            "content_type": None,
            "etag": None,
            "last_modified": None,
            "http_status": None,
            "retrieved_at": retrieved_at,
        }
    else:
        raise ValidationError(f"invalid_page:{key}")
    if meta["raw_html"] is None:
        raise ValidationError(f"empty_page:{key}")
    html_text = _decode_bytes(meta["raw_html"])
    if not html_text.strip():
        raise ValidationError(f"empty_page:{key}")
    html_bytes = html_text.encode("utf-8")
    meta["sha256"] = meta["sha256"] or _sha256_bytes(html_bytes)
    try:
        if meta["byte_length"] is not None:
            meta["byte_length"] = int(meta["byte_length"])
    except (TypeError, ValueError):
        meta["byte_length"] = None
    if meta["byte_length"] is None:
        meta["byte_length"] = len(html_bytes)
    try:
        if meta["http_status"] is not None:
            meta["http_status"] = int(meta["http_status"])
    except (TypeError, ValueError):
        meta["http_status"] = None
    return meta


def _download_entry(
    payload: Dict[str, Any],
    *,
    key: str,
    default_url: str,
    page_document: Dict[str, Any],
) -> Dict[str, Any]:
    downloads = payload.get("downloads")
    if downloads is not None and not isinstance(downloads, dict):
        raise ValidationError("invalid_payload:downloads")
    downloads = downloads or {}
    entry = downloads.get(key)
    if entry is None:
        alias = f"{key}_xlsx"
        if payload.get(alias) is not None:
            entry = payload.get(alias)
    if entry is None:
        raise ValidationError(f"missing_download:{key}")
    url = default_url
    filename = None
    sha = None
    byte_length = None
    content_type = None
    etag = None
    last_modified = None
    http_status = None
    if isinstance(entry, dict):
        url = _clean_text(entry.get("url")) or page_document.get("download_url") or default_url
        filename = _clean_text(entry.get("filename")) or unquote(
            urlsplit(url).path.rsplit("/", 1)[-1]
        )
        sha = _clean_text(entry.get("sha256")) or None
        byte_length = entry.get("byte_length")
        content_type = _clean_text(entry.get("content_type")) or None
        etag = _clean_text(entry.get("etag")) or None
        last_modified = _clean_text(entry.get("last_modified")) or None
        http_status = entry.get("http_status")
    elif isinstance(entry, (bytes, bytearray)):
        pass
    else:
        raise ValidationError(f"invalid_download:{key}")
    payload_bytes = _download_bytes(entry)
    if not payload_bytes.startswith(b"PK\x03\x04"):
        raise ValidationError(f"invalid_xlsx_payload:{key}")
    try:
        if byte_length is not None:
            byte_length = int(byte_length)
    except (TypeError, ValueError):
        byte_length = None
    try:
        if http_status is not None:
            http_status = int(http_status)
    except (TypeError, ValueError):
        http_status = None
    return {
        "url": url,
        "filename": filename or unquote(urlsplit(url).path.rsplit("/", 1)[-1]),
        "bytes": payload_bytes,
        "sha256": sha or _sha256_bytes(payload_bytes),
        "byte_length": byte_length if byte_length is not None else len(payload_bytes),
        "content_type": content_type,
        "etag": etag,
        "last_modified": last_modified,
        "http_status": http_status,
    }


def parse_iom_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Parse a raw IOM bundle into the four source views."""
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url = _clean_text(payload.get("source_url")) or CURRENT_PROFILES_URL
    former_url = _clean_text(payload.get("former_url")) or FORMER_HOLDERS_URL
    current_page_meta = _page_entry(
        payload,
        key="current_profiles",
        alias="current_profiles_html",
        default_url=source_url,
        now=now,
    )
    former_page_meta = _page_entry(
        payload,
        key="former_holders",
        alias="former_holders_html",
        default_url=former_url,
        now=now,
    )
    current_page = parse_iom_profiles_html(
        current_page_meta["raw_html"], source_url=current_page_meta["url"]
    )
    former_page = parse_iom_former_html(
        former_page_meta["raw_html"], source_url=former_page_meta["url"]
    )
    current_download_meta = _download_entry(
        payload,
        key="current",
        default_url=current_page.get("download_url") or "",
        page_document=current_page,
    )
    former_download_meta = _download_entry(
        payload,
        key="former",
        default_url=former_page.get("download_url") or "",
        page_document=former_page,
    )
    warnings: List[str] = []
    warnings.extend(current_page.get("warnings") or [])
    warnings.extend(former_page.get("warnings") or [])
    current_download = parse_iom_current_download_xlsx(
        current_download_meta["bytes"],
        source_url=current_download_meta["url"],
        warnings=warnings,
    )
    former_download = parse_iom_former_download_xlsx(
        former_download_meta["bytes"],
        source_url=former_download_meta["url"],
        warnings=warnings,
    )
    warnings.extend(current_download.get("warnings") or [])
    warnings.extend(former_download.get("warnings") or [])
    documents = {
        "current_profiles": {
            "kind": "current_profiles",
            "present": True,
            "url": current_page_meta["url"],
            "title": current_page.get("title"),
            "last_updated_text": current_page.get("last_updated_text"),
            "last_updated_date": current_page.get("last_updated_date"),
            "download_url": current_page.get("download_url"),
            "download_filename": current_page.get("download_filename"),
            "download_links": current_page.get("download_links") or [],
            "sha256": current_page_meta["sha256"],
            "data_sha256": current_page.get("data_sha256"),
            "byte_length": current_page_meta["byte_length"],
            "content_type": current_page_meta["content_type"],
            "etag": current_page_meta["etag"],
            "last_modified": current_page_meta["last_modified"],
            "http_status": current_page_meta["http_status"],
            "rows": len(current_page.get("rows") or []),
        },
        "former_holders": {
            "kind": "former_holders",
            "present": True,
            "url": former_page_meta["url"],
            "title": former_page.get("title"),
            "last_updated_text": former_page.get("last_updated_text"),
            "last_updated_date": former_page.get("last_updated_date"),
            "download_url": former_page.get("download_url"),
            "download_filename": former_page.get("download_filename"),
            "sha256": former_page_meta["sha256"],
            "data_sha256": former_page.get("data_sha256"),
            "byte_length": former_page_meta["byte_length"],
            "content_type": former_page_meta["content_type"],
            "etag": former_page_meta["etag"],
            "last_modified": former_page_meta["last_modified"],
            "http_status": former_page_meta["http_status"],
            "rows": len(former_page.get("rows") or []),
        },
        "current_download": {
            "kind": "current_download",
            "present": True,
            "url": current_download_meta["url"],
            "filename": current_download_meta["filename"],
            "sheet_name": current_download.get("sheet_name"),
            "sha256": current_download_meta["sha256"],
            "data_sha256": current_download.get("data_sha256"),
            "byte_length": current_download_meta["byte_length"],
            "content_type": current_download_meta["content_type"],
            "etag": current_download_meta["etag"],
            "last_modified": current_download_meta["last_modified"],
            "http_status": current_download_meta["http_status"],
            "rows": len(current_download.get("rows") or []),
        },
        "former_download": {
            "kind": "former_download",
            "present": True,
            "url": former_download_meta["url"],
            "filename": former_download_meta["filename"],
            "sheet_name": former_download.get("sheet_name"),
            "sha256": former_download_meta["sha256"],
            "data_sha256": former_download.get("data_sha256"),
            "byte_length": former_download_meta["byte_length"],
            "content_type": former_download_meta["content_type"],
            "etag": former_download_meta["etag"],
            "last_modified": former_download_meta["last_modified"],
            "http_status": former_download_meta["http_status"],
            "rows": len(former_download.get("rows") or []),
        },
    }
    return {
        "source_url": source_url,
        "former_url": former_url,
        "documents": documents,
        "current_profiles": current_page.get("rows") or [],
        "current_download": current_download.get("rows") or [],
        "former_page": former_page.get("rows") or [],
        "former_download": former_download.get("rows") or [],
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_profile_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "company_name": row.get("company_name"),
        "company_name_normalized": row.get("company_name_normalized"),
        "status_text": row.get("status_text"),
        "status": row.get("status"),
        "status_effective_date": row.get("status_effective_date"),
        "valid_from": row.get("valid_from"),
        "valid_from_text": row.get("valid_from_text"),
        "valid_to": row.get("valid_to"),
        "valid_to_text": row.get("valid_to_text"),
        "is_current": row.get("is_current"),
        "ogra_licence_type": row.get("ogra_licence_type"),
        "domains": sorted(
            (
                {
                    "raw": item.get("raw"),
                    "host": item.get("host"),
                    "domain": item.get("domain"),
                    "path": item.get("path"),
                }
                for item in (row.get("domains") or [])
            ),
            key=lambda item: (
                str(item.get("host") or ""),
                str(item.get("path") or ""),
            ),
        ),
    }


def _canonical_download_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "company_name": row.get("company_name"),
        "company_name_normalized": row.get("company_name_normalized"),
        "status_text": row.get("status_text"),
        "status": row.get("status"),
        "status_effective_date": row.get("status_effective_date"),
        "valid_from": row.get("valid_from"),
        "valid_from_text": row.get("valid_from_text"),
        "ogra_licence_type": row.get("ogra_licence_type"),
    }


def _canonical_former_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "company_name": row.get("company_name"),
        "company_name_normalized": row.get("company_name_normalized"),
        "valid_from": row.get("valid_from"),
        "valid_from_text": row.get("valid_from_text"),
        "valid_to": row.get("valid_to"),
        "valid_to_text": row.get("valid_to_text"),
        "status_text": row.get("status_text"),
        "status": row.get("status"),
        "status_effective_date": row.get("status_effective_date"),
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    canonical_documents = {}
    for kind in SOURCE_KINDS:
        doc = documents.get(kind) or {}
        canonical_documents[kind] = {
            "present": bool(doc.get("present")),
            "title": doc.get("title"),
            "last_updated_text": doc.get("last_updated_text"),
            "last_updated_date": doc.get("last_updated_date"),
        }
    return {
        "documents": canonical_documents,
        "current_profiles": sorted(
            (_canonical_profile_row(row) for row in source.get("current_profiles") or []),
            key=lambda item: (
                str(item.get("company_name_normalized") or ""),
                str(item.get("valid_from") or ""),
                str(item.get("valid_to") or ""),
                str(item.get("status") or ""),
                str(item.get("ogra_licence_type") or ""),
                json.dumps(item.get("domains") or [], sort_keys=True),
            ),
        ),
        "current_download": sorted(
            (_canonical_download_row(row) for row in source.get("current_download") or []),
            key=lambda item: (
                str(item.get("company_name_normalized") or ""),
                str(item.get("valid_from") or ""),
                str(item.get("status") or ""),
                str(item.get("ogra_licence_type") or ""),
            ),
        ),
        "former_page": sorted(
            (_canonical_former_row(row) for row in source.get("former_page") or []),
            key=lambda item: (
                str(item.get("company_name_normalized") or ""),
                str(item.get("valid_from") or ""),
                str(item.get("valid_to") or ""),
                str(item.get("status") or ""),
            ),
        ),
        "former_download": sorted(
            (_canonical_former_row(row) for row in source.get("former_download") or []),
            key=lambda item: (
                str(item.get("company_name_normalized") or ""),
                str(item.get("valid_from") or ""),
                str(item.get("valid_to") or ""),
                str(item.get("status") or ""),
            ),
        ),
    }


def compute_iom_content_hash(
    source: Dict[str, Any],
) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        key: _sha256_json(value) for key, value in bundle.items()
    }
    return _sha256_json(bundle), component_hashes


# ---------------------------------------------------------------------------
# Index construction and comparison
# ---------------------------------------------------------------------------

def _disagreement(
    *,
    scope: str,
    source_pair: str,
    disagreement_type: str,
    company_name: str,
    normalized_name: str,
    holder_id: str,
    field: Optional[str] = None,
    values: Optional[Dict[str, Any]] = None,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload = {
        "scope": scope,
        "source_pair": source_pair,
        "type": disagreement_type,
        "company_name": company_name,
        "normalized_name": normalized_name,
        "holder_id": holder_id,
        "field": field,
        "values": values or {},
        "details": details or {},
        "review_required": True,
    }
    key = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return {
        "disagreement_id": _stable_id("iom-disagreement", key),
        **payload,
    }


def _possible_matches(
    normalized_name: str,
    candidate_map: Dict[str, Dict[str, Any]],
) -> List[Dict[str, str]]:
    compact = _compact_name(normalized_name)
    matches: List[Dict[str, str]] = []
    if len(compact) < 4:
        return matches
    for candidate_key, row in candidate_map.items():
        candidate_compact = _compact_name(candidate_key)
        if len(candidate_compact) < 4:
            continue
        if (
            compact in candidate_compact
            or candidate_compact in compact
        ):
            matches.append({
                "company_name": str(row.get("company_name") or ""),
                "normalized_name": candidate_key,
                "basis": "compact_name_contains",
            })
    matches.sort(key=lambda item: (item["company_name"].casefold(), item["normalized_name"]))
    return matches[:10]


def _party_disagreements(
    *,
    scope: str,
    source_pair: str,
    primary_name: str,
    secondary_name: str,
    primary_row: Optional[Dict[str, Any]],
    secondary_row: Optional[Dict[str, Any]],
    holder_id: str,
    primary_map: Dict[str, Dict[str, Any]],
    secondary_map: Dict[str, Dict[str, Any]],
    compare_licence_type: bool,
    primary_only_code: str,
    secondary_only_code: str,
    extra_field_codes: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    field_codes = extra_field_codes or {}
    company_name = (
        (primary_row or {}).get("company_name")
        or (secondary_row or {}).get("company_name")
        or ""
    )
    normalized_name = (
        (primary_row or {}).get("company_name_normalized")
        or (secondary_row or {}).get("company_name_normalized")
        or ""
    )
    disagreements: List[Dict[str, Any]] = []
    if primary_row is not None and secondary_row is None:
        disagreements.append(_disagreement(
            scope=scope,
            source_pair=source_pair,
            disagreement_type=primary_only_code,
            company_name=company_name,
            normalized_name=normalized_name,
            holder_id=holder_id,
            values={primary_name: primary_row},
            details={
                "possible_matches": _possible_matches(
                    normalized_name, secondary_map
                ),
            },
        ))
        return disagreements
    if primary_row is None and secondary_row is not None:
        disagreements.append(_disagreement(
            scope=scope,
            source_pair=source_pair,
            disagreement_type=secondary_only_code,
            company_name=company_name,
            normalized_name=normalized_name,
            holder_id=holder_id,
            values={secondary_name: secondary_row},
            details={
                "possible_matches": _possible_matches(
                    normalized_name, primary_map
                ),
            },
        ))
        return disagreements
    assert primary_row is not None and secondary_row is not None

    primary_status = primary_row.get("status")
    secondary_status = secondary_row.get("status")
    primary_effective = primary_row.get("status_effective_date")
    secondary_effective = secondary_row.get("status_effective_date")
    if primary_status != secondary_status or (
        primary_effective and secondary_effective and primary_effective != secondary_effective
    ):
        disagreements.append(_disagreement(
            scope=scope,
            source_pair=source_pair,
            disagreement_type="status_mismatch",
            company_name=company_name,
            normalized_name=normalized_name,
            holder_id=holder_id,
            field="status",
            values={
                primary_name: {
                    "status_text": primary_row.get("status_text"),
                    "status": primary_status,
                    "status_effective_date": primary_effective,
                },
                secondary_name: {
                    "status_text": secondary_row.get("status_text"),
                    "status": secondary_status,
                    "status_effective_date": secondary_effective,
                },
            },
        ))
    if (
        primary_row.get("valid_from")
        and secondary_row.get("valid_from")
        and primary_row.get("valid_from") != secondary_row.get("valid_from")
    ):
        disagreements.append(_disagreement(
            scope=scope,
            source_pair=source_pair,
            disagreement_type=field_codes.get(
                "valid_from", "licence_valid_from_mismatch"
            ),
            company_name=company_name,
            normalized_name=normalized_name,
            holder_id=holder_id,
            field="valid_from",
            values={
                primary_name: primary_row.get("valid_from"),
                secondary_name: secondary_row.get("valid_from"),
            },
        ))
    if (
        primary_row.get("valid_to")
        and secondary_row.get("valid_to")
        and primary_row.get("valid_to") != secondary_row.get("valid_to")
    ):
        disagreements.append(_disagreement(
            scope=scope,
            source_pair=source_pair,
            disagreement_type=field_codes.get(
                "valid_to", "licence_valid_to_mismatch"
            ),
            company_name=company_name,
            normalized_name=normalized_name,
            holder_id=holder_id,
            field="valid_to",
            values={
                primary_name: primary_row.get("valid_to"),
                secondary_name: secondary_row.get("valid_to"),
            },
        ))
    if compare_licence_type:
        primary_type = _normalize_field_text(primary_row.get("ogra_licence_type"))
        secondary_type = _normalize_field_text(secondary_row.get("ogra_licence_type"))
        if primary_type != secondary_type:
            disagreements.append(_disagreement(
                scope=scope,
                source_pair=source_pair,
                disagreement_type="licence_type_mismatch",
                company_name=company_name,
                normalized_name=normalized_name,
                holder_id=holder_id,
                field="ogra_licence_type",
                values={
                    primary_name: primary_row.get("ogra_licence_type"),
                    secondary_name: secondary_row.get("ogra_licence_type"),
                },
            ))
    return disagreements


def build_iom_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    profile_rows = [copy.deepcopy(row) for row in (source.get("current_profiles") or [])]
    download_rows = [copy.deepcopy(row) for row in (source.get("current_download") or [])]
    former_page_rows = [copy.deepcopy(row) for row in (source.get("former_page") or [])]
    former_download_rows = [
        copy.deepcopy(row) for row in (source.get("former_download") or [])
    ]
    for label, rows in (
        ("current_profiles", profile_rows),
        ("current_download", download_rows),
        ("former_page", former_page_rows),
        ("former_download", former_download_rows),
    ):
        if not rows:
            raise ValidationError(f"empty_table:{label}")
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])
    current_profiles_url = (
        (documents.get("current_profiles") or {}).get("url")
        or source.get("source_url")
        or CURRENT_PROFILES_URL
    )
    former_url = (
        (documents.get("former_holders") or {}).get("url")
        or source.get("former_url")
        or FORMER_HOLDERS_URL
    )
    profiles_by = {
        row["company_name_normalized"]: row for row in profile_rows
    }
    downloads_by = {
        row["company_name_normalized"]: row for row in download_rows
    }
    former_page_groups: Dict[str, List[Dict[str, Any]]] = {}
    former_download_groups: Dict[str, List[Dict[str, Any]]] = {}
    for row in former_page_rows:
        former_page_groups.setdefault(row["company_name_normalized"], []).append(row)
    for row in former_download_rows:
        former_download_groups.setdefault(row["company_name_normalized"], []).append(row)
    former_page_by = {
        key: rows[0] for key, rows in former_page_groups.items() if rows
    }
    former_download_by = {
        key: rows[0] for key, rows in former_download_groups.items() if rows
    }
    disagreements: List[Dict[str, Any]] = []
    licensees: List[Dict[str, Any]] = []
    holder_by_key: Dict[str, Dict[str, Any]] = {}
    for key in sorted(set(profiles_by) | set(downloads_by)):
        profile_row = profiles_by.get(key)
        download_row = downloads_by.get(key)
        company_name = (
            (download_row or {}).get("company_name")
            or (profile_row or {}).get("company_name")
            or ""
        )
        holder_id = _stable_id("iom-holder", key)
        holder_disagreements = _party_disagreements(
            scope="current",
            source_pair="download_vs_profiles",
            primary_name="download",
            secondary_name="profile",
            primary_row=download_row,
            secondary_row=profile_row,
            holder_id=holder_id,
            primary_map=downloads_by,
            secondary_map=profiles_by,
            compare_licence_type=True,
            primary_only_code="download_only_not_in_profile",
            secondary_only_code="profile_only_not_in_download",
        )
        if profile_row is not None:
            status = profile_row.get("status")
            status_text = profile_row.get("status_text")
            status_effective_date = profile_row.get("status_effective_date")
            licence_type = profile_row.get("ogra_licence_type")
            valid_from = profile_row.get("valid_from")
            valid_to = profile_row.get("valid_to")
            domains = copy.deepcopy(profile_row.get("domains") or [])
        else:
            status = (download_row or {}).get("status")
            status_text = (download_row or {}).get("status_text")
            status_effective_date = (download_row or {}).get("status_effective_date")
            licence_type = (download_row or {}).get("ogra_licence_type")
            valid_from = (download_row or {}).get("valid_from")
            valid_to = None
            domains = []
        holder = {
            "holder_id": holder_id,
            "registry": "iom_gsc",
            "company_name": company_name,
            "company_name_normalized": key,
            "company_name_variants": sorted({
                name for name in (
                    (download_row or {}).get("company_name"),
                    (profile_row or {}).get("company_name"),
                    (profile_row or {}).get("accordion_title"),
                ) if name
            }),
            "source_url": current_profiles_url,
            "download_present": download_row is not None,
            "profile_present": profile_row is not None,
            "download_row": download_row,
            "profile_row": profile_row,
            "download_status": (download_row or {}).get("status"),
            "download_status_text": (download_row or {}).get("status_text"),
            "profile_status": (profile_row or {}).get("status"),
            "profile_status_text": (profile_row or {}).get("status_text"),
            "download_valid_from": (download_row or {}).get("valid_from"),
            "profile_valid_from": (profile_row or {}).get("valid_from"),
            "download_licence_type": (download_row or {}).get("ogra_licence_type"),
            "profile_licence_type": (profile_row or {}).get("ogra_licence_type"),
            "status": status,
            "status_text": status_text,
            "status_effective_date": status_effective_date,
            "licence_type": licence_type,
            "valid_from": valid_from,
            "valid_to": valid_to,
            "domains": domains,
            "domain_names": sorted({
                item["domain"] for item in domains if item.get("domain")
            }),
            "disagreement_ids": [item["disagreement_id"] for item in holder_disagreements],
            "disagreement_types": sorted({
                item["type"] for item in holder_disagreements
            }),
            "review_required": bool(holder_disagreements),
        }
        disagreements.extend(holder_disagreements)
        licensees.append(holder)
        holder_by_key[key] = holder

    def pair_former_rows(
        page_rows: Sequence[Dict[str, Any]],
        download_rows: Sequence[Dict[str, Any]],
    ) -> List[Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]]:
        page_sorted = sorted(
            page_rows,
            key=lambda row: (
                str(row.get("valid_from") or ""),
                str(row.get("valid_to") or ""),
                int(row.get("row_index") or 0),
            ),
        )
        download_sorted = sorted(
            download_rows,
            key=lambda row: (
                str(row.get("valid_from") or ""),
                str(row.get("valid_to") or ""),
                int(row.get("row_index") or 0),
            ),
        )
        pairs: List[Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]] = []
        used_download: set = set()
        unmatched_page: List[Dict[str, Any]] = []
        for page_row in page_sorted:
            match_index = next(
                (
                    index for index, download_row in enumerate(download_sorted)
                    if index not in used_download
                    and download_row.get("valid_from") == page_row.get("valid_from")
                    and download_row.get("valid_to") == page_row.get("valid_to")
                ),
                None,
            )
            if match_index is None:
                match_index = next(
                    (
                        index for index, download_row in enumerate(download_sorted)
                        if index not in used_download
                        and download_row.get("valid_from") == page_row.get("valid_from")
                    ),
                    None,
                )
            if match_index is None:
                unmatched_page.append(page_row)
                continue
            used_download.add(match_index)
            pairs.append((page_row, download_sorted[match_index]))
        unmatched_download = [
            row for index, row in enumerate(download_sorted)
            if index not in used_download
        ]
        max_remaining = max(len(unmatched_page), len(unmatched_download))
        for index in range(max_remaining):
            page_row = unmatched_page[index] if index < len(unmatched_page) else None
            download_row = unmatched_download[index] if index < len(unmatched_download) else None
            pairs.append((page_row, download_row))
        return pairs

    former_holders: List[Dict[str, Any]] = []
    former_by_key: Dict[str, Dict[str, Any]] = {}
    former_id_counts: Counter = Counter()
    for key in sorted(set(former_page_groups) | set(former_download_groups)):
        pairs = pair_former_rows(
            former_page_groups.get(key, []),
            former_download_groups.get(key, []),
        )
        for page_row, download_row in pairs:
            occurrence = former_id_counts[key]
            former_id_counts[key] += 1
            company_name = (
                (page_row or {}).get("company_name")
                or (download_row or {}).get("company_name")
                or ""
            )
            holder_id = _stable_id(
                "iom-former",
                "|".join([
                    key,
                    str((page_row or download_row or {}).get("valid_from") or ""),
                    str((page_row or download_row or {}).get("valid_to") or ""),
                    str(occurrence),
                ]),
            )
            holder_disagreements = _party_disagreements(
                scope="former",
                source_pair="former_page_vs_download",
                primary_name="page",
                secondary_name="download",
                primary_row=page_row,
                secondary_row=download_row,
                holder_id=holder_id,
                primary_map=former_page_by,
                secondary_map=former_download_by,
                compare_licence_type=False,
                primary_only_code="former_page_only_not_in_download",
                secondary_only_code="former_download_only_not_in_page",
            )
            former_holder = {
                "holder_id": holder_id,
                "registry": "iom_gsc",
                "company_name": company_name,
                "company_name_normalized": key,
                "company_name_variants": sorted({
                    name for name in (
                        (page_row or {}).get("company_name"),
                        (download_row or {}).get("company_name"),
                    ) if name
                }),
                "source_url": former_url,
                "page_present": page_row is not None,
                "download_present": download_row is not None,
                "page_row": page_row,
                "download_row": download_row,
                "status": (page_row or download_row or {}).get("status"),
                "status_text": (page_row or download_row or {}).get("status_text"),
                "status_effective_date": (
                    page_row or download_row or {}
                ).get("status_effective_date"),
                "valid_from": (page_row or download_row or {}).get("valid_from"),
                "valid_to": (page_row or download_row or {}).get("valid_to"),
                "disagreement_ids": [item["disagreement_id"] for item in holder_disagreements],
                "disagreement_types": sorted({
                    item["type"] for item in holder_disagreements
                }),
                "review_required": bool(holder_disagreements),
            }
            disagreements.extend(holder_disagreements)
            former_holders.append(former_holder)
            former_by_key.setdefault(key, former_holder)

    for key in sorted(set(holder_by_key) & set(former_by_key)):
        current_holder = holder_by_key[key]
        former_holder = former_by_key[key]
        overlap = _disagreement(
            scope="current_vs_former",
            source_pair="current_vs_former",
            disagreement_type="listed_current_and_former",
            company_name=current_holder["company_name"],
            normalized_name=key,
            holder_id=current_holder["holder_id"],
            field="register_membership",
            values={
                "current": {
                    "download_present": current_holder["download_present"],
                    "profile_present": current_holder["profile_present"],
                    "status": current_holder.get("status"),
                    "status_text": current_holder.get("status_text"),
                },
                "former": {
                    "page_present": former_holder["page_present"],
                    "download_present": former_holder["download_present"],
                    "status": former_holder.get("status"),
                    "status_text": former_holder.get("status_text"),
                },
            },
            details={"former_holder_id": former_holder["holder_id"]},
        )
        disagreements.append(overlap)
        current_holder["disagreement_ids"].append(overlap["disagreement_id"])
        current_holder["disagreement_types"] = sorted(
            set(current_holder["disagreement_types"]) | {"listed_current_and_former"}
        )
        current_holder["review_required"] = True
        current_holder["former_holder_ids"] = [former_holder["holder_id"]]
        former_holder["disagreement_ids"].append(overlap["disagreement_id"])
        former_holder["disagreement_types"] = sorted(
            set(former_holder["disagreement_types"]) | {"listed_current_and_former"}
        )
        former_holder["review_required"] = True
        former_holder["current_holder_ids"] = [current_holder["holder_id"]]

    disagreements.sort(
        key=lambda item: (
            str(item.get("scope") or ""),
            str(item.get("type") or ""),
            str(item.get("normalized_name") or ""),
            str(item.get("disagreement_id") or ""),
        )
    )
    disagreement_by_id = {
        item["disagreement_id"]: item for item in disagreements
    }
    for holder in licensees:
        holder["disagreement_ids"] = sorted({
            item_id for item_id in holder["disagreement_ids"]
            if item_id in disagreement_by_id
        })
    for holder in former_holders:
        holder["disagreement_ids"] = sorted({
            item_id for item_id in holder["disagreement_ids"]
            if item_id in disagreement_by_id
        })

    licence_domains: List[Dict[str, Any]] = []
    domain_aggregates: Dict[str, Dict[str, Any]] = {}
    for holder in licensees:
        profile_row = holder.get("profile_row")
        if not profile_row:
            continue
        for item in profile_row.get("domains") or []:
            domain = str(item.get("domain") or "")
            if not domain:
                continue
            link = {
                "holder_id": holder["holder_id"],
                "company_name": holder["company_name"],
                "domain": domain,
                "host": item.get("host"),
                "raw": item.get("raw"),
                "path": item.get("path") or "",
                "source_url": profile_row.get("source_url") or current_profiles_url,
                "profile_status": profile_row.get("status"),
                "profile_status_text": profile_row.get("status_text"),
                "download_present": holder["download_present"],
                "profile_present": True,
                "review_required": bool(holder.get("review_required")),
                "disagreement_ids": list(holder.get("disagreement_ids") or []),
            }
            licence_domains.append(link)
            aggregate = domain_aggregates.get(domain)
            if aggregate is None:
                aggregate = {
                    "domain": domain,
                    "hosts": set(),
                    "holder_ids": set(),
                    "holder_names": set(),
                    "review_required": False,
                }
                domain_aggregates[domain] = aggregate
            aggregate["hosts"].add(str(item.get("host") or ""))
            aggregate["holder_ids"].add(str(holder["holder_id"] or ""))
            aggregate["holder_names"].add(str(holder["company_name"] or ""))
            if holder.get("review_required"):
                aggregate["review_required"] = True
    licence_domains.sort(
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("host") or ""),
            str(item.get("holder_id") or ""),
        )
    )
    domains: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        holder_ids = sorted(filter(None, aggregate["holder_ids"]))
        domains.append({
            "domain": domain,
            "hosts": sorted(filter(None, aggregate["hosts"])),
            "holder_ids": holder_ids,
            "holder_names": sorted(filter(None, aggregate["holder_names"])),
            "licence_count": len(holder_ids),
            "holder_count": len(holder_ids),
            "is_multi_holder": len(holder_ids) > 1,
            "has_profile_evidence": True,
            "review_required": bool(aggregate["review_required"]),
        })

    current_status_counts = dict(sorted(Counter(
        str(item.get("status") or "unknown") for item in licensees
    ).items()))
    former_status_counts = dict(sorted(Counter(
        str(item.get("status") or "unknown") for item in former_holders
    ).items()))
    disagreement_type_counts = dict(sorted(Counter(
        str(item.get("type") or "unknown") for item in disagreements
    ).items()))
    current_disagreements = [
        item for item in disagreements if item.get("scope") == "current"
    ]
    former_disagreements = [
        item for item in disagreements if item.get("scope") == "former"
    ]
    overlap_disagreements = [
        item for item in disagreements if item.get("scope") == "current_vs_former"
    ]
    counts = {
        "download_licences": len(download_rows),
        "profile_licences": len(profile_rows),
        "former_page_holders": len(former_page_rows),
        "former_download_holders": len(former_download_rows),
        "licensees": len(licensees),
        "matched_current_holders": sum(
            1 for item in licensees
            if item.get("download_present") and item.get("profile_present")
        ),
        "download_only_holders": sum(
            1 for item in licensees
            if item.get("download_present") and not item.get("profile_present")
        ),
        "profile_only_holders": sum(
            1 for item in licensees
            if item.get("profile_present") and not item.get("download_present")
        ),
        "former_holders": len(former_holders),
        "matched_former_holders": sum(
            1 for item in former_holders
            if item.get("page_present") and item.get("download_present")
        ),
        "former_page_only_holders": sum(
            1 for item in former_holders
            if item.get("page_present") and not item.get("download_present")
        ),
        "former_download_only_holders": sum(
            1 for item in former_holders
            if item.get("download_present") and not item.get("page_present")
        ),
        "current_former_overlaps": len(overlap_disagreements),
        "active_licensees": current_status_counts.get("active", 0),
        "suspended_licensees": current_status_counts.get("suspended", 0),
        "domains": len(licence_domains),
        "unique_domains": len(domains),
        "domains_with_multiple_holders": sum(
            1 for item in domains if item.get("is_multi_holder")
        ),
        "disagreements": len(disagreements),
        "disagreements_current": len(current_disagreements),
        "disagreements_former": len(former_disagreements),
        "disagreements_current_former": len(overlap_disagreements),
        "current_holders_with_disagreements": sum(
            1 for item in licensees if item.get("review_required")
        ),
        "former_holders_with_disagreements": sum(
            1 for item in former_holders if item.get("review_required")
        ),
    }
    tables: Dict[str, Dict[str, Any]] = {}
    fields_by_kind = {
        "current_download": [
            "company_name", "status_text", "status", "valid_from",
            "ogra_licence_type",
        ],
        "current_profiles": [
            "company_name", "status_text", "status", "valid_from",
            "valid_to", "is_current", "ogra_licence_type", "domains",
        ],
        "former_page": [
            "company_name", "valid_from", "valid_to", "status_text", "status",
        ],
        "former_download": [
            "company_name", "valid_from", "valid_to", "status_text", "status",
        ],
    }
    rows_by_kind = {
        "current_download": download_rows,
        "current_profiles": profile_rows,
        "former_page": former_page_rows,
        "former_download": former_download_rows,
    }
    for kind in SOURCE_KINDS:
        meta = documents.get(kind) or {}
        tables[kind] = {
            "present": bool(meta.get("present", True)),
            "url": meta.get("url"),
            "title": meta.get("title"),
            "last_updated_text": meta.get("last_updated_text"),
            "last_updated_date": meta.get("last_updated_date"),
            "filename": meta.get("filename"),
            "sheet_name": meta.get("sheet_name"),
            "sha256": meta.get("sha256"),
            "data_sha256": meta.get("data_sha256"),
            "byte_length": meta.get("byte_length"),
            "http_status": meta.get("http_status"),
            "rows": len(rows_by_kind[kind]),
            "fields": fields_by_kind[kind],
        }

    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": current_profiles_url,
        "register_url": current_profiles_url,
        "former_holders_url": former_url,
        "parser_version": PARSER_VERSION,
        "counts": counts,
        "status_counts": {
            "current_holders": current_status_counts,
            "former_holders": former_status_counts,
            "disagreement_types": disagreement_type_counts,
            "current_download": dict(sorted(Counter(
                str(item.get("status") or "unknown") for item in download_rows
            ).items())),
            "current_profiles": dict(sorted(Counter(
                str(item.get("status") or "unknown") for item in profile_rows
            ).items())),
            "former_page": dict(sorted(Counter(
                str(item.get("status") or "unknown") for item in former_page_rows
            ).items())),
            "former_download": dict(sorted(Counter(
                str(item.get("status") or "unknown") for item in former_download_rows
            ).items())),
        },
        "notes": [
            "Current register download, current profiles, former holders page and former holders download are preserved separately.",
            "Disagreements are explicit review items; no source silently overwrites another source.",
            "Domains come only from official current company profiles where the Commission publishes website addresses for active services.",
            "Former holders are retained separately; a name appearing in both current and former lists is flagged for review.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; warnings are retained for review.",
        ],
        "tables": tables,
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "current_download_licences": download_rows,
        "current_profile_licences": profile_rows,
        "former_page_holders": former_page_rows,
        "former_download_holders": former_download_rows,
        "licensees": licensees,
        "former_holders": former_holders,
        "licence_domains": licence_domains,
        "domains": domains,
        "disagreements": disagreements,
    }


def parse_iom_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_iom_index(parse_iom_source_payload(payload, now=now))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_iom_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    """Validate an IOM index against structural rules and the last snapshot."""
    if not isinstance(index, dict):
        raise ValidationError("invalid_index_shape")
    for key in (
        "current_download_licences",
        "current_profile_licences",
        "former_page_holders",
        "former_download_holders",
        "licensees",
        "former_holders",
        "licence_domains",
        "domains",
        "disagreements",
    ):
        if not isinstance(index.get(key), list):
            raise ValidationError(f"invalid_index_shape:{key}")
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    for key in _DROP_CHECK_KEYS:
        if int(counts.get(key) or 0) <= 0:
            raise ValidationError(f"empty_index:{key}")
    tables = index.get("tables") if isinstance(index.get("tables"), dict) else {}
    for kind in SOURCE_KINDS:
        if not isinstance(tables.get(kind), dict):
            raise ValidationError(f"missing_table_summary:{kind}")
        if not tables[kind].get("present"):
            raise ValidationError(f"missing_required_page:{kind}")

    holder_map: Dict[str, Dict[str, Any]] = {}
    holder_names: set = set()
    for holder in index.get("licensees") or []:
        if not isinstance(holder, dict):
            raise ValidationError("invalid_licensee")
        holder_id = str(holder.get("holder_id") or "").strip()
        if not holder_id:
            raise ValidationError("empty_identifier:licensees:holder_id")
        if holder_id in holder_map:
            raise ValidationError(f"duplicate_identifier:licensees:{holder_id}")
        if str(holder.get("registry") or "") != "iom_gsc":
            raise ValidationError(f"invalid_registry:licensees:{holder_id}")
        company_name = str(holder.get("company_name") or "").strip()
        if not company_name:
            raise ValidationError(f"empty_identifier:licensees:{holder_id}")
        normalized = _normalize_party_name(company_name)
        if normalized in holder_names:
            raise ValidationError(
                f"duplicate_identifier:licensees:{normalized}"
            )
        holder_names.add(normalized)
        if not (
            holder.get("download_present") or holder.get("profile_present")
        ):
            raise ValidationError(f"empty_source_membership:{holder_id}")
        if holder.get("download_present") != bool(holder.get("download_row")):
            raise ValidationError(f"download_row_mismatch:{holder_id}")
        if holder.get("profile_present") != bool(holder.get("profile_row")):
            raise ValidationError(f"profile_row_mismatch:{holder_id}")
        if holder.get("download_present"):
            row = holder.get("download_row") or {}
            if _normalize_party_name(row.get("company_name")) != normalized:
                raise ValidationError(f"holder_name_mismatch:{holder_id}")
        if holder.get("profile_present"):
            row = holder.get("profile_row") or {}
            if _normalize_party_name(row.get("company_name")) != normalized:
                raise ValidationError(f"holder_name_mismatch:{holder_id}")
        for domain in holder.get("domains") or []:
            if not isinstance(domain, dict):
                raise ValidationError(f"invalid_domain:licensees:{holder_id}")
            host = str(domain.get("host") or "")
            match_domain = str(domain.get("domain") or "")
            expected = host[4:] if host.startswith("www.") else host
            if not host or not match_domain or expected != match_domain:
                raise ValidationError(
                    f"domain_mismatch:licensees:{holder_id}:{host}:{match_domain}"
                )
        holder_map[holder_id] = holder

    former_map: Dict[str, Dict[str, Any]] = {}
    former_names: set = set()
    for holder in index.get("former_holders") or []:
        if not isinstance(holder, dict):
            raise ValidationError("invalid_former_holder")
        holder_id = str(holder.get("holder_id") or "").strip()
        if not holder_id:
            raise ValidationError("empty_identifier:former_holders:holder_id")
        if holder_id in former_map:
            raise ValidationError(
                f"duplicate_identifier:former_holders:{holder_id}"
            )
        company_name = str(holder.get("company_name") or "").strip()
        if not company_name:
            raise ValidationError(f"empty_identifier:former_holders:{holder_id}")
        normalized = _normalize_party_name(company_name)
        if not normalized:
            raise ValidationError(f"empty_identifier:former_holders:{holder_id}")
        if not (holder.get("page_present") or holder.get("download_present")):
            raise ValidationError(f"empty_source_membership:former_holders:{holder_id}")
        if holder.get("page_present") != bool(holder.get("page_row")):
            raise ValidationError(f"page_row_mismatch:former_holders:{holder_id}")
        if holder.get("download_present") != bool(holder.get("download_row")):
            raise ValidationError(f"download_row_mismatch:former_holders:{holder_id}")
        former_map[holder_id] = holder

    disagreement_ids: set = set()
    for item in index.get("disagreements") or []:
        if not isinstance(item, dict):
            raise ValidationError("invalid_disagreement")
        disagreement_id = str(item.get("disagreement_id") or "").strip()
        if not disagreement_id:
            raise ValidationError("empty_identifier:disagreements")
        if disagreement_id in disagreement_ids:
            raise ValidationError(
                f"duplicate_identifier:disagreements:{disagreement_id}"
            )
        disagreement_ids.add(disagreement_id)
        if not item.get("type") or not item.get("scope"):
            raise ValidationError(f"invalid_disagreement:{disagreement_id}")
        if not item.get("review_required"):
            raise ValidationError(f"disagreement_without_review:{disagreement_id}")
        scope = str(item.get("scope") or "")
        holder_id = str(item.get("holder_id") or "")
        if scope in {"current", "current_vs_former"}:
            if holder_id not in holder_map:
                raise ValidationError(
                    f"missing_holder_reference:disagreements:{disagreement_id}"
                )
        elif scope == "former":
            if holder_id not in former_map:
                raise ValidationError(
                    f"missing_former_reference:disagreements:{disagreement_id}"
                )
        else:
            raise ValidationError(f"invalid_disagreement_scope:{disagreement_id}")
        if scope == "current_vs_former":
            details = item.get("details") if isinstance(item.get("details"), dict) else {}
            if str(details.get("former_holder_id") or "") not in former_map:
                raise ValidationError(
                    f"missing_former_reference:disagreements:{disagreement_id}"
                )
    for collection_name, collection in (
        ("licensees", index.get("licensees") or []),
        ("former_holders", index.get("former_holders") or []),
    ):
        for holder in collection:
            for disagreement_id in holder.get("disagreement_ids") or []:
                if disagreement_id not in disagreement_ids:
                    raise ValidationError(
                        f"missing_disagreement_reference:{collection_name}:{holder.get('holder_id')}"
                    )
            if bool(holder.get("review_required")) != bool(
                holder.get("disagreement_ids")
            ):
                raise ValidationError(
                    f"review_flag_mismatch:{collection_name}:{holder.get('holder_id')}"
                )

    link_keys: set = set()
    for link in index.get("licence_domains") or []:
        if not isinstance(link, dict):
            raise ValidationError("invalid_licence_domain_link")
        holder_id = str(link.get("holder_id") or "")
        holder = holder_map.get(holder_id)
        if holder is None:
            raise ValidationError(
                f"missing_holder_reference:licence_domains:{holder_id}"
            )
        if not holder.get("profile_present"):
            raise ValidationError(
                f"domain_without_profile_source:{holder_id}"
            )
        domain = str(link.get("domain") or "")
        host = str(link.get("host") or "")
        if not domain or not host:
            raise ValidationError(f"invalid_domain:licence_domains:{holder_id}")
        expected = host[4:] if host.startswith("www.") else host
        if expected != domain:
            raise ValidationError(f"domain_mismatch:licence_domains:{holder_id}")
        profile_domains = (holder.get("profile_row") or {}).get("domains") or []
        if not any(
            item.get("domain") == domain
            and item.get("host") == host
            and str(item.get("path") or "") == str(link.get("path") or "")
            for item in profile_domains
        ):
            raise ValidationError(
                f"domain_link_mismatch:licence_domains:{holder_id}:{domain}"
            )
        key = (holder_id, domain, host, str(link.get("path") or ""))
        if key in link_keys:
            raise ValidationError(
                f"duplicate_identifier:licence_domains:{holder_id}:{domain}"
            )
        link_keys.add(key)
        if bool(link.get("review_required")) != bool(holder.get("review_required")):
            raise ValidationError(
                f"review_flag_mismatch:licence_domains:{holder_id}:{domain}"
            )

    domain_names: set = set()
    for domain_row in index.get("domains") or []:
        if not isinstance(domain_row, dict):
            raise ValidationError("invalid_domain_row")
        domain = str(domain_row.get("domain") or "").strip()
        if not domain:
            raise ValidationError("empty_identifier:domains:domain")
        if domain in domain_names:
            raise ValidationError(f"duplicate_identifier:domains:{domain}")
        domain_names.add(domain)
        if not domain_row.get("has_profile_evidence"):
            raise ValidationError(f"domain_without_profile_evidence:{domain}")
        for holder_id in domain_row.get("holder_ids") or []:
            if str(holder_id) not in holder_map:
                raise ValidationError(
                    f"missing_holder_reference:domains:{holder_id}"
                )
        if int(domain_row.get("holder_count") or 0) != len(
            domain_row.get("holder_ids") or []
        ):
            raise ValidationError(f"holder_count_mismatch:domains:{domain}")
        if int(domain_row.get("licence_count") or 0) != len(
            domain_row.get("holder_ids") or []
        ):
            raise ValidationError(f"licence_count_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_holder")) != (
            int(domain_row.get("holder_count") or 0) > 1
        ):
            raise ValidationError(f"multi_holder_flag_mismatch:domains:{domain}")
    link_domains = {
        str(link.get("domain") or "") for link in index.get("licence_domains") or []
    }
    if link_domains - domain_names:
        raise ValidationError(
            f"missing_domain_aggregate:{sorted(link_domains - domain_names)[0]}"
        )

    derived = {
        "download_licences": len(index.get("current_download_licences") or []),
        "profile_licences": len(index.get("current_profile_licences") or []),
        "former_page_holders": len(index.get("former_page_holders") or []),
        "former_download_holders": len(index.get("former_download_holders") or []),
        "licensees": len(holder_map),
        "matched_current_holders": sum(
            1 for item in holder_map.values()
            if item.get("download_present") and item.get("profile_present")
        ),
        "download_only_holders": sum(
            1 for item in holder_map.values()
            if item.get("download_present") and not item.get("profile_present")
        ),
        "profile_only_holders": sum(
            1 for item in holder_map.values()
            if item.get("profile_present") and not item.get("download_present")
        ),
        "former_holders": len(former_map),
        "matched_former_holders": sum(
            1 for item in former_map.values()
            if item.get("page_present") and item.get("download_present")
        ),
        "former_page_only_holders": sum(
            1 for item in former_map.values()
            if item.get("page_present") and not item.get("download_present")
        ),
        "former_download_only_holders": sum(
            1 for item in former_map.values()
            if item.get("download_present") and not item.get("page_present")
        ),
        "current_former_overlaps": sum(
            1 for item in index.get("disagreements") or []
            if item.get("scope") == "current_vs_former"
        ),
        "domains": len(index.get("licence_domains") or []),
        "unique_domains": len(domain_names),
        "domains_with_multiple_holders": sum(
            1 for item in index.get("domains") or []
            if item.get("is_multi_holder")
        ),
        "disagreements": len(disagreement_ids),
        "disagreements_current": sum(
            1 for item in index.get("disagreements") or []
            if item.get("scope") == "current"
        ),
        "disagreements_former": sum(
            1 for item in index.get("disagreements") or []
            if item.get("scope") == "former"
        ),
        "disagreements_current_former": sum(
            1 for item in index.get("disagreements") or []
            if item.get("scope") == "current_vs_former"
        ),
        "current_holders_with_disagreements": sum(
            1 for item in holder_map.values() if item.get("review_required")
        ),
        "former_holders_with_disagreements": sum(
            1 for item in former_map.values() if item.get("review_required")
        ),
    }
    for key, value in derived.items():
        if int(counts.get(key) or 0) != value:
            raise ValidationError(f"count_mismatch:{key}")

    warnings: List[str] = []
    if previous and isinstance(previous, dict):
        prev_counts = _counts_for_drop_check(previous)
        new_counts = _counts_for_drop_check(index)
        for key, prev_value in prev_counts.items():
            if prev_value <= 0:
                continue
            new_value = new_counts.get(key, 0)
            if new_value < prev_value * (1.0 - max_drop_ratio):
                drop = round(1.0 - (new_value / prev_value), 4)
                raise ValidationError(
                    f"unusual_drop:{key}:previous={prev_value}:current={new_value}:ratio={drop}"
                )
            if new_value < prev_value:
                warnings.append(f"count_decreased:{key}:{prev_value}->{new_value}")
    return warnings


# ---------------------------------------------------------------------------
# Changes between snapshots
# ---------------------------------------------------------------------------

def _current_holder_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for holder in index.get("licensees") or []:
        key = str(holder.get("company_name_normalized") or "")
        if not key:
            continue
        result[key] = {
            "holder_id": holder.get("holder_id"),
            "company_name": holder.get("company_name"),
            "status": holder.get("status"),
            "download_status": holder.get("download_status"),
            "profile_status": holder.get("profile_status"),
            "licence_type": holder.get("licence_type"),
            "valid_from": holder.get("valid_from"),
            "domains": sorted(holder.get("domain_names") or []),
            "download_present": holder.get("download_present"),
            "profile_present": holder.get("profile_present"),
            "review_required": holder.get("review_required"),
        }
    return result


def _former_holder_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for holder in index.get("former_holders") or []:
        key = str(holder.get("holder_id") or "")
        if not key:
            continue
        result[key] = {
            "holder_id": holder.get("holder_id"),
            "company_name": holder.get("company_name"),
            "status": holder.get("status"),
            "valid_from": holder.get("valid_from"),
            "valid_to": holder.get("valid_to"),
            "page_present": holder.get("page_present"),
            "download_present": holder.get("download_present"),
            "review_required": holder.get("review_required"),
        }
    return result


def _disagreement_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for item in index.get("disagreements") or []:
        disagreement_id = str(item.get("disagreement_id") or "")
        if not disagreement_id:
            continue
        result[disagreement_id] = {
            "scope": item.get("scope"),
            "type": item.get("type"),
            "company_name": item.get("company_name"),
            "normalized_name": item.get("normalized_name"),
            "holder_id": item.get("holder_id"),
        }
    return result


def _domain_link_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for link in index.get("licence_domains") or []:
        key = "|".join([
            str(link.get("holder_id") or ""),
            str(link.get("domain") or ""),
            str(link.get("host") or ""),
            str(link.get("path") or ""),
        ])
        result[key] = {
            "domain": link.get("domain"),
            "company_name": link.get("company_name"),
            "review_required": bool(link.get("review_required")),
        }
    return result


def compute_iom_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
    prev_current = _current_holder_map(previous)
    new_current = _current_holder_map(current)
    prev_former = _former_holder_map(previous)
    new_former = _former_holder_map(current)
    prev_disagreements = _disagreement_map(previous)
    new_disagreements = _disagreement_map(current)
    prev_links = _domain_link_map(previous)
    new_links = _domain_link_map(current)
    status_changes = []
    for key in sorted(set(prev_current) & set(new_current)):
        before, after = prev_current[key], new_current[key]
        if before["status"] != after["status"]:
            status_changes.append({
                "holder_id": after["holder_id"],
                "company_name": after["company_name"],
                "from": before["status"],
                "to": after["status"],
            })
    disagreements_added = [
        new_disagreements[item_id]
        for item_id in sorted(set(new_disagreements) - set(prev_disagreements))
    ]
    disagreements_removed = [
        prev_disagreements[item_id]
        for item_id in sorted(set(prev_disagreements) - set(new_disagreements))
    ]
    links_added = sorted(set(new_links) - set(prev_links))
    links_removed = sorted(set(prev_links) - set(new_links))
    prev_counts = {
        str(key): int(value)
        for key, value in (previous.get("counts") or {}).items()
        if isinstance(value, (int, float))
    }
    new_counts = {
        str(key): int(value)
        for key, value in (current.get("counts") or {}).items()
        if isinstance(value, (int, float))
    }
    return {
        "has_previous": True,
        "counts_delta": {
            key: new_counts.get(key, 0) - prev_counts.get(key, 0)
            for key in sorted(set(prev_counts) | set(new_counts))
        },
        "current_holders_added": len(set(new_current) - set(prev_current)),
        "current_holders_removed": len(set(prev_current) - set(new_current)),
        "current_holder_status_changes": status_changes[:100],
        "current_holder_status_change_count": len(status_changes),
        "former_holders_added": len(set(new_former) - set(prev_former)),
        "former_holders_removed": len(set(prev_former) - set(new_former)),
        "disagreements_added": disagreements_added[:100],
        "disagreements_added_count": len(disagreements_added),
        "disagreements_removed": disagreements_removed[:100],
        "disagreements_removed_count": len(disagreements_removed),
        "domain_links_added": links_added[:100],
        "domain_links_added_count": len(links_added),
        "domain_links_removed": links_removed[:100],
        "domain_links_removed_count": len(links_removed),
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_iom_register_text(index: Dict[str, Any]) -> str:
    """Render the full IOM index as a readable text file."""
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    lines: List[str] = [
        "Isle of Man Gambling Supervision Commission (GSC) Online Gambling Register",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Current profiles URL: {index.get('register_url', CURRENT_PROFILES_URL)}",
        f"Former holders URL: {index.get('former_holders_url', FORMER_HOLDERS_URL)}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "CURRENT HOLDERS (RECONCILED DOWNLOAD + PROFILES)",
        "",
    ]
    for holder in index.get("licensees") or []:
        lines.append(
            f"{holder.get('holder_id', '')} | {holder.get('company_name', '')} | "
            f"status={holder.get('status', '')} | "
            f"download={'yes' if holder.get('download_present') else 'no'} | "
            f"profile={'yes' if holder.get('profile_present') else 'no'} | "
            f"review={str(bool(holder.get('review_required'))).lower()}"
        )
        if holder.get("download_present"):
            lines.append(
                f"  Download: status={holder.get('download_status_text') or '?'} | "
                f"from={holder.get('download_valid_from') or '?'} | "
                f"type={holder.get('download_licence_type') or '?'}"
            )
        if holder.get("profile_present"):
            lines.append(
                f"  Profile: status={holder.get('profile_status_text') or '?'} | "
                f"from={holder.get('profile_valid_from') or '?'} | "
                f"type={holder.get('profile_licence_type') or '?'}"
            )
            for domain in holder.get("domains") or []:
                lines.append(
                    f"    Domain: {domain.get('raw', '')} "
                    f"[host={domain.get('host', '')} domain={domain.get('domain', '')} "
                    f"path={domain.get('path', '')}]"
                )
        if holder.get("disagreement_types"):
            lines.append(
                "  Disagreements: " + ",".join(holder.get("disagreement_types") or [])
            )
        lines.append("")

    lines.extend(["CURRENT DOWNLOAD ROWS", ""])
    for row in index.get("current_download_licences") or []:
        lines.append(
            f"{row.get('company_name', '')} | {row.get('status_text', '')} | "
            f"from={row.get('valid_from') or '?'} | "
            f"type={row.get('ogra_licence_type', '')}"
        )
    lines.append("")

    lines.extend(["CURRENT PROFILE ROWS", ""])
    for row in index.get("current_profile_licences") or []:
        lines.append(
            f"{row.get('company_name', '')} | {row.get('status_text', '')} | "
            f"from={row.get('valid_from') or '?'} | "
            f"to={row.get('valid_to') or row.get('valid_to_text') or '?'} | "
            f"type={row.get('ogra_licence_type', '')} | "
            f"domains={','.join(row.get('domain_names') or [])}"
        )
    lines.append("")

    lines.extend(["FORMER HOLDERS (RECONCILED PAGE + DOWNLOAD)", ""])
    for holder in index.get("former_holders") or []:
        lines.append(
            f"{holder.get('holder_id', '')} | {holder.get('company_name', '')} | "
            f"status={holder.get('status', '')} | "
            f"from={holder.get('valid_from') or '?'} | "
            f"to={holder.get('valid_to') or '?'} | "
            f"page={'yes' if holder.get('page_present') else 'no'} | "
            f"download={'yes' if holder.get('download_present') else 'no'} | "
            f"review={str(bool(holder.get('review_required'))).lower()}"
        )
        if holder.get("disagreement_types"):
            lines.append(
                "  Disagreements: " + ",".join(holder.get("disagreement_types") or [])
            )
    lines.append("")

    lines.extend(["DOMAINS (OFFICIAL PROFILE EVIDENCE)", ""])
    if not index.get("domains"):
        lines.append("none")
    for domain in index.get("domains") or []:
        lines.append(
            f"{domain.get('domain', '')} | holders={domain.get('holder_count', 0)} | "
            f"multi_holder={str(bool(domain.get('is_multi_holder'))).lower()} | "
            f"review={str(bool(domain.get('review_required'))).lower()}"
        )
    lines.append("")

    lines.extend(["DISAGREEMENTS (REVIEW REQUIRED)", ""])
    if not index.get("disagreements"):
        lines.append("none")
    for item in index.get("disagreements") or []:
        lines.append(
            f"{item.get('scope', '')}:{item.get('type', '')} | "
            f"{item.get('company_name', '')} | holder={item.get('holder_id', '')} | "
            f"pair={item.get('source_pair', '')} | field={item.get('field') or ''}"
        )
        values = item.get("values") or {}
        if values:
            lines.append(
                "  Values: " + json.dumps(values, ensure_ascii=False, sort_keys=True)
            )
        details = item.get("details") or {}
        if details:
            lines.append(
                "  Details: " + json.dumps(details, ensure_ascii=False, sort_keys=True)
            )
    lines.append("")

    warnings = index.get("warnings") or []
    if warnings:
        lines.append("WARNINGS")
        lines.append("; ".join(str(item) for item in warnings))
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Fetching and snapshot persistence
# ---------------------------------------------------------------------------

def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    text = str(value).strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
    except Exception:  # noqa: BLE001
        return None


def _http_get_once(url: str, *, timeout: int) -> Tuple[bytes, Dict[str, str], int]:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*;q=0.8",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read()
            headers: Dict[str, str] = {}
            for name in (
                "Content-Type", "Content-Length", "ETag", "Last-Modified",
            ):
                value = response.headers.get(name)
                if value is not None:
                    headers[name.casefold()] = str(value)
            return payload, headers, int(getattr(response, "status", 200))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:  # noqa: BLE001
            body = b""
        headers = {}
        if exc.headers is not None:
            for key, value in exc.headers.items():
                name = str(key).casefold()
                if name in {
                    "content-type", "content-length", "etag", "last-modified",
                    "retry-after", "cache-control",
                }:
                    headers[name] = str(value)
        if exc.code == 429:
            retry_after = _parse_retry_after(headers.get("retry-after"))
            raise _RateLimited(retry_after) from exc
        return body, headers, int(exc.code)
    except Exception as exc:  # noqa: BLE001
        raise _FetchFailed("fetch_failed") from exc


def _fetch_bytes_with_retries(
    url: str,
    *,
    timeout: int,
    max_retries: int = 5,
    retry_backoff: float = 2.0,
    expect_xlsx: bool = False,
    label: str = "",
) -> Tuple[bytes, Dict[str, str], int]:
    attempts = max(0, int(max_retries))
    for attempt in range(attempts + 1):
        try:
            payload, headers, status = _http_get_once(url, timeout=timeout)
        except _RateLimited as exc:
            if attempt >= attempts:
                raise SourceUnavailable(f"rate_limited:{label}") from exc
            delay = (
                exc.retry_after
                if exc.retry_after is not None
                else min(15.0 * (2 ** attempt), 120.0)
            )
            print(f"iom {label}: rate limited, retrying in {delay:.1f}s", file=sys.stderr)
            time.sleep(delay)
            continue
        except _FetchFailed as exc:
            if attempt >= attempts:
                raise SourceUnavailable(f"fetch_failed:{label}:{exc}") from exc
            time.sleep(min(retry_backoff * (2 ** attempt), 30.0))
            continue
        if status == 429:
            if attempt >= attempts:
                raise SourceUnavailable(f"rate_limited:{label}")
            retry_after = _parse_retry_after(headers.get("retry-after"))
            delay = (
                retry_after
                if retry_after is not None
                else min(15.0 * (2 ** attempt), 120.0)
            )
            time.sleep(delay)
            continue
        if status >= 500:
            if attempt >= attempts:
                raise SourceUnavailable(f"http_{status}:{label}") from exc
            time.sleep(min(retry_backoff * (2 ** attempt), 30.0))
            continue
        if status >= 400:
            raise SourceUnavailable(f"http_{status}:{label}")
        content_type = headers.get("content-type", "").casefold()
        if expect_xlsx:
            if "html" in content_type or not payload.startswith(b"PK\x03\x04"):
                raise SourceUnavailable(f"unexpected_response:{label}")
        else:
            text = payload.decode("utf-8", errors="replace")
            if "just a moment..." in text.casefold():
                raise SourceUnavailable(f"challenge_detected:{label}")
            if content_type and "html" not in content_type:
                raise SourceUnavailable(f"unexpected_content_type:{label}")
        return payload, headers, status
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_iom_payload(
    *,
    source_url: str = CURRENT_PROFILES_URL,
    former_url: str = FORMER_HOLDERS_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch current/former pages and both discovered XLSX downloads."""
    requests_meta: List[Dict[str, Any]] = []
    retrieved_at = _iso(_now_utc())

    def fetch(url: str, *, label: str, expect_xlsx: bool) -> Dict[str, Any]:
        payload, headers, status = _fetch_bytes_with_retries(
            url,
            timeout=timeout,
            max_retries=max_retries,
            expect_xlsx=expect_xlsx,
            label=label,
        )
        sha = _sha256_bytes(payload)
        requests_meta.append({
            "label": label,
            "url": url,
            "status": "ok",
            "http_status": status,
            "sha256": sha,
            "byte_length": len(payload),
        })
        return {
            "url": url,
            "payload": payload,
            "sha256": sha,
            "byte_length": len(payload),
            "content_type": headers.get("content-type"),
            "etag": headers.get("etag"),
            "last_modified": headers.get("last-modified"),
            "http_status": status,
        }

    current_page = fetch(
        source_url, label="page:current_profiles", expect_xlsx=False
    )
    if request_delay > 0:
        time.sleep(request_delay)
    current_html = current_page["payload"].decode("utf-8", errors="replace")
    current_link = discover_iom_download_link(
        current_html, "current", page_url=source_url
    )
    if not current_link:
        raise SourceUnavailable("download_link_missing:current")
    current_download = fetch(
        current_link["url"], label="download:current", expect_xlsx=True
    )
    if request_delay > 0:
        time.sleep(request_delay)
    former_page = fetch(
        former_url, label="page:former_holders", expect_xlsx=False
    )
    former_html = former_page["payload"].decode("utf-8", errors="replace")
    former_link = discover_iom_download_link(
        former_html, "former", page_url=former_url
    )
    if not former_link:
        raise SourceUnavailable("download_link_missing:former")
    if request_delay > 0:
        time.sleep(request_delay)
    former_download = fetch(
        former_link["url"], label="download:former", expect_xlsx=True
    )
    return {
        "source_url": source_url,
        "former_url": former_url,
        "retrieved_at": retrieved_at,
        "pages": {
            "current_profiles": {
                "url": source_url,
                "html": current_html,
                "sha256": current_page["sha256"],
                "byte_length": current_page["byte_length"],
                "content_type": current_page["content_type"],
                "etag": current_page["etag"],
                "last_modified": current_page["last_modified"],
                "http_status": current_page["http_status"],
            },
            "former_holders": {
                "url": former_url,
                "html": former_html,
                "sha256": former_page["sha256"],
                "byte_length": former_page["byte_length"],
                "content_type": former_page["content_type"],
                "etag": former_page["etag"],
                "last_modified": former_page["last_modified"],
                "http_status": former_page["http_status"],
            },
        },
        "downloads": {
            "current": {
                "url": current_link["url"],
                "filename": current_link["filename"],
                "bytes": current_download["payload"],
                "sha256": current_download["sha256"],
                "byte_length": current_download["byte_length"],
                "content_type": current_download["content_type"],
                "etag": current_download["etag"],
                "last_modified": current_download["last_modified"],
                "http_status": current_download["http_status"],
            },
            "former": {
                "url": former_link["url"],
                "filename": former_link["filename"],
                "bytes": former_download["payload"],
                "sha256": former_download["sha256"],
                "byte_length": former_download["byte_length"],
                "content_type": former_download["content_type"],
                "etag": former_download["etag"],
                "last_modified": former_download["last_modified"],
                "http_status": former_download["http_status"],
            },
        },
        "requests": requests_meta,
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(text, encoding="utf-8")
    os.replace(temp_path, path)


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_bytes(payload)
    os.replace(temp_path, path)


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(
        path,
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n",
    )


def _load_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _append_run_log(root: Path, record: Dict[str, Any]) -> None:
    try:
        root.mkdir(parents=True, exist_ok=True)
        with (root / "runs.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def _record_failure(root: Path, run_id: str, payload: Dict[str, Any]) -> None:
    try:
        _atomic_write_json(root / "failed" / f"{run_id}.json", payload)
    except OSError:
        pass


def _write_raw_artifacts(staging_dir: Path, raw_payload: Dict[str, Any]) -> None:
    raw_dir = staging_dir / "raw"
    pages_dir = raw_dir / "pages"
    downloads_dir = raw_dir / "downloads"
    pages_dir.mkdir(parents=True, exist_ok=True)
    downloads_dir.mkdir(parents=True, exist_ok=True)
    pages_meta: Dict[str, Any] = {}
    raw_pages = raw_payload.get("pages") if isinstance(raw_payload, dict) else {}
    raw_pages = raw_pages if isinstance(raw_pages, dict) else {}
    for kind in ("current_profiles", "former_holders"):
        entry = raw_pages.get(kind)
        if not isinstance(entry, dict):
            continue
        html_text = _decode_bytes(entry.get("html"))
        (pages_dir / f"{kind}.html").write_text(html_text, encoding="utf-8")
        pages_meta[kind] = {
            key: value for key, value in entry.items() if key != "html"
        }
        pages_meta[kind]["file"] = f"pages/{kind}.html"
    _atomic_write_json(raw_dir / "pages.json", pages_meta)
    downloads_meta: Dict[str, Any] = {}
    raw_downloads = (
        raw_payload.get("downloads") if isinstance(raw_payload, dict) else {}
    )
    raw_downloads = raw_downloads if isinstance(raw_downloads, dict) else {}
    for key in ("current", "former"):
        entry = raw_downloads.get(key)
        if not isinstance(entry, dict):
            continue
        try:
            payload_bytes = _download_bytes(entry)
        except ValidationError:
            continue
        (downloads_dir / f"{key}.xlsx").write_bytes(payload_bytes)
        downloads_meta[key] = {
            key_name: value
            for key_name, value in entry.items()
            if key_name not in {"bytes", "content", "base64", "content_base64", "path"}
        }
        downloads_meta[key]["file"] = f"downloads/{key}.xlsx"
    _atomic_write_json(raw_dir / "downloads.json", downloads_meta)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_iom_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = CURRENT_PROFILES_URL,
    former_url: str = FORMER_HOLDERS_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a full IOM register snapshot."""
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    retrieved_dt = _now_utc(now)
    retrieved_at = _iso(retrieved_dt)
    latest_path = root / "latest.json"
    previous_manifest = _load_json(latest_path)
    timestamp = retrieved_dt.strftime("%Y%m%dT%H%M%SZ")
    fetch_mode = "live"
    raw_payload: Any = None
    try:
        if payload is not None:
            fetch_mode = "payload"
            raw_payload = payload
        elif fetcher is not None:
            fetch_mode = "fetcher"
            raw_payload = fetcher()
        else:
            fetch_mode = "live"
            raw_payload = fetch_iom_payload(
                source_url=source_url,
                former_url=former_url,
                timeout=timeout,
                request_delay=request_delay,
                max_retries=max_retries,
            )
        if not isinstance(raw_payload, dict):
            raise SourceUnavailable("empty_registry_payload")
    except Exception as exc:
        run_id = timestamp + "-fetch-failed"
        reason = str(exc) or type(exc).__name__
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": SOURCE_ID,
            "source_code": SOURCE_CODE,
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "source_url": source_url,
            "status": "failed",
            "reason": reason,
            "parser_version": PARSER_VERSION,
            "previous_snapshot": (previous_manifest or {}).get("snapshot_id"),
        }
        _record_failure(root, run_id, failure)
        _append_run_log(root, {
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "status": "failed",
            "reason": reason,
        })
        if isinstance(exc, SourceUnavailable):
            raise
        raise SourceUnavailable(reason) from exc

    try:
        source = parse_iom_source_payload(raw_payload, now=retrieved_dt)
    except Exception as exc:
        run_id = timestamp + "-parse-failed"
        reason = str(exc) or type(exc).__name__
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": SOURCE_ID,
            "source_code": SOURCE_CODE,
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "source_url": source_url,
            "parser_version": PARSER_VERSION,
            "status": "failed",
            "reason": reason,
            "previous_snapshot": (previous_manifest or {}).get("snapshot_id"),
        }
        _record_failure(root, run_id, failure)
        _append_run_log(root, {
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "status": "failed",
            "reason": reason,
        })
        if isinstance(exc, (ValidationError, SourceUnavailable)):
            raise
        raise ValidationError(reason) from exc

    content_hash, component_hashes = compute_iom_content_hash(source)
    run_id = timestamp + "-" + content_hash[:8]
    previous_index_path: Optional[Path] = None
    if previous_manifest:
        prev_files = previous_manifest.get("files")
        if isinstance(prev_files, dict):
            prev_index_rel = prev_files.get("index_json")
            if prev_index_rel:
                previous_index_path = root / str(prev_index_rel)
    previous_snapshot_is_published = (
        (root / "snapshots").is_dir()
        and previous_index_path is not None
        and previous_index_path.is_file()
    )
    if (
        previous_manifest
        and previous_manifest.get("content_hash") == content_hash
        and previous_manifest.get("parser_version") == PARSER_VERSION
        and previous_manifest.get("status", "published") == "published"
        and previous_snapshot_is_published
    ):
        updated = dict(previous_manifest)
        updated["last_observed_at"] = retrieved_at
        updated["last_run_id"] = run_id
        updated["observation_count"] = int(
            previous_manifest.get("observation_count") or 1
        ) + 1
        _atomic_write_json(latest_path, updated)
        _append_run_log(root, {
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "status": "unchanged",
            "content_hash": content_hash,
            "snapshot_id": updated.get("snapshot_id"),
            "observation_count": updated["observation_count"],
        })
        return {
            "status": "unchanged",
            "run_id": run_id,
            "snapshot_id": updated.get("snapshot_id"),
            "snapshot_ref": updated.get("snapshot_ref"),
            "content_hash": content_hash,
            "component_hashes": component_hashes,
            "parser_version": PARSER_VERSION,
            "retrieved_at": retrieved_at,
            "last_observed_at": retrieved_at,
            "observation_count": updated["observation_count"],
            "counts": updated.get("counts") or {},
        }

    previous_index: Optional[Dict[str, Any]] = None
    if previous_index_path is not None:
        previous_index = _load_json(previous_index_path)
    try:
        index = build_iom_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        index["former_holders_url"] = former_url
        validation_warnings = validate_iom_register(
            index, previous_index, max_drop_ratio=max_drop_ratio
        )
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": SOURCE_ID,
            "source_code": SOURCE_CODE,
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "source_url": source_url,
            "content_hash": content_hash,
            "content_hash_algorithm": "sha256",
            "component_hashes": component_hashes,
            "parser_version": PARSER_VERSION,
            "status": "failed",
            "reason": reason,
            "previous_snapshot": (previous_manifest or {}).get("snapshot_id"),
        }
        _record_failure(root, run_id, failure)
        _append_run_log(root, {
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "status": "failed",
            "reason": reason,
            "content_hash": content_hash,
        })
        if isinstance(exc, (ValidationError, SourceUnavailable)):
            raise
        raise ValidationError(reason) from exc

    index["warnings"] = sorted(
        set(index.get("warnings") or []) | set(validation_warnings or [])
    )
    changes = compute_iom_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/iom_register.json"
    txt_rel = f"{snapshot_ref}/iom_register.txt"
    manifest_rel = f"{snapshot_ref}/manifest.json"
    raw_rel = f"{snapshot_ref}/raw" if keep_raw else None
    first_published_at = (
        (previous_manifest or {}).get("first_published_at") or retrieved_at
        if changes.get("has_previous")
        else retrieved_at
    )
    source_documents = index.get("documents") or {}
    source_urls = sorted({
        value
        for value in [
            source_url,
            former_url,
            *[
                meta.get("url")
                for meta in source_documents.values()
                if isinstance(meta, dict) and meta.get("url")
            ],
        ]
        if value
    })
    manifest: Dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": source_url,
        "register_url": source_url,
        "former_holders_url": former_url,
        "source_urls": source_urls,
        "source_documents": source_documents,
        "run_id": run_id,
        "snapshot_id": snapshot_id,
        "snapshot_ref": snapshot_ref,
        "retrieved_at": retrieved_at,
        "first_published_at": first_published_at,
        "last_observed_at": retrieved_at,
        "observation_count": 1,
        "content_hash": content_hash,
        "content_hash_algorithm": "sha256",
        "component_hashes": component_hashes,
        "parser_version": PARSER_VERSION,
        "fetch_mode": fetch_mode,
        "status": "published",
        "previous_snapshot": (previous_manifest or {}).get("snapshot_id"),
        "files": {
            "index_json": index_rel,
            "index_txt": txt_rel,
            "manifest": manifest_rel,
            "raw_dir": raw_rel,
        },
        "counts": index.get("counts") or {},
        "changes": changes,
        "warnings": index.get("warnings") or [],
    }
    index["snapshot"] = {
        "run_id": run_id,
        "snapshot_id": snapshot_id,
        "retrieved_at": retrieved_at,
        "content_hash": content_hash,
        "content_hash_algorithm": "sha256",
        "parser_version": PARSER_VERSION,
    }
    staging_dir = root / ".staging" / run_id
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    snapshot_dir = snapshots_dir / snapshot_id
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(staging_dir / "iom_register.json", index)
        _atomic_write_text(
            staging_dir / "iom_register.txt",
            render_iom_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "iom_register.json")
        if (
            not staged_index
            or len(staged_index.get("licensees") or [])
            != len(index.get("licensees") or [])
            or len(staged_index.get("former_holders") or [])
            != len(index.get("former_holders") or [])
            or len(staged_index.get("disagreements") or [])
            != len(index.get("disagreements") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "iom_register.txt").read_text(encoding="utf-8")
        if not staged_text.strip():
            raise ValidationError("staged_artifact_verification_failed:text")
        shutil.move(str(staging_dir), str(snapshot_dir))
        _atomic_write_json(latest_path, manifest)
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": SOURCE_ID,
            "source_code": SOURCE_CODE,
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "source_url": source_url,
            "content_hash": content_hash,
            "content_hash_algorithm": "sha256",
            "parser_version": PARSER_VERSION,
            "status": "failed",
            "reason": reason,
            "previous_snapshot": (previous_manifest or {}).get("snapshot_id"),
        }
        _record_failure(root, run_id, failure)
        _append_run_log(root, {
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "status": "failed",
            "reason": reason,
            "content_hash": content_hash,
        })
        if isinstance(exc, ValidationError):
            raise
        raise ValidationError(reason) from exc
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        try:
            staging_dir.parent.rmdir()
        except OSError:
            pass

    _append_run_log(root, {
        "run_id": run_id,
        "retrieved_at": retrieved_at,
        "status": "published",
        "content_hash": content_hash,
        "snapshot_id": snapshot_id,
        "snapshot_ref": snapshot_ref,
        "counts": manifest["counts"],
    })
    return {
        "status": "published",
        "run_id": run_id,
        "snapshot_id": snapshot_id,
        "snapshot_ref": snapshot_ref,
        "content_hash": content_hash,
        "component_hashes": component_hashes,
        "parser_version": PARSER_VERSION,
        "retrieved_at": retrieved_at,
        "last_observed_at": retrieved_at,
        "observation_count": 1,
        "counts": manifest["counts"],
        "changes": changes,
        "files": {
            "index_json": str(root / manifest["files"]["index_json"]),
            "index_txt": str(root / manifest["files"]["index_txt"]),
            "manifest": str(root / manifest["files"]["manifest"]),
            "latest": str(latest_path),
        },
        "warnings": manifest["warnings"],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Scrape the Isle of Man current register download, profiles, "
            "former holders page/download and emit a dated comparison snapshot."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/iom)",
    )
    parser.add_argument("--source-url", default=CURRENT_PROFILES_URL)
    parser.add_argument("--former-url", default=FORMER_HOLDERS_URL)
    parser.add_argument(
        "--payload-path",
        default=None,
        help="Use a saved JSON payload instead of live fetching",
    )
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--request-delay", type=float, default=DEFAULT_REQUEST_DELAY)
    parser.add_argument("--max-retries", type=int, default=5)
    parser.add_argument(
        "--max-drop-ratio",
        type=float,
        default=DEFAULT_MAX_DROP_RATIO,
        help="Fail if a key count drops by more than this ratio vs the previous snapshot",
    )
    parser.add_argument(
        "--keep-raw",
        action="store_true",
        help="Store downloaded HTML pages and XLSX files inside the snapshot",
    )
    parser.add_argument(
        "--no-bunny",
        action="store_true",
        help="Do not upload the generated snapshot to Bunny Storage",
    )
    args = parser.parse_args(argv)
    payload = None
    if args.payload_path:
        try:
            payload = json.loads(
                Path(args.payload_path).read_text(encoding="utf-8")
            )
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({
                "status": "failed",
                "reason": f"invalid_payload_path:{type(exc).__name__}",
            }, indent=2), file=sys.stderr)
            return 1
    try:
        summary = refresh_iom_register(
            output_root=Path(args.output_root),
            source_url=args.source_url,
            former_url=args.former_url,
            payload=payload,
            timeout=args.timeout,
            request_delay=args.request_delay,
            max_retries=args.max_retries,
            max_drop_ratio=args.max_drop_ratio,
            keep_raw=args.keep_raw,
        )
    except (SourceUnavailable, ValidationError) as exc:
        print(json.dumps({"status": "failed", "reason": str(exc)}, indent=2), file=sys.stderr)
        return 1
    if not getattr(args, "no_bunny", False):
        try:
            storage = upload_paths(
                [args.output_root], key_root=PROJECT_ROOT, collect_results=False
            )
            if storage.get("status") != "skipped":
                summary["bunny_storage"] = storage
        except Exception as exc:  # noqa: BLE001 - upload must not fail the command
            summary["bunny_storage"] = {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            }
    print(json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
