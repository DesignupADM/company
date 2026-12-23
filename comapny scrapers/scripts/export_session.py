"""
Export a Cloudflare-compatible session using Playwright + a sticky proxy.

Run once per domain to produce a session record that the
CloudflareSessionMiddleware will reuse for all subsequent requests.

Usage:
    playwright install chromium   # one-time
    python scripts/export_session.py \
        --domain example.com \
        --proxy "http://user:pass@1.2.3.4:8080" \
        --target-url "https://example.com" \
        --output-dir ./session_store_data

What happens:
1. Playwright launches Chromium with the given sticky proxy.
2. Navigates to --target-url (a Cloudflare-protected page).
3. Prints instructions: complete the Cloudflare challenge, then press ENTER.
4. Saves cookies (including cf_clearance if set), navigator.userAgent,
   viewport, locale, timezone, platform and outbound proxy IP.
5. Writes <output-dir>/<normalized-domain>.json, which the
   CloudflareSessionMiddleware reads on future runs.
"""

import argparse
import json
import os
import time
from urllib.parse import unquote, urlencode, urlparse

import requests
from playwright.sync_api import sync_playwright


def _now_ts():
    return time.time()


def _proxy_for_playwright(proxy_url: str):
    """Playwright wants server without credentials; username/password separate."""
    u = urlparse(proxy_url)
    server = f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")
    cfg = {"server": server}
    if u.username:
        cfg["username"] = unquote(u.username)
    if u.password:
        cfg["password"] = unquote(u.password)
    return cfg


def _normalize_domain(domain: str) -> str:
    """Match session_store.normalize_domain so files are found by the middleware."""
    clean = domain.lower().replace("https://", "").replace("http://", "").replace("www.", "")
    return clean.replace("/", "_").replace(":", "_")


def _build_session_dict(domain, cookies_list, proxy_url, args, ua, viewport, locale, timezone, platform):
    """Construct the session dict that the middleware reads.

    Playwright's context.storage_state() returns cookies as a list of dicts,
    each with at least 'name' and 'value'.
    """
    cookies = {}
    for cookie in cookies_list or []:
        name = cookie.get("name")
        if name:
            cookies[name] = cookie.get("value", "")

    return {
        "domain": domain,
        "cookies": cookies,
        "user_agent": ua,
        "proxy": proxy_url or "",
        "fingerprint": {
            "viewport": viewport,
            "locale": locale,
            "timezone": timezone,
            "platform": platform,
            "user_agent": ua,
        },
        "created_at": _now_ts(),
        "expires_at": _now_ts() + args.ttl_seconds,
    }


def _get_outbound_ip(proxy_url: str) -> str:
    """Check the outbound IP *through the sticky proxy*."""
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    resp = requests.get("https://ifconfig.me/ip", proxies=proxies, timeout=15)
    resp.raise_for_status()
    return resp.text.strip()


def _build_browserless_cdp_url(endpoint: str, token: str, proxy_url: str = None,
                               stealth: bool = True, headless: bool = False,
                               timeout_ms: int = None) -> str:
    """Build a Browserless connectOverCDP URL with launch params.

    externalProxyServer routes the managed browser through our sticky proxy so
    the exported cf_clearance is bound to the same IP the Scrapy crawl uses.
    """
    params = {"token": token}
    if proxy_url:
        params["externalProxyServer"] = proxy_url
    if stealth:
        params["stealth"] = "true"
    params["headless"] = "true" if headless else "false"
    if timeout_ms:
        params["timeout"] = str(timeout_ms)
    sep = "&" if "?" in endpoint else "?"
    return f"{endpoint}{sep}{urlencode(params)}"


