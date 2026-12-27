"""Fixed-code restriction signals extracted from public capture headers.

Raw HAR header values are read locally only to detect explicit access/geo block
signals.  Only fixed signal codes and bounded safe metadata (for example the
two-letter country from ``x-mb-geo``) are returned; raw header values, cookies
and tokens are never copied into analyzer outputs.
"""
from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Dict, Iterable, List, Optional

_HAR_LOG_PREFIX_RE = re.compile(rb'^\s*(?:\xef\xbb\xbf)?\{\s*"log"\s*:')
_BLOCKED_TRUE_RE = re.compile(r"(?:^|[;\s])blocked=true(?:$|[;\s])", re.I)
_COUNTRY_RE = re.compile(r"(?:^|[;\s])country=([a-z]{2})(?:$|[;\s])", re.I)


def _header_text(value: Any) -> str:
    """Best-effort conversion of HAR header values (including byte-list reprs)."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        return " ".join(_header_text(item) for item in value)
    text = str(value or "")
    stripped = text.strip()
    if stripped.startswith(("[", "(")) and "b'" in stripped:
        try:
            parsed = ast.literal_eval(stripped)
            return _header_text(parsed)
        except Exception:  # noqa: BLE001 - fall back to plain text matching
            pass
    return text.replace("\\n", " ").strip()


def iter_har_entries(har_path: Path) -> Iterable[Dict[str, Any]]:
    """Yield HAR entries from standard logs or single-entry capture files."""
    try:
        head = _head_bytes(har_path)
        if _HAR_LOG_PREFIX_RE.match(head):
            try:
                import ijson  # type: ignore

                with open(har_path, "rb") as handle:
                    for entry in ijson.items(handle, "log.entries.item"):
                        if isinstance(entry, dict):
                            yield entry
                return
            except Exception:  # noqa: BLE001 - fall back to full local JSON parse
                pass
        data = json.loads(har_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:  # noqa: BLE001 - malformed artifacts never break analysis
        return
    entries: Any = []
    if isinstance(data, dict):
        log = data.get("log")
        if isinstance(log, dict) and isinstance(log.get("entries"), list):
            entries = log["entries"]
        elif "response" in data or "request" in data:
            entries = [data]
    for entry in entries:
        if isinstance(entry, dict):
            yield entry


def _head_bytes(har_path: Path) -> bytes:
    try:
        with open(har_path, "rb") as handle:
            return handle.read(4096)
    except OSError:
        return b""


def _signal_for_header(name: str, value: Any) -> Optional[Dict[str, Any]]:
    lname = str(name or "").strip().casefold()
    text = _header_text(value)
    low = text.casefold()
    if not lname or not low:
        return None
    if lname == "x-mb-geo" and _BLOCKED_TRUE_RE.search(low):
        country_match = _COUNTRY_RE.search(low)
        return {
            "type": "geo_blocked_header",
            "header": lname,
            "blocked": True,
            "country": country_match.group(1).upper() if country_match else None,
        }
    if lname == "cf-mitigated" and "challenge" in low:
        return {"type": "challenge_header", "header": lname, "value": "challenge"}
    if lname == "x-amzn-waf-action" and any(
        token in low for token in ("challenge", "captcha")
    ):
        return {"type": "challenge_header", "header": lname, "value": "challenge"}
    if lname in {"x-geo-blocked", "x-country-blocked"} and low in {
        "true", "1", "yes", "blocked"
    }:
        return {"type": "geo_blocked_header", "header": lname, "blocked": True, "country": None}
    return None


@dataclass
class HarRestrictions:
    signals: List[Dict[str, Any]] = field(default_factory=list)
    excluded: set[int] = field(default_factory=set)
    restricted: bool = False
    recovered: bool = False

    def warnings(self):
        codes = restriction_warning_codes(self.signals)
        if self.excluded and not self.restricted:
            codes.append("challenged_requests_excluded")
        if self.recovered:
            codes.append("document_recovered")
        return codes


def _document_key(entry, domain):
    request = entry.get("request") or {}
    if not isinstance(request, dict):
        return None
    headers = request.get("headers")
    if isinstance(headers, list) and any(
        isinstance(h, dict) and str(h.get("name")).lower() == "sec-fetch-dest"
        and _header_text(h.get("value")).lower() in {"iframe", "frame"}
        for h in headers
    ):
        return None
    try:
        url = urlsplit(request.get("url") or "")
        host = (url.hostname or "").rstrip(".").removeprefix("www.")
        if not host or host != domain.lower().rstrip(".").removeprefix("www."):
            return None
        if url.scheme not in ("http", "https"):
            return None
        return (entry.get("pageref"), url.scheme, host, url.port, url.path or "/", url.query)
    except (ValueError, TypeError, AttributeError):
        return None


def assess_har(entries, domain):
    """Distinguish blocked pages from challenged requests in an existing HAR.

    Treat unknown scopes and geographic blocks conservatively. Only a later
    successful HTML document for the same page can supersede a challenge.
    """
    result = HarRestrictions()
    document = None
    successful = False
    pending = False
    for index, entry in enumerate(entries):
        response = entry.get("response")
        if not isinstance(response, dict):
            continue
        kind = str(entry.get("_resourceType") or "").lower()
        challenged = False
        headers = response.get("headers")
        for header in headers if isinstance(headers, list) else ():
            if not isinstance(header, dict):
                continue
            signal = _signal_for_header(header.get("name"), header.get("value"))
            if not signal:
                continue
            if signal not in result.signals:
                result.signals.append(signal)
            result.excluded.add(index)
            if signal["type"] == "geo_blocked_header":
                result.restricted = True
            else:
                challenged = True

        if kind != "document":
            if challenged and kind not in {
                "fetch", "xhr", "manifest", "image", "script", "font", "stylesheet",
                "media", "other", "ping", "preflight",
            }:
                result.restricted = True
            continue

        key = _document_key(entry, domain)
        if challenged:
            if key is None or (document is not None and key != document):
                result.restricted = True
            document = key
            pending = True
            successful = False
        elif key is not None and (document is None or document == key):
            content = response.get("content")
            if not isinstance(content, dict):
                continue
            mime = str(content.get("mimeType") or "").split(";")[0].strip().lower()
            if response.get("status") == 200 and mime in ("text/html", "application/xhtml+xml"):
                document = key
                successful = True
                if pending:
                    result.excluded.update(range(index))
                    result.recovered = True
                    pending = False
    if result.signals and (pending or not successful):
        result.restricted = True
    return result


def har_header_restriction_signals(har_path: Optional[Path]) -> List[Dict[str, Any]]:
    """Return fixed signals without URLs or raw header values."""
    return assess_har(iter_har_entries(har_path), "").signals if har_path else []


def restriction_warning_codes(signals: Iterable[Dict[str, Any]]) -> List[str]:
    codes = []
    for signal in signals or []:
        if not isinstance(signal, dict):
            continue
        if signal.get("type") == "geo_blocked_header":
            codes.append("geo_blocked_response_header")
        elif signal.get("type") == "challenge_header":
            codes.append("challenge_response_header")
    return sorted(set(codes))


def empty_app_shell(html: str) -> bool:
    """A JS bootstrap with no body text is not a collected content page."""
    if not html or not re.search(r"__sveltekit|/_app/immutable/|<app-root|id=[\"'](?:root|__next)[\"']", html, re.I):
        return False
    body = re.search(r"<body\b[^>]*>(.*?)</body>", html, re.S | re.I)
    if not body:
        return False
    text = re.sub(r"<!--.*?-->|<(script|style|noscript)\b[^>]*>.*?</\1>", " ", body[1], flags=re.I | re.S)
    return not re.sub(r"<[^>]*>|&nbsp;", " ", text).strip()
