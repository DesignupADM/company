# Scrapy settings for company_scrapers project
#
# For simplicity, this file contains only settings considered important or
# commonly used. You can find more settings consulting the documentation:
#
#     https://docs.scrapy.org/en/latest/topics/settings.html
#     https://docs.scrapy.org/en/latest/topics/downloader-middleware.html
#     https://docs.scrapy.org/en/latest/topics/spider-middleware.html

BOT_NAME = "company_scrapers"

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_ENV_FILE = _PROJECT_ROOT / ".env"


def _load_project_env(path: Path) -> None:
    """Load KEY=VALUE pairs from the git-ignored project .env file."""
    if os.environ.get("COMPANY_SCRAPERS_DISABLE_DOTENV"):
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_project_env(_ENV_FILE)

SPIDER_MODULES = ["company_scrapers.spiders"]
NEWSPIDER_MODULE = "company_scrapers.spiders"

ADDONS = {}


# Crawl responsibly by identifying yourself (and your website) on the user-agent
#USER_AGENT = "company_scrapers (+http://www.yourdomain.com)"

# Obey robots.txt rules
ROBOTSTXT_OBEY = True

# Concurrency and throttling settings
#CONCURRENT_REQUESTS = 16
CONCURRENT_REQUESTS_PER_DOMAIN = 2
DOWNLOAD_DELAY = 1.5

# Retry policy (Cloudflare challenges are handled separately by the middleware)
RETRY_TIMES = 2
RETRY_HTTP_CODES = [429, 500, 502, 503, 504]

# Disable cookies (enabled by default)
#COOKIES_ENABLED = False

# Disable Telnet Console (enabled by default)
#TELNETCONSOLE_ENABLED = False

# Override the default request headers:
#DEFAULT_REQUEST_HEADERS = {
#    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
#    "Accept-Language": "en",
#}

# Enable or disable spider middlewares
# See https://docs.scrapy.org/en/latest/topics/spider-middleware.html
#SPIDER_MIDDLEWARES = {
#    "company_scrapers.middlewares.CompanyScrapersSpiderMiddleware": 543,
#}

# Enable or disable downloader middlewares
# See https://docs.scrapy.org/en/latest/topics/downloader-middleware.html
#DOWNLOADER_MIDDLEWARES = {
#    "company_scrapers.middlewares.CompanyScrapersDownloaderMiddleware": 543,
#}

# Enable or disable extensions
# See https://docs.scrapy.org/en/latest/topics/extensions.html
#EXTENSIONS = {
#    "scrapy.extensions.telnet.TelnetConsole": None,
#}

# Configure item pipelines
# See https://docs.scrapy.org/en/latest/topics/item-pipeline.html
#ITEM_PIPELINES = {
#    "company_scrapers.pipelines.CompanyScrapersPipeline": 300,
#}

# Enable and configure the AutoThrottle extension (disabled by default)
# See https://docs.scrapy.org/en/latest/topics/autothrottle.html
#AUTOTHROTTLE_ENABLED = True
# The initial download delay
#AUTOTHROTTLE_START_DELAY = 5
# The maximum download delay to be set in case of high latencies
#AUTOTHROTTLE_MAX_DELAY = 60
# The average number of requests Scrapy should be sending in parallel to
# each remote server
#AUTOTHROTTLE_TARGET_CONCURRENCY = 1.0
# Enable showing throttling stats for every response received:
#AUTOTHROTTLE_DEBUG = False

# Enable and configure HTTP caching (disabled by default)
# See https://docs.scrapy.org/en/latest/topics/downloader-middleware.html#httpcache-middleware-settings
#HTTPCACHE_ENABLED = True
#HTTPCACHE_EXPIRATION_SECS = 0
#HTTPCACHE_DIR = "httpcache"
#HTTPCACHE_IGNORE_HTTP_CODES = []
#HTTPCACHE_STORAGE = "scrapy.extensions.httpcache.FilesystemCacheStorage"

