"""Generate an offline synthetic archive. Never load the example HTML in a browser."""

import json
from pathlib import Path


def entry(url, mime, text="", status=200):
    return {
        "pageref": "page1",
        "startedDateTime": "2026-12-23T08:00:00Z",
        "time": 1,
        "request": {
            "method": "GET",
            "url": url,
            "httpVersion": "HTTP/2",
            "headers": [],
            "cookies": [],
            "queryString": [],
            "headersSize": -1,
            "bodySize": 0,
        },
        "response": {
            "status": status,
            "statusText": "OK" if status == 200 else "Forbidden",
            "httpVersion": "HTTP/2",
            "headers": [],
            "cookies": [],
            "content": {"size": len(text), "mimeType": mime, "text": text},
            "redirectURL": "",
            "headersSize": -1,
            "bodySize": len(text),
        },
        "cache": {},
        "timings": {"send": 0, "wait": 1, "receive": 0},
    }


if __name__ == "__main__":
    sample = {
        "log": {
            "version": "1.2",
            "creator": {"name": "Synthetic", "version": "1"},
            "pages": [
                {
                    "id": "page1",
                    "startedDateTime": "2026-12-23T08:00:00Z",
                    "title": "Example",
                    "pageTimings": {},
                }
            ],
            "entries": [
                entry(
                    "https://sdk.optimove.net/v2/websdk/?example=REMOVED",
                    "application/javascript",
                ),
                entry(
                    "https://widgets.sir.sportradar.com/demo/widgetloader",
                    "application/javascript",
                ),
                entry(
                    "https://example.invalid/catalogue",
                    "application/json",
                    json.dumps(
                        {"games": [{"product": "Play’n GO", "name": "Reactoonz"}]}
                    ),
                ),
                entry(
                    "https://lib.rewards.tech/loader/fasttrack-crm.js",
                    "text/html",
                    status=403,
                ),
            ],
        }
    }
    Path(__file__).with_name("page.har").write_text(
        json.dumps(sample, indent=2), encoding="utf8"
    )
