"""Evidence-backed airline/hotel transfer partner and airport lounge directory builder.

Extracts strictly evidence-backed loyalty transfer partners (with explicit transfer
ratios only when stated on the exact source line — never fabricated) and builds a
structured airport lounge & spend-trigger directory from the normalized card catalog.

CLI usage:
  python -m pipeline.transfer_partners \\
      --input data/cards.json \\
      --output docs/data/transfers.json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from typing import Any


DEFAULT_INPUT_PATH = Path("data/cards.json")
DEFAULT_OUTPUT_PATH = Path("docs/data/transfers.json")


# ---------------------------------------------------------------------------
# Loyalty Transfer Partner Definitions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PartnerSpec:
    partner_id: str
    partner_name: str
    category: str  # "airline" | "hotel" | "loyalty"
    pattern: re.Pattern[str]
    case_sensitive_pattern: re.Pattern[str] | None = None
    exclude_pattern: re.Pattern[str] | None = None
    context_pattern: re.Pattern[str] | None = None
    require_transfer_context_for_context_pattern: bool = False


_TRANSFER_OR_RATIO_CONTEXT_RE = re.compile(
    r"\b(?:transfer|transfers|transferred|convert|conversion|converts|redeem|redemption|exchange|ratio|"
    r"points?|miles?|air\s*miles?|airmiles?|rp|rps|bonus|earn|earns|earning|accrue)\b|"
    r"\b\d+(?:\.\d+)?:\d+(?:\.\d+)?\b",
    re.I,
)

_EXPLICIT_TRANSFER_ACTION_RE = re.compile(
    r"\b(?:transfer|transfers|transferred|convert|conversion|converts|redeem|redemption|exchange|ratio)\b|"
    r"\b\d+(?:\.\d+)?(?::|\s+:\s+)\d+(?:\.\d+)?\b|"
    r"=",
    re.I,
)

_DISCONTINUED_RE = re.compile(
    r"\b(?:will\s+be\s+discontinued|is\s+discontinued|has\s+been\s+discontinued|"
    r"discontinued\s+effective|no\s+longer\s+(?:available|supported|eligible|applicable))\b",
    re.I,
)

_EXCLUSION_RE = re.compile(
    r"\b(?:will\s+not\s+(?:be\s+)?(?:earn(?:ed)?|accrued?|get|receive)|"
    r"do(?:es)?\s+not\s+(?:earn|accrue)|"
    r"not\s+eligible\s+(?:to\s+earn|for\s+earning)|"
    r"(?:are|is)\s+excluded\s+(?:from|in)|"
    r"excluded\s+from\s+(?:earning|accruing))\b",
    re.I,
)

_NON_REWARD_EVIDENCE_KEYS = frozenset(
    {
        "annual_fee",
        "joining_fee",
        "annual_fee_waiver_spend",
        "forex_markup_pct",
        "fuel_surcharge_waiver_pct",
        "fuel_surcharge_waiver_cap",
        "interest_rate_monthly_pct",
        "interest_rate_annual_pct",
        "cash_advance_fee",
        "addon_card_fee",
        "late_payment_fee",
        "overlimit_fee",
        "minimum_age",
        "maximum_age",
        "upi_enabled",
        "reward_exclusions",
        "domestic_lounge_visits",
        "international_lounge_visits",
        "lounge_spend_requirement",
    }
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")

_CARD_NAME_SUFFIX_RE = re.compile(
    r"^\s*(?:[a-z0-9&+.-]+\s+){0,4}(?:credit\s+cards?|cardholders?|cards?\b|bank\b)",
    re.I,
)

PARTNER_SPECS: tuple[PartnerSpec, ...] = (
    PartnerSpec(
        partner_id="air_india_maharaja_club",
        partner_name="Air India Maharaja Club",
        category="airline",
        pattern=re.compile(
            r"\b(?:air\s+india|maharaja\s+club|maharaja\s+points?|flying\s+returns)\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="singapore_airlines_krisflyer",
        partner_name="Singapore Airlines KrisFlyer",
        category="airline",
        pattern=re.compile(
            r"\b(?:kris\s*flyer|singapore\s+airlines?)\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="avios",
        partner_name="Avios (British Airways / Qatar Airways / Finnair)",
        category="airline",
        pattern=re.compile(
            r"\b(?:avios|british\s+airways(?:\s+(?:executive\s+)?club)?|"
            r"qatar\s+airways(?:\s+privilege\s+club)?|finnair(?:\s+plus)?)\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="accor_all",
        partner_name="Accor Live Limitless (ALL)",
        category="hotel",
        pattern=re.compile(
            r"\b(?:accor(?:\s+live\s+limitless)?|all\s*[-–—]\s*accor(?:\s+live\s+limitless)?)\b",
            re.I,
        ),
        case_sensitive_pattern=re.compile(
            r"\bALL\s+(?:Reward\s+)?[Pp]oints?\b|"
            r"\b(?:to|into)\s+ALL\b(?!\s+(?:card|customer|member|spend|transaction|"
            r"eligible|merchant|domestic|international|user|purchase|retail|fuel|"
            r"online|offline|categor|other))",
        ),
    ),
    PartnerSpec(
        partner_id="marriott_bonvoy",
        partner_name="Marriott Bonvoy",
        category="hotel",
        pattern=re.compile(
            r"\b(?:marriott\s+bonvoy|bonvoy(?:\s+points?)?|marriott\s+(?:rewards?|points?))\b",
            re.I,
        ),
        context_pattern=re.compile(r"\bmarriott\b", re.I),
        exclude_pattern=re.compile(r"\bclub\s+marriott\b", re.I),
        require_transfer_context_for_context_pattern=True,
    ),
    PartnerSpec(
        partner_id="etihad_guest",
        partner_name="Etihad Guest",
        category="airline",
        pattern=re.compile(r"\betihad(?:\s+guest|\s+airways)?\b", re.I),
    ),
    PartnerSpec(
        partner_id="emirates_skywards",
        partner_name="Emirates Skywards",
        category="airline",
        pattern=re.compile(
            r"\b(?:emirates\s+skywards|skywards(?:\s+miles?)?|emirates(?:\s+airlines?)?)\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="club_vistara",
        partner_name="Club Vistara (CV Points)",
        category="airline",
        pattern=re.compile(
            r"\b(?:club\s+vistara|cv\s+points?|vistara(?:\s+(?:points?|miles?))?)\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="itc_green_points",
        partner_name="ITC Green Points",
        category="hotel",
        pattern=re.compile(
            r"\b(?:itc\s+green\s+points?|green\s+points?|club\s+itc(?!\s+culinaire))\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="intermiles",
        partner_name="InterMiles",
        category="airline",
        pattern=re.compile(r"\binter\s*miles\b", re.I),
    ),
    PartnerSpec(
        partner_id="air_france_klm_flying_blue",
        partner_name="Air France / KLM Flying Blue",
        category="airline",
        pattern=re.compile(
            r"\b(?:flying\s+blue|air\s+france(?:\s*[/&-]\s*klm)?|klm(?:\s+royal\s+dutch\s+airlines)?)\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="turkish_miles_and_smiles",
        partner_name="Turkish Airlines Miles&Smiles",
        category="airline",
        pattern=re.compile(
            r"\b(?:miles\s*&\s*smiles|miles\s+and\s+smiles|turkish\s+airlines?)\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="united_mileageplus",
        partner_name="United MileagePlus",
        category="airline",
        pattern=re.compile(
            r"\b(?:mileage\s*plus|united\s+airlines?)\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="hilton_honors",
        partner_name="Hilton Honors",
        category="hotel",
        pattern=re.compile(
            r"\b(?:hilton\s+honou?rs?|hilton\s+hotels?)\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="ihg_one_rewards",
        partner_name="IHG One Rewards",
        category="hotel",
        pattern=re.compile(
            r"\bihg(?:\s+one\s+rewards?|\s+rewards?(?:\s+club)?|\s+hotels?)?\b",
            re.I,
        ),
    ),
    PartnerSpec(
        partner_id="taj_innercircle",
        partner_name="Taj InnerCircle",
        category="hotel",
        pattern=re.compile(
            r"\b(?:taj\s+inner\s*circle|inner\s*circle(?:\s+points?)?)\b",
            re.I,
        ),
        context_pattern=re.compile(r"\btaj\b", re.I),
        exclude_pattern=re.compile(
            r"\btaj\s+(?:stay|voucher|epicure|club\s+lounge|credit\s+card)\b",
            re.I,
        ),
        require_transfer_context_for_context_pattern=True,
    ),
    PartnerSpec(
        partner_id="neupass",
        partner_name="NeuPass",
        category="loyalty",
        pattern=re.compile(r"\b(?:tata\s+)?(?:neu\s*pass|neu\s*coins?)\b", re.I),
    ),
)


# ---------------------------------------------------------------------------
# Transfer Ratio Extraction
# ---------------------------------------------------------------------------

_LOYALTY_UNIT_CORE = (
    r"(?:air\s*miles?|airmiles?|miles?|reward\s+points?|rewards?\s+points?|"
    r"edge\s+(?:reward\s+)?points?|edge\s+miles?|membership\s+rewards?\s+points?|"
    r"mr\s+points?|cash\s*points?|points?|pts?|rps?|avios|inter\s*miles?|"
    r"neu\s*coins?|cv\s+points?|green\s+points?|kris\s*flyer|skywards|"
    r"bonvoy|flying\s+blue|miles\s*&\s*smiles|mileage\s*plus)"
)

_CURRENCY_WORD_SET = frozenset(
    {
        "rs",
        "re",
        "inr",
        "rupee",
        "rupees",
        "usd",
        "us",
        "dollar",
        "dollars",
        "eur",
        "euro",
        "gbp",
        "spend",
        "spent",
        "spends",
        "cash",
        "cashback",
        "statement",
        "credit",
    }
)

# Equation form: "1 point = 1 mile", "2 Reward Points = 1 Krisflyer mile",
# "1 Reward Point = Upto 1 Airmile", "5 EDGE Miles = 4 Accor Live Limitless Points"
_EQUATION_RATIO_RE = re.compile(
    r"(?<![₹$])\b(?P<lhs>\d+(?:,\d+)*(?:\.\d+)?)\s+"
    r"(?P<lhs_words>(?:[a-z&]+\s+){0,3}" + _LOYALTY_UNIT_CORE + r")\s*"
    r"(?:=|equals?|is\s+equal\s+to|(?:is\s+)?equivalent\s+to|converts?\s+to|transfers?\s+to)\s*"
    r"(?:up\s*to\s+)?(?![₹$])(?!(?:rs\.?|re\.?|inr|usd)\b)"
    r"(?P<rhs>\d+(?:,\d+)*(?:\.\d+)?)\s+"
    r"(?P<rhs_words>(?:[a-z&]+\s+){0,3}" + _LOYALTY_UNIT_CORE + r")\b",
    re.I,
)

# Action-verb preposition form: "convert 5 points to 4 miles", "transfer 2 points for 1 mile"
_VERB_RATIO_RE = re.compile(
    r"\b(?:convert(?:ing|ed|s)?|transfer(?:ring|red|s)?|exchange(?:d|s)?|redeem(?:ing|ed|s)?)\s+"
    r"(?:every\s+)?(?P<lhs>\d+(?:,\d+)*(?:\.\d+)?)\s+"
    r"(?P<lhs_words>(?:[a-z&]+\s+){0,2}" + _LOYALTY_UNIT_CORE + r")\s+"
    r"(?:to|into|for)\s+(?:up\s*to\s+)?(?![₹$])(?!(?:rs\.?|re\.?|inr|usd)\b)"
    r"(?P<rhs>\d+(?:,\d+)*(?:\.\d+)?)\s+"
    r"(?P<rhs_words>(?:[a-z&]+\s+){0,3}" + _LOYALTY_UNIT_CORE + r")\b",
    re.I,
)

# Colon form: "5:4", "1:1", "2:1", "4:1", "10:1", "5 : 4", "1:0.5"
# Intentionally requires either no spaces around ":" or symmetric spaces " : "
# so prose like "Note 1: 4 points" or "2025: 1 mile" is never mistaken for a ratio.
_COLON_RATIO_RE = re.compile(
    r"(?<![\d:/.-])"
    r"(?:"
    r"(?P<lhs_tight>\d+(?:\.\d+)?):(?P<rhs_tight>\d+(?:\.\d+)?)"
    r"|"
    r"(?P<lhs_spaced>\d+(?:\.\d+)?)\s+:\s+(?P<rhs_spaced>\d+(?:\.\d+)?)"
    r")"
    r"(?![\d:/.-])",
)

_TIME_SUFFIX_RE = re.compile(r"^\s*(?:a\.?m\.?|p\.?m\.?|hrs?|hours?|ist|utc|gmt)\b", re.I)
_TIME_PREFIX_RE = re.compile(
    r"(?:\b(?:from|between|till|until|before|after)\s+|\b\d{1,2}:\d{2}\s*(?:to|and|[-–—])\s*)$",
    re.I,
)


# ---------------------------------------------------------------------------
# Lounge Networks & Spend Trigger Classification
# ---------------------------------------------------------------------------

LOUNGE_NETWORK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Priority Pass", re.compile(r"\bpriority\s*pass\b", re.I)),
    ("DreamFolks", re.compile(r"\bdream\s*folks?\b", re.I)),
    ("LoungeKey", re.compile(r"\blounge\s*key\b", re.I)),
    ("Centurion", re.compile(r"\bcenturion(?:\s+lounge)?\b", re.I)),
    ("Plaza Premium", re.compile(r"\bplaza\s+premium\b", re.I)),
)

_LOUNGE_SPEND_TRIGGER_RE = re.compile(
    r"spend.{0,45}(?:₹|rs\.?|inr)|"
    r"(?:₹|rs\.?|inr)\s*[\d,]+.{0,45}spend|"
    r"quarter.{0,35}spend|spend.{0,35}quarter|"
    r"\bminimum\s+spends?\b|"
    r"\bspends?[- ]based\b|\bspends?\s+criteria\b|\bspend\s+(?:requirement|threshold)\b|"
    r"\bpreceding.{0,25}(?:quarter|3\s+months|month)\b|"
    r"\bprevious.{0,25}(?:quarter|3\s+months|month)\b|"
    r"\blast\s+(?:3\s+months|calendar\s+quarter|quarter)\b|"
    r"\bmilestone[- ]based\b|\bmilestone.{0,35}lounge|lounge.{0,35}milestone|"
    r"\bunlocks?.{0,30}spend|spend.{0,30}unlock",
    re.I,
)

_LOUNGE_WORD_RE = re.compile(r"\blounges?\b", re.I)


# ---------------------------------------------------------------------------
# Utility Helpers (strictly null-safe)
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_number_or_none(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    try:
        num = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return int(num) if num.is_integer() else num


def _to_int_or_none(value: Any) -> int | None:
    num = _to_number_or_none(value)
    if num is None or num < 0:
        return None
    return int(num)


def _clean_line(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def _format_ratio_num(raw: str) -> str | None:
    text = raw.replace(",", "").strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if math.isnan(val) or math.isinf(val) or val <= 0:
        return None
    if val.is_integer():
        return str(int(val))
    return f"{val:g}"


def _contains_currency_word(words: str) -> bool:
    tokens = re.findall(r"[a-z]+", words.lower())
    return any(tok in _CURRENCY_WORD_SET for tok in tokens)


def _find_ratio_matches(line: str) -> list[tuple[int, int, str]]:
    """Return all explicit (start, end, normalized_ratio) matches on a single line."""
    if not isinstance(line, str) or not line.strip():
        return []

    matches: list[tuple[int, int, str]] = []
    occupied: list[tuple[int, int]] = []

    def _overlaps(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in occupied)

    for regex in (_EQUATION_RATIO_RE, _VERB_RATIO_RE):
        for match in regex.finditer(line):
            start, end = match.span()
            if _overlaps(start, end):
                continue
            lhs_words = match.group("lhs_words")
            rhs_words = match.group("rhs_words")
            if _contains_currency_word(lhs_words) or _contains_currency_word(rhs_words):
                continue
            lhs = _format_ratio_num(match.group("lhs"))
            rhs = _format_ratio_num(match.group("rhs"))
            if lhs is None or rhs is None:
                continue
            matches.append((start, end, f"{lhs}:{rhs}"))
            occupied.append((start, end))

    for match in _COLON_RATIO_RE.finditer(line):
        start, end = match.span()
        if _overlaps(start, end):
            continue
        raw_lhs = match.group("lhs_tight") or match.group("lhs_spaced")
        raw_rhs = match.group("rhs_tight") or match.group("rhs_spaced")
        if raw_lhs is None or raw_rhs is None:
            continue

        # Reject time-of-day expressions (e.g., "09:30", "9:30 AM", "from 10:15")
        if (len(raw_lhs) > 1 and raw_lhs.startswith("0")) or (
            len(raw_rhs) > 1 and raw_rhs.startswith("0") and "." not in raw_rhs
        ):
            continue
        after = line[end : end + 15]
        before = line[max(0, start - 25) : start]
        if _TIME_SUFFIX_RE.search(after):
            continue
        if (
            _TIME_PREFIX_RE.search(before)
            and len(raw_rhs) == 2
            and raw_rhs.isdigit()
            and int(raw_rhs) < 60
        ):
            continue

        lhs = _format_ratio_num(raw_lhs)
        rhs = _format_ratio_num(raw_rhs)
        if lhs is None or rhs is None:
            continue

        # Guard against implausible non-ratio colon numbers (e.g. years like 2025:1)
        if float(lhs) > 10000 or float(rhs) > 10000:
            continue

        matches.append((start, end, f"{lhs}:{rhs}"))
        occupied.append((start, end))

    matches.sort(key=lambda item: item[0])
    return matches


def extract_transfer_ratio(line: str | None) -> str | None:
    """Extract the first explicit transfer ratio stated on ``line``, or ``None``."""
    if not isinstance(line, str) or not line.strip():
        return None
    matches = _find_ratio_matches(line)
    return matches[0][2] if matches else None


def _pick_ratio_for_span(
    line: str,
    partner_span: tuple[int, int],
    ratio_matches: list[tuple[int, int, str]],
) -> str | None:
    """Resolve the explicit ratio for a specific partner mention on ``line``."""
    if not ratio_matches:
        return None
    if len(ratio_matches) == 1:
        return ratio_matches[0][2]

    p_start, p_end = partner_span

    # Check within strongest clause delimiter first (;, |, newline), then weaker (, / and)
    for sep_pattern in (r"[;|\n]", r",|\band\b"):
        clause_start = 0
        clause_end = len(line)
        for sep in re.finditer(sep_pattern, line, re.I):
            if sep.end() <= p_start:
                clause_start = sep.end()
            elif sep.start() >= p_end:
                clause_end = sep.start()
                break

        in_clause = [
            item for item in ratio_matches if item[0] >= clause_start and item[1] <= clause_end
        ]
        if len(in_clause) == 1:
            return in_clause[0][2]

    # Fallback: closest ratio by character distance (tie-break preferring after partner)
    def _distance(item: tuple[int, int, str]) -> tuple[int, int]:
        r_start, r_end, _ = item
        if r_start >= p_end:
            return (r_start - p_end, 0)
        if r_end <= p_start:
            return (p_start - r_end, 1)
        return (0, 0)

    return min(ratio_matches, key=_distance)[2]


# ---------------------------------------------------------------------------
# Card Text Iterators & Transfer Partner Detection
# ---------------------------------------------------------------------------

def _iter_transfer_text_lines(card: dict[str, Any]) -> list[tuple[str, str]]:
    """Collect (source_field, exact_line) tuples from all transfer-relevant card fields."""
    collected: list[tuple[str, str]] = []

    def _add(source: str, raw: Any) -> None:
        line = _clean_line(raw)
        if line is not None:
            collected.append((source, line))

    for field in ("reward_notes", "welcome_benefits", "milestone_benefits"):
        value = card.get(field)
        if isinstance(value, str):
            _add(field, value)
        elif isinstance(value, list):
            for item in value:
                _add(field, item)

    benefits = card.get("benefits")
    if isinstance(benefits, list):
        for item in benefits:
            if isinstance(item, str):
                _add("benefits", item)
            elif isinstance(item, dict):
                btype = str(item.get("benefit_type") or "").strip().lower()
                tag = f"benefits.{btype}" if btype else "benefits"
                seen_in_item: set[str] = set()
                for key in ("benefit_description", "conditions"):
                    line = _clean_line(item.get(key))
                    if line is not None and line not in seen_in_item:
                        seen_in_item.add(line)
                        collected.append((tag, line))

    rewards = card.get("rewards")
    if isinstance(rewards, list):
        for item in rewards:
            if isinstance(item, str):
                _add("rewards", item)
            elif isinstance(item, dict):
                seen_in_item = set()
                for key in ("evidence", "spending_category", "spend_category", "reward_unit"):
                    line = _clean_line(item.get(key))
                    if line is not None and line not in seen_in_item:
                        seen_in_item.add(line)
                        collected.append((f"rewards.{key}", line))

    evidence = card.get("evidence")
    if isinstance(evidence, dict):
        for ev_key, ev_val in evidence.items():
            key_str = str(ev_key).strip()
            tag = f"evidence.{key_str}" if key_str else "evidence"
            if isinstance(ev_val, str):
                _add(tag, ev_val)
            elif isinstance(ev_val, list):
                for item in ev_val:
                    _add(tag, item)
    elif isinstance(evidence, list):
        for item in evidence:
            _add("evidence", item)
    elif isinstance(evidence, str):
        _add("evidence", evidence)

    return collected


def _match_partner_on_line(spec: PartnerSpec, line: str) -> re.Match[str] | None:
    """Return regex match if ``spec`` matches ``line`` under evidence-first rules."""
    match = spec.pattern.search(line)
    if match is not None:
        return match

    if spec.case_sensitive_pattern is not None:
        cs_match = spec.case_sensitive_pattern.search(line)
        if cs_match is not None:
            # For ALL shorthand, verify loyalty/transfer context on the line
            if _TRANSFER_OR_RATIO_CONTEXT_RE.search(line):
                return cs_match

    if spec.context_pattern is not None:
        if spec.exclude_pattern is not None and spec.exclude_pattern.search(line):
            return None
        ctx_match = spec.context_pattern.search(line)
        if ctx_match is not None:
            if (
                not spec.require_transfer_context_for_context_pattern
                or _EXPLICIT_TRANSFER_ACTION_RE.search(line)
            ):
                return ctx_match

    return None


def _is_incidental_mention(source: str, line: str, match_span: tuple[int, int]) -> bool:
    """Filter out non-loyalty mentions (e.g., fee tables or co-branded card names in lounge/fuel text)."""
    if source.startswith("evidence."):
        ev_key = source.split(".", 1)[1]
        if ev_key in _NON_REWARD_EVIDENCE_KEYS and not _EXPLICIT_TRANSFER_ACTION_RE.search(line):
            return True

    trailing = line[match_span[1] : match_span[1] + 60]
    if _CARD_NAME_SUFFIX_RE.search(trailing) and not _TRANSFER_OR_RATIO_CONTEXT_RE.search(line):
        return True

    return False


def detect_transfer_partners(card: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect strictly evidence-backed loyalty transfer partners for a single card."""
    if not isinstance(card, dict):
        return []

    by_partner: dict[str, dict[str, Any]] = {}

    for source, line in _iter_transfer_text_lines(card):
        match_line = _ZERO_WIDTH_RE.sub("", line)
        if _DISCONTINUED_RE.search(match_line) or _EXCLUSION_RE.search(match_line):
            continue

        ratio_matches: list[tuple[int, int, str]] | None = None

        for spec in PARTNER_SPECS:
            match = _match_partner_on_line(spec, match_line)
            if match is None:
                continue
            if _is_incidental_mention(source, match_line, match.span()):
                continue

            if ratio_matches is None:
                ratio_matches = _find_ratio_matches(match_line)
            ratio = _pick_ratio_for_span(match_line, match.span(), ratio_matches)

            entry = by_partner.get(spec.partner_id)
            if entry is None:
                by_partner[spec.partner_id] = {
                    "partner_id": spec.partner_id,
                    "partner_name": spec.partner_name,
                    "category": spec.category,
                    "ratio": ratio,
                    "evidence": line,
                    "evidence_lines": [line],
                    "source_fields": [source],
                }
            else:
                if line not in entry["evidence_lines"]:
                    entry["evidence_lines"].append(line)
                if source not in entry["source_fields"]:
                    entry["source_fields"].append(source)
                if entry["ratio"] is None and ratio is not None:
                    entry["ratio"] = ratio
                    entry["evidence"] = line

    partners = list(by_partner.values())
    partners.sort(key=lambda item: (item["ratio"] is None, item["partner_name"]))
    return partners


