# Exa External Company Research

This document describes the external research direction implemented in
`Intelligence/runners/exa_runner.py` and
`Intelligence/analyzers/exa_research.py`. It adds a fourth layer of intelligence
alongside website captures, DNS/TLS metadata and the iGaming stack evidence
engine: source-grounded public research about the company itself.

## Adaptive research planner (EXA-1)

Before collection, `Intelligence/exa_planner.py` builds a deterministic
`raw/research_plan_exa_<domain>.json` plan from existing evidence, historical
Exa results (local or Supabase latest report), conflicts, freshness windows,
commercial priority and per-company budget. Only the selected directions are
requested; unselected existing raw directions are preserved.

Configuration:

```bash
EXA_RESEARCH_MODE=adaptive             # adaptive (default) | legacy_four_directions
EXA_MAX_REQUESTS_PER_COMPANY=6
EXA_MAX_COST_PER_COMPANY=              # optional cap in dollars
EXA_ESTIMATED_COST_PER_REQUEST=0.015
EXA_PLANNER_USE_SUPABASE_HISTORY=1     # use latest Supabase report as history
```

The raw Exa artifact includes a bounded `research_plan` summary and the plan
file is written under `raw/` for audit/S3 upload. Selected directions carry
priority, L0–L3 tier, reason code, freshness metadata and score; skipped
directions record explicit reasons (`fresh_evidence`,
`existing_evidence_sufficient`, `no_deterministic_supplier_gap`, `budget_cap`,
etc.). `legacy_four_directions` preserves the original four-request behavior.

## Research directions

Each company run issues four focused Exa Deep Search requests (bounded
`numResults`, default 6) with an explicit output schema and field-level
grounding. Queries include both the company name and the target domain to
disambiguate similarly named entities.

| Direction | What it retrieves | Structured output fields |
|---|---|---|
| `management` | Founders, current executives, board members, owners and key managers | `summary`, `people[].{name, role, details}` |
| `funding` | Funding rounds, investors, ownership, financial disclosures/revenue/valuation | `summary`, `funding_rounds[].{round, amount, date, investors, details}`, `known_investors` |
| `licenses` | Gambling, gaming, sports betting, lottery, financial and other operating licenses/registrations | `summary`, `licenses[].{authority, jurisdiction, license_type, license_number, status, details}` |
| `company_profile` | Legal entity, registration number, incorporation jurisdiction, HQ, founding year, ownership, brands, markets and recent developments | `summary`, `legal_name`, `registration_number`, `incorporation_jurisdiction`, `headquarters`, `founded`, `ownership`, `brands`, `markets`, `recent_developments` |
| `technology_and_supplier_relationships` *(selective)* | PAM/sportsbook partnerships, CRM/gamification implementations, game aggregation agreements, supplier case studies, technology migrations, commercial announcements | `summary`, `partnerships[].{supplier, platform_or_product, relationship_type, status, announcement_date, evidence_details}`, `migrations`, `commercial_notes` |

Why the four baseline requests: Exa structured output schemas are limited to 10
total properties across the whole schema (with up to two object nesting levels
below the root). Splitting directions keeps each schema small, improves
extraction reliability and isolates failures to one research area. The fifth
direction is not run automatically for every operator: `enrichment_planner.py`
requests it only for supplier-evidence or coverage gaps, and
`collect_exa_supplier_research()` merges just that one direction into the
existing raw artifact without re-running or re-billing the baseline queries.

`systemPrompt` instructs Exa to prefer official company pages, regulator
registers, securities filings and reputable press, distinguish current from
historical roles, avoid guessing/merging similarly named entities and include
dates/jurisdictions when known.

## Processing flow

1. **Collection** — `collect_exa_research()` (`Intelligence/runners/exa_runner.py`)
   runs the four baseline directions against `POST {EXA_API_BASE}/search` with
   `x-api-key`, `type=deep` (configurable), bounded highlights
   (`contents.highlights.maxCharacters = 1200`) and `outputSchema`; the
   optional fifth direction is collected separately by
   `collect_exa_supplier_research()`.
   Writes `data/<domain>/raw/exa_<domain>.json` containing per-direction
   query, status/reason, result metadata (`title`, `url`, `published_date`,
   bounded `highlights`), structured `output.content`, normalized
   `output.grounding`, warning/notice codes, cost and search time.
2. **Analysis** — `analyze()` (`Intelligence/analyzers/exa_research.py`)
   writes `data/<domain>/analysis/exa_research.json` and is merged into
   `final_report.json` as `exa_research`.
3. **AI summary** — `Intelligence/ai_summary.py` projects only the derived
   Exa status, summary counters, structured content and claim metadata
   (field, confidence, evidence state, citations) into the prompt and adds the
   `EXTERNAL RESEARCH (EXA)` section to `company_intelligence.txt`. Raw
   highlights are never sent to DeepSeek.

