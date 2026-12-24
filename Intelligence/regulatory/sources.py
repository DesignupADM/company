"""Official regulatory register adapters.

Each adapter fetches a public official register and maps matching rows to the
normalized licence record shape in ``base.py``. Adapters are intentionally
offline-testable through pure parsing helpers; the network layer is isolated in
``_fetch`` so tests and fixtures never need live access.
"""
from __future__ import annotations

import csv
import html as html_lib
import io
import json
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import zipfile
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urljoin

from .base import (
    adapter_result,
    domain_matches,
    make_license_record,
    names_match,
    normalize_domain,
)

USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"


class SourceUnavailable(RuntimeError):
    """Raised when a source cannot be fetched or parsed."""


def _fetch(url: str, timeout: int = 60, headers: Optional[Dict[str, str]] = None) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        **(headers or {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.read()
    except Exception as exc:  # noqa: BLE001 - map to fixed reason upstream
        raise SourceUnavailable("fetch_failed") from exc


def _date_only(value: Any) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    return match.group(1) if match else text[:40]


# ---------------------------------------------------------------------------
# UK Gambling Commission (UKGC): official ZIP of daily CSV datasets
# ---------------------------------------------------------------------------

UKGC_ZIP_URL = "https://www.gamblingcommission.gov.uk/downloads/business-licence-data.zip"
UKGC_REGISTER_URL = "https://www.gamblingcommission.gov.uk/public-register/businesses/download"


def parse_ukgc_zip(
    payload: bytes,
    *,
    domain: str,
    company_names: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    """Parse the official UKGC business-licence-data.zip into records."""
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise SourceUnavailable("empty_registry_payload")
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except Exception as exc:  # noqa: BLE001
        raise SourceUnavailable("invalid_registry_zip") from exc

    tables: Dict[str, List[Dict[str, str]]] = {}
    for name in archive.namelist():
        if not name.lower().endswith(".csv"):
            continue
        try:
            text = archive.read(name).decode("utf-8-sig", errors="replace")
        except Exception:  # noqa: BLE001
            continue
        key = name.rsplit("/", 1)[-1].casefold()
        tables[key] = list(csv.DictReader(io.StringIO(text)))

    def find_table(fragment: str) -> List[Dict[str, str]]:
        for key, rows in tables.items():
            if fragment in key:
                return rows
        return []

    businesses = find_table("businesses")
    licences = find_table("licences")
    domains = find_table("domain-names")
    trading = find_table("trading-names")
    if not businesses or not licences:
        raise SourceUnavailable("registry_datasets_missing")

    business_by_account = {
        str(row.get("Account Number") or "").strip(): str(row.get("Licence Account Name") or "").strip()
        for row in businesses
        if row.get("Account Number")
    }
    domains_by_account: Dict[str, List[str]] = {}
    for row in domains:
        account = str(row.get("Account Number") or "").strip()
        value = normalize_domain(row.get("Domain Name"))
        if account and value:
            domains_by_account.setdefault(account, []).append(value)
    trading_by_account: Dict[str, List[str]] = {}
    for row in trading:
        account = str(row.get("Account Number") or "").strip()
        value = str(row.get("Trading Name") or "").strip()
        if account and value:
            trading_by_account.setdefault(account, []).append(value)

    matched_accounts = set()
    match_basis: Dict[str, str] = {}
    for account, rows_domains in domains_by_account.items():
        if domain_matches(rows_domains, domain):
            matched_accounts.add(account)
            match_basis[account] = "domain"
    target_names = [name for name in company_names if name]
    for account, account_name in business_by_account.items():
        if account in matched_accounts:
            continue
        candidate_names = [account_name] + trading_by_account.get(account, [])
        if names_match(candidate_names, target_names):
            matched_accounts.add(account)
            match_basis[account] = "company_name"

    records: List[Dict[str, Any]] = []
    for row in licences:
        account = str(row.get("Account Number") or "").strip()
        if account not in matched_accounts:
            continue
        source_url = f"https://gamblingcommission.gov.uk/public-register/business/detail/{account}"
        records.append(make_license_record(
            source_id="ukgc",
            source_name="Gambling Commission (UKGC)",
            jurisdiction="United Kingdom (Great Britain)",
            holder_name=business_by_account.get(account, ""),
            license_number=str(row.get("Licence Number") or "").strip() or None,
            license_type=str(row.get("Type") or "").strip(),
            activities=[str(row.get("Activity") or "").strip()] if row.get("Activity") else [],
            status=str(row.get("Status") or "").strip(),
            domains=domains_by_account.get(account, []),
            brand_names=trading_by_account.get(account, []),
            issue_date=_date_only(row.get("Start Date")),
            expiry_date=_date_only(row.get("End Date")),
            source_url=source_url,
            entity_match_basis=match_basis.get(account, "unmatched"),
            metadata={"account_number": account},
        ))
    return records


class UKGCAdapter:
    source_id = "ukgc"
    source_name = "Gambling Commission (UKGC)"
    jurisdiction = "United Kingdom (Great Britain)"
    source_url = UKGC_ZIP_URL
    register_url = UKGC_REGISTER_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        payload: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        try:
            data = payload if payload is not None else _fetch(self.source_url, timeout=timeout)
            records = parse_ukgc_zip(data, domain=domain, company_names=company_names)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.register_url,
                status="completed" if records else "no_match",
                records=records,
            )
        except SourceUnavailable as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.register_url,
                status="unavailable",
                reason=str(exc),
            )


# ---------------------------------------------------------------------------
# Anjouan Gaming Authority: public register JSON embedded in official page
# ---------------------------------------------------------------------------

ANJOUAN_URL = "https://anjouangaming.com/public-register/license-register/"
_ANJOUAN_DATA_RE = re.compile(
    r'<script[^>]*id=["\']ag-licence-data["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)


def parse_anjouan_html(html: str) -> List[Dict[str, Any]]:
    if not isinstance(html, str) or not html.strip():
        raise SourceUnavailable("empty_registry_payload")
    match = _ANJOUAN_DATA_RE.search(html)
    if not match:
        # Allow attribute order variation (id present after other attributes).
        for candidate in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html, re.I | re.S):
            if "ag-licence-data" in candidate.group(1):
                match = candidate
                break
    if not match:
        raise SourceUnavailable("registry_data_missing")
    raw_json = match.group(match.lastindex or 1)
    try:
        data = json.loads(raw_json)
    except Exception as exc:  # noqa: BLE001
        raise SourceUnavailable("registry_json_invalid") from exc
    if not isinstance(data, list):
        raise SourceUnavailable("registry_shape_invalid")
    return [row for row in data if isinstance(row, dict)]


class AnjouanAdapter:
    source_id = "anjouan"
    source_name = "Anjouan Gaming Authority"
    jurisdiction = "Anjouan, Union of the Comoros"
    source_url = ANJOUAN_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            text = html if html is not None else _fetch(self.source_url, timeout=timeout).decode("utf-8", errors="ignore")
            rows = parse_anjouan_html(text)
            records: List[Dict[str, Any]] = []
            for row in rows:
                domains = [
                    item.strip()
                    for item in str(row.get("domains") or "").split(",")
                    if item.strip()
                ]
                holder_name = str(row.get("company") or "").strip()
                domain_match = domain_matches(domains, domain)
                name_match = names_match([holder_name], company_names)
                if not (domain_match or name_match):
                    continue
                records.append(make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=holder_name,
                    license_number=str(row.get("number") or "").strip() or None,
                    license_type=f"{str(row.get('type') or '').upper()} Internet Gaming Licence".strip(),
                    status=str(row.get("status") or "").strip(),
                    domains=domains,
                    issue_date=_date_only(row.get("issued")),
                    expiry_date=_date_only(row.get("expiry")),
                    source_url=self.source_url,
                    entity_match_basis="domain" if domain_match else "company_name",
                    metadata={"raw_type": row.get("type")},
                ))
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
            )
        except SourceUnavailable as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


