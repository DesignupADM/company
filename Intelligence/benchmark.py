"""Manually verified operator benchmark and regression scoring harness.

The benchmark is intentionally separate from provider-count growth: it scores
precision/recall against labelled operator profiles, checks entity/licence
matching and cross-entity contamination, tracks evidence references and
measures substantive collection coverage (excluding robots.txt).
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

SCHEMA = "benchmark_result/1"
DATASET_SCHEMA = "operator_benchmark/1"


def _norm(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _compact(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _unique(values: Iterable[Any]) -> List[str]:
    seen = set()
    output: List[str] = []
    for value in values:
        text = str(value or "").strip()
        key = _norm(text)
        if not key or key in seen:
            continue
        seen.add(key)
        output.append(text)
    return output


def _provider_sets(report: Dict[str, Any]) -> Tuple[Set[str], Set[str]]:
    igaming = report.get("igaming_stack") if isinstance(report.get("igaming_stack"), dict) else {}
    detected = {
        str(row.get("provider") or "").strip()
        for row in (igaming.get("findings") or [])
        if isinstance(row, dict) and str(row.get("provider") or "").strip()
    }
    contextual = report.get("contextual_evidence") if isinstance(report.get("contextual_evidence"), dict) else {}
    matched_contextual = {
        str(row.get("registry_provider") or "").strip()
        for row in (contextual.get("provider_summary") or {}).values()
        if isinstance(row, dict) and row.get("in_registry") and str(row.get("registry_provider") or "").strip()
    }
    for card in contextual.get("game_cards") or []:
        if isinstance(card, dict) and str(card.get("registry_provider") or "").strip():
            matched_contextual.add(str(card["registry_provider"]).strip())
    for row in contextual.get("provider_filters") or []:
        if isinstance(row, dict) and str(row.get("registry_provider") or "").strip():
            matched_contextual.add(str(row["registry_provider"]).strip())
    return detected, matched_contextual


def _set_metrics(expected: Set[str], detected: Set[str]) -> Dict[str, Any]:
    exp = {_norm(item): item for item in expected if _norm(item)}
    det = {_norm(item): item for item in detected if _norm(item)}
    tp = len(set(exp) & set(det))
    fp = len(set(det) - set(exp))
    fn = len(set(exp) - set(det))
    precision = 1.0 if not det and not exp else (tp / len(det) if det else 0.0)
    recall = 1.0 if not exp else tp / len(exp)
    return {
        "expected_count": len(exp),
        "detected_count": len(det),
        "true_positives": tp,
        "precision_true_positives": tp,
        "recall_true_positives": tp,
        "false_positives": fp,
        "false_negatives": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "missing": sorted(exp[key] for key in set(exp) - set(det)),
        "unexpected": sorted(det[key] for key in set(det) - set(exp)),
    }


def _license_matches(expected: str, detected: str) -> bool:
    exp = _compact(expected)
    det = _compact(detected)
    if not exp or not det:
        return False
    if exp == det:
        return True
    if len(exp) >= 3 and exp in det:
        return True
    if len(det) >= 3 and det in exp:
        return True
    return False


def _license_metrics(expected: List[str], detected: List[str]) -> Dict[str, Any]:
    expected_clean = _unique(expected)
    detected_clean = _unique(detected)
    matched_expected = {
        item for item in expected_clean
        if any(_license_matches(item, det) for det in detected_clean)
    }
    matched_detected = {
        item for item in detected_clean
        if any(_license_matches(exp, item) for exp in expected_clean)
    }
    precision = 1.0 if not detected_clean and not expected_clean else (
        len(matched_detected) / len(detected_clean) if detected_clean else 0.0
    )
    recall = 1.0 if not expected_clean else len(matched_expected) / len(expected_clean)
    return {
        "expected_count": len(expected_clean),
        "detected_count": len(detected_clean),
        "true_positives": len(matched_expected),
        "precision_true_positives": len(matched_detected),
        "recall_true_positives": len(matched_expected),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "missing": sorted(set(expected_clean) - matched_expected),
        "unexpected": sorted(set(detected_clean) - matched_detected),
    }


def _forbidden_contamination(report: Dict[str, Any], forbidden: List[str]) -> Dict[str, Any]:
    if not forbidden:
        return {"checked": 0, "contaminated": 0, "matches": []}
    entity = report.get("entity_resolution") if isinstance(report.get("entity_resolution"), dict) else {}
    funding = entity.get("funding") if isinstance(entity.get("funding"), dict) else {}
    corpus_parts: List[str] = []
    corpus_parts.extend(str(row.get("name") or "") for row in (entity.get("entities") or []) if isinstance(row, dict))
    corpus_parts.extend(str(row.get("target") or "") for row in (entity.get("relationships") or []) if isinstance(row, dict))
    for row in funding.get("funding_rounds") or []:
        if isinstance(row, dict):
            corpus_parts.extend(str(row.get(key) or "") for key in ("round", "amount", "date", "details"))
            corpus_parts.extend(str(item) for item in (row.get("investors") or []))
    for row in entity.get("people") or []:
        if isinstance(row, dict):
            corpus_parts.extend(str(row.get(key) or "") for key in ("name", "role", "details"))
    corpus = _compact(" ".join(corpus_parts))
    matches = [name for name in forbidden if _compact(name) and _compact(name) in corpus]
    return {
        "checked": len(forbidden),
        "contaminated": len(matches),
        "matches": matches,
    }


def _evidence_coverage(
    report: Dict[str, Any],
    detected_providers: Set[str],
    entity_names: List[str],
    license_numbers: List[str],
) -> Tuple[float, Dict[str, int]]:
    entity = report.get("entity_resolution") if isinstance(report.get("entity_resolution"), dict) else {}
    ledger = entity.get("evidence_ledger") if isinstance(entity.get("evidence_ledger"), list) else []
    evidence_providers = set()
    evidence_entity_ids = set()
    evidence_license_values = []
    for record in ledger:
        if not isinstance(record, dict):
            continue
        claim_type = str(record.get("claim_type") or "")
        claim_value = record.get("claim_value")
        if claim_type in {"uses_provider", "technical_provider_observation", "contextual_provider_listing"}:
            if isinstance(claim_value, dict):
                provider = claim_value.get("provider") or claim_value.get("target")
                if provider:
                    evidence_providers.add(_norm(provider))
            elif isinstance(claim_value, str):
                evidence_providers.add(_norm(claim_value))
        if claim_type == "legal_entity":
            evidence_entity_ids.add(str(record.get("entity_id") or ""))
        if claim_type == "holds_license":
            evidence_license_values.append(_compact(claim_value))
    covered = 0
    total = 0
    for provider in detected_providers:
        total += 1
        if _norm(provider) in evidence_providers:
            covered += 1
    for row in entity.get("entities") or []:
        if not isinstance(row, dict) or str(row.get("name") or "") not in set(entity_names):
            continue
        total += 1
        if row.get("evidence_count", 0) > 0 or str(row.get("entity_id") or "") in evidence_entity_ids:
            covered += 1
    for number in license_numbers:
        total += 1
        compact = _compact(number)
        if any(compact in item or item in compact for item in evidence_license_values if compact and item):
            covered += 1
        elif any(
            isinstance(row, dict) and _license_matches(str(row.get("license_number") or ""), number) and row.get("source_url")
            for row in (entity.get("licenses") or [])
        ):
            covered += 1
    rate = 1.0 if total == 0 else covered / total
    return round(rate, 4), {"covered": covered, "total": total}


def evaluate_case(case: Dict[str, Any], report: Dict[str, Any]) -> Dict[str, Any]:
    domain = str(case.get("domain") or report.get("domain") or "")
    detected_providers, matched_contextual = _provider_sets(report)
    expected_providers = set(case.get("expected_providers") or []) if "expected_providers" in case else None
    provider_metrics = (
        _set_metrics(expected_providers or set(), detected_providers)
        if expected_providers is not None else None
    )
    if case.get("expected_contextual_providers") is not None:
        contextual_metrics = _set_metrics(
            set(case.get("expected_contextual_providers") or []),
            matched_contextual,
        )
    else:
        contextual_metrics = None

    entity = report.get("entity_resolution") if isinstance(report.get("entity_resolution"), dict) else {}
    primary = entity.get("primary_entity") if isinstance(entity.get("primary_entity"), dict) else {}
    expected_primary = case.get("expected_primary_entity")
    primary_match = None
    if expected_primary:
        primary_match = _norm(expected_primary) == _norm(primary.get("name"))

    detected_entity_names = [
        str(row.get("name") or "")
        for row in (entity.get("entities") or [])
        if isinstance(row, dict) and str(row.get("name") or "").strip()
    ]
    entity_metrics = None
    if "expected_legal_entities" in case:
        entity_metrics = _set_metrics(
            set(case.get("expected_legal_entities") or []),
            set(detected_entity_names),
        )

    detected_licenses = [
        str(row.get("license_number") or "")
        for row in (entity.get("licenses") or [])
        if isinstance(row, dict) and str(row.get("license_number") or "").strip()
    ]
    regulatory = report.get("regulatory") if isinstance(report.get("regulatory"), dict) else {}
    detected_licenses.extend(
        str(row.get("license_number") or "")
        for row in (regulatory.get("records") or [])
        if isinstance(row, dict) and str(row.get("license_number") or "").strip()
    )
    license_metrics = None
    if "expected_licenses" in case:
        license_metrics = _license_metrics(
            list(case.get("expected_licenses") or []),
            detected_licenses,
        )

    contamination = _forbidden_contamination(report, list(case.get("forbidden_entities") or []))
    evidence_rate, evidence_counts = _evidence_coverage(
        report, detected_providers, detected_entity_names, detected_licenses
    )
    coverage = report.get("coverage") if isinstance(report.get("coverage"), dict) else {}
    coverage_ratio = coverage.get("substantive_page_coverage")
    if not isinstance(coverage_ratio, (int, float)):
        coverage_ratio = 0.0
    result = {
        "domain": domain,
        "company_name": case.get("company_name") or "",
        "verified_by": case.get("verified_by") or "unknown",
        "verified_at": case.get("verified_at"),
        "provider_metrics": provider_metrics,
        "contextual_provider_metrics": contextual_metrics,
        "primary_entity_expected": expected_primary,
        "primary_entity_detected": primary.get("name"),
        "primary_entity_match": primary_match,
        "entity_metrics": entity_metrics,
        "license_metrics": license_metrics,
        "cross_entity_contamination": contamination,
        "evidence_reference_coverage": evidence_rate,
        "evidence_counts": evidence_counts,
        "coverage": {
            "status": coverage.get("status"),
            "substantive_pages_completed": coverage.get("substantive_pages_completed", 0),
            "substantive_pages_total": coverage.get("substantive_pages_total", 0),
            "substantive_page_coverage": round(float(coverage_ratio), 4),
            "robots_files_ignored": coverage.get("robots_files_ignored", 0),
            "partial_captures": coverage.get("partial_captures", 0),
            "restricted_captures": coverage.get("restricted_captures", 0),
        },
        "notes": case.get("notes", ""),
    }
    return result


def _aggregate_set_metrics(results: List[Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    rows = [row for row in results if isinstance(row, dict)]
    if not rows:
        return None
    precision_tp = sum(
        int(row.get("precision_true_positives", row.get("true_positives", 0))) for row in rows
    )
    recall_tp = sum(
        int(row.get("recall_true_positives", row.get("true_positives", 0))) for row in rows
    )
    detected = sum(int(row.get("detected_count", 0)) for row in rows)
    expected = sum(int(row.get("expected_count", 0)) for row in rows)
    precision = 1.0 if not detected and not expected else (
        precision_tp / detected if detected else 0.0
    )
    recall = 1.0 if not expected else recall_tp / expected
    return {
        "true_positives": precision_tp,
        "false_positives": max(0, detected - precision_tp),
        "false_negatives": max(0, expected - recall_tp),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "expected_total": expected,
        "detected_total": detected,
    }


def evaluate_dataset(
    dataset: Dict[str, Any],
    reports: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    cases = dataset.get("cases") if isinstance(dataset.get("cases"), list) else []
    case_results: List[Dict[str, Any]] = []
    missing_reports: List[str] = []
    for case in cases:
        if not isinstance(case, dict):
            continue
        domain = str(case.get("domain") or "")
        report = reports.get(domain)
        if not isinstance(report, dict):
            missing_reports.append(domain)
            continue
        case_results.append(evaluate_case(case, report))

    provider_agg = _aggregate_set_metrics([row.get("provider_metrics") for row in case_results])
    contextual_agg = _aggregate_set_metrics([row.get("contextual_provider_metrics") for row in case_results])
    entity_agg = _aggregate_set_metrics([row.get("entity_metrics") for row in case_results])
    license_agg = _aggregate_set_metrics([row.get("license_metrics") for row in case_results])
    checked_forbidden = sum(row["cross_entity_contamination"]["checked"] for row in case_results)
    contaminated = sum(row["cross_entity_contamination"]["contaminated"] for row in case_results)
    contamination_rate = round(contaminated / checked_forbidden, 4) if checked_forbidden else 0.0

    evidence_covered = sum(row["evidence_counts"]["covered"] for row in case_results)
    evidence_total = sum(row["evidence_counts"]["total"] for row in case_results)
    evidence_rate = round(evidence_covered / evidence_total, 4) if evidence_total else 1.0
    total_substantive = sum(row["coverage"]["substantive_pages_total"] for row in case_results)
    completed_substantive = sum(row["coverage"]["substantive_pages_completed"] for row in case_results)
    collection_rate = round(completed_substantive / total_substantive, 4) if total_substantive else 0.0
    primary_checks = [
        row for row in case_results if row.get("primary_entity_match") is not None
    ]
    primary_accuracy = (
        round(sum(1 for row in primary_checks if row["primary_entity_match"]) / len(primary_checks), 4)
        if primary_checks else 1.0
    )

    entity_precision = entity_agg["precision"] if entity_agg else 1.0
    license_precision = license_agg["precision"] if license_agg else 1.0
    licence_entity_precision = round(min(entity_precision, license_precision), 4)
    metrics = {
        "cases_evaluated": len(case_results),
        "cases_requested": len(cases),
        "missing_reports": sorted(missing_reports),
        "provider_precision": provider_agg["precision"] if provider_agg else 1.0,
        "provider_recall": provider_agg["recall"] if provider_agg else 1.0,
        "contextual_registry_provider_precision": contextual_agg["precision"] if contextual_agg else None,
        "contextual_registry_provider_recall": contextual_agg["recall"] if contextual_agg else None,
        "entity_precision": entity_precision,
        "entity_recall": entity_agg["recall"] if entity_agg else 1.0,
        "primary_entity_accuracy": primary_accuracy,
        "license_precision": license_precision,
        "license_recall": license_agg["recall"] if license_agg else 1.0,
        "licence_and_entity_matching_precision": licence_entity_precision,
        "cross_entity_contamination_rate": contamination_rate,
        "evidence_reference_coverage": evidence_rate,
        "collection_success_rate": collection_rate,
    }
    targets = dataset.get("targets") if isinstance(dataset.get("targets"), dict) else {}
    checks: Dict[str, Dict[str, Any]] = {}
    comparison_map = {
        "provider_precision_min": ("provider_precision", "min"),
        "provider_recall_min": ("provider_recall", "min"),
        "licence_and_entity_matching_precision_min": ("licence_and_entity_matching_precision", "min"),
        "cross_entity_contamination_rate_max": ("cross_entity_contamination_rate", "max"),
        "evidence_reference_coverage_min": ("evidence_reference_coverage", "min"),
        "collection_success_rate_min": ("collection_success_rate", "min"),
    }
    for target_key, (metric_key, direction) in comparison_map.items():
        if target_key not in targets:
            continue
        threshold = targets[target_key]
        value = metrics.get(metric_key, 0.0)
        passed = value >= threshold if direction == "min" else value <= threshold
        checks[metric_key] = {
            "value": value,
            "threshold": threshold,
            "direction": f">={direction}" if direction == "min" else f"<={direction}",
            "passed": bool(passed),
        }
    if "operator_count_target" in targets:
        target_count = int(targets["operator_count_target"])
        checks["operator_count"] = {
            "value": len(case_results),
            "threshold": target_count,
            "direction": ">=",
            "passed": len(case_results) >= target_count,
        }
    if "initial_database_size_target" in targets:
        target_size = int(targets["initial_database_size_target"])
        checks["initial_database_size"] = {
            "value": len(case_results),
            "threshold": target_size,
            "direction": ">=",
            "passed": len(case_results) >= target_size,
        }

    return {
        "schema": SCHEMA,
        "dataset": dataset.get("name") or "operator_benchmark",
        "generated_at": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ).isoformat(),
        "metrics": metrics,
        "target_checks": checks,
        "all_automated_targets_passed": all(
            item["passed"] for key, item in checks.items() if key not in {"operator_count", "initial_database_size"}
        ) if checks else None,
        "cases": case_results,
        "missing_reports": sorted(missing_reports),
    }


def load_reports(reports_root: Path) -> Dict[str, Dict[str, Any]]:
    reports: Dict[str, Dict[str, Any]] = {}
    root = Path(reports_root)
    if not root.is_dir():
        return reports
    for path in sorted(root.glob("*/analysis/final_report.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict):
            domain = str(data.get("domain") or path.parents[1].name).lower()
            reports[domain] = data
    return reports


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate operator intelligence reports against a labelled benchmark")
    parser.add_argument(
        "--dataset",
        default=str(Path(__file__).with_name("benchmarks") / "operator_benchmark.json"),
    )
    parser.add_argument("--reports-root", default="data")
    parser.add_argument("--output", default="data/benchmark_results.json")
    parser.add_argument("--fail-on-automated-targets", action="store_true")
    args = parser.parse_args(argv)

    dataset = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    reports = load_reports(Path(args.reports_root))
    result = evaluate_dataset(dataset, reports)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(json.dumps(result, indent=2, default=str))
    if args.fail_on_automated_targets and result.get("all_automated_targets_passed") is False:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