def main():
    parser = argparse.ArgumentParser(description="Export Cloudflare session via Playwright")
    parser.add_argument("--domain", required=True, help="Target domain (e.g. example.com)")
    parser.add_argument("--proxy", required=True, help="Sticky proxy URL (http://user:pass@ip:port)")
    parser.add_argument("--cdp-url", default=None,
                        help="Connect to a remote browser over CDP (e.g. Browserless wss://...?token=...). "
                             "If omitted and --browserless-token/BROWSERLESS_TOKEN is set, the URL is built automatically.")
    parser.add_argument("--browserless-token", default=os.environ.get("BROWSERLESS_TOKEN"),
                        help="Browserless API token (or BROWSERLESS_TOKEN env); enables connectOverCDP")
    parser.add_argument("--browserless-endpoint", default=os.environ.get(
                            "BROWSERLESS_ENDPOINT", "wss://production-sfo.browserless.io"),
                        help="Browserless CDP base URL (no /bql, no /playwright)")
    parser.add_argument("--browserless-stealth", action=argparse.BooleanOptionalAction, default=True,
                        help="Add stealth=true launch parameter (default on)")
    parser.add_argument("--browserless-timeout-ms", type=int, default=None,
                        help="Optional Browserless session timeout launch parameter (plan limits apply)")
    parser.add_argument("--target-url", required=True, help="Cloudflare-protected page to navigate to")
    parser.add_argument("--output-dir", default="./session_store_data", help="Directory to write session JSON")
    parser.add_argument("--ttl-seconds", type=int, default=86400, help="Session TTL in seconds (default 86400 = 24h)")
    parser.add_argument("--headless", action="store_true",
                        help="Launch Chromium headless (no GUI; interactive Turnstile usually fails)")
    parser.add_argument("--auto", action="store_true",
                        help="Do not wait for ENTER; auto-wait until the challenge page clears")
    parser.add_argument("--wait-timeout", type=int, default=60,
                        help="Max seconds to wait for challenge clearance in --auto mode")
    args = parser.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)

    print(f"\n=== Cloudflare Session Export ===")
    print(f"Domain: {args.domain}")
    print(f"Proxy:  {args.proxy}")
    print(f"Target: {args.target_url}")
    print(f"TTL:    {args.ttl_seconds // 3600} hours")
    print()
    print("Instructions:")
    print("  1. A browser window will open with the target URL.")
    print("  2. Complete the Cloudflare challenge (verify you are human).")
    print("  3. Once the page loads successfully (no challenge),")
    print("     press ENTER in this terminal to export the session.")
    print()

    cdp_url = args.cdp_url
    if not cdp_url and args.browserless_token:
        cdp_url = _build_browserless_cdp_url(
            args.browserless_endpoint,
            args.browserless_token,
            proxy_url=args.proxy,
            stealth=args.browserless_stealth,
            headless=args.headless,
            timeout_ms=args.browserless_timeout_ms,
        )
        print("Built Browserless connectOverCDP URL (token hidden).")

    with sync_playwright() as p:
        if cdp_url:
            print("Connecting to remote browser via CDP...")
            print("Proxy passed via externalProxyServer launch parameter; ensure it matches the Scrapy crawl proxy.")
            browser = p.chromium.connect_over_cdp(cdp_url)
            try:
                context = browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/124.0.0.0 Safari/537.36",
                    viewport={"width": 1920, "height": 1080},
                )
            except Exception:
                # Some CDP endpoints only expose the default context.
                context = browser.contexts[0]
        else:
            if not args.headless and not os.environ.get("DISPLAY"):
                print("ERROR: No X display available for a headed browser.")
                print("Run on a desktop machine, use `xvfb-run -a <cmd>` with VNC, or pass --headless / --cdp-url.")
                raise SystemExit(2)
            browser = p.chromium.launch(
                proxy=_proxy_for_playwright(args.proxy),
                headless=args.headless,
            )
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
            )

        page = context.new_page()
        page.goto(args.target_url, wait_until="networkidle")

        if args.auto:
            deadline = time.time() + args.wait_timeout
            cleared = False
            while time.time() < deadline:
                try:
                    title = (page.title() or "").strip().lower()
                except Exception:
                    title = ""
                challenge_markers = (
                    "just a moment",
                    "verify you are human",
                    "attention required",
                    "checking your browser",
                )
                if title and not any(m in title for m in challenge_markers):
                    page.wait_for_timeout(1500)  # let cookies settle
                    cleared = True
                    break
                page.wait_for_timeout(1000)
            if not cleared:
                print("Warning: challenge may not have cleared before timeout; exporting anyway.")
        else:
            input(">>> After solving the Cloudflare challenge, press ENTER in this terminal... <<<\n")

        # Capture state after the challenge is resolved
        storage_state = context.storage_state()
        ua = page.evaluate("() => navigator.userAgent")
        viewport = page.viewport_size or {}
        locale = page.evaluate("() => navigator.language")
        timezone = page.evaluate("() => Intl.DateTimeFormat().resolvedOptions().timeZone")
        platform = page.evaluate("() => navigator.platform")

        session_dict = _build_session_dict(
            domain=args.domain,
            cookies_list=storage_state.get("cookies", []),
            proxy_url=args.proxy,
            args=args,
            ua=ua,
            viewport=viewport,
            locale=locale,
            timezone=timezone,
            platform=platform,
        )

        safe_domain = _normalize_domain(args.domain)
        out_path = os.path.join(args.output_dir, f"{safe_domain}.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(session_dict, f, indent=2)

        print(f"\nSession exported to: {out_path}")
        print(f"   cf_clearance present: {'cf_clearance' in session_dict.get('cookies', {})}")
        print(f"   User-Agent length: {len(session_dict.get('user_agent', ''))}")

        # Record the proxy's outbound IP (useful for debugging sticky IP issues)
        try:
            outbound_ip = _get_outbound_ip(args.proxy)
            ip_path = os.path.join(args.output_dir, f"{safe_domain}_ip.txt")
            with open(ip_path, "w", encoding="utf-8") as f:
                f.write(outbound_ip)
            print(f"   Outbound IP (via proxy) recorded in: {ip_path}")
        except Exception as e:
            print(f"   Could not determine outbound IP via proxy: {e}")

        browser.close()


if __name__ == "__main__":
    main()
