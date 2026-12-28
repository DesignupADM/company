# Define here the models for your spider middleware
#
# See documentation in:
# https://docs.scrapy.org/en/latest/topics/spider-middleware.html

from scrapy import signals

# useful for handling different item types with a single interface
from itemadapter import ItemAdapter


class CompanyScrapersSpiderMiddleware:
    # Not all methods need to be defined. If a method is not defined,
    # scrapy acts as if the spider middleware does not modify the
    # passed objects.

    @classmethod
    def from_crawler(cls, crawler):
        # This method is used by Scrapy to create your spiders.
        s = cls()
        crawler.signals.connect(s.spider_opened, signal=signals.spider_opened)
        return s

    def process_spider_input(self, response, spider):
        # Called for each response that goes through the spider
        # middleware and into the spider.
        # Should return None or raise an exception.
        return None

    def process_spider_output(self, response, result, spider):
        # Called with the results returned from the Spider, after
        # it has processed the response.
        # Must return an iterable of Request, or item objects.
        for i in result:
            yield i

    def process_spider_exception(self, response, exception, spider):
        # Called when a spider or process_spider_input() method
        # (from other spider middleware) raises an exception.
        # Should return either None or an iterable of Request or item objects.
        pass

    async def process_start(self, start):
        # Called with an async iterator over the spider start() method or the
        # matching method of an earlier spider middleware.
        async for item_or_request in start:
            yield item_or_request

    def spider_opened(self, spider):
        spider.logger.info("Spider opened: %s" % spider.name)


class CompanyScrapersDownloaderMiddleware:
    # Not all methods need to be defined. If a method is not defined,
    # scrapy acts as if the downloader middleware does not modify the
    # passed objects.

    @classmethod
    def from_crawler(cls, crawler):
        # This method is used by Scrapy to create your spiders.
        s = cls()
        crawler.signals.connect(s.spider_opened, signal=signals.spider_opened)
        return s

    def process_request(self, request, spider):
        # Called for each request that goes through the downloader
        # middleware.
        # Must either:
        # - return None: continue processing this request
        # - or return a Response object
        # - or return a Request object
        # - or raise IgnoreRequest: process_exception() methods of
        #   installed downloader middleware will be called
        return None

    def process_response(self, request, response, spider):
        # Called with the response returned from the downloader.
        # Must either;
        # - return a Response object
        # - return a Request object
        # - or raise IgnoreRequest
        return response

    def process_exception(self, request, exception, spider):
        # Called when a download handler or a process_request()
        # (from other downloader middleware) raises an exception.
        # Must either:
        # - return None: continue processing this exception
        # - return a Response object: stops process_exception() chain
        # - return a Request object: stops process_exception() chain
        pass

    def spider_opened(self, spider):
        spider.logger.info("Spider opened: %s" % spider.name)


# ---------- Cloudflare Session Middleware ----------

import hashlib
import logging
import os
import re
import urllib.parse
from typing import Dict, List, Optional

from scrapy.exceptions import IgnoreRequest
from scrapy.http import HtmlResponse

from .browserless import browser_fetch
from twisted.internet.threads import deferToThread

from .pydoll_fallback import check_pydoll_browser, pydoll_fetch
from .challenges import (
    ChallengeDetected,
    is_age_verification_response,
    is_challenge_response,
    is_cloudflare_block_response,
    is_geo_block_response,
)
from .session_store import SessionManager, get_session_manager, normalize_domain


logger = logging.getLogger(__name__)


def _parse_proxy(url: str) -> dict:
    """Return {"http": url, "https": url} or raise ValueError."""
    if not url:
        raise ValueError("Empty proxy URL")
    u = urllib.parse.urlparse(url)
    if not u.scheme or not u.hostname:
        raise ValueError(f"Invalid proxy URL: {url}")
    return {"http": url, "https": url}


def _mask_proxy(url: str) -> str:
    """Return a log-safe version of a proxy URL (credentials masked)."""
    if not url:
        return ""
    try:
        u = urllib.parse.urlsplit(url)
        if u.username or u.password:
            host = u.hostname or ""
            port = f":{u.port}" if u.port else ""
            return f"{u.scheme}://***:***@{host}{port}"
    except Exception:
        pass
    return url


def _retry_request_without_stale_cookies(request, meta: dict):
    """Build a retry request with any stale cf_clearance cookie removed."""
    cookies = dict(getattr(request, "cookies", {}) or {})
    for key in list(cookies):
        if key.lower() == "cf_clearance":
            cookies.pop(key, None)
    return request.replace(dont_filter=True, cookies=cookies, meta=meta)


