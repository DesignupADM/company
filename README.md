# Company Intelligence Platform

An evidence-first pipeline for researching iGaming operators and their websites:

```text
Scrapy collection -> DNS/TLS infrastructure + Exa company research
    -> deterministic analyzers -> sanitized network summary
    -> DeepSeek company profile (.txt)
```

The system is designed to answer **what technologies and vendors are publicly
observable on a company website**, preserve the strength of that evidence, and
produce a concise, reviewable company profile without sending raw captures to an
AI model.

## Direction and design principles

1. **Per-company isolation** - every domain gets its own
   `data/<domain>/raw/` and `data/<domain>/analysis/` tree. Captures, outputs
   and history stay together and can be re-analyzed independently.
2. **Raw evidence vs derived results** - HTML, HAR, TXT summaries and DNS/TLS
   metadata stay under `raw/`. Only derived JSON and the final AI profile are
   written under `analysis/`.
3. **Deterministic first** - iGaming stack matching (L1–L3) is rule-based,
   offline and AI-free. Same input and registry produce the same result.
4. **Conservative evidence states** - observations are classified as
   `asset_delivered`, `asset_revalidated`, `endpoint_observed`,
   `redirect_followed`, `reference_only`, `untyped_response`,
   `catalogue_pair`, `supplier_label`, `filter_label`, `title_hint` or
   `attribution_text`. No finding is treated as a confirmed commercial
   partnership; all observations are flagged for review.
5. **AI sees derived data only** - DeepSeek receives a projected, bounded digest
   of analyzer output. Raw HTML/HAR, headers, cookies, request bodies, secrets
   and noisy signal blobs are excluded.
6. **Failures are explicit** - challenge/geo-restricted captures become
   `incomplete` / `access_restricted`; failed/aborted requests (`-1`, 4xx/5xx)
   and excluded rules are reported with fixed reason codes rather than hidden.
7. **Extensible detection registry** - rules live in JSON and support host
   assets, path/endpoint regexes with host/method constraints, bundle and
   first-party API paths, inline JS, markup, credits, studio labels and game
   title hints. The human-readable CSV is generated from the same JSON.

## Architecture

### 1. Scrapy collection - `company_scrapers/`

- Persistent **`company`** spider in
  `company_scrapers/company_scrapers/spiders/company.py`.
  - Accepts `domain`, `company_name`, `start_url`/`url`, `scheme` via spider
    args or settings (`DOMAIN`, `COMPANY_NAME`, `COMPANY_START_URL`, ...).
  - Crawls the homepage plus up to `COMPANY_MAX_SCOPED_PAGES` same-site links
    matching `casino`, `sports`, `promotions`, `loyalty`, `terms`.
  - Uses the existing session, Cloudflare, Browserless and HAR infrastructure.
- **Session / anti-block flow**
  - `CloudflareSessionMiddleware` handles stored domain sessions, sticky
    Webshare proxies, Cloudflare challenges, age gates and country/geo/
    regulatory restriction pages.
  - Sticky proxy selection is kept per domain; blocked requests rotate to the
    next configured proxy before falling back.
  - Optional Browserless BAP fallback.
- **Capture extensions**
  - `HarCaptureExtension`: per-page `.har` + `.html` files.
  - `NetworkHarExtension`: Playwright full-network `network_<domain>.har`,
    `.html` and `.txt` request summary using the selected proxy.
- **Defaults vs pipeline**
  - Standalone Scrapy runs write to `har_captures/`.
  - The Intelligence pipeline overrides capture directories to
    `data/<domain>/raw/`.
- **HAR summaries**
  - `scripts/har_to_txt.py` converts both standard HAR logs and single-entry
    HarCapture HARs to request-summary `.txt` files.

### 2. Infrastructure collection - `Intelligence/runners/infra_runner.py`

Collects public metadata only:

- DNS-over-HTTPS: `A`, `AAAA`, `MX`, `TXT`, `NS`, `CNAME`, `_dmarc`
  -> `raw/dns_<domain>.json`
- TLS handshake metadata (protocol, cipher, issuer, subject, validity, SAN)
  -> `raw/tls_<domain>.json`

The `dns_infra` analyzer summarizes mail providers (e.g. Microsoft 365),
nameserver/DNS providers, IP addresses, SPF/DMARC and TLS posture. Collection
errors are isolated so the rest of the pipeline still runs.

### 2b. External company research (Exa) - `Intelligence/runners/exa_runner.py`

Runs four focused Exa Deep Search directions around the company name and
domain using structured output schemas and field-level grounding:

- **management** - founders, executives, board members, owners and key managers
- **funding** - funding rounds, investors, ownership and financial disclosures
- **licenses** - gambling/gaming/financial licenses, registrations and regulators
- **company_profile** - legal entity, registration, HQ, brands, markets and news

A selective fifth direction, **technology_and_supplier_relationships**, can be
run by itself when the enrichment planner identifies PAM/sportsbook, CRM,
gamification, game-aggregation, migration or supplier case-study gaps. It is
merged into the existing Exa artifact without re-running the four baseline
directions and is never triggered automatically for every company.

Results are bounded and written to `raw/exa_<domain>.json` (per-direction
status, result metadata, bounded highlights, structured content and grounding).
API keys are never stored. `EXA_SEARCH_TYPE` defaults to `deep`; only bounded
highlights are requested (no page text). If `EXA_API_KEY` is missing, the stage
writes `status: "skipped"`, `reason: "missing_api_key"` without network calls.
The `exa_research` analyzer converts the artifact into cited external claims
(`analysis/exa_research.json`): each grounded field is tagged
`cited_external_claim` or `uncited_external_claim`, keeps its `low` / `medium` /
`high` / `unknown` confidence and is marked `review_required`. Raw highlights
stay under `raw/` and are excluded from derived analysis and the AI digest.
See `Intelligence/EXA_RESEARCH.md`.

### 3. Deterministic analyzers - `Intelligence/analyzers/`

| Analyzer | Output |
|---|---|
| `tech_stack` | Detected technologies from HAR headers, script URLs, inline scripts, HTML markers and HAR request paths (e.g. Next.js, Webflow, Angular, NgRx, RTK Query, Module Federation, Lottie, Swiper, Video.js, Google Maps). No full HTML stored in signals. |
| `dns_infra` | Normalized DNS records, provider hints, SPF/DMARC status, IPs and TLS summary. |
| `seo_content` | Page titles, headings, meta tags, Open Graph, Twitter cards and JSON-LD. |
| `igaming_stack` | Promofy evidence engine results: findings, provider summary, evidence states, review queue, history comparison and warnings. |
| `network_summary` | Sanitized host-level counts, status/MIME distribution, aborted count and failed/aborted request paths. No successful URL paths, query strings, headers or bodies. |
| `exa_research` | External research directions (management, funding, licenses, company profile plus selective supplier relationships), grounded external claims with citations/confidence/evidence state, warnings, limitations and review flags. No raw highlights. |
| `contextual_evidence` | JSON-LD organizations, studio/provider listings/filters and game cards with title/artwork/operator-code catalogue resolution. |
| `regulatory` | Offline normalized official-register records, source authenticity checks and claim/record reconciliation statuses. |

**Orchestration/resolution layer:** `evidence_normalizer.py` (shared redacted
evidence), `scope_discovery.py` (two-pass targeted collection),
`catalogue_resolution.py` + reusable `game_registry.json` /
`provider_registry.json` / `provider_code_mappings.json`,
`entity_resolution.py`, `regulatory/routing.py` (jurisdiction-aware routing
after entity resolution), `provider_resolution.py` (canonical provider merge
with separate relationship stages) and `enrichment_planner.py` (deterministic-
first, cache-aware selective research). See `Intelligence/PIPELINE.md` and
`Intelligence/ROADMAP_IMPLEMENTATION.md`.

