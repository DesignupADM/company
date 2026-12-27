"""Report builder — merges analyzer outputs into a single final report.

Takes the per-analyzer result dicts and combines them into a structured
final_report.json under data/<domain>/analysis/.

Expected analyzer output format (each returns a dict from analyze(raw_dir)):
  - tech_stack:     {"detected_technologies": [...], "signals": {...}}
  - dns_infra:      {"records": {...}, "infra": {...}}
  - seo_content:    {"page_title": str, "headings": {...}, "meta": {...}, ...}
  - igaming_stack:  {"findings": [...], "provider_summary": {...}, ...}
  - exa_research:   {"status": str, "directions": {...}, "summary": {...}}
"""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from Intelligence.readiness import assess_readiness

logger = logging.getLogger(__name__)


def build_final_report(
    domain: str,
    analyzer_results: Dict[str, Dict[str, Any]],
    output_path: Path,
    *,
    failed_stages=(),
) -> Dict[str, Any]:
    """Merge analyzer outputs into a single final report dict.

    Args:
        domain: The domain being analyzed (e.g. "example.com").
        analyzer_results: Dict mapping analyzer name -> analyzer output dict.
            Expected keys: "tech_stack", "dns_infra", "seo_content".
        output_path: Path to write the final_report.json.
        failed_stages: Collection or analysis failures handled by fallback code.

    Returns:
        The combined report dict written to output_path.
    """
    report: Dict[str, Any] = {
        "domain": domain,
        "tech_stack": {},
        "dns_infra": {},
        "seo_content": {},
        "igaming_stack": {},
        "contextual_evidence": {},
        "regulatory": {},
        "regulatory_plan": {},
        "entity_resolution": {},
        "coverage": {},
        "normalized_evidence": {},
        "catalogue_resolution": {},
        "provider_resolution": {},
        "enrichment_plan": {},
        "scope_discovery": {},
        "page_discovery": {},
        "network_summary": {},
        "exa_research": {},
        "ai_analysis": {},
        "metadata": {
            "analyzers_run": list(analyzer_results.keys()),
            "generated_at": datetime.now(timezone.utc).isoformat(),
        },
    }

    # Per-analyzer merging
    if "tech_stack" in analyzer_results:
        ts = analyzer_results["tech_stack"]
        report["tech_stack"] = {
            "detected_technologies": ts.get("detected_technologies", []),
            "signals": ts.get("signals", {}),
        }

    if "dns_infra" in analyzer_results:
        di = analyzer_results["dns_infra"]
        report["dns_infra"] = di

    if "seo_content" in analyzer_results:
        sc = analyzer_results["seo_content"]
        report["seo_content"] = {
            "page_title": sc.get("page_title", ""),
            "headings": sc.get("headings", {}),
            "meta": sc.get("meta", {}),
            "og_tags": sc.get("og_tags", {}),
            "twitter_cards": sc.get("twitter_cards", {}),
            "json_ld": sc.get("json_ld", []),
            "domain_mismatches": sc.get("domain_mismatches", []),
            "warnings": sc.get("warnings", []),
        }

    if "igaming_stack" in analyzer_results:
        report["igaming_stack"] = analyzer_results["igaming_stack"]

    if "contextual_evidence" in analyzer_results:
        report["contextual_evidence"] = analyzer_results["contextual_evidence"]

    if "regulatory" in analyzer_results:
        report["regulatory"] = analyzer_results["regulatory"]

    if "regulatory_plan" in analyzer_results:
        report["regulatory_plan"] = analyzer_results["regulatory_plan"]

    if "entity_resolution" in analyzer_results:
        report["entity_resolution"] = analyzer_results["entity_resolution"]

    if "coverage" in analyzer_results:
        report["coverage"] = analyzer_results["coverage"]

    for key in (
        "normalized_evidence",
        "catalogue_resolution",
        "provider_resolution",
        "enrichment_plan",
        "scope_discovery",
        "page_discovery",
    ):
        if key in analyzer_results:
            report[key] = analyzer_results[key]

    if "network_summary" in analyzer_results:
        report["network_summary"] = analyzer_results["network_summary"]

    if "exa_research" in analyzer_results:
        report["exa_research"] = analyzer_results["exa_research"]

    if "ai_analysis" in analyzer_results:
        report["ai_analysis"] = analyzer_results["ai_analysis"]

    report["readiness"] = assess_readiness(analyzer_results, failed_stages)

    # Write the report
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, default=str)

    logger.info("Final report written to %s", output_path)
    return report


def merge_analyzer_outputs(analyzer_results: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Convenience: merge analyzer dicts without domain context (no file writing).

    Useful for quick inspections or API responses.
    """
    report: Dict[str, Any] = {
        "metadata": {
            "analyzers_run": list(analyzer_results.keys()),
        }
    }
    for name, result in analyzer_results.items():
        report[name] = result
    return report
