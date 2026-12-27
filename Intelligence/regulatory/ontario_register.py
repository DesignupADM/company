"""iGaming Ontario (ON) contracted-operator directory and AGCO separation flow.

Follows ``igaming-licence-sources.md`` for the Ontario direction:

* Read the iGaming Ontario Operators directory: every contracted operator, its
  legal-entity name, listed gaming sites (URL/host/domain/path), site display
  names/brands and offerings (Casino, Sports Betting, Poker, Bingo, Betting
  Exchange), plus the page's declared operator/site counts and metadata.
* Read the AGCO "List of Registered Internet Gaming Operators" page separately.
  The AGCO page delegates the directory to iGaming Ontario and publishes no
  per-operator registration rows; preserve that statement and explicit coverage
  gap instead of treating directory presence as AGCO registration proof.
* Accept optional structured AGCO registration records in the payload and keep
  them in their own section; directory presence and AGCO registration details
  are recorded separately and reconciled with explicit review disagreements.
* Stage and validate every run before publishing; keep run ID, original URLs,
  UTC retrieval time, content hashes, parser version and snapshot reference in a
  manifest. Repeated identical canonical reads update observation time without
  creating duplicate snapshots.

Outputs under ``data/regulatory/ontario/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/ontario_register.json``
    Full operator/site/domain/AGCO-separated index.
``snapshots/<snapshot_id>/ontario_register.txt``
    Human-readable full listing.
``snapshots/<snapshot_id>/manifest.json``
    Per-snapshot manifest copy.
``failed/<run_id>.json``
    Validation/parse/fetch failures (previous snapshot stays published).
``runs.jsonl``
    Append-only run log.

The scraper uses only the Python standard library.
"""
from __future__ import annotations

from Intelligence.bunny_storage import PROJECT_ROOT, upload_paths

import argparse
import copy
import hashlib
import html as html_lib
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
from urllib.parse import unquote, urljoin, urlsplit

INDEX_SCHEMA = "ontario_register/1"
MANIFEST_SCHEMA = "ontario_refresh_manifest/1"
PARSER_VERSION = "ontario_register_parser/1"
SOURCE_ID = "igaming_ontario"
SOURCE_CODE = "ON"
SOURCE_NAME = "iGaming Ontario / Alcohol and Gaming Commission of Ontario (AGCO)"
JURISDICTION = "Ontario, Canada"

ONTARIO_OPERATORS_URL = "https://igamingontario.ca/en/operator/operators"
AGCO_OPERATORS_URL = (
    "https://www.agco.ca/en/lottery-and-gaming/"
    "list-registered-internet-gaming-operators"
)
# Convenience aliases used by the source inventory naming scheme.
ON_OPERATORS_URL = ONTARIO_OPERATORS_URL
IGAMING_ONTARIO_OPERATORS_URL = ONTARIO_OPERATORS_URL
ONTARIO_REGISTER_URL = ONTARIO_OPERATORS_URL
AGCO_REGISTERED_OPERATORS_URL = AGCO_OPERATORS_URL

PAGE_KINDS = ("igaming_ontario_directory", "agco_operator_register_page")
REQUIRED_PAGE_KINDS = PAGE_KINDS
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/ontario")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
_DROP_CHECK_KEYS = ("operators", "sites", "unique_domains")
_CF_MARKERS = (
    "just a moment...",
    "enable javascript and cookies",
    "_cf_chl_opt",
    "attention required! | cloudflare",
    "checking your browser",
)
_OFFICIAL_DIRECTORY_HOSTS = {
    "igamingontario.ca",
    "www.igamingontario.ca",
}
_OFFICIAL_AGCO_HOSTS = {
    "agco.ca",
    "www.agco.ca",
    "iagco.agco.ca",
}
_IGNORED_SITE_HOSTS = {
    "igamingontario.ca",
    "www.igamingontario.ca",
    "agco.ca",
    "www.agco.ca",
}


class SourceUnavailable(RuntimeError):
    """Raised when Ontario source pages cannot be fetched."""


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


def _decode_html(payload: Any) -> str:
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


def _is_iso_date(value: Any) -> bool:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _parse_iso_or_none(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    if _is_iso_date(text):
        return text
    match = re.match(r"^(\d{4}-\d{1,2}-\d{1,2})", text)
    if match:
        try:
            return date.fromisoformat(match.group(1)).isoformat()
        except ValueError:
            return None
    return None


def _normalize_url_fields(raw_url: Any, *, base_url: str = "") -> Optional[Dict[str, str]]:
    raw_text = _clean_text(raw_url)
    if not raw_text:
        return None
    candidate = raw_text
    if not candidate.startswith(("http://", "https://")):
        candidate = urljoin(base_url or ONTARIO_OPERATORS_URL, candidate)
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname or ""
        path = parsed.path or ""
        query = parsed.query or ""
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
        "url": candidate,
        "scheme": scheme,
        "host": host,
        "domain": match_domain,
        "path": path.rstrip("/") or "",
        "query": query,
    }


def _normalize_offering(value: Any) -> str:
    text = _clean_text(value)
    if not text:
        return ""
    aliases = {
        "casino": "Casino",
        "sports betting": "Sports Betting",
        "sportsbook": "Sports Betting",
        "poker": "Poker",
        "bingo": "Bingo",
        "betting exchange": "Betting Exchange",
        "exchange": "Betting Exchange",
    }
    return aliases.get(text.casefold(), text)


def _brand_from_title(display_title: str, aria_label: str = "") -> str:
    title = _clean_text(display_title)
    if title:
        title = re.sub(r"^play\s+", "", title, flags=re.I)
        return title.strip()
    if aria_label:
        parts = [part.strip() for part in aria_label.split(",")]
        if parts:
            first = re.sub(r"^play\s+", "", parts[0], flags=re.I)
            return first.strip()
    return ""


def _is_official_agco_url(url: Any) -> bool:
    try:
        parsed = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.casefold() != "https":
        return False
    return (parsed.hostname or "").lower().rstrip(".") in _OFFICIAL_AGCO_HOSTS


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
    builder.feed(_decode_html(payload))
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


def _parent_map(root: _HtmlNode) -> Dict[int, _HtmlNode]:
    parents: Dict[int, _HtmlNode] = {}
    stack = [root]
    while stack:
        current = stack.pop()
        for child in current.children:
            if isinstance(child, _HtmlNode):
                parents[id(child)] = current
                stack.append(child)
    return parents


def _preceding_heading(node: _HtmlNode, parents: Dict[int, _HtmlNode]) -> Optional[str]:
    current: Optional[_HtmlNode] = node
    for _ in range(4):
        if current is None:
            return None
        parent = parents.get(id(current))
        if parent is None:
            return None
        siblings = parent.children
        try:
            index = next(
                i for i, item in enumerate(siblings) if item is current
            )
        except StopIteration:
            return None
        for sibling in reversed(siblings[:index]):
            if isinstance(sibling, _HtmlNode) and sibling.tag in {"h2", "h3", "h4"}:
                text = _node_text(sibling)
                if text:
                    return text
        current = parent
    return None


def _extract_page_meta(root: _HtmlNode) -> Dict[str, Any]:
    title_node = _find_first(root, "title")
    title = _node_text(title_node) or None
    canonical = None
    modified = None
    description = None
    for link in _find_all(root, "link"):
        rel = link.get("rel").casefold().split()
        if "canonical" in rel and link.get("href"):
            canonical = link.get("href").strip()
    for meta in _find_all(root, "meta"):
        key = (meta.get("property") or meta.get("name") or "").casefold()
        if key in {"article:modified_time", "og:updated_time"} and meta.get("content"):
            modified = meta.get("content").strip()
        elif key == "description" and meta.get("content"):
            description = _clean_text(meta.get("content")) or None
    return {
        "title": title,
        "canonical_url": canonical,
        "page_modified_at": modified,
        "description": description,
    }


# ---------------------------------------------------------------------------
# Directory page parsing
# ---------------------------------------------------------------------------

