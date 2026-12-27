"""Coljuegos Colombia (CO) online gambling concessions register flow.

Follows ``igaming-licence-sources.md`` for the Colombia direction:

* Read the official Coljuegos page "Operadores de Juegos Online Autorizados
  por Coljuegos" at ``www.coljuegos.gov.co``. The page is server-rendered and
  contains one operator table with the columns row number, ``Empresa``,
  ``Sitio Web``, ``Contrato`` and ``Línea de atención``.
* Preserve every published online concession row with its holder name,
  contract number, raw contract text and contract document URL, primary
  licensed website(s), normalized URL components (scheme, host/subdomain,
  www-stripped domain, path, query and fragment), contact/customer-service text
  and links, and source row index.
* Only links published in the ``Sitio Web`` column become licensed operator
  websites/domains. Links in ``Línea de atención`` are preserved separately
  as contact links; social, blog, email and support links are never treated as
  operator websites. Missing or invalid website/contract-document values are
  warned about and sent to review rather than guessed.
* Preserve the published spelling of malformed or unusual values (for example
  ``BEXT``, ``GLOBAL VITXO S.A.S.`` / ``mryoker.co``, ``Contrato C2261``,
  ``Contrato C2293``, split anchors such as ``Contrato 1895 -B`` + ``etsson``
  and ``Contrato 2229 - Bwin`` + ``S.A.S``, and
  ``Contrato 2240 -Games and Betting S.A.S``).
* Stage and validate every run before publishing; keep run ID, original URL,
  UTC retrieval time, content hashes, parser version and snapshot reference in
  a manifest. Repeated identical canonical reads update observation time
  without creating duplicate snapshots, and failures leave the previous
  published snapshot intact.

Outputs under ``data/regulatory/colombia/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/colombia_register.json``
    Full operator/concession/website/domain index.
``snapshots/<snapshot_id>/colombia_register.txt``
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

INDEX_SCHEMA = "colombia_register/1"
MANIFEST_SCHEMA = "colombia_refresh_manifest/1"
PARSER_VERSION = "colombia_register_parser/1"
SOURCE_ID = "colombia_coljuegos"
SOURCE_CODE = "CO"
SOURCE_NAME = "Coljuegos (Colombia)"
JURISDICTION = "Colombia"

COLOMBIA_COLJUEGOS_URL = (
    "https://www.coljuegos.gov.co/publicaciones/301841/juegosonline/"
)
COLOMBIA_REGISTER_URL = COLOMBIA_COLJUEGOS_URL
COLOMBIA_SOURCE_URL = COLOMBIA_COLJUEGOS_URL
REGISTER_PAGE_URL = COLOMBIA_COLJUEGOS_URL

INCLUDED_SCOPE = ("coljuegos_online_gambling_concessions",)
EXCLUDED_SCOPE = (
    "coljuegos_land_based_gambling_registers",
    "lottery_and_chance_operators",
)
PAGE_KINDS = ("operator_page",)
REQUIRED_PAGE_KINDS = PAGE_KINDS
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/colombia")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
_DROP_CHECK_KEYS = (
    "operators",
    "licences",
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
    "coljuegos.gov.co",
    "www.coljuegos.gov.co",
}
_SOCIAL_DOMAINS = {
    "facebook.com", "fb.com", "instagram.com", "twitter.com", "x.com",
    "tiktok.com", "youtube.com", "youtu.be", "linkedin.com", "t.me",
    "telegram.me", "telegram.org", "whatsapp.com", "wa.me", "snapchat.com",
    "pinterest.com", "threads.net", "reddit.com",
}
_URL_SHORTENER_DOMAINS = {
    "bit.ly", "tinyurl.com", "goo.gl", "t.co", "ow.ly", "cutt.ly",
    "linktr.ee", "rb.gy", "shorturl.at",
}
_BLOG_HOST_LABELS = {"blog", "blogs", "news"}
_CONTACT_HOST_LABELS = {
    "support", "help", "ayuda", "soporte", "contacto", "contact",
    "chat", "servicio", "atencion", "atencionalcliente", "customercare",
}
_SUPPORT_HOST_DOMAINS = {
    "zendesk.com", "custhelp.com", "freshdesk.com", "intercom.help",
    "helpshift.com", "livechatinc.com", "tawk.to",
}
_BLOG_OR_CONTACT_PATH_MARKERS = (
    "/blog", "/contact", "/contacto", "/soporte", "/ayuda", "/atencion",
    "/chat", "/support", "/help", "/customer",
)
_LINK_TEXT_CONTACT_MARKERS = (
    "chat", "soporte", "support", "contacto", "contact", "ayuda", "help",
    "whatsapp", "telegram", "formulario", "pqr", "línea", "linea",
)
_LINK_TEXT_BLOG_MARKERS = ("blog", "noticias", "news")
_LINK_TEXT_SOCIAL_MARKERS = (
    "instagram", "facebook", "twitter", "tiktok", "tik tok", "youtube",
    "linkedin", "redes sociales", "red social", "canal de telegram",
)
_EMAIL_RE = re.compile(
    r"(?<![\w.+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)
_PHONE_RE = re.compile(
    r"(?<![\w)])(?:\+?\(?\d[\d\s().\u2013\u2014-]{5,}\d)"
)
_CONTRACT_NUMBER_RE = re.compile(
    r"\bContrato\s*(?:N[°ºo]\.?\s*)?([A-Za-z]?\d+[A-Za-z0-9-]*)",
    re.IGNORECASE,
)
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
    "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
    "pre", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
    "ul",
}


class SourceUnavailable(RuntimeError):
    """Raised when the Colombia source page cannot be fetched."""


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


def _strip_accents(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _normalize_party_name(value: Any) -> str:
    text = _strip_accents(value).casefold()
    text = re.sub(r"&", " and ", text)
    text = re.sub(r"[^0-9a-z]+", " ", text)
    return _clean_text(text)


def _header_key(value: Any) -> str:
    text = _clean_text(_strip_accents(value)).casefold()
    if not text:
        return "row_number"
    if "empresa" in text:
        return "company"
    if "sitio web" in text or text in {"web", "website"}:
        return "website"
    if "contrato" in text:
        return "contract"
    if "linea de atencion" in text or "atencion" in text:
        return "contact"
    return "other"


def _parse_slash_date(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            date.fromisoformat(text)
        except ValueError:
            return None
        return text
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if not match:
        return None
    day, month, year = map(int, match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _normalize_website_url(
    raw_value: Any,
    *,
    base_url: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    raw_text = _clean_text(raw_value)
    if not raw_text:
        return None
    lowered = raw_text.casefold()
    if lowered.startswith(("mailto:", "tel:", "javascript:", "data:")):
        return None
    candidate = raw_text
    if candidate.startswith("//"):
        candidate = "https:" + candidate
    elif base_url and not candidate.startswith(("http://", "https://")):
        if candidate.startswith("/"):
            candidate = urljoin(base_url, candidate)
        elif "." in candidate.split("/", 1)[0] and not candidate.startswith("www."):
            candidate = "https://" + candidate
        elif candidate.startswith("www."):
            candidate = "https://" + candidate
        else:
            candidate = urljoin(base_url, candidate)
    elif not candidate.startswith(("http://", "https://")):
        candidate = "https://" + candidate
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
    host = hostname.lower().rstrip(".")
    if host and any(ord(ch) > 127 for ch in host):
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    if not host or any(ch.isspace() for ch in host) or "." not in host:
        return None
    if "@" in host:
        return None
    domain = host[4:] if host.startswith("www.") else host
    if not domain:
        return None
    subdomain = host[: -(len(domain) + 1)] if host.endswith("." + domain) else ""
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


def _affiliated(host: str, domains: Sequence[str]) -> bool:
    for value in domains:
        domain = _clean_text(value).lower().strip(".")
        if not domain:
            continue
        if host == domain or host.endswith("." + domain):
            return True
    return False


def _link_exclusion_reason(
    normalized: Dict[str, Any],
    *,
    link_text: str,
) -> Optional[str]:
    host = normalized["host"]
    domain = normalized["domain"]
    path = normalized["path"].casefold()
    text = _clean_text(link_text).casefold()
    if domain in _SOCIAL_DOMAINS or _affiliated(host, sorted(_SOCIAL_DOMAINS)):
        return "social"
    if _affiliated(host, sorted(_URL_SHORTENER_DOMAINS)):
        return "shortener"
    host_labels = host.split(".")
    # ``domain`` is the www-stripped host rather than the registrable domain,
    # so inspect labels before the public suffix/TLD part for subdomain markers.
    subdomain_labels = set(host_labels[:-2])
    if subdomain_labels & _BLOG_HOST_LABELS:
        return "blog"
    if any(marker in path for marker in ("/blog", "/noticias", "/news")):
        return "blog"
    if any(marker in text for marker in _LINK_TEXT_BLOG_MARKERS):
        return "blog"
    if any(marker in text for marker in _LINK_TEXT_SOCIAL_MARKERS):
        return "social"
    if subdomain_labels & _CONTACT_HOST_LABELS:
        return "contact"
    if any(marker in path for marker in _BLOG_OR_CONTACT_PATH_MARKERS):
        return "contact"
    if _EMAIL_RE.search(text):
        return "email"
    return None


def _extract_contract_number(contract_text: Any) -> Tuple[Optional[str], Optional[str]]:
    text = _clean_text(contract_text)
    match = _CONTRACT_NUMBER_RE.search(text)
    if not match:
        return None, None
    raw_token = match.group(1)
    return raw_token.upper(), raw_token


# ---------------------------------------------------------------------------
# Lightweight HTML DOM parser
# ---------------------------------------------------------------------------

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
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
    og_url = None
    for link in _find_all(root, "link"):
        rel = link.get("rel").casefold().split()
        if "canonical" in rel and link.get("href"):
            canonical = link.get("href").strip()
    for meta_node in _find_all(root, "meta"):
        key = (meta_node.get("property") or meta_node.get("name") or "").casefold()
        if key == "description" and meta_node.get("content"):
            description = _clean_text(meta_node.get("content")) or None
        if key == "og:url" and meta_node.get("content"):
            og_url = meta_node.get("content").strip()
    return {
        "title": title,
        "canonical_url": canonical,
        "og_url": og_url,
        "description": description,
    }


def _extract_links(node: _HtmlNode, *, base_url: str) -> List[Dict[str, str]]:
    links: List[Dict[str, str]] = []
    for anchor in _find_all(node, "a"):
        href_raw = _clean_text(anchor.get("href"))
        link_text = _node_text(anchor)
        if not href_raw and not link_text:
            continue
        resolved = href_raw
        if href_raw and not href_raw.casefold().startswith(
            ("mailto:", "tel:", "javascript:", "data:")
        ):
            lowered = href_raw.casefold()
            if lowered.startswith("//"):
                resolved = "https:" + href_raw
            elif base_url:
                resolved = urljoin(base_url, href_raw)
        links.append({
            "link_text": link_text,
            "href_raw": href_raw,
            "resolved_href": resolved,
        })
    return links


def _extract_contact_details(
    cell: _HtmlNode,
    *,
    base_url: str,
    website_domains: Sequence[str],
) -> Dict[str, Any]:
    raw_text = _node_text(cell)
    links: List[Dict[str, Any]] = []
    emails: List[str] = []
    seen_emails: set = set()

    def add_email(value: Any) -> None:
        email = _clean_text(value).strip(".,;:()[]<>")
        if not email or "@" not in email:
            return
        key = email.casefold()
        if key in seen_emails:
            return
        seen_emails.add(key)
        emails.append(email)

    for match in _EMAIL_RE.finditer(raw_text):
        add_email(match.group(1))

    for link in _extract_links(cell, base_url=base_url):
        href_raw = link["href_raw"]
        link_text = link["link_text"]
        resolved = link["resolved_href"]
        normalized = None
        if not href_raw.casefold().startswith(
            ("mailto:", "tel:", "javascript:", "data:")
        ):
            normalized = _normalize_website_url(
                resolved or link_text, base_url=base_url
            )
        classification = "other"
        email_value = None
        if href_raw.casefold().startswith("mailto:"):
            classification = "email"
            email_value = href_raw.split(":", 1)[1].split("?", 1)[0]
            add_email(email_value)
        elif _EMAIL_RE.search(link_text) or (
            href_raw and "@" in urlsplit(resolved or "").netloc
        ):
            classification = "email"
            if _EMAIL_RE.search(link_text):
                email_value = _EMAIL_RE.search(link_text).group(1)
            elif normalized and "@" in (href_raw or ""):
                email_value = _clean_text(href_raw).split("://", 1)[-1]
            add_email(email_value)
        elif href_raw.casefold().startswith("tel:"):
            classification = "phone"
        elif normalized is not None:
            host = normalized["host"]
            path = normalized["path"].casefold()
            text_lower = link_text.casefold()
            if (
                _affiliated(host, sorted(_SOCIAL_DOMAINS))
                or any(marker in text_lower for marker in _LINK_TEXT_SOCIAL_MARKERS)
            ):
                classification = "social"
            elif _affiliated(host, sorted(_URL_SHORTENER_DOMAINS)):
                if "whatsapp" in text_lower or "wa.me" in text_lower:
                    classification = "whatsapp"
                elif "telegram" in text_lower:
                    classification = "telegram"
                else:
                    classification = "contact"
            elif (
                any(marker in path for marker in ("/blog", "/noticias", "/news"))
                or "blog" in text_lower
            ):
                classification = "blog"
            elif _affiliated(host, website_domains):
                classification = "official_website"
            elif (
                any(label in set(host.split(".")[:-2]) for label in _CONTACT_HOST_LABELS)
                or _affiliated(host, sorted(_SUPPORT_HOST_DOMAINS))
                or any(
                    marker in path
                    for marker in ("/chat", "/support", "/help", "/contact", "/atencion")
                )
                or any(marker in text_lower for marker in _LINK_TEXT_CONTACT_MARKERS)
            ):
                classification = "customer_service"
            else:
                classification = "other"
        elif href_raw:
            classification = "other"
        links.append({
            "link_text": link_text,
            "href_raw": href_raw,
            "url": (
                normalized["url"] if normalized is not None
                else (_clean_text(resolved or href_raw) or None)
            ),
            "classification": classification,
            "email": email_value,
            "scheme": normalized["scheme"] if normalized else None,
            "host": normalized["host"] if normalized else None,
            "domain": normalized["domain"] if normalized else None,
            "path": normalized["path"] if normalized else "",
            "query": normalized["query"] if normalized else "",
            "fragment": normalized["fragment"] if normalized else "",
        })

    phones: List[str] = []
    seen_phones: set = set()
    for match in _PHONE_RE.finditer(raw_text):
        phone = _clean_text(match.group(0))
        digit_count = sum(ch.isdigit() for ch in phone)
        if digit_count < 7 or "@" in phone:
            continue
        key = re.sub(r"\D+", "", phone)
        if key in seen_phones:
            continue
        seen_phones.add(key)
        phones.append(phone)

    return {
        "contact_text": raw_text,
        "contact_raw": raw_text,
        "contact_links": links,
        "contact_link_count": len(links),
        "contact_emails": emails,
        "contact_phones": phones,
    }


def _parse_website_cell(
    cell: Optional[_HtmlNode],
    *,
    base_url: str,
    operator_name: str,
    context: str,
    warnings: List[str],
    review_reasons: List[str],
) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, Any]], str]:
    if cell is None:
        warnings.append(f"missing_websites:{context}")
        review_reasons.append("missing_websites")
        return [], [], [], "no_websites_published"
    raw_text = _node_text(cell)
    links = _extract_links(cell, base_url=base_url)
    invalid_websites: List[str] = []
    excluded_links: List[Dict[str, Any]] = []
    websites: List[Dict[str, Any]] = []
    seen_signatures: set = set()

    candidates: List[Dict[str, str]] = []
    if links:
        for link in links:
            display = link["link_text"] or link["href_raw"]
            raw_url = link["resolved_href"] or link["link_text"]
            if not _clean_text(raw_url):
                if _clean_text(display):
                    raw_url = display
                else:
                    warnings.append(f"empty_website_value:{context}")
                    review_reasons.append("empty_website_value")
                    continue
            candidates.append({
                "website_raw": display,
                "link_text": link["link_text"],
                "href_raw": link["href_raw"],
                "raw_url": raw_url,
            })
    else:
        # Some saved fixtures publish the website as plain cell text.
        candidates.extend(
            {
                "website_raw": token,
                "link_text": token,
                "href_raw": "",
                "raw_url": token,
            }
            for token in re.split(r"[\s,;]+", raw_text)
            if token.strip()
        )
        if not candidates and raw_text:
            candidates.append({
                "website_raw": raw_text,
                "link_text": raw_text,
                "href_raw": "",
                "raw_url": raw_text,
            })

    for candidate in candidates:
        website_raw = _clean_text(candidate["website_raw"])
        raw_url = _clean_text(candidate["raw_url"])
        if not raw_url:
            warnings.append(f"empty_website_value:{context}")
            review_reasons.append("empty_website_value")
            continue
        normalized = _normalize_website_url(raw_url, base_url=base_url)
        if normalized is None:
            invalid_websites.append(_clean_text(candidate["href_raw"]) or website_raw)
            warnings.append(
                f"invalid_website_value:{context}:{_clean_text(candidate['href_raw']) or website_raw}"
            )
            review_reasons.append("invalid_website_value")
            continue
        exclusion = _link_exclusion_reason(normalized, link_text=website_raw)
        if exclusion is not None:
            excluded_links.append({
                "website_raw": website_raw,
                "href_raw": candidate["href_raw"],
                "url": normalized["url"],
                "host": normalized["host"],
                "domain": normalized["domain"],
                "reason": exclusion,
            })
            warnings.append(
                f"excluded_non_website_link:{context}:{exclusion}:{normalized['url']}"
            )
            continue
        signature = (
            normalized["host"], normalized["path"], normalized["query"],
            normalized["fragment"],
        )
        if signature in seen_signatures:
            warnings.append(
                f"duplicate_website_value:{context}:{website_raw or normalized['url']}"
            )
            continue
        seen_signatures.add(signature)
        normalized.update({
            "website_raw": website_raw or normalized["url"],
            "link_text": candidate["link_text"],
            "href_raw": candidate["href_raw"],
        })
        websites.append(normalized)

    if websites:
        website_status = "websites_published"
    elif excluded_links:
        website_status = "excluded_non_website_links"
        review_reasons.append("no_licensed_website")
        warnings.append(f"missing_websites:{context}")
    elif invalid_websites:
        website_status = "invalid_websites"
        review_reasons.append("missing_websites")
        warnings.append(f"missing_websites:{context}")
    else:
        website_status = "no_websites_published"
        review_reasons.append("missing_websites")
        warnings.append(f"missing_websites:{context}")
    return websites, invalid_websites, excluded_links, website_status


def _parse_contract_cell(
    cell: Optional[_HtmlNode],
    *,
    base_url: str,
    operator_name: str,
    context: str,
    warnings: List[str],
    review_reasons: List[str],
) -> Dict[str, Any]:
    if cell is None:
        warnings.append(f"missing_contract:{context}")
        review_reasons.append("missing_contract")
        return {
            "contract_text": "",
            "contract_raw": "",
            "raw_contract_text": "",
            "contract_anchor_texts": [],
            "contract_number": None,
            "contract_number_raw": None,
            "contract_links": [],
            "contract_document_urls": [],
            "contract_document_url": None,
        }
    contract_text = _node_text(cell)
    links = _extract_links(cell, base_url=base_url)
    anchor_texts: List[str] = []
    seen_anchor: set = set()
    contract_links: List[Dict[str, Any]] = []
    document_urls: List[str] = []
    for link in links:
        anchor = _clean_text(link["link_text"])
        if anchor and anchor.casefold() not in seen_anchor:
            seen_anchor.add(anchor.casefold())
            anchor_texts.append(anchor)
        normalized = _normalize_website_url(
            link["resolved_href"] or link["href_raw"],
            base_url=base_url,
        )
        if normalized is None:
            if link["href_raw"]:
                warnings.append(
                    f"invalid_contract_document_url:{context}:{link['href_raw']}"
                )
                review_reasons.append("invalid_contract_document_url")
            continue
        host = normalized["host"]
        if host not in _OFFICIAL_HOSTS:
            warnings.append(
                f"unexpected_contract_document_host:{context}:{host}"
            )
            review_reasons.append("unexpected_contract_document_host")
        if normalized["url"] not in document_urls:
            document_urls.append(normalized["url"])
        contract_links.append({
            "anchor_text": anchor,
            "href_raw": link["href_raw"],
            "url": normalized["url"],
            "scheme": normalized["scheme"],
            "host": host,
            "domain": normalized["domain"],
            "path": normalized["path"],
            "query": normalized["query"],
            "fragment": normalized["fragment"],
        })
    contract_number, contract_number_raw = _extract_contract_number(contract_text)
    if not contract_text:
        warnings.append(f"missing_contract:{context}")
        review_reasons.append("missing_contract")
    elif contract_number is None:
        warnings.append(
            f"missing_contract_number:{context}:{contract_text}"
        )
        review_reasons.append("missing_contract_number")
    if not document_urls:
        warnings.append(f"missing_contract_document_url:{context}")
        review_reasons.append("missing_contract_document_url")
    return {
        "contract_text": contract_text,
        "contract_raw": contract_text,
        "raw_contract_text": contract_text,
        "contract_anchor_texts": anchor_texts,
        "contract_number": contract_number,
        "contract_number_raw": contract_number_raw,
        "contract_links": contract_links,
        "contract_document_urls": document_urls,
        "contract_document_url": document_urls[0] if document_urls else None,
    }


def _row_cells(row: _HtmlNode) -> List[_HtmlNode]:
    return [
        child for child in _element_children(row)
        if child.tag in {"td", "th"}
    ]


def _parse_operator_row(
    row: _HtmlNode,
    *,
    column_map: Dict[str, int],
    column_count: int,
    ordinal: int,
    source_url: str,
) -> Dict[str, Any]:
    cells = _row_cells(row)
    if len(cells) < column_count:
        cells = list(cells) + [None] * (column_count - len(cells))  # type: ignore[list-item]

    row_number_cell = cells[column_map.get("row_number", 0)]
    row_number_raw = _node_text(row_number_cell)
    number_match = re.search(r"\d+", row_number_raw)
    source_row_index = int(number_match.group(0)) if number_match else ordinal

    company_cell = cells[column_map.get("company", 1)]
    operator_name = _node_text(company_cell)
    if not operator_name:
        raise ValidationError(
            f"empty_identifier:operator_page:operator_name:{source_row_index}"
        )
    operator_name_normalized = _normalize_party_name(operator_name)
    if not operator_name_normalized:
        raise ValidationError(
            f"empty_identifier:operator_page:operator_name:{source_row_index}"
        )
    context = f"{operator_name}:{source_row_index}"
    warnings: List[str] = []
    review_reasons: List[str] = []

    website_cell = cells[column_map["website"]]
    websites, invalid_websites, excluded_links, website_status = _parse_website_cell(
        website_cell,
        base_url=source_url,
        operator_name=operator_name,
        context=context,
        warnings=warnings,
        review_reasons=review_reasons,
    )

    contract_cell = cells[column_map["contract"]]
    contract = _parse_contract_cell(
        contract_cell,
        base_url=source_url,
        operator_name=operator_name,
        context=context,
        warnings=warnings,
        review_reasons=review_reasons,
    )

    contact_cell = cells[column_map["contact"]]
    if contact_cell is None:
        contact = {
            "contact_text": "",
            "contact_raw": "",
            "contact_links": [],
            "contact_link_count": 0,
            "contact_emails": [],
            "contact_phones": [],
        }
        warnings.append(f"missing_contact_details:{context}")
        review_reasons.append("missing_contact_details")
    else:
        contact = _extract_contact_details(
            contact_cell,
            base_url=source_url,
            website_domains=[item["domain"] for item in websites],
        )
        if not contact["contact_text"] and not contact["contact_links"]:
            warnings.append(f"missing_contact_details:{context}")
            review_reasons.append("missing_contact_details")

    return {
        "entry_index": ordinal,
        "row_index": source_row_index,
        "source_row_index": source_row_index,
        "source_row_number_raw": row_number_raw,
        "operator_name": operator_name,
        "holder_name": operator_name,
        "operator_name_normalized": operator_name_normalized,
        "websites": websites,
        "invalid_websites": invalid_websites,
        "excluded_website_links": excluded_links,
        "website_status": website_status,
        **contract,
        **contact,
        "review_required": bool(review_reasons),
        "review_reasons": sorted(set(review_reasons)),
        "warnings": sorted(set(warnings)),
    }


def parse_colombia_operators_html(
    html: Any,
    *,
    source_url: str = COLOMBIA_COLJUEGOS_URL,
) -> Dict[str, Any]:
    html_text = _decode_html(html)
    if not html_text.strip():
        raise ValidationError("empty_page:operator_page")
    lowered = html_text.casefold()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        raise ValidationError("challenge_detected:operator_page")
    root = _parse_html(html_text)
    meta = _extract_page_meta(root)
    body_text = _node_text(root)

    page_warnings: List[str] = []
    visit_match = re.search(
        r"N[uú]mero de visitas a esta p[aá]gina\s+(\d+)",
        body_text,
        re.I,
    )
    publication_match = re.search(
        r"Fecha de publicaci[oó]n\s+(\d{1,2}/\d{1,2}/\d{4})",
        body_text,
        re.I,
    )
    modification_match = re.search(
        r"[UÚ]ltima modificaci[oó]n\s+(\d{1,2}/\d{1,2}/\d{4})",
        body_text,
        re.I,
    )
    radicado_match = re.search(
        r"Radicado\s+N[°ºo]?\.?\s*([A-Za-z0-9-]+)",
        body_text,
        re.I,
    )
    visit_count = int(visit_match.group(1)) if visit_match else None
    publication_date_text = (
        _clean_text(publication_match.group(1)) if publication_match else None
    )
    publication_date = (
        _parse_slash_date(publication_date_text) if publication_date_text else None
    )
    last_modified_text = (
        _clean_text(modification_match.group(1)) if modification_match else None
    )
    last_modified_date = (
        _parse_slash_date(last_modified_text) if last_modified_text else None
    )
    radicado = _clean_text(radicado_match.group(1)) if radicado_match else None
    if publication_date_text and publication_date is None:
        page_warnings.append("invalid_publication_date")
    if last_modified_text and last_modified_date is None:
        page_warnings.append("invalid_last_modified_date")
    if not publication_date_text:
        page_warnings.append("missing_publication_date")
    if not last_modified_text:
        page_warnings.append("missing_last_modified_date")
    if not radicado:
        page_warnings.append("missing_radicado")
    if not meta.get("title"):
        page_warnings.append("missing_title")

    matching_table: Optional[_HtmlNode] = None
    matching_header_row: Optional[_HtmlNode] = None
    matching_column_map: Dict[str, int] = {}
    matching_headers: List[str] = []
    for table in _find_all(root, "table"):
        rows = _find_all(table, "tr")
        for row in rows:
            cells = _row_cells(row)
            if not cells:
                continue
            raw_headers = [_node_text(cell) for cell in cells]
            column_map: Dict[str, int] = {}
            for index, label in enumerate(raw_headers):
                key = _header_key(label)
                if key not in column_map:
                    column_map[key] = index
            if all(key in column_map for key in ("company", "website", "contract", "contact")):
                matching_table = table
                matching_header_row = row
                matching_column_map = column_map
                matching_headers = raw_headers
                break
        if matching_table is not None:
            break
    if matching_table is None or matching_header_row is None:
        raise ValidationError("unexpected_page:operator_page")

    column_count = max(matching_column_map.values()) + 1
    header_ordinal = 0
    all_rows = _find_all(matching_table, "tr")
    for index, candidate in enumerate(all_rows):
        if candidate is matching_header_row:
            header_ordinal = index
            break
    entries: List[Dict[str, Any]] = []
    for row in all_rows[header_ordinal + 1:]:
        cells = _row_cells(row)
        if not cells:
            continue
        if all(not _node_text(cell) for cell in cells):
            continue
        if all(cell.tag == "th" for cell in cells):
            continue
        entry = _parse_operator_row(
            row,
            column_map=matching_column_map,
            column_count=column_count,
            ordinal=len(entries) + 1,
            source_url=source_url,
        )
        entries.append(entry)
    if not entries:
        raise ValidationError("empty_table:operator_page")
    for entry in entries:
        page_warnings.extend(entry.get("warnings") or [])
    data_sha256 = _sha256_json([
        {
            "operator_name": entry.get("operator_name"),
            "contract_number": entry.get("contract_number"),
            "contract_text": entry.get("contract_text"),
            "contract_document_urls": sorted(entry.get("contract_document_urls") or []),
            "websites": sorted(
                (
                    {
                        "website_raw": item.get("website_raw"),
                        "url": item.get("url"),
                        "host": item.get("host"),
                        "domain": item.get("domain"),
                        "path": item.get("path"),
                        "query": item.get("query"),
                        "fragment": item.get("fragment"),
                    }
                    for item in entry.get("websites") or []
                ),
                key=lambda item: (
                    str(item.get("domain") or ""),
                    str(item.get("host") or ""),
                    str(item.get("path") or ""),
                    str(item.get("path") or ""),
                    str(item.get("query") or ""),
                    str(item.get("fragment") or ""),
                ),
            ),
            "contact_text": entry.get("contact_text"),
            "contact_emails": sorted(entry.get("contact_emails") or []),
        }
        for entry in entries
    ])
    return {
        "kind": "operator_page",
        "url": source_url,
        "title": meta.get("title"),
        "canonical_url": meta.get("canonical_url"),
        "og_url": meta.get("og_url"),
        "description": meta.get("description"),
        "visit_count": visit_count,
        "publication_date_text": publication_date_text,
        "publication_date": publication_date,
        "last_modified_text": last_modified_text,
        "last_modified_date": last_modified_date,
        "radicado": radicado,
        "table_headers": matching_headers,
        "column_map": dict(matching_column_map),
        "operator_entries": entries,
        "operators": entries,
        "entries": entries,
        "entry_count": len(entries),
        "operator_count": len(entries),
        "warnings": sorted(set(page_warnings)),
        "data_sha256": data_sha256,
    }


# The register HTML is a single operator page; expose a short alias used by
# callers that follow the other register modules' naming.
parse_colombia_register_html = parse_colombia_operators_html

# ---------------------------------------------------------------------------
# Source payload parsing
# ---------------------------------------------------------------------------

def _entry_html(entry: Any) -> Tuple[str, Dict[str, Any]]:
    if isinstance(entry, (str, bytes, bytearray)):
        return _decode_html(entry), {}
    if not isinstance(entry, dict):
        raise ValidationError("invalid_entry:operator_page")
    raw_html = None
    for field in ("html", "content", "body"):
        if entry.get(field) is not None:
            raw_html = entry.get(field)
            break
    if raw_html is None:
        raise ValidationError("missing_html:operator_page")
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
        for key in (
            "operator_page", "operators_page", "register_page", "page",
            "operators",
        ):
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
    elif isinstance(payload.get("operator_page_html"), (str, bytes, bytearray)):
        raw_entry = {"html": payload.get("operator_page_html")}
    elif isinstance(payload.get("operators_html"), (str, bytes, bytearray)):
        raw_entry = {"html": payload.get("operators_html")}
    if raw_entry is None:
        raise ValidationError("missing_page:operator_page")
    html_text, meta = _entry_html(raw_entry)
    if not html_text.strip():
        raise ValidationError("empty_page:operator_page")
    raw_url = _clean_text(meta.get("url")) or source_url
    entry_url = urljoin(source_url, raw_url)
    try:
        host = (urlsplit(entry_url).hostname or "").lower().rstrip(".")
    except ValueError:
        host = ""
    if host not in _OFFICIAL_HOSTS:
        raise ValidationError(f"unexpected_page_host:operator_page:{host}")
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


def parse_colombia_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url = _clean_text(payload.get("source_url")) or COLOMBIA_COLJUEGOS_URL
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    page_entry = _normalize_page_entry(payload, source_url=source_url)
    page = parse_colombia_operators_html(
        page_entry["html"], source_url=page_entry["url"]
    )
    document = {
        "kind": "operator_page",
        "present": True,
        "url": page_entry["url"],
        "title": page.get("title"),
        "canonical_url": page.get("canonical_url"),
        "og_url": page.get("og_url"),
        "description": page.get("description"),
        "visit_count": page.get("visit_count"),
        "publication_date_text": page.get("publication_date_text"),
        "publication_date": page.get("publication_date"),
        "last_modified_text": page.get("last_modified_text"),
        "last_modified_date": page.get("last_modified_date"),
        "radicado": page.get("radicado"),
        "entry_count": page.get("entry_count"),
        "operator_count": page.get("operator_count"),
        "table_headers": page.get("table_headers") or [],
        "column_map": page.get("column_map") or {},
        "sha256": page_entry["sha256"],
        "data_sha256": page.get("data_sha256"),
        "byte_length": page_entry["byte_length"],
        "content_type": page_entry["content_type"],
        "http_status": page_entry["http_status"],
        "fields": [
            "row_number", "holder_name", "websites", "contract_number",
            "raw_contract_text", "contract_document_urls", "contact_details",
        ],
        "warnings": page.get("warnings") or [],
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "page": {
            key: value for key, value in page_entry.items() if key != "html"
        },
        "operators": page["operators"],
        "entries": page["entries"],
        "entry_count": page["entry_count"],
        "operator_count": page["operator_count"],
        "documents": {"operator_page": document},
        "warnings": page.get("warnings") or [],
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_website(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "url": item.get("url"),
        "scheme": item.get("scheme"),
        "host": item.get("host"),
        "domain": item.get("domain"),
        "subdomain": item.get("subdomain"),
        "path": item.get("path"),
        "query": item.get("query"),
        "fragment": item.get("fragment"),
    }


def _canonical_contact_link(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "link_text": item.get("link_text"),
        "href_raw": item.get("href_raw"),
        "url": item.get("url"),
        "classification": item.get("classification"),
        "email": item.get("email"),
        "host": item.get("host"),
        "domain": item.get("domain"),
        "path": item.get("path"),
        "query": item.get("query"),
        "fragment": item.get("fragment"),
    }


def _canonical_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    websites = sorted(
        (_canonical_website(item) for item in entry.get("websites") or []),
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("query") or ""),
            str(item.get("fragment") or ""),
            str(item.get("url") or ""),
        ),
    )
    excluded = sorted(
        (
            {
                "url": item.get("url"),
                "reason": item.get("reason"),
                "domain": item.get("domain"),
            }
            for item in entry.get("excluded_website_links") or []
        ),
        key=lambda item: (
            str(item.get("url") or ""),
            str(item.get("reason") or ""),
        ),
    )
    contact_links = sorted(
        (
            _canonical_contact_link(item)
            for item in entry.get("contact_links") or []
        ),
        key=lambda item: (
            str(item.get("classification") or ""),
            str(item.get("url") or ""),
            str(item.get("email") or ""),
            str(item.get("link_text") or ""),
        ),
    )
    return {
        "operator_name": entry.get("operator_name"),
        "operator_name_normalized": (
            entry.get("operator_name_normalized")
            or _normalize_party_name(entry.get("operator_name"))
        ),
        "contract_number": entry.get("contract_number"),
        "contract_number_raw": entry.get("contract_number_raw"),
        "raw_contract_text": entry.get("raw_contract_text"),
        "contract_document_urls": sorted(
            set(entry.get("contract_document_urls") or [])
        ),
        "websites": websites,
        "invalid_websites": sorted(set(entry.get("invalid_websites") or [])),
        "excluded_website_links": excluded,
        "website_status": entry.get("website_status"),
        "contact_text": entry.get("contact_text"),
        "contact_emails": sorted(
            set(entry.get("contact_emails") or []),
            key=lambda value: str(value).casefold(),
        ),
        "contact_phones": sorted(
            set(entry.get("contact_phones") or []),
            key=lambda value: str(value).casefold(),
        ),
        "contact_links": contact_links,
    }


def _canonical_operator_entries(source: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = source.get("operators") or source.get("entries") or []
    by_operator: Dict[str, Dict[str, Any]] = {}
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        normalized = (
            entry.get("operator_name_normalized")
            or _normalize_party_name(entry.get("operator_name"))
        )
        if not normalized:
            continue
        operator = by_operator.get(normalized)
        if operator is None:
            operator = {
                "operator_name_normalized": normalized,
                "operator_name_variants": set(),
                "entries": [],
            }
            by_operator[normalized] = operator
        operator["operator_name_variants"].add(entry.get("operator_name"))
        operator["entries"].append(_canonical_entry(entry))
    result: List[Dict[str, Any]] = []
    for normalized, operator in by_operator.items():
        entries = sorted(
            operator["entries"],
            key=lambda item: (
                str(item.get("contract_number") or ""),
                str(item.get("raw_contract_text") or ""),
                _sha256_json(item),
            ),
        )
        result.append({
            "operator_name_normalized": normalized,
            "operator_name_variants": sorted(
                name for name in operator["operator_name_variants"] if name
            ),
            "entries": entries,
        })
    result.sort(key=lambda item: item["operator_name_normalized"])
    return result


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    page_doc = documents.get("operator_page") or {}
    rows = source.get("operators") or source.get("entries") or []
    return {
        "documents": {
            "operator_page": {
                "present": bool(page_doc.get("present", True)),
                "entry_count": len(rows),
                "operator_count": len({
                    (
                        item.get("operator_name_normalized")
                        or _normalize_party_name(item.get("operator_name"))
                    )
                    for item in rows
                    if isinstance(item, dict)
                }),
            },
        },
        "scope": {
            "included_scope": list(INCLUDED_SCOPE),
            "excluded_scope": list(EXCLUDED_SCOPE),
        },
        "operators": _canonical_operator_entries(source),
    }


def compute_colombia_content_hash(source: Dict[str, Any]) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        key: _sha256_json(value) for key, value in bundle.items()
    }
    return _sha256_json(bundle), component_hashes


# ---------------------------------------------------------------------------
# Index construction
# ---------------------------------------------------------------------------

CONCESSION_TYPE = "Online gambling concession"
CONCESSION_TYPE_KEY = "online_concession"
AUTHORIZED_STATUS_TEXT = (
    "Published on the official Coljuegos online operators register "
    "(Operadores de Juegos Online Autorizados por Coljuegos)"
)


def _derive_counts_from_index(index: Dict[str, Any]) -> Dict[str, int]:
    operators = [item for item in index.get("operators") or [] if isinstance(item, dict)]
    licences = [item for item in index.get("licences") or [] if isinstance(item, dict)]
    links = [item for item in index.get("licence_domains") or [] if isinstance(item, dict)]
    domains = [item for item in index.get("domains") or [] if isinstance(item, dict)]
    unique_websites = {
        (
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("query") or ""),
            str(item.get("fragment") or ""),
        )
        for item in links
    }
    contract_documents = {
        str(url)
        for item in licences
        for url in (item.get("contract_document_urls") or [])
        if str(url)
    }
    return {
        "raw_operator_entries": len(licences),
        "operators": len(operators),
        "licences": len(licences),
        "licence_domains": len(links),
        "unique_domains": len(domains),
        "unique_websites": len(unique_websites),
        "contract_documents": len(contract_documents),
        "licences_with_contract_document": sum(
            1 for item in licences if item.get("contract_document_urls")
        ),
        "licences_with_contract_number": sum(
            1 for item in licences if item.get("contract_number")
        ),
        "licences_without_contract_number": sum(
            1 for item in licences if not item.get("contract_number")
        ),
        "operators_with_multiple_contracts": sum(
            1 for item in operators if int(item.get("licence_count") or 0) > 1
        ),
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
        "excluded_non_website_links": sum(
            len(item.get("excluded_website_links") or []) for item in licences
        ),
        "invalid_website_links": sum(
            len(item.get("invalid_websites") or []) for item in licences
        ),
    }


def build_colombia_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    entries = [
        copy.deepcopy(entry)
        for entry in (source.get("operators") or source.get("entries") or [])
        if isinstance(entry, dict)
    ]
    if not entries:
        raise ValidationError("empty_table:operator_page")
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])
    page_doc = documents.get("operator_page") or {}
    source_url = (
        page_doc.get("url")
        or source.get("source_url")
        or COLOMBIA_COLJUEGOS_URL
    )

    operators_by_id: Dict[str, Dict[str, Any]] = {}
    licences: List[Dict[str, Any]] = []
    licence_domains: List[Dict[str, Any]] = []
    seen_licence_ids: set = set()
    seen_link_ids: set = set()

    for entry in entries:
        operator_name = _clean_text(entry.get("operator_name"))
        normalized_name = (
            _clean_text(entry.get("operator_name_normalized"))
            or _normalize_party_name(operator_name)
        )
        if not operator_name or not normalized_name:
            raise ValidationError(
                "empty_identifier:operator_page:operator_name:"
                f"{entry.get('source_row_index') or entry.get('entry_index')}"
            )
        operator_id = _stable_id("co-operator", normalized_name)
        operator = operators_by_id.get(operator_id)
        if operator is None:
            operator = {
                "operator_id": operator_id,
                "operator_name": operator_name,
                "holder_name": operator_name,
                "operator_name_normalized": normalized_name,
                "operator_name_variants": {operator_name},
                "licence_ids": set(),
                "contract_numbers": set(),
                "domain_names": set(),
                "website_urls": set(),
                "source_row_indexes": set(),
                "review_required": False,
                "review_reasons": set(),
            }
            operators_by_id[operator_id] = operator
        else:
            operator["operator_name_variants"].add(operator_name)
        source_row_index = entry.get("source_row_index") or entry.get("row_index") or entry.get("entry_index")
        if source_row_index is not None:
            operator["source_row_indexes"].add(source_row_index)

        contract_number = entry.get("contract_number")
        if contract_number:
            contract_number = _clean_text(contract_number).upper()
        contract_key = contract_number or _clean_text(entry.get("contract_text")).casefold()
        licence_id = _stable_id(
            "co-licence", f"{normalized_name}|{contract_key}"
        )
        if licence_id in seen_licence_ids:
            raise ValidationError(
                "duplicate_identifier:licences:"
                f"{operator_name}:{contract_number or contract_key}"
            )
        seen_licence_ids.add(licence_id)

        review_reasons = sorted(set(entry.get("review_reasons") or []))
        licence_warnings = list(entry.get("warnings") or [])
        websites: List[Dict[str, Any]] = []
        for website_index, website in enumerate(entry.get("websites") or [], 1):
            host = _clean_text(website.get("host")).lower().rstrip(".")
            domain = _clean_text(website.get("domain")).lower().rstrip(".")
            if not host or not domain:
                warnings.append(
                    f"invalid_domain:{operator_name}:{contract_number or source_row_index}"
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
            fragment = _clean_text(website.get("fragment"))
            link_id = _stable_id(
                "co-licence-website",
                "|".join([licence_id, host, path, query, fragment]),
            )
            if link_id in seen_link_ids:
                raise ValidationError(
                    "duplicate_identifier:licence_domains:"
                    f"{operator_name}:{host}{path}"
                )
            seen_link_ids.add(link_id)
            link = {
                "link_id": link_id,
                "licence_id": licence_id,
                "licence_type": CONCESSION_TYPE,
                "licence_type_key": CONCESSION_TYPE_KEY,
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": normalized_name,
                "contract_number": contract_number,
                "website_raw": _clean_text(website.get("website_raw")),
                "link_text": _clean_text(website.get("link_text")),
                "href_raw": _clean_text(website.get("href_raw")),
                "url": _clean_text(website.get("url")),
                "scheme": _clean_text(website.get("scheme")).lower() or "https",
                "host": host,
                "domain": domain,
                "subdomain": _clean_text(website.get("subdomain")).lower(),
                "path": path,
                "query": query,
                "fragment": fragment,
                "source_url": source_url,
                "source_row_index": source_row_index,
                "website_index": website_index,
            }
            websites.append(link)
            licence_domains.append(link)
            operator["domain_names"].add(domain)
            operator["website_urls"].add(link["url"])

        domain_names = sorted({item["domain"] for item in websites})
        invalid_websites = list(entry.get("invalid_websites") or [])
        excluded_website_links = list(entry.get("excluded_website_links") or [])
        licence = {
            "licence_id": licence_id,
            "licence_type": CONCESSION_TYPE,
            "licence_type_key": CONCESSION_TYPE_KEY,
            "operator_id": operator_id,
            "operator_name": operator_name,
            "holder_name": operator_name,
            "operator_name_normalized": normalized_name,
            "contract_number": contract_number,
            "contract_number_raw": entry.get("contract_number_raw"),
            "license_number": contract_number,
            "raw_contract": entry.get("raw_contract_text"),
            "raw_contract_text": entry.get("raw_contract_text"),
            "contract_text": entry.get("contract_text"),
            "contract_anchor_texts": list(entry.get("contract_anchor_texts") or []),
            "contract_links": list(entry.get("contract_links") or []),
            "contract_document_urls": list(
                entry.get("contract_document_urls") or []
            ),
            "contract_document_url": entry.get("contract_document_url"),
            "status": "authorized",
            "status_text": AUTHORIZED_STATUS_TEXT,
            "website_status": entry.get("website_status"),
            "websites": websites,
            "website_count": len(websites),
            "domain_names": domain_names,
            "invalid_websites": invalid_websites,
            "excluded_website_links": excluded_website_links,
            "contact_text": entry.get("contact_text"),
            "contact_raw": entry.get("contact_raw"),
            "customer_service_text": entry.get("contact_text"),
            "contact_links": list(entry.get("contact_links") or []),
            "contact_link_count": len(entry.get("contact_links") or []),
            "contact_emails": list(entry.get("contact_emails") or []),
            "contact_phones": list(entry.get("contact_phones") or []),
            "review_required": bool(review_reasons),
            "review_reasons": review_reasons,
            "warnings": sorted(set(licence_warnings)),
            "source_url": source_url,
            "source_row_index": source_row_index,
            "row_index": source_row_index,
            "source_row_number_raw": entry.get("source_row_number_raw"),
        }
        licences.append(licence)
        operator["licence_ids"].add(licence_id)
        if contract_number:
            operator["contract_numbers"].add(contract_number)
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
                str(item.get("contract_number") or ""),
                str(item.get("contract_text") or ""),
                str(item.get("licence_id") or ""),
            ),
        )
        operator["operator_name_variants"] = sorted(operator["operator_name_variants"])
        operator["licence_ids"] = sorted(operator["licence_ids"])
        operator["contract_numbers"] = sorted(operator["contract_numbers"])
        operator["domain_names"] = sorted(operator["domain_names"])
        operator["domains"] = list(operator["domain_names"])
        operator["website_urls"] = sorted(operator["website_urls"])
        operator["source_row_indexes"] = sorted(
            operator["source_row_indexes"],
            key=lambda value: (str(type(value)), str(value)),
        )
        operator["review_reasons"] = sorted(operator["review_reasons"])
        operator["licence_count"] = len(operator_licences)
        operator["contract_count"] = len(operator_licences)
        operator["website_count"] = len(operator["website_urls"])
        operator["licences"] = operator_licences
        operators.append(operator)

    licences_sorted = sorted(
        licences,
        key=lambda item: (
            str(item.get("operator_name") or "").casefold(),
            str(item.get("contract_number") or ""),
            str(item.get("licence_id") or ""),
        ),
    )
    licence_domains_sorted = sorted(
        licence_domains,
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("operator_name") or "").casefold(),
            str(item.get("contract_number") or ""),
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("query") or ""),
            str(item.get("fragment") or ""),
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
                "subdomains": set(),
                "licence_ids": set(),
                "operator_ids": set(),
                "operator_names": set(),
                "contract_numbers": set(),
                "link_ids": set(),
                "raw_urls": set(),
                "urls": set(),
            }
            domain_aggregates[domain] = aggregate
        aggregate["hosts"].add(link["host"])
        if link.get("subdomain"):
            aggregate["subdomains"].add(link["subdomain"])
        aggregate["licence_ids"].add(link["licence_id"])
        aggregate["operator_ids"].add(link["operator_id"])
        aggregate["operator_names"].add(link["operator_name"])
        if link.get("contract_number"):
            aggregate["contract_numbers"].add(link["contract_number"])
        aggregate["link_ids"].add(link["link_id"])
        aggregate["raw_urls"].add(link["website_raw"])
        aggregate["urls"].add(link["url"])
    domains: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        licence_ids = sorted(filter(None, aggregate["licence_ids"]))
        operator_ids = sorted(filter(None, aggregate["operator_ids"]))
        link_ids = sorted(filter(None, aggregate["link_ids"]))
        domains.append({
            "domain": domain,
            "hosts": sorted(filter(None, aggregate["hosts"])),
            "subdomains": sorted(filter(None, aggregate["subdomains"])),
            "licence_ids": licence_ids,
            "operator_ids": operator_ids,
            "operator_names": sorted(filter(None, aggregate["operator_names"])),
            "contract_numbers": sorted(filter(None, aggregate["contract_numbers"])),
            "link_ids": link_ids,
            "raw_urls": sorted(filter(None, aggregate["raw_urls"])),
            "urls": sorted(filter(None, aggregate["urls"])),
            "licence_count": len(licence_ids),
            "operator_count": len(operator_ids),
            "link_count": len(link_ids),
            "is_multi_operator": len(operator_ids) > 1,
            "is_multi_licence": len(licence_ids) > 1,
        })

    counts_pre = _derive_counts_from_index({
        "operators": operators,
        "licences": licences_sorted,
        "licence_domains": licence_domains_sorted,
        "domains": domains,
    })
    filter_meta = {
        "applied": True,
        "scope": "coljuegos_online_gambling_operators_register",
        "included_scope": list(INCLUDED_SCOPE),
        "excluded_scope": list(EXCLUDED_SCOPE),
        "excluded_reason": (
            "Only the published Coljuegos online operator table is included; "
            "land-based gambling registers and lottery/chance operator lists "
            "are out of scope and never merged into this index."
        ),
        "raw_operator_entries": len(entries),
        "included_operator_entries": len(entries),
        "excluded_operator_entries": 0,
        "included_operator_count": len(operators),
        "included_licence_count": len(licences_sorted),
        "included_failed_rows": 0,
        "source_publication_date_text": page_doc.get("publication_date_text"),
        "source_publication_date": page_doc.get("publication_date"),
        "source_last_modified_text": page_doc.get("last_modified_text"),
        "source_last_modified_date": page_doc.get("last_modified_date"),
        "source_radicado": page_doc.get("radicado"),
    }
    tables = {
        "operator_page": {
            "present": bool(page_doc.get("present", True)),
            "url": page_doc.get("url") or source_url,
            "title": page_doc.get("title"),
            "canonical_url": page_doc.get("canonical_url"),
            "og_url": page_doc.get("og_url"),
            "publication_date_text": page_doc.get("publication_date_text"),
            "publication_date": page_doc.get("publication_date"),
            "last_modified_text": page_doc.get("last_modified_text"),
            "last_modified_date": page_doc.get("last_modified_date"),
            "radicado": page_doc.get("radicado"),
            "entry_count": page_doc.get("entry_count"),
            "operator_count": page_doc.get("operator_count"),
            "table_headers": list(page_doc.get("table_headers") or []),
            "column_map": dict(page_doc.get("column_map") or {}),
            "sha256": page_doc.get("sha256"),
            "data_sha256": page_doc.get("data_sha256"),
            "byte_length": page_doc.get("byte_length"),
            "http_status": page_doc.get("http_status"),
            "fields": list(page_doc.get("fields") or []),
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
        "counts": counts_pre,
        "status_counts": {
            "licences": dict(Counter(
                str(item.get("status") or "unknown") for item in licences_sorted
            )),
            "licence_types": {
                CONCESSION_TYPE_KEY: len(licences_sorted),
            },
        },
        "notes": [
            "Preserves every operator row published in the official Coljuegos online operator table with holder, contract number, raw contract text, contract document URL, licensed website(s), contact details and source row index.",
            "Contract numbers include the published C-prefix where present (for example C2261 and C2293). Split anchor text such as Contrato 1895 -B + etsson and Contrato 2229 - Bwin + S.A.S is preserved as published.",
            "Only links published in the Sitio Web column become licensed websites/domains. Contact column links are retained separately as contact_links; social, blog, email, support and shortener links are never promoted to licensed websites.",
            "Website URLs preserve the raw published value, link href, scheme, host/subdomain, www-stripped domain, path, query and fragment. Missing or invalid values are warned about and sent to review rather than guessed.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; page visit count, publication/last-modified display metadata, wrapper markup and row order do not create duplicate snapshots.",
        ],
        "tables": tables,
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "operators": operators,
        "licences": licences_sorted,
        "licence_domains": licence_domains_sorted,
        "domains": domains,
    }


def parse_colombia_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_colombia_index(parse_colombia_source_payload(payload, now=now))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_colombia_register(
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
    if list(filter_meta.get("included_scope") or []) != list(INCLUDED_SCOPE):
        raise ValidationError("invalid_filter_included_scope")
    if list(filter_meta.get("excluded_scope") or []) != list(EXCLUDED_SCOPE):
        raise ValidationError("invalid_filter_excluded_scope")
    raw_entries = int(filter_meta.get("raw_operator_entries") or 0)
    included_entries = int(filter_meta.get("included_operator_entries") or 0)
    excluded_entries = int(filter_meta.get("excluded_operator_entries") or 0)
    if raw_entries <= 0 or included_entries <= 0:
        raise ValidationError("empty_filter_entry_counts")
    if included_entries + excluded_entries != raw_entries:
        raise ValidationError("entry_count_mismatch:filter")
    if excluded_entries != 0:
        raise ValidationError("unexpected_excluded_entries")
    if int(filter_meta.get("included_operator_count") or 0) != int(
        counts.get("operators") or 0
    ):
        raise ValidationError("operator_count_mismatch:filter")
    if int(filter_meta.get("included_licence_count") or 0) != int(
        counts.get("licences") or 0
    ):
        raise ValidationError("licence_count_mismatch:filter")
    table_page = tables.get("operator_page") or {}
    if (
        table_page.get("entry_count") is not None
        and int(table_page["entry_count"]) != raw_entries
    ):
        raise ValidationError("entry_count_mismatch:operator_page")
    if (
        table_page.get("operator_count") is not None
        and int(table_page["operator_count"]) != raw_entries
    ):
        raise ValidationError("operator_count_mismatch:operator_page")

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
        if not isinstance(operator.get("licence_ids"), list):
            raise ValidationError(f"invalid_operator_licence_ids:{operator_id}")
        if int(operator.get("licence_count") or 0) != len(
            operator.get("licences") or []
        ):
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
        operator = operator_map.get(operator_id)
        if operator is None:
            raise ValidationError(
                f"missing_operator_reference:licences:{licence_id}"
            )
        operator_name = str(licence.get("operator_name") or "").strip()
        if not operator_name:
            raise ValidationError(
                f"empty_identifier:licences:operator_name:{licence_id}"
            )
        if operator_name != operator.get("operator_name"):
            raise ValidationError(f"operator_name_mismatch:licences:{licence_id}")
        if str(licence.get("licence_type") or "") != CONCESSION_TYPE:
            raise ValidationError(
                f"unexpected_licence_type:licences:{licence_id}"
            )
        if str(licence.get("licence_type_key") or "") != CONCESSION_TYPE_KEY:
            raise ValidationError(
                f"licence_type_key_mismatch:licences:{licence_id}"
            )
        if str(licence.get("status") or "") != "authorized":
            raise ValidationError(f"unexpected_status:licences:{licence_id}")
        contract_number = licence.get("contract_number")
        if contract_number is not None:
            contract_number = str(contract_number)
            if not contract_number.strip():
                raise ValidationError(
                    f"empty_contract_number:licences:{licence_id}"
                )
            if str(licence.get("license_number") or "") != contract_number:
                raise ValidationError(
                    f"contract_number_mismatch:licences:{licence_id}"
                )
        document_urls = licence.get("contract_document_urls")
        if not isinstance(document_urls, list):
            raise ValidationError(
                f"invalid_contract_document_urls:licences:{licence_id}"
            )
        contract_document_url = licence.get("contract_document_url")
        if contract_document_url and contract_document_url not in document_urls:
            raise ValidationError(
                f"contract_document_url_mismatch:licences:{licence_id}"
            )
        if not isinstance(licence.get("websites"), list):
            raise ValidationError(f"invalid_websites:licences:{licence_id}")
        if int(licence.get("website_count") or 0) != len(
            licence.get("websites") or []
        ):
            raise ValidationError(f"website_count_mismatch:licences:{licence_id}")
        for key in ("contact_links", "contact_emails", "contact_phones"):
            if not isinstance(licence.get(key), list):
                raise ValidationError(f"invalid_{key}:licences:{licence_id}")
        if int(licence.get("contact_link_count") or 0) != len(
            licence.get("contact_links") or []
        ):
            raise ValidationError(f"contact_link_count_mismatch:licences:{licence_id}")
        for website in licence.get("websites") or []:
            if not isinstance(website, dict):
                raise ValidationError(f"invalid_website:licences:{licence_id}")
            link_id = str(website.get("link_id") or "").strip()
            if not link_id:
                raise ValidationError(
                    f"empty_identifier:licence_domains:{licence_id}"
                )
            if link_id in link_map:
                raise ValidationError(
                    f"duplicate_identifier:licence_domains:{link_id}"
                )
            host = str(website.get("host") or "").strip().lower()
            domain = str(website.get("domain") or "").strip().lower()
            expected = host[4:] if host.startswith("www.") else host
            if not host or not domain or expected != domain:
                raise ValidationError(
                    f"domain_mismatch:licences:{licence_id}:{host}:{domain}"
                )
            if str(website.get("licence_id") or "") != licence_id:
                raise ValidationError(
                    f"licence_id_mismatch:licence_domains:{link_id}"
                )
            if str(website.get("operator_id") or "") != operator_id:
                raise ValidationError(
                    f"operator_id_mismatch:licence_domains:{link_id}"
                )
            link_map[link_id] = website
        licence_map[licence_id] = licence

    for operator in operator_map.values():
        expected_licence_ids = sorted(
            licence_id
            for licence_id, licence in licence_map.items()
            if licence.get("operator_id") == operator["operator_id"]
        )
        if sorted(operator.get("licence_ids") or []) != expected_licence_ids:
            raise ValidationError(
                f"licence_id_mismatch:operators:{operator['operator_id']}"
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
                raise ValidationError(
                    f"domain_mismatch:domains:{domain}:{link_id}"
                )
        expected_hosts = sorted({
            str(link_map[str(link_id)].get("host") or "")
            for link_id in link_ids_row if str(link_id) in link_map
        })
        if sorted(domain_row.get("hosts") or []) != expected_hosts:
            raise ValidationError(f"host_mismatch:domains:{domain}")
    flattened_domains = {str(link.get("domain") or "") for link in link_map.values()}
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
                    f"{key}:previous={prev_value}:current={new_value}:ratio={drop}"
                )
            if new_value < prev_value:
                warnings.append(
                    f"count_decreased:{key}:{prev_value}->{new_value}"
                )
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
            "scheme": website.get("scheme"),
            "host": website.get("host"),
            "domain": website.get("domain"),
            "subdomain": website.get("subdomain"),
            "path": website.get("path"),
            "query": website.get("query"),
            "fragment": website.get("fragment"),
        })
    websites.sort(key=lambda item: (
        str(item.get("domain") or ""),
        str(item.get("host") or ""),
        str(item.get("path") or ""),
        str(item.get("query") or ""),
        str(item.get("fragment") or ""),
        str(item.get("url") or ""),
    ))
    return {
        "licence_id": licence.get("licence_id"),
        "licence_type": licence.get("licence_type"),
        "licence_type_key": licence.get("licence_type_key"),
        "operator_id": licence.get("operator_id"),
        "operator_name": licence.get("operator_name"),
        "holder_name": licence.get("holder_name"),
        "contract_number": licence.get("contract_number"),
        "contract_number_raw": licence.get("contract_number_raw"),
        "raw_contract_text": licence.get("raw_contract_text"),
        "contract_text": licence.get("contract_text"),
        "contract_anchor_texts": list(licence.get("contract_anchor_texts") or []),
        "contract_document_urls": list(
            licence.get("contract_document_urls") or []
        ),
        "contract_document_url": licence.get("contract_document_url"),
        "websites": websites,
        "website_status": licence.get("website_status"),
        "contact_text": licence.get("contact_text"),
        "contact_emails": list(licence.get("contact_emails") or []),
        "contact_phones": list(licence.get("contact_phones") or []),
        "contact_links": list(licence.get("contact_links") or []),
        "review_reasons": sorted(licence.get("review_reasons") or []),
    }


def compute_colombia_changes(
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
    contract_changes: List[Dict[str, Any]] = []
    contact_changes: List[Dict[str, Any]] = []
    for licence_id in sorted(set(prev_licences) & set(new_licences)):
        before, after = prev_licences[licence_id], new_licences[licence_id]
        changed_fields = {
            key: {
                "from": before.get(key),
                "to": after.get(key),
            }
            for key in sorted(set(before) | set(after))
            if before.get(key) != after.get(key)
        }
        if changed_fields:
            detail_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "contract_number": after.get("contract_number"),
                "field_changes": changed_fields,
            })
        contract_keys = (
            "contract_number", "contract_number_raw", "raw_contract_text",
            "contract_text", "contract_anchor_texts",
            "contract_document_urls", "contract_document_url",
        )
        if any(before.get(key) != after.get(key) for key in contract_keys):
            contract_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "field_changes": {
                    key: {
                        "from": before.get(key),
                        "to": after.get(key),
                    }
                    for key in contract_keys
                    if before.get(key) != after.get(key)
                },
            })
        if before.get("websites") != after.get("websites"):
            website_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "contract_number": after.get("contract_number"),
                "from": before.get("websites"),
                "to": after.get("websites"),
            })
        contact_keys = (
            "contact_text", "contact_emails", "contact_phones", "contact_links",
        )
        if any(before.get(key) != after.get(key) for key in contact_keys):
            contact_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "field_changes": {
                    key: {
                        "from": before.get(key),
                        "to": after.get(key),
                    }
                    for key in contact_keys
                    if before.get(key) != after.get(key)
                },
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
        "licence_contract_changes": contract_changes[:100],
        "licence_contract_change_count": len(contract_changes),
        "licence_contact_changes": contact_changes[:100],
        "licence_contact_change_count": len(contact_changes),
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

def render_colombia_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    filter_meta = index.get("filter") or {}
    lines: List[str] = [
        "Coljuegos Colombia — Authorized Online Gambling Operators",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', COLOMBIA_COLJUEGOS_URL)}",
        f"Publication date: {filter_meta.get('source_publication_date_text') or '?'}",
        f"Last modified: {filter_meta.get('source_last_modified_text') or '?'}",
        f"Radicado: {filter_meta.get('source_radicado') or '?'}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "OPERATORS, CONCESSIONS, WEBSITES AND CONTACTS",
        "",
    ]
    for operator in index.get("operators") or []:
        lines.append(
            f"{operator.get('operator_id', '')} | "
            f"{operator.get('operator_name', '')} | "
            f"licences={operator.get('licence_count', 0)} | "
            f"contracts={','.join(operator.get('contract_numbers') or []) or '-'} | "
            f"domains={','.join(operator.get('domain_names') or []) or '-'} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        for licence in operator.get("licences") or []:
            lines.append(
                f"  Concession {licence.get('contract_number') or '-'} "
                f"[{licence.get('licence_id', '')}] | "
                f"holder={licence.get('holder_name') or '-'} | "
                f"contract_raw={licence.get('raw_contract_text') or '-'} | "
                f"document={licence.get('contract_document_url') or '-'} | "
                f"status={licence.get('status_text', '')}"
            )
            for website in licence.get("websites") or []:
                lines.append(
                    f"    Website: {website.get('website_raw', '')} "
                    f"[url={website.get('url', '')} host={website.get('host', '')} "
                    f"domain={website.get('domain', '')} "
                    f"subdomain={website.get('subdomain', '')} "
                    f"path={website.get('path', '')} query={website.get('query', '')} "
                    f"fragment={website.get('fragment', '')} "
                    f"link={website.get('link_id', '')}]"
                )
            if licence.get("website_status") != "websites_published":
                lines.append(
                    f"    Website status: {licence.get('website_status', '')}"
                )
            lines.append(
                f"    Contact: {licence.get('contact_text') or '-'}"
            )
            if licence.get("contact_emails"):
                lines.append(
                    "    Emails: " + ", ".join(licence.get("contact_emails") or [])
                )
            if licence.get("contact_phones"):
                lines.append(
                    "    Phones: " + ", ".join(licence.get("contact_phones") or [])
                )
            for link in licence.get("contact_links") or []:
                lines.append(
                    f"    Contact link [{link.get('classification', 'other')}]: "
                    f"{link.get('link_text', '')} -> {link.get('url') or link.get('href_raw') or ''}"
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
            f"hosts={','.join(domain.get('hosts') or [])} | "
            f"multi_operator={str(bool(domain.get('is_multi_operator'))).lower()} | "
            f"multi_licence={str(bool(domain.get('is_multi_licence'))).lower()} | "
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
                f"colombia {label}: rate limited, retrying in {delay:.1f}s",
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


def fetch_colombia_payload(
    *,
    source_url: str = COLOMBIA_COLJUEGOS_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch the official Coljuegos online operators HTML page."""
    retrieved_at = _iso(_now_utc())
    payload, headers, status = _fetch_html_with_retries(
        source_url,
        timeout=timeout,
        max_retries=max_retries,
        label="page:operator_page",
    )
    html_text = payload.decode("utf-8", errors="replace")
    try:
        parse_colombia_operators_html(html_text, source_url=source_url)
    except ValidationError as exc:
        raise SourceUnavailable(f"invalid_page:operator_page:{exc}") from exc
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
            or COLOMBIA_COLJUEGOS_URL,
        )
    except ValidationError:
        page_entry = None
    page_meta: Dict[str, Any] = {}
    if page_entry is not None:
        (pages_dir / "operator_page.html").write_text(
            page_entry["html"], encoding="utf-8"
        )
        page_meta["operator_page"] = {
            "url": page_entry["url"],
            "sha256": page_entry["sha256"],
            "byte_length": page_entry["byte_length"],
            "file": "pages/operator_page.html",
        }
    _atomic_write_json(raw_dir / "page.json", page_meta)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_colombia_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = COLOMBIA_COLJUEGOS_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a Colombia Coljuegos snapshot."""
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
            raw_payload = fetch_colombia_payload(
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
        source = parse_colombia_source_payload(raw_payload, now=retrieved_dt)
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

    content_hash, component_hashes = compute_colombia_content_hash(source)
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
        index = build_colombia_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_colombia_register(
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
    changes = compute_colombia_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/colombia_register.json"
    txt_rel = f"{snapshot_ref}/colombia_register.txt"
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
        _atomic_write_json(staging_dir / "colombia_register.json", index)
        _atomic_write_text(
            staging_dir / "colombia_register.txt",
            render_colombia_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "colombia_register.json")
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
        staged_text = (staging_dir / "colombia_register.txt").read_text(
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
            "Scrape the Coljuegos Colombia online operators register and "
            "preserve holders, contract numbers, contract document links, "
            "licensed websites and customer-service details."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/colombia)",
    )
    parser.add_argument("--source-url", default=COLOMBIA_COLJUEGOS_URL)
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
        help="Store the downloaded operator page HTML inside the snapshot",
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
        summary = refresh_colombia_register(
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
