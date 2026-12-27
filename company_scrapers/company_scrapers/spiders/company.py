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

import gzip
import html as html_lib
import json
import re
import xml.etree.ElementTree as ET
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunparse, urlunsplit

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
        "casino", "slot", "slots", "game", "games", "livecasino", "poker",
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
    ("payments", frozenset({
        "payments", "payment", "deposit", "deposits", "withdraw", "withdrawal",
        "withdrawals", "cashier", "wallet", "banking", "payout",
    })),
)

_SKIP_PATH_TOKENS = frozenset({
    "login", "signin", "signup", "register", "logout", "account",
    "affiliate", "affiliates", "search", "cart", "checkout", "password",
    "reset",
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
    # Mirror Intelligence.loyalty when running Scrapy standalone.
    if "loyalty" in path_tokens and not (
        path_tokens & {"terms", "conditions", "privacy", "cookies", "cookie", "legal",
                       "game", "deposit", "withdrawal", "payments"}
    ):
        return "loyalty"
    for scope, keywords in _SCOPES:
        if path_tokens & keywords:
            return scope
    for scope, keywords in _SCOPES:
        if text_tokens & keywords:
            return scope
    return None


_SITEMAP_SENSITIVE_QUERY_KEYS = frozenset({
    "apikey", "api_key", "key", "token", "access_token", "secret", "password",
    "session", "sessionid", "session_id", "visitorguid", "visitorid",
    "visitor_id", "user_id", "userid", "uid", "uuid", "request_uuid",
    "transactionid", "cntr_transactionid", "email", "gclid", "fbclid",
    "cuid", "cid", "sid", "siteid", "site_id", "visitor_guid",
    "auth", "authorization", "code", "reset_token", "ref_token",
})
_SITEMAP_LOC_RE = re.compile(r"<loc[^>]*>\s*(.*?)\s*</loc>", re.I | re.S)


def _path_scope_priority(path_tokens: set[str], scope: str) -> int:
    if scope == "casino":
        if "casino" in path_tokens or "livecasino" in path_tokens:
            return 0
        if "slots" in path_tokens or "slot" in path_tokens:
            return 1
        if "games" in path_tokens or "game" in path_tokens:
            return 2
        if "poker" in path_tokens:
            return 3
        return 4
    if scope == "sports":
        if "free" in path_tokens:
            return 3
        if {"pre", "match", "sportsbook", "betting" } & path_tokens:
            return 0
        if "live" in path_tokens:
            return 1
        return 2 if ({"sport", "sports"} & path_tokens) else 4
    if scope == "promotions":
        if {"main", "promos-main"} & path_tokens:
            return 0
        if {"promos", "promotions", "promotion", "promo"} & path_tokens:
            return 1
        return 2
    if scope == "payments":
        if {"payments", "payment", "cashier", "wallet"} & path_tokens:
            return 0
        return 1
    return 0


def _sanitize_sitemap_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(html_lib.unescape(text))
    except ValueError:
        return ""
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or parsed.username or parsed.password:
        return ""
    try:
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:
        return ""
    safe_pairs = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        clean_key = str(key or "").strip()
        if not clean_key or clean_key.casefold() in _SITEMAP_SENSITIVE_QUERY_KEYS:
            continue
        clean_value = str(value or "").strip()
        if len(clean_key) > 80 or len(clean_value) > 160:
            continue
        if "@" in clean_value or "://" in clean_value or any(ch.isspace() for ch in clean_value):
            continue
        safe_pairs.append((clean_key, clean_value))
    return urlunsplit(
        (scheme, host + port, parsed.path or "/", urlencode(safe_pairs, doseq=True), "")
    )


def _parse_sitemap_document(payload: bytes) -> tuple[str, list[str]]:
    raw = bytes(payload or b"")
    if not raw.strip():
        return "unknown", []
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            return "unknown", []
    text = raw.decode("utf-8", errors="ignore").lstrip("\ufeff")
    kind = "unknown"
    head = text.lstrip().casefold()[:2048]
    if "sitemapindex" in head:
        kind = "sitemapindex"
    elif "urlset" in head:
        kind = "urlset"
    locations: list[str] = []
    seen: set[str] = set()
    try:
        root = ET.fromstring(text)
        tag = str(root.tag).rsplit("}", 1)[-1].casefold()
        if tag == "sitemapindex":
            kind = "sitemapindex"
            nodes = [n for n in list(root) if str(n.tag).rsplit("}", 1)[-1].casefold() == "sitemap"]
        elif tag == "urlset":
            kind = "urlset"
            nodes = [n for n in list(root) if str(n.tag).rsplit("}", 1)[-1].casefold() == "url"]
        else:
            nodes = []
        for node in nodes:
            loc = ""
            for child in list(node):
                if str(child.tag).rsplit("}", 1)[-1].casefold() == "loc":
                    loc = " ".join((child.text or "").split())
                    break
            safe = _sanitize_sitemap_url(loc)
            if safe and safe not in seen:
                seen.add(safe)
                locations.append(safe)
    except ET.ParseError:
        for match in _SITEMAP_LOC_RE.finditer(text):
            safe = _sanitize_sitemap_url(match.group(1))
            if safe and safe not in seen:
                seen.add(safe)
                locations.append(safe)
    return kind, locations[:5000]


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
        self.target_urls: list[dict[str, str]] = []
        self.targeted_only = False
        self.sitemap_discovery_enabled = True
        self.sitemap_max_files = 8
        self.sitemap_max_depth = 2
        self.sitemap_auto_schedule_pages = False
        self._sitemap_requested: set[str] = set()
        self._scheduled_scope_urls: set[str] = set()
        self._scheduled_scope_count = 0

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
        self.sitemap_discovery_enabled = self._setting_bool(
            "SITEMAP_DISCOVERY_ENABLED", True
        )
        self.sitemap_max_files = max(1, min(
            self._setting_int("SITEMAP_MAX_FILES", 8), 25
        ))
        self.sitemap_max_depth = max(0, min(
            self._setting_int("SITEMAP_MAX_DEPTH", 2), 3
        ))
        self.sitemap_auto_schedule_pages = self._setting_bool(
            "SITEMAP_AUTO_SCHEDULE_PAGES", False
        )
        raw_targets = (
            self._arg_target_urls
            or self._setting("COMPANY_TARGET_URLS")
            or ""
        )
        parsed_targets: list[dict[str, str]] = []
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
                    meta = {
                        key: str(item.get(key))
                        for key in (
                            "page_priority", "page_category", "page_label",
                            "what_to_collect", "subkind", "discovered_via",
                        )
                        if item.get(key) is not None and str(item.get(key)).strip()
                    }
                else:
                    url = str(item or "").strip()
                    scope = "other"
                    meta = {}
                if url.startswith(("http://", "https://")):
                    safe_scope = scope if scope in {
                        "home", "casino", "sports", "promotions", "loyalty",
                        "terms", "payments", "other",
                    } else "other"
                    parsed_targets.append({"url": url, "scope": safe_scope, **meta})
        self.target_urls = parsed_targets[:15]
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
            if self.sitemap_discovery_enabled:
                parsed_start = urlparse(self.start_url)
                robots_url = urlunparse((
                    parsed_start.scheme,
                    parsed_start.netloc,
                    "/robots.txt",
                    "", "", "",
                ))
                yield scrapy.Request(
                    robots_url,
                    callback=self.parse_robots,
                    dont_filter=True,
                    meta={
                        "sitemap_discovery": True,
                        "handle_httpstatus_list": [403, 404, 410],
                    },
                )
        for target in self.target_urls:
            target_url = target["url"]
            target_scope = target["scope"]
            meta = {
                "page_scope": target_scope,
                "is_home": target_scope == "home",
                "targeted_pass": True,
            }
            for key in (
                "page_priority", "page_category", "page_label",
                "what_to_collect", "subkind", "discovered_via",
            ):
                if target.get(key):
                    meta[key] = target[key]
            yield scrapy.Request(
                target_url,
                callback=self.parse,
                dont_filter=True,
                meta=meta,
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
            **{
                key: response.meta.get(key)
                for key in ("page_priority", "page_category", "page_label", "what_to_collect", "subkind", "discovered_via")
                if response.meta.get(key) is not None
            },
        }

        if response.meta.get("is_home"):
            for url, child_scope, discovered_via in self._scoped_links(response):
                if url in self._scheduled_scope_urls:
                    continue
                if self._scheduled_scope_count >= self.max_scoped_pages:
                    break
                self._scheduled_scope_urls.add(url)
                self._scheduled_scope_count += 1
                yield scrapy.Request(
                    url,
                    callback=self.parse,
                    meta={
                        "page_scope": child_scope,
                        "discovered_via": discovered_via,
                    },
                )

    # ------------------------------------------------------------------
    # Sitemap discovery (robots.txt -> sitemap index -> urlset)
    # ------------------------------------------------------------------

    def _sitemap_request(self, url: str, depth: int = 0):
        safe_url = _sanitize_sitemap_url(url)
        if not safe_url:
            return None
        if safe_url in self._sitemap_requested:
            return None
        if len(self._sitemap_requested) >= self.sitemap_max_files:
            return None
        self._sitemap_requested.add(safe_url)
        return scrapy.Request(
            safe_url,
            callback=self.parse_sitemap,
            dont_filter=True,
            headers={"Accept": "application/xml,text/xml,*/*"},
            meta={
                "sitemap_depth": depth,
                "handle_httpstatus_list": [403, 404, 410],
            },
        )

    def parse_robots(self, response):
        base_netloc = _normalized_netloc(response.url)
        candidates: list[str] = []
        try:
            text = response.text
        except Exception:
            text = response.body.decode("utf-8", errors="ignore")
        for line in (text or "").splitlines():
            match = re.match(r"^\s*sitemap\s*:\s*(\S+)\s*$", line, re.I)
            if not match:
                continue
            resolved = urljoin(response.url, match.group(1).strip())
            safe_url = _sanitize_sitemap_url(resolved)
            if safe_url and _same_site(safe_url, base_netloc):
                candidates.append(safe_url)
        if not candidates:
            fallback = urljoin(response.url, "/sitemap.xml")
            safe_fallback = _sanitize_sitemap_url(fallback)
            if safe_fallback:
                candidates.append(safe_fallback)
        for sitemap_url in candidates:
            request = self._sitemap_request(sitemap_url, depth=0)
            if request is not None:
                yield request

    def parse_sitemap(self, response):
        if response.status >= 400 or is_challenge_response(response):
            return
        kind, locations = _parse_sitemap_document(getattr(response, "body", b""))
        depth = int(response.meta.get("sitemap_depth") or 0)
        base_netloc = _normalized_netloc(response.url)
        if kind == "sitemapindex":
            if depth >= self.sitemap_max_depth:
                return
            for child_url in locations:
                if not _same_site(child_url, base_netloc):
                    continue
                request = self._sitemap_request(child_url, depth=depth + 1)
                if request is not None:
                    yield request
            return
        if kind != "urlset":
            return
        if not self.sitemap_auto_schedule_pages:
            return
        for url, scope in self._scoped_sitemap_links(locations, base_netloc):
            if len(self._scheduled_scope_urls) >= self.max_scoped_pages:
                break
            if url in self._scheduled_scope_urls:
                continue
            self._scheduled_scope_urls.add(url)
            self._scheduled_scope_count += 1
            yield scrapy.Request(
                url,
                callback=self.parse,
                meta={
                    "page_scope": scope,
                    "discovered_via": "sitemap",
                },
            )

    # ------------------------------------------------------------------
    # Link discovery
    # ------------------------------------------------------------------

    def _scoped_links(self, response) -> list[tuple[str, str, str]]:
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

        ordered: list[tuple[str, str, str]] = []
        for scope, _keywords in _SCOPES:
            if scope in best:
                ordered.append((best[scope][1], scope, "html_anchor"))
            if len(ordered) >= self.max_scoped_pages:
                break
        return ordered

    def _scoped_sitemap_links(
        self, locations: list[str], base_netloc: str
    ) -> list[tuple[str, str]]:
        if not self.follow_scoped_links or self.max_scoped_pages <= 0:
            return []
        per_scope: dict[str, list[tuple[tuple, str]]] = {}
        seen: set[str] = set()
        for raw_url in locations:
            safe_url = _sanitize_sitemap_url(raw_url)
            if not safe_url or safe_url in seen:
                continue
            seen.add(safe_url)
            parsed = urlparse(safe_url)
            if parsed.scheme not in ("http", "https"):
                continue
            if not _same_site(safe_url, base_netloc):
                continue
            path = parsed.path or "/"
            if path == "/" or _MEDIA_PATH_RE.search(path):
                continue
            path_tokens = _tokens(path)
            if path_tokens & _SKIP_PATH_TOKENS:
                continue
            scope = _classify_scope(path_tokens, set())
            if scope is None:
                continue
            keywords = dict(_SCOPES)[scope]
            query_keys = {
                str(key).casefold()
                for key, _value in parse_qsl(parsed.query, keep_blank_values=True)
            }
            provider_filter = bool(query_keys & {
                "secondaryfilter", "provider", "providers", "studio",
                "studios", "providercode", "studiocode",
            })
            score = (
                0 if (path_tokens & keywords) else 1,
                1 if provider_filter else 0,
                1 if (path_tokens & _LOW_PRIORITY_PATH_TOKENS) else 0,
                _path_scope_priority(path_tokens, scope),
                len(path_tokens),
                len(safe_url),
            )
            per_scope.setdefault(scope, []).append((score, safe_url))

        ordered: list[tuple[str, str]] = []
        used: set[str] = set()
        # Prefer one primary page per scope first, then one additional base
        # page per scope, then remaining provider-filter pages within budget.
        for scope, _keywords in _SCOPES:
            candidates = sorted(per_scope.get(scope) or [])
            for _score, url in candidates:
                if url in used:
                    continue
                ordered.append((url, scope))
                used.add(url)
                break
            if len(ordered) >= self.max_scoped_pages:
                return ordered
        for scope, _keywords in _SCOPES:
            candidates = sorted(per_scope.get(scope) or [])
            for _score, url in candidates:
                if url in used:
                    continue
                ordered.append((url, scope))
                used.add(url)
                break
            if len(ordered) >= self.max_scoped_pages:
                return ordered
        extras = []
        for scope, candidates in per_scope.items():
            for score, url in candidates:
                if url not in used:
                    extras.append((score, scope, url))
        for _score, scope, url in sorted(extras):
            if url in used:
                continue
            ordered.append((url, scope))
            used.add(url)
            if len(ordered) >= self.max_scoped_pages:
                break
        return ordered
