"""Issuer-specific rules behind a uniform `rules_for(issuer)` interface."""
import re
from pipeline.enrichment import MONEY
from pipeline.evidence import parse


def hsbc_eligibility(lines):
    rules = {}
    for raw in lines:
        line = " ".join(raw.split())
        if "minimum income" in line.lower():
            for amount, kind in re.findall(
                r"INR\s*([\d,]+) per year for (salaried|self-employed) individuals", line, re.I
            ):
                rules.setdefault(kind.lower(), {}).update(
                    minimum_annual_income=int(amount.replace(",", "")),
                    income_evidence=line,
                )
        if "aged between" in line.lower():
            for low, high, kind in re.findall(
                r"(\d+) to (\d+) years old for (salaried|self-employed) individuals", line, re.I
            ):
                rules.setdefault(kind.lower(), {}).update(
                    minimum_age=int(low),
                    maximum_age=int(high),
                    age_evidence=line,
                )
    return [dict(employment_type=k, **v) for k, v in sorted(rules.items())]


def sbi_cashback_table(lines, url):
    rewards = []
    text = " ".join(lines).replace("|", " ")
    pattern = r"\b(Online|Offline(?:\s*\(POS at Merchant Outlets\))?)\s+(\d+)\s*%\s+(?:[₹\x60]|Rs\.?|INR)?\s*([\d,]+)"
    for fields in re.finditer(pattern, text, re.I):
        rate = int(fields[2])
        if rate <= 100:
            rewards.append(
                dict(
                    reward_type="cashback",
                    reward_unit="percent",
                    reward_rate=rate,
                    spend_category=fields[1],
                    monthly_cap=None,
                    statement_cycle_cap=float(fields[3].replace(",", "")),
                    exclusions=None,
                    evidence=fields[0],
                    source_url=url,
                )
            )
    return rewards


def _extract_prose_fees(payload, lines):
    issues = []
    prose_pattern = re.compile(
        r"\b(joining|annual(?: renewal)?) fee(?: for the [^?.,]{1,65} credit card| when you take out a new card)?\s*(?:is|of)?\s*"
        + MONEY,
        re.I,
    )
    for raw in lines:
        line = " ".join(raw.split()).strip(" *")
        if len(line) > 600:
            continue
        fees = {}
        for match in prose_pattern.finditer(line):
            field = "joining_fee" if match[1].lower() == "joining" else "annual_fee"
            fees[field] = float(match[2].replace(",", ""))
        if fees and re.search(r"/\s*(nil|zero|free|₹|INR|[0-9])", line, re.I):
            if line not in payload.setdefault("fee_options", []):
                payload["fee_options"].append(line)
            continue
        for key, value in fees.items():
            if payload[key] not in (None, value):
                issues.append("conflicting " + key)
            else:
                payload[key] = value
                evidence = payload["evidence"].setdefault(key, [])
                if line not in evidence:
                    evidence.append(line)
    return issues


class IssuerRules:
    """Default rule set supporting optional fee-schedule table matching."""

    def apply(
        self,
        payload,
        lines,
        *,
        source=None,
        warnings=None,
        terms_lines=None,
        terms_url=None,
        fee_schedule=None,
        sample=False,
    ):
        issues = list(warnings or [])
        if fee_schedule and source:
            fee_lines, fee_url, fee_hash, fee_kind = fee_schedule
            card_name = source.get("card_name", "")
            for row in fee_lines:
                hit = re.match(
                    re.escape(card_name) + r"\s+([\d,]+)\s+([\d,]+)(?:\s|$)",
                    row.strip(),
                    re.I,
                )
                if hit:
                    for field, amount in zip(("joining_fee", "annual_fee"), hit.groups()):
                        numeric = int(amount.replace(",", ""))
                        if payload[field] not in (None, numeric):
                            issues.append("conflicting " + field)
                        else:
                            payload[field] = numeric
                            payload["evidence"].setdefault(field, []).append(row)
                            payload.setdefault("field_sources", {})[field] = fee_url
                    payload["fee_schedule"] = dict(
                        source_url=fee_url,
                        content_hash=fee_hash,
                        source_type=fee_kind,
                    )
                    break
        return sorted(set(issues))


