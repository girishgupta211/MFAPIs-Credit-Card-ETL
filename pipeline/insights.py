"""Data-backed editorial insights generator for the India Credit Cards catalog.

Computes every statistic, fee, cap, forex markup, lounge count, exclusion, and
featured card dynamically from the input cards catalog (and optional changelog).
Unknown financial values (``None``) are never guessed as zero.

CLI usage:
  python -m pipeline.insights \\
      --input data/cards.json \\
      --changelog docs/data/changelog.json \\
      --output docs/data/insights.json
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import statistics
from typing import Any


DEFAULT_INPUT_PATH = Path("data/cards.json")
DEFAULT_CHANGELOG_PATH = Path("docs/data/changelog.json")
DEFAULT_OUTPUT_PATH = Path("docs/data/insights.json")

STANDARD_FOREX_BENCHMARK_PCT = 3.5
FOREX_ILLUSTRATION_SPEND_INR = 100_000

EXCLUSION_ALIASES = {
    "utilities": "utility",
    "utility bills": "utility",
    "jewelry": "jewellery",
    "fuel spends": "fuel",
    "wallets": "wallet",
    "wallet loads": "wallet",
    "wallet reload": "wallet",
    "gov": "government",
    "govt": "government",
    "government transactions": "government",
    "taxes": "tax",
    "emis": "emi",
}

EXCLUSION_LABELS = {
    "emi": "EMI",
    "upi": "UPI",
    "fuel": "Fuel",
    "rent": "Rent",
    "wallet": "Wallet",
    "government": "Government",
    "education": "Education",
    "insurance": "Insurance",
    "utility": "Utility",
    "jewellery": "Jewellery",
    "tax": "Tax",
    "cash withdrawal": "Cash withdrawal",
    "balance transfer": "Balance transfer",
}

HUB_NAME_EXACT = frozenset(
    {
        "benefits credit card",
        "faqs credit card",
        "fuel credit cards",
        "lounge access credit cards",
        "zero forex markup credit cards",
        "credit cards",
    }
)

_MD_ANCHOR_RE = re.compile(r"\[@[^\]]+\]")
_CAP_TEXT_RE = re.compile(r"\b(?:cap(?:ped)?|max(?:imum)?|up\s+to)\b", re.I)
_MOVIE_ONLY_RE = re.compile(r"\b(?:movie|box\s+office|cinema)\b", re.I)
_LOUNGE_SPEND_TEXT_RE = re.compile(
    r"\b(?:spend(?:s|ing|t)?|minimum\s+spend|spend[- ]based|preceding\s+(?:quarter|3\s+months|month))\b",
    re.I,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _clean_number(value: Any) -> int | float | None:
    num = _to_float(value)
    if num is None:
        return None
    if num.is_integer():
        return int(num)
    return round(num, 2)


def _format_indian_int(value: int) -> str:
    sign = "-" if value < 0 else ""
    digits = str(abs(value))
    if len(digits) <= 3:
        return f"{sign}{digits}"
    last3 = digits[-3:]
    rest = digits[:-3]
    groups = []
    while len(rest) > 2:
        groups.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        groups.append(rest)
    return f"{sign}{','.join(reversed(groups))},{last3}"


def _format_inr(value: Any, *, zero_label: str = "₹0") -> str:
    """Format INR currency strictly using Indian grouping; never guess zero for None."""
    num = _to_float(value)
    if num is None:
        return "Not disclosed"
    if num == 0:
        return zero_label
    if num.is_integer():
        return f"₹{_format_indian_int(int(num))}"
    whole = int(num)
    frac = f"{abs(num - whole):.2f}"[1:]
    return f"₹{_format_indian_int(whole)}{frac}"


def _format_pct(value: Any) -> str:
    num = _to_float(value)
    if num is None:
        return "Not disclosed"
    formatted = f"{num:.2f}".rstrip("0").rstrip(".")
    return f"{formatted}%"


def _format_share(part: int, total: int) -> str:
    if total <= 0:
        return "0%"
    pct = (part / total) * 100.0
    if pct.is_integer():
        return f"{int(pct)}%"
    return f"{pct:.1f}%"


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or f"{singular}s")


def _sanitize_text(text: Any) -> str:
    cleaned = _MD_ANCHOR_RE.sub("", str(text or ""))
    cleaned = " ".join(cleaned.split())
    return cleaned.strip(" |·-")


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _card_networks(card: dict[str, Any]) -> list[str]:
    return [
        " ".join(str(item).split())
        for item in _as_list(card.get("card_network"))
        if item is not None and str(item).strip()
    ]


def _card_categories(card: dict[str, Any]) -> list[str]:
    return [
        " ".join(str(item).split()).lower()
        for item in _as_list(card.get("card_category"))
        if item is not None and str(item).strip()
    ]


def _card_rewards(card: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in _as_list(card.get("rewards")) if isinstance(r, dict)]


def _card_benefits(card: dict[str, Any]) -> list[dict[str, Any]]:
    return [b for b in _as_list(card.get("benefits")) if isinstance(b, dict)]


def _card_exclusions(card: dict[str, Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in _as_list(card.get("reward_exclusions")):
        if raw is None:
            continue
        key = " ".join(str(raw).split()).lower()
        if not key:
            continue
        key = EXCLUSION_ALIASES.get(key, key)
        if key not in seen:
            seen.add(key)
            result.append(key)
    return result


def _exclusion_label(key: str) -> str:
    return EXCLUSION_LABELS.get(key, key.title())


def _is_hub_like_card(card: dict[str, Any]) -> bool:
    name = " ".join(str(card.get("card_name") or "").split()).lower()
    if not name:
        return True
    if name in HUB_NAME_EXACT:
        return True
    if name.endswith("credit cards") or "faq" in name:
        return True
    return False


def _is_business_card(card: dict[str, Any]) -> bool:
    cats = _card_categories(card)
    if "business" in cats or "corporate" in cats:
        return True
    name = str(card.get("card_name") or "").lower()
    return bool(
        re.search(
            r"\b(?:business|corporate|wholesale|commercial|purchase|biz(?:first|grow|power|black)?|csc)\b",
            name,
        )
    )


def _display_name(card: dict[str, Any]) -> str:
    issuer = " ".join(str(card.get("issuer") or "").split())
    name = " ".join(str(card.get("card_name") or "Credit Card").split())
    if not issuer:
        return name
    lower_name = name.lower()
    lower_issuer = issuer.lower()
    if lower_issuer in lower_name:
        return name
    issuer_head = lower_issuer.split()[0]
    if len(issuer_head) >= 3 and re.search(rf"\b{re.escape(issuer_head)}\b", lower_name):
        return name
    return f"{issuer} {name}"


def _source_url(card: dict[str, Any]) -> str | None:
    for key in ("source_url", "official_url"):
        val = card.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _is_lifetime_free(card: dict[str, Any]) -> bool:
    """Strictly verified Lifetime Free: both joining and annual fees are 0."""
    af = _to_float(card.get("annual_fee"))
    jf = _to_float(card.get("joining_fee"))
    return af == 0.0 and jf == 0.0


def _has_rupay_network(card: dict[str, Any]) -> bool:
    return any("rupay" in net.lower() for net in _card_networks(card))


def _is_rupay_or_upi(card: dict[str, Any]) -> bool:
    return card.get("upi_enabled") is True or _has_rupay_network(card)


def _is_low_forex(card: dict[str, Any], threshold: float = 2.0) -> bool:
    fx = _to_float(card.get("forex_markup_pct"))
    return fx is not None and fx <= threshold


def _has_lounge_access(card: dict[str, Any]) -> bool:
    dom = _to_float(card.get("domestic_lounge_visits"))
    intl = _to_float(card.get("international_lounge_visits"))
    return (dom is not None and dom > 0) or (intl is not None and intl > 0)


def _lounge_spend_req(card: dict[str, Any]) -> str | None:
    raw = card.get("lounge_spend_requirement")
    if raw is None or isinstance(raw, bool):
        return None
    cleaned = _sanitize_text(raw)
    return cleaned if cleaned else None


def _has_benefit_lounge_spend_mention(card: dict[str, Any]) -> bool:
    for benefit in _card_benefits(card):
        text = f"{benefit.get('benefit_description') or ''} {benefit.get('conditions') or ''}"
        if "lounge" in text.lower() and _LOUNGE_SPEND_TEXT_RE.search(text):
            return True
    return False


def _cashback_reward_rules(card: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        r
        for r in _card_rewards(card)
        if str(r.get("reward_type") or "").strip().lower() == "cashback"
    ]


def _cashback_note_snippet(card: dict[str, Any]) -> str | None:
    for note in _as_list(card.get("reward_notes")):
        cleaned = _sanitize_text(note)
        if not cleaned:
            continue
        if re.search(r"\b\d+(?:\.\d+)?%", cleaned) and re.search(
            r"\b(?:cashback|amazon|online|dining|grocery|swiggy|flipkart)\b",
            cleaned,
            re.I,
        ):
            if len(cleaned) > 110:
                cleaned = cleaned[:107].rsplit(" ", 1)[0] + "..."
            return cleaned
    return None


def _is_cashback_card(card: dict[str, Any]) -> bool:
    cats = _card_categories(card)
    if "cashback" in cats or _cashback_reward_rules(card):
        return True
    name = str(card.get("card_name") or "").lower()
    if any(
        token in name
        for token in ("cashback", "swiggy", "live+", "live plus", "amazon pay", "flipkart", "millennia")
    ):
        return True
    if "shopping" in cats and _cashback_note_snippet(card) is not None:
        return True
    return False


def _format_reward_unit(unit: str, rate: float) -> str:
    cleaned = " ".join(unit.split())
    cleaned = re.sub(r"\binr\b", "INR", cleaned, flags=re.I)
    if rate == 1.0:
        cleaned = re.sub(r"^points\b", "point", cleaned, flags=re.I)
    return cleaned


def _format_reward_rule_brief(rule: dict[str, Any]) -> str | None:
    rate = _to_float(rule.get("reward_rate"))
    if rate is None:
        return None
    raw_unit = str(rule.get("reward_unit") or "").strip()
    unit_lower = raw_unit.lower()
    rtype = str(rule.get("reward_type") or "rewards").strip().lower()
    if unit_lower == "percent":
        rate_str = f"{_format_pct(rate)} {rtype}"
    elif raw_unit:
        rate_str = f"{_clean_number(rate)} {_format_reward_unit(raw_unit, rate)}"
    else:
        rate_str = f"{_clean_number(rate)} {rtype}"

    cat = _sanitize_text(rule.get("spend_category"))
    if cat:
        if len(cat) > 52:
            cat = cat[:49].rsplit(" ", 1)[0] + "..."
        rate_str = f"{rate_str} on {cat}"

    scap = _to_float(rule.get("statement_cycle_cap"))
    mcap = _to_float(rule.get("monthly_cap"))
    if scap is not None:
        rate_str = f"{rate_str} (cap {_format_inr(scap)}/cycle)"
    elif mcap is not None:
        rate_str = f"{rate_str} (cap {_format_inr(mcap)}/mo)"
    return rate_str


def _best_reward_brief(card: dict[str, Any], *, prefer_cashback: bool = False) -> str | None:
    rules = _cashback_reward_rules(card) if prefer_cashback else []
    if not rules:
        rules = _card_rewards(card)
    if rules:
        # Prefer everyday non-movie rules with numeric caps or highest reasonable rate
        def _rule_key(r: dict[str, Any]) -> tuple[Any, ...]:
            cat = str(r.get("spend_category") or "")
            is_movie = 1 if _MOVIE_ONLY_RE.search(cat) else 0
            has_cap = 1 if (r.get("statement_cycle_cap") is not None or r.get("monthly_cap") is not None) else 0
            is_pct = 1 if str(r.get("reward_unit") or "").lower() == "percent" else 0
            rate = _to_float(r.get("reward_rate")) or 0.0
            return (is_movie, -has_cap, -is_pct, -min(rate, 15.0))

        best = sorted(rules, key=_rule_key)[0]
        return _format_reward_rule_brief(best)
    if prefer_cashback:
        return _cashback_note_snippet(card)
    return None


def _select_diverse(
    ranked_cards: list[dict[str, Any]],
    *,
    limit: int = 6,
    max_per_issuer: int = 2,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    issuer_counts: Counter[str] = Counter()

    for card in ranked_cards:
        if len(selected) >= limit:
            break
        cid = str(card.get("card_id") or "")
        if cid in seen_ids:
            continue
        issuer = str(card.get("issuer") or "Unknown")
        if issuer_counts[issuer] >= max_per_issuer:
            continue
        selected.append(card)
        seen_ids.add(cid)
        issuer_counts[issuer] += 1

    if len(selected) < limit:
        for card in ranked_cards:
            if len(selected) >= limit:
                break
            cid = str(card.get("card_id") or "")
            if cid in seen_ids:
                continue
            selected.append(card)
            seen_ids.add(cid)

    return selected


def _featured_card(card: dict[str, Any], highlight: str) -> dict[str, Any]:
    return {
        "card_id": card.get("card_id"),
        "issuer": card.get("issuer"),
        "card_name": card.get("card_name"),
        "joining_fee": _clean_number(card.get("joining_fee")),
        "annual_fee": _clean_number(card.get("annual_fee")),
        "highlight": highlight,
        "source_url": _source_url(card),
    }


def _estimate_read_time_min(article: dict[str, Any]) -> int:
    chunks: list[str] = [
        str(article.get("title") or ""),
        str(article.get("subtitle") or ""),
        *(str(item) for item in article.get("key_takeaways") or []),
    ]
    for section in article.get("sections") or []:
        chunks.append(str(section.get("heading") or ""))
        chunks.extend(str(p) for p in section.get("paragraphs") or [])
    for fc in article.get("featured_cards") or []:
        chunks.append(str(fc.get("highlight") or ""))
    words = sum(len(chunk.split()) for chunk in chunks)
    return max(2, math.ceil(words / 190))


def _finalize_article(
    *,
    slug: str,
    category: str,
    eyebrow: str,
    title: str,
    subtitle: str,
    published_at: str,
    accent: str,
    stats: list[dict[str, str]],
    key_takeaways: list[str],
    sections: list[dict[str, Any]],
    featured_cards: list[dict[str, Any]],
) -> dict[str, Any]:
    article: dict[str, Any] = {
        "slug": slug,
        "category": category,
        "eyebrow": eyebrow,
        "title": title,
        "subtitle": subtitle,
        "read_time_min": 2,
        "published_at": published_at,
        "accent": accent,
        "stats": stats,
        "key_takeaways": key_takeaways,
        "sections": sections,
        "featured_cards": featured_cards,
    }
    article["read_time_min"] = _estimate_read_time_min(article)
    return article


def _aggregate_exclusions(cards: list[dict[str, Any]]) -> tuple[Counter[str], int]:
    counts: Counter[str] = Counter()
    disclosing_cards = 0
    for card in cards:
        excls = _card_exclusions(card)
        if excls:
            disclosing_cards += 1
            for item in excls:
                counts[item] += 1
    return counts, disclosing_cards


def _join_readable(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def _extract_changelog_events(changelog: Any) -> list[dict[str, Any]]:
    if changelog is None:
        return []
    if isinstance(changelog, list):
        return [e for e in changelog if isinstance(e, dict)]
    if isinstance(changelog, dict):
        events = changelog.get("events")
        if isinstance(events, list):
            return [e for e in events if isinstance(e, dict)]
    return []


# ---------------------------------------------------------------------------
# Article 1: Market Snapshot
# ---------------------------------------------------------------------------

def _build_market_snapshot(
    cards: list[dict[str, Any]],
    events: list[dict[str, Any]],
    published_at: str,
) -> dict[str, Any]:
    total = len(cards)
    issuer_counts = Counter(
        str(c.get("issuer") or "Unknown").strip() or "Unknown" for c in cards
    )
    issuer_count = len(issuer_counts)
    top_issuers = issuer_counts.most_common()

    annual_fees = [
        af for c in cards if (af := _to_float(c.get("annual_fee"))) is not None
    ]
    paid_annual_fees = [af for af in annual_fees if af > 0]
    median_af = statistics.median(annual_fees) if annual_fees else None
    mean_af = statistics.mean(annual_fees) if annual_fees else None
    median_paid_af = statistics.median(paid_annual_fees) if paid_annual_fees else None
    max_af = max(annual_fees) if annual_fees else None

    ltf_cards = [c for c in cards if _is_lifetime_free(c)]
    rupay_upi_cards = [c for c in cards if _is_rupay_or_upi(c)]
    upi_only_count = sum(1 for c in cards if c.get("upi_enabled") is True)
    rupay_net_count = sum(1 for c in cards if _has_rupay_network(c))
    excl_counts, excl_disclosing = _aggregate_exclusions(cards)
    top_excl = excl_counts.most_common(7)

    devaluations = sum(
        1
        for e in events
        if str(e.get("impact") or "").strip().lower() == "devaluation"
    )

    stats = [
        {"label": "Verified Catalog", "value": f"{total} cards · {issuer_count} {_plural(issuer_count, 'issuer')}"},
        {
            "label": "Median Annual Fee",
            "value": _format_inr(median_af) if median_af is not None else "Not disclosed",
        },
        {"label": "Lifetime Free", "value": f"{len(ltf_cards)} verified ₹0"},
        {"label": "RuPay / UPI Share", "value": _format_share(len(rupay_upi_cards), total)},
    ]

    takeaways: list[str] = [
        (
            f"The live catalog tracks {total} verified credit {_plural(total, 'card')} across "
            f"{issuer_count} {_plural(issuer_count, 'issuer')}, with official annual fees disclosed on "
            f"{len(annual_fees)} of {total} {_plural(total, 'card')} ({_format_share(len(annual_fees), total)})."
        )
    ]
    if median_af is not None and mean_af is not None:
        takeaways.append(
            f"Among fee-disclosed cards, the median annual fee is {_format_inr(median_af)} while "
            f"the average is {_format_inr(round(mean_af))}, pulled upward by ultra-premium metal "
            f"and invite-only cards reaching up to {_format_inr(max_af)}."
        )
    else:
        takeaways.append(
            "Annual fee medians and averages are not disclosed in the current dataset because no "
            "numeric annual fee values were extracted."
        )
    takeaways.append(
        f"{len(ltf_cards)} {_plural(len(ltf_cards), 'card')} ({_format_share(len(ltf_cards), total)} of "
        f"the catalog) are verified Lifetime Free (₹0 joining and ₹0 annual fee), while "
        f"{len(rupay_upi_cards)} {_plural(len(rupay_upi_cards), 'card')} "
        f"({_format_share(len(rupay_upi_cards), total)}) support RuPay or UPI payments."
    )
    if top_excl:
        top_excl_text = _join_readable(
            [f"{_exclusion_label(k)} ({v})" for k, v in top_excl[:4]]
        )
        takeaways.append(
            f"Across the {excl_disclosing} {_plural(excl_disclosing, 'card')} publishing explicit "
            f"reward exclusions, the most frequently blocked categories are {top_excl_text}."
        )
    else:
        takeaways.append(
            "No structured reward exclusion lists are populated in this catalog snapshot yet."
        )

    # Sections
    fee_paragraphs: list[str] = []
    if annual_fees:
        paid_clause = (
            f" Looking strictly at the {len(paid_annual_fees)} paid {_plural(len(paid_annual_fees), 'card')} "
            f"with an annual fee above ₹0, the median renewal fee rises to {_format_inr(median_paid_af)}."
            if paid_annual_fees
            else ""
        )
        fee_paragraphs.append(
            f"Out of {total} tracked {_plural(total, 'card')}, {len(annual_fees)} publish a verified "
            f"annual fee. The median disclosed annual fee is {_format_inr(median_af)} and the arithmetic "
            f"mean is {_format_inr(round(mean_af))}.{paid_clause}"
        )
        undisclosed_af = total - len(annual_fees)
        fee_paragraphs.append(
            f"Strictly verified Lifetime Free cards (both joining and annual fee equal to ₹0) account "
            f"for {len(ltf_cards)} {_plural(len(ltf_cards), 'card')} "
            f"({_format_share(len(ltf_cards), len(annual_fees))} of fee-disclosed cards). The remaining "
            f"{undisclosed_af} {_plural(undisclosed_af, 'card')} with missing fee fields are left as "
            f"'Not disclosed' rather than assumed free."
        )
    else:
        fee_paragraphs.append(
            f"No cards out of {total} in this snapshot disclose a numeric annual fee "
            f"yet, so median and average fees are marked as Not disclosed."
        )

    upi_paragraphs = [
        (
            f"RuPay and UPI-enabled credit cards now represent {_format_share(len(rupay_upi_cards), total)} "
            f"of the catalog ({len(rupay_upi_cards)} of {total} {_plural(total, 'card')}). Specifically, "
            f"{rupay_net_count} {_plural(rupay_net_count, 'card')} carry RuPay as a verified card network "
            f"and {upi_only_count} {_plural(upi_only_count, 'card')} are flagged as UPI-enabled."
        )
    ]
    if excl_disclosing > 0:
        excl_breakdown = _join_readable(
            [
                f"{_exclusion_label(k)} ({v} {_plural(v, 'card')}, {_format_share(v, excl_disclosing)})"
                for k, v in top_excl
            ]
        )
        upi_paragraphs.append(
            f"Reward exclusions are just as important as headline earn rates. Among the "
            f"{excl_disclosing} {_plural(excl_disclosing, 'card')} with structured exclusion disclosures, "
            f"the top blocked spend categories are {excl_breakdown}."
        )
    else:
        upi_paragraphs.append(
            "Structured reward exclusion counts are currently 0 in this snapshot; always confirm "
            "fuel, rent, wallet, and government MCC rules in the issuer's MITC schedule."
        )

    issuer_paragraphs: list[str] = []
    if top_issuers:
        leader_list = _join_readable(
            [
                f"{issuer} ({count} {_plural(count, 'card')}, {_format_share(count, total)})"
                for issuer, count in top_issuers[:5]
            ]
        )
        rest_count = len(top_issuers) - 5
        tail_clause = (
            f" Another {rest_count} {_plural(rest_count, 'issuer')} make up the rest of the catalog: "
            + _join_readable([f"{issuer} ({count})" for issuer, count in top_issuers[5:]])
            + "."
            if rest_count > 0
            else ""
        )
        issuer_paragraphs.append(
            f"Issuer coverage spans {issuer_count} {_plural(issuer_count, 'bank and card issuer', 'banks and card issuers')}, "
            f"led by {leader_list}.{tail_clause}"
        )
    else:
        issuer_paragraphs.append("No issuers are present in the input dataset.")

    if events:
        issuer_paragraphs.append(
            f"Live catalog change monitoring currently records {len(events)} verified "
            f"{_plural(len(events), 'revision')} ({devaluations} {_plural(devaluations, 'devaluation')}), "
            f"keeping fee and benefit shifts auditable against official bank pages."
        )
    else:
        issuer_paragraphs.append(
            "Live catalog change monitoring is active with 0 fee or benefit revision events logged "
            "in the current changelog snapshot."
        )

    def _benchmark_score(card: dict[str, Any]) -> tuple[Any, ...]:
        comp = _to_float(card.get("completeness")) or 0.0
        disclosed_fees = (1 if _to_float(card.get("annual_fee")) is not None else 0) + (
            1 if _to_float(card.get("joining_fee")) is not None else 0
        )
        richness = (
            (1 if _card_rewards(card) else 0)
            + (1 if _to_float(card.get("forex_markup_pct")) is not None else 0)
            + (1 if _has_lounge_access(card) else 0)
            + (1 if _card_exclusions(card) else 0)
        )
        return (
            1 if _is_hub_like_card(card) else 0,
            1 if _is_business_card(card) else 0,
            -comp,
            -disclosed_fees,
            -richness,
            str(card.get("card_name") or ""),
            str(card.get("card_id") or ""),
        )

    ranked = sorted(cards, key=_benchmark_score)
    selected = _select_diverse(ranked, limit=6, max_per_issuer=1)
    featured = []
    for card in selected:
        parts = []
        af = _to_float(card.get("annual_fee"))
        if af is not None:
            parts.append("Lifetime Free" if _is_lifetime_free(card) else f"Annual fee {_format_inr(af)}")
        fx = _to_float(card.get("forex_markup_pct"))
        if fx is not None:
            parts.append(f"{_format_pct(fx)} forex")
        dom = _to_float(card.get("domestic_lounge_visits"))
        if dom is not None and dom > 0:
            parts.append(f"{int(dom)} domestic {_plural(int(dom), 'lounge')}/yr")
        if _is_rupay_or_upi(card):
            parts.append("RuPay / UPI")
        comp = _to_float(card.get("completeness"))
        if comp is not None:
            parts.append(f"{_format_pct(comp * 100)} completeness")
        highlight = " · ".join(parts) if parts else "Verified catalog record"
        featured.append(_featured_card(card, highlight))

    return _finalize_article(
        slug="market-snapshot-india-credit-cards",
        category="Data Study",
        eyebrow="Catalog Data Study",
        title=f"India Credit Card Market Snapshot: {total} Cards Across {issuer_count} {_plural(issuer_count, 'Issuer')}",
        subtitle=(
            f"A live, evidence-backed breakdown of disclosed annual fees, Lifetime Free availability, "
            f"RuPay UPI adoption ({_format_share(len(rupay_upi_cards), total)}), and the reward "
            f"exclusions banks enforce most often."
        ),
        published_at=published_at,
        accent="linear-gradient(135deg, #0b2545 0%, #1d4e89 100%)",
        stats=stats,
        key_takeaways=takeaways,
        sections=[
            {"heading": "Annual Fees and the Lifetime Free Share", "paragraphs": fee_paragraphs},
            {"heading": "RuPay UPI Adoption and Common Reward Exclusions", "paragraphs": upi_paragraphs},
            {"heading": "Issuer Coverage Breakdown", "paragraphs": issuer_paragraphs},
        ],
        featured_cards=featured,
    )


# ---------------------------------------------------------------------------
# Article 2: Best Lifetime Free Credit Cards
# ---------------------------------------------------------------------------

def _ltf_perk_score(card: dict[str, Any]) -> float:
    score = (_to_float(card.get("completeness")) or 0.0) * 3.0
    if not _is_hub_like_card(card):
        score += 2.0
    if not _is_business_card(card):
        score += 1.25
    if _card_rewards(card):
        score += 1.5 + min(len(_card_rewards(card)), 4) * 0.3
    if _cashback_reward_rules(card):
        score += 1.0
    dom = _to_float(card.get("domestic_lounge_visits"))
    intl = _to_float(card.get("international_lounge_visits"))
    if dom is not None and dom > 0:
        score += 1.75 + min(dom, 8) * 0.1
    if intl is not None and intl > 0:
        score += 1.75
    if _is_rupay_or_upi(card):
        score += 1.0
    fx = _to_float(card.get("forex_markup_pct"))
    if fx is not None and fx <= 2.0:
        score += 1.5
    if _to_float(card.get("fuel_surcharge_waiver_pct")) is not None:
        score += 0.75
    if _card_benefits(card):
        score += min(len(_card_benefits(card)), 5) * 0.15
    return score


def _build_lifetime_free(cards: list[dict[str, Any]], published_at: str) -> dict[str, Any]:
    total = len(cards)
    ltf_cards = [c for c in cards if _is_lifetime_free(c)]
    zero_af_not_ltf = [
        c for c in cards if _to_float(c.get("annual_fee")) == 0.0 and not _is_lifetime_free(c)
    ]
    fyf_paid_renewal = [
        c
        for c in cards
        if _to_float(c.get("joining_fee")) == 0.0
        and (_to_float(c.get("annual_fee")) or 0.0) > 0.0
    ]
    waiver_spends = [
        w
        for c in cards
        if (_to_float(c.get("annual_fee")) or 0.0) > 0.0
        and (w := _to_float(c.get("annual_fee_waiver_spend"))) is not None
        and w > 0
    ]
    median_waiver = statistics.median(waiver_spends) if waiver_spends else None

    ltf_issuers = len({str(c.get("issuer") or "Unknown") for c in ltf_cards})
    ltf_upi = sum(1 for c in ltf_cards if _is_rupay_or_upi(c))
    ltf_lounge = sum(1 for c in ltf_cards if _has_lounge_access(c))
    ltf_low_fx = sum(1 for c in ltf_cards if _is_low_forex(c))
    ltf_fuel = sum(
        1
        for c in ltf_cards
        if (pct := _to_float(c.get("fuel_surcharge_waiver_pct"))) is not None and pct > 0
    )
    ltf_rewards = sum(1 for c in ltf_cards if _card_rewards(c))

    ranked = sorted(
        ltf_cards,
        key=lambda c: (
            -_ltf_perk_score(c),
            -(_to_float(c.get("completeness")) or 0.0),
            str(c.get("card_name") or ""),
            str(c.get("card_id") or ""),
        ),
    )
    selected = _select_diverse(ranked, limit=6, max_per_issuer=1 if ltf_issuers >= 6 else 2)

    stats = [
        {"label": "Verified LTF Cards", "value": str(len(ltf_cards))},
        {"label": "Issuers Offering LTF", "value": str(ltf_issuers)},
        {"label": "LTF with UPI / RuPay", "value": str(ltf_upi)},
        {"label": "LTF with Lounge Access", "value": str(ltf_lounge)},
    ]

    takeaways = [
        (
            f"{len(ltf_cards)} of {total} tracked {_plural(total, 'card')} "
            f"({_format_share(len(ltf_cards), total)}) are strictly verified Lifetime Free with "
            f"both joining fee and annual renewal fee confirmed at ₹0 across {ltf_issuers} "
            f"{_plural(ltf_issuers, 'issuer')}."
        ),
        (
            f"Lifetime Free no longer means bare-bones: {ltf_upi} verified ₹0 "
            f"{_plural(ltf_upi, 'card')} support RuPay/UPI, {ltf_rewards} carry structured reward "
            f"rules, {ltf_lounge} include disclosed airport lounge visits, and {ltf_low_fx} charge "
            f"2% or lower forex markup."
        ),
        (
            (
                f"For paid cards that require spend-based renewal waivers instead of true ₹0 fees, "
                f"the median disclosed annual waiver threshold is {_format_inr(median_waiver)} across "
                f"{len(waiver_spends)} {_plural(len(waiver_spends), 'card')}."
            )
            if median_waiver is not None
            else "Always confirm whether a 'free' card is genuinely ₹0 for life or only First-Year Free."
        ),
    ]

    sections = [
        {
            "heading": "What Counts as Truly Lifetime Free",
            "paragraphs": [
                (
                    f"We only classify a card as Lifetime Free when official bank data explicitly "
                    f"confirms both a ₹0 joining fee and a ₹0 annual fee—yielding {len(ltf_cards)} "
                    f"verified {_plural(len(ltf_cards), 'card')} in the current catalog. Cards with "
                    f"undisclosed fees are never assumed free."
                ),
                (
                    f"Watch out for look-alikes: {len(fyf_paid_renewal)} {_plural(len(fyf_paid_renewal), 'card')} "
                    f"in the dataset {'has' if len(fyf_paid_renewal) == 1 else 'have'} a ₹0 joining fee "
                    f"but {'charges' if len(fyf_paid_renewal) == 1 else 'charge'} a recurring annual fee "
                    f"from year two onward, and {len(zero_af_not_ltf)} {_plural(len(zero_af_not_ltf), 'card')} "
                    f"{'has' if len(zero_af_not_ltf) == 1 else 'have'} a ₹0 renewal fee without a confirmed "
                    f"₹0 joining fee."
                ),
            ],
        },
        {
            "heading": "Perks You Can Realistically Expect at ₹0",
            "paragraphs": [
                (
                    f"Among the {len(ltf_cards)} verified Lifetime Free {_plural(len(ltf_cards), 'card')}, "
                    f"{ltf_upi} enable RuPay or UPI payments, {ltf_fuel} disclose a fuel surcharge waiver, "
                    f"{ltf_lounge} disclose complimentary lounge visits, and {ltf_low_fx} disclose low or "
                    f"zero foreign currency markup (≤ 2%)."
                )
                if ltf_cards
                else (
                    "No cards in this dataset currently have both joining and annual fees verified at ₹0."
                ),
                (
                    "Top-ranked zero-fee picks in this snapshot include "
                    + _join_readable([_display_name(c) for c in selected[:4]])
                    + ", ranked by data completeness and verified everyday perks."
                )
                if selected
                else "Once verified ₹0 cards are ingested, top picks will appear here automatically.",
            ],
        },
    ]

    featured = []
    for card in selected:
        parts = ["₹0 joining & annual fee"]
        reward_brief = _best_reward_brief(card, prefer_cashback=True)
        if reward_brief:
            parts.append(reward_brief)
        dom = _to_float(card.get("domestic_lounge_visits"))
        if dom is not None and dom > 0:
            parts.append(f"{int(dom)} domestic {_plural(int(dom), 'lounge')}/yr")
        fx = _to_float(card.get("forex_markup_pct"))
        if fx is not None and fx <= 2.0:
            parts.append(f"{_format_pct(fx)} forex markup")
        if _is_rupay_or_upi(card):
            parts.append("RuPay / UPI enabled")
        fuel = _to_float(card.get("fuel_surcharge_waiver_pct"))
        if fuel is not None and fuel > 0 and len(parts) < 4:
            parts.append(f"{_format_pct(fuel)} fuel waiver")
        featured.append(_featured_card(card, " · ".join(parts[:4])))

    return _finalize_article(
        slug="best-lifetime-free-credit-cards",
        category="Guides",
        eyebrow="Zero-Fee Guide",
        title=f"Best Lifetime Free Credit Cards: {len(ltf_cards)} Verified ₹0 Picks",
        subtitle=(
            "Every card below has both its joining fee and renewal fee verified at ₹0—ranked "
            "by data completeness and real everyday perks instead of promotional claims."
        ),
        published_at=published_at,
        accent="linear-gradient(135deg, #0d4b3e 0%, #1f7a63 100%)",
        stats=stats,
        key_takeaways=takeaways,
        sections=sections,
        featured_cards=featured,
    )


# ---------------------------------------------------------------------------
# Article 3: Best RuPay UPI Credit Cards
# ---------------------------------------------------------------------------

def _rupay_upi_score(card: dict[str, Any]) -> float:
    has_rupay = _has_rupay_network(card)
    has_upi = card.get("upi_enabled") is True
    name = str(card.get("card_name") or "").lower()
    explicit_brand = any(k in name for k in ("rupay", "upi", "paytm", "phonepe", "google pay", "supermoney"))

    score = (_to_float(card.get("completeness")) or 0.0) * 3.5
    if not _is_hub_like_card(card):
        score += 2.0
    if not _is_business_card(card):
        score += 1.0
    if has_rupay and has_upi:
        score += 3.0
    elif has_rupay or explicit_brand:
        score += 1.75
    elif has_upi:
        score += 0.5
    if explicit_brand:
        score += 0.75

    af = _to_float(card.get("annual_fee"))
    if _is_lifetime_free(card):
        score += 2.0
    elif af is not None:
        score += 1.25 if af <= 500 else 0.75
    if _to_float(card.get("annual_fee_waiver_spend")) is not None:
        score += 0.85
    if _card_rewards(card):
        score += 1.25
    return score


def _build_rupay_upi(cards: list[dict[str, Any]], published_at: str) -> dict[str, Any]:
    total = len(cards)
    pool = [c for c in cards if _is_rupay_or_upi(c)]
    both_verified = [c for c in pool if _has_rupay_network(c) and c.get("upi_enabled") is True]
    ltf_upi = [c for c in pool if _is_lifetime_free(c)]
    disclosed_fees = [af for c in pool if (af := _to_float(c.get("annual_fee"))) is not None]
    median_af = statistics.median(disclosed_fees) if disclosed_fees else None
    waivers = [
        w for c in pool if (w := _to_float(c.get("annual_fee_waiver_spend"))) is not None and w > 0
    ]
    median_waiver = statistics.median(waivers) if waivers else None
    with_rewards = [c for c in pool if _card_rewards(c)]
    issuers_count = len({str(c.get("issuer") or "Unknown") for c in pool})

    ranked = sorted(
        pool,
        key=lambda c: (
            -_rupay_upi_score(c),
            _to_float(c.get("annual_fee")) if _to_float(c.get("annual_fee")) is not None else 1e9,
            str(c.get("card_name") or ""),
            str(c.get("card_id") or ""),
        ),
    )
    selected = _select_diverse(ranked, limit=6, max_per_issuer=1 if issuers_count >= 6 else 2)

    stats = [
        {"label": "RuPay / UPI Cards", "value": f"{len(pool)} ({_format_share(len(pool), total)})"},
        {"label": "Verified RuPay + UPI", "value": str(len(both_verified))},
        {
            "label": "Median Annual Fee",
            "value": _format_inr(median_af) if median_af is not None else "Not disclosed",
        },
        {"label": "Lifetime Free UPI", "value": str(len(ltf_upi))},
    ]

    takeaways = [
        (
            f"{len(pool)} of {total} catalog {_plural(total, 'card')} "
            f"({_format_share(len(pool), total)}) across {issuers_count} {_plural(issuers_count, 'issuer')} "
            f"are on the RuPay network or flagged as UPI-enabled, including {len(both_verified)} "
            f"{_plural(len(both_verified), 'card')} verified on both attributes."
        ),
        (
            f"Entry costs stay accessible: {len(ltf_upi)} RuPay/UPI {_plural(len(ltf_upi), 'card')} "
            f"are verified Lifetime Free (₹0), and the median disclosed annual fee across "
            f"{len(disclosed_fees)} fee-disclosed options is {_format_inr(median_af)}."
            if median_af is not None
            else f"{len(ltf_upi)} RuPay/UPI {_plural(len(ltf_upi), 'card')} are verified Lifetime Free; annual fees are not disclosed for the remaining entries."
        ),
        (
            f"{len(waivers)} RuPay/UPI {_plural(len(waivers), 'card')} publish spend-based annual fee "
            f"waivers (median spend threshold {_format_inr(median_waiver)}), while {len(with_rewards)} "
            f"publish structured reward rules."
            if median_waiver is not None
            else f"{len(with_rewards)} RuPay/UPI {_plural(len(with_rewards), 'card')} publish structured reward rules."
        ),
    ]

    sections = [
        {
            "heading": "How RuPay Credit Cards Work on UPI Scan & Pay",
            "paragraphs": [
                (
                    "Linking a RuPay credit card to a UPI app lets you pay merchant QR codes straight "
                    "from your credit limit with an interest-free billing window—without handing over "
                    "a physical card. Credit-on-UPI works strictly on merchant (P2M) QR codes, not "
                    "person-to-person bank transfers."
                ),
                (
                    f"In this catalog, {len(pool)} {_plural(len(pool), 'card')} qualify under RuPay "
                    f"or UPI coverage, with {len(both_verified)} confirmed simultaneously for the "
                    f"RuPay network and UPI support."
                ),
            ],
        },
        {
            "heading": "Fees, Waivers, and Rewards to Compare",
            "paragraphs": [
                (
                    (
                        f"Among the {len(disclosed_fees)} RuPay/UPI {_plural(len(disclosed_fees), 'card')} "
                        f"with disclosed annual fees, the median fee is {_format_inr(median_af)}. "
                        f"{len(ltf_upi)} {_plural(len(ltf_upi), 'card')} carry ₹0 joining and renewal fees."
                    )
                    if disclosed_fees
                    else "Annual fees are not disclosed for the RuPay/UPI cards in this snapshot."
                ),
                (
                    (
                        f"If you choose a paid RuPay UPI card, check the waiver hurdle: across "
                        f"{len(waivers)} {_plural(len(waivers), 'card')} disclosing waiver spend, the "
                        f"median annual spend needed to reverse the fee is {_format_inr(median_waiver)}."
                    )
                    if median_waiver is not None
                    else "Check issuer fee-waiver spend rules and small-ticket UPI reward thresholds before applying."
                ),
            ],
        },
    ]

    featured = []
    for card in selected:
        parts = []
        if _has_rupay_network(card) and card.get("upi_enabled") is True:
            parts.append("RuPay + UPI verified")
        elif _has_rupay_network(card):
            parts.append("RuPay network")
        else:
            parts.append("UPI enabled")

        if _is_lifetime_free(card):
            parts.append("Lifetime Free (₹0)")
        elif (af := _to_float(card.get("annual_fee"))) is not None:
            waiver = _to_float(card.get("annual_fee_waiver_spend"))
            if waiver is not None and waiver > 0:
                parts.append(f"{_format_inr(af)} fee (waived at {_format_inr(waiver)})")
            else:
                parts.append(f"Annual fee {_format_inr(af)}")

        reward_brief = _best_reward_brief(card, prefer_cashback=True)
        if reward_brief:
            parts.append(reward_brief)
        featured.append(_featured_card(card, " · ".join(parts[:3])))

    return _finalize_article(
        slug="best-rupay-upi-credit-cards",
        category="UPI",
        eyebrow="UPI on Credit",
        title=f"Best RuPay & UPI Credit Cards for Scan & Pay ({len(pool)} Verified)",
        subtitle=(
            "Compare verified RuPay and UPI-enabled credit cards by annual fee, spend-based "
            "fee waivers, and structured rewards for daily merchant QR payments."
        ),
        published_at=published_at,
        accent="linear-gradient(135deg, #3b174f 0%, #6f2c91 100%)",
        stats=stats,
        key_takeaways=takeaways,
        sections=sections,
        featured_cards=featured,
    )


# ---------------------------------------------------------------------------
# Article 4: Low Forex & International Travel Cards
# ---------------------------------------------------------------------------

def _low_forex_score(card: dict[str, Any]) -> tuple[Any, ...]:
    fx = _to_float(card.get("forex_markup_pct"))
    fx_val = fx if fx is not None else 99.0
    intl_lounge = _to_float(card.get("international_lounge_visits")) or 0.0
    dom_lounge = _to_float(card.get("domestic_lounge_visits")) or 0.0
    comp = _to_float(card.get("completeness")) or 0.0
    has_af = 1 if _to_float(card.get("annual_fee")) is not None else 0
    hub_penalty = 1 if _is_hub_like_card(card) else 0
    biz_penalty = 1 if _is_business_card(card) else 0

    score = (2.5 - fx_val) * 3.0 + comp * 3.0
    if intl_lounge > 0:
        score += 2.5 + min(intl_lounge, 16) * 0.15
    if dom_lounge > 0:
        score += 0.5
    if has_af:
        score += 1.25
    if hub_penalty:
        score -= 6.0
    if biz_penalty:
        score -= 1.0
    return (
        -score,
        fx_val,
        -intl_lounge,
        str(card.get("card_name") or ""),
        str(card.get("card_id") or ""),
    )


def _build_low_forex(cards: list[dict[str, Any]], published_at: str) -> dict[str, Any]:
    total = len(cards)
    disclosed_fx_cards = [
        c for c in cards if _to_float(c.get("forex_markup_pct")) is not None
    ]
    fx_values = [float(_to_float(c.get("forex_markup_pct"))) for c in disclosed_fx_cards]
    low_fx_cards = [c for c in disclosed_fx_cards if _is_low_forex(c, threshold=2.0)]
    zero_fx_cards = [c for c in disclosed_fx_cards if _to_float(c.get("forex_markup_pct")) == 0.0]
    standard_high_cards = [c for c in disclosed_fx_cards if (_to_float(c.get("forex_markup_pct")) or 0.0) >= 3.5]
    low_fx_with_intl_lounge = [
        c for c in low_fx_cards if (_to_float(c.get("international_lounge_visits")) or 0.0) > 0
    ]

    min_fx = min(fx_values) if fx_values else None
    high_fx_values = [v for v in fx_values if v > 2.0]
    modal_high_fx = Counter(high_fx_values).most_common(1)[0][0] if high_fx_values else None

    benchmark_cost = round(FOREX_ILLUSTRATION_SPEND_INR * (STANDARD_FOREX_BENCHMARK_PCT / 100.0))
    best_cost = (
        round(FOREX_ILLUSTRATION_SPEND_INR * (min_fx / 100.0))
        if min_fx is not None
        else None
    )
    savings_vs_benchmark = (
        benchmark_cost - best_cost
        if best_cost is not None and min_fx is not None and min_fx < STANDARD_FOREX_BENCHMARK_PCT
        else None
    )

    ranked = sorted(low_fx_cards, key=_low_forex_score)
    selected = _select_diverse(ranked, limit=6, max_per_issuer=2)

    stats = [
        {"label": "Low Forex (≤ 2%)", "value": str(len(low_fx_cards))},
        {"label": "Zero Forex (0%)", "value": str(len(zero_fx_cards))},
        {
            "label": "Lowest Verified Rate",
            "value": _format_pct(min_fx) if min_fx is not None else "Not disclosed",
        },
        {
            "label": "3.5%+ Markup Cards",
            "value": str(len(standard_high_cards)),
        },
    ]

    takeaways = [
        (
            f"Of {len(disclosed_fx_cards)} {_plural(len(disclosed_fx_cards), 'card')} disclosing "
            f"foreign currency markup (out of {total}), {len(low_fx_cards)} charge 2% or less—"
            f"including {len(zero_fx_cards)} verified 0% zero-forex {_plural(len(zero_fx_cards), 'card')}."
        ),
        (
            f"A standard 3.5% forex markup quietly drains {_format_inr(benchmark_cost)} on every "
            f"{_format_inr(FOREX_ILLUSTRATION_SPEND_INR)} (₹1L) spent abroad (before GST on the fee)"
            + (
                f"—and {len(standard_high_cards)} {_plural(len(standard_high_cards), 'card')} in the "
                f"catalog charge 3.5% or higher."
                if standard_high_cards
                else "."
            )
        ),
        (
            (
                f"Switching from a 3.5% card to the lowest verified catalog rate ({_format_pct(min_fx)}) "
                f"saves {_format_inr(savings_vs_benchmark)} per ₹1,00,000 spent internationally, and "
                f"{len(low_fx_with_intl_lounge)} low-forex {_plural(len(low_fx_with_intl_lounge), 'card')} "
                f"also include disclosed international lounge visits."
            )
            if savings_vs_benchmark is not None
            else (
                f"{len(low_fx_with_intl_lounge)} low-forex {_plural(len(low_fx_with_intl_lounge), 'card')} "
                f"also include disclosed international lounge visits."
            )
        ),
    ]

    math_paragraphs = [
        (
            f"Every swipe in USD, EUR, GBP, or any foreign currency—whether at an overseas hotel or "
            f"an international SaaS checkout—incurs a foreign exchange markup. At the 3.5% standard "
            f"rate, spending {_format_inr(FOREX_ILLUSTRATION_SPEND_INR)} abroad quietly costs "
            f"{_format_inr(benchmark_cost)} in markup fees alone (plus GST on that charge), often "
            f"erasing the entire reward rate on a domestic card."
        )
    ]
    if disclosed_fx_cards:
        modal_clause = (
            f" Across cards charging above 2%, the most common disclosed markup is {_format_pct(modal_high_fx)}."
            if modal_high_fx is not None
            else ""
        )
        math_paragraphs.append(
            f"In our live dataset, {len(standard_high_cards)} of {len(disclosed_fx_cards)} "
            f"forex-disclosed {_plural(len(disclosed_fx_cards), 'card')} charge 3.5% or more, while "
            f"{len(low_fx_cards)} stay at 2% or lower.{modal_clause}"
        )
    else:
        math_paragraphs.append(
            "No cards in this dataset currently disclose a numeric forex markup percentage."
        )

    travel_paragraphs = [
        (
            f"Combining low forex markup with complimentary international airport lounges delivers "
            f"the best net value for frequent flyers: {len(low_fx_with_intl_lounge)} of the "
            f"{len(low_fx_cards)} low-forex {_plural(len(low_fx_cards), 'card')} also publish "
            f"verified international lounge allowances."
        )
    ]
    if selected:
        top_names = _join_readable(
            [
                f"{_display_name(c)} ({_format_pct(c.get('forex_markup_pct'))})"
                for c in selected[:4]
            ]
        )
        travel_paragraphs.append(
            f"Standout verified options in this snapshot include {top_names}. Always check whether "
            f"zero-forex cards exclude international transactions from earning base reward points."
        )

    featured = []
    for card in selected:
        parts = [f"{_format_pct(card.get('forex_markup_pct'))} forex markup"]
        intl = _to_float(card.get("international_lounge_visits"))
        dom = _to_float(card.get("domestic_lounge_visits"))
        if intl is not None and intl > 0:
            parts.append(f"{int(intl)} intl {_plural(int(intl), 'lounge')}/yr")
        if dom is not None and dom > 0:
            parts.append(f"{int(dom)} domestic {_plural(int(dom), 'lounge')}/yr")
        af = _to_float(card.get("annual_fee"))
        if af is not None:
            parts.append("Lifetime Free" if _is_lifetime_free(card) else f"Annual fee {_format_inr(af)}")
        else:
            parts.append("Annual fee not disclosed")
        featured.append(_featured_card(card, " · ".join(parts[:4])))

    return _finalize_article(
        slug="low-forex-international-travel-cards",
        category="Travel",
        eyebrow="International Travel",
        title=f"Low & Zero Forex Credit Cards: {len(low_fx_cards)} Verified Options at ≤ 2%",
        subtitle=(
            f"Why a 3.5% standard markup quietly drains {_format_inr(benchmark_cost)} per ₹1L spent "
            f"abroad—and the verified low-forex and international lounge cards that stop the leak."
        ),
        published_at=published_at,
        accent="linear-gradient(135deg, #0f3d56 0%, #26789c 100%)",
        stats=stats,
        key_takeaways=takeaways,
        sections=[
            {"heading": "The Hidden Math of 3.5% Forex Markup", "paragraphs": math_paragraphs},
            {"heading": "Pairing Low Forex with International Lounges", "paragraphs": travel_paragraphs},
        ],
        featured_cards=featured,
    )


# ---------------------------------------------------------------------------
# Article 5: Airport Lounge Access Reality Check
# ---------------------------------------------------------------------------

def _lounge_rank_key(card: dict[str, Any]) -> tuple[Any, ...]:
    dom = _to_float(card.get("domestic_lounge_visits")) or 0.0
    intl = _to_float(card.get("international_lounge_visits")) or 0.0
    comp = _to_float(card.get("completeness")) or 0.0
    hub_penalty = 1 if _is_hub_like_card(card) else 0
    # Weight international lounges slightly higher since they are scarcer
    weighted = dom + intl * 1.25
    return (
        hub_penalty,
        -weighted,
        -intl,
        -dom,
        -comp,
        str(card.get("card_name") or ""),
        str(card.get("card_id") or ""),
    )


def _build_lounge_reality_check(cards: list[dict[str, Any]], published_at: str) -> dict[str, Any]:
    total = len(cards)
    lounge_cards = [c for c in cards if _has_lounge_access(c)]
    dom_cards = [c for c in cards if (_to_float(c.get("domestic_lounge_visits")) or 0.0) > 0]
    intl_cards = [c for c in cards if (_to_float(c.get("international_lounge_visits")) or 0.0) > 0]
    dom_counts = [int(_to_float(c.get("domestic_lounge_visits")) or 0) for c in dom_cards]
    intl_counts = [int(_to_float(c.get("international_lounge_visits")) or 0) for c in intl_cards]

    max_dom = max(dom_counts) if dom_counts else None
    median_dom = statistics.median(dom_counts) if dom_counts else None
    max_intl = max(intl_counts) if intl_counts else None
    median_intl = statistics.median(intl_counts) if intl_counts else None

    spend_trigger_cards = [c for c in cards if _lounge_spend_req(c) is not None]
    benefit_spend_mention_cards = [
        c for c in cards if _lounge_spend_req(c) is None and _has_benefit_lounge_spend_mention(c)
    ]
    ltf_lounge_cards = [c for c in lounge_cards if _is_lifetime_free(c)]

    ranked = sorted(lounge_cards, key=_lounge_rank_key)
    selected = _select_diverse(ranked, limit=6, max_per_issuer=2)

    stats = [
        {"label": "Domestic Lounge Cards", "value": str(len(dom_cards))},
        {"label": "Intl Lounge Cards", "value": str(len(intl_cards))},
        {
            "label": "Peak Visits Disclosed",
            "value": (
                f"{max_dom} dom · {max_intl} intl"
                if max_dom is not None and max_intl is not None
                else (
                    f"{max_dom} dom"
                    if max_dom is not None
                    else (f"{max_intl} intl" if max_intl is not None else "Not disclosed")
                )
            ),
        },
        {"label": "Spend-Trigger Rules", "value": str(len(spend_trigger_cards))},
    ]

    takeaways = [
        (
            f"{len(dom_cards)} {_plural(len(dom_cards), 'card')} disclose complimentary domestic "
            f"airport lounge visits (up to {max_dom}/yr, median {_clean_number(median_dom)}/yr) "
            f"and {len(intl_cards)} disclose international lounge visits (up to {max_intl}/yr, "
            f"median {_clean_number(median_intl)}/yr)."
            if max_dom is not None and max_intl is not None
            else f"{len(dom_cards)} {_plural(len(dom_cards), 'card')} disclose domestic lounge visits and {len(intl_cards)} disclose international lounge visits across {total} tracked cards."
        ),
        (
            f"{len(spend_trigger_cards)} {_plural(len(spend_trigger_cards), 'card')} explicitly "
            f"publish a structured spend-based lounge trigger (lounge_spend_requirement) in the "
            f"catalog."
            if spend_trigger_cards
            else (
                f"0 cards currently carry a parsed structured lounge_spend_requirement field, "
                f"though {len(benefit_spend_mention_cards)} {_plural(len(benefit_spend_mention_cards), 'card')} "
                f"reference spend-based lounge conditions in their benefit terms."
                if benefit_spend_mention_cards
                else "0 cards in this snapshot carry a structured lounge_spend_requirement trigger; verify quarterly spend thresholds in the bank's MITC PDF."
            )
        ),
        (
            f"You do not always need a five-figure fee: {len(ltf_lounge_cards)} verified Lifetime "
            f"Free (₹0) {_plural(len(ltf_lounge_cards), 'card')} disclose complimentary airport "
            f"lounge visits."
            if ltf_lounge_cards
            else "Compare annual fees against realistic trips per year—paying ₹3,000+ solely for lounges rarely beats paying at the door unless you fly frequently."
        ),
    ]

    top_dom_leaders = sorted(
        [c for c in dom_cards if not _is_hub_like_card(c)] or dom_cards,
        key=lambda c: (
            -(_to_float(c.get("domestic_lounge_visits")) or 0.0),
            -(_to_float(c.get("international_lounge_visits")) or 0.0),
            str(c.get("card_name") or ""),
        ),
    )[:3]
    top_intl_leaders = sorted(
        [c for c in intl_cards if not _is_hub_like_card(c)] or intl_cards,
        key=lambda c: (
            -(_to_float(c.get("international_lounge_visits")) or 0.0),
            -(_to_float(c.get("domestic_lounge_visits")) or 0.0),
            str(c.get("card_name") or ""),
        ),
    )[:3]

    leaders_paragraphs: list[str] = []
    if top_dom_leaders:
        dom_text = _join_readable(
            [
                f"{_display_name(c)} ({int(_to_float(c.get('domestic_lounge_visits')) or 0)}/yr)"
                for c in top_dom_leaders
            ]
        )
        leaders_paragraphs.append(
            f"On domestic routes, the highest verified complimentary allowances come from {dom_text}."
        )
    else:
        leaders_paragraphs.append(
            "No cards in this snapshot disclose numeric domestic lounge visit counts."
        )
    if top_intl_leaders:
        intl_text = _join_readable(
            [
                f"{_display_name(c)} ({int(_to_float(c.get('international_lounge_visits')) or 0)}/yr)"
                for c in top_intl_leaders
            ]
        )
        leaders_paragraphs.append(
            f"For overseas terminals, top verified international lounge counts are led by {intl_text}."
        )
    else:
        leaders_paragraphs.append(
            "No cards in this snapshot disclose numeric international lounge visit counts."
        )

    trigger_paragraphs: list[str] = []
    if spend_trigger_cards:
        cited = _join_readable(
            [
                f"{_display_name(c)} ({_lounge_spend_req(c)})"
                for c in spend_trigger_cards[:5]
            ]
        )
        trigger_paragraphs.append(
            f"Indian issuers increasingly gate complimentary lounge swipes behind quarterly or "
            f"monthly spend hurdles. In this dataset, {len(spend_trigger_cards)} "
            f"{_plural(len(spend_trigger_cards), 'card')} carry a verified lounge_spend_requirement: "
            f"{cited}."
        )
        trigger_paragraphs.append(
            "If you miss the preceding-quarter spend target, the card terminal will decline free "
            "entry or bill the walk-in fee—making unconditional lounge cards worth checking carefully."
        )
    else:
        trigger_paragraphs.append(
            "Spend-based lounge gating has become one of the biggest quiet devaluations in Indian "
            "credit cards. In this catalog snapshot, 0 cards currently have a structured "
            "lounge_spend_requirement value parsed from MITC/KFS documents."
        )
        if benefit_spend_mention_cards:
            sample_mentions = _join_readable(
                [_display_name(c) for c in benefit_spend_mention_cards[:4]]
            )
            trigger_paragraphs.append(
                f"However, {len(benefit_spend_mention_cards)} {_plural(len(benefit_spend_mention_cards), 'card')}"
                f"—including {sample_mentions}—explicitly "
                f"{'mentions' if len(benefit_spend_mention_cards) == 1 else 'mention'} "
                f"spend-conditioned lounge eligibility "
                f"in {'its' if len(benefit_spend_mention_cards) == 1 else 'their'} benefit terms. "
                f"Always confirm prior-quarter spend requirements before relying "
                f"on a card at the airport."
            )

    featured = []
    for card in selected:
        parts = []
        dom = _to_float(card.get("domestic_lounge_visits"))
        intl = _to_float(card.get("international_lounge_visits"))
        if dom is not None and dom > 0:
            parts.append(f"{int(dom)} domestic/yr")
        if intl is not None and intl > 0:
            parts.append(f"{int(intl)} international/yr")
        req = _lounge_spend_req(card)
        if req:
            parts.append(f"Trigger: {req}")
        af = _to_float(card.get("annual_fee"))
        if af is not None:
            parts.append("Lifetime Free" if _is_lifetime_free(card) else f"Annual fee {_format_inr(af)}")
        else:
            parts.append("Annual fee not disclosed")
        featured.append(_featured_card(card, " · ".join(parts[:4])))

    return _finalize_article(
        slug="airport-lounge-access-reality-check",
        category="Travel",
        eyebrow="Lounge Reality Check",
        title=f"Airport Lounge Access Reality Check: {len(lounge_cards)} Verified Cards",
        subtitle=(
            "The highest verified domestic and international lounge allowances in the catalog—"
            "plus how spend-based lounge triggers change what 'complimentary' actually means."
        ),
        published_at=published_at,
        accent="linear-gradient(135deg, #5c0f30 0%, #97144d 100%)",
        stats=stats,
        key_takeaways=takeaways,
        sections=[
            {"heading": "Highest Verified Domestic & International Lounge Allowances", "paragraphs": leaders_paragraphs},
            {"heading": "Spend-Based Lounge Triggers (lounge_spend_requirement)", "paragraphs": trigger_paragraphs},
        ],
        featured_cards=featured,
    )


# ---------------------------------------------------------------------------
# Article 6: Cashback Cards — Caps and Exclusions
# ---------------------------------------------------------------------------

def _cashback_score(card: dict[str, Any]) -> float:
    name = str(card.get("card_name") or "").lower()
    cats = _card_categories(card)
    cb_rules = _cashback_reward_rules(card)
    all_rules = _card_rewards(card)
    has_numeric_cap = any(
        _to_float(r.get("monthly_cap")) is not None
        or _to_float(r.get("statement_cycle_cap")) is not None
        for r in all_rules
    )
    has_cap_text = any(
        _CAP_TEXT_RE.search(f"{r.get('spend_category') or ''} {r.get('evidence') or ''}")
        for r in cb_rules
    )
    everyday_cb = [
        r for r in cb_rules if not _MOVIE_ONLY_RE.search(str(r.get("spend_category") or ""))
    ]
    max_pct = max(
        (
            rate
            for r in everyday_cb
            if str(r.get("reward_unit") or "").lower() == "percent"
            and (rate := _to_float(r.get("reward_rate"))) is not None
        ),
        default=0.0,
    )
    note_snippet = _cashback_note_snippet(card)

    score = (_to_float(card.get("completeness")) or 0.0) * 3.0
    if not _is_business_card(card):
        score += 2.5
    if not _is_hub_like_card(card):
        score += 2.0
    if _to_float(card.get("annual_fee")) is not None:
        score += 1.5
    if has_numeric_cap:
        score += 2.5
    elif has_cap_text:
        score += 0.75
    if everyday_cb:
        score += 2.0 + min(max_pct, 10.0) * 0.25
    elif note_snippet:
        score += 1.5
    if "cashback" in name or "cashback" in cats:
        score += 1.5
    if any(k in name for k in ("swiggy", "live+", "live plus", "amazon pay", "flipkart", "millennia")):
        score += 1.25
    if _to_float(card.get("annual_fee_waiver_spend")) is not None:
        score += 0.5
    if _card_exclusions(card):
        score += 0.4
    return score


def _collect_capped_rules(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    capped: list[dict[str, Any]] = []
    for card in cards:
        for rule in _card_rewards(card):
            mcap = _to_float(rule.get("monthly_cap"))
            scap = _to_float(rule.get("statement_cycle_cap"))
            if mcap is None and scap is None:
                continue
            cap_val = scap if scap is not None else mcap
            cap_period = "statement cycle" if scap is not None else "month"
            rate = _to_float(rule.get("reward_rate"))
            unit = str(rule.get("reward_unit") or "").strip().lower()
            spend_ceiling = (
                round(cap_val / (rate / 100.0))
                if cap_val is not None and cap_val > 0 and rate is not None and rate > 0 and unit == "percent"
                else None
            )
            capped.append(
                {
                    "card": card,
                    "rate": rate,
                    "unit": unit,
                    "reward_type": str(rule.get("reward_type") or "rewards").strip().lower(),
                    "spend_category": _sanitize_text(rule.get("spend_category")) or "eligible spends",
                    "cap_value": cap_val,
                    "cap_period": cap_period,
                    "spend_ceiling": spend_ceiling,
                }
            )
    capped.sort(
        key=lambda item: (
            1 if _is_business_card(item["card"]) else 0,
            1 if _is_hub_like_card(item["card"]) else 0,
            -(item["rate"] or 0.0),
            str(item["card"].get("card_name") or ""),
            item["spend_category"],
        )
    )
    return capped


def _build_cashback_caps(cards: list[dict[str, Any]], published_at: str) -> dict[str, Any]:
    pool = [c for c in cards if _is_cashback_card(c)]
    structured_cb = [c for c in pool if _cashback_reward_rules(c)]
    capped_rules = _collect_capped_rules(pool)
    capped_card_ids = {str(item["card"].get("card_id")) for item in capped_rules}
    all_capped_rules = _collect_capped_rules(cards)

    # Catalog-wide exclusions + cashback-pool exclusions
    pool_excl_counts, pool_excl_disclosing = _aggregate_exclusions(pool)
    all_excl_counts, all_excl_disclosing = _aggregate_exclusions(cards)
    excl_counts = pool_excl_counts if pool_excl_disclosing >= 5 else all_excl_counts
    excl_disclosing = pool_excl_disclosing if pool_excl_disclosing >= 5 else all_excl_disclosing
    excl_scope = "cashback cards" if pool_excl_disclosing >= 5 else "catalog cards"
    top_excl = excl_counts.most_common(6)

    disclosed_fees = [af for c in pool if (af := _to_float(c.get("annual_fee"))) is not None]
    median_af = statistics.median(disclosed_fees) if disclosed_fees else None

    ranked = sorted(
        pool,
        key=lambda c: (
            -_cashback_score(c),
            _to_float(c.get("annual_fee")) if _to_float(c.get("annual_fee")) is not None else 1e9,
            str(c.get("card_name") or ""),
            str(c.get("card_id") or ""),
        ),
    )
    distinct_issuers = len({str(c.get("issuer") or "Unknown") for c in ranked})
    selected = _select_diverse(ranked, limit=6, max_per_issuer=1 if distinct_issuers >= 6 else 2)

    stats = [
        {"label": "Cashback Cards", "value": str(len(pool))},
        {"label": "Structured CB Rules", "value": str(len(structured_cb))},
        {"label": "Verified Cap Rules", "value": str(len(capped_rules))},
        {
            "label": "Median Annual Fee",
            "value": _format_inr(median_af) if median_af is not None else "Not disclosed",
        },
    ]

    takeaways = [
        (
            f"The catalog tracks {len(pool)} cashback and online-shopping {_plural(len(pool), 'card')}, "
            f"of which {len(structured_cb)} carry structured cashback rate rules and "
            f"{len(capped_card_ids)} publish explicit numeric monthly or statement-cycle caps."
        ),
        (
            (
                f"Headline cashback percentages stop earning once you hit a card's monthly or "
                f"statement-cycle cap—for instance, {_display_name(capped_rules[0]['card'])} caps "
                f"{_format_pct(capped_rules[0]['rate'])} on {capped_rules[0]['spend_category']} at "
                f"{_format_inr(capped_rules[0]['cap_value'])} per {capped_rules[0]['cap_period']}"
                + (
                    f" (maxing out at {_format_inr(capped_rules[0]['spend_ceiling'])} spend per {capped_rules[0]['cap_period']})."
                    if capped_rules[0]["spend_ceiling"] is not None
                    else "."
                )
            )
            if capped_rules
            else "Always divide a card's monthly or statement-cycle cashback cap by its percentage rate to find your real monthly spend ceiling."
        ),
        (
            f"Across {excl_disclosing} {excl_scope} disclosing exclusions, "
            + _join_readable([f"{_exclusion_label(k)} ({v})" for k, v in top_excl[:4]])
            + " are the spend categories most commonly blocked from earning cashback."
            if top_excl
            else "Verify excluded merchant categories (fuel, rent, EMI, wallet loads, and government payments) before routing big bills onto a cashback card."
        ),
    ]

    cap_paragraphs: list[str] = [
        (
            "A 5% or 10% cashback headline only applies up to the card's monthly or statement-cycle "
            "cap. Divide the rupee cap by the cashback rate to see the exact monthly spend ceiling "
            "beyond which your effective return drops sharply."
        )
    ]
    if capped_rules:
        examples = []
        seen_example_keys: set[tuple[str, str]] = set()
        for item in capped_rules:
            key = (str(item["card"].get("card_id")), item["spend_category"])
            if key in seen_example_keys:
                continue
            seen_example_keys.add(key)
            rate_label = (
                _format_pct(item["rate"])
                if item["unit"] == "percent" and item["rate"] is not None
                else (str(_clean_number(item["rate"])) if item["rate"] is not None else "structured")
            )
            ceiling_clause = (
                f", which maxes out at {_format_inr(item['spend_ceiling'])} spend"
                if item["spend_ceiling"] is not None
                else ""
            )
            examples.append(
                f"{_display_name(item['card'])} ({rate_label} on {item['spend_category']}, capped at "
                f"{_format_inr(item['cap_value'])} per {item['cap_period']}{ceiling_clause})"
            )
            if len(examples) >= 4:
                break
        cap_paragraphs.append(
            f"Verified structured caps in this dataset include {_join_readable(examples)}."
        )
    elif all_capped_rules:
        cap_paragraphs.append(
            f"While {len(all_capped_rules)} structured reward cap {_plural(len(all_capped_rules), 'rule')} "
            f"exist across the wider catalog, none are attached directly to cashback rules in this snapshot."
        )
    else:
        cap_paragraphs.append(
            "No numeric monthly_cap or statement_cycle_cap fields are populated in this snapshot; "
            "review issuer reward notes and MITC PDFs for billing-cycle ceilings."
        )

    excl_paragraphs: list[str] = []
    if top_excl:
        excl_text = _join_readable(
            [f"{_exclusion_label(k)} ({v} {_plural(v, 'card')})" for k, v in top_excl]
        )
        excl_paragraphs.append(
            f"Merchant category exclusions quietly shrink real-world cashback yields. Across the "
            f"{excl_disclosing} {excl_scope} with verified exclusion disclosures, the top blocked "
            f"categories are {excl_text}."
        )
    else:
        excl_paragraphs.append(
            "No structured reward_exclusions are populated in this dataset snapshot."
        )
    if selected:
        excl_paragraphs.append(
            f"Top dynamically ranked cashback picks in this catalog include "
            f"{_join_readable([_display_name(c) for c in selected[:4]])}. Match your dominant "
            f"monthly spend category against both the cap and the exclusion list before choosing."
        )

    featured = []
    for card in selected:
        parts = []
        brief = _best_reward_brief(card, prefer_cashback=True)
        if brief:
            parts.append(brief)
        af = _to_float(card.get("annual_fee"))
        if _is_lifetime_free(card):
            parts.append("Lifetime Free (₹0)")
        elif af is not None:
            waiver = _to_float(card.get("annual_fee_waiver_spend"))
            if waiver is not None and waiver > 0:
                parts.append(f"{_format_inr(af)} fee (waived at {_format_inr(waiver)})")
            else:
                parts.append(f"Annual fee {_format_inr(af)}")
        else:
            parts.append("Annual fee not disclosed")
        excls = _card_exclusions(card)
        if excls:
            shown = ", ".join(_exclusion_label(e) for e in excls[:3])
            parts.append(f"Excludes {shown}")
        featured.append(_featured_card(card, " · ".join(parts[:3])))

    return _finalize_article(
        slug="cashback-cards-caps-and-exclusions",
        category="Cashback",
        eyebrow="Cashback Mechanics",
        title=f"Cashback Credit Cards: Caps, Exclusions & {len(pool)} Verified Options",
        subtitle=(
            "How monthly caps, statement-cycle ceilings, and excluded merchant categories decide "
            "your actual cashback yield across India's top online shopping cards."
        ),
        published_at=published_at,
        accent="linear-gradient(135deg, #6d1f16 0%, #c85a17 100%)",
        stats=stats,
        key_takeaways=takeaways,
        sections=[
            {"heading": "Monthly & Statement-Cycle Caps Explained", "paragraphs": cap_paragraphs},
            {"heading": "Exclusions That Quietly Shrink Real Returns", "paragraphs": excl_paragraphs},
        ],
        featured_cards=featured,
    )


# ---------------------------------------------------------------------------
# Public Orchestration & CLI
# ---------------------------------------------------------------------------

def generate_insights(
    cards: list[dict[str, Any]],
    changelog: dict[str, Any] | list[dict[str, Any]] | None = None,
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Generate the 6 data-backed editorial insight articles from ``cards``."""
    normalized_cards = [c for c in (cards or []) if isinstance(c, dict)]
    events = _extract_changelog_events(changelog)
    timestamp = generated_at or _utc_now()
    published_at = timestamp[:10]

    articles = [
        _build_market_snapshot(normalized_cards, events, published_at),
        _build_lifetime_free(normalized_cards, published_at),
        _build_rupay_upi(normalized_cards, published_at),
        _build_low_forex(normalized_cards, published_at),
        _build_lounge_reality_check(normalized_cards, published_at),
        _build_cashback_caps(normalized_cards, published_at),
    ]

    return {
        "generated_at": timestamp,
        "total_cards": len(normalized_cards),
        "articles": articles,
    }