## Evidence semantics

- Every grounded Exa output field becomes a claim in the direction's `claims`
  list with:
  - `field` — Exa grounding field path (e.g. `people[0].name`, `summary`)
  - `value` — resolved value from `output.content` (bounded), `null` if the
    path cannot be resolved
  - `confidence` — `low` / `medium` / `high` / `unknown`
  - `citations` — up to 5 HTTP(S) source links (`title`, `url`)
  - `evidence_state` — `cited_external_claim` when at least one citation is
    present, otherwise `uncited_external_claim`
  - `review_required: true` — external research is never treated as a
    confirmed primary fact
- Directions with content but no grounding get warning `missing_grounding`.
- Directions with no structured content get warning `missing_structured_output`.
- Uncited claims produce warning `uncited_external_claims`.
- Direction failures produce warning `exa_direction_failed` plus a fixed reason.
- Analyzer status: `completed`, `partial`, `skipped`, `error`, or
  `not_collected` (when no `exa_*.json` exists). Fixed warning codes include
  `partial_exa_research`, `exa_research_failed`, `exa_research_skipped`,
  `exa_research_not_collected`, `exa_raw_artifact_invalid`,
  `exa_raw_artifact_empty`.

Raw page `highlights` are retained only in `raw/exa_<domain>.json` for audit;
the derived analyzer output excludes them. All derived output is bounded
(strings, list lengths, dict keys, claim count).

## Failure handling

Fixed reason codes (no provider response text or secrets are stored):

| Reason | Cause |
|---|---|
| `missing_api_key` | `EXA_API_KEY` not set (stage skipped, no network call) |
| `provider_auth_error` | HTTP 401/403 |
| `provider_payment_required` | HTTP 402 (out of credits/budget) |
| `provider_bad_request` | HTTP 400 |
| `provider_rate_limited` | HTTP 429 after one retry |
| `provider_unavailable` | HTTP 5xx after one retry |
| `provider_timeout` | Network/timeout exception after one retry |
| `provider_response_invalid` | Non-JSON or missing `results` list |
| `invalid_raw_artifact` | Raw artifact unreadable/malformed in analyzer |
| `empty_raw_artifact` | Raw artifact has no queries/directions |

Per-direction failures do not abort other directions: successful directions
are kept and the artifact is marked `partial` with the first failure reason.
The pipeline stage itself never fails the overall run on Exa errors.

## Configuration

Secrets are read from git-ignored `.env` files (project root `.env` then
`company_scrapers/.env`; process environment takes precedence because values
use `os.environ.setdefault`):

```bash
EXA_API_KEY=...
# optional
EXA_API_BASE=https://api.exa.ai
EXA_SEARCH_TYPE=deep          # deep-lite | deep | auto | instant | fast | deep-reasoning
EXA_NUM_RESULTS=6
EXA_TIMEOUT_SECONDS=120
```

`lite` is intentionally not allowed by configuration because it rejects
`outputSchema`; an invalid search type falls back to `deep`.

## CLI and artifacts

```bash
# Full pipeline (includes Exa research when EXA_API_KEY is configured)
python3 -m Intelligence.run_pipeline "Company Name" example.com

# Re-analyze existing raw artifacts without new paid Exa calls
python3 -m Intelligence.run_pipeline "Company Name" example.com --no-scrapy --no-exa
```

Outputs:

```text
data/<domain>/raw/exa_<domain>.json          # bounded raw research artifact
data/<domain>/analysis/exa_research.json     # derived claims/evidence
data/<domain>/analysis/final_report.json     # includes "exa_research"
```

## Monitors and cadence

For the weekly lightweight sweep, use Exa Monitors (search query + `7d`
interval + webhook) for company news, partnerships, job postings and licensing
or regulatory changes instead of re-running Deep Search for every operator.
Monitor creation payloads, the full Day 1 / weekly / monthly schedule and cron
examples are documented in `Intelligence/PILOT_CADENCE.md`. Monitor results are
also external, unverified leads and require source review.

## Cost and privacy

- Default `deep` search is billed per request by Exa (see Exa pricing); keep
  `EXA_NUM_RESULTS` small and use `--no-exa` when re-analyzing existing data or
  when cost control is needed.
- Only company name, domain and fixed research prompts are sent to Exa; no
  scraped HTML/HAR, cookies, proxy credentials or DeepSeek data are sent.
- No `EXA_API_KEY` is written to artifacts or logs. Raw artifacts can contain
  public web highlights, hence they stay under `raw/`.
- External research claims require human review against the cited sources
  before being used for compliance, licensing or partnership decisions.
