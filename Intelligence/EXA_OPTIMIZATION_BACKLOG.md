# Exa Optimization — Linear Development Backlog

**Suggested Linear project:** Exa Adaptive Research Engine Optimization  
**Goal:** Evolve the current static 4-direction Exa research stage into an
adaptive, evidence-driven, cost-controlled research engine that discovers new
entities, produces commercially actionable buying signals, and feeds unresolved
findings into the Gemini self-learning loop.

**Existing architecture to preserve:**
- `Intelligence/runners/exa_runner.py` — Exa API collection + bounded raw artifact
- `Intelligence/analyzers/exa_research.py` — grounded claims/evidence states
- `Intelligence/enrichment_planner.py` — selective research trigger
- `Intelligence/entity_resolution.py` — entity/ownership reconciliation
- `Intelligence/regulatory/` — official regulator adapters/records
- `Intelligence/normalized_store.py` — normalized Supabase tables including
  `company_research_directions` and `company_research_claims`
- `Intelligence/supabase_store.py` — report/index persistence
- Bunny S3 — raw/analysis artifact storage
- DeepSeek (`deepseek-chat`) — final narrative generation

---

## Phase 1 — Adaptive Research Planner

### EXA-1: Build adaptive Exa research planner — ✅ Implemented

**Priority:** Urgent  
**Estimate:** 1–2 days  
**Labels:** `exa`, `research-planner`, `cost-optimization`, `phase-1`  
**Depends on:** None

**Description**
Replace the mandatory four-direction Exa stage with a deterministic planner that
decides which research directions to run based on existing evidence, missing
fields, conflicts, freshness, commercial value, and per-run budget.

**Scope**
- Create planner module/service (e.g. `Intelligence/exa_planner.py`).
- Accept company intake context: company name, domain, known entities,
  deterministic analyzers, regulatory records, historical Supabase rows.
- Evaluate each research direction against:
  - missing or stale fields
  - conflicting entity/licence/ownership evidence
  - current evidence coverage and unresolved gaps
  - commercial value/ICP priority
  - freshness TTL per information type
  - remaining budget and max request cap
- Output a plan containing selected directions, priority reasons, suggested
  search level, estimated cost/requests, and skipped reasons.
- Preserve a configuration fallback: `legacy_four_directions` mode.
- Persist plan decisions/audit metadata in Supabase/S3.

**Acceptance criteria**
- [x] Plan is deterministic for identical inputs and config.
- [x] Planner returns zero paid requests when evidence is complete/fresh.
- [x] Missing/conflicting licence evidence selects `licenses`.
- [x] Missing supplier categories selects `technology_and_suppliers` or targeted
      supplier direction.
- [x] Plan includes explicit reason codes for every selected and skipped item.
- [x] Unit tests cover empty/fresh/conflicting/high-value/budget-capped cases.
- [x] Existing four-direction behavior remains available behind a flag.

---

### EXA-2: Research routing, tiers, budgets, and cost controls

**Priority:** Urgent  
**Estimate:** 1–2 days  
**Labels:** `exa`, `routing`, `cost-optimization`, `phase-1`  
**Depends on:** EXA-1

**Description**
Introduce L0–L3 research routing and hard budget controls instead of using Deep
Search for every request.

**Tiers**
- **L0** — Existing evidence only; no Exa cost.
- **L1** — Lightweight search (news/announcements/document discovery).
- **L2** — Deep-Lite structured enrichment where schema support is verified.
- **L3** — Deep / Deep Reasoning for complex ownership, migrations, conflicts.

**Scope**
- Verify which Exa modes support required `outputSchema` and structured output.
- Map each direction to default tier and escalation condition.
- Add per-company, per-batch, daily and monthly budget limits.
- Add request count/cost accounting and cached-result reuse.
- Cache by normalized query context + direction + tier + source freshness.
- Emit audit fields: `tier`, `reason`, `estimated_cost`, `actual_cost`,
  `cache_hit`, `budget_remaining`.

