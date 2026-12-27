"""Pydoll stealth-browser fallback.

Runs a real local Chromium browser over Chrome DevTools Protocol through
Pydoll (no WebDriver/automation flags) with a supplied proxy and returns the
rendered HTML. Intended as the final fallback after shared/residential proxy
retries and Browserless fail.

This uses the existing Playwright Chromium binary when no Chrome/Chromium is
installed system-wide. Headful mode is used by default because anti-bot
systems score headless browsers lower; when no DISPLAY is available an Xvfb
virtual display is started automatically.
"""
from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_BLOCK_TITLE_RE = re.compile(r"attention required|just a moment|access denied", re.I)
_BLOCK_BODY_MARKERS = (
    "sorry, you have been blocked",
    "you are unable to access",
    "error code: 1020",
    "error 1020",
    "attention required! | cloudflare",
)


def _find_chrome_binary() -> str:
    configured = (os.environ.get("PYDOLL_CHROME_BINARY") or "").strip()
    if configured and Path(configured).is_file():
        return configured
    for candidate in (
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/microsoft-edge",
    ):
        if Path(candidate).is_file():
            return candidate
    cache = Path.home() / ".cache" / "ms-playwright"
    matches = sorted(glob.glob(str(cache / "chromium-*" / "chrome-linux64" / "chrome")))
    if matches:
        return matches[-1]
    raise RuntimeError("No Chrome/Chromium binary found for Pydoll fallback")


def _start_xvfb_if_needed() -> Optional[Tuple[subprocess.Popen, Optional[str]]]:
    if os.environ.get("DISPLAY"):
        return None
    if not shutil.which("Xvfb"):
        raise RuntimeError("No DISPLAY and Xvfb is not installed")
    for number in range(90, 200):
        lock = Path(f"/tmp/.X{number}-lock")
        if lock.exists():
            continue
        proc = subprocess.Popen(
            ["Xvfb", f":{number}", "-screen", "0", "1440x900x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.4)
        if proc.poll() is None:
            previous = os.environ.get("DISPLAY")
            os.environ["DISPLAY"] = f":{number}"
            return proc, previous
    raise RuntimeError("Could not start Xvfb display")


def _stop_xvfb(display_state: Optional[Tuple[subprocess.Popen, Optional[str]]]) -> None:
    if not display_state:
        return
    proc, previous = display_state
    try:
        if previous:
            os.environ["DISPLAY"] = previous
        else:
            os.environ.pop("DISPLAY", None)
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _block_reason(html: str, title: str) -> str:
    low_title = (title or "").strip().lower()
    low_body = (html or "").lower()
    if any(marker in low_body for marker in _BLOCK_BODY_MARKERS):
        return "cloudflare_block"
    if "just a moment" in low_title or "verify you are human" in low_title:
        return "cloudflare_block"
    if _BLOCK_TITLE_RE.search(low_title) and "cloudflare" in low_body:
        return "cloudflare_block"
    if low_title in {"403", "403 forbidden", "access denied", "forbidden"}:
        return "access_restricted"
    if "restriction." in low_body and ("403" in low_body or "not available" in low_body):
        return "access_restricted"
    return ""


def _looks_blocked(html: str, title: str) -> bool:
    return bool(_block_reason(html, title))


def pydoll_fetch(
    url: str,
    *,
    proxy: Optional[str] = None,
    timeout_seconds: int = 60,
    wait_seconds: float = 2.0,
    headless: Optional[bool] = None,
    binary_location: Optional[str] = None,
    solve_turnstile: bool = True,
    har_path: Optional[str] = None,
    html_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Fetch *url* with Pydoll in a real Chrome browser using *proxy*.

    When ``har_path`` is supplied, records the browser's full network session
    with Pydoll's HAR recorder and writes the HAR plus a matching HTML file and
    ``.txt`` request-summary file.

    Returns ``{"html", "title", "url", "blocked", "proxy_used",
    "network_har"?}``. Raises on browser startup/navigation errors.
    """
    try:
        from pydoll.browser.options import ChromiumOptions
        from pydoll.sync import Chrome
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise RuntimeError("pydoll-python is not installed") from exc

    if headless is None:
        headless = (os.environ.get("PYDOLL_HEADLESS", "0").strip().lower()
                    in {"1", "true", "yes"})
    display_state = None
    started = time.time()
    capture = None
    try:
        if not headless:
            display_state = _start_xvfb_if_needed()
        options = ChromiumOptions()
        options.binary_location = binary_location or _find_chrome_binary()
        options.headless = bool(headless)
        for arg in ("--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"):
            try:
                options.add_argument(arg)
            except Exception:  # noqa: BLE001 - argument may already exist
                pass
        if proxy:
            options.add_argument(f"--proxy-server={proxy}")
        options.webrtc_leak_protection = True
        options.start_timeout = 30
        try:
            options.set_accept_languages("en-US,en;q=0.9")
        except Exception:  # noqa: BLE001
            pass

        with Chrome(options=options) as browser:
            tab = browser.start()
            if har_path:
                with tab.request.record() as capture:
                    if solve_turnstile and hasattr(tab, "expect_cloudflare_turnstile"):
                        with tab.expect_cloudflare_turnstile(time_to_wait_captcha=3):
                            tab.go_to(url, timeout=int(timeout_seconds))
                    else:
                        tab.go_to(url, timeout=int(timeout_seconds))
                    if wait_seconds and wait_seconds > 0:
                        time.sleep(wait_seconds)
            else:
                if solve_turnstile and hasattr(tab, "expect_cloudflare_turnstile"):
                    with tab.expect_cloudflare_turnstile(time_to_wait_captcha=3):
                        tab.go_to(url, timeout=int(timeout_seconds))
                else:
                    tab.go_to(url, timeout=int(timeout_seconds))
                if wait_seconds and wait_seconds > 0:
                    time.sleep(wait_seconds)
            title = str(tab.title() or "")
            html = str(tab.page_source() or "")
            final_url = str(tab.current_url() or url)
        block_reason = _block_reason(html, title)
        if not html and not block_reason:
            block_reason = "empty_html"
        blocked = bool(block_reason)
        result: Dict[str, Any] = {
            "html": html,
            "title": title,
            "url": final_url,
            "blocked": blocked,
            "block_reason": block_reason or None,
            "proxy_used": bool(proxy),
            "elapsed_seconds": round(time.time() - started, 2),
        }
        if html_path and not blocked:
            try:
                dest = Path(html_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(html, encoding="utf-8")
            except OSError as exc:
                logger.warning("Could not write Pydoll HTML %s (%s)", html_path, type(exc).__name__)
        if har_path and capture is not None and not blocked:
            try:
                har_dest = Path(har_path)
                har_dest.parent.mkdir(parents=True, exist_ok=True)
                capture.save(str(har_dest))
                entries = len(getattr(capture, "entries", []) or [])
                txt_path = None
                try:
                    from company_scrapers.network_har import har_to_txt

                    txt_path = har_to_txt(str(har_dest))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Could not write Pydoll HAR summary (%s)", type(exc).__name__)
                result["network_har"] = {
                    "har_path": str(har_dest),
                    "html_path": str(html_path) if html_path else None,
                    "txt_path": txt_path,
                    "entries": entries,
                }
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not save Pydoll HAR %s (%s)", har_path, type(exc).__name__)
        return result
    finally:
        _stop_xvfb(display_state)
