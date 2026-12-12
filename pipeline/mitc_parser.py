"""Extract RBI-mandated Key Fact Statement (KFS) and MITC PDF fields conservatively."""
import re
from urllib.parse import urlsplit

from pipeline.decision_fields import EXCLUSION_TOPICS, _parse_indian_amount, extract_decision_fields
from pipeline.evidence import parse

FEE_FIELDS = ("joining_fee", "annual_fee")
DECISION_SCALAR_FIELDS = (
    "annual_fee_waiver_spend",
    "forex_markup_pct",
    "interest_rate_monthly_pct",
    "interest_rate_annual_pct",
    "late_payment_fee",
    "cash_advance_fee",
)
EXCLUSION_RE = re.compile(
    r"\b(?:exclud(?:ed|ing|es)|not eligible|no (?:reward points?|cashback)|will not earn)\b",
    re.I,
)
FREE_FEE_RE = re.compile(
    r"^(joining|annual|renewal)\s+fees?\s*[:|–-]?\s*(?:free|nil|zero)\b",
    re.I,
)


def _record_mitc(payload, key, value, line, source_url):
    if payload.get(key) is not None:
        return False
    payload[key] = value
    ev = payload.setdefault("evidence", {}).setdefault(key, [])
    if line not in ev:
        ev.append(line)
    if source_url:
        payload.setdefault("field_sources", {})[key] = source_url
    return True


def _extract_lounge_spend_requirement(line):
    if line.endswith("?"):
        return None
    if not re.search(r"\blounge\b", line, re.I):
        return None
    if not re.search(
        r"\b(?:spend(?:s|ing|t)?|minimum\s+spend|spend[- ]based|retail\s+spends?)\b",
        line,
        re.I,
    ):
        return None
    if not re.search(r"\d", line):
        return None
    if _parse_indian_amount(line) is not None or re.search(
        r"\b(?:quarter|month|year|annum|calendar|preceding|previous|minimum)\b",
        line,
        re.I,
    ):
        return line
    return None


def _extract_overlimit_fee(line):
    if line.endswith("?") or not re.search(r"\d", line):
        return None
    if re.search(r"\bover[- ]?limit\s+(?:fee|fees|charge|charges|penalty)\b", line, re.I):
        return line
    if re.match(r"^over[- ]?limit\s*[:|–-]", line, re.I) and re.search(r"%|₹|inr|rs\.?", line, re.I):
        return line
    return None


def _extract_reward_redemption_fee(line):
    if line.endswith("?"):
        return None
    is_reward_redemption = (
        re.search(r"\b(?:reward(?:s|\s+points?)?|points?|cashback)\b", line, re.I)
        and re.search(r"\bredemption\b", line, re.I)
        and re.search(r"\b(?:fee|fees|charge|charges)\b", line, re.I)
    ) or bool(re.match(r"^redemption\s+(?:handling\s+)?(?:fee|fees|charge|charges)\s*[:|–-]", line, re.I))
    if not is_reward_redemption:
        return None
    amount = _parse_indian_amount(line)
    if amount is not None:
        if 0 <= amount <= 5000:
            return float(amount)
        return None
    if re.search(r"\b(?:nil|free|zero|no\s+(?:reward\s+)?redemption\s+(?:fee|charge)s?)\b", line, re.I):
        return 0.0
    return None


def _is_https_pdf_url(url):
    if not isinstance(url, str) or not url.strip():
        return False
    parts = urlsplit(url.strip())
    return parts.scheme.lower() == "https" and bool(parts.netloc) and parts.path.lower().endswith(".pdf")


