import argparse
from datetime import datetime, timezone
import heapq
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
from itertools import combinations
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CARDS_PATH = ROOT / "data" / "cards.json"
DEFAULT_CHANGELOG_PATH = ROOT / "docs" / "data" / "changelog.json"
DEFAULT_TRANSFERS_PATH = ROOT / "docs" / "data" / "transfers.json"
FALLBACK_TRANSFERS_PATH = ROOT / "data" / "transfers.json"
REVIEW_UI_PATH = Path(__file__).resolve().parent / "review_ui.html"
DEFAULT_CACHE_SECONDS = 300.0
MAX_STACK_CANDIDATES = 24
MAX_REQUEST_BODY_BYTES = 1_048_576

_ENV_LOCK = threading.Lock()

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
}

SPEND_CATEGORIES = ("online", "upi", "dining", "travel", "fuel", "utilities", "forex")

CATEGORY_KEYWORDS = {
    "online": ("online", "e-commerce", "ecommerce", "amazon", "flipkart", "shopping", "paytm"),
    "upi": ("upi", "scan & pay", "scan and pay", "rupay"),
    "dining": ("dining", "food", "restaurant", "swiggy", "zomato", "grocery", "groceries"),
    "travel": ("travel", "flight", "airline", "hotel", "makemytrip", "uber", "railway", "commute"),
    "fuel": ("fuel", "petrol", "diesel", "hpcl", "bpcl", "iocl"),
    "utilities": ("utility", "utilities", "electricity", "telecom", "bill", "water", "gas", "broadband"),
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

POINTS_PER_INR_RE = re.compile(r"points\s+per\s+(?:inr|rs\.?|₹)\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _parse_bool(raw):
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes"):
        return True
    if text in ("0", "false", "no"):
        return False
    raise ValueError(f"invalid boolean value: {raw!r}")


def _parse_float(raw, name, minimum=None):
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid numeric value for {name}: {raw!r}") from exc
    if minimum is not None and val < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return val


def _parse_int(raw, name, minimum=None, maximum=None):
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid integer value for {name}: {raw!r}") from exc
    if minimum is not None and val < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and val > maximum:
        val = maximum
    return val


def _total_lounge_visits(card):
    dom = card.get("domestic_lounge_visits")
    intl = card.get("international_lounge_visits")
    if dom is None and intl is None:
        return None
    return (int(dom) if dom is not None else 0) + (int(intl) if intl is not None else 0)


def _card_search_blob(card):
    parts = [
        card.get("card_name") or "",
        card.get("issuer") or "",
        " ".join(str(x) for x in _as_list(card.get("card_category"))),
        " ".join(str(x) for x in _as_list(card.get("card_network"))),
        " ".join(str(x) for x in (card.get("welcome_benefits") or [])),
        " ".join(str(x) for x in (card.get("milestone_benefits") or [])),
    ]
    for benefit in card.get("benefits") or []:
        if isinstance(benefit, dict):
            parts.append(str(benefit.get("benefit_description") or ""))
    return " ".join(parts).lower()


def _check_eligibility(card, monthly_income=None, employment_type=None, age=None):
    """Evaluate card eligibility against known rules without guessing unknown constraints."""
    if monthly_income is None and employment_type is None and age is None:
        return {"status": "unknown", "reasons": []}

    norm_emp = None
    if employment_type is not None:
        norm_emp = str(employment_type).strip().lower().replace(" ", "-")

    rules = list(card.get("eligibility_rules") or [])
    if not rules:
        top_rule = {
            "employment_type": card.get("employment_type"),
            "minimum_monthly_salary": card.get("minimum_monthly_salary"),
            "minimum_annual_income": card.get("minimum_annual_income"),
            "minimum_age": card.get("minimum_age"),
            "maximum_age": card.get("maximum_age"),
        }
        if any(v is not None for v in top_rule.values()):
            rules = [top_rule]

    if not rules:
        return {"status": "unknown", "reasons": []}

    annual_income = monthly_income * 12.0 if monthly_income is not None else None

    applicable_rules = rules
    if norm_emp is not None:
        matching = [
            r
            for r in rules
            if r.get("employment_type") is None
            or str(r.get("employment_type")).strip().lower().replace(" ", "-") == norm_emp
        ]
        if not matching:
            allowed = sorted({str(r.get("employment_type")) for r in rules if r.get("employment_type")})
            return {
                "status": "ineligible",
                "reasons": [f"employment_type {norm_emp} not in allowed types ({', '.join(allowed)})"],
            }
        applicable_rules = matching

    rule_failures = []
    any_checked = False
    for rule in applicable_rules:
        reasons = []
        checked = False
        min_sal = rule.get("minimum_monthly_salary")
        min_ann = rule.get("minimum_annual_income")
        min_age = rule.get("minimum_age")
        max_age = rule.get("maximum_age")

        if monthly_income is not None:
            if min_sal is not None:
                checked = True
                if monthly_income < float(min_sal):
                    reasons.append(f"monthly_income ₹{monthly_income:,.0f} < minimum ₹{float(min_sal):,.0f}")
            elif min_ann is not None:
                checked = True
                if annual_income < float(min_ann):
                    reasons.append(f"annual_income ₹{annual_income:,.0f} < minimum ₹{float(min_ann):,.0f}")

        if age is not None:
            if min_age is not None:
                checked = True
                if age < int(min_age):
                    reasons.append(f"age {age} < minimum_age {int(min_age)}")
            if max_age is not None:
                checked = True
                if age > int(max_age):
                    reasons.append(f"age {age} > maximum_age {int(max_age)}")

        if checked:
            any_checked = True
        if not reasons:
            return {"status": "eligible" if checked else "unknown", "reasons": []}
        rule_failures.append(reasons)

    if not any_checked:
        return {"status": "unknown", "reasons": []}
    return {"status": "ineligible", "reasons": rule_failures[0]}


def _rule_effective_rate(rule, point_value_inr, assumptions):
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
    if match:
        denom = float(match.group(1))
        if denom <= 0:
            return 0.0
        if point_value_inr is not None:
            return (rate * float(point_value_inr)) / denom
        assumptions.add("reward_point_value_inr unknown; assumed ₹0.25 per point for points valuation")
        return (rate * 0.25) / denom

    return 0.0


def _rule_matches_category(rule, category):
    text = f"{rule.get('spend_category') or ''} {rule.get('evidence') or ''}".lower()
    keywords = CATEGORY_KEYWORDS.get(category, ())
    return any(kw in text for kw in keywords)


def _rule_is_general(rule):
    spend_cat = (rule.get("spend_category") or "").strip().lower()
    text = f"{spend_cat} {rule.get('evidence') or ''}".lower()
    if not spend_cat:
        if any(
            kw in text
            for cat_kws in CATEGORY_KEYWORDS.values()
            for kw in cat_kws
        ):
            return False
        return True
    general_markers = ("all spend", "all other", "all eligible", "all retail", "all transaction", "every other", "retail categories")
    return any(marker in spend_cat for marker in general_markers)


def _is_excluded(card, category):
    exclusions = {str(x).strip().lower() for x in (card.get("reward_exclusions") or [])}
    return any(alias in exclusions for alias in EXCLUSION_ALIASES.get(category, ()))


def _supports_upi(card):
    if card.get("upi_enabled"):
        return True
    networks = [str(n).lower() for n in _as_list(card.get("card_network"))]
    return any("rupay" in n for n in networks)


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _normalize_card(card):
    normalized = dict(card)
    for ts_field in ("extracted_at", "last_fetched_at", "last_verified_at"):
        val = normalized.get(ts_field)
        if isinstance(val, datetime):
            normalized[ts_field] = val.isoformat()
    return normalized


def _prepare_card_metrics(card, monthly_spends, eligibility):
    point_value = card.get("reward_point_value_inr")
    rewards = list(card.get("rewards") or [])
    supports_upi = _supports_upi(card)
    exclusions = {str(x).strip().lower() for x in (card.get("reward_exclusions") or [])}

    prepared_rules = []
    for rule in rewards:
        rule_assumptions = set()
        eff_rate = _rule_effective_rate(rule, point_value, rule_assumptions)
        if eff_rate <= 0:
            continue
        text = f"{rule.get('spend_category') or ''} {rule.get('evidence') or ''}".lower()
        cap_raw = rule.get("monthly_cap") or rule.get("statement_cycle_cap")
        cap = float(cap_raw) if cap_raw is not None else None
        prepared_rules.append(
            (
                text,
                _rule_is_general(rule),
                eff_rate,
                cap,
                tuple(sorted(rule_assumptions)),
            )
        )

    category_rewards_inr = {}
    category_assumptions = {}
    all_rule_assumptions = set()

    for cat in SPEND_CATEGORIES:
        monthly_amt = monthly_spends[cat]
        if monthly_amt <= 0 or (cat == "upi" and not supports_upi):
            category_rewards_inr[cat] = 0.0
            category_assumptions[cat] = ()
            continue

        best_annual = 0.0
        best_assumptions = ()
        excluded = any(alias in exclusions for alias in EXCLUSION_ALIASES.get(cat, ()))
        keywords = CATEGORY_KEYWORDS.get(cat, ())

        for text, is_general, eff_rate, cap, rule_assumptions in prepared_rules:
            specific = any(kw in text for kw in keywords)
            general = (not specific) and (not excluded) and is_general
            if not (specific or general):
                continue
            if rule_assumptions:
                all_rule_assumptions.update(rule_assumptions)
            monthly_reward = monthly_amt * eff_rate
            if cap is not None and monthly_reward > cap:
                monthly_reward = cap
            annual_reward = monthly_reward * 12.0
            if annual_reward > best_annual:
                best_annual = annual_reward
                best_assumptions = rule_assumptions

        category_rewards_inr[cat] = round(best_annual, 2)
        category_assumptions[cat] = best_assumptions

    fuel_waiver_inr = 0.0
    if monthly_spends["fuel"] > 0 and card.get("fuel_surcharge_waiver_pct") is not None:
        waiver_pct = float(card["fuel_surcharge_waiver_pct"]) / 100.0
        monthly_waiver = monthly_spends["fuel"] * waiver_pct
        cap = card.get("fuel_surcharge_waiver_cap")
        if cap is not None:
            monthly_waiver = min(monthly_waiver, float(cap))
        fuel_waiver_inr = round(monthly_waiver * 12.0, 2)

    annual_forex = monthly_spends["forex"] * 12.0
    forex_cost_inr = 0.0
    forex_known = True
    if annual_forex > 0:
        if card.get("forex_markup_pct") is not None:
            forex_cost_inr = round(annual_forex * (float(card["forex_markup_pct"]) / 100.0), 2)
        else:
            forex_known = False
            forex_cost_inr = None

    raw_annual_fee = float(card["annual_fee"]) if card.get("annual_fee") is not None else None
    waiver_spend = (
        float(card["annual_fee_waiver_spend"])
        if card.get("annual_fee_waiver_spend") is not None
        else None
    )

    return {
        "card_id": card.get("card_id"),
        "issuer": card.get("issuer"),
        "card_name": card.get("card_name"),
        "official_url": card.get("official_url"),
        "eligibility": eligibility,
        "completeness": float(card.get("completeness") or 0.0),
        "supports_upi": supports_upi,
        "raw_annual_fee": raw_annual_fee,
        "waiver_spend": waiver_spend,
        "has_fee_waiver": bool(raw_annual_fee and raw_annual_fee > 0 and waiver_spend is not None),
        "category_rewards_inr": category_rewards_inr,
        "category_assumptions": category_assumptions,
        "all_rule_assumptions": all_rule_assumptions,
        "fuel_waiver_inr": fuel_waiver_inr,
        "forex_cost_inr": forex_cost_inr,
        "forex_known": forex_known,
    }


def _score_card_from_metrics(metrics, monthly_spends):
    assumptions = set(metrics["all_rule_assumptions"])
    if not metrics["forex_known"]:
        assumptions.add("forex_markup_pct unknown; forex markup cost omitted from net value")

    total_annual_spend = sum(monthly_spends.values()) * 12.0
    raw_annual_fee = metrics["raw_annual_fee"]
    waiver_spend = metrics["waiver_spend"]
    fee_waived = False
    if raw_annual_fee is not None:
        if waiver_spend is not None and total_annual_spend >= waiver_spend:
            effective_annual_fee = 0.0
            fee_waived = True
        else:
            effective_annual_fee = raw_annual_fee
    else:
        effective_annual_fee = None
        assumptions.add("annual_fee unknown; annual fee not deducted from net value")

    gross_rewards_inr = round(
        sum(metrics["category_rewards_inr"].values()) + metrics["fuel_waiver_inr"],
        2,
    )
    net_annual_value_inr = round(
        gross_rewards_inr - (effective_annual_fee or 0.0) - (metrics["forex_cost_inr"] or 0.0),
        2,
    )

    return {
        "card_id": metrics["card_id"],
        "issuer": metrics["issuer"],
        "card_name": metrics["card_name"],
        "official_url": metrics["official_url"],
        "annual_fee": raw_annual_fee,
        "effective_annual_fee": effective_annual_fee,
        "fee_waived": fee_waived,
        "gross_rewards_inr": gross_rewards_inr,
        "fuel_waiver_inr": metrics["fuel_waiver_inr"],
        "forex_cost_inr": metrics["forex_cost_inr"],
        "forex_markup_known": metrics["forex_known"],
        "net_annual_value_inr": net_annual_value_inr,
        "eligibility": metrics["eligibility"],
        "breakdown": {
            "category_rewards_inr": dict(metrics["category_rewards_inr"]),
            "assumptions": sorted(assumptions),
        },
        "_sort_completeness": metrics["completeness"],
    }


def _score_card(card, monthly_spends, eligibility):
    return _score_card_from_metrics(_prepare_card_metrics(card, monthly_spends, eligibility), monthly_spends)


def _category_gross_value(metrics, cat):
    rew = metrics["category_rewards_inr"][cat]
    if cat == "fuel":
        return round(rew + metrics["fuel_waiver_inr"], 2)
    if cat == "forex":
        return round(rew - (metrics["forex_cost_inr"] or 0.0), 2)
    return rew


def _select_stack_candidates(scored_pairs, monthly_spends, active_cats, max_candidates=MAX_STACK_CANDIDATES):
    """Select a diverse top candidate pool combining overall winners and per-category specialists."""
    if len(scored_pairs) <= max_candidates:
        return [metrics for metrics, _ in scored_pairs]

    selected = []
    seen_indices = set()

    def _add(idx):
        if idx not in seen_indices and len(selected) < max_candidates:
            seen_indices.add(idx)
            selected.append(scored_pairs[idx][0])

    # Always keep the top overall single-card contenders.
    for idx in range(min(8, len(scored_pairs))):
        _add(idx)

    # For each active category, rank specialists both net-of-fee and gross.
    cat_net_ranks = []
    cat_gross_ranks = []
    for cat in active_cats:
        cat_annual_spend = monthly_spends[cat] * 12.0

        def _net_key(idx, _cat=cat, _spend=cat_annual_spend):
            m = scored_pairs[idx][0]
            val = _category_gross_value(m, _cat)
            rf = m["raw_annual_fee"]
            ws = m["waiver_spend"]
            eff_fee = 0.0 if (rf is None or (ws is not None and _spend >= ws)) else rf
            net_val = round(val - eff_fee, 2)
            if _cat == "forex":
                return (m["forex_known"], net_val, rf is not None, m["completeness"], -idx)
            if _cat == "upi":
                return (m["supports_upi"], net_val, rf is not None, m["completeness"], -idx)
            return (net_val, rf is not None, m["completeness"], -idx)

        def _gross_key(idx, _cat=cat):
            m = scored_pairs[idx][0]
            val = _category_gross_value(m, _cat)
            if _cat == "forex":
                return (m["forex_known"], val, m["raw_annual_fee"] is not None, m["completeness"], -idx)
            if _cat == "upi":
                return (m["supports_upi"], val, m["raw_annual_fee"] is not None, m["completeness"], -idx)
            return (val, m["raw_annual_fee"] is not None, m["completeness"], -idx)

        indices = range(len(scored_pairs))
        cat_net_ranks.append(heapq.nlargest(3, indices, key=_net_key))
        cat_gross_ranks.append(heapq.nlargest(3, indices, key=_gross_key))

    for depth in range(3):
        for ranked in cat_net_ranks:
            if depth < len(ranked):
                _add(ranked[depth])
        for ranked in cat_gross_ranks:
            if depth < len(ranked):
                _add(ranked[depth])
        if len(selected) >= max_candidates:
            break

    for idx in range(len(scored_pairs)):
        if len(selected) >= max_candidates:
            break
        _add(idx)

    return selected


def _optimize_wallet_stacks(scored_pairs, monthly_spends, max_cards=3, top=5):
    """Compute optimal 2-card and 3-card wallet stacks across the user's monthly spend mix."""
    if not scored_pairs:
        return {
            "candidate_pool_size": 0,
            "best_single_card": None,
            "best_2_card_stack": None,
            "best_3_card_stack": None,
            "stacks": [],
            "stacks_by_size": {"2": [], **({"3": []} if max_cards >= 3 else {})},
        }

    best_single_clean = dict(scored_pairs[0][1])
    best_single_clean.pop("_sort_completeness", None)
    best_single_net = best_single_clean["net_annual_value_inr"]

    active_cats = tuple(cat for cat in SPEND_CATEGORIES if monthly_spends[cat] > 0)
    annual_spends = tuple(monthly_spends[cat] * 12.0 for cat in active_cats)
    num_active = len(active_cats)
    fuel_idx = active_cats.index("fuel") if "fuel" in active_cats else -1
    forex_idx = active_cats.index("forex") if "forex" in active_cats else -1

    pool = _select_stack_candidates(scored_pairs, monthly_spends, active_cats, MAX_STACK_CANDIDATES)
    pool_size = len(pool)

    # Precompute compact per-candidate arrays for fast inner-loop combination scoring.
    cat_keys = []
    cat_rews = []
    raw_fees = []
    waivers = []
    fuel_waivers = []
    forex_costs = []
    forex_knowns = []
    comps = []
    for i, m in enumerate(pool):
        keys_i = []
        rews_i = []
        for cat in active_cats:
            rew = m["category_rewards_inr"][cat]
            rews_i.append(rew)
            if cat == "fuel":
                keys_i.append((round(rew + m["fuel_waiver_inr"], 2), m["has_fee_waiver"], m["completeness"], -i))
            elif cat == "forex":
                net_fx = round(rew - (m["forex_cost_inr"] or 0.0), 2)
                keys_i.append((m["forex_known"], net_fx, rew, m["has_fee_waiver"], m["completeness"], -i))
            elif cat == "upi":
                keys_i.append((m["supports_upi"], rew, m["has_fee_waiver"], m["completeness"], -i))
            else:
                keys_i.append((rew, m["has_fee_waiver"], m["completeness"], -i))
        cat_keys.append(tuple(keys_i))
        cat_rews.append(tuple(rews_i))
        raw_fees.append(m["raw_annual_fee"])
        waivers.append(m["waiver_spend"])
        fuel_waivers.append(m["fuel_waiver_inr"])
        forex_costs.append(m["forex_cost_inr"])
        forex_knowns.append(m["forex_known"])
        comps.append(m["completeness"])

    # Convert per-category tuple keys into dense integer ranks for fast O(1) int comparisons.
    cat_ranks = [[0] * num_active for _ in range(pool_size)]
    for j in range(num_active):
        order = sorted(range(pool_size), key=lambda idx: cat_keys[idx][j])
        for rank, idx in enumerate(order):
            cat_ranks[idx][j] = rank
    cat_ranks = [tuple(row) for row in cat_ranks]

    def _top_2_combos():
        if pool_size < 2:
            return []
        scored = []
        for a, b in combinations(range(pool_size), 2):
            rk_a = cat_ranks[a]
            rk_b = cat_ranks[b]
            rw_a = cat_rews[a]
            rw_b = cat_rews[b]
            sp_a = 0.0
            sp_b = 0.0
            gross = 0.0
            fuel_w = 0.0
            fx_cost = 0.0
            fx_known = True
            used_a = 0
            used_b = 0

            for j in range(num_active):
                if rk_a[j] > rk_b[j]:
                    sp_a += annual_spends[j]
                    gross += rw_a[j]
                    used_a = 1
                    if j == fuel_idx:
                        fuel_w = fuel_waivers[a]
                    elif j == forex_idx:
                        fx_cost = forex_costs[a]
                        fx_known = forex_knowns[a]
                else:
                    sp_b += annual_spends[j]
                    gross += rw_b[j]
                    used_b = 1
                    if j == fuel_idx:
                        fuel_w = fuel_waivers[b]
                    elif j == forex_idx:
                        fx_cost = forex_costs[b]
                        fx_known = forex_knowns[b]

            known_fees = 0.0
            all_fees_known = True
            rf_a = raw_fees[a]
            if rf_a is None:
                all_fees_known = False
            else:
                ws_a = waivers[a]
                if ws_a is None or sp_a < ws_a:
                    known_fees += rf_a
            rf_b = raw_fees[b]
            if rf_b is None:
                all_fees_known = False
            else:
                ws_b = waivers[b]
                if ws_b is None or sp_b < ws_b:
                    known_fees += rf_b

            net_val = round(gross + fuel_w - known_fees - (fx_cost or 0.0), 2)
            scored.append((net_val, all_fees_known, fx_known, used_a + used_b, (comps[a] + comps[b]) * 0.5, (a, b)))
        best = heapq.nlargest(top, scored, key=lambda row: row[:5])
        return [_materialize_stack(row[5]) for row in best]

    def _top_3_combos():
        if pool_size < 3:
            return []
        scored = []
        for a, b, c in combinations(range(pool_size), 3):
            rk_a = cat_ranks[a]
            rk_b = cat_ranks[b]
            rk_c = cat_ranks[c]
            rw_a = cat_rews[a]
            rw_b = cat_rews[b]
            rw_c = cat_rews[c]
            sp_a = 0.0
            sp_b = 0.0
            sp_c = 0.0
            gross = 0.0
            fuel_w = 0.0
            fx_cost = 0.0
            fx_known = True
            used_a = 0
            used_b = 0
            used_c = 0

            for j in range(num_active):
                ra = rk_a[j]
                rb = rk_b[j]
                rc = rk_c[j]
                if ra > rb:
                    if ra > rc:
                        sp_a += annual_spends[j]
                        gross += rw_a[j]
                        used_a = 1
                        if j == fuel_idx:
                            fuel_w = fuel_waivers[a]
                        elif j == forex_idx:
                            fx_cost = forex_costs[a]
                            fx_known = forex_knowns[a]
                    else:
                        sp_c += annual_spends[j]
                        gross += rw_c[j]
                        used_c = 1
                        if j == fuel_idx:
                            fuel_w = fuel_waivers[c]
                        elif j == forex_idx:
                            fx_cost = forex_costs[c]
                            fx_known = forex_knowns[c]
                elif rb > rc:
                    sp_b += annual_spends[j]
                    gross += rw_b[j]
                    used_b = 1
                    if j == fuel_idx:
                        fuel_w = fuel_waivers[b]
                    elif j == forex_idx:
                        fx_cost = forex_costs[b]
                        fx_known = forex_knowns[b]
                else:
                    sp_c += annual_spends[j]
                    gross += rw_c[j]
                    used_c = 1
                    if j == fuel_idx:
                        fuel_w = fuel_waivers[c]
                    elif j == forex_idx:
                        fx_cost = forex_costs[c]
                        fx_known = forex_knowns[c]

            known_fees = 0.0
            all_fees_known = True
            rf_a = raw_fees[a]
            if rf_a is None:
                all_fees_known = False
            else:
                ws_a = waivers[a]
                if ws_a is None or sp_a < ws_a:
                    known_fees += rf_a
            rf_b = raw_fees[b]
            if rf_b is None:
                all_fees_known = False
            else:
                ws_b = waivers[b]
                if ws_b is None or sp_b < ws_b:
                    known_fees += rf_b
            rf_c = raw_fees[c]
            if rf_c is None:
                all_fees_known = False
            else:
                ws_c = waivers[c]
                if ws_c is None or sp_c < ws_c:
                    known_fees += rf_c

            net_val = round(gross + fuel_w - known_fees - (fx_cost or 0.0), 2)
            scored.append(
                (
                    net_val,
                    all_fees_known,
                    fx_known,
                    used_a + used_b + used_c,
                    (comps[a] + comps[b] + comps[c]) / 3.0,
                    (a, b, c),
                )
            )
        best = heapq.nlargest(top, scored, key=lambda row: row[:5])
        return [_materialize_stack(row[5]) for row in best]

    def _materialize_stack(indices):
        k = len(indices)
        assigned_cats = [[] for _ in range(k)]
        assigned_spends = [0.0] * k
        assigned_cat_rews = [0.0] * k
        assigned_fuel_w = [0.0] * k
        assigned_fx_cost = [0.0] * k
        category_assignments = {}
        assumptions = set()

        total_cat_rewards = 0.0
        total_fuel_waiver = 0.0
        stack_fx_cost = 0.0
        stack_fx_known = True

        for j, cat in enumerate(active_cats):
            best_pos = 0
            best_key = cat_keys[indices[0]][j]
            for pos in range(1, k):
                cand_key = cat_keys[indices[pos]][j]
                if cand_key > best_key:
                    best_key = cand_key
                    best_pos = pos
            winner_idx = indices[best_pos]
            winner_m = pool[winner_idx]
            rew = cat_rews[winner_idx][j]
            spend = annual_spends[j]

            assigned_cats[best_pos].append(cat)
            assigned_spends[best_pos] += spend
            assigned_cat_rews[best_pos] += rew
            total_cat_rewards += rew
            assumptions.update(winner_m["category_assumptions"][cat])

            cat_fw = 0.0
            cat_fx = 0.0
            if j == fuel_idx:
                cat_fw = fuel_waivers[winner_idx]
                assigned_fuel_w[best_pos] = cat_fw
                total_fuel_waiver = cat_fw
            elif j == forex_idx:
                cat_fx = forex_costs[winner_idx]
                stack_fx_cost = cat_fx
                stack_fx_known = forex_knowns[winner_idx]
                assigned_fx_cost[best_pos] = cat_fx
                if not stack_fx_known:
                    assumptions.add("forex_markup_pct unknown; forex markup cost omitted from net value")

            category_assignments[cat] = {
                "card_id": winner_m["card_id"],
                "card_name": winner_m["card_name"],
                "annual_spend_inr": round(spend, 2),
                "annual_reward_inr": round(rew, 2),
                "fuel_waiver_inr": round(cat_fw, 2),
                "forex_cost_inr": cat_fx,
            }

        card_entries = []
        known_fees = 0.0
        all_fees_known = True
        comp_sum = 0.0
        for pos in range(k):
            idx = indices[pos]
            m = pool[idx]
            comp_sum += m["completeness"]
            rf = m["raw_annual_fee"]
            ws = m["waiver_spend"]
            fee_waived = False
            if rf is not None:
                if ws is not None and assigned_spends[pos] >= ws:
                    eff_fee = 0.0
                    fee_waived = True
                else:
                    eff_fee = rf
                    known_fees += rf
            else:
                eff_fee = None
                all_fees_known = False
                assumptions.add("annual_fee unknown; annual fee not deducted from net value")

            card_entries.append(
                {
                    "card_id": m["card_id"],
                    "issuer": m["issuer"],
                    "card_name": m["card_name"],
                    "official_url": m["official_url"],
                    "annual_fee": rf,
                    "effective_annual_fee": eff_fee,
                    "fee_waived": fee_waived,
                    "annual_fee_waiver_spend": ws,
                    "assigned_categories": assigned_cats[pos],
                    "assigned_annual_spend_inr": round(assigned_spends[pos], 2),
                    "assigned_rewards_inr": round(assigned_cat_rews[pos] + assigned_fuel_w[pos], 2),
                    "fuel_waiver_inr": round(assigned_fuel_w[pos], 2),
                    "forex_cost_inr": assigned_fx_cost[pos],
                    "eligibility": m["eligibility"],
                }
            )

        card_entries.sort(
            key=lambda c: (c["assigned_rewards_inr"], c["assigned_annual_spend_inr"], c["card_name"] or ""),
            reverse=True,
        )

        gross_rewards_inr = round(total_cat_rewards + total_fuel_waiver, 2)
        combined_annual_fee_inr = round(known_fees, 2) if all_fees_known else None
        net_annual_value_inr = round(gross_rewards_inr - known_fees - (stack_fx_cost or 0.0), 2)

        return {
            "stack_size": k,
            "card_ids": [c["card_id"] for c in card_entries],
            "cards": card_entries,
            "category_assignments": category_assignments,
            "gross_rewards_inr": gross_rewards_inr,
            "fuel_waiver_inr": round(total_fuel_waiver, 2),
            "forex_cost_inr": stack_fx_cost,
            "forex_markup_known": stack_fx_known,
            "combined_annual_fee_inr": combined_annual_fee_inr,
            "all_annual_fees_known": all_fees_known,
            "net_annual_value_inr": net_annual_value_inr,
            "best_single_net_annual_value_inr": best_single_net,
            "extra_value_vs_best_single_inr": round(net_annual_value_inr - best_single_net, 2),
            "assumptions": sorted(assumptions),
            "_sort_avg_comp": comp_sum / k,
        }

    top_2_raw = _top_2_combos()
    top_3_raw = _top_3_combos() if max_cards >= 3 else []

    combined_raw = list(top_2_raw) + list(top_3_raw)
    combined_raw.sort(
        key=lambda item: (
            item["net_annual_value_inr"],
            item["all_annual_fees_known"],
            item["forex_markup_known"],
            -item["stack_size"],
            item["_sort_avg_comp"],
            tuple(str(cid or "") for cid in item["card_ids"]),
        ),
        reverse=True,
    )

    def _clean(items):
        cleaned = []
        for item in items:
            copy = dict(item)
            copy.pop("_sort_avg_comp", None)
            cleaned.append(copy)
        return cleaned

    top_2 = _clean(top_2_raw)
    top_3 = _clean(top_3_raw)
    merged_top = _clean(combined_raw[:top])

    stacks_by_size = {"2": top_2}
    if max_cards >= 3:
        stacks_by_size["3"] = top_3

    return {
        "candidate_pool_size": pool_size,
        "best_single_card": best_single_clean,
        "best_2_card_stack": top_2[0] if top_2 else None,
        "best_3_card_stack": top_3[0] if (max_cards >= 3 and top_3) else None,
        "stacks": merged_top,
        "stacks_by_size": stacks_by_size,
    }


TRANSFER_PARTNER_PATTERNS = (
    ("Air India Maharaja Club", "airline", re.compile(r"\b(?:air\s*india|maharaja\s*(?:club|points?))\b", re.IGNORECASE)),
    ("Singapore Airlines KrisFlyer", "airline", re.compile(r"\b(?:krisflyer|singapore\s*airlines?)\b", re.IGNORECASE)),
    ("IndiGo BluChip", "airline", re.compile(r"\b(?:indigo|bluchip|6e\s*rewards?)\b", re.IGNORECASE)),
    ("Emirates Skywards", "airline", re.compile(r"\b(?:emirates(?:\s*skywards)?|skywards)\b", re.IGNORECASE)),
    ("Etihad Guest", "airline", re.compile(r"\betihad(?:\s*guest)?\b", re.IGNORECASE)),
    ("Avios (British Airways / Qatar)", "airline", re.compile(r"\b(?:avios|british\s*airways|qatar\s*airways|privilege\s*club)\b", re.IGNORECASE)),
    ("Club Vistara", "airline", re.compile(r"\b(?:club\s*vistara|cv\s*points?)\b", re.IGNORECASE)),
    ("SpiceJet SpiceClub", "airline", re.compile(r"\b(?:spicejet|spiceclub)\b", re.IGNORECASE)),
    ("Flying Blue", "airline", re.compile(r"\b(?:flying\s*blue|air\s*france|klm)\b", re.IGNORECASE)),
    ("Turkish Miles&Smiles", "airline", re.compile(r"\b(?:turkish\s*airlines?|miles\s*&\s*smiles)\b", re.IGNORECASE)),
    ("United MileagePlus", "airline", re.compile(r"\b(?:united\s*airlines?|mileageplus)\b", re.IGNORECASE)),
    ("Air Canada Aeroplan", "airline", re.compile(r"\b(?:air\s*canada|aeroplan)\b", re.IGNORECASE)),
    ("Cathay Asia Miles", "airline", re.compile(r"\b(?:cathay|asia\s*miles)\b", re.IGNORECASE)),
    ("JAL Mileage Bank", "airline", re.compile(r"\b(?:japan\s*airlines?|jal\s*mileage)\b", re.IGNORECASE)),
    ("InterMiles", "loyalty", re.compile(r"\bintermiles\b", re.IGNORECASE)),
    ("Marriott Bonvoy", "hotel", re.compile(r"\b(?:marriott(?:\s*bonvoy)?|bonvoy)\b", re.IGNORECASE)),
    ("Accor Live Limitless (ALL)", "hotel", re.compile(r"\b(?:accor(?:\s*live\s*limitless)?)\b", re.IGNORECASE)),
    ("Taj InnerCircle / NeuPass", "hotel", re.compile(r"\b(?:taj\s*(?:innercircle|hotels?|experiences?)|hsbc\s*taj)\b", re.IGNORECASE)),
    ("ITC Green Points", "hotel", re.compile(r"\b(?:itc\s*(?:hotels?|green\s*points?|club\s*itc))\b", re.IGNORECASE)),
    ("Hilton Honors", "hotel", re.compile(r"\bhilton(?:\s*honors)?\b", re.IGNORECASE)),
    ("IHG One Rewards", "hotel", re.compile(r"\bihg(?:\s*one\s*rewards?)?\b", re.IGNORECASE)),
)

TRANSFER_RATIO_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\b|"
    r"\b(\d+(?:\.\d+)?)\s*(?:reward\s*)?(?:points?|miles?)\s*(?:=|equals?|to)\s*(\d+(?:\.\d+)?)\s*(?:partner\s*)?(?:points?|miles?|avios|krisflyer|maharaja)\b",
    re.IGNORECASE,
)


def _extract_verified_ratio(text):
    match = TRANSFER_RATIO_RE.search(str(text or ""))
    if not match:
        return None
    if match.group(1) and match.group(2):
        return f"{match.group(1)}:{match.group(2)}"
    if match.group(3) and match.group(4):
        return f"{match.group(3)}:{match.group(4)}"
    return None


def _compute_transfers_from_cards(cards):
    """Compute a verified airline/hotel transfer-partner catalog dynamically from loaded cards."""
    try:
        from pipeline.transfer_partners import build_transfer_and_lounge_data

        res = build_transfer_and_lounge_data(cards)
        if isinstance(res, dict):
            return res
    except Exception:
        pass

    partner_map = {}
    cards_out = []

    for card in cards:
        matched_partners = {}

        # 1) Prefer explicit structured transfer_partners on the card if present
        for entry in card.get("transfer_partners") or []:
            if isinstance(entry, dict) and entry.get("partner"):
                pname = str(entry["partner"]).strip()
                ptype = str(entry.get("partner_type") or entry.get("type") or "loyalty")
                ratio = entry.get("ratio")
                ev = [str(x) for x in _as_list(entry.get("evidence")) if x]
                matched_partners[pname] = {
                    "partner": pname,
                    "partner_type": ptype,
                    "ratio": ratio,
                    "evidence": ev,
                }

        # 2) Extract verified text mentions from card disclosures (never guessing ratios)
        snippets = []
        if card.get("card_name"):
            snippets.append(str(card["card_name"]))
        for key in ("reward_notes", "welcome_benefits", "milestone_benefits"):
            for item in card.get(key) or []:
                snippets.append(str(item))
        for b in card.get("benefits") or []:
            if isinstance(b, dict) and b.get("benefit_description"):
                snippets.append(str(b["benefit_description"]))
        for r in card.get("rewards") or []:
            if isinstance(r, dict):
                txt = " ".join(x for x in (r.get("spend_category"), r.get("evidence")) if x)
                if txt:
                    snippets.append(txt)
        for m in card.get("merchant_offers") or []:
            if isinstance(m, dict) and m.get("description"):
                snippets.append(str(m["description"]))

        for pname, ptype, pattern in TRANSFER_PARTNER_PATTERNS:
            ev_lines = []
            ratio = None
            for line in snippets:
                if pattern.search(line):
                    clean_line = " ".join(line.split())
                    if len(clean_line) > 220:
                        clean_line = clean_line[:217].rstrip() + "..."
                    if clean_line not in ev_lines and len(ev_lines) < 3:
                        ev_lines.append(clean_line)
                    if ratio is None:
                        ratio = _extract_verified_ratio(clean_line)
            if ev_lines:
                existing = matched_partners.get(pname)
                if existing is None:
                    matched_partners[pname] = {
                        "partner": pname,
                        "partner_type": ptype,
                        "ratio": ratio,
                        "evidence": ev_lines,
                    }
                else:
                    if existing.get("ratio") is None and ratio is not None:
                        existing["ratio"] = ratio
                    for line in ev_lines:
                        if line not in existing["evidence"] and len(existing["evidence"]) < 3:
                            existing["evidence"].append(line)

        if not matched_partners:
            continue

        partner_list = sorted(matched_partners.values(), key=lambda x: x["partner"])
        cards_out.append(
            {
                "card_id": card.get("card_id"),
                "issuer": card.get("issuer"),
                "card_name": card.get("card_name"),
                "annual_fee": card.get("annual_fee"),
                "reward_point_value_inr": card.get("reward_point_value_inr"),
                "official_url": card.get("official_url"),
                "partners": partner_list,
            }
        )

        for pinfo in partner_list:
            pname = pinfo["partner"]
            bucket = partner_map.setdefault(
                pname,
                {
                    "partner": pname,
                    "partner_type": pinfo["partner_type"],
                    "cards": [],
                },
            )
            bucket["cards"].append(
                {
                    "card_id": card.get("card_id"),
                    "issuer": card.get("issuer"),
                    "card_name": card.get("card_name"),
                    "annual_fee": card.get("annual_fee"),
                    "ratio": pinfo["ratio"],
                    "evidence": pinfo["evidence"],
                    "official_url": card.get("official_url"),
                }
            )

    partners_out = []
    for pname in sorted(partner_map):
        entry = partner_map[pname]
        entry["card_count"] = len(entry["cards"])
        partners_out.append(entry)

    return {
        "generated_at": _utc_now(),
        "source": "computed",
        "total_cards_evaluated": len(cards),
        "cards_with_partners": len(cards_out),
        "total_partners": len(partners_out),
        "partners": partners_out,
        "cards": cards_out,
    }


def _serialize_ts(val):
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val)


