"""Browserless helpers.

Primary fallback: `browser_fetch` opens the page in a real Browserless-hosted
browser (BAP / BrowserQL SDK), solves Cloudflare Turnstile if needed, and
returns the rendered HTML so the Scrapy spider can continue parsing normally.
No Webshare proxy is applied to this fallback (uses Browserless's own IP).

`smart_scrape` (Browserless /smart-scrape REST endpoint) is kept as an
optional older helper but is not used by the default middleware fallback.
"""

import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

from .network_har import har_to_txt

logger = logging.getLogger(__name__)

CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "verify you are human",
    "attention required",
    "checking your browser",
    "javascript is disabled",
)


def _bql_endpoint(endpoint: str) -> str:
    endpoint = (endpoint or "wss://production-sfo.browserless.io/chromium/bql").strip()
    if endpoint.startswith("https://"):
        endpoint = "wss://" + endpoint[len("https://"):]
    elif endpoint.startswith("http://"):
        endpoint = "ws://" + endpoint[len("http://"):]
    elif "://" not in endpoint:
        endpoint = "wss://" + endpoint
    u = urlparse(endpoint)
    path = u.path.rstrip("/")
    if not path.endswith("/bql"):
        path = "/chromium/bql"
    return f"{u.scheme}://{u.netloc}{path}"


def _is_challenge_title(title: str) -> bool:
    t = (title or "").strip().lower()
    return bool(t) and any(m in t for m in CHALLENGE_TITLE_MARKERS)


def _page_title(page) -> str:
    try:
        return (page.title() or "").strip()
    except Exception:
        return ""


