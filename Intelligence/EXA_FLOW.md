# Exa External Research Flow

This document summarizes how the Company Intelligence platform uses Exa for
external company research, what information each research direction retrieves,
which models are involved, and how results flow into the database.

## Overall flow

```text
Company name + domain
        │
        ▼
Stage 2c — Adaptive Exa Research Planner
        │  existing local/Supabase evidence + history + conflicts
        │  freshness windows + commercial priority + budget
        │  writes raw/research_plan_exa_<domain>.json
        ▼
Selected Exa directions only
        │  POST https://api.exa.ai/search
        │  x-api-key: EXA_API_KEY
        │  type = "deep" (default)
        │  numResults = 6
        │  bounded highlights (max 1200 chars)
        │  explicit JSON outputSchema per direction
        ▼
raw/exa_<domain>.json
        │  per-direction query, status, results, bounded highlights,
        │  structured output, field-level grounding, citations, cost
        ▼
Analyzer — Intelligence/analyzers/exa_research.py
        │  converts structured fields into grounded claims
        │  field, value, confidence, citations, evidence_state,
        │  review_required=True
        ▼
analysis/exa_research.json + final_report.json["exa_research"]
        │
        ├─ Selective enrichment planner may request one extra direction:
        │  technology_and_supplier_relationships
        │  (only if supplier/coverage gaps exist; merged into existing raw artifact)
        │
        ▼
DeepSeek AI summary
        │  receives derived Exa claims/citations only — not raw highlights
        │  writes "EXTERNAL RESEARCH (EXA)" section in company_intelligence.txt
        ▼
Supabase normalized tables:
  company_research_directions
  company_research_claims
```

## What information we search

Every run sends four focused requests, always with `Company Name (domain)` to
disambiguate similarly named companies.

| Direction | Information searched | Structured fields returned |
|---|---|---|
| `management` | Founders, current executives, board members, owners, key managers | `summary`, `people[].{name, role, details}` |
| `funding` | Funding rounds, investors, parent/subsidiary ownership, revenue, valuation, financial disclosures | `summary`, `funding_rounds[].{round, amount, date, investors, details}`, `known_investors` |
| `licenses` | Gambling/gaming/sports-betting/lottery/financial licenses and registrations | `summary`, `licenses[].{authority, jurisdiction, license_type, license_number, status, details}` |
| `company_profile` | Legal entity, registration number, incorporation jurisdiction, HQ, founding year, ownership, brands, markets, recent developments | `summary`, `legal_name`, `registration_number`, `incorporation_jurisdiction`, `headquarters`, `founded`, `ownership`, `brands`, `markets`, `recent_developments` |
| `technology_and_supplier_relationships` *(selective only)* | PAM/sportsbook partnerships, CRM/gamification implementations, game aggregation, supplier case studies, migrations, commercial announcements | `summary`, `partnerships[].{supplier, platform_or_product, relationship_type, status, announcement_date, evidence_details}`, `migrations`, `commercial_notes` |

The `systemPrompt` instructs Exa to prefer official company pages, regulator
registers, securities filings, and reputable press; distinguish current from
historical roles; avoid guessing or merging similar entities; and include
dates/jurisdictions when known.

## Models used

There are two different model stages:

### 1. External research — Exa

- Request uses Exa’s `/search` API with `type: "deep"` by default.
- This is Exa’s hosted Deep Search/research model, not a local or DeepSeek model.
- Configurable with `EXA_SEARCH_TYPE`:
  - `deep` (default)
  - `deep-lite`
  - `deep-reasoning`
  - `auto`
  - `instant`
  - `fast`
- `lite` is intentionally rejected because it does not support `outputSchema`;
  invalid values fall back to `deep`.
- We do not pass a specific model name to Exa — the request is defined by
  `query`, `type`, `numResults`, `systemPrompt`, `contents.highlights`, and
  `outputSchema`.

Example request shape:

```json
{
  "query": "<direction query for Company Name (domain)>",
  "type": "deep",
  "numResults": 6,
  "systemPrompt": "<corporate research instructions>",
  "contents": {
    "highlights": {
      "maxCharacters": 1200
    }
  },
  "outputSchema": {
    "type": "object",
    "properties": {}
  }
}
```

### 2. Final company profile narrative — DeepSeek

- Default model: `deepseek-chat`
- Override with `DEEPSEEK_MODEL`
- Base URL default: `https://api.deepseek.com` (`DEEPSEEK_API_BASE`)
- Receives only derived analyzer output and Exa claims/citations — never raw
  HTML/HAR or Exa raw highlights.

## Evidence handling

Every Exa grounded field becomes a claim with:

- `field` — grounded field path, e.g. `people[0].name`
- `value` — resolved structured value
- `confidence` — `low` / `medium` / `high` / `unknown`
- `citations` — up to 5 source links
- `evidence_state` — `cited_external_claim` or `uncited_external_claim`
- `review_required: true`

Additional rules:

- External research is never treated as confirmed fact; it is kept separate
  from deterministic `igaming_stack` and `regulatory` evidence.
- Raw Exa highlights stay in `raw/exa_<domain>.json` and are excluded from the
  DeepSeek prompt and derived web-app tables.
- Directions with content but no grounding produce warning `missing_grounding`.
- Directions with no structured content produce warning `missing_structured_output`.
- Uncited claims produce warning `uncited_external_claims`.
- Per-direction failures are isolated with fixed reason codes; the overall
  pipeline is not failed by Exa errors.

## Normalized Supabase tables

Exa results are directly queryable in the web-app schema:

- `company_research_directions` — direction status, reason, result/source
  counts, cost, and search time.
- `company_research_claims` — each claim with direction, field, value,
  confidence, evidence state, review flag, and citations JSONB.

## Configuration

```bash
EXA_API_KEY=<secret>
EXA_API_BASE=https://api.exa.ai
EXA_SEARCH_TYPE=deep          # deep-lite | deep | auto | instant | fast | deep-reasoning
EXA_NUM_RESULTS=6
EXA_TIMEOUT_SECONDS=120
```

- A missing `EXA_API_KEY` records `status: "skipped"`, `reason:
  "missing_api_key"` without network calls.
- Re-analyze existing data without new paid Exa calls using `--no-scrapy
  --no-exa`.
- Only company name, domain and fixed research prompts are sent to Exa; no
  scraped HTML/HAR, cookies, proxy credentials or DeepSeek data are sent.