def _compute_review_diff(current_payload, candidate_payload):
    from pipeline.catalog import CRITICAL_FIELDS

    cur = current_payload or {}
    cand = candidate_payload or {}
    tracked = list(CRITICAL_FIELDS) + [
        "domestic_lounge_visits",
        "international_lounge_visits",
        "upi_enabled",
        "card_network",
        "card_category",
        "lounge_spend_requirement",
    ]
    critical_set = set(CRITICAL_FIELDS)
    diff = []
    for field in tracked:
        cur_val = cur.get(field)
        cand_val = cand.get(field)
        if cur_val != cand_val:
            diff.append(
                {
                    "field": field,
                    "current": cur_val,
                    "candidate": cand_val,
                    "critical": field in critical_set,
                }
            )
    return diff


def _normalize_review_overrides(raw_overrides):
    from pipeline.catalog import AGE_FIELDS, NUMERIC_FIELDS, parse_cli_overrides

    if raw_overrides is None or raw_overrides == {} or raw_overrides == []:
        return None
    if isinstance(raw_overrides, list):
        return parse_cli_overrides(raw_overrides)
    if not isinstance(raw_overrides, dict):
        raise ValueError("overrides must be a JSON object or list of FIELD=VALUE strings")

    parsed = {}
    for key, val in raw_overrides.items():
        k = str(key).strip()
        if not k:
            raise ValueError("override field name cannot be empty")
        if val is None:
            parsed[k] = None
        elif isinstance(val, str):
            raw_val = val.strip()
            if raw_val.lower() in {"null", "none"}:
                parsed[k] = None
            elif k in NUMERIC_FIELDS:
                parsed[k] = float(raw_val.replace(",", ""))
            elif k in AGE_FIELDS:
                parsed[k] = int(raw_val)
            elif k in {"fee_options", "eligibility_rules", "rewards"}:
                parsed[k] = json.loads(raw_val)
            else:
                parsed[k] = raw_val
        elif k in NUMERIC_FIELDS:
            parsed[k] = float(val)
        elif k in AGE_FIELDS:
            parsed[k] = int(val)
        else:
            parsed[k] = val
    return parsed or None


