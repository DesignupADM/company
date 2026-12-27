"""Gambling Division Gibraltar (GI) licence-holder register and brand PDFs.

Follows ``igaming-licence-sources.md`` for the Gibraltar direction:

* Read the official Gambling Division "Licence Holders" page and its
  server-rendered register tables. Keep the B2B and B2C licence-holder
  sections (B2C Remote Gambling Operators, B2C Non-Remote Operator and B2B
  Remote Gambling Operators). The separate "Gambling Operators Support
  Services" table (marketing/affiliate services) is out of scope and is
  retained only as excluded-scope counts.
* Every included holder row preserves its published holder name, aliases /
  t/a / group / former-name wording, register section, row number, published
  licence-type lines and the link to the official "Approved Brands" PDF.
* Fetch and parse each unique official Approved Brands PDF. Preserve the
  holder/entity title, address, telephone, explicitly published holder website
  URLs, RGL licence numbers/types, approved brands, whitelabels, whitelabel
  notes, content-as-from date and any effective-date note.
* A brand name alone never establishes a domain. Only URL lines explicitly
  published in a holder's Approved Brands PDF become holder websites/domains,
  and they are labelled as holder corporate websites rather than brand-domain
  mappings. Brand text such as ``uk.bingo.com`` inside a Brands list stays a
  brand name.
* Stage and validate every run before publishing; keep run ID, original URLs,
  UTC retrieval time, content hashes, parser version and snapshot reference in
  a manifest. Repeated identical canonical reads update observation time
  without creating duplicate snapshots, and failures leave the previous
  published snapshot intact.

Outputs under ``data/regulatory/gibraltar/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/gibraltar_register.json``
    Full holder/accreditation/licence/brand/website/domain index.
``snapshots/<snapshot_id>/gibraltar_register.txt``
    Human-readable full listing.
``snapshots/<snapshot_id>/manifest.json``
    Per-snapshot manifest copy.
``failed/<run_id>.json``
    Validation/parse/fetch failures (previous snapshot stays published).
``runs.jsonl``
    Append-only run log.

PDF layout extraction needs ``pypdf`` (installed in
``company_scrapers/.venv``), with a ``pdftotext -layout`` fallback when
available. Tests and offline runs can inject already-extracted layout text and
do not need ``pypdf``.
"""
from __future__ import annotations

from Intelligence.bunny_storage import PROJECT_ROOT, upload_paths

import argparse
import base64
import copy
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

INDEX_SCHEMA = "gibraltar_register/1"
MANIFEST_SCHEMA = "gibraltar_refresh_manifest/1"
PARSER_VERSION = "gibraltar_register_parser/1"
SOURCE_ID = "gibraltar_gambling_division"
SOURCE_CODE = "GI"
SOURCE_NAME = "Gambling Division, HM Government of Gibraltar"
JURISDICTION = "Gibraltar"

GIBRALTAR_REGISTER_URL = (
    "https://www.gamblingdivision.gov.gi/licence-holders"
)
GIBRALTAR_SOURCE_URL = GIBRALTAR_REGISTER_URL
REGISTER_PAGE_URL = GIBRALTAR_REGISTER_URL
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/gibraltar")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0

SECTION_TITLES = {
    "b2c_remote": "B2C Remote Gambling Operators",
    "b2c_non_remote": "B2C Non-Remote Operator",
    "b2b_remote": "B2B Remote Gambling Operators",
    "support_services": "Gambling Operators Support Services",
}
INCLUDED_SECTIONS = ("b2c_remote", "b2c_non_remote", "b2b_remote")
EXCLUDED_SECTIONS = ("support_services",)
SECTION_SCOPE = {
    "b2c_remote": "B2C",
    "b2c_non_remote": "B2C",
    "b2b_remote": "B2B",
}
DOCUMENT_KINDS = ("register_page", "approved_brands_pdf")
REQUIRED_DOCUMENT_KINDS = ("register_page",)

_DROP_CHECK_KEYS = (
    "operators",
    "licences",
    "brand_entries",
    "licence_domains",
    "documents_with_text",
)
_OFFICIAL_HOSTS = {
    "gamblingdivision.gov.gi",
    "www.gamblingdivision.gov.gi",
}
_CHALLENGE_MARKERS = (
    "just a moment...",
    "enable javascript and cookies",
    "_cf_chl_opt",
    "attention required! | cloudflare",
    "checking your browser",
)
_HTML_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
    "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
    "pre", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
    "ul",
}
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
_PAGE_AS_AT_RE = re.compile(
    r"\bAs\s+at\s+(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\s+(\d{4})",
    re.I,
)
_CONTENT_DATE_RE = re.compile(
    r"Content\s+as\s+from\s+(\d{1,2}/\d{1,2}/\d{2,4})", re.I
)
_EFFECTIVE_DATE_RE = re.compile(
    r"Effective\s+(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\s+(\d{4})",
    re.I,
)
_RGL_RE = re.compile(r"RGL\s*(?:No\.?\s*)?\(?\s*(\d+)", re.I)
_URL_LINE_RE = re.compile(
    r"^(?:https?://[^\s]+|www\.[^\s]+|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/[^\s]*)$",
    re.I,
)
_COMPANY_SUFFIX_RE = re.compile(
    r"\b(?:limited|ltd|plc|ag|corp(?:oration)?|company|inc)\b", re.I
)


class SourceUnavailable(RuntimeError):
    """Raised when the Gibraltar register page or PDFs cannot be fetched."""


