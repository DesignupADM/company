"""Export a Cloudflare/AWS-WAF session using Browserless BAP (BrowserQL).

Uses the `browserless-bap` SDK to open a hosted browser session that:
- routes traffic through your Webshare sticky proxy (so cf_clearance IP matches),
- loads the target page,
- optionally solves a CAPTCHA (--solve) or hands off to a human via an
  interactive live URL (--live) or waits for the challenge to clear (--auto),
- saves cookies (including cf_clearance / aws-waf-token), UA and fingerprint
  to session_store_data/<domain>.json for CloudflareSessionMiddleware.

Usage:
    export BROWSERLESS_TOKEN="your-api-token"

    python scripts/export_session_browserless.py \
      --target-url https://curatiofoundation.org/projects-publications/ \
      --proxy 'http://user:pass@38.154.185.97:6370' \
      --live --auto --wait-timeout 120

    # or let Browserless solve the challenge:
    python scripts/export_session_browserless.py \
      --target-url https://curatiofoundation.org/projects-publications/ \
      --proxy '...' --solve --solve-type cloudflare

Endpoint must end in /bql (e.g. wss://production-sfo.browserless.io/chromium/bql
or /stealth/bql for tougher sites).
"""

import argparse
import json
import os
import sys
import time
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from company_scrapers.session_store import normalize_domain  # noqa: E402

try:
    import browserless_bap.sync_api as bap
except ImportError:  # pragma: no cover
    bap = None

DEFAULT_ENDPOINT = "wss://production-sfo.browserless.io/chromium/bql"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
CHALLENGE_MARKERS = (
    "just a moment",
    "verify you are human",
    "attention required",
    "checking your browser",
    "javascript is disabled",
)


def _safe_eval(page, expression: str, default: str = "") -> str:
    try:
        val = page.evaluate(expression)
        if isinstance(val, dict):
            val = val.get("value", default)
        if val is None:
            return default
        return str(val).strip()
    except Exception:
        return default


def build_session(domain, cookies_list, ua, proxy, ttl_seconds, fingerprint):
    cookies = {}
    for c in cookies_list or []:
        if isinstance(c, dict):
            name = c.get("name")
            if name:
                cookies[name] = c.get("value", "")
    now = time.time()
    return {
        "domain": domain,
        "cookies": cookies,
        "user_agent": ua,
        "proxy": proxy or "",
        "fingerprint": fingerprint,
        "created_at": now,
        "expires_at": now + ttl_seconds,
    }


