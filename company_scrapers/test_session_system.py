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

from company_scrapers.browserless import _events_to_har, _write_bap_har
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

    def test_new_domains_distribute_across_available_proxies(self):
        sm = SessionManager(store_dir=self.tmp)
        proxies = [
            "http://u:p@1.1.1.1:8080",
            "http://u:p@2.2.2.2:8080",
            "http://u:p@3.3.3.3:8080",
        ]
        assigned = {
            domain: sm.get_sticky_proxy(domain, available_proxies=proxies)
            for domain in ("a.test", "b.test", "c.test")
        }
        self.assertEqual(set(assigned.values()), set(proxies))
        self.assertEqual(
            sm.get_sticky_proxy("a.test", available_proxies=proxies),
            assigned["a.test"],
        )
        rotated = sm.rotate_proxy("a.test", available_proxies=proxies)
        self.assertNotEqual(rotated, assigned["a.test"])
        self.assertIn(rotated, proxies)

    def test_blocked_proxy_is_skipped_until_cooldown_expires(self):
        sm = SessionManager(store_dir=self.tmp)
        proxies = [
            "http://u:p@1.1.1.1:8080",
            "http://u:p@2.2.2.2:8080",
            "http://u:p@3.3.3.3:8080",
        ]
        first = sm.get_sticky_proxy("one.test", available_proxies=proxies)
        sm.mark_proxy_blocked(first, cooldown_seconds=3600)
        self.assertTrue(sm.is_proxy_blocked(first))
        for domain in ("two.test", "three.test", "four.test"):
            self.assertNotEqual(sm.get_sticky_proxy(domain, available_proxies=proxies), first)
        sm.mark_proxy_blocked(first, cooldown_seconds=0)
        self.assertFalse(sm.is_proxy_blocked(first))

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
            pydoll_enabled=False,
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pydoll_startup_failure_leaves_http_available(self):
        self.mw.pydoll_enabled = True
        with patch("company_scrapers.middlewares.check_pydoll_browser",
                   side_effect=RuntimeError("browser unavailable")):
            self.mw._probe_pydoll()
        self.assertFalse(self.mw.pydoll_enabled)
        self.stats.set_value.assert_called_with("pydoll/browser_ready", False)
        self.assertIsNone(self.mw.process_request(Request("https://example.test/")))

    def test_proxy_applied_without_session(self):
        req = Request("https://brand-new.test/")
        self.assertIsNone(self.mw.process_request(req))
        self.assertEqual(req.meta.get("proxy"), "http://u:p@1.2.3.4:8080")

    def test_cloudflare_block_page_rotates_proxy_and_retries(self):
        proxies = ["http://u:p@1.1.1.1:8080", "http://u:p@2.2.2.2:8080"]
        self.sm._available_proxies = proxies
        self.sm.set_settings_ref(SimpleNamespace(
            getlist=lambda key, default=None: proxies if key == "WEBSHARE_STICKY_PROXIES" else (default or []),
            get=lambda key, default=None: default,
        ))
        mw = CloudflareSessionMiddleware(
            stats=self.stats, session_manager=self.sm,
            max_cf_retries=1, max_block_retries=2, pause_threshold=2, pause_seconds=60,
        )
        mw._available_proxies = proxies
        req = Request("https://blocked.test/")
        mw.process_request(req)
        first_proxy = req.meta.get("proxy")
        self.assertEqual(first_proxy, mw.session_manager.get_sticky_proxy("blocked.test"))
        block = HtmlResponse(
            "https://blocked.test/",
            status=403,
            body=(
                b"<html><head><title>Attention Required! | Cloudflare</title></head>"
                b"<body>Sorry, you have been blocked. Cloudflare Ray ID: abc</body></html>"
            ),
        )
        retry = mw.process_response(req, block)
        self.assertIsInstance(retry, Request)
        self.assertEqual(retry.meta.get("cf_block_proxy_retries"), 1)
        self.assertTrue(self.stats.inc_value.called)
        mw.process_request(retry)
        self.assertNotEqual(retry.meta.get("proxy"), first_proxy)

    def test_country_matched_proxy_pool_is_used_for_host(self):
        self.mw._available_proxies = ["http://u:p@8.8.8.8:8080"]
        self.mw._country_proxies = {"GB": ["http://u:p@9.9.9.9:8080"]}
        self.mw._domain_country_map = {"bet365.com": "GB"}
        gb_req = Request("https://www.bet365.com/")
        self.mw.process_request(gb_req)
        self.assertEqual(gb_req.meta.get("proxy"), "http://u:p@9.9.9.9:8080")
        other_req = Request("https://example.com/")
        self.mw.process_request(other_req)
        self.assertEqual(other_req.meta.get("proxy"), "http://u:p@8.8.8.8:8080")
        uk_tld_req = Request("https://www.unibet.co.uk/")
        self.mw.process_request(uk_tld_req)
        self.assertEqual(uk_tld_req.meta.get("proxy"), "http://u:p@9.9.9.9:8080")

    def test_cloudflare_block_uses_shared_then_residential_then_browserless(self):
        shared = ["http://u:p@1.1.1.1:8080", "http://u:p@2.2.2.2:8080"]
        residential = ["http://u:p@9.9.9.1:8080", "http://u:p@9.9.9.2:8080"]
        self.sm._available_proxies = shared
        self.sm.set_settings_ref(SimpleNamespace(
            getlist=lambda key, default=None: shared if key == "WEBSHARE_STICKY_PROXIES" else (default or []),
            get=lambda key, default=None: default,
        ))
        mw = CloudflareSessionMiddleware(
            stats=self.stats, session_manager=self.sm,
            max_cf_retries=1, max_block_retries=1, pause_threshold=2, pause_seconds=60,
            pydoll_enabled=False,
        )
        mw._available_proxies = shared
        mw._residential_proxies = residential
        block = HtmlResponse(
            "https://blocked.test/", status=403,
            body=b"<title>Attention Required! | Cloudflare</title> Sorry, you have been blocked",
        )
        req = Request("https://blocked.test/")
        mw.process_request(req)
        self.assertIn(req.meta.get("proxy"), shared)
        retry1 = mw.process_response(req, block)
        self.assertEqual(retry1.meta.get("proxy_tier"), "shared")
        self.assertEqual(retry1.meta.get("cf_block_proxy_retries"), 1)
        mw.process_request(retry1)
        self.assertIn(retry1.meta.get("proxy"), shared)
        retry2 = mw.process_response(retry1, block)
        self.assertEqual(retry2.meta.get("proxy_tier"), "residential")
        self.assertEqual(retry2.meta.get("cf_block_proxy_retries"), 1)
        mw.process_request(retry2)
        self.assertIn(retry2.meta.get("proxy"), residential)
        retry3 = mw.process_response(retry2, block)
        self.assertEqual(retry3.meta.get("proxy_tier"), "residential")
        self.assertEqual(retry3.meta.get("residential_proxy_retries"), 1)
        mw.process_request(retry3)
        self.assertIn(retry3.meta.get("proxy"), residential)
        mw._browserless_fallback = Mock(return_value=None)
        final = mw.process_response(retry3, block)
        self.assertIs(final, block)
        mw._browserless_fallback.assert_called_once()
        args, kwargs = mw._browserless_fallback.call_args
        self.assertEqual(args[1], "blocked.test")
        self.assertNotIn("proxy", kwargs)

    def test_pydoll_fallback_runs_after_browserless_failure(self):
        self.mw._available_proxies = ["http://u:p@1.1.1.1:8080"]
        self.mw.pydoll_enabled = True
        self.mw.pydoll_max_proxies = 1
        self.mw._browserless_fallback = Mock(return_value=None)
        self.mw._pydoll_fallback = Mock(return_value="pydoll-response")
        block = HtmlResponse(
            "https://blocked.test/", status=403,
            body=b"<title>Attention Required! | Cloudflare</title> Sorry, you have been blocked",
        )
        req = Request("https://blocked.test/")
        result = self.mw.process_response(req, block)
        self.assertEqual(result, "pydoll-response")
        self.mw._browserless_fallback.assert_called_once()
        self.mw._pydoll_fallback.assert_called_once()
        self.assertEqual(self.mw._pydoll_fallback.call_args.args[1], "blocked.test")

    def test_pydoll_fetch_success_marks_domain_and_returns_html(self):
        from company_scrapers import middlewares as mw_mod
        self.mw._available_proxies = ["http://u:p@1.1.1.1:8080"]
        self.mw.pydoll_enabled = True
        self.mw.pydoll_max_proxies = 1
        self.mw.network_har_enabled = True
        self.mw.network_har_dir = self.tmp
        req = Request("https://pydoll.test/")
        with patch.object(mw_mod, "pydoll_fetch", return_value={
            "html": "<html><title>Real Page</title><body>ok</body></html>",
            "title": "Real Page", "url": "https://pydoll.test/",
            "blocked": False, "proxy_used": True, "elapsed_seconds": 1.2,
            "network_har": {"har_path": "x.har", "entries": 7},
        }) as mock_fetch:
            response = self.mw._pydoll_fallback(req, "pydoll.test")
        self.assertIsNotNone(response)
        self.assertEqual(response.status, 200)
        self.assertIn(b"Real Page", response.body)
        self.assertIn("pydoll.test", self.mw._pydoll_domains)
        self.assertEqual(req.meta.get("network_har"), {"har_path": "x.har", "entries": 7})
        mock_fetch.assert_called_once()
        kwargs = mock_fetch.call_args.kwargs
        self.assertTrue(kwargs["har_path"].endswith("network_pydoll.test.har"))
        self.assertTrue(kwargs["html_path"].endswith("network_pydoll.test.html"))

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
    def test_browserless_event_har_preserves_redirects_and_final_document(self):
        events = [
            {
                "status": 307,
                "url": "https://www.example.com/",
                "method": "GET",
                "type": "document",
                "headers": [{"name": "Location", "value": "https://example.com/"}],
            },
            {
                "status": 200,
                "url": "https://example.com/",
                "method": "GET",
                "type": "document",
                "headers": [{"name": "content-type", "value": "text/html; charset=utf-8"}],
            },
        ]
        har = _events_to_har(
            events,
            "https://www.example.com/",
            "Example",
            "<html>final</html>",
            final_url="https://example.com/",
        )
        page = har["log"]["pages"][0]
        self.assertNotIn("%f", page["startedDateTime"])
        self.assertRegex(page["startedDateTime"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
        entries = har["log"]["entries"]
        self.assertEqual(entries[0]["response"]["redirectURL"], "https://example.com/")
        self.assertEqual(entries[1]["response"]["content"]["text"], "<html>final</html>")
        self.assertEqual(entries[1]["response"]["content"]["mimeType"], "text/html; charset=utf-8")

        tmp = tempfile.mkdtemp(prefix="bap_har_")
        try:
            har_path = os.path.join(tmp, "network_example.com.har")
            html_path = os.path.join(tmp, "network_example.com.html")
            result = _write_bap_har(
                events,
                "https://www.example.com/",
                "Example",
                "<html>final</html>",
                har_path,
                html_path=html_path,
                final_url="https://example.com/",
            )
            self.assertEqual(result["entries"], 2)
            self.assertTrue(os.path.isfile(har_path))
            self.assertTrue(os.path.isfile(html_path))
            self.assertTrue(os.path.isfile(result["txt_path"]))
            saved = json.loads(open(har_path, encoding="utf-8").read())
            self.assertEqual(saved["log"]["creator"]["name"], "ScrapyHAR-BrowserlessBAP")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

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

    def test_har_to_txt_redacts_sensitive_query_values(self):
        tmp = tempfile.mkdtemp(prefix="har_txt_redact_")
        try:
            har_path = os.path.join(tmp, "network_example.har")
            data = {
                "log": {
                    "entries": [{
                        "request": {
                            "method": "GET",
                            "url": "https://example.com/fp/abc?apiKey=SECRET_KEY&visitorGuid=SECRET_ID&normal=ok",
                        },
                        "response": {"status": 200, "content": {"mimeType": "text/javascript"}},
                    }]
                }
            }
            with open(har_path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            txt_path = har_to_txt(har_path)
            text = open(txt_path, encoding="utf-8").read()
            self.assertNotIn("SECRET_KEY", text)
            self.assertNotIn("SECRET_ID", text)
            self.assertIn("apiKey=%5BREDACTED%5D", text)
            self.assertIn("normal=ok", text)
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
