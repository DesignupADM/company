"""Versioned rendering settings for repeatable desktop captures."""

from contextlib import contextmanager

PROFILE_VERSION = 1


def context_options():
    return {
        "locale": "en-GB",
        "timezone_id": "Europe/London",
        "viewport": {"width": 1440, "height": 900},
        "screen": {"width": 1440, "height": 900},
        "device_scale_factor": 1,
        "is_mobile": False,
        "has_touch": False,
        "service_workers": "block",
        "color_scheme": "light",
        "reduced_motion": "no-preference",
    }


@contextmanager
def launch_browser(playwright, backend, headless, binary_location=None):
    if backend == "playwright":
        browser = playwright.chromium.launch(headless=headless)
        try:
            yield browser
        finally:
            browser.close()
        return
    if backend != "pydoll":
        raise ValueError(f"Unknown capture backend: {backend}")

    from pydoll.browser.options import ChromiumOptions
    from pydoll.sync import Chrome
    from .pydoll_fallback import _find_chrome_binary

    options = ChromiumOptions()
    options.add_argument("--no-sandbox")  # Same launch configuration as the existing worker.
    options.headless = headless
    options.binary_location = binary_location or _find_chrome_binary()
    with Chrome(options=options) as chromium:
        chromium.start()
        # Pydoll 3.0.1 assigns an available local debugging port at startup.
        yield playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{chromium.impl._connection_port}")
