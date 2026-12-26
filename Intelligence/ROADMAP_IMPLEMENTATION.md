# Intelligence Platform Implementation Notes

This file tracks the first implementation tranche of the strategic review
(entity resolution, contextual evidence, official regulatory adapters, coverage
reporting and a labelled benchmark).

## Implemented in this tranche

### 1. Shared evidence ledger

`Intelligence/evidence.py` defines a bounded evidence record with:

- `entity_id`, `claim_type`, `claim_value`, `source_url`, `source_type`
- `observed_at`, `published_at`, `market_scope`
- `evidence_state`, `verification_status`, `matching_rule`
- separate `source_confidence` and `entity_match_confidence`, plus overall `confidence`
- `review_required`

Evidence states cover technical observations, endpoints, catalogue,
operator disclosure, regulatory verification, provider disclosure, corporate
registry records, external claims and inferred relationships. Raw HTML/HAR
bodies, headers and secrets are never stored in evidence records.

### 2. Company entity resolution and contamination controls

`Intelligence/entity_resolution.py` runs after analyzers and writes
`analysis/entity_resolution.json` plus `final_report.json.entity_resolution`.

It resolves:

- Primary legal entity, related operating/licensee entities and aliases
- Brands and domains
- Licences and licence holders (including comma/suffix legal names)
- Typed relationships: `owns_company`, `subsidiary_of`, `operates_brand`,
  `operates_domain`, `holds_license`, `uses_provider`, `acquired_company`
- People with `current_claimed` / `former` / `transitioning` status and
  `decision_maker_candidate` flags so former executives are not presented as
  current decision-makers
- Funding rounds split into relevant rounds, no-funding notes and
  **quarantined unrelated same-name rounds** (`excluded_funding_rounds`,
  `excluded_research_claims`). This fixes same-name contamination such as the
  unrelated Thrill dating/action-sports/Thrill Holdings funding records.

The AI summary receives only this resolved structure and is instructed never to
attribute excluded claims to the researched operator.

### 3. JSON-LD and contextual provider extraction

`Intelligence/analyzers/contextual_evidence.py` extracts information already
present in static HTML:

- JSON-LD organization entities (`@graph` supported): legal name, URL, address,
  founding date, identifiers, parent organization
- Contextual provider/studio listings from explicit studio/provider filter
  links (`studioSlugs=`, `providerSlugs=`, `/providers/`, `/studios/`) and
  operator marketing lists such as "Here are the studios behind the games"

Contextual listings are kept separate from technical integration evidence:
they use `evidence_state: "operator_disclosure"`,
`not_game_catalogue_evidence: true` and `review_required: true`. `robots.txt`
and access-restricted pages are skipped.

### 4. Official regulatory register adapters

`Intelligence/regulatory/` provides normalized adapters for:

