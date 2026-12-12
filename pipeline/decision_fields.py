"""Extract consumer decision-making fields (waivers, forex, APR, lounges, eligibility, perks, exclusions)."""
import re

MONEY = r"(?:₹|INR|Rs\.?)\s*([0-9][0-9,]*(?:\.\d{1,2})?)"
LAKH = r"(?:₹|INR|Rs\.?)\s*(\d+(?:\.\d+)?)\s*(?:lakh|lac)s?"
AMT_OR_LAKH = r"(?:₹|INR|Rs\.?)\s*(\d+(?:\.\d+)?)\s*(?:lakh|lac)s?|(?:₹|INR|Rs\.?)\s*([0-9][0-9,]*(?:\.\d{1,2})?)"
AMT_OR_LAKH_FLEX = (
    r"(?:(?:₹|INR|Rs\.?)\s*)?(\d+(?:\.\d+)?)\s*(?:lakh|lac)s?"
    r"|(?:₹|INR|Rs\.?)\s*([0-9][0-9,]*(?:\.\d{1,2})?)"
)

NETWORK_PATTERNS = (
    ("RuPay", r"\brupay\b"),
    ("Visa", r"\bvisa\b"),
    ("Mastercard", r"\bmaster\s?card\b"),
    ("American Express", r"\b(?:american express|amex)\b"),
    ("Diners Club", r"\bdiners\s?club\b"),
)

CATEGORY_KEYWORDS = (
    ("business", r"\b(?:business|corporate|commercial|msme|biz)\b"),
    ("travel", r"\b(?:travel|air\s?miles?|airline|indigo|avios|vistara|air\s?india|flight|lounge)\b"),
    ("cashback", r"\b(?:cashback|cash\s?back|cashpoints?)\b"),
    ("fuel", r"\b(?:fuel|hpcl|iocl|bpcl|indian\s?oil|bharat\s+petroleum|petrol)\b"),
    ("dining", r"\b(?:dining|eazydiner|swiggy|zomato|restaurant)\b"),
    ("shopping", r"\b(?:shopping|amazon|flipkart|myntra|nykaa|retail|online\s+spends?)\b"),
    ("entertainment", r"\b(?:pvr|inox|bookmyshow|movies?|entertainment)\b"),
    ("secured", r"\b(?:fixed deposit|fd[- ]backed|against fd|secured credit card)\b"),
    ("upi", r"\b(?:upi|rupay\s+credit\s+card)\b"),
    ("lifestyle", r"\b(?:lifestyle|golf|concierge|wellness|spa|club\s+marriott)\b"),
    (
        "premium",
        r"\b(?:infinia|magnus|emeralde|reserve|burgundy|solitaire|zenith\+?|aurum|marquee|celesta|"
        r"pinnacle|imperia|wealth|private|metal\s+(?:edition|credit\s+card)|super[- ]?premium|"
        r"ultra[- ]?premium|premium\s+credit\s+card|invite[- ]only|infinite|world\s+elite)\b",
    ),
)

LINE_CATEGORY_PATTERNS = (
    (
        "business",
        r"\b(?:(?:business|corporate|commercial|msme)\s+(?:credit\s+cards?|spends?|expenses?)|"
        r"credit\s+cards?\s+for\s+(?:business|businesses|corporate|msme))\b",
    ),
    ("secured", r"\b(?:fixed deposit|fd[- ]backed|against fd|secured credit card)\b"),
    ("cashback", r"\b(?:cashback\s+credit\s+card|\d+(?:\.\d+)?%\s*cash\s?back\s+on)\b"),
    ("fuel", r"\b(?:hpcl|iocl|bpcl|indian\s?oil|bharat\s+petroleum|fuel\s+credit\s+card)\b"),
    ("dining", r"\b(?:eazydiner|swiggy|zomato|complimentary\s+dining|dining\s+discounts?|%\s*off\s+on\s+dining)\b"),
    ("shopping", r"\b(?:amazon|flipkart|myntra|nykaa|online\s+shopping)\b"),
    ("entertainment", r"\b(?:pvr|inox|bookmyshow|complimentary\s+movie\s+tickets?|buy\s+1\s+get\s+1\s+movie)\b"),
    ("lifestyle", r"\b(?:complimentary\s+golf|golf\s+(?:rounds?|games?|lessons?)|concierge\s+services?|lifestyle\s+credit\s+card)\b"),
    ("premium", r"\b(?:super[- ]?premium|ultra[- ]?premium|premium\s+credit\s+card|metal\s+credit\s+card|invite[- ]only)\b"),
)

EXCLUSION_TOPICS = (
    "rent",
    "wallet",
    "fuel",
    "emi",
    "government",
    "insurance",
    "utilities",
    "utility",
    "education",
    "jewellery",
    "jewelry",
    "cash withdrawal",
    "cash advance",
    "balance transfer",
    "quasi-cash",
    "tax",
)

NEGATIVE_AMOUNT_RE = re.compile(
    r"(?:(?:salary|income|itr|fee)s?\s*(?:[:|>=≥]\s*(?:(?:₹|INR|Rs\.?)\s*)?|[-–—]?\s*(?:₹|INR|Rs\.?)\s*)-\d|"
    r"(?:₹|INR|Rs\.?)\s*-\d)",
    re.I,
)

MONTHLY_INCOME_RE = re.compile(
    r"\b(?:(?:min(?:imum)?|net|gross|take[- ]?home)\s+){0,2}"
    r"monthly\s+(?:income|salary)\b"
    r"(?:\s*(?:should\s+be|must\s+be|of|is|at\s+least|above|over|more\s+than|exceeding|greater\s+than|[:|–—-]|>=|>|≥))+"
    r"\s*(?:" + AMT_OR_LAKH + r")",
    re.I,
)
MONTHLY_INCOME_SUFFIX_RE = re.compile(
    r"\b(?:(?:min(?:imum)?|net|gross|take[- ]?home)\s+)?(?:salary|income)\b[^.;]{0,35}?"
    r"(?:" + AMT_OR_LAKH + r")\s*(?:and\s+above\s+|or\s+more\s+)?(?:per\s+month|p\.?\s*m\.?|/\s*month|monthly)\b",
    re.I,
)