def extract_mitc_fields(payload, lines, source_url=""):
    """Extract KFS/MITC fields conservatively into payload without overwriting existing values."""
    warnings = []
    payload.setdefault("evidence", {})
    payload.setdefault("field_sources", {})

    pdf_parsed, _ = parse(lines)
    # Conservative fallback for explicit "Joining/Annual fee: Free" lines not matched by parse()
    for raw in lines:
        line = " ".join(raw.split()).strip(" *-")
        if not line or len(line) > 500:
            continue
        match = FREE_FEE_RE.match(line)
        if match:
            field = "joining_fee" if match.group(1).lower() == "joining" else "annual_fee"
            if pdf_parsed.get(field) is None:
                pdf_parsed[field] = 0.0
                pdf_parsed.setdefault("evidence", {}).setdefault(field, []).append(line)

    for field in FEE_FIELDS:
        pdf_val = pdf_parsed.get(field)
        if pdf_val is None:
            continue
        existing = payload.get(field)
        if existing is not None:
            if existing != pdf_val:
                warning = f"HTML/PDF conflict: {field}"
                if warning not in warnings:
                    warnings.append(warning)
            continue
        payload[field] = pdf_val
        ev = payload["evidence"].setdefault(field, [])
        for line in pdf_parsed.get("evidence", {}).get(field, []):
            if line not in ev:
                ev.append(line)
        if source_url:
            payload["field_sources"][field] = source_url

    pdf_decisions = {}
    extract_decision_fields(pdf_decisions, lines, source_url=source_url)

    for field in DECISION_SCALAR_FIELDS:
        pdf_val = pdf_decisions.get(field)
        if pdf_val is None or payload.get(field) is not None:
            continue
        payload[field] = pdf_val
        ev = payload["evidence"].setdefault(field, [])
        for line in pdf_decisions.get("evidence", {}).get(field, []):
            if line not in ev:
                ev.append(line)
        if source_url:
            payload["field_sources"][field] = source_url

    if not payload.get("reward_exclusions") and pdf_decisions.get("reward_exclusions"):
        payload["reward_exclusions"] = list(pdf_decisions["reward_exclusions"])
        ev = payload["evidence"].setdefault("reward_exclusions", [])
        for raw in lines:
            line = " ".join(raw.split()).strip(" *")
            if not line or len(line) > 500:
                continue
            low = line.lower()
            if EXCLUSION_RE.search(line) and any(
                re.search(r"\b" + re.escape(topic) + r"\b", low) for topic in EXCLUSION_TOPICS
            ):
                if line not in ev:
                    ev.append(line)
        if source_url:
            payload["field_sources"]["reward_exclusions"] = source_url

    for raw in lines:
        line = " ".join(raw.split()).strip(" *")
        if not line or len(line) > 500:
            continue

        lounge_req = _extract_lounge_spend_requirement(line)
        if lounge_req is not None:
            _record_mitc(payload, "lounge_spend_requirement", lounge_req, line, source_url)

        overlimit = _extract_overlimit_fee(line)
        if overlimit is not None:
            _record_mitc(payload, "overlimit_fee", overlimit, line, source_url)

        redemption_fee = _extract_reward_redemption_fee(line)
        if redemption_fee is not None:
            _record_mitc(payload, "reward_redemption_fee", redemption_fee, line, source_url)

    return warnings


def enrich_from_terms_links(payload, collector, max_pdfs=2):
    """Fetch HTTPS PDF terms/MITC links via collector and enrich missing payload fields."""
    warnings = []
    if max_pdfs <= 0:
        return warnings

    pdf_urls = []
    for url in payload.get("terms_links") or []:
        if _is_https_pdf_url(url):
            cleaned = url.strip()
            if cleaned not in pdf_urls:
                pdf_urls.append(cleaned)

    docs = payload.setdefault("mitc_documents", [])
    for url in pdf_urls[:max_pdfs]:
        try:
            lines, content_hash, _kind = collector.fetch(url)
        except Exception:
            continue
        archive_path = collector.archive_path(content_hash) if hasattr(collector, "archive_path") else None
        for warning in extract_mitc_fields(payload, lines, source_url=url):
            if warning not in warnings:
                warnings.append(warning)
        docs.append(
            {
                "source_url": url,
                "content_hash": content_hash,
                "archive_path": archive_path,
            }
        )

    return warnings
