"""DGOJ (Spain / ES) national online operator register flow.

Follows ``igaming-licence-sources.md`` for the Spain direction:

* Read the official DGOJ "Buscador de operadores" directory at
  ``ordenacionjuego.es``. The directory is paginated and links to one national
  online operator profile per licensed operator.
* Follow every listed operator profile and preserve the published legal name,
  general licences (``Licencias generales``), specific licences
  (``Licencias singulares``) including any linked resolution document, published
  domains (raw URL, scheme, host, stripped domain, path and query), commercial
  brands, phishing-alert status, advertising-authorisation status and both
  resolution histories (societal operations and licences/technical systems).
* The source scope is national online operator profiles only. Regional
  land-based gaming registers and state lottery operator lists are explicitly
  recorded as excluded scope and are never merged into this index.
* Profiles with the official note ``No posee un sitio web que ofrezca juego``
  are preserved with ``website_status: "no_website_declared"`` and no domains.
  Missing website domains are never guessed. List-page and profile-page domain
  or name disagreements are retained, warned about and sent to review.
* Stage and validate every run before publishing; keep run ID, original URLs,
  UTC retrieval time, content hashes, parser version and snapshot reference in
  a manifest. Repeated identical canonical reads update observation time
  without creating duplicate snapshots, and failures leave the previous
  published snapshot intact.

Outputs under ``data/regulatory/spain/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/spain_register.json``
    Full operator, licence, domain and resolution index.
``snapshots/<snapshot_id>/spain_register.txt``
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
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

INDEX_SCHEMA = "spain_register/1"
MANIFEST_SCHEMA = "spain_refresh_manifest/1"
PARSER_VERSION = "spain_register_parser/1"
SOURCE_ID = "spain_dgoj"
SOURCE_CODE = "ES"
SOURCE_NAME = "Dirección General de Ordenación del Juego (DGOJ)"
JURISDICTION = "Spain"

SPAIN_DGOJ_REGISTER_URL = (
    "https://www.ordenacionjuego.es/operadores-juego/"
    "operadores-licencia/operadores"
)
DGOJ_OPERATORS_URL = SPAIN_DGOJ_REGISTER_URL
SPAIN_REGISTER_URL = SPAIN_DGOJ_REGISTER_URL
REGISTER_PAGE_URL = SPAIN_DGOJ_REGISTER_URL

PAGE_KINDS = ("operator_directory", "operator_profiles")
REQUIRED_PAGE_KINDS = PAGE_KINDS
INCLUDED_SCOPE = ("national_online_operator_profiles",)
EXCLUDED_SCOPE = (
    "regional_land_based_gaming",
    "state_lotteries",
)
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/spain")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
_DROP_CHECK_KEYS = (
    "operators",
    "general_licences",
    "specific_licences",
    "domains",
    "unique_domains",
)
_CHALLENGE_MARKERS = (
    "just a moment...",
    "enable javascript and cookies",
    "_cf_chl_opt",
    "attention required! | cloudflare",
    "checking your browser",
)
_NO_WEBSITE_NOTE = "No posee un sitio web que ofrezca juego"

GENERAL_LICENCE_MAP = {
    "apuestas": ("betting", "Betting"),
    "otros juegos": ("other_games", "Other games"),
    "concursos": ("contests", "Contests"),
}

SPECIFIC_LICENCE_MAP = {
    "póquer": ("poker", "Poker"),
    "poker": ("poker", "Poker"),
    "máquinas de azar": ("slot_machines", "Slot machines"),
    "maquinas de azar": ("slot_machines", "Slot machines"),
    "black jack": ("blackjack", "Blackjack"),
    "blackjack": ("blackjack", "Blackjack"),
    "apuestas deportivas de contrapartida": (
        "sports_betting_counterparty",
        "Sports betting (fixed odds / counterparty)",
    ),
    "apuestas deportivas cruzadas": (
        "sports_betting_exchange",
        "Sports betting exchange",
    ),
    "apuestas deportivas mutuas": (
        "sports_betting_mutual",
        "Sports betting (mutual / parimutuel)",
    ),
    "apuestas hípicas de contrapartida": (
        "horse_betting_counterparty",
        "Horse racing betting (fixed odds / counterparty)",
    ),
    "apuestas hipicas de contrapartida": (
        "horse_betting_counterparty",
        "Horse racing betting (fixed odds / counterparty)",
    ),
    "apuestas hípicas cruzadas": (
        "horse_betting_exchange",
        "Horse racing betting exchange",
    ),
    "apuestas hípicas mutuas": (
        "horse_betting_mutual",
        "Horse racing betting (mutual / parimutuel)",
    ),
    "otras apuestas de contrapartida": (
        "other_betting_counterparty",
        "Other betting (fixed odds / counterparty)",
    ),
    "otras apuestas cruzadas": (
        "other_betting_exchange",
        "Other betting exchange",
    ),
    "otras apuestas mutuas": (
        "other_betting_mutual",
        "Other betting (mutual / parimutuel)",
    ),
    "ruleta": ("roulette", "Roulette"),
    "bingo": ("bingo", "Bingo"),
    "concursos": ("contests", "Contests"),
    "punto y banca": ("punto_y_banca", "Punto y banca"),
    "juegos complementarios": ("complementary_games", "Complementary games"),
}


class SourceUnavailable(RuntimeError):
    """Raised when Spain source pages cannot be fetched or parsed."""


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


def _slugify_ascii(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold()
    text = re.sub(r"[^0-9a-z]+", "_", text)
    return text.strip("_")


def _is_iso_date(value: Any) -> bool:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _parse_iso_or_spanish_date(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if match and _is_iso_date(match.group(1)):
        return match.group(1)
    match = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", text)
    if match:
        day, month, year = map(int, match.groups())
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return None
    return None


def _resolve_url(raw_url: Any, *, base_url: str) -> str:
    text = _clean_text(raw_url)
    if not text:
        return ""
    if text.lower().startswith("internal:"):
        text = text[len("internal:"):]
    return urljoin(base_url, text)


def _page_url(base_url: str, page_number: int) -> str:
    if page_number == 0:
        return base_url
    parsed = urlsplit(base_url)
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != "page"]
    query.append(("page", str(page_number)))
    return urlunsplit((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        urlencode(query, doseq=True),
        parsed.fragment,
    ))


def _url_key(url: Any) -> str:
    text = _clean_text(url)
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return text.casefold().rstrip("/")
    return urlunsplit((
        parsed.scheme.casefold(),
        parsed.netloc.casefold(),
        parsed.path.rstrip("/"),
        parsed.query,
        "",
    ))


def _normalize_domain_url(
    raw_url: Any,
    *,
    base_url: str,
) -> Optional[Dict[str, Any]]:
    raw_text = _clean_text(raw_url)
    if not raw_text:
        return None
    candidate = _resolve_url(raw_text, base_url=base_url)
    if not candidate:
        return None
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
        "raw": raw_text,
        "url": candidate,
        "scheme": scheme.casefold(),
        "host": host,
        "domain": match_domain,
        "path": path.rstrip("/") or "",
        "query": query,
    }


def _normalize_licence_entry(
    group: str,
    raw_label: Any,
    *,
    document_url: Any = None,
) -> Dict[str, Any]:
    label = _clean_text(raw_label)
    key_text = label.casefold()
    lookup = GENERAL_LICENCE_MAP if group == "general" else SPECIFIC_LICENCE_MAP
    mapped = lookup.get(key_text)
    if mapped is None:
        # Fall back to accent-stripped lookup before generic slug.
        stripped = _slugify_ascii(label).replace("_", " ")
        mapped = lookup.get(stripped)
    if mapped is None:
        key = _slugify_ascii(label) or "unknown"
        english = label
        known = False
    else:
        key, english = mapped
        known = True
    doc = _clean_text(document_url) or None
    return {
        "raw": label,
        "key": key,
        "english": english,
        "document_url": doc,
        "known": known,
    }


def _normalize_phishing_alert(value: Any) -> Dict[str, Any]:
    raw = _clean_text(value)
    lowered = raw.casefold()
    if not raw:
        return {"raw": None, "status": "unknown", "adhered": None}
    if "adherido" in lowered or "adherida" in lowered:
        return {"raw": raw, "status": "adhered", "adhered": True}
    if "no aplica" in lowered:
        return {"raw": raw, "status": "not_applicable", "adhered": False}
    return {"raw": raw, "status": "unknown", "adhered": None}


def _normalize_advertising_authorization(value: Any) -> Dict[str, Any]:
    raw = _clean_text(value)
    lowered = raw.casefold()
    if not raw:
        return {"raw": None, "status": "not_published", "authorized": None}
    if lowered.startswith(("sí", "si", "yes")) or lowered in {"true", "1"}:
        return {"raw": raw, "status": "authorized", "authorized": True}
    if lowered.startswith(("no", "false")) or lowered in {"0"}:
        return {"raw": raw, "status": "not_authorized", "authorized": False}
    return {"raw": raw, "status": "unknown", "authorized": None}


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


def _check_html_page(
    html_text: str,
    *,
    kind: str,
    unexpected_marker: str,
) -> None:
    if not html_text.strip():
        raise ValidationError(f"empty_page:{kind}")
    lowered = html_text.casefold()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        raise ValidationError(f"challenge_detected:{kind}")
    if unexpected_marker not in html_text and unexpected_marker.casefold() not in lowered:
        raise ValidationError(f"unexpected_page:{kind}")


# ---------------------------------------------------------------------------
# Directory page parsing
# ---------------------------------------------------------------------------

def parse_spain_directory_html(
    html: Any,
    *,
    source_url: str = SPAIN_DGOJ_REGISTER_URL,
    page_number: int = 0,
) -> Dict[str, Any]:
    """Parse one page of the DGOJ operator directory."""
    html_text = _decode_html(html)
    _check_html_page(
        html_text,
        kind="operator_directory",
        unexpected_marker="views-field-title",
    )
    root = _parse_html(html_text)
    meta = _extract_page_meta(root)
    body_text = _node_text(root)
    warnings: List[str] = []
    displayed_from = displayed_to = displayed_total = None
    count_match = re.search(
        r"Mostrando\s+(\d+)\s*-\s*(\d+)\s+de\s+(\d+)",
        body_text,
        re.I,
    )
    if count_match:
        displayed_from, displayed_to, displayed_total = (
            int(value) for value in count_match.groups()
        )
    operators: List[Dict[str, Any]] = []
    seen_slugs: set = set()
    for row in _find_all(root, "tr"):
        title_cell = next(
            (
                cell
                for cell in _find_all(row, "td")
                if "views-field-title" in cell.classes()
            ),
            None,
        )
        if title_cell is None:
            continue
        title_link = _find_first(title_cell, "a")
        if title_link is None:
            warnings.append(f"missing_operator_link:{len(operators) + 1}")
            continue
        operator_name = _node_text(title_link)
        href = title_link.get("href").strip()
        if not operator_name or not href:
            raise ValidationError(
                f"empty_identifier:operator_directory:row:{len(operators) + 1}"
            )
        profile_url = urljoin(source_url, href)
        slug = unquote(urlsplit(profile_url).path.rstrip("/").rsplit("/", 1)[-1])
        if not slug:
            raise ValidationError(
                f"empty_identifier:operator_directory:slug:{operator_name}"
            )
        if slug in seen_slugs:
            raise ValidationError(f"duplicate_operator_link:{slug}")
        seen_slugs.add(slug)
        links_cell = next(
            (
                cell
                for cell in _find_all(row, "td")
                if "views-field-field-links" in cell.classes()
            ),
            None,
        )
        listed_domains: List[Dict[str, Any]] = []
        listed_keys: List[str] = []
        website_note: Optional[str] = None
        if links_cell is not None:
            for anchor in _find_all(links_cell, "a"):
                raw_href = anchor.get("href").strip()
                if not raw_href:
                    continue
                display_text = _node_text(anchor) or raw_href
                listed_keys.append(raw_href)
                domain = _normalize_domain_url(raw_href, base_url=profile_url)
                if domain is None:
                    warnings.append(
                        f"invalid_domain_url:{slug}:{raw_href}"
                    )
                    continue
                domain["display_text"] = display_text
                listed_domains.append(domain)
            if not listed_domains:
                note = _node_text(links_cell)
                website_note = note or None
                if website_note and _NO_WEBSITE_NOTE not in website_note:
                    warnings.append(
                        f"unexpected_website_note:{slug}:{website_note}"
                    )
        website_status = (
            "domains_listed"
            if listed_domains
            else "no_website_declared"
            if website_note and _NO_WEBSITE_NOTE in website_note
            else "not_published"
        )
        operators.append({
            "list_row_index": len(operators) + 1,
            "operator_name": operator_name,
            "profile_slug": slug,
            "profile_url": profile_url,
            "listed_domains_raw": listed_keys,
            "listed_domains": listed_domains,
            "listed_domain_names": sorted({item["domain"] for item in listed_domains}),
            "website_note": website_note,
            "website_status": website_status,
        })
    if displayed_from is not None and displayed_to is not None and displayed_total is not None:
        expected_page_rows = displayed_to - displayed_from + 1
        if expected_page_rows != len(operators):
            raise ValidationError(
                "directory_page_count_mismatch:"
                f"page={page_number}:declared={expected_page_rows}:"
                f"parsed={len(operators)}"
            )
    else:
        warnings.append(f"displayed_count_missing:page={page_number}")
    page_numbers = sorted({
        int(value)
        for value in re.findall(r"[?&]page=(\d+)", html_text)
    })
    last_page_from_links = max(page_numbers) if page_numbers else 0
    page_size = len(operators)
    estimated_pages = 1
    if (
        displayed_total
        and displayed_to is not None
        and displayed_to >= displayed_total
    ):
        estimated_pages = page_number + 1
    elif displayed_total and page_size:
        estimated_pages = max(1, (displayed_total + page_size - 1) // page_size)
    total_pages = max(last_page_from_links + 1, estimated_pages, page_number + 1, 1)
    return {
        "kind": "operator_directory",
        "page_number": int(page_number),
        "url": source_url,
        "title": meta.get("title"),
        "canonical_url": meta.get("canonical_url"),
        "description": meta.get("description"),
        "displayed_from": displayed_from,
        "displayed_to": displayed_to,
        "displayed_total": displayed_total,
        "page_size": page_size,
        "page_numbers": page_numbers,
        "total_pages": total_pages,
        "last_page": total_pages - 1,
        "operators": operators,
        "warnings": sorted(set(warnings)),
        "data_sha256": _sha256_json([
            {
                "operator_name": item["operator_name"],
                "profile_slug": item["profile_slug"],
                "listed_domains_raw": item["listed_domains_raw"],
                "website_note": item["website_note"],
                "website_status": item["website_status"],
            }
            for item in operators
        ]),
    }


# ---------------------------------------------------------------------------
# Operator profile parsing
# ---------------------------------------------------------------------------

def _field_value_items_text(field: Optional[_HtmlNode]) -> List[str]:
    if field is None:
        return []
    items = _find_all(field, "div", class_name="field__item")
    if not items:
        return []
    values: List[str] = []
    for item in items:
        text = _node_text(item)
        if text:
            values.append(text)
    return values


def _extract_licence_groups(
    article: _HtmlNode,
    warnings: List[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    general: List[Dict[str, Any]] = []
    specific: List[Dict[str, Any]] = []
    field = _find_first(article, "div", class_name="field--name-field-taxon-licences")
    if field is None:
        warnings.append("missing_licence_taxonomy")
        return general, specific
    for item_list in _find_all(field, "div", class_name="item-list"):
        label_node = _find_first(item_list, "div", class_name="field__label")
        label = _node_text(label_node) if label_node is not None else ""
        label_norm = label.casefold()
        if "licencias generales" in label_norm:
            target = general
        elif "licencias singulares" in label_norm:
            target = specific
        else:
            warnings.append(f"unknown_licence_group:{label or '(blank)'}")
            continue
        for li in _find_all(item_list, "li"):
            raw_label = _node_text(li)
            if not raw_label:
                continue
            anchor = _find_first(li, "a")
            entry = {
                "raw": raw_label,
                "href": anchor.get("href") if anchor is not None else None,
            }
            # The URL is resolved in the caller once the official profile URL is known.
            target.append(entry)
    return general, specific


def _field_node(article: _HtmlNode, class_name: str) -> Optional[_HtmlNode]:
    return _find_first(article, "div", class_name=class_name)


def _parse_resolution_rows(
    table: _HtmlNode,
    *,
    section_key: str,
    section_title: str,
    source_url: str,
    warnings: List[str],
) -> List[Dict[str, Any]]:
    tbody = _find_first(table, "tbody")
    rows_root = tbody if tbody is not None else table
    rows: List[Dict[str, Any]] = []
    for row in _find_all(rows_root, "tr"):
        cells = _find_all(row, "td")
        if not cells:
            continue
        date_cell = next(
            (cell for cell in cells if "views-field-field-date" in cell.classes()),
            None,
        )
        desc_cell = next(
            (cell for cell in cells if "views-field-field-description" in cell.classes()),
            None,
        )
        if date_cell is None or desc_cell is None:
            continue
        time_node = _find_first(date_cell, "time")
        date_text = _node_text(time_node) if time_node is not None else _node_text(date_cell)
        date_value = None
        if time_node is not None and time_node.get("datetime"):
            date_value = _parse_iso_or_spanish_date(time_node.get("datetime"))
        if date_value is None:
            date_value = _parse_iso_or_spanish_date(date_text)
        if not date_value:
            warnings.append(
                f"invalid_resolution_date:{section_key}:{len(rows) + 1}:{date_text}"
            )
        description = _node_text(desc_cell)
        if not description:
            warnings.append(
                f"missing_resolution_description:{section_key}:{len(rows) + 1}"
            )
        document_urls: List[str] = []
        for anchor in _find_all(desc_cell, "a"):
            raw_href = anchor.get("href").strip()
            if not raw_href:
                continue
            resolved = _resolve_url(raw_href, base_url=source_url)
            if resolved and resolved not in document_urls:
                document_urls.append(resolved)
        rows.append({
            "row_index": len(rows) + 1,
            "date": date_value,
            "date_text": date_text or None,
            "description": description,
            "document_urls": document_urls,
            "document_url": document_urls[0] if document_urls else None,
            "section_key": section_key,
            "section_title": section_title,
        })
    return rows


def parse_spain_profile_html(
    html: Any,
    *,
    source_url: str = SPAIN_DGOJ_REGISTER_URL,
    slug: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse one DGOJ online operator profile page."""
    html_text = _decode_html(html)
    _check_html_page(
        html_text,
        kind="operator_profile",
        unexpected_marker="node--type-operator",
    )
    root = _parse_html(html_text)
    article = _find_first(root, "article", class_name="node--type-operator")
    if article is None:
        raise ValidationError(f"unexpected_page:operator_profile:{slug or ''}".rstrip(":"))
    meta = _extract_page_meta(root)
    heading = _find_first(root, "span", class_name="dgoj-title-page")
    if heading is None:
        heading = _find_first(root, "h1")
    operator_name = _node_text(heading)
    if not operator_name:
        raise ValidationError(
            f"empty_identifier:operator_profile:operator_name:{slug or ''}".rstrip(":")
        )
    warnings: List[str] = []
    general_entries, specific_entries = _extract_licence_groups(article, warnings)
    # Resolve licence item hrefs now that the official base URL is known.
    def _resolve_licence_entries(entries: List[Dict[str, Any]], group: str) -> List[Dict[str, Any]]:
        resolved: List[Dict[str, Any]] = []
        for entry in entries:
            raw_label = entry.get("raw") or ""
            raw_href = entry.get("href") or None
            document_url = (
                _resolve_url(raw_href, base_url=source_url)
                if raw_href else None
            )
            normalized = _normalize_licence_entry(
                group, raw_label, document_url=document_url
            )
            if not normalized["known"]:
                warnings.append(
                    f"unknown_{group}_licence_label:{raw_label}"
                )
            resolved.append({
                "raw": normalized["raw"],
                "key": normalized["key"],
                "english": normalized["english"],
                "document_url": normalized["document_url"],
            })
        return resolved

    general_licences = _resolve_licence_entries(general_entries, "general")
    specific_licences = _resolve_licence_entries(specific_entries, "specific")

    domains_field = _field_node(article, "field--name-field-links")
    domains: List[Dict[str, Any]] = []
    if domains_field is not None:
        for anchor in _find_all(domains_field, "a"):
            raw_href = anchor.get("href").strip()
            if not raw_href:
                continue
            display_text = _node_text(anchor) or raw_href
            domain = _normalize_domain_url(raw_href, base_url=source_url)
            if domain is None:
                warnings.append(f"invalid_domain_url:{raw_href}")
                continue
            domain["display_text"] = display_text
            domains.append(domain)

    phishing_field = _field_node(article, "field--name-field-phishing-alert")
    phishing_values = _field_value_items_text(phishing_field)
    phishing_raw = phishing_values[0] if phishing_values else None
    phishing_alert = _normalize_phishing_alert(phishing_raw)

    auth_field = _field_node(article, "field--name-field-boolean")
    auth_values = _field_value_items_text(auth_field)
    auth_raw = auth_values[0] if auth_values else None
    advertising_authorization = _normalize_advertising_authorization(auth_raw)

    brand_field = _field_node(article, "field--name-field-txts")
    brand_names: List[str] = []
    for value in _field_value_items_text(brand_field):
        if value and value not in brand_names:
            brand_names.append(value)

    societal_resolutions: List[Dict[str, Any]] = []
    licence_and_technical_resolutions: List[Dict[str, Any]] = []
    current_section: Optional[Tuple[str, str]] = None
    for node in _iter_nodes(article):
        if node.tag == "h2":
            title = _node_text(node)
            lowered = title.casefold()
            if "resoluciones de operaciones societarias" in lowered:
                current_section = ("societal_operations", title)
            elif "resoluciones relativas a licencias" in lowered:
                current_section = ("licences_and_technical_systems", title)
            else:
                current_section = None
        elif node.tag == "table" and current_section is not None:
            section_key, section_title = current_section
            parsed_rows = _parse_resolution_rows(
                node,
                section_key=section_key,
                section_title=section_title,
                source_url=source_url,
                warnings=warnings,
            )
            if section_key == "societal_operations":
                societal_resolutions.extend(parsed_rows)
            else:
                licence_and_technical_resolutions.extend(parsed_rows)
            current_section = None
    return {
        "operator_name": operator_name,
        "operator_name_normalized": _normalize_party_name(operator_name),
        "profile_slug": slug,
        "profile_url": source_url,
        "profile_title": meta.get("title"),
        "profile_canonical_url": meta.get("canonical_url"),
        "profile_description": meta.get("description"),
        "general_licences": general_licences,
        "specific_licences": specific_licences,
        "domains": domains,
        "has_domains_field": domains_field is not None,
        "website_status": "domains_listed" if domains else "not_published",
        "phishing_alert": phishing_alert,
        "advertising_authorization": advertising_authorization,
        "brand_names": brand_names,
        "societal_resolutions": societal_resolutions,
        "licence_and_technical_resolutions": licence_and_technical_resolutions,
        "societal_resolution_count": len(societal_resolutions),
        "licence_and_technical_resolution_count": len(licence_and_technical_resolutions),
        "resolution_count": len(societal_resolutions) + len(licence_and_technical_resolutions),
        "warnings": sorted(set(warnings)),
        "data_sha256": _sha256_json({
            "operator_name": operator_name,
            "general_licences": general_licences,
            "specific_licences": specific_licences,
            "domains": domains,
            "brand_names": brand_names,
            "phishing_alert": phishing_alert,
            "advertising_authorization": advertising_authorization,
            "societal_resolutions": societal_resolutions,
            "licence_and_technical_resolutions": licence_and_technical_resolutions,
        }),
    }


