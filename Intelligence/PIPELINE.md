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
   writing bounded `raw/exa_<domain>.json`. Missing `EXA_API_KEY` records
   `status: "skipped"` / `reason: "missing_api_key"` without network calls.
3. **Deterministic analysis** — `tech_stack`, `dns_infra`, `seo_content`,
   `igaming_stack`, `network_summary`, and `exa_research` write
   `data/<domain>/analysis/<analyzer>.json` and `final_report.json`.
   - L1–L3 iGaming matching remains AI-free.
   - iGaming registry: `Promofy-Stack-Kit/stack_evidence/rules.json`
     (276 rules / 139 providers at last update). Rules support host assets,
     path/endpoint regexes with optional host/host_suffix/host_prefix/method
     constraints, bundle/server-side GTM paths, redirect-chain tracking,
     inline JS, markup, credits, studio labels and game-title hints.
     `Promofy-Stack-Indicators.csv` is regenerated from the JSON registry via
     `python3 Promofy-Stack-Kit/build_registry.py`.
   - `network_summary` emits only sanitized host-level counts and failed/aborted
     request metadata (no paths for successful requests, queries, headers, or
     bodies).
   - `exa_research` normalizes Exa directions into per-claim evidence states
     (`cited_external_claim` / `uncited_external_claim`) with confidence,
     citations, warnings and review flags; raw highlights are never copied out
     of `raw/`.
4. **DeepSeek summary** — `Intelligence/ai_summary.py` sends only a projected,
   bounded digest of the derived report (including derived Exa claims and
   citations, but no raw highlights) to DeepSeek and writes
   `analysis/company_intelligence.txt` plus `analysis/ai_analysis.json`.

## Artifacts

```text
data/<domain>/
  raw/       # HTML, HAR, TXT summaries, DNS/TLS JSON, exa_<domain>.json, items JSON
  analysis/  # per-analyzer JSON (incl. exa_research.json), final_report.json,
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