| Source | Access method | Notes |
|---|---|---|
| UKGC | Official daily ZIP of CSV datasets | Full domain/business/licence/trading-name join |
| MGA | Official JS register via optional Playwright | Pure parser for result-card rows; search suggestion required to avoid unfiltered results |
| Curaçao CGA | Official registry PDFs | Full register scraper (`Intelligence.regulatory.curacao_register`) discovers dated online/enforcement/land-based/certificate PDFs; per-domain adapter requires optional PDF text extractor (`pypdf`, `pdfminer` or `pdftotext`) and reports `pdf_parser_unavailable` otherwise |
| Kahnawà:ke KGC | Official HTML pages + public WordPress REST API | Full register scraper (`Intelligence.regulatory.kahnawake_register`) preserves IGL/CPA/KPL/CSPA/LDSA categories, CPA operator/URL rows, unlicensed URLs, land-based licensees and all notices; matches permit notices conservatively and flags conflicts for review |
| Anjouan Gaming | Official public register, suspended and revoked pages (embedded JSON) | Full register scraper (`Intelligence.regulatory.anjouan_register`) joins holders/licences/domains, preserves B2B/B2C/whitelabeling types and dates, matches enforcement by licence number with conflict flags; per-domain adapter includes suspended/revoked statuses |
| Tobique TGC | Official License Holders HTML table + official Tobique Shield validation endpoint | Full register/scraper (`Intelligence.regulatory.tgc_register`) preserves holder, B2B/B2C type and expiry; links domains only via verified seals; blocked register/validation challenges retain dated evidence and queue manual review |
| Isle of Man GSC | Official profiles page, current XLSX download, former holders page and XLSX download | Full register/scraper (`Intelligence.regulatory.iom_register`) preserves all four source views separately, parses XLSX with stdlib, links official profile domains and emits explicit review disagreements for source/former conflicts |
| iGaming Ontario | Official Operators directory page + AGCO registered operators page (with optional structured AGCO registration rows) | Full directory/scraper (`Intelligence.regulatory.ontario_register`) preserves contracted operators/sites/offerings, keeps directory presence separate from AGCO registration status/coverage and flags mismatches for review |
| Spelinspektionen SE | Official Licensregister page + LicenseRegistryExcel workbook | Full workbook/scraper (`Intelligence.regulatory.sweden_register`) filters to commercial online and commercial betting licence classes only, preserves Inlösar-ID/dates/status/sites and records excluded-class counts |
| DGOJ Spain ES | Official paginated operator directory + national online operator profile pages | Full directory/scraper (`Intelligence.regulatory.spain_register`) preserves general/specific licences, linked licence resolution documents, domains, brands, phishing/advertising flags and resolution histories; excludes regional land-based gaming and state lotteries and flags list/profile disagreements for review |
| Gaming Commission Belgium BE | Official licence overview/detail pages + official data-host rows.json for A+, B+, F1+ | Full register/scraper (`Intelligence.regulatory.belgium_register`) verifies the official online list links, collects only A+/B+/F1+ lists, preserves Dossier IDs/dates/establishments/split domains and records offline/land-based classes as excluded scope |
| GGL Germany DE | Official GGL whitelist HTML page (server-rendered operator/licence sections) | Full register/scraper (`Intelligence.regulatory.germany_register`) includes only Sportwetten, Virtuelle Automatenspiele, Online-Poker and Pferdewetten im Internet, preserves fields/websites/permit dates and excludes online casino approvals, land-based casinos, brokerage and lotteries |
| Coljuegos Colombia CO | Official Coljuegos online operators table (server-rendered HTML) | Full register/scraper (`Intelligence.regulatory.colombia_register`) preserves online concession holders, contract numbers/raw contract text/document URLs, licensed websites from the Sitio Web column, contact details and row indexes; keeps social/blog/email/contact links separate and flags malformed/missing values for review |
| PAGCOR Philippines PH | Official PAGCOR accredited gaming-system administrators PDF | Full register/scraper (`Intelligence.regulatory.philippines_register`) preserves domestic accredited gaming-system administrators, game offerings (including not-yet-commercial `*` markers), brands, registered domains/URLs and suspension notes with dates/status; excludes offshore licensees and physical outlets and flags missing/invalid/duplicate values for review |
| Gambling Division Gibraltar GI | Official Licence Holders page + Approved Brands PDFs | Full register/scraper (`Intelligence.regulatory.gibraltar_register`) preserves B2B/B2C licence-holder rows, aliases/t/a/former names, RGL licence numbers/types, approved brands, whitelabels, holder addresses/websites and document dates; excludes support-services rows and never infers a domain from a brand name |
| Revenue Service of Georgia GE | Official GamblingBusiness page + server-side jsGrid permit API | Full register/scraper (`Intelligence.regulatory.georgia_register`) preserves company IDs, legal forms, permit classes, permit numbers, term dates and addresses; filters out promotional draws and unrecognised unrelated permits, records no inferred domains and tracks exclusions in filter counts |
| PlayCity Ukraine UA | Official PlayCity homepage licence-register link → current official PDF | Full register/scraper (`Intelligence.regulatory.ukraine_register`) follows the current register document, keeps only online poker, online casino and bookmaking rows, and preserves holder/company ID/location, brands, published websites, issuing/amendment/termination decisions, issue dates and full original Ukrainian wording (including expiry, annulment and court wording); excludes land-based, equipment, outlet, service and premises sections |
| Estonia EMTA | Official HTML legal operator tables | Handles rowspan/colspan tables; licence numbers live in MTR link |

