"""PlayCity Ukraine (UA) gambling licence register flow.

Follows ``igaming-licence-sources.md`` for the Ukraine direction:

* Read the official PlayCity page ``https://playcity.gov.ua/`` and follow its
  "licence register" link to the current document (currently an official
  Google Drive PDF titled "ІНФОРМАЦІЯ ЩОДО НАЯВНОСТІ У СУБ'ЄКТІВ
  ГОСПОДАРЮВАННЯ ЛІЦЕНЗІЙ ТА ДОЗВОЛІВ").
* Keep only the online casino, online poker and bookmaking activity sections:
  ``казино у мережі Інтернет``, ``покер у мережі Інтернет`` and
  ``проведення букмекерської діяльності``. Land-based casino, slot hall,
  equipment/table licensing, bookmaker outlet, services and premises
  compliance sections are out of scope.
* Preserve each holder's name, identification code, location, brands,
  explicitly published websites/mobile app links, every issuing/amendment/
  termination decision date and number, issue dates and the original status
  wording from the document (including expiry, annulment, suspension and court
  wording).
* No domains are inferred beyond domains explicitly present in the published
  website/mobile-app text.
* Stage and validate every run before publishing; keep run ID, source/link/
  document URLs, UTC retrieval time, content hashes, parser version and
  snapshot reference in a manifest. Repeated identical canonical reads update
  observation time without creating duplicate snapshots, and failures leave the
  previous published snapshot intact.

Outputs under ``data/regulatory/ukraine/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/ukraine_register.json``
    Full operator/licence/website/domain index.
``snapshots/<snapshot_id>/ukraine_register.txt``
    Human-readable full listing.
``snapshots/<snapshot_id>/manifest.json``
    Per-snapshot manifest copy.
``failed/<run_id>.json``
    Validation/parse/fetch failures (previous snapshot stays published).
``runs.jsonl``
    Append-only run log.

PDF text extraction needs ``pypdf`` (installed in
``company_scrapers/.venv``), with a ``pdftotext`` fallback when available.
Tests and offline runs can inject already-extracted text and do not need
``pypdf``.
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
from urllib.parse import urljoin, urlsplit

INDEX_SCHEMA = "ukraine_register/1"
MANIFEST_SCHEMA = "ukraine_refresh_manifest/1"
PARSER_VERSION = "ukraine_register_parser/1"
SOURCE_ID = "ukraine_playcity"
SOURCE_CODE = "UA"
SOURCE_NAME = "PlayCity — State Agency of Ukraine for Control over Gambling and Lotteries"
JURISDICTION = "Ukraine"

PLAY_CITY_URL = "https://playcity.gov.ua/"
UKRAINE_REGISTER_URL = PLAY_CITY_URL
UKRAINE_SOURCE_URL = PLAY_CITY_URL
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/ukraine")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0

DOCUMENT_KINDS = ("register_page", "licence_register_pdf")
REQUIRED_DOCUMENT_KINDS = DOCUMENT_KINDS

_OFFICIAL_PAGE_HOSTS = {
    "playcity.gov.ua",
    "www.playcity.gov.ua",
}
_ALLOWED_DOCUMENT_HOSTS = {
    "playcity.gov.ua",
    "www.playcity.gov.ua",
    "drive.google.com",
    "drive.usercontent.google.com",
}
_CHALLENGE_MARKERS = (
    "just a moment...",
    "enable javascript and cookies",
    "_cf_chl_opt",
    "attention required! | cloudflare",
    "checking your browser",
)

INCLUDED_SECTIONS = (
    "online_poker",
    "online_casino",
    "bookmaking",
)
EXCLUDED_SECTIONS = (
    "land_based_casino",
    "slot_machine_halls",
    "slot_machine_licences",
    "gaming_table_licences",
    "bookmaker_outlet_licences",
    "gambling_services",
    "premises_compliance_permits",
    "other",
)
_SECTION_HEADINGS = (
    ("online_poker", "у покер у мережі інтернет"),
    ("online_casino", "казино у мережі інтернет"),
    ("bookmaking", "проведення букмекерської діяльності"),
    ("bookmaker_outlet_licences", "виданих ліцензій на букмекерський пункт"),
    ("slot_machine_licences", "виданих ліцензій на гральний автомат"),
    ("gaming_table_licences", "виданих ліцензій на гральний стіл"),
    ("slot_machine_halls", "у залах гральних автоматів"),
    ("land_based_casino", "у гральних закладах казино"),
    (
        "gambling_services",
        "надання послуг у сфері організації та проведення азартних ігор",
    ),
    (
        "premises_compliance_permits",
        "підтверджують відповідність приміщення",
    ),
)
_SECTION_TITLES = {
    "online_poker": "Online poker in the Internet",
    "online_casino": "Online casino in the Internet",
    "bookmaking": "Bookmaking activity",
    "land_based_casino": "Land-based casino",
    "slot_machine_halls": "Slot machine halls",
    "slot_machine_licences": "Slot machine equipment licences",
    "gaming_table_licences": "Gaming/roulette table licences",
    "bookmaker_outlet_licences": "Bookmaker outlet licences",
    "gambling_services": "Services in gambling organisation",
    "premises_compliance_permits": "Premises compliance permits",
    "other": "Other register section",
}
_DROP_CHECK_KEYS = (
    "operators",
    "licences",
    "unique_domains",
)

_NOISE_EXACT = {
    "",
    "а",
    "№ з/п",
    "Відомості про ліцензію",
    "Найменування",
    "Ідентифікацій",
    "Місцезнаходження",
    "Рішення про видачу",
    "Дата видачі",
    "Номер та вид дозволу",
    "Бренд організатора",
    "мобільний",
    "додаток",
    "Адреса",
    "ліцензії / дозволу",
    "ліцензії /",
    "дозволу",
    "(дата прийняття, номер",
    "рішення)",
    "азартних ігор",
    "провадження діяльності",
    "використовується",
    "та номер рішення)",
    "гральне обладнання (дата",
    "букмекерського",
    "пункту / іподрому",
    "що використовуються",
    "ігор відповідно до місця",
    "організатором азартних",
    "(адреса), площа грального закладу",
    "розташування грального закладу",
    "на організацію та",
    "проведення азартних",
    "ігор, на підставі якої",
    "(місце розташування грального закладу",
    "Місце провадження діяльності",
    "Вид грального обладнання,",
    "Виробничий номер грального обладнання / автомату, що використовуються",
    "Вебсайт/ мобільний додаток",
    "Бренд організатора азартних ігор",
}
_NOISE_PREFIXES = (
    "№ з/п",
    "Найменування",
    "Ідентифікацій",
    "Відомості про ліцензію",
    "Виробничий номер грального обладнання",
    "Вебсайт/",
    "Бренд організатора",
    "Номер та вид дозволу",
    "Місце провадження діяльності",
    "Вид грального обладнання",
    "(місце розташування грального закладу",
    "(адреса), площа",
    "розташування грального закладу",
    "організатором азартних",
    "ігор відповідно до місця",
    "що використовуються",
    "ігор, на підставі якої",
    "гральне обладнання",
    "на організацію та",
    "проведення азартних",
    "пункту / іподрому",
    "букмекерського",
    "Рішення про видачу",
    "Дата видачі",
    "ліцензії /",
    "дозволу",
    "рішення)",
    "(дата прийняття, номер",
    "мобільний",
    "додаток",
    "азартних ігор",
    "Адреса",
)
_HOLDER_START_RE = re.compile(
    r"^(?:ТОВАРИСТВО|ТОВАРИСТВО\s+З|ТОВ\b|ТЗОВ\b|ПП\b|ПРИВАТНЕ|"
    r"ФОП\b|ФІЗИЧНА|АТ\b|ПрАТ\b|ПАТ\b|«)",
    re.I,
)
_COMPANY_ID_RE = re.compile(r"^(\d{8}|\d{10})(?:\s+(.*))?$")
_DECISION_RE = re.compile(
    r"(?<![\d.])(\d{2}\.\d{2}\.\d{4})\s*№\s*"
    r"([0-9A-Za-zА-Яа-яІіЇїЄєҐґ][0-9A-Za-zА-Яа-яІіЇїЄєҐґ/\-]*)"
)
_SHORT_DATE_RE = re.compile(r"(?<![\d.])(\d{2}\.\d{2}\.\d{2})(?!\d)")
_WEBSITE_RE = re.compile(
    r"(?<![\w@])(?:https?://)?"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,}(?:/[^\s,;()]*)?",
    re.I,
)
_STATUS_KEYWORDS = (
    "припинено", "анульовано", "зупинено", "втратило чинність",
    "дію рішення", "суду", "справі", "строку дії", "строку",
    "ліцензію", "ліцензії", "ПлейСіті", "Агентства", "ухвали",
)
_BRAND_STOP_FRAGMENTS = (
    "внесено", "зміни", "рішенням", "рішеннями", "плейсіті",
    "агентства", "суду", "справі", "ухвали", "адміністративного",
    "окружного", "підставі", "припинено", "анульовано", "зупинено",
    "строку", "ліцензію", "ліцензії", "дію рішення", "від ",
)
_MOBILE_MARKERS = (
    "android", "ios", "macos", "windows", ".apk", "власний",
)


class SourceUnavailable(RuntimeError):
    """Raised when the PlayCity page or current register PDF is unavailable."""


class ValidationError(RuntimeError):
    """Raised when a Ukraine payload/snapshot fails parsing or validation."""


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
        now = now.replace(tzinfo=timezone.utc)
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


def _parse_long_date(value: str) -> Optional[str]:
    text = _clean_text(value)
    try:
        return datetime.strptime(text, "%d.%m.%Y").date().isoformat()
    except ValueError:
        return None


def _parse_short_date(value: str) -> Optional[str]:
    text = _clean_text(value)
    try:
        return datetime.strptime(text, "%d.%m.%y").date().isoformat()
    except ValueError:
        return None


def _normalize_website_url(raw_value: Any) -> Optional[Dict[str, Any]]:
    raw_text = _clean_text(raw_value).strip(".,;:")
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


def _sanitize_html_tokens(html: str) -> str:
    text = re.sub(
        r'(<meta[^>]*?name=["\']csrf-token["\'][^>]*?content=["\'])[^"\']*(["\'])',
        r"\1[redacted]\2",
        html,
        flags=re.I,
    )
    return text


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


def _is_noise_line(line: str) -> bool:
    text = _clean_text(line)
    if not text:
        return True
    if text in _NOISE_EXACT:
        return True
    if re.fullmatch(r"===== PAGE \d+ =====", text):
        return True
    if any(text.startswith(prefix) for prefix in _NOISE_PREFIXES):
        return True
    if re.fullmatch(r"Page \d+ of \d+", text, re.I):
        return True
    return False


# ---------------------------------------------------------------------------
# PlayCity page parsing and PDF text extraction
# ---------------------------------------------------------------------------

def _extract_title(html: str) -> Optional[str]:
    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if not match:
        return None
    value = re.sub(r"<[^>]+>", " ", match.group(1))
    return _clean_text(value) or None


def parse_ukraine_register_page_html(
    html: Any,
    *,
    source_url: str = PLAY_CITY_URL,
) -> Dict[str, Any]:
    html_text = _decode_text(html)
    if not html_text.strip():
        raise ValidationError("empty_page:register_page")
    lowered = html_text.casefold()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        raise ValidationError("challenge_detected:register_page")
    if not any(
        marker in html_text
        for marker in ("playcity.gov.ua", "ПлейСіті", "PlayCity", "playcity")
    ):
        raise ValidationError("unexpected_page:register_page")
    links: List[Dict[str, str]] = []
    for match in re.finditer(
        r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        html_text,
        re.I | re.S,
    ):
        href_raw = match.group(1)
        label = _clean_text(re.sub(r"<[^>]+>", " ", match.group(2)))
        resolved = urljoin(source_url, href_raw)
        links.append({
            "href_raw": href_raw,
            "url": resolved,
            "text": label,
        })
    drive_links = []
    for link in links:
        match = re.search(
            r"drive\.google\.com/file/d/([A-Za-z0-9_-]+)", link["url"], re.I
        )
        if match:
            drive_links.append({
                **link,
                "drive_file_id": match.group(1),
            })
    chosen = drive_links[0] if drive_links else None
    if chosen is None:
        for link in links:
            path = urlsplit(link["url"]).path.casefold()
            if path.endswith(".pdf") and any(
                word in (link["text"] + " " + link["url"]).casefold()
                for word in ("реєстр", "ліценз", "дозвіл", "register", "licen")
            ):
                chosen = {**link, "drive_file_id": None}
                break
    return {
        "title": _extract_title(html_text),
        "register_link": chosen,
        "drive_file_id": chosen.get("drive_file_id") if chosen else None,
        "links_found": links[:200],
    }


def _extract_pdf_text(
    pdf_bytes: bytes,
    *,
    layout: bool = False,
) -> Tuple[str, int, Optional[str]]:
    """Extract PDF text (plain row-wise mode preferred) via pypdf/pdftotext."""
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
            metadata = reader.metadata or {}
            title = _clean_text(metadata.get("/Title")) or None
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
            return "\n".join(parts), len(reader.pages), title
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
                    timeout=120,
                    check=False,
                )
            except Exception as exc:  # noqa: BLE001
                raise SourceUnavailable(f"pdf_extraction_failed:{type(exc).__name__}") from exc
            if result.returncode == 0 and result.stdout.strip():
                page_count = max(1, result.stdout.count("\f"))
                return result.stdout, page_count, None
            raise SourceUnavailable("pdf_extraction_failed:pdftotext")
    raise SourceUnavailable("pdf_parser_unavailable")


# ---------------------------------------------------------------------------
# Register text parser (plain pypdf row-wise extraction)
# ---------------------------------------------------------------------------

def _classify_section_heading(line: str) -> Optional[Tuple[str, str]]:
    cleaned = _clean_text(line)
    if not (
        cleaned.startswith("Інформація щодо ")
        or cleaned.startswith("Інформація про ")
    ):
        return None
    lowered = cleaned.casefold()
    for key, phrase in _SECTION_HEADINGS:
        if phrase in lowered:
            return key, cleaned
    return "other", cleaned


def _split_status_segments(line: str) -> List[str]:
    text = _clean_text(line)
    if not text:
        return []
    pattern = re.compile(
        r"(?=(?:припинено\s+дію|ліцензію\s+анульовано|анульовано|"
        r"зупинено|дію\s+рішення|рішенням\s+Агентства|ПлейСіті\s+від))",
        re.I,
    )
    parts = [part.strip() for part in pattern.split(text) if part.strip()]
    return parts or [text]


def _looks_like_status_text(text: str) -> bool:
    lowered = text.casefold()
    return any(keyword.casefold() in lowered for keyword in _STATUS_KEYWORDS)


def _looks_like_mobile_description(text: str) -> bool:
    lowered = text.casefold()
    if any(marker.casefold() in lowered for marker in _MOBILE_MARKERS):
        return True
    if re.search(r"\([^)]*(?:ios|android|macos|windows)", text, re.I):
        return True
    return False


def _extract_decisions(rest_text: str, warnings: List[str]) -> List[Dict[str, Any]]:
    decisions: List[Dict[str, Any]] = []
    seen: set = set()
    previous_end = 0
    previous_kind: Optional[str] = None
    for match in _DECISION_RE.finditer(rest_text):
        date_raw = match.group(1)
        number = match.group(2).rstrip(".,;:")
        date_iso = _parse_long_date(date_raw)
        if date_iso is None:
            warnings.append(f"invalid_decision_date:{date_raw}")
        between = rest_text[previous_end:match.start()]
        before_window = rest_text[max(0, match.start() - 120):match.start()]
        lowered_between = between.casefold()
        lowered_window = before_window.casefold()
        if not decisions:
            kind = "issuing_decision"
        elif any(
            word in lowered_window
            for word in ("суду", "справі", "ухвали", "на підставі")
        ) and not any(
            word in lowered_between for word in ("внесено зміни", "зміни рішенням")
        ):
            kind = "court_decision"
        elif any(
            word in lowered_window
            for word in ("внесено зміни", "зміни рішенням", "зміни рішеннями")
        ) and not any(
            word in lowered_between
            for word in ("припинено", "анульовано", "зупинено", "втратило")
        ):
            kind = "amendment_decision"
        elif previous_kind == "amendment_decision" and not any(
            word in lowered_between
            for word in ("припинено", "анульовано", "зупинено", "втратило", "суду")
        ):
            kind = "amendment_decision"
        elif any(
            word in lowered_between
            for word in (
                "припинено", "анульовано", "зупинено", "втратило чинність",
                "рішенням агентства", "рішенням плейсіті",
            )
        ):
            kind = "termination_or_suspension_decision"
        else:
            kind = "decision_reference"
        context_start = max(0, match.start() - 140)
        context_end = min(len(rest_text), match.end() + 140)
        context = _clean_text(rest_text[context_start:context_end])
        key = (date_raw, number, kind)
        if key not in seen:
            seen.add(key)
            decisions.append({
                "decision_index": len(decisions) + 1,
                "date_raw": date_raw,
                "date": date_iso,
                "number": number,
                "raw": _clean_text(match.group(0)),
                "kind": kind,
                "context": _clean_text(context),
            })
        previous_end = match.end()
        previous_kind = kind
    if not decisions:
        warnings.append("missing_issuing_decision")
    return decisions


def _extract_issue_dates(rest_text: str, warnings: List[str]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    seen: set = set()
    for match in _SHORT_DATE_RE.finditer(rest_text):
        raw = match.group(1)
        iso = _parse_short_date(raw)
        if iso is None:
            warnings.append(f"invalid_issue_date:{raw}")
            continue
        if raw in seen:
            continue
        seen.add(raw)
        result.append({"date_raw": raw, "date": iso})
    return result


def _extract_websites(rest_text: str, warnings: List[str]) -> List[Dict[str, Any]]:
    websites: List[Dict[str, Any]] = []
    seen: set = set()
    for match in _WEBSITE_RE.finditer(rest_text):
        raw = match.group(0).rstrip(".,;:")
        lowered = raw.casefold()
        if lowered.startswith(("ios.", "android.", "windows.")):
            continue
        normalized = _normalize_website_url(raw)
        if normalized is None:
            warnings.append(f"invalid_website_value:{raw}")
            continue
        key = (
            normalized["host"],
            normalized["path"],
            normalized["query"],
            normalized["fragment"],
        )
        if key in seen:
            continue
        seen.add(key)
        websites.append(normalized)
    return websites


_BRAND_GENERIC_FRAGMENTS = {
    "", "від", "apk", "ios", "android", "macos", "windows", "mobile",
    "application", "gambling", "онлайн", "слоти", "ставки", "казино",
    "(ios)", "(android)", "(gmga-1)",
}


def _extract_brands(rest_lines: Sequence[str], websites: Sequence[Dict[str, Any]]) -> List[str]:
    websites_list = list(websites)
    brands: List[str] = []

    def add_candidate(raw_piece: str) -> None:
        text = raw_piece
        text = _DECISION_RE.sub(" ", text)
        text = re.sub(r"(?<![\d.])\d{2}\.\d{2}\.\d{2}(?!\d)", " ", text)
        text = re.sub(
            r"\([^)]*(?:android|ios|macos|windows|apk|власний|application)[^)]*\)",
            " ",
            text,
            flags=re.I,
        )
        text = re.sub(
            r"\b(?:android|ios|macos|windows|\.apk|власний)\b\)?",
            " ",
            text,
            flags=re.I,
        )
        cleaned = _clean_text(text.strip(" |/,;-.:№()«»"))
        if not cleaned:
            return
        if re.fullmatch(r"[\d./№\sР\-()]+", cleaned, re.I):
            return
        lowered = cleaned.casefold()
        if lowered in _BRAND_GENERIC_FRAGMENTS:
            return
        if ":" in cleaned or "»" in cleaned:
            return
        descriptor_words = {
            "казино", "слоти", "і", "та", "ставки", "онлайн",
            "casino", "slots", "betting", "online", "layer",
        }
        words = [word for word in re.findall(r"[\wА-Яа-яІіЇїЄєҐґ'’-]+", lowered)]
        if words and all(word in descriptor_words for word in words):
            return
        if lowered.startswith("від "):
            return
        if any(fragment in lowered for fragment in _BRAND_STOP_FRAGMENTS):
            return
        if _looks_like_mobile_description(cleaned):
            return
        if _is_noise_line(cleaned):
            return
        if "." in cleaned and _normalize_website_url(cleaned) is not None:
            return
        if any(
            lowered == str(item.get("domain") or "").casefold()
            or lowered == str(item.get("host") or "").casefold()
            for item in websites_list
        ):
            return
        brands.append(cleaned)

    for raw_line in rest_lines:
        for segment in _split_status_segments(raw_line):
            if _looks_like_status_text(segment):
                continue
            if not segment or _is_noise_line(segment):
                continue
            text = segment
            # Split around explicitly published website tokens so that brand
            # aliases on either side are parsed independently.
            pieces: List[str] = []
            cursor = 0
            for match in _WEBSITE_RE.finditer(text):
                token = match.group(0).rstrip(".,;:/")
                if _normalize_website_url(token) is None:
                    continue
                pieces.append(text[cursor:match.start()])
                cursor = match.end()
            pieces.append(text[cursor:])
            for piece in pieces:
                for part in piece.split("/"):
                    add_candidate(part)
    return _dedupe_list(brands, casefold=True)


def _dedupe_list(values: Iterable[str], *, casefold: bool = False) -> List[str]:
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


def _parse_holder_name(display_name: str) -> Dict[str, Any]:
    raw = _clean_text(display_name)
    legal_form_raw = None
    legal_form = None
    for prefix, code in (
        ("ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ", "LLC"),
        ("ТОВАРИСТВО З ДОДАТКОВОЮ ВІДПОВІДАЛЬНІСТЮ", "ALC"),
        ("ТЗОВ", "LLC"),
        ("ТОВ", "LLC"),
        ("ПРИВАТНЕ ПІДПРИЄМСТВО", "PE"),
        ("ПП", "PE"),
        ("ФОП", "IE"),
        ("ПрАТ", "PJSC"),
        ("ПАТ", "JSC"),
        ("АТ", "JSC"),
    ):
        if raw.casefold().startswith(prefix.casefold()):
            legal_form_raw = prefix
            legal_form = code
            break
    quoted = re.findall(r"«([^«»]+)»", raw)
    aliases = []
    if quoted:
        aliases.extend(quoted)
    without_form = raw
    if legal_form_raw:
        without_form = _clean_text(raw[len(legal_form_raw):].lstrip(" ,;-"))
        if without_form:
            aliases.append(without_form)
    aliases.append(raw)
    aliases = _dedupe_list(
        [
            item.strip(" «»\"'") for item in aliases if item
        ],
        casefold=True,
    )
    return {
        "operator_name": raw,
        "holder_name": raw,
        "legal_form_raw": legal_form_raw,
        "legal_form": legal_form,
        "aliases": aliases,
        "operator_name_normalized": _normalize_name_key(raw),
    }


def _parse_row_block(
    block: Sequence[str],
    *,
    section_key: str,
    section_title: str,
    row_number: int,
    source_row_index: int,
    source_url: str,
    source_document_url: str,
    warnings: List[str],
) -> Dict[str, Any]:
    lines = [_clean_text(line) for line in block if not _is_noise_line(line)]
    if not lines:
        raise ValidationError(
            f"empty_row:register_pdf:{section_key}:{row_number}"
        )
    company_row = None
    company_index = None
    for index, line in enumerate(lines):
        match = _COMPANY_ID_RE.match(line)
        if match:
            company_row = match
            company_index = index
            break
    if company_row is None or company_index is None:
        raise ValidationError(
            f"missing_company_id:register_pdf:{section_key}:{row_number}"
        )
    company_id = company_row.group(1)
    holder_lines = lines[:company_index]
    if not holder_lines:
        raise ValidationError(
            f"empty_identifier:register_pdf:holder_name:{section_key}:{row_number}"
        )
    holder_name = _clean_text(" ".join(holder_lines))
    holder = _parse_holder_name(holder_name)
    location_lines: List[str] = []
    post_id_lines: List[str] = []
    if company_row.group(2):
        post_id_lines.append(_clean_text(company_row.group(2)))
    post_id_lines.extend(lines[company_index + 1:])
    rest_lines: List[str] = []
    decision_found = False
    for post_index, line in enumerate(post_id_lines):
        match = _DECISION_RE.search(line)
        if not match:
            location_lines.append(line)
            continue
        prefix = _clean_text(line[:match.start()])
        if prefix:
            location_lines.append(prefix)
        suffix = _clean_text(line[match.start():])
        if suffix:
            rest_lines.append(suffix)
        rest_lines.extend(post_id_lines[post_index + 1:])
        decision_found = True
        break
    if not decision_found:
        raise ValidationError(
            f"missing_decision:register_pdf:{section_key}:{row_number}"
        )
    location = _clean_text(" ".join(location_lines))
    rest_text = _clean_text(" ".join(rest_lines))
    row_warnings: List[str] = []
    decisions = _extract_decisions(rest_text, row_warnings)
    issue_dates = _extract_issue_dates(rest_text, row_warnings)
    websites = _extract_websites(rest_text, row_warnings)
    brands = _extract_brands(rest_lines, websites)
    initial_decision = decisions[0] if decisions else None
    status_segments: List[str] = []
    for line in rest_lines:
        for segment in _split_status_segments(line):
            if _looks_like_status_text(segment):
                status_segments.append(segment)
    original_wording = "\n".join(rest_lines)
    original_wording_text = _clean_text(" ".join(rest_lines))
    status_wording = original_wording_text
    warnings.extend(row_warnings)
    review_reasons = sorted({
        warning.split(":", 1)[0]
        for warning in row_warnings
        if warning.startswith(("invalid_", "missing_", "malformed_"))
    })
    if not websites:
        row_warnings.append(
            f"missing_website:{section_key}:{row_number}"
        )
        review_reasons.append("missing_website")
    if not brands:
        row_warnings.append(
            f"missing_brand:{section_key}:{row_number}"
        )
        review_reasons.append("missing_brand")
    websites_out = []
    for index, website in enumerate(websites, 1):
        item = dict(website)
        item.update({
            "website_index": index,
            "source_context": "published_website_or_mobile_app_column",
            "domain_scope": "published_operator_website",
        })
        websites_out.append(item)
    return {
        "source_row_index": source_row_index,
        "section_key": section_key,
        "section_title": section_title,
        "section_english": _SECTION_TITLES.get(section_key),
        "included": True,
        "row_number": row_number,
        "holder_name": holder_name,
        "operator_name": holder_name,
        "legal_form_raw": holder["legal_form_raw"],
        "legal_form": holder["legal_form"],
        "aliases": holder["aliases"],
        "operator_name_normalized": holder["operator_name_normalized"],
        "company_id": company_id,
        "company_id_type": (
            "legal_entity" if len(company_id) == 8 else "other"
        ),
        "location": location,
        "decision_date_raw": initial_decision.get("date_raw") if initial_decision else None,
        "decision_date": initial_decision.get("date") if initial_decision else None,
        "decision_number": initial_decision.get("number") if initial_decision else None,
        "issuing_decision": initial_decision,
        "decisions": decisions,
        "decision_count": len(decisions),
        "issue_date_raw": issue_dates[0].get("date_raw") if issue_dates else None,
        "issue_date": issue_dates[0].get("date") if issue_dates else None,
        "issue_dates": issue_dates,
        "issue_date_count": len(issue_dates),
        "brand_names": brands,
        "websites": websites_out,
        "domain_names": sorted({item["domain"] for item in websites_out}),
        "status": "listed",
        "status_text": status_wording or (
            "Published in the PlayCity Ukraine register of licences and permits"
        ),
        "status_wording": status_wording,
        "status_wording_segments": _dedupe_list(status_segments),
        "original_wording": original_wording,
        "raw_row_text": "\n".join(lines),
        "review_required": bool(review_reasons),
        "review_reasons": sorted(set(review_reasons)),
        "warnings": sorted(set(row_warnings)),
        "source_url": source_url,
        "source_document_url": source_document_url,
    }


def parse_ukraine_register_text(
    text: Any,
    *,
    source_url: str = PLAY_CITY_URL,
    source_document_url: str = "",
) -> Dict[str, Any]:
    raw_text = _decode_text(text).replace("\r\n", "\n").replace("\r", "\n")
    raw_text = raw_text.replace("\f", "\n").replace("\xa0", " ")
    if not raw_text.strip():
        raise ValidationError("empty_document_text:licence_register_pdf")
    lowered = raw_text.casefold()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        raise ValidationError("challenge_detected:licence_register_pdf")
    raw_lines = [_clean_text(line) for line in raw_text.splitlines()]
    lines: List[str] = []
    for line in raw_lines:
        if _is_noise_line(line):
            continue
        lines.append(line)
    headings: List[Tuple[int, str, str]] = []
    for index, line in enumerate(lines):
        classified = _classify_section_heading(line)
        if classified is not None:
            key, title = classified
            headings.append((index, key, title))
    if not headings:
        raise ValidationError("unexpected_document:licence_register_pdf:no_sections")
    sections: List[Dict[str, Any]] = []
    entries: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for heading_pos, (line_index, section_key, section_title) in enumerate(headings):
        end_index = headings[heading_pos + 1][0] if heading_pos + 1 < len(headings) else len(lines)
        included = section_key in INCLUDED_SECTIONS
        section_lines = lines[line_index + 1:end_index]
        rows: List[Dict[str, Any]] = []
        if included:
            row_blocks: List[Tuple[int, List[str]]] = []
            current_number: Optional[int] = None
            current_lines: List[str] = []
            for pos, line in enumerate(section_lines):
                if re.fullmatch(r"\d{1,4}", line):
                    following = None
                    for nxt in section_lines[pos + 1:]:
                        if nxt:
                            following = nxt
                            break
                    looks_holder = bool(
                        following
                        and (
                            _HOLDER_START_RE.match(following)
                            or following.startswith("ТОВАРИСТВО")
                        )
                    )
                    if looks_holder:
                        if current_number is not None:
                            row_blocks.append((current_number, current_lines))
                        current_number = int(line)
                        current_lines = []
                        continue
                if current_number is not None:
                    current_lines.append(line)
            if current_number is not None:
                row_blocks.append((current_number, current_lines))
            # Enforce sequential numbering and deterministic order.
            row_blocks.sort(key=lambda pair: pair[0])
            for expected_index, (row_number, block) in enumerate(row_blocks, 1):
                if row_number != expected_index:
                    warnings.append(
                        f"non_sequential_row:{section_key}:expected={expected_index}:got={row_number}"
                    )
                row = _parse_row_block(
                    block,
                    section_key=section_key,
                    section_title=section_title,
                    row_number=row_number,
                    source_row_index=len(entries) + 1,
                    source_url=source_url,
                    source_document_url=source_document_url,
                    warnings=warnings,
                )
                rows.append(row)
                entries.append(row)
        sections.append({
            "section_key": section_key,
            "section_title": section_title,
            "section_english": _SECTION_TITLES.get(section_key),
            "included": included,
            "excluded": not included,
            "row_count": len(rows) if included else 0,
        })
    if not entries:
        raise ValidationError("empty_included_sections:licence_register_pdf")
    return {
        "title": None,
        "sections": sections,
        "entries": entries,
        "rows": entries,
        "operators": entries,
        "entry_count": len(entries),
        "operator_count": len({
            _clean_text(entry.get("company_id")) for entry in entries
            if _clean_text(entry.get("company_id"))
        }),
        "included_section_keys": list(INCLUDED_SECTIONS),
        "excluded_section_keys": [
            section["section_key"] for section in sections if section["excluded"]
        ],
        "warnings": sorted(set(warnings)),
        "data_sha256": _sha256_json([_canonical_entry(row) for row in entries]),
    }


# ---------------------------------------------------------------------------
# Source payload parsing and canonical hashing
# ---------------------------------------------------------------------------

def _normalize_page_entry(
    payload: Dict[str, Any],
    *,
    source_url: str,
) -> Dict[str, Any]:
    raw_entry: Any = None
    if isinstance(payload.get("page"), (dict, str, bytes, bytearray)):
        raw_entry = payload.get("page")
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
    if host not in _OFFICIAL_PAGE_HOSTS:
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


def _normalize_document_entry(
    payload: Dict[str, Any],
    *,
    page_info: Dict[str, Any],
    source_url: str,
) -> Dict[str, Any]:
    raw_entry: Any = None
    for key in ("register_document", "document", "licence_register_pdf"):
        if isinstance(payload.get(key), (dict, str, bytes, bytearray)):
            raw_entry = payload.get(key)
            if key == "licence_register_pdf" and isinstance(raw_entry, (str, bytes, bytearray)):
                raw_entry = {"text": raw_entry}
            break
    text_value: Any = None
    if isinstance(payload.get("text"), (str, bytes, bytearray)):
        text_value = payload.get("text")
    elif isinstance(payload.get("pages"), list):
        text_value = "\n".join(_decode_text(item) for item in payload["pages"])
    elif raw_entry is not None and not isinstance(raw_entry, (str, bytes, bytearray)) and raw_entry.get("text") is not None:
        text_value = raw_entry.get("text")
    elif isinstance(raw_entry, str):
        text_value = raw_entry
    meta: Dict[str, Any] = raw_entry if isinstance(raw_entry, dict) else {}
    if text_value is None and raw_entry is not None and not isinstance(raw_entry, dict):
        # Bytes from the document entry could be PDF bytes or text bytes.
        raw_val = raw_entry if isinstance(raw_entry, (str, bytes, bytearray)) else None
        if raw_val is not None:
            if isinstance(raw_val, (bytes, bytearray)) and bytes(raw_val).lstrip().startswith(b"%PDF-"):
                meta = {"pdf_bytes": bytes(raw_val)}
            else:
                text_value = raw_val
    raw_bytes: Optional[bytes] = None
    if text_value is None:
        pdf_value = meta.get("pdf_bytes") if isinstance(meta, dict) else None
        if pdf_value is None and isinstance(meta, dict):
            pdf_value = meta.get("bytes")
        if isinstance(pdf_value, str):
            try:
                pdf_value = base64.b64decode(pdf_value, validate=True)
            except Exception as exc:  # noqa: BLE001
                raise ValidationError("invalid_pdf_bytes:licence_register_pdf") from exc
        if isinstance(pdf_value, (bytes, bytearray)):
            raw_bytes = bytes(pdf_value)
        elif pdf_value is not None:
            raise ValidationError("invalid_pdf_bytes:licence_register_pdf")
        elif isinstance(payload.get("pdf_bytes"), (bytes, bytearray)):
            raw_bytes = bytes(payload["pdf_bytes"])
    extracted_page_count: Optional[int] = None
    extracted_title: Optional[str] = None
    extraction_mode = "provided_text"
    if text_value is not None:
        text = _decode_text(text_value)
    elif raw_bytes is not None:
        extraction_mode = _clean_text(meta.get("extraction_mode")) or "plain"
        if not raw_bytes.lstrip().startswith(b"%PDF-"):
            raise ValidationError("invalid_pdf_payload:licence_register_pdf")
        try:
            text, extracted_page_count, extracted_title = _extract_pdf_text(
                raw_bytes, layout=extraction_mode == "layout"
            )
        except SourceUnavailable as exc:
            raise ValidationError(
                f"pdf_extraction_failed:licence_register_pdf:{exc}"
            ) from exc
    else:
        raise ValidationError("missing_document_text:licence_register_pdf")
    if not _clean_text(text):
        raise ValidationError("empty_document_text:licence_register_pdf")
    link = page_info.get("register_link") or {}
    raw_url = (
        _clean_text(meta.get("url"))
        if isinstance(meta, dict) else None
    ) or _clean_text(link.get("url")) or _clean_text(payload.get("document_url"))
    download_url = (
        _clean_text(meta.get("download_url"))
        if isinstance(meta, dict) else None
    ) or _clean_text(payload.get("document_download_url")) or raw_url
    if raw_url:
        try:
            host = (urlsplit(raw_url).hostname or "").lower().rstrip(".")
        except ValueError:
            host = ""
        if host and host not in _ALLOWED_DOCUMENT_HOSTS:
            raise ValidationError(f"unexpected_document_host:licence_register_pdf:{host}")
    sha256 = _clean_text(meta.get("sha256")) if isinstance(meta, dict) else ""
    if not sha256 and raw_bytes is not None:
        sha256 = _sha256_bytes(raw_bytes)
    byte_length = meta.get("byte_length") if isinstance(meta, dict) else None
    if byte_length is None and raw_bytes is not None:
        byte_length = len(raw_bytes)
    try:
        byte_length_int = int(byte_length) if byte_length is not None else None
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid_byte_length:licence_register_pdf") from exc
    page_count = meta.get("page_count") if isinstance(meta, dict) else None
    if page_count is None:
        page_count = extracted_page_count
    try:
        page_count_int = int(page_count) if page_count is not None else None
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid_page_count:licence_register_pdf") from exc
    http_status = meta.get("http_status") if isinstance(meta, dict) else None
    try:
        http_status_int = int(http_status) if http_status is not None else None
    except (TypeError, ValueError):
        http_status_int = None
    title = (
        _clean_text(meta.get("title"))
        if isinstance(meta, dict) else None
    ) or extracted_title or _clean_text(payload.get("document_title")) or None
    return {
        "url": raw_url or None,
        "download_url": download_url or None,
        "drive_file_id": _clean_text(link.get("drive_file_id")) or None,
        "title": title,
        "text": text,
        "pdf_bytes": raw_bytes,
        "sha256": sha256 or None,
        "byte_length": byte_length_int,
        "content_type": (
            _clean_text(meta.get("content_type"))
            if isinstance(meta, dict) else None
        ) or None,
        "http_status": http_status_int,
        "page_count": page_count_int,
        "extraction_mode": extraction_mode,
    }


def parse_ukraine_source_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    source_url = _clean_text(payload.get("source_url")) or PLAY_CITY_URL
    retrieved_at = _clean_text(payload.get("retrieved_at")) or _iso(_now_utc(now))
    page_entry = _normalize_page_entry(payload, source_url=source_url)
    page_info = parse_ukraine_register_page_html(
        page_entry["html"], source_url=page_entry["url"]
    )
    provided_link = payload.get("register_link")
    if isinstance(provided_link, dict) and provided_link.get("url"):
        page_info["register_link"] = {
            **provided_link,
            "url": _clean_text(provided_link.get("url")),
            "drive_file_id": _clean_text(provided_link.get("drive_file_id"))
            or page_info.get("drive_file_id"),
        }
        page_info["drive_file_id"] = page_info["register_link"].get("drive_file_id")
    if not page_info.get("register_link"):
        raise ValidationError("missing_register_link:register_page")
    doc_entry = _normalize_document_entry(
        payload, page_info=page_info, source_url=source_url
    )
    parsed = parse_ukraine_register_text(
        doc_entry["text"],
        source_url=source_url,
        source_document_url=doc_entry.get("url") or doc_entry.get("download_url") or "",
    )
    if (
        doc_entry.get("page_count") is not None
        and parsed.get("page_count") is not None
        and int(doc_entry["page_count"]) != int(parsed["page_count"])
    ):
        raise ValidationError("page_count_mismatch:licence_register_pdf")
    register_page_meta = {
        "kind": "register_page",
        "present": True,
        "url": page_entry["url"],
        "title": page_info.get("title"),
        "sha256": page_entry["sha256"],
        "byte_length": page_entry["byte_length"],
        "content_type": page_entry["content_type"],
        "http_status": page_entry["http_status"],
        "register_link": page_info.get("register_link"),
    }
    document_meta = {
        "kind": "licence_register_pdf",
        "present": True,
        "url": doc_entry.get("url") or doc_entry.get("download_url"),
        "download_url": doc_entry.get("download_url"),
        "drive_file_id": doc_entry.get("drive_file_id"),
        "title": doc_entry.get("title"),
        "page_count": doc_entry.get("page_count"),
        "row_count": parsed["entry_count"],
        "sha256": doc_entry.get("sha256"),
        "data_sha256": parsed.get("data_sha256"),
        "byte_length": doc_entry.get("byte_length"),
        "content_type": doc_entry.get("content_type"),
        "http_status": doc_entry.get("http_status"),
        "extraction_mode": doc_entry.get("extraction_mode"),
        "included_sections": list(INCLUDED_SECTIONS),
        "excluded_sections": list(EXCLUDED_SECTIONS),
        "warnings": list(parsed.get("warnings") or []),
    }
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "title": doc_entry.get("title") or page_info.get("title"),
        "page": {key: value for key, value in page_entry.items() if key != "html"},
        "page_html": page_entry["html"],
        "register_link": page_info.get("register_link"),
        "document": {
            key: value for key, value in doc_entry.items()
            if key not in {"text", "pdf_bytes"}
        },
        "documents": {
            "register_page": register_page_meta,
            "licence_register_pdf": document_meta,
        },
        "register_page": page_info,
        "sections": parsed["sections"],
        "entries": parsed["entries"],
        "rows": parsed["entries"],
        "operators": parsed["entries"],
        "entry_count": parsed["entry_count"],
        "operator_count": parsed["operator_count"],
        "warnings": sorted(
            set(parsed.get("warnings") or [])
            | set(doc_entry.get("warnings") or [])
        ),
    }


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
        "website_raw": item.get("website_raw"),
    }


def _canonical_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    decisions = [
        {
            "date_raw": item.get("date_raw"),
            "date": item.get("date"),
            "number": item.get("number"),
            "kind": item.get("kind"),
            "raw": item.get("raw"),
        }
        for item in entry.get("decisions") or []
        if isinstance(item, dict)
    ]
    issue_dates = [
        {"date_raw": item.get("date_raw"), "date": item.get("date")}
        for item in entry.get("issue_dates") or []
        if isinstance(item, dict)
    ]
    websites = sorted(
        (_canonical_website(item) for item in entry.get("websites") or []),
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("host") or ""),
            str(item.get("path") or ""),
            str(item.get("query") or ""),
            str(item.get("fragment") or ""),
        ),
    )
    return {
        "section_key": entry.get("section_key"),
        "row_number": entry.get("row_number"),
        "holder_name": entry.get("holder_name"),
        "operator_name": entry.get("operator_name"),
        "company_id": entry.get("company_id"),
        "location": entry.get("location"),
        "decisions": decisions,
        "issue_dates": issue_dates,
        "brand_names": sorted(set(entry.get("brand_names") or []), key=str.casefold),
        "websites": websites,
        "status_wording": entry.get("status_wording"),
        "original_wording": entry.get("original_wording"),
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    entries = [
        _canonical_entry(entry)
        for entry in (source.get("entries") or source.get("rows") or [])
        if isinstance(entry, dict)
    ]
    entries.sort(key=lambda item: (
        str(item.get("section_key") or ""),
        int(item.get("row_number") or 0),
        str(item.get("company_id") or ""),
    ))
    return {
        "scope": {
            "included_sections": list(INCLUDED_SECTIONS),
            "excluded_sections": list(EXCLUDED_SECTIONS),
        },
        "entries": entries,
    }


def compute_ukraine_content_hash(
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
    links = [
        item for item in index.get("licence_domains") or []
        if isinstance(item, dict)
    ]
    domains = [
        item for item in index.get("domains") or [] if isinstance(item, dict)
    ]
    section_counts = Counter(
        str(item.get("section_key") or "unknown") for item in licences
    )
    return {
        "raw_licence_entries": len(licences),
        "operators": len(operators),
        "licences": len(licences),
        "online_poker_licences": section_counts.get("online_poker", 0),
        "online_casino_licences": section_counts.get("online_casino", 0),
        "bookmaking_licences": section_counts.get("bookmaking", 0),
        "operators_with_multiple_licences": sum(
            1 for item in operators if int(item.get("licence_count") or 0) > 1
        ),
        "total_decision_references": sum(
            int(item.get("decision_count") or 0) for item in licences
        ),
        "licences_with_multiple_decisions": sum(
            1 for item in licences if int(item.get("decision_count") or 0) > 1
        ),
        "licences_with_issue_date": sum(
            1 for item in licences if item.get("issue_date")
        ),
        "licences_with_original_wording": sum(
            1 for item in licences if item.get("original_wording")
        ),
        "licences_with_status_wording": sum(
            1 for item in licences if item.get("status_wording")
        ),
        "licence_domains": len(links),
        "unique_domains": len(domains),
        "licences_without_domain": sum(
            1 for item in licences if not item.get("websites")
        ),
        "operators_without_domain": sum(
            1 for item in operators if not item.get("domain_names")
        ),
        "domains_with_multiple_licences": sum(
            1 for item in domains if item.get("is_multi_licence")
        ),
        "domains_with_multiple_operators": sum(
            1 for item in domains if item.get("is_multi_operator")
        ),
        "licences_with_review_required": sum(
            1 for item in licences if item.get("review_required")
        ),
        "operators_with_review_required": sum(
            1 for item in operators if item.get("review_required")
        ),
    }


def build_ukraine_index(source: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("invalid_source")
    entries = [
        copy.deepcopy(entry)
        for entry in (source.get("entries") or source.get("rows") or [])
        if isinstance(entry, dict)
    ]
    if not entries:
        raise ValidationError("empty_included_sections:licence_register_pdf")
    source_url = (
        _clean_text((source.get("page") or {}).get("url"))
        or _clean_text(source.get("source_url"))
        or PLAY_CITY_URL
    )
    document_url = (
        _clean_text((source.get("document") or {}).get("url"))
        or _clean_text((source.get("document") or {}).get("download_url"))
        or ""
    )
    warnings: List[str] = list(source.get("warnings") or [])
    documents = copy.deepcopy(source.get("documents") or {})
    operators_by_id: Dict[str, Dict[str, Any]] = {}
    licences: List[Dict[str, Any]] = []
    licence_domains: List[Dict[str, Any]] = []
    seen_licence_ids: set = set()
    seen_link_ids: set = set()

    for entry in entries:
        section_key = _clean_text(entry.get("section_key"))
        if section_key not in INCLUDED_SECTIONS:
            continue
        company_id = _clean_text(entry.get("company_id"))
        holder_name = _clean_text(entry.get("holder_name"))
        try:
            row_number = int(entry.get("row_number"))
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"invalid_row_number:{section_key}:{entry.get('row_number')}"
            ) from exc
        if not company_id or not holder_name:
            raise ValidationError(
                f"empty_identifier:licence_register_pdf:{section_key}:{row_number}"
            )
        operator_id = _stable_id("ua-operator", company_id)
        operator = operators_by_id.get(operator_id)
        if operator is None:
            holder = _parse_holder_name(holder_name)
            operator = {
                "operator_id": operator_id,
                "company_id": company_id,
                "company_id_type": _clean_text(entry.get("company_id_type"))
                or ("legal_entity" if len(company_id) == 8 else "other"),
                "operator_name": holder_name,
                "holder_name": holder_name,
                "legal_form_raw": entry.get("legal_form_raw"),
                "legal_form": entry.get("legal_form"),
                "operator_name_normalized": entry.get("operator_name_normalized")
                or holder["operator_name_normalized"],
                "operator_name_variants": set(holder["aliases"]),
                "licence_ids": set(),
                "section_keys": set(),
                "brand_names": set(),
                "domain_names": set(),
                "website_urls": set(),
                "locations": set(),
                "decision_numbers": set(),
                "review_required": False,
                "review_reasons": set(),
            }
            operators_by_id[operator_id] = operator
        operator["operator_name_variants"].add(holder_name)
        operator["operator_name_variants"].update(entry.get("aliases") or [])
        if _clean_text(entry.get("location")):
            operator["locations"].add(_clean_text(entry.get("location")))
        operator["section_keys"].add(section_key)
        operator["brand_names"].update(entry.get("brand_names") or [])
        operator["decision_numbers"].update(
            str(item.get("number"))
            for item in entry.get("decisions") or []
            if item.get("number")
        )

        decision_number = _clean_text(entry.get("decision_number"))
        licence_id = _stable_id(
            "ua-licence",
            "|".join([
                section_key,
                str(row_number),
                company_id,
                decision_number,
                str(entry.get("decision_date_raw") or ""),
            ]),
        )
        if licence_id in seen_licence_ids:
            raise ValidationError(
                f"duplicate_identifier:licences:{section_key}:{row_number}:{company_id}"
            )
        seen_licence_ids.add(licence_id)
        review_reasons = sorted(set(entry.get("review_reasons") or []))
        websites: List[Dict[str, Any]] = []
        for website_index, website in enumerate(entry.get("websites") or [], 1):
            host = _clean_text(website.get("host")).lower().rstrip(".")
            domain = _clean_text(website.get("domain")).lower().rstrip(".")
            if not host or not domain:
                warnings.append(
                    f"invalid_domain:{section_key}:{row_number}:{company_id}"
                )
                continue
            expected = host[4:] if host.startswith("www.") else host
            if expected != domain:
                raise ValidationError(
                    f"domain_mismatch:licences:{licence_id}:{host}:{domain}"
                )
            path = _clean_text(website.get("path"))
            if path and not path.startswith("/"):
                path = "/" + path
            query = _clean_text(website.get("query"))
            fragment = _clean_text(website.get("fragment"))
            link_id = _stable_id(
                "ua-licence-website",
                "|".join([licence_id, host, path, query, fragment]),
            )
            if link_id in seen_link_ids:
                continue
            seen_link_ids.add(link_id)
            link = {
                "link_id": link_id,
                "licence_id": licence_id,
                "licence_type": _SECTION_TITLES.get(section_key),
                "licence_type_key": section_key,
                "operator_id": operator_id,
                "operator_name": holder_name,
                "operator_name_normalized": operator["operator_name_normalized"],
                "company_id": company_id,
                "section_key": section_key,
                "row_number": row_number,
                "source_row_index": entry.get("source_row_index"),
                "website_raw": _clean_text(website.get("website_raw")),
                "url": _clean_text(website.get("url")),
                "scheme": _clean_text(website.get("scheme")).lower() or "https",
                "host": host,
                "domain": domain,
                "subdomain": _clean_text(website.get("subdomain")).lower(),
                "path": path,
                "query": query,
                "fragment": fragment,
                "website_index": website_index,
                "source_url": source_url,
                "source_document_url": document_url or entry.get("source_document_url"),
                "source_context": _clean_text(website.get("source_context"))
                or "published_website_or_mobile_app_column",
                "domain_scope": "published_operator_website",
            }
            websites.append(link)
            licence_domains.append(link)
            operator["domain_names"].add(domain)
            operator["website_urls"].add(link["url"])

        domain_names = sorted({item["domain"] for item in websites})
        licence = {
            "licence_id": licence_id,
            "record_type": "online_or_bookmaking_licence",
            "operator_id": operator_id,
            "operator_name": holder_name,
            "holder_name": holder_name,
            "company_id": company_id,
            "company_id_type": operator["company_id_type"],
            "legal_form_raw": entry.get("legal_form_raw"),
            "legal_form": entry.get("legal_form"),
            "operator_name_normalized": operator["operator_name_normalized"],
            "section_key": section_key,
            "section_title": _SECTION_TITLES.get(section_key),
            "section_heading_raw": entry.get("section_title"),
            "row_number": row_number,
            "source_row_index": entry.get("source_row_index"),
            "location": _clean_text(entry.get("location")),
            "decision_date_raw": entry.get("decision_date_raw"),
            "decision_date": entry.get("decision_date"),
            "decision_number": entry.get("decision_number"),
            "issuing_decision": copy.deepcopy(entry.get("issuing_decision")),
            "decisions": copy.deepcopy(entry.get("decisions") or []),
            "decision_count": len(entry.get("decisions") or []),
            "issue_date_raw": entry.get("issue_date_raw"),
            "issue_date": entry.get("issue_date"),
            "issue_dates": copy.deepcopy(entry.get("issue_dates") or []),
            "issue_date_count": len(entry.get("issue_dates") or []),
            "license_number": None,
            "status": "listed",
            "status_text": entry.get("status_text")
            or "Published in the PlayCity Ukraine licence and permit register",
            "status_wording": entry.get("status_wording"),
            "status_wording_segments": list(entry.get("status_wording_segments") or []),
            "original_wording": entry.get("original_wording"),
            "raw_row_text": entry.get("raw_row_text"),
            "brand_names": list(entry.get("brand_names") or []),
            "websites": websites,
            "website_count": len(websites),
            "domain_names": domain_names,
            "review_required": bool(review_reasons),
            "review_reasons": review_reasons,
            "warnings": sorted(set(entry.get("warnings") or [])),
            "source_url": source_url,
            "source_document_url": document_url or entry.get("source_document_url"),
        }
        licences.append(licence)
        operator["licence_ids"].add(licence_id)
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
            str(item.get("operator_name") or ""),
            str(item.get("company_id") or ""),
        ),
    ):
        operator_licences = sorted(
            licences_by_operator.get(operator["operator_id"], []),
            key=lambda item: (
                str(item.get("section_key") or ""),
                int(item.get("row_number") or 0),
            ),
        )
        operator["operator_name_variants"] = sorted(
            operator["operator_name_variants"]
        )
        operator["licence_ids"] = sorted(operator["licence_ids"])
        operator["section_keys"] = sorted(operator["section_keys"])
        operator["brand_names"] = sorted(
            operator["brand_names"], key=str.casefold
        )
        operator["domain_names"] = sorted(operator["domain_names"])
        operator["domains"] = list(operator["domain_names"])
        operator["website_urls"] = sorted(operator["website_urls"])
        operator["locations"] = sorted(operator["locations"])
        operator["addresses"] = list(operator["locations"])
        operator["address"] = (
            operator["locations"][0] if operator["locations"] else None
        )
        operator["decision_numbers"] = sorted(operator["decision_numbers"])
        operator["review_reasons"] = sorted(operator["review_reasons"])
        operator["licence_count"] = len(operator_licences)
        operator["permit_count"] = len(operator_licences)
        operator["website_count"] = len(operator["website_urls"])
        operator["domain_count"] = len(operator["domain_names"])
        operator["brand_count"] = len(operator["brand_names"])
        operator["licences"] = operator_licences
        operator["permits"] = operator_licences
        operators.append(operator)

    licences_sorted = sorted(
        licences,
        key=lambda item: (
            int(item.get("source_row_index") or 0),
            str(item.get("operator_name") or "").casefold(),
        ),
    )
    licence_domains_sorted = sorted(
        licence_domains,
        key=lambda item: (
            str(item.get("domain") or ""),
            str(item.get("operator_name") or "").casefold(),
            str(item.get("section_key") or ""),
            int(item.get("row_number") or 0),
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
                "subdomains": set(),
                "licence_ids": set(),
                "operator_ids": set(),
                "operator_names": set(),
                "section_keys": set(),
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
        aggregate["section_keys"].add(link["section_key"])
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
            "section_keys": sorted(filter(None, aggregate["section_keys"])),
            "link_ids": link_ids,
            "raw_urls": sorted(filter(None, aggregate["raw_urls"])),
            "urls": sorted(filter(None, aggregate["urls"])),
            "licence_count": len(licence_ids),
            "operator_count": len(operator_ids),
            "link_count": len(link_ids),
            "is_multi_operator": len(operator_ids) > 1,
            "is_multi_licence": len(licence_ids) > 1,
            "domain_scope": "published_operator_website",
        })

    section_list = [
        section for section in (source.get("sections") or [])
        if isinstance(section, dict)
    ]
    section_counts = dict(Counter(
        str(item.get("section_key") or "unknown") for item in licences_sorted
    ))
    filter_meta = {
        "applied": True,
        "scope": "playcity_ukraine_online_casino_poker_bookmaking_register",
        "included_scope": list(INCLUDED_SECTIONS),
        "excluded_scope": list(EXCLUDED_SECTIONS),
        "included_sections": list(INCLUDED_SECTIONS),
        "excluded_sections": [
            key for key in EXCLUDED_SECTIONS
            if any(
                section.get("section_key") == key
                for section in section_list
            )
        ],
        "excluded_reason": (
            "Keeps only the online poker, online casino and bookmaking "
            "activity sections of the PlayCity licence and permit register. "
            "Land-based casino, slot halls, equipment/table licensing, "
            "bookmaker outlets, gambling services and premises compliance "
            "sections are out of scope."
        ),
        "raw_licence_entries": len(entries),
        "included_licence_entries": len(licences_sorted),
        "excluded_licence_entries": 0,
        "included_operator_count": len(operators),
        "included_licence_count": len(licences_sorted),
        "section_counts": section_counts,
        "source_document_title": (
            (documents.get("licence_register_pdf") or {}).get("title")
            or source.get("title")
        ),
    }
    tables = {
        "register_page": {
            "present": True,
            "url": source_url,
            "title": (documents.get("register_page") or {}).get("title")
            or (source.get("register_page") or {}).get("title"),
            "sha256": (documents.get("register_page") or {}).get("sha256"),
            "byte_length": (documents.get("register_page") or {}).get("byte_length"),
            "http_status": (documents.get("register_page") or {}).get("http_status"),
            "link_url": ((source.get("register_link") or {}).get("url")),
            "drive_file_id": ((source.get("register_link") or {}).get("drive_file_id")),
            "fields": ["licence_register_link"],
        },
        "licence_register_pdf": {
            "present": True,
            "url": (documents.get("licence_register_pdf") or {}).get("url"),
            "download_url": (documents.get("licence_register_pdf") or {}).get("download_url"),
            "drive_file_id": (documents.get("licence_register_pdf") or {}).get("drive_file_id"),
            "title": (documents.get("licence_register_pdf") or {}).get("title"),
            "page_count": (documents.get("licence_register_pdf") or {}).get("page_count"),
            "row_count": (documents.get("licence_register_pdf") or {}).get("row_count"),
            "sha256": (documents.get("licence_register_pdf") or {}).get("sha256"),
            "data_sha256": (documents.get("licence_register_pdf") or {}).get("data_sha256"),
            "byte_length": (documents.get("licence_register_pdf") or {}).get("byte_length"),
            "http_status": (documents.get("licence_register_pdf") or {}).get("http_status"),
            "extraction_mode": (documents.get("licence_register_pdf") or {}).get("extraction_mode"),
            "fields": [
                "holder_name", "company_id", "location", "decisions",
                "issue_dates", "brand_names", "websites", "original_wording",
            ],
        },
    }
    counts = _derive_counts_from_index({
        "operators": operators,
        "licences": licences_sorted,
        "licence_domains": licence_domains_sorted,
        "domains": domains,
    })
    return {
        "schema": INDEX_SCHEMA,
        "source_id": SOURCE_ID,
        "source_code": SOURCE_CODE,
        "source_name": SOURCE_NAME,
        "jurisdiction": JURISDICTION,
        "source_url": source_url,
        "register_url": source_url,
        "source_document_url": document_url or None,
        "parser_version": PARSER_VERSION,
        "filter": filter_meta,
        "counts": counts,
        "status_counts": {
            "sections": section_counts,
            "licences": dict(Counter(
                str(item.get("status") or "unknown") for item in licences_sorted
            )),
        },
        "notes": [
            "Follows the PlayCity homepage licence-register link to the current official document and keeps only online poker, online casino and bookmaking activity sections.",
            "Preserves holder name, company identification code, location, brands, explicitly published websites/mobile app links, every issuing/amendment/termination decision date and number, issue dates and the original status wording.",
            "Land-based casino, slot halls, equipment/table licensing, bookmaker outlets, gambling services and premises compliance sections are excluded.",
            "Repeated identical canonical snapshots update last_observed_at without duplicating records; Google Drive file metadata, page layout and row order do not create duplicate snapshots.",
        ],
        "tables": tables,
        "documents": documents,
        "sections": section_list,
        "warnings": sorted(set(warnings)),
        "operators": operators,
        "licences": licences_sorted,
        "licence_domains": licence_domains_sorted,
        "domains": domains,
    }


def parse_ukraine_register_payload(
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    return build_ukraine_index(
        parse_ukraine_source_payload(payload, now=now)
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_ukraine_register(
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
    if list(filter_meta.get("included_scope") or []) != list(INCLUDED_SECTIONS):
        raise ValidationError("invalid_filter_included_scope")
    if list(filter_meta.get("excluded_scope") or []) != list(EXCLUDED_SECTIONS):
        raise ValidationError("invalid_filter_excluded_scope")
    raw_entries = int(filter_meta.get("raw_licence_entries") or 0)
    included_entries = int(filter_meta.get("included_licence_entries") or 0)
    if raw_entries <= 0 or included_entries <= 0:
        raise ValidationError("empty_filter_entry_counts")
    if included_entries != int(counts.get("licences") or 0):
        raise ValidationError("licence_count_mismatch:filter")
    if int(filter_meta.get("included_operator_count") or 0) != int(
        counts.get("operators") or 0
    ):
        raise ValidationError("operator_count_mismatch:filter")
    table_doc = tables.get("licence_register_pdf") or {}
    if int(table_doc.get("row_count") or 0) != raw_entries:
        raise ValidationError("row_count_mismatch:licence_register_pdf")

    operator_map: Dict[str, Dict[str, Any]] = {}
    for operator in index.get("operators") or []:
        if not isinstance(operator, dict):
            raise ValidationError("invalid_operator")
        operator_id = str(operator.get("operator_id") or "").strip()
        if not operator_id:
            raise ValidationError("empty_identifier:operators:operator_id")
        if operator_id in operator_map:
            raise ValidationError(f"duplicate_identifier:operators:{operator_id}")
        if not str(operator.get("company_id") or "").strip():
            raise ValidationError(f"empty_identifier:operators:company_id:{operator_id}")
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
        if not isinstance(operator.get("websites") or [], list):
            # Operators expose domain_names/website_urls; tolerate absence of websites.
            pass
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
        if str(licence.get("operator_name") or "") != str(
            operator.get("operator_name") or ""
        ):
            raise ValidationError(f"operator_name_mismatch:licences:{licence_id}")
        if str(licence.get("company_id") or "") != str(
            operator.get("company_id") or ""
        ):
            raise ValidationError(f"company_id_mismatch:licences:{licence_id}")
        section_key = str(licence.get("section_key") or "")
        if section_key not in INCLUDED_SECTIONS:
            raise ValidationError(
                f"unexpected_section:licences:{licence_id}:{section_key}"
            )
        try:
            row_number = int(licence.get("row_number"))
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"invalid_row_number:licences:{licence_id}"
            ) from exc
        if row_number <= 0:
            raise ValidationError(f"invalid_row_number:licences:{licence_id}")
        if not isinstance(licence.get("decisions"), list):
            raise ValidationError(f"invalid_decisions:licences:{licence_id}")
        if int(licence.get("decision_count") or 0) != len(
            licence.get("decisions") or []
        ):
            raise ValidationError(f"decision_count_mismatch:licences:{licence_id}")
        if not any(
            isinstance(item, dict) and item.get("kind") == "issuing_decision"
            for item in licence.get("decisions") or []
        ):
            raise ValidationError(f"missing_issuing_decision:licences:{licence_id}")
        for field in ("decision_date", "issue_date"):
            value = licence.get(field)
            if value is not None and not _is_iso_date(value):
                raise ValidationError(
                    f"invalid_date:licences:{licence_id}:{field}"
                )
        for item in licence.get("issue_dates") or []:
            if not isinstance(item, dict):
                raise ValidationError(f"invalid_issue_date_entry:{licence_id}")
            if item.get("date") is not None and not _is_iso_date(item.get("date")):
                raise ValidationError(f"invalid_date:licences:{licence_id}:issue_dates")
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
                raise ValidationError(f"empty_identifier:licence_domains:{licence_id}")
            if link_id in link_map:
                raise ValidationError(f"duplicate_identifier:licence_domains:{link_id}")
            host = str(website.get("host") or "").strip().lower()
            domain = str(website.get("domain") or "").strip().lower()
            expected = host[4:] if host.startswith("www.") else host
            if not host or not domain or expected != domain:
                raise ValidationError(
                    f"domain_mismatch:licences:{licence_id}:{host}:{domain}"
                )
            if str(website.get("licence_id") or "") != licence_id:
                raise ValidationError(f"licence_id_mismatch:licence_domains:{link_id}")
            if str(website.get("operator_id") or "") != operator_id:
                raise ValidationError(f"operator_id_mismatch:licence_domains:{link_id}")
            link_map[link_id] = website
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

    link_ids = set(link_map)
    for link in index.get("licence_domains") or []:
        if not isinstance(link, dict):
            raise ValidationError("invalid_licence_domain_link")
        link_id = str(link.get("link_id") or "").strip()
        if not link_id or link_id not in link_ids:
            raise ValidationError(f"missing_website_reference:licence_domains:{link_id or '?'}")
        licence = licence_map.get(str(link.get("licence_id") or ""))
        if licence is None:
            raise ValidationError(f"missing_licence_reference:licence_domains:{link_id}")
        if str(link.get("operator_id") or "") != str(licence.get("operator_id") or ""):
            raise ValidationError(f"operator_id_mismatch:licence_domains:{link_id}")
    if {
        str(link.get("link_id") or "") for link in index.get("licence_domains") or []
        if isinstance(link, dict)
    } != link_ids:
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
        link_ids_row = list(domain_row.get("link_ids") or [])
        operator_ids_row = list(domain_row.get("operator_ids") or [])
        licence_ids_row = list(domain_row.get("licence_ids") or [])
        if int(domain_row.get("link_count") or 0) != len(link_ids_row):
            raise ValidationError(f"link_count_mismatch:domains:{domain}")
        if int(domain_row.get("operator_count") or 0) != len(operator_ids_row):
            raise ValidationError(f"operator_count_mismatch:domains:{domain}")
        if int(domain_row.get("licence_count") or 0) != len(licence_ids_row):
            raise ValidationError(f"licence_count_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_operator")) != (len(operator_ids_row) > 1):
            raise ValidationError(f"multi_operator_flag_mismatch:domains:{domain}")
        if bool(domain_row.get("is_multi_licence")) != (len(licence_ids_row) > 1):
            raise ValidationError(f"multi_licence_flag_mismatch:domains:{domain}")
        for link_id in link_ids_row:
            if str(link_id) not in link_ids:
                raise ValidationError(f"missing_link_reference:domains:{domain}:{link_id}")
            if str(link_map[str(link_id)].get("domain") or "") != domain:
                raise ValidationError(f"domain_mismatch:domains:{domain}:{link_id}")
    flattened_domains = {str(link.get("domain") or "") for link in link_map.values()}
    if flattened_domains != domain_names:
        raise ValidationError(
            "missing_domain_aggregate:"
            f"{sorted(flattened_domains ^ domain_names)[0]}"
        )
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
        "section_key": licence.get("section_key"),
        "section_title": licence.get("section_title"),
        "row_number": licence.get("row_number"),
        "decision_date": licence.get("decision_date"),
        "decision_date_raw": licence.get("decision_date_raw"),
        "decision_number": licence.get("decision_number"),
        "location": licence.get("location"),
        "decisions": copy.deepcopy(licence.get("decisions") or []),
        "issue_date": licence.get("issue_date"),
        "issue_dates": copy.deepcopy(licence.get("issue_dates") or []),
        "brand_names": list(licence.get("brand_names") or []),
        "domain_names": list(licence.get("domain_names") or []),
        "status_wording": licence.get("status_wording"),
        "original_wording": licence.get("original_wording"),
        "review_reasons": sorted(licence.get("review_reasons") or []),
    }


def compute_ukraine_changes(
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
            "licence_ids": list(item.get("licence_ids") or []),
            "section_keys": list(item.get("section_keys") or []),
            "domain_names": list(item.get("domain_names") or []),
        }
        for item in previous.get("operators") or []
        if item.get("operator_id")
    }
    new_ops = {
        str(item.get("operator_id") or ""): {
            "operator_id": item.get("operator_id"),
            "operator_name": item.get("operator_name"),
            "company_id": item.get("company_id"),
            "licence_ids": list(item.get("licence_ids") or []),
            "section_keys": list(item.get("section_keys") or []),
            "domain_names": list(item.get("domain_names") or []),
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
                "section_key": after.get("section_key"),
                "row_number": after.get("row_number"),
                "field_changes": changed,
            })
    added_ops = [new_ops[key] for key in sorted(set(new_ops) - set(prev_ops))]
    removed_ops = [prev_ops[key] for key in sorted(set(prev_ops) - set(new_ops))]
    added_licences = [
        new_licences[key] for key in sorted(set(new_licences) - set(prev_licences))
    ]
    removed_licences = [
        prev_licences[key] for key in sorted(set(prev_licences) - set(new_licences))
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
        "domains_added": sorted(set(new_domains) - set(prev_domains)),
        "domains_added_count": len(set(new_domains) - set(prev_domains)),
        "domains_removed": sorted(set(prev_domains) - set(new_domains)),
        "domains_removed_count": len(set(prev_domains) - set(new_domains)),
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_ukraine_register_text(index: Dict[str, Any]) -> str:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    filter_meta = index.get("filter") or {}
    lines: List[str] = [
        "PlayCity Ukraine — Online Casino, Online Poker and Bookmaking Licence Register",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register page: {index.get('register_url', PLAY_CITY_URL)}",
        f"Current document: {index.get('source_document_url') or '-'}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "OPERATORS, LICENCES, DECISIONS AND ORIGINAL WORDING",
        "",
    ]
    for operator in index.get("operators") or []:
        lines.append(
            f"{operator.get('operator_id', '')} | company_id={operator.get('company_id', '')} | "
            f"{operator.get('operator_name', '')} | "
            f"sections={','.join(operator.get('section_keys') or [])} | "
            f"licences={operator.get('licence_count', 0)} | "
            f"domains={','.join(operator.get('domain_names') or []) or '-'} | "
            f"review={str(bool(operator.get('review_required'))).lower()}"
        )
        for licence in operator.get("licences") or []:
            lines.append(
                f"  [{licence.get('section_key', '')}] Row {licence.get('row_number', '')} "
                f"[{licence.get('licence_id', '')}] | "
                f"decision={licence.get('decision_date_raw') or '-'} "
                f"№ {licence.get('decision_number') or '-'} | "
                f"issue={licence.get('issue_date_raw') or '-'} | "
                f"location={licence.get('location') or '-'}"
            )
            for decision in licence.get("decisions") or []:
                lines.append(
                    f"    Decision [{decision.get('kind', '')}]: "
                    f"{decision.get('date_raw', '')} № {decision.get('number', '')} | "
                    f"{decision.get('raw', '')}"
                )
            if licence.get("brand_names"):
                lines.append(
                    "    Brands: " + ", ".join(licence.get("brand_names") or [])
                )
            for website in licence.get("websites") or []:
                lines.append(
                    f"    Website: {website.get('website_raw', '')} "
                    f"[url={website.get('url', '')} host={website.get('host', '')} "
                    f"domain={website.get('domain', '')} path={website.get('path', '')} "
                    f"link={website.get('link_id', '')}]"
                )
            if licence.get("status_wording"):
                lines.append(
                    "    Original status wording: "
                    + licence.get("status_wording", "")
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
            f"operator_names={'; '.join(domain.get('operator_names') or [])}"
        )
    lines.append("")

    lines.extend(["SCOPE FILTER SUMMARY", ""])
    lines.append(
        "Included sections: " + ", ".join(filter_meta.get("included_sections") or [])
    )
    lines.append(
        "Excluded sections: " + ", ".join(filter_meta.get("excluded_sections") or [])
    )
    lines.append(
        f"Raw entries: {filter_meta.get('raw_licence_entries', 0)} | "
        f"Included entries: {filter_meta.get('included_licence_entries', 0)} | "
        f"Excluded entries: {filter_meta.get('excluded_licence_entries', 0)}"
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

def _http_get_once(url: str, *, timeout: int) -> Tuple[bytes, Dict[str, str], int]:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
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
    label: str = "register_page",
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
                f"ukraine {label}: rate limited, retrying in {delay:.1f}s",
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
        if not payload.strip():
            raise SourceUnavailable(f"empty_response:{label}")
        return payload, headers, status
    raise SourceUnavailable(f"fetch_failed:{label}")


def fetch_ukraine_payload(
    *,
    source_url: str = PLAY_CITY_URL,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    include_pdf_bytes: bool = False,
) -> Dict[str, Any]:
    """Fetch PlayCity page, follow the register link and extract the current PDF."""
    retrieved_at = _iso(_now_utc())
    page_bytes, page_headers, page_status = _fetch_bytes_with_retries(
        source_url,
        timeout=timeout,
        max_retries=max_retries,
        label="register_page",
    )
    page_html = page_bytes.decode("utf-8", errors="replace")
    content_type = (page_headers.get("content-type") or "").casefold()
    if content_type and "html" not in content_type and "xhtml" not in content_type:
        raise SourceUnavailable(
            f"unexpected_content_type:register_page:{content_type}"
        )
    try:
        page_info = parse_ukraine_register_page_html(
            page_html, source_url=source_url
        )
    except ValidationError as exc:
        raise SourceUnavailable(f"invalid_page:register_page:{exc}") from exc
    link = page_info.get("register_link")
    if not link:
        raise SourceUnavailable("missing_register_link:register_page")
    link_url = _clean_text(link.get("url"))
    drive_id = _clean_text(link.get("drive_file_id"))
    candidate_urls: List[str] = []
    if drive_id:
        candidate_urls.append(
            f"https://drive.usercontent.google.com/uc?id={drive_id}&export=download"
        )
        candidate_urls.append(
            f"https://drive.google.com/uc?export=download&confirm=t&id={drive_id}"
        )
    elif link_url:
        candidate_urls.append(link_url)
    if not candidate_urls:
        raise SourceUnavailable("register_document_url_missing:register_page")
    if request_delay > 0:
        time.sleep(float(request_delay))
    pdf_bytes: Optional[bytes] = None
    pdf_headers: Dict[str, str] = {}
    pdf_status = 0
    used_url = candidate_urls[0]
    last_reason = "invalid_pdf_payload"
    for candidate in candidate_urls:
        try:
            body, headers, status = _fetch_bytes_with_retries(
                candidate,
                timeout=timeout,
                max_retries=max_retries,
                label="licence_register_document",
            )
        except SourceUnavailable as exc:
            last_reason = str(exc)
            continue
        if body.lstrip().startswith(b"%PDF-"):
            pdf_bytes = body
            pdf_headers = headers
            pdf_status = status
            used_url = candidate
            break
        decoded = body[:4000].decode("utf-8", errors="ignore").casefold()
        if any(marker in decoded for marker in _CHALLENGE_MARKERS):
            last_reason = "challenge_detected:licence_register_document"
        elif "html" in (headers.get("content-type") or "").casefold():
            last_reason = "unexpected_html_response:licence_register_document"
        else:
            last_reason = "invalid_pdf_payload:licence_register_document"
    if pdf_bytes is None:
        raise SourceUnavailable(last_reason)
    try:
        text, page_count, document_title = _extract_pdf_text(
            pdf_bytes, layout=False
        )
    except SourceUnavailable as exc:
        raise SourceUnavailable(
            f"pdf_extraction_failed:licence_register_document:{exc}"
        ) from exc
    try:
        parse_ukraine_register_text(
            text,
            source_url=source_url,
            source_document_url=link_url or used_url,
        )
    except ValidationError as exc:
        raise SourceUnavailable(
            f"invalid_register_document:licence_register_document:{exc}"
        ) from exc
    sha = _sha256_bytes(pdf_bytes)
    sanitized_html = _sanitize_html_tokens(page_html)
    page_sha = _sha256_bytes(sanitized_html.encode("utf-8"))
    requests_meta = [{
        "kind": "register_page",
        "url": source_url,
        "status": "ok",
        "http_status": page_status,
        "sha256": page_sha,
        "byte_length": len(sanitized_html.encode("utf-8")),
    }, {
        "kind": "licence_register_document",
        "url": used_url,
        "status": "ok",
        "http_status": pdf_status,
        "sha256": sha,
        "byte_length": len(pdf_bytes),
        "page_count": page_count,
    }]
    return {
        "source_url": source_url,
        "retrieved_at": retrieved_at,
        "page": {
            "url": source_url,
            "html": sanitized_html,
            "sha256": page_sha,
            "byte_length": len(sanitized_html.encode("utf-8")),
            "content_type": page_headers.get("content-type"),
            "http_status": page_status,
        },
        "register_link": {
            **link,
            "drive_file_id": drive_id or None,
            "download_url": used_url,
        },
        "document": {
            "url": link_url,
            "download_url": used_url,
            "drive_file_id": drive_id or None,
            "title": document_title,
            "text": text,
            "pdf_bytes": pdf_bytes if include_pdf_bytes else None,
            "sha256": sha,
            "byte_length": len(pdf_bytes),
            "content_type": pdf_headers.get("content-type")
            or "application/pdf",
            "http_status": pdf_status,
            "page_count": page_count,
            "extraction_mode": "plain",
        },
        "requests": requests_meta,
    }


fetch_ukraine_register_payload = fetch_ukraine_payload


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
    document_entry = raw_payload.get("document")
    if isinstance(document_entry, dict):
        metadata["licence_register_pdf"] = {
            key: document_entry.get(key)
            for key in (
                "url", "download_url", "drive_file_id", "title", "sha256",
                "byte_length", "content_type", "http_status", "page_count",
                "extraction_mode",
            )
            if document_entry.get(key) is not None
        }
        text_value = None
        for key in ("text", "layout_text", "pdf_text"):
            if document_entry.get(key) is not None:
                text_value = document_entry.get(key)
                break
        if text_value is not None:
            _atomic_write_text(
                raw_dir / "extracted_text" / "licence_register.txt",
                _decode_text(text_value),
            )
        pdf_value = document_entry.get("pdf_bytes")
        if isinstance(pdf_value, str):
            try:
                pdf_value = base64.b64decode(pdf_value)
            except Exception:  # noqa: BLE001
                pdf_value = None
        if isinstance(pdf_value, (bytes, bytearray)):
            _atomic_write_bytes(
                raw_dir / "licence_register.pdf", bytes(pdf_value)
            )
    _atomic_write_json(raw_dir / "documents.json", metadata)
    _atomic_write_json(
        raw_dir / "requests.json",
        raw_payload.get("requests") if isinstance(raw_payload, dict) else [],
    )


def refresh_ukraine_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = PLAY_CITY_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    include_pdf_bytes: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a Ukraine PlayCity register snapshot."""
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
            raw_payload = fetch_ukraine_payload(
                source_url=source_url,
                timeout=timeout,
                request_delay=request_delay,
                max_retries=max_retries,
                include_pdf_bytes=include_pdf_bytes or keep_raw,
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
        source = parse_ukraine_source_payload(raw_payload, now=retrieved_dt)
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

    content_hash, component_hashes = compute_ukraine_content_hash(source)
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
        index = build_ukraine_index(source)
        index["source_url"] = source_url
        index["register_url"] = source_url
        validation_warnings = validate_ukraine_register(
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
    changes = compute_ukraine_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/ukraine_register.json"
    txt_rel = f"{snapshot_ref}/ukraine_register.txt"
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
            (source_documents.get("register_page") or {}).get("url"),
            (source_documents.get("licence_register_pdf") or {}).get("url"),
            (source_documents.get("licence_register_pdf") or {}).get("download_url"),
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
        _atomic_write_json(staging_dir / "ukraine_register.json", index)
        _atomic_write_text(
            staging_dir / "ukraine_register.txt",
            render_ukraine_register_text(index),
        )
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        staged_index = _load_json(staging_dir / "ukraine_register.json")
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
        staged_text = (staging_dir / "ukraine_register.txt").read_text(encoding="utf-8")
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
            "Follow the PlayCity Ukraine licence register link to the current "
            "document and preserve online casino, online poker and bookmaking "
            "issues, terms, decisions and original wording."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/ukraine)",
    )
    parser.add_argument("--source-url", default=PLAY_CITY_URL)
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
        help="Store sanitized page HTML, extracted text and PDF bytes inside the snapshot",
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
        summary = refresh_ukraine_register(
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
