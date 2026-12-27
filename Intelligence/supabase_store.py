"""Persist derived company intelligence reports to Supabase.

The pipeline stores only derived ``final_report.json`` content and the
``company_intelligence.txt`` narrative. Raw captures, HAR/HTML evidence,
headers, cookies and API keys stay local.

Configuration (process env or git-ignored project ``.env`` /
``company_scrapers/.env``):

    SUPABASE_URL=https://<project>.supabase.co
    SUPABASE_PUBLISHABLE_KEY=sb_publishable_...
    # optional server-side key preference:
    # SUPABASE_SECRET_KEY=sb_secret_...
    # SUPABASE_SERVICE_ROLE_KEY=...

Schema: ``supabase/schema.sql`` creates ``companies`` and
``company_reports``. Saving is idempotent per ``(domain, generated_at)`` so
re-running a sync updates the snapshot instead of duplicating it.

CLI examples::

    # Save one report
    PYTHONPATH=. python -m Intelligence.supabase_store \
        --report data/example.com/analysis/final_report.json

    # Preview all canonical operator reports without network calls
    PYTHONPATH=. python -m Intelligence.supabase_store --sync --dry-run

    # Save every data/<domain>/analysis/final_report.json
    PYTHONPATH=. python -m Intelligence.supabase_store --sync
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

SCHEMA = "supabase_company_intelligence/1"
COMPANIES_TABLE = "companies"
REPORTS_TABLE = "company_reports"
AI_SUMMARY_FILENAME = "company_intelligence.txt"


# ---------------------------------------------------------------------------
# Environment / client
# ---------------------------------------------------------------------------


def _load_env_file(env_path: Path) -> None:
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def load_project_env() -> None:
    """Load Supabase env values from git-ignored project .env files."""
    if os.environ.get("COMPANY_SCRAPERS_DISABLE_DOTENV"):
        return
    root = Path(__file__).resolve().parents[1]
    for env_path in (root / ".env", root / "company_scrapers" / ".env"):
        _load_env_file(env_path)


def get_supabase_credentials() -> Tuple[str, str]:
    """Return ``(url, key)``, preferring server-side secret keys if provided."""
    load_project_env()
    url = (os.environ.get("SUPABASE_URL") or "").strip()
    key = (
        os.environ.get("SUPABASE_SECRET_KEY")
        or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or os.environ.get("SUPABASE_PUBLISHABLE_KEY")
        or os.environ.get("SUPABASE_ANON_KEY")
        or os.environ.get("SUPABASE_KEY")
        or ""
    ).strip()
    return url, key


def is_supabase_configured() -> bool:
    url, key = get_supabase_credentials()
    return bool(url and key)


def get_supabase_client():
    """Create a Supabase client lazily.

    Raises RuntimeError with a clear message when configuration is absent.
    """
    url, key = get_supabase_credentials()
    if not url or not key:
        raise RuntimeError(
            "Supabase is not configured: set SUPABASE_URL and "
            "SUPABASE_PUBLISHABLE_KEY (or SUPABASE_SECRET_KEY)."
        )
    from supabase import create_client  # imported lazily

    return create_client(url, key)


# ---------------------------------------------------------------------------
# Report -> database rows
# ---------------------------------------------------------------------------


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _clean_domain(value: Any) -> str:
    return str(value or "").strip().lower().rstrip(".")


def _parse_generated_at(report: Dict[str, Any], fallback: Optional[datetime] = None) -> str:
    metadata = _as_dict(report.get("metadata"))
    raw = metadata.get("generated_at") or report.get("generated_at")
    if raw:
        try:
            text = str(raw).strip()
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError):
            pass
    return (fallback or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def _extract_company_name(
    report: Dict[str, Any],
    *,
    explicit_name: Optional[str] = None,
    domain: str = "",
) -> str:
    entity = _as_dict(report.get("entity_resolution"))
    primary = _as_dict(entity.get("primary_entity"))
    candidates = [
        explicit_name,
        entity.get("company_name"),
        primary.get("name"),
        report.get("company_name"),
        domain,
    ]
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text:
            return text
    return domain


def _read_ai_summary(report: Dict[str, Any], analysis_dir: Optional[Path]) -> Optional[str]:
    if analysis_dir is not None:
        path = Path(analysis_dir) / AI_SUMMARY_FILENAME
        try:
            text = path.read_text(encoding="utf-8")
            return text if text.strip() else None
        except OSError:
            pass
    text = report.get("company_intelligence")
    return text if isinstance(text, str) and text.strip() else None


def _stack_changes(igaming: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    history = _as_dict(igaming.get("history"))
    comparison = _as_dict(history.get("comparison"))
    if not comparison:
        return None
    return {
        "comparable_scopes": comparison.get("comparable_scopes", []),
        "new_components": len(comparison.get("new_components") or []),
        "state_changes": len(comparison.get("state_changes") or []),
        "no_longer_observed": len(comparison.get("no_longer_observed") or []),
    }


def build_report_summary(report: Dict[str, Any]) -> Dict[str, Any]:
    """Build compact, queryable summary columns from a final report."""
    tech = _as_dict(report.get("tech_stack"))
    igaming = _as_dict(report.get("igaming_stack"))
    contextual = _as_dict(report.get("contextual_evidence"))
    regulatory = _as_dict(report.get("regulatory"))
    exa = _as_dict(report.get("exa_research"))
    ai = _as_dict(report.get("ai_analysis"))
    entity = _as_dict(report.get("entity_resolution"))
    primary = _as_dict(entity.get("primary_entity"))
    coverage = _as_dict(report.get("coverage"))
    readiness = _as_dict(report.get("readiness"))
    provider_resolution = _as_dict(report.get("provider_resolution"))
    providers = provider_resolution.get("providers")
    provider_names = sorted(providers.keys()) if isinstance(providers, dict) else []
    igaming_summary = _as_dict(igaming.get("provider_summary"))
    return {
        "schema": SCHEMA,
        "company_name": entity.get("company_name"),
        "primary_entity": primary.get("name"),
        "detected_technologies": list(tech.get("detected_technologies") or []),
        "igaming_finding_count": len(igaming.get("findings") or []),
        "igaming_providers": sorted(igaming_summary.keys()),
        "provider_names": provider_names,
        "contextual_provider_count": len(contextual.get("provider_summary") or {}),
        "regulatory_record_count": len(regulatory.get("records") or []),
        "coverage_status": coverage.get("status"),
        "coverage_ratio": coverage.get("substantive_page_coverage"),
        "stack_changes": _stack_changes(igaming),
        "exa_status": exa.get("status"),
        "ai_status": ai.get("status"),
        "readiness_status": readiness.get("status"),
        "readiness_ready": readiness.get("ready") if isinstance(readiness.get("ready"), bool) else None,
        "analyzers_run": list(_as_dict(report.get("metadata")).get("analyzers_run") or []),
    }


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _report_sha256(report: Dict[str, Any]) -> str:
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_report_records(
    report: Dict[str, Any],
    *,
    company_name: Optional[str] = None,
    analysis_dir: Optional[Path] = None,
    source_path: Optional[Path] = None,
    generated_at_fallback: Optional[datetime] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Return ``(company_row, report_row)`` payloads ready for Supabase."""
    if not isinstance(report, dict):
        raise ValueError("report must be a JSON object")
    domain = _clean_domain(report.get("domain"))
    if not domain:
        raise ValueError("report is missing domain")

    now = datetime.now(timezone.utc).isoformat()
    generated_at = _parse_generated_at(report, fallback=generated_at_fallback)
    resolved_name = _extract_company_name(report, explicit_name=company_name, domain=domain)
    summary = build_report_summary(report)
    readiness = _as_dict(report.get("readiness"))
    coverage = _as_dict(report.get("coverage"))
    ai = _as_dict(report.get("ai_analysis"))
    primary = _as_dict(_as_dict(report.get("entity_resolution")).get("primary_entity"))
    ready = readiness.get("ready") if isinstance(readiness.get("ready"), bool) else None
    safe_report = _json_safe(report)

    company_row = {
        "domain": domain,
        "company_name": resolved_name,
        "primary_entity": primary.get("name"),
        "coverage_status": coverage.get("status"),
        "readiness_status": readiness.get("status"),
        "readiness_ready": ready,
        "latest_report_generated_at": generated_at,
        "updated_at": now,
    }
    report_row = {
        "domain": domain,
        "company_name": resolved_name,
        "generated_at": generated_at,
        "readiness_status": readiness.get("status"),
        "readiness_ready": ready,
        "ai_status": ai.get("status"),
        "ai_summary": _read_ai_summary(report, analysis_dir),
        "summary": summary,
        "report": safe_report,
        "report_sha256": _report_sha256(safe_report),
        "source_path": str(source_path) if source_path is not None else None,
        "updated_at": now,
    }
    return company_row, report_row


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _response_data(response: Any) -> List[Dict[str, Any]]:
    data = getattr(response, "data", None)
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        return [data]
    return []