**Current iGaming registry:** `Promofy-Stack-Kit/stack_evidence/rules.json`
with **309 rules / 159 providers** (hash `f6229f6fd2cd7dbb`; includes 2 generic storefront JSON catalogue extractor rules). See
`Intelligence/IGAMING_ANALYSIS.md` and `Promofy-Stack-Kit/` for evidence
semantics.

### 4. DeepSeek company profile - `Intelligence/ai_summary.py`

- Sends only a projected digest of the final derived report (company/domain,
  SEO summary, detected technologies, DNS/TLS summary, sanitized network
  observations, iGaming findings/provider summary, derived Exa research claims
  and citations, exclusions/warnings and limitations).
- Cross-links matched external hosts and failed request paths to already
  matched `igaming_stack` providers and `tech_stack` technologies so the model
  does not describe matched hosts/endpoints as unclassified; raw URLs, headers
  and bodies remain excluded.
- Default model: `deepseek-chat`; optional `DEEPSEEK_MODEL` /
  `DEEPSEEK_API_BASE`.
- Writes:
  - `analysis/company_intelligence.txt` - structured plain-text profile with
    sections: Company Snapshot, Website and SEO, Technology Stack, iGaming Stack
    Evidence, External Research (Exa), Infrastructure, Evidence Gaps and
    Limitations, Review Next Actions.
  - `analysis/ai_analysis.json` - provider/model/status/usage/input digest.
- If `DEEPSEEK_API_KEY` is missing, the pipeline completes and records
  `status: "skipped"`, `reason: "missing_api_key"`; it does not fail.

## Repository layout

```text
Intelligence/
  run_pipeline.py          # orchestrator and CLI
  batch_runner.py          # sequential CSV batch runner for operator lists
  ai_summary.py            # DeepSeek summary stage
  report_builder.py        # final_report.json assembly
  evidence.py              # shared bounded evidence-record model
  evidence_normalizer.py   # shared redacted capture/request observation layer
  scope_discovery.py       # sitemap/navigation scope discovery and targeted URLs
  sitemap_discovery.py     # robots.txt / sitemap index / urlset parser
  catalogue_resolution.py  # reusable game/artwork/operator-code resolution
  provider_resolution.py   # canonical provider merge and relationship stages
  enrichment_planner.py    # selective, cache-aware research actions
  entity_resolution.py     # legal entities, brands, licences, relationships, funding quarantine
  coverage.py              # substantive coverage vs robots/restricted/partial captures
  benchmark.py             # labelled profile benchmark and regression metrics
  benchmarks/
    operator_benchmark.json
  analyzers/               # tech_stack, dns_infra, seo_content, igaming_stack,
                           # contextual_evidence, regulatory, network_summary, exa_research
  regulatory/              # official adapters (UKGC, MGA, Curaçao, Kahnawà:ke, Anjouan, Tobique TGC, Isle of Man, iGaming Ontario, Sweden, Spain, Belgium, Germany, Colombia, Philippines, Gibraltar, Georgia, Ukraine, Estonia) + routing/statuses
  runners/                 # scrapy_runner.py, infra_runner.py, exa_runner.py, regulatory_runner.py
  tests/
  PIPELINE.md
  IGAMING_ANALYSIS.md
  EXA_RESEARCH.md
  PILOT_CADENCE.md
  ROADMAP_IMPLEMENTATION.md

company_scrapers/
  company_scrapers/
    spiders/company.py     # persistent company spider
    settings.py            # env loading, proxy list/cache, middleware order
    middlewares.py         # sessions, proxies, challenges/geo-blocks, Browserless fallback
    challenges.py          # challenge/geo/age detection
    session_store.py       # per-domain sticky proxy & rotation state
    network_har.py         # Playwright full-network HAR + har_to_txt
    extensions/            # HAR/network/session extensions
  scripts/har_to_txt.py
  README.md

Promofy-Stack-Kit/
  stack_evidence/rules.json            # canonical 309-rule registry
  stack_evidence/provider_registry.json # canonical provider aliases/roles
  stack_evidence/game_registry.json    # reusable game title/artwork aliases
  stack_evidence/provider_code_mappings.json # operator-scoped integration codes
  stack_evidence/detector.py           # evidence engine
  stack_evidence/har.py                # streaming HAR metadata + redirect fields
  Promofy-Stack-Indicators.csv         # generated analyst view
  build_registry.py                    # regenerate CSV and derived registries from JSON
  tests/
  Promofy-Detection-Guide.md

data/<domain>/
  raw/       # HTML, HAR, network.txt, DNS/TLS JSON, Exa research JSON, items JSON
  analysis/  # per-analyzer JSON, final_report.json, company_intelligence.txt,
             # ai_analysis.json, history/igaming_stack/*.json
```

## Configuration and secrets

Secrets are kept in git-ignored `.env` files (mode `600`, never committed):

`company_scrapers/.env` (or project-root `.env` for AI loader):

```bash
WEBSHARE_PROXY_LIST_URL=https://proxy.webshare.io/api/v2/proxy/list/download/...
WEBSHARE_PROXY_COUNTRY_CODES=GE   # optional ISO country filter for proxy list (e.g. GE)
BROWSERLESS_TOKEN=...
DEEPSEEK_API_KEY=...
EXA_API_KEY=...
SUPABASE_URL=https://<project>.supabase.co
SUPABASE_PUBLISHABLE_KEY=sb_publishable_...
# optional server-side key preferred when present:
# SUPABASE_SECRET_KEY=sb_secret_...
# SUPABASE_SERVICE_ROLE_KEY=...
BUNNY_STORAGE_ZONE=<storage zone name / S3 bucket / access key id>
BUNNY_STORAGE_PASSWORD=<storage zone password / secret access key>
BUNNY_STORAGE_REGION=de            # de|ny|sg|uk|se|la|jh|syd
# optional:
# BUNNY_STORAGE_ENDPOINT=https://de-s3.storage.bunnycdn.com
# BUNNY_STORAGE_PREFIX=company-intelligence
# BUNNY_UPLOAD_MANIFEST=/path/to/.bunny_upload_manifest.json
# optional:
DEEPSEEK_MODEL=deepseek-chat
DEEPSEEK_API_BASE=https://api.deepseek.com
EXA_API_BASE=https://api.exa.ai
EXA_SEARCH_TYPE=deep            # deep-lite | deep | auto | ...
EXA_NUM_RESULTS=6
EXA_TIMEOUT_SECONDS=120
# optional direct proxy override:
# WEBSHARE_STICKY_PROXIES=http://user:pass@ip:port,...
```

- `company_scrapers/settings.py` loads the scraper `.env`, downloads the
  Webshare list when needed, and caches proxies in git-ignored
  `.webshare_proxies.json` (mode `600`).
- `Intelligence/ai_summary.py` loads `.env` from the project root first, then
  `company_scrapers/.env`.
- `Intelligence/supabase_store.py` reads `SUPABASE_URL` and
  `SUPABASE_PUBLISHABLE_KEY` from the process environment, project root `.env`
  or `company_scrapers/.env`. A server-side `SUPABASE_SECRET_KEY` /
  `SUPABASE_SERVICE_ROLE_KEY` is preferred automatically when present.
- `Intelligence/bunny_storage.py` reads `BUNNY_STORAGE_ZONE`,
  `BUNNY_STORAGE_PASSWORD`, `BUNNY_STORAGE_REGION` and optional endpoint/prefix
  values from the process environment, project root `.env` or
  `company_scrapers/.env`.
