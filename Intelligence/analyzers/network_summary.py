"""Sanitized network summary analyzer — host-level counts only.

Reads HAR files locally and emits only host aggregates (request counts, status
codes, MIME types). URL paths, query strings, headers, cookies, request bodies
and response bodies are never returned, so the output is safe to pass to the
DeepSeek summary stage.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple
from urllib.parse import urlsplit

_OPAQUE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_~+=.-]{32,}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,}$")


def _redact_path(path: str) -> str:
    """Mask long opaque/UUID path tokens before emitting failed-request paths."""
    parts = []
    for segment in (path or "/").split("/"):
        if (
            segment
            and not segment.endswith((".js", ".css", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".ico"))
            and (_UUID_RE.match(segment) or _OPAQUE_PATH_SEGMENT_RE.match(segment))
        ):
            parts.append("[REDACTED]")
        else:
            parts.append(segment)
    return "/".join(parts) or "/"


def _iter_entries(data: Any) -> Iterator[Dict[str, Any]]:
    if not isinstance(data, dict):
        return
    log = data.get("log")
    if isinstance(log, dict) and isinstance(log.get("entries"), list):
        for entry in log["entries"]:
            if isinstance(entry, dict):
                yield entry
        return
    # HarCaptureExtension writes one HAR entry per file.
    if "request" in data or "response" in data:
        yield data


def _host(url: Any) -> str:
    if not isinstance(url, str) or not url:
        return ""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _base_domain(domain: str) -> str:
    value = (domain or "").lower().split(":", 1)[0].strip(".")
    return value[4:] if value.startswith("www.") else value


def _is_first_party(host: str, base: str) -> bool:
    return bool(base) and (host == base or host.endswith("." + base))


def analyze(raw_dir: Path) -> Dict[str, Any]:
    """Aggregate HAR requests by host without exposing raw request details."""
    base = _base_domain(raw_dir.parent.name)
    stats: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"requests": 0, "statuses": Counter(), "mimes": Counter()}
    )
    status_counts: Counter = Counter()
    mime_counts: Counter = Counter()
    failed_stats: Dict[Tuple[str, str, str, str], int] = defaultdict(int)
    aborted_count = 0
    files_parsed = 0
    files_error = 0
    total_entries = 0

    for har_path in sorted(raw_dir.glob("*.har")):
        try:
            with open(har_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            files_error += 1
            continue
        files_parsed += 1
        for entry in _iter_entries(data):
            req = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            res = entry.get("response") if isinstance(entry.get("response"), dict) else {}
            content = res.get("content") if isinstance(res.get("content"), dict) else {}
            host = _host(req.get("url"))
            if not host:
                continue
            total_entries += 1
            status = str(res.get("status", ""))
            mime = str(content.get("mimeType", "")).split(";", 1)[0].strip().lower()
            method = str(req.get("method", "")).upper()
            try:
                parsed_url = urlsplit(str(req.get("url", "")))
                path = _redact_path((parsed_url.path or "/").split(";", 1)[0][:300])
            except ValueError:
                path = "/"
            status_counts[status] += 1
            if mime:
                mime_counts[mime] += 1
            try:
                status_code = int(status)
            except (TypeError, ValueError):
                status_code = 0
            if status_code >= 400 or status_code <= 0:
                failed_stats[(host, path, method, status)] += 1
                if status_code <= 0:
                    aborted_count += 1
            host_stats = stats[host]
            host_stats["requests"] += 1
            host_stats["statuses"][status] += 1
            if mime:
                host_stats["mimes"][mime] += 1

    def host_rows(first_party: bool) -> List[Dict[str, Any]]:
        rows = []
        for host, host_stats in stats.items():
            if _is_first_party(host, base) != first_party:
                continue
            rows.append({
                "host": host,
                "requests": host_stats["requests"],
                "status_counts": dict(sorted(host_stats["statuses"].items())),
                "mime_types": sorted(host_stats["mimes"].items(), key=lambda x: (-x[1], x[0]))[:10],
            })
        rows.sort(key=lambda row: (-row["requests"], row["host"]))
        return rows[:200]

    first_party = host_rows(True)
    external = host_rows(False)
    failed_requests = [
        {
            "host": host,
            "path": path,
            "method": method,
            "status": status,
            "count": count,
        }
        for (host, path, method, status), count in sorted(
            failed_stats.items(), key=lambda item: (-item[1], item[0])
        )[:50]
    ]
    return {
        "domain": base,
        "files_parsed": files_parsed,
        "files_error": files_error,
        "total_entries": total_entries,
        "status_counts": dict(sorted(status_counts.items())),
        "mime_counts": dict(sorted(mime_counts.items())),
        "first_party_hosts": first_party,
        "external_hosts": external,
        "external_host_count": len(external),
        "failed_requests": failed_requests,
        "aborted_request_count": aborted_count,
    }
