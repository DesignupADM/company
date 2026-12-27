"""UK Gambling Commission (UKGC) full-register scraper and local index.

Follows ``igaming-licence-sources.md`` for the UKGC direction:

* Download the official daily ZIP of business-licence CSV datasets.
* Join businesses, licence activities, trading names, domains and addresses by
  Account Number.
* Preserve white-label flags (UKGC publishes domain status ``White Label``).
* Stage and validate every run before publishing; failures leave the previous
  published snapshot intact.
* Keep run ID, original URL, UTC retrieval time, content hash, parser version
  and snapshot reference in a manifest.
* Repeated identical reads update the last-observation time without creating
  duplicate snapshots.

Outputs under ``data/regulatory/ukgc/`` (override with ``--output-root``):

``latest.json``
    Manifest of the currently published snapshot.
``snapshots/<snapshot_id>/ukgc_register.json``
    Full joined register index.
``snapshots/<snapshot_id>/ukgc_register.txt``
    Human-readable full listing.
``snapshots/<snapshot_id>/manifest.json``
    Per-snapshot manifest copy.
``failed/<run_id>.json``
    Validation/parse failures (previous snapshot stays published).
``runs.jsonl``
    Append-only run log.
"""
from __future__ import annotations

from Intelligence.bunny_storage import PROJECT_ROOT, upload_paths

import argparse
import csv
import hashlib
import io
import json
import os
import shutil
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

INDEX_SCHEMA = "ukgc_register/1"
MANIFEST_SCHEMA = "ukgc_refresh_manifest/1"
PARSER_VERSION = "ukgc_register_parser/1"

UKGC_ZIP_URL = "https://www.gamblingcommission.gov.uk/downloads/business-licence-data.zip"
UKGC_REGISTER_URL = "https://www.gamblingcommission.gov.uk/public-register/businesses/download"
UKGC_DETAIL_URL = "https://gamblingcommission.gov.uk/public-register/business/detail/{account}"
USER_AGENT = "PromofyIntelligence/1.0 (+public regulatory register reader)"
DEFAULT_OUTPUT_ROOT = Path("data/regulatory/ukgc")
DEFAULT_MAX_DROP_RATIO = 0.2

# Required tables and headers from the official business-licence-data.zip.
_REQUIRED_TABLES: Dict[str, Tuple[str, ...]] = {
    "businesses": ("Account Number", "Licence Account Name"),
    "licences": ("Account Number", "Licence Number", "Status", "Type", "Activity"),
    "domain-names": ("Account Number", "Domain Name", "Status"),
    "trading-names": ("Account Number", "Trading Name", "Status"),
}
_OPTIONAL_TABLES: Dict[str, Tuple[str, ...]] = {
    "addresses": ("Account Number",),
}


class SourceUnavailable(RuntimeError):
    """Raised when the UKGC download cannot be fetched or unpacked."""


class ValidationError(RuntimeError):
    """Raised when a staged snapshot fails pre-publish validation."""


def _now_utc(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _date_only(value: Any) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:10] if len(text) >= 10 and text[4:5] == "-" else text[:40]


def _normalize_host_fields(raw: Any) -> Tuple[str, str, str, str]:
    """Return (raw, host, match_domain, path) preserving subdomains.

    ``host`` keeps subdomains (including ``www.``) after lowercasing and IDNA
    encoding; ``match_domain`` strips a leading ``www.`` for convenience.
    Some UKGC rows publish a path on the domain (for example a lottery page),
    which is kept in ``path`` instead of being dropped. The original published
    value is preserved in ``raw``.
    """
    raw_text = str(raw or "").strip()
    if not raw_text:
        return "", "", "", ""
    candidate = raw_text
    if "://" not in candidate:
        candidate = "http://" + candidate
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname or ""
        path = parsed.path or ""
    except ValueError:
        hostname = ""
        path = ""
    host = hostname.lower().rstrip(".")
    if host and any(ord(ch) > 127 for ch in host):
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    match_domain = host[4:] if host.startswith("www.") else host
    path = path.rstrip("/") or ""
    return raw_text, host, match_domain, path


