"""Shared Playwright full-network HAR capture logic.

Used by both `scripts/capture_network_har.py` and the Scrapy
`NetworkHarExtension` so the scraper can capture complete browser network
activity (document, JS, CSS, fonts, images, fetch/XHR, tracking pings) by
default alongside the normal Scrapy crawl.
"""

import base64
import json
from pathlib import Path
from .capture_profile import PROFILE_VERSION, context_options, launch_browser

import logging
import os
import time
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

_SENSITIVE_QUERY_KEYS = {
    "apikey", "api_key", "key", "token", "access_token", "secret", "password",
    "session", "sessionid", "session_id", "visitorguid", "visitorid",
    "visitor_id", "user_id", "userid", "uid", "uuid", "request_uuid",
    "transactionid", "cntr_transactionid", "email", "gclid", "fbclid",
    "cuid", "cid", "sid", "siteid", "site_id", "visitor_guid",
}


def redact_url(url: str) -> str:
    """Mask sensitive query values before writing URL summaries/logs."""
    if not isinstance(url, str) or not url:
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "[REDACTED_URL]"
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    redacted = []
    changed = False
    for key, value in pairs:
        if key.casefold() in _SENSITIVE_QUERY_KEYS or key.casefold().startswith("__cf_chl_"):
            redacted.append((key, "[REDACTED]"))
            changed = True
        else:
            redacted.append((key, value))
    query = urlencode(redacted, doseq=True) if changed else parsed.query
    path_parts = []
    for segment in (parsed.path or "/").split("/"):
        if len(segment) >= 64 and not segment.endswith((".js", ".css", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".woff", ".woff2")):
            path_parts.append("[REDACTED]")
            changed = True
        else:
            path_parts.append(segment)
    path = "/".join(path_parts) or "/"
    if not changed:
        return url
    return urlunsplit((parsed.scheme, parsed.netloc, path, query, parsed.fragment))


def normalize_domain(domain: str) -> str:
    clean = domain.lower().replace("https://", "").replace("http://", "").replace("www.", "")
    return clean.replace("/", "_").replace(":", "_")


def parse_proxy(proxy_url: str):
    """Convert a proxy URL into Playwright's proxy dict (creds separate)."""
    if not proxy_url:
        return None
    u = urlparse(proxy_url)
    if not u.scheme or not u.hostname:
        return None
    server = f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")
    cfg = {"server": server}
    if u.username:
        cfg["username"] = unquote(u.username)
    if u.password:
        cfg["password"] = unquote(u.password)
    return cfg


def _summarize_har(har_path: str):
    """Return (entry_count, resource_type_counts) for a HAR file."""
    with open(har_path, "r", encoding="utf-8") as f:
        har = json.load(f)
    entries = har.get("log", {}).get("entries", [])
    types = {}
    for e in entries:
        rt = e.get("_resourceType", "other")
        types[rt] = types.get(rt, 0) + 1
    return len(entries), types


def har_to_txt(har_path: str, txt_path: str = None) -> str:
    """Write a human-readable one-line-per-request summary of a HAR file.

    Output format (matching the common Network-tab summary):
        Total entries: N
        <status> | <method> | <mimeType> | <url>

    Saves next to the HAR (same basename with .txt) unless *txt_path* is given.
    """
    if txt_path is None:
        txt_path = os.path.splitext(har_path)[0] + ".txt"

    with open(har_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and isinstance(data.get("log"), dict):
        entries = data["log"].get("entries", [])
    elif isinstance(data, dict) and ("request" in data or "response" in data):
        # HarCaptureExtension stores one HAR entry per file.
        entries = [data]
    else:
        entries = []
    if not isinstance(entries, list):
        entries = []

    lines = [f"Total entries: {len(entries)}"]
    for e in entries:
        req = e.get("request", {}) or {}
        res = e.get("response", {}) or {}
        content = res.get("content", {}) or {}
        status = res.get("status", "")
        method = req.get("method", "")
        mime = content.get("mimeType", "")
        url = redact_url(req.get("url", ""))
        lines.append(f"{status} | {method} | {mime} | {url}")

    os.makedirs(os.path.dirname(os.path.abspath(txt_path)), exist_ok=True)
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return txt_path


def cdp_url_with_token(endpoint: str, token: str) -> str:
    """Normalize a reconnection/browserWSEndpoint URL and append the token."""
    ep = (endpoint or "").strip()
    if ep.startswith("https://"):
        ep = "wss://" + ep[len("https://"):]
    elif ep.startswith("http://"):
        ep = "ws://" + ep[len("http://"):]
    elif "://" not in ep:
        ep = "wss://" + ep
    u = urlsplit(ep)
    qs = [(k, v) for k, v in parse_qsl(u.query) if k != "token"]
    if token:
        qs.append(("token", token))
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(qs), u.fragment))


