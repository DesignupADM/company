"""Main pipeline entry point — orchestrator for the company intelligence flow.

Stage 1 (Trigger/Orchestrator): Receives (company_name, domain) and creates
the artifact directories.

Stage 2 (Collection): Calls Scrapy via runners.scrapy_runner to populate
data/<domain>/raw/ with .har, .html, dns_*.json, items_*.json files.

Stage 2b/2c (Metadata): Collects public DNS/TLS metadata and Exa external
company research into data/<domain>/raw/.

Stage 3 (Analysis): Runs each enabled analyzer module in Intelligence/analyzers/
against data/<domain>/raw/ and saves per-analyzer results into
data/<domain>/analysis/. Then merges them into final_report.json.

Typical usage:
    from Intelligence.run_pipeline import run_pipeline
    run_pipeline(company_name="Acme Corp", domain="acme.com")
"""
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from Intelligence.analyzers import (
    tech_stack_analyze,
    dns_infra_analyze,
    seo_content_analyze,
    igaming_stack_analyze,
    network_summary_analyze,
    exa_research_analyze,
    contextual_evidence_analyze,
    regulatory_analyze,
)
from Intelligence.ai_summary import run_ai_summary
from Intelligence.runners.infra_runner import collect_infrastructure
from Intelligence.runners.exa_runner import (
    collect_exa_research,
    collect_exa_supplier_research,
)
from Intelligence.runners.regulatory_runner import collect_regulatory
from Intelligence.runners.scrapy_runner import run_scrapy
from Intelligence.readiness import assess_readiness
from Intelligence.report_builder import build_final_report
from Intelligence.entity_resolution import build_entity_resolution
from Intelligence.coverage import build_coverage
from Intelligence.evidence_normalizer import (
    build_normalized_evidence,
    summarize_normalized_evidence,
)
from Intelligence.catalogue_resolution import resolve_contextual_result
from Intelligence.provider_resolution import build_provider_resolution
from Intelligence.enrichment_planner import build_enrichment_plan
from Intelligence.scope_discovery import build_scope_plan
from Intelligence.regulatory.routing import build_regulatory_plan
from Intelligence.exa_planner import (
    build_exa_research_plan,
    load_exa_planner_context,
    write_exa_plan,
)
from Intelligence.supabase_store import save_report_to_supabase
from Intelligence.bunny_storage import (
    PROJECT_ROOT,
    hydrate_domain,
    upload_file,
    upload_paths,
)

logger = logging.getLogger(__name__)

# Default enabled analyzers
DEFAULT_ANALYZERS = [
    "tech_stack",
    "dns_infra",
    "seo_content",
    "igaming_stack",
    "contextual_evidence",
    "regulatory",
    "network_summary",
    "exa_research",
]

# ---------------------------------------------------------------------------
# Pipeline core
# ---------------------------------------------------------------------------


