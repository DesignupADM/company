"""Georgia Revenue Service gambling-business permit register flow.

Follows ``igaming-licence-sources.md`` for the Georgia direction:

* Read the official Revenue Service page ``https://www.rs.ge/GamblingBusiness``
  and call its server-side jsGrid endpoint with the page's anti-forgery token
  and session cookies.
* Preserve each included permit row with company ID (SAIDENT_NO), holder name,
  legal form, permit class (raw Georgian name and mapped English class),
  permit number, term start/end dates and address.
* Filter out promotional-draw permits explicitly and exclude unrecognised
  permit classes as unrelated permits. Included classes cover the domestic
  gambling-business permit register (games supply, casino, betting shop /
  totalizator, slot-machine hall, lotto, bingo, gambling club and the three
  systemic-electronic casino / slot / totalizator classes).
* No domains are published by this register and none are inferred from company
  names. The index retains explicit empty website/domain lists.
* Stage and validate every run before publishing; keep run ID, original URL,
  UTC retrieval time, content hashes, parser version and snapshot reference in
  a manifest. Repeated identical canonical reads update observation time
  without creating duplicate snapshots, and failures leave the previous
  published snapshot intact.

Outputs under ``data/regulatory/georgia/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/georgia_register.json``
    Full operator/permit index.
``snapshots/<snapshot_id>/georgia_register.txt``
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
import http.cookiejar
import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

INDEX_SCHEMA = "georgia_register/1"
MANIFEST_SCHEMA = "georgia_refresh_manifest/1"
PARSER_VERSION = "georgia_register_parser/1"
SOURCE_ID = "georgia_revenue_service"
SOURCE_CODE = "GE"
SOURCE_NAME = "Revenue Service of Georgia (Gambling Business Permits Registry)"
JURISDICTION = "Georgia"

GEORGIA_REGISTER_URL = "https://www.rs.ge/GamblingBusiness"
GEORGIA_SOURCE_URL = GEORGIA_REGISTER_URL
GEORGIA_API_PATH = "/RsGe.Module/GamblingBusiness/GrdGamblingPermission"
GEORGIA_API_ENDPOINT = "https://www.rs.ge" + GEORGIA_API_PATH
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/georgia")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0

API_FIELDS = (
    "SAIDENT_NO",
    "GAMB_NAME",
    "PERMISSION_NAME",
    "PERMISSION_NUMBER",
    "PERM_START_DATE",
    "PERM_END_DATE",
    "ADDRESS",
)
REQUIRED_API_FIELDS = API_FIELDS

DOCUMENT_KINDS = ("register_page", "permit_api")
REQUIRED_DOCUMENT_KINDS = DOCUMENT_KINDS

_OFFICIAL_HOSTS = {
    "rs.ge",
    "www.rs.ge",
}
_CHALLENGE_MARKERS = (
    "just a moment...",
    "enable javascript and cookies",
    "_cf_chl_opt",
    "attention required! | cloudflare",
    "checking your browser",
)

_PERMIT_CLASS_META: Dict[str, Dict[str, Any]] = {
    "აზარტული ან/და მომგებიანი თამაშების მიწოდების ნებართვის მიღების შესახებ": {
        "key": "gambling_games_supply",
        "english": "Supply of gambling and/or winning games",
        "scope": "b2b_supply",
        "category": "gaming_supply",
        "prefix": "19-02",
        "included": True,
        "exclusion_reason": None,
    },
    "წამახალისებელი გათამაშების მოწყობა": {
        "key": "promotional_draws",
        "english": "Organising promotional draws",
        "scope": "promotional_draw",
        "category": "promotional_draw",
        "prefix": "19-03",
        "included": False,
        "exclusion_reason": "promotional_draws",
    },
    "სამორინეს მოწყობა": {
        "key": "casino",
        "english": "Casino",
        "scope": "land_based",
        "category": "casino",
        "prefix": "19-04",
        "included": True,
        "exclusion_reason": None,
    },
    "ტოტალიზატორის მოწყობა": {
        "key": "betting_shop",
        "english": "Totalizator / betting shop",
        "scope": "land_based",
        "category": "sports_betting",
        "prefix": "19-05",
        "included": True,
        "exclusion_reason": None,
    },
    "სათამაშო აპარატების სალონის მოწყობა": {
        "key": "slot_machine_hall",
        "english": "Slot machine hall",
        "scope": "land_based",
        "category": "slot_machines",
        "prefix": "19-06",
        "included": True,
        "exclusion_reason": None,
    },
    "ლოტოს მოწყობა": {
        "key": "lotto",
        "english": "Lotto",
        "scope": "lottery",
        "category": "lottery",
        "prefix": "19-07",
        "included": True,
        "exclusion_reason": None,
    },
    "ბინგოს მოწობა": {
        "key": "bingo",
        "english": "Bingo",
        "scope": "bingo",
        "category": "bingo",
        "prefix": "19-08",
        "included": True,
        "exclusion_reason": None,
    },
    "ბინგოს მოწყობა": {
        "key": "bingo",
        "english": "Bingo",
        "scope": "bingo",
        "category": "bingo",
        "prefix": "19-08",
        "included": True,
        "exclusion_reason": None,
    },
    "აზარტული კლუბი": {
        "key": "gambling_club",
        "english": "Gambling club",
        "scope": "land_based",
        "category": "gambling_club",
        "prefix": "19-09",
        "included": True,
        "exclusion_reason": None,
    },
    "სისტემურ-ელექტრონული ფორმით სამორინის თამაშობების ორგანიზება": {
        "key": "online_casino",
        "english": "Systemic-electronic casino games",
        "scope": "online",
        "category": "online_casino",
        "prefix": "19-10",
        "included": True,
        "exclusion_reason": None,
    },
    "სისტემურ-ელექტრონული ფორმით სათამაშო აპარატების თამაშობების ორგანიზება": {
        "key": "online_slot_machines",
        "english": "Systemic-electronic slot machine games",
        "scope": "online",
        "category": "online_slots",
        "prefix": "19-11",
        "included": True,
        "exclusion_reason": None,
    },
    "სისტემურ-ელექტრონული ფორმით ტოტალიზატორის თამაშობების ორგანიზება": {
        "key": "online_totalizator",
        "english": "Systemic-electronic totalizator games",
        "scope": "online",
        "category": "online_sports_betting",
        "prefix": "19-12",
        "included": True,
        "exclusion_reason": None,
    },
}
_PERMIT_CLASS_BY_PREFIX = {
    meta["prefix"]: meta
    for meta in _PERMIT_CLASS_META.values()
}
INCLUDED_PERMIT_CLASS_KEYS = tuple(sorted({
    meta["key"]
    for meta in _PERMIT_CLASS_META.values()
    if meta.get("included")
}))
EXCLUDED_PERMIT_CLASS_KEYS = ("promotional_draws", "unrelated_permit_class")

_DROP_CHECK_KEYS = (
    "operators",
    "licences",
    "permit_class_types",
)
_LEGAL_FORM_PREFIXES = (
    ("შპს", "LLC", "limited liability company"),
    ("სს", "JSC", "joint stock company"),
    ("ს/ს", "JSC", "joint stock company"),
    ("ი/მ", "IE", "individual entrepreneur"),
    ("ი მ", "IE", "individual entrepreneur"),
    ("ინდ.მეწარმე", "IE", "individual entrepreneur"),
)
_TERM_DATE_RE = re.compile(r"^(\d{1,2})-(\d{1,2})-(\d{4})$")


class SourceUnavailable(RuntimeError):
    """Raised when the Georgia register page or API cannot be fetched."""


class ValidationError(RuntimeError):
    """Raised when a Georgia payload/snapshot fails parsing or validation."""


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
    text = unicodedata.normalize("NFC", str(value or "")).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _decode_text(payload: Any) -> str:
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload).decode("utf-8-sig", errors="replace")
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


def _normalize_name_key(value: Any) -> str:
    text = unicodedata.normalize("NFC", str(value or "")).casefold()
    return re.sub(r"\s+", " ", text).strip()


def _unicode_compact(value: Any) -> str:
    text = unicodedata.normalize("NFC", str(value or "")).casefold()
    return re.sub(r"[_\W]+", "", text, flags=re.UNICODE)


def _is_iso_date(value: Any) -> bool:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _parse_term_date(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    match = _TERM_DATE_RE.match(text)
    if not match:
        return None
    day, month, year = map(int, match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _parse_holder_name(display_name: Any) -> Dict[str, Any]:
    raw = _clean_text(display_name)
    legal_form_raw: Optional[str] = None
    legal_form: Optional[str] = None
    legal_form_english: Optional[str] = None
    name_without = raw
    for prefix, code, english in _LEGAL_FORM_PREFIXES:
        if raw.casefold().startswith(prefix.casefold()):
            remainder = raw[len(prefix):]
            if not remainder or remainder.startswith((" ", ".", "\t")):
                legal_form_raw = prefix
                legal_form = code
                legal_form_english = english
                name_without = _clean_text(remainder.lstrip(" ."))
                break
    return {
        "display_name": raw,
        "operator_name": raw,
        "holder_name": raw,
        "legal_form_raw": legal_form_raw,
        "legal_form": legal_form,
        "legal_form_english": legal_form_english,
        "name_without_legal_form": name_without or raw,
        "operator_name_normalized": _normalize_name_key(raw),
        "operator_name_compact": _unicode_compact(raw),
    }


def _classify_company_id(company_id: str) -> str:
    text = _clean_text(company_id)
    if text.isdigit():
        if len(text) == 9:
            return "legal_entity"
        if len(text) == 11:
            return "individual_entrepreneur_or_natural_person"
    return "other"


def _classify_permit_class(
    raw_permit_class: str,
    permit_number: str,
) -> Dict[str, Any]:
    raw = _clean_text(raw_permit_class)
    meta = _PERMIT_CLASS_META.get(raw)
    if meta is None:
        # Spelling variants/whitespace can differ; use normalized exact lookup.
        normalized = _normalize_name_key(raw)
        for key, candidate in _PERMIT_CLASS_META.items():
            if _normalize_name_key(key) == normalized:
                meta = candidate
                break
    prefix = permit_number.split("/", 1)[0] if "/" in permit_number else permit_number
    prefix_meta = _PERMIT_CLASS_BY_PREFIX.get(prefix)
    mapped_by_prefix = False
    if meta is None and prefix_meta is not None:
        meta = prefix_meta
        mapped_by_prefix = True
    lowered = raw.casefold()
    if meta is None:
        if "წამახალისებ" in lowered:
            meta = _PERMIT_CLASS_META["წამახალისებელი გათამაშების მოწყობა"]
        elif "მიწოდ" in lowered:
            meta = _PERMIT_CLASS_META["აზარტული ან/და მომგებიანი თამაშების მიწოდების ნებართვის მიღების შესახებ"]
        elif "სისტემურ" in lowered and "სამორინ" in lowered:
            meta = _PERMIT_CLASS_META["სისტემურ-ელექტრონული ფორმით სამორინის თამაშობების ორგანიზება"]
        elif "სისტემურ" in lowered and "ტოტალიზატორ" in lowered:
            meta = _PERMIT_CLASS_META["სისტემურ-ელექტრონული ფორმით ტოტალიზატორის თამაშობების ორგანიზება"]
        elif "სისტემურ" in lowered and "აპარატ" in lowered:
            meta = _PERMIT_CLASS_META["სისტემურ-ელექტრონული ფორმით სათამაშო აპარატების თამაშობების ორგანიზება"]
        elif "სამორინ" in lowered:
            meta = _PERMIT_CLASS_META["სამორინეს მოწყობა"]
        elif "ტოტალიზატორ" in lowered:
            meta = _PERMIT_CLASS_META["ტოტალიზატორის მოწყობა"]
        elif "აპარატ" in lowered and "სალონ" in lowered:
            meta = _PERMIT_CLASS_META["სათამაშო აპარატების სალონის მოწყობა"]
        elif "ბინგო" in lowered:
            meta = _PERMIT_CLASS_META["ბინგოს მოწობა"]
        elif "ლოტო" in lowered:
            meta = _PERMIT_CLASS_META["ლოტოს მოწყობა"]
        elif "კლუბ" in lowered:
            meta = _PERMIT_CLASS_META["აზარტული კლუბი"]
    if meta is None:
        return {
            "permit_class_key": "unknown_permit_class",
            "permit_class_english": None,
            "permit_class_scope": "unrelated",
            "permit_class_category": "unrelated",
            "permit_class_known": False,
            "included": False,
            "exclusion_reason": "unrelated_permit_class",
            "permit_number_prefix": prefix,
            "mapped_by_prefix": False,
        }
    return {
        "permit_class_key": meta["key"],
        "permit_class_english": meta["english"],
        "permit_class_scope": meta["scope"],
        "permit_class_category": meta["category"],
        "permit_class_known": True,
        "included": bool(meta["included"]),
        "exclusion_reason": meta.get("exclusion_reason"),
        "permit_number_prefix": meta.get("prefix") or prefix,
        "mapped_by_prefix": mapped_by_prefix,
    }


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


def _sanitize_html_tokens(html: str) -> str:
    text = re.sub(
        r'(name=["\']__RequestVerificationToken["\'][^>]*?value=["\'])[^"\']*(["\'])',
        r"\1[redacted]\2",
        html,
        flags=re.I,
    )
    text = re.sub(
        r'(value=["\'])[^"\']*(["\'][^>]*?name=["\']__RequestVerificationToken["\'])',
        r"\1[redacted]\2",
        text,
        flags=re.I,
    )
    text = re.sub(
        r'(<meta[^>]*?name=["\']csrf-token["\'][^>]*?content=["\'])[^"\']*(["\'])',
        r"\1[redacted]\2",
        text,
        flags=re.I,
    )
    return text


def _extract_antiforgery_token(html: str) -> Optional[str]:
    for match in re.finditer(r"<input\b[^>]*>", html, re.I):
        tag = match.group(0)
        if "__RequestVerificationToken" not in tag:
            continue
        value_match = re.search(
            r'value=["\']([^"\']+)["\']', tag, re.I
        )
        if value_match:
            return value_match.group(1)
    return None


def _extract_page_title(html: str) -> Optional[str]:
    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if not match:
        return None
    value = re.sub(r"<[^>]+>", " ", match.group(1))
    return _clean_text(value) or None


def _extract_registry_info(html: str) -> Optional[str]:
    match = re.search(
        r'<p[^>]*class=["\'][^"\']*registryInfoBox[^"\']*["\'][^>]*>(.*?)</p>',
        html,
        re.I | re.S,
    )
    if not match:
        return None
    value = re.sub(r"<[^>]+>", " ", match.group(1))
    return _clean_text(value) or None


# ---------------------------------------------------------------------------
# Register page and API payload parsing
# ---------------------------------------------------------------------------

def parse_georgia_register_page_html(
    html: Any,
    *,
    source_url: str = GEORGIA_REGISTER_URL,
) -> Dict[str, Any]:
    html_text = _decode_text(html)
    if not html_text.strip():
        raise ValidationError("empty_page:register_page")
    lowered = html_text.casefold()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        raise ValidationError("challenge_detected:register_page")
    if not any(
        marker in html_text
        for marker in (
            "jsGridGamblingBusiness",
            "GamblingBusiness.js",
            "GrdGamblingPermission",
            "GamblingBusiness",
        )
    ):
        raise ValidationError("unexpected_page:register_page")
    warnings: List[str] = []
    token_present = bool(_extract_antiforgery_token(html_text))
    if not token_present:
        warnings.append("antiforgery_token_missing_on_page")
    return {
        "title": _extract_page_title(html_text),
        "intro_text": _extract_registry_info(html_text),
        "has_api_grid": "jsGridGamblingBusiness" in html_text,
        "antiforgery_token_present": token_present,
        "warnings": warnings,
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


def _rows_from_api_object(
    api_obj: Dict[str, Any],
    *,
    context: str = "permit_api",
) -> Tuple[List[Dict[str, str]], List[str], int]:
    fields: Any = api_obj.get("fields")
    rows: Any = api_obj.get("rows")
    if fields is None and isinstance(api_obj.get("Data"), dict):
        fields = api_obj["Data"].get("Fields")
    if rows is None and isinstance(api_obj.get("Data"), dict):
        rows = api_obj["Data"].get("Rows")
    if fields is None:
        fields = list(API_FIELDS)
    if not isinstance(fields, list) or not fields:
        raise ValidationError(f"invalid_api_fields:{context}")
    field_names = [str(item) for item in fields]
    missing_fields = [field for field in REQUIRED_API_FIELDS if field not in field_names]
    if missing_fields:
        raise ValidationError(
            f"missing_api_fields:{context}:{','.join(missing_fields)}"
        )
    if not isinstance(rows, list):
        raise ValidationError(f"invalid_api_rows:{context}")
    converted: List[Dict[str, str]] = []
    for index, row in enumerate(rows, 1):
        if isinstance(row, dict):
            record = {
                field: row.get(field)
                for field in field_names
            }
        elif isinstance(row, (list, tuple)):
            if len(row) != len(field_names):
                raise ValidationError(
                    f"invalid_api_row_width:{context}:{index}:{len(row)}"
                )
            record = dict(zip(field_names, row))
        else:
            raise ValidationError(f"invalid_api_row:{context}:{index}")
        for required in REQUIRED_API_FIELDS:
            if required not in record:
                raise ValidationError(
                    f"missing_api_field:{context}:{index}:{required}"
                )
        converted.append({
            key: _decode_text(value) for key, value in record.items()
        })
    summary: Any = api_obj.get("summary_count")
    if summary is None:
        summary_obj = api_obj.get("Summary")
        if isinstance(summary_obj, dict):
            summary = summary_obj.get("_Count")
        elif isinstance(api_obj.get("summary"), dict):
            summary = api_obj["summary"].get("_Count")
        elif isinstance(api_obj.get("summary"), (int, float)):
            summary = api_obj.get("summary")
    if summary is None:
        summary = len(converted)
    try:
        summary_count = int(summary)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid_summary_count:{context}") from exc
    if summary_count < 0:
        raise ValidationError(f"invalid_summary_count:{context}")
    if summary_count != len(converted):
        raise ValidationError(
            f"permit_row_count_mismatch:{context}:"
            f"summary={summary_count}:rows={len(converted)}"
        )
    if not converted:
        raise ValidationError(f"empty_table:{context}")
    return converted, field_names, summary_count


def _extract_api_payload(
    payload: Dict[str, Any],
) -> Tuple[List[Dict[str, str]], List[str], int, Dict[str, Any]]:
    api_obj: Any = None
    if isinstance(payload.get("api"), dict):
        api_obj = payload.get("api")
    elif isinstance(payload.get("api_response"), dict):
        api_obj = payload.get("api_response")
    elif isinstance(payload.get("permit_api"), dict):
        api_obj = payload.get("permit_api")
    elif isinstance(payload.get("data"), dict) and "Rows" in payload.get("data", {}):
        api_obj = {
            "Data": payload.get("data"),
            "Summary": payload.get("Summary") or payload.get("summary"),
        }
    elif isinstance(payload.get("rows"), list):
        api_obj = {
            "fields": payload.get("fields") or list(API_FIELDS),
            "rows": payload.get("rows"),
            "summary_count": payload.get("summary_count"),
            "summary": payload.get("summary"),
        }
    if not isinstance(api_obj, dict):
        raise ValidationError("missing_api_data:permit_api")
    rows, fields, summary_count = _rows_from_api_object(api_obj)
    pages_fetched = api_obj.get("pages_fetched")
    try:
        pages_fetched_int = int(pages_fetched) if pages_fetched is not None else 1
    except (TypeError, ValueError):
        pages_fetched_int = 1
    http_status = api_obj.get("http_status")
    try:
        http_status_int = int(http_status) if http_status is not None else None
    except (TypeError, ValueError):
        http_status_int = None
    endpoint = (
        _clean_text(api_obj.get("endpoint"))
        or _clean_text(payload.get("api_endpoint"))
        or GEORGIA_API_ENDPOINT
    )
    meta = {
        "endpoint": endpoint,
        "method": "POST",
        "fields": fields,
        "summary_count": summary_count,
        "rows_count": len(rows),
        "pages_fetched": pages_fetched_int,
        "http_status": http_status_int,
        "response_hashes": list(api_obj.get("response_hashes") or []),
    }
    return rows, fields, summary_count, meta


def _normalize_permit_row(
    raw: Dict[str, Any],
    *,
    source_row_index: int,
    source_url: str,
    warnings: List[str],
) -> Dict[str, Any]:
    company_id = _clean_text(raw.get("SAIDENT_NO"))
    operator_name = _clean_text(raw.get("GAMB_NAME"))
    permit_class_raw = _clean_text(raw.get("PERMISSION_NAME"))
    permit_number = _clean_text(raw.get("PERMISSION_NUMBER"))
    start_raw = _clean_text(raw.get("PERM_START_DATE"))
    end_raw = _clean_text(raw.get("PERM_END_DATE"))
    address = _clean_text(raw.get("ADDRESS"))
    context = f"row:{source_row_index}:{company_id}:{permit_number}"
    if not company_id:
        raise ValidationError(f"empty_identifier:permit_api:company_id:{source_row_index}")
    if not operator_name:
        raise ValidationError(f"empty_identifier:permit_api:holder_name:{source_row_index}")
    if not permit_class_raw:
        raise ValidationError(f"empty_identifier:permit_api:permit_class:{source_row_index}")
    if not permit_number:
        raise ValidationError(f"empty_identifier:permit_api:permit_number:{source_row_index}")
    row_warnings: List[str] = []
    review_reasons: List[str] = []
    start_iso = _parse_term_date(start_raw)
    end_iso = _parse_term_date(end_raw)
    if start_iso is None:
        row_warnings.append(f"invalid_permit_start_date:{context}:{start_raw}")
        review_reasons.append("invalid_permit_start_date")
    if end_iso is None:
        row_warnings.append(f"invalid_permit_end_date:{context}:{end_raw}")
        review_reasons.append("invalid_permit_end_date")
    if start_iso and end_iso and start_iso > end_iso:
        row_warnings.append(f"invalid_permit_term_order:{context}")
        review_reasons.append("invalid_permit_term_order")
    term_years: Optional[float] = None
    if start_iso and end_iso and start_iso <= end_iso:
        term_years = round(
            (date.fromisoformat(end_iso) - date.fromisoformat(start_iso)).days
            / 365.25,
            2,
        )
    holder = _parse_holder_name(operator_name)
    permit_class = _classify_permit_class(permit_class_raw, permit_number)
    if not permit_class["permit_class_known"]:
        row_warnings.append(
            f"excluded_unrelated_permit_class:{context}:{permit_class_raw}"
        )
    if permit_class.get("mapped_by_prefix"):
        row_warnings.append(
            f"permit_class_mapped_by_number_prefix:{context}:{permit_class_raw}"
        )
    permit_number_prefix, _, permit_number_sequence = permit_number.partition("/")
    if not permit_number_sequence:
        permit_number_sequence = ""
    if "/" not in permit_number:
        row_warnings.append(f"permit_number_without_slash:{context}")
        review_reasons.append("permit_number_without_slash")
    warnings.extend(row_warnings)
    return {
        "source_row_index": source_row_index,
        "row_index": source_row_index,
        "company_id": company_id,
        "company_id_type": _classify_company_id(company_id),
        "operator_name": holder["operator_name"],
        "holder_name": holder["holder_name"],
        "legal_form_raw": holder["legal_form_raw"],
        "legal_form": holder["legal_form"],
        "legal_form_english": holder["legal_form_english"],
        "name_without_legal_form": holder["name_without_legal_form"],
        "operator_name_normalized": holder["operator_name_normalized"],
        "operator_name_compact": holder["operator_name_compact"],
        "permit_class_raw": permit_class_raw,
        "permit_class_key": permit_class["permit_class_key"],
        "permit_class_english": permit_class["permit_class_english"],
        "permit_class_scope": permit_class["permit_class_scope"],
        "permit_class_category": permit_class["permit_class_category"],
        "permit_class_known": bool(permit_class["permit_class_known"]),
        "included": bool(permit_class["included"]),
        "exclusion_reason": permit_class.get("exclusion_reason"),
        "permit_number": permit_number,
        "permit_number_raw": permit_number,
        "permit_number_prefix": permit_number_prefix,
        "permit_number_sequence": permit_number_sequence,
        "term_start_date": start_iso,
        "term_start_date_raw": start_raw,
        "term_end_date": end_iso,
        "term_end_date_raw": end_raw,
        "term_years": term_years,
        "address": address,
        "review_reasons": sorted(set(review_reasons)),
        "warnings": sorted(set(row_warnings)),
        "source_url": source_url,
    }


def parse_georgia_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url = _clean_text(payload.get("source_url")) or GEORGIA_REGISTER_URL
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    page_entry = _normalize_register_page_entry(payload, source_url=source_url)
    page = parse_georgia_register_page_html(
        page_entry["html"], source_url=page_entry["url"]
    )
    raw_rows, fields, summary_count, api_meta = _extract_api_payload(payload)
    warnings: List[str] = list(page.get("warnings") or [])
    entries: List[Dict[str, Any]] = []
    for index, raw_row in enumerate(raw_rows, 1):
        entries.append(_normalize_permit_row(
            raw_row,
            source_row_index=index,
            source_url=source_url,
            warnings=warnings,
        ))
    included_count = sum(1 for row in entries if row["included"])
    excluded_count = len(entries) - included_count
    if included_count == 0:
        raise ValidationError("empty_included_table:permit_api")
    register_page_meta = {
        "kind": "register_page",
        "present": True,
        "url": page_entry["url"],
        "title": page.get("title"),
        "intro_text": page.get("intro_text"),
        "has_api_grid": page.get("has_api_grid"),
        "sha256": page_entry["sha256"],
        "byte_length": page_entry["byte_length"],
        "content_type": page_entry["content_type"],
        "http_status": page_entry["http_status"],
        "warnings": sorted(set(page.get("warnings") or [])),
    }
    api_document = {
        "kind": "permit_api",
        "present": True,
        "endpoint": api_meta["endpoint"],
        "method": "POST",
        "fields": fields,
        "summary_count": summary_count,
        "rows_count": len(entries),
        "included_rows_count": included_count,
        "excluded_rows_count": excluded_count,
        "pages_fetched": api_meta["pages_fetched"],
        "http_status": api_meta["http_status"],
        "response_hashes": api_meta["response_hashes"],
        "sha256": _sha256_json(entries),
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "title": page.get("title"),
        "intro_text": page.get("intro_text"),
        "page": {
            key: value for key, value in page_entry.items() if key != "html"
        },
        "page_html": page_entry["html"],
        "api": api_meta,
        "documents": {
            "register_page": register_page_meta,
            "permit_api": api_document,
        },
        "entries": entries,
        "rows": entries,
        "entry_count": len(entries),
        "included_entry_count": included_count,
        "excluded_entry_count": excluded_count,
        "api_summary_count": summary_count,
        "api_fields": fields,
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "company_id": entry.get("company_id"),
        "company_id_type": entry.get("company_id_type"),
        "operator_name": entry.get("operator_name"),
        "legal_form_raw": entry.get("legal_form_raw"),
        "permit_class_raw": entry.get("permit_class_raw"),
        "permit_class_key": entry.get("permit_class_key"),
        "permit_class_scope": entry.get("permit_class_scope"),
        "included": bool(entry.get("included")),
        "exclusion_reason": entry.get("exclusion_reason"),
        "permit_number": entry.get("permit_number"),
        "term_start_date": entry.get("term_start_date"),
        "term_start_date_raw": entry.get("term_start_date_raw"),
        "term_end_date": entry.get("term_end_date"),
        "term_end_date_raw": entry.get("term_end_date_raw"),
        "address": entry.get("address"),
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    entries = [
        _canonical_entry(entry)
        for entry in (source.get("entries") or source.get("rows") or [])
        if isinstance(entry, dict)
    ]
    entries.sort(key=lambda item: (
        str(item.get("company_id") or ""),
        str(item.get("permit_number") or ""),
        str(item.get("permit_class_key") or ""),
        _sha256_json(item),
    ))
    return {
        "scope": {
            "included_permit_classes": list(INCLUDED_PERMIT_CLASS_KEYS),
            "excluded_permit_classes": list(EXCLUDED_PERMIT_CLASS_KEYS),
        },
        "permits": entries,
    }


def compute_georgia_content_hash(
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
    filter_meta = index.get("filter") if isinstance(index.get("filter"), dict) else {}
    permit_class_counts = Counter(
        str(item.get("permit_class_key") or "unknown") for item in licences
    )
    return {
        "raw_permit_entries": int(
            filter_meta.get("raw_permit_entries")
            or len(licences)
        ),
        "included_permit_entries": int(
            filter_meta.get("included_permit_entries") or len(licences)
        ),
        "excluded_permit_entries": int(
            filter_meta.get("excluded_permit_entries") or 0
        ),
        "excluded_promotional_draw_entries": int(
            (filter_meta.get("excluded_permit_reason_counts") or {}).get(
                "promotional_draws", 0
            )
        ),
        "excluded_unrelated_permit_entries": int(
            (filter_meta.get("excluded_permit_reason_counts") or {}).get(
                "unrelated_permit_class", 0
            )
        ),
        "operators": len(operators),
        "licences": len(licences),
        "permit_class_types": len(permit_class_counts),
        "permit_class_counts": dict(sorted(permit_class_counts.items())),
        "operators_with_multiple_permits": sum(
            1 for item in operators if int(item.get("permit_count") or 0) > 1
        ),
        "operators_with_single_permit": sum(
            1 for item in operators if int(item.get("permit_count") or 0) == 1
        ),
        "legal_entity_operators": sum(
            1 for item in operators
            if item.get("company_id_type") == "legal_entity"
        ),
        "individual_operators": sum(
            1 for item in operators
            if item.get("company_id_type")
            == "individual_entrepreneur_or_natural_person"
        ),
        "online_permits": sum(
            1 for item in licences if item.get("permit_class_scope") == "online"
        ),
        "land_based_permits": sum(
            1 for item in licences
            if item.get("permit_class_scope") == "land_based"
        ),
        "b2b_supply_permits": sum(
            1 for item in licences
            if item.get("permit_class_scope") == "b2b_supply"
        ),
        "licence_domains": 0,
        "unique_domains": 0,
        "licences_without_domain": len(licences),
        "operators_without_domain": len(operators),
        "licences_with_review_required": sum(
            1 for item in licences if item.get("review_required")
        ),
        "operators_with_review_required": sum(
            1 for item in operators if item.get("review_required")
        ),
    }


def build_georgia_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    entries = [
        copy.deepcopy(entry)
        for entry in (source.get("entries") or source.get("rows") or [])
        if isinstance(entry, dict)
    ]
    if not entries:
        raise ValidationError("empty_table:permit_api")
    source_url = (
        _clean_text((source.get("page") or {}).get("url"))
        or _clean_text(source.get("source_url"))
        or GEORGIA_REGISTER_URL
    )
    warnings: List[str] = list(source.get("warnings") or [])
    documents = copy.deepcopy(source.get("documents") or {})
    included_entries: List[Dict[str, Any]] = []
    excluded_reason_counts: Counter = Counter()
    excluded_class_counts: Counter = Counter()
    for entry in entries:
        if entry.get("included"):
            included_entries.append(entry)
        else:
            reason = entry.get("exclusion_reason") or "unrelated_permit_class"
            excluded_reason_counts[str(reason)] += 1
            if entry.get("permit_class_raw"):
                excluded_class_counts[str(entry.get("permit_class_raw"))] += 1
    if not included_entries:
        raise ValidationError("empty_included_table:permit_api")

    operators_by_id: Dict[str, Dict[str, Any]] = {}
    licences: List[Dict[str, Any]] = []
    seen_licence_ids: set = set()
    for entry in included_entries:
        company_id = _clean_text(entry.get("company_id"))
        operator_name = _clean_text(entry.get("operator_name"))
        permit_class_key = _clean_text(entry.get("permit_class_key"))
        if permit_class_key not in INCLUDED_PERMIT_CLASS_KEYS:
            raise ValidationError(
                f"unexpected_permit_class:licences:{permit_class_key}"
            )
        if not company_id or not operator_name:
            raise ValidationError(
                f"empty_identifier:permit_api:{entry.get('source_row_index')}"
            )
        operator_id = _stable_id("ge-operator", company_id)
        operator = operators_by_id.get(operator_id)
        if operator is None:
            operator = {
                "operator_id": operator_id,
                "company_id": company_id,
                "company_id_type": _clean_text(entry.get("company_id_type"))
                or _classify_company_id(company_id),
                "operator_name": operator_name,
                "holder_name": operator_name,
                "legal_form_raw": entry.get("legal_form_raw"),
                "legal_form": entry.get("legal_form"),
                "legal_form_english": entry.get("legal_form_english"),
                "name_without_legal_form": entry.get("name_without_legal_form"),
                "operator_name_normalized": entry.get("operator_name_normalized"),
                "operator_name_variants": set(),
                "licence_ids": set(),
                "permit_numbers": set(),
                "permit_classes": set(),
                "permit_class_keys": set(),
                "permit_scopes": set(),
                "addresses": set(),
                "review_required": False,
                "review_reasons": set(),
            }
            operators_by_id[operator_id] = operator
        operator["operator_name_variants"].add(operator_name)
        if _clean_text(entry.get("address")):
            operator["addresses"].add(_clean_text(entry.get("address")))

        permit_number = _clean_text(entry.get("permit_number"))
        licence_id = _stable_id(
            "ge-permit",
            "|".join([
                company_id,
                permit_number,
                permit_class_key,
                str(entry.get("term_start_date_raw") or ""),
            ]),
        )
        if licence_id in seen_licence_ids:
            raise ValidationError(
                f"duplicate_identifier:licences:{company_id}:{permit_number}"
            )
        seen_licence_ids.add(licence_id)
        review_reasons = sorted(set(entry.get("review_reasons") or []))
        licence = {
            "licence_id": licence_id,
            "record_type": "gambling_business_permit",
            "operator_id": operator_id,
            "operator_name": operator_name,
            "holder_name": operator_name,
            "company_id": company_id,
            "company_id_type": operator["company_id_type"],
            "legal_form_raw": entry.get("legal_form_raw"),
            "legal_form": entry.get("legal_form"),
            "legal_form_english": entry.get("legal_form_english"),
            "name_without_legal_form": entry.get("name_without_legal_form"),
            "operator_name_normalized": entry.get("operator_name_normalized"),
            "permit_class_raw": entry.get("permit_class_raw"),
            "permit_class_key": permit_class_key,
            "permit_class_english": entry.get("permit_class_english"),
            "permit_class_scope": entry.get("permit_class_scope"),
            "permit_class_category": entry.get("permit_class_category"),
            "permit_number": permit_number,
            "permit_number_raw": entry.get("permit_number_raw"),
            "license_number": permit_number,
            "permit_number_prefix": entry.get("permit_number_prefix"),
            "permit_number_sequence": entry.get("permit_number_sequence"),
            "term_start_date": entry.get("term_start_date"),
            "term_start_date_raw": entry.get("term_start_date_raw"),
            "issue_date": entry.get("term_start_date"),
            "term_end_date": entry.get("term_end_date"),
            "term_end_date_raw": entry.get("term_end_date_raw"),
            "expiry_date": entry.get("term_end_date"),
            "term_years": entry.get("term_years"),
            "address": entry.get("address"),
            "status": "listed",
            "status_text": (
                "Published in the Revenue Service of Georgia Gambling "
                "Business Permits Registry"
            ),
            "review_required": bool(review_reasons),
            "review_reasons": review_reasons,
            "warnings": sorted(set(entry.get("warnings") or [])),
            "source_url": source_url,
            "source_row_index": entry.get("source_row_index"),
            "row_index": entry.get("source_row_index"),
        }
        licences.append(licence)
        operator["licence_ids"].add(licence_id)
        operator["permit_numbers"].add(permit_number)
        operator["permit_classes"].add(str(entry.get("permit_class_raw") or ""))
        operator["permit_class_keys"].add(permit_class_key)
        operator["permit_scopes"].add(str(entry.get("permit_class_scope") or ""))
        if licence["review_required"]:
            operator["review_required"] = True
            operator["review_reasons"].update(review_reasons)
        for warning in licence["warnings"]:
            warnings.append(warning)

    licences_by_operator: Dict[str, List[Dict[str, Any]]] = {}
    for licence in licences:
        licences_by_operator.setdefault(licence["operator_id"], []).append(
            licence
        )
    operators: List[Dict[str, Any]] = []
    for operator in sorted(
        operators_by_id.values(),
        key=lambda item: (
            str(item.get("operator_name") or ""),
            str(item.get("company_id") or ""),
        ),
    ):
        operator_permits = sorted(
            licences_by_operator.get(operator["operator_id"], []),
            key=lambda item: (
                str(item.get("term_start_date") or ""),
                str(item.get("permit_number") or ""),
                str(item.get("licence_id") or ""),
            ),
        )
        operator["operator_name_variants"] = sorted(
            operator["operator_name_variants"]
        )
        operator["licence_ids"] = sorted(operator["licence_ids"])
        operator["permit_numbers"] = sorted(operator["permit_numbers"])
        operator["permit_classes"] = sorted(operator["permit_classes"])
        operator["permit_class_keys"] = sorted(operator["permit_class_keys"])
        operator["permit_scopes"] = sorted(operator["permit_scopes"])
        operator["addresses"] = sorted(operator["addresses"])
        operator["address"] = (
            operator["addresses"][0] if operator["addresses"] else None
        )
        operator["domain_names"] = []
        operator["domains"] = []
        operator["website_urls"] = []
        operator["review_reasons"] = sorted(operator["review_reasons"])
        operator["permit_count"] = len(operator_permits)
        operator["licence_count"] = len(operator_permits)
        operator["permit_start_dates"] = sorted({
            item.get("term_start_date")
            for item in operator_permits
            if item.get("term_start_date")
        })
        operator["permit_end_dates"] = sorted({
            item.get("term_end_date")
            for item in operator_permits
            if item.get("term_end_date")
        })
        operator["permits"] = operator_permits
        operator["licences"] = operator_permits
        operators.append(operator)

    licences_sorted = sorted(
        licences,
        key=lambda item: (
            str(item.get("operator_name") or ""),
            str(item.get("company_id") or ""),
            str(item.get("term_start_date") or ""),
            str(item.get("permit_number") or ""),
        ),
    )
    permit_class_counts = dict(sorted(Counter(
        str(item.get("permit_class_key") or "unknown")
        for item in licences_sorted
    ).items()))
    excluded_entries_count = len(entries) - len(included_entries)
    filter_meta = {
        "applied": True,
        "scope": "georgia_gambling_business_permits_register",
        "included_scope": list(INCLUDED_PERMIT_CLASS_KEYS),
        "excluded_scope": list(EXCLUDED_PERMIT_CLASS_KEYS),
        "included_permit_classes": list(INCLUDED_PERMIT_CLASS_KEYS),
        "excluded_permit_classes": list(EXCLUDED_PERMIT_CLASS_KEYS),
        "excluded_reason": (
            "Includes recognised gambling-business permit classes from the "
            "Revenue Service of Georgia register. Promotional-draw permits "
            "are excluded explicitly and unrecognised permit classes are "
            "excluded as unrelated permits."
        ),
        "raw_permit_entries": len(entries),
        "included_permit_entries": len(included_entries),
        "excluded_permit_entries": excluded_entries_count,
        "excluded_permit_reason_counts": {
            "promotional_draws": int(excluded_reason_counts.get("promotional_draws", 0)),
            "unrelated_permit_class": int(
                excluded_reason_counts.get("unrelated_permit_class", 0)
            ),
        },
        "excluded_permit_class_counts": dict(sorted(excluded_class_counts.items())),
        "included_operator_count": len(operators),
        "included_licence_count": len(licences_sorted),
        "api_summary_count": source.get("api_summary_count"),
        "api_fields": list(source.get("api_fields") or []),
    }
    tables = {
        "register_page": {
            "present": True,
            "url": source_url,
            "title": source.get("title"),
            "intro_text": source.get("intro_text"),
            "sha256": (documents.get("register_page") or {}).get("sha256"),
            "byte_length": (documents.get("register_page") or {}).get("byte_length"),
            "http_status": (documents.get("register_page") or {}).get("http_status"),
            "fields": ["api_endpoint", "anti_forgery_session_request"],
        },
        "permit_api": {
            "present": True,
            "endpoint": (documents.get("permit_api") or {}).get("endpoint")
            or (source.get("api") or {}).get("endpoint")
            or GEORGIA_API_ENDPOINT,
            "method": "POST",
            "fields": list(
                (documents.get("permit_api") or {}).get("fields")
                or source.get("api_fields")
                or []
            ),
            "summary_count": source.get("api_summary_count"),
            "rows_count": len(entries),
            "included_rows_count": len(included_entries),
            "excluded_rows_count": excluded_entries_count,
            "pages_fetched": (documents.get("permit_api") or {}).get(
                "pages_fetched"
            ) or (source.get("api") or {}).get("pages_fetched") or 1,
            "http_status": (documents.get("permit_api") or {}).get("http_status")
            or (source.get("api") or {}).get("http_status"),
            "sha256": (documents.get("permit_api") or {}).get("sha256"),
        },
    }
    counts = _derive_counts_from_index({
        "operators": operators,
        "licences": licences_sorted,
        "filter": filter_meta,
    })
    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": source_url,
        "register_url": source_url,
        "api_endpoint": tables["permit_api"]["endpoint"],
        "parser_version": PARSER_VERSION,
        "filter": filter_meta,
        "counts": counts,
        "status_counts": {
            "licences": dict(Counter(
                str(item.get("status") or "unknown") for item in licences_sorted
            )),
            "permit_classes": permit_class_counts,
            "operator_company_id_types": dict(Counter(
                str(item.get("company_id_type") or "unknown")
                for item in operators
            )),
            "permit_scopes": dict(Counter(
                str(item.get("permit_class_scope") or "unknown")
                for item in licences_sorted
            )),
        },
        "notes": [
            "Preserves each included permit row with company ID (SAIDENT_NO), holder name, legal form, permit class (raw Georgian and mapped English), permit number, term start/end dates and address.",
            "Promotional-draw permits are filtered out explicitly; unrecognised permit classes are excluded as unrelated permits and represented only in filter counts.",
            "Included permit classes cover games supply, casino, betting shop/totalizator, slot-machine hall, lotto, bingo, gambling club and the three systemic-electronic online classes.",
            "The register publishes no websites or domains; domain/website lists remain explicitly empty and no domains are inferred from company or permit names.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; API paging metadata and row order do not create duplicate snapshots.",
        ],
        "tables": tables,
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "operators": operators,
        "licences": licences_sorted,
        "licence_domains": [],
        "domains": [],
    }


def parse_georgia_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_georgia_index(
        parse_georgia_source_payload(payload, now=now)
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_georgia_register(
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
    if list(filter_meta.get("included_permit_classes") or []) != list(INCLUDED_PERMIT_CLASS_KEYS):
        raise ValidationError("invalid_filter_included_permit_classes")
    if list(filter_meta.get("excluded_permit_classes") or []) != list(EXCLUDED_PERMIT_CLASS_KEYS):
        raise ValidationError("invalid_filter_excluded_permit_classes")
    raw_entries = int(filter_meta.get("raw_permit_entries") or 0)
    included_entries = int(filter_meta.get("included_permit_entries") or 0)
    excluded_entries = int(filter_meta.get("excluded_permit_entries") or 0)
    if raw_entries <= 0 or included_entries <= 0:
        raise ValidationError("empty_filter_entry_counts")
    if included_entries + excluded_entries != raw_entries:
        raise ValidationError("entry_count_mismatch:filter")
    reason_counts = filter_meta.get("excluded_permit_reason_counts")
    if not isinstance(reason_counts, dict):
        raise ValidationError("invalid_filter_excluded_reason_counts")
    if sum(int(value or 0) for value in reason_counts.values()) != excluded_entries:
        raise ValidationError("excluded_reason_count_mismatch:filter")
    if int(filter_meta.get("included_operator_count") or 0) != int(
        counts.get("operators") or 0
    ):
        raise ValidationError("operator_count_mismatch:filter")
    if int(filter_meta.get("included_licence_count") or 0) != int(
        counts.get("licences") or 0
    ):
        raise ValidationError("licence_count_mismatch:filter")
    if int(filter_meta.get("included_licence_count") or 0) != included_entries:
        raise ValidationError("included_entry_count_mismatch:filter")
    table_api = tables.get("permit_api") or {}
    if int(table_api.get("rows_count") or 0) != raw_entries:
        raise ValidationError("row_count_mismatch:permit_api")
    if int(table_api.get("included_rows_count") or 0) != included_entries:
        raise ValidationError("included_row_count_mismatch:permit_api")
    if int(table_api.get("excluded_rows_count") or 0) != excluded_entries:
        raise ValidationError("excluded_row_count_mismatch:permit_api")
    if int(table_api.get("summary_count") or 0) != raw_entries:
        raise ValidationError("summary_count_mismatch:permit_api")

    operator_map: Dict[str, Dict[str, Any]] = {}
    seen_company_ids: set = set()
    for operator in index.get("operators") or []:
        if not isinstance(operator, dict):
            raise ValidationError("invalid_operator")
        operator_id = str(operator.get("operator_id") or "").strip()
        if not operator_id:
            raise ValidationError("empty_identifier:operators:operator_id")
        if operator_id in operator_map:
            raise ValidationError(f"duplicate_identifier:operators:{operator_id}")
        company_id = str(operator.get("company_id") or "").strip()
        if not company_id:
            raise ValidationError(f"empty_identifier:operators:company_id:{operator_id}")
        if company_id in seen_company_ids:
            raise ValidationError(f"duplicate_company_id:operators:{company_id}")
        seen_company_ids.add(company_id)
        if not str(operator.get("operator_name") or "").strip():
            raise ValidationError(
                f"empty_identifier:operators:operator_name:{operator_id}"
            )
        if not isinstance(operator.get("licence_ids"), list):
            raise ValidationError(f"invalid_operator_licence_ids:{operator_id}")
        if int(operator.get("permit_count") or 0) != len(
            operator.get("permits") or []
        ):
            raise ValidationError(f"permit_count_mismatch:operators:{operator_id}")
        if int(operator.get("licence_count") or 0) != len(
            operator.get("licences") or []
        ):
            raise ValidationError(f"licence_count_mismatch:operators:{operator_id}")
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
        if str(licence.get("company_id") or "") != str(
            operator.get("company_id") or ""
        ):
            raise ValidationError(f"company_id_mismatch:licences:{licence_id}")
        permit_class_key = str(licence.get("permit_class_key") or "")
        if permit_class_key not in INCLUDED_PERMIT_CLASS_KEYS:
            raise ValidationError(
                f"unexpected_permit_class:licences:{licence_id}:{permit_class_key}"
            )
        if str(licence.get("permit_class_scope") or "") not in {
            "b2b_supply", "land_based", "online", "lottery", "bingo",
        }:
            raise ValidationError(
                f"unexpected_permit_scope:licences:{licence_id}"
            )
        permit_number = str(licence.get("permit_number") or "").strip()
        if not permit_number:
            raise ValidationError(
                f"empty_identifier:licences:permit_number:{licence_id}"
            )
        if str(licence.get("license_number") or "") != permit_number:
            raise ValidationError(f"permit_number_mismatch:licences:{licence_id}")
        start_date = licence.get("term_start_date")
        end_date = licence.get("term_end_date")
        if start_date is not None and not _is_iso_date(start_date):
            raise ValidationError(f"invalid_date:licences:{licence_id}:start")
        if end_date is not None and not _is_iso_date(end_date):
            raise ValidationError(f"invalid_date:licences:{licence_id}:end")
        if start_date and end_date and start_date > end_date:
            raise ValidationError(f"invalid_term_order:licences:{licence_id}")
        licence_map[licence_id] = licence

    for operator_id, operator in operator_map.items():
        expected_ids = sorted(
            licence_id
            for licence_id, licence in licence_map.items()
            if licence.get("operator_id") == operator_id
        )
        if sorted(operator.get("licence_ids") or []) != expected_ids:
            raise ValidationError(f"licence_id_mismatch:operators:{operator_id}")
        if sorted(
            str(item.get("licence_id") or "")
            for item in operator.get("licences") or []
            if isinstance(item, dict)
        ) != expected_ids:
            raise ValidationError(f"nested_licence_mismatch:operators:{operator_id}")

    if index.get("domains") or index.get("licence_domains"):
        raise ValidationError("unexpected_domains_for_georgia_source")
    if int(counts.get("permit_class_types") or 0) != len(
        counts.get("permit_class_counts") or {}
    ):
        raise ValidationError("permit_class_type_count_mismatch")
    derived = _derive_counts_from_index(index)
    for key, value in derived.items():
        if isinstance(value, dict):
            if (counts.get(key) or {}) != value:
                raise ValidationError(f"count_mismatch:{key}")
        elif int(counts.get(key) or 0) != value:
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

def _licence_change_summary(licence: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "licence_id": licence.get("licence_id"),
        "operator_id": licence.get("operator_id"),
        "operator_name": licence.get("operator_name"),
        "company_id": licence.get("company_id"),
        "permit_class_raw": licence.get("permit_class_raw"),
        "permit_class_key": licence.get("permit_class_key"),
        "permit_class_english": licence.get("permit_class_english"),
        "permit_class_scope": licence.get("permit_class_scope"),
        "permit_number": licence.get("permit_number"),
        "term_start_date": licence.get("term_start_date"),
        "term_start_date_raw": licence.get("term_start_date_raw"),
        "term_end_date": licence.get("term_end_date"),
        "term_end_date_raw": licence.get("term_end_date_raw"),
        "term_years": licence.get("term_years"),
        "address": licence.get("address"),
        "review_reasons": sorted(licence.get("review_reasons") or []),
    }


def compute_georgia_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
    prev_ops = {
        str(item.get("operator_id") or ""): {
            "operator_id": item.get("operator_id"),
            "operator_name": item.get("operator_name"),
            "company_id": item.get("company_id"),
            "company_id_type": item.get("company_id_type"),
            "licence_ids": list(item.get("licence_ids") or []),
            "permit_numbers": list(item.get("permit_numbers") or []),
            "permit_class_keys": list(item.get("permit_class_keys") or []),
            "addresses": list(item.get("addresses") or []),
        }
        for item in previous.get("operators") or []
        if item.get("operator_id")
    }
    new_ops = {
        str(item.get("operator_id") or ""): {
            "operator_id": item.get("operator_id"),
            "operator_name": item.get("operator_name"),
            "company_id": item.get("company_id"),
            "company_id_type": item.get("company_id_type"),
            "licence_ids": list(item.get("licence_ids") or []),
            "permit_numbers": list(item.get("permit_numbers") or []),
            "permit_class_keys": list(item.get("permit_class_keys") or []),
            "addresses": list(item.get("addresses") or []),
        }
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
    detail_changes: List[Dict[str, Any]] = []
    for licence_id in sorted(set(prev_licences) & set(new_licences)):
        before, after = prev_licences[licence_id], new_licences[licence_id]
        changed = {
            key: {"from": before.get(key), "to": after.get(key)}
            for key in sorted(set(before) | set(after))
            if before.get(key) != after.get(key)
        }
        if changed:
            detail_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "company_id": after.get("company_id"),
                "permit_number": after.get("permit_number"),
                "field_changes": changed,
            })
    added_ops = [
        new_ops[key] for key in sorted(set(new_ops) - set(prev_ops))
    ]
    removed_ops = [
        prev_ops[key] for key in sorted(set(prev_ops) - set(new_ops))
    ]
    added_licences = [
        new_licences[key]
        for key in sorted(set(new_licences) - set(prev_licences))
    ]
    removed_licences = [
        prev_licences[key]
        for key in sorted(set(prev_licences) - set(new_licences))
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
        "licences_added": len(added_licences),
        "licences_added_records": added_licences[:100],
        "licences_removed": len(removed_licences),
        "licences_removed_records": removed_licences[:100],
        "licence_detail_changes": detail_changes[:100],
        "licence_detail_change_count": len(detail_changes),
    }

# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_georgia_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    filter_meta = index.get("filter") or {}
    lines: List[str] = [
        "Revenue Service of Georgia — Gambling Business Permits Registry",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', GEORGIA_REGISTER_URL)}",
        f"API endpoint: {index.get('api_endpoint', GEORGIA_API_ENDPOINT)}",
        "Counts: " + ", ".join(
            f"{key}={value}" for key, value in counts.items()
            if not isinstance(value, dict)
        ),
        "Permit class counts: " + ", ".join(
            f"{key}={value}"
            for key, value in (counts.get("permit_class_counts") or {}).items()
        ),
        "",
        "OPERATORS AND GAMBLING BUSINESS PERMITS",
        "",
    ]
    for operator in index.get("operators") or []:
        lines.append(
            f"{operator.get('operator_id', '')} | "
            f"company_id={operator.get('company_id', '')} | "
            f"type={operator.get('company_id_type', '')} | "
            f"{operator.get('operator_name', '')} | "
            f"legal_form={operator.get('legal_form') or '-'} | "
            f"permits={operator.get('permit_count', 0)} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        for permit in operator.get("permits") or []:
            lines.append(
                f"  Permit {permit.get('permit_number', '')} "
                f"[{permit.get('licence_id', '')}] | "
                f"class={permit.get('permit_class_raw') or '-'} | "
                f"class_key={permit.get('permit_class_key') or '-'} | "
                f"english={permit.get('permit_class_english') or '-'} | "
                f"scope={permit.get('permit_class_scope') or '-'} | "
                f"term={permit.get('term_start_date') or permit.get('term_start_date_raw') or '-'}"
                f" -> {permit.get('term_end_date') or permit.get('term_end_date_raw') or '-'} "
                f"({permit.get('term_years') if permit.get('term_years') is not None else '?'} years) | "
                f"address={permit.get('address') or '-'}"
            )
            if permit.get("review_reasons"):
                lines.append(
                    "    Review reasons: "
                    + ", ".join(permit.get("review_reasons") or [])
                )
        lines.append("")

    lines.extend(["SCOPE FILTER SUMMARY", ""])
    lines.append(
        "Included permit classes: "
        + ", ".join(filter_meta.get("included_permit_classes") or [])
    )
    lines.append(
        "Excluded permit classes: "
        + ", ".join(filter_meta.get("excluded_permit_classes") or [])
    )
    lines.append(
        f"Raw entries: {filter_meta.get('raw_permit_entries', 0)} | "
        f"Included entries: {filter_meta.get('included_permit_entries', 0)} | "
        f"Excluded entries: {filter_meta.get('excluded_permit_entries', 0)}"
    )
    lines.append(
        "Excluded permit reason counts: "
        + ", ".join(
            f"{key}={value}"
            for key, value in (filter_meta.get("excluded_permit_reason_counts") or {}).items()
        )
    )
    lines.append(
        "Websites/domains: none published by this register; no domains inferred."
    )
    lines.append("")

    warnings = index.get("warnings") or []
    if warnings:
        lines.append("WARNINGS")
        lines.append("; ".join(str(item) for item in warnings))
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# HTTP session, fetching and snapshot persistence
# ---------------------------------------------------------------------------

class _GeorgiaHttpSession:
    def __init__(self, timeout: int = 60) -> None:
        self.timeout = timeout
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )

    def _request(
        self,
        url: str,
        *,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[bytes, Dict[str, str], int]:
        request_headers = {
            "User-Agent": USER_AGENT,
            "Accept": (
                "application/json, text/javascript, */*; q=0.01"
                if data is not None else
                "text/html,application/xhtml+xml,*/*;q=0.8"
            ),
            "Accept-Language": "ka,en;q=0.8",
        }
        if headers:
            request_headers.update(headers)
        req = urllib.request.Request(url, data=data, headers=request_headers)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                payload = response.read()
                response_headers: Dict[str, str] = {}
                for name in (
                    "Content-Type", "Content-Length", "ETag", "Last-Modified",
                ):
                    value = response.headers.get(name)
                    if value is not None:
                        response_headers[name.casefold()] = str(value)
                return payload, response_headers, int(getattr(response, "status", 200))
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except Exception:  # noqa: BLE001
                body = b""
            response_headers = {}
            if exc.headers is not None:
                for key, value in exc.headers.items():
                    name = str(key).casefold()
                    if name in {
                        "content-type", "content-length", "etag", "last-modified",
                        "retry-after", "cache-control",
                    }:
                        response_headers[name] = str(value)
            if exc.code == 429:
                retry_after = _parse_retry_after(
                    response_headers.get("retry-after")
                )
                raise _RateLimited(retry_after) from exc
            return body, response_headers, int(exc.code)
        except Exception as exc:  # noqa: BLE001
            raise _FetchFailed("fetch_failed") from exc

    def get(self, url: str) -> Tuple[bytes, Dict[str, str], int]:
        return self._request(url)

    def post_form(
        self,
        url: str,
        fields: Sequence[Tuple[str, str]],
        *,
        referer: str,
    ) -> Tuple[bytes, Dict[str, str], int]:
        encoded = urllib.parse.urlencode(list(fields)).encode("utf-8")
        return self._request(
            url,
            data=encoded,
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": referer,
            },
        )


def _request_with_retries(
    call: Callable[[], Tuple[bytes, Dict[str, str], int]],
    *,
    label: str,
    max_retries: int = 5,
    retry_backoff: float = 2.0,
) -> Tuple[bytes, Dict[str, str], int]:
    attempts = max(0, int(max_retries))
    for attempt in range(attempts + 1):
        try:
            payload, headers, status = call()
        except _RateLimited as exc:
            if attempt >= attempts:
                raise SourceUnavailable(f"rate_limited:{label}") from exc
            delay = (
                exc.retry_after
                if exc.retry_after is not None
                else min(15.0 * (2 ** attempt), 120.0)
            )
            print(
                f"georgia {label}: rate limited, retrying in {delay:.1f}s",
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
        return payload, headers, status
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_georgia_payload(
    *,
    source_url: str = GEORGIA_REGISTER_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    page_size: int = 500,
) -> Dict[str, Any]:
    """Fetch the register page, then page through the permit API."""
    retrieved_at = _iso(_now_utc())
    session = _GeorgiaHttpSession(timeout=timeout)
    page_bytes, page_headers, page_status = _request_with_retries(
        lambda: session.get(source_url),
        label="register_page",
        max_retries=max_retries,
    )
    page_html = page_bytes.decode("utf-8", errors="replace")
    content_type = (page_headers.get("content-type") or "").casefold()
    if content_type and "html" not in content_type and "xhtml" not in content_type:
        raise SourceUnavailable(
            f"unexpected_content_type:register_page:{content_type}"
        )
    try:
        parse_georgia_register_page_html(page_html, source_url=source_url)
    except ValidationError as exc:
        raise SourceUnavailable(
            f"invalid_page:register_page:{exc}"
        ) from exc
    token = _extract_antiforgery_token(page_html)
    if not token:
        raise SourceUnavailable("missing_antiforgery_token:register_page")
    endpoint = _clean_text(
        urljoin(source_url, GEORGIA_API_PATH)
    ) or GEORGIA_API_ENDPOINT
    max_rows = max(1, int(page_size))
    start_index = 0
    all_rows: List[Dict[str, str]] = []
    fields: List[str] = []
    summary_count: Optional[int] = None
    pages_fetched = 0
    requests_meta: List[Dict[str, Any]] = [{
        "kind": "register_page",
        "method": "GET",
        "url": source_url,
        "status": "ok",
        "http_status": page_status,
        "sha256": _sha256_bytes(page_bytes),
        "byte_length": len(page_bytes),
    }]
    response_hashes: List[str] = []
    last_http_status = page_status
    while True:
        if request_delay > 0 and pages_fetched > 0:
            time.sleep(float(request_delay))
        form_fields = [
            ("gridData[StartRowIndex]", str(start_index)),
            ("gridData[MaximumRows]", str(max_rows)),
            ("__RequestVerificationToken", token),
        ]
        body, headers, status = _request_with_retries(
            lambda: session.post_form(
                endpoint, form_fields, referer=source_url
            ),
            label=f"permit_api:page_{pages_fetched + 1}",
            max_retries=max_retries,
        )
        last_http_status = status
        response_hashes.append(_sha256_bytes(body))
        try:
            data = json.loads(body.decode("utf-8-sig", errors="replace"))
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(
                f"invalid_json:permit_api:page_{pages_fetched + 1}"
            ) from exc
        if not isinstance(data, dict):
            raise SourceUnavailable(
                f"invalid_api_shape:permit_api:page_{pages_fetched + 1}"
            )
        data_section = data.get("Data")
        summary_section = data.get("Summary")
        if not isinstance(data_section, dict) or not isinstance(summary_section, dict):
            raise SourceUnavailable(
                f"invalid_api_shape:permit_api:page_{pages_fetched + 1}"
            )
        page_fields = data_section.get("Fields")
        page_rows = data_section.get("Rows")
        page_summary_count = summary_section.get("_Count")
        if (
            not isinstance(page_fields, list)
            or not isinstance(page_rows, list)
            or not isinstance(page_summary_count, (int, float))
        ):
            raise SourceUnavailable(
                f"invalid_api_shape:permit_api:page_{pages_fetched + 1}"
            )
        if not fields:
            fields = [str(item) for item in page_fields]
        elif fields != [str(item) for item in page_fields]:
            raise SourceUnavailable("api_fields_changed_between_pages:permit_api")
        missing_fields = [
            field for field in REQUIRED_API_FIELDS if field not in fields
        ]
        if missing_fields:
            raise SourceUnavailable(
                f"missing_api_fields:permit_api:{','.join(missing_fields)}"
            )
        summary_count = int(page_summary_count)
        page_converted: List[Dict[str, str]] = []
        for index, row in enumerate(page_rows, start_index + 1):
            if isinstance(row, dict):
                record = {field: row.get(field) for field in fields}
            elif isinstance(row, (list, tuple)):
                if len(row) != len(fields):
                    raise SourceUnavailable(
                        f"invalid_api_row_width:permit_api:{index}"
                    )
                record = dict(zip(fields, row))
            else:
                raise SourceUnavailable(f"invalid_api_row:permit_api:{index}")
            page_converted.append({
                key: _decode_text(value) for key, value in record.items()
            })
        all_rows.extend(page_converted)
        pages_fetched += 1
        requests_meta.append({
            "kind": "permit_api",
            "method": "POST",
            "url": endpoint,
            "page": pages_fetched,
            "start_row_index": start_index,
            "maximum_rows": max_rows,
            "row_count": len(page_converted),
            "http_status": status,
            "sha256": _sha256_bytes(body),
            "byte_length": len(body),
        })
        if not page_converted:
            break
        start_index += len(page_converted)
        if summary_count is not None and len(all_rows) >= summary_count:
            break
        if len(page_converted) < max_rows and summary_count is not None and len(all_rows) < summary_count:
            # Continue once more; some endpoints cap page size below the request.
            if pages_fetched >= 1000:
                break
        if pages_fetched >= 1000:
            break
    if summary_count is None:
        raise SourceUnavailable("missing_summary_count:permit_api")
    if len(all_rows) != summary_count:
        raise SourceUnavailable(
            f"incomplete_api_rows:expected={summary_count}:got={len(all_rows)}"
        )
    if not all_rows:
        raise SourceUnavailable("empty_response:permit_api")
    sanitized_page_html = _sanitize_html_tokens(page_html)
    page_sha = _sha256_bytes(sanitized_page_html.encode("utf-8"))
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "page": {
            "url": source_url,
            "html": sanitized_page_html,
            "sha256": page_sha,
            "byte_length": len(sanitized_page_html.encode("utf-8")),
            "content_type": page_headers.get("content-type"),
            "http_status": page_status,
        },
        "api": {
            "endpoint": endpoint,
            "method": "POST",
            "fields": fields,
            "rows": all_rows,
            "summary_count": summary_count,
            "rows_count": len(all_rows),
            "pages_fetched": pages_fetched,
            "http_status": last_http_status,
            "response_hashes": response_hashes,
        },
        "requests": requests_meta,
    }


fetch_georgia_register_payload = fetch_georgia_payload


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(text, encoding="utf-8")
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
        html_text = _sanitize_html_tokens(_decode_text(page_entry.get("html")))
        if html_text:
            _atomic_write_text(raw_dir / "register_page.html", html_text)
        metadata["register_page"] = {
            key: page_entry.get(key)
            for key in (
                "url", "sha256", "byte_length", "content_type", "http_status",
            )
            if page_entry.get(key) is not None
        }
    api_entry = raw_payload.get("api")
    if not isinstance(api_entry, dict):
        api_entry = raw_payload.get("api_response")
    if not isinstance(api_entry, dict):
        api_entry = raw_payload.get("permit_api")
    if isinstance(api_entry, dict):
        fields = api_entry.get("fields")
        rows = api_entry.get("rows")
        summary = api_entry.get("summary_count")
        if fields is None and isinstance(api_entry.get("Data"), dict):
            fields = api_entry["Data"].get("Fields")
        if rows is None and isinstance(api_entry.get("Data"), dict):
            rows = api_entry["Data"].get("Rows")
        if summary is None and isinstance(api_entry.get("Summary"), dict):
            summary = api_entry["Summary"].get("_Count")
        metadata["permit_api"] = {
            key: api_entry.get(key)
            for key in (
                "endpoint", "method", "fields", "summary_count", "rows_count",
                "pages_fetched", "http_status", "response_hashes",
            )
            if api_entry.get(key) is not None
        }
        string_fields = [str(item) for item in (fields or [])]
        converted_rows = []
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    converted_rows.append([
                        row.get(field) for field in string_fields
                    ] if string_fields else dict(row))
                elif isinstance(row, (list, tuple)):
                    converted_rows.append(list(row))
        _atomic_write_json(
            raw_dir / "permit_api_rows.json",
            {
                "fields": string_fields,
                "rows": converted_rows,
                "summary_count": summary if summary is not None else len(rows or []),
            },
        )
    _atomic_write_json(raw_dir / "documents.json", metadata)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_georgia_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = GEORGIA_REGISTER_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    page_size: int = 500,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a Georgia Revenue Service snapshot."""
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
            raw_payload = fetch_georgia_payload(
                source_url=source_url,
                timeout=timeout,
                request_delay=request_delay,
                max_retries=max_retries,
                page_size=page_size,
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
        source = parse_georgia_source_payload(raw_payload, now=retrieved_dt)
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

    content_hash, component_hashes = compute_georgia_content_hash(source)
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
        index = build_georgia_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_georgia_register(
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
    changes = compute_georgia_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/georgia_register.json"
    txt_rel = f"{snapshot_ref}/georgia_register.txt"
    manifest_rel = f"{snapshot_ref}/manifest.json"
    raw_rel = f"{snapshot_ref}/raw" if keep_raw else None
    first_published_at = (
        (previous_manifest or {}).get("first_published_at") or retrieved_at
        if changes.get("has_previous")
        else retrieved_at
    )
    source_documents = index.get("documents") or {}
    source_urls = sorted({
        value for value in [
            source_url,
            (source_documents.get("permit_api") or {}).get("endpoint"),
        ] if value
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
        _atomic_write_json(staging_dir / "georgia_register.json", index)
        _atomic_write_text(
            staging_dir / "georgia_register.txt",
            render_georgia_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "georgia_register.json")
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
        staged_text = (staging_dir / "georgia_register.txt").read_text(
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
            "Scrape the Revenue Service of Georgia gambling business permits "
            "register, filtering out promotional draws and unrelated permits."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/georgia)",
    )
    parser.add_argument("--source-url", default=GEORGIA_REGISTER_URL)
    parser.add_argument(
        "--payload-path",
        default=None,
        help="Use a saved JSON payload instead of live fetching",
    )
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--request-delay", type=float, default=DEFAULT_REQUEST_DELAY)
    parser.add_argument("--max-retries", type=int, default=5)
    parser.add_argument("--page-size", type=int, default=500)
    parser.add_argument(
        "--max-drop-ratio",
        type=float,
        default=DEFAULT_MAX_DROP_RATIO,
        help="Fail if a key count drops by more than this ratio vs the previous snapshot",
    )
    parser.add_argument(
        "--keep-raw",
        action="store_true",
        help="Store sanitized register HTML and raw permit API rows inside the snapshot",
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
        summary = refresh_georgia_register(
            output_root=Path(args.output_root),
            source_url=args.source_url,
            payload=payload,
            timeout=args.timeout,
            request_delay=args.request_delay,
            max_retries=args.max_retries,
            max_drop_ratio=args.max_drop_ratio,
            keep_raw=args.keep_raw,
            page_size=args.page_size,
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