def save_report_to_supabase(
    report: Dict[str, Any],
    *,
    company_name: Optional[str] = None,
    analysis_dir: Optional[Path] = None,
    source_path: Optional[Path] = None,
    client: Any = None,
    generated_at_fallback: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Upsert a final report and its company summary into Supabase.

    Returns a compact status dict; never raises for network/config failures so
    callers can keep the local pipeline successful. Configuration is checked
    before creating a client.
    """
    if client is None:
        url, key = get_supabase_credentials()
        if not url or not key:
            return {
                "status": "skipped",
                "reason": "missing_config",
                "message": "SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY are not set",
            }
        try:
            client = get_supabase_client()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Supabase client initialization failed: %s", type(exc).__name__)
            return {
                "status": "error",
                "reason": "client_init_failed",
                "error": f"{type(exc).__name__}: {exc}",
            }

    try:
        company_row, report_row = build_report_records(
            report,
            company_name=company_name,
            analysis_dir=analysis_dir,
            source_path=source_path,
            generated_at_fallback=generated_at_fallback,
        )
    except ValueError as exc:
        return {"status": "error", "reason": "invalid_report", "error": str(exc)}

    domain = company_row["domain"]
    try:
        company_response = (
            client.table(COMPANIES_TABLE)
            .upsert(company_row, on_conflict="domain")
            .execute()
        )
        company_rows = _response_data(company_response)
        company_id = company_rows[0].get("id") if company_rows else None
        if not company_id:
            lookup = (
                client.table(COMPANIES_TABLE)
                .select("id")
                .eq("domain", domain)
                .limit(1)
                .execute()
            )
            lookup_rows = _response_data(lookup)
            company_id = lookup_rows[0].get("id") if lookup_rows else None
        if not company_id:
            return {
                "status": "error",
                "reason": "company_id_missing",
                "domain": domain,
                "error": "Could not read company id after upsert",
            }

        report_row["company_id"] = company_id
        report_response = (
            client.table(REPORTS_TABLE)
            .upsert(report_row, on_conflict="domain,generated_at")
            .execute()
        )
        report_rows = _response_data(report_response)
        report_id = report_rows[0].get("id") if report_rows else None
        return {
            "status": "saved",
            "domain": domain,
            "company_id": company_id,
            "report_id": report_id,
            "generated_at": report_row["generated_at"],
            "report_sha256": report_row["report_sha256"],
        }
    except Exception as exc:  # noqa: BLE001 - persist failure must not break local pipeline
        logger.warning("Supabase save failed for %s (%s)", domain, type(exc).__name__)
        return {
            "status": "error",
            "reason": "save_failed",
            "domain": domain,
            "error": f"{type(exc).__name__}: {exc}",
        }


# ---------------------------------------------------------------------------
# Bulk sync / CLI
# ---------------------------------------------------------------------------


def discover_report_paths(
    data_root: Path = Path("data"),
    *,
    include_refreshes: bool = False,
) -> List[Path]:
    """Find canonical ``data/<domain>/analysis/final_report.json`` files."""
    root = Path(data_root)
    if not root.is_dir():
        return []
    if include_refreshes:
        paths = list(root.rglob("final_report.json"))
    else:
        paths = list(root.glob("*/analysis/final_report.json"))
    return sorted(path for path in paths if path.is_file())


def sync_reports_to_supabase(
    report_paths: Iterable[Path],
    *,
    data_root: Optional[Path] = None,
    dry_run: bool = False,
    client: Any = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Save many report files. ``dry_run`` builds payloads without network."""
    paths = [Path(path) for path in report_paths]
    if limit is not None:
        paths = paths[: max(0, limit)]
    results: List[Dict[str, Any]] = []
    counts = {"saved": 0, "skipped": 0, "error": 0}

    for path in paths:
        record: Dict[str, Any] = {"path": str(path)}
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            counts["error"] += 1
            record.update({
                "status": "error",
                "reason": "read_failed",
                "error": f"{type(exc).__name__}: {exc}",
            })
            results.append(record)
            continue

        analysis_dir = path.parent
        fallback = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        if dry_run:
            try:
                company_row, report_row = build_report_records(
                    report,
                    analysis_dir=analysis_dir,
                    source_path=path,
                    generated_at_fallback=fallback,
                )
            except ValueError as exc:
                counts["error"] += 1
                record.update({"status": "error", "reason": "invalid_report", "error": str(exc)})
            else:
                counts["saved"] += 1
                record.update({
                    "status": "dry_run",
                    "domain": company_row["domain"],
                    "company_name": company_row["company_name"],
                    "generated_at": report_row["generated_at"],
                    "report_bytes": len(json.dumps(report_row["report"])),
                    "ai_summary_present": bool(report_row["ai_summary"]),
                    "report_sha256": report_row["report_sha256"],
                })
            results.append(record)
            continue

        if client is None:
            url, key = get_supabase_credentials()
            if not url or not key:
                counts["skipped"] += 1
                record.update({
                    "status": "skipped",
                    "reason": "missing_config",
                    "message": "SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY are not set",
                })
                results.append(record)
                continue
            try:
                client = get_supabase_client()
            except Exception as exc:  # noqa: BLE001
                counts["error"] += 1
                record.update({
                    "status": "error",
                    "reason": "client_init_failed",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                results.append(record)
                continue

        result = save_report_to_supabase(
            report,
            analysis_dir=analysis_dir,
            source_path=path,
            client=client,
            generated_at_fallback=fallback,
        )
        status = result.get("status")
        if status == "saved":
            counts["saved"] += 1
        elif status == "skipped":
            counts["skipped"] += 1
        else:
            counts["error"] += 1
        record.update(result)
        results.append(record)

    return {
        "schema": SCHEMA,
        "dry_run": dry_run,
        "total": len(paths),
        "saved": counts["saved"],
        "skipped": counts["skipped"],
        "error": counts["error"],
        "results": results,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Save Company Intelligence reports to Supabase"
    )
    parser.add_argument(
        "--report",
        action="append",
        default=[],
        help="Path to a final_report.json file (repeatable)",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Sync all data/<domain>/analysis/final_report.json files",
    )
    parser.add_argument(
        "--data-root",
        default="data",
        help="Data root used by --sync (default: data)",
    )
    parser.add_argument(
        "--include-refreshes",
        action="store_true",
        help="Also include data/refreshes/**/final_report.json when syncing",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build and validate payloads without contacting Supabase",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of reports to process in --sync mode",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.report:
        paths = [Path(item) for item in args.report]
    elif args.sync:
        paths = discover_report_paths(
            Path(args.data_root),
            include_refreshes=args.include_refreshes,
        )
    else:
        parser.error("provide --report <path> or --sync")
        return 2

    result = sync_reports_to_supabase(
        paths,
        data_root=Path(args.data_root) if args.sync else None,
        dry_run=args.dry_run,
        limit=args.limit,
    )
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["error"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
