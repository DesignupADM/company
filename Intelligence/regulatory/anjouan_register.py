"""Anjouan Gaming Authority full-register scraper and local index.

Follows ``igaming-licence-sources.md`` for the Anjouan (AN) direction:

* Read the official License Register page and extract the embedded
  ``ag-licence-data`` JSON listing every B2B/B2C/whitelabeling internet gaming
  licence, preserving licence numbers, issue/expiry dates, type tokens and every
  published domain (raw value, host with subdomains, www-stripped match domain
  and path).
* Read the official Suspended Licences and Revoked Licences pages and preserve
  each dated enforcement decision, including the published reason wording.
* Match enforcement entries conservatively by explicit licence number and flag
  conflicts for review. Enforcement never overrides the published register row
  (``register_status_overridden`` is always ``false``); the effective status is
  exposed separately alongside the register status.
* Stage and validate every run before publishing; failures leave the previous
  published snapshot intact.
* Keep run ID, original URLs, UTC retrieval time, content hash, parser version
  and snapshot reference in a manifest. Repeated identical canonical reads
  update the last-observation time without creating duplicate snapshots.

Outputs under ``data/regulatory/anjouan/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/anjouan_register.json``
    Full joined register, domain and enforcement index.
``snapshots/<snapshot_id>/anjouan_register.txt``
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
from urllib.parse import urlsplit

INDEX_SCHEMA = "anjouan_register/1"
MANIFEST_SCHEMA = "anjouan_refresh_manifest/1"
PARSER_VERSION = "anjouan_register_parser/1"
SOURCE_ID = "anjouan"
SOURCE_CODE = "AN"
SOURCE_NAME = "Anjouan Gaming Authority"
JURISDICTION = "Anjouan, Union of the Comoros"

LICENSE_REGISTER_URL = "https://anjouangaming.com/public-register/license-register/"
SUSPENDED_LICENCES_URL = "https://anjouangaming.com/enforcement/suspended-licences/"
REVOKED_LICENCES_URL = "https://anjouangaming.com/enforcement/revoked-licences/"

# Convenience aliases used by the source inventory naming scheme.
ANJOUAN_REGISTER_URL = LICENSE_REGISTER_URL
ANJOUAN_LICENSE_REGISTER_URL = LICENSE_REGISTER_URL
ANJOUAN_SUSPENDED_URL = SUSPENDED_LICENCES_URL
ANJOUAN_SUSPENDED_LICENCES_URL = SUSPENDED_LICENCES_URL
ANJOUAN_REVOKED_URL = REVOKED_LICENCES_URL
ANJOUAN_REVOKED_LICENCES_URL = REVOKED_LICENCES_URL

PAGE_KINDS = ("license_register", "suspended_licences", "revoked_licences")
REQUIRED_PAGE_KINDS = PAGE_KINDS
PAGE_CONFIG: Dict[str, Dict[str, str]] = {
    "license_register": {
        "script_id": "ag-licence-data",
        "default_url": LICENSE_REGISTER_URL,
        "action": "",
    },
    "suspended_licences": {
        "script_id": "ag-suspended-data",
        "default_url": SUSPENDED_LICENCES_URL,
        "action": "suspended",
    },
    "revoked_licences": {
        "script_id": "ag-revoked-data",
        "default_url": REVOKED_LICENCES_URL,
        "action": "revoked",
    },
}
PAGE_FIELDS = {
    "license_register": [
        "company_name", "licence_number", "status_text", "license_type_text",
        "issue_date", "expiry_date", "domains",
    ],
    "suspended_licences": [
        "company_name", "licence_number", "status_text", "date",
        "license_type_text", "domains", "reason",
    ],
    "revoked_licences": [
        "company_name", "licence_number", "status_text", "date",
        "license_type_text", "domains", "reason",
    ],
}

USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/anjouan")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
_DROP_CHECK_KEYS = ("licences", "licensees", "domains", "unique_domains")
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_CHALLENGE_MARKERS = (
    "just a moment",
    "enable javascript and cookies",
    "challenge-platform",
    "cf-chl",
    "attention required! | cloudflare",
)


class SourceUnavailable(RuntimeError):
    """Raised when Anjouan source pages cannot be fetched."""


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


def _normalize_party_name(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold()
    text = re.sub(r"&", " and ", text)
    text = re.sub(r"[^0-9a-z]+", " ", text)
    return _clean_text(text)


def _normalize_licence_number(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    text = re.sub(r"\s+", "", text)
    return text.upper()


def _stable_id(prefix: str, value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{digest}"


def _holder_id(normalized_name: str) -> str:
    return _stable_id("an-holder", f"anjouan:{normalized_name}")


def _licence_id(normalized_number: str) -> str:
    return _stable_id("an-licence", f"anjouan:{normalized_number}")


def _entry_id(action: str, normalized_number: str, date_value: Optional[str]) -> str:
    return _stable_id(
        f"an-{action}",
        f"anjouan:{action}:{normalized_number}:{date_value or ''}",
    )


def _is_iso_date(value: Any) -> bool:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _parse_date(value: Any, *, context: str) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    iso_match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if iso_match:
        year = int(iso_match.group(1))
        month = int(iso_match.group(2))
        day = int(iso_match.group(3))
    else:
        match = re.fullmatch(
            r"(\d{1,2})[-\s]+([A-Za-z]{3,9})\.?[-\s]+(\d{2,4})",
            text,
        )
        if not match:
            raise ValidationError(f"invalid_date:{context}:{text[:40]}")
        day = int(match.group(1))
        month_word = match.group(2).casefold()
        month = _MONTHS.get(month_word[:3])
        if not month:
            raise ValidationError(f"invalid_date:{context}:{text[:40]}")
        year_text = match.group(3)
        year = int(year_text)
        if len(year_text) == 2:
            year = 2000 + year
    try:
        parsed = date(year, month, day)
    except ValueError as exc:
        raise ValidationError(f"invalid_date:{context}:{text[:40]}") from exc
    return parsed.isoformat()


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
    path = path.rstrip("/") or ""
    return {
        "raw": raw_text,
        "host": host,
        "domain": match_domain,
        "path": path,
    }


def _parse_domain_list(
    raw: Any,
    *,
    context: str,
    warnings: List[str],
) -> List[Dict[str, str]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        segments: Iterable[Any] = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        segments = raw
    else:
        segments = [raw]
    domains: List[Dict[str, str]] = []
    seen: set = set()
    for segment in segments:
        text = _clean_text(segment)
        if not text:
            continue
        normalized = _normalize_host_fields(text)
        if normalized is None:
            raise ValidationError(f"invalid_domain:{context}:{text[:80]}")
        key = (normalized["host"], normalized["path"])
        if key in seen:
            continue
        seen.add(key)
        domains.append(normalized)
    if not domains and _clean_text(raw):
        warnings.append(f"unparsed_domains:{context}")
    return domains


def _parse_licence_type(value: Any) -> Dict[str, Any]:
    raw_text = _clean_text(value)
    tokens: set = set()
    unknown: set = set()
    if raw_text:
        parts = [
            part.strip()
            for part in re.split(r"\s*(?:,|&|/|\band\b)\s*", raw_text, flags=re.I)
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
                unknown.add(_clean_text(part).casefold())
    return {
        "licence_type_text": raw_text,
        "licence_type_tokens": sorted(tokens),
        "unknown_type_tokens": sorted(unknown),
        "is_b2b": "b2b" in tokens,
        "is_b2c": "b2c" in tokens,
        "is_whitelabel": "whitelabeling" in tokens,
    }


def _is_challenge_page(text: str) -> bool:
    lowered = (text or "").casefold()
    return any(marker in lowered for marker in _CHALLENGE_MARKERS)


# ---------------------------------------------------------------------------
# Embedded JSON and page metadata extraction
# ---------------------------------------------------------------------------

_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.I | re.S)
_ATTR_RE = re.compile(
    r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'`=<>]+))""",
)


def _parse_tag_attrs(raw_attrs: str) -> Dict[str, str]:
    attrs: Dict[str, str] = {}
    for match in _ATTR_RE.finditer(raw_attrs or ""):
        name = match.group(1).casefold()
        value = next(
            (group for group in match.groups()[1:] if group is not None),
            "",
        )
        attrs[name] = value
    return attrs


