"""Deterministic release checks for operator reports."""

MIN_COVERAGE = 0.95


def assess_readiness(results, failed_stages=()):
    coverage = results.get("coverage") or {}
    entity = results.get("entity_resolution") or {}
    primary = entity.get("primary_entity") or {}
    failures = set(failed_stages)
    for name, result in results.items():
        if name != "readiness" and isinstance(result, dict) and (
            "error" in result or result.get("status") in ("error", "failed")
        ):
            failures.add(name)

    reasons = []
    if failures:
        reasons.append("Failed stages include " + ", ".join(sorted(failures)))
    if not coverage.get("collection_success") or not coverage.get("substantive_pages_completed"):
        reasons.append("No completed substantive pages")
    failed = bool(reasons)

    if coverage.get("status") != "complete" or coverage.get("limited_scope"):
        reasons.append("Collection is incomplete")
    if (coverage.get("substantive_page_coverage") or 0) < MIN_COVERAGE:
        reasons.append(f"Page coverage is below {MIN_COVERAGE:.0%}")
    if coverage.get("missing_scopes"):
        reasons.append("Missing scopes include " + ", ".join(coverage["missing_scopes"]))
    if coverage.get("restricted_captures"):
        reasons.append(f"Restricted captures recorded ({coverage['restricted_captures']})")
    if "terms" not in (coverage.get("complete_scopes") or []):
        reasons.append("Terms and conditions coverage is incomplete")
    if (results.get("ai_analysis") or {}).get("status") in ("pending", "skipped"):
        reasons.append("Requested AI summary is unavailable")
    partial = bool(reasons)

    ai = results.get("ai_analysis") or {}
    if ai.get("status") == "completed":
        validation = ai.get("claim_validation") or {}
        if validation.get("status") != "passed" or validation.get("findings"):
            reasons.append("AI narrative requires evidence review")

    # The global entity flag also covers unrelated research claims.
    markets = entity.get("market_operators") or []
    resolved_markets = bool(markets) and all(
        m.get("status") == "matched" and m.get("holder_entity_id") and m.get("source_urls")
        for m in markets
    )
    if markets and not resolved_markets:
        reasons.append("Market operator evidence needs review")
    if (not primary.get("name") or primary.get("entity_match_confidence") != "high"
            or primary.get("review_required") or not (primary.get("website_operator") or resolved_markets)):
        reasons.append("Operator identity needs review")
    if entity.get("warnings"):
        reasons.append("Entity resolution warnings need review")
    if any(
        row.get("verification_status") != "official_register_match"
        or not row.get("holder_entity_id") or row.get("review_required")
        or not (row.get("official_source_url") or row.get("source_url"))
        for row in entity.get("licenses") or []
    ):
        reasons.append("Licence evidence or holder attribution needs review")

    status = "complete"
    if failed:
        status = "failed"
    elif partial:
        status = "partial"
    elif reasons:
        status = "requires_review"
    return {"status": status, "ready": not reasons, "reasons": reasons,
            "failed_stages": sorted(failures)}
