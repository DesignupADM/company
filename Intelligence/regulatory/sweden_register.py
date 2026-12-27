"""Spelinspektionen (Sweden / SE) licence register workbook flow.

Follows ``igaming-licence-sources.md`` for the Sweden direction:

* Read the official Licensregister page for dated page metadata/context.
* Download the official LicenseRegistryExcel workbook (discovered from the
  site's register API) and filter it to the two commercial licence classes:
  ``Kommersiellt online`` (Commercial online) and ``Kommersiellt vadhållning``
  (Commercial betting). All other workbook licence classes are counted as
  excluded but are not included in the commercial index.
* Preserve operator names, published licence identifiers (Inlösar-ID), licence
  class, validity dates, status, address/contact fields, workbook row indexes
  and website URL/domain links exactly as published. Non-domain website values
  (for example ``App: GGPoker``) are retained as raw values with a warning and
  are never guessed into domains.
* Stage and validate every run before publishing; keep run ID, original URLs,
  UTC retrieval time, content hashes, parser version and snapshot reference in
  a manifest. Repeated identical canonical reads update observation time
  without creating duplicate snapshots.

Outputs under ``data/regulatory/sweden/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/sweden_register.json``
    Full commercial operator/licence/domain index and filter summary.
``snapshots/<snapshot_id>/sweden_register.txt``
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
import base64
import copy
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit

INDEX_SCHEMA = "sweden_register/1"
MANIFEST_SCHEMA = "sweden_refresh_manifest/1"
PARSER_VERSION = "sweden_register_parser/1"
SOURCE_ID = "spelinspektionen"
SOURCE_CODE = "SE"
SOURCE_NAME = "Spelinspektionen (Swedish Gambling Authority)"
JURISDICTION = "Sweden"

REGISTER_PAGE_URL = "https://www.spelinspektionen.se/licens-o-tillstand/licensregister/"
EXPORT_XLSX_URL = (
    "https://www.spelinspektionen.se/api/export/LicenseRegistryExcel"
)
LICENSE_TYPES_URL = (
    "https://www.spelinspektionen.se/api/licenseregistryapi/GetLicenseTypes"
)
# Convenience aliases used by the source inventory naming scheme.
SE_REGISTER_URL = REGISTER_PAGE_URL
SPELINSPEKTIONEN_REGISTER_URL = REGISTER_PAGE_URL
SWEDEN_REGISTER_URL = REGISTER_PAGE_URL
SWEDEN_EXPORT_XLSX_URL = EXPORT_XLSX_URL

TARGET_LICENCE_CLASSES = {
    "kommersiellt online": {
        "licence_class": "commercial_online",
        "licence_type_id": 20,
        "english": "Commercial online",
    },
    "kommersiellt vadhållning": {
        "licence_class": "commercial_betting",
        "licence_type_id": 21,
        "english": "Commercial betting",
    },
    "kommersiellt vadhallning": {
        "licence_class": "commercial_betting",
        "licence_type_id": 21,
        "english": "Commercial betting",
    },
    "commercial online": {
        "licence_class": "commercial_online",
        "licence_type_id": 20,
        "english": "Commercial online",
    },
    "commercial online gaming": {
        "licence_class": "commercial_online",
        "licence_type_id": 20,
        "english": "Commercial online",
    },
    "commercial betting": {
        "licence_class": "commercial_betting",
        "licence_type_id": 21,
        "english": "Commercial betting",
    },
}
INCLUDED_LICENCE_CLASSES = ("commercial_online", "commercial_betting")
PAGE_KINDS = ("register_page", "workbook")
REQUIRED_PAGE_KINDS = PAGE_KINDS
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/sweden")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0
_DROP_CHECK_KEYS = (
    "workbook_total_rows",
    "workbook_filtered_rows",
    "operators",
    "licences",
    "unique_domains",
)

XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
XLSX_REL_NS = (
    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
)
XLSX_PKG_REL_NS = (
    "{http://schemas.openxmlformats.org/package/2006/relationships}"
)


class SourceUnavailable(RuntimeError):
    """Raised when Sweden source pages or workbook cannot be fetched."""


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
    text = str(value or "")
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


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
    text = text.replace("å", "a").replace("ä", "a").replace("ö", "o")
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


def _excel_serial_date(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{5}(?:\.\d+)?", text):
        return None
    try:
        serial = float(text)
        return (date(1899, 12, 30) + timedelta(days=int(serial))).isoformat()
    except Exception:  # noqa: BLE001
        return None


def _parse_date(value: Any, *, context: str) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    if _is_iso_date(text):
        return text
    match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?$", text)
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError as exc:
            raise ValidationError(f"invalid_date:{context}:{text[:60]}") from exc
    serial = _excel_serial_date(text)
    if serial:
        return serial
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if match:
        day, month, year = map(int, match.groups())
        try:
            return date(year, month, day).isoformat()
        except ValueError as exc:
            raise ValidationError(f"invalid_date:{context}:{text[:60]}") from exc
    raise ValidationError(f"invalid_date:{context}:{text[:60]}")


def _classify_licence_class(value: Any) -> Optional[Dict[str, Any]]:
    text = _clean_text(value)
    if not text:
        return None
    key = _normalize_party_name(text)
    metadata = TARGET_LICENCE_CLASSES.get(key)
    if metadata is None:
        # Accept English equivalents as well as the published Swedish names.
        if "kommersiellt" in key and "online" in key:
            metadata = TARGET_LICENCE_CLASSES["kommersiellt online"]
        elif "kommersiellt" in key and ("vadh" in key or "betting" in key):
            metadata = TARGET_LICENCE_CLASSES["kommersiellt vadhållning"]
        elif key in {"commercial online", "commercial online gaming"}:
            metadata = TARGET_LICENCE_CLASSES["commercial online"]
        elif key == "commercial betting":
            metadata = TARGET_LICENCE_CLASSES["commercial betting"]
    if metadata is None:
        return None
    return {
        "licence_class": metadata["licence_class"],
        "licence_type_id": metadata["licence_type_id"],
        "english": metadata["english"],
    }


def _normalize_status(value: Any) -> Dict[str, Any]:
    raw_text = _clean_text(value)
    if not raw_text:
        return {"status_text": "", "status": "unknown"}
    lowered = _normalize_party_name(raw_text)
    if "aktiv" in lowered or "active" in lowered:
        status = "active"
    elif "susp" in lowered or "stäng" in raw_text.casefold() or "stang" in lowered:
        status = "suspended"
    elif "återkall" in raw_text.casefold() or "aterkall" in lowered or "revok" in lowered:
        status = "revoked"
    elif "indrag" in lowered or "withdraw" in lowered:
        status = "withdrawn"
    elif "utgång" in raw_text.casefold() or "utgang" in lowered or "expir" in lowered:
        status = "expired"
    elif "avslut" in lowered or "inactive" in lowered or "inaktiv" in lowered:
        status = "inactive"
    else:
        status = lowered or "unknown"
    return {"status_text": raw_text, "status": status}


def _normalize_website_fields(raw: Any) -> Optional[Dict[str, Any]]:
    raw_text = _clean_text(raw)
    if not raw_text:
        return None
    if any(ch.isspace() for ch in raw_text):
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
    host = hostname.lower().rstrip(".")
    if host and any(ord(ch) > 127 for ch in host):
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    if not host or "." not in host or "/" in host or ":" in host:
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


# ---------------------------------------------------------------------------
# XLSX reader
# ---------------------------------------------------------------------------

def _column_index(cell_ref: str) -> int:
    letters = re.match(r"[A-Z]+", cell_ref.upper())
    if not letters:
        return 0
    value = 0
    for char in letters.group(0):
        value = value * 26 + (ord(char) - ord("A") + 1)
    return value - 1


def _read_xlsx_visible_sheet(payload: bytes) -> Dict[str, Any]:
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise ValidationError("empty_xlsx_payload")
    try:
        archive = zipfile.ZipFile(io.BytesIO(bytes(payload)))
    except Exception as exc:  # noqa: BLE001
        raise ValidationError("invalid_xlsx_payload") from exc
    with archive:
        names = set(archive.namelist())
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in names:
            shared_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in shared_root.findall(XLSX_NS + "si"):
                shared_strings.append(
                    "".join(t.text or "" for t in item.iter(XLSX_NS + "t"))
                )
        sheet_name = "Sheet1"
        sheet_path = "xl/worksheets/sheet1.xml"
        if "xl/workbook.xml" in names:
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            rels: Dict[str, str] = {}
            rels_path = "xl/_rels/workbook.xml.rels"
            if rels_path in names:
                rels_root = ET.fromstring(archive.read(rels_path))
                for rel in rels_root.findall(XLSX_PKG_REL_NS + "Relationship"):
                    rel_id = rel.get("Id")
                    target = rel.get("Target")
                    if rel_id and target:
                        normalized_target = target.lstrip("/")
                        if not normalized_target.startswith("xl/"):
                            normalized_target = "xl/" + normalized_target
                        rels[rel_id] = normalized_target
            sheets = workbook.find(XLSX_NS + "sheets")
            candidates = []
            if sheets is not None:
                for sheet in sheets.findall(XLSX_NS + "sheet"):
                    name = sheet.get("name") or "Sheet"
                    state = (sheet.get("state") or "visible").casefold()
                    rel_id = sheet.get(XLSX_REL_NS + "id")
                    path = rels.get(rel_id or "", "")
                    if path and path in names:
                        candidates.append((state, name, path))
            visible = next(
                (
                    item for item in candidates
                    if item[0] not in {"hidden", "veryhidden"}
                ),
                None,
            )
            if visible is not None:
                _, sheet_name, sheet_path = visible
            elif candidates:
                _, sheet_name, sheet_path = candidates[0]
        if sheet_path not in names:
            worksheet_candidates = sorted(
                name for name in names
                if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
            )
            if not worksheet_candidates:
                raise ValidationError("xlsx_worksheet_missing")
            sheet_path = worksheet_candidates[0]
        worksheet = ET.fromstring(archive.read(sheet_path))
        rows: List[Dict[int, str]] = []
        for row_node in worksheet.iter(XLSX_NS + "row"):
            values: Dict[int, str] = {}
            for cell in row_node.findall(XLSX_NS + "c"):
                ref = cell.get("r") or ""
                col_index = _column_index(ref)
                cell_type = cell.get("t")
                value_node = cell.find(XLSX_NS + "v")
                inline = cell.find(XLSX_NS + "is")
                if cell_type == "s" and value_node is not None and value_node.text is not None:
                    try:
                        value: Any = shared_strings[int(value_node.text)]
                    except (ValueError, IndexError):
                        value = ""
                elif cell_type == "inlineStr" and inline is not None:
                    value = "".join(
                        t.text or "" for t in inline.iter(XLSX_NS + "t")
                    )
                elif value_node is not None and value_node.text is not None:
                    value = value_node.text
                else:
                    value = ""
                values[col_index] = _clean_text(value)
            if not any(values.values()):
                continue
            width = max(values) + 1 if values else 0
            rows.append({index: values.get(index, "") for index in range(width)})
    if not rows:
        raise ValidationError("empty_table:workbook")
    return {
        "sheet_name": sheet_name,
        "sheet_path": sheet_path,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# HTML metadata parsing
# ---------------------------------------------------------------------------

class _MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.titles: List[str] = []
        self._title: List[str] = []
        self._in_title = False
        self._h1: List[str] = []
        self._in_h1 = False
        self.canonical: Optional[str] = None
        self.modified: Optional[str] = None
        self.description: Optional[str] = None
        self._paragraph: Optional[List[str]] = None
        self.paragraphs: List[str] = []
        self.main_paragraphs: List[str] = []
        self._in_main = False
        self.has_registry_component = False

    def handle_starttag(
        self, tag: str, attrs: List[Tuple[str, Optional[str]]]
    ) -> None:
        attr = {str(name).lower(): str(value or "") for name, value in attrs}
        if tag == "main":
            self._in_main = True
        if tag == "title":
            self._in_title = True
            self._title = []
        elif tag == "h1":
            self._in_h1 = True
        elif tag == "p":
            self._paragraph = []
        elif tag == "link":
            rel = attr.get("rel", "").casefold().split()
            if "canonical" in rel and attr.get("href"):
                self.canonical = attr["href"].strip()
        elif tag == "meta":
            key = (attr.get("name") or attr.get("property") or "").casefold()
            if key in {"article:modified_time", "og:updated_time"} and attr.get("content"):
                self.modified = attr["content"].strip()
            elif key == "description" and attr.get("content"):
                self.description = _clean_text(attr["content"]) or None
        if attr.get("data-component") == "license-registry-list":
            self.has_registry_component = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
            text = _clean_text("".join(self._title))
            if text:
                self.titles.append(text)
            self._title = []
        elif tag == "h1":
            self._in_h1 = False
        elif tag == "main":
            self._in_main = False
        elif tag == "p" and self._paragraph is not None:
            text = _clean_text("".join(self._paragraph))
            if text:
                self.paragraphs.append(text)
                if self._in_main:
                    self.main_paragraphs.append(text)
            self._paragraph = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
        if self._in_h1:
            self._h1.append(data)
        if self._paragraph is not None:
            self._paragraph.append(data)


def parse_sweden_register_html(
    html: Any,
    *,
    source_url: str = REGISTER_PAGE_URL,
) -> Dict[str, Any]:
    html_text = _decode_html(html)
    if not html_text.strip():
        raise ValidationError("empty_page:register_page")
    lowered = html_text.casefold()
    if "just a moment..." in lowered or "enable javascript and cookies" in lowered:
        raise ValidationError("challenge_detected:register_page")
    if "license-registry-list" not in html_text and "licensregister" not in lowered:
        raise ValidationError("unexpected_page:register_page")
    parser = _MetaParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception as exc:  # noqa: BLE001
        raise ValidationError("invalid_html:register_page") from exc
    warnings: List[str] = []
    if not parser.has_registry_component:
        warnings.append("license_registry_component_missing")
    title = parser.titles[0] if parser.titles else None
    heading = _clean_text("".join(parser._h1)) or None
    intro_paragraphs = parser.main_paragraphs or parser.paragraphs
    intro = " ".join(intro_paragraphs).strip() or None
    return {
        "kind": "register_page",
        "url": source_url,
        "title": title,
        "canonical_url": parser.canonical,
        "page_modified_at": parser.modified,
        "description": parser.description,
        "heading": heading,
        "intro_text": intro,
        "has_registry_component": parser.has_registry_component,
        "warnings": sorted(set(warnings)),
        "data_sha256": _sha256_json({
            "title": title,
            "canonical_url": parser.canonical,
            "page_modified_at": parser.modified,
            "heading": heading,
            "intro_text": intro,
        }),
    }


# ---------------------------------------------------------------------------
# Workbook parsing and licence-class filtering
# ---------------------------------------------------------------------------

_HEADER_ALIASES = {
    "address_1": {"adress 1", "address 1", "adress1"},
    "address_2": {"adress 2", "address 2", "adress2"},
    "operator_name": {"aktör", "aktor", "operator", "operator name", "holder", "licensee"},
    "store_id": {"butiks id", "butiks-id", "store id"},
    "licence_identifier": {
        "inlösar id", "inlösar-id", "inlosar id", "inlosar-id",
        "licence id", "license id", "licence number", "license number",
    },
    "country": {"land", "country"},
    "valid_from_text": {"licens fr o m", "licens fr.o.m", "valid from", "licence valid from"},
    "valid_to_text": {"licens t o m", "licens t.o.m", "valid to", "licence valid to"},
    "licence_type_text": {"licenstyp", "licence type", "license type", "licence class", "license class"},
    "listing_text": {"notering", "listing", "note"},
    "listing_type": {"noteringstyp", "listing type"},
    "listing_url": {"noteringswebbadress", "listing url", "listing website"},
    "place_address_1": {"platsadress 1", "place address 1"},
    "place_address_2": {"platsadress 2", "place address 2"},
    "place_country": {"platsland", "place country"},
    "place_name": {"platsnamn", "place name"},
    "place_postcode": {"platspostnr", "place postcode"},
    "place_city": {"platsstad", "place city"},
    "postcode": {"postnr", "postcode", "postal code"},
    "city": {"stad", "city"},
    "status_text": {"status"},
    "website_raw": {"webbadress", "website", "website url", "domain"},
}


def _normalize_header_label(value: Any) -> str:
    text = _clean_text(value).casefold()
    text = text.replace("–", "-").replace("—", "-")
    text = re.sub(r"[^0-9a-zåäöüéèêëçñ]+", " ", text)
    text = _clean_text(text)
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def _workbook_header_map(labels: Sequence[str]) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    aliases = {
        key: {_normalize_header_label(alias) for alias in values}
        for key, values in _HEADER_ALIASES.items()
    }
    for index, raw in enumerate(labels):
        normalized = _normalize_header_label(raw)
        if not normalized:
            continue
        for key, mapped_aliases in aliases.items():
            if normalized in mapped_aliases:
                mapping.setdefault(key, index)
    return mapping


def parse_sweden_workbook_xlsx(
    payload: bytes,
    *,
    source_url: str = EXPORT_XLSX_URL,
    warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Parse the full workbook and keep only commercial online/betting rows."""
    warnings_list = warnings if warnings is not None else []
    workbook = _read_xlsx_visible_sheet(payload)
    rows = workbook["rows"]
    if not rows:
        raise ValidationError("empty_table:workbook")
    header_row = rows[0]
    labels = [header_row.get(index, "") for index in range(max(header_row) + 1)]
    mapping = _workbook_header_map(labels)
    required = {
        "operator_name", "licence_type_text", "valid_from_text",
        "status_text", "website_raw",
    }
    if not required <= set(mapping):
        missing = sorted(required - set(mapping))
        raise ValidationError("missing_headers:workbook:" + ",".join(missing))
    class_counts_all: Counter = Counter()
    class_counts_included: Counter = Counter()
    filtered_rows: List[Dict[str, Any]] = []
    total_rows = 0
    excluded_rows = 0
    for values in rows[1:]:
        if not any(_clean_text(value) for value in values.values()):
            continue
        total_rows += 1
        def pick(key: str, default: str = "") -> str:
            index = mapping.get(key)
            if index is None:
                return default
            return _clean_text(values.get(index, default))
        licence_type_text = pick("licence_type_text")
        class_meta = _classify_licence_class(licence_type_text)
        class_counts_all[licence_type_text or "(blank)"] += 1
        if class_meta is None:
            excluded_rows += 1
            continue
        operator_name = pick("operator_name")
        if not operator_name:
            raise ValidationError(
                f"empty_identifier:workbook:operator_name:{total_rows}"
            )
        licence_class = class_meta["licence_class"]
        class_counts_included[licence_class] += 1
        valid_from_raw = pick("valid_from_text") or None
        valid_to_raw = pick("valid_to_text") or None
        valid_from = None
        valid_to = None
        if valid_from_raw:
            try:
                valid_from = _parse_date(
                    valid_from_raw,
                    context=f"workbook:{total_rows}:valid_from",
                )
            except ValidationError:
                warnings_list.append(
                    f"invalid_valid_from:workbook:{operator_name}:{valid_from_raw}"
                )
        else:
            warnings_list.append(
                f"missing_valid_from:workbook:{operator_name}"
            )
        if valid_to_raw:
            try:
                valid_to = _parse_date(
                    valid_to_raw,
                    context=f"workbook:{total_rows}:valid_to",
                )
            except ValidationError:
                warnings_list.append(
                    f"invalid_valid_to:workbook:{operator_name}:{valid_to_raw}"
                )
        status_info = _normalize_status(pick("status_text"))
        website_raw = pick("website_raw") or None
        website = _normalize_website_fields(website_raw) if website_raw else None
        if website_raw and website is None:
            warnings_list.append(
                f"non_domain_website_value:{operator_name}:{website_raw}"
            )
        raw_fields: Dict[str, str] = {}
        for index, value in sorted(values.items()):
            if index < len(labels) and _clean_text(value):
                header_name = _clean_text(labels[index]) or f"column_{index + 1}"
                raw_fields[header_name] = _clean_text(value)
        filtered_rows.append({
            "row_index": len(filtered_rows) + 1,
            "source_row_index": total_rows,
            "operator_name": operator_name,
            "operator_name_normalized": _normalize_party_name(operator_name),
            "licence_identifier": pick("licence_identifier") or None,
            "store_id": pick("store_id") or None,
            "licence_type_text": licence_type_text,
            "licence_class": licence_class,
            "licence_class_english": class_meta["english"],
            "licence_type_id": class_meta["licence_type_id"],
            "valid_from_text": valid_from_raw,
            "valid_from": valid_from,
            "valid_to_text": valid_to_raw,
            "valid_to": valid_to,
            "is_open_ended": valid_to_raw is None,
            "status_text": status_info["status_text"],
            "status": status_info["status"],
            "address_1": pick("address_1") or None,
            "address_2": pick("address_2") or None,
            "country": pick("country") or None,
            "postcode": pick("postcode") or None,
            "city": pick("city") or None,
            "website_raw": website_raw,
            "website": website,
            "website_status": (
                "parsed_domain" if website is not None
                else "not_published" if website_raw is None
                else "non_domain_value"
            ),
            "listing_text": pick("listing_text") or None,
            "listing_type": pick("listing_type") or None,
            "listing_url": pick("listing_url") or None,
            "place_name": pick("place_name") or None,
            "place_address_1": pick("place_address_1") or None,
            "place_address_2": pick("place_address_2") or None,
            "place_country": pick("place_country") or None,
            "place_postcode": pick("place_postcode") or None,
            "place_city": pick("place_city") or None,
            "raw_fields": raw_fields,
            "source_url": source_url,
        })
    if not filtered_rows:
        raise ValidationError("empty_filtered_table:workbook")
    return {
        "kind": "workbook",
        "url": source_url,
        "sheet_name": workbook["sheet_name"],
        "rows": filtered_rows,
        "total_rows": total_rows,
        "filtered_rows": len(filtered_rows),
        "excluded_rows": excluded_rows,
        "class_counts_all": dict(sorted(class_counts_all.items())),
        "class_counts_included": dict(sorted(class_counts_included.items())),
        "excluded_class_counts": dict(sorted(
            {
                key: value for key, value in class_counts_all.items()
                if _classify_licence_class(key) is None
            }.items()
        )),
        "filter": {
            "included_licence_classes": list(INCLUDED_LICENCE_CLASSES),
            "included_licence_class_names": [
                "Kommersiellt online",
                "Kommersiellt vadhållning",
            ],
            "rule": (
                "Keep only workbook rows whose Licenstyp is commercial "
                "online gaming or commercial betting."
            ),
            "excluded_rows": excluded_rows,
            "included_rows": len(filtered_rows),
        },
        "data_sha256": _sha256_json([
            {
                "operator_name": row["operator_name"],
                "licence_identifier": row["licence_identifier"],
                "licence_type_text": row["licence_type_text"],
                "licence_class": row["licence_class"],
                "valid_from": row["valid_from"],
                "valid_to": row["valid_to"],
                "status_text": row["status_text"],
                "website_raw": row["website_raw"],
            }
            for row in filtered_rows
        ]),
        "warnings": sorted(set(warnings_list)),
    }