def _extract_embedded_json(html: str, *, kind: str, script_id: str) -> List[Dict[str, Any]]:
    matched: Optional[str] = None
    for script_match in _SCRIPT_RE.finditer(html or ""):
        attrs = _parse_tag_attrs(script_match.group(1))
        if attrs.get("id", "").casefold() == script_id.casefold():
            matched = script_match.group(2)
            break
    if matched is None:
        raise ValidationError(f"missing_data_script:{kind}:{script_id}")
    try:
        data = json.loads(matched)
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(f"invalid_json:{kind}") from exc
    if not isinstance(data, list):
        raise ValidationError(f"invalid_shape:{kind}:expected_list")
    for index, row in enumerate(data, 1):
        if not isinstance(row, dict):
            raise ValidationError(f"invalid_row:{kind}:{index}")
    return data


class _PageMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.titles: List[str] = []
        self._current_title: List[str] = []
        self._in_title = False
        self.canonical_url: Optional[str] = None
        self.page_modified_at: Optional[str] = None
        self.description: Optional[str] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr = {str(name).lower(): str(value or "") for name, value in attrs}
        if tag == "title":
            self._in_title = True
            self._current_title = []
        elif tag == "link":
            rel_tokens = attr.get("rel", "").casefold().split()
            if "canonical" in rel_tokens and attr.get("href"):
                self.canonical_url = attr["href"].strip()
        elif tag == "meta":
            key = (
                attr.get("property")
                or attr.get("name")
                or ""
            ).casefold()
            if key == "article:modified_time" and attr.get("content"):
                self.page_modified_at = attr["content"].strip()
            elif key == "description" and attr.get("content"):
                self.description = _clean_text(attr["content"]) or None

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
            title = _clean_text("".join(self._current_title))
            if title:
                self.titles.append(title)
            self._current_title = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._current_title.append(data)


def _extract_page_metadata(html: str) -> Dict[str, Any]:
    parser = _PageMetaParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001 - metadata is best effort
        pass
    title = parser.titles[0] if parser.titles else None
    return {
        "title": title,
        "canonical_url": parser.canonical_url,
        "page_modified_at": parser.page_modified_at,
        "description": parser.description,
    }


# ---------------------------------------------------------------------------
# Parsing raw source pages
# ---------------------------------------------------------------------------

def _parse_register_row(
    row: Dict[str, Any],
    *,
    row_index: int,
    source_url: str,
    warnings: List[str],
) -> Dict[str, Any]:
    company_name = _clean_text(row.get("company"))
    if not company_name:
        raise ValidationError(f"empty_company_name:license_register:{row_index}")
    raw_number = _clean_text(row.get("number"))
    if not raw_number:
        raise ValidationError(f"empty_licence_number:license_register:{row_index}")
    normalized_number = _normalize_licence_number(raw_number)
    if not normalized_number:
        raise ValidationError(f"empty_licence_number:license_register:{row_index}")
    status_text = _clean_text(row.get("status"))
    status = status_text.casefold() if status_text else "unspecified"
    type_info = _parse_licence_type(row.get("type"))
    for token in type_info["unknown_type_tokens"]:
        warnings.append(f"unknown_licence_type_token:{normalized_number}:{token}")
    issue_date_raw = _clean_text(row.get("issued")) or None
    expiry_date_raw = _clean_text(row.get("expiry")) or None
    issue_date = _parse_date(
        issue_date_raw, context=f"license_register:{row_index}:issued"
    )
    expiry_date = _parse_date(
        expiry_date_raw, context=f"license_register:{row_index}:expiry"
    )
    if issue_date is None:
        warnings.append(f"missing_issue_date:{normalized_number}")
    if expiry_date is None:
        warnings.append(f"missing_expiry_date:{normalized_number}")
    domains = _parse_domain_list(
        row.get("domains"),
        context=f"license_register:{normalized_number}",
        warnings=warnings,
    )
    return {
        "row_index": row_index,
        "company_name": company_name,
        "company_name_normalized": _normalize_party_name(company_name),
        "licence_number": raw_number,
        "licence_number_normalized": normalized_number,
        "status_text": status_text,
        "status": status,
        "licence_type_text": type_info["licence_type_text"],
        "licence_type_tokens": type_info["licence_type_tokens"],
        "unknown_type_tokens": type_info["unknown_type_tokens"],
        "is_b2b": type_info["is_b2b"],
        "is_b2c": type_info["is_b2c"],
        "is_whitelabel": type_info["is_whitelabel"],
        "issue_date_raw": issue_date_raw,
        "issue_date": issue_date,
        "expiry_date_raw": expiry_date_raw,
        "expiry_date": expiry_date,
        "domains": domains,
        "source_url": source_url,
    }


def _parse_enforcement_row(
    row: Dict[str, Any],
    *,
    kind: str,
    row_index: int,
    source_url: str,
    warnings: List[str],
) -> Dict[str, Any]:
    expected_action = PAGE_CONFIG[kind]["action"]
    company_name = _clean_text(row.get("company"))
    if not company_name:
        raise ValidationError(f"empty_company_name:{kind}:{row_index}")
    raw_number = _clean_text(row.get("number"))
    if not raw_number:
        raise ValidationError(f"empty_licence_number:{kind}:{row_index}")
    normalized_number = _normalize_licence_number(raw_number)
    if not normalized_number:
        raise ValidationError(f"empty_licence_number:{kind}:{row_index}")
    status_text = _clean_text(row.get("status")) or expected_action
    status = status_text.casefold()
    if status != expected_action:
        warnings.append(
            f"enforcement_status_mismatch:{kind}:{normalized_number}:{status_text}"
        )
    date_text = _clean_text(row.get("date")) or None
    date_value = _parse_date(date_text, context=f"{kind}:{row_index}:date")
    if date_value is None:
        warnings.append(f"missing_enforcement_date:{kind}:{normalized_number}")
    type_info = _parse_licence_type(row.get("type"))
    for token in type_info["unknown_type_tokens"]:
        warnings.append(f"unknown_licence_type_token:{kind}:{normalized_number}:{token}")
    domains = _parse_domain_list(
        row.get("domains"),
        context=f"{kind}:{normalized_number}",
        warnings=warnings,
    )
    reason = _clean_text(row.get("reason")) or None
    return {
        "row_index": row_index,
        "source_page": kind,
        "action": expected_action,
        "company_name": company_name,
        "company_name_normalized": _normalize_party_name(company_name),
        "licence_number": raw_number,
        "licence_number_normalized": normalized_number,
        "status_text": status_text,
        "status": status,
        "date_text": date_text,
        "date": date_value,
        "licence_type_text": type_info["licence_type_text"],
        "licence_type_tokens": type_info["licence_type_tokens"],
        "unknown_type_tokens": type_info["unknown_type_tokens"],
        "is_b2b": type_info["is_b2b"],
        "is_b2c": type_info["is_b2c"],
        "is_whitelabel": type_info["is_whitelabel"],
        "domains": domains,
        "reason": reason,
        "source_url": source_url,
    }