def main():
    parser = argparse.ArgumentParser(description="Export session using Browserless BAP")
    parser.add_argument("--target-url", required=True, help="Page URL to load")
    parser.add_argument("--domain", default=None, help="Session domain key (default: URL hostname)")
    parser.add_argument("--token", default=os.environ.get("BROWSERLESS_TOKEN"),
                        help="Browserless API token (or BROWSERLESS_TOKEN env)")
    parser.add_argument("--endpoint", default=os.environ.get("BROWSERLESS_ENDPOINT", DEFAULT_ENDPOINT),
                        help="Browserless BQL WebSocket endpoint (must end in /bql)")
    parser.add_argument("--proxy", default=None,
                        help="External sticky proxy URL for Browserless to use (http://user:pass@host:port)")
    parser.add_argument("--output-dir", default=os.path.join(ROOT, "session_store_data"))
    parser.add_argument("--ttl-seconds", type=int, default=86400)
    parser.add_argument("--timeout-ms", type=int, default=120000, help="Navigation timeout (ms)")
    parser.add_argument("--auto", action="store_true", help="Poll page title until challenge clears")
    parser.add_argument("--wait-timeout", type=int, default=120, help="Seconds to wait in --auto mode")
    parser.add_argument("--live", action="store_true",
                        help="Create an interactive live URL for a human to solve the challenge")
    parser.add_argument("--solve", action="store_true", help="Ask Browserless to solve the CAPTCHA")
    parser.add_argument("--solve-type", default="cloudflare",
                        help="CAPTCHA type for --solve (cloudflare, recaptcha, hcaptcha, amazonWaf, ...)")
    parser.add_argument("--solve-timeout-ms", type=int, default=60000)
    args = parser.parse_args()

    if bap is None:
        print("ERROR: browserless-bap is not installed. Run: pip install browserless-bap")
        return 2
    if not args.token:
        print("ERROR: missing Browserless token. Set BROWSERLESS_TOKEN or pass --token.")
        return 2
    if not args.endpoint.rstrip("/").endswith("/bql"):
        print("ERROR: BAP endpoint must end in /bql, e.g. wss://production-sfo.browserless.io/chromium/bql")
        return 2

    parsed = urlparse(args.target_url)
    domain = args.domain or (parsed.hostname or "")
    ua = DEFAULT_UA
    fingerprint = {
        "viewport": {"width": 1920, "height": 1080},
        "locale": "en-US",
        "timezone": "America/New_York",
        "platform": "Win32",
        "user_agent": ua,
    }
    os.makedirs(args.output_dir, exist_ok=True)

    print(f"Target:   {args.target_url}")
    print(f"Endpoint: {args.endpoint}")
    print(f"Proxy:    {'configured' if args.proxy else 'none'}")
    print(f"Domain:   {domain}")

    session = None
    with bap.Browserless.connect(browser_ws_endpoint=args.endpoint, token=args.token) as browser:
        with browser.page() as page:
            # Apply proxy BEFORE navigation so the exit IP matches the Scrapy crawl.
            if args.proxy:
                try:
                    page.proxy(server=args.proxy)
                    print("Proxy applied in Browserless session.")
                except Exception as e:
                    print(f"WARNING: page.proxy failed: {e}")

            try:
                page.set_user_agent(ua)
                page.set_viewport_size(width=1920, height=1080)
            except Exception as e:
                print(f"WARNING: could not set UA/viewport: {e}")

            page.goto(args.target_url, wait_until="load", timeout=args.timeout_ms)

            if args.solve:
                try:
                    res = page.solve(type=args.solve_type, timeout=args.solve_timeout_ms)
                    print(f"Solve result: {res}")
                except Exception as e:
                    print(f"WARNING: page.solve failed: {e}")

            live_url = None
            if args.live:
                try:
                    live = page.live_url(interactable=True)
                    live_url = live.get("liveURL") if isinstance(live, dict) else live
                    print("\nOpen this live URL in your browser and solve the challenge:")
                    print(live_url)
                    if not args.auto:
                        print("(Treat this URL as a secret — it controls the browser session.)\n")
                except Exception as e:
                    print(f"WARNING: live_url failed: {e}")

            if args.auto:
                deadline = time.time() + args.wait_timeout
                cleared = False
                while time.time() < deadline:
                    try:
                        title = (page.title() or "").strip().lower()
                    except Exception:
                        title = ""
                    if title and not any(m in title for m in CHALLENGE_MARKERS):
                        cleared = True
                        break
                    page.wait_for_timeout(1000)
                if not cleared:
                    print("Warning: challenge may not have cleared before timeout; exporting anyway.")
                else:
                    print(f"Challenge cleared. Title: {page.title()}")
            elif not args.solve:
                input(">>> Press ENTER after the challenge is solved and the real page is loaded... <<<\n")

            try:
                page.wait_for_timeout(1500)  # let cookies settle
            except Exception:
                pass

            cookies_list = page.cookies() or []
            fingerprint["locale"] = _safe_eval(page, "navigator.language", "en-US") or "en-US"
            fp_timezone = _safe_eval(
                page, "Intl.DateTimeFormat().resolvedOptions().timeZone", "America/New_York"
            )
            if fp_timezone:
                fingerprint["timezone"] = fp_timezone
            fp_platform = _safe_eval(page, "navigator.platform", "Win32")
            if fp_platform:
                fingerprint["platform"] = fp_platform

            session = build_session(domain, cookies_list, ua, args.proxy, args.ttl_seconds, fingerprint)

            try:
                print(f"Final title: {page.title()}")
            except Exception:
                pass

    out_path = os.path.join(args.output_dir, f"{normalize_domain(domain)}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(session, f, indent=2)
    print(f"Session exported to: {out_path}")
    print(f"cf_clearance present: {'cf_clearance' in session['cookies']}")
    print(f"Cookies saved: {len(session['cookies'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