ANNUAL_INCOME_RE = re.compile(
    r"\b(?:(?:(?:min(?:imum)?|net|gross|personal)\s+){0,2}"
    r"(?:annual\s+(?:income(?:\s+tax\s+return(?:\s*\(itr\))?)?|salary|itr)"
    r"|income\s+tax\s+return(?:\s*\(itr\))?"
    r"|itr))\b"
    r"(?:\s*(?:should\s+be|must\s+be|filed\s+for|of|is|at\s+least|above|over|more\s+than|exceeding|greater\s+than|[:|–—-]|>=|>|≥))+"
    r"\s*(?:" + AMT_OR_LAKH + r")",
    re.I,
)
ANNUAL_INCOME_SUFFIX_RE = re.compile(
    r"\b(?:(?:min(?:imum)?|net|gross|personal)\s+)?(?:income|salary|itr)\b[^.;]{0,40}?"
    r"(?:" + AMT_OR_LAKH + r")\s*(?:and\s+above\s+|or\s+more\s+)?(?:per\s+annum|per\s+year|p\.?\s*a\.?|/\s*year|annually)\b",
    re.I,
)

AGE_RANGE_EXPLICIT_RE = re.compile(
    r"\b(?:aged?\s+(?:between\s+)?|age(?:\s+(?:limit|criteria|group|bracket|range))?\s*[:|–—-]?\s*(?:between\s+)?)"
    r"(\d{1,3})\s*(?:to|and|[-–—])\s*(\d{1,3})(?:\s*(?:years?|yrs?\.?))?\b",
    re.I,
)
AGE_RANGE_YRS_RE = re.compile(
    r"\b(\d{1,3})\s*(?:to|and|[-–—])\s*(\d{1,3})\s*(?:years?|yrs?\.?)\b"
    r"(?!\s+of\s+(?:service|experience|employment|tenure|validity))",
    re.I,
)
MIN_AGE_RE = re.compile(
    r"(?:"
    r"\bmin(?:imum)?\s+age\s*(?:is|of|limit|criteria|[:|–—-]|>=|>|≥)?\s*(\d{1,3})\b(?:\s*(?:years?|yrs?\.?))?"
    r"|\bmin(?:imum)?\s*[:|–—-]?\s*(\d{1,3})\s*(?:years?|yrs?\.?)\b(?!\s+of\s+(?:service|experience|employment|tenure|validity))"
    r"|\b(?:over|above|at\s+least)\s+(\d{1,3})\s*(?:years?|yrs?\.?)\s+of\s+age\b"
    r"|\b(\d{1,3})\+\s*(?:years?|yrs?\.?)\s+of\s+age\b"
    r")",
    re.I,
)
MAX_AGE_RE = re.compile(
    r"(?:"
    r"\bmax(?:imum)?\s+age\s*(?:is|of|limit|criteria|[:|–—-]|<=|<|≤)?\s*(\d{1,3})\b(?:\s*(?:years?|yrs?\.?))?"
    r"|\bmax(?:imum)?\s*[:|–—-]?\s*(\d{1,3})\s*(?:years?|yrs?\.?)\b(?!\s+of\s+(?:service|experience|employment|tenure|validity))"
    r"|\b(?:up\s*to|below|under)\s+(\d{1,3})\s*(?:years?|yrs?\.?)\s+of\s+age\b"
    r")",
    re.I,
)
AGE_NON_ELIGIBILITY_RE = re.compile(r"\b(?:tenure|validity|valid\s+for|warranty|lock[- ]?in|emi|loan)\b", re.I)

LOUNGE_COMBINED_DOM_INTL_RE = re.compile(
    r"\b(?:up\s*to\s+)?(\d{1,2})\s+(?:(?:complimentary|free|annual|quarterly|monthly)\s+){0,2}domestic\s+"
    r"(?:(?:airport\s+)?lounge(?:\s+(?:visits?|access(?:es)?))?\s+)?(?:and|&)\s+"
    r"(?:up\s*to\s+)?(\d{1,2})\s+(?:(?:complimentary|free|annual|quarterly|monthly)\s+){0,2}international\s+"
    r"(?:airport\s+)?lounge(?:\s+(?:visits?|access(?:es)?)|s)?",
    re.I,
)
LOUNGE_COMBINED_INTL_DOM_RE = re.compile(
    r"\b(?:up\s*to\s+)?(\d{1,2})\s+(?:(?:complimentary|free|annual|quarterly|monthly)\s+){0,2}international\s+"
    r"(?:(?:airport\s+)?lounge(?:\s+(?:visits?|access(?:es)?))?\s+)?(?:and|&)\s+"
    r"(?:up\s*to\s+)?(\d{1,2})\s+(?:(?:complimentary|free|annual|quarterly|monthly)\s+){0,2}domestic\s+"
    r"(?:airport\s+)?lounge(?:\s+(?:visits?|access(?:es)?)|s)?",
    re.I,
)
LOUNGE_DOMESTIC_RE = re.compile(
    r"\b(?:up\s*to\s+)?(\d{1,2})\s+(?:(?:complimentary|free|annual|quarterly|monthly)\s+){0,2}"
    r"domestic\s+(?!railway\b)(?:(?:airport|air)\s+)?(?:and\s+railway\s+)?lounge(?:\s+(?:visits?|access(?:es)?)|s)?",
    re.I,
)
LOUNGE_INTERNATIONAL_RE = re.compile(
    r"\b(?:up\s*to\s+)?(\d{1,2})\s+(?:(?:complimentary|free|annual|quarterly|monthly)\s+){0,2}"
    r"international\s+(?:(?:airport|air)\s+)?lounge(?:\s+(?:visits?|access(?:es)?)|s)?",
    re.I,
)
LOUNGE_UNLIMITED_RE = re.compile(
    r"\bunlimited\s+(?:(?:complimentary|free)\s+)?(?:(?:domestic|international|airport|global)\s*(?:and|&|/)?\s*){0,3}lounge(?:\s+(?:visits?|access(?:es)?))?\b",
    re.I,
)
LOUNGE_ANNUAL_PERIOD_RE = re.compile(
    r"\b(?:annual(?:ly)?|(?:per|in\s+a|every|each|a)\s+(?:calendar\s+|card\s+|anniversary\s+)?year|/\s*year|p\.?\s*a\.?)\b",
    re.I,
)
LOUNGE_QUARTERLY_PERIOD_RE = re.compile(
    r"\b(?:quarterly|(?:per|in\s+a|every|each|a)\s+(?:calendar\s+)?quarter|/\s*(?:calendar\s+)?quarter)\b",
    re.I,
)
LOUNGE_MONTHLY_PERIOD_RE = re.compile(
    r"\b(?:monthly|(?:per|in\s+a|every|each|a)\s+(?:calendar\s+)?month|/\s*(?:calendar\s+)?month)\b",
    re.I,
)
LOUNGE_SPEND_SPLIT_RE = re.compile(
    r"\b(?:upon|on\s+(?:spend|spending|completing|reaching|achieving)|subject\s+to|"
    r"minimum\s+spend|for\s+spend|if\s+you\s+spend|spend(?:s|ing)?)\b",
    re.I,
)
LOUNGE_NEXT_CLAUSE_RE = re.compile(
    r"\b(?:and|&)\s+(?:up\s*to\s+)?\d{1,2}\s+(?:(?:complimentary|free|annual|quarterly|monthly)\s+){0,2}(?:domestic|international)\b",
    re.I,
)