class ValidationError(RuntimeError):
    """Raised when a Gibraltar payload/snapshot fails parsing or validation."""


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
    text = str(value or "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _decode_text(payload: Any) -> str:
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


def _strip_accents(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _normalize_party_name(value: Any) -> str:
    text = _strip_accents(value).casefold()
    text = re.sub(r"&", " and ", text)
    text = re.sub(r"[^0-9a-z]+", " ", text)
    return _clean_text(text)


def _slugify_key(value: Any) -> Optional[str]:
    text = _normalize_party_name(value)
    if not text:
        return None
    return text.replace(" ", "_")


def _dedupe_strings(values: Iterable[Any], *, casefold: bool = False) -> List[str]:
    seen: set = set()
    result: List[str] = []
    for value in values:
        text = _clean_text(value)
        if not text:
            continue
        key = text.casefold() if casefold else text
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _is_iso_date(value: Any) -> bool:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _parse_long_date(day: str, month: str, year: str) -> Optional[str]:
    try:
        return datetime.strptime(
            f"{month.title()} {int(day):02d} {year}", "%B %d %Y"
        ).date().isoformat()
    except ValueError:
        return None


def _parse_ddmmyy(value: str) -> Optional[str]:
    text = _clean_text(value)
    for fmt in ("%d/%m/%y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _canonical_url(url: Any) -> str:
    raw = _clean_text(url)
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
        path = quote(parsed.path, safe="/%:@!$&'()*+,;=-._~")
        query = quote(parsed.query, safe="=&%:@!$'()*+,;/?-._~")
        return urlunsplit((
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            query,
            parsed.fragment,
        ))
    except ValueError:
        return raw


def _normalize_website_url(raw_value: Any) -> Optional[Dict[str, Any]]:
    raw_text = _clean_text(raw_value)
    if not raw_text:
        return None
    if any(ch.isspace() for ch in raw_text):
        return None
    lowered = raw_text.casefold()
    if lowered.startswith(("mailto:", "tel:", "javascript:", "data:")):
        return None
    if raw_text.startswith("//"):
        candidate = "https:" + raw_text
    elif raw_text.startswith(("http://", "https://")):
        candidate = raw_text
    else:
        candidate = "https://" + raw_text
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname or ""
        path = parsed.path or ""
        query = parsed.query or ""
        fragment = parsed.fragment or ""
        scheme = parsed.scheme or ""
    except ValueError:
        return None
    if scheme.casefold() not in {"http", "https"}:
        return None
    if parsed.username or parsed.password:
        return None
    host = hostname.lower().rstrip(".")
    if host and any(ord(ch) > 127 for ch in host):
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    if (
        not host
        or "." not in host
        or host.startswith(".")
        or host.endswith(".")
        or ".." in host
        or any(ch.isspace() for ch in host)
    ):
        return None
    domain = host[4:] if host.startswith("www.") else host
    if not domain:
        return None
    if host.endswith("." + domain) and host != domain:
        subdomain = host[: -(len(domain) + 1)]
    else:
        subdomain = ""
    return {
        "website_raw": raw_text,
        "url": candidate,
        "scheme": scheme.casefold(),
        "host": host,
        "domain": domain,
        "subdomain": subdomain,
        "path": path.rstrip("/") or "",
        "query": query,
        "fragment": fragment,
    }


# ---------------------------------------------------------------------------
# HTML DOM parser for the licence-holders page
# ---------------------------------------------------------------------------

class _HtmlNode:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag: str, attrs: Optional[Dict[str, str]] = None) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: List[Any] = []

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
    builder.feed(_decode_text(payload))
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
        if class_name is not None and class_name not in candidate.get("class").split():
            continue
        result.append(candidate)
    return result


def _find_first(
    node: _HtmlNode,
    tag: Optional[str] = None,
    *,
    class_name: Optional[str] = None,
) -> Optional[_HtmlNode]:
    for candidate in _find_all(node, tag, class_name=class_name):
        return candidate
    return None


def _node_lines(
    node: Any,
    *,
    skip_tags: Optional[set] = None,
) -> List[str]:
    skip_tags = skip_tags or set()
    parts: List[str] = []

    def walk(current: _HtmlNode) -> None:
        for child in current.children:
            if isinstance(child, str):
                parts.append(child)
            elif isinstance(child, _HtmlNode):
                if child.tag in skip_tags or child.tag in {"script", "style", "noscript"}:
                    continue
                if child.tag == "br":
                    parts.append("\n")
                    continue
                if child.tag in _HTML_BLOCK_TAGS:
                    parts.append("\n")
                walk(child)
                if child.tag in _HTML_BLOCK_TAGS:
                    parts.append("\n")

    if isinstance(node, str):
        return [_clean_text(node)] if _clean_text(node) else []
    if not isinstance(node, _HtmlNode):
        return []
    walk(node)
    raw = "".join(parts).replace("\xa0", " ")
    lines = []
    for line in raw.splitlines():
        cleaned = _clean_text(line)
        if cleaned:
            lines.append(cleaned)
    return lines


def _node_text(node: Any, *, skip_tags: Optional[set] = None) -> str:
    return " ".join(_node_lines(node, skip_tags=skip_tags))


def _extract_page_meta(root: _HtmlNode) -> Dict[str, Any]:
    title = None
    title_node = _find_first(root, "title")
    if title_node is not None:
        title = _clean_text(_node_text(title_node)) or None
    description = None
    for meta_node in _find_all(root, "meta"):
        if (meta_node.get("name") or "").casefold() == "description":
            description = _clean_text(meta_node.get("content")) or None
            break
    return {"title": title, "description": description}


def _extract_pdf_anchor(cell: _HtmlNode, *, base_url: str) -> Dict[str, str]:
    for anchor in _find_all(cell, "a"):
        href_raw = _clean_text(anchor.get("href"))
        if not href_raw:
            continue
        if ".pdf" not in href_raw.casefold():
            continue
        resolved = _canonical_url(urljoin(base_url, href_raw))
        return {
            "href_raw": href_raw,
            "url": resolved,
            "link_text": _clean_text(_node_text(anchor)) or "Approved Brands",
        }
    return {}


def _parse_holder_name(display_name: str) -> Dict[str, Any]:
    raw_name = _clean_text(display_name)
    if not raw_name:
        return {
            "display_name": "",
            "operator_name": "",
            "legal_name": "",
            "parentheticals": [],
            "aliases": [],
            "trading_names": [],
            "former_names": [],
            "operator_name_normalized": "",
        }
    spans: List[Tuple[int, int]] = []
    parentheticals: List[str] = []
    depth = 0
    start: Optional[int] = None
    top_level_spans: List[Tuple[int, int]] = []
    for index, ch in enumerate(raw_name):
        if ch == "(":
            if depth == 0:
                start = index
            depth += 1
        elif ch == ")":
            if depth > 0:
                depth -= 1
                if depth == 0 and start is not None:
                    top_level_spans.append((start, index + 1))
                    start = None
    # Only a trailing parenthetical is an alias/group/trading name. Embedded
    # parentheses such as "BV (Gibraltar) Limited" or "WHG (International)
    # Limited" are part of the published legal name.
    for span_start, span_end in top_level_spans:
        remainder = raw_name[span_end:].strip(" ,;")
        if not remainder:
            spans.append((span_start, span_end))
            parentheticals.append(_clean_text(raw_name[span_start + 1:span_end - 1]))
    pieces: List[str] = []
    cursor = 0
    for start, end in spans:
        pieces.append(raw_name[cursor:start])
        cursor = end
    pieces.append(raw_name[cursor:])
    base_name = _clean_text(" ".join(pieces).strip(" ,;"))
    aliases: List[str] = []
    trading_names: List[str] = []
    former_names: List[str] = []
    for inner in parentheticals:
        if not inner:
            continue
        lowered = inner.casefold()
        t_a_match = re.match(
            r"^(?:t/a|trading\s+as)\s*(.+)$", inner, re.I
        )
        if t_a_match:
            names = _dedupe_strings(
                re.split(r"\s*(?:&|,)\s*", t_a_match.group(1)),
                casefold=True,
            )
            trading_names.extend(names)
            aliases.extend(names)
            continue
        former_match = re.match(r"^formerly\s+(.+)$", inner, re.I)
        if former_match:
            former_names.append(_clean_text(former_match.group(1)))
            aliases.append(_clean_text(former_match.group(1)))
            continue
        if lowered.startswith("incorporating ") or lowered.startswith("including "):
            aliases.append(_clean_text(inner))
            continue
        dba_match = re.match(
            r"^doing\s+business\s+under\s+(?:the\s+)?name\s+and\s+style\s+of\s+(.+)$",
            inner,
            re.I,
        )
        if dba_match:
            dba = _clean_text(dba_match.group(1))
            if dba:
                aliases.append(dba)
            continue
        aliases.append(inner)
        for part in re.split(r"\s*/\s*", inner):
            cleaned = _clean_text(part)
            if cleaned and cleaned != inner:
                aliases.append(cleaned)
    aliases = _dedupe_strings(aliases, casefold=True)
    trading_names = _dedupe_strings(trading_names, casefold=True)
    former_names = _dedupe_strings(former_names, casefold=True)
    return {
        "display_name": raw_name,
        "operator_name": raw_name,
        "holder_name": raw_name,
        "legal_name": base_name or raw_name,
        "parentheticals": parentheticals,
        "aliases": aliases,
        "trading_names": trading_names,
        "former_names": former_names,
        "operator_name_normalized": _normalize_party_name(raw_name),
    }


def _classify_html_licence_type(raw: str) -> str:
    lowered = _clean_text(raw).casefold()
    if "non-remote" in lowered or "land based" in lowered or "land-based" in lowered:
        return "b2c_non_remote_land_based"
    if "betting intermediary" in lowered:
        return "betting_intermediary_b2c"
    if "gaming & betting" in lowered or "gaming and betting" in lowered:
        return "gaming_and_betting_b2c"
    if "software supplier" in lowered:
        return "software_supplier_b2b"
    if "gambling services" in lowered:
        return "gambling_services_b2b"
    if "bookmaker" in lowered and "b2b" in lowered:
        return "bookmaker_b2b"
    if "bookmaker" in lowered and "b2c" in lowered:
        return "bookmaker_b2c"
    if "gaming operator" in lowered and "b2c" in lowered:
        return "gaming_operator_b2c"
    return _slugify_key(raw) or "unknown_licence_type"


def parse_gibraltar_licence_holders_html(
    html: Any,
    *,
    source_url: str = GIBRALTAR_REGISTER_URL,
) -> Dict[str, Any]:
    """Parse the official Licence Holders page into section tables/rows."""
    html_text = _decode_text(html)
    if not html_text.strip():
        raise ValidationError("empty_page:register_page")
    lowered = html_text.casefold()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        raise ValidationError("challenge_detected:register_page")
    root = _parse_html(html_text)
    meta = _extract_page_meta(root)
    as_of_text = None
    as_of_date = None
    if meta.get("description"):
        match = _PAGE_AS_AT_RE.search(meta["description"])
        if match:
            day, month, year = match.groups()
            as_of_text = f"{day} {month} {year}"
            as_of_date = _parse_long_date(day, month, year)
    sections: List[Dict[str, Any]] = []
    entries: List[Dict[str, Any]] = []
    excluded_entries: List[Dict[str, Any]] = []
    errors: List[str] = []
    for details in _find_all(root, "details"):
        summary_node = _find_first(details, "summary")
        summary_text = _clean_text(_node_text(summary_node))
        if not summary_text:
            continue
        summary_lower = summary_text.casefold()
        if "b2c" in summary_lower and "non-remote" in summary_lower:
            section_key = "b2c_non_remote"
        elif "b2c" in summary_lower and "remote" in summary_lower:
            section_key = "b2c_remote"
        elif "b2b" in summary_lower and "remote" in summary_lower:
            section_key = "b2b_remote"
        elif "support services" in summary_lower:
            section_key = "support_services"
        else:
            section_key = "unknown_section"
        table = _find_first(details, "table")
        rows: List[Dict[str, Any]] = []
        if table is not None:
            for tr in _find_all(table, "tr"):
                cells = [
                    child for child in tr.children
                    if isinstance(child, _HtmlNode) and child.tag in {"td", "th"}
                ]
                if len(cells) < 3:
                    continue
                row_number_lines = _node_lines(cells[0])
                row_number_text = " ".join(row_number_lines)
                row_match = re.search(r"\d+", row_number_text)
                try:
                    row_number = (
                        int(row_match.group(0)) if row_match else len(rows) + 1
                    )
                except ValueError:
                    row_number = len(rows) + 1
                holder_cell = cells[1]
                holder_lines = _node_lines(holder_cell, skip_tags={"a"})
                holder_display = _clean_text(" ".join(holder_lines))
                if not holder_display:
                    errors.append(
                        f"empty_holder_name:{section_key}:{row_number}"
                    )
                    continue
                anchor = _extract_pdf_anchor(holder_cell, base_url=source_url)
                licence_lines = [
                    line for line in _node_lines(cells[2]) if line
                ]
                licence_type_keys = [
                    _classify_html_licence_type(line)
                    for line in licence_lines
                ]
                row = {
                    "section_key": section_key,
                    "section_title": SECTION_TITLES.get(section_key, summary_text),
                    "row_number": row_number,
                    "source_row_number_raw": _clean_text(row_number_text),
                    "operator_name": holder_display,
                    "holder_name": holder_display,
                    "licence_types": licence_lines,
                    "licence_type_keys": licence_type_keys,
                    "approved_brands_pdf_href_raw": anchor.get("href_raw"),
                    "approved_brands_pdf_url": anchor.get("url") or None,
                    "approved_brands_pdf_link_text": anchor.get("link_text")
                    or None,
                }
                rows.append(row)
        sections.append({
            "section_key": section_key,
            "section_title": summary_text,
            "row_count": len(rows),
            "included": section_key in INCLUDED_SECTIONS,
            "excluded": section_key in EXCLUDED_SECTIONS,
        })
        if section_key in INCLUDED_SECTIONS:
            entries.extend(rows)
        elif section_key in EXCLUDED_SECTIONS:
            excluded_entries.extend(rows)
        else:
            errors.append(f"unknown_section:{summary_text}")
    if not entries:
        raise ValidationError("empty_register:register_page")
    included_set = set(INCLUDED_SECTIONS)
    for index, entry in enumerate(entries, 1):
        entry["source_row_index"] = index
        entry["included"] = entry["section_key"] in included_set
    pdf_urls = sorted({
        entry["approved_brands_pdf_url"]
        for entry in entries
        if entry.get("approved_brands_pdf_url")
    })
    return {
        "title": meta.get("title"),
        "meta_description": meta.get("description"),
        "as_of_text": as_of_text,
        "as_of_date": as_of_date,
        "as_of_source": "meta_description" if as_of_text else None,
        "sections": sections,
        "entries": entries,
        "operators": entries,
        "excluded_entries": excluded_entries,
        "approved_brands_pdf_urls": pdf_urls,
        "entry_count": len(entries),
        "operator_count": len(entries),
        "excluded_entry_count": len(excluded_entries),
        "warnings": sorted(set(errors)),
    }


parse_gibraltar_page_html = parse_gibraltar_licence_holders_html


# ---------------------------------------------------------------------------
# PDF text extraction
# ---------------------------------------------------------------------------

def _extract_pdf_text(
    pdf_bytes: bytes,
    *,
    layout: bool = True,
) -> Tuple[str, int]:
    """Extract PDF text via pypdf layout mode, with pdftotext fallback."""
    if not isinstance(pdf_bytes, (bytes, bytearray)) or not bytes(pdf_bytes).strip():
        raise SourceUnavailable("empty_pdf_payload")
    raw = bytes(pdf_bytes)
    if not raw.lstrip().startswith(b"%PDF-"):
        raise SourceUnavailable("invalid_pdf_payload")
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError:
        PdfReader = None  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise SourceUnavailable(f"pdf_parser_unavailable:{type(exc).__name__}") from exc

    if PdfReader is not None:
        try:
            reader = PdfReader(io.BytesIO(raw))
            parts: List[str] = []
            for page in reader.pages:
                if layout:
                    try:
                        text = page.extract_text(extraction_mode="layout") or ""
                    except TypeError:
                        text = page.extract_text() or ""
                else:
                    text = page.extract_text() or ""
                parts.append(text)
            return "\n\n".join(parts), len(reader.pages)
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(f"pdf_extraction_failed:{type(exc).__name__}") from exc

    if shutil.which("pdftotext"):
        with tempfile.NamedTemporaryFile(suffix=".pdf") as handle:
            handle.write(raw)
            handle.flush()
            command = ["pdftotext"]
            if layout:
                command.append("-layout")
            command.extend([handle.name, "-"])
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=90,
                    check=False,
                )
            except Exception as exc:  # noqa: BLE001
                raise SourceUnavailable(f"pdf_extraction_failed:{type(exc).__name__}") from exc
            if result.returncode == 0 and result.stdout.strip():
                page_count = max(1, result.stdout.count("\f"))
                return result.stdout, page_count
            raise SourceUnavailable("pdf_extraction_failed:pdftotext")
    raise SourceUnavailable("pdf_parser_unavailable")


# ---------------------------------------------------------------------------
# Approved Brands PDF parser
# ---------------------------------------------------------------------------

def _split_pdf_cells(line: str) -> List[str]:
    tokens: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        while i < n and line[i] == " ":
            i += 1
        if i >= n:
            break
        start = i
        end: Optional[int] = None
        while i < n:
            if line[i] == " ":
                j = i
                while j < n and line[j] == " ":
                    j += 1
                if j - i >= 2 or j == n:
                    end = i
                    i = j
                    break
                i = j
            else:
                i += 1
        if end is None:
            end = n
        token = _clean_text(line[start:end])
        if token:
            tokens.append(token)
    return tokens


def _looks_like_website_line(line: str) -> bool:
    stripped = _clean_text(line)
    if not stripped or " " in stripped:
        return False
    lowered = stripped.casefold()
    if lowered.startswith(("http://", "https://", "www.")):
        return True
    return bool(re.match(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/", stripped))


def _looks_like_address_line(line: str) -> bool:
    text = _clean_text(line)
    if not text:
        return False
    if _COMPANY_SUFFIX_RE.search(text) and not re.match(r"^\d", text):
        return False
    if text.startswith("("):
        return False
    if text.casefold() in {"gibraltar", "gx11 1aa"}:
        return True
    if re.search(r"\b(?:suite|floor|unit|office|building|business\s+center|"
                 r"world\s+trade|europort|ocean\s+village|waterport|"
                 r"line\s*wall|main\s+street|queensway|glacis|bell\s+lane|"
                 r"marina\s+bay|eurocity|watergardens|canon\s+lane|"
                 r"portland\s+house|madison|sovereign|irish\s+place|"
                 r"leisure\s+island|cornwall|gibraltar)", text, re.I):
        return True
    if re.match(r"^\d", text) and "," in text or re.match(r"^\d+\s", text):
        return True
    return False


def parse_gibraltar_brands_pdf_text(
    text: Any,
    *,
    source_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse one official Gibraltar Approved Brands PDF layout."""
    raw_text = _decode_text(text).replace("\r\n", "\n").replace("\r", "\n")
    raw_text = raw_text.replace("\f", "\n\n").replace("\xa0", " ")
    if not raw_text.strip():
        raise ValidationError("empty_document_text:approved_brands_pdf")
    lines = [line for line in raw_text.splitlines() if line.strip()]
    cleaned_lines = [_clean_text(line) for line in lines]
    warnings: List[str] = []
    notes: List[str] = []
    header_lines: List[str] = []
    address_lines: List[str] = []
    websites: List[Dict[str, Any]] = []
    invalid_websites: List[str] = []
    telephone: Optional[str] = None
    document_title: Optional[str] = None
    document_entities: List[str] = []
    licences: List[Dict[str, Any]] = []
    brands: List[str] = []
    whitelabels: List[str] = []
    whitelabel_note: Optional[str] = None
    content_as_from_text: Optional[str] = None
    content_as_from_date: Optional[str] = None
    effective_note_raw: Optional[str] = None
    effective_date: Optional[str] = None
    unparsed_lines: List[str] = []
    entity_records: Dict[str, Dict[str, Any]] = {}
    entity_order: List[str] = []
    mode: Optional[str] = None
    current_entity: Optional[str] = None
    section_seen = False

    def get_entity(name: Optional[str]) -> Dict[str, Any]:
        raw_name = _clean_text(name) or _clean_text(document_title) or ""
        key = _normalize_party_name(raw_name) or raw_name.casefold()
        if key not in entity_records:
            entity_records[key] = {
                "entity_name": raw_name or None,
                "licences": [],
                "brands": [],
                "whitelabels": [],
            }
            entity_order.append(key)
        return entity_records[key]

    for original_line, line in zip(lines, cleaned_lines):
        if not line:
            continue
        content_match = _CONTENT_DATE_RE.search(line)
        if content_match:
            raw_date = content_match.group(1)
            parsed_date = _parse_ddmmyy(raw_date)
            content_as_from_text = content_as_from_text or raw_date
            if parsed_date is None:
                warnings.append(f"invalid_content_as_from_date:{raw_date}")
            else:
                content_as_from_date = content_as_from_date or parsed_date
            line = _clean_text(
                (line[:content_match.start()] + " " + line[content_match.end():])
            )
            if not line:
                continue
        if line.casefold().startswith("*whitelabels"):
            whitelabel_note = line
            notes.append(line)
            mode = None
            section_seen = True
            continue
        effective_match = _EFFECTIVE_DATE_RE.search(line)
        if effective_match:
            effective_note_raw = line
            effective_date = _parse_long_date(*effective_match.groups())
            if effective_date is None:
                warnings.append(f"invalid_effective_date:{line}")
            notes.append(line)
            mode = None
            section_seen = True
            continue
        heading_lower = line.casefold()
        if heading_lower == "licences" or (
            heading_lower.endswith(" licences")
            and "rgl" not in heading_lower
            and not heading_lower.startswith("*")
        ):
            if heading_lower == "licences":
                entity = get_entity(document_title)
            else:
                heading_entity = _clean_text(line[: -len(" licences")])
                if heading_entity and heading_entity not in document_entities:
                    document_entities.append(heading_entity)
                entity = get_entity(heading_entity)
            current_entity = entity["entity_name"]
            mode = "licences"
            section_seen = True
            continue
        if heading_lower == "brands" or (
            heading_lower.endswith(" brands")
            and "rgl" not in heading_lower
            and not heading_lower.startswith("*")
        ):
            if heading_lower == "brands":
                entity = get_entity(document_title)
            else:
                heading_entity = _clean_text(line[: -len(" brands")])
                if heading_entity and heading_entity not in document_entities:
                    document_entities.append(heading_entity)
                entity = get_entity(heading_entity)
            current_entity = entity["entity_name"]
            mode = "brands"
            section_seen = True
            continue
        if heading_lower.startswith("whitelabels"):
            current_entity = None
            mode = "whitelabels"
            section_seen = True
            continue
        if not section_seen and mode is None:
            header_lines.append(line)
            if document_title is None:
                document_title = line
                continue
            lower_header = line.casefold()
            if lower_header.startswith("telephone"):
                telephone = _clean_text(re.sub(r"^telephone\s*:?\s*", "", line, flags=re.I))
                continue
            if _looks_like_website_line(line):
                normalized = _normalize_website_url(line)
                if normalized is None:
                    invalid_websites.append(line)
                    warnings.append(f"invalid_website_value:{line}")
                else:
                    websites.append(normalized)
                continue
            if _COMPANY_SUFFIX_RE.search(line) or line.startswith("("):
                document_entities.append(line)
                continue
            if document_entities and not address_lines and not _looks_like_address_line(line):
                document_entities.append(line)
                continue
            address_lines.append(line)
            continue
        if mode == "licences":
            rgl_match = _RGL_RE.search(line)
            if rgl_match:
                digits = rgl_match.group(1)
                type_prefix = _clean_text(
                    line[:rgl_match.start()].strip(" -–—:|,()")
                )
                if not type_prefix:
                    warnings.append(f"missing_licence_type:{digits}")
                licence = {
                    "licence_type_raw": type_prefix or None,
                    "licence_type_key": _slugify_key(type_prefix) if type_prefix else None,
                    "licence_number": digits,
                    "licence_number_raw": _clean_text(rgl_match.group(0)),
                    "licence_reference": f"RGL No. {digits}",
                    "raw": line,
                    "entity_name": current_entity,
                    "source_url": source_url,
                }
                licences.append(licence)
                get_entity(current_entity)["licences"].append(licence)
            else:
                unparsed_lines.append(line)
                warnings.append(f"unparsed_licence_line:{line}")
            continue
        if mode in {"brands", "whitelabels"}:
            cells = _split_pdf_cells(original_line) or [line]
            for cell in cells:
                cleaned_cell = _clean_text(cell)
                if not cleaned_cell:
                    continue
                if cleaned_cell.casefold().startswith("*whitelabels"):
                    whitelabel_note = cleaned_cell
                    notes.append(cleaned_cell)
                    continue
                if cleaned_cell == "Brands" or cleaned_cell.casefold().startswith("whitelabels"):
                    continue
                if mode == "brands":
                    brands.append(cleaned_cell)
                    get_entity(current_entity)["brands"].append(cleaned_cell)
                else:
                    whitelabels.append(cleaned_cell)
                    get_entity(current_entity)["whitelabels"].append(cleaned_cell)
            continue
        # Unknown non-header content outside a section.
        unparsed_lines.append(line)
        warnings.append(f"unparsed_line:{line}")

    if document_title is None:
        document_title = header_lines[0] if header_lines else None
    brands = _dedupe_strings(brands, casefold=True)
    whitelabels = _dedupe_strings(whitelabels, casefold=True)
    # De-duplicate normalized websites preserving header order. Only URL lines
    # in the holder header are websites; brand-list text never creates domains.
    deduped_websites: List[Dict[str, Any]] = []
    seen_websites: set = set()
    for normalized in websites:
        key = (
            normalized["host"],
            normalized["path"],
            normalized["query"],
            normalized["fragment"],
        )
        if key in seen_websites:
            continue
        seen_websites.add(key)
        deduped_websites.append(normalized)
    websites = deduped_websites
    if not licences and not brands and not whitelabels and not header_lines:
        raise ValidationError("unexpected_document:approved_brands_pdf")
    if not section_seen and not licences:
        warnings.append("no_licences_or_brands_sections_found")
    entities: List[Dict[str, Any]] = []
    for key in entity_order:
        record = entity_records[key]
        record_licences = record.get("licences") or []
        record_brands = _dedupe_strings(record.get("brands") or [], casefold=True)
        record_whitelabels = _dedupe_strings(record.get("whitelabels") or [], casefold=True)
        if not (record_licences or record_brands or record_whitelabels):
            continue
        entities.append({
            "entity_name": record.get("entity_name") or document_title,
            "licences": record_licences,
            "brands": record_brands,
            "whitelabels": record_whitelabels,
        })
    if not entities:
        entities.append({
            "entity_name": document_title,
            "licences": licences,
            "brands": brands,
            "whitelabels": whitelabels,
        })
    raw_dedupe = {
        "document_title": document_title,
        "header_lines": header_lines,
        "document_entities": _dedupe_strings(document_entities, casefold=True),
        "address": ", ".join(address_lines) if address_lines else None,
        "telephone": telephone,
        "websites": [
            {
                "host": item["host"],
                "path": item["path"],
                "query": item["query"],
                "fragment": item["fragment"],
            }
            for item in websites
        ],
        "licences": [
            {
                "licence_type_raw": item.get("licence_type_raw"),
                "licence_number": item.get("licence_number"),
                "entity_name": item.get("entity_name"),
            }
            for item in licences
        ],
        "brands": brands,
        "whitelabels": whitelabels,
        "entity_names": [item.get("entity_name") for item in entities],
    }
    return {
        "document_title": document_title,
        "header_lines": header_lines,
        "document_entities": _dedupe_strings(document_entities, casefold=True),
        "address_lines": address_lines,
        "address": ", ".join(address_lines) if address_lines else None,
        "telephone": telephone,
        "websites": websites,
        "invalid_websites": _dedupe_strings(invalid_websites),
        "licences": licences,
        "brands": brands,
        "whitelabels": whitelabels,
        "whitelabel_note": whitelabel_note,
        "entities": entities,
        "content_as_from_text": content_as_from_text,
        "content_as_from_date": content_as_from_date,
        "effective_note_raw": effective_note_raw,
        "effective_date": effective_date,
        "notes": _dedupe_strings(notes),
        "unparsed_lines": _dedupe_strings(unparsed_lines),
        "warnings": sorted(set(warnings)),
        "data_sha256": _sha256_json(raw_dedupe),
        "brands_status": (
            "brands_published"
            if (brands or whitelabels)
            else "brands_not_published"
        ),
    }


parse_gibraltar_approved_brands_pdf = parse_gibraltar_brands_pdf_text


# ---------------------------------------------------------------------------
# Source payload parsing and canonical hashing
# ---------------------------------------------------------------------------

def _normalize_pdf_document_entry(
    entry: Any,
    *,
    url: str,
) -> Dict[str, Any]:
    if isinstance(entry, str):
        entry = {"text": entry}
    elif isinstance(entry, (bytes, bytearray)):
        entry = {"pdf_bytes": bytes(entry)}
    if not isinstance(entry, dict):
        raise ValidationError(f"invalid_document_entry:approved_brands_pdf:{url}")
    if entry.get("status") in {"unavailable", "fetch_failed", "failed"}:
        return {
            "url": url,
            "status": _clean_text(entry.get("status")) or "unavailable",
            "reason": _clean_text(entry.get("reason")) or "unavailable",
            "sha256": None,
            "byte_length": entry.get("byte_length"),
            "content_type": entry.get("content_type"),
            "http_status": entry.get("http_status"),
            "page_count": entry.get("page_count"),
            "extraction_mode": None,
            "text": None,
            "pdf_bytes": None,
            "parsed": None,
        }
    text_value = None
    for key in ("text", "layout_text", "pdf_text"):
        if entry.get(key) is not None:
            text_value = entry.get(key)
            break
    raw_bytes: Optional[bytes] = None
    if text_value is None:
        pdf_value = entry.get("pdf_bytes")
        if pdf_value is None:
            pdf_value = entry.get("bytes")
        if isinstance(pdf_value, str):
            try:
                pdf_value = base64.b64decode(pdf_value, validate=True)
            except Exception as exc:  # noqa: BLE001
                raise ValidationError(
                    f"invalid_pdf_bytes:approved_brands_pdf:{url}"
                ) from exc
        if isinstance(pdf_value, (bytes, bytearray)):
            raw_bytes = bytes(pdf_value)
        elif pdf_value is not None:
            raise ValidationError(
                f"invalid_pdf_bytes:approved_brands_pdf:{url}"
            )
    extracted_page_count: Optional[int] = None
    if text_value is not None:
        text = _decode_text(text_value)
        extraction_mode = _clean_text(entry.get("extraction_mode")) or "provided_text"
    elif raw_bytes is not None:
        extraction_mode = _clean_text(entry.get("extraction_mode")) or "layout"
        if not raw_bytes.lstrip().startswith(b"%PDF-"):
            raise ValidationError(f"invalid_pdf_payload:approved_brands_pdf:{url}")
        try:
            text, extracted_page_count = _extract_pdf_text(
                raw_bytes, layout=extraction_mode == "layout"
            )
        except SourceUnavailable as exc:
            raise ValidationError(
                f"pdf_extraction_failed:approved_brands_pdf:{url}:{exc}"
            ) from exc
    else:
        raise ValidationError(f"missing_document_text:approved_brands_pdf:{url}")
    sha256 = _clean_text(entry.get("sha256")).lower()
    if not sha256 and raw_bytes is not None:
        sha256 = _sha256_bytes(raw_bytes)
    byte_length = entry.get("byte_length")
    if byte_length is None and raw_bytes is not None:
        byte_length = len(raw_bytes)
    try:
        byte_length_int = int(byte_length) if byte_length is not None else None
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid_byte_length:approved_brands_pdf:{url}") from exc
    page_count = entry.get("page_count")
    if page_count is None:
        page_count = extracted_page_count
    try:
        page_count_int = int(page_count) if page_count is not None else None
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid_page_count:approved_brands_pdf:{url}") from exc
    http_status = entry.get("http_status")
    try:
        http_status_int = int(http_status) if http_status is not None else None
    except (TypeError, ValueError):
        http_status_int = None
    return {
        "url": url,
        "status": "provided",
        "reason": None,
        "text": text,
        "pdf_bytes": raw_bytes,
        "sha256": sha256 or None,
        "byte_length": byte_length_int,
        "content_type": _clean_text(entry.get("content_type")) or None,
        "http_status": http_status_int,
        "page_count": page_count_int,
        "extraction_mode": extraction_mode,
        "parsed": None,
    }


def _normalize_register_page_entry(
    payload: Dict[str, Any],
    *,
    source_url: str,
) -> Dict[str, Any]:
    raw_entry: Any = None
    if isinstance(payload.get("page"), (dict, str, bytes, bytearray)):
        raw_entry = payload.get("page")
    elif isinstance(payload.get("register_page"), (dict, str, bytes, bytearray)):
        raw_entry = payload.get("register_page")
    elif isinstance(payload.get("html"), (str, bytes, bytearray)):
        raw_entry = {"html": payload.get("html")}
        if payload.get("url"):
            raw_entry["url"] = payload.get("url")
    if raw_entry is None:
        raise ValidationError("missing_page:register_page")
    if isinstance(raw_entry, (str, bytes, bytearray)):
        html_text = _decode_text(raw_entry)
        meta: Dict[str, Any] = {}
    elif isinstance(raw_entry, dict):
        html_value = None
        for key in ("html", "content", "body"):
            if raw_entry.get(key) is not None:
                html_value = raw_entry.get(key)
                break
        if html_value is None:
            raise ValidationError("missing_html:register_page")
        html_text = _decode_text(html_value)
        meta = raw_entry
    else:
        raise ValidationError("invalid_page:register_page")
    if not html_text.strip():
        raise ValidationError("empty_page:register_page")
    raw_url = _clean_text(meta.get("url")) or source_url
    try:
        host = (urlsplit(raw_url).hostname or "").lower().rstrip(".")
    except ValueError:
        host = ""
    if host not in _OFFICIAL_HOSTS:
        raise ValidationError(f"unexpected_page_host:register_page:{host}")
    html_bytes = html_text.encode("utf-8")
    byte_length = meta.get("byte_length")
    try:
        byte_length = int(byte_length) if byte_length is not None else len(html_bytes)
    except (TypeError, ValueError):
        byte_length = len(html_bytes)
    http_status = meta.get("http_status")
    try:
        http_status = int(http_status) if http_status is not None else None
    except (TypeError, ValueError):
        http_status = None
    return {
        "url": raw_url,
        "html": html_text,
        "sha256": _clean_text(meta.get("sha256")) or _sha256_bytes(html_bytes),
        "byte_length": byte_length,
        "content_type": _clean_text(meta.get("content_type")) or None,
        "http_status": http_status,
    }


def parse_gibraltar_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url = _clean_text(payload.get("source_url")) or GIBRALTAR_REGISTER_URL
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    page_entry = _normalize_register_page_entry(payload, source_url=source_url)
    page = parse_gibraltar_licence_holders_html(
        page_entry["html"], source_url=page_entry["url"]
    )
    raw_documents = payload.get("documents")
    if raw_documents is None:
        raw_documents = {}
    if isinstance(raw_documents, list):
        docs_by_url: Dict[str, Any] = {}
        for entry in raw_documents:
            if isinstance(entry, dict) and entry.get("url"):
                docs_by_url[_canonical_url(entry.get("url"))] = entry
        raw_documents = docs_by_url
    if not isinstance(raw_documents, dict):
        raise ValidationError("invalid_payload:documents")
    docs_canonical: Dict[str, Any] = {
        _canonical_url(key): value for key, value in raw_documents.items()
    }
    docs_by_basename: Dict[str, Any] = {}
    for key, value in docs_canonical.items():
        basename = unquote(str(key).rsplit("/", 1)[-1]).casefold()
        if basename:
            docs_by_basename.setdefault(basename, value)
    documents: Dict[str, Dict[str, Any]] = {}
    warnings: List[str] = list(page.get("warnings") or [])
    parsed_by_url: Dict[str, Optional[Dict[str, Any]]] = {}
    for url in page.get("approved_brands_pdf_urls") or []:
        canonical = _canonical_url(url)
        if canonical in parsed_by_url:
            continue
        if canonical not in docs_canonical:
            basename = unquote(canonical.rsplit("/", 1)[-1]).casefold()
            if basename in docs_by_basename:
                docs_canonical[canonical] = docs_by_basename[basename]
        if canonical not in docs_canonical:
            parsed_by_url[canonical] = None
            warnings.append(f"approved_brands_document_missing:{canonical}")
            continue
        try:
            doc_entry = _normalize_pdf_document_entry(
                docs_canonical[canonical], url=canonical
            )
        except (ValidationError, SourceUnavailable) as exc:
            reason = str(exc)
            documents[canonical] = {
                "url": canonical,
                "status": "invalid_document",
                "reason": reason,
                "sha256": None,
                "byte_length": None,
                "content_type": None,
                "http_status": None,
                "page_count": None,
                "extraction_mode": None,
                "content_as_from_text": None,
                "content_as_from_date": None,
            }
            parsed_by_url[canonical] = None
            warnings.append(f"approved_brands_document_invalid:{canonical}:{reason}")
            continue
        if doc_entry["status"] != "provided":
            documents[canonical] = {
                "url": canonical,
                "status": doc_entry["status"],
                "reason": doc_entry["reason"],
                "sha256": doc_entry.get("sha256"),
                "byte_length": doc_entry.get("byte_length"),
                "content_type": doc_entry.get("content_type"),
                "http_status": doc_entry.get("http_status"),
                "page_count": doc_entry.get("page_count"),
                "extraction_mode": doc_entry.get("extraction_mode"),
                "content_as_from_text": None,
                "content_as_from_date": None,
            }
            parsed_by_url[canonical] = None
            warnings.append(
                f"approved_brands_document_unavailable:{canonical}:{doc_entry['reason']}"
            )
            continue
        try:
            parsed_pdf = parse_gibraltar_brands_pdf_text(
                doc_entry["text"], source_url=canonical
            )
        except ValidationError as exc:
            reason = str(exc)
            status = "empty_document" if "empty_document_text" in reason else "parse_failed"
            documents[canonical] = {
                "url": canonical,
                "status": status,
                "reason": reason,
                "sha256": doc_entry.get("sha256"),
                "byte_length": doc_entry.get("byte_length"),
                "content_type": doc_entry.get("content_type"),
                "http_status": doc_entry.get("http_status"),
                "page_count": doc_entry.get("page_count"),
                "extraction_mode": doc_entry.get("extraction_mode"),
                "content_as_from_text": None,
                "content_as_from_date": None,
            }
            parsed_by_url[canonical] = None
            warnings.append(f"approved_brands_document_{status}:{canonical}:{reason}")
            continue
        doc_entry["parsed"] = parsed_pdf
        documents[canonical] = {
            "url": canonical,
            "status": "parsed",
            "reason": None,
            "sha256": doc_entry.get("sha256"),
            "byte_length": doc_entry.get("byte_length"),
            "content_type": doc_entry.get("content_type"),
            "http_status": doc_entry.get("http_status"),
            "page_count": doc_entry.get("page_count"),
            "extraction_mode": doc_entry.get("extraction_mode"),
            "document_title": parsed_pdf.get("document_title"),
            "address": parsed_pdf.get("address"),
            "telephone": parsed_pdf.get("telephone"),
            "websites": list(parsed_pdf.get("websites") or []),
            "invalid_websites": list(parsed_pdf.get("invalid_websites") or []),
            "licence_count": len(parsed_pdf.get("licences") or []),
            "brand_count": len(parsed_pdf.get("brands") or []),
            "whitelabel_count": len(parsed_pdf.get("whitelabels") or []),
            "content_as_from_text": parsed_pdf.get("content_as_from_text"),
            "content_as_from_date": parsed_pdf.get("content_as_from_date"),
            "effective_note_raw": parsed_pdf.get("effective_note_raw"),
            "effective_date": parsed_pdf.get("effective_date"),
            "brands_status": parsed_pdf.get("brands_status"),
            "data_sha256": parsed_pdf.get("data_sha256"),
            "warnings": list(parsed_pdf.get("warnings") or []),
        }
        parsed_by_url[canonical] = parsed_pdf
        for warning in parsed_pdf.get("warnings") or []:
            warnings.append(f"approved_brands_document:{canonical}:{warning}")
    if len(docs_canonical) > len(documents):
        extra = sorted(set(docs_canonical) - set(documents))
        for url in extra:
            warnings.append(f"unused_document:{url}")

    entries: List[Dict[str, Any]] = []
    for entry in page.get("entries") or []:
        item = copy.deepcopy(entry)
        pdf_url = item.get("approved_brands_pdf_url")
        canonical = _canonical_url(pdf_url) if pdf_url else None
        parsed_pdf = parsed_by_url.get(canonical) if canonical else None
        doc_meta = documents.get(canonical) if canonical else None
        item["approved_brands_pdf_url"] = canonical
        item["approved_brands_document_status"] = (
            doc_meta.get("status") if doc_meta else (
                "not_listed" if not canonical else "missing"
            )
        )
        item["approved_brands_document_reason"] = (
            doc_meta.get("reason") if doc_meta else (
                None if not canonical else "document_missing"
            )
        )
        if parsed_pdf:
            item.update({
                "pdf_document_title": parsed_pdf.get("document_title"),
                "pdf_header_lines": list(parsed_pdf.get("header_lines") or []),
                "pdf_document_entities": list(parsed_pdf.get("document_entities") or []),
                "address": parsed_pdf.get("address"),
                "address_lines": list(parsed_pdf.get("address_lines") or []),
                "telephone": parsed_pdf.get("telephone"),
                "websites": list(parsed_pdf.get("websites") or []),
                "invalid_websites": list(parsed_pdf.get("invalid_websites") or []),
                "licences": [
                    dict(licence) for licence in parsed_pdf.get("licences") or []
                ],
                "brand_names": list(parsed_pdf.get("brands") or []),
                "whitelabel_names": list(parsed_pdf.get("whitelabels") or []),
                "whitelabel_note": parsed_pdf.get("whitelabel_note"),
                "brands_by_entity": list(parsed_pdf.get("entities") or []),
                "content_as_from_text": parsed_pdf.get("content_as_from_text"),
                "content_as_from_date": parsed_pdf.get("content_as_from_date"),
                "effective_note_raw": parsed_pdf.get("effective_note_raw"),
                "effective_date": parsed_pdf.get("effective_date"),
                "pdf_notes": list(parsed_pdf.get("notes") or []),
                "pdf_warnings": list(parsed_pdf.get("warnings") or []),
                "pdf_data_sha256": parsed_pdf.get("data_sha256"),
            })
        else:
            item.update({
                "pdf_document_title": None,
                "pdf_header_lines": [],
                "pdf_document_entities": [],
                "address": None,
                "address_lines": [],
                "telephone": None,
                "websites": [],
                "invalid_websites": [],
                "licences": [],
                "brand_names": [],
                "whitelabel_names": [],
                "whitelabel_note": None,
                "brands_by_entity": [],
                "content_as_from_text": None,
                "content_as_from_date": None,
                "effective_note_raw": None,
                "effective_date": None,
                "pdf_notes": [],
                "pdf_warnings": [],
                "pdf_data_sha256": None,
            })
        entries.append(item)
    document_meta = {
        "url": page_entry["url"],
        "sha256": page_entry["sha256"],
        "byte_length": page_entry["byte_length"],
        "content_type": page_entry["content_type"],
        "http_status": page_entry["http_status"],
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "title": page.get("title"),
        "meta_description": page.get("meta_description"),
        "as_of_text": page.get("as_of_text"),
        "as_of_date": page.get("as_of_date"),
        "as_of_source": page.get("as_of_source"),
        "page": {
            key: value
            for key, value in page_entry.items()
            if key != "html"
        },
        "page_html": page_entry["html"],
        "document": document_meta,
        "documents": {
            "register_page": document_meta,
            "approved_brands_pdf": documents,
        },
        "register_page": page,
        "sections": page.get("sections") or [],
        "entries": entries,
        "rows": entries,
        "operators": entries,
        "excluded_entries": page.get("excluded_entries") or [],
        "approved_brands_pdf_urls": page.get("approved_brands_pdf_urls") or [],
        "entry_count": len(entries),
        "operator_count": len(entries),
        "excluded_entry_count": page.get("excluded_entry_count") or 0,
        "warnings": sorted(set(warnings)),
    }


def _canonical_pdf_for_hash(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "status": entry.get("approved_brands_document_status"),
        "title": entry.get("pdf_document_title"),
        "address": entry.get("address"),
        "telephone": entry.get("telephone"),
        "websites": [
            {
                "host": item.get("host"),
                "path": item.get("path"),
                "query": item.get("query"),
                "fragment": item.get("fragment"),
                "website_raw": item.get("website_raw"),
            }
            for item in sorted(
                entry.get("websites") or [],
                key=lambda x: (
                    str(x.get("host") or ""),
                    str(x.get("path") or ""),
                    str(x.get("query") or ""),
                    str(x.get("fragment") or ""),
                ),
            )
        ],
        "licences": [
            {
                "licence_type_raw": item.get("licence_type_raw"),
                "licence_number": item.get("licence_number"),
                "entity_name": item.get("entity_name"),
            }
            for item in sorted(
                entry.get("licences") or [],
                key=lambda x: (
                    str(x.get("licence_number") or ""),
                    str(x.get("licence_type_raw") or ""),
                    str(x.get("entity_name") or ""),
                ),
            )
        ],
        "brands": sorted(set(entry.get("brand_names") or []), key=str.casefold),
        "whitelabels": sorted(
            set(entry.get("whitelabel_names") or []), key=str.casefold
        ),
        "whitelabel_note": entry.get("whitelabel_note"),
        "effective_date": entry.get("effective_date"),
        "effective_note_raw": entry.get("effective_note_raw"),
    }


def _canonical_operator_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "section_key": entry.get("section_key"),
        "row_number": entry.get("row_number"),
        "operator_name": entry.get("operator_name"),
        "legal_name": entry.get("legal_name"),
        "aliases": sorted(set(entry.get("aliases") or []), key=str.casefold),
        "trading_names": sorted(
            set(entry.get("trading_names") or []), key=str.casefold
        ),
        "former_names": sorted(
            set(entry.get("former_names") or []), key=str.casefold
        ),
        "licence_types": sorted(
            set(entry.get("licence_types") or []), key=str.casefold
        ),
        "licence_type_keys": sorted(
            set(entry.get("licence_type_keys") or [])
        ),
        "approved_brands_pdf_url": entry.get("approved_brands_pdf_url"),
        "pdf": _canonical_pdf_for_hash(entry),
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    entries = [
        _canonical_operator_entry(entry)
        for entry in (source.get("entries") or source.get("operators") or [])
        if isinstance(entry, dict)
    ]
    entries.sort(key=lambda item: (
        str(item.get("section_key") or ""),
        int(item.get("row_number") or 0),
        str(item.get("operator_name") or "").casefold(),
        _sha256_json(item),
    ))
    return {
        "scope": {
            "included_sections": list(INCLUDED_SECTIONS),
            "excluded_sections": list(EXCLUDED_SECTIONS),
        },
        "operators": entries,
    }


def compute_gibraltar_content_hash(
    source: Dict[str, Any],
) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        key: _sha256_json(value) for key, value in bundle.items()
    }
    return _sha256_json(bundle), component_hashes


# ---------------------------------------------------------------------------
# Index construction
# ---------------------------------------------------------------------------

def _derive_counts_from_index(index: Dict[str, Any]) -> Dict[str, int]:
    operators = [
        item for item in index.get("operators") or [] if isinstance(item, dict)
    ]
    licences = [
        item for item in index.get("licences") or [] if isinstance(item, dict)
    ]
    links = [
        item for item in index.get("licence_domains") or []
        if isinstance(item, dict)
    ]
    domains = [
        item for item in index.get("domains") or [] if isinstance(item, dict)
    ]
    documents = (
        index.get("documents")
        if isinstance(index.get("documents"), dict)
        else {}
    )
    pdf_docs = (
        documents.get("approved_brands_pdf")
        if isinstance(documents.get("approved_brands_pdf"), dict)
        else {}
    )
    referenced_pdf_urls = {
        str(item.get("approved_brands_pdf_url"))
        for item in operators
        if item.get("approved_brands_pdf_url")
    }
    unique_brands = {
        str(brand).casefold()
        for item in operators
        for brand in (item.get("brand_names") or [])
        if str(brand).strip()
    }
    unique_whitelabels = {
        str(brand).casefold()
        for item in operators
        for brand in (item.get("whitelabel_names") or [])
        if str(brand).strip()
    }
    unique_websites = {
        (
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("query") or ""),
            str(item.get("fragment") or ""),
        )
        for item in links
    }
    return {
        "raw_operator_entries": int(
            sum(
                int(section.get("row_count") or 0)
                for section in index.get("sections") or []
                if isinstance(section, dict)
            )
            or len(operators)
        ),
        "included_operator_entries": len(operators),
        "excluded_operator_entries": int(
            index.get("excluded_entry_count")
            or sum(
                int(section.get("row_count") or 0)
                for section in index.get("sections") or []
                if isinstance(section, dict) and section.get("excluded")
            )
        ),
        "operators": len(operators),
        "licences": len(licences),
        "operators_with_rgl_licences": sum(
            1 for item in operators if item.get("licence_ids")
        ),
        "operators_without_rgl_licences": sum(
            1 for item in operators if not item.get("licence_ids")
        ),
        "operators_with_multiple_licences": sum(
            1 for item in operators if int(item.get("licence_count") or 0) > 1
        ),
        "b2c_remote_operators": sum(
            1 for item in operators if item.get("section_key") == "b2c_remote"
        ),
        "b2c_non_remote_operators": sum(
            1 for item in operators
            if item.get("section_key") == "b2c_non_remote"
        ),
        "b2b_remote_operators": sum(
            1 for item in operators if item.get("section_key") == "b2b_remote"
        ),
        "holders_with_approved_brands_pdf": sum(
            1 for item in operators if item.get("approved_brands_pdf_url")
        ),
        "holders_without_approved_brands_pdf": sum(
            1 for item in operators if not item.get("approved_brands_pdf_url")
        ),
        "approved_brands_documents": len(pdf_docs),
        "approved_brands_documents_referenced": len(referenced_pdf_urls),
        "documents_with_text": sum(
            1
            for meta in pdf_docs.values()
            if isinstance(meta, dict) and meta.get("status") == "parsed"
        ),
        "documents_without_text": sum(
            1
            for meta in pdf_docs.values()
            if isinstance(meta, dict) and meta.get("status") != "parsed"
        ),
        "holders_with_parsed_document": sum(
            1 for item in operators
            if item.get("approved_brands_document_status") == "parsed"
        ),
        "holders_with_document_empty": sum(
            1 for item in operators
            if item.get("approved_brands_document_status") == "empty_document"
        ),
        "holders_with_document_unavailable": sum(
            1
            for item in operators
            if item.get("approved_brands_document_status") in {
                "unavailable", "fetch_failed", "failed", "invalid_document",
                "parse_failed", "missing",
            }
        ),
        "holders_with_document_not_listed": sum(
            1 for item in operators
            if item.get("approved_brands_document_status") == "not_listed"
        ),
        "brand_entries": sum(
            len(item.get("brand_names") or []) for item in operators
        ),
        "unique_brands": len(unique_brands),
        "whitelabel_entries": sum(
            len(item.get("whitelabel_names") or []) for item in operators
        ),
        "unique_whitelabels": len(unique_whitelabels),
        "holders_with_brands": sum(
            1 for item in operators if item.get("brand_names")
        ),
        "holders_with_whitelabels": sum(
            1 for item in operators if item.get("whitelabel_names")
        ),
        "holders_with_website": sum(
            1 for item in operators if item.get("websites")
        ),
        "holders_without_website": sum(
            1 for item in operators if not item.get("websites")
        ),
        "licence_domains": len(links),
        "unique_domains": len(domains),
        "unique_websites": len(unique_websites),
        "domains_with_multiple_operators": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "domains_with_multiple_holders": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "operators_with_review_required": sum(
            1 for item in operators if item.get("review_required")
        ),
        "licences_with_review_required": sum(
            1 for item in licences if item.get("review_required")
        ),
        "invalid_website_links": sum(
            len(item.get("invalid_websites") or []) for item in operators
        ),
    }


def build_gibraltar_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    entries = [
        copy.deepcopy(entry)
        for entry in (source.get("entries") or source.get("operators") or [])
        if isinstance(entry, dict)
    ]
    if not entries:
        raise ValidationError("empty_register:register_page")
    source_url = (
        _clean_text((source.get("document") or {}).get("url"))
        or _clean_text(source.get("source_url"))
        or GIBRALTAR_REGISTER_URL
    )
    warnings: List[str] = list(source.get("warnings") or [])
    source_documents = copy.deepcopy(source.get("documents") or {})
    documents = {
        "register_page": source_documents.get("register_page")
        or source.get("document")
        or {},
        "approved_brands_pdf": source_documents.get("approved_brands_pdf") or {},
    }

    operators_by_id: Dict[str, Dict[str, Any]] = {}
    licences: List[Dict[str, Any]] = []
    licence_domains: List[Dict[str, Any]] = []
    seen_operator_ids: set = set()
    seen_licence_ids: set = set()
    seen_link_ids: set = set()

    for entry in entries:
        section_key = _clean_text(entry.get("section_key"))
        if section_key not in INCLUDED_SECTIONS:
            continue
        row_number_raw = entry.get("row_number")
        try:
            row_number = int(row_number_raw)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"invalid_row_number:{section_key}:{row_number_raw}"
            ) from exc
        if row_number <= 0:
            raise ValidationError(f"invalid_row_number:{section_key}:{row_number_raw}")
        parsed_name = _parse_holder_name(entry.get("operator_name") or "")
        operator_name = parsed_name["operator_name"]
        if not operator_name:
            raise ValidationError(
                f"empty_identifier:register_page:operator_name:{section_key}:{row_number}"
            )
        operator_normalized = parsed_name["operator_name_normalized"]
        operator_id = _stable_id(
            "gi-operator", f"{section_key}|{operator_normalized}|{row_number}"
        )
        if operator_id in seen_operator_ids:
            raise ValidationError(f"duplicate_identifier:operators:{operator_id}")
        seen_operator_ids.add(operator_id)
        pdf_url = _clean_text(entry.get("approved_brands_pdf_url")) or None
        pdf_status = _clean_text(
            entry.get("approved_brands_document_status")
        ) or ("not_listed" if not pdf_url else "missing")
        source_row_index = entry.get("source_row_index") or len(operators_by_id) + 1
        context = f"{section_key}:{row_number}:{operator_name}"

        review_reasons: List[str] = []
        holder_warnings: List[str] = []
        if pdf_url and pdf_status == "parsed":
            if not entry.get("licences"):
                holder_warnings.append(f"no_licences_parsed_from_pdf:{context}")
                review_reasons.append("no_licences_parsed_from_pdf")
            for licence in entry.get("licences") or []:
                if not licence.get("licence_type_raw"):
                    holder_warnings.append(
                        f"missing_licence_type:{context}:{licence.get('licence_number')}"
                    )
                    review_reasons.append("missing_licence_type")
            if section_key in {"b2c_remote", "b2c_non_remote"} and not entry.get("brand_names") and not entry.get("whitelabel_names"):
                holder_warnings.append(
                    f"no_brands_published_in_approved_brands_pdf:{context}"
                )
                review_reasons.append("no_brands_published")
            for warning in entry.get("pdf_warnings") or []:
                if warning.startswith("invalid_content_as_from_date:"):
                    holder_warnings.append(f"{warning}:{context}")
                    review_reasons.append("invalid_content_as_from_date")
                elif warning.startswith("invalid_effective_date:"):
                    holder_warnings.append(f"{warning}:{context}")
                    review_reasons.append("invalid_effective_date")
                elif warning.startswith("invalid_website_value:"):
                    holder_warnings.append(f"{warning}:{context}")
                    review_reasons.append("invalid_website_value")
                elif warning.startswith("missing_licence_type:"):
                    pass
                elif warning.startswith("unparsed_"):
                    holder_warnings.append(f"{warning}:{context}")
                    review_reasons.append("unparsed_pdf_content")
        elif pdf_url:
            if pdf_status == "empty_document":
                holder_warnings.append(
                    f"approved_brands_pdf_empty:{context}:{pdf_url}"
                )
                review_reasons.append("approved_brands_pdf_empty")
            elif pdf_status == "missing":
                holder_warnings.append(
                    f"approved_brands_document_missing:{context}:{pdf_url}"
                )
                review_reasons.append("approved_brands_document_missing")
            elif pdf_status == "not_listed":
                pass
            elif pdf_status in {"unavailable", "fetch_failed", "failed"}:
                holder_warnings.append(
                    f"approved_brands_pdf_unavailable:{context}:{pdf_url}"
                )
                review_reasons.append("approved_brands_pdf_unavailable")
            else:
                holder_warnings.append(
                    f"approved_brands_pdf_{pdf_status}:{context}:{pdf_url}"
                )
                review_reasons.append(f"approved_brands_pdf_{pdf_status}")
        else:
            holder_warnings.append(
                f"approved_brands_pdf_not_listed:{context}"
            )

        parsed_licences: List[Dict[str, Any]] = []
        operator_licence_ids: List[str] = []
        operator_licence_numbers: List[str] = []
        for licence_index, licence in enumerate(entry.get("licences") or [], 1):
            digits = _clean_text(licence.get("licence_number"))
            if not digits:
                holder_warnings.append(
                    f"invalid_licence_number:{context}:{licence_index}"
                )
                review_reasons.append("invalid_licence_number")
                continue
            licence_type_raw = _clean_text(licence.get("licence_type_raw")) or None
            licence_type_key = _clean_text(
                licence.get("licence_type_key")
            ) or _slugify_key(licence_type_raw)
            entity_name = _clean_text(licence.get("entity_name")) or None
            licence_id = _stable_id(
                "gi-licence",
                f"{operator_id}|{digits}|{licence_type_raw or ''}|{entity_name or ''}",
            )
            if licence_id in seen_licence_ids:
                holder_warnings.append(
                    f"duplicate_licence_identifier:{context}:{digits}"
                )
                review_reasons.append("duplicate_licence_identifier")
                continue
            seen_licence_ids.add(licence_id)
            scope = (
                "b2b"
                if (
                    "b2b" in (licence_type_raw or "").casefold()
                    or "gambling services" in (licence_type_raw or "").casefold()
                    or "software supplier" in (licence_type_raw or "").casefold()
                )
                else "b2c"
            )
            licence_review = []
            if not licence_type_raw:
                licence_review.append("missing_licence_type")
            licence_record = {
                "licence_id": licence_id,
                "record_type": "rgl_licence",
                "operator_id": operator_id,
                "operator_name": operator_name,
                "holder_name": operator_name,
                "operator_name_normalized": operator_normalized,
                "entity_name": entity_name,
                "section_key": section_key,
                "section_title": SECTION_TITLES.get(section_key),
                "row_number": row_number,
                "source_row_index": source_row_index,
                "licence_type_raw": licence_type_raw,
                "licence_type_key": licence_type_key,
                "licence_scope": scope,
                "license_number": digits,
                "licence_number": digits,
                "licence_number_raw": licence.get("licence_number_raw"),
                "licence_reference": licence.get("licence_reference")
                or f"RGL No. {digits}",
                "raw": licence.get("raw"),
                "status": "listed",
                "status_text": (
                    "Published in the Gibraltar Gambling Division Register of "
                    "Licence Holders and Approved Brands PDF"
                ),
                "brand_names": list(entry.get("brand_names") or []),
                "whitelabel_names": list(entry.get("whitelabel_names") or []),
                "source_url": source_url,
                "document_url": pdf_url,
                "document_title": entry.get("pdf_document_title"),
                "content_as_from_text": entry.get("content_as_from_text"),
                "content_as_from_date": entry.get("content_as_from_date"),
                "effective_note_raw": entry.get("effective_note_raw"),
                "effective_date": entry.get("effective_date"),
                "review_required": bool(licence_review),
                "review_reasons": sorted(set(licence_review)),
            }
            parsed_licences.append(licence_record)
            operator_licence_ids.append(licence_id)
            operator_licence_numbers.append(digits)
            licences.append(licence_record)

        websites: List[Dict[str, Any]] = []
        for website_index, website in enumerate(entry.get("websites") or [], 1):
            host = _clean_text(website.get("host")).lower().rstrip(".")
            domain = _clean_text(website.get("domain")).lower().rstrip(".")
            if not host or not domain:
                warnings.append(f"invalid_domain:{context}")
                continue
            expected = host[4:] if host.startswith("www.") else host
            if expected != domain:
                raise ValidationError(
                    f"domain_mismatch:operators:{operator_id}:{host}:{domain}"
                )
            path = _clean_text(website.get("path"))
            if path and not path.startswith("/"):
                path = "/" + path
            query = _clean_text(website.get("query"))
            fragment = _clean_text(website.get("fragment"))
            link_id = _stable_id(
                "gi-holder-website",
                "|".join([operator_id, host, path, query, fragment]),
            )
            if link_id in seen_link_ids:
                holder_warnings.append(
                    f"duplicate_website_value:{context}:{website.get('website_raw')}"
                )
                continue
            seen_link_ids.add(link_id)
            link = {
                "link_id": link_id,
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": operator_normalized,
                "licence_id": (
                    parsed_licences[0]["licence_id"] if parsed_licences else None
                ),
                "licence_ids": list(operator_licence_ids),
                "licence_numbers": list(operator_licence_numbers),
                "section_key": section_key,
                "section_title": SECTION_TITLES.get(section_key),
                "row_number": row_number,
                "source_row_index": source_row_index,
                "website_raw": _clean_text(website.get("website_raw")),
                "url": _clean_text(website.get("url")),
                "scheme": _clean_text(website.get("scheme")).lower() or "https",
                "host": host,
                "domain": domain,
                "subdomain": _clean_text(website.get("subdomain")).lower(),
                "path": path,
                "query": query,
                "fragment": fragment,
                "source_url": pdf_url or source_url,
                "source_context": "approved_brands_pdf_holder_website",
                "domain_scope": "holder_website_published_in_pdf",
                "brand_domain_established": False,
                "website_index": website_index,
            }
            websites.append(link)
            licence_domains.append(link)

        domain_names = sorted({item["domain"] for item in websites})
        website_status = (
            "holder_websites_published_in_pdf"
            if websites
            else (
                "document_no_text"
                if pdf_status == "empty_document"
                else (
                    "document_unavailable"
                    if pdf_status in {
                        "unavailable", "fetch_failed", "failed",
                        "invalid_document", "parse_failed", "missing",
                    }
                    else ("not_listed" if not pdf_url else "no_website_published_in_pdf")
                )
            )
        )
        entity_names = _dedupe_strings(
            [
                *(entry.get("pdf_document_entities") or []),
                *(name for name in [entry.get("pdf_document_title")] if name),
            ],
            casefold=True,
        )
        operator_variants = _dedupe_strings(
            [
                operator_name,
                parsed_name["legal_name"],
                *(parsed_name["aliases"] or []),
                *(parsed_name["trading_names"] or []),
                *(parsed_name["former_names"] or []),
                *(entry.get("pdf_document_entities") or []),
                *(name for name in [entry.get("pdf_document_title")] if name),
            ],
            casefold=True,
        )
        holder_warnings.extend(
            value for value in (entry.get("pdf_warnings") or [])
            if not value.startswith((
                "invalid_content_as_from_date", "invalid_effective_date",
                "invalid_website_value", "missing_licence_type", "unparsed_",
            ))
        )
        operator = {
            "operator_id": operator_id,
            "operator_name": operator_name,
            "holder_name": operator_name,
            "legal_name": parsed_name["legal_name"],
            "aliases": parsed_name["aliases"],
            "trading_names": parsed_name["trading_names"],
            "former_names": parsed_name["former_names"],
            "operator_name_normalized": operator_normalized,
            "operator_name_variants": operator_variants,
            "section_key": section_key,
            "section_title": SECTION_TITLES.get(section_key),
            "scope_group": SECTION_SCOPE.get(section_key),
            "row_number": row_number,
            "row_index": row_number,
            "source_row_index": source_row_index,
            "source_row_number_raw": entry.get("source_row_number_raw"),
            "licence_types": list(entry.get("licence_types") or []),
            "licence_type_keys": list(entry.get("licence_type_keys") or []),
            "approved_brands_pdf_href_raw": entry.get(
                "approved_brands_pdf_href_raw"
            ),
            "approved_brands_pdf_url": pdf_url,
            "approved_brands_pdf_link_text": entry.get(
                "approved_brands_pdf_link_text"
            ),
            "approved_brands_document_status": pdf_status,
            "approved_brands_document_reason": entry.get(
                "approved_brands_document_reason"
            ),
            "pdf_document_title": entry.get("pdf_document_title"),
            "pdf_document_entities": entity_names,
            "address": entry.get("address"),
            "address_lines": list(entry.get("address_lines") or []),
            "telephone": entry.get("telephone"),
            "websites": websites,
            "website_count": len(websites),
            "domain_names": domain_names,
            "website_status": website_status,
            "invalid_websites": list(entry.get("invalid_websites") or []),
            "brand_names": list(entry.get("brand_names") or []),
            "brand_count": len(entry.get("brand_names") or []),
            "whitelabel_names": list(entry.get("whitelabel_names") or []),
            "whitelabel_count": len(entry.get("whitelabel_names") or []),
            "whitelabel_note": entry.get("whitelabel_note"),
            "brands_by_entity": list(entry.get("brands_by_entity") or []),
            "licence_ids": sorted(operator_licence_ids),
            "licence_numbers": sorted(
                set(operator_licence_numbers),
                key=lambda x: (len(x), x),
            ),
            "licence_count": len(operator_licence_ids),
            "licences": parsed_licences,
            "content_as_from_text": entry.get("content_as_from_text"),
            "content_as_from_date": entry.get("content_as_from_date"),
            "effective_note_raw": entry.get("effective_note_raw"),
            "effective_date": entry.get("effective_date"),
            "pdf_notes": list(entry.get("pdf_notes") or []),
            "review_required": bool(review_reasons),
            "review_reasons": sorted(set(review_reasons)),
            "warnings": sorted(set(holder_warnings)),
            "source_url": source_url,
        }
        operators_by_id[operator_id] = operator
        for warning in holder_warnings:
            warnings.append(warning)

    operators = sorted(
        operators_by_id.values(),
        key=lambda item: (
            int(item.get("source_row_index") or 0),
            str(item.get("operator_name") or "").casefold(),
        ),
    )
    licences.sort(key=lambda item: (
        int(item.get("source_row_index") or 0),
        str(item.get("entity_name") or "").casefold(),
        str(item.get("licence_type_raw") or "").casefold(),
        str(item.get("licence_number") or ""),
    ))
    licence_domains.sort(key=lambda item: (
        str(item.get("domain") or ""),
        str(item.get("operator_name") or "").casefold(),
        int(item.get("row_number") or 0),
        str(item.get("host") or ""),
        str(item.get("path") or ""),
        str(item.get("query") or ""),
        str(item.get("fragment") or ""),
    ))
    domain_aggregates: Dict[str, Dict[str, Any]] = {}
    for link in licence_domains:
        domain = link["domain"]
        aggregate = domain_aggregates.get(domain)
        if aggregate is None:
            aggregate = {
                "domain": domain,
                "hosts": set(),
                "subdomains": set(),
                "operator_ids": set(),
                "operator_names": set(),
                "licence_ids": set(),
                "licence_numbers": set(),
                "link_ids": set(),
                "raw_urls": set(),
                "urls": set(),
                "source_contexts": set(),
            }
            domain_aggregates[domain] = aggregate
        aggregate["hosts"].add(link["host"])
        if link.get("subdomain"):
            aggregate["subdomains"].add(link["subdomain"])
        aggregate["operator_ids"].add(link["operator_id"])
        aggregate["operator_names"].add(link["operator_name"])
        aggregate["licence_ids"].update(link.get("licence_ids") or [])
        aggregate["licence_numbers"].update(link.get("licence_numbers") or [])
        aggregate["link_ids"].add(link["link_id"])
        aggregate["raw_urls"].add(link["website_raw"])
        aggregate["urls"].add(link["url"])
        aggregate["source_contexts"].add(link.get("source_context"))
    domains: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        operator_ids = sorted(filter(None, aggregate["operator_ids"]))
        licence_ids = sorted(filter(None, aggregate["licence_ids"]))
        link_ids = sorted(filter(None, aggregate["link_ids"]))
        domains.append({
            "domain": domain,
            "hosts": sorted(filter(None, aggregate["hosts"])),
            "subdomains": sorted(filter(None, aggregate["subdomains"])),
            "operator_ids": operator_ids,
            "operator_names": sorted(filter(None, aggregate["operator_names"])),
            "licence_ids": licence_ids,
            "licence_numbers": sorted(
                filter(None, aggregate["licence_numbers"]),
                key=lambda x: (len(str(x)), str(x)),
            ),
            "link_ids": link_ids,
            "raw_urls": sorted(filter(None, aggregate["raw_urls"])),
            "urls": sorted(filter(None, aggregate["urls"])),
            "source_contexts": sorted(filter(None, aggregate["source_contexts"])),
            "operator_count": len(operator_ids),
            "holder_count": len(operator_ids),
            "licence_count": len(licence_ids),
            "link_count": len(link_ids),
            "is_multi_operator": len(operator_ids) > 1,
            "domain_scope": "holder_website_published_in_approved_brands_pdf",
            "brand_domain_established": False,
        })

    section_list = [
        section for section in (source.get("register_page") or {}).get("sections") or []
        if isinstance(section, dict)
    ]
    if not section_list:
        section_list = [
            {
                "section_key": key,
                "section_title": title,
                "row_count": sum(
                    1 for item in operators if item.get("section_key") == key
                ),
                "included": key in INCLUDED_SECTIONS,
                "excluded": key in EXCLUDED_SECTIONS,
            }
            for key, title in SECTION_TITLES.items()
        ]
    excluded_entries = [
        {
            "section_key": "support_services",
            "row_number": item.get("row_number"),
            "operator_name": item.get("operator_name"),
            "licence_types": list(item.get("licence_types") or []),
        }
        for item in (source.get("excluded_entries") or [])
        if isinstance(item, dict)
    ]
    counts = _derive_counts_from_index({
        "operators": operators,
        "licences": licences,
        "licence_domains": licence_domains,
        "domains": domains,
        "documents": documents,
        "sections": section_list,
        "excluded_entry_count": len(excluded_entries),
    })
    as_of_text = _clean_text(source.get("as_of_text")) or None
    as_of_date = _clean_text(source.get("as_of_date")) or None
    filter_meta = {
        "applied": True,
        "scope": "gibraltar_gambling_division_licence_holders_register",
        "included_sections": list(INCLUDED_SECTIONS),
        "excluded_sections": list(EXCLUDED_SECTIONS),
        "excluded_scope": list(EXCLUDED_SECTIONS),
        "included_scope": list(INCLUDED_SECTIONS),
        "excluded_reason": (
            "Includes the B2C Remote Gambling Operators, B2C Non-Remote "
            "Operator and B2B Remote Gambling Operators licence-holder "
            "tables and their official Approved Brands PDFs. The Gambling "
            "Operators Support Services table (marketing/affiliate services) "
            "is out of scope and retained only as excluded counts."
        ),
        "raw_operator_entries": counts["raw_operator_entries"],
        "included_operator_entries": counts["included_operator_entries"],
        "excluded_operator_entries": counts["excluded_operator_entries"],
        "included_operator_count": len(operators),
        "included_licence_count": len(licences),
        "excluded_section_counts": dict(Counter(
            str(item.get("section_key") or "") for item in excluded_entries
        )),
        "source_as_of_text": as_of_text,
        "source_as_of_date": as_of_date,
        "source_as_of_source": source.get("as_of_source"),
        "source_as_of_note": (
            "As-at wording is taken from the official page meta description "
            "when present; each Approved Brands PDF retains its own "
            "'Content as from' date independently."
            if as_of_text else None
        ),
    }
    tables = {
        "register_page": {
            "present": True,
            "url": source_url,
            "title": (source.get("register_page") or {}).get("title")
            or source.get("title"),
            "meta_description": source.get("meta_description"),
            "as_of_text": as_of_text,
            "as_of_date": as_of_date,
            "entry_count": counts["included_operator_entries"],
            "operator_count": len(operators),
            "excluded_entry_count": counts["excluded_operator_entries"],
            "sections": section_list,
            "approved_brands_pdf_url_count": counts["approved_brands_documents_referenced"],
            "sha256": (documents.get("register_page") or {}).get("sha256"),
            "byte_length": (documents.get("register_page") or {}).get("byte_length"),
            "http_status": (documents.get("register_page") or {}).get("http_status"),
            "fields": [
                "section", "row_number", "holder", "licence_types",
                "approved_brands_pdf_url",
            ],
        },
        "approved_brands_pdf": {
            "present": bool(documents.get("approved_brands_pdf")),
            "document_count": counts["approved_brands_documents"],
            "document_with_text_count": counts["documents_with_text"],
            "status_counts": dict(Counter(
                str(meta.get("status") or "unknown")
                for meta in (documents.get("approved_brands_pdf") or {}).values()
                if isinstance(meta, dict)
            )),
        },
    }
    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": source_url,
        "register_url": source_url,
        "parser_version": PARSER_VERSION,
        "filter": filter_meta,
        "counts": counts,
        "status_counts": {
            "operators": dict(Counter(
                str(item.get("approved_brands_document_status") or "unknown")
                for item in operators
            )),
            "document_status": tables["approved_brands_pdf"]["status_counts"],
            "sections": dict(Counter(
                str(item.get("section_key") or "unknown") for item in operators
            )),
        },
        "notes": [
            "Preserves every row from the official Gibraltar Gambling Division B2C Remote Gambling Operators, B2C Non-Remote Operator and B2B Remote Gambling Operators tables with holder name, aliases/trading/former names, section, row number, published licence-type lines and Approved Brands PDF link.",
            "Parses each unique official Approved Brands PDF and preserves holder/entity names, address, telephone, explicitly published holder website URLs, RGL licence numbers/types, approved brands, whitelabels, whitelabel notes, content-as-from date and any effective-date note.",
            "A brand name alone never establishes a domain. Only URL lines explicitly published in a holder's Approved Brands PDF become holder websites/domains and are labelled as holder corporate websites, not brand-domain mappings.",
            "The Gambling Operators Support Services table (marketing/affiliate services) is out of scope and retained only as excluded counts.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; PDF byte metadata, page cosmetics and row order do not create duplicate snapshots.",
        ],
        "tables": tables,
        "documents": documents,
        "sections": section_list,
        "excluded_entries": excluded_entries,
        "excluded_entry_count": len(excluded_entries),
        "warnings": sorted(set(warnings)),
        "operators": operators,
        "licences": licences,
        "licence_domains": licence_domains,
        "domains": domains,
    }


def parse_gibraltar_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_gibraltar_index(
        parse_gibraltar_source_payload(payload, now=now)
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_gibraltar_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    if not isinstance(index, dict):
        raise ValidationError("invalid_index_shape")
    for key in ("operators", "licences", "licence_domains", "domains"):
        if not isinstance(index.get(key), list):
            raise ValidationError(f"invalid_index_shape:{key}")
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    for key in _DROP_CHECK_KEYS:
        if int(counts.get(key) or 0) <= 0:
            raise ValidationError(f"empty_index:{key}")
    tables = index.get("tables") if isinstance(index.get("tables"), dict) else {}
    for kind in REQUIRED_DOCUMENT_KINDS:
        if not isinstance(tables.get(kind), dict):
            raise ValidationError(f"missing_table_summary:{kind}")
        if not tables[kind].get("present"):
            raise ValidationError(f"missing_required_page:{kind}")
    filter_meta = index.get("filter")
    if not isinstance(filter_meta, dict) or not filter_meta.get("applied"):
        raise ValidationError("missing_filter_metadata")
    if list(filter_meta.get("included_sections") or []) != list(INCLUDED_SECTIONS):
        raise ValidationError("invalid_filter_included_sections")
    if list(filter_meta.get("excluded_sections") or []) != list(EXCLUDED_SECTIONS):
        raise ValidationError("invalid_filter_excluded_sections")
    raw_entries = int(filter_meta.get("raw_operator_entries") or 0)
    included_entries = int(filter_meta.get("included_operator_entries") or 0)
    excluded_entries = int(filter_meta.get("excluded_operator_entries") or 0)
    if raw_entries <= 0 or included_entries <= 0:
        raise ValidationError("empty_filter_entry_counts")
    if included_entries + excluded_entries != raw_entries:
        raise ValidationError("entry_count_mismatch:filter")
    if int(filter_meta.get("included_operator_count") or 0) != int(
        counts.get("operators") or 0
    ):
        raise ValidationError("operator_count_mismatch:filter")
    if int(filter_meta.get("included_licence_count") or 0) != int(
        counts.get("licences") or 0
    ):
        raise ValidationError("licence_count_mismatch:filter")
    table_page = tables.get("register_page") or {}
    if int(table_page.get("entry_count") or 0) != included_entries:
        raise ValidationError("entry_count_mismatch:register_page")
    if int(table_page.get("excluded_entry_count") or 0) != excluded_entries:
        raise ValidationError("excluded_entry_count_mismatch:register_page")
    if int(table_page.get("operator_count") or 0) != included_entries:
        raise ValidationError("operator_count_mismatch:register_page")

    operator_map: Dict[str, Dict[str, Any]] = {}
    for operator in index.get("operators") or []:
        if not isinstance(operator, dict):
            raise ValidationError("invalid_operator")
        operator_id = str(operator.get("operator_id") or "").strip()
        if not operator_id:
            raise ValidationError("empty_identifier:operators:operator_id")
        if operator_id in operator_map:
            raise ValidationError(f"duplicate_identifier:operators:{operator_id}")
        if not str(operator.get("operator_name") or "").strip():
            raise ValidationError(
                f"empty_identifier:operators:operator_name:{operator_id}"
            )
        section_key = str(operator.get("section_key") or "")
        if section_key not in INCLUDED_SECTIONS:
            raise ValidationError(
                f"unexpected_section:operators:{operator_id}:{section_key}"
            )
        if not isinstance(operator.get("licence_ids"), list):
            raise ValidationError(f"invalid_operator_licence_ids:{operator_id}")
        if int(operator.get("licence_count") or 0) != len(
            operator.get("licences") or []
        ):
            raise ValidationError(f"licence_count_mismatch:operators:{operator_id}")
        if not isinstance(operator.get("brand_names"), list):
            raise ValidationError(f"invalid_brand_names:operators:{operator_id}")
        if not isinstance(operator.get("websites"), list):
            raise ValidationError(f"invalid_websites:operators:{operator_id}")
        if int(operator.get("website_count") or 0) != len(
            operator.get("websites") or []
        ):
            raise ValidationError(f"website_count_mismatch:operators:{operator_id}")
        if int(operator.get("brand_count") or 0) != len(
            operator.get("brand_names") or []
        ):
            raise ValidationError(f"brand_count_mismatch:operators:{operator_id}")
        operator_map[operator_id] = operator

    licence_map: Dict[str, Dict[str, Any]] = {}
    for licence in index.get("licences") or []:
        if not isinstance(licence, dict):
            raise ValidationError("invalid_licence")
        licence_id = str(licence.get("licence_id") or "").strip()
        if not licence_id:
            raise ValidationError("empty_identifier:licences:licence_id")
        if licence_id in licence_map:
            raise ValidationError(f"duplicate_identifier:licences:{licence_id}")
        operator_id = str(licence.get("operator_id") or "")
        operator = operator_map.get(operator_id)
        if operator is None:
            raise ValidationError(
                f"missing_operator_reference:licences:{licence_id}"
            )
        if str(licence.get("operator_name") or "") != str(
            operator.get("operator_name") or ""
        ):
            raise ValidationError(f"operator_name_mismatch:licences:{licence_id}")
        if str(licence.get("section_key") or "") != str(
            operator.get("section_key") or ""
        ):
            raise ValidationError(f"section_mismatch:licences:{licence_id}")
        if not str(licence.get("licence_number") or "").strip():
            raise ValidationError(f"empty_licence_number:licences:{licence_id}")
        if str(licence.get("license_number") or "") != str(
            licence.get("licence_number") or ""
        ):
            raise ValidationError(f"licence_number_mismatch:licences:{licence_id}")
        if str(licence.get("licence_scope") or "") not in {"b2c", "b2b"}:
            raise ValidationError(f"invalid_licence_scope:licences:{licence_id}")
        for field in ("content_as_from_date", "effective_date"):
            value = licence.get(field)
            if value is not None and not _is_iso_date(value):
                raise ValidationError(
                    f"invalid_date:licences:{licence_id}:{field}"
                )
        licence_map[licence_id] = licence

    for operator_id, operator in operator_map.items():
        expected_licence_ids = sorted(
            licence_id
            for licence_id, licence in licence_map.items()
            if licence.get("operator_id") == operator_id
        )
        if sorted(operator.get("licence_ids") or []) != expected_licence_ids:
            raise ValidationError(f"licence_id_mismatch:operators:{operator_id}")
        for licence in operator.get("licences") or []:
            if str(licence.get("licence_id") or "") not in licence_map:
                raise ValidationError(
                    f"missing_licence_reference:operators:{operator_id}"
                )
        for field in ("content_as_from_date", "effective_date"):
            value = operator.get(field)
            if value is not None and not _is_iso_date(value):
                raise ValidationError(
                    f"invalid_date:operators:{operator_id}:{field}"
                )

    link_map: Dict[str, Dict[str, Any]] = {}
    for link in index.get("licence_domains") or []:
        if not isinstance(link, dict):
            raise ValidationError("invalid_licence_domain_link")
        link_id = str(link.get("link_id") or "").strip()
        if not link_id:
            raise ValidationError("empty_identifier:licence_domains:link_id")
        if link_id in link_map:
            raise ValidationError(
                f"duplicate_identifier:licence_domains:{link_id}"
            )
        operator_id = str(link.get("operator_id") or "")
        operator = operator_map.get(operator_id)
        if operator is None:
            raise ValidationError(
                f"missing_operator_reference:licence_domains:{link_id}"
            )
        if link_id not in {
            str(item.get("link_id") or "")
            for item in operator.get("websites") or []
            if isinstance(item, dict)
        }:
            raise ValidationError(
                f"website_link_mismatch:operator:{operator_id}:{link_id}"
            )
        host = str(link.get("host") or "").strip().lower()
        domain = str(link.get("domain") or "").strip().lower()
        expected = host[4:] if host.startswith("www.") else host
        if not host or not domain or expected != domain:
            raise ValidationError(
                f"domain_mismatch:licence_domains:{link_id}:{host}:{domain}"
            )
        if bool(link.get("brand_domain_established")):
            raise ValidationError(f"brand_domain_flag_invalid:licence_domains:{link_id}")
        link_map[link_id] = link

    flattened_links = {
        str(item.get("link_id") or "")
        for operator in operator_map.values()
        for item in operator.get("websites") or []
        if isinstance(item, dict)
    }
    if flattened_links != set(link_map):
        raise ValidationError("missing_link_reference:licence_domains")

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
        operator_ids_row = list(domain_row.get("operator_ids") or [])
        link_ids_row = list(domain_row.get("link_ids") or [])
        if int(domain_row.get("operator_count") or 0) != len(operator_ids_row):
            raise ValidationError(f"operator_count_mismatch:domains:{domain}")
        if int(domain_row.get("link_count") or 0) != len(link_ids_row):
            raise ValidationError(f"link_count_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_operator")) != (
            len(operator_ids_row) > 1
        ):
            raise ValidationError(
                f"multi_operator_flag_mismatch:domains:{domain}"
            )
        if bool(domain_row.get("brand_domain_established")):
            raise ValidationError(f"brand_domain_flag_invalid:domains:{domain}")
        for operator_id in operator_ids_row:
            if str(operator_id) not in operator_map:
                raise ValidationError(
                    f"missing_operator_reference:domains:{domain}:{operator_id}"
                )
        for link_id in link_ids_row:
            if str(link_id) not in link_map:
                raise ValidationError(
                    f"missing_link_reference:domains:{domain}:{link_id}"
                )
            if str(link_map[str(link_id)].get("domain") or "") != domain:
                raise ValidationError(
                    f"domain_mismatch:domains:{domain}:{link_id}"
                )
        expected_hosts = sorted({
            str(link_map[str(link_id)].get("host") or "")
            for link_id in link_ids_row if str(link_id) in link_map
        })
        if sorted(domain_row.get("hosts") or []) != expected_hosts:
            raise ValidationError(f"host_mismatch:domains:{domain}")
    flattened_domains = {
        str(link.get("domain") or "") for link in link_map.values()
    }
    if flattened_domains != domain_names:
        raise ValidationError(
            "missing_domain_aggregate:"
            f"{sorted(flattened_domains ^ domain_names)[0]}"
        )
    derived = _derive_counts_from_index(index)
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
                    "unusual_drop:"
                    f"{key}:previous={prev_value}:current={new_value}:"
                    f"ratio={drop}"
                )
            if new_value < prev_value:
                warnings.append(
                    f"count_decreased:{key}:{prev_value}->{new_value}"
                )
    return warnings


# ---------------------------------------------------------------------------
# Changes between snapshots
# ---------------------------------------------------------------------------

def _operator_change_summary(operator: Dict[str, Any]) -> Dict[str, Any]:
    websites = sorted(
        [
            {
                "website_raw": item.get("website_raw"),
                "url": item.get("url"),
                "host": item.get("host"),
                "domain": item.get("domain"),
                "path": item.get("path"),
                "query": item.get("query"),
                "fragment": item.get("fragment"),
            }
            for item in operator.get("websites") or []
            if isinstance(item, dict)
        ],
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("host") or ""),
            str(item.get("path") or ""),
        ),
    )
    return {
        "operator_id": operator.get("operator_id"),
        "operator_name": operator.get("operator_name"),
        "holder_name": operator.get("holder_name"),
        "section_key": operator.get("section_key"),
        "row_number": operator.get("row_number"),
        "approved_brands_pdf_url": operator.get("approved_brands_pdf_url"),
        "approved_brands_document_status": operator.get(
            "approved_brands_document_status"
        ),
        "address": operator.get("address"),
        "telephone": operator.get("telephone"),
        "websites": websites,
        "brand_names": list(operator.get("brand_names") or []),
        "whitelabel_names": list(operator.get("whitelabel_names") or []),
        "whitelabel_note": operator.get("whitelabel_note"),
        "content_as_from_date": operator.get("content_as_from_date"),
        "effective_date": operator.get("effective_date"),
        "licence_ids": list(operator.get("licence_ids") or []),
        "licence_numbers": list(operator.get("licence_numbers") or []),
        "licence_types": list(operator.get("licence_types") or []),
        "review_reasons": sorted(operator.get("review_reasons") or []),
    }


def _licence_change_summary(licence: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "licence_id": licence.get("licence_id"),
        "operator_id": licence.get("operator_id"),
        "operator_name": licence.get("operator_name"),
        "section_key": licence.get("section_key"),
        "row_number": licence.get("row_number"),
        "entity_name": licence.get("entity_name"),
        "licence_type_raw": licence.get("licence_type_raw"),
        "licence_type_key": licence.get("licence_type_key"),
        "licence_scope": licence.get("licence_scope"),
        "licence_number": licence.get("licence_number"),
        "licence_reference": licence.get("licence_reference"),
        "brand_names": list(licence.get("brand_names") or []),
        "whitelabel_names": list(licence.get("whitelabel_names") or []),
        "document_url": licence.get("document_url"),
        "review_reasons": sorted(licence.get("review_reasons") or []),
    }


def compute_gibraltar_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
    prev_operators = {
        str(item.get("operator_id") or ""): _operator_change_summary(item)
        for item in previous.get("operators") or []
        if item.get("operator_id")
    }
    new_operators = {
        str(item.get("operator_id") or ""): _operator_change_summary(item)
        for item in current.get("operators") or []
        if item.get("operator_id")
    }
    prev_licences = {
        str(item.get("licence_id") or ""): _licence_change_summary(item)
        for item in previous.get("licences") or []
        if item.get("licence_id")
    }
    new_licences = {
        str(item.get("licence_id") or ""): _licence_change_summary(item)
        for item in current.get("licences") or []
        if item.get("licence_id")
    }
    operator_changes: List[Dict[str, Any]] = []
    brand_changes: List[Dict[str, Any]] = []
    website_changes: List[Dict[str, Any]] = []
    document_changes: List[Dict[str, Any]] = []
    for operator_id in sorted(set(prev_operators) & set(new_operators)):
        before, after = prev_operators[operator_id], new_operators[operator_id]
        changed = {
            key: {"from": before.get(key), "to": after.get(key)}
            for key in sorted(set(before) | set(after))
            if before.get(key) != after.get(key)
        }
        if changed:
            operator_changes.append({
                "operator_id": operator_id,
                "operator_name": after.get("operator_name"),
                "field_changes": changed,
            })
        brand_keys = ("brand_names", "whitelabel_names", "whitelabel_note")
        if any(before.get(key) != after.get(key) for key in brand_keys):
            brand_changes.append({
                "operator_id": operator_id,
                "operator_name": after.get("operator_name"),
                "field_changes": {
                    key: {"from": before.get(key), "to": after.get(key)}
                    for key in brand_keys
                    if before.get(key) != after.get(key)
                },
            })
        if before.get("websites") != after.get("websites"):
            website_changes.append({
                "operator_id": operator_id,
                "operator_name": after.get("operator_name"),
                "from": before.get("websites"),
                "to": after.get("websites"),
            })
        if before.get("approved_brands_document_status") != after.get(
            "approved_brands_document_status"
        ):
            document_changes.append({
                "operator_id": operator_id,
                "operator_name": after.get("operator_name"),
                "field_changes": {
                    "approved_brands_document_status": {
                        "from": before.get("approved_brands_document_status"),
                        "to": after.get("approved_brands_document_status"),
                    }
                },
            })
    licence_changes: List[Dict[str, Any]] = []
    for licence_id in sorted(set(prev_licences) & set(new_licences)):
        before, after = prev_licences[licence_id], new_licences[licence_id]
        changed = {
            key: {"from": before.get(key), "to": after.get(key)}
            for key in sorted(set(before) | set(after))
            if before.get(key) != after.get(key)
        }
        if changed:
            licence_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "licence_number": after.get("licence_number"),
                "field_changes": changed,
            })
    added_operators = [
        new_operators[key]
        for key in sorted(set(new_operators) - set(prev_operators))
    ]
    removed_operators = [
        prev_operators[key]
        for key in sorted(set(prev_operators) - set(new_operators))
    ]
    added_licences = [
        new_licences[key]
        for key in sorted(set(new_licences) - set(prev_licences))
    ]
    removed_licences = [
        prev_licences[key]
        for key in sorted(set(prev_licences) - set(new_licences))
    ]
    prev_domains = {
        str(item.get("domain") or ""): {
            "operator_ids": sorted(item.get("operator_ids") or []),
            "licence_ids": sorted(item.get("licence_ids") or []),
            "operator_count": int(item.get("operator_count") or 0),
            "licence_count": int(item.get("licence_count") or 0),
        }
        for item in previous.get("domains") or []
        if item.get("domain")
    }
    new_domains = {
        str(item.get("domain") or ""): {
            "operator_ids": sorted(item.get("operator_ids") or []),
            "licence_ids": sorted(item.get("licence_ids") or []),
            "operator_count": int(item.get("operator_count") or 0),
            "licence_count": int(item.get("licence_count") or 0),
        }
        for item in current.get("domains") or []
        if item.get("domain")
    }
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
    changed_domains = [
        {
            "domain": domain,
            "from": prev_domains[domain],
            "to": new_domains[domain],
        }
        for domain in sorted(set(prev_domains) & set(new_domains))
        if prev_domains[domain] != new_domains[domain]
    ]
    return {
        "has_previous": True,
        "counts_delta": {
            key: new_counts.get(key, 0) - prev_counts.get(key, 0)
            for key in sorted(set(prev_counts) | set(new_counts))
        },
        "operators_added": len(added_operators),
        "operators_added_records": added_operators[:100],
        "operators_removed": len(removed_operators),
        "operators_removed_records": removed_operators[:100],
        "licences_added": len(added_licences),
        "licences_added_records": added_licences[:100],
        "licences_removed": len(removed_licences),
        "licences_removed_records": removed_licences[:100],
        "operator_detail_changes": operator_changes[:100],
        "operator_detail_change_count": len(operator_changes),
        "operator_brand_changes": brand_changes[:100],
        "operator_brand_change_count": len(brand_changes),
        "operator_website_changes": website_changes[:100],
        "operator_website_change_count": len(website_changes),
        "operator_document_changes": document_changes[:100],
        "operator_document_change_count": len(document_changes),
        "licence_detail_changes": licence_changes[:100],
        "licence_detail_change_count": len(licence_changes),
        "domains_added": sorted(set(new_domains) - set(prev_domains)),
        "domains_added_count": len(set(new_domains) - set(prev_domains)),
        "domains_removed": sorted(set(prev_domains) - set(new_domains)),
        "domains_removed_count": len(set(prev_domains) - set(new_domains)),
        "domains_changed": changed_domains[:100],
        "domains_changed_count": len(changed_domains),
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_gibraltar_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    filter_meta = index.get("filter") or {}
    lines: List[str] = [
        "Gambling Division Gibraltar — Licence Holders and Approved Brands",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', GIBRALTAR_REGISTER_URL)}",
        f"As at: {filter_meta.get('source_as_of_text') or '?'}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "LICENCE HOLDERS, LICENCES, BRANDS AND PUBLISHED HOLDER WEBSITES",
        "",
    ]
    for operator in index.get("operators") or []:
        lines.append(
            f"{operator.get('operator_id', '')} | "
            f"{operator.get('operator_name', '')} | "
            f"section={operator.get('section_key', '')} | "
            f"row={operator.get('row_number', '')} | "
            f"licences={operator.get('licence_count', 0)} | "
            f"brands={operator.get('brand_count', 0)} | "
            f"domains={','.join(operator.get('domain_names') or []) or '-'} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        lines.append(
            f"  Approved brands PDF: {operator.get('approved_brands_pdf_url') or '-'} "
            f"[status={operator.get('approved_brands_document_status') or '-'}]"
        )
        if operator.get("pdf_document_title"):
            lines.append(
                f"  PDF title: {operator.get('pdf_document_title')} | "
                f"address={operator.get('address') or '-'} | "
                f"telephone={operator.get('telephone') or '-'}"
            )
        if operator.get("licence_types"):
            lines.append(
                "  Register licence types: "
                + "; ".join(operator.get("licence_types") or [])
            )
        for licence in operator.get("licences") or []:
            lines.append(
                f"    Licence {licence.get('licence_reference') or '-'} "
                f"[{licence.get('licence_id', '')}] | "
                f"type={licence.get('licence_type_raw') or '-'} | "
                f"entity={licence.get('entity_name') or '-'} | "
                f"scope={licence.get('licence_scope') or '-'}"
            )
        if operator.get("brand_names"):
            lines.append(
                "  Brands: " + ", ".join(operator.get("brand_names") or [])
            )
        if operator.get("whitelabel_names"):
            lines.append(
                "  Whitelabels: "
                + ", ".join(operator.get("whitelabel_names") or [])
            )
        if operator.get("whitelabel_note"):
            lines.append(f"  Whitelabel note: {operator.get('whitelabel_note')}")
        if operator.get("content_as_from_text"):
            lines.append(
                f"  Content as from: {operator.get('content_as_from_text')}"
                + (
                    f" | effective={operator.get('effective_note_raw')}"
                    if operator.get("effective_note_raw") else ""
                )
            )
        elif operator.get("effective_note_raw"):
            lines.append(f"  Effective note: {operator.get('effective_note_raw')}")
        for website in operator.get("websites") or []:
            lines.append(
                f"  Holder website: {website.get('website_raw', '')} "
                f"[url={website.get('url', '')} host={website.get('host', '')} "
                f"domain={website.get('domain', '')} "
                f"subdomain={website.get('subdomain', '')} "
                f"path={website.get('path', '')} query={website.get('query', '')} "
                f"fragment={website.get('fragment', '')} "
                f"scope={website.get('domain_scope', '')}]"
            )
        if operator.get("review_reasons"):
            lines.append(
                "  Review reasons: " + ", ".join(operator.get("review_reasons") or [])
            )
        lines.append("")

    lines.extend(["LICENCES", ""])
    if not index.get("licences"):
        lines.append("none")
    for licence in index.get("licences") or []:
        lines.append(
            f"{licence.get('licence_id', '')} | "
            f"{licence.get('operator_name', '')} | "
            f"{licence.get('licence_reference', '')} | "
            f"type={licence.get('licence_type_raw') or '-'} | "
            f"entity={licence.get('entity_name') or '-'} | "
            f"scope={licence.get('licence_scope', '')}"
        )
    lines.append("")

    lines.extend(["DOMAINS (PUBLISHED HOLDER WEBSITES ONLY)", ""])
    if not index.get("domains"):
        lines.append("none")
    for domain in index.get("domains") or []:
        lines.append(
            f"{domain.get('domain', '')} | operators={domain.get('operator_count', 0)} | "
            f"licences={domain.get('licence_count', 0)} | "
            f"links={domain.get('link_count', 0)} | "
            f"hosts={','.join(domain.get('hosts') or [])} | "
            f"scope={domain.get('domain_scope', '')} | "
            f"brand_domain_established={str(bool(domain.get('brand_domain_established'))).lower()}"
        )
    lines.append("")

    lines.extend(["SCOPE FILTER SUMMARY", ""])
    lines.append(
        "Included sections: " + ", ".join(filter_meta.get("included_sections") or [])
    )
    lines.append(
        "Excluded sections: " + ", ".join(filter_meta.get("excluded_sections") or [])
    )
    lines.append(
        f"Raw entries: {filter_meta.get('raw_operator_entries', 0)} | "
        f"Included entries: {filter_meta.get('included_operator_entries', 0)} | "
        f"Excluded entries: {filter_meta.get('excluded_operator_entries', 0)}"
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


def _http_get_once(
    url: str,
    *,
    timeout: int,
    expect_pdf: bool = False,
) -> Tuple[bytes, Dict[str, str], int]:
    accept = (
        "application/pdf,application/octet-stream,*/*;q=0.8"
        if expect_pdf else
        "text/html,application/xhtml+xml,*/*;q=0.8"
    )
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": accept,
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
    label: str = "register_page",
    expect_pdf: bool = False,
) -> Tuple[bytes, Dict[str, str], int]:
    attempts = max(0, int(max_retries))
    for attempt in range(attempts + 1):
        try:
            payload, headers, status = _http_get_once(
                url, timeout=timeout, expect_pdf=expect_pdf
            )
        except _RateLimited as exc:
            if attempt >= attempts:
                raise SourceUnavailable(f"rate_limited:{label}") from exc
            delay = (
                exc.retry_after
                if exc.retry_after is not None
                else min(15.0 * (2 ** attempt), 120.0)
            )
            print(
                f"gibraltar {label}: rate limited, retrying in {delay:.1f}s",
                file=sys.stderr,
            )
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
                raise SourceUnavailable(f"http_{status}:{label}")
            time.sleep(min(retry_backoff * (2 ** attempt), 30.0))
            continue
        if status >= 400:
            raise SourceUnavailable(f"http_{status}:{label}")
        if not payload.strip():
            raise SourceUnavailable(f"empty_response:{label}")
        content_type = headers.get("content-type", "").casefold()
        if expect_pdf:
            if "html" in content_type:
                decoded = payload.decode("utf-8", errors="replace").casefold()
                if any(marker in decoded for marker in _CHALLENGE_MARKERS):
                    raise SourceUnavailable(f"challenge_detected:{label}")
                raise SourceUnavailable(
                    f"unexpected_content_type:{label}:{content_type}"
                )
            if not payload.lstrip().startswith(b"%PDF-"):
                raise SourceUnavailable(f"invalid_pdf_payload:{label}")
        else:
            if content_type and "html" not in content_type and "xhtml" not in content_type:
                raise SourceUnavailable(
                    f"unexpected_content_type:{label}:{content_type}"
                )
            text = payload.decode("utf-8", errors="replace")
            if any(marker in text.casefold() for marker in _CHALLENGE_MARKERS):
                raise SourceUnavailable(f"challenge_detected:{label}")
        return payload, headers, status
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_gibraltar_payload(
    *,
    source_url: str = GIBRALTAR_REGISTER_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    include_pdf_bytes: bool = False,
) -> Dict[str, Any]:
    """Fetch the official Licence Holders page and every unique brand PDF."""
    retrieved_at = _iso(_now_utc())
    page_bytes, page_headers, page_status = _fetch_bytes_with_retries(
        source_url,
        timeout=timeout,
        max_retries=max_retries,
        label="register_page",
        expect_pdf=False,
    )
    page_html = page_bytes.decode("utf-8", errors="replace")
    try:
        parsed_page = parse_gibraltar_licence_holders_html(
            page_html, source_url=source_url
        )
    except ValidationError as exc:
        raise SourceUnavailable(
            f"invalid_page:register_page:{exc}"
        ) from exc
    pdf_urls = list(parsed_page.get("approved_brands_pdf_urls") or [])
    requests: List[Dict[str, Any]] = [{
        "kind": "register_page",
        "url": source_url,
        "status": "ok",
        "http_status": page_status,
        "sha256": _sha256_bytes(page_bytes),
        "byte_length": len(page_bytes),
    }]
    documents: Dict[str, Dict[str, Any]] = {}
    for index, pdf_url in enumerate(pdf_urls):
        if index > 0 and request_delay > 0:
            time.sleep(float(request_delay))
        try:
            payload, headers, status = _fetch_bytes_with_retries(
                pdf_url,
                timeout=timeout,
                max_retries=max_retries,
                label=f"approved_brands_pdf:{index + 1}",
                expect_pdf=True,
            )
        except SourceUnavailable as exc:
            documents[pdf_url] = {
                "url": pdf_url,
                "status": "unavailable",
                "reason": str(exc),
                "http_status": None,
                "content_type": None,
                "byte_length": None,
                "sha256": None,
                "page_count": None,
                "extraction_mode": None,
            }
            requests.append({
                "kind": "approved_brands_pdf",
                "url": pdf_url,
                "status": "failed",
                "reason": str(exc),
            })
            continue
        sha = _sha256_bytes(payload)
        try:
            text, page_count = _extract_pdf_text(payload, layout=True)
        except SourceUnavailable as exc:
            documents[pdf_url] = {
                "url": pdf_url,
                "status": "unavailable",
                "reason": f"pdf_extraction_failed:{exc}",
                "http_status": status,
                "content_type": headers.get("content-type"),
                "byte_length": len(payload),
                "sha256": sha,
                "page_count": None,
                "extraction_mode": "layout",
            }
            requests.append({
                "kind": "approved_brands_pdf",
                "url": pdf_url,
                "status": "failed",
                "reason": f"pdf_extraction_failed:{exc}",
                "http_status": status,
                "sha256": sha,
                "byte_length": len(payload),
            })
            continue
        entry: Dict[str, Any] = {
            "url": pdf_url,
            "status": "provided",
            "text": text,
            "sha256": sha,
            "byte_length": len(payload),
            "content_type": headers.get("content-type"),
            "http_status": status,
            "page_count": page_count,
            "extraction_mode": "layout",
        }
        if include_pdf_bytes:
            entry["pdf_bytes"] = payload
        documents[pdf_url] = entry
        requests.append({
            "kind": "approved_brands_pdf",
            "url": pdf_url,
            "status": "ok",
            "http_status": status,
            "sha256": sha,
            "byte_length": len(payload),
            "page_count": page_count,
        })
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "page": {
            "url": source_url,
            "html": page_html,
            "sha256": _sha256_bytes(page_bytes),
            "byte_length": len(page_bytes),
            "content_type": page_headers.get("content-type"),
            "http_status": page_status,
        },
        "documents": documents,
        "requests": requests,
    }


fetch_gibraltar_register_payload = fetch_gibraltar_payload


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
        json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n",
    )


def _load_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _append_run_log(root: Path, record: Dict[str, Any]) -> None:
    path = root / "runs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def _record_failure(root: Path, run_id: str, payload: Dict[str, Any]) -> None:
    _atomic_write_json(root / "failed" / f"{run_id}.json", payload)


def _write_raw_artifacts(staging_dir: Path, raw_payload: Dict[str, Any]) -> None:
    raw_dir = staging_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    if not isinstance(raw_payload, dict):
        return
    page_entry = raw_payload.get("page")
    metadata: Dict[str, Any] = {}
    if isinstance(page_entry, dict):
        html_text = _decode_text(page_entry.get("html"))
        if html_text:
            _atomic_write_text(raw_dir / "register_page.html", html_text)
        metadata["register_page"] = {
            key: page_entry.get(key)
            for key in (
                "url", "sha256", "byte_length", "content_type", "http_status",
            )
            if page_entry.get(key) is not None
        }
    documents = raw_payload.get("documents")
    if isinstance(documents, dict):
        pdf_metadata: Dict[str, Any] = {}
        for url, entry in sorted(documents.items(), key=lambda pair: str(pair[0])):
            if isinstance(entry, str):
                entry = {"text": entry}
            if not isinstance(entry, dict):
                continue
            canonical = _canonical_url(url)
            safe_name = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
            pdf_metadata[canonical] = {
                key: entry.get(key)
                for key in (
                    "url", "status", "reason", "sha256", "byte_length",
                    "content_type", "http_status", "page_count", "extraction_mode",
                )
                if entry.get(key) is not None
            }
            text_value = None
            for key in ("text", "layout_text", "pdf_text"):
                if entry.get(key) is not None:
                    text_value = entry.get(key)
                    break
            if text_value is not None:
                _atomic_write_text(
                    raw_dir / "pdf_text" / f"{safe_name}.txt",
                    _decode_text(text_value),
                )
            pdf_value = entry.get("pdf_bytes")
            if pdf_value is None:
                pdf_value = entry.get("bytes")
            if isinstance(pdf_value, str):
                try:
                    pdf_value = base64.b64decode(pdf_value)
                except Exception:  # noqa: BLE001
                    pdf_value = None
            if isinstance(pdf_value, (bytes, bytearray)):
                _atomic_write_bytes(
                    raw_dir / "pdf" / f"{safe_name}.pdf", bytes(pdf_value)
                )
        metadata["approved_brands_pdf"] = pdf_metadata
    _atomic_write_json(raw_dir / "documents.json", metadata)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_gibraltar_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = GIBRALTAR_REGISTER_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    include_pdf_bytes: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a Gibraltar register snapshot."""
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
            raw_payload = fetch_gibraltar_payload(
                source_url=source_url,
                timeout=timeout,
                request_delay=request_delay,
                max_retries=max_retries,
                include_pdf_bytes=include_pdf_bytes or keep_raw,
            )
        if not isinstance(raw_payload, dict):
            raise SourceUnavailable("empty_registry_payload")
    except Exception as exc:  # noqa: BLE001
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
        source = parse_gibraltar_source_payload(raw_payload, now=retrieved_dt)
    except Exception as exc:  # noqa: BLE001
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

    content_hash, component_hashes = compute_gibraltar_content_hash(source)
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
        index = build_gibraltar_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_gibraltar_register(
            index, previous_index, max_drop_ratio=max_drop_ratio
        )
    except Exception as exc:  # noqa: BLE001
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
    changes = compute_gibraltar_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/gibraltar_register.json"
    txt_rel = f"{snapshot_ref}/gibraltar_register.txt"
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
            *[
                meta.get("url")
                for meta in (source_documents.get("approved_brands_pdf") or {}).values()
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
        "filter": index.get("filter") or {},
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
        _atomic_write_json(staging_dir / "gibraltar_register.json", index)
        _atomic_write_text(
            staging_dir / "gibraltar_register.txt",
            render_gibraltar_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "gibraltar_register.json")
        if (
            not staged_index
            or len(staged_index.get("operators") or [])
            != len(index.get("operators") or [])
            or len(staged_index.get("licences") or [])
            != len(index.get("licences") or [])
            or len(staged_index.get("domains") or [])
            != len(index.get("domains") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "gibraltar_register.txt").read_text(
            encoding="utf-8"
        )
        if not staged_text.strip():
            raise ValidationError("staged_artifact_verification_failed:text")
        shutil.move(str(staging_dir), str(snapshot_dir))
        _atomic_write_json(latest_path, manifest)
    except Exception as exc:  # noqa: BLE001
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
            "Scrape the Gibraltar Gambling Division Licence Holders register "
            "and approved brands PDFs with licence numbers, brands and "
            "explicitly published holder websites."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/gibraltar)",
    )
    parser.add_argument("--source-url", default=GIBRALTAR_REGISTER_URL)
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
        help="Store register HTML, extracted PDF text and PDF bytes inside the snapshot",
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
        summary = refresh_gibraltar_register(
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
