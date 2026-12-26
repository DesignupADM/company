# Promofy Sales Pilot — Tiered Research Cadence

The pilot uses three levels of effort so 20–50 operator domains can be covered
without paying for a full scrape and Deep Search on every cycle.

| Phase | Frequency | Collection and analysis | Exa usage | Main output |
|---|---|---|---|---|
| Day 1 baseline | Once per operator list | Scrapy + Playwright HAR/HTML, DNS/TLS, all deterministic analyzers, DeepSeek profile | Four Deep Search directions (`management`, `funding`, `licenses`, `company_profile`) | Full `data/<domain>/` tree + `data/batch_day1.json` |
| Weekly signal sweep | Weekly | Exa Monitors only (no local scrape) | Search monitors with `7d` interval delivered to a webhook | News, partnership, hiring and licensing/regulatory leads for review |
| Monthly diff | Monthly | Fresh Scrapy + Playwright capture, DNS/TLS, analyzers, DeepSeek profile | Skip new Exa calls (`--no-exa`); existing `raw/exa_<domain>.json` is still analyzed if present | Updated history comparison and `data/batch_monthly_<YYYYMM>.json` |

The deterministic iGaming history comparison is written per domain under
`data/<domain>/analysis/history/igaming_stack/`. The monthly batch summary
records `stack_changes`: newly observed components, state changes and
components no longer observed in comparable captures.

## Operator CSV

Both the batch runner and the monitor setup example use a CSV with a domain
column and an optional company/operator name column:

```csv
company_name,domain
Acme Casino,acme.example
Beta Sports,beta.example
```

Accepted header aliases include `company_name`, `operator`, `operator_name`,
`company`, `brand`, `domain`, `website`, `url` and `site`. A single-column CSV
of domains or a headerless `Company,Domain` CSV also works. Domains are
normalized to lowercase hostnames and duplicates are skipped.

Validate rows without starting collection:

```bash
PYTHONPATH=. python3 -m Intelligence.batch_runner operators.csv --dry-run
```

## Day 1 baseline — full profile

Run from the repository root with secrets in `.env` or the process
environment:

```bash
PYTHONPATH=. python3 -m Intelligence.batch_runner operators.csv \
  --summary data/batch_day1.json
```

Defaults are the full pipeline: Scrapy/Playwright capture, DNS/TLS
infrastructure, all deterministic analyzers, full Exa Deep Search collection and
DeepSeek summary. Rows run sequentially; a failure or timeout for one domain is
recorded in the summary and does not stop the remaining operators. Use
`--start N` and `--limit N` to slice a list for retries.

After the run, check `completed` / `failed` in `data/batch_day1.json`, then
review each `data/<domain>/analysis/company_intelligence.txt`, the
`review_queue` in `final_report.json`, `entity_resolution.json` (including
quarantined same-name claims) and `coverage.json` (partial/restricted captures).
Missing API keys are recorded as `skipped`; they do not fail the batch.
Add `--regulatory` to the batch/pipeline command to collect official register
matches (UKGC, MGA, Curaçao, Anjouan, Colombia, Philippines, Gibraltar, Georgia, Ukraine, Estonia) during the baseline run.
After baseline results are available, run `python3 -m Intelligence.benchmark`
to compare precision/recall, entity/licence matching, contamination and
coverage against the labelled benchmark profiles.

## Weekly lightweight sweep — Exa Monitors

Create recurring Exa search monitors instead of crawling the websites again.
Monitors are hosted by Exa and deliver new results to an HTTPS webhook. Each
operator can have four narrow monitors (or one combined monitor per operator if
you want a smaller initial footprint):

| Topic | Example query |
|---|---|
| News / developments | `"{company}" OR "{domain}" news OR announcement OR "press release"` |
| Partnerships / suppliers | `"{company}" OR "{domain}" partnership OR integration OR "powered by"` |
| Job postings / hiring | `"{company}" OR "{domain}" jobs OR careers OR hiring` |
| Licensing / regulatory | `"{company}" OR "{domain}" gambling OR gaming license OR regulator` |

`POST https://api.exa.ai/monitors` request template:

```bash
curl -s -X POST "https://api.exa.ai/monitors" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $EXA_API_KEY" \
  -d '{
    "name": "pilot-acme.example-licensing",
    "search": {
      "query": "\"Acme Casino\" OR \"acme.example\" gambling OR gaming license OR regulator",
      "numResults": 5,
      "contents": {"highlights": true}
    },
    "trigger": {"type": "interval", "period": "7d"},
    "webhook": {
      "url": "https://your-webhook.example.com/exa",
      "events": ["monitor.run.completed"]
    }
  }'
```

Provision the same four monitors for every row in the operator CSV (set
`EXA_API_KEY` and `EXA_WEBHOOK_URL` in the environment; do not paste keys into
committed files):

