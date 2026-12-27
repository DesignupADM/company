"""Tobique Gaming Commission (TGC) register, seal and blocked-evidence flow.

Follows ``igaming-licence-sources.md`` for the TGC direction:

* Read the official License Holders page and preserve every published holder,
  licence type (B2B/B2C) and expiry date. The register does not publish licence
  numbers or domains, so ``licence_number`` is kept ``null`` and domains are
  never inferred from names.
* Link a domain only when the operator site carries the official Tobique
  Shield seal and the Commission's official validation endpoint returns a
  valid result for that domain, holder and register row.
* If the register page or official validation endpoint returns a Cloudflare or
  AWS WAF challenge, stop, retain dated raw evidence, append a manual-review
  queue item and leave any previous published snapshot intact.
* Stage and validate every run before publishing; keep run ID, original URLs,
  UTC retrieval time, content hash, parser version and snapshot reference in a
  manifest. Repeated identical canonical reads update the last-observation time
  without creating duplicate snapshots.

Outputs under ``data/regulatory/tgc/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/tgc_register.json``
    Full holder/licence, seal-verification and domain-link index.
``snapshots/<snapshot_id>/tgc_register.txt``
    Human-readable full listing.
``snapshots/<snapshot_id>/manifest.json``
    Per-snapshot manifest copy.
``blocked/<run_id>.json`` / ``blocked/<run_id>.html``
    Dated evidence of a blocked refresh or blocked seal verification.
``manual_review_queue.jsonl``
    Append-only manual review queue.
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
from urllib.parse import parse_qs, urlencode, urlsplit

INDEX_SCHEMA = "tgc_register/1"
MANIFEST_SCHEMA = "tgc_refresh_manifest/1"
PARSER_VERSION = "tgc_register_parser/1"
BLOCKED_EVIDENCE_SCHEMA = "tgc_blocked_evidence/1"
REVIEW_QUEUE_SCHEMA = "tgc_manual_review_queue/1"
SOURCE_ID = "tgc"
SOURCE_CODE = "TGC"
SOURCE_NAME = "Tobique Gaming Commission (TGC)"
JURISDICTION = "Tobique First Nation (Neqotkuk), New Brunswick, Canada"

REGISTER_URL = "https://thetgc.ca/license-holders/"
VALIDATE_URL = "https://validate.thetgc.ca/validate"
VALIDATE_URL_ALIASES = (
    "https://validate.thetgc.ca/validate",
    "https://validate.tobiquefirstnation.ca/validate",
)
OFFICIAL_VALIDATION_HOSTS = (
    "validate.thetgc.ca",
    "validate.tobiquefirstnation.ca",
)
OFFICIAL_SEAL_SUFFIX = ".seals.thetgc.ca"
DOMAIN_LINK_STATUS = "requires_verified_seal"
DOMAIN_LINK_NOTE = (
    "TGC publishes holder, type and expiry only. A domain is linked only when "
    "the official validation endpoint confirms a valid seal for that exact "
    "domain and matches a current register row; otherwise no domain is inferred."
)

# Convenience aliases used by the source inventory naming scheme.
TGC_REGISTER_URL = REGISTER_URL
TGC_LICENSE_HOLDERS_URL = REGISTER_URL
TOBIQUE_REGISTER_URL = REGISTER_URL
TGC_VALIDATE_URL = VALIDATE_URL
TGC_VALIDATION_URL = VALIDATE_URL
REGISTER_PAGE_KIND = "license_holders"

USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/tgc")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
_DROP_CHECK_KEYS = ("licensees", "licences", "expiry_dates_present")
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_CF_MARKERS = (
    "just a moment...",
    "enable javascript and cookies",
    "_cf_chl_opt",
    "cf_chl_opt",
    "attention required! | cloudflare",
    "checking your browser",
    "verify you are human",
)
_AWS_MARKERS = (
    "awswafcookiedomainlist",
    "awswafintegration",
    "gokuprops",
    "token.awswaf.com",
    "let's confirm you are human",
    "lets confirm you are human",
    "/challenge.js",
)
_VALIDATION_STATUSES = (
    "verified",
    "verified_with_conflicts",
    "blocked",
    "warning",
    "invalid",
    "rejected",
    "no_seal_found",
)


class SourceUnavailable(RuntimeError):
    """Raised when TGC source pages cannot be fetched."""


class SourceBlocked(SourceUnavailable):
    """Raised when a source challenge blocks a refresh or seal verification."""

    def __init__(self, reason: str, *, evidence: Optional[Dict[str, Any]] = None):
        super().__init__(reason)
        self.reason = reason
        self.evidence = evidence or {}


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
    return re.sub(r"\s+", " ", str(value or "")).strip()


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
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{digest}"


def _normalize_party_name(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold()
    text = re.sub(r"&", " and ", text)
    text = re.sub(r"[^0-9a-z]+", " ", text)
    return _clean_text(text)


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
    }


def _is_iso_date(value: Any) -> bool:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _parse_date_flexible(value: Any, *, context: str) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    iso_match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?$", text)
    if iso_match:
        year, month, day = map(int, iso_match.groups())
    else:
        month_names = (
            r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
            r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
            r"nov(?:ember)?|dec(?:ember)?"
        )
        match = re.fullmatch(
            rf"(\d{{1,2}})[-\s]+({month_names})\.?[-\s,]+(\d{{2,4}})",
            text,
            re.I,
        )
        if match:
            day = int(match.group(1))
            month = _MONTHS.get(match.group(2)[:3].casefold())
            year_text = match.group(3)
            year = int(year_text)
            if len(year_text) == 2:
                year = 2000 + year
        else:
            match = re.fullmatch(
                rf"({month_names})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})",
                text,
                re.I,
            )
            if not match:
                raise ValidationError(f"invalid_date:{context}:{text[:60]}")
            month = _MONTHS.get(match.group(1)[:3].casefold())
            day = int(match.group(2))
            year = int(match.group(3))
    if not month:
        raise ValidationError(f"invalid_date:{context}:{text[:60]}")
    try:
        parsed = date(year, month, day)
    except ValueError as exc:
        raise ValidationError(f"invalid_date:{context}:{text[:60]}") from exc
    return parsed.isoformat()


def _parse_licence_type(value: Any) -> Dict[str, Any]:
    raw_text = _clean_text(value)
    tokens: set = set()
    unknown: set = set()
    if raw_text:
        parts = [
            part.strip()
            for part in re.split(
                r"\s*(?:,|&|/|;|\band\b)\s*", raw_text, flags=re.I
            )
            if part.strip()
        ]
        for part in parts:
            compact = re.sub(r"[^a-z0-9]+", "", part.casefold())
            if compact == "b2b":
                tokens.add("b2b")
            elif compact == "b2c":
                tokens.add("b2c")
            elif "white" in compact and "label" in compact:
                tokens.add("whitelabeling")
            elif compact in {"b2b2c", "b2bb2c"}:
                tokens.update({"b2b", "b2c"})
            else:
                # Tolerate decorated labels such as "B2C Operator".
                if compact.startswith("b2c"):
                    tokens.add("b2c")
                elif compact.startswith("b2b"):
                    tokens.add("b2b")
                else:
                    unknown.add(_clean_text(part).casefold())
    return {
        "licence_type_text": raw_text,
        "licence_type_tokens": sorted(tokens),
        "unknown_type_tokens": sorted(unknown),
        "is_b2b": "b2b" in tokens,
        "is_b2c": "b2c" in tokens,
        "is_whitelabel": "whitelabeling" in tokens,
    }


def _date_status(expiry_date: Optional[str], as_of_date: str) -> str:
    if not expiry_date:
        return "unknown"
    if expiry_date < as_of_date:
        return "expired"
    return "active"


def _normalize_seal_status(value: Any) -> str:
    text = _clean_text(value).casefold()
    if not text:
        return "unknown"
    if re.search(r"\bvalid\b", text) and "invalid" not in text:
        return "valid"
    if re.search(r"\bwarning\b|cautions?\b|under review", text):
        return "warning"
    if re.search(r"\binvalid\b|failed|red cross|not valid", text):
        return "invalid"
    return "unknown"


def _normalize_website_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        text = str(value)
        items = [
            match.group(0)
            for match in re.finditer(
                r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}"
                r"(?::\d+)?(?:/[^\s,;|]*)?",
                text,
                re.I,
            )
        ]
    domains: set = set()
    for item in items:
        text = _clean_text(item)
        if not text:
            continue
        for match in re.finditer(
            r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/[^\s,;|]*)?",
            text,
            re.I,
        ):
            normalized = _normalize_host_fields(match.group(0))
            if normalized:
                domains.add(normalized["domain"])
    return sorted(domains)


def _sanitize_headers(headers: Any) -> Dict[str, str]:
    if not isinstance(headers, dict):
        return {}
    result: Dict[str, str] = {}
    for key, value in headers.items():
        name = str(key or "").strip().casefold()
        if not name or "cookie" in name or "authorization" in name:
            continue
        if len(result) >= 25:
            break
        result[name] = _clean_text(value)[:500]
    return dict(sorted(result.items()))


# ---------------------------------------------------------------------------
# Challenge detection and dated evidence
# ---------------------------------------------------------------------------

def detect_tgc_block(
    text: Any,
    *,
    status_code: Optional[int] = None,
    headers: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Return block metadata when a challenge page/interstitial is detected."""
    body = _decode_html(text)
    lowered = body.casefold()
    headers_lower = {
        str(key).casefold(): _clean_text(value)
        for key, value in (headers or {}).items()
    }
    cf_header = headers_lower.get("cf-mitigated", "").casefold()
    aws_header = headers_lower.get("x-amzn-waf-action", "").casefold()
    cf_match = (
        "challenge" in cf_header
        or any(marker in lowered for marker in _CF_MARKERS)
    )
    aws_match = (
        aws_header in {"challenge", "captcha"}
        or any(marker in lowered for marker in _AWS_MARKERS)
    )
    if cf_match:
        return {
            "blocked": True,
            "blocker": "cloudflare",
            "reason": "challenge_detected:cloudflare",
            "status_code": status_code,
        }
    if aws_match:
        return {
            "blocked": True,
            "blocker": "aws_waf",
            "reason": "challenge_detected:aws_waf",
            "status_code": status_code,
        }
    if status_code in {202, 403, 503} and (
        "challenge" in cf_header
        or "challenge" in aws_header
        or "captcha" in aws_header
    ):
        return {
            "blocked": True,
            "blocker": "aws_waf" if aws_header else "cloudflare",
            "reason": "challenge_detected:http_{}".format(status_code),
            "status_code": status_code,
        }
    return None


def _blocked_evidence(
    *,
    url: str,
    raw_html: Any,
    status_code: Optional[int],
    headers: Any,
    blocker: str,
    reason: str,
    retrieved_at: str,
    kind: str,
    domain: Optional[str] = None,
) -> Dict[str, Any]:
    text = _decode_html(raw_html)
    raw_bytes = text.encode("utf-8")
    return {
        "schema": BLOCKED_EVIDENCE_SCHEMA,
        "source_id": SOURCE_ID,
        "kind": kind,
        "url": str(url or ""),
        "domain": domain,
        "retrieved_at": retrieved_at,
        "http_status": status_code,
        "blocker": blocker,
        "reason": reason,
        "content_sha256": _sha256_bytes(raw_bytes),
        "content_hash_algorithm": "sha256",
        "byte_length": len(raw_bytes),
        "headers": _sanitize_headers(headers),
        "raw_excerpt": _clean_text(text)[:400],
        "raw_html": text,
        "manual_review_required": True,
    }


# ---------------------------------------------------------------------------
# HTML parsers
# ---------------------------------------------------------------------------

class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: List[Dict[str, Any]] = []
        self._table: Optional[Dict[str, Any]] = None
        self._row: Optional[List[Dict[str, Any]]] = None
        self._cell: Optional[Dict[str, Any]] = None
        self._in_caption = False
        self._caption_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr = {str(name).lower(): str(value or "") for name, value in attrs}
        if tag == "table":
            if self._table is None:
                self._table = {"caption": "", "rows": []}
                self.tables.append(self._table)
        elif self._table is not None and tag == "caption":
            self._in_caption = True
            self._caption_parts = []
        elif self._table is not None and tag == "tr":
            self._row = []
        elif self._row is not None and tag in ("td", "th"):
            self._cell = {
                "text": [],
                "hrefs": [],
                "header": tag == "th",
                "colspan": min(max(1, int(attr.get("colspan") or 1)), 10),
                "rowspan": min(max(1, int(attr.get("rowspan") or 1)), 50),
            }
        elif self._cell is not None and tag == "br":
            self._cell["text"].append(" ")
        elif self._cell is not None and tag == "a":
            href = attr.get("href", "").strip()
            if href:
                self._cell["hrefs"].append(html_lib.unescape(href))

    def handle_endtag(self, tag: str) -> None:
        if tag == "caption" and self._in_caption and self._table is not None:
            self._table["caption"] = _clean_text("".join(self._caption_parts))
            self._in_caption = False
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._cell["text"] = _clean_text("".join(self._cell["text"]))
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            self._table["rows"].append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            self._table = None

    def handle_data(self, data: str) -> None:
        if self._in_caption:
            self._caption_parts.append(data)
        if self._cell is not None:
            self._cell["text"].append(data)


class _PageMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.titles: List[str] = []
        self._title: List[str] = []
        self._in_title = False
        self.canonical_url: Optional[str] = None
        self.page_modified_at: Optional[str] = None
        self.description: Optional[str] = None
        self.h1_parts: List[str] = []
        self._in_h1 = False
        self.paragraphs: List[str] = []
        self._para: Optional[List[str]] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr = {str(name).lower(): str(value or "") for name, value in attrs}
        if tag == "title":
            self._in_title = True
            self._title = []
        elif tag == "h1":
            self._in_h1 = True
        elif tag == "p":
            self._para = []
        elif tag == "link":
            rel = attr.get("rel", "").casefold().split()
            if "canonical" in rel and attr.get("href"):
                self.canonical_url = attr["href"].strip()
        elif tag == "meta":
            key = (attr.get("property") or attr.get("name") or "").casefold()
            if key == "article:modified_time" and attr.get("content"):
                self.page_modified_at = attr["content"].strip()
            elif key == "description" and attr.get("content"):
                self.description = _clean_text(attr["content"]) or None

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
            text = _clean_text("".join(self._title))
            if text:
                self.titles.append(text)
            self._title = []
        elif tag == "h1":
            self._in_h1 = False
        elif tag == "p" and self._para is not None:
            text = _clean_text("".join(self._para))
            if text:
                self.paragraphs.append(text)
            self._para = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
        if self._in_h1:
            self.h1_parts.append(data)
        if self._para is not None:
            self._para.append(data)