# ---------------------------------------------------------------------------
# Payload normalization
# ---------------------------------------------------------------------------

def _entry_html(entry: Any, *, kind: str, key: str) -> Tuple[str, Dict[str, Any]]:
    if isinstance(entry, (str, bytes, bytearray)):
        text = _decode_html(entry)
        return text, {}
    if not isinstance(entry, dict):
        raise ValidationError(f"invalid_entry:{kind}:{key}")
    raw_html = None
    for field in ("html", "content", "body"):
        if entry.get(field) is not None:
            raw_html = entry.get(field)
            break
    if raw_html is None:
        raise ValidationError(f"missing_html:{kind}:{key}")
    return _decode_html(raw_html), entry


def _normalize_directory_pages(payload: Dict[str, Any], *, source_url: str) -> List[Dict[str, Any]]:
    raw_pages: Any = None
    directory = payload.get("directory")
    if isinstance(directory, dict):
        if "pages" in directory:
            raw_pages = directory.get("pages")
        elif "html" in directory or "content" in directory:
            raw_pages = [directory]
    if raw_pages is None and "directory_pages" in payload:
        raw_pages = payload.get("directory_pages")
    if raw_pages is None and "pages" in payload:
        raw_pages = payload.get("pages")
    if raw_pages is None:
        raise ValidationError("missing_page:operator_directory")
    items: List[Tuple[Any, Any]] = []
    if isinstance(raw_pages, dict):
        items = list(raw_pages.items())
    elif isinstance(raw_pages, list):
        items = list(enumerate(raw_pages))
    else:
        raise ValidationError("invalid_payload:operator_directory_pages")
    entries: List[Dict[str, Any]] = []
    seen_pages: set = set()
    for key, raw_entry in items:
        html_text, meta = _entry_html(raw_entry, kind="operator_directory", key=str(key))
        if not html_text.strip():
            raise ValidationError(f"empty_page:operator_directory:{key}")
        page_number = None
        for candidate in ("page_number", "page"):
            if meta.get(candidate) is not None:
                try:
                    page_number = int(meta.get(candidate))
                except (TypeError, ValueError):
                    page_number = None
                break
        if page_number is None:
            if isinstance(key, int):
                page_number = key
            elif isinstance(key, str) and key.isdigit():
                page_number = int(key)
            else:
                page_number = len(entries)
        if page_number < 0:
            raise ValidationError(f"invalid_page_number:{page_number}")
        if page_number in seen_pages:
            raise ValidationError(f"duplicate_page_number:{page_number}")
        seen_pages.add(page_number)
        raw_url = _clean_text(meta.get("url")) or _page_url(source_url, page_number)
        entry_url = urljoin(source_url, raw_url)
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
        entries.append({
            "page_number": page_number,
            "url": entry_url,
            "html": html_text,
            "sha256": _clean_text(meta.get("sha256")) or _sha256_bytes(html_bytes),
            "byte_length": byte_length,
            "content_type": _clean_text(meta.get("content_type")) or None,
            "http_status": http_status,
        })
    entries.sort(key=lambda item: int(item["page_number"]))
    if not entries:
        raise ValidationError("missing_page:operator_directory")
    return entries