```python
import os
import requests
from Intelligence.batch_runner import load_operator_rows

api_key = os.environ["EXA_API_KEY"]
webhook_url = os.environ["EXA_WEBHOOK_URL"]
topics = {
    "news": '"{company}" OR "{domain}" news OR announcement OR "press release"',
    "partnerships": '"{company}" OR "{domain}" partnership OR integration OR "powered by"',
    "jobs": '"{company}" OR "{domain}" jobs OR careers OR hiring',
    "licensing": '"{company}" OR "{domain}" gambling OR gaming license OR regulator',
}

for row in load_operator_rows("operators.csv"):
    for topic, template in topics.items():
        payload = {
            "name": f"pilot-{row['domain']}-{topic}",
            "search": {
                "query": template.format(**row),
                "numResults": 5,
                "contents": {"highlights": True},
            },
            "trigger": {"type": "interval", "period": "7d"},
            "webhook": {
                "url": webhook_url,
                "events": ["monitor.run.completed"],
            },
        }
        response = requests.post(
            "https://api.exa.ai/monitors",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=30,
        )
        response.raise_for_status()
        print(row["domain"], topic, response.json()["id"])
```

The create response returns `webhookSecret` once. Store it in your secret
manager for webhook signature verification; do not print or commit it. Verify
Exa webhook signatures before acting on payloads, and keep monitor output as
unverified leads until reviewed against the cited sources. Exa schedules a
`7d` monitor at a consistent point in the interval rather than at the exact
creation time. See the Exa Monitors quickstart for the current payload and
signature-verification details: <https://exa.ai/docs/monitors/quickstart>.

## Monthly diff — fresh capture without new Exa spend

```bash
PYTHONPATH=. python3 -m Intelligence.batch_runner operators.csv \
  --no-exa --summary data/batch_monthly_$(date +%Y%m).json
```

This runs Scrapy/Playwright, DNS/TLS, deterministic analysis and DeepSeek
summary for each operator, while skipping new Exa collection (`--no-exa`). If a
previous `raw/exa_<domain>.json` exists, the analyzer still projects it into the
updated report. The fresh iGaming capture produces a history comparison; check
`stack_changes` in the batch summary for new components, state changes and
components no longer observed. Add `--no-ai` to save DeepSeek cost on a
purely deterministic diff pass, or `--no-scrapy --no-exa` to re-analyze
existing raw captures only.

Example monthly cron entry (create `data/logs/` first; adjust the path):

```cron
0 3 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.batch_runner operators.csv --no-exa --summary data/batch_monthly_$(date +\%Y\%m).json >> data/logs/monthly_batch.log 2>&1
```

Weekly monitors are scheduled by Exa; no local cron entry is required for
them. Day 1 full runs are normally triggered once per new operator list.

## Official regulatory register snapshots

Refresh the full official register snapshots on the same monthly cycle (or
before a monthly customer diff), keeping previous snapshots intact on failure:

```cron
0 2 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.ukgc_register >> data/logs/ukgc_register.log 2>&1
30 2 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.mga_register --request-delay 1.2 >> data/logs/mga_register.log 2>&1
0 3 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.curacao_register --request-delay 1.0 >> data/logs/curacao_register.log 2>&1
30 3 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.kahnawake_register --request-delay 1.0 >> data/logs/kahnawake_register.log 2>&1
0 4 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.anjouan_register --request-delay 1.0 >> data/logs/anjouan_register.log 2>&1
30 4 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.tgc_register >> data/logs/tgc_register.log 2>&1
0 5 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.iom_register --request-delay 1.0 >> data/logs/iom_register.log 2>&1
30 5 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.ontario_register --request-delay 1.0 >> data/logs/ontario_register.log 2>&1
0 6 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.sweden_register --request-delay 1.0 >> data/logs/sweden_register.log 2>&1
30 6 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.spain_register --request-delay 1.0 >> data/logs/spain_register.log 2>&1
0 7 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.belgium_register --request-delay 1.0 >> data/logs/belgium_register.log 2>&1
30 7 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.germany_register --request-delay 1.0 >> data/logs/germany_register.log 2>&1
0 8 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.colombia_register --request-delay 1.0 >> data/logs/colombia_register.log 2>&1
30 8 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.philippines_register --request-delay 1.0 >> data/logs/philippines_register.log 2>&1
0 9 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. company_scrapers/.venv/bin/python -m Intelligence.regulatory.gibraltar_register --request-delay 0.2 >> data/logs/gibraltar_register.log 2>&1
30 9 1 * * cd "/home/coder/Company Intelligence" && mkdir -p data/logs && PYTHONPATH=. python3 -m Intelligence.regulatory.georgia_register --request-delay 1.0 >> data/logs/georgia_register.log 2>&1
```

The MGA verification host rate-limits burst traffic: keep verification-page
requests sequential (the scraper already does this and backs off on HTTP 429),
do not run multiple MGA refreshes in parallel, and treat Cloudflare challenges
as a failed run rather than retrying aggressively. Use `--verification-cache`
only for resuming a specific interrupted fetch; omit it on scheduled runs so
every snapshot is a fresh read.

