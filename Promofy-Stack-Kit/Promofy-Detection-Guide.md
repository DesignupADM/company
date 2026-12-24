# Identifying iGaming suppliers from rendered HTML and HAR

**Promofy • Research and implementation guide | 23 December 2026**

## 1. What the research supports

The strongest observable fact is often small. A browser received a match tracker. An operator displayed a game with a studio label. A page contains a button for a loyalty widget. Store those facts independently. They can lead to a good discovery question even when the core platform is unknown.

The regression-tested registry contains **308 rules for 159 distinct provider labels** plus **2 generic storefront JSON catalogue extractor templates**, with 213 distinct source links. This expands the prior CRM, platform, storefront, SDK, analytics, frontend and studio mappings. Product labels, parent groups and studios can overlap. The count is a research inventory, not a count of detectable deployments.

| Evidence family | Rules | What the system can say |
|---|---:|---|
| Script URLs | 36 | A documented public client resource was referenced or delivered. |
| Endpoint/path matches | 106 | A documented API endpoint, bundle filename or branded asset path was delivered. |
| Calls, commands, paired configuration, imports and component markup | 19 | Markup or inline code refers to a component. |
| Game supplier labels | 40 | A named supplier appears in a catalogue context. |
| Exact game titles | 49 | A title matches a documented game. Treat the title alone as a hint. |
| Product and vendor credit patterns | 56 | An attribution line names the product or vendor. Check role, brand, market and date. |
| Storefront JSON catalogue extractors | 2 | Matched public storefront APIs are projected into supplier/title catalogue rows using configured JSON paths. |

The 161 client-side/endpoint rules cover 105 vendor names across scripts, JS bundles, API/path endpoints, inline references and markup. The 56 credit rules cover 31 vendor names, including several with no verified distinctive public web marker in this review. Treat the other provider entries as content or credit evidence. Do not promote every provider label to a network signature without rule-level evidence.

Storefront JSON rules (`kind: "json"`) match a documented/observed public JSON API path and project rows with `list_path`, `supplier_paths` and `title_paths` (supporting `$`, dotted keys, `[index]` and `[*]`). Extracted supplier/title pairs are bounded, deduplicated and emitted as catalogue observations; raw response bodies are never exposed. Only row-level fields are recorded, not unrelated response content.

### Source method

Vendor setup guides support exact examples of client assets, commands and elements. Public package entries support import names. Provider game catalogues support title associations. Vendor product pages and operator announcements support product relationships. The DOM selectors, spelling variants and attribution grammar are implementation heuristics. A product page does not establish a particular operator deployment. The companion CSV and JSON link each rule to its source. Some integration references come from published or indexed examples that can change or become unavailable.

## 2. Recommended processing order

1. **Scope one page.** Keep capture ID, brand, legal entity, market, page type, timestamp, device, language, consent state and access status outside the evidence payload. One brand can have different technology in separate jurisdictions.
2. **Reject incomplete coverage.** Do not classify a login page, access challenge or restricted page as an operator's product page. Keep the original successful observation and record the failed check.
3. **Match cheap facts first.** Inspect script sources, a few specific markup attributes, inline initialization references, explicit product credits and game rows. Index the asset registry by exact normalized host. Compare case-sensitive path components. Ignore query strings, fragments and all tenant values.
4. **Check the HAR.** Match the same allowlisted public assets against GETs, and match documented endpoint/path rules against successful responses. Path rules may constrain host, host suffix/prefix and HTTP methods. Accept successful script-like or endpoint responses; a 302/303 followed by a successful target hop is recorded as `redirect_followed` rather than failed. Distinguish cached, missing-type and rejected entries. A 200 response with HTML at a JavaScript URL is excluded. An identical tag plus one or many corresponding network rows counts as one component observation.
5. **Handle catalogues separately.** Join studio and title within a single card or public game row. Never pair a logo and a game just because they appear on the same page. Keep incompatible pairs for review.
6. **Record findings.** Aggregate by capture, provider and role. Evaluate chronology across captures in PostgreSQL. Repeated sightings improve freshness but are not independent commercial sources.
7. **Confirm commercial roles.** A reviewer checks a current announcement, explicit operator disclosure or buyer confirmation. Only then consider setting a primary supplier on the relevant buying unit.

