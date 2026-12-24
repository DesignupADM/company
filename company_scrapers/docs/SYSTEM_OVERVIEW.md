# Scraper System Overview

## 1. Purpose

This Scrapy-based scraping system is built for Cloudflare-protected and JavaScript-heavy websites. It provides:

1. Per-domain session reuse (cookies, User-Agent, fingerprint, sticky proxy).
2. Politeness controls, challenge retries, circuit-breaker pausing and age-gate skipping.
3. A fallback to a **Browserless-hosted real browser** (BAP + Cloudflare `solve`) when Cloudflare blocks Scrapy.
4. HAR / HTML / TXT capture for network analysis at multiple levels.

Spider `parse()` methods contain no Cloudflare, proxy or session logic. They only yield normal requests and parse responses.

---

## 2. Request Lifecycle

```
Scrapy Request
  ↓
CloudflareSessionMiddleware.process_request
  ├─ domain paused? → IgnoreRequest
  ├─ load session for host (cookies, UA, fingerprint)
  ├─ apply sticky proxy (Webshare) even if no session exists
  └─ set Accept-Language / fingerprint headers
  ↓
Downloader (request sent through Webshare proxy)
  ↓
CloudflareSessionMiddleware.process_response
  ├─ age verification page → IgnoreRequest (page skipped)
  ├─ Cloudflare challenge:
  │    ├─ retry once:
  │    │    ├─ invalidate session
  │    │    ├─ strip stale cf_clearance cookies
  │    │    ├─ mark challenge for circuit breaker
  │    │    ├─ trigger optional CF_REFRESH_HOOK in background
  │    │    └─ retry request with cf_retries + 1
  │    └─ still blocked after max retries:
  │         ├─ increment challenge/blocked
  │         ├─ pause domain if threshold reached
  │         ├─ if BROWSERLESS_TOKEN configured:
  │         │    └─ browser_fetch() via Browserless BAP
  │         │         ├─ open URL in Browserless browser (no Webshare proxy)
  │         │         ├─ detect challenge title
  │         │         ├─ page.solve(type="cloudflare")
  │         │         ├─ wait for title to clear
  │         │         ├─ collect response events → build HAR/HTML/TXT
  │         │         └─ return solved HTML as HtmlResponse to spider
  │         └─ otherwise return original blocked response
  └─ successful response:
       ├─ reset challenge counter
       └─ return response → spider.parse()
```

---

## 3. Components

| File | Role |
|------|------|
| `company_scrapers/session_store.py` | `SessionManager`: per-domain session JSON in `session_store_data/`, TTL expiry, atomic writes, sticky proxy selection, challenge counters, domain pause, `CF_REFRESH_HOOK` background refresh, shared `get_session_manager(crawler)` |
| `company_scrapers/challenges.py` | Shared detectors `is_challenge_response()` and `is_age_verification_response()`; `ChallengeMiddleware` / `ChallengeDetected` kept for tests/back-compat (not registered by default) |
| `company_scrapers/middlewares.py` | `CloudflareSessionMiddleware`: session/proxy application, challenge retry, circuit breaker, age-gate skip, Browserless browser fallback |
| `company_scrapers/browserless.py` | `browser_fetch()` via BAP: opens page, solves challenge, waits for title clearance, collects response events, writes HAR/HTML/TXT; runs in a worker thread because BAP sync cannot run inside Scrapy's asyncio loop. Also contains optional `smart_scrape()` helper (not used by default) |
| `company_scrapers/network_har.py` | Playwright full-network HAR capture (local browser), `har_to_txt()` summary builder, CDP HAR helper |
| `company_scrapers/extensions/har_capture.py` | Scrapy-level HAR: one `.har` + `.html` per captured response (default statuses 200/403/429/503), attaches `request.meta["har_capture"]`; supports async writes + sampling |
| `company_scrapers/extensions/network_har.py` | Automatic full-network HAR for first HTML page per domain via local Playwright (`NETWORK_HAR_ENABLED=True` by default); skips challenge pages and Browserless-fallback pages so it does not overwrite the Browserless HAR |
| `company_scrapers/extensions/session_health.py` | Periodic session validity check via Twisted `LoopingCall`; session hit/miss/expired stats |
| `scripts/export_session.py` | Export a real session with headed Playwright, or via remote Browserless `connectOverCDP` when `BROWSERLESS_TOKEN`/`--cdp-url` is provided; builds CDP URL with `externalProxyServer`, `stealth`, `headless` launch params |
| `scripts/export_session_browserless.py` | BAP-based session export with `--live` (human live URL), `--solve` (Cloudflare solve), `--auto` |
| `scripts/capture_network_har.py` | CLI full-network HAR capture using local Playwright (proxy/session support, `load` + wait + scroll) |
| `scripts/har_to_txt.py` | Convert existing `.har` files into `.txt` request summaries |

---

## 4. HAR Outputs (`har_captures/`)

For each domain the system can produce:

- `network_<domain>.har` — full network capture (local Playwright, or BAP event capture for Browserless fallback)
- `network_<domain>.html` — rendered HTML
- `network_<domain>.txt` — line-per-request summary:

```
Total entries: N
status | method | mimeType | url
```

- `<domain>_<path>_<id>.har` / `.html` — Scrapy-level response HAR from `HarCaptureExtension`

`HarCaptureExtension` also sets on the request:

```python
request.meta["har_capture"] = {
    "har_file": "...",
    "html_file": "...",
    "status": 200,
    "url": "...",
}
```

---

## 5. Configuration

### Proxy

```bash
export WEBSHARE_STICKY_PROXIES='http://user:pass@sticky-ip:port,http://user:pass@ip2:port2'
```

- Credentials are not hardcoded.
- Use fixed/sticky single-IP proxies for Cloudflare session consistency; avoid `-rotate` endpoints for session reuse.