def _run_outside_event_loop(fn):
    """Run *fn* in a fresh thread if the current thread has a running asyncio loop.

    browserless-bap's sync API refuses to run inside an active asyncio loop, but
    Scrapy 2.20 executes downloader middleware inside one. A worker thread has
    no loop, so the sync BAP SDK works there.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return fn()

    result = {}

    def _target():
        try:
            result["value"] = fn()
        except BaseException as e:  # propagate to caller thread
            result["error"] = e

    t = threading.Thread(target=_target, name="browserless-fetch", daemon=True)
    t.start()
    t.join()
    if "error" in result:
        raise result["error"]
    return result["value"]


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _events_to_har(
    events: list, url: str, title: str, html: str, final_url: str = None
) -> dict:
    """Build a HAR 1.2 document from BAP response events."""
    entries = []
    for e in events:
        ev_url = e.get("url", "")
        status = e.get("status", 0)
        etype = e.get("type", "other")
        headers = e.get("headers") or []
        ctype = ""
        content_length = 0
        redirect_url = ""
        for h in headers:
            if not isinstance(h, dict):
                continue
            name = str(h.get("name", "")).lower()
            value = h.get("value", "")
            if name == "content-type":
                ctype = value
            elif name == "location" and value and not redirect_url:
                redirect_url = str(value)
            elif name == "content-length":
                try:
                    content_length = int(value or 0)
                except Exception:
                    content_length = 0
        body_text = ""
        size = content_length
        # Only the main document body is available from BAP; embed it on the
        # initial or final document URL (challenge solves may redirect).
        if (
            etype == "document"
            and status == 200
            and html
            and ev_url in {url, final_url or url}
        ):
            body_text = html
            size = len(html)
        entries.append({
            "pageref": "page_1",
            "startedDateTime": _utc_iso(),
            "request": {
                "method": e.get("method", "GET"),
                "url": ev_url,
                "httpVersion": "HTTP/1.1",
                "headers": [],
                "queryString": [],
                "cookies": [],
                "postData": {"mimeType": "", "text": ""},
            },
            "response": {
                "httpVersion": "HTTP/1.1",
                "status": status,
                "statusText": "",
                "headers": headers,
                "content": {"size": size, "mimeType": ctype, "text": body_text},
                "cookies": [],
                "redirectURL": redirect_url,
                "headersSize": -1,
                "bodySize": size,
            },
            "cache": {},
            "timings": {"blocked": 0, "dns": 0, "connect": 0, "send": 0, "wait": 0, "receive": 0},
            "_resourceType": etype,
        })
    return {
        "log": {
            "version": "1.2",
            "creator": {"name": "ScrapyHAR-BrowserlessBAP", "version": "1.0.0"},
            "pages": [{
                "id": "page_1",
                "startedDateTime": _utc_iso(),
                "title": title,
                "url": url,
                "hits": 1,
            }],
            "entries": entries,
        }
    }


def _write_bap_har(events, url, title, html, har_path, html_path=None, final_url=None):
    os.makedirs(os.path.dirname(os.path.abspath(har_path)), exist_ok=True)
    if html_path and html:
        os.makedirs(os.path.dirname(os.path.abspath(html_path)), exist_ok=True)
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html)
    har = _events_to_har(events, url, title, html, final_url=final_url)
    with open(har_path, "w", encoding="utf-8") as f:
        json.dump(har, f, indent=2, default=str)
    txt_path = har_to_txt(har_path)
    logger.info(
        "Browserless BAP HAR captured: %d entries -> %s (txt: %s)",
        len(har["log"]["entries"]), har_path, txt_path,
    )
    return {
        "har_path": har_path,
        "html_path": html_path,
        "txt_path": txt_path,
        "entries": len(har["log"]["entries"]),
    }


def _browser_fetch_impl(
    url: str,
    token: str,
    endpoint: str,
    fetch_timeout_ms: int,
    solve_type: str,
    solve_timeout_ms: int,
    wait_timeout: int,
    solve: bool,
    har_path: str = None,
    html_path: str = None,
    har_timeout_ms: int = 120000,
    har_wait_ms: int = 3000,
) -> dict:
    try:
        import browserless_bap.sync_api as bap
    except ImportError as e:  # pragma: no cover
        raise RuntimeError("browserless-bap is not installed") from e

    bql = _bql_endpoint(endpoint)
    events = []
    network_har = None
    with bap.Browserless.connect(browser_ws_endpoint=bql, token=token) as browser:
        with browser.page() as page:
            page.on("response", lambda e: events.append(e))
            page.goto(url, wait_until="load", timeout=fetch_timeout_ms)
            title = _page_title(page)
            logger.info("Browserless browser loaded %s (title=%r)", url, title)

            solve_result = None
            if solve and _is_challenge_title(title):
                logger.info("Challenge detected in Browserless browser; solving (%s)", solve_type)
                solve_result = page.solve(type=solve_type, timeout=solve_timeout_ms)
                if isinstance(solve_result, dict):
                    log_summary = {k: v for k, v in solve_result.items() if k != "token"}
                else:
                    log_summary = solve_result
                logger.info("Browserless solve result: %s", log_summary)

            deadline = time.time() + wait_timeout
            while time.time() < deadline:
                title = _page_title(page)
                if not _is_challenge_title(title):
                    break
                page.wait_for_timeout(1000)

            title = _page_title(page)
            if _is_challenge_title(title):
                raise RuntimeError(f"Challenge not cleared in Browserless browser (title={title!r})")

            # After solving, the browser has navigated to the real page. Let
            # its network activity settle and trigger lazy loads; the response
            # events collected since the first goto include the real page traffic.
            if har_path:
                try:
                    page.wait_for_timeout(max(0, har_wait_ms))
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(1000)
                except Exception as e:
                    logger.debug("Browserless HAR settle/scroll skipped: %s", e)

            html = page.content() or ""
            if not html:
                raise RuntimeError("Browserless browser returned empty HTML")
            title = _page_title(page)

            if har_path:
                try:
                    network_har = _write_bap_har(
                        events, url, title, html, har_path,
                        html_path=html_path, final_url=page.url,
                    )
                except Exception as e:
                    logger.warning("Browserless BAP HAR write failed: %s", e)

    result = {"html": html, "title": title, "solve_result": solve_result}
    if network_har:
        result["network_har"] = network_har
    return result


def browser_fetch(
    url: str,
    token: str,
    endpoint: str = "wss://production-sfo.browserless.io/chromium/bql",
    fetch_timeout_ms: int = 180000,
    solve_type: str = "cloudflare",
    solve_timeout_ms: int = 90000,
    wait_timeout: int = 60,
    solve: bool = True,
    har_path: str = None,
    html_path: str = None,
    har_timeout_ms: int = 120000,
    har_wait_ms: int = 3000,
) -> dict:
    """Load *url* in Browserless BAP browser, solve challenge, return HTML.

    If *har_path* is given, serializes the BAP response events into a local
    HAR 1.2 document plus HTML and TXT summary files.

    Returns {"html", "title", "solve_result", "network_har"?}. Raises on failure.
    """
    return _run_outside_event_loop(
        lambda: _browser_fetch_impl(
            url, token, endpoint, fetch_timeout_ms,
            solve_type, solve_timeout_ms, wait_timeout, solve,
            har_path=har_path, html_path=html_path,
            har_timeout_ms=har_timeout_ms, har_wait_ms=har_wait_ms,
        )
    )


def _smart_scrape_url(endpoint: str) -> str:
    endpoint = (endpoint or "https://production-sfo.browserless.io").strip()
    if endpoint.startswith("wss://"):
        endpoint = "https://" + endpoint[len("wss://"):]
    elif endpoint.startswith("ws://"):
        endpoint = "http://" + endpoint[len("ws://"):]
    if "://" not in endpoint:
        endpoint = "https://" + endpoint
    u = urlparse(endpoint)
    return f"{u.scheme}://{u.netloc}/smart-scrape"


def smart_scrape(url: str, token: str, endpoint: str = "https://production-sfo.browserless.io",
                 timeout: int = 180) -> dict:
    """Optional REST /smart-scrape helper (not used by default fallback)."""
    api = _smart_scrape_url(endpoint)
    resp = requests.post(
        api,
        params={"token": token},
        json={"url": url},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("message") or data.get("failureReason") or "smart-scrape failed")
    return data
