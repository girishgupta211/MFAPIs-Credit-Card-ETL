"""Issuer-specific rules behind a uniform `rules_for(issuer)` interface."""
import re
from pipeline.decision_fields import (
    LIFETIME_FREE_RE,
    LTF_DISQUALIFIER_RE,
    _extract_waiver_spend,
    _has_nonzero_fee_mention,
    _has_nonzero_specific_fee,
)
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


_MULTI_FEE_VARIANT_RE = re.compile(r"/\s*(?:nil|zero|free|₹|INR|Rs\.?|[0-9])", re.I)
_FEE_VALUE_PART = r"(?:(?:₹|INR|Rs\.?)\s*([\d,]+(?:\.\d{1,2})?)|(?:₹|INR|Rs\.?)?\s*(nil|zero|free)\b)"


def _record_rule_field(payload, field, value, line):
    existing = payload.get(field)
    if existing is None:
        payload[field] = value
    elif existing != value:
        return False
    ev = payload.setdefault("evidence", {}).setdefault(field, [])
    if line not in ev:
        ev.append(line)
    return True


def _record_fee_option(payload, line):
    opts = payload.setdefault("fee_options", [])
    if line not in opts:
        opts.append(line)


def _join_adjacent_fee_lines(lines):
    merged = []
    for idx, raw in enumerate(lines):
        line = " ".join(raw.split()).strip(" *")
        if (
            re.fullmatch(
                r"(?:joining|annual(?:\s+(?:membership|renewal))?|renewal|first\s+year|1st\s+year|"
                r"second\s+year(?:\s+onwards)?|2nd\s+year(?:\s+onwards)?)\s+fees?(?:\s*\([^)]*\))?\s*[:|–—-]?",
                line,
                re.I,
            )
            and idx + 1 < len(lines)
        ):
            nxt = " ".join(lines[idx + 1].split()).strip(" *")
            if nxt and len(nxt) <= 120:
                line = f"{line} {nxt}"
        merged.append(line)
    return merged


def _parse_fee_match_value(num_grp, zero_grp):
    if zero_grp:
        return 0.0
    if num_grp:
        return float(num_grp.replace(",", ""))
    return None