def run_pipeline(
    company_name: str,
    domain: str,
    raw_dir: Optional[Path] = None,
    analyzers: Optional[List[str]] = None,
    run_scrapy_first: bool = True,
    analysis_dir: Optional[Path] = None,
    collect_infra: bool = True,
    run_ai_analysis: bool = True,
    collect_exa: bool = True,
    collect_regulatory_data: bool = False,
    regulatory_timeout: int = 60,
    two_pass_collection: bool = True,
    collect_supplier_research: bool = True,
    save_to_supabase: bool = False,
    supabase_client: Optional[Any] = None,
    upload_to_bunny: bool = False,
    bunny_client: Optional[Any] = None,
    ephemeral_workspace: bool = False,
    hydrate_from_bunny: bool = False,
    cleanup_local: bool = False,
    work_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run the full pipeline for a single company/domain.

    Args:
        company_name: Human-readable company name.
        domain: The domain to analyze (e.g. "example.com").
        raw_dir: Path to data/<domain>/raw/. If None, auto-generates
            Path("data/{domain}/raw").
        analyzers: List of analyzer names to run from DEFAULT_ANALYZERS.
            If None, uses DEFAULT_ANALYZERS.
        run_scrapy_first: If True (default), runs Scrapy collection first,
            then analysis. If False, skips Scrapy and assumes raw_dir already
            contains artifacts.
        analysis_dir: Path to data/<domain>/analysis/. Defaults to the
            ``analysis`` sibling directory of ``raw_dir``.
        collect_infra: If True (default), collects public DNS/TLS metadata.
        run_ai_analysis: If True (default), runs the DeepSeek summary stage.
        collect_exa: If True (default), collects Exa external research when
            the ``exa_research`` analyzer is enabled. Missing EXA_API_KEY
            records a skipped artifact without failing the pipeline.
        collect_regulatory_data: If True, queries official regulatory register
            adapters before analysis and writes normalized records to
            ``raw/regulatory_<domain>.json``. Defaults to False because these
            adapters make public network requests.
        save_to_supabase: If True, upsert the final derived report and AI
            narrative to Supabase. Missing Supabase configuration is recorded
            as ``skipped`` and does not fail the pipeline.
        supabase_client: Optional injected Supabase client (used by tests or
            callers that already created one).
        upload_to_bunny: If True, upload generated ``raw_dir`` and
            ``analysis_dir`` files to Bunny Storage over S3. Missing Bunny
            configuration is recorded as ``skipped`` and does not fail the
            pipeline.
        bunny_client: Optional injected boto3 S3 client for Bunny Storage.
        ephemeral_workspace: If True and raw_dir is not supplied, create a
            temporary working workspace instead of writing under local
            ``data/``. Keys still map to ``data/<domain>/...`` in Bunny.
        hydrate_from_bunny: If True and Scrapy is skipped, download the
            domain's existing ``data/<domain>/`` artifacts from Bunny into the
            workspace before analysis.
        cleanup_local: If True, remove the workspace/local raw and analysis
            directories after both Bunny upload and Supabase save succeed.
        work_root: Optional base directory for ephemeral workspaces (defaults
            to ``$COMPANY_INTELLIGENCE_WORK_ROOT`` or ``/tmp/opencode``).

    Returns:
        The final combined report dict (same as final_report.json contents).
    """
    if analyzers is None:
        analyzers = DEFAULT_ANALYZERS

    # Resolve raw_dir / optional ephemeral workspace.
    ephemeral_root: Optional[Path] = None
    if raw_dir is None:
        if ephemeral_workspace:
            base = Path(
                work_root
                or os.environ.get("COMPANY_INTELLIGENCE_WORK_ROOT")
                or "/tmp/opencode"
            )
            base.mkdir(parents=True, exist_ok=True)
            ephemeral_root = Path(
                tempfile.mkdtemp(prefix=f"company-intelligence-{domain}-", dir=base)
            )
            raw_dir = ephemeral_root / "data" / domain / "raw"
        else:
            raw_dir = Path(f"data/{domain}/raw")
    raw_dir = raw_dir.resolve()

    # Resolve analysis_dir (sibling of raw_dir by default)
    analysis_dir = (Path(analysis_dir) if analysis_dir is not None else raw_dir.parent / "analysis").resolve()

    bunny_key_root = PROJECT_ROOT
    if (
        raw_dir.parent == analysis_dir.parent
        and raw_dir.parent.parent.name == "data"
        and len(raw_dir.parents) >= 3
    ):
        bunny_key_root = raw_dir.parents[2]

    logger.info("=== Pipeline run: %s / %s ===", company_name, domain)
    logger.info("  raw_dir: %s", raw_dir)
    logger.info("  analysis_dir: %s", analysis_dir)
    logger.info("  enabled analyzers: %s", analyzers)

    failed_stages = set()
    hydration_result: Optional[Dict[str, Any]] = None
    # Stage 0: Optionally hydrate existing remote artifacts for re-analysis.
    if hydrate_from_bunny and not run_scrapy_first:
        logger.info("Stage 0: Hydrating domain artifacts from Bunny Storage...")
        hydration_result = hydrate_domain(
            domain,
            bunny_key_root,
            client=bunny_client,
            overwrite=True,
        )
        logger.info(
            "Hydration status: %s (downloaded=%s skipped=%s errors=%s)",
            hydration_result.get("status"),
            hydration_result.get("downloaded"),
            hydration_result.get("skipped"),
            hydration_result.get("error"),
        )

    # Stage 1 & 2: Ensure directories and optionally run Scrapy
    if run_scrapy_first:
        logger.info("Stage 1-2: Running Scrapy collection...")
        scrapy_result = run_scrapy(
            company_name=company_name,
            domain=domain,
            raw_dir=raw_dir,
            spider_name="company",
        )
        if not scrapy_result["success"]:
            failed_stages.add("scrapy")
            logger.warning(
                "Scrapy collection had issues: %s",
                scrapy_result.get("message", "unknown error"),
            )
        else:
            logger.info(
                "Scrapy collection completed. Captured %d files.",
                len(scrapy_result.get("captured_files", [])),
            )

    # Stage 2b: Collect public DNS/TLS infrastructure metadata.
    if collect_infra:
        raw_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Stage 2b: Collecting DNS/TLS infrastructure...")
        infra_collection = collect_infrastructure(domain, raw_dir)
        logger.info(
            "Infrastructure collection: dns=%s tls=%s errors=%s",
            infra_collection.get("dns_file"),
            infra_collection.get("tls_file"),
            infra_collection.get("errors"),
        )

    # Stage 2c: Collect external company research via Exa (API-key gated).
    if collect_exa and "exa_research" in analyzers:
        raw_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Stage 2c: Collecting Exa company research...")
        try:
            planner_context = load_exa_planner_context(
                domain,
                raw_dir,
                analysis_dir,
            )
            exa_research_plan = build_exa_research_plan(
                company_name,
                domain,
                evidence=planner_context.get("evidence"),
                existing_exa_raw=planner_context.get("existing_exa_raw"),
                known_entities=planner_context.get("known_entities"),
            )
            write_exa_plan(exa_research_plan, raw_dir, domain=domain)
            logger.info(
                "Exa adaptive plan: mode=%s selected=%s skipped=%s estimated=$%s",
                exa_research_plan.get("mode"),
                ",".join(exa_research_plan.get("selected_direction_names") or []) or "none",
                len(exa_research_plan.get("skipped_directions") or []),
                exa_research_plan.get("estimated_cost_dollars"),
            )
            exa_collection = collect_exa_research(
                domain,
                raw_dir,
                company_name=company_name,
                plan=exa_research_plan,
            )
            logger.info(
                "Exa research collection: status=%s reason=%s completed=%s/%s",
                exa_collection.get("status"),
                exa_collection.get("reason"),
                exa_collection.get("directions_completed"),
                exa_collection.get("directions_requested"),
            )
        except Exception as exc:  # noqa: BLE001 - keep pipeline resilient
            failed_stages.add("exa_collection")
            logger.warning("Exa research collection failed (%s)", type(exc).__name__)

    # Ensure raw_dir has something to analyze
    if not list(raw_dir.glob("*")):
        logger.warning(
            "raw_dir %s is empty after Scrapy run — "
            "check that the spider wrote files correctly.",
            raw_dir,
        )

    def run_analyzers_once() -> Dict[str, Dict[str, Any]]:
        """Run enabled deterministic analyzers and persist their outputs."""
        analyzer_outputs: Dict[str, Dict[str, Any]] = {}
        for analyzer_name in analyzers:
            logger.info("Running analyzer: %s", analyzer_name)
            try:
                if analyzer_name == "tech_stack":
                    result = tech_stack_analyze(raw_dir)
                elif analyzer_name == "dns_infra":
                    result = dns_infra_analyze(raw_dir)
                elif analyzer_name == "seo_content":
                    result = seo_content_analyze(raw_dir)
                elif analyzer_name == "igaming_stack":
                    result = igaming_stack_analyze(raw_dir, analysis_dir=analysis_dir)
                elif analyzer_name == "network_summary":
                    result = network_summary_analyze(raw_dir)
                elif analyzer_name == "exa_research":
                    result = exa_research_analyze(raw_dir)
                elif analyzer_name == "contextual_evidence":
                    result = contextual_evidence_analyze(raw_dir)
                elif analyzer_name == "regulatory":
                    result = regulatory_analyze(raw_dir)
                else:
                    failed_stages.add(analyzer_name)
                    logger.warning("Unknown analyzer: %s, skipping", analyzer_name)
                    continue
                analyzer_outputs[analyzer_name] = result
                analysis_dir.mkdir(parents=True, exist_ok=True)
                with open(analysis_dir / f"{analyzer_name}.json", "w", encoding="utf-8") as f:
                    json.dump(result, f, indent=2, default=str)
            except Exception as e:
                logger.exception("Analyzer %s failed", analyzer_name)
                analyzer_outputs[analyzer_name] = {
                    "error": str(e),
                    "detected_technologies": [],
                }
        return analyzer_outputs

    def persist(name: str, payload: Any) -> None:
        analysis_dir.mkdir(parents=True, exist_ok=True)
        with open(analysis_dir / f"{name}.json", "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, default=str)

    # Stage 3: Deterministic analysis (Pass A).
    analyzer_results = run_analyzers_once()
    analysis_dir.mkdir(parents=True, exist_ok=True)

    # Stage 3a: Shared normalized evidence layer (bodies/headers/values excluded).
    try:
        normalized_evidence = build_normalized_evidence(raw_dir, domain=domain)
        persist("evidence_normalized", normalized_evidence)
    except Exception as exc:  # noqa: BLE001
        failed_stages.add("normalized_evidence")
        logger.warning("Evidence normalization failed (%s)", type(exc).__name__)
        normalized_evidence = {"schema": "evidence_normalized/1", "domain": domain, "records": [], "captures": []}
    analyzer_results["normalized_evidence"] = summarize_normalized_evidence(normalized_evidence)

    # Stage 3b: Intelligent scope discovery.  Pass B collects only targeted
    # URLs that can contribute missing intelligence.
    def scope_assessment_results() -> Dict[str, Any]:
        if "entity_resolution" in analyzer_results:
            return analyzer_results
        try:
            preliminary = build_entity_resolution(
                company_name=company_name, domain=domain, results=analyzer_results
            )
            return {**analyzer_results, "entity_resolution": preliminary}
        except Exception:  # noqa: BLE001
            return analyzer_results

    try:
        scope_plan = build_scope_plan(
            domain, raw_dir, scope_assessment_results(), normalized_evidence=normalized_evidence
        )
    except Exception as exc:  # noqa: BLE001
        failed_stages.add("scope_discovery")
        logger.warning("Scope discovery failed (%s)", type(exc).__name__)
        scope_plan = {"schema": "scope_discovery/1", "domain": domain, "pass_a": {}, "pass_b": {"needs_collection": False, "targets": []}, "summary": {}}
    if run_scrapy_first and two_pass_collection and (scope_plan.get("pass_b") or {}).get("targets"):
        targets = [
            {
                key: row[key]
                for key in (
                    "url", "scope", "subkind", "discovered_via",
                    "page_priority", "page_category", "page_label",
                    "what_to_collect",
                )
                if row.get(key) is not None
            }
            for row in scope_plan["pass_b"]["targets"]
        ]
        logger.info("Stage 3b: Targeted Pass B collection for %d missing scopes...", len(targets))
        try:
            second_pass = run_scrapy(
                company_name=company_name,
                domain=domain,
                raw_dir=raw_dir,
                spider_name="company",
                target_urls=targets,
                targeted_only=True,
            )
            scope_plan["pass_b"]["collection_attempted"] = True
            scope_plan["pass_b"]["success"] = bool(second_pass.get("success"))
            scope_plan["pass_b"]["captured_files_count"] = len(second_pass.get("captured_files") or [])
        except Exception as exc:  # noqa: BLE001 - keep existing captures
            logger.warning("Pass B collection failed (%s)", type(exc).__name__)
            scope_plan["pass_b"]["collection_attempted"] = True
            scope_plan["pass_b"]["success"] = False
        if not scope_plan["pass_b"]["success"]:
            failed_stages.add("targeted_collection")
        # Refresh derived analysis from the enriched capture set.
        analyzer_results = run_analyzers_once()
        normalized_evidence = build_normalized_evidence(raw_dir, domain=domain)
        persist("evidence_normalized", normalized_evidence)
        analyzer_results["normalized_evidence"] = summarize_normalized_evidence(normalized_evidence)
        try:
            post_plan = build_scope_plan(
                domain, raw_dir, scope_assessment_results(), normalized_evidence=normalized_evidence
            )
            scope_plan["pass_b"]["post_collection"] = post_plan.get("summary", {})
            if isinstance(post_plan.get("page_discovery"), dict):
                scope_plan["page_discovery"] = post_plan["page_discovery"]
        except Exception:  # noqa: BLE001
            failed_stages.add("scope_refresh")
    persist("scope_discovery", scope_plan)
    analyzer_results["scope_discovery"] = scope_plan
    if isinstance(scope_plan.get("page_discovery"), dict):
        persist("page_discovery", scope_plan["page_discovery"])
        analyzer_results["page_discovery"] = scope_plan["page_discovery"]

    # Stage 3c: Canonical catalogue resolution using reusable registries.
    try:
        contextual = analyzer_results.get("contextual_evidence")
        if isinstance(contextual, dict) and "error" not in contextual:
            catalogue_resolution = resolve_contextual_result(contextual, domain)
            persist("contextual_evidence", contextual)
            persist("catalogue_resolution", catalogue_resolution)
            analyzer_results["catalogue_resolution"] = catalogue_resolution
        else:
            catalogue_resolution = {}
    except Exception as exc:  # noqa: BLE001
        failed_stages.add("catalogue_resolution")
        logger.warning("Catalogue resolution failed (%s)", type(exc).__name__)
        catalogue_resolution = {}

    # Preliminary entity resolution (before regulatory routing).
    def resolve_entities() -> Dict[str, Any]:
        resolved = build_entity_resolution(
            company_name=company_name,
            domain=domain,
            results=analyzer_results,
        )
        analyzer_results["entity_resolution"] = resolved
        persist("entity_resolution", resolved)
        return resolved

    try:
        entity_resolution = resolve_entities()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Entity resolution failed")
        entity_resolution = {"error": type(exc).__name__}
        analyzer_results["entity_resolution"] = entity_resolution

    # Stage 3d: Jurisdiction-aware regulatory routing and optional collection.
    try:
        regulatory_plan = build_regulatory_plan(
            domain,
            analyzer_results,
            entity_resolution=entity_resolution,
            company_name=company_name,
        )
    except Exception as exc:  # noqa: BLE001
        failed_stages.add("regulatory_plan")
        logger.warning("Regulatory planning failed (%s)", type(exc).__name__)
        regulatory_plan = {"schema": "regulatory_plan/1", "domain": domain, "inquiries": [], "selected_source_ids": [], "claimed_licences": []}
    persist("regulatory_plan", regulatory_plan)
    analyzer_results["regulatory_plan"] = regulatory_plan
    if collect_regulatory_data:
        raw_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Stage 3d: Collecting official regulatory register matches...")
        try:
            regulatory_collection = collect_regulatory(
                domain,
                raw_dir,
                company_names=[company_name],
                timeout=regulatory_timeout,
                plan=regulatory_plan,
                results=analyzer_results,
            )
            logger.info(
                "Regulatory collection: %d records across %d sources",
                len(regulatory_collection.get("records") or []),
                len(regulatory_collection.get("source_results") or []),
            )
            if "regulatory" in analyzers:
                refreshed = regulatory_analyze(raw_dir)
                analyzer_results["regulatory"] = refreshed
                persist("regulatory", refreshed)
            try:
                entity_resolution = resolve_entities()
            except Exception:  # noqa: BLE001
                failed_stages.add("entity_refresh")
        except Exception as exc:  # noqa: BLE001 - keep pipeline resilient
            failed_stages.add("regulatory_collection")
            logger.warning("Regulatory collection failed (%s)", type(exc).__name__)

    # Coverage reporting.
    coverage = build_coverage(domain, raw_dir, analyzer_results)
    persist("coverage", coverage)

    # Stage 3e: Central provider resolution across technical/catalogue/contextual/research evidence.
    try:
        provider_resolution = build_provider_resolution(
            domain,
            analyzer_results,
            normalized_evidence=normalized_evidence,
            catalogue=catalogue_resolution,
        )
        persist("provider_resolution", provider_resolution)
        analyzer_results["provider_resolution"] = provider_resolution
    except Exception as exc:  # noqa: BLE001
        failed_stages.add("provider_resolution")
        logger.warning("Provider resolution failed (%s)", type(exc).__name__)
        provider_resolution = {"schema": "provider_resolution/1", "domain": domain, "providers": {}, "summary": {}}
        analyzer_results["provider_resolution"] = provider_resolution

    # Stage 3f: Selective enrichment plan (deterministic-first, cache-aware).
    try:
        enrichment_plan = build_enrichment_plan(
            domain,
            analyzer_results,
            provider_resolution=provider_resolution,
            catalogue_resolution=catalogue_resolution,
            entity_resolution=entity_resolution,
            coverage=coverage,
            scope_plan=scope_plan,
        )
    except Exception as exc:  # noqa: BLE001
        failed_stages.add("enrichment_plan")
        logger.warning("Enrichment planning failed (%s)", type(exc).__name__)
        enrichment_plan = {"schema": "enrichment_plan/1", "domain": domain, "actions": [], "research_requests": [], "summary": {}}

    # Optional selective fifth Exa direction requested by the planner.
    if (
        collect_supplier_research
        and collect_exa
        and isinstance(provider_resolution.get("providers"), dict)
        and bool(provider_resolution.get("providers"))
        and isinstance(analyzer_results.get("exa_research"), dict)
        and analyzer_results["exa_research"].get("status") in {"completed", "partial"}
        and any(
            isinstance(request, dict)
            and request.get("direction") == "technology_and_supplier_relationships"
            for request in (enrichment_plan.get("research_requests") or [])
        )
    ):
        try:
            supplier_result = collect_exa_supplier_research(
                domain,
                raw_dir,
                company_name=company_name,
            )
            logger.info(
                "Selective supplier-relationship research: status=%s reason=%s",
                supplier_result.get("status"),
                supplier_result.get("reason"),
            )
            if supplier_result.get("status") in {"completed", "partial"}:
                refreshed_exa = exa_research_analyze(raw_dir)
                analyzer_results["exa_research"] = refreshed_exa
                persist("exa_research", refreshed_exa)
                try:
                    entity_resolution = resolve_entities()
                except Exception:  # noqa: BLE001
                    pass
                provider_resolution = build_provider_resolution(
                    domain,
                    analyzer_results,
                    normalized_evidence=normalized_evidence,
                    catalogue=catalogue_resolution,
                )
                persist("provider_resolution", provider_resolution)
                analyzer_results["provider_resolution"] = provider_resolution
                enrichment_plan = build_enrichment_plan(
                    domain,
                    analyzer_results,
                    provider_resolution=provider_resolution,
                    catalogue_resolution=catalogue_resolution,
                    entity_resolution=entity_resolution,
                    coverage=coverage,
                    scope_plan=scope_plan,
                )
        except Exception as exc:  # noqa: BLE001
            failed_stages.add("supplier_research")
            logger.warning("Selective supplier research failed (%s)", type(exc).__name__)
    persist("enrichment_plan", enrichment_plan)
    analyzer_results["enrichment_plan"] = enrichment_plan

    # Stage 4: Build final report
    logger.info("Stage 4: Building final report...")
    analyzer_results["coverage"] = coverage
    if run_ai_analysis:
        analyzer_results["ai_analysis"] = {"status": "pending"}
    final_report = build_final_report(
        domain=domain,
        analyzer_results=analyzer_results,
        output_path=analysis_dir / "final_report.json",
        failed_stages=failed_stages,
    )
    if hydration_result is not None:
        final_report.setdefault("storage", {})["hydrate"] = hydration_result

    # Stage 5: DeepSeek AI summary from derived report only (no raw HTML/HAR).
    if run_ai_analysis:
        logger.info("Stage 5: Running DeepSeek company-intelligence summary...")
        ai_metadata = run_ai_summary(
            final_report,
            analysis_dir,
            company_name=company_name,
        )
        analyzer_results["ai_analysis"] = ai_metadata
        final_report["ai_analysis"] = ai_metadata
        final_report["readiness"] = assess_readiness(analyzer_results, failed_stages)
        analysis_dir.mkdir(parents=True, exist_ok=True)
        with open(analysis_dir / "final_report.json", "w", encoding="utf-8") as f:
            json.dump(final_report, f, indent=2, default=str)
        logger.info(
            "AI summary status: %s (%s)",
            ai_metadata.get("status"),
            ai_metadata.get("reason"),
        )

    bunny_result: Optional[Dict[str, Any]] = None
    storage_result: Optional[Dict[str, Any]] = None

    # Stage 6: Upload generated raw + analysis files to Bunny Storage (optional, non-fatal).
    if upload_to_bunny:
        logger.info("Stage 6: Uploading generated files to Bunny Storage...")
        bunny_targets = [path for path in (raw_dir, analysis_dir) if path.exists()]
        bunny_result = upload_paths(
            bunny_targets,
            key_root=bunny_key_root,
            client=bunny_client,
            collect_results=False,
        )
        env_prefix = str(bunny_result.get("prefix") or "").strip("/")
        logical_prefix = f"data/{domain}/"
        bunny_result["s3_prefix"] = (
            f"{env_prefix}/{logical_prefix}" if env_prefix else logical_prefix
        )
        final_report.setdefault("storage", {})["bunny"] = bunny_result
        analysis_dir.mkdir(parents=True, exist_ok=True)
        with open(analysis_dir / "final_report.json", "w", encoding="utf-8") as f:
            json.dump(final_report, f, indent=2, default=str)
        logger.info(
            "Bunny storage status: %s (uploaded=%s unchanged=%s errors=%s)",
            bunny_result.get("status"),
            bunny_result.get("uploaded"),
            bunny_result.get("unchanged"),
            bunny_result.get("error"),
        )

    # Stage 7: Persist derived report + S3 metadata to Supabase (optional, non-fatal).
    if save_to_supabase:
        logger.info("Stage 7: Saving report to Supabase...")
        storage_result = save_report_to_supabase(
            final_report,
            company_name=company_name,
            analysis_dir=analysis_dir,
            source_path=analysis_dir / "final_report.json",
            client=supabase_client,
        )
        final_report.setdefault("storage", {})["supabase"] = storage_result
        analysis_dir.mkdir(parents=True, exist_ok=True)
        with open(analysis_dir / "final_report.json", "w", encoding="utf-8") as f:
            json.dump(final_report, f, indent=2, default=str)
        logger.info(
            "Supabase storage status: %s (%s)",
            storage_result.get("status"),
            storage_result.get("reason"),
        )

    # Stage 8: Upload the final report again so S3 carries storage status from both backends.
    if (
        upload_to_bunny
        and bunny_result is not None
        and bunny_result.get("status") in {"completed", "partial"}
    ):
        result_final = upload_file(
            analysis_dir / "final_report.json",
            key_root=bunny_key_root,
            bucket=bunny_result.get("bucket"),
            client=bunny_client,
            force=True,
        )
        logger.info("Final report upload status: %s", result_final.get("status"))

    # Stage 9: Remove local raw/analysis only when remote persistence fully succeeded.
    cleanup_status = None
    if cleanup_local:
        remote_ok = (
            upload_to_bunny
            and bunny_result is not None
            and bunny_result.get("status") == "completed"
            and (
                not save_to_supabase
                or (storage_result is not None and storage_result.get("status") == "saved")
            )
        )
        if remote_ok:
            removed = []
            targets = [raw_dir, analysis_dir]
            if ephemeral_root is not None:
                targets.append(ephemeral_root)
            for target in targets:
                try:
                    resolved = Path(target).resolve()
                    if resolved in {Path("/"), PROJECT_ROOT.resolve()} or len(resolved.parts) < 4:
                        continue
                    if resolved.exists():
                        shutil.rmtree(resolved, ignore_errors=True)
                    if not resolved.exists():
                        removed.append(str(resolved))
                except OSError:
                    continue
            cleanup_status = {"status": "removed", "paths": removed}
            logger.info("Local workspace cleanup removed %d paths", len(removed))
        else:
            cleanup_status = {"status": "kept", "reason": "remote_persistence_incomplete"}
            logger.warning("Keeping local files because remote persistence did not fully succeed")
    if cleanup_status is not None:
        logger.info("Local cleanup status: %s", cleanup_status.get("status"))

    logger.info("Report readiness: %s", final_report["readiness"])
    igaming = final_report.get("igaming_stack", {})
    exa = final_report.get("exa_research", {})
    logger.info(
        "Pipeline complete. Detected tech: %s, DNS infra: %s, SEO title: %s, "
        "iGaming observations: %d, Exa research: %s",
        final_report.get("tech_stack", {}).get("detected_technologies", []),
        final_report.get("dns_infra", {}).get("infra", {}).get("has_mail_exchange", False),
        final_report.get("seo_content", {}).get("page_title", ""),
        len(igaming.get("findings", [])),
        exa.get("status"),
    )

    return final_report


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    """Allow running as: python -m Intelligence.run_pipeline <company> <domain>"""
    import sys
    import argparse

    parser = argparse.ArgumentParser(description="Run the company intelligence pipeline")
    parser.add_argument("company_name", help="Human-readable company name")
    parser.add_argument("domain", help="Target domain (e.g. example.com)")
    parser.add_argument(
        "--no-scrapy",
        action="store_true",
        help="Skip Scrapy collection; assume raw/ already has artifacts",
    )
    parser.add_argument(
        "--analyzers",
        nargs="+",
        choices=[
            "tech_stack",
            "dns_infra",
            "seo_content",
            "igaming_stack",
            "contextual_evidence",
            "regulatory",
            "network_summary",
            "exa_research",
        ],
        default=list(DEFAULT_ANALYZERS),
        help="Analyzers to run (default: all)",
    )
    parser.add_argument(
        "--raw-dir",
        default=None,
        help="Path to raw data directory (overrides data/<domain>/raw/)",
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
        "--no-second-pass",
        action="store_true",
        help="Disable targeted Pass B scope collection",
    )
    parser.add_argument(
        "--no-supplier-research",
        action="store_true",
        help="Do not run the selective fifth Exa supplier-relationship direction",
    )

    parser.add_argument(
        "--require-ready",
        action="store_true",
        help="Exit with code 3 after writing a report that fails readiness checks",
    )
    parser.add_argument(
        "--no-supabase",
        action="store_true",
        help="Do not save the report to Supabase",
    )
    parser.add_argument(
        "--no-bunny",
        action="store_true",
        help="Do not upload generated files to Bunny Storage",
    )
    parser.add_argument(
        "--local-data",
        action="store_true",
        help="Use local data/ instead of an ephemeral temporary workspace",
    )
    parser.add_argument(
        "--keep-local",
        action="store_true",
        help="Keep the local workspace after successful remote persistence",
    )
    parser.add_argument(
        "--no-hydrate",
        action="store_true",
        help="Do not hydrate raw/analysis artifacts from Bunny when using --no-scrapy",
    )
    args = parser.parse_args()

    result = run_pipeline(
        company_name=args.company_name,
        domain=args.domain,
        raw_dir=Path(args.raw_dir) if args.raw_dir else None,
        analyzers=args.analyzers,
        run_scrapy_first=not args.no_scrapy,
        collect_infra=not args.no_infra,
        run_ai_analysis=not args.no_ai,
        collect_exa=not args.no_exa,
        collect_regulatory_data=args.regulatory,
        two_pass_collection=not args.no_second_pass,
        collect_supplier_research=not args.no_supplier_research,
        save_to_supabase=not args.no_supabase,
        upload_to_bunny=not args.no_bunny,
        ephemeral_workspace=not args.local_data and not args.raw_dir,
        hydrate_from_bunny=not args.no_scrapy and not args.no_hydrate,
        cleanup_local=not args.keep_local,
    )

    print(json.dumps(result, indent=2))
    if args.require_ready and not result["readiness"]["ready"]:
        raise SystemExit(3)
