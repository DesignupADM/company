"""Session health check extension for background session maintenance.

This extension runs periodically to check session validity and trigger
refreshes for stale or challenged domains. It integrates with the
SessionManager and CloudflareSessionMiddleware.

See: https://docs.scrapy.org/en/latest/topics/extensions.html
"""

import logging
import os
import time

from scrapy import signals

from company_scrapers.session_store import SessionManager, get_session_manager

logger = logging.getLogger(__name__)


class SessionHealthExtension:
    """Scrapy extension that periodically checks session health.

    Responsibilities:
    - Every N minutes: check each active session's validity
    - If a session is dead/invalid → invalidate and optionally queue a refresh
    - Track domains that should be paused (circuit breaker)
    - Log outcomes for observability
    """

    def __init__(self, crawler):
        self.crawler = crawler
        self.stats = crawler.stats
        self.session_manager: SessionManager = get_session_manager(crawler)
        self._check_interval = crawler.settings.getint(
            "SESSION_HEALTH_CHECK_INTERVAL", default=30
        )  # minutes
        self._checked_domains: set = set()
        self._loop = None

    @classmethod
    def from_crawler(cls, crawler):
        s = cls(crawler)
        crawler.signals.connect(s._engine_started, signal=signals.engine_started)
        crawler.signals.connect(s._engine_stopped, signal=signals.engine_stopped)
        crawler.signals.connect(s._on_spider_opened, signal=signals.spider_opened)
        crawler.signals.connect(s._on_spider_closed, signal=signals.spider_closed)
        return s

    def _spider(self):
        return getattr(self.crawler, "spider", None)

    def _engine_started(self):
        """Start the periodic health-check loop via Twisted LoopbackCall."""
        try:
            from twisted.internet import task

            self._loop = task.LoopingCall(self._periodic_check)
            self._loop.start(self._check_interval * 60, now=False)
        except Exception as e:
            logger.warning("Could not start session health loop: %s", e)

    def _engine_stopped(self):
        if self._loop is not None and self._loop.running:
            self._loop.stop()
            self._loop = None

    def _on_spider_opened(self, spider):
        """Called when a spider opens - reset tracking state."""
        self._checked_domains.clear()
        logger.debug("Session health check reset for spider %s", spider.name)

    def _on_spider_closed(self, spider):
        """Called when a spider closes - final cleanup."""
        logger.debug("Session health check cleanup for spider %s", spider.name)

    def _periodic_check(self):
        """Check session validity for all known domains.

        Iterates over stored session files and validates each session.
        Invalid/expired sessions are removed and logged.
        """
        self._checked_domains.clear()
        store_dir = self.session_manager.store_dir
        if not os.path.exists(store_dir):
            return

        current_time = time.time()
        checked = 0
        spider = self._spider()

        for filename in os.listdir(store_dir):
            if not filename.endswith(".json"):
                continue
            if filename in self._checked_domains:
                continue

            self._checked_domains.add(filename)
            domain_key = filename[:-5]  # strip ".json"

            session = self.session_manager.get_valid(domain_key)
            checked += 1

            if session is None:
                logger.debug("Session expired/invalid for %s, marked for refresh", domain_key)
                self.stats.inc_value("cf/session_miss")
            elif current_time > session.get("expires_at", 0):
                logger.warning("Session TTL expired for %s, forcing refresh", domain_key)
                self.session_manager.invalidate(domain_key)
                self.stats.inc_value("cf/session_expired")
            else:
                self.stats.inc_value("cf/session_hit")

        logger.debug("Health check: examined %d domains", checked)

    def check_domain(self, domain: str) -> bool:
        """Check a specific domain's session validity.

        Returns True if session is valid, False otherwise.
        """
        session = self.session_manager.get_valid(domain)
        if session is None:
            return False
        if time.time() > session.get("expires_at", 0):
            self.session_manager.invalidate(domain)
            return False
        return True
