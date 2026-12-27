"""Belgian Gaming Commission (BE) online licence lists register flow.

Follows ``igaming-licence-sources.md`` for the Belgium direction:

* Read the official Gaming Commission licences page and its three relevant
  licence-type pages (A+/A casinos, B+/B slot machine arcades, F1+/F2 betting)
  to verify that the official online-list links are present and current.
* Only the online ``A+``, ``B+`` and ``F1+`` active licence lists are collected.
  Offline/land-based classes (A, B, C, D, E, F1 and the F2 categories) are
  explicitly recorded as excluded scope and are never merged into this index.
* The official data host publishes one ``rows.json`` document per class. Each
  row preserves the published Dossier ID, applicant/operator, establishment,
  decision/publication/expiry dates and website field. Comma-separated website
  values are split into individual domain links while keeping the raw field;
  missing or invalid website values are warned about and sent to review instead
  of being guessed.
* Stage and validate every run before publishing; keep run ID, original URLs,
  UTC retrieval time, content hashes, parser version and snapshot reference in
  a manifest. Repeated identical canonical reads update observation time
  without creating duplicate snapshots, and failures leave the previous
  published snapshot intact.

Outputs under ``data/regulatory/belgium/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/belgium_register.json``
    Full operator/licence/domain index and scope summary.
``snapshots/<snapshot_id>/belgium_register.txt``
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
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urljoin, urlsplit

INDEX_SCHEMA = "belgium_register/1"
MANIFEST_SCHEMA = "belgium_refresh_manifest/1"
PARSER_VERSION = "belgium_register_parser/1"
SOURCE_ID = "belgium_gc"
SOURCE_CODE = "BE"
SOURCE_NAME = "Gaming Commission (Belgium)"
JURISDICTION = "Belgium"

BELGIUM_LICENCES_URL = "https://www.gamingcommission.be/en/operators/licences"
BELGIUM_SOURCE_URL = BELGIUM_LICENCES_URL
REGISTER_PAGE_URL = BELGIUM_LICENCES_URL

PAGE_URLS = {
    "licences": BELGIUM_LICENCES_URL,
    "a_plus": (
        "https://www.gamingcommission.be/en/operators/licences/"
        "casinos-licence-a-a"
    ),
    "b_plus": (
        "https://www.gamingcommission.be/en/operators/licences/"
        "slot-machine-arcades-licence-b-b"
    ),
    "f1_plus": (
        "https://www.gamingcommission.be/en/operators/licences/"
        "betting-licence-f1-f2-f1"
    ),
}
PAGE_KEYS = tuple(PAGE_URLS.keys())

DATASET_CLASSES: Dict[str, Dict[str, Any]] = {
    "a_plus": {
        "licence_class_key": "a_plus",
        "licence_class": "A+",
        "dataset_key": "APLUS",
        "title": "Online casino licence (A+)",
        "page_key": "a_plus",
        "page_url": PAGE_URLS["a_plus"],
        "table_url": (
            "https://data.gamingcommission.be/licenses/APLUS/latest/"
            "table.html?lang=en"
        ),
        "rows_url": (
            "https://data.gamingcommission.be/licenses/APLUS/latest/rows.json"
        ),
    },
    "b_plus": {
        "licence_class_key": "b_plus",
        "licence_class": "B+",
        "dataset_key": "BPLUS",
        "title": "Online slot machine arcade licence (B+)",
        "page_key": "b_plus",
        "page_url": PAGE_URLS["b_plus"],
        "table_url": (
            "https://data.gamingcommission.be/licenses/BPLUS/latest/"
            "table.html?lang=en"
        ),
        "rows_url": (
            "https://data.gamingcommission.be/licenses/BPLUS/latest/rows.json"
        ),
    },
    "f1_plus": {
        "licence_class_key": "f1_plus",
        "licence_class": "F1+",
        "dataset_key": "FAPLUS",
        "title": "Online betting licence (F1+)",
        "page_key": "f1_plus",
        "page_url": PAGE_URLS["f1_plus"],
        "table_url": (
            "https://data.gamingcommission.be/licenses/FAPLUS/latest/"
            "table.html?lang=en"
        ),
        "rows_url": (
            "https://data.gamingcommission.be/licenses/FAPLUS/latest/rows.json"
        ),
    },
}
INCLUDED_LICENCE_CLASSES = ("a_plus", "b_plus", "f1_plus")
INCLUDED_LICENCE_CLASS_LABELS = ("A+", "B+", "F1+")
EXCLUDED_LICENCE_CLASSES = ("a", "b", "c", "d", "e", "f1", "f2")
EXCLUDED_LICENCE_CLASS_LABELS = ("A", "B", "C", "D", "E", "F1", "F2")
PAGE_KINDS = ("source_pages", "a_plus", "b_plus", "f1_plus")
REQUIRED_PAGE_KINDS = PAGE_KINDS
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/belgium")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
_DROP_CHECK_KEYS = (
    "operators",
    "licences",
    "a_plus_licences",
    "b_plus_licences",
    "f1_plus_licences",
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
    "gamingcommission.be",
    "www.gamingcommission.be",
    "data.gamingcommission.be",
}
_OFFICIAL_DATA_HOSTS = {
    "data.gamingcommission.be",
    "gamingcommission.be",
    "www.gamingcommission.be",
}
_PAGE_MARKERS = {
    "licences": ("licences", "licence"),
    "a_plus": ("a+", "a \\- a+"),
    "b_plus": ("b+", "b \\- b+"),
    "f1_plus": ("f1+", "f1 \\- f2 \\- f1+"),
}
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_TZ_OFFSETS = {
    "CET": 1, "CEST": 2, "UTC": 0, "GMT": 0, "WET": 0, "WEST": 1,
}
_VALID_DAYS = {
    "mon", "tue", "wed", "thu", "fri", "sat", "sun",
}


class SourceUnavailable(RuntimeError):
    """Raised when Belgium source pages or datasets cannot be fetched."""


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


def _parse_belgium_date(
    value: Any,
    *,
    field: str,
    context: str,
    warnings: List[str],
    review_reasons: List[str],
) -> Tuple[Optional[str], Optional[str]]:
    raw = _clean_text(value)
    if not raw:
        warnings.append(f"missing_date:{context}:{field}")
        review_reasons.append(f"missing_date:{field}")
        return None, None
    match = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[ T].*)?$", raw)
    if match and _is_iso_date(match.group(1)):
        return match.group(1), raw
    match = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", raw)
    if match:
        day, month, year = map(int, match.groups())
        try:
            return date(year, month, day).isoformat(), raw
        except ValueError:
            pass
    warnings.append(f"invalid_date:{context}:{field}:{raw}")
    review_reasons.append(f"invalid_date:{field}")
    return None, raw


def _parse_belgium_created(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    match = re.match(
        r"^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+"
        r"([A-Za-z]{3})\s+(\d{1,2})\s+"
        r"(\d{2}):(\d{2}):(\d{2})\s+"
        r"([A-Za-z]+)\s+(\d{4})$",
        text,
    )
    if not match:
        return None
    month_text, day_text, hour_text, minute_text, second_text, tz_name, year_text = match.groups()
    month = _MONTHS.get(month_text.casefold())
    tz_hours = _TZ_OFFSETS.get(tz_name.upper())
    if month is None or tz_hours is None:
        return None
    try:
        dt = datetime(
            int(year_text), month, int(day_text),
            int(hour_text), int(minute_text), int(second_text),
            tzinfo=timezone(timedelta(hours=tz_hours)),
        ).astimezone(timezone.utc)
    except ValueError:
        return None
    return dt.isoformat()


def _normalize_website_token(
    token: Any,
    *,
    base_url: str = "",
) -> Optional[Dict[str, Any]]:
    raw_text = _clean_text(token)
    if not raw_text:
        return None
    candidate = raw_text
    if not candidate.startswith(("http://", "https://")):
        candidate = "https://" + candidate
    elif base_url:
        candidate = urljoin(base_url, candidate)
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


def _website_domains(
    raw_website: Any,
    *,
    context: str,
    warnings: List[str],
    review_reasons: List[str],
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    raw = _clean_text(raw_website)
    if not raw:
        warnings.append(f"missing_website:{context}")
        review_reasons.append("missing_website")
        return None, []
    tokens = [token for token in re.split(r"[,;\s]+", raw) if token]
    domains: List[Dict[str, Any]] = []
    seen_signatures: set = set()
    for token in tokens:
        parsed = _normalize_website_token(token)
        if parsed is None:
            warnings.append(f"invalid_website_value:{context}:{token}")
            review_reasons.append("invalid_website_value")
            continue
        signature = (
            parsed["host"], parsed["path"], parsed["query"],
        )
        if signature in seen_signatures:
            continue
        seen_signatures.add(signature)
        domains.append(parsed)
    if not domains:
        if not review_reasons:
            warnings.append(f"invalid_website_value:{context}:{raw}")
            review_reasons.append("invalid_website_value")
        return raw, []
    return raw, domains


# ---------------------------------------------------------------------------
# Lightweight HTML page parser
# ---------------------------------------------------------------------------

class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: List[str] = []
        self._in_title = False
        self.h1_parts: List[str] = []
        self._in_h1 = False
        self.canonical: Optional[str] = None
        self.description: Optional[str] = None
        self.anchors: List[Dict[str, str]] = []
        self._anchor: Optional[Dict[str, Any]] = None
        self.text_parts: List[str] = []

    def handle_starttag(
        self, tag: str, attrs: List[Tuple[str, Optional[str]]]
    ) -> None:
        tag = tag.lower()
        attr = {
            str(name).lower(): (str(value) if value is not None else "")
            for name, value in attrs
        }
        if tag == "title":
            self._in_title = True
            self.title_parts = []
        elif tag == "h1":
            self._in_h1 = True
        elif tag == "link":
            rel = attr.get("rel", "").casefold().split()
            if "canonical" in rel and attr.get("href"):
                self.canonical = attr["href"].strip()
        elif tag == "meta":
            key = (attr.get("name") or attr.get("property") or "").casefold()
            if key == "description" and attr.get("content"):
                self.description = _clean_text(attr["content"]) or None
        elif tag == "a":
            href = attr.get("href", "").strip()
            self._anchor = {"href": href, "text": []}

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        elif tag == "h1":
            self._in_h1 = False
        elif tag == "a" and self._anchor is not None:
            text = _clean_text("".join(self._anchor.get("text") or []))
            if self._anchor.get("href"):
                self.anchors.append({
                    "href": str(self._anchor["href"]),
                    "text": text,
                })
            self._anchor = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._in_h1:
            self.h1_parts.append(data)
        self.text_parts.append(data)
        if self._anchor is not None:
            self._anchor["text"].append(data)


def _check_page_html(html_text: str, *, page_key: str) -> None:
    if not html_text.strip():
        raise ValidationError(f"empty_page:{page_key}")
    lowered = html_text.casefold()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        raise ValidationError(f"challenge_detected:{page_key}")
    markers = _PAGE_MARKERS.get(page_key, ())
    if markers and not any(marker in lowered for marker in markers):
        raise ValidationError(f"unexpected_page:{page_key}")


def parse_belgium_page_html(
    html: Any,
    *,
    source_url: str = BELGIUM_LICENCES_URL,
    page_key: str = "licences",
) -> Dict[str, Any]:
    if page_key not in PAGE_URLS:
        raise ValidationError(f"unknown_page_key:{page_key}")
    html_text = _decode_html(html)
    _check_page_html(html_text, page_key=page_key)
    parser = _PageParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(f"invalid_html:{page_key}") from exc
    anchors: List[Dict[str, str]] = []
    seen_urls: set = set()
    for anchor in parser.anchors:
        href = _clean_text(anchor.get("href"))
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        resolved = urljoin(source_url, href)
        try:
            parsed_url = urlsplit(resolved)
        except ValueError:
            continue
        if parsed_url.scheme.casefold() not in {"http", "https"}:
            continue
        if not parsed_url.hostname:
            continue
        key = resolved
        if key in seen_urls:
            continue
        seen_urls.add(key)
        anchors.append({
            "url": resolved,
            "text": _clean_text(anchor.get("text")),
        })
    title_text = _clean_text("".join(parser.title_parts)) or None
    heading_text = _clean_text("".join(parser.h1_parts)) or None
    all_text = _clean_text("".join(parser.text_parts))
    last_update_match = re.search(
        r"Last update:\s*(\d{1,2}/\d{1,2}/\d{4})", all_text, re.I
    )
    last_update_text = last_update_match.group(1) if last_update_match else None
    online_table_url: Optional[str] = None
    rows_url: Optional[str] = None
    warnings: List[str] = []
    if page_key in DATASET_CLASSES:
        dataset_key = DATASET_CLASSES[page_key]["dataset_key"]
        expected_path = f"/licenses/{dataset_key}/latest/table.html".casefold()
        matches = [
            anchor["url"]
            for anchor in anchors
            if (urlsplit(anchor["url"]).hostname or "").lower().rstrip(".") in _OFFICIAL_DATA_HOSTS
            and urlsplit(anchor["url"]).path.casefold().endswith(expected_path)
        ]
        if matches:
            online_table_url = matches[0]
            rows_url = urljoin(online_table_url, "rows.json")
        else:
            warnings.append(f"missing_online_list_link:{dataset_key}")
    canonical = parser.canonical
    description = parser.description
    return {
        "kind": "source_page",
        "page_key": page_key,
        "url": source_url,
        "title": title_text,
        "heading": heading_text,
        "canonical_url": canonical,
        "description": description,
        "last_update_text": last_update_text,
        "anchors": anchors,
        "online_table_url": online_table_url,
        "rows_url": rows_url,
        "warnings": sorted(set(warnings)),
        "data_sha256": _sha256_json({
            "title": title_text,
            "heading": heading_text,
            "canonical_url": canonical,
            "description": description,
            "last_update_text": last_update_text,
            "online_table_url": online_table_url,
            "rows_url": rows_url,
        }),
    }


# ---------------------------------------------------------------------------
# Dataset parsing
# ---------------------------------------------------------------------------

def _canonical_licence_row(row: Dict[str, Any]) -> Dict[str, Any]:
    domains = sorted(
        (
            {
                "raw": item.get("raw"),
                "url": item.get("url"),
                "scheme": item.get("scheme"),
                "host": item.get("host"),
                "domain": item.get("domain"),
                "path": item.get("path"),
                "query": item.get("query"),
            }
            for item in row.get("domains") or []
        ),
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("query") or ""),
        ),
    )
    return {
        "licence_class_key": row.get("licence_class_key"),
        "licence_class": row.get("licence_class"),
        "dataset_key": row.get("dataset_key"),
        "dossier_id": row.get("dossier_id"),
        "operator_name": row.get("operator_name"),
        "operator_name_normalized": row.get("operator_name_normalized"),
        "establishment": row.get("establishment"),
        "decision_date": row.get("decision_date"),
        "expiration_date": row.get("expiration_date"),
        "publication_date": row.get("publication_date"),
        "website_status": row.get("website_status"),
        "domains": domains,
        "status": row.get("status"),
        "review_reasons": sorted(row.get("review_reasons") or []),
    }


def parse_belgium_dataset(
    payload: Any,
    *,
    licence_class_key: str,
    dataset_url: str = "",
    page_url: str = "",
    warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    if licence_class_key not in DATASET_CLASSES:
        raise ValidationError(f"unexpected_licence_class:{licence_class_key}")
    metadata = DATASET_CLASSES[licence_class_key]
    dataset_key = metadata["dataset_key"]
    warnings_list = list(warnings or [])
    if isinstance(payload, (bytes, bytearray, str)):
        text = _decode_html(payload)
        try:
            obj = json.loads(text)
        except Exception as exc:  # noqa: BLE001
            raise ValidationError(f"invalid_json:{dataset_key}") from exc
    elif isinstance(payload, dict):
        obj = payload
    else:
        raise ValidationError(f"invalid_dataset:{dataset_key}")
    if not isinstance(obj, dict):
        raise ValidationError(f"invalid_dataset:{dataset_key}")
    rows_data = obj.get("data")
    if rows_data is None and isinstance(obj.get("rows"), list):
        rows_data = obj.get("rows")
    if not isinstance(rows_data, list):
        raise ValidationError(f"missing_data:{dataset_key}")
    if not rows_data:
        raise ValidationError(f"empty_table:{dataset_key}")
    created_raw = _clean_text(obj.get("created")) or None
    created_utc = _parse_belgium_created(created_raw) if created_raw else None
    if created_raw and created_utc is None:
        warnings_list.append(f"unparseable_dataset_created:{dataset_key}:{created_raw}")
    rows: List[Dict[str, Any]] = []
    seen_dossiers: set = set()
    for index, source_row in enumerate(rows_data, 1):
        if not isinstance(source_row, dict):
            raise ValidationError(f"invalid_row:{dataset_key}:{index}")
        dossier_id = _clean_text(source_row.get("dossierId"))
        operator_name = _clean_text(source_row.get("operator"))
        if not dossier_id:
            raise ValidationError(
                f"empty_identifier:{dataset_key}:dossierId:{index}"
            )
        if not operator_name:
            raise ValidationError(
                f"empty_identifier:{dataset_key}:operator:{index}"
            )
        if (licence_class_key, dossier_id) in seen_dossiers:
            raise ValidationError(
                f"duplicate_identifier:{dataset_key}:dossierId:{dossier_id}"
            )
        seen_dossiers.add((licence_class_key, dossier_id))
        row_warnings: List[str] = []
        review_reasons: List[str] = []
        context = f"{licence_class_key}:{dossier_id}"
        establishment = _clean_text(source_row.get("establishment")) or None
        if not establishment:
            row_warnings.append(f"missing_establishment:{context}")
            review_reasons.append("missing_establishment")
        website_raw, domains = _website_domains(
            source_row.get("website"),
            context=context,
            warnings=row_warnings,
            review_reasons=review_reasons,
        )
        if not website_raw:
            website_status = "not_published"
        elif domains:
            website_status = "parsed_domains"
        else:
            website_status = "non_domain_value"
        decision_date, decision_raw = _parse_belgium_date(
            source_row.get("decisionDate"),
            field="decision_date",
            context=context,
            warnings=row_warnings,
            review_reasons=review_reasons,
        )
        expiration_date, expiration_raw = _parse_belgium_date(
            source_row.get("expirationDate"),
            field="expiration_date",
            context=context,
            warnings=row_warnings,
            review_reasons=review_reasons,
        )
        publication_date, publication_raw = _parse_belgium_date(
            source_row.get("publicationDate"),
            field="publication_date",
            context=context,
            warnings=row_warnings,
            review_reasons=review_reasons,
        )
        if decision_date and expiration_date and expiration_date < decision_date:
            row_warnings.append(f"invalid_date_range:{context}")
            review_reasons.append("invalid_date_range")
        rows.append({
            "source_row_index": index,
            "row_index": index,
            "licence_class_key": licence_class_key,
            "licence_class": metadata["licence_class"],
            "dataset_key": dataset_key,
            "dataset_title": metadata["title"],
            "dossier_id": dossier_id,
            "licence_identifier": dossier_id,
            "operator_name": operator_name,
            "operator_name_normalized": _normalize_party_name(operator_name),
            "establishment": establishment,
            "establishment_normalized": _normalize_party_name(establishment),
            "decision_date_raw": decision_raw,
            "decision_date": decision_date,
            "expiration_date_raw": expiration_raw,
            "expiration_date": expiration_date,
            "publication_date_raw": publication_raw,
            "publication_date": publication_date,
            "website_raw": website_raw,
            "website_status": website_status,
            "domains": domains,
            "domain_names": sorted({item["domain"] for item in domains}),
            "status": "listed_as_active",
            "status_text": "Published in official active licence list",
            "source_url": dataset_url or metadata["rows_url"],
            "source_page_url": page_url or metadata["page_url"],
            "review_required": bool(review_reasons),
            "review_reasons": sorted(set(review_reasons)),
            "warnings": sorted(set(row_warnings)),
            "raw_fields": dict(source_row),
        })
        warnings_list.extend(row_warnings)
    return {
        "kind": "licence_dataset",
        "licence_class_key": licence_class_key,
        "licence_class": metadata["licence_class"],
        "dataset_key": dataset_key,
        "dataset_title": metadata["title"],
        "url": dataset_url or metadata["rows_url"],
        "page_url": page_url or metadata["page_url"],
        "created_raw": created_raw,
        "created_utc": created_utc,
        "rows": rows,
        "row_count": len(rows),
        "warnings": sorted(set(warnings_list)),
        "data_sha256": _sha256_json([
            _canonical_licence_row(row)
            for row in sorted(
                rows,
                key=lambda item: (
                    str(item.get("licence_class_key") or ""),
                    str(item.get("dossier_id") or ""),
                    str(item.get("establishment") or ""),
                ),
            )
        ]),
    }


# ---------------------------------------------------------------------------
# Payload normalization
# ---------------------------------------------------------------------------

def _entry_parts(entry: Any, *, kind: str, key: str) -> Tuple[str, Dict[str, Any]]:
    if isinstance(entry, (str, bytes, bytearray)):
        return _decode_html(entry), {}
    if not isinstance(entry, dict):
        raise ValidationError(f"invalid_entry:{kind}:{key}")
    raw_html = None
    for field in ("html", "content", "body"):
        if isinstance(entry.get(field), (str, bytes, bytearray)):
            raw_html = entry.get(field)
            break
    if raw_html is None:
        raise ValidationError(f"missing_html:{kind}:{key}")
    return _decode_html(raw_html), entry


def _normalize_page_entries(
    payload: Dict[str, Any],
    *,
    source_url: str,
) -> List[Dict[str, Any]]:
    raw_pages = payload.get("pages")
    if raw_pages is None and isinstance(payload.get("source_pages"), dict):
        raw_pages = payload.get("source_pages")
    if not isinstance(raw_pages, dict):
        raise ValidationError("invalid_payload:pages")
    entries: List[Dict[str, Any]] = []
    for page_key in PAGE_KEYS:
        if page_key not in raw_pages:
            if page_key == "licences" and "landing" in raw_pages:
                raw_entry = raw_pages.get("landing")
            else:
                raise ValidationError(f"missing_page:{page_key}")
        else:
            raw_entry = raw_pages.get(page_key)
        html_text, meta = _entry_parts(raw_entry, kind="page", key=page_key)
        if not html_text.strip():
            raise ValidationError(f"empty_page:{page_key}")
        raw_url = _clean_text(meta.get("url")) or PAGE_URLS[page_key]
        entry_url = urljoin(source_url, raw_url)
        host = (urlsplit(entry_url).hostname or "").lower().rstrip(".")
        if host not in _OFFICIAL_HOSTS:
            raise ValidationError(f"unexpected_page_host:{page_key}:{host}")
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
            "page_key": page_key,
            "url": entry_url,
            "html": html_text,
            "sha256": _clean_text(meta.get("sha256")) or _sha256_bytes(html_bytes),
            "byte_length": byte_length,
            "content_type": _clean_text(meta.get("content_type")) or None,
            "http_status": http_status,
        })
    return entries


def _extract_dataset_object(
    entry: Any,
    *,
    page_key: str,
) -> Tuple[Dict[str, Any], str, Dict[str, Any]]:
    class_key = {
        "a_plus": "a_plus", "b_plus": "b_plus", "f1_plus": "f1_plus",
    }.get(page_key, page_key)
    metadata = DATASET_CLASSES[class_key]
    dataset_key = metadata["dataset_key"]
    if isinstance(entry, (str, bytes, bytearray)):
        text = _decode_html(entry)
        try:
            obj = json.loads(text)
        except Exception as exc:  # noqa: BLE001
            raise ValidationError(f"invalid_json:{dataset_key}") from exc
        if not isinstance(obj, dict):
            raise ValidationError(f"invalid_dataset:{dataset_key}")
        return obj, text, {}
    if not isinstance(entry, dict):
        raise ValidationError(f"invalid_entry:dataset:{class_key}")
    meta = entry
    value = None
    found_key = None
    for candidate in ("json", "content", "raw", "payload"):
        if candidate in entry and entry.get(candidate) is not None:
            value = entry.get(candidate)
            found_key = candidate
            break
    if found_key is not None:
        if isinstance(value, (bytes, bytearray)):
            text = _decode_html(value)
            try:
                obj = json.loads(text)
            except Exception as exc:  # noqa: BLE001
                raise ValidationError(f"invalid_json:{dataset_key}") from exc
        elif isinstance(value, str):
            text = value
            try:
                obj = json.loads(text)
            except Exception as exc:  # noqa: BLE001
                raise ValidationError(f"invalid_json:{dataset_key}") from exc
        elif isinstance(value, dict):
            obj = value
            text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        else:
            raise ValidationError(f"invalid_dataset:{dataset_key}")
        if not isinstance(obj, dict):
            raise ValidationError(f"invalid_dataset:{dataset_key}")
        return obj, text, meta
    if isinstance(entry.get("data"), list):
        obj = {
            "created": entry.get("created"),
            "data": entry.get("data"),
        }
        text = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return obj, text, meta
    if isinstance(entry.get("rows"), list):
        obj = {
            "created": entry.get("created"),
            "data": entry.get("rows"),
        }
        text = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return obj, text, meta
    raise ValidationError(f"missing_json_data:{dataset_key}")


def _normalize_dataset_entries(
    payload: Dict[str, Any],
    *,
    source_url: str,
    parsed_pages: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    raw_datasets = payload.get("datasets")
    if raw_datasets is None and isinstance(payload.get("downloads"), dict):
        raw_datasets = payload.get("downloads")
    if not isinstance(raw_datasets, dict):
        raise ValidationError("invalid_payload:datasets")
    entries: List[Dict[str, Any]] = []
    for class_key in INCLUDED_LICENCE_CLASSES:
        metadata = DATASET_CLASSES[class_key]
        dataset_key = metadata["dataset_key"]
        raw_entry = raw_datasets.get(class_key)
        if raw_entry is None:
            for alias in (dataset_key, dataset_key.lower()):
                if alias in raw_datasets:
                    raw_entry = raw_datasets.get(alias)
                    break
        if raw_entry is None:
            raise ValidationError(f"missing_document:{class_key}")
        obj, text, meta = _extract_dataset_object(raw_entry, page_key=class_key)
        raw_url = _clean_text(meta.get("url"))
        if not raw_url:
            page_info = parsed_pages.get(metadata["page_key"]) or {}
            raw_url = page_info.get("rows_url") or metadata["rows_url"]
        entry_url = urljoin(source_url, raw_url)
        host = (urlsplit(entry_url).hostname or "").lower().rstrip(".")
        if host not in _OFFICIAL_DATA_HOSTS:
            raise ValidationError(f"unexpected_dataset_host:{class_key}:{host}")
        page_info = parsed_pages.get(metadata["page_key"]) or {}
        page_rows_url = page_info.get("rows_url")
        warnings: List[str] = []
        if page_rows_url and _url_key(page_rows_url) != _url_key(entry_url):
            warnings.append(
                f"dataset_url_mismatch:{class_key}:{entry_url}:{page_rows_url}"
            )
        raw_bytes = text.encode("utf-8")
        byte_length = meta.get("byte_length")
        try:
            byte_length = int(byte_length) if byte_length is not None else len(raw_bytes)
        except (TypeError, ValueError):
            byte_length = len(raw_bytes)
        http_status = meta.get("http_status")
        try:
            http_status = int(http_status) if http_status is not None else None
        except (TypeError, ValueError):
            http_status = None
        entries.append({
            "class_key": class_key,
            "class": metadata,
            "url": entry_url,
            "page_url": _clean_text(meta.get("page_url"))
            or metadata["page_url"],
            "table_url": page_info.get("online_table_url") or metadata["table_url"],
            "object": obj,
            "text": text,
            "sha256": _clean_text(meta.get("sha256")) or _sha256_bytes(raw_bytes),
            "byte_length": byte_length,
            "content_type": _clean_text(meta.get("content_type")) or None,
            "http_status": http_status,
            "warnings": warnings,
        })
    return entries


def _url_key(url: Any) -> str:
    text = _clean_text(url)
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return text.casefold().rstrip("/")
    return (
        parsed.scheme.casefold(),
        parsed.netloc.casefold(),
        parsed.path.rstrip("/"),
        parsed.query,
    )


def _validate_landing_links(page: Dict[str, Any]) -> None:
    paths = {
        urlsplit(anchor["url"]).path.rstrip("/")
        for anchor in page.get("anchors") or []
    }
    for page_key in ("a_plus", "b_plus", "f1_plus"):
        expected_path = urlsplit(PAGE_URLS[page_key]).path.rstrip("/")
        if expected_path not in paths:
            raise ValidationError(f"missing_subpage_link:{page_key}")


def _validate_online_list_page(page: Dict[str, Any], *, page_key: str) -> None:
    dataset_key = DATASET_CLASSES[page_key]["dataset_key"]
    if not page.get("online_table_url") or not page.get("rows_url"):
        raise ValidationError(f"missing_online_list_link:{dataset_key}")
    host = (urlsplit(page["rows_url"]).hostname or "").lower().rstrip(".")
    if host not in _OFFICIAL_DATA_HOSTS:
        raise ValidationError(
            f"unexpected_online_list_host:{dataset_key}:{host}"
        )


# ---------------------------------------------------------------------------
# Source payload parsing
# ---------------------------------------------------------------------------

def parse_belgium_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url = _clean_text(payload.get("source_url")) or BELGIUM_LICENCES_URL
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    page_entries = _normalize_page_entries(payload, source_url=source_url)
    parsed_pages: Dict[str, Dict[str, Any]] = {}
    page_warnings: List[str] = []
    for entry in page_entries:
        page_key = entry["page_key"]
        page = parse_belgium_page_html(
            entry["html"],
            source_url=entry["url"],
            page_key=page_key,
        )
        parsed_pages[page_key] = page
        page_warnings.extend(
            f"page:{page_key}:{warning}" for warning in page.get("warnings") or []
        )
    _validate_landing_links(parsed_pages["licences"])
    for page_key in ("a_plus", "b_plus", "f1_plus"):
        _validate_online_list_page(parsed_pages[page_key], page_key=page_key)
    normalized_datasets = _normalize_dataset_entries(
        payload,
        source_url=source_url,
        parsed_pages=parsed_pages,
    )
    warnings: List[str] = list(page_warnings)
    rows: List[Dict[str, Any]] = []
    dataset_summaries: Dict[str, Dict[str, Any]] = {}
    class_documents: Dict[str, Dict[str, Any]] = {}
    for entry in normalized_datasets:
        class_key = entry["class_key"]
        metadata = entry["class"]
        dataset_warnings = list(entry.get("warnings") or [])
        warnings.extend(dataset_warnings)
        try:
            parsed_dataset = parse_belgium_dataset(
                entry["object"],
                licence_class_key=class_key,
                dataset_url=entry["url"],
                page_url=entry["page_url"],
                warnings=dataset_warnings,
            )
        except ValidationError:
            raise
        warnings.extend(
            warning for warning in parsed_dataset.get("warnings") or []
            if warning not in dataset_warnings
        )
        rows.extend(parsed_dataset["rows"])
        dataset_summaries[class_key] = {
            "licence_class_key": class_key,
            "licence_class": metadata["licence_class"],
            "dataset_key": metadata["dataset_key"],
            "dataset_title": metadata["title"],
            "url": entry["url"],
            "page_url": entry["page_url"],
            "table_url": entry["table_url"],
            "row_count": parsed_dataset["row_count"],
            "created_raw": parsed_dataset.get("created_raw"),
            "created_utc": parsed_dataset.get("created_utc"),
            "data_sha256": parsed_dataset.get("data_sha256"),
            "warnings": parsed_dataset.get("warnings") or [],
        }
        class_documents[class_key] = {
            "kind": "licence_dataset",
            "present": True,
            "licence_class_key": class_key,
            "licence_class": metadata["licence_class"],
            "dataset_key": metadata["dataset_key"],
            "dataset_title": metadata["title"],
            "url": entry["url"],
            "page_url": entry["page_url"],
            "table_url": entry["table_url"],
            "source_created_raw": parsed_dataset.get("created_raw"),
            "source_created_utc": parsed_dataset.get("created_utc"),
            "row_count": parsed_dataset["row_count"],
            "sha256": entry["sha256"],
            "data_sha256": parsed_dataset.get("data_sha256"),
            "byte_length": entry["byte_length"],
            "content_type": entry["content_type"],
            "http_status": entry["http_status"],
            "fields": [
                "dossier_id", "operator_name", "establishment", "website_raw",
                "domains", "decision_date", "expiration_date", "publication_date",
            ],
            "warnings": parsed_dataset.get("warnings") or [],
        }
    page_summaries = []
    pages_bytes = b""
    for entry in page_entries:
        page = parsed_pages[entry["page_key"]]
        pages_bytes += entry["html"].encode("utf-8")
        page_summaries.append({
            "page_key": entry["page_key"],
            "url": entry["url"],
            "title": page.get("title"),
            "heading": page.get("heading"),
            "canonical_url": page.get("canonical_url"),
            "description": page.get("description"),
            "last_update_text": page.get("last_update_text"),
            "online_table_url": page.get("online_table_url"),
            "rows_url": page.get("rows_url"),
            "sha256": entry["sha256"],
            "data_sha256": page.get("data_sha256"),
            "byte_length": entry["byte_length"],
            "content_type": entry["content_type"],
            "http_status": entry["http_status"],
            "warnings": page.get("warnings") or [],
        })
    source_pages_doc = {
        "kind": "source_pages",
        "present": True,
        "url": source_url,
        "page_count": len(page_entries),
        "pages": page_summaries,
        "online_table_urls": {
            key: parsed_pages[key].get("online_table_url")
            for key in ("a_plus", "b_plus", "f1_plus")
        },
        "rows_urls": {
            key: parsed_pages[key].get("rows_url")
            for key in ("a_plus", "b_plus", "f1_plus")
        },
        "sha256": _sha256_bytes(pages_bytes),
        "byte_length": len(pages_bytes),
        "fields": [
            "title", "heading", "canonical_url", "description",
            "last_update_text", "online_table_url", "rows_url",
        ],
        "warnings": sorted(set(page_warnings)),
    }
    documents = {
        "source_pages": source_pages_doc,
        "a_plus": class_documents["a_plus"],
        "b_plus": class_documents["b_plus"],
        "f1_plus": class_documents["f1_plus"],
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "pages": {
            entry["page_key"]: {
                key: value for key, value in entry.items() if key != "html"
            }
            for entry in page_entries
        },
        "datasets": dataset_summaries,
        "rows": rows,
        "documents": documents,
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    source_pages = documents.get("source_pages") or {}
    class_documents = {
        class_key: {
            "present": bool((documents.get(class_key) or {}).get("present")),
            "licence_class": (documents.get(class_key) or {}).get("licence_class"),
            "dataset_key": (documents.get(class_key) or {}).get("dataset_key"),
            "row_count": (documents.get(class_key) or {}).get("row_count"),
        }
        for class_key in INCLUDED_LICENCE_CLASSES
    }
    return {
        "documents": {
            "source_pages": {
                "present": bool(source_pages.get("present")),
                "page_count": source_pages.get("page_count"),
            },
            "datasets": class_documents,
        },
        "scope": {
            "included_licence_classes": list(INCLUDED_LICENCE_CLASSES),
            "included_licence_class_labels": list(INCLUDED_LICENCE_CLASS_LABELS),
            "excluded_licence_classes": list(EXCLUDED_LICENCE_CLASSES),
            "excluded_licence_class_labels": list(EXCLUDED_LICENCE_CLASS_LABELS),
        },
        "licences": sorted(
            (_canonical_licence_row(row) for row in source.get("rows") or []),
            key=lambda item: (
                str(item.get("licence_class_key") or ""),
                str(item.get("dossier_id") or ""),
                str(item.get("establishment") or ""),
                str(item.get("operator_name_normalized") or ""),
            ),
        ),
    }


def compute_belgium_content_hash(source: Dict[str, Any]) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        key: _sha256_json(value) for key, value in bundle.items()
    }
    return _sha256_json(bundle), component_hashes


# ---------------------------------------------------------------------------
# Index construction
# ---------------------------------------------------------------------------

def build_belgium_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    raw_rows = [copy.deepcopy(row) for row in (source.get("rows") or [])]
    if not raw_rows:
        raise ValidationError("empty_table:licences")
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])
    source_url = (
        (documents.get("source_pages") or {}).get("url")
        or source.get("source_url")
        or BELGIUM_LICENCES_URL
    )
    operators_by_id: Dict[str, Dict[str, Any]] = {}
    licences: List[Dict[str, Any]] = []
    licence_domains: List[Dict[str, Any]] = []
    seen_licence_ids: set = set()
    seen_link_ids: set = set()
    for row in raw_rows:
        licence_class_key = str(row.get("licence_class_key") or "")
        if licence_class_key not in INCLUDED_LICENCE_CLASSES:
            raise ValidationError(
                f"excluded_licence_class:{row.get('dataset_key')}:{licence_class_key}"
            )
        operator_name = _clean_text(row.get("operator_name"))
        normalized_name = (
            _clean_text(row.get("operator_name_normalized"))
            or _normalize_party_name(operator_name)
        )
        dossier_id = _clean_text(row.get("dossier_id"))
        if not operator_name or not normalized_name:
            raise ValidationError(
                f"empty_identifier:licences:operator_name:{row.get('source_row_index')}"
            )
        if not dossier_id:
            raise ValidationError(
                f"empty_identifier:licences:dossier_id:{row.get('source_row_index')}"
            )
        operator_id = _stable_id("be-operator", normalized_name)
        operator = operators_by_id.get(operator_id)
        if operator is None:
            operator = {
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": normalized_name,
                "operator_name_variants": {operator_name},
                "licence_ids": set(),
                "licence_numbers": set(),
                "licence_class_keys": set(),
                "licence_classes": set(),
                "domain_names": set(),
                "establishments": set(),
                "review_required": False,
                "review_reasons": set(),
            }
            operators_by_id[operator_id] = operator
        else:
            operator["operator_name_variants"].add(operator_name)
        licence_id = _stable_id(
            "be-licence",
            f"{licence_class_key}|{dossier_id}",
        )
        if licence_id in seen_licence_ids:
            raise ValidationError(
                f"duplicate_identifier:licences:{licence_class_key}:{dossier_id}"
            )
        seen_licence_ids.add(licence_id)
        metadata = DATASET_CLASSES[licence_class_key]
        domains: List[Dict[str, Any]] = []
        for item in row.get("domains") or []:
            if not isinstance(item, dict):
                raise ValidationError(
                    f"invalid_domain:licences:{dossier_id}"
                )
            host = _clean_text(item.get("host")).lower().rstrip(".")
            domain = _clean_text(item.get("domain")).lower().rstrip(".")
            if not host or not domain:
                warnings.append(
                    f"invalid_domain:{licence_class_key}:{dossier_id}"
                )
                continue
            expected = host[4:] if host.startswith("www.") else host
            if expected != domain:
                raise ValidationError(
                    f"domain_mismatch:licences:{dossier_id}:{host}:{domain}"
                )
            path = _clean_text(item.get("path"))
            if path and not path.startswith("/"):
                path = "/" + path
            query = _clean_text(item.get("query"))
            link_id = _stable_id(
                "be-licence-domain",
                "|".join([licence_id, host, path, query]),
            )
            if link_id in seen_link_ids:
                raise ValidationError(
                    f"duplicate_identifier:licence_domains:{dossier_id}:{host}{path}"
                )
            seen_link_ids.add(link_id)
            domain_item = {
                "link_id": link_id,
                "licence_id": licence_id,
                "licence_class_key": licence_class_key,
                "licence_class": metadata["licence_class"],
                "dataset_key": metadata["dataset_key"],
                "dossier_id": dossier_id,
                "licence_number": dossier_id,
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": normalized_name,
                "raw_url": _clean_text(item.get("raw")),
                "url": _clean_text(item.get("url")),
                "scheme": _clean_text(item.get("scheme")).lower() or "https",
                "host": host,
                "domain": domain,
                "path": path,
                "query": query,
                "source_url": _clean_text(row.get("source_url")) or metadata["rows_url"],
                "source_page_url": (
                    _clean_text(row.get("source_page_url")) or metadata["page_url"]
                ),
                "source_row_index": row.get("source_row_index"),
            }
            domains.append(domain_item)
            licence_domains.append(domain_item)
            operator["domain_names"].add(domain)
        domain_names = sorted({item["domain"] for item in domains})
        review_reasons = sorted(set(row.get("review_reasons") or []))
        row_warnings = sorted(set(row.get("warnings") or []))
        licence = {
            "licence_id": licence_id,
            "licence_class_key": licence_class_key,
            "licence_class": metadata["licence_class"],
            "dataset_key": metadata["dataset_key"],
            "dataset_title": metadata["title"],
            "dossier_id": dossier_id,
            "licence_identifier": dossier_id,
            "licence_number": dossier_id,
            "operator_id": operator_id,
            "operator_name": operator_name,
            "operator_name_normalized": normalized_name,
            "establishment": row.get("establishment"),
            "establishment_normalized": row.get("establishment_normalized"),
            "decision_date_raw": row.get("decision_date_raw"),
            "decision_date": row.get("decision_date"),
            "expiration_date_raw": row.get("expiration_date_raw"),
            "expiration_date": row.get("expiration_date"),
            "publication_date_raw": row.get("publication_date_raw"),
            "publication_date": row.get("publication_date"),
            "website_raw": row.get("website_raw"),
            "website_status": row.get("website_status") or (
                "parsed_domains" if domains else "not_published"
            ),
            "domains": domains,
            "domain_names": domain_names,
            "status": row.get("status") or "listed_as_active",
            "status_text": row.get("status_text")
            or "Published in official active licence list",
            "source_url": _clean_text(row.get("source_url")) or metadata["rows_url"],
            "source_page_url": (
                _clean_text(row.get("source_page_url")) or metadata["page_url"]
            ),
            "source_row_index": row.get("source_row_index"),
            "review_required": bool(review_reasons or row.get("review_required")),
            "review_reasons": review_reasons,
            "warnings": row_warnings,
            "raw_fields": dict(row.get("raw_fields") or {}),
        }
        licences.append(licence)
        operator["licence_ids"].add(licence_id)
        operator["licence_numbers"].add(dossier_id)
        operator["licence_class_keys"].add(licence_class_key)
        operator["licence_classes"].add(metadata["licence_class"])
        if licence.get("establishment"):
            operator["establishments"].add(str(licence["establishment"]))
        if licence["review_required"]:
            operator["review_required"] = True
            operator["review_reasons"].update(review_reasons)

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
                str(item.get("licence_class") or ""),
                str(item.get("dossier_id") or ""),
            ),
        )
        operator["operator_name_variants"] = sorted(operator["operator_name_variants"])
        operator["licence_ids"] = sorted(operator["licence_ids"])
        operator["licence_numbers"] = sorted(operator["licence_numbers"])
        operator["licence_class_keys"] = sorted(operator["licence_class_keys"])
        operator["licence_classes"] = sorted(operator["licence_classes"])
        operator["domain_names"] = sorted(operator["domain_names"])
        operator["domains"] = list(operator["domain_names"])
        operator["establishments"] = sorted(operator["establishments"])
        operator["review_reasons"] = sorted(operator["review_reasons"])
        operator["licence_count"] = len(operator_licences)
        operator["licences"] = operator_licences
        operators.append(operator)

    licences_sorted = sorted(
        licences,
        key=lambda item: (
            str(item.get("operator_name") or "").casefold(),
            str(item.get("licence_class") or ""),
            str(item.get("dossier_id") or ""),
        ),
    )
    licence_domains_sorted = sorted(
        licence_domains,
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("operator_name") or ""),
            str(item.get("dossier_id") or ""),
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
                "dossier_ids": set(),
                "operator_ids": set(),
                "operator_names": set(),
                "licence_classes": set(),
                "link_ids": set(),
                "raw_urls": set(),
            }
            domain_aggregates[domain] = aggregate
        aggregate["hosts"].add(link["host"])
        aggregate["licence_ids"].add(link["licence_id"])
        aggregate["dossier_ids"].add(link["dossier_id"])
        aggregate["operator_ids"].add(link["operator_id"])
        aggregate["operator_names"].add(link["operator_name"])
        aggregate["licence_classes"].add(link["licence_class"])
        aggregate["link_ids"].add(link["link_id"])
        aggregate["raw_urls"].add(link["raw_url"])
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
            "dossier_ids": sorted(filter(None, aggregate["dossier_ids"])),
            "operator_ids": operator_ids,
            "operator_names": sorted(filter(None, aggregate["operator_names"])),
            "licence_classes": sorted(filter(None, aggregate["licence_classes"])),
            "link_ids": link_ids,
            "raw_urls": sorted(filter(None, aggregate["raw_urls"])),
            "licence_count": len(licence_ids),
            "operator_count": len(operator_ids),
            "link_count": len(link_ids),
            "is_multi_operator": len(operator_ids) > 1,
            "is_multi_licence": len(licence_ids) > 1,
        })

    class_counts = Counter(
        licence["licence_class_key"] for licence in licences
    )
    multi_licence_operators = sum(
        1 for operator in operators if operator["licence_count"] > 1
    )
    multi_class_operators = sum(
        1 for operator in operators if len(operator["licence_classes"]) > 1
    )
    counts = {
        "source_pages": int(
            (documents.get("source_pages") or {}).get("page_count") or len(PAGE_KEYS)
        ),
        "datasets": len(INCLUDED_LICENCE_CLASSES),
        "a_plus_licences": class_counts.get("a_plus", 0),
        "b_plus_licences": class_counts.get("b_plus", 0),
        "f1_plus_licences": class_counts.get("f1_plus", 0),
        "licences": len(licences),
        "operators": len(operators),
        "licence_domains": len(licence_domains_sorted),
        "unique_domains": len(domains),
        "operators_with_multiple_licences": multi_licence_operators,
        "operators_with_multiple_classes": multi_class_operators,
        "domains_with_multiple_operators": sum(
            1 for item in domains if item["is_multi_operator"]
        ),
        "domains_with_multiple_licences": sum(
            1 for item in domains if item["is_multi_licence"]
        ),
        "licences_with_multiple_domains": sum(
            1 for item in licences if len(item.get("domains") or []) > 1
        ),
        "licences_without_domain": sum(
            1 for item in licences if not item.get("domains")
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
        "scope": "online_licence_lists",
        "included_licence_classes": list(INCLUDED_LICENCE_CLASSES),
        "included_licence_class_labels": list(INCLUDED_LICENCE_CLASS_LABELS),
        "excluded_licence_classes": list(EXCLUDED_LICENCE_CLASSES),
        "excluded_licence_class_labels": list(EXCLUDED_LICENCE_CLASS_LABELS),
        "rule": (
            "Include only the official online A+, B+ and F1+ active licence "
            "lists. Exclude offline/land-based A, B, C, D, E, F1 and F2 lists."
        ),
        "source_url": source_url,
        "dataset_keys": [
            DATASET_CLASSES[key]["dataset_key"]
            for key in INCLUDED_LICENCE_CLASSES
        ],
    }
    tables = {
        "source_pages": {
            "present": bool((documents.get("source_pages") or {}).get("present", True)),
            "url": (documents.get("source_pages") or {}).get("url") or source_url,
            "page_count": (documents.get("source_pages") or {}).get("page_count"),
            "sha256": (documents.get("source_pages") or {}).get("sha256"),
            "byte_length": (documents.get("source_pages") or {}).get("byte_length"),
            "fields": [
                "title", "heading", "canonical_url", "description",
                "last_update_text", "online_table_url", "rows_url",
            ],
        },
    }
    for class_key in INCLUDED_LICENCE_CLASSES:
        doc = documents.get(class_key) or {}
        tables[class_key] = {
            "present": bool(doc.get("present", True)),
            "licence_class": DATASET_CLASSES[class_key]["licence_class"],
            "dataset_key": DATASET_CLASSES[class_key]["dataset_key"],
            "url": doc.get("url") or DATASET_CLASSES[class_key]["rows_url"],
            "page_url": doc.get("page_url") or DATASET_CLASSES[class_key]["page_url"],
            "row_count": doc.get("row_count"),
            "source_created_raw": doc.get("source_created_raw"),
            "source_created_utc": doc.get("source_created_utc"),
            "sha256": doc.get("sha256"),
            "data_sha256": doc.get("data_sha256"),
            "byte_length": doc.get("byte_length"),
            "fields": [
                "dossier_id", "operator_name", "establishment",
                "website_raw", "domains", "decision_date",
                "expiration_date", "publication_date",
            ],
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
            "licence_classes": {
                key: class_counts.get(key, 0)
                for key in INCLUDED_LICENCE_CLASSES
            },
        },
        "notes": [
            "Only the official online A+ (APLUS), B+ (BPLUS) and F1+ (FAPLUS) active licence lists are included; offline/land-based A, B, C, D, E, F1 and F2 lists are excluded.",
            "The official Gaming Commission pages are read to verify the A+, B+ and F1+ online list links before the data host rows.json documents are collected.",
            "Each row's published Dossier ID is preserved as the licence identifier; individual licence numbers beyond the dossier ID are not published by these lists.",
            "Comma-separated website values are split into individual domain links while keeping the raw website field; missing or invalid website values are warned about and sent to review rather than guessed.",
            "Decision, publication and expiration dates are preserved as raw timestamps and ISO dates. The source lists are labelled active by the authority; status is recorded as listed_as_active.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; dataset regeneration timestamps and page cosmetics do not create duplicates.",
        ],
        "tables": tables,
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "operators": operators,
        "licences": licences_sorted,
        "licence_domains": licence_domains_sorted,
        "domains": domains,
    }


def parse_belgium_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_belgium_index(parse_belgium_source_payload(payload, now=now))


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
        str(item.get("licence_class_key") or "") for item in licences
    )
    return {
        "a_plus_licences": class_counts.get("a_plus", 0),
        "b_plus_licences": class_counts.get("b_plus", 0),
        "f1_plus_licences": class_counts.get("f1_plus", 0),
        "licences": len(licences),
        "operators": len(operators),
        "licence_domains": len(links),
        "unique_domains": len(domains),
        "operators_with_multiple_licences": sum(
            1 for item in operators if int(item.get("licence_count") or 0) > 1
        ),
        "operators_with_multiple_classes": sum(
            1 for item in operators if len(item.get("licence_classes") or []) > 1
        ),
        "domains_with_multiple_operators": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "domains_with_multiple_licences": sum(
            1 for item in domains if item.get("is_multi_licence")
        ),
        "licences_with_multiple_domains": sum(
            1 for item in licences if len(item.get("domains") or []) > 1
        ),
        "licences_without_domain": sum(
            1 for item in licences if not item.get("domains")
        ),
        "licences_with_review_required": sum(
            1 for item in licences if item.get("review_required")
        ),
        "operators_with_review_required": sum(
            1 for item in operators if item.get("review_required")
        ),
    }


def validate_belgium_register(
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
    if list(filter_meta.get("included_licence_classes") or []) != list(
        INCLUDED_LICENCE_CLASSES
    ):
        raise ValidationError("invalid_filter_included_classes")
    if list(filter_meta.get("included_licence_class_labels") or []) != list(
        INCLUDED_LICENCE_CLASS_LABELS
    ):
        raise ValidationError("invalid_filter_included_labels")
    if list(filter_meta.get("excluded_licence_classes") or []) != list(
        EXCLUDED_LICENCE_CLASSES
    ):
        raise ValidationError("invalid_filter_excluded_classes")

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
    dossier_keys: set = set()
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
        licence_class_key = str(licence.get("licence_class_key") or "")
        if licence_class_key not in INCLUDED_LICENCE_CLASSES:
            raise ValidationError(
                f"unexpected_licence_class:licences:{licence_id}:{licence_class_key}"
            )
        dossier_id = str(licence.get("dossier_id") or "").strip()
        if not dossier_id:
            raise ValidationError(f"empty_identifier:licences:dossier_id:{licence_id}")
        if (licence_class_key, dossier_id) in dossier_keys:
            raise ValidationError(
                f"duplicate_identifier:licences:dossier:{licence_class_key}:{dossier_id}"
            )
        dossier_keys.add((licence_class_key, dossier_id))
        if licence.get("status") != "listed_as_active":
            raise ValidationError(f"unexpected_status:licences:{licence_id}")
        for date_key in (
            "decision_date", "expiration_date", "publication_date",
        ):
            value = licence.get(date_key)
            if value is not None and not _is_iso_date(value):
                raise ValidationError(
                    f"invalid_date:licences:{licence_id}:{date_key}"
                )
        for domain in licence.get("domains") or []:
            if not isinstance(domain, dict):
                raise ValidationError(f"invalid_domain:licences:{licence_id}")
            link_id = str(domain.get("link_id") or "").strip()
            if not link_id:
                raise ValidationError(f"empty_identifier:licence_domains:{licence_id}")
            if link_id in link_map:
                raise ValidationError(
                    f"duplicate_identifier:licence_domains:{link_id}"
                )
            host = str(domain.get("host") or "").strip().lower()
            match_domain = str(domain.get("domain") or "").strip().lower()
            expected = host[4:] if host.startswith("www.") else host
            if not host or not match_domain or expected != match_domain:
                raise ValidationError(
                    f"domain_mismatch:licences:{licence_id}:{host}:{match_domain}"
                )
            if str(domain.get("licence_id") or "") != licence_id:
                raise ValidationError(
                    f"licence_id_mismatch:licence_domains:{link_id}"
                )
            link_map[link_id] = domain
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
        if sorted(
            licence.get("dossier_id")
            for licence in licence_map.values()
            if licence.get("operator_id") == operator["operator_id"]
        ) != sorted(operator.get("licence_numbers") or []):
            raise ValidationError(
                f"licence_number_mismatch:operators:{operator['operator_id']}"
            )
        operator_classes = sorted({
            str(licence.get("licence_class") or "")
            for licence in licence_map.values()
            if licence.get("operator_id") == operator["operator_id"]
        })
        if operator_classes != sorted(operator.get("licence_classes") or []):
            raise ValidationError(
                f"licence_classes_mismatch:operators:{operator['operator_id']}"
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
            for item in licence.get("domains") or []
            if isinstance(item, dict)
        }:
            raise ValidationError(
                f"domain_link_mismatch:licence_domains:{licence_id}"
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
        licence_ids = list(domain_row.get("licence_ids") or [])
        link_ids_row = list(domain_row.get("link_ids") or [])
        operator_ids = list(domain_row.get("operator_ids") or [])
        if int(domain_row.get("licence_count") or 0) != len(licence_ids):
            raise ValidationError(f"licence_count_mismatch:domains:{domain}")
        if int(domain_row.get("link_count") or 0) != len(link_ids_row):
            raise ValidationError(f"link_count_mismatch:domains:{domain}")
        if int(domain_row.get("operator_count") or 0) != len(operator_ids):
            raise ValidationError(f"operator_count_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_operator")) != (len(operator_ids) > 1):
            raise ValidationError(f"multi_operator_flag_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_licence")) != (len(licence_ids) > 1):
            raise ValidationError(f"multi_licence_flag_mismatch:domains:{domain}")
        for licence_id in licence_ids:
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
    flattened_domains = {
        str(link.get("domain") or "") for link in link_map.values()
    }
    if flattened_domains != domain_names:
        raise ValidationError(
            f"missing_domain_aggregate:{sorted(flattened_domains ^ domain_names)[0]}"
        )

    derived = _derive_counts_from_index(index)
    for key, value in derived.items():
        if int(counts.get(key) or 0) != value:
            raise ValidationError(f"count_mismatch:{key}")
    for class_key in INCLUDED_LICENCE_CLASSES:
        table = tables.get(class_key) or {}
        if table.get("row_count") is not None and int(table["row_count"]) != derived[
            f"{class_key}_licences"
        ]:
            raise ValidationError(f"row_count_mismatch:{class_key}")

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
    return {
        "licence_id": licence.get("licence_id"),
        "licence_class_key": licence.get("licence_class_key"),
        "licence_class": licence.get("licence_class"),
        "dossier_id": licence.get("dossier_id"),
        "operator_id": licence.get("operator_id"),
        "operator_name": licence.get("operator_name"),
        "establishment": licence.get("establishment"),
        "decision_date": licence.get("decision_date"),
        "expiration_date": licence.get("expiration_date"),
        "publication_date": licence.get("publication_date"),
        "domains": sorted(
            (
                str(item.get("domain") or ""),
                str(item.get("host") or ""),
                str(item.get("path") or ""),
                str(item.get("query") or ""),
            )
            for item in licence.get("domains") or []
        ),
        "status": licence.get("status"),
        "review_reasons": sorted(licence.get("review_reasons") or []),
    }


def compute_belgium_changes(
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
    date_changes: List[Dict[str, Any]] = []
    domain_changes: List[Dict[str, Any]] = []
    establishment_changes: List[Dict[str, Any]] = []
    for licence_id in sorted(set(prev_licences) & set(new_licences)):
        before, after = prev_licences[licence_id], new_licences[licence_id]
        if (
            before["decision_date"] != after["decision_date"]
            or before["expiration_date"] != after["expiration_date"]
            or before["publication_date"] != after["publication_date"]
        ):
            date_changes.append({
                "licence_id": licence_id,
                "operator_name": after["operator_name"],
                "dossier_id": after["dossier_id"],
                "from": {
                    "decision_date": before["decision_date"],
                    "expiration_date": before["expiration_date"],
                    "publication_date": before["publication_date"],
                },
                "to": {
                    "decision_date": after["decision_date"],
                    "expiration_date": after["expiration_date"],
                    "publication_date": after["publication_date"],
                },
            })
        if before["domains"] != after["domains"]:
            domain_changes.append({
                "licence_id": licence_id,
                "operator_name": after["operator_name"],
                "dossier_id": after["dossier_id"],
                "from": [list(item) for item in before["domains"]],
                "to": [list(item) for item in after["domains"]],
            })
        if before["establishment"] != after["establishment"]:
            establishment_changes.append({
                "licence_id": licence_id,
                "operator_name": after["operator_name"],
                "dossier_id": after["dossier_id"],
                "from": before["establishment"],
                "to": after["establishment"],
            })
    added_licences = [
        new_licences[key]
        for key in sorted(set(new_licences) - set(prev_licences))
    ]
    removed_licences = [
        prev_licences[key]
        for key in sorted(set(prev_licences) - set(new_licences))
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
            "licence_ids": sorted(item.get("licence_ids") or []),
            "operator_ids": sorted(item.get("operator_ids") or []),
            "licence_count": int(item.get("licence_count") or 0),
            "operator_count": int(item.get("operator_count") or 0),
        }
        for item in previous.get("domains") or []
        if item.get("domain")
    }
    new_domains = {
        str(item.get("domain") or ""): {
            "licence_ids": sorted(item.get("licence_ids") or []),
            "operator_ids": sorted(item.get("operator_ids") or []),
            "licence_count": int(item.get("licence_count") or 0),
            "operator_count": int(item.get("operator_count") or 0),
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
        "licence_date_changes": date_changes[:100],
        "licence_date_change_count": len(date_changes),
        "licence_domain_changes": domain_changes[:100],
        "licence_domain_change_count": len(domain_changes),
        "licence_establishment_changes": establishment_changes[:100],
        "licence_establishment_change_count": len(establishment_changes),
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

def render_belgium_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    filter_meta = index.get("filter") or {}
    lines: List[str] = [
        "Belgian Gaming Commission — Online Licence Lists (A+, B+, F1+)",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', BELGIUM_LICENCES_URL)}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "Scope: " + ", ".join(
            f"{key}={value}" for key, value in sorted(filter_meta.items())
            if not isinstance(value, (dict, list))
        ),
        "",
        "OPERATORS AND LICENCES",
        "",
    ]
    for operator in index.get("operators") or []:
        lines.append(
            f"{operator.get('operator_id', '')} | {operator.get('operator_name', '')} | "
            f"licences={operator.get('licence_count', 0)} | "
            f"classes={','.join(operator.get('licence_classes') or [])} | "
            f"domains={','.join(operator.get('domain_names') or []) or '-'} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        for licence in operator.get("licences") or []:
            lines.append(
                f"  Licence {licence.get('licence_class', '')} "
                f"dossier={licence.get('dossier_id', '')} "
                f"[{licence.get('licence_id', '')}] | "
                f"establishment={licence.get('establishment') or '-'} | "
                f"status={licence.get('status_text', '')} | "
                f"decision={licence.get('decision_date') or '?'} | "
                f"expiration={licence.get('expiration_date') or '?'} | "
                f"publication={licence.get('publication_date') or '?'}"
            )
            lines.append(
                f"    Website field: {licence.get('website_raw') or '-'} "
                f"[status={licence.get('website_status', '')}]"
            )
            for domain in licence.get("domains") or []:
                lines.append(
                    f"    Domain: {domain.get('raw_url', '')} "
                    f"[host={domain.get('host', '')} domain={domain.get('domain', '')} "
                    f"path={domain.get('path', '')} query={domain.get('query', '')} "
                    f"link={domain.get('link_id', '')}]"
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
            f"classes={','.join(domain.get('licence_classes') or [])} | "
            f"multi_operator={str(bool(domain.get('is_multi_operator'))).lower()} | "
            f"multi_licence={str(bool(domain.get('is_multi_licence'))).lower()} | "
            f"operator_names={'; '.join(domain.get('operator_names') or [])}"
        )
    lines.append("")

    lines.extend(["SCOPE FILTER SUMMARY", ""])
    lines.append(
        "Included classes: " + ", ".join(filter_meta.get("included_licence_class_labels") or [])
    )
    lines.append(
        "Excluded classes: " + ", ".join(filter_meta.get("excluded_licence_class_labels") or [])
    )
    lines.append(
        "Datasets: " + ", ".join(filter_meta.get("dataset_keys") or [])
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
        "Accept": (
            "text/html,application/xhtml+xml,application/json,"
            "text/plain,*/*;q=0.8"
        ),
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
    expect: str = "html",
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
                f"belgium {label}: rate limited, retrying in {delay:.1f}s",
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
        text = payload.decode("utf-8", errors="replace")
        lowered = text.casefold()
        if any(marker in lowered for marker in _CHALLENGE_MARKERS):
            raise SourceUnavailable(f"challenge_detected:{label}")
        if not text.strip():
            raise SourceUnavailable(f"empty_response:{label}")
        if expect == "json":
            if "html" in content_type or lowered.lstrip().startswith(("<!doctype", "<html")):
                raise SourceUnavailable(f"unexpected_response:{label}")
            try:
                json.loads(text)
            except Exception as exc:  # noqa: BLE001
                raise SourceUnavailable(f"invalid_json:{label}") from exc
        else:
            if content_type and "html" not in content_type and "xhtml" not in content_type:
                raise SourceUnavailable(f"unexpected_content_type:{label}")
        return payload, headers, status
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_belgium_payload(
    *,
    source_url: str = BELGIUM_LICENCES_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch the licence pages and the three official online rows.json files."""
    retrieved_at = _iso(_now_utc())
    requests_meta: List[Dict[str, Any]] = []
    pages: Dict[str, Dict[str, Any]] = {}
    parsed_pages: Dict[str, Dict[str, Any]] = {}

    def fetch_page(
        page_key: str,
        url: str,
        *,
        delay_before: bool,
    ) -> Dict[str, Any]:
        if delay_before and request_delay > 0:
            time.sleep(request_delay)
        payload, headers, status = _fetch_bytes_with_retries(
            url,
            timeout=timeout,
            max_retries=max_retries,
            expect="html",
            label=f"page:{page_key}",
        )
        html_text = payload.decode("utf-8", errors="replace")
        try:
            parsed = parse_belgium_page_html(
                html_text, source_url=url, page_key=page_key
            )
        except ValidationError as exc:
            raise SourceUnavailable(f"invalid_page:{page_key}:{exc}") from exc
        sha = _sha256_bytes(payload)
        pages[page_key] = {
            "page_key": page_key,
            "url": url,
            "html": html_text,
            "sha256": sha,
            "byte_length": len(payload),
            "content_type": headers.get("content-type"),
            "http_status": status,
        }
        parsed_pages[page_key] = parsed
        requests_meta.append({
            "kind": "source_page",
            "page_key": page_key,
            "url": url,
            "status": "ok",
            "http_status": status,
            "sha256": sha,
            "byte_length": len(payload),
        })
        return parsed

    landing = fetch_page("licences", source_url, delay_before=False)
    try:
        _validate_landing_links(landing)
    except ValidationError as exc:
        raise SourceUnavailable(str(exc)) from exc
    for page_key in ("a_plus", "b_plus", "f1_plus"):
        page = fetch_page(page_key, PAGE_URLS[page_key], delay_before=True)
        try:
            _validate_online_list_page(page, page_key=page_key)
        except ValidationError as exc:
            raise SourceUnavailable(str(exc)) from exc
    datasets: Dict[str, Dict[str, Any]] = {}
    for class_key in INCLUDED_LICENCE_CLASSES:
        metadata = DATASET_CLASSES[class_key]
        page = parsed_pages[metadata["page_key"]]
        rows_url = page["rows_url"]
        if request_delay > 0:
            time.sleep(request_delay)
        payload, headers, status = _fetch_bytes_with_retries(
            rows_url,
            timeout=timeout,
            max_retries=max_retries,
            expect="json",
            label=f"dataset:{class_key}",
        )
        json_text = payload.decode("utf-8", errors="replace")
        try:
            parse_belgium_dataset(
                json_text,
                licence_class_key=class_key,
                dataset_url=rows_url,
                page_url=metadata["page_url"],
            )
        except ValidationError as exc:
            raise SourceUnavailable(
                f"invalid_dataset:{class_key}:{exc}"
            ) from exc
        sha = _sha256_bytes(payload)
        datasets[class_key] = {
            "url": rows_url,
            "page_url": metadata["page_url"],
            "table_url": page["online_table_url"],
            "content": json_text,
            "sha256": sha,
            "byte_length": len(payload),
            "content_type": headers.get("content-type"),
            "http_status": status,
        }
        requests_meta.append({
            "kind": "licence_dataset",
            "licence_class_key": class_key,
            "url": rows_url,
            "status": "ok",
            "http_status": status,
            "sha256": sha,
            "byte_length": len(payload),
        })
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "pages": pages,
        "datasets": datasets,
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