- Never commit `.env`, `.webshare_proxies.json` or raw captures.

### Supabase persistence

Reports and derived company summaries are stored in Supabase tables
`companies` and `company_reports` (schema: `supabase/schema.sql`). Only derived
`final_report.json` content and `company_intelligence.txt` are uploaded; raw
HTML/HAR captures, headers, cookies and secrets stay local.

1. Run `supabase/schema.sql` once in the Supabase SQL editor (creates tables,
   indexes, update triggers and RLS policies).
2. Run the pipeline normally - the CLI now saves reports automatically when
   Supabase credentials are configured; pass `--no-supabase` to disable it.
   Batch runs accept the same `--no-supabase` flag.
3. Sync existing local reports:

```bash
# Preview all top-level data/<domain>/analysis/final_report.json payloads
PYTHONPATH=. python -m Intelligence.supabase_store --sync --dry-run

# Save/update every domain report (idempotent per domain + generated_at)
PYTHONPATH=. python -m Intelligence.supabase_store --sync

# Save one report explicitly
PYTHONPATH=. python -m Intelligence.supabase_store \
  --report data/example.com/analysis/final_report.json
```

`--include-refreshes` also uploads timestamped reports under
`data/refreshes/`. Misconfigured or unavailable Supabase storage is recorded as
`storage.supabase` in `final_report.json` and never fails the local pipeline.
See `Intelligence/SUPABASE.md` for the table layout and security notes.

### Normalized web-app tables

In addition to the audit snapshot in `company_reports.report`, every saved
report is normalized into typed Supabase tables for web-app tables and filters:
`company_technologies`, `company_providers`, `company_licenses`,
`company_entities`, `company_people`, `company_games`,
`company_research_claims`, `company_web_infrastructure` and related tables.
Use `v_company_overview` for a flat company overview row. Existing reports can
be backfilled with:

```bash
PYTHONPATH=. python -m Intelligence.normalized_store --backfill
```

See `Intelligence/DATABASE_SCHEMA.md` for table definitions and example
queries.

### Bunny Storage (S3) uploads

Generated artifacts can also be uploaded to a Bunny Storage zone with S3
compatibility enabled. Object keys preserve project-relative paths (for example
`data/example.com/raw/network_example.com.har` and
`data/example.com/analysis/final_report.json`). Secrets such as `.env`,
`.webshare_proxies.json`, session cookies and Python caches are excluded.

Configure `BUNNY_STORAGE_ZONE`, `BUNNY_STORAGE_PASSWORD` and
`BUNNY_STORAGE_REGION` (the access key ID is the storage zone name and the
secret access key is the storage zone password). The pipeline CLI, batch runner
and regulatory register CLIs upload automatically when configured; pass
`--no-bunny` to disable. A local manifest (`.bunny_upload_manifest.json`)
skips unchanged files on repeat syncs; use `--force` to re-upload.

```bash
# Preview every file/key that would be uploaded under data/
PYTHONPATH=. python -m Intelligence.bunny_storage --sync data --dry-run

# Upload all existing generated files (data + standalone scraper captures)
PYTHONPATH=. python -m Intelligence.bunny_storage \
  --sync data company_scrapers/har_captures

# Upload one file or directory
PYTHONPATH=. python -m Intelligence.bunny_storage \
  --file data/example.com/analysis/final_report.json

# Force re-upload of a directory
PYTHONPATH=. python -m Intelligence.bunny_storage --sync data --force
```

The pipeline CLI uses an ephemeral temporary workspace by default (not local
`data/`), uploads to Bunny, upserts Supabase, then deletes the workspace only
after both remote writes succeed. Use `--local-data` to keep the old local
workflow or `--keep-local` to preserve the temporary workspace. With
`--no-scrapy`, existing `data/<domain>/` files are hydrated from Bunny first.
Remote reads/downloads are available via
`python -m Intelligence.bunny_storage --hydrate-domain <domain>` and
`python -m Intelligence.supabase_store --fetch-domain <domain>`.

Upload status is recorded as `storage.bunny` in `final_report.json`; missing
configuration records `skipped` without failing the pipeline. See
`Intelligence/BUNNY_STORAGE.md` for details.

## Usage

```bash
# Full run: scrape, DNS/TLS, deterministic analysis, DeepSeek summary
PYTHONPATH=. python3 -m Intelligence.run_pipeline "Company Name" example.com

# Analyze existing raw/ captures again (no new scrape)
PYTHONPATH=. python3 -m Intelligence.run_pipeline "Company Name" example.com --no-scrapy

# Skip optional stages
PYTHONPATH=. python3 -m Intelligence.run_pipeline "Company" example.com --no-infra --no-ai

# Reuse existing Exa raw research (skip new paid Exa calls)
PYTHONPATH=. python3 -m Intelligence.run_pipeline "Company" example.com --no-scrapy --no-exa

# Query official regulatory register adapters before analysis (network)
PYTHONPATH=. python3 -m Intelligence.run_pipeline "Company" example.com --regulatory
```

### Report readiness

For automated release, use `--require-ready`. The pipeline still writes and prints
the report, then exits with code 3 if `final_report.json` lacks a passing
`readiness.ready` result. By default the CLI preserves its existing exit behaviour.
Treat older reports without this field as unchecked. `coverage.collection_success`
only indicates that at least one substantive page completed.

Read `readiness.reasons` and `readiness.failed_stages` for details. In priority order,
the statuses are

- `failed` for no completed pages or detected stage failures
- `partial` for incomplete collection, coverage below 95%, missing terms,
  restricted captures or an unavailable requested AI summary
- `requires_review` for operator identity, entity warnings or licence evidence issues
- `complete` when all automated checks pass

The checks assess the evidence supplied by this run. They do not independently
verify AI claims or establish that all licences have been discovered. Disabling
AI explicitly with `--no-ai` permits a deterministic report to pass.

### AI narrative checks

After generation, the pipeline screens the English AI narrative against the
derived report. It checks common phrasings for operator identity, UKGC permit
numbers, holders and statuses, supplier delivery and sportsbook roles,
commercial relationships, enforcement denials, coverage and selected counts.

Generation can be `completed` while the narrative needs review. Inspect
`claim_validation` in `ai_analysis.json` or `ai_analysis.claim_validation` in
`final_report.json`. Findings identify a reason code, an evidence field and a
one-based line number starting at the first line of the AI narrative (normally
`COMPANY SNAPSHOT`). The deterministic short summary is excluded.

Flagged drafts retain their text with a review notice. Missing validation on a
completed AI run or any findings prevent readiness. Use `--require-ready` for
automated release. A passing screen means no configured patterns raised concerns.
Paraphrases, omissions and assertions outside these checks still need human review.

### Market-specific operator identity

Use `entity_resolution.market_operators` for questions about a specific market.
Each entry records the jurisdiction, status, candidate holders, permit numbers
and source URLs. Only a `matched` entry supplies a resolved holder for that
market. A `conflict` requires review. A missing market means the evidence
does not establish an operator there.

The `researched_entity` field identifies the company described by the external
profile. The legacy `primary_entity` can represent a unique registered holder
or the explicitly named principal company. Its name alone cannot establish
who operates every market. Domain relationships carry their own market scope.

### Regression checks

[GitHub Actions](.github/workflows/regression.yml) runs the three test suites
on pushes, pull requests and manual dispatch. The benchmark CLI tests create
two synthetic operator reports and deliberately change a permit number to
verify that the gate catches the regression. No private captures or paid
service credentials are required.

