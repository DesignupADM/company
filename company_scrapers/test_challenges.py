import unittest
from unittest.mock import Mock

from scrapy import Request
from scrapy.http import HtmlResponse, Response

from company_scrapers.challenges import ChallengeDetected, ChallengeMiddleware


class ChallengeTests(unittest.TestCase):
    def setUp(self):
        self.middleware = ChallengeMiddleware(Mock())
        self.request = Request("https://example.org/")

    def test_blocked(self):
        url = self.request.url
        responses = [
            Response(url, headers={"cf-mitigated": "challenge"}),
            HtmlResponse(url, body=b"<title>Verify you are human</title>"),
            HtmlResponse(url, status=503, body=b'<div class="cf-turnstile"></div>'),
            HtmlResponse(url, status=403, body=b'<div class="g-recaptcha"></div>'),
            HtmlResponse(
                url,
                status=403,
                body=b'<iframe src="https://countryblock.example/"></iframe>',
            ),
            HtmlResponse(
                url,
                status=403,
                body=(
                    b"<title>403</title><p>Due to regulatory requirements "
                    b"Example.com is not available in your country</p>"
                ),
            ),
            HtmlResponse(
                url,
                status=403,
                body=(
                    b"<title>Service Unavailable</title><p>We are unable "
                    b"to serve you right now due to geolocation.</p>"
                ),
            ),
            HtmlResponse(
                url,
                status=403,
                body=(
                    b"<html><head><title>Attention Required! | Cloudflare</title>"
                    b"</head><body>Sorry, you have been blocked. "
                    b"You are unable to access example.org. Cloudflare Ray ID: abc</body></html>"
                ),
            ),
        ]
        for response in responses:
            with self.assertRaises(ChallengeDetected):
                self.middleware.process_response(self.request, response)
        self.assertEqual(self.middleware.stats.inc_value.call_count, len(responses))

    def test_pass_through(self):
        url = self.request.url
        for response in (
            Response(url),
            HtmlResponse(url, status=429, body=b"Slow down"),
            HtmlResponse(url, body=b'<form><div class="g-recaptcha"></div></form>'),
            HtmlResponse(
                url,
                status=200,
                body=(
                    b"<html><head><title>Online Casino</title></head><body>"
                    b'<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
                    b"<h1>Real page</h1></body></html>"
                ),
            ),
        ):
            self.assertIs(self.middleware.process_response(self.request, response), response)
        self.middleware.stats.inc_value.assert_called_once_with("capture/http/rate_limited")