Collect with:

```bash
PYTHONPATH=. python3 -m Intelligence.runners.regulatory_runner casumo.com \
  --company-name "Casumo" \
  --company-name "Casumo Services Limited" \
  --company-name "Keep Limited" \
  --company-name "Recro Limited"
```

Or opt in during the pipeline with `--regulatory`. Collection writes
`raw/regulatory_<domain>.json`; the offline `regulatory` analyzer emits
normalized records with `evidence_state: "regulatory_verification"` and
refreshes Exa licence claims when an official register match is found.

### 5. Coverage reporting

`Intelligence/coverage.py` writes `analysis/coverage.json` and
`final_report.json.coverage`. It:

- Excludes `robots.txt` from substantive page coverage
- Separates complete, partial (`large_inline_omitted`), restricted and
  incomplete captures
- Reports `status`, `substantive_page_coverage`, `collection_success`, counts
  and notes

The AI summary is instructed not to describe collection as complete when
coverage is partial/restricted/incomplete/no-substantive-pages.

### 6. Labelled benchmark and regression harness

`Intelligence/benchmark.py` evaluates labelled operator profiles and writes a
result JSON (default `data/benchmark_results.json`):

```bash
PYTHONPATH=. python3 -m Intelligence.benchmark \
  --dataset Intelligence/benchmarks/operator_benchmark.json \
  --reports-root data \
  --output data/benchmark_results.json

# Fail when automated precision/coverage targets regress
PYTHONPATH=. python3 -m Intelligence.benchmark --fail-on-automated-targets
```

Starter dataset: `Intelligence/benchmarks/operator_benchmark.json` covers the
verified Thrill, Roobet, OlyBet, Casumo, Lussurio and BetUS profiles. It scores:

- Provider precision/recall (technical and contextual registry matches)
- Primary entity and legal-entity precision/recall
- Licence precision/recall
- Cross-entity contamination
- Evidence reference coverage
- Substantive collection coverage

The dataset schema is ready for expansion to 100 manually verified operators.
Contextual/catalogue provider scoring includes studio listings, provider filters
and resolved game-card providers. Operator-count and database-size targets
remain open by design.

### 7. Generic storefront JSON catalogue extractor

`stack_evidence` now supports `kind: "json"` rules that match public storefront
JSON API paths and project supplier/title rows using bounded JSON paths
(`$`, dotted keys, `[index]`, `[*]`). Two starter templates cover
`/api/front/producer/list` and `/api/front/lobby`. The engine streams only
matched JSON response bodies from HAR, enforces a 4 MiB payload cap and emits a
bounded `json_catalogue` summary (`rules`, `records`, `suppliers`, `titles`,
`pairs`) without exposing raw response bodies. This captures Lussurio's
109-producer directory and 240 unique lobby game rows automatically.

### 8. Game card / catalogue extraction and first-party detection

`contextual_evidence` now extracts:

- Game cards from operator launch/play links (`aria-label="Play ..."`, artwork
  images, `game`, `provider`, `partner` query parameters), with normalized
  title/artwork matching and optional provider-code mappings (`BS` -> Betsoft,
  `DRG` -> Dragon Gaming).
- Provider filter links with optional displayed game counts.
- First-party Comm100 assets/endpoints (`/miscellaneous/Comm100SharedJs`,
  `/livechat.ashx`, `/visitorside/...`, `/visitor.ashx`, `/campaign.ashx`),
  plus third-party Piwik PRO, Datadog RUM/Logs, Maze, Bootstrap, Font Awesome,
  Fingerprint, SiteScout, CloudFront and studio/title rules.

Game cards are emitted as `catalogue_observation`, kept separate from technical
integration evidence, added to entity resolution `uses_provider` links and
projected into the AI summary. HAR `.txt` URL summaries and failed-request paths
now redact sensitive query values and long opaque path tokens before storage or
AI projection.

### 9. Host-to-provider cross-linking

`ai_summary.py` now cross-links sibling vendor hosts under the same registrable
domain as an observed provider rule (for example `track-eu.customer.io` ->
Customer.io, `api.livechatinc.com` -> LiveChat, `*.sptpub.com` -> BETBY,
`code.gist.build` -> Gist) and carries host-level matches onto failed-request
annotations when path-specific rules do not match. Matched hosts are no longer
reported as unclassified observations.