# Set settings whose default value is deprecated to a future-proof value
DOWNLOADER_MIDDLEWARE_RESPONSE_EXCEPTIONS = True
FEED_EXPORT_ENCODING = "utf-8"
FEED_MODE = "create"

# ---------- Extensions ----------
# Session health checks + HAR capture
EXTENSIONS = {
    "company_scrapers.extensions.SessionHealthExtension": 100,
    "company_scrapers.extensions.HarCaptureExtension": 200,
    "company_scrapers.extensions.NetworkHarExtension": 300,
}

# Full browser network HAR (Playwright) — enabled by default for every domain
NETWORK_HAR_ENABLED = True
NETWORK_HAR_DIR = "har_captures"
NETWORK_HAR_HEADLESS = True
NETWORK_HAR_WAIT_MS = 3000
NETWORK_HAR_SCROLL = True
NETWORK_HAR_MAX_CONCURRENCY = 1  # simultaneous Chromium captures
NETWORK_HAR_MAX_PAGES_PER_DOMAIN = 15  # homepage + discovered priority scoped pages
NETWORK_HAR_CLOSE_TIMEOUT = 120  # seconds to wait for captures on shutdown

# Session health check interval (minutes)
SESSION_HEALTH_CHECK_INTERVAL = 30

# Sitemap discovery (robots.txt -> sitemap index -> urlset)
SITEMAP_DISCOVERY_ENABLED = True
SITEMAP_MAX_FILES = 8
SITEMAP_MAX_DEPTH = 2
SITEMAP_AUTO_SCHEDULE_PAGES = False  # Pass B uses prioritized page discovery

# HAR Capture Extension Configuration
# Captures HTML and HAR (HTTP Archive) files for network analysis
HAR_CAPTURE_ENABLED = True  # Enable/disable HAR capture
HAR_CAPTURE_DIR = "har_captures"  # Directory to save capture files
HAR_CAPTURE_ALL = False  # Capture all responses (not just specified status codes)
HAR_CAPTURE_STATUS_CODES = ["200", "403", "429", "503"]  # Status codes to capture
HAR_CAPTURE_ASYNC = True  # Write files off the event loop in a small thread pool
HAR_CAPTURE_SAMPLE_RATE = 1.0  # 0.0-1.0 fraction of eligible responses to capture

# ---------- Cloudflare Session Middleware ----------
# Order matters: CloudflareSessionMiddleware must run after
# any proxy/middleware that sets request.meta["proxy"]
# Note: ChallengeMiddleware is intentionally not registered here — the
# CloudflareSessionMiddleware handles challenge detection itself, and running
# both caused double `challenge/blocked` counting / conflicting retries.
DOWNLOADER_MIDDLEWARES = {
    # Must run before HttpCompressionMiddleware (590) in request order so it
    # sees the decompressed response body during process_response.
    "company_scrapers.middlewares.CloudflareSessionMiddleware": 580,
}

# Maximum automatic retries when a Cloudflare challenge is encountered.
# After this many retries, the request is left failed (spider can handle).
CF_MAX_RETRIES = 1
BLOCK_PROXY_MAX_RETRIES = int(os.environ.get("BLOCK_PROXY_MAX_RETRIES", "8"))
PROXY_BLOCK_COOLDOWN_SECONDS = int(os.environ.get("PROXY_BLOCK_COOLDOWN_SECONDS", "1800"))

# Optional out-of-band session refresh hook, called as hook(domain) in a
# background thread when a challenge invalidates a session. It should either
# return a session dict or write the session file itself (e.g. via the
# Playwright export script / external solver). Dotted path or callable.
# CF_REFRESH_HOOK = "myproject.solvers.refresh_session"

# Circuit breaker: after this many consecutive challenges pause the domain.
CF_DOMAIN_PAUSE_THRESHOLD = 5
CF_DOMAIN_PAUSE_SECONDS = 900  # 15 minutes

