"""Kahnawà:ke Gaming Commission (KGC) full-register scraper and local index.

Follows ``igaming-licence-sources.md`` for the Kahnawà:ke (KH) direction:

* Read the official KGC Interactive Gaming permit-holder page and preserve the
  published licence categories (IGL, CPA, KPL, CSPA, LDSA), the sole IGL holder
  stated in the narrative, the CSPA table and every CPA operator/URL row.
  Rows with blank URLs are preserved and URLs keep both the raw display text
  and the link ``href``; empty-text anchors are ignored.
* Read the Identified Unlicensed URLs page and the land-based licensee page as
  supplemental official evidence. Land-based facility websites are not treated
  as certified interactive gaming domains.
* Read the official Logo Certificate Program page (informational; there is no
  separate structured certificate lookup endpoint on that page).
* Read every WordPress post through the public REST API and classify notices,
  including permit suspensions, terminations, revocations, reinstatements,
  issuances and unlicensed/fraud alerts. All posts are fetched regardless of
  category because some permit notices are miscategorised.
* Check notices for changes to current permits. Notices are matched
  conservatively by exact normalised holder/facility name or certified domain.
  Conflicts with the stale register page are flagged for review and never
  override the published register status (``register_status_overridden`` is
  always ``false``).
* Stage and validate every run before publishing; failures leave the previous
  published snapshot intact.
* Keep run ID, source URLs, UTC retrieval time, content hash, parser version and
  snapshot reference in a manifest. Repeated identical canonical reads update
  the last-observation time without creating duplicate snapshots.

Outputs under ``data/regulatory/kahnawake/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/kahnawake_register.json``
    Full joined register and notice index.
``snapshots/<snapshot_id>/kahnawake_register.txt``
    Human-readable full listing.
``snapshots/<snapshot_id>/manifest.json``
    Per-snapshot manifest copy.
``failed/<run_id>.json``
    Validation/parse/fetch failures (previous snapshot stays published).
``runs.jsonl``
    Append-only run log.

The scraper uses only the Python standard library (no lxml or PDF dependency).
"""
from __future__ import annotations

from Intelligence.bunny_storage import PROJECT_ROOT, upload_paths

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

INDEX_SCHEMA = "kahnawake_register/1"
MANIFEST_SCHEMA = "kahnawake_refresh_manifest/1"
PARSER_VERSION = "kahnawake_register_parser/1"
SOURCE_ID = "kahnawake_kgc"
SOURCE_CODE = "KH"
SOURCE_NAME = "Kahnawà:ke Gaming Commission (KGC)"
JURISDICTION = "Kahnawà:ke (Mohawk Territory)"
PERMIT_HOLDERS_URL = "https://gamingcommission.ca/interactive-gaming/permit-holders/"
UNLICENSED_URLS_URL = "https://gamingcommission.ca/interactive-gaming/unlicensed-urls/"
LAND_BASED_LICENSEES_URL = "https://gamingcommission.ca/land-based-gaming/licensees/"
LOGO_CERTIFICATE_PROGRAM_URL = "https://gamingcommission.ca/interactive-gaming/logo-certificate-program/"
WP_API_BASE = "https://gamingcommission.ca/wp-json/wp/v2"
DISCOVERY_URLS = {
    "permit_holders": PERMIT_HOLDERS_URL,
    "unlicensed_urls": UNLICENSED_URLS_URL,
    "land_based_licensees": LAND_BASED_LICENSEES_URL,
    "logo_certificate_program": LOGO_CERTIFICATE_PROGRAM_URL,
}
PAGE_KINDS = (
    "permit_holders",
    "unlicensed_urls",
    "land_based_licensees",
    "logo_certificate_program",
)
REQUIRED_PAGE_KINDS = ("permit_holders",)
OPTIONAL_PAGE_KINDS = ("unlicensed_urls", "land_based_licensees", "logo_certificate_program")
PAGE_WORDPRESS_SLUGS = {
    "permit_holders": "permit-holders",
    "unlicensed_urls": "unlicensed-urls",
    "land_based_licensees": "licensees",
    "logo_certificate_program": "logo-certificate-program",
}
# A browser-like User-Agent is required by the official host. A default urllib
# User-Agent receives HTTP 403, while this public-register reader UA succeeds.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/kahnawake")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
WP_PER_PAGE = 100

NOTICE_TYPES = (
    "permit_action",
    "unlicensed_alert",
    "summary_report",
    "appointment",
    "regulatory_update",
    "announcement",
)
PERMIT_SCOPES = ("interactive", "land_based", "key_person", "multiple", "unknown")
PERMIT_ACTIONS = (
    "suspension",
    "voluntary_suspension",
    "termination",
    "voluntary_termination",
    "revocation",
    "reinstatement",
    "invalidation",
    "declared_dormant",
    "temporary_closure_approved",
    "issuance",
    "refusal",
    "reopened",
    "name_change",
)
RESTRICTIVE_PERMIT_ACTIONS = {
    "suspension",
    "voluntary_suspension",
    "termination",
    "voluntary_termination",
    "revocation",
    "invalidation",
    "declared_dormant",
    "temporary_closure_approved",
}
PERMIT_ACTION_STATUS = {
    "suspension": "suspended",
    "voluntary_suspension": "suspended",
    "termination": "terminated",
    "voluntary_termination": "terminated",
    "revocation": "revoked",
    "reinstatement": "reinstated",
    "invalidation": "invalidated",
    "declared_dormant": "dormant",
    "temporary_closure_approved": "temporary_closure",
    "issuance": "issued",
    "refusal": "refused",
    "reopened": "reopened",
    "name_change": "name_changed",
}
_DROP_CHECK_KEYS = (
    "licence_categories",
    "igl_holders",
    "cspa_holders",
    "cpa_rows",
    "cpa_licensees",
    "licensees",
    "certified_urls",
    "certified_domains",
    "land_based_licensees",
    "land_based_licences",
    "unlicensed_urls",
    "notices",
)


class SourceUnavailable(RuntimeError):
    """Raised when KGC source pages or WordPress API cannot be fetched."""


class ValidationError(RuntimeError):
    """Raised when a staged snapshot fails parsing or pre-publish validation."""


class _RateLimited(Exception):
    def __init__(self, retry_after: Optional[float] = None):
        super().__init__("rate_limited")
        self.retry_after = retry_after


class _FetchFailed(Exception):
    pass


def _now_utc(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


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


def _normalize_party_name(value: Any) -> str:
    text = str(value or "")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold()
    text = re.sub(r"&", " and ", text)
    text = re.sub(r"[^0-9a-z]+", " ", text)
    return _clean_text(text)


def _holder_id(category: str, normalized_name: str) -> str:
    digest = hashlib.sha256(
        f"{category.casefold()}:{normalized_name}".encode("utf-8")
    ).hexdigest()[:12]
    return f"{category.casefold()}-{digest}"


_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_MONTH_PATTERN = (
    r"(?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)"
)
_DATE_EXPR = (
    rf"(?:{_MONTH_PATTERN}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_PATTERN},?\s+\d{{4}})"
)
_MONTH_DAY_RE = re.compile(
    rf"\b({_MONTH_PATTERN})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b",
    re.I,
)
_DAY_MONTH_RE = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_PATTERN})\.?,?\s+(\d{{4}})\b",
    re.I,
)
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")


def _parse_date_text(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    iso_match = _ISO_DATE_RE.search(text)
    if iso_match:
        try:
            return date(
                int(iso_match.group(1)),
                int(iso_match.group(2)),
                int(iso_match.group(3)),
            ).isoformat()
        except ValueError:
            return None
    match = _MONTH_DAY_RE.search(text)
    if match:
        month = _MONTHS.get(match.group(1).casefold().rstrip("."))
        if month:
            try:
                return date(int(match.group(3)), month, int(match.group(2))).isoformat()
            except ValueError:
                return None
    match = _DAY_MONTH_RE.search(text)
    if match:
        month = _MONTHS.get(match.group(2).casefold().rstrip("."))
        if month:
            try:
                return date(int(match.group(3)), month, int(match.group(1))).isoformat()
            except ValueError:
                return None
    return None


def _parse_optional_date(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    return _parse_date_text(text)


def _normalize_url_fields(
    raw_value: Any,
    *,
    href_value: Any = None,
) -> Optional[Dict[str, Any]]:
    """Normalise a published URL while preserving the raw display and href.

    ``display_url`` is the visible cell/anchor text; ``href`` is the link
    target. ``domain`` is the ``www.``-stripped matching host. Paths, locale
    paths and queries are retained.
    """
    display_text = _clean_text(raw_value)
    href_text = _clean_text(href_value) if href_value is not None else ""
    candidate = href_text or display_text
    if not candidate:
        return None
    if "://" not in candidate:
        candidate = "http://" + candidate
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname or ""
        path = parsed.path or ""
        scheme = parsed.scheme or ""
        query = parsed.query or ""
        port = parsed.port
    except ValueError:
        return None
    host = hostname.lower().rstrip(".")
    if host and any(ord(ch) > 127 for ch in host):
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    if not host:
        return None
    domain = host[4:] if host.startswith("www.") else host
    netloc = host
    if parsed.username:
        userinfo = parsed.username
        if parsed.password:
            userinfo += ":" + parsed.password
        netloc = userinfo + "@" + netloc
    if port is not None:
        netloc += f":{port}"
    normalized = urlunsplit((scheme, netloc, path, query, ""))
    return {
        "display_url": display_text or None,
        "href": href_text or None,
        "normalized_url": normalized,
        "scheme": scheme,
        "host": host,
        "domain": domain,
        "path": path,
        "query": query,
    }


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

    def __init__(self, tag: str, attrs: Optional[Dict[str, str]] = None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: List[Any] = []

    def classes(self) -> List[str]:
        return str(self.attrs.get("class") or "").split()

    def get(self, name: str, default: str = "") -> str:
        value = self.attrs.get(name)
        return str(value) if value is not None else default


class _HtmlTreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode("document")
        self.stack: List[_HtmlNode] = [self.root]

    def handle_starttag(
        self, tag: str, attrs: Sequence[Tuple[str, Optional[str]]]
    ):
        node = _HtmlNode(
            tag.lower(),
            {key.lower(): (value if value is not None else "") for key, value in attrs},
        )
        self.stack[-1].children.append(node)
        if node.tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: Sequence[Tuple[str, Optional[str]]]
    ):
        node = _HtmlNode(
            tag.lower(),
            {key.lower(): (value if value is not None else "") for key, value in attrs},
        )
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str):
        lowered = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == lowered:
                del self.stack[index:]
                return

    def handle_data(self, data: str):
        if data:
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
    class_contains: Optional[str] = None,
    id_value: Optional[str] = None,
) -> List[_HtmlNode]:
    result: List[_HtmlNode] = []
    for item in _iter_nodes(node):
        if tag and item.tag != tag:
            continue
        if class_contains and class_contains not in item.classes():
            continue
        if id_value is not None and item.get("id") != id_value:
            continue
        result.append(item)
    return result


def _find_first(
    node: _HtmlNode,
    tag: Optional[str] = None,
    *,
    class_contains: Optional[str] = None,
    id_value: Optional[str] = None,
) -> Optional[_HtmlNode]:
    for item in _iter_nodes(node):
        if tag and item.tag != tag:
            continue
        if class_contains and class_contains not in item.classes():
            continue
        if id_value is not None and item.get("id") != id_value:
            continue
        return item
    return None


def _node_text(node: Any) -> str:
    parts: List[str] = []

    def walk(item: Any):
        if isinstance(item, str):
            parts.append(item)
            return
        if item.tag in {"script", "style", "noscript"}:
            return
        if item.tag == "br":
            parts.append(" ")
            return
        for child in item.children:
            walk(child)

    if isinstance(node, _HtmlNode):
        walk(node)
    else:
        parts.append(str(node or ""))
    return _clean_text("".join(parts))


def _node_lines(node: Any) -> List[str]:
    chunks: List[str] = []

    def walk(item: Any):
        if isinstance(item, str):
            chunks.append(item)
            return
        if item.tag in {"script", "style", "noscript"}:
            return
        if item.tag == "br":
            chunks.append("\n")
            return
        block = item.tag in _BLOCK_TAGS
        if block:
            chunks.append("\n")
        for child in item.children:
            walk(child)
        if block:
            chunks.append("\n")

    if isinstance(node, _HtmlNode):
        walk(node)
    lines = []
    for line in "".join(chunks).splitlines():
        cleaned = re.sub(r"[ \t\r\f\v\u00a0]+", " ", line).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def _node_plain_text(node: Any) -> str:
    return "\n".join(_node_lines(node))


def _table_rows(table: _HtmlNode) -> Tuple[List[str], List[List[_HtmlNode]]]:
    headers: List[str] = []
    rows: List[List[_HtmlNode]] = []

    def collect_rows(node: _HtmlNode) -> List[_HtmlNode]:
        found: List[_HtmlNode] = []
        for child in node.children:
            if not isinstance(child, _HtmlNode):
                continue
            if child.tag == "table":
                continue
            if child.tag == "tr":
                found.append(child)
                continue
            found.extend(collect_rows(child))
        return found

    for tr in collect_rows(table):
        cells = [
            child
            for child in tr.children
            if isinstance(child, _HtmlNode) and child.tag in {"th", "td"}
        ]
        if not cells:
            continue
        if all(cell.tag == "th" for cell in cells):
            if not headers:
                headers = [_node_text(cell) for cell in cells]
            continue
        rows.append(cells)
    return headers, rows


def _main_scope(root: _HtmlNode) -> _HtmlNode:
    return _find_first(root, "main") or _find_first(root, "article") or root


def _first_heading(scope: _HtmlNode) -> str:
    heading = _find_first(scope, "h1")
    return _node_text(heading) if heading else ""


def _paragraph_texts(scope: _HtmlNode) -> List[str]:
    texts: List[str] = []
    for paragraph in _find_all(scope, "p"):
        text = _node_plain_text(paragraph)
        if text:
            texts.append(text)
    return texts


# ---------------------------------------------------------------------------
# HTML page parsers
# ---------------------------------------------------------------------------

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}


def _parse_licence_categories(scope: _HtmlNode) -> List[Dict[str, Any]]:
    categories: List[Dict[str, Any]] = []
    for li in _find_all(scope, "li"):
        raw_text = _node_text(li)
        if not raw_text:
            continue
        match = re.match(
            r"^(.*?)\(\s*[“\"']?([A-Z]{2,6})[”\"']?\s*\)\s*:?\s*(.*)$",
            raw_text,
        )
        if not match:
            continue
        name = _clean_text(match.group(1)).strip(" :-–—-")
        code = match.group(2).strip()
        description = _clean_text(match.group(3))
        if not name or not code:
            continue
        categories.append({
            "code": code,
            "name": name,
            "description": description,
            "raw_text": raw_text,
        })
    # Keep only unique codes in published order.
    unique: List[Dict[str, Any]] = []
    seen = set()
    for item in categories:
        if item["code"] in seen:
            continue
        seen.add(item["code"])
        unique.append(item)
    return unique


