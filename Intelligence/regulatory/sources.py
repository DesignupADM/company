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
import unicodedata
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
        if str(row.get("Status") or "").strip().casefold() != "active":
            continue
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
ANJOUAN_SUSPENDED_URL = "https://anjouangaming.com/enforcement/suspended-licences/"
ANJOUAN_REVOKED_URL = "https://anjouangaming.com/enforcement/revoked-licences/"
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


def _anjouan_licence_type_label(value: Any) -> str:
    text = str(value or "").strip()
    return f"{text.upper()} Internet Gaming Licence".strip()


class AnjouanAdapter:
    source_id = "anjouan"
    source_name = "Anjouan Gaming Authority"
    jurisdiction = "Anjouan, Union of the Comoros"
    source_url = ANJOUAN_URL
    suspended_url = ANJOUAN_SUSPENDED_URL
    revoked_url = ANJOUAN_REVOKED_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        suspended_html: Optional[str] = None,
        revoked_html: Optional[str] = None,
        include_enforcement: bool = True,
    ) -> Dict[str, Any]:
        from .anjouan_register import (
            ValidationError as AnjouanValidationError,
            parse_anjouan_page_html,
        )
        try:
            warnings: List[str] = []
            suspended_text = suspended_html
            revoked_text = revoked_html
            text = html
            if text is None:
                text = _fetch(self.source_url, timeout=timeout).decode(
                    "utf-8", errors="ignore"
                )
                if include_enforcement:
                    if suspended_text is None:
                        try:
                            suspended_text = _fetch(
                                self.suspended_url, timeout=timeout
                            ).decode("utf-8", errors="ignore")
                        except SourceUnavailable:
                            warnings.append(
                                "enforcement_page_unavailable:suspended_licences"
                            )
                    if revoked_text is None:
                        try:
                            revoked_text = _fetch(
                                self.revoked_url, timeout=timeout
                            ).decode("utf-8", errors="ignore")
                        except SourceUnavailable:
                            warnings.append(
                                "enforcement_page_unavailable:revoked_licences"
                            )
            register_parsed = parse_anjouan_page_html(
                text, "license_register", source_url=self.source_url
            )
            warnings.extend(register_parsed.get("warnings") or [])
            register_rows = register_parsed.get("rows") or []

            enforcement_rows: List[Dict[str, Any]] = []
            if include_enforcement:
                for kind, raw_html, source_url in (
                    ("suspended_licences", suspended_text, self.suspended_url),
                    ("revoked_licences", revoked_text, self.revoked_url),
                ):
                    if raw_html is None:
                        continue
                    try:
                        parsed = parse_anjouan_page_html(
                            raw_html, kind, source_url=source_url
                        )
                    except (SourceUnavailable, AnjouanValidationError):
                        warnings.append(f"enforcement_page_parse_failed:{kind}")
                        continue
                    warnings.extend(parsed.get("warnings") or [])
                    enforcement_rows.extend(parsed.get("rows") or [])

            enforcement_by_number: Dict[str, List[Dict[str, Any]]] = {}
            for entry in enforcement_rows:
                enforcement_by_number.setdefault(
                    entry["licence_number_normalized"], []
                ).append(entry)

            records: List[Dict[str, Any]] = []
            matched_numbers: set = set()
            for row in register_rows:
                domains = [
                    item["host"] for item in (row.get("domains") or [])
                    if item.get("host")
                ]
                holder_name = row["company_name"]
                domain_match = domain_matches(domains, domain)
                name_match = names_match([holder_name], company_names)
                if not (domain_match or name_match):
                    continue
                entries = enforcement_by_number.get(
                    row["licence_number_normalized"], []
                )
                actions = {entry.get("action") for entry in entries}
                enforcement_status = (
                    "revoked" if "revoked" in actions
                    else "suspended" if "suspended" in actions
                    else None
                )
                conflicts: List[str] = []
                if (
                    enforcement_status
                    and row.get("status") in {"valid", "active", "licensed", "unspecified"}
                ):
                    conflicts.append("register_status_conflict")
                metadata = {
                    "raw_type": row.get("licence_type_text"),
                    "licence_type_tokens": list(row.get("licence_type_tokens") or []),
                    "is_b2b": bool(row.get("is_b2b")),
                    "is_b2c": bool(row.get("is_b2c")),
                    "is_whitelabel": bool(row.get("is_whitelabel")),
                    "register_status": row.get("status"),
                    "register_status_text": row.get("status_text"),
                    "effective_status": enforcement_status or row.get("status"),
                    "enforcement_entries": [
                        {
                            "entry_id": f"{entry.get('action')}:{entry.get('licence_number_normalized')}:{entry.get('date') or ''}",
                            "action": entry.get("action"),
                            "status": entry.get("status"),
                            "date": entry.get("date"),
                            "date_text": entry.get("date_text"),
                            "reason": entry.get("reason"),
                            "source_url": entry.get("source_url"),
                        }
                        for entry in entries
                    ],
                    "enforcement_conflicts": sorted(conflicts),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=holder_name,
                    license_number=row.get("licence_number"),
                    license_type=_anjouan_licence_type_label(
                        row.get("licence_type_text")
                    ),
                    status=enforcement_status or row.get("status") or "",
                    domains=domains,
                    issue_date=row.get("issue_date"),
                    expiry_date=row.get("expiry_date"),
                    source_url=self.source_url,
                    entity_match_basis="domain" if domain_match else "company_name",
                    metadata=metadata,
                )
                if enforcement_status:
                    warnings.append(
                        f"enforcement_status_applied:{row['licence_number_normalized']}:{enforcement_status}"
                    )
                if conflicts:
                    record["review_required"] = True
                records.append(record)
                matched_numbers.add(row["licence_number_normalized"])

            if include_enforcement:
                seen_enforcement: set = set()
                for entry in enforcement_rows:
                    number = entry["licence_number_normalized"]
                    if number in matched_numbers:
                        continue
                    domains = [
                        item["host"] for item in (entry.get("domains") or [])
                        if item.get("host")
                    ]
                    domain_match = domain_matches(domains, domain)
                    name_match = names_match([entry["company_name"]], company_names)
                    if not (domain_match or name_match):
                        continue
                    key = (entry.get("action"), number)
                    if key in seen_enforcement:
                        continue
                    seen_enforcement.add(key)
                    records.append(make_license_record(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        holder_name=entry["company_name"],
                        license_number=entry.get("licence_number"),
                        license_type=_anjouan_licence_type_label(
                            entry.get("licence_type_text")
                        ),
                        status=entry.get("status") or entry.get("action") or "",
                        domains=domains,
                        issue_date=None,
                        expiry_date=None,
                        source_url=entry.get("source_url") or self.source_url,
                        entity_match_basis=(
                            "domain" if domain_match else "company_name"
                        ),
                        metadata={
                            "raw_type": entry.get("licence_type_text"),
                            "licence_type_tokens": list(
                                entry.get("licence_type_tokens") or []
                            ),
                            "is_b2b": bool(entry.get("is_b2b")),
                            "is_b2c": bool(entry.get("is_b2c")),
                            "is_whitelabel": bool(entry.get("is_whitelabel")),
                            "enforcement_only": True,
                            "register_listed": False,
                            "register_status": None,
                            "effective_status": entry.get("status"),
                            "source_page": entry.get("source_page"),
                            "action": entry.get("action"),
                            "status_text": entry.get("status_text"),
                            "date": entry.get("date"),
                            "date_text": entry.get("date_text"),
                            "reason": entry.get("reason"),
                        },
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
        except (SourceUnavailable, AnjouanValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


# ---------------------------------------------------------------------------
# Tobique Gaming Commission (TGC): HTML register + verified seal requirement
# ---------------------------------------------------------------------------

TGC_REGISTER_URL = "https://thetgc.ca/license-holders/"
TGC_VALIDATE_URL = "https://validate.thetgc.ca/validate"


class TobiqueAdapter:
    source_id = "tgc"
    source_name = "Tobique Gaming Commission (TGC)"
    jurisdiction = "Tobique First Nation (Neqotkuk), New Brunswick, Canada"
    source_url = TGC_REGISTER_URL
    validate_url = TGC_VALIDATE_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        seal_verifications: Optional[Sequence[Dict[str, Any]]] = None,
        seal_verification: Optional[Dict[str, Any]] = None,
        include_seal_verification: bool = True,
    ) -> Dict[str, Any]:
        from .tgc_register import (
            SourceBlocked as TgcSourceBlocked,
            SourceUnavailable as TgcSourceUnavailable,
            ValidationError as TgcValidationError,
            fetch_tgc_payload,
            parse_tgc_register_payload,
            verify_tgc_seal,
        )
        warnings: List[str] = []
        try:
            if html is not None:
                raw_payload: Dict[str, Any] = {
                    "source_url": self.source_url,
                    "pages": {
                        "license_holders": {
                            "url": self.source_url,
                            "html": html,
                        }
                    },
                }
            else:
                try:
                    raw_payload = fetch_tgc_payload(
                        source_url=self.source_url, timeout=timeout
                    )
                except TgcSourceBlocked as exc:
                    return adapter_result(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        source_url=self.source_url,
                        status="unavailable",
                        reason=str(exc),
                        warnings=["blocked_requires_manual_review"],
                    )
                except TgcSourceUnavailable as exc:
                    return adapter_result(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        source_url=self.source_url,
                        status="unavailable",
                        reason=str(exc),
                    )
            provided_seals: List[Dict[str, Any]] = []
            if seal_verifications is not None:
                provided_seals.extend(seal_verifications)
            if seal_verification is not None:
                provided_seals.append(seal_verification)
            if (
                not provided_seals
                and include_seal_verification
                and html is None
                and domain
            ):
                try:
                    provided_seals.append(verify_tgc_seal(domain, timeout=timeout))
                except TgcSourceBlocked as exc:
                    warnings.append(
                        "seal_verification_blocked_requires_manual_review"
                    )
                    if exc.evidence:
                        record = {
                            "domain": domain,
                            "source_url": exc.evidence.get("url"),
                            "validation_url": exc.evidence.get("url"),
                            "verification_status": "blocked",
                            "status": "blocked",
                            "blocker": exc.evidence.get("blocker"),
                            "review_required": True,
                            "manual_review_required": True,
                            "rejection_reasons": ["blocked_requires_manual_review"],
                            "evidence": exc.evidence,
                        }
                        provided_seals.append(record)
                except (TgcSourceUnavailable, TgcValidationError) as exc:
                    warnings.append(
                        f"seal_verification_unavailable:{type(exc).__name__}"
                    )
            if provided_seals:
                raw_payload = dict(raw_payload)
                raw_payload["seal_verifications"] = provided_seals
            try:
                index = parse_tgc_register_payload(raw_payload)
            except TgcSourceBlocked as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                    warnings=["blocked_requires_manual_review"],
                )
            except (TgcSourceUnavailable, TgcValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )

            warnings.extend(index.get("warnings") or [])
            for verification in index.get("seal_verifications") or []:
                if verification.get("verification_status") == "blocked":
                    warnings.append(
                        f"seal_verification_blocked:{verification.get('domain') or domain}"
                    )

            verified_by_licence: Dict[str, List[Dict[str, Any]]] = {}
            for link in index.get("licence_domains") or []:
                if domain_matches(
                    [link.get("domain") or "", link.get("host") or ""], domain
                ):
                    verified_by_licence.setdefault(
                        str(link.get("licence_id") or ""), []
                    ).append(link)

            records: List[Dict[str, Any]] = []
            for licensee in index.get("licensees") or []:
                for licence in licensee.get("licences") or []:
                    licence_id = str(licence.get("licence_id") or "")
                    links = verified_by_licence.get(licence_id, [])
                    name_match = names_match(
                        [str(licensee.get("company_name") or "")],
                        company_names,
                    )
                    if not (links or name_match):
                        continue
                    basis = "domain" if links else "company_name"
                    linked_domains = sorted({
                        str(link.get("domain") or "")
                        for link in links
                        if link.get("domain")
                    })
                    verified_licence_number = next(
                        (
                            link.get("licence_number")
                            for link in links
                            if link.get("licence_number")
                        ),
                        None,
                    )
                    metadata = {
                        "holder_id": licensee.get("holder_id"),
                        "licence_id": licence_id,
                        "licence_number_source": (
                            "verified_seal"
                            if verified_licence_number
                            else "not_published_in_register"
                        ),
                        "licence_type_tokens": list(
                            licence.get("licence_type_tokens") or []
                        ),
                        "is_b2b": bool(licence.get("is_b2b")),
                        "is_b2c": bool(licence.get("is_b2c")),
                        "is_whitelabel": bool(licence.get("is_whitelabel")),
                        "register_expiry_date": licence.get("expiry_date"),
                        "status_basis": "derived_from_expiry_date",
                        "as_of_date": index.get("as_of_date"),
                        "domain_linking": index.get("domain_linking"),
                        "verified_seal": bool(links),
                        "verified_seal_links": [
                            {
                                "domain": link.get("domain"),
                                "host": link.get("host"),
                                "verification_id": link.get("verification_id"),
                                "seal_id": link.get("seal_id"),
                                "validation_url": link.get("validation_url"),
                                "checked_at": link.get("checked_at"),
                                "verification_status": link.get("verification_status"),
                                "conflicts": list(link.get("conflicts") or []),
                                "review_required": bool(link.get("review_required")),
                            }
                            for link in links
                        ],
                    }
                    record = make_license_record(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        holder_name=str(licensee.get("company_name") or ""),
                        license_number=verified_licence_number,
                        license_type=str(licence.get("licence_type_text") or ""),
                        status=str(licence.get("status") or ""),
                        domains=linked_domains,
                        issue_date=None,
                        expiry_date=licence.get("expiry_date"),
                        source_url=self.source_url,
                        entity_match_basis=basis,
                        metadata=metadata,
                    )
                    if links and any(
                        link.get("review_required") for link in links
                    ):
                        record["review_required"] = True
                    records.append(record)
            if (
                include_seal_verification
                and domain
                and not verified_by_licence
                and not any(
                    verification.get("verification_status") in {
                        "verified", "verified_with_conflicts",
                    }
                    for verification in (index.get("seal_verifications") or [])
                )
            ):
                warnings.append("domain_not_linked_without_verified_seal")
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except TgcSourceUnavailable as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


# ---------------------------------------------------------------------------
# Isle of Man Gambling Supervision Commission (GSC / IOM): register + profiles
# + former holders comparison
# ---------------------------------------------------------------------------

IOM_CURRENT_URL = (
    "https://www.isleofmangsc.com/gambling/supervision/"
    "online-gambling-licensee-register/"
)
IOM_FORMER_URL = (
    "https://www.isleofmangsc.com/gambling/supervision/"
    "former-online-gambling-licence-holders/"
)


class IOMAdapter:
    source_id = "iom"
    source_name = "Isle of Man Gambling Supervision Commission (GSC)"
    jurisdiction = "Isle of Man"
    source_url = IOM_CURRENT_URL
    former_url = IOM_FORMER_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        former_html: Optional[str] = None,
        current_xlsx: Optional[bytes] = None,
        former_xlsx: Optional[bytes] = None,
        payload: Optional[Dict[str, Any]] = None,
        include_former: bool = True,
    ) -> Dict[str, Any]:
        from .iom_register import (
            SourceUnavailable as IomSourceUnavailable,
            ValidationError as IomValidationError,
            fetch_iom_payload,
            parse_iom_former_html,
            parse_iom_profiles_html,
            parse_iom_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if (
                full_payload is None
                and html is not None
                and former_html is not None
                and current_xlsx is not None
                and former_xlsx is not None
            ):
                full_payload = {
                    "source_url": self.source_url,
                    "former_url": self.former_url,
                    "pages": {
                        "current_profiles": {
                            "url": self.source_url,
                            "html": html,
                        },
                        "former_holders": {
                            "url": self.former_url,
                            "html": former_html,
                        },
                    },
                    "downloads": {
                        "current": {
                            "url": self.source_url,
                            "bytes": current_xlsx,
                        },
                        "former": {
                            "url": self.former_url,
                            "bytes": former_xlsx,
                        },
                    },
                }
            elif full_payload is None and html is None:
                try:
                    full_payload = fetch_iom_payload(
                        source_url=self.source_url,
                        former_url=self.former_url,
                        timeout=timeout,
                    )
                except IomSourceUnavailable as exc:
                    return adapter_result(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        source_url=self.source_url,
                        status="unavailable",
                        reason=str(exc),
                    )

            # Offline profiles-only fixture fallback: no silent domain claim
            # beyond official profile domains, and no download comparison.
            if full_payload is None and html is not None:
                profiles = parse_iom_profiles_html(
                    html, source_url=self.source_url
                )
                warnings.extend(profiles.get("warnings") or [])
                warnings.append("offline_comparison_sources_missing")
                records: List[Dict[str, Any]] = []
                for row in profiles.get("rows") or []:
                    domain_match = domain_matches(row.get("domain_names") or [], domain)
                    name_match = names_match([row.get("company_name") or ""], company_names)
                    if not (domain_match or name_match):
                        continue
                    records.append(make_license_record(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        holder_name=str(row.get("company_name") or ""),
                        license_number=None,
                        license_type=str(row.get("ogra_licence_type") or ""),
                        status=str(row.get("status") or ""),
                        domains=list(row.get("domain_names") or []),
                        issue_date=row.get("valid_from"),
                        expiry_date=row.get("valid_to"),
                        source_url=row.get("source_url") or self.source_url,
                        entity_match_basis="domain" if domain_match else "company_name",
                        metadata={
                            "status_text": row.get("status_text"),
                            "status_effective_date": row.get("status_effective_date"),
                            "is_current": row.get("is_current"),
                            "valid_to_text": row.get("valid_to_text"),
                            "licence_type_tokens": [],
                            "profile_domains": row.get("domains") or [],
                            "domain_evidence": "official_profile",
                            "comparison_scope": "profiles_only_offline",
                        },
                    ))
                if include_former and former_html is not None:
                    former = parse_iom_former_html(
                        former_html, source_url=self.former_url
                    )
                    for row in former.get("rows") or []:
                        if not names_match(
                            [row.get("company_name") or ""], company_names
                        ):
                            continue
                        records.append(make_license_record(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            holder_name=str(row.get("company_name") or ""),
                            license_number=None,
                            license_type="",
                            status=str(row.get("status") or ""),
                            domains=[],
                            issue_date=row.get("valid_from"),
                            expiry_date=row.get("valid_to"),
                            source_url=self.former_url,
                            entity_match_basis="company_name",
                            metadata={
                                "former_holder": True,
                                "status_text": row.get("status_text"),
                                "source_document": "former_page",
                                "comparison_scope": "profiles_only_offline",
                            },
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

            assert full_payload is not None
            try:
                index = parse_iom_register_payload(full_payload)
            except (IomSourceUnavailable, IomValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            if index.get("counts", {}).get("disagreements"):
                warnings.append(
                    f"source_comparison_disagreements_require_review:{index['counts']['disagreements']}"
                )
            records = []
            for holder in index.get("licensees") or []:
                domain_match = domain_matches(
                    holder.get("domain_names") or [], domain
                )
                names = [holder.get("company_name") or ""] + list(
                    holder.get("company_name_variants") or []
                )
                name_match = names_match(names, company_names)
                if not (domain_match or name_match):
                    continue
                metadata = {
                    "holder_id": holder.get("holder_id"),
                    "download_present": bool(holder.get("download_present")),
                    "profile_present": bool(holder.get("profile_present")),
                    "download_status": holder.get("download_status"),
                    "download_status_text": holder.get("download_status_text"),
                    "profile_status": holder.get("profile_status"),
                    "profile_status_text": holder.get("profile_status_text"),
                    "status_basis": "profile_primary_with_download_comparison",
                    "licence_type_tokens": [],
                    "profile_domains": (holder.get("profile_row") or {}).get("domains") or [],
                    "domain_evidence": "official_profile",
                    "profile_valid_from": holder.get("profile_valid_from"),
                    "download_valid_from": holder.get("download_valid_from"),
                    "profile_licence_type": holder.get("profile_licence_type"),
                    "download_licence_type": holder.get("download_licence_type"),
                    "disagreement_ids": list(holder.get("disagreement_ids") or []),
                    "disagreement_types": list(holder.get("disagreement_types") or []),
                    "source_comparison_review_required": bool(
                        holder.get("review_required")
                    ),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=str(holder.get("company_name") or ""),
                    license_number=None,
                    license_type=str(holder.get("licence_type") or ""),
                    status=str(holder.get("status") or ""),
                    domains=list(holder.get("domain_names") or []),
                    issue_date=holder.get("valid_from"),
                    expiry_date=holder.get("valid_to"),
                    source_url=holder.get("source_url") or self.source_url,
                    entity_match_basis="domain" if domain_match else "company_name",
                    metadata=metadata,
                )
                if holder.get("review_required"):
                    record["review_required"] = True
                records.append(record)
            if include_former:
                for holder in index.get("former_holders") or []:
                    names = [holder.get("company_name") or ""] + list(
                        holder.get("company_name_variants") or []
                    )
                    if not names_match(names, company_names):
                        continue
                    record = make_license_record(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        holder_name=str(holder.get("company_name") or ""),
                        license_number=None,
                        license_type="",
                        status=str(holder.get("status") or ""),
                        domains=[],
                        issue_date=holder.get("valid_from"),
                        expiry_date=holder.get("valid_to"),
                        source_url=self.former_url,
                        entity_match_basis="company_name",
                        metadata={
                            "former_holder": True,
                            "holder_id": holder.get("holder_id"),
                            "status_text": holder.get("status_text"),
                            "disagreement_ids": list(
                                holder.get("disagreement_ids") or []
                            ),
                            "disagreement_types": list(
                                holder.get("disagreement_types") or []
                            ),
                            "source_comparison_review_required": bool(
                                holder.get("review_required")
                            ),
                        },
                    )
                    if holder.get("review_required"):
                        record["review_required"] = True
                    records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (IomSourceUnavailable, IomValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


IsleOfManAdapter = IOMAdapter


# ---------------------------------------------------------------------------
# iGaming Ontario (ON): contracted operator directory + AGCO separation
# ---------------------------------------------------------------------------

ONTARIO_OPERATORS_URL = "https://igamingontario.ca/en/operator/operators"
AGCO_OPERATORS_URL = (
    "https://www.agco.ca/en/lottery-and-gaming/"
    "list-registered-internet-gaming-operators"
)


class OntarioAdapter:
    source_id = "igaming_ontario"
    source_name = "iGaming Ontario / AGCO"
    jurisdiction = "Ontario, Canada"
    source_url = ONTARIO_OPERATORS_URL
    agco_url = AGCO_OPERATORS_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        agco_html: Optional[str] = None,
        agco_registrations: Optional[Sequence[Dict[str, Any]]] = None,
        payload: Optional[Dict[str, Any]] = None,
        include_agco: bool = True,
    ) -> Dict[str, Any]:
        from .ontario_register import (
            SourceUnavailable as OntarioSourceUnavailable,
            ValidationError as OntarioValidationError,
            fetch_ontario_payload,
            parse_ontario_operators_html,
            parse_ontario_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None and html is not None and agco_html is not None:
                full_payload = {
                    "source_url": self.source_url,
                    "agco_url": self.agco_url,
                    "pages": {
                        "igaming_ontario_directory": {
                            "url": self.source_url,
                            "html": html,
                        },
                        "agco_operator_register_page": {
                            "url": self.agco_url,
                            "html": agco_html,
                        },
                    },
                }
                if agco_registrations:
                    full_payload["agco_registrations"] = list(agco_registrations)
            elif full_payload is None and html is None:
                try:
                    full_payload = fetch_ontario_payload(
                        source_url=self.source_url,
                        agco_url=self.agco_url,
                        timeout=timeout,
                    )
                except OntarioSourceUnavailable as exc:
                    return adapter_result(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        source_url=self.source_url,
                        status="unavailable",
                        reason=str(exc),
                    )
                if agco_registrations:
                    full_payload = dict(full_payload)
                    full_payload["agco_registrations"] = list(agco_registrations)

            # Offline directory-only fixture: AGCO coverage is explicitly absent.
            if full_payload is None and html is not None:
                directory = parse_ontario_operators_html(
                    html, source_url=self.source_url
                )
                warnings.extend(directory.get("warnings") or [])
                warnings.append("agco_source_not_available_offline")
                records: List[Dict[str, Any]] = []
                for operator in directory.get("operators") or []:
                    sites = operator.get("sites") or []
                    domain_match = domain_matches(
                        operator.get("domain_names") or [], domain
                    )
                    name_match = names_match(
                        [operator.get("operator_name") or ""], company_names
                    )
                    if not (domain_match or name_match):
                        continue
                    records.append(make_license_record(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        holder_name=str(operator.get("operator_name") or ""),
                        license_number=None,
                        license_type="Contracted operator directory listing",
                        status="directory_listed",
                        activities=list(operator.get("offerings") or []),
                        domains=list(operator.get("domain_names") or []),
                        brand_names=[
                            str(site.get("brand_name") or "")
                            for site in sites if site.get("brand_name")
                        ],
                        issue_date=None,
                        expiry_date=None,
                        source_url=self.source_url,
                        entity_match_basis="domain" if domain_match else "company_name",
                        metadata={
                            "operator_id": operator.get("operator_id"),
                            "directory_presence": operator.get("directory_presence"),
                            "directory_present": True,
                            "directory_listed": True,
                            "site_count": len(sites),
                            "sites": sites,
                            "offerings": list(operator.get("offerings") or []),
                            "agco_registration_status": "not_checked_offline",
                            "agco_registered": None,
                            "agco_registrations": [],
                            "agco_coverage": {
                                "has_operator_listing": False,
                                "registration_details_status": "not_available_offline",
                            },
                            "comparison_scope": "directory_only_offline",
                        },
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

            assert full_payload is not None
            try:
                index = parse_ontario_register_payload(full_payload)
            except (OntarioSourceUnavailable, OntarioValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            if index.get("counts", {}).get("disagreements"):
                warnings.append(
                    f"source_comparison_disagreements_require_review:{index['counts']['disagreements']}"
                )
            records = []
            for operator in index.get("operators") or []:
                sites = operator.get("sites") or []
                domain_match = domain_matches(
                    operator.get("domain_names") or [], domain
                )
                name_match = names_match(
                    [operator.get("operator_name") or ""] + list(
                        operator.get("operator_name_variants") or []
                    ),
                    company_names,
                )
                if not (domain_match or name_match):
                    continue
                agco_records = operator.get("agco_registrations") or []
                first_agco = agco_records[0] if agco_records else {}
                metadata = {
                    "operator_id": operator.get("operator_id"),
                    "directory_presence": operator.get("directory_presence"),
                    "directory_present": bool(operator.get("directory_present")),
                    "directory_listed": bool(operator.get("directory_listed")),
                    "site_count": len(sites),
                    "sites": sites,
                    "offerings": list(operator.get("offerings") or []),
                    "agco_registration_status": operator.get(
                        "agco_registration_status"
                    ),
                    "agco_registered": operator.get("agco_registered"),
                    "agco_registration_ids": list(
                        operator.get("agco_registration_ids") or []
                    ),
                    "agco_registration_numbers": list(
                        operator.get("agco_registration_numbers") or []
                    ),
                    "agco_registrations": [
                        {
                            "registration_id": item.get("registration_id"),
                            "registration_number": item.get("registration_number"),
                            "registration_type": item.get("registration_type"),
                            "registration_status": item.get("registration_status"),
                            "effective_date": item.get("effective_date"),
                            "expiry_date": item.get("expiry_date"),
                            "source_url": item.get("source_url"),
                        }
                        for item in agco_records
                    ],
                    "agco_coverage": index.get("agco_coverage"),
                    "disagreement_ids": list(operator.get("disagreement_ids") or []),
                    "disagreement_types": list(
                        operator.get("disagreement_types") or []
                    ),
                    "source_comparison_review_required": bool(
                        operator.get("review_required")
                    ),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=str(operator.get("operator_name") or ""),
                    license_number=first_agco.get("registration_number"),
                    license_type=(
                        str(first_agco.get("registration_type") or "")
                        or "Contracted operator directory listing"
                    ),
                    status="directory_listed",
                    activities=list(operator.get("offerings") or []),
                    domains=list(operator.get("domain_names") or []),
                    brand_names=[
                        str(site.get("brand_name") or "")
                        for site in sites if site.get("brand_name")
                    ],
                    issue_date=first_agco.get("effective_date"),
                    expiry_date=first_agco.get("expiry_date"),
                    source_url=operator.get("source_url") or self.source_url,
                    entity_match_basis="domain" if domain_match else "company_name",
                    metadata=metadata,
                )
                if operator.get("review_required"):
                    record["review_required"] = True
                records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (OntarioSourceUnavailable, OntarioValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


IGamingOntarioAdapter = OntarioAdapter


# ---------------------------------------------------------------------------
# Spelinspektionen (Sweden / SE): filtered workbook register
# ---------------------------------------------------------------------------

SPELINSPEKTIONEN_REGISTER_URL = (
    "https://www.spelinspektionen.se/licens-o-tillstand/licensregister/"
)
SPELINSPEKTIONEN_EXPORT_XLSX_URL = (
    "https://www.spelinspektionen.se/api/export/LicenseRegistryExcel"
)


class SwedenAdapter:
    source_id = "spelinspektionen"
    source_name = "Spelinspektionen (Swedish Gambling Authority)"
    jurisdiction = "Sweden"
    source_url = SPELINSPEKTIONEN_REGISTER_URL
    workbook_url = SPELINSPEKTIONEN_EXPORT_XLSX_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        workbook: Optional[bytes] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .sweden_register import (
            SourceUnavailable as SwedenSourceUnavailable,
            ValidationError as SwedenValidationError,
            fetch_sweden_payload,
            parse_sweden_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None:
                if html is not None and workbook is not None:
                    full_payload = {
                        "source_url": self.source_url,
                        "workbook_url": self.workbook_url,
                        "pages": {
                            "register_page": {
                                "url": self.source_url,
                                "html": html,
                            }
                        },
                        "downloads": {
                            "workbook": {
                                "url": self.workbook_url,
                                "bytes": workbook,
                            }
                        },
                    }
                elif html is None:
                    try:
                        full_payload = fetch_sweden_payload(
                            source_url=self.source_url,
                            workbook_url=self.workbook_url,
                            timeout=timeout,
                        )
                    except SwedenSourceUnavailable as exc:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason=str(exc),
                        )
                else:
                    return adapter_result(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        source_url=self.source_url,
                        status="unavailable",
                        reason="workbook_payload_required_for_offline_collection",
                    )
            try:
                index = parse_sweden_register_payload(full_payload)
            except (SwedenSourceUnavailable, SwedenValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            records: List[Dict[str, Any]] = []
            for licence in index.get("licences") or []:
                domain_match = domain_matches(
                    licence.get("domain_names") or [], domain
                )
                name_match = names_match(
                    [licence.get("operator_name") or ""], company_names
                )
                if not (domain_match or name_match):
                    continue
                metadata = {
                    "licence_id": licence.get("licence_id"),
                    "operator_id": licence.get("operator_id"),
                    "licence_number": licence.get("licence_number"),
                    "licence_identifier": licence.get("licence_identifier"),
                    "licence_class": licence.get("licence_class"),
                    "licence_class_english": licence.get("licence_class_english"),
                    "licence_type_id": licence.get("licence_type_id"),
                    "status_text": licence.get("status_text"),
                    "valid_from_text": licence.get("valid_from_text"),
                    "valid_to_text": licence.get("valid_to_text"),
                    "is_open_ended": bool(licence.get("is_open_ended")),
                    "domains": list(licence.get("domains") or []),
                    "website_status_counts": dict(
                        licence.get("website_status_counts") or {}
                    ),
                    "source_row_indexes": list(
                        licence.get("source_row_indexes") or []
                    ),
                    "filter": index.get("filter") or {},
                    "source_comparison_review_required": bool(
                        licence.get("review_required")
                    ),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=str(licence.get("operator_name") or ""),
                    license_number=licence.get("licence_number"),
                    license_type=str(
                        licence.get("licence_type_text") or ""
                    ),
                    status=str(licence.get("status") or ""),
                    activities=[
                        str(licence.get("licence_class_english") or "")
                    ] if licence.get("licence_class_english") else [],
                    domains=list(licence.get("domain_names") or []),
                    issue_date=licence.get("valid_from"),
                    expiry_date=licence.get("valid_to"),
                    source_url=licence.get("source_url") or self.source_url,
                    entity_match_basis="domain" if domain_match else "company_name",
                    metadata=metadata,
                )
                if licence.get("review_required"):
                    record["review_required"] = True
                records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (SwedenSourceUnavailable, SwedenValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


SpelinspektionenAdapter = SwedenAdapter


# ---------------------------------------------------------------------------
# DGOJ (Spain / ES): national online operator directory and profiles
# ---------------------------------------------------------------------------

SPAIN_DGOJ_REGISTER_URL = (
    "https://www.ordenacionjuego.es/operadores-juego/"
    "operadores-licencia/operadores"
)
SPAIN_DGOJ_OPERATORS_URL = SPAIN_DGOJ_REGISTER_URL


class SpainAdapter:
    source_id = "spain_dgoj"
    source_name = "Dirección General de Ordenación del Juego (DGOJ)"
    jurisdiction = "Spain"
    source_url = SPAIN_DGOJ_REGISTER_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        profiles: Optional[Any] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .spain_register import (
            SourceUnavailable as SpainSourceUnavailable,
            ValidationError as SpainValidationError,
            fetch_spain_payload,
            parse_spain_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None:
                if html is not None:
                    if profiles is None:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason="profiles_payload_required_for_offline_collection",
                        )
                    full_payload = {
                        "source_url": self.source_url,
                        "directory": {
                            "pages": [{
                                "page_number": 0,
                                "url": self.source_url,
                                "html": html,
                            }]
                        },
                        "profiles": profiles,
                    }
                else:
                    try:
                        full_payload = fetch_spain_payload(
                            source_url=self.source_url,
                            timeout=timeout,
                        )
                    except SpainSourceUnavailable as exc:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason=str(exc),
                        )
            try:
                index = parse_spain_register_payload(full_payload)
            except (SpainSourceUnavailable, SpainValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            records: List[Dict[str, Any]] = []
            for operator in index.get("operators") or []:
                domain_match = domain_matches(
                    operator.get("domain_names") or [], domain
                )
                name_candidates = [operator.get("operator_name") or ""] + list(
                    operator.get("operator_name_variants") or []
                )
                name_match = names_match(name_candidates, company_names)
                if not (domain_match or name_match):
                    continue
                activities: List[str] = []
                for item in operator.get("general_licences") or []:
                    activities.append(f"General: {item.get('raw') or ''}")
                for item in operator.get("specific_licences") or []:
                    activities.append(f"Specific: {item.get('raw') or ''}")
                metadata = {
                    "operator_id": operator.get("operator_id"),
                    "profile_slug": operator.get("profile_slug"),
                    "profile_url": operator.get("profile_url"),
                    "general_licences": list(
                        operator.get("general_licences") or []
                    ),
                    "specific_licences": list(
                        operator.get("specific_licences") or []
                    ),
                    "licence_keys": list(operator.get("licence_keys") or []),
                    "domains": list(operator.get("domains") or []),
                    "listed_domains": list(operator.get("listed_domains") or []),
                    "website_status": operator.get("website_status"),
                    "website_note": operator.get("website_note"),
                    "phishing_alert": dict(operator.get("phishing_alert") or {}),
                    "advertising_authorization": dict(
                        operator.get("advertising_authorization") or {}
                    ),
                    "brand_names": list(operator.get("brand_names") or []),
                    "societal_resolutions": list(
                        operator.get("societal_resolutions") or []
                    ),
                    "licence_and_technical_resolutions": list(
                        operator.get("licence_and_technical_resolutions") or []
                    ),
                    "societal_resolution_count": operator.get(
                        "societal_resolution_count"
                    ),
                    "licence_and_technical_resolution_count": operator.get(
                        "licence_and_technical_resolution_count"
                    ),
                    "resolution_count": operator.get("resolution_count"),
                    "filter": index.get("filter") or {},
                    "source_comparison_review_required": bool(
                        operator.get("review_required")
                    ),
                    "review_reasons": list(
                        operator.get("review_reasons") or []
                    ),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=str(operator.get("operator_name") or ""),
                    license_number=None,
                    license_type=(
                        "DGOJ national online operator licences "
                        "(general and specific)"
                    ),
                    status=str(operator.get("status") or "listed"),
                    activities=activities,
                    domains=list(operator.get("domain_names") or []),
                    brand_names=list(operator.get("brand_names") or []),
                    issue_date=None,
                    expiry_date=None,
                    source_url=(
                        operator.get("profile_url") or self.source_url
                    ),
                    entity_match_basis=(
                        "domain" if domain_match else "company_name"
                    ),
                    metadata=metadata,
                )
                if operator.get("review_required"):
                    record["review_required"] = True
                records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (SpainSourceUnavailable, SpainValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


DGOJAdapter = SpainAdapter
SpainDGOJAdapter = SpainAdapter


# ---------------------------------------------------------------------------
# Belgian Gaming Commission (BE): online A+, B+ and F1+ licence lists
# ---------------------------------------------------------------------------

BELGIUM_LICENCES_URL = "https://www.gamingcommission.be/en/operators/licences"


class BelgiumAdapter:
    source_id = "belgium_gc"
    source_name = "Gaming Commission (Belgium)"
    jurisdiction = "Belgium"
    source_url = BELGIUM_LICENCES_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        payload: Optional[Dict[str, Any]] = None,
        pages: Optional[Dict[str, Any]] = None,
        datasets: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .belgium_register import (
            SourceUnavailable as BelgiumSourceUnavailable,
            ValidationError as BelgiumValidationError,
            fetch_belgium_payload,
            parse_belgium_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None:
                if pages is not None and datasets is not None:
                    full_payload = {
                        "source_url": self.source_url,
                        "pages": pages,
                        "datasets": datasets,
                    }
                elif pages is None and datasets is None:
                    try:
                        full_payload = fetch_belgium_payload(
                            source_url=self.source_url,
                            timeout=timeout,
                        )
                    except BelgiumSourceUnavailable as exc:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason=str(exc),
                        )
                else:
                    return adapter_result(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        source_url=self.source_url,
                        status="unavailable",
                        reason="pages_and_datasets_required_together_for_offline_collection",
                    )
            try:
                index = parse_belgium_register_payload(full_payload)
            except (BelgiumSourceUnavailable, BelgiumValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            records: List[Dict[str, Any]] = []
            for licence in index.get("licences") or []:
                domain_match = domain_matches(
                    licence.get("domain_names") or [], domain
                )
                name_match = names_match(
                    [licence.get("operator_name") or ""], company_names
                )
                if not (domain_match or name_match):
                    continue
                metadata = {
                    "licence_id": licence.get("licence_id"),
                    "licence_class_key": licence.get("licence_class_key"),
                    "licence_class": licence.get("licence_class"),
                    "dataset_key": licence.get("dataset_key"),
                    "dataset_title": licence.get("dataset_title"),
                    "dossier_id": licence.get("dossier_id"),
                    "licence_identifier": licence.get("licence_identifier"),
                    "operator_id": licence.get("operator_id"),
                    "establishment": licence.get("establishment"),
                    "decision_date_raw": licence.get("decision_date_raw"),
                    "expiration_date_raw": licence.get("expiration_date_raw"),
                    "publication_date_raw": licence.get("publication_date_raw"),
                    "website_raw": licence.get("website_raw"),
                    "website_status": licence.get("website_status"),
                    "domains": list(licence.get("domains") or []),
                    "domain_names": list(licence.get("domain_names") or []),
                    "status_text": licence.get("status_text"),
                    "source_page_url": licence.get("source_page_url"),
                    "source_row_index": licence.get("source_row_index"),
                    "filter": index.get("filter") or {},
                    "source_comparison_review_required": bool(
                        licence.get("review_required")
                    ),
                    "review_reasons": list(
                        licence.get("review_reasons") or []
                    ),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=str(licence.get("operator_name") or ""),
                    license_number=licence.get("licence_number"),
                    license_type=str(
                        licence.get("dataset_title")
                        or licence.get("licence_class")
                        or ""
                    ),
                    status=str(
                        licence.get("status") or "listed_as_active"
                    ),
                    activities=[
                        str(licence.get("licence_class") or "")
                    ] if licence.get("licence_class") else [],
                    domains=list(licence.get("domain_names") or []),
                    brand_names=[],
                    issue_date=licence.get("decision_date"),
                    expiry_date=licence.get("expiration_date"),
                    source_url=(
                        licence.get("source_url") or self.source_url
                    ),
                    entity_match_basis=(
                        "domain" if domain_match else "company_name"
                    ),
                    metadata=metadata,
                )
                if licence.get("review_required"):
                    record["review_required"] = True
                records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (BelgiumSourceUnavailable, BelgiumValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


BelgiumGCAdapter = BelgiumAdapter
BelgiumGamingCommissionAdapter = BelgiumAdapter


# ---------------------------------------------------------------------------
# GGL Germany (DE): official whitelist filtered to online licence types
# ---------------------------------------------------------------------------

GERMANY_WHITELIST_URL = (
    "https://www.gluecksspiel-behoerde.de/de/fuer-spielende/"
    "uebersicht-erlaubter-anbieter-whitelist"
)


class GermanyAdapter:
    source_id = "germany_ggl"
    source_name = "Gemeinsame Glücksspielbehörde der Länder (GGL)"
    jurisdiction = "Germany"
    source_url = GERMANY_WHITELIST_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .germany_register import (
            SourceUnavailable as GermanySourceUnavailable,
            ValidationError as GermanyValidationError,
            fetch_germany_payload,
            parse_germany_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None:
                if html is not None:
                    full_payload = {
                        "source_url": self.source_url,
                        "page": {
                            "url": self.source_url,
                            "html": html,
                        },
                    }
                else:
                    try:
                        full_payload = fetch_germany_payload(
                            source_url=self.source_url,
                            timeout=timeout,
                        )
                    except GermanySourceUnavailable as exc:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason=str(exc),
                        )
            try:
                index = parse_germany_register_payload(full_payload)
            except (GermanySourceUnavailable, GermanyValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            records: List[Dict[str, Any]] = []
            for licence in index.get("licences") or []:
                domain_match = domain_matches(
                    licence.get("domain_names") or [], domain
                )
                name_match = names_match(
                    [licence.get("operator_name") or ""], company_names
                )
                if not (domain_match or name_match):
                    continue
                metadata = {
                    "licence_id": licence.get("licence_id"),
                    "licence_type": licence.get("licence_type"),
                    "licence_type_key": licence.get("licence_type_key"),
                    "licence_type_english": licence.get("licence_type_english"),
                    "operator_id": licence.get("operator_id"),
                    "fields": dict(licence.get("fields") or {}),
                    "address": licence.get("address"),
                    "sales_channel_raw": licence.get("sales_channel_raw"),
                    "sales_channel": licence.get("sales_channel"),
                    "distribution_area": licence.get("distribution_area"),
                    "locations": licence.get("locations"),
                    "authority_raw": licence.get("authority_raw"),
                    "authority": licence.get("authority"),
                    "website_status": licence.get("website_status"),
                    "websites": list(licence.get("websites") or []),
                    "invalid_websites": list(
                        licence.get("invalid_websites") or []
                    ),
                    "domain_names": list(licence.get("domain_names") or []),
                    "first_permit_dates": list(
                        licence.get("first_permit_dates") or []
                    ),
                    "subsequent_permit_dates": list(
                        licence.get("subsequent_permit_dates") or []
                    ),
                    "status_text": licence.get("status_text"),
                    "source_entry_index": licence.get("source_entry_index"),
                    "source_type_index": licence.get("source_type_index"),
                    "filter": index.get("filter") or {},
                    "source_comparison_review_required": bool(
                        licence.get("review_required")
                    ),
                    "review_reasons": list(
                        licence.get("review_reasons") or []
                    ),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=str(licence.get("operator_name") or ""),
                    license_number=None,
                    license_type=str(licence.get("licence_type") or ""),
                    status=str(licence.get("status") or "whitelisted"),
                    activities=[
                        str(licence.get("licence_type_english") or "")
                    ] if licence.get("licence_type_english") else [],
                    domains=list(licence.get("domain_names") or []),
                    brand_names=[],
                    issue_date=None,
                    expiry_date=None,
                    source_url=licence.get("source_url") or self.source_url,
                    entity_match_basis=(
                        "domain" if domain_match else "company_name"
                    ),
                    metadata=metadata,
                )
                if licence.get("review_required"):
                    record["review_required"] = True
                records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (GermanySourceUnavailable, GermanyValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


GGLAdapter = GermanyAdapter
GermanyGGLAdapter = GermanyAdapter


# ---------------------------------------------------------------------------
# Coljuegos (Colombia / CO): official online operators concessions table
# ---------------------------------------------------------------------------

COLOMBIA_COLJUEGOS_URL = (
    "https://www.coljuegos.gov.co/publicaciones/301841/juegosonline/"
)
COLOMBIA_REGISTER_URL = COLOMBIA_COLJUEGOS_URL


class ColombiaAdapter:
    source_id = "colombia_coljuegos"
    source_name = "Coljuegos (Colombia)"
    jurisdiction = "Colombia"
    source_url = COLOMBIA_COLJUEGOS_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .colombia_register import (
            CONCESSION_TYPE,
            SourceUnavailable as ColombiaSourceUnavailable,
            ValidationError as ColombiaValidationError,
            fetch_colombia_payload,
            parse_colombia_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None:
                if html is not None:
                    full_payload = {
                        "source_url": self.source_url,
                        "page": {
                            "url": self.source_url,
                            "html": html,
                        },
                    }
                else:
                    try:
                        full_payload = fetch_colombia_payload(
                            source_url=self.source_url,
                            timeout=timeout,
                        )
                    except ColombiaSourceUnavailable as exc:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason=str(exc),
                        )
            try:
                index = parse_colombia_register_payload(full_payload)
            except (ColombiaSourceUnavailable, ColombiaValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            records: List[Dict[str, Any]] = []
            for licence in index.get("licences") or []:
                domain_match = domain_matches(
                    licence.get("domain_names") or [], domain
                )
                name_match = names_match(
                    [licence.get("operator_name") or ""], company_names
                )
                if not (domain_match or name_match):
                    continue
                metadata = {
                    "licence_id": licence.get("licence_id"),
                    "licence_type": licence.get("licence_type"),
                    "licence_type_key": licence.get("licence_type_key"),
                    "operator_id": licence.get("operator_id"),
                    "holder_name": licence.get("holder_name"),
                    "contract_number": licence.get("contract_number"),
                    "contract_number_raw": licence.get("contract_number_raw"),
                    "raw_contract_text": licence.get("raw_contract_text"),
                    "contract_text": licence.get("contract_text"),
                    "contract_anchor_texts": list(
                        licence.get("contract_anchor_texts") or []
                    ),
                    "contract_document_urls": list(
                        licence.get("contract_document_urls") or []
                    ),
                    "contract_document_url": licence.get(
                        "contract_document_url"
                    ),
                    "websites": list(licence.get("websites") or []),
                    "website_status": licence.get("website_status"),
                    "domain_names": list(licence.get("domain_names") or []),
                    "invalid_websites": list(
                        licence.get("invalid_websites") or []
                    ),
                    "excluded_website_links": list(
                        licence.get("excluded_website_links") or []
                    ),
                    "contact_text": licence.get("contact_text"),
                    "customer_service_text": licence.get(
                        "customer_service_text"
                    ),
                    "contact_links": list(licence.get("contact_links") or []),
                    "contact_emails": list(licence.get("contact_emails") or []),
                    "contact_phones": list(licence.get("contact_phones") or []),
                    "status_text": licence.get("status_text"),
                    "source_row_index": licence.get("source_row_index"),
                    "row_index": licence.get("row_index"),
                    "source_row_number_raw": licence.get(
                        "source_row_number_raw"
                    ),
                    "filter": index.get("filter") or {},
                    "source_comparison_review_required": bool(
                        licence.get("review_required")
                    ),
                    "review_reasons": list(
                        licence.get("review_reasons") or []
                    ),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=str(licence.get("operator_name") or ""),
                    license_number=licence.get("contract_number"),
                    license_type=str(
                        licence.get("licence_type") or CONCESSION_TYPE
                    ),
                    status=str(licence.get("status") or "authorized"),
                    activities=["Online gambling"],
                    domains=list(licence.get("domain_names") or []),
                    brand_names=[],
                    issue_date=None,
                    expiry_date=None,
                    source_url=licence.get("source_url") or self.source_url,
                    entity_match_basis=(
                        "domain" if domain_match else "company_name"
                    ),
                    metadata=metadata,
                )
                if licence.get("review_required"):
                    record["review_required"] = True
                records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (ColombiaSourceUnavailable, ColombiaValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


ColjuegosAdapter = ColombiaAdapter
ColombiaColjuegosAdapter = ColombiaAdapter


# ---------------------------------------------------------------------------
# PAGCOR Philippines (PH): accredited gaming-system administrators PDF
# ---------------------------------------------------------------------------

PHILIPPINES_PAGCOR_URL = (
    "https://www.pagcor.ph/regulatory/pdf/App%20Kits/"
    "List-of-PAGCOR-Accredited-Gaming-System-Administrators-and-"
    "Registered-Brands-and-Domain-Names-URLs.pdf"
)
PHILIPPINES_PAGCOR_REGISTER_URL = PHILIPPINES_PAGCOR_URL


class PhilippinesAdapter:
    source_id = "philippines_pagcor"
    source_name = "Philippine Amusement and Gaming Corporation (PAGCOR)"
    jurisdiction = "Philippines"
    source_url = PHILIPPINES_PAGCOR_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        text: Optional[str] = None,
        pdf_bytes: Optional[bytes] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .philippines_register import (
            ACCREDITATION_TYPE,
            SourceUnavailable as PhilippinesSourceUnavailable,
            ValidationError as PhilippinesValidationError,
            fetch_philippines_payload,
            parse_philippines_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None:
                if text is not None or pdf_bytes is not None:
                    document: Dict[str, Any] = {
                        "url": self.source_url,
                    }
                    if text is not None:
                        document["text"] = text
                    if pdf_bytes is not None:
                        document["pdf_bytes"] = pdf_bytes
                    full_payload = {
                        "source_url": self.source_url,
                        "document": document,
                    }
                else:
                    try:
                        full_payload = fetch_philippines_payload(
                            source_url=self.source_url,
                            timeout=timeout,
                        )
                    except PhilippinesSourceUnavailable as exc:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason=str(exc),
                        )
            try:
                index = parse_philippines_register_payload(full_payload)
            except (PhilippinesSourceUnavailable, PhilippinesValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            records: List[Dict[str, Any]] = []
            for licence in index.get("licences") or []:
                candidate_names = [
                    licence.get("operator_name") or "",
                    licence.get("legal_name") or "",
                    licence.get("dba_name") or "",
                    *(licence.get("aliases") or []),
                ]
                domain_match = domain_matches(
                    licence.get("domain_names") or [], domain
                )
                name_match = names_match(candidate_names, company_names)
                if not (domain_match or name_match):
                    continue
                metadata = {
                    "licence_id": licence.get("licence_id"),
                    "licence_type": licence.get("licence_type")
                    or ACCREDITATION_TYPE,
                    "licence_type_key": licence.get("licence_type_key"),
                    "operator_id": licence.get("operator_id"),
                    "legal_name": licence.get("legal_name"),
                    "dba_name": licence.get("dba_name"),
                    "aliases": list(licence.get("aliases") or []),
                    "row_number": licence.get("row_number"),
                    "source_row_index": licence.get("source_row_index"),
                    "administrator_raw": licence.get("administrator_raw"),
                    "status": licence.get("status"),
                    "status_text": licence.get("status_text"),
                    "suspension_status": licence.get("suspension_status"),
                    "suspension_note_raw": licence.get("suspension_note_raw"),
                    "suspension_note": licence.get("suspension_note"),
                    "suspension_effective_date": licence.get(
                        "suspension_effective_date"
                    ),
                    "suspension_end_date": licence.get("suspension_end_date"),
                    "suspension_until_further_notice": bool(
                        licence.get("suspension_until_further_notice")
                    ),
                    "game_offerings": list(
                        licence.get("game_offerings") or []
                    ),
                    "main_brand": licence.get("main_brand"),
                    "root_word": licence.get("root_word"),
                    "sub_brands": list(licence.get("sub_brands") or []),
                    "brand_names": list(licence.get("brand_names") or []),
                    "website_status": licence.get("website_status"),
                    "websites": list(licence.get("websites") or []),
                    "invalid_websites": list(
                        licence.get("invalid_websites") or []
                    ),
                    "duplicate_websites": list(
                        licence.get("duplicate_websites") or []
                    ),
                    "domain_names": list(licence.get("domain_names") or []),
                    "filter": index.get("filter") or {},
                    "source_as_of_text": (index.get("filter") or {}).get(
                        "source_as_of_text"
                    ),
                    "source_as_of_date": (index.get("filter") or {}).get(
                        "source_as_of_date"
                    ),
                    "source_comparison_review_required": bool(
                        licence.get("review_required")
                    ),
                    "review_reasons": list(
                        licence.get("review_reasons") or []
                    ),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=str(licence.get("operator_name") or ""),
                    license_number=None,
                    license_type=str(
                        licence.get("licence_type") or ACCREDITATION_TYPE
                    ),
                    status=str(
                        licence.get("status") or "accredited"
                    ),
                    activities=list(
                        licence.get("game_offering_names") or []
                    ),
                    domains=list(licence.get("domain_names") or []),
                    brand_names=list(licence.get("brand_names") or []),
                    issue_date=None,
                    expiry_date=None,
                    source_url=licence.get("source_url") or self.source_url,
                    entity_match_basis=(
                        "domain" if domain_match else "company_name"
                    ),
                    metadata=metadata,
                )
                if licence.get("review_required"):
                    record["review_required"] = True
                records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (PhilippinesSourceUnavailable, PhilippinesValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


PAGCORAdapter = PhilippinesAdapter
PagcorAdapter = PhilippinesAdapter
PhilippinesPAGCORAdapter = PhilippinesAdapter


# ---------------------------------------------------------------------------
# Gambling Division Gibraltar (GI): licence holders + approved brands PDFs
# ---------------------------------------------------------------------------

GIBRALTAR_REGISTER_URL = "https://www.gamblingdivision.gov.gi/licence-holders"


class GibraltarAdapter:
    source_id = "gibraltar_gambling_division"
    source_name = "Gambling Division, HM Government of Gibraltar"
    jurisdiction = "Gibraltar"
    source_url = GIBRALTAR_REGISTER_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        documents: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .gibraltar_register import (
            SourceUnavailable as GibraltarSourceUnavailable,
            ValidationError as GibraltarValidationError,
            fetch_gibraltar_payload,
            parse_gibraltar_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None:
                if html is not None:
                    full_payload = {
                        "source_url": self.source_url,
                        "page": {
                            "url": self.source_url,
                            "html": html,
                        },
                        "documents": documents or {},
                    }
                else:
                    try:
                        full_payload = fetch_gibraltar_payload(
                            source_url=self.source_url,
                            timeout=timeout,
                        )
                    except GibraltarSourceUnavailable as exc:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason=str(exc),
                        )
            try:
                index = parse_gibraltar_register_payload(full_payload)
            except (GibraltarSourceUnavailable, GibraltarValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            records: List[Dict[str, Any]] = []
            for operator in index.get("operators") or []:
                candidate_names = [
                    operator.get("operator_name") or "",
                    operator.get("holder_name") or "",
                    operator.get("legal_name") or "",
                    *(operator.get("aliases") or []),
                    *(operator.get("trading_names") or []),
                    *(operator.get("former_names") or []),
                    *(operator.get("pdf_document_entities") or []),
                    operator.get("pdf_document_title") or "",
                ]
                domain_match = domain_matches(
                    operator.get("domain_names") or [], domain
                )
                name_match = names_match(candidate_names, company_names)
                if not (domain_match or name_match):
                    continue
                licences = list(operator.get("licences") or [])
                licence_numbers = [
                    str(item.get("license_number") or "")
                    for item in licences
                    if item.get("license_number")
                ]
                pdf_types = [
                    str(item.get("licence_type_raw") or "")
                    for item in licences
                    if item.get("licence_type_raw")
                ]
                licence_types = (
                    pdf_types
                    if pdf_types
                    else list(operator.get("licence_types") or [])
                )
                metadata = {
                    "operator_id": operator.get("operator_id"),
                    "section_key": operator.get("section_key"),
                    "section_title": operator.get("section_title"),
                    "scope_group": operator.get("scope_group"),
                    "row_number": operator.get("row_number"),
                    "source_row_index": operator.get("source_row_index"),
                    "legal_name": operator.get("legal_name"),
                    "aliases": list(operator.get("aliases") or []),
                    "trading_names": list(operator.get("trading_names") or []),
                    "former_names": list(operator.get("former_names") or []),
                    "licence_types": licence_types,
                    "licence_type_keys": list(operator.get("licence_type_keys") or []),
                    "licences": licences,
                    "licence_numbers": licence_numbers,
                    "brand_names": list(operator.get("brand_names") or []),
                    "whitelabel_names": list(operator.get("whitelabel_names") or []),
                    "whitelabel_note": operator.get("whitelabel_note"),
                    "brands_by_entity": list(operator.get("brands_by_entity") or []),
                    "approved_brands_pdf_url": operator.get("approved_brands_pdf_url"),
                    "approved_brands_document_status": operator.get(
                        "approved_brands_document_status"
                    ),
                    "approved_brands_document_reason": operator.get(
                        "approved_brands_document_reason"
                    ),
                    "pdf_document_title": operator.get("pdf_document_title"),
                    "pdf_document_entities": list(
                        operator.get("pdf_document_entities") or []
                    ),
                    "address": operator.get("address"),
                    "telephone": operator.get("telephone"),
                    "websites": list(operator.get("websites") or []),
                    "domain_names": list(operator.get("domain_names") or []),
                    "website_status": operator.get("website_status"),
                    "content_as_from_text": operator.get("content_as_from_text"),
                    "content_as_from_date": operator.get("content_as_from_date"),
                    "effective_note_raw": operator.get("effective_note_raw"),
                    "effective_date": operator.get("effective_date"),
                    "filter": index.get("filter") or {},
                    "source_comparison_review_required": bool(
                        operator.get("review_required")
                    ),
                    "review_reasons": list(operator.get("review_reasons") or []),
                }
                record = make_license_record(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    holder_name=str(operator.get("operator_name") or ""),
                    license_number=(
                        licence_numbers[0] if licence_numbers else None
                    ),
                    license_type="; ".join(
                        dict.fromkeys(value for value in licence_types if value)
                    ),
                    status="listed",
                    activities=list(
                        dict.fromkeys(value for value in licence_types if value)
                    ),
                    domains=list(operator.get("domain_names") or []),
                    brand_names=list(operator.get("brand_names") or []),
                    issue_date=None,
                    expiry_date=None,
                    source_url=(
                        operator.get("approved_brands_pdf_url")
                        or operator.get("source_url")
                        or self.source_url
                    ),
                    entity_match_basis=(
                        "domain" if domain_match else "company_name"
                    ),
                    metadata=metadata,
                )
                if operator.get("review_required"):
                    record["review_required"] = True
                records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (GibraltarSourceUnavailable, GibraltarValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


GibraltarGamblingDivisionAdapter = GibraltarAdapter
GibraltarGDAdapter = GibraltarAdapter
GIAdapter = GibraltarAdapter


# ---------------------------------------------------------------------------
# Revenue Service of Georgia (GE): gambling business permits register API
# ---------------------------------------------------------------------------

GEORGIA_REGISTER_URL = "https://www.rs.ge/GamblingBusiness"


def _georgia_compact_name(value: Any) -> str:
    text = unicodedata.normalize("NFC", str(value or "")).casefold()
    return re.sub(r"[_\W]+", "", text, flags=re.UNICODE)


def _georgia_names_match(
    candidate_names: Sequence[str], target_names: Sequence[str]
) -> bool:
    candidates = [
        _georgia_compact_name(item)
        for item in candidate_names
        if _georgia_compact_name(item)
    ]
    if not candidates:
        return False
    for target in target_names:
        target_compact = _georgia_compact_name(target)
        if not target_compact:
            continue
        for candidate in candidates:
            if candidate == target_compact:
                return True
            shorter, longer = (
                (candidate, target_compact)
                if len(candidate) <= len(target_compact)
                else (target_compact, candidate)
            )
            if (
                len(shorter) >= 6
                and len(shorter) / max(1, len(longer)) >= 0.75
                and shorter in longer
            ):
                return True
    return False


_GEORGIA_ID_RE = re.compile(r"(?<!\d)(\d{9,11})(?!\d)")


def _georgia_candidate_names(company_names: Sequence[str]) -> List[str]:
    """Expand legal names with identifiers and explicitly quoted aliases."""
    names: List[str] = []
    for raw in company_names:
        text = str(raw or "").strip()
        if not text:
            continue
        names.append(text)
        for inner in re.findall(r"[\"«“]([^\"»”]+)[\"»”]", text):
            names.append(inner.strip())
        alias = re.search(
            r"(?:georgian|ქართული)\s*:\s*([^,;)]+)", text, re.I
        )
        if alias:
            names.append(alias.group(1).strip().strip('"«»“”'))
    return [name for name in names if name]


def _georgia_candidate_ids(company_names: Sequence[str]) -> set:
    ids = set()
    for raw in company_names:
        for token in _GEORGIA_ID_RE.findall(str(raw or "")):
            ids.add(token)
    return ids


class GeorgiaAdapter:
    source_id = "georgia_revenue_service"
    source_name = "Revenue Service of Georgia (Gambling Business Permits Registry)"
    jurisdiction = "Georgia"
    source_url = GEORGIA_REGISTER_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        html: Optional[str] = None,
        rows: Optional[Sequence[Dict[str, Any]]] = None,
        api_response: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .georgia_register import (
            API_FIELDS,
            SourceUnavailable as GeorgiaSourceUnavailable,
            ValidationError as GeorgiaValidationError,
            fetch_georgia_payload,
            parse_georgia_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None:
                if html is not None or rows is not None or api_response is not None:
                    page_html = html or (
                        "<html><head><title>GamblingBusiness</title></head>"
                        "<body><div id='jsGridGamblingBusiness'></div></body></html>"
                    )
                    if api_response is not None:
                        api_obj = api_response
                    elif rows is not None:
                        api_obj = {
                            "fields": list(API_FIELDS),
                            "rows": list(rows),
                            "summary_count": len(rows),
                        }
                    else:
                        api_obj = {}
                    full_payload = {
                        "source_url": self.source_url,
                        "page": {"url": self.source_url, "html": page_html},
                        "api": api_obj,
                    }
                else:
                    try:
                        full_payload = fetch_georgia_payload(
                            source_url=self.source_url,
                            timeout=timeout,
                        )
                    except GeorgiaSourceUnavailable as exc:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason=str(exc),
                        )
            try:
                index = parse_georgia_register_payload(full_payload)
            except (GeorgiaSourceUnavailable, GeorgiaValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            target_ids = _georgia_candidate_ids(company_names)
            match_names = _georgia_candidate_names(company_names)
            records: List[Dict[str, Any]] = []
            for operator in index.get("operators") or []:
                company_id = str(operator.get("company_id") or "")
                id_match = bool(company_id and company_id in target_ids)
                candidate_names = [
                    operator.get("operator_name") or "",
                    operator.get("holder_name") or "",
                    operator.get("name_without_legal_form") or "",
                    *(operator.get("operator_name_variants") or []),
                ]
                name_match = _georgia_names_match(
                    candidate_names, match_names
                ) or names_match(candidate_names, match_names)
                if not (id_match or name_match):
                    continue
                matched_by = "company_id" if id_match else "company_name"
                for licence in operator.get("licences") or []:
                    metadata = {
                        "licence_id": licence.get("licence_id"),
                        "operator_id": operator.get("operator_id"),
                        "company_id": company_id,
                        "company_id_type": operator.get("company_id_type"),
                        "legal_form_raw": operator.get("legal_form_raw"),
                        "legal_form": operator.get("legal_form"),
                        "legal_form_english": operator.get("legal_form_english"),
                        "name_without_legal_form": operator.get("name_without_legal_form"),
                        "permit_class_raw": licence.get("permit_class_raw"),
                        "permit_class_key": licence.get("permit_class_key"),
                        "permit_class_english": licence.get("permit_class_english"),
                        "permit_class_scope": licence.get("permit_class_scope"),
                        "permit_class_category": licence.get("permit_class_category"),
                        "permit_number": licence.get("permit_number"),
                        "permit_number_prefix": licence.get("permit_number_prefix"),
                        "permit_number_sequence": licence.get("permit_number_sequence"),
                        "term_start_date": licence.get("term_start_date"),
                        "term_start_date_raw": licence.get("term_start_date_raw"),
                        "term_end_date": licence.get("term_end_date"),
                        "term_end_date_raw": licence.get("term_end_date_raw"),
                        "term_years": licence.get("term_years"),
                        "address": licence.get("address"),
                        "permit_count": operator.get("permit_count"),
                        "permit_numbers": list(operator.get("permit_numbers") or []),
                        "matched_by": matched_by,
                        "filter": index.get("filter") or {},
                        "source_comparison_review_required": bool(
                            licence.get("review_required")
                            or operator.get("review_required")
                        ),
                        "review_reasons": list(
                            licence.get("review_reasons") or []
                        ),
                    }
                    record = make_license_record(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        holder_name=str(operator.get("operator_name") or ""),
                        license_number=licence.get("permit_number"),
                        license_type=str(
                            licence.get("permit_class_raw")
                            or licence.get("permit_class_english")
                            or ""
                        ),
                        activities=[
                            value for value in [
                                licence.get("permit_class_english"),
                                licence.get("permit_class_raw"),
                            ] if value
                        ],
                        status=str(licence.get("status") or "listed"),
                        domains=[],
                        brand_names=[],
                        issue_date=licence.get("term_start_date"),
                        expiry_date=licence.get("term_end_date"),
                        source_url=self.source_url,
                        entity_match_basis="company_name",
                        metadata=metadata,
                    )
                    if licence.get("review_required") or operator.get(
                        "review_required"
                    ):
                        record["review_required"] = True
                    records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (GeorgiaSourceUnavailable, GeorgiaValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


GeorgiaRevenueServiceAdapter = GeorgiaAdapter
GeorgiaRSAdapter = GeorgiaAdapter
GEAdapter = GeorgiaAdapter


# ---------------------------------------------------------------------------
# PlayCity Ukraine (UA): online casino, poker and bookmaking licence register
# ---------------------------------------------------------------------------

UKRAINE_PLAY_CITY_URL = "https://playcity.gov.ua/"


def _ukraine_compact_name(value: Any) -> str:
    text = unicodedata.normalize("NFC", str(value or "")).casefold()
    return re.sub(r"[_\W]+", "", text, flags=re.UNICODE)


def _ukraine_names_match(
    candidate_names: Sequence[str], target_names: Sequence[str]
) -> bool:
    candidates = [
        _ukraine_compact_name(item)
        for item in candidate_names
        if _ukraine_compact_name(item)
    ]
    if not candidates:
        return False
    for target in target_names:
        target_compact = _ukraine_compact_name(target)
        if not target_compact or len(target_compact) < 4:
            continue
        for candidate in candidates:
            if candidate == target_compact:
                return True
            shorter, longer = (
                (candidate, target_compact)
                if len(candidate) <= len(target_compact)
                else (target_compact, candidate)
            )
            if (
                len(shorter) >= 6
                and len(shorter) / max(1, len(longer)) >= 0.75
                and shorter in longer
            ):
                return True
    return False


class UkraineAdapter:
    source_id = "ukraine_playcity"
    source_name = "PlayCity — State Agency of Ukraine for Control over Gambling and Lotteries"
    jurisdiction = "Ukraine"
    source_url = UKRAINE_PLAY_CITY_URL

    def collect(
        self,
        domain: str,
        company_names: Sequence[str] = (),
        *,
        timeout: int = 60,
        page_html: Optional[str] = None,
        text: Optional[str] = None,
        pdf_bytes: Optional[bytes] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .ukraine_register import (
            PLAY_CITY_URL,
            SourceUnavailable as UkraineSourceUnavailable,
            ValidationError as UkraineValidationError,
            fetch_ukraine_payload,
            parse_ukraine_register_payload,
        )
        warnings: List[str] = []
        try:
            full_payload = payload
            if full_payload is None:
                if page_html is not None or text is not None or pdf_bytes is not None:
                    register_link_url = (
                        "https://drive.google.com/file/d/"
                        "1nJZ74uzmWzxZsERaVv29QsEYURWweAAk/view"
                    )
                    homepage_html = page_html or (
                        "<!doctype html><html><head>"
                        "<title>Державне агентство України ПлейСіті</title>"
                        "</head><body>"
                        "<p>Шукайте інформацію про ліцензії у реєстрі</p>"
                        f'<a href="{register_link_url}">Переглянути інформацію</a>'
                        "</body></html>"
                    )
                    document: Dict[str, Any] = {"url": register_link_url}
                    if text is not None:
                        document["text"] = text
                    if pdf_bytes is not None:
                        document["pdf_bytes"] = pdf_bytes
                    full_payload = {
                        "source_url": self.source_url,
                        "page": {"url": self.source_url, "html": homepage_html},
                        "document": document,
                    }
                else:
                    try:
                        full_payload = fetch_ukraine_payload(
                            source_url=self.source_url,
                            timeout=timeout,
                        )
                    except UkraineSourceUnavailable as exc:
                        return adapter_result(
                            source_id=self.source_id,
                            source_name=self.source_name,
                            jurisdiction=self.jurisdiction,
                            source_url=self.source_url,
                            status="unavailable",
                            reason=str(exc),
                        )
            try:
                index = parse_ukraine_register_payload(full_payload)
            except (UkraineSourceUnavailable, UkraineValidationError) as exc:
                return adapter_result(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    jurisdiction=self.jurisdiction,
                    source_url=self.source_url,
                    status="unavailable",
                    reason=str(exc),
                )
            warnings.extend(index.get("warnings") or [])
            target_ids = {
                str(name).strip() for name in company_names
                if str(name).strip().isdigit()
            }
            records: List[Dict[str, Any]] = []
            for operator in index.get("operators") or []:
                company_id = str(operator.get("company_id") or "")
                id_match = bool(company_id and company_id in target_ids)
                candidate_names = [
                    operator.get("operator_name") or "",
                    operator.get("holder_name") or "",
                    *(operator.get("operator_name_variants") or []),
                    *(operator.get("brand_names") or []),
                ]
                name_match = _ukraine_names_match(
                    candidate_names, company_names
                ) or names_match(candidate_names, company_names)
                domain_match = domain_matches(
                    operator.get("domain_names") or [], domain
                )
                if not (id_match or name_match or domain_match):
                    continue
                matched_by = (
                    "company_id" if id_match else (
                        "domain" if domain_match else "company_name"
                    )
                )
                for licence in operator.get("licences") or []:
                    metadata = {
                        "licence_id": licence.get("licence_id"),
                        "operator_id": operator.get("operator_id"),
                        "company_id": company_id,
                        "company_id_type": operator.get("company_id_type"),
                        "legal_form_raw": operator.get("legal_form_raw"),
                        "legal_form": operator.get("legal_form"),
                        "section_key": licence.get("section_key"),
                        "section_title": licence.get("section_title"),
                        "section_heading_raw": licence.get("section_heading_raw"),
                        "row_number": licence.get("row_number"),
                        "source_row_index": licence.get("source_row_index"),
                        "location": licence.get("location"),
                        "decision_date": licence.get("decision_date"),
                        "decision_date_raw": licence.get("decision_date_raw"),
                        "decision_number": licence.get("decision_number"),
                        "issuing_decision": licence.get("issuing_decision"),
                        "decisions": list(licence.get("decisions") or []),
                        "decision_count": licence.get("decision_count"),
                        "issue_date": licence.get("issue_date"),
                        "issue_date_raw": licence.get("issue_date_raw"),
                        "issue_dates": list(licence.get("issue_dates") or []),
                        "status": licence.get("status"),
                        "status_text": licence.get("status_text"),
                        "status_wording": licence.get("status_wording"),
                        "status_wording_segments": list(
                            licence.get("status_wording_segments") or []
                        ),
                        "original_wording": licence.get("original_wording"),
                        "raw_row_text": licence.get("raw_row_text"),
                        "brand_names": list(licence.get("brand_names") or []),
                        "websites": list(licence.get("websites") or []),
                        "domain_names": list(licence.get("domain_names") or []),
                        "source_document_url": licence.get("source_document_url"),
                        "matched_by": matched_by,
                        "filter": index.get("filter") or {},
                        "source_comparison_review_required": bool(
                            licence.get("review_required")
                            or operator.get("review_required")
                        ),
                        "review_reasons": list(
                            licence.get("review_reasons") or []
                        ),
                    }
                    record = make_license_record(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        jurisdiction=self.jurisdiction,
                        holder_name=str(operator.get("operator_name") or ""),
                        license_number=None,
                        license_type=str(
                            licence.get("section_title")
                            or licence.get("section_heading_raw")
                            or ""
                        ),
                        activities=[
                            value for value in [
                                licence.get("section_title"),
                                licence.get("section_heading_raw"),
                            ] if value
                        ],
                        status=str(licence.get("status") or "listed"),
                        domains=list(licence.get("domain_names") or []),
                        brand_names=list(licence.get("brand_names") or []),
                        issue_date=licence.get("issue_date"),
                        expiry_date=None,
                        source_url=PLAY_CITY_URL,
                        entity_match_basis=matched_by,
                        metadata=metadata,
                    )
                    if licence.get("review_required") or operator.get(
                        "review_required"
                    ):
                        record["review_required"] = True
                    records.append(record)
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="completed" if records else "no_match",
                records=records,
                warnings=warnings,
            )
        except (UkraineSourceUnavailable, UkraineValidationError) as exc:
            return adapter_result(
                source_id=self.source_id,
                source_name=self.source_name,
                jurisdiction=self.jurisdiction,
                source_url=self.source_url,
                status="unavailable",
                reason=str(exc),
            )


UkrainePlaycityAdapter = UkraineAdapter
UkrainePlayCityAdapter = UkraineAdapter
PlayCityAdapter = UkraineAdapter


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
        TobiqueAdapter(),
        IOMAdapter(),
        OntarioAdapter(),
        SwedenAdapter(),
        SpainAdapter(),
        BelgiumAdapter(),
        GermanyAdapter(),
        ColombiaAdapter(),
        PhilippinesAdapter(),
        GibraltarAdapter(),
        GeorgiaAdapter(),
        UkraineAdapter(),
        EstoniaAdapter(),
    ]
