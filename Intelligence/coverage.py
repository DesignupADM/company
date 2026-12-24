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

    coverage_ratio = round(len(completed) / substantive_total, 4) if substantive_total else 0.0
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
        "substantive_page_coverage": coverage_ratio,
        "collection_success": len(completed) > 0,
        "captures": substantive,
        "notes": [
            "robots.txt captures are auxiliary files and are excluded from substantive operator page coverage.",
            "A restricted/challenge or incomplete capture is not counted as completed coverage.",
            "Partial captures completed with warnings such as large_inline_omitted are flagged separately.",
        ],
    }
