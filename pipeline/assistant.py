"""Deterministic, zero-hallucination Natural-Language Credit Card Assistant.

Parses Indian credit-card queries into structured intent and ranks cards strictly
from verified catalog fields with explicit, evidence-backed match reasons.
"""

from __future__ import annotations

import re
from typing import Any

DISCLAIMER = (
    "Deterministic recommendations ranked strictly from verified official issuer "
    "disclosures in the catalog. Fields shown as null are undisclosed or unverified "
    "and are never assumed to be zero. Verify latest MITC terms with the issuer before applying."
)

SPEND_CATEGORIES = ("online", "upi", "dining", "travel", "fuel", "utilities", "forex")

# Canonical goals and trigger patterns (word-boundary safe)
GOAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "lifetime_free",
        re.compile(
            r"\b(?:lifetime[\s-]*free|ltf|zero[\s-]*(?:annual[\s-]*)?fee|"
            r"no[\s-]*(?:annual[\s-]*)?fee|0[\s-]*(?:annual[\s-]*)?fee|"
            r"free[\s-]+(?:credit[\s-]+)?card)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "rupay_upi",
        re.compile(r"\b(?:rupay|upi|scan\s*(?:&|and)\s*pay|qr\s*pay(?:ment)?)\b", re.IGNORECASE),
    ),
    (
        "zero_forex",
        re.compile(
            r"\b(?:zero[\s-]*forex|0%?[\s-]*forex|no[\s-]*forex|low[\s-]*forex|"
            r"forex(?:\s*markup)?|foreign\s*currency|international\s*spend|overseas|abroad)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "travel_lounge",
        re.compile(
            r"\b(?:lounge(?:s)?|airport\s*lounge|priority\s*pass|travel|flight(?:s)?|"
            r"airline(?:s)?|hotel(?:s)?|air\s*miles|miles|indigo|air\s*india|marriott)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cashback",
        re.compile(r"\b(?:cash[\s-]*back)\b", re.IGNORECASE),
    ),
    (
        "fuel",
        re.compile(
            r"\b(?:fuel|petrol|diesel|hpcl|bpcl|iocl|indian\s*oil|bharat\s*petroleum)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "dining",
        re.compile(
            r"\b(?:dining|restaurant(?:s)?|food(?:\s*delivery)?|swiggy|zomato|eazy\s*diner|dineout)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "shopping",
        re.compile(
            r"\b(?:shopping|online|e-?commerce|amazon|flipkart|myntra|nykaa|"
            r"grocer(?:y|ies)|tata\s*neu|bigbasket|blinkit)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "business",
        re.compile(
            r"\b(?:business|corporate|commercial|gst|msme|sme|vendor\s*pay(?:ment)?|"
            r"advance\s*tax|tax\s*pay(?:ment)?)\b",
            re.IGNORECASE,
        ),
    ),
)

STRICT_ZERO_FOREX_RE = re.compile(
    r"\b(?:zero[\s-]*forex|0%?[\s-]*forex|no[\s-]*forex)\b",
    re.IGNORECASE,
)

# Canonical merchants from specification
MERCHANT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Swiggy", re.compile(r"\b(?:swiggy|instamart)\b", re.IGNORECASE)),
    ("Zomato", re.compile(r"\bzomato\b", re.IGNORECASE)),
    ("Amazon", re.compile(r"\bamazon(?:\s*pay)?\b", re.IGNORECASE)),
    ("Flipkart", re.compile(r"\bflipkart\b", re.IGNORECASE)),
    ("IndiGo", re.compile(r"\b(?:indigo|6e)\b", re.IGNORECASE)),
    ("Marriott", re.compile(r"\b(?:marriott|bonvoy)\b", re.IGNORECASE)),
    ("Air India", re.compile(r"\b(?:air\s*india|maharaja\s*club)\b", re.IGNORECASE)),
    ("BookMyShow", re.compile(r"\b(?:book\s*my\s*show|bms)\b", re.IGNORECASE)),
    ("PVR", re.compile(r"\b(?:pvr|inox)\b", re.IGNORECASE)),
    ("EazyDiner", re.compile(r"\beazy\s*diner\b", re.IGNORECASE)),
    ("Airtel", re.compile(r"\bairtel\b", re.IGNORECASE)),
    ("Tata Neu", re.compile(r"\btata\s*neu\b", re.IGNORECASE)),
)

# Canonical catalog issuer names and aliases
ISSUER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("HDFC Bank", re.compile(r"\bhdfc(?:\s*bank)?\b", re.IGNORECASE)),
    ("SBI Card", re.compile(r"\b(?:sbi(?:\s*card)?|state\s*bank(?:\s*of\s*india)?)\b", re.IGNORECASE)),
    ("Axis Bank", re.compile(r"\baxis(?:\s*bank)?\b", re.IGNORECASE)),
    ("ICICI Bank", re.compile(r"\bicici(?:\s*bank)?\b", re.IGNORECASE)),
    ("IDFC FIRST Bank", re.compile(r"\bidfc(?:\s*first)?(?:\s*bank)?\b", re.IGNORECASE)),
    ("Kotak Mahindra Bank", re.compile(r"\bkotak(?:\s*mahindra)?(?:\s*bank)?\b", re.IGNORECASE)),
    ("IndusInd Bank", re.compile(r"\bindusind(?:\s*bank)?\b", re.IGNORECASE)),
    (
        "AU Small Finance Bank",
        re.compile(r"\bau\s+(?:small\s+finance(?:\s+bank)?|bank|credit\s+card)\b", re.IGNORECASE),
    ),
    ("HSBC", re.compile(r"\bhsbc(?:\s*bank)?\b", re.IGNORECASE)),
    ("American Express", re.compile(r"\b(?:amex|american\s*express)\b", re.IGNORECASE)),
    ("Yes Bank", re.compile(r"\byes\s*bank\b", re.IGNORECASE)),
    ("Federal Bank", re.compile(r"\bfederal\s*bank\b", re.IGNORECASE)),
    ("RBL Bank", re.compile(r"\brbl(?:\s*bank)?\b", re.IGNORECASE)),
    ("Standard Chartered", re.compile(r"\bstandard\s*chartered\b", re.IGNORECASE)),
    ("OneCard", re.compile(r"\bone\s*card\b", re.IGNORECASE)),
)

NO_LOUNGE_SPEND_TRIGGER_RE = re.compile(
    r"\b(?:"
    r"(?:no|without|zero)\s+(?:minimum\s+|quarterly\s+|monthly\s+)?(?:lounge\s+)?spend(?:\s*(?:criteria|criterion|requirement|trigger|condition|threshold))?|"
    r"spend[\s-]*free\s+lounge|"
    r"unconditional\s+(?:airport\s+)?lounge"
    r")\b",
    re.IGNORECASE,
)

# Detects explicit spend criteria tied to lounge access inside card benefit text
CARD_LOUNGE_SPEND_TRIGGER_RE = re.compile(
    r"(?:"
    r"lounge.{0,90}(?:spend\s*(?:criteria|criterion|requirement|condition|threshold|of\s*(?:₹|rs\.?|inr))|"
    r"subject\s+to\s+(?:minimum\s+)?spends?|"
    r"upon\s+reaching\s+(?:eligible\s+|minimum\s+)?spends?|"
    r"based\s+on\s+(?:a\s+)?(?:minimum\s+)?spends?|"
    r"minimum\s+(?:quarterly|monthly|calendar)?\s*spend)|"
    r"spend\s+(?:of\s+)?(?:₹|rs\.?|inr)\s*[\d,]+.{0,90}lounge"
    r")",
    re.IGNORECASE,
)

# Compare query detection
COMPARE_VS_RE = re.compile(r"\s+(?:vs\.?|versus|v/s)\s+", re.IGNORECASE)
COMPARE_PREFIX_RE = re.compile(
    r"^\s*(?:please\s+)?(?:compare|comparison\s+of|diff(?:erence)?\s+between|"
    r"which\s+is\s+better(?:\s+between)?|head[\s-]*to[\s-]*head)\b[:\s-]*",
    re.IGNORECASE,
)
COMPARE_BETWEEN_RE = re.compile(r"\s+(?:and|or|&)\s+", re.IGNORECASE)

# Money pattern fragment: optional currency prefix + digits/commas/decimals + optional Indian suffix
_AMOUNT_PATTERN = r"(?:(?:₹|rs\.?|inr)\s*)?(\d+(?:,\d+)*(?:\.\d+)?)\s*(k|thousand|lpa|lacs?|lakhs?|l|cr|crores?)?\b"

# Max fee patterns
MAX_FEE_RE_LIST = (
    re.compile(
        r"(?:under|below|less\s+than|up\s*to|upto|max(?:imum)?|within|<=?)\s+"
        + _AMOUNT_PATTERN
        + r"\s*(?:annual|joining|renewal|yearly|card)?\s*(?:fee|fees|charges?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:annual|joining|renewal)?\s*(?:fee|fees)\s*(?:under|below|less\s+than|up\s*to|upto|max(?:imum)?|within|<=?|of\s+max)\s*"
        + _AMOUNT_PATTERN,
        re.IGNORECASE,
    ),
    re.compile(
        r"\bmax[\s_-]*fee\s*(?:=|:|of)?\s*" + _AMOUNT_PATTERN,
        re.IGNORECASE,
    ),
)

# Income patterns (order matters: explicit LPA/annual first, then explicit monthly, then general)
INCOME_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # e.g. "18 LPA", "12.5 lpa salary", "15 LPA income"
    (
        "lpa",
        re.compile(
            r"(?:(?:₹|rs\.?|inr)\s*)?(\d+(?:,\d+)*(?:\.\d+)?)\s*lpa\b"
            r"(?:\s*(?:salary|income|package|ctc|salaried|self[\s-]*employed))?",
            re.IGNORECASE,
        ),
    ),
    # e.g. "15L annual income", "18 lakh per annum salary", "12L yearly income", "20L ITR"
    (
        "annual",
        re.compile(
            _AMOUNT_PATTERN
            + r"\s*(?:per\s*annum|p\.?\s*a\.?|annual(?:ly)?|yearly|/\s*(?:yr|year))\s+"
            + r"(?:salary|income|package|ctc|itr|earning(?:s)?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "annual",
        re.compile(
            _AMOUNT_PATTERN
            + r"\s*(?:salary|income|package|ctc|itr|earning(?:s)?)\s+"
            + r"(?:per\s*annum|p\.?\s*a\.?|annual(?:ly)?|yearly|/\s*(?:yr|year))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "annual",
        re.compile(
            r"\b(?:annual\s*(?:income|salary)|yearly\s*(?:income|salary)|itr|ctc|package)\s*(?:of|is|:)?\s*"
            + _AMOUNT_PATTERN,
            re.IGNORECASE,
        ),
    ),
    # e.g. "15 lakhs per annum", "12L p.a."
    (
        "annual",
        re.compile(
            r"(?:(?:₹|rs\.?|inr)\s*)?(\d+(?:,\d+)*(?:\.\d+)?)\s*(lacs?|lakhs?|l|cr|crores?)\s*(?:per\s*annum|p\.?\s*a\.?)\b",
            re.IGNORECASE,
        ),
    ),
    # e.g. "1.5L monthly salary", "80k/mo income", "50,000 per month salary"
    (
        "monthly",
        re.compile(
            _AMOUNT_PATTERN
            + r"\s*(?:monthly|per\s*month|p\.?\s*m\.?|/\s*(?:mo|month))\s*"
            + r"(?:salary|income|pay|earning(?:s)?|take[\s-]*home|in[\s-]*hand)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "monthly",
        re.compile(
            r"\b(?:monthly\s*(?:salary|income)|salary|income|earning(?:s)?)\s*(?:of|is|:)?\s*"
            + _AMOUNT_PATTERN
            + r"\s*(?:monthly|per\s*month|p\.?\s*m\.?|/\s*(?:mo|month))",
            re.IGNORECASE,
        ),
    ),
    # e.g. "salary 1.5L", "salary of 80k", "income 60,000", "earning 1.2L"
    (
        "infer",
        re.compile(
            r"\b(?:salary|income|earning(?:s)?)\s*(?:of|is|:)?\s*" + _AMOUNT_PATTERN,
            re.IGNORECASE,
        ),
    ),
    # e.g. "1.5L salary", "80k income"
    (
        "infer",
        re.compile(
            _AMOUNT_PATTERN + r"\s*(?:salary|income)\b",
            re.IGNORECASE,
        ),
    ),
)

# Employment type patterns
SELF_EMPLOYED_RE = re.compile(
    r"\b(?:self[\s-]*employed|business\s*owner|freelancer?|entrepreneur|proprietor|itr|doctor|ca\b|chartered\s*accountant)\b",
    re.IGNORECASE,
)
SALARIED_RE = re.compile(r"\b(?:salaried|salary|payslip|pay\s*slip)\b", re.IGNORECASE)

# Spend category hints
SPEND_CATEGORY_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("upi", ("upi", "rupay", "scan & pay", "scan and pay", "qr")),
    ("dining", ("dining", "food", "restaurant", "swiggy", "zomato", "eazydiner", "dineout")),
    ("travel", ("travel", "flight", "flights", "airline", "hotel", "hotels", "indigo", "air india", "marriott", "makemytrip")),
    ("fuel", ("fuel", "petrol", "diesel", "hpcl", "bpcl", "iocl", "indian oil")),
    ("utilities", ("utility", "utilities", "electricity", "bill", "bills", "broadband", "telecom", "airtel", "recharge")),
    ("forex", ("forex", "international", "foreign", "overseas", "abroad")),
    ("online", ("online", "shopping", "amazon", "flipkart", "e-commerce", "ecommerce", "myntra", "tata neu", "grocery", "groceries")),
)

SPEND_AMOUNT_RE = re.compile(
    r"(?P<currency>₹|rs\.?|inr)?\s*(?P<num>\d+(?:,\d+)*(?:\.\d+)?)\s*"
    r"(?P<suffix>k|thousand|lacs?|lakhs?|l|cr|crores?)?\s*"
    r"(?P<period>/\s*(?:mo|month|yr|year)|per\s*(?:month|year|annum)|monthly|annual(?:ly)?|yearly)?\b",
    re.IGNORECASE,
)

SPEND_CONTEXT_RE = re.compile(
    r"\b(?:spend(?:s|ing)?|spends?|expense(?:s)?|monthly|/\s*mo|/\s*month|per\s*month|upi|rupay|"
    r"dining|food|swiggy|zomato|travel|flight|hotel|fuel|petrol|diesel|online|shopping|amazon|"
    r"flipkart|utility|utilities|bills?|forex|international|overseas)\b",
    re.IGNORECASE,
)

# Reward calculation helpers (aligned with api/server.py, zero-hallucination)
POINTS_PER_INR_RE = re.compile(r"points\s+per\s+(?:inr|rs\.?|₹)\s*(\d+(?:\.\d+)?)", re.IGNORECASE)

CATEGORY_KEYWORDS = {
    "online": ("online", "e-commerce", "ecommerce", "amazon", "flipkart", "shopping", "paytm"),
    "upi": ("upi", "scan & pay", "scan and pay", "rupay"),
    "dining": ("dining", "food", "restaurant", "swiggy", "zomato", "grocery", "groceries"),
    "travel": ("travel", "flight", "airline", "hotel", "makemytrip", "uber", "railway", "commute"),
    "fuel": ("fuel", "petrol", "diesel", "hpcl", "bpcl", "iocl", "indian oil"),
    "utilities": ("utility", "utilities", "electricity", "telecom", "bill", "water", "gas", "broadband", "airtel"),
    "forex": ("forex", "international", "foreign", "overseas"),
}

EXCLUSION_ALIASES = {
    "fuel": ("fuel",),
    "utilities": ("utility", "utilities"),
    "forex": ("forex", "international"),
    "upi": ("upi",),
    "online": ("online",),
    "dining": ("dining",),
    "travel": ("travel",),
}

GOAL_TO_SPEND_CAT = {
    "rupay_upi": "upi",
    "dining": "dining",
    "shopping": "online",
    "travel_lounge": "travel",
    "fuel": "fuel",
    "zero_forex": "forex",
    "cashback": "online",
}

GOAL_TO_CARD_CAT = {
    "cashback": "cashback",
    "fuel": "fuel",
    "dining": "dining",
    "shopping": "shopping",
    "travel_lounge": "travel",
    "business": "business",
}

STOPWORDS = {
    "a", "an", "and", "any", "are", "best", "card", "cards", "compare", "credit", "for",
    "free", "good", "i", "in", "is", "me", "my", "need", "of", "on", "or", "please",
    "recommend", "show", "suggest", "the", "to", "top", "vs", "versus", "want", "which",
    "with", "without", "under", "below", "max", "fee", "annual", "monthly", "per", "mo",
}


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _parse_indian_amount(num_str: str, suffix: str | None) -> float:
    base = float(num_str.replace(",", ""))
    if not suffix:
        return base
    suf = suffix.strip().lower()
    if suf in ("k", "thousand"):
        return base * 1_000.0
    if suf in ("l", "lac", "lacs", "lakh", "lakhs", "lpa"):
        return base * 100_000.0
    if suf in ("cr", "crore", "crores"):
        return base * 10_000_000.0
    return base


def _overlaps(span: tuple[int, int], used_spans: list[tuple[int, int]]) -> bool:
    s, e = span
    return any(not (e <= us or s >= ue) for us, ue in used_spans)


def _format_inr(value: float | int) -> str:
    val = float(value)
    if val.is_integer():
        return f"₹{int(val):,}"
    return f"₹{val:,.2f}"


def _extract_compare_targets(query: str) -> tuple[bool, list[str]]:
    q = query.strip()
    if not q:
        return False, []
    has_vs = bool(COMPARE_VS_RE.search(q))
    has_prefix = bool(COMPARE_PREFIX_RE.search(q))
    if not has_vs and not has_prefix:
        return False, []

    cleaned = COMPARE_PREFIX_RE.sub("", q).strip()
    cleaned = re.sub(r"[?!.]+$", "", cleaned).strip()
    if has_vs:
        parts = COMPARE_VS_RE.split(cleaned)
    else:
        parts = COMPARE_BETWEEN_RE.split(cleaned)

    targets = []
    for part in parts:
        t = re.sub(r"\b(?:credit\s+)?cards?\b", "", part, flags=re.IGNORECASE).strip(" ,:-")
        if t:
            targets.append(t)

    if len(targets) >= 2:
        return True, targets
    return False, []


def _extract_income(query: str, used_spans: list[tuple[int, int]]) -> float | None:
    for mode, pattern in INCOME_PATTERNS:
        match = pattern.search(query)
        if not match:
            continue
        span = match.span()
        if _overlaps(span, used_spans):
            continue
        num_str = match.group(1)
        suffix = match.group(2) if match.lastindex and match.lastindex >= 2 else None
        if mode == "lpa":
            annual_val = _parse_indian_amount(num_str, "lpa")
            used_spans.append(span)
            return round(annual_val / 12.0, 2)
        val = _parse_indian_amount(num_str, suffix)
        if mode == "annual":
            used_spans.append(span)
            return round(val / 12.0, 2)
        if mode == "monthly":
            used_spans.append(span)
            return round(val, 2)
        # mode == "infer": e.g. "12L salary" vs "1.5L salary" vs "80k salary"
        suf_l = (suffix or "").lower()
        if suf_l in ("l", "lac", "lacs", "lakh", "lakhs") and val >= 400_000.0:
            used_spans.append(span)
            return round(val / 12.0, 2)
        used_spans.append(span)
        return round(val, 2)
    return None


def _extract_max_fee(query: str, goals: list[str], used_spans: list[tuple[int, int]]) -> float | None:
    for pattern in MAX_FEE_RE_LIST:
        match = pattern.search(query)
        if not match:
            continue
        span = match.span()
        if _overlaps(span, used_spans):
            continue
        val = _parse_indian_amount(match.group(1), match.group(2))
        used_spans.append(span)
        return round(val, 2)
    if "lifetime_free" in goals:
        return 0.0
    return None


def _infer_category_from_window(text: str) -> str | None:
    lower = text.lower()
    best_pos = None
    best_cat = None
    for cat, hints in SPEND_CATEGORY_HINTS:
        for hint in hints:
            m = re.search(r"\b" + re.escape(hint) + r"\b", lower)
            if m and (best_pos is None or m.start() < best_pos):
                best_pos = m.start()
                best_cat = cat
    return best_cat


def _extract_monthly_spends(
    query: str,
    goals: list[str],
    merchants: list[str],
    used_spans: list[tuple[int, int]],
) -> dict[str, float]:
    spends: dict[str, float] = {}
    q_len = len(query)

    for match in SPEND_AMOUNT_RE.finditer(query):
        span = match.span()
        if _overlaps(span, used_spans):
            continue

        num_str = match.group("num")
        suffix = match.group("suffix")
        period = (match.group("period") or "").strip().lower()
        currency = match.group("currency")

        # Skip percentages like "5% cashback" or "0% forex"
        after_char = query[span[1] : span[1] + 2].lstrip()
        if after_char.startswith("%"):
            continue

        # Skip lounge counts or card model numbers like "6E", "8 lounge visits", "2 cards"
        after_immediate = query[span[1] : min(q_len, span[1] + 28)].lower()
        if re.match(r"^\s*(?:lounge|visit|card|year|yr|age|x\b|e\b|%|percent|point|mile)", after_immediate):
            continue

        amount = _parse_indian_amount(num_str, suffix)
        # Bare small integers without currency/suffix/period (e.g., "top 5", "18") are not spends
        if not currency and not suffix and not period and amount < 1000:
            continue

        # Require either explicit period/currency/suffix or spend context nearby
        after_window = query[span[1] : min(q_len, span[1] + 40)]
        before_window = query[max(0, span[0] - 32) : span[0]]
        if not period and not currency and not SPEND_CONTEXT_RE.search(before_window + " " + after_window):
            continue

        # Convert annual spend to monthly
        if period and any(tok in period for tok in ("yr", "year", "annual", "annum")):
            monthly_val = round(amount / 12.0, 2)
        else:
            monthly_val = round(amount, 2)

        # Look immediately after the amount first (e.g. "25k/mo UPI and Swiggy"), then before (e.g. "UPI spend of 25k")
        cat = _infer_category_from_window(after_window)
        if cat is None:
            cat = _infer_category_from_window(before_window)
        if cat is None:
            # Infer from query goals or merchants
            for goal in goals:
                if goal in GOAL_TO_SPEND_CAT:
                    cat = GOAL_TO_SPEND_CAT[goal]
                    break
        if cat is None and merchants:
            m_lower = merchants[0].lower()
            cat = _infer_category_from_window(m_lower)
        if cat is None:
            cat = "online"

        spends[cat] = round(spends.get(cat, 0.0) + monthly_val, 2)
        used_spans.append(span)

    return spends


def parse_nl_query(query: str) -> dict[str, Any]:
    """Deterministically parse an Indian natural-language credit card query into structured intent."""
    text = str(query or "").strip()
    used_spans: list[tuple[int, int]] = []

    compare_mode, compare_targets = _extract_compare_targets(text)

    goals: list[str] = []
    for goal_name, pattern in GOAL_PATTERNS:
        if pattern.search(text):
            goals.append(goal_name)

    merchants: list[str] = []
    for merchant_name, pattern in MERCHANT_PATTERNS:
        if pattern.search(text):
            merchants.append(merchant_name)

    issuers: list[str] = []
    for issuer_name, pattern in ISSUER_PATTERNS:
        if pattern.search(text):
            issuers.append(issuer_name)

    no_lounge_spend_trigger = bool(NO_LOUNGE_SPEND_TRIGGER_RE.search(text))
    if no_lounge_spend_trigger and "travel_lounge" not in goals:
        goals.append("travel_lounge")

    employment_type: str | None = None
    if SELF_EMPLOYED_RE.search(text):
        employment_type = "self-employed"
    elif SALARIED_RE.search(text):
        employment_type = "salaried"

    max_fee = _extract_max_fee(text, goals, used_spans)
    monthly_income = _extract_income(text, used_spans)
    monthly_spends = _extract_monthly_spends(text, goals, merchants, used_spans)

    return {
        "raw_query": text,
        "goals": goals,
        "max_fee": max_fee,
        "monthly_spends": monthly_spends,
        "monthly_income": monthly_income,
        "employment_type": employment_type,
        "merchants": merchants,
        "issuers": issuers,
        "no_lounge_spend_trigger": no_lounge_spend_trigger,
        "compare_mode": compare_mode,
        "compare_targets": compare_targets,
    }


def _supports_upi(card: dict[str, Any]) -> bool:
    if card.get("upi_enabled") is True:
        return True
    nets = [str(n).lower() for n in _as_list(card.get("card_network"))]
    return any("rupay" in n for n in nets)


def _has_lounge_spend_trigger(card: dict[str, Any]) -> bool:
    if card.get("lounge_spend_requirement"):
        return True
    for benefit in card.get("benefits") or []:
        desc = str(benefit.get("benefit_description") or "") if isinstance(benefit, dict) else str(benefit)
        cond = str(benefit.get("conditions") or "") if isinstance(benefit, dict) else ""
        if CARD_LOUNGE_SPEND_TRIGGER_RE.search(desc) or CARD_LOUNGE_SPEND_TRIGGER_RE.search(cond):
            return True
    for note in card.get("reward_notes") or []:
        if CARD_LOUNGE_SPEND_TRIGGER_RE.search(str(note)):
            return True
    return False


def _check_eligibility(
    card: dict[str, Any],
    monthly_income: float | None = None,
    employment_type: str | None = None,
) -> dict[str, Any]:
    """Evaluate card eligibility strictly from verified rules without guessing unknown fields."""
    if monthly_income is None and employment_type is None:
        return {"status": "unknown", "reasons": [], "matched_min_salary": None, "matched_min_annual": None}

    norm_emp = (
        str(employment_type).strip().lower().replace(" ", "-")
        if employment_type is not None
        else None
    )

    rules = list(card.get("eligibility_rules") or [])
    if not rules:
        top_rule = {
            "employment_type": card.get("employment_type"),
            "minimum_monthly_salary": card.get("minimum_monthly_salary"),
            "minimum_annual_income": card.get("minimum_annual_income"),
        }
        if any(v is not None for v in top_rule.values()):
            rules = [top_rule]

    if not rules:
        return {"status": "unknown", "reasons": [], "matched_min_salary": None, "matched_min_annual": None}

    annual_income = monthly_income * 12.0 if monthly_income is not None else None
    applicable = rules
    if norm_emp is not None:
        matching = [
            r
            for r in rules
            if r.get("employment_type") is None
            or str(r.get("employment_type")).strip().lower().replace(" ", "-") == norm_emp
        ]
        if not matching:
            return {
                "status": "ineligible",
                "reasons": [f"employment_type {norm_emp} not eligible"],
                "matched_min_salary": None,
                "matched_min_annual": None,
            }
        applicable = matching

    failures = []
    any_checked = False
    for rule in applicable:
        reasons = []
        checked = False
        min_sal = rule.get("minimum_monthly_salary")
        min_ann = rule.get("minimum_annual_income")
        if monthly_income is not None:
            if min_sal is not None:
                checked = True
                if monthly_income < float(min_sal):
                    reasons.append(f"monthly_income < {float(min_sal)}")
            elif min_ann is not None:
                checked = True
                if annual_income < float(min_ann):
                    reasons.append(f"annual_income < {float(min_ann)}")
        if checked:
            any_checked = True
        if not reasons:
            return {
                "status": "eligible" if checked else "unknown",
                "reasons": [],
                "matched_min_salary": float(min_sal) if min_sal is not None else None,
                "matched_min_annual": float(min_ann) if min_ann is not None else None,
            }
        failures.append(reasons)

    if not any_checked:
        return {"status": "unknown", "reasons": [], "matched_min_salary": None, "matched_min_annual": None}
    return {
        "status": "ineligible",
        "reasons": failures[0],
        "matched_min_salary": None,
        "matched_min_annual": None,
    }


def _card_text_corpus(card: dict[str, Any]) -> list[tuple[str, str]]:
    """Return list of (source_label, text) pairs from verified card fields."""
    entries: list[tuple[str, str]] = []
    if card.get("card_name"):
        entries.append(("card_name", str(card["card_name"])))
    for offer in card.get("merchant_offers") or []:
        if isinstance(offer, dict) and offer.get("description"):
            entries.append(("merchant_offer", str(offer["description"])))
        elif isinstance(offer, str):
            entries.append(("merchant_offer", offer))
    for reward in card.get("rewards") or []:
        if isinstance(reward, dict):
            ev = str(reward.get("evidence") or "")
            sc = str(reward.get("spend_category") or "")
            if ev or sc:
                entries.append(("reward", f"{sc}: {ev}".strip(": ")))
    for benefit in card.get("benefits") or []:
        if isinstance(benefit, dict) and benefit.get("benefit_description"):
            entries.append(("benefit", str(benefit["benefit_description"])))
        elif isinstance(benefit, str):
            entries.append(("benefit", benefit))
    for item in card.get("welcome_benefits") or []:
        entries.append(("welcome", str(item)))
    for item in card.get("milestone_benefits") or []:
        entries.append(("milestone", str(item)))
    for item in card.get("reward_notes") or []:
        entries.append(("reward_note", str(item)))
    return entries


def _find_merchant_match(card: dict[str, Any], merchant: str) -> tuple[bool, str | None]:
    """Return (matched, evidence_snippet) for a canonical merchant on a card."""
    pattern = next((p for name, p in MERCHANT_PATTERNS if name == merchant), None)
    if pattern is None:
        pattern = re.compile(r"\b" + re.escape(merchant) + r"\b", re.IGNORECASE)

    for source_label, text in _card_text_corpus(card):
        if pattern.search(text):
            snippet = " ".join(text.split())
            if len(snippet) > 110:
                snippet = snippet[:107].rstrip() + "..."
            if source_label == "card_name":
                return True, f"Co-branded {merchant} card ({card.get('card_name')})"
            return True, f"Verified {merchant} {source_label.replace('_', ' ')}: {snippet}"
    return False, None


def _verified_rule_effective_rate(rule: dict[str, Any], point_value_inr: Any) -> float:
    """Compute effective decimal reward rate strictly from verified fields (no guessed point value)."""
    rate = rule.get("reward_rate")
    if rate is None:
        return 0.0
    rate = float(rate)
    if rate <= 0:
        return 0.0
    rtype = (rule.get("reward_type") or "").lower()
    runit = (rule.get("reward_unit") or "").lower()
    if rtype == "cashback" or "percent" in runit:
        return rate / 100.0
    match = POINTS_PER_INR_RE.search(runit)
    if match and point_value_inr is not None:
        denom = float(match.group(1))
        if denom > 0:
            return (rate * float(point_value_inr)) / denom
    return 0.0


def _rule_is_general(rule: dict[str, Any]) -> bool:
    spend_cat = (rule.get("spend_category") or "").strip().lower()
    text = f"{spend_cat} {rule.get('evidence') or ''}".lower()
    if not spend_cat:
        return not any(kw in text for kws in CATEGORY_KEYWORDS.values() for kw in kws)
    general_markers = (
        "all spend",
        "all other",
        "all eligible",
        "all retail",
        "all transaction",
        "every other",
        "retail categories",
    )
    return any(marker in spend_cat for marker in general_markers)


def _estimate_verified_annual_rewards(
    card: dict[str, Any], monthly_spends: dict[str, float]
) -> tuple[float, dict[str, float]]:
    """Estimate annual INR rewards strictly from verified reward rules & point values."""
    if not monthly_spends:
        return 0.0, {}

    point_value = card.get("reward_point_value_inr")
    rewards = list(card.get("rewards") or [])
    supports_upi = _supports_upi(card)
    exclusions = {str(x).strip().lower() for x in (card.get("reward_exclusions") or [])}

    per_cat: dict[str, float] = {}
    total = 0.0
    for cat, monthly_amt in monthly_spends.items():
        if monthly_amt <= 0 or (cat == "upi" and not supports_upi):
            continue
        excluded = any(alias in exclusions for alias in EXCLUSION_ALIASES.get(cat, ()))
        keywords = CATEGORY_KEYWORDS.get(cat, ())
        best_annual = 0.0

        for rule in rewards:
            if not isinstance(rule, dict):
                continue
            eff = _verified_rule_effective_rate(rule, point_value)
            if eff <= 0:
                continue
            text = f"{rule.get('spend_category') or ''} {rule.get('evidence') or ''}".lower()
            specific = any(kw in text for kw in keywords)
            general = (not specific) and (not excluded) and _rule_is_general(rule)
            if not (specific or general):
                continue
            monthly_reward = monthly_amt * eff
            cap_raw = rule.get("monthly_cap") or rule.get("statement_cycle_cap")
            if cap_raw is not None:
                monthly_reward = min(monthly_reward, float(cap_raw))
            annual_reward = monthly_reward * 12.0
            if annual_reward > best_annual:
                best_annual = annual_reward

        if cat == "fuel" and card.get("fuel_surcharge_waiver_pct") is not None:
            waiver_m = monthly_amt * (float(card["fuel_surcharge_waiver_pct"]) / 100.0)
            cap = card.get("fuel_surcharge_waiver_cap")
            if cap is not None:
                waiver_m = min(waiver_m, float(cap))
            best_annual += waiver_m * 12.0

        if best_annual > 0:
            per_cat[cat] = round(best_annual, 2)
            total += best_annual

    return round(total, 2), per_cat


def _format_reward_highlight(card: dict[str, Any], target_category: str | None = None) -> str | None:
    """Return a concise verified reward highlight string from card['rewards']."""
    rewards = [r for r in (card.get("rewards") or []) if isinstance(r, dict) and r.get("reward_rate") is not None]
    if not rewards:
        return None
    keywords = CATEGORY_KEYWORDS.get(target_category, ()) if target_category else ()
    matched = []
    for r in rewards:
        text = f"{r.get('spend_category') or ''} {r.get('evidence') or ''}".lower()
        if keywords and any(kw in text for kw in keywords):
            matched.append(r)
    pool = matched if matched else rewards
    best = max(pool, key=lambda r: float(r.get("reward_rate") or 0.0))
    rate = float(best["reward_rate"])
    rate_str = f"{int(rate)}" if rate.is_integer() else f"{rate:g}"
    rtype = (best.get("reward_type") or "rewards").lower()
    runit = (best.get("reward_unit") or "").lower()
    cat = best.get("spend_category") or "eligible spends"
    if rtype == "cashback" or "percent" in runit:
        return f"Verified {rate_str}% cashback on {cat}"
    if runit:
        return f"Verified {rate_str} {best['reward_unit']} on {cat}"
    return f"Verified {rate_str} {rtype} on {cat}"


def _build_card_recommendation(
    card: dict[str, Any], score: float, reasons: list[str]
) -> dict[str, Any]:
    # Deduplicate reasons while preserving order
    unique_reasons: list[str] = []
    seen = set()
    for reason in reasons:
        if reason and reason not in seen:
            seen.add(reason)
            unique_reasons.append(reason)

    return {
        "card_id": card.get("card_id"),
        "issuer": card.get("issuer"),
        "card_name": card.get("card_name"),
        "match_reasons": unique_reasons,
        "score": round(float(score), 2),
        "joining_fee": card.get("joining_fee"),
        "annual_fee": card.get("annual_fee"),
        "forex_markup_pct": card.get("forex_markup_pct"),
        "domestic_lounge_visits": card.get("domestic_lounge_visits"),
        "upi_enabled": card.get("upi_enabled"),
        "official_url": card.get("official_url"),
    }


def _describe_verified_card_facts(card: dict[str, Any]) -> list[str]:
    """Summarize verified non-None key facts for comparison cards."""
    facts: list[str] = []
    jf = card.get("joining_fee")
    af = card.get("annual_fee")
    if jf is not None and af is not None:
        if float(jf) == 0.0 and float(af) == 0.0:
            facts.append("Lifetime free (verified ₹0 joining fee, ₹0 annual fee)")
        else:
            facts.append(f"Verified fees: {_format_inr(jf)} joining, {_format_inr(af)} annual")
    elif af is not None:
        facts.append(f"Verified annual fee: {_format_inr(af)}")
    elif jf is not None:
        facts.append(f"Verified joining fee: {_format_inr(jf)}")

    waiver = card.get("annual_fee_waiver_spend")
    if waiver is not None:
        facts.append(f"Verified annual fee waiver at {_format_inr(waiver)}/yr spend")

    fx = card.get("forex_markup_pct")
    if fx is not None:
        facts.append(f"Verified forex markup: {float(fx):g}%")

    dom = card.get("domestic_lounge_visits")
    intl = card.get("international_lounge_visits")
    if dom is not None and intl is not None:
        facts.append(f"Verified lounge access: {int(dom)} domestic, {int(intl)} international visits/yr")
    elif dom is not None:
        facts.append(f"Verified domestic lounge access: {int(dom)} visits/yr")
    elif intl is not None:
        facts.append(f"Verified international lounge access: {int(intl)} visits/yr")

    if _supports_upi(card):
        facts.append("Verified RuPay / UPI enabled")

    reward_hl = _format_reward_highlight(card)
    if reward_hl:
        facts.append(reward_hl)

    return facts


def _tokenize_name(text: str) -> list[str]:
    return [
        t
        for t in re.findall(r"[a-z0-9]+", text.lower())
        if t not in {"credit", "card", "cards", "bank", "the", "of"}
    ]


def _match_compare_target(target: str, cards: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, float]:
    target_lower = target.strip().lower()
    target_tokens = _tokenize_name(target)
    if not target_tokens:
        return None, 0.0

    best_card = None
    best_score = 0.0
    for card in cards:
        card_name = str(card.get("card_name") or "")
        issuer = str(card.get("issuer") or "")
        name_lower = card_name.lower()
        full_lower = f"{issuer} {card_name}".lower()
        card_tokens = set(_tokenize_name(full_lower))
        name_tokens = set(_tokenize_name(name_lower))

        overlap = sum(1 for tok in target_tokens if tok in card_tokens)
        if overlap == 0:
            continue

        score = 0.0
        if target_lower == name_lower or target_lower == full_lower:
            score += 100.0
        elif target_lower in name_lower:
            score += 75.0
        elif target_lower in full_lower:
            score += 60.0

        token_ratio = overlap / len(target_tokens)
        score += token_ratio * 50.0
        # Reward exact coverage of all query tokens
        if overlap == len(target_tokens):
            score += 25.0
        # Prefer concise/exact card names over longer variants (e.g. "Regalia Gold" > "Business Regalia First")
        extra_tokens = max(0, len(name_tokens - set(target_tokens)))
        score -= extra_tokens * 2.5
        score += float(card.get("completeness") or 0.0) * 5.0

        if score > best_score:
            best_score = score
            best_card = card

    if best_card is not None and best_score >= 30.0:
        return best_card, best_score
    return None, 0.0


def _answer_compare_query(
    query: str,
    parsed_intent: dict[str, Any],
    cards: list[dict[str, Any]],
    top: int,
) -> dict[str, Any]:
    matched_recs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    unmatched_targets: list[str] = []

    for target in parsed_intent["compare_targets"]:
        card, match_score = _match_compare_target(target, cards)
        if card is None:
            unmatched_targets.append(target)
            continue
        cid = str(card.get("card_id") or f"{card.get('issuer')}::{card.get('card_name')}")
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        reasons = [f"Matched comparison target '{target}'"] + _describe_verified_card_facts(card)
        matched_recs.append(_build_card_recommendation(card, match_score, reasons))

    matched_recs = matched_recs[:top]
    if matched_recs:
        parts = []
        for rec in matched_recs:
            bits = []
            if rec["annual_fee"] is not None:
                bits.append(f"{_format_inr(rec['annual_fee'])} annual fee")
            if rec["forex_markup_pct"] is not None:
                bits.append(f"{float(rec['forex_markup_pct']):g}% forex")
            if rec["domestic_lounge_visits"] is not None:
                bits.append(f"{int(rec['domestic_lounge_visits'])} domestic lounge visits")
            detail = f" ({', '.join(bits)})" if bits else ""
            parts.append(f"{rec['card_name']} ({rec['issuer']}){detail}")
        summary = "Comparison of verified catalog cards: " + " vs ".join(parts) + "."
        if unmatched_targets:
            summary += f" Could not find verified catalog match for: {', '.join(unmatched_targets)}."
    else:
        summary = (
            "Could not match the requested comparison cards ("
            + ", ".join(parsed_intent["compare_targets"])
            + ") in the verified catalog."
        )

    return {
        "query": query,
        "parsed_intent": parsed_intent,
        "summary": summary,
        "recommendations": matched_recs,
        "disclaimer": DISCLAIMER,
    }


def _score_single_card(
    card: dict[str, Any],
    intent: dict[str, Any],
    strict_zero_forex: bool,
    has_exact_zero_forex_pool: bool,
) -> tuple[float, list[str]] | None:
    """Return (score, match_reasons) or None if the card fails hard verified constraints."""
    goals = intent["goals"]
    max_fee = intent["max_fee"]
    monthly_spends = intent["monthly_spends"]
    monthly_income = intent["monthly_income"]
    employment_type = intent["employment_type"]
    merchants = intent["merchants"]
    issuers = intent["issuers"]
    no_lounge_spend_trigger = intent["no_lounge_spend_trigger"]

    # 1. Hard issuer filter
    if issuers:
        card_issuer = (card.get("issuer") or "").strip().lower()
        if not any(iss.lower() == card_issuer or iss.lower() in card_issuer for iss in issuers):
            return None

    # 2. Hard eligibility filter (never excludes "unknown", only verified "ineligible")
    elig = _check_eligibility(card, monthly_income=monthly_income, employment_type=employment_type)
    if elig["status"] == "ineligible":
        return None

    # 3. Hard fee / lifetime-free filter (never treat None as 0!)
    annual_fee = card.get("annual_fee")
    joining_fee = card.get("joining_fee")
    if max_fee is not None:
        if annual_fee is None or float(annual_fee) > max_fee:
            return None
        if "lifetime_free" in goals and joining_fee is not None and float(joining_fee) > 0.0:
            return None

    # 4. Hard RuPay / UPI filter
    supports_upi = _supports_upi(card)
    if "rupay_upi" in goals and not supports_upi:
        return None

    # 5. Hard zero-forex filter (never treat None as 0!)
    forex = card.get("forex_markup_pct")
    if "zero_forex" in goals:
        if forex is None:
            return None
        fx_val = float(forex)
        if strict_zero_forex and has_exact_zero_forex_pool:
            if fx_val > 0.0:
                return None
        elif fx_val > 2.0:
            return None

    # 6. Hard no-lounge-spend-trigger filter
    has_lounge_trigger = _has_lounge_spend_trigger(card)
    if no_lounge_spend_trigger and has_lounge_trigger:
        return None

    score = 0.0
    reasons: list[str] = []
    card_cats = {str(c).strip().lower() for c in _as_list(card.get("card_category"))}
    card_nets = [str(n) for n in _as_list(card.get("card_network"))]

    # Score fee / lifetime-free
    if "lifetime_free" in goals and annual_fee is not None and float(annual_fee) == 0.0:
        if joining_fee is not None and float(joining_fee) == 0.0:
            score += 30.0
            reasons.append("Lifetime free (verified ₹0 joining fee, ₹0 annual fee)")
        else:
            score += 24.0
            reasons.append("Verified ₹0 annual fee")
    elif max_fee is not None and annual_fee is not None:
        fee_val = float(annual_fee)
        # Lower verified fee within budget earns slightly more points
        headroom = (max_fee - fee_val) / max(max_fee, 1.0)
        score += 18.0 + headroom * 6.0
        reasons.append(f"Verified {_format_inr(fee_val)} annual fee (within {_format_inr(max_fee)} budget)")

    # Score RuPay / UPI
    if "rupay_upi" in goals and supports_upi:
        has_rupay = any("rupay" in n.lower() for n in card_nets)
        if card.get("upi_enabled") is True and has_rupay:
            score += 28.0
            reasons.append("Verified UPI-enabled RuPay credit card")
        elif card.get("upi_enabled") is True:
            score += 24.0
            reasons.append("Verified UPI-enabled credit card")
        else:
            score += 20.0
            reasons.append("Verified RuPay network card")

    # Score zero / low forex
    if "zero_forex" in goals and forex is not None:
        fx_val = float(forex)
        if fx_val == 0.0:
            score += 35.0
            reasons.append("Verified 0% forex markup")
        else:
            score += max(8.0, 25.0 - fx_val * 8.0)
            reasons.append(f"Verified low forex markup: {fx_val:g}%")

    # Score travel & lounge
    dom_lounge = card.get("domestic_lounge_visits")
    intl_lounge = card.get("international_lounge_visits")
    if "travel_lounge" in goals:
        lounge_matched = False
        if dom_lounge is not None and int(dom_lounge) > 0:
            score += 14.0 + min(int(dom_lounge), 24) * 0.75
            lounge_matched = True
            if no_lounge_spend_trigger:
                reasons.append(
                    f"Verified {int(dom_lounge)} domestic lounge visits/yr with no recorded lounge spend trigger"
                )
            else:
                reasons.append(f"Verified {int(dom_lounge)} domestic lounge visits/yr")
        if intl_lounge is not None and int(intl_lounge) > 0:
            score += 10.0 + min(int(intl_lounge), 16) * 0.75
            lounge_matched = True
            reasons.append(f"Verified {int(intl_lounge)} international lounge visits/yr")
        if "travel" in card_cats:
            score += 14.0
            if not lounge_matched:
                reasons.append("Verified travel category card")
        travel_hl = _format_reward_highlight(card, "travel")
        if travel_hl and any(
            kw in travel_hl.lower() for kw in ("travel", "flight", "airline", "hotel", "mile")
        ):
            score += 10.0
            reasons.append(travel_hl)
        if no_lounge_spend_trigger and not lounge_matched:
            # User explicitly asked for lounge without spend trigger; penalize unknown lounge visits
            score -= 10.0

    # Score fuel
    if "fuel" in goals:
        exclusions = {str(x).strip().lower() for x in (card.get("reward_exclusions") or [])}
        name_lower = (card.get("card_name") or "").lower()
        is_fuel_card = (
            "fuel" in card_cats
            or any(kw in name_lower for kw in ("fuel", "bpcl", "hpcl", "iocl", "indian oil", "indianoil", "octane"))
        )
        if is_fuel_card:
            score += 30.0
            reasons.append("Verified fuel category credit card")
        fuel_waiver = card.get("fuel_surcharge_waiver_pct")
        if fuel_waiver is not None and float(fuel_waiver) > 0:
            score += 8.0 + min(float(fuel_waiver), 5.0) * 3.0
            waiver_cap = card.get("fuel_surcharge_waiver_cap")
            if waiver_cap is not None:
                reasons.append(
                    f"Verified {float(fuel_waiver):g}% fuel surcharge waiver (up to {_format_inr(waiver_cap)}/mo)"
                )
            else:
                reasons.append(f"Verified {float(fuel_waiver):g}% fuel surcharge waiver")
        if "fuel" not in exclusions:
            fuel_hl = _format_reward_highlight(card, "fuel")
            if fuel_hl and any(kw in fuel_hl.lower() for kw in CATEGORY_KEYWORDS["fuel"]):
                score += 16.0
                reasons.append(fuel_hl)
        if not is_fuel_card and fuel_waiver is None:
            # Card has zero verified fuel attributes
            return None

    # Score other category goals (cashback, dining, shopping, business)
    for goal in ("cashback", "dining", "shopping", "business"):
        if goal not in goals:
            continue
        cat_name = GOAL_TO_CARD_CAT[goal]
        matched_goal = False
        if cat_name in card_cats:
            score += 18.0
            reasons.append(f"Verified {cat_name} category card")
            matched_goal = True
        spend_cat = GOAL_TO_SPEND_CAT.get(goal)
        if spend_cat:
            hl = _format_reward_highlight(card, spend_cat)
            if hl:
                hl_lower = hl.lower()
                if goal == "cashback" and "cashback" in hl_lower:
                    score += 16.0
                    reasons.append(hl)
                    matched_goal = True
                elif spend_cat in CATEGORY_KEYWORDS and any(kw in hl_lower for kw in CATEGORY_KEYWORDS[spend_cat]):
                    score += 14.0
                    reasons.append(hl)
                    matched_goal = True
        if goal == "business" and not matched_goal:
            if any(kw in (card.get("card_name") or "").lower() for kw in ("biz", "business", "corporate")):
                score += 16.0
                reasons.append("Verified business credit card")

    # Score merchants
    for merchant in merchants:
        found, snippet = _find_merchant_match(card, merchant)
        if found:
            score += 24.0
            if snippet:
                reasons.append(snippet)

    # Score verified eligibility match
    if elig["status"] == "eligible":
        score += 12.0
        if elig["matched_min_salary"] is not None:
            reasons.append(
                f"Eligible for {_format_inr(monthly_income)}/mo income "
                f"(verified min salary {_format_inr(elig['matched_min_salary'])}/mo)"
            )
        elif elig["matched_min_annual"] is not None:
            reasons.append(
                f"Eligible for {_format_inr(monthly_income * 12.0)}/yr income "
                f"(verified min annual income {_format_inr(elig['matched_min_annual'])}/yr)"
            )
        elif employment_type:
            reasons.append(f"Eligible for {employment_type} applicants")

    # Score estimated verified annual rewards from monthly_spends
    if monthly_spends:
        annual_rew, per_cat = _estimate_verified_annual_rewards(card, monthly_spends)
        if annual_rew > 0:
            score += min(30.0, annual_rew / 600.0)
            cat_bits = ", ".join(f"{cat}: {_format_inr(val)}/yr" for cat, val in per_cat.items())
            reasons.append(f"Estimated {_format_inr(annual_rew)}/yr verified rewards ({cat_bits})")
        total_annual_spend = sum(monthly_spends.values()) * 12.0
        waiver_spend = card.get("annual_fee_waiver_spend")
        if (
            annual_fee is not None
            and float(annual_fee) > 0
            and waiver_spend is not None
            and total_annual_spend >= float(waiver_spend)
        ):
            score += 8.0
            reasons.append(
                f"Annual fee ({_format_inr(annual_fee)}) waived at {_format_inr(waiver_spend)}/yr verified spend threshold"
            )

    # Fallback lexical scoring if query has no goals/merchants/spends/fee/issuer constraints
    has_structured_intent = bool(
        goals or merchants or monthly_spends or max_fee is not None or issuers or monthly_income is not None
    )
    if not has_structured_intent:
        q_tokens = [
            tok for tok in re.findall(r"[a-z0-9]+", intent["raw_query"].lower())
            if tok not in STOPWORDS and len(tok) >= 2
        ]
        if q_tokens:
            name_blob = f"{card.get('issuer') or ''} {card.get('card_name') or ''}".lower()
            corpus_blob = " ".join(text for _, text in _card_text_corpus(card)).lower()
            name_hits = sum(1 for tok in q_tokens if tok in name_blob)
            corpus_hits = sum(1 for tok in q_tokens if tok in corpus_blob)
            if name_hits == 0 and corpus_hits == 0:
                return None
            score += name_hits * 22.0 + corpus_hits * 8.0
            if name_hits > 0:
                reasons.append(f"Matches card identity '{card.get('card_name')}'")
            reasons.extend(_describe_verified_card_facts(card)[:3])
    else:
        # Ensure we didn't return an unrelated card with zero matching reasons
        if score <= 0.0:
            return None

    # Mild tie-breaker for verified completeness & verified issuer match
    if issuers:
        score += 10.0
        reasons.insert(0, f"Verified {card.get('issuer')} card")
    completeness = float(card.get("completeness") or 0.0)
    score += completeness * 4.0

    # Add a verified fee fact if not already mentioned and known
    if annual_fee is not None and not any("fee" in r.lower() for r in reasons):
        reasons.append(f"Verified annual fee: {_format_inr(annual_fee)}")

    return score, reasons


def answer_card_query(query: str, cards: list[dict[str, Any]], top: int = 5) -> dict[str, Any]:
    """Answer a natural-language Indian credit card query deterministically from verified catalog cards."""
    intent = parse_nl_query(query)
    top_n = max(1, int(top))
    card_list = list(cards or [])

    if intent["compare_mode"] and intent["compare_targets"]:
        return _answer_compare_query(query, intent, card_list, top_n)

    strict_zero_forex = bool(STRICT_ZERO_FOREX_RE.search(intent["raw_query"]))
    has_exact_zero_forex_pool = False
    if "zero_forex" in intent["goals"]:
        # Check if any eligible card (respecting issuer/fee/upi/eligibility) actually has 0.0 forex
        for card in card_list:
            fx = card.get("forex_markup_pct")
            if fx is None or float(fx) != 0.0:
                continue
            if intent["issuers"]:
                ci = (card.get("issuer") or "").lower()
                if not any(iss.lower() in ci for iss in intent["issuers"]):
                    continue
            if intent["max_fee"] is not None:
                af = card.get("annual_fee")
                if af is None or float(af) > intent["max_fee"]:
                    continue
            if "rupay_upi" in intent["goals"] and not _supports_upi(card):
                continue
            elig = _check_eligibility(
                card,
                monthly_income=intent["monthly_income"],
                employment_type=intent["employment_type"],
            )
            if elig["status"] == "ineligible":
                continue
            has_exact_zero_forex_pool = True
            break

    scored_cards: list[tuple[float, float, str, dict[str, Any]]] = []
    for card in card_list:
        res = _score_single_card(card, intent, strict_zero_forex, has_exact_zero_forex_pool)
        if res is None:
            continue
        score, reasons = res
        rec = _build_card_recommendation(card, score, reasons)
        comp = float(card.get("completeness") or 0.0)
        scored_cards.append((score, comp, str(card.get("card_name") or ""), rec))

    scored_cards.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    recommendations = [item[3] for item in scored_cards[:top_n]]

    if recommendations:
        top_rec = recommendations[0]
        criteria_bits: list[str] = []
        if intent["goals"]:
            criteria_bits.append("goals: " + ", ".join(intent["goals"]))
        if intent["max_fee"] is not None:
            criteria_bits.append(f"max annual fee {_format_inr(intent['max_fee'])}")
        if intent["merchants"]:
            criteria_bits.append("merchants: " + ", ".join(intent["merchants"]))
        if intent["monthly_income"] is not None:
            criteria_bits.append(f"income {_format_inr(intent['monthly_income'])}/mo")
        criteria_text = f" ({'; '.join(criteria_bits)})" if criteria_bits else ""
        top_reason = top_rec["match_reasons"][0] if top_rec["match_reasons"] else "highest verified match"
        summary = (
            f"Found {len(scored_cards)} verified card(s) matching your query{criteria_text}. "
            f"Top match: {top_rec['card_name']} by {top_rec['issuer']} — {top_reason}."
        )
    else:
        summary = (
            "No verified cards in the catalog matched all requested criteria without guessing "
            "undisclosed fields. Try relaxing the fee cap, issuer, or strict filters."
        )

    return {
        "query": query,
        "parsed_intent": intent,
        "summary": summary,
        "recommendations": recommendations,
        "disclaimer": DISCLAIMER,
    }