For local runs, use Python 3.12 with the crawler and stack kit requirements
installed, plus Playwright Chromium. From the repository root run

```bash
source company_scrapers/.venv/bin/activate
python -m pip install -r company_scrapers/requirements.txt -r Promofy-Stack-Kit/requirements.txt
python -m playwright install chromium
export COMPANY_SCRAPERS_DISABLE_DOTENV=1
python -m unittest discover -s Intelligence/tests
(cd Promofy-Stack-Kit && python -m unittest discover -s tests)
(cd company_scrapers && python -m unittest discover -s .)
```

With the 15 saved profiles available locally, compare current entity replay
against the [December baseline](Intelligence/benchmarks/baseline.md).

```bash
python -m Intelligence.benchmark --replay-entities \
  --baseline Intelligence/benchmarks/replay_floors.json \
  --output data/benchmark_regression.json
```

Exit code 1 indicates missing reports, unavailable metrics or a regression.
Inspect `regressions` in the output. Changes to the saved captures or labels
can also shift scores. Review the per-domain results before updating the
thresholds. A stable baseline can still miss release targets. Add
`--fail-on-automated-targets` to enforce both checks.

### Offline historical refresh

Run `python -m Intelligence.refresh_reports` from the repository root to
rebuild all benchmark profiles from their saved raw directories. The command
creates a timestamped folder under `data/refreshes/`. Use `--source` to select
another capture root or `--output` to name a new output directory. Existing
output directories are refused. No live collection or AI generation is run.

Start with `comparison.md` for the scores and links to deterministic summaries.
Check `manifest.json` for missing inputs or processing errors. A successful
batch means all files were generated. Check each report's readiness separately.
The original operator directories remain in place.

### Operator comparison

See the [15-domain benchmark baseline](Intelligence/benchmarks/baseline.md).
Run from the repository root with locally available reports.

```bash
python3 -m Intelligence.benchmark --output data/benchmark_saved.json
python3 -m Intelligence.benchmark --replay-entities --output data/benchmark_replay.json --fail-on-automated-targets
```

Replay recomputes entity resolution in memory using saved analyzer results.
Both modes apply current readiness rules. They leave operator files untouched.
The failure flag returns 1 for missed or unavailable quality targets or missing
reports. Population goals are tracked separately. Unlabelled dimensions return
JSON null. The metrics include the number of cases contributing labels.

### Evidence, entity resolution, regulatory and benchmark tools

```bash
# Collect normalized official-register matches into raw/regulatory_<domain>.json
PYTHONPATH=. python3 -m Intelligence.runners.regulatory_runner casumo.com \
  --company-name "Casumo" --company-name "Casumo Services Limited" \
  --company-name "Keep Limited" --company-name "Recro Limited"

# Score labelled operator profiles (precision/recall, entity/licence matching,
# contamination, evidence references, substantive coverage)
PYTHONPATH=. python3 -m Intelligence.benchmark \
  --dataset Intelligence/benchmarks/operator_benchmark.json \
  --reports-root data --output data/benchmark_results.json

# Scrape the full UKGC business-licence register into a dated local snapshot
# (JSON + TXT + manifest under data/regulatory/ukgc/)
PYTHONPATH=. python3 -m Intelligence.regulatory.ukgc_register

# Same flow offline from a saved ZIP or into a custom output root
PYTHONPATH=. python3 -m Intelligence.regulatory.ukgc_register \
  --zip-path ukgc-business-licence-data.zip --output-root data/regulatory/ukgc

# Scrape the full MGA licensee register, Dynamic Seal verification pages and
# enforcement register into a dated local snapshot (JSON + TXT + manifest
# under data/regulatory/mga/). Live fetching needs Playwright from
# company_scrapers/.venv and requests verification pages sequentially.
PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.mga_register \
  --request-delay 1.2

# Optional resumable verification-page cache, or offline from a saved payload
PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.mga_register \
  --verification-cache /path/to/verification-html-cache
PYTHONPATH=. python3 -m Intelligence.regulatory.mga_register \
  --payload-path mga-payload.json --output-root data/regulatory/mga

# Scrape the full Curaçao Gaming Authority (CGA) register PDFs into a dated
# local snapshot (JSON + TXT + manifest under data/regulatory/curacao/).
# Live PDF extraction needs pypdf from company_scrapers/.venv; the four dated
# PDF links are rediscovered from the official CGA register page each refresh.
PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.curacao_register \
  --request-delay 1.0

# Offline from a saved payload with pre-extracted PDF text (no pypdf needed)
PYTHONPATH=. python3 -m Intelligence.regulatory.curacao_register \
  --payload-path curacao-payload.json --output-root data/regulatory/curacao

# Scrape the Kahnawà:ke Gaming Commission (KGC) interactive permit holders,
# unlicensed URL alerts, land-based licensees, Logo Certificate Program page
# and every WordPress notice into a dated local snapshot (JSON + TXT +
# manifest under data/regulatory/kahnawake/). Uses only the Python standard
# library; requests are sequential with HTTP 429 retry/backoff.
PYTHONPATH=. python3 -m Intelligence.regulatory.kahnawake_register \
  --request-delay 1.0

# Offline from a saved payload
PYTHONPATH=. python3 -m Intelligence.regulatory.kahnawake_register \
  --payload-path kahnawake-payload.json --output-root data/regulatory/kahnawake

# Scrape the full Anjouan Gaming Authority licence register, suspended licences
# and revoked licences into a dated local snapshot (JSON + TXT + manifest under
# data/regulatory/anjouan/). Uses only the Python standard library; requests
# are sequential with HTTP 429 retry/backoff.
PYTHONPATH=. python3 -m Intelligence.regulatory.anjouan_register \
  --request-delay 1.0

# Offline from a saved payload
PYTHONPATH=. python3 -m Intelligence.regulatory.anjouan_register \
  --payload-path anjouan-payload.json --output-root data/regulatory/anjouan

# Scrape the Tobique Gaming Commission (TGC) License Holders register into a
# dated local snapshot (JSON + TXT + manifest under data/regulatory/tgc/).
# Domains are linked only with a verified official Tobique Shield seal result;
# optional --seal-verification-path / --seal-domain merge seal evidence.
PYTHONPATH=. python3 -m Intelligence.regulatory.tgc_register

# Offline from a saved payload and seal verification records
PYTHONPATH=. python3 -m Intelligence.regulatory.tgc_register \
  --payload-path tgc-payload.json \
  --seal-verification-path tgc-seals.json \
  --output-root data/regulatory/tgc

# Scrape the Isle of Man GSC current register download, company profiles,
# former holders page/download and comparison review ledger into a dated local
# snapshot (JSON + TXT + manifest under data/regulatory/iom/). Standard library
# only; downloads are discovered from the official pages each refresh.
PYTHONPATH=. python3 -m Intelligence.regulatory.iom_register \
  --request-delay 1.0

# Offline from a saved payload (XLSX downloads may be base64-encoded)
PYTHONPATH=. python3 -m Intelligence.regulatory.iom_register \
  --payload-path iom-payload.json --output-root data/regulatory/iom

# Scrape the iGaming Ontario Operators directory and AGCO registered operator
# page into a dated local snapshot under data/regulatory/ontario/. Directory
# presence is kept separate from optional AGCO registration details.
PYTHONPATH=. python3 -m Intelligence.regulatory.ontario_register \
  --request-delay 1.0

# Offline from a saved payload
PYTHONPATH=. python3 -m Intelligence.regulatory.ontario_register \
  --payload-path ontario-payload.json --output-root data/regulatory/ontario

# Scrape the Spelinspektionen (Sweden) register workbook and filter it to
# commercial online gaming and commercial betting licence classes only.
PYTHONPATH=. python3 -m Intelligence.regulatory.sweden_register \
  --request-delay 1.0

# Offline from a saved payload (XLSX workbook base64/bytes supported)
PYTHONPATH=. python3 -m Intelligence.regulatory.sweden_register \
  --payload-path sweden-payload.json --output-root data/regulatory/sweden

# Scrape the DGOJ (Spain) national online operator directory and every linked
# operator profile into a dated local snapshot under data/regulatory/spain/.
PYTHONPATH=. python3 -m Intelligence.regulatory.spain_register \
  --request-delay 1.0

# Offline from a saved payload
PYTHONPATH=. python3 -m Intelligence.regulatory.spain_register \
  --payload-path spain-payload.json --output-root data/regulatory/spain

# Scrape the Belgian Gaming Commission online A+, B+ and F1+ licence lists
# into a dated local snapshot under data/regulatory/belgium/.
PYTHONPATH=. python3 -m Intelligence.regulatory.belgium_register \
  --request-delay 1.0

# Offline from a saved payload
PYTHONPATH=. python3 -m Intelligence.regulatory.belgium_register \
  --payload-path belgium-payload.json --output-root data/regulatory/belgium

# Scrape the GGL Germany whitelist and filter it to online sports betting,
# virtual slots, online poker and internet horse betting.
PYTHONPATH=. python3 -m Intelligence.regulatory.germany_register \
  --request-delay 1.0

# Offline from a saved payload
PYTHONPATH=. python3 -m Intelligence.regulatory.germany_register \
  --payload-path germany-payload.json --output-root data/regulatory/germany

# Scrape the Coljuegos Colombia online operator register (holders, contract
# numbers, contract document links, licensed websites and customer service)
# into a dated local snapshot under data/regulatory/colombia/.
PYTHONPATH=. python3 -m Intelligence.regulatory.colombia_register \
  --request-delay 1.0

# Offline from a saved payload
PYTHONPATH=. python3 -m Intelligence.regulatory.colombia_register \
  --payload-path colombia-payload.json --output-root data/regulatory/colombia

# Scrape the PAGCOR Philippines PDF list of accredited gaming-system
# administrators, game offerings, brands, domains/URLs and suspension notes.
PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.philippines_register \
  --request-delay 1.0

# Offline from a saved payload (extracted layout text or PDF bytes)
PYTHONPATH=. python3 -m Intelligence.regulatory.philippines_register \
  --payload-path philippines-payload.json --output-root data/regulatory/philippines

# Scrape the Gambling Division Gibraltar licence-holder tables and every
# official Approved Brands PDF (licence holders, RGL licences, brands,
# whitelabels and explicitly published holder websites).
PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.gibraltar_register \
  --request-delay 0.2

# Offline from a saved payload (register HTML plus extracted PDF texts/files)
PYTHONPATH=. python3 -m Intelligence.regulatory.gibraltar_register \
  --payload-path gibraltar-payload.json --output-root data/regulatory/gibraltar

# Scrape the Revenue Service of Georgia gambling business permits register
# through its page-session API, filtering out promotional draws and unrelated
# permits and preserving company IDs, permit classes, numbers and terms.
PYTHONPATH=. python3 -m Intelligence.regulatory.georgia_register \
  --request-delay 1.0

# Offline from a saved payload (page HTML plus API/Data rows)
PYTHONPATH=. python3 -m Intelligence.regulatory.georgia_register \
  --payload-path georgia-payload.json --output-root data/regulatory/georgia

# Follow the PlayCity Ukraine homepage register link to the current official
# PDF and keep online casino, online poker and bookmaking issuing decisions,
# issue dates and original wording.
PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.ukraine_register \
  --request-delay 1.0

# Offline from a saved payload (page HTML plus extracted PDF text)
PYTHONPATH=. python3 -m Intelligence.regulatory.ukraine_register \
  --payload-path ukraine-payload.json --output-root data/regulatory/ukraine
```

