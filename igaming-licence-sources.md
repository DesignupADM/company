# Gambling licence sources and lookup flow

25 December 2026 · Implementation guide for Scrapy, Prefect and PostgreSQL

Build a local index from regulator publications. A lookup should read saved evidence without waiting for a regulator website. Treat the index as a dated record of what each source published.

## Source list

The first 15 rows follow [iGregulator’s published scope](https://igregulator.io/methodology/). Gibraltar and Georgia are additional sources. The scope column describes what to collect for this project. Some registers publish more.

| Code | Official source | What to collect and verify |
|---|---|---|
| UKGC | [Great Britain](https://www.gamblingcommission.gov.uk/public-register/businesses/download) | Join businesses, licence activities, trading names and domains by account number. Preserve white-label flags. Check product scope before assigning a domain to a particular activity. |
| MGA | [Malta](https://www.mga.org.mt/licensee-hub/licensee-register/) | Check the licensee verification page for the exact domain, licence and status. Compare the [enforcement register](https://www.mga.org.mt/licensee-hub/enforcement-register/). |
| CW | [Curaçao](https://www.cga.cw/en/133i348441001) | Follow the current online gaming and enforcement PDF links. Keep company number, licence, dates and provisional conditions. Require separate certificate evidence for a domain. |
| KH | [Kahnawà:ke](https://gamingcommission.ca/interactive-gaming/permit-holders/) | Interactive gaming and client service provider authorisations. Check notices for changes to a permit. |
| AN | [Anjouan](https://anjouangaming.com/license-register/) | B2B and B2C, numbers, dates and domains. Check [suspensions](https://anjouangaming.com/enforcement/suspended-licences/) and [revocations](https://anjouangaming.com/enforcement/revoked-licences/). |
| TGC | [Tobique](https://thetgc.ca/license-holders/) | Holder, type and expiry. Require a verified seal to link a domain. If blocked, retain dated evidence and queue manual review. |
| IOM | [Isle of Man](https://www.isleofmangsc.com/gambling/supervision/online-gambling-licensee-register/) | Compare the download, profiles and [former holders](https://www.isleofmangsc.com/gambling/supervision/former-online-gambling-licence-holders/). Review disagreements. |
| ON | [iGaming Ontario](https://igamingontario.ca/en/operator/operators) | Contracted operators and their sites. Record directory presence separately from AGCO registration details. |
| SE | [Sweden](https://www.spelinspektionen.se/licens-o-tillstand/licensregister/) | Commercial online gaming and betting only. Filter the workbook by licence class. |
| ES | [Spain](https://www.ordenacionjuego.es/operadores-juego/operadores-licencia/operadores) | National online operator profiles, general and specific licences and domains. Exclude regional land-based gaming and state lotteries. |
| BE | [Belgium](https://www.gamingcommission.be/en/operators/licences) | A+, B+ and F1+ online lists only. Verify the link manually before automating it. It was inaccessible during review. |
| DE | [Germany](https://www.gluecksspiel-behoerde.de/de/fuer-spielende/uebersicht-erlaubter-anbieter-whitelist) | Virtual slots, online poker, sports and internet horse betting. Exclude state-issued online casino approvals and lotteries. |
| CO | [Colombia](https://www.coljuegos.gov.co/publicaciones/301841/juegosonline/) | Online concessions. Preserve contract number, holder and website. |
| UA | [Ukraine](https://playcity.gov.ua/) | Follow the licence register link to the current document. Keep issuing decisions and original wording for online casino, poker and bookmaking. |
| PH | [Philippines](https://www.pagcor.ph/regulatory/pdf/App%20Kits/List-of-PAGCOR-Accredited-Gaming-System-Administrators-and-Registered-Brands-and-Domain-Names-URLs.pdf) | Domestic accredited gaming system administrators, brands, URLs and suspension notes. Exclude offshore licences and physical outlets. |
| GI | [Gibraltar](https://www.gamblingdivision.gov.gi/licence-holders) | B2B and B2C licence holders and approved brand PDFs. A brand alone cannot establish a domain. |
| GE | [Georgia](https://www.rs.ge/GamblingBusiness) | Company ID, permit class, number and term. Filter out promotional draws and unrelated permits. |

## Prefect workflow

Run steps 1–5 on a schedule. Run step 6 when a company enters your research queue or someone requests a lookup.

1. **Refresh sources daily.** Run one adapter per register. Prefer official downloads, then HTML, then permitted browser rendering. Follow source policies, rate limits and retry instructions. Stop on challenges. Keep a run ID, original URL, retrieval time in UTC, content hash, parser version and permitted snapshot reference.
2. **Validate before publishing.** Stage each run. Check headers, pagination, identifiers and unusual drops against the last complete run. Failures and partial reads leave the previous published data intact. Repeated identical reads can update last observation time without duplicating records.
3. **Resolve entities.** Store holder, licence, domain, licence–domain links, observations and run history separately. Key the holder by registry and stable local identifier. Keep internal IDs separate from published numbers. Leave missing numbers null. Preserve amendments and previous names.
4. **Reconcile decisions.** Compare dated enforcement decisions to the same licence and period. Preserve raw wording and any qualifier. Send unresolved conflicts to review. Missing rows after repeated complete reads can become “no longer listed”. Only explicit evidence supports “revoked”.
5. **Enrich domains separately.** Use RDAP for registrar and registration events. Cache by registrable domain. Keep the original host for licence matching. A website footer or seal is a lead until corroborated by an official source.
6. **Answer lookups on demand.** Normalise case, internationalised hostnames and trailing dots. Preserve subdomains. Query exact host links across all relevant registers. Return every supported holder and product. Put similar names and related hosts in alternatives. Report missing coverage separately from a negative search.

## Mapping the supplied 711casino.com example

This illustrates the supplied 19 December 2026 observation. It is not a new verification.

| Output | Evidence and rule |
|---|---|
| query.domain | 711casino.com |
| match.operator, jurisdiction, license_number | 711 Malta Limited, MGA, MGA/B2C/1112/2025 from the [MGA verification page cited in the sample](https://authorisation.mga.org.mt/verification.aspx?lang=EN&company=1ff88edd-a218-463f-a2de-566d3112a60b&details=1). Generate your own internal licence ID. |
| match.status, upstream_status, status_observed_at | active, Licensed, 2026-12-19T03:31:27.873Z. Keep the status source URL with this observation. |
| match.matched_domain, domain_status | 711casino.com, active. Keep the link’s own observation time and verification URL. Leave association unknown unless supported. |
| match.expires_at | null. No licence expiry was supplied. |
| domain_registration | [Verisign RDAP](https://rdap.verisign.com/com/v1/domain/711casino.com) supplied OVH sas and a domain expiry of 17 May 2027. Keep its read time independent. |
| _meta | Record the actual query time, last successful source read, source URL, coverage gaps and freshness. Recalculate freshness at query time. Never copy the example’s fresh flag. |
| verdict, confidence | For a fresh, explicit, active licence and exact active host link, report licensed in that jurisdiction with high match confidence. If stale, show the last observation and require rechecking. For a miss, report no match in the checked sources. |

## Rollout checks

Start with UKGC for bulk joins, MGA for verification pages and Anjouan for multi-domain records. Test one domain with two holders, a white-label domain, a failed refresh, a missing expiry and a suspended licence. Confirm that the same snapshot can run twice without creating duplicates.

[iGregulator](https://igregulator.io/) is an optional comparison service. Its [coverage endpoint](https://api.igregulator.io/v1/health/coverage) describes its own reads. Track yours independently. Review each source’s reuse conditions before commercial distribution. [iGregulator’s terms](https://igregulator.io/terms/) restrict bulk reuse and require written agreement to resell raw API responses.