def _normalize_profile_entries(
    payload: Dict[str, Any],
    *,
    source_url: str,
) -> List[Dict[str, Any]]:
    raw_profiles: Any = None
    for key in ("profiles", "operator_profiles", "profile_htmls"):
        if key in payload and payload.get(key) is not None:
            raw_profiles = payload.get(key)
            break
    if raw_profiles is None:
        raise ValidationError("missing_document:operator_profiles")
    items: List[Tuple[Any, Any]] = []
    if isinstance(raw_profiles, dict):
        items = list(raw_profiles.items())
    elif isinstance(raw_profiles, list):
        items = list(enumerate(raw_profiles))
    else:
        raise ValidationError("invalid_payload:operator_profiles")
    entries: List[Dict[str, Any]] = []
    seen_slugs: set = set()
    seen_urls: set = set()
    for key, raw_entry in items:
        html_text, meta = _entry_html(raw_entry, kind="operator_profile", key=str(key))
        if not html_text.strip():
            raise ValidationError(f"empty_page:operator_profile:{key}")
        key_text = str(key)
        raw_url = _clean_text(meta.get("url"))
        if not raw_url and key_text.startswith(("http://", "https://")):
            raw_url = key_text
        entry_url = urljoin(source_url, raw_url) if raw_url else ""
        slug = _clean_text(meta.get("slug"))
        if not slug:
            if entry_url:
                slug = unquote(urlsplit(entry_url).path.rstrip("/").rsplit("/", 1)[-1])
            elif "/" not in key_text and not key_text.isdigit():
                slug = key_text
        if not slug:
            raise ValidationError(f"empty_identifier:operator_profiles:slug:{key}")
        if slug in seen_slugs:
            raise ValidationError(f"duplicate_identifier:operator_profiles:{slug}")
        seen_slugs.add(slug)
        if entry_url:
            url_key = _url_key(entry_url)
            if url_key in seen_urls:
                raise ValidationError(f"duplicate_identifier:operator_profiles:url:{slug}")
            seen_urls.add(url_key)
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
        entries.append({
            "slug": slug,
            "url": entry_url,
            "source_key": key_text,
            "html": html_text,
            "sha256": _clean_text(meta.get("sha256")) or _sha256_bytes(html_bytes),
            "byte_length": byte_length,
            "content_type": _clean_text(meta.get("content_type")) or None,
            "http_status": http_status,
        })
    if not entries:
        raise ValidationError("empty_table:operator_profiles")
    return entries


# ---------------------------------------------------------------------------
# Source payload parsing and merging
# ---------------------------------------------------------------------------

def _merge_operator(
    directory_row: Dict[str, Any],
    profile: Dict[str, Any],
    *,
    directory_index: int,
) -> Tuple[Dict[str, Any], List[str]]:
    warnings: List[str] = []
    review_reasons: List[str] = []
    list_name = _clean_text(directory_row.get("operator_name"))
    profile_name = _clean_text(profile.get("operator_name"))
    names = {list_name, profile_name}
    if _normalize_party_name(list_name) != _normalize_party_name(profile_name):
        warnings.append(
            f"operator_name_mismatch:{profile_name}:{list_name}"
        )
        review_reasons.append("operator_name_mismatch")
    names.discard("")
    operator_name = profile_name or list_name
    listed_domains = list(directory_row.get("listed_domains") or [])
    profile_domains = list(profile.get("domains") or [])
    listed_signature = sorted(
        (str(item.get("domain") or ""), str(item.get("host") or ""),
         str(item.get("path") or ""), str(item.get("query") or ""))
        for item in listed_domains
    )
    profile_signature = sorted(
        (str(item.get("domain") or ""), str(item.get("host") or ""),
         str(item.get("path") or ""), str(item.get("query") or ""))
        for item in profile_domains
    )
    if listed_signature != profile_signature:
        warnings.append(f"list_profile_domain_mismatch:{operator_name}")
        review_reasons.append("list_profile_domain_mismatch")
    listed_status = directory_row.get("website_status") or "not_published"
    website_note = directory_row.get("website_note")
    if profile_domains:
        website_status = "domains_listed"
        if listed_status == "no_website_declared":
            warnings.append(
                f"profile_has_domains_but_list_says_none:{operator_name}"
            )
            review_reasons.append("profile_has_domains_but_list_says_none")
    else:
        if listed_status == "no_website_declared":
            website_status = "no_website_declared"
        elif listed_status == "domains_listed":
            warnings.append(
                f"profile_missing_domains_but_list_has_links:{operator_name}"
            )
            review_reasons.append("profile_missing_domains_but_list_has_links")
            website_status = "no_domains_on_profile"
        else:
            warnings.append(f"missing_domains:{operator_name}")
            review_reasons.append("missing_domains")
            website_status = "not_published"
    if website_status == "no_website_declared" and website_note is None:
        website_note = _NO_WEBSITE_NOTE
    if not profile.get("advertising_authorization", {}).get("raw"):
        warnings.append(f"missing_advertising_authorization:{operator_name}")
    for warning in profile.get("warnings") or []:
        warnings.append(
            f"profile:{directory_row.get('profile_slug', '')}:{warning}"
        )
    merged = {
        "directory_index": directory_index,
        "list_row_index": directory_row.get("list_row_index"),
        "page_number": directory_row.get("page_number"),
        "list_name": list_name,
        "operator_name": operator_name,
        "operator_name_normalized": _normalize_party_name(operator_name),
        "operator_name_variants": sorted(names),
        "profile_slug": profile.get("profile_slug") or directory_row.get("profile_slug"),
        "profile_url": directory_row.get("profile_url"),
        "profile_title": profile.get("profile_title"),
        "profile_canonical_url": profile.get("profile_canonical_url"),
        "profile_description": profile.get("profile_description"),
        "general_licences": list(profile.get("general_licences") or []),
        "specific_licences": list(profile.get("specific_licences") or []),
        "listed_domains": listed_domains,
        "domains": profile_domains,
        "website_status": website_status,
        "website_note": website_note,
        "phishing_alert": dict(profile.get("phishing_alert") or {}),
        "advertising_authorization": dict(
            profile.get("advertising_authorization") or {}
        ),
        "brand_names": list(profile.get("brand_names") or []),
        "societal_resolutions": list(profile.get("societal_resolutions") or []),
        "licence_and_technical_resolutions": list(
            profile.get("licence_and_technical_resolutions") or []
        ),
        "review_required": bool(review_reasons),
        "review_reasons": sorted(set(review_reasons)),
        "warnings": sorted(set(warnings)),
        "source_url": directory_row.get("profile_url"),
    }
    return merged, sorted(set(warnings))