### 10. Orchestration and evidence-resolution layer (second tranche)

Implemented on top of the existing components without rebuilding the pipeline:

- **Shared normalized evidence** — `Intelligence/evidence_normalizer.py` writes
  `analysis/evidence_normalized.json`: stable evidence IDs, capture/page scope,
  market, artifact refs, redacted paths, query *keys* only, status and
  first/third-party classification. Raw HTML, headers, bodies and query values
  never enter this layer.
- **Reusable registries** — `Promofy-Stack-Kit/build_registry.py` now also
  generates `provider_registry.json` (159 providers), `game_registry.json`
  (49 titles with aliases/artwork slugs) and `provider_code_mappings.json`
  (operator-scoped codes such as BetUS `BS` → Betsoft, `DRG` → Dragon Gaming).
- **Catalogue resolution** — `Intelligence/catalogue_resolution.py` applies
  explicit/provider-code/title/artwork/fuzzy resolution with ambiguity/conflict
  flags and reusable game mappings; game cards stay catalogue observations.
- **Central provider resolution** — `Intelligence/provider_resolution.py` merges
  technical findings, technology detections, catalogue cards, operator
  disclosures and supplier-relationship research claims into canonical provider
  records with separate relationship stages and `commercial_contract:
  "unverified"`.
- **Two-pass scope discovery** — `Intelligence/scope_discovery.py` assesses
  captured scopes vs missing intelligence (casino/slots/live dealer, sports,
  promotions/CRM, loyalty/gamification, privacy/cookie subprocessors, terms) and
  builds bounded Pass B targets from same-site links and captured
  robots/sitemap artifacts (`Intelligence/sitemap_discovery.py`). Sitemap URL
  sets/indexes provide exact casino, sports, promotions, terms and
  provider-filter targets; sensitive query keys are stripped while public
  locale/filter parameters are preserved. The spider supports
  `COMPANY_TARGET_URLS` / `COMPANY_TARGETED_ONLY`; pipeline runs Pass B only when
  gaps have candidate URLs.
- **Jurisdiction-aware regulatory flow** — official checks now run after
  preliminary entity resolution; `regulatory/routing.py` selects only adapters
  linked to resolved entities/jurisdictions/licence authorities, verifies
  official result domains, and records explicit statuses (`licence_claimed`,
  `official_record_matched`, `official_record_not_found`,
  `register_unavailable`, `jurisdiction_not_queried`,
  `enforcement_action_confirmed`, `market_exit_documented`).
- **Selective enrichment planner** — `Intelligence/enrichment_planner.py`
  produces free/cached/paid/network actions and explicit unresolved items from
  a reusable cache (`data/enrichment_cache.json`). The selective fifth Exa
  direction `technology_and_supplier_relationships` can be run alone and merged
  into the existing raw artifact without re-billing the baseline directions.
- **Reanalysis/reprocessing** — every layer is offline and deterministic over
  raw captures; historical captures can be reprocessed with
  `--no-scrapy --no-exa` to measure registry/resolution improvements without
  new browser or Exa spend.

## Remaining roadmap (next tranches)

- Expand the benchmark to 100 manually verified diverse operator profiles.
- Add live MTR licence-detail lookup for Estonia and enable Curaçao PDF parsing
  in the standard runtime dependency set.
- Add corporate/financial registry adapters (annual revenue, profit, employee
  count, ownership filings) with separate metric types.
- Add provider-partnership verification against official supplier sites and
  announcements (using the selective supplier-relationship direction and
  approval-gated enrichment cache).
- Expand payment/fraud/engagement detection categories and contextual
  extraction for additional storefront catalogue shapes (nested/language-keyed
  JSON, paginated APIs and non-standard field aliases).
- Build market-specific historical monitoring and commercial buying signals.
- Add contact enrichment, ICP scoring, customer API/dashboard and CRM outputs.
- Production orchestration controls: persistent queues, source policies,
  monitoring, caching, cost tracking and database persistence.
