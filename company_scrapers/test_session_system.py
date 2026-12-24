import json
import os
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scrapy import Request
from scrapy.exceptions import IgnoreRequest
from scrapy.http import HtmlResponse

from company_scrapers.challenges import is_challenge_response, is_age_verification_response
from company_scrapers.extensions.har_capture.har_capture import har_entry
from company_scrapers.network_har import har_to_txt
from company_scrapers.middlewares import CloudflareSessionMiddleware, _mask_proxy
from company_scrapers.session_store import SessionManager, get_session_manager


class SessionManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="session_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _session(self, domain="example.com", **over):
        data = {
            "domain": domain,
            "cookies": {"cf_clearance": "x"},
            "user_agent": "TestUA",
            "proxy": "http://u:p@1.2.3.4:8080",
            "created_at": time.time(),
            "expires_at": time.time() + 3600,
        }
        data.update(over)
        return data

    def test_creates_missing_store_dir_and_saves(self):
        store_dir = os.path.join(self.tmp, "nested", "store")
        sm = SessionManager(store_dir=store_dir)
        sm.save(self._session())
        self.assertIsNotNone(sm.get_valid("example.com"))

    def test_single_proxy_fallback_no_index_error(self):
        sm = SessionManager(store_dir=self.tmp)
        p1 = sm.get_sticky_proxy("fresh.test", available_proxies=["http://only:8080"])
        p2 = sm.get_sticky_proxy("fresh.test", available_proxies=["http://only:8080"])
        self.assertEqual(p1, "http://only:8080")
        self.assertEqual(p1, p2)

    def test_circuit_breaker_pause(self):
        sm = SessionManager(store_dir=self.tmp)
        for _ in range(5):
            sm.mark_challenge("paused.test")
        self.assertTrue(sm.should_pause_domain("paused.test", threshold=5))
        sm.pause_domain("paused.test", 60)
        self.assertTrue(sm.is_paused("paused.test"))
        sm.invalidate("paused.test")
        self.assertTrue(sm.is_paused("paused.test"))

    def test_get_session_manager_is_shared(self):
        crawler = SimpleNamespace(settings=Mock())
        crawler.settings.get.return_value = None
        crawler.settings.getint.return_value = 3600
        crawler.settings.getlist.return_value = ["http://u:p@1.2.3.4:8080"]
        sm1 = get_session_manager(crawler)
        sm2 = get_session_manager(crawler)
        self.assertIs(sm1, sm2)
        self.assertIs(crawler.session_manager, sm1)
        self.assertEqual(sm1._available_proxies, ["http://u:p@1.2.3.4:8080"])

    def test_trigger_refresh_hook_saves_session(self):
        sm = SessionManager(store_dir=self.tmp)
        calls = []

        def hook(domain):
            calls.append(domain)
            return self._session(domain=domain, proxy="http://fresh:8080")

        sm.set_settings_ref(SimpleNamespace(
            get=lambda key, default=None: hook if key == "CF_REFRESH_HOOK" else default,
            getlist=lambda key, default=None: default or [],
        ))
        self.assertTrue(sm.trigger_refresh("hook.test", async_=False))
        self.assertEqual(calls, ["hook.test"])
        saved = sm.get_valid("hook.test")
        self.assertIsNotNone(saved)
        self.assertEqual(saved["proxy"], "http://fresh:8080")


class MiddlewareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mw_test_")
        self.sm = SessionManager(store_dir=self.tmp)
        self.sm.set_settings_ref(SimpleNamespace(
            getlist=lambda key, default=None: ["http://u:p@1.2.3.4:8080"] if key == "WEBSHARE_STICKY_PROXIES" else (default or []),
            get=lambda key, default=None: default,
        ))
        self.stats = Mock()
        self.stats.set_value = Mock()
        self.mw = CloudflareSessionMiddleware(
            stats=self.stats, session_manager=self.sm,
            max_cf_retries=1, pause_threshold=2, pause_seconds=60,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_proxy_applied_without_session(self):
        req = Request("https://brand-new.test/")
        self.assertIsNone(self.mw.process_request(req))
        self.assertEqual(req.meta.get("proxy"), "http://u:p@1.2.3.4:8080")

    def test_age_gate_raises_ignore_request(self):
        resp = HtmlResponse(
            "https://x.test/",
            body=b"<title>Age Verification</title>You must be 21 to enter",
        )
        with self.assertRaises(IgnoreRequest):
            self.mw.process_response(Request("https://x.test/"), resp)

    def test_challenge_retry_then_pause(self):
        req = Request("https://x.test/")
        chal = HtmlResponse("https://x.test/", headers={"cf-mitigated": "challenge"}, body=b"x")
        retry = self.mw.process_response(req, chal)
        self.assertIsInstance(retry, Request)
        self.assertEqual(retry.meta.get("cf_retries"), 1)
        self.mw.process_response(retry, chal)
        self.assertTrue(self.sm.is_paused("x.test"))
        with self.assertRaises(IgnoreRequest):
            self.mw.process_request(Request("https://x.test/next"))

    def test_challenge_retry_strips_cf_clearance_cookie(self):
        self.sm.save({
            "domain": "x.test",
            "cookies": {"cf_clearance": "stale"},
            "user_agent": "TestUA",
            "proxy": "http://u:p@1.2.3.4:8080",
            "created_at": time.time(),
            "expires_at": time.time() + 3600,
        })
        req = Request("https://x.test/")
        self.mw.process_request(req)
        self.assertIn("cf_clearance", dict(req.cookies))
        chal = HtmlResponse("https://x.test/", headers={"cf-mitigated": "challenge"}, body=b"x")
        retry = self.mw.process_response(req, chal)
        self.assertIsInstance(retry, Request)
        self.assertNotIn("cf_clearance", dict(retry.cookies))

    def test_browserless_browser_fetch_fallback(self):
        mw = CloudflareSessionMiddleware(
            stats=self.stats, session_manager=self.sm,
            max_cf_retries=1, pause_threshold=5, pause_seconds=60,
            browserless_token="test-token",
        )
        req = Request("https://x.test/")
        chal = HtmlResponse("https://x.test/", headers={"cf-mitigated": "challenge"}, body=b"x")
        retry = mw.process_response(req, chal)
        self.assertIsInstance(retry, Request)
        payload = {
            "html": "<html><head><title>Real Page</title></head><body>ok</body></html>",
            "title": "Real Page",
            "solve_result": {"solved": True},
        }
        with patch("company_scrapers.middlewares.browser_fetch", return_value=payload) as mocked:
            result = mw.process_response(retry, chal)
        mocked.assert_called_once()
        self.assertEqual(result.status, 200)
        self.assertIn(b"Real Page", result.body)

    def test_proxy_masking(self):
        masked = _mask_proxy("http://user:secret@1.2.3.4:8080")
        self.assertNotIn("secret", masked)
        self.assertIn("***", masked)

    def test_challenge_and_age_detectors(self):
        self.assertTrue(is_challenge_response(
            HtmlResponse("https://x.test/", headers={"cf-mitigated": "challenge"}, body=b"x")
        ))
        self.assertTrue(is_age_verification_response(
            HtmlResponse("https://x.test/", body=b"<title>Age Verification</title>")
        ))
        self.assertFalse(is_age_verification_response(
            HtmlResponse("https://x.test/", body=b"<title>News</title><p>Hello</p>")
        ))


class HarCaptureTests(unittest.TestCase):
    def test_har_entry_without_response_reason(self):
        req = Request("https://example.com/")
        resp = HtmlResponse("https://example.com/", body=b"<html>hi</html>")
        entry = har_entry(req, resp)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["response"]["status"], 200)
        self.assertEqual(entry["response"]["statusText"], "")

    def test_har_to_txt_writes_summary_next_to_har(self):
        tmp = tempfile.mkdtemp(prefix="har_txt_")
        try:
            har_path = os.path.join(tmp, "network_example.har")
            data = {
                "log": {
                    "entries": [
                        {
                            "request": {"method": "GET", "url": "https://example.com/"},
                            "response": {"status": 200, "content": {"mimeType": "text/html"}},
                        }
                    ]
                }
            }
            with open(har_path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            txt_path = har_to_txt(har_path)
            self.assertEqual(txt_path, os.path.join(tmp, "network_example.txt"))
            with open(txt_path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
            self.assertEqual(lines[0], "Total entries: 1")
            self.assertEqual(lines[1], "200 | GET | text/html | https://example.com/")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_har_to_txt_supports_single_entry_har(self):
        tmp = tempfile.mkdtemp(prefix="har_txt_single_")
        try:
            har_path = os.path.join(tmp, "example.com_page.har")
            entry = {
                "request": {"method": "GET", "url": "https://example.com/page"},
                "response": {"status": 403, "content": {"mimeType": "text/html"}},
            }
            with open(har_path, "w", encoding="utf-8") as f:
                json.dump(entry, f)
            txt_path = har_to_txt(har_path)
            with open(txt_path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
            self.assertEqual(lines[0], "Total entries: 1")
            self.assertEqual(lines[1], "403 | GET | text/html | https://example.com/page")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