def parse_spain_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url_raw = _clean_text(payload.get("source_url")) or REGISTER_PAGE_URL
    source_url = urljoin(REGISTER_PAGE_URL, source_url_raw)
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    raw_pages = _normalize_directory_pages(payload, source_url=source_url)
    directory_pages: List[Dict[str, Any]] = []
    parsed_pages: List[Dict[str, Any]] = []
    for entry in raw_pages:
        page = parse_spain_directory_html(
            entry["html"],
            source_url=entry["url"],
            page_number=entry["page_number"],
        )
        directory_pages.append(entry)
        parsed_pages.append(page)
    if parsed_pages[0]["displayed_total"] is not None:
        declared_total = int(parsed_pages[0]["displayed_total"])
    else:
        declared_total = sum(len(page["operators"]) for page in parsed_pages)
    expected_pages = int(parsed_pages[0]["total_pages"])
    actual_page_numbers = [int(page["page_number"]) for page in parsed_pages]
    missing_pages = [number for number in range(expected_pages) if number not in actual_page_numbers]
    if missing_pages:
        raise ValidationError(
            "incomplete_directory_pages:missing=" + ",".join(map(str, missing_pages))
        )
    for page in parsed_pages[1:]:
        if (
            page.get("displayed_total") is not None
            and int(page["displayed_total"]) != declared_total
        ):
            raise ValidationError(
                "directory_total_changed:"
                f"expected={declared_total}:page{page['page_number']}={page['displayed_total']}"
            )
    directory_rows: List[Dict[str, Any]] = []
    seen_slugs: set = set()
    seen_urls: set = set()
    for page in sorted(parsed_pages, key=lambda item: int(item["page_number"])):
        for row in page["operators"]:
            slug = row["profile_slug"]
            if slug in seen_slugs:
                raise ValidationError(f"duplicate_identifier:operator_directory:slug:{slug}")
            url_key = _url_key(row["profile_url"])
            if url_key in seen_urls:
                raise ValidationError(f"duplicate_identifier:operator_directory:url:{slug}")
            seen_slugs.add(slug)
            seen_urls.add(url_key)
            merged_row = dict(row)
            merged_row["page_number"] = page["page_number"]
            merged_row["directory_index"] = len(directory_rows) + 1
            directory_rows.append(merged_row)
    if len(directory_rows) != declared_total:
        raise ValidationError(
            f"directory_count_mismatch:declared={declared_total}:parsed={len(directory_rows)}"
        )
    profile_entries = _normalize_profile_entries(payload, source_url=source_url)
    profiles_by_slug = {entry["slug"]: entry for entry in profile_entries}
    profiles_by_url = {
        _url_key(entry["url"]): entry for entry in profile_entries if entry["url"]
    }
    used_profile_slugs: set = set()
    operators: List[Dict[str, Any]] = []
    global_warnings: List[str] = []
    for page in parsed_pages:
        global_warnings.extend(page.get("warnings") or [])
    parsed_profiles: List[Dict[str, Any]] = []
    for directory_row in directory_rows:
        slug = directory_row["profile_slug"]
        profile_entry = profiles_by_url.get(_url_key(directory_row["profile_url"]))
        if profile_entry is None:
            profile_entry = profiles_by_slug.get(slug)
        if profile_entry is None:
            raise ValidationError(f"missing_profile:{slug}")
        used_profile_slugs.add(profile_entry["slug"])
        profile_url = directory_row["profile_url"] or profile_entry["url"]
        try:
            profile = parse_spain_profile_html(
                profile_entry["html"],
                source_url=profile_url,
                slug=slug,
            )
        except ValidationError as exc:
            raise ValidationError(f"invalid_profile:{slug}:{exc}") from exc
        profile["profile_slug"] = slug
        profile["profile_url"] = profile_url
        parsed_profiles.append(profile)
        merged, warnings = _merge_operator(
            directory_row,
            profile,
            directory_index=directory_row["directory_index"],
        )
        operators.append(merged)
        global_warnings.extend(warnings)
    for entry in profile_entries:
        if entry["slug"] not in used_profile_slugs:
            global_warnings.append(f"unused_profile:{entry['slug']}")

    directory_canonical_rows = [
        {
            "operator_name": row["operator_name"],
            "profile_slug": row["profile_slug"],
            "listed_domains_raw": row.get("listed_domains_raw") or [],
            "website_note": row.get("website_note"),
            "website_status": row.get("website_status"),
        }
        for row in directory_rows
    ]
    profile_meta: List[Dict[str, Any]] = []
    for directory_row in directory_rows:
        slug = directory_row["profile_slug"]
        matched_entry = profiles_by_url.get(_url_key(directory_row["profile_url"]))
        if matched_entry is None:
            matched_entry = profiles_by_slug.get(slug)
        if matched_entry is None:
            raise ValidationError(f"missing_profile:{slug}")
        profile_meta.append({
            "slug": slug,
            "url": matched_entry["url"] or directory_row["profile_url"],
            "sha256": matched_entry["sha256"],
            "byte_length": matched_entry["byte_length"],
            "content_type": matched_entry["content_type"],
            "http_status": matched_entry["http_status"],
        })
    directory_bytes = b"".join(
        entry["html"].encode("utf-8") for entry in directory_pages
    )
    profiles_sorted = sorted(profile_meta, key=lambda item: item["slug"])
    profile_bytes = b"".join(
        entry["html"].encode("utf-8")
        for entry in sorted(profile_entries, key=lambda item: item["slug"])
    )
    directory_doc = {
        "kind": "operator_directory",
        "present": True,
        "url": source_url,
        "page_count": len(directory_pages),
        "declared_total": declared_total,
        "listed_operators": len(directory_rows),
        "pages": [
            {
                "page_number": entry["page_number"],
                "url": entry["url"],
                "sha256": entry["sha256"],
                "byte_length": entry["byte_length"],
                "content_type": entry["content_type"],
                "http_status": entry["http_status"],
                "displayed_from": page["displayed_from"],
                "displayed_to": page["displayed_to"],
                "displayed_total": page["displayed_total"],
                "operators_listed": len(page["operators"]),
            }
            for entry, page in zip(directory_pages, parsed_pages)
        ],
        "sha256": _sha256_bytes(directory_bytes),
        "data_sha256": _sha256_json(directory_canonical_rows),
        "byte_length": len(directory_bytes),
        "content_type": next(
            (entry["content_type"] for entry in directory_pages if entry["content_type"]),
            None,
        ),
        "http_status": directory_pages[0].get("http_status"),
        "warnings": sorted(set(
            warning
            for page in parsed_pages for warning in page.get("warnings") or []
        )),
    }
    profiles_doc = {
        "kind": "operator_profiles",
        "present": bool(parsed_profiles),
        "url": source_url,
        "profile_count": len(parsed_profiles),
        "profiles": profiles_sorted,
        "sha256": _sha256_bytes(profile_bytes),
        "data_sha256": _sha256_json([
            {
                "operator_name": profile["operator_name"],
                "general_licences": profile.get("general_licences") or [],
                "specific_licences": profile.get("specific_licences") or [],
                "domains": profile.get("domains") or [],
                "brand_names": profile.get("brand_names") or [],
                "phishing_alert": profile.get("phishing_alert") or {},
                "advertising_authorization": profile.get("advertising_authorization") or {},
                "societal_resolutions": profile.get("societal_resolutions") or [],
                "licence_and_technical_resolutions": profile.get(
                    "licence_and_technical_resolutions"
                ) or [],
            }
            for profile in sorted(
                parsed_profiles,
                key=lambda item: str(item.get("operator_name_normalized") or ""),
            )
        ]),
        "byte_length": sum(entry["byte_length"] for entry in profile_entries),
        "content_type": next(
            (entry["content_type"] for entry in profile_entries if entry["content_type"]),
            None,
        ),
        "http_status": None,
        "warnings": sorted(set(
            f"profile:{entry['slug']}:{warning}"
            for entry in parsed_profiles
            for warning in entry.get("warnings") or []
        )),
    }
    documents = {
        "operator_directory": directory_doc,
        "operator_profiles": profiles_doc,
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "directory": {
            "pages": [
                {key: value for key, value in entry.items() if key != "html"}
                for entry in directory_pages
            ],
            "declared_total": declared_total,
            "listed_operators": len(directory_rows),
            "operators": directory_rows,
        },
        "profiles": {
            entry["slug"]: {
                key: value for key, value in entry.items() if key != "html"
            }
            for entry in profile_entries
        },
        "operators": operators,
        "documents": documents,
        "warnings": sorted(set(global_warnings)),
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_licence(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "raw": item.get("raw"),
        "key": item.get("key"),
        "english": item.get("english"),
        "document_url": item.get("document_url"),
    }


def _canonical_domain(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "raw": item.get("raw"),
        "url": item.get("url"),
        "scheme": item.get("scheme"),
        "host": item.get("host"),
        "domain": item.get("domain"),
        "path": item.get("path"),
        "query": item.get("query"),
    }


def _canonical_resolution(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "date": item.get("date"),
        "description": item.get("description"),
        "document_urls": sorted(set(item.get("document_urls") or [])),
    }


def _canonical_operator_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "operator_name": row.get("operator_name"),
        "operator_name_normalized": (
            row.get("operator_name_normalized")
            or _normalize_party_name(row.get("operator_name"))
        ),
        "general_licences": sorted(
            (_canonical_licence(item) for item in row.get("general_licences") or []),
            key=lambda item: (
                str(item.get("key") or ""),
                str(item.get("raw") or ""),
                str(item.get("document_url") or ""),
            ),
        ),
        "specific_licences": sorted(
            (_canonical_licence(item) for item in row.get("specific_licences") or []),
            key=lambda item: (
                str(item.get("key") or ""),
                str(item.get("raw") or ""),
                str(item.get("document_url") or ""),
            ),
        ),
        "domains": sorted(
            (_canonical_domain(item) for item in row.get("domains") or []),
            key=lambda item: (
                str(item.get("domain") or ""),
                str(item.get("host") or ""),
                str(item.get("path") or ""),
                str(item.get("query") or ""),
                str(item.get("raw") or ""),
            ),
        ),
        "website_status": row.get("website_status"),
        "website_note": row.get("website_note"),
        "brand_names": sorted(set(row.get("brand_names") or []), key=lambda item: item.casefold()),
        "phishing_alert": {
            "raw": (row.get("phishing_alert") or {}).get("raw"),
            "status": (row.get("phishing_alert") or {}).get("status"),
        },
        "advertising_authorization": {
            "raw": (row.get("advertising_authorization") or {}).get("raw"),
            "status": (row.get("advertising_authorization") or {}).get("status"),
        },
        "societal_resolutions": sorted(
            (_canonical_resolution(item) for item in row.get("societal_resolutions") or []),
            key=lambda item: (
                str(item.get("date") or ""),
                str(item.get("description") or ""),
                "|".join(item.get("document_urls") or []),
            ),
        ),
        "licence_and_technical_resolutions": sorted(
            (_canonical_resolution(item) for item in row.get("licence_and_technical_resolutions") or []),
            key=lambda item: (
                str(item.get("date") or ""),
                str(item.get("description") or ""),
                "|".join(item.get("document_urls") or []),
            ),
        ),
        "review_reasons": sorted(row.get("review_reasons") or []),
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    directory_doc = documents.get("operator_directory") or {}
    profiles_doc = documents.get("operator_profiles") or {}
    canonical_documents = {
        "operator_directory": {
            "present": bool(directory_doc.get("present")),
            "declared_total": directory_doc.get("declared_total"),
            "listed_operators": directory_doc.get("listed_operators"),
        },
        "operator_profiles": {
            "present": bool(profiles_doc.get("present")),
            "profile_count": profiles_doc.get("profile_count"),
        },
    }
    operators = sorted(
        (_canonical_operator_row(row) for row in source.get("operators") or []),
        key=lambda item: (
            str(item.get("operator_name_normalized") or ""),
            str(item.get("operator_name") or ""),
        ),
    )
    return {
        "documents": canonical_documents,
        "scope": {
            "included": list(INCLUDED_SCOPE),
            "excluded": list(EXCLUDED_SCOPE),
        },
        "operators": operators,
    }


def compute_spain_content_hash(source: Dict[str, Any]) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        key: _sha256_json(value) for key, value in bundle.items()
    }
    return _sha256_json(bundle), component_hashes


# ---------------------------------------------------------------------------
# Index construction
# ---------------------------------------------------------------------------