def parse_ontario_operators_html(
    html: Any,
    *,
    source_url: str = ONTARIO_OPERATORS_URL,
) -> Dict[str, Any]:
    """Parse the iGaming Ontario Operators directory page."""
    html_text = _decode_html(html)
    if not html_text.strip():
        raise ValidationError("empty_page:igaming_ontario_directory")
    lowered = html_text.casefold()
    if any(marker in lowered for marker in _CF_MARKERS):
        raise ValidationError("challenge_detected:igaming_ontario_directory")
    root = _parse_html(html_text)
    meta = _extract_page_meta(root)
    h1_node = _find_first(root, "h1")
    heading = _node_text(h1_node) or None
    body_text = _node_text(root)
    declared_operators = None
    declared_sites = None
    match = re.search(r"Number of Operators:\s*(\d+)", body_text, re.I)
    if match:
        declared_operators = int(match.group(1))
    match = re.search(r"Number of Gaming Websites:\s*(\d+)", body_text, re.I)
    if match:
        declared_sites = int(match.group(1))
    intro_text = None
    summary_node = _find_first(root, "section", class_name="regulated-operators-summary")
    if summary_node is not None:
        intro_node = _find_first(
            summary_node, "div", class_name="regulated-operators-summary__intro"
        )
        if intro_node is not None:
            intro_text = _node_text(intro_node) or None
    parent_map = _parent_map(root)
    warnings: List[str] = []
    operators: List[Dict[str, Any]] = []
    sites_total: List[Dict[str, Any]] = []
    seen_operator_keys: set = set()
    seen_site_ids: set = set()
    for ul in _find_all(root, "ul", class_name="operator-list-operators"):
        operator_name = _preceding_heading(ul, parent_map)
        if not operator_name:
            warnings.append(
                f"missing_operator_name_for_site_list:{len(operators) + 1}"
            )
            continue
        operator_norm = _normalize_party_name(operator_name)
        if not operator_norm:
            raise ValidationError(
                f"empty_identifier:igaming_ontario_directory:operator_name:{len(operators) + 1}"
            )
        if operator_norm in seen_operator_keys:
            raise ValidationError(
                f"duplicate_identifier:igaming_ontario_directory:operator:{operator_norm}"
            )
        seen_operator_keys.add(operator_norm)
        operator_id = _stable_id("on-operator", operator_norm)
        operator_sites: List[Dict[str, Any]] = []
        for item in _find_all(ul, "li", class_name="operator-item"):
            anchor = _find_first(item, "a")
            if anchor is None:
                warnings.append(f"missing_site_link:{operator_name}")
                continue
            href = html_lib.unescape(anchor.get("href").strip())
            site = _normalize_url_fields(href, base_url=source_url)
            if site is None:
                warnings.append(f"invalid_site_url:{operator_name}:{href[:80]}")
                continue
            if site["host"] in _IGNORED_SITE_HOSTS:
                warnings.append(f"ignored_internal_site_url:{operator_name}:{href[:80]}")
                continue
            aria_label = _clean_text(anchor.get("aria-label"))
            title_node = _find_first(item, "div", class_name="views-field-title-1")
            display_title = (
                _node_text(_find_first(title_node, "span")) if title_node else ""
            )
            display_title = _clean_text(display_title)
            brand_name = _brand_from_title(display_title, aria_label)
            if not brand_name and aria_label:
                brand_name = _brand_from_title("", aria_label)
            offerings: List[str] = []
            offering_node = _find_first(
                item, "div", class_name="views-field-field-offerings"
            )
            if offering_node is not None:
                for li in _find_all(offering_node, "li"):
                    value = _normalize_offering(_node_text(li))
                    if value and value not in offerings:
                        offerings.append(value)
            if not offerings and aria_label:
                parts = [part.strip() for part in aria_label.split(",")]
                for part in parts[1:]:
                    value = _normalize_offering(part)
                    if value and value not in offerings:
                        offerings.append(value)
            if not offerings:
                warnings.append(
                    f"missing_site_offerings:{operator_name}:{site['url']}"
                )
            logo_node = _find_first(item, "img")
            logo_src = logo_node.get("src") if logo_node is not None else None
            logo_alt = _clean_text(logo_node.get("alt")) if logo_node is not None else ""
            site_key = "|".join([
                operator_id,
                site["host"],
                site["path"],
                site["query"],
            ])
            site_id = _stable_id("on-site", site_key)
            if site_id in seen_site_ids:
                raise ValidationError(
                    f"duplicate_identifier:igaming_ontario_directory:site:{site_id}"
                )
            seen_site_ids.add(site_id)
            site_record = {
                "site_id": site_id,
                "operator_id": operator_id,
                "operator_name": operator_name,
                "site_index": len(operator_sites) + 1,
                "brand_name": brand_name,
                "display_title": display_title or None,
                "aria_label": aria_label or None,
                "url": site["url"],
                "raw_url": site["raw"],
                "scheme": site["scheme"],
                "host": site["host"],
                "domain": site["domain"],
                "path": site["path"],
                "query": site["query"],
                "offerings": offerings,
                "logo_src": logo_src,
                "logo_alt": logo_alt or None,
                "directory_present": True,
                "directory_listed": True,
                "source_url": source_url,
            }
            operator_sites.append(site_record)
            sites_total.append(site_record)
        if not operator_sites:
            warnings.append(f"operator_without_sites:{operator_name}")
        offerings_union: List[str] = []
        for site_record in operator_sites:
            for offering in site_record["offerings"]:
                if offering not in offerings_union:
                    offerings_union.append(offering)
        operators.append({
            "operator_id": operator_id,
            "operator_name": operator_name,
            "operator_name_normalized": operator_norm,
            "operator_name_variants": [operator_name],
            "directory_presence": {
                "listed": True,
                "source_url": source_url,
                "operator_name": operator_name,
                "site_count": len(operator_sites),
                "offerings": list(offerings_union),
            },
            "directory_present": True,
            "directory_listed": True,
            "source_url": source_url,
            "site_count": len(operator_sites),
            "sites": operator_sites,
            "domain_names": sorted({
                item["domain"] for item in operator_sites if item.get("domain")
            }),
            "offerings": list(offerings_union),
        })
    if not operators:
        raise ValidationError("empty_table:igaming_ontario_directory")
    if not sites_total:
        raise ValidationError("empty_table:igaming_ontario_directory_sites")
    if declared_operators is None:
        warnings.append("declared_operator_count_missing")
    if declared_sites is None:
        warnings.append("declared_gaming_website_count_missing")
    return {
        "kind": "igaming_ontario_directory",
        "url": source_url,
        "operators": operators,
        "sites": sites_total,
        "operator_count": len(operators),
        "site_count": len(sites_total),
        "declared_operator_count": declared_operators,
        "declared_gaming_website_count": declared_sites,
        "title": meta["title"],
        "canonical_url": meta["canonical_url"],
        "page_modified_at": meta["page_modified_at"],
        "description": meta["description"],
        "heading": heading,
        "intro_text": intro_text,
        "data_sha256": _sha256_json({
            "operators": sorted(
                (
                    {
                        "operator_name": item["operator_name"],
                        "sites": sorted(
                            (
                                {
                                    "brand_name": site["brand_name"],
                                    "url": site["url"],
                                    "host": site["host"],
                                    "domain": site["domain"],
                                    "path": site["path"],
                                    "offerings": site["offerings"],
                                }
                                for site in item["sites"]
                            ),
                            key=lambda x: (x["host"], x["path"], x["url"]),
                        ),
                    }
                    for item in operators
                ),
                key=lambda x: _normalize_party_name(x["operator_name"]),
            )
        }),
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# AGCO page parsing
# ---------------------------------------------------------------------------

def _agco_header_map(labels: Sequence[str]) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    for index, raw in enumerate(labels):
        label = _normalize_party_name(raw)
        if not label:
            continue
        if any(word in label for word in (
            "operator name", "company name", "licensee name", "licence name", "operator",
            "company", "licensee", "holder",
        )):
            mapping.setdefault("company_name", index)
        elif any(word in label for word in (
            "registration number", "registration no", "licence number",
            "license number", "licence no", "license no", "registration id",
            "certificate number",
        )):
            mapping.setdefault("registration_number", index)
        elif "type" in label or "class" in label:
            mapping.setdefault("registration_type", index)
        elif "status" in label:
            mapping.setdefault("registration_status", index)
        elif "expiry" in label or "expiration" in label or "expires" in label:
            mapping.setdefault("expiry_date", index)
        elif "effective" in label or "issue" in label or "start" in label:
            mapping.setdefault("effective_date", index)
    return mapping


def parse_agco_page_html(
    html: Any,
    *,
    source_url: str = AGCO_OPERATORS_URL,
) -> Dict[str, Any]:
    """Parse the AGCO registered internet gaming operators page.

    The live page publishes only a statement delegating the directory to
    iGaming Ontario. If a future/page table is present it is parsed into
    ``operator_records`` without treating directory presence as registration.
    """
    html_text = _decode_html(html)
    if not html_text.strip():
        raise ValidationError("empty_page:agco_operator_register_page")
    lowered = html_text.casefold()
    if any(marker in lowered for marker in _CF_MARKERS):
        raise ValidationError("challenge_detected:agco_operator_register_page")
    root = _parse_html(html_text)
    meta = _extract_page_meta(root)
    h1_node = _find_first(root, "h1")
    heading = _node_text(h1_node) or None
    article_node = _find_first(root, "article")
    scope_node = article_node or root
    paragraphs: List[str] = []
    for p in _find_all(scope_node, "p"):
        text = _node_text(p)
        if text and text not in paragraphs:
            paragraphs.append(text)
    directory_links: List[Dict[str, str]] = []
    for anchor in _find_all(scope_node, "a"):
        href = html_lib.unescape(anchor.get("href").strip())
        if not href:
            continue
        absolute = urljoin(source_url, href)
        try:
            host = (urlsplit(absolute).hostname or "").lower().rstrip(".")
        except ValueError:
            host = ""
        if host in _OFFICIAL_DIRECTORY_HOSTS:
            text = _node_text(anchor)
            if absolute not in {item["url"] for item in directory_links}:
                directory_links.append({
                    "url": absolute,
                    "text": text,
                    "context": "iGaming Ontario directory link",
                })
    statement = " ".join(paragraphs).strip() or None
    if statement:
        statement = re.sub(r"\s+([.,;:])", r"\1", statement)
    warnings: List[str] = []
    operator_records: List[Dict[str, Any]] = []
    for table in _find_all(scope_node, "table"):
        tr_nodes = _find_all(table, "tr")
        header_index = None
        header_map: Dict[str, int] = {}
        for index, tr in enumerate(tr_nodes[:4]):
            cells = [
                child for child in tr.children
                if isinstance(child, _HtmlNode) and child.tag in {"th", "td"}
            ]
            labels = [_node_text(cell) for cell in cells]
            mapping = _agco_header_map(labels)
            if "company_name" in mapping and (
                "registration_number" in mapping or "registration_status" in mapping
            ):
                header_index = index
                header_map = mapping
                break
        if header_index is None:
            continue
        for tr in tr_nodes[header_index + 1:]:
            cells = [
                child for child in tr.children
                if isinstance(child, _HtmlNode) and child.tag in {"th", "td"}
            ]
            if not cells:
                continue
            values = {index: _node_text(cell) for index, cell in enumerate(cells)}
            company_name = _clean_text(values.get(header_map["company_name"], ""))
            if not company_name:
                continue
            record = {
                "company_name": company_name,
                "company_name_normalized": _normalize_party_name(company_name),
                "registration_number": _clean_text(
                    values.get(header_map.get("registration_number", -1), "")
                ) or None,
                "registration_type": _clean_text(
                    values.get(header_map.get("registration_type", -1), "")
                ) or None,
                "registration_status": _clean_text(
                    values.get(header_map.get("registration_status", -1), "")
                ) or None,
                "effective_date": _parse_iso_or_none(
                    values.get(header_map.get("effective_date", -1), "")
                ),
                "expiry_date": _parse_iso_or_none(
                    values.get(header_map.get("expiry_date", -1), "")
                ),
                "raw": values,
                "source_url": source_url,
                "source_basis": "agco_page_table",
            }
            operator_records.append(record)
    if not operator_records:
        warnings.append("agco_operator_registration_list_not_published")
    return {
        "kind": "agco_operator_register_page",
        "url": source_url,
        "title": meta["title"],
        "canonical_url": meta["canonical_url"],
        "page_modified_at": meta["page_modified_at"],
        "description": meta["description"],
        "heading": heading,
        "statement": statement,
        "paragraphs": paragraphs,
        "directory_links": directory_links,
        "directory_link_url": directory_links[0]["url"] if directory_links else None,
        "operator_records": operator_records,
        "has_operator_listing": bool(operator_records),
        "data_sha256": _sha256_json({
            "heading": heading,
            "statement": statement,
            "directory_links": [item["url"] for item in directory_links],
            "operator_records": operator_records,
        }),
        "warnings": sorted(set(warnings)),
    }


def _normalize_agco_registration_record(
    raw: Dict[str, Any],
    *,
    index: int,
    default_source_url: str,
) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError(f"invalid_agco_registration:{index}")
    def pick(*keys: str) -> str:
        for key in keys:
            value = raw.get(key)
            if value is not None and _clean_text(value):
                return _clean_text(value)
        return ""
    company_name = pick(
        "company_name", "operator_name", "name", "holder_name", "licensee_name"
    )
    if not company_name:
        raise ValidationError(
            f"empty_identifier:agco_registrations:company_name:{index}"
        )
    normalized_name = _normalize_party_name(company_name)
    registration_number = pick(
        "registration_number", "license_number", "licence_number",
        "registration_id", "certificate_number",
    ) or None
    domains = raw.get("domains") or raw.get("websites") or []
    if isinstance(domains, str):
        domains = [
            match.group(0)
            for match in re.finditer(
                r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/\S*)?",
                domains,
                re.I,
            )
        ]
    if not isinstance(domains, (list, tuple)):
        domains = []
    normalized_domains: List[str] = []
    for item in domains:
        site = _normalize_url_fields(item, base_url=default_source_url)
        if site and site["domain"] not in normalized_domains:
            normalized_domains.append(site["domain"])
    stable_registration_key = "|".join([
        normalized_name,
        registration_number or "",
        pick("registration_type", "type", "class_type"),
        pick("registration_status", "status", "status_text"),
        pick("effective_date", "issue_date", "start_date", "valid_from"),
        pick("expiry_date", "expiration_date", "end_date", "valid_to"),
    ])
    if not registration_number:
        stable_registration_key += f"|{index}"
    record = {
        "registration_id": _clean_text(raw.get("registration_id")) or _stable_id(
            "on-agco-reg",
            stable_registration_key,
        ),
        "company_name": company_name,
        "company_name_normalized": normalized_name,
        "registration_number": registration_number,
        "registration_type": pick("registration_type", "type", "class_type") or None,
        "registration_status": pick(
            "registration_status", "status", "status_text"
        ) or None,
        "effective_date": _parse_iso_or_none(
            pick("effective_date", "issue_date", "start_date", "valid_from")
        ),
        "expiry_date": _parse_iso_or_none(
            pick("expiry_date", "expiration_date", "end_date", "valid_to")
        ),
        "domains": sorted(set(normalized_domains)),
        "source_url": pick("source_url", "url") or default_source_url,
        "source_basis": pick("source_basis") or "supplied_agco_registrations",
        "raw": copy.deepcopy(raw),
        "matched_directory_operator_ids": [],
        "match_basis": [],
        "disagreement_ids": [],
        "review_required": False,
    }
    return record