def _raw_page_items(raw_payload: Any) -> List[Tuple[str, str, str]]:
    if not isinstance(raw_payload, dict):
        return []
    source_url = _clean_text(raw_payload.get("source_url")) or BELGIUM_LICENCES_URL
    try:
        entries = _normalize_page_entries(raw_payload, source_url=source_url)
    except ValidationError:
        return []
    return [
        (str(entry["page_key"]), str(entry["url"]), str(entry["html"]))
        for entry in entries
    ]


def _raw_dataset_items(raw_payload: Any) -> List[Tuple[str, str, str]]:
    if not isinstance(raw_payload, dict):
        return []
    raw_datasets = raw_payload.get("datasets")
    if not isinstance(raw_datasets, dict):
        return []
    items: List[Tuple[str, str, str]] = []
    for class_key in INCLUDED_LICENCE_CLASSES:
        metadata = DATASET_CLASSES[class_key]
        dataset_key = metadata["dataset_key"]
        raw_entry = raw_datasets.get(class_key)
        if raw_entry is None:
            raw_entry = raw_datasets.get(dataset_key)
        if raw_entry is None:
            continue
        try:
            _, text, meta = _extract_dataset_object(raw_entry, page_key=class_key)
        except ValidationError:
            continue
        url = _clean_text(meta.get("url")) or metadata["rows_url"]
        items.append((class_key, url, text))
    return items


