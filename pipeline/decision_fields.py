"""Extract consumer decision-making fields (waivers, forex, APR, lounges, perks, exclusions)."""
import re

MONEY = r"(?:₹|INR|Rs\.?)\s*([0-9][0-9,]*(?:\.\d{1,2})?)"
LAKH = r"(?:₹|INR|Rs\.?)\s*(\d+(?:\.\d+)?)\s*(?:lakh|lac)s?"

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
    ("fuel", r"\b(?:fuel|hpcl|iocl|bpcl|indian\s?oil|petrol)\b"),
    ("dining", r"\b(?:dining|eazydiner|swiggy|zomato|restaurant)\b"),
    ("shopping", r"\b(?:shopping|amazon|flipkart|myntra|nykaa|retail|online\s+spends?)\b"),
    ("entertainment", r"\b(?:pvr|inox|bookmyshow|movies?|entertainment)\b"),
    ("secured", r"\b(?:fixed deposit|fd[- ]backed|against fd|secured credit card)\b"),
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


def _parse_indian_amount(line):
    lakh = re.search(LAKH, line, re.I)
    if lakh:
        return round(float(lakh.group(1)) * 100000, 2)
    amt = re.search(MONEY, line, re.I)
    if amt:
        return float(amt.group(1).replace(",", ""))
    return None


def _record(payload, key, value, line):
    if payload.get(key) is None:
        payload[key] = value
    ev = payload.setdefault("evidence", {}).setdefault(key, [])
    if line not in ev:
        ev.append(line)


def extract_decision_fields(payload, lines, source_url="", card_name=""):
    """Populate consumer decision fields conservatively with source-line evidence."""
    networks = list(payload.get("card_network") or [])
    categories = list(payload.get("card_category") or [])
    welcome = list(payload.get("welcome_benefits") or [])
    milestones = list(payload.get("milestone_benefits") or [])
    exclusions = list(payload.get("reward_exclusions") or [])

    identity_text = f"{card_name} {source_url}"
    for net_name, pat in NETWORK_PATTERNS:
        if re.search(pat, identity_text, re.I) and net_name not in networks:
            networks.append(net_name)

    for cat_name, pat in CATEGORY_KEYWORDS:
        if re.search(pat, identity_text, re.I) and cat_name not in categories:
            categories.append(cat_name)

    for raw in lines:
        line = " ".join(raw.split()).strip(" *")
        if not line or len(line) > 500:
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

        # Annual / renewal fee waiver spend threshold
        if re.search(r"\b(?:waive[ds]?|waiver|reversed?|reversal)\b", line, re.I) and re.search(
            r"\b(?:annual|renewal|membership)\s+fee\b|\bspend(?:s|ing)?\b", line, re.I
        ):
            amount = _parse_indian_amount(line)
            if amount is not None and amount >= 10000:
                _record(payload, "annual_fee_waiver_spend", amount, line)

        # Foreign currency / forex markup fee percentage
        if re.search(r"\b(?:forex|foreign currency|foreign exchange|cross[- ]currency)\b", line, re.I) and re.search(
            r"\b(?:mark[- ]?up|fee|charge)\b|%", line, re.I
        ):
            zero_forex = re.search(r"\b(?:zero|nil|0(?:\.0+)?%)\b", line, re.I)
            pct = re.search(r"(\d+(?:\.\d{1,2})?)\s*%", line)
            if pct:
                val = float(pct.group(1))
                if val <= 10:
                    _record(payload, "forex_markup_pct", val, line)
            elif zero_forex:
                _record(payload, "forex_markup_pct", 0.0, line)

        # Revolving interest rate (monthly & annual APR)
        if re.search(r"\b(?:interest rate|finance charge|revolving credit|apr)\b", line, re.I):
            monthly = re.search(r"(\d+(?:\.\d{1,2})?)\s*%\s*(?:per month|p\.?m\.?|monthly)", line, re.I)
            annual = re.search(r"(\d+(?:\.\d{1,2})?)\s*%\s*(?:per annum|p\.?a\.?|annually|apr)", line, re.I)
            if monthly and float(monthly.group(1)) <= 10:
                _record(payload, "interest_rate_monthly_pct", float(monthly.group(1)), line)
            if annual and float(annual.group(1)) <= 100:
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

        # Reward point value in INR (e.g., "1 Reward Point = ₹0.25" or "1 RP = Re. 1")
        rp_val = re.search(
            r"\b1\s+(?:reward\s+point|rp|edge\s+reward\s+point|cash\s?point|cv\s+point)\s*(?:=|equals|worth|is)\s*"
            r"(?:up\s*to\s*)?(?:₹|INR|Rs\.?|Re\.?)\s*(\d+(?:\.\d{1,3})?)",
            line,
            re.I,
        )
        if rp_val:
            val = float(rp_val.group(1))
            if 0 < val <= 100:
                _record(payload, "reward_point_value_inr", val, line)

        # Structured domestic & international airport lounge visit counts
        if "lounge" in low:
            dom = re.search(
                r"\b(\d{1,2})\s+(?:complimentary\s+|free\s+)?domestic\s+(?:airport\s+)?lounge(?:\s+access|\s+visits?)?",
                line,
                re.I,
            )
            if dom:
                _record(payload, "domestic_lounge_visits", int(dom.group(1)), line)
            intl = re.search(
                r"\b(\d{1,2})\s+(?:complimentary\s+|free\s+)?international\s+(?:airport\s+)?lounge(?:\s+access|\s+visits?)?",
                line,
                re.I,
            )
            if intl:
                _record(payload, "international_lounge_visits", int(intl.group(1)), line)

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
        if re.search(
            r"\b(?:exclud(?:ed|ing|es)|not eligible|no (?:reward points?|cashback)|will not earn)\b",
            line,
            re.I,
        ):
            for topic in EXCLUSION_TOPICS:
                if re.search(r"\b" + re.escape(topic) + r"\b", low) and topic not in exclusions:
                    exclusions.append(topic)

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