# ---------------------------------------------------------------------------
# Lounge Network & Spend-Trigger Directory Detection
# ---------------------------------------------------------------------------

def detect_lounge_networks(texts: list[str]) -> list[str]:
    """Detect known lounge network programs mentioned across ``texts``."""
    found: list[str] = []
    combined = [t for t in (texts or []) if isinstance(t, str) and t.strip()]
    if not combined:
        return found
    for network_name, pattern in LOUNGE_NETWORK_PATTERNS:
        if any(pattern.search(line) for line in combined):
            found.append(network_name)
    return found


def has_lounge_spend_trigger_text(lines: list[str]) -> bool:
    """Return True if any lounge text line states a spend/quarter/milestone trigger."""
    return any(
        isinstance(line, str) and bool(_LOUNGE_SPEND_TRIGGER_RE.search(line))
        for line in (lines or [])
    )


def classify_lounge_spend_status(
    *,
    domestic_lounge_visits: int | None,
    international_lounge_visits: int | None,
    lounge_spend_requirement: str | None,
    lounge_lines: list[str],
) -> str:
    """Classify lounge spend-trigger status without fabricating conditions."""
    req = _clean_line(lounge_spend_requirement)
    if req is not None or has_lounge_spend_trigger_text(lounge_lines):
        return "spend_required"

    has_disclosed_visits = (
        (domestic_lounge_visits is not None and domestic_lounge_visits > 0)
        or (international_lounge_visits is not None and international_lounge_visits > 0)
    )
    if has_disclosed_visits:
        return "no_spend_trigger_detected"

    return "check_terms"


