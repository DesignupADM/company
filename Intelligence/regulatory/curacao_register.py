"""Curaçao Gaming Authority (CGA) full-register scraper and local index.

Follows ``igaming-licence-sources.md`` for the Curaçao (CW) direction:

* Follow the current official CGA License register page and discover the
  online gaming, enforcement, land-based and certificate-holder PDF links.
* Keep company registration number, licence number, B2B/B2C type, issue and
  expiry dates, and the full published status wording including provisional
  conditions such as "Assessment in progress", administrative appeal wording
  and "at the request of the operator" qualifiers.
* Compare the dated enforcement register against current licence rows by
  explicit licence and company registration numbers; preserve raw enforcement
  wording and flag conflicts for review without overriding register status.
* The registry PDFs publish no domains. Domains are never inferred; separate
  certificate evidence is required before linking a domain to a Curaçao
  licence. (The Article 5.17 LOK certificate-holder list is a list of test labs
  and ADRs, not domain evidence.)
* Stage and validate every run before publishing; failures leave the previous
  published snapshot intact.
* Keep run ID, original URLs, UTC retrieval time, content hash, parser version
  and snapshot reference in a manifest.
* Repeated identical canonical reads update the last-observation time without
  creating duplicate snapshots.

Outputs under ``data/regulatory/curacao/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/curacao_register.json``
    Full joined register index.
``snapshots/<snapshot_id>/curacao_register.txt``
    Human-readable full listing.
``snapshots/<snapshot_id>/manifest.json``
    Per-snapshot manifest copy.
``failed/<run_id>.json``
    Validation/parse/fetch failures (previous snapshot stays published).
``runs.jsonl``
    Append-only run log.

PDF text extraction needs ``pypdf`` (installed in ``company_scrapers/.venv``),
with a ``pdftotext -layout`` fallback when available. The online and
enforcement registers are parsed from plain extraction; the land-based and
certificate-holder tables use layout extraction to preserve columns. Tests and
offline runs can inject already-extracted text and do not need ``pypdf``.
"""
from __future__ import annotations

from Intelligence.bunny_storage import PROJECT_ROOT, upload_paths

import argparse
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
import urllib.error
import urllib.request
from collections import Counter
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

INDEX_SCHEMA = "curacao_register/1"
MANIFEST_SCHEMA = "curacao_refresh_manifest/1"
PARSER_VERSION = "curacao_register_parser/1"
SOURCE_ID = "curacao_cga"
SOURCE_CODE = "CW"
SOURCE_NAME = "Curaçao Gaming Authority (CGA)"
JURISDICTION = "Curaçao"
CGA_REGISTER_URL = "https://www.cga.cw/en/133i348441001"
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/curacao")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0

DOCUMENT_KINDS = (
    "online_gaming",
    "enforcement",
    "land_based",
    "certificates",
)
REQUIRED_DOCUMENT_KINDS = ("online_gaming", "enforcement")
OPTIONAL_DOCUMENT_KINDS = ("land_based", "certificates")
DOCUMENT_EXTRACTION_MODES = {
    "online_gaming": "plain",
    "enforcement": "plain",
    "land_based": "layout",
    "certificates": "layout",
}
DOMAIN_STATUS = "not_published_in_register_pdfs_requires_separate_certificate_evidence"
DOMAIN_LINKING_NOTE = (
    "The CGA register PDFs publish no domains. Do not infer or attach a domain "
    "to a Curaçao licence from this register alone; separate certificate "
    "evidence is required before linking a domain. The Article 5.17 LOK "
    "certificate-holder list contains test labs and ADRs, not domain evidence."
)

_DROP_CHECK_KEYS = (
    "online_gaming_rows",
    "online_gaming_licensees",
    "online_gaming_unique_licences",
    "enforcement_entries",
    "land_based_licences",
    "certificate_holders",
)


class SourceUnavailable(RuntimeError):
    """Raised when CGA source pages or PDFs cannot be fetched/extracted."""


class ValidationError(RuntimeError):
    """Raised when a staged snapshot fails parsing or pre-publish validation."""


class _RateLimited(Exception):
    def __init__(self, retry_after: Optional[float] = None):
        super().__init__("rate_limited")
        self.retry_after = retry_after


class _FetchFailed(Exception):
    pass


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


def _decode_bytes(payload: Any) -> str:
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