def parse_anjouan_page_html(
    html: Any,
    kind: str,
    *,
    source_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse one embedded-JSON Anjouan page into normalised rows."""
    if kind not in PAGE_KINDS:
        raise ValidationError(f"unsupported_page_kind:{kind}")
    html_text = _decode_html(html)
    if not html_text.strip():
        raise ValidationError(f"empty_page:{kind}")
    if _is_challenge_page(html_text):
        raise ValidationError(f"challenge_detected:{kind}")
    config = PAGE_CONFIG[kind]
    url = _clean_text(source_url) or config["default_url"]
    raw_rows = _extract_embedded_json(
        html_text, kind=kind, script_id=config["script_id"]
    )
    if kind == "license_register" and not raw_rows:
        raise ValidationError("empty_table:license_register")
    warnings: List[str] = []
    rows: List[Dict[str, Any]] = []
    for index, row in enumerate(raw_rows, 1):
        if kind == "license_register":
            rows.append(_parse_register_row(
                row, row_index=index, source_url=url, warnings=warnings
            ))
        else:
            rows.append(_parse_enforcement_row(
                row, kind=kind, row_index=index, source_url=url, warnings=warnings
            ))
    metadata = _extract_page_metadata(html_text)
    return {
        "kind": kind,
        "url": url,
        "rows": rows,
        "raw_row_count": len(raw_rows),
        "title": metadata["title"],
        "canonical_url": metadata["canonical_url"],
        "page_modified_at": metadata["page_modified_at"],
        "description": metadata["description"],
        "data_sha256": _sha256_json(raw_rows),
        "warnings": sorted(set(warnings)),
    }


def parse_anjouan_register_html(html: Any, *, source_url: Optional[str] = None) -> Dict[str, Any]:
    return parse_anjouan_page_html(html, "license_register", source_url=source_url)


def parse_anjouan_suspended_html(html: Any, *, source_url: Optional[str] = None) -> Dict[str, Any]:
    return parse_anjouan_page_html(html, "suspended_licences", source_url=source_url)


def parse_anjouan_revoked_html(html: Any, *, source_url: Optional[str] = None) -> Dict[str, Any]:
    return parse_anjouan_page_html(html, "revoked_licences", source_url=source_url)


def parse_anjouan_source_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Parse a raw Anjouan fetch bundle into normalised source components.

    Raw bundle shape::

        {
          "source_url": "...",
          "suspended_url": "...",
          "revoked_url": "...",
          "pages": {
            "license_register": {"url": "...", "html": "..."},
            "suspended_licences": {"url": "...", "html": "..."},
            "revoked_licences": {"url": "...", "html": "..."},
          },
        }

    Convenience aliases such as ``license_register_html`` are accepted for
    offline fixtures.
    """
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    pages_raw = payload.get("pages")
    if pages_raw is not None and not isinstance(pages_raw, dict):
        raise ValidationError("invalid_payload:pages")
    pages_raw = pages_raw or {}
    defaults = {
        "license_register": (
            _clean_text(payload.get("source_url")) or LICENSE_REGISTER_URL
        ),
        "suspended_licences": (
            _clean_text(payload.get("suspended_url")) or SUSPENDED_LICENCES_URL
        ),
        "revoked_licences": (
            _clean_text(payload.get("revoked_url")) or REVOKED_LICENCES_URL
        ),
    }
    documents: Dict[str, Dict[str, Any]] = {}
    parsed_rows: Dict[str, List[Dict[str, Any]]] = {}
    warnings: List[str] = []

    for kind in PAGE_KINDS:
        entry = pages_raw.get(kind)
        if entry is None:
            alias = f"{kind}_html"
            if payload.get(alias) is not None:
                entry = payload[alias]
            elif payload.get(kind) is not None:
                entry = payload.get(kind)
        if entry is None:
            raise ValidationError(f"missing_page:{kind}")
        entry_url = defaults[kind]
        raw_html: Any = None
        raw_sha: Optional[str] = None
        byte_length: Optional[int] = None
        content_type: Optional[str] = None
        etag: Optional[str] = None
        last_modified: Optional[str] = None
        if isinstance(entry, dict):
            entry_url = _clean_text(entry.get("url")) or defaults[kind]
            raw_html = entry.get("html")
            if raw_html is None:
                raw_html = entry.get("content")
            if raw_html is None:
                raw_html = entry.get("body")
            raw_sha = _clean_text(entry.get("sha256")) or None
            try:
                if entry.get("byte_length") is not None:
                    byte_length = int(entry.get("byte_length"))
            except (TypeError, ValueError):
                byte_length = None
            content_type = _clean_text(entry.get("content_type")) or None
            etag = _clean_text(entry.get("etag")) or None
            last_modified = _clean_text(entry.get("last_modified")) or None
        elif isinstance(entry, (str, bytes, bytearray)):
            raw_html = entry
        else:
            raise ValidationError(f"invalid_page:{kind}")
        if raw_html is None:
            raise ValidationError(f"empty_page:{kind}")
        html_text = _decode_html(raw_html)
        if not html_text.strip():
            raise ValidationError(f"empty_page:{kind}")
        parsed = parse_anjouan_page_html(html_text, kind, source_url=entry_url)
        warnings.extend(parsed.get("warnings") or [])
        html_bytes = html_text.encode("utf-8")
        documents[kind] = {
            "kind": kind,
            "present": True,
            "url": entry_url,
            "title": parsed.get("title"),
            "canonical_url": parsed.get("canonical_url"),
            "page_modified_at": parsed.get("page_modified_at"),
            "description": parsed.get("description"),
            "sha256": raw_sha or _sha256_bytes(html_bytes),
            "data_sha256": parsed.get("data_sha256"),
            "byte_length": byte_length if byte_length is not None else len(html_bytes),
            "content_type": content_type,
            "etag": etag,
            "last_modified": last_modified,
            "rows": len(parsed.get("rows") or []),
        }
        parsed_rows[kind] = list(parsed.get("rows") or [])

    seen_register: set = set()
    for row in parsed_rows["license_register"]:
        number = row["licence_number_normalized"]
        if number in seen_register:
            raise ValidationError(f"duplicate_identifier:license_register:{number}")
        seen_register.add(number)
    for kind in ("suspended_licences", "revoked_licences"):
        seen_enforcement: set = set()
        for row in parsed_rows[kind]:
            number = row["licence_number_normalized"]
            if number in seen_enforcement:
                raise ValidationError(f"duplicate_identifier:{kind}:{number}")
            seen_enforcement.add(number)

    return {
        "source_url": documents["license_register"]["url"],
        "suspended_url": documents["suspended_licences"]["url"],
        "revoked_url": documents["revoked_licences"]["url"],
        "documents": documents,
        "license_register": parsed_rows["license_register"],
        "suspended_licences": parsed_rows["suspended_licences"],
        "revoked_licences": parsed_rows["revoked_licences"],
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "company_name": row.get("company_name"),
        "licence_number": row.get("licence_number"),
        "licence_number_normalized": row.get("licence_number_normalized"),
        "status_text": row.get("status_text"),
        "status": row.get("status"),
        "licence_type_text": row.get("licence_type_text"),
        "licence_type_tokens": sorted(row.get("licence_type_tokens") or []),
        "unknown_type_tokens": sorted(row.get("unknown_type_tokens") or []),
        "issue_date": row.get("issue_date"),
        "expiry_date": row.get("expiry_date"),
        "issue_date_raw": row.get("issue_date_raw"),
        "expiry_date_raw": row.get("expiry_date_raw"),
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
                str(item.get("raw") or ""),
            ),
        ),
    }


def _canonical_enforcement_row(row: Dict[str, Any]) -> Dict[str, Any]:
    canonical = _canonical_row(row)
    canonical.update({
        "source_page": row.get("source_page"),
        "action": row.get("action"),
        "date_text": row.get("date_text"),
        "date": row.get("date"),
        "reason": row.get("reason"),
    })
    return canonical


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    canonical_documents = {
        kind: {
            "present": bool((documents.get(kind) or {}).get("present")),
            "title": (documents.get(kind) or {}).get("title"),
            "canonical_url": (documents.get(kind) or {}).get("canonical_url"),
            "page_modified_at": (documents.get(kind) or {}).get("page_modified_at"),
        }
        for kind in PAGE_KINDS
    }
    register_rows = sorted(
        (
            _canonical_row(row)
            for row in (source.get("license_register") or [])
        ),
        key=lambda item: str(item.get("licence_number_normalized") or ""),
    )
    suspended_rows = sorted(
        (
            _canonical_enforcement_row(row)
            for row in (source.get("suspended_licences") or [])
        ),
        key=lambda item: (
            str(item.get("licence_number_normalized") or ""),
            str(item.get("date") or ""),
        ),
    )
    revoked_rows = sorted(
        (
            _canonical_enforcement_row(row)
            for row in (source.get("revoked_licences") or [])
        ),
        key=lambda item: (
            str(item.get("licence_number_normalized") or ""),
            str(item.get("date") or ""),
        ),
    )
    return {
        "documents": canonical_documents,
        "license_register": register_rows,
        "suspended_licences": suspended_rows,
        "revoked_licences": revoked_rows,
    }