def _write_raw_artifacts(staging_dir: Path, raw_payload: Dict[str, Any]) -> None:
    raw_dir = staging_dir / "raw"
    pages_dir = raw_dir / "pages"
    datasets_dir = raw_dir / "datasets"
    pages_dir.mkdir(parents=True, exist_ok=True)
    datasets_dir.mkdir(parents=True, exist_ok=True)
    pages_meta: Dict[str, Any] = {}
    for page_key, url, html_text in _raw_page_items(raw_payload):
        filename = f"{page_key}.html"
        (pages_dir / filename).write_text(html_text, encoding="utf-8")
        pages_meta[page_key] = {
            "page_key": page_key,
            "url": url,
            "file": f"pages/{filename}",
        }
    _atomic_write_json(raw_dir / "pages.json", pages_meta)
    datasets_meta: Dict[str, Any] = {}
    for class_key, url, json_text in _raw_dataset_items(raw_payload):
        filename = f"{class_key}.json"
        (datasets_dir / filename).write_text(json_text, encoding="utf-8")
        datasets_meta[class_key] = {
            "licence_class_key": class_key,
            "url": url,
            "file": f"datasets/{filename}",
        }
    _atomic_write_json(raw_dir / "datasets.json", datasets_meta)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_belgium_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = BELGIUM_LICENCES_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a Belgium online licence snapshot."""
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
            raw_payload = fetch_belgium_payload(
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
        source = parse_belgium_source_payload(raw_payload, now=retrieved_dt)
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

    content_hash, component_hashes = compute_belgium_content_hash(source)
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
        index = build_belgium_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_belgium_register(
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
    changes = compute_belgium_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/belgium_register.json"
    txt_rel = f"{snapshot_ref}/belgium_register.txt"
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
            *[
                meta.get("page_url")
                for meta in source_documents.values()
                if isinstance(meta, dict) and meta.get("page_url")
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
        _atomic_write_json(staging_dir / "belgium_register.json", index)
        _atomic_write_text(
            staging_dir / "belgium_register.txt",
            render_belgium_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "belgium_register.json")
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
        staged_text = (staging_dir / "belgium_register.txt").read_text(encoding="utf-8")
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
            "Scrape the Belgian Gaming Commission online A+, B+ and F1+ "
            "licence lists into dated local snapshots."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/belgium)",
    )
    parser.add_argument("--source-url", default=BELGIUM_LICENCES_URL)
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
        help="Store downloaded licence pages and dataset JSON inside the snapshot",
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
        summary = refresh_belgium_register(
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