The UKGC scraper follows `igaming-licence-sources.md`: it joins businesses,
licences, activities, trading names, domains and addresses by Account Number,
preserves white-label domain flags, validates against the previous snapshot
(unusual drops fail without replacing `latest.json`), and updates the
observation time without duplicating records when the download is unchanged.

The MGA scraper renders the JavaScript licensee register and joins each
company's authorisation cards by company GUID, then reads its official Dynamic
Seal verification page for exact licences, status, website URLs (domains kept
at licensee level with raw/host/stripped-domain/path), game types, service
providers, verticals, ADRs and optional sandbox participation. Enforcement
notices preserve the full register wording and are linked conservatively by
explicit registration, authorisation or licence number; they do not override
current register status. Content hashes cover canonical parsed data (not
dynamic Cloudflare tokens), so identical reads update `last_observed_at` and
`observation_count` without duplicating snapshots. Verification pages are
requested sequentially with backoff on HTTP 429; a challenge, partial fetch or
validation failure leaves the previous published snapshot intact and is
recorded under `failed/`.

The Curaçao scraper follows the CW direction in `igaming-licence-sources.md`:
it reads the official CGA register page, discovers the current dated online
gaming, enforcement, land-based and Article 5.17 LOK certificate-holder PDFs,
and downloads them sequentially with HTTP 429 retry/backoff. Online gaming and
enforcement PDFs are required; missing optional land-based or certificate PDFs
are recorded as warnings. Online rows preserve every published row (including
duplicate licence numbers across renewal/status rows), company registration
numbers, B2B/B2C type, issue/expiry dates and the full status wording in
`status_text` (for example `Assessment in progress`, administrative-appeal
wording, revocation qualifiers and blank statuses kept as `unspecified`).
Enforcement entries preserve full wording and are matched conservatively by
explicit licence number, falling back to company registration number only for
online licences; conflicts (licence/name/registration/status/effective-date
mismatches and dates outside the issued/expiry period) are flagged for review
and never override register status. The register PDFs publish no domains, so
domains are never inferred: the index records an explicit domain-absent status
and requires separate certificate evidence before linking a domain (the
Article 5.17 LOK list contains test labs and ADRs, not domain evidence).
Content hashes cover canonical parsed data including each document's
`Last updated` date, so identical reads update `last_observed_at` and
`observation_count` without duplicating snapshots. Validation failures,
partial reads, challenges or unusual count drops leave the previous published
snapshot intact and are recorded under `failed/`.

The Kahnawà:ke scraper follows the KH direction in `igaming-licence-sources.md`.
It preserves all five published licence categories (IGL, CPA, KPL, CSPA, LDSA),
the sole IGL holder stated in the category narrative (`Mohawk Internet
Technologies`), both CSPA holders, and every CPA operator/URL row. Blank URL
rows, the raw display URL and link `href`, locale paths and empty-text anchors
ignored during parsing are all preserved. It also reads the Identified
Unlicensed URLs page, land-based licensees and the Logo Certificate Program page
as supplemental official evidence (land-based facility websites are not treated
as certified interactive domains). Every WordPress post is fetched from the
public REST API-not only Interactive Gaming category posts, because some permit
notices are miscategorised-and notices preserve full text, dates, links, PDF
links and classified permit actions with effective dates. Notices are matched
conservatively by exact holder/facility name or certified domain; conflicts with
the stale register page (for example voluntary suspensions still listed, or a
temporary closure) are flagged for review and never override register status.
Content hashes cover canonical parsed data, so identical reads update
`last_observed_at` and `observation_count` without duplicating snapshots.
Challenges, partial reads, validation failures or unusual count drops leave the
previous published snapshot intact and are recorded under `failed/`.

