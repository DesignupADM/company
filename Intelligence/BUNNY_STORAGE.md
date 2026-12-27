# Bunny Storage uploads (S3-compatible)

`Intelligence/bunny_storage.py` uploads generated Company Intelligence files to
a Bunny Storage zone using its S3-compatible endpoint and `boto3` (path-style
addressing, AWS Signature V4). Raw captures, analysis output, regulatory
snapshots, historical refreshes and AI profiles are uploaded; local secrets,
session cookies and caches are excluded.

## Setup

1. In Bunny, create a Storage Zone with **S3 Compatibility** enabled and note
   its region (`de`, `ny`, `sg`, `uk`, `se`, `la`, `jh` or `syd`).
2. Use the storage zone **Access** tab credentials:

   ```bash
   BUNNY_STORAGE_ZONE=<storage zone name / bucket / Access Key ID>
   BUNNY_STORAGE_PASSWORD=<storage zone password / Secret Access Key>
   BUNNY_STORAGE_REGION=de
   # optional:
   # BUNNY_STORAGE_ENDPOINT=https://de-s3.storage.bunnycdn.com
   # BUNNY_STORAGE_PREFIX=company-intelligence
   # BUNNY_UPLOAD_MANIFEST=/path/to/.bunny_upload_manifest.json
   ```

   Put these in the process environment, project root `.env` or
   `company_scrapers/.env` (git-ignored). The endpoint defaults to
   `https://<region>-s3.storage.bunnycdn.com`.

3. Install dependencies (`boto3` is in `company_scrapers/requirements.txt`):

   ```bash
   source company_scrapers/.venv/bin/activate
   pip install -r company_scrapers/requirements.txt
   ```

## Automatic uploads

- `python -m Intelligence.run_pipeline` and `Intelligence.batch_runner` upload
  `data/<domain>/raw/` and `data/<domain>/analysis/` after each run. Pass
  `--no-bunny` to disable.
- `python -m Intelligence.refresh_reports` uploads its generated refresh
  directory. Pass `--no-bunny` to disable.
- Each `python -m Intelligence.regulatory.<source>_register` command uploads its
  output directory after publishing a snapshot. Pass `--no-bunny` to disable.
- Missing Bunny configuration records a `skipped` status and never fails the
  pipeline or CLI. Upload errors are per-file and non-fatal; inspect
  `storage.bunny` in `final_report.json` or the JSON output/summary.

Object keys preserve project-relative paths:

```text
data/example.com/raw/network_example.com.har
data/example.com/raw/exa_example.com.json
data/example.com/analysis/final_report.json
data/example.com/analysis/company_intelligence.txt
data/regulatory/ukgc/snapshots/.../ukgc_register.json
data/refreshes/<timestamp>/comparison.md
```

## Bulk sync / CLI

```bash
# Preview keys and sizes without contacting Bunny
PYTHONPATH=. python -m Intelligence.bunny_storage --sync data --dry-run

# Upload all existing data (idempotent via .bunny_upload_manifest.json)
PYTHONPATH=. python -m Intelligence.bunny_storage --sync data

# Also include standalone Scrapy captures
PYTHONPATH=. python -m Intelligence.bunny_storage \
  --sync data company_scrapers/har_captures

# Upload a single file or directory
PYTHONPATH=. python -m Intelligence.bunny_storage \
  --file data/example.com/analysis/final_report.json
PYTHONPATH=. python -m Intelligence.bunny_storage \
  --sync data/example.com

# Force re-uploading unchanged files
PYTHONPATH=. python -m Intelligence.bunny_storage --sync data --force

# Override the key prefix or root for arbitrary files
PYTHONPATH=. python -m Intelligence.bunny_storage \
  --sync /tmp/exports --key-root /tmp --prefix exports/import
```

The manifest stores size/mtime/etag per uploaded object locally
(`.bunny_upload_manifest.json`, git-ignored) so repeat syncs skip unchanged
files. Delete the manifest or pass `--force` to re-upload everything. Upload
limits/retries follow Bunny's S3 compatibility; boto3 retries transient errors
with standard backoff.

## Exclusions

The uploader refuses to upload `.env*`, `.webshare_proxies.json`,
`session_store_data`, `.git`, `.venv`, `__pycache__`, `.pyc`/`.pyo`, `.log`,
`.DS_Store` and manifest/temp files. Only derived/explicitly generated data
directories should be passed to sync.