def _normalize_licence_number(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _normalize_registration_number(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()


def _normalize_party_name(value: Any) -> str:
    text = _clean_text(value).casefold()
    text = re.sub(r"[^0-9a-zà-ÿ]+", " ", text)
    return _clean_text(text)


_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_LONG_DATE_RE = re.compile(
    r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?)\s+(?P<day>\d{1,2})\s*,\s*(?P<year>\d{4})",
    re.IGNORECASE,
)
_SHORT_DATE_RE = re.compile(
    r"(?P<day>\d{1,2})-(?P<month>[A-Za-z]{3,9})-(?P<year>\d{2}|\d{4})"
)


def _date_from_long_match(match: re.Match, *, context: str = "date") -> str:
    month_name = match.group("month").casefold()
    month = _MONTHS.get(month_name)
    if not month:
        raise ValidationError(f"invalid_date:{context}:{match.group(0)}")
    try:
        return date(
            int(match.group("year")),
            month,
            int(match.group("day")),
        ).isoformat()
    except ValueError as exc:
        raise ValidationError(f"invalid_date:{context}:{match.group(0)}") from exc


def _parse_long_date(value: Any, *, context: str = "date") -> str:
    text = _clean_text(value)
    match = _LONG_DATE_RE.fullmatch(text)
    if not match:
        raise ValidationError(f"invalid_date:{context}:{text}")
    return _date_from_long_match(match, context=context)


def _find_long_date(value: Any, *, context: str = "date") -> Optional[str]:
    text = _clean_text(value)
    match = _LONG_DATE_RE.search(text)
    if not match:
        return None
    return _date_from_long_match(match, context=context)


def _parse_short_date(value: Any, *, context: str = "date") -> str:
    text = _clean_text(value)
    match = _SHORT_DATE_RE.fullmatch(text)
    if not match:
        raise ValidationError(f"invalid_date:{context}:{text}")
    month_name = match.group("month").casefold()
    month = _MONTHS.get(month_name)
    if not month:
        raise ValidationError(f"invalid_date:{context}:{text}")
    year_text = match.group("year")
    year = int(year_text) if len(year_text) == 4 else 2000 + int(year_text)
    try:
        return date(year, month, int(match.group("day"))).isoformat()
    except ValueError as exc:
        raise ValidationError(f"invalid_date:{context}:{text}") from exc


def _extract_source_updated(text: str, kind: str) -> Tuple[str, str]:
    matches = list(re.finditer(r"last\s+updated\s+", text or "", re.IGNORECASE))
    values: List[Tuple[str, str]] = []
    for match in matches:
        date_match = _LONG_DATE_RE.match(text, match.end())
        if not date_match:
            continue
        raw_text = _clean_text(date_match.group(0))
        iso_date = _date_from_long_match(date_match, context=f"{kind}:last_updated")
        values.append((raw_text, iso_date))
    if not values:
        raise ValidationError(f"missing_last_updated:{kind}")
    distinct_dates = {item[1] for item in values}
    if len(distinct_dates) > 1:
        raise ValidationError(
            f"conflicting_last_updated:{kind}:{sorted(distinct_dates)}"
        )
    return values[0]


def _extract_page_count(text: str, kind: str) -> Optional[int]:
    matches = re.findall(r"\bPage\s+(\d+)\s+of\s+(\d+)\b", text or "", re.I)
    if not matches:
        return None
    totals = {int(total) for _page, total in matches}
    if len(totals) != 1:
        raise ValidationError(f"conflicting_page_totals:{kind}:{sorted(totals)}")
    total = next(iter(totals))
    pages = {int(page) for page, _total in matches}
    expected = set(range(1, total + 1))
    if pages != expected:
        missing = sorted(expected - pages)
        extra = sorted(pages - expected)
        raise ValidationError(
            f"incomplete_pagination:{kind}:missing={missing}:extra={extra}"
        )
    return total


def _classify_status(status_text: Any) -> Tuple[str, Optional[str]]:
    """Map published status wording to a stable category while keeping raw text.

    The raw cell is always retained separately as ``status_text``. Unknown or
    amended wording becomes ``other`` rather than being silently discarded.
    """
    text = _clean_text(status_text)
    if not text:
        return "unspecified", None
    lowered = text.casefold()
    if lowered.startswith("revoked") or lowered.startswith("reoked"):
        effective = _find_long_date(text, context="status_effective_date")
        return "revoked", effective
    if lowered.startswith("not extended"):
        return "not_extended", None
    if lowered.startswith("assessment in progress"):
        return "assessment_in_progress", None
    if lowered == "indefinite":
        return "indefinite", None
    if lowered == "expired" or lowered.startswith("expired."):
        if "appeal" in lowered or "re-evaluating" in lowered or "reevaluating" in lowered:
            return "expired_under_administrative_appeal", None
        return "expired", None
    return "other", None


def _is_challenge_page(text: str) -> bool:
    lowered = (text or "").casefold()
    return (
        "<title>just a moment" in lowered
        or "just a moment..." in lowered
        or "enable javascript and cookies to continue" in lowered
        or "attention required! | cloudflare" in lowered
        or ("cf-error-details" in lowered and "cloudflare" in lowered)
        or "verify you are human" in lowered
        or "captcha challenge" in lowered
    )


# ---------------------------------------------------------------------------
# Official page link discovery and PDF text extraction
# ---------------------------------------------------------------------------

class _AnchorCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors: List[Dict[str, str]] = []
        self._current: Optional[Dict[str, Any]] = None

    def handle_starttag(self, tag: str, attrs: Sequence[Tuple[str, Optional[str]]]):
        if tag.lower() != "a":
            return
        attrs_map = {
            str(key).lower(): (value if value is not None else "")
            for key, value in attrs
        }
        self._current = {
            "href": attrs_map.get("href", ""),
            "text": [],
            "title": attrs_map.get("title", ""),
        }

    def handle_data(self, data: str):
        if self._current is not None and data:
            self._current["text"].append(data)

    def handle_endtag(self, tag: str):
        if tag.lower() != "a" or self._current is None:
            return
        label = _clean_text(
            " ".join(self._current.get("text") or [])
            or self._current.get("title")
            or ""
        )
        href = _clean_text(self._current.get("href"))
        if href:
            self.anchors.append({"href": href, "label": label})
        self._current = None


def _classify_pdf_link(label: str, url: str) -> Optional[str]:
    parsed = urlsplit(url)
    filename = parsed.path.rsplit("/", 1)[-1]
    haystack = f"{label} {filename} {parsed.path}".casefold()
    compact = re.sub(r"[^a-z0-9]+", " ", haystack)
    if "enforcement" in haystack:
        return "enforcement"
    if (
        "certificate" in haystack
        or "list_of_certificates" in haystack
        or "art_517" in haystack
        or "art-517" in haystack
    ):
        return "certificates"
    if (
        "landbased" in compact
        or "land based" in compact
        or "land_based" in haystack
        or ("casino" in compact and "registry" in compact)
    ):
        return "land_based"
    if "online" in compact or re.search(r"(^|[^a-z])ogl([^a-z]|$)", haystack):
        return "online_gaming"
    return None


def discover_curacao_pdf_links(
    html_payload: Any,
    *,
    base_url: str = CGA_REGISTER_URL,
) -> Dict[str, str]:
    """Discover the current dated CGA registry PDF links from the official page."""
    html_text = _decode_bytes(html_payload)
    if not html_text.strip():
        raise ValidationError("invalid_register_page:empty_payload")
    collector = _AnchorCollector()
    collector.feed(html_text)
    collector.close()
    links: Dict[str, str] = {}
    for anchor in collector.anchors:
        href = anchor["href"]
        if not href:
            continue
        resolved = urljoin(base_url, href)
        parsed = urlsplit(resolved)
        if parsed.scheme not in {"http", "https"}:
            continue
        if not parsed.path.casefold().endswith(".pdf"):
            continue
        kind = _classify_pdf_link(anchor["label"], resolved)
        if kind and kind not in links:
            links[kind] = resolved
    return links


def _extract_pdf_text(
    pdf_bytes: bytes,
    *,
    layout: bool = False,
) -> Tuple[str, int]:
    """Extract PDF text via pypdf, with pdftotext -layout as a fallback."""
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
            return "\n".join(parts), len(reader.pages)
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
# PDF table parsers
# ---------------------------------------------------------------------------

def _is_online_artifact_line(line: str) -> bool:
    cleaned = _clean_text(line)
    if not cleaned:
        return True
    if cleaned == "===PAGE===":
        return True
    if cleaned.casefold().startswith("last updated "):
        return True
    if cleaned.startswith("Curaçao Gaming Authority") and "Online Gaming License Registry" in cleaned:
        return True
    if cleaned.startswith("Licenses Granted under the New Online Gaming Policy"):
        return True
    if cleaned == "# License number Licensee Company type Company registration number Issued Expires Status license":
        return True
    return False


def _online_header_matches(line: str) -> bool:
    lowered = _clean_text(line).casefold()
    if not lowered.startswith("#"):
        return False
    required = (
        "license number",
        "licensee",
        "company type",
        "company registration number",
        "issued",
        "expires",
        "status",
    )
    return all(token in lowered for token in required)


def _looks_like_online_row(line: str) -> Optional[re.Match]:
    return re.match(
        r"^(?P<index>\d+)\s+(?P<licence>(?:OGL|CGA)/\S+)\s+(?P<rest>.+)$",
        _clean_text(line),
        re.IGNORECASE,
    )


def _parse_online_row_rest(rest: str, *, row_index: int, licence: str) -> Dict[str, Any]:
    cleaned = _clean_text(rest)
    match = re.match(
        r"^(?P<name>.+?)\s+(?P<company_type>B2B|B2C)\s+(?P<registration>\d+)\s+"
        r"(?P<issued>\d{1,2}-[A-Za-z]{3,9}-\d{2,4})(?P<tail>.*)$",
        cleaned,
        re.IGNORECASE,
    )
    if not match:
        raise ValidationError(
            f"malformed_online_row:{row_index}:{cleaned[:140]}"
        )
    name = _clean_text(match.group("name"))
    company_type = match.group("company_type").upper()
    registration = match.group("registration")
    issued_text = match.group("issued")
    issued_date = _parse_short_date(
        issued_text, context=f"online_gaming:{row_index}:issued"
    )
    tail = _clean_text(match.group("tail"))
    expires_text: Optional[str] = None
    expires_date: Optional[str] = None
    status_text = ""
    if tail:
        expiry_match = re.match(
            r"^(?P<expires>N/A|\d{1,2}-[A-Za-z]{3,9}-\d{2,4})(?:\s+(?P<status>.*))?$",
            tail,
            re.IGNORECASE,
        )
        if expiry_match:
            expires_text = expiry_match.group("expires")
            if expires_text.upper() != "N/A":
                expires_date = _parse_short_date(
                    expires_text, context=f"online_gaming:{row_index}:expires"
                )
            status_text = _clean_text(expiry_match.group("status"))
        else:
            # Renewed/revoked rows can omit the expiry cell; the remaining
            # cell is the published status wording.
            status_text = tail
    licence_number = _normalize_licence_number(licence)
    if not re.fullmatch(r"(?:OGL|CGA)/\d{4}/\d+/\d+", licence_number):
        raise ValidationError(
            f"invalid_licence_number:online_gaming:{row_index}:{licence}"
        )
    if not name:
        raise ValidationError(f"empty_licensee_name:online_gaming:{row_index}")
    status, effective_date = _classify_status(status_text)
    return {
        "row_index": row_index,
        "licence_number": licence_number,
        "licence_number_raw": _clean_text(licence),
        "licensee_name": name,
        "company_type": company_type,
        "company_registration_number": registration,
        "company_registration_number_normalized": _normalize_registration_number(
            registration
        ),
        "issued_text": issued_text,
        "issued_date": issued_date,
        "expires_text": expires_text,
        "expires_date": expires_date,
        "status_text": status_text,
        "status": status,
        "status_effective_date": effective_date,
        "source_document": "online_gaming",
        "enforcement_matches": [],
    }


def parse_curacao_online_gaming_text(text: str) -> Dict[str, Any]:
    """Parse the CGA online gaming licence registry plain PDF extraction."""
    raw_text = _decode_bytes(text)
    if not raw_text.strip():
        raise ValidationError("invalid_online_gaming:empty_text")
    updated_text, updated_date = _extract_source_updated(raw_text, "online_gaming")
    page_count = _extract_page_count(raw_text, "online_gaming")

    lines = raw_text.splitlines()
    header_index: Optional[int] = None
    for index, line in enumerate(lines):
        if _online_header_matches(line):
            header_index = index
            break
    if header_index is None:
        raise ValidationError(
            "missing_headers:online_gaming:License number|Licensee|Company type|"
            "Company registration number|Issued|Expires|Status license"
        )

    raw_rows: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in lines[header_index + 1:]:
        if _is_online_artifact_line(line):
            continue
        row_match = _looks_like_online_row(line)
        if row_match:
            expected_index = len(raw_rows) + 1 + (1 if current is not None else 0)
            row_index = int(row_match.group("index"))
            if row_index != expected_index:
                raise ValidationError(
                    f"non_sequential_row_index:online_gaming:"
                    f"expected={expected_index}:got={row_index}"
                )
            if current is not None:
                raw_rows.append(current)
            current = {
                "row_index": row_index,
                "licence": row_match.group("licence"),
                "rest": _clean_text(row_match.group("rest")),
            }
        elif current is not None:
            current["rest"] = _clean_text(current["rest"] + " " + line)
        else:
            raise ValidationError(
                f"unexpected_line:online_gaming:{_clean_text(line)[:140]}"
            )
    if current is not None:
        raw_rows.append(current)
    if not raw_rows:
        raise ValidationError("empty_table:online_gaming")

    rows = [
        _parse_online_row_rest(
            item["rest"],
            row_index=item["row_index"],
            licence=item["licence"],
        )
        for item in raw_rows
    ]
    return {
        "rows": rows,
        "source_updated_text": updated_text,
        "source_updated_date": updated_date,
        "page_count": page_count,
    }


def _is_enforcement_artifact_line(line: str) -> bool:
    cleaned = _clean_text(line)
    if not cleaned:
        return True
    if cleaned == "===PAGE===":
        return True
    if cleaned.casefold().startswith("last updated "):
        return True
    if cleaned.casefold() == "enforcement register":
        return True
    return False


def _find_enforcement_header(lines: Sequence[str]) -> int:
    """Return the index of the last line making up the (possibly wrapped) header."""
    for index, line in enumerate(lines):
        lowered = _clean_text(line).casefold()
        if "license number" not in lowered or "licensee" not in lowered:
            continue
        combined = lowered
        last_index = index
        for offset in range(index + 1, min(len(lines), index + 5)):
            candidate = _clean_text(lines[offset])
            if candidate:
                combined = combined + " " + candidate.casefold()
                last_index = offset
            if (
                "company" in combined
                and "registration" in combined
                and "effective from" in combined
                and "status" in combined
            ):
                return last_index
        raise ValidationError(
            "missing_headers:enforcement:License number|Licensee|Company registration|"
            "Effective From|Status"
        )
    raise ValidationError(
        "missing_headers:enforcement:License number|Licensee|Company registration|"
        "Effective From|Status"
    )


def _parse_enforcement_row_rest(rest: str, *, row_index: int, licence: str) -> Dict[str, Any]:
    cleaned = _clean_text(rest)
    date_match = _LONG_DATE_RE.search(cleaned)
    if not date_match:
        raise ValidationError(
            f"malformed_enforcement_row:{row_index}:missing_effective_date:{cleaned[:140]}"
        )
    prefix = _clean_text(cleaned[:date_match.start()])
    effective_text = _clean_text(date_match.group(0))
    status_text = _clean_text(cleaned[date_match.end():])
    prefix_match = re.match(r"^(?P<name>.+?)\s+(?P<registration>\d+)$", prefix)
    if not prefix_match or not status_text:
        raise ValidationError(
            f"malformed_enforcement_row:{row_index}:{cleaned[:140]}"
        )
    name = _clean_text(prefix_match.group("name"))
    registration = prefix_match.group("registration")
    licence_number = _normalize_licence_number(licence)
    if not (
        re.fullmatch(r"(?:OGL|CGA)/\d{4}/\d+/\d+", licence_number)
        or re.fullmatch(r"(?:CV|VCV)/\d+(?:/\d+)*", licence_number)
    ):
        raise ValidationError(
            f"invalid_licence_number:enforcement:{row_index}:{licence}"
        )
    effective_date = _date_from_long_match(
        date_match, context=f"enforcement:{row_index}:effective_from"
    )
    status, status_effective_date = _classify_status(status_text)
    return {
        "row_index": row_index,
        "licence_number": licence_number,
        "licence_number_raw": _clean_text(licence),
        "licensee_name": name,
        "company_registration_number": registration,
        "company_registration_number_normalized": _normalize_registration_number(
            registration
        ),
        "effective_from_text": effective_text,
        "effective_from_date": effective_date,
        "status_text": status_text,
        "status": status,
        "status_effective_date": status_effective_date,
        "source_document": "enforcement",
        "matches": [],
    }


def parse_curacao_enforcement_text(text: str) -> Dict[str, Any]:
    """Parse the CGA enforcement register plain PDF extraction."""
    raw_text = _decode_bytes(text)
    if not raw_text.strip():
        raise ValidationError("invalid_enforcement:empty_text")
    updated_text, updated_date = _extract_source_updated(raw_text, "enforcement")
    page_count = _extract_page_count(raw_text, "enforcement")
    lines = raw_text.splitlines()
    header_end = _find_enforcement_header(lines)

    raw_rows: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in lines[header_end + 1:]:
        if _is_enforcement_artifact_line(line):
            continue
        row_match = re.match(
            r"^(?P<index>\d+)\.\s*(?P<licence>(?:OGL|CGA|VCV|CV)/\S+)\s+(?P<rest>.+)$",
            _clean_text(line),
            re.IGNORECASE,
        )
        if row_match:
            expected_index = len(raw_rows) + 1 + (1 if current is not None else 0)
            row_index = int(row_match.group("index"))
            if row_index != expected_index:
                raise ValidationError(
                    f"non_sequential_row_index:enforcement:"
                    f"expected={expected_index}:got={row_index}"
                )
            if current is not None:
                raw_rows.append(current)
            current = {
                "row_index": row_index,
                "licence": row_match.group("licence"),
                "rest": _clean_text(row_match.group("rest")),
            }
        elif current is not None:
            current["rest"] = _clean_text(current["rest"] + " " + line)
        else:
            raise ValidationError(
                f"unexpected_line:enforcement:{_clean_text(line)[:140]}"
            )
    if current is not None:
        raw_rows.append(current)
    if not raw_rows:
        raise ValidationError("empty_table:enforcement")

    entries = [
        _parse_enforcement_row_rest(
            item["rest"],
            row_index=item["row_index"],
            licence=item["licence"],
        )
        for item in raw_rows
    ]
    return {
        "entries": entries,
        "source_updated_text": updated_text,
        "source_updated_date": updated_date,
        "page_count": page_count,
    }


def _layout_segments(line: str) -> List[Tuple[int, str]]:
    """Split a pypdf layout line on runs of two or more spaces."""
    return [
        (match.start(), match.group(0).strip())
        for match in re.finditer(r"\S+(?: \S+)*", line or "")
        if match.group(0).strip()
    ]


def _layout_column_index(position: int, starts: Sequence[int]) -> int:
    """Assign a layout segment to the rightmost header at/before its position."""
    selected = 0
    for index, start in enumerate(starts):
        if position >= max(0, start - 2):
            selected = index
        else:
            break
    return selected


def _find_layout_header(
    lines: Sequence[str],
    *,
    kind: str,
    labels: Sequence[Tuple[str, str]],
    detected_tokens: Sequence[str],
) -> Tuple[int, List[int]]:
    """Locate a layout header line and the exact start position of each label."""
    for line_index, line in enumerate(lines):
        lowered = _clean_text(line).casefold()
        if not all(token.casefold() in lowered for token in detected_tokens):
            continue
        starts: List[int] = []
        cursor = 0
        for _field, pattern_text in labels:
            pattern = re.compile(
                r"(?<![A-Za-z])" + pattern_text + r"(?![A-Za-z])",
                re.IGNORECASE,
            )
            match = pattern.search(line, cursor)
            if not match:
                raise ValidationError(
                    f"missing_headers:{kind}:{pattern_text}"
                )
            starts.append(match.start())
            cursor = match.end()
        return line_index, starts
    tokens = "|".join(token for token in detected_tokens)
    raise ValidationError(f"missing_headers:{kind}:{tokens}")


def _is_land_based_artifact_line(line: str) -> bool:
    cleaned = _clean_text(line)
    if not cleaned:
        return True
    if cleaned == "===PAGE===":
        return True
    if cleaned.casefold().startswith("last updated "):
        return True
    if "Land - Based Casinos License Registry" in cleaned:
        return True
    return False


def parse_curacao_land_based_text(text: str) -> Dict[str, Any]:
    """Parse the CGA land-based casinos registry layout PDF extraction."""
    raw_text = _decode_bytes(text)
    if not raw_text.strip():
        raise ValidationError("invalid_land_based:empty_text")
    updated_text, updated_date = _extract_source_updated(raw_text, "land_based")
    page_count = _extract_page_count(raw_text, "land_based")
    labels = (
        ("licence_number", r"Licensee\s+number"),
        ("licensee_name", r"Licensee"),
        ("casino_operator", r"Casino\s*-\s*Operator"),
        ("hotel_name", r"Hotel\s+name"),
        ("casino_name", r"Casino\s+Name"),
        ("issued", r"Issued"),
        ("expires", r"Expires"),
        ("status", r"Status"),
    )
    lines = raw_text.splitlines()
    header_index, starts = _find_layout_header(
        lines,
        kind="land_based",
        labels=labels,
        detected_tokens=(
            "Licensee number",
            "Licensee",
            "Casino - Operator",
            "Hotel name",
            "Casino Name",
            "Issued",
            "Expires",
            "Status",
        ),
    )

    raw_rows: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in lines[header_index + 1:]:
        if _is_land_based_artifact_line(line):
            continue
        segments = _layout_segments(line)
        if not segments:
            continue
        first_position, first_text = segments[0]
        is_new_row = (
            re.fullmatch(r"(?:CV|VCV)/\S+", first_text, re.IGNORECASE) is not None
            and _layout_column_index(first_position, starts) == 0
        )
        if is_new_row:
            if current is not None:
                raw_rows.append(current)
            current = {
                "licence_number": _normalize_licence_number(first_text),
                "licence_number_raw": _clean_text(first_text),
                "columns": [[] for _ in labels],
            }
        elif current is None:
            raise ValidationError(
                f"unexpected_line:land_based:{_clean_text(line)[:140]}"
            )
        for position, segment in segments:
            column_index = _layout_column_index(position, starts)
            current["columns"][column_index].append(segment)
    if current is not None:
        raw_rows.append(current)
    if not raw_rows:
        raise ValidationError("empty_table:land_based")

    rows: List[Dict[str, Any]] = []
    for position_index, item in enumerate(raw_rows, 1):
        values = [_clean_text(" ".join(parts)) for parts in item["columns"]]
        licence_number = item["licence_number"]
        if not re.fullmatch(r"(?:CV|VCV)/\d+(?:/\d+)*", licence_number):
            raise ValidationError(
                f"invalid_licence_number:land_based:{position_index}:"
                f"{item['licence_number_raw']}"
            )
        if not values[1]:
            raise ValidationError(
                f"empty_licensee_name:land_based:{position_index}"
            )
        issued_text = values[5]
        expires_text = values[6]
        issued_date = _parse_long_date(
            issued_text, context=f"land_based:{position_index}:issued"
        )
        expires_date = _parse_long_date(
            expires_text, context=f"land_based:{position_index}:expires"
        )
        status_text = values[7]
        status, status_effective_date = _classify_status(status_text)
        rows.append({
            "row_index": position_index,
            "licence_number": licence_number,
            "licence_number_raw": _clean_text(item["licence_number_raw"]),
            "licensee_name": values[1],
            "casino_operator": values[2],
            "hotel_name": values[3],
            "casino_name": values[4],
            "company_registration_number": None,
            "issued_text": issued_text,
            "issued_date": issued_date,
            "expires_text": expires_text,
            "expires_date": expires_date,
            "status_text": status_text,
            "status": status,
            "status_effective_date": status_effective_date,
            "domains": [],
            "domain_status": DOMAIN_STATUS,
            "source_document": "land_based",
            "enforcement_matches": [],
        })
    return {
        "rows": rows,
        "source_updated_text": updated_text,
        "source_updated_date": updated_date,
        "page_count": page_count,
    }


def _is_certificate_artifact_line(line: str) -> bool:
    cleaned = _clean_text(line)
    if not cleaned:
        return True
    if cleaned == "===PAGE===":
        return True
    if cleaned.casefold().startswith("last updated "):
        return True
    if cleaned.startswith("List of Certificate Holders"):
        return True
    return False


def parse_curacao_certificates_text(text: str) -> Dict[str, Any]:
    """Parse the CGA Article 5.17 LOK certificate-holder layout PDF extraction."""
    raw_text = _decode_bytes(text)
    if not raw_text.strip():
        raise ValidationError("invalid_certificates:empty_text")
    updated_text, updated_date = _extract_source_updated(raw_text, "certificates")
    page_count = _extract_page_count(raw_text, "certificates")
    labels = (
        ("certificate_number", r"Certificate\s+number"),
        ("certificate_holder", r"Certificate\s+holder"),
        ("purpose_text", r"Purpose:?"),
        ("effective_from", r"Effective\s+From:?"),
        ("expires_on", r"Expires\s+on:?"),
    )
    lines = raw_text.splitlines()
    header_index, starts = _find_layout_header(
        lines,
        kind="certificates",
        labels=labels,
        detected_tokens=(
            "Certificate number",
            "Certificate holder",
            "Purpose",
            "Effective From",
            "Expires on",
        ),
    )

    raw_rows: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in lines[header_index + 1:]:
        if _is_certificate_artifact_line(line):
            continue
        row_match = re.match(r"^\s*(?P<index>\d+)\.\s*", line)
        if row_match:
            expected_index = len(raw_rows) + 1 + (1 if current is not None else 0)
            row_index = int(row_match.group("index"))
            if row_index != expected_index:
                raise ValidationError(
                    f"non_sequential_row_index:certificates:"
                    f"expected={expected_index}:got={row_index}"
                )
            if current is not None:
                raw_rows.append(current)
            current = {
                "row_index": row_index,
                "columns": [[] for _ in labels],
            }
            masked = (" " * row_match.end()) + line[row_match.end():]
        elif current is not None:
            masked = line
        else:
            raise ValidationError(
                f"unexpected_line:certificates:{_clean_text(line)[:140]}"
            )
        for position, segment in _layout_segments(masked):
            column_index = _layout_column_index(position, starts)
            current["columns"][column_index].append(segment)
    if current is not None:
        raw_rows.append(current)
    if not raw_rows:
        raise ValidationError("empty_table:certificates")

    rows: List[Dict[str, Any]] = []
    for item in raw_rows:
        values = [_clean_text(" ".join(parts)) for parts in item["columns"]]
        certificate_raw = values[0]
        certificate_number = re.sub(r"\s+", "", certificate_raw).upper()
        if not re.fullmatch(r"CGA/[A-Z0-9]+/\d{4}/\d+", certificate_number):
            raise ValidationError(
                f"invalid_certificate_number:certificates:{item['row_index']}:"
                f"{certificate_raw}"
            )
        holder = values[1]
        purpose_text = values[2]
        if not holder:
            raise ValidationError(
                f"empty_certificate_holder:certificates:{item['row_index']}"
            )
        if not purpose_text:
            raise ValidationError(
                f"empty_purpose:certificates:{item['row_index']}"
            )
        effective_text = values[3]
        expires_text = values[4]
        effective_date = _parse_long_date(
            effective_text, context=f"certificates:{item['row_index']}:effective_from"
        )
        expires_date = _parse_long_date(
            expires_text, context=f"certificates:{item['row_index']}:expires_on"
        )
        purpose_lower = purpose_text.casefold()
        if "test" in purpose_lower:
            purpose = "test_labs"
        elif "dispute" in purpose_lower or "adr" in purpose_lower:
            purpose = "alternative_dispute_resolution"
        else:
            purpose = "other"
        rows.append({
            "row_index": item["row_index"],
            "certificate_number": certificate_number,
            "certificate_number_raw": certificate_raw,
            "certificate_holder": holder,
            "purpose_text": purpose_text,
            "purpose": purpose,
            "effective_from_text": effective_text,
            "effective_from_date": effective_date,
            "expires_on_text": expires_text,
            "expires_on_date": expires_date,
            "domain_evidence": False,
            "source_document": "certificates",
        })
    return {
        "rows": rows,
        "source_updated_text": updated_text,
        "source_updated_date": updated_date,
        "page_count": page_count,
    }


# ---------------------------------------------------------------------------
# Source payload normalization, canonical hashing and joined index
# ---------------------------------------------------------------------------

def _document_text_and_meta(
    kind: str,
    entry: Any,
    *,
    links: Dict[str, Any],
) -> Tuple[str, Dict[str, Any], Optional[bytes]]:
    if isinstance(entry, str):
        entry = {"text": entry}
    elif isinstance(entry, (bytes, bytearray)):
        entry = {"pdf_bytes": bytes(entry)}
    if not isinstance(entry, dict):
        raise ValidationError(f"invalid_document_entry:{kind}")
    raw_bytes: Optional[bytes] = None
    extracted_page_count: Optional[int] = None
    pdf_value = entry.get("pdf_bytes")
    if pdf_value is None:
        pdf_value = entry.get("bytes")
    if pdf_value is not None:
        if not isinstance(pdf_value, (bytes, bytearray)):
            raise ValidationError(f"invalid_pdf_bytes:{kind}")
        raw_bytes = bytes(pdf_value)
    if entry.get("text") is not None:
        text = _decode_bytes(entry.get("text"))
        extraction_mode = _clean_text(entry.get("extraction_mode")) or "provided_text"
    elif raw_bytes is not None:
        extraction_mode = (
            _clean_text(entry.get("extraction_mode"))
            or DOCUMENT_EXTRACTION_MODES[kind]
        )
        text, extracted_page_count = _extract_pdf_text(
            raw_bytes, layout=extraction_mode == "layout"
        )
    else:
        raise ValidationError(f"missing_document_text:{kind}")
    if not _clean_text(text):
        raise ValidationError(f"empty_document_text:{kind}")

    link_entry = links.get(kind)
    if isinstance(link_entry, dict):
        link_url = _clean_text(link_entry.get("url"))
    else:
        link_url = _clean_text(link_entry)
    url = _clean_text(entry.get("url")) or link_url
    sha256 = _clean_text(entry.get("sha256")).lower()
    if not sha256 and raw_bytes is not None:
        sha256 = _sha256_bytes(raw_bytes)
    byte_length = entry.get("byte_length")
    if byte_length is None and raw_bytes is not None:
        byte_length = len(raw_bytes)
    try:
        byte_length_int = int(byte_length) if byte_length is not None else None
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid_byte_length:{kind}") from exc
    page_count = entry.get("page_count")
    if page_count is None:
        page_count = extracted_page_count
    try:
        page_count_int = int(page_count) if page_count is not None else None
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid_page_count:{kind}") from exc
    meta = {
        "kind": kind,
        "url": url or None,
        "sha256": sha256 or None,
        "byte_length": byte_length_int,
        "page_count": page_count_int,
        "extraction_mode": extraction_mode,
    }
    return text, meta, raw_bytes


def parse_curacao_source_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Parse a raw CGA fetch bundle into normalized source components.

    The bundle shape is::

        {
          "register_page": optional HTML,
          "pdf_links": {kind: url},
          "documents": {
            "online_gaming": {"url": ..., "text": ..., "sha256": ...},
            "enforcement": {...},
            "land_based": {...},       # optional
            "certificates": {...}      # optional
          }
        }

    A document entry may provide pre-extracted ``text`` or raw ``pdf_bytes``.
    The required documents are ``online_gaming`` and ``enforcement``; missing
    optional land-based/certificate documents are retained as warnings.
    """
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    links_raw = payload.get("pdf_links")
    links: Dict[str, Any] = dict(links_raw) if isinstance(links_raw, dict) else {}
    if not links and payload.get("register_page") is not None:
        try:
            links = discover_curacao_pdf_links(payload.get("register_page"))
        except ValidationError:
            links = {}
    documents_raw = payload.get("documents")
    if documents_raw is None:
        documents_raw = {}
    if not isinstance(documents_raw, dict):
        raise ValidationError("invalid_payload:documents")

    warnings: List[str] = []
    parsed_by_kind: Dict[str, Optional[Dict[str, Any]]] = {}
    documents: Dict[str, Dict[str, Any]] = {}
    parsers: Dict[str, Callable[[str], Dict[str, Any]]] = {
        "online_gaming": parse_curacao_online_gaming_text,
        "enforcement": parse_curacao_enforcement_text,
        "land_based": parse_curacao_land_based_text,
        "certificates": parse_curacao_certificates_text,
    }
    for kind in DOCUMENT_KINDS:
        entry = documents_raw.get(kind)
        if entry is None:
            if kind in REQUIRED_DOCUMENT_KINDS:
                raise ValidationError(f"missing_document:{kind}")
            warnings.append(f"optional_document_missing:{kind}")
            parsed_by_kind[kind] = None
            continue
        text, meta, _ = _document_text_and_meta(kind, entry, links=links)
        parsed = parsers[kind](text)
        parsed_pages = parsed.get("page_count")
        meta_page_count = meta.get("page_count")
        if (
            parsed_pages is not None
            and meta_page_count is not None
            and int(parsed_pages) != int(meta_page_count)
        ):
            raise ValidationError(
                f"page_count_mismatch:{kind}:parsed={parsed_pages}:metadata={meta_page_count}"
            )
        if meta_page_count is None and parsed_pages is not None:
            meta["page_count"] = int(parsed_pages)
        meta["source_updated_text"] = parsed["source_updated_text"]
        meta["source_updated_date"] = parsed["source_updated_date"]
        documents[kind] = meta
        parsed_by_kind[kind] = parsed

    for kind in sorted(set(documents_raw) - set(DOCUMENT_KINDS)):
        warnings.append(f"unknown_document:{kind}")

    return {
        "documents": documents,
        "online_gaming": parsed_by_kind.get("online_gaming"),
        "enforcement": parsed_by_kind.get("enforcement"),
        "land_based": parsed_by_kind.get("land_based"),
        "certificates": parsed_by_kind.get("certificates"),
        "warnings": sorted(set(warnings)),
    }


def _source_rows(source: Dict[str, Any], kind: str) -> List[Dict[str, Any]]:
    parsed = source.get(kind)
    if not isinstance(parsed, dict):
        return []
    if kind == "enforcement":
        return list(parsed.get("entries") or [])
    return list(parsed.get("rows") or [])


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    document_dates = {
        kind: {
            "source_updated_date": (documents.get(kind) or {}).get("source_updated_date")
        }
        for kind in DOCUMENT_KINDS
        if kind in documents
    }
    return {
        "documents": document_dates,
        "online_gaming": _source_rows(source, "online_gaming"),
        "enforcement": _source_rows(source, "enforcement"),
        "land_based": _source_rows(source, "land_based"),
        "certificates": _source_rows(source, "certificates"),
    }


def compute_curacao_content_hash(
    source: Dict[str, Any],
) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        "documents": _sha256_json(bundle["documents"]),
        "online_gaming": _sha256_json(bundle["online_gaming"]),
        "enforcement": _sha256_json(bundle["enforcement"]),
        "land_based": _sha256_json(bundle["land_based"]),
        "certificates": _sha256_json(bundle["certificates"]),
    }
    return _sha256_json(bundle), component_hashes


def _enforcement_conflicts(
    entry: Dict[str, Any],
    row: Dict[str, Any],
    *,
    register: str,
    match_basis: Sequence[str],
    initial_conflicts: Iterable[str] = (),
) -> List[str]:
    conflicts = set(initial_conflicts)
    if _normalize_party_name(entry.get("licensee_name")) != _normalize_party_name(
        row.get("licensee_name")
    ):
        conflicts.add("licensee_name_mismatch")
    if register == "online_gaming":
        entry_reg = entry.get("company_registration_number_normalized") or ""
        row_reg = row.get("company_registration_number_normalized") or ""
        if entry_reg and row_reg and entry_reg != row_reg:
            conflicts.add("company_registration_number_mismatch")
    entry_status = entry.get("status")
    row_status = row.get("status")
    if entry_status != row_status:
        conflicts.add("status_conflict")
    elif entry_status in {"revoked", "not_extended"}:
        if (
            entry.get("effective_from_date")
            and not row.get("status_effective_date")
        ):
            conflicts.add("register_status_effective_date_missing")

    entry_date = entry.get("effective_from_date")
    row_effective = row.get("status_effective_date")
    if entry_date and row_effective and entry_date != row_effective:
        conflicts.add("effective_date_mismatch")
    issued_date = row.get("issued_date")
    expires_date = row.get("expires_date")
    if entry_date and issued_date and entry_date < issued_date:
        conflicts.add("effective_before_issued")
    if entry_date and expires_date and entry_date > expires_date:
        conflicts.add("effective_after_expiry")
    return sorted(conflicts)


def _match_summary(
    entry: Dict[str, Any],
    *,
    match_basis: Sequence[str],
    conflicts: Sequence[str],
) -> Dict[str, Any]:
    return {
        "enforcement_row_index": entry["row_index"],
        "licence_number": entry["licence_number"],
        "effective_from_text": entry["effective_from_text"],
        "effective_from_date": entry["effective_from_date"],
        "status_text": entry["status_text"],
        "status": entry["status"],
        "match_basis": list(match_basis),
        "conflicts": list(conflicts),
        "review_required": bool(conflicts),
    }


def build_curacao_index(source: Dict[str, Any]) -> Dict[str, Any]:
    online_rows = [
        copy.deepcopy(item) for item in _source_rows(source, "online_gaming")
    ]
    enforcement_entries = [
        copy.deepcopy(item) for item in _source_rows(source, "enforcement")
    ]
    land_rows = [
        copy.deepcopy(item) for item in _source_rows(source, "land_based")
    ]
    certificate_rows = [
        copy.deepcopy(item) for item in _source_rows(source, "certificates")
    ]
    for row in online_rows:
        row["enforcement_matches"] = []
    for row in land_rows:
        row["enforcement_matches"] = []
    for entry in enforcement_entries:
        entry["matches"] = []
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])

    online_by_licence: Dict[str, List[Dict[str, Any]]] = {}
    online_by_registration: Dict[str, List[Dict[str, Any]]] = {}
    for row in online_rows:
        online_by_licence.setdefault(row["licence_number"], []).append(row)
        online_by_registration.setdefault(
            row["company_registration_number_normalized"], []
        ).append(row)
    land_by_licence: Dict[str, List[Dict[str, Any]]] = {}
    for row in land_rows:
        land_by_licence.setdefault(row["licence_number"], []).append(row)

    for entry in enforcement_entries:
        matches: List[Dict[str, Any]] = []
        licence = entry["licence_number"]
        registration = entry.get("company_registration_number_normalized") or ""
        online_licence_matches = online_by_licence.get(licence, [])
        if online_licence_matches:
            for row in online_licence_matches:
                basis = ["licence_number"]
                initial: List[str] = []
                if registration and row.get("company_registration_number_normalized"):
                    if registration == row["company_registration_number_normalized"]:
                        basis.append("company_registration_number")
                    else:
                        initial.append("company_registration_number_mismatch")
                conflicts = _enforcement_conflicts(
                    entry,
                    row,
                    register="online_gaming",
                    match_basis=basis,
                    initial_conflicts=initial,
                )
                match = {
                    "register": "online_gaming",
                    "row_index": row["row_index"],
                    "licence_number": row["licence_number"],
                    "licensee_name": row["licensee_name"],
                    "company_registration_number": row.get(
                        "company_registration_number"
                    ),
                    "match_basis": basis,
                    "conflicts": conflicts,
                    "review_required": bool(conflicts),
                }
                matches.append(match)
                row["enforcement_matches"].append(
                    _match_summary(entry, match_basis=basis, conflicts=conflicts)
                )
        elif (
            not licence.startswith(("CV/", "VCV/"))
            and registration
            and online_by_registration.get(registration)
        ):
            for row in online_by_registration[registration]:
                basis = ["company_registration_number"]
                conflicts = _enforcement_conflicts(
                    entry,
                    row,
                    register="online_gaming",
                    match_basis=basis,
                    initial_conflicts=["licence_number_mismatch"],
                )
                match = {
                    "register": "online_gaming",
                    "row_index": row["row_index"],
                    "licence_number": row["licence_number"],
                    "licensee_name": row["licensee_name"],
                    "company_registration_number": row.get(
                        "company_registration_number"
                    ),
                    "match_basis": basis,
                    "conflicts": conflicts,
                    "review_required": bool(conflicts),
                }
                matches.append(match)
                row["enforcement_matches"].append(
                    _match_summary(entry, match_basis=basis, conflicts=conflicts)
                )

        for row in land_by_licence.get(licence, []):
            basis = ["licence_number"]
            conflicts = _enforcement_conflicts(
                entry,
                row,
                register="land_based",
                match_basis=basis,
            )
            match = {
                "register": "land_based",
                "row_index": row["row_index"],
                "licence_number": row["licence_number"],
                "licensee_name": row["licensee_name"],
                "company_registration_number": None,
                "match_basis": basis,
                "conflicts": conflicts,
                "review_required": bool(conflicts),
            }
            matches.append(match)
            row["enforcement_matches"].append(
                _match_summary(entry, match_basis=basis, conflicts=conflicts)
            )

        entry["matches"] = matches
        entry["review_required"] = any(item["conflicts"] for item in matches)
        if not matches:
            entry["match_status"] = "unmatched"
        elif entry["review_required"]:
            entry["match_status"] = "matched_with_conflicts"
        else:
            entry["match_status"] = "matched"
        entry["register_status_overridden"] = False

    licensees_by_registration: Dict[str, List[Dict[str, Any]]] = {}
    for row in online_rows:
        licensees_by_registration.setdefault(
            row["company_registration_number_normalized"], []
        ).append(row)

    licensees: List[Dict[str, Any]] = []
    for registration in sorted(licensees_by_registration):
        rows = sorted(
            licensees_by_registration[registration],
            key=lambda item: item["row_index"],
        )
        names: List[str] = []
        for row in rows:
            if row["licensee_name"] not in names:
                names.append(row["licensee_name"])
        canonical_name = names[0]
        licensee = {
            "company_registration_number": rows[0]["company_registration_number"],
            "company_registration_number_normalized": registration,
            "licensee_name": canonical_name,
            "licensee_name_variants": sorted(set(names)),
            "company_types": sorted({row["company_type"] for row in rows}),
            "domains": [],
            "domain_status": DOMAIN_STATUS,
            "licences": rows,
        }
        licensees.append(licensee)
    licensees.sort(
        key=lambda item: (
            str(item["licensee_name"]).casefold(),
            item["company_registration_number_normalized"],
        )
    )

    documents_by_kind = {
        kind: documents[kind] for kind in DOCUMENT_KINDS if kind in documents
    }
    status_counts = {
        "online_gaming": dict(sorted(Counter(
            row["status"] for row in online_rows
        ).items())),
        "enforcement": dict(sorted(Counter(
            entry["status"] for entry in enforcement_entries
        ).items())),
        "land_based": dict(sorted(Counter(
            row["status"] for row in land_rows
        ).items())),
    }
    counts = {
        "online_gaming_rows": len(online_rows),
        "online_gaming_licensees": len(licensees),
        "online_gaming_unique_licences": len({
            row["licence_number"] for row in online_rows
        }),
        "online_gaming_unique_company_registrations": len(
            licensees_by_registration
        ),
        "enforcement_entries": len(enforcement_entries),
        "matched_enforcement_entries": sum(
            1 for entry in enforcement_entries if entry.get("matches")
        ),
        "unmatched_enforcement_entries": sum(
            1 for entry in enforcement_entries if not entry.get("matches")
        ),
        "enforcement_entries_with_conflicts": sum(
            1 for entry in enforcement_entries if entry.get("review_required")
        ),
        "land_based_licences": len(land_rows),
        "certificate_holders": len(certificate_rows),
        "domains": 0,
    }
    fields_by_kind = {
        "online_gaming": [
            "row_index",
            "licence_number",
            "licensee_name",
            "company_type",
            "company_registration_number",
            "issued_date",
            "expires_date",
            "status_text",
            "status",
            "status_effective_date",
        ],
        "enforcement": [
            "row_index",
            "licence_number",
            "licensee_name",
            "company_registration_number",
            "effective_from_date",
            "status_text",
            "status",
        ],
        "land_based": [
            "row_index",
            "licence_number",
            "licensee_name",
            "casino_operator",
            "hotel_name",
            "casino_name",
            "issued_date",
            "expires_date",
            "status_text",
            "status",
        ],
        "certificates": [
            "row_index",
            "certificate_number",
            "certificate_holder",
            "purpose_text",
            "effective_from_date",
            "expires_on_date",
        ],
    }
    rows_by_kind = {
        "online_gaming": online_rows,
        "enforcement": enforcement_entries,
        "land_based": land_rows,
        "certificates": certificate_rows,
    }
    tables: Dict[str, Dict[str, Any]] = {}
    for kind in DOCUMENT_KINDS:
        meta = documents_by_kind.get(kind)
        tables[kind] = {
            "present": meta is not None,
            "document_url": (meta or {}).get("url"),
            "sha256": (meta or {}).get("sha256"),
            "byte_length": (meta or {}).get("byte_length"),
            "page_count": (meta or {}).get("page_count"),
            "extraction_mode": (meta or {}).get("extraction_mode"),
            "source_updated_text": (meta or {}).get("source_updated_text"),
            "source_updated_date": (meta or {}).get("source_updated_date"),
            "rows": len(rows_by_kind[kind]),
            "fields": fields_by_kind[kind],
        }

    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": CGA_REGISTER_URL,
        "register_url": CGA_REGISTER_URL,
        "parser_version": PARSER_VERSION,
        "counts": counts,
        "status_counts": status_counts,
        "domain_linking": {
            "domains_published": False,
            "domain_status": DOMAIN_STATUS,
            "required_evidence": "separate_certificate_evidence",
            "certificate_register_is_domain_evidence": False,
            "note": DOMAIN_LINKING_NOTE,
        },
        "notes": [
            "Published status wording is retained verbatim in status_text, including "
            "provisional conditions such as 'Assessment in progress', administrative "
            "appeal wording and revocation qualifiers. A blank status is kept as "
            "unspecified and is not treated as active.",
            "Online rows preserve every published row, including duplicate licence "
            "numbers across renewal/status rows; do not collapse by licence number alone.",
            "Enforcement matches use explicit licence or company registration numbers "
            "only. Conflicts are flagged for review and never override register status.",
            "Domains are not published in the CGA register PDFs; separate certificate "
            "evidence is required before linking a domain. The Article 5.17 LOK "
            "certificate-holder list contains test labs and ADRs, not domain evidence.",
            "Repeated identical canonical snapshots update last_observed_at without "
            "duplicating records; warnings are retained for review.",
        ],
        "tables": tables,
        "documents": documents_by_kind,
        "warnings": sorted(set(warnings)),
        "licensees": licensees,
        "enforcement_entries": enforcement_entries,
        "land_based_licences": land_rows,
        "certificate_holders": certificate_rows,
    }


def parse_curacao_register_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    return build_curacao_index(parse_curacao_source_payload(payload))


def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def _validate_contiguous_row_indexes(
    rows: Sequence[Dict[str, Any]],
    *,
    label: str,
) -> None:
    indexes: List[int] = []
    for row in rows:
        try:
            index = int(row.get("row_index"))
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"invalid_row_index:{label}") from exc
        if index <= 0:
            raise ValidationError(f"invalid_row_index:{label}:{index}")
        indexes.append(index)
    expected = list(range(1, len(rows) + 1))
    if sorted(indexes) != expected:
        raise ValidationError(
            f"non_sequential_row_indexes:{label}:got={sorted(indexes)[:20]}:"
            f"expected_count={len(rows)}"
        )


def validate_curacao_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    """Validate a parsed CGA index against structural rules and the last snapshot."""
    if not isinstance(index, dict):
        raise ValidationError("invalid_index_shape")
    for key in (
        "licensees",
        "enforcement_entries",
        "land_based_licences",
        "certificate_holders",
    ):
        if not isinstance(index.get(key), list):
            raise ValidationError(f"invalid_index_shape:{key}")
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    for key in (
        "online_gaming_rows",
        "online_gaming_licensees",
        "online_gaming_unique_licences",
        "enforcement_entries",
    ):
        if int(counts.get(key) or 0) <= 0:
            raise ValidationError(f"empty_index:{key}")
    tables = index.get("tables") if isinstance(index.get("tables"), dict) else {}
    for kind in DOCUMENT_KINDS:
        table = tables.get(kind)
        if not isinstance(table, dict):
            raise ValidationError(f"missing_table_summary:{kind}")
        if kind in REQUIRED_DOCUMENT_KINDS:
            if not table.get("present"):
                raise ValidationError(f"missing_required_document:{kind}")
            if not _clean_text(table.get("source_updated_date")):
                raise ValidationError(f"missing_source_updated_date:{kind}")
        elif table.get("present"):
            if not _clean_text(table.get("source_updated_date")):
                raise ValidationError(f"missing_source_updated_date:{kind}")
    domain_linking = index.get("domain_linking")
    if (
        not isinstance(domain_linking, dict)
        or domain_linking.get("domains_published") is not False
        or not _clean_text(domain_linking.get("domain_status"))
        or not domain_linking.get("required_evidence")
    ):
        raise ValidationError("invalid_domain_linking_metadata")

    online_rows: List[Dict[str, Any]] = []
    for licensee in index.get("licensees") or []:
        if not str(licensee.get("company_registration_number") or "").strip():
            raise ValidationError("empty_identifier:licensees:company_registration_number")
        registration = str(
            licensee.get("company_registration_number_normalized") or ""
        ).strip()
        if not registration:
            raise ValidationError(
                "empty_identifier:licensees:company_registration_number_normalized"
            )
        if not str(licensee.get("licensee_name") or "").strip():
            raise ValidationError("empty_identifier:licensees:licensee_name")
        if licensee.get("domains"):
            raise ValidationError(
                f"unexpected_domains_in_register:licensees:{registration}"
            )
        licence_rows = licensee.get("licences")
        if not isinstance(licence_rows, list) or not licence_rows:
            raise ValidationError(f"empty_identifier:licensees:licences:{registration}")
        for licence in licence_rows:
            if not str(licence.get("licence_number") or "").strip():
                raise ValidationError(
                    f"empty_identifier:licences:{registration}"
                )
            if not str(licence.get("licensee_name") or "").strip():
                raise ValidationError(
                    f"empty_identifier:licences:licensee_name:{registration}"
                )
            if (
                str(licence.get("company_registration_number_normalized") or "")
                != registration
            ):
                raise ValidationError(
                    f"licensee_registration_mismatch:{registration}:"
                    f"{licence.get('company_registration_number_normalized')}"
                )
            if not _clean_text(licence.get("issued_date")):
                raise ValidationError(
                    f"missing_issue_date:online_gaming:{licence.get('row_index')}"
                )
            if not str(licence.get("status") or "").strip():
                raise ValidationError(
                    f"missing_status:online_gaming:{licence.get('row_index')}"
                )
            if not isinstance(licence.get("status_text"), str):
                raise ValidationError(
                    f"invalid_status_text:online_gaming:{licence.get('row_index')}"
                )
            online_rows.append(licence)
    _validate_contiguous_row_indexes(online_rows, label="online_gaming")
    unique_licences = len({
        row.get("licence_number") for row in online_rows if row.get("licence_number")
    })
    if unique_licences != int(counts.get("online_gaming_unique_licences") or 0):
        raise ValidationError(
            f"count_mismatch:online_gaming_unique_licences:"
            f"{counts.get('online_gaming_unique_licences')}!={unique_licences}"
        )
    if len(index.get("licensees") or []) != int(
        counts.get("online_gaming_licensees") or 0
    ):
        raise ValidationError("count_mismatch:online_gaming_licensees")
    if len(online_rows) != int(counts.get("online_gaming_rows") or 0):
        raise ValidationError("count_mismatch:online_gaming_rows")
    if len(index.get("licensees") or []) > len(online_rows):
        raise ValidationError("invalid_index_shape:licensees_without_licences")

    enforcement_entries = index.get("enforcement_entries") or []
    _validate_contiguous_row_indexes(enforcement_entries, label="enforcement")
    for entry in enforcement_entries:
        if not str(entry.get("licence_number") or "").strip():
            raise ValidationError(
                f"empty_identifier:enforcement:licence_number:{entry.get('row_index')}"
            )
        if not str(entry.get("licensee_name") or "").strip():
            raise ValidationError(
                f"empty_identifier:enforcement:licensee_name:{entry.get('row_index')}"
            )
        if not str(entry.get("company_registration_number_normalized") or "").strip():
            raise ValidationError(
                f"empty_identifier:enforcement:company_registration:"
                f"{entry.get('row_index')}"
            )
        if not _clean_text(entry.get("effective_from_date")):
            raise ValidationError(
                f"missing_effective_date:enforcement:{entry.get('row_index')}"
            )
        if not str(entry.get("status_text") or "").strip():
            raise ValidationError(
                f"empty_status_text:enforcement:{entry.get('row_index')}"
            )
        if not str(entry.get("status") or "").strip():
            raise ValidationError(
                f"missing_status:enforcement:{entry.get('row_index')}"
            )
        if not isinstance(entry.get("matches"), list):
            raise ValidationError(
                f"invalid_matches:enforcement:{entry.get('row_index')}"
            )

    land_rows = index.get("land_based_licences") or []
    _validate_contiguous_row_indexes(land_rows, label="land_based")
    for row in land_rows:
        if not str(row.get("licence_number") or "").strip():
            raise ValidationError(
                f"empty_identifier:land_based:licence_number:{row.get('row_index')}"
            )
        if not str(row.get("licensee_name") or "").strip():
            raise ValidationError(
                f"empty_identifier:land_based:licensee_name:{row.get('row_index')}"
            )
        if not _clean_text(row.get("issued_date")) or not _clean_text(
            row.get("expires_date")
        ):
            raise ValidationError(
                f"missing_dates:land_based:{row.get('row_index')}"
            )
        if not isinstance(row.get("status_text"), str) or not str(
            row.get("status") or ""
        ).strip():
            raise ValidationError(
                f"invalid_status:land_based:{row.get('row_index')}"
            )
        if row.get("domains"):
            raise ValidationError(
                f"unexpected_domains_in_register:land_based:{row.get('row_index')}"
            )

    certificate_rows = index.get("certificate_holders") or []
    _validate_contiguous_row_indexes(certificate_rows, label="certificates")
    for row in certificate_rows:
        if not str(row.get("certificate_number") or "").strip():
            raise ValidationError(
                f"empty_identifier:certificates:certificate_number:"
                f"{row.get('row_index')}"
            )
        if not str(row.get("certificate_holder") or "").strip():
            raise ValidationError(
                f"empty_identifier:certificates:holder:{row.get('row_index')}"
            )
        if not _clean_text(row.get("effective_from_date")) or not _clean_text(
            row.get("expires_on_date")
        ):
            raise ValidationError(
                f"missing_dates:certificates:{row.get('row_index')}"
            )
        if row.get("domain_evidence") is not False:
            raise ValidationError(
                f"invalid_domain_evidence_flag:certificates:{row.get('row_index')}"
            )

    actual_table_rows = {
        "online_gaming": len(online_rows),
        "enforcement": len(enforcement_entries),
        "land_based": len(land_rows),
        "certificates": len(certificate_rows),
    }
    for kind, actual in actual_table_rows.items():
        if int(tables[kind].get("rows") or 0) != actual:
            raise ValidationError(
                f"count_mismatch:tables:{kind}:{tables[kind].get('rows')}!={actual}"
            )
        if kind in REQUIRED_DOCUMENT_KINDS and actual <= 0:
            raise ValidationError(f"empty_table:{kind}")
        if not tables[kind].get("present") and actual > 0:
            raise ValidationError(f"rows_without_document:{kind}")
    if len(enforcement_entries) != int(counts.get("enforcement_entries") or 0):
        raise ValidationError("count_mismatch:enforcement_entries")
    if len(land_rows) != int(counts.get("land_based_licences") or 0):
        raise ValidationError("count_mismatch:land_based_licences")
    if len(certificate_rows) != int(counts.get("certificate_holders") or 0):
        raise ValidationError("count_mismatch:certificate_holders")
    matched_count = sum(1 for entry in enforcement_entries if entry.get("matches"))
    if matched_count != int(counts.get("matched_enforcement_entries") or 0):
        raise ValidationError("count_mismatch:matched_enforcement_entries")
    if len(enforcement_entries) - matched_count != int(
        counts.get("unmatched_enforcement_entries") or 0
    ):
        raise ValidationError("count_mismatch:unmatched_enforcement_entries")
    conflict_count = sum(
        1 for entry in enforcement_entries if entry.get("review_required")
    )
    if conflict_count != int(counts.get("enforcement_entries_with_conflicts") or 0):
        raise ValidationError("count_mismatch:enforcement_entries_with_conflicts")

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
                    f"unusual_drop:{key}:previous={prev_value}:current={new_value}:"
                    f"ratio={drop}"
                )
            if new_value < prev_value:
                warnings.append(
                    f"count_decreased:{key}:{prev_value}->{new_value}"
                )
    return warnings


def _licensee_map(index: Dict[str, Any]) -> Dict[str, str]:
    return {
        str(licensee.get("company_registration_number_normalized") or ""):
        str(licensee.get("licensee_name") or "")
        for licensee in (index.get("licensees") or [])
        if licensee.get("company_registration_number_normalized")
    }


def _online_licence_map(index: Dict[str, Any]) -> Dict[Tuple[Any, ...], Dict[str, Any]]:
    result: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    occurrences: Counter = Counter()
    for licensee in index.get("licensees") or []:
        for licence in licensee.get("licences") or []:
            base = (
                str(licensee.get("company_registration_number_normalized") or ""),
                str(licence.get("licence_number") or ""),
                str(licence.get("issued_date") or ""),
            )
            occurrences[base] += 1
            key = base + (occurrences[base],)
            result[key] = {
                "company_registration_number": licensee.get(
                    "company_registration_number"
                ),
                "company_registration_number_normalized": base[0],
                "licensee_name": licence.get("licensee_name"),
                "licence_number": licence.get("licence_number"),
                "issued_date": licence.get("issued_date"),
                "expires_date": licence.get("expires_date"),
                "status": licence.get("status"),
                "status_text": licence.get("status_text"),
                "status_effective_date": licence.get("status_effective_date"),
                "row_index": licence.get("row_index"),
            }
    return result


def _enforcement_map(index: Dict[str, Any]) -> Dict[Tuple[Any, ...], Dict[str, Any]]:
    result: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    occurrences: Counter = Counter()
    for entry in index.get("enforcement_entries") or []:
        base = (
            str(entry.get("licence_number") or ""),
            str(entry.get("company_registration_number_normalized") or ""),
            str(entry.get("effective_from_date") or ""),
            str(entry.get("status_text") or ""),
        )
        occurrences[base] += 1
        key = base + (occurrences[base],)
        result[key] = entry
    return result


def _land_based_map(index: Dict[str, Any]) -> Dict[Tuple[Any, ...], Dict[str, Any]]:
    result: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    occurrences: Counter = Counter()
    for row in index.get("land_based_licences") or []:
        base = (
            str(row.get("licence_number") or ""),
            str(row.get("issued_date") or ""),
        )
        occurrences[base] += 1
        key = base + (occurrences[base],)
        result[key] = row
    return result


def _certificate_map(index: Dict[str, Any]) -> Dict[Tuple[Any, ...], Dict[str, Any]]:
    result: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    occurrences: Counter = Counter()
    for row in index.get("certificate_holders") or []:
        base = (str(row.get("certificate_number") or ""),)
        occurrences[base] += 1
        key = base + (occurrences[base],)
        result[key] = row
    return result


def _online_licence_summary(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "company_registration_number": record.get("company_registration_number"),
        "licensee_name": record.get("licensee_name"),
        "licence_number": record.get("licence_number"),
        "issued_date": record.get("issued_date"),
        "expires_date": record.get("expires_date"),
        "status": record.get("status"),
        "status_text": record.get("status_text"),
        "row_index": record.get("row_index"),
    }


def compute_curacao_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}

    prev_licensees = _licensee_map(previous)
    new_licensees = _licensee_map(current)
    prev_licences = _online_licence_map(previous)
    new_licences = _online_licence_map(current)

    added_licence_keys = sorted(set(new_licences) - set(prev_licences))
    removed_licence_keys = sorted(set(prev_licences) - set(new_licences))
    licences_added_details = [
        _online_licence_summary(new_licences[key]) for key in added_licence_keys[:100]
    ]
    licences_removed_details = [
        _online_licence_summary(prev_licences[key]) for key in removed_licence_keys[:100]
    ]

    status_changes: List[Dict[str, Any]] = []
    expiry_changes: List[Dict[str, Any]] = []
    for key in sorted(set(prev_licences) & set(new_licences)):
        old = prev_licences[key]
        new = new_licences[key]
        if (
            old.get("status_text") != new.get("status_text")
            or old.get("status") != new.get("status")
            or old.get("status_effective_date") != new.get("status_effective_date")
        ):
            status_changes.append({
                "company_registration_number": new.get(
                    "company_registration_number"
                ),
                "licensee_name": new.get("licensee_name"),
                "licence_number": new.get("licence_number"),
                "issued_date": new.get("issued_date"),
                "from": old.get("status_text"),
                "to": new.get("status_text"),
                "from_status": old.get("status"),
                "to_status": new.get("status"),
                "from_effective_date": old.get("status_effective_date"),
                "to_effective_date": new.get("status_effective_date"),
            })
        if old.get("expires_date") != new.get("expires_date"):
            expiry_changes.append({
                "company_registration_number": new.get(
                    "company_registration_number"
                ),
                "licensee_name": new.get("licensee_name"),
                "licence_number": new.get("licence_number"),
                "issued_date": new.get("issued_date"),
                "from": old.get("expires_date"),
                "to": new.get("expires_date"),
            })

    prev_enforcement = _enforcement_map(previous)
    new_enforcement = _enforcement_map(current)
    added_enforcement = sorted(set(new_enforcement) - set(prev_enforcement))
    removed_enforcement = sorted(set(prev_enforcement) - set(new_enforcement))

    def enforcement_summary(entry: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "row_index": entry.get("row_index"),
            "licence_number": entry.get("licence_number"),
            "licensee_name": entry.get("licensee_name"),
            "company_registration_number": entry.get(
                "company_registration_number"
            ),
            "effective_from_date": entry.get("effective_from_date"),
            "status_text": entry.get("status_text"),
        }

    prev_land = _land_based_map(previous)
    new_land = _land_based_map(current)
    land_added_keys = sorted(set(new_land) - set(prev_land))
    land_removed_keys = sorted(set(prev_land) - set(new_land))
    land_status_changes: List[Dict[str, Any]] = []
    for key in sorted(set(prev_land) & set(new_land)):
        old = prev_land[key]
        new = new_land[key]
        if (
            old.get("status_text") != new.get("status_text")
            or old.get("status") != new.get("status")
            or old.get("status_effective_date") != new.get("status_effective_date")
            or old.get("expires_date") != new.get("expires_date")
        ):
            land_status_changes.append({
                "licence_number": new.get("licence_number"),
                "licensee_name": new.get("licensee_name"),
                "from": old.get("status_text"),
                "to": new.get("status_text"),
                "from_expires_date": old.get("expires_date"),
                "to_expires_date": new.get("expires_date"),
            })

    prev_certificates = _certificate_map(previous)
    new_certificates = _certificate_map(current)
    certificates_added_keys = sorted(set(new_certificates) - set(prev_certificates))
    certificates_removed_keys = sorted(set(prev_certificates) - set(new_certificates))

    prev_tables = previous.get("tables") if isinstance(previous.get("tables"), dict) else {}
    new_tables = current.get("tables") if isinstance(current.get("tables"), dict) else {}
    documents_updated: List[Dict[str, Any]] = []
    for kind in DOCUMENT_KINDS:
        old_table = prev_tables.get(kind) if isinstance(prev_tables.get(kind), dict) else {}
        new_table = new_tables.get(kind) if isinstance(new_tables.get(kind), dict) else {}
        old_date = old_table.get("source_updated_date")
        new_date = new_table.get("source_updated_date")
        if bool(old_table.get("present")) != bool(new_table.get("present")) or old_date != new_date:
            documents_updated.append({
                "kind": kind,
                "from_present": bool(old_table.get("present")),
                "to_present": bool(new_table.get("present")),
                "from_source_updated_date": old_date,
                "to_source_updated_date": new_date,
            })

    prev_counts = _counts_for_drop_check(previous)
    new_counts = _counts_for_drop_check(current)
    return {
        "has_previous": True,
        "counts_delta": {
            key: new_counts.get(key, 0) - prev_counts.get(key, 0)
            for key in _DROP_CHECK_KEYS
        },
        "licensees_added": len(set(new_licensees) - set(prev_licensees)),
        "licensees_removed": len(set(prev_licensees) - set(new_licensees)),
        "licences_added": len(added_licence_keys),
        "licences_added_details": licences_added_details,
        "licences_removed": len(removed_licence_keys),
        "licences_removed_details": licences_removed_details,
        "licence_status_changes": status_changes[:100],
        "licence_status_change_count": len(status_changes),
        "expiry_changes": expiry_changes[:100],
        "expiry_change_count": len(expiry_changes),
        "enforcement_entries_added": [
            enforcement_summary(new_enforcement[key])
            for key in added_enforcement[:100]
        ],
        "enforcement_entries_added_count": len(added_enforcement),
        "enforcement_entries_removed": [
            enforcement_summary(prev_enforcement[key])
            for key in removed_enforcement[:100]
        ],
        "enforcement_entries_removed_count": len(removed_enforcement),
        "land_based_licences_added": len(land_added_keys),
        "land_based_licences_removed": len(land_removed_keys),
        "land_based_status_changes": land_status_changes[:100],
        "land_based_status_change_count": len(land_status_changes),
        "certificate_holders_added": len(certificates_added_keys),
        "certificate_holders_removed": len(certificates_removed_keys),
        "documents_updated": documents_updated,
    }


def render_curacao_register_text(index: Dict[str, Any]) -> str:
    """Render the full Curaçao register index as a readable text file."""
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    domain_linking = index.get("domain_linking") or {}
    lines: List[str] = [
        "Curaçao Gaming Authority (CGA) Licence Register",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', CGA_REGISTER_URL)}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "Domain linking: "
        + f"domains_published={domain_linking.get('domains_published', False)} | "
        + f"required_evidence={domain_linking.get('required_evidence', '')}",
        f"  {domain_linking.get('note', DOMAIN_LINKING_NOTE)}",
        "",
        "SOURCE DOCUMENTS",
        "",
    ]
    for kind in DOCUMENT_KINDS:
        table = (index.get("tables") or {}).get(kind) or {}
        if not table.get("present"):
            lines.append(f"{kind}: not present")
            continue
        lines.append(
            f"{kind} | updated={table.get('source_updated_text') or '?'} "
            f"[{table.get('source_updated_date') or '?'}] | "
            f"pages={table.get('page_count') if table.get('page_count') is not None else '?'} | "
            f"rows={table.get('rows')} | sha256={table.get('sha256') or '?'} | "
            f"url={table.get('document_url') or '?'}"
        )
    lines.extend(["", "ONLINE GAMING LICENCES", ""])
    for licensee in index.get("licensees") or []:
        lines.append(
            f"Licensee {licensee.get('company_registration_number', '')} | "
            f"{licensee.get('licensee_name', '')} | Company types: "
            f"{', '.join(licensee.get('company_types') or [])}"
        )
        lines.append(
            f"  Domains: [] [{licensee.get('domain_status', DOMAIN_STATUS)}]"
        )
        for licence in licensee.get("licences") or []:
            expiry = licence.get("expires_date") or "(not published)"
            effective = licence.get("status_effective_date")
            lines.append(
                f"  Licence row {licence.get('row_index')} | "
                f"{licence.get('licence_number', '')} | "
                f"{licence.get('company_type', '')} | "
                f"Issued {licence.get('issued_date', '')} | Expires {expiry} | "
                f"Status: {licence.get('status_text') or '(blank)'} "
                f"[{licence.get('status', '')}]"
                + (f" | Status effective {effective}" if effective else "")
            )
            for match in licence.get("enforcement_matches") or []:
                conflicts = ",".join(match.get("conflicts") or []) or "none"
                lines.append(
                    f"    Enforcement match: #{match.get('enforcement_row_index')} | "
                    f"{match.get('licence_number', '')} | "
                    f"Effective {match.get('effective_from_date', '')} | "
                    f"Status: {match.get('status_text', '')} | "
                    f"Basis: {','.join(match.get('match_basis') or [])} | "
                    f"Conflicts: {conflicts}"
                )
        lines.append("")

    lines.extend(["ENFORCEMENT REGISTER", ""])
    for entry in index.get("enforcement_entries") or []:
        lines.append(
            f"#{entry.get('row_index')} | {entry.get('licence_number', '')} | "
            f"{entry.get('licensee_name', '')} | "
            f"Reg {entry.get('company_registration_number', '')} | "
            f"Effective {entry.get('effective_from_date', '')} "
            f"({entry.get('effective_from_text', '')}) | "
            f"Status: {entry.get('status_text', '')} "
            f"[{entry.get('status', '')}] | {entry.get('match_status', '')}"
        )
        for match in entry.get("matches") or []:
            conflicts = ",".join(match.get("conflicts") or []) or "none"
            lines.append(
                f"  Match: {match.get('register')} row {match.get('row_index')} | "
                f"{match.get('licence_number', '')} | "
                f"{match.get('licensee_name', '')} | "
                f"Basis: {','.join(match.get('match_basis') or [])} | "
                f"Conflicts: {conflicts}"
            )
        lines.append("")

    lines.extend(["LAND-BASED CASINO LICENCES", ""])
    for row in index.get("land_based_licences") or []:
        lines.append(
            f"Row {row.get('row_index')} | {row.get('licence_number', '')} | "
            f"Licensee: {row.get('licensee_name', '')} | "
            f"Operator: {row.get('casino_operator', '')} | "
            f"Hotel: {row.get('hotel_name', '')} | "
            f"Casino: {row.get('casino_name', '')} | "
            f"Issued {row.get('issued_date', '')} | "
            f"Expires {row.get('expires_date', '')} | "
            f"Status: {row.get('status_text') or '(blank)'} "
            f"[{row.get('status', '')}]"
        )
        for match in row.get("enforcement_matches") or []:
            conflicts = ",".join(match.get("conflicts") or []) or "none"
            lines.append(
                f"  Enforcement match: #{match.get('enforcement_row_index')} | "
                f"{match.get('licence_number', '')} | "
                f"Effective {match.get('effective_from_date', '')} | "
                f"Status: {match.get('status_text', '')} | Conflicts: {conflicts}"
            )
        lines.append("")

    lines.extend(["CERTIFICATE HOLDERS (ARTICLE 5.17 LOK)", ""])
    for row in index.get("certificate_holders") or []:
        lines.append(
            f"Row {row.get('row_index')} | {row.get('certificate_number', '')} | "
            f"{row.get('certificate_holder', '')} | "
            f"Purpose: {row.get('purpose_text', '')} [{row.get('purpose', '')}] | "
            f"Effective {row.get('effective_from_date', '')} | "
            f"Expires {row.get('expires_on_date', '')} | "
            f"domain_evidence={row.get('domain_evidence', False)}"
        )
        lines.append("")

    warnings = index.get("warnings") or []
    if warnings:
        lines.append("Warnings: " + "; ".join(str(item) for item in warnings))
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Live fetching, snapshot publishing, manifest and CLI
# ---------------------------------------------------------------------------

def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return max(0.0, (moment - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _http_get_bytes_once(
    url: str,
    *,
    timeout: int,
    expect_pdf: bool = False,
) -> Tuple[bytes, Dict[str, str]]:
    accept = (
        "application/pdf,*/*;q=0.8"
        if expect_pdf
        else "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-GB,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            headers = {
                str(key).lower(): str(value)
                for key, value in response.headers.items()
            }
            return raw, headers
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except Exception:  # noqa: BLE001
            body = b""
        text = _decode_bytes(body)
        if exc.code == 429:
            retry_after = None
            if exc.headers is not None:
                retry_after = _parse_retry_after(
                    exc.headers.get("Retry-After")
                )
            raise _RateLimited(retry_after) from exc
        if exc.code in {403, 503} and _is_challenge_page(text):
            raise SourceUnavailable(
                f"challenge_detected:http_{exc.code}"
            ) from exc
        raise _FetchFailed(f"http_{exc.code}") from exc
    except Exception as exc:  # noqa: BLE001
        raise _FetchFailed(type(exc).__name__) from exc


def _fetch_bytes_with_retries(
    url: str,
    *,
    timeout: int,
    expected_marker: Optional[str] = None,
    expect_pdf: bool = False,
    max_retries: int = 5,
    label: str = "source",
) -> Tuple[bytes, Dict[str, str]]:
    for attempt in range(max_retries + 1):
        try:
            payload, headers = _http_get_bytes_once(
                url, timeout=timeout, expect_pdf=expect_pdf
            )
        except _RateLimited as exc:
            if attempt >= max_retries:
                raise SourceUnavailable(f"rate_limited:{label}") from exc
            wait = exc.retry_after
            if wait is None:
                wait = 15.0 * (2 ** attempt)
            wait = min(max(wait, 1.0), 300.0)
            print(
                f"cga {label}: rate limited, waiting {wait:.0f}s before retry",
                file=sys.stderr,
            )
            time.sleep(wait)
            continue
        except SourceUnavailable:
            raise
        except _FetchFailed as exc:
            if attempt >= min(max_retries, 2):
                raise SourceUnavailable(f"fetch_failed:{label}:{exc}") from exc
            time.sleep(min(2.0 * (attempt + 1), 10.0))
            continue
        if expect_pdf:
            if bytes(payload).lstrip().startswith(b"%PDF-"):
                return bytes(payload), headers
            text = _decode_bytes(payload)
            if _is_challenge_page(text):
                raise SourceUnavailable(f"challenge_detected:{label}")
            raise SourceUnavailable(f"unexpected_response:{label}:not_pdf")
        text = _decode_bytes(payload)
        if _is_challenge_page(text):
            raise SourceUnavailable(f"challenge_detected:{label}")
        if expected_marker and expected_marker.casefold() not in text.casefold():
            raise SourceUnavailable(f"unexpected_response:{label}")
        return bytes(payload), headers
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_curacao_payload(
    *,
    source_url: str = CGA_REGISTER_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch the official CGA page, discover and download the current PDFs."""
    page_bytes, _page_headers = _fetch_bytes_with_retries(
        source_url,
        timeout=timeout,
        max_retries=max_retries,
        label="register_page",
        expect_pdf=False,
    )
    html_text = _decode_bytes(page_bytes)
    links = discover_curacao_pdf_links(html_text, base_url=source_url)
    for kind in REQUIRED_DOCUMENT_KINDS:
        if not links.get(kind):
            raise SourceUnavailable(f"missing_pdf_link:{kind}")
    print(
        "cga register page: discovered "
        + ", ".join(f"{kind}={links[kind]}" for kind in DOCUMENT_KINDS if kind in links),
        file=sys.stderr,
    )
    kinds_to_fetch = [kind for kind in DOCUMENT_KINDS if links.get(kind)]
    documents: Dict[str, Dict[str, Any]] = {}
    for index, kind in enumerate(kinds_to_fetch):
        url = links[kind]
        pdf_bytes, _headers = _fetch_bytes_with_retries(
            url,
            timeout=timeout,
            max_retries=max_retries,
            label=f"pdf:{kind}",
            expect_pdf=True,
        )
        layout = DOCUMENT_EXTRACTION_MODES[kind] == "layout"
        text, page_count = _extract_pdf_text(pdf_bytes, layout=layout)
        if not text.strip():
            raise SourceUnavailable(f"empty_pdf_text:{kind}")
        documents[kind] = {
            "url": url,
            "sha256": _sha256_bytes(pdf_bytes),
            "byte_length": len(pdf_bytes),
            "page_count": page_count,
            "extraction_mode": DOCUMENT_EXTRACTION_MODES[kind],
            "text": text,
            "pdf_bytes": pdf_bytes,
        }
        print(
            f"cga pdf {kind}: {len(pdf_bytes)} bytes, {page_count} pages",
            file=sys.stderr,
        )
        if request_delay > 0 and index < len(kinds_to_fetch) - 1:
            time.sleep(request_delay)
    return {
        "register_page_url": source_url,
        "register_page": html_text,
        "pdf_links": links,
        "documents": documents,
    }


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
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False, default=str)
        + "\n",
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
    raw_dir.mkdir(parents=True, exist_ok=True)
    if not isinstance(raw_payload, dict):
        return
    if raw_payload.get("register_page") is not None:
        _atomic_write_text(
            raw_dir / "register_page.html",
            _decode_bytes(raw_payload.get("register_page")),
        )
    if isinstance(raw_payload.get("pdf_links"), dict):
        _atomic_write_json(raw_dir / "pdf_links.json", raw_payload["pdf_links"])
    documents = raw_payload.get("documents")
    if not isinstance(documents, dict):
        return
    metadata: Dict[str, Any] = {}
    for kind, entry in sorted(documents.items(), key=lambda pair: str(pair[0])):
        if isinstance(entry, str):
            entry = {"text": entry}
        if not isinstance(entry, dict):
            continue
        metadata[str(kind)] = {
            key: entry.get(key)
            for key in (
                "url",
                "sha256",
                "byte_length",
                "page_count",
                "extraction_mode",
            )
            if key in entry
        }
        if entry.get("text") is not None:
            _atomic_write_text(
                raw_dir / "extracted_text" / f"{kind}.txt",
                _decode_bytes(entry.get("text")),
            )
        pdf_value = entry.get("pdf_bytes")
        if pdf_value is None:
            pdf_value = entry.get("bytes")
        if isinstance(pdf_value, (bytes, bytearray)):
            _atomic_write_bytes(
                raw_dir / "pdf" / f"{kind}.pdf", bytes(pdf_value)
            )
    _atomic_write_json(raw_dir / "documents.json", metadata)