The Anjouan scraper follows the AN direction in `igaming-licence-sources.md`.
It reads the official License Register page's embedded `ag-licence-data` JSON
and the Suspended Licences and Revoked Licences pages (`ag-suspended-data` and
`ag-revoked-data`), preserving B2B/B2C/whitelabeling licence type tokens,
licence numbers, issue/expiry dates and every published domain (raw value, host
with subdomains, www-stripped match domain and path). Holders, licences,
licence–domain links, aggregated domains and enforcement entries are stored as
separate index sections. Enforcement decisions are matched conservatively by
licence number; name/type/domain/date/status conflicts are flagged for review
and never override the published register row (`register_status_overridden` is
always `false`). Missing expiry dates are kept as `null`, unmatched enforcement
entries are retained as historical/former-licensee evidence, and only the
explicit revoked page supports revoked status. Content hashes cover canonical
parsed data (not cosmetic HTML changes), so identical reads update
`last_observed_at` and `observation_count` without duplicating snapshots.
Fetch, parse, validation or unusual-drop failures leave the previous published
snapshot intact and are recorded under `failed/`.

The Tobique (TGC) scraper follows the TGC direction in
`igaming-licence-sources.md`. It reads the License Holders table and preserves
each holder, licence type (B2B/B2C) and expiry date; the register publishes no
licence numbers or domains, so licence numbers stay `null`, status is derived
from expiry against the snapshot's `as_of_date`, and no domain is inferred from
a company name. Domains are linked only when an official Tobique Shield seal
(discovered from the operator page's `*.seals.thetgc.ca/tfn-seal.js` script or
direct validation link) is confirmed by the official validation endpoint for
that exact domain, holder, type and registered-website list. Seal conflicts
(expiry/type/holder/website mismatches, expired register rows) are flagged for
review. If the register page or official validation endpoint returns a
Cloudflare or AWS WAF challenge, the refresh stops, writes dated raw evidence
under `blocked/`, appends an open item to `manual_review_queue.jsonl`, and
never replaces `latest.json`; blocked seals are retained in the published index
without creating a domain link. Content hashes cover canonical parsed data, so
identical reads update `last_observed_at` and `observation_count` without
duplicating snapshots.

The Isle of Man (IOM) scraper follows the IOM direction in
`igaming-licence-sources.md`. It fetches the current Online Gambling Licensee
Register page (all company profiles) and its discovered current-register XLSX
download, plus the Former Online Gambling Licence Holders page and its
discovered former-holders XLSX download. The four source views are preserved
separately and compared without silently overwriting one with another:
download-vs-profile and former-page-vs-former-download disagreements (holder
only in one source, status, valid-from/valid-to, or OGRA licence type
differences) and current-vs-former overlaps become explicit `disagreements`
review records with values, reviewer flag and possible-name-match hints.
Domains come only from the official company profiles (raw/host/stripped
domain/path); former holders retain no inferred domains. Duplicate former-holder
tenures are preserved and paired by dates. Content hashes cover canonical parsed
data (row order, cosmetic HTML and hidden workbook sheets do not trigger
duplicates), so identical reads update `last_observed_at` and
`observation_count` without duplicating snapshots. Fetch, parse, validation or
unusual-drop failures leave the previous published snapshot intact and are
recorded under `failed/`.

The Ontario (ON) scraper follows the ON direction in
`igaming-licence-sources.md`. It reads the iGaming Ontario Operators directory
and preserves every contracted operator, its legal entity name, listed gaming
sites (URL, host/subdomain, stripped domain, path, query), site brand names,
offerings and declared operator/site counts. It separately reads the AGCO
List of Registered Internet Gaming Operators page, preserving the AGCO
statement and the link to the iGaming Ontario directory. The live AGCO page
publishes no per-operator registration rows, so directory presence is never
treated as AGCO registration proof: operators carry separate
`directory_presence` and `agco_registration_status` fields, and the AGCO
coverage gap is recorded explicitly. Optional structured AGCO registration
records (from the payload or an AGCO page table) are preserved in their own
`agco_registrations` section and reconciled without overwriting directory
presence; missing/inactive/unmatched registrations and declared-count
mismatches become review disagreements. Content hashes cover canonical parsed
data (site/operator/registration order, cosmetics and wrapper URLs do not
create duplicates), so identical reads update `last_observed_at` and
`observation_count` without duplicating snapshots. Fetch, parse, validation or
unusual-drop failures leave the previous published snapshot intact and are
recorded under `failed/`.

The Sweden (SE) scraper follows the SE direction in
`igaming-licence-sources.md`. It reads the official Licensregister page for
dated context and downloads the official LicenseRegistryExcel workbook. Every
workbook row is classified by the published `Licenstyp` value, but only the
commercial online (`Kommersiellt online`, id 20) and commercial betting
(`Kommersiellt vadhållning`, id 21) licence classes enter the index; all other
classes (land-based casino, state lottery, software, charitable/bingo, etc.)
are retained only in filter counts. Operators, licences keyed by published
`Inlösar-ID`, validity dates, status, addresses, workbook row indexes and
website links (raw URL, host/subdomain, stripped domain, path) are preserved.
Non-domain website values such as `App: GGPoker` are kept as raw values with a
warning and never guessed into domains; blank expiry dates stay `null` with
`is_open_ended: true`. Content hashes cover canonical parsed data and filter
counts, so identical reads update `last_observed_at` and `observation_count`
without duplicating snapshots. Fetch, parse, validation or unusual-drop
failures leave the previous published snapshot intact.

The Spain (ES) scraper follows the ES direction in
`igaming-licence-sources.md`. It reads the paginated DGOJ "Buscador de
operadores" directory, then follows every listed national online operator
profile. Each operator preserves the published legal name, general licences
(`Licencias generales`), specific licences (`Licencias singulares`) including
any linked resolution document, published domains (raw URL, scheme,
host/subdomain, www-stripped domain, path, query), commercial brands,
phishing-alert status, advertising-authorisation status and both resolution
histories (societal operations and licences/technical systems). Only national
online profiles are in scope; regional land-based gaming and state lotteries
are explicitly recorded as excluded scope. Operators with the official note
`No posee un sitio web que ofrezca juego` are kept with no domains and
`website_status: "no_website_declared"`; missing domains are never guessed,
and list/profile domain or name disagreements are retained and sent to review.
Profiles publish licence categories rather than individual licence numbers, so
normalized records keep `license_number: null` and carry the structured
licence evidence in metadata. Content hashes cover canonical parsed data and
scope, so cosmetic markup/pagination changes do not duplicate snapshots; fetch,
parse, validation or unusual-drop failures leave the previous published
snapshot intact.

The Belgium (BE) scraper follows the BE direction in
`igaming-licence-sources.md`. The official `gamingcommission.be` licence
overview and the A+/A, B+/B and F1+/F2 detail pages were verified accessible on
2026-12-25 and link to the official `data.gamingcommission.be` online tables.
The scraper reads those four pages first to verify the A+, B+ and F1+ online
list links, then downloads only the three online `rows.json` documents
(`APLUS`, `BPLUS`, `FAPLUS`); offline/land-based A, B, C, D, E, F1 and F2 lists
are explicitly recorded as excluded scope. Every row preserves the published
Dossier ID as the licence identifier, applicant/operator, establishment,
decision/publication/expiry dates and raw website field. Comma-separated
website values are split into individual domain links (raw URL, host/subdomain,
www-stripped domain, path, query); missing/invalid website values are kept as
warnings for review instead of guessed. Content hashes cover canonical licence
rows and scope, ignoring page cosmetics, row order and the data host's
`created` regeneration timestamp, so identical reads update `last_observed_at`
and `observation_count` without duplicating snapshots. Fetch/parse/validation
or unusual-drop failures leave the previous published snapshot intact.