def _collect_lounge_lines(card: dict[str, Any]) -> tuple[list[str], bool]:
    """Collect exact lounge-related lines and report whether benefits contain a lounge entry."""
    lounge_lines: list[str] = []
    has_lounge_benefit = False

    def _add(raw: Any) -> None:
        line = _clean_line(raw)
        if line is not None and line not in lounge_lines:
            lounge_lines.append(line)

    req = _clean_line(card.get("lounge_spend_requirement"))
    if req is not None:
        _add(req)

    benefits = card.get("benefits")
    if isinstance(benefits, list):
        for item in benefits:
            if isinstance(item, str):
                if _LOUNGE_WORD_RE.search(item) or detect_lounge_networks([item]):
                    has_lounge_benefit = True
                    _add(item)
            elif isinstance(item, dict):
                btype = str(item.get("benefit_type") or "").strip().lower()
                desc = _clean_line(item.get("benefit_description"))
                cond = _clean_line(item.get("conditions"))
                is_lounge = (
                    "lounge" in btype
                    or (desc is not None and bool(_LOUNGE_WORD_RE.search(desc)))
                    or (cond is not None and bool(_LOUNGE_WORD_RE.search(cond)))
                )
                if is_lounge:
                    has_lounge_benefit = True
                    if desc is not None:
                        _add(desc)
                    if cond is not None:
                        _add(cond)

    evidence = card.get("evidence")
    if isinstance(evidence, dict):
        for ev_key in (
            "lounge_spend_requirement",
            "domestic_lounge_visits",
            "international_lounge_visits",
        ):
            ev_val = evidence.get(ev_key)
            if isinstance(ev_val, str):
                _add(ev_val)
            elif isinstance(ev_val, list):
                for line in ev_val:
                    _add(line)

    # Also capture lounge-network mentions in welcome/milestone/reward notes if present
    for field in ("reward_notes", "welcome_benefits", "milestone_benefits"):
        val = card.get(field)
        items = [val] if isinstance(val, str) else (val if isinstance(val, list) else [])
        for raw in items:
            line = _clean_line(raw)
            if line is not None and (
                _LOUNGE_WORD_RE.search(line)
                or any(
                    pat.search(line)
                    for name, pat in LOUNGE_NETWORK_PATTERNS
                    if name != "Centurion"
                )
            ):
                _add(line)

    return lounge_lines, has_lounge_benefit