# Session store settings.
# SESSION_DIR = None uses the default `session_store_data/` next to the package.
SESSION_DIR = None
# Session store TTL in seconds (24h default).
SESSION_TTL_SECONDS = 86400

# If True, the middleware will attempt a one-time solve/export when no session exists.
# Set to False for production where you manage sessions externally (e.g. pre-exported).
AUTO_SOLVE_FIRST_REQUEST = False

# ---------- Politeness & Resilience ----------
AUTOTHROTTLE_ENABLED = True
AUTOTHROTTLE_START_DELAY = 1
AUTOTHROTTLE_MAX_DELAY = 10

# ---------- Proxy Configuration ----------
# Webshare sticky proxy endpoints (comma-separated in env,
# format: http://user:pass@ip:port). Credentials are NOT hardcoded here.
def _parse_webshare_proxy_lines(text: str) -> list[str]:
    proxies: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "://" in line:
            proxies.append(line)
            continue
        parts = line.split(":")
        if len(parts) >= 4:
            ip, port, username, password = parts[:4]
            proxies.append(f"http://{username}:{password}@{ip}:{port}")
    return proxies


def _url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _read_proxy_cache(path: Path, url: str) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    target_hash = _url_hash(url)
    proxies = None
    entries = data.get("entries")
    if isinstance(entries, dict) and target_hash in entries:
        entry = entries.get(target_hash)
        if isinstance(entry, dict):
            proxies = entry.get("proxies")
    elif data.get("url_hash") == target_hash:
        proxies = data.get("proxies")
    if isinstance(proxies, list) and proxies and all(
        isinstance(proxy, str) and proxy for proxy in proxies
    ):
        return proxies
    return []


def _write_proxy_cache(path: Path, url: str, proxies: list[str]) -> None:
    try:
        entries: dict = {}
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                if isinstance(existing.get("entries"), dict):
                    entries.update(existing["entries"])
                elif existing.get("url_hash") and isinstance(existing.get("proxies"), list):
                    entries[existing["url_hash"]] = {
                        "saved_at": existing.get("saved_at"),
                        "proxies": existing["proxies"],
                    }
        except (OSError, json.JSONDecodeError):
            pass
        entries[_url_hash(url)] = {"saved_at": time.time(), "proxies": proxies}
        path.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError:
        pass


def _webshare_url_for_countries(url: str, country_codes: str) -> str:
    """Rewrite the Webshare download URL's country-code path segment."""
    codes = re.sub(r"[^A-Za-z0-9-]+", "", str(country_codes or "").strip()).upper()
    if not codes or not url:
        return url
    parts = url.split("/")
    try:
        download_index = parts.index("download")
    except ValueError:
        return url
    country_index = download_index + 2
    if country_index >= len(parts):
        return url
    parts[country_index] = codes
    return "/".join(parts)


def _fetch_webshare_proxies(url: str) -> list[str]:
    try:
        import requests

        _response = requests.get(url, timeout=15)
        _response.raise_for_status()
        return _parse_webshare_proxy_lines(_response.text)
    except Exception as exc:  # noqa: BLE001 - never log credentials/URL
        logging.getLogger(__name__).warning(
            "Failed to load Webshare proxy list (%s)", type(exc).__name__
        )
        return []


WEBSHARE_STICKY_PROXIES = [
    p.strip()
    for p in os.environ.get("WEBSHARE_STICKY_PROXIES", "").split(",")
    if p.strip()
]
WEBSHARE_PROXY_LIST_URL = os.environ.get("WEBSHARE_PROXY_LIST_URL", "").strip()
WEBSHARE_PROXY_COUNTRY_CODES = os.environ.get(
    "WEBSHARE_PROXY_COUNTRY_CODES", ""
).strip()
WEBSHARE_PROXY_COUNTRIES = [
    code.strip().upper()
    for code in re.split(r"[,\s]+", os.environ.get("WEBSHARE_PROXY_COUNTRIES", ""))
    if re.fullmatch(r"[A-Za-z]{2}", code.strip())
]
WEBSHARE_PROXY_COUNTRY_USED = ""
WEBSHARE_PROXY_CACHE = _PROJECT_ROOT / ".webshare_proxies.json"