### Browserless fallback

```bash
export BROWSERLESS_TOKEN='...'
```

```python
BROWSERLESS_ENDPOINT = "wss://production-sfo.browserless.io/chromium/bql"
BROWSERLESS_BROWSER_FALLBACK_ENABLED = bool(BROWSERLESS_TOKEN)
BROWSERLESS_FETCH_TIMEOUT_MS = 180000
BROWSERLESS_SOLVE_TYPE = "cloudflare"
BROWSERLESS_SOLVE_TIMEOUT_MS = 90000
BROWSERLESS_WAIT_TIMEOUT = 60
```

### Politeness and resilience

```python
CONCURRENT_REQUESTS_PER_DOMAIN = 2
DOWNLOAD_DELAY = 1.5
AUTOTHROTTLE_ENABLED = True
RETRY_TIMES = 2
RETRY_HTTP_CODES = [429, 500, 502, 503, 504]
CF_MAX_RETRIES = 1
CF_DOMAIN_PAUSE_THRESHOLD = 5
CF_DOMAIN_PAUSE_SECONDS = 900
SESSION_TTL_SECONDS = 86400
```

### HAR

```python
HAR_CAPTURE_ENABLED = True
HAR_CAPTURE_DIR = "har_captures"
HAR_CAPTURE_STATUS_CODES = ["200", "403", "429", "503"]
HAR_CAPTURE_ASYNC = True
HAR_CAPTURE_SAMPLE_RATE = 1.0
NETWORK_HAR_ENABLED = True
NETWORK_HAR_DIR = "har_captures"
NETWORK_HAR_HEADLESS = True
NETWORK_HAR_WAIT_MS = 3000
NETWORK_HAR_SCROLL = True
NETWORK_HAR_MAX_CONCURRENCY = 1
```

### Optional session refresh hook

```python
CF_REFRESH_HOOK = "myproject.solvers.refresh_session"  # or a callable
```

Called as `hook(domain)` in a background thread when a challenge invalidates a session.

---

## 6. Observability (Scrapy stats)

- `cf/session_hit`, `cf/session_expired`, `cf/session_miss`
- `challenge/blocked`
- `age/skipped`
- `cf/domain_paused`, `cf/domain_paused_skip`
- `browserless/browser_fetch`, `browserless/browser_fetch_error`, `browserless/browser_fetch_empty`
- `network_har/started`, `network_har/captured`, `network_har/failed`
- `har/captured`, `har/files`

---

## 7. Verified Scenarios

- **`curatiofoundation.org`**: Scrapy 403 → retry → Browserless browser solved Cloudflare Turnstile → real page returned and scraped (title, H1, 120 links); Browserless BAP HAR captured (75 entries) + `.html` + `.txt`.
- **Non-challenge sites** (e.g. `promofy.ai`, `www.xtremepush.com`, `techservice.ge`, `crocobet.com`): normal session/proxy flow plus local Playwright full-network HAR (JS/CSS/fonts/XHR/fetch) with wait + scroll.
- **Geo-blocked sites** (e.g. `betsson.com`, `1win.com` with certain exits): documented; `1win.com` accessible via US/GB proxy (`soft_block`/`partial_block`) while DE returned `hard_block` 403.
- **AWS WAF / JS-gated sites** (e.g. `betsson.com`): Scrapy gets the JS-required/geo page; browser flow can execute WAF JS but geo access depends on proxy region.

---

## 8. Known Limitations

1. **Browserless free/limited token cannot use the Webshare proxy.** `externalProxyServer` returns 401: *"Only paid cloud-unit plans can utilize a third-party proxy."* The fallback therefore uses Browserless's own IP and returns HTML directly; Browserless-issued `cf_clearance` cannot be reused in a Scrapy request that exits via a different Webshare IP.
2. **BAP HAR limitations.** Response events include URL, method, status, headers and resource type; the main document HTML is embedded. Subresource response bodies and request headers/postData are not included. Full bodies require local Playwright `record_har` or a paid Browserless plan + CDP.
3. **Turnstile sessions need real interaction** (local desktop export, VNC/Xvfb, or Browserless `solve()`). Headless auto-export usually does not pass Turnstile.
4. **Browserless `solve()` consumes units** per page (~10+ units for captcha).
5. `ChallengeMiddleware` is kept for tests/back-compat but is not registered; `CloudflareSessionMiddleware` handles detection itself.
6. `session_store_data/` requires real exported sessions for cookie-based reuse; no fake/test cookies are present in production code.

---

## 9. Running

```bash
# Scrapy crawl with session/proxy flow and automatic HAR/network capture
WEBSHARE_STICKY_PROXIES='http://user:pass@sticky-ip:port' \
BROWSERLESS_TOKEN='...' \
scrapy crawl <spider_name> -O items.json
```

```bash
# Export a session locally (headed browser, solve challenge manually)
python scripts/export_session.py \
  --domain example.com \
  --proxy 'http://user:pass@sticky-ip:port' \
  --target-url https://example.com/

# Export via Browserless BAP with interactive live URL / solve
python scripts/export_session_browserless.py \
  --target-url https://example.com/ \
  --live --auto --wait-timeout 120

# Capture full network HAR via CLI
python scripts/capture_network_har.py \
  --url https://example.com/ --headless

# Convert existing HARs to TXT summaries
python scripts/har_to_txt.py har_captures/network_example.har
```

---

## 10. Tests

```bash
python -m unittest test_challenges test_session_system test_e2e_scrapy
```

16 tests cover session lifecycle, circuit breaker, proxy fallback, challenge retry, age-gate skip, Browserless fallback, HAR-to-TXT conversion, and a real Scrapy end-to-end crawl.