ZERO_FOREX_RE = re.compile(
    r"(?:"
    r"\b(?:zero|nil|no|0(?:\.0+)?\s*%)\s+(?:forex|foreign\s+currency|foreign\s+exchange|cross[- ]currency)\s*(?:mark[- ]?up|fee|charge)s?\b"
    r"|\b(?:forex|foreign\s+currency|foreign\s+exchange|cross[- ]currency)\s*(?:mark[- ]?up(?:\s+(?:fee|charge)s?)?|fee|charge)\s*"
    r"(?:is|of|at|@|[:|–—-])?\s*(?:zero|nil|0(?:\.0+)?\s*%)\b"
    r"|\b(?:zero|0(?:\.0+)?\s*%)\s+mark[- ]?up(?:\s+(?:fee|charge))?\b"
    r")",
    re.I,
)
FOREX_CONTEXT_RE = re.compile(
    r"(?:\b(?:forex|foreign\s+currency|foreign\s+exchange|cross[- ]currency)\b[^.;]{0,80}?(?:\b(?:mark[- ]?up|fee|charge)s?\b|%)"
    r"|\bmark[- ]?up\s+(?:fee|charge)s?\b)",
    re.I,
)

NONZERO_FEE_MENTION_RE = re.compile(
    r"\b(?:joining|annual(?:\s+(?:membership|renewal))?|renewal(?:\s+membership)?|membership|"
    r"(?:first|1st|second|2nd)\s+year(?:\s+onwards)?)\s*(?:fees?)?(?:\s*\([^)]{0,45}\))?\s*"
    r"(?:is|of|at|[:|–—-])\s*(?:just\s+)?(?:₹|INR|Rs\.?)\s*([0-9][0-9,]*(?:\.\d{1,2})?)",
    re.I,
)
NONZERO_FEE_PIPE_RE = re.compile(
    r"^(?:joining|annual|renewal|membership)\s+fees?\s*\|\s*([0-9][0-9,]*(?:\.\d{1,2})?)(?:\s|\(|$)",
    re.I,
)

LIFETIME_FREE_RE = re.compile(
    r"(?:"
    r"\blifetime\s+free(?:\s+credit\s+card)?\b"
    r"|\bfree\s+for\s+life\b"
    r"|\b(?:zero|no|nil)\s+joining\s*(?:fee\s*)?(?:&|and|or|/)\s*(?:(?:zero|no|nil)\s+)?(?:annual|renewal)\s+fees?\b"
    r"|\bjoining\s*(?:fee\s*)?(?:&|and|/)\s*(?:annual|renewal)(?:\s+membership)?\s+fees?\s*[:|–—-]\s*(?:nil|zero|free|₹\s*0|INR\s*0|Rs\.?\s*0)\b"
    r")",
    re.I,
)
LTF_DISQUALIFIER_RE = re.compile(
    r"(?:"
    r"\b(?:first|1st)[- ]year\s+free\b"
    r"|\b(?:waive[ds]?|waiver|reversed?|reversal|spend(?:s|ing|t)?|make\s+it\s+lifetime\s+free|convert\s+to\s+lifetime\s+free)\b"
    r"|\b(?:if|provided|unless|however|upon|subject\s+to|select\*?|salary\s+account|burgundy|preferred|downgraded|limited\s+period|offer\s+valid)\b"
    r"|\b(?:not\s+(?:a\s+)?(?:lifetime\s+)?free|is\s+not\s+free)\b"
    r"|\b(?:our\s+lifetime\s+free|explore\b|how\s+to\s+apply|eligibility\s+criteria\s+for\s+lifetime|steps\s+to\s+avail|i\s+am\s+extremely\s+satisfied)\b"
    r")",
    re.I,
)
ZERO_JOINING_ONLY_RE = re.compile(
    r"(?:"
    r"\b(?:zero|no)\s+joining\s+fees?\b"
    r"|\bjoining\s+fees?\s*[:|–—-]\s*(?:nil|zero|free|₹\s*0|INR\s*0|Rs\.?\s*0)(?:\s|$|[.,;+])"
    r")",
    re.I,
)
ZERO_ANNUAL_ONLY_RE = re.compile(
    r"(?:"
    r"\b(?:zero|no)\s+annual\s+fees?\b"
    r"|\bannual\s+fees?\s*[:|–—-]\s*(?:nil|zero|free|₹\s*0|INR\s*0|Rs\.?\s*0)(?:\s|$|[.,;+])"
    r")",
    re.I,
)


