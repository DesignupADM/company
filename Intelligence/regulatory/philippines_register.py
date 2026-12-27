"""PAGCOR Philippines (PH) accredited gaming-system administrator register flow.

Follows ``igaming-licence-sources.md`` for the Philippines direction:

* Read the official PAGCOR PDF "List of PAGCOR-Accredited Gaming System
  Administrators and Registered Brands and Domain Names/URLs".
* Preserve every published row: gaming-system administrator, game offerings
  (including ``*`` offerings that have yet to commence commercial operations),
  main brand, root word, sub-brands, main domains, sub-domains and additional
  URLs.
* Preserve suspension notes published inside the administrator cell, for
  example temporary suspension of operations or suspension of accreditation,
  with their effective/end dates or "until further notice" wording. The full
  published cell remains in ``administrator_raw``; ``operator_name`` excludes
  only the suspension parenthetical, which is exposed in structured suspension
  fields.
* Only domains/URLs published in the Main Domain, Sub-Domain and Additional URL
  columns become registered domains/websites. Brand text is never converted to
  a domain. Invalid/duplicate/missing values are warned about and sent to
  review rather than guessed.
* The scope is the domestic accredited gaming-system administrator list only.
  Offshore gaming licensees (POGO/IGL) and physical casino outlets are out of
  scope and never merged into this index.
* Stage and validate every run before publishing; keep run ID, original URL,
  UTC retrieval time, content hashes, parser version and snapshot reference in
  a manifest. Repeated identical canonical reads update observation time
  without creating duplicate snapshots, and failures leave the previous
  published snapshot intact.

Outputs under ``data/regulatory/philippines/`` (override with
``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/philippines_register.json``
    Full operator/accreditation/brand/website/domain index.
``snapshots/<snapshot_id>/philippines_register.txt``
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
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

INDEX_SCHEMA = "philippines_register/1"
MANIFEST_SCHEMA = "philippines_refresh_manifest/1"
PARSER_VERSION = "philippines_register_parser/1"
SOURCE_ID = "philippines_pagcor"
SOURCE_CODE = "PH"
SOURCE_NAME = "Philippine Amusement and Gaming Corporation (PAGCOR)"
JURISDICTION = "Philippines"

PHILIPPINES_PAGCOR_URL = (
    "https://www.pagcor.ph/regulatory/pdf/App%20Kits/"
    "List-of-PAGCOR-Accredited-Gaming-System-Administrators-and-"
    "Registered-Brands-and-Domain-Names-URLs.pdf"
)
PHILIPPINES_PAGCOR_REGISTER_URL = PHILIPPINES_PAGCOR_URL
PHILIPPINES_SOURCE_URL = PHILIPPINES_PAGCOR_URL
PAGCOR_PDF_URL = PHILIPPINES_PAGCOR_URL
REGISTER_PDF_URL = PHILIPPINES_PAGCOR_URL

INCLUDED_SCOPE = (
    "pagcor_accredited_gaming_system_administrators",
    "pagcor_registered_brands_and_domain_names_urls",
)
EXCLUDED_SCOPE = (
    "pagcor_offshore_licences",
    "pagcor_physical_outlets",
)
DOCUMENT_KINDS = ("operator_pdf",)
REQUIRED_DOCUMENT_KINDS = DOCUMENT_KINDS
PAGE_KINDS = DOCUMENT_KINDS
REQUIRED_PAGE_KINDS = DOCUMENT_KINDS
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/philippines")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0

ACCREDITATION_TYPE = "Accredited Gaming System Administrator"
ACCREDITATION_TYPE_KEY = "accredited_gaming_system_administrator"
ACCREDITED_STATUS = "accredited"
ACCREDITED_STATUS_TEXT = (
    "Listed as a PAGCOR-accredited gaming system administrator in the "
    "official PAGCOR list of accredited administrators and registered "
    "brands/domain names/URLs"
)
ALLOWED_STATUSES = (
    ACCREDITED_STATUS,
    "temporary_suspension_of_operations",
    "suspension_of_accreditation",
    "suspension_noted",
)

_DROP_CHECK_KEYS = (
    "operators",
    "licences",
    "game_offering_entries",
    "brand_entries",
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
    "pagcor.ph",
    "www.pagcor.ph",
}
_TITLE_MARKER = (
    "List of PAGCOR-Accredited Gaming System Administrators and Registered "
    "Brands and Domain Names/URLs"
)
_TITLE_MARKER_SHORT = "List of PAGCOR-Accredited Gaming System Administrators"
_FOOTNOTE_MARKER = (
    "* GAME OFFERINGS THAT HAVE YET TO COMMENCE COMMERCIAL OPERATIONS"
)
_TITLE_AS_OF_RE = re.compile(
    r"as\s+of\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I
)
_MONTH_DATE_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\s+(\d{1,2}),\s*(\d{4})\b",
    re.I,
)
_PAGE_OF_RE = re.compile(r"Page\s+\d+\s+of\s+(\d+)", re.I)
_ROW_PREFIX_RE = re.compile(r"^\s*(\d{1,3})\s{2,}(.*)$")
_PAREN_RE = re.compile(r"\([^()]*\)")
_DBA_RE = re.compile(
    r"^(?:doing\s+business\s+under\s+the\s+name\s+and\s+style\s+of|"
    r"doing\s+business\s+as|dba)\s+(.+)$",
    re.I,
)
_SUSPENSION_RE = re.compile(r"\b(?:suspension|suspended|suspend)\b", re.I)


class SourceUnavailable(RuntimeError):
    """Raised when the PAGCOR PDF cannot be fetched or extracted."""


class ValidationError(RuntimeError):
    """Raised when a PAGCOR payload/snapshot fails parsing or validation."""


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


def _is_iso_date(value: Any) -> bool:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _parse_month_date(value: str) -> Optional[str]:
    match = _MONTH_DATE_RE.search(_clean_text(value))
    if not match:
        return None
    month, day, year = match.groups()
    try:
        return datetime.strptime(
            f"{month.title()} {int(day):02d} {year}", "%B %d %Y"
        ).date().isoformat()
    except ValueError:
        return None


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
# PAGCOR layout table parser
# ---------------------------------------------------------------------------

_COLUMN_CENTERS = (
    ("admin", 45.0),
    ("games", 68.0),
    ("main_brand", 95.0),
    ("root", 117.0),
    ("sub_brand", 148.0),
    ("main_domain", 180.0),
    ("sub_domain", 216.0),
    ("additional", float("inf")),
)


def _column_for_center(center: float) -> str:
    for name, upper in _COLUMN_CENTERS:
        if center < upper:
            return name
    return "additional"


def _layout_tokens(line: str) -> List[Tuple[int, int, str]]:
    """Tokenize a layout line using runs of two or more spaces as cell gaps."""
    tokens: List[Tuple[int, int, str]] = []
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
        token = line[start:end].strip()
        if token:
            tokens.append((start, end, token))
    return tokens


def _is_layout_metadata_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if stripped.startswith("===== PAGE"):
        return True
    if _TITLE_MARKER_SHORT in stripped:
        return True
    if _PAGE_OF_RE.search(stripped):
        return True
    if stripped == "Note:" or stripped.startswith("Note:"):
        return True
    if (
        stripped.startswith(("NO.", "GAMING SYSTEM", "GAME OFFERING", "MAIN BRAND",
                             "ROOT WORD", "SUB BRAND", "MAIN DOMAIN", "SUB-DOMAIN",
                             "ADDITIONAL URL", "ADMINISTRATOR", "(Max of"))
    ):
        return True
    if "GAMING SYSTEM" in stripped and "GAME OFFERING" in stripped:
        return True
    if "ADMINISTRATOR" in stripped and (
        "(Max of" in stripped or stripped.startswith("ADMINISTRATOR")
    ):
        return True
    return False


def _is_footnote_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    indent = len(line) - len(line.lstrip())
    if "NOTHING FOLLOWS" in stripped.upper():
        return True
    if stripped.startswith("Note:"):
        return True
    if indent < 30 and stripped.upper().startswith(_FOOTNOTE_MARKER):
        return True
    if indent < 30 and stripped.startswith("*") and "GAME OFFERING" in stripped.upper():
        return True
    return False


def _parse_administrator(
    administrator_raw: str,
    *,
    row_number: int,
    warnings: List[str],
    review_reasons: List[str],
) -> Dict[str, Any]:
    raw_clean = _clean_text(administrator_raw)
    if not raw_clean:
        raise ValidationError(
            f"empty_identifier:operator_pdf:operator_name:{row_number}"
        )
    suspension_matches = [
        match for match in _PAREN_RE.finditer(raw_clean)
        if _SUSPENSION_RE.search(match.group(0))
    ]
    suspension_note_raw: Optional[str] = None
    operator_name = raw_clean
    if suspension_matches:
        note_parts = [_clean_text(match.group(0)) for match in suspension_matches]
        suspension_note_raw = " ".join(note_parts)
        removed_spans = [(match.start(), match.end()) for match in suspension_matches]
        pieces: List[str] = []
        cursor = 0
        for start, end in removed_spans:
            pieces.append(raw_clean[cursor:start])
            cursor = end
        pieces.append(raw_clean[cursor:])
        operator_name = _clean_text(" ".join(pieces))
    if not operator_name:
        raise ValidationError(
            f"empty_identifier:operator_pdf:operator_name:{row_number}"
        )
    # Extract aliases / dba from non-suspension parentheticals.
    aliases: List[str] = []
    dba_name: Optional[str] = None
    for match in _PAREN_RE.finditer(operator_name):
        inner = _clean_text(match.group(0).strip("()"))
        if not inner:
            continue
        dba_match = _DBA_RE.match(inner)
        if dba_match:
            dba_name = _clean_text(dba_match.group(1))
            if dba_name:
                aliases.append(dba_name)
        else:
            aliases.append(inner)
    legal_name = _clean_text(_PAREN_RE.sub("", operator_name).strip(" ,;"))
    if not legal_name:
        legal_name = operator_name
    aliases = _dedupe_strings(aliases, casefold=True)
    variants = _dedupe_strings(
        [operator_name, legal_name, *aliases], casefold=True
    )

    suspension_note: Optional[str] = None
    suspension_status: Optional[str] = None
    suspension_effective_date_raw: Optional[str] = None
    suspension_effective_date: Optional[str] = None
    suspension_end_date_raw: Optional[str] = None
    suspension_end_date: Optional[str] = None
    suspension_until_further_notice = False
    if suspension_note_raw:
        suspension_note = _clean_text(suspension_note_raw.strip("()"))
        lowered = suspension_note.casefold()
        if "temporary suspension" in lowered and "operation" in lowered:
            suspension_status = "temporary_suspension_of_operations"
        elif "suspension" in lowered and "accreditation" in lowered:
            suspension_status = "suspension_of_accreditation"
        elif _SUSPENSION_RE.search(suspension_note):
            suspension_status = "suspension_noted"
        else:
            suspension_status = "suspension_noted"
        date_matches = list(_MONTH_DATE_RE.finditer(suspension_note))
        if date_matches:
            suspension_effective_date_raw = _clean_text(date_matches[0].group(0))
            suspension_effective_date = _parse_month_date(
                suspension_effective_date_raw
            )
            if suspension_effective_date is None:
                warnings.append(
                    f"invalid_suspension_date:{row_number}:{operator_name}:"
                    f"{suspension_effective_date_raw}"
                )
                review_reasons.append("invalid_suspension_date")
        if len(date_matches) > 1:
            suspension_end_date_raw = _clean_text(date_matches[1].group(0))
            suspension_end_date = _parse_month_date(suspension_end_date_raw)
            if suspension_end_date is None:
                warnings.append(
                    f"invalid_suspension_date:{row_number}:{operator_name}:"
                    f"{suspension_end_date_raw}"
                )
                review_reasons.append("invalid_suspension_date")
        if len(date_matches) > 2:
            warnings.append(
                f"extra_suspension_dates:{row_number}:{operator_name}"
            )
            review_reasons.append("extra_suspension_dates")
        suspension_until_further_notice = bool(
            re.search(r"until\s+further\s+notice", suspension_note, re.I)
        )
        review_reasons.append("suspension_note_present")

    if suspension_status is None:
        status = ACCREDITED_STATUS
        status_text = ACCREDITED_STATUS_TEXT
    else:
        status = suspension_status
        status_text = suspension_note or suspension_note_raw or suspension_status

    operator_normalized = _normalize_party_name(operator_name)
    if not operator_normalized:
        raise ValidationError(
            f"empty_identifier:operator_pdf:operator_name:{row_number}"
        )
    return {
        "administrator_raw": raw_clean,
        "operator_name": operator_name,
        "holder_name": operator_name,
        "legal_name": legal_name,
        "aliases": aliases,
        "dba_name": dba_name,
        "operator_name_normalized": operator_normalized,
        "operator_name_variants": variants,
        "status": status,
        "status_text": status_text,
        "suspension_status": suspension_status,
        "suspension_type": suspension_status,
        "suspension_note_raw": suspension_note_raw,
        "suspension_note": suspension_note,
        "suspension_effective_date_raw": suspension_effective_date_raw,
        "suspension_effective_date": suspension_effective_date,
        "suspension_end_date_raw": suspension_end_date_raw,
        "suspension_end_date": suspension_end_date,
        "suspension_until_further_notice": suspension_until_further_notice,
    }


def _parse_game_offerings(
    lines: Sequence[str],
    *,
    row_number: int,
    operator_name: str,
    warnings: List[str],
    review_reasons: List[str],
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen: set = set()
    for raw_line in lines:
        raw_text = _clean_text(raw_line)
        if not raw_text:
            continue
        not_yet_commercial = raw_text.startswith("*")
        name = _clean_text(raw_text.lstrip("*").strip())
        if not name:
            warnings.append(
                f"empty_game_offering:{row_number}:{operator_name}"
            )
            review_reasons.append("empty_game_offering")
            continue
        key = name.casefold()
        if key in seen:
            warnings.append(
                f"duplicate_game_offering:{row_number}:{operator_name}:{name}"
            )
            continue
        seen.add(key)
        items.append({
            "raw": raw_text,
            "name": name,
            "normalized": _normalize_party_name(name),
            "not_yet_commercial_operations": not_yet_commercial,
        })
    if not items:
        warnings.append(f"missing_game_offerings:{row_number}:{operator_name}")
        review_reasons.append("missing_game_offerings")
    return items


def _parse_website_column(
    lines: Sequence[str],
    *,
    source_column: str,
    row_number: int,
    operator_name: str,
    warnings: List[str],
    review_reasons: List[str],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    websites: List[Dict[str, Any]] = []
    invalid: List[str] = []
    for column_index, raw_line in enumerate(lines, 1):
        raw_text = _clean_text(raw_line)
        if not raw_text:
            continue
        normalized = _normalize_website_url(raw_text)
        if normalized is None:
            invalid.append(raw_text)
            warnings.append(
                f"invalid_website_value:{row_number}:{operator_name}:"
                f"{raw_text}"
            )
            review_reasons.append("invalid_website_value")
            continue
        website = dict(normalized)
        website.update({
            "source_column": source_column,
            "column_index": column_index,
        })
        websites.append(website)
    return websites, invalid


def _parse_row_lines(
    row_number: int,
    line_cells: Dict[str, List[str]],
    *,
    source_url: str,
) -> Dict[str, Any]:
    warnings: List[str] = []
    review_reasons: List[str] = []
    admin_lines = line_cells.get("admin") or []
    if not admin_lines:
        raise ValidationError(
            f"empty_identifier:operator_pdf:operator_name:{row_number}"
        )
    administrator_raw = _clean_text(" ".join(admin_lines))
    admin = _parse_administrator(
        administrator_raw,
        row_number=row_number,
        warnings=warnings,
        review_reasons=review_reasons,
    )
    operator_name = admin["operator_name"]

    game_offerings = _parse_game_offerings(
        line_cells.get("games") or [],
        row_number=row_number,
        operator_name=operator_name,
        warnings=warnings,
        review_reasons=review_reasons,
    )
    main_brand = _clean_text(" ".join(line_cells.get("main_brand") or [])) or None
    root_word = _clean_text(" ".join(line_cells.get("root") or [])) or None
    if not main_brand:
        warnings.append(f"missing_main_brand:{row_number}:{operator_name}")
        review_reasons.append("missing_main_brand")
    if not root_word:
        warnings.append(f"missing_root_word:{row_number}:{operator_name}")
        review_reasons.append("missing_root_word")
    sub_brands: List[str] = []
    seen_sub_brands: set = set()
    for raw_line in line_cells.get("sub_brand") or []:
        value = _clean_text(raw_line)
        if not value:
            continue
        key = value.casefold()
        if key in seen_sub_brands:
            warnings.append(
                f"duplicate_sub_brand:{row_number}:{operator_name}:{value}"
            )
            continue
        seen_sub_brands.add(key)
        sub_brands.append(value)
    if len(sub_brands) > 6:
        warnings.append(
            f"too_many_sub_brands:{row_number}:{operator_name}:{len(sub_brands)}"
        )
        review_reasons.append("too_many_sub_brands")
    brand_names = _dedupe_strings(
        ([main_brand] if main_brand else []) + sub_brands,
        casefold=True,
    )

    all_websites: List[Dict[str, Any]] = []
    invalid_websites: List[str] = []
    duplicate_websites: List[Dict[str, Any]] = []
    for source_column, lines in (
        ("main_domain", line_cells.get("main_domain") or []),
        ("sub_domain", line_cells.get("sub_domain") or []),
        ("additional_url", line_cells.get("additional") or []),
    ):
        websites, invalid = _parse_website_column(
            lines,
            source_column=source_column,
            row_number=row_number,
            operator_name=operator_name,
            warnings=warnings,
            review_reasons=review_reasons,
        )
        invalid_websites.extend(invalid)
        all_websites.extend(websites)

    deduped_websites: List[Dict[str, Any]] = []
    seen_websites: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for website in all_websites:
        key = (
            website["host"],
            website["path"],
            website["query"],
            website["fragment"],
        )
        if key in seen_websites:
            duplicate_websites.append({
                "website_raw": website["website_raw"],
                "source_column": website["source_column"],
                "column_index": website["column_index"],
                "duplicate_of": seen_websites[key]["website_raw"],
            })
            warnings.append(
                f"duplicate_website_value:{row_number}:{operator_name}:"
                f"{website['website_raw']}"
            )
            continue
        seen_websites[key] = website
        deduped_websites.append(website)

    if not deduped_websites:
        if invalid_websites:
            website_status = "invalid_websites_only"
        else:
            website_status = "no_websites_published"
        warnings.append(
            f"missing_registered_domains:{row_number}:{operator_name}"
        )
        review_reasons.append("missing_registered_domains")
    else:
        website_status = "websites_published"
    domain_names = sorted({item["domain"] for item in deduped_websites})

    game_offering_names = [item["name"] for item in game_offerings]
    game_offering_raw = [item["raw"] for item in game_offerings]
    review_reasons_sorted = sorted(set(review_reasons))
    return {
        "row_number": row_number,
        "source_row_index": row_number,
        "row_index": row_number,
        "source_row_number_raw": str(row_number),
        "administrator_raw": admin["administrator_raw"],
        "operator_name": operator_name,
        "holder_name": operator_name,
        "legal_name": admin["legal_name"],
        "aliases": admin["aliases"],
        "dba_name": admin["dba_name"],
        "operator_name_normalized": admin["operator_name_normalized"],
        "operator_name_variants": admin["operator_name_variants"],
        "status": admin["status"],
        "status_text": admin["status_text"],
        "suspension_status": admin["suspension_status"],
        "suspension_type": admin["suspension_type"],
        "suspension_note_raw": admin["suspension_note_raw"],
        "suspension_note": admin["suspension_note"],
        "suspension_effective_date_raw": admin["suspension_effective_date_raw"],
        "suspension_effective_date": admin["suspension_effective_date"],
        "suspension_end_date_raw": admin["suspension_end_date_raw"],
        "suspension_end_date": admin["suspension_end_date"],
        "suspension_until_further_notice": (
            admin["suspension_until_further_notice"]
        ),
        "game_offerings": game_offerings,
        "game_offering_names": game_offering_names,
        "game_offerings_raw": game_offering_raw,
        "game_offering_count": len(game_offerings),
        "main_brand": main_brand,
        "root_word": root_word,
        "sub_brands": sub_brands,
        "brand_names": brand_names,
        "brand_count": len(brand_names),
        "websites": deduped_websites,
        "invalid_websites": invalid_websites,
        "duplicate_websites": duplicate_websites,
        "website_status": website_status,
        "domain_names": domain_names,
        "review_required": bool(review_reasons_sorted),
        "review_reasons": review_reasons_sorted,
        "warnings": sorted(set(warnings)),
        "source_url": source_url,
    }


def parse_philippines_pagcor_text(
    text: Any,
    *,
    source_url: str = PHILIPPINES_PAGCOR_URL,
) -> Dict[str, Any]:
    """Parse extracted PAGCOR layout text into operator rows."""
    raw_text = _decode_text(text).replace("\r\n", "\n").replace("\r", "\n")
    raw_text = raw_text.replace("\f", "\n\n").replace("\xa0", " ")
    if not raw_text.strip():
        raise ValidationError("empty_document_text:operator_pdf")
    lowered = raw_text.casefold()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        raise ValidationError("challenge_detected:operator_pdf")

    lines = raw_text.splitlines()
    title_line: Optional[str] = None
    footnotes: List[str] = []
    nothing_follows = False
    page_numbers: List[int] = []
    blocks: List[List[str]] = []
    current_block: List[str] = []

    def flush_block() -> None:
        nonlocal current_block
        if current_block:
            blocks.append(current_block)
            current_block = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            flush_block()
            continue
        if _TITLE_MARKER_SHORT in stripped:
            if title_line is None:
                title_line = _clean_text(stripped)
            continue
        page_match = _PAGE_OF_RE.search(stripped)
        if page_match:
            try:
                page_numbers.append(int(page_match.group(1)))
            except ValueError:
                pass
            continue
        if stripped.startswith("===== PAGE"):
            continue
        if _is_footnote_line(line):
            if "NOTHING FOLLOWS" in stripped.upper():
                nothing_follows = True
            elif stripped == "Note:":
                pass
            elif stripped.startswith("Note:"):
                note_text = _clean_text(stripped[len("Note:"):])
                if note_text:
                    footnotes.append(note_text)
            else:
                footnotes.append(_clean_text(stripped))
            continue
        if _is_layout_metadata_line(line):
            continue
        current_block.append(line)
    flush_block()

    if title_line is None:
        raise ValidationError("unexpected_document:operator_pdf:missing_title")
    if _TITLE_MARKER not in " ".join(title_line.split()):
        # Allow minor line wrapping by checking the key title phrase.
        if _TITLE_MARKER_SHORT not in title_line:
            raise ValidationError(
                "unexpected_document:operator_pdf:unexpected_title"
            )
    as_of_match = _TITLE_AS_OF_RE.search(title_line)
    as_of_text = _clean_text(as_of_match.group(1)) if as_of_match else None
    as_of_date = _parse_month_date(as_of_text) if as_of_text else None
    page_warnings: List[str] = []
    if not as_of_text:
        page_warnings.append("missing_as_of_date")
    elif as_of_date is None:
        page_warnings.append(f"invalid_as_of_date:{as_of_text}")
        as_of_text = None

    raw_rows: List[Dict[str, Any]] = []
    last_row: Optional[Dict[str, Any]] = None

    for block in blocks:
        block_items: List[Tuple[Optional[str], Dict[str, List[str]]]] = []
        for line in block:
            row_number_raw: Optional[str] = None
            working_line = line
            row_match = _ROW_PREFIX_RE.match(line)
            if row_match:
                row_number_raw = row_match.group(1)
                start = row_match.start(2)
                working_line = " " * start + row_match.group(2)
            cells: Dict[str, List[str]] = defaultdict(list)
            line_tokens: Dict[str, List[str]] = defaultdict(list)
            for start, end, token in _layout_tokens(working_line):
                column = _column_for_center((start + end) / 2.0)
                line_tokens[column].append(token)
            for column, tokens in line_tokens.items():
                value = _clean_text(" ".join(tokens))
                if value:
                    cells[column].append(value)
            if row_number_raw is not None or cells:
                block_items.append((row_number_raw, dict(cells)))
        if not block_items:
            continue
        groups: List[Tuple[str, List[Dict[str, List[str]]]]] = []
        pending: List[Dict[str, List[str]]] = []
        for row_number_raw, cells in block_items:
            if row_number_raw is not None:
                groups.append((row_number_raw, pending + [cells]))
                pending = []
            elif groups:
                groups[-1][1].append(cells)
            else:
                pending.append(cells)
        if not groups:
            # A page-break continuation block belongs to the preceding row.
            if last_row is None:
                raise ValidationError(
                    "unexpected_line:operator_pdf:"
                    f"{_clean_text(block[0])[:120]}"
                )
            for cells in pending:
                for column, values in cells.items():
                    last_row["line_cells"].setdefault(column, []).extend(values)
            continue
        for row_number_raw, cells_list in groups:
            try:
                row_number = int(row_number_raw)
            except (TypeError, ValueError) as exc:
                raise ValidationError(
                    f"invalid_row_number:operator_pdf:{row_number_raw}"
                ) from exc
            if row_number <= 0:
                raise ValidationError(
                    f"invalid_row_number:operator_pdf:{row_number_raw}"
                )
            line_cells: Dict[str, List[str]] = defaultdict(list)
            for cells in cells_list:
                for column, values in cells.items():
                    line_cells[column].extend(values)
            row = {
                "row_number": row_number,
                "line_cells": line_cells,
            }
            raw_rows.append(row)
            last_row = row

    if not raw_rows:
        raise ValidationError("empty_table:operator_pdf")
    row_numbers = [row["row_number"] for row in raw_rows]
    duplicates = sorted({
        number for number, count in Counter(row_numbers).items() if count > 1
    })
    if duplicates:
        raise ValidationError(
            f"duplicate_row_number:operator_pdf:{duplicates[0]}"
        )
    raw_rows.sort(key=lambda item: item["row_number"])
    rows: List[Dict[str, Any]] = []
    for raw_row in raw_rows:
        rows.append(_parse_row_lines(
            raw_row["row_number"],
            raw_row["line_cells"],
            source_url=source_url,
        ))
    for row in rows:
        page_warnings.extend(row.get("warnings") or [])
    page_count = max(page_numbers) if page_numbers else None
    data_sha = _sha256_json([
        _canonical_row(row) for row in rows
    ])
    return {
        "title": title_line,
        "as_of_text": as_of_text,
        "as_of_date": as_of_date,
        "page_count": page_count,
        "footnotes": _dedupe_strings(footnotes),
        "nothing_follows": nothing_follows,
        "rows": rows,
        "operators": rows,
        "entries": rows,
        "entry_count": len(rows),
        "operator_count": len(rows),
        "data_sha256": data_sha,
        "warnings": sorted(set(page_warnings)),
    }


# Short aliases used by callers/tests following the other register modules.
parse_philippines_register_text = parse_philippines_pagcor_text
parse_pagcor_text = parse_philippines_pagcor_text
parse_philippines_operator_pdf_text = parse_philippines_pagcor_text


# ---------------------------------------------------------------------------
# Source payload parsing and canonical hashing
# ---------------------------------------------------------------------------

def _payload_document_entry(
    payload: Dict[str, Any],
) -> Tuple[Any, Dict[str, Any]]:
    raw_entry: Any = None
    if isinstance(payload.get("document"), (dict, str, bytes, bytearray)):
        raw_entry = payload.get("document")
    elif isinstance(payload.get("documents"), dict):
        documents = payload.get("documents")
        for key in ("operator_pdf", "pdf", "operator_document"):
            if key in documents:
                raw_entry = documents.get(key)
                break
        if raw_entry is None and len(documents) == 1:
            raw_entry = next(iter(documents.values()))
    elif isinstance(payload.get("pdf"), (dict, str, bytes, bytearray)):
        raw_entry = payload.get("pdf")
    elif any(
        payload.get(key) is not None
        for key in ("text", "layout_text", "pdf_text", "pdf_bytes", "bytes")
    ):
        raw_entry = {
            key: payload.get(key)
            for key in ("text", "layout_text", "pdf_text", "pdf_bytes", "bytes",
                        "url", "sha256", "byte_length", "page_count",
                        "extraction_mode", "content_type", "http_status")
            if payload.get(key) is not None
        }
    if raw_entry is None:
        raise ValidationError("missing_document:operator_pdf")
    if isinstance(raw_entry, str):
        return {"text": raw_entry}, {}
    if isinstance(raw_entry, (bytes, bytearray)):
        return {"pdf_bytes": bytes(raw_entry)}, {}
    if not isinstance(raw_entry, dict):
        raise ValidationError("invalid_document_entry:operator_pdf")
    return raw_entry, raw_entry


def _normalize_document_entry(
    payload: Dict[str, Any],
    *,
    source_url: str,
) -> Dict[str, Any]:
    entry, meta = _payload_document_entry(payload)
    text_value: Any = None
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
                raise ValidationError("invalid_pdf_bytes:operator_pdf") from exc
        if isinstance(pdf_value, (bytes, bytearray)):
            raw_bytes = bytes(pdf_value)
        elif pdf_value is not None:
            raise ValidationError("invalid_pdf_bytes:operator_pdf")
    extracted_page_count: Optional[int] = None
    if text_value is not None:
        text = _decode_text(text_value)
        extraction_mode = (
            _clean_text(entry.get("extraction_mode")) or "provided_text"
        )
    elif raw_bytes is not None:
        if not raw_bytes.lstrip().startswith(b"%PDF-"):
            raise ValidationError("invalid_pdf_payload")
        extraction_mode = _clean_text(entry.get("extraction_mode")) or "layout"
        try:
            text, extracted_page_count = _extract_pdf_text(
                raw_bytes, layout=extraction_mode == "layout"
            )
        except SourceUnavailable as exc:
            raise ValidationError(f"pdf_extraction_failed:{exc}") from exc
    else:
        raise ValidationError("missing_document_text:operator_pdf")
    if not _clean_text(text):
        raise ValidationError("empty_document_text:operator_pdf")

    raw_url = _clean_text(entry.get("url")) or _clean_text(
        payload.get("source_url")
    ) or source_url
    try:
        host = (urlsplit(raw_url).hostname or "").lower().rstrip(".")
    except ValueError:
        host = ""
    if host not in _OFFICIAL_HOSTS:
        raise ValidationError(f"unexpected_document_host:operator_pdf:{host}")
    sha256 = _clean_text(entry.get("sha256")).lower()
    if not sha256 and raw_bytes is not None:
        sha256 = _sha256_bytes(raw_bytes)
    byte_length = entry.get("byte_length")
    if byte_length is None and raw_bytes is not None:
        byte_length = len(raw_bytes)
    try:
        byte_length_int = int(byte_length) if byte_length is not None else None
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid_byte_length:operator_pdf") from exc
    page_count = entry.get("page_count")
    if page_count is None:
        page_count = extracted_page_count
    try:
        page_count_int = int(page_count) if page_count is not None else None
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid_page_count:operator_pdf") from exc
    http_status = entry.get("http_status")
    try:
        http_status_int = int(http_status) if http_status is not None else None
    except (TypeError, ValueError):
        http_status_int = None
    return {
        "url": raw_url,
        "text": text,
        "pdf_bytes": raw_bytes,
        "sha256": sha256 or None,
        "byte_length": byte_length_int,
        "content_type": _clean_text(entry.get("content_type")) or None,
        "http_status": http_status_int,
        "page_count": page_count_int,
        "extraction_mode": extraction_mode,
    }


def parse_philippines_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url = (
        _clean_text(payload.get("source_url")) or PHILIPPINES_PAGCOR_URL
    )
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    doc_entry = _normalize_document_entry(payload, source_url=source_url)
    parsed = parse_philippines_pagcor_text(
        doc_entry["text"], source_url=doc_entry["url"]
    )
    page_count = doc_entry.get("page_count")
    if (
        page_count is not None
        and parsed.get("page_count") is not None
        and int(page_count) != int(parsed["page_count"])
    ):
        raise ValidationError(
            f"page_count_mismatch:operator_pdf:parsed={parsed['page_count']}:"
            f"metadata={page_count}"
        )
    if page_count is None and parsed.get("page_count") is not None:
        doc_entry["page_count"] = int(parsed["page_count"])
    document = {
        "kind": "operator_pdf",
        "present": True,
        "url": doc_entry["url"],
        "title": parsed.get("title"),
        "as_of_text": parsed.get("as_of_text"),
        "as_of_date": parsed.get("as_of_date"),
        "page_count": doc_entry.get("page_count"),
        "row_count": parsed.get("entry_count"),
        "operator_count": parsed.get("operator_count"),
        "sha256": doc_entry.get("sha256"),
        "data_sha256": parsed.get("data_sha256"),
        "byte_length": doc_entry.get("byte_length"),
        "content_type": doc_entry.get("content_type"),
        "http_status": doc_entry.get("http_status"),
        "extraction_mode": doc_entry.get("extraction_mode"),
        "footnotes": list(parsed.get("footnotes") or []),
        "nothing_follows": bool(parsed.get("nothing_follows")),
        "fields": [
            "row_number",
            "administrator",
            "game_offerings",
            "main_brand",
            "root_word",
            "sub_brands",
            "main_domain",
            "sub_domain",
            "additional_url",
            "suspension_note",
        ],
        "warnings": list(parsed.get("warnings") or []),
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "title": parsed.get("title"),
        "as_of_text": parsed.get("as_of_text"),
        "as_of_date": parsed.get("as_of_date"),
        "page_count": doc_entry.get("page_count"),
        "footnotes": list(parsed.get("footnotes") or []),
        "nothing_follows": bool(parsed.get("nothing_follows")),
        "document": {
            key: value for key, value in doc_entry.items()
            if key not in {"text", "pdf_bytes"}
        },
        "documents": {"operator_pdf": document},
        "rows": parsed["rows"],
        "operators": parsed["operators"],
        "entries": parsed["entries"],
        "entry_count": parsed["entry_count"],
        "operator_count": parsed["operator_count"],
        "warnings": list(parsed.get("warnings") or []),
    }


def _canonical_website(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "website_raw": item.get("website_raw"),
        "url": item.get("url"),
        "scheme": item.get("scheme"),
        "host": item.get("host"),
        "domain": item.get("domain"),
        "subdomain": item.get("subdomain"),
        "path": item.get("path"),
        "query": item.get("query"),
        "fragment": item.get("fragment"),
        "source_column": item.get("source_column"),
    }


def _canonical_row(row: Dict[str, Any]) -> Dict[str, Any]:
    websites = sorted(
        (_canonical_website(item) for item in row.get("websites") or []),
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("query") or ""),
            str(item.get("fragment") or ""),
            str(item.get("source_column") or ""),
            str(item.get("website_raw") or ""),
        ),
    )
    offerings = [
        {
            "raw": item.get("raw"),
            "name": item.get("name"),
            "not_yet_commercial_operations": bool(
                item.get("not_yet_commercial_operations")
            ),
        }
        for item in row.get("game_offerings") or []
        if isinstance(item, dict)
    ]
    return {
        "administrator_raw": row.get("administrator_raw"),
        "operator_name": row.get("operator_name"),
        "operator_name_normalized": (
            row.get("operator_name_normalized")
            or _normalize_party_name(row.get("operator_name"))
        ),
        "legal_name": row.get("legal_name"),
        "aliases": sorted(set(row.get("aliases") or []), key=str.casefold),
        "dba_name": row.get("dba_name"),
        "status": row.get("status"),
        "suspension_status": row.get("suspension_status"),
        "suspension_note_raw": row.get("suspension_note_raw"),
        "suspension_effective_date": row.get("suspension_effective_date"),
        "suspension_end_date": row.get("suspension_end_date"),
        "suspension_until_further_notice": bool(
            row.get("suspension_until_further_notice")
        ),
        "game_offerings": offerings,
        "main_brand": row.get("main_brand"),
        "root_word": row.get("root_word"),
        "sub_brands": sorted(set(row.get("sub_brands") or []), key=str.casefold),
        "websites": websites,
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    rows = [
        _canonical_row(row)
        for row in (source.get("rows") or source.get("entries") or [])
        if isinstance(row, dict)
    ]
    rows.sort(key=lambda item: (
        str(item.get("operator_name_normalized") or ""),
        _sha256_json(item),
    ))
    return {
        "documents": {
            "operator_pdf": {
                "present": True,
                "row_count": len(rows),
            },
        },
        "scope": {
            "included_scope": list(INCLUDED_SCOPE),
            "excluded_scope": list(EXCLUDED_SCOPE),
        },
        "operators": rows,
    }


def compute_philippines_content_hash(
    source: Dict[str, Any],
) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        key: _sha256_json(value) for key, value in bundle.items()
    }
    return _sha256_json(bundle), component_hashes


compute_pagcor_content_hash = compute_philippines_content_hash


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
    unique_websites = {
        (
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("query") or ""),
            str(item.get("fragment") or ""),
        )
        for item in links
    }
    unique_brands = {
        str(brand).casefold()
        for item in licences
        for brand in (item.get("brand_names") or [])
        if str(brand).strip()
    }
    brands = [
        item.get("main_brand")
        for item in licences
        if item.get("main_brand")
    ]
    for item in licences:
        brands.extend(item.get("sub_brands") or [])
    suspended = [
        item for item in licences if item.get("suspension_note_raw")
    ]
    return {
        "raw_operator_entries": len(licences),
        "operators": len(operators),
        "licences": len(licences),
        "game_offering_entries": sum(
            int(item.get("game_offering_count") or 0) for item in licences
        ),
        "game_offerings_not_yet_commercial": sum(
            1
            for item in licences
            for offering in (item.get("game_offerings") or [])
            if isinstance(offering, dict)
            and offering.get("not_yet_commercial_operations")
        ),
        "brand_entries": len(brands),
        "unique_brands": len(unique_brands),
        "licence_domains": len(links),
        "unique_domains": len(domains),
        "unique_websites": len(unique_websites),
        "licences_with_domain": sum(
            1 for item in licences if item.get("websites")
        ),
        "licences_without_domain": sum(
            1 for item in licences if not item.get("websites")
        ),
        "licences_with_multiple_domains": sum(
            1 for item in licences if len(item.get("websites") or []) > 1
        ),
        "operators_with_multiple_domains": sum(
            1 for item in operators if int(item.get("domain_count") or 0) > 1
        ),
        "domains_with_multiple_operators": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "domains_with_multiple_licences": sum(
            1 for item in domains if item.get("is_multi_licence")
        ),
        "licences_with_suspension_note": len(suspended),
        "suspended_licences": sum(
            1
            for item in licences
            if item.get("status") != ACCREDITED_STATUS
        ),
        "temporary_suspension_licences": sum(
            1
            for item in licences
            if item.get("status") == "temporary_suspension_of_operations"
        ),
        "suspension_of_accreditation_licences": sum(
            1
            for item in licences
            if item.get("status") == "suspension_of_accreditation"
        ),
        "operators_with_suspension_note": sum(
            1 for item in operators if item.get("has_suspension_note")
        ),
        "licences_with_review_required": sum(
            1 for item in licences if item.get("review_required")
        ),
        "operators_with_review_required": sum(
            1 for item in operators if item.get("review_required")
        ),
        "invalid_website_links": sum(
            len(item.get("invalid_websites") or []) for item in licences
        ),
        "duplicate_website_values": sum(
            len(item.get("duplicate_websites") or []) for item in licences
        ),
    }


def build_philippines_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    entries = [
        copy.deepcopy(entry)
        for entry in (source.get("rows") or source.get("entries") or [])
        if isinstance(entry, dict)
    ]
    if not entries:
        raise ValidationError("empty_table:operator_pdf")
    documents = copy.deepcopy(source.get("documents") or {})
    doc = documents.get("operator_pdf") or source.get("document") or {}
    source_url = (
        _clean_text(doc.get("url"))
        or _clean_text(source.get("source_url"))
        or PHILIPPINES_PAGCOR_URL
    )
    warnings: List[str] = list(source.get("warnings") or [])
    as_of_text = (
        _clean_text(doc.get("as_of_text"))
        or _clean_text(source.get("as_of_text"))
        or None
    )
    as_of_date = (
        _clean_text(doc.get("as_of_date"))
        or _clean_text(source.get("as_of_date"))
        or None
    )
    footnotes = list(
        doc.get("footnotes")
        or source.get("footnotes")
        or []
    )

    operators_by_id: Dict[str, Dict[str, Any]] = {}
    licences: List[Dict[str, Any]] = []
    licence_domains: List[Dict[str, Any]] = []
    seen_licence_ids: set = set()
    seen_link_ids: set = set()
    seen_row_numbers: set = set()

    for entry in entries:
        row_number_raw = (
            entry.get("row_number")
            or entry.get("source_row_index")
            or entry.get("row_index")
        )
        try:
            row_number = int(row_number_raw)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"invalid_row_number:operator_pdf:{row_number_raw}"
            ) from exc
        if row_number <= 0:
            raise ValidationError(
                f"invalid_row_number:operator_pdf:{row_number_raw}"
            )
        if row_number in seen_row_numbers:
            raise ValidationError(
                f"duplicate_row_number:operator_pdf:{row_number}"
            )
        seen_row_numbers.add(row_number)

        operator_name = _clean_text(entry.get("operator_name"))
        normalized_name = (
            _clean_text(entry.get("operator_name_normalized"))
            or _normalize_party_name(operator_name)
        )
        if not operator_name or not normalized_name:
            raise ValidationError(
                f"empty_identifier:operator_pdf:operator_name:{row_number}"
            )
        operator_id = _stable_id("ph-operator", normalized_name)
        operator = operators_by_id.get(operator_id)
        if operator is None:
            operator = {
                "operator_id": operator_id,
                "operator_name": operator_name,
                "holder_name": _clean_text(entry.get("holder_name"))
                or operator_name,
                "legal_name": _clean_text(entry.get("legal_name"))
                or operator_name,
                "dba_name": _clean_text(entry.get("dba_name")) or None,
                "aliases": set(),
                "operator_name_normalized": normalized_name,
                "operator_name_variants": set(),
                "licence_ids": set(),
                "row_numbers": set(),
                "domain_names": set(),
                "website_urls": set(),
                "brand_names": set(),
                "statuses": set(),
                "has_suspension_note": False,
                "review_required": False,
                "review_reasons": set(),
            }
            operators_by_id[operator_id] = operator
        else:
            if _clean_text(entry.get("legal_name")):
                operator["legal_name"] = _clean_text(entry.get("legal_name"))
            if _clean_text(entry.get("dba_name")):
                operator["dba_name"] = _clean_text(entry.get("dba_name"))
        operator["operator_name_variants"].add(operator_name)
        operator["operator_name_variants"].update(
            entry.get("operator_name_variants") or []
        )
        operator["aliases"].update(entry.get("aliases") or [])
        operator["row_numbers"].add(row_number)

        licence_id = _stable_id(
            "ph-licence", f"{normalized_name}|{row_number}"
        )
        if licence_id in seen_licence_ids:
            raise ValidationError(
                f"duplicate_identifier:licences:{operator_name}:{row_number}"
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
                    f"invalid_domain:{row_number}:{operator_name}"
                )
                continue
            expected_domain = host[4:] if host.startswith("www.") else host
            if expected_domain != domain:
                raise ValidationError(
                    f"domain_mismatch:licences:{operator_id}:{host}:{domain}"
                )
            path = _clean_text(website.get("path"))
            if path and not path.startswith("/"):
                path = "/" + path
            query = _clean_text(website.get("query"))
            fragment = _clean_text(website.get("fragment"))
            link_id = _stable_id(
                "ph-licence-domain",
                "|".join([licence_id, host, path, query, fragment]),
            )
            if link_id in seen_link_ids:
                raise ValidationError(
                    f"duplicate_identifier:licence_domains:"
                    f"{operator_name}:{host}{path}"
                )
            seen_link_ids.add(link_id)
            link = {
                "link_id": link_id,
                "licence_id": licence_id,
                "licence_type": ACCREDITATION_TYPE,
                "licence_type_key": ACCREDITATION_TYPE_KEY,
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": normalized_name,
                "row_number": row_number,
                "website_raw": _clean_text(website.get("website_raw")),
                "source_column": _clean_text(website.get("source_column")),
                "column_index": website.get("column_index"),
                "website_index": website_index,
                "url": _clean_text(website.get("url")),
                "scheme": _clean_text(website.get("scheme")).lower() or "https",
                "host": host,
                "domain": domain,
                "subdomain": _clean_text(website.get("subdomain")).lower(),
                "path": path,
                "query": query,
                "fragment": fragment,
                "source_url": source_url,
                "source_row_index": row_number,
            }
            websites.append(link)
            licence_domains.append(link)
            operator["domain_names"].add(domain)
            operator["website_urls"].add(link["url"])

        domain_names = sorted({item["domain"] for item in websites})
        licence = {
            "licence_id": licence_id,
            "licence_type": ACCREDITATION_TYPE,
            "licence_type_key": ACCREDITATION_TYPE_KEY,
            "operator_id": operator_id,
            "operator_name": operator_name,
            "holder_name": _clean_text(entry.get("holder_name"))
            or operator_name,
            "legal_name": _clean_text(entry.get("legal_name")) or operator_name,
            "dba_name": _clean_text(entry.get("dba_name")) or None,
            "aliases": list(entry.get("aliases") or []),
            "operator_name_normalized": normalized_name,
            "operator_name_variants": list(
                entry.get("operator_name_variants") or [operator_name]
            ),
            "license_number": None,
            "row_number": row_number,
            "row_index": row_number,
            "source_row_index": row_number,
            "source_row_number_raw": entry.get("source_row_number_raw")
            or str(row_number),
            "administrator_raw": entry.get("administrator_raw")
            or operator_name,
            "status": _clean_text(entry.get("status")) or ACCREDITED_STATUS,
            "status_text": _clean_text(entry.get("status_text"))
            or ACCREDITED_STATUS_TEXT,
            "suspension_status": entry.get("suspension_status"),
            "suspension_type": entry.get("suspension_type"),
            "suspension_note_raw": entry.get("suspension_note_raw"),
            "suspension_note": entry.get("suspension_note"),
            "suspension_effective_date_raw": entry.get(
                "suspension_effective_date_raw"
            ),
            "suspension_effective_date": entry.get(
                "suspension_effective_date"
            ),
            "suspension_end_date_raw": entry.get("suspension_end_date_raw"),
            "suspension_end_date": entry.get("suspension_end_date"),
            "suspension_until_further_notice": bool(
                entry.get("suspension_until_further_notice")
            ),
            "game_offerings": list(entry.get("game_offerings") or []),
            "game_offering_names": list(entry.get("game_offering_names") or []),
            "game_offerings_raw": list(entry.get("game_offerings_raw") or []),
            "game_offering_count": len(entry.get("game_offerings") or []),
            "main_brand": entry.get("main_brand"),
            "root_word": entry.get("root_word"),
            "sub_brands": list(entry.get("sub_brands") or []),
            "brand_names": list(entry.get("brand_names") or []),
            "brand_count": len(entry.get("brand_names") or []),
            "websites": websites,
            "website_count": len(websites),
            "domain_names": domain_names,
            "invalid_websites": list(entry.get("invalid_websites") or []),
            "duplicate_websites": list(entry.get("duplicate_websites") or []),
            "website_status": entry.get("website_status"),
            "review_required": bool(review_reasons),
            "review_reasons": review_reasons,
            "warnings": sorted(set(licence_warnings)),
            "source_url": source_url,
        }
        licences.append(licence)
        operator["licence_ids"].add(licence_id)
        operator["statuses"].add(licence["status"])
        if licence["suspension_note_raw"]:
            operator["has_suspension_note"] = True
        operator["brand_names"].update(licence["brand_names"])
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
            str(item.get("operator_name") or "").casefold(),
            str(item.get("operator_id") or ""),
        ),
    ):
        operator_licences = sorted(
            licences_by_operator.get(operator["operator_id"], []),
            key=lambda item: int(item.get("row_number") or 0),
        )
        operator["aliases"] = sorted(operator["aliases"], key=str.casefold)
        operator["operator_name_variants"] = sorted(
            operator["operator_name_variants"], key=str.casefold
        )
        operator["licence_ids"] = sorted(operator["licence_ids"])
        operator["row_numbers"] = sorted(operator["row_numbers"])
        operator["domain_names"] = sorted(operator["domain_names"])
        operator["domains"] = list(operator["domain_names"])
        operator["website_urls"] = sorted(operator["website_urls"])
        operator["brand_names"] = sorted(
            operator["brand_names"], key=str.casefold
        )
        operator["statuses"] = sorted(operator["statuses"])
        operator["review_reasons"] = sorted(operator["review_reasons"])
        operator["licence_count"] = len(operator_licences)
        operator["domain_count"] = len(operator["domain_names"])
        operator["website_count"] = len(operator["website_urls"])
        operator["brand_count"] = len(operator["brand_names"])
        operator["licences"] = operator_licences
        operators.append(operator)

    licences_sorted = sorted(
        licences, key=lambda item: int(item.get("row_number") or 0)
    )
    licence_domains_sorted = sorted(
        licence_domains,
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("operator_name") or "").casefold(),
            int(item.get("row_number") or 0),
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
                "brand_names": set(),
                "link_ids": set(),
                "raw_urls": set(),
                "urls": set(),
                "source_columns": set(),
            }
            domain_aggregates[domain] = aggregate
        aggregate["hosts"].add(link["host"])
        if link.get("subdomain"):
            aggregate["subdomains"].add(link["subdomain"])
        aggregate["licence_ids"].add(link["licence_id"])
        aggregate["operator_ids"].add(link["operator_id"])
        aggregate["operator_names"].add(link["operator_name"])
        if link.get("brand_names"):
            aggregate["brand_names"].update(link.get("brand_names") or [])
        aggregate["link_ids"].add(link["link_id"])
        aggregate["raw_urls"].add(link["website_raw"])
        aggregate["urls"].add(link["url"])
        if link.get("source_column"):
            aggregate["source_columns"].add(link["source_column"])
    # Attach brand names to links before domain aggregation above is not required;
    # aggregate brand names directly from licence map below.
    licence_by_id = {item["licence_id"]: item for item in licences_sorted}
    domains: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        licence_ids = sorted(filter(None, aggregate["licence_ids"]))
        operator_ids = sorted(filter(None, aggregate["operator_ids"]))
        link_ids = sorted(filter(None, aggregate["link_ids"]))
        brand_names: set = set()
        for licence_id in licence_ids:
            licence = licence_by_id.get(licence_id) or {}
            brand_names.update(licence.get("brand_names") or [])
        domains.append({
            "domain": domain,
            "hosts": sorted(filter(None, aggregate["hosts"])),
            "subdomains": sorted(filter(None, aggregate["subdomains"])),
            "licence_ids": licence_ids,
            "operator_ids": operator_ids,
            "operator_names": sorted(filter(None, aggregate["operator_names"])),
            "brand_names": sorted(brand_names, key=str.casefold),
            "link_ids": link_ids,
            "raw_urls": sorted(filter(None, aggregate["raw_urls"])),
            "urls": sorted(filter(None, aggregate["urls"])),
            "source_columns": sorted(
                filter(None, aggregate["source_columns"])
            ),
            "licence_count": len(licence_ids),
            "operator_count": len(operator_ids),
            "link_count": len(link_ids),
            "is_multi_operator": len(operator_ids) > 1,
            "is_multi_licence": len(licence_ids) > 1,
        })

    counts = _derive_counts_from_index({
        "operators": operators,
        "licences": licences_sorted,
        "licence_domains": licence_domains_sorted,
        "domains": domains,
    })
    filter_meta = {
        "applied": True,
        "scope": "pagcor_accredited_gaming_system_administrators_register",
        "included_scope": list(INCLUDED_SCOPE),
        "excluded_scope": list(EXCLUDED_SCOPE),
        "excluded_reason": (
            "Only the domestic PAGCOR list of accredited gaming-system "
            "administrators and registered brands/domain names/URLs is "
            "included; offshore gaming licensees (POGO/IGL) and physical "
            "casino outlets are out of scope and never merged into this "
            "index."
        ),
        "raw_operator_entries": len(entries),
        "included_operator_entries": len(entries),
        "excluded_operator_entries": 0,
        "included_operator_count": len(operators),
        "included_licence_count": len(licences_sorted),
        "included_failed_rows": 0,
        "source_as_of_text": as_of_text,
        "source_as_of_date": as_of_date,
        "source_page_count": doc.get("page_count")
        or source.get("page_count"),
    }
    tables = {
        "operator_pdf": {
            "present": bool(doc.get("present", True)),
            "url": source_url,
            "title": doc.get("title") or source.get("title"),
            "as_of_text": as_of_text,
            "as_of_date": as_of_date,
            "page_count": doc.get("page_count") or source.get("page_count"),
            "row_count": doc.get("row_count") or len(entries),
            "operator_count": doc.get("operator_count") or len(entries),
            "sha256": doc.get("sha256"),
            "data_sha256": doc.get("data_sha256"),
            "byte_length": doc.get("byte_length"),
            "content_type": doc.get("content_type"),
            "http_status": doc.get("http_status"),
            "extraction_mode": doc.get("extraction_mode"),
            "footnotes": list(footnotes),
            "nothing_follows": bool(
                doc.get("nothing_follows")
                if doc.get("nothing_follows") is not None
                else source.get("nothing_follows")
            ),
            "fields": list(doc.get("fields") or []),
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
                str(item.get("status") or "unknown")
                for item in licences_sorted
            )),
            "licence_types": {
                ACCREDITATION_TYPE_KEY: len(licences_sorted),
            },
        },
        "notes": [
            "Preserves every row published in the official PAGCOR list of accredited gaming system administrators, registered brands and domain names/URLs, with source row number.",
            "Suspension notes published in the administrator cell are preserved in administrator_raw and structured suspension fields; operator_name excludes the suspension clause.",
            "Only domains/URLs published in the Main Domain, Sub-Domain and Additional URL columns become registered domains/websites. Brand text is never promoted to a domain.",
            "Game offerings marked with '*' are retained with not_yet_commercial_operations=true and the published '*' wording remains in raw text.",
            "Offshore gaming licensees (POGO/IGL) and physical casino outlets are out of scope; this source covers only the domestic accredited gaming-system administrator list.",
            "No licence numbers are published in this list; missing licence numbers remain null.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; as-of display text, page cosmetics and row order do not create duplicate snapshots.",
        ],
        "tables": tables,
        "documents": documents or {"operator_pdf": {k: v for k, v in tables["operator_pdf"].items()}},
        "footnotes": list(footnotes),
        "nothing_follows": bool(
            doc.get("nothing_follows")
            if doc.get("nothing_follows") is not None
            else source.get("nothing_follows")
        ),
        "warnings": sorted(set(warnings)),
        "operators": operators,
        "licences": licences_sorted,
        "licence_domains": licence_domains_sorted,
        "domains": domains,
    }


def parse_philippines_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_philippines_index(
        parse_philippines_source_payload(payload, now=now)
    )


parse_pagcor_register_payload = parse_philippines_register_payload


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_philippines_register(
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
    table_page = tables.get("operator_pdf") or {}
    if (
        table_page.get("row_count") is not None
        and int(table_page["row_count"]) != raw_entries
    ):
        raise ValidationError("row_count_mismatch:operator_pdf")
    if (
        table_page.get("operator_count") is not None
        and int(table_page["operator_count"]) != raw_entries
    ):
        raise ValidationError("operator_count_mismatch:operator_pdf")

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
    row_numbers: set = set()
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
        if str(licence.get("licence_type") or "") != ACCREDITATION_TYPE:
            raise ValidationError(
                f"unexpected_licence_type:licences:{licence_id}"
            )
        if str(licence.get("licence_type_key") or "") != ACCREDITATION_TYPE_KEY:
            raise ValidationError(
                f"licence_type_key_mismatch:licences:{licence_id}"
            )
        status = str(licence.get("status") or "")
        if status not in ALLOWED_STATUSES:
            raise ValidationError(f"unexpected_status:licences:{licence_id}")
        suspension_note_raw = licence.get("suspension_note_raw")
        if status == ACCREDITED_STATUS and suspension_note_raw:
            raise ValidationError(
                f"unexpected_suspension_note:licences:{licence_id}"
            )
        if status != ACCREDITED_STATUS and not suspension_note_raw:
            raise ValidationError(
                f"missing_suspension_note:licences:{licence_id}"
            )
        for field in (
            "suspension_effective_date",
            "suspension_end_date",
        ):
            value = licence.get(field)
            if value is not None and not _is_iso_date(value):
                raise ValidationError(
                    f"invalid_date:licences:{licence_id}:{field}"
                )
        try:
            row_number = int(licence.get("row_number"))
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"invalid_row_number:licences:{licence_id}"
            ) from exc
        if row_number <= 0:
            raise ValidationError(
                f"invalid_row_number:licences:{licence_id}"
            )
        if row_number in row_numbers:
            raise ValidationError(
                f"duplicate_row_number:licences:{row_number}"
            )
        row_numbers.add(row_number)
        if not isinstance(licence.get("game_offerings"), list):
            raise ValidationError(f"invalid_game_offerings:licences:{licence_id}")
        if int(licence.get("game_offering_count") or 0) != len(
            licence.get("game_offerings") or []
        ):
            raise ValidationError(
                f"game_offering_count_mismatch:licences:{licence_id}"
            )
        if not isinstance(licence.get("sub_brands"), list):
            raise ValidationError(f"invalid_sub_brands:licences:{licence_id}")
        if not isinstance(licence.get("brand_names"), list):
            raise ValidationError(f"invalid_brand_names:licences:{licence_id}")
        if not isinstance(licence.get("websites"), list):
            raise ValidationError(f"invalid_websites:licences:{licence_id}")
        if int(licence.get("website_count") or 0) != len(
            licence.get("websites") or []
        ):
            raise ValidationError(f"website_count_mismatch:licences:{licence_id}")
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
        if str(link.get("operator_id") or "") != str(
            licence.get("operator_id") or ""
        ):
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
        if bool(domain_row.get("is_multi_operator")) != (
            len(operator_ids_row) > 1
        ):
            raise ValidationError(
                f"multi_operator_flag_mismatch:domains:{domain}"
            )
        if bool(domain_row.get("is_multi_licence")) != (
            len(licence_ids_row) > 1
        ):
            raise ValidationError(
                f"multi_licence_flag_mismatch:domains:{domain}"
            )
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

def _licence_change_summary(licence: Dict[str, Any]) -> Dict[str, Any]:
    websites = []
    for website in licence.get("websites") or []:
        websites.append({
            "website_raw": website.get("website_raw"),
            "source_column": website.get("source_column"),
            "column_index": website.get("column_index"),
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
        str(item.get("source_column") or ""),
        str(item.get("website_raw") or ""),
    ))
    return {
        "licence_id": licence.get("licence_id"),
        "licence_type": licence.get("licence_type"),
        "licence_type_key": licence.get("licence_type_key"),
        "operator_id": licence.get("operator_id"),
        "operator_name": licence.get("operator_name"),
        "holder_name": licence.get("holder_name"),
        "legal_name": licence.get("legal_name"),
        "dba_name": licence.get("dba_name"),
        "aliases": list(licence.get("aliases") or []),
        "row_number": licence.get("row_number"),
        "administrator_raw": licence.get("administrator_raw"),
        "status": licence.get("status"),
        "status_text": licence.get("status_text"),
        "suspension_status": licence.get("suspension_status"),
        "suspension_note_raw": licence.get("suspension_note_raw"),
        "suspension_effective_date": licence.get("suspension_effective_date"),
        "suspension_end_date": licence.get("suspension_end_date"),
        "suspension_until_further_notice": bool(
            licence.get("suspension_until_further_notice")
        ),
        "game_offerings": [
            {
                "raw": item.get("raw"),
                "name": item.get("name"),
                "not_yet_commercial_operations": bool(
                    item.get("not_yet_commercial_operations")
                ),
            }
            for item in licence.get("game_offerings") or []
            if isinstance(item, dict)
        ],
        "main_brand": licence.get("main_brand"),
        "root_word": licence.get("root_word"),
        "sub_brands": list(licence.get("sub_brands") or []),
        "brand_names": list(licence.get("brand_names") or []),
        "websites": websites,
        "website_status": licence.get("website_status"),
        "review_reasons": sorted(licence.get("review_reasons") or []),
    }


def compute_philippines_changes(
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
    suspension_changes: List[Dict[str, Any]] = []
    brand_changes: List[Dict[str, Any]] = []
    game_offering_changes: List[Dict[str, Any]] = []
    for licence_id in sorted(set(prev_licences) & set(new_licences)):
        before, after = prev_licences[licence_id], new_licences[licence_id]
        changed_fields = {
            key: {"from": before.get(key), "to": after.get(key)}
            for key in sorted(set(before) | set(after))
            if before.get(key) != after.get(key)
        }
        if changed_fields:
            detail_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "row_number": after.get("row_number"),
                "field_changes": changed_fields,
            })
        suspension_keys = (
            "status", "status_text", "suspension_status",
            "suspension_note_raw", "suspension_effective_date",
            "suspension_end_date", "suspension_until_further_notice",
        )
        if any(before.get(key) != after.get(key) for key in suspension_keys):
            suspension_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "field_changes": {
                    key: {"from": before.get(key), "to": after.get(key)}
                    for key in suspension_keys
                    if before.get(key) != after.get(key)
                },
            })
        brand_keys = (
            "main_brand", "root_word", "sub_brands", "brand_names",
        )
        if any(before.get(key) != after.get(key) for key in brand_keys):
            brand_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "field_changes": {
                    key: {"from": before.get(key), "to": after.get(key)}
                    for key in brand_keys
                    if before.get(key) != after.get(key)
                },
            })
        if before.get("websites") != after.get("websites"):
            website_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "row_number": after.get("row_number"),
                "from": before.get("websites"),
                "to": after.get("websites"),
            })
        if before.get("game_offerings") != after.get("game_offerings"):
            game_offering_changes.append({
                "licence_id": licence_id,
                "operator_name": after.get("operator_name"),
                "field_changes": {
                    "game_offerings": {
                        "from": before.get("game_offerings"),
                        "to": after.get("game_offerings"),
                    }
                },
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
        "licence_suspension_changes": suspension_changes[:100],
        "licence_suspension_change_count": len(suspension_changes),
        "licence_brand_changes": brand_changes[:100],
        "licence_brand_change_count": len(brand_changes),
        "licence_game_offering_changes": game_offering_changes[:100],
        "licence_game_offering_change_count": len(game_offering_changes),
        "domains_added": sorted(set(new_domains) - set(prev_domains)),
        "domains_added_count": len(set(new_domains) - set(prev_domains)),
        "domains_removed": sorted(set(prev_domains) - set(new_domains)),
        "domains_removed_count": len(set(prev_domains) - set(new_domains)),
        "domains_changed": changed_domains[:100],
        "domains_changed_count": len(changed_domains),
    }


compute_pagcor_changes = compute_philippines_changes


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_philippines_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    filter_meta = index.get("filter") or {}
    lines: List[str] = [
        "PAGCOR Philippines — Accredited Gaming System Administrators and Registered Brands/Domains",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', PHILIPPINES_PAGCOR_URL)}",
        f"As of: {filter_meta.get('source_as_of_text') or '?'}",
        f"Pages: {filter_meta.get('source_page_count') or '?'}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "OPERATORS, ACCREDITATIONS, BRANDS AND WEBSITES",
        "",
    ]
    for operator in index.get("operators") or []:
        lines.append(
            f"{operator.get('operator_id', '')} | "
            f"{operator.get('operator_name', '')} | "
            f"licences={operator.get('licence_count', 0)} | "
            f"rows={','.join(str(x) for x in operator.get('row_numbers') or []) or '-'} | "
            f"domains={','.join(operator.get('domain_names') or []) or '-'} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        for licence in operator.get("licences") or []:
            lines.append(
                f"  Row {licence.get('row_number', '')} "
                f"[{licence.get('licence_id', '')}] | "
                f"holder={licence.get('holder_name') or '-'} | "
                f"legal={licence.get('legal_name') or '-'} | "
                f"aliases={','.join(licence.get('aliases') or []) or '-'} | "
                f"status={licence.get('status', '')} | "
                f"status_text={licence.get('status_text', '')}"
            )
            if licence.get("suspension_note_raw"):
                lines.append(
                    "    Suspension: "
                    f"note={licence.get('suspension_note_raw')} | "
                    f"effective={licence.get('suspension_effective_date_raw') or '-'} | "
                    f"end={licence.get('suspension_end_date_raw') or '-'} | "
                    f"until_further_notice={str(bool(licence.get('suspension_until_further_notice'))).lower()}"
                )
            if licence.get("game_offerings"):
                lines.append(
                    "    Game offerings: "
                    + "; ".join(
                        (
                            f"{item.get('raw', '')}"
                            + (
                                " [not_yet_commercial]"
                                if item.get("not_yet_commercial_operations")
                                else ""
                            )
                        )
                        for item in licence.get("game_offerings") or []
                    )
                )
            lines.append(
                f"    Main brand: {licence.get('main_brand') or '-'} | "
                f"Root word: {licence.get('root_word') or '-'} | "
                f"Sub-brands: {', '.join(licence.get('sub_brands') or []) or '-'}"
            )
            for website in licence.get("websites") or []:
                lines.append(
                    f"    Website [{website.get('source_column', '')}]: "
                    f"{website.get('website_raw', '')} "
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
            if licence.get("review_reasons"):
                lines.append(
                    "    Review reasons: "
                    + ", ".join(licence.get("review_reasons") or [])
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
    if index.get("footnotes"):
        lines.append("Footnotes: " + "; ".join(index.get("footnotes") or []))
    lines.append("")

    warnings = index.get("warnings") or []
    if warnings:
        lines.append("WARNINGS")
        lines.append("; ".join(str(item) for item in warnings))
    return "\n".join(lines).rstrip() + "\n"


render_pagcor_register_text = render_philippines_register_text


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
        "Accept": "application/pdf,application/octet-stream,*/*;q=0.8",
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


def _fetch_pdf_with_retries(
    url: str,
    *,
    timeout: int,
    max_retries: int = 5,
    retry_backoff: float = 2.0,
    label: str = "document:operator_pdf",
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
                f"philippines {label}: rate limited, retrying in {delay:.1f}s",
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
        if content_type and "html" in content_type:
            decoded = payload.decode("utf-8", errors="replace").casefold()
            if any(marker in decoded for marker in _CHALLENGE_MARKERS):
                raise SourceUnavailable(f"challenge_detected:{label}")
            raise SourceUnavailable(
                f"unexpected_content_type:{label}:{content_type}"
            )
        if not payload.strip():
            raise SourceUnavailable(f"empty_response:{label}")
        if any(
            marker.encode() in payload.lower()
            for marker in _CHALLENGE_MARKERS
        ) and not payload.lstrip().startswith(b"%PDF-"):
            raise SourceUnavailable(f"challenge_detected:{label}")
        if not payload.lstrip().startswith(b"%PDF-"):
            raise SourceUnavailable(f"invalid_pdf_payload:{label}")
        return payload, headers, status
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_philippines_payload(
    *,
    source_url: str = PHILIPPINES_PAGCOR_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch and extract the official PAGCOR PDF register."""
    retrieved_at = _iso(_now_utc())
    payload, headers, status = _fetch_pdf_with_retries(
        source_url,
        timeout=timeout,
        max_retries=max_retries,
    )
    try:
        text, page_count = _extract_pdf_text(payload, layout=True)
    except SourceUnavailable as exc:
        raise SourceUnavailable(
            f"pdf_extraction_failed:operator_pdf:{exc}"
        ) from exc
    try:
        parsed = parse_philippines_pagcor_text(text, source_url=source_url)
    except ValidationError as exc:
        raise SourceUnavailable(
            f"invalid_pdf:operator_pdf:{exc}"
        ) from exc
    sha = _sha256_bytes(payload)
    request_meta = {
        "kind": "source_pdf",
        "url": source_url,
        "status": "ok",
        "http_status": status,
        "sha256": sha,
        "byte_length": len(payload),
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "document": {
            "url": source_url,
            "text": text,
            "pdf_bytes": payload,
            "sha256": sha,
            "byte_length": len(payload),
            "content_type": headers.get("content-type"),
            "http_status": status,
            "page_count": page_count,
            "extraction_mode": "layout",
            "as_of_text": parsed.get("as_of_text"),
            "as_of_date": parsed.get("as_of_date"),
        },
        "requests": [request_meta],
    }