def parse_ontario_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Parse a raw Ontario bundle into directory and AGCO source views."""
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    pages_raw = payload.get("pages")
    if pages_raw is not None and not isinstance(pages_raw, dict):
        raise ValidationError("invalid_payload:pages")
    pages_raw = pages_raw or {}
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    source_url = _clean_text(payload.get("source_url")) or ONTARIO_OPERATORS_URL
    agco_url = _clean_text(payload.get("agco_url")) or AGCO_OPERATORS_URL
    warnings: List[str] = []

    def page_entry(kind: str, alias: str, default_url: str) -> Dict[str, Any]:
        entry = pages_raw.get(kind)
        if entry is None and payload.get(alias) is not None:
            entry = payload.get(alias)
        if entry is None:
            raise ValidationError(f"missing_page:{kind}")
        if isinstance(entry, dict):
            url = _clean_text(entry.get("url")) or default_url
            raw_html = entry.get("html")
            if raw_html is None:
                raw_html = entry.get("content")
            if raw_html is None:
                raw_html = entry.get("body")
            sha = _clean_text(entry.get("sha256")) or None
            byte_length = entry.get("byte_length")
            content_type = _clean_text(entry.get("content_type")) or None
            etag = _clean_text(entry.get("etag")) or None
            last_modified = _clean_text(entry.get("last_modified")) or None
            http_status = entry.get("http_status")
        elif isinstance(entry, (str, bytes, bytearray)):
            url = default_url
            raw_html = entry
            sha = None
            byte_length = None
            content_type = None
            etag = None
            last_modified = None
            http_status = None
        else:
            raise ValidationError(f"invalid_page:{kind}")
        if raw_html is None:
            raise ValidationError(f"empty_page:{kind}")
        html_text = _decode_html(raw_html)
        if not html_text.strip():
            raise ValidationError(f"empty_page:{kind}")
        html_bytes = html_text.encode("utf-8")
        try:
            byte_length = int(byte_length) if byte_length is not None else len(html_bytes)
        except (TypeError, ValueError):
            byte_length = len(html_bytes)
        try:
            http_status = int(http_status) if http_status is not None else None
        except (TypeError, ValueError):
            http_status = None
        return {
            "url": url,
            "html": html_text,
            "sha256": sha or _sha256_bytes(html_bytes),
            "byte_length": byte_length,
            "content_type": content_type,
            "etag": etag,
            "last_modified": last_modified,
            "http_status": http_status,
        }

    directory_meta = page_entry(
        "igaming_ontario_directory", "operators_html", source_url
    )
    agco_meta = page_entry(
        "agco_operator_register_page", "agco_html", agco_url
    )
    directory = parse_ontario_operators_html(
        directory_meta["html"], source_url=directory_meta["url"]
    )
    agco_page = parse_agco_page_html(
        agco_meta["html"], source_url=agco_meta["url"]
    )
    warnings.extend(directory.get("warnings") or [])
    warnings.extend(agco_page.get("warnings") or [])
    agco_raw_records: List[Any] = []
    if agco_page.get("operator_records"):
        agco_raw_records.extend(agco_page.get("operator_records") or [])
    supplied = payload.get("agco_registrations")
    if supplied is not None and not isinstance(supplied, list):
        raise ValidationError("invalid_payload:agco_registrations")
    if isinstance(supplied, list):
        agco_raw_records.extend(supplied)
    agco_registrations: List[Dict[str, Any]] = []
    seen_registration_ids: set = set()
    for index, raw in enumerate(agco_raw_records, 1):
        record = _normalize_agco_registration_record(
            raw,
            index=index,
            default_source_url=agco_meta["url"],
        )
        registration_id = str(record.get("registration_id") or "")
        if registration_id in seen_registration_ids:
            raise ValidationError(
                f"duplicate_identifier:agco_registrations:{registration_id}"
            )
        seen_registration_ids.add(registration_id)
        agco_registrations.append(record)
    documents = {
        "igaming_ontario_directory": {
            "kind": "igaming_ontario_directory",
            "present": True,
            "url": directory_meta["url"],
            "title": directory.get("title"),
            "canonical_url": directory.get("canonical_url"),
            "page_modified_at": directory.get("page_modified_at"),
            "description": directory.get("description"),
            "heading": directory.get("heading"),
            "intro_text": directory.get("intro_text"),
            "declared_operator_count": directory.get("declared_operator_count"),
            "declared_gaming_website_count": directory.get(
                "declared_gaming_website_count"
            ),
            "sha256": directory_meta["sha256"],
            "data_sha256": directory.get("data_sha256"),
            "byte_length": directory_meta["byte_length"],
            "content_type": directory_meta["content_type"],
            "etag": directory_meta["etag"],
            "last_modified": directory_meta["last_modified"],
            "http_status": directory_meta["http_status"],
            "operators": len(directory.get("operators") or []),
            "sites": len(directory.get("sites") or []),
        },
        "agco_operator_register_page": {
            "kind": "agco_operator_register_page",
            "present": True,
            "url": agco_meta["url"],
            "title": agco_page.get("title"),
            "canonical_url": agco_page.get("canonical_url"),
            "page_modified_at": agco_page.get("page_modified_at"),
            "description": agco_page.get("description"),
            "heading": agco_page.get("heading"),
            "statement": agco_page.get("statement"),
            "paragraphs": agco_page.get("paragraphs") or [],
            "directory_links": agco_page.get("directory_links") or [],
            "directory_link_url": agco_page.get("directory_link_url"),
            "has_operator_listing": bool(agco_page.get("operator_records")),
            "operator_records": len(agco_page.get("operator_records") or []),
            "sha256": agco_meta["sha256"],
            "data_sha256": agco_page.get("data_sha256"),
            "byte_length": agco_meta["byte_length"],
            "content_type": agco_meta["content_type"],
            "etag": agco_meta["etag"],
            "last_modified": agco_meta["last_modified"],
            "http_status": agco_meta["http_status"],
        },
    }
    return {
        "source_url": directory_meta["url"],
        "agco_url": agco_meta["url"],
        "retrieved_at": retrieved_at,
        "documents": documents,
        "directory": directory,
        "agco_page": agco_page,
        "agco_registrations": agco_registrations,
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_site(site: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "brand_name": site.get("brand_name"),
        "display_title": site.get("display_title"),
        "url": site.get("url"),
        "host": site.get("host"),
        "domain": site.get("domain"),
        "path": site.get("path"),
        "query": site.get("query"),
        "offerings": sorted(set(site.get("offerings") or [])),
        "logo_src": site.get("logo_src"),
    }


def _canonical_operators(directory: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for operator in directory.get("operators") or []:
        rows.append({
            "operator_name": operator.get("operator_name"),
            "operator_name_normalized": operator.get("operator_name_normalized"),
            "directory_presence": {
                "listed": bool(
                    (operator.get("directory_presence") or {}).get("listed")
                ),
                "operator_name": (
                    (operator.get("directory_presence") or {}).get("operator_name")
                    or operator.get("operator_name")
                ),
                "site_count": int(
                    (operator.get("directory_presence") or {}).get("site_count")
                    or len(operator.get("sites") or [])
                ),
                "offerings": sorted(set(
                    (operator.get("directory_presence") or {}).get("offerings")
                    or operator.get("offerings")
                    or []
                )),
            },
            "sites": sorted(
                (_canonical_site(site) for site in operator.get("sites") or []),
                key=lambda item: (
                    str(item.get("host") or ""),
                    str(item.get("path") or ""),
                    str(item.get("query") or ""),
                    str(item.get("url") or ""),
                    str(item.get("brand_name") or ""),
                ),
            ),
        })
    rows.sort(key=lambda item: str(item.get("operator_name_normalized") or ""))
    return rows


def _canonical_agco_registration(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "registration_id": record.get("registration_id"),
        "company_name": record.get("company_name"),
        "company_name_normalized": record.get("company_name_normalized"),
        "registration_number": record.get("registration_number"),
        "registration_type": record.get("registration_type"),
        "registration_status": record.get("registration_status"),
        "effective_date": record.get("effective_date"),
        "expiry_date": record.get("expiry_date"),
        "domains": sorted(record.get("domains") or []),
        "source_url": record.get("source_url"),
        "source_basis": record.get("source_basis"),
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    dir_doc = documents.get("igaming_ontario_directory") or {}
    agco_doc = documents.get("agco_operator_register_page") or {}
    canonical_documents = {
        "igaming_ontario_directory": {
            "present": bool(dir_doc.get("present")),
            "title": dir_doc.get("title"),
            "canonical_url": dir_doc.get("canonical_url"),
            "page_modified_at": dir_doc.get("page_modified_at"),
            "heading": dir_doc.get("heading"),
            "declared_operator_count": dir_doc.get("declared_operator_count"),
            "declared_gaming_website_count": dir_doc.get(
                "declared_gaming_website_count"
            ),
        },
        "agco_operator_register_page": {
            "present": bool(agco_doc.get("present")),
            "title": agco_doc.get("title"),
            "canonical_url": agco_doc.get("canonical_url"),
            "heading": agco_doc.get("heading"),
            "statement": agco_doc.get("statement"),
            "directory_link_url": agco_doc.get("directory_link_url"),
            "has_operator_listing": bool(agco_doc.get("has_operator_listing")),
            "operator_records": agco_doc.get("operator_records"),
        },
    }
    directory = source.get("directory") or {}
    agco_page = source.get("agco_page") or {}
    agco_records = [
        _canonical_agco_registration(record)
        for record in (source.get("agco_registrations") or [])
    ]
    agco_records.sort(key=lambda item: str(item.get("registration_id") or ""))
    return {
        "documents": canonical_documents,
        "operators": _canonical_operators(directory),
        "agco_page_records": [
            {
                "company_name": record.get("company_name"),
                "registration_number": record.get("registration_number"),
                "registration_status": record.get("registration_status"),
                "registration_type": record.get("registration_type"),
            }
            for record in (agco_page.get("operator_records") or [])
        ],
        "agco_registrations": agco_records,
    }


def compute_ontario_content_hash(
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

def _disagreement(
    *,
    scope: str,
    disagreement_type: str,
    company_name: str,
    normalized_name: str,
    holder_id: Optional[str],
    field: Optional[str] = None,
    values: Optional[Dict[str, Any]] = None,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload = {
        "scope": scope,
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
        "disagreement_id": _stable_id("on-disagreement", key),
        **payload,
    }


def _status_is_inactive(value: Any) -> bool:
    text = _clean_text(value).casefold()
    return any(word in text for word in (
        "revok", "suspend", "cancel", "expir", "lapsed", "inactive", "cease",
        "surrend", "withdraw",
    ))


def build_ontario_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    directory = copy.deepcopy(source.get("directory") or {})
    agco_page = copy.deepcopy(source.get("agco_page") or {})
    directory_operators = [
        copy.deepcopy(item) for item in (directory.get("operators") or [])
    ]
    directory_sites = [
        copy.deepcopy(item) for item in (directory.get("sites") or [])
    ]
    agco_registrations = [
        copy.deepcopy(item) for item in (source.get("agco_registrations") or [])
    ]
    if not directory_operators:
        raise ValidationError("empty_table:igaming_ontario_directory")
    if not directory_sites:
        raise ValidationError("empty_table:igaming_ontario_directory_sites")
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])
    directory_url = (
        (documents.get("igaming_ontario_directory") or {}).get("url")
        or source.get("source_url")
        or ONTARIO_OPERATORS_URL
    )
    agco_url = (
        (documents.get("agco_operator_register_page") or {}).get("url")
        or source.get("agco_url")
        or AGCO_OPERATORS_URL
    )
    declared_operators = directory.get("declared_operator_count")
    declared_sites = directory.get("declared_gaming_website_count")
    disagreements: List[Dict[str, Any]] = []
    if declared_operators is not None and int(declared_operators) != len(directory_operators):
        disagreements.append(_disagreement(
            scope="directory_summary",
            disagreement_type="directory_declared_operator_count_mismatch",
            company_name="iGaming Ontario directory summary",
            normalized_name="directory summary",
            holder_id=None,
            field="declared_operator_count",
            values={
                "declared": declared_operators,
                "parsed": len(directory_operators),
            },
        ))
    if declared_sites is not None and int(declared_sites) != len(directory_sites):
        disagreements.append(_disagreement(
            scope="directory_summary",
            disagreement_type="directory_declared_site_count_mismatch",
            company_name="iGaming Ontario directory summary",
            normalized_name="directory summary",
            holder_id=None,
            field="declared_gaming_website_count",
            values={
                "declared": declared_sites,
                "parsed": len(directory_sites),
            },
        ))

    operator_by_norm: Dict[str, Dict[str, Any]] = {}
    operator_by_domain: Dict[str, List[Dict[str, Any]]] = {}
    for operator in directory_operators:
        normalized = str(operator.get("operator_name_normalized") or "") or _normalize_party_name(
            operator.get("operator_name")
        )
        operator["operator_name_normalized"] = normalized
        operator["directory_presence"] = operator.get("directory_presence") or {
            "listed": True,
            "source_url": directory_url,
            "operator_name": operator.get("operator_name"),
            "site_count": len(operator.get("sites") or []),
            "offerings": list(operator.get("offerings") or []),
        }
        operator["directory_present"] = True
        operator["directory_listed"] = True
        operator["agco_registrations"] = []
        operator["agco_registration"] = None
        operator["agco_registration_ids"] = []
        operator["agco_registration_numbers"] = []
        operator["agco_registered"] = None
        operator["agco_registration_status"] = "not_checked"
        operator["disagreement_ids"] = []
        operator["disagreement_types"] = []
        operator["review_required"] = False
        operator_by_norm[normalized] = operator
        for domain in operator.get("domain_names") or []:
            operator_by_domain.setdefault(domain, []).append(operator)

    directory_has_agco_listing = bool(agco_registrations)
    for registration in agco_registrations:
        normalized = str(
            registration.get("company_name_normalized") or ""
        ) or _normalize_party_name(registration.get("company_name"))
        registration["company_name_normalized"] = normalized
        registration["matched_directory_operator_ids"] = []
        registration["match_basis"] = []
        registration["disagreement_ids"] = []
        registration["review_required"] = False
        matched_operator = operator_by_norm.get(normalized)
        if matched_operator is not None:
            registration["matched_directory_operator_ids"].append(
                matched_operator["operator_id"]
            )
            registration["match_basis"].append("company_name")
        else:
            for domain in registration.get("domains") or []:
                for candidate in operator_by_domain.get(domain, []):
                    if candidate["operator_id"] not in registration["matched_directory_operator_ids"]:
                        registration["matched_directory_operator_ids"].append(
                            candidate["operator_id"]
                        )
                        registration["match_basis"].append(f"domain:{domain}")
                        matched_operator = matched_operator or candidate
        if registration["matched_directory_operator_ids"]:
            for operator_id in registration["matched_directory_operator_ids"]:
                operator = next(
                    (item for item in directory_operators if item["operator_id"] == operator_id),
                    None,
                )
                if operator is None:
                    continue
                operator["agco_registrations"].append(registration)
                operator["agco_registration_ids"].append(
                    registration["registration_id"]
                )
                if registration.get("registration_number"):
                    operator["agco_registration_numbers"].append(
                        registration["registration_number"]
                    )
                operator["agco_registration"] = operator["agco_registrations"][0]
                operator["agco_registered"] = True
                operator["agco_registration_status"] = "matched"
                if _status_is_inactive(registration.get("registration_status")):
                    disagreement = _disagreement(
                        scope="agco",
                        disagreement_type="agco_registration_not_active",
                        company_name=operator["operator_name"],
                        normalized_name=normalized,
                        holder_id=operator["operator_id"],
                        field="registration_status",
                        values={
                            "registration_id": registration["registration_id"],
                            "registration_number": registration.get("registration_number"),
                            "registration_status": registration.get("registration_status"),
                        },
                    )
                    disagreements.append(disagreement)
                    operator["disagreement_ids"].append(disagreement["disagreement_id"])
                    operator["disagreement_types"] = sorted(
                        set(operator["disagreement_types"]) | {"agco_registration_not_active"}
                    )
                    operator["review_required"] = True
                    registration["disagreement_ids"].append(disagreement["disagreement_id"])
                    registration["review_required"] = True
        else:
            registration["review_required"] = True
            disagreement = _disagreement(
                scope="agco",
                disagreement_type="agco_registration_not_in_directory",
                company_name=str(registration.get("company_name") or ""),
                normalized_name=normalized,
                holder_id=registration["registration_id"],
                values={
                    "agco_registration": {
                        "registration_number": registration.get("registration_number"),
                        "registration_status": registration.get("registration_status"),
                        "registration_type": registration.get("registration_type"),
                        "domains": registration.get("domains"),
                    }
                },
                details={
                    "possible_directory_matches": [
                        {
                            "operator_name": item["operator_name"],
                            "operator_id": item["operator_id"],
                        }
                        for key, item in operator_by_norm.items()
                        if len(_compact_name(key)) >= 4
                        and len(_compact_name(normalized)) >= 4
                        and (
                            _compact_name(key) in _compact_name(normalized)
                            or _compact_name(normalized) in _compact_name(key)
                        )
                    ][:10],
                },
            )
            disagreements.append(disagreement)
            registration["disagreement_ids"].append(disagreement["disagreement_id"])

    for operator in directory_operators:
        if not operator.get("agco_registrations"):
            if directory_has_agco_listing:
                operator["agco_registered"] = False
                operator["agco_registration_status"] = "not_found_in_agco_source"
                disagreement = _disagreement(
                    scope="agco",
                    disagreement_type="directory_operator_not_in_agco_registrations",
                    company_name=operator["operator_name"],
                    normalized_name=operator["operator_name_normalized"],
                    holder_id=operator["operator_id"],
                    values={
                        "directory_operator": {
                            "operator_name": operator["operator_name"],
                            "site_count": len(operator.get("sites") or []),
                            "domains": operator.get("domain_names") or [],
                        }
                    },
                    details={
                        "possible_agco_matches": [
                            {
                                "company_name": record["company_name"],
                                "registration_id": record["registration_id"],
                                "registration_number": record.get("registration_number"),
                            }
                            for record in agco_registrations
                            if len(_compact_name(operator["operator_name_normalized"])) >= 4
                            and len(_compact_name(record["company_name_normalized"])) >= 4
                            and (
                                _compact_name(operator["operator_name_normalized"])
                                in _compact_name(record["company_name_normalized"])
                                or _compact_name(record["company_name_normalized"])
                                in _compact_name(operator["operator_name_normalized"])
                            )
                        ][:10],
                    },
                )
                disagreements.append(disagreement)
                operator["disagreement_ids"].append(disagreement["disagreement_id"])
                operator["disagreement_types"] = sorted(
                    set(operator["disagreement_types"])
                    | {"directory_operator_not_in_agco_registrations"}
                )
                operator["review_required"] = True
        # AGCO registration status is explicitly separate from directory presence.
        if operator["agco_registration_status"] == "not_checked":
            if directory_has_agco_listing:
                operator["agco_registration_status"] = "not_found_in_agco_source"
            else:
                operator["agco_registration_status"] = "not_published_on_agco_page"
        operator["agco_registration_ids"] = sorted(set(
            operator.get("agco_registration_ids") or []
        ))
        operator["agco_registration_numbers"] = sorted(set(
            operator.get("agco_registration_numbers") or []
        ))

    disagreements.sort(
        key=lambda item: (
            str(item.get("scope") or ""),
            str(item.get("type") or ""),
            str(item.get("normalized_name") or ""),
            str(item.get("disagreement_id") or ""),
        )
    )
    disagreement_map = {
        item["disagreement_id"]: item for item in disagreements
    }
    for operator in directory_operators:
        operator["disagreement_ids"] = sorted({
            item_id for item_id in operator.get("disagreement_ids") or []
            if item_id in disagreement_map
        })
        operator["review_required"] = bool(operator["disagreement_ids"]) or bool(
            operator.get("review_required")
        )
    for registration in agco_registrations:
        registration["disagreement_ids"] = sorted({
            item_id for item_id in registration.get("disagreement_ids") or []
            if item_id in disagreement_map
        })
        registration["review_required"] = bool(registration["disagreement_ids"]) or bool(
            registration.get("review_required")
        )

    domain_aggregates: Dict[str, Dict[str, Any]] = {}
    for site in directory_sites:
        domain = str(site.get("domain") or "")
        if not domain:
            continue
        aggregate = domain_aggregates.get(domain)
        if aggregate is None:
            aggregate = {
                "domain": domain,
                "hosts": set(),
                "site_ids": set(),
                "site_names": set(),
                "operator_ids": set(),
                "operator_names": set(),
                "offerings": set(),
                "review_required": False,
            }
            domain_aggregates[domain] = aggregate
        aggregate["hosts"].add(str(site.get("host") or ""))
        aggregate["site_ids"].add(str(site.get("site_id") or ""))
        if site.get("brand_name"):
            aggregate["site_names"].add(str(site.get("brand_name")))
        aggregate["operator_ids"].add(str(site.get("operator_id") or ""))
        aggregate["operator_names"].add(str(site.get("operator_name") or ""))
        for offering in site.get("offerings") or []:
            aggregate["offerings"].add(str(offering))
        operator = operator_by_norm.get(
            _normalize_party_name(site.get("operator_name"))
        )
        if operator and operator.get("review_required"):
            aggregate["review_required"] = True
    domains: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        site_ids = sorted(filter(None, aggregate["site_ids"]))
        operator_ids = sorted(filter(None, aggregate["operator_ids"]))
        domains.append({
            "domain": domain,
            "hosts": sorted(filter(None, aggregate["hosts"])),
            "site_ids": site_ids,
            "site_names": sorted(filter(None, aggregate["site_names"])),
            "operator_ids": operator_ids,
            "operator_names": sorted(filter(None, aggregate["operator_names"])),
            "site_count": len(site_ids),
            "operator_count": len(operator_ids),
            "is_multi_site": len(site_ids) > 1,
            "is_multi_operator": len(operator_ids) > 1,
            "offerings": sorted(filter(None, aggregate["offerings"])),
            "directory_present": True,
            "review_required": bool(aggregate["review_required"]),
        })

    directory_meta = documents.get("igaming_ontario_directory") or {}
    agco_meta = documents.get("agco_operator_register_page") or {}
    agco_coverage = {
        "source_url": agco_url,
        "title": agco_meta.get("title"),
        "heading": agco_meta.get("heading"),
        "statement": agco_meta.get("statement") or agco_page.get("statement"),
        "directory_link_url": (
            agco_meta.get("directory_link_url")
            or agco_page.get("directory_link_url")
        ),
        "has_operator_listing": bool(
            agco_meta.get("has_operator_listing")
            or agco_page.get("operator_records")
        ),
        "page_operator_record_count": len(
            agco_page.get("operator_records") or []
        ),
        "supplied_agco_registration_count": len(agco_registrations),
        "registration_details_status": (
            "structured_agco_registrations_supplied"
            if agco_registrations
            else "not_published_on_agco_page"
        ),
        "note": (
            "Directory presence is recorded separately from AGCO registration "
            "details. The AGCO page currently delegates the directory to "
            "iGaming Ontario and publishes no per-operator registration rows."
        ),
    }
    if agco_registrations:
        warnings = [
            item for item in warnings
            if item != "agco_operator_registration_list_not_published"
        ]
    elif "agco_operator_registration_list_not_published" not in warnings:
        warnings.append("agco_operator_registration_list_not_published")

    offerings_counter = Counter(
        offering
        for site in directory_sites
        for offering in (site.get("offerings") or [])
    )
    counts = {
        "declared_operators": int(declared_operators or 0),
        "declared_gaming_websites": int(declared_sites or 0),
        "operators": len(directory_operators),
        "sites": len(directory_sites),
        "unique_domains": len(domains),
        "domains_with_multiple_sites": sum(
            1 for item in domains if item.get("is_multi_site")
        ),
        "domains_with_multiple_operators": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "offering_links": sum(
            len(site.get("offerings") or []) for site in directory_sites
        ),
        "agco_registration_records": len(agco_registrations),
        "agco_matched_registrations": sum(
            1 for item in agco_registrations
            if item.get("matched_directory_operator_ids")
        ),
        "agco_unmatched_registrations": sum(
            1 for item in agco_registrations
            if not item.get("matched_directory_operator_ids")
        ),
        "operators_with_agco_registration": sum(
            1 for item in directory_operators if item.get("agco_registered") is True
        ),
        "operators_without_agco_registration": sum(
            1 for item in directory_operators if item.get("agco_registered") is not True
        ),
        "disagreements": len(disagreements),
        "operators_with_disagreements": sum(
            1 for item in directory_operators if item.get("review_required")
        ),
    }
    fields_by_kind = {
        "igaming_ontario_directory": [
            "operator_id", "operator_name", "directory_presence", "sites",
            "site_count", "domain_names", "offerings", "agco_registration_status",
        ],
        "agco_operator_register_page": [
            "title", "heading", "statement", "directory_link_url",
            "has_operator_listing", "operator_records",
        ],
    }
    tables = {}
    for kind in PAGE_KINDS:
        meta = documents.get(kind) or {}
        tables[kind] = {
            "present": bool(meta.get("present", True)),
            "url": meta.get("url"),
            "title": meta.get("title"),
            "canonical_url": meta.get("canonical_url"),
            "page_modified_at": meta.get("page_modified_at"),
            "heading": meta.get("heading"),
            "statement": meta.get("statement"),
            "directory_link_url": meta.get("directory_link_url"),
            "has_operator_listing": meta.get("has_operator_listing"),
            "sha256": meta.get("sha256"),
            "data_sha256": meta.get("data_sha256"),
            "byte_length": meta.get("byte_length"),
            "http_status": meta.get("http_status"),
            "operators": len(directory_operators),
            "sites": len(directory_sites),
            "records": len(agco_registrations)
            if kind == "agco_operator_register_page"
            else None,
            "fields": fields_by_kind[kind],
        }

    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": directory_url,
        "register_url": directory_url,
        "agco_source_url": agco_url,
        "parser_version": PARSER_VERSION,
        "directory_summary": {
            "url": directory_url,
            "title": directory.get("title"),
            "heading": directory.get("heading"),
            "page_modified_at": directory.get("page_modified_at"),
            "declared_operator_count": declared_operators,
            "declared_gaming_website_count": declared_sites,
            "parsed_operator_count": len(directory_operators),
            "parsed_gaming_website_count": len(directory_sites),
        },
        "agco_coverage": agco_coverage,
        "counts": counts,
        "status_counts": {
            "directory_presence": {
                "listed": sum(
                    1 for item in directory_operators if item.get("directory_listed")
                ),
            },
            "agco_registration_status": dict(sorted(Counter(
                str(item.get("agco_registration_status") or "unknown")
                for item in directory_operators
            ).items())),
            "offerings": dict(sorted(offerings_counter.items())),
            "disagreement_types": dict(sorted(Counter(
                str(item.get("type") or "unknown") for item in disagreements
            ).items())),
        },
        "notes": [
            "iGaming Ontario directory presence is recorded separately from AGCO registration details; directory presence is not treated as AGCO registration proof.",
            "The AGCO public page currently delegates the operator directory to iGaming Ontario and publishes no per-operator registration rows; that explicit coverage gap is retained.",
            "Structured AGCO registration rows are preserved separately and reconciled without overwriting directory presence.",
            "Websites and offerings are preserved exactly as published in the directory, including URLs with query parameters and distinct subdomains.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; warnings are retained for review.",
        ],
        "tables": tables,
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "operators": directory_operators,
        "sites": directory_sites,
        "domains": domains,
        "agco_registrations": agco_registrations,
        "disagreements": disagreements,
    }


def parse_ontario_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_ontario_index(parse_ontario_source_payload(payload, now=now))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_ontario_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    """Validate an Ontario index against structural rules and last snapshot."""
    if not isinstance(index, dict):
        raise ValidationError("invalid_index_shape")
    for key in (
        "operators", "sites", "domains", "agco_registrations", "disagreements",
    ):
        if not isinstance(index.get(key), list):
            raise ValidationError(f"invalid_index_shape:{key}")
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    for key in _DROP_CHECK_KEYS:
        if int(counts.get(key) or 0) <= 0:
            raise ValidationError(f"empty_index:{key}")
    tables = index.get("tables") if isinstance(index.get("tables"), dict) else {}
    for kind in PAGE_KINDS:
        if not isinstance(tables.get(kind), dict):
            raise ValidationError(f"missing_table_summary:{kind}")
        if not tables[kind].get("present"):
            raise ValidationError(f"missing_required_page:{kind}")
    agco_coverage = index.get("agco_coverage")
    if not isinstance(agco_coverage, dict):
        raise ValidationError("missing_agco_coverage")
    if not agco_coverage.get("directory_link_url") and not agco_coverage.get("statement"):
        raise ValidationError("missing_agco_separation_evidence")

    operator_map: Dict[str, Dict[str, Any]] = {}
    operator_names: set = set()
    site_map: Dict[str, Dict[str, Any]] = {}
    site_keys: set = set()
    for operator in index.get("operators") or []:
        if not isinstance(operator, dict):
            raise ValidationError("invalid_operator")
        operator_id = str(operator.get("operator_id") or "").strip()
        if not operator_id:
            raise ValidationError("empty_identifier:operators:operator_id")
        if operator_id in operator_map:
            raise ValidationError(f"duplicate_identifier:operators:{operator_id}")
        operator_name = str(operator.get("operator_name") or "").strip()
        if not operator_name:
            raise ValidationError(f"empty_identifier:operators:{operator_id}")
        normalized = _normalize_party_name(operator_name)
        if normalized in operator_names:
            raise ValidationError(
                f"duplicate_identifier:operators:{normalized}"
            )
        operator_names.add(normalized)
        presence = operator.get("directory_presence")
        if not isinstance(presence, dict) or not presence.get("listed"):
            raise ValidationError(f"missing_directory_presence:{operator_id}")
        if operator.get("directory_present") is not True or operator.get("directory_listed") is not True:
            raise ValidationError(f"invalid_directory_presence:{operator_id}")
        if "agco_registration_status" not in operator:
            raise ValidationError(f"missing_agco_separation:{operator_id}")
        sites = operator.get("sites")
        if not isinstance(sites, list) or not sites:
            raise ValidationError(f"empty_identifier:operators:sites:{operator_id}")
        if int(operator.get("site_count") or 0) != len(sites):
            raise ValidationError(f"site_count_mismatch:operators:{operator_id}")
        for site in sites:
            if not isinstance(site, dict):
                raise ValidationError(f"invalid_site:operators:{operator_id}")
            site_id = str(site.get("site_id") or "").strip()
            if not site_id:
                raise ValidationError(f"empty_identifier:sites:site_id:{operator_id}")
            if site_id in site_map:
                raise ValidationError(f"duplicate_identifier:sites:{site_id}")
            if str(site.get("operator_id") or "") != operator_id:
                raise ValidationError(f"operator_id_mismatch:sites:{site_id}")
            if not str(site.get("operator_name") or "").strip():
                raise ValidationError(f"empty_identifier:sites:operator_name:{site_id}")
            if not isinstance(site.get("offerings"), list):
                raise ValidationError(f"invalid_offerings:sites:{site_id}")
            host = str(site.get("host") or "")
            domain = str(site.get("domain") or "")
            expected = host[4:] if host.startswith("www.") else host
            if not host or not domain or expected != domain:
                raise ValidationError(f"domain_mismatch:sites:{site_id}")
            if not str(site.get("url") or "").startswith(("http://", "https://")):
                raise ValidationError(f"invalid_url:sites:{site_id}")
            site_key = "|".join([
                operator_id, host,
                str(site.get("path") or ""),
                str(site.get("query") or ""),
            ])
            if site_key in site_keys:
                raise ValidationError(
                    f"duplicate_identifier:sites:{operator_id}:{host}"
                )
            site_keys.add(site_key)
            site_map[site_id] = site
        operator_map[operator_id] = operator

    flat_sites = index.get("sites") or []
    if len(flat_sites) != len(site_map):
        raise ValidationError("site_list_count_mismatch")
    for site in flat_sites:
        if not isinstance(site, dict):
            raise ValidationError("invalid_site:sites")
        site_id = str(site.get("site_id") or "")
        nested = site_map.get(site_id)
        if nested is None:
            raise ValidationError(f"missing_operator_site_reference:{site_id}")
        if str(site.get("operator_id") or "") != str(nested.get("operator_id") or ""):
            raise ValidationError(f"operator_id_mismatch:sites:{site_id}")
        if site != nested:
            raise ValidationError(f"site_copy_mismatch:sites:{site_id}")

    registration_map: Dict[str, Dict[str, Any]] = {}
    for registration in index.get("agco_registrations") or []:
        if not isinstance(registration, dict):
            raise ValidationError("invalid_agco_registration")
        registration_id = str(registration.get("registration_id") or "").strip()
        if not registration_id:
            raise ValidationError("empty_identifier:agco_registrations")
        if registration_id in registration_map:
            raise ValidationError(
                f"duplicate_identifier:agco_registrations:{registration_id}"
            )
        if not str(registration.get("company_name") or "").strip():
            raise ValidationError(
                f"empty_identifier:agco_registrations:company_name:{registration_id}"
            )
        for operator_id in registration.get("matched_directory_operator_ids") or []:
            if str(operator_id) not in operator_map:
                raise ValidationError(
                    f"missing_operator_reference:agco_registrations:{registration_id}"
                )
        registration_map[registration_id] = registration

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
        if scope == "directory_summary":
            if holder_id:
                raise ValidationError(
                    f"unexpected_holder_reference:disagreements:{disagreement_id}"
                )
        elif scope == "agco":
            if item.get("type") == "agco_registration_not_in_directory":
                if holder_id not in registration_map:
                    raise ValidationError(
                        f"missing_registration_reference:disagreements:{disagreement_id}"
                    )
            elif holder_id not in operator_map:
                raise ValidationError(
                    f"missing_operator_reference:disagreements:{disagreement_id}"
                )
        else:
            raise ValidationError(f"invalid_disagreement_scope:{disagreement_id}")
    for operator in index.get("operators") or []:
        for disagreement_id in operator.get("disagreement_ids") or []:
            if disagreement_id not in disagreement_ids:
                raise ValidationError(
                    f"missing_disagreement_reference:operators:{operator.get('operator_id')}"
                )
        if bool(operator.get("review_required")) != bool(
            operator.get("disagreement_ids")
        ):
            raise ValidationError(
                f"review_flag_mismatch:operators:{operator.get('operator_id')}"
            )
    for registration in index.get("agco_registrations") or []:
        for disagreement_id in registration.get("disagreement_ids") or []:
            if disagreement_id not in disagreement_ids:
                raise ValidationError(
                    f"missing_disagreement_reference:agco_registrations:{registration.get('registration_id')}"
                )
        if bool(registration.get("review_required")) != bool(
            registration.get("disagreement_ids")
        ):
            raise ValidationError(
                f"review_flag_mismatch:agco_registrations:{registration.get('registration_id')}"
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
        if not domain_row.get("directory_present"):
            raise ValidationError(f"domain_without_directory:{domain}")
        for site_id in domain_row.get("site_ids") or []:
            site = site_map.get(str(site_id))
            if site is None:
                raise ValidationError(
                    f"missing_site_reference:domains:{site_id}"
                )
            if site.get("domain") != domain:
                raise ValidationError(
                    f"domain_site_mismatch:domains:{site_id}"
                )
        for operator_id in domain_row.get("operator_ids") or []:
            if str(operator_id) not in operator_map:
                raise ValidationError(
                    f"missing_operator_reference:domains:{operator_id}"
                )
        if int(domain_row.get("site_count") or 0) != len(
            domain_row.get("site_ids") or []
        ):
            raise ValidationError(f"site_count_mismatch:domains:{domain}")
        if int(domain_row.get("operator_count") or 0) != len(
            domain_row.get("operator_ids") or []
        ):
            raise ValidationError(f"operator_count_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_operator")) != (
            int(domain_row.get("operator_count") or 0) > 1
        ):
            raise ValidationError(f"multi_operator_flag_mismatch:domains:{domain}")
    site_domains = {
        str(site.get("domain") or "") for site in site_map.values()
    }
    if site_domains - domain_names:
        raise ValidationError(
            f"missing_domain_aggregate:{sorted(site_domains - domain_names)[0]}"
        )

    derived = {
        "operators": len(operator_map),
        "sites": len(site_map),
        "unique_domains": len(domain_names),
        "domains_with_multiple_sites": sum(
            1 for item in index.get("domains") or []
            if item.get("is_multi_site")
        ),
        "domains_with_multiple_operators": sum(
            1 for item in index.get("domains") or []
            if item.get("is_multi_operator")
        ),
        "offering_links": sum(
            len(site.get("offerings") or []) for site in site_map.values()
        ),
        "agco_registration_records": len(registration_map),
        "agco_matched_registrations": sum(
            1 for item in registration_map.values()
            if item.get("matched_directory_operator_ids")
        ),
        "agco_unmatched_registrations": sum(
            1 for item in registration_map.values()
            if not item.get("matched_directory_operator_ids")
        ),
        "operators_with_agco_registration": sum(
            1 for item in operator_map.values()
            if item.get("agco_registered") is True
        ),
        "operators_without_agco_registration": sum(
            1 for item in operator_map.values()
            if item.get("agco_registered") is not True
        ),
        "disagreements": len(disagreement_ids),
        "operators_with_disagreements": sum(
            1 for item in operator_map.values()
            if item.get("review_required")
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

def _operator_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for operator in index.get("operators") or []:
        key = str(operator.get("operator_name_normalized") or "")
        if not key:
            continue
        result[key] = {
            "operator_id": operator.get("operator_id"),
            "operator_name": operator.get("operator_name"),
            "site_ids": sorted(
                str(site.get("site_id") or "")
                for site in (operator.get("sites") or [])
            ),
            "domains": sorted(operator.get("domain_names") or []),
            "agco_registration_status": operator.get("agco_registration_status"),
            "agco_registration_ids": sorted(
                operator.get("agco_registration_ids") or []
            ),
            "review_required": bool(operator.get("review_required")),
        }
    return result


def _site_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for site in index.get("sites") or []:
        site_id = str(site.get("site_id") or "")
        if not site_id:
            continue
        result[site_id] = {
            "site_id": site_id,
            "operator_id": site.get("operator_id"),
            "operator_name": site.get("operator_name"),
            "brand_name": site.get("brand_name"),
            "url": site.get("url"),
            "offerings": list(site.get("offerings") or []),
        }
    return result


def _registration_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for record in index.get("agco_registrations") or []:
        registration_id = str(record.get("registration_id") or "")
        if not registration_id:
            continue
        result[registration_id] = {
            "registration_id": registration_id,
            "company_name": record.get("company_name"),
            "registration_number": record.get("registration_number"),
            "registration_status": record.get("registration_status"),
            "matched_directory_operator_ids": sorted(
                record.get("matched_directory_operator_ids") or []
            ),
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


def compute_ontario_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
    prev_operators = _operator_map(previous)
    new_operators = _operator_map(current)
    prev_sites = _site_map(previous)
    new_sites = _site_map(current)
    prev_regs = _registration_map(previous)
    new_regs = _registration_map(current)
    prev_disagreements = _disagreement_map(previous)
    new_disagreements = _disagreement_map(current)
    site_changes = []
    for site_id in sorted(set(prev_sites) & set(new_sites)):
        before, after = prev_sites[site_id], new_sites[site_id]
        if (
            before["url"] != after["url"]
            or before["brand_name"] != after["brand_name"]
            or before["offerings"] != after["offerings"]
        ):
            site_changes.append({
                "site_id": site_id,
                "operator_name": after["operator_name"],
                "from": before,
                "to": after,
            })
    agco_status_changes = []
    for key in sorted(set(prev_operators) & set(new_operators)):
        before, after = prev_operators[key], new_operators[key]
        if before["agco_registration_status"] != after["agco_registration_status"]:
            agco_status_changes.append({
                "operator_id": after["operator_id"],
                "operator_name": after["operator_name"],
                "from": before["agco_registration_status"],
                "to": after["agco_registration_status"],
            })
    disagreements_added = [
        new_disagreements[item] for item in sorted(
            set(new_disagreements) - set(prev_disagreements)
        )
    ]
    disagreements_removed = [
        prev_disagreements[item] for item in sorted(
            set(prev_disagreements) - set(new_disagreements)
        )
    ]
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
        "operators_added": len(set(new_operators) - set(prev_operators)),
        "operators_removed": len(set(prev_operators) - set(new_operators)),
        "sites_added": len(set(new_sites) - set(prev_sites)),
        "sites_removed": len(set(prev_sites) - set(new_sites)),
        "site_changes": site_changes[:100],
        "site_change_count": len(site_changes),
        "agco_registrations_added": len(set(new_regs) - set(prev_regs)),
        "agco_registrations_removed": len(set(prev_regs) - set(new_regs)),
        "operator_agco_status_changes": agco_status_changes[:100],
        "operator_agco_status_change_count": len(agco_status_changes),
        "disagreements_added": disagreements_added[:100],
        "disagreements_added_count": len(disagreements_added),
        "disagreements_removed": disagreements_removed[:100],
        "disagreements_removed_count": len(disagreements_removed),
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_ontario_register_text(index: Dict[str, Any]) -> str:
    """Render the full Ontario index as a readable text file."""
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    lines: List[str] = [
        "iGaming Ontario / AGCO Contracted Operator Directory",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Directory URL: {index.get('register_url', ONTARIO_OPERATORS_URL)}",
        f"AGCO source URL: {index.get('agco_source_url', AGCO_OPERATORS_URL)}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "CONTRACTED OPERATORS AND DIRECTORY SITES",
        "",
    ]
    for operator in index.get("operators") or []:
        lines.append(
            f"{operator.get('operator_id', '')} | {operator.get('operator_name', '')} | "
            f"directory_present={str(bool(operator.get('directory_present'))).lower()} | "
            f"sites={operator.get('site_count', 0)} | "
            f"agco_status={operator.get('agco_registration_status')} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        for site in operator.get("sites") or []:
            lines.append(
                f"  Site {site.get('site_index', '')}: {site.get('brand_name', '')} | "
                f"{site.get('url', '')} | host={site.get('host', '')} | "
                f"domain={site.get('domain', '')} | "
                f"offerings={','.join(site.get('offerings') or [])}"
            )
        if operator.get("agco_registration_numbers"):
            lines.append(
                "  AGCO registrations: "
                + ", ".join(operator.get("agco_registration_numbers") or [])
            )
        if operator.get("disagreement_types"):
            lines.append(
                "  Disagreements: " + ",".join(operator.get("disagreement_types") or [])
            )
        lines.append("")

    lines.extend(["AGCO REGISTRATION COVERAGE (SEPARATE FROM DIRECTORY)", ""])
    coverage = index.get("agco_coverage") or {}
    lines.append(
        f"Source: {coverage.get('source_url', '')} | "
        f"listing_published={str(bool(coverage.get('has_operator_listing'))).lower()} | "
        f"details_status={coverage.get('registration_details_status', '')}"
    )
    if coverage.get("statement"):
        lines.append(f"Statement: {coverage.get('statement')}")
    if coverage.get("directory_link_url"):
        lines.append(f"Directory link: {coverage.get('directory_link_url')}")
    lines.append("")

    lines.extend(["AGCO REGISTRATION RECORDS", ""])
    if not index.get("agco_registrations"):
        lines.append("none published/supplied")
    for record in index.get("agco_registrations") or []:
        lines.append(
            f"{record.get('registration_id', '')} | "
            f"{record.get('company_name', '')} | "
            f"number={record.get('registration_number') or '?'} | "
            f"status={record.get('registration_status') or '?'} | "
            f"type={record.get('registration_type') or '?'} | "
            f"matched_operators={','.join(record.get('matched_directory_operator_ids') or []) or 'none'}"
        )
    lines.append("")

    lines.extend(["DOMAINS (DIRECTORY SITES)", ""])
    if not index.get("domains"):
        lines.append("none")
    for domain in index.get("domains") or []:
        lines.append(
            f"{domain.get('domain', '')} | sites={domain.get('site_count', 0)} | "
            f"operators={domain.get('operator_count', 0)} | "
            f"multi_operator={str(bool(domain.get('is_multi_operator'))).lower()} | "
            f"offerings={','.join(domain.get('offerings') or [])}"
        )
    lines.append("")

    lines.extend(["DISAGREEMENTS (REVIEW REQUIRED)", ""])
    if not index.get("disagreements"):
        lines.append("none")
    for item in index.get("disagreements") or []:
        lines.append(
            f"{item.get('scope', '')}:{item.get('type', '')} | "
            f"{item.get('company_name', '')} | holder={item.get('holder_id') or 'none'} | "
            f"field={item.get('field') or ''}"
        )
        if item.get("values"):
            lines.append(
                "  Values: " + json.dumps(item["values"], ensure_ascii=False, sort_keys=True)
            )
        if item.get("details"):
            lines.append(
                "  Details: " + json.dumps(item["details"], ensure_ascii=False, sort_keys=True)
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
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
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


def _fetch_page_with_retries(
    url: str,
    *,
    timeout: int,
    max_retries: int = 5,
    retry_backoff: float = 2.0,
    label: str = "",
) -> Tuple[str, Dict[str, str], int, bytes]:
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
            print(f"ontario {label}: rate limited, retrying in {delay:.1f}s", file=sys.stderr)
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
        text = payload.decode("utf-8", errors="replace")
        lowered = text.casefold()
        if any(marker in lowered for marker in _CF_MARKERS):
            raise SourceUnavailable(f"challenge_detected:{label}")
        content_type = headers.get("content-type", "").casefold()
        if content_type and "html" not in content_type:
            raise SourceUnavailable(f"unexpected_content_type:{label}")
        return text, headers, status, payload
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_ontario_payload(
    *,
    source_url: str = ONTARIO_OPERATORS_URL,
    agco_url: str = AGCO_OPERATORS_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch the iGaming Ontario directory and AGCO operator page."""
    retrieved_at = _iso(_now_utc())
    requests_meta: List[Dict[str, Any]] = []
    pages: Dict[str, Dict[str, Any]] = {}
    for kind, url, label in (
        ("igaming_ontario_directory", source_url, "page:igaming_ontario_directory"),
        ("agco_operator_register_page", agco_url, "page:agco_operator_register_page"),
    ):
        if pages and request_delay > 0:
            time.sleep(request_delay)
        text, headers, status, raw_bytes = _fetch_page_with_retries(
            url,
            timeout=timeout,
            max_retries=max_retries,
            label=label,
        )
        sha = _sha256_bytes(raw_bytes)
        pages[kind] = {
            "url": url,
            "html": text,
            "sha256": sha,
            "byte_length": len(raw_bytes),
            "content_type": headers.get("content-type"),
            "etag": headers.get("etag"),
            "last_modified": headers.get("last-modified"),
            "http_status": status,
        }
        requests_meta.append({
            "kind": kind,
            "url": url,
            "status": "ok",
            "http_status": status,
            "sha256": sha,
            "byte_length": len(raw_bytes),
        })
    return {
        "source_url": source_url,
        "agco_url": agco_url,
        "retrieved_at": retrieved_at,
        "pages": pages,
        "requests": requests_meta,
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(text, encoding="utf-8")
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
    pages_dir.mkdir(parents=True, exist_ok=True)
    pages_meta: Dict[str, Any] = {}
    raw_pages = raw_payload.get("pages") if isinstance(raw_payload, dict) else {}
    raw_pages = raw_pages if isinstance(raw_pages, dict) else {}
    for kind in PAGE_KINDS:
        entry = raw_pages.get(kind)
        if not isinstance(entry, dict):
            continue
        html_text = _decode_html(entry.get("html"))
        (pages_dir / f"{kind}.html").write_text(html_text, encoding="utf-8")
        meta = {key: value for key, value in entry.items() if key != "html"}
        meta["file"] = f"pages/{kind}.html"
        pages_meta[kind] = meta
    _atomic_write_json(raw_dir / "pages.json", pages_meta)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )
    _atomic_write_json(
        raw_dir / "agco_registrations.json",
        raw_payload.get("agco_registrations")
        if isinstance(raw_payload, dict)
        else [],
    )


