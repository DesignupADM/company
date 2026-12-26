"""NetworkHarExtension — automatic full browser network HAR capture.

For every domain the crawl touches (first HTML response), this extension
launches the Playwright capture flow in a background thread to record every
network request the page makes (JS, CSS, fonts, images, fetch/XHR, tracking),
using the same session cookies/UA/fingerprint and sticky proxy as the crawl.

The capture files are written to `har_captures/network_<domain>.har` and
`har_captures/network_<domain>.html`. On engine stop the extension waits for
in-flight captures so files are flushed before process exit.
"""

import hashlib
import logging
import os
import re
import threading
from urllib.parse import urlsplit

from scrapy import signals

from company_scrapers.challenges import is_challenge_response
from company_scrapers.network_har import capture_network_har, normalize_domain
from company_scrapers.session_store import get_session_manager

logger = logging.getLogger(__name__)


class NetworkHarExtension:
    def __init__(self, crawler):
        self.crawler = crawler
        self.stats = crawler.stats
        self.session_manager = get_session_manager(crawler)
        settings = crawler.settings

        self.har_dir = settings.get("NETWORK_HAR_DIR", default="har_captures")
        self.headless = settings.getbool("NETWORK_HAR_HEADLESS", default=True)
        self.wait_ms = settings.getint("NETWORK_HAR_WAIT_MS", default=3000)
        self.scroll = settings.getbool("NETWORK_HAR_SCROLL", default=True)
        self.close_timeout = settings.getint("NETWORK_HAR_CLOSE_TIMEOUT", default=120)
        max_concurrency = settings.getint("NETWORK_HAR_MAX_CONCURRENCY", default=1)
        self.max_pages_per_domain = max(1, min(
            settings.getint("NETWORK_HAR_MAX_PAGES_PER_DOMAIN", default=15), 30
        ))

        self._started_domains = set()
        self._started_captures = set()
        self._domain_capture_counts = {}
        self._threads = []
        self._lock = threading.Lock()
        self._semaphore = threading.Semaphore(max(1, max_concurrency))

        os.makedirs(self.har_dir, exist_ok=True)

        crawler.signals.connect(self._response_received, signal=signals.response_received)
        crawler.signals.connect(self._spider_closed, signal=signals.spider_closed)
        crawler.signals.connect(self._engine_stopped, signal=signals.engine_stopped)

    @classmethod
    def from_crawler(cls, crawler):
        if not crawler.settings.getbool("NETWORK_HAR_ENABLED", default=True):
            return None
        return cls(crawler)

    def _proxy_for(self, session, host: str = ""):
        if session and session.get("proxy"):
            return session["proxy"]
        try:
            proxies = self.crawler.settings.getlist("WEBSHARE_STICKY_PROXIES")
        except AttributeError:
            proxies = self.crawler.settings.get("WEBSHARE_STICKY_PROXIES", []) or []
        proxies = [p for p in (proxies or []) if p]
        if not proxies:
            return None
        if host:
            try:
                proxy = self.session_manager.get_sticky_proxy(
                    host, available_proxies=proxies
                )
                if proxy:
                    return proxy
            except Exception:
                pass
        return proxies[0]

    def _capture_key(self, domain_key: str, url: str, request=None) -> str:
        meta = request.meta if request is not None else {}
        scope = str(meta.get("page_scope") or "home").strip() or "home"
        category = str(meta.get("page_category") or "").strip()
        subkind = str(meta.get("subkind") or "").strip()
        if scope == "home" and not category:
            return domain_key
        parsed = urlsplit(url)
        path = parsed.path.strip("/")
        path_slug = re.sub(r"[^A-Za-z0-9]+", "_", path).strip("_")[:60] or "root"
        label_source = subkind or category or scope
        label = re.sub(r"[^A-Za-z0-9]+", "_", label_source).strip("_") or "page"
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
        return f"{domain_key}__{label}_{path_slug}_{digest}"

    def _response_received(self, response, request=None, spider=None):
        url = getattr(response, "url", None) or (request.url if request else None)
        if not url:
            return
        host = urlsplit(url).hostname or ""
        if not host:
            return
        key = normalize_domain(host)
        capture_key = self._capture_key(key, url, request)

        # Browserless fallback already captured full network HAR via CDP.
        if request is not None and request.meta.get("browserless_fallback"):
            with self._lock:
                self._started_domains.add(key)
                self._started_captures.add(capture_key)
            return

        # Don't capture local challenge pages (local Playwright can't solve them;
        # Browserless fallback will capture the real page's full network HAR).
        try:
            if is_challenge_response(response):
                return
        except Exception:
            pass

        # Only capture HTML pages (skip robots.txt, sitemaps, APIs, etc.)
        try:
            ctype = response.headers.get(b"Content-Type", b"")
        except Exception:
            ctype = b""
        if ctype and b"html" not in ctype.lower():
            return

        with self._lock:
            if capture_key in self._started_captures:
                return
            used = int(self._domain_capture_counts.get(key, 0))
            if used >= self.max_pages_per_domain:
                return
            self._started_captures.add(capture_key)
            self._domain_capture_counts[key] = used + 1
            self._started_domains.add(key)

        self._start_capture(url, host, key, capture_key, request=request)

    def _start_capture(self, url: str, host: str, key: str, capture_key: str, request=None):
        try:
            session = self.session_manager.get_valid(host)
        except Exception:
            session = None
        proxy_url = self._proxy_for(session, host)

        har_path = os.path.join(self.har_dir, f"network_{capture_key}.har")
        html_path = os.path.join(self.har_dir, f"network_{capture_key}.html")
        page_meta = request.meta if request is not None else {}
        self.stats.inc_value("network_har/started")

        def _worker():
            try:
                with self._semaphore:
                    result = capture_network_har(
                        url=url,
                        har_path=har_path,
                        html_path=html_path,
                        proxy_url=proxy_url,
                        session=session,
                        headless=self.headless,
                        wait_ms=self.wait_ms,
                        scroll=self.scroll,
                    )
                logger.info(
                    "Full network HAR captured for %s (%s): %d requests -> %s (summary: %s)",
                    host,
                    page_meta.get("page_category") or page_meta.get("page_scope") or "home",
                    result["entries"],
                    har_path,
                    result.get("txt_path"),
                )
                self.stats.inc_value("network_har/captured")
            except Exception as e:
                logger.warning("Full network HAR capture failed for %s: %s", host, e)
                self.stats.inc_value("network_har/failed")

        thread = threading.Thread(
            target=_worker,
            name=f"network-har-{capture_key}",
            daemon=True,
        )
        with self._lock:
            self._threads.append(thread)
        thread.start()

    def _join_captures(self):
        with self._lock:
            threads = list(self._threads)
        for t in threads:
            t.join(timeout=self.close_timeout)
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]

    def _spider_closed(self, spider):
        self._join_captures()

    def _engine_stopped(self):
        self._join_captures()