fetch_pagcor_payload = fetch_philippines_payload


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
    path = root / "failed" / f"{run_id}.json"
    _atomic_write_json(path, payload)


def _write_raw_artifacts(staging_dir: Path, raw_payload: Dict[str, Any]) -> None:
    raw_dir = staging_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    if not isinstance(raw_payload, dict):
        return
    entry = raw_payload.get("document")
    if not isinstance(entry, dict):
        entry = raw_payload if any(
            raw_payload.get(key) is not None
            for key in ("text", "pdf_bytes", "bytes")
        ) else {}
    metadata: Dict[str, Any] = {}
    if entry:
        metadata["operator_pdf"] = {
            key: entry.get(key)
            for key in (
                "url", "sha256", "byte_length", "content_type", "http_status",
                "page_count", "extraction_mode", "as_of_text", "as_of_date",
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
                raw_dir / "extracted_text" / "operator_pdf.txt",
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
                raw_dir / "pdf" / "operator_pdf.pdf", bytes(pdf_value)
            )
    _atomic_write_json(raw_dir / "documents.json", metadata)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_philippines_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = PHILIPPINES_PAGCOR_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a Philippines PAGCOR snapshot."""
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
            raw_payload = fetch_philippines_payload(
                source_url=source_url,
                timeout=timeout,
                request_delay=request_delay,
                max_retries=max_retries,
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
        source = parse_philippines_source_payload(raw_payload, now=retrieved_dt)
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

    content_hash, component_hashes = compute_philippines_content_hash(source)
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
        index = build_philippines_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_philippines_register(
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
    changes = compute_philippines_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/philippines_register.json"
    txt_rel = f"{snapshot_ref}/philippines_register.txt"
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
        _atomic_write_json(staging_dir / "philippines_register.json", index)
        _atomic_write_text(
            staging_dir / "philippines_register.txt",
            render_philippines_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "philippines_register.json")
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
        staged_text = (staging_dir / "philippines_register.txt").read_text(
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


refresh_pagcor_register = refresh_philippines_register


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Scrape the PAGCOR Philippines accredited gaming-system "
            "administrators register PDF and preserve administrators, game "
            "offerings, brands, domains/URLs and suspension notes."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/philippines)",
    )
    parser.add_argument("--source-url", default=PHILIPPINES_PAGCOR_URL)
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
        help="Store extracted text and PDF bytes inside the snapshot",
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
        summary = refresh_philippines_register(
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