def load_cards(path: str | Path) -> list[dict[str, Any]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Expected a JSON list of cards in {path}")
    return [item for item in raw if isinstance(item, dict)]


def load_changelog(path: str | Path | None) -> dict[str, Any]:
    if path is None:
        return {"generated_at": None, "total_cards": None, "events": []}
    changelog_path = Path(path)
    if not changelog_path.exists():
        return {"generated_at": None, "total_cards": None, "events": []}
    raw = json.loads(changelog_path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return {"generated_at": None, "total_cards": None, "events": list(raw)}
    if not isinstance(raw, dict):
        raise ValueError(f"Unexpected changelog format in {changelog_path}")
    events = raw.get("events")
    return {
        "generated_at": raw.get("generated_at"),
        "total_cards": raw.get("total_cards"),
        "events": list(events) if isinstance(events, list) else [],
    }


def write_insights(
    input_path: str | Path,
    output_path: str | Path,
    changelog_path: str | Path | None = None,
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    cards = load_cards(input_path)
    changelog = load_changelog(changelog_path)
    payload = generate_insights(cards, changelog=changelog, generated_at=generated_at)

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate data-backed editorial insights JSON from cards.json."
    )
    parser.add_argument(
        "--input",
        default=str(DEFAULT_INPUT_PATH),
        help="Path to cards.json catalog (default: data/cards.json).",
    )
    parser.add_argument(
        "--changelog",
        default=str(DEFAULT_CHANGELOG_PATH),
        help="Optional path to changelog.json (default: docs/data/changelog.json).",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Path to write insights.json (default: docs/data/insights.json).",
    )
    args = parser.parse_args(argv)

    payload = write_insights(
        input_path=args.input,
        output_path=args.output,
        changelog_path=args.changelog,
    )
    print(
        f"Generated {len(payload['articles'])} insight articles from "
        f"{payload['total_cards']} cards -> {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
