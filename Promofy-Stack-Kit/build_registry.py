"""Rebuild derived registries and the human-readable indicator reference."""

import csv
import json
import re
from collections import Counter
from pathlib import Path

root = Path(__file__).resolve().parent
rules = json.loads((root / "stack_evidence" / "rules.json").read_text(encoding="utf8"))

# Provider integration codes are catalogue/operator-scoped unless a global
# standard is independently confirmed.  Keep explicit per-operator mappings
# here so rebuilding the registry does not lose reviewed attributions.
DEFAULT_OPERATOR_PROVIDER_CODES = {
    "betus.com.pa": {
        "BS": "Betsoft",
        "DRG": "Dragon Gaming",
    },
}


def _slug(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").casefold()).strip("-") or "unknown"


def _build_provider_registry() -> None:
    by_provider = {}
    for rule in rules:
        if rule.get("kind") == "json":
            continue
        provider = str(rule.get("provider") or "").strip()
        if not provider:
            continue
        entry = by_provider.setdefault(provider, {
            "id": "provider_" + re.sub(r"[^a-z0-9]+", "_", provider.casefold()).strip("_"),
            "name": provider,
            "aliases": set(),
            "studio_aliases": set(),
            "roles": set(),
            "rule_ids": [],
            "source_urls": set(),
        })
        entry["aliases"].add(provider)
        entry["roles"].add(rule["role"])
        entry["rule_ids"].append(rule["id"])
        if rule.get("source"):
            entry["source_urls"].add(rule["source"])
        if rule.get("kind") in ("studio", "credit", "title"):
            for alias in str(rule.get("pattern") or "").split(","):
                alias = alias.strip()
                if alias:
                    entry["aliases"].add(alias)
                    if rule.get("kind") in ("studio", "credit"):
                        entry["studio_aliases"].add(alias)
        for code in rule.get("codes") or []:
            if isinstance(code, str) and code.strip():
                entry.setdefault("rule_codes", set()).add(code.strip())
    providers = []
    for name in sorted(by_provider):
        entry = by_provider[name]
        row = {
            "id": entry["id"],
            "name": name,
            "aliases": sorted(entry["aliases"]),
            "studio_aliases": sorted(entry["studio_aliases"]),
            "roles": sorted(entry["roles"]),
            "rule_ids": sorted(entry["rule_ids"]),
            "source_urls": sorted(entry["source_urls"])[:5],
        }
        if entry.get("rule_codes"):
            row["rule_codes"] = sorted(entry["rule_codes"])
        providers.append(row)
    target = root / "stack_evidence" / "provider_registry.json"
    target.write_text(
        json.dumps({"schema": "provider_registry/1", "providers": providers}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _build_game_registry() -> None:
    games = []
    for rule in rules:
        if rule.get("kind") != "title":
            continue
        aliases = [a.strip() for a in str(rule.get("pattern") or "").split(",") if a.strip()]
        if not aliases:
            continue
        title = aliases[0]
        slug = _slug(title.replace("'", "").replace("’", ""))
        artwork_slugs = []
        for candidate in (
            _slug(title),
            slug,
            _slug(title.replace("'", "")),
            re.sub(r"[^a-z0-9]+", "", title.casefold()),
        ):
            if candidate and candidate not in artwork_slugs:
                artwork_slugs.append(candidate)
        games.append({
            "id": "game_" + re.sub(r"[^a-z0-9]+", "_", title.casefold()).strip("_"),
            "title": title,
            "provider": rule.get("provider") or "",
            "aliases": aliases,
            "artwork_slugs": artwork_slugs,
            "source": rule.get("source", ""),
        })
    games.sort(key=lambda row: (row["title"].casefold(), row["id"]))
    target = root / "stack_evidence" / "game_registry.json"
    target.write_text(
        json.dumps({"schema": "game_registry/1", "games": games}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _build_provider_code_mappings() -> None:
    target = root / "stack_evidence" / "provider_code_mappings.json"
    existing = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("operators"), dict):
                existing = loaded["operators"]
        except (OSError, ValueError):
            existing = {}
    operators = {}
    for domain in sorted(set(DEFAULT_OPERATOR_PROVIDER_CODES) | set(existing)):
        mapping = dict(existing.get(domain) or {})
        for code, provider in (DEFAULT_OPERATOR_PROVIDER_CODES.get(domain) or {}).items():
            mapping.setdefault(code, provider)
        if mapping:
            operators[domain] = dict(sorted(mapping.items()))
    payload = {
        "schema": "provider_code_mappings/1",
        "description": "Provider integration codes are operator/catalogue-scoped unless independently confirmed global.",
        "global": {},
        "operators": operators,
    }
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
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
    "json": "Matched storefront JSON API path; project rows using configured field paths",
}
claim = {
    "asset": "Public client asset, subject to response checks",
    "path": "Endpoint/path reference only. Verify role, response and scope.",
    "title": "Title hint only. Pair with explicit supplier.",
    "studio": "Label only. Pair with title in same row.",
    "credit": "Text claim. Confirm scope and date.",
    "json": "Public catalogue row extraction only. Verify current playability and scope.",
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
_build_provider_registry()
_build_game_registry()
_build_provider_code_mappings()
print(
    len(rules),
    len({r["provider"] for r in rules if r["kind"] != "json"}),
    len({r["source"] for r in rules}),
    Counter(r["kind"] for r in rules),
)