# ---------------------------------------------------------------------------
# Source payload parsing
# ---------------------------------------------------------------------------

def _download_bytes(entry: Any) -> bytes:
    if isinstance(entry, (bytes, bytearray)):
        return bytes(entry)
    if not isinstance(entry, dict):
        raise ValidationError("invalid_download_entry")
    for key in ("bytes", "content", "xlsx_bytes"):
        value = entry.get(key)
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        if isinstance(value, str) and key == "bytes":
            try:
                return base64.b64decode(value, validate=True)
            except Exception:  # noqa: BLE001
                return value.encode("utf-8")
    for key in ("base64", "content_base64", "xlsx_base64", "data_base64"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            try:
                return base64.b64decode(value, validate=True)
            except Exception as exc:  # noqa: BLE001
                raise ValidationError(f"invalid_download_base64:{key}") from exc
    path_value = entry.get("path")
    if path_value:
        try:
            return Path(str(path_value)).read_bytes()
        except OSError as exc:
            raise ValidationError("download_path_unreadable") from exc
    raise ValidationError("missing_download_bytes")


def parse_sweden_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    pages_raw = payload.get("pages")
    if pages_raw is not None and not isinstance(pages_raw, dict):
        raise ValidationError("invalid_payload:pages")
    pages_raw = pages_raw or {}
    downloads_raw = payload.get("downloads")
    if downloads_raw is not None and not isinstance(downloads_raw, dict):
        raise ValidationError("invalid_payload:downloads")
    downloads_raw = downloads_raw or {}
    source_url = _clean_text(payload.get("source_url")) or REGISTER_PAGE_URL
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    page_entry = pages_raw.get("register_page")
    if page_entry is None and payload.get("register_page_html") is not None:
        page_entry = payload.get("register_page_html")
    if page_entry is None:
        raise ValidationError("missing_page:register_page")
    if isinstance(page_entry, dict):
        page_url = _clean_text(page_entry.get("url")) or source_url
        raw_html = page_entry.get("html")
        if raw_html is None:
            raw_html = page_entry.get("content")
        if raw_html is None:
            raw_html = page_entry.get("body")
        page_sha = _clean_text(page_entry.get("sha256")) or None
        page_byte_length = page_entry.get("byte_length")
        page_content_type = _clean_text(page_entry.get("content_type")) or None
        page_http_status = page_entry.get("http_status")
    elif isinstance(page_entry, (str, bytes, bytearray)):
        page_url = source_url
        raw_html = page_entry
        page_sha = None
        page_byte_length = None
        page_content_type = None
        page_http_status = None
    else:
        raise ValidationError("invalid_page:register_page")
    if raw_html is None:
        raise ValidationError("empty_page:register_page")
    html_text = _decode_html(raw_html)
    if not html_text.strip():
        raise ValidationError("empty_page:register_page")
    page = parse_sweden_register_html(html_text, source_url=page_url)
    html_bytes = html_text.encode("utf-8")
    try:
        page_byte_length = (
            int(page_byte_length) if page_byte_length is not None
            else len(html_bytes)
        )
    except (TypeError, ValueError):
        page_byte_length = len(html_bytes)
    try:
        page_http_status = (
            int(page_http_status) if page_http_status is not None else None
        )
    except (TypeError, ValueError):
        page_http_status = None

    workbook_raw = downloads_raw.get("workbook")
    if workbook_raw is None and payload.get("workbook_xlsx") is not None:
        workbook_raw = payload.get("workbook_xlsx")
    if workbook_raw is None:
        raise ValidationError("missing_download:workbook")
    workbook_url = EXPORT_XLSX_URL
    workbook_sha = None
    workbook_byte_length = None
    workbook_content_type = None
    workbook_http_status = None
    if isinstance(workbook_raw, dict):
        workbook_url = _clean_text(workbook_raw.get("url")) or EXPORT_XLSX_URL
        workbook_sha = _clean_text(workbook_raw.get("sha256")) or None
        workbook_byte_length = workbook_raw.get("byte_length")
        workbook_content_type = _clean_text(workbook_raw.get("content_type")) or None
        workbook_http_status = workbook_raw.get("http_status")
    workbook_bytes = _download_bytes(workbook_raw)
    if not workbook_bytes.startswith(b"PK\x03\x04"):
        raise ValidationError("invalid_xlsx_payload:workbook")
    try:
        workbook_byte_length = (
            int(workbook_byte_length) if workbook_byte_length is not None
            else len(workbook_bytes)
        )
    except (TypeError, ValueError):
        workbook_byte_length = len(workbook_bytes)
    try:
        workbook_http_status = (
            int(workbook_http_status) if workbook_http_status is not None else None
        )
    except (TypeError, ValueError):
        workbook_http_status = None
    warnings: List[str] = list(page.get("warnings") or [])
    workbook = parse_sweden_workbook_xlsx(
        workbook_bytes,
        source_url=workbook_url,
        warnings=warnings,
    )
    warnings.extend(workbook.get("warnings") or [])
    documents = {
        "register_page": {
            "kind": "register_page",
            "present": True,
            "url": page_url,
            "title": page.get("title"),
            "canonical_url": page.get("canonical_url"),
            "page_modified_at": page.get("page_modified_at"),
            "description": page.get("description"),
            "heading": page.get("heading"),
            "intro_text": page.get("intro_text"),
            "sha256": page_sha or _sha256_bytes(html_bytes),
            "data_sha256": page.get("data_sha256"),
            "byte_length": page_byte_length,
            "content_type": page_content_type,
            "http_status": page_http_status,
        },
        "workbook": {
            "kind": "workbook",
            "present": True,
            "url": workbook_url,
            "filename": unquote(urlsplit(workbook_url).path.rsplit("/", 1)[-1])
            or "LicenseRegistryExcel.xlsx",
            "sheet_name": workbook.get("sheet_name"),
            "sha256": workbook_sha or _sha256_bytes(workbook_bytes),
            "data_sha256": workbook.get("data_sha256"),
            "byte_length": workbook_byte_length,
            "content_type": workbook_content_type,
            "http_status": workbook_http_status,
            "total_rows": workbook.get("total_rows"),
            "filtered_rows": workbook.get("filtered_rows"),
            "excluded_rows": workbook.get("excluded_rows"),
            "class_counts_all": workbook.get("class_counts_all") or {},
            "class_counts_included": workbook.get("class_counts_included") or {},
            "excluded_class_counts": workbook.get("excluded_class_counts") or {},
            "filter": workbook.get("filter") or {},
        },
    }
    return {
        "source_url": page_url,
        "workbook_url": workbook_url,
        "retrieved_at": retrieved_at,
        "documents": documents,
        "register_page": page,
        "workbook": workbook,
        "rows": workbook.get("rows") or [],
        "warnings": sorted(set(warnings)),
    }


# ---------------------------------------------------------------------------
# Canonical content hash
# ---------------------------------------------------------------------------

def _canonical_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "operator_name": row.get("operator_name"),
        "operator_name_normalized": row.get("operator_name_normalized"),
        "licence_identifier": row.get("licence_identifier"),
        "licence_type_text": row.get("licence_type_text"),
        "licence_class": row.get("licence_class"),
        "valid_from": row.get("valid_from"),
        "valid_to": row.get("valid_to"),
        "status_text": row.get("status_text"),
        "status": row.get("status"),
        "address_1": row.get("address_1"),
        "country": row.get("country"),
        "postcode": row.get("postcode"),
        "city": row.get("city"),
        "website_raw": row.get("website_raw"),
        "website": (
            {
                "raw": row["website"].get("raw"),
                "url": row["website"].get("url"),
                "host": row["website"].get("host"),
                "domain": row["website"].get("domain"),
                "path": row["website"].get("path"),
                "query": row["website"].get("query"),
            }
            if isinstance(row.get("website"), dict)
            else None
        ),
        "listing_text": row.get("listing_text"),
        "listing_type": row.get("listing_type"),
        "listing_url": row.get("listing_url"),
        "place_name": row.get("place_name"),
        "place_city": row.get("place_city"),
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    documents = source.get("documents") or {}
    page_doc = documents.get("register_page") or {}
    workbook_doc = documents.get("workbook") or {}
    canonical_documents = {
        "register_page": {
            "present": bool(page_doc.get("present")),
            "title": page_doc.get("title"),
            "canonical_url": page_doc.get("canonical_url"),
            "page_modified_at": page_doc.get("page_modified_at"),
            "heading": page_doc.get("heading"),
        },
        "workbook": {
            "present": bool(workbook_doc.get("present")),
            "sheet_name": workbook_doc.get("sheet_name"),
            "filter": workbook_doc.get("filter"),
        },
    }
    workbook = source.get("workbook") or {}
    workbook_summary = {
        "total_rows": workbook.get("total_rows"),
        "filtered_rows": workbook.get("filtered_rows"),
        "excluded_rows": workbook.get("excluded_rows"),
        "class_counts_all": workbook.get("class_counts_all") or {},
        "class_counts_included": workbook.get("class_counts_included") or {},
        "excluded_class_counts": workbook.get("excluded_class_counts") or {},
    }
    rows = sorted(
        (_canonical_row(row) for row in source.get("rows") or []),
        key=lambda item: (
            str(item.get("operator_name_normalized") or ""),
            str(item.get("licence_class") or ""),
            str(item.get("licence_identifier") or ""),
            str(item.get("valid_from") or ""),
            str(item.get("valid_to") or ""),
            str(item.get("website_raw") or ""),
            str(item.get("status_text") or ""),
        ),
    )
    return {
        "documents": canonical_documents,
        "workbook_summary": workbook_summary,
        "workbook_rows": rows,
    }


def compute_sweden_content_hash(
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

def build_sweden_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    raw_rows = [copy.deepcopy(row) for row in (source.get("rows") or [])]
    if not raw_rows:
        raise ValidationError("empty_table:workbook")
    workbook = copy.deepcopy(source.get("workbook") or {})
    documents = copy.deepcopy(source.get("documents") or {})
    warnings: List[str] = list(source.get("warnings") or [])
    page_url = (
        (documents.get("register_page") or {}).get("url")
        or source.get("source_url")
        or REGISTER_PAGE_URL
    )
    workbook_url = (
        (documents.get("workbook") or {}).get("url")
        or source.get("workbook_url")
        or EXPORT_XLSX_URL
    )
    for row in raw_rows:
        licence_class = str(row.get("licence_class") or "")
        if licence_class not in INCLUDED_LICENCE_CLASSES:
            raise ValidationError(
                f"excluded_licence_class_in_rows:{row.get('operator_name')}:{licence_class}"
            )

    operators_by_key: Dict[str, Dict[str, Any]] = {}
    licences_by_key: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    licence_domains: List[Dict[str, Any]] = []
    operator_row_indexes: Dict[str, List[int]] = {}
    for row in raw_rows:
        operator_name = _clean_text(row.get("operator_name"))
        normalized_name = (
            _clean_text(row.get("operator_name_normalized"))
            or _normalize_party_name(operator_name)
        )
        if not operator_name or not normalized_name:
            raise ValidationError(
                f"empty_identifier:workbook:operator_name:{row.get('source_row_index')}"
            )
        operator_id = _stable_id("se-operator", normalized_name)
        operator = operators_by_key.get(operator_id)
        if operator is None:
            operator = {
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": normalized_name,
                "operator_name_variants": {operator_name},
                "licence_ids": set(),
                "licence_identifiers": set(),
                "licence_classes": set(),
                "domain_names": set(),
                "review_required": False,
            }
            operators_by_key[operator_id] = operator
        else:
            operator["operator_name_variants"].add(operator_name)

        if row.get("licence_identifier"):
            licence_key = (
                normalized_name,
                row.get("licence_identifier"),
                row.get("licence_class") or "",
            )
        else:
            licence_key = (
                normalized_name,
                "",
                row.get("licence_class") or "",
                row.get("valid_from") or row.get("valid_from_text") or "",
                row.get("valid_to") or row.get("valid_to_text") or "",
                row.get("status_text") or "",
            )
        licence_id = _stable_id(
            "se-licence",
            "|".join(str(item) for item in licence_key),
        )
        licence = licences_by_key.get(licence_key)
        if licence is None:
            licence = {
                "licence_id": licence_id,
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": normalized_name,
                "licence_identifier": row.get("licence_identifier"),
                "licence_number": row.get("licence_identifier"),
                "store_id": row.get("store_id"),
                "licence_type_text": row.get("licence_type_text") or "",
                "licence_class": row.get("licence_class") or "",
                "licence_class_english": row.get("licence_class_english") or "",
                "licence_type_id": row.get("licence_type_id"),
                "valid_from_text": row.get("valid_from_text"),
                "valid_from": row.get("valid_from"),
                "valid_to_text": row.get("valid_to_text"),
                "valid_to": row.get("valid_to"),
                "is_open_ended": bool(row.get("is_open_ended")),
                "status_text": row.get("status_text") or "",
                "status": row.get("status") or "unknown",
                "address_1": row.get("address_1"),
                "address_2": row.get("address_2"),
                "country": row.get("country"),
                "postcode": row.get("postcode"),
                "city": row.get("city"),
                "source_url": row.get("source_url") or workbook_url,
                "source_row_indexes": [],
                "domains": [],
                "domain_names": [],
                "website_rows": [],
            }
            licences_by_key[licence_key] = licence
        if licence_id not in operator["licence_ids"]:
            operator["licence_ids"].add(licence_id)
        if licence.get("licence_identifier"):
            operator["licence_identifiers"].add(licence["licence_identifier"])
        operator["licence_classes"].add(licence.get("licence_class") or "")
        licence["source_row_indexes"].append(row.get("source_row_index"))
        website = row.get("website")
        licence["website_rows"].append({
            "source_row_index": row.get("source_row_index"),
            "website_raw": row.get("website_raw"),
            "website_status": row.get("website_status"),
            "website": website,
        })
        if isinstance(website, dict) and website.get("domain"):
            domain = str(website.get("domain") or "")
            link_key = (
                licence_id,
                str(website.get("host") or ""),
                str(website.get("path") or ""),
                str(website.get("query") or ""),
                str(row.get("source_row_index") or ""),
            )
            link = {
                "link_id": _stable_id(
                    "se-licence-domain",
                    "|".join(str(item) for item in link_key),
                ),
                "licence_id": licence_id,
                "operator_id": operator_id,
                "operator_name": operator_name,
                "operator_name_normalized": normalized_name,
                "licence_number": licence.get("licence_number"),
                "licence_identifier": licence.get("licence_identifier"),
                "licence_type_text": licence.get("licence_type_text"),
                "licence_class": licence.get("licence_class"),
                "licence_class_english": licence.get("licence_class_english"),
                "status_text": licence.get("status_text"),
                "status": licence.get("status"),
                "valid_from": licence.get("valid_from"),
                "valid_to": licence.get("valid_to"),
                "raw_url": website.get("raw"),
                "url": website.get("url"),
                "scheme": website.get("scheme"),
                "host": website.get("host"),
                "domain": domain,
                "path": website.get("path") or "",
                "query": website.get("query") or "",
                "source_row_index": row.get("source_row_index"),
                "source_url": row.get("source_url") or workbook_url,
                "review_required": False,
            }
            licence_domains.append(link)
            licence["domains"].append({
                "domain": domain,
                "host": website.get("host"),
                "raw": website.get("raw"),
                "url": website.get("url"),
                "path": website.get("path") or "",
                "query": website.get("query") or "",
                "source_row_index": row.get("source_row_index"),
                "link_id": link["link_id"],
            })
            operator["domain_names"].add(domain)
            if domain not in licence["domain_names"]:
                licence["domain_names"].append(domain)
        else:
            if row.get("website_status") == "non_domain_value":
                licence["review_required"] = True

    operators: List[Dict[str, Any]] = []
    for operator in sorted(
        operators_by_key.values(),
        key=lambda item: (
            str(item.get("operator_name") or "").casefold(),
            str(item.get("operator_id") or ""),
        ),
    ):
        operator["company_name"] = operator["operator_name"]
        operator["company_name_normalized"] = operator["operator_name_normalized"]
        operator["operator_name_variants"] = sorted(operator["operator_name_variants"])
        operator["company_name_variants"] = list(operator["operator_name_variants"])
        operator["licence_ids"] = sorted(operator["licence_ids"])
        operator["licence_identifiers"] = sorted(operator["licence_identifiers"])
        operator["licence_numbers"] = list(operator["licence_identifiers"])
        operator["licence_classes"] = sorted(operator["licence_classes"])
        operator["domain_names"] = sorted(operator["domain_names"])
        operator["domains"] = list(operator["domain_names"])
        operator["licences"] = [
            licence
            for licence in licences_by_key.values()
            if licence["operator_id"] == operator["operator_id"]
        ]
        operator["licences"].sort(
            key=lambda item: (
                str(item.get("licence_class") or ""),
                str(item.get("licence_identifier") or ""),
                str(item.get("valid_from") or ""),
                str(item.get("licence_id") or ""),
            )
        )
        operator["licence_count"] = len(operator["licences"])
        operator["status_counts"] = dict(sorted(Counter(
            str(item.get("status") or "unknown")
            for item in operator["licences"]
        ).items()))
        operator["review_required"] = any(
            bool(item.get("review_required")) for item in operator["licences"]
        )
        operators.append(operator)

    licences: List[Dict[str, Any]] = []
    for licence in sorted(
        licences_by_key.values(),
        key=lambda item: (
            str(item.get("operator_name") or "").casefold(),
            str(item.get("licence_class") or ""),
            str(item.get("licence_identifier") or ""),
            str(item.get("licence_id") or ""),
        ),
    ):
        licence["domains"].sort(
            key=lambda item: (
                str(item.get("domain") or ""),
                str(item.get("host") or ""),
                str(item.get("path") or ""),
                str(item.get("source_row_index") or ""),
            )
        )
        licence["domain_names"] = sorted(set(licence.get("domain_names") or []))
        licence["source_row_indexes"] = sorted(set(
            int(item) for item in licence.get("source_row_indexes") or []
            if item is not None
        ))
        licence["website_rows"].sort(
            key=lambda item: int(item.get("source_row_index") or 0)
        )
        licence["website_status_counts"] = dict(sorted(Counter(
            str(item.get("website_status") or "unknown")
            for item in licence["website_rows"]
        ).items()))
        licence["review_required"] = bool(
            licence.get("review_required")
            or any(
                item.get("website_status") == "non_domain_value"
                for item in licence["website_rows"]
            )
        )
        licences.append(licence)

    licence_domains.sort(
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("operator_name") or ""),
            str(item.get("licence_number") or ""),
            str(item.get("source_row_index") or ""),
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
                "operator_ids": set(),
                "operator_names": set(),
                "licence_classes": set(),
                "link_ids": set(),
                "review_required": False,
            }
            domain_aggregates[domain] = aggregate
        aggregate["hosts"].add(str(link.get("host") or ""))
        aggregate["licence_ids"].add(str(link.get("licence_id") or ""))
        if link.get("licence_number"):
            aggregate["licence_numbers"].add(str(link.get("licence_number")))
        aggregate["operator_ids"].add(str(link.get("operator_id") or ""))
        aggregate["operator_names"].add(str(link.get("operator_name") or ""))
        aggregate["licence_classes"].add(str(link.get("licence_class") or ""))
        aggregate["link_ids"].add(str(link.get("link_id") or ""))
        if link.get("review_required"):
            aggregate["review_required"] = True
    domains: List[Dict[str, Any]] = []
    for domain in sorted(domain_aggregates):
        aggregate = domain_aggregates[domain]
        licence_ids = sorted(filter(None, aggregate["licence_ids"]))
        operator_ids = sorted(filter(None, aggregate["operator_ids"]))
        domains.append({
            "domain": domain,
            "hosts": sorted(filter(None, aggregate["hosts"])),
            "licence_ids": licence_ids,
            "licence_numbers": sorted(filter(None, aggregate["licence_numbers"])),
            "operator_ids": operator_ids,
            "operator_names": sorted(filter(None, aggregate["operator_names"])),
            "licence_classes": sorted(filter(None, aggregate["licence_classes"])),
            "link_ids": sorted(filter(None, aggregate["link_ids"])),
            "licence_count": len(licence_ids),
            "operator_count": len(operator_ids),
            "link_count": len(aggregate["link_ids"]),
            "is_multi_licence": len(licence_ids) > 1,
            "is_multi_operator": len(operator_ids) > 1,
            "review_required": bool(aggregate["review_required"]),
        })

    filter_meta = dict(workbook.get("filter") or {})
    filter_meta.update({
        "applied": True,
        "included_licence_classes": list(INCLUDED_LICENCE_CLASSES),
        "included_licence_type_names": [
            "Kommersiellt online",
            "Kommersiellt vadhållning",
        ],
        "workbook_total_rows": workbook.get("total_rows"),
        "workbook_filtered_rows": workbook.get("filtered_rows"),
        "workbook_excluded_rows": workbook.get("excluded_rows"),
        "class_counts_all": workbook.get("class_counts_all") or {},
        "class_counts_included": workbook.get("class_counts_included") or {},
        "excluded_class_counts": workbook.get("excluded_class_counts") or {},
    })

    status_counts = dict(sorted(Counter(
        str(item.get("status") or "unknown") for item in licences
    ).items()))
    class_counts = dict(sorted(Counter(
        str(item.get("licence_class") or "unknown") for item in licences
    ).items()))
    counts = {
        "workbook_total_rows": int(workbook.get("total_rows") or 0),
        "workbook_filtered_rows": int(workbook.get("filtered_rows") or 0),
        "workbook_excluded_rows": int(workbook.get("excluded_rows") or 0),
        "operators": len(operators),
        "licences": len(licences),
        "licence_domains": len(licence_domains),
        "unique_domains": len(domains),
        "domains_with_multiple_licences": sum(
            1 for item in domains if item.get("is_multi_licence")
        ),
        "domains_with_multiple_operators": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "commercial_online_licences": class_counts.get("commercial_online", 0),
        "commercial_betting_licences": class_counts.get("commercial_betting", 0),
        "active_licences": status_counts.get("active", 0),
        "inactive_or_other_status_licences": sum(
            value for key, value in status_counts.items() if key != "active"
        ),
        "licences_without_domain": sum(
            1 for item in licences if not item.get("domains")
        ),
        "licences_without_expiry": sum(
            1 for item in licences if item.get("valid_to") is None
        ),
        "licences_without_status": sum(
            1 for item in licences if not item.get("status_text")
        ),
        "licences_with_non_domain_website_value": sum(
            1 for item in licences
            if "non_domain_value" in (item.get("website_status_counts") or {})
        ),
        "licences_with_review_required": sum(
            1 for item in licences if item.get("review_required")
        ),
        "operators_with_review_required": sum(
            1 for item in operators if item.get("review_required")
        ),
    }
    page_doc = documents.get("register_page") or {}
    workbook_doc = documents.get("workbook") or {}
    tables = {
        "register_page": {
            "present": bool(page_doc.get("present", True)),
            "url": page_doc.get("url"),
            "title": page_doc.get("title"),
            "canonical_url": page_doc.get("canonical_url"),
            "page_modified_at": page_doc.get("page_modified_at"),
            "heading": page_doc.get("heading"),
            "intro_text": page_doc.get("intro_text"),
            "sha256": page_doc.get("sha256"),
            "data_sha256": page_doc.get("data_sha256"),
            "byte_length": page_doc.get("byte_length"),
            "http_status": page_doc.get("http_status"),
            "fields": ["title", "heading", "intro_text"],
        },
        "workbook": {
            "present": bool(workbook_doc.get("present", True)),
            "url": workbook_doc.get("url"),
            "filename": workbook_doc.get("filename"),
            "sheet_name": workbook_doc.get("sheet_name"),
            "sha256": workbook_doc.get("sha256"),
            "data_sha256": workbook_doc.get("data_sha256"),
            "byte_length": workbook_doc.get("byte_length"),
            "content_type": workbook_doc.get("content_type"),
            "http_status": workbook_doc.get("http_status"),
            "total_rows": workbook.get("total_rows"),
            "filtered_rows": workbook.get("filtered_rows"),
            "excluded_rows": workbook.get("excluded_rows"),
            "class_counts_all": workbook.get("class_counts_all") or {},
            "class_counts_included": workbook.get("class_counts_included") or {},
            "excluded_class_counts": workbook.get("excluded_class_counts") or {},
            "fields": [
                "row_index", "source_row_index", "operator_name",
                "licence_identifier", "licence_type_text", "licence_class",
                "valid_from", "valid_to", "status", "website_raw",
            ],
        },
    }

    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": page_url,
        "register_url": page_url,
        "workbook_url": workbook_url,
        "parser_version": PARSER_VERSION,
        "filter": filter_meta,
        "counts": counts,
        "status_counts": {
            "licences": status_counts,
            "licence_classes": class_counts,
        },
        "notes": [
            "Only commercial online (Kommersiellt online) and commercial betting (Kommersiellt vadhållning) licence classes are included; all other workbook classes are counted as excluded.",
            "Words with non-domain website values (for example 'App: GGPoker') are retained as raw values with a warning and are never guessed into domains.",
            "Blank expiry dates in the source workbook are preserved as null with is_open_ended=true.",
            "Licence identifiers (Inlösar-ID) and workbook row indexes are preserved; repeated rows for the same licence represent multiple published website links.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; warnings are retained for review.",
        ],
        "tables": tables,
        "documents": documents,
        "warnings": sorted(set(warnings)),
        "operators": operators,
        "licences": licences,
        "licence_domains": licence_domains,
        "domains": domains,
    }