The Germany (DE) scraper follows the DE direction in
`igaming-licence-sources.md`. It reads the official GGL whitelist page and
keeps only the online licence types `Sportwetten` (sports betting),
`Virtuelle Automatenspiele` (virtual slots), `Online-Poker` and
`Pferdewetten im Internet` (internet horse betting). State-issued online casino
approvals (`Online-Casinospiele`), land-based casinos, commercial brokerage and
all lottery categories (`Soziallotterien`, GKL/DLTB/Sparlotterien etc.) are
explicitly excluded and retained only as excluded-scope counts. Operators may
hold multiple included licence sections; each section preserves its published
fields, address, sales channel, distribution area, authority and website links
(raw URL, host/subdomain, www-stripped domain, path, query). Per-website first
permit and subsequent permit dates are parsed from `dd.mm.yyyy` values and
comma-separated date lists while preserving raw values; missing/invalid
websites or dates are warned about and sent to review. The whitelist does not
publish individual licence numbers, so normalized records keep
`license_number: null`. Content hashes cover canonical included data plus
excluded-scope counts, ignoring page cosmetics, ordering and the page's
last-updated display, so identical reads update `last_observed_at` and
`observation_count` without duplicating snapshots.

The Colombia (CO) scraper follows the CO direction in
`igaming-licence-sources.md`. It reads the official Coljuegos page
"Operadores de Juegos Online Autorizados por Coljuegos" and preserves every
published online concession row with its holder (for example `BEXT` and
`GLOBAL VITXO S.A.S.`), contract number (`C2293`, `C2261`, etc.), raw contract
text and anchor fragments (including split anchors such as
`Contrato 1895 -B` + `etsson` and `Contrato 2229 - Bwin` + `S.A.S`),
contract-document URL, source row index and customer-service/contact details.
Only links in the `Sitio Web` column become licensed websites/domains; each
keeps its raw published value and normalized scheme, host/subdomain,
www-stripped domain, path, query and fragment. Contact-cell social, blog,
email, chat, shortener and support links are preserved separately as
`contact_links` and are never promoted to operator websites. Missing or invalid
website/contract values are warned about and sent to review rather than guessed.
Content hashes cover canonical operator/concession data and scope, ignoring row
order, page visit counts, publication/last-modified display text and wrapper
markup, so identical reads update `last_observed_at` and `observation_count`
without duplicating snapshots. Fetch, parse, staged-validation or unusual-drop
failures leave the previous published snapshot intact and are recorded under
`failed/`. The per-domain `ColombiaAdapter` matches by licensed domain or
holder/company name and is routed through `colombia_coljuegos`.

The Philippines (PH) scraper follows the PH direction in
`igaming-licence-sources.md`. It downloads the official PAGCOR PDF
"List of PAGCOR-Accredited Gaming System Administrators and Registered Brands
and Domain Names/URLs" and applies only to the domestic accredited list;
offshore gaming licensees (POGO/IGL) and physical casino outlets are excluded
from scope. Every row preserves the gaming-system administrator (legal name,
aliases and dba wording), game offerings (including `*` offerings marked as
not yet commenced commercial operations), main brand, root word, sub-brands,
main domains, sub-domains and additional URLs. Suspension notes in the
administrator cell, such as temporary suspension of operations or suspension
of accreditation, are preserved in `administrator_raw` with structured status,
note, effective/end dates and `until_further_notice` fields. Only domains/URLs
published in the Main Domain, Sub-Domain and Additional URL columns become
registered websites/domains; brand text is never converted to a domain.
Invalid, duplicate or missing values are warned about and sent to review.
Content hashes cover canonical operator/brand/website/suspension data and
scope, ignoring as-of display text, page cosmetics and row order, so identical
reads update `last_observed_at` and `observation_count` without duplicating
snapshots. Fetch, PDF extraction, parse, staged-validation or unusual-drop
failures leave the previous published snapshot intact and are recorded under
`failed/`. The per-domain `PhilippinesAdapter` matches by registered domain or
holder/legal/dba/alias name and is routed through `philippines_pagcor`.

The Gibraltar (GI) scraper follows the GI direction in
`igaming-licence-sources.md`. It reads the official Gambling Division "Licence
Holders" page and keeps the B2C Remote Gambling Operators, B2C Non-Remote
Operator and B2B Remote Gambling Operators licence-holder sections. The
separate Gambling Operators Support Services table (marketing/affiliate
services) is excluded and retained only as excluded-scope counts. Every
included holder preserves its published name, aliases, t/a, group and former
names, section, row number, published licence-type lines and Approved Brands
PDF link. The scraper fetches every unique official Approved Brands PDF once
and parses holder/entity titles, address, telephone, explicitly published
holder website URLs, RGL licence numbers/types, approved brands, whitelabels,
whitelabel notes, content-as-from dates and effective-date notes. A brand name
alone never establishes a domain: only URL lines explicitly published in a
holder's Approved Brands PDF become holder websites/domains, labelled as holder
corporate websites rather than brand-domain mappings (`uk.bingo.com` in a
Brands list stays a brand name). Empty `UNDER CONSTRUCTION.pdf` documents,
missing licence types and unavailable documents are warned about and sent to
review without failing the snapshot. Content hashes cover canonical
holder/licence/brand/website/document data and scope, ignoring as-of display
text, PDF byte metadata, node dates and row order, so identical reads update
`last_observed_at` and `observation_count` without duplicating snapshots.
Fetch, PDF extraction, parse, staged-validation or unusual-drop failures leave
the previous published snapshot intact and are recorded under `failed/`. The
per-domain `GibraltarAdapter` matches by explicitly published holder website
domain or holder/legal/alias/trading/former name and is routed through
`gibraltar_gambling_division`.

The Georgia (GE) scraper follows the GE direction in
`igaming-licence-sources.md`. It reads the official Revenue Service page
`https://www.rs.ge/GamblingBusiness`, uses its anti-forgery token and session
cookies to page through the server-side jsGrid permit endpoint, and preserves
each included permit row with company ID (`SAIDENT_NO`), holder name and legal
form, permit class (raw Georgian name plus mapped English class), permit
number, term start/end dates and address. Promotional-draw permits are filtered
out explicitly; unrecognised permit classes are excluded as unrelated permits
and kept only in filter counts. Included classes cover games supply, casino,
betting shop/totalizator, slot-machine hall, lotto, bingo, gambling club and
the three systemic-electronic casino/slot/totalizator classes. The register
publishes no websites or domains, so domain/website lists remain empty and no
domains are inferred from company or permit names. Content hashes cover
canonical permit/operator data and scope, ignoring API paging metadata, row
order and HTML/session material, so identical reads update `last_observed_at`
and `observation_count` without duplicating snapshots. Fetch, parse,
staged-validation or unusual-drop failures leave the previous published
snapshot intact and are recorded under `failed/`. The per-domain
`GeorgiaAdapter` matches by company ID or holder name (including Georgian
script and legal-form variants) and is routed through
`georgia_revenue_service`.

### Sitemap-driven scoped collection

