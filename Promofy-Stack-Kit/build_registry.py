"""Rebuild the human-readable reference from the bundled JSON registry."""

import csv
import json
from collections import Counter
from pathlib import Path

root = Path(__file__).resolve().parent
rules = json.loads((root / "stack_evidence" / "rules.json").read_text(encoding="utf8"))
channels = {
    "asset": "HTML script src or HAR GET",
    "path": "HAR request path/endpoint (optional host/method constraints)",
    "attribute": "HTML component attribute",
    "element": "HTML custom element",
    "command": "Inline JS or button onclick",
    "pair": "Inline JS, both in same script",
    "package": "Inline JS import statement",
    "call": "Inline JS call",
    "credit": "Rendered attribution line",
    "title": "Casino game title or approved public listing",
    "studio": "Casino provider label or approved public listing",
}
claim = {
    "asset": "Public client asset, subject to response checks",
    "path": "Endpoint/path reference only. Verify role, response and scope.",
    "title": "Title hint only. Pair with explicit supplier.",
    "studio": "Label only. Pair with title in same row.",
    "credit": "Text claim. Confirm scope and date.",
}
with (root / "Promofy-Stack-Indicators.csv").open(
    "w", newline="", encoding="utf-8-sig"
) as f:
    w = csv.writer(f)
    w.writerow(
        [
            "rule_id",
            "provider",
            "component",
            "channel",
            "kind",
            "pattern_display",
            "claim_limit",
            "caution",
            "source_url",
        ]
    )
    for r in sorted(
        rules,
        key=lambda row: (row["provider"].lower(), row["role"], row["kind"], row["id"]),
    ):
        pattern = r["pattern"]
        if r["kind"] == "path":
            constraints = []
            if r.get("host"):
                constraints.append(f"host={r['host']}")
            if r.get("host_suffix"):
                suffix = r["host_suffix"]
                suffix = ",".join(suffix) if isinstance(suffix, list) else str(suffix)
                constraints.append(f"host_suffix={suffix}")
            if r.get("host_prefix"):
                prefix = r["host_prefix"]
                prefix = ",".join(prefix) if isinstance(prefix, list) else str(prefix)
                constraints.append(f"host_prefix={prefix}")
            if r.get("methods"):
                constraints.append(f"methods={','.join(r['methods'])}")
            if constraints:
                pattern = "; ".join(constraints + [pattern])
        if pattern[:1] in ("@", "-", "+", "="):
            pattern = "'" + pattern
        w.writerow(
            [
                r["id"],
                r["provider"],
                r["role"],
                channels[r["kind"]],
                r["kind"],
                pattern,
                claim.get(r["kind"], "Reference only. No proof of execution."),
                r["limit"],
                r["source"],
            ]
        )
print(
    len(rules),
    len({r["provider"] for r in rules}),
    len({r["source"] for r in rules}),
    Counter(r["kind"] for r in rules),
)