# ---------------------------------------------------------------------------
# Estonian Tax and Customs Board (EMTA): official HTML operator list
# ---------------------------------------------------------------------------

EMTA_URL = (
    "https://emta.ee/en/business-client/registration-business/"
    "gambling-operators/list-legal-gambling-operators"
)


class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: List[Dict[str, Any]] = []
        self.current_title: str = ""
        self._title_parts: List[str] = []
        self._in_title = False
        self._table: Optional[Dict[str, Any]] = None
        self._row: Optional[List[Dict[str, Any]]] = None
        self._cell: Optional[Dict[str, Any]] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str]]) -> None:
        attr = {str(name).lower(): str(value or "") for name, value in attrs}
        if tag == "a" and "data-anchor-id" in attr:
            self._in_title = True
            self._title_parts = []
        elif tag == "table":
            self._table = {"title": self.current_title, "rows": []}
            self.tables.append(self._table)
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            try:
                colspan = max(1, int(attr.get("colspan", "1") or 1))
            except ValueError:
                colspan = 1
            try:
                rowspan = max(1, int(attr.get("rowspan", "1") or 1))
            except ValueError:
                rowspan = 1
            self._cell = {
                "text": [],
                "hrefs": [],
                "colspan": min(colspan, 10),
                "rowspan": min(rowspan, 50),
                "header": tag == "th",
            }
        elif tag == "br" and self._cell is not None:
            self._cell["text"].append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_title:
            self.current_title = " ".join("".join(self._title_parts).split())
            self._in_title = False
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._cell["text"] = re.sub(r"\s+", " ", "".join(self._cell["text"])).strip()
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            self._table["rows"].append(self._row)
            self._row = None
        elif tag == "table":
            self._table = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        if self._cell is not None:
            self._cell["text"].append(data)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, str]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag in ("br", "img"):
            self.handle_endtag(tag)