def compute_anjouan_content_hash(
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

def _licence_enforcement_summary(
    entry: Dict[str, Any],
    *,
    match_basis: Sequence[str],
    conflicts: Sequence[str],
) -> Dict[str, Any]:
    return {
        "entry_id": entry.get("entry_id"),
        "action": entry.get("action"),
        "status_text": entry.get("status_text"),
        "status": entry.get("status"),
        "date": entry.get("date"),
        "date_text": entry.get("date_text"),
        "reason": entry.get("reason"),
        "source_url": entry.get("source_url"),
        "match_basis": list(match_basis),
        "conflicts": list(conflicts),
        "review_required": bool(conflicts),
    }


def _enforcement_conflicts(
    entry: Dict[str, Any],
    licence: Dict[str, Any],
) -> Tuple[List[str], List[str], List[str]]:
    conflicts: set = set()
    if _normalize_party_name(entry.get("company_name")) != _normalize_party_name(
        licence.get("company_name")
    ):
        conflicts.add("company_name_mismatch")
    if set(entry.get("licence_type_tokens") or []) != set(
        licence.get("licence_type_tokens") or []
    ):
        conflicts.add("licence_type_mismatch")
    register_domains = {
        item.get("domain")
        for item in (licence.get("domains") or [])
        if item.get("domain")
    }
    entry_domains = {
        item.get("domain")
        for item in (entry.get("domains") or [])
        if item.get("domain")
    }
    if register_domains != entry_domains:
        conflicts.add("domain_mismatch")
    entry_date = entry.get("date")
    if entry_date and licence.get("issue_date") and entry_date < licence["issue_date"]:
        conflicts.add("effective_before_issued")
    if entry_date and licence.get("expiry_date") and entry_date > licence["expiry_date"]:
        conflicts.add("effective_after_expiry")
    if licence.get("status") in {"valid", "active", "licensed", "unspecified"}:
        conflicts.add("register_status_conflict")
    return (
        sorted(conflicts),
        sorted(entry_domains - register_domains),
        sorted(register_domains - entry_domains),
    )


def _build_enforcement_entry(
    row: Dict[str, Any],
    *,
    action: str,
) -> Dict[str, Any]:
    entry = copy.deepcopy(row)
    entry["action"] = action
    entry["entry_id"] = _entry_id(
        action,
        str(entry.get("licence_number_normalized") or ""),
        entry.get("date"),
    )
    entry["matches"] = []
    entry["match_status"] = "unmatched"
    entry["register_status_overridden"] = False
    entry["review_required"] = False
    return entry


def build_anjouan_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    raw_licences = [
        copy.deepcopy(item) for item in (source.get("license_register") or [])
    ]
    raw_suspended = [
        copy.deepcopy(item) for item in (source.get("suspended_licences") or [])
    ]
    raw_revoked = [
        copy.deepcopy(item) for item in (source.get("revoked_licences") or [])
    ]
    if not raw_licences:
        raise ValidationError("empty_table:license_register")
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])
    register_url = (
        str((documents.get("license_register") or {}).get("url") or "")
        or _clean_text(source.get("source_url"))
        or LICENSE_REGISTER_URL
    )
    suspended_url = (
        str((documents.get("suspended_licences") or {}).get("url") or "")
        or _clean_text(source.get("suspended_url"))
        or SUSPENDED_LICENCES_URL
    )
    revoked_url = (
        str((documents.get("revoked_licences") or {}).get("url") or "")
        or _clean_text(source.get("revoked_url"))
        or REVOKED_LICENCES_URL
    )

    holders: Dict[str, Dict[str, Any]] = {}
    licences_by_normalized: Dict[str, Dict[str, Any]] = {}
    licences: List[Dict[str, Any]] = []
    for row in raw_licences:
        normalized_number = str(row.get("licence_number_normalized") or "")
        if not normalized_number:
            raise ValidationError("empty_licence_number:license_register")
        if normalized_number in licences_by_normalized:
            raise ValidationError(
                f"duplicate_identifier:license_register:{normalized_number}"
            )
        normalized_name = (
            str(row.get("company_name_normalized") or "")
            or _normalize_party_name(row.get("company_name"))
        )
        if not normalized_name:
            raise ValidationError("empty_company_name:license_register")
        holder_id = _holder_id(normalized_name)
        holder = holders.get(holder_id)
        if holder is None:
            holder = {
                "holder_id": holder_id,
                "registry": "anjouan",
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

        licence = copy.deepcopy(row)
        licence.update({
            "licence_id": _licence_id(normalized_number),
            "holder_id": holder_id,
            "source_url": row.get("source_url") or register_url,
            "domain_names": sorted({
                item["domain"]
                for item in (licence.get("domains") or [])
                if item.get("domain")
            }),
            "enforcement_entries": [],
            "enforcement_status": None,
            "effective_status": licence.get("status"),
            "register_status_conflict": False,
            "register_status_overridden": False,
            "enforcement_conflicts": [],
            "review_required": False,
        })
        if (
            licence.get("issue_date")
            and licence.get("expiry_date")
            and licence["expiry_date"] < licence["issue_date"]
        ):
            warnings.append(
                f"expiry_before_issue:{normalized_number}"
            )
        holder["licences"].append(licence)
        licences_by_normalized[normalized_number] = licence
        licences.append(licence)

    enforcement_entries: List[Dict[str, Any]] = []
    seen_entry_ids: set = set()
    for rows, action in (
        (raw_suspended, "suspended"),
        (raw_revoked, "revoked"),
    ):
        for row in rows:
            entry = _build_enforcement_entry(row, action=action)
            entry_id = str(entry.get("entry_id") or "")
            if entry_id in seen_entry_ids:
                raise ValidationError(
                    f"duplicate_identifier:enforcement:{entry_id}"
                )
            seen_entry_ids.add(entry_id)
            licence = licences_by_normalized.get(
                str(entry.get("licence_number_normalized") or "")
            )
            if licence is not None:
                conflicts, entry_only, register_only = _enforcement_conflicts(
                    entry, licence
                )
                basis = [
                    f"licence_number:{entry.get('licence_number_normalized')}"
                ]
                match = {
                    "licence_id": licence.get("licence_id"),
                    "holder_id": licence.get("holder_id"),
                    "company_name": licence.get("company_name"),
                    "licence_number": licence.get("licence_number"),
                    "match_basis": basis,
                    "conflicts": conflicts,
                    "domains_only_in_enforcement": entry_only,
                    "domains_only_in_register": register_only,
                    "review_required": bool(conflicts),
                }
                entry["matches"].append(match)
                entry["review_required"] = bool(conflicts)
                entry["match_status"] = (
                    "matched_with_conflicts" if conflicts else "matched"
                )
                summary = _licence_enforcement_summary(
                    entry, match_basis=basis, conflicts=conflicts
                )
                licence["enforcement_entries"].append(summary)
            enforcement_entries.append(entry)

    enforcement_entries.sort(
        key=lambda item: (
            str(item.get("date") or ""),
            str(item.get("action") or ""),
            str(item.get("licence_number_normalized") or ""),
            str(item.get("entry_id") or ""),
        ),
        reverse=True,
    )

    for licence in licences:
        entries = licence.get("enforcement_entries") or []
        entries.sort(
            key=lambda item: (
                str(item.get("date") or ""),
                str(item.get("action") or ""),
                str(item.get("entry_id") or ""),
            ),
            reverse=True,
        )
        actions = {entry.get("action") for entry in entries}
        enforcement_status = (
            "revoked" if "revoked" in actions
            else "suspended" if "suspended" in actions
            else None
        )
        conflicts = sorted({
            conflict
            for entry in entries
            for conflict in (entry.get("conflicts") or [])
        })
        licence["enforcement_status"] = enforcement_status
        licence["effective_status"] = enforcement_status or licence.get("status")
        licence["enforcement_conflicts"] = conflicts
        licence["register_status_conflict"] = (
            "register_status_conflict" in conflicts
        )
        licence["review_required"] = bool(conflicts)
        licence["register_status_overridden"] = False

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
                str(item.get("licence_number_normalized") or ""),
            ),
        )
        holder["licences"] = licences_sorted
        holder["company_name_variants"] = sorted(
            {
                name for name in (holder.get("company_name_variants") or set()) if name
            }
        )
        holder["licence_ids"] = [
            item["licence_id"] for item in licences_sorted
        ]
        holder["licence_numbers"] = [
            item["licence_number"] for item in licences_sorted
        ]
        holder["domains"] = sorted({
            domain
            for item in licences_sorted
            for domain in (item.get("domain_names") or [])
        })
        holder["status_counts"] = dict(sorted(Counter(
            str(item.get("status") or "unspecified") for item in licences_sorted
        ).items()))
        holder["enforcement_statuses"] = sorted({
            str(item["enforcement_status"])
            for item in licences_sorted
            if item.get("enforcement_status")
        })
        holder["review_required"] = any(
            bool(item.get("review_required")) for item in licences_sorted
        )
        licensees.append(holder)

    licence_domains: List[Dict[str, Any]] = []
    domain_aggregates: Dict[str, Dict[str, Any]] = {}
    for licence in licences:
        for item in licence.get("domains") or []:
            domain = str(item.get("domain") or "")
            if not domain:
                continue
            link = {
                "licence_id": licence.get("licence_id"),
                "holder_id": licence.get("holder_id"),
                "company_name": licence.get("company_name"),
                "licence_number": licence.get("licence_number"),
                "licence_number_normalized": licence.get("licence_number_normalized"),
                "raw": item.get("raw"),
                "host": item.get("host"),
                "domain": domain,
                "path": item.get("path") or "",
                "register_status": licence.get("status"),
                "effective_status": licence.get("effective_status"),
                "source_url": licence.get("source_url"),
            }
            licence_domains.append(link)
            aggregate = domain_aggregates.get(domain)
            if aggregate is None:
                aggregate = {
                    "domain": domain,
                    "hosts": set(),
                    "licence_ids": set(),
                    "licence_numbers": set(),
                    "holder_ids": set(),
                    "holder_names": set(),
                    "whitelabel_licence_ids": set(),
                    "b2b_licence_ids": set(),
                    "b2c_licence_ids": set(),
                }
                domain_aggregates[domain] = aggregate
            aggregate["hosts"].add(str(item.get("host") or ""))
            aggregate["licence_ids"].add(str(licence.get("licence_id") or ""))
            aggregate["licence_numbers"].add(str(licence.get("licence_number") or ""))
            aggregate["holder_ids"].add(str(licence.get("holder_id") or ""))
            aggregate["holder_names"].add(str(licence.get("company_name") or ""))
            if licence.get("is_whitelabel"):
                aggregate["whitelabel_licence_ids"].add(
                    str(licence.get("licence_id") or "")
                )
            if licence.get("is_b2b"):
                aggregate["b2b_licence_ids"].add(
                    str(licence.get("licence_id") or "")
                )
            if licence.get("is_b2c"):
                aggregate["b2c_licence_ids"].add(
                    str(licence.get("licence_id") or "")
                )

    licence_domains.sort(
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("licence_number_normalized") or ""),
        )
    )
    domains: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        holder_ids = sorted(filter(None, aggregate["holder_ids"]))
        licence_ids = sorted(filter(None, aggregate["licence_ids"]))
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
            "has_whitelabel_licence": bool(aggregate["whitelabel_licence_ids"]),
            "whitelabel_licence_ids": sorted(
                filter(None, aggregate["whitelabel_licence_ids"])
            ),
            "b2b_licence_ids": sorted(filter(None, aggregate["b2b_licence_ids"])),
            "b2c_licence_ids": sorted(filter(None, aggregate["b2c_licence_ids"])),
        })

    status_counts = {
        "license_register": dict(sorted(Counter(
            str(item.get("status") or "unspecified") for item in licences
        ).items())),
        "suspended_licences": dict(sorted(Counter(
            str(item.get("status") or "suspended") for item in raw_suspended
        ).items())),
        "revoked_licences": dict(sorted(Counter(
            str(item.get("status") or "revoked") for item in raw_revoked
        ).items())),
    }
    counts = {
        "licensees": len(licensees),
        "licences": len(licences),
        "valid_licences": sum(
            1 for item in licences if item.get("status") == "valid"
        ),
        "expired_licences": sum(
            1 for item in licences if item.get("status") == "expired"
        ),
        "b2b_licences": sum(1 for item in licences if item.get("is_b2b")),
        "b2c_licences": sum(1 for item in licences if item.get("is_b2c")),
        "whitelabel_licences": sum(
            1 for item in licences if item.get("is_whitelabel")
        ),
        "licences_without_domains": sum(
            1 for item in licences if not (item.get("domains") or [])
        ),
        "domains": len(licence_domains),
        "unique_domains": len(domains),
        "domains_with_multiple_holders": sum(
            1 for item in domains if item.get("is_multi_holder")
        ),
        "domains_linked_to_whitelabel_licences": sum(
            1 for item in domains if item.get("has_whitelabel_licence")
        ),
        "licensees_with_multiple_licences": sum(
            1 for item in licensees if len(item.get("licences") or []) > 1
        ),
        "missing_issue_dates": sum(
            1 for item in licences if item.get("issue_date") is None
        ),
        "missing_expiry_dates": sum(
            1 for item in licences if item.get("expiry_date") is None
        ),
        "suspended_licences": sum(
            1 for item in enforcement_entries if item.get("action") == "suspended"
        ),
        "revoked_licences": sum(
            1 for item in enforcement_entries if item.get("action") == "revoked"
        ),
        "enforcement_entries": len(enforcement_entries),
        "matched_enforcement_entries": sum(
            1 for item in enforcement_entries if item.get("matches")
        ),
        "unmatched_enforcement_entries": sum(
            1 for item in enforcement_entries if not item.get("matches")
        ),
        "enforcement_entries_with_conflicts": sum(
            1 for item in enforcement_entries if item.get("review_required")
        ),
        "licences_with_enforcement": sum(
            1 for item in licences if item.get("enforcement_entries")
        ),
        "licences_with_enforcement_conflicts": sum(
            1 for item in licences if item.get("register_status_conflict")
        ),
    }

    rows_by_kind = {
        "license_register": len(raw_licences),
        "suspended_licences": len(raw_suspended),
        "revoked_licences": len(raw_revoked),
    }
    tables: Dict[str, Dict[str, Any]] = {}
    for kind in PAGE_KINDS:
        meta = documents.get(kind) or {}
        tables[kind] = {
            "present": bool(meta.get("present", True)),
            "url": meta.get("url"),
            "canonical_url": meta.get("canonical_url"),
            "title": meta.get("title"),
            "page_modified_at": meta.get("page_modified_at"),
            "sha256": meta.get("sha256"),
            "data_sha256": meta.get("data_sha256"),
            "byte_length": meta.get("byte_length"),
            "rows": rows_by_kind[kind],
            "fields": list(PAGE_FIELDS[kind]),
        }

    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": register_url,
        "register_url": register_url,
        "suspended_licences_url": suspended_url,
        "revoked_licences_url": revoked_url,
        "parser_version": PARSER_VERSION,
        "counts": counts,
        "status_counts": status_counts,
        "notes": [
            "Domains are published by Anjouan alongside each licence; raw values, hosts with subdomains, www-stripped match domains and paths are preserved separately.",
            "B2B, B2C and whitelabeling flags are preserved from the licence type. Whitelabeling is a licence-level flag; the source does not identify a specific domain as white-label.",
            "Enforcement entries are explicit dated decisions matched by licence number only. Conflicts are flagged for review and never override register status (register_status_overridden is always false).",
            "Enforcement entries absent from the current register may be former or historical licensees; only the explicit revoked page supports revoked status.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; warnings are retained for review.",
        ],
        "tables": tables,
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "licensees": licensees,
        "licence_domains": licence_domains,
        "domains": domains,
        "enforcement_entries": enforcement_entries,
    }


