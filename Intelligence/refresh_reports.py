"""Reanalyse local benchmark captures into a new directory without network calls."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from Intelligence.ai_summary import build_short_summary
from Intelligence.benchmark import evaluate_dataset, load_reports
from Intelligence.bunny_storage import PROJECT_ROOT, upload_paths
from Intelligence.run_pipeline import run_pipeline


def write_comparison(output):
    """Render the benchmark comparison using the saved run outputs."""
    before, after = [json.loads((output / f"{name}.json").read_text(encoding="utf-8"))
                     for name in ("before", "after")]
    old_cases = {case["domain"]: case for case in before["cases"]}
    lines = ["# Historical report refresh", "",
             "All results use previously saved captures. Page counts measure completed captures. "
             "Coverage also reflects missing website sections. The summaries exclude AI narratives.", "",
             "| Measure | Previous reports | Refreshed reports |", "|---|---:|---:|"]
    for key in ("cases_evaluated", "pages_completed", "pages_total", "collection_success_rate",
                "evidence_reference_coverage", "primary_entity_accuracy", "permit_holder_accuracy",
                "market_operator_accuracy", "provider_precision", "provider_recall"):
        values = [result["metrics"][key] for result in (before, after)]
        formatted = ["—" if v is None else f"{v:.2%}" if isinstance(v, float) else str(v) for v in values]
        lines.append(f"| {key.replace('_', ' ').capitalize()} | {formatted[0]} | {formatted[1]} |")
    lines.extend(["", "Market scores check the presence of the new jurisdiction fields. Older files lack these fields.",
                  "Name matches include self-disclosures and do not establish licensing.",
                  "", "## Operator results", "",
                  "| Report | Prior coverage status | Current readiness | Completed pages | Coverage | Missing sections | Planned URLs |",
                  "|---|---|---|---:|---:|---|---:|"])
    actions = []
    for case in after["cases"]:
        domain = case["domain"]
        folder = output / domain / "analysis"
        report = json.loads((folder / "final_report.json").read_text(encoding="utf-8"))
        coverage = report["coverage"]
        prior = old_cases.get(domain, {}).get("coverage", {}).get("status") or "Unknown"
        targets = report.get("scope_discovery", {}).get("pass_b", {}).get("targets", [])
        missing = ", ".join(coverage.get("missing_scopes") or []) or "—"
        pages = f"{coverage['substantive_pages_completed']}/{coverage['substantive_pages_total']}"
        lines.append(f"| [{domain}]({domain}/analysis/company_intelligence.txt) | {prior} | "
                     f"{case['readiness']['status']} | {pages} | {coverage['substantive_page_coverage']:.1%} "
                     f"| {missing} | {len(targets)} |")
        actions.append(f"- [{domain}]({domain}/analysis/final_report.json) — "
                       + ". ".join(case["readiness"]["reasons"] or ["Ready"]))
    lines.extend(["", "## Differences from provider labels", ""])
    for case in after["cases"]:
        for label, key in (("Technical", "provider_metrics"), ("Contextual", "contextual_provider_metrics")):
            for field in ("missing", "unexpected"):
                names = (case.get(key) or {}).get(field)
                if names:
                    lines.append(f"- {case['domain']} — {label} {field} — " + ", ".join(names))
    lines.extend(["", "## Readiness findings", "", *actions])
    if after["missing_reports"]:
        lines.extend(["", "Missing reports include " + ", ".join(after["missing_reports"])])
    (output / "comparison.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def refresh(dataset, source, output):
    cases = dataset["cases"]
    domains = [case["domain"] for case in cases]
    if not domains or len(set(domains)) != len(domains) or any(
        not domain or domain in (".", "..") or Path(domain).name != domain for domain in domains
    ):
        raise ValueError("Expected distinct operator directory names")
    output.mkdir(parents=True, exist_ok=False)
    previous = load_reports(source)
    errors = {}
    for case in cases:
        domain = case["domain"]
        raw = source / domain / "raw"
        analysis = output / domain / "analysis"
        if not raw.is_dir() or not any(raw.iterdir()):
            errors[domain] = "missing_raw_captures"
            continue
        try:
            report = run_pipeline(
                case["company_name"], domain, raw_dir=raw, analysis_dir=analysis,
                run_scrapy_first=False, collect_infra=False, run_ai_analysis=False,
                collect_exa=False, collect_regulatory_data=False,
                two_pass_collection=False, collect_supplier_research=False,
            )
            check = report["readiness"]
            summary = build_short_summary(report, company_name=case["company_name"])
            notice = [f"Offline analysis of saved captures | {domain}",
                      "Readiness: " + check["status"], *check["reasons"], ""]
            (analysis / "company_intelligence.txt").write_text(
                "\n".join(notice) + "\n" + summary, encoding="utf-8"
            )
            print(domain, check["status"], flush=True)
        except Exception as exc:
            errors[domain] = type(exc).__name__
            print(domain, type(exc).__name__, flush=True)

    current = load_reports(output)
    for name, reports in (("before", previous), ("after", current)):
        result = evaluate_dataset(dataset, reports)
        (output / f"{name}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    manifest = {"mode": "offline", "requested": domains, "errors": errors,
                "generated": sorted(current), "missing_reports": result["missing_reports"]}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    write_comparison(output)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("data"))
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--no-bunny",
        action="store_true",
        help="Do not upload the refresh output directory to Bunny Storage",
    )
    args = parser.parse_args()
    dataset = json.loads((Path(__file__).parent / "benchmarks/operator_benchmark.json").read_text())
    output = args.output or args.source / "refreshes" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    print(output, flush=True)
    manifest = refresh(dataset, args.source, output)
    if not args.no_bunny:
        storage = upload_paths([output], key_root=PROJECT_ROOT, collect_results=False)
        print(json.dumps({"bunny": storage}, indent=2, default=str), flush=True)
    return int(bool(manifest["errors"] or manifest["missing_reports"]))


if __name__ == "__main__":
    raise SystemExit(main())
