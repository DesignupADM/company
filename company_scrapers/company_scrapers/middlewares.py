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

import logging
import os
import urllib.parse
from typing import List

from scrapy.exceptions import IgnoreRequest
from scrapy.http import HtmlResponse

from .browserless import browser_fetch
from .challenges import (
    ChallengeDetected,
    is_age_verification_response,
    is_challenge_response,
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
        pause_threshold: int = 5,
        pause_seconds: int = 900,
        browserless_enabled: bool = True,
        browserless_token: str = "",
        browserless_endpoint: str = "wss://production-sfo.browserless.io/chromium/bql",
        browserless_fetch_timeout_ms: int = 180000,
        browserless_solve_type: str = "cloudflare",
        browserless_solve_timeout_ms: int = 90000,
        browserless_wait_timeout: int = 60,
        network_har_enabled: bool = True,
        network_har_dir: str = "har_captures",
        network_har_wait_ms: int = 3000,
    ):
        self.stats = stats
        self.session_manager = session_manager
        self.max_cf_retries = max_cf_retries
        self.pause_threshold = pause_threshold
        self.pause_seconds = pause_seconds
        self.browserless_token = browserless_token or ""
        self.browserless_enabled = bool(browserless_enabled and self.browserless_token)
        self.browserless_endpoint = browserless_endpoint
        self.browserless_fetch_timeout_ms = browserless_fetch_timeout_ms
        self.browserless_solve_type = browserless_solve_type
        self.browserless_solve_timeout_ms = browserless_solve_timeout_ms
        self.browserless_wait_timeout = browserless_wait_timeout
        self.network_har_enabled = network_har_enabled
        self.network_har_dir = network_har_dir
        self.network_har_wait_ms = network_har_wait_ms
        self._available_proxies: List[str] = []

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
            network_har_enabled=crawler.settings.getbool("NETWORK_HAR_ENABLED", default=True),
            network_har_dir=crawler.settings.get("NETWORK_HAR_DIR", default="har_captures"),
            network_har_wait_ms=crawler.settings.getint("NETWORK_HAR_WAIT_MS", default=3000),
        )
        instance._available_proxies = [p for p in (available_proxies or []) if p]
        return instance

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
        # origin IP on a domain's first request).
        proxy = self.session_manager.get_sticky_proxy(
            host, available_proxies=self._available_proxies or None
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

    def _handle_geo_block(self, request, response, host: str):
        """Retry a geo-blocked request through each configured proxy."""
        available = [p for p in (self._available_proxies or []) if p]
        retries = int(request.meta.get("geo_proxy_retries", 0))
        if available and retries < len(available) - 1:
            new_proxy = self.session_manager.rotate_proxy(
                host, available_proxies=available
            )
            if new_proxy:
                new_retries = retries + 1
                self.stats.inc_value("geo_block/retry")
                logger.warning(
                    "Country/geo block detected on %s (HTTP %s); rotating proxy "
                    "(attempt %s/%s)",
                    host,
                    response.status,
                    new_retries + 1,
                    len(available),
                )
                self.session_manager.invalidate(host)
                return _retry_request_without_stale_cookies(
                    request,
                    {**request.meta, "geo_proxy_retries": new_retries},
                )

        self.stats.inc_value("geo_block/blocked")
        self.session_manager.invalidate(host)
        logger.warning(
            "Country/geo block detected on %s (HTTP %s); no more proxies to try",
            host,
            response.status,
        )
        fallback = self._browserless_fallback(request, host)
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

        # Country/geo-block: rotate through configured proxies before fallback.
        if is_geo_block_response(response):
            blocked = self._handle_geo_block(request, response, host)
            if blocked is not None:
                return blocked

        # Cloudflare challenge handling
        if is_challenge_response(response):
            if retries < self.max_cf_retries:
                logger.warning(
                    "Cloudflare challenge detected on %s (HTTP %s); invalidating session and retrying (attempt %s/%s)",
                    host, response.status, retries + 1, self.max_cf_retries
                )
                self.session_manager.invalidate(host)
                self.session_manager.mark_challenge(host)
                self._after_challenge(host)
                # Out-of-band refresh via configured hook (non-blocking).
                self.session_manager.trigger_refresh(host)

                new_retries = retries + 1
                return _retry_request_without_stale_cookies(
                    request,
                    {**request.meta, "cf_retries": new_retries},
                )

            self.stats.inc_value("challenge/blocked")
            self.session_manager.mark_challenge(host)
            self._after_challenge(host)
            fallback = self._browserless_fallback(request, host)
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