class _LinkAwareTableParser(_TableParser):
    """Table parser that also records anchor hrefs inside cells."""

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str]]) -> None:
        normalized = [(str(name).lower(), str(value or "")) for name, value in attrs]
        attr = dict(normalized)
        super().handle_starttag(tag, normalized)
        if tag == "a" and self._cell is not None:
            href = attr.get("href", "").strip()
            if href:
                self._cell["hrefs"].append(html_lib.unescape(href))


def _expand_table_rows(rows: List[List[Dict[str, Any]]]) -> List[List[Dict[str, Any]]]:
    """Expand rowspan/colspan into a rectangular grid of cell dicts."""
    grid: List[List[Optional[Dict[str, Any]]]] = []
    active: Dict[int, Tuple[int, Dict[str, Any]]] = {}
    for row in rows:
        out_row: List[Optional[Dict[str, Any]]] = []
        col = 0
        pending_cells = list(row)
        # Fill cells left-to-right while respecting active rowspans.
        while pending_cells or any(c >= col for c in active):
            if col in active:
                remaining, cell = active[col]
                while len(out_row) <= col:
                    out_row.append(None)
                out_row[col] = cell
                if remaining <= 1:
                    del active[col]
                else:
                    active[col] = (remaining - 1, cell)
                col += 1
                continue
            if not pending_cells:
                # find next active column, if any
                next_cols = [c for c in active if c >= col]
                if not next_cols:
                    break
                while len(out_row) < min(next_cols):
                    out_row.append(None)
                col = min(next_cols)
                continue
            cell = pending_cells.pop(0)
            first_col = col
            for offset in range(cell.get("colspan", 1)):
                target_col = first_col + offset
                while len(out_row) <= target_col:
                    out_row.append(None)
                out_row[target_col] = cell
                if cell.get("rowspan", 1) > 1:
                    active[target_col] = (cell["rowspan"] - 1, cell)
            col = first_col + cell.get("colspan", 1)
        grid.append(out_row)
    # Pad rows to same width.
    width = max((len(row) for row in grid), default=0)
    return [row + [None] * (width - len(row)) for row in grid]