def _is_challenge_response(response) -> bool:
    """Backwards-compatible wrapper for the shared challenge detector."""
    return is_challenge_response(response)


def _is_age_verification_response(response) -> bool:
    """Backwards-compatible wrapper for the shared age-gate detector."""
    return is_age_verification_response(response)


class CloudflareSessionMiddleware:
    """Scrapy downloader middleware that maintains sticky sessions for Cloudflare-protected domains.

    Flow:
    1. process_request  ->  check circuit breaker pause; load session for the
                         domain (if any), apply cookies / UA / proxy; sticky
                         proxy is applied even when no session exists.
    2. process_response ->  age gate -> raise IgnoreRequest (skip page)
                          ->  Cloudflare challenge -> invalidate session,
                              mark challenge, retry once, then pause domain
    3. Session stored persistently (JSON files, swappable for Redis)
    """

    def __init__(
        self,
        stats,
        session_manager: SessionManager,
        max_cf_retries: int = 1,
        max_block_retries: int = 8,
        proxy_block_cooldown_seconds: int = 1800,
        pause_threshold: int = 5,
        pause_seconds: int = 900,
        browserless_enabled: bool = True,
        browserless_token: str = "",
        browserless_endpoint: str = "wss://production-sfo.browserless.io/chromium/bql",
        browserless_fetch_timeout_ms: int = 180000,
        browserless_solve_type: str = "cloudflare",
        browserless_solve_timeout_ms: int = 90000,
        browserless_wait_timeout: int = 60,
        pydoll_enabled: bool = True,
        pydoll_timeout_seconds: int = 60,
        pydoll_wait_seconds: float = 2.0,
        pydoll_max_proxies: int = 3,
        network_har_enabled: bool = True,
        network_har_dir: str = "har_captures",
        network_har_wait_ms: int = 3000,
    ):
        self.stats = stats
        self.session_manager = session_manager
        self.max_cf_retries = max_cf_retries
        self.max_block_retries = max_block_retries
        self.proxy_block_cooldown_seconds = proxy_block_cooldown_seconds
        self.pause_threshold = pause_threshold
        self.pause_seconds = pause_seconds
        self.browserless_token = browserless_token or ""
        self.browserless_enabled = bool(browserless_enabled and self.browserless_token)
        self.browserless_endpoint = browserless_endpoint
        self.browserless_fetch_timeout_ms = browserless_fetch_timeout_ms
        self.browserless_solve_type = browserless_solve_type
        self.browserless_solve_timeout_ms = browserless_solve_timeout_ms
        self.browserless_wait_timeout = browserless_wait_timeout
        self.pydoll_headless = None
        self.pydoll_enabled = bool(pydoll_enabled)
        self.pydoll_timeout_seconds = pydoll_timeout_seconds
        self.pydoll_wait_seconds = pydoll_wait_seconds
        self.pydoll_max_proxies = max(1, int(pydoll_max_proxies))
        self._pydoll_domains: set = set()
        self.network_har_enabled = network_har_enabled
        self.network_har_dir = network_har_dir
        self.network_har_wait_ms = network_har_wait_ms
        self._available_proxies: List[str] = []
        self._residential_proxies: List[str] = []
        self._residential_domains: set = set()
        self._country_proxies: Dict[str, List[str]] = {}
        self._domain_country_map: Dict[str, str] = {}

    @staticmethod
    def _country_for_host(host: str, mapping: Dict[str, str]) -> Optional[str]:
        clean = (host or "").strip().lower().rstrip(".")
        if not clean:
            return None
        for domain in sorted(mapping, key=len, reverse=True):
            if clean == domain or clean.endswith("." + domain):
                return mapping[domain]
        if clean.endswith(".co.uk") or clean.endswith(".uk"):
            return "GB"
        suffix_map = {
            ".de": "DE",
            ".fr": "FR",
            ".ca": "CA",
            ".es": "ES",
            ".us": "US",
        }
        for suffix, country in suffix_map.items():
            if clean.endswith(suffix):
                return country
        return None

    def _proxies_for_host(self, host: str) -> List[str]:
        country = self._country_for_host(host, self._domain_country_map)
        if country:
            pool = self._country_proxies.get(country)
            if pool:
                return pool
        return [p for p in self._available_proxies if p]

    def _proxy_tier_for_request(self, request, host: str) -> str:
        tier = request.meta.get("proxy_tier")
        if tier in {"shared", "residential"}:
            return tier
        return "residential" if host in self._residential_domains else "shared"

    def _proxies_for_tier(self, host: str, tier: str) -> List[str]:
        if tier == "residential":
            return [p for p in self._residential_proxies if p]
        shared = [p for p in self._proxies_for_host(host) if p]
        if not shared:
            shared = [p for p in self._available_proxies if p]
        if not shared:
            shared = [
                p for p in (getattr(self.session_manager, "_available_proxies", []) or [])
                if p
            ]
        return shared

    @classmethod
    def from_crawler(cls, crawler):
        """Instantiate from Scrapy crawler, reading settings."""
        session_manager = get_session_manager(crawler)
        try:
            available_proxies = crawler.settings.getlist("WEBSHARE_STICKY_PROXIES")
        except AttributeError:
            available_proxies = crawler.settings.get("WEBSHARE_STICKY_PROXIES", []) or []
        token = crawler.settings.get("BROWSERLESS_TOKEN", "") or ""

        instance = cls(
            stats=crawler.stats,
            session_manager=session_manager,
            max_cf_retries=crawler.settings.getint("CF_MAX_RETRIES", default=1),
            max_block_retries=crawler.settings.getint("BLOCK_PROXY_MAX_RETRIES", default=8),
            proxy_block_cooldown_seconds=crawler.settings.getint(
                "PROXY_BLOCK_COOLDOWN_SECONDS", default=1800
            ),
            pause_threshold=crawler.settings.getint("CF_DOMAIN_PAUSE_THRESHOLD", default=5),
            pause_seconds=crawler.settings.getint("CF_DOMAIN_PAUSE_SECONDS", default=900),
            browserless_enabled=crawler.settings.getbool("BROWSERLESS_BROWSER_FALLBACK_ENABLED", bool(token)),
            browserless_token=token,
            browserless_endpoint=crawler.settings.get(
                "BROWSERLESS_ENDPOINT", "wss://production-sfo.browserless.io/chromium/bql"
            ),
            browserless_fetch_timeout_ms=crawler.settings.getint("BROWSERLESS_FETCH_TIMEOUT_MS", default=180000),
            browserless_solve_type=crawler.settings.get("BROWSERLESS_SOLVE_TYPE", "cloudflare"),
            browserless_solve_timeout_ms=crawler.settings.getint("BROWSERLESS_SOLVE_TIMEOUT_MS", default=90000),
            browserless_wait_timeout=crawler.settings.getint("BROWSERLESS_WAIT_TIMEOUT", default=60),
            pydoll_enabled=crawler.settings.getbool("PYDOLL_FALLBACK_ENABLED", default=True),
            pydoll_timeout_seconds=crawler.settings.getint("PYDOLL_TIMEOUT_SECONDS", default=60),
            pydoll_wait_seconds=float(crawler.settings.get("PYDOLL_WAIT_SECONDS", 2.0)),
            pydoll_max_proxies=crawler.settings.getint("PYDOLL_MAX_PROXIES", default=3),
            network_har_enabled=crawler.settings.getbool("NETWORK_HAR_ENABLED", default=True),
            network_har_dir=crawler.settings.get("NETWORK_HAR_DIR", default="har_captures"),
            network_har_wait_ms=crawler.settings.getint("NETWORK_HAR_WAIT_MS", default=3000),
        )
        instance._available_proxies = [p for p in (available_proxies or []) if p]
        try:
            residential_proxies = crawler.settings.getlist("WEBSHARE_RESIDENTIAL_PROXIES")
        except AttributeError:
            residential_proxies = crawler.settings.get("WEBSHARE_RESIDENTIAL_PROXIES", []) or []
        instance._residential_proxies = [p for p in (residential_proxies or []) if p]
        try:
            country_pools = crawler.settings.get("WEBSHARE_COUNTRY_PROXIES", {}) or {}
        except AttributeError:
            country_pools = {}
        if isinstance(country_pools, dict):
            instance._country_proxies = {
                str(country).upper(): [p for p in (proxies or []) if p]
                for country, proxies in country_pools.items()
                if isinstance(proxies, list) and proxies
            }
        try:
            domain_map = crawler.settings.get("WEBSHARE_DOMAIN_COUNTRY_MAP", {}) or {}
        except AttributeError:
            domain_map = {}
        if isinstance(domain_map, dict):
            instance._domain_country_map = {
                str(domain).lower().strip("."): str(country).upper()
                for domain, country in domain_map.items()
                if domain and country
            }
        instance.pydoll_headless = crawler.settings.getbool("PYDOLL_HEADLESS", default=False)
        if instance.pydoll_enabled:
            crawler.signals.connect(instance._check_pydoll, signal=signals.spider_opened)
        return instance

    def _check_pydoll(self, spider):
        return deferToThread(self._probe_pydoll)

    def _probe_pydoll(self):
        try:
            check_pydoll_browser(self.pydoll_headless)
        except Exception as exc:
            self.pydoll_enabled = False
            logger.warning("Pydoll disabled for this crawl: %s", exc)
        self.stats.set_value("pydoll/browser_ready", self.pydoll_enabled)

    def _after_challenge(self, host: str) -> None:
        """Update circuit-breaker state after a challenge was recorded."""
        if self.session_manager.should_pause_domain(host, threshold=self.pause_threshold):
            self.session_manager.pause_domain(host, self.pause_seconds)
            self.stats.inc_value("cf/domain_paused")

    def process_request(self, request):
        """Apply session identity and sticky proxy to the request."""

        host = urllib.parse.urlsplit(request.url).hostname or ""
        if not host:
            return None

        # Circuit breaker: skip requests to temporarily paused domains.
        if self.session_manager.is_paused(host):
            self.stats.inc_value("cf/domain_paused_skip")
            logger.info("Domain %s is paused; ignoring request %s", host, request.url)
            raise IgnoreRequest(f"Domain {host} is temporarily paused")

        request_path = urllib.parse.urlsplit(request.url).path.lower()
        if (
            self.pydoll_enabled
            and host in self._pydoll_domains
            and not request_path.endswith(("/robots.txt", "/sitemap.xml"))
        ):
            pydoll_response = self._pydoll_fallback(request, host)
            if pydoll_response is not None:
                return pydoll_response

        session = self.session_manager.get_valid(host)
        if session:
            # Apply cookie identity
            cookies = session.get("cookies", {}) or {}
            if cookies:
                request.cookies.update(cookies)

            # Apply exact User-Agent from session creation
            ua = session.get("user_agent")
            if ua:
                request.headers["User-Agent"] = ua

            fingerprint = session.get("fingerprint", {}) or {}
            if fingerprint:
                self.stats.set_value("fingerprint/domain", host)
                self.stats.set_value("fingerprint/cookies", len(cookies))
                self.stats.set_value("fingerprint/ua", ua)
        else:
            ua = None
            logger.debug("No stored session for %s, applying proxy/default identity only", host)

        # Apply sticky proxy even when no session exists (avoids leaking the
        # origin IP on a domain's first request). Use country-matched pool
        # when available.
        tier = self._proxy_tier_for_request(request, host)
        host_pool = self._proxies_for_tier(host, tier)
        if tier == "residential" and not host_pool:
            tier = "shared"
            host_pool = self._proxies_for_tier(host, tier)
        proxy = self.session_manager.get_sticky_proxy(
            host, available_proxies=host_pool or self._available_proxies or None
        )
        if proxy:
            try:
                proxy_dict = _parse_proxy(proxy)
                request.meta["proxy"] = proxy_dict["http"]
            except ValueError as e:
                # Avoid logging credentials from the URL in the error message.
                logger.warning("Invalid proxy in session for %s: %s", host, e)
        elif not session:
            logger.warning("No proxy available for %s; request may use direct IP", host)

        # Use a browser-like identity when no solved session supplies one;
        # the default Scrapy UA is frequently challenged by Cloudflare even
        # when the same IP works with normal browser headers.
        current_ua = request.headers.get(b"User-Agent", b"").decode("latin1")
        if not current_ua or "scrapy" in current_ua.casefold():
            request.headers["User-Agent"] = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        request.headers.setdefault(
            "Accept",
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8",
        )
        request.headers.setdefault("Accept-Language", "en-GB,en;q=0.9")
        logger.debug(
            "Applied session for %s: UA=%s, proxy=%s",
            host,
            ua[:30] if ua else "None",
            _mask_proxy(proxy) if proxy else "None",
        )
        return None

    def _browserless_fallback(self, request, host: str):
        """Fetch challenge-protected page via a Browserless-hosted browser (BAP).

        Uses Browserless's own IP (no Webshare proxy) and solves the challenge
        inside the Browserless browser, then returns HTML to the Scrapy flow.
        """
        if not self.browserless_enabled:
            return None
        try:
            har_path = html_path = None
            request_path = urllib.parse.urlsplit(request.url).path.lower()
            if request_path.endswith(("/robots.txt", "/sitemap.xml")):
                # Auxiliary files must not overwrite/substitute the domain's
                # full rendered network HAR capture.
                self.network_har_enabled = self.network_har_enabled
                har_path = html_path = None
            elif self.network_har_enabled:
                key = normalize_domain(host)
                har_path = os.path.join(self.network_har_dir, f"network_{key}.har")
                html_path = os.path.join(self.network_har_dir, f"network_{key}.html")

            result = browser_fetch(
                request.url,
                token=self.browserless_token,
                endpoint=self.browserless_endpoint,
                fetch_timeout_ms=self.browserless_fetch_timeout_ms,
                solve_type=self.browserless_solve_type,
                solve_timeout_ms=self.browserless_solve_timeout_ms,
                wait_timeout=self.browserless_wait_timeout,
                har_path=har_path,
                html_path=html_path,
                har_wait_ms=self.network_har_wait_ms,
            )
            html = result.get("html") or ""
            if not html:
                logger.warning("Browserless browser fetch returned empty HTML for %s", host)
                self.stats.inc_value("browserless/browser_fetch_empty")
                return None
            self.stats.inc_value("browserless/browser_fetch")
            if result.get("network_har"):
                self.stats.inc_value("network_har/captured")
                request.meta["network_har"] = result["network_har"]
            request.meta["browserless_fallback"] = True
            logger.info(
                "Browserless browser fetch succeeded for %s (title=%r, full_har=%s)",
                host, result.get("title"), bool(result.get("network_har")),
            )
            return HtmlResponse(
                url=request.url,
                body=html.encode("utf-8", errors="ignore"),
                encoding="utf-8",
                status=200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                request=request,
            )
        except Exception as e:
            logger.warning("Browserless browser fetch failed for %s: %s", host, e)
            self.stats.inc_value("browserless/browser_fetch_error")
            return None

    def _network_capture_key(self, host: str, request) -> str:
        key = normalize_domain(host)
        meta = request.meta if request is not None else {}
        scope = str(meta.get("page_scope") or "home").strip() or "home"
        category = str(meta.get("page_category") or "").strip()
        subkind = str(meta.get("subkind") or "").strip()
        if scope == "home" and not category:
            return key
        parsed = urllib.parse.urlsplit(request.url)
        path = parsed.path.strip("/")
        path_slug = re.sub(r"[^A-Za-z0-9]+", "_", path).strip("_")[:60] or "root"
        label_source = subkind or category or scope
        label = re.sub(r"[^A-Za-z0-9]+", "_", label_source).strip("_") or "page"
        digest = hashlib.sha1(request.url.encode("utf-8")).hexdigest()[:8]
        return f"{key}__{label}_{path_slug}_{digest}"

    def _pydoll_fallback(self, request, host: str):
        """Final stealth-browser fallback using local Chrome through Pydoll."""
        if not self.pydoll_enabled:
            return None
        residential = self._proxies_for_tier(host, "residential")
        shared = self._proxies_for_tier(host, "shared")
        candidates: List[str] = []
        for pool in (residential, shared):
            for proxy in pool:
                if proxy and proxy not in candidates:
                    candidates.append(proxy)
        if not candidates:
            return None
        current = self.session_manager.current_proxy(host)
        if current in candidates:
            candidates = [current] + [p for p in candidates if p != current]
        healthy = [p for p in candidates if not self.session_manager.is_proxy_blocked(p)]
        ordered = healthy or candidates
        request_path = urllib.parse.urlsplit(request.url).path.lower()
        har_path = html_path = None
        if self.network_har_enabled and not request_path.endswith(("/robots.txt", "/sitemap.xml")):
            capture_key = self._network_capture_key(host, request)
            har_path = os.path.join(self.network_har_dir, f"network_{capture_key}.har")
            html_path = os.path.join(self.network_har_dir, f"network_{capture_key}.html")
        for proxy in ordered[: self.pydoll_max_proxies]:
            proxy_host = urllib.parse.urlsplit(proxy).hostname or "proxy"
            try:
                result = pydoll_fetch(
                    request.url,
                    proxy=proxy,
                    headless=self.pydoll_headless,
                    session=self.session_manager.get_valid(host),
                    timeout_seconds=self.pydoll_timeout_seconds,
                    wait_seconds=self.pydoll_wait_seconds,
                    har_path=har_path,
                    html_path=html_path,
                )
            except Exception as exc:  # noqa: BLE001
                self.stats.inc_value("pydoll/fallback_error")
                logger.warning(
                    "Pydoll fallback failed for %s via %s (%s)",
                    host, proxy_host, type(exc).__name__,
                )
                self.session_manager.mark_proxy_blocked(
                    proxy, cooldown_seconds=self.proxy_block_cooldown_seconds
                )
                continue
            if result.get("blocked"):
                self.stats.inc_value("pydoll/blocked")
                logger.warning(
                    "Pydoll still hit a block page for %s via %s (title=%r, reason=%s)",
                    host, proxy_host, result.get("title"), result.get("block_reason"),
                )
                if result.get("block_reason") == "cloudflare_block":
                    self.session_manager.mark_proxy_blocked(
                        proxy, cooldown_seconds=self.proxy_block_cooldown_seconds
                    )
                continue
            html = result.get("html") or ""
            if not html:
                continue
            self.stats.inc_value("pydoll/fallback")
            self._pydoll_domains.add(host)
            request.meta["pydoll_fallback"] = True
            if result.get("network_har"):
                self.stats.inc_value("network_har/captured")
                request.meta["network_har"] = result["network_har"]
            logger.info(
                "Pydoll fallback succeeded for %s via %s (title=%r, elapsed=%ss, har_entries=%s)",
                host, proxy_host, result.get("title"), result.get("elapsed_seconds"),
                (result.get("network_har") or {}).get("entries"),
            )
            return HtmlResponse(
                url=request.url,
                body=html.encode("utf-8", errors="ignore"),
                encoding="utf-8",
                status=200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                request=request,
            )
        return None

    def _mark_current_and_rotate(self, request, host: str, pool: List[str]):
        current_proxy = (
            self.session_manager.current_proxy(host) or request.meta.get("proxy")
        )
        self.session_manager.mark_proxy_blocked(
            current_proxy, cooldown_seconds=self.proxy_block_cooldown_seconds
        )
        new_proxy = self.session_manager.rotate_proxy(host, available_proxies=pool)
        if new_proxy:
            self.session_manager.invalidate(host)
        return new_proxy

    def _handle_geo_block(self, request, response, host: str):
        """Retry a geo-blocked request via shared proxies, then residential."""
        tier = self._proxy_tier_for_request(request, host)
        shared_pool = self._proxies_for_tier(host, "shared")
        residential_pool = self._proxies_for_tier(host, "residential")

        if tier == "shared":
            retries = int(request.meta.get("geo_proxy_retries", 0))
            max_shared = min(max(0, self.max_block_retries), max(0, len(shared_pool) - 1))
            if shared_pool and len(shared_pool) > 1 and retries < max_shared:
                new_proxy = self._mark_current_and_rotate(request, host, shared_pool)
                if new_proxy:
                    new_retries = retries + 1
                    self.stats.inc_value("geo_block/retry")
                    logger.warning(
                        "Country/geo block detected on %s (HTTP %s); rotating shared proxy "
                        "(attempt %s/%s)",
                        host,
                        response.status,
                        new_retries,
                        max_shared,
                    )
                    return _retry_request_without_stale_cookies(
                        request,
                        {
                            **request.meta,
                            "geo_proxy_retries": new_retries,
                            "proxy_tier": "shared",
                        },
                    )
            if residential_pool:
                new_proxy = self._mark_current_and_rotate(request, host, residential_pool)
                if new_proxy:
                    self._residential_domains.add(host)
                    self.stats.inc_value("geo_block/residential_retry")
                    logger.warning(
                        "Country/geo block detected on %s (HTTP %s); retrying with residential proxy",
                        host,
                        response.status,
                    )
                    return _retry_request_without_stale_cookies(
                        request,
                        {
                            **request.meta,
                            "proxy_tier": "residential",
                            "residential_proxy_retries": 0,
                        },
                    )
        else:
            retries = int(request.meta.get("residential_proxy_retries", 0))
            max_res = min(max(0, self.max_block_retries), max(0, len(residential_pool) - 1))
            if residential_pool and len(residential_pool) > 1 and retries < max_res:
                new_proxy = self._mark_current_and_rotate(request, host, residential_pool)
                if new_proxy:
                    self.stats.inc_value("geo_block/residential_retry")
                    logger.warning(
                        "Country/geo block detected on %s (HTTP %s); rotating residential proxy "
                        "(attempt %s/%s)",
                        host,
                        response.status,
                        retries + 1,
                        max_res,
                    )
                    return _retry_request_without_stale_cookies(
                        request,
                        {
                            **request.meta,
                            "proxy_tier": "residential",
                            "residential_proxy_retries": retries + 1,
                        },
                    )

        self.session_manager.mark_proxy_blocked(
            self.session_manager.current_proxy(host) or request.meta.get("proxy"),
            cooldown_seconds=self.proxy_block_cooldown_seconds,
        )
        self.stats.inc_value("geo_block/blocked")
        self.session_manager.invalidate(host)
        logger.warning(
            "Country/geo block detected on %s (HTTP %s); no more proxies to try, trying Browserless",
            host,
            response.status,
        )
        fallback = self._browserless_fallback(request, host)
        if fallback is not None:
            return fallback
        fallback = self._pydoll_fallback(request, host)
        if fallback is not None:
            return fallback
        return response

    def _handle_cloudflare_block(self, request, response, host: str):
        """Rotate shared proxies, then residential, then Browserless fallback."""
        tier = self._proxy_tier_for_request(request, host)
        shared_pool = self._proxies_for_tier(host, "shared")
        residential_pool = self._proxies_for_tier(host, "residential")

        if tier == "shared":
            retries = int(request.meta.get("cf_block_proxy_retries", 0))
            max_shared = min(max(0, self.max_block_retries), max(0, len(shared_pool) - 1))
            if shared_pool and len(shared_pool) > 1 and retries < max_shared:
                new_proxy = self._mark_current_and_rotate(request, host, shared_pool)
                if new_proxy:
                    new_retries = retries + 1
                    self.stats.inc_value("cloudflare_block/retry")
                    logger.warning(
                        "Cloudflare WAF block page detected on %s (HTTP %s); rotating shared proxy "
                        "(attempt %s/%s)",
                        host,
                        response.status,
                        new_retries,
                        max_shared,
                    )
                    return _retry_request_without_stale_cookies(
                        request,
                        {
                            **request.meta,
                            "cf_block_proxy_retries": new_retries,
                            "proxy_tier": "shared",
                        },
                    )
            if residential_pool:
                new_proxy = self._mark_current_and_rotate(request, host, residential_pool)
                if new_proxy:
                    self._residential_domains.add(host)
                    self.stats.inc_value("cloudflare_block/residential_retry")
                    logger.warning(
                        "Cloudflare WAF block page detected on %s (HTTP %s); retrying with residential proxy",
                        host,
                        response.status,
                    )
                    return _retry_request_without_stale_cookies(
                        request,
                        {
                            **request.meta,
                            "proxy_tier": "residential",
                            "residential_proxy_retries": 0,
                        },
                    )
        else:
            retries = int(request.meta.get("residential_proxy_retries", 0))
            max_res = min(max(0, self.max_block_retries), max(0, len(residential_pool) - 1))
            if residential_pool and len(residential_pool) > 1 and retries < max_res:
                new_proxy = self._mark_current_and_rotate(request, host, residential_pool)
                if new_proxy:
                    self.stats.inc_value("cloudflare_block/residential_retry")
                    logger.warning(
                        "Cloudflare WAF block page detected on %s (HTTP %s); rotating residential proxy "
                        "(attempt %s/%s)",
                        host,
                        response.status,
                        retries + 1,
                        max_res,
                    )
                    return _retry_request_without_stale_cookies(
                        request,
                        {
                            **request.meta,
                            "proxy_tier": "residential",
                            "residential_proxy_retries": retries + 1,
                        },
                    )

        self.session_manager.mark_proxy_blocked(
            self.session_manager.current_proxy(host) or request.meta.get("proxy"),
            cooldown_seconds=self.proxy_block_cooldown_seconds,
        )
        self.stats.inc_value("cloudflare_block/blocked")
        self.session_manager.invalidate(host)
        logger.warning(
            "Cloudflare WAF block page detected on %s (HTTP %s); no more proxy retries, trying Browserless",
            host,
            response.status,
        )
        fallback = self._browserless_fallback(request, host)
        if fallback is not None:
            return fallback
        fallback = self._pydoll_fallback(request, host)
        if fallback is not None:
            return fallback
        return response

    def process_response(self, request, response):
        """Handle age verification and Cloudflare challenges."""

        host = urllib.parse.urlsplit(request.url).hostname or ""
        if not host:
            return response

        retries = request.meta.get("cf_retries", 0)

        # Age verification: skip the page cleanly (valid Scrapy contract).
        if is_age_verification_response(response):
            logger.warning(
                "Age verification detected on %s; skipping page (age gate bypass)", host
            )
            self.stats.inc_value("age/skipped")
            raise IgnoreRequest(f"Age verification required on {host}")

        # Cloudflare WAF block page (usually a blocked proxy IP): rotate
        # through proxies and then try Browserless fallback.
        if is_cloudflare_block_response(response):
            blocked = self._handle_cloudflare_block(request, response, host)
            if blocked is not None:
                return blocked

        # Country/geo-block: rotate through configured proxies before fallback.
        if is_geo_block_response(response):
            blocked = self._handle_geo_block(request, response, host)
            if blocked is not None:
                return blocked

        # Cloudflare challenge handling: shared proxies -> residential -> Browserless.
        if is_challenge_response(response):
            tier = self._proxy_tier_for_request(request, host)
            shared_pool = self._proxies_for_tier(host, "shared")
            residential_pool = self._proxies_for_tier(host, "residential")
            retries = int(request.meta.get("cf_retries", 0))

            if tier == "shared":
                if retries < self.max_cf_retries:
                    logger.warning(
                        "Cloudflare challenge detected on %s (HTTP %s); rotating shared proxy and retrying (attempt %s/%s)",
                        host, response.status, retries + 1, self.max_cf_retries
                    )
                    if shared_pool:
                        new_proxy = self._mark_current_and_rotate(request, host, shared_pool)
                        if not new_proxy:
                            self.session_manager.invalidate(host)
                    else:
                        # No proxy configured (for example offline tests):
                        # preserve legacy one-retry behavior without a proxy.
                        self.session_manager.invalidate(host)
                    self.session_manager.mark_challenge(host)
                    self._after_challenge(host)
                    self.session_manager.trigger_refresh(host)
                    return _retry_request_without_stale_cookies(
                        request,
                        {
                            **request.meta,
                            "cf_retries": retries + 1,
                            "proxy_tier": "shared",
                        },
                    )
                if residential_pool:
                    new_proxy = self._mark_current_and_rotate(
                        request, host, residential_pool
                    )
                    if new_proxy:
                        self._residential_domains.add(host)
                        self.stats.inc_value("challenge/residential_retry")
                        logger.warning(
                            "Cloudflare challenge detected on %s (HTTP %s); retrying with residential proxy",
                            host, response.status,
                        )
                        self.session_manager.mark_challenge(host)
                        self._after_challenge(host)
                        self.session_manager.trigger_refresh(host)
                        return _retry_request_without_stale_cookies(
                            request,
                            {
                                **request.meta,
                                "proxy_tier": "residential",
                                "cf_retries": 0,
                                "residential_proxy_retries": 0,
                            },
                        )
            else:
                res_retries = int(request.meta.get("residential_proxy_retries", 0))
                if retries < self.max_cf_retries and residential_pool:
                    logger.warning(
                        "Cloudflare challenge detected on %s (HTTP %s); rotating residential proxy and retrying (attempt %s/%s)",
                        host, response.status, retries + 1, self.max_cf_retries
                    )
                    new_proxy = self._mark_current_and_rotate(
                        request, host, residential_pool
                    )
                    if new_proxy:
                        self.stats.inc_value("challenge/residential_retry")
                        self.session_manager.mark_challenge(host)
                        self._after_challenge(host)
                        self.session_manager.trigger_refresh(host)
                        return _retry_request_without_stale_cookies(
                            request,
                            {
                                **request.meta,
                                "proxy_tier": "residential",
                                "cf_retries": retries + 1,
                                "residential_proxy_retries": res_retries + 1,
                            },
                        )

            self.session_manager.mark_proxy_blocked(
                self.session_manager.current_proxy(host) or request.meta.get("proxy"),
                cooldown_seconds=self.proxy_block_cooldown_seconds,
            )
            self.stats.inc_value("challenge/blocked")
            self.session_manager.mark_challenge(host)
            self._after_challenge(host)
            fallback = self._browserless_fallback(request, host)
            if fallback is not None:
                return fallback
            fallback = self._pydoll_fallback(request, host)
            if fallback is not None:
                return fallback
            return response

        # Successful response — reset challenge counter for this domain
        self.session_manager.reset_challenge_count(host)
        return response

    def process_exception(self, request, exception):
        """Handle ChallengeDetected by invalidating session and retrying once."""
        if not isinstance(exception, ChallengeDetected):
            return None

        host = urllib.parse.urlsplit(request.url).hostname or ""
        if not host:
            return None

        logger.info("ChallengeDetected for %s, invalidating session", host)
        self.session_manager.invalidate(host)
        self.session_manager.mark_challenge(host)
        self._after_challenge(host)
        self.session_manager.trigger_refresh(host)

        retries = request.meta.get("cf_retries", 0)
        if retries < self.max_cf_retries:
            return _retry_request_without_stale_cookies(
                request,
                {**request.meta, "cf_retries": retries + 1},
            )
        self.stats.inc_value("challenge/blocked")
        return None