class HsbcRules(IssuerRules):
    """HSBC prose fees, salaried/self-employed eligibility bands, and PDF fee cross-checks."""

    def apply(
        self,
        payload,
        lines,
        *,
        source=None,
        warnings=None,
        terms_lines=None,
        terms_url=None,
        fee_schedule=None,
        sample=False,
    ):
        issues = super().apply(
            payload,
            lines,
            source=source,
            warnings=warnings,
            terms_lines=terms_lines,
            terms_url=terms_url,
            fee_schedule=fee_schedule,
            sample=sample,
        )
        if not sample:
            issues.extend(_extract_prose_fees(payload, lines))
        bands = hsbc_eligibility(lines)
        if bands or sample:
            payload["eligibility_rules"] = bands
        if terms_lines is not None:
            pdf_fields, pdf_issues = parse(terms_lines)
            issues.extend(pdf_issues)
            for field in ("annual_fee", "joining_fee"):
                if pdf_fields[field] is None:
                    continue
                if payload[field] is not None and payload[field] != pdf_fields[field]:
                    issues.append("HTML/PDF conflict: " + field)
                elif payload[field] is None:
                    payload[field] = pdf_fields[field]
                    payload["evidence"][field] = pdf_fields["evidence"][field]
                    if terms_url:
                        payload.setdefault("field_sources", {})[field] = terms_url
        return sorted(set(issues))


class AuBankRules(IssuerRules):
    """AU Small Finance Bank prose fee wording."""

    def apply(
        self,
        payload,
        lines,
        *,
        source=None,
        warnings=None,
        terms_lines=None,
        terms_url=None,
        fee_schedule=None,
        sample=False,
    ):
        issues = super().apply(
            payload,
            lines,
            source=source,
            warnings=warnings,
            terms_lines=terms_lines,
            terms_url=terms_url,
            fee_schedule=fee_schedule,
            sample=sample,
        )
        if not sample:
            issues.extend(_extract_prose_fees(payload, lines))
        return sorted(set(issues))


class IdfcFirstRules(IssuerRules):
    """IDFC FIRST named FAQ sentence clarifying joining vs second-year annual fee."""

    def apply(
        self,
        payload,
        lines,
        *,
        source=None,
        warnings=None,
        terms_lines=None,
        terms_url=None,
        fee_schedule=None,
        sample=False,
    ):
        issues = super().apply(
            payload,
            lines,
            source=source,
            warnings=warnings,
            terms_lines=terms_lines,
            terms_url=terms_url,
            fee_schedule=fee_schedule,
            sample=sample,
        )
        card_name = (source or {}).get("card_name", "")
        if not sample and card_name:
            faq_pattern = re.compile(
                r"The "
                + re.escape(card_name)
                + r" comes with a Joining Fee of ₹([\d,]+) \+ GST and an Annual Fee "
                r"\(applicable from second card anniversary year\) of ₹([\d,]+) \+ GST(?:[.]|$)",
                re.I,
            )
            for line in lines:
                match = faq_pattern.match(" ".join(line.split()))
                if match:
                    for key, value in zip(("joining_fee", "annual_fee"), match.groups()):
                        payload[key] = float(value.replace(",", ""))
                        payload["evidence"][key] = [line]
                    issues = [w for w in issues if w not in {"conflicting joining_fee", "conflicting annual_fee"}]
                    break
        return sorted(set(issues))


class SbiCardRules(IssuerRules):
    """SBI Card cashback PDF rate table and schedule validation."""

    def apply(
        self,
        payload,
        lines,
        *,
        source=None,
        warnings=None,
        terms_lines=None,
        terms_url=None,
        fee_schedule=None,
        sample=False,
    ):
        issues = super().apply(
            payload,
            lines,
            source=source,
            warnings=warnings,
            terms_lines=terms_lines,
            terms_url=terms_url,
            fee_schedule=fee_schedule,
            sample=sample,
        )
        if terms_lines is not None:
            rules = sbi_cashback_table(terms_lines, terms_url)
            for rule in rules:
                if rule not in payload["rewards"]:
                    payload["rewards"].append(rule)
            if not rules and not payload.get("fee_schedule"):
                issues.append("cashback PDF layout requires review")
        return sorted(set(issues))