class AxisBankRules(IssuerRules):
    """Axis Bank prose/table fee phrasing and EDGE Rewards/Miles notes without flagging clean cards."""

    _JOINING_RE = re.compile(
        r"\b(?:joining|first\s+year|1st\s+year)\s+fees?"
        r"(?:\s*(?:[-–—]\s*primary\s+card|for\s+[^.,;]{1,65}))?\s*(?:is|of)?\s*[:|–—-]?\s*"
        + _FEE_VALUE_PART,
        re.I,
    )
    _ANNUAL_RE = re.compile(
        r"\b(?:annual(?:\s+(?:renewal|membership))?|renewal|second\s+year(?:\s+onwards)?|2nd\s+year(?:\s+onwards)?)"
        r"\s*(?:fees?)?(?:\s*\((?:(?:from\s+)?(?:2nd|second)\s+year\s+onwards|per\s+annum)\))?"
        r"(?:\s*(?:[-–—]\s*primary\s+card|for\s+[^.,;]{1,65}))?\s*(?:is|of)?\s*[:|–—-]?\s*"
        + _FEE_VALUE_PART,
        re.I,
    )
    _JOINING_PIPE_RE = re.compile(r"^joining\s+fees?\s*\|\s*([\d,]+)(?:\s|\(|$)", re.I)
    _ANNUAL_PIPE_RE = re.compile(r"^(?:annual|renewal)\s+fees?\s*\|\s*([\d,]+)(?:\s|\(|$)", re.I)
    _FIRST_YR_NIL_RE = re.compile(r"\b(?:1st|first)\s+year\s*[:|–—-]\s*(nil|zero|free)\b", re.I)
    _EDGE_NOTE_RE = re.compile(r"\bedge\s+(?:rewards?(?:\s+points?)?|miles?)\b", re.I)
    _EDGE_VAL_RE = re.compile(
        r"\b1\s+edge\s+(?:reward\s+point|mile)\s*(?:=|equals|worth|is)\s*(?:up\s*to\s*)?(?:₹|INR|Rs\.?|Re\.?)\s*(\d+(?:\.\d{1,3})?)",
        re.I,
    )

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
            merged_lines = _join_adjacent_fee_lines(lines)
            has_nonzero_joining = payload.get("joining_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(
                merged_lines, "(?:joining|first\\s+year|1st\\s+year)"
            )
            has_nonzero_annual = payload.get("annual_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(
                merged_lines, "(?:annual|renewal|second\\s+year|2nd\\s+year)"
            )
            for line in merged_lines:
                if not line or len(line) > 600 or line.endswith("?"):
                    continue
                if (
                    len(line) <= 300
                    and self._EDGE_NOTE_RE.search(line)
                    and (
                        re.search(r"\d", line)
                        or (
                            len(line) >= 24
                            and re.search(
                                r"\b(?:earn|redeem|transfer|convert|welcome|milestone|bonus|worth|value|accelerated|partner)\b",
                                line,
                                re.I,
                            )
                        )
                    )
                ):
                    notes = payload.setdefault("reward_notes", [])
                    if line not in notes:
                        notes.append(line)
                    ev_rn = payload.setdefault("evidence", {}).setdefault("reward_notes", [])
                    if line not in ev_rn:
                        ev_rn.append(line)
                    ev_val = self._EDGE_VAL_RE.search(line)
                    if ev_val and payload.get("reward_point_value_inr") is None:
                        val = float(ev_val.group(1))
                        if 0 < val <= 100:
                            _record_rule_field(payload, "reward_point_value_inr", val, line)

                if re.search(r"\badd[- ]?on\b", line, re.I) or line.count("|") > 1:
                    continue
                if _MULTI_FEE_VARIANT_RE.search(line) and re.search(r"\b(?:joining|annual|renewal)\s+fee", line, re.I):
                    _record_fee_option(payload, line)
                    continue

                if payload.get("joining_fee") is None:
                    mj = self._JOINING_RE.search(line)
                    if mj and not re.search(r"\bwaiv", line[: mj.start()], re.I):
                        val = _parse_fee_match_value(mj.group(1), mj.group(2))
                        if val is not None and (val > 0 or not has_nonzero_joining):
                            _record_rule_field(payload, "joining_fee", val, line)
                    else:
                        mp = self._JOINING_PIPE_RE.match(line)
                        if mp:
                            val = float(mp.group(1).replace(",", ""))
                            if val <= 500000:
                                _record_rule_field(payload, "joining_fee", val, line)
                        elif not has_nonzero_joining and self._FIRST_YR_NIL_RE.search(line):
                            _record_rule_field(payload, "joining_fee", 0.0, line)

                if payload.get("annual_fee") is None:
                    ma = self._ANNUAL_RE.search(line)
                    if ma and not re.search(r"\bwaiv", line[: ma.start()], re.I):
                        val = _parse_fee_match_value(ma.group(1), ma.group(2))
                        if val is not None and (val > 0 or not has_nonzero_annual):
                            _record_rule_field(payload, "annual_fee", val, line)
                    else:
                        mp = self._ANNUAL_PIPE_RE.match(line)
                        if mp:
                            val = float(mp.group(1).replace(",", ""))
                            if val <= 500000:
                                _record_rule_field(payload, "annual_fee", val, line)

                if payload.get("annual_fee_waiver_spend") is None:
                    waiver = _extract_waiver_spend(line)
                    if waiver is not None:
                        _record_rule_field(payload, "annual_fee_waiver_spend", waiver, line)
        return sorted(set(issues))


class KotakRules(IssuerRules):
    """Kotak Mahindra Bank fee phrasing and annual/renewal fee waiver spend thresholds."""

    _JOINING_RE = re.compile(
        r"\bjoining\s+fees?(?:\s+for\s+[^.,;]{1,65})?\s*(?:is|of)?\s*\*?\s*[:|–—-]?\s*" + _FEE_VALUE_PART,
        re.I,
    )
    _ANNUAL_RE = re.compile(
        r"\b(?:annual(?:\s+(?:renewal|membership))?|renewal)\s+fees?(?:\s+for\s+[^.,;]{1,65})?\s*(?:is|of)?\s*\*?\s*[:|–—-]?\s*"
        + _FEE_VALUE_PART,
        re.I,
    )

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
            merged_lines = _join_adjacent_fee_lines(lines)
            has_nonzero_joining = payload.get("joining_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(
                merged_lines, "joining"
            )
            has_nonzero_annual = payload.get("annual_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(
                merged_lines, "(?:annual|renewal)"
            )
            for line in merged_lines:
                if not line or len(line) > 600 or line.endswith("?"):
                    continue
                if re.search(r"\badd[- ]?on\b", line, re.I) or line.count("|") > 1:
                    continue
                if _MULTI_FEE_VARIANT_RE.search(line) and re.search(r"\b(?:joining|annual|renewal)\s+fee", line, re.I):
                    _record_fee_option(payload, line)
                    continue

                if payload.get("joining_fee") is None and not re.search(r"\bwaiver\s+of\s+joining\b", line, re.I):
                    mj = self._JOINING_RE.search(line)
                    if mj:
                        val = _parse_fee_match_value(mj.group(1), mj.group(2))
                        if val is not None and (val > 0 or not has_nonzero_joining):
                            _record_rule_field(payload, "joining_fee", val, line)

                if payload.get("annual_fee") is None and not re.search(
                    r"\b(?:waiver\s+of\s+(?:annual|renewal)|(?:annual|renewal)\s+fees?\s+waiver)\b", line, re.I
                ):
                    ma = self._ANNUAL_RE.search(line)
                    if ma:
                        val = _parse_fee_match_value(ma.group(1), ma.group(2))
                        if val is not None and (val > 0 or (not has_nonzero_annual and "if downgraded" not in line.lower())):
                            _record_rule_field(payload, "annual_fee", val, line)

                if payload.get("annual_fee_waiver_spend") is None:
                    waiver = _extract_waiver_spend(line)
                    if waiver is not None:
                        _record_rule_field(payload, "annual_fee_waiver_spend", waiver, line)
        return sorted(set(issues))