The CGA register page links to dated PDFs that change on publication, so the
Curaçao scraper rediscovers the four links on every refresh and downloads them
sequentially with a delay (HTTP 429 is retried with backoff; challenge pages or
HTML returned instead of a PDF fail the run). Online gaming and enforcement
PDFs are required; missing land-based or certificate-holder PDFs are recorded
as warnings. Live extraction needs `pypdf` from `company_scrapers/.venv`; do
not run multiple Curaçao refreshes in parallel. Each refresh writes JSON/TXT
snapshots, a manifest with run ID/source URLs/UTC retrieval time/content
hash/parser version, `latest.json`, `runs.jsonl` and `failed/` records under
`data/regulatory/ukgc/`, `data/regulatory/mga/`,
`data/regulatory/curacao/`, `data/regulatory/kahnawake/`,
`data/regulatory/anjouan/`, `data/regulatory/tgc/` (blocked evidence under
`blocked/` and `manual_review_queue.jsonl` in the same root),
`data/regulatory/iom/`, `data/regulatory/ontario/`,
`data/regulatory/sweden/`, `data/regulatory/spain/`,
`data/regulatory/belgium/`, `data/regulatory/germany/`,
`data/regulatory/colombia/`, `data/regulatory/philippines/`,
`data/regulatory/gibraltar/`, `data/regulatory/georgia/` or
`data/regulatory/ukraine/`.

The Kahnawà:ke host requires a browser-like User-Agent for public pages and
WordPress API requests. Keep all page/API requests sequential with a delay
(HTTP 429 is retried with backoff); challenge pages, wrong content types or
partial payloads fail the run without replacing the published snapshot. The
scraper fetches all 134 WordPress notices regardless of category, preserves
permit-holder rows/URLs and flags register-vs-notice conflicts for review; it
does not override published permit status. It has no third-party dependencies
and can run with system `python3`.

The Coljuegos host is server-rendered and requires no browser or third-party
dependencies; scheduled refreshes read the operator table sequentially. The
scraper preserves published holder/contract exceptions and licensed websites
from `Sitio Web` only, keeping contact/social/blog links separate. Fetch,
parse, staged-validation or unusual-drop failures leave the published snapshot
intact.

The PAGCOR Philippines host publishes a server-rendered PDF; scheduled
refreshes use `pypdf` from `company_scrapers/.venv` (with `pdftotext -layout`
as fallback). The scraper preserves domestic accredited gaming-system
administrators, game offerings, brands, registered domains/URLs and suspension
notes while excluding offshore licensees and physical outlets. Fetch, PDF
extraction, parse, staged-validation or unusual-drop failures leave the
published snapshot intact.

The Gibraltar Gambling Division page links many short Approved Brands PDFs;
scheduled refreshes use `pypdf` from `company_scrapers/.venv` (with
`pdftotext -layout` fallback) and fetch each unique PDF sequentially with a
delay. The scraper includes B2B/B2C licence-holder sections, excludes the
support-services table, preserves RGL licences, brands, whitelabels and
explicitly published holder websites, and never infers a domain from a brand
name. Empty/under-construction PDFs and malformed/licence-less values are
retained for review; fetch, parse, staged-validation or unusual-drop failures
leave the published snapshot intact.

The Revenue Service of Georgia page uses a server-side jsGrid API requiring
the page anti-forgery token and session cookies; the scraper obtains both,
pages sequentially through the permit endpoint with a delay, and does not store
tokens or cookies in derived outputs. Promotional-draw permits and unrecognised
unrelated permit classes are excluded and counted in the scope filter.
Fetch/parse/validation failures leave the published snapshot intact.

The PlayCity Ukraine homepage links its licence register to a Google Drive PDF;
scheduled refreshes use `pypdf` from `company_scrapers/.venv` (with a
`pdftotext` fallback) and follow the current register link on every run. The
scraper keeps only the online poker, online casino and bookmaking sections,
preserves issuing/amendment/termination decisions, issue dates, explicitly
published websites and original Ukrainian wording (including expiry, annulment
and court wording), and excludes land-based/equipment/service/permit sections.
Fetch, PDF extraction, parse, staged-validation or unusual-drop failures leave
the published snapshot intact.

## Sales pilot feedback loop

Keep the weekly review lightweight and collect feedback from real pilot usage
for the first 2–4 weeks before committing to a Phase 2 feature. Track completed
operators, restricted/failed captures, stack changes sales actually acted on,
weekly monitor leads reviewed, and missing information sales repeatedly asks
for. Then choose the next feature from observed demand:

- **Contact enrichment** if sales needs named owners/contacts for outreach.
- **Event/social monitoring** if trigger-based alerts around partnerships,
  hiring or licensing are driving conversations.
- **Slack/CRM alerts** if the bottleneck is routing reviewed changes and
  monitor leads into the sales workflow.

Do not build all three speculatively; use the pilot feedback to pick one Phase 2
investment.