def _parse_indian_amount(line):
    lakh = re.search(LAKH, line, re.I)
    if lakh:
        return round(float(lakh.group(1)) * 100000, 2)
    amt = re.search(MONEY, line, re.I)
    if amt:
        return float(amt.group(1).replace(",", ""))
    return None


def _parse_amount_groups(lakh_grp, plain_grp):
    if lakh_grp is not None:
        return round(float(lakh_grp) * 100000, 2)
    if plain_grp is not None:
        return float(plain_grp.replace(",", ""))
    return None


def _has_negative_amount(line):
    return bool(NEGATIVE_AMOUNT_RE.search(line))


def _record(payload, key, value, line):
    existing = payload.get(key)
    if existing is None:
        payload[key] = value
    elif existing != value:
        return
    ev = payload.setdefault("evidence", {}).setdefault(key, [])
    if line not in ev:
        ev.append(line)


def _split_employment_clauses(line):
    has_sal = bool(re.search(r"\bsalaried\b", line, re.I))
    has_self = bool(re.search(r"\bself[- ]employed\b", line, re.I))
    if not (has_sal and has_self):
        return [line]
    # Keep shared declarations like "(for both Salaried, Self Employed)" intact
    if re.search(r"\b(?:both\s+)?salaried\s*(?:,|/|&|and|or)\s*self[- ]employed\b", line, re.I):
        return [line]
    parts = [p.strip() for p in re.split(r"[.;|]+|\s+\bor\b\s+(?=(?:INR|Rs\.?|₹|self[- ]employed|salaried|an?\s+))", line, flags=re.I) if p.strip()]
    return parts if len(parts) > 1 else [line]


def _extract_eligibility_from_line(line):
    if line.endswith("?") or _has_negative_amount(line):
        return []
    results = []
    for clause in _split_employment_clauses(line):
        if _has_negative_amount(clause):
            continue
        emp_types = []
        if re.search(r"\bsalaried\b", clause, re.I):
            emp_types.append("salaried")
        if re.search(r"\bself[- ]employed\b", clause, re.I):
            emp_types.append("self-employed")

        monthly_val = None
        m_mon = MONTHLY_INCOME_RE.search(clause) or MONTHLY_INCOME_SUFFIX_RE.search(clause)
        if m_mon:
            val = _parse_amount_groups(m_mon.group(1), m_mon.group(2))
            if val is not None and 5000 <= val <= 5000000:
                monthly_val = val

        annual_val = None
        m_ann = ANNUAL_INCOME_RE.search(clause) or ANNUAL_INCOME_SUFFIX_RE.search(clause)
        if m_ann:
            val = _parse_amount_groups(m_ann.group(1), m_ann.group(2))
            if val is not None and 100000 <= val <= 50000000:
                annual_val = val

        min_age = None
        max_age = None
        has_age_word = bool(re.search(r"\b(?:age[ds]?|years?\s+of\s+age|cardholder|applicant|salaried|self[- ]employed)\b", clause, re.I))
        skip_age = bool(AGE_NON_ELIGIBILITY_RE.search(clause)) and not bool(re.search(r"\bage[ds]?\b", clause, re.I))
        if not skip_age:
            m_range = AGE_RANGE_EXPLICIT_RE.search(clause)
            if not m_range and (has_age_word or len(clause) <= 40):
                m_range = AGE_RANGE_YRS_RE.search(clause)
            if m_range:
                lo, hi = int(m_range.group(1)), int(m_range.group(2))
                if 18 <= lo < hi <= 85:
                    min_age, max_age = lo, hi
            else:
                m_min = MIN_AGE_RE.search(clause)
                m_max = MAX_AGE_RE.search(clause)
                lo = int(next(g for g in m_min.groups() if g is not None)) if m_min else None
                hi = int(next(g for g in m_max.groups() if g is not None)) if m_max else None
                if lo is not None and hi is not None:
                    if 18 <= lo < hi <= 85:
                        min_age, max_age = lo, hi
                elif lo is not None and 18 <= lo <= 84:
                    min_age = lo
                elif hi is not None and 19 <= hi <= 85:
                    max_age = hi

        if any(v is not None for v in (monthly_val, annual_val, min_age, max_age)):
            results.append(
                {
                    "emp_types": emp_types,
                    "minimum_monthly_salary": monthly_val,
                    "minimum_annual_income": annual_val,
                    "minimum_age": min_age,
                    "maximum_age": max_age,
                }
            )
    return results


def _merge_eligibility_rule(rules, emp_type, data, line):
    target = next((r for r in rules if r.get("employment_type") == emp_type), None)
    if target is None:
        target = {"employment_type": emp_type}
        rules.append(target)
    changed = False
    for field in ("minimum_monthly_salary", "minimum_annual_income"):
        val = data.get(field)
        if val is not None and target.get(field) is None:
            target[field] = val
            target.setdefault("income_evidence", line)
            changed = True
    for field in ("minimum_age", "maximum_age"):
        val = data.get(field)
        if val is not None and target.get(field) is None:
            target[field] = val
            target.setdefault("age_evidence", line)
            changed = True
    return changed


def _lounge_period_multiplier(prefix, tail):
    # Trim spend clauses and subsequent distinct lounge clauses so another clause's period never leaks
    visit_tail = LOUNGE_SPEND_SPLIT_RE.split(tail, maxsplit=1)[0]
    visit_tail = LOUNGE_NEXT_CLAUSE_RE.split(visit_tail, maxsplit=1)[0]
    head_window = f"{prefix} {visit_tail}"
    if LOUNGE_ANNUAL_PERIOD_RE.search(head_window):
        return 1
    if LOUNGE_QUARTERLY_PERIOD_RE.search(head_window):
        return 4
    if LOUNGE_MONTHLY_PERIOD_RE.search(head_window):
        return 12
    return 1


