# Intelligence Pipeline

Stages for each company/domain:

1. **Scrapy collection** — `company_scrapers/company_scrapers/spiders/company.py`
   writes HTML/HAR captures to `data/<domain>/raw/`.
   - Per-domain session/Cloudflare handling, sticky Webshare proxy selection and
     rotation, Browserless fallback, and HAR/TXT capture live in the scraper
     project.
   - `HarCaptureExtension` writes per-page `<domain>_<uid>.har/.html`; the
     `NetworkHarExtension` writes full `network_<domain>.har/.html/.txt` using
     the selected sticky proxy.
   - `scripts/har_to_txt.py` converts both standard HAR logs and single-entry
     HAR files to request-summary `.txt` files.
2. **Infrastructure collection** — `Intelligence/runners/infra_runner.py`
   collects public DNS records via DNS-over-HTTPS (`A`, `AAAA`, `MX`, `TXT`,
   `_dmarc`, `NS`, `CNAME`) and TLS certificate metadata, writing
   `raw/dns_<domain>.json` and `raw/tls_<domain>.json`.
2b. **External company research** — `Intelligence/runners/exa_runner.py`
   runs focused Exa Deep Search directions (management, funding, licenses,
   company_profile) with structured output schemas and field-level grounding,
   writing bounded `raw/exa_<domain>.json`. A fifth direction,
   `technology_and_supplier_relationships`, can be added selectively by the
   enrichment planner (PAM/sportsbook partnerships, CRM/gamification
   implementations, game aggregation agreements, case studies, migrations)
   without re-running the four baseline directions. Missing `EXA_API_KEY`
   records `status: "skipped"` / `reason: "missing_api_key"` without network
   calls.
3. **Deterministic analysis (Pass A)** — `tech_stack`, `dns_infra`,
   `seo_content`, `igaming_stack`, `contextual_evidence`, `regulatory`,
   `network_summary`, and `exa_research` write
   `data/<domain>/analysis/<analyzer>.json`.
   - L1–L3 iGaming matching remains AI-free.
   - iGaming registry: `Promofy-Stack-Kit/stack_evidence/rules.json`
     (308 rules / 159 providers at last update; includes 2 generic
     storefront JSON catalogue extractors). Rules support host assets,
     path/endpoint regexes with optional host/host_suffix/host_prefix/method
     constraints, bundle/server-side GTM paths, redirect-chain tracking,
     inline JS, markup, credits, studio labels and game-title hints.
     `build_registry.py` regenerates `Promofy-Stack-Indicators.csv` plus
     derived `provider_registry.json`, `game_registry.json` and
     `provider_code_mappings.json`.
   - `network_summary` emits only sanitized host-level counts and failed/aborted
     request metadata (no paths for successful requests, queries, headers, or
     bodies).
   - `exa_research` normalizes Exa directions into per-claim evidence states
     (`cited_external_claim` / `uncited_external_claim`) with confidence,
     citations, warnings and review flags; raw highlights are never copied out
     of `raw/`.
   - `contextual_evidence` extracts JSON-LD organizations, studio/provider
     listings, provider filters and game cards from static HTML. Cards resolve
     through canonical title/game aliases, reusable game registry, artwork and
     operator-scoped provider-code mappings (e.g. BetUS `BS` → Betsoft).
     Contextual/ catalogue evidence stays separate from technical integration
     proof; robots/challenge pages are skipped.
   - `regulatory` reads `raw/regulatory_<domain>.json` offline and emits
     `regulatory_verification` records, source authenticity checks and explicit
     reconciliation statuses (`licence_claimed`, `official_record_matched`,
     `official_record_not_found`, `register_unavailable`,
     `jurisdiction_not_queried`, `enforcement_action_confirmed`,
     `market_exit_documented`).
3a. **Shared normalized evidence** — `evidence_normalizer.py` builds one
   bounded, redacted observation layer per run (`analysis/evidence_normalized.json`):
   capture/page scope, market, artifact refs, host, redacted path, query keys
   only, status, first/third-party classification, timestamps and stable
   evidence IDs. Raw HTML, HAR headers, cookies, bodies and query values are
   never copied.
3b. **Two-pass intelligent scope discovery** — `scope_discovery.py` assesses
   captured scopes and missing intelligence gaps (casino/slots/live dealer,
   sportsbook, promotions/CRM, loyalty/gamification, privacy/cookie
   subprocessors, terms/licensing) from Pass A HTML and analyzers. If
   `two_pass_collection` is enabled, only targeted same-site URLs that can fill
   gaps are collected in Pass B (`COMPANY_TARGET_URLS`, `COMPANY_TARGETED_ONLY`),
   then analysis is refreshed. Targets never retain query values.
3c. **Canonical catalogue resolution** — `catalogue_resolution.py` resolves
   extracted cards via explicit/provider-code/title/artwork/fuzzy sequence using
   the shared game registry and operator-scoped code mappings, flagging
   conflicts/ambiguity for review.
3d. **Entity resolution before regulatory routing** — `entity_resolution.py`
   resolves legal entities, brands, domains, licences, typed relationships and
   people status, quarantines unrelated same-name research claims, and writes
   `entity_resolution.json`. `regulatory/routing.py` then selects only
   regulators linked to resolved entities, claimed jurisdictions or licence
   authorities. Official collection (opt-in `--regulatory`) writes
   `raw/regulatory_<domain>.json` with the plan, inquiries, source authenticity
   and reconciliation statuses, and entity resolution is refreshed.
