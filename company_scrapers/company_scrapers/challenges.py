import logging
import re
from urllib.parse import urlsplit

from scrapy.exceptions import IgnoreRequest
from scrapy.http import HtmlResponse

logger = logging.getLogger(__name__)

_COUNTRY_BLOCK_IFRAME_RE = re.compile(
    r"<iframe\b[^>]*\bsrc\s*=\s*[\"'][^\"']*"
    r"(?:countryblock|country-block|geoblock|geo-block)"
    r"[^\"']*[\"']",
    re.IGNORECASE,
)
_ACCESS_RESTRICTION_RE = re.compile(
    r"<title[^>]*>\s*403\s*</title>|"
    r"not available in your country|"
    r"not available in your region|"
    r"due to regulatory requirements|"
    r"due to geolocation|"
    r"website is not available",
    re.IGNORECASE,
)


class ChallengeDetected(IgnoreRequest):
    """The downloader encountered a verification page."""


def is_geo_block_response(response) -> bool:
    """Detect an origin country/geo/access-restriction page."""
    if response is None:
        return False
    body = getattr(response, "body", b"") or b""
    if not isinstance(body, bytes):
        body = str(body).encode("utf-8", errors="ignore")
    body_text = body.decode("utf-8", errors="ignore")
    return bool(
        _COUNTRY_BLOCK_IFRAME_RE.search(body_text)
        or _ACCESS_RESTRICTION_RE.search(body_text)
    )


def is_cloudflare_block_response(response) -> bool:
    """Detect Cloudflare WAF block pages (not interactive challenges).

    Example: HTTP 403 with title ``Attention Required! | Cloudflare`` and body
    ``Sorry, you have been blocked``. These usually mean the current proxy IP
    is blocked, so the scraper should rotate proxies / fall back.
    """
    if response is None:
        return False
    status = getattr(response, "status", None)
    body = getattr(response, "body", b"") or b""
    if isinstance(body, str):
        body = body.encode("utf-8", errors="ignore")
    body_lower = body.lower()
    if not body_lower:
        return False
    if b"sorry, you have been blocked" in body_lower:
        return True
    if b"error 1020" in body_lower or b"error code: 1020" in body_lower:
        return True
    if b"you are unable to access" in body_lower and b"cloudflare" in body_lower:
        return True
    if (
        status in {403, 429}
        and b"attention required" in body_lower
        and b"cloudflare" in body_lower
        and b"cloudflare ray id" in body_lower
    ):
        return True
    return False


def is_challenge_response(response) -> bool:
    """Detect if a response is a Cloudflare challenge page.

    Single source of truth shared by the challenge middleware and the
    Cloudflare session middleware.
    """
    if response is None:
        return False

    # Check cf-mitigated header
    if response.headers.get("cf-mitigated", b"").lower() == b"challenge":
        return True

    # Only HTML-ish responses have a title/body we can inspect safely.
    if not isinstance(response, HtmlResponse) and not hasattr(response, "css"):
        return False

    try:
        title = " ".join(response.css("title::text").get("").lower().split())
    except Exception:
        title = ""

    # Check title for known challenge phrases
    if title in {"verify you are human", "are you a robot?", "captcha challenge"}:
        return True

    body = getattr(response, "body", b"") or b""
    if not isinstance(body, bytes):
        body = str(body).encode("utf-8", errors="ignore")

    # Origin/geo-block pages are access restrictions just like challenges;
    # route them through the same retry/fallback flow.
    if is_geo_block_response(response):
        return True
    if is_cloudflare_block_response(response):
        return True

    # Check for "just a moment" with challenge platform
    if title.startswith("just a moment") and b"/cdn-cgi/challenge-platform/" in body:
        return True

    # Check HTTP status codes often associated with challenges
    if response.status in {403, 429, 503}:
        try:
            widgets = response.css(".g-recaptcha, .h-captcha, .cf-turnstile, iframe[src*='recaptcha']")
            if widgets:
                return True
        except Exception:
            pass

    # Strong body markers only — avoid false positives from words like
    # "verify" or "robot" appearing in ordinary page content, and from
    # Cloudflare's legitimate JSD snippet (/cdn-cgi/challenge-platform/
    # scripts/jsd/main.js) embedded on normal rendered pages.
    body_lower = body.lower()
    strong_markers = (
        b"verify you are human",
        b"checking your browser",
        b"cf-challenge",
        b"cf_chl_opt",
        b"challenge-error-text",
        b'id="challenge-form"',
        b"cf-browser-verification",
    )
    if any(marker in body_lower for marker in strong_markers):
        return True
    if (
        b"/cdn-cgi/challenge-platform/" in body_lower
        and b"/scripts/jsd/" not in body_lower
        and len(body) < 50000
    ):
        return True

    return False
# note: Cloudflare JSD snippets on legitimate pages are excluded above.


def is_age_verification_response(response) -> bool:
    """Detect if a response is an age verification page.

    Conservative detection: requires age-gate wording in the title or body.
    A bare age-like form input alone is not enough (legitimate search/profile
    forms can contain such inputs).
    """
    if response is None or not hasattr(response, "css"):
        return False

    try:
        title = " ".join(response.css("title::text").get("").lower().split())
    except Exception:
        title = ""

    body = getattr(response, "body", b"") or b""
    if isinstance(body, bytes):
        body_lower = body.decode("utf-8", errors="ignore").lower()
    else:
        body_lower = str(body).lower()

    # Title-based signs
    age_title_keywords = (
        "age verification",
        "verify your age",
        "age restriction",
        "are you 21",
        "are you 18",
        "21+",
        "18+",
    )
    if any(keyword in title for keyword in age_title_keywords):
        return True

    # Body-based signs. Only inspect compact documents: large real content
    # pages commonly contain "18+" / "over 18" responsible-gambling footers.
    body_age_keywords = (
        "you must be 21",
        "you must be 18",
        "must be at least 21",
        "must be at least 18",
        "over 21",
        "over 18",
        "age verification",
        "age restricted",
        "legal drinking age",
    )
    if len(body_lower) <= 150000 and any(
        keyword in body_lower for keyword in body_age_keywords
    ):
        return True

    return False


class ChallengeMiddleware:
    @classmethod
    def from_crawler(cls, crawler):
        return cls(crawler.stats)

    def __init__(self, stats):
        self.stats = stats

    def process_response(self, request, response):
        if response.headers.get("cf-mitigated", b"").lower() == b"challenge":
            outcome = "cloudflare_challenge"
        elif is_cloudflare_block_response(response):
            outcome = "cloudflare_denied"
        elif is_geo_block_response(response):
            outcome = "site_restriction"
        elif is_challenge_response(response):
            outcome = "verification_required"
        elif response.status == 403:
            outcome = "access_denied"
        elif response.status == 429:
            outcome = "rate_limited"
        elif response.status >= 500:
            outcome = "server_error"
        else:
            return response

        host = urlsplit(request.url).hostname
        ray = response.headers.get("cf-ray", b"").decode("ascii", "replace")
        self.stats.inc_value(f"capture/http/{outcome}")
        logger.warning("capture host=%s stage=http outcome=%s status=%s ray=%r latency_s=%s",
                       host, outcome, response.status, ray[:80],
                       request.meta.get("download_latency"))
        if outcome in {"rate_limited", "server_error"}:
            return response
        # IgnoreRequest ends the download before session recovery sees the page.
        raise ChallengeDetected(f"{outcome} on {host}")
