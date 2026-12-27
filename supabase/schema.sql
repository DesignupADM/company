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
