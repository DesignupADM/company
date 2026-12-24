"""Collect public regulatory register matches for one operator domain.

Writes only normalized records and source metadata to
``data/<domain>/raw/regulatory_<domain>.json``. Adapter failures are isolated
and recorded as fixed status/reason codes.
"""
from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from Intelligence.regulatory import SCHEMA, get_adapters, normalize_domain
from Intelligence.regulatory.routing import (
    adapter_source_id,
    reconcile_regulatory_claims,
    source_authenticity,
)

logger = logging.getLogger(__name__)


def collect_regulatory(
    domain: str,
    raw_dir: Optional[Path] = None,
    *,
    company_names: Optional[Sequence[str]] = None,
    adapters: Optional[Sequence[Any]] = None,
    timeout: int = 60,
    plan: Optional[Dict[str, Any]] = None,
    results: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    normalized_domain = normalize_domain(domain) or str(domain or "").strip().lower()
    raw_path = Path(raw_dir) if raw_dir is not None else Path(f"data/{normalized_domain}/raw")
    raw_path.mkdir(parents=True, exist_ok=True)
    names = [str(name).strip() for name in (company_names or []) if str(name or "").strip()]
    if isinstance(plan, dict):
        for name in plan.get("candidate_entities") or []:
            text = str(name or "").strip()
            if text and text not in names:
                names.append(text)
    explicit_adapters = adapters is not None
    selected = list(adapters) if adapters is not None else get_adapters()
    if isinstance(plan, dict) and not explicit_adapters:
        allowed = set(plan.get("selected_source_ids") or [])
        selected = [adapter for adapter in selected if adapter_source_id(adapter) in allowed]

    source_results: List[Dict[str, Any]] = []
    records: List[Dict[str, Any]] = []
    warnings: set = set()
    for adapter in selected:
        source_id = adapter_source_id(adapter) or "unknown"
        try:
            result = adapter.collect(normalized_domain, names, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - never expose adapter internals
            logger.warning("Regulatory adapter %s failed (%s)", getattr(adapter, "source_id", "unknown"), type(exc).__name__)
            result = {
                "source_id": getattr(adapter, "source_id", "unknown"),
                "source_name": getattr(adapter, "source_name", "Unknown source"),
                "jurisdiction": getattr(adapter, "jurisdiction", ""),
                "source_url": getattr(adapter, "source_url", ""),
                "status": "error",
                "reason": "adapter_exception",
                "records": [],
                "warnings": [],
            }
        if not isinstance(result, dict):
            result = {
                "source_id": getattr(adapter, "source_id", "unknown"),
                "source_name": getattr(adapter, "source_name", "Unknown source"),
                "jurisdiction": getattr(adapter, "jurisdiction", ""),
                "source_url": getattr(adapter, "source_url", ""),
                "status": "error",
                "reason": "invalid_adapter_result",
                "records": [],
                "warnings": [],
            }
        source_records = result.get("records") if isinstance(result.get("records"), list) else []
        records.extend(row for row in source_records if isinstance(row, dict))
        warnings.update(str(item) for item in (result.get("warnings") or []) if item)
        result_source_id = result.get("source_id") or source_id
        source_results.append({
            "source_id": result_source_id,
            "source_name": result.get("source_name"),
            "jurisdiction": result.get("jurisdiction"),
            "source_url": result.get("source_url"),
            "status": result.get("status"),
            "reason": result.get("reason"),
            "record_count": len(source_records),
            "warnings": list(result.get("warnings") or [])[:20],
            "collected_at": result.get("collected_at"),
            "source_authenticity": source_authenticity(result_source_id, result.get("source_url")),
        })

    reconciliation = reconcile_regulatory_claims(
        plan if isinstance(plan, dict) else {},
        records=records,
        source_results=source_results,
        results=results,
    )
    payload = {
        "schema": SCHEMA,
        "domain": normalized_domain,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "company_names": names[:25],
        "plan": plan if isinstance(plan, dict) else None,
        "inquiries": list(plan.get("inquiries") or []) if isinstance(plan, dict) else [],
        "claimed_licences": list(plan.get("claimed_licences") or [])[:50] if isinstance(plan, dict) else [],
        "source_results": source_results,
        "records": records[:500],
        "reconciliation": reconciliation,
        "warnings": sorted(warnings),
    }
    output_path = raw_path / f"regulatory_{normalized_domain}.json"
    output_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    logger.info(
        "Regulatory collection for %s: %d records from %d sources -> %s",
        normalized_domain,
        len(records),
        len(source_results),
        output_path,
    )
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect official regulatory register matches for a domain")
    parser.add_argument("domain", help="Operator domain, e.g. casumo.com")
    parser.add_argument("--company-name", action="append", default=[], help="Legal/company name hint (repeatable)")
    parser.add_argument("--raw-dir", default=None, help="Raw directory (default: data/<domain>/raw)")
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()
    payload = collect_regulatory(
        args.domain,
        Path(args.raw_dir) if args.raw_dir else None,
        company_names=args.company_name,
        timeout=args.timeout,
    )
    print(json.dumps({
        "domain": payload["domain"],
        "collected_at": payload["collected_at"],
        "record_count": len(payload["records"]),
        "source_results": payload["source_results"],
        "warnings": payload["warnings"],
    }, indent=2))


if __name__ == "__main__":
    main()
