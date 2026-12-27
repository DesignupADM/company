"""Malta Gaming Authority (MGA) full-register scraper and local index.

Follows ``igaming-licence-sources.md`` for the Malta direction:

* Render the MGA Licensee Register (JS application) and enumerate every
  authorisation card.
* Fetch each licensee's official Dynamic Seal of Authorisation verification
  page for exact licences, status, domains, game types, service providers and
  ADRs.
* Fetch the full MGA Enforcement Register and preserve each dated notice's
  wording separately from current register status.
* Stage and validate every run before publishing; failures leave the previous
  published snapshot intact.
* Keep run ID, original URLs, UTC retrieval time, content hash, parser version
  and snapshot reference in a manifest.
* Repeated identical reads update the last-observation time without creating
  duplicate snapshots.

Outputs under ``data/regulatory/mga/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/mga_register.json``
    Full joined register index.
``snapshots/<snapshot_id>/mga_register.txt``
    Human-readable full listing.
``snapshots/<snapshot_id>/manifest.json``
    Per-snapshot manifest copy.
``failed/<run_id>.json``
    Validation/parse/fetch failures (previous snapshot stays published).
``runs.jsonl``
    Append-only run log.

The licensee register is a JavaScript application. Live fetching uses
Playwright for that page; all other pages are fetched as server-rendered HTML.
Tests and offline runs can inject a payload or fetcher instead.
"""
from __future__ import annotations

from Intelligence.bunny_storage import PROJECT_ROOT, upload_paths

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urljoin, urlsplit

INDEX_SCHEMA = "mga_register/1"
MANIFEST_SCHEMA = "mga_refresh_manifest/1"
PARSER_VERSION = "mga_register_parser/1"

MGA_REGISTER_URL = "https://mgalicenseeregister.mga.org.mt/"
MGA_VERIFICATION_URL = (
    "https://authorisation.mga.org.mt/verification.aspx"
    "?lang=EN&company={company_guid}&details=1"
)
MGA_ENFORCEMENT_URL = "https://www.mga.org.mt/licensee-hub/enforcement-register/"
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/mga")
DEFAULT_MAX_DROP_RATIO = 0.2
DEFAULT_REQUEST_DELAY = 1.0

_DROP_CHECK_KEYS = (
    "authorisations",
    "licensees",
    "licences",
    "game_type_rows",
    "domains",
    "licensees_with_domains",
    "enforcement_entries",
)


class SourceUnavailable(RuntimeError):
    """Raised when MGA source pages cannot be fetched."""


class ValidationError(RuntimeError):
    """Raised when a staged snapshot fails pre-publish validation."""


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


def _decode_html(payload: Any) -> str:
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload).decode("utf-8", errors="replace")
    if payload is None:
        return ""
    return str(payload)