class _LineTextParser(HTMLParser):
    _BLOCK_TAGS = {
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
        "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1",
        "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav",
        "ol", "p", "pre", "section", "table", "tbody", "td", "tfoot", "th",
        "thead", "tr", "ul",
    }
    _SKIP_TAGS = {"script", "style", "noscript", "svg"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self.parts.append(data)


def _extract_lines(html_text: str) -> List[str]:
    parser = _LineTextParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception:  # noqa: BLE001 - text extraction is best effort
        pass
    raw_lines = "".join(parser.parts).splitlines()
    return [
        line for line in (_clean_text(item) for item in raw_lines) if line
    ]


def _extract_page_metadata(html_text: str) -> Dict[str, Any]:
    parser = _PageMetaParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception:  # noqa: BLE001 - metadata is best effort
        pass
    return {
        "title": parser.titles[0] if parser.titles else None,
        "canonical_url": parser.canonical_url,
        "page_modified_at": parser.page_modified_at,
        "description": parser.description,
        "heading": _clean_text("".join(parser.h1_parts)) or None,
        "intro_paragraphs": parser.paragraphs[:10],
    }


def _canonical_header(value: Any) -> str:
    text = _clean_text(value).casefold()
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return _clean_text(text)


def _register_header_map(labels: Sequence[str]) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    for index, raw in enumerate(labels):
        label = _canonical_header(raw)
        if not label:
            continue
        if "company" in label or "licensee" in label or "licence holder" in label or "license holder" in label:
            mapping.setdefault("company_name", index)
        elif (
            "expir" in label
            or "expiry" in label
            or "valid until" in label
            or "renewal" in label
        ):
            mapping.setdefault("expiry_date", index)
        elif "type" in label:
            mapping.setdefault("licence_type", index)
    return mapping


def _parse_register_row(
    values: Dict[str, str],
    *,
    row_index: int,
    source_url: str,
    warnings: List[str],
) -> Dict[str, Any]:
    company_name = _clean_text(values.get("company_name"))
    if not company_name:
        raise ValidationError(f"empty_identifier:license_holders:company_name:{row_index}")
    expiry_raw = _clean_text(values.get("expiry_date")) or None
    expiry_date = _parse_date_flexible(
        expiry_raw, context=f"license_holders:{row_index}:expiry_date"
    )
    if expiry_date is None:
        warnings.append(f"missing_expiry_date:license_holders:{company_name}")
    type_info = _parse_licence_type(values.get("licence_type"))
    if not type_info["licence_type_tokens"]:
        warnings.append(f"missing_licence_type:license_holders:{company_name}")
    for token in type_info["unknown_type_tokens"]:
        warnings.append(
            f"unknown_licence_type_token:license_holders:{company_name}:{token}"
        )
    return {
        "row_index": row_index,
        "company_name": company_name,
        "company_name_normalized": _normalize_party_name(company_name),
        "licence_number": None,
        "licence_number_source": "not_published_in_register",
        "licence_type_text": type_info["licence_type_text"],
        "licence_type_tokens": type_info["licence_type_tokens"],
        "unknown_type_tokens": type_info["unknown_type_tokens"],
        "is_b2b": type_info["is_b2b"],
        "is_b2c": type_info["is_b2c"],
        "is_whitelabel": type_info["is_whitelabel"],
        "expiry_date_raw": expiry_raw,
        "expiry_date": expiry_date,
        "source_url": source_url,
    }


def parse_tgc_register_html(
    html: Any,
    *,
    source_url: str = REGISTER_URL,
    as_of_date: Optional[str] = None,
    retrieved_at: Optional[str] = None,
    status_code: Optional[int] = None,
    headers: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Parse the TGC License Holders HTML table into normalised rows."""
    html_text = _decode_html(html)
    joined_at = _clean_text(retrieved_at) or _iso(_now_utc())
    if not html_text.strip():
        raise ValidationError("empty_page:license_holders")
    blocked = detect_tgc_block(html_text, status_code=status_code, headers=headers)
    if blocked:
        evidence = _blocked_evidence(
            url=source_url,
            raw_html=html_text,
            status_code=status_code,
            headers=headers,
            blocker=blocked["blocker"],
            reason=blocked["reason"],
            retrieved_at=joined_at,
            kind="register_refresh",
        )
        raise SourceBlocked(blocked["reason"], evidence=evidence)

    parser = _TableParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception as exc:  # noqa: BLE001
        raise ValidationError("invalid_html:license_holders") from exc

    chosen_table: Optional[Dict[str, Any]] = None
    header_index = 0
    header_map: Dict[str, int] = {}
    for table in parser.tables:
        rows = table.get("rows") or []
        for index, row in enumerate(rows[:6]):
            labels = [str(cell.get("text") or "") for cell in row]
            mapping = _register_header_map(labels)
            if {"company_name", "expiry_date", "licence_type"} <= set(mapping):
                chosen_table = table
                header_index = index
                header_map = mapping
                break
        if chosen_table is not None:
            break
    if chosen_table is None:
        if not parser.tables:
            raise ValidationError("missing_table:license_holders")
        raise ValidationError(
            "missing_headers:license_holders:Company Name|License Expiration Date|License Type"
        )

    warnings: List[str] = []
    rows: List[Dict[str, Any]] = []
    raw_rows_for_hash: List[List[str]] = []
    for row in (chosen_table.get("rows") or [])[header_index + 1:]:
        values_by_index = {
            index: str(cell.get("text") or "").strip()
            for index, cell in enumerate(row)
        }
        if not any(values_by_index.values()):
            continue
        raw_values = [values_by_index.get(i, "") for i in range(max(header_map.values()) + 1)]
        raw_rows_for_hash.append(raw_values)
        values = {
            key: values_by_index.get(index, "")
            for key, index in header_map.items()
        }
        row_index = len(rows) + 1
        rows.append(_parse_register_row(
            values,
            row_index=row_index,
            source_url=source_url,
            warnings=warnings,
        ))
    if not rows:
        raise ValidationError("empty_table:license_holders")

    seen_keys: set = set()
    for row in rows:
        key = (
            row["company_name_normalized"],
            tuple(row["licence_type_tokens"]),
            row["expiry_date"] or row["expiry_date_raw"] or "",
        )
        if key in seen_keys:
            raise ValidationError(
                "duplicate_identifier:license_holders:"
                f"{row['company_name']}:{row['licence_type_text']}:{row['expiry_date']}"
            )
        seen_keys.add(key)

    metadata = _extract_page_metadata(html_text)
    return {
        "kind": REGISTER_PAGE_KIND,
        "url": _clean_text(source_url) or REGISTER_URL,
        "rows": rows,
        "raw_row_count": len(raw_rows_for_hash),
        "title": metadata["title"],
        "canonical_url": metadata["canonical_url"],
        "page_modified_at": metadata["page_modified_at"],
        "description": metadata["description"],
        "heading": metadata["heading"],
        "intro_paragraphs": metadata["intro_paragraphs"],
        "data_sha256": _sha256_json(raw_rows_for_hash),
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# Seal discovery, validation-page parsing and verification
# ---------------------------------------------------------------------------

_VALIDATION_LINK_RE = re.compile(
    r"https://validate\.(?:thetgc\.ca|tobiquefirstnation\.ca)"
    r"/validate\?[^\"'<>\s]+",
    re.I,
)
_SEAL_SCRIPT_RE = re.compile(
    r"(?:https?:)?//([a-z0-9-]+(?:\.[a-z0-9-]+)*\.seals\.thetgc\.ca)"
    r"(/[^\"'<>\s]*)",
    re.I,
)


def _is_official_validation_url(url: Any) -> bool:
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parsed = urlsplit(text)
    except ValueError:
        return False
    if parsed.scheme.casefold() != "https":
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in OFFICIAL_VALIDATION_HOSTS:
        return False
    return parsed.path.rstrip("/").casefold() == "/validate"


def _validation_query(url: Any) -> Dict[str, str]:
    try:
        parsed = urlsplit(str(url or "").strip())
    except ValueError:
        return {}
    query = parse_qs(parsed.query, keep_blank_values=False)
    return {
        key: _clean_text(values[0])
        for key, values in query.items()
        if key in {"domain", "seal_id", "stamp"} and values
    }


def build_tgc_validation_url(
    domain: str,
    seal_id: str,
    stamp: Optional[str] = None,
    *,
    base_url: Optional[str] = None,
) -> str:
    normalized = _normalize_host_fields(domain)
    if normalized is None:
        raise ValidationError("invalid_domain:validation_url")
    base = _clean_text(base_url) or VALIDATE_URL
    if not _is_official_validation_url(base):
        parsed = urlsplit(base)
        if (
            parsed.scheme.casefold() == "https"
            and (parsed.hostname or "").lower() in OFFICIAL_VALIDATION_HOSTS
        ):
            base = f"https://{(parsed.hostname or '').lower()}/validate"
        else:
            base = VALIDATE_URL
    params: Dict[str, str] = {
        "domain": normalized["host"],
        "seal_id": _clean_text(seal_id),
    }
    if _clean_text(stamp):
        params["stamp"] = _clean_text(stamp)
    return base + "?" + urlencode(params)


def discover_tgc_seal_in_html(html: Any) -> Dict[str, Any]:
    """Find direct official validation links or seal script tags in page HTML."""
    html_text = _decode_html(html)
    unescaped = html_lib.unescape(html_text)
    validation_links: List[Dict[str, Any]] = []
    seen_urls: set = set()
    for match in _VALIDATION_LINK_RE.finditer(unescaped):
        url = match.group(0).rstrip(").,;&")
        if url in seen_urls or not _is_official_validation_url(url):
            continue
        seen_urls.add(url)
        query = _validation_query(url)
        validation_links.append({
            "validation_url": url,
            "domain": query.get("domain"),
            "seal_id": query.get("seal_id"),
            "stamp": query.get("stamp"),
        })
    script_urls: List[str] = []
    seen_scripts: set = set()
    for match in _SEAL_SCRIPT_RE.finditer(unescaped):
        host = match.group(1).lower().rstrip(".")
        path = match.group(2).split("?", 1)[0]
        if not (host == "seals.thetgc.ca" or host.endswith(OFFICIAL_SEAL_SUFFIX)):
            continue
        url = f"https://{host}{match.group(2)}"
        if url not in seen_scripts:
            seen_scripts.add(url)
            script_urls.append(url)
    return {
        "validation_links": validation_links,
        "seal_script_urls": sorted(script_urls),
    }


def parse_tgc_seal_script(script_text: Any) -> Dict[str, Any]:
    """Extract seal id, stamp and validation base from an official tfn-seal.js."""
    text = _decode_html(script_text)
    unescaped = html_lib.unescape(text)
    seal_match = re.search(
        r"seal_id(?:=|\\x3d|%3D)([0-9a-fA-F]{16,})", unescaped, re.I
    )
    if not seal_match:
        seal_match = re.search(
            r"seal_id[^0-9a-fA-F]{0,24}([0-9a-fA-F]{16,})", unescaped, re.I
        )
    stamp_match = re.search(
        r"stamp(?:=|\\x3d|%3D)([0-9a-fA-F]{16,})", unescaped, re.I
    )
    if not stamp_match:
        stamp_match = re.search(
            r"stamp[^0-9a-fA-F]{0,24}([0-9a-fA-F]{16,})", unescaped, re.I
        )
    stamp_text = stamp_match.group(1) if stamp_match else ""
    seal_text = seal_match.group(1) if seal_match else ""
    asset_match = re.search(
        r"sealassets/([0-9a-fA-F]{16,})-([0-9a-fA-F]{16,})-",
        unescaped,
        re.I,
    )
    if asset_match:
        # The image asset path is stamp-seal_id; only use it as a fallback.
        if not stamp_text:
            stamp_text = asset_match.group(1)
        if not seal_text:
            seal_text = asset_match.group(2)
    base_matches = re.findall(
        r"https?://validate\.(?:thetgc\.ca|tobiquefirstnation\.ca)",
        unescaped,
        re.I,
    )
    validation_base = None
    if base_matches:
        parsed = urlsplit(base_matches[0])
        validation_base = f"https://{(parsed.hostname or '').lower()}/validate"
    return {
        "seal_id": _clean_text(seal_text) or None,
        "stamp": _clean_text(stamp_text) or None,
        "validation_base_url": validation_base,
    }


_LABEL_SYNONYMS: Dict[str, str] = {
    "company name": "company_name",
    "company": "company_name",
    "licensee": "company_name",
    "licensee name": "company_name",
    "licence holder": "company_name",
    "license holder": "company_name",
    "operator": "company_name",
    "holder": "company_name",
    "license number": "licence_number",
    "licence number": "licence_number",
    "license no": "licence_number",
    "licence no": "licence_number",
    "license id": "licence_number",
    "licence id": "licence_number",
    "license type": "licence_type",
    "licence type": "licence_type",
    "type": "licence_type",
    "license expiration date": "expiry_date",
    "licence expiration date": "expiry_date",
    "license expiry date": "expiry_date",
    "licence expiry date": "expiry_date",
    "expiration date": "expiry_date",
    "expiry date": "expiry_date",
    "expires": "expiry_date",
    "expiry": "expiry_date",
    "valid until": "expiry_date",
    "address": "address",
    "registered address": "address",
    "company address": "address",
    "licensee address": "address",
    "operating status": "status",
    "license status": "status",
    "licence status": "status",
    "status": "status",
    "registered websites": "registered_websites",
    "registered domains": "registered_websites",
    "registered urls": "registered_websites",
    "websites": "registered_websites",
    "website": "registered_websites",
    "domains": "registered_websites",
    "urls": "registered_websites",
}


def _canonical_validation_label(value: Any) -> Optional[str]:
    text = _canonical_header(value)
    text = re.sub(r"\s+", " ", text).strip()
    return _LABEL_SYNONYMS.get(text)


def _extract_validation_fields(html_text: str) -> Tuple[Dict[str, str], List[str]]:
    parser = _TableParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:  # noqa: BLE001
        pass
    fields: Dict[str, str] = {}
    website_hrefs: List[str] = []

    def set_field(key: str, value: str) -> None:
        cleaned = _clean_text(value)
        if cleaned and not fields.get(key):
            fields[key] = cleaned

    for table in parser.tables:
        for row in table.get("rows") or []:
            if not row:
                continue
            key = _canonical_validation_label(row[0].get("text"))
            if not key:
                continue
            values = [str(cell.get("text") or "").strip() for cell in row[1:]]
            value = _clean_text(" ".join(part for part in values if part))
            if value:
                set_field(key, value)
            if key == "registered_websites":
                for cell in row[1:]:
                    for href in cell.get("hrefs") or []:
                        website_hrefs.append(str(href))
    lines = _extract_lines(html_text)
    pending_label: Optional[str] = None
    for line in lines:
        canonical = _canonical_validation_label(line.rstrip(":"))
        if canonical and line.rstrip().endswith(":"):
            pending_label = canonical
            continue
        if pending_label and not canonical:
            set_field(pending_label, line)
            pending_label = None
            continue
        if ":" in line:
            left, right = line.split(":", 1)
            key = _canonical_validation_label(left)
            if key and _clean_text(right):
                set_field(key, right)
                pending_label = None
                continue
            if key and not _clean_text(right):
                pending_label = key
                continue
        if canonical and pending_label == canonical:
            continue
        if canonical:
            pending_label = canonical
        else:
            pending_label = None
    if website_hrefs:
        fields["registered_websites"] = " ".join(
            [fields.get("registered_websites", "")]
            + website_hrefs
        ).strip()
    if not fields.get("status"):
        match = re.search(
            r"(?:operating\s+status|licen[cs]e\s+status|status)"
            r"\s*[:\-]?\s*(VALID|WARNING|INVALID)\b",
            html_text,
            re.I,
        )
        if match:
            fields["status"] = match.group(1)
        else:
            match = re.search(r"\b(VALID|WARNING|INVALID)\b", html_text)
            if match:
                fields["status"] = match.group(1)
    return fields, website_hrefs


def parse_tgc_validation_html(
    html: Any,
    *,
    url: Optional[str] = None,
    domain: Optional[str] = None,
    retrieved_at: Optional[str] = None,
    status_code: Optional[int] = None,
    headers: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Parse an official TGC validation result page into structured fields."""
    html_text = _decode_html(html)
    joined_at = _clean_text(retrieved_at) or _iso(_now_utc())
    if not html_text.strip():
        raise ValidationError("empty_validation_page")
    blocked = detect_tgc_block(html_text, status_code=status_code, headers=headers)
    if blocked:
        evidence = _blocked_evidence(
            url=url or "",
            raw_html=html_text,
            status_code=status_code,
            headers=headers,
            blocker=blocked["blocker"],
            reason=blocked["reason"],
            retrieved_at=joined_at,
            kind="seal_validation",
            domain=domain,
        )
        raise SourceBlocked(blocked["reason"], evidence=evidence)
    fields, _ = _extract_validation_fields(html_text)
    status_text = _clean_text(fields.get("status")) or None
    status = _normalize_seal_status(status_text)
    expiry_raw = _clean_text(fields.get("expiry_date")) or None
    expiry_date = None
    if expiry_raw:
        try:
            expiry_date = _parse_date_flexible(
                expiry_raw, context="seal_validation:expiry_date"
            )
        except ValidationError:
            expiry_date = None
    type_info = _parse_licence_type(fields.get("licence_type"))
    return {
        "status_text": status_text,
        "status": status,
        "company_name": _clean_text(fields.get("company_name")) or None,
        "licence_number": _clean_text(fields.get("licence_number")) or None,
        "licence_type_text": type_info["licence_type_text"],
        "licence_type_tokens": type_info["licence_type_tokens"],
        "unknown_type_tokens": type_info["unknown_type_tokens"],
        "is_b2b": type_info["is_b2b"],
        "is_b2c": type_info["is_b2c"],
        "expiry_date_raw": expiry_raw,
        "expiry_date": expiry_date,
        "address": _clean_text(fields.get("address")) or None,
        "registered_websites": _normalize_website_list(
            fields.get("registered_websites")
        ),
    }


def _coerce_fetch_result(result: Any) -> Tuple[bytes, Dict[str, str], int, Optional[str]]:
    result_url: Optional[str] = None
    if isinstance(result, dict):
        body = (
            result.get("body")
            if result.get("body") is not None
            else result.get("html")
            if result.get("html") is not None
            else result.get("payload")
            if result.get("payload") is not None
            else result.get("content")
        )
        headers = result.get("headers") if isinstance(result.get("headers"), dict) else {}
        status = int(
            result.get("http_status")
            or result.get("status_code")
            or result.get("status")
            or 200
        )
        result_url = _clean_text(result.get("url")) or None
    elif isinstance(result, (tuple, list)):
        if len(result) == 3:
            body, headers, status = result
        elif len(result) == 2:
            body, headers = result
            status = 200
        elif len(result) == 1:
            body = result[0]
            headers = {}
            status = 200
        else:
            body, headers, status = b"", {}, 0
        headers = headers if isinstance(headers, dict) else {}
        try:
            status = int(status)
        except (TypeError, ValueError):
            status = 200
    else:
        body, headers, status = result, {}, 200
    if isinstance(body, str):
        body_bytes = body.encode("utf-8")
    elif isinstance(body, (bytes, bytearray)):
        body_bytes = bytes(body)
    elif body is None:
        body_bytes = b""
    else:
        body_bytes = str(body).encode("utf-8")
    normalized_headers = {
        str(key).casefold(): _clean_text(value)
        for key, value in (headers or {}).items()
    }
    return body_bytes, normalized_headers, status, result_url


def _fetch_for_seal(
    url: str,
    *,
    fetcher: Optional[Callable[..., Any]],
    timeout: int,
) -> Tuple[bytes, Dict[str, str], int, Optional[str]]:
    if fetcher is not None:
        try:
            result = fetcher(url, timeout=timeout)
        except TypeError:
            result = fetcher(url)
        return _coerce_fetch_result(result)
    payload, headers, status = _http_get_once(url, timeout=timeout)
    return payload, headers, status, None


def _new_verification_base(
    domain: str,
    *,
    checked_at: str,
) -> Dict[str, Any]:
    normalized = _normalize_host_fields(domain)
    return {
        "verification_id": None,
        "domain": normalized["domain"] if normalized else None,
        "host": normalized["host"] if normalized else None,
        "domain_match": normalized["domain"] if normalized else None,
        "raw_domain": _clean_text(domain) or None,
        "checked_at": checked_at,
        "observed_at": checked_at,
        "source_url": None,
        "validation_url": None,
        "seal_id": None,
        "stamp": None,
        "seal_script_url": None,
        "validation_base_url": None,
        "status_text": None,
        "status": "unknown",
        "company_name": None,
        "licence_number": None,
        "licence_type_text": "",
        "licence_type_tokens": [],
        "is_b2b": False,
        "is_b2c": False,
        "expiry_date": None,
        "expiry_date_raw": None,
        "address": None,
        "registered_websites": [],
        "verification_status": "rejected",
        "rejection_reasons": [],
        "conflicts": [],
        "review_required": False,
        "matched_holder_ids": [],
        "matched_licence_ids": [],
        "evidence": None,
        "blocker": None,
        "manual_review_required": False,
    }


def _blocked_verification_record(
    base: Dict[str, Any],
    *,
    url: str,
    raw_html: Any,
    status_code: Optional[int],
    headers: Any,
    blocked: Dict[str, Any],
    checked_at: str,
    kind: str,
    domain: Optional[str],
) -> Dict[str, Any]:
    evidence = _blocked_evidence(
        url=url,
        raw_html=raw_html,
        status_code=status_code,
        headers=headers,
        blocker=str(blocked.get("blocker") or "blocked"),
        reason=str(blocked.get("reason") or "challenge_detected"),
        retrieved_at=_clean_text(base.get("checked_at")) or checked_at,
        kind=kind,
        domain=domain,
    )
    record = dict(base)
    record.update({
        "source_url": url,
        "verification_status": "blocked",
        "status": "blocked",
        "blocker": evidence["blocker"],
        "review_required": True,
        "manual_review_required": True,
        "rejection_reasons": ["blocked_requires_manual_review"],
        "evidence": evidence,
    })
    record["verification_id"] = record.get("verification_id") or _stable_id(
        "tgc-seal",
        f"{record.get('domain') or ''}|{url or ''}|blocked|{evidence['content_sha256']}",
    )
    return record


def verify_tgc_seal(
    domain: str,
    *,
    page_html: Optional[Any] = None,
    seal_script_html: Optional[Any] = None,
    validation_html: Optional[Any] = None,
    fetcher: Optional[Callable[..., Any]] = None,
    timeout: int = 60,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Discover and verify a TGC shield seal for one operator domain.

    Live verification needs three reads: the operator page, the official
    ``*.seals.thetgc.ca/tfn-seal.js`` script and the official validation URL.
    Any challenge response is returned as a ``blocked`` record with dated raw
    evidence so the caller can persist it and queue manual review.
    """
    checked_at = _iso(_now_utc(now))
    base = _new_verification_base(domain, checked_at=checked_at)
    host = base.get("host")
    if not host:
        record = dict(base)
        record.update({
            "verification_status": "rejected",
            "status": "unknown",
            "rejection_reasons": ["invalid_domain"],
            "review_required": True,
        })
        record["verification_id"] = _stable_id("tgc-seal", f"invalid|{domain}")
        return record

    if page_html is None:
        page_url = f"https://{host}/"
        try:
            page_bytes, page_headers, page_status, _ = _fetch_for_seal(
                page_url, fetcher=fetcher, timeout=timeout
            )
        except SourceBlocked as exc:
            return _blocked_verification_record(
                base,
                url=page_url,
                raw_html=exc.evidence.get("raw_html", ""),
                status_code=exc.evidence.get("http_status"),
                headers=exc.evidence.get("headers"),
                blocked={
                    "blocker": exc.evidence.get("blocker", "blocked"),
                    "reason": exc.reason,
                },
                checked_at=checked_at,
                kind="operator_page",
                domain=base.get("domain"),
            )
        except _FetchFailed as exc:
            record = dict(base)
            record.update({
                "source_url": page_url,
                "verification_status": "rejected",
                "rejection_reasons": [f"operator_page_fetch_failed:{exc}"],
                "review_required": False,
            })
            record["verification_id"] = _stable_id(
                "tgc-seal", f"{base.get('domain')}|{page_url}|fetch_failed"
            )
            return record
        page_text = _decode_html(page_bytes)
        blocked = detect_tgc_block(
            page_text, status_code=page_status, headers=page_headers
        )
        if blocked:
            return _blocked_verification_record(
                base,
                url=page_url,
                raw_html=page_text,
                status_code=page_status,
                headers=page_headers,
                blocked=blocked,
                checked_at=checked_at,
                kind="operator_page",
                domain=base.get("domain"),
            )
    else:
        page_text = _decode_html(page_html)
        blocked = detect_tgc_block(page_text)
        if blocked:
            return _blocked_verification_record(
                base,
                url=f"https://{host}/",
                raw_html=page_text,
                status_code=None,
                headers={},
                blocked=blocked,
                checked_at=checked_at,
                kind="operator_page",
                domain=base.get("domain"),
            )

    discovered = discover_tgc_seal_in_html(page_text)
    validation_url: Optional[str] = None
    seal_id: Optional[str] = None
    stamp: Optional[str] = None
    seal_script_url: Optional[str] = None
    validation_base: Optional[str] = None

    if discovered["validation_links"]:
        link = discovered["validation_links"][0]
        validation_url = link.get("validation_url")
        seal_id = link.get("seal_id")
        stamp = link.get("stamp")
        query_domain = _normalize_host_fields(link.get("domain"))
        # Keep the link exactly as published; query domain is checked on build.
        if query_domain and query_domain["host"] != host:
            base["conflicts"].append("validation_domain_parameter_mismatch")
    else:
        if not discovered["seal_script_urls"]:
            record = dict(base)
            record.update({
                "verification_status": "no_seal_found",
                "status": "no_seal_found",
                "review_required": False,
            })
            record["verification_id"] = _stable_id(
                "tgc-seal", f"{base.get('domain')}|no_seal_found"
            )
            return record
        seal_script_url = discovered["seal_script_urls"][0]
        script_text = _decode_html(seal_script_html) if seal_script_html is not None else None
        if script_text is None:
            try:
                script_bytes, script_headers, script_status, _ = _fetch_for_seal(
                    seal_script_url, fetcher=fetcher, timeout=timeout
                )
            except SourceBlocked as exc:
                return _blocked_verification_record(
                    base,
                    url=seal_script_url,
                    raw_html=exc.evidence.get("raw_html", ""),
                    status_code=exc.evidence.get("http_status"),
                    headers=exc.evidence.get("headers"),
                    blocked={
                        "blocker": exc.evidence.get("blocker", "blocked"),
                        "reason": exc.reason,
                    },
                    checked_at=checked_at,
                    kind="seal_script",
                    domain=base.get("domain"),
                )
            except _FetchFailed as exc:
                record = dict(base)
                record.update({
                    "source_url": seal_script_url,
                    "seal_script_url": seal_script_url,
                    "verification_status": "rejected",
                    "rejection_reasons": [f"seal_script_fetch_failed:{exc}"],
                    "review_required": False,
                })
                record["verification_id"] = _stable_id(
                    "tgc-seal", f"{base.get('domain')}|{seal_script_url}|fetch_failed"
                )
                return record
            script_text = _decode_html(script_bytes)
            blocked = detect_tgc_block(
                script_text, status_code=script_status, headers=script_headers
            )
            if blocked:
                return _blocked_verification_record(
                    base,
                    url=seal_script_url,
                    raw_html=script_text,
                    status_code=script_status,
                    headers=script_headers,
                    blocked=blocked,
                    checked_at=checked_at,
                    kind="seal_script",
                    domain=base.get("domain"),
                )
        seal_data = parse_tgc_seal_script(script_text)
        seal_id = seal_data.get("seal_id")
        stamp = seal_data.get("stamp")
        validation_base = seal_data.get("validation_base_url")
        if not seal_id:
            record = dict(base)
            record.update({
                "source_url": seal_script_url,
                "seal_script_url": seal_script_url,
                "verification_status": "rejected",
                "rejection_reasons": ["invalid_seal_script"],
                "review_required": True,
            })
            record["verification_id"] = _stable_id(
                "tgc-seal", f"{base.get('domain')}|{seal_script_url}|invalid_script"
            )
            return record
        validation_url = build_tgc_validation_url(
            host, seal_id, stamp, base_url=validation_base
        )

    base.update({
        "validation_url": validation_url,
        "source_url": validation_url,
        "seal_id": seal_id,
        "stamp": stamp,
        "seal_script_url": seal_script_url,
        "validation_base_url": validation_base,
    })

    if validation_html is None:
        if not validation_url:
            record = dict(base)
            record.update({
                "verification_status": "rejected",
                "rejection_reasons": ["missing_validation_url"],
                "review_required": True,
            })
            record["verification_id"] = _stable_id(
                "tgc-seal", f"{base.get('domain')}|missing_validation_url"
            )
            return record
        try:
            val_bytes, val_headers, val_status, _ = _fetch_for_seal(
                validation_url, fetcher=fetcher, timeout=timeout
            )
        except SourceBlocked as exc:
            return _blocked_verification_record(
                base,
                url=validation_url,
                raw_html=exc.evidence.get("raw_html", ""),
                status_code=exc.evidence.get("http_status"),
                headers=exc.evidence.get("headers"),
                blocked={
                    "blocker": exc.evidence.get("blocker", "blocked"),
                    "reason": exc.reason,
                },
                checked_at=checked_at,
                kind="seal_validation",
                domain=base.get("domain"),
            )
        except _FetchFailed as exc:
            record = dict(base)
            record.update({
                "verification_status": "rejected",
                "rejection_reasons": [f"validation_fetch_failed:{exc}"],
                "review_required": True,
            })
            record["verification_id"] = _stable_id(
                "tgc-seal", f"{base.get('domain')}|{validation_url}|fetch_failed"
            )
            return record
        validation_text = _decode_html(val_bytes)
        blocked = detect_tgc_block(
            validation_text, status_code=val_status, headers=val_headers
        )
        if blocked:
            return _blocked_verification_record(
                base,
                url=validation_url,
                raw_html=validation_text,
                status_code=val_status,
                headers=val_headers,
                blocked=blocked,
                checked_at=checked_at,
                kind="seal_validation",
                domain=base.get("domain"),
            )
    else:
        validation_text = _decode_html(validation_html)
        blocked = detect_tgc_block(validation_text)
        if blocked:
            return _blocked_verification_record(
                base,
                url=validation_url or VALIDATE_URL,
                raw_html=validation_text,
                status_code=None,
                headers={},
                blocked=blocked,
                checked_at=checked_at,
                kind="seal_validation",
                domain=base.get("domain"),
            )

    try:
        parsed = parse_tgc_validation_html(
            validation_text,
            url=validation_url,
            domain=base.get("domain"),
            retrieved_at=checked_at,
        )
    except SourceBlocked as exc:
        return _blocked_verification_record(
            base,
            url=validation_url or VALIDATE_URL,
            raw_html=exc.evidence.get("raw_html", ""),
            status_code=exc.evidence.get("http_status"),
            headers=exc.evidence.get("headers"),
            blocked={
                "blocker": exc.evidence.get("blocker", "blocked"),
                "reason": exc.reason,
            },
            checked_at=checked_at,
            kind="seal_validation",
            domain=base.get("domain"),
        )
    if parsed.get("domain"):
        pass
    record = dict(base)
    record.update(parsed)
    official = _is_official_validation_url(validation_url)
    query = _validation_query(validation_url)
    query_domain = _normalize_host_fields(query.get("domain"))
    if query_domain and query_domain["host"] != host:
        if "validation_domain_parameter_mismatch" not in record["conflicts"]:
            record["conflicts"].append("validation_domain_parameter_mismatch")
    record["seal_id"] = record.get("seal_id") or query.get("seal_id")
    record["stamp"] = record.get("stamp") or query.get("stamp")
    if not validation_url:
        record["rejection_reasons"].append("missing_validation_url")
    elif not official:
        record["rejection_reasons"].append("unofficial_validation_source")
    if record.get("conflicts"):
        record["rejection_reasons"].append("validation_domain_mismatch")
    status_key = record.get("status")
    if record["rejection_reasons"]:
        record["verification_status"] = "rejected"
        record["review_required"] = True
    elif status_key == "valid":
        record["verification_status"] = "valid"
        record["review_required"] = False
    elif status_key == "warning":
        record["verification_status"] = "warning"
        record["review_required"] = True
    elif status_key == "invalid":
        record["verification_status"] = "invalid"
        record["review_required"] = True
    else:
        record["verification_status"] = "invalid"
        record["rejection_reasons"].append("seal_status_not_valid")
        record["review_required"] = True
    if not record.get("verification_id"):
        record["verification_id"] = _stable_id(
            "tgc-seal",
            "|".join([
                str(record.get("domain") or ""),
                str(record.get("validation_url") or ""),
                str(record.get("seal_id") or ""),
                str(record.get("stamp") or ""),
            ]),
        )
    return record


def _normalize_seal_verification(
    raw: Dict[str, Any],
    *,
    default_checked_at: str,
    warnings: List[str],
) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError("invalid_seal_verification")
    checked_at = (
        _clean_text(raw.get("checked_at"))
        or _clean_text(raw.get("observed_at"))
        or _clean_text(raw.get("retrieved_at"))
        or default_checked_at
    )
    validation_url = (
        _clean_text(raw.get("validation_url"))
        or _clean_text(raw.get("source_url"))
        or _clean_text(raw.get("url"))
        or None
    )
    raw_status_value = _clean_text(raw.get("verification_status"))
    raw_status_lower = raw_status_value.casefold()
    raw_html_value = None
    for key in ("response_html", "html", "body", "raw_html"):
        if raw.get(key) is not None:
            raw_html_value = _decode_html(raw.get(key))
            break
    raw_evidence = raw.get("evidence") if isinstance(raw.get("evidence"), dict) else None
    if raw_html_value is None and raw_evidence is not None:
        if raw_evidence.get("raw_html") is not None:
            raw_html_value = _decode_html(raw_evidence.get("raw_html"))
    headers = raw.get("headers")
    if not isinstance(headers, dict):
        headers = raw.get("response_headers")
    if not isinstance(headers, dict) and raw_evidence is not None:
        headers = raw_evidence.get("headers")
    if not isinstance(headers, dict):
        headers = {}
    try:
        status_code = raw.get("http_status")
        if status_code is None:
            status_code = raw.get("status_code")
        if status_code is None and raw_evidence is not None:
            status_code = raw_evidence.get("http_status")
        status_code = int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        status_code = None
    parsed: Dict[str, Any] = {}
    evidence: Optional[Dict[str, Any]] = None
    blocked_info: Optional[Dict[str, Any]] = None

    if raw_html_value is not None:
        blocked_info = detect_tgc_block(
            raw_html_value, status_code=status_code, headers=headers
        )
    if blocked_info or raw.get("blocked") or raw_status_lower == "blocked":
        if not blocked_info:
            blocked_info = {
                "blocker": _clean_text(raw.get("blocker")) or "blocked",
                "reason": _clean_text(raw.get("reason")) or "challenge_detected",
            }
        evidence = _blocked_evidence(
            url=validation_url or _clean_text(raw.get("url")) or "",
            raw_html=raw_html_value or "",
            status_code=status_code,
            headers=headers,
            blocker=str(blocked_info.get("blocker") or "blocked"),
            reason=str(blocked_info.get("reason") or "challenge_detected"),
            retrieved_at=checked_at,
            kind=_clean_text(raw.get("kind")) or "seal_validation",
            domain=_clean_text(raw.get("domain")) or None,
        )
        if isinstance(raw.get("evidence"), dict):
            for key, value in raw["evidence"].items():
                if key == "raw_html":
                    continue
                if value and not evidence.get(key):
                    evidence[key] = value
        verification_status = "blocked"
    elif raw_status_lower == "no_seal_found":
        verification_status = "no_seal_found"
    else:
        if raw_html_value is not None:
            try:
                parsed = parse_tgc_validation_html(
                    raw_html_value,
                    url=validation_url,
                    domain=_clean_text(raw.get("domain")) or None,
                    retrieved_at=checked_at,
                    status_code=status_code,
                    headers=headers,
                )
            except SourceBlocked as exc:
                return _normalize_seal_verification(
                    {
                        **raw,
                        "blocked": True,
                        "blocker": exc.evidence.get("blocker", "blocked"),
                        "reason": exc.reason,
                        "response_html": exc.evidence.get("raw_html", ""),
                        "http_status": exc.evidence.get("http_status"),
                        "headers": exc.evidence.get("headers"),
                        "evidence": exc.evidence,
                    },
                    default_checked_at=default_checked_at,
                    warnings=warnings,
                )

        def pick(*keys: str) -> str:
            for key in keys:
                value = raw.get(key)
                if value is not None and _clean_text(value):
                    return _clean_text(value)
            for key in keys:
                value = parsed.get(key)
                if value is not None and _clean_text(value):
                    return _clean_text(value)
            return ""

        query = _validation_query(validation_url)
        domain_raw = (
            pick("domain", "host")
            or query.get("domain")
            or None
        )
        normalized_domain = _normalize_host_fields(domain_raw)
        registered_websites = _normalize_website_list(
            raw.get("registered_websites")
            if raw.get("registered_websites") is not None
            else parsed.get("registered_websites")
        )
        seal_id = pick("seal_id") or query.get("seal_id") or None
        stamp = pick("stamp") or query.get("stamp") or None
        company_name = pick("company_name", "licensee_name") or None
        licence_number = pick("licence_number", "license_number") or None
        licence_type_text = pick("licence_type_text", "license_type", "licence_type")
        type_info = (
            {
                "licence_type_text": parsed.get("licence_type_text"),
                "licence_type_tokens": parsed.get("licence_type_tokens") or [],
                "is_b2b": bool(parsed.get("is_b2b")),
                "is_b2c": bool(parsed.get("is_b2c")),
            }
            if parsed.get("licence_type_text")
            else _parse_licence_type(licence_type_text)
        )
        expiry_raw = pick("expiry_date_raw", "expiry_date", "expiration_date") or None
        expiry_date = None
        if expiry_raw:
            try:
                expiry_date = _parse_date_flexible(
                    expiry_raw, context="seal_verification:expiry_date"
                )
            except ValidationError:
                warnings.append("invalid_seal_expiry_date")
                expiry_date = None
        status_text = pick("status_text", "operating_status") or ""
        if not status_text:
            raw_status_for_seal = _clean_text(raw.get("status"))
            status_lower = raw_status_for_seal.casefold()
            if status_lower not in {
                "blocked", "no_seal_found", "rejected", "valid", "verified",
                "verified_with_conflicts",
            }:
                status_text = raw_status_for_seal
            elif status_lower in {"valid", "verified", "verified_with_conflicts"}:
                status_text = raw_status_for_seal
        if not status_text and parsed.get("status_text"):
            status_text = parsed["status_text"]
        status_key = _normalize_seal_status(status_text)
        if status_key == "unknown" and parsed.get("status"):
            status_key = parsed["status"]
        if status_key == "unknown" and raw_status_lower in {
            "valid", "verified", "verified_with_conflicts", "candidate",
        }:
            status_text = status_text or "VALID"
            status_key = "valid"
        rejection_reasons = list(raw.get("rejection_reasons") or [])
        conflicts = list(raw.get("conflicts") or [])
        if normalized_domain is None:
            rejection_reasons.append("invalid_domain")
        if not validation_url:
            rejection_reasons.append("missing_validation_url")
        elif not _is_official_validation_url(validation_url):
            rejection_reasons.append("unofficial_validation_source")
        if normalized_domain and query.get("domain"):
            query_domain = _normalize_host_fields(query["domain"])
            if query_domain and query_domain["host"] != normalized_domain["host"]:
                if "validation_domain_parameter_mismatch" not in conflicts:
                    conflicts.append("validation_domain_parameter_mismatch")
                rejection_reasons.append("validation_domain_mismatch")
        if raw_status_lower in {"warning", "invalid", "rejected"}:
            verification_status = raw_status_lower
        elif status_key == "valid":
            verification_status = "rejected" if rejection_reasons else "valid"
        elif status_key == "warning":
            verification_status = "warning"
        elif status_key == "invalid":
            verification_status = "invalid"
        else:
            rejection_reasons.append("seal_status_not_valid")
            verification_status = "invalid" if raw_status_lower not in {
                "valid", "candidate", ""
            } else "rejected"
        if verification_status in {"valid"} and not rejection_reasons:
            review_required = False
        else:
            review_required = bool(rejection_reasons or conflicts) or verification_status in {
                "warning", "invalid", "rejected",
            }
        record = {
            "verification_id": _clean_text(raw.get("verification_id")) or None,
            "domain": normalized_domain["domain"] if normalized_domain else None,
            "host": normalized_domain["host"] if normalized_domain else None,
            "domain_match": normalized_domain["domain"] if normalized_domain else None,
            "raw_domain": _clean_text(domain_raw) or None,
            "checked_at": checked_at,
            "observed_at": checked_at,
            "source_url": validation_url,
            "validation_url": validation_url,
            "seal_id": seal_id,
            "stamp": stamp,
            "seal_script_url": pick("seal_script_url") or None,
            "validation_base_url": pick("validation_base_url") or None,
            "status_text": status_text or None,
            "status": status_key,
            "company_name": company_name,
            "licence_number": licence_number,
            "licence_type_text": type_info["licence_type_text"],
            "licence_type_tokens": type_info["licence_type_tokens"],
            "is_b2b": type_info["is_b2b"],
            "is_b2c": type_info["is_b2c"],
            "expiry_date": expiry_date,
            "expiry_date_raw": expiry_raw,
            "address": pick("address") or None,
            "registered_websites": registered_websites,
            "verification_status": verification_status,
            "rejection_reasons": sorted(set(rejection_reasons)),
            "conflicts": sorted(set(conflicts)),
            "review_required": review_required,
            "matched_holder_ids": [],
            "matched_licence_ids": [],
            "evidence": evidence if isinstance(evidence, dict) else raw.get("evidence"),
            "blocker": blocked_info.get("blocker") if blocked_info else raw.get("blocker"),
            "manual_review_required": verification_status == "blocked",
        }
        if not record["verification_id"]:
            record["verification_id"] = _stable_id(
                "tgc-seal",
                "|".join([
                    str(record.get("domain") or ""),
                    str(record.get("validation_url") or ""),
                    str(record.get("seal_id") or ""),
                    str(record.get("stamp") or ""),
                ]),
            )
        return record

    # Blocked and no-seal records.
    query = _validation_query(validation_url)
    domain_raw = (
        _clean_text(raw.get("domain"))
        or _clean_text(raw.get("host"))
        or query.get("domain")
        or None
    )
    normalized_domain = _normalize_host_fields(domain_raw)
    record = {
        "verification_id": _clean_text(raw.get("verification_id")) or None,
        "domain": normalized_domain["domain"] if normalized_domain else None,
        "host": normalized_domain["host"] if normalized_domain else None,
        "domain_match": normalized_domain["domain"] if normalized_domain else None,
        "raw_domain": _clean_text(domain_raw) or None,
        "checked_at": checked_at,
        "observed_at": checked_at,
        "source_url": validation_url,
        "validation_url": validation_url,
        "seal_id": _clean_text(raw.get("seal_id")) or query.get("seal_id") or None,
        "stamp": _clean_text(raw.get("stamp")) or query.get("stamp") or None,
        "seal_script_url": _clean_text(raw.get("seal_script_url")) or None,
        "validation_base_url": _clean_text(raw.get("validation_base_url")) or None,
        "status_text": _clean_text(raw.get("status_text")) or verification_status,
        "status": verification_status,
        "company_name": _clean_text(raw.get("company_name")) or None,
        "licence_number": _clean_text(raw.get("licence_number")) or None,
        "licence_type_text": _clean_text(raw.get("licence_type_text")),
        "licence_type_tokens": _parse_licence_type(raw.get("licence_type_text"))[
            "licence_type_tokens"
        ],
        "is_b2b": _parse_licence_type(raw.get("licence_type_text"))["is_b2b"],
        "is_b2c": _parse_licence_type(raw.get("licence_type_text"))["is_b2c"],
        "expiry_date": None,
        "expiry_date_raw": None,
        "address": _clean_text(raw.get("address")) or None,
        "registered_websites": _normalize_website_list(
            raw.get("registered_websites")
        ),
        "verification_status": verification_status,
        "rejection_reasons": (
            ["blocked_requires_manual_review"]
            if verification_status == "blocked"
            else []
        ),
        "conflicts": [],
        "review_required": verification_status == "blocked",
        "matched_holder_ids": [],
        "matched_licence_ids": [],
        "evidence": evidence if isinstance(evidence, dict) else raw.get("evidence"),
        "blocker": (
            evidence.get("blocker")
            if isinstance(evidence, dict)
            else _clean_text(raw.get("blocker")) or None
        ),
        "manual_review_required": verification_status == "blocked",
    }
    if verification_status == "blocked":
        if not isinstance(record["evidence"], dict):
            record["evidence"] = _blocked_evidence(
                url=validation_url or _clean_text(raw.get("url")) or "",
                raw_html=raw_html_value or "",
                status_code=status_code,
                headers=headers,
                blocker=_clean_text(raw.get("blocker")) or "blocked",
                reason=_clean_text(raw.get("reason")) or "challenge_detected",
                retrieved_at=checked_at,
                kind=_clean_text(raw.get("kind")) or "seal_validation",
                domain=record.get("domain"),
            )
        else:
            ev = record["evidence"]
            raw_ev_html = _decode_html(ev.get("raw_html") or raw_html_value or "")
            ev.setdefault("schema", BLOCKED_EVIDENCE_SCHEMA)
            ev.setdefault("source_id", SOURCE_ID)
            ev.setdefault("retrieved_at", checked_at)
            ev.setdefault("raw_html", raw_ev_html)
            ev.setdefault("content_hash_algorithm", "sha256")
            ev.setdefault(
                "content_sha256",
                _sha256_bytes(raw_ev_html.encode("utf-8")),
            )
            ev.setdefault("byte_length", len(raw_ev_html.encode("utf-8")))
            ev.setdefault("headers", _sanitize_headers(headers))
            ev.setdefault("manual_review_required", True)
    if not record["verification_id"]:
        record["verification_id"] = _stable_id(
            "tgc-seal",
            "|".join([
                str(record.get("domain") or ""),
                str(record.get("validation_url") or ""),
                verification_status,
                str(
                    (record.get("evidence") or {}).get("content_sha256")
                    if isinstance(record.get("evidence"), dict)
                    else ""
                ),
            ]),
        )
    return record


# ---------------------------------------------------------------------------
# Source payload parsing
# ---------------------------------------------------------------------------

def parse_tgc_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Parse a raw TGC payload into register rows and seal verifications."""
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    pages = payload.get("pages")
    if pages is not None and not isinstance(pages, dict):
        raise ValidationError("invalid_payload:pages")
    pages = pages or {}
    source_url = _clean_text(payload.get("source_url")) or REGISTER_URL
    entry = pages.get(REGISTER_PAGE_KIND)
    if entry is None:
        if payload.get("license_holders_html") is not None:
            entry = payload.get("license_holders_html")
        elif payload.get("html") is not None:
            entry = payload.get("html")
        elif payload.get(REGISTER_PAGE_KIND) is not None:
            entry = payload.get(REGISTER_PAGE_KIND)
    if entry is None:
        raise ValidationError(f"missing_page:{REGISTER_PAGE_KIND}")
    entry_url = source_url
    raw_html: Any = None
    raw_sha: Optional[str] = None
    byte_length: Optional[int] = None
    content_type: Optional[str] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    http_status: Optional[int] = None
    headers: Dict[str, Any] = {}
    retrieved_at = (
        _clean_text(payload.get("retrieved_at"))
        or _iso(_now_utc(now))
    )
    if isinstance(entry, dict):
        entry_url = _clean_text(entry.get("url")) or source_url
        raw_html = entry.get("html")
        if raw_html is None:
            raw_html = entry.get("content")
        if raw_html is None:
            raw_html = entry.get("body")
        if raw_html is None and entry.get("raw_html") is not None:
            raw_html = entry.get("raw_html")
        raw_sha = _clean_text(entry.get("sha256")) or None
        try:
            if entry.get("byte_length") is not None:
                byte_length = int(entry.get("byte_length"))
        except (TypeError, ValueError):
            byte_length = None
        content_type = _clean_text(entry.get("content_type")) or None
        etag = _clean_text(entry.get("etag")) or None
        last_modified = _clean_text(entry.get("last_modified")) or None
        try:
            if entry.get("http_status") is not None:
                http_status = int(entry.get("http_status"))
            elif entry.get("status_code") is not None:
                http_status = int(entry.get("status_code"))
        except (TypeError, ValueError):
            http_status = None
        if isinstance(entry.get("headers"), dict):
            headers = entry["headers"]
        if _clean_text(entry.get("retrieved_at")):
            retrieved_at = _clean_text(entry.get("retrieved_at"))
    elif isinstance(entry, (str, bytes, bytearray)):
        raw_html = entry
    else:
        raise ValidationError(f"invalid_page:{REGISTER_PAGE_KIND}")
    if raw_html is None:
        if http_status is not None or headers or entry is not None and isinstance(entry, dict) and entry.get("blocked"):
            blocked = detect_tgc_block(
                "", status_code=http_status, headers=headers
            ) or {"blocker": "blocked", "reason": "challenge_detected"}
            evidence = _blocked_evidence(
                url=entry_url,
                raw_html="",
                status_code=http_status,
                headers=headers,
                blocker=blocked["blocker"],
                reason=blocked["reason"],
                retrieved_at=retrieved_at,
                kind="register_refresh",
            )
            raise SourceBlocked(blocked["reason"], evidence=evidence)
        raise ValidationError(f"empty_page:{REGISTER_PAGE_KIND}")
    html_text = _decode_html(raw_html)
    if not html_text.strip() and (http_status is not None or headers):
        blocked = detect_tgc_block(
            "", status_code=http_status, headers=headers
        ) or {"blocker": "blocked", "reason": "challenge_detected"}
        evidence = _blocked_evidence(
            url=entry_url,
            raw_html=html_text,
            status_code=http_status,
            headers=headers,
            blocker=blocked["blocker"],
            reason=blocked["reason"],
            retrieved_at=retrieved_at,
            kind="register_refresh",
        )
        raise SourceBlocked(blocked["reason"], evidence=evidence)
    parsed = parse_tgc_register_html(
        html_text,
        source_url=entry_url,
        as_of_date=_clean_text(payload.get("as_of_date")) or None,
        retrieved_at=retrieved_at,
        status_code=http_status,
        headers=headers,
    )
    warnings: List[str] = list(parsed.get("warnings") or [])
    html_bytes = html_text.encode("utf-8")
    document = {
        "kind": REGISTER_PAGE_KIND,
        "present": True,
        "url": entry_url,
        "title": parsed.get("title"),
        "canonical_url": parsed.get("canonical_url"),
        "page_modified_at": parsed.get("page_modified_at"),
        "description": parsed.get("description"),
        "heading": parsed.get("heading"),
        "intro_paragraphs": parsed.get("intro_paragraphs") or [],
        "sha256": raw_sha or _sha256_bytes(html_bytes),
        "data_sha256": parsed.get("data_sha256"),
        "byte_length": byte_length if byte_length is not None else len(html_bytes),
        "content_type": content_type,
        "etag": etag,
        "last_modified": last_modified,
        "http_status": http_status,
        "rows": len(parsed.get("rows") or []),
    }
    seal_raw = payload.get("seal_verifications")
    if seal_raw is None:
        seal_raw = payload.get("seal_verifications_list") or []
    if not isinstance(seal_raw, list):
        raise ValidationError("invalid_payload:seal_verifications")
    seal_verifications: List[Dict[str, Any]] = []
    seen_ids: set = set()
    for raw_record in seal_raw:
        normalized = _normalize_seal_verification(
            raw_record,
            default_checked_at=retrieved_at,
            warnings=warnings,
        )
        verification_id = str(normalized.get("verification_id") or "")
        if verification_id in seen_ids:
            raise ValidationError(
                f"duplicate_identifier:seal_verifications:{verification_id}"
            )
        seen_ids.add(verification_id)
        seal_verifications.append(normalized)
    as_of_date = _clean_text(payload.get("as_of_date")) or date.today().isoformat()
    if not _is_iso_date(as_of_date):
        as_of_date = date.today().isoformat()
    return {
        "source_url": entry_url,
        "documents": {REGISTER_PAGE_KIND: document},
        "license_holders": list(parsed.get("rows") or []),
        "seal_verifications": seal_verifications,
        "as_of_date": as_of_date,
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_register_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "company_name": row.get("company_name"),
        "company_name_normalized": row.get("company_name_normalized"),
        "licence_number": row.get("licence_number"),
        "licence_type_text": row.get("licence_type_text"),
        "licence_type_tokens": sorted(row.get("licence_type_tokens") or []),
        "expiry_date_raw": row.get("expiry_date_raw"),
        "expiry_date": row.get("expiry_date"),
    }


def _canonical_seal_verification(row: Dict[str, Any]) -> Dict[str, Any]:
    canonical = {
        key: row.get(key)
        for key in (
            "verification_id", "domain", "host", "domain_match",
            "validation_url", "source_url", "seal_id", "stamp",
            "seal_script_url", "status", "status_text", "company_name",
            "licence_number", "licence_type_text", "licence_type_tokens",
            "expiry_date", "expiry_date_raw", "registered_websites",
            "verification_status", "rejection_reasons", "conflicts",
            "review_required", "matched_holder_ids", "matched_licence_ids",
            "blocker", "manual_review_required",
        )
    }
    evidence = row.get("evidence")
    if isinstance(evidence, dict):
        canonical["evidence"] = {
            key: evidence.get(key)
            for key in (
                "schema", "kind", "url", "domain", "retrieved_at",
                "http_status", "blocker", "reason", "content_sha256",
                "byte_length",
            )
        }
    else:
        canonical["evidence"] = None
    return canonical


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    doc = documents.get(REGISTER_PAGE_KIND) or {}
    canonical_documents = {
        REGISTER_PAGE_KIND: {
            "present": bool(doc.get("present")),
            "title": doc.get("title"),
            "canonical_url": doc.get("canonical_url"),
            "page_modified_at": doc.get("page_modified_at"),
            "heading": doc.get("heading"),
        }
    }
    rows = sorted(
        (
            _canonical_register_row(row)
            for row in (source.get("license_holders") or [])
        ),
        key=lambda item: (
            str(item.get("company_name_normalized") or ""),
            tuple(item.get("licence_type_tokens") or []),
            str(item.get("expiry_date") or ""),
        ),
    )
    seals = sorted(
        (
            _canonical_seal_verification(row)
            for row in (source.get("seal_verifications") or [])
        ),
        key=lambda item: str(item.get("verification_id") or ""),
    )
    return {
        "documents": canonical_documents,
        "license_holders": rows,
        "seal_verifications": seals,
    }


def compute_tgc_content_hash(source: Dict[str, Any]) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        key: _sha256_json(value) for key, value in bundle.items()
    }
    return _sha256_json(bundle), component_hashes


# ---------------------------------------------------------------------------
# Index construction
# ---------------------------------------------------------------------------

def _holder_id(normalized_name: str) -> str:
    return _stable_id("tgc-holder", f"tgc:{normalized_name}")


def _licence_id(
    normalized_name: str,
    type_tokens: Sequence[str],
    expiry_date: Optional[str],
    expiry_raw: Optional[str],
) -> str:
    return _stable_id(
        "tgc-licence",
        "|".join([
            "tgc", normalized_name, ",".join(sorted(type_tokens)),
            expiry_date or expiry_raw or "",
        ]),
    )


def _link_domains(
    licence: Dict[str, Any],
    verification: Dict[str, Any],
    *,
    conflicts: Sequence[str],
) -> Dict[str, Any]:
    domain = str(verification.get("domain") or "")
    host = str(verification.get("host") or domain)
    return {
        "licence_id": licence.get("licence_id"),
        "holder_id": licence.get("holder_id"),
        "company_name": licence.get("company_name"),
        "licence_number": verification.get("licence_number"),
        "licence_number_source": (
            "verified_seal"
            if verification.get("licence_number")
            else "not_published_in_register"
        ),
        "licence_number_register": None,
        "licence_type_text": licence.get("licence_type_text"),
        "licence_type_tokens": list(licence.get("licence_type_tokens") or []),
        "register_expiry_date": licence.get("expiry_date"),
        "domain": domain,
        "host": host,
        "raw_domain": verification.get("raw_domain") or domain,
        "verification_id": verification.get("verification_id"),
        "seal_id": verification.get("seal_id"),
        "stamp": verification.get("stamp"),
        "validation_url": verification.get("validation_url"),
        "source_url": verification.get("source_url") or verification.get("validation_url"),
        "checked_at": verification.get("checked_at"),
        "verification_status": verification.get("verification_status"),
        "conflicts": list(conflicts),
        "review_required": bool(conflicts) or bool(verification.get("review_required")),
    }


def build_tgc_index(
    source: Dict[str, Any],
    *,
    as_of_date: Optional[str] = None,
) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    raw_rows = [
        copy.deepcopy(item) for item in (source.get("license_holders") or [])
    ]
    if not raw_rows:
        raise ValidationError("empty_table:license_holders")
    observed_date = (
        _clean_text(as_of_date)
        or _clean_text(source.get("as_of_date"))
        or date.today().isoformat()
    )
    if not _is_iso_date(observed_date):
        raise ValidationError(f"invalid_as_of_date:{observed_date}")
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])
    register_url = (
        str((documents.get(REGISTER_PAGE_KIND) or {}).get("url") or "")
        or _clean_text(source.get("source_url"))
        or REGISTER_URL
    )

    holders: Dict[str, Dict[str, Any]] = {}
    licences: List[Dict[str, Any]] = []
    licences_by_holder_name: Dict[str, List[Dict[str, Any]]] = {}
    seen_licence_ids: set = set()
    for row in raw_rows:
        normalized_name = (
            str(row.get("company_name_normalized") or "")
            or _normalize_party_name(row.get("company_name"))
        )
        if not normalized_name:
            raise ValidationError("empty_identifier:license_holders:company_name")
        holder_id = _holder_id(normalized_name)
        holder = holders.get(holder_id)
        if holder is None:
            holder = {
                "holder_id": holder_id,
                "registry": "tgc",
                "company_name": str(row.get("company_name") or "").strip(),
                "company_name_normalized": normalized_name,
                "company_name_variants": {
                    str(row.get("company_name") or "").strip()
                },
                "source_url": register_url,
                "licences": [],
            }
            holders[holder_id] = holder
        else:
            holder["company_name_variants"].add(
                str(row.get("company_name") or "").strip()
            )
        licence_id = _licence_id(
            normalized_name,
            row.get("licence_type_tokens") or [],
            row.get("expiry_date"),
            row.get("expiry_date_raw"),
        )
        if licence_id in seen_licence_ids:
            raise ValidationError(
                f"duplicate_identifier:license_holders:{licence_id}"
            )
        seen_licence_ids.add(licence_id)
        expiry_date = row.get("expiry_date")
        status = _date_status(expiry_date, observed_date)
        licence = {
            "licence_id": licence_id,
            "holder_id": holder_id,
            "company_name": str(row.get("company_name") or "").strip(),
            "company_name_normalized": normalized_name,
            "row_index": int(row.get("row_index") or len(licences) + 1),
            "licence_number": None,
            "licence_number_source": "not_published_in_register",
            "licence_type_text": row.get("licence_type_text") or "",
            "licence_type_tokens": list(row.get("licence_type_tokens") or []),
            "unknown_type_tokens": list(row.get("unknown_type_tokens") or []),
            "is_b2b": bool(row.get("is_b2b")),
            "is_b2c": bool(row.get("is_b2c")),
            "is_whitelabel": bool(row.get("is_whitelabel")),
            "expiry_date_raw": row.get("expiry_date_raw"),
            "expiry_date": expiry_date,
            "status": status,
            "status_basis": "derived_from_expiry_date",
            "as_of_date": observed_date,
            "source_url": row.get("source_url") or register_url,
            "domain_link_status": DOMAIN_LINK_STATUS,
            "domains": [],
            "domain_names": [],
            "verified_seal_ids": [],
            "verified_licence_numbers": [],
            "review_required": False,
        }
        holder["licences"].append(licence)
        licences.append(licence)
        licences_by_holder_name.setdefault(normalized_name, []).append(licence)

    seal_verifications: List[Dict[str, Any]] = []
    licence_domains: List[Dict[str, Any]] = []
    links_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    seen_verification_ids: set = set()
    for raw_verification in source.get("seal_verifications") or []:
        verification = copy.deepcopy(raw_verification)
        verification_id = str(verification.get("verification_id") or "")
        if not verification_id:
            raise ValidationError("empty_identifier:seal_verifications")
        if verification_id in seen_verification_ids:
            raise ValidationError(
                f"duplicate_identifier:seal_verifications:{verification_id}"
            )
        seen_verification_ids.add(verification_id)
        verification.setdefault("matched_holder_ids", [])
        verification.setdefault("matched_licence_ids", [])
        verification.setdefault("conflicts", [])
        verification.setdefault("rejection_reasons", [])
        preliminary = str(verification.get("verification_status") or "")
        if preliminary in {"valid", "verified", "verified_with_conflicts", "candidate"}:
            rejections = list(verification.get("rejection_reasons") or [])
            conflicts = list(verification.get("conflicts") or [])
            domain = str(verification.get("domain") or "")
            company_norm = _normalize_party_name(verification.get("company_name"))
            if not domain:
                rejections.append("invalid_domain")
            if not verification.get("validation_url"):
                rejections.append("missing_validation_url")
            elif not _is_official_validation_url(verification.get("validation_url")):
                rejections.append("unofficial_validation_source")
            if not company_norm:
                rejections.append("missing_verified_holder")
            candidate_licences: List[Dict[str, Any]] = []
            if company_norm:
                holder_licences = licences_by_holder_name.get(company_norm, [])
                if not holder_licences:
                    rejections.append("holder_not_in_register")
                else:
                    vtype_tokens = set(verification.get("licence_type_tokens") or [])
                    if vtype_tokens:
                        exact = [
                            item for item in holder_licences
                            if set(item.get("licence_type_tokens") or []) == vtype_tokens
                        ]
                        overlap = exact or [
                            item for item in holder_licences
                            if set(item.get("licence_type_tokens") or []) & vtype_tokens
                        ]
                        if not overlap:
                            rejections.append("licence_type_mismatch")
                        candidate_licences = overlap
                    else:
                        candidate_licences = list(holder_licences)
                        if len(candidate_licences) > 1:
                            conflicts.append("licence_type_ambiguous")
            registered_websites = {
                item for item in (verification.get("registered_websites") or [])
                if item
            }
            if registered_websites and domain not in registered_websites:
                rejections.append("domain_not_in_registered_websites")
            verification["rejection_reasons"] = sorted(set(rejections))
            verification["conflicts"] = sorted(set(conflicts))
            if rejections or not candidate_licences:
                verification["verification_status"] = "rejected"
                verification["review_required"] = True
                verification["matched_holder_ids"] = []
                verification["matched_licence_ids"] = []
            else:
                matched_licences: List[Tuple[Dict[str, Any], List[str]]] = []
                for licence in candidate_licences:
                    licence_conflicts = list(conflicts)
                    verification_expiry = verification.get("expiry_date")
                    if (
                        verification_expiry
                        and licence.get("expiry_date")
                        and verification_expiry != licence.get("expiry_date")
                    ):
                        licence_conflicts.append("expiry_date_mismatch")
                    if licence.get("status") == "expired":
                        licence_conflicts.append("register_entry_expired_at_observation")
                    matched_licences.append((licence, sorted(set(licence_conflicts))))
                verification["matched_holder_ids"] = sorted({
                    item.get("holder_id")
                    for item, _ in matched_licences
                    if item.get("holder_id")
                })
                verification["matched_licence_ids"] = sorted({
                    item.get("licence_id")
                    for item, _ in matched_licences
                    if item.get("licence_id")
                })
                all_conflicts = sorted({
                    conflict
                    for _, item_conflicts in matched_licences
                    for conflict in item_conflicts
                })
                verification["conflicts"] = all_conflicts
                if all_conflicts:
                    verification["verification_status"] = "verified_with_conflicts"
                    verification["review_required"] = True
                else:
                    verification["verification_status"] = "verified"
                    verification["review_required"] = False
                for licence, licence_conflicts in matched_licences:
                    link = _link_domains(
                        licence,
                        verification,
                        conflicts=licence_conflicts,
                    )
                    key = (str(licence.get("licence_id") or ""), str(link.get("domain") or ""))
                    if key in links_by_key:
                        continue
                    links_by_key[key] = link
                    licence_domains.append(link)
                    licence["domains"].append({
                        "raw": verification.get("raw_domain") or link["domain"],
                        "host": link["host"],
                        "domain": link["domain"],
                        "path": "",
                        "verification_id": verification_id,
                        "seal_id": verification.get("seal_id"),
                        "validation_url": verification.get("validation_url"),
                        "source_url": verification.get("source_url"),
                        "checked_at": verification.get("checked_at"),
                        "verification_status": verification.get("verification_status"),
                        "conflicts": licence_conflicts,
                        "review_required": bool(licence_conflicts),
                    })
                    if verification.get("seal_id") and verification["seal_id"] not in licence["verified_seal_ids"]:
                        licence["verified_seal_ids"].append(verification["seal_id"])
                    if verification.get("licence_number") and verification["licence_number"] not in licence["verified_licence_numbers"]:
                        licence["verified_licence_numbers"].append(verification["licence_number"])
                    if licence_conflicts:
                        licence["review_required"] = True
        else:
            verification["matched_holder_ids"] = []
            verification["matched_licence_ids"] = []
            verification["verification_status"] = (
                preliminary if preliminary in _VALIDATION_STATUSES else "rejected"
            )
            if verification["verification_status"] == "blocked":
                verification["review_required"] = True
                verification["manual_review_required"] = True
            elif verification["verification_status"] in {"warning", "invalid", "rejected"}:
                verification["review_required"] = True
            elif verification["verification_status"] == "no_seal_found":
                verification["review_required"] = False
            verification.setdefault(
                "blocker",
                (verification.get("evidence") or {}).get("blocker")
                if isinstance(verification.get("evidence"), dict)
                else None,
            )
        if not verification.get("review_required"):
            verification["review_required"] = False
        verification["manual_review_required"] = (
            verification["verification_status"] == "blocked"
        )
        seal_verifications.append(verification)

    licensees: List[Dict[str, Any]] = []
    for holder in sorted(
        holders.values(),
        key=lambda item: (
            str(item.get("company_name") or "").casefold(),
            str(item.get("holder_id") or ""),
        ),
    ):
        licences_sorted = sorted(
            holder["licences"],
            key=lambda item: (
                int(item.get("row_index") or 0),
                str(item.get("licence_id") or ""),
            ),
        )
        holder["licences"] = licences_sorted
        holder["company_name_variants"] = sorted(
            {name for name in holder.get("company_name_variants") or set() if name}
        )
        holder["licence_ids"] = [item["licence_id"] for item in licences_sorted]
        holder["licence_numbers"] = sorted({
            number
            for item in licences_sorted
            for number in (item.get("verified_licence_numbers") or [])
            if number
        })
        holder["domains"] = sorted({
            domain
            for item in licences_sorted
            for domain in (item.get("domain_names") or [])
        })
        for licence in licences_sorted:
            licence["domain_names"] = sorted({
                item.get("domain") for item in (licence.get("domains") or [])
                if item.get("domain")
            })
            licence["verified_seal_ids"] = sorted(set(
                licence.get("verified_seal_ids") or []
            ))
            licence["verified_licence_numbers"] = sorted(set(
                licence.get("verified_licence_numbers") or []
            ))
        holder["domains"] = sorted({
            domain
            for item in licences_sorted
            for domain in (item.get("domain_names") or [])
        })
        holder["status_counts"] = dict(sorted(Counter(
            str(item.get("status") or "unknown") for item in licences_sorted
        ).items()))
        holder["review_required"] = any(
            bool(item.get("review_required")) for item in licences_sorted
        )
        licensees.append(holder)

    licence_domains.sort(
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("licence_id") or ""),
        )
    )
    domain_aggregates: Dict[str, Dict[str, Any]] = {}
    for link in licence_domains:
        domain = str(link.get("domain") or "")
        aggregate = domain_aggregates.get(domain)
        if aggregate is None:
            aggregate = {
                "domain": domain,
                "hosts": set(),
                "licence_ids": set(),
                "licence_numbers": set(),
                "holder_ids": set(),
                "holder_names": set(),
                "verification_ids": set(),
                "validation_urls": set(),
                "verification_statuses": set(),
                "review_required": False,
            }
            domain_aggregates[domain] = aggregate
        aggregate["hosts"].add(str(link.get("host") or ""))
        aggregate["licence_ids"].add(str(link.get("licence_id") or ""))
        if link.get("licence_number"):
            aggregate["licence_numbers"].add(str(link.get("licence_number")))
        aggregate["holder_ids"].add(str(link.get("holder_id") or ""))
        aggregate["holder_names"].add(str(link.get("company_name") or ""))
        aggregate["verification_ids"].add(str(link.get("verification_id") or ""))
        if link.get("validation_url"):
            aggregate["validation_urls"].add(str(link.get("validation_url")))
        aggregate["verification_statuses"].add(str(link.get("verification_status") or ""))
        if link.get("review_required"):
            aggregate["review_required"] = True
    domains: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        licence_ids = sorted(filter(None, aggregate["licence_ids"]))
        holder_ids = sorted(filter(None, aggregate["holder_ids"]))
        domains.append({
            "domain": domain,
            "hosts": sorted(filter(None, aggregate["hosts"])),
            "licence_ids": licence_ids,
            "licence_numbers": sorted(filter(None, aggregate["licence_numbers"])),
            "holder_ids": holder_ids,
            "holder_names": sorted(filter(None, aggregate["holder_names"])),
            "licence_count": len(licence_ids),
            "holder_count": len(holder_ids),
            "is_multi_holder": len(holder_ids) > 1,
            "verification_ids": sorted(filter(None, aggregate["verification_ids"])),
            "validation_urls": sorted(filter(None, aggregate["validation_urls"])),
            "verification_statuses": sorted(filter(None, aggregate["verification_statuses"])),
            "has_verified_seal": True,
            "review_required": bool(aggregate["review_required"]),
        })

    status_counts = {
        "expiry_status": dict(sorted(Counter(
            str(item.get("status") or "unknown") for item in licences
        ).items())),
        "seal_verifications": dict(sorted(Counter(
            str(item.get("verification_status") or "unknown")
            for item in seal_verifications
        ).items())),
    }
    counts = {
        "licensees": len(licensees),
        "licences": len(licences),
        "b2b_licences": sum(1 for item in licences if item.get("is_b2b")),
        "b2c_licences": sum(1 for item in licences if item.get("is_b2c")),
        "active_licences": sum(1 for item in licences if item.get("status") == "active"),
        "expired_licences": sum(1 for item in licences if item.get("status") == "expired"),
        "unknown_expiry_licences": sum(1 for item in licences if item.get("status") == "unknown"),
        "expiry_dates_present": sum(1 for item in licences if item.get("expiry_date")),
        "licence_numbers_published": 0,
        "missing_licence_numbers": len(licences),
        "licensees_with_multiple_licences": sum(
            1 for item in licensees if len(item.get("licences") or []) > 1
        ),
        "domains": len(licence_domains),
        "unique_domains": len(domains),
        "domains_with_multiple_holders": sum(
            1 for item in domains if item.get("is_multi_holder")
        ),
        "seal_verifications": len(seal_verifications),
        "verified_seal_verifications": sum(
            1 for item in seal_verifications
            if item.get("verification_status") == "verified"
        ),
        "verified_with_conflicts_seal_verifications": sum(
            1 for item in seal_verifications
            if item.get("verification_status") == "verified_with_conflicts"
        ),
        "blocked_seal_verifications": sum(
            1 for item in seal_verifications
            if item.get("verification_status") == "blocked"
        ),
        "warning_seal_verifications": sum(
            1 for item in seal_verifications
            if item.get("verification_status") == "warning"
        ),
        "invalid_seal_verifications": sum(
            1 for item in seal_verifications
            if item.get("verification_status") == "invalid"
        ),
        "rejected_seal_verifications": sum(
            1 for item in seal_verifications
            if item.get("verification_status") == "rejected"
        ),
        "no_seal_found_seal_verifications": sum(
            1 for item in seal_verifications
            if item.get("verification_status") == "no_seal_found"
        ),
        "review_required_seal_verifications": sum(
            1 for item in seal_verifications if item.get("review_required")
        ),
        "manual_review_seal_verifications": sum(
            1 for item in seal_verifications if item.get("manual_review_required")
        ),
    }
    doc = documents.get(REGISTER_PAGE_KIND) or {}
    tables = {
        REGISTER_PAGE_KIND: {
            "present": bool(doc.get("present", True)),
            "url": doc.get("url"),
            "canonical_url": doc.get("canonical_url"),
            "title": doc.get("title"),
            "page_modified_at": doc.get("page_modified_at"),
            "sha256": doc.get("sha256"),
            "data_sha256": doc.get("data_sha256"),
            "byte_length": doc.get("byte_length"),
            "http_status": doc.get("http_status"),
            "rows": len(raw_rows),
            "fields": [
                "company_name", "licence_number", "licence_type",
                "expiry_date", "status",
            ],
        },
        "seal_verifications": {
            "present": bool(seal_verifications),
            "records": len(seal_verifications),
            "verified": counts["verified_seal_verifications"],
            "verified_with_conflicts": counts[
                "verified_with_conflicts_seal_verifications"
            ],
            "blocked": counts["blocked_seal_verifications"],
            "verified_links": len(licence_domains),
            "fields": [
                "verification_id", "domain", "validation_url", "seal_id",
                "company_name", "licence_number", "licence_type", "expiry_date",
                "status", "verification_status", "review_required",
            ],
        },
    }

    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": register_url,
        "register_url": register_url,
        "validation_url": VALIDATE_URL,
        "parser_version": PARSER_VERSION,
        "as_of_date": observed_date,
        "counts": counts,
        "status_counts": status_counts,
        "domain_linking": {
            "domains_published": False,
            "domain_status": DOMAIN_LINK_STATUS,
            "requires_verified_seal": True,
            "official_validation_hosts": list(OFFICIAL_VALIDATION_HOSTS),
            "note": DOMAIN_LINK_NOTE,
        },
        "notes": [
            "TGC publishes holder, licence type and expiry date only. Licence numbers are not published by the register and are kept as null.",
            "Licence status is derived from the expiry date compared with as_of_date; it is not a separate published status field.",
            "Domains are never inferred from company names. A domain is linked only through a valid seal result from the official validation endpoint that matches a current register row.",
            "Blocked register or validation responses are retained as dated evidence and queued for manual review; they never create a confirmed domain link.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; warnings are retained for review.",
        ],
        "tables": tables,
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "licensees": licensees,
        "licence_domains": licence_domains,
        "domains": domains,
        "seal_verifications": seal_verifications,
    }