def _har_headers(headers) -> list:
    return [{"name": str(k), "value": str(v)} for k, v in (headers or {}).items()]


def capture_har_from_cdp(
    cdp_url: str,
    url: str,
    har_path: str,
    html_path: str = None,
    timeout_ms: int = 120000,
    wait_ms: int = 3000,
    scroll: bool = True,
    scroll_steps: int = 3,
    scroll_px: int = 500,
) -> dict:
    """Connect Playwright over CDP to an existing browser and record full HAR.

    Used after Browserless BAP solves a challenge and returns a CDP endpoint
    via page.reconnect(): we attach, reload the URL (cookies/session now valid)
    and record every network response into HAR + HTML + TXT.
    """
    from playwright.sync_api import sync_playwright

    os.makedirs(os.path.dirname(os.path.abspath(har_path)), exist_ok=True)
    entries = []

    def _on_response(response):
        try:
            req = response.request
            body = b""
            try:
                body = response.body() or b""
            except Exception:
                pass
            req_headers = req.headers or {}
            res_headers = response.headers or {}
            ctype = res_headers.get("content-type", "")
            content = {"size": len(body), "mimeType": ctype}
            if body:
                text_like = any(
                    t in ctype.lower()
                    for t in ("text", "json", "javascript", "xml", "html", "css", "svg", "x-www-form-urlencoded")
                )
                if text_like or not ctype:
                    content["text"] = body.decode("utf-8", errors="ignore")
                else:
                    content["encoding"] = "base64"
                    content["text"] = base64.b64encode(body).decode("ascii")
            entries.append({
                "pageref": "page_1",
                "startedDateTime": time.strftime("%Y-%m-%dT%H:%M:%S.%fZ", time.gmtime()),
                "request": {
                    "method": req.method,
                    "url": req.url,
                    "httpVersion": "HTTP/1.1",
                    "headers": _har_headers(req_headers),
                    "queryString": [],
                    "cookies": [],
                    "postData": {
                        "mimeType": req_headers.get("content-type", ""),
                        "text": req.post_data or "",
                    },
                },
                "response": {
                    "httpVersion": "HTTP/1.1",
                    "status": response.status,
                    "statusText": response.status_text or "",
                    "headers": _har_headers(res_headers),
                    "content": content,
                    "cookies": [],
                    "redirectURL": res_headers.get("location", ""),
                    "headersSize": -1,
                    "bodySize": len(body),
                },
                "cache": {},
                "timings": {"blocked": 0, "dns": 0, "connect": 0, "send": 0, "wait": 0, "receive": 0},
                "_resourceType": req.resource_type,
            })
        except Exception as e:
            logger.debug("HAR response capture error for %s: %s", getattr(response, "url", "?"), e)

    final_html = ""
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        try:
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            try:
                page = context.new_page()
            except Exception:
                live_pages = [p for p in context.pages if not p.is_closed()]
                page = live_pages[0] if live_pages else context.new_page()
            page.on("response", _on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if scroll:
                for _ in range(max(0, scroll_steps)):
                    page.mouse.wheel(0, scroll_px)
                    page.wait_for_timeout(250)
                page.wait_for_timeout(500)
            if wait_ms:
                page.wait_for_timeout(wait_ms)
            try:
                try:
                    if not restricted and wait_ms:
                        page.wait_for_function("() => !!document.body?.innerText.trim()", timeout=min(5000, timeout_ms))
                except Exception:
                    # Preserve the raw response so analysis can flag an empty shell.
                    pass
                final_html = page.content() or ""
            except Exception:
                final_html = ""
        finally:
            try:
                browser.close()
            except Exception:
                pass

    if html_path and final_html:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(html_path)), exist_ok=True)
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(final_html)
        except Exception as e:
            logger.warning("Failed to write network HAR HTML %s: %s", html_path, e)

    har = {
        "log": {
            "version": "1.2",
            "creator": {"name": "ScrapyHAR-BrowserlessCDP", "version": "1.0.0"},
            "pages": [{
                "id": "page_1",
                "startedDateTime": time.strftime("%Y-%m-%dT%H:%M:%S.%fZ", time.gmtime()),
                "title": "",
                "url": url,
                "hits": 1,
            }],
            "entries": entries,
        }
    }
    with open(har_path, "w", encoding="utf-8") as f:
        json.dump(har, f, indent=2, default=str)
    txt_path = har_to_txt(har_path)
    logger.info("Browserless CDP HAR captured: %d entries -> %s", len(entries), har_path)
    return {
        "har_path": har_path,
        "html_path": html_path,
        "txt_path": txt_path,
        "entries": len(entries),
    }