def _normalize_build_licences(
    items: Any,
    group: str,
) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for item in items or []:
        if isinstance(item, str):
            normalized = _normalize_licence_entry(group, item)
        elif isinstance(item, dict):
            raw = _clean_text(item.get("raw"))
            if not raw:
                raise ValidationError(f"empty_identifier:licences:{group}:raw")
            key = _clean_text(item.get("key"))
            english = _clean_text(item.get("english"))
            document_url = _clean_text(item.get("document_url")) or None
            if not key:
                normalized = _normalize_licence_entry(
                    group, raw, document_url=document_url
                )
            else:
                normalized = {
                    "raw": raw,
                    "key": key,
                    "english": english or raw,
                    "document_url": document_url,
                    "known": bool(item.get("known", True)),
                }
        else:
            raise ValidationError(f"invalid_licence:licences:{group}")
        result.append({
            "raw": normalized["raw"],
            "key": normalized["key"],
            "english": normalized["english"],
            "document_url": normalized.get("document_url"),
        })
    return result


def _resolution_with_id(
    item: Dict[str, Any],
    *,
    operator_id: str,
    section_key: str,
) -> Dict[str, Any]:
    urls = [str(url) for url in (item.get("document_urls") or []) if str(url or "").strip()]
    date_value = item.get("date")
    description = _clean_text(item.get("description"))
    row_index = item.get("row_index")
    resolution_id = _stable_id(
        "es-resolution",
        "|".join([
            operator_id,
            section_key,
            str(date_value or ""),
            description,
            "|".join(urls),
            str(row_index or ""),
        ]),
    )
    return {
        "resolution_id": resolution_id,
        "row_index": row_index,
        "date": date_value,
        "date_text": item.get("date_text"),
        "description": description,
        "document_urls": urls,
        "document_url": urls[0] if urls else None,
        "section_key": section_key,
        "section_title": item.get("section_title"),
    }


def build_spain_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    raw_rows = [copy.deepcopy(row) for row in (source.get("operators") or [])]
    if not raw_rows:
        raise ValidationError("empty_table:operator_profiles")
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])
    directory_doc = documents.get("operator_directory") or {}
    source_url = (
        directory_doc.get("url")
        or source.get("source_url")
        or SPAIN_DGOJ_REGISTER_URL
    )
    filters = {
        "applied": True,
        "scope": "national_online_operator_profiles",
        "included_scope": list(INCLUDED_SCOPE),
        "excluded_scope": list(EXCLUDED_SCOPE),
        "rule": (
            "Collect national online operator profiles with general and "
            "specific licences and published domains. Exclude regional "
            "land-based gaming and state lotteries."
        ),
        "source_section": "Operadores con licencia / Buscador de operadores",
        "included_operators": len(raw_rows),
    }
    operators: List[Dict[str, Any]] = []
    seen_operator_ids: set = set()
    seen_slugs: set = set()
    flattened_domains: List[Dict[str, Any]] = []
    seen_link_ids: set = set()
    for row in raw_rows:
        operator_name = _clean_text(row.get("operator_name"))
        normalized_name = (
            _clean_text(row.get("operator_name_normalized"))
            or _normalize_party_name(operator_name)
        )
        if not operator_name or not normalized_name:
            raise ValidationError(
                f"empty_identifier:operators:operator_name:{row.get('directory_index')}"
            )
        operator_id = _stable_id("es-operator", normalized_name)
        if operator_id in seen_operator_ids:
            raise ValidationError(
                f"duplicate_identifier:operators:{operator_name}"
            )
        seen_operator_ids.add(operator_id)
        profile_slug = _clean_text(row.get("profile_slug"))
        if not profile_slug:
            raise ValidationError(f"empty_identifier:operators:profile_slug:{operator_name}")
        if profile_slug in seen_slugs:
            raise ValidationError(f"duplicate_identifier:operators:profile_slug:{profile_slug}")
        seen_slugs.add(profile_slug)
        general_licences = _normalize_build_licences(
            row.get("general_licences"), "general"
        )
        specific_licences = _normalize_build_licences(
            row.get("specific_licences"), "specific"
        )
        domains: List[Dict[str, Any]] = []
        for item in row.get("domains") or []:
            if isinstance(item, str):
                parsed = _normalize_domain_url(
                    item, base_url=str(row.get("profile_url") or source_url)
                )
            elif isinstance(item, dict):
                parsed = dict(item)
            else:
                raise ValidationError(f"invalid_domain:operators:{operator_name}")
            if not parsed:
                warnings.append(f"invalid_domain_url:{operator_name}")
                continue
            host = _clean_text(parsed.get("host")).lower().rstrip(".")
            domain = _clean_text(parsed.get("domain")).lower().rstrip(".")
            if not host or not domain:
                warnings.append(f"invalid_domain:{operator_name}")
                continue
            expected_domain = host[4:] if host.startswith("www.") else host
            if expected_domain != domain:
                raise ValidationError(
                    f"domain_mismatch:operators:{operator_name}:{host}:{domain}"
                )
            path = _clean_text(parsed.get("path"))
            if path:
                path = path if path.startswith("/") else "/" + path
            query = _clean_text(parsed.get("query"))
            raw_value = _clean_text(parsed.get("raw"))
            url_value = _clean_text(parsed.get("url"))
            link_id = _stable_id(
                "es-domain-link",
                "|".join([operator_id, host, path, query]),
            )
            if link_id in seen_link_ids:
                raise ValidationError(
                    f"duplicate_identifier:domains:{operator_name}:{host}{path}"
                )
            seen_link_ids.add(link_id)
            domain_item = {
                "link_id": link_id,
                "operator_id": operator_id,
                "operator_name": operator_name,
                "raw": raw_value,
                "url": url_value,
                "scheme": _clean_text(parsed.get("scheme")).lower() or "https",
                "host": host,
                "domain": domain,
                "path": path,
                "query": query,
                "source_url": _clean_text(row.get("profile_url")),
            }
            domains.append(domain_item)
            flattened_domains.append(domain_item)
        domain_names = sorted({item["domain"] for item in domains})
        societal_resolutions = [
            _resolution_with_id(
                item,
                operator_id=operator_id,
                section_key="societal_operations",
            )
            for item in row.get("societal_resolutions") or []
        ]
        licence_resolutions = [
            _resolution_with_id(
                item,
                operator_id=operator_id,
                section_key="licences_and_technical_systems",
            )
            for item in row.get("licence_and_technical_resolutions") or []
        ]
        brands: List[str] = []
        for brand in row.get("brand_names") or []:
            text = _clean_text(brand)
            if text and text not in brands:
                brands.append(text)
        phishing = dict(row.get("phishing_alert") or {})
        if not phishing:
            phishing = _normalize_phishing_alert(None)
        advertising = dict(row.get("advertising_authorization") or {})
        if not advertising:
            advertising = _normalize_advertising_authorization(None)
        review_reasons = sorted(set(row.get("review_reasons") or []))
        operator_warnings = sorted(set(row.get("warnings") or []))
        operators.append({
            "operator_id": operator_id,
            "operator_name": operator_name,
            "operator_name_normalized": normalized_name,
            "operator_name_variants": list(row.get("operator_name_variants") or [operator_name]),
            "list_name": _clean_text(row.get("list_name")) or operator_name,
            "profile_slug": profile_slug,
            "profile_url": _clean_text(row.get("profile_url")) or None,
            "source_url": _clean_text(row.get("profile_url")) or source_url,
            "profile_title": row.get("profile_title"),
            "profile_canonical_url": row.get("profile_canonical_url"),
            "profile_description": row.get("profile_description"),
            "directory_index": row.get("directory_index"),
            "list_row_index": row.get("list_row_index"),
            "page_number": row.get("page_number"),
            "status": "listed",
            "status_text": "Published in DGOJ register of licensed operators",
            "general_licences": general_licences,
            "specific_licences": specific_licences,
            "licence_keys": sorted({
                item["key"] for item in general_licences + specific_licences
            }),
            "domains": domains,
            "domain_names": domain_names,
            "listed_domains": list(row.get("listed_domains") or []),
            "website_status": row.get("website_status") or (
                "domains_listed" if domains else "not_published"
            ),
            "website_note": row.get("website_note"),
            "brand_names": brands,
            "phishing_alert": {
                "raw": phishing.get("raw"),
                "status": phishing.get("status") or "unknown",
                "adhered": phishing.get("adhered"),
            },
            "advertising_authorization": {
                "raw": advertising.get("raw"),
                "status": advertising.get("status") or "not_published",
                "authorized": advertising.get("authorized"),
            },
            "societal_resolutions": societal_resolutions,
            "licence_and_technical_resolutions": licence_resolutions,
            "societal_resolution_count": len(societal_resolutions),
            "licence_and_technical_resolution_count": len(licence_resolutions),
            "resolution_count": len(societal_resolutions) + len(licence_resolutions),
            "review_required": bool(review_reasons or row.get("review_required")),
            "review_reasons": review_reasons,
            "warnings": operator_warnings,
        })

    domain_aggregates: Dict[str, Dict[str, Any]] = {}
    for link in flattened_domains:
        domain = link["domain"]
        aggregate = domain_aggregates.get(domain)
        if aggregate is None:
            aggregate = {
                "domain": domain,
                "hosts": set(),
                "operator_ids": set(),
                "operator_names": set(),
                "link_ids": set(),
                "raw_urls": set(),
            }
            domain_aggregates[domain] = aggregate
        aggregate["hosts"].add(link["host"])
        aggregate["operator_ids"].add(link["operator_id"])
        aggregate["operator_names"].add(link["operator_name"])
        aggregate["link_ids"].add(link["link_id"])
        aggregate["raw_urls"].add(link["raw"])
    domains_list: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        operator_ids = sorted(filter(None, aggregate["operator_ids"]))
        link_ids = sorted(filter(None, aggregate["link_ids"]))
        domains_list.append({
            "domain": domain,
            "hosts": sorted(filter(None, aggregate["hosts"])),
            "operator_ids": operator_ids,
            "operator_names": sorted(filter(None, aggregate["operator_names"])),
            "link_ids": link_ids,
            "raw_urls": sorted(filter(None, aggregate["raw_urls"])),
            "operator_count": len(operator_ids),
            "link_count": len(link_ids),
            "is_multi_operator": len(operator_ids) > 1,
        })

    general_counts = Counter(
        item["raw"] for operator in operators for item in operator["general_licences"]
    )
    specific_counts = Counter(
        item["raw"] for operator in operators for item in operator["specific_licences"]
    )
    general_key_counts = Counter(
        item["key"] for operator in operators for item in operator["general_licences"]
    )
    specific_key_counts = Counter(
        item["key"] for operator in operators for item in operator["specific_licences"]
    )
    brand_names_all = [
        brand for operator in operators for brand in operator["brand_names"]
    ]
    counts = {
        "directory_operators": int(
            (source.get("directory") or {}).get("listed_operators")
            or len(operators)
        ),
        "operators": len(operators),
        "general_licences": sum(general_counts.values()),
        "specific_licences": sum(specific_counts.values()),
        "operators_with_general_licences": sum(
            1 for operator in operators if operator["general_licences"]
        ),
        "operators_with_specific_licences": sum(
            1 for operator in operators if operator["specific_licences"]
        ),
        "operators_with_both_general_and_specific": sum(
            1 for operator in operators
            if operator["general_licences"] and operator["specific_licences"]
        ),
        "licence_document_links": sum(
            1
            for operator in operators
            for item in operator["general_licences"] + operator["specific_licences"]
            if item.get("document_url")
        ),
        "operators_with_licence_document_links": sum(
            1
            for operator in operators
            if any(
                item.get("document_url")
                for item in operator["general_licences"] + operator["specific_licences"]
            )
        ),
        "brand_entries": len(brand_names_all),
        "unique_brands": len({brand.casefold() for brand in brand_names_all}),
        "operators_with_brands": sum(
            1 for operator in operators if operator["brand_names"]
        ),
        "domains": len(flattened_domains),
        "unique_domains": len(domains_list),
        "domains_with_multiple_operators": sum(
            1 for item in domains_list if item["is_multi_operator"]
        ),
        "operators_without_domains": sum(
            1 for operator in operators if not operator["domains"]
        ),
        "operators_with_no_website_declared": sum(
            1 for operator in operators
            if operator["website_status"] == "no_website_declared"
        ),
        "operators_with_phishing_alert": sum(
            1 for operator in operators
            if operator["phishing_alert"].get("adhered") is True
        ),
        "operators_phishing_alert_not_applicable": sum(
            1 for operator in operators
            if operator["phishing_alert"].get("status") == "not_applicable"
        ),
        "operators_with_advertising_authorization": sum(
            1 for operator in operators
            if operator["advertising_authorization"].get("authorized") is True
        ),
        "operators_not_advertising_authorized": sum(
            1 for operator in operators
            if operator["advertising_authorization"].get("authorized") is False
        ),
        "operators_missing_advertising_authorization": sum(
            1 for operator in operators
            if operator["advertising_authorization"].get("status") == "not_published"
        ),
        "societal_resolutions": sum(
            operator["societal_resolution_count"] for operator in operators
        ),
        "licence_and_technical_resolutions": sum(
            operator["licence_and_technical_resolution_count"] for operator in operators
        ),
        "total_resolutions": sum(
            operator["resolution_count"] for operator in operators
        ),
        "operators_with_societal_resolutions": sum(
            1 for operator in operators if operator["societal_resolutions"]
        ),
        "operators_with_licence_and_technical_resolutions": sum(
            1 for operator in operators
            if operator["licence_and_technical_resolutions"]
        ),
        "operators_with_review_required": sum(
            1 for operator in operators if operator["review_required"]
        ),
    }
    licence_counts = {
        "general": dict(sorted(general_counts.items())),
        "specific": dict(sorted(specific_counts.items())),
        "general_by_key": dict(sorted(general_key_counts.items())),
        "specific_by_key": dict(sorted(specific_key_counts.items())),
    }
    directory_tables = {
        "present": bool(directory_doc.get("present", True)),
        "url": directory_doc.get("url") or source_url,
        "page_count": directory_doc.get("page_count"),
        "declared_total": directory_doc.get("declared_total"),
        "listed_operators": directory_doc.get("listed_operators"),
        "sha256": directory_doc.get("sha256"),
        "data_sha256": directory_doc.get("data_sha256"),
        "byte_length": directory_doc.get("byte_length"),
        "http_status": directory_doc.get("http_status"),
        "fields": [
            "operator_name", "profile_slug", "profile_url",
            "listed_domains", "website_note", "website_status",
        ],
    }
    profiles_tables = {
        "present": bool((documents.get("operator_profiles") or {}).get("present", True)),
        "profile_count": (documents.get("operator_profiles") or {}).get("profile_count"),
        "sha256": (documents.get("operator_profiles") or {}).get("sha256"),
        "data_sha256": (documents.get("operator_profiles") or {}).get("data_sha256"),
        "byte_length": (documents.get("operator_profiles") or {}).get("byte_length"),
        "fields": [
            "operator_name", "general_licences", "specific_licences",
            "domains", "brand_names", "phishing_alert",
            "advertising_authorization", "societal_resolutions",
            "licence_and_technical_resolutions",
        ],
    }
    filters.update({
        "directory_pages": directory_doc.get("page_count"),
        "declared_total": directory_doc.get("declared_total"),
        "excluded_scope_note": (
            "Regional land-based gaming registers and state lottery operator "
            "lists are outside this national online operator source and are "
            "not merged into this index."
        ),
    })
    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": source_url,
        "register_url": source_url,
        "parser_version": PARSER_VERSION,
        "filter": filters,
        "counts": counts,
        "status_counts": {
            "operators": dict(Counter(
                str(operator.get("status") or "unknown") for operator in operators
            )),
            "licence_categories": licence_counts,
        },
        "notes": [
            "Only national online operator profiles from the DGOJ licensed operator directory are collected; regional land-based gaming and state lottery lists are excluded scope.",
            "General licences (Licencias generales) and specific licences (Licencias singulares) are preserved with raw Spanish labels, canonical keys and any linked resolution document URL.",
            "Domains are preserved with raw URL, host/subdomain and www-stripped domain; subdomains are kept. Operators with the official note 'No posee un sitio web que ofrezca juego' are retained with no domains and website_status=no_website_declared.",
            "Profiles do not publish individual licence numbers; licence numbers remain null in normalized records and licence categories are preserved with their source evidence.",
            "Societal-operation resolutions and licence/technical-system resolutions are preserved with dates, descriptions and document links.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; list/profile disagreements remain warned and require review.",
        ],
        "tables": {
            "operator_directory": directory_tables,
            "operator_profiles": profiles_tables,
        },
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "operators": operators,
        "domains": domains_list,
    }


