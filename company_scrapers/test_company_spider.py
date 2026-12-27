"""Tests for the generic ``company`` spider.

Runs a real Scrapy crawl against a local HTTP fixture server to verify:
- DOMAIN / COMPANY_NAME settings resolve the start URL
- homepage plus one same-site link per iGaming scope is crawled
- non-scope / external / skipped links are ignored
- items are exported and HAR/HTML captures are written
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from company_scrapers.spiders.company import CompanySpider

ROOT = os.path.dirname(os.path.abspath(__file__))

HOME_HTML = """<!doctype html>
<html><head><title>Home Page</title>
<meta name="description" content="Fixture homepage">
<link rel="canonical" href="http://127.0.0.1/">
</head><body>
<h1>Welcome</h1>
<a href="/casino">Casino</a>
<a href="/sports">Sports</a>
<a href="/promotions">Promotions</a>
<a href="/promotions/poker/loyalty-club">Loyalty</a>
<a href="/terms-and-conditions">Terms and Conditions</a>
<a href="/about">About us</a>
<a href="/login/casino">Login</a>
<a href="https://example.org/casino">External casino</a>
</body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    hits = {}
    browser_hits = {}

    def do_GET(self):
        path = urlparse(self.path).path
        _Handler.hits[path] = _Handler.hits.get(path, 0) + 1
        if self.headers.get("Sec-Fetch-Mode") == "navigate":
            _Handler.browser_hits[path] = _Handler.browser_hits.get(path, 0) + 1
        if path == "/":
            body = HOME_HTML
        elif path in {
            "/casino",
            "/sports",
            "/promotions",
            "/promotions/poker/loyalty-club",
            "/terms-and-conditions",
        }:
            title = path.strip("/").replace("-", " ").title()
            body = (
                f"<!doctype html><html><head><title>{title}</title></head>"
                f"<body><h1>{title}</h1></body></html>"
            )
        else:
            body = "<html><head><title>Not Found</title></head><body>404</body></html>"
            data = body.encode("utf-8")
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class CompanySpiderConfigTests(unittest.TestCase):
    def test_domain_and_start_url_resolution(self):
        spider = CompanySpider(domain="example.com", company_name="Example")
        spider._configure()
        self.assertEqual(spider.domain, "example.com")
        self.assertEqual(spider.company_name, "Example")
        self.assertEqual(spider.start_url, "https://example.com/")

        local = CompanySpider(domain="127.0.0.1:8000")
        local._configure()
        self.assertEqual(local.domain, "127.0.0.1:8000")
        self.assertEqual(local.start_url, "http://127.0.0.1:8000/")
        self.assertEqual(local.company_name, "127.0.0.1:8000")

        full = CompanySpider(start_url="https://example.com/landing")
        full._configure()
        self.assertEqual(full.domain, "example.com")
        self.assertEqual(full.start_url, "https://example.com/landing")

        scheme = CompanySpider(domain="example.com", scheme="http")
        scheme._configure()
        self.assertEqual(scheme.start_url, "http://example.com/")

        targeted = CompanySpider(
            domain="example.com",
            target_urls='[{"url":"https://example.com/odds/","scope":"sports"}]',
        )
        targeted._configure()
        self.assertEqual(
            targeted.target_urls,
            [{"url": "https://example.com/odds/", "scope": "sports"}],
        )


class CompanySpiderScopedLinkTests(unittest.TestCase):
    def test_prefers_primary_product_page_over_guide(self):
        from scrapy.http import HtmlResponse

        spider = CompanySpider(domain="example.com")
        spider._configure()
        html = (
            "<html><body>"
            '<a href="/casino-guide/">Casino Guide</a>'
            '<a href="/online-casino/">Online Casino</a>'
            '<a href="/sportsbook/">Sportsbook</a>'
            "</body></html>"
        )
        response = HtmlResponse("https://example.com/", body=html.encode())
        links = {}
        for url, scope, source in spider._scoped_links(response):
            self.assertEqual(source, "html_anchor")
            links[scope] = url
        self.assertEqual(links["casino"], "https://example.com/online-casino/")
        self.assertEqual(links["sports"], "https://example.com/sportsbook/")


class CompanySpiderCrawlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _Handler.hits = {}
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_settings_driven_crawl_home_and_scoped_pages(self):
        tmp = tempfile.mkdtemp(prefix="company_spider_")
        sessions_dir = os.path.join(tmp, "sessions")
        har_dir = os.path.join(tmp, "raw")
        out_path = os.path.join(tmp, "items.json")

        env = os.environ.copy()
        env["COMPANY_SCRAPERS_DISABLE_DOTENV"] = "1"
        for key in (
            "WEBSHARE_STICKY_PROXIES",
            "WEBSHARE_PROXY_LIST_URL",
            "WEB_SHARE_API_PLAN_ID",
            "BROWSERLESS_TOKEN",
        ):
            env.pop(key, None)
        env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")

        cmd = [
            sys.executable, "-m", "scrapy", "crawl", "company",
            "-s", f"DOMAIN=127.0.0.1:{self.port}",
            "-s", "COMPANY_NAME=Test Operator",
            "-s", f"SESSION_DIR={sessions_dir}",
            "-s", f"HAR_CAPTURE_DIR={har_dir}",
            "-s", f"NETWORK_HAR_DIR={har_dir}",
            "-s", "HAR_CAPTURE_ENABLED=True",
            "-s", "HAR_CAPTURE_ASYNC=True",
            "-s", "ROBOTSTXT_OBEY=False",
            "-s", "DOWNLOAD_DELAY=0",
            "-s", "CONCURRENT_REQUESTS_PER_DOMAIN=1",
            "-s", "AUTOTHROTTLE_ENABLED=False",
            "-s", "CF_MAX_RETRIES=0",
            "-s", "RETRY_TIMES=0",
            "-s", "LOG_LEVEL=ERROR",
            "-O", out_path,
        ]
        proc = subprocess.run(
            cmd,
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"stdout={proc.stdout[-1000:]}\nstderr={proc.stderr[-1000:]}",
        )

        with open(out_path, "r", encoding="utf-8") as f:
            items = json.load(f)

        by_path = {urlparse(item["url"]).path: item for item in items}
        self.assertEqual(
            set(by_path),
            {
                "/",
                "/casino",
                "/sports",
                "/promotions",
                "/promotions/poker/loyalty-club",
                "/terms-and-conditions",
            },
        )
        self.assertEqual(len(items), len(by_path))
        self.assertEqual(by_path["/"]["scope"], "home")
        self.assertEqual(by_path["/"]["title"], "Home Page")
        self.assertEqual(by_path["/"]["meta_description"], "Fixture homepage")
        self.assertEqual(by_path["/"]["company_name"], "Test Operator")
        self.assertEqual(by_path["/"]["domain"], f"127.0.0.1:{self.port}")
        self.assertEqual(by_path["/casino"]["scope"], "casino")
        self.assertEqual(by_path["/sports"]["scope"], "sports")
        self.assertEqual(by_path["/promotions"]["scope"], "promotions")
        self.assertEqual(by_path["/promotions/poker/loyalty-club"]["scope"], "loyalty")
        self.assertEqual(by_path["/terms-and-conditions"]["scope"], "terms")

        # Non-scope, login, and external links are not crawled.
        self.assertNotIn("/about", _Handler.hits)
        self.assertNotIn("/login/casino", _Handler.hits)
        for scoped_path in (
            "/casino",
            "/sports",
            "/promotions",
            "/promotions/poker/loyalty-club",
            "/terms-and-conditions",
        ):
            # Playwright may navigate to each page for network HAR capture.
            visits = _Handler.browser_hits.get(scoped_path, 0)
            self.assertLessEqual(visits, 1, scoped_path)
            self.assertEqual(_Handler.hits.get(scoped_path), 1 + visits, scoped_path)
        self.assertGreaterEqual(_Handler.hits.get("/", 0), 1)
        self.assertGreaterEqual(sum(_Handler.hits.values()), 6)

        # HarCaptureExtension wrote paired .har + .html files.
        files = sorted(os.listdir(har_dir))
        self.assertTrue(any(name.endswith(".har") for name in files))
        self.assertTrue(any(name.endswith(".html") for name in files))


if __name__ == "__main__":
    unittest.main()