def _is_guest_or_directory_lounge_match(line, start, end):
    before = line[max(0, start - 35) : start].lower()
    if re.search(r"\b(?:guest|companion)\b", before):
        return True
    matched = line[start:end].lower()
    after = line[end : end + 30].lower()
    if not re.search(r"\b(?:visit|visits|access|accesses)\b", matched) and re.search(
        r"^\s*(?:across|worldwide|globally|in\s+india|network)\b", after
    ):
        return True
    return False


def _extract_lounge_spend_trigger(line, prev_line=""):
    if line.endswith("?"):
        return None
    if re.search(r"\b(?:annual|renewal|joining|membership)\s+fee\s+waiv", line, re.I):
        return None
    has_lounge = bool(re.search(r"\blounge\b", line, re.I))
    if not has_lounge:
        # Allow concise adjacent lounge heading followed immediately by spend trigger line
        if not (
            prev_line
            and len(prev_line) <= 80
            and not prev_line.endswith("?")
            and re.search(r"\blounge\b", prev_line, re.I)
            and not re.search(r"\b(?:annual|renewal|joining|membership|milestone|welcome)\b", line, re.I)
        ):
            return None
    amount = _parse_indian_amount(line)
    if amount is None or amount < 1000:
        return None
    has_spend_word = bool(
        re.search(
            r"\b(?:spend(?:s|ing|t)?|minimum\s+spend|spend[- ]based|retail\s+spends?|eligible\s+spends?)\b",
            line,
            re.I,
        )
    )
    has_period_trigger = bool(
        re.search(
            r"\b(?:(?:in|during)\s+(?:the\s+)?(?:previous|preceding|prior|last|a|each|every)?\s*(?:calendar\s+)?(?:quarter|month)|"
            r"(?:previous|preceding|prior)\s+(?:calendar\s+)?(?:quarter|month)|"
            r"per\s+(?:calendar\s+)?(?:quarter|month))\b",
            line,
            re.I,
        )
    )
    if has_spend_word and has_period_trigger:
        return line
    if has_lounge and (has_spend_word or has_period_trigger):
        return line
    return None


def _extract_waiver_spend(line):
    if line.endswith("?") or _has_negative_amount(line):
        return None
    if re.search(
        r"\b(?:not\s+applicable|no\s+(?:annual|renewal)\s+fee\s+waiver|"
        r"fuel\s+surcharge|railway\s+surcharge|petrol\s+pumps?|fuel\s+stations?)\b",
        line,
        re.I,
    ):
        return None
    if not re.search(r"\b(?:waive[ds]?|waiver|waved\s+off|reversed?|reversal)\b", line, re.I):
        return None
    has_annual_fee_ctx = bool(
        re.search(
            r"\b(?:(?:annual|renewal|membership)\s+fees?|fee\s+(?:waiver|reversal)|"
            r"waiver\s+of\s+(?:annual|renewal|membership)\s+fees?|annual\s+renewal\s+waiver)\b",
            line,
            re.I,
        )
    )
    if not has_annual_fee_ctx:
        return None
    # Prefer amount explicitly attached to spend phrasing (avoids grabbing the fee amount on the same line)
    spend_after = re.search(
        r"\b(?:spend(?:s|ing|t)?|retail\s+spends?|anniversary\s+spends?|annual\s+spends?)\b[^.;]{0,35}?(?:"
        + AMT_OR_LAKH_FLEX
        + r")",
        line,
        re.I,
    )
    if spend_after:
        val = _parse_amount_groups(spend_after.group(1), spend_after.group(2))
        if val is not None and 10000 <= val <= 50000000:
            return val
    spend_before = re.search(
        r"(?:" + AMT_OR_LAKH_FLEX + r")\s*(?:annual|anniversary|retail)?\s*spends?\b",
        line,
        re.I,
    )
    if spend_before:
        val = _parse_amount_groups(spend_before.group(1), spend_before.group(2))
        if val is not None and 10000 <= val <= 50000000:
            return val
    candidates = []
    for match in re.finditer(AMT_OR_LAKH, line, re.I):
        val = _parse_amount_groups(match.group(1), match.group(2))
        if val is not None and 10000 <= val <= 50000000:
            candidates.append(val)
    return max(candidates) if candidates else None


def _extract_forex_markup(line):
    if line.endswith("?"):
        return None
    if ZERO_FOREX_RE.search(line) and not re.search(r"\bnot\s+zero\b", line, re.I):
        return 0.0
    if not FOREX_CONTEXT_RE.search(line):
        return None
    # Require the percentage to be locally attached to the forex/markup phrase, skipping GST rates
    near = re.search(
        r"(?:mark[- ]?up|forex|foreign\s+currency|foreign\s+exchange|cross[- ]currency)[^.;]{0,50}?(\d+(?:\.\d{1,2})?)\s*%(?!\s*gst\b)",
        line,
        re.I,
    ) or re.search(
        r"(\d+(?:\.\d{1,2})?)\s*%(?!\s*gst\b)[^.;]{0,35}?(?:mark[- ]?up|forex|foreign\s+currency|foreign\s+exchange|cross[- ]currency)",
        line,
        re.I,
    )
    if near:
        val = float(near.group(1))
        if 0 <= val <= 10:
            return val
    return None


def _has_nonzero_fee_mention(lines):
    for raw in lines:
        line = " ".join(raw.split()).strip(" *")
        if not line or len(line) > 500 or line.endswith("?"):
            continue
        if re.search(r"\b(?:add[- ]?on|late\s+payment|cash\s+(?:advance|withdrawal)|over[- ]?limit|replacement|reissue|redemption)\b", line, re.I):
            continue
        for m in NONZERO_FEE_MENTION_RE.finditer(line):
            if float(m.group(1).replace(",", "")) > 0:
                return True
        m_pipe = NONZERO_FEE_PIPE_RE.match(line)
        if m_pipe and float(m_pipe.group(1).replace(",", "")) > 0:
            return True
    return False


