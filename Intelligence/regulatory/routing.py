"""Jurisdiction-aware regulatory routing and claim/record reconciliation.

Official checks run after preliminary entity resolution so the runner uses
resolved legal entities, brands and claimed jurisdictions/licence numbers rather
than blindly querying every register for the original company name.  The
routing layer also records explicit negative/coverage states instead of
collapsing everything into a single "no match" outcome.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

SCHEMA = "regulatory_plan/1"

STATUS_VOCABULARY = (
    "licence_claimed",
    "official_record_matched",
    "official_record_not_found",
    "register_unavailable",
    "jurisdiction_not_queried",
    "enforcement_action_confirmed",
    "market_exit_documented",
)

OFFICIAL_SOURCES: Dict[str, Dict[str, Any]] = {
    "ukgc": {
        "source_name": "Gambling Commission (UKGC)",
        "jurisdiction": "United Kingdom (Great Britain)",
        "official_domains": ["gamblingcommission.gov.uk", "www.gamblingcommission.gov.uk"],
        "jurisdiction_aliases": [
            "united kingdom", "uk", "great britain", "gb", "england", "scotland", "wales",
            "gibraltar", "gambling commission", "ukgc",
        ],
    },
    "mga": {
        "source_name": "Malta Gaming Authority (MGA)",
        "jurisdiction": "Malta",
        "official_domains": ["mga.org.mt", "mgalicenseeregister.mga.org.mt"],
        "jurisdiction_aliases": [
            "malta", "mga", "malta gaming authority", "mgalicenseeregister",
        ],
    },
    "curacao_cga": {
        "source_name": "Curaçao Gaming Authority (CGA)",
        "jurisdiction": "Curaçao",
        "official_domains": ["cga.cw", "www.cga.cw"],
        "jurisdiction_aliases": [
            "curacao", "curaçao", "cga", "curacao gaming authority",
            "curaçao gaming authority", "netherlands antilles",
        ],
    },
    "anjouan": {
        "source_name": "Anjouan Gaming Authority",
        "jurisdiction": "Anjouan, Union of the Comoros",
        "official_domains": ["anjouangaming.com", "www.anjouangaming.com"],
        "jurisdiction_aliases": [
            "anjouan", "comoros", "union of the comoros", "anjouan gaming authority",
        ],
    },
    "tgc": {
        "source_name": "Tobique Gaming Commission (TGC)",
        "jurisdiction": "Tobique First Nation (Neqotkuk), New Brunswick, Canada",
        "official_domains": [
            "thetgc.ca", "www.thetgc.ca",
            "validate.thetgc.ca", "seals.thetgc.ca",
            "validate.tobiquefirstnation.ca",
            "tobiquefirstnation.ca", "www.tobiquefirstnation.ca",
        ],
        "jurisdiction_aliases": [
            "tobique", "tgc", "tobique gaming commission", "tobique first nation",
            "neqotkuk", "tobique first nation (neqotkuk)",
        ],
    },
    "iom": {
        "source_name": "Isle of Man Gambling Supervision Commission (GSC)",
        "jurisdiction": "Isle of Man",
        "official_domains": [
            "isleofmangsc.com", "www.isleofmangsc.com",
        ],
        "jurisdiction_aliases": [
            "isle of man", "iom", "gambling supervision commission",
            "isle of man gambling supervision commission", "gsc isle of man",
        ],
    },
    "igaming_ontario": {
        "source_name": "iGaming Ontario / AGCO",
        "jurisdiction": "Ontario, Canada",
        "official_domains": [
            "igamingontario.ca", "www.igamingontario.ca",
            "agco.ca", "www.agco.ca", "iagco.agco.ca",
        ],
        "jurisdiction_aliases": [
            "igaming ontario", "igamingontario", "ontario",
            "agco", "alcohol and gaming commission of ontario",
            "igaming ontario directory", "ontario canada",
        ],
    },
    "spelinspektionen": {
        "source_name": "Spelinspektionen (Swedish Gambling Authority)",
        "jurisdiction": "Sweden",
        "official_domains": [
            "spelinspektionen.se", "www.spelinspektionen.se",
        ],
        "jurisdiction_aliases": [
            "sweden", "swedish", "spelinspektionen",
            "swedish gambling authority", "spelinspektionen license register",
            "sweden licence register",
        ],
    },
    "spain_dgoj": {
        "source_name": "Dirección General de Ordenación del Juego (DGOJ)",
        "jurisdiction": "Spain",
        "official_domains": [
            "ordenacionjuego.es", "www.ordenacionjuego.es",
        ],
        "jurisdiction_aliases": [
            "spain", "spanish", "dgoj", "ordenacionjuego",
            "direccion general de ordenacion del juego",
            "dirección general de ordenación del juego",
            "spanish gambling authority",
            "spain online gambling operator register",
            "spain licence register",
        ],
    },
    "belgium_gc": {
        "source_name": "Gaming Commission (Belgium)",
        "jurisdiction": "Belgium",
        "official_domains": [
            "gamingcommission.be", "www.gamingcommission.be",
            "data.gamingcommission.be",
        ],
        "jurisdiction_aliases": [
            "belgium", "belgian", "gaming commission belgium",
            "belgian gaming commission", "gaming commission",
            "kansspelcommissie", "commission des jeux de hasard",
            "belgium licence register", "belgium online licence list",
        ],
    },
    "germany_ggl": {
        "source_name": "Gemeinsame Glücksspielbehörde der Länder (GGL)",
        "jurisdiction": "Germany",
        "official_domains": [
            "gluecksspiel-behoerde.de", "www.gluecksspiel-behoerde.de",
        ],
        "jurisdiction_aliases": [
            "germany", "german", "ggl",
            "gemeinsame glücksspielbehörde der länder",
            "gemeinsame gluecksspielbehoerde der laender",
            "gluecksspiel-behoerde", "german gambling authority",
            "germany whitelist", "germany licence register",
        ],
    },
    "colombia_coljuegos": {
        "source_name": "Coljuegos (Colombia)",
        "jurisdiction": "Colombia",
        "official_domains": [
            "coljuegos.gov.co", "www.coljuegos.gov.co",
        ],
        "jurisdiction_aliases": [
            "colombia", "colombian", "coljuegos",
            "coljuegos online operators register",
            "coljuegos online operator register",
            "coljuegos juegos online",
            "colombia online gambling register",
            "colombia online concessions",
            "colombia licence register",
        ],
    },
    "philippines_pagcor": {
        "source_name": "Philippine Amusement and Gaming Corporation (PAGCOR)",
        "jurisdiction": "Philippines",
        "official_domains": [
            "pagcor.ph", "www.pagcor.ph",
        ],
        "jurisdiction_aliases": [
            "philippines", "philippine", "pagcor",
            "philippine amusement and gaming corporation",
            "pagcor accredited gaming system administrators",
            "pagcor accredited gaming system administrators register",
            "pagcor accredited operator list",
            "philippines accredited gaming system administrators",
            "philippines online gambling register",
            "philippines gaming licence register",
            "philippines licence register",
        ],
    },
    "gibraltar_gambling_division": {
        "source_name": "Gambling Division, HM Government of Gibraltar",
        "jurisdiction": "Gibraltar",
        "official_domains": [
            "gamblingdivision.gov.gi", "www.gamblingdivision.gov.gi",
        ],
        "jurisdiction_aliases": [
            "gibraltar", "gibraltarian", "gambling division",
            "gibraltar gambling division",
            "gambling division gibraltar",
            "hm government of gibraltar gambling division",
            "gibraltar licence holders",
            "gibraltar licence register",
            "gibraltar gambling licence",
            "gibraltar gambling licence holders",
            "gibraltar approved brands",
        ],
    },
    "georgia_revenue_service": {
        "source_name": "Revenue Service of Georgia (Gambling Business Permits Registry)",
        "jurisdiction": "Georgia",
        "official_domains": [
            "rs.ge", "www.rs.ge",
        ],
        "jurisdiction_aliases": [
            "georgia", "georgian", "revenue service georgia",
            "georgia revenue service", "rs.ge",
            "georgia gambling business permits registry",
            "georgia gambling business registry",
            "georgia gambling permits", "georgia permit register",
            "georgia gambling licence register",
            "georgia licence register",
        ],
    },
    "ukraine_playcity": {
        "source_name": "PlayCity — State Agency of Ukraine for Control over Gambling and Lotteries",
        "jurisdiction": "Ukraine",
        "official_domains": [
            "playcity.gov.ua", "www.playcity.gov.ua",
        ],
        "jurisdiction_aliases": [
            "ukraine", "ukrainian", "playcity", "play city",
            "державне агентство україни плейсіті",
            "плейсіті", "краіл", "країл",
            "state agency of ukraine for control over gambling and lotteries",
            "state agency for control over gambling and lotteries",
            "ukraine gambling licence register",
            "ukraine licence register",
            "ukraine gambling register",
        ],
    },
    "estonia_emta": {
        "source_name": "Estonian Tax and Customs Board (EMTA)",
        "jurisdiction": "Estonia",
        "official_domains": ["emta.ee", "www.emta.ee", "mtr.ttja.ee"],
        "jurisdiction_aliases": [
            "estonia", "estonian", "emta", "estonian tax and customs board",
        ],
    },
}

_ADAPTER_SOURCE_IDS = {
    "UKGCAdapter": "ukgc",
    "MGAAdapter": "mga",
    "CuracaoAdapter": "curacao_cga",
    "AnjouanAdapter": "anjouan",
    "TobiqueAdapter": "tgc",
    "IOMAdapter": "iom",
    "IsleOfManAdapter": "iom",
    "OntarioAdapter": "igaming_ontario",
    "IGamingOntarioAdapter": "igaming_ontario",
    "SwedenAdapter": "spelinspektionen",
    "SpelinspektionenAdapter": "spelinspektionen",
    "SpainAdapter": "spain_dgoj",
    "SpainDGOJAdapter": "spain_dgoj",
    "DGOJAdapter": "spain_dgoj",
    "BelgiumAdapter": "belgium_gc",
    "BelgiumGCAdapter": "belgium_gc",
    "BelgiumGamingCommissionAdapter": "belgium_gc",
    "GermanyAdapter": "germany_ggl",
    "GGLAdapter": "germany_ggl",
    "GermanyGGLAdapter": "germany_ggl",
    "ColombiaAdapter": "colombia_coljuegos",
    "ColombiaColjuegosAdapter": "colombia_coljuegos",
    "ColjuegosAdapter": "colombia_coljuegos",
    "PhilippinesAdapter": "philippines_pagcor",
    "PhilippinesPAGCORAdapter": "philippines_pagcor",
    "PAGCORAdapter": "philippines_pagcor",
    "PagcorAdapter": "philippines_pagcor",
    "GibraltarAdapter": "gibraltar_gambling_division",
    "GibraltarGamblingDivisionAdapter": "gibraltar_gambling_division",
    "GibraltarGDAdapter": "gibraltar_gambling_division",
    "GIAdapter": "gibraltar_gambling_division",
    "GeorgiaAdapter": "georgia_revenue_service",
    "GeorgiaRevenueServiceAdapter": "georgia_revenue_service",
    "GeorgiaRSAdapter": "georgia_revenue_service",
    "GEAdapter": "georgia_revenue_service",
    "UkraineAdapter": "ukraine_playcity",
    "UkrainePlaycityAdapter": "ukraine_playcity",
    "UkrainePlayCityAdapter": "ukraine_playcity",
    "PlayCityAdapter": "ukraine_playcity",
    "EstoniaAdapter": "estonia_emta",
}
_ENFORCEMENT_RE = re.compile(
    r"\b(?:revoked|suspended|cancelled|canceled|surrendered|enforcement|"
    r"fine|penalty|withdrawn)\b",
    re.I,
)
_MARKET_EXIT_RE = re.compile(
    r"\b(?:exit(?:ed|ing)?\s+[^.]{0,60}\bmarket|withdrew\s+from|withdrawn\s+from|"
    r"ceased\s+operations|market\s+exit|pulled\s+out\s+of)\b",
    re.I,
)


def _norm(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _matches_domain(host: str, domains: Sequence[str]) -> bool:
    host = str(host or "").lower().strip(".")
    if not host:
        return False
    for domain in domains:
        domain = str(domain or "").lower().strip(".")
        if not domain:
            continue
        if host == domain or host.endswith("." + domain) or domain.endswith("." + host):
            return True
    return False


def source_authenticity(source_id: Any, source_url: Any) -> Dict[str, Any]:
    """Check whether a result URL belongs to the known official register."""
    sid = str(source_id or "").strip()
    expected = OFFICIAL_SOURCES.get(sid)
    try:
        host = (urlsplit(str(source_url or "")).hostname or "").lower().rstrip(".")
    except ValueError:
        host = ""
    if not expected:
        return {
            "source_id": sid,
            "verified": False,
            "status": "unknown_source_metadata",
            "source_url_host": host,
            "expected_official_domains": [],
            "note": "Source not in reviewed official-register registry; verify independently.",
        }
    verified = _matches_domain(host, expected.get("official_domains") or [])
    return {
        "source_id": sid,
        "verified": bool(verified),
        "status": "official_domain_verified" if verified else "source_domain_mismatch",
        "source_url_host": host,
        "expected_official_domains": list(expected.get("official_domains") or []),
        "note": (
            "Result URL matches a reviewed official regulator domain."
            if verified
            else "Result URL does not match the reviewed official regulator domain; treat record as unverified."
        ),
    }


def adapter_for_jurisdiction(value: Any) -> Optional[str]:
    text = _norm(value)
    if not text:
        return None
    best = None
    best_len = 0
    for source_id, metadata in OFFICIAL_SOURCES.items():
        for alias in metadata.get("jurisdiction_aliases") or []:
            alias_norm = _norm(alias)
            if not alias_norm:
                continue
            if text == alias_norm or alias_norm in text:
                if len(alias_norm) > best_len:
                    best = source_id
                    best_len = len(alias_norm)
    return best


def adapter_source_id(adapter: Any) -> str:
    source_id = str(getattr(adapter, "source_id", "") or "").strip()
    if source_id:
        return source_id
    return _ADAPTER_SOURCE_IDS.get(type(adapter).__name__, "")


def _claimed_licences(results: Dict[str, Any], entity_resolution: Dict[str, Any]) -> List[Dict[str, Any]]:
    claims: List[Dict[str, Any]] = []
    seen = set()
    exa = results.get("exa_research") if isinstance(results.get("exa_research"), dict) else {}
    directions = exa.get("directions") if isinstance(exa.get("directions"), dict) else {}
    licenses_section = directions.get("licenses") if isinstance(directions.get("licenses"), dict) else {}
    content = licenses_section.get("content") if isinstance(licenses_section.get("content"), dict) else {}
    for index, row in enumerate(content.get("licenses") or []):
        if not isinstance(row, dict):
            continue
        claim = {
            "claim_source": "exa_research.licenses",
            "authority": str(row.get("authority") or "").strip(),
            "jurisdiction": str(row.get("jurisdiction") or "").strip(),
            "license_type": str(row.get("license_type") or "").strip(),
            "license_number": str(row.get("license_number") or "").strip(),
            "status": str(row.get("status") or "").strip(),
        }
        key = (claim["authority"].casefold(), claim["jurisdiction"].casefold(), claim["license_number"])
        if key in seen:
            continue
        seen.add(key)
        claims.append(claim)
    for row in entity_resolution.get("licenses") or []:
        if not isinstance(row, dict):
            continue
        if row.get("source_type") == "official_regulatory_register":
            continue
        claim = {
            "claim_source": "entity_resolution.licenses",
            "authority": str(row.get("authority") or "").strip(),
            "jurisdiction": str(row.get("jurisdiction") or "").strip(),
            "license_type": str(row.get("license_type") or "").strip(),
            "license_number": str(row.get("license_number") or "").strip(),
            "status": str(row.get("status") or "").strip(),
        }
        if not any(claim.values()):
            continue
        key = (claim["authority"].casefold(), claim["jurisdiction"].casefold(), claim["license_number"])
        if key in seen:
            continue
        seen.add(key)
        claims.append(claim)
    return claims[:50]


def _candidate_names(results: Dict[str, Any], entity_resolution: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    seen = set()

    def add(value: Any) -> None:
        text = str(value or "").strip()
        key = _norm(text)
        if not key or key in seen or len(text) > 180:
            return
        seen.add(key)
        names.append(text)

    def add_identifiers(row: Any) -> None:
        if not isinstance(row, dict):
            return
        for key in (
            "registration_numbers", "registration_number", "identifiers",
            "company_id", "company_number",
        ):
            value = row.get(key)
            values = value if isinstance(value, list) else [value]
            for item in values:
                text = str(item or "").strip()
                if not text:
                    continue
                add(text)
                for token in re.findall(r"\b\d{8,12}\b", text):
                    add(token)

    primary = entity_resolution.get("primary_entity") if isinstance(entity_resolution.get("primary_entity"), dict) else {}
    add(primary.get("name"))
    add_identifiers(primary)
    for row in entity_resolution.get("entities") or []:
        if isinstance(row, dict):
            add(row.get("name"))
            add_identifiers(row)
    for company_id in entity_resolution.get("terms_company_ids") or []:
        add(company_id)
    contextual = results.get("contextual_evidence") if isinstance(results.get("contextual_evidence"), dict) else {}
    terms = contextual.get("terms_findings") if isinstance(contextual.get("terms_findings"), dict) else {}
    for company_id in terms.get("company_ids") or []:
        add(company_id)
    for brand in entity_resolution.get("brands") or []:
        add(brand)
    exa = results.get("exa_research") if isinstance(results.get("exa_research"), dict) else {}
    directions = exa.get("directions") if isinstance(exa.get("directions"), dict) else {}
    profile = directions.get("company_profile") if isinstance(directions.get("company_profile"), dict) else {}
    content = profile.get("content") if isinstance(profile.get("content"), dict) else {}
    add(content.get("legal_name"))
    return names[:25]


def build_regulatory_plan(
    domain: str,
    results: Dict[str, Any],
    *,
    adapters: Optional[Sequence[Any]] = None,
    entity_resolution: Optional[Dict[str, Any]] = None,
    company_name: str = "",
) -> Dict[str, Any]:
    results = results if isinstance(results, dict) else {}
    entity = entity_resolution if isinstance(entity_resolution, dict) else (
        results.get("entity_resolution") if isinstance(results.get("entity_resolution"), dict) else {}
    )
    claimed = _claimed_licences(results, entity)
    names = _candidate_names(results, entity)
    if company_name:
        if not any(_norm(company_name) == _norm(name) for name in names):
            names.insert(0, company_name)

    jurisdictions: List[str] = []
    seen_j = set()

    def add_jurisdiction(value: Any) -> None:
        text = str(value or "").strip()
        key = _norm(text)
        if not key or key in seen_j:
            return
        seen_j.add(key)
        jurisdictions.append(text)

    for row in entity.get("entities") or []:
        if isinstance(row, dict):
            for item in row.get("jurisdictions") or []:
                add_jurisdiction(item)
    for claim in claimed:
        add_jurisdiction(claim.get("jurisdiction"))
        # Authorities can identify the regulator even when jurisdiction is absent.
        if claim.get("authority"):
            add_jurisdiction(claim.get("authority"))

    contextual = results.get("contextual_evidence") if isinstance(results.get("contextual_evidence"), dict) else {}
    terms = contextual.get("terms_findings") if isinstance(contextual.get("terms_findings"), dict) else {}
    terms_text = " ".join(
        str(item or "")
        for key in ("legal_entity_mentions", "latin_legal_entity_mentions")
        for item in (terms.get(key) or [])
    )
    if re.search(r"\b(?:united kingdom|uk|great britain)\b", terms_text, re.I):
        add_jurisdiction("United Kingdom")
    for country in (
        "Malta", "Gibraltar", "Finland", "Sweden", "Spain", "Germany",
        "France", "Belgium", "Romania", "Georgia", "Colombia", "Philippines",
        "Ukraine", "Estonia", "Canada", "Isle of Man", "Ontario",
    ):
        if re.search(rf"\b{re.escape(country)}\b", terms_text, re.I):
            add_jurisdiction(country)

    selected_ids: List[str] = []
    reasons: Dict[str, List[str]] = {}

    def select(source_id: Optional[str], reason: str) -> None:
        if not source_id:
            return
        if source_id not in selected_ids:
            selected_ids.append(source_id)
            reasons[source_id] = []
        if reason not in reasons[source_id]:
            reasons[source_id].append(reason)

    domain_text = str(domain or "").strip().lower()
    if domain_text.endswith((".uk", ".co.uk")):
        select("ukgc", "domain_country:United Kingdom")
    terms_company_ids = list(entity.get("terms_company_ids") or []) or list(
        terms.get("company_ids") or []
    )
    if terms_company_ids:
        names_text = " ".join(str(item or "") for item in names).casefold()
        malta_like = [
            str(item) for item in terms_company_ids
            if re.match(r"^[Cc]\d{3,}$", str(item or "").strip())
        ]
        if malta_like or "malta" in terms_text.casefold() or "malta" in names_text:
            for company_id in malta_like[:5] or ["terms_page_company"]:
                select("mga", f"terms_company_id:{company_id}")
        # Any terms-page legal entities should be resolvable by their inferred
        # jurisdictions/authorities; entity jurisdictions are added above.
        for item in terms_company_ids:
            text = str(item or "").strip()
            if re.match(r"^[A-Za-z]{0,3}\d{4,}[A-Za-z0-9-]*$", text):
                # Company numbers for other registers are passed as candidate names
                # for adapters that match identifiers or names.
                continue

    for claim in claimed:
        source_id = (
            adapter_for_jurisdiction(claim.get("authority"))
            or adapter_for_jurisdiction(claim.get("jurisdiction"))
        )
        if source_id:
            select(
                source_id,
                f"claimed_licence:{claim.get('authority') or claim.get('jurisdiction') or 'unknown'}",
            )
    for jurisdiction in jurisdictions:
        source_id = adapter_for_jurisdiction(jurisdiction)
        if source_id:
            select(source_id, f"claimed_jurisdiction:{jurisdiction}")

    available = list(adapters) if adapters is not None else []
    available_ids = [(adapter_source_id(adapter), getattr(adapter, "source_name", ""), getattr(adapter, "jurisdiction", ""), getattr(adapter, "source_url", "")) for adapter in available]
    if not available_ids:
        available_ids = [
            (sid, meta["source_name"], meta["jurisdiction"], f"https://{meta['official_domains'][0]}/")
            for sid, meta in OFFICIAL_SOURCES.items()
        ]
    known_ids = {item[0] for item in available_ids}
    selected_ids = [sid for sid in selected_ids if not known_ids or sid in known_ids]

    inquiries: List[Dict[str, Any]] = []
    for sid, name, jurisdiction, source_url in available_ids:
        if sid in selected_ids:
            status = "selected"
            reason = "; ".join(reasons.get(sid, [])) or "relevant_adapter_selected"
        else:
            status = "jurisdiction_not_queried"
            reason = "no_matching_claimed_jurisdiction_or_regulator"
        inquiries.append({
            "source_id": sid,
            "source_name": name or (OFFICIAL_SOURCES.get(sid) or {}).get("source_name", ""),
            "jurisdiction": jurisdiction or (OFFICIAL_SOURCES.get(sid) or {}).get("jurisdiction", ""),
            "source_url": source_url or "",
            "status": status,
            "reason": reason,
            "source_authenticity": source_authenticity(sid, source_url),
        })

    return {
        "schema": SCHEMA,
        "domain": str(domain or "").strip().lower(),
        "candidate_entities": names,
        "claimed_jurisdictions": jurisdictions,
        "claimed_licences": claimed,
        "selected_source_ids": selected_ids,
        "inquiries": inquiries,
        "status_vocabulary": list(STATUS_VOCABULARY),
        "notes": [
            "Only regulators linked to resolved entities, claimed jurisdictions or claimed licence authorities are queried.",
            "Registers not linked to a claim are recorded as jurisdiction_not_queried rather than no_match.",
            "Official results must match a reviewed regulator source domain before being treated as verified.",
        ],
    }


def _market_exit_events(results: Dict[str, Any]) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    exa = results.get("exa_research") if isinstance(results.get("exa_research"), dict) else {}
    directions = exa.get("directions") if isinstance(exa.get("directions"), dict) else {}
    for name, section in directions.items():
        if not isinstance(section, dict):
            continue
        content = section.get("content") if isinstance(section.get("content"), dict) else {}
        candidates: List[str] = []
        for key in ("summary", "recent_developments", "details"):
            value = content.get(key)
            if isinstance(value, str):
                candidates.append(value)
            elif isinstance(value, list):
                candidates.extend(str(item) for item in value if isinstance(item, str))
        for text in candidates:
            match = _MARKET_EXIT_RE.search(text)
            if match:
                events.append({
                    "status": "market_exit_documented",
                    "claim_source": f"exa_research.{name}",
                    "excerpt": " ".join(text[max(0, match.start() - 80): match.end() + 120].split())[:280],
                    "review_required": True,
                })
                break
    return events[:10]


def reconcile_regulatory_claims(
    plan: Dict[str, Any],
    *,
    records: Sequence[Dict[str, Any]] = (),
    source_results: Sequence[Dict[str, Any]] = (),
    results: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Produce explicit claim/record/coverage statuses for the report."""
    plan = plan if isinstance(plan, dict) else {}
    statuses: List[Dict[str, Any]] = []
    for claim in plan.get("claimed_licences") or []:
        if not isinstance(claim, dict):
            continue
        statuses.append({
            "status": "licence_claimed",
            "authority": claim.get("authority"),
            "jurisdiction": claim.get("jurisdiction"),
            "license_number": claim.get("license_number"),
            "claim_source": claim.get("claim_source"),
            "review_required": True,
        })

    matched_numbers = set()
    for row in records:
        if not isinstance(row, dict):
            continue
        auth = source_authenticity(row.get("source_id"), row.get("source_url"))
        if auth.get("verified") and str(row.get("verification_status") or "") == "official_register_match":
            statuses.append({
                "status": "official_record_matched",
                "source_id": row.get("source_id"),
                "holder_name": row.get("holder_name"),
                "license_number": row.get("license_number"),
                "jurisdiction": row.get("jurisdiction"),
                "source_url": row.get("source_url"),
                "source_authenticity": auth,
                "review_required": bool(row.get("review_required", False)),
            })
            if row.get("license_number"):
                matched_numbers.add(_norm(row["license_number"]))
        status_text = " ".join(
            str(row.get(key) or "") for key in ("status", "license_type", "metadata")
        )
        if auth.get("verified") and _ENFORCEMENT_RE.search(status_text):
            statuses.append({
                "status": "enforcement_action_confirmed",
                "source_id": row.get("source_id"),
                "holder_name": row.get("holder_name"),
                "license_number": row.get("license_number"),
                "record_status": row.get("status"),
                "source_url": row.get("source_url"),
                "source_authenticity": auth,
                "note": "Official register status contains an enforcement/restriction keyword; confirm scope and dates.",
                "review_required": True,
            })
        elif auth.get("verified") is False and row.get("source_url"):
            statuses.append({
                "status": "register_unavailable",
                "source_id": row.get("source_id"),
                "reason": "source_domain_not_verified",
                "source_authenticity": auth,
                "review_required": True,
            })

    selected_ids = set(plan.get("selected_source_ids") or [])
    for source in source_results:
        if not isinstance(source, dict):
            continue
        source_id = source.get("source_id")
        auth = source_authenticity(source_id, source.get("source_url"))
        status_value = str(source.get("status") or "")
        if status_value in {"unavailable", "error", "skipped"}:
            statuses.append({
                "status": "register_unavailable",
                "source_id": source_id,
                "source_name": source.get("source_name"),
                "reason": source.get("reason"),
                "source_authenticity": auth,
                "review_required": True,
            })
        elif status_value == "no_match" and source_id in selected_ids:
            had_claim = any(
                adapter_for_jurisdiction(claim.get("authority")) == source_id
                or adapter_for_jurisdiction(claim.get("jurisdiction")) == source_id
                for claim in (plan.get("claimed_licences") or [])
                if isinstance(claim, dict)
            )
            if had_claim:
                statuses.append({
                    "status": "official_record_not_found",
                    "source_id": source_id,
                    "source_name": source.get("source_name"),
                    "note": "Official register was queried for a claimed licence but no matching holder was found; absence is not proof of unlicensed activity.",
                    "source_authenticity": auth,
                    "review_required": True,
                })

    for inquiry in plan.get("inquiries") or []:
        if isinstance(inquiry, dict) and inquiry.get("status") == "jurisdiction_not_queried":
            statuses.append({
                "status": "jurisdiction_not_queried",
                "source_id": inquiry.get("source_id"),
                "jurisdiction": inquiry.get("jurisdiction"),
                "reason": inquiry.get("reason"),
                "review_required": True,
            })

    if results:
        statuses.extend(_market_exit_events(results))

    status_counts: Dict[str, int] = {}
    for row in statuses:
        code = str(row.get("status") or "unknown")
        status_counts[code] = status_counts.get(code, 0) + 1
    return {
        "schema": "regulatory_reconciliation/1",
        "status_vocabulary": list(STATUS_VOCABULARY),
        "status_counts": dict(sorted(status_counts.items())),
        "statuses": statuses[:250],
        "source_authenticity": [
            source_authenticity(
                item.get("source_id") if isinstance(item, dict) else "",
                item.get("source_url") if isinstance(item, dict) else "",
            )
            for item in source_results
        ],
    }