3e. **Central provider resolution** — `provider_resolution.py` merges
   technical findings, technology detections, catalogue cards, operator
   disclosures and external claims into canonical provider records. It keeps
   relationship stages separate (`technical_delivery`, `catalogue_observation`,
   `operator_disclosure`, `named_game_attribution`, `external_claim`) and
   always marks `commercial_contract` as unverified.
3f. **Selective enrichment planner** — `enrichment_planner.py` maps findings to
   free/cached actions, targeted paid research, regulator lookups, supplier
   relationship research or explicit unresolved preservation. It is
   deterministic, cache-aware (`data/enrichment_cache.json`) and never makes
   network calls itself.
   - Post-processing `coverage` distinguishes complete/partial/restricted
     captures and excludes `robots.txt` from substantive coverage; writes
     `coverage.json`.
4. **DeepSeek summary** — `Intelligence/ai_summary.py` sends only a projected,
   bounded digest of the derived report (including derived Exa claims and
   citations, entity resolution, contextual/catalogue/provider resolution,
   regulatory plans/reconciliation, enrichment/scope plans and coverage, but
   no raw highlights) to DeepSeek and writes `analysis/company_intelligence.txt`
   plus `analysis/ai_analysis.json`.

## Artifacts

```text
data/<domain>/
  raw/       # HTML, HAR, TXT summaries, DNS/TLS JSON, exa_<domain>.json,
             # regulatory_<domain>.json, items JSON
  analysis/  # per-analyzer JSON (incl. exa_research.json,
             # contextual_evidence.json, regulatory.json),
             # evidence_normalized.json, scope_discovery.json,
             # catalogue_resolution.json, regulatory_plan.json,
             # entity_resolution.json, provider_resolution.json,
             # enrichment_plan.json, coverage.json, final_report.json,
             # company_intelligence.txt, ai_analysis.json,
             # history/igaming_stack/*.json
```

## Configuration

Secrets are git-ignored and should be stored with mode `600`:

- `company_scrapers/.env` — `WEBSHARE_PROXY_LIST_URL`, optional
  `WEBSHARE_STICKY_PROXIES`, `BROWSERLESS_TOKEN`, `DEEPSEEK_API_KEY`, and
  `EXA_API_KEY` (the AI summary and Exa loaders also read the project root `.env`).
- `company_scrapers/.webshare_proxies.json` — cached proxy list downloaded from
  the configured Webshare URL.

Optional AI variables: `DEEPSEEK_MODEL` (default `deepseek-chat`),
`DEEPSEEK_API_BASE` (default `https://api.deepseek.com`).

Optional Exa variables: `EXA_API_BASE` (default `https://api.exa.ai`),
`EXA_SEARCH_TYPE` (default `deep`; supports `deep-lite`, `auto`, ...),
`EXA_NUM_RESULTS` (default `6`), `EXA_TIMEOUT_SECONDS` (default `120`).

If the DeepSeek key is missing, the pipeline still completes and records
`status: "skipped"`, `reason: "missing_api_key"` in `ai_analysis.json`.
If the Exa key is missing, `raw/exa_<domain>.json` records `status: "skipped"`,
`reason: "missing_api_key"` and `analysis/exa_research.json` propagates the
skipped status without failing the pipeline.

## CLI

```bash
# Full scrape + infrastructure + analysis + DeepSeek summary
python3 -m Intelligence.run_pipeline "Company" example.com

# Re-run analysis using existing raw captures
python3 -m Intelligence.run_pipeline "Company" example.com --no-scrapy

# Optional skips
python3 -m Intelligence.run_pipeline "Company" example.com --no-infra --no-ai

# Reuse existing Exa raw research without new Exa calls
python3 -m Intelligence.run_pipeline "Company" example.com --no-scrapy --no-exa

# Query official regulatory registers (network opt-in; jurisdiction-routed after entity resolution)
python3 -m Intelligence.run_pipeline "Company" example.com --regulatory

# Disable targeted Pass B scope collection or selective fifth Exa direction
python3 -m Intelligence.run_pipeline "Company" example.com --no-second-pass --no-supplier-research
```

## Regulatory runner and benchmark

```bash
# Offline analysis reads raw/regulatory_<domain>.json if present
python3 -m Intelligence.runners.regulatory_runner casumo.com \
  --company-name "Casumo" --company-name "Casumo Services Limited" \
  --company-name "Keep Limited" --company-name "Recro Limited"

# Evaluate labelled operator benchmark and regression metrics
python3 -m Intelligence.benchmark --output data/benchmark_results.json
```

## Batch runner and pilot cadence

`Intelligence/batch_runner.py` runs `run_pipeline` sequentially over a CSV of
operators (`company_name,domain`), isolates per-domain failures and writes a
compact JSON summary:

```bash
# Day 1 full baseline
python3 -m Intelligence.batch_runner operators.csv --summary data/batch_day1.json

# Monthly diff: fresh scrape/analysis, reuse existing Exa raw artifact
python3 -m Intelligence.batch_runner operators.csv --no-exa \
  --summary data/batch_monthly_$(date +%Y%m).json
```

Weekly Exa Monitors cover news, partnerships, job postings and licensing
changes without a local crawl. See `Intelligence/PILOT_CADENCE.md` for the
schedule, Exa Monitors API payload example, cron configuration and Phase 2
sales-feedback guidance.
