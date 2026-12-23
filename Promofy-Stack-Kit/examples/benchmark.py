"""Repeatable synthetic smoke benchmark for the default streaming path."""

import json
import tempfile
from pathlib import Path
from time import perf_counter

from stack_evidence import analyze


def run():
    template = {
        "request": {
            "method": "GET",
            "url": "https://static.example.invalid/placeholder",
        },
        "response": {
            "status": 200,
            "content": {"mimeType": "image/png", "text": "A" * 2048},
        },
    }
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "sample.har"
        with f.open("w", encoding="utf8") as out:
            out.write('{"log":{"entries":[')
            for _ in range(10000):
                out.write(json.dumps(template) + ",")
            template["request"]["url"] = (
                "https://cdn.onesignal.com/sdks/web/v16/OneSignalSDK.page.js"
            )
            template["response"]["content"]["mimeType"] = "application/javascript"
            out.write(json.dumps(template) + "]}}")
        html = (
            '<div data-game-provider="Playngo" data-game-title="Reactoonz"></div>'
            * 1000
        )
        start = perf_counter()
        result = analyze(html, f, scope="casino")
        seconds = perf_counter() - start
        assert result["coverage"]["har"]["entries_considered"] == 10001
        assert len(result["findings"]) == 2
        print(
            f"{f.stat().st_size / 1e6:.2f} MB | 10001 entries | 1000 game cards | {seconds:.3f} s | 2 components"
        )


if __name__ == "__main__":
    run()