def build_lounge_entry(card: dict[str, Any]) -> dict[str, Any] | None:
    """Build a lounge directory entry for ``card``, or ``None`` if card has no lounge data."""
    if not isinstance(card, dict):
        return None

    dom_visits = _to_int_or_none(card.get("domestic_lounge_visits"))
    intl_visits = _to_int_or_none(card.get("international_lounge_visits"))
    spend_req = _clean_line(card.get("lounge_spend_requirement"))
    lounge_lines, has_lounge_benefit = _collect_lounge_lines(card)

    has_structured_lounge = (
        (dom_visits is not None and dom_visits > 0)
        or (intl_visits is not None and intl_visits > 0)
        or spend_req is not None
    )
    if not (has_structured_lounge or has_lounge_benefit):
        return None

    networks = detect_lounge_networks(lounge_lines)
    status = classify_lounge_spend_status(
        domestic_lounge_visits=dom_visits,
        international_lounge_visits=intl_visits,
        lounge_spend_requirement=spend_req,
        lounge_lines=lounge_lines,
    )

    # Order evidence so spend-trigger lines appear first while preserving exact text
    spend_lines = [line for line in lounge_lines if _LOUNGE_SPEND_TRIGGER_RE.search(line)]
    other_lines = [line for line in lounge_lines if line not in spend_lines]
    ordered_evidence = spend_lines + other_lines

    return {
        "card_id": card.get("card_id"),
        "issuer": card.get("issuer"),
        "card_name": card.get("card_name"),
        "joining_fee": _to_number_or_none(card.get("joining_fee")),
        "annual_fee": _to_number_or_none(card.get("annual_fee")),
        "domestic_lounge_visits": dom_visits,
        "international_lounge_visits": intl_visits,
        "lounge_networks": networks,
        "lounge_spend_status": status,
        "lounge_spend_requirement": spend_req,
        "evidence": ordered_evidence,
        "official_url": _clean_line(card.get("official_url")) or _clean_line(card.get("source_url")),
    }