def refresh_curacao_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = CGA_REGISTER_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a full CGA register snapshot.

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
            raw_payload = fetch_curacao_payload(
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
        source = parse_curacao_source_payload(raw_payload)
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

    content_hash, component_hashes = compute_curacao_content_hash(source)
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

    # Idempotency: identical canonical content + parser version updates
    # observation metadata without creating another snapshot directory.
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
        index = build_curacao_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_curacao_register(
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
    changes = compute_curacao_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/curacao_register.json"
    txt_rel = f"{snapshot_ref}/curacao_register.txt"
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
        for value in [source_url]
        + [
            meta.get("url")
            for meta in source_documents.values()
            if isinstance(meta, dict) and meta.get("url")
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
        _atomic_write_json(staging_dir / "curacao_register.json", index)
        _atomic_write_text(
            staging_dir / "curacao_register.txt",
            render_curacao_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        # Verify staged artifacts parse back before publishing.
        staged_index = _load_json(staging_dir / "curacao_register.json")
        online_count = sum(
            len(licensee.get("licences") or [])
            for licensee in (index.get("licensees") or [])
        )
        if (
            not staged_index
            or sum(
                len(licensee.get("licences") or [])
                for licensee in (staged_index.get("licensees") or [])
            )
            != online_count
            or len(staged_index.get("enforcement_entries") or [])
            != len(index.get("enforcement_entries") or [])
            or len(staged_index.get("land_based_licences") or [])
            != len(index.get("land_based_licences") or [])
            or len(staged_index.get("certificate_holders") or [])
            != len(index.get("certificate_holders") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "curacao_register.txt").read_text(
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
            "Scrape the full Curaçao Gaming Authority licence register PDFs "
            "into a local dated snapshot."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help=(
            "Root directory for snapshots/latest.json "
            "(default: data/regulatory/curacao)"
        ),
    )
    parser.add_argument(
        "--source-url",
        default=CGA_REGISTER_URL,
        help="Official CGA license-register page URL",
    )
    parser.add_argument(
        "--payload-path",
        default=None,
        help=(
            "Use a saved JSON payload (documents with extracted text or "
            "pdf_bytes-compatible fixtures) instead of live fetching"
        ),
    )
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument(
        "--request-delay",
        type=float,
        default=DEFAULT_REQUEST_DELAY,
        help="Delay in seconds between sequential PDF downloads",
    )
    parser.add_argument("--max-retries", type=int, default=5)
    parser.add_argument(
        "--max-drop-ratio",
        type=float,
        default=DEFAULT_MAX_DROP_RATIO,
        help=(
            "Fail if a key count drops by more than this ratio vs the "
            "previous snapshot"
        ),
    )
    parser.add_argument(
        "--keep-raw",
        action="store_true",
        help=(
            "Store raw register page HTML, PDFs and extracted text inside "
            "the snapshot"
        ),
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
        except (OSError, ValueError) as exc:
            print(
                json.dumps(
                    {"status": "failed", "reason": f"invalid_payload_path:{exc}"},
                    indent=2,
                ),
                file=sys.stderr,
            )
            return 1
    try:
        summary = refresh_curacao_register(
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
        print(
            json.dumps({"status": "failed", "reason": str(exc)}, indent=2),
            file=sys.stderr,
        )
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