def parse_tgc_register_payload(
    payload: Dict[str, Any],
    *,
    as_of_date: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    source = parse_tgc_source_payload(payload, now=now)
    return build_tgc_index(
        source,
        as_of_date=as_of_date or source.get("as_of_date"),
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_tgc_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    """Validate a TGC index against structural rules and the last snapshot."""
    if not isinstance(index, dict):
        raise ValidationError("invalid_index_shape")
    for key in (
        "licensees", "licence_domains", "domains", "seal_verifications",
    ):
        if not isinstance(index.get(key), list):
            raise ValidationError(f"invalid_index_shape:{key}")
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    for key in ("licences", "licensees", "expiry_dates_present"):
        if int(counts.get(key) or 0) <= 0:
            raise ValidationError(f"empty_index:{key}")
    tables = index.get("tables") if isinstance(index.get("tables"), dict) else {}
    if not isinstance(tables.get(REGISTER_PAGE_KIND), dict):
        raise ValidationError(
            f"missing_table_summary:{REGISTER_PAGE_KIND}"
        )
    if not tables[REGISTER_PAGE_KIND].get("present"):
        raise ValidationError(f"missing_required_page:{REGISTER_PAGE_KIND}")
    if not isinstance(tables.get("seal_verifications"), dict):
        raise ValidationError("missing_table_summary:seal_verifications")
    domain_linking = index.get("domain_linking")
    if not isinstance(domain_linking, dict) or not domain_linking.get(
        "requires_verified_seal"
    ):
        raise ValidationError("invalid_domain_linking_policy")
    as_of_date = str(index.get("as_of_date") or "")
    if not _is_iso_date(as_of_date):
        raise ValidationError("invalid_as_of_date")

    licence_map: Dict[str, Dict[str, Any]] = {}
    holder_ids: set = set()
    licence_count = 0
    for licensee in index.get("licensees") or []:
        if not isinstance(licensee, dict):
            raise ValidationError("invalid_licensee")
        holder_id = str(licensee.get("holder_id") or "").strip()
        if not holder_id:
            raise ValidationError("empty_identifier:licensees:holder_id")
        if holder_id in holder_ids:
            raise ValidationError(f"duplicate_identifier:licensees:{holder_id}")
        holder_ids.add(holder_id)
        if str(licensee.get("registry") or "") != "tgc":
            raise ValidationError(f"invalid_registry:licensees:{holder_id}")
        if not str(licensee.get("company_name") or "").strip():
            raise ValidationError(f"empty_identifier:licensees:{holder_id}")
        licences = licensee.get("licences")
        if not isinstance(licences, list) or not licences:
            raise ValidationError(f"empty_identifier:licensees:licences:{holder_id}")
        if licensee.get("licence_ids") != [
            item.get("licence_id") for item in licences if isinstance(item, dict)
        ]:
            raise ValidationError(f"licence_id_mismatch:licensees:{holder_id}")
        for licence in licences:
            if not isinstance(licence, dict):
                raise ValidationError("invalid_licence")
            licence_id = str(licence.get("licence_id") or "").strip()
            if not licence_id:
                raise ValidationError("empty_identifier:licences:licence_id")
            if licence_id in licence_map:
                raise ValidationError(f"duplicate_identifier:licences:{licence_id}")
            if str(licence.get("holder_id") or "") != holder_id:
                raise ValidationError(f"holder_id_mismatch:licences:{licence_id}")
            if not str(licence.get("company_name") or "").strip():
                raise ValidationError(f"empty_identifier:licences:company_name:{licence_id}")
            if licence.get("licence_number") is not None:
                raise ValidationError(f"unexpected_licence_number:licences:{licence_id}")
            if licence.get("licence_number_source") != "not_published_in_register":
                raise ValidationError(f"invalid_licence_number_source:{licence_id}")
            expiry_date = licence.get("expiry_date")
            if expiry_date is not None and not _is_iso_date(expiry_date):
                raise ValidationError(f"invalid_date:licences:{licence_id}:expiry_date")
            expected_status = _date_status(expiry_date, as_of_date)
            if licence.get("status") != expected_status:
                raise ValidationError(f"invalid_status:licences:{licence_id}")
            if licence.get("domain_link_status") != DOMAIN_LINK_STATUS:
                raise ValidationError(f"invalid_domain_link_status:{licence_id}")
            for domain in licence.get("domains") or []:
                if not isinstance(domain, dict):
                    raise ValidationError(f"invalid_domain:licences:{licence_id}")
                host = str(domain.get("host") or "")
                match_domain = str(domain.get("domain") or "")
                expected = host[4:] if host.startswith("www.") else host
                if not host or not match_domain or expected != match_domain:
                    raise ValidationError(
                        f"domain_mismatch:licences:{licence_id}:{host}:{match_domain}"
                    )
            licence_map[licence_id] = licence
            licence_count += 1

    verification_map: Dict[str, Dict[str, Any]] = {}
    for verification in index.get("seal_verifications") or []:
        if not isinstance(verification, dict):
            raise ValidationError("invalid_seal_verification")
        verification_id = str(verification.get("verification_id") or "").strip()
        if not verification_id:
            raise ValidationError("empty_identifier:seal_verifications")
        if verification_id in verification_map:
            raise ValidationError(
                f"duplicate_identifier:seal_verifications:{verification_id}"
            )
        verification_map[verification_id] = verification
        status = str(verification.get("verification_status") or "")
        if status not in _VALIDATION_STATUSES:
            raise ValidationError(f"invalid_seal_verification_status:{verification_id}")
        if not isinstance(verification.get("matched_licence_ids"), list):
            raise ValidationError(f"invalid_matched_licences:{verification_id}")
        for licence_id in verification.get("matched_licence_ids") or []:
            if str(licence_id) not in licence_map:
                raise ValidationError(
                    f"missing_licence_reference:{verification_id}"
                )
        if status in {"verified", "verified_with_conflicts"}:
            if not _is_official_validation_url(verification.get("validation_url")):
                raise ValidationError(
                    f"unofficial_validation_source:{verification_id}"
                )
            if not verification.get("matched_licence_ids"):
                raise ValidationError(
                    f"verified_without_licence_match:{verification_id}"
                )
            if not str(verification.get("company_name") or "").strip():
                raise ValidationError(
                    f"verified_without_holder:{verification_id}"
                )
            if status == "verified" and verification.get("conflicts"):
                raise ValidationError(f"verified_with_conflicts_flag:{verification_id}")
            if status == "verified_with_conflicts" and not verification.get("conflicts"):
                raise ValidationError(f"missing_conflicts:{verification_id}")
        else:
            if verification.get("matched_licence_ids"):
                raise ValidationError(
                    f"unverified_with_licence_match:{verification_id}"
                )
        if status == "blocked":
            evidence = verification.get("evidence")
            if not isinstance(evidence, dict):
                raise ValidationError(f"missing_blocked_evidence:{verification_id}")
            for key in ("content_sha256", "retrieved_at", "http_status", "blocker"):
                if evidence.get(key) is None:
                    raise ValidationError(
                        f"incomplete_blocked_evidence:{verification_id}:{key}"
                    )
            if len(str(evidence.get("content_sha256") or "")) != 64:
                raise ValidationError(
                    f"invalid_evidence_hash:{verification_id}"
                )
            if not verification.get("review_required"):
                raise ValidationError(
                    f"blocked_without_review:{verification_id}"
                )

    link_keys: set = set()
    for link in index.get("licence_domains") or []:
        if not isinstance(link, dict):
            raise ValidationError("invalid_licence_domain_link")
        licence_id = str(link.get("licence_id") or "")
        licence = licence_map.get(licence_id)
        if licence is None:
            raise ValidationError(
                f"missing_licence_reference:licence_domains:{licence_id}"
            )
        verification_id = str(link.get("verification_id") or "")
        verification = verification_map.get(verification_id)
        if verification is None:
            raise ValidationError(
                f"missing_verification_reference:licence_domains:{verification_id}"
            )
        if verification.get("verification_status") not in {
            "verified", "verified_with_conflicts",
        }:
            raise ValidationError(
                f"link_without_verified_seal:licence_domains:{verification_id}"
            )
        if licence_id not in (verification.get("matched_licence_ids") or []):
            raise ValidationError(
                f"verification_licence_mismatch:licence_domains:{verification_id}"
            )
        domain = str(link.get("domain") or "")
        host = str(link.get("host") or "")
        if not domain or not host:
            raise ValidationError(f"invalid_domain:licence_domains:{licence_id}")
        expected = host[4:] if host.startswith("www.") else host
        if expected != domain:
            raise ValidationError(f"domain_mismatch:licence_domains:{licence_id}")
        if domain != str(verification.get("domain") or ""):
            raise ValidationError(
                f"verification_domain_mismatch:licence_domains:{verification_id}"
            )
        if not _is_official_validation_url(link.get("validation_url")):
            raise ValidationError(
                f"unofficial_validation_source:licence_domains:{verification_id}"
            )
        if not any(
            item.get("domain") == domain
            and item.get("host") == host
            and item.get("verification_id") == verification_id
            for item in (licence.get("domains") or [])
        ):
            raise ValidationError(
                f"domain_link_mismatch:licence_domains:{licence_id}"
            )
        key = (licence_id, domain, verification_id)
        if key in link_keys:
            raise ValidationError(
                f"duplicate_identifier:licence_domains:{licence_id}:{domain}"
            )
        link_keys.add(key)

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
        if not domain_row.get("has_verified_seal"):
            raise ValidationError(f"domain_without_verified_seal:{domain}")
        for licence_id in domain_row.get("licence_ids") or []:
            if str(licence_id) not in licence_map:
                raise ValidationError(
                    f"missing_licence_reference:domains:{licence_id}"
                )
        for verification_id in domain_row.get("verification_ids") or []:
            verification = verification_map.get(str(verification_id))
            if verification is None:
                raise ValidationError(
                    f"missing_verification_reference:domains:{verification_id}"
                )
            if verification.get("verification_status") not in {
                "verified", "verified_with_conflicts",
            }:
                raise ValidationError(
                    f"domain_with_unverified_seal:domains:{verification_id}"
                )
        if int(domain_row.get("holder_count") or 0) != len(
            domain_row.get("holder_ids") or []
        ):
            raise ValidationError(f"holder_count_mismatch:domains:{domain}")
        if int(domain_row.get("licence_count") or 0) != len(
            domain_row.get("licence_ids") or []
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

    derived_by_status = Counter(
        str(item.get("verification_status") or "unknown")
        for item in verification_map.values()
    )
    derived = {
        "licences": licence_count,
        "licensees": len(holder_ids),
        "expiry_dates_present": sum(
            1 for item in licence_map.values() if item.get("expiry_date")
        ),
        "domains": len(index.get("licence_domains") or []),
        "unique_domains": len(domain_names),
        "seal_verifications": len(verification_map),
        "verified_seal_verifications": derived_by_status["verified"],
        "verified_with_conflicts_seal_verifications": derived_by_status[
            "verified_with_conflicts"
        ],
        "blocked_seal_verifications": derived_by_status["blocked"],
        "warning_seal_verifications": derived_by_status["warning"],
        "invalid_seal_verifications": derived_by_status["invalid"],
        "rejected_seal_verifications": derived_by_status["rejected"],
        "no_seal_found_seal_verifications": derived_by_status["no_seal_found"],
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

def _licence_map_by_holder_type(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for licensee in index.get("licensees") or []:
        for licence in licensee.get("licences") or []:
            key = "|".join([
                str(licence.get("company_name_normalized") or ""),
                ",".join(sorted(licence.get("licence_type_tokens") or [])),
            ])
            if key in result:
                key = f"{key}:{licence.get('licence_id')}"
            result[key] = {
                "licence_id": licence.get("licence_id"),
                "company_name": licence.get("company_name"),
                "licence_number": licence.get("licence_number"),
                "licence_type_text": licence.get("licence_type_text"),
                "licence_type_tokens": sorted(
                    licence.get("licence_type_tokens") or []
                ),
                "expiry_date": licence.get("expiry_date"),
                "status": licence.get("status"),
                "domain_names": sorted(licence.get("domain_names") or []),
            }
    return result


def _seal_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for record in index.get("seal_verifications") or []:
        verification_id = str(record.get("verification_id") or "")
        if not verification_id:
            continue
        result[verification_id] = {
            "domain": record.get("domain"),
            "company_name": record.get("company_name"),
            "verification_status": record.get("verification_status"),
            "status": record.get("status"),
            "matched_licence_ids": sorted(record.get("matched_licence_ids") or []),
            "conflicts": sorted(record.get("conflicts") or []),
            "rejection_reasons": sorted(record.get("rejection_reasons") or []),
            "review_required": bool(record.get("review_required")),
        }
    return result


def _domain_link_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for link in index.get("licence_domains") or []:
        key = "|".join([
            str(link.get("licence_id") or ""),
            str(link.get("domain") or ""),
            str(link.get("verification_id") or ""),
        ])
        result[key] = {
            "domain": link.get("domain"),
            "company_name": link.get("company_name"),
            "verification_status": link.get("verification_status"),
            "review_required": bool(link.get("review_required")),
        }
    return result


def compute_tgc_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
    prev_licences = _licence_map_by_holder_type(previous)
    new_licences = _licence_map_by_holder_type(current)
    prev_licensees = {
        str(item.get("holder_id") or ""): str(item.get("company_name") or "")
        for item in (previous.get("licensees") or [])
        if item.get("holder_id")
    }
    new_licensees = {
        str(item.get("holder_id") or ""): str(item.get("company_name") or "")
        for item in (current.get("licensees") or [])
        if item.get("holder_id")
    }
    expiry_changes = []
    status_changes = []
    for key in sorted(set(prev_licences) & set(new_licences)):
        before, after = prev_licences[key], new_licences[key]
        if before["expiry_date"] != after["expiry_date"]:
            expiry_changes.append({
                "licence_id": after["licence_id"],
                "company_name": after["company_name"],
                "licence_type": after["licence_type_text"],
                "from": before["expiry_date"],
                "to": after["expiry_date"],
            })
        if before["status"] != after["status"]:
            status_changes.append({
                "licence_id": after["licence_id"],
                "company_name": after["company_name"],
                "licence_type": after["licence_type_text"],
                "from": before["status"],
                "to": after["status"],
            })
    prev_seals = _seal_map(previous)
    new_seals = _seal_map(current)
    seals_added = []
    for verification_id in sorted(set(new_seals) - set(prev_seals)):
        row = new_seals[verification_id]
        seals_added.append({
            "verification_id": verification_id,
            "domain": row.get("domain"),
            "company_name": row.get("company_name"),
            "verification_status": row.get("verification_status"),
        })
    seals_removed = []
    for verification_id in sorted(set(prev_seals) - set(new_seals)):
        row = prev_seals[verification_id]
        seals_removed.append({
            "verification_id": verification_id,
            "domain": row.get("domain"),
            "company_name": row.get("company_name"),
            "verification_status": row.get("verification_status"),
        })
    seal_status_changes = []
    for verification_id in sorted(set(prev_seals) & set(new_seals)):
        before, after = prev_seals[verification_id], new_seals[verification_id]
        if (
            before["verification_status"] != after["verification_status"]
            or before["matched_licence_ids"] != after["matched_licence_ids"]
            or before["conflicts"] != after["conflicts"]
        ):
            seal_status_changes.append({
                "verification_id": verification_id,
                "from": {
                    "verification_status": before["verification_status"],
                    "matched_licence_ids": before["matched_licence_ids"],
                    "conflicts": before["conflicts"],
                },
                "to": {
                    "verification_status": after["verification_status"],
                    "matched_licence_ids": after["matched_licence_ids"],
                    "conflicts": after["conflicts"],
                },
            })
    prev_links = _domain_link_map(previous)
    new_links = _domain_link_map(current)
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
        "licensees_added": len(set(new_licensees) - set(prev_licensees)),
        "licensees_removed": len(set(prev_licensees) - set(new_licensees)),
        "licences_added": len(set(new_licences) - set(prev_licences)),
        "licences_removed": len(set(prev_licences) - set(new_licences)),
        "licence_expiry_changes": expiry_changes[:100],
        "licence_expiry_change_count": len(expiry_changes),
        "licence_status_changes": status_changes[:100],
        "licence_status_change_count": len(status_changes),
        "seal_verifications_added": seals_added[:100],
        "seal_verifications_added_count": len(seals_added),
        "seal_verifications_removed": seals_removed[:100],
        "seal_verifications_removed_count": len(seals_removed),
        "seal_verification_status_changes": seal_status_changes[:100],
        "seal_verification_status_change_count": len(seal_status_changes),
        "domain_links_added": links_added[:100],
        "domain_links_added_count": len(links_added),
        "domain_links_removed": links_removed[:100],
        "domain_links_removed_count": len(links_removed),
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_tgc_register_text(index: Dict[str, Any]) -> str:
    """Render the full TGC index as a readable text file."""
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    lines: List[str] = [
        "Tobique Gaming Commission (TGC) License Holder Register",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', REGISTER_URL)}",
        f"Validation URL: {index.get('validation_url', VALIDATE_URL)}",
        f"As of date: {index.get('as_of_date', '')}",
        "Domain linking: " + DOMAIN_LINK_NOTE,
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "LICENSEES AND LICENCES",
        "",
    ]
    for licensee in index.get("licensees") or []:
        lines.append(
            f"Licensee {licensee.get('holder_id', '')} | "
            f"{licensee.get('company_name', '')} | "
            f"Licences: {len(licensee.get('licences') or [])} | "
            f"Verified domains: {len(licensee.get('domains') or [])}"
        )
        variants = licensee.get("company_name_variants") or []
        if len(variants) > 1:
            lines.append("  Name variants: " + " | ".join(variants))
        for licence in licensee.get("licences") or []:
            flags = ",".join(licence.get("licence_type_tokens") or []) or "-"
            lines.append(
                f"  Licence [{licence.get('licence_id', '')}] | number=not published | "
                f"expiry={licence.get('expiry_date') or '?'} ({licence.get('status', '')}) | "
                f"type={licence.get('licence_type_text', '')} [{flags}]"
            )
            for domain in licence.get("domains") or []:
                lines.append(
                    f"    Verified domain: {domain.get('domain', '')} | "
                    f"seal={domain.get('seal_id') or '?'} | "
                    f"status={domain.get('verification_status', '')} | "
                    f"validation={domain.get('validation_url') or ''} | "
                    f"conflicts={','.join(domain.get('conflicts') or []) or 'none'}"
                )
        lines.append("")

    lines.extend(["DOMAINS (VERIFIED SEALS ONLY)", ""])
    if not index.get("domains"):
        lines.append("none (verified seal required before linking a domain)")
    for domain in index.get("domains") or []:
        lines.append(
            f"{domain.get('domain', '')} | licences={domain.get('licence_count', 0)} | "
            f"holders={domain.get('holder_count', 0)} | "
            f"multi_holder={str(bool(domain.get('is_multi_holder'))).lower()} | "
            f"verification_ids={','.join(domain.get('verification_ids') or [])}"
        )
    lines.append("")

    lines.extend(["SEAL VERIFICATIONS", ""])
    if not index.get("seal_verifications"):
        lines.append("none")
    for record in index.get("seal_verifications") or []:
        lines.append(
            f"{record.get('verification_status', '').upper()} | "
            f"domain={record.get('domain') or '?'} | "
            f"holder={record.get('company_name') or '?'} | "
            f"licence_number={record.get('licence_number') or 'not published'} | "
            f"type={record.get('licence_type_text') or '?'} | "
            f"expiry={record.get('expiry_date') or '?'} | "
            f"seal={record.get('seal_id') or '?'}"
        )
        lines.append(
            f"  Verification ID: {record.get('verification_id', '')} | "
            f"validation={record.get('validation_url') or ''} | "
            f"checked_at={record.get('checked_at') or ''} | "
            f"review_required={str(bool(record.get('review_required'))).lower()}"
        )
        if record.get("rejection_reasons"):
            lines.append(
                "  Rejections: " + ",".join(record.get("rejection_reasons") or [])
            )
        if record.get("conflicts"):
            lines.append(
                "  Conflicts: " + ",".join(record.get("conflicts") or [])
            )
        if isinstance(record.get("evidence"), dict):
            evidence = record["evidence"]
            lines.append(
                f"  Blocked evidence: {evidence.get('blocker')} | "
                f"http_status={evidence.get('http_status')} | "
                f"retrieved_at={evidence.get('retrieved_at')} | "
                f"sha256={evidence.get('content_sha256')}"
            )
        lines.append("")

    warnings = index.get("warnings") or []
    if warnings:
        lines.append("WARNINGS")
        lines.append("; ".join(str(item) for item in warnings))
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Manual review queue and blocked evidence persistence
# ---------------------------------------------------------------------------

def _review_queue_path(root: Path) -> Path:
    return root / "manual_review_queue.jsonl"


def _load_review_queue_ids(root: Path) -> set:
    path = _review_queue_path(root)
    ids: set = set()
    if not path.is_file():
        return ids
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("event_id"):
                ids.add(str(item["event_id"]))
    except OSError:
        pass
    return ids


def _append_manual_review(root: Path, entry: Dict[str, Any]) -> bool:
    event_id = str(entry.get("event_id") or "")
    if not event_id:
        return False
    if event_id in _load_review_queue_ids(root):
        return False
    try:
        root.mkdir(parents=True, exist_ok=True)
        with _review_queue_path(root).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        return True
    except OSError:
        return False


def _write_blocked_evidence(
    root: Path,
    *,
    run_id: str,
    evidence: Dict[str, Any],
    suffix: str = "",
) -> Dict[str, Any]:
    blocked_dir = root / "blocked"
    blocked_dir.mkdir(parents=True, exist_ok=True)
    stem = run_id + (f"-{suffix}" if suffix else "")
    raw_html = _decode_html(evidence.get("raw_html"))
    html_rel = f"blocked/{stem}.html"
    json_rel = f"blocked/{stem}.json"
    _atomic_write_text(root / html_rel, raw_html)
    evidence_doc = {
        key: value for key, value in evidence.items() if key != "raw_html"
    }
    evidence_doc["schema"] = evidence_doc.get("schema") or BLOCKED_EVIDENCE_SCHEMA
    evidence_doc["source_id"] = SOURCE_ID
    evidence_doc["run_id"] = run_id
    evidence_doc["raw_html_file"] = html_rel
    _atomic_write_json(root / json_rel, evidence_doc)
    return {
        "evidence_json": json_rel,
        "evidence_html": html_rel,
        "content_sha256": evidence_doc.get("content_sha256"),
        "blocker": evidence_doc.get("blocker"),
        "http_status": evidence_doc.get("http_status"),
        "retrieved_at": evidence_doc.get("retrieved_at"),
        "url": evidence_doc.get("url"),
        "domain": evidence_doc.get("domain"),
    }


def _record_register_blocked(
    root: Path,
    *,
    run_id: str,
    reason: str,
    evidence: Dict[str, Any],
    retrieved_at: str,
    previous_manifest: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    evidence_paths = _write_blocked_evidence(
        root, run_id=run_id, evidence=evidence
    )
    event_id = f"tgc-register-blocked:{run_id}"
    queue_entry = {
        "schema": REVIEW_QUEUE_SCHEMA,
        "event_id": event_id,
        "queued_at": retrieved_at,
        "source_id": SOURCE_ID,
        "kind": "register_blocked",
        "status": "open",
        "run_id": run_id,
        "reason": reason,
        "url": evidence.get("url"),
        "blocker": evidence.get("blocker"),
        "http_status": evidence.get("http_status"),
        "content_sha256": evidence.get("content_sha256"),
        "evidence_json": evidence_paths["evidence_json"],
        "evidence_html": evidence_paths["evidence_html"],
        "review_required": True,
    }
    queued = _append_manual_review(root, queue_entry)
    failure = {
        "schema": MANIFEST_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "run_id": run_id,
        "retrieved_at": retrieved_at,
        "source_url": evidence.get("url") or REGISTER_URL,
        "status": "blocked",
        "reason": reason,
        "blocker": evidence.get("blocker"),
        "http_status": evidence.get("http_status"),
        "content_hash": evidence.get("content_sha256"),
        "parser_version": PARSER_VERSION,
        "previous_snapshot": (previous_manifest or {}).get("snapshot_id"),
        "blocked_evidence": evidence_paths,
        "manual_review_queued": queued,
        "manual_review_event_id": event_id,
    }
    _record_failure(root, run_id, failure)
    _append_run_log(root, {
        "run_id": run_id,
        "retrieved_at": retrieved_at,
        "status": "blocked",
        "reason": reason,
        "blocker": evidence.get("blocker"),
        "content_hash": evidence.get("content_sha256"),
        "evidence_json": evidence_paths["evidence_json"],
        "manual_review_event_id": event_id,
    })
    return {
        "evidence_paths": evidence_paths,
        "event_id": event_id,
        "queued": queued,
    }


def _persist_seal_blocked_evidence(
    root: Path,
    *,
    run_id: str,
    retrieved_at: str,
    index: Dict[str, Any],
) -> List[Dict[str, Any]]:
    persisted: List[Dict[str, Any]] = []
    for record in index.get("seal_verifications") or []:
        if record.get("verification_status") != "blocked":
            continue
        evidence = record.get("evidence")
        if not isinstance(evidence, dict):
            continue
        verification_id = str(record.get("verification_id") or "")
        suffix = f"seal-{verification_id}"
        evidence_paths = _write_blocked_evidence(
            root,
            run_id=run_id,
            evidence=evidence,
            suffix=suffix,
        )
        event_id = "tgc-seal-blocked:{}:{}".format(
            verification_id,
            str(evidence.get("content_sha256") or "")[:12],
        )
        queue_entry = {
            "schema": REVIEW_QUEUE_SCHEMA,
            "event_id": event_id,
            "queued_at": retrieved_at,
            "source_id": SOURCE_ID,
            "kind": "seal_verification_blocked",
            "status": "open",
            "run_id": run_id,
            "verification_id": verification_id,
            "domain": record.get("domain"),
            "reason": evidence.get("reason") or "challenge_detected",
            "url": evidence.get("url"),
            "blocker": evidence.get("blocker"),
            "http_status": evidence.get("http_status"),
            "content_sha256": evidence.get("content_sha256"),
            "evidence_json": evidence_paths["evidence_json"],
            "evidence_html": evidence_paths["evidence_html"],
            "review_required": True,
        }
        queued = _append_manual_review(root, queue_entry)
        persisted.append({
            "verification_id": verification_id,
            "domain": record.get("domain"),
            "event_id": event_id,
            "queued": queued,
            **evidence_paths,
        })
    return persisted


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
                "CF-Mitigated", "X-Amzn-Waf-Action", "Server", "Date",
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
                    "cf-mitigated", "x-amzn-waf-action", "server", "date",
                    "retry-after", "x-cache", "cache-control",
                }:
                    headers[name] = str(value)
        return body, headers, int(exc.code)
    except Exception as exc:  # noqa: BLE001
        raise _FetchFailed("fetch_failed") from exc


def _fetch_page_with_retries(
    url: str,
    *,
    timeout: int,
    max_retries: int = 5,
    retry_backoff: float = 2.0,
    kind: str = "register_refresh",
) -> Tuple[str, Dict[str, str], int, bytes]:
    label = f"page:{REGISTER_PAGE_KIND}"
    attempts = max(0, int(max_retries))
    for attempt in range(attempts + 1):
        try:
            payload, headers, status = _http_get_once(url, timeout=timeout)
        except _FetchFailed as exc:
            if attempt >= attempts:
                raise SourceUnavailable(f"fetch_failed:{label}:{exc}") from exc
            time.sleep(min(retry_backoff * (2 ** attempt), 30.0))
            continue
        text = payload.decode("utf-8", errors="replace")
        if status == 429:
            if attempt >= attempts:
                raise SourceUnavailable(f"rate_limited:{label}")
            retry_after = _parse_retry_after(headers.get("retry-after"))
            delay = (
                retry_after
                if retry_after is not None
                else min(15.0 * (2 ** attempt), 120.0)
            )
            print(
                f"tgc {label}: rate limited, retrying in {delay:.1f}s",
                file=sys.stderr,
            )
            time.sleep(delay)
            continue
        blocked = detect_tgc_block(text, status_code=status, headers=headers)
        if blocked:
            evidence = _blocked_evidence(
                url=url,
                raw_html=text,
                status_code=status,
                headers=headers,
                blocker=blocked["blocker"],
                reason=blocked["reason"],
                retrieved_at=_iso(_now_utc()),
                kind=kind,
            )
            raise SourceBlocked(blocked["reason"], evidence=evidence)
        if status >= 500:
            if attempt >= attempts:
                raise SourceUnavailable(f"http_{status}:{label}") from exc
            time.sleep(min(retry_backoff * (2 ** attempt), 30.0))
            continue
        if status >= 400:
            raise SourceUnavailable(f"http_{status}:{label}")
        content_type = headers.get("content-type", "")
        if content_type and (
            "text/html" not in content_type.casefold()
            and "application/xhtml" not in content_type.casefold()
        ):
            raise SourceUnavailable(f"unexpected_content_type:{label}")
        if (
            "company name" not in text.casefold()
            or "license expiration" not in text.casefold()
            and "licence expiration" not in text.casefold()
        ):
            raise SourceUnavailable(f"unexpected_response:{label}")
        return text, headers, status, payload
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_tgc_payload(
    *,
    source_url: str = REGISTER_URL,
    timeout: int = 60,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch the live TGC License Holders page."""
    retrieved_at = _iso(_now_utc())
    text, headers, status, raw_bytes = _fetch_page_with_retries(
        source_url,
        timeout=timeout,
        max_retries=max_retries,
    )
    sha = _sha256_bytes(raw_bytes)
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "pages": {
            REGISTER_PAGE_KIND: {
                "url": source_url,
                "html": text,
                "sha256": sha,
                "byte_length": len(raw_bytes),
                "content_type": headers.get("content-type"),
                "etag": headers.get("etag"),
                "last_modified": headers.get("last-modified"),
                "http_status": status,
            }
        },
        "requests": [{
            "kind": REGISTER_PAGE_KIND,
            "url": source_url,
            "status": "ok",
            "sha256": sha,
            "byte_length": len(raw_bytes),
            "http_status": status,
        }],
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
    pages_meta: Dict[str, Dict[str, Any]] = {}
    raw_pages = raw_payload.get("pages") if isinstance(raw_payload, dict) else {}
    raw_pages = raw_pages if isinstance(raw_pages, dict) else {}
    entry = raw_pages.get(REGISTER_PAGE_KIND)
    if isinstance(entry, dict):
        html_text = _decode_html(entry.get("html"))
        (pages_dir / f"{REGISTER_PAGE_KIND}.html").write_text(
            html_text, encoding="utf-8"
        )
        meta = {key: value for key, value in entry.items() if key != "html"}
        meta["file"] = f"pages/{REGISTER_PAGE_KIND}.html"
        pages_meta[REGISTER_PAGE_KIND] = meta
    _atomic_write_json(raw_dir / "pages.json", pages_meta)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )
    _atomic_write_json(
        raw_dir / "seal_verifications.json",
        raw_payload.get("seal_verifications")
        if isinstance(raw_payload, dict)
        else [],
    )


def _merge_seal_records(
    raw_payload: Any,
    records: Sequence[Dict[str, Any]],
) -> Any:
    if not records:
        return raw_payload
    if not isinstance(raw_payload, dict):
        return raw_payload
    merged = dict(raw_payload)
    existing = merged.get("seal_verifications")
    existing_list = list(existing) if isinstance(existing, list) else []
    existing_list.extend(records)
    merged["seal_verifications"] = existing_list
    return merged


def refresh_tgc_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = REGISTER_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    seal_verifications: Optional[Sequence[Dict[str, Any]]] = None,
    seal_domains: Optional[Sequence[str]] = None,
    seal_verifier: Optional[Callable[[str], Any]] = None,
    timeout: int = 60,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a full TGC register snapshot."""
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
            raw_payload = fetch_tgc_payload(
                source_url=source_url,
                timeout=timeout,
                max_retries=max_retries,
            )
    except SourceBlocked as exc:
        evidence = dict(exc.evidence or {})
        raw_html = _decode_html(evidence.get("raw_html"))
        content_hash = evidence.get("content_sha256") or _sha256_bytes(
            raw_html.encode("utf-8")
        )
        evidence["content_sha256"] = content_hash
        run_base = timestamp + "-blocked-" + str(content_hash)[:8]
        run_id = run_base
        suffix = 2
        while (root / "blocked" / f"{run_id}.json").exists():
            run_id = f"{run_base}-{suffix}"
            suffix += 1
        _record_register_blocked(
            root,
            run_id=run_id,
            reason=exc.reason,
            evidence=evidence,
            retrieved_at=retrieved_at,
            previous_manifest=previous_manifest,
        )
        exc.evidence = {
            **evidence,
            "evidence_json": f"blocked/{run_id}.json",
            "evidence_html": f"blocked/{run_id}.html",
        }
        raise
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

    if seal_domains:
        records: List[Dict[str, Any]] = []
        for domain in seal_domains:
            try:
                if seal_verifier is not None:
                    result = seal_verifier(domain)
                else:
                    result = verify_tgc_seal(domain, timeout=timeout)
            except SourceBlocked as exc:
                evidence = dict(exc.evidence or {})
                record = _new_verification_base(
                    domain, checked_at=retrieved_at
                )
                record.update({
                    "source_url": evidence.get("url"),
                    "verification_status": "blocked",
                    "status": "blocked",
                    "blocker": evidence.get("blocker"),
                    "review_required": True,
                    "manual_review_required": True,
                    "rejection_reasons": ["blocked_requires_manual_review"],
                    "evidence": evidence,
                })
                record["verification_id"] = _stable_id(
                    "tgc-seal",
                    "|".join([
                        str(record.get("domain") or ""),
                        str(evidence.get("url") or ""),
                        "blocked",
                        str(evidence.get("content_sha256") or ""),
                    ]),
                )
                result = record
            if isinstance(result, dict):
                records.append(result)
        raw_payload = _merge_seal_records(raw_payload, records)
    if seal_verifications:
        raw_payload = _merge_seal_records(raw_payload, list(seal_verifications))

    try:
        if not isinstance(raw_payload, dict):
            raise SourceUnavailable("empty_registry_payload")
        source = parse_tgc_source_payload(raw_payload, now=retrieved_dt)
        source["source_url"] = source_url
        if isinstance(source.get("documents"), dict):
            source["documents"].setdefault(REGISTER_PAGE_KIND, {})
            source["documents"][REGISTER_PAGE_KIND]["url"] = (
                source["documents"][REGISTER_PAGE_KIND].get("url") or source_url
            )
    except SourceBlocked as exc:
        evidence = dict(exc.evidence or {})
        raw_html = _decode_html(evidence.get("raw_html"))
        content_hash = evidence.get("content_sha256") or _sha256_bytes(
            raw_html.encode("utf-8")
        )
        evidence["content_sha256"] = content_hash
        run_base = timestamp + "-blocked-" + str(content_hash)[:8]
        run_id = run_base
        suffix = 2
        while (root / "blocked" / f"{run_id}.json").exists():
            run_id = f"{run_base}-{suffix}"
            suffix += 1
        _record_register_blocked(
            root,
            run_id=run_id,
            reason=exc.reason,
            evidence=evidence,
            retrieved_at=retrieved_at,
            previous_manifest=previous_manifest,
        )
        exc.evidence = {
            **evidence,
            "evidence_json": f"blocked/{run_id}.json",
            "evidence_html": f"blocked/{run_id}.html",
        }
        raise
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

    content_hash, component_hashes = compute_tgc_content_hash(source)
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
        index = build_tgc_index(
            source,
            as_of_date=retrieved_dt.date().isoformat(),
        )
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_tgc_register(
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
    changes = compute_tgc_changes(previous_index, index)
    blocked_evidence = _persist_seal_blocked_evidence(
        root,
        run_id=run_id,
        retrieved_at=retrieved_at,
        index=index,
    )
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/tgc_register.json"
    txt_rel = f"{snapshot_ref}/tgc_register.txt"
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
        for value in [
            source_url,
            *[
                meta.get("url")
                for meta in source_documents.values()
                if isinstance(meta, dict) and meta.get("url")
            ],
            *[
                record.get("validation_url")
                for record in index.get("seal_verifications") or []
                if record.get("validation_url")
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
        "validation_url": VALIDATE_URL,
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
        "blocked_evidence": blocked_evidence,
        "manual_review_queue": "manual_review_queue.jsonl",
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
        _atomic_write_json(staging_dir / "tgc_register.json", index)
        _atomic_write_text(
            staging_dir / "tgc_register.txt",
            render_tgc_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "tgc_register.json")
        staged_licence_count = sum(
            len(licensee.get("licences") or [])
            for licensee in (staged_index or {}).get("licensees") or []
        )
        expected_licence_count = sum(
            len(licensee.get("licences") or [])
            for licensee in (index.get("licensees") or [])
        )
        if (
            not staged_index
            or staged_licence_count != expected_licence_count
            or len(staged_index.get("seal_verifications") or [])
            != len(index.get("seal_verifications") or [])
            or len(staged_index.get("domains") or [])
            != len(index.get("domains") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "tgc_register.txt").read_text(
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
        "blocked_evidence": blocked_evidence,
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
            "Scrape the TGC License Holders register and optionally merge "
            "verified-seal results into a dated local snapshot."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/tgc)",
    )
    parser.add_argument("--source-url", default=REGISTER_URL)
    parser.add_argument(
        "--payload-path",
        default=None,
        help="Use a saved JSON payload instead of live fetching",
    )
    parser.add_argument(
        "--seal-verification-path",
        default=None,
        help="JSON list of seal verification records to merge into the snapshot",
    )
    parser.add_argument(
        "--seal-domain",
        action="append",
        default=[],
        help="Operator domain to verify live via its TGC shield seal (repeatable)",
    )
    parser.add_argument("--timeout", type=int, default=60)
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
        help="Store downloaded HTML and seal payloads inside the snapshot",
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
    seal_verifications = None
    if args.seal_verification_path:
        try:
            loaded = json.loads(
                Path(args.seal_verification_path).read_text(encoding="utf-8")
            )
            if isinstance(loaded, dict):
                seal_verifications = list(loaded.get("seal_verifications") or [])
            elif isinstance(loaded, list):
                seal_verifications = loaded
            else:
                raise ValueError("expected list or object")
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({
                "status": "failed",
                "reason": f"invalid_seal_verification_path:{type(exc).__name__}",
            }, indent=2), file=sys.stderr)
            return 1
    try:
        summary = refresh_tgc_register(
            output_root=Path(args.output_root),
            source_url=args.source_url,
            payload=payload,
            seal_verifications=seal_verifications,
            seal_domains=args.seal_domain or None,
            timeout=args.timeout,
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