def capture_network_har(
    url: str,
    har_path: str,
    html_path: str = None,
    proxy_url: str = None,
    session: dict = None,
    headless: bool = True,
    solve: bool = False,
    wait_until: str = "load",
    wait_ms: int = 3000,
    scroll: bool = True,
    scroll_steps: int = 3,
    scroll_px: int = 500,
    timeout_ms: int = 60000,
    har_content: str = "embed",
    ignore_https_errors: bool = False,
    write_html: bool = True,
    backend: str = "playwright",
    state_path: str = None,
    save_state_path: str = None,
    binary_location: str = None,
) -> dict:
    """Load *url* in Chromium and record a complete HAR file.

    The BrowserContext is always closed gracefully (in a finally block) so
    Playwright flushes the buffered HAR JSON to disk.

    Returns a dict: {"har_path", "html_path", "entries", "types"}.
    """
    from playwright.sync_api import sync_playwright

    parsed = urlparse(url)
    os.makedirs(os.path.dirname(os.path.abspath(har_path)), exist_ok=True)
    proxy_cfg = parse_proxy(proxy_url)

    context_kwargs = {
        "record_har_path": har_path,
        "record_har_mode": "full",
        "record_har_content": har_content,
        "ignore_https_errors": ignore_https_errors,
    }
    if proxy_cfg:
        context_kwargs["proxy"] = proxy_cfg

    profile = context_options()
    context_kwargs.update(profile)
    state = state_path or (session or {}).get("storage_state")
    if state:
        context_kwargs["storage_state"] = state
    with sync_playwright() as p, launch_browser(p, backend, headless, binary_location) as browser:
        context = browser.new_context(**context_kwargs)
        try:
            if session and not state:
                cookies = session.get("cookies") or {}
                if isinstance(cookies, dict) and cookies:
                    origin = f"{parsed.scheme}://{parsed.netloc}"
                    context.add_cookies([
                        {"name": name, "value": value, "url": origin}
                        for name, value in cookies.items()
                    ])

            page = context.new_page()
            response = page.goto(url, wait_until=wait_until, timeout=timeout_ms)

            status = response.status if response else None
            restricted = bool(response and (
                status in {401, 403, 429, 451} or response.header_value("cf-mitigated") == "challenge"
            ))
            if not restricted:
                from scrapy.http import HtmlResponse
                from .challenges import is_challenge_response
                restricted = is_challenge_response(HtmlResponse(
                    page.url, status=status or 200, body=page.content().encode(), encoding="utf-8"
                ))
            metadata = {
                "profile_version": PROFILE_VERSION, "backend": backend,
                "engine": "chromium", "browser_version": browser.version,
                "headless": headless, "settings": profile, "status": status,
                "restricted": restricted, "final_url": redact_url(page.url),
                **page.evaluate("() => ({user_agent: navigator.userAgent, platform: navigator.platform})"),
            }
            if solve and not restricted:
                input(">>> Solve the challenge in the browser, then press ENTER to finish... <<<\n")

            # Trigger lazy-loaded / interaction-deferred scripts (e.g. WP Rocket)
            if scroll and not restricted:
                for _ in range(max(0, scroll_steps)):
                    page.mouse.wheel(0, scroll_px)
                    page.wait_for_timeout(250)
                page.wait_for_timeout(500)

            if wait_ms:
                page.wait_for_timeout(wait_ms)

            metadata["title"] = page.title()
            if write_html and html_path:
                try:
                    if not restricted and wait_ms:
                        page.wait_for_function("() => !!document.body?.innerText.trim()", timeout=min(5000, timeout_ms))
                except Exception:
                    # Preserve the raw response so analysis can flag an empty shell.
                    pass
                html = page.content()
                os.makedirs(os.path.dirname(os.path.abspath(html_path)), exist_ok=True)
                with open(html_path, "w", encoding="utf-8") as f:
                    f.write(html)
            if save_state_path and not restricted and status is not None and status < 400:
                import tempfile
                dest = Path(save_state_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as file:
                    temp_path = Path(file.name)
                try:
                    context.storage_state(path=temp_path, indexed_db=True)
                    temp_path.replace(dest)
                finally:
                    temp_path.unlink(missing_ok=True)
        finally:
            context.close()

    Path(har_path).with_suffix(".profile.json").write_text(json.dumps(metadata, indent=2))
    entries, types = _summarize_har(har_path)
    try:
        txt_path = har_to_txt(har_path)
    except Exception as e:
        logger.warning("Failed to write HAR text summary for %s: %s", har_path, e)
        txt_path = None
    return {
        "har_path": har_path,
        "html_path": html_path,
        "txt_path": txt_path,
        "entries": entries,
        "types": types,
        "profile": metadata,
    }
