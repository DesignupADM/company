# Supabase persistence

`Intelligence/supabase_store.py` stores derived Company Intelligence reports in
Supabase. Raw HTML/HAR captures, request headers, cookies, proxy credentials and
API keys are never uploaded.

## Setup

1. Install dependencies (`supabase` is in `company_scrapers/requirements.txt`):

   ```bash
   source company_scrapers/.venv/bin/activate
   pip install -r company_scrapers/requirements.txt
   ```

2. Configure credentials in process environment or git-ignored `.env`
   (project root or `company_scrapers/`):

   ```bash
   SUPABASE_URL=https://<project>.supabase.co
   SUPABASE_PUBLISHABLE_KEY=sb_publishable_...
   ```

   Optional server-side keys are preferred automatically when present:
   `SUPABASE_SECRET_KEY` or `SUPABASE_SERVICE_ROLE_KEY`.

3. Apply the schema once in the Supabase SQL editor:

   ```text
   supabase/schema.sql
   ```

## Tables

- `public.companies` — one row per domain with latest company identity,
  coverage/readiness status and latest report timestamp.
- `public.company_reports` — full derived report snapshots with searchable
  summary columns, AI narrative text, report SHA-256, source path, remote
  artifact metadata (`s3_bucket`, `s3_prefix`, `artifact_count`,
  `artifact_bytes`) and JSONB `report` payload. Rows are unique per
  `(domain, generated_at)` and upserted idempotently. The pipeline uploads
  files to Bunny S3 before the Supabase upsert so these columns point at the
  remote artifact prefix.

`report` contains the same derived JSON written to
`data/<domain>/analysis/final_report.json`. `ai_summary` contains
`company_intelligence.txt` when present. `summary` contains compact queryable
fields (detected technologies, iGaming/provider counts, coverage, readiness,
Exa/AI statuses and stack changes).

## Pipeline integration

`Intelligence.run_pipeline` accepts `save_to_supabase=True` (and an optional
injected `supabase_client`). The CLI enables it by default; use `--no-supabase`
to disable. `Intelligence.batch_runner` has the same `--no-supabase` flag.
The pipeline catches storage errors and records the result under
`final_report.json["storage"]["supabase"]`; a Supabase outage does not fail the
local report.

## Bulk sync

```bash
# Validate payloads without network calls
PYTHONPATH=. python -m Intelligence.supabase_store --sync --dry-run

# Save all top-level data/<domain>/analysis/final_report.json reports
PYTHONPATH=. python -m Intelligence.supabase_store --sync

# Include data/refreshes/** reports too
PYTHONPATH=. python -m Intelligence.supabase_store --sync --include-refreshes

# Save selected files
PYTHONPATH=. python -m Intelligence.supabase_store \
  --report data/example.com/analysis/final_report.json

# Read the latest stored metadata/row for a domain
PYTHONPATH=. python -m Intelligence.supabase_store --fetch-domain example.com

# Fetch the full stored report JSON to a local file
PYTHONPATH=. python -m Intelligence.supabase_store \
  --fetch-domain example.com --output /tmp/example-final-report.json
```

Schema migration `supabase/migrations/0002_remote_storage_metadata.sql` adds
the S3 metadata columns; `supabase/schema.sql` also includes them for new
projects. Migration `0003_normalized_company_schema.sql` adds the normalized
web-app tables and `v_company_overview`; see `Intelligence/DATABASE_SCHEMA.md`.
New reports are normalized automatically after each Supabase save.

## Security note

The supplied publishable key is a client-side key. `supabase/schema.sql` enables
RLS with permissive select/insert/update policies for `anon`/`authenticated` so
the publishable key can upsert reports. For production, tighten those write
policies to authenticated users or the service role only, and provide
`SUPABASE_SECRET_KEY` / `SUPABASE_SERVICE_ROLE_KEY` to the server process. Do
not commit `.env` files.