**Acceptance criteria**
- [ ] Unsupported modes are rejected/fallback with explicit reason.
- [ ] Budget cap stops new paid calls and records `budget_exhausted`.
- [ ] Repeated identical research within TTL returns cached result (`0` API cost).
- [ ] Each planner decision maps to an L0–L3 tier.
- [ ] Tests verify fallback from unsupported Exa mode to `deep`.
- [ ] Batch summary reports request count, cache hits, and total cost.

---

## Phase 2 — Query Generation and Expanded Research Schemas

### EXA-3: Dynamic multilingual research query generator

**Priority:** High  
**Estimate:** 1–2 days  
**Labels:** `exa`, `queries`, `multilingual`, `phase-2`  
**Depends on:** EXA-1

**Description**
Generate Exa queries using discovered context instead of only
`Company Name (domain)`.

**Query context**
- Brand name, domain, legal entity, parent company, subsidiaries, known
  markets/jurisdictions, platform/technology categories, research intent,
  source preference, date restriction.

**Scope**
- Resolve canonical entity context from `companies`, `company_entities`,
  `company_domains`, `company_brands`, `company_providers` and regulatory data.
- Build disambiguated queries using legal entity/ownership context where known.
- Add language variants for priority markets: Spanish, Portuguese, German,
  French, Turkish, Georgian (configurable).
- Add source preference templates (official company sites, regulator registers,
  securities filings, supplier press releases, reputable press).
- Add date-window support for current/recent signals.
- Ensure raw query text is bounded/sanitized and citations remain attributable.

**Acceptance criteria**
- [ ] Query generator uses known legal entity/domain to avoid same-name confusion.
- [ ] Multilingual variants are generated only for relevant markets/locales.
- [ ] Date-restricted query templates work for buying signals/hiring.
- [ ] Unit tests validate context expansion, deduplication, and sanitization.
- [ ] Existing Exa request payload format remains backward compatible.

---

### EXA-4: Expand Exa research directions and schemas from 5 to 15

**Priority:** High  
**Estimate:** 2–3 days  
**Labels:** `exa`, `schemas`, `research-directions`, `phase-2`  
**Depends on:** EXA-1, EXA-3

**Description**
Add selective schemas for the 15 directions and expose their results in the
derived analyzer/normalized tables.

**Directions**
- Critical: `company_profile`, `management`, `licenses`,
  `technology_and_suppliers`, `technology_migrations`, `buying_signals`,
  `brand_domain_discovery`
- High: `funding_financials`, `corporate_structure`, `market_presence`,
  `commercial_partnerships`, `hiring_intelligence`,
  `competitor_relationships`, `regulatory_events`
- Medium: `product_strategy`

**Scope**
- Add bounded JSON schemas (respect Exa property/depth limits; split where
  needed) with fields for entities, dates, market/jurisdiction, status,
  citations, evidence details.
- Define source expectations and confidence guidance per direction.
- Map new claims into existing evidence semantics: cited/uncited external claim,
  review required, never promoted automatically to confirmed fact.
- Add direction metadata/registry with priority, default tier, schema version,
  freshness TTL, and commercial intent.
- Update `company_research_directions` / `company_research_claims` and add
  normalized tables where structurally appropriate (e.g. buying signals,
  relationships, migrations).
- Add backward compatibility for existing raw artifacts.

**Acceptance criteria**
- [ ] All 15 directions have versioned schema definitions and validation.
- [ ] Each direction can run independently and fail in isolation.
- [ ] Output is bounded and raw highlights stay excluded from derived digest.
- [ ] Claims preserve citations, confidence, evidence state and review flag.
- [ ] Existing four-direction tests still pass; new schema tests added.
- [ ] Direction metadata includes priority, default tier and refresh TTL.

---

## Phase 3 — Relationship and Commercial Intelligence

### EXA-5: Relationship intelligence graph in Supabase PostgreSQL

**Priority:** High  
**Estimate:** 2–3 days  
**Labels:** `exa`, `relationships`, `entity-resolution`, `phase-3`  
**Depends on:** EXA-4

**Description**
Normalize verified external findings into a reusable relationship graph layer in
Supabase PostgreSQL (no Neo4j required initially).

