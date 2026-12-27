-- Company Intelligence Platform — Supabase schema
-- Run this once in the Supabase SQL editor before syncing reports.
--
-- Tables:
--   public.companies        one row per analysed domain (latest state)
--   public.company_reports  full report snapshots keyed by domain + generated_at
--
-- Security note: the publishable key is a client-side key. The write policies
-- below allow the publishable key to upsert reports so the pipeline works
-- without a server secret. For production, replace the anon write policies with
-- authenticated/service-role-only policies and supply SUPABASE_SECRET_KEY or
-- SUPABASE_SERVICE_ROLE_KEY to the server process.

create table if not exists public.companies (
  id uuid primary key default gen_random_uuid(),
  domain text not null unique,
  company_name text,
  primary_entity text,
  coverage_status text,
  readiness_status text,
  readiness_ready boolean,
  latest_report_generated_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.company_reports (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  domain text not null,
  company_name text,
  generated_at timestamptz not null,
  readiness_status text,
  readiness_ready boolean,
  ai_status text,
  ai_summary text,
  summary jsonb not null default '{}'::jsonb,
  report jsonb not null,
  report_sha256 text,
  source_path text,
  s3_bucket text,
  s3_prefix text,
  artifact_count integer,
  artifact_bytes bigint,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (domain, generated_at)
);

alter table public.company_reports add column if not exists s3_bucket text;
alter table public.company_reports add column if not exists s3_prefix text;
alter table public.company_reports add column if not exists artifact_count integer;
alter table public.company_reports add column if not exists artifact_bytes bigint;

create index if not exists company_reports_domain_generated_at_idx
  on public.company_reports (domain, generated_at desc);

create index if not exists company_reports_generated_at_idx
  on public.company_reports (generated_at desc);

create index if not exists companies_updated_at_idx
  on public.companies (updated_at desc);

-- Keep updated_at current on upserts/updates.
create or replace function public.set_company_intelligence_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

drop trigger if exists companies_set_updated_at on public.companies;
create trigger companies_set_updated_at
  before update on public.companies
  for each row execute function public.set_company_intelligence_updated_at();

drop trigger if exists company_reports_set_updated_at on public.company_reports;
create trigger company_reports_set_updated_at
  before update on public.company_reports
  for each row execute function public.set_company_intelligence_updated_at();

-- Row Level Security.
alter table public.companies enable row level security;
alter table public.company_reports enable row level security;

drop policy if exists "companies_select_public" on public.companies;
create policy "companies_select_public"
  on public.companies for select
  to anon, authenticated
  using (true);

drop policy if exists "companies_insert_public" on public.companies;
create policy "companies_insert_public"
  on public.companies for insert
  to anon, authenticated
  with check (true);

drop policy if exists "companies_update_public" on public.companies;
create policy "companies_update_public"
  on public.companies for update
  to anon, authenticated
  using (true)
  with check (true);

drop policy if exists "company_reports_select_public" on public.company_reports;
create policy "company_reports_select_public"
  on public.company_reports for select
  to anon, authenticated
  using (true);

drop policy if exists "company_reports_insert_public" on public.company_reports;
create policy "company_reports_insert_public"
  on public.company_reports for insert
  to anon, authenticated
  with check (true);

drop policy if exists "company_reports_update_public" on public.company_reports;
create policy "company_reports_update_public"
  on public.company_reports for update
  to anon, authenticated
  using (true)
  with check (true);

grant select, insert, update on public.companies to anon, authenticated;
grant select, insert, update on public.company_reports to anon, authenticated;


-- Normalized company intelligence tables for web-app table queries.
-- Keeps company_reports.report JSONB as the immutable audit snapshot while
-- exposing latest per-company details in typed, indexed relational tables.

-- ---------------------------------------------------------------------------
-- Company overview columns
-- ---------------------------------------------------------------------------
alter table public.companies
  add column if not exists website_url text,
  add column if not exists primary_entity_id text,
  add column if not exists primary_entity_role text,
  add column if not exists operator_match_basis text,
  add column if not exists website_operator boolean,
  add column if not exists jurisdictions text[] not null default '{}'::text[],
  add column if not exists source_confidence text,
  add column if not exists entity_match_confidence text,
  add column if not exists coverage_ratio double precision,
  add column if not exists substantive_pages_completed integer,
  add column if not exists substantive_pages_total integer,
  add column if not exists partial_captures integer,
  add column if not exists restricted_captures integer,
  add column if not exists incomplete_captures integer,
  add column if not exists readiness_reasons text[] not null default '{}'::text[],
  add column if not exists detected_technology_count integer not null default 0,
  add column if not exists provider_count integer not null default 0,
  add column if not exists official_license_count integer not null default 0,
  add column if not exists review_required boolean,
  add column if not exists exa_status text,
  add column if not exists ai_status text,
  add column if not exists latest_report_id uuid references public.company_reports(id) on delete set null;

alter table public.company_reports
  add column if not exists normalized_at timestamptz,
  add column if not exists normalization_version text;

create index if not exists companies_readiness_updated_idx
  on public.companies (readiness_status, updated_at desc);
create index if not exists companies_coverage_updated_idx
  on public.companies (coverage_status, updated_at desc);
create index if not exists companies_latest_report_idx
  on public.companies (latest_report_id);
create index if not exists companies_jurisdictions_gin_idx
  on public.companies using gin (jurisdictions);

-- ---------------------------------------------------------------------------
-- Technology dimensions / per-company technologies
-- ---------------------------------------------------------------------------
create table if not exists public.technologies (
  slug text primary key,
  name text not null,
  category text,
  vendor text,
  first_seen_at timestamptz not null default now(),
  last_seen_at timestamptz not null default now()
);

create table if not exists public.company_technologies (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  technology_slug text not null references public.technologies(slug) on delete cascade,
  name text not null,
  category text,
  vendor text,
  confidence text,
  evidence_count integer not null default 0,
  signal_sources text[] not null default '{}'::text[],
  scopes text[] not null default '{}'::text[],
  review_required boolean not null default false,
  observed_at timestamptz,
  updated_at timestamptz not null default now(),
  unique (company_id, technology_slug)
);
create index if not exists company_technologies_company_idx
  on public.company_technologies (company_id);
create index if not exists company_technologies_slug_idx
  on public.company_technologies (technology_slug);
create index if not exists company_technologies_category_idx
  on public.company_technologies (category);
create index if not exists technologies_name_lower_idx
  on public.technologies (lower(name));

-- ---------------------------------------------------------------------------
-- Provider dimensions / per-company providers
-- ---------------------------------------------------------------------------
create table if not exists public.providers (
  slug text primary key,
  name text not null,
  canonical_name text,
  kind text,
  in_registry boolean not null default false,
  roles text[] not null default '{}'::text[],
  components text[] not null default '{}'::text[],
  markets text[] not null default '{}'::text[],
  first_seen_at timestamptz not null default now(),
  last_seen_at timestamptz not null default now()
);

create table if not exists public.company_providers (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  provider_slug text not null references public.providers(slug) on delete cascade,
  provider_id text,
  name text not null,
  canonical_name text,
  kind text,
  deployment_status text,
  confidence text,
  evidence_count integer not null default 0,
  in_registry boolean not null default false,
  relationship_technical_delivery text,
  relationship_catalogue_observation text,
  relationship_operator_disclosure text,
  relationship_named_game_attribution text,
  relationship_external_claim text,
  relationship_commercial_contract text,
  roles text[] not null default '{}'::text[],
  components text[] not null default '{}'::text[],
  scopes text[] not null default '{}'::text[],
  markets text[] not null default '{}'::text[],
  sources text[] not null default '{}'::text[],
  evidence_states text[] not null default '{}'::text[],
  review_required boolean not null default false,
  observed_at timestamptz,
  updated_at timestamptz not null default now(),
  unique (company_id, provider_slug)
);
create index if not exists company_providers_company_idx
  on public.company_providers (company_id);
create index if not exists company_providers_slug_idx
  on public.company_providers (provider_slug);
create index if not exists company_providers_kind_idx
  on public.company_providers (kind);
create index if not exists company_providers_deployment_idx
  on public.company_providers (deployment_status);
create index if not exists providers_name_lower_idx
  on public.providers (lower(name));

-- ---------------------------------------------------------------------------
-- Legal entities, brands, domains
-- ---------------------------------------------------------------------------
create table if not exists public.company_entities (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  entity_id text not null,
  name text not null,
  normalized_name text,
  role text,
  is_primary boolean not null default false,
  website_operator boolean,
  jurisdictions text[] not null default '{}'::text[],
  aliases text[] not null default '{}'::text[],
  registration_numbers text[] not null default '{}'::text[],
  source_url text,
  source_confidence text,
  entity_match_confidence text,
  operator_match_basis text,
  review_required boolean not null default false,
  evidence_count integer not null default 0,
  updated_at timestamptz not null default now(),
  unique (company_id, entity_id)
);
create index if not exists company_entities_company_idx
  on public.company_entities (company_id);
create index if not exists company_entities_primary_idx
  on public.company_entities (company_id, is_primary);

create table if not exists public.company_brands (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  brand text not null,
  brand_name text,
  domain_hint text,
  updated_at timestamptz not null default now(),
  unique (company_id, brand)
);
create index if not exists company_brands_company_idx
  on public.company_brands (company_id);

create table if not exists public.company_domains (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  domain text not null,
  is_primary boolean not null default false,
  updated_at timestamptz not null default now(),
  unique (company_id, domain)
);
create index if not exists company_domains_company_idx
  on public.company_domains (company_id);
create index if not exists company_domains_domain_idx
  on public.company_domains (domain);

-- ---------------------------------------------------------------------------
-- Licences, regulatory records/checks, enforcement
-- ---------------------------------------------------------------------------
create table if not exists public.company_licenses (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  license_fingerprint text not null,
  holder_entity_id text,
  holder_name text,
  authority text,
  jurisdiction text,
  license_number text,
  license_type text,
  status text,
  issue_date text,
  expiry_date text,
  activities text[] not null default '{}'::text[],
  source_id text,
  source_type text,
  source_url text,
  evidence_state text,
  verification_status text,
  official_match boolean not null default false,
  source_confidence text,
  entity_match_confidence text,
  review_required boolean not null default false,
  details text,
  updated_at timestamptz not null default now(),
  unique (company_id, license_fingerprint)
);
create index if not exists company_licenses_company_idx
  on public.company_licenses (company_id);
create index if not exists company_licenses_jurisdiction_idx
  on public.company_licenses (jurisdiction);
create index if not exists company_licenses_authority_idx
  on public.company_licenses (authority);
create index if not exists company_licenses_verification_idx
  on public.company_licenses (verification_status);

create table if not exists public.company_regulatory_records (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  record_fingerprint text not null,
  source_id text,
  source_name text,
  jurisdiction text,
  holder_name text,
  holder_entity_id text,
  license_number text,
  license_type text,
  status text,
  activities text[] not null default '{}'::text[],
  domains text[] not null default '{}'::text[],
  brand_names text[] not null default '{}'::text[],
  issue_date text,
  expiry_date text,
  source_url text,
  evidence_state text,
  verification_status text,
  entity_match_basis text,
  entity_match_confidence text,
  source_confidence text,
  review_required boolean not null default false,
  collected_at timestamptz,
  updated_at timestamptz not null default now(),
  unique (company_id, record_fingerprint)
);
create index if not exists company_regulatory_records_company_idx
  on public.company_regulatory_records (company_id);
create index if not exists company_regulatory_records_source_idx
  on public.company_regulatory_records (source_id, jurisdiction);

create table if not exists public.company_regulatory_checks (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  source_id text not null,
  source_name text,
  jurisdiction text,
  status text,
  reason text,
  source_url text,
  source_authenticity_status text,
  source_verified boolean,
  updated_at timestamptz not null default now(),
  unique (company_id, source_id)
);
create index if not exists company_regulatory_checks_company_idx
  on public.company_regulatory_checks (company_id);
create index if not exists company_regulatory_checks_status_idx
  on public.company_regulatory_checks (status);

create table if not exists public.company_enforcement_actions (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  action_fingerprint text not null,
  holder_name text,
  authority text,
  action_type text,
  action_date text,
  amount text,
  status text,
  findings text,
  summary text,
  source_url text,
  source_type text,
  attributed_to text[] not null default '{}'::text[],
  evidence_state text,
  verification_status text,
  source_confidence text,
  review_required boolean not null default false,
  updated_at timestamptz not null default now(),
  unique (company_id, action_fingerprint)
);
create index if not exists company_enforcement_company_idx
  on public.company_enforcement_actions (company_id);

-- ---------------------------------------------------------------------------
-- People, funding, relationships
-- ---------------------------------------------------------------------------
create table if not exists public.company_people (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  person_id text not null,
  entity_id text,
  name text not null,
  role text,
  status text,
  details text,
  is_current boolean,
  decision_maker_candidate boolean,
  linkedin_url text,
  source_url text,
  source_type text,
  evidence_state text,
  verification_status text,
  source_confidence text,
  entity_match_confidence text,
  review_required boolean not null default false,
  last_verified_at timestamptz,
  updated_at timestamptz not null default now(),
  unique (company_id, person_id)
);
create index if not exists company_people_company_idx
  on public.company_people (company_id);
create index if not exists company_people_current_idx
  on public.company_people (company_id, is_current);

create table if not exists public.company_funding_rounds (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  round_fingerprint text not null,
  round_name text,
  amount text,
  announced_date text,
  details text,
  investors text[] not null default '{}'::text[],
  source_url text,
  evidence_state text,
  verification_status text,
  review_required boolean not null default false,
  updated_at timestamptz not null default now(),
  unique (company_id, round_fingerprint)
);
create index if not exists company_funding_company_idx
  on public.company_funding_rounds (company_id);

create table if not exists public.company_relationships (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  relationship_fingerprint text not null,
  source_entity_id text,
  target text,
  relation_type text,
  market_scope text,
  source_url text,
  source_type text,
  evidence_ref text,
  matching_rule text,
  evidence_state text,
  verification_status text,
  source_confidence text,
  entity_match_confidence text,
  review_required boolean not null default false,
  updated_at timestamptz not null default now(),
  unique (company_id, relationship_fingerprint)
);
create index if not exists company_relationships_company_idx
  on public.company_relationships (company_id);
create index if not exists company_relationships_type_idx
  on public.company_relationships (relation_type);

-- ---------------------------------------------------------------------------
-- External research (Exa)
-- ---------------------------------------------------------------------------
create table if not exists public.company_research_directions (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  direction text not null,
  label text,
  status text,
  reason text,
  result_count integer not null default 0,
  source_count integer not null default 0,
  cost_dollars double precision,
  search_time_ms integer,
  review_required boolean not null default false,
  updated_at timestamptz not null default now(),
  unique (company_id, direction)
);
create index if not exists company_research_directions_company_idx
  on public.company_research_directions (company_id);

create table if not exists public.company_research_claims (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  direction text not null,
  field text not null,
  claim_fingerprint text not null,
  value text,
  confidence text,
  evidence_state text,
  review_required boolean not null default false,
  citations jsonb not null default '[]'::jsonb,
  updated_at timestamptz not null default now(),
  unique (company_id, direction, claim_fingerprint)
);
create index if not exists company_research_claims_company_idx
  on public.company_research_claims (company_id);
create index if not exists company_research_claims_direction_idx
  on public.company_research_claims (direction);

-- ---------------------------------------------------------------------------
-- Website / SEO / DNS / TLS summary (one row per company)
-- ---------------------------------------------------------------------------
create table if not exists public.company_web_infrastructure (
  company_id uuid primary key references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  page_title text,
  meta_description text,
  og_title text,
  og_description text,
  h1 text[] not null default '{}'::text[],
  h2 text[] not null default '{}'::text[],
  json_ld_types text[] not null default '{}'::text[],
  has_a boolean,
  has_aaaa boolean,
  has_ns boolean,
  has_tls boolean,
  has_spf boolean,
  has_dmarc boolean,
  has_mail_exchange boolean,
  dns_providers text[] not null default '{}'::text[],
  edge_providers text[] not null default '{}'::text[],
  mail_providers text[] not null default '{}'::text[],
  nameservers text[] not null default '{}'::text[],
  ip_addresses text[] not null default '{}'::text[],
  mail_exchanges text[] not null default '{}'::text[],
  tls_issuer_organization text,
  tls_issuer_common_name text,
  tls_protocol text,
  tls_cipher text,
  tls_not_before timestamptz,
  tls_not_after timestamptz,
  tls_days_until_expiry integer,
  updated_at timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- Game catalogue and provider disclosure listings
-- ---------------------------------------------------------------------------
create table if not exists public.company_games (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  game_fingerprint text not null,
  title text,
  canonical_title text,
  game_id text,
  canonical_game_id text,
  provider text,
  provider_code text,
  scope text,
  market_scope text,
  page_url text,
  launch_path text,
  artwork_file text,
  confidence text,
  in_registry boolean,
  review_required boolean not null default false,
  evidence_state text,
  match_basis text,
  updated_at timestamptz not null default now(),
  unique (company_id, game_fingerprint)
);
create index if not exists company_games_company_idx
  on public.company_games (company_id);
create index if not exists company_games_provider_idx
  on public.company_games (provider);

create table if not exists public.company_provider_listings (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  listing_fingerprint text not null,
  provider text,
  label text,
  scope text,
  listing_type text,
  context text,
  page_url text,
  link_host text,
  link_path text,
  confidence text,
  in_registry boolean,
  review_required boolean not null default false,
  evidence_state text,
  matching_rule text,
  updated_at timestamptz not null default now(),
  unique (company_id, listing_fingerprint)
);
create index if not exists company_provider_listings_company_idx
  on public.company_provider_listings (company_id);

-- ---------------------------------------------------------------------------
-- iGaming findings (per provider/component observation)
-- ---------------------------------------------------------------------------
create table if not exists public.company_igaming_findings (
  id uuid primary key default gen_random_uuid(),
  company_id uuid not null references public.companies(id) on delete cascade,
  report_id uuid references public.company_reports(id) on delete set null,
  finding_fingerprint text not null,
  provider text,
  component text,
  category text,
  state text,
  scope text,
  rule text,
  capture_id text,
  review_required boolean not null default false,
  updated_at timestamptz not null default now(),
  unique (company_id, finding_fingerprint)
);
create index if not exists company_igaming_findings_company_idx
  on public.company_igaming_findings (company_id);
create index if not exists company_igaming_findings_provider_idx
  on public.company_igaming_findings (provider);

-- ---------------------------------------------------------------------------
-- README-style overview view for web app tables
-- ---------------------------------------------------------------------------
create or replace view public.v_company_overview
with (security_invoker = true) as
select
  c.*,
  coalesce((
    select array_agg(ct.name order by ct.name)
    from public.company_technologies ct
    where ct.company_id = c.id
  ), '{}'::text[]) as technologies,
  coalesce((
    select array_agg(cp.name order by cp.name)
    from public.company_providers cp
    where cp.company_id = c.id
  ), '{}'::text[]) as providers,
  (select count(*) from public.company_licenses cl where cl.company_id = c.id)::integer as license_row_count,
  (select count(*) from public.company_licenses cl where cl.company_id = c.id and cl.official_match)::integer as verified_license_count,
  (select count(*) from public.company_entities ce where ce.company_id = c.id)::integer as entity_count,
  (select count(*) from public.company_people cp where cp.company_id = c.id)::integer as people_count
from public.companies c;

-- ---------------------------------------------------------------------------
-- RLS + grants for all normalized tables
-- ---------------------------------------------------------------------------
do $$
declare
  table_name text;
  normalized_tables text[] := array[
    'technologies',
    'company_technologies',
    'providers',
    'company_providers',
    'company_entities',
    'company_brands',
    'company_domains',
    'company_licenses',
    'company_regulatory_records',
    'company_regulatory_checks',
    'company_enforcement_actions',
    'company_people',
    'company_funding_rounds',
    'company_relationships',
    'company_research_directions',
    'company_research_claims',
    'company_web_infrastructure',
    'company_games',
    'company_provider_listings',
    'company_igaming_findings'
  ];
begin
  foreach table_name in array normalized_tables loop
    execute format('alter table public.%I enable row level security', table_name);
    execute format('drop policy if exists %I on public.%I', table_name || '_select_public', table_name);
    execute format('create policy %I on public.%I for select to anon, authenticated using (true)', table_name || '_select_public', table_name);
    execute format('drop policy if exists %I on public.%I', table_name || '_insert_public', table_name);
    execute format('create policy %I on public.%I for insert to anon, authenticated with check (true)', table_name || '_insert_public', table_name);
    execute format('drop policy if exists %I on public.%I', table_name || '_update_public', table_name);
    execute format('create policy %I on public.%I for update to anon, authenticated using (true) with check (true)', table_name || '_update_public', table_name);
    execute format('drop policy if exists %I on public.%I', table_name || '_delete_public', table_name);
    execute format('create policy %I on public.%I for delete to anon, authenticated using (true)', table_name || '_delete_public', table_name);
    execute format('grant select, insert, update, delete on public.%I to anon, authenticated', table_name);
  end loop;
end $$;

grant select on public.v_company_overview to anon, authenticated;