def parse_emta_html(html: str) -> List[Dict[str, Any]]:
    if not isinstance(html, str) or not html.strip():
        raise SourceUnavailable("empty_registry_payload")
    parser = _LinkAwareTableParser()
    parser.feed(html)
    parser.close()
    groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for table in parser.tables:
        if not table["rows"]:
            continue
        grid = _expand_table_rows(table["rows"])
        header_index = None
        header_map: Dict[str, int] = {}
        for index, row in enumerate(grid[:4]):
            labels = [str((cell or {}).get("text") or "").casefold() for cell in row]
            if any("gambling operator" in label or label.strip() == "operator" for label in labels) and any(
                "website" in label for label in labels
            ):
                header_index = index
                for col, label in enumerate(labels):
                    if "gambling operator" in label or label.strip() == "operator":
                        header_map.setdefault("operator", col)
                    elif "brand" in label:
                        header_map.setdefault("brand", col)
                    elif "website" in label:
                        header_map.setdefault("website", col)
                    elif "licence" in label or "license" in label:
                        header_map.setdefault("licence", col)
                break
        if header_index is None or "operator" not in header_map or "website" not in header_map:
            continue
        title = table.get("title") or "Gambling operator listing"
        last_operator = ""
        for row in grid[header_index + 1:]:
            op_cell = row[header_map["operator"]] if header_map["operator"] < len(row) else None
            website_cell = row[header_map["website"]] if header_map["website"] < len(row) else None
            operator = str((op_cell or {}).get("text") or "").strip() or last_operator
            if not operator:
                continue
            last_operator = operator
            brand_cell = row[header_map["brand"]] if "brand" in header_map and header_map["brand"] < len(row) else None
            brand = str((brand_cell or {}).get("text") or "").strip()
            websites_text = str((website_cell or {}).get("text") or "")
            hrefs = list((website_cell or {}).get("hrefs") or [])
            domains = []
            for href in hrefs:
                host = normalize_domain(href)
                if host:
                    domains.append(host)
            for token in re.findall(r"(?:www\.)?[a-z0-9-]+(?:\.[a-z]{2,})+(?:/\S*)?", websites_text, re.I):
                host = normalize_domain(token)
                if host and host not in domains:
                    domains.append(host)
            mtr_url = None
            licence_cell = row[header_map["licence"]] if "licence" in header_map and header_map["licence"] < len(row) else None
            for href in (licence_cell or {}).get("hrefs") or []:
                if "mtr.ttja.ee" in href:
                    mtr_url = href
                    break
            if not domains and not brand:
                continue
            key = (title, operator)
            group = groups.setdefault(key, {
                "activity": title,
                "holder_name": operator,
                "brands": set(),
                "domains": set(),
                "mtr_url": None,
            })
            if brand:
                group["brands"].add(brand)
            group["domains"].update(item for item in domains if item)
            if mtr_url and not group["mtr_url"]:
                group["mtr_url"] = mtr_url
    return [
        {
            "activity": group["activity"],
            "holder_name": group["holder_name"],
            "brand_names": sorted(group["brands"]),
            "domains": sorted(group["domains"]),
            "mtr_url": group["mtr_url"],
        }
        for group in groups.values()
    ]


class EstoniaAdapter:
    source_id = "estonia_emta"
    source_name = "Estonian Tax and Customs Board (EMTA)"
    jurisdiction = "Estonia"
    source_url = EMTA_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            text = html if html is not None else _fetch(self.source_url, timeout=timeout).decode("utf-8", errors="ignore")
            rows = parse_emta_html(text)
            records: List[Dict[str, Any]] = []
            for row in rows:
                domain_match = domain_matches(row["domains"], domain)
                name_match = names_match(
                    [row["holder_name"]] + row["brand_names"], company_names
                )
                if not (domain_match or name_match):
                    continue
                records.append(make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=row["holder_name"],
                    license_number=None,
                    license_type=f"Gambling operator listing: {row['activity']}",
                    activities=[row["activity"]],
                    status="Listed in official register",
                    domains=row["domains"],
                    brand_names=row["brand_names"],
                    source_url=self.source_url,
                    entity_match_basis="domain" if domain_match else "company_name",
                    metadata={"mtr_url": row.get("mtr_url")},
                ))
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=["licence_numbers_live_in_mtr_not_page"] if records else [],
            )
        except SourceUnavailable as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


# ---------------------------------------------------------------------------
# Curaçao Gaming Authority: official PDF registry
# ---------------------------------------------------------------------------