**Relationship fields**
- Source entity ID, target entity ID
- Relationship type (parent, subsidiary, brand operator, supplier, partnership,
  migration, acquisition, competitor relationship)
- Evidence state / verification status
- Market and jurisdiction
- First/last observed dates, announcement/effective dates
- Source citations and evidence references
- Status: current, historical, disputed, unverified

**Scope**
- Add migration for `company_relationships` / graph edge table (extend existing
  normalized relationship table or create dedicated relationship edges).
- Deduplicate relationships across Exa, regulatory data, deterministic tech
  detections and website disclosures.
- Preserve independent evidence per relationship and market scope.
- Add query helpers/views for supplier, brand, subsidiary and ownership graphs.
- Surface relationship types in normalized web-app tables.

**Acceptance criteria**
- [ ] Relationship entities deduplicate by canonical entity IDs.
- [ ] Each edge preserves evidence, citations, dates and status.
- [ ] Conflicting/unverified relationships are flagged, not auto-promoted.
- [ ] Market-scoped relationships remain distinct from global company claims.
- [ ] Migration + backfill script + tests added.

---

### EXA-6: Commercial buying signals detection

**Priority:** High  
**Estimate:** 2–3 days  
**Labels:** `exa`, `buying-signals`, `commercial-intelligence`, `phase-3`  
**Depends on:** EXA-4, EXA-5

**Description**
Detect and store commercially actionable events separately from static company
information, with timestamps, evidence, confidence and expiration.

**Signal examples**
- Hiring CRM managers / technical roles
- New market licence
- Sportsbook/platform migration announcement
- New funding round
- New loyalty/gamification programme
- New CMO appointment
- Acquisition of another operator
- New casino brand launch
- Public procurement/tender announcement

**Scope**
- Create normalized `company_buying_signals` table with signal type, observed
  event, inferred implication, direction/evidence, confidence, market, dates,
  expiration, source citations, review status.
- Keep observed events distinct from inferred buying signals.
- Add signal scoring/prioritization and deduplication/expiry.
- Add feed/query view for web app tables and alerts.
- Tests for signal classification and no over-claiming.

**Acceptance criteria**
- [ ] Hiring announcement is stored as observed event, not confirmed purchase.
- [ ] Inferred CRM investment is marked `inferred_signal` with evidence.
- [ ] Signals expire/hide according to configured TTL.
- [ ] Duplicate announcements deduplicate by source/event fingerprint.
- [ ] Web-app query returns active signals ordered by commercial priority.

---

## Phase 4 — Discovery and Self-Learning

### EXA-7: Autonomous company/entity discovery

**Priority:** Urgent  
**Estimate:** 2–3 days  
**Labels:** `exa`, `entity-discovery`, `growth`, `phase-4`  
**Depends on:** EXA-4, EXA-5

**Description**
Allow Exa to discover companies, brands, domains and relationships not currently
in the database from regulatory registers, supplier announcements, industry news,
and brand portfolios, then feed qualified candidates into the research queue.

**Scope**
- Add `discovered_entities` / queue table with source, evidence, confidence,
  relationship to known entity, status.
- Discovery sources: official regulatory registers, supplier customer
  announcements, industry news/acquisitions, brand portfolios.
- Entity resolution and qualification: dedupe, operator classification,
  ICP scoring, evidence verification.
- Queue new companies for pipeline; support discovery-depth limits and per-run
  budgets to prevent recursive runaway research.
- Record new discoveries back into relationship graph with provenance.
- Avoid auto-adding unverified entities as canonical companies without review.

**Acceptance criteria**
- [ ] Discovery extracts candidate companies/brands/domains with citations.
- [ ] Deduplication against existing domains/entities prevents duplicates.
- [ ] Candidates receive ICP/qualification status and review flag.
- [ ] Per-run/depth/budget limits are enforced and logged.
- [ ] Qualified candidates can be approved/enqueued into pipeline.
- [ ] Tests cover new entity discovery, duplicate suppression, and depth caps.

---

### EXA-8: Gemini discovery and Linear feedback loop integration

**Priority:** High  
**Estimate:** 2–3 days  
**Labels:** `gemini`, `linear`, `self-learning`, `phase-4`  
**Depends on:** EXA-7

