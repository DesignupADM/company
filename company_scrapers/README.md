# Company Scrapers

Scrapy project with Cloudflare-aware session reuse, sticky Webshare proxies,
challenge/age-gate handling, politeness controls, and HAR capture.

## Setup

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Export WebShare sticky proxies via env (never commit credentials):

```bash
export WEBSHARE_STICKY_PROXIES='http://user:pass@ip:port,http://user:pass@ip2:port2'
```

## Export a Cloudflare session

Sessions are keyed per domain and stored under `session_store_data/` (configurable
with `SESSION_DIR`). Export a session once after solving the challenge in the browser:

```bash
python scripts/export_session.py \
  --domain example.com \
  --proxy "$WEBSHARE_STICKY_PROXIES" \
  --target-url https://example.com
```

The session JSON contains cookies (including `cf_clearance`), User-Agent, sticky
proxy and fingerprint data, and expires after `SESSION_TTL_SECONDS` (default 24h).

### Export via Browserless (no local GUI needed)

**Option A — Playwright `connectOverCDP`** (supported directly by `export_session.py`):

```bash
export BROWSERLESS_TOKEN="..."
python scripts/export_session.py \
  --domain curatiofoundation.org \
  --proxy 'http://user:pass@sticky-ip:port' \
  --target-url https://curatiofoundation.org/projects-publications/ \
  --auto --wait-timeout 120
```

When `--cdp-url` is omitted and `BROWSERLESS_TOKEN`/`--browserless-token` is set,
the script builds a Browserless CDP URL with launch params `token`,
`externalProxyServer=<sticky proxy>`, `stealth=true`, `headless=false`
(override with `--browserless-endpoint` / `--no-browserless-stealth` / `--headless`).
You can also pass a complete `--cdp-url 'wss://...?token=...&externalProxyServer=...'` directly.

**Option B — Browserless BAP** (`export_session_browserless.py`, supports `liveURL` / `solve()`):

```bash
export BROWSERLESS_TOKEN="..."
python scripts/export_session_browserless.py \
  --target-url https://curatiofoundation.org/projects-publications/ \
  --proxy 'http://user:pass@sticky-ip:port' \
  --live --auto --wait-timeout 120
```

Uses `BROWSERLESS_TOKEN` and a `/bql` endpoint (default
`wss://production-sfo.browserless.io/chromium/bql`). `--proxy` is applied
inside the Browserless session so the exit IP matches the Scrapy crawl.
`--live` prints an interactive viewer link for manual challenge solving;
`--auto` waits for the challenge title to clear; `--solve --solve-type cloudflare`
asks Browserless to solve the CAPTCHA. Output uses the same
`session_store_data/<domain>.json` format as the local export script.

## Running

```bash
scrapy list
scrapy crawl demo -O items.json

# Generic company crawl used by Intelligence/run_pipeline.py
scrapy crawl company -s DOMAIN=example.com -s COMPANY_NAME="Example" -O items.json
# Or override the start URL:
scrapy crawl company -a start_url=https://example.com/ -O items.json
```

`CompanySpider` (`company_scrapers/spiders/company.py`) accepts `domain`,
`company_name`, `start_url`/`url`, and `scheme` arguments or the matching
`DOMAIN` / `COMPANY_NAME` / `COMPANY_START_URL` / `COMPANY_URL_SCHEME`
settings. It yields one item for the homepage plus at most
`COMPANY_MAX_SCOPED_PAGES` (default 5) same-site links matching the analysis
scopes (`casino`, `sports`, `promotions`, `loyalty`, `terms`). Set
`COMPANY_FOLLOW_SCOPED_LINKS=False` to capture only the homepage. All session,
Cloudflare fallback and HAR capture behavior comes from the existing project
middleware/extensions unchanged.

## How the flow works