def _parse_domain_country_map(value: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for token in re.split(r"[,\s]+", str(value or "").strip()):
        if ":" not in token:
            continue
        domain, country = token.split(":", 1)
        domain = domain.strip().lower().strip(".")
        country = country.strip().upper()
        if domain and re.fullmatch(r"[A-Z]{2}", country):
            mapping[domain] = country
    return mapping


WEBSHARE_DOMAIN_COUNTRY_MAP = _parse_domain_country_map(
    os.environ.get("WEBSHARE_DOMAIN_COUNTRY_MAP", "")
)
WEBSHARE_COUNTRY_PROXIES: dict[str, list[str]] = {}
WEBSHARE_RESIDENTIAL_PROXY_LIST_URL = os.environ.get(
    "WEBSHARE_RESIDENTIAL_PROXY_LIST_URL", ""
).strip()
WEBSHARE_RESIDENTIAL_PROXIES: list[str] = []

if not WEBSHARE_STICKY_PROXIES and WEBSHARE_PROXY_LIST_URL:
    _requested_url = _webshare_url_for_countries(
        WEBSHARE_PROXY_LIST_URL, WEBSHARE_PROXY_COUNTRY_CODES
    )
    _country_filtered = _requested_url != WEBSHARE_PROXY_LIST_URL
    if _country_filtered:
        WEBSHARE_STICKY_PROXIES = _read_proxy_cache(
            WEBSHARE_PROXY_CACHE, _requested_url
        )
        if not WEBSHARE_STICKY_PROXIES:
            WEBSHARE_STICKY_PROXIES = _fetch_webshare_proxies(_requested_url)
            if WEBSHARE_STICKY_PROXIES:
                WEBSHARE_PROXY_COUNTRY_USED = WEBSHARE_PROXY_COUNTRY_CODES.upper()
                _write_proxy_cache(
                    WEBSHARE_PROXY_CACHE,
                    _requested_url,
                    WEBSHARE_STICKY_PROXIES,
                )
        if not WEBSHARE_STICKY_PROXIES:
            logging.getLogger(__name__).warning(
                "Webshare proxy list returned no proxies for country filter %s; retrying all countries",
                WEBSHARE_PROXY_COUNTRY_CODES,
            )
    if not WEBSHARE_STICKY_PROXIES:
        WEBSHARE_STICKY_PROXIES = _read_proxy_cache(
            WEBSHARE_PROXY_CACHE, WEBSHARE_PROXY_LIST_URL
        )
    if not WEBSHARE_STICKY_PROXIES:
        WEBSHARE_STICKY_PROXIES = _fetch_webshare_proxies(WEBSHARE_PROXY_LIST_URL)
        if WEBSHARE_STICKY_PROXIES:
            _write_proxy_cache(
                WEBSHARE_PROXY_CACHE,
                WEBSHARE_PROXY_LIST_URL,
                WEBSHARE_STICKY_PROXIES,
            )
    if not WEBSHARE_STICKY_PROXIES:
        logging.getLogger(__name__).warning(
            "Webshare proxy list response contained no proxies"
        )

if WEBSHARE_PROXY_LIST_URL and WEBSHARE_PROXY_COUNTRIES:
    for _country in WEBSHARE_PROXY_COUNTRIES:
        _country_url = _webshare_url_for_countries(WEBSHARE_PROXY_LIST_URL, _country)
        if _country_url == WEBSHARE_PROXY_LIST_URL:
            continue
        _country_proxies = _read_proxy_cache(WEBSHARE_PROXY_CACHE, _country_url)
        if not _country_proxies:
            _country_proxies = _fetch_webshare_proxies(_country_url)
            if _country_proxies:
                _write_proxy_cache(WEBSHARE_PROXY_CACHE, _country_url, _country_proxies)
        if _country_proxies:
            WEBSHARE_COUNTRY_PROXIES[_country] = _country_proxies
        else:
            logging.getLogger(__name__).warning(
                "Webshare proxy list returned no proxies for country %s", _country
            )

if WEBSHARE_RESIDENTIAL_PROXY_LIST_URL:
    WEBSHARE_RESIDENTIAL_PROXIES = _read_proxy_cache(
        WEBSHARE_PROXY_CACHE, WEBSHARE_RESIDENTIAL_PROXY_LIST_URL
    )
    if not WEBSHARE_RESIDENTIAL_PROXIES:
        WEBSHARE_RESIDENTIAL_PROXIES = _fetch_webshare_proxies(
            WEBSHARE_RESIDENTIAL_PROXY_LIST_URL
        )
        if WEBSHARE_RESIDENTIAL_PROXIES:
            _write_proxy_cache(
                WEBSHARE_PROXY_CACHE,
                WEBSHARE_RESIDENTIAL_PROXY_LIST_URL,
                WEBSHARE_RESIDENTIAL_PROXIES,
            )
    if not WEBSHARE_RESIDENTIAL_PROXIES:
        logging.getLogger(__name__).warning(
            "Webshare residential proxy list response contained no proxies"
        )

# Optional: automatically download the proxy list from the Webshare API.
WEB_SHARE_API_PLAN_ID = os.environ.get("WEB_SHARE_API_PLAN_ID", "15287159")
# WEB_SHARE_API_USERNAME = "direct"

# ---------- Browserless browser fallback (BAP) ----------
# When a Cloudflare challenge survives retries and a token is configured,
# open the page in a Browserless-hosted browser (BAP), solve the challenge,
# and return its HTML to the Scrapy spider. Uses Browserless's own IP (no
# Webshare proxy), since free/limited plans reject externalProxyServer.
BROWSERLESS_TOKEN = os.environ.get("BROWSERLESS_TOKEN", "")
BROWSERLESS_ENDPOINT = os.environ.get(
    "BROWSERLESS_ENDPOINT", "wss://production-sfo.browserless.io/chromium/bql"
)
BROWSERLESS_BROWSER_FALLBACK_ENABLED = bool(BROWSERLESS_TOKEN)
BROWSERLESS_FETCH_TIMEOUT_MS = int(os.environ.get("BROWSERLESS_FETCH_TIMEOUT_MS", "180000"))
BROWSERLESS_SOLVE_TYPE = "cloudflare"
BROWSERLESS_SOLVE_TIMEOUT_MS = int(os.environ.get("BROWSERLESS_SOLVE_TIMEOUT_MS", "90000"))
BROWSERLESS_WAIT_TIMEOUT = int(os.environ.get("BROWSERLESS_WAIT_TIMEOUT", "60"))

# Pydoll stealth browser fallback (used after Browserless also fails).
PYDOLL_FALLBACK_ENABLED = os.environ.get("PYDOLL_FALLBACK_ENABLED", "1").strip().lower() not in {
    "0", "false", "no", "off",
}
PYDOLL_TIMEOUT_SECONDS = int(os.environ.get("PYDOLL_TIMEOUT_SECONDS", "60"))
PYDOLL_WAIT_SECONDS = float(os.environ.get("PYDOLL_WAIT_SECONDS", "2"))
PYDOLL_MAX_PROXIES = int(os.environ.get("PYDOLL_MAX_PROXIES", "3"))
PYDOLL_HEADLESS = os.environ.get("PYDOLL_HEADLESS", "0").strip().lower() in {
    "1", "true", "yes",
}

# ---------- Fingerprint / Fingerprint consistency ----------
# These values override session values if set, useful for testing or fixed-identity runs.
# FIXED_USER_AGENT = ""                    # If set, every request gets this UA
# FIXED_VIEWPORT = {"width": 1920, "height": 1080}  # If set, viewport fingerprint

# Inspect decompressed responses before RetryMiddleware handles HTTP errors.