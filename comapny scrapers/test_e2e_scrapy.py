"""End-to-end Scrapy test against a local HTTP fixture server.

Runs a real Scrapy crawl in a subprocess (fresh Twisted reactor) to verify:
- middleware retry on a Cloudflare-style challenge page
- age-gate response is dropped via IgnoreRequest
- HAR capture extension writes .har/.html files and attaches request.meta
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))


class _Handler(BaseHTTPRequestHandler):
    hits = {}

    def do_GET(self):
        if self.path == "/ok":
            self._send(200, b"<html><head><title>OK Page</title></head><body>ok</body></html>")
        elif self.path == "/challenge":
            n = _Handler.hits.get(self.path, 0) + 1
            _Handler.hits[self.path] = n
            if n == 1:
                self._send(
                    403,
                    b"<html><head><title>Verify you are human</title></head><body>challenge</body></html>",
                )
            else:
                self._send(
                    200,
                    b"<html><head><title>After Challenge</title></head><body>ok</body></html>",
                )
        elif self.path == "/age":
            self._send(
                200,
                b"<html><head><title>Age Verification</title></head><body>You must be 21 to enter</body></html>",
            )
        else:
            self._send(404, b"not found")

    def _send(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


SPIDER_SRC = """
import json
import os
import scrapy

class E2ESpider(scrapy.Spider):
    name = "e2e"
    start_urls = json.loads(os.environ["E2E_URLS"])

    def parse(self, response):
        har = response.request.meta.get("har_capture") or {}
        yield {
            "url": response.url,
            "title": response.css("title::text").get(),
            "har_status": har.get("status"),
            "har_file": har.get("har_file"),
            "html_file": har.get("html_file"),
        }
"""


class E2EScrapyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _Handler.hits = {}
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_crawl_flow(self):
        tmp = tempfile.mkdtemp(prefix="e2e_scrapy_")
        spider_path = os.path.join(tmp, "e2e_spider.py")
        with open(spider_path, "w", encoding="utf-8") as f:
            f.write(SPIDER_SRC)

        sessions_dir = os.path.join(tmp, "sessions")
        har_dir = os.path.join(tmp, "har")
        out_path = os.path.join(tmp, "out.json")

        env = os.environ.copy()
        env["E2E_URLS"] = json.dumps([
            f"{self.base}/ok",
            f"{self.base}/challenge",
            f"{self.base}/age",
        ])
        env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
        env["COMPANY_SCRAPERS_DISABLE_DOTENV"] = "1"
        env.pop("WEBSHARE_STICKY_PROXIES", None)
        env.pop("WEBSHARE_PROXY_LIST_URL", None)
        env.pop("WEB_SHARE_API_PLAN_ID", None)
        env.pop("BROWSERLESS_TOKEN", None)

        cmd = [
            sys.executable, "-m", "scrapy", "runspider", spider_path,
            "-s", "ROBOTSTXT_OBEY=False",
            "-s", "DOWNLOAD_DELAY=0",
            "-s", "CONCURRENT_REQUESTS_PER_DOMAIN=1",
            "-s", "LOG_LEVEL=ERROR",
            "-s", "CF_MAX_RETRIES=1",
            "-s", f"SESSION_DIR={sessions_dir}",
            "-s", f"HAR_CAPTURE_DIR={har_dir}",
            "-s", "HAR_CAPTURE_ENABLED=True",
            "-s", "HAR_CAPTURE_ASYNC=True",
            "-s", f"NETWORK_HAR_DIR={har_dir}",
            "-O", out_path,
        ]
        proc = subprocess.run(
            cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120
        )
        self.assertEqual(
            proc.returncode, 0,
            f"scrapy runspider failed\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )

        with open(out_path, "r", encoding="utf-8") as f:
            items = json.load(f)

        by_url = {item["url"]: item for item in items}
        self.assertIn(f"{self.base}/ok", by_url)
        self.assertIn(f"{self.base}/challenge", by_url)
        self.assertNotIn(f"{self.base}/age", by_url)

        # Challenge retry should land on the second (non-challenge) response
        self.assertEqual(by_url[f"{self.base}/challenge"]["title"], "After Challenge")

        for item in items:
            self.assertEqual(item["har_status"], 200)
            self.assertTrue(item["har_file"] and os.path.exists(item["har_file"]))
            self.assertTrue(item["html_file"] and os.path.exists(item["html_file"]))

        # Wait briefly for async writers (should already be flushed on engine_stopped)
        deadline = time.time() + 5
        while time.time() < deadline:
            files = os.listdir(har_dir) if os.path.isdir(har_dir) else []
            if len([x for x in files if x.endswith(".har")]) >= 2:
                break
            time.sleep(0.1)
        files = os.listdir(har_dir) if os.path.isdir(har_dir) else []
        self.assertGreaterEqual(len([x for x in files if x.endswith(".har")]), 2)
        self.assertGreaterEqual(len([x for x in files if x.endswith(".html")]), 2)

        # Full browser network capture + text summary from NetworkHarExtension
        self.assertIn("network_127.0.0.1.har", files)
        self.assertIn("network_127.0.0.1.txt", files)
        with open(os.path.join(har_dir, "network_127.0.0.1.txt"), "r", encoding="utf-8") as f:
            first_line = f.readline().strip()
        self.assertTrue(first_line.startswith("Total entries:"))


if __name__ == "__main__":
    unittest.main()
