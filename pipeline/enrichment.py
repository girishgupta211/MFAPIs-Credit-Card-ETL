"""Extract issuer-agnostic facts from labelled product text and first-party links."""
import re
from urllib.parse import urljoin, urlsplit

from pipeline.decision_fields import extract_decision_fields

MONEY = r"(?:₹|INR|Rs\.?)\s*([0-9][0-9,]*(?:\.\d{1,2})?)"
LABEL = r"(joining|annual(?: renewal)?|renewal) fees?"
LABELED = re.compile(
    r"^(?:standard |the )?"
    + LABEL
    + r"(?:\s*\((?:per annum|one.time|2nd year onwards|waived if[^)]*)\))?\s*(?:2nd year onwards)?\s*[:|–-]?\s*(?:(?:is|of)\s+)?"
    + MONEY
    + r"(?=\s|[,+.(]|$)",
    re.I,
)


def enrich(payload, lines, source, card_name=""):
    issues = []
    for idx, raw in enumerate(lines):
        line = " ".join(raw.split()).strip(" *")
        if re.fullmatch(LABEL + r"(?:\s*\(waived if[^)]*\))?\s*[:|]?", line, re.I) and idx + 1 < len(lines):
            line += " " + lines[idx + 1]
        if len(line) > 600:
            continue
        if re.search(r"\bno joining (?:fees? )?(?:and|or) (?:no )?annual fees?\b", line, re.I) and not re.search(
            r"\b(if|provided|unless|only|however)\b", line, re.I
        ):
            fees = {"annual_fee": 0, "joining_fee": 0}
        else:
            match = LABELED.match(line)
            fees = (
                {
                    ("joining_fee" if match[1].lower() == "joining" or "(one-time)" in line.lower() else "annual_fee"): float(
                        match[2].replace(",", "")
                    )
                }
                if match
                else {}
            )
        paired = re.match(r"^joining(?: fee)?\s*/\s*(?:renewal|annual)(?: membership)? fees?\s*(?:of)?[\s:|–-]*" + MONEY, line, re.I)
        if paired:
            fees = dict.fromkeys(("joining_fee", "annual_fee"), float(paired[1].replace(",", "")))
        annual = re.match(r"^annual (?:card )?membership fee[\s:|–-]*" + MONEY, line, re.I)
        if annual:
            fees["annual_fee"] = float(annual[1].replace(",", ""))
        # Multiple fee variants cannot be represented by one unconditional amount.
        if fees and re.search(r"/\s*(nil|zero|free|₹|INR|[0-9])", line, re.I):
            if line not in payload.setdefault("fee_options", []):
                payload["fee_options"].append(line)
            fees = {}
        for key, value in fees.items():
            if payload[key] not in (None, value):
                issues.append("conflicting " + key)
            else:
                payload[key] = value
                evidence = payload["evidence"].setdefault(key, [])
                if line not in evidence:
                    evidence.append(line)
        income = re.fullmatch(
            r"(?:an? )?(salaried|self[- ]employed) individual with (?:an? )?(monthly|annual) income of " + MONEY + r"[.]?",
            line,
            re.I,
        )
        if income:
            field = "minimum_monthly_salary" if income[2].lower() == "monthly" else "minimum_annual_income"
            rule = {
                "employment_type": income[1].lower().replace(" ", "-"),
                field: float(income[3].replace(",", "")),
                "income_evidence": line,
            }
            if rule not in payload.setdefault("eligibility_rules", []):
                payload["eligibility_rules"].append(rule)
        points = re.match(
            r"^(?:earn|get|enjoy) (up to )?(\d+(?:\.\d+)?) (?:membership )?reward points? (?:on every|per|for every) "
            + MONEY
            + r"(?:\s|/|$)",
            line,
            re.I,
        )
        if points:
            rule = dict(
                reward_type="points",
                reward_rate=float(points[2]),
                reward_unit="points per INR " + points[3],
                rate_is_maximum=bool(points[1]),
                spend_category=None,
                monthly_cap=None,
                exclusions=None,
                evidence=line,
                source_url=source,
            )
            if rule not in payload["rewards"]:
                payload["rewards"].append(rule)
        if (
            re.search(r"\b(?:reward points?|cashback|cashpoints)\b", line, re.I)
            and re.search(r"\d", line)
            and len(line) <= 300
            and not line.endswith("?")
        ):
            if line not in payload.setdefault("reward_notes", []):
                payload["reward_notes"].append(line)
        if (
            re.search(
                r"\b(?:minimum salary|monthly salary|salaried individual|self.employed individual|years of age|annual income|registered GST)\b",
                line,
                re.I,
            )
            and len(line) <= 300
            and not line.endswith("?")
        ):
            if line not in payload.setdefault("eligibility_notes", []):
                payload["eligibility_notes"].append(line)
        if (
            re.search(r"\b(?:discount|off)\b", line, re.I)
            and re.search(
                r"\b(?:Amazon|Flipkart|Swiggy|Zomato|EazyDiner|PVR|INOX|BookMyShow|MakeMyTrip|PayEazy)\b",
                line,
                re.I,
            )
            and re.search(r"\d", line)
            and len(line) <= 350
            and not line.endswith("?")
        ):
            offer = dict(description=line, source_url=source)
            if offer not in payload["merchant_offers"]:
                payload["merchant_offers"].append(offer)
    extract_decision_fields(payload, lines, source_url=source, card_name=card_name)
    return sorted(set(issues))


def product_links(region, source):
    host = urlsplit(source).hostname or ""
    domain = host.removeprefix("www.")
    links = {"application_links": [], "terms_links": []}
    for tag in region.select("a[href]"):
        label = " ".join(tag.stripped_strings) or tag.get("aria-label", "")
        url = urljoin(source, tag["href"])
        target = urlsplit(url)
        if target.scheme != "https" or target.username or not (
            target.hostname == domain or (target.hostname or "").endswith("." + domain)
        ):
            continue
        if tag["href"].startswith("#"):
            continue
        kind = None
        if re.fullmatch(r"apply(?: now| online| here| for (?:this|the) card)?", label.strip(), re.I):
            kind = "application_links"
        elif re.search(r"terms (?:and|&) conditions|key fact statement|most important terms|\bMITC\b", label, re.I):
            kind = "terms_links"
        if kind and url not in links[kind]:
            links[kind].append(url)
    return links