- `CloudflareSessionMiddleware` (`middlewares.py`):
  - Loads the domain session and applies cookies / User-Agent / sticky proxy.
  - Applies a sticky proxy even when no session exists (no origin-IP leak),
    keeps the selected proxy sticky per domain, and rotates to the next
    configured proxy on country/geo-block or challenge responses.
  - Detects Cloudflare challenge pages, WAF block pages (`Attention Required! |
    Cloudflare` / `Sorry, you have been blocked`), and country/geo/regulatory
    restriction pages, invalidates the session, strips stale `cf_clearance`,
    rotates proxies (up to `BLOCK_PROXY_MAX_RETRIES` for WAF blocks), retries
    (`CF_MAX_RETRIES`), then falls back to Browserless and pauses repeatedly
    challenged domains (`CF_DOMAIN_PAUSE_THRESHOLD` /
    `CF_DOMAIN_PAUSE_SECONDS`).
  - Detects age gates and raises `IgnoreRequest` so the page is skipped cleanly.
  - Optional `CF_REFRESH_HOOK` callable/dotted path is called as `hook(domain)`
    in a background thread to refresh sessions out-of-band.
- Project configuration (`company_scrapers/settings.py`):
  - Loads git-ignored project `.env` (`BROWSERLESS_TOKEN`,
    `WEBSHARE_PROXY_LIST_URL`, optional `WEBSHARE_STICKY_PROXIES`).
  - Downloads the Webshare proxy list from `WEBSHARE_PROXY_LIST_URL` and caches
    it in git-ignored `.webshare_proxies.json` (mode `600`).
  - Middleware order (`580`) ensures challenge/geo-block detection sees
    decompressed response bodies.
- `SessionHealthExtension` (`extensions/session_health.py`): periodically checks
  session validity via a Twisted `LoopingCall` and reports session stats.
- `HarCaptureExtension` (`extensions/har_capture/`): writes `.har` + `.html`
  files (optional off-thread writes and sampling) and attaches paths/metadata to
  `request.meta["har_capture"]`.
- `NetworkHarExtension` (`extensions/network_har.py`): enabled by default; for
  each domain's first HTML response it runs the Playwright full-network capture
  in a background thread (session cookies/UA/proxy applied) and writes
  `har_captures/network_<domain>.har`, `.html`, and a `.txt` request summary
  (`Total entries` + `status | method | mimeType | url` per line). On engine
  stop it waits for in-flight captures so files are always flushed.
  Existing HARs (standard logs and single-entry HarCapture files) can be
  converted with `python scripts/har_to_txt.py <file-or-dir>`.

## Full-network HAR (browser Network tab capture)

The Scrapy HAR extension only records requests made by Scrapy itself (HTML
documents, robots.txt, explicit follow-up Requests) — it cannot see JS/XHR/CSS/
font/image requests because Scrapy does not execute pages. For a complete
DevTools-Network-tab style HAR, use the Playwright-based script:

```bash
python scripts/capture_network_har.py \
  --url https://example.com \
  --headless \
  --har-output har_captures/network_example.har \
  --html-output har_captures/network_example.html \
  --wait-ms 3000
```

Options: `--proxy` (or first `WEBSHARE_STICKY_PROXIES` entry), `--session`
(auto-detects `session_store_data/<domain>.json`), `--headless`, `--solve`
(press ENTER after solving a challenge), `--har-content embed|attach|omit`,
`--wait-until` (default `load`), `--wait-ms` (default 3000), `--scroll`/
`--no-scroll` (default on; scrolls to trigger lazy WP Rocket scripts, with
`--scroll-steps`/`--scroll-px`), `--ignore-https-errors`. The browser context is
always closed gracefully so the complete buffered HAR is flushed to disk. It
records every network request the page makes (document, script, stylesheet,
image, font, fetch, xhr, ping, media, etc.). A matching `.txt` request summary
is written beside every `.har` (also available for existing files via
`python scripts/har_to_txt.py`).

## Browserless browser fallback (BAP)