def _normalize_optional_date(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text or text.upper() in {"N/A", "NA", "NONE", "-"}:
        return None
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if match:
        day, month, year = (int(part) for part in match.groups())
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return text
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    return text


def _parse_sandbox_date(value: Any) -> Optional[str]:
    text = _clean_text(value)
    if not text:
        return None
    for fmt in ("%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return text


def _normalize_url_fields(raw_value: Any, href_value: Any = None) -> Optional[Dict[str, Any]]:
    """Normalize a published website URL while preserving the raw value.

    Keeps subdomains in ``host`` (including ``www.``), provides a ``www.``
    stripped ``domain`` for matching, and retains any path. The original
    displayed value and href are preserved.
    """
    raw_text = _clean_text(raw_value)
    href_text = _clean_text(href_value) if href_value is not None else ""
    candidate = href_text or raw_text
    if not candidate:
        return None
    if "://" not in candidate:
        candidate = "http://" + candidate
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname or ""
        path = parsed.path or ""
        scheme = parsed.scheme or ""
    except ValueError:
        return None
    host = hostname.lower().rstrip(".")
    if host and any(ord(ch) > 127 for ch in host):
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    if not host:
        return None
    match_domain = host[4:] if host.startswith("www.") else host
    return {
        "raw": raw_text or href_text,
        "href": href_text or raw_text,
        "scheme": scheme,
        "host": host,
        "domain": match_domain,
        "path": path.rstrip("/") or "",
    }


def _company_guid_from_url(value: Any) -> str:
    text = _clean_text(value)
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    query = parse_qs(parsed.query)
    values = query.get("company") or query.get("Company") or []
    return _clean_text(values[0]) if values else ""


def _verification_url_for(guid: str) -> str:
    return MGA_VERIFICATION_URL.format(company_guid=guid)


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _sha256_json(payload: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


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

    def __init__(self, tag: str, attrs: Optional[Dict[str, str]] = None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: List[Any] = []

    def classes(self) -> List[str]:
        return str(self.attrs.get("class") or "").split()

    def get(self, name: str, default: str = "") -> str:
        value = self.attrs.get(name)
        return str(value) if value is not None else default


class _HtmlTreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode("document")
        self.stack: List[_HtmlNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: Sequence[Tuple[str, Optional[str]]]):
        node = _HtmlNode(
            tag.lower(),
            {key.lower(): (value if value is not None else "") for key, value in attrs},
        )
        self.stack[-1].children.append(node)
        if node.tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: Sequence[Tuple[str, Optional[str]]]):
        node = _HtmlNode(
            tag.lower(),
            {key.lower(): (value if value is not None else "") for key, value in attrs},
        )
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str):
        lowered = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == lowered:
                del self.stack[index:]
                return

    def handle_data(self, data: str):
        if data:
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
    class_contains: Optional[str] = None,
    id_value: Optional[str] = None,
) -> List[_HtmlNode]:
    result: List[_HtmlNode] = []
    for item in _iter_nodes(node):
        if tag and item.tag != tag:
            continue
        if class_contains and class_contains not in item.classes():
            continue
        if id_value is not None and item.get("id") != id_value:
            continue
        result.append(item)
    return result


def _find_first(
    node: _HtmlNode,
    tag: Optional[str] = None,
    *,
    class_contains: Optional[str] = None,
    id_value: Optional[str] = None,
) -> Optional[_HtmlNode]:
    for item in _iter_nodes(node):
        if tag and item.tag != tag:
            continue
        if class_contains and class_contains not in item.classes():
            continue
        if id_value is not None and item.get("id") != id_value:
            continue
        return item
    return None


def _node_text(node: Any) -> str:
    parts: List[str] = []

    def walk(item: Any):
        if isinstance(item, str):
            parts.append(item)
            return
        if item.tag in {"script", "style", "noscript"}:
            return
        if item.tag == "br":
            parts.append(" ")
            return
        for child in item.children:
            walk(child)

    if isinstance(node, _HtmlNode):
        walk(node)
    else:
        parts.append(str(node or ""))
    return _clean_text("".join(parts))


def _node_lines(node: Any) -> List[str]:
    chunks: List[str] = []

    def walk(item: Any):
        if isinstance(item, str):
            chunks.append(item)
            return
        if item.tag in {"script", "style", "noscript"}:
            return
        if item.tag == "br":
            chunks.append("\n")
            return
        block = item.tag in _BLOCK_TAGS
        if block:
            chunks.append("\n")
        for child in item.children:
            walk(child)
        if block:
            chunks.append("\n")

    if isinstance(node, _HtmlNode):
        walk(node)
    lines = []
    for line in "".join(chunks).splitlines():
        cleaned = re.sub(r"[ \t\r\f\v\u00a0]+", " ", line).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def _node_plain_text(node: Any) -> str:
    return "\n".join(_node_lines(node))


def _table_rows(table: _HtmlNode) -> Tuple[List[str], List[List[_HtmlNode]]]:
    """Return header labels and rows belonging to this table only."""
    headers: List[str] = []
    rows: List[List[_HtmlNode]] = []

    def collect_rows(node: _HtmlNode) -> List[_HtmlNode]:
        found: List[_HtmlNode] = []
        for child in node.children:
            if not isinstance(child, _HtmlNode):
                continue
            if child.tag == "table":
                continue
            if child.tag == "tr":
                found.append(child)
                continue
            found.extend(collect_rows(child))
        return found

    for tr in collect_rows(table):
        cells = [
            child for child in tr.children
            if isinstance(child, _HtmlNode) and child.tag in {"th", "td"}
        ]
        if not cells:
            continue
        if all(cell.tag == "th" for cell in cells):
            if not headers:
                headers = [_node_text(cell) for cell in cells]
            continue
        rows.append(cells)
    return headers, rows


def _table_records(table: _HtmlNode) -> List[Dict[str, str]]:
    headers, rows = _table_rows(table)
    records: List[Dict[str, str]] = []
    for cells in rows:
        values = [_node_text(cell) for cell in cells]
        record: Dict[str, str] = {}
        for index, header in enumerate(headers):
            record[header] = values[index] if index < len(values) else ""
        records.append(record)
    return records


def _table_caption(table: _HtmlNode) -> str:
    for child in table.children:
        if isinstance(child, _HtmlNode) and child.tag == "caption":
            return _node_text(child)
    return ""


def _normalize_table_key(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip().casefold()


def _parse_list_record(raw_card: Dict[str, Any]) -> Dict[str, Any]:
    fields = dict(raw_card or {})
    table = fields.get("table")
    if isinstance(table, list):
        for pair in table:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                fields.setdefault(str(pair[0]), pair[1])
            elif isinstance(pair, dict) and "label" in pair:
                fields.setdefault(str(pair.get("label")), pair.get("value"))

    def pick(*keys: str) -> str:
        for key in keys:
            value = fields.get(key)
            if value is not None and _clean_text(value):
                return _clean_text(value)
        return ""

    company_name = pick("company_name", "Company Name")
    registration_number = pick("registration_number", "reg_no", "Reg. No.")
    authorisation_number = pick(
        "authorisation_number", "licence_number", "Authorisation Number", "authorization_number"
    )
    authorisation_type_full = pick("Authorisation type", "Licence Type")
    authorisation_type = authorisation_type_full or pick(
        "authorisation_type", "licence_type"
    )
    authorisation_type_short = pick("authorisation_type_short", "licence_type")
    if not authorisation_type_short:
        authorisation_type_short = authorisation_type
    status = pick("status", "Status")
    address = pick("registered_address", "Registered Address", "address")
    termination_raw = pick("termination_date", "Termination Date")
    telephone = pick(
        "telephone", "Entity Telephone Number", "contact_number", "Contact No."
    )
    email = pick("email", "General Email Address", "Email Address")
    seal_url = pick("seal_url", "verification_url", "company_seal_url", "Company Seal")

    if not authorisation_number:
        raise ValidationError("empty_identifier:licensee_register:authorisation_number")
    if not company_name:
        raise ValidationError("empty_identifier:licensee_register:company_name")
    company_guid = pick("company_guid") or _company_guid_from_url(seal_url)
    if not company_guid:
        raise ValidationError(
            f"empty_identifier:licensee_register:company_guid:{authorisation_number}"
        )
    if not seal_url:
        seal_url = _verification_url_for(company_guid)

    return {
        "authorisation_number": authorisation_number,
        "company_name": company_name,
        "company_guid": company_guid,
        "registration_number": registration_number,
        "authorisation_type": authorisation_type,
        "authorisation_type_short": authorisation_type_short,
        "status": status,
        "registered_address": address,
        "termination_date": _normalize_optional_date(termination_raw),
        "termination_date_raw": termination_raw or None,
        "telephone": telephone or None,
        "email": email or None,
        "seal_url": seal_url,
        "verification_url": _verification_url_for(company_guid),
        "source_url": MGA_REGISTER_URL,
    }


def parse_mga_list_records(raw_cards: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize raw MGA register cards extracted from the licensee register."""
    if not raw_cards:
        raise ValidationError("empty_table:licensee_register")
    records: List[Dict[str, Any]] = []
    seen_auth: set = set()
    for card in raw_cards:
        record = _parse_list_record(card)
        auth = record["authorisation_number"]
        if auth in seen_auth:
            raise ValidationError(f"duplicate_identifier:licensee_register:{auth}")
        seen_auth.add(auth)
        records.append(record)
    return sorted(records, key=lambda item: item["authorisation_number"])


_MAIL_RE = re.compile(
    r"""create_mail\(\s*["']([^"']*)["']\s*,\s*["']([^"']*)["']\s*,\s*["']([^"']*)["']\s*\)""",
    re.S,
)
_PROVIDER_REF_RE = re.compile(
    r"\s+((?:MGA/[A-Za-z0-9]+/\d+/\d+(?:-\d+)?)|(?:RN/\d+/\d+))\s*$"
)
_BULLET_SPLIT_RE = re.compile(r"[•●▪]")
_LINK_ITEM_RE = re.compile(r"^(?:[-*•●▪]\s*)+")


def _seal_fields(root: _HtmlNode) -> Dict[str, _HtmlNode]:
    fields: Dict[str, _HtmlNode] = {}
    for tr in _find_all(root, "tr"):
        children = [child for child in tr.children if isinstance(child, _HtmlNode)]
        for index, child in enumerate(children):
            if child.tag != "th":
                continue
            if "seal-content-label" not in child.classes():
                continue
            label = _normalize_table_key(_node_text(child)).rstrip(":").strip()
            td = next(
                (
                    item for item in children[index + 1:]
                    if isinstance(item, _HtmlNode) and item.tag == "td"
                ),
                None,
            )
            if td is not None and label and label not in fields:
                fields[label] = td
    return fields


def _extract_verification_email(td: Optional[_HtmlNode]) -> Optional[str]:
    if td is None:
        return None
    for node in _iter_nodes(td):
        if node.tag == "script":
            script_text = "".join(
                child for child in node.children if isinstance(child, str)
            )
            match = _MAIL_RE.search(script_text)
            if match:
                local, domain, tld = (part.strip() for part in match.groups())
                if local:
                    address = f"{local}@{domain}.{tld}".strip(".")
                    if address:
                        return address
        if node.tag == "a":
            href = node.get("href")
            if href.lower().startswith("mailto:"):
                address = href[7:].split("?", 1)[0].strip()
                if address:
                    return address
    visible = _node_text(td)
    if "@" in visible:
        return visible
    return None


def _extract_website_urls(td: Optional[_HtmlNode]) -> List[Dict[str, Any]]:
    if td is None:
        return []
    entries: List[Dict[str, Any]] = []
    li_nodes = _find_all(td, "li")
    if li_nodes:
        for li in li_nodes:
            anchors = _find_all(li, "a")
            raw = _node_text(li)
            href = anchors[0].get("href") if anchors else ""
            if not raw and not href:
                continue
            normalized = _normalize_url_fields(raw or href, href or raw)
            if normalized:
                entries.append(normalized)
    else:
        anchors = _find_all(td, "a")
        if anchors:
            for anchor in anchors:
                raw = _node_text(anchor) or anchor.get("href")
                href = anchor.get("href") or raw
                normalized = _normalize_url_fields(raw, href)
                if normalized:
                    entries.append(normalized)
        else:
            for line in _node_lines(td):
                normalized = _normalize_url_fields(line, line)
                if normalized:
                    entries.append(normalized)
    deduped: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for entry in entries:
        key = (entry["host"], entry["path"], entry["href"], entry["raw"])
        deduped.setdefault(key, entry)
    return sorted(
        deduped.values(),
        key=lambda item: (item["host"], item["path"], item["href"], item["raw"]),
    )


def _split_bullet_lines(cell: _HtmlNode) -> List[str]:
    items: List[str] = []
    for line in _node_lines(cell):
        for piece in _BULLET_SPLIT_RE.split(line):
            cleaned = _clean_text(_LINK_ITEM_RE.sub("", piece.strip()))
            if cleaned:
                items.append(cleaned)
    return items


def _unique_preserve(items: Iterable[str]) -> List[str]:
    seen: set = set()
    result: List[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _pick_record(record: Dict[str, str], *names: str) -> str:
    lowered = {_normalize_table_key(key): value for key, value in record.items()}
    for name in names:
        value = lowered.get(_normalize_table_key(name))
        if value:
            return _clean_text(value)
    return ""


def _table_kind(table: _HtmlNode) -> Optional[str]:
    table_id = table.get("id") or ""
    caption = _normalize_table_key(_table_caption(table))
    if table_id.endswith("tblLicenses") or caption in {"licenses", "licences"}:
        return "licences"
    if table_id.endswith("tblGameTypesTable") or caption == "game types":
        return "game_types"
    if table_id.endswith("tblADRS") or caption in {"adrs", "adr"}:
        return "adrs"
    if table_id.endswith("tblSandboxParticipation") or caption == "sandbox participation":
        return "sandbox_participation"
    return None


def parse_mga_verification_page(
    payload: Any,
    *,
    company_guid: str,
    source_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse one MGA Dynamic Seal of Authorisation verification page."""
    guid = _clean_text(company_guid)
    html_text = _decode_html(payload)
    if not html_text.strip():
        raise ValidationError(f"invalid_verification_page:{guid}:empty_payload")
    root = _parse_html(html_text)
    fields = _seal_fields(root)

    name_cell = fields.get("licensee information")
    if name_cell is None:
        raise ValidationError(
            f"invalid_verification_page:{guid}:missing_licensee_information"
        )
    licensee_name = _node_text(name_cell)
    if not licensee_name:
        raise ValidationError(
            f"invalid_verification_page:{guid}:empty_licensee_information"
        )

    licence_status = _node_text(fields["status of licence"]) if "status of licence" in fields else ""
    address = _node_text(fields["address"]) if "address" in fields else ""
    email = _extract_verification_email(fields.get("email address"))
    contact_number = _node_text(fields["contact no."]) if "contact no." in fields else ""
    website_urls = _extract_website_urls(fields.get("website urls"))

    licences: List[Dict[str, Any]] = []
    game_types: List[Dict[str, Any]] = []
    adrs: List[str] = []
    sandbox: List[Dict[str, Any]] = []
    additional_tables: List[Dict[str, Any]] = []
    has_licences_table = False

    resolved_source_url = source_url or _verification_url_for(guid)
    for table in _find_all(root, "table"):
        kind = _table_kind(table)
        if kind is None:
            caption = _table_caption(table)
            table_id = table.get("id") or ""
            if caption and (table_id or caption.lower() not in {"dynamic seal of authorisation"}):
                headers, rows = _table_rows(table)
                additional_tables.append({
                    "caption": caption,
                    "table_id": table_id or None,
                    "headers": headers,
                    "rows": [[_node_text(cell) for cell in row] for row in rows],
                })
            continue
        if kind == "licences":
            has_licences_table = True
            for record in _table_records(table):
                licence_number = _pick_record(record, "Licence Number")
                if not licence_number:
                    raise ValidationError(
                        f"invalid_verification_page:{guid}:empty_identifier:licence_number"
                    )
                licences.append({
                    "licence_number": licence_number,
                    "licence_type": _pick_record(record, "Licence Type"),
                    "class_type": _pick_record(record, "Class Type"),
                    "status": _pick_record(record, "Status"),
                    "source_url": resolved_source_url,
                })
        elif kind == "game_types":
            headers, rows = _table_rows(table)
            for cells in rows:
                values = [_node_text(cell) for cell in cells]
                if not any(values):
                    continue
                record = {
                    headers[index]: values[index] if index < len(values) else ""
                    for index in range(len(headers))
                }
                licence_number = _pick_record(record, "Licence Number")
                game_type = _pick_record(record, "Game Type Approved")
                if not licence_number and not game_type:
                    continue
                provider_cell = cells[2] if len(cells) > 2 else None
                vertical_cell = cells[3] if len(cells) > 3 else None
                providers: List[Dict[str, Any]] = []
                if isinstance(provider_cell, _HtmlNode):
                    for line in _split_bullet_lines(provider_cell):
                        match = _PROVIDER_REF_RE.search(line)
                        if match:
                            provider_name = _clean_text(line[:match.start()])
                            reference = match.group(1).upper()
                        else:
                            provider_name = line
                            reference = None
                        if provider_name or reference:
                            providers.append({
                                "name": provider_name,
                                "reference": reference,
                            })
                verticals: List[str] = []
                if isinstance(vertical_cell, _HtmlNode):
                    verticals = _unique_preserve(_split_bullet_lines(vertical_cell))
                if not verticals:
                    verticals = _unique_preserve(
                        _BULLET_SPLIT_RE.split(_pick_record(record, "Vertical Approved"))
                    )
                    verticals = [item for item in (_clean_text(v) for v in verticals) if item]
                game_types.append({
                    "licence_number": licence_number or None,
                    "game_type": game_type,
                    "service_providers": providers,
                    "verticals": verticals,
                    "source_url": resolved_source_url,
                })
        elif kind == "adrs":
            checked_headers, checked_rows = _table_rows(table)
            for cells in checked_rows:
                for cell in cells:
                    for line in _node_lines(cell):
                        for piece in _BULLET_SPLIT_RE.split(line):
                            cleaned = _clean_text(_LINK_ITEM_RE.sub("", piece.strip()))
                            if cleaned:
                                adrs.append(cleaned)
        elif kind == "sandbox_participation":
            for record in _table_records(table):
                licence_number = _pick_record(record, "Licence Number")
                approval_raw = _pick_record(record, "Approval Date")
                if licence_number or approval_raw:
                    sandbox.append({
                        "licence_number": licence_number or None,
                        "approval_date": _parse_sandbox_date(approval_raw),
                        "approval_date_raw": approval_raw or None,
                        "source_url": resolved_source_url,
                    })

    if not has_licences_table:
        raise ValidationError(f"invalid_verification_page:{guid}:missing_licences_table")
    if not licences:
        raise ValidationError(f"invalid_verification_page:{guid}:empty_licences")

    return {
        "company_guid": guid,
        "licensee_name": licensee_name,
        "address": address,
        "email": email,
        "contact_number": contact_number or None,
        "licence_status": licence_status,
        "licences": licences,
        "game_types": game_types,
        "adrs": _unique_preserve(adrs),
        "website_urls": website_urls,
        "sandbox_participation": sandbox,
        "additional_tables": additional_tables,
        "source_url": resolved_source_url,
    }


_ENFORCEMENT_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})\b")
_MGA_REF_RE = re.compile(
    r"\b(MGA/[A-Za-z0-9]+/\d+/\d+(?:-\d+)?)\b", re.I
)
_RN_REF_RE = re.compile(r"\b(RN/\d+/\d+)\b", re.I)
_REG_REF_RE = re.compile(r"\b(C[-\s]*\d{3,})\b")


def _normalize_registration_reference(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value or "").upper()


def _enforcement_references(text: str) -> Dict[str, List[str]]:
    authorisations = sorted({
        match.group(1).upper() for match in _MGA_REF_RE.finditer(text)
    })
    recognition = sorted({
        match.group(1).upper() for match in _RN_REF_RE.finditer(text)
    })
    registrations = sorted({
        _normalize_registration_reference(match.group(1))
        for match in _REG_REF_RE.finditer(text)
        if _normalize_registration_reference(match.group(1))
    })
    return {
        "referenced_authorisation_numbers": authorisations,
        "referenced_recognition_numbers": recognition,
        "referenced_registration_numbers": registrations,
    }


def parse_mga_enforcement_register(
    payload: Any,
    *,
    source_url: str = MGA_ENFORCEMENT_URL,
) -> Dict[str, Any]:
    """Parse all dated notices from the MGA Enforcement Register page."""
    html_text = _decode_html(payload)
    if not html_text.strip():
        raise ValidationError("invalid_enforcement_register:empty_payload")
    root = _parse_html(html_text)
    if not _find_all(root, "h4") and "enforcement" not in html_text.casefold():
        raise ValidationError("invalid_enforcement_register:missing_content")

    body_nodes: Dict[str, _HtmlNode] = {}
    for node in _iter_nodes(root):
        node_id = node.get("id")
        if node_id.startswith("faq-accordion-body-"):
            body_nodes[node_id] = node

    warnings: List[str] = []
    entries: List[Dict[str, Any]] = []
    current_year: Optional[int] = None
    for node in _iter_nodes(root):
        node_id = node.get("id")
        if node.tag == "h4" and re.fullmatch(r"\d{4}", node_id or ""):
            current_year = int(node_id)
            continue
        if node.tag != "button" or not (node_id or "").startswith("faq-accordion-heading-"):
            continue
        target = (node.get("data-accordion-target") or "").lstrip("#")
        if not target:
            aria_controls = node.get("aria-controls")
            target = aria_controls
        if not target and body_nodes:
            warnings.append(f"unlinked_enforcement_heading:{node_id}")
            continue
        title_node = _find_first(node, "span")
        title = _node_text(title_node if title_node is not None else node)
        if not title:
            raise ValidationError(f"invalid_enforcement_register:empty_title:{target}")
        body_node = body_nodes.get(target)
        if body_node is None:
            raise ValidationError(
                f"invalid_enforcement_register:missing_body:{title[:120]}"
            )
        prose = _find_first(body_node, "div", class_contains="prose") or body_node
        body_text = _node_plain_text(prose)
        if not body_text:
            raise ValidationError(
                f"invalid_enforcement_register:empty_body:{title[:120]}"
            )

        date_text = None
        published_date = None
        date_match = _ENFORCEMENT_DATE_RE.match(title)
        if date_match:
            date_text = date_match.group(0)
            day, month, year = (int(part) for part in date_match.groups())
            try:
                published_date = date(year, month, day).isoformat()
            except ValueError:
                warnings.append(f"invalid_enforcement_date:{title[:120]}")
        else:
            warnings.append(f"missing_enforcement_date:{title[:120]}")
        if published_date and current_year is not None:
            if int(published_date[:4]) != current_year:
                warnings.append(
                    f"enforcement_year_mismatch:{current_year}:{published_date}:{title[:120]}"
                )

        links: List[str] = []
        for anchor in _find_all(prose, "a"):
            href = _clean_text(anchor.get("href"))
            if not href:
                continue
            resolved = urljoin(source_url, href)
            if resolved not in links:
                links.append(resolved)

        references = _enforcement_references(f"{title}\n{body_text}")
        entry_id = hashlib.sha256(
            _canonical_json_bytes({
                "published_date": published_date,
                "title": title,
                "body_text": body_text,
            })
        ).hexdigest()[:16]
        entries.append({
            "entry_id": entry_id,
            "year": current_year,
            "published_date": published_date,
            "date_text": date_text,
            "title": title,
            "body_text": body_text,
            "links": links,
            "source_url": source_url,
            "anchor": target,
            "referenced_authorisation_numbers": references["referenced_authorisation_numbers"],
            "referenced_registration_numbers": references["referenced_registration_numbers"],
            "referenced_recognition_numbers": references["referenced_recognition_numbers"],
            "matched_licensees": [],
        })

    if not entries:
        raise ValidationError("empty_table:enforcement_register")
    entries.sort(
        key=lambda item: (
            item.get("year") or 0,
            item.get("published_date") or "",
            str(item.get("title") or "").casefold(),
            str(item.get("entry_id") or ""),
        ),
        reverse=True,
    )
    return {"entries": entries, "warnings": sorted(set(warnings))}


def parse_mga_source_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Parse a raw MGA fetch bundle into normalized source components.

    The bundle shape is::

        {
          "licensee_register": [raw register card dicts],
          "verification_pages": {company_guid: html_or_bytes},
          "enforcement_register": html_or_bytes,
        }
    """
    if not isinstance(payload, dict):
        raise ValidationError("invalid_payload")
    raw_cards = payload.get("licensee_register")
    if not isinstance(raw_cards, list):
        raise ValidationError("missing_payload:licensee_register")
    list_records = parse_mga_list_records(raw_cards)

    raw_pages = payload.get("verification_pages")
    if not isinstance(raw_pages, dict):
        raise ValidationError("missing_payload:verification_pages")
    normalized_raw_pages: Dict[str, Any] = {}
    for key, value in raw_pages.items():
        guid = _clean_text(key)
        if "://" in guid or "company=" in guid:
            guid = _company_guid_from_url(guid)
        if guid:
            normalized_raw_pages[guid] = value

    guids = sorted({record["company_guid"] for record in list_records})
    verification_pages: Dict[str, Dict[str, Any]] = {}
    for guid in guids:
        if guid not in normalized_raw_pages:
            raise ValidationError(f"missing_verification_page:{guid}")
        if not _decode_html(normalized_raw_pages[guid]).strip():
            raise ValidationError(f"empty_verification_page:{guid}")
        verification_pages[guid] = parse_mga_verification_page(
            normalized_raw_pages[guid], company_guid=guid
        )

    warnings: List[str] = []
    for extra in sorted(set(normalized_raw_pages) - set(guids)):
        warnings.append(f"unreferenced_verification_page:{extra}")

    if "enforcement_register" not in payload:
        raise ValidationError("missing_payload:enforcement_register")
    enforcement = parse_mga_enforcement_register(payload.get("enforcement_register"))
    warnings.extend(enforcement.get("warnings") or [])

    return {
        "licensee_register": list_records,
        "verification_pages": verification_pages,
        "enforcement_entries": enforcement["entries"],
        "warnings": sorted(set(warnings)),
    }


def _canonical_source_bundle(source: Dict[str, Any]) -> Dict[str, Any]:
    pages = source.get("verification_pages") or {}
    return {
        "licensee_register": source.get("licensee_register") or [],
        "verification_pages": {guid: pages[guid] for guid in sorted(pages)},
        "enforcement_entries": source.get("enforcement_entries") or [],
    }


def compute_mga_content_hash(source: Dict[str, Any]) -> Tuple[str, Dict[str, str]]:
    bundle = _canonical_source_bundle(source)
    component_hashes = {
        "licensee_register": _sha256_json(bundle["licensee_register"]),
        "verification_pages": _sha256_json(bundle["verification_pages"]),
        "enforcement_register": _sha256_json(bundle["enforcement_entries"]),
    }
    return _sha256_json(bundle), component_hashes


def build_mga_index(source: Dict[str, Any]) -> Dict[str, Any]:
    list_records: List[Dict[str, Any]] = list(source.get("licensee_register") or [])
    pages: Dict[str, Dict[str, Any]] = dict(source.get("verification_pages") or {})
    enforcement_entries: List[Dict[str, Any]] = [
        dict(item) for item in (source.get("enforcement_entries") or [])
    ]
    warnings: List[str] = list(source.get("warnings") or [])

    authorisations_by_guid: Dict[str, List[Dict[str, Any]]] = {}
    for record in list_records:
        authorisations_by_guid.setdefault(record["company_guid"], []).append(record)

    licensees: List[Dict[str, Any]] = []
    licensee_by_guid: Dict[str, Dict[str, Any]] = {}
    authorisation_map: Dict[str, set] = {}
    licence_map: Dict[str, set] = {}
    registration_map: Dict[str, set] = {}

    for guid in sorted(authorisations_by_guid):
        if guid not in pages:
            raise ValidationError(f"missing_verification_page:{guid}")
        page = pages[guid]
        authorisations = sorted(
            authorisations_by_guid[guid],
            key=lambda item: item["authorisation_number"],
        )
        list_names = {item["company_name"] for item in authorisations if item["company_name"]}
        canonical_name = page["licensee_name"] or (authorisations[0]["company_name"] if authorisations else "")
        if list_names and canonical_name.casefold() not in {name.casefold() for name in list_names}:
            warnings.append(
                f"licensee_name_mismatch:{guid}:{canonical_name}:{'|'.join(sorted(list_names))}"
            )
        list_statuses = {item["status"] for item in authorisations if item["status"]}
        canonical_status = page["licence_status"] or (
            authorisations[0]["status"] if authorisations else ""
        )
        if list_statuses and canonical_status and canonical_status.casefold() not in {
            status.casefold() for status in list_statuses
        }:
            warnings.append(
                f"licensee_status_mismatch:{guid}:{canonical_status}:{'|'.join(sorted(list_statuses))}"
            )
        list_addresses = {item["registered_address"] for item in authorisations if item["registered_address"]}
        list_emails = {item["email"] for item in authorisations if item["email"]}
        list_telephones = {item["telephone"] for item in authorisations if item["telephone"]}
        registration_numbers = sorted({
            item["registration_number"] for item in authorisations if item["registration_number"]
        })
        registration_numbers_normalized = sorted({
            _normalize_registration_reference(item["registration_number"])
            for item in authorisations
            if _normalize_registration_reference(item["registration_number"])
        })

        licences = sorted(
            (dict(item) for item in (page.get("licences") or [])),
            key=lambda item: str(item.get("licence_number") or ""),
        )
        game_types = sorted(
            (dict(item) for item in (page.get("game_types") or [])),
            key=lambda item: (
                str(item.get("licence_number") or ""),
                str(item.get("game_type") or ""),
            ),
        )
        website_urls = [dict(item) for item in (page.get("website_urls") or [])]
        domains = sorted({item["domain"] for item in website_urls if item.get("domain")})

        licensee = {
            "company_guid": guid,
            "company_name": canonical_name,
            "company_name_variants": sorted(
                {value for value in (set(list_names) | {canonical_name}) if value}
            ),
            "registration_numbers": registration_numbers,
            "registration_numbers_normalized": registration_numbers_normalized,
            "verification_url": _verification_url_for(guid),
            "source_url": MGA_REGISTER_URL,
            "status": canonical_status,
            "status_variants": sorted(
                {value for value in (set(list_statuses) | {canonical_status}) if value}
            ),
            "address": page.get("address") or (authorisations[0]["registered_address"] if authorisations else ""),
            "address_variants": sorted(
                {value for value in (set(list_addresses) | {page.get("address") or ""}) if value}
            ),
            "email": page.get("email"),
            "email_variants": sorted(
                {value for value in (set(list_emails) | {page.get("email") or ""}) if value}
            ),
            "telephone": page.get("contact_number"),
            "telephone_variants": sorted(
                {value for value in (set(list_telephones) | {page.get("contact_number") or ""}) if value}
            ),
            "authorisations": authorisations,
            "licences": licences,
            "game_types": game_types,
            "adrs": list(page.get("adrs") or []),
            "website_urls": website_urls,
            "domains": domains,
            "sandbox_participation": list(page.get("sandbox_participation") or []),
            "additional_tables": list(page.get("additional_tables") or []),
            "enforcement_notices": [],
        }
        licensees.append(licensee)
        licensee_by_guid[guid] = licensee
        for auth in authorisations:
            authorisation_map.setdefault(auth["authorisation_number"].upper(), set()).add(guid)
            for registration in licensee["registration_numbers_normalized"]:
                registration_map.setdefault(registration, set()).add(guid)
        for licence in licences:
            number = str(licence.get("licence_number") or "").upper()
            if number:
                licence_map.setdefault(number, set()).add(guid)

    licensees.sort(key=lambda item: (str(item["company_name"]).casefold(), item["company_guid"]))

    for entry in enforcement_entries:
        matches: Dict[str, set] = {}
        for reference in entry.get("referenced_authorisation_numbers") or []:
            ref = str(reference).upper()
            for guid in authorisation_map.get(ref, set()):
                matches.setdefault(guid, set()).add(f"authorisation_number:{ref}")
            for guid in licence_map.get(ref, set()) - authorisation_map.get(ref, set()):
                matches.setdefault(guid, set()).add(f"licence_number:{ref}")
        for reference in entry.get("referenced_registration_numbers") or []:
            ref = _normalize_registration_reference(reference)
            for guid in registration_map.get(ref, set()):
                matches.setdefault(guid, set()).add(f"registration_number:{ref}")
        matched_licensees = []
        for guid in sorted(
            matches,
            key=lambda item: (str(licensee_by_guid[item]["company_name"]).casefold(), item),
        ):
            basis = sorted(matches[guid])
            matched_licensees.append({
                "company_guid": guid,
                "company_name": licensee_by_guid[guid]["company_name"],
                "match_basis": basis,
            })
            licensee_by_guid[guid]["enforcement_notices"].append({
                "entry_id": entry.get("entry_id"),
                "year": entry.get("year"),
                "published_date": entry.get("published_date"),
                "title": entry.get("title"),
                "match_basis": basis,
            })
        entry["matched_licensees"] = matched_licensees

    for licensee in licensees:
        licensee["enforcement_notices"].sort(
            key=lambda item: (
                item.get("published_date") or "",
                str(item.get("title") or "").casefold(),
                str(item.get("entry_id") or ""),
            ),
            reverse=True,
        )

    counts = {
        "authorisations": len(list_records),
        "licensees": len(licensees),
        "licences": sum(len(item["licences"]) for item in licensees),
        "game_type_rows": sum(len(item["game_types"]) for item in licensees),
        "service_provider_links": sum(
            len(game.get("service_providers") or [])
            for item in licensees
            for game in item["game_types"]
        ),
        "adrs": sum(len(item["adrs"]) for item in licensees),
        "domains": sum(len(item["website_urls"]) for item in licensees),
        "unique_domains": len({
            domain for item in licensees for domain in item["domains"]
        }),
        "licensees_with_domains": sum(
            1 for item in licensees if item["website_urls"]
        ),
        "enforcement_entries": len(enforcement_entries),
        "enforcement_years": len({
            item.get("year") for item in enforcement_entries
            if item.get("year") is not None
        }),
        "matched_enforcement_entries": sum(
            1 for item in enforcement_entries if item.get("matched_licensees")
        ),
        "unmatched_enforcement_entries": sum(
            1 for item in enforcement_entries if not item.get("matched_licensees")
        ),
    }
    requested_guids = sorted(authorisations_by_guid)
    years = sorted({
        int(item["year"]) for item in enforcement_entries
        if item.get("year") is not None
    }, reverse=True)
    tables = {
        "licensee_register": {
            "records": len(list_records),
            "unique_licensees": len(authorisations_by_guid),
            "fields": [
                "authorisation_number",
                "company_name",
                "company_guid",
                "registration_number",
                "authorisation_type",
                "status",
                "registered_address",
                "termination_date",
                "telephone",
                "email",
                "seal_url",
            ],
        },
        "verification_pages": {
            "requested": len(requested_guids),
            "fetched": len(pages),
            "unique_licensees": len(pages),
        },
        "enforcement_register": {
            "entries": len(enforcement_entries),
            "years": years,
        },
    }

    return {
        "schema": INDEX_SCHEMA,
        "source_id": "mga",
        "source_name": "Malta Gaming Authority (MGA)",
        "jurisdiction": "Malta",
        "source_url": MGA_REGISTER_URL,
        "register_url": MGA_REGISTER_URL,
        "verification_url_pattern": MGA_VERIFICATION_URL,
        "enforcement_url": MGA_ENFORCEMENT_URL,
        "parser_version": PARSER_VERSION,
        "counts": counts,
        "notes": [
            "Domains are published on each licensee's Dynamic Seal verification page at licensee level; do not assign a domain to a specific licence or product without checking scope.",
            "The verification page is authoritative for exact domains, licences and status; register-card fields are preserved alongside it.",
            "Enforcement matches use explicit registration, authorisation or licence numbers only; unmatched notices may refer to historical or former licensees and do not alter current register status.",
            "Repeated identical snapshots update last_observed_at without duplicating records; warnings are retained for review.",
        ],
        "tables": tables,
        "warnings": sorted(set(warnings)),
        "licensees": licensees,
        "enforcement_entries": enforcement_entries,
    }


def parse_mga_register_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    return build_mga_index(parse_mga_source_payload(payload))


def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    return {key: int(counts.get(key) or 0) for key in _DROP_CHECK_KEYS}


def validate_mga_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    """Validate a parsed MGA index against structural rules and the last snapshot."""
    if not isinstance(index, dict) or not isinstance(index.get("licensees"), list):
        raise ValidationError("invalid_index_shape")
    if not isinstance(index.get("enforcement_entries"), list):
        raise ValidationError("invalid_index_shape:enforcement_entries")
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    for key in ("licensees", "authorisations", "licences", "domains", "enforcement_entries"):
        if int(counts.get(key) or 0) <= 0:
            raise ValidationError(f"empty_index:{key}")
    tables = index.get("tables") if isinstance(index.get("tables"), dict) else {}
    for key in ("licensee_register", "verification_pages", "enforcement_register"):
        if not isinstance(tables.get(key), dict):
            raise ValidationError(f"missing_table_summary:{key}")

    for licensee in index.get("licensees") or []:
        if not str(licensee.get("company_guid") or "").strip():
            raise ValidationError("empty_identifier:licensees:company_guid")
        if not str(licensee.get("company_name") or "").strip():
            raise ValidationError("empty_identifier:licensees:company_name")
        authorisations = licensee.get("authorisations")
        if not isinstance(authorisations, list) or not authorisations:
            raise ValidationError(
                f"empty_identifier:licensees:authorisation:{licensee.get('company_guid')}"
            )
        for auth in authorisations:
            if not str(auth.get("authorisation_number") or "").strip():
                raise ValidationError(
                    f"empty_identifier:authorisations:{licensee.get('company_guid')}"
                )
        for licence in licensee.get("licences") or []:
            if not str(licence.get("licence_number") or "").strip():
                raise ValidationError(
                    f"empty_identifier:licences:{licensee.get('company_guid')}"
                )
    for entry in index.get("enforcement_entries") or []:
        if not str(entry.get("title") or "").strip():
            raise ValidationError("empty_identifier:enforcement:title")
        if not str(entry.get("body_text") or "").strip():
            raise ValidationError("empty_identifier:enforcement:body_text")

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


def _authorisation_map(index: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for licensee in index.get("licensees") or []:
        guid = str(licensee.get("company_guid") or "")
        for auth in licensee.get("authorisations") or []:
            number = str(auth.get("authorisation_number") or "")
            if not number:
                continue
            result[number] = {
                "company_guid": guid,
                "company_name": str(licensee.get("company_name") or ""),
                "status": str(auth.get("status") or ""),
                "type": str(auth.get("authorisation_type") or ""),
            }
    return result


def _licence_map(index: Dict[str, Any]) -> Dict[Tuple[str, str], Dict[str, str]]:
    result: Dict[Tuple[str, str], Dict[str, str]] = {}
    for licensee in index.get("licensees") or []:
        guid = str(licensee.get("company_guid") or "")
        for licence in licensee.get("licences") or []:
            number = str(licence.get("licence_number") or "")
            if not number:
                continue
            result[(guid, number)] = {
                "status": str(licence.get("status") or ""),
                "licence_type": str(licence.get("licence_type") or ""),
                "class_type": str(licence.get("class_type") or ""),
            }
    return result


def _domain_map(index: Dict[str, Any]) -> Dict[Tuple[str, str, str], str]:
    result: Dict[Tuple[str, str, str], str] = {}
    for licensee in index.get("licensees") or []:
        guid = str(licensee.get("company_guid") or "")
        for entry in licensee.get("website_urls") or []:
            host = str(entry.get("host") or entry.get("domain") or "")
            path = str(entry.get("path") or "")
            if not host:
                continue
            result[(guid, host, path)] = str(entry.get("href") or entry.get("raw") or "")
    return result


def _enforcement_delta(
    previous_entries: Sequence[Dict[str, Any]],
    current_entries: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    def summarize(entries: Sequence[Dict[str, Any]]):
        counts: Counter = Counter()
        by_id: Dict[str, Dict[str, Any]] = {}
        for entry in entries:
            entry_id = str(entry.get("entry_id") or "")
            if not entry_id:
                continue
            counts[entry_id] += 1
            by_id.setdefault(entry_id, entry)
        return counts, by_id

    prev_counts, prev_by_id = summarize(previous_entries)
    new_counts, new_by_id = summarize(current_entries)
    added_counter = new_counts - prev_counts
    removed_counter = prev_counts - new_counts

    def expand(counter: Counter, by_id: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for entry_id in counter.elements():
            source = by_id.get(entry_id) or {}
            rows.append({
                "entry_id": entry_id,
                "published_date": source.get("published_date"),
                "title": source.get("title"),
            })
        rows.sort(
            key=lambda item: (
                item.get("published_date") or "",
                str(item.get("title") or "").casefold(),
                item.get("entry_id") or "",
            ),
            reverse=True,
        )
        return rows

    added = expand(added_counter, new_by_id)
    removed = expand(removed_counter, prev_by_id)
    return {
        "added": added,
        "removed": removed,
        "added_count": sum(added_counter.values()),
        "removed_count": sum(removed_counter.values()),
    }


def compute_mga_changes(
    previous: Optional[Dict[str, Any]],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}

    prev_auths = _authorisation_map(previous)
    new_auths = _authorisation_map(current)
    prev_licensees = {
        str(item.get("company_guid") or ""): str(item.get("company_name") or "")
        for item in (previous.get("licensees") or [])
        if item.get("company_guid")
    }
    new_licensees = {
        str(item.get("company_guid") or ""): str(item.get("company_name") or "")
        for item in (current.get("licensees") or [])
        if item.get("company_guid")
    }
    prev_licences = _licence_map(previous)
    new_licences = _licence_map(current)
    prev_domains = _domain_map(previous)
    new_domains = _domain_map(current)

    authorisation_status_changes = []
    for number in sorted(set(prev_auths) & set(new_auths)):
        if prev_auths[number]["status"] != new_auths[number]["status"]:
            authorisation_status_changes.append({
                "authorisation_number": number,
                "company_guid": new_auths[number]["company_guid"],
                "company_name": new_auths[number]["company_name"],
                "from": prev_auths[number]["status"],
                "to": new_auths[number]["status"],
            })

    licence_status_changes = []
    for key in sorted(set(prev_licences) & set(new_licences)):
        if prev_licences[key]["status"] != new_licences[key]["status"]:
            licence_status_changes.append({
                "company_guid": key[0],
                "licence_number": key[1],
                "company_name": new_licensees.get(key[0], ""),
                "from": prev_licences[key]["status"],
                "to": new_licences[key]["status"],
            })

    domains_added = sorted(
        f"{guid}:{host}{path}"
        for (guid, host, path) in (set(new_domains) - set(prev_domains))
    )
    domains_removed = sorted(
        f"{guid}:{host}{path}"
        for (guid, host, path) in (set(prev_domains) - set(new_domains))
    )
    domain_url_changes = []
    for key in sorted(set(prev_domains) & set(new_domains)):
        if prev_domains[key] != new_domains[key]:
            domain_url_changes.append({
                "company_guid": key[0],
                "host": key[1],
                "path": key[2],
                "from": prev_domains[key],
                "to": new_domains[key],
            })
    enforcement_delta = _enforcement_delta(
        previous.get("enforcement_entries") or [],
        current.get("enforcement_entries") or [],
    )
    prev_counts = _counts_for_drop_check(previous)
    new_counts = _counts_for_drop_check(current)
    return {
        "has_previous": True,
        "counts_delta": {
            key: new_counts.get(key, 0) - prev_counts.get(key, 0)
            for key in new_counts
        },
        "authorisations_added": len(set(new_auths) - set(prev_auths)),
        "authorisations_removed": len(set(prev_auths) - set(new_auths)),
        "licensees_added": len(set(new_licensees) - set(prev_licensees)),
        "licensees_removed": len(set(prev_licensees) - set(new_licensees)),
        "licences_added": len(set(new_licences) - set(prev_licences)),
        "licences_removed": len(set(prev_licences) - set(new_licences)),
        "authorisation_status_changes": authorisation_status_changes[:100],
        "authorisation_status_change_count": len(authorisation_status_changes),
        "licence_status_changes": licence_status_changes[:100],
        "licence_status_change_count": len(licence_status_changes),
        "domains_added": domains_added[:100],
        "domains_added_count": len(domains_added),
        "domains_removed": domains_removed[:100],
        "domains_removed_count": len(domains_removed),
        "domain_url_changes": domain_url_changes[:100],
        "domain_url_change_count": len(domain_url_changes),
        "enforcement_entries_added": enforcement_delta["added"][:100],
        "enforcement_entries_added_count": enforcement_delta["added_count"],
        "enforcement_entries_removed": enforcement_delta["removed"][:100],
        "enforcement_entries_removed_count": enforcement_delta["removed_count"],
    }


def render_mga_register_text(index: Dict[str, Any]) -> str:
    """Render the full joined MGA index as a readable text file."""
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    lines: List[str] = [
        "Malta Gaming Authority (MGA) Licensee Register",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Register URL: {index.get('register_url', MGA_REGISTER_URL)}",
        f"Verification URL pattern: {index.get('verification_url_pattern', MGA_VERIFICATION_URL)}",
        f"Enforcement URL: {index.get('enforcement_url', MGA_ENFORCEMENT_URL)}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
        "LICENSEES",
        "",
    ]
    for licensee in index.get("licensees") or []:
        guid = licensee.get("company_guid", "")
        lines.append(
            f"Licensee {guid} | {licensee.get('company_name', '')} | "
            f"Status: {licensee.get('status', '')}"
        )
        lines.append(f"  Verification: {licensee.get('verification_url', '')}")
        registrations = licensee.get("registration_numbers") or []
        if registrations:
            lines.append(f"  Registration numbers: {', '.join(registrations)}")
        if licensee.get("address"):
            lines.append(f"  Address: {licensee.get('address')}")
        if licensee.get("email"):
            lines.append(f"  Email: {licensee.get('email')}")
        if licensee.get("telephone"):
            lines.append(f"  Telephone: {licensee.get('telephone')}")
        for auth in licensee.get("authorisations") or []:
            termination = auth.get("termination_date") or "N/A"
            lines.append(
                f"  Authorisation: {auth.get('authorisation_number', '')} | "
                f"{auth.get('status', '')} | {auth.get('authorisation_type', '')} | "
                f"Reg {auth.get('registration_number', '')} | Termination {termination}"
            )
        for licence in licensee.get("licences") or []:
            lines.append(
                f"  Licence: {licence.get('licence_number', '')} | "
                f"{licence.get('status', '')} | {licence.get('licence_type', '')} | "
                f"{licence.get('class_type', '')}"
            )
        for game in licensee.get("game_types") or []:
            providers = "; ".join(
                f"{provider.get('name', '')}"
                + (f" [{provider.get('reference')}]" if provider.get("reference") else "")
                for provider in (game.get("service_providers") or [])
            )
            verticals = ", ".join(game.get("verticals") or [])
            lines.append(
                f"  Game type: {game.get('licence_number', '')} | "
                f"{game.get('game_type', '')} | Verticals: {verticals}"
                + (f" | Providers: {providers}" if providers else "")
            )
        adrs = licensee.get("adrs") or []
        if adrs:
            lines.append(f"  ADRs: {', '.join(adrs)}")
        for url in licensee.get("website_urls") or []:
            lines.append(
                f"  Website URL: {url.get('raw', '')} "
                f"[href={url.get('href', '')} host={url.get('host', '')} "
                f"domain={url.get('domain', '')} path={url.get('path', '')}]"
            )
        for sandbox in licensee.get("sandbox_participation") or []:
            lines.append(
                f"  Sandbox participation: {sandbox.get('licence_number', '')} | "
                f"{sandbox.get('approval_date') or sandbox.get('approval_date_raw') or ''}"
            )
        for notice in licensee.get("enforcement_notices") or []:
            basis = ", ".join(notice.get("match_basis") or [])
            lines.append(
                f"  Enforcement notice: {notice.get('published_date') or '?'} | "
                f"{notice.get('title', '')}"
                + (f" [match: {basis}]" if basis else "")
            )
        for table in licensee.get("additional_tables") or []:
            lines.append(
                f"  Additional table: {table.get('caption', '')} | "
                + json.dumps(table, ensure_ascii=False, sort_keys=True)
            )
        lines.append("")

    lines.extend(["ENFORCEMENT REGISTER", ""])
    for entry in index.get("enforcement_entries") or []:
        lines.append(
            f"{entry.get('published_date') or entry.get('date_text') or '?'} | "
            f"{entry.get('title', '')}"
        )
        lines.append(f"  Entry ID: {entry.get('entry_id', '')} | Anchor: {entry.get('anchor', '')}")
        references = []
        if entry.get("referenced_authorisation_numbers"):
            references.append(
                "authorisations=" + ",".join(entry["referenced_authorisation_numbers"])
            )
        if entry.get("referenced_registration_numbers"):
            references.append(
                "registrations=" + ",".join(entry["referenced_registration_numbers"])
            )
        if entry.get("referenced_recognition_numbers"):
            references.append(
                "recognition=" + ",".join(entry["referenced_recognition_numbers"])
            )
        if references:
            lines.append("  References: " + "; ".join(references))
        for match in entry.get("matched_licensees") or []:
            lines.append(
                f"  Matched licensee: {match.get('company_name', '')} "
                f"({match.get('company_guid', '')}) [{' ; '.join(match.get('match_basis') or [])}]"
            )
        for line in str(entry.get("body_text") or "").splitlines():
            lines.append(f"  {line}")
        if entry.get("links"):
            lines.append("  Links: " + " , ".join(entry["links"]))
        lines.append("")

    warnings = index.get("warnings") or []
    if warnings:
        lines.append("Warnings: " + "; ".join(str(item) for item in warnings))
    return "\n".join(lines).rstrip() + "\n"


def _is_challenge_page(text: str) -> bool:
    lowered = (text or "").casefold()
    return (
        "<title>just a moment" in lowered
        or "enable javascript and cookies to continue" in lowered
        or ("cf-error-details" in lowered and "cloudflare" in lowered)
    )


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


def _http_get_once(url: str, *, timeout: int) -> Tuple[str, Dict[str, str]]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            headers = {str(key).lower(): str(value) for key, value in response.headers.items()}
            return _decode_html(raw), headers
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = _decode_html(exc.read())
        except Exception:  # noqa: BLE001
            body = ""
        if exc.code == 429:
            retry_after = None
            if exc.headers is not None:
                retry_after = _parse_retry_after(exc.headers.get("Retry-After"))
            raise _RateLimited(retry_after) from exc
        if exc.code in {403, 503} and _is_challenge_page(body):
            raise SourceUnavailable(f"challenge_detected:http_{exc.code}") from exc
        raise _FetchFailed(f"http_{exc.code}") from exc
    except Exception as exc:  # noqa: BLE001
        raise _FetchFailed(type(exc).__name__) from exc


def _fetch_text_with_retries(
    url: str,
    *,
    timeout: int,
    expected_marker: Optional[str] = None,
    max_retries: int = 5,
    label: str = "source",
) -> Tuple[str, Dict[str, str]]:
    for attempt in range(max_retries + 1):
        try:
            text, headers = _http_get_once(url, timeout=timeout)
        except _RateLimited as exc:
            if attempt >= max_retries:
                raise SourceUnavailable(f"rate_limited:{label}") from exc
            wait = exc.retry_after
            if wait is None:
                wait = 30.0 * (2 ** attempt)
            wait = min(max(wait, 1.0), 300.0)
            print(
                f"mga {label}: rate limited, waiting {wait:.0f}s before retry",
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
        if _is_challenge_page(text):
            raise SourceUnavailable(f"challenge_detected:{label}")
        if expected_marker and expected_marker.casefold() not in text.casefold():
            raise SourceUnavailable(f"unexpected_response:{label}")
        return text, headers
    raise SourceUnavailable(f"fetch_failed:{label}")


_LIST_EXTRACT_JS = r"""
() => {
  return Array.from(document.querySelectorAll('mat-expansion-panel')).map((panel) => {
    const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
    const q = (selector) => {
      const el = panel.querySelector(selector);
      return el ? clean(el.textContent) : '';
    };
    const fields = {};
    for (const tr of panel.querySelectorAll('table tr')) {
      const th = tr.querySelector('th');
      const td = tr.querySelector('td');
      if (th && td) {
        const key = clean(th.textContent);
        if (key) fields[key] = clean(td.textContent);
      }
    }
    let link = panel.querySelector('a#companySealLink');
    if (!link) {
      link = Array.from(panel.querySelectorAll('a')).find(
        (anchor) => (anchor.getAttribute('href') || '').includes('verification.aspx')
      );
    }
    return {
      company_name: q('.company_name') || fields['Company Name'] || '',
      registration_number: q('.reg_no') || fields['Reg. No.'] || '',
      authorisation_number: q('.licence_number') || fields['Authorisation Number'] || '',
      authorisation_type: fields['Authorisation type'] || q('.licence_type') || '',
      authorisation_type_short: q('.licence_type') || '',
      status: fields['Status'] || '',
      registered_address: fields['Registered Address'] || '',
      termination_date: fields['Termination Date'] || '',
      telephone: fields['Entity Telephone Number'] || fields['Contact No.'] || '',
      email: fields['General Email Address'] || fields['Email Address'] || '',
      seal_url: link ? link.href : '',
      table_fields: fields
    };
  });
}
"""


def fetch_mga_licensee_register_playwright(
    *,
    timeout: int = 60,
) -> List[Dict[str, Any]]:
    """Render the MGA JS licensee register and extract every authorisation card."""
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise SourceUnavailable("playwright_unavailable") from exc
    timeout_ms = max(15000, int(timeout * 1000))
    records: List[Dict[str, Any]] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                context = browser.new_context()
                page = context.new_page()
                page.goto(MGA_REGISTER_URL, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.get_by_text("View All", exact=False).first.wait_for(
                        state="visible", timeout=timeout_ms
                    )
                except Exception as exc:  # noqa: BLE001
                    content = page.content()
                    if _is_challenge_page(content) or "just a moment" in page.title().casefold():
                        raise SourceUnavailable("challenge_detected:licensee_register") from exc
                    raise SourceUnavailable("mga_register_view_all_missing") from exc
                if _is_challenge_page(page.content()):
                    raise SourceUnavailable("challenge_detected:licensee_register")
                page.get_by_text("View All", exact=False).first.click(timeout=timeout_ms)
                page.wait_for_selector("mat-expansion-panel", timeout=timeout_ms)
                page.wait_for_timeout(800)
                page_count = 0
                while True:
                    page_count += 1
                    if page_count > 200:
                        raise SourceUnavailable("mga_register_pagination_limit_exceeded")
                    page.wait_for_timeout(350)
                    if _is_challenge_page(page.content()):
                        raise SourceUnavailable("challenge_detected:licensee_register")
                    batch = page.evaluate(_LIST_EXTRACT_JS)
                    if not isinstance(batch, list) or not batch:
                        raise SourceUnavailable("mga_register_empty_page")
                    records.extend(batch)
                    next_button = page.locator('button[aria-label="Next page"]')
                    if next_button.count() == 0:
                        break
                    if next_button.first.is_disabled():
                        break
                    first = batch[0] if isinstance(batch[0], dict) else {}
                    before = (
                        f"{first.get('authorisation_number', '')}|"
                        f"{first.get('company_name', '')}"
                    )
                    next_button.first.click(timeout=timeout_ms)
                    try:
                        page.wait_for_function(
                            """(before) => {
                              const panel = document.querySelector('mat-expansion-panel');
                              if (!panel) return false;
                              const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
                              const auth = clean(panel.querySelector('.licence_number')?.textContent);
                              const name = clean(panel.querySelector('.company_name')?.textContent);
                              const key = auth + '|' + name;
                              return Boolean(key) && key !== before;
                            }""",
                            arg=before,
                            timeout=timeout_ms,
                        )
                    except Exception as exc:  # noqa: BLE001
                        page.wait_for_timeout(1200)
                        current = page.evaluate(
                            """() => {
                              const panel = document.querySelector('mat-expansion-panel');
                              if (!panel) return '';
                              const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
                              const auth = clean(panel.querySelector('.licence_number')?.textContent);
                              const name = clean(panel.querySelector('.company_name')?.textContent);
                              return auth + '|' + name;
                            }"""
                        )
                        if current == before:
                            raise SourceUnavailable("mga_register_pagination_stalled") from exc
            finally:
                browser.close()
    except SourceUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SourceUnavailable("mga_register_fetch_failed") from exc
    if not records:
        raise SourceUnavailable("mga_register_empty")
    return records


def fetch_mga_verification_pages(
    guids: Sequence[str],
    *,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    cache_dir: Optional[Path | str] = None,
) -> Dict[str, str]:
    pages: Dict[str, str] = {}
    cache_path = Path(cache_dir) if cache_dir else None
    if cache_path is not None:
        cache_path.mkdir(parents=True, exist_ok=True)
    total = len(guids)
    cache_hits = 0
    live_fetches = 0
    for index, guid in enumerate(guids, 1):
        cached_text: Optional[str] = None
        if cache_path is not None:
            candidate = cache_path / f"{guid}.html"
            if candidate.is_file():
                try:
                    text = candidate.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                if (
                    text.strip()
                    and "dynamic seal" in text.casefold()
                    and not _is_challenge_page(text)
                ):
                    cached_text = text
        if cached_text is not None:
            pages[guid] = cached_text
            cache_hits += 1
        else:
            text, _headers = _fetch_text_with_retries(
                _verification_url_for(guid),
                timeout=timeout,
                expected_marker="Dynamic Seal",
                max_retries=max_retries,
                label=f"verification:{guid}",
            )
            pages[guid] = text
            live_fetches += 1
            if cache_path is not None:
                _atomic_write_text(cache_path / f"{guid}.html", text)
        if index % 25 == 0 or index == total:
            print(
                f"mga verification pages: {index}/{total} "
                f"(cache={cache_hits}, live={live_fetches})",
                file=sys.stderr,
            )
        if cached_text is None and request_delay > 0 and index < total:
            time.sleep(request_delay)
    return pages


def fetch_mga_payload(
    *,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    verification_cache_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Fetch the live MGA licensee register, verification pages and enforcement register."""
    list_cards = fetch_mga_licensee_register_playwright(timeout=timeout)
    guids = sorted({
        guid for guid in (
            _company_guid_from_url(card.get("seal_url")) for card in list_cards
        ) if guid
    })
    if not guids:
        raise SourceUnavailable("mga_register_no_company_guids")
    print(
        f"mga licensee register: {len(list_cards)} authorisation cards, "
        f"{len(guids)} unique licensees",
        file=sys.stderr,
    )
    enforcement_html, enforcement_headers = _fetch_text_with_retries(
        MGA_ENFORCEMENT_URL,
        timeout=timeout,
        expected_marker="Enforcement Register",
        max_retries=max_retries,
        label="enforcement_register",
    )
    pages = fetch_mga_verification_pages(
        guids,
        timeout=timeout,
        request_delay=request_delay,
        max_retries=max_retries,
        cache_dir=verification_cache_dir,
    )
    return {
        "licensee_register": list_cards,
        "verification_pages": pages,
        "enforcement_register": enforcement_html,
        "fetch_meta": {
            "enforcement_headers": enforcement_headers,
        },
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(text, encoding="utf-8")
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
    cards = raw_payload.get("licensee_register")
    if isinstance(cards, list):
        _atomic_write_json(raw_dir / "licensee_register.json", cards)
    if "enforcement_register" in raw_payload:
        enforcement = raw_payload.get("enforcement_register")
        if isinstance(enforcement, (bytes, bytearray)):
            (raw_dir / "enforcement_register.html").write_text(
                bytes(enforcement).decode("utf-8", errors="replace"), encoding="utf-8"
            )
        elif enforcement is not None:
            _atomic_write_text(
                raw_dir / "enforcement_register.html",
                _decode_html(enforcement),
            )
    raw_pages = raw_payload.get("verification_pages")
    if isinstance(raw_pages, dict):
        pages_dir = raw_dir / "verification_pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        for key, value in sorted(raw_pages.items(), key=lambda pair: str(pair[0])):
            guid = _clean_text(key)
            if "://" in guid or "company=" in guid:
                guid = _company_guid_from_url(guid)
            if not guid:
                continue
            _atomic_write_text(pages_dir / f"{guid}.html", _decode_html(value))


def refresh_mga_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = MGA_REGISTER_URL,
    payload: Optional[Dict[str, Any]] = None,
    fetcher: Optional[Callable[[], Any]] = None,
    timeout: int = 60,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    max_retries: int = 5,
    verification_cache_dir: Optional[Path | str] = None,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a full MGA register snapshot.

    The previous published snapshot and ``latest.json`` remain unchanged when a
    fetch, parse, or validation step fails.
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
            raw_payload = fetch_mga_payload(
                timeout=timeout,
                request_delay=request_delay,
                max_retries=max_retries,
                verification_cache_dir=verification_cache_dir,
            )
        if not isinstance(raw_payload, dict):
            raise SourceUnavailable("empty_registry_payload")
    except Exception as exc:
        run_id = timestamp + "-fetch-failed"
        reason = str(exc) or type(exc).__name__
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": "mga",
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
        source = parse_mga_source_payload(raw_payload)
    except Exception as exc:
        run_id = timestamp + "-parse-failed"
        reason = str(exc) or type(exc).__name__
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": "mga",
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

    content_hash, component_hashes = compute_mga_content_hash(source)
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
        updated["observation_count"] = int(previous_manifest.get("observation_count") or 1) + 1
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
        index = build_mga_index(source)
        validation_warnings = validate_mga_register(
            index, previous_index, max_drop_ratio=max_drop_ratio
        )
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": "mga",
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
    changes = compute_mga_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/mga_register.json"
    txt_rel = f"{snapshot_ref}/mga_register.txt"
    manifest_rel = f"{snapshot_ref}/manifest.json"
    raw_rel = f"{snapshot_ref}/raw" if keep_raw else None

    if changes.get("has_previous"):
        first_published_at = (
            (previous_manifest or {}).get("first_published_at") or retrieved_at
        )
    else:
        first_published_at = retrieved_at
    manifest: Dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "source_id": "mga",
        "source_name": "Malta Gaming Authority (MGA)",
        "jurisdiction": "Malta",
        "source_url": source_url,
        "register_url": MGA_REGISTER_URL,
        "verification_url_pattern": MGA_VERIFICATION_URL,
        "enforcement_url": MGA_ENFORCEMENT_URL,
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
        _atomic_write_json(staging_dir / "mga_register.json", index)
        _atomic_write_text(staging_dir / "mga_register.txt", render_mga_register_text(index))
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            _write_raw_artifacts(staging_dir, raw_payload)
        # Verify staged artifacts parse back before publishing.
        staged_index = _load_json(staging_dir / "mga_register.json")
        if (
            not staged_index
            or len(staged_index.get("licensees") or []) != len(index.get("licensees") or [])
            or len(staged_index.get("enforcement_entries") or [])
            != len(index.get("enforcement_entries") or [])
        ):
            raise ValidationError("staged_artifact_verification_failed")
        staged_text = (staging_dir / "mga_register.txt").read_text(encoding="utf-8")
        if not staged_text.strip():
            raise ValidationError("staged_artifact_verification_failed:text")
        shutil.move(str(staging_dir), str(snapshot_dir))
        _atomic_write_json(latest_path, manifest)
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": "mga",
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
            "Scrape the full MGA licensee register, verification pages and "
            "enforcement register into a local dated snapshot."
        )
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/mga)",
    )
    parser.add_argument("--source-url", default=MGA_REGISTER_URL, help="Official register URL")
    parser.add_argument(
        "--payload-path",
        default=None,
        help="Use a saved JSON payload (licensee_register, verification_pages, enforcement_register) instead of live fetching",
    )
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument(
        "--request-delay",
        type=float,
        default=DEFAULT_REQUEST_DELAY,
        help="Delay in seconds between sequential verification-page requests",
    )
    parser.add_argument("--max-retries", type=int, default=5)
    parser.add_argument(
        "--verification-cache",
        default=None,
        help="Optional directory for resumable raw verification HTML cache (reuses cached pages blindly; omit for fresh reads)",
    )
    parser.add_argument(
        "--max-drop-ratio",
        type=float,
        default=DEFAULT_MAX_DROP_RATIO,
        help="Fail if a key count drops by more than this ratio vs the previous snapshot",
    )
    parser.add_argument(
        "--keep-raw",
        action="store_true",
        help="Store raw register cards, enforcement HTML and verification pages inside the snapshot",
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
            payload = json.loads(Path(args.payload_path).read_text(encoding="utf-8"))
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
        summary = refresh_mga_register(
            output_root=Path(args.output_root),
            source_url=args.source_url,
            payload=payload,
            timeout=args.timeout,
            request_delay=args.request_delay,
            max_retries=args.max_retries,
            verification_cache_dir=(
                Path(args.verification_cache) if args.verification_cache else None
            ),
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
