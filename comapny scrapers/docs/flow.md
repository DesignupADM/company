# Cloudflare Challenge Handling & Session Management

## Overview

This document explains the flow for running a Scrapy-based web scraper that reliably handles Cloudflare anti-bot protection on a headless server.

---

## 🎯 Core Philosophy

**Solve once → reuse aggressively.** Rather than solving Cloudflare challenges on every request, we:

1. **Export a session once** (with valid `cf_clearance` cookie and fingerprint)
2. **Store it as JSON** on the server
3. **Middleware applies it automatically** to every request
4. **Refresh periodically** before the session expires

This avoids headless browser unreliability and per-request solver costs.

---

## 📁 Directory Structure

```
/home/coder/Company Intelligence/comapny scrapers/
├── .venv/                    # Python virtual environment
├── company_scrapers/         # Scrapy project package
│   ├── settings.py           # Configuration
│   ├── middlewares.py        # Session + challenge middleware
│   ├── session_store.py      # File-based session store
│   ├── items.py              # Scraped item definition
│   ├── pipelines.py          # Item processing pipeline
│   ├── challenges.py         # Cloudflare detection logic
│   └── spiders/              # Spider definitions
│       └── demo.py           # Example spider
├── requirements.txt          # Python dependencies
├── scrapy.cfg               # Scrapy deployment config
├── session_store_data/       # <-- Session JSON files go here
│   ├── example.com.json
│   └── example.com_ip.txt
└── scripts/                  # Automation scripts
    └── export_session.py     # Playwright-based session export
```

---

## 🔄 The Complete Flow

### Phase 1: Session Export (One-Time or Periodic)

**Command (run on local machine or CI with display):**

```bash
source .venv/bin/activate
python scripts/export_session.py \
    --domain "example.com" \
    --proxy "http://user:pass@1.2.3.4:8080" \
    --target-url "https://example.com" \
    --output-dir ./session_store_data
```

**What happens:**

1. Playwright launches Chromium with your sticky proxy
2. Navigates to the target URL
3. **You complete the Cloudflare challenge** in the browser window
4. Press ENTER in the terminal
5. Script captures and saves:
   - `cf_clearance` cookie (the critical token)
   - Other Cloudflare cookies (`cf_ray`, `cf_bm`)
   - Exact User-Agent string
   - Fingerprint data (viewport, locale, timezone, platform)
   - Confirmed outbound IP
6. Writes `session_store_data/example.com.json`

**Output (relevant excerpt):**

```json
{
  "domain": "example.com",
  "cookies": {
    "cf_clearance": "continuous.abc123def456...",
    "cf_ray": "123.paris1-1234567890.00000000"
  },
  "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ...",
  "proxy": "http://user:pass@1.2.3.4:8080",
  "fingerprint": {
    "viewport": {"width": 1920, "height": 1080},
    "locale": "en-US",
    "timezone": "America/New_York",
    "platform": "Win32"
  },
  "created_at": 1734567890.123,
  "expires_at": 1734567890.123 + 86400  // 24 hours
}
```

⚠️ **Important:** The proxy IP used during export MUST match the proxy used during scraping. Cloudflare ties `cf_clearance` to the issuing IP.

---

### Phase 2: Transfer to Server

```bash
# From local machine
scp -r ./session_store_data/ user@server_ip:/home/coder/Company\ Intelligence/comapny\ scrapers/
```

The session JSON files are pure Python objects — no browser needed on the server.

---

### Phase 3: Automated Scraping (Server-Side, Fully Headless)

**Run the spider:**

```bash
source .venv/bin/activate
scrapy crawl demo -O -
```

**What happens internally:**

```
Scrapy Request
  ↓
[ChallengeMiddleware (585)] → Checks cf-mitigated header, HTML titles
  ↓
[CloudflareSessionMiddleware (590)] ← Reads session JSON
   ├── Applies cf_clearance cookie to request
   ├── Applies exact User-Agent from session
   ├── Applies sticky proxy from session
   └── Sets fingerprint headers (viewport, locale, etc.)
  ↓
Request sent to target site
  ↓
Response returns (no challenge → session reused)
  ↓
Data scraped → item pipeline → output
```

**Result:** The target site sees a legitimate, recurring visitor with valid `cf_clearance`. No challenge is triggered.

---

### Phase 4: Session Refresh (Automated)

**Cron job (weekly, e.g., Sundays at 2 AM):**

```bash
crontab -e
# Add line:
0 2 * * 0 cd /home/coder/Company\ Intelligence/comapny\ scrapers && \
    source .venv/bin/activate && \
    python scripts/export_session.py \
        --domain "example.com" \
        --proxy "http://user:pass@1.2.3.4:8080" \
        --target-url "https://example.com" \
        --output-dir ./session_store_data
```

**Session TTL:** Default 86400 seconds (24 hours). The cron job renews sessions before they expire.

**If headless detection fails** on the server, use the hybrid approach:

- **Export locally only** (recommended)
- **Cron job validates/refreshes** existing sessions
- **No browser needed** during normal scraping runs

---

## 🛠️ Middleware Configuration

**settings.py key settings:**

```python
# Order matters: CloudflareSessionMiddleware runs after ChallengeMiddleware
DOWNLOADER_MIDDLEWARES = {
    "company_scrapers.challenges.ChallengeMiddleware": 585,
    "company_scrapers.middlewares.CloudflareSessionMiddleware": 590,
}

# Max automatic retries on challenge (avoid infinite loops)
CF_MAX_RETRIES = 1

# Session time-to-live (seconds; default 24h)
SESSION_TTL_SECONDS = 86400

# If True, auto-solve on first request if no session exists
AUTO_SOLVE_FIRST_REQUEST = False
```

---

## ✅ Success Checklist

| ✅ Step | Description |
|--------|-------------|
| 1 | Export session locally with real browser + sticky proxy |
| 2 | Transfer `session_store_data/` to server |
| 3 | Verify: `scrapy crawl demo -O -` works without challenges |
| 4 | Set cron job for weekly session renewal |
| 5 | Monitor `challenge/blocked` stats via `scrapy stats` |
| 6 | Rotate proxy / re-export if IP gets flagged by Cloudflare |

---

## 🚨 Warning Signs & Fixes

| Symptom | Likely Cause | Fix |
|---------|-------------|-----|
| `403` on previously working requests | Session TTL expired; `cf_clearance` rotated | Re-run export cron; verify proxy IP matches |
| Challenge detected repeatedly | Proxy IP different from export IP | Export session from same sticky proxy |
| `503` / "Just a moment" page | Too many rapid requests | Increase `DOWNLOAD_DELAY`; check `CF_MAX_RETRIES` |
| Session invalidated quickly | Cloudflare fingerprint detection | Ensure UA, viewport, locale all match exported session |

---

## 💡 Key Success Rules

1. **Same proxy IP** between export and scraping (non-negotiable for `cf_clearance`)
2. **Exact User-Agent** match between export and every request
3. **Solve rarely** — reuse session until TTL expires or challenge occurs
4. **Middleware thin** — only applies/refreshes sessions; spider stays unaware of Cloudflare
5. **Monitor stats** — `challenge/blocked` should stay near 0%

---

## 📞 Need Help?

- **Stuck on export?** Run `python scripts/export_session.py --help`
- **Session not applying?** Check `session_store_data/<domain>.json` exists and domain matches
- **Challenges still occurring?** Verify proxy IP, UA, and fingerprint consistency
- **Cron not running?** Ensure `source .venv/bin/activate` is in the crontab line

This flow transforms Cloudflare from a per-request obstacle into a one-time setup problem, enabling reliable, headless scraping at scale.