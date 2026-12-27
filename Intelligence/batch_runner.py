"""Sequential batch runner for operator CSVs.

Accepts a CSV with operator domains (and an optional company/operator name
column) and runs ``run_pipeline`` sequentially for each row. Per-row failures
are isolated and recorded in a compact JSON summary so a pilot batch of
20-50 domains can run unattended.

Typical usage:
    python3 -m Intelligence.batch_runner operators.csv

CSV columns are flexible:
    company_name,domain
    Company Name,Domain
    operator,website
A single-column CSV of domains is also accepted.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, TextIO
from urllib.parse import urlsplit

from Intelligence.run_pipeline import DEFAULT_ANALYZERS, run_pipeline

logger = logging.getLogger(__name__)

SCHEMA = "batch_run/1"
DEFAULT_SUMMARY_PATH = Path("data/batch_summary.json")

_DOMAIN_ALIASES = {
    "domain",
    "domains",
    "website",
    "websites",
    "url",
    "site",
    "operator_domain",
    "operator_website",
    "web",
    "host",
}
_COMPANY_ALIASES = {
    "company",
    "company_name",
    "operator",
    "operator_name",
    "name",
    "brand",
    "brand_name",
    "operator_brand",
}


def normalize_domain(value: Any) -> str:
    """Return a lowercase hostname from a domain or URL."""
    text = str(value or "").strip()
    if not text:
        return ""
    candidate = text if "://" in text else f"//{text}"
    try:
        host = (urlsplit(candidate).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    if not host or any(char.isspace() for char in host):
        return ""
    return host


def _normalize_header(cell: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(cell or "").strip().lower()).strip("_")


def _looks_like_domain(value: str) -> bool:
    return bool(value) and "." in value and " " not in value


def load_operator_rows(source: Path | str | TextIO) -> List[Dict[str, str]]:
    """Load ``company_name``/``domain`` rows from a CSV path or text stream."""
    close_handle = False
    if isinstance(source, (str, Path)):
        if str(source) == "-":
            handle: TextIO = sys.stdin
        else:
            handle = open(source, "r", encoding="utf-8-sig", newline="")
            close_handle = True
    else:
        handle = source

    try:
        raw_rows = []
        for row in csv.reader(handle):
            if not row or not any(str(cell).strip() for cell in row):
                continue
            if str(row[0]).lstrip().startswith("#"):
                continue
            raw_rows.append([str(cell).strip() for cell in row])
    finally:
        if close_handle:
            handle.close()

    if not raw_rows:
        return []

    header = [_normalize_header(cell) for cell in raw_rows[0]]
    has_header = any(cell in _DOMAIN_ALIASES for cell in header) or any(
        cell in _COMPANY_ALIASES for cell in header
    )

    rows: List[Dict[str, str]] = []
    seen_domains = set()

    def add(company: str, domain_value: str) -> None:
        domain = normalize_domain(domain_value)
        if not domain or domain in seen_domains:
            return
        seen_domains.add(domain)
        rows.append({
            "company_name": company.strip() or domain,
            "domain": domain,
        })

    if has_header:
        domain_idx = next(
            (idx for idx, name in enumerate(header) if name in _DOMAIN_ALIASES),
            None,
        )
        if domain_idx is None:
            domain_idx = next(
                (
                    idx
                    for idx, name in enumerate(header)
                    if "domain" in name or "site" in name or "url" in name
                ),
                None,
            )
        company_idx = next(
            (idx for idx, name in enumerate(header) if name in _COMPANY_ALIASES),
            None,
        )
        if domain_idx is None:
            raise ValueError(
                "CSV header must include a domain/website/url column"
            )
        for raw in raw_rows[1:]:
            if domain_idx >= len(raw):
                continue
            company = (
                raw[company_idx]
                if company_idx is not None and company_idx < len(raw)
                else ""
            )
            add(company, raw[domain_idx])
    else:
        for raw in raw_rows:
            cells = [cell for cell in raw if cell]
            if not cells:
                continue
            if len(cells) == 1:
                add(cells[0], cells[0])
                continue
            domain_cell = next(
                (cell for cell in cells if _looks_like_domain(cell)),
                cells[-1],
            )
            company_cell = next(
                (cell for cell in cells if cell != domain_cell),
                domain_cell,
            )
            add(company_cell, domain_cell)

    return rows


def _summarize_report(report: Any) -> Dict[str, Any]:
    if not isinstance(report, dict):
        return {}
    tech = report.get("tech_stack") if isinstance(report.get("tech_stack"), dict) else {}
    igaming = (
        report.get("igaming_stack")
        if isinstance(report.get("igaming_stack"), dict)
        else {}
    )
    exa = (
        report.get("exa_research")
        if isinstance(report.get("exa_research"), dict)
        else {}
    )
    ai = (
        report.get("ai_analysis")
        if isinstance(report.get("ai_analysis"), dict)
        else {}
    )
    history = igaming.get("history") if isinstance(igaming.get("history"), dict) else {}
    comparison = (
        history.get("comparison")
        if isinstance(history.get("comparison"), dict)
        else None
    )
    changes = None
    if comparison:
        changes = {
            "comparable_scopes": comparison.get("comparable_scopes", []),
            "new_components": len(comparison.get("new_components") or []),
            "state_changes": len(comparison.get("state_changes") or []),
            "no_longer_observed": len(comparison.get("no_longer_observed") or []),
        }
    entity = (
        report.get("entity_resolution")
        if isinstance(report.get("entity_resolution"), dict)
        else {}
    )
    contextual = (
        report.get("contextual_evidence")
        if isinstance(report.get("contextual_evidence"), dict)
        else {}
    )
    regulatory = (
        report.get("regulatory")
        if isinstance(report.get("regulatory"), dict)
        else {}
    )
    coverage = report.get("coverage") if isinstance(report.get("coverage"), dict) else {}
    primary = entity.get("primary_entity") if isinstance(entity.get("primary_entity"), dict) else {}
    return {
        "detected_technologies": list(tech.get("detected_technologies") or []),
        "igaming_finding_count": len(igaming.get("findings") or []),
        "igaming_providers": sorted((igaming.get("provider_summary") or {}).keys()),
        "contextual_provider_count": len(contextual.get("provider_summary") or {}),
        "primary_entity": primary.get("name"),
        "regulatory_record_count": len(regulatory.get("records") or []),
        "coverage_status": coverage.get("status"),
        "coverage_ratio": coverage.get("substantive_page_coverage"),
        "stack_changes": changes,
        "exa_status": exa.get("status"),
        "ai_status": ai.get("status"),
    }


def run_batch(
    rows: Iterable[Dict[str, str]],
    *,
    run_scrapy_first: bool = True,
    collect_infra: bool = True,
    run_ai_analysis: bool = True,
    collect_exa: bool = True,
    collect_regulatory_data: bool = False,
    analyzers: Optional[List[str]] = None,
    summary_path: Optional[Path] = None,
    runner: Optional[Callable[..., Dict[str, Any]]] = None,
    continue_on_error: bool = True,
    save_to_supabase: bool = False,
    upload_to_bunny: bool = False,
    ephemeral_workspace: bool = False,
    hydrate_from_bunny: bool = False,
    cleanup_local: bool = False,
) -> Dict[str, Any]:
    """Run the full pipeline sequentially for each operator row.

    Each row must contain a ``domain`` key and may contain ``company_name``.
    Returns (and optionally writes) a compact JSON summary.
    """
    operator_rows = list(rows)
    pipeline_runner = runner or run_pipeline
    started_at = datetime.now(timezone.utc).isoformat()
    results: List[Dict[str, Any]] = []

    for index, row in enumerate(operator_rows, start=1):
        raw_domain = row.get("domain") if isinstance(row, dict) else ""
        domain = normalize_domain(raw_domain)
        company = str(
            (row.get("company_name") if isinstance(row, dict) else "") or domain
        ).strip() or domain
        record: Dict[str, Any] = {
            "company_name": company,
            "domain": domain,
        }
        if not domain:
            record.update({
                "status": "error",
                "error": "invalid_domain",
                "duration_seconds": 0.0,
            })
            results.append(record)
            logger.warning("[%d/%d] Skipping row with invalid domain", index, len(operator_rows))
            continue

        logger.info(
            "[%d/%d] Running pipeline for %s (%s)", index, len(operator_rows), company, domain
        )
        started = time.monotonic()
        try:
            report = pipeline_runner(
                company_name=company,
                domain=domain,
                analyzers=analyzers,
                run_scrapy_first=run_scrapy_first,
                collect_infra=collect_infra,
                run_ai_analysis=run_ai_analysis,
                collect_exa=collect_exa,
                collect_regulatory_data=collect_regulatory_data,
                save_to_supabase=save_to_supabase,
                upload_to_bunny=upload_to_bunny,
                ephemeral_workspace=ephemeral_workspace,
                hydrate_from_bunny=hydrate_from_bunny,
                cleanup_local=cleanup_local,
            )
            record.update(_summarize_report(report))
            record.update({
                "status": "completed",
                "error": None,
                "duration_seconds": round(time.monotonic() - started, 3),
            })
        except Exception as exc:  # noqa: BLE001 - one failed operator must not stop the batch
            record.update({
                "status": "error",
                "error": type(exc).__name__,
                "duration_seconds": round(time.monotonic() - started, 3),
            })
            logger.exception("[%d/%d] Pipeline failed for %s", index, len(operator_rows), domain)
            results.append(record)
            if not continue_on_error:
                break
            continue
        results.append(record)
        logger.info("[%d/%d] Completed %s", index, len(operator_rows), domain)

    completed = sum(1 for item in results if item.get("status") == "completed")
    summary = {
        "schema": SCHEMA,
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "total": len(results),
        "completed": completed,
        "failed": len(results) - completed,
        "options": {
            "run_scrapy_first": run_scrapy_first,
            "collect_infra": collect_infra,
            "run_ai_analysis": run_ai_analysis,
            "collect_exa": collect_exa,
            "collect_regulatory_data": collect_regulatory_data,
            "save_to_supabase": save_to_supabase,
            "upload_to_bunny": upload_to_bunny,
            "ephemeral_workspace": ephemeral_workspace,
            "hydrate_from_bunny": hydrate_from_bunny,
            "cleanup_local": cleanup_local,
            "analyzers": list(
                DEFAULT_ANALYZERS if analyzers is None else analyzers
            ),
        },
        "results": results,
    }

    if summary_path is not None:
        path = Path(summary_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
        logger.info("Batch summary written to %s", path)
    return summary


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the company intelligence pipeline sequentially for a CSV of operator domains"
    )
    parser.add_argument(
        "csv_file",
        help="CSV file with domain and optional company_name columns (use - for stdin)",
    )
    parser.add_argument(
        "--no-scrapy",
        action="store_true",
        help="Skip Scrapy collection; reuse existing raw/ artifacts",
    )
    parser.add_argument(
        "--no-infra",
        action="store_true",
        help="Skip DNS/TLS infrastructure collection",
    )
    parser.add_argument(
        "--no-ai",
        action="store_true",
        help="Skip DeepSeek company-intelligence summary",
    )
    parser.add_argument(
        "--no-exa",
        action="store_true",
        help="Skip Exa external research collection (reuse existing raw artifact if present)",
    )
    parser.add_argument(
        "--regulatory",
        action="store_true",
        help="Collect official regulatory register matches before analysis",
    )
    parser.add_argument(
        "--analyzers",
        nargs="+",
        choices=list(DEFAULT_ANALYZERS),
        default=list(DEFAULT_ANALYZERS),
        help="Analyzers to run (default: all)",
    )
    parser.add_argument(
        "--summary",
        default=str(DEFAULT_SUMMARY_PATH),
        help=f"Path for the JSON batch summary (default: {DEFAULT_SUMMARY_PATH})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and print the operator rows without running the pipeline",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=0,
        help="Zero-based row offset for resuming a batch",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of rows to process",
    )
    parser.add_argument(
        "--no-supabase",
        action="store_true",
        help="Do not save reports to Supabase",
    )
    parser.add_argument(
        "--no-bunny",
        action="store_true",
        help="Do not upload generated files to Bunny Storage",
    )
    parser.add_argument(
        "--local-data",
        action="store_true",
        help="Use local data/ instead of ephemeral temporary workspaces",
    )
    parser.add_argument(
        "--keep-local",
        action="store_true",
        help="Keep local workspaces after successful remote persistence",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        rows = load_operator_rows(args.csv_file)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
        return 2

    if args.start:
        rows = rows[args.start:]
    if args.limit is not None:
        rows = rows[: max(0, args.limit)]

    if args.dry_run:
        print(json.dumps({"total": len(rows), "rows": rows}, indent=2, sort_keys=True))
        return 0
    if not rows:
        print(json.dumps({"total": 0, "completed": 0, "failed": 0, "results": []}))
        return 0

    summary = run_batch(
        rows,
        run_scrapy_first=not args.no_scrapy,
        collect_infra=not args.no_infra,
        run_ai_analysis=not args.no_ai,
        collect_exa=not args.no_exa,
        collect_regulatory_data=args.regulatory,
        analyzers=args.analyzers,
        summary_path=Path(args.summary),
        save_to_supabase=not args.no_supabase,
        upload_to_bunny=not args.no_bunny,
        ephemeral_workspace=not args.local_data,
        hydrate_from_bunny=not args.no_scrapy,
        cleanup_local=not args.keep_local,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