def _table_key(name: str) -> str:
    base = name.rsplit("/", 1)[-1].casefold()
    for fragment in (
        "domain-names",
        "trading-names",
        "businesses",
        "licences",
        "addresses",
    ):
        if fragment in base:
            return fragment
    return base


def _read_csv_tables(payload: bytes) -> Tuple[Dict[str, List[Dict[str, str]]], Dict[str, List[str]], List[str]]:
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise SourceUnavailable("empty_registry_payload")
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except Exception as exc:  # noqa: BLE001
        raise SourceUnavailable("invalid_registry_zip") from exc

    tables: Dict[str, List[Dict[str, str]]] = {}
    headers: Dict[str, List[str]] = {}
    warnings: List[str] = []
    with archive:
        for name in archive.namelist():
            if not name.lower().endswith(".csv"):
                continue
            key = _table_key(name)
            try:
                text = archive.read(name).decode("utf-8-sig", errors="replace")
            except Exception:  # noqa: BLE001
                warnings.append(f"unreadable_table:{key}")
                continue
            reader = csv.DictReader(io.StringIO(text))
            headers[key] = list(reader.fieldnames or [])
            tables[key] = [dict(row) for row in reader]

    for key, needed in _REQUIRED_TABLES.items():
        if key not in tables:
            raise ValidationError(f"missing_required_table:{key}")
        missing = [column for column in needed if column not in headers.get(key, [])]
        if missing:
            raise ValidationError(f"missing_headers:{key}:{','.join(missing)}")
    for key, needed in _OPTIONAL_TABLES.items():
        if key not in tables:
            warnings.append(f"optional_table_missing:{key}")
            continue
        missing = [column for column in needed if column not in headers.get(key, [])]
        if missing:
            warnings.append(f"optional_table_headers_missing:{key}:{','.join(missing)}")
    return tables, headers, warnings