CGA_REGISTER_URL = "https://www.cga.cw/en/133i348441001"


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(pdf_bytes))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception:  # noqa: BLE001
        pass
    try:
        from pdfminer.high_level import extract_text  # type: ignore

        return extract_text(io.BytesIO(pdf_bytes))
    except Exception:  # noqa: BLE001
        pass
    if shutil.which("pdftotext"):
        with tempfile.NamedTemporaryFile(suffix=".pdf") as handle:
            handle.write(pdf_bytes)
            handle.flush()
            result = subprocess.run(
                ["pdftotext", "-layout", handle.name, "-"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if result.returncode == 0 and result.stdout:
                return result.stdout
    raise SourceUnavailable("pdf_parser_unavailable")


def parse_curacao_text(text: str) -> List[Dict[str, Any]]:
    """Parse line-oriented CGA registry text into rows.

    Used with PDF text extraction or fixture text. Lines are expected to
    contain a Curaçao licence number (``OGL/...`` or ``CGA/...``).
    """
    rows: List[Dict[str, Any]] = []
    for line in (text or "").splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if not line:
            continue
        license_match = re.search(r"\b((?:OGL|CGA)/[0-9A-Za-z/.-]+)\b", line, re.I)
        if not license_match:
            continue
        license_number = license_match.group(1)
        before = line[: license_match.start()].strip(" |")
        after = line[license_match.end():].strip(" |")
        parts_before = [p.strip() for p in re.split(r"\s*\|\s*", before) if p.strip()]
        parts_after = [p.strip() for p in re.split(r"\s*\|\s*", after) if p.strip()]
        if parts_before and re.fullmatch(r"\d+", parts_before[0]):
            parts_before = parts_before[1:]
        holder = parts_before[-1] if parts_before else ""
        if not holder:
            continue
        license_type = next((p for p in parts_after if p.upper() in {"B2C", "B2B"}), "")
        status = " / ".join(
            p for p in parts_after
            if p.upper() not in {"B2C", "B2B"}
            and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", p)
        )
        dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", after)
        rows.append({
            "holder_name": holder,
            "license_number": license_number.upper(),
            "license_type": license_type,
            "status": status,
            "issue_date": dates[0] if dates else None,
            "expiry_date": dates[1] if len(dates) > 1 else None,
        })
    return rows


class CuracaoAdapter:
    source_id = "curacao_cga"
    source_name = "Curaçao Gaming Authority (CGA)"
    jurisdiction = "Curaçao"
    source_url = CGA_REGISTER_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        pdf_bytes: Optional[bytes] = None,
        rows: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        try:
            parsed_rows = list(rows or [])
            warnings: List[str] = []
            if not parsed_rows:
                page = html if html is not None else _fetch(self.source_url, timeout=timeout).decode("utf-8", errors="ignore")
                pdf_match = re.search(
                    r"https?://[^\"'\s]+ogl_registry[^\"'\s]*\.pdf", page, re.I
                )
                if not pdf_match:
                    raise SourceUnavailable("registry_pdf_link_missing")
                pdf_url = html_lib.unescape(pdf_match.group(0))
                data = pdf_bytes if pdf_bytes is not None else _fetch(pdf_url, timeout=timeout)
                parsed_rows = parse_curacao_text(_extract_pdf_text(data))
                warnings.append("pdf_text_extraction_heuristic")
            records: List[Dict[str, Any]] = []
            for row in parsed_rows:
                holder = str(row.get("holder_name") or "").strip()
                name_match = names_match([holder], company_names)
                # CGA PDF rows do not reliably include domains; match by holder name.
                if not name_match:
                    continue
                records.append(make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=holder,
                    license_number=row.get("license_number"),
                    license_type=str(row.get("license_type") or ""),
                    status=str(row.get("status") or ""),
                    domains=row.get("domains") or [],
                    issue_date=row.get("issue_date"),
                    expiry_date=row.get("expiry_date"),
                    source_url=row.get("source_url") or self.source_url,
                    entity_match_basis="company_name",
                    metadata={"match_note": "no_domain_column_in_pdf_registry"},
                ))
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except SourceUnavailable as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


# ---------------------------------------------------------------------------
# Malta Gaming Authority (MGA): JS register; Playwright optional
# ---------------------------------------------------------------------------

MGA_REGISTER_URL = "https://mgalicenseeregister.mga.org.mt/"


def parse_mga_rows(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize raw MGA result-card rows (from browser extraction/fixtures)."""
    normalized: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        holder = str(
            row.get("company_name") or row.get("company")
            or row.get("holder_name") or ""
        ).strip()
        auth = str(row.get("authorisation_number") or row.get("authorisation") or "").strip()
        if not holder and not auth:
            continue
        normalized.append({
            "holder_name": holder,
            "registration_number": str(row.get("registration_number") or "").strip() or None,
            "license_number": auth or None,
            "license_type": str(row.get("authorisation_type") or row.get("type") or "").strip(),
            "status": str(row.get("status") or row.get("authorisation_status") or "Listed in register").strip(),
            "domains": list(row.get("domains") or []),
            "brand_names": list(row.get("brand_names") or []),
            "search_query": str(row.get("search_query") or "").strip() or None,
        })
    return normalized


def _mga_playwright_rows(company_name: str, timeout_ms: int = 30000) -> List[Dict[str, Any]]:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise SourceUnavailable("playwright_unavailable") from exc
    rows: List[Dict[str, Any]] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page()
            page.goto(MGA_REGISTER_URL, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(3500)
            inputs = page.locator("input")
            if inputs.count() == 0:
                browser.close()
                raise SourceUnavailable("mga_search_input_missing")
            search_term = company_name[:60]
            inputs.first.click()
            inputs.first.type(search_term, delay=40)
            page.wait_for_timeout(1200)
            selected = False
            try:
                suggestion = page.get_by_text(company_name, exact=True).last
                if suggestion.count() > 0:
                    suggestion.click(timeout=5000)
                    page.wait_for_timeout(400)
                    selected = True
            except Exception:  # noqa: BLE001
                selected = False
            if not selected:
                # Do not run an unfiltered "all licensees" search: it would
                # contaminate results with unrelated register entries.
                browser.close()
                return []
            try:
                page.get_by_text("Search →", exact=False).first.click(timeout=8000)
            except Exception:  # noqa: BLE001
                page.keyboard.press("Enter")
            page.wait_for_timeout(3000)
            text = page.inner_text("body")
            browser.close()
    except SourceUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SourceUnavailable("mga_browser_extraction_failed") from exc
    results_start = text.rfind("← Back to Search")
    if results_start >= 0:
        text = text[results_start + len("← Back to Search"):]
    # Result cards appear as repeated label/value pairs in body text.
    pattern = re.compile(
        r"Company Name\s+(.+?)\s+Registration Number\s+(.+?)\s+"
        r"Authorisation Number\s+(.+?)\s+Authorisation type\s+(.+?)(?=\s+Company Name|$)",
        re.S,
    )
    for match in pattern.finditer(text):
        holder = " ".join(match.group(1).split())
        if len(holder) > 180 or "Company Name" in holder:
            continue
        rows.append({
            "company_name": holder,
            "registration_number": " ".join(match.group(2).split()),
            "authorisation_number": " ".join(match.group(3).split()),
            "authorisation_type": " ".join(match.group(4).split()),
            "search_query": company_name,
        })
    return rows


class MGAAdapter:
    source_id = "mga"
    source_name = "Malta Gaming Authority (MGA)"
    jurisdiction = "Malta"
    source_url = MGA_REGISTER_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 90,
        rows: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        try:
            raw_rows: List[Dict[str, Any]] = []
            warnings: List[str] = []
            if rows is not None:
                raw_rows = list(rows)
            else:
                names = [name for name in company_names if name]
                if not names:
                    return adapter_result(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        source_url=self.source_url,
                        status="skipped",
                        reason="no_company_name_for_js_register",
                    )
                for name in names[:5]:
                    raw_rows.extend(_mga_playwright_rows(name, timeout_ms=max(10000, int(timeout * 1000))))
                warnings.append("browser_rendered_register_search")
            normalized = parse_mga_rows(raw_rows)
            records_by_key: Dict[Tuple[Any, str], Dict[str, Any]] = {}
            basis_priority = {"domain": 3, "company_name": 2, "register_search_result": 1}
            for row in normalized:
                name_match = names_match([row["holder_name"]], company_names)
                domain_match = domain_matches(row.get("domains") or [], domain)
                search_match = bool(row.get("search_query")) and any(
                    names_match([row["search_query"]], [name]) for name in company_names
                )
                if not (name_match or domain_match or search_match):
                    continue
                basis = "domain" if domain_match else ("company_name" if name_match else "register_search_result")
                record_key = (row.get("license_number"), row["holder_name"])
                if record_key in records_by_key:
                    existing_basis = records_by_key[record_key].get("entity_match_basis", "unmatched")
                    if basis_priority.get(basis, 0) <= basis_priority.get(existing_basis, 0):
                        continue
                records_by_key[record_key] = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=row["holder_name"],
                    license_number=row.get("license_number"),
                    license_type=row.get("license_type") or "",
                    status=row.get("status") or "",
                    domains=row.get("domains") or [],
                    brand_names=row.get("brand_names") or [],
                    source_url=self.source_url,
                    entity_match_basis=basis,
                    metadata={"registration_number": row.get("registration_number")},
                )
            records = list(records_by_key.values())
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except SourceUnavailable as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


def get_adapters() -> List[Any]:
    """Return the default regulatory adapter set (official sources first)."""
    return [
        UKGCAdapter(),
        MGAAdapter(),
        CuracaoAdapter(),
        AnjouanAdapter(),
        EstoniaAdapter(),
    ]
