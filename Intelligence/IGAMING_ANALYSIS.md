# iGaming Technology Evidence Flow

This document describes the iGaming analysis flow implemented in
`Intelligence/analyzers/igaming_stack.py`. Existing Scrapy capture extensions
in `company_scrapers/` are unchanged; the persistent generic `company` spider
supplies scoped HTML/HAR captures for the pipeline.

## Processing Layers

| Layer | What runs | AI calls |
|---|---|---:|
| L1 Documented integration matching | `stack_evidence.analyze()` on rendered HTML + HAR metadata (308 rules, 159 providers; 2 are generic storefront JSON catalogue extractors) | 0 |
| L2 Game catalogue classification | DOM supplier/title adapters (casino scope) + reviewed public catalogue rows or one approved public JSON listing in the HAR | 0 |
| L3 Evidence reconciliation | Aggregates findings by capture/provider/component and compares with the previous snapshot | 0 |
| L4 Commercial verification | Emits `review_queue` items only; never writes a CRM | 0 |

The engine is offline and passive: it does not execute JavaScript, replay
requests, probe infrastructure or send capture content to an AI model.

## Inputs

All inputs live under `data/<domain>/raw/`:

| File | Source | Purpose |
|---|---|---|
| `*.html` | Scrapy / Playwright capture | Rendered DOM evidence |
| `*.har` | Playwright network HAR | Request metadata (method/URL/status/MIME/resource type) |
| `capture_manifest.json` (optional) | Reviewer | Per-capture `scope`, `restricted`, `page_ref`, `observed_at`, `public_games` |
| `catalogue.json` (optional) | Reviewer | Normalized public game rows: `[{"supplier": "...", "title": "..."}]` |

Capture pairs are matched by filename stem (e.g. `network_example.com.har` +
`network_example.com.html`). HTML-only or HAR-only captures are supported.
`HarCaptureExtension` emits one HAR entry per file; the analyzer wraps those
entries in a temporary standard `log.entries` structure for the engine without
modifying the raw artifacts under `raw/`.

### Scope

`scope` must be one of `home`, `casino`, `sports`, `promotions`, `loyalty`,
`terms`, `other`. It is resolved from:

1. `capture_manifest.json` entry for the capture;
2. filename keywords (e.g. `example.com_casino_<uid>.html` → `casino`);
3. `network_*` captures, and `HarCaptureExtension` homepage captures named
   `<domain>_<uid>`, default to `home`; otherwise `other`.

Game catalogue evidence is only used for `scope="casino"`.

### Manifest example

```json
{
  "defaults": {"scope": "other"},
  "catalogue_file": "catalogue.json",
  "captures": {
    "network_example.com.har": {
      "scope": "casino",
      "restricted": false,
      "page_ref": null,
      "observed_at": "2026-12-23T10:00:00Z",
      "public_games": {
        "entry": 2,
        "list_path": "games",
        "supplier": "product",
        "title": "name"
      }
    }
  }
}
```

`public_games.entry` is a zero-based HAR entry index and is page-specific.
Never reuse the same index across unrelated HAR files. Never configure both
`public_games` and `catalogue.json` rows for the same capture; use normalized
rows for complex catalogue shapes.

### Restricted / incomplete captures

- `restricted: true` in the manifest, an obvious Cloudflare-style
  challenge page, or a country-block/geo-block iframe page produces
  `outcome: "incomplete"`, `reason: "access_restricted"` and warning
  `restricted_capture_skipped`.
- Invalid HAR/HTML, over-budget input, or missing page selection produces
  `outcome: "incomplete"` with a fixed reason code. Raw parse exceptions are
  never propagated into the output.
- Empty captures are never classified as "provider absent".

## Contextual evidence (separate from technical/game-catalogue evidence)

`Intelligence/analyzers/contextual_evidence.py` runs alongside the iGaming stack
analyzer and extracts static-HTML information that asset/script detection does
not cover:

- JSON-LD organization entities (`@graph` supported), with names, legal names,
  URLs, addresses, founding dates and identifiers.
- Contextual studio/provider listings from explicit `studioSlugs` /
  `providerSlugs` / `/providers/` links and operator marketing lists such as
  "Here are the studios behind the games".

Contextual listings use `evidence_state: "operator_disclosure"` and
`not_game_catalogue_evidence: true`. They are supplier mentions in operator
content, not proof of a technical integration, a specific game-catalogue row,
or a commercial relationship, and remain separate from `igaming_stack` findings.
`robots.txt` and access-restricted/challenge pages are skipped. The analyzer
writes `analysis/contextual_evidence.json` and is projected into the final
report and AI summary.

## Outputs

Written to `data/<domain>/analysis/`:

- `igaming_stack.json` — full analyzer output
- `final_report.json` — combined report (includes `igaming_stack`)
- `history/igaming_stack/<timestamp>.json` — L3 snapshots (minimal: captures,
  `(capture, scope, provider, component, state)` findings and conflict pairs)

### Evidence states

`asset_delivered`, `asset_revalidated`, `endpoint_observed`,
`redirect_followed`, `reference_only`, `untyped_response`,
`catalogue_pair`, `supplier_label`, `filter_label`, `title_hint`,
`attribution_text`.

### Analyzer result shape

```json
{
  "schema": "igaming_stack/1",
  "registry": {"version": "2353b66747424bae", "rule_count": 308, "provider_count": 159},
  "layers": {"L1_documented_integration_matching": {"ai_calls": 0}},
  "findings": [
    {
      "capture_id": "network_example.com",
      "scope": "casino",
      "provider": "Smartico",
      "component": "gamification",
      "category": "gamification_loyalty",
      "state": "reference_only",
      "signals": [{"rule": "sm_gf", "observations": ["button_command"]}],
      "review_required": true
    }
  ],
  "provider_summary": {},
  "categories": {},
  "evidence_state_counts": {},
  "warnings": [],
  "excluded_assets": {"fast_track": ["asset_not_successful"]},
  "conflicting_pairs": [],
  "review_queue": [],
  "history": {"baseline": false, "comparison": {}},
  "coverage": {"captures_total": 1, "completed_captures": 1},
  "captures": []
}
```

`findings` is aggregated by capture/provider/role; `provider_summary` rolls
observations up across captures. `primary_providers` is intentionally empty on
every capture — commercial attribution is never automated.

### L3 comparison

When a previous snapshot exists the analyzer compares only scopes with a
completed, non-restricted capture in both snapshots (`comparable_scopes`) and
reports:

- `new_components`, `state_changes`, `no_longer_observed`
- `new_conflicts`, `resolved_conflicts`
- `review_tasks` for research review

A previously observed component missing from the current capture is a
possible change only — never automatic evidence of churn.

## Usage

```python
from Intelligence.run_pipeline import run_pipeline

report = run_pipeline("Example Operator", "example.com")  # collection + analysis
```

Re-run analysis only (no Scrapy, no proxy cost):

```python
from Intelligence.analyzers import igaming_stack_analyze

result = igaming_stack_analyze(Path("data/example.com/raw"))
```

Or via CLI:

```bash
python3 -m Intelligence.run_pipeline "Example Operator" "example.com" \
  --no-scrapy --analyzers igaming_stack
```

Existing analyzer contract (`analyze(raw_dir: Path) -> dict`) is preserved;
`igaming_stack_analyze` additionally accepts `analysis_dir` and
`write_history` keyword arguments.

## Tests

```bash
python3 -m unittest discover -s Intelligence/tests -v
cd Promofy-Stack-Kit && python -m unittest discover -s tests
```
