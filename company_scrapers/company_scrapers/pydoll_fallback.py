"""Render pages and capture browser network activity using local Chromium."""
from __future__ import annotations

from contextlib import nullcontext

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
    session: Optional[dict] = None,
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
    from tempfile import TemporaryDirectory
    from .network_har import capture_network_har

    if headless is None:
        headless = os.environ.get("PYDOLL_HEADLESS", "0").lower() in {"1", "true", "yes"}
    started = time.monotonic()
    display_state = None if headless else _start_xvfb_if_needed()
    try:
        with TemporaryDirectory() as work:
            har = str(Path(work) / "capture.har")
            html = Path(work) / "capture.html"
            capture = capture_network_har(
                url, har, str(html), proxy_url=proxy, headless=headless, backend="pydoll",
                wait_ms=int(wait_seconds * 1000), timeout_ms=timeout_seconds * 1000,
                scroll=False, session=session, binary_location=binary_location,
            )
            profile = capture["profile"]
            content = html.read_text()
            reason = _block_reason(content, profile["title"])
            if profile["restricted"]:
                reason = reason or "access_restricted"
            if not content:
                reason = reason or "empty_html"
            result = {
                "html": content, "title": profile["title"], "url": profile["final_url"],
                "blocked": bool(reason), "block_reason": reason or None,
                "proxy_used": bool(proxy), "profile": profile,
                "elapsed_seconds": round(time.monotonic() - started, 2),
            }
            if html_path and not reason:
                Path(html_path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(html, html_path)
            if har_path and not reason:
                dest = Path(har_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(har, dest)
                shutil.copyfile(Path(har).with_suffix(".profile.json"), dest.with_suffix(".profile.json"))
                txt = None
                if capture["txt_path"]:
                    txt = str(dest.with_suffix(".txt"))
                    shutil.copyfile(capture["txt_path"], txt)
                result["network_har"] = {
                    "har_path": har_path, "html_path": html_path,
                    "entries": capture["entries"], "txt_path": txt,
                }
            return result
    finally:
        _stop_xvfb(display_state)


def check_pydoll_browser(headless: bool) -> None:
    """Verify local navigation and JS execution without contacting a remote site."""
    result = pydoll_fetch(
        "data:text/html,<title>starting</title><script>document.title='ready'</script>",
        headless=headless, wait_seconds=0, timeout_seconds=5,
    )
    if result["title"] != "ready":
        raise RuntimeError("Pydoll did not render the local readiness page")