## 3. Integration research by business function

### CRM and engagement

| Provider | Useful distinction | Common mistake |
|---|---|---|
| [Fast Track](https://www.fasttrack.ai/en/resources/integration/channels/on-site-notifications-and-rich-inbox/front-end-implementation) | On-site loader, paired configuration and loader invocation are separate cues. | Treating a generic variable or commented example as a live inbox. |
| [Smartico](https://help.smartico.ai/welcome/technical-guides/front-end-integration) | General initialization, opening the gamification UI and opening the [inbox](https://help.smartico.ai/welcome/technical-guides/front-end-integration/extended-integration) have separate rules. | Equating a base library with all modules or a button with execution. |
| [Optimove](https://developer.optimove.com/docs/initializing-the-sdk) | The Web SDK can be inserted by a tag manager. A rendered page and HAR can provide complementary evidence. | Inferring a deployment of [gamification products](https://www.optimove.com/solutions/igaming/gamification) from the base SDK. |
| [Xtremepush](https://docs.xtremepush.com/docs/web-sdk-import) | The command queue can exist before loading. The loader may be hosted locally. | Treating a missing vendor domain as absence. |
| [Customer.io](https://docs.customer.io/integrations/data-in/connections/javascript/js-source-proxy/) | There are legacy and current installations. First-party hosting can obscure the origin. | Matching generic analytics calls. |
| [Braze](https://braze.com/docs/developer_guide/sdk_repository_guides/web) and [Iterable](https://github.com/Iterable/iterable-web-sdk) | CDN names and package names have different visibility. | Expecting an import name to survive bundling. |
| [Bloomreach](https://documentation.bloomreach.com/engagement/docs/javascript-sdk-integration) | Keep old and new Exponea names under one provider. | Reporting two separate CRMs. |
| [Solitics](https://solitics.com/crm-marketing/) | Use explicit disclosures and named deployments when no reliable public loader is available. | Inventing a domain rule to fill a coverage gap. |

For Salesforce, CleverTap, SAP Emarsys and OneSignal, retain the observed web function. A personalization SDK, web tracking and push notifications can coexist with a different CRM.

### Gamification, rewards and loyalty

Use the specific Smartico entry points, [Ziqni package references](https://www.npmjs.com/package/%40ziqni-tech/gamification-ux-package) and [Captain Up widget kit](https://captainup.com/assets/widget/client-kit.html) as component evidence. Treat [Soft2Bet MEGA](https://www.soft2bet.com/services/gamification), Promofy, Gameball, Xtremepush Loyalty and Optimove Gamification credits as claims. Promofy's [older widget guide](https://promofy.gitbook.io/integration-options/integrations/web-integration/casino/widget/embeded-iframe) describes a production address supplied separately. Its development example was excluded. Confirm production names with the product owner before adding them.

A prize wheel, points, cashback or missions identify a mechanic. They do not identify who built it. A vendor-specific widget may serve only one campaign. If a business uses both a CRM and a gamification supplier, retain both.

### Platform, PAM and sportsbook

The most important data model distinction is between the player account system, casino platform, sportsbook interface, betting engine, odds feed and UI widgets. A single page can contain evidence for several suppliers.

| Observation | Maximum inference before review |
|---|---|
| [DATA.BET widget bootstrap and element](https://docs.data.bet/widgets/integration/) | Sports widget. The [SPA library](https://docs.data.bet/betting/spa-v2/integration/) has a separate rule. Loading its bootstrap does not guarantee rendering. |
| [Sportradar Match Tracker](https://docs.sportradar.com/resources/widgets/docs/match-tracker/match-tracker) | Sports content widget only. Leave ORAKO unset. |
| [Kambi Odds Feed+](https://www.kambi.com/news-insights/resources/news/kambi-reveals-expanded-product-suite-becoming-the-home-of-premium-sports-betting-solutions-kambi/) | A named feed can stand alone. Generic Kambi credit stays vendor-only. |
| [BetConstruct BetChain Core](https://sdk.betconstruct.com/) | A shared client SDK can support several modules. Require explicit evidence to assign a PAM or engine. |
| [EveryMatrix](https://everymatrix.com/branding-and-press-materials/) | Preserve historical GamMatrix, OddsMatrix, CasinoEngine and SlotMatrix names alongside the newer master brand. Do not infer every module from the umbrella name. |
| [GiG CoreX and SportX](https://www.gig.com/news/gig-expands-partnership-with-jupiter-via-migration-of-7th-brand-onto-full-stack-technology-suite/) | A named deployment can establish two roles. Record the original publication date. |
| [BETBY and Lebull](https://betby.com/blog/betby-accelerates-polish-expansion-with-major-lebull-partnership/) | A sportsbook migration can retain the prior frontend. Visual continuity is weak evidence about the underlying service. |
| [Pragmatic Solutions and Altenar](https://pragmatic.solutions/news/pragmatic-solutions-i-gaming-platform-and-altenar-secure-major-collaboration) | A platform offering an integration does not establish any individual operator's adoption. |

The credit matcher requires a short attribution line such as “Powered by GiG CoreX”. It is intentionally conservative. It does not infer a supplier from a logo carousel, HTML comments, arbitrary prose, shared CDNs, generic terms such as “PAM”, or guessed URL fragments. A local case study can quote another company's credit, so review the context before writing a relationship.

### Game content and aggregation

The public [Hub88 supplier reference](https://docs.hub88.io/developer-docs/supplier-api-reference/games-api) illustrates that the game name and supplier can be represented as separate fields. These fields are generic and never identify Hub88. [SOFTSWISS](https://www.softswiss.com/game-aggregator/) illustrates why one integration can supply many studios.

- **Best catalogue evidence.** The same row has an exact supplier and an exact title belonging to that supplier. Example — Pragmatic Play and [Sweet Bonanza](https://www.pragmaticplay.com/en/games/sweet-bonanza-slot/). This does not identify Pragmatic Solutions as the operator's PAM.
- **Careful matching.** [NetEnt's Gonzo’s Quest](https://games.evolution.com/slots/gonzos-quest/) and [Red Tiger's Gonzo’s Quest Megaways](https://redtiger.com/games/gonzos-quest-megaways) must stay distinct. Never strip sequel numbers, Megaways or reskin names during normalization.
- **Title collisions.** Aviator, Andar Bahar and Wheel of Fortune can appear as generic or licensed titles. Keep title hints out of confirmed supplier totals. Review conflicts instead of picking the better-known studio.
- **Catalogue distribution.** Aggregators, studio networks, original producers and operators have different roles. Multiple provider labels in a filter can be a dormant list. Track “listed in this capture” separately from “playable in this market”.

Only casino scope enables catalogue parsing. The generic DOM adapters accept data-game-provider, data-game-studio or data-studio. A data-provider field requires data-game-title or data-game-name on the same node. A provider-marked filter button or logo is a weaker label. For nested cards, adapt the site's public display markup into one supplier/title pair per card. If only a JavaScript-rendered list is available in the HAR, explicitly identify a single reviewed, non-personal public catalogue entry. Never infer the supplier by searching all body strings.

### Adjacent components

Intercom, LiveChat, Zendesk and Crisp concern customer support. Mixpanel, PostHog and Google tags provide web analytics or tag-management clues. Stripe and PayPal client libraries indicate UI assets only. These observations cannot establish payment volumes, player deposits, processor exclusivity, acquisition budgets or annual GGR.

## 4. Data contract and review policy

| Output state | Store as | Next action |
|---|---|---|
| asset_delivered | Matching successful JS response | Check page scope, embed origin and product role. |
| asset_revalidated | Matching 304 | Record cache evidence separately. |
| endpoint_observed | Successful documented API/path or branded asset response | Verify role, deployment and scope; endpoint/media reference only. |
| redirect_followed | 302/303 chain whose later hop succeeded | Treat as followed redirect; do not mark the rule failed. |
| reference_only | Tag, inline call, button, import or markup | No runtime inference. Review blocked or disabled components. |
| untyped_response | Matching path with missing MIME | Seek better supporting evidence. |
| catalogue_pair | Same-row studio and title | Record displayed content. |
| supplier_label / filter_label | Named supplier in a row or filter | Verify current games and market. |
| title_hint | Exact title without a known supplier | Keep out of confirmed counts. |
| attribution_text | Explicit product or vendor credit | Verify site ownership, scope, role and date. |
| Empty findings | No match in inspected inputs | Never replace an existing relationship with “absent”. |

The report also returns warnings, exclusions by rule, conflicting rule pairs and a registry hash. Review the signal array when several cues exist. Example — a script tag plus a 403 is a reference plus a failed request. Identical evidence in HTML and the HAR must not earn double confidence.

**Suggested PostgreSQL key** — capture ID + registry hash + provider + component + rule ID. Keep raw capture references in the restricted evidence store. Put pending observations in a separate table. A reviewed relationship should record brand, market, role, provider, deployment status, supporting source, effective date, review date and reviewer. Maintain several rows when vendors coexist. Keep publication time distinct from capture time. Never automatically transfer a group relationship to a subsidiary.

**Change detection.** Compare the same market, page type, access state and consent setting. Two successful comparable captures may justify a review task for a new component. Repeated observations do not confirm a contract. A missing component on two visits is a possible change, never automatic evidence of churn. Route potential migrations to research before assigning intent points.

## 5. Data handling and runtime

[Playwright](https://playwright.dev/python/docs/api/class-browser) supports HAR recording with response content omitted. Use that for routine metadata analysis. Close the browser context before processing. [Chrome's sanitized export](https://developer.chrome.com/docs/devtools/network/reference/) excludes some sensitive headers by default. URLs, bodies and other fields may still contain sensitive material. Never send raw capture data to a model or a CRM.

- Use a dedicated public, logged-out capture for one page and only permitted sources. Record a restricted status on a challenge. Protect local archives, restrict access and delete raw files according to a defined retention policy.
- The default streaming pass selects method, URL, status, MIME type, optional resource type and page reference. It does not use cookies, headers, POST bodies, response text, IP addresses or user identifiers as features. It still decodes the input JSON. [ijson](https://github.com/ICRAR/ijson) streams events rather than materializing a list of all entries.
- [HAR 1.2](https://github.com/ahmadnassri/har-spec/blob/master/versions/1.2.md) permits absent page references. Multi-page files need explicit selection. Page attribution can include nested frames and ad creatives. An observed asset may belong to an embed. The parser does not inspect arbitrary script bundles, service-worker caches or WebSocket messages.
- Only the opt-in game projection reads one selected body. Inspect its scope first. A page-specific index must not be reused across files. For frequent use, prefer a normalized game-row projection from a reviewed adapter.
- The parser intentionally has no active discovery, access-control workarounds or runtime code execution. Consent, bundling, self-hosting, lazy loading, server-side integrations and captured page coverage can all cause misses.

## 6. Pilot and validation

Start with existing approved captures for 30–50 brands that have independently known supplier relationships. Include mixed stacks, affiliates, game reviews, operators with in-house technology, and unavailable pages. Label by brand × market × role × date. Set aside entire brands for a holdout to avoid template leakage. Treat unknown truth as unknown.

1. Run home, casino, sportsbook and rewards captures separately. Compare default metadata against optional reviewed catalogue rows.
2. Review false positives by rule ID. Track exact role precision, recall on known-positive pages, unknown rate, conflicting pairs and cost per completed page. Count a correct vendor assigned to the wrong role as a role error.
3. Keep noisy matches as review-only. As a proposed release gate, seek at least 95% observed precision on independently labelled component findings with at least 20 reviewed positives per relevant class. Report raw counts. Small samples do not establish statistical certainty.
4. Recheck docs and rule drift quarterly and on vendor rebrands. Keep legacy aliases. Add a positive fixture, nearby negative and conflict case before enabling each rule.
5. Send reviewed summaries to Twenty. A useful outreach question is “Who owns matchday engagement today?” Avoid claiming the company uses a primary system based on a browser asset.

The included tests are synthetic. They exercise the registry and safety boundaries, not production detection accuracy. No real operator HTML/HAR pair was supplied for this validation.