def parse_spain_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_spain_index(parse_spain_source_payload(payload, now=now))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def _derive_counts_from_index(index: Dict[str, Any]) -> Dict[str, int]:
    operators = [item for item in index.get("operators") or [] if isinstance(item, dict)]
    domains = [item for item in index.get("domains") or [] if isinstance(item, dict)]
    flattened_domains = [
        domain
        for operator in operators
        for domain in (operator.get("domains") or [])
        if isinstance(domain, dict)
    ]
    general_counts = Counter(
        item.get("raw")
        for operator in operators
        for item in (operator.get("general_licences") or [])
        if isinstance(item, dict)
    )
    specific_counts = Counter(
        item.get("raw")
        for operator in operators
        for item in (operator.get("specific_licences") or [])
        if isinstance(item, dict)
    )
    brand_names_all = [
        brand
        for operator in operators
        for brand in (operator.get("brand_names") or [])
        if str(brand or "").strip()
    ]
    return {
        "operators": len(operators),
        "general_licences": sum(general_counts.values()),
        "specific_licences": sum(specific_counts.values()),
        "operators_with_general_licences": sum(
            1 for operator in operators if operator.get("general_licences")
        ),
        "operators_with_specific_licences": sum(
            1 for operator in operators if operator.get("specific_licences")
        ),
        "operators_with_both_general_and_specific": sum(
            1 for operator in operators
            if operator.get("general_licences") and operator.get("specific_licences")
        ),
        "licence_document_links": sum(
            1
            for operator in operators
            for item in (operator.get("general_licences") or []) + (operator.get("specific_licences") or [])
            if isinstance(item, dict) and item.get("document_url")
        ),
        "operators_with_licence_document_links": sum(
            1
            for operator in operators
            if any(
                isinstance(item, dict) and item.get("document_url")
                for item in (operator.get("general_licences") or []) + (operator.get("specific_licences") or [])
            )
        ),
        "brand_entries": len(brand_names_all),
        "unique_brands": len({brand.casefold() for brand in brand_names_all}),
        "operators_with_brands": sum(
            1 for operator in operators if operator.get("brand_names")
        ),
        "domains": len(flattened_domains),
        "unique_domains": len(domains),
        "domains_with_multiple_operators": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "operators_without_domains": sum(
            1 for operator in operators if not operator.get("domains")
        ),
        "operators_with_no_website_declared": sum(
            1 for operator in operators
            if operator.get("website_status") == "no_website_declared"
        ),
        "operators_with_phishing_alert": sum(
            1 for operator in operators
            if (operator.get("phishing_alert") or {}).get("adhered") is True
        ),
        "operators_phishing_alert_not_applicable": sum(
            1 for operator in operators
            if (operator.get("phishing_alert") or {}).get("status") == "not_applicable"
        ),
        "operators_with_advertising_authorization": sum(
            1 for operator in operators
            if (operator.get("advertising_authorization") or {}).get("authorized") is True
        ),
        "operators_not_advertising_authorized": sum(
            1 for operator in operators
            if (operator.get("advertising_authorization") or {}).get("authorized") is False
        ),
        "operators_missing_advertising_authorization": sum(
            1 for operator in operators
            if (operator.get("advertising_authorization") or {}).get("status") == "not_published"
        ),
        "societal_resolutions": sum(
            int(operator.get("societal_resolution_count") or 0)
            for operator in operators
        ),
        "licence_and_technical_resolutions": sum(
            int(operator.get("licence_and_technical_resolution_count") or 0)
            for operator in operators
        ),
        "total_resolutions": sum(
            int(operator.get("resolution_count") or 0)
            for operator in operators
        ),
        "operators_with_societal_resolutions": sum(
            1 for operator in operators if operator.get("societal_resolutions")
        ),
        "operators_with_licence_and_technical_resolutions": sum(
            1 for operator in operators
            if operator.get("licence_and_technical_resolutions")
        ),
        "operators_with_review_required": sum(
            1 for operator in operators if operator.get("review_required")
        ),
    }