def refresh_ontario_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = ONTARIO_OPERATORS_URL,
    agco_url: str = AGCO_OPERATORS_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a full Ontario directory snapshot."""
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
            raw_payload = fetch_ontario_payload(
                source_url=source_url,
                agco_url=agco_url,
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
        source = parse_ontario_source_payload(raw_payload, now=retrieved_dt)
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

    content_hash, component_hashes = compute_ontario_content_hash(source)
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
        index = build_ontario_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        index["agco_source_url"] = agco_url
        validation_warnings = validate_ontario_register(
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
    changes = compute_ontario_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/ontario_register.json"
    txt_rel = f"{snapshot_ref}/ontario_register.txt"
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
            agco_url,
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
        "agco_source_url": agco_url,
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
        "agco_coverage": index.get("agco_coverage") or {},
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
        _atomic_write_json(staging_dir / "ontario_register.json", index)
        _atomic_write_text(
            staging_dir / "ontario_register.txt",
            render_ontario_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "ontario_register.json")
        if (
            not staged_index
            or len(staged_index.get("operators") or [])
            != len(index.get("operators") or [])
            or len(staged_index.get("sites") or [])
            != len(index.get("sites") or [])
            or len(staged_index.get("disagreements") or [])
            != len(index.get("disagreements") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "ontario_register.txt").read_text(encoding="utf-8")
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
            "Scrape the iGaming Ontario Operators directory and AGCO operator "
            "page, preserving directory presence separately from AGCO "
            "registration details."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/ontario)",
    )
    parser.add_argument("--source-url", default=ONTARIO_OPERATORS_URL)
    parser.add_argument("--agco-url", default=AGCO_OPERATORS_URL)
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
        help="Store downloaded HTML pages inside the snapshot",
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
        summary = refresh_ontario_register(
            output_root=Path(args.output_root),
            source_url=args.source_url,
            agco_url=args.agco_url,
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