def parse_anjouan_register_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    return build_anjouan_index(parse_anjouan_source_payload(payload))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_anjouan_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    """Validate an Anjouan index against structural rules and last snapshot."""
    if not isinstance(index, dict):
        raise ValidationError("invalid_index_shape")
    for key in ("licensees", "licence_domains", "domains", "enforcement_entries"):
        if not isinstance(index.get(key), list):
            raise ValidationError(f"invalid_index_shape:{key}")
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    for key in ("licences", "licensees", "domains", "unique_domains"):
        if int(counts.get(key) or 0) <= 0:
            raise ValidationError(f"empty_index:{key}")
    tables = index.get("tables") if isinstance(index.get("tables"), dict) else {}
    for kind in PAGE_KINDS:
        if not isinstance(tables.get(kind), dict):
            raise ValidationError(f"missing_table_summary:{kind}")
        if not tables[kind].get("present"):
            raise ValidationError(f"missing_required_page:{kind}")

    licence_map: Dict[str, Dict[str, Any]] = {}
    holder_ids: set = set()
    normalized_numbers: set = set()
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
        if str(licensee.get("registry") or "") != "anjouan":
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
            number = str(licence.get("licence_number") or "").strip()
            normalized = str(licence.get("licence_number_normalized") or "").strip()
            if not number or not normalized:
                raise ValidationError(f"empty_identifier:licences:licence_number:{licence_id}")
            if normalized in normalized_numbers:
                raise ValidationError(f"duplicate_identifier:licences:{normalized}")
            normalized_numbers.add(normalized)
            for date_key in ("issue_date", "expiry_date"):
                value = licence.get(date_key)
                if value is not None and not _is_iso_date(value):
                    raise ValidationError(
                        f"invalid_date:licences:{licence_id}:{date_key}"
                    )
            if (
                licence.get("issue_date")
                and licence.get("expiry_date")
                and licence["expiry_date"] < licence["issue_date"]
            ):
                raise ValidationError(f"invalid_date_range:licences:{licence_id}")
            if licence.get("register_status_overridden") is not False:
                raise ValidationError("invalid_register_status_overridden")
            expected_effective = licence.get("enforcement_status") or licence.get("status")
            if licence.get("effective_status") != expected_effective:
                raise ValidationError(f"effective_status_mismatch:licences:{licence_id}")
            for domain in licence.get("domains") or []:
                if not isinstance(domain, dict):
                    raise ValidationError(f"invalid_domain:licences:{licence_id}")
                host = str(domain.get("host") or "").strip()
                match_domain = str(domain.get("domain") or "").strip()
                expected_domain = host[4:] if host.startswith("www.") else host
                if not host or not match_domain or expected_domain != match_domain:
                    raise ValidationError(
                        f"domain_mismatch:licences:{licence_id}:{host}:{match_domain}"
                    )
            for entry in licence.get("enforcement_entries") or []:
                if not isinstance(entry, dict) or not entry.get("entry_id"):
                    raise ValidationError(
                        f"invalid_enforcement_summary:licences:{licence_id}"
                    )
            licence_map[licence_id] = licence
            licence_count += 1

    entry_map: Dict[str, Dict[str, Any]] = {}
    for entry in index.get("enforcement_entries") or []:
        if not isinstance(entry, dict):
            raise ValidationError("invalid_enforcement_entry")
        entry_id = str(entry.get("entry_id") or "").strip()
        if not entry_id:
            raise ValidationError("empty_identifier:enforcement_entries:entry_id")
        if entry_id in entry_map:
            raise ValidationError(f"duplicate_identifier:enforcement:{entry_id}")
        entry_map[entry_id] = entry
        if entry.get("action") not in {"suspended", "revoked"}:
            raise ValidationError(f"invalid_enforcement_action:{entry_id}")
        if not str(entry.get("company_name") or "").strip():
            raise ValidationError(f"empty_identifier:enforcement:company_name:{entry_id}")
        if not str(entry.get("licence_number") or "").strip():
            raise ValidationError(f"empty_identifier:enforcement:licence_number:{entry_id}")
        if entry.get("date") is not None and not _is_iso_date(entry.get("date")):
            raise ValidationError(f"invalid_date:enforcement:{entry_id}")
        if entry.get("register_status_overridden") is not False:
            raise ValidationError("invalid_register_status_overridden")
        if not isinstance(entry.get("matches"), list):
            raise ValidationError(f"invalid_matches:enforcement:{entry_id}")
        for match in entry.get("matches") or []:
            if not isinstance(match, dict):
                raise ValidationError(f"invalid_match:enforcement:{entry_id}")
            if str(match.get("licence_id") or "") not in licence_map:
                raise ValidationError(f"missing_licence_reference:{entry_id}")

    licence_domain_ids: set = set()
    for link in index.get("licence_domains") or []:
        if not isinstance(link, dict):
            raise ValidationError("invalid_licence_domain_link")
        licence_id = str(link.get("licence_id") or "")
        licence = licence_map.get(licence_id)
        if licence is None:
            raise ValidationError(f"missing_licence_reference:licence_domains:{licence_id}")
        domain = str(link.get("domain") or "")
        host = str(link.get("host") or "")
        if not domain or not host:
            raise ValidationError(f"invalid_domain:licence_domains:{licence_id}")
        if not any(
            item.get("domain") == domain
            and item.get("host") == host
            and str(item.get("path") or "") == str(link.get("path") or "")
            for item in (licence.get("domains") or [])
        ):
            raise ValidationError(f"domain_link_mismatch:licence_domains:{licence_id}")
        licence_domain_ids.add(domain)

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
        for licence_id in domain_row.get("licence_ids") or []:
            if str(licence_id) not in licence_map:
                raise ValidationError(
                    f"missing_licence_reference:domains:{licence_id}"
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
    if licence_domain_ids - domain_names:
        raise ValidationError(
            f"missing_domain_aggregate:{sorted(licence_domain_ids - domain_names)[0]}"
        )

    derived = {
        "licences": licence_count,
        "licensees": len(holder_ids),
        "domains": len(index.get("licence_domains") or []),
        "unique_domains": len(domain_names),
        "enforcement_entries": len(entry_map),
        "suspended_licences": sum(
            1 for item in entry_map.values() if item.get("action") == "suspended"
        ),
        "revoked_licences": sum(
            1 for item in entry_map.values() if item.get("action") == "revoked"
        ),
    }
    for key, value in derived.items():
        if int(counts.get(key) or 0) != value:
            raise ValidationError(f"count_mismatch:{key}")

    licence_summary_refs = {
        str(entry.get("entry_id"))
        for licence in licence_map.values()
        for entry in (licence.get("enforcement_entries") or [])
    }
    if licence_summary_refs - set(entry_map):
        raise ValidationError(
            f"missing_enforcement_reference:{sorted(licence_summary_refs - set(entry_map))[0]}"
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
# Changes between snapshots
# ---------------------------------------------------------------------------

def _licence_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for licensee in index.get("licensees") or []:
        for licence in licensee.get("licences") or []:
            number = str(licence.get("licence_number_normalized") or "")
            if not number:
                continue
            result[number] = {
                "licence_id": licence.get("licence_id"),
                "licence_number": licence.get("licence_number"),
                "company_name": licence.get("company_name"),
                "status": str(licence.get("status") or ""),
                "effective_status": str(licence.get("effective_status") or ""),
                "licence_type_tokens": sorted(
                    licence.get("licence_type_tokens") or []
                ),
                "issue_date": licence.get("issue_date"),
                "expiry_date": licence.get("expiry_date"),
                "domains": sorted(
                    (
                        str(item.get("host") or ""),
                        str(item.get("path") or ""),
                    )
                    for item in (licence.get("domains") or [])
                ),
            }
    return result


def _domain_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for licensee in index.get("licensees") or []:
        for licence in licensee.get("licences") or []:
            number = str(licence.get("licence_number_normalized") or "")
            for item in licence.get("domains") or []:
                key = (
                    f"{number}:{item.get('host') or ''}"
                    f"{item.get('path') or ''}"
                )
                result[key] = {
                    "licence_number": licence.get("licence_number"),
                    "company_name": licence.get("company_name"),
                    "domain": item.get("domain"),
                    "host": item.get("host"),
                    "path": item.get("path") or "",
                }
    return result


def _enforcement_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for entry in index.get("enforcement_entries") or []:
        entry_id = str(entry.get("entry_id") or "")
        if not entry_id:
            continue
        result[entry_id] = {
            "action": entry.get("action"),
            "status": entry.get("status"),
            "date": entry.get("date"),
            "date_text": entry.get("date_text"),
            "licence_number": entry.get("licence_number"),
            "company_name": entry.get("company_name"),
            "reason": entry.get("reason"),
            "match_status": entry.get("match_status"),
            "matched_licence_ids": sorted(
                str(match.get("licence_id") or "")
                for match in (entry.get("matches") or [])
                if match.get("licence_id")
            ),
            "conflicts": sorted({
                str(conflict)
                for match in (entry.get("matches") or [])
                for conflict in (match.get("conflicts") or [])
            }),
        }
    return result


def compute_anjouan_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
    prev_licences = _licence_map(previous)
    new_licences = _licence_map(current)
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
    prev_domains = _domain_map(previous)
    new_domains = _domain_map(current)
    prev_enforcement = _enforcement_map(previous)
    new_enforcement = _enforcement_map(current)

    status_changes = []
    effective_status_changes = []
    type_changes = []
    date_changes = []
    for key in sorted(set(prev_licences) & set(new_licences)):
        before, after = prev_licences[key], new_licences[key]
        if before["status"] != after["status"]:
            status_changes.append({
                "licence_id": after["licence_id"],
                "licence_number": after["licence_number"],
                "company_name": after["company_name"],
                "from": before["status"],
                "to": after["status"],
            })
        if before["effective_status"] != after["effective_status"]:
            effective_status_changes.append({
                "licence_id": after["licence_id"],
                "licence_number": after["licence_number"],
                "company_name": after["company_name"],
                "from": before["effective_status"],
                "to": after["effective_status"],
            })
        if before["licence_type_tokens"] != after["licence_type_tokens"]:
            type_changes.append({
                "licence_id": after["licence_id"],
                "licence_number": after["licence_number"],
                "company_name": after["company_name"],
                "from": before["licence_type_tokens"],
                "to": after["licence_type_tokens"],
            })
        for field in ("issue_date", "expiry_date"):
            if before[field] != after[field]:
                date_changes.append({
                    "licence_id": after["licence_id"],
                    "licence_number": after["licence_number"],
                    "field": field,
                    "from": before[field],
                    "to": after[field],
                })

    domains_added = sorted(set(new_domains) - set(prev_domains))
    domains_removed = sorted(set(prev_domains) - set(new_domains))
    enforcement_added = []
    for entry_id in sorted(set(new_enforcement) - set(prev_enforcement)):
        row = new_enforcement[entry_id]
        enforcement_added.append({
            "entry_id": entry_id,
            "action": row.get("action"),
            "date": row.get("date"),
            "licence_number": row.get("licence_number"),
            "company_name": row.get("company_name"),
        })
    enforcement_removed = []
    for entry_id in sorted(set(prev_enforcement) - set(new_enforcement)):
        row = prev_enforcement[entry_id]
        enforcement_removed.append({
            "entry_id": entry_id,
            "action": row.get("action"),
            "date": row.get("date"),
            "licence_number": row.get("licence_number"),
            "company_name": row.get("company_name"),
        })
    enforcement_match_changes = []
    for entry_id in sorted(set(prev_enforcement) & set(new_enforcement)):
        before, after = prev_enforcement[entry_id], new_enforcement[entry_id]
        before_state = (
            before["match_status"], before["matched_licence_ids"], before["conflicts"]
        )
        after_state = (
            after["match_status"], after["matched_licence_ids"], after["conflicts"]
        )
        if before_state != after_state:
            enforcement_match_changes.append({
                "entry_id": entry_id,
                "from": {
                    "match_status": before["match_status"],
                    "matched_licence_ids": before["matched_licence_ids"],
                    "conflicts": before["conflicts"],
                },
                "to": {
                    "match_status": after["match_status"],
                    "matched_licence_ids": after["matched_licence_ids"],
                    "conflicts": after["conflicts"],
                },
            })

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
    counts_delta = {
        key: new_counts.get(key, 0) - prev_counts.get(key, 0)
        for key in sorted(set(prev_counts) | set(new_counts))
    }
    return {
        "has_previous": True,
        "counts_delta": counts_delta,
        "licensees_added": len(set(new_licensees) - set(prev_licensees)),
        "licensees_removed": len(set(prev_licensees) - set(new_licensees)),
        "licences_added": len(set(new_licences) - set(prev_licences)),
        "licences_removed": len(set(prev_licences) - set(new_licences)),
        "licence_status_changes": status_changes[:100],
        "licence_status_change_count": len(status_changes),
        "licence_effective_status_changes": effective_status_changes[:100],
        "licence_effective_status_change_count": len(effective_status_changes),
        "licence_type_changes": type_changes[:100],
        "licence_type_change_count": len(type_changes),
        "licence_date_changes": date_changes[:100],
        "licence_date_change_count": len(date_changes),
        "domains_added": domains_added[:100],
        "domains_added_count": len(domains_added),
        "domains_removed": domains_removed[:100],
        "domains_removed_count": len(domains_removed),
        "enforcement_entries_added": enforcement_added[:100],
        "enforcement_entries_added_count": len(enforcement_added),
        "enforcement_entries_removed": enforcement_removed[:100],
        "enforcement_entries_removed_count": len(enforcement_removed),
        "enforcement_match_changes": enforcement_match_changes[:100],
        "enforcement_match_change_count": len(enforcement_match_changes),
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_anjouan_register_text(index: Dict[str, Any]) -> str:
    """Render the full joined Anjouan index as a readable text file."""
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    lines: List[str] = [
        "Anjouan Gaming Authority (Anjouan Gaming) Internet Gaming Licence Register",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', LICENSE_REGISTER_URL)}",
        f"Suspended licences URL: {index.get('suspended_licences_url', SUSPENDED_LICENCES_URL)}",
        f"Revoked licences URL: {index.get('revoked_licences_url', REVOKED_LICENCES_URL)}",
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
            f"Domains: {len(licensee.get('domains') or [])}"
        )
        variants = licensee.get("company_name_variants") or []
        if len(variants) > 1:
            lines.append("  Name variants: " + " | ".join(variants))
        for licence in licensee.get("licences") or []:
            flags = ",".join(licence.get("licence_type_tokens") or []) or "-"
            lines.append(
                f"  Licence {licence.get('licence_number', '')} "
                f"[{licence.get('licence_id', '')}] | "
                f"register_status={licence.get('status', '')} | "
                f"effective_status={licence.get('effective_status', '')} | "
                f"type={licence.get('licence_type_text', '')} [{flags}] | "
                f"issued={licence.get('issue_date') or '?'} | "
                f"expires={licence.get('expiry_date') or '?'}"
            )
            for entry in licence.get("enforcement_entries") or []:
                conflicts = ",".join(entry.get("conflicts") or []) or "none"
                lines.append(
                    f"    Enforcement: {entry.get('action', '')} | "
                    f"date={entry.get('date') or entry.get('date_text') or '?'} | "
                    f"reason={entry.get('reason') or ''} | conflicts={conflicts}"
                )
            for domain in licence.get("domains") or []:
                lines.append(
                    f"    Domain: {domain.get('raw', '')} "
                    f"[host={domain.get('host', '')} "
                    f"domain={domain.get('domain', '')} "
                    f"path={domain.get('path', '')}]"
                )
        lines.append("")

    lines.extend(["DOMAINS", ""])
    for domain in index.get("domains") or []:
        lines.append(
            f"{domain.get('domain', '')} | licences={domain.get('licence_count', 0)} | "
            f"holders={domain.get('holder_count', 0)} | "
            f"multi_holder={str(bool(domain.get('is_multi_holder'))).lower()} | "
            f"whitelabel={str(bool(domain.get('has_whitelabel_licence'))).lower()} | "
            f"hosts={','.join(domain.get('hosts') or [])}"
        )
    lines.append("")

    lines.extend(["ENFORCEMENT ENTRIES", ""])
    for entry in index.get("enforcement_entries") or []:
        lines.append(
            f"{str(entry.get('action') or '').upper()} | "
            f"{entry.get('licence_number', '')} | "
            f"{entry.get('company_name', '')} | "
            f"date={entry.get('date') or entry.get('date_text') or '?'} | "
            f"status={entry.get('status_text', '')} | "
            f"match={entry.get('match_status', '')}"
        )
        lines.append(
            f"  Entry ID: {entry.get('entry_id', '')} | "
            f"type={entry.get('licence_type_text', '')} | "
            f"reason={entry.get('reason') or ''}"
        )
        domains = ", ".join(
            str(item.get("raw") or item.get("domain") or "")
            for item in (entry.get("domains") or [])
        )
        lines.append(f"  Domains: {domains}")
        for match in entry.get("matches") or []:
            lines.append(
                f"  Match: {match.get('company_name', '')} "
                f"[{match.get('licence_id', '')}] "
                f"basis={','.join(match.get('match_basis') or [])} "
                f"conflicts={','.join(match.get('conflicts') or []) or 'none'}"
            )
        lines.append("")

    warnings = index.get("warnings") or []
    if warnings:
        lines.append("WARNINGS")
        lines.append("; ".join(str(item) for item in warnings))
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Fetching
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


def _http_get_once(url: str, *, timeout: int) -> Tuple[bytes, Dict[str, str]]:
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
            return payload, headers
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:  # noqa: BLE001
            body = b""
        if exc.code == 429:
            retry_after = None
            if exc.headers is not None:
                retry_after = _parse_retry_after(exc.headers.get("Retry-After"))
            raise _RateLimited(retry_after) from exc
        text = body.decode("utf-8", errors="replace")
        if exc.code in (403, 503) and _is_challenge_page(text):
            raise SourceUnavailable(f"challenge_detected:http_{exc.code}") from exc
        raise _FetchFailed(f"http_{exc.code}") from exc
    except Exception as exc:  # noqa: BLE001
        raise _FetchFailed("fetch_failed") from exc


def _fetch_page_with_retries(
    kind: str,
    url: str,
    *,
    timeout: int,
    max_retries: int = 5,
    retry_backoff: float = 2.0,
) -> Tuple[str, Dict[str, str], bytes]:
    label = f"page:{kind}"
    attempts = max(0, int(max_retries))
    for attempt in range(attempts + 1):
        try:
            payload, headers = _http_get_once(url, timeout=timeout)
        except SourceUnavailable:
            raise
        except _RateLimited as exc:
            if attempt >= attempts:
                raise SourceUnavailable(f"rate_limited:{label}") from exc
            delay = (
                exc.retry_after
                if exc.retry_after is not None
                else min(15.0 * (2 ** attempt), 120.0)
            )
            print(
                f"anjouan {label}: rate limited, retrying in {delay:.1f}s",
                file=sys.stderr,
            )
            time.sleep(delay)
            continue
        except _FetchFailed as exc:
            if attempt >= attempts:
                raise SourceUnavailable(f"fetch_failed:{label}:{exc}") from exc
            time.sleep(min(retry_backoff * (2 ** attempt), 30.0))
            continue

        content_type = headers.get("content-type", "")
        if content_type and (
            "text/html" not in content_type.casefold()
            and "application/xhtml" not in content_type.casefold()
        ):
            raise SourceUnavailable(f"unexpected_content_type:{label}")
        text = payload.decode("utf-8", errors="replace")
        if _is_challenge_page(text):
            raise SourceUnavailable(f"challenge_detected:{label}")
        marker = PAGE_CONFIG[kind]["script_id"]
        if marker.casefold() not in text.casefold():
            raise SourceUnavailable(f"unexpected_response:{label}")
        return text, headers, payload
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_anjouan_payload(
    *,
    source_url: str = LICENSE_REGISTER_URL,
    suspended_url: str = SUSPENDED_LICENCES_URL,
    revoked_url: str = REVOKED_LICENCES_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch the live Anjouan register, suspended and revoked pages sequentially."""
    urls = {
        "license_register": source_url,
        "suspended_licences": suspended_url,
        "revoked_licences": revoked_url,
    }
    pages: Dict[str, Dict[str, Any]] = {}
    requests_meta: List[Dict[str, Any]] = []
    for position, kind in enumerate(PAGE_KINDS):
        if position > 0 and request_delay > 0:
            time.sleep(request_delay)
        text, headers, raw_bytes = _fetch_page_with_retries(
            kind,
            urls[kind],
            timeout=timeout,
            max_retries=max_retries,
        )
        sha = _sha256_bytes(raw_bytes)
        pages[kind] = {
            "url": urls[kind],
            "html": text,
            "sha256": sha,
            "byte_length": len(raw_bytes),
            "content_type": headers.get("content-type"),
            "etag": headers.get("etag"),
            "last_modified": headers.get("last-modified"),
        }
        requests_meta.append({
            "kind": kind,
            "url": urls[kind],
            "status": "ok",
            "sha256": sha,
            "byte_length": len(raw_bytes),
        })
    return {
        "source_url": source_url,
        "suspended_url": suspended_url,
        "revoked_url": revoked_url,
        "pages": pages,
        "requests": requests_meta,
    }


# ---------------------------------------------------------------------------
# Snapshot persistence
# ---------------------------------------------------------------------------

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
    for kind in PAGE_KINDS:
        entry = raw_pages.get(kind)
        if not isinstance(entry, dict):
            continue
        html_text = _decode_html(entry.get("html"))
        (pages_dir / f"{kind}.html").write_text(html_text, encoding="utf-8")
        meta = {
            key: value for key, value in entry.items() if key != "html"
        }
        meta["file"] = f"pages/{kind}.html"
        pages_meta[kind] = meta
    _atomic_write_json(raw_dir / "pages.json", pages_meta)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_anjouan_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = LICENSE_REGISTER_URL,
    suspended_url: str = SUSPENDED_LICENCES_URL,
    revoked_url: str = REVOKED_LICENCES_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a full Anjouan register snapshot.

    The previous published snapshot and ``latest.json`` remain unchanged when a
    fetch, parse, validation or staged-publish step fails.
    """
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
            raw_payload = fetch_anjouan_payload(
                source_url=source_url,
                suspended_url=suspended_url,
                revoked_url=revoked_url,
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
        source = parse_anjouan_source_payload(raw_payload)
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

    content_hash, component_hashes = compute_anjouan_content_hash(source)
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
        index = build_anjouan_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        index["suspended_licences_url"] = suspended_url
        index["revoked_licences_url"] = revoked_url
        validation_warnings = validate_anjouan_register(
            index,
            previous_index,
            max_drop_ratio=max_drop_ratio,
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
    changes = compute_anjouan_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/anjouan_register.json"
    txt_rel = f"{snapshot_ref}/anjouan_register.txt"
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
            suspended_url,
            revoked_url,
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
        "suspended_url": suspended_url,
        "revoked_url": revoked_url,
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
        _atomic_write_json(staging_dir / "anjouan_register.json", index)
        _atomic_write_text(
            staging_dir / "anjouan_register.txt",
            render_anjouan_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "anjouan_register.json")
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
            or len(staged_index.get("enforcement_entries") or [])
            != len(index.get("enforcement_entries") or [])
            or len(staged_index.get("domains") or [])
            != len(index.get("domains") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "anjouan_register.txt").read_text(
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
            "Scrape the full Anjouan Gaming Authority licence register, "
            "suspended licences and revoked licences into a dated local snapshot."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/anjouan)",
    )
    parser.add_argument("--source-url", default=LICENSE_REGISTER_URL)
    parser.add_argument("--suspended-url", default=SUSPENDED_LICENCES_URL)
    parser.add_argument("--revoked-url", default=REVOKED_LICENCES_URL)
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
        help="Store the downloaded HTML pages inside the snapshot",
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
        summary = refresh_anjouan_register(
            output_root=Path(args.output_root),
            source_url=args.source_url,
            suspended_url=args.suspended_url,
            revoked_url=args.revoked_url,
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
