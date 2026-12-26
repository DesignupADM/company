"""Collection coverage reporting.

Distinguishes substantive operator pages from auxiliary files such as
``robots.txt`` and separates complete, partial, restricted and incomplete
captures.  A completed browser process is not treated as complete content
accessibility when the capture was a challenge page or omitted large payloads.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

SCHEMA = "coverage/1"
_BASELINE_OPERATOR_SCOPES = {"home", "casino", "sports", "terms"}


def _is_robots(capture_id: str) -> bool:
    return "robots" in str(capture_id or "").casefold()


def build_coverage(
    domain: str,
    raw_dir: Path,
    results: Dict[str, Any],
) -> Dict[str, Any]:
    results = results if isinstance(results, dict) else {}
    igaming = results.get("igaming_stack") if isinstance(results.get("igaming_stack"), dict) else {}
    captures = igaming.get("captures") if isinstance(igaming.get("captures"), list) else []

    substantive: List[Dict[str, Any]] = []
    robots_captures: List[str] = []

    if captures:
        for capture in captures:
            if not isinstance(capture, dict):
                continue
            capture_id = str(capture.get("capture_id") or "")
            if _is_robots(capture_id):
                robots_captures.append(capture_id)
                continue
            coverage = capture.get("coverage") if isinstance(capture.get("coverage"), dict) else {}
            warnings = [str(item) for item in (capture.get("warnings") or [])]
            restricted = bool(coverage.get("restricted")) or capture.get("reason") == "access_restricted"
            outcome = str(capture.get("outcome") or "unknown")
            incomplete = outcome == "incomplete" or bool(capture.get("reason"))
            complete = not restricted and not incomplete
            partial = complete and bool(
                set(warnings) & {"large_inline_omitted", "asset_wrong_mime", "capture_parse_error"}
            )
            substantive.append({
                "capture_id": capture_id,
                "scope": capture.get("scope"),
                "outcome": outcome,
                "restricted": restricted,
                "incomplete": incomplete and not restricted,
                "complete": complete,
                "partial": partial,
                "warnings": warnings,
                "reason": capture.get("reason"),
            })
    else:
        # Fallback when the iGaming analyzer was not selected: inspect raw
        # capture stems directly.  robots.txt is never substantive coverage.
        raw_path = Path(raw_dir)
        stems = set()
        if raw_path.is_dir():
            stems.update(path.stem for path in raw_path.glob("*.html"))
            stems.update(path.stem for path in raw_path.glob("*.har"))
        for stem in sorted(stems):
            if _is_robots(stem):
                robots_captures.append(stem)
                continue
            substantive.append({
                "capture_id": stem,
                "scope": "unknown",
                "outcome": "captured",
                "restricted": False,
                "incomplete": False,
                "complete": True,
                "partial": False,
                "warnings": [],
                "reason": None,
            })

    substantive_total = len(substantive)
    completed = [row for row in substantive if row["complete"]]
    partial_rows = [row for row in completed if row["partial"]]
    restricted_rows = [row for row in substantive if row["restricted"]]
    incomplete_rows = [row for row in substantive if row["incomplete"]]

    if substantive_total == 0:
        status = "no_substantive_pages"
    elif len(completed) == substantive_total and not partial_rows:
        status = "complete"
    elif completed:
        status = "partial"
    elif restricted_rows and len(restricted_rows) == substantive_total:
        status = "restricted"
    else:
        status = "incomplete"

    capture_ratio = round(len(completed) / substantive_total, 4) if substantive_total else 0.0

    # Page-capture completeness is not site coverage: a home-page-only capture
    # must not be reported as 100% substantive coverage.  Scope discovery states
    # which site sections remain uncollected; use those explicit gaps plus a
    # conservative operator baseline when only the home page was captured.
    scope_plan = results.get("scope_discovery") if isinstance(results.get("scope_discovery"), dict) else {}
    pass_a = scope_plan.get("pass_a") if isinstance(scope_plan.get("pass_a"), dict) else {}
    pass_b = scope_plan.get("pass_b") if isinstance(scope_plan.get("pass_b"), dict) else {}
    captured_scope_rows = sorted({
        str(row.get("scope") or "other")
        for row in substantive
    })
    complete_scopes = sorted({
        str(row.get("scope") or "other")
        for row in completed
        if row.get("scope") not in {None, "", "other"}
    })
    expected_scopes = set(complete_scopes)
    for value in pass_a.get("captured_scopes") or []:
        if isinstance(value, str) and value and value != "other":
            expected_scopes.add(value)
    for value in pass_a.get("discovered_link_scopes") or []:
        if isinstance(value, str) and value and value != "other":
            expected_scopes.add(value)
    for row in (scope_plan.get("intelligence_gaps") or []):
        if isinstance(row, dict):
            value = str(row.get("scope") or "")
            if value and value != "other":
                expected_scopes.add(value)
    for row in (pass_b.get("targets") or []):
        if isinstance(row, dict):
            value = str(row.get("scope") or "")
            if value and value != "other":
                expected_scopes.add(value)
    if set(complete_scopes) <= {"home"}:
        expected_scopes.update(_BASELINE_OPERATOR_SCOPES)
    missing_scopes = sorted(expected_scopes - set(complete_scopes))
    scope_coverage = (
        round(len(set(complete_scopes) & expected_scopes) / len(expected_scopes), 4)
        if expected_scopes else capture_ratio
    )
    effective_ratio = round(min(capture_ratio, scope_coverage), 4)
    if missing_scopes and status == "complete":
        status = "partial"

    notes = [
        "robots.txt captures are auxiliary files and are excluded from substantive operator page coverage.",
        "A restricted/challenge or incomplete capture is not counted as completed coverage.",
        "Partial captures completed with warnings such as large_inline_omitted are flagged separately.",
        "Substantive page coverage combines completed captures with discovered scope coverage; a home-page-only capture is not 100% site coverage.",
    ]
    if missing_scopes:
        notes.append(
            "Expected operator scopes not yet captured: " + ", ".join(missing_scopes) + "."
        )
    return {
        "schema": SCHEMA,
        "domain": domain,
        "status": status,
        "substantive_pages_total": substantive_total,
        "substantive_pages_completed": len(completed),
        "partial_captures": len(partial_rows),
        "restricted_captures": len(restricted_rows),
        "incomplete_captures": len(incomplete_rows),
        "robots_files_ignored": len(robots_captures),
        "robots_captures_ignored": sorted(robots_captures),
        "substantive_page_coverage": effective_ratio,
        "capture_page_coverage": capture_ratio,
        "scope_coverage": scope_coverage,
        "captured_scopes": captured_scope_rows,
        "complete_scopes": complete_scopes,
        "expected_scopes": sorted(expected_scopes),
        "missing_scopes": missing_scopes,
        "limited_scope": bool(missing_scopes),
        "collection_success": len(completed) > 0,
        "captures": substantive,
        "notes": notes,
    }
