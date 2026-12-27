# Normalized company intelligence schema

`company_reports.report` keeps the full derived JSON snapshot for audit and
replay. Web-app tables should read the normalized relational tables below instead
of parsing that JSONB blob.

Migration: `supabase/migrations/0003_normalized_company_schema.sql` (already
included in `supabase/schema.sql` for new projects).
Ingestion: `Intelligence/normalized_store.py` (`sync_normalized_report`).
The pipeline calls normalization automatically after saving a report to
Supabase. Backfill existing rows with:

```bash
PYTHONPATH=. python -m Intelligence.normalized_store --backfill
```

## Core tables

| Table | Key / unique | Purpose |
|---|---|---|
| `companies` | `id`, `domain` unique | Company overview: name, website, primary legal entity/role, operator match basis, jurisdictions, coverage/readiness counts, exa/AI status, latest report pointer |
| `company_reports` | `id`, unique `(domain, generated_at)` | Immutable report snapshot (`report` JSONB) + summary/S3 metadata and normalization timestamp |
| `company_web_infrastructure` | `company_id` PK | SEO title/meta/OG/H1/H2/JSON-LD types + DNS/TLS provider, nameserver, IP, mail and certificate details |

## Technologies & providers

| Table | Key / unique | Purpose |
|---|---|---|
| `technologies` | `slug` PK | Technology dimension: name, category, vendor |
| `company_technologies` | unique `(company_id, technology_slug)` | Per-company detected technology with category, confidence, evidence count, signal sources, scopes, review flag |
| `providers` | `slug` PK | Canonical provider dimension: name, kind, roles, components, markets |
| `company_providers` | unique `(company_id, provider_slug)` | Per-company provider with deployment status, relationship stages (`technical_delivery`, `catalogue_observation`, `operator_disclosure`, `named_game_attribution`, `external_claim`, `commercial_contract`), roles, components, scopes, sources, evidence states |
| `company_igaming_findings` | unique `(company_id, finding_fingerprint)` | Granular iGaming findings by provider/component/state/scope/capture |
| `company_games` | unique `(company_id, game_fingerprint)` | Operator game-card catalogue observations |
| `company_provider_listings` | unique `(company_id, listing_fingerprint)` | Operator-disclosed provider logo/filter listings |

## Company identity, licensing & compliance

| Table | Key / unique | Purpose |
|---|---|---|
| `company_entities` | unique `(company_id, entity_id)` | Legal entities, aliases, registration numbers, roles, jurisdictions |
| `company_brands` | unique `(company_id, brand)` | Brands and optional domain hint parsed from `Brand (domain)` |
| `company_domains` | unique `(company_id, domain)` | Related/primary domains |
| `company_licenses` | unique `(company_id, license_fingerprint)` | Consolidated licence rows from entity resolution + regulatory matches/records; includes `official_match`, verification, jurisdiction, authority, activities |
| `company_regulatory_records` | unique `(company_id, record_fingerprint)` | Official register records |
| `company_regulatory_checks` | unique `(company_id, source_id)` | Which regulators were queried/selected/not queried and authenticity status |
| `company_enforcement_actions` | unique `(company_id, action_fingerprint)` | Regulatory enforcement/settlement actions |

## External research & people

| Table | Key / unique | Purpose |
|---|---|---|
| `company_people` | unique `(company_id, person_id)` | Management/owners, current flag, decision-maker candidate, source/confidence |
| `company_funding_rounds` | unique `(company_id, round_fingerprint)` | Funding rounds, amount, investors, source |
| `company_relationships` | unique `(company_id, relationship_fingerprint)` | Entity/brand/market relationships |
| `company_research_directions` | unique `(company_id, direction)` | Exa direction status, result/source counts, cost |
| `company_research_claims` | unique `(company_id, direction, claim_fingerprint)` | Grounded external claims, confidence, evidence state, citations JSONB |

## Web-app overview view

`public.v_company_overview` returns every `companies` column plus:

- `technologies text[]` — sorted technology names
- `providers text[]` — sorted provider names
- `license_row_count`, `verified_license_count`
- `entity_count`, `people_count`

Example queries:

```sql
-- Company table
select domain, company_name, primary_entity, readiness_status,
       coverage_ratio, detected_technology_count, provider_count,
       official_license_count, technologies, providers
from public.v_company_overview
order by domain;

-- Technologies for a company
select name, category, vendor, confidence, evidence_count,
       signal_sources, scopes, review_required
from public.company_technologies
where company_id = $1
order by name;

-- Companies using a technology
select c.domain, c.company_name, ct.category, ct.confidence
from public.company_technologies ct
join public.companies c on c.id = ct.company_id
where ct.technology_slug = 'cloudflare';

-- Providers by relationship stage
select name, kind, deployment_status,
       relationship_technical_delivery,
       relationship_operator_disclosure,
       relationship_commercial_contract
from public.company_providers
where company_id = $1
order by name;

-- Licences / official records
select holder_name, authority, jurisdiction, license_number, status,
       verification_status, official_match, source_url
from public.company_licenses
where company_id = $1
order by official_match desc, authority;

-- People
select name, role, is_current, decision_maker_candidate,
       verification_status, source_url
from public.company_people
where company_id = $1
order by decision_maker_candidate desc, name;
```

## Sync behavior

- Normalization extracts all rows from a report snapshot.
- Dimension tables (`technologies`, `providers`) are upserted by `slug`.
- Latest-per-company child tables are refreshed by deleting rows for the
  company and inserting the normalized snapshot rows.
- `companies` is updated with overview fields and counts; `company_reports`
  receives `normalized_at` and `normalization_version`.
- `save_report_to_supabase(..., normalize=True)` is the default; pass
  `normalize=False` only for low-level tests/migrations.
- All normalized tables have indexes on `company_id`/dimension/filter columns
  and permissive RLS policies matching the existing publishable-key setup.
  Tighten write policies for production.
