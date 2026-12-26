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
from pathlib import Path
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


def _iter_har_entries(har_path: Path) -> Iterable[Dict[str, Any]]:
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


def har_header_restriction_signals(har_path: Optional[Path]) -> List[Dict[str, Any]]:
    """Return deduplicated fixed restriction signals found in HAR responses."""
    if har_path is None:
        return []
    signals: List[Dict[str, Any]] = []
    seen = set()
    try:
        for entry in _iter_har_entries(Path(har_path)):
            response = entry.get("response")
            if not isinstance(response, dict):
                continue
            headers = response.get("headers")
            if not isinstance(headers, list):
                continue
            for header in headers:
                if not isinstance(header, dict):
                    continue
                signal = _signal_for_header(
                    str(header.get("name") or ""), header.get("value")
                )
                if signal is None:
                    continue
                key = (
                    signal.get("type"),
                    signal.get("header"),
                    signal.get("country"),
                    signal.get("value"),
                )
                if key in seen:
                    continue
                seen.add(key)
                signals.append(signal)
    except Exception:  # noqa: BLE001 - never expose raw content
        return []
    return signals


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