_SECRET_KEY_RE = re.compile(
    r"(?:token|secret|password|passwd|database_url|dsn|api_key|private_key|credential)",
    re.IGNORECASE,
)


def _call_with_supported_kwargs(func, candidate_kwargs):
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return func(**candidate_kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return func(**candidate_kwargs)
    filtered = {k: v for k, v in candidate_kwargs.items() if k in params}
    return func(**filtered)


def _sanitize_secrets(obj, extra_secrets=()):
    if isinstance(obj, dict):
        cleaned = {}
        for key, val in obj.items():
            if _SECRET_KEY_RE.search(str(key)):
                continue
            cleaned[key] = _sanitize_secrets(val, extra_secrets=extra_secrets)
        return cleaned
    if isinstance(obj, list):
        return [_sanitize_secrets(item, extra_secrets=extra_secrets) for item in obj]
    if isinstance(obj, tuple):
        return [_sanitize_secrets(item, extra_secrets=extra_secrets) for item in obj]
    if isinstance(obj, str):
        text = obj
        for secret in extra_secrets:
            if secret and secret in text:
                text = text.replace(secret, "[REDACTED]")
        return text
    return obj


def _parse_optional_json_object(raw_body):
    if raw_body is None:
        return {}
    if isinstance(raw_body, dict):
        return raw_body
    if isinstance(raw_body, bytes):
        if not raw_body.strip():
            return {}
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid JSON request body: {exc}") from exc
    elif isinstance(raw_body, str):
        if not raw_body.strip():
            return {}
        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON request body: {exc}") from exc
    else:
        raise ValueError("JSON request body must be an object")

    if not isinstance(parsed, dict):
        raise ValueError("JSON request body must be an object")
    return parsed


class CatalogAPI:
    def __init__(
        self,
        cards_path=None,
        changelog_path=None,
        store=None,
        database_url=None,
        sqlite_path=None,
        cache_seconds=None,
        transfers_path=None,
        admin_token=None,
        repo_root=None,
        scheduler_state_path=None,
        auto_heal_state_path=None,
        data_dir=None,
        docs_data_dir=None,
    ):
        explicit_json = cards_path is not None or changelog_path is not None
        use_db_env = _parse_bool(os.environ.get("MFAPIS_API_USE_DB") or "0")
        env_db_url = (os.environ.get("DATABASE_URL") or "").strip() or None

        self._repo_root = Path(repo_root) if repo_root is not None else ROOT
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._docs_data_dir = Path(docs_data_dir) if docs_data_dir is not None else None
        self._scheduler_state_path = (
            Path(scheduler_state_path) if scheduler_state_path is not None else None
        )
        self._auto_heal_state_path = (
            Path(auto_heal_state_path) if auto_heal_state_path is not None else None
        )

        if cache_seconds is None:
            env_cache = (os.environ.get("MFAPIS_API_CACHE_SECONDS") or "").strip()
            self.cache_seconds = (
                _parse_float(env_cache, "MFAPIS_API_CACHE_SECONDS", minimum=0.0)
                if env_cache
                else DEFAULT_CACHE_SECONDS
            )
        else:
            self.cache_seconds = _parse_float(cache_seconds, "cache_seconds", minimum=0.0)

        self._store = store
        self._sqlite_path = str(sqlite_path) if sqlite_path is not None else None
        self._database_url = str(database_url).strip() if database_url else None
        self._owned_memory_store = None
        self._explicit_json = explicit_json

        if admin_token is not None:
            self._admin_token = str(admin_token).strip() or None
        else:
            self._admin_token = (os.environ.get("MFAPIS_ADMIN_TOKEN") or "").strip() or None

        env_transfers = (os.environ.get("MFAPIS_TRANSFERS_PATH") or "").strip() or None
        if transfers_path is not None:
            self.transfers_path = Path(transfers_path)
            self._explicit_transfers_path = True
        elif env_transfers is not None:
            self.transfers_path = Path(env_transfers)
            self._explicit_transfers_path = True
        else:
            self.transfers_path = None
            self._explicit_transfers_path = False

        if (
            self._store is None
            and self._sqlite_path is None
            and self._database_url is None
            and not explicit_json
            and use_db_env
        ):
            if not env_db_url:
                raise ValueError("DATABASE_URL must be set when MFAPIS_API_USE_DB is enabled")
            self._database_url = env_db_url

        if self._store is not None or self._sqlite_path is not None or self._database_url is not None:
            self.backend = "database"
            self.cards_path = None
            self.changelog_path = None
        else:
            self.backend = "json"
            self.cards_path = Path(
                cards_path or os.environ.get("MFAPIS_CARDS_PATH") or DEFAULT_CARDS_PATH
            )
            self.changelog_path = Path(
                changelog_path or os.environ.get("MFAPIS_CHANGELOG_PATH") or DEFAULT_CHANGELOG_PATH
            )

        self._lock = threading.RLock()
        self._loaded_monotonic = None
        self.cached_at = None
        self.cards = []
        self.cards_by_id = {}
        self.changelog = {"generated_at": None, "total_cards": 0, "events": []}
        self._reload()

    @property
    def repo_root(self):
        return self._repo_root

    @repo_root.setter
    def repo_root(self, value):
        self._repo_root = Path(value) if value is not None else ROOT

    @property
    def data_dir(self):
        if self._data_dir is not None:
            return self._data_dir
        return self._repo_root / "data"

    @data_dir.setter
    def data_dir(self, value):
        self._data_dir = Path(value) if value is not None else None

    @property
    def docs_data_dir(self):
        if self._docs_data_dir is not None:
            return self._docs_data_dir
        return self._repo_root / "docs" / "data"

    @docs_data_dir.setter
    def docs_data_dir(self, value):
        self._docs_data_dir = Path(value) if value is not None else None

    @property
    def scheduler_state_path(self):
        return self._scheduler_state_path

    @scheduler_state_path.setter
    def scheduler_state_path(self, value):
        self._scheduler_state_path = Path(value) if value is not None else None

    @property
    def auto_heal_state_path(self):
        return self._auto_heal_state_path

    @auto_heal_state_path.setter
    def auto_heal_state_path(self, value):
        self._auto_heal_state_path = Path(value) if value is not None else None

    def _is_cache_expired(self):
        if self._loaded_monotonic is None:
            return True
        if self.cache_seconds <= 0:
            return True
        return (time.monotonic() - self._loaded_monotonic) >= self.cache_seconds

    def _open_store(self):
        from pipeline.catalog import Store

        if self._store is not None:
            return self._store, False

        sqlite_target = self._sqlite_path
        if sqlite_target is None and self._database_url and self._database_url.startswith("sqlite:///"):
            sqlite_target = self._database_url[len("sqlite:///") :]

        if sqlite_target is not None:
            if sqlite_target == ":memory:":
                if self._owned_memory_store is None:
                    self._owned_memory_store = Store(":memory:")
                return self._owned_memory_store, False
            return Store(sqlite_target), True

        with _ENV_LOCK:
            previous = os.environ.get("DATABASE_URL")
            os.environ["DATABASE_URL"] = self._database_url
            try:
                store = Store(None)
            finally:
                if previous is None:
                    os.environ.pop("DATABASE_URL", None)
                else:
                    os.environ["DATABASE_URL"] = previous
        return store, True

    def _load_from_database(self):
        from pipeline.changelog import build_changelog_from_store

        store, should_close = self._open_store()
        try:
            cards = [_normalize_card(c) for c in store.export()]
            events = build_changelog_from_store(store, limit=None)
            loaded_at = _utc_now()
            changelog = {
                "generated_at": loaded_at,
                "total_cards": len(cards),
                "events": events,
            }
            return cards, changelog, loaded_at
        finally:
            if should_close:
                store.db.close()

    def _load_cards_json(self):
        if not self.cards_path.exists():
            return []
        data = json.loads(self.cards_path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []

    def _load_changelog_json(self, total_cards):
        if not self.changelog_path.exists():
            return {"generated_at": None, "total_cards": total_cards, "events": []}
        data = json.loads(self.changelog_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {"generated_at": None, "total_cards": total_cards, "events": data}
        return {
            "generated_at": data.get("generated_at"),
            "total_cards": data.get("total_cards", total_cards),
            "events": list(data.get("events") or []),
        }

    def _reload(self):
        if self.backend == "database":
            cards, changelog, loaded_at = self._load_from_database()
        else:
            cards = self._load_cards_json()
            changelog = self._load_changelog_json(len(cards))
            loaded_at = _utc_now()

        cards_by_id = {str(c["card_id"]): c for c in cards if c.get("card_id")}
        self.cards = cards
        self.cards_by_id = cards_by_id
        self.changelog = changelog
        self.cached_at = loaded_at
        self._loaded_monotonic = time.monotonic()

    def refresh(self, force=True):
        with self._lock:
            if force or self._is_cache_expired():
                self._reload()
            return self.cards, self.cards_by_id, self.changelog, self.cached_at

    def _get_snapshot(self):
        with self._lock:
            if self._is_cache_expired():
                self._reload()
            return self.cards, self.cards_by_id, self.changelog, self.cached_at

    def _authorize_admin(self, req_headers):
        if not self._admin_token:
            return True
        auth_val = None
        if isinstance(req_headers, dict):
            for key, val in req_headers.items():
                if str(key).lower() == "authorization":
                    auth_val = str(val or "").strip()
                    break
        if not auth_val:
            return False
        parts = auth_val.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        return hmac.compare_digest(parts[1].strip(), self._admin_token)

    def handle_request(self, method, path, query_string="", headers=None, body=None):
        method = method.upper()
        resp_headers = dict(CORS_HEADERS)
        resp_headers["Content-Type"] = "application/json; charset=utf-8"

        if method == "OPTIONS":
            return 204, resp_headers, None

        parsed = urlsplit(path)
        clean_path = parsed.path.rstrip("/") or "/"
        qs = query_string if query_string else parsed.query
        params = parse_qs(qs, keep_blank_values=False)

        if method == "POST":
            if clean_path not in ("/api/v1/admin/review", "/api/v1/admin/auto-heal"):
                return 405, resp_headers, {"error": "method not allowed"}
            if not self._authorize_admin(headers):
                resp_headers["WWW-Authenticate"] = "Bearer"
                return 401, resp_headers, {"error": "unauthorized"}
            try:
                if clean_path == "/api/v1/admin/review":
                    return self._handle_admin_review(resp_headers, body)
                return self._handle_admin_auto_heal(resp_headers, body)
            except ValueError as exc:
                return 400, resp_headers, {"error": str(exc)}

        if method != "GET":
            return 405, resp_headers, {"error": "method not allowed"}

        try:
            if clean_path == "/admin/review":
                return self._handle_review_ui(resp_headers)
            if clean_path == "/api/v1/admin/review-queue":
                if not self._authorize_admin(headers):
                    resp_headers["WWW-Authenticate"] = "Bearer"
                    return 401, resp_headers, {"error": "unauthorized"}
                return 200, resp_headers, self._handle_admin_review_queue()
            if clean_path == "/api/v1/health":
                cards, _cards_by_id, changelog, cached_at = self._get_snapshot()
                return 200, resp_headers, self._handle_health(cards, changelog, cached_at)
            if clean_path == "/api/v1/etl/status":
                cards, _cards_by_id, changelog, cached_at = self._get_snapshot()
                return 200, resp_headers, self._handle_etl_status(params, cards, changelog, cached_at)
            if clean_path == "/api/v1/etl/metrics":
                cards, _cards_by_id, _changelog, _cached_at = self._get_snapshot()
                return 200, resp_headers, self._handle_etl_metrics(cards)
            if clean_path == "/api/v1/cards":
                cards, _cards_by_id, _changelog, _cached_at = self._get_snapshot()
                return 200, resp_headers, self._handle_cards(params, cards)
            if clean_path.startswith("/api/v1/cards/"):
                card_id = unquote(clean_path[len("/api/v1/cards/") :])
                _cards, cards_by_id, _changelog, _cached_at = self._get_snapshot()
                return self._handle_card_detail(card_id, resp_headers, cards_by_id)
            if clean_path == "/api/v1/compare":
                _cards, cards_by_id, _changelog, _cached_at = self._get_snapshot()
                return self._handle_compare(params, resp_headers, cards_by_id)
            if clean_path == "/api/v1/changelog":
                cards, _cards_by_id, changelog, _cached_at = self._get_snapshot()
                return 200, resp_headers, self._handle_changelog(params, cards, changelog)
            if clean_path == "/api/v1/recommend":
                cards, _cards_by_id, _changelog, _cached_at = self._get_snapshot()
                return 200, resp_headers, self._handle_recommend(params, cards)
            if clean_path == "/api/v1/stacks":
                cards, _cards_by_id, _changelog, _cached_at = self._get_snapshot()
                return 200, resp_headers, self._handle_stacks(params, cards)
            if clean_path == "/api/v1/ask":
                cards, _cards_by_id, _changelog, _cached_at = self._get_snapshot()
                return self._handle_ask(params, resp_headers, cards)
            if clean_path == "/api/v1/transfers":
                cards, _cards_by_id, _changelog, _cached_at = self._get_snapshot()
                return 200, resp_headers, self._handle_transfers(cards)
        except ValueError as exc:
            return 400, resp_headers, {"error": str(exc)}

        return 404, resp_headers, {"error": "not found"}

    def _first(self, params, key):
        vals = params.get(key)
        return vals[0] if vals else None

    def _parse_profile_params(self, params):
        monthly_spends = {}
        for cat in SPEND_CATEGORIES:
            raw = self._first(params, cat)
            monthly_spends[cat] = _parse_float(raw, cat, minimum=0.0) if raw is not None else 0.0

        income_raw = self._first(params, "monthly_income")
        monthly_income = _parse_float(income_raw, "monthly_income", minimum=0.0) if income_raw is not None else None
        employment_type = self._first(params, "employment_type")
        age_raw = self._first(params, "age")
        age = _parse_int(age_raw, "age", minimum=1, maximum=120) if age_raw is not None else None
        return monthly_spends, monthly_income, employment_type, age

    def _score_eligible_cards(self, cards, monthly_spends, monthly_income, employment_type, age):
        scored_pairs = []
        for card in cards:
            eligibility = _check_eligibility(
                card,
                monthly_income=monthly_income,
                employment_type=employment_type,
                age=age,
            )
            if eligibility["status"] == "ineligible":
                continue
            metrics = _prepare_card_metrics(card, monthly_spends, eligibility)
            scored = _score_card_from_metrics(metrics, monthly_spends)
            scored_pairs.append((metrics, scored))

        scored_pairs.sort(
            key=lambda pair: (
                pair[1]["net_annual_value_inr"],
                pair[1]["annual_fee"] is not None,
                pair[1]["_sort_completeness"],
                pair[1]["card_name"] or "",
            ),
            reverse=True,
        )
        return scored_pairs

    def _handle_health(self, cards, changelog, cached_at):
        return {
            "status": "ok",
            "backend": self.backend,
            "cached_at": cached_at,
            "cache_seconds": self.cache_seconds,
            "cards_count": len(cards),
            "changelog_events": len(changelog.get("events") or []),
            "changelog_generated_at": changelog.get("generated_at"),
        }

    def _handle_cards(self, params, cards):
        issuer = self._first(params, "issuer")
        category = self._first(params, "category")
        network = self._first(params, "network")
        upi_raw = self._first(params, "upi")
        max_fee_raw = self._first(params, "max_fee")
        min_lounge_raw = self._first(params, "min_lounge")
        q = self._first(params, "q")
        limit = _parse_int(self._first(params, "limit") or 50, "limit", minimum=1, maximum=500)
        offset = _parse_int(self._first(params, "offset") or 0, "offset", minimum=0)

        upi = _parse_bool(upi_raw) if upi_raw is not None else None
        max_fee = _parse_float(max_fee_raw, "max_fee", minimum=0.0) if max_fee_raw is not None else None
        min_lounge = _parse_int(min_lounge_raw, "min_lounge", minimum=0) if min_lounge_raw is not None else None

        filtered = []
        for card in cards:
            if issuer and issuer.lower() not in (card.get("issuer") or "").lower():
                continue
            if category:
                cats = [str(c).lower() for c in _as_list(card.get("card_category"))]
                if category.lower() not in cats:
                    continue
            if network:
                nets = [str(n).lower() for n in _as_list(card.get("card_network"))]
                if not any(network.lower() in n for n in nets):
                    continue
            if upi is not None:
                if bool(card.get("upi_enabled")) is not upi:
                    continue
            if max_fee is not None:
                fee = card.get("annual_fee")
                if fee is None or float(fee) > max_fee:
                    continue
            if min_lounge is not None:
                visits = _total_lounge_visits(card)
                if visits is None or visits < min_lounge:
                    continue
            if q and q.lower() not in _card_search_blob(card):
                continue
            filtered.append(card)

        return {
            "total": len(filtered),
            "limit": limit,
            "offset": offset,
            "items": filtered[offset : offset + limit],
        }

    def _handle_card_detail(self, card_id, headers, cards_by_id):
        card = cards_by_id.get(card_id)
        if card is None:
            return 404, headers, {"error": "card not found"}
        return 200, headers, card

    def _handle_compare(self, params, headers, cards_by_id):
        ids_raw = self._first(params, "ids")
        if not ids_raw:
            return 400, headers, {"error": "missing required query parameter: ids"}
        ids = [item.strip() for item in ids_raw.split(",") if item.strip()]
        if not ids:
            return 400, headers, {"error": "missing required query parameter: ids"}
        found = []
        missing = []
        for card_id in ids:
            card = cards_by_id.get(card_id)
            if card is not None:
                found.append(card)
            else:
                missing.append(card_id)
        return 200, headers, {"count": len(found), "cards": found, "missing_ids": missing}

    def _handle_changelog(self, params, cards, changelog):
        impact = self._first(params, "impact")
        limit_raw = self._first(params, "limit")
        events = list(changelog.get("events") or [])
        if impact:
            events = [e for e in events if str(e.get("impact") or "").lower() == impact.lower()]
        if limit_raw is not None:
            limit = _parse_int(limit_raw, "limit", minimum=0, maximum=1000)
            events = events[:limit]
        return {
            "generated_at": changelog.get("generated_at"),
            "total_cards": changelog.get("total_cards", len(cards)),
            "events": events,
        }

    def _handle_recommend(self, params, cards):
        monthly_spends, monthly_income, employment_type, age = self._parse_profile_params(params)
        top = _parse_int(self._first(params, "top") or 10, "top", minimum=1, maximum=50)

        scored_pairs = self._score_eligible_cards(
            cards,
            monthly_spends,
            monthly_income,
            employment_type,
            age,
        )

        recommendations = []
        for _metrics, item in scored_pairs[:top]:
            clean = dict(item)
            clean.pop("_sort_completeness", None)
            recommendations.append(clean)

        return {
            "inputs": {
                "monthly_spends_inr": monthly_spends,
                "monthly_income": monthly_income,
                "employment_type": employment_type,
                "age": age,
                "top": top,
            },
            "total_annual_spend_inr": round(sum(monthly_spends.values()) * 12.0, 2),
            "evaluated_cards": len(cards),
            "eligible_cards": len(scored_pairs),
            "recommendations": recommendations,
        }

    def _handle_stacks(self, params, cards):
        monthly_spends, monthly_income, employment_type, age = self._parse_profile_params(params)
        max_cards_raw = self._first(params, "max_cards")
        if max_cards_raw is None:
            max_cards = 3
        else:
            max_cards = _parse_int(max_cards_raw, "max_cards")
            if max_cards not in (2, 3):
                raise ValueError("max_cards must be 2 or 3")
        top = _parse_int(self._first(params, "top") or 5, "top", minimum=1, maximum=20)

        scored_pairs = self._score_eligible_cards(
            cards,
            monthly_spends,
            monthly_income,
            employment_type,
            age,
        )
        result = _optimize_wallet_stacks(scored_pairs, monthly_spends, max_cards=max_cards, top=top)

        return {
            "inputs": {
                "monthly_spends_inr": monthly_spends,
                "monthly_income": monthly_income,
                "employment_type": employment_type,
                "age": age,
                "max_cards": max_cards,
                "top": top,
            },
            "total_annual_spend_inr": round(sum(monthly_spends.values()) * 12.0, 2),
            "evaluated_cards": len(cards),
            "eligible_cards": len(scored_pairs),
            **result,
        }

    def _handle_ask(self, params, resp_headers, cards):
        from pipeline.assistant import answer_card_query

        q = self._first(params, "q")
        if not q or not q.strip():
            return 400, resp_headers, {"error": "missing required query parameter: q"}
        top = _parse_int(self._first(params, "top") or 5, "top", minimum=1, maximum=50)
        return 200, resp_headers, answer_card_query(q.strip(), cards, top=top)

    def _resolve_transfers_path(self):
        if self._explicit_transfers_path:
            return self.transfers_path
        if self.backend == "json" and self._explicit_json and self.cards_path is not None:
            sibling = self.cards_path.parent / "transfers.json"
            if sibling.exists():
                return sibling
            if self.cards_path.resolve() != DEFAULT_CARDS_PATH.resolve():
                return None
        if DEFAULT_TRANSFERS_PATH.exists():
            return DEFAULT_TRANSFERS_PATH
        if FALLBACK_TRANSFERS_PATH.exists():
            return FALLBACK_TRANSFERS_PATH
        return None

    def _handle_transfers(self, cards):
        path = self._resolve_transfers_path()
        if path is not None and path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        return _compute_transfers_from_cards(cards)

    def _handle_review_ui(self, resp_headers):
        if not REVIEW_UI_PATH.exists():
            return 404, resp_headers, {"error": "review UI template not found"}
        html_headers = dict(CORS_HEADERS)
        html_headers["Content-Type"] = "text/html; charset=utf-8"
        return 200, html_headers, REVIEW_UI_PATH.read_text(encoding="utf-8")

    def _handle_admin_review_queue(self):
        if self.backend != "database":
            return {
                "backend": "json",
                "items": [],
                "note": "Configure MFAPIS_API_USE_DB=1 with DATABASE_URL to review live queue",
            }

        from pipeline.catalog import unpack

        store, should_close = self._open_store()
        try:
            rows = store.sql(
                "SELECT "
                "h.observation_id, h.entity_id, "
                "COALESCE(i.name, h.issuer) AS issuer, "
                "COALESCE(c.card_name, h.card_name) AS card_name, "
                "h.base_version, h.source_url, h.source_type, "
                "h.extracted_at AS first_seen_at, h.last_seen_at, "
                "h.content_hash, h.candidate_hash, h.archive_path, "
                "h.issues, c.payload AS current_payload, "
                "h.candidate AS candidate_payload, h.run_id "
                "FROM mf_history h "
                "LEFT JOIN mf_cards c ON c.card_id = h.entity_id "
                "LEFT JOIN mf_issuers i ON i.issuer_id = c.issuer_id "
                "WHERE h.verification_status = 'flagged' "
                "ORDER BY h.last_seen_at DESC"
            ).fetchall()
        finally:
            if should_close:
                store.db.close()

        items = []
        for row in rows:
            current_payload = unpack(row[13]) if row[13] is not None else None
            candidate_payload = unpack(row[14]) if row[14] is not None else {}
            issues = unpack(row[12]) if row[12] is not None else []
            items.append(
                {
                    "observation_id": str(row[0]),
                    "card_id": str(row[1]),
                    "issuer": row[2],
                    "card_name": row[3],
                    "base_version": int(row[4]),
                    "source_url": row[5],
                    "source_type": row[6],
                    "first_seen_at": _serialize_ts(row[7]),
                    "last_seen_at": _serialize_ts(row[8]),
                    "content_hash": row[9],
                    "candidate_hash": row[10],
                    "archive_path": row[11],
                    "issues": list(issues) if isinstance(issues, list) else [],
                    "current_payload": current_payload,
                    "candidate_payload": candidate_payload,
                    "run_id": str(row[15]) if row[15] is not None else None,
                    "diff": _compute_review_diff(current_payload, candidate_payload),
                }
            )

        return {
            "backend": "database",
            "count": len(items),
            "items": items,
        }

    def _handle_admin_review(self, resp_headers, raw_body):
        if self.backend != "database":
            return (
                400,
                resp_headers,
                {"error": "Configure MFAPIS_API_USE_DB=1 with DATABASE_URL to review live queue"},
            )

        if isinstance(raw_body, dict):
            payload = raw_body
        elif isinstance(raw_body, bytes):
            if not raw_body.strip():
                return 400, resp_headers, {"error": "empty JSON request body"}
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return 400, resp_headers, {"error": f"invalid JSON request body: {exc}"}
        elif isinstance(raw_body, str):
            if not raw_body.strip():
                return 400, resp_headers, {"error": "empty JSON request body"}
            try:
                payload = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                return 400, resp_headers, {"error": f"invalid JSON request body: {exc}"}
        else:
            return 400, resp_headers, {"error": "missing JSON request body"}

        if not isinstance(payload, dict):
            return 400, resp_headers, {"error": "JSON request body must be an object"}

        observation_id = str(payload.get("observation_id") or "").strip()
        if not observation_id:
            return 400, resp_headers, {"error": "missing required field: observation_id"}

        decision = str(payload.get("decision") or "").strip().lower()
        if decision not in {"approve", "reject"}:
            return 400, resp_headers, {"error": "decision must be 'approve' or 'reject'"}

        overrides = _normalize_review_overrides(payload.get("overrides"))
        reviewer = str(payload.get("reviewer") or "").strip() or "admin-ui"

        from pipeline.catalog import review

        store, should_close = self._open_store()
        try:
            review(store, observation_id, decision, overrides=overrides, reviewer=reviewer)
        except ValueError as exc:
            msg = str(exc)
            status = 404 if "expected a pending flagged observation" in msg else 400
            return status, resp_headers, {"error": msg}
        finally:
            if should_close:
                store.db.close()

        self.refresh(force=True)
        return 200, resp_headers, {
            "status": "ok",
            "observation_id": observation_id,
            "decision": decision,
        }

    def _secret_values(self):
        secrets = []
        for val in (
            self._admin_token,
            self._database_url,
            os.environ.get("DATABASE_URL"),
            os.environ.get("MFAPIS_ADMIN_TOKEN"),
        ):
            if val and str(val).strip():
                secrets.append(str(val).strip())
        return tuple(secrets)

    def _build_scheduler(self, healer=None):
        from pipeline.scheduler import ETLScheduler

        kwargs = {"repo_root": self.repo_root}
        local_config = self.repo_root / "config" / "schedule.json"
        default_config = ROOT / "config" / "schedule.json"
        if not local_config.exists() and default_config.exists():
            kwargs["config_path"] = default_config
        if self.scheduler_state_path is not None:
            kwargs["state_path"] = self.scheduler_state_path
        if healer is not None:
            kwargs["healer"] = healer
        return _call_with_supported_kwargs(ETLScheduler, kwargs)

    def _build_auto_healer(self):
        from pipeline.auto_heal import AutoHealer

        kwargs = {"repo_root": self.repo_root}
        if self.auto_heal_state_path is not None:
            kwargs["state_path"] = self.auto_heal_state_path
        elif self._data_dir is not None and self._repo_root.resolve() == ROOT.resolve():
            kwargs["state_path"] = self._data_dir.parent / "artifacts" / "auto_heal_state.json"
        return _call_with_supported_kwargs(AutoHealer, kwargs)

    def _auto_heal_path_kwargs(self):
        kwargs = {
            "data_dir": self.data_dir,
            "docs_data_dir": self.docs_data_dir,
        }
        if self._data_dir is not None and self._repo_root.resolve() == ROOT.resolve():
            kwargs["backup_dir"] = self._data_dir.parent / "artifacts" / "backups"
        return kwargs

    def _handle_etl_status(self, params, cards, changelog, cached_at):
        stale_days_raw = self._first(params, "stale_days")
        stale_days = (
            _parse_int(stale_days_raw, "stale_days", minimum=1, maximum=3650)
            if stale_days_raw is not None
            else None
        )

        healer = None
        try:
            healer = self._build_auto_healer()
            check_kwargs = dict(self._auto_heal_path_kwargs(), repair=False)
            if stale_days is not None:
                check_kwargs["stale_days"] = stale_days
            health_summary = _call_with_supported_kwargs(healer.run_health_check, check_kwargs)
        except ImportError as exc:
            health_summary = {
                "available": False,
                "status": "unavailable",
                "error": f"pipeline.auto_heal unavailable: {exc}",
                "checks": [],
                "issues": [],
            }

        try:
            scheduler = self._build_scheduler(healer=healer)
            scheduler_status = scheduler.get_status()
        except (ImportError, FileNotFoundError) as exc:
            scheduler_status = {
                "available": False,
                "error": f"pipeline.scheduler unavailable: {exc}",
                "jobs": [],
            }

        payload = {
            "status": "ok",
            "checked_at": _utc_now(),
            "backend": self.backend,
            "cached_at": cached_at,
            "cards_count": len(cards),
            "changelog_events": len(changelog.get("events") or []),
            "scheduler": scheduler_status,
            "health": health_summary,
        }
        return _sanitize_secrets(payload, extra_secrets=self._secret_values())

    def _handle_etl_metrics(self, cards):
        from pipeline.quality_engine import build_catalog_telemetry

        artifacts_dir = self.repo_root / "artifacts"
        scheduler_state_path = (
            self.scheduler_state_path
            if self.scheduler_state_path is not None
            else artifacts_dir / "scheduler_state.json"
        )
        if self.auto_heal_state_path is not None:
            auto_heal_state_path = self.auto_heal_state_path
        elif self._data_dir is not None and self._repo_root.resolve() == ROOT.resolve():
            auto_heal_state_path = self._data_dir.parent / "artifacts" / "auto_heal_state.json"
        else:
            auto_heal_state_path = artifacts_dir / "auto_heal_state.json"

        payload = build_catalog_telemetry(
            cards,
            dlq_path=artifacts_dir / "dlq.json",
            scheduler_state_path=scheduler_state_path,
            auto_heal_state_path=auto_heal_state_path,
            http_cache_path=artifacts_dir / "http_cache.json",
        )
        return _sanitize_secrets(payload, extra_secrets=self._secret_values())

    def _handle_admin_auto_heal(self, resp_headers, raw_body):
        payload = _parse_optional_json_object(raw_body)

        raw_dry_run = payload.get("dry_run", False)
        if raw_dry_run is None:
            dry_run = False
        elif isinstance(raw_dry_run, bool):
            dry_run = raw_dry_run
        elif isinstance(raw_dry_run, str):
            dry_run = _parse_bool(raw_dry_run)
        elif isinstance(raw_dry_run, int) and raw_dry_run in (0, 1):
            dry_run = bool(raw_dry_run)
        else:
            raise ValueError("dry_run must be a boolean")

        raw_stale_days = payload.get("stale_days", 14)
        if raw_stale_days is None:
            stale_days = 14
        elif isinstance(raw_stale_days, bool):
            raise ValueError("stale_days must be an integer")
        else:
            stale_days = _parse_int(raw_stale_days, "stale_days", minimum=1, maximum=3650)

        try:
            healer = self._build_auto_healer()
        except ImportError as exc:
            return 503, resp_headers, {"error": f"pipeline.auto_heal unavailable: {exc}"}

        report = _call_with_supported_kwargs(
            healer.run_health_check,
            dict(
                self._auto_heal_path_kwargs(),
                repair=True,
                dry_run=dry_run,
                stale_days=stale_days,
            ),
        )

        refreshed = False
        if not dry_run:
            self.refresh(force=True)
            refreshed = True

        if isinstance(report, dict):
            result = dict(report)
            result.setdefault("status", "ok")
        else:
            result = {"status": "ok", "result": report}

        result["dry_run"] = dry_run
        result["stale_days"] = stale_days
        result["refreshed"] = refreshed
        result["cached_at"] = self.cached_at
        result["report"] = report
        return 200, resp_headers, _sanitize_secrets(result, extra_secrets=self._secret_values())


CatalogApp = CatalogAPI


def create_app(
    cards_path=None,
    changelog_path=None,
    store=None,
    database_url=None,
    sqlite_path=None,
    cache_seconds=None,
    transfers_path=None,
    admin_token=None,
    repo_root=None,
    scheduler_state_path=None,
    auto_heal_state_path=None,
    data_dir=None,
    docs_data_dir=None,
):
    return CatalogAPI(
        cards_path=cards_path,
        changelog_path=changelog_path,
        store=store,
        database_url=database_url,
        sqlite_path=sqlite_path,
        cache_seconds=cache_seconds,
        transfers_path=transfers_path,
        admin_token=admin_token,
        repo_root=repo_root,
        scheduler_state_path=scheduler_state_path,
        auto_heal_state_path=auto_heal_state_path,
        data_dir=data_dir,
        docs_data_dir=docs_data_dir,
    )


def handle_request(app, method, path, query_string="", headers=None, body=None):
    return app.handle_request(method, path, query_string=query_string, headers=headers, body=body)


def make_server(
    host="127.0.0.1",
    port=8000,
    cards_path=None,
    changelog_path=None,
    store=None,
    database_url=None,
    sqlite_path=None,
    cache_seconds=None,
    transfers_path=None,
    admin_token=None,
    repo_root=None,
    scheduler_state_path=None,
    auto_heal_state_path=None,
    data_dir=None,
    docs_data_dir=None,
):
    app = create_app(
        cards_path=cards_path,
        changelog_path=changelog_path,
        store=store,
        database_url=database_url,
        sqlite_path=sqlite_path,
        cache_seconds=cache_seconds,
        transfers_path=transfers_path,
        admin_token=admin_token,
        repo_root=repo_root,
        scheduler_state_path=scheduler_state_path,
        auto_heal_state_path=auto_heal_state_path,
        data_dir=data_dir,
        docs_data_dir=docs_data_dir,
    )

    class RequestHandler(BaseHTTPRequestHandler):
        def _dispatch(self):
            req_headers = {key: val for key, val in self.headers.items()}
            raw_body = None
            content_length_hdr = self.headers.get("Content-Length")
            if content_length_hdr:
                try:
                    length = int(content_length_hdr)
                except ValueError:
                    length = -1
                if length < 0:
                    self._write_response(
                        400,
                        dict(CORS_HEADERS, **{"Content-Type": "application/json; charset=utf-8"}),
                        {"error": "invalid Content-Length header"},
                    )
                    return
                if length > MAX_REQUEST_BODY_BYTES:
                    self._write_response(
                        413,
                        dict(CORS_HEADERS, **{"Content-Type": "application/json; charset=utf-8"}),
                        {"error": "request body too large"},
                    )
                    return
                if length > 0:
                    raw_body = self.rfile.read(length)

            status, headers, body = app.handle_request(
                self.command,
                self.path,
                headers=req_headers,
                body=raw_body,
            )
            self._write_response(status, headers, body)

        def _write_response(self, status, headers, body):
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            if body is None:
                self.end_headers()
                return
            if isinstance(body, bytes):
                payload = body
            elif isinstance(body, str) and not str(headers.get("Content-Type", "")).startswith(
                "application/json"
            ):
                payload = body.encode("utf-8")
            else:
                payload = json.dumps(body, default=str, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            self._dispatch()

        def do_OPTIONS(self):
            self._dispatch()

        def do_POST(self):
            self._dispatch()

        def do_PUT(self):
            self._dispatch()

        def do_DELETE(self):
            self._dispatch()

        def log_message(self, format, *args):
            return

    return ThreadingHTTPServer((host, port), RequestHandler)


def cli(argv=None):
    parser = argparse.ArgumentParser(description="Run the MFAPIs REST JSON API and admin review server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--cards", type=Path, default=None, help="Path to cards.json")
    parser.add_argument("--changelog", type=Path, default=None, help="Path to changelog.json")
    parser.add_argument("--transfers", type=Path, default=None, help="Path to transfers.json")
    parser.add_argument("--sqlite", type=Path, default=None, help="Path to SQLite catalog database")
    parser.add_argument("--database-url", default=None, help="Database URL (PostgreSQL or sqlite:///)")
    parser.add_argument("--cache-seconds", type=float, default=None, help="Catalog cache TTL in seconds")
    parser.add_argument("--admin-token", default=None, help="Optional Bearer token for /api/v1/admin/* endpoints")
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root for ETL status and auto-heal")
    args = parser.parse_args(argv)

    server = make_server(
        args.host,
        args.port,
        cards_path=args.cards,
        changelog_path=args.changelog,
        database_url=args.database_url,
        sqlite_path=args.sqlite,
        cache_seconds=args.cache_seconds,
        transfers_path=args.transfers,
        admin_token=args.admin_token,
        repo_root=args.repo_root,
    )
    print(f"Serving MFAPIs catalog API on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
