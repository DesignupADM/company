"""Tech stack analyzer — identifies technologies from HAR + HTML + JS signals.

Matches known patterns against:
- HAR request/response headers (e.g., server, X-Powered-By, Set-Cookie)
- HTML <script> src attributes and inline script content
- HTML <link> rel stylesheet attributes
- HTML meta generator/description/keywords
- JSON-LD structured data
- Common CDN and framework fingerprints
"""
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Set
from urllib.parse import urlsplit


TECH_FINGERPRINTS: Dict[str, List[re.Pattern]] = {
    # Web servers
    "apache": [re.compile(r"Apache", re.I), re.compile(r"^Apache$", re.I)],
    "nginx": [re.compile(r"nginx", re.I), re.compile(r"^nginx/$", re.I)],
    "iis": [re.compile(r"Microsoft-IIS", re.I), re.compile(r"^IIS$", re.I)],
    "cloudflare": [re.compile(r"cloudflare", re.I), re.compile(r"cf-ray", re.I)],
    "fastly": [
        re.compile(r"^x-fs-cd$", re.I),
        re.compile(r"^x-fastly-", re.I),
        re.compile(r"^fastly$", re.I),
    ],
    "varnish": [re.compile(r"varnish", re.I)],

    # Frameworks
    "react": [re.compile(r"react", re.I), re.compile(r"__reactProps__", re.I), re.compile(r"__NEXT_DATA__", re.I)],
    "nextjs": [re.compile(r"next.js", re.I), re.compile(r"_next/", re.I), re.compile(r"next-data:", re.I)],
    "sveltekit": [
        re.compile(r"/_app/immutable/", re.I),
        re.compile(r"\b__sveltekit\b", re.I),
    ],
    "vue": [re.compile(r"\bvue(?:\.runtime|\.global)?(?:\.min)?\.js\b|__VUE_APP__|data-v-app", re.I), re.compile(r"__vue__", re.I)],
    "angular": [re.compile(r"angular", re.I), re.compile(r"ng-version", re.I)],
    "django": [re.compile(r"Django", re.I), re.compile(r"csrftoken", re.I), re.compile(r"django/", re.I)],
    "flask": [re.compile(r"Flask", re.I), re.compile(r"Werkzeug", re.I)],
    "fastapi": [re.compile(r"FastAPI", re.I)],

    # JS libraries
    "jquery": [re.compile(r"jquery", re.I)],
    "lodash": [re.compile(r"lodash", re.I)],
    "weglot": [re.compile(r"cdn\.weglot\.com|weglot\.min\.js", re.I)],
    "trustpilot": [re.compile(r"trustpilot\.com/", re.I)],
    "contentsquare": [re.compile(r"contentsquare\.net/|contentsquare", re.I)],
    "webflow": [re.compile(r"website-files\.com/|webflow\.", re.I)],
    "finsweet": [re.compile(r"@finsweet/|finsweet", re.I)],
    "gsap": [re.compile(r"gsap(?:@|\.min\.js|/gsap)", re.I)],
    "lenis": [re.compile(r"studio-freight/lenis|lenis\.min\.js", re.I)],
    "splide": [re.compile(r"@splidejs/|splide\.min\.js", re.I)],
    "showdown": [re.compile(r"showdown(?:@|\.min\.js)", re.I)],
    "web-vitals": [re.compile(r"web-vitals", re.I)],
    "video.js": [re.compile(r"vjs\.zencdn\.net|video\.min\.js", re.I)],
    "google-maps": [re.compile(r"maps\.googleapis?\.com/|maps/api/js", re.I)],
    "bootstrap": [re.compile(r"bootstrap(?:-[\d.]+)?(?:\.min)?\.(?:js|css)", re.I)],
    "font-awesome": [re.compile(r"fontawesome(?:-[\d.]+)?(?:\.min)?\.css", re.I)],
    "comm100": [re.compile(r"comm100", re.I)],
    "piwik-pro": [re.compile(r"piwik\.pro|piwikpro", re.I)],
    "maze": [re.compile(r"maze\.co/|maze-universal-loader|mazeUniversalSnippet", re.I)],
    "datadog": [re.compile(r"datadoghq-browser-agent\.com|datadog-rum|datadog-logs", re.I)],
    "site-scout": [re.compile(r"sitescout\.com", re.I)],
    "amazon-cloudfront": [re.compile(r"cloudfront\.net", re.I)],
    "onetrust": [
        re.compile(r"onetrust\.com|onetrust|optanon|cookielaw\.org", re.I),
    ],
    "new-relic": [
        re.compile(r"newrelic\.com|newrelic|bam\.nr-data\.net|nr-data\.net|\bNREUM\b", re.I),
    ],
    "survicate": [re.compile(r"survicate\.com|survicate", re.I)],

    # CDNs
    "cloudflare-cdn": [re.compile(r"cloudflare", re.I)],
    "gstatic": [re.compile(r"gstatic\.net", re.I)],
    "ajaxcdn": [re.compile(r"ajax\.googleapis\.com", re.I)],
    "jsdelivr": [re.compile(r"cdn\.jsdelivr\.net", re.I)],
    "unpkg": [re.compile(r"unpkg\.com", re.I)],
}

