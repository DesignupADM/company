"""SEO content analyzer — titles, H1s, meta, structured data (JSON-LD).

Analyzes HTML capture files (.html) and extracts SEO-relevant signals:
- Page title
- H1-H6 headings
- Meta description, keywords, viewport
- Open Graph tags
- Twitter Cards
- JSON-LD structured data
"""
import json
import re
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlsplit

_IGNORED_PROFILE_DOMAINS = (
    "facebook.com", "instagram.com", "linkedin.com", "youtube.com",
    "twitter.com", "x.com", "tiktok.com", "pinterest.com", "t.me",
    "telegram.me", "wa.me", "whatsapp.com", "hirehive.com",
)


def _strip_tags(text: str) -> str:
    """Remove HTML tags and entities from text."""
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&[a-zA-Z]+;", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _extract_heading_level(html: str, level: int) -> List[Dict[str, str]]:
    """Extract <hN> headings from HTML."""
    headings: List[Dict[str, str]] = []
    pattern = rf"<h{level}[^>]*>(.*?)</h{level}>"
    for m in re.finditer(pattern, html, re.I | re.DOTALL):
        content = _strip_tags(m.group(1))
        if content:
            headings.append({"level": level, "text": content.strip()})
    return headings


def _extract_meta_content(html: str, name_or_property: str) -> List[Dict[str, str]]:
    """Extract meta tags by name or property attribute."""
    results: List[Dict[str, str]] = []
    # name attribute
    for m in re.finditer(
        rf'<meta[^>]+(?:name)="([^"]*)"[^>]*content="([^"]*)"', html, re.I
    ):
        if m.group(1).lower() == name_or_property.lower():
            results.append({"name": m.group(1), "content": m.group(2)})
    # property attribute (og:, twitter:)
    for m in re.finditer(
        rf'<meta[^>]+(?:property)="([^"]*)"[^>]*content="([^"]*)"', html, re.I
    ):
        if m.group(1).lower().startswith(name_or_property.lower()):
            results.append({"property": m.group(1), "content": m.group(2)})
    return results


def _host(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return (urlsplit(text).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _domain_matches(declared: str, expected: str) -> bool:
    declared = str(declared or "").lower().rstrip(".").removeprefix("www.")
    expected = str(expected or "").lower().rstrip(".").removeprefix("www.")
    if not declared or not expected:
        return True
    return (
        declared == expected
        or declared.endswith("." + expected)
        or expected.endswith("." + declared)
    )


def _iter_json_ld_urls(value: Any) -> List[str]:
    urls: List[str] = []
    if isinstance(value, list):
        for item in value:
            urls.extend(_iter_json_ld_urls(item))
    elif isinstance(value, dict):
        for key in ("url", "logo"):
            item = value.get(key)
            if isinstance(item, str) and item.startswith(("http://", "https://")):
                urls.append(item)
            elif isinstance(item, list):
                urls.extend(
                    str(sub) for sub in item
                    if isinstance(sub, str) and sub.startswith(("http://", "https://"))
                )
        for key in ("@graph", "mainEntity", "publisher", "parentOrganization"):
            if key in value:
                urls.extend(_iter_json_ld_urls(value[key]))
    return urls


def analyze(raw_dir: Path) -> Dict[str, Any]:
    """Analyze SEO content from raw HTML captures.

    Looks for:
    - HTML files (*.html) → titles, headings, meta tags, OG, Twitter, JSON-LD
    - Returns a dict of SEO signals per file.
    """
    results: Dict[str, Any] = {
        "page_title": "",
        "headings": {},  # {level: [text, ...]}
        "meta": {},
        "og_tags": {},
        "twitter_cards": {},
        "json_ld": [],
        "domain_mismatches": [],
        "warnings": [],
    }
    expected_domain = Path(raw_dir).parent.name.lower().rstrip(".")

    html_files = sorted(raw_dir.glob("*.html"))

    for html_path in html_files:
        try:
            with open(html_path, "r", encoding="utf-8", errors="ignore") as f:
                html = f.read()

            def add_mismatch(field: str, raw_value: Any) -> None:
                declared_host = _host(raw_value)
                if not declared_host:
                    return
                if _domain_matches(declared_host, expected_domain):
                    return
                bare = declared_host[4:] if declared_host.startswith("www.") else declared_host
                if any(
                    bare == ignored or bare.endswith("." + ignored)
                    for ignored in _IGNORED_PROFILE_DOMAINS
                ):
                    return
                entry = {
                    "page_file": html_path.name,
                    "field": field,
                    "expected_domain": expected_domain,
                    "declared_domain": declared_host,
                    "mismatch_type": "seo_domain_mismatch",
                }
                if entry not in results["domain_mismatches"]:
                    results["domain_mismatches"].append(entry)

            for m in re.finditer(
                r'<link\b[^>]*rel=["\']canonical["\'][^>]*href=["\']([^"\']+)["\'][^>]*>',
                html, re.I,
            ):
                add_mismatch("canonical", m.group(1))
            for m in re.finditer(
                r'<meta\b[^>]*property=["\']og:url["\'][^>]*content=["\']([^"\']+)["\'][^>]*>',
                html, re.I,
            ):
                add_mismatch("og:url", m.group(1))

            # Page title
            title_m = re.search(r"<title>(.*?)</title>", html, re.I | re.DOTALL)
            if title_m:
                title_text = _strip_tags(title_m.group(1))
                if not results["page_title"]:
                    results["page_title"] = title_text.strip()

            # Headings H1-H6
            for level in range(1, 7):
                headings = _extract_heading_level(html, level)
                if headings:
                    key = f"h{level}"
                    if key not in results["headings"]:
                        results["headings"][key] = []
                    results["headings"][key].extend([h["text"] for h in headings])

            # Meta tags
            meta = _extract_meta_content(html, "description")
            if meta:
                results["meta"]["description"] = meta[0]["content"]

            keywords = _extract_meta_content(html, "keywords")
            if keywords:
                results["meta"]["keywords"] = [k["content"] for k in keywords]

            # Open Graph tags
            og = _extract_meta_content(html, "og:")
            if og:
                results["og_tags"] = {og[0]["property"]: og[0]["content"]}

            # Twitter Cards
            twitter = _extract_meta_content(html, "twitter:")
            if twitter:
                results["twitter_cards"] = {tw["property"]: tw["content"] for tw in twitter}

            # JSON-LD
            for m in re.finditer(
                r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',
                html,
                re.I | re.DOTALL,
            ):
                try:
                    ld = json.loads(m.group(1))
                    results["json_ld"].append(ld)
                    for url in _iter_json_ld_urls(ld):
                        add_mismatch("json_ld.url", url)
                except Exception:
                    pass

        except Exception as e:
            results.setdefault("_errors", []).append(str(e))

    if results["domain_mismatches"]:
        results["warnings"] = ["seo_domain_mismatch"]
    return results