def parse_permit_holders_page(html: Any) -> Dict[str, Any]:
    root = _parse_html(html)
    scope = _main_scope(root)
    title = _first_heading(scope)
    if not title:
        raise ValidationError("missing_title:permit_holders")
    paragraphs = _paragraph_texts(scope)

    intro_text = ""
    stated_count: Optional[int] = None
    for paragraph in paragraphs:
        normalized = _clean_text(paragraph)
        if not intro_text and re.search(r"\btypes?\s+of\s+licen[cs]es?\b", normalized, re.I):
            intro_text = normalized
            count_match = re.search(
                r"\b(one|two|three|four|five|six|seven|eight|nine|ten|\d+)\s+types?\s+of\s+licen[cs]es?",
                normalized,
                re.I,
            )
            if count_match:
                raw_count = count_match.group(1).casefold()
                if raw_count.isdigit():
                    stated_count = int(raw_count)
                else:
                    stated_count = _NUMBER_WORDS.get(raw_count)

    statement = ""
    source_updated_text = ""
    source_updated_date: Optional[str] = None
    for paragraph in paragraphs:
        normalized = _clean_text(paragraph)
        if re.search(r"\bUpdated\s+" + _DATE_EXPR, normalized, re.I):
            statement = normalized
            date_match = re.search(r"\bUpdated\s+(" + _DATE_EXPR + r")", normalized, re.I)
            if date_match:
                source_updated_text = _clean_text(date_match.group(1))
                source_updated_date = _parse_date_text(source_updated_text)
            break
    if not source_updated_date:
        for paragraph in paragraphs:
            normalized = _clean_text(paragraph)
            match = re.search(r"\bUpdated\s+(" + _DATE_EXPR + r")", normalized, re.I)
            if match:
                source_updated_text = _clean_text(match.group(1))
                source_updated_date = _parse_date_text(source_updated_text)
                statement = statement or normalized
                break

    categories = _parse_licence_categories(scope)
    if not categories:
        raise ValidationError("empty_licence_categories:permit_holders")
    warnings: List[str] = []
    if (
        stated_count is not None
        and stated_count != len(categories)
    ):
        warnings.append(
            f"licence_category_count_mismatch:stated={stated_count}:listed={len(categories)}"
        )
    if not source_updated_date:
        warnings.append("missing_source_updated_date:permit_holders")
    elif not source_updated_text:
        source_updated_text = source_updated_date

    category_names = {item["code"]: item["name"] for item in categories}
    igl_holders: List[Dict[str, Any]] = []
    igl_description = ""
    for item in categories:
        if item["code"] == "IGL":
            igl_description = item["raw_text"]
            break
    igl_match = re.search(
        r"Since\s+1999,\s*(.+?)\s+has held the sole IGL",
        igl_description,
        re.I,
    )
    if not igl_match:
        igl_match = re.search(
            r"([A-Z][A-Za-z0-9 .,&'\-]+?)\s+has held the sole IGL",
            igl_description,
        )
    if igl_match:
        holder_name = _clean_text(igl_match.group(1)).strip(" .,")
        normalized = _normalize_party_name(holder_name)
        if holder_name and normalized:
            igl_holders.append({
                "holder_id": _holder_id("IGL", normalized),
                "operator_name": holder_name,
                "operator_name_normalized": normalized,
                "licence_category": "IGL",
                "licence_category_name": category_names.get(
                    "IGL", "Interactive Gaming Licence"
                ),
                "permit_status": "listed",
                "source_basis": "licence_category_description",
                "raw_evidence": _clean_text(igl_description),
            })
    if not igl_holders:
        warnings.append("igl_holder_not_found:permit_holders")

    cspa_table: Optional[Tuple[List[str], List[List[_HtmlNode]]]] = None
    cpa_table: Optional[Tuple[List[str], List[List[_HtmlNode]]]] = None
    for table in _find_all(scope, "table"):
        headers, rows = _table_rows(table)
        header_text = " ".join(headers).casefold()
        if "casino software provider" in header_text:
            cspa_table = (headers, rows)
        elif "operator" in header_text and "url" in header_text:
            cpa_table = (headers, rows)
            continue
    if cspa_table is None:
        raise ValidationError("missing_table:cspa")
    if cpa_table is None:
        raise ValidationError("missing_table:cpa")

    cspa_holders: List[Dict[str, Any]] = []
    for row_index, cells in enumerate(cspa_table[1], 1):
        name = _node_text(cells[0]) if cells else ""
        if not name:
            # Empty spacer rows are not permit holders.
            continue
        normalized = _normalize_party_name(name)
        if not normalized:
            continue
        cspa_holders.append({
            "row_index": row_index,
            "holder_id": _holder_id("CSPA", normalized),
            "operator_name": name,
            "operator_name_normalized": normalized,
            "licence_category": "CSPA",
            "licence_category_name": category_names.get(
                "CSPA", "Casino Software Provider Authorization"
            ),
            "permit_status": "listed",
            "source_basis": "cspa_table",
        })
    if not cspa_holders:
        raise ValidationError("empty_table:cspa")

    cpa_rows: List[Dict[str, Any]] = []
    for row_index, cells in enumerate(cpa_table[1], 1):
        operator_name = _node_text(cells[0]) if cells else ""
        if not operator_name:
            raise ValidationError(f"empty_operator:cpa:{row_index}")
        normalized_operator = _normalize_party_name(operator_name)
        if not normalized_operator:
            raise ValidationError(f"empty_operator_normalized:cpa:{row_index}")
        url_node = cells[1] if len(cells) > 1 else None
        display_text = _node_text(url_node) if url_node is not None else ""
        anchors = (
            [
                anchor
                for anchor in _find_all(url_node, "a")
                if _clean_text(anchor.get("href"))
            ]
            if url_node is not None
            else []
        )
        nonempty_anchors = [anchor for anchor in anchors if _node_text(anchor)]
        chosen = nonempty_anchors[0] if nonempty_anchors else None
        ignored_empty_anchors = [
            _clean_text(anchor.get("href"))
            for anchor in anchors
            if not _node_text(anchor) and _clean_text(anchor.get("href"))
        ]
        href = _clean_text(chosen.get("href")) if chosen is not None else ""
        anchor_text = _node_text(chosen) if chosen is not None else ""
        raw_display = display_text or anchor_text
        parsed_url = None
        if href or raw_display:
            parsed_url = _normalize_url_fields(
                raw_display or href,
                href_value=href,
            )
            if parsed_url is None:
                warnings.append(
                    f"invalid_url:cpa:{row_index}:{operator_name}"
                )
        row: Dict[str, Any] = {
            "row_index": row_index,
            "holder_id": _holder_id("CPA", normalized_operator),
            "operator_name": operator_name,
            "operator_name_normalized": normalized_operator,
            "licence_category": "CPA",
            "licence_category_name": category_names.get(
                "CPA", "Client Provider Authorization"
            ),
            "display_url": raw_display or None,
            "href": href or None,
            "normalized_url": parsed_url["normalized_url"] if parsed_url else None,
            "scheme": parsed_url["scheme"] if parsed_url else None,
            "host": parsed_url["host"] if parsed_url else None,
            "domain": parsed_url["domain"] if parsed_url else None,
            "path": parsed_url["path"] if parsed_url else None,
            "query": parsed_url["query"] if parsed_url else None,
            "ignored_empty_anchors": ignored_empty_anchors,
        }
        cpa_rows.append(row)
    if not cpa_rows:
        raise ValidationError("empty_table:cpa")

    return {
        "present": True,
        "title": title,
        "intro_text": intro_text,
        "statement": statement,
        "stated_licence_category_count": stated_count,
        "source_updated_text": source_updated_text,
        "source_updated_date": source_updated_date,
        "licence_categories": categories,
        "igl_holders": igl_holders,
        "cspa_holders": cspa_holders,
        "cpa_rows": cpa_rows,
        "warnings": sorted(set(warnings)),
    }


def parse_unlicensed_urls_page(html: Any) -> Dict[str, Any]:
    root = _parse_html(html)
    scope = _main_scope(root)
    title = _first_heading(scope)
    if not title:
        raise ValidationError("missing_title:unlicensed_urls")
    intro_text = " ".join(_paragraph_texts(scope))
    table_found = None
    for table in _find_all(scope, "table"):
        headers, rows = _table_rows(table)
        header_text = " ".join(headers).casefold()
        if "url" in header_text and "date" in header_text:
            table_found = (headers, rows)
            break
    if table_found is None:
        raise ValidationError("missing_table:unlicensed_urls")
    rows_parsed: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for row_index, cells in enumerate(table_found[1], 1):
        raw_url = _node_text(cells[0]) if cells else ""
        raw_date = _node_text(cells[1]) if len(cells) > 1 else ""
        if not raw_url and not raw_date:
            continue
        if not raw_url:
            raise ValidationError(f"empty_url:unlicensed_urls:{row_index}")
        if not raw_date:
            raise ValidationError(f"empty_notice_date:unlicensed_urls:{row_index}")
        parsed_url = _normalize_url_fields(raw_url)
        if parsed_url is None:
            raise ValidationError(f"invalid_url:unlicensed_urls:{row_index}")
        notice_date = _parse_date_text(raw_date)
        if not notice_date:
            warnings.append(
                f"invalid_notice_date:unlicensed_urls:{row_index}:{raw_date}"
            )
        rows_parsed.append({
            "row_index": row_index,
            "url": raw_url,
            "normalized_url": parsed_url["normalized_url"],
            "scheme": parsed_url["scheme"],
            "host": parsed_url["host"],
            "domain": parsed_url["domain"],
            "path": parsed_url["path"],
            "query": parsed_url["query"],
            "notice_date_text": raw_date,
            "notice_date": notice_date,
        })
    if not rows_parsed:
        raise ValidationError("empty_table:unlicensed_urls")
    return {
        "present": True,
        "title": title,
        "intro_text": intro_text,
        "rows": rows_parsed,
        "warnings": sorted(set(warnings)),
    }


def _parse_land_based_header(header: str) -> List[Dict[str, str]]:
    licences: List[Dict[str, str]] = []
    pattern = re.compile(r"([^()/]+?)\s*\(([^()]*licen[cs]e[^()]*)\)", re.I)
    for match in pattern.finditer(header):
        name = _clean_text(match.group(1)).strip(" /-–—:")
        label = _clean_text(match.group(2))
        if not name or not label:
            continue
        lowered = label.casefold()
        codes: List[str] = []
        labels: List[str] = []
        if "poker room" in lowered:
            codes.append("poker_room")
            labels.append("Poker Room")
        if "electronic gaming device" in lowered or re.search(r"\begd\b", lowered):
            codes.append("electronic_gaming_device")
            labels.append("Electronic Gaming Device")
        if not codes:
            codes.append("other")
            labels.append(label)
        for code, type_label in zip(codes, labels):
            licences.append({
                "name": name,
                "licence_label": label,
                "licence_type": code,
                "licence_type_label": type_label,
            })
    return licences


def _paragraph_header_text(paragraph: _HtmlNode) -> str:
    parts: List[str] = []
    for child in paragraph.children:
        if isinstance(child, _HtmlNode):
            if child.tag == "br":
                break
            parts.append(_node_text(child))
        else:
            parts.append(str(child or ""))
    return _clean_text(" ".join(parts))


def parse_land_based_licensees_page(html: Any) -> Dict[str, Any]:
    root = _parse_html(html)
    scope = _main_scope(root)
    title = _first_heading(scope)
    if not title:
        raise ValidationError("missing_title:land_based_licensees")
    paragraphs = _paragraph_texts(scope)
    intro = " ".join(
        text
        for text in paragraphs
        if not re.search(r"\([^()]*licen[cs]ee?\)", text, re.I)
        and re.search(r"licen[cs]e|authorized|regulated|Commission", text, re.I)
    )
    facilities: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for paragraph in _find_all(scope, "p"):
        raw_text = _node_text(paragraph)
        if not re.search(r"\([^()]*licen[cs]ee?\)", raw_text, re.I):
            continue
        header = _paragraph_header_text(paragraph)
        licences = _parse_land_based_header(header)
        if not licences:
            warnings.append("unparsed_land_based_licence_header")
            continue
        lines = _node_lines(paragraph)
        header_line_index = 0
        for idx, line in enumerate(lines):
            if licences[0]["name"] in line and "licensee" in line.casefold():
                header_line_index = idx
                break
        contact_start = len(lines)
        for idx in range(header_line_index + 1, len(lines)):
            if re.match(r"^(?:Telephone|Tel|Phone|Email|E-mail|Website|www\.|https?://)", lines[idx], re.I):
                contact_start = idx
                break
        address_lines = [
            line for line in lines[header_line_index + 1:contact_start] if line
        ]
        contact_lines = lines[contact_start:]

        anchors = _find_all(paragraph, "a")
        phone_links: List[Dict[str, Any]] = []
        email_links: List[Dict[str, Any]] = []
        websites: List[Dict[str, Any]] = []
        for anchor in anchors:
            href = _clean_text(anchor.get("href"))
            display = _node_text(anchor)
            if not href:
                continue
            lowered = href.casefold()
            if lowered.startswith("tel:"):
                phone_links.append({
                    "display": display or None,
                    "href": href,
                    "number": unquote(href[4:]),
                })
            elif lowered.startswith("mailto:"):
                address = display or unquote(href[7:].split("?", 1)[0])
                email_links.append({
                    "display": display or None,
                    "href": href,
                    "address": address,
                })
            elif lowered.startswith("http://") or lowered.startswith("https://"):
                parsed = _normalize_url_fields(display or href, href_value=href)
                if parsed is not None:
                    host = parsed["host"]
                    if host == "gamingcommission.ca" or host.endswith(".gamingcommission.ca"):
                        continue
                    websites.append(parsed)

        text_for_contacts = " ".join(contact_lines)
        telephone_numbers: List[str] = []
        for link in phone_links:
            display = _clean_text(link.get("display"))
            if display and display not in telephone_numbers:
                telephone_numbers.append(display)
        if not telephone_numbers:
            # Fallback: extract phone-like strings from the contact block.
            for match in re.finditer(r"(?:\+?1[\s.-]*)?\(?\d{3}\)?[\s.-]*\d{3}[\s.-]*\d{4}", text_for_contacts):
                number = _clean_text(match.group(0))
                if number and number not in telephone_numbers:
                    telephone_numbers.append(number)
        email_addresses: List[str] = []
        for match in re.finditer(
            r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
            raw_text,
        ):
            address = match.group(0)
            if address not in email_addresses:
                email_addresses.append(address)

        unique_names: List[str] = []
        for licence in licences:
            if licence["name"] not in unique_names:
                unique_names.append(licence["name"])
        facility_name = " / ".join(unique_names)
        facility: Dict[str, Any] = {
            "facility_index": len(facilities) + 1,
            "facility_name": facility_name,
            "licences": licences,
            "address_lines": address_lines,
            "address": _clean_text(" ".join(address_lines)) or None,
            "contact_lines": contact_lines,
            "telephone_numbers": telephone_numbers,
            "telephone_links": phone_links,
            "email_addresses": email_addresses,
            "email_links": email_links,
            "websites": websites,
            "website_domains": sorted({w["domain"] for w in websites if w.get("domain")}),
            "raw_text": _node_plain_text(paragraph),
        }
        facilities.append(facility)
    if not facilities:
        raise ValidationError("empty_table:land_based_licensees")
    return {
        "present": True,
        "title": title,
        "intro_text": _clean_text(intro),
        "licensees": facilities,
        "warnings": sorted(set(warnings)),
    }