# ---------------------------------------------------------------------------
# Public Builder & CLI
# ---------------------------------------------------------------------------

def build_transfer_and_lounge_data(
    cards: list[dict[str, Any]] | None,
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build transfer partner & airport lounge directory payload from card records."""
    normalized_cards = [c for c in (cards or []) if isinstance(c, dict)]
    timestamp = generated_at or _utc_now()

    cards_with_transfers: list[dict[str, Any]] = []
    partner_buckets: dict[str, dict[str, Any]] = {}
    lounge_directory: list[dict[str, Any]] = []

    for card in normalized_cards:
        partners = detect_transfer_partners(card)
        if partners:
            card_evidence: list[str] = []
            for p in partners:
                for ev_line in p["evidence_lines"]:
                    if ev_line not in card_evidence:
                        card_evidence.append(ev_line)

            official_url = _clean_line(card.get("official_url")) or _clean_line(
                card.get("source_url")
            )
            joining_fee = _to_number_or_none(card.get("joining_fee"))
            annual_fee = _to_number_or_none(card.get("annual_fee"))

            cards_with_transfers.append(
                {
                    "card_id": card.get("card_id"),
                    "issuer": card.get("issuer"),
                    "card_name": card.get("card_name"),
                    "joining_fee": joining_fee,
                    "annual_fee": annual_fee,
                    "official_url": official_url,
                    "transfer_partners": partners,
                    "evidence": card_evidence,
                }
            )

            for p in partners:
                pid = p["partner_id"]
                bucket = partner_buckets.get(pid)
                if bucket is None:
                    bucket = {
                        "partner_id": pid,
                        "partner_name": p["partner_name"],
                        "category": p["category"],
                        "card_count": 0,
                        "cards_with_explicit_ratio": 0,
                        "ratios_observed": [],
                        "issuers": [],
                        "cards": [],
                    }
                    partner_buckets[pid] = bucket

                bucket["card_count"] += 1
                if p["ratio"] is not None:
                    bucket["cards_with_explicit_ratio"] += 1
                    if p["ratio"] not in bucket["ratios_observed"]:
                        bucket["ratios_observed"].append(p["ratio"])
                issuer = _clean_line(card.get("issuer"))
                if issuer is not None and issuer not in bucket["issuers"]:
                    bucket["issuers"].append(issuer)
                bucket["cards"].append(
                    {
                        "card_id": card.get("card_id"),
                        "issuer": card.get("issuer"),
                        "card_name": card.get("card_name"),
                        "joining_fee": joining_fee,
                        "annual_fee": annual_fee,
                        "ratio": p["ratio"],
                        "evidence": list(p["evidence_lines"]),
                        "official_url": official_url,
                    }
                )

        lounge_entry = build_lounge_entry(card)
        if lounge_entry is not None:
            lounge_directory.append(lounge_entry)

    # Deterministic sorting
    cards_with_transfers.sort(
        key=lambda c: (
            -sum(1 for p in c["transfer_partners"] if p["ratio"] is not None),
            -len(c["transfer_partners"]),
            str(c.get("issuer") or ""),
            str(c.get("card_name") or ""),
            str(c.get("card_id") or ""),
        )
    )

    partner_summary: list[dict[str, Any]] = []
    for bucket in partner_buckets.values():
        bucket["ratios_observed"].sort()
        bucket["issuers"].sort()
        bucket["cards"].sort(
            key=lambda item: (
                item["ratio"] is None,
                str(item.get("issuer") or ""),
                str(item.get("card_name") or ""),
                str(item.get("card_id") or ""),
            )
        )
        partner_summary.append(bucket)

    partner_summary.sort(
        key=lambda item: (
            -item["card_count"],
            -item["cards_with_explicit_ratio"],
            item["partner_name"],
        )
    )

    status_rank = {
        "no_spend_trigger_detected": 0,
        "spend_required": 1,
        "check_terms": 2,
    }
    lounge_directory.sort(
        key=lambda item: (
            -((item["domestic_lounge_visits"] or 0) + (item["international_lounge_visits"] or 0)),
            status_rank.get(item["lounge_spend_status"], 9),
            str(item.get("issuer") or ""),
            str(item.get("card_name") or ""),
            str(item.get("card_id") or ""),
        )
    )

    return {
        "generated_at": timestamp,
        "total_cards": len(normalized_cards),
        "partner_summary": partner_summary,
        "cards_with_transfers": cards_with_transfers,
        "lounge_directory": lounge_directory,
    }


def load_cards(path: str | Path) -> list[dict[str, Any]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Expected a JSON list of cards in {path}")
    return [item for item in raw if isinstance(item, dict)]


def write_transfer_data(
    input_path: str | Path,
    output_path: str | Path,
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    cards = load_cards(input_path)
    payload = build_transfer_and_lounge_data(cards, generated_at=generated_at)

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build evidence-backed transfer partner and airport lounge directory JSON."
    )
    parser.add_argument(
        "--input",
        default=str(DEFAULT_INPUT_PATH),
        help="Path to cards.json catalog (default: data/cards.json).",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Path to write transfers.json (default: docs/data/transfers.json).",
    )
    args = parser.parse_args(argv)

    payload = write_transfer_data(input_path=args.input, output_path=args.output)
    print(
        f"Built transfer & lounge directory from {payload['total_cards']} cards: "
        f"{len(payload['partner_summary'])} partners, "
        f"{len(payload['cards_with_transfers'])} cards with transfers, "
        f"{len(payload['lounge_directory'])} lounge cards -> {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
