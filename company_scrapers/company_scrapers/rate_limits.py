"""Honor HTTP 429 cooldowns at dispatch time in Scrapy's hostname slots."""

from datetime import timezone
from email.utils import parsedate_to_datetime
from time import monotonic, time
from urllib.parse import urlsplit

from scrapy import signals
from scrapy.core.downloader import Downloader
from scrapy.utils.asyncio import call_later


def retry_delay(header, retries):
    if header:
        try:
            value = header.decode("ascii").strip()
            if value.isdigit():
                return float(int(value))
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0, date.timestamp() - time())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return min(60, 2 ** min(retries + 1, 6))


class HostCooldownDownloader(Downloader):
    def __init__(self, crawler):
        super().__init__(crawler)
        self.deadlines = {}
        crawler.signals.connect(self._rate_limited, signal=signals.response_downloaded)

    def _rate_limited(self, request, response):
        if response.status != 429 or response.headers.get(b"cf-mitigated", b"").lower() == b"challenge":
            return
        host = urlsplit(request.url).hostname
        delay = retry_delay(response.headers.get(b"Retry-After"), request.meta.get("retry_times", 0))
        self.deadlines[host] = max(self.deadlines.get(host, 0), monotonic() + delay)

    def _process_queue(self, slot):
        # Scrapy emits response_downloaded before releasing the transfer slot.
        # Check here so requests already queued alongside the 429 also wait.
        if slot.queue and not slot.latercall:
            request, _ = slot.queue[0]
            host = urlsplit(request.url).hostname
            deadline = self.deadlines.get(host)
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining > 0:
                    slot.latercall = call_later(min(remaining, 86400), self._latercall, slot)
                    return
                del self.deadlines[host]
        super()._process_queue(slot)