class HdfcBankRules(IssuerRules):
    """HDFC Bank FAQ fee disambiguation when Metal/current and legacy plastic variants share one page."""

    def apply(
        self,
        payload,
        lines,
        *,
        source=None,
        warnings=None,
        terms_lines=None,
        terms_url=None,
        fee_schedule=None,
        sample=False,
    ):
        issues = super().apply(
            payload,
            lines,
            source=source,
            warnings=warnings,
            terms_lines=terms_lines,
            terms_url=terms_url,
            fee_schedule=fee_schedule,
            sample=sample,
        )
        card_name = (source or {}).get("card_name", "")
        if not sample and card_name:
            tokens = [
                t
                for t in re.findall(r"[a-z0-9]+", card_name.lower())
                if t not in {"hdfc", "bank", "credit", "card", "edition"}
            ]
            faq_pattern = re.compile(
                r"joining fee of (?:₹|INR|Rs\.?)\s*([\d,]+).*?(?:annual(?:\s+renewal)?|renewal)\s+fee of (?:₹|INR|Rs\.?)\s*([\d,]+)",
                re.I,
            )
            for line in lines:
                norm = " ".join(line.split())
                if tokens and all(t in norm.lower() for t in tokens):
                    match = faq_pattern.search(norm)
                    if match:
                        for key, value in zip(("joining_fee", "annual_fee"), match.groups()):
                            payload[key] = float(value.replace(",", ""))
                            payload["evidence"][key] = [norm]
                        issues = [
                            w
                            for w in issues
                            if w not in {"conflicting joining_fee", "conflicting annual_fee"}
                        ]
                        break
            if "membership period requires review" in issues:
                mem_rx = re.compile(
                    r"^membership\s+fees?\s*[:|–-]?\s*(?:(?:₹|INR|Rs\.?)\s*([\d,]+(?:\.\d{1,2})?)|(nil|zero))",
                    re.I,
                )
                has_annual_context = any(
                    re.search(r"\b(?:annual|renewal|joining)\b", ln, re.I) for ln in lines
                )
                mem_vals = []
                for line in lines:
                    norm = " ".join(line.strip(" *-").split())
                    m = mem_rx.match(norm)
                    if m:
                        val = 0.0 if m[2] else float(m[1].replace(",", ""))
                        mem_vals.append((val, norm))
                uniq_vals = {v for v, _ in mem_vals}
                if has_annual_context and len(uniq_vals) == 1:
                    val, evidence_line = mem_vals[0]
                    for field in ("joining_fee", "annual_fee"):
                        if payload.get(field) is None:
                            payload[field] = val
                            payload["evidence"].setdefault(field, []).append(evidence_line)
                    issues = [w for w in issues if w != "membership period requires review"]
        return sorted(set(issues))


class AmexRules(IssuerRules):
    """American Express India First-Year vs Second-Year-Onwards fee phrasing."""

    def apply(
        self,
        payload,
        lines,
        *,
        source=None,
        warnings=None,
        terms_lines=None,
        terms_url=None,
        fee_schedule=None,
        sample=False,
    ):
        issues = super().apply(
            payload,
            lines,
            source=source,
            warnings=warnings,
            terms_lines=terms_lines,
            terms_url=terms_url,
            fee_schedule=fee_schedule,
            sample=sample,
        )
        if not sample:
            first_yr = re.compile(r"first\s+year\s+fee\s*[:|–-]?\s*" + MONEY, re.I)
            second_yr = re.compile(r"second\s+year\s+onwards\s*[:|–-]?\s*" + MONEY, re.I)
            for raw in lines:
                line = " ".join(raw.split())
                if len(line) > 300:
                    continue
                m1 = first_yr.search(line)
                if m1 and payload.get("joining_fee") is None:
                    payload["joining_fee"] = float(m1[1].replace(",", ""))
                    payload["evidence"].setdefault("joining_fee", []).append(line)
                m2 = second_yr.search(line)
                if m2 and payload.get("annual_fee") is None:
                    payload["annual_fee"] = float(m2[1].replace(",", ""))
                    payload["evidence"].setdefault("annual_fee", []).append(line)
        return sorted(set(issues))


DEFAULT_RULES = IssuerRules()
ISSUER_RULES = {
    "American Express": AmexRules(),
    "AU Small Finance Bank": AuBankRules(),
    "HDFC Bank": HdfcBankRules(),
    "HSBC": HsbcRules(),
    "IDFC FIRST Bank": IdfcFirstRules(),
    "SBI Card": SbiCardRules(),
}


def rules_for(issuer):
    return ISSUER_RULES.get(issuer, DEFAULT_RULES)