class RblBankRules(IssuerRules):
    """RBL Bank card-page fee wording including paired fees, prose fees, and First Year Free."""

    _PAIRED_RE = re.compile(
        r"\bjoining\s*(?:fee\s*)?(?:/|&|and)\s*(?:annual|renewal)(?:\s+membership)?\s+fees?\s*(?:is|of)?\s*[:|–—-]?\s*"
        + _FEE_VALUE_PART,
        re.I,
    )
    _JOINING_RE = re.compile(
        r"\bjoining(?:\s+membership)?\s+fees?(?:\s+for\s+[^.,;]{1,80})?\s*(?:is|of|[:|–—-])+\s*(?:just\s+)?"
        + _FEE_VALUE_PART,
        re.I,
    )
    _ANNUAL_RE = re.compile(
        r"\b(?:annual(?:\s+(?:membership|renewal))?|renewal(?:\s+membership)?)\s+fees?"
        r"(?:\s+for\s+[^.,;]{1,80})?\s*(?:is|of|[:|–—-])+\s*(?:just\s+)?"
        + _FEE_VALUE_PART,
        re.I,
    )
    _FIRST_YR_FREE_RE = re.compile(
        r"\b(?:first|1st)[- ]year\s+(?:free|fee\s*[:|–—-]\s*(?:nil|zero|free))\b",
        re.I,
    )
    _FIRST_YR_CAVEAT_RE = re.compile(
        r"\b(?:no\s+welcome|welcome\s+(?:rewards?|gift|benefit)|not\s+(?:given|applicable|eligible)|for\s+(?:first|1st)[- ]year\s+free\s+cards?)\b",
        re.I,
    )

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
            merged_lines = _join_adjacent_fee_lines(lines)
            has_nonzero_joining = payload.get("joining_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(
                merged_lines, "joining"
            )
            has_nonzero_annual = payload.get("annual_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(
                merged_lines, "(?:annual|renewal)"
            )
            for line in merged_lines:
                if not line or len(line) > 600 or line.endswith("?"):
                    continue
                if re.search(r"\badd[- ]?on\b", line, re.I) or line.count("|") > 1:
                    continue
                if _MULTI_FEE_VARIANT_RE.search(line) and re.search(r"\b(?:joining|annual|renewal)\s+fee", line, re.I):
                    _record_fee_option(payload, line)
                    continue

                mp = self._PAIRED_RE.search(line)
                if mp:
                    val = _parse_fee_match_value(mp.group(1), mp.group(2))
                    if val is not None:
                        if payload.get("joining_fee") is None and (val > 0 or not has_nonzero_joining):
                            _record_rule_field(payload, "joining_fee", val, line)
                        if payload.get("annual_fee") is None and (val > 0 or not has_nonzero_annual):
                            _record_rule_field(payload, "annual_fee", val, line)
                else:
                    if payload.get("joining_fee") is None:
                        mj = self._JOINING_RE.search(line)
                        if mj and not re.search(r"\bwaiv", line[: mj.start()], re.I):
                            val = _parse_fee_match_value(mj.group(1), mj.group(2))
                            if val is not None and (val > 0 or not has_nonzero_joining):
                                _record_rule_field(payload, "joining_fee", val, line)
                    if payload.get("annual_fee") is None and not re.search(
                        r"\b(?:preferred\s+banking\s+customers|waiver\s+of\s+(?:annual|renewal))\b", line, re.I
                    ):
                        ma = self._ANNUAL_RE.search(line)
                        if ma and not re.search(r"\bwaiv", line[: ma.start()], re.I):
                            val = _parse_fee_match_value(ma.group(1), ma.group(2))
                            if val is not None and (val > 0 or not has_nonzero_annual):
                                _record_rule_field(payload, "annual_fee", val, line)

                # First Year Free strictly sets joining_fee = 0.0 and NEVER touches annual_fee
                if (
                    payload.get("joining_fee") is None
                    and not has_nonzero_joining
                    and self._FIRST_YR_FREE_RE.search(line)
                    and not self._FIRST_YR_CAVEAT_RE.search(line)
                ):
                    _record_rule_field(payload, "joining_fee", 0.0, line)

                if payload.get("annual_fee_waiver_spend") is None:
                    waiver = _extract_waiver_spend(line)
                    if waiver is not None:
                        _record_rule_field(payload, "annual_fee_waiver_spend", waiver, line)
        return sorted(set(issues))