def parse_ukgc_register(payload: bytes) -> Dict[str, Any]:
    """Parse a full UKGC ``business-licence-data.zip`` into a joined index."""
    tables, headers, warnings = _read_csv_tables(payload)

    businesses_rows = tables.get("businesses", [])
    licences_rows = tables.get("licences", [])
    domains_rows = tables.get("domain-names", [])
    trading_rows = tables.get("trading-names", [])
    address_rows = tables.get("addresses", [])

    if not businesses_rows:
        raise ValidationError("empty_table:businesses")
    if not licences_rows:
        raise ValidationError("empty_table:licences")

    business_names: Dict[str, str] = {}
    for row in businesses_rows:
        account = str(row.get("Account Number") or "").strip()
        if not account:
            raise ValidationError("empty_identifier:businesses:Account Number")
        business_names[account] = str(row.get("Licence Account Name") or "").strip()

    addresses_by_account: Dict[str, List[Dict[str, str]]] = {}
    for row in address_rows:
        account = str(row.get("Account Number") or "").strip()
        if not account:
            continue
        addresses_by_account.setdefault(account, []).append({
            "address_line_1": str(row.get("Address Line 1") or "").strip(),
            "address_line_2": str(row.get("Address Line 2") or "").strip(),
            "city": str(row.get("City") or "").strip(),
            "postcode": str(row.get("Postcode") or "").strip(),
            "country": str(row.get("Country") or "").strip(),
        })

    trading_by_account: Dict[str, List[Dict[str, str]]] = {}
    for row in trading_rows:
        account = str(row.get("Account Number") or "").strip()
        name = str(row.get("Trading Name") or "").strip()
        if not account or not name:
            continue
        trading_by_account.setdefault(account, []).append({
            "trading_name": name,
            "status": str(row.get("Status") or "").strip(),
        })

    domains_by_account: Dict[str, List[Dict[str, Any]]] = {}
    domain_seen: Dict[str, set] = {}
    for row in domains_rows:
        account = str(row.get("Account Number") or "").strip()
        if not account:
            continue
        raw_value, host, match_domain, path = _normalize_host_fields(row.get("Domain Name"))
        if not host:
            continue
        status = str(row.get("Status") or "").strip()
        key = (host, path, status.casefold())
        seen = domain_seen.setdefault(account, set())
        if key in seen:
            continue
        seen.add(key)
        domains_by_account.setdefault(account, []).append({
            "raw": raw_value,
            "host": host,
            "domain": match_domain,
            "path": path,
            "status": status,
            "is_white_label": status.casefold() == "white label",
        })

    licences_by_account: Dict[str, List[Dict[str, Any]]] = {}
    licence_rows_total = 0
    activity_rows_total = 0
    for row in licences_rows:
        account = str(row.get("Account Number") or "").strip()
        licence_number = str(row.get("Licence Number") or "").strip()
        if not account:
            raise ValidationError("empty_identifier:licences:Account Number")
        if not licence_number:
            raise ValidationError("empty_identifier:licences:Licence Number")
        licence_rows_total += 1
        activity = {
            "activity": str(row.get("Activity") or "").strip(),
            "start_date": _date_only(row.get("Start Date")),
            "end_date": _date_only(row.get("End Date")),
        }
        activity_rows_total += 1
        account_licences = licences_by_account.setdefault(account, [])
        existing = next(
            (item for item in account_licences if item["licence_number"] == licence_number),
            None,
        )
        if existing is None:
            account_licences.append({
                "licence_number": licence_number,
                "status": str(row.get("Status") or "").strip(),
                "type": str(row.get("Type") or "").strip(),
                "activities": [activity],
                "source_url": UKGC_DETAIL_URL.format(account=account),
            })
        else:
            status = str(row.get("Status") or "").strip()
            licence_type = str(row.get("Type") or "").strip()
            # Preserve any discrepancy rather than silently overwriting it.
            if status and existing["status"] != status:
                existing.setdefault("status_variants", [existing["status"]])
                if status not in existing["status_variants"]:
                    existing["status_variants"].append(status)
            if licence_type and existing["type"] != licence_type:
                existing.setdefault("type_variants", [existing["type"]])
                if licence_type not in existing["type_variants"]:
                    existing["type_variants"].append(licence_type)
            existing["activities"].append(activity)

    all_accounts = sorted(
        set(business_names) | set(licences_by_account) | set(domains_by_account) | set(trading_by_account),
        key=lambda acct: (business_names.get(acct, "").casefold(), acct),
    )

    businesses: List[Dict[str, Any]] = []
    white_label_accounts: List[str] = []
    counts: Dict[str, int] = {
        "businesses": len(all_accounts),
        "business_rows": len(businesses_rows),
        "licence_rows": licence_rows_total,
        "unique_licences": sum(len(items) for items in licences_by_account.values()),
        "licence_activities": activity_rows_total,
        "domains": sum(len(items) for items in domains_by_account.values()),
        "active_domains": 0,
        "inactive_domains": 0,
        "white_label_domains": 0,
        "accounts_with_white_label_domains": 0,
        "trading_names": sum(len(items) for items in trading_by_account.values()),
        "addresses": sum(len(items) for items in addresses_by_account.values()),
    }

    for account in all_accounts:
        domains = sorted(
            domains_by_account.get(account, []),
            key=lambda item: (item["host"], item["path"], item["status"]),
        )
        active = sum(1 for item in domains if item["status"].casefold() == "active")
        inactive = sum(1 for item in domains if item["status"].casefold() == "inactive")
        white_label = sum(1 for item in domains if item["is_white_label"])
        counts["active_domains"] += active
        counts["inactive_domains"] += inactive
        counts["white_label_domains"] += white_label
        if white_label:
            white_label_accounts.append(account)
        businesses.append({
            "account_number": account,
            "licence_account_name": business_names.get(account, ""),
            "source_url": UKGC_DETAIL_URL.format(account=account),
            "addresses": addresses_by_account.get(account, []),
            "trading_names": trading_by_account.get(account, []),
            "domains": domains,
            "white_label_domains": [item["domain"] for item in domains if item["is_white_label"]],
            "licences": licences_by_account.get(account, []),
        })

    counts["accounts_with_white_label_domains"] = len(white_label_accounts)

    return {
        "schema": INDEX_SCHEMA,
        "source_id": "ukgc",
        "source_name": "Gambling Commission (UKGC)",
        "jurisdiction": "United Kingdom (Great Britain)",
        "source_url": UKGC_ZIP_URL,
        "register_url": UKGC_REGISTER_URL,
        "parser_version": PARSER_VERSION,
        "counts": counts,
        "white_label_accounts": sorted(white_label_accounts, key=lambda acct: (business_names.get(acct, "").casefold(), acct)),
        "notes": [
            "Domains are published at account level by UKGC; do not assign a domain to a specific activity without checking product scope on the licence activities.",
            "White-label flags are preserved from the UKGC domain status value 'White Label'.",
            "Repeated identical snapshots must update last_observed_at without duplicating records.",
        ],
        "tables": {
            "headers": {key: list(value) for key, value in sorted(headers.items())},
            "businesses": len(businesses_rows),
            "licences": len(licences_rows),
            "domains": len(domains_rows),
            "trading_names": len(trading_rows),
            "addresses": len(address_rows),
        },
        "warnings": sorted(set(warnings)),
        "businesses": businesses,
    }


