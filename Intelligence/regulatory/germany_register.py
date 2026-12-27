"""GGL Germany (DE) official whitelist register flow.

Follows ``igaming-licence-sources.md`` for the Germany direction:

* Read the official Gemeinsame Glücksspielbehörde der Länder (GGL) whitelist
  page. The server-rendered page contains all whitelisted Veranstalter and
  Vermittler with one or more licence sections per operator.
* Collect only the online licence types named in the source direction:
  ``Sportwetten`` (sports betting), ``Virtuelle Automatenspiele`` (virtual
  slots), ``Online-Poker`` (online poker) and ``Pferdewetten im Internet``
  (internet horse betting).
* Explicitly exclude state-issued online casino approvals
  (``Online-Casinospiele``), land-based casino entries, commercial gambling
  brokerage and all lottery categories. Excluded sections are never merged into
  the operator/licence index; their counts and types are retained in the scope
  filter summary.
* Preserve every included licence section with its published fields, address,
  sales channel, distribution area, authority, website URLs (raw URL,
  host/subdomain, www-stripped domain, path, query) and per-website permit dates
  (first permit and subsequent permit dates, including comma-separated date
  lists). Missing/invalid websites or dates are warned about and sent to review
  rather than guessed.
* Stage and validate every run before publishing; keep run ID, original URL,
  UTC retrieval time, content hashes, parser version and snapshot reference in
  a manifest. Repeated identical canonical reads update observation time
  without creating duplicate snapshots, and failures leave the previous
  published snapshot intact.

Outputs under ``data/regulatory/germany/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/germany_register.json``
    Full operator/licence/website/domain index and scope summary.
``snapshots/<snapshot_id>/germany_register.txt``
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
from urllib.parse import urljoin, urlsplit

INDEX_SCHEMA = "germany_register/1"
MANIFEST_SCHEMA = "germany_refresh_manifest/1"
PARSER_VERSION = "germany_register_parser/1"
SOURCE_ID = "germany_ggl"
SOURCE_CODE = "DE"
SOURCE_NAME = "Gemeinsame Glücksspielbehörde der Länder (GGL)"
JURISDICTION = "Germany"

GERMANY_WHITELIST_URL = (
    "https://www.gluecksspiel-behoerde.de/de/fuer-spielende/"
    "uebersicht-erlaubter-anbieter-whitelist"
)
GERMANY_SOURCE_URL = GERMANY_WHITELIST_URL
REGISTER_PAGE_URL = GERMANY_WHITELIST_URL

INCLUDED_LICENCE_TYPES: Dict[str, Dict[str, str]] = {
    "Sportwetten": {
        "key": "sports_betting",
        "english": "Sports betting",
    },
    "Virtuelle Automatenspiele": {
        "key": "virtual_slots",
        "english": "Virtual slots",
    },
    "Online-Poker": {
        "key": "online_poker",
        "english": "Online poker",
    },
    "Pferdewetten im Internet": {
        "key": "internet_horse_betting",
        "english": "Internet horse betting",
    },
}
INCLUDED_LICENCE_TYPE_ORDER = (
    "Sportwetten",
    "Virtuelle Automatenspiele",
    "Online-Poker",
    "Pferdewetten im Internet",
)
INCLUDED_LICENCE_TYPE_KEYS = (
    "sports_betting",
    "virtual_slots",
    "online_poker",
    "internet_horse_betting",
)
KEY_TO_LICENCE_TYPE = {
    metadata["key"]: raw
    for raw, metadata in INCLUDED_LICENCE_TYPES.items()
}
KEY_TO_ENGLISH = {
    metadata["key"]: metadata["english"]
    for metadata in INCLUDED_LICENCE_TYPES.values()
}
EXPLICITLY_EXCLUDED_LICENCE_TYPES = (
    "Online-Casinospiele",
    "Casinospiele in Spielbanken",
    "Gewerbliche Spielvermittlung",
    "Soziallotterien",
    "Staatliche Klassenlotterien (GKL)",
    "Lotterieeinnehmer der GKL",
    "Staatliche Lotterien des DLTB",
    "Sparlotterien",
)
PAGE_KINDS = ("whitelist_page",)
REQUIRED_PAGE_KINDS = PAGE_KINDS
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/germany")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
_DROP_CHECK_KEYS = (
    "operators",
    "licences",
    "sports_betting_licences",
    "virtual_slots_licences",
    "online_poker_licences",
    "internet_horse_betting_licences",
    "licence_domains",
    "unique_domains",
)
_CHALLENGE_MARKERS = (
    "just a moment...",
    "enable javascript and cookies",
    "_cf_chl_opt",
    "attention required! | cloudflare",
    "checking your browser",
)
_OFFICIAL_HOSTS = {
    "gluecksspiel-behoerde.de",
    "www.gluecksspiel-behoerde.de",
}


class SourceUnavailable(RuntimeError):
    """Raised when Germany source pages cannot be fetched."""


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
    text = str(value or "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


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


def _is_iso_date(value: Any) -> bool:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _parse_dot_date(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    if _is_iso_date(text):
        return text
    match = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
    if not match:
        return None
    day, month, year = map(int, match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _normalize_website_url(raw_value: Any) -> Optional[Dict[str, Any]]:
    raw_text = _clean_text(raw_value)
    if not raw_text:
        return None
    candidate = raw_text
    if not candidate.startswith(("http://", "https://")):
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname or ""
        path = parsed.path or ""
        query = parsed.query or ""
        scheme = parsed.scheme or ""
    except ValueError:
        return None
    if scheme.casefold() not in {"http", "https"}:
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
        "website_raw": raw_text,
        "url": candidate,
        "scheme": scheme.casefold(),
        "host": host,
        "domain": match_domain,
        "path": path.rstrip("/") or "",
        "query": query,
    }


def _classify_sales_channel(raw_value: Any) -> Optional[str]:
    raw = _clean_text(raw_value)
    if not raw:
        return None
    lowered = raw.casefold()
    has_online = "online" in lowered
    has_stationary = "station" in lowered
    if has_online and has_stationary:
        return "online_and_stationary"
    if has_online:
        return "online"
    if has_stationary:
        return "stationary"
    return "other"


def _classify_authority(raw_value: Any) -> Optional[str]:
    raw = _clean_text(raw_value)
    if not raw:
        return None
    lowered = raw.casefold()
    if "gemeinsame glücksspielbehörde der länder" in lowered or "(ggl)" in lowered:
        return "ggl"
    if "glücksspielaufsichtsbehörde des landes" in lowered:
        return "state"
    return "other"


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


def _element_children(node: _HtmlNode) -> List[_HtmlNode]:
    return [child for child in node.children if isinstance(child, _HtmlNode)]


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


def _extract_page_meta(root: _HtmlNode) -> Dict[str, Any]:
    title_node = _find_first(root, "title")
    title = _node_text(title_node) or None
    canonical = None
    description = None
    for link in _find_all(root, "link"):
        rel = link.get("rel").casefold().split()
        if "canonical" in rel and link.get("href"):
            canonical = link.get("href").strip()
    for meta_node in _find_all(root, "meta"):
        key = (meta_node.get("property") or meta_node.get("name") or "").casefold()
        if key == "description" and meta_node.get("content"):
            description = _clean_text(meta_node.get("content")) or None
    return {
        "title": title,
        "canonical_url": canonical,
        "description": description,
    }


# ---------------------------------------------------------------------------
# Whitelist page parsing
# ---------------------------------------------------------------------------

def _parse_permit_meta(
    meta_node: Optional[_HtmlNode],
    *,
    context: str,
    warnings: List[str],
    review_reasons: List[str],
) -> Tuple[List[Dict[str, Any]], List[str], List[str], List[str], List[str]]:
    permit_meta: List[Dict[str, Any]] = []
    first_raw: List[str] = []
    first_dates: List[str] = []
    subsequent_raw: List[str] = []
    subsequent_dates: List[str] = []
    if meta_node is None:
        return permit_meta, first_raw, first_dates, subsequent_raw, subsequent_dates
    meta_divs = [
        child for child in _element_children(meta_node)
        if child.tag == "div"
    ]
    if not meta_divs:
        meta_divs = _find_all(meta_node, "div")
    for meta_div in meta_divs:
        value_node = _find_first(meta_div, "span")
        value = _node_text(value_node) if value_node is not None else ""
        full_text = _node_text(meta_div)
        if not value and full_text:
            if ":" in full_text:
                label_part, value = full_text.split(":", 1)
                label = _clean_text(label_part)
                value = _clean_text(value)
            else:
                label = _clean_text(full_text)
                value = ""
        elif value and full_text.endswith(value):
            label = _clean_text(full_text[: -len(value)].rstrip(": "))
        elif ":" in full_text:
            label = _clean_text(full_text.split(":", 1)[0])
        else:
            label = _clean_text(full_text)
        if not label and not value:
            continue
        lowered = label.casefold()
        if "erstmaliges erlaubnisdatum" in lowered:
            key = "first_permit_date"
        elif "folgeerlaubnisdatum" in lowered:
            key = "subsequent_permit_date"
        else:
            key = re.sub(r"[^0-9a-z]+", "_", lowered).strip("_") or "permit_date"
            warnings.append(f"unknown_permit_date_label:{context}:{label}")
        parsed_dates: List[str] = []
        raw_parts = [
            part.strip() for part in re.split(r"\s*,\s*", value) if part.strip()
        ]
        for part in raw_parts:
            iso_date = _parse_dot_date(part)
            if iso_date is None:
                warnings.append(
                    f"invalid_permit_date:{context}:{label}:{part}"
                )
                review_reasons.append("invalid_permit_date")
            else:
                parsed_dates.append(iso_date)
        permit_meta.append({
            "label": label,
            "key": key,
            "value_raw": value or None,
            "dates": parsed_dates,
        })
        if key == "first_permit_date":
            if value:
                first_raw.append(value)
            first_dates.extend(parsed_dates)
        elif key == "subsequent_permit_date":
            if value:
                subsequent_raw.append(value)
            subsequent_dates.extend(parsed_dates)
    return permit_meta, first_raw, first_dates, subsequent_raw, subsequent_dates


def _parse_section(
    section_node: _HtmlNode,
    *,
    entry_index: int,
    section_index: int,
    operator_name: str,
) -> Dict[str, Any]:
    warnings: List[str] = []
    review_reasons: List[str] = []
    left = _find_first(section_node, "div", class_name="left")
    if left is None:
        left = section_node
    heading = _find_first(left, "h3")
    licence_type_raw = _node_text(heading)
    if not licence_type_raw:
        raise ValidationError(
            f"empty_identifier:whitelist:licence_type:{entry_index}:{section_index}"
        )
    metadata = INCLUDED_LICENCE_TYPES.get(licence_type_raw)
    included = metadata is not None
    if metadata is not None:
        licence_type_key = metadata["key"]
        licence_type_english = metadata["english"]
        excluded_reason = None
    else:
        licence_type_key = None
        licence_type_english = None
        if licence_type_raw in EXPLICITLY_EXCLUDED_LICENCE_TYPES:
            excluded_reason = "explicitly_excluded_licence_type"
        else:
            excluded_reason = "unknown_licence_type"
            warnings.append(f"unknown_licence_type:{operator_name}:{licence_type_raw}")
    fields: Dict[str, str] = {}
    table = _find_first(left, "table")
    if table is not None:
        for row in _find_all(table, "tr"):
            th = _find_first(row, "th")
            td = _find_first(row, "td")
            if th is None or td is None:
                continue
            label = _clean_text(_node_text(th)).rstrip(":").strip()
            value = _clean_text(_node_text(td))
            if label:
                fields[label] = value
    context = f"{operator_name}:{licence_type_raw}"
    right = _find_first(section_node, "div", class_name="right")
    valid_websites: List[Dict[str, Any]] = []
    invalid_websites: List[str] = []
    seen_website_keys: set = set()
    if right is not None:
        website_blocks = _find_all(right, "div", class_name="uk-margin")
        for block in website_blocks:
            title_node = _find_first(block, "div", class_name="el-title")
            if title_node is None:
                continue
            title_span = _find_first(title_node, "span")
            website_raw = _node_text(title_span or title_node)
            if not website_raw:
                warnings.append(f"empty_website_value:{context}")
                review_reasons.append("empty_website_value")
                continue
            normalized = _normalize_website_url(website_raw)
            if normalized is None:
                invalid_websites.append(website_raw)
                warnings.append(f"invalid_website_value:{context}:{website_raw}")
                review_reasons.append("invalid_website_value")
                continue
            signature_key = (
                normalized["host"], normalized["path"], normalized["query"],
            )
            if signature_key in seen_website_keys:
                warnings.append(
                    f"duplicate_website_value:{context}:{website_raw}"
                )
                continue
            seen_website_keys.add(signature_key)
            meta_node = _find_first(block, "div", class_name="el-meta")
            (
                permit_meta, first_raw, first_dates,
                subsequent_raw, subsequent_dates,
            ) = _parse_permit_meta(
                meta_node,
                context=f"{context}:{website_raw}",
                warnings=warnings,
                review_reasons=review_reasons,
            )
            if not permit_meta:
                warnings.append(f"missing_permit_dates:{context}:{website_raw}")
                review_reasons.append("missing_permit_dates")
            website = dict(normalized)
            website.update({
                "first_permit_dates_raw": first_raw,
                "first_permit_dates": first_dates,
                "subsequent_permit_dates_raw": subsequent_raw,
                "subsequent_permit_dates": subsequent_dates,
                "permit_meta": permit_meta,
            })
            valid_websites.append(website)
    if not valid_websites and not invalid_websites:
        warnings.append("missing_websites")
        review_reasons.append("missing_websites")
    field_context = " ".join(
        str(fields.get(key) or "") for key in ("Adresse", "Vertriebsweg", "Vertriebsgebiet")
    ).casefold()
    return {
        "source_type_index": section_index,
        "licence_type": licence_type_raw,
        "licence_type_key": licence_type_key,
        "licence_type_english": licence_type_english,
        "included": included,
        "excluded_reason": excluded_reason,
        "fields": fields,
        "address": fields.get("Adresse") or fields.get("1. Adresse"),
        "sales_channel_raw": fields.get("Vertriebsweg"),
        "sales_channel": _classify_sales_channel(fields.get("Vertriebsweg")),
        "distribution_area": fields.get("Vertriebsgebiet"),
        "locations": fields.get("Standorte"),
        "authority_raw": fields.get("Zuständigkeit"),
        "authority": _classify_authority(fields.get("Zuständigkeit")),
        "websites": valid_websites,
        "invalid_websites": invalid_websites,
        "warnings": sorted(set(warnings)),
        "review_reasons": sorted(set(review_reasons)),
        "field_context_present": bool(field_context.strip()),
    }


def parse_germany_whitelist_html(
    html: Any,
    *,
    source_url: str = GERMANY_WHITELIST_URL,
) -> Dict[str, Any]:
    html_text = _decode_html(html)
    if not html_text.strip():
        raise ValidationError("empty_page:whitelist_page")
    lowered = html_text.casefold()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        raise ValidationError("challenge_detected:whitelist_page")
    if "gglwhitelist-g-ids" not in html_text:
        raise ValidationError("unexpected_page:whitelist_page")
    root = _parse_html(html_text)
    meta = _extract_page_meta(root)
    body_text = _node_text(root)
    last_updated_text = None
    last_updated_match = re.search(
        r"Zuletzt aktualisiert am:\s*(\d{1,2}\.\d{1,2}\.\d{4})",
        body_text,
        re.I,
    )
    if last_updated_match:
        last_updated_text = last_updated_match.group(1)
    last_updated_date = _parse_dot_date(last_updated_text) if last_updated_text else None
    stand_text = None
    stand_match = re.search(
        r"Stand:\s*(\d{1,2}\.\s*[A-Za-zÄÖÜäöüß]+\s+\d{4})",
        body_text,
    )
    if stand_match:
        stand_text = _clean_text(stand_match.group(1))
    page_warnings: List[str] = []
    entries: List[Dict[str, Any]] = []
    for li in _find_all(root, "li"):
        group_ids_raw = li.get("gglwhitelist-g-ids")
        if not group_ids_raw:
            continue
        entry_index = len(entries) + 1
        title_link = _find_first(li, "a", class_name="uk-accordion-title")
        operator_name = ""
        if title_link is not None:
            name_span = _find_first(title_link, "span", class_name="ggl-wl-check-to-highlight")
            operator_name = _node_text(name_span or title_link)
        if not operator_name:
            raise ValidationError(
                f"empty_identifier:whitelist:operator_name:{entry_index}"
            )
        content = _find_first(li, "div", class_name="uk-accordion-content")
        if content is None:
            raise ValidationError(
                f"missing_accordion_content:{entry_index}:{operator_name}"
            )
        section_nodes = [
            child for child in _element_children(content)
            if child.tag == "div" and "uk-grid" in child.classes()
        ]
        if not section_nodes:
            section_nodes = _find_all(content, "div", class_name="left")
        if not section_nodes:
            raise ValidationError(
                f"missing_licence_sections:{entry_index}:{operator_name}"
            )
        sections: List[Dict[str, Any]] = []
        for section_index, section_node in enumerate(section_nodes, 1):
            section = _parse_section(
                section_node,
                entry_index=entry_index,
                section_index=section_index,
                operator_name=operator_name,
            )
            sections.append(section)
            for warning in section.get("warnings") or []:
                if warning.startswith("unknown_licence_type:"):
                    page_warnings.append(warning)
        group_ids = [
            part.strip() for part in re.split(r"\s*,\s*", group_ids_raw) if part.strip()
        ]
        region_ids_raw = li.get("gglwhitelist-r-ids")
        region_ids = [
            part.strip()
            for part in re.split(r"\s*,\s*", region_ids_raw or "")
            if part.strip()
        ]
        search_words = _clean_text(li.get("gglwhitelist-search-words")) or None
        entries.append({
            "entry_index": entry_index,
            "operator_name": operator_name,
            "operator_name_normalized": _normalize_party_name(operator_name),
            "whitelist_group_ids": group_ids,
            "whitelist_region_ids": region_ids,
            "whitelist_search_words": search_words,
            "sections": sections,
            "included_section_count": sum(
                1 for section in sections if section["included"]
            ),
            "excluded_section_count": sum(
                1 for section in sections if not section["included"]
            ),
        })
    if not entries:
        raise ValidationError("empty_table:whitelist_page")
    included_entries = [
        entry for entry in entries if entry["included_section_count"] > 0
    ]
    excluded_entries = [
        entry for entry in entries if entry["included_section_count"] == 0
    ]
    included_sections = [
        section for entry in entries for section in entry["sections"]
        if section["included"]
    ]
    excluded_sections = [
        section for entry in entries for section in entry["sections"]
        if not section["included"]
    ]
    included_type_counts = Counter(
        section["licence_type"] for section in included_sections
    )
    excluded_type_counts = Counter(
        section["licence_type"] for section in excluded_sections
    )
    unique_names = {entry["operator_name"] for entry in entries}
    if last_updated_date is None:
        page_warnings.append("missing_last_updated_date")
    return {
        "kind": "whitelist_page",
        "url": source_url,
        "title": meta.get("title"),
        "canonical_url": meta.get("canonical_url"),
        "description": meta.get("description"),
        "last_updated_text": last_updated_text,
        "last_updated_date": last_updated_date,
        "stand_text": stand_text,
        "entries": entries,
        "entry_count": len(entries),
        "unique_operator_name_count": len(unique_names),
        "included_entry_count": len(included_entries),
        "excluded_entry_count": len(excluded_entries),
        "included_section_count": len(included_sections),
        "excluded_section_count": len(excluded_sections),
        "included_type_counts": dict(sorted(included_type_counts.items())),
        "excluded_type_counts": dict(sorted(excluded_type_counts.items())),
        "warnings": sorted(set(page_warnings)),
        "data_sha256": _sha256_json({
            "entries": [
                {
                    "operator_name": entry["operator_name"],
                    "whitelist_group_ids": entry["whitelist_group_ids"],
                    "whitelist_region_ids": entry["whitelist_region_ids"],
                    "sections": [
                        {
                            "licence_type": section["licence_type"],
                            "fields": section["fields"],
                            "websites": [
                                {
                                    "website_raw": website["website_raw"],
                                    "first_permit_dates": website["first_permit_dates"],
                                    "subsequent_permit_dates": website["subsequent_permit_dates"],
                                }
                                for website in section["websites"]
                            ],
                        }
                        for section in entry["sections"]
                    ],
                }
                for entry in entries
            ],
        }),
    }


# ---------------------------------------------------------------------------
# Source payload parsing
# ---------------------------------------------------------------------------

def _entry_html(entry: Any) -> Tuple[str, Dict[str, Any]]:
    if isinstance(entry, (str, bytes, bytearray)):
        return _decode_html(entry), {}
    if not isinstance(entry, dict):
        raise ValidationError("invalid_entry:whitelist_page")
    raw_html = None
    for field in ("html", "content", "body"):
        if entry.get(field) is not None:
            raw_html = entry.get(field)
            break
    if raw_html is None:
        raise ValidationError("missing_html:whitelist_page")
    return _decode_html(raw_html), entry


def _normalize_page_entry(
    payload: Dict[str, Any],
    *,
    source_url: str,
) -> Dict[str, Any]:
    raw_entry: Any = None
    if isinstance(payload.get("page"), (dict, str, bytes, bytearray)):
        raw_entry = payload.get("page")
    elif isinstance(payload.get("pages"), dict):
        pages = payload.get("pages")
        for key in ("whitelist_page", "whitelist", "page"):
            if key in pages:
                raw_entry = pages.get(key)
                break
        if raw_entry is None and len(pages) == 1:
            raw_entry = next(iter(pages.values()))
    elif isinstance(payload.get("pages"), (str, bytes, bytearray)):
        raw_entry = payload.get("pages")
    elif isinstance(payload.get("html"), (str, bytes, bytearray)):
        raw_entry = {"html": payload.get("html")}
        if payload.get("url"):
            raw_entry["url"] = payload.get("url")
    elif isinstance(payload.get("whitelist_page_html"), (str, bytes, bytearray)):
        raw_entry = {"html": payload.get("whitelist_page_html")}
    if raw_entry is None:
        raise ValidationError("missing_page:whitelist_page")
    html_text, meta = _entry_html(raw_entry)
    if not html_text.strip():
        raise ValidationError("empty_page:whitelist_page")
    raw_url = _clean_text(meta.get("url")) or source_url
    entry_url = urljoin(source_url, raw_url)
    host = (urlsplit(entry_url).hostname or "").lower().rstrip(".")
    if host not in _OFFICIAL_HOSTS:
        raise ValidationError(f"unexpected_page_host:whitelist_page:{host}")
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
        "url": entry_url,
        "html": html_text,
        "sha256": _clean_text(meta.get("sha256")) or _sha256_bytes(html_bytes),
        "byte_length": byte_length,
        "content_type": _clean_text(meta.get("content_type")) or None,
        "http_status": http_status,
    }


def parse_germany_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url = _clean_text(payload.get("source_url")) or GERMANY_WHITELIST_URL
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    page_entry = _normalize_page_entry(payload, source_url=source_url)
    page = parse_germany_whitelist_html(
        page_entry["html"], source_url=page_entry["url"]
    )
    document = {
        "kind": "whitelist_page",
        "present": True,
        "url": page_entry["url"],
        "title": page.get("title"),
        "canonical_url": page.get("canonical_url"),
        "description": page.get("description"),
        "last_updated_text": page.get("last_updated_text"),
        "last_updated_date": page.get("last_updated_date"),
        "stand_text": page.get("stand_text"),
        "entry_count": page.get("entry_count"),
        "unique_operator_name_count": page.get("unique_operator_name_count"),
        "included_entry_count": page.get("included_entry_count"),
        "excluded_entry_count": page.get("excluded_entry_count"),
        "included_section_count": page.get("included_section_count"),
        "excluded_section_count": page.get("excluded_section_count"),
        "included_type_counts": page.get("included_type_counts") or {},
        "excluded_type_counts": page.get("excluded_type_counts") or {},
        "sha256": page_entry["sha256"],
        "data_sha256": page.get("data_sha256"),
        "byte_length": page_entry["byte_length"],
        "content_type": page_entry["content_type"],
        "http_status": page_entry["http_status"],
        "fields": [
            "operator_name", "licence_type", "fields", "websites",
            "permit_dates",
        ],
        "warnings": page.get("warnings") or [],
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "page": {
            key: value for key, value in page_entry.items() if key != "html"
        },
        "entries": page["entries"],
        "entry_count": page["entry_count"],
        "unique_operator_name_count": page["unique_operator_name_count"],
        "included_entry_count": page["included_entry_count"],
        "excluded_entry_count": page["excluded_entry_count"],
        "documents": {"whitelist_page": document},
        "warnings": page.get("warnings") or [],
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_website(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "website_raw": item.get("website_raw"),
        "url": item.get("url"),
        "scheme": item.get("scheme"),
        "host": item.get("host"),
        "domain": item.get("domain"),
        "path": item.get("path"),
        "query": item.get("query"),
        "first_permit_dates": sorted(set(item.get("first_permit_dates") or [])),
        "subsequent_permit_dates": sorted(
            set(item.get("subsequent_permit_dates") or [])
        ),
    }


def _canonical_section(section: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "licence_type": section.get("licence_type"),
        "licence_type_key": section.get("licence_type_key"),
        "licence_type_english": section.get("licence_type_english"),
        "fields": dict(section.get("fields") or {}),
        "websites": sorted(
            (_canonical_website(item) for item in section.get("websites") or []),
            key=lambda item: (
                str(item.get("domain") or ""),
                str(item.get("host") or ""),
                str(item.get("path") or ""),
                str(item.get("query") or ""),
                str(item.get("website_raw") or ""),
            ),
        ),
        "invalid_websites": sorted(section.get("invalid_websites") or []),
        "review_reasons": sorted(section.get("review_reasons") or []),
    }


def _canonical_operator_entries(source: Dict[str, Any]) -> List[Dict[str, Any]]:
    by_operator: Dict[str, Dict[str, Any]] = {}
    for entry in source.get("entries") or []:
        included_sections = [
            section for section in entry.get("sections") or []
            if section.get("included")
        ]
        if not included_sections:
            continue
        normalized = entry.get("operator_name_normalized") or _normalize_party_name(
            entry.get("operator_name")
        )
        operator = by_operator.get(normalized)
        if operator is None:
            operator = {
                "operator_name_normalized": normalized,
                "operator_name_variants": set(),
                "sections": [],
            }
            by_operator[normalized] = operator
        operator["operator_name_variants"].add(entry.get("operator_name"))
        operator["sections"].extend(included_sections)
    result = []
    for normalized, operator in by_operator.items():
        result.append({
            "operator_name_normalized": normalized,
            "operator_name_variants": sorted(
                name for name in operator["operator_name_variants"] if name
            ),
            "sections": sorted(
                (_canonical_section(section) for section in operator["sections"]),
                key=lambda item: (
                    str(item.get("licence_type_key") or ""),
                    str(item.get("licence_type") or ""),
                ),
            ),
        })
    result.sort(key=lambda item: item["operator_name_normalized"])
    return result


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    page_doc = documents.get("whitelist_page") or {}
    return {
        "documents": {
            "whitelist_page": {
                "present": bool(page_doc.get("present")),
                "entry_count": page_doc.get("entry_count"),
                "unique_operator_name_count": page_doc.get("unique_operator_name_count"),
                "included_entry_count": page_doc.get("included_entry_count"),
                "excluded_entry_count": page_doc.get("excluded_entry_count"),
                "included_section_count": page_doc.get("included_section_count"),
                "excluded_section_count": page_doc.get("excluded_section_count"),
                "included_type_counts": page_doc.get("included_type_counts") or {},
                "excluded_type_counts": page_doc.get("excluded_type_counts") or {},
            },
        },
        "scope": {
            "included_licence_type_keys": list(INCLUDED_LICENCE_TYPE_KEYS),
            "included_licence_types": list(INCLUDED_LICENCE_TYPE_ORDER),
            "explicitly_excluded_licence_types": list(
                EXPLICITLY_EXCLUDED_LICENCE_TYPES
            ),
        },
        "operators": _canonical_operator_entries(source),
    }


def compute_germany_content_hash(source: Dict[str, Any]) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        key: _sha256_json(value) for key, value in bundle.items()
    }
    return _sha256_json(bundle), component_hashes


# ---------------------------------------------------------------------------
# Index construction
# ---------------------------------------------------------------------------

def build_germany_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    entries = [copy.deepcopy(entry) for entry in source.get("entries") or []]
    if not entries:
        raise ValidationError("empty_table:whitelist_page")
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])
    source_url = (
        (documents.get("whitelist_page") or {}).get("url")
        or source.get("source_url")
        or GERMANY_WHITELIST_URL
    )
    operators_by_id: Dict[str, Dict[str, Any]] = {}
    licences: List[Dict[str, Any]] = []
    licence_domains: List[Dict[str, Any]] = []
    seen_licence_ids: set = set()
    seen_link_ids: set = set()
    included_entry_count = 0
    excluded_entry_count = 0
    included_sections = 0
    excluded_sections = 0
    included_type_counts: Counter = Counter()
    excluded_type_counts: Counter = Counter()
    unknown_licence_types: set = set()
    for entry in entries:
        entry_sections = [
            section for section in entry.get("sections") or []
            if isinstance(section, dict)
        ]
        entry_included = [
            section for section in entry_sections
            if section.get("licence_type") in INCLUDED_LICENCE_TYPES
        ]
        if entry_included:
            included_entry_count += 1
        else:
            excluded_entry_count += 1
        for section in entry_sections:
            if section.get("licence_type") in INCLUDED_LICENCE_TYPES:
                included_sections += 1
                included_type_counts[section["licence_type"]] += 1
            else:
                excluded_sections += 1
                excluded_type_counts[section.get("licence_type") or "(blank)"] += 1
                if section.get("licence_type") not in EXPLICITLY_EXCLUDED_LICENCE_TYPES:
                    unknown_licence_types.add(str(section.get("licence_type") or ""))
        if not entry_included:
            continue
        operator_name = _clean_text(entry.get("operator_name"))
        normalized_name = (
            _clean_text(entry.get("operator_name_normalized"))
            or _normalize_party_name(operator_name)
        )
        if not operator_name or not normalized_name:
            raise ValidationError(
                f"empty_identifier:whitelist:operator_name:{entry.get('entry_index')}"
            )
        operator_id = _stable_id("de-operator", normalized_name)
        operator = operators_by_id.get(operator_id)
        if operator is None:
            operator = {
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": normalized_name,
                "operator_name_variants": {operator_name},
                "whitelist_group_ids": set(),
                "whitelist_region_ids": set(),
                "whitelist_search_words": set(),
                "licence_ids": set(),
                "licence_types": set(),
                "licence_type_keys": set(),
                "domain_names": set(),
                "website_urls": set(),
                "review_required": False,
                "review_reasons": set(),
            }
            operators_by_id[operator_id] = operator
        else:
            operator["operator_name_variants"].add(operator_name)
        operator["whitelist_group_ids"].update(entry.get("whitelist_group_ids") or [])
        operator["whitelist_region_ids"].update(entry.get("whitelist_region_ids") or [])
        if entry.get("whitelist_search_words"):
            operator["whitelist_search_words"].add(entry["whitelist_search_words"])
        for section in entry_included:
            licence_type = section["licence_type"]
            metadata = INCLUDED_LICENCE_TYPES[licence_type]
            licence_type_key = metadata["key"]
            licence_id = _stable_id(
                "de-licence", f"{normalized_name}|{licence_type_key}"
            )
            if licence_id in seen_licence_ids:
                raise ValidationError(
                    f"duplicate_identifier:licences:{operator_name}:{licence_type_key}"
                )
            seen_licence_ids.add(licence_id)
            licence_warnings = [
                f"{warning}:{operator_name}:{licence_type}"
                if warning == "missing_websites"
                else f"{warning}"
                for warning in section.get("warnings") or []
            ]
            review_reasons = sorted(set(section.get("review_reasons") or []))
            if any(w.startswith("invalid_website_value:") for w in licence_warnings):
                review_reasons = sorted(set(review_reasons) | {"invalid_website_value"})
            if "missing_websites" in review_reasons:
                review_reasons = sorted(
                    set(review_reasons) | {"missing_websites"}
                )
            websites: List[Dict[str, Any]] = []
            for website_index, website in enumerate(
                section.get("websites") or [], 1
            ):
                host = _clean_text(website.get("host")).lower().rstrip(".")
                domain = _clean_text(website.get("domain")).lower().rstrip(".")
                if not host or not domain:
                    warnings.append(
                        f"invalid_domain:{operator_name}:{licence_type}"
                    )
                    continue
                expected = host[4:] if host.startswith("www.") else host
                if expected != domain:
                    raise ValidationError(
                        f"domain_mismatch:licences:{operator_id}:{host}:{domain}"
                    )
                path = _clean_text(website.get("path"))
                if path and not path.startswith("/"):
                    path = "/" + path
                query = _clean_text(website.get("query"))
                link_id = _stable_id(
                    "de-licence-website",
                    "|".join([licence_id, host, path, query]),
                )
                if link_id in seen_link_ids:
                    raise ValidationError(
                        f"duplicate_identifier:licence_domains:{operator_name}:{host}{path}"
                    )
                seen_link_ids.add(link_id)
                link = {
                    "link_id": link_id,
                    "licence_id": licence_id,
                    "licence_type": licence_type,
                    "licence_type_key": licence_type_key,
                    "licence_type_english": metadata["english"],
                    "operator_id": operator_id,
                    "operator_name": operator_name,
                    "operator_name_normalized": normalized_name,
                    "website_raw": _clean_text(website.get("website_raw")),
                    "url": _clean_text(website.get("url")),
                    "scheme": _clean_text(website.get("scheme")).lower() or "https",
                    "host": host,
                    "domain": domain,
                    "path": path,
                    "query": query,
                    "first_permit_dates_raw": list(
                        website.get("first_permit_dates_raw") or []
                    ),
                    "first_permit_dates": list(
                        website.get("first_permit_dates") or []
                    ),
                    "subsequent_permit_dates_raw": list(
                        website.get("subsequent_permit_dates_raw") or []
                    ),
                    "subsequent_permit_dates": list(
                        website.get("subsequent_permit_dates") or []
                    ),
                    "permit_meta": list(website.get("permit_meta") or []),
                    "source_url": source_url,
                    "source_entry_index": entry.get("entry_index"),
                    "source_type_index": section.get("source_type_index"),
                    "website_index": website_index,
                }
                websites.append(link)
                licence_domains.append(link)
                operator["domain_names"].add(domain)
                operator["website_urls"].add(link["url"])
            domain_names = sorted({item["domain"] for item in websites})
            first_permit_dates = sorted({
                item_date
                for item in websites
                for item_date in item.get("first_permit_dates") or []
            })
            subsequent_permit_dates = sorted({
                item_date
                for item in websites
                for item_date in item.get("subsequent_permit_dates") or []
            })
            if not websites:
                website_status = (
                    "invalid_websites"
                    if section.get("invalid_websites")
                    else "no_websites_published"
                )
            else:
                website_status = "websites_published"
            licence = {
                "licence_id": licence_id,
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": normalized_name,
                "licence_type": licence_type,
                "licence_type_key": licence_type_key,
                "licence_type_english": metadata["english"],
                "status": "whitelisted",
                "status_text": (
                    "Published on the official GGL whitelist "
                    "(Erlaubnis/Konzession nach GlüStV 2021)"
                ),
                "fields": dict(section.get("fields") or {}),
                "address": section.get("address"),
                "sales_channel_raw": section.get("sales_channel_raw"),
                "sales_channel": section.get("sales_channel"),
                "distribution_area": section.get("distribution_area"),
                "locations": section.get("locations"),
                "authority_raw": section.get("authority_raw"),
                "authority": section.get("authority"),
                "website_status": website_status,
                "websites": websites,
                "website_count": len(websites),
                "domain_names": domain_names,
                "invalid_websites": list(section.get("invalid_websites") or []),
                "first_permit_dates": first_permit_dates,
                "subsequent_permit_dates": subsequent_permit_dates,
                "review_required": bool(review_reasons),
                "review_reasons": review_reasons,
                "warnings": sorted(set(licence_warnings)),
                "source_url": source_url,
                "source_entry_index": entry.get("entry_index"),
                "source_type_index": section.get("source_type_index"),
            }
            licences.append(licence)
            operator["licence_ids"].add(licence_id)
            operator["licence_types"].add(licence_type)
            operator["licence_type_keys"].add(licence_type_key)
            if licence["review_required"]:
                operator["review_required"] = True
                operator["review_reasons"].update(review_reasons)
            for warning in licence["warnings"]:
                warnings.append(warning)
    licences_by_operator: Dict[str, List[Dict[str, Any]]] = {}
    for licence in licences:
        licences_by_operator.setdefault(licence["operator_id"], []).append(licence)
    operators: List[Dict[str, Any]] = []
    for operator in sorted(
        operators_by_id.values(),
        key=lambda item: (
            str(item.get("operator_name") or "").casefold(),
            str(item.get("operator_id") or ""),
        ),
    ):
        operator_licences = sorted(
            licences_by_operator.get(operator["operator_id"], []),
            key=lambda item: (
                INCLUDED_LICENCE_TYPE_KEYS.index(item["licence_type_key"])
                if item["licence_type_key"] in INCLUDED_LICENCE_TYPE_KEYS else 99,
                str(item.get("licence_id") or ""),
            ),
        )
        operator["operator_name_variants"] = sorted(operator["operator_name_variants"])
        operator["whitelist_group_ids"] = sorted(operator["whitelist_group_ids"])
        operator["whitelist_region_ids"] = sorted(operator["whitelist_region_ids"])
        operator["whitelist_search_words"] = sorted(operator["whitelist_search_words"])
        operator["licence_ids"] = sorted(operator["licence_ids"])
        operator["licence_types"] = sorted(operator["licence_types"])
        operator["licence_type_keys"] = sorted(operator["licence_type_keys"])
        operator["domain_names"] = sorted(operator["domain_names"])
        operator["domains"] = list(operator["domain_names"])
        operator["website_urls"] = sorted(operator["website_urls"])
        operator["website_count"] = len(operator["website_urls"])
        operator["review_reasons"] = sorted(operator["review_reasons"])
        operator["licence_count"] = len(operator_licences)
        operator["licences"] = operator_licences
        operators.append(operator)
    licences_sorted = sorted(
        licences,
        key=lambda item: (
            str(item.get("operator_name") or "").casefold(),
            str(item.get("licence_type_key") or ""),
            str(item.get("licence_id") or ""),
        ),
    )
    licence_domains_sorted = sorted(
        licence_domains,
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("operator_name") or "").casefold(),
            str(item.get("licence_type_key") or ""),
            str(item.get("host") or ""),
            str(item.get("path") or ""),
        ),
    )
    domain_aggregates: Dict[str, Dict[str, Any]] = {}
    for link in licence_domains_sorted:
        domain = link["domain"]
        aggregate = domain_aggregates.get(domain)
        if aggregate is None:
            aggregate = {
                "domain": domain,
                "hosts": set(),
                "licence_ids": set(),
                "operator_ids": set(),
                "operator_names": set(),
                "licence_types": set(),
                "licence_type_keys": set(),
                "link_ids": set(),
                "raw_urls": set(),
            }
            domain_aggregates[domain] = aggregate
        aggregate["hosts"].add(link["host"])
        aggregate["licence_ids"].add(link["licence_id"])
        aggregate["operator_ids"].add(link["operator_id"])
        aggregate["operator_names"].add(link["operator_name"])
        aggregate["licence_types"].add(link["licence_type"])
        aggregate["licence_type_keys"].add(link["licence_type_key"])
        aggregate["link_ids"].add(link["link_id"])
        aggregate["raw_urls"].add(link["website_raw"])
    domains: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        licence_ids = sorted(filter(None, aggregate["licence_ids"]))
        operator_ids = sorted(filter(None, aggregate["operator_ids"]))
        link_ids = sorted(filter(None, aggregate["link_ids"]))
        domains.append({
            "domain": domain,
            "hosts": sorted(filter(None, aggregate["hosts"])),
            "licence_ids": licence_ids,
            "operator_ids": operator_ids,
            "operator_names": sorted(filter(None, aggregate["operator_names"])),
            "licence_types": sorted(filter(None, aggregate["licence_types"])),
            "licence_type_keys": sorted(filter(None, aggregate["licence_type_keys"])),
            "link_ids": link_ids,
            "raw_urls": sorted(filter(None, aggregate["raw_urls"])),
            "licence_count": len(licence_ids),
            "operator_count": len(operator_ids),
            "link_count": len(link_ids),
            "is_multi_operator": len(operator_ids) > 1,
            "is_multi_licence": len(licence_ids) > 1,
        })
    class_counts = Counter(licence["licence_type_key"] for licence in licences)
    unique_websites = {
        (link["host"], link["path"], link["query"]) for link in licence_domains_sorted
    }
    counts = {
        "raw_operator_entries": len(entries),
        "raw_operator_unique_names": len({
            entry.get("operator_name") for entry in entries
        }),
        "included_operator_entries": included_entry_count,
        "excluded_operator_entries": excluded_entry_count,
        "included_licence_sections": included_sections,
        "excluded_licence_sections": excluded_sections,
        "operators": len(operators),
        "licences": len(licences),
        "sports_betting_licences": class_counts.get("sports_betting", 0),
        "virtual_slots_licences": class_counts.get("virtual_slots", 0),
        "online_poker_licences": class_counts.get("online_poker", 0),
        "internet_horse_betting_licences": class_counts.get(
            "internet_horse_betting", 0
        ),
        "operators_with_multiple_licence_types": sum(
            1 for item in operators if len(item.get("licence_types") or []) > 1
        ),
        "licence_domains": len(licence_domains_sorted),
        "unique_domains": len(domains),
        "unique_websites": len(unique_websites),
        "domains_with_multiple_operators": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "domains_with_multiple_licences": sum(
            1 for item in domains if item.get("is_multi_licence")
        ),
        "operators_with_multiple_websites": sum(
            1 for item in operators if int(item.get("website_count") or 0) > 1
        ),
        "licences_without_website": sum(
            1 for item in licences if not item.get("websites")
        ),
        "licences_with_multiple_websites": sum(
            1 for item in licences if len(item.get("websites") or []) > 1
        ),
        "licences_with_review_required": sum(
            1 for item in licences if item.get("review_required")
        ),
        "operators_with_review_required": sum(
            1 for item in operators if item.get("review_required")
        ),
    }
    filter_meta = {
        "applied": True,
        "scope": "ggl_whitelist_online_licence_types",
        "included_licence_type_keys": list(INCLUDED_LICENCE_TYPE_KEYS),
        "included_licence_types": list(INCLUDED_LICENCE_TYPE_ORDER),
        "included_licence_types_english": [
            INCLUDED_LICENCE_TYPES[raw]["english"]
            for raw in INCLUDED_LICENCE_TYPE_ORDER
        ],
        "explicitly_excluded_licence_types": list(
            EXPLICITLY_EXCLUDED_LICENCE_TYPES
        ),
        "excluded_reason": (
            "Exclude state-issued online casino approvals "
            "(Online-Casinospiele), land-based casinos, commercial brokerage "
            "and all lottery categories."
        ),
        "raw_operator_entries": len(entries),
        "raw_operator_unique_names": len({
            entry.get("operator_name") for entry in entries
        }),
        "included_operator_entries": included_entry_count,
        "excluded_operator_entries": excluded_entry_count,
        "included_licence_sections": included_sections,
        "excluded_licence_sections": excluded_sections,
        "included_type_counts": dict(sorted(included_type_counts.items())),
        "excluded_type_counts": dict(sorted(excluded_type_counts.items())),
        "unknown_licence_types": sorted(unknown_licence_types),
        "source_last_updated_text": (
            (documents.get("whitelist_page") or {}).get("last_updated_text")
        ),
        "source_last_updated_date": (
            (documents.get("whitelist_page") or {}).get("last_updated_date")
        ),
    }
    page_doc = documents.get("whitelist_page") or {}
    tables = {
        "whitelist_page": {
            "present": bool(page_doc.get("present", True)),
            "url": page_doc.get("url") or source_url,
            "title": page_doc.get("title"),
            "canonical_url": page_doc.get("canonical_url"),
            "last_updated_text": page_doc.get("last_updated_text"),
            "last_updated_date": page_doc.get("last_updated_date"),
            "entry_count": page_doc.get("entry_count"),
            "unique_operator_name_count": page_doc.get("unique_operator_name_count"),
            "included_entry_count": page_doc.get("included_entry_count"),
            "excluded_entry_count": page_doc.get("excluded_entry_count"),
            "included_section_count": page_doc.get("included_section_count"),
            "excluded_section_count": page_doc.get("excluded_section_count"),
            "sha256": page_doc.get("sha256"),
            "data_sha256": page_doc.get("data_sha256"),
            "byte_length": page_doc.get("byte_length"),
            "http_status": page_doc.get("http_status"),
            "fields": [
                "operator_name", "licence_type", "fields", "websites",
                "permit_dates",
            ],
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
            "licences": dict(Counter(
                str(item.get("status") or "unknown") for item in licences
            )),
            "licence_types": {
                key: class_counts.get(key, 0)
                for key in INCLUDED_LICENCE_TYPE_KEYS
            },
        },
        "notes": [
            "Only the official GGL whitelist licence types Sportwetten (sports betting), Virtuelle Automatenspiele (virtual slots), Online-Poker (online poker) and Pferdewetten im Internet (internet horse betting) are included.",
            "State-issued online casino approvals (Online-Casinospiele), land-based casinos, commercial gambling brokerage and all lottery categories are explicitly excluded; excluded section counts are retained in filter metadata.",
            "Each operator may hold multiple included licence sections; each section preserves its published address, sales channel, distribution area, authority and website permit dates.",
            "Website URLs preserve raw domain/path strings, host/subdomain, www-stripped domain, path and query. First and subsequent permit dates are parsed from dd.mm.yyyy values and comma-separated date lists while preserving raw values.",
            "Missing or invalid websites/dates are warned about and sent to review rather than guessed. The whitelist does not publish individual licence numbers; normalized records keep license_number null.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; page cosmetics and the page's last-updated display do not create duplicate snapshots.",
        ],
        "tables": tables,
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "operators": operators,
        "licences": licences_sorted,
        "licence_domains": licence_domains_sorted,
        "domains": domains,
    }


def parse_germany_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_germany_index(parse_germany_source_payload(payload, now=now))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def _derive_counts_from_index(index: Dict[str, Any]) -> Dict[str, int]:
    operators = [item for item in index.get("operators") or [] if isinstance(item, dict)]
    licences = [item for item in index.get("licences") or [] if isinstance(item, dict)]
    links = [item for item in index.get("licence_domains") or [] if isinstance(item, dict)]
    domains = [item for item in index.get("domains") or [] if isinstance(item, dict)]
    class_counts = Counter(
        str(item.get("licence_type_key") or "") for item in licences
    )
    unique_websites = {
        (
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("query") or ""),
        )
        for item in links
    }
    return {
        "operators": len(operators),
        "licences": len(licences),
        "sports_betting_licences": class_counts.get("sports_betting", 0),
        "virtual_slots_licences": class_counts.get("virtual_slots", 0),
        "online_poker_licences": class_counts.get("online_poker", 0),
        "internet_horse_betting_licences": class_counts.get(
            "internet_horse_betting", 0
        ),
        "operators_with_multiple_licence_types": sum(
            1 for item in operators if len(item.get("licence_types") or []) > 1
        ),
        "licence_domains": len(links),
        "unique_domains": len(domains),
        "unique_websites": len(unique_websites),
        "domains_with_multiple_operators": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "domains_with_multiple_licences": sum(
            1 for item in domains if item.get("is_multi_licence")
        ),
        "operators_with_multiple_websites": sum(
            1 for item in operators if int(item.get("website_count") or 0) > 1
        ),
        "licences_without_website": sum(
            1 for item in licences if not item.get("websites")
        ),
        "licences_with_multiple_websites": sum(
            1 for item in licences if len(item.get("websites") or []) > 1
        ),
        "licences_with_review_required": sum(
            1 for item in licences if item.get("review_required")
        ),
        "operators_with_review_required": sum(
            1 for item in operators if item.get("review_required")
        ),
    }


def validate_germany_register(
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
    for kind in REQUIRED_PAGE_KINDS:
        if not isinstance(tables.get(kind), dict):
            raise ValidationError(f"missing_table_summary:{kind}")
        if not tables[kind].get("present"):
            raise ValidationError(f"missing_required_page:{kind}")
    filter_meta = index.get("filter")
    if not isinstance(filter_meta, dict) or not filter_meta.get("applied"):
        raise ValidationError("missing_filter_metadata")
    if list(filter_meta.get("included_licence_type_keys") or []) != list(
        INCLUDED_LICENCE_TYPE_KEYS
    ):
        raise ValidationError("invalid_filter_included_keys")
    if list(filter_meta.get("included_licence_types") or []) != list(
        INCLUDED_LICENCE_TYPE_ORDER
    ):
        raise ValidationError("invalid_filter_included_types")
    if list(filter_meta.get("explicitly_excluded_licence_types") or []) != list(
        EXPLICITLY_EXCLUDED_LICENCE_TYPES
    ):
        raise ValidationError("invalid_filter_excluded_types")
    raw_entries = int(filter_meta.get("raw_operator_entries") or 0)
    included_entries = int(filter_meta.get("included_operator_entries") or 0)
    excluded_entries = int(filter_meta.get("excluded_operator_entries") or 0)
    if raw_entries <= 0 or included_entries <= 0:
        raise ValidationError("empty_filter_entry_counts")
    if included_entries + excluded_entries != raw_entries:
        raise ValidationError("entry_count_mismatch:filter")
    if int(filter_meta.get("included_licence_sections") or 0) != int(
        counts.get("licences") or 0
    ):
        raise ValidationError("section_count_mismatch:filter_included")
    excluded_type_counts = filter_meta.get("excluded_type_counts") or {}
    if not isinstance(excluded_type_counts, dict):
        raise ValidationError("invalid_filter_excluded_type_counts")
    if int(filter_meta.get("excluded_licence_sections") or 0) != sum(
        int(value or 0) for value in excluded_type_counts.values()
    ):
        raise ValidationError("section_count_mismatch:filter_excluded")
    for required_type in (
        "Online-Casinospiele", "Soziallotterien",
        "Staatliche Lotterien des DLTB",
    ):
        if required_type not in EXPLICITLY_EXCLUDED_LICENCE_TYPES:
            raise ValidationError(
                f"missing_excluded_type:{required_type}"
            )
    table_page = tables.get("whitelist_page") or {}
    if (
        table_page.get("entry_count") is not None
        and int(table_page["entry_count"]) != raw_entries
    ):
        raise ValidationError("entry_count_mismatch:whitelist_page")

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
            raise ValidationError(f"empty_identifier:operators:operator_name:{operator_id}")
        if not isinstance(operator.get("licence_ids"), list):
            raise ValidationError(f"invalid_operator_licence_ids:{operator_id}")
        if int(operator.get("licence_count") or 0) != len(operator.get("licences") or []):
            raise ValidationError(f"licence_count_mismatch:operators:{operator_id}")
        operator_map[operator_id] = operator

    licence_map: Dict[str, Dict[str, Any]] = {}
    link_map: Dict[str, Dict[str, Any]] = {}
    for licence in index.get("licences") or []:
        if not isinstance(licence, dict):
            raise ValidationError("invalid_licence")
        licence_id = str(licence.get("licence_id") or "").strip()
        if not licence_id:
            raise ValidationError("empty_identifier:licences:licence_id")
        if licence_id in licence_map:
            raise ValidationError(f"duplicate_identifier:licences:{licence_id}")
        operator_id = str(licence.get("operator_id") or "")
        if operator_id not in operator_map:
            raise ValidationError(f"missing_operator_reference:licences:{licence_id}")
        operator_name = str(licence.get("operator_name") or "").strip()
        if not operator_name:
            raise ValidationError(f"empty_identifier:licences:operator_name:{licence_id}")
        if operator_name != operator_map[operator_id].get("operator_name"):
            raise ValidationError(f"operator_name_mismatch:licences:{licence_id}")
        licence_type = str(licence.get("licence_type") or "")
        licence_type_key = str(licence.get("licence_type_key") or "")
        if licence_type not in INCLUDED_LICENCE_TYPES:
            raise ValidationError(
                f"unexpected_licence_type:licences:{licence_id}:{licence_type}"
            )
        if INCLUDED_LICENCE_TYPES[licence_type]["key"] != licence_type_key:
            raise ValidationError(
                f"licence_type_key_mismatch:licences:{licence_id}:{licence_type_key}"
            )
        if licence.get("status") != "whitelisted":
            raise ValidationError(f"unexpected_status:licences:{licence_id}")
        if not isinstance(licence.get("fields"), dict):
            raise ValidationError(f"invalid_fields:licences:{licence_id}")
        if not isinstance(licence.get("websites"), list):
            raise ValidationError(f"invalid_websites:licences:{licence_id}")
        if int(licence.get("website_count") or 0) != len(licence.get("websites") or []):
            raise ValidationError(f"website_count_mismatch:licences:{licence_id}")
        for date_list_key in ("first_permit_dates", "subsequent_permit_dates"):
            values = licence.get(date_list_key)
            if not isinstance(values, list):
                raise ValidationError(
                    f"invalid_{date_list_key}:licences:{licence_id}"
                )
            for value in values:
                if not _is_iso_date(value):
                    raise ValidationError(
                        f"invalid_date:licences:{licence_id}:{date_list_key}"
                    )
        for website in licence.get("websites") or []:
            if not isinstance(website, dict):
                raise ValidationError(f"invalid_website:licences:{licence_id}")
            link_id = str(website.get("link_id") or "").strip()
            if not link_id:
                raise ValidationError(f"empty_identifier:licence_domains:{licence_id}")
            if link_id in link_map:
                raise ValidationError(
                    f"duplicate_identifier:licence_domains:{link_id}"
                )
            host = str(website.get("host") or "").strip().lower()
            match_domain = str(website.get("domain") or "").strip().lower()
            expected = host[4:] if host.startswith("www.") else host
            if not host or not match_domain or expected != match_domain:
                raise ValidationError(
                    f"domain_mismatch:licences:{licence_id}:{host}:{match_domain}"
                )
            if str(website.get("licence_id") or "") != licence_id:
                raise ValidationError(
                    f"licence_id_mismatch:licence_domains:{link_id}"
                )
            for date_key in ("first_permit_dates", "subsequent_permit_dates"):
                for value in website.get(date_key) or []:
                    if not _is_iso_date(value):
                        raise ValidationError(
                            f"invalid_date:licence_domains:{link_id}:{date_key}"
                        )
            link_map[link_id] = website
        licence_map[licence_id] = licence

    for operator in operator_map.values():
        if sorted(operator.get("licence_ids") or []) != sorted(
            licence_id
            for licence_id, licence in licence_map.items()
            if licence.get("operator_id") == operator["operator_id"]
        ):
            raise ValidationError(
                f"licence_id_mismatch:operators:{operator['operator_id']}"
            )
        operator_types = sorted({
            str(licence.get("licence_type") or "")
            for licence in licence_map.values()
            if licence.get("operator_id") == operator["operator_id"]
        })
        if operator_types != sorted(operator.get("licence_types") or []):
            raise ValidationError(
                f"licence_types_mismatch:operators:{operator['operator_id']}"
            )

    link_ids: set = set()
    for link in index.get("licence_domains") or []:
        if not isinstance(link, dict):
            raise ValidationError("invalid_licence_domain_link")
        link_id = str(link.get("link_id") or "").strip()
        if not link_id:
            raise ValidationError("empty_identifier:licence_domains:link_id")
        if link_id in link_ids:
            raise ValidationError(
                f"duplicate_identifier:licence_domains:{link_id}"
            )
        licence_id = str(link.get("licence_id") or "")
        licence = licence_map.get(licence_id)
        if licence is None:
            raise ValidationError(
                f"missing_licence_reference:licence_domains:{licence_id}"
            )
        if str(link.get("operator_id") or "") != str(licence.get("operator_id") or ""):
            raise ValidationError(
                f"operator_id_mismatch:licence_domains:{link_id}"
            )
        if link_id not in {
            str(item.get("link_id") or "")
            for item in licence.get("websites") or []
            if isinstance(item, dict)
        }:
            raise ValidationError(
                f"website_link_mismatch:licence_domains:{licence_id}"
            )
        link_ids.add(link_id)
    if link_ids != set(link_map):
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
        licence_ids_row = list(domain_row.get("licence_ids") or [])
        link_ids_row = list(domain_row.get("link_ids") or [])
        operator_ids_row = list(domain_row.get("operator_ids") or [])
        if int(domain_row.get("licence_count") or 0) != len(licence_ids_row):
            raise ValidationError(f"licence_count_mismatch:domains:{domain}")
        if int(domain_row.get("link_count") or 0) != len(link_ids_row):
            raise ValidationError(f"link_count_mismatch:domains:{domain}")
        if int(domain_row.get("operator_count") or 0) != len(operator_ids_row):
            raise ValidationError(f"operator_count_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_operator")) != (len(operator_ids_row) > 1):
            raise ValidationError(f"multi_operator_flag_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_licence")) != (len(licence_ids_row) > 1):
            raise ValidationError(f"multi_licence_flag_mismatch:domains:{domain}")
        for licence_id in licence_ids_row:
            if str(licence_id) not in licence_map:
                raise ValidationError(
                    f"missing_licence_reference:domains:{domain}:{licence_id}"
                )
        for link_id in link_ids_row:
            if str(link_id) not in link_ids:
                raise ValidationError(
                    f"missing_link_reference:domains:{domain}:{link_id}"
                )
            if str(link_map.get(str(link_id), {}).get("domain") or "") != domain:
                raise ValidationError(f"domain_mismatch:domains:{domain}:{link_id}")
        expected_hosts = sorted({
            str(link_map[str(link_id)].get("host") or "")
            for link_id in link_ids_row if str(link_id) in link_map
        })
        if sorted(domain_row.get("hosts") or []) != expected_hosts:
            raise ValidationError(f"host_mismatch:domains:{domain}")
    flattened_domains = {str(link.get("domain") or "") for link in link_map.values()}
    if flattened_domains != domain_names:
        raise ValidationError(
            f"missing_domain_aggregate:{sorted(flattened_domains ^ domain_names)[0]}"
        )
    derived = _derive_counts_from_index(index)
    for key, value in derived.items():
        if int(counts.get(key) or 0) != value:
            raise ValidationError(f"count_mismatch:{key}")
    included_type_counts = filter_meta.get("included_type_counts") or {}
    for licence_type in INCLUDED_LICENCE_TYPE_ORDER:
        key = INCLUDED_LICENCE_TYPES[licence_type]["key"]
        if int(included_type_counts.get(licence_type) or 0) != derived[
            f"{key}_licences"
        ]:
            raise ValidationError(f"included_type_count_mismatch:{licence_type}")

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

def _licence_change_summary(licence: Dict[str, Any]) -> Dict[str, Any]:
    websites = []
    for website in licence.get("websites") or []:
        websites.append({
            "website_raw": website.get("website_raw"),
            "url": website.get("url"),
            "host": website.get("host"),
            "domain": website.get("domain"),
            "path": website.get("path"),
            "query": website.get("query"),
            "first_permit_dates_raw": list(
                website.get("first_permit_dates_raw") or []
            ),
            "first_permit_dates": list(website.get("first_permit_dates") or []),
            "subsequent_permit_dates_raw": list(
                website.get("subsequent_permit_dates_raw") or []
            ),
            "subsequent_permit_dates": list(
                website.get("subsequent_permit_dates") or []
            ),
        })
    websites.sort(key=lambda item: (
        str(item.get("domain") or ""),
        str(item.get("host") or ""),
        str(item.get("path") or ""),
        str(item.get("website_raw") or ""),
    ))
    return {
        "licence_id": licence.get("licence_id"),
        "licence_type": licence.get("licence_type"),
        "licence_type_key": licence.get("licence_type_key"),
        "operator_id": licence.get("operator_id"),
        "operator_name": licence.get("operator_name"),
        "fields": dict(licence.get("fields") or {}),
        "websites": websites,
        "review_reasons": sorted(licence.get("review_reasons") or []),
    }


def compute_germany_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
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
    prev_ops = {
        str(item.get("operator_id") or ""): item
        for item in previous.get("operators") or []
        if item.get("operator_id")
    }
    new_ops = {
        str(item.get("operator_id") or ""): item
        for item in current.get("operators") or []
        if item.get("operator_id")
    }
    detail_changes: List[Dict[str, Any]] = []
    website_changes: List[Dict[str, Any]] = []
    for licence_id in sorted(set(prev_licences) & set(new_licences)):
        before, after = prev_licences[licence_id], new_licences[licence_id]
        if before["fields"] != after["fields"]:
            detail_changes.append({
                "licence_id": licence_id,
                "operator_name": after["operator_name"],
                "licence_type": after["licence_type"],
                "field_changes": {
                    key: {
                        "from": before["fields"].get(key),
                        "to": after["fields"].get(key),
                    }
                    for key in sorted(set(before["fields"]) | set(after["fields"]))
                    if before["fields"].get(key) != after["fields"].get(key)
                },
            })
        if before["websites"] != after["websites"]:
            website_changes.append({
                "licence_id": licence_id,
                "operator_name": after["operator_name"],
                "licence_type": after["licence_type"],
                "from": before["websites"],
                "to": after["websites"],
            })
    added_licences = [
        new_licences[key] for key in sorted(set(new_licences) - set(prev_licences))
    ]
    removed_licences = [
        prev_licences[key] for key in sorted(set(prev_licences) - set(new_licences))
    ]
    added_ops = [
        {"operator_id": key, "operator_name": new_ops[key].get("operator_name")}
        for key in sorted(set(new_ops) - set(prev_ops))
    ]
    removed_ops = [
        {"operator_id": key, "operator_name": prev_ops[key].get("operator_name")}
        for key in sorted(set(prev_ops) - set(new_ops))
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
    prev_excluded = (previous.get("filter") or {}).get("excluded_type_counts") or {}
    new_excluded = (current.get("filter") or {}).get("excluded_type_counts") or {}
    return {
        "has_previous": True,
        "counts_delta": {
            key: new_counts.get(key, 0) - prev_counts.get(key, 0)
            for key in sorted(set(prev_counts) | set(new_counts))
        },
        "operators_added": len(added_ops),
        "operators_added_records": added_ops[:100],
        "operators_removed": len(removed_ops),
        "operators_removed_records": removed_ops[:100],
        "licences_added": len(added_licences),
        "licences_added_records": added_licences[:100],
        "licences_removed": len(removed_licences),
        "licences_removed_records": removed_licences[:100],
        "licence_detail_changes": detail_changes[:100],
        "licence_detail_change_count": len(detail_changes),
        "licence_website_changes": website_changes[:100],
        "licence_website_change_count": len(website_changes),
        "domains_added": sorted(set(new_domains) - set(prev_domains)),
        "domains_added_count": len(set(new_domains) - set(prev_domains)),
        "domains_removed": sorted(set(prev_domains) - set(new_domains)),
        "domains_removed_count": len(set(prev_domains) - set(new_domains)),
        "domains_changed": [
            {
                "domain": domain,
                "from": prev_domains[domain],
                "to": new_domains[domain],
            }
            for domain in sorted(set(prev_domains) & set(new_domains))
            if prev_domains[domain] != new_domains[domain]
        ][:100],
        "domains_changed_count": sum(
            1
            for domain in set(prev_domains) & set(new_domains)
            if prev_domains[domain] != new_domains[domain]
        ),
        "excluded_type_counts_delta": {
            key: int(new_excluded.get(key) or 0) - int(prev_excluded.get(key) or 0)
            for key in sorted(set(prev_excluded) | set(new_excluded))
        },
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_germany_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    filter_meta = index.get("filter") or {}
    lines: List[str] = [
        "GGL Germany Whitelist — Online Sports Betting, Virtual Slots, Poker and Horse Betting",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', GERMANY_WHITELIST_URL)}",
        f"Last updated: {filter_meta.get('source_last_updated_text') or '?'}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "OPERATORS, LICENCES AND WEBSITES",
        "",
    ]
    for operator in index.get("operators") or []:
        lines.append(
            f"{operator.get('operator_id', '')} | {operator.get('operator_name', '')} | "
            f"licences={operator.get('licence_count', 0)} | "
            f"types={','.join(operator.get('licence_types') or [])} | "
            f"domains={','.join(operator.get('domain_names') or []) or '-'} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        for licence in operator.get("licences") or []:
            lines.append(
                f"  Licence {licence.get('licence_type', '')} "
                f"[{licence.get('licence_type_key', '')}] "
                f"[{licence.get('licence_id', '')}] | "
                f"address={licence.get('address') or '-'} | "
                f"sales_channel={licence.get('sales_channel_raw') or '-'} | "
                f"area={licence.get('distribution_area') or '-'} | "
                f"authority={licence.get('authority') or '-'} | "
                f"status={licence.get('status_text', '')}"
            )
            for website in licence.get("websites") or []:
                lines.append(
                    f"    Website: {website.get('website_raw', '')} "
                    f"[host={website.get('host', '')} domain={website.get('domain', '')} "
                    f"path={website.get('path', '')} query={website.get('query', '')} "
                    f"first={','.join(website.get('first_permit_dates') or []) or '-'} "
                    f"subsequent={','.join(website.get('subsequent_permit_dates') or []) or '-'} "
                    f"link={website.get('link_id', '')}]"
                )
            if licence.get("website_status") != "websites_published":
                lines.append(
                    f"    Website status: {licence.get('website_status', '')}"
                )
        lines.append("")

    lines.extend(["DOMAINS", ""])
    if not index.get("domains"):
        lines.append("none")
    for domain in index.get("domains") or []:
        lines.append(
            f"{domain.get('domain', '')} | licences={domain.get('licence_count', 0)} | "
            f"operators={domain.get('operator_count', 0)} | "
            f"links={domain.get('link_count', 0)} | "
            f"types={','.join(domain.get('licence_types') or [])} | "
            f"multi_operator={str(bool(domain.get('is_multi_operator'))).lower()} | "
            f"multi_licence={str(bool(domain.get('is_multi_licence'))).lower()} | "
            f"operator_names={'; '.join(domain.get('operator_names') or [])}"
        )
    lines.append("")

    lines.extend(["SCOPE FILTER SUMMARY", ""])
    lines.append(
        "Included licence types: " + ", ".join(
            filter_meta.get("included_licence_types") or []
        )
    )
    lines.append(
        "Explicitly excluded types: " + ", ".join(
            filter_meta.get("explicitly_excluded_licence_types") or []
        )
    )
    lines.append(
        f"Raw entries: {filter_meta.get('raw_operator_entries', 0)} | "
        f"Included entries: {filter_meta.get('included_operator_entries', 0)} | "
        f"Excluded entries: {filter_meta.get('excluded_operator_entries', 0)} | "
        f"Included sections: {filter_meta.get('included_licence_sections', 0)} | "
        f"Excluded sections: {filter_meta.get('excluded_licence_sections', 0)}"
    )
    for label, value in sorted(
        (filter_meta.get("included_type_counts") or {}).items()
    ):
        lines.append(f"  Included {label}: {value}")
    for label, value in sorted(
        (filter_meta.get("excluded_type_counts") or {}).items()
    ):
        lines.append(f"  Excluded {label}: {value}")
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
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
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


def _fetch_html_with_retries(
    url: str,
    *,
    timeout: int,
    max_retries: int = 5,
    retry_backoff: float = 2.0,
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
            print(
                f"germany {label}: rate limited, retrying in {delay:.1f}s",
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
        content_type = headers.get("content-type", "").casefold()
        if content_type and "html" not in content_type and "xhtml" not in content_type:
            raise SourceUnavailable(f"unexpected_content_type:{label}")
        text = payload.decode("utf-8", errors="replace")
        lowered = text.casefold()
        if any(marker in lowered for marker in _CHALLENGE_MARKERS):
            raise SourceUnavailable(f"challenge_detected:{label}")
        if not text.strip():
            raise SourceUnavailable(f"empty_response:{label}")
        return payload, headers, status
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_germany_payload(
    *,
    source_url: str = GERMANY_WHITELIST_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch the official GGL whitelist HTML page."""
    retrieved_at = _iso(_now_utc())
    payload, headers, status = _fetch_html_with_retries(
        source_url,
        timeout=timeout,
        max_retries=max_retries,
        label="page:whitelist",
    )
    html_text = payload.decode("utf-8", errors="replace")
    try:
        parse_germany_whitelist_html(html_text, source_url=source_url)
    except ValidationError as exc:
        raise SourceUnavailable(f"invalid_page:whitelist:{exc}") from exc
    sha = _sha256_bytes(payload)
    request_meta = {
        "kind": "source_page",
        "url": source_url,
        "status": "ok",
        "http_status": status,
        "sha256": sha,
        "byte_length": len(payload),
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "page": {
            "url": source_url,
            "html": html_text,
            "sha256": sha,
            "byte_length": len(payload),
            "content_type": headers.get("content-type"),
            "http_status": status,
        },
        "requests": [request_meta],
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
    try:
        page_entry = _normalize_page_entry(
            raw_payload,
            source_url=_clean_text(raw_payload.get("source_url"))
            or GERMANY_WHITELIST_URL,
        )
    except ValidationError:
        page_entry = None
    page_meta: Dict[str, Any] = {}
    if page_entry is not None:
        (pages_dir / "whitelist.html").write_text(
            page_entry["html"], encoding="utf-8"
        )
        page_meta["whitelist_page"] = {
            "url": page_entry["url"],
            "sha256": page_entry["sha256"],
            "byte_length": page_entry["byte_length"],
            "file": "pages/whitelist.html",
        }
    _atomic_write_json(raw_dir / "page.json", page_meta)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_germany_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = GERMANY_WHITELIST_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a Germany GGL whitelist snapshot."""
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
            raw_payload = fetch_germany_payload(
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
        source = parse_germany_source_payload(raw_payload, now=retrieved_dt)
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

    content_hash, component_hashes = compute_germany_content_hash(source)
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
        index = build_germany_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_germany_register(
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
    changes = compute_germany_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/germany_register.json"
    txt_rel = f"{snapshot_ref}/germany_register.txt"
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
        _atomic_write_json(staging_dir / "germany_register.json", index)
        _atomic_write_text(
            staging_dir / "germany_register.txt",
            render_germany_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "germany_register.json")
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
        staged_text = (staging_dir / "germany_register.txt").read_text(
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
            "Scrape the GGL Germany whitelist and filter it to online sports "
            "betting, virtual slots, online poker and internet horse betting."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/germany)",
    )
    parser.add_argument("--source-url", default=GERMANY_WHITELIST_URL)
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
        help="Store the downloaded whitelist HTML inside the snapshot",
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
        summary = refresh_germany_register(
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
