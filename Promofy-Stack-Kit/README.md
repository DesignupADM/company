# Promofy • Public integration evidence

**Python 3.10+ | Release 1.0 | Research snapshot 23 December 2026**

Given a single rendered public page and its matching HTTP Archive (HAR), return a list of observed components, evidence types and limitations. This offline package does not open a browser, fetch URLs, replay requests, execute page code, resolve unknown services or send anything to a CRM.

## Run the example

Run these commands in the extracted project directory. Use an isolated environment.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install .
python -m stack_evidence --scope casino --html examples/page.html.txt --har examples/page.har
python -m unittest discover -s tests
```

The default command looks at rendered markup and HAR metadata. To reproduce the full example in `examples/expected.json`, include the synthetic public game listing at zero-based HAR index 2.

```bash
python -m stack_evidence --scope casino --html examples/page.html.txt --har examples/page.har --public-games-entry 2 --supplier product
```

For this fictional page the second command yields nine component observations for eight provider names. Smartico has two separate roles. The failed Fast Track asset appears only under exclusions. No primary provider is assigned.

## Use in an existing Python worker

```python
from stack_evidence import analyze

report = analyze(
    html=rendered_html,          # str for the same page
    har=closed_local_har_path,   # optional local .har file
    scope="casino",
    page_ref=None,               # specify the HAR pageref for multi-page files
    restricted=False,            # populate from your access-policy decision
)
for finding in report["findings"]:
    print(finding["provider"], finding["component"], finding["state"])
```

For a Scrapy response, use `response.text` only when that response actually contains the rendered DOM. Otherwise supply the rendered snapshot from your browser stage. The pipeline example at `examples/worker_adapter.py` accepts a dict with capture ID, brand-market ID, time, scope, access, rendered_text and har_path. It returns a small record for the review queue. A regular Scrapy HTTP response alone cannot represent a browser's dependent requests.

Run the synchronous parser in a worker process after the capture is complete. Pass an artifact ID between Prefect tasks and resolve it to a trusted local path in the worker. Never pass raw HTML, HAR, request objects or parser exception text into orchestration logs.

### Game catalogues

Only use these options for a reviewed public list of game names and studios, never player, account, payment or personalised records. Game matching requires `scope="casino"`. Choose one input method in addition to the normal page.

1. Supply normalized display rows from an existing permitted site-specific extractor.

```python
report = analyze(html=rendered_html, har=closed_local_har_path, scope="casino",
                 catalogue=[{"supplier": "Play'n GO", "title": "Reactoonz"}])
```

2. Manually approve one public JSON listing in a capture. The exact entry index is per capture. Never reuse a hardcoded index across unrelated HARs.

```python
from stack_evidence import PublicGames, analyze
report = analyze(
    html=rendered_html, har=closed_local_har_path, scope="casino",
    public_games=PublicGames(entry=2, list_path="games", supplier="product", title="name"),
)
```

The optional entry must be a successful JSON GET containing an embedded plain or base64 body. Input cap is 4 MiB before base64 decoding, maximum 30,000 rows. The parser reads that selected object locally and projects just two display fields. An empty list path selects a root array. See `catalogue.py` for the other supported shapes. Use normalized rows for more complex shapes. Product and game-name keys are not an aggregator signature.

## Files

| File | Purpose |
|---|---|
| Promofy-Detection-Guide.md | Research findings, rule semantics, caveats and rollout |
| stack_evidence/rules.json | Canonical machine-readable rules and source links (asset, path/endpoint, inline, markup, credit and game rules) |
| Promofy-Stack-Indicators.csv | Analyst view rebuilt from JSON via `build_registry.py`. Leading @ characters are escaped for spreadsheet use. Use JSON for code. |
| stack_evidence/detector.py | HTML parser, exact asset matching and component scoring by evidence state |
| stack_evidence/har.py | Streaming HAR metadata and page scoping |
| stack_evidence/catalogue.py | Optional public catalogue projection |
| examples/ | Synthetic input, expected JSON, local benchmark and worker adapter |
| tests/ | Unit and integration tests, including rule-by-rule synthetic examples |
| build_registry.py | Rebuild CSV after changing JSON |

### Operational limits

- UTF-8 rendered HTML, up to 16 MiB via CLI or 16,777,216 characters via Python. Inline scripts above 256 Ki characters are skipped. The JS tokenizer is deliberately partial.
- Use an uncompressed HAR 1.2 JSON file with log.entries. Maximum 512 MiB, 250,000 entries, depth 96. No .zip, .har.gz or external body attachments. Close the browser context before parsing.
- Multiple page IDs require a page selection. When selected, entries without a matching pageref are excluded. If entries lack page IDs, the default assumes a single isolated capture and emits a warning. A page ID cannot distinguish all embedded subframes.
- Install dependency ijson 3.x. The streaming parser still decodes scalar values, including skipped payload strings. Keep worker memory limits. Treat files as sensitive even after a sanitized export.
- Results contain only registry IDs, provider and role names, fixed statuses, counts and warnings. Resolve a rule ID in the registry to inspect its source. Raw evidence belongs in your restricted storage.
- The CLI returns status 2 for an invalid capture. Library users should catch parsing errors at the worker boundary and log a fixed reason, as shown in the adapter.
- Build the CSV with `python3 build_registry.py` after changing the JSON; path rules include host/host_suffix/host_prefix/method constraints in `pattern_display`.
- To supersede a rule, version the registry, run the complete suite and update the golden fixture only after reviewing the diff. The registry hash changes when the file changes.