def parse_logo_certificate_program_page(html: Any) -> Dict[str, Any]:
    root = _parse_html(html)
    scope = _main_scope(root)
    title = _first_heading(scope)
    if not title:
        raise ValidationError("missing_title:logo_certificate_program")
    paragraphs = _paragraph_texts(scope)
    effective_text = ""
    effective_date: Optional[str] = None
    for paragraph in paragraphs:
        match = re.search(r"\bEffective\s+(" + _DATE_EXPR + r")", paragraph, re.I)
        if match:
            effective_text = _clean_text(match.group(1))
            effective_date = _parse_date_text(effective_text)
            break
    images: List[str] = []
    for image in _find_all(scope, "img"):
        src = _clean_text(image.get("src"))
        if not src:
            continue
        resolved = urljoin(LOGO_CERTIFICATE_PROGRAM_URL, src)
        if resolved not in images:
            images.append(resolved)
    links: List[Dict[str, str]] = []
    for anchor in _find_all(scope, "a"):
        href = _clean_text(anchor.get("href"))
        if not href:
            continue
        resolved = urljoin(LOGO_CERTIFICATE_PROGRAM_URL, href)
        links.append({
            "href": href,
            "resolved_url": resolved,
            "text": _node_text(anchor),
        })
    warnings: List[str] = []
    if not effective_date:
        warnings.append("missing_effective_date:logo_certificate_program")
    return {
        "present": True,
        "title": title,
        "effective_date_text": effective_text or None,
        "effective_date": effective_date,
        "paragraphs": paragraphs,
        "images": images,
        "links": links,
        "certificate_lookup_endpoint": None,
        "note": (
            "The Logo Certificate Program page describes the logo-linked "
            "Certificate of Good Standing flow and shows a screenshot; it does "
            "not publish a structured list or direct domain lookup endpoint."
        ),
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# WordPress notices
# ---------------------------------------------------------------------------

def _render_field(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("rendered", "raw", "value"):
            if value.get(key) is not None:
                return str(value.get(key) or "")
        return ""
    return str(value or "")


def _extract_links_from_tree(
    root: _HtmlNode,
    *,
    base_url: str,
) -> List[Dict[str, str]]:
    links: List[Dict[str, str]] = []
    for anchor in _find_all(root, "a"):
        href = _clean_text(anchor.get("href"))
        if not href:
            continue
        resolved = urljoin(base_url, href)
        lowered = href.casefold()
        parsed = urlsplit(resolved)
        path = (parsed.path or "").casefold()
        if lowered.startswith("mailto:"):
            kind = "email"
        elif lowered.startswith("tel:"):
            kind = "telephone"
        elif path.endswith(".pdf") or "wp-content/uploads" in path and ".pdf" in path:
            kind = "pdf"
        elif (parsed.hostname or "").casefold() in {
            "gamingcommission.ca", "www.gamingcommission.ca",
            "certificates.gamingcommission.ca",
        }:
            kind = "official"
        else:
            kind = "external"
        links.append({
            "href": href,
            "resolved_url": resolved,
            "text": _node_text(anchor),
            "kind": kind,
        })
    return links


def _normalize_extracted_domain(value: str) -> str:
    candidate = _clean_text(value).strip(".,;:()[]{}<>\"'")
    if not candidate:
        return ""
    if candidate.casefold().startswith("www."):
        candidate = candidate[4:]
    try:
        if "://" in candidate:
            host = (urlsplit(candidate).hostname or "").casefold().rstrip(".")
        else:
            host = urlsplit("http://" + candidate).hostname or ""
    except ValueError:
        return ""
    host = host.casefold().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        return ""
    if host == "gamingcommission.ca" or host.endswith(".gamingcommission.ca"):
        return ""
    if host in {"localhost"} or host.endswith(".localhost"):
        return ""
    labels = host.split(".")
    if any(not label or len(label) > 63 for label in labels):
        return ""
    if not re.fullmatch(r"[a-z0-9-]+", labels[-1] or ""):
        return ""
    if len(labels[-1]) < 2:
        return ""
    return host


def _extract_referenced_domains(
    text: str,
    links: Sequence[Dict[str, str]],
) -> List[str]:
    domains: set = set()
    for link in links:
        href = link.get("resolved_url") or link.get("href") or ""
        if href.casefold().startswith(("mailto:", "tel:")):
            continue
        parsed = urlsplit(href)
        if (parsed.hostname or "").casefold() in {
            "gamingcommission.ca", "www.gamingcommission.ca",
            "certificates.gamingcommission.ca",
        }:
            continue
        domain = _normalize_extracted_domain(parsed.hostname or "")
        if domain:
            domains.add(domain)
    cleaned = re.sub(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b", " ", text or "")
    for match in re.finditer(
        r"(?:https?://|www\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}",
        cleaned,
        re.I,
    ):
        raw = match.group(0).rstrip(".,;:")
        domain = _normalize_extracted_domain(raw)
        if domain:
            domains.add(domain)
    return sorted(domains)


def _extract_effective_date(
    title: str,
    body_text: str,
) -> Tuple[Optional[str], Optional[str], bool]:
    search_text = _clean_text(body_text)
    effective_immediately = bool(
        re.search(r"\beffective\s+immediately\b", search_text, re.I)
    )
    patterns = [
        r"\beffective\b(?:\s+date)?\s*(?:is|was|:|of)?\s*(?:at\s+[^.]{0,100}?\bon\s+)?(?:the\s+)?(" + _DATE_EXPR + r")",
        r"(" + _DATE_EXPR + r")\s*\(\s*(?:the\s+)?[“\"']?effective\s+date",
        r"\beffective\s+(?:as\s+of\s+)?(?:on\s+)?(" + _DATE_EXPR + r")",
    ]
    for pattern in patterns:
        match = re.search(pattern, search_text, re.I)
        if not match:
            continue
        raw_date = _clean_text(match.group(1))
        parsed = _parse_date_text(raw_date)
        if parsed:
            return parsed, raw_date, effective_immediately
    # Fallback: "effective 7 December, 2016" etc. after removing newlines was
    # already handled by _clean_text; search in title too for effective dates.
    match = re.search(
        r"\beffective[^.]{0,100}?(" + _DATE_EXPR + r")",
        _clean_text(f"{title}. {search_text}"),
        re.I,
    )
    if match:
        raw_date = _clean_text(match.group(1))
        parsed = _parse_date_text(raw_date)
        if parsed:
            return parsed, raw_date, effective_immediately
    return None, None, effective_immediately


def _classify_permit_action(title: str, body_text: str) -> Optional[Dict[str, Any]]:
    title_clean = _clean_text(title)
    title_lower = title_clean.casefold()
    body_clean = _clean_text(body_text)
    body_lower = body_clean.casefold()

    interactive_title = bool(re.search(
        r"client provider authorization|authorizations voluntarily terminated|"
        r"interjurisdictional authorization",
        title_lower,
    ))
    land_title = bool(re.search(
        r"poker room|poker room licen[cs]e|electronic gaming device|\begd\b|"
        r"land[\s-]based|vip poker|snake.?s poker|magic palace|playground poker|"
        r"river run poker|stardust poker|platinum poker|poker palace",
        title_lower,
    ))
    action_phrase = bool(re.search(
        r"\b(?:suspension|suspended|revocation|revoked|termination|"
        r"terminated|voluntarily\s+terminat\w*|voluntary\s+termination|"
        r"voluntary\s+suspension|reinstated|reinstatement|invalidated|"
        r"invalidation|declared\s+dormant|temporary\s+closure|"
        r"licen[cs]e\s+issued|licen[cs]e\s+suspended|licen[cs]e\s+reinstated|"
        r"licen[cs]e\s+invalidated|receives?\s+licen[cs]e|"
        r"receives?\s+licen[cs]e\s+for|refuse\s+permit|"
        r"reopens?|name\s+change|voluntarily\s+terminates?)\b",
        title_lower,
    ))
    if not action_phrase:
        return None
    if interactive_title:
        scope = "interactive"
    elif land_title:
        scope = "land_based"
    elif "decision to refuse permit" in title_lower or "key person" in title_lower:
        scope = "key_person"
    else:
        # Application/expressions-of-interest notices are not permit actions.
        if "application" in title_lower or "expressions of interest" in title_lower:
            return None
        # Fallback without footer prose: use explicit licence target mentioned
        # in the title or first paragraph, but never the generic "About" footer.
        body_lead = body_lower.split("about kahnaw", 1)[0]
        if re.search(r"client provider authorization|authorizations voluntarily terminated", body_lead):
            scope = "interactive"
        elif re.search(r"poker room|electronic gaming device|\begd\b|land[\s-]based", body_lead):
            scope = "land_based"
        else:
            return None

    # Determine the action from the title first. The notice body often quotes
    # show-cause or reinstatement conditions ("should not be revoked", "unless
    # reinstated") that must not override the action announced in the title.
    action = ""
    if re.search(r"\bdeclared\s+dormant\b", title_lower):
        action = "declared_dormant"
    elif re.search(r"\btemporary\s+closure\b", title_lower):
        action = "temporary_closure_approved"
    elif re.search(r"\binvalidation\b|\binvalidated\b", title_lower):
        action = "invalidation"
    elif re.search(r"\bvoluntary\s+suspension\b|\bvoluntarily\s+suspended\b", title_lower):
        action = "voluntary_suspension"
    elif re.search(
        r"\bvoluntary\s+termination\b|\bvoluntarily\s+terminat\w*\b|"
        r"\bvoluntarily\s+terminates?\b|\bauthorizations\s+voluntarily\s+terminated\b",
        title_lower,
    ):
        action = "voluntary_termination"
    elif re.search(r"\breinstatement\b|\breinstated\b", title_lower):
        action = "reinstatement"
    elif re.search(r"\brefuse\s+permit\b|\bdecision\s+to\s+refuse\b", title_lower):
        action = "refusal"
    elif re.search(r"\breopens?\b|\breopened\b", title_lower):
        action = "reopened"
    elif re.search(r"\bname\s+change\b", title_lower):
        action = "name_change"
    elif re.search(
        r"\b(?:licen[cs]e\s+issued|licen[cs]e\s+for\s+egd|"
        r"licen[cs]e\s+for\s+poker|receives?\s+licen[cs]e|"
        r"granted\s+a\s+poker\s+room\s+licen[cs]e|"
        r"issued\s+an?\s+(?:operator.?s\s+)?licen[cs]e)\b",
        title_lower,
    ):
        action = "issuance"
    elif re.search(r"\brevocation\b|\brevoked\b", title_lower):
        action = "revocation"
    elif re.search(r"\btermination\b|\bterminated\b", title_lower):
        action = "termination"
    elif re.search(r"\bsuspension\b|\bsuspended\b", title_lower):
        action = "suspension"
    if not action:
        return None
    return {"permit_action": action, "permit_scope": scope}


def _extract_referenced_entity_names(title: str) -> List[str]:
    title_clean = _clean_text(title)
    names: List[str] = []
    patterns = [
        r"^(.+?)\s+[–—-]\s+(?:voluntary\s+)?(?:suspension|termination|revocation|reinstatement|invalidation|suspension and show cause)",
        r"^(?:termination|revocation|suspension)\s+of\s+client\s+provider\s+authorization\s+[–—-]\s*(.+)$",
        r"^(.+?)\s+(?:termination|revocation|voluntary\s+termination|voluntary\s+suspension|suspension)\s+of\s+client\s+provider\s+authorization",
        r"^(.+?)\s*:\s*(?:immediate\s+suspension|egd\s+licen[cs]e\s+invalidated)",
        r"^([A-Z][A-Za-z0-9’'.,&()\- ]+?)\s+(?:poker\s+room\s+licen[cs]e|egd\s+licen[cs]e)\s+(?:issued|suspended|invalidated|reinstated)",
        r"^(.+?)\s+(?:receives?|approved\s+for)\s+(?:licen[cs]e|temporary\s+closure)",
        r"^(.+?)\s+declared\s+dormant$",
        r"^(.+?)\s+voluntarily\s+terminates\b",
    ]
    for pattern in patterns:
        match = re.match(pattern, title_clean, re.I)
        if not match:
            continue
        candidate = _clean_text(match.group(1)).strip(" :-–—-")
        if candidate and candidate.casefold() not in {
            "authorizations voluntarily terminated",
            "decision to refuse permit",
        }:
            names.append(candidate)
        break
    return names


def parse_kahnawake_notice(
    post: Dict[str, Any],
    *,
    categories_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
    tags_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
    source_url: str = WP_API_BASE + "/posts",
) -> Dict[str, Any]:
    if not isinstance(post, dict):
        raise ValidationError("invalid_post")
    wordpress_id = post.get("id")
    try:
        wordpress_id_int = int(wordpress_id)
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid_post:id") from exc
    title_html = _render_field(post.get("title"))
    content_html = _render_field(post.get("content"))
    title = _node_text(_parse_html(title_html))
    if not title:
        raise ValidationError(f"empty_notice_title:{wordpress_id_int}")
    content_tree = _parse_html(content_html)
    body_text = _node_plain_text(content_tree)
    if not body_text:
        # Some posts may have plain text content outside tags.
        body_text = _node_text(content_tree)
    if not body_text:
        raise ValidationError(f"empty_notice_body:{wordpress_id_int}")
    link = _clean_text(post.get("link"))
    if not link:
        link = _clean_text(_render_field(post.get("guid")))
    if not link:
        raise ValidationError(f"empty_notice_link:{wordpress_id_int}")
    published_at = _clean_text(post.get("date_gmt") or post.get("date"))
    published_at_local = _clean_text(post.get("date"))
    modified_at = _clean_text(post.get("modified_gmt") or post.get("modified"))
    modified_at_local = _clean_text(post.get("modified"))
    if not published_at:
        raise ValidationError(f"empty_notice_date:{wordpress_id_int}")
    published_date = published_at[:10]
    categories = sorted({
        int(value) for value in (post.get("categories") or [])
        if str(value).lstrip("-").isdigit()
    })
    tags = sorted({
        int(value) for value in (post.get("tags") or [])
        if str(value).lstrip("-").isdigit()
    })
    categories_by_id = categories_by_id or {}
    tags_by_id = tags_by_id or {}
    category_names = [
        categories_by_id[cid]["name"]
        for cid in categories
        if cid in categories_by_id and categories_by_id[cid].get("name")
    ]
    tag_names = [
        tags_by_id[tid]["name"]
        for tid in tags
        if tid in tags_by_id and tags_by_id[tid].get("name")
    ]
    links = _extract_links_from_tree(content_tree, base_url=link)
    pdf_links = sorted({
        item["resolved_url"] for item in links if item["kind"] == "pdf"
    })
    referenced_domains = _extract_referenced_domains(body_text, links)
    title_lower = title.casefold()
    body_lower = body_text.casefold()
    combined_lower = title_lower + "\n" + body_lower

    notice_type = "announcement"
    permit_action = None
    permit_scope = None
    if re.search(
        r"dispute\s+resolution\s+summary|player\s+self[-\s]limitation\s+and\s+self[-\s]exclusion\s+summary",
        title_lower,
    ):
        notice_type = "summary_report"
    elif re.search(
        r"appointment\s+of\s+(?:a\s+)?commissioner|appointment\s+of\s+new\s+commissioners|appoints?\s+(?:new\s+)?chairperson|"
        r"new\s+chairperson\s+appointed|re[-\s]?appointment\s+of\s+commissioner|"
        r"commission\s+appoints\s+new\s+commissioner",
        title_lower,
    ):
        notice_type = "appointment"
    else:
        action_info = _classify_permit_action(title, body_text)
        if action_info:
            notice_type = "permit_action"
            permit_action = action_info["permit_action"]
            permit_scope = action_info["permit_scope"]
        elif re.search(
            r"\bunlicensed\b|\bnot\s+licensed\b|\bunauthori[sz]ed\b|"
            r"\bfalsely\s+(?:claiming|representing)\b|\bfalse\s+facebook\s+advertisements\b|"
            r"\bfraudulent\b|\bfraud\s+alert\b|\bnot\s+now\s+and\s+have\s+never\s+been\s+licensed\b|"
            r"\bfalsely\s+claiming\s+to\s+be\s+licensed\b",
            combined_lower,
        ):
            notice_type = "unlicensed_alert"
        elif re.search(
            r"\bregulations?\b|\bfees?\b|\bapplications?\b|\bform\s+format\b|"
            r"\bconsultation\b|\breopening\b|\bclosing\b|\braffle\b|"
            r"\bself[-\s]exclusion\b|\baml(?:/ctf)?\b|\binterjurisdictional\b|"
            r"\bmaximum\s+number\b|\badded\s+to\s+list\b|\bregulatory\s+environment\b|"
            r"\bnot\s+accepting\s+applications\b|\bmagic\s+palace\s+update\b|"
            r"\bwolinak\s+casino\b|\bchase\s+the\s+ace\b|\bexpressions\s+of\s+interest\b",
            title_lower,
        ):
            notice_type = "regulatory_update"

    effective_date, effective_date_text, effective_immediately = (
        _extract_effective_date(title, body_text)
        if notice_type == "permit_action"
        else (None, None, False)
    )
    referenced_entity_names = (
        _extract_referenced_entity_names(title)
        if notice_type == "permit_action" or _extract_referenced_entity_names(title)
        else []
    )
    return {
        "notice_id": f"wp-post-{wordpress_id_int}",
        "wordpress_id": wordpress_id_int,
        "title": title,
        "slug": _clean_text(post.get("slug")),
        "link": link,
        "published_at": published_at,
        "published_at_local": published_at_local or None,
        "published_date": published_date,
        "modified_at": modified_at or None,
        "modified_at_local": modified_at_local or None,
        "categories": categories,
        "category_names": category_names,
        "tags": tags,
        "tag_names": tag_names,
        "body_text": body_text,
        "body_html": content_html,
        "links": links,
        "pdf_links": pdf_links,
        "referenced_domains": referenced_domains,
        "referenced_entity_names": referenced_entity_names,
        "notice_type": notice_type,
        "permit_action": permit_action,
        "permit_scope": permit_scope,
        "effective_date": effective_date,
        "effective_date_text": effective_date_text,
        "effective_immediately": effective_immediately,
        "source_url": source_url,
    }


# ---------------------------------------------------------------------------
# Source payload parsing and canonical hashing
# ---------------------------------------------------------------------------

def _normalize_wp_item(item: Any, kind: str) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    if kind == "post":
        return item
    item_id = item.get("id")
    if item_id is None:
        return None
    title = _render_field(item.get("title"))
    result: Dict[str, Any] = {
        "id": int(item_id) if str(item_id).isdigit() else item_id,
        "slug": _clean_text(item.get("slug")),
        "link": _clean_text(item.get("link")),
        "title": _node_text(_parse_html(title)) if title else "",
    }
    for key in ("name", "count", "date", "modified"):
        if key in item:
            if key == "name":
                result["name"] = _clean_text(item.get(key))
            elif key == "count":
                try:
                    result["count"] = int(item.get(key) or 0)
                except (TypeError, ValueError):
                    result["count"] = 0
            else:
                result[key] = _clean_text(item.get(key)) or None
    return result


def _extract_payload_collection(
    payload: Dict[str, Any],
    key: str,
    *,
    wordpress: Dict[str, Any],
) -> List[Any]:
    value = payload.get(key)
    if value is None:
        value = wordpress.get(key)
        if value is None and key.startswith("wp_"):
            value = wordpress.get(key[3:])
    if value is None:
        return []
    if isinstance(value, dict):
        for nested_key in ("items", "posts", "categories", "tags", "pages"):
            if isinstance(value.get(nested_key), list):
                value = value[nested_key]
                break
    return list(value) if isinstance(value, list) else []


def _page_html_and_meta(
    kind: str,
    entry: Any,
    *,
    default_url: str,
) -> Tuple[str, Dict[str, Any]]:
    url = default_url
    sha256 = ""
    byte_length: Optional[int] = None
    if isinstance(entry, (str, bytes, bytearray)):
        html_text = _decode_bytes(entry)
    elif isinstance(entry, dict):
        html_value = None
        for key in ("html", "content", "page_html", "text", "body"):
            if entry.get(key) is not None:
                html_value = entry.get(key)
                break
        if html_value is None:
            raise ValidationError(f"missing_page_html:{kind}")
        html_text = _decode_bytes(html_value)
        url = _clean_text(entry.get("url")) or default_url
        sha256 = _clean_text(entry.get("sha256")).lower()
        if entry.get("byte_length") is not None:
            try:
                byte_length = int(entry.get("byte_length"))
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"invalid_byte_length:{kind}") from exc
    else:
        raise ValidationError(f"invalid_page_entry:{kind}")
    if not _clean_text(html_text):
        raise ValidationError(f"empty_page_html:{kind}")
    if _is_challenge_page(html_text):
        raise ValidationError(f"challenge_page:{kind}")
    raw_bytes = html_text.encode("utf-8")
    if not sha256:
        sha256 = _sha256_bytes(raw_bytes)
    if byte_length is None:
        byte_length = len(raw_bytes)
    return html_text, {
        "kind": kind,
        "url": url,
        "sha256": sha256,
        "byte_length": byte_length,
        "present": True,
    }


def parse_kahnawake_source_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Parse a raw KGC fetch bundle into normalised source components."""
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url = _clean_text(payload.get("source_url")) or PERMIT_HOLDERS_URL
    pages_raw = payload.get("pages")
    if pages_raw is not None and not isinstance(pages_raw, dict):
        raise ValidationError("invalid_payload:pages")
    pages_raw = pages_raw or {}
    wordpress_raw = payload.get("wordpress")
    if wordpress_raw is not None and not isinstance(wordpress_raw, dict):
        raise ValidationError("invalid_payload:wordpress")
    wordpress_raw = wordpress_raw or {}

    warnings: List[str] = []
    parsed_pages: Dict[str, Optional[Dict[str, Any]]] = {}
    documents: Dict[str, Dict[str, Any]] = {}
    page_parsers: Dict[str, Callable[[str], Dict[str, Any]]] = {
        "permit_holders": parse_permit_holders_page,
        "unlicensed_urls": parse_unlicensed_urls_page,
        "land_based_licensees": parse_land_based_licensees_page,
        "logo_certificate_program": parse_logo_certificate_program_page,
    }
    for kind in PAGE_KINDS:
        default_url = source_url if kind == "permit_holders" else DISCOVERY_URLS[kind]
        entry = pages_raw.get(kind)
        if entry is None:
            # Accept convenient top-level fixture aliases.
            alias = f"{kind}_html"
            if payload.get(alias) is not None:
                entry = payload.get(alias)
            else:
                entry = payload.get(kind)
        if entry is None:
            if kind in REQUIRED_PAGE_KINDS:
                raise ValidationError(f"missing_page:{kind}")
            warnings.append(f"optional_page_missing:{kind}")
            documents[kind] = {
                "kind": kind,
                "url": default_url,
                "sha256": None,
                "byte_length": None,
                "present": False,
            }
            parsed_pages[kind] = None
            continue
        html_text, meta = _page_html_and_meta(kind, entry, default_url=default_url)
        parsed = page_parsers[kind](html_text)
        warnings.extend(parsed.pop("warnings", []) or [])
        # Permit page metadata gets source_updated info below; logo gets dates.
        if kind == "permit_holders":
            meta["source_updated_text"] = parsed.get("source_updated_text")
            meta["source_updated_date"] = parsed.get("source_updated_date")
        elif kind == "logo_certificate_program":
            meta["effective_date_text"] = parsed.get("effective_date_text")
            meta["effective_date"] = parsed.get("effective_date")
        documents[kind] = meta
        parsed_pages[kind] = parsed

    # WordPress posts, categories, tags and page metadata.
    wp_posts_raw = _extract_payload_collection(
        payload, "wp_posts", wordpress=wordpress_raw
    )
    if not wp_posts_raw:
        raise ValidationError("missing_posts:wordpress")
    categories_raw = _extract_payload_collection(
        payload, "wp_categories", wordpress=wordpress_raw
    )
    tags_raw = _extract_payload_collection(
        payload, "wp_tags", wordpress=wordpress_raw
    )
    wp_pages_raw = _extract_payload_collection(
        payload, "wp_pages", wordpress=wordpress_raw
    )
    if not categories_raw:
        warnings.append("optional_wordpress_metadata_missing:categories")
    if not tags_raw:
        warnings.append("optional_wordpress_metadata_missing:tags")
    if not wp_pages_raw:
        warnings.append("optional_wordpress_metadata_missing:pages")

    categories: List[Dict[str, Any]] = []
    for item in categories_raw:
        normalized = _normalize_wp_item(item, "category")
        if normalized:
            categories.append(normalized)
    tags: List[Dict[str, Any]] = []
    for item in tags_raw:
        normalized = _normalize_wp_item(item, "tag")
        if normalized:
            tags.append(normalized)
    wp_pages: List[Dict[str, Any]] = []
    for item in wp_pages_raw:
        normalized = _normalize_wp_item(item, "page")
        if normalized:
            wp_pages.append(normalized)
    categories.sort(key=lambda item: (str(type(item.get("id"))), item.get("id") or 0))
    tags.sort(key=lambda item: (str(type(item.get("id"))), item.get("id") or 0))
    wp_pages.sort(key=lambda item: (item.get("slug") or "", str(item.get("id") or "")))
    categories_by_id = {
        int(item["id"]): item for item in categories
        if isinstance(item.get("id"), int) or str(item.get("id")).isdigit()
    }
    tags_by_id = {
        int(item["id"]): item for item in tags
        if isinstance(item.get("id"), int) or str(item.get("id")).isdigit()
    }

    posts_meta = payload.get("wp_posts_meta")
    if not isinstance(posts_meta, dict):
        posts_meta = wordpress_raw.get("posts_meta") if isinstance(wordpress_raw.get("posts_meta"), dict) else {}
    total_pages = posts_meta.get("total_pages") if isinstance(posts_meta, dict) else None
    total_posts = posts_meta.get("total") if isinstance(posts_meta, dict) else None
    try:
        total_pages_int = int(total_pages) if total_pages is not None else None
    except (TypeError, ValueError):
        total_pages_int = None
    try:
        total_posts_int = int(total_posts) if total_posts is not None else None
    except (TypeError, ValueError):
        total_posts_int = None
    if total_posts_int is None:
        total_posts_int = len(wp_posts_raw)
    if total_pages_int is None:
        total_pages_int = 1

    pages_by_slug = {
        str(item.get("slug") or ""): item for item in wp_pages if item.get("slug")
    }
    for kind, slug in PAGE_WORDPRESS_SLUGS.items():
        page_meta = pages_by_slug.get(slug)
        if not page_meta:
            continue
        doc = documents.get(kind)
        if not isinstance(doc, dict):
            continue
        doc["wordpress_page_id"] = page_meta.get("id")
        doc["wordpress_date"] = page_meta.get("date")
        doc["wordpress_modified_at"] = page_meta.get("modified")
        if kind == "permit_holders" and page_meta.get("modified"):
            parsed_permit = parsed_pages.get("permit_holders")
            if isinstance(parsed_permit, dict):
                if (
                    parsed_permit.get("source_updated_date")
                    and _parse_optional_date(page_meta.get("modified"))
                    and str(_parse_optional_date(page_meta.get("modified")))
                    > str(parsed_permit["source_updated_date"])
                ):
                    warnings.append(
                        "register_stated_update_older_than_wordpress_modified:"
                        f"{parsed_permit['source_updated_date']}->{_parse_optional_date(page_meta.get('modified'))}"
                    )

    posts_api_url = (
        _clean_text(posts_meta.get("api_url")) if isinstance(posts_meta, dict) else ""
    ) or (WP_API_BASE + "/posts")
    notices = [
        parse_kahnawake_notice(
            post,
            categories_by_id=categories_by_id,
            tags_by_id=tags_by_id,
            source_url=posts_api_url,
        )
        for post in wp_posts_raw
    ]
    notice_ids = [notice["notice_id"] for notice in notices]
    if len(notice_ids) != len(set(notice_ids)):
        duplicates = [key for key, count in Counter(notice_ids).items() if count > 1]
        raise ValidationError(f"duplicate_notice_id:{','.join(sorted(duplicates))}")
    notices.sort(key=lambda item: item["wordpress_id"])

    wordpress_meta = {
        "api_base": WP_API_BASE,
        "posts_api_url": posts_api_url,
        "categories_api_url": WP_API_BASE + "/categories",
        "tags_api_url": WP_API_BASE + "/tags",
        "pages_api_url": WP_API_BASE + "/pages",
        "total_posts": total_posts_int,
        "total_pages": total_pages_int,
        "fetched_posts": len(notices),
        "categories": categories,
        "tags": tags,
        "pages": wp_pages,
    }
    return {
        "source_url": source_url,
        "pages": documents,
        "permit_holders": parsed_pages.get("permit_holders"),
        "unlicensed_urls": parsed_pages.get("unlicensed_urls"),
        "land_based": parsed_pages.get("land_based_licensees"),
        "logo_certificate_program": parsed_pages.get("logo_certificate_program"),
        "notices": notices,
        "wordpress": wordpress_meta,
        "warnings": sorted(set(warnings)),
    }


def _canonical_notice(notice: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "notice_id": notice.get("notice_id"),
        "wordpress_id": notice.get("wordpress_id"),
        "title": notice.get("title"),
        "slug": notice.get("slug"),
        "link": notice.get("link"),
        "published_at": notice.get("published_at"),
        "modified_at": notice.get("modified_at"),
        "categories": notice.get("categories"),
        "category_names": notice.get("category_names"),
        "tags": notice.get("tags"),
        "tag_names": notice.get("tag_names"),
        "body_text": notice.get("body_text"),
        "links": notice.get("links"),
        "pdf_links": notice.get("pdf_links"),
        "referenced_domains": notice.get("referenced_domains"),
        "notice_type": notice.get("notice_type"),
        "permit_action": notice.get("permit_action"),
        "permit_scope": notice.get("permit_scope"),
        "effective_date": notice.get("effective_date"),
        "effective_date_text": notice.get("effective_date_text"),
        "effective_immediately": notice.get("effective_immediately"),
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("pages") or {}
    permit = source.get("permit_holders")
    if isinstance(permit, dict):
        canonical_permit = {
            "title": permit.get("title"),
            "intro_text": permit.get("intro_text"),
            "statement": permit.get("statement"),
            "stated_licence_category_count": permit.get("stated_licence_category_count"),
            "source_updated_text": permit.get("source_updated_text"),
            "source_updated_date": permit.get("source_updated_date"),
            "licence_categories": permit.get("licence_categories"),
            "igl_holders": permit.get("igl_holders"),
            "cspa_holders": permit.get("cspa_holders"),
            "cpa_rows": permit.get("cpa_rows"),
        }
    else:
        canonical_permit = None
    unlicensed = source.get("unlicensed_urls")
    canonical_unlicensed = (
        {
            "title": unlicensed.get("title"),
            "intro_text": unlicensed.get("intro_text"),
            "rows": unlicensed.get("rows"),
        }
        if isinstance(unlicensed, dict)
        else None
    )
    land_based = source.get("land_based")
    canonical_land_based = (
        {
            "title": land_based.get("title"),
            "intro_text": land_based.get("intro_text"),
            "licensees": land_based.get("licensees"),
        }
        if isinstance(land_based, dict)
        else None
    )
    logo = source.get("logo_certificate_program")
    canonical_logo = (
        {
            "title": logo.get("title"),
            "effective_date_text": logo.get("effective_date_text"),
            "effective_date": logo.get("effective_date"),
            "paragraphs": logo.get("paragraphs"),
            "images": logo.get("images"),
            "links": logo.get("links"),
            "certificate_lookup_endpoint": logo.get("certificate_lookup_endpoint"),
        }
        if isinstance(logo, dict)
        else None
    )
    documents_canonical = {
        kind: {
            "present": bool((documents.get(kind) or {}).get("present")),
            "source_updated_date": (documents.get(kind) or {}).get("source_updated_date"),
            "effective_date": (documents.get(kind) or {}).get("effective_date"),
        }
        for kind in PAGE_KINDS
    }
    notices = [
        _canonical_notice(notice)
        for notice in sorted(
            source.get("notices") or [],
            key=lambda item: (item.get("wordpress_id") or 0, item.get("notice_id") or ""),
        )
    ]
    wordpress = source.get("wordpress") or {}
    wordpress_meta = {
        "total_posts": wordpress.get("total_posts"),
        "total_pages": wordpress.get("total_pages"),
        "fetched_posts": wordpress.get("fetched_posts"),
        "categories": wordpress.get("categories"),
        "tags": wordpress.get("tags"),
        "pages": wordpress.get("pages"),
    }
    return {
        "documents": documents_canonical,
        "permit_holders": canonical_permit,
        "unlicensed_urls": canonical_unlicensed,
        "land_based": canonical_land_based,
        "logo_certificate_program": canonical_logo,
        "notices": notices,
        "wordpress_metadata": wordpress_meta,
    }


def compute_kahnawake_content_hash(
    source: Dict[str, Any],
) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        key: _sha256_json(value) for key, value in bundle.items()
    }
    return _sha256_json(bundle), component_hashes


# ---------------------------------------------------------------------------
# Joined index construction, matching and conflict analysis
# ---------------------------------------------------------------------------

def _name_in_normalized_text(normalized_name: str, normalized_text: str) -> bool:
    if not normalized_name:
        return False
    pattern = r"(?<![a-z0-9])" + re.escape(normalized_name) + r"(?![a-z0-9])"
    return re.search(pattern, normalized_text) is not None


def _notice_summary(notice: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "notice_id": notice.get("notice_id"),
        "wordpress_id": notice.get("wordpress_id"),
        "title": notice.get("title"),
        "published_date": notice.get("published_date"),
        "modified_at": notice.get("modified_at"),
        "notice_type": notice.get("notice_type"),
        "permit_action": notice.get("permit_action"),
        "permit_scope": notice.get("permit_scope"),
        "effective_date": notice.get("effective_date"),
        "effective_date_text": notice.get("effective_date_text"),
        "link": notice.get("link"),
    }


def _notice_action_sort_key(notice: Dict[str, Any]) -> Tuple[str, str, int]:
    return (
        str(notice.get("effective_date") or notice.get("published_date") or ""),
        str(notice.get("published_date") or ""),
        int(notice.get("wordpress_id") or 0),
    )


def _group_cpa_licensees(
    cpa_rows: Sequence[Dict[str, Any]],
    *,
    source_url: str,
) -> List[Dict[str, Any]]:
    grouped: Dict[str, Dict[str, Any]] = {}
    for row in cpa_rows:
        holder_id = str(row["holder_id"])
        holder = grouped.get(holder_id)
        if holder is None:
            holder = {
                "holder_id": holder_id,
                "operator_name": row["operator_name"],
                "operator_name_normalized": row["operator_name_normalized"],
                "operator_name_variants": [row["operator_name"]],
                "licence_category": "CPA",
                "licence_category_name": row["licence_category_name"],
                "permit_status": "listed",
                "source_basis": "cpa_table",
                "source_url": source_url,
                "row_indexes": [],
                "urls": [],
                "domains": [],
            }
            grouped[holder_id] = holder
        else:
            if row["operator_name"] not in holder["operator_name_variants"]:
                holder["operator_name_variants"].append(row["operator_name"])
        holder["row_indexes"].append(row["row_index"])
        holder["urls"].append({
            "row_index": row["row_index"],
            "display_url": row.get("display_url"),
            "href": row.get("href"),
            "normalized_url": row.get("normalized_url"),
            "scheme": row.get("scheme"),
            "host": row.get("host"),
            "domain": row.get("domain"),
            "path": row.get("path"),
            "query": row.get("query"),
            "ignored_empty_anchors": list(row.get("ignored_empty_anchors") or []),
        })
        if row.get("domain") and row["domain"] not in holder["domains"]:
            holder["domains"].append(row["domain"])
    for holder in grouped.values():
        holder["domains"] = sorted(set(holder["domains"]))
    return list(grouped.values())


def _apply_notice_matches(
    notices: List[Dict[str, Any]],
    licensees: List[Dict[str, Any]],
    land_based_licensees: List[Dict[str, Any]],
    unlicensed_urls: List[Dict[str, Any]],
) -> None:
    domain_holder_map: Dict[str, List[Dict[str, Any]]] = {}
    for holder in licensees:
        for domain in holder.get("domains") or []:
            domain_holder_map.setdefault(domain, []).append(holder)
    unlicensed_domain_map: Dict[str, Dict[str, Any]] = {}
    for row in unlicensed_urls:
        domain = row.get("domain")
        if domain:
            unlicensed_domain_map.setdefault(domain, row)

    # Land-based matching names: each published licence name maps to facility.
    land_name_entries: List[Tuple[str, Dict[str, Any]]] = []
    for facility in land_based_licensees:
        seen_names = set()
        for licence in facility.get("licences") or []:
            name = str(licence.get("name") or "")
            normalized = _normalize_party_name(name)
            if normalized and normalized not in seen_names:
                seen_names.add(normalized)
                land_name_entries.append((normalized, facility))

    for notice in notices:
        search_text = _normalize_party_name(
            f"{notice.get('title') or ''} {notice.get('body_text') or ''}"
        )
        referenced_domains = set(notice.get("referenced_domains") or [])
        matched_holders: List[Dict[str, Any]] = []
        for holder in licensees:
            bases: List[str] = []
            if _name_in_normalized_text(
                str(holder.get("operator_name_normalized") or ""), search_text
            ):
                bases.append("name")
            if referenced_domains & set(holder.get("domains") or []):
                bases.append("domain")
            if not bases:
                continue
            matched_holders.append({
                "holder_id": holder.get("holder_id"),
                "operator_name": holder.get("operator_name"),
                "licence_category": holder.get("licence_category"),
                "match_basis": bases,
                "register_permit_status": holder.get("permit_status"),
                "register_status_conflict": False,
                "register_status_overridden": False,
            })
        matched_facilities: List[Dict[str, Any]] = []
        facility_matches: Dict[int, Dict[str, Any]] = {}
        for normalized_name, facility in land_name_entries:
            if not _name_in_normalized_text(normalized_name, search_text):
                continue
            fidx = int(facility.get("facility_index") or 0)
            entry = facility_matches.get(fidx)
            if entry is None:
                entry = {
                    "facility_index": fidx,
                    "facility_name": facility.get("facility_name"),
                    "match_basis": ["name"],
                    "matched_name": normalized_name,
                    "register_permit_status": "listed",
                    "register_status_conflict": False,
                    "register_status_overridden": False,
                }
                facility_matches[fidx] = entry
                matched_facilities.append(entry)
            elif normalized_name not in str(entry.get("matched_name") or ""):
                entry["matched_name"] = f"{entry['matched_name']} | {normalized_name}"
        matched_certified_domains: List[Dict[str, Any]] = []
        for domain in sorted(referenced_domains & set(domain_holder_map)):
            holders = domain_holder_map[domain]
            matched_certified_domains.append({
                "domain": domain,
                "holder_ids": [h.get("holder_id") for h in holders],
                "operator_names": [h.get("operator_name") for h in holders],
            })
        matched_unlicensed_domains = sorted(
            referenced_domains & set(unlicensed_domain_map)
        )
        notice["matched_holders"] = matched_holders
        notice["matched_holder_ids"] = [
            item["holder_id"] for item in matched_holders
        ]
        notice["matched_land_based_facilities"] = matched_facilities
        notice["matched_land_based_facility_indexes"] = [
            item["facility_index"] for item in matched_facilities
        ]
        notice["matched_certified_domains"] = matched_certified_domains
        notice["matched_unlicensed_domains"] = matched_unlicensed_domains
        notice["matched_unlicensed_url_row_indexes"] = sorted({
            int(unlicensed_domain_map[domain].get("row_index") or 0)
            for domain in matched_unlicensed_domains
            if domain in unlicensed_domain_map
        })

    # Determine latest permit action per holder/facility and flag conflicts
    # without ever overriding the published register status.
    holder_actions: Dict[str, List[Dict[str, Any]]] = {}
    facility_actions: Dict[int, List[Dict[str, Any]]] = {}
    for notice in notices:
        if notice.get("notice_type") != "permit_action":
            continue
        scope = notice.get("permit_scope")
        if scope in {"interactive", "unknown", "multiple"}:
            for entry in notice.get("matched_holders") or []:
                holder_actions.setdefault(str(entry.get("holder_id")), []).append(notice)
        if scope in {"land_based", "unknown", "multiple"}:
            for entry in notice.get("matched_land_based_facilities") or []:
                facility_actions.setdefault(
                    int(entry.get("facility_index") or 0), []
                ).append(notice)

    holder_latest_notice: Dict[str, Optional[Dict[str, Any]]] = {}
    holder_conflict: Dict[str, bool] = {}
    for holder in licensees:
        holder_id = str(holder.get("holder_id") or "")
        actions = sorted(holder_actions.get(holder_id, []), key=_notice_action_sort_key)
        permit_notices = sorted(
            [n for n in actions if n.get("notice_type") == "permit_action"],
            key=_notice_action_sort_key,
        )
        latest = actions[-1] if actions else None
        conflict = bool(
            latest
            and latest.get("permit_action") in RESTRICTIVE_PERMIT_ACTIONS
            and holder.get("permit_status") == "listed"
        )
        holder_latest_notice[holder_id] = latest
        holder_conflict[holder_id] = conflict
        holder["permit_notices"] = [
            _notice_summary(item) for item in permit_notices
        ]
        holder["matched_notice_ids"] = sorted({
            str(entry.get("notice_id"))
            for notice in notices
            for entry in (notice.get("matched_holders") or [])
            if entry.get("holder_id") == holder_id
        })
        holder["latest_permit_notice"] = _notice_summary(latest) if latest else None
        holder["effective_status_from_notices"] = (
            PERMIT_ACTION_STATUS.get(str(latest.get("permit_action") or ""))
            if latest else None
        )
        holder["permit_status_conflict"] = conflict
        holder["review_required"] = conflict
        holder["register_status_overridden"] = False

    facility_latest_notice: Dict[int, Optional[Dict[str, Any]]] = {}
    facility_conflict: Dict[int, bool] = {}
    for facility in land_based_licensees:
        fidx = int(facility.get("facility_index") or 0)
        actions = sorted(facility_actions.get(fidx, []), key=_notice_action_sort_key)
        latest = actions[-1] if actions else None
        conflict = bool(
            latest
            and latest.get("permit_action") in RESTRICTIVE_PERMIT_ACTIONS
            and facility.get("permit_status") == "listed"
        )
        facility_latest_notice[fidx] = latest
        facility_conflict[fidx] = conflict
        facility["permit_status"] = "listed"
        facility["permit_notices"] = [_notice_summary(item) for item in actions]
        facility["matched_notice_ids"] = sorted({
            str(notice.get("notice_id"))
            for notice in notices
            for entry in (notice.get("matched_land_based_facilities") or [])
            if int(entry.get("facility_index") or 0) == fidx
        })
        facility["latest_permit_notice"] = _notice_summary(latest) if latest else None
        facility["effective_status_from_notices"] = (
            PERMIT_ACTION_STATUS.get(str(latest.get("permit_action") or ""))
            if latest else None
        )
        facility["permit_status_conflict"] = conflict
        facility["review_required"] = conflict
        facility["register_status_overridden"] = False

    for notice in notices:
        for entry in notice.get("matched_holders") or []:
            holder_id = str(entry.get("holder_id") or "")
            latest = holder_latest_notice.get(holder_id)
            is_conflict = bool(
                holder_conflict.get(holder_id)
                and latest is not None
                and latest.get("notice_id") == notice.get("notice_id")
            )
            entry["register_status_conflict"] = is_conflict
            entry["register_status_overridden"] = False
        for entry in notice.get("matched_land_based_facilities") or []:
            fidx = int(entry.get("facility_index") or 0)
            latest = facility_latest_notice.get(fidx)
            is_conflict = bool(
                facility_conflict.get(fidx)
                and latest is not None
                and latest.get("notice_id") == notice.get("notice_id")
            )
            entry["register_status_conflict"] = is_conflict
            entry["register_status_overridden"] = False
        has_holder_conflict = any(
            bool(entry.get("register_status_conflict"))
            for entry in (notice.get("matched_holders") or [])
        )
        has_facility_conflict = any(
            bool(entry.get("register_status_conflict"))
            for entry in (notice.get("matched_land_based_facilities") or [])
        )
        has_certified_domain_conflict = bool(
            notice.get("matched_certified_domains")
            and notice.get("notice_type") == "unlicensed_alert"
        )
        notice["review_required"] = bool(
            has_holder_conflict
            or has_facility_conflict
            or has_certified_domain_conflict
        )
        if notice.get("matched_holders") or notice.get("matched_land_based_facilities"):
            notice["match_status"] = (
                "matched_with_conflicts"
                if notice["review_required"]
                else "matched"
            )
        elif (
            notice.get("matched_certified_domains")
            or notice.get("matched_unlicensed_domains")
        ):
            notice["match_status"] = (
                "matched_with_conflicts"
                if notice["review_required"]
                else "matched"
            )
        else:
            notice["match_status"] = "unmatched"
        notice["register_status_overridden"] = False

    # Unlicensed URL register conflicts against currently certified domains.
    for row in unlicensed_urls:
        domain = row.get("domain")
        holders = domain_holder_map.get(domain or "", [])
        matched_certified = [
            {
                "holder_id": holder.get("holder_id"),
                "operator_name": holder.get("operator_name"),
                "licence_category": holder.get("licence_category"),
            }
            for holder in holders
        ]
        row["matched_certified_domains"] = matched_certified
        row["currently_certified"] = bool(matched_certified)
        row["review_required"] = bool(matched_certified)
        row["register_status_overridden"] = False


def build_kahnawake_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    permit = source.get("permit_holders")
    if not isinstance(permit, dict):
        raise ValidationError("missing_page:permit_holders")
    source_url = _clean_text(source.get("source_url")) or PERMIT_HOLDERS_URL
    pages = source.get("pages") or {}
    warnings: List[str] = list(source.get("warnings") or [])

    igl_holders: List[Dict[str, Any]] = []
    for item in permit.get("igl_holders") or []:
        holder = copy.deepcopy(item)
        holder["source_url"] = source_url
        holder["row_indexes"] = []
        holder["urls"] = []
        holder["domains"] = []
        igl_holders.append(holder)

    cspa_holders: List[Dict[str, Any]] = []
    for item in permit.get("cspa_holders") or []:
        holder = copy.deepcopy(item)
        holder["source_url"] = source_url
        holder["row_indexes"] = [item.get("row_index")]
        holder["urls"] = []
        holder["domains"] = []
        cspa_holders.append(holder)

    cpa_rows = copy.deepcopy(permit.get("cpa_rows") or [])
    cpa_licensees = _group_cpa_licensees(cpa_rows, source_url=source_url)
    licensees: List[Dict[str, Any]] = igl_holders + cspa_holders + cpa_licensees

    unlicensed_raw = source.get("unlicensed_urls")
    unlicensed_urls: List[Dict[str, Any]] = (
        copy.deepcopy(unlicensed_raw.get("rows") or [])
        if isinstance(unlicensed_raw, dict)
        else []
    )
    for row in unlicensed_urls:
        row["matched_certified_domains"] = []
        row["currently_certified"] = False
        row["review_required"] = False
        row["register_status_overridden"] = False

    land_raw = source.get("land_based")
    land_based_licensees: List[Dict[str, Any]] = (
        copy.deepcopy(land_raw.get("licensees") or [])
        if isinstance(land_raw, dict)
        else []
    )
    for facility in land_based_licensees:
        facility["permit_status"] = "listed"
        facility["permit_notices"] = []
        facility["matched_notice_ids"] = []
        facility["latest_permit_notice"] = None
        facility["effective_status_from_notices"] = None
        facility["permit_status_conflict"] = False
        facility["review_required"] = False
        facility["register_status_overridden"] = False

    notices = copy.deepcopy(source.get("notices") or [])
    _apply_notice_matches(notices, licensees, land_based_licensees, unlicensed_urls)

    # Sort notices newest-first for human lookup while preserving deterministic
    # order for identical dates.
    notices.sort(
        key=lambda item: (
            str(item.get("published_date") or ""),
            int(item.get("wordpress_id") or 0),
        ),
        reverse=True,
    )
    for holder in licensees:
        if holder.get("permit_notices"):
            holder["permit_notices"] = sorted(
                holder["permit_notices"],
                key=lambda item: (
                    str(item.get("effective_date") or item.get("published_date") or ""),
                    int(item.get("wordpress_id") or 0),
                ),
            )

    counts = _compute_index_counts(
        permit=permit,
        licensees=licensees,
        cpa_rows=cpa_rows,
        unlicensed_urls=unlicensed_urls,
        land_based_licensees=land_based_licensees,
        notices=notices,
    )
    tables = _build_table_summaries(
        source=source,
        permit=permit,
        licensees=licensees,
        cpa_rows=cpa_rows,
        unlicensed_urls=unlicensed_urls,
        land_based_licensees=land_based_licensees,
        notices=notices,
    )
    notes = [
        (
            "The permit-holder page states 'Updated September 28, 2023' while "
            "the WordPress page metadata records a later modification; the "
            "stated register update date is preserved and notice conflicts are "
            "flagged rather than overriding the published register status."
        ),
        (
            "The page introduction says four licence types but publishes five "
            "category definitions (IGL, CPA, KPL, CSPA, LDSA). Both the stated "
            "count and every published definition are preserved."
        ),
        (
            "The register publishes no permit or licence numbers. holder_id is "
            "a deterministic internal join key derived from licence category "
            "and normalised holder name; it is not an official identifier."
        ),
        (
            "Key Person Licence details are confidential and not published. The "
            "sole IGL holder is stated in the licence-category narrative; no IGL "
            "or LDSA holder table is currently published."
        ),
        (
            "CPA rows preserve blank URLs and both the visible display text and "
            "link href. Empty-text anchors are ignored. Locale paths are kept as "
            "published and unique domain counts collapse paths/subdomains."
        ),
        (
            "All WordPress posts are fetched, not only interactive-gaming "
            "category posts, because some permit notices are miscategorised. "
            "Notices preserve full text, dates, links and PDF links; conflicts "
            "are marked for review and register_status_overridden is always false."
        ),
        (
            "Land-based facility websites are preserved for that facility only "
            "and are not treated as certified interactive gaming domains."
        ),
        (
            "Repeated identical canonical snapshots update last_observed_at "
            "without duplicating records; warnings are retained for review."
        ),
    ]
    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": source_url,
        "register_url": source_url,
        "permit_holders_url": PERMIT_HOLDERS_URL,
        "unlicensed_urls_url": UNLICENSED_URLS_URL,
        "land_based_licensees_url": LAND_BASED_LICENSEES_URL,
        "logo_certificate_program_url": LOGO_CERTIFICATE_PROGRAM_URL,
        "wordpress_api_base": WP_API_BASE,
        "parser_version": PARSER_VERSION,
        "permit_register": {
            "title": permit.get("title"),
            "intro_text": permit.get("intro_text"),
            "statement": permit.get("statement"),
            "stated_licence_category_count": permit.get("stated_licence_category_count"),
            "source_updated_text": permit.get("source_updated_text"),
            "source_updated_date": permit.get("source_updated_date"),
            "wordpress_modified_at": (pages.get("permit_holders") or {}).get(
                "wordpress_modified_at"
            ),
        },
        "licence_categories": copy.deepcopy(permit.get("licence_categories") or []),
        "igl_holders": igl_holders,
        "cspa_holders": cspa_holders,
        "cpa_rows": cpa_rows,
        "cpa_licensees": cpa_licensees,
        "licensees": licensees,
        "land_based_licensees": land_based_licensees,
        "unlicensed_urls": unlicensed_urls,
        "unlicensed_url_register": {
            "present": bool(isinstance(unlicensed_raw, dict)),
            "title": (unlicensed_raw or {}).get("title") if isinstance(unlicensed_raw, dict) else None,
            "intro_text": (unlicensed_raw or {}).get("intro_text") if isinstance(unlicensed_raw, dict) else None,
            "wordpress_modified_at": (pages.get("unlicensed_urls") or {}).get(
                "wordpress_modified_at"
            ),
        },
        "land_based_register": {
            "present": bool(isinstance(land_raw, dict)),
            "title": (land_raw or {}).get("title") if isinstance(land_raw, dict) else None,
            "intro_text": (land_raw or {}).get("intro_text") if isinstance(land_raw, dict) else None,
            "wordpress_modified_at": (pages.get("land_based_licensees") or {}).get(
                "wordpress_modified_at"
            ),
        },
        "logo_certificate_program": copy.deepcopy(
            source.get("logo_certificate_program")
        ),
        "notices": notices,
        "documents": copy.deepcopy(pages),
        "wordpress": copy.deepcopy(source.get("wordpress") or {}),
        "tables": tables,
        "counts": counts,
        "notes": notes,
        "warnings": sorted(set(warnings)),
    }


def parse_kahnawake_register_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    return build_kahnawake_index(parse_kahnawake_source_payload(payload))


def _compute_index_counts(
    *,
    permit: Dict[str, Any],
    licensees: Sequence[Dict[str, Any]],
    cpa_rows: Sequence[Dict[str, Any]],
    unlicensed_urls: Sequence[Dict[str, Any]],
    land_based_licensees: Sequence[Dict[str, Any]],
    notices: Sequence[Dict[str, Any]],
) -> Dict[str, int]:
    cpa_licensees = [
        holder for holder in licensees if holder.get("licence_category") == "CPA"
    ]
    permit_actions = [
        notice for notice in notices if notice.get("notice_type") == "permit_action"
    ]
    matched_notices = [
        notice for notice in notices if notice.get("match_status") != "unmatched"
    ]
    return {
        "licence_categories": len(permit.get("licence_categories") or []),
        "igl_holders": len(permit.get("igl_holders") or []),
        "cspa_holders": len(permit.get("cspa_holders") or []),
        "cpa_rows": len(cpa_rows),
        "cpa_licensees": len(cpa_licensees),
        "licensees": len(licensees),
        "cpa_licensees_without_url": sum(
            1 for holder in cpa_licensees if not holder.get("domains")
        ),
        "certified_urls": sum(
            1 for row in cpa_rows if row.get("normalized_url")
        ),
        "certified_domains": len({
            row.get("domain") for row in cpa_rows if row.get("domain")
        }),
        "land_based_licensees": len(land_based_licensees),
        "land_based_licences": sum(
            len(facility.get("licences") or [])
            for facility in land_based_licensees
        ),
        "unlicensed_urls": len(unlicensed_urls),
        "notices": len(notices),
        "permit_action_notices": len(permit_actions),
        "interactive_permit_action_notices": sum(
            1
            for notice in permit_actions
            if notice.get("permit_scope") in {"interactive", "unknown", "multiple"}
        ),
        "unlicensed_alert_notices": sum(
            1 for notice in notices if notice.get("notice_type") == "unlicensed_alert"
        ),
        "matched_notices": len(matched_notices),
        "notices_with_conflicts": sum(
            1 for notice in notices if notice.get("review_required")
        ),
        "matched_permit_holders": sum(
            1 for holder in licensees if holder.get("permit_notices")
        ),
        "permit_holder_status_conflicts": sum(
            1 for holder in licensees if holder.get("permit_status_conflict")
        ),
        "matched_land_based_licensees": sum(
            1 for facility in land_based_licensees if facility.get("permit_notices")
        ),
        "land_based_status_conflicts": sum(
            1 for facility in land_based_licensees if facility.get("permit_status_conflict")
        ),
        "unlicensed_url_conflicts": sum(
            1 for row in unlicensed_urls if row.get("currently_certified")
        ),
    }


def _build_table_summaries(
    *,
    source: Dict[str, Any],
    permit: Dict[str, Any],
    licensees: Sequence[Dict[str, Any]],
    cpa_rows: Sequence[Dict[str, Any]],
    unlicensed_urls: Sequence[Dict[str, Any]],
    land_based_licensees: Sequence[Dict[str, Any]],
    notices: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    pages = source.get("pages") or {}
    wordpress = source.get("wordpress") or {}
    cpa_licensees = [
        holder for holder in licensees if holder.get("licence_category") == "CPA"
    ]
    permit_doc = pages.get("permit_holders") or {}
    unlicensed_doc = pages.get("unlicensed_urls") or {}
    land_doc = pages.get("land_based_licensees") or {}
    logo_doc = pages.get("logo_certificate_program") or {}
    return {
        "permit_holders": {
            "present": bool(permit_doc.get("present")),
            "url": permit_doc.get("url"),
            "sha256": permit_doc.get("sha256"),
            "byte_length": permit_doc.get("byte_length"),
            "page_modified_at": permit_doc.get("wordpress_modified_at"),
            "source_updated_text": permit.get("source_updated_text"),
            "source_updated_date": permit.get("source_updated_date"),
            "licence_categories": len(permit.get("licence_categories") or []),
            "igl_holders": len(permit.get("igl_holders") or []),
            "cspa_holders": len(permit.get("cspa_holders") or []),
            "cpa_rows": len(cpa_rows),
            "cpa_licensees": len(cpa_licensees),
            "certified_urls": sum(1 for row in cpa_rows if row.get("normalized_url")),
            "certified_domains": len({
                row.get("domain") for row in cpa_rows if row.get("domain")
            }),
            "fields": [
                "operator_name", "display_url", "href", "normalized_url",
                "scheme", "host", "domain", "path",
            ],
        },
        "unlicensed_urls": {
            "present": bool(unlicensed_doc.get("present")),
            "url": unlicensed_doc.get("url"),
            "sha256": unlicensed_doc.get("sha256"),
            "byte_length": unlicensed_doc.get("byte_length"),
            "page_modified_at": unlicensed_doc.get("wordpress_modified_at"),
            "rows": len(unlicensed_urls),
            "fields": ["url", "notice_date"],
        },
        "land_based_licensees": {
            "present": bool(land_doc.get("present")),
            "url": land_doc.get("url"),
            "sha256": land_doc.get("sha256"),
            "byte_length": land_doc.get("byte_length"),
            "page_modified_at": land_doc.get("wordpress_modified_at"),
            "rows": len(land_based_licensees),
            "licences": sum(
                len(facility.get("licences") or [])
                for facility in land_based_licensees
            ),
            "fields": [
                "facility_name", "licences", "address", "telephone_numbers",
                "email_addresses", "websites",
            ],
        },
        "logo_certificate_program": {
            "present": bool(logo_doc.get("present")),
            "url": logo_doc.get("url"),
            "sha256": logo_doc.get("sha256"),
            "byte_length": logo_doc.get("byte_length"),
            "page_modified_at": logo_doc.get("wordpress_modified_at"),
            "effective_date": logo_doc.get("effective_date"),
            "images": len(
                ((source.get("logo_certificate_program") or {}).get("images") or [])
            ),
        },
        "wordpress_notices": {
            "present": bool(notices),
            "posts_api_url": wordpress.get("posts_api_url") or (WP_API_BASE + "/posts"),
            "notices": len(notices),
            "categories": len(wordpress.get("categories") or []),
            "tags": len(wordpress.get("tags") or []),
            "pages": len(wordpress.get("pages") or []),
            "total_posts": wordpress.get("total_posts"),
            "total_pages": wordpress.get("total_pages"),
            "fields": [
                "notice_id", "title", "published_date", "notice_type",
                "permit_action", "permit_scope", "effective_date",
                "matched_holder_ids", "match_status",
            ],
        },
    }


def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _validate_contiguous_row_indexes(
    rows: Sequence[Dict[str, Any]],
    *,
    label: str,
    key: str = "row_index",
) -> None:
    for expected, row in enumerate(rows, 1):
        if int(row.get(key) or 0) != expected:
            raise ValidationError(
                f"invalid_row_index:{label}:expected={expected}:found={row.get(key)}"
            )


def validate_kahnawake_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    if not isinstance(index, dict):
        raise ValidationError("invalid_index_shape")
    for key in (
        "licence_categories",
        "igl_holders",
        "cspa_holders",
        "cpa_rows",
        "cpa_licensees",
        "licensees",
        "land_based_licensees",
        "unlicensed_urls",
        "notices",
    ):
        if not isinstance(index.get(key), list):
            raise ValidationError(f"invalid_index_shape:{key}")
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    for key in (
        "licence_categories",
        "igl_holders",
        "cspa_holders",
        "cpa_rows",
        "cpa_licensees",
        "certified_urls",
        "certified_domains",
        "notices",
    ):
        if int(counts.get(key) or 0) <= 0:
            raise ValidationError(f"empty_index:{key}")

    tables = index.get("tables") if isinstance(index.get("tables"), dict) else {}
    for kind in (
        "permit_holders",
        "unlicensed_urls",
        "land_based_licensees",
        "logo_certificate_program",
        "wordpress_notices",
    ):
        if not isinstance(tables.get(kind), dict):
            raise ValidationError(f"missing_table_summary:{kind}")
    if not tables["permit_holders"].get("present"):
        raise ValidationError("missing_required_page:permit_holders")
    if not tables["wordpress_notices"].get("present"):
        raise ValidationError("missing_required_notices:wordpress")
    if not _clean_text(tables["permit_holders"].get("source_updated_date")):
        raise ValidationError("missing_source_updated_date:permit_holders")

    # Permit categories and holder tables.
    category_codes = set()
    for item in index.get("licence_categories") or []:
        code = _clean_text(item.get("code"))
        name = _clean_text(item.get("name"))
        if not code or not name:
            raise ValidationError("empty_identifier:licence_categories")
        if code in category_codes:
            raise ValidationError(f"duplicate_category:{code}")
        category_codes.add(code)

    holders = index.get("licensees") or []
    holder_by_id: Dict[str, Dict[str, Any]] = {}
    for holder in holders:
        holder_id = _clean_text(holder.get("holder_id"))
        name = _clean_text(holder.get("operator_name"))
        normalized = _clean_text(holder.get("operator_name_normalized"))
        category = _clean_text(holder.get("licence_category"))
        if not holder_id or not name or not normalized or not category:
            raise ValidationError("empty_identifier:licensees")
        if holder_id in holder_by_id:
            raise ValidationError(f"duplicate_identifier:licensees:{holder_id}")
        if holder.get("register_status_overridden") is not False:
            raise ValidationError(
                f"invalid_register_status_overridden:licensees:{holder_id}"
            )
        if not bool(holder.get("review_required")) and holder.get("permit_status_conflict"):
            raise ValidationError(f"invalid_review_flag:licensees:{holder_id}")
        holder_by_id[holder_id] = holder
    for array_name, category in (
        ("igl_holders", "IGL"),
        ("cspa_holders", "CSPA"),
        ("cpa_licensees", "CPA"),
    ):
        for holder in index.get(array_name) or []:
            holder_id = _clean_text(holder.get("holder_id"))
            if holder_id not in holder_by_id:
                raise ValidationError(
                    f"missing_licensee_reference:{array_name}:{holder_id}"
                )
            if holder.get("licence_category") != category:
                raise ValidationError(
                    f"licence_category_mismatch:{array_name}:{holder_id}"
                )
            if not str(holder.get("operator_name") or "").strip():
                raise ValidationError(f"empty_identifier:{array_name}:operator_name")
    if len(index.get("igl_holders") or []) != int(counts.get("igl_holders") or 0):
        raise ValidationError("count_mismatch:igl_holders")
    if len(index.get("cspa_holders") or []) != int(counts.get("cspa_holders") or 0):
        raise ValidationError("count_mismatch:cspa_holders")
    if len(index.get("cpa_licensees") or []) != int(counts.get("cpa_licensees") or 0):
        raise ValidationError("count_mismatch:cpa_licensees")
    if len(holders) != int(counts.get("licensees") or 0):
        raise ValidationError("count_mismatch:licensees")

    cpa_rows = index.get("cpa_rows") or []
    _validate_contiguous_row_indexes(cpa_rows, label="cpa_rows")
    rows_by_holder: Dict[str, List[Dict[str, Any]]] = {}
    for row in cpa_rows:
        holder_id = _clean_text(row.get("holder_id"))
        if holder_id not in holder_by_id:
            raise ValidationError(
                f"missing_licensee_reference:cpa_rows:{holder_id}"
            )
        if holder_by_id[holder_id].get("licence_category") != "CPA":
            raise ValidationError(f"wrong_category_for_cpa_row:{holder_id}")
        if not _clean_text(row.get("operator_name")):
            raise ValidationError(
                f"empty_identifier:cpa_rows:operator_name:{row.get('row_index')}"
            )
        if not _clean_text(row.get("operator_name_normalized")):
            raise ValidationError(
                f"empty_identifier:cpa_rows:operator_name_normalized:{row.get('row_index')}"
            )
        if row.get("href") or row.get("display_url"):
            if not _clean_text(row.get("normalized_url")) or not _clean_text(row.get("domain")):
                raise ValidationError(
                    f"missing_domain_for_url:cpa_rows:{row.get('row_index')}"
                )
        rows_by_holder.setdefault(holder_id, []).append(row)
    cpa_licensees = index.get("cpa_licensees") or []
    for holder in cpa_licensees:
        holder_id = str(holder.get("holder_id") or "")
        holder_rows = rows_by_holder.get(holder_id, [])
        if not holder_rows:
            raise ValidationError(f"missing_cpa_rows_for_licensee:{holder_id}")
        if list(holder.get("row_indexes") or []) != [
            row.get("row_index") for row in holder_rows
        ]:
            raise ValidationError(f"row_index_mismatch:licensee:{holder_id}")
        row_domains = sorted({
            row.get("domain") for row in holder_rows if row.get("domain")
        })
        if list(holder.get("domains") or []) != row_domains:
            raise ValidationError(f"domain_mismatch:licensee:{holder_id}")
        if len(holder.get("urls") or []) != len(holder_rows):
            raise ValidationError(f"url_count_mismatch:licensee:{holder_id}")
    if len(cpa_rows) != int(counts.get("cpa_rows") or 0):
        raise ValidationError("count_mismatch:cpa_rows")
    certified_urls = sum(1 for row in cpa_rows if row.get("normalized_url"))
    certified_domains = len({
        row.get("domain") for row in cpa_rows if row.get("domain")
    })
    if certified_urls != int(counts.get("certified_urls") or 0):
        raise ValidationError("count_mismatch:certified_urls")
    if certified_domains != int(counts.get("certified_domains") or 0):
        raise ValidationError("count_mismatch:certified_domains")

    # Unlicensed URL register.
    unlicensed_rows = index.get("unlicensed_urls") or []
    _validate_contiguous_row_indexes(unlicensed_rows, label="unlicensed_urls")
    for row in unlicensed_rows:
        if not _clean_text(row.get("url")) or not _clean_text(row.get("domain")):
            raise ValidationError(
                f"empty_identifier:unlicensed_urls:{row.get('row_index')}"
            )
        if not _clean_text(row.get("notice_date_text")):
            raise ValidationError(
                f"empty_notice_date:unlicensed_urls:{row.get('row_index')}"
            )
        if not _clean_text(row.get("notice_date")):
            raise ValidationError(
                f"missing_notice_date:unlicensed_urls:{row.get('row_index')}"
            )
        if row.get("register_status_overridden") is not False:
            raise ValidationError(
                f"invalid_register_status_overridden:unlicensed_urls:{row.get('row_index')}"
            )
    if len(unlicensed_rows) != int(counts.get("unlicensed_urls") or 0):
        raise ValidationError("count_mismatch:unlicensed_urls")
    unlicensed_conflicts = sum(
        1 for row in unlicensed_rows if row.get("currently_certified")
    )
    if unlicensed_conflicts != int(counts.get("unlicensed_url_conflicts") or 0):
        raise ValidationError("count_mismatch:unlicensed_url_conflicts")
    if bool(tables["unlicensed_urls"].get("present")) != bool(unlicensed_rows):
        raise ValidationError("rows_without_page:unlicensed_urls")
    if int(tables["unlicensed_urls"].get("rows") or 0) != len(unlicensed_rows):
        raise ValidationError("count_mismatch:tables:unlicensed_urls")

    # Land-based licensees (supplemental).
    land_rows = index.get("land_based_licensees") or []
    _validate_contiguous_row_indexes(
        land_rows, label="land_based_licensees", key="facility_index"
    )
    land_licence_count = 0
    for facility in land_rows:
        if not _clean_text(facility.get("facility_name")):
            raise ValidationError(
                f"empty_identifier:land_based_licensees:{facility.get('facility_index')}"
            )
        licences = facility.get("licences")
        if not isinstance(licences, list) or not licences:
            raise ValidationError(
                f"empty_licences:land_based_licensees:{facility.get('facility_index')}"
            )
        for licence in licences:
            if not _clean_text(licence.get("name")) or not _clean_text(
                licence.get("licence_type")
            ):
                raise ValidationError(
                    f"empty_licence:land_based_licensees:{facility.get('facility_index')}"
                )
            land_licence_count += 1
        if facility.get("register_status_overridden") is not False:
            raise ValidationError(
                f"invalid_register_status_overridden:land_based_licensees:{facility.get('facility_index')}"
            )
    if len(land_rows) != int(counts.get("land_based_licensees") or 0):
        raise ValidationError("count_mismatch:land_based_licensees")
    if land_licence_count != int(counts.get("land_based_licences") or 0):
        raise ValidationError("count_mismatch:land_based_licences")
    if bool(tables["land_based_licensees"].get("present")) != bool(land_rows):
        raise ValidationError("rows_without_page:land_based_licensees")
    if int(tables["land_based_licensees"].get("rows") or 0) != len(land_rows):
        raise ValidationError("count_mismatch:tables:land_based_licensees")
    if int(tables["land_based_licensees"].get("licences") or 0) != land_licence_count:
        raise ValidationError("count_mismatch:tables:land_based_licences")

    # Logo certificate page is informational; if present validate metadata shape.
    if tables["logo_certificate_program"].get("present"):
        logo = index.get("logo_certificate_program")
        if not isinstance(logo, dict) or not _clean_text(logo.get("title")):
            raise ValidationError("invalid_logo_certificate_program")
        if logo.get("certificate_lookup_endpoint") is not None:
            raise ValidationError("unexpected_certificate_lookup_endpoint")

    # Notices and conservative matching results.
    notices = index.get("notices") or []
    notice_ids = set()
    permit_action_count = 0
    interactive_action_count = 0
    unlicensed_alert_count = 0
    matched_count = 0
    conflict_count = 0
    for notice in notices:
        notice_id = _clean_text(notice.get("notice_id"))
        if not notice_id:
            raise ValidationError("empty_identifier:notices:notice_id")
        if notice_id in notice_ids:
            raise ValidationError(f"duplicate_identifier:notices:{notice_id}")
        notice_ids.add(notice_id)
        if not _clean_text(notice.get("title")) or not _clean_text(
            notice.get("body_text")
        ):
            raise ValidationError(f"empty_identifier:notices:{notice_id}")
        if not _clean_text(notice.get("published_date")):
            raise ValidationError(f"missing_published_date:notices:{notice_id}")
        if not _clean_text(notice.get("link")):
            raise ValidationError(f"missing_link:notices:{notice_id}")
        notice_type = notice.get("notice_type")
        if notice_type not in NOTICE_TYPES:
            raise ValidationError(
                f"invalid_notice_type:notices:{notice_id}:{notice_type}"
            )
        if notice_type == "permit_action":
            permit_action_count += 1
            if notice.get("permit_action") not in PERMIT_ACTIONS:
                raise ValidationError(
                    f"invalid_permit_action:notices:{notice_id}:{notice.get('permit_action')}"
                )
            if notice.get("permit_scope") not in PERMIT_SCOPES:
                raise ValidationError(
                    f"invalid_permit_scope:notices:{notice_id}:{notice.get('permit_scope')}"
                )
            if notice.get("permit_scope") in {"interactive", "unknown", "multiple"}:
                interactive_action_count += 1
            if notice.get("effective_date"):
                parsed = _parse_optional_date(notice.get("effective_date"))
                if not parsed:
                    raise ValidationError(
                        f"invalid_effective_date:notices:{notice_id}"
                    )
        if notice_type == "unlicensed_alert":
            unlicensed_alert_count += 1
        for matched in notice.get("matched_holders") or []:
            if matched.get("holder_id") not in holder_by_id:
                raise ValidationError(
                    f"missing_holder_reference:notices:{notice_id}:{matched.get('holder_id')}"
                )
            if matched.get("register_status_overridden") is not False:
                raise ValidationError(
                    f"invalid_register_status_overridden:notices:{notice_id}"
                )
        for facility in notice.get("matched_land_based_facilities") or []:
            fidx = int(facility.get("facility_index") or 0)
            if fidx < 1 or fidx > len(land_rows):
                raise ValidationError(
                    f"missing_facility_reference:notices:{notice_id}:{fidx}"
                )
            if facility.get("register_status_overridden") is not False:
                raise ValidationError(
                    f"invalid_register_status_overridden:notices:{notice_id}"
                )
        if notice.get("match_status") not in {
            "matched", "matched_with_conflicts", "unmatched"
        }:
            raise ValidationError(
                f"invalid_match_status:notices:{notice_id}:{notice.get('match_status')}"
            )
        if notice.get("match_status") != "unmatched":
            matched_count += 1
        if notice.get("review_required"):
            conflict_count += 1
        if notice.get("register_status_overridden") is not False:
            raise ValidationError(
                f"invalid_register_status_overridden:notices:{notice_id}"
            )
    if len(notices) != int(counts.get("notices") or 0):
        raise ValidationError("count_mismatch:notices")
    if permit_action_count != int(counts.get("permit_action_notices") or 0):
        raise ValidationError("count_mismatch:permit_action_notices")
    if interactive_action_count != int(
        counts.get("interactive_permit_action_notices") or 0
    ):
        raise ValidationError("count_mismatch:interactive_permit_action_notices")
    if unlicensed_alert_count != int(counts.get("unlicensed_alert_notices") or 0):
        raise ValidationError("count_mismatch:unlicensed_alert_notices")
    if matched_count != int(counts.get("matched_notices") or 0):
        raise ValidationError("count_mismatch:matched_notices")
    if conflict_count != int(counts.get("notices_with_conflicts") or 0):
        raise ValidationError("count_mismatch:notices_with_conflicts")
    matched_permit_holders = sum(1 for h in holders if h.get("permit_notices"))
    if matched_permit_holders != int(counts.get("matched_permit_holders") or 0):
        raise ValidationError("count_mismatch:matched_permit_holders")
    permit_conflicts = sum(
        1 for h in holders if h.get("permit_status_conflict")
    )
    if permit_conflicts != int(counts.get("permit_holder_status_conflicts") or 0):
        raise ValidationError("count_mismatch:permit_holder_status_conflicts")
    matched_land = sum(1 for f in land_rows if f.get("permit_notices"))
    if matched_land != int(counts.get("matched_land_based_licensees") or 0):
        raise ValidationError("count_mismatch:matched_land_based_licensees")
    land_conflicts = sum(1 for f in land_rows if f.get("permit_status_conflict"))
    if land_conflicts != int(counts.get("land_based_status_conflicts") or 0):
        raise ValidationError("count_mismatch:land_based_status_conflicts")
    if len(notices) != int(tables["wordpress_notices"].get("notices") or 0):
        raise ValidationError("count_mismatch:tables:wordpress_notices")
    for key in (
        "licence_categories",
        "igl_holders",
        "cspa_holders",
        "cpa_rows",
        "cpa_licensees",
        "certified_urls",
        "certified_domains",
    ):
        table_key = key if key in tables["permit_holders"] else None
        if table_key and int(tables["permit_holders"].get(table_key) or 0) != int(
            counts.get(key) or 0
        ):
            raise ValidationError(f"count_mismatch:tables:{table_key}")

    actual_counts = {
        "licence_categories": len(index.get("licence_categories") or []),
        "igl_holders": len(index.get("igl_holders") or []),
        "cspa_holders": len(index.get("cspa_holders") or []),
        "cpa_rows": len(cpa_rows),
        "cpa_licensees": len(cpa_licensees),
        "licensees": len(holders),
        "cpa_licensees_without_url": sum(
            1 for holder in cpa_licensees if not holder.get("domains")
        ),
        "certified_urls": certified_urls,
        "certified_domains": certified_domains,
        "land_based_licensees": len(land_rows),
        "land_based_licences": land_licence_count,
        "unlicensed_urls": len(unlicensed_rows),
        "notices": len(notices),
        "permit_action_notices": permit_action_count,
        "interactive_permit_action_notices": interactive_action_count,
        "unlicensed_alert_notices": unlicensed_alert_count,
        "matched_notices": matched_count,
        "notices_with_conflicts": conflict_count,
        "matched_permit_holders": matched_permit_holders,
        "permit_holder_status_conflicts": permit_conflicts,
        "matched_land_based_licensees": matched_land,
        "land_based_status_conflicts": land_conflicts,
        "unlicensed_url_conflicts": unlicensed_conflicts,
    }
    for key, expected in actual_counts.items():
        if int(counts.get(key) or 0) != expected:
            raise ValidationError(
                f"count_mismatch:{key}:{counts.get(key)}!={expected}"
            )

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
# Change detection and text rendering
# ---------------------------------------------------------------------------

def _holder_summary_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        str(holder.get("holder_id") or ""): {
            "operator_name": holder.get("operator_name"),
            "licence_category": holder.get("licence_category"),
        }
        for holder in (index.get("licensees") or [])
        if holder.get("holder_id")
    }


def _cpa_row_map(index: Dict[str, Any]) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    result: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for row in index.get("cpa_rows") or []:
        key = (
            str(row.get("operator_name_normalized") or ""),
            str(row.get("normalized_url") or row.get("display_url") or ""),
            str(row.get("href") or ""),
        )
        result[key] = {
            "row_index": row.get("row_index"),
            "operator_name": row.get("operator_name"),
            "display_url": row.get("display_url"),
            "href": row.get("href"),
            "domain": row.get("domain"),
            "path": row.get("path"),
        }
    return result


def _domain_holder_map(index: Dict[str, Any]) -> Dict[Tuple[str, str], str]:
    result: Dict[Tuple[str, str], str] = {}
    for holder in index.get("licensees") or []:
        holder_id = str(holder.get("holder_id") or "")
        for url in holder.get("urls") or []:
            domain = str(url.get("domain") or "")
            if not domain:
                continue
            result[(holder_id, domain)] = str(url.get("normalized_url") or "")
    return result


def _unlicensed_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        str(row.get("domain") or row.get("url") or ""): {
            "row_index": row.get("row_index"),
            "url": row.get("url"),
            "domain": row.get("domain"),
            "notice_date": row.get("notice_date"),
        }
        for row in (index.get("unlicensed_urls") or [])
        if row.get("domain") or row.get("url")
    }


def _land_based_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for facility in index.get("land_based_licensees") or []:
        key = "|".join(
            sorted(
                _normalize_party_name(licence.get("name"))
                for licence in (facility.get("licences") or [])
                if licence.get("name")
            )
        )
        result[key] = {
            "facility_index": facility.get("facility_index"),
            "facility_name": facility.get("facility_name"),
            "licence_types": sorted({
                str(licence.get("licence_type") or "")
                for licence in (facility.get("licences") or [])
            }),
        }
    return result


def _notices_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for notice in index.get("notices") or []:
        notice_id = str(notice.get("notice_id") or "")
        if not notice_id:
            continue
        result[notice_id] = {
            "notice_id": notice_id,
            "title": notice.get("title"),
            "published_date": notice.get("published_date"),
            "modified_at": notice.get("modified_at"),
            "notice_type": notice.get("notice_type"),
            "permit_action": notice.get("permit_action"),
            "permit_scope": notice.get("permit_scope"),
            "effective_date": notice.get("effective_date"),
            "match_status": notice.get("match_status"),
            "content_signature": _sha256_json(_canonical_notice(notice)),
        }
    return result


def _notice_delta(
    previous_entries: Sequence[Dict[str, Any]],
    current_entries: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    prev_map = _notices_map({"notices": list(previous_entries)})
    new_map = _notices_map({"notices": list(current_entries)})
    added_ids = sorted(set(new_map) - set(prev_map))
    removed_ids = sorted(set(prev_map) - set(new_map))

    def public(summary: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "notice_id": summary.get("notice_id"),
            "title": summary.get("title"),
            "published_date": summary.get("published_date"),
            "notice_type": summary.get("notice_type"),
            "permit_action": summary.get("permit_action"),
            "effective_date": summary.get("effective_date"),
            "match_status": summary.get("match_status"),
        }

    changed = []
    for notice_id in sorted(set(prev_map) & set(new_map)):
        old = prev_map[notice_id]
        new = new_map[notice_id]
        if old.get("content_signature") != new.get("content_signature"):
            changed.append({
                "notice_id": notice_id,
                "title": new.get("title"),
                "published_date": new.get("published_date"),
                "from_modified_at": old.get("modified_at"),
                "to_modified_at": new.get("modified_at"),
            })
    added = [public(new_map[key]) for key in added_ids]
    removed = [public(prev_map[key]) for key in removed_ids]
    added.sort(
        key=lambda item: (
            str(item.get("effective_date") or item.get("published_date") or ""),
            str(item.get("notice_id") or ""),
        ),
        reverse=True,
    )
    removed.sort(
        key=lambda item: (
            str(item.get("effective_date") or item.get("published_date") or ""),
            str(item.get("notice_id") or ""),
        ),
        reverse=True,
    )
    return {
        "added": added[:100],
        "removed": removed[:100],
        "changed": changed[:100],
        "added_count": len(added_ids),
        "removed_count": len(removed_ids),
        "changed_count": len(changed),
    }


def compute_kahnawake_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}

    prev_holders = _holder_summary_map(previous)
    new_holders = _holder_summary_map(current)
    added_holders = sorted(set(new_holders) - set(prev_holders))
    removed_holders = sorted(set(prev_holders) - set(new_holders))
    holder_category_changes = []
    holder_name_changes = []
    for holder_id in sorted(set(prev_holders) & set(new_holders)):
        old = prev_holders[holder_id]
        new = new_holders[holder_id]
        if old.get("licence_category") != new.get("licence_category"):
            holder_category_changes.append({
                "holder_id": holder_id,
                "from": old.get("licence_category"),
                "to": new.get("licence_category"),
                "operator_name": new.get("operator_name"),
            })
        if old.get("operator_name") != new.get("operator_name"):
            holder_name_changes.append({
                "holder_id": holder_id,
                "from": old.get("operator_name"),
                "to": new.get("operator_name"),
            })

    prev_rows = _cpa_row_map(previous)
    new_rows = _cpa_row_map(current)
    added_row_keys = sorted(set(new_rows) - set(prev_rows))
    removed_row_keys = sorted(set(prev_rows) - set(new_rows))
    rows_added = [new_rows[key] for key in added_row_keys[:100]]
    rows_removed = [prev_rows[key] for key in removed_row_keys[:100]]

    prev_domains = _domain_holder_map(previous)
    new_domains = _domain_holder_map(current)
    added_domain_keys = sorted(set(new_domains) - set(prev_domains))
    removed_domain_keys = sorted(set(prev_domains) - set(new_domains))
    domain_url_changes = []
    for key in sorted(set(prev_domains) & set(new_domains)):
        if prev_domains[key] != new_domains[key]:
            domain_url_changes.append({
                "holder_id": key[0],
                "domain": key[1],
                "from": prev_domains[key],
                "to": new_domains[key],
            })

    prev_unlicensed = _unlicensed_map(previous)
    new_unlicensed = _unlicensed_map(current)
    unlicensed_added_keys = sorted(set(new_unlicensed) - set(prev_unlicensed))
    unlicensed_removed_keys = sorted(set(prev_unlicensed) - set(new_unlicensed))

    prev_land = _land_based_map(previous)
    new_land = _land_based_map(current)
    land_added = [
        {
            "facility_index": new_land[key].get("facility_index"),
            "facility_name": new_land[key].get("facility_name"),
        }
        for key in sorted(set(new_land) - set(prev_land))
    ]
    land_removed = [
        {
            "facility_index": prev_land[key].get("facility_index"),
            "facility_name": prev_land[key].get("facility_name"),
        }
        for key in sorted(set(prev_land) - set(new_land))
    ]
    land_changed = []
    for key in sorted(set(prev_land) & set(new_land)):
        if prev_land[key] != new_land[key]:
            land_changed.append({
                "facility_index": new_land[key].get("facility_index"),
                "facility_name": new_land[key].get("facility_name"),
                "from": prev_land[key],
                "to": new_land[key],
            })

    notice_delta = _notice_delta(
        previous.get("notices") or [],
        current.get("notices") or [],
    )
    prev_docs = previous.get("documents") if isinstance(previous.get("documents"), dict) else {}
    new_docs = current.get("documents") if isinstance(current.get("documents"), dict) else {}
    documents_updated = []
    for kind in PAGE_KINDS:
        old_doc = prev_docs.get(kind) if isinstance(prev_docs.get(kind), dict) else {}
        new_doc = new_docs.get(kind) if isinstance(new_docs.get(kind), dict) else {}
        old_sig = (
            bool(old_doc.get("present")),
            old_doc.get("source_updated_date"),
            old_doc.get("effective_date"),
            old_doc.get("wordpress_modified_at"),
        )
        new_sig = (
            bool(new_doc.get("present")),
            new_doc.get("source_updated_date"),
            new_doc.get("effective_date"),
            new_doc.get("wordpress_modified_at"),
        )
        if old_sig != new_sig:
            documents_updated.append({
                "kind": kind,
                "from_present": bool(old_doc.get("present")),
                "to_present": bool(new_doc.get("present")),
                "from_source_updated_date": old_doc.get("source_updated_date"),
                "to_source_updated_date": new_doc.get("source_updated_date"),
                "from_wordpress_modified_at": old_doc.get("wordpress_modified_at"),
                "to_wordpress_modified_at": new_doc.get("wordpress_modified_at"),
            })

    prev_holder_conflicts = {
        str(h.get("holder_id") or "")
        for h in (previous.get("licensees") or [])
        if h.get("permit_status_conflict")
    }
    new_holder_conflicts = {
        str(h.get("holder_id") or "")
        for h in (current.get("licensees") or [])
        if h.get("permit_status_conflict")
    }
    prev_counts = _counts_for_drop_check(previous)
    new_counts = _counts_for_drop_check(current)
    return {
        "has_previous": True,
        "counts_delta": {
            key: new_counts.get(key, 0) - prev_counts.get(key, 0)
            for key in _DROP_CHECK_KEYS
        },
        "holders_added": len(added_holders),
        "holders_removed": len(removed_holders),
        "holders_added_details": [
            {
                "holder_id": key,
                "operator_name": new_holders[key].get("operator_name"),
                "licence_category": new_holders[key].get("licence_category"),
            }
            for key in added_holders[:100]
        ],
        "holders_removed_details": [
            {
                "holder_id": key,
                "operator_name": prev_holders[key].get("operator_name"),
                "licence_category": prev_holders[key].get("licence_category"),
            }
            for key in removed_holders[:100]
        ],
        "holder_category_changes": holder_category_changes[:100],
        "holder_category_change_count": len(holder_category_changes),
        "holder_name_changes": holder_name_changes[:100],
        "holder_name_change_count": len(holder_name_changes),
        "cpa_rows_added": rows_added,
        "cpa_rows_added_count": len(added_row_keys),
        "cpa_rows_removed": rows_removed,
        "cpa_rows_removed_count": len(removed_row_keys),
        "domains_added": [
            {"holder_id": key[0], "domain": key[1], "url": new_domains[key]}
            for key in added_domain_keys[:100]
        ],
        "domains_added_count": len(added_domain_keys),
        "domains_removed": [
            {"holder_id": key[0], "domain": key[1], "url": prev_domains[key]}
            for key in removed_domain_keys[:100]
        ],
        "domains_removed_count": len(removed_domain_keys),
        "domain_url_changes": domain_url_changes[:100],
        "domain_url_change_count": len(domain_url_changes),
        "unlicensed_urls_added": [
            new_unlicensed[key] for key in unlicensed_added_keys[:100]
        ],
        "unlicensed_urls_added_count": len(unlicensed_added_keys),
        "unlicensed_urls_removed": [
            prev_unlicensed[key] for key in unlicensed_removed_keys[:100]
        ],
        "unlicensed_urls_removed_count": len(unlicensed_removed_keys),
        "land_based_licensees_added": land_added,
        "land_based_licensees_added_count": len(land_added),
        "land_based_licensees_removed": land_removed,
        "land_based_licensees_removed_count": len(land_removed),
        "land_based_licensees_changed": land_changed[:100],
        "land_based_licensees_changed_count": len(land_changed),
        "notices_added": notice_delta["added"],
        "notices_added_count": notice_delta["added_count"],
        "notices_removed": notice_delta["removed"],
        "notices_removed_count": notice_delta["removed_count"],
        "notices_changed": notice_delta["changed"],
        "notices_changed_count": notice_delta["changed_count"],
        "permit_holder_conflicts_added": sorted(
            new_holder_conflicts - prev_holder_conflicts
        ),
        "permit_holder_conflicts_resolved": sorted(
            prev_holder_conflicts - new_holder_conflicts
        ),
        "documents_updated": documents_updated,
    }


def render_kahnawake_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    lines: List[str] = [
        "Kahnawà:ke Gaming Commission (KGC) Permit Register",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Permit URL: {index.get('permit_holders_url', PERMIT_HOLDERS_URL)}",
        f"Unlicensed URLs: {index.get('unlicensed_urls_url', UNLICENSED_URLS_URL)}",
        f"Land-based licensees: {index.get('land_based_licensees_url', LAND_BASED_LICENSEES_URL)}",
        f"Logo Certificate Program: {index.get('logo_certificate_program_url', LOGO_CERTIFICATE_PROGRAM_URL)}",
        f"WordPress API: {index.get('wordpress_api_base', WP_API_BASE)}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "LICENCE CATEGORIES",
        "",
    ]
    for category in index.get("licence_categories") or []:
        lines.append(
            f"{category.get('code', '')} | {category.get('name', '')}"
        )
        if category.get("description"):
            lines.append(f"  {category.get('description', '')}")
    lines.append("")

    permit = index.get("permit_register") or {}
    lines.extend([
        "INTERACTIVE PERMIT HOLDERS",
        "",
        f"Page stated update: {permit.get('source_updated_text', '')} "
        f"({permit.get('source_updated_date', '')})",
        f"WordPress page modified: {permit.get('wordpress_modified_at', '')}",
        "",
        "IGL HOLDER(S)",
    ])
    for holder in index.get("igl_holders") or []:
        lines.append(
            f"{holder.get('holder_id', '')} | {holder.get('operator_name', '')} | "
            f"IGL | Status: {holder.get('permit_status', '')}"
        )
        if holder.get("raw_evidence"):
            lines.append(f"  Evidence: {holder.get('raw_evidence', '')}")
        if holder.get("permit_status_conflict"):
            lines.append(
                f"  CONFLICT: notices indicate {holder.get('effective_status_from_notices')}; "
                "published register status preserved"
            )

    lines.extend(["", "CSPA HOLDER(S)"])
    for holder in index.get("cspa_holders") or []:
        lines.append(
            f"{holder.get('holder_id', '')} | {holder.get('operator_name', '')} | "
            f"CSPA | Status: {holder.get('permit_status', '')}"
        )
        lines.append(f"  Row: {holder.get('row_index')}")
        if holder.get("permit_status_conflict"):
            lines.append(
                f"  CONFLICT: notices indicate {holder.get('effective_status_from_notices')}; "
                "published register status preserved"
            )

    lines.extend(["", "CPA LICENSEES AND CERTIFIED URLS"])
    for holder in index.get("cpa_licensees") or []:
        lines.append(
            f"{holder.get('holder_id', '')} | {holder.get('operator_name', '')} | "
            f"CPA | Status: {holder.get('permit_status', '')}"
        )
        if holder.get("permit_status_conflict"):
            lines.append(
                f"  CONFLICT: notices indicate {holder.get('effective_status_from_notices')}; "
                "published register status preserved"
            )
        for url in holder.get("urls") or []:
            if url.get("normalized_url"):
                lines.append(
                    f"  Row {url.get('row_index')}: {url.get('display_url') or ''} | "
                    f"href={url.get('href') or ''} | domain={url.get('domain') or ''} | "
                    f"path={url.get('path') or ''}"
                )
                for ignored in url.get("ignored_empty_anchors") or []:
                    lines.append(f"    ignored empty anchor: {ignored}")
            else:
                lines.append(f"  Row {url.get('row_index')}: (no URL published)")

    lines.extend(["", "CPA ROWS (PUBLISHED ORDER)"])
    for row in index.get("cpa_rows") or []:
        lines.append(
            f"{row.get('row_index')} | {row.get('operator_name', '')} | "
            f"{row.get('display_url') or ''} | href={row.get('href') or ''} | "
            f"domain={row.get('domain') or ''} | path={row.get('path') or ''}"
        )

    lines.extend(["", "UNLICENSED URLS", ""])
    for row in index.get("unlicensed_urls") or []:
        lines.append(
            f"{row.get('row_index')} | {row.get('url', '')} | "
            f"{row.get('domain', '')} | {row.get('notice_date_text', '')} | "
            f"currently_certified={bool(row.get('currently_certified'))}"
        )

    lines.extend(["", "LAND-BASED LICENSEES", ""])
    for facility in index.get("land_based_licensees") or []:
        lines.append(
            f"{facility.get('facility_index')} | {facility.get('facility_name', '')}"
        )
        for licence in facility.get("licences") or []:
            lines.append(
                f"  {licence.get('name', '')} | {licence.get('licence_type', '')} | "
                f"{licence.get('licence_label', '')}"
            )
        if facility.get("address"):
            lines.append(f"  Address: {facility.get('address')}")
        if facility.get("telephone_numbers"):
            lines.append(
                "  Telephone: " + ", ".join(facility.get("telephone_numbers") or [])
            )
        if facility.get("email_addresses"):
            lines.append(
                "  Email: " + ", ".join(facility.get("email_addresses") or [])
            )
        for website in facility.get("websites") or []:
            lines.append(
                f"  Website: {website.get('display_url') or ''} | "
                f"href={website.get('href') or ''} | domain={website.get('domain') or ''}"
            )
        if facility.get("permit_status_conflict"):
            lines.append(
                f"  CONFLICT: notices indicate {facility.get('effective_status_from_notices')}; "
                "published register status preserved"
            )

    logo = index.get("logo_certificate_program")
    lines.extend(["", "LOGO CERTIFICATE PROGRAM"])
    if isinstance(logo, dict) and logo.get("present"):
        lines.append(f"Title: {logo.get('title', '')}")
        lines.append(
            f"Effective: {logo.get('effective_date_text', '')} "
            f"({logo.get('effective_date', '')})"
        )
        lines.append(f"Note: {logo.get('note', '')}")
        for image_url in logo.get("images") or []:
            lines.append(f"  Image: {image_url}")
    else:
        lines.append("not present")

    lines.extend(["", "NOTICES (WORD PRESS POSTS, NEWEST FIRST)", ""])
    for notice in index.get("notices") or []:
        action = notice.get("permit_action") or ""
        scope = notice.get("permit_scope") or ""
        effective = notice.get("effective_date") or ""
        lines.append(
            f"{notice.get('notice_id', '')} | {notice.get('published_date', '')} | "
            f"{notice.get('notice_type', '')} | {action} | {scope} | "
            f"effective={effective} | match={notice.get('match_status', '')} | "
            f"review_required={bool(notice.get('review_required'))}"
        )
        lines.append(f"  Title: {notice.get('title', '')}")
        if notice.get("matched_holder_ids"):
            lines.append(
                "  Matched holders: " + ", ".join(notice.get("matched_holder_ids") or [])
            )
        if notice.get("matched_land_based_facility_indexes"):
            lines.append(
                "  Matched land-based facilities: "
                + ", ".join(str(v) for v in notice.get("matched_land_based_facility_indexes") or [])
            )
        if notice.get("matched_unlicensed_domains"):
            lines.append(
                "  Matched unlicensed domains: "
                + ", ".join(notice.get("matched_unlicensed_domains") or [])
            )
        if notice.get("effective_date_text"):
            lines.append(f"  Effective date text: {notice.get('effective_date_text')}")
        if notice.get("pdf_links"):
            lines.append("  PDFs: " + ", ".join(notice.get("pdf_links") or []))

    warnings = index.get("warnings") or []
    if warnings:
        lines.extend(["", "WARNINGS"])
        lines.extend(f"- {warning}" for warning in warnings)
    notes = index.get("notes") or []
    if notes:
        lines.extend(["", "NOTES"])
        lines.extend(f"- {note}" for note in notes)
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# HTTP fetching
# ---------------------------------------------------------------------------

def _is_challenge_page(text: str) -> bool:
    lowered = (text or "").casefold()
    return (
        "<title>just a moment" in lowered
        or "enable javascript and cookies to continue" in lowered
        or ("cf-error-details" in lowered and "cloudflare" in lowered)
        or "checking your browser before accessing" in lowered
    )


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return max(0.0, (moment - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _http_get_bytes_once(
    url: str,
    *,
    timeout: int,
    accept: str = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
) -> Tuple[bytes, Dict[str, str]]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-GB,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            headers = {
                str(key).lower(): str(value)
                for key, value in response.headers.items()
            }
            encoding = (headers.get("content-encoding") or "").casefold()
            if "gzip" in encoding:
                import gzip
                raw = gzip.decompress(raw)
            elif "deflate" in encoding:
                import zlib
                try:
                    raw = zlib.decompress(raw)
                except zlib.error:
                    raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            return raw, headers
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except Exception:  # noqa: BLE001
            body = b""
        text = _decode_bytes(body)
        if exc.code == 429:
            retry_after = None
            if exc.headers is not None:
                retry_after = _parse_retry_after(exc.headers.get("Retry-After"))
            raise _RateLimited(retry_after) from exc
        if exc.code in {403, 503} and _is_challenge_page(text):
            raise SourceUnavailable(
                f"challenge_detected:http_{exc.code}"
            ) from exc
        raise _FetchFailed(f"http_{exc.code}") from exc
    except Exception as exc:  # noqa: BLE001
        raise _FetchFailed(type(exc).__name__) from exc


def _fetch_bytes_with_retries(
    url: str,
    *,
    timeout: int,
    max_retries: int = 5,
    label: str = "source",
    expect_json: bool = False,
    expected_marker: Optional[str] = None,
) -> Tuple[bytes, Dict[str, str]]:
    accept = (
        "application/json,text/plain;q=0.9,*/*;q=0.8"
        if expect_json
        else "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"
    )
    for attempt in range(max_retries + 1):
        try:
            raw, headers = _http_get_bytes_once(url, timeout=timeout, accept=accept)
        except _RateLimited as exc:
            if attempt >= max_retries:
                raise SourceUnavailable(f"rate_limited:{label}") from exc
            wait = exc.retry_after
            if wait is None:
                wait = 15.0 * (2 ** attempt)
            wait = min(max(wait, 1.0), 300.0)
            print(
                f"kgc {label}: rate limited, waiting {wait:.0f}s before retry",
                file=sys.stderr,
            )
            time.sleep(wait)
            continue
        except SourceUnavailable:
            raise
        except _FetchFailed as exc:
            if attempt >= min(max_retries, 2):
                raise SourceUnavailable(f"fetch_failed:{label}:{exc}") from exc
            time.sleep(min(2.0 * (attempt + 1), 10.0))
            continue
        text = _decode_bytes(raw)
        if _is_challenge_page(text):
            raise SourceUnavailable(f"challenge_detected:{label}")
        if expect_json:
            content_type = headers.get("content-type", "").casefold()
            if "json" not in content_type:
                raise SourceUnavailable(
                    f"unexpected_content_type:{label}:{content_type or 'missing'}"
                )
        if expected_marker and expected_marker.casefold() not in text.casefold():
            raise SourceUnavailable(f"unexpected_response:{label}")
        return raw, headers
    raise SourceUnavailable(f"fetch_failed:{label}")


def _fetch_json_collection(
    url: str,
    *,
    timeout: int,
    max_retries: int,
    label: str,
) -> Tuple[List[Any], Dict[str, str], Dict[str, Any]]:
    raw, headers = _fetch_bytes_with_retries(
        url,
        timeout=timeout,
        max_retries=max_retries,
        label=label,
        expect_json=True,
    )
    try:
        parsed = json.loads(_decode_bytes(raw))
    except ValueError as exc:
        raise SourceUnavailable(f"invalid_json:{label}") from exc
    if not isinstance(parsed, list):
        raise SourceUnavailable(f"unexpected_json_shape:{label}")
    return parsed, headers, {
        "url": url,
        "sha256": _sha256_bytes(raw),
        "byte_length": len(raw),
        "content_type": headers.get("content-type"),
    }


def _fetch_wp_collection(
    base_url: str,
    *,
    timeout: int,
    request_delay: float,
    max_retries: int,
    label: str,
    extra_query: str = "",
) -> Tuple[List[Any], Dict[str, Any], List[Dict[str, Any]]]:
    items: List[Any] = []
    page = 1
    total_pages: Optional[int] = None
    total: Optional[int] = None
    request_meta: List[Dict[str, Any]] = []
    while True:
        if page > 1 and request_delay > 0:
            time.sleep(request_delay)
        separator = "&" if "?" in base_url else "?"
        url = f"{base_url}{separator}per_page={WP_PER_PAGE}&page={page}"
        if extra_query:
            url += "&" + extra_query
        data, headers, meta = _fetch_json_collection(
            url, timeout=timeout, max_retries=max_retries, label=f"{label}:page_{page}"
        )
        request_meta.append(meta)
        if not data and page > 1:
            break
        items.extend(data)
        total_pages_header = headers.get("x-wp-totalpages")
        total_header = headers.get("x-wp-total")
        try:
            if total_pages_header is not None:
                total_pages = int(total_pages_header)
            if total_header is not None:
                total = int(total_header)
        except ValueError as exc:
            raise SourceUnavailable(f"invalid_pagination_header:{label}") from exc
        if total_pages is not None:
            if page >= total_pages:
                break
        elif len(data) < WP_PER_PAGE:
            break
        page += 1
        if page > 100:
            raise SourceUnavailable(f"pagination_limit_exceeded:{label}")
    if total is None:
        total = len(items)
    return items, {
        "api_url": base_url,
        "total_pages": total_pages if total_pages is not None else page,
        "total": total,
        "fetched_pages": page,
    }, request_meta


def _fetch_wp_posts(
    *,
    timeout: int,
    request_delay: float,
    max_retries: int,
) -> Tuple[List[Any], Dict[str, Any], List[Dict[str, Any]]]:
    items, meta, requests = _fetch_wp_collection(
        WP_API_BASE + "/posts",
        timeout=timeout,
        request_delay=request_delay,
        max_retries=max_retries,
        label="posts",
    )
    if not items:
        raise SourceUnavailable("empty_posts:wordpress")
    return items, meta, requests


def fetch_kahnawake_payload(
    *,
    source_url: str = PERMIT_HOLDERS_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch official KGC pages and the public WordPress notices API."""
    pages: Dict[str, Dict[str, Any]] = {}
    request_log: List[Dict[str, Any]] = []
    first_request = True
    for kind in PAGE_KINDS:
        if not first_request and request_delay > 0:
            time.sleep(request_delay)
        first_request = False
        url = source_url if kind == "permit_holders" else DISCOVERY_URLS[kind]
        markers = {
            "permit_holders": "permit holders",
            "unlicensed_urls": "unlicensed",
            "land_based_licensees": "licensees",
            "logo_certificate_program": "logo certificate",
        }
        raw, headers = _fetch_bytes_with_retries(
            url,
            timeout=timeout,
            max_retries=max_retries,
            label=f"page:{kind}",
            expected_marker=markers[kind],
        )
        html_text = _decode_bytes(raw)
        pages[kind] = {
            "kind": kind,
            "url": url,
            "html": html_text,
            "sha256": _sha256_bytes(raw),
            "byte_length": len(raw),
            "content_type": headers.get("content-type"),
        }
        request_log.append({
            "url": url,
            "kind": f"page:{kind}",
            "sha256": _sha256_bytes(raw),
            "byte_length": len(raw),
        })
        print(
            f"kgc page {kind}: {len(raw)} bytes",
            file=sys.stderr,
        )

    if not first_request and request_delay > 0:
        time.sleep(request_delay)
    wp_posts, wp_posts_meta, posts_requests = _fetch_wp_posts(
        timeout=timeout,
        request_delay=request_delay,
        max_retries=max_retries,
    )
    request_log.extend(posts_requests)
    print(f"kgc WordPress posts: {len(wp_posts)} posts", file=sys.stderr)

    def fetch_collection(
        path: str,
        *,
        label: str,
        extra_query: str = "",
    ) -> Tuple[List[Any], Dict[str, Any]]:
        if request_delay > 0:
            time.sleep(request_delay)
        items, meta, requests = _fetch_wp_collection(
            WP_API_BASE + path,
            timeout=timeout,
            request_delay=request_delay,
            max_retries=max_retries,
            label=label,
            extra_query=extra_query,
        )
        request_log.extend(requests)
        return items, meta

    wp_categories, wp_categories_meta = fetch_collection(
        "/categories", label="categories"
    )
    wp_tags, wp_tags_meta = fetch_collection("/tags", label="tags")
    wp_pages, wp_pages_meta = fetch_collection(
        "/pages",
        label="pages",
        extra_query="_fields=id,slug,date,modified,link,title",
    )
    wp_pages_meta["api_url"] = WP_API_BASE + "/pages"
    return {
        "source_url": source_url,
        "pages": pages,
        "wp_posts": wp_posts,
        "wp_posts_meta": wp_posts_meta,
        "wp_categories": wp_categories,
        "wp_categories_meta": wp_categories_meta,
        "wp_tags": wp_tags,
        "wp_tags_meta": wp_tags_meta,
        "wp_pages": wp_pages,
        "wp_pages_meta": wp_pages_meta,
        "request_log": request_log,
    }


# ---------------------------------------------------------------------------
# Persistence and refresh flow
# ---------------------------------------------------------------------------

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
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False, default=str)
        + "\n",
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
    raw_dir.mkdir(parents=True, exist_ok=True)
    if not isinstance(raw_payload, dict):
        return
    pages = raw_payload.get("pages")
    if isinstance(pages, dict):
        page_meta: Dict[str, Any] = {}
        for kind, entry in sorted(pages.items(), key=lambda pair: str(pair[0])):
            if isinstance(entry, str):
                _atomic_write_text(raw_dir / "pages" / f"{kind}.html", entry)
                page_meta[str(kind)] = {
                    "url": DISCOVERY_URLS.get(str(kind)),
                    "sha256": _sha256_bytes(entry.encode("utf-8")),
                    "byte_length": len(entry.encode("utf-8")),
                }
                continue
            if not isinstance(entry, dict):
                continue
            html_value = entry.get("html")
            if html_value is None:
                html_value = entry.get("content")
            if html_value is None:
                html_value = entry.get("text")
            if html_value is not None:
                html_text = _decode_bytes(html_value)
                _atomic_write_text(
                    raw_dir / "pages" / f"{kind}.html", html_text
                )
            page_meta[str(kind)] = {
                key: entry.get(key)
                for key in ("url", "sha256", "byte_length", "content_type")
                if key in entry
            }
        _atomic_write_json(raw_dir / "pages.json", page_meta)
    wp_dir = raw_dir / "wordpress"
    for key, filename in (
        ("wp_posts", "posts.json"),
        ("wp_categories", "categories.json"),
        ("wp_tags", "tags.json"),
        ("wp_pages", "pages.json"),
    ):
        value = raw_payload.get(key)
        if value is not None:
            _atomic_write_json(wp_dir / filename, value)
    meta = {
        key: raw_payload.get(key)
        for key in (
            "wp_posts_meta",
            "wp_categories_meta",
            "wp_tags_meta",
            "wp_pages_meta",
            "request_log",
        )
        if key in raw_payload
    }
    if meta:
        _atomic_write_json(raw_dir / "requests.json", meta)


def refresh_kahnawake_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = PERMIT_HOLDERS_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a full KGC register snapshot."""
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
            raw_payload = fetch_kahnawake_payload(
                source_url=source_url,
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
        source = parse_kahnawake_source_payload(raw_payload)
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

    content_hash, component_hashes = compute_kahnawake_content_hash(source)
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
        index = build_kahnawake_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_kahnawake_register(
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
    changes = compute_kahnawake_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/kahnawake_register.json"
    txt_rel = f"{snapshot_ref}/kahnawake_register.txt"
    manifest_rel = f"{snapshot_ref}/manifest.json"
    raw_rel = f"{snapshot_ref}/raw" if keep_raw else None

    if changes.get("has_previous"):
        first_published_at = (
            (previous_manifest or {}).get("first_published_at") or retrieved_at
        )
    else:
        first_published_at = retrieved_at
    source_documents = index.get("documents") or {}
    source_urls = sorted({
        value
        for value in [source_url]
        + [DISCOVERY_URLS[kind] for kind in PAGE_KINDS]
        + [
            (doc or {}).get("url")
            for doc in source_documents.values()
            if isinstance(doc, dict)
        ]
        + [
            WP_API_BASE + "/posts",
            WP_API_BASE + "/categories",
            WP_API_BASE + "/tags",
            WP_API_BASE + "/pages",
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
        _atomic_write_json(staging_dir / "kahnawake_register.json", index)
        _atomic_write_text(
            staging_dir / "kahnawake_register.txt",
            render_kahnawake_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "kahnawake_register.json")
        if (
            not staged_index
            or len(staged_index.get("cpa_rows") or [])
            != len(index.get("cpa_rows") or [])
            or len(staged_index.get("licensees") or [])
            != len(index.get("licensees") or [])
            or len(staged_index.get("notices") or [])
            != len(index.get("notices") or [])
            or len(staged_index.get("land_based_licensees") or [])
            != len(index.get("land_based_licensees") or [])
            or len(staged_index.get("unlicensed_urls") or [])
            != len(index.get("unlicensed_urls") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "kahnawake_register.txt").read_text(
            encoding="utf-8"
        )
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
            "Scrape the full Kahnawà:ke Gaming Commission interactive "
            "permit-holder register and notices into a local dated snapshot."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help=(
            "Root directory for snapshots/latest.json "
            "(default: data/regulatory/kahnawake)"
        ),
    )
    parser.add_argument(
        "--source-url",
        default=PERMIT_HOLDERS_URL,
        help="Official KGC permit-holder page URL",
    )
    parser.add_argument(
        "--payload-path",
        default=None,
        help="Use a saved JSON payload instead of live fetching",
    )
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument(
        "--request-delay",
        type=float,
        default=DEFAULT_REQUEST_DELAY,
        help="Delay in seconds between sequential source requests",
    )
    parser.add_argument("--max-retries", type=int, default=5)
    parser.add_argument(
        "--max-drop-ratio",
        type=float,
        default=DEFAULT_MAX_DROP_RATIO,
        help=(
            "Fail if a key count drops by more than this ratio vs the "
            "previous snapshot"
        ),
    )
    parser.add_argument(
        "--keep-raw",
        action="store_true",
        help="Store raw page HTML and WordPress payloads inside the snapshot",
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
        except (OSError, ValueError) as exc:
            print(
                json.dumps(
                    {"status": "failed", "reason": f"invalid_payload_path:{exc}"},
                    indent=2,
                ),
                file=sys.stderr,
            )
            return 1
    try:
        summary = refresh_kahnawake_register(
            output_root=Path(args.output_root),
            source_url=args.source_url,
            payload=payload,
            timeout=args.timeout,
            request_delay=args.request_delay,
            max_retries=args.max_retries,
            max_drop_ratio=args.max_drop_ratio,
            keep_raw=args.keep_raw,
        )
    except (SourceUnavailable, ValidationError) as exc:
        print(
            json.dumps({"status": "failed", "reason": str(exc)}, indent=2),
            file=sys.stderr,
        )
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
