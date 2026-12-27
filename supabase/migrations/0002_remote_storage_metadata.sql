-- Add S3/Bunny artifact metadata columns to company_reports.
alter table public.company_reports add column if not exists s3_bucket text;
alter table public.company_reports add column if not exists s3_prefix text;
alter table public.company_reports add column if not exists artifact_count integer;
alter table public.company_reports add column if not exists artifact_bytes bigint;

create index if not exists company_reports_s3_bucket_prefix_idx
  on public.company_reports (s3_bucket, s3_prefix);
