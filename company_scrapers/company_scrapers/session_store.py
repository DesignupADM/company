# Session store for Cloudflare fingerprint consistency
# Keyed by domain, stores cookies, UA, proxy, and fingerprint data
#
# Can be swapped for Redis by implementing the same interface:
# # - get_valid(domain) -> dict|None
# # - save(session_dict) -> None
# # - invalidate(domain) -> None
# # - get_all() -> dict of domain->session
# # - refresh_session(domain) -> None
#
# Format per domain:
# {
#   "cookies": dict,           # {name: value, ...}
#   "user_agent": str,         # Exact UA string from solve
#   "proxy": str,              # http://user:pass@ip:port (sticky)
#   "fingerprint": dict,       # viewport, locale, timezone, platform
#   "created_at": float,       # timestamp
#   "expires_at": float,       # TTL from solve time
#   "cf_clearance": str|None, # Cloudflare clearance cookie if present
# }

import json
import logging
import os
import random
import threading
import time
from typing import Optional, Dict, Any, List

import requests

logger = logging.getLogger(__name__)

STORE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "session_store_data")
"""Directory where session data files are persisted."""

os.makedirs(STORE_DIR, exist_ok=True)


def normalize_domain(domain: str) -> str:
    """Normalize a hostname into a filesystem-safe session key."""
    clean = domain.lower().replace("https://", "").replace("http://", "").replace("www.", "")
    return clean.replace("/", "_").replace(":", "_")


def _path_for_domain(domain: str) -> str:
    """Return the file path for a domain's session data."""
    return os.path.join(STORE_DIR, f"{normalize_domain(domain)}.json")


