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

1. **Per-company isolation** — every domain gets its own
   `data/<domain>/raw/` and `data/<domain>/analysis/` tree. Captures, outputs
   and history stay together and can be re-analyzed independently.
2. **Raw evidence vs derived results** — HTML, HAR, TXT summaries and DNS/TLS
   metadata stay under `raw/`. Only derived JSON and the final AI profile are
   written under `analysis/`.
3. **Deterministic first** — iGaming stack matching (L1–L3) is rule-based,
   offline and AI-free. Same input and registry produce the same result.
4. **Conservative evidence states** — observations are classified as
   `asset_delivered`, `asset_revalidated`, `endpoint_observed`,
   `redirect_followed`, `reference_only`, `untyped_response`,
   `catalogue_pair`, `supplier_label`, `filter_label`, `title_hint` or
   `attribution_text`. No finding is treated as a confirmed commercial
   partnership; all observations are flagged for review.
5. **AI sees derived data only** — DeepSeek receives a projected, bounded digest
   of analyzer output. Raw HTML/HAR, headers, cookies, request bodies, secrets
   and noisy signal blobs are excluded.
6. **Failures are explicit** — challenge/geo-restricted captures become
   `incomplete` / `access_restricted`; failed/aborted requests (`-1`, 4xx/5xx)
   and excluded rules are reported with fixed reason codes rather than hidden.
7. **Extensible detection registry** — rules live in JSON and support host
   assets, path/endpoint regexes with host/method constraints, bundle and
   first-party API paths, inline JS, markup, credits, studio labels and game
   title hints. The human-readable CSV is generated from the same JSON.

## Architecture

### 1. Scrapy collection — `company_scrapers/`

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

### 2. Infrastructure collection — `Intelligence/runners/infra_runner.py`

Collects public metadata only:

- DNS-over-HTTPS: `A`, `AAAA`, `MX`, `TXT`, `NS`, `CNAME`, `_dmarc`
  -> `raw/dns_<domain>.json`
- TLS handshake metadata (protocol, cipher, issuer, subject, validity, SAN)
  -> `raw/tls_<domain>.json`

The `dns_infra` analyzer summarizes mail providers (e.g. Microsoft 365),
nameserver/DNS providers, IP addresses, SPF/DMARC and TLS posture. Collection
errors are isolated so the rest of the pipeline still runs.

### 2b. External company research (Exa) — `Intelligence/runners/exa_runner.py`

Runs four focused Exa Deep Search directions around the company name and
domain using structured output schemas and field-level grounding:

- **management** — founders, executives, board members, owners and key managers
- **funding** — funding rounds, investors, ownership and financial disclosures
- **licenses** — gambling/gaming/financial licenses, registrations and regulators
- **company_profile** — legal entity, registration, HQ, brands, markets and news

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

### 3. Deterministic analyzers — `Intelligence/analyzers/`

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
with **308 rules / 159 providers** (hash `2353b66747424bae`; includes 2 generic storefront JSON catalogue extractor rules). See
`Intelligence/IGAMING_ANALYSIS.md` and `Promofy-Stack-Kit/` for evidence
semantics.

### 4. DeepSeek company profile — `Intelligence/ai_summary.py`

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
  - `analysis/company_intelligence.txt` — structured plain-text profile with
    sections: Company Snapshot, Website and SEO, Technology Stack, iGaming Stack
    Evidence, External Research (Exa), Infrastructure, Evidence Gaps and
    Limitations, Review Next Actions.
  - `analysis/ai_analysis.json` — provider/model/status/usage/input digest.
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
  scope_discovery.py       # two-pass scope gap assessment and targeted URLs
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
  regulatory/              # official adapters (UKGC, MGA, Curaçao, Kahnawà:ke, Anjouan, Estonia) + routing/statuses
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
  stack_evidence/rules.json            # canonical 308-rule registry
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
BROWSERLESS_TOKEN=...
DEEPSEEK_API_KEY=...
EXA_API_KEY=...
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
- Never commit `.env`, `.webshare_proxies.json` or raw captures.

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
public REST API—not only Interactive Gaming category posts, because some permit
notices are miscategorised—and notices preserve full text, dates, links, PDF
links and classified permit actions with effective dates. Notices are matched
conservatively by exact holder/facility name or certified domain; conflicts with
the stale register page (for example voluntary suspensions still listed, or a
temporary closure) are flagged for review and never override register status.
Content hashes cover canonical parsed data, so identical reads update
`last_observed_at` and `observation_count` without duplicating snapshots.
Challenges, partial reads, validation failures or unusual count drops leave the
previous published snapshot intact and are recorded under `failed/`.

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