# Explicit HTML attribute markers, scanned locally but never stored verbatim.
HTML_MARKER_PATTERNS: Dict[str, List[re.Pattern]] = {
    "angular": [
        re.compile(r"\bng-version\s*=", re.I),
        re.compile(r"\b_nghost-[a-z0-9-]+", re.I),
    ],
    "react": [
        re.compile(r"__reactProps__|data-reactroot", re.I),
    ],
    "nextjs": [
        re.compile(r"__NEXT_DATA__", re.I),
    ],
    "vue": [
        re.compile(r"\bdata-v-[0-9a-f]{6,}", re.I),
    ],
    "sveltekit": [
        re.compile(r"/_app/immutable/", re.I),
        re.compile(r"\b__sveltekit\b", re.I),
    ],
    "fastly-bot-protection": [
        re.compile(r"/_fs-ch-[a-z0-9]+/", re.I),
    ],
    "fingerprint": [
        re.compile(r"fpcdn\.io|fptls\.com|fpjs\.io", re.I),
    ],
}

# Request-path fingerprints extracted from HAR URLs without storing raw URLs.
HAR_URL_FINGERPRINTS: Dict[str, List[tuple]] = {
    "module-federation": [
        ("remoteEntry.mjs", re.compile(r"/remoteentry\.mjs$", re.I)),
        ("__federation_expose_", re.compile(r"/__federation_expose_", re.I)),
    ],
    "ngrx": [
        ("node_modules_ngrx_", re.compile(r"/node_modules_ngrx_", re.I)),
        ("libs_ngrx-", re.compile(r"/libs_ngrx-", re.I)),
    ],
    "rtk-query": [
        ("rtk-query", re.compile(r"rtk-query", re.I)),
    ],
    "lottie": [
        ("lottie-web", re.compile(r"lottie-web", re.I)),
        ("assets/animations/lottie/", re.compile(r"/assets/animations/lottie/", re.I)),
    ],
    "swiper": [
        ("node_modules_swiper_", re.compile(r"/node_modules_swiper_", re.I)),
    ],
    "twitch": [
        ("twitch/live-buttons", re.compile(r"/twitch/live-buttons/?$", re.I)),
    ],
    "angular": [
        ("node_modules_angular_", re.compile(r"/node_modules_angular_", re.I)),
    ],
    "web-vitals": [
        ("web-vitals", re.compile(r"web-vitals", re.I)),
    ],
    "sveltekit": [
        ("_app/immutable/", re.compile(r"/_app/immutable/", re.I)),
    ],
    "fastly-bot-protection": [
        ("_fs-ch-", re.compile(r"/_fs-ch-", re.I)),
    ],
}

# Fastly edge anycast ranges observed for the origin (A / AAAA answers).
FASTLY_IP_PREFIXES = ("151.101.", "2a04:4e42:")