During the initial Scrapy pass the company spider fetches `robots.txt`, follows
same-site `Sitemap:` directives (including nested sitemap indexes) and captures
the XML sitemap artifacts under `data/<domain>/raw/`. `Intelligence/sitemap_discovery.py`
parses those bounded artifacts and `Intelligence/scope_discovery.py` classifies
exact sitemap URLs into casino, sports, promotions, loyalty, terms, provider
filter and other scoped targets. Public filter/locale query parameters are
preserved for exact target URLs while sensitive query keys (tokens, sessions,
emails and visitor identifiers) are dropped. The spider captures sitemap XML artifacts (configurable via
`SITEMAP_DISCOVERY_ENABLED`, `SITEMAP_MAX_FILES` and `SITEMAP_MAX_DEPTH`), and
Pass B uses prioritized page discovery (`Intelligence/page_discovery.py`) to
select exact URLs for terms, sportsbook/live betting, slots/provider filters,
live casino, payments, promotions/loyalty/tournaments and privacy/cookies.
Each selected page is captured with a full per-page Playwright network HAR
(up to `NETWORK_HAR_MAX_PAGES_PER_DOMAIN`) in addition to the Scrapy HTML/HAR.
Sitemap index children, scope counts, priority-page findings and selected URLs
are persisted in `analysis/scope_discovery.json` and `analysis/page_discovery.json`.

The Ukraine (UA) scraper follows the UA direction in
`igaming-licence-sources.md`. It reads the official PlayCity homepage
`https://playcity.gov.ua/`, follows its licence-register link to the current
official publication (a Google Drive PDF titled "ІНФОРМАЦІЯ ЩОДО НАЯВНОСТІ У
СУБ'ЄКТІВ ГОСПОДАРЮВАННЯ ЛІЦЕНЗІЙ ТА ДОЗВОЛІВ") and keeps only the online
poker, online casino and bookmaking activity sections. Land-based casino, slot
hall, equipment/table, bookmaker outlet, gambling services and premises
compliance sections are excluded and retained in scope-filter metadata. Every
included row preserves the holder name and legal form, company identification
code, location, row/section, explicitly published brand names and website/mobile
app links, all decision dates and numbers (issuing, amendment and
termination/suspension references) with their classification, issue dates and
the full original Ukrainian wording, including expiry, annulment and court
suspension text. No domains are inferred beyond the published website/mobile-app
column. Content hashes cover canonical included entries and scope, ignoring PDF
metadata, retrieval time and row order, so identical reads update
`last_observed_at` and `observation_count` without duplicating snapshots.
Fetch, PDF extraction, parse, staged-validation or unusual-drop failures leave
the previous published snapshot intact and are recorded under `failed/`. The
per-domain `UkraineAdapter` matches by company ID, holder/name variant or
published domain and is routed through `ukraine_playcity`.

See `Intelligence/ROADMAP_IMPLEMENTATION.md` for the first strategic-review
implementation tranche and remaining roadmap.

### Batch runs

For a pilot CSV of operator domains (for example 20–50 rows), run the full
pipeline sequentially with per-domain error isolation and a compact JSON
summary:

```bash
cat operators.csv
# company_name,domain
# Acme Casino,acme.example
# Beta Sports,beta.example

PYTHONPATH=. python3 -m Intelligence.batch_runner operators.csv \
  --summary data/batch_day1.json

# Parse rows without running collection
PYTHONPATH=. python3 -m Intelligence.batch_runner operators.csv --dry-run

# Monthly diff: fresh scrape/analysis without new Exa calls
PYTHONPATH=. python3 -m Intelligence.batch_runner operators.csv \
  --no-exa --summary data/batch_monthly_202601.json
```

The CSV accepts flexible header aliases (`company_name`/`operator`/`company`
and `domain`/`website`/`url`/`site`), single-column domains, or headerless
`Company,Domain` rows; domains are normalized and deduplicated. `--start` and
`--limit` slice the list for retries. See `Intelligence/PILOT_CADENCE.md` for
the full Day 1 / weekly / monthly pilot schedule.

The pipeline writes:

```text
data/<domain>/analysis/<analyzer>.json
data/<domain>/raw/exa_<domain>.json              # Exa raw research artifact
data/<domain>/raw/regulatory_<domain>.json       # optional official-register snapshot
data/<domain>/analysis/exa_research.json         # normalized external claims
data/<domain>/analysis/contextual_evidence.json   # JSON-LD + studio/provider listings
data/<domain>/analysis/regulatory.json            # normalized regulatory records
data/<domain>/analysis/entity_resolution.json     # entities/relationships/evidence
data/<domain>/analysis/coverage.json              # substantive collection coverage
data/<domain>/analysis/final_report.json
data/<domain>/analysis/company_intelligence.txt   # when DeepSeek key is present
data/<domain>/analysis/ai_analysis.json
data/<domain>/analysis/history/igaming_stack/<timestamp>.json
```

## Pilot cadence

| Phase | Frequency | Command / mechanism |
|---|---|---|
| Day 1 baseline | Once per operator list | `Intelligence.batch_runner` full scrape + Playwright + infra + Exa Deep Search + DeepSeek |
| Weekly signal sweep | Weekly | Exa Monitors for news, partnerships, job postings and licensing changes delivered to a review webhook |
| Monthly diff | Monthly | `Intelligence.batch_runner ... --no-exa` fresh Scrapy + Playwright capture and history comparison without new Exa calls |

See `Intelligence/PILOT_CADENCE.md` for the CSV format, Exa Monitors API
payload example, cron entry and the Phase 2 feedback guidance (choose contact
enrichment, event/social monitoring or Slack/CRM alerts from real pilot usage).

## Adding or updating detection rules

1. Edit `Promofy-Stack-Kit/stack_evidence/rules.json`.
   - Use `"kind": "asset"` for exact host/path assets.
   - Use `"kind": "path"` with regex path matching and optional
     `host`, `host_suffix`, `host_prefix`, `methods` constraints for endpoints,
     bundles and first-party proxied APIs.
   - Use existing `call`, `pair`, `package`, `command`, `element`, `attribute`,
     `credit`, `studio` and `title` kinds for other evidence families.
2. Rebuild the analyst CSV:

```bash
cd Promofy-Stack-Kit && python3 build_registry.py
```

3. Update the golden registry hash in `examples/expected.json` and any
   documented registry counts.
4. Run the complete test suites.

## Tests

```bash
# Intelligence / pipeline / analyzers
python3 -m unittest discover -s Intelligence/tests

# Promofy rule engine (includes rule-by-rule + CSV consistency tests)
cd Promofy-Stack-Kit && python3 -m unittest discover -s tests

# Scrapy project (spider, middleware, HAR/TXT, session/proxy tests)
cd "company_scrapers" && .venv/bin/python -m unittest \
  test_company_spider test_challenges test_session_system test_e2e_scrapy
```

## Operational notes and limitations

- Some sites return country/regulatory restriction pages (e.g. HTTP 403 with
  `not available in your country`); these are recorded as
  `incomplete` / `access_restricted` and skipped rather than misclassified.
- A working egress proxy in an allowed region may be required for those sites.
- Aborted/no-response requests are represented as status `-1` and included in
  `network_summary.failed_requests` / `aborted_request_count`; they are also
  reconciled in the AI profile.
- The system observes public assets and endpoint references only. It does not
  execute third-party JS, replay traffic, probe infrastructure or establish
  contractual relationships.
- Registry matches are evidence, not proof: title hints and media-path hits are
  intentionally weaker than delivered script assets.
- Historical comparison only compares comparable completed, non-restricted
  captures; missing components never count as automatic churn.
- Exa research is third-party web research, not primary verification: every
  claim keeps its citations/confidence and is flagged for review. Missing
  `EXA_API_KEY`, provider errors and partial direction failures are recorded
  explicitly and do not fail the pipeline. Raw page highlights stay in `raw/`
  and are never sent to the AI summary stage.
