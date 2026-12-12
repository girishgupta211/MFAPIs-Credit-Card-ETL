import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CARDS_PATH = ROOT / "data" / "cards.json"
DEFAULT_CHANGELOG_PATH = ROOT / "docs" / "data" / "changelog.json"

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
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


def _score_card(card, monthly_spends, eligibility):
    assumptions = set()
    point_value = card.get("reward_point_value_inr")
    rewards = list(card.get("rewards") or [])

    category_rewards_inr = {}
    for cat in SPEND_CATEGORIES:
        monthly_amt = monthly_spends[cat]
        if monthly_amt <= 0:
            category_rewards_inr[cat] = 0.0
            continue
        if cat == "upi" and not _supports_upi(card):
            category_rewards_inr[cat] = 0.0
            continue

        best_annual = 0.0
        excluded = _is_excluded(card, cat)

        for rule in rewards:
            specific = _rule_matches_category(rule, cat)
            general = (not specific) and (not excluded) and _rule_is_general(rule)
            if not (specific or general):
                continue
            eff_rate = _rule_effective_rate(rule, point_value, assumptions)
            if eff_rate <= 0:
                continue
            monthly_reward = monthly_amt * eff_rate
            cap = rule.get("monthly_cap") or rule.get("statement_cycle_cap")
            if cap is not None:
                monthly_reward = min(monthly_reward, float(cap))
            annual_reward = monthly_reward * 12.0
            if annual_reward > best_annual:
                best_annual = annual_reward

        category_rewards_inr[cat] = round(best_annual, 2)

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
            assumptions.add("forex_markup_pct unknown; forex markup cost omitted from net value")

    total_annual_spend = sum(monthly_spends.values()) * 12.0
    raw_annual_fee = card.get("annual_fee")
    waiver_spend = card.get("annual_fee_waiver_spend")
    fee_waived = False
    if raw_annual_fee is not None:
        if waiver_spend is not None and total_annual_spend >= float(waiver_spend):
            effective_annual_fee = 0.0
            fee_waived = True
        else:
            effective_annual_fee = float(raw_annual_fee)
    else:
        effective_annual_fee = None
        assumptions.add("annual_fee unknown; annual fee not deducted from net value")

    gross_rewards_inr = round(sum(category_rewards_inr.values()) + fuel_waiver_inr, 2)
    net_annual_value_inr = round(
        gross_rewards_inr - (effective_annual_fee or 0.0) - (forex_cost_inr or 0.0),
        2,
    )

    return {
        "card_id": card.get("card_id"),
        "issuer": card.get("issuer"),
        "card_name": card.get("card_name"),
        "official_url": card.get("official_url"),
        "annual_fee": raw_annual_fee,
        "effective_annual_fee": effective_annual_fee,
        "fee_waived": fee_waived,
        "gross_rewards_inr": gross_rewards_inr,
        "fuel_waiver_inr": fuel_waiver_inr,
        "forex_cost_inr": forex_cost_inr,
        "forex_markup_known": forex_known,
        "net_annual_value_inr": net_annual_value_inr,
        "eligibility": eligibility,
        "breakdown": {
            "category_rewards_inr": category_rewards_inr,
            "assumptions": sorted(assumptions),
        },
        "_sort_completeness": float(card.get("completeness") or 0.0),
    }