def _counts_for_drop_check(index: Dict[str, Any]) -> Dict[str, int]:
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    keys = (
        "businesses",
        "unique_licences",
        "licence_activities",
        "domains",
        "white_label_domains",
        "trading_names",
    )
    return {key: int(counts.get(key) or 0) for key in keys}


def validate_ukgc_register(
    index: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
    *,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
) -> List[str]:
    """Validate a parsed index against structural rules and the last snapshot.

    Raises ``ValidationError`` on failure; returns non-fatal warnings otherwise.
    """
    if not isinstance(index, dict) or not isinstance(index.get("businesses"), list):
        raise ValidationError("invalid_index_shape")
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    if int(counts.get("businesses") or 0) <= 0:
        raise ValidationError("empty_index:businesses")
    if int(counts.get("unique_licences") or 0) <= 0:
        raise ValidationError("empty_index:licences")
    if not index.get("tables", {}).get("headers"):
        raise ValidationError("missing_table_headers")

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


def _domain_changes(previous: Dict[str, Any], current: Dict[str, Any]) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    def domain_map(index: Dict[str, Any]) -> Dict[Tuple[str, str, str], str]:
        result: Dict[Tuple[str, str, str], str] = {}
        for business in index.get("businesses") or []:
            account = str(business.get("account_number") or "")
            for domain in business.get("domains") or []:
                result[(
                    account,
                    str(domain.get("host") or domain.get("domain") or ""),
                    str(domain.get("path") or ""),
                )] = str(domain.get("status") or "")
        return result

    prev_map = domain_map(previous)
    new_map = domain_map(current)
    added = sorted(
        f"{account}:{host}{path}" for (account, host, path) in (set(new_map) - set(prev_map))
    )
    removed = sorted(
        f"{account}:{host}{path}" for (account, host, path) in (set(prev_map) - set(new_map))
    )
    changed = []
    for key in sorted(set(prev_map) & set(new_map)):
        if prev_map[key] != new_map[key]:
            changed.append({
                "account_number": key[0],
                "domain": key[1],
                "path": key[2],
                "from": prev_map[key],
                "to": new_map[key],
            })
    return added, removed, changed


