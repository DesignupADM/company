import unittest
from unittest.mock import patch

from scrapy import Request
from scrapy.core.downloader import Downloader, Slot
from scrapy.http import Response
from twisted.internet.task import Clock

from company_scrapers.rate_limits import HostCooldownDownloader, retry_delay


class HostCooldownTests(unittest.TestCase):
    def test_host_queue_and_retry_wait_other_host_proceeds(self):
        clock = Clock()
        downloader = object.__new__(HostCooldownDownloader)
        downloader.deadlines = {}
        first = Request("https://a.example/first")
        a = Slot(1, 0, jitter=0)
        b = Slot(1, 0, jitter=0)
        a.queue.extend([(Request("https://a.example/second"), None), (first.copy(), None)])
        b.queue.append((Request("https://b.example/"), None))
        sent = []

        def dispatch(slot):
            while slot.queue:
                sent.append(slot.queue.popleft()[0].url)

        with patch("company_scrapers.rate_limits.monotonic", clock.seconds), \
             patch("company_scrapers.rate_limits.call_later", clock.callLater), \
             patch.object(Downloader, "_process_queue", side_effect=dispatch):
            downloader._rate_limited(first, Response(first.url, status=429, headers={"Retry-After": "30"}))
            downloader._process_queue(a)
            downloader._process_queue(b)
            clock.advance(29)
            self.assertEqual(sent, ["https://b.example/"])
            clock.advance(1)
            self.assertEqual(sent[1:], ["https://a.example/second", first.url])

    def test_date_and_fallback(self):
        with patch("company_scrapers.rate_limits.time", return_value=0):
            self.assertEqual(retry_delay(b"Thu, 01 Jan 1970 00:01:00 GMT", 0), 60)
        self.assertEqual(retry_delay(None, 0), 2)
        self.assertEqual(retry_delay(b"invalid", 1), 4)
        self.assertEqual(retry_delay(b"invalid", 20), 60)
