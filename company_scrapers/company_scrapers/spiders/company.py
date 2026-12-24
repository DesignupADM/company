"""Generic company spider for the Stage 2 collection pipeline.

Fetches the company homepage, yields one page-summary item per page, and
follows at most one same-site link per iGaming scope (casino, sports,
promotions, loyalty, terms) discovered on the homepage so the analysis stage
receives scoped HTML/HAR captures for every company.

Session handling, Cloudflare retries/fallback, and HAR capture live in the
project's downloader middleware and extensions -- this spider only yields
normal Requests and parses Responses.

Run from the Scrapy project directory:

    scrapy crawl company -a domain=example.com -a company_name="Example"
    scrapy crawl company -s DOMAIN=example.com -s COMPANY_NAME="Example"
    scrapy crawl company -a start_url=http://127.0.0.1:8000/
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse, urlunparse

import scrapy

from company_scrapers.challenges import is_challenge_response

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_MEDIA_PATH_RE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|7z|tar|gz|jpe?g|png|gif|webp|svg|"
    r"ico|mp4|mpeg|mp3|wav|woff2?|ttf|eot|apk|exe|dmg)$",
    re.IGNORECASE,
)

# Same scope vocabulary used by Intelligence/analyzers/igaming_stack.py.
_SCOPES = (
    ("casino", frozenset({
        "casino", "slot", "slots", "game", "games", "livecasino",
    })),
    ("sports", frozenset({
        "sports", "sport", "sportsbook", "betting", "odds",
    })),
    ("promotions", frozenset({
        "promotions", "promotion", "promo", "promos", "bonus", "bonuses",
        "offers", "offer",
    })),
    ("loyalty", frozenset({
        "loyalty", "vip", "rewards", "reward", "gamification",
    })),
    ("terms", frozenset({
        "terms", "conditions", "condition", "legal", "privacy", "cookie",
        "cookies", "subprocessor", "subprocessors",
    })),
)

_SKIP_PATH_TOKENS = frozenset({
    "login", "signin", "signup", "register", "logout", "account", "deposit",
    "withdraw", "withdrawal", "affiliate", "affiliates", "search", "cart",
    "checkout", "password", "reset",
})

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Prefer primary product pages (e.g. /online-casino/) over informational
# articles/guides when both fall into the same scope bucket.
_LOW_PRIORITY_PATH_TOKENS = frozenset({
    "guide", "guides", "news", "blog", "article", "articles", "review",
    "reviews", "how", "learn",
})


def _tokens(value: str) -> set[str]:
    return set(_TOKEN_RE.findall((value or "").lower()))


def _host_from_domain(domain: str) -> str:
    value = (domain or "").strip()
    if not value:
        return ""
    parsed = urlparse(value if "://" in value else f"//{value}")
    return (parsed.hostname or "").lower()


def _normalize_domain(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if "://" in value:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        return f"{host}:{parsed.port}" if parsed.port else host
    first = value.split("/", 1)[0].strip()
    host = _host_from_domain(first)
    if not host:
        return ""
    # Preserve an explicit port for local/dev domains such as 127.0.0.1:8000.
    if ":" in first and not first.startswith("["):
        port = first.rsplit(":", 1)[1]
        if port.isdigit():
            return f"{host}:{port}"
    return host


def _normalized_netloc(url_or_netloc: str) -> str:
    value = (url_or_netloc or "").strip().lower()
    if "://" in value:
        parsed = urlparse(value)
        netloc = parsed.netloc or parsed.hostname or ""
    else:
        netloc = value
    return netloc[4:] if netloc.startswith("www.") else netloc


def _same_site(url: str, base_netloc: str) -> bool:
    netloc = _normalized_netloc(url)
    if not netloc or not base_netloc:
        return False
    if netloc == base_netloc:
        return True
    # Allow subdomains of the homepage host (e.g. casino.example.com).
    return netloc.endswith("." + base_netloc)


def _classify_scope(path_tokens: set[str], text_tokens: set[str]) -> str | None:
    for scope, keywords in _SCOPES:
        if path_tokens & keywords:
            return scope
    for scope, keywords in _SCOPES:
        if text_tokens & keywords:
            return scope
    return None


class CompanySpider(scrapy.Spider):
    name = "company"

    def __init__(
        self,
        domain: str | None = None,
        company_name: str | None = None,
        start_url: str | None = None,
        scheme: str | None = None,
        url: str | None = None,
        target_urls: str | None = None,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._arg_domain = domain
        self._arg_company_name = company_name
        self._arg_start_url = start_url or url
        self._arg_scheme = scheme
        self._arg_target_urls = target_urls
        self._configured = False
        self.domain = ""
        self.company_name = ""
        self.start_url = ""
        self.max_scoped_pages = 5
        self.follow_scoped_links = True
        self.target_urls: list[tuple[str, str]] = []
        self.targeted_only = False

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        spider._configure()
        return spider

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def _setting(self, name: str, default=None):
        settings = getattr(self, "settings", None)
        if settings is None:
            return default
        return settings.get(name, default)

    def _setting_bool(self, name: str, default: bool) -> bool:
        settings = getattr(self, "settings", None)
        if settings is None:
            return default
        try:
            return settings.getbool(name, default=default)
        except Exception:
            return default

    def _setting_int(self, name: str, default: int) -> int:
        settings = getattr(self, "settings", None)
        if settings is None:
            return default
        try:
            return settings.getint(name, default=default)
        except Exception:
            return default

    def _configure(self) -> None:
        if self._configured:
            return

        raw_domain = str(
            self._arg_domain
            or self._setting("DOMAIN")
            or self._setting("COMPANY_DOMAIN")
            or ""
        ).strip()
        raw_start = str(
            self._arg_start_url
            or self._setting("COMPANY_START_URL")
            or self._setting("START_URL")
            or ""
        ).strip()
        if raw_domain and "://" in raw_domain and not raw_start:
            raw_start = raw_domain

        domain = _normalize_domain(raw_domain)
        if not domain and raw_start and "://" in raw_start:
            parsed = urlparse(raw_start)
            host = (parsed.hostname or "").lower()
            domain = f"{host}:{parsed.port}" if parsed.port else host

        explicit_scheme = str(
            self._arg_scheme or self._setting("COMPANY_URL_SCHEME") or ""
        ).strip().lower()
        if explicit_scheme not in ("http", "https"):
            host = _host_from_domain(domain)
            explicit_scheme = (
                "http"
                if host in _LOCAL_HOSTS or host.startswith("127.")
                else "https"
            )

        if raw_start:
            start_url = raw_start if "://" in raw_start else f"{explicit_scheme}://{raw_start}"
        elif domain:
            start_url = f"{explicit_scheme}://{domain}/"
        else:
            start_url = ""

        self.domain = domain
        self.start_url = start_url
        self.start_urls = [start_url] if start_url else []
        self.company_name = str(
            self._arg_company_name
            or self._setting("COMPANY_NAME")
            or self.domain
            or ""
        ).strip()

        max_pages = self._setting_int("COMPANY_MAX_SCOPED_PAGES", 5)
        self.max_scoped_pages = max(0, min(int(max_pages), 10))
        self.follow_scoped_links = self._setting_bool(
            "COMPANY_FOLLOW_SCOPED_LINKS", True
        )
        raw_targets = (
            self._arg_target_urls
            or self._setting("COMPANY_TARGET_URLS")
            or ""
        )
        parsed_targets: list[tuple[str, str]] = []
        if isinstance(raw_targets, str) and raw_targets.strip():
            try:
                loaded = json.loads(raw_targets)
            except ValueError:
                loaded = [line.strip() for line in raw_targets.splitlines() if line.strip()]
            if isinstance(loaded, str):
                loaded = [loaded]
            for item in loaded or []:
                if isinstance(item, dict):
                    url = str(item.get("url") or "").strip()
                    scope = str(item.get("scope") or "other").strip() or "other"
                else:
                    url = str(item or "").strip()
                    scope = "other"
                if url.startswith(("http://", "https://")):
                    parsed_targets.append((url, scope if scope in {
                        "home", "casino", "sports", "promotions", "loyalty", "terms", "other"
                    } else "other"))
        self.target_urls = parsed_targets[:10]
        self.targeted_only = self._setting_bool("COMPANY_TARGETED_ONLY", False) and bool(self.target_urls)
        self._configured = True

    # ------------------------------------------------------------------
    # Scrapy callbacks
    # ------------------------------------------------------------------

    async def start(self):
        self._configure()
        if not self.start_url and not self.target_urls:
            self.logger.error(
                "CompanySpider needs a domain or start_url; pass "
                "-a domain=example.com or -s DOMAIN=example.com"
            )
            return
        self.logger.info(
            "Starting company crawl for %s (%s)",
            self.company_name or self.domain,
            self.start_url,
        )
        if self.start_url and not self.targeted_only:
            yield scrapy.Request(
                self.start_url,
                callback=self.parse,
                dont_filter=True,
                meta={"page_scope": "home", "is_home": True},
            )
        for target_url, target_scope in self.target_urls:
            yield scrapy.Request(
                target_url,
                callback=self.parse,
                dont_filter=True,
                meta={
                    "page_scope": target_scope,
                    "is_home": target_scope == "home",
                    "targeted_pass": True,
                },
            )

    def parse(self, response):
        if not hasattr(response, "css"):
            self.logger.warning("Skipping non-HTML response: %s", response.url)
            return

        scope = response.meta.get("page_scope", "other")
        hrefs = response.css("a::attr(href)").getall()

        yield {
            "company_name": self.company_name or self.domain,
            "domain": self.domain,
            "url": response.url,
            "status": response.status,
            "scope": scope,
            "title": " ".join(response.css("title::text").getall()).strip(),
            "meta_description": response.css(
                'meta[name="description"]::attr(content)'
            ).get(default="").strip(),
            "canonical": response.css(
                'link[rel="canonical"]::attr(href)'
            ).get(default="").strip(),
            "h1": [
                " ".join(text.split())
                for text in response.css("h1 ::text").getall()
                if text and text.strip()
            ][:5],
            "links_count": len(hrefs),
        }

        if response.meta.get("is_home"):
            for url, child_scope in self._scoped_links(response):
                yield scrapy.Request(
                    url,
                    callback=self.parse,
                    meta={"page_scope": child_scope},
                )

    # ------------------------------------------------------------------
    # Link discovery
    # ------------------------------------------------------------------

    def _scoped_links(self, response) -> list[tuple[str, str]]:
        if not self.follow_scoped_links or self.max_scoped_pages <= 0:
            return []
        if is_challenge_response(response):
            return []

        base_netloc = _normalized_netloc(response.url)
        best: dict[str, tuple[tuple, str]] = {}
        seen: set[str] = set()

        for link in response.css("a[href]"):
            href = (link.attrib.get("href") or "").strip()
            if not href or href.startswith(
                ("#", "mailto:", "tel:", "javascript:", "data:")
            ):
                continue
            url = response.urljoin(href)
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https"):
                continue
            if not _same_site(url, base_netloc):
                continue
            path = parsed.path or "/"
            if path == "/" or _MEDIA_PATH_RE.search(path):
                continue
            clean_url = urlunparse(
                (parsed.scheme, parsed.netloc, parsed.path, "", parsed.query, "")
            )
            if clean_url in seen:
                continue
            seen.add(clean_url)

            path_tokens = _tokens(path)
            if path_tokens & _SKIP_PATH_TOKENS:
                continue
            anchor_text = " ".join(link.xpath(".//text()").getall()).strip()
            text_tokens = _tokens(anchor_text)
            scope = _classify_scope(path_tokens, text_tokens)
            if scope is None:
                continue

            keywords = dict(_SCOPES)[scope]
            score = (
                0 if (path_tokens & keywords) else 1,
                1 if (path_tokens & _LOW_PRIORITY_PATH_TOKENS) else 0,
                len(path_tokens),
                len(clean_url),
            )
            if scope not in best or score < best[scope][0]:
                best[scope] = (score, clean_url)

        ordered: list[tuple[str, str]] = []
        for scope, _keywords in _SCOPES:
            if scope in best:
                ordered.append((best[scope][1], scope))
            if len(ordered) >= self.max_scoped_pages:
                break
        return ordered