def _licence_map(index: Dict[str, Any]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    result: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for business in index.get("businesses") or []:
        account = str(business.get("account_number") or "")
        for licence in business.get("licences") or []:
            key = (account, str(licence.get("licence_number") or ""))
            result[key] = {
                "status": str(licence.get("status") or ""),
                "type": str(licence.get("type") or ""),
                "activities": [
                    (
                        str(activity.get("activity") or ""),
                        activity.get("start_date"),
                        activity.get("end_date"),
                    )
                    for activity in (licence.get("activities") or [])
                ],
            }
    return result


def compute_register_changes(previous: Optional[Dict[str, Any]], current: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(previous, dict):
        return {"has_previous": False}
    prev_businesses = {
        str(item.get("account_number") or "") for item in (previous.get("businesses") or [])
    }
    new_businesses = {
        str(item.get("account_number") or "") for item in (current.get("businesses") or [])
    }
    prev_licences = _licence_map(previous)
    new_licences = _licence_map(current)
    domains_added, domains_removed, domain_status_changes = _domain_changes(previous, current)
    status_changes = []
    for key in sorted(set(prev_licences) & set(new_licences)):
        if prev_licences[key]["status"] != new_licences[key]["status"]:
            status_changes.append({
                "account_number": key[0],
                "licence_number": key[1],
                "from": prev_licences[key]["status"],
                "to": new_licences[key]["status"],
            })
    activity_changes = []
    for key in sorted(set(prev_licences) & set(new_licences)):
        if prev_licences[key]["activities"] != new_licences[key]["activities"]:
            activity_changes.append({
                "account_number": key[0],
                "licence_number": key[1],
            })
    prev_counts = _counts_for_drop_check(previous)
    new_counts = _counts_for_drop_check(current)
    return {
        "has_previous": True,
        "counts_delta": {key: new_counts.get(key, 0) - prev_counts.get(key, 0) for key in new_counts},
        "businesses_added": len(new_businesses - prev_businesses),
        "businesses_removed": len(prev_businesses - new_businesses),
        "licences_added": len(set(new_licences) - set(prev_licences)),
        "licences_removed": len(set(prev_licences) - set(new_licences)),
        "licence_status_changes": status_changes[:100],
        "licence_status_change_count": len(status_changes),
        "licence_activity_changes": activity_changes[:100],
        "licence_activity_change_count": len(activity_changes),
        "domains_added": domains_added[:100],
        "domains_added_count": len(domains_added),
        "domains_removed": domains_removed[:100],
        "domains_removed_count": len(domains_removed),
        "domain_status_changes": domain_status_changes[:100],
        "domain_status_change_count": len(domain_status_changes),
    }


def render_ukgc_register_text(index: Dict[str, Any]) -> str:
    """Render the full joined UKGC index as a readable text file."""
    counts = index.get("counts") if isinstance(index.get("counts"), dict) else {}
    lines: List[str] = [
        "UK Gambling Commission (UKGC) Business Licence Register",
        f"Schema: {index.get('schema', INDEX_SCHEMA)}",
        f"Parser version: {index.get('parser_version', PARSER_VERSION)}",
        f"Source URL: {index.get('source_url', UKGC_ZIP_URL)}",
        f"Register page: {index.get('register_url', UKGC_REGISTER_URL)}",
        "Counts: " + ", ".join(f"{key}={value}" for key, value in counts.items()),
        "",
    ]
    for business in index.get("businesses") or []:
        account = business.get("account_number", "")
        lines.append(f"Account {account} | {business.get('licence_account_name', '')}")
        for licence in business.get("licences") or []:
            activities = []
            for activity in licence.get("activities") or []:
                start = activity.get("start_date") or "?"
                end = activity.get("end_date") or "open"
                activities.append(f"{activity.get('activity', '')} ({start}..{end})")
            lines.append(
                f"  Licence {licence.get('licence_number', '')} | {licence.get('status', '')} | "
                f"{licence.get('type', '')} | {'; '.join(activities)}"
            )
        for trading in business.get("trading_names") or []:
            lines.append(f"  Trading name: {trading.get('trading_name', '')} [{trading.get('status', '')}]")
        for domain in business.get("domains") or []:
            flag = " [WHITE LABEL]" if domain.get("is_white_label") else ""
            host_path = f"{domain.get('host', '')}{domain.get('path') or ''}"
            lines.append(f"  Domain: {host_path} [{domain.get('status', '')}]{flag}")
        for address in business.get("addresses") or []:
            parts = [
                address.get("address_line_1", ""),
                address.get("address_line_2", ""),
                address.get("city", ""),
                address.get("postcode", ""),
                address.get("country", ""),
            ]
            rendered = ", ".join(part for part in parts if part)
            if rendered:
                lines.append(f"  Address: {rendered}")
        lines.append("")
    warnings = index.get("warnings") or []
    if warnings:
        lines.append("Warnings: " + "; ".join(str(item) for item in warnings))
    return "\n".join(lines).rstrip() + "\n"


def _download(url: str, timeout: int = 60) -> Tuple[bytes, Dict[str, str]]:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/zip, application/octet-stream, */*",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read()
            headers = {}
            for name in ("ETag", "Last-Modified", "Content-Type", "Content-Length"):
                value = response.headers.get(name)
                if value:
                    headers[name] = str(value)
            return payload, headers
    except Exception as exc:  # noqa: BLE001 - map to fixed reason
        raise SourceUnavailable("fetch_failed") from exc


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(text, encoding="utf-8")
    os.replace(temp_path, path)


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n")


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


def refresh_ukgc_register(
    *,
    output_root: Path | str = DEFAULT_OUTPUT_ROOT,
    source_url: str = UKGC_ZIP_URL,
    zip_path: Optional[Path | str] = None,
    timeout: int = 60,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    keep_raw: bool = False,
    fetcher: Optional[Callable[[str, int], Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch, validate, and publish a full UKGC register snapshot.

    Returns a compact run summary. Raises ``SourceUnavailable``/``ValidationError``
    when the refresh fails; in that case the previous published snapshot and
    ``latest.json`` remain unchanged.
    """
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    retrieved_dt = _now_utc(now)
    retrieved_at = _iso(retrieved_dt)
    latest_path = root / "latest.json"
    previous_manifest = _load_json(latest_path)
    source_headers: Dict[str, str] = {}
    fetch_mode = "download"

    try:
        if zip_path is not None:
            fetch_mode = "local_zip"
            payload = Path(zip_path).read_bytes()
        elif fetcher is not None:
            fetch_mode = "fetcher"
            fetched = fetcher(source_url, timeout)
            if isinstance(fetched, tuple):
                payload = fetched[0]
                if len(fetched) > 1 and isinstance(fetched[1], dict):
                    source_headers = {str(k): str(v) for k, v in fetched[1].items()}
            else:
                payload = fetched
        else:
            payload, source_headers = _download(source_url, timeout)
        if not isinstance(payload, (bytes, bytearray)) or not payload:
            raise SourceUnavailable("empty_registry_payload")
    except Exception as exc:
        run_id = retrieved_dt.strftime("%Y%m%dT%H%M%SZ") + "-fetch-failed"
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": "ukgc",
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "source_url": source_url,
            "status": "failed",
            "reason": str(exc) or type(exc).__name__,
            "parser_version": PARSER_VERSION,
        }
        _record_failure(root, run_id, failure)
        _append_run_log(root, {
            "run_id": run_id,
            "retrieved_at": retrieved_at,
            "status": "failed",
            "reason": failure["reason"],
        })
        if isinstance(exc, SourceUnavailable):
            raise
        raise SourceUnavailable("fetch_failed") from exc

    payload_bytes = bytes(payload)
    content_hash = hashlib.sha256(payload_bytes).hexdigest()
    run_id = retrieved_dt.strftime("%Y%m%dT%H%M%SZ") + "-" + content_hash[:8]

    # Idempotency: identical content + parser version updates observation time.
    if (
        previous_manifest
        and previous_manifest.get("content_hash") == content_hash
        and previous_manifest.get("parser_version") == PARSER_VERSION
        and previous_manifest.get("status", "published") == "published"
        and (root / str(previous_manifest.get("files", {}).get("index_json", ""))).is_file()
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
            "parser_version": PARSER_VERSION,
            "retrieved_at": retrieved_at,
            "last_observed_at": retrieved_at,
            "observation_count": updated["observation_count"],
            "counts": updated.get("counts") or {},
        }

    previous_index: Optional[Dict[str, Any]] = None
    if previous_manifest:
        prev_path = previous_manifest.get("files", {}).get("index_json")
        if prev_path:
            previous_index = _load_json(root / str(prev_path))

    try:
        index = parse_ukgc_register(payload_bytes)
        validation_warnings = validate_ukgc_register(
            index, previous_index, max_drop_ratio=max_drop_ratio
        )
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        failure = {
            "schema": MANIFEST_SCHEMA,
            "source_id": "ukgc",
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
        if isinstance(exc, (ValidationError, SourceUnavailable)):
            raise
        raise ValidationError(reason) from exc

    index["warnings"] = sorted(set(index.get("warnings") or []) | set(validation_warnings or []))
    changes = compute_register_changes(previous_index, index)
    snapshot_id = run_id
    snapshots_dir = root / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    if (snapshots_dir / snapshot_id).exists():
        # Same-second collision with a different hash prefix is very unlikely;
        # keep both snapshots rather than overwriting history.
        suffix = 2
        while (snapshots_dir / f"{snapshot_id}-{suffix}").exists():
            suffix += 1
        snapshot_id = f"{snapshot_id}-{suffix}"
    snapshot_ref = f"snapshots/{snapshot_id}"
    index_rel = f"{snapshot_ref}/ukgc_register.json"
    txt_rel = f"{snapshot_ref}/ukgc_register.txt"
    manifest_rel = f"{snapshot_ref}/manifest.json"

    first_published_at = (
        (previous_manifest or {}).get("first_published_at") or retrieved_at
        if changes.get("has_previous")
        else retrieved_at
    )
    manifest: Dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "source_id": "ukgc",
        "source_name": "Gambling Commission (UKGC)",
        "jurisdiction": "United Kingdom (Great Britain)",
        "source_url": source_url,
        "register_url": UKGC_REGISTER_URL,
        "run_id": run_id,
        "snapshot_id": snapshot_id,
        "snapshot_ref": snapshot_ref,
        "retrieved_at": retrieved_at,
        "first_published_at": first_published_at,
        "last_observed_at": retrieved_at,
        "observation_count": 1,
        "content_hash": content_hash,
        "content_hash_algorithm": "sha256",
        "parser_version": PARSER_VERSION,
        "fetch_mode": fetch_mode,
        "source_headers": source_headers,
        "status": "published",
        "previous_snapshot": (previous_manifest or {}).get("snapshot_id"),
        "files": {
            "index_json": index_rel,
            "index_txt": txt_rel,
            "manifest": manifest_rel,
            "raw_zip": f"{snapshot_ref}/source.zip" if keep_raw else None,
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
        _atomic_write_json(staging_dir / "ukgc_register.json", index)
        _atomic_write_text(staging_dir / "ukgc_register.txt", render_ukgc_register_text(index))
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        if keep_raw:
            (staging_dir / "source.zip").write_bytes(payload_bytes)
        # Verify staged artifacts parse back before publishing.
        staged_index = _load_json(staging_dir / "ukgc_register.json")
        if not staged_index or len(staged_index.get("businesses") or []) != len(index["businesses"]):
            raise ValidationError("staged_artifact_verification_failed")
        shutil.move(str(staging_dir), str(snapshot_dir))
        _atomic_write_json(latest_path, manifest)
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
        description="Scrape the full UKGC business-licence register into a local dated snapshot."
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for snapshots/latest.json (default: data/regulatory/ukgc)",
    )
    parser.add_argument("--source-url", default=UKGC_ZIP_URL, help="Official ZIP download URL")
    parser.add_argument("--zip-path", default=None, help="Use a local ZIP file instead of downloading")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument(
        "--max-drop-ratio",
        type=float,
        default=DEFAULT_MAX_DROP_RATIO,
        help="Fail if a key count drops by more than this ratio vs the previous snapshot",
    )
    parser.add_argument("--keep-raw", action="store_true", help="Store the downloaded ZIP inside the snapshot")
    parser.add_argument(
        "--no-bunny",
        action="store_true",
        help="Do not upload the generated snapshot to Bunny Storage",
    )
    args = parser.parse_args(argv)
    try:
        summary = refresh_ukgc_register(
            output_root=Path(args.output_root),
            source_url=args.source_url,
            zip_path=Path(args.zip_path) if args.zip_path else None,
            timeout=args.timeout,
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