class IciciRules(IssuerRules):
    """ICICI Bank fee phrasing (Joining, 2nd-Year-Onwards Annual, and explicit Lifetime Free)."""

    _JOINING_RE = re.compile(
        r"\bjoining\s+fees?(?:\s*\((?:one[- ]?time|1st\s+year|first\s+year)\))?\s*(?:is|of)?\s*[:|–—-]?\s*"
        + _FEE_VALUE_PART,
        re.I,
    )
    _ANNUAL_RE = re.compile(
        r"\b(?:annual(?:\s+(?:renewal|membership))?|renewal)\s+fees?"
        r"(?:\s*\((?:(?:from\s+)?(?:2nd|second)\s+year\s+onwards|per\s+annum|annual)\))?"
        r"\s*(?:(?:from\s+)?(?:2nd|second)\s+year\s+onwards)?\s*(?:is|of)?\s*[:|–—-]?\s*"
        + _FEE_VALUE_PART,
        re.I,
    )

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
            merged_lines = _join_adjacent_fee_lines(lines)
            has_nonzero_joining = payload.get("joining_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(
                merged_lines, "joining"
            )
            has_nonzero_annual = payload.get("annual_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(
                merged_lines, "(?:annual|renewal)"
            )
            has_any_nonzero = _has_nonzero_fee_mention(merged_lines)

            for line in merged_lines:
                if not line or len(line) > 600 or line.endswith("?"):
                    continue
                if re.search(r"\badd[- ]?on\b", line, re.I) or line.count("|") > 1:
                    continue
                if _MULTI_FEE_VARIANT_RE.search(line) and re.search(r"\b(?:joining|annual|renewal)\s+fee", line, re.I):
                    _record_fee_option(payload, line)
                    continue

                if payload.get("joining_fee") is None:
                    mj = self._JOINING_RE.search(line)
                    if mj and not re.search(r"\bwaiv", line[: mj.start()], re.I):
                        val = _parse_fee_match_value(mj.group(1), mj.group(2))
                        if val is not None and (val > 0 or not has_nonzero_joining):
                            _record_rule_field(payload, "joining_fee", val, line)

                if payload.get("annual_fee") is None and not re.search(
                    r"\b(?:annual|renewal)\s+fee\s+waiver\b", line, re.I
                ):
                    ma = self._ANNUAL_RE.search(line)
                    if ma and not re.search(r"\bwaiv", line[: ma.start()], re.I):
                        val = _parse_fee_match_value(ma.group(1), ma.group(2))
                        if val is not None and (val > 0 or not has_nonzero_annual):
                            _record_rule_field(payload, "annual_fee", val, line)

                if payload.get("annual_fee_waiver_spend") is None:
                    waiver = _extract_waiver_spend(line)
                    if waiver is not None:
                        _record_rule_field(payload, "annual_fee_waiver_spend", waiver, line)

            # Explicit Lifetime Free (only when no non-zero fee and no fee options or waiver spend exist)
            if (
                not payload.get("fee_options")
                and not has_any_nonzero
                and payload.get("joining_fee") in (None, 0, 0.0)
                and payload.get("annual_fee") in (None, 0, 0.0)
                and payload.get("annual_fee_waiver_spend") is None
            ):
                for line in merged_lines:
                    if not line or len(line) > 350 or line.endswith("?"):
                        continue
                    if re.search(r"\badd[- ]?on\b", line, re.I) or LTF_DISQUALIFIER_RE.search(line):
                        continue
                    if LIFETIME_FREE_RE.search(line):
                        if payload.get("joining_fee") is None:
                            _record_rule_field(payload, "joining_fee", 0.0, line)
                        if payload.get("annual_fee") is None:
                            _record_rule_field(payload, "annual_fee", 0.0, line)
                        break
        return sorted(set(issues))


DEFAULT_RULES = IssuerRules()
ISSUER_RULES = {
    "American Express": AmexRules(),
    "AU Small Finance Bank": AuBankRules(),
    "Axis Bank": AxisBankRules(),
    "HDFC Bank": HdfcBankRules(),
    "HSBC": HsbcRules(),
    "ICICI Bank": IciciRules(),
    "IDFC FIRST Bank": IdfcFirstRules(),
    "Kotak Mahindra Bank": KotakRules(),
    "RBL Bank": RblBankRules(),
    "SBI Card": SbiCardRules(),
}


def rules_for(issuer):
    return ISSUER_RULES.get(issuer, DEFAULT_RULES)
