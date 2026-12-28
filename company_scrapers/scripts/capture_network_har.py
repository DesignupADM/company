"""Capture a full browser Network-tab style HAR using Playwright.

Unlike the Scrapy HAR capture extension (which only records requests made by
Scrapy itself), this drives a real Chromium browser and records every network
request the page makes (HTML, JS, CSS, images, fonts, XHR/fetch, etc.).

Usage:
    python scripts/capture_network_har.py \
        --url https://example.com --headless \
        --har-output har_captures/network_example.har
"""

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from company_scrapers.network_har import capture_network_har, normalize_domain  # noqa: E402


def load_session(session_path: str, url: str):
    """Load an exported session JSON; auto-detect from session_store_data if omitted."""
    from urllib.parse import urlparse

    host = urlparse(url).hostname or ""
    if not session_path:
        candidate = os.path.join(ROOT, "session_store_data", f"{normalize_domain(host)}.json")
        if os.path.exists(candidate):
            session_path = candidate
    if not session_path or not os.path.exists(session_path):
        return None
    try:
        with open(session_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        print(f"Using session: {session_path}")
        return data
    except Exception as e:
        print(f"Could not load session {session_path}: {e}", file=sys.stderr)
        return None


def main():
    parser = argparse.ArgumentParser(description="Capture full-page network HAR via Playwright")
    parser.add_argument("--backend", choices=["pydoll", "playwright"], default="playwright")
    parser.add_argument("--storage-state", help="Read a saved baseline storage state")
    parser.add_argument("--save-storage-state", help="Save private storage state after a successful capture")
    parser.add_argument("--url", required=True, help="Page URL to load")
    parser.add_argument("--har-output", default=None, help="Output .har file path")
    parser.add_argument("--html-output", default=None, help="Optional rendered HTML output path")
    parser.add_argument("--proxy", default=None, help="Sticky proxy URL (http://user:pass@host:port)")
    parser.add_argument("--session", default=None, help="Exported session JSON to apply cookies/UA")
    parser.add_argument("--headless", action="store_true", help="Run Chromium headless")
    parser.add_argument("--solve", action="store_true", help="Wait for ENTER so you can solve a challenge")
    parser.add_argument("--wait-until", default="load",
                        choices=["load", "domcontentloaded", "networkidle", "commit"])
    parser.add_argument("--wait-ms", type=int, default=3000,
                        help="Extra wait after load for deferred/lazy scripts (ms)")
    parser.add_argument("--scroll", action=argparse.BooleanOptionalAction, default=True,
                        help="Scroll the page to trigger lazy-loaded scripts (default: on)")
    parser.add_argument("--scroll-steps", type=int, default=3)
    parser.add_argument("--scroll-px", type=int, default=500)
    parser.add_argument("--timeout-ms", type=int, default=60000)
    parser.add_argument("--har-content", default="embed", choices=["embed", "attach", "omit"])
    parser.add_argument("--ignore-https-errors", action="store_true")
    args = parser.parse_args()

    from urllib.parse import urlparse

    host = urlparse(args.url).hostname or "page"
    base_name = normalize_domain(host)
    har_out = args.har_output or os.path.join(ROOT, "har_captures", f"network_{base_name}.har")
    html_out = args.html_output or os.path.join(ROOT, "har_captures", f"network_{base_name}.html")

    session = load_session(args.session, args.url)
    proxy_url = args.proxy or (os.environ.get("WEBSHARE_STICKY_PROXIES", "").split(",")[0].strip() or None)

    print(f"URL:    {args.url}")
    print(f"Proxy:  {'configured' if proxy_url else 'none'}")
    print(f"HAR:    {har_out}")
    print(f"HTML:   {html_out}")

    result = capture_network_har(
        url=args.url, backend=args.backend, state_path=args.storage_state,
        save_state_path=args.save_storage_state,
        har_path=har_out,
        html_path=html_out,
        proxy_url=proxy_url,
        session=session,
        headless=args.headless,
        solve=args.solve,
        wait_until=args.wait_until,
        wait_ms=args.wait_ms,
        scroll=args.scroll,
        scroll_steps=args.scroll_steps,
        scroll_px=args.scroll_px,
        timeout_ms=args.timeout_ms,
        har_content=args.har_content,
        ignore_https_errors=args.ignore_https_errors,
    )
    print(f"Rendered HTML saved: {html_out}")
    print(f"HAR captured {result['entries']} network requests: {result['types']}")
    if result.get("txt_path"):
        print(f"Request summary saved: {result['txt_path']}")


if __name__ == "__main__":
    main()