def _har_server_ips(har_data: Any) -> List[str]:
    if not isinstance(har_data, dict):
        return []
    log = har_data.get("log")
    if isinstance(log, dict) and isinstance(log.get("entries"), list):
        entries = log["entries"]
    elif "request" in har_data or "response" in har_data:
        entries = [har_data]
    else:
        entries = []
    ips: List[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ip = entry.get("serverIPAddress")
        if isinstance(ip, str) and ip:
            ips.append(ip)
    return ips


def _har_request_urls(har_data: Any) -> List[str]:
    if not isinstance(har_data, dict):
        return []
    log = har_data.get("log")
    if isinstance(log, dict) and isinstance(log.get("entries"), list):
        entries = log["entries"]
    elif "request" in har_data or "response" in har_data:
        entries = [har_data]
    else:
        entries = []
    urls: List[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        request = entry.get("request")
        if isinstance(request, dict) and isinstance(request.get("url"), str):
            urls.append(request["url"])
    return urls


def _load_har(har_path: Path) -> dict:
    """Load a HAR file, returning the parsed JSON dict."""
    with open(har_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _load_html(html_path: Path) -> str:
    """Load raw HTML text from a .html capture file."""
    with open(html_path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


def _extract_scripts(html: str) -> List[str]:
    """Extract external script src URLs (never store the full HTML document)."""
    scripts = []
    for m in re.finditer(r'<script[^>]+src="([^"]+)"', html, re.I):
        scripts.append(m.group(1))
    for m in re.finditer(r"<script[^>]+src='([^']+)'", html, re.I):
        scripts.append(m.group(1))
    return scripts


def _extract_inline_scripts(html: str) -> List[str]:
    """Extract inline script bodies for local fingerprint matching only."""
    scripts = []
    for m in re.finditer(
        r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.I | re.DOTALL
    ):
        body = m.group(1)
        if body.strip():
            scripts.append(body)
    return scripts


def _extract_stylesheets(html: str) -> List[str]:
    """Extract href URLs from <link> stylesheet tags (attribute order agnostic)."""
    stylesheets = []
    for tag in re.finditer(r"<link\b[^>]*>", html, re.I):
        attrs = {
            key.lower(): value
            for key, value in re.findall(
                r'([a-zA-Z0-9_:-]+)\s*=\s*["\']([^"\']*)["\']',
                tag.group(0),
                re.S,
            )
        }
        rel = attrs.get("rel", "").lower()
        href = attrs.get("href", "").strip()
        if "stylesheet" in rel and href:
            stylesheets.append(href)
    return stylesheets


def _extract_meta(html: str) -> Dict[str, str]:
    """Extract meta tags (generator, description, keywords)."""
    meta: Dict[str, str] = {}
    for m in re.finditer(
        r'<meta[^>]+name="generator"[^>]*content="([^"]*)"', html, re.I
    ):
        meta["generator"] = m.group(1)
    for m in re.finditer(
        r'<meta[^>]+name="description"[^>]*content="([^"]*)"', html, re.I
    ):
        meta["description"] = m.group(1)
    for m in re.finditer(
        r'<meta[^>]+name="keywords"[^>]*content="([^"]*)"', html, re.I
    ):
        meta["keywords"] = m.group(1)
    return meta


def _extract_json_ld(html: str) -> List[dict]:
    """Extract JSON-LD structured data blocks."""
    scripts = []
    for m in re.finditer(
        r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', html, re.I | re.DOTALL
    ):
        scripts.append(m.group(1))
    results = []
    for s in scripts:
        try:
            results.append(json.loads(s))
        except Exception:
            pass
    return results


def _check_har_headers(har_data: dict) -> Dict[str, str]:
    """Extract header key-value pairs from a HAR file."""
    headers_dict: Dict[str, str] = {}
    if not isinstance(har_data, dict):
        return headers_dict
    log = har_data.get("log")
    if isinstance(log, dict):
        entries = log.get("entries", [])
    elif "response" in har_data or "request" in har_data:
        # HarCaptureExtension stores one HAR entry per file.
        entries = [har_data]
    else:
        entries = []
    if not isinstance(entries, list):
        return headers_dict
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        resp = entry.get("response", {}) or {}
        h = resp.get("headers", []) if isinstance(resp, dict) else []
        if not isinstance(h, list):
            continue
        for hh in h:
            if not isinstance(hh, dict):
                continue
            name = hh.get("name", "").lower()
            value = hh.get("value", "")
            if name:
                headers_dict[name] = str(value)
    return headers_dict


def analyze(raw_dir: Path) -> Dict[str, Any]:
    """Analyze raw tech-stack signals from the given raw directory.

    Looks for:
    - HAR files (*.har) → headers
    - HTML files (*.html) → scripts, styles, meta, JSON-LD
    - Returns a dict of detected technologies and signals.
    """
    results: Dict[str, Any] = {
        "detected_technologies": [],
        "signals": {},
    }

    # Collect all HAR and HTML files
    har_files: List[Path] = sorted(raw_dir.glob("*.har"))
    html_files: List[Path] = sorted(raw_dir.glob("*.html"))

    # Analyze HAR headers
    for har_path in har_files:
        try:
            har_data = _load_har(har_path)
            headers = _check_har_headers(har_data)
            results["signals"].setdefault("har_headers", {}).update(headers)
            for tech, patterns in TECH_FINGERPRINTS.items():
                for pattern in patterns:
                    for name, value in headers.items():
                        if pattern.search(value) or pattern.search(name):
                            if tech not in results["detected_technologies"]:
                                results["detected_technologies"].append(tech)
                            results["signals"].setdefault(tech, []).append(
                                {"source": "har_header", "name": name, "value": value}
                            )
            for url in _har_request_urls(har_data):
                try:
                    path = urlsplit(url).path or "/"
                except ValueError:
                    continue
                for tech, patterns in HAR_URL_FINGERPRINTS.items():
                    for label, pattern in patterns:
                        if not pattern.search(path):
                            continue
                        if tech not in results["detected_technologies"]:
                            results["detected_technologies"].append(tech)
                        marker = {"source": "har_url", "marker": label}
                        entries = results["signals"].setdefault(tech, [])
                        if marker not in entries:
                            entries.append(marker)
                # Vendor hosts/domains in network requests (e.g. OneTrust,
                # New Relic, Survicate). Store only a generic marker, never URL.
                for tech, patterns in TECH_FINGERPRINTS.items():
                    if not any(pattern.search(url) for pattern in patterns):
                        continue
                    if tech not in results["detected_technologies"]:
                        results["detected_technologies"].append(tech)
                    marker = {"source": "har_url", "marker": "request_url_match"}
                    entries = results["signals"].setdefault(tech, [])
                    if marker not in entries:
                        entries.append(marker)
            for address in _har_server_ips(har_data):
                lowered = address.lower()
                if not any(lowered.startswith(prefix) for prefix in FASTLY_IP_PREFIXES):
                    continue
                if "fastly" not in results["detected_technologies"]:
                    results["detected_technologies"].append("fastly")
                marker = {"source": "har_server_ip", "marker": "fastly_ip_range"}
                entries = results["signals"].setdefault("fastly", [])
                if marker not in entries:
                    entries.append(marker)
        except Exception as e:
            results["signals"]["har_error"] = str(e)

    # Analyze HTML files
    for html_path in html_files:
        try:
            html = _load_html(html_path)
            # Scripts
            scripts = _extract_scripts(html)
            inline_scripts = _extract_inline_scripts(html)
            results["signals"]["html_scripts"] = scripts[:100]
            for tech, patterns in TECH_FINGERPRINTS.items():
                matched = []
                for pattern in patterns:
                    matched.extend(
                        script[:500] for script in scripts if pattern.search(script)
                    )
                    if any(pattern.search(script) for script in inline_scripts):
                        matched.append("inline_script")
                if matched:
                    matched = list(dict.fromkeys(matched))[:20]
                    if tech not in results["detected_technologies"]:
                        results["detected_technologies"].append(tech)
                    results["signals"].setdefault(tech, []).append(
                        {"source": "html_script", "matches": matched}
                    )

            # Explicit framework attributes in rendered markup.
            for tech, marker_patterns in HTML_MARKER_PATTERNS.items():
                if any(pattern.search(html) for pattern in marker_patterns):
                    if tech not in results["detected_technologies"]:
                        results["detected_technologies"].append(tech)
                    results["signals"].setdefault(tech, []).append(
                        {"source": "html_marker", "matches": ["html_marker"]}
                    )

            # Stylesheets
            stylesheets = _extract_stylesheets(html)
            if stylesheets:
                results["signals"]["html_stylesheets"] = stylesheets
                for tech, patterns in TECH_FINGERPRINTS.items():
                    matched = []
                    for pattern in patterns:
                        matched.extend(
                            stylesheet[:500]
                            for stylesheet in stylesheets
                            if pattern.search(stylesheet)
                        )
                    if matched:
                        matched = list(dict.fromkeys(matched))[:20]
                        if tech not in results["detected_technologies"]:
                            results["detected_technologies"].append(tech)
                        results["signals"].setdefault(tech, []).append(
                            {"source": "html_stylesheet", "matches": matched}
                        )

            # Meta tags
            meta = _extract_meta(html)
            results["signals"]["html_meta"] = meta
            for tech, patterns in TECH_FINGERPRINTS.items():
                for key, value in meta.items():
                    for pattern in patterns:
                        if pattern.search(value):
                            if tech not in results["detected_technologies"]:
                                results["detected_technologies"].append(tech)
                            results["signals"].setdefault(tech, []).append(
                                {"source": "html_meta", "key": key, "value": value}
                            )

            # JSON-LD
            json_ld = _extract_json_ld(html)
            if json_ld:
                results["signals"]["html_json_ld"] = json_ld
                # Check JSON-LD for framework signals
                json_text = json.dumps(json_ld).lower()
                for tech, patterns in TECH_FINGERPRINTS.items():
                    for pattern in patterns:
                        if pattern.search(json_text):
                            if tech not in results["detected_technologies"]:
                                results["detected_technologies"].append(tech)
                            results["signals"].setdefault(tech, []).append(
                                {"source": "json_ld", "matches": json_ld}
                            )

        except Exception as e:
            results["signals"]["html_error"] = str(e)

    # Deduplicate and sort
    detected = sorted(set(results["detected_technologies"]))
    results["detected_technologies"] = detected

    return results
