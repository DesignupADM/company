# Operator benchmark baseline, 26 December 2026

**Release recommendation: hold.** The 15 saved profiles completed 126 of 145
substantive pages (86.9%, target 90%). In the entity replay, 255 of 272
evidence checks passed (93.75%, target 100%). Under current readiness rules
10 reports are partial and 5 failed. Historical summaries predate AI screening.
No fresh crawls, research or AI generations were run.

| Metric | Saved reports | Entity replay |
|---|---:|---:|
| Primary name matching | 7/8 | 6/8 |
| Verified permit and holder pairs | 5/11 | 6/11 |
| Evidence references | 256/273 | 255/272 |
| Technical provider label matches | 66/66 | 66/66 |

Eleven domains have at least one label and four contribute diagnostics only.
The existing six provider profiles are a regression set based on staged
analyses. Zero unexpected providers on those profiles does not establish a
population false-positive rate. The benchmark has no labelled true negatives.
The permit-pair check requires a verified record, source, holder ID and matching
name. Licence inventory scoring separately measures identifier presence in
research or register records, including unverified claims.

## Georgian alias follow-up

The table below preserves the initial replay. After the Georgian identity change,
the same saved inputs matched 11 of 11 permit-holder pairs, including all five
Crocobet records. The regression floor now requires 100% on this set.
The resolver checks a Georgian legal-entity ID and an explicit Georgian alias
against the register. This link does not establish website ownership. The
registry snapshot is shared with the benchmark, so this measures consistency
on these records. The release recommendation remains unchanged.

## Market-specific follow-up

The current replay retains Casumo Services Limited as the explicitly identified
principal company in the saved research. The [UKGC domain record](https://www.gamblingcommission.gov.uk/public-register/business/detail/domain-names/61549)
identifies Recro Limited for the UK. The [Grosvenor domain record](https://www.gamblingcommission.gov.uk/public-register/business/detail/domain-names/57924/)
identifies Rank Interactive (Gibraltar) Limited. Both UK market checks pass, and
primary names now match 7 of 8 labels. The remaining miss is Cloudbet.
Replay uses the saved report date for permit validity where available.
The original comparison and priorities below are retained for historical context.

## Replay by domain

A dash means no applicable label or measurement. Page counts measure captured
pages and exclude missing scopes. The readiness check also considers those gaps.

| Domain | Pages completed | Readiness | Primary name | Permit pairs | Evidence |
|---|---:|---|---|---:|---:|
| thrill.com | 5/5 | partial | Match | — | 7/7 |
| roobet.com | 2/2 | partial | — | — | 20/20 |
| olybet.eu | 2/2 | partial | Match | — | 22/22 |
| casumo.com | 8/9 | partial | Miss | — | 21/21 |
| lussurio1.com | 2/2 | partial | Match | — | 34/34 |
| betus.com.pa | 7/7 | partial | Match | — | 14/14 |
| grosvenorcasinos.com | 24/28 | partial | Match | 2/2 | 26/26 |
| maxbet.rs | 4/4 | partial | Match | — | 23/23 |
| cloudbet.com | — | failed | Miss | — | 0/17 |
| betlive.com | 51/51 | partial | — | 4/4 | 26/26 |
| crocobet.com | 21/21 | partial | — | 0/5 | 23/23 |
| adjarabet.com | 0/3 | failed | — | — | 14/14 |
| betwhale.ag | — | failed | — | — | 2/2 |
| goldennuggetcasino.com | 0/2 | failed | — | — | 12/12 |
| primebet.link | 0/9 | failed | — | — | 11/11 |

## Review priorities

1. Resolve the five Crocobet permit links using an independently supported
   company identifier for Full House LLC and შპს ფულ ჰაუსი. The Georgian
   register snapshot also feeds the pipeline, so its nine pairs check internal
   consistency. Avoid granting a match from transliteration alone.
2. Keep the existing Casumo label visible. The saved primary is Casumo Services
   Limited. Replay selects Recro Limited, the [UKGC domain holder](https://www.gamblingcommission.gov.uk/public-register/business/detail/domain-names/61549).
   Separate jurisdiction-specific operator labels from the global business name.
3. Refresh Cloudbet's legacy report, which lacks the needed analysis inputs.
   The [company disclosure](https://www.cloudbet.com/en/support/articles/107963-what-gambling-licenses-does-cloudbet-have)
   supplies the comparison name.
4. Review the 17 evidence gaps and expand independent labels before relying
   on precision estimates. The repository goal is 100 labelled operators.

The [dataset](operator_benchmark.json) includes the new label sources. Use the
[benchmark commands](../../README.md#operator-comparison) to regenerate local
JSON with detailed mismatches and readiness reasons.