def validate_spain_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    if not isinstance(index, dict):
        raise ValidationError("invalid_index_shape")
    for key in ("operators", "domains"):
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
    if list(filter_meta.get("included_scope") or []) != list(INCLUDED_SCOPE):
        raise ValidationError("invalid_filter_included_scope")
    if list(filter_meta.get("excluded_scope") or []) != list(EXCLUDED_SCOPE):
        raise ValidationError("invalid_filter_excluded_scope")

    operator_map: Dict[str, Dict[str, Any]] = {}
    slug_set: set = set()
    link_map: Dict[str, Dict[str, Any]] = {}
    resolution_ids: set = set()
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
            raise ValidationError(f"empty_identifier:operators:operator_name:{operator_id}")
        slug = str(operator.get("profile_slug") or "").strip()
        if not slug or slug in slug_set:
            raise ValidationError(f"duplicate_identifier:operators:profile_slug:{slug or operator_id}")
        slug_set.add(slug)
        if operator.get("status") != "listed":
            raise ValidationError(f"unexpected_status:operators:{operator_id}")
        for group in ("general_licences", "specific_licences"):
            licences = operator.get(group)
            if not isinstance(licences, list):
                raise ValidationError(f"invalid_operator_{group}:{operator_id}")
            seen_keys: set = set()
            for licence in licences:
                if not isinstance(licence, dict):
                    raise ValidationError(f"invalid_licence:operators:{operator_id}:{group}")
                raw = str(licence.get("raw") or "").strip()
                key = str(licence.get("key") or "").strip()
                if not raw or not key:
                    raise ValidationError(
                        f"empty_identifier:licences:{operator_id}:{group}"
                    )
                if key in seen_keys:
                    raise ValidationError(
                        f"duplicate_identifier:licences:{operator_id}:{group}:{key}"
                    )
                seen_keys.add(key)
        domains = operator.get("domains")
        if not isinstance(domains, list):
            raise ValidationError(f"invalid_operator_domains:{operator_id}")
        for domain in domains:
            if not isinstance(domain, dict):
                raise ValidationError(f"invalid_domain:operators:{operator_id}")
            link_id = str(domain.get("link_id") or "").strip()
            if not link_id:
                raise ValidationError(f"empty_identifier:domains:{operator_id}")
            if link_id in link_map:
                raise ValidationError(f"duplicate_identifier:domains:{link_id}")
            host = str(domain.get("host") or "").strip().lower()
            match_domain = str(domain.get("domain") or "").strip().lower()
            expected = host[4:] if host.startswith("www.") else host
            if not host or not match_domain or expected != match_domain:
                raise ValidationError(
                    f"domain_mismatch:operators:{operator_id}:{host}:{match_domain}"
                )
            if str(domain.get("operator_id") or "") != operator_id:
                raise ValidationError(
                    f"operator_id_mismatch:domains:{link_id}"
                )
            link_map[link_id] = {
                "operator_id": operator_id,
                "operator_name": operator_name,
                "domain": match_domain,
                "host": host,
                "path": str(domain.get("path") or ""),
                "query": str(domain.get("query") or ""),
                "raw": domain.get("raw"),
                "link_id": link_id,
            }
        expected_domain_names = sorted({
            str(item.get("domain") or "") for item in domains if isinstance(item, dict)
        })
        if expected_domain_names != sorted(operator.get("domain_names") or []):
            raise ValidationError(f"domain_names_mismatch:operators:{operator_id}")
        for group in ("societal_resolutions", "licence_and_technical_resolutions"):
            resolutions = operator.get(group)
            if not isinstance(resolutions, list):
                raise ValidationError(f"invalid_operator_{group}:{operator_id}")
            expected_count_key = (
                "societal_resolution_count"
                if group == "societal_resolutions"
                else "licence_and_technical_resolution_count"
            )
            if int(operator.get(expected_count_key) or 0) != len(resolutions):
                raise ValidationError(f"resolution_count_mismatch:operators:{operator_id}:{group}")
            for resolution in resolutions:
                if not isinstance(resolution, dict):
                    raise ValidationError(f"invalid_resolution:operators:{operator_id}")
                resolution_id = str(resolution.get("resolution_id") or "").strip()
                if not resolution_id or resolution_id in resolution_ids:
                    raise ValidationError(
                        f"duplicate_identifier:resolutions:{operator_id}:{resolution_id}"
                    )
                resolution_ids.add(resolution_id)
                date_value = resolution.get("date")
                if date_value is not None and not _is_iso_date(date_value):
                    raise ValidationError(
                        f"invalid_date:resolutions:{operator_id}:{resolution_id}"
                    )
                if not str(resolution.get("description") or "").strip():
                    raise ValidationError(
                        f"empty_description:resolutions:{operator_id}:{resolution_id}"
                    )
                if not isinstance(resolution.get("document_urls") or [], list):
                    raise ValidationError(
                        f"invalid_document_urls:resolutions:{operator_id}:{resolution_id}"
                    )
        if int(operator.get("resolution_count") or 0) != (
            len(operator.get("societal_resolutions") or [])
            + len(operator.get("licence_and_technical_resolutions") or [])
        ):
            raise ValidationError(f"resolution_count_mismatch:operators:{operator_id}")
        if not isinstance(operator.get("review_required"), bool):
            raise ValidationError(f"invalid_review_required:operators:{operator_id}")
        operator_map[operator_id] = operator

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
        operator_ids = list(domain_row.get("operator_ids") or [])
        link_ids = list(domain_row.get("link_ids") or [])
        if int(domain_row.get("operator_count") or 0) != len(operator_ids):
            raise ValidationError(f"operator_count_mismatch:domains:{domain}")
        if int(domain_row.get("link_count") or 0) != len(link_ids):
            raise ValidationError(f"link_count_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_operator")) != (len(operator_ids) > 1):
            raise ValidationError(f"multi_operator_flag_mismatch:domains:{domain}")
        for operator_id in operator_ids:
            if str(operator_id) not in operator_map:
                raise ValidationError(
                    f"missing_operator_reference:domains:{domain}:{operator_id}"
                )
        for link_id in link_ids:
            link = link_map.get(str(link_id))
            if link is None:
                raise ValidationError(f"missing_link_reference:domains:{domain}:{link_id}")
            if link["domain"] != domain:
                raise ValidationError(f"domain_mismatch:domains:{domain}:{link_id}")
        expected_hosts = sorted({
            link_map[str(link_id)]["host"] for link_id in link_ids if str(link_id) in link_map
        })
        if sorted(domain_row.get("hosts") or []) != expected_hosts:
            raise ValidationError(f"host_mismatch:domains:{domain}")
        expected_operator_names = sorted({
            operator_map[str(operator_id)]["operator_name"]
            for operator_id in operator_ids if str(operator_id) in operator_map
        })
        if sorted(domain_row.get("operator_names") or []) != expected_operator_names:
            raise ValidationError(f"operator_names_mismatch:domains:{domain}")
    flattened_domains = {
        link["domain"] for link in link_map.values()
    }
    if flattened_domains != domain_names:
        raise ValidationError(
            f"missing_domain_aggregate:{sorted(flattened_domains ^ domain_names)[0]}"
        )
    if int(counts.get("directory_operators") or 0) != len(operator_map):
        raise ValidationError("count_mismatch:directory_operators")
    declared_total = tables.get("operator_directory", {}).get("declared_total")
    if declared_total is not None and int(declared_total) != len(operator_map):
        raise ValidationError("directory_total_mismatch")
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
                    f"unusual_drop:{key}:previous={prev_value}:current={new_value}:ratio={drop}"
                )
            if new_value < prev_value:
                warnings.append(f"count_decreased:{key}:{prev_value}->{new_value}")
    return warnings


# ---------------------------------------------------------------------------
# Changes between snapshots
# ---------------------------------------------------------------------------

def _operator_summary(operator: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "operator_id": operator.get("operator_id"),
        "operator_name": operator.get("operator_name"),
        "profile_slug": operator.get("profile_slug"),
        "general": sorted({
            str(item.get("key") or item.get("raw") or "")
            for item in operator.get("general_licences") or []
        }),
        "specific": sorted({
            str(item.get("key") or item.get("raw") or "")
            for item in operator.get("specific_licences") or []
        }),
        "brands": sorted({
            str(item) for item in operator.get("brand_names") or [] if str(item or "")
        }),
        "website_status": operator.get("website_status"),
        "domains": sorted(
            (
                str(item.get("domain") or ""),
                str(item.get("host") or ""),
                str(item.get("path") or ""),
                str(item.get("query") or ""),
            )
            for item in operator.get("domains") or []
        ),
        "societal_resolutions": sorted({
            "|".join([
                str(item.get("date") or ""),
                str(item.get("description") or ""),
                "|".join(sorted(item.get("document_urls") or [])),
            ])
            for item in operator.get("societal_resolutions") or []
        }),
        "licence_resolutions": sorted({
            "|".join([
                str(item.get("date") or ""),
                str(item.get("description") or ""),
                "|".join(sorted(item.get("document_urls") or [])),
            ])
            for item in operator.get("licence_and_technical_resolutions") or []
        }),
        "review_reasons": sorted(operator.get("review_reasons") or []),
    }