class CatalogAPI:
    def __init__(self, cards_path=None, changelog_path=None):
        self.cards_path = Path(
            cards_path or os.environ.get("MFAPIS_CARDS_PATH") or DEFAULT_CARDS_PATH
        )
        self.changelog_path = Path(
            changelog_path or os.environ.get("MFAPIS_CHANGELOG_PATH") or DEFAULT_CHANGELOG_PATH
        )
        self.cards = self._load_cards()
        self.cards_by_id = {str(c["card_id"]): c for c in self.cards if c.get("card_id")}
        self.changelog = self._load_changelog()

    def _load_cards(self):
        if not self.cards_path.exists():
            return []
        data = json.loads(self.cards_path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []

    def _load_changelog(self):
        if not self.changelog_path.exists():
            return {"generated_at": None, "total_cards": len(self.cards), "events": []}
        data = json.loads(self.changelog_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {"generated_at": None, "total_cards": len(self.cards), "events": data}
        return {
            "generated_at": data.get("generated_at"),
            "total_cards": data.get("total_cards", len(self.cards)),
            "events": list(data.get("events") or []),
        }

    def handle_request(self, method, path, query_string=""):
        method = method.upper()
        headers = dict(CORS_HEADERS)
        headers["Content-Type"] = "application/json; charset=utf-8"

        if method == "OPTIONS":
            return 204, headers, None
        if method != "GET":
            return 405, headers, {"error": "method not allowed"}

        parsed = urlsplit(path)
        clean_path = parsed.path.rstrip("/") or "/"
        qs = query_string if query_string else parsed.query
        params = parse_qs(qs, keep_blank_values=False)

        try:
            if clean_path == "/api/v1/health":
                return 200, headers, self._handle_health()
            if clean_path == "/api/v1/cards":
                return 200, headers, self._handle_cards(params)
            if clean_path.startswith("/api/v1/cards/"):
                card_id = unquote(clean_path[len("/api/v1/cards/") :])
                return self._handle_card_detail(card_id, headers)
            if clean_path == "/api/v1/compare":
                return self._handle_compare(params, headers)
            if clean_path == "/api/v1/changelog":
                return 200, headers, self._handle_changelog(params)
            if clean_path == "/api/v1/recommend":
                return 200, headers, self._handle_recommend(params)
        except ValueError as exc:
            return 400, headers, {"error": str(exc)}

        return 404, headers, {"error": "not found"}

    def _first(self, params, key):
        vals = params.get(key)
        return vals[0] if vals else None

    def _handle_health(self):
        return {
            "status": "ok",
            "cards_count": len(self.cards),
            "changelog_events": len(self.changelog.get("events") or []),
            "changelog_generated_at": self.changelog.get("generated_at"),
        }

    def _handle_cards(self, params):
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
        for card in self.cards:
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

    def _handle_card_detail(self, card_id, headers):
        card = self.cards_by_id.get(card_id)
        if card is None:
            return 404, headers, {"error": "card not found"}
        return 200, headers, card

    def _handle_compare(self, params, headers):
        ids_raw = self._first(params, "ids")
        if not ids_raw:
            return 400, headers, {"error": "missing required query parameter: ids"}
        ids = [item.strip() for item in ids_raw.split(",") if item.strip()]
        if not ids:
            return 400, headers, {"error": "missing required query parameter: ids"}
        found = []
        missing = []
        for card_id in ids:
            card = self.cards_by_id.get(card_id)
            if card is not None:
                found.append(card)
            else:
                missing.append(card_id)
        return 200, headers, {"count": len(found), "cards": found, "missing_ids": missing}

    def _handle_changelog(self, params):
        impact = self._first(params, "impact")
        limit_raw = self._first(params, "limit")
        events = list(self.changelog.get("events") or [])
        if impact:
            events = [e for e in events if str(e.get("impact") or "").lower() == impact.lower()]
        if limit_raw is not None:
            limit = _parse_int(limit_raw, "limit", minimum=0, maximum=1000)
            events = events[:limit]
        return {
            "generated_at": self.changelog.get("generated_at"),
            "total_cards": self.changelog.get("total_cards", len(self.cards)),
            "events": events,
        }

    def _handle_recommend(self, params):
        monthly_spends = {}
        for cat in SPEND_CATEGORIES:
            raw = self._first(params, cat)
            monthly_spends[cat] = _parse_float(raw, cat, minimum=0.0) if raw is not None else 0.0

        income_raw = self._first(params, "monthly_income")
        monthly_income = _parse_float(income_raw, "monthly_income", minimum=0.0) if income_raw is not None else None
        employment_type = self._first(params, "employment_type")
        age_raw = self._first(params, "age")
        age = _parse_int(age_raw, "age", minimum=1, maximum=120) if age_raw is not None else None
        top = _parse_int(self._first(params, "top") or 10, "top", minimum=1, maximum=50)

        scored = []
        for card in self.cards:
            eligibility = _check_eligibility(
                card,
                monthly_income=monthly_income,
                employment_type=employment_type,
                age=age,
            )
            if eligibility["status"] == "ineligible":
                continue
            scored.append(_score_card(card, monthly_spends, eligibility))

        scored.sort(
            key=lambda item: (
                item["net_annual_value_inr"],
                item["annual_fee"] is not None,
                item["_sort_completeness"],
                item["card_name"] or "",
            ),
            reverse=True,
        )

        recommendations = []
        for item in scored[:top]:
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
            "evaluated_cards": len(self.cards),
            "eligible_cards": len(scored),
            "recommendations": recommendations,
        }


def create_app(cards_path=None, changelog_path=None):
    return CatalogAPI(cards_path=cards_path, changelog_path=changelog_path)


def handle_request(app, method, path, query_string=""):
    return app.handle_request(method, path, query_string=query_string)


def make_server(host="127.0.0.1", port=8000, cards_path=None, changelog_path=None):
    app = create_app(cards_path=cards_path, changelog_path=changelog_path)

    class RequestHandler(BaseHTTPRequestHandler):
        def _dispatch(self):
            status, headers, body = app.handle_request(self.command, self.path)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            if body is None:
                self.end_headers()
                return
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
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
    parser = argparse.ArgumentParser(description="Run the MFAPIs read-only REST JSON API server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--cards", type=Path, default=None, help="Path to cards.json")
    parser.add_argument("--changelog", type=Path, default=None, help="Path to changelog.json")
    args = parser.parse_args(argv)

    server = make_server(args.host, args.port, cards_path=args.cards, changelog_path=args.changelog)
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
