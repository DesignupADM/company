"""HAR Capture Extension for Scrapy.

Captures HTML and HAR (HTTP Archive) files for network request analysis.

Features:
- Captures full HTML response bodies
- Generates HAR (HTTP Archive) format JSON files
- Per-domain capture control
- Stats tracking
- Attaches file paths/metadata to request.meta["har_capture"]
"""

import json
import logging
import os
import random
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, Dict, Any
from urllib.parse import urlparse

from scrapy import signals
from scrapy.http import Response

logger = logging.getLogger(__name__)

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _decode_body(body) -> str:
    if body is None:
        return ""
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="ignore")
    return str(body)


def har_entry(request, response, spider_name: str = "") -> Optional[Dict[str, Any]]:
    """Generate a HAR entry for a single request/response pair."""
    if response is None or request is None:
        return None

    content_type = response.headers.get(b"Content-Type", b"").decode("utf-8", errors="ignore")
    response_body = getattr(response, "body", b"") or b""

    return {
        "pageref": f"page_{uuid.uuid4().hex[:8]}",
        "startedDateTime": time.strftime("%Y-%m-%dT%H:%M:%S.%fZ", time.gmtime()),
        "request": {
            "method": request.method,
            "url": request.url,
            "httpVersion": "HTTP/1.1",
            "headers": _format_headers(request.headers),
            "queryString": [],
            "cookies": [
                {"name": k, "value": v} for k, v in dict(getattr(request, "cookies", {}) or {}).items()
            ],
            "postData": {
                "mimeType": content_type if content_type else "application/x-www-form-urlencoded",
                "text": _decode_body(getattr(request, "body", None)),
            },
        },
        "response": {
            "httpVersion": "HTTP/1.1",
            "status": response.status,
            "statusText": getattr(response, "reason", "") or "",
            "headers": _format_headers(response.headers),
            "content": {
                "size": len(response_body),
                "mimeType": content_type if content_type else "text/html",
                "text": _decode_body(response_body),
            },
            "cookies": [],
            "redirectURL": "",
            "headersSize": -1,
            "bodySize": len(response_body),
        },
        "cache": {},
        "timings": {
            "blocked": 0,
            "dns": 0,
            "connect": 0,
            "send": 0,
            "wait": 0,
            "receive": 0,
        },
    }


def _format_headers(headers) -> list:
    """Format Scrapy headers into HAR format."""
    if not headers:
        return []
    result = []
    for key, value in headers.items():
        key_str = key.decode("utf-8", errors="ignore") if isinstance(key, bytes) else str(key)
        value_str = value.decode("utf-8", errors="ignore") if isinstance(value, bytes) else str(value)
        result.append({"name": key_str, "value": value_str})
    return result


class HarCaptureExtension:
    """Scrapy extension that captures HTML and HAR files for network analysis."""

    def __init__(self, crawler):
        self.crawler = crawler
        self.stats = crawler.stats
        self.capture_dir = crawler.settings.get("HAR_CAPTURE_DIR", default="har_captures")
        self.capture_all = crawler.settings.getbool("HAR_CAPTURE_ALL", default=False)
        self.capture_status_codes = [
            str(code)
            for code in crawler.settings.getlist(
                "HAR_CAPTURE_STATUS_CODES", default=["200", "403", "429", "503"]
            )
        ]
        self._captured_pages = set()
        self._spider_id = None
        self.async_save = crawler.settings.getbool("HAR_CAPTURE_ASYNC", default=True)
        try:
            sample_rate = float(crawler.settings.getfloat("HAR_CAPTURE_SAMPLE_RATE", default=1.0))
        except Exception:
            sample_rate = 1.0
        self.sample_rate = max(0.0, min(1.0, sample_rate))
        self._executor = (
            ThreadPoolExecutor(max_workers=2, thread_name_prefix="har-writer")
            if self.async_save
            else None
        )

        os.makedirs(self.capture_dir, exist_ok=True)

        crawler.signals.connect(self._spider_opened, signal=signals.spider_opened)
        crawler.signals.connect(self._spider_closed, signal=signals.spider_closed)
        crawler.signals.connect(self._response_processed, signal=signals.response_received)
        crawler.signals.connect(self._engine_stopped, signal=signals.engine_stopped)

    @classmethod
    def from_crawler(cls, crawler):
        if not crawler.settings.getbool("HAR_CAPTURE_ENABLED", default=True):
            return None
        return cls(crawler)

    def _spider_opened(self, spider):
        """Called when a spider opens."""
        self._spider_id = getattr(spider, "id", None) or spider.name
        self._captured_pages = set()
        logger.info("HAR capture enabled for spider %s", self._spider_id)

    def _spider_closed(self, spider):
        """Called when a spider closes."""
        logger.info(
            "HAR capture finished for spider %s: %d pages captured",
            self._spider_id or getattr(spider, "name", "?"),
            len(self._captured_pages),
        )

    def _engine_stopped(self):
        """Flush and shut down the writer pool before the process exits."""
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None

    @staticmethod
    def _write_files(har_path: str, html_path: str, har_data: dict, html_text: str) -> None:
        try:
            with open(har_path, "w", encoding="utf-8") as f:
                json.dump(har_data, f, indent=2, default=str)
            logger.debug("Saved HAR file: %s", har_path)
        except Exception as e:
            logger.warning("Failed to save HAR file %s: %s", har_path, e)

        try:
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(html_text)
            logger.debug("Saved HTML file: %s", html_path)
        except Exception as e:
            logger.warning("Failed to save HTML file %s: %s", html_path, e)

    def _response_processed(self, response: Response, request=None, spider=None):
        """Called for each response received (scrapy response_received signal)."""
        if not self._should_capture(response):
            return
        if self.sample_rate < 1.0 and random.random() > self.sample_rate:
            return
        if request is None:
            request = getattr(response, "request", None)
        if request is None:
            return

        page_name = self._get_page_name(response.url)
        har_entry_data = har_entry(request, response, getattr(spider, "name", ""))
        if har_entry_data is None:
            return

        uid = uuid.uuid4().hex[:8]
        har_filename = f"{page_name}_{uid}.har"
        html_filename = f"{page_name}_{uid}.html"
        har_path = os.path.join(self.capture_dir, har_filename)
        html_path = os.path.join(self.capture_dir, html_filename)
        html_text = _decode_body(getattr(response, "body", b""))

        if self._executor is not None:
            self._executor.submit(self._write_files, har_path, html_path, har_entry_data, html_text)
        else:
            self._write_files(har_path, html_path, har_entry_data, html_text)

        self._captured_pages.add(response.url)
        self.stats.inc_value("har/captured")
        self.stats.inc_value("har/files")

        # Attach file paths to request.meta for pipeline access
        request.meta["har_capture"] = {
            "har_file": har_path,
            "html_file": html_path,
            "status": response.status,
            "url": response.url,
        }

    def _should_capture(self, response: Response) -> bool:
        """Determine if this response should be captured."""
        return self.capture_all or str(response.status) in self.capture_status_codes

    def _get_page_name(self, url: str) -> str:
        """Generate a safe, filesystem-friendly page name from URL."""
        parsed = urlparse(url)
        domain = parsed.netloc.replace("www.", "")
        path = parsed.path or "index"
        raw = f"{domain}_{path}"
        safe_name = _SAFE_FILENAME_RE.sub("_", raw).strip("._")
        return (safe_name or "page")[:100]