def parse_sweden_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_sweden_index(parse_sweden_source_payload(payload, now=now))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_sweden_register(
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
    for kind in PAGE_KINDS:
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

    operator_map: Dict[str, Dict[str, Any]] = {}
    for operator in index.get("operators") or []:
        if not isinstance(operator, dict):
            raise ValidationError("invalid_operator")
        operator_id = str(operator.get("operator_id") or "").strip()
        if not operator_id:
            raise ValidationError("empty_identifier:operators:operator_id")
        if operator_id in operator_map:
            raise ValidationError(
                f"duplicate_identifier:operators:{operator_id}"
            )
        if not str(operator.get("operator_name") or "").strip():
            raise ValidationError(
                f"empty_identifier:operators:operator_name:{operator_id}"
            )
        if not isinstance(operator.get("licence_ids"), list):
            raise ValidationError(f"invalid_operator_licence_ids:{operator_id}")
        operator_map[operator_id] = operator

    licence_map: Dict[str, Dict[str, Any]] = {}
    licence_keys: set = set()
    for licence in index.get("licences") or []:
        if not isinstance(licence, dict):
            raise ValidationError("invalid_licence")
        licence_id = str(licence.get("licence_id") or "").strip()
        if not licence_id:
            raise ValidationError("empty_identifier:licences:licence_id")
        if licence_id in licence_map:
            raise ValidationError(
                f"duplicate_identifier:licences:{licence_id}"
            )
        operator_id = str(licence.get("operator_id") or "")
        if operator_id not in operator_map:
            raise ValidationError(
                f"missing_operator_reference:licences:{licence_id}"
            )
        if not str(licence.get("operator_name") or "").strip():
            raise ValidationError(
                f"empty_identifier:licences:operator_name:{licence_id}"
            )
        if licence.get("licence_class") not in INCLUDED_LICENCE_CLASSES:
            raise ValidationError(
                f"unexpected_licence_class:licences:{licence_id}:{licence.get('licence_class')}"
            )
        if not str(licence.get("licence_type_text") or "").strip():
            raise ValidationError(
                f"empty_identifier:licences:licence_type_text:{licence_id}"
            )
        for date_key in ("valid_from", "valid_to"):
            value = licence.get(date_key)
            if value is not None and not _is_iso_date(value):
                raise ValidationError(
                    f"invalid_date:licences:{licence_id}:{date_key}"
                )
        if (
            licence.get("valid_from")
            and licence.get("valid_to")
            and licence["valid_to"] < licence["valid_from"]
        ):
            raise ValidationError(f"invalid_date_range:licences:{licence_id}")
        if licence.get("licence_identifier"):
            key = (
                licence.get("operator_name_normalized"),
                licence.get("licence_identifier"),
                licence.get("licence_class"),
            )
        else:
            key = (
                licence.get("operator_name_normalized"),
                "",
                licence.get("licence_class"),
                licence.get("valid_from"),
                licence.get("valid_to"),
                licence.get("status_text"),
            )
        if key in licence_keys:
            raise ValidationError(
                f"duplicate_identifier:licences:{licence_id}"
            )
        licence_keys.add(key)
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

    for operator in operator_map.values():
        if sorted(operator.get("licence_ids") or []) != sorted(
            licence_id for licence_id, licence in licence_map.items()
            if licence.get("operator_id") == operator["operator_id"]
        ):
            raise ValidationError(
                f"licence_id_mismatch:operators:{operator['operator_id']}"
            )

    link_ids: set = set()
    link_keys: set = set()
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
        domain = str(link.get("domain") or "")
        host = str(link.get("host") or "")
        if not domain or not host:
            raise ValidationError(f"invalid_domain:licence_domains:{link_id}")
        expected = host[4:] if host.startswith("www.") else host
        if expected != domain:
            raise ValidationError(f"domain_mismatch:licence_domains:{link_id}")
        if not any(
            item.get("domain") == domain
            and item.get("host") == host
            and str(item.get("path") or "") == str(link.get("path") or "")
            and int(item.get("source_row_index") or 0)
            == int(link.get("source_row_index") or 0)
            for item in licence.get("domains") or []
        ):
            raise ValidationError(
                f"domain_link_mismatch:licence_domains:{licence_id}"
            )
        key = (
            licence_id,
            host,
            str(link.get("path") or ""),
            str(link.get("source_row_index") or ""),
        )
        if key in link_keys:
            raise ValidationError(
                f"duplicate_identifier:licence_domains:{link_id}"
            )
        link_keys.add(key)
        link_ids.add(link_id)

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
        for link_id in domain_row.get("link_ids") or []:
            if str(link_id) not in link_ids:
                raise ValidationError(
                    f"missing_link_reference:domains:{link_id}"
                )
        if int(domain_row.get("licence_count") or 0) != len(
            domain_row.get("licence_ids") or []
        ):
            raise ValidationError(f"licence_count_mismatch:domains:{domain}")
        if int(domain_row.get("operator_count") or 0) != len(
            domain_row.get("operator_ids") or []
        ):
            raise ValidationError(f"operator_count_mismatch:domains:{domain}")
        if int(domain_row.get("link_count") or 0) != len(
            domain_row.get("link_ids") or []
        ):
            raise ValidationError(f"link_count_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_operator")) != (
            int(domain_row.get("operator_count") or 0) > 1
        ):
            raise ValidationError(f"multi_operator_flag_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_licence")) != (
            int(domain_row.get("licence_count") or 0) > 1
        ):
            raise ValidationError(f"multi_licence_flag_mismatch:domains:{domain}")
    link_domains = {
        str(link.get("domain") or "") for link in index.get("licence_domains") or []
    }
    if link_domains - domain_names:
        raise ValidationError(
            f"missing_domain_aggregate:{sorted(link_domains - domain_names)[0]}"
        )

    derived_status = Counter(
        str(item.get("status") or "unknown") for item in licence_map.values()
    )
    derived_class = Counter(
        str(item.get("licence_class") or "unknown") for item in licence_map.values()
    )
    derived = {
        "operators": len(operator_map),
        "licences": len(licence_map),
        "licence_domains": len(link_ids),
        "unique_domains": len(domain_names),
        "domains_with_multiple_licences": sum(
            1 for item in index.get("domains") or []
            if item.get("is_multi_licence")
        ),
        "domains_with_multiple_operators": sum(
            1 for item in index.get("domains") or []
            if item.get("is_multi_operator")
        ),
        "commercial_online_licences": derived_class["commercial_online"],
        "commercial_betting_licences": derived_class["commercial_betting"],
        "active_licences": derived_status["active"],
        "inactive_or_other_status_licences": sum(
            value for key, value in derived_status.items() if key != "active"
        ),
        "licences_without_domain": sum(
            1 for item in licence_map.values() if not item.get("domains")
        ),
        "licences_without_expiry": sum(
            1 for item in licence_map.values() if item.get("valid_to") is None
        ),
        "licences_without_status": sum(
            1 for item in licence_map.values() if not item.get("status_text")
        ),
        "licences_with_non_domain_website_value": sum(
            1 for item in licence_map.values()
            if "non_domain_value" in (item.get("website_status_counts") or {})
        ),
        "licences_with_review_required": sum(
            1 for item in licence_map.values() if item.get("review_required")
        ),
        "operators_with_review_required": sum(
            1 for item in operator_map.values() if item.get("review_required")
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

def _licence_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for licence in index.get("licences") or []:
        licence_id = str(licence.get("licence_id") or "")
        if not licence_id:
            continue
        result[licence_id] = {
            "licence_id": licence_id,
            "operator_id": licence.get("operator_id"),
            "operator_name": licence.get("operator_name"),
            "licence_number": licence.get("licence_number"),
            "licence_class": licence.get("licence_class"),
            "status": licence.get("status"),
            "valid_from": licence.get("valid_from"),
            "valid_to": licence.get("valid_to"),
            "domain_names": sorted(licence.get("domain_names") or []),
        }
    return result


def _link_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for link in index.get("licence_domains") or []:
        link_id = str(link.get("link_id") or "")
        if not link_id:
            continue
        result[link_id] = {
            "licence_id": link.get("licence_id"),
            "operator_name": link.get("operator_name"),
            "domain": link.get("domain"),
            "host": link.get("host"),
            "path": link.get("path"),
            "url": link.get("url"),
            "licence_class": link.get("licence_class"),
        }
    return result


def _domain_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for domain in index.get("domains") or []:
        name = str(domain.get("domain") or "")
        if not name:
            continue
        result[name] = {
            "domain": name,
            "licence_ids": sorted(domain.get("licence_ids") or []),
            "operator_ids": sorted(domain.get("operator_ids") or []),
            "licence_count": domain.get("licence_count"),
            "operator_count": domain.get("operator_count"),
        }
    return result


def compute_sweden_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
    prev_licences = _licence_map(previous)
    new_licences = _licence_map(current)
    prev_links = _link_map(previous)
    new_links = _link_map(current)
    prev_domains = _domain_map(previous)
    new_domains = _domain_map(current)
    status_changes = []
    class_changes = []
    date_changes = []
    for licence_id in sorted(set(prev_licences) & set(new_licences)):
        before, after = prev_licences[licence_id], new_licences[licence_id]
        if before["status"] != after["status"]:
            status_changes.append({
                "licence_id": licence_id,
                "operator_name": after["operator_name"],
                "licence_number": after["licence_number"],
                "from": before["status"],
                "to": after["status"],
            })
        if before["licence_class"] != after["licence_class"]:
            class_changes.append({
                "licence_id": licence_id,
                "operator_name": after["operator_name"],
                "from": before["licence_class"],
                "to": after["licence_class"],
            })
        if before["valid_from"] != after["valid_from"] or before["valid_to"] != after["valid_to"]:
            date_changes.append({
                "licence_id": licence_id,
                "operator_name": after["operator_name"],
                "from": {
                    "valid_from": before["valid_from"],
                    "valid_to": before["valid_to"],
                },
                "to": {
                    "valid_from": after["valid_from"],
                    "valid_to": after["valid_to"],
                },
            })
    links_added = [new_links[item] for item in sorted(set(new_links) - set(prev_links))]
    links_removed = [prev_links[item] for item in sorted(set(prev_links) - set(new_links))]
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
        "operators_added": len(
            {
                licence.get("operator_id")
                for licence in new_licences.values()
                if licence.get("operator_id")
                and licence.get("operator_id") not in {
                    item.get("operator_id") for item in prev_licences.values()
                }
            }
        ),
        "operators_removed": len(
            {
                licence.get("operator_id")
                for licence in prev_licences.values()
                if licence.get("operator_id")
                and licence.get("operator_id") not in {
                    item.get("operator_id") for item in new_licences.values()
                }
            }
        ),
        "licences_added": len(set(new_licences) - set(prev_licences)),
        "licences_removed": len(set(prev_licences) - set(new_licences)),
        "licence_status_changes": status_changes[:100],
        "licence_status_change_count": len(status_changes),
        "licence_class_changes": class_changes[:100],
        "licence_class_change_count": len(class_changes),
        "licence_date_changes": date_changes[:100],
        "licence_date_change_count": len(date_changes),
        "licence_domains_added": links_added[:100],
        "licence_domains_added_count": len(links_added),
        "licence_domains_removed": links_removed[:100],
        "licence_domains_removed_count": len(links_removed),
        "domains_added": sorted(set(new_domains) - set(prev_domains)),
        "domains_added_count": len(set(new_domains) - set(prev_domains)),
        "domains_removed": sorted(set(prev_domains) - set(new_domains)),
        "domains_removed_count": len(set(prev_domains) - set(new_domains)),
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_sweden_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    filter_meta = index.get("filter") or {}
    lines: List[str] = [
        "Spelinspektionen (Swedish Gambling Authority) Licence Register — Commercial Online Gaming and Betting",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', REGISTER_PAGE_URL)}",
        f"Workbook URL: {index.get('workbook_url', EXPORT_XLSX_URL)}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "Filter: " + ", ".join(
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
            f"domains={len(operator.get('domain_names') or [])} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        for licence in operator.get("licences") or []:
            lines.append(
                f"  Licence {licence.get('licence_number') or '?'} "
                f"[{licence.get('licence_id', '')}] | "
                f"class={licence.get('licence_class', '')} ({licence.get('licence_type_text', '')}) | "
                f"status={licence.get('status_text', '')} | "
                f"from={licence.get('valid_from') or '?'} | "
                f"to={licence.get('valid_to') or 'open-ended'}"
            )
            for domain in licence.get("domains") or []:
                lines.append(
                    f"    Domain: {domain.get('raw', '')} "
                    f"[host={domain.get('host', '')} domain={domain.get('domain', '')} "
                    f"path={domain.get('path', '')} source_row={domain.get('source_row_index', '')}]"
                )
            if licence.get("website_status_counts", {}).get("non_domain_value"):
                for web_row in licence.get("website_rows") or []:
                    if web_row.get("website_status") == "non_domain_value":
                        lines.append(
                            f"    Non-domain website value: {web_row.get('website_raw', '')}"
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
            f"multi_operator={str(bool(domain.get('is_multi_operator'))).lower()} | "
            f"classes={','.join(domain.get('licence_classes') or [])}"
        )
    lines.append("")

    lines.extend(["WORKBOOK FILTER SUMMARY", ""])
    lines.append(
        f"Total workbook rows: {counts.get('workbook_total_rows', 0)} | "
        f"Included commercial rows: {counts.get('workbook_filtered_rows', 0)} | "
        f"Excluded rows: {counts.get('workbook_excluded_rows', 0)}"
    )
    for class_name, value in sorted((filter_meta.get("class_counts_all") or {}).items()):
        lines.append(f"  {class_name}: {value}")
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
        "Accept": "text/html,application/xhtml+xml,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*;q=0.8",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read()
            headers: Dict[str, str] = {}
            for name in (
                "Content-Type", "Content-Length", "ETag", "Last-Modified",
                "Content-Disposition",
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
                    "retry-after", "cache-control", "content-disposition",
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
    expect_xlsx: bool = False,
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
            print(f"sweden {label}: rate limited, retrying in {delay:.1f}s", file=sys.stderr)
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
        if expect_xlsx:
            if "html" in content_type or not payload.startswith(b"PK\x03\x04"):
                raise SourceUnavailable(f"unexpected_response:{label}")
        else:
            text = payload.decode("utf-8", errors="replace")
            lowered = text.casefold()
            if "just a moment..." in lowered or "enable javascript and cookies" in lowered:
                raise SourceUnavailable(f"challenge_detected:{label}")
            if content_type and "html" not in content_type:
                raise SourceUnavailable(f"unexpected_content_type:{label}")
        return payload, headers, status
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_sweden_payload(
    *,
    source_url: str = REGISTER_PAGE_URL,
    workbook_url: str = EXPORT_XLSX_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
) -> Dict[str, Any]:
    """Fetch the register page and the LicenseRegistryExcel workbook."""
    retrieved_at = _iso(_now_utc())
    requests_meta: List[Dict[str, Any]] = []
    page_bytes, page_headers, page_status = _fetch_bytes_with_retries(
        source_url,
        timeout=timeout,
        max_retries=max_retries,
        label="page:register_page",
    )
    page_html = page_bytes.decode("utf-8", errors="replace")
    if "license-registry-list" not in page_html and "licensregister" not in page_html.casefold():
        raise SourceUnavailable("unexpected_response:page:register_page")
    page_sha = _sha256_bytes(page_bytes)
    requests_meta.append({
        "kind": "register_page",
        "url": source_url,
        "status": "ok",
        "http_status": page_status,
        "sha256": page_sha,
        "byte_length": len(page_bytes),
    })
    if request_delay > 0:
        time.sleep(request_delay)
    workbook_bytes, workbook_headers, workbook_status = _fetch_bytes_with_retries(
        workbook_url,
        timeout=timeout,
        max_retries=max_retries,
        expect_xlsx=True,
        label="download:workbook",
    )
    workbook_sha = _sha256_bytes(workbook_bytes)
    filename = "LicenseRegistryExcel.xlsx"
    disposition = workbook_headers.get("content-disposition", "")
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disposition, re.I)
    if match:
        filename = unquote(match.group(1).strip())
    requests_meta.append({
        "kind": "workbook",
        "url": workbook_url,
        "status": "ok",
        "http_status": workbook_status,
        "sha256": workbook_sha,
        "byte_length": len(workbook_bytes),
    })
    return {
        "source_url": source_url,
        "workbook_url": workbook_url,
        "retrieved_at": retrieved_at,
        "pages": {
            "register_page": {
                "url": source_url,
                "html": page_html,
                "sha256": page_sha,
                "byte_length": len(page_bytes),
                "content_type": page_headers.get("content-type"),
                "http_status": page_status,
            }
        },
        "downloads": {
            "workbook": {
                "url": workbook_url,
                "filename": filename,
                "bytes": workbook_bytes,
                "sha256": workbook_sha,
                "byte_length": len(workbook_bytes),
                "content_type": workbook_headers.get("content-type"),
                "http_status": workbook_status,
            }
        },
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
    downloads_dir = raw_dir / "downloads"
    pages_dir.mkdir(parents=True, exist_ok=True)
    downloads_dir.mkdir(parents=True, exist_ok=True)
    pages_meta: Dict[str, Any] = {}
    raw_pages = raw_payload.get("pages") if isinstance(raw_payload, dict) else {}
    raw_pages = raw_pages if isinstance(raw_pages, dict) else {}
    entry = raw_pages.get("register_page")
    if isinstance(entry, dict):
        html_text = _decode_html(entry.get("html"))
        (pages_dir / "register_page.html").write_text(html_text, encoding="utf-8")
        meta = {key: value for key, value in entry.items() if key != "html"}
        meta["file"] = "pages/register_page.html"
        pages_meta["register_page"] = meta
    _atomic_write_json(raw_dir / "pages.json", pages_meta)
    downloads_meta: Dict[str, Any] = {}
    raw_downloads = (
        raw_payload.get("downloads") if isinstance(raw_payload, dict) else {}
    )
    raw_downloads = raw_downloads if isinstance(raw_downloads, dict) else {}
    entry = raw_downloads.get("workbook")
    if isinstance(entry, dict):
        try:
            payload_bytes = _download_bytes(entry)
            (downloads_dir / "workbook.xlsx").write_bytes(payload_bytes)
            meta = {
                key: value for key, value in entry.items()
                if key not in {"bytes", "content", "base64", "content_base64", "path"}
            }
            meta["file"] = "downloads/workbook.xlsx"
            downloads_meta["workbook"] = meta
        except ValidationError:
            pass
    _atomic_write_json(raw_dir / "downloads.json", downloads_meta)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_sweden_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = REGISTER_PAGE_URL,
    workbook_url: str = EXPORT_XLSX_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a filtered Sweden register snapshot."""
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
            raw_payload = fetch_sweden_payload(
                source_url=source_url,
                workbook_url=workbook_url,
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
        source = parse_sweden_source_payload(raw_payload, now=retrieved_dt)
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

    content_hash, component_hashes = compute_sweden_content_hash(source)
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
        index = build_sweden_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        index["workbook_url"] = workbook_url
        validation_warnings = validate_sweden_register(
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
    changes = compute_sweden_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/sweden_register.json"
    txt_rel = f"{snapshot_ref}/sweden_register.txt"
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
            workbook_url,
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
        "workbook_url": workbook_url,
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
        _atomic_write_json(staging_dir / "sweden_register.json", index)
        _atomic_write_text(
            staging_dir / "sweden_register.txt",
            render_sweden_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "sweden_register.json")
        if (
            not staged_index
            or len(staged_index.get("licences") or [])
            != len(index.get("licences") or [])
            or len(staged_index.get("licence_domains") or [])
            != len(index.get("licence_domains") or [])
            or len(staged_index.get("domains") or [])
            != len(index.get("domains") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "sweden_register.txt").read_text(encoding="utf-8")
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
            "Scrape the Spelinspektionen register workbook and filter it to "
            "commercial online gaming and betting licence classes."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/sweden)",
    )
    parser.add_argument("--source-url", default=REGISTER_PAGE_URL)
    parser.add_argument("--workbook-url", default=EXPORT_XLSX_URL)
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
        help="Store downloaded HTML and workbook inside the snapshot",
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
        summary = refresh_sweden_register(
            output_root=Path(args.output_root),
            source_url=args.source_url,
            workbook_url=args.workbook_url,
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
