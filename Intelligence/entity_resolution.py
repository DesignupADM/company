"""Company entity resolution and cross-entity contamination controls.

The resolver sits after the collection/analyzer stages and converts external
research, technical findings, contextual listings and regulatory records into
explicit legal entities, brands, domains, licences and typed relationships.

Design goals:
  - Keep brands, operating companies, market-specific licensees and group
    parents distinct.
  - Attach evidence metadata to every relationship and flag review.
  - Quarantine unrelated same-name records (e.g. other "Thrill" companies'
    funding rounds) instead of mixing them into the researched operator.
  - Never read raw HTML/HAR; inputs are already derived analyzer outputs.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from Intelligence.evidence import (
    dedupe_evidence,
    make_evidence,
    normalize_confidence,
    slugify,
    summarize_evidence,
)

SCHEMA = "entity_resolution/1"

_LEGAL_SUFFIX = (
    r"(?:Limited|Ltd\.?|Limitada|OÜ|Osaühing|PLC|Plc|LLC|Inc\.?|GmbH|"
    r"B\.V\.|B\.V|S\.à r\.l\.|S\.a\.r\.l\.|S\.A\.|S\.A|s\.r\.o\.|"
    r"AB|SIA|UAB|d\.o\.o\.|Corp\.?|Corporation)"
)
_TOKEN = r"[A-ZÀ-ÖØ-Þ][\wÀ-ÖØ-öø-ÿ&.'’()-]*"
_NUM_TOKEN = r"\d+"
_ENTITY_RE = re.compile(
    rf"(?<!\w)((?:(?:{_TOKEN}|{_NUM_TOKEN})\s+){{1,7}}?(?:{_LEGAL_SUFFIX}))(?=$|[\s,;:.)./]|'s)",
    re.UNICODE,
)

_REGULATOR_WORDS = re.compile(
    r"\b(?:authority|commission|regulator|ministry|government|register|registry|"
    r"court|tax|customs|board|agency|department|division|inspectorate|parliament)\b",
    re.IGNORECASE,
)
_GENERIC_ENTITY = {
    "the company",
    "company limited",
    "holding company",
    "group company",
}

_UNRELATED_RE = re.compile(
    r"(?:\bdifferent\s+(?:entity|company)\b|\bunrelated\s+to\b|"
    r"\bnot\s+(?:the\s+same\s+)?(?:entity|company|affiliated)\b|"
    r"\bother\s+(?:company|entity)\b|\bnot\s+[a-z0-9.-]+\.[a-z]{2,}\b)",
    re.IGNORECASE,
)
_NO_FUNDING_RE = re.compile(
    r"(?:no\s+(?:public\s+)?funding|no\s+(?:round|investors?)\b|"
    r"not\s+disclosed\s*/\s*none|none\s+reported|no\s+public\s+funding\s+rounds?)",
    re.IGNORECASE,
)
_FORMER_ROLE_RE = re.compile(
    r"\b(?:former|previously|historical|departed|left|stepped\s+down|ex-)\b",
    re.IGNORECASE,
)
_TRANSITION_RE = re.compile(
    r"\b(?:transition(?:ing)?|stepping\s+down|departing|will\s+leave|to\s+advisory)\b",
    re.IGNORECASE,
)
_ENDED_RANGE_RE = re.compile(
    r"\(([^()]*\b(?:19|20)\d{2}[^()]*[-–][^()]*\b(?:19|20)\d{2}[^()]*)\)"
)


def _clean_jurisdiction(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.split(r"[;(]", text)[0].strip(" ,.")
    if "-licensed" in text.casefold():
        text = text.split("-", 1)[0].strip(" ,.")
    if len(text) > 80 or re.search(r"\b(?:entity|registered|company)\b", text, re.I):
        return ""
    return text


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_name(value: Any) -> str:
    text = str(value or "")
    text = re.sub(r"[™®©]", "", text)
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold()))


def _compact_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _entity_key(value: Any) -> str:
    """Order-insensitive token key to merge legal-form variants/prefixes.

    Examples: ``UAB Example Ltd`` and ``Example Ltd UAB`` share one key while
    distinct entities remain separate.
    """
    return " ".join(sorted(re.findall(r"[a-z0-9]+", str(value or "").casefold())))


def _clean_entity_name(value: str) -> str:
    name = re.sub(r"\s+", " ", str(value or "")).strip(" ,;:.()")
    # Drop common lead-in words that can precede an entity in prose.
    name = re.sub(
        r"^(?:related\s+entities?|other\s+operating\s+entities?|principal\s+entities?|"
        r"held\s+by|owned\s+by|operated\s+by|owned/operated\s+by|licensed\s+to|"
        r"operating\s+brand\s+of|brand\s+of|operator\s+of|trading\s+as|t/a|"
        r"licensee|operator|entity|via)\s*[:=-]?\s+",
        "",
        name,
        flags=re.IGNORECASE,
    )
    return name.strip(" ,;:.()")


def extract_legal_entities(text: Any) -> List[str]:
    """Extract legal-entity-looking names from a bounded text field."""
    if not isinstance(text, str) or not text.strip():
        return []
    found: List[str] = []
    seen = set()
    for match in _ENTITY_RE.finditer(text[:12000]):
        candidate = _clean_entity_name(match.group(1))
        if not candidate or len(candidate) > 160:
            continue
        low = candidate.casefold()
        if low in _GENERIC_ENTITY or _REGULATOR_WORDS.search(candidate):
            continue
        # Require at least one alphabetic token before the suffix.
        if len(re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]", candidate)) < 4:
            continue
        key = _norm_name(candidate)
        if key and key not in seen:
            seen.add(key)
            found.append(candidate)
    return found


def _primary_entity_name(exa_content: Dict[str, Any], fallback: str) -> str:
    legal = str(exa_content.get("legal_name") or "")
    if legal:
        first = re.split(r"[;(]", legal, maxsplit=1)[0]
        first = _clean_entity_name(first)
        if first and not _REGULATOR_WORDS.search(first):
            return first
    return fallback


def _direction_source_url(section: Any, field_names: Optional[Iterable[str]] = None) -> str:
    if not isinstance(section, dict):
        return ""
    wanted = tuple(field_names or ())
    for claim in section.get("claims") or []:
        if not isinstance(claim, dict):
            continue
        field_name = str(claim.get("field") or "")
        if not wanted or any(
            field_name == item or field_name.startswith(item + ".") or item in field_name
            for item in wanted
        ):
            citations = claim.get("citations") or []
            if citations and isinstance(citations[0], dict):
                url = citations[0].get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    return url
    for source in section.get("sources") or []:
        if isinstance(source, dict):
            url = source.get("url")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url
    return ""


def _license_holder_from_details(details: str) -> str:
    details = str(details or "")
    # Prefer the entity named immediately after "held by"/"applicant".
    match = re.search(
        r"\b(?:held\s+by|holder|licensee|applicant)\s*[:]\s*(.{1,220})"
        r"|\b(?:held\s+by|applicant)\s+(.{1,220})",
        details,
        re.IGNORECASE,
    )
    if match:
        segment = match.group(1) or match.group(2) or ""
        head_entities = extract_legal_entities(segment)
        if head_entities:
            return head_entities[0]
        cleaned = re.split(
            r"\s*\(|\s*;|\s+accreditation\b|\s+registered\b|\s+company\b|"
            r"\s+acquired\b|\s+with\b|\s+under\b",
            segment,
        )[0]
        cleaned = _clean_entity_name(cleaned)
        if cleaned and len(cleaned) <= 120:
            return cleaned
    entities = extract_legal_entities(details)
    return entities[0] if entities else ""


def _status_for_person(role: str, details: str) -> str:
    role_text = str(role or "")
    if "(historical)" in role_text.casefold():
        return "former"
    if _TRANSITION_RE.search(role_text):
        return "transitioning"
    active_marker = bool(
        re.search(r"\b(?:since\s+(?:19|20)\d{2}|present|current)\b", role_text, re.I)
    )
    current_year = datetime.now(timezone.utc).year
    ended_years = []
    for range_match in _ENDED_RANGE_RE.finditer(role_text):
        years = re.findall(r"\b(?:19|20)\d{2}\b", range_match.group(1))
        if years:
            ended_years.append(int(years[-1]))
    if ended_years and not active_marker:
        end_year = max(ended_years)
        if end_year < current_year:
            return "former"
        if end_year <= current_year:
            return "transitioning"
    if _FORMER_ROLE_RE.search(role_text) and not active_marker:
        return "former"
    return "current_claimed"


def _is_decision_maker(role: str, status: str) -> bool:
    if status not in ("current_claimed", "transitioning"):
        return False
    return bool(
        re.search(
            r"\b(?:chief|ceo|cfo|coo|cto|cmo|cdo|founder|president|director|"
            r"head|vp|vice\s+president|chair|owner|partner)\b",
            str(role or ""),
            re.IGNORECASE,
        )
    )


def _funding_classification(round_row: Dict[str, Any], domain: str) -> Tuple[str, str]:
    text = " ".join(
        str(round_row.get(key) or "")
        for key in ("round", "amount", "details", "date")
    )
    if _UNRELATED_RE.search(text) or re.search(
        rf"\bnot\s+{re.escape(domain)}\b", text, re.IGNORECASE
    ):
        match = _UNRELATED_RE.search(text) or re.search(
            rf"\bnot\s+{re.escape(domain)}\b", text, re.IGNORECASE
        )
        reason = (
            f"unrelated_entity_marker:{match.group(0).strip().lower()}"
            if match
            else "unrelated_entity_marker"
        )
        return "unrelated", reason
    if _NO_FUNDING_RE.search(str(round_row.get("round") or "")) and _NO_FUNDING_RE.search(
        str(round_row.get("amount") or "")
    ):
        return "no_funding_reported", "no_funding_reported"
    return "relevant", ""


def _parse_ownership_relations(
    ownership: str, entities: List[Dict[str, Any]]
) -> List[Tuple[str, str, str]]:
    """Return (source_entity_name, target_entity_name, relationship_type)."""
    relations: List[Tuple[str, str, str]] = []
    if not ownership or len(entities) < 2:
        return relations
    names = [entity["name"] for entity in entities]
    for sentence in re.split(r"[.;]\s+|\n+", ownership):
        sentence_entities = [
            name for name in names if _norm_name(name) in _norm_name(sentence)
        ]
        if len(sentence_entities) < 2:
            continue
        # "X is 100% owned by Y" -> X subsidiary_of Y and Y owns_company X.
        if re.search(r"\b(?:owned\s+by|subsidiary\s+of|controlled\s+by)\b", sentence, re.I):
            subject = None
            owner = None
            for name in sentence_entities:
                pos = _norm_name(sentence).find(_norm_name(name))
                if pos < 0:
                    continue
                before = sentence[: pos + len(name)]
                if not subject:
                    subject = name
                elif not owner:
                    owner = name
            if subject and owner and subject != owner:
                if re.search(r"\bowned\s+by\b", sentence, re.I):
                    relations.append((owner, subject, "owns_company"))
                relations.append((subject, owner, "subsidiary_of"))
    return relations


def _acquired_targets(text: str) -> List[str]:
    targets: List[str] = []
    for match in re.finditer(
        r"\bacquired\s+([A-Z][A-Za-z0-9&'’.-]*(?:\s+[A-Z][A-Za-z0-9&'’.-]*){0,4})",
        text,
    ):
        target = match.group(1).strip(" ,;:.")
        if target and target.casefold() not in {"a", "the", "and", "this"}:
            if target not in targets:
                targets.append(target)
    return targets


def build_entity_resolution(
    company_name: str,
    domain: str,
    results: Dict[str, Any],
    *,
    observed_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve entities, relationships and evidence from analyzer outputs."""
    domain = str(domain or "").strip().lower().removeprefix("www.").rstrip(".")
    company_name = str(company_name or domain).strip()
    observed = observed_at or _now_iso()
    results = results if isinstance(results, dict) else {}
    exa = results.get("exa_research") if isinstance(results.get("exa_research"), dict) else {}
    directions = exa.get("directions") if isinstance(exa.get("directions"), dict) else {}
    profile_section = directions.get("company_profile") if isinstance(directions.get("company_profile"), dict) else {}
    licenses_section = directions.get("licenses") if isinstance(directions.get("licenses"), dict) else {}
    funding_section = directions.get("funding") if isinstance(directions.get("funding"), dict) else {}
    management_section = directions.get("management") if isinstance(directions.get("management"), dict) else {}

    profile_content = profile_section.get("content") if isinstance(profile_section.get("content"), dict) else {}
    licenses_content = licenses_section.get("content") if isinstance(licenses_section.get("content"), dict) else {}
    funding_content = funding_section.get("content") if isinstance(funding_section.get("content"), dict) else {}
    management_content = management_section.get("content") if isinstance(management_section.get("content"), dict) else {}

    warnings: List[str] = []
    evidence_records: List[Dict[str, Any]] = []
    excluded_claims: List[Dict[str, Any]] = []

    primary_name = _primary_entity_name(profile_content, company_name)
    primary_id = f"{domain}:{slugify(primary_name)}" if domain else slugify(primary_name)

    # Collect candidates from fields that describe corporate structure or licences.
    candidate_sources: List[Tuple[str, str, str, str]] = []
    extra_entity_candidates: List[Tuple[str, str, str, str]] = []
    if profile_content.get("legal_name"):
        candidate_sources.append((
            str(profile_content["legal_name"]),
            "company_profile.legal_name",
            _direction_source_url(profile_section, ("legal_name", "company_profile")),
            "high",
        ))
    if profile_content.get("ownership"):
        candidate_sources.append((
            str(profile_content["ownership"]),
            "company_profile.ownership",
            _direction_source_url(profile_section, ("ownership",)),
            "medium",
        ))
    for index, license_row in enumerate(licenses_content.get("licenses") or []):
        if isinstance(license_row, dict):
            # Licence numbers frequently name related licensees in the same
            # field (e.g. "...; related: MGA/... (Keep Limited)"), so include
            # them in entity candidate extraction as well as details.
            detail_text = " ; ".join(
                str(license_row.get(key) or "")
                for key in ("license_number", "details", "authority", "license_type")
            )
            candidate_sources.append((
                detail_text,
                f"licenses.licenses[{index}].details",
                _direction_source_url(licenses_section, ("licenses",)),
                "high" if license_row.get("details") else "medium",
            ))
            holder_candidate = _license_holder_from_details(
                f"{license_row.get('license_number') or ''} ; "
                f"{license_row.get('details') or ''}"
            )
            if holder_candidate:
                extra_entity_candidates.append((
                    holder_candidate,
                    f"licenses.licenses[{index}].holder",
                    _direction_source_url(licenses_section, ("licenses",)),
                    "high",
                ))

    entity_names: List[str] = []
    entity_meta: Dict[str, Dict[str, Any]] = {}

    def add_entity(name: str, source_field: str, source_url: str, source_conf: str) -> None:
        cleaned = _clean_entity_name(name)
        if not cleaned or len(cleaned) > 160:
            return
        key = _entity_key(cleaned)
        if not key:
            return
        if key not in entity_meta:
            entity_meta[key] = {
                "name": cleaned,
                "aliases": [],
                "source_fields": [],
                "source_url": source_url,
                "source_confidence": source_conf,
                "roles": set(),
            }
            entity_names.append(cleaned)
        elif _norm_name(cleaned) != _norm_name(entity_meta[key]["name"]):
            if cleaned not in entity_meta[key]["aliases"]:
                entity_meta[key]["aliases"].append(cleaned)
        if source_field and source_field not in entity_meta[key]["source_fields"]:
            entity_meta[key]["source_fields"].append(source_field)
        if source_url and not entity_meta[key].get("source_url"):
            entity_meta[key]["source_url"] = source_url
        if source_conf == "high":
            entity_meta[key]["source_confidence"] = "high"

    add_entity(primary_name, "company_profile.legal_name", _direction_source_url(profile_section, ("legal_name",)), "high")
    for text, field_name, source_url, source_conf in candidate_sources:
        for entity_name in extract_legal_entities(text):
            add_entity(entity_name, field_name, source_url, source_conf)
    for entity_name, field_name, source_url, source_conf in extra_entity_candidates:
        add_entity(entity_name, field_name, source_url, source_conf)

    if primary_name:
        add_entity(primary_name, "company_profile.legal_name", _direction_source_url(profile_section, ("legal_name",)), "high")

    # Fallback if Exa produced no legal name/entity at all.
    if not entity_names:
        add_entity(company_name, "company_name", "", "low")
        warnings.append("legal_entity_not_resolved")

    primary_key = _entity_key(primary_name) or _entity_key(company_name)
    entities: List[Dict[str, Any]] = []
    name_to_id: Dict[str, str] = {}

    def entity_id_for(name: str) -> str:
        key = _entity_key(name)
        if key in name_to_id:
            return name_to_id[key]
        normalized = _norm_name(name)
        for meta_key, entity_id in name_to_id.items():
            # Fall back to order-sensitive normalized lookup for single aliases.
            if normalized and normalized == meta_key:
                return entity_id
        return ""

    for key in sorted(
        entity_meta,
        key=lambda item: (0 if item == primary_key else 1, item),
    ):
        meta = entity_meta[key]
        name = meta["name"]
        entity_id = f"{domain}:{slugify(name)}" if domain else slugify(name)
        name_to_id[key] = entity_id
        name_to_id.setdefault(_norm_name(name), entity_id)
        for alias in meta.get("aliases", []):
            name_to_id.setdefault(_norm_name(alias), entity_id)
        is_primary = key == primary_key
        role = "primary_operator" if is_primary else "related_or_licensed_entity"
        source_conf = normalize_confidence(meta.get("source_confidence"), "medium")
        entity_match = "high" if is_primary else "medium"
        entity = {
            "entity_id": entity_id,
            "name": name,
            "normalized_name": key,
            "aliases": sorted(meta.get("aliases", [])),
            "is_primary": is_primary,
            "role": role,
            "jurisdictions": [],
            "registration_numbers": [],
            "source_fields": meta["source_fields"],
            "source_url": meta.get("source_url") or "",
            "source_confidence": source_conf,
            "entity_match_confidence": entity_match,
            "review_required": not is_primary,
        }
        entities.append(entity)
        evidence_records.append(make_evidence(
            entity_id=entity_id,
            claim_type="legal_entity",
            claim_value=name,
            source_url=meta.get("source_url") or "",
            source_type="third_party_research",
            observed_at=observed,
            market_scope="global",
            evidence_state="cited_external_claim" if meta.get("source_url") else "uncited_external_claim",
            verification_status="unverified",
            matching_rule="exa_legal_entity_extraction",
            confidence=source_conf,
            source_confidence=source_conf,
            entity_match_confidence=entity_match,
            review_required=not is_primary,
        ))

    entities_by_name = {entity["name"]: entity for entity in entities}
    primary_entity = next((e for e in entities if e["is_primary"]), entities[0])

    # Registration number from profile (best-effort; keep bounded source segments).
    registration_text = str(profile_content.get("registration_number") or "").strip()
    if registration_text and primary_entity:
        primary_entity["registration_numbers"] = [
            item.strip(" ;,.")
            for item in re.split(r";", registration_text)
            if item.strip(" ;,.")
        ][:10]
        for row in re.finditer(
            r"([A-Z][A-Za-zÀ-ÖØ-öø-ÿ'’&.\- ]{2,90}?)"
            r"(?:\s*[:\-]?\s*(?:company\s+(?:registration|no\.?|number)|reg\.?|registration)\s*[:#]?\s*)"
            r"([A-Z0-9][A-Z0-9.\-/ ]{2,40})",
            registration_text,
            re.IGNORECASE,
        ):
            name_candidate = row.group(1).strip()
            key = _norm_name(name_candidate)
            target = name_to_id.get(key)
            if target:
                for entity in entities:
                    if entity["entity_id"] == target:
                        value = row.group(2).strip(" ,;.")
                        if value and value not in entity["registration_numbers"]:
                            entity["registration_numbers"].append(value)

    # Jurisdictions from profile + licences.
    incorporation = str(profile_content.get("incorporation_jurisdiction") or "")
    if incorporation:
        for item in re.split(r"[;,]", incorporation):
            clean = _clean_jurisdiction(item)
            if clean and clean not in primary_entity["jurisdictions"]:
                primary_entity["jurisdictions"].append(clean)

    # Brands and domains.
    brands: List[str] = []
    for item in profile_content.get("brands") or []:
        text = str(item or "").strip()
        if not text or len(text) > 180:
            continue
        if text not in brands:
            brands.append(text)
    if not brands:
        brands = [company_name]
    primary_domains = [domain] if domain else []

    relationships: List[Dict[str, Any]] = []
    relationship_keys = set()

    def add_relationship(
        rel_type: str,
        source_id: str,
        target: str,
        *,
        source_url: str = "",
        source_type: str = "third_party_research",
        evidence_state: str = "cited_external_claim",
        verification_status: str = "unverified",
        matching_rule: str = "entity_resolution",
        source_confidence: str = "medium",
        entity_match_confidence: str = "medium",
        market_scope: str = "global",
        review_required: bool = True,
        evidence_ref: str = "",
    ) -> None:
        if rel_type not in {
            "owns_company", "operates_brand", "holds_license", "operates_domain",
            "subsidiary_of", "uses_provider", "related_entity_infrastructure",
            "acquired_company",
        }:
            return
        key = (rel_type, source_id, _norm_name(target), market_scope)
        if key in relationship_keys:
            return
        relationship_keys.add(key)
        overall = normalize_confidence(source_confidence)
        if entity_match_confidence == "low" or source_confidence == "low":
            overall = "low"
        elif entity_match_confidence == "medium" and overall == "high":
            overall = "medium"
        relationships.append({
            "type": rel_type,
            "source_entity_id": source_id,
            "target": target,
            "market_scope": market_scope,
            "evidence_state": evidence_state,
            "verification_status": verification_status,
            "source_type": source_type,
            "source_url": source_url,
            "matching_rule": matching_rule,
            "confidence": overall,
            "source_confidence": source_confidence,
            "entity_match_confidence": entity_match_confidence,
            "review_required": review_required,
            "evidence_ref": evidence_ref,
        })
        evidence_records.append(make_evidence(
            entity_id=source_id,
            claim_type=rel_type,
            claim_value={"target": target, "market_scope": market_scope},
            source_url=source_url,
            source_type=source_type,
            observed_at=observed,
            market_scope=market_scope,
            evidence_state=evidence_state,
            verification_status=verification_status,
            matching_rule=matching_rule,
            confidence=overall,
            source_confidence=source_confidence,
            entity_match_confidence=entity_match_confidence,
            review_required=review_required,
            metadata={"evidence_ref": evidence_ref} if evidence_ref else None,
        ))

    profile_source = _direction_source_url(profile_section, ("brands", "markets", "legal_name"))
    for brand in brands[:25]:
        add_relationship(
            "operates_brand",
            primary_id,
            brand,
            source_url=profile_source,
            source_type="third_party_research",
            source_confidence="high" if profile_content.get("brands") else "medium",
            entity_match_confidence="high",
            evidence_ref="exa:company_profile.brands",
        )
    for item in primary_domains:
        source_conf = "high" if item in str(profile_content.get("summary") or "").casefold() else "medium"
        add_relationship(
            "operates_domain",
            primary_id,
            item,
            source_url=profile_source,
            source_type="third_party_research",
            source_confidence=source_conf,
            entity_match_confidence="high",
            evidence_ref="exa:company_profile",
        )

    # Ownership relations from explicit sentences.
    for source_name, target_name, rel_type in _parse_ownership_relations(
        str(profile_content.get("ownership") or ""), entities
    ):
        source_id = entity_id_for(source_name) or primary_id
        add_relationship(
            rel_type,
            source_id,
            target_name,
            source_url=_direction_source_url(profile_section, ("ownership",)),
            source_type="third_party_research",
            source_confidence="medium",
            entity_match_confidence="medium",
            evidence_ref="exa:company_profile.ownership",
        )

    for target in _acquired_targets(
        " ".join(
            [
                str(profile_content.get("ownership") or ""),
                str(profile_content.get("recent_developments") or ""),
                str(profile_content.get("summary") or ""),
            ]
        )
    ):
        add_relationship(
            "acquired_company",
            primary_id,
            target,
            source_url=_direction_source_url(profile_section, ("recent_developments", "ownership")),
            source_type="third_party_research",
            source_confidence="medium",
            entity_match_confidence="medium",
            evidence_ref="exa:company_profile",
        )

    # Licences from Exa.
    licenses: List[Dict[str, Any]] = []
    exa_license_source_url = _direction_source_url(licenses_section, ("licenses",))
    for index, row in enumerate(licenses_content.get("licenses") or []):
        if not isinstance(row, dict):
            continue
        details = str(row.get("details") or "")
        authority = str(row.get("authority") or "")
        raw_license_number = str(row.get("license_number") or "").strip()
        license_number = raw_license_number
        if not re.search(r"\d", license_number) or re.search(
            r"\bnot\s+(?:published|assigned|available)\b|\bpending\b",
            license_number,
            re.IGNORECASE,
        ):
            license_number = ""
        jurisdiction = str(row.get("jurisdiction") or "").strip()
        holder_name = _license_holder_from_details(f"{raw_license_number} ; {details}")
        holder_id = entity_id_for(holder_name)
        holder_conf = "high" if holder_id else "low"
        if not holder_name:
            holder_name = primary_entity["name"]
            holder_id = primary_id
            holder_conf = "medium"
        clean_jurisdiction = _clean_jurisdiction(jurisdiction)
        if holder_id:
            for entity in entities:
                if entity["entity_id"] == holder_id:
                    if clean_jurisdiction and clean_jurisdiction not in entity["jurisdictions"]:
                        entity["jurisdictions"].append(clean_jurisdiction)
        record = {
            "license_number": license_number,
            "authority": authority,
            "jurisdiction": jurisdiction,
            "license_type": str(row.get("license_type") or ""),
            "status": str(row.get("status") or ""),
            "holder_name": holder_name,
            "holder_entity_id": holder_id or "",
            "source_url": exa_license_source_url,
            "source_type": "third_party_research",
            "evidence_state": "cited_external_claim" if exa_license_source_url else "uncited_external_claim",
            "verification_status": "unverified",
            "source_confidence": "high" if row.get("license_number") and exa_license_source_url else "medium",
            "entity_match_confidence": holder_conf,
            "review_required": True,
        }
        licenses.append(record)
        if holder_id and license_number:
            add_relationship(
                "holds_license",
                holder_id,
                license_number or f"{authority} ({jurisdiction})",
                source_url=exa_license_source_url,
                source_type="third_party_research",
                source_confidence=record["source_confidence"],
                entity_match_confidence=holder_conf,
                market_scope=jurisdiction or "global",
                evidence_ref=f"exa:licenses.licenses[{index}]",
            )

    # Official regulatory records, when collected.
    regulatory = results.get("regulatory") if isinstance(results.get("regulatory"), dict) else {}
    official_rows = regulatory.get("records") if isinstance(regulatory.get("records"), list) else []
    regulatory_matches: List[Dict[str, Any]] = []
    for row in official_rows:
        if not isinstance(row, dict):
            continue
        holder_name = str(row.get("holder_name") or "").strip()
        holder_id = entity_id_for(holder_name)
        if not holder_id and holder_name:
            # Allow suffix/word-level match for official holder names.
            holder_key = _norm_name(holder_name)
            for entity in entities:
                entity_name = _norm_name(entity["name"])
                if entity_name and (entity_name in holder_key or holder_key in entity_name):
                    holder_id = entity["entity_id"]
                    holder_name = entity["name"] if entity["is_primary"] else holder_name
                    break
        if not holder_id and domain and any(
            str(item).lower().strip(" .") == domain
            for item in (row.get("domains") or [])
        ):
            holder_id = primary_id
            holder_conf = "high"
        else:
            holder_conf = "high" if holder_id else "low"
        official_record = {
            "license_number": str(row.get("license_number") or "").strip(),
            "authority": str(row.get("source_name") or row.get("authority") or ""),
            "jurisdiction": str(row.get("jurisdiction") or ""),
            "license_type": str(row.get("license_type") or ""),
            "activities": list(row.get("activities") or []),
            "status": str(row.get("status") or ""),
            "holder_name": holder_name or primary_entity["name"],
            "holder_entity_id": holder_id or "",
            "domains": list(row.get("domains") or []),
            "brand_names": list(row.get("brand_names") or []),
            "issue_date": row.get("issue_date"),
            "expiry_date": row.get("expiry_date"),
            "source_url": str(row.get("source_url") or ""),
            "source_type": "official_regulatory_register",
            "evidence_state": "regulatory_verification",
            "verification_status": "official_register_match" if holder_id else "unverified",
            "source_confidence": "high",
            "entity_match_confidence": holder_conf,
            "review_required": holder_conf != "high",
            "source_id": row.get("source_id"),
        }
        regulatory_matches.append(official_record)
        # Corroborate an existing Exa licence only when the published licence
        # number matches. Distinct official permits from the same holder must
        # remain separate records (for example land-based vs online permits).
        matched_existing = False
        for license_record in licenses:
            existing_number = str(license_record.get("license_number") or "").strip()
            official_number = str(official_record.get("license_number") or "").strip()
            same_number = bool(
                official_number
                and existing_number
                and _compact_name(existing_number) == _compact_name(official_number)
            )
            same_unnumbered_holder = bool(
                holder_id
                and not official_number
                and not existing_number
                and license_record.get("holder_entity_id") == holder_id
                and _norm_name(license_record.get("jurisdiction") or "")
                and _norm_name(official_record.get("jurisdiction") or "")
                and _norm_name(license_record.get("jurisdiction") or "")
                in _norm_name(official_record.get("jurisdiction") or "")
            )
            if same_number or same_unnumbered_holder:
                license_record["verification_status"] = "official_register_match"
                license_record["evidence_state"] = "regulatory_verification"
                license_record["official_source_url"] = official_record["source_url"]
                license_record["review_required"] = False
                license_record["source_confidence"] = "high"
                if holder_id:
                    license_record["holder_entity_id"] = holder_id
                    license_record["holder_name"] = official_record["holder_name"]
                matched_existing = True
                break
        if not matched_existing:
            licenses.append(official_record)
        if holder_id:
            add_relationship(
                "holds_license",
                holder_id,
                official_record["license_number"] or f"{official_record['authority']} ({official_record['jurisdiction']})",
                source_url=official_record["source_url"],
                source_type="official_regulatory_register",
                evidence_state="regulatory_verification",
                verification_status="official_register_match" if holder_conf == "high" else "unverified",
                matching_rule=f"regulatory:{official_record.get('source_id') or 'adapter'}",
                source_confidence="high",
                entity_match_confidence=holder_conf,
                market_scope=official_record["jurisdiction"] or "global",
                review_required=holder_conf != "high",
            )
        else:
            warnings.append("official_license_holder_unmatched")

    # People (with current/former status).
    management_source = _direction_source_url(management_section, ("people", "management"))
    people: List[Dict[str, Any]] = []
    for index, person in enumerate(management_content.get("people") or []):
        if not isinstance(person, dict):
            continue
        name = str(person.get("name") or "").strip()
        role = str(person.get("role") or "").strip()
        details = str(person.get("details") or "").strip()
        if not name:
            continue
        status = _status_for_person(role, details)
        record = {
            "person_id": f"{primary_id}:person:{slugify(name)}",
            "name": name,
            "role": role,
            "details": details,
            "entity_id": primary_id,
            "status": status,
            "is_current": status in ("current_claimed", "transitioning"),
            "decision_maker_candidate": _is_decision_maker(role, status),
            "linkedin_url": None,
            "source_url": management_source,
            "source_type": "third_party_research",
            "evidence_state": "cited_external_claim" if management_source else "uncited_external_claim",
            "verification_status": "unverified",
            "source_confidence": "medium",
            "entity_match_confidence": "medium",
            "last_verified_at": observed,
            "review_required": True,
        }
        people.append(record)
        evidence_records.append(make_evidence(
            entity_id=primary_id,
            claim_type="management_person",
            claim_value={"name": name, "role": role, "status": status},
            source_url=management_source,
            source_type="third_party_research",
            observed_at=observed,
            market_scope="global",
            evidence_state="cited_external_claim" if management_source else "uncited_external_claim",
            verification_status="unverified",
            matching_rule="exa_management_people",
            confidence="medium",
            source_confidence="medium",
            entity_match_confidence="medium",
            review_required=True,
            metadata={"field_index": index},
        ))

    # Funding: quarantine unrelated same-name records.
    funding_source = _direction_source_url(funding_section, ("funding_rounds", "known_investors"))
    relevant_rounds: List[Dict[str, Any]] = []
    excluded_rounds: List[Dict[str, Any]] = []
    status_notes: List[Dict[str, Any]] = []
    for index, row in enumerate(funding_content.get("funding_rounds") or []):
        if not isinstance(row, dict):
            continue
        relevance, reason = _funding_classification(row, domain)
        if relevance == "unrelated":
            excluded = {
                "index": index,
                "round": str(row.get("round") or ""),
                "amount": str(row.get("amount") or ""),
                "date": str(row.get("date") or ""),
                "reason": reason,
                "source_url": funding_source,
            }
            excluded_rounds.append(excluded)
            excluded_claims.append({
                "direction": "funding",
                "field": f"funding_rounds[{index}]",
                "reason": reason,
                "value": excluded["round"],
            })
            evidence_records.append(make_evidence(
                entity_id=primary_id,
                claim_type="excluded_research_claim",
                claim_value={"direction": "funding", "round": excluded["round"], "reason": reason},
                source_url=funding_source,
                source_type="third_party_research",
                observed_at=observed,
                market_scope="global",
                evidence_state="cited_external_claim" if funding_source else "uncited_external_claim",
                verification_status="rejected",
                matching_rule="cross_entity_contamination_filter",
                confidence="low",
                source_confidence="high",
                entity_match_confidence="rejected",
                review_required=False,
            ))
        elif relevance == "no_funding_reported":
            status_notes.append({
                "message": str(row.get("round") or row.get("details") or "No public funding reported"),
                "date": row.get("date"),
                "source_url": funding_source,
            })
        else:
            relevant_rounds.append({
                "round": str(row.get("round") or ""),
                "amount": str(row.get("amount") or ""),
                "date": str(row.get("date") or ""),
                "details": str(row.get("details") or ""),
                "investors": [
                    str(item) for item in (row.get("investors") or [])[:25]
                ],
                "source_url": funding_source,
                "evidence_state": "cited_external_claim" if funding_source else "uncited_external_claim",
                "verification_status": "unverified",
                "review_required": True,
            })
    known_investors = [
        str(item) for item in (funding_content.get("known_investors") or [])[:25]
    ]

    # Technical + contextual provider relationships.
    igaming = results.get("igaming_stack") if isinstance(results.get("igaming_stack"), dict) else {}
    igaming_findings = igaming.get("findings") if isinstance(igaming.get("findings"), list) else []
    seen_provider_evidence = set()
    for finding in igaming_findings:
        if not isinstance(finding, dict):
            continue
        provider = str(finding.get("provider") or "").strip()
        if not provider:
            continue
        state = str(finding.get("state") or "unknown")
        component = str(finding.get("component") or "")
        key = (provider, component, state)
        if key in seen_provider_evidence:
            continue
        seen_provider_evidence.add(key)
        state_conf = "medium" if state in (
            "asset_delivered", "asset_revalidated", "endpoint_observed",
            "redirect_followed", "catalogue_pair", "supplier_label",
        ) else "low"
        evidence_records.append(make_evidence(
            entity_id=primary_id,
            claim_type="technical_provider_observation",
            claim_value={"provider": provider, "component": component, "state": state},
            source_url="",
            source_type="internal_analysis",
            observed_at=observed,
            market_scope="global",
            evidence_state="technical_observation" if state in (
                "asset_delivered", "asset_revalidated", "endpoint_observed",
                "redirect_followed",
            ) else "inferred_relationship",
            verification_status="unverified",
            matching_rule="igaming_stack_finding",
            confidence=state_conf,
            source_confidence=state_conf,
            entity_match_confidence="high",
            review_required=True,
            metadata={"capture_id": finding.get("capture_id"), "scope": finding.get("scope")},
        ))
        add_relationship(
            "uses_provider",
            primary_id,
            provider,
            source_url="",
            source_type="internal_analysis",
            evidence_state="technical_observation" if state_conf == "medium" else "inferred_relationship",
            verification_status="unverified",
            matching_rule="igaming_stack_finding",
            source_confidence=state_conf,
            entity_match_confidence="high",
            review_required=True,
            evidence_ref=f"igaming:{component}:{state}",
        )

    seo_result = results.get("seo_content") if isinstance(results.get("seo_content"), dict) else {}
    seo_mismatches = seo_result.get("domain_mismatches") if isinstance(seo_result.get("domain_mismatches"), list) else []
    for row in seo_mismatches:
        if not isinstance(row, dict):
            continue
        warnings.append("seo_domain_mismatch")
        evidence_records.append(make_evidence(
            entity_id=primary_id,
            claim_type="seo_domain_mismatch",
            claim_value={
                "field": row.get("field"),
                "declared_domain": row.get("declared_domain"),
                "expected_domain": row.get("expected_domain"),
                "page_file": row.get("page_file"),
            },
            source_url=f"https://{domain}/",
            source_type="operator_website",
            observed_at=observed,
            market_scope="global",
            evidence_state="operator_disclosure",
            verification_status="unverified",
            matching_rule="seo_domain_mismatch",
            confidence="medium",
            source_confidence="high",
            entity_match_confidence="medium",
            review_required=True,
        ))

    contextual = results.get("contextual_evidence") if isinstance(results.get("contextual_evidence"), dict) else {}
    structured_mismatches = (
        contextual.get("structured_domain_mismatches")
        if isinstance(contextual.get("structured_domain_mismatches"), list)
        else []
    )
    for entity in contextual.get("structured_entities") or []:
        if isinstance(entity, dict) and entity.get("domain_mismatch"):
            structured_mismatches.append(entity)
    seen_mismatches = set()
    for entity in structured_mismatches:
        if not isinstance(entity, dict):
            continue
        key = (
            str(entity.get("page_url") or ""),
            str(entity.get("declared_domain") or ""),
            str(entity.get("expected_domain") or ""),
        )
        if key in seen_mismatches:
            continue
        seen_mismatches.add(key)
        warnings.append("structured_data_domain_mismatch")
        evidence_records.append(make_evidence(
            entity_id=primary_id,
            claim_type="structured_domain_mismatch",
            claim_value={
                "structured_name": str(entity.get("name") or "")[:200],
                "structured_url": str(entity.get("url") or "")[:300],
                "declared_domain": entity.get("declared_domain"),
                "expected_domain": entity.get("expected_domain"),
                "mismatch_field": entity.get("domain_mismatch_field"),
            },
            source_url=str(entity.get("page_url") or ""),
            source_type="operator_website",
            observed_at=observed,
            market_scope="global",
            evidence_state="operator_disclosure",
            verification_status="unverified",
            matching_rule="json_ld_domain_mismatch",
            confidence="medium",
            source_confidence="high",
            entity_match_confidence="medium",
            review_required=True,
        ))
    for listing in contextual.get("provider_listings") or []:
        if not isinstance(listing, dict):
            continue
        label = str(listing.get("provider_label") or listing.get("label") or "").strip()
        provider = str(listing.get("registry_provider") or label).strip()
        if not provider:
            continue
        if provider.casefold() in {str(item).casefold() for item in seen_provider_evidence}:
            # Still add contextual evidence record below, but avoid duplicate relation.
            pass
        seen_provider_evidence.add((provider, "contextual_listing", "operator_disclosure"))
        evidence_records.append(make_evidence(
            entity_id=primary_id,
            claim_type="contextual_provider_listing",
            claim_value={
                "provider": provider,
                "provider_label": label,
                "in_registry": bool(listing.get("in_registry")),
                "page_scope": listing.get("scope"),
                "not_game_catalogue_evidence": True,
            },
            source_url=str(listing.get("page_url") or ""),
            source_type="operator_marketing_page",
            observed_at=str(listing.get("observed_at") or observed),
            market_scope=str(listing.get("market_scope") or "global"),
            evidence_state="operator_disclosure",
            verification_status="unverified",
            matching_rule=str(listing.get("matching_rule") or "contextual_studio_listing"),
            confidence="low",
            source_confidence="medium",
            entity_match_confidence="medium",
            review_required=True,
        ))
        add_relationship(
            "uses_provider",
            primary_id,
            provider,
            source_url=str(listing.get("page_url") or ""),
            source_type="operator_marketing_page",
            evidence_state="operator_disclosure",
            verification_status="unverified",
            matching_rule="contextual_studio_listing",
            source_confidence="medium",
            entity_match_confidence="medium",
            market_scope=str(listing.get("market_scope") or "global"),
            review_required=True,
            evidence_ref="contextual_listing:not_game_specific",
        )

    # Catalogue game cards and provider filter links (operator-disclosed
    # catalogue context, weaker than asset-level integration evidence).
    for card in contextual.get("game_cards") or []:
        if not isinstance(card, dict):
            continue
        provider = str(card.get("registry_provider") or "").strip()
        if not provider:
            continue
        title = str(card.get("title") or "").strip()
        evidence_records.append(make_evidence(
            entity_id=primary_id,
            claim_type="catalogue_game_card",
            claim_value={
                "provider": provider,
                "title": title,
                "game_id": card.get("game_id"),
                "provider_code": card.get("provider_code"),
                "artwork_file": card.get("artwork_file"),
                "match_basis": card.get("match_basis"),
            },
            source_url=str(card.get("page_url") or ""),
            source_type="operator_website",
            observed_at=str(card.get("observed_at") or observed),
            market_scope=str(card.get("market_scope") or "global"),
            evidence_state="catalogue_observation",
            verification_status="unverified",
            matching_rule="game_card_title_artwork_provider_code",
            confidence="medium",
            source_confidence="high",
            entity_match_confidence="medium",
            review_required=True,
        ))
        add_relationship(
            "uses_provider",
            primary_id,
            provider,
            source_url=str(card.get("page_url") or ""),
            source_type="operator_website",
            evidence_state="catalogue_observation",
            verification_status="unverified",
            matching_rule="game_card_title_artwork_provider_code",
            source_confidence="high",
            entity_match_confidence="medium",
            market_scope=str(card.get("market_scope") or "global"),
            review_required=True,
            evidence_ref=f"game_card:{title[:80]}",
        )
    for row in contextual.get("provider_filters") or []:
        if not isinstance(row, dict):
            continue
        provider = str(row.get("registry_provider") or "").strip()
        if not provider:
            continue
        evidence_records.append(make_evidence(
            entity_id=primary_id,
            claim_type="catalogue_provider_filter",
            claim_value={
                "provider": provider,
                "label": row.get("label"),
                "reported_count": row.get("reported_count"),
                "filter_path": row.get("filter_path"),
            },
            source_url=str(row.get("page_url") or ""),
            source_type="operator_website",
            observed_at=str(row.get("observed_at") or observed),
            market_scope="global",
            evidence_state="operator_disclosure",
            verification_status="unverified",
            matching_rule="provider_filter_link",
            confidence="low",
            source_confidence="high",
            entity_match_confidence="medium",
            review_required=True,
        ))
        add_relationship(
            "uses_provider",
            primary_id,
            provider,
            source_url=str(row.get("page_url") or ""),
            source_type="operator_website",
            evidence_state="operator_disclosure",
            verification_status="unverified",
            matching_rule="provider_filter_link",
            source_confidence="high",
            entity_match_confidence="medium",
            market_scope="global",
            review_required=True,
            evidence_ref="provider_filter_link",
        )

    # Attach evidence counts and summaries.
    evidence_records = dedupe_evidence(evidence_records)
    # Keep the ledger bounded in the report; full per-analyzer records live in
    # the individual analyzer outputs.
    ledger = evidence_records[:500]
    entity_evidence = defaultdict(int)
    for record in evidence_records:
        entity_evidence[record.get("entity_id") or ""] += 1
    for entity in entities:
        entity["evidence_count"] = entity_evidence.get(entity["entity_id"], 0)

    if excluded_rounds:
        warnings.append("unrelated_research_claims_excluded")
    if not profile_content:
        warnings.append("company_profile_unavailable")

    return {
        "schema": SCHEMA,
        "domain": domain,
        "company_name": company_name,
        "observed_at": observed,
        "primary_entity": primary_entity,
        "entities": entities,
        "brands": brands[:25],
        "domains": primary_domains,
        "licenses": licenses,
        "regulatory_matches": regulatory_matches,
        "relationships": relationships[:200],
        "people": people[:50],
        "funding": {
            "funding_rounds": relevant_rounds[:25],
            "excluded_funding_rounds": excluded_rounds[:25],
            "status_notes": status_notes[:10],
            "known_investors": known_investors,
            "excluded_count": len(excluded_rounds),
        },
        "excluded_research_claims": excluded_claims[:50],
        "evidence_summary": summarize_evidence(evidence_records),
        "evidence_ledger": ledger,
        "warnings": sorted(set(warnings)),
        "review_required": True,
    }