def _atomic_write_json(path: str, data: Dict[str, Any]) -> None:
    """Write JSON atomically so a crash can't leave a half-written session file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def get_valid(domain: str) -> Optional[Dict[str, Any]]:
    """Retrieve a valid session for *domain*, or None if missing/expired.

    A session is considered valid if:
    - A storage file exists for the domain
    - It has not past its ``expires_at`` timestamp
    """
    p = _path_for_domain(domain)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None

    if time.time() > data.get("expires_at", 0):
        # Stale — remove so callers don't keep trying it
        try:
            os.remove(p)
        except OSError:
            pass
        return None

    return data


def save(session_dict: Dict[str, Any]) -> None:
    """Persist *session_dict* keyed by its domain."""
    domain = session_dict.get("domain", "")
    if not domain:
        return
    data = dict(session_dict)  # shallow copy
    # Ensure timestamps are numeric
    if isinstance(data.get("created_at"), str):
        try:
            data["created_at"] = float(data["created_at"])
        except ValueError:
            data["created_at"] = time.time()
    if isinstance(data.get("expires_at"), str):
        try:
            data["expires_at"] = float(data["expires_at"])
        except ValueError:
            data["expires_at"] = time.time() + 86400  # 1-day default
    _atomic_write_json(_path_for_domain(domain), data)


def invalidate(domain: str) -> None:
    """Remove the session file for *domain*, forcing a re-solve."""
    p = _path_for_domain(domain)
    try:
        os.remove(p)
    except FileNotFoundError:
        pass


class SessionManager:
    """Manages session lifecycle for Cloudflare-protected domains.

    Responsibilities:
    - Load/save/invalidate sessions from/to disk
    - Track session health/validity
    - Support sticky proxy allocation and rotation
    - Provide health check interface for background cleanup
    """

    def __init__(self, store_dir: str = None, ttl_seconds: int = 86400):
        self.store_dir = store_dir or STORE_DIR
        os.makedirs(self.store_dir, exist_ok=True)
        self.ttl_seconds = ttl_seconds
        self._failure_counts: Dict[str, int] = {}  # consecutive challenges per domain
        self._recent_proxies: Dict[str, str] = {}  # last-used proxy per domain (for rotation)
        self._domain_proxies: Dict[str, str] = {}  # sticky proxy per domain for this crawl
        self._proxy_usage: Dict[str, int] = {}  # allocation counts for load-balancing
        self._proxy_cursor: int = -1
        self._proxy_blocked_until: Dict[str, float] = {}  # temporary proxy cooldowns
        self._paused_until: Dict[str, float] = {}  # circuit breaker cooldown per domain
        self._refreshing: set = set()  # domains with an in-flight background refresh
        self._settings_ref = None
        # Webshare sticky proxies - loaded from settings if available
        self._available_proxies: List[str] = []

    def _load_proxies_from_settings(self, available_proxies: List[str] = None) -> List[str]:
        """Load available sticky proxies from settings/API or use provided list.

        Prefer the explicitly configured WEBSHARE_STICKY_PROXIES list; the
        Webshare API download is opt-in and should be called once (at startup)
        rather than per request.
        """
        proxies = list(available_proxies or [])

        if not proxies and self._settings_ref is not None:
            settings = self._settings_ref
            try:
                configured = settings.getlist("WEBSHARE_STICKY_PROXIES")
            except AttributeError:
                configured = settings.get("WEBSHARE_STICKY_PROXIES", []) or []
            proxies = [p for p in configured if p]

            # Optionally load from Webshare API
            plan_id = settings.get("WEB_SHARE_API_PLAN_ID")
            if plan_id and not proxies:
                try:
                    username = settings.get("WEB_SHARE_API_USERNAME", "direct")
                    api_url = (
                        "https://proxy.webshare.io/api/v2/proxy/list/download/"
                        f"{plan_id}/-/any/username/{username}/-/"
                    )
                    resp = requests.get(api_url, timeout=30)
                    if resp.status_code == 200:
                        proxy_lines = resp.text.strip().split("\n")
                        for line in proxy_lines:
                            if not line:
                                continue
                            parts = line.split(":")
                            if len(parts) >= 4:
                                ip, port, u, p = parts[0], parts[1], parts[2], parts[3]
                                proxies.append(f"http://{u}:{p}@{ip}:{port}")
                        logger.info("Loaded %d proxies from Webshare API plan %s", len(proxies), plan_id)
                except Exception as e:
                    logger.warning("Failed to load proxies from Webshare API: %s", e)

        if proxies and not self._available_proxies:
            self._available_proxies = proxies
        return proxies

    def set_settings_ref(self, settings_ref) -> None:
        """Store a reference to crawler settings for later proxy lookup."""
        self._settings_ref = settings_ref
        if settings_ref is None:
            return
        # Populate configured sticky proxies without making network calls.
        try:
            configured = settings_ref.getlist("WEBSHARE_STICKY_PROXIES")
        except AttributeError:
            configured = settings_ref.get("WEBSHARE_STICKY_PROXIES", []) or []
        self._available_proxies = [p for p in configured if p]

    def path_for_domain(self, domain: str) -> str:
        """Get the file path for a domain's session data."""
        return os.path.join(self.store_dir, f"{normalize_domain(domain)}.json")

    def get_valid(self, domain: str) -> Optional[Dict[str, Any]]:
        """Retrieve a valid session for *domain*, or None if missing/expired."""
        p = self.path_for_domain(domain)
        if not os.path.exists(p):
            return None
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

        if time.time() > data.get("expires_at", 0):
            # Stale — remove so callers don't keep trying it
            try:
                os.remove(p)
            except OSError:
                pass
            return None

        return data

    def save(self, session_dict: Dict[str, Any]) -> None:
        """Persist *session_dict* keyed by its domain."""
        domain = session_dict.get("domain", "")
        if not domain:
            return
        data = dict(session_dict)
        # Ensure timestamps are numeric
        if isinstance(data.get("created_at"), str):
            try:
                data["created_at"] = float(data["created_at"])
            except ValueError:
                data["created_at"] = time.time()
        if isinstance(data.get("expires_at"), str):
            try:
                data["expires_at"] = float(data["expires_at"])
            except ValueError:
                data["expires_at"] = time.time() + self.ttl_seconds
        _atomic_write_json(self.path_for_domain(domain), data)

    def invalidate(self, domain: str) -> None:
        """Remove the session file for *domain*, forcing a re-solve."""
        p = self.path_for_domain(domain)
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
        # Clear tracked failure state for this domain (keep pause cooldown)
        self._failure_counts.pop(domain, None)
        self._recent_proxies.pop(domain, None)

    def force_refresh(self, domain: str, new_session: Dict[str, Any] = None) -> None:
        """Invalidate current session and optionally replace with a new one.

        Use when a challenge was detected and a new solve/export is needed.
        If new_session is provided, it will be saved immediately (e.g. after
        an external solver or export script produces a fresh session).
        """
        self.invalidate(domain)
        if new_session:
            self.save(new_session)

    def _resolve_refresh_hook(self):
        """Return the configured CF_REFRESH_HOOK callable, if any."""
        settings = self._settings_ref
        if settings is None:
            return None
        try:
            hook = settings.get("CF_REFRESH_HOOK")
        except Exception:
            return None
        if hook is None:
            return None
        if callable(hook):
            return hook
        if isinstance(hook, str) and hook:
            try:
                from scrapy.utils.misc import load_object

                fn = load_object(hook)
                if callable(fn):
                    return fn
            except Exception as e:
                logger.warning("Could not load CF_REFRESH_HOOK %r: %s", hook, e)
        return None

    def trigger_refresh(self, domain: str, async_: bool = True) -> bool:
        """Schedule a session refresh via the configured CF_REFRESH_HOOK.

        The hook is called as ``hook(domain)``. If it returns a session dict it
        is saved; if it returns None it is assumed to have written the session
        file itself (e.g. by invoking the export script / external solver).
        Runs out-of-band in a daemon thread so it does not block the crawl.

        Returns True if a refresh was scheduled, False if no hook is configured
        or a refresh for this domain is already in flight.
        """
        if domain in self._refreshing:
            return False
        hook = self._resolve_refresh_hook()
        if hook is None:
            return False

        self._refreshing.add(domain)

        def _run():
            try:
                new_session = hook(domain)
                if isinstance(new_session, dict) and new_session:
                    if not new_session.get("domain"):
                        new_session = {**new_session, "domain": domain}
                    self.save(new_session)
                    logger.info("Session refresh succeeded for %s", domain)
                else:
                    logger.info("Session refresh hook finished for %s", domain)
            except Exception as e:
                logger.warning("Session refresh failed for %s: %s", domain, e)
            finally:
                self._refreshing.discard(domain)

        if async_:
            threading.Thread(
                target=_run,
                name=f"session-refresh-{domain}",
                daemon=True,
            ).start()
        else:
            _run()
        return True

    def mark_challenge(self, domain: str) -> None:
        """Track a Cloudflare challenge for *domain* for circuit breaker purposes."""
        self._failure_counts[domain] = self._failure_counts.get(domain, 0) + 1

    def pause_domain(self, domain: str, duration_seconds: float = 900) -> None:
        """Pause a domain for *duration_seconds* (circuit breaker)."""
        self._paused_until[domain] = time.time() + float(duration_seconds)
        logger.warning("Pausing %s for %s seconds after repeated challenges", domain, duration_seconds)

    def is_paused(self, domain: str) -> bool:
        """Return True if *domain* is currently paused by the circuit breaker."""
        until = self._paused_until.get(domain, 0)
        if until and time.time() < until:
            return True
        if until:
            self._paused_until.pop(domain, None)
        return False

    def should_pause_domain(self, domain: str, threshold: int = 5) -> bool:
        """Check if a domain should be paused based on consecutive challenges."""
        return self.is_paused(domain) or self._failure_counts.get(domain, 0) >= threshold

    def reset_challenge_count(self, domain: str) -> None:
        """Reset the challenge counter for a domain after successful request."""
        self._failure_counts.pop(domain, None)

    def mark_proxy_blocked(self, proxy: Optional[str], cooldown_seconds: float = 1800) -> None:
        if not proxy:
            return
        try:
            seconds = max(0.0, float(cooldown_seconds))
        except (TypeError, ValueError):
            seconds = 1800.0
        self._proxy_blocked_until[proxy] = time.time() + seconds

    def is_proxy_blocked(self, proxy: Optional[str], now: Optional[float] = None) -> bool:
        if not proxy:
            return False
        current = time.time() if now is None else now
        until = self._proxy_blocked_until.get(proxy, 0.0)
        if until <= current:
            if proxy in self._proxy_blocked_until:
                self._proxy_blocked_until.pop(proxy, None)
            return False
        return True

    def current_proxy(self, domain: str) -> Optional[str]:
        session = self.get_valid(domain)
        if session and session.get("proxy"):
            return session["proxy"]
        return self._domain_proxies.get(domain) or self._recent_proxies.get(domain)

    def _healthy_proxies(self, proxies: List[str]) -> List[str]:
        healthy = [p for p in proxies if p and not self.is_proxy_blocked(p)]
        return healthy or [p for p in proxies if p]

    def get_sticky_proxy(self, domain: str, available_proxies: List[str] = None) -> Optional[str]:
        """Allocate or verify a sticky proxy for *domain*.

        - If a proxy is already assigned and valid (session exists), return it.
        - Otherwise pick from available proxies (explicit list or configured
          settings list), balancing across healthy proxies.
        - If no proxy is available, return None.
        """
        session = self.get_valid(domain)
        if session and session.get("proxy"):
            # Return existing proxy if session is valid
            self._domain_proxies[domain] = session["proxy"]
            return session["proxy"]

        configured = available_proxies if available_proxies is not None else self._available_proxies
        if not configured:
            return None
        proxies = self._healthy_proxies(list(configured))
        if not proxies:
            return None

        current = self._domain_proxies.get(domain)
        if current in proxies:
            return current
        if len(proxies) == 1:
            proxy = proxies[0]
        else:
            # Balance new domains across the proxy pool while staying sticky
            # for the domain. Ties rotate from the previous cursor so all
            # proxies are used as needed instead of always picking proxies[0].
            start = (self._proxy_cursor + 1) % len(proxies)
            ordered_indices = [(start + offset) % len(proxies) for offset in range(len(proxies))]
            proxy_index = min(
                ordered_indices,
                key=lambda idx: (self._proxy_usage.get(proxies[idx], 0), ordered_indices.index(idx)),
            )
            self._proxy_cursor = proxy_index
            proxy = proxies[proxy_index]
        self._proxy_usage[proxy] = self._proxy_usage.get(proxy, 0) + 1
        self._domain_proxies[domain] = proxy
        self._recent_proxies[domain] = proxy
        return proxy

    def rotate_proxy(
        self, domain: str, available_proxies: List[str] = None
    ) -> Optional[str]:
        """Advance to the next configured proxy for *domain* after a block."""
        source = available_proxies if available_proxies is not None else self._available_proxies
        raw_proxies = [p for p in (source or []) if p]
        if not raw_proxies:
            return None
        proxies = self._healthy_proxies(raw_proxies)
        current = self._domain_proxies.get(domain) or self._recent_proxies.get(domain)
        if current in proxies and len(proxies) > 1:
            proxy = proxies[(proxies.index(current) + 1) % len(proxies)]
        elif current in raw_proxies and len(raw_proxies) > 1 and len(proxies) > 1:
            # Current proxy was blocked/removed from healthy list; advance from
            # its position in the original pool.
            start_index = raw_proxies.index(current)
            for offset in range(1, len(raw_proxies) + 1):
                candidate = raw_proxies[(start_index + offset) % len(raw_proxies)]
                if candidate in proxies:
                    proxy = candidate
                    break
            else:
                proxy = proxies[0]
        elif len(proxies) > 1:
            # No prior proxy for this domain: start from the next balanced slot.
            start = (self._proxy_cursor + 1) % len(proxies)
            ordered_indices = [(start + offset) % len(proxies) for offset in range(len(proxies))]
            proxy_index = min(
                ordered_indices,
                key=lambda idx: (self._proxy_usage.get(proxies[idx], 0), ordered_indices.index(idx)),
            )
            self._proxy_cursor = proxy_index
            proxy = proxies[proxy_index]
        else:
            proxy = proxies[0]
        self._proxy_usage[proxy] = self._proxy_usage.get(proxy, 0) + 1
        self._domain_proxies[domain] = proxy
        self._recent_proxies[domain] = proxy
        return proxy

    def health_check(self, domain: str) -> bool:
        """Check if a session is still healthy.

        Returns True if session is valid, False if it should be invalidated.
        Updates failure tracking as needed.
        """
        session = self.get_valid(domain)
        if session:
            # Session is fresh enough; reset failure count
            self.reset_challenge_count(domain)
            return True
        # No valid session — domain needs re-solve
        return False


def get_session_manager(crawler) -> SessionManager:
    """Return the crawler's shared SessionManager, creating it if necessary.

    This is the single bootstrap point used by the middleware and extensions
    so they all share one instance (settings, proxy list, circuit-breaker
    counters) instead of each reading a missing ``crawler.session_manager``
    attribute.
    """
    sm = getattr(crawler, "session_manager", None)
    if sm is None:
        settings = crawler.settings
        store_dir = settings.get("SESSION_DIR") or None
        sm = SessionManager(
            store_dir=store_dir,
            ttl_seconds=settings.getint("SESSION_TTL_SECONDS", 86400),
        )
        sm.set_settings_ref(settings)
        crawler.session_manager = sm
    elif getattr(sm, "_settings_ref", None) is None and hasattr(crawler, "settings"):
        sm.set_settings_ref(crawler.settings)
    return sm