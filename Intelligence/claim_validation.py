"""Offline screening of high-risk assertions in the generated narrative.

Line numbers are relative to the AI narrative, excluding the deterministic header.
No model text is copied into validation metadata.
"""
import re

_PERMIT = re.compile(r"\b\d{6}-[a-z]-\d{6}-\d{3}\b", re.I)
_CONTRACT = re.compile(
    r"\b(?:partnered with|has partnered with)\b|"
    r"\b(?:signed|secured|entered into|has|holds|have) (?:an? |the )?"
    r"(?:(?:exclusive|commercial|binding|direct|confirmed|signed) )*"
    r"(?:partnership|contract|agreement|deal)\b|"
    r"\b(?:confirmed|verified|exclusive|official) (?:commercial )?"
    r"(?:partner(?:ship)?|contract|agreement|deal|supplier)\b|"
    r"\b(?:commercial )?(?:contracts?|partnerships?|agreements?) (?:is |are )?(?:confirmed|verified|signed)\b"
)
_SUPPLIER = re.compile(
    r"\b(?:powered by|supplied by|integrated with|uses|"
    r"(?:sportsbook|casino|platform|payments?|live dealer) (?:provider|supplier)(?: is|:)?)\s+"
    r"(?P<name>[\w.-]+(?: [\w.-]+){0,4})"
)
_SUBJECT_SUPPLIER = re.compile(
    r"^(?:[-*] )?(?P<name>[\w.-]+(?: [\w.-]+){0,4}?) "
    r"(?:powers|supplies|provides|is (?:the |a )?(?:confirmed )?)"
    r" *(?:the |its )?(?:sportsbook|casino platform|payment platform|live dealer)\b"
)
_METRICS = {
    "game cards": "game_cards",
    "provider listings": "provider_listings",
    "provider filters": "provider_filters",
}


def _key(value):
    return " ".join(re.findall(r"[^\W_]+", str(value).casefold()))


def validate_claims(text, report):
    entity = report.get("entity_resolution") or {}
    primary = entity.get("primary_entity") or {}
    markets = entity.get("market_operators") or []
    coverage = report.get("coverage") or {}
    totals = (report.get("contextual_evidence") or {}).get("totals") or {}
    permits = {}
    for row in entity.get("regulatory_matches") or entity.get("licenses") or []:
        if row.get("verification_status") != "official_register_match" or row.get("review_required"):
            continue
        if not (row.get("official_source_url") or row.get("source_url")):
            continue
        number = _PERMIT.search(str(row.get("license_number") or ""))
        if number and row.get("holder_name"):
            holders = permits.setdefault(number.group().lower(), {})
            holders.setdefault(_key(row["holder_name"]), set()).add(_key(row.get("status") or ""))

    providers = (report.get("provider_resolution") or {}).get("providers") or {}
    aliases = {}
    for name, row in providers.items():
        for alias in [name, row.get("canonical_name"), *(row.get("aliases") or [])]:
            if alias and _key(alias):
                aliases[_key(alias)] = row
    findings = []
    for line_no, raw in enumerate(text.splitlines(), 1):
        def flag(code, source):
            finding = {"line": line_no, "code": code, "evidence": source}
            if finding not in findings:
                findings.append(finding)

        line = raw.casefold().replace("**", "")
        for clause in re.split(r"(?<=[.!?;])\s+|,\s+but\s+", line):
            words = " " + _key(clause) + " "
            if re.search(r"\b(?:website operator is|operated by|registered domain holder(?: is|:))\s+", clause) or "(website operator)" in clause:
                operator = re.split(r"\b(?:website operator is|operated by|registered domain holder(?: is|:))\s+", clause)[-1]
                before = "(website operator)" in clause
                if before:
                    operator = clause.split("(website operator)", 1)[0]
                expected = primary.get("name") if primary.get("website_operator") else None
                if markets:
                    candidates = []
                    for market in markets:
                        labels = {_key(market["jurisdiction"])}
                        if "united kingdom" in labels:
                            labels.update({"uk", "great britain"})
                        if any(f" {label} " in words for label in labels):
                            candidates.append(market)
                    expected = None
                    if len(candidates) == 1 and candidates[0]["status"] == "matched":
                        expected = candidates[0]["holder_name"]
                actual = " " + _key(operator) + " "
                target = " " + _key(expected or "") + " "
                if not expected or not (actual.endswith(target) if before else actual.startswith(target)):
                    flag("operator_mismatch", "entity_resolution.market_operators" if markets else "entity_resolution.primary_entity")
            for number in _PERMIT.findall(clause):
                if re.search(r"\b(?:unverified|unconfirmed|not verified|not confirmed)\b", clause):
                    continue
                holders = permits.get(number)
                if not holders:
                    flag("unsupported_ukgc_permit", "entity_resolution.regulatory_matches")
                else:
                    matched = [holder for holder in holders if f" {holder} " in words]
                    if len(matched) != 1:
                        flag("permit_holder_needs_review", "entity_resolution.regulatory_matches")
                    else:
                        statuses = set(re.findall(r"\b(active|inactive|expired|revoked|suspended)\b", clause))
                        if re.search(r"\bnot active\b", clause):
                            statuses.discard("active")
                            statuses.add("inactive")
                        if statuses - holders[matched[0]]:
                            flag("permit_status_mismatch", "entity_resolution.regulatory_matches")

            for match in _CONTRACT.finditer(clause):
                if not re.search(r"\b(?:no|not|never|without|no evidence of|no proof of)\s+(?:(?:an?|the)\s+)?$",
                                 clause[:match.start()]):
                    flag("unsupported_commercial_relationship", "provider_resolution.providers")

            for match in (*_SUPPLIER.finditer(clause), *_SUBJECT_SUPPLIER.finditer(clause)):
                claim = _key(match["name"])
                if claim.partition(" ")[0] in {"unknown", "unverified", "unconfirmed", "not"}:
                    continue
                if re.search(r"\b(?:not|never)\s+$", clause[:match.start()]):
                    continue
                if match.group().startswith("uses ") and not re.search(
                    r"\b(?:sportsbook|supplier|provider|platform|casino|payments?)\b", clause
                ):
                    continue
                choices = [key for key in aliases if (claim + " ").startswith(key + " ")]
                if not choices:
                    flag("unknown_supplier", "provider_resolution.providers")
                    continue
                provider = aliases[max(choices, key=len)]
                stages = provider.get("relationship_stages") or {}
                if stages.get("technical_delivery") != "observed":
                    flag("supplier_delivery_unconfirmed", "provider_resolution.providers")
                elif "sportsbook" in words and "sportsbook" not in (provider.get("roles") or []):
                    flag("supplier_role_mismatch", "provider_resolution.providers")

            if (coverage.get("status") != "complete" or coverage.get("limited_scope")) and re.search(
                r"\b(?:coverage (?:is |was )?(?:complete|100%)|full coverage|100% coverage)", clause
            ):
                flag("coverage_overstated", "coverage.status")
            if entity.get("enforcement_actions") and re.search(
                r"\bno (?:known |recorded )?(?:regulatory |enforcement )+actions?\b", clause
            ):
                flag("enforcement_denied", "entity_resolution.enforcement_actions")
            for amount, kind in re.findall(r"\b(\d+) (restricted|partial|incomplete) captures?\b", clause):
                field = kind + "_captures"
                if amount != str(coverage.get(field)):
                    flag("count_mismatch", "coverage." + field)
            for amount, label in re.findall(r"\b([\d,]+) (game cards|provider listings|provider filters)\b", clause):
                count = amount.replace(",", "")
                if count and count != str(totals.get(_METRICS[label])):
                    flag("count_mismatch", "contextual_evidence.totals." + _METRICS[label])

    return {"schema": "claim_validation/1", "status": "requires_review" if findings else "passed",
            "finding_count": len(findings), "findings": findings}