def compute_spain_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
    prev_ops = {
        str(item.get("operator_id") or ""): _operator_summary(item)
        for item in previous.get("operators") or []
        if item.get("operator_id")
    }
    new_ops = {
        str(item.get("operator_id") or ""): _operator_summary(item)
        for item in current.get("operators") or []
        if item.get("operator_id")
    }
    prev_domains = {
        str(item.get("domain") or ""): {
            "operator_ids": sorted(item.get("operator_ids") or []),
            "operator_count": int(item.get("operator_count") or 0),
            "link_count": int(item.get("link_count") or 0),
        }
        for item in previous.get("domains") or []
        if item.get("domain")
    }
    new_domains = {
        str(item.get("domain") or ""): {
            "operator_ids": sorted(item.get("operator_ids") or []),
            "operator_count": int(item.get("operator_count") or 0),
            "link_count": int(item.get("link_count") or 0),
        }
        for item in current.get("domains") or []
        if item.get("domain")
    }
    prev_links = {
        (operator_id, domain)
        for operator_id, summary in prev_ops.items()
        for domain in summary["domains"]
    }
    new_links = {
        (operator_id, domain)
        for operator_id, summary in new_ops.items()
        for domain in summary["domains"]
    }
    licence_changes: List[Dict[str, Any]] = []
    brand_changes: List[Dict[str, Any]] = []
    website_status_changes: List[Dict[str, Any]] = []
    societal_added: List[Dict[str, Any]] = []
    societal_removed: List[Dict[str, Any]] = []
    licence_res_added: List[Dict[str, Any]] = []
    licence_res_removed: List[Dict[str, Any]] = []
    for operator_id in sorted(set(prev_ops) & set(new_ops)):
        before, after = prev_ops[operator_id], new_ops[operator_id]
        if before["general"] != after["general"] or before["specific"] != after["specific"]:
            licence_changes.append({
                "operator_id": operator_id,
                "operator_name": after["operator_name"],
                "general_from": before["general"],
                "general_to": after["general"],
                "specific_from": before["specific"],
                "specific_to": after["specific"],
            })
        if before["brands"] != after["brands"]:
            brand_changes.append({
                "operator_id": operator_id,
                "operator_name": after["operator_name"],
                "from": before["brands"],
                "to": after["brands"],
            })
        if before["website_status"] != after["website_status"]:
            website_status_changes.append({
                "operator_id": operator_id,
                "operator_name": after["operator_name"],
                "from": before["website_status"],
                "to": after["website_status"],
            })
        for added in sorted(set(after["societal_resolutions"]) - set(before["societal_resolutions"])):
            societal_added.append({
                "operator_id": operator_id,
                "operator_name": after["operator_name"],
                "resolution": added,
            })
        for removed in sorted(set(before["societal_resolutions"]) - set(after["societal_resolutions"])):
            societal_removed.append({
                "operator_id": operator_id,
                "operator_name": after["operator_name"],
                "resolution": removed,
            })
        for added in sorted(set(after["licence_resolutions"]) - set(before["licence_resolutions"])):
            licence_res_added.append({
                "operator_id": operator_id,
                "operator_name": after["operator_name"],
                "resolution": added,
            })
        for removed in sorted(set(before["licence_resolutions"]) - set(after["licence_resolutions"])):
            licence_res_removed.append({
                "operator_id": operator_id,
                "operator_name": after["operator_name"],
                "resolution": removed,
            })
    added_ops = [
        {"operator_id": operator_id, "operator_name": new_ops[operator_id]["operator_name"]}
        for operator_id in sorted(set(new_ops) - set(prev_ops))
    ]
    removed_ops = [
        {"operator_id": operator_id, "operator_name": prev_ops[operator_id]["operator_name"]}
        for operator_id in sorted(set(prev_ops) - set(new_ops))
    ]
    added_links = [
        {
            "operator_id": operator_id,
            "operator_name": new_ops.get(operator_id, {}).get("operator_name"),
            "domain": list(domain),
        }
        for operator_id, domain in sorted(new_links - prev_links)
        if operator_id in new_ops
    ]
    removed_links = [
        {
            "operator_id": operator_id,
            "operator_name": prev_ops.get(operator_id, {}).get("operator_name"),
            "domain": list(domain),
        }
        for operator_id, domain in sorted(prev_links - new_links)
        if operator_id in prev_ops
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
        "operators_added": len(added_ops),
        "operators_added_records": added_ops[:100],
        "operators_removed": len(removed_ops),
        "operators_removed_records": removed_ops[:100],
        "licence_changes": licence_changes[:100],
        "licence_change_count": len(licence_changes),
        "brand_changes": brand_changes[:100],
        "brand_change_count": len(brand_changes),
        "website_status_changes": website_status_changes[:100],
        "website_status_change_count": len(website_status_changes),
        "societal_resolutions_added": societal_added[:100],
        "societal_resolutions_added_count": len(societal_added),
        "societal_resolutions_removed": societal_removed[:100],
        "societal_resolutions_removed_count": len(societal_removed),
        "licence_resolutions_added": licence_res_added[:100],
        "licence_resolutions_added_count": len(licence_res_added),
        "licence_resolutions_removed": licence_res_removed[:100],
        "licence_resolutions_removed_count": len(licence_res_removed),
        "domain_links_added": added_links[:100],
        "domain_links_added_count": len(added_links),
        "domain_links_removed": removed_links[:100],
        "domain_links_removed_count": len(removed_links),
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
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_spain_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    filter_meta = index.get("filter") or {}
    lines: List[str] = [
        "DGOJ (Spain) National Online Operator Register — General and Specific Licences",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', SPAIN_DGOJ_REGISTER_URL)}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "Scope: " + ", ".join(
            f"{key}={value}" for key, value in sorted(filter_meta.items())
            if not isinstance(value, dict)
        ),
        "",
        "OPERATORS, LICENCES AND RESOLUTIONS",
        "",
    ]
    for operator in index.get("operators") or []:
        phishing = operator.get("phishing_alert") or {}
        auth = operator.get("advertising_authorization") or {}
        lines.append(
            f"{operator.get('operator_id', '')} | {operator.get('operator_name', '')} | "
            f"slug={operator.get('profile_slug', '')} | "
            f"website_status={operator.get('website_status', '')} | "
            f"domains={len(operator.get('domain_names') or [])} | "
            f"brands={','.join(operator.get('brand_names') or []) or '-'} | "
            f"phishing={phishing.get('status', '')} | "
            f"advertising={auth.get('status', '')} | "
            f"resolutions={operator.get('resolution_count', 0)} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        if operator.get("profile_url"):
            lines.append(f"  Profile: {operator.get('profile_url')}")
        for group_label, group_key in (
            ("General licence", "general_licences"),
            ("Specific licence", "specific_licences"),
        ):
            for licence in operator.get(group_key) or []:
                suffix = (
                    f" | document={licence.get('document_url')}"
                    if licence.get("document_url")
                    else ""
                )
                lines.append(
                    f"  {group_label}: {licence.get('raw', '')} "
                    f"[{licence.get('key', '')}] ({licence.get('english', '')}){suffix}"
                )
        for domain in operator.get("domains") or []:
            lines.append(
                f"  Domain: {domain.get('raw', '')} "
                f"[host={domain.get('host', '')} domain={domain.get('domain', '')} "
                f"path={domain.get('path', '')} query={domain.get('query', '')} "
                f"link={domain.get('link_id', '')}]"
            )
        if operator.get("website_note"):
            lines.append(f"  Website note: {operator.get('website_note')}")
        if operator.get("brand_names"):
            lines.append(
                "  Brands: " + ", ".join(operator.get("brand_names") or [])
            )
        for resolution in operator.get("societal_resolutions") or []:
            lines.append(
                f"  Societal resolution: {resolution.get('date') or '?'} | "
                f"{resolution.get('description', '')} | "
                f"docs={','.join(resolution.get('document_urls') or []) or '-'}"
            )
        for resolution in operator.get("licence_and_technical_resolutions") or []:
            lines.append(
                f"  Licence/technical resolution: {resolution.get('date') or '?'} | "
                f"{resolution.get('description', '')} | "
                f"docs={','.join(resolution.get('document_urls') or []) or '-'}"
            )
        lines.append("")

    lines.extend(["DOMAINS", ""])
    if not index.get("domains"):
        lines.append("none")
    for domain in index.get("domains") or []:
        lines.append(
            f"{domain.get('domain', '')} | operators={domain.get('operator_count', 0)} | "
            f"links={domain.get('link_count', 0)} | "
            f"hosts={','.join(domain.get('hosts') or [])} | "
            f"multi_operator={str(bool(domain.get('is_multi_operator'))).lower()} | "
            f"operator_names={'; '.join(domain.get('operator_names') or [])}"
        )
    lines.append("")

    lines.extend(["SCOPE FILTER SUMMARY", ""])
    lines.append(
        "Included scope: " + ", ".join(filter_meta.get("included_scope") or [])
    )
    lines.append(
        "Excluded scope: " + ", ".join(filter_meta.get("excluded_scope") or [])
    )
    lines.append(
        f"Directory pages: {filter_meta.get('directory_pages', 0)} | "
        f"Declared total: {filter_meta.get('declared_total', 0)} | "
        f"Included operators: {filter_meta.get('included_operators', 0)}"
    )
    for group, values in sorted(
        (index.get("status_counts", {}).get("licence_categories", {}) or {}).items()
    ):
        if isinstance(values, dict):
            lines.append(f"  {group}:")
            for label, value in sorted(values.items()):
                lines.append(f"    {label}: {value}")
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
                f"spain {label}: rate limited, retrying in {delay:.1f}s",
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
                raise SourceUnavailable(f"http_{status}:{label}") from exc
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


def fetch_spain_payload(
    *,
    source_url: str = SPAIN_DGOJ_REGISTER_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch the paginated directory and every linked operator profile."""
    retrieved_at = _iso(_now_utc())
    requests_meta: List[Dict[str, Any]] = []
    directory_pages: List[Dict[str, Any]] = []
    parsed_pages: List[Dict[str, Any]] = []
    listed_operators: List[Dict[str, Any]] = []

    def fetch_page(page_number: int, url: str) -> None:
        payload, headers, status = _fetch_html_with_retries(
            url,
            timeout=timeout,
            max_retries=max_retries,
            label=f"directory:page:{page_number}",
        )
        html_text = payload.decode("utf-8", errors="replace")
        try:
            parsed = parse_spain_directory_html(
                html_text, source_url=url, page_number=page_number
            )
        except ValidationError as exc:
            raise SourceUnavailable(f"invalid_directory_page:{page_number}:{exc}") from exc
        sha = _sha256_bytes(payload)
        entry = {
            "page_number": page_number,
            "url": url,
            "html": html_text,
            "sha256": sha,
            "byte_length": len(payload),
            "content_type": headers.get("content-type"),
            "http_status": status,
        }
        directory_pages.append(entry)
        parsed_pages.append(parsed)
        requests_meta.append({
            "kind": "directory_page",
            "page_number": page_number,
            "url": url,
            "status": "ok",
            "http_status": status,
            "sha256": sha,
            "byte_length": len(payload),
        })

    first_url = source_url
    fetch_page(0, first_url)
    total_pages = int(parsed_pages[0].get("total_pages") or 1)
    declared_total = parsed_pages[0].get("displayed_total")
    for page_number in range(1, max(1, total_pages)):
        if request_delay > 0:
            time.sleep(request_delay)
        fetch_page(page_number, _page_url(source_url, page_number))
    seen_slugs: set = set()
    for page in sorted(parsed_pages, key=lambda item: int(item["page_number"])):
        if declared_total is not None and page.get("displayed_total") is not None:
            if int(page["displayed_total"]) != int(declared_total):
                raise SourceUnavailable("directory_total_changed")
        for row in page["operators"]:
            if row["profile_slug"] in seen_slugs:
                raise SourceUnavailable(
                    f"duplicate_operator_link:{row['profile_slug']}"
                )
            seen_slugs.add(row["profile_slug"])
            listed_operators.append(row)
    if declared_total is not None and len(listed_operators) != int(declared_total):
        raise SourceUnavailable(
            "incomplete_directory_pagination:"
            f"declared={declared_total}:parsed={len(listed_operators)}"
        )
    profiles: Dict[str, Dict[str, Any]] = {}
    for row in listed_operators:
        if request_delay > 0:
            time.sleep(request_delay)
        slug = row["profile_slug"]
        profile_url = row["profile_url"]
        payload, headers, status = _fetch_html_with_retries(
            profile_url,
            timeout=timeout,
            max_retries=max_retries,
            label=f"profile:{slug}",
        )
        html_text = payload.decode("utf-8", errors="replace")
        if "node--type-operator" not in html_text:
            raise SourceUnavailable(f"unexpected_response:profile:{slug}")
        sha = _sha256_bytes(payload)
        profiles[slug] = {
            "slug": slug,
            "url": profile_url,
            "html": html_text,
            "sha256": sha,
            "byte_length": len(payload),
            "content_type": headers.get("content-type"),
            "http_status": status,
        }
        requests_meta.append({
            "kind": "operator_profile",
            "slug": slug,
            "url": profile_url,
            "status": "ok",
            "http_status": status,
            "sha256": sha,
            "byte_length": len(payload),
        })
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "directory": {
            "pages": directory_pages,
        },
        "profiles": profiles,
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


def _raw_directory_page_items(raw_payload: Any) -> List[Tuple[int, str, str]]:
    """Best-effort extraction of raw page HTML for raw artifact writing."""
    if not isinstance(raw_payload, dict):
        return []
    source_url = _clean_text(raw_payload.get("source_url")) or SPAIN_DGOJ_REGISTER_URL
    try:
        entries = _normalize_directory_pages(raw_payload, source_url=source_url)
    except ValidationError:
        return []
    return [
        (int(entry["page_number"]), str(entry["url"]), str(entry["html"]))
        for entry in entries
    ]


def _raw_profile_items(raw_payload: Any) -> List[Tuple[str, str, str]]:
    if not isinstance(raw_payload, dict):
        return []
    source_url = _clean_text(raw_payload.get("source_url")) or SPAIN_DGOJ_REGISTER_URL
    try:
        entries = _normalize_profile_entries(raw_payload, source_url=source_url)
    except ValidationError:
        return []
    return [
        (str(entry["slug"]), str(entry["url"]), str(entry["html"]))
        for entry in entries
    ]


def _write_raw_artifacts(staging_dir: Path, raw_payload: Dict[str, Any]) -> None:
    raw_dir = staging_dir / "raw"
    directory_dir = raw_dir / "directory"
    profiles_dir = raw_dir / "profiles"
    directory_dir.mkdir(parents=True, exist_ok=True)
    profiles_dir.mkdir(parents=True, exist_ok=True)
    directory_meta: Dict[str, Any] = {}
    for page_number, url, html_text in _raw_directory_page_items(raw_payload):
        filename = f"page_{page_number}.html"
        (directory_dir / filename).write_text(html_text, encoding="utf-8")
        directory_meta[str(page_number)] = {
            "page_number": page_number,
            "url": url,
            "file": f"directory/{filename}",
        }
    _atomic_write_json(raw_dir / "directory.json", directory_meta)
    profiles_meta: Dict[str, Any] = {}
    for slug, url, html_text in _raw_profile_items(raw_payload):
        safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", slug) or "profile"
        filename = f"{safe_slug}.html"
        (profiles_dir / filename).write_text(html_text, encoding="utf-8")
        profiles_meta[slug] = {
            "slug": slug,
            "url": url,
            "file": f"profiles/{filename}",
        }
    _atomic_write_json(raw_dir / "profiles.json", profiles_meta)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_spain_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = SPAIN_DGOJ_REGISTER_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a Spain DGOJ register snapshot."""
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
            raw_payload = fetch_spain_payload(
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
        source = parse_spain_source_payload(raw_payload, now=retrieved_dt)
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

    content_hash, component_hashes = compute_spain_content_hash(source)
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
        index = build_spain_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_spain_register(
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
    changes = compute_spain_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/spain_register.json"
    txt_rel = f"{snapshot_ref}/spain_register.txt"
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
        _atomic_write_json(staging_dir / "spain_register.json", index)
        _atomic_write_text(
            staging_dir / "spain_register.txt",
            render_spain_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "spain_register.json")
        if (
            not staged_index
            or len(staged_index.get("operators") or [])
            != len(index.get("operators") or [])
            or len(staged_index.get("domains") or [])
            != len(index.get("domains") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "spain_register.txt").read_text(encoding="utf-8")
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
            "Scrape the DGOJ national online operator directory and profiles, "
            "preserving general/specific licences, domains and resolutions."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/spain)",
    )
    parser.add_argument("--source-url", default=SPAIN_DGOJ_REGISTER_URL)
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
        help="Store downloaded directory and profile HTML inside the snapshot",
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
        summary = refresh_spain_register(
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