def _has_nonzero_specific_fee(lines, kind):
    pattern = re.compile(
        r"\b" + kind + r"(?:\s+(?:membership|renewal))?\s+fees?(?:\s*\([^)]{0,45}\))?\s*"
        r"(?:is|of|at|[:|–—-])\s*(?:just\s+)?(?:₹|INR|Rs\.?)\s*([0-9][0-9,]*(?:\.\d{1,2})?)",
        re.I,
    )
    pipe_pat = re.compile(r"^" + kind + r"\s+fees?\s*\|\s*([0-9][0-9,]*(?:\.\d{1,2})?)(?:\s|\(|$)", re.I)
    for raw in lines:
        line = " ".join(raw.split()).strip(" *")
        if not line or len(line) > 500 or re.search(r"\badd[- ]?on\b", line, re.I):
            continue
        for m in pattern.finditer(line):
            if float(m.group(1).replace(",", "")) > 0:
                return True
        mp = pipe_pat.match(line)
        if mp and float(mp.group(1).replace(",", "")) > 0:
            return True
    return False


def extract_decision_fields(payload, lines, source_url="", card_name=""):
    """Populate consumer decision fields conservatively with source-line evidence."""
    networks = list(payload.get("card_network") or [])
    categories = list(payload.get("card_category") or [])
    welcome = list(payload.get("welcome_benefits") or [])
    milestones = list(payload.get("milestone_benefits") or [])
    exclusions = list(payload.get("reward_exclusions") or [])
    elig_rules = list(payload.get("eligibility_rules") or [])
    elig_rules_added = False
    seen_emp_types = {}

    def _add_cat(cat):
        if cat not in categories:
            categories.append(cat)

    identity_text = f"{card_name} {source_url}"
    for net_name, pat in NETWORK_PATTERNS:
        if re.search(pat, identity_text, re.I) and net_name not in networks:
            networks.append(net_name)

    for cat_name, pat in CATEGORY_KEYWORDS:
        if re.search(pat, identity_text, re.I):
            _add_cat(cat_name)

    prev_line = ""
    for raw in lines:
        line = " ".join(raw.split()).strip(" *")
        if not line or len(line) > 500:
            prev_line = ""
            continue
        low = line.lower()

        # Card network mentions in concise specification lines
        if len(line) <= 180:
            for net_name, pat in NETWORK_PATTERNS:
                if re.search(pat, line, re.I) and net_name not in networks:
                    networks.append(net_name)

        # UPI on Credit Card capability
        if re.search(r"\bupi\b", line, re.I) and re.search(
            r"\b(?:rupay|link|scan|pay|merchant|credit card on upi|upi payments?)\b", line, re.I
        ):
            _record(payload, "upi_enabled", True, line)
            _add_cat("upi")

        # Annual / renewal fee waiver spend threshold
        waiver_spend = _extract_waiver_spend(line)
        if waiver_spend is not None:
            _record(payload, "annual_fee_waiver_spend", waiver_spend, line)

        # Foreign currency / forex markup fee percentage (including explicit Zero Forex)
        forex_val = _extract_forex_markup(line)
        if forex_val is not None:
            _record(payload, "forex_markup_pct", forex_val, line)

        # Revolving interest rate (monthly & annual APR)
        if not line.endswith("?") and re.search(
            r"\b(?:interest(?:\s+(?:rate|charges?))?|finance\s+charges?|revolving\s+credit|apr)\b",
            line,
            re.I,
        ):
            monthly = re.search(
                r"(\d+(?:\.\d{1,2})?)\s*%\s*(?:per\s+month|p\.?\s*m\.?|/\s*month|monthly)\b",
                line,
                re.I,
            ) or re.search(
                r"\bmonthly\s+(?:interest(?:\s+rate)?|finance\s+charges?)\s*(?:is|of|at|@|[:|–—-])?\s*(\d+(?:\.\d{1,2})?)\s*%",
                line,
                re.I,
            )
            annual = re.search(
                r"(\d+(?:\.\d{1,2})?)\s*%\s*(?:per\s+annum|p\.?\s*a\.?|/\s*(?:year|annum)|annual(?:ly)?|apr)\b",
                line,
                re.I,
            ) or re.search(
                r"\b(?:annual(?:ized)?\s+(?:interest(?:\s+rate)?|percentage\s+rate)|apr)\s*(?:is|of|at|@|[:|–—-])?\s*(\d+(?:\.\d{1,2})?)\s*%",
                line,
                re.I,
            )
            if not monthly and annual:
                pair_m = re.search(r"(\d+(?:\.\d{1,2})?)\s*%\s*\(\s*\d+(?:\.\d{1,2})?\s*%\s*(?:annual|p\.?\s*a\.?|per\s+annum)", line, re.I)
                if pair_m and 0 < float(pair_m.group(1)) <= 6:
                    monthly = pair_m
            if monthly and 0 < float(monthly.group(1)) <= 10:
                _record(payload, "interest_rate_monthly_pct", float(monthly.group(1)), line)
            if annual and 0 < float(annual.group(1)) <= 100:
                _record(payload, "interest_rate_annual_pct", float(annual.group(1)), line)

        # Fuel surcharge waiver % and cap
        if "fuel surcharge" in low and "waiver" in low:
            pct = re.search(r"(\d+(?:\.\d{1,2})?)\s*%", line)
            if pct and float(pct.group(1)) <= 10:
                _record(payload, "fuel_surcharge_waiver_pct", float(pct.group(1)), line)
            cap = re.search(r"(?:up\s*to|max(?:imum)?|capped at)\s*" + MONEY, line, re.I)
            if cap:
                _record(payload, "fuel_surcharge_waiver_cap", float(cap.group(1).replace(",", "")), line)

        # Add-on card fee
        if re.search(r"\badd[- ]?on\s+cards?\b", line, re.I) and re.search(
            r"\b(?:free|nil|zero|fee|charges?|₹|inr|rs\.?)\b", line, re.I
        ):
            if re.search(r"\b(?:free|nil|zero|complimentary|no\s+fee)\b", line, re.I):
                _record(payload, "addon_card_fee", 0.0, line)
            else:
                amt = _parse_indian_amount(line)
                if amt is not None and amt <= 25000:
                    _record(payload, "addon_card_fee", amt, line)

        # Cash advance / late payment fee notes
        if re.search(r"\bcash\s+(?:advance|withdrawal)\s+(?:fee|charge)\b", line, re.I) and re.search(r"\d", line):
            _record(payload, "cash_advance_fee", line, line)
        if re.search(r"\blate\s+payment\s+(?:fee|charge)\b", line, re.I) and re.search(r"\d", line):
            _record(payload, "late_payment_fee", line, line)

        # Reward point value in INR (e.g., "1 Reward Point = ₹0.25", "1 EDGE Mile = ₹1")
        rp_val = re.search(
            r"\b1\s+(?:reward\s+point|rp|edge\s+reward\s+point|edge\s+mile|cash\s?point|cv\s+point)\s*(?:=|equals|worth|is)\s*"
            r"(?:up\s*to\s*)?(?:₹|INR|Rs\.?|Re\.?)\s*(\d+(?:\.\d{1,3})?)",
            line,
            re.I,
        )
        if rp_val:
            val = float(rp_val.group(1))
            if 0 < val <= 100:
                _record(payload, "reward_point_value_inr", val, line)

        # Eligibility extraction (monthly income, annual income/ITR, age bounds, structured bands)
        for elig in _extract_eligibility_from_line(line):
            for emp in elig["emp_types"]:
                seen_emp_types.setdefault(emp, line)
                if _merge_eligibility_rule(elig_rules, emp, elig, line):
                    elig_rules_added = True
                ev_er = payload.setdefault("evidence", {}).setdefault("eligibility_rules", [])
                if line not in ev_er:
                    ev_er.append(line)
            if elig["minimum_monthly_salary"] is not None:
                _record(payload, "minimum_monthly_salary", elig["minimum_monthly_salary"], line)
            if elig["minimum_annual_income"] is not None:
                _record(payload, "minimum_annual_income", elig["minimum_annual_income"], line)
            lo, hi = elig["minimum_age"], elig["maximum_age"]
            if lo is not None:
                cur_max = payload.get("maximum_age")
                if cur_max is None or lo < cur_max:
                    _record(payload, "minimum_age", lo, line)
            if hi is not None:
                cur_min = payload.get("minimum_age")
                if cur_min is None or cur_min < hi:
                    _record(payload, "maximum_age", hi, line)

        # Domestic & international airport lounges, unlimited lounges, and lounge spend triggers
        lounge_req = _extract_lounge_spend_trigger(line, prev_line=prev_line)
        if lounge_req is not None:
            _record(payload, "lounge_spend_requirement", lounge_req, line)

        if "lounge" in low and not line.endswith("?"):
            if LOUNGE_UNLIMITED_RE.search(line):
                benefits_list = payload.setdefault("benefits", [])
                if not any(
                    isinstance(b, dict) and b.get("benefit_description") == line for b in benefits_list
                ):
                    benefits_list.append(
                        dict(
                            benefit_type="lounge",
                            benefit_description=line,
                            frequency="unlimited",
                            conditions=line,
                        )
                    )
                ev_b = payload.setdefault("evidence", {}).setdefault("benefits", [])
                if line not in ev_b:
                    ev_b.append(line)
                _add_cat("travel")
            else:
                comb_di = LOUNGE_COMBINED_DOM_INTL_RE.search(line)
                comb_id = LOUNGE_COMBINED_INTL_DOM_RE.search(line) if not comb_di else None
                if comb_di and not _is_guest_or_directory_lounge_match(line, comb_di.start(), comb_di.end()):
                    mult = _lounge_period_multiplier(line[max(0, comb_di.start() - 25) : comb_di.end()], line[comb_di.end() :])
                    dom_val = int(comb_di.group(1)) * mult
                    intl_val = int(comb_di.group(2)) * mult
                    if 1 <= dom_val <= 100:
                        _record(payload, "domestic_lounge_visits", dom_val, line)
                        _add_cat("travel")
                    if 1 <= intl_val <= 100:
                        _record(payload, "international_lounge_visits", intl_val, line)
                        _add_cat("travel")
                elif comb_id and not _is_guest_or_directory_lounge_match(line, comb_id.start(), comb_id.end()):
                    mult = _lounge_period_multiplier(line[max(0, comb_id.start() - 25) : comb_id.end()], line[comb_id.end() :])
                    intl_val = int(comb_id.group(1)) * mult
                    dom_val = int(comb_id.group(2)) * mult
                    if 1 <= dom_val <= 100:
                        _record(payload, "domestic_lounge_visits", dom_val, line)
                        _add_cat("travel")
                    if 1 <= intl_val <= 100:
                        _record(payload, "international_lounge_visits", intl_val, line)
                        _add_cat("travel")
                else:
                    dom = LOUNGE_DOMESTIC_RE.search(line)
                    if dom and not _is_guest_or_directory_lounge_match(line, dom.start(), dom.end()):
                        mult = _lounge_period_multiplier(line[max(0, dom.start() - 25) : dom.end()], line[dom.end() :])
                        dom_val = int(dom.group(1)) * mult
                        if 1 <= dom_val <= 100:
                            _record(payload, "domestic_lounge_visits", dom_val, line)
                            _add_cat("travel")
                    intl = LOUNGE_INTERNATIONAL_RE.search(line)
                    if intl and not _is_guest_or_directory_lounge_match(line, intl.start(), intl.end()):
                        mult = _lounge_period_multiplier(line[max(0, intl.start() - 25) : intl.end()], line[intl.end() :])
                        intl_val = int(intl.group(1)) * mult
                        if 1 <= intl_val <= 100:
                            _record(payload, "international_lounge_visits", intl_val, line)
                            _add_cat("travel")

        # Welcome / joining benefits
        if (
            re.search(r"\b(?:welcome|joining|activation)\s+(?:benefit|bonus|gift|offer|voucher|points?)\b", line, re.I)
            and re.search(r"\d|voucher|membership|points|complimentary", line, re.I)
            and not line.endswith("?")
            and line not in welcome
        ):
            welcome.append(line)

        # Milestone benefits
        if (
            re.search(r"\b(?:milestone|annual\s+spend|spend[- ]based)\s+(?:benefit|bonus|reward|voucher|gift|offer)\b", line, re.I)
            and re.search(r"\d", line)
            and not line.endswith("?")
            and line not in milestones
        ):
            milestones.append(line)

        # Reward exclusions
        is_exclusion_line = bool(
            re.search(
                r"\b(?:exclud(?:ed|ing|es)|not eligible|no (?:reward points?|cashback)|will not earn)\b",
                line,
                re.I,
            )
        )
        if is_exclusion_line:
            for topic in EXCLUSION_TOPICS:
                if re.search(r"\b" + re.escape(topic) + r"\b", low) and topic not in exclusions:
                    exclusions.append(topic)
        elif not line.endswith("?") and len(line) <= 250:
            for cat_name, pat in LINE_CATEGORY_PATTERNS:
                if re.search(pat, line, re.I):
                    _add_cat(cat_name)

        prev_line = line

    # Populate scalar employment_type only when unambiguous (single band) and currently None
    if payload.get("employment_type") is None and len(seen_emp_types) == 1:
        emp_only, emp_line = next(iter(seen_emp_types.items()))
        _record(payload, "employment_type", emp_only, emp_line)

    # Enrich card_category from verified rewards & benefits
    for reward in payload.get("rewards") or []:
        if not isinstance(reward, dict):
            continue
        if (reward.get("reward_type") or "").lower() == "cashback":
            _add_cat("cashback")
        rtext = f"{reward.get('spend_category') or ''} {reward.get('evidence') or ''}"
        for cat_name in ("travel", "dining", "shopping", "fuel", "entertainment", "upi", "lifestyle"):
            pat = dict(CATEGORY_KEYWORDS)[cat_name]
            if re.search(pat, rtext, re.I):
                _add_cat(cat_name)

    for benefit in payload.get("benefits") or []:
        if not isinstance(benefit, dict):
            continue
        btype = (benefit.get("benefit_type") or "").lower()
        bdesc = benefit.get("benefit_description") or ""
        if btype == "lounge":
            _add_cat("travel")
        elif btype in ("dining", "shopping", "entertainment", "lifestyle"):
            _add_cat(btype)
        elif btype == "fuel" and not (
            "fuel surcharge" in bdesc.lower()
            and not re.search(r"\b(?:hpcl|iocl|bpcl|indian\s?oil|bharat\s+petroleum|free\s+fuel)\b", bdesc, re.I)
        ):
            _add_cat("fuel")
        for cat_name in ("travel", "dining", "shopping", "entertainment", "lifestyle"):
            pat = dict(CATEGORY_KEYWORDS)[cat_name]
            if re.search(pat, bdesc, re.I):
                _add_cat(cat_name)

    # Explicit Lifetime Free & Zero Fee detection (strictly evidence-first, never overwrites non-zero fees)
    has_fee_options = bool(payload.get("fee_options"))
    has_nonzero_payload_fee = (
        payload.get("joining_fee") not in (None, 0, 0.0)
        or payload.get("annual_fee") not in (None, 0, 0.0)
    )
    if not has_fee_options:
        has_any_nonzero_line_fee = _has_nonzero_fee_mention(lines)
        has_waiver_spend = payload.get("annual_fee_waiver_spend") is not None
        has_nonzero_joining = payload.get("joining_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(lines, "joining")
        has_nonzero_annual = payload.get("annual_fee") not in (None, 0, 0.0) or _has_nonzero_specific_fee(lines, "(?:annual|renewal)")

        for raw in lines:
            line = " ".join(raw.split()).strip(" *")
            if not line or len(line) > 350 or line.endswith("?"):
                continue
            if re.search(r"\badd[- ]?on\b", line, re.I):
                continue
            if re.search(r"/\s*(?:nil|zero|free|₹|INR|Rs\.?|[0-9])", line, re.I):
                continue
            if LTF_DISQUALIFIER_RE.search(line):
                continue

            if (
                not has_nonzero_payload_fee
                and not has_any_nonzero_line_fee
                and not has_waiver_spend
                and LIFETIME_FREE_RE.search(line)
            ):
                if payload.get("joining_fee") is None:
                    _record(payload, "joining_fee", 0.0, line)
                if payload.get("annual_fee") is None:
                    _record(payload, "annual_fee", 0.0, line)
                break

            if not has_nonzero_joining and payload.get("joining_fee") is None and ZERO_JOINING_ONLY_RE.search(line):
                _record(payload, "joining_fee", 0.0, line)
            if (
                not has_nonzero_annual
                and not has_waiver_spend
                and payload.get("annual_fee") is None
                and ZERO_ANNUAL_ONLY_RE.search(line)
            ):
                _record(payload, "annual_fee", 0.0, line)

    if elig_rules and (elig_rules_added or payload.get("eligibility_rules")):
        payload["eligibility_rules"] = elig_rules
    if networks:
        payload["card_network"] = networks
    if categories:
        payload["card_category"] = categories
    if welcome:
        payload["welcome_benefits"] = welcome
    if milestones:
        payload["milestone_benefits"] = milestones
    if exclusions:
        payload["reward_exclusions"] = sorted(exclusions)
    return payload