If a Cloudflare challenge survives all retries and `BROWSERLESS_TOKEN` is set
(or `BROWSERLESS_BROWSER_FALLBACK_ENABLED = True` with a token), the middleware
opens the URL in a Browserless-hosted browser via BAP (`goto` + `solve` with
type `cloudflare`), waits for the challenge title to clear, and returns the
resulting HTML as a normal Scrapy `HtmlResponse`. Uses Browserless's own IP
(no Webshare proxy; free/limited plans reject `externalProxyServer`). Stats:
`browserless/browser_fetch`, `browserless/browser_fetch_error`,
`browserless/browser_fetch_empty`. Tuning: `BROWSERLESS_ENDPOINT`,
`BROWSERLESS_FETCH_TIMEOUT_MS`, `BROWSERLESS_SOLVE_TYPE`,
`BROWSERLESS_SOLVE_TIMEOUT_MS`, `BROWSERLESS_WAIT_TIMEOUT`.

When `NETWORK_HAR_ENABLED` is true, the fallback also builds the full network
HAR from BAP response events collected during the Browserless browser session
(request URL/method/status/headers/resource type + embedded main-document HTML)
and writes `har_captures/network_<domain>.har`, `.html`, and `.txt`. Note: BAP
event payloads do not include subresource response bodies, so only the main
document HTML is embedded in that HAR. The local `NetworkHarExtension` skips
challenge pages and pages flagged `browserless_fallback` to avoid overwriting
the Browserless HAR with a local challenge capture.

## Key settings

| Setting | Default | Purpose |
|---------|---------|---------|
| `WEBSHARE_STICKY_PROXIES` | from env | Sticky proxy URLs |
| `WEBSHARE_PROXY_COUNTRIES` | unset | Comma-separated ISO country pools to preload (e.g. `US,GB,FR,DE,CA,ES`) |
| `WEBSHARE_DOMAIN_COUNTRY_MAP` | unset | Domain-to-country routing overrides (e.g. `bet365.com:GB`) |
| `WEBSHARE_RESIDENTIAL_PROXY_LIST_URL` | unset | Optional Webshare residential proxy list used after shared proxies fail |
| `PROXY_BLOCK_COOLDOWN_SECONDS` | `1800` | Cooldown for proxies that returned a WAF block |
| `PYDOLL_FALLBACK_ENABLED` | `1` | Use local Chrome through Pydoll after Browserless fails |
| `PYDOLL_TIMEOUT_SECONDS` | `60` | Pydoll navigation timeout |
| `PYDOLL_WAIT_SECONDS` | `2` | Wait after navigation for rendered content |
| `PYDOLL_MAX_PROXIES` | `3` | Max proxy attempts for one Pydoll fallback |
| `PYDOLL_HEADLESS` | `0` | Run Pydoll headful under Xvfb by default |
| `SESSION_DIR` | package `session_store_data/` | Session storage directory |
| `SESSION_TTL_SECONDS` | `86400` | Session TTL |
| `CF_MAX_RETRIES` | `1` | Challenge retry limit |
| `BLOCK_PROXY_MAX_RETRIES` | `8` | Cloudflare WAF block-page proxy rotation limit |
| `CF_DOMAIN_PAUSE_THRESHOLD` | `5` | Challenges before pause |
| `CF_DOMAIN_PAUSE_SECONDS` | `900` | Pause duration |
| `CF_REFRESH_HOOK` | unset | Optional session refresh callable |
| `HAR_CAPTURE_ENABLED` | `True` | Enable HAR capture |
| `HAR_CAPTURE_DIR` | `har_captures` | HAR/HTML output directory |
| `HAR_CAPTURE_ASYNC` | `True` | Off-thread file writes |
| `HAR_CAPTURE_SAMPLE_RATE` | `1.0` | Fraction of responses captured |
| `NETWORK_HAR_ENABLED` | `True` | Auto full-network HAR per domain |
| `NETWORK_HAR_DIR` | `har_captures` | Full-network HAR output directory |
| `NETWORK_HAR_HEADLESS` | `True` | Run network capture browser headless |
| `NETWORK_HAR_MAX_CONCURRENCY` | `1` | Simultaneous Chromium captures |

## Tests

Run offline tests with:

```bash
.venv/bin/python -m unittest test_challenges test_session_system test_e2e_scrapy -v
```

Challenge/age detection and retries are heuristic; the fake fixture server in
`test_e2e_scrapy.py` covers retry and skip behavior end-to-end.