**Description**
Connect Exa-discovered unresolved findings to the Gemini self-learning system
and Linear improvement tracking.

**Flow example**
1. Exa discovers a supplier not present in the 159-provider registry.
2. Gemini investigates public documentation and proposes classification and
   detection signatures.
3. Gemini/Linear creates an improvement issue with evidence and acceptance
   criteria.
4. Deterministic registry/detector is updated and verified.

**Scope**
- Define handoff contract between Exa discoveries, Gemini investigation and
  Linear issues.
- Add unresolved-discovery queue / tasks with provenance and priority.
- Add Linear issue creation/update adapter (idempotent by fingerprint).
- Store Gemini proposals/status back in Supabase with review flags.
- Keep automated proposals as unverified until human/deterministic validation.

**Acceptance criteria**
- [ ] Unknown suppliers/providers are queued as unresolved discoveries.
- [ ] Gemini input/output is stored with source evidence and confidence.
- [ ] Linear issue creation is idempotent and includes acceptance criteria.
- [ ] Proposal updates do not overwrite verified registry data automatically.
- [ ] Tests cover handoff payload, idempotency and failure isolation.

---

## Phase 5 — Freshness and Scheduling

### EXA-9: Freshness policies, scheduling, and change detection

**Priority:** High  
**Estimate:** 1–2 days  
**Labels:** `exa`, `freshness`, `scheduling`, `prefect`, `phase-5`  
**Depends on:** EXA-1, EXA-2

**Description**
Refresh each information category at an appropriate cadence instead of
re-researching all categories equally.

**Suggested TTLs**
| Information | Refresh |
|---|---|
| Buying signals | 3–7 days |
| Industry news | 7 days |
| Hiring intelligence | 7–14 days |
| Supplier partnerships | 14–30 days |
| Regulatory status | 7–30 days |
| Management | 30–60 days |
| Financial information | 90 days |
| Corporate ownership | 90 days |
| Founding/incorporation | 180–365 days |

**Scope**
- Store `observed_at`, `expires_at`, `last_researched_at` per direction/claim.
- Change detection / content hash / query cache before paid calls.
- Priority weighting for high-value operators.
- Prefect-compatible scheduling jobs and monitoring hooks.
- Exa Monitors for weekly news/partnerships/regulatory changes where useful.
- Report stale vs fresh coverage in pipeline readiness/database views.

**Acceptance criteria**
- [ ] Planner skips categories whose freshness window is still valid.
- [ ] Expired categories are automatically selected according to priority/budget.
- [ ] Change detection avoids re-billing unchanged cached results.
- [ ] Scheduled job definitions and manual CLI documented.
- [ ] Tests cover TTL boundaries and priority ordering.
- [ ] Freshness metadata queryable from normalized tables.

---

## Backlog summary

| Issue | Phase | Priority | Estimate | Depends on |
|---|---|---|---|---:|---|
| EXA-1 Adaptive research planner | 1 | Urgent | 1–2d | — |
| EXA-2 Routing, tiers, budgets | 1 | Urgent | 1–2d | EXA-1 |
| EXA-3 Dynamic multilingual queries | 2 | High | 1–2d | EXA-1 |
| EXA-4 15 research directions | 2 | High | 2–3d | EXA-1, EXA-3 |
| EXA-5 Relationship graph | 3 | High | 2–3d | EXA-4 |
| EXA-6 Buying signals | 3 | High | 2–3d | EXA-4, EXA-5 |
| EXA-7 Autonomous discovery | 4 | Urgent | 2–3d | EXA-4, EXA-5 |
| EXA-8 Gemini + Linear loop | 4 | High | 2–3d | EXA-7 |
| EXA-9 Freshness + scheduling | 5 | High | 1–2d | EXA-1, EXA-2 |

**Total estimated effort:** 14–23 development days.

**Recommended first three issues before 1,000-company scale:**
1. **EXA-1** Adaptive research planner
2. **EXA-7** Autonomous entity discovery
3. **EXA-8** Gemini discovery and Linear feedback loop
