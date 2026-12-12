"""Catalog Quality Scoring, Financial Anomaly Detection, and Live ETL Telemetry Engine.

Evaluates every credit card record in the catalog with a transparent, weighted
0-100 Decision-Readiness Score across 6 dimensions, runs read-only financial
sanity checks without mutating records, and aggregates catalog-wide and
operational ETL telemetry.

Zero external dependencies — Python standard library only.

CLI usage:
  python -m pipeline.quality_engine \\
      --input data/cards.json \\
      --output docs/data/telemetry.json [--json]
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
DEFAULT_OUTPUT_PATH = Path("docs/data/telemetry.json")
DEFAULT_DLQ_PATH = Path("artifacts/dlq.json")
DEFAULT_SCHEDULER_STATE_PATH = Path("artifacts/scheduler_state.json")
DEFAULT_AUTO_HEAL_STATE_PATH = Path("artifacts/auto_heal_state.json")
DEFAULT_HTTP_CACHE_PATH = Path("artifacts/http_cache.json")

GRADE_ORDER: tuple[str, ...] = ("A+", "A", "B", "C", "D")
SEVERITY_ORDER: tuple[str, ...] = ("high", "medium", "low")
SEVERITY_RANK: dict[str, int] = {"high": 0, "medium": 1, "low": 2}

DIMENSIONS_MAX: dict[str, int] = {
    "fees_and_waiver": 25,
    "rates_and_charges": 20,
    "rewards_and_exclusions": 20,
    "perks_and_lounges": 15,
    "identity_and_eligibility": 10,
    "provenance_and_links": 10,
}

KEY_DECISION_FIELDS: tuple[str, ...] = (
    "joining_fee",
    "annual_fee",
    "annual_fee_waiver_spend",
    "forex_markup_pct",
    "interest_rate_monthly_pct",
    "interest_rate_annual_pct",
    "fuel_surcharge_waiver_pct",
    "late_payment_fee",
    "cash_advance_fee",
    "addon_card_fee",
    "rewards",
    "reward_notes",
    "reward_point_value_inr",
    "reward_exclusions",
    "benefits",
    "domestic_lounge_visits",
    "international_lounge_visits",
    "lounge_spend_requirement",
    "welcome_benefits",
    "milestone_benefits",
    "card_network",
    "card_category",
    "upi_enabled",
    "eligibility_rules",
    "eligibility_notes",
    "minimum_monthly_salary",
    "minimum_annual_income",
    "minimum_age",
    "maximum_age",
    "terms_links",
    "application_links",
    "evidence",
)

HIGH_VALUE_GAP_FIELDS: tuple[str, ...] = (
    "joining_fee",
    "annual_fee",
    "annual_fee_waiver_spend",
    "forex_markup_pct",
    "interest_rate_monthly_pct",
    "interest_rate_annual_pct",
    "fuel_surcharge_waiver_pct",
    "late_payment_fee",
    "cash_advance_fee",
    "addon_card_fee",
    "rewards",
    "reward_point_value_inr",
    "reward_exclusions",
    "benefits",
    "domestic_lounge_visits",
    "international_lounge_visits",
    "welcome_benefits",
    "milestone_benefits",
    "card_network",
    "card_category",
    "eligibility_rules",
    "minimum_monthly_salary",
    "minimum_annual_income",
    "terms_links",
    "application_links",
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_AMP_ENTITY_RE = re.compile(r"&amp;", re.IGNORECASE)
_MAX_CARD_NAME_LENGTH = 85

_MAX_REASONABLE_FEE_INR = 250_000.0
_MAX_FOREX_PCT = 10.0
_MAX_MONTHLY_APR_PCT = 8.0
_MAX_ANNUAL_APR_PCT = 96.0
_APR_MISMATCH_TOLERANCE_PCT = 4.0
_MIN_VALID_AGE = 18
_MAX_VALID_AGE = 90
_MAX_REASONABLE_LOUNGE_VISITS = 100
_ANOMALY_SAMPLE_LIMIT = 25
_TOP_GAPS_LIMIT = 10


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_float(value: Any) -> float | None:
    """Safely coerce a numeric value to finite float, excluding booleans."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _is_populated(value: Any) -> bool:
    """Return True if a field holds a real, non-empty value (0 and 0.0 count as populated)."""
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set)):
        return any(_is_populated(item) for item in value)
    if isinstance(value, dict):
        return any(_is_populated(v) for v in value.values())
    return True


def _has_structured_rewards(value: Any) -> bool:
    """Return True when ``rewards`` contains at least one non-empty structured dict entry."""
    if not isinstance(value, list):
        return False
    return any(isinstance(item, dict) and _is_populated(item) for item in value)


def _has_fee_evidence(card: dict[str, Any]) -> bool:
    """Return True if ``card['evidence']`` contains non-empty evidence for any fee field."""
    evidence = card.get("evidence")
    if not isinstance(evidence, dict):
        return False
    return any("fee" in str(key).lower() and _is_populated(val) for key, val in evidence.items())


def _score_to_grade(score: float) -> str:
    if score >= 85:
        return "A+"
    if score >= 72:
        return "A"
    if score >= 58:
        return "B"
    if score >= 42:
        return "C"
    return "D"


def _pct(numerator: int | float, denominator: int | float) -> float:
    if not denominator:
        return 0.0
    return round((float(numerator) / float(denominator)) * 100.0, 2)


def score_card_quality(card: dict[str, Any]) -> dict[str, Any]:
    """Compute the weighted 0-100 Decision-Readiness Score across 6 dimensions.

    Strictly read-only; never mutates ``card``.
    """
    if not isinstance(card, dict):
        raise TypeError("card must be a dict")

    missing_high_value_fields: list[str] = []

    # 1. fees_and_waiver (25 pts)
    joining_fee = _to_float(card.get("joining_fee"))
    annual_fee = _to_float(card.get("annual_fee"))
    waiver_spend = _to_float(card.get("annual_fee_waiver_spend"))

    fees_score = 0
    if joining_fee is not None:
        fees_score += 8
    else:
        missing_high_value_fields.append("joining_fee")

    if annual_fee is not None:
        fees_score += 10
    else:
        missing_high_value_fields.append("annual_fee")

    if waiver_spend is not None or (annual_fee is not None and annual_fee == 0.0):
        fees_score += 5
    else:
        missing_high_value_fields.append("annual_fee_waiver_spend")

    if _is_populated(card.get("fee_options")) or _has_fee_evidence(card):
        fees_score += 2

    # 2. rates_and_charges (20 pts)
    forex = _to_float(card.get("forex_markup_pct"))
    apr_monthly = _to_float(card.get("interest_rate_monthly_pct"))
    apr_annual = _to_float(card.get("interest_rate_annual_pct"))
    fuel_waiver = _to_float(card.get("fuel_surcharge_waiver_pct"))
    has_ancillary_fee = (
        _is_populated(card.get("late_payment_fee"))
        or _is_populated(card.get("cash_advance_fee"))
        or _is_populated(card.get("addon_card_fee"))
    )

    rates_score = 0
    if forex is not None:
        rates_score += 7
    else:
        missing_high_value_fields.append("forex_markup_pct")

    if apr_monthly is not None or apr_annual is not None:
        rates_score += 5
    else:
        missing_high_value_fields.append("interest_rate_monthly_pct")

    if fuel_waiver is not None:
        rates_score += 4
    else:
        missing_high_value_fields.append("fuel_surcharge_waiver_pct")

    if has_ancillary_fee:
        rates_score += 4
    else:
        missing_high_value_fields.append("late_payment_fee")

    # 3. rewards_and_exclusions (20 pts)
    rewards_score = 0
    if _has_structured_rewards(card.get("rewards")):
        rewards_score += 10
    else:
        missing_high_value_fields.append("rewards")

    if _is_populated(card.get("reward_notes")) or _to_float(card.get("reward_point_value_inr")) is not None:
        rewards_score += 5
    else:
        missing_high_value_fields.append("reward_point_value_inr")

    if _is_populated(card.get("reward_exclusions")):
        rewards_score += 5
    else:
        missing_high_value_fields.append("reward_exclusions")

    # 4. perks_and_lounges (15 pts)
    dom_lounge = _to_float(card.get("domestic_lounge_visits"))
    intl_lounge = _to_float(card.get("international_lounge_visits"))

    perks_score = 0
    if _is_populated(card.get("benefits")):
        perks_score += 6
    else:
        missing_high_value_fields.append("benefits")

    if dom_lounge is not None or intl_lounge is not None:
        perks_score += 5
    else:
        missing_high_value_fields.append("domestic_lounge_visits")

    if _is_populated(card.get("welcome_benefits")) or _is_populated(card.get("milestone_benefits")):
        perks_score += 4
    else:
        missing_high_value_fields.append("welcome_benefits")

    # 5. identity_and_eligibility (10 pts)
    identity_score = 0
    if _is_populated(card.get("card_network")):
        identity_score += 4
    else:
        missing_high_value_fields.append("card_network")

    if _is_populated(card.get("card_category")):
        identity_score += 3
    else:
        missing_high_value_fields.append("card_category")

    has_eligibility = (
        _is_populated(card.get("eligibility_rules"))
        or _to_float(card.get("minimum_monthly_salary")) is not None
        or _to_float(card.get("minimum_annual_income")) is not None
        or _is_populated(card.get("eligibility_notes"))
    )
    if has_eligibility:
        identity_score += 3
    else:
        missing_high_value_fields.append("eligibility_rules")

    # 6. provenance_and_links (10 pts)
    provenance_score = 0
    has_official_url = _is_populated(card.get("official_url"))
    has_source_url = _is_populated(card.get("source_url"))
    if has_official_url and has_source_url:
        provenance_score += 3
    elif has_official_url:
        provenance_score += 2
        missing_high_value_fields.append("source_url")
    elif has_source_url:
        provenance_score += 1
        missing_high_value_fields.append("official_url")
    else:
        missing_high_value_fields.append("official_url")
        missing_high_value_fields.append("source_url")

    if _is_populated(card.get("terms_links")):
        provenance_score += 4
    else:
        missing_high_value_fields.append("terms_links")

    if _is_populated(card.get("application_links")) or _is_populated(card.get("evidence")):
        provenance_score += 3
    else:
        missing_high_value_fields.append("evidence")

    raw_dimensions = {
        "fees_and_waiver": fees_score,
        "rates_and_charges": rates_score,
        "rewards_and_exclusions": rewards_score,
        "perks_and_lounges": perks_score,
        "identity_and_eligibility": identity_score,
        "provenance_and_links": provenance_score,
    }

    dimensions = {
        name: {
            "score": dim_score,
            "max": DIMENSIONS_MAX[name],
            "pct": _pct(dim_score, DIMENSIONS_MAX[name]),
        }
        for name, dim_score in raw_dimensions.items()
    }

    total_score = sum(raw_dimensions.values())
    grade = _score_to_grade(total_score)

    return {
        "card_id": card.get("card_id"),
        "issuer": card.get("issuer"),
        "card_name": card.get("card_name"),
        "score": total_score,
        "grade": grade,
        "dimensions": dimensions,
        "missing_high_value_fields": missing_high_value_fields,
    }


def audit_card_anomalies(card: dict[str, Any]) -> list[dict[str, Any]]:
    """Run strictly read-only financial and schema sanity checks on a card record.

    Never mutates ``card``.
    """
    if not isinstance(card, dict):
        raise TypeError("card must be a dict")

    card_id = card.get("card_id")
    issuer = card.get("issuer")
    card_name = card.get("card_name")
    anomalies: list[dict[str, Any]] = []

    def _add(code: str, severity: str, field: str, value: Any, message: str) -> None:
        anomalies.append(
            {
                "card_id": card_id,
                "issuer": issuer,
                "card_name": card_name,
                "code": code,
                "severity": severity,
                "field": field,
                "value": value,
                "message": message,
            }
        )

    # 1 & 2. negative_fee / extreme_fee
    joining_fee = _to_float(card.get("joining_fee"))
    annual_fee = _to_float(card.get("annual_fee"))
    for fee_field, fee_val in (("joining_fee", joining_fee), ("annual_fee", annual_fee)):
        if fee_val is None:
            continue
        if fee_val < 0:
            _add(
                "negative_fee",
                "high",
                fee_field,
                fee_val,
                f"{fee_field} cannot be negative ({fee_val})",
            )
        elif fee_val > _MAX_REASONABLE_FEE_INR:
            _add(
                "extreme_fee",
                "high",
                fee_field,
                fee_val,
                f"{fee_field} exceeds reasonable ceiling of {_MAX_REASONABLE_FEE_INR:,.0f} INR ({fee_val:,.2f})",
            )

    # 3. invalid_forex
    forex = _to_float(card.get("forex_markup_pct"))
    if forex is not None and (forex < 0 or forex > _MAX_FOREX_PCT):
        _add(
            "invalid_forex",
            "high",
            "forex_markup_pct",
            forex,
            f"forex_markup_pct ({forex}%) is outside valid range [0, {_MAX_FOREX_PCT}]",
        )

    # 4 & 5. invalid_apr & apr_mismatch
    monthly_apr = _to_float(card.get("interest_rate_monthly_pct"))
    annual_apr = _to_float(card.get("interest_rate_annual_pct"))
    if monthly_apr is not None and (monthly_apr <= 0 or monthly_apr > _MAX_MONTHLY_APR_PCT):
        _add(
            "invalid_apr",
            "high",
            "interest_rate_monthly_pct",
            monthly_apr,
            f"interest_rate_monthly_pct ({monthly_apr}%) is outside valid range (0, {_MAX_MONTHLY_APR_PCT}]",
        )
    if annual_apr is not None and (annual_apr <= 0 or annual_apr > _MAX_ANNUAL_APR_PCT):
        _add(
            "invalid_apr",
            "high",
            "interest_rate_annual_pct",
            annual_apr,
            f"interest_rate_annual_pct ({annual_apr}%) is outside valid range (0, {_MAX_ANNUAL_APR_PCT}]",
        )
    if monthly_apr is not None and annual_apr is not None:
        implied_simple = monthly_apr * 12.0
        implied_compounded = ((1.0 + monthly_apr / 100.0) ** 12 - 1.0) * 100.0 if monthly_apr > -100 else implied_simple
        diff_simple = abs(annual_apr - implied_simple)
        diff_compounded = abs(annual_apr - implied_compounded)
        if min(diff_simple, diff_compounded) > _APR_MISMATCH_TOLERANCE_PCT:
            _add(
                "apr_mismatch",
                "medium",
                "interest_rate_annual_pct",
                {"monthly_pct": monthly_apr, "annual_pct": annual_apr},
                (
                    f"Annual APR ({annual_apr}%) differs from both simple 12x ({implied_simple:.2f}%) "
                    f"and compounded effective APR ({implied_compounded:.2f}%)"
                ),
            )

    # 6. invalid_age_range
    min_age = _to_float(card.get("minimum_age"))
    max_age = _to_float(card.get("maximum_age"))
    if min_age is not None and max_age is not None:
        reasons: list[str] = []
        if min_age >= max_age:
            reasons.append(f"minimum_age ({min_age:g}) >= maximum_age ({max_age:g})")
        if min_age < _MIN_VALID_AGE or min_age > _MAX_VALID_AGE:
            reasons.append(f"minimum_age ({min_age:g}) outside [{_MIN_VALID_AGE}, {_MAX_VALID_AGE}]")
        if max_age < _MIN_VALID_AGE or max_age > _MAX_VALID_AGE:
            reasons.append(f"maximum_age ({max_age:g}) outside [{_MIN_VALID_AGE}, {_MAX_VALID_AGE}]")
        if reasons:
            _add(
                "invalid_age_range",
                "high",
                "age_range",
                {"minimum_age": min_age, "maximum_age": max_age},
                "Invalid age range: " + "; ".join(reasons),
            )
    elif min_age is not None and (min_age < _MIN_VALID_AGE or min_age > _MAX_VALID_AGE):
        _add(
            "invalid_age_range",
            "high",
            "minimum_age",
            min_age,
            f"minimum_age ({min_age:g}) is outside valid range [{_MIN_VALID_AGE}, {_MAX_VALID_AGE}]",
        )
    elif max_age is not None and (max_age < _MIN_VALID_AGE or max_age > _MAX_VALID_AGE):
        _add(
            "invalid_age_range",
            "high",
            "maximum_age",
            max_age,
            f"maximum_age ({max_age:g}) is outside valid range [{_MIN_VALID_AGE}, {_MAX_VALID_AGE}]",
        )

    # 7. extreme_lounge_count
    dom_lounge = _to_float(card.get("domestic_lounge_visits"))
    intl_lounge = _to_float(card.get("international_lounge_visits"))
    for lounge_field, lounge_val in (
        ("domestic_lounge_visits", dom_lounge),
        ("international_lounge_visits", intl_lounge),
    ):
        if lounge_val is not None and lounge_val > _MAX_REASONABLE_LOUNGE_VISITS:
            _add(
                "extreme_lounge_count",
                "medium",
                lounge_field,
                lounge_val,
                f"{lounge_field} ({lounge_val:g}) exceeds reasonable ceiling of {_MAX_REASONABLE_LOUNGE_VISITS}",
            )

    # 8. html_leak_in_name
    if isinstance(card_name, str) and card_name:
        name_issues: list[str] = []
        if _HTML_TAG_RE.search(card_name):
            name_issues.append("contains HTML tags")
        if _AMP_ENTITY_RE.search(card_name):
            name_issues.append("contains unescaped '&amp;' HTML entity")
        if len(card_name.strip()) > _MAX_CARD_NAME_LENGTH:
            name_issues.append(f"exceeds {_MAX_CARD_NAME_LENGTH} characters ({len(card_name.strip())} chars)")
        if name_issues:
            _add(
                "html_leak_in_name",
                "medium",
                "card_name",
                card_name,
                "Suspicious card_name: " + ", ".join(name_issues),
            )

    # 9. missing_evidence_for_fees
    if joining_fee is not None or annual_fee is not None:
        evidence = card.get("evidence")
        if not isinstance(evidence, dict) or not _is_populated(evidence):
            populated_fee_fields = [
                f
                for f, v in (("joining_fee", joining_fee), ("annual_fee", annual_fee))
                if v is not None
            ]
            _add(
                "missing_evidence_for_fees",
                "low",
                "evidence",
                evidence,
                f"Fee field(s) {', '.join(populated_fee_fields)} populated without non-empty evidence dict",
            )

    return anomalies


def _safe_load_json(path: str | Path | None) -> Any | None:
    if path is None:
        return None
    file_path = Path(path)
    if not file_path.exists() or not file_path.is_file():
        return None
    try:
        return json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _read_dlq_count(dlq_path: str | Path | None) -> int:
    data = _safe_load_json(dlq_path)
    if data is None:
        return 0
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("entries", "items", "failures", "dead_letters", "records", "jobs", "urls"):
            val = data.get(key)
            if isinstance(val, (list, dict)):
                return len(val)
        count = data.get("count")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            return count
        metadata_keys = {"version", "updated_at", "generated_at", "status"}
        non_meta = [k for k in data if k not in metadata_keys]
        return len(non_meta)
    return 0


def _read_http_cache_entries(http_cache_path: str | Path | None) -> int:
    data = _safe_load_json(http_cache_path)
    if data is None:
        return 0
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("entries", "urls", "items", "cache", "records"):
            val = data.get(key)
            if isinstance(val, (list, dict)):
                return len(val)
        count = data.get("count")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            return count
        metadata_keys = {"version", "updated_at", "generated_at"}
        non_meta = [k for k in data if k not in metadata_keys]
        return len(non_meta)
    return 0


def _read_last_scheduler_run(scheduler_state_path: str | Path | None) -> dict[str, Any] | None:
    data = _safe_load_json(scheduler_state_path)
    if not isinstance(data, dict):
        return None

    recent_runs = data.get("recent_runs")
    if isinstance(recent_runs, list) and recent_runs:
        for candidate in reversed(recent_runs):
            if isinstance(candidate, dict):
                summary: dict[str, Any] = {
                    "job": candidate.get("job"),
                    "status": candidate.get("status"),
                    "started_at": candidate.get("started_at"),
                    "finished_at": candidate.get("finished_at") or data.get("updated_at"),
                    "duration_ms": candidate.get("duration_ms"),
                }
                if candidate.get("error"):
                    summary["error"] = candidate.get("error")
                return summary

    jobs = data.get("jobs")
    if isinstance(jobs, dict) and jobs:
        best_job: str | None = None
        best_info: dict[str, Any] | None = None
        best_ts = ""
        for job_name, info in jobs.items():
            if not isinstance(info, dict):
                continue
            ts = str(info.get("last_finished_at") or info.get("last_run_at") or "")
            if best_info is None or ts > best_ts:
                best_job = str(job_name)
                best_info = info
                best_ts = ts
        if best_info is not None and (best_info.get("last_run_at") or best_info.get("last_finished_at") or best_info.get("last_status")):
            summary = {
                "job": best_job,
                "status": best_info.get("last_status"),
                "started_at": best_info.get("last_run_at"),
                "finished_at": best_info.get("last_finished_at") or data.get("updated_at"),
                "duration_ms": best_info.get("last_duration_ms"),
            }
            if best_info.get("last_error"):
                summary["error"] = best_info.get("last_error")
            return summary

    if data.get("last_run_at") or data.get("updated_at"):
        summary = {
            "job": data.get("job"),
            "status": data.get("status"),
            "started_at": data.get("last_run_at"),
            "finished_at": data.get("updated_at") or data.get("last_run_at"),
            "duration_ms": data.get("duration_ms"),
        }
        if data.get("error"):
            summary["error"] = data.get("error")
        return summary

    return None


def _read_last_auto_heal_status(auto_heal_state_path: str | Path | None) -> str | None:
    data = _safe_load_json(auto_heal_state_path)
    if not isinstance(data, dict):
        return None
    last_report = data.get("last_report")
    if isinstance(last_report, dict) and last_report.get("status"):
        return str(last_report["status"])
    if data.get("status"):
        return str(data["status"])
    if data.get("last_status"):
        return str(data["last_status"])
    return None


def build_catalog_telemetry(
    cards: list[dict[str, Any]],
    *,
    dlq_path: str | Path | None = None,
    scheduler_state_path: str | Path | None = None,
    auto_heal_state_path: str | Path | None = None,
    http_cache_path: str | Path | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Compute comprehensive catalog quality, anomaly, gap, and ETL operational telemetry."""
    card_list = [c for c in (cards or []) if isinstance(c, dict)]
    total_cards = len(card_list)
    timestamp = generated_at or _utc_now()

    scores: list[int] = []
    grade_distribution: dict[str, int] = {g: 0 for g in GRADE_ORDER}
    field_counts: dict[str, int] = {field: 0 for field in KEY_DECISION_FIELDS}
    issuer_buckets: dict[str, dict[str, Any]] = {}
    all_anomalies: list[dict[str, Any]] = []

    for card in card_list:
        quality = score_card_quality(card)
        card_anomalies = audit_card_anomalies(card)

        scores.append(quality["score"])
        grade_distribution[quality["grade"]] += 1
        all_anomalies.extend(card_anomalies)

        for field in KEY_DECISION_FIELDS:
            if field == "rewards":
                populated = _has_structured_rewards(card.get("rewards"))
            else:
                populated = _is_populated(card.get(field))
            if populated:
                field_counts[field] += 1

        issuer_name = str(card.get("issuer") or "").strip() or "Unknown"
        bucket = issuer_buckets.setdefault(
            issuer_name,
            {
                "card_count": 0,
                "score_sum": 0,
                "fee_covered": 0,
                "forex_covered": 0,
                "lounge_covered": 0,
                "rewards_covered": 0,
                "anomaly_count": 0,
            },
        )
        bucket["card_count"] += 1
        bucket["score_sum"] += quality["score"]
        bucket["anomaly_count"] += len(card_anomalies)

        if _to_float(card.get("joining_fee")) is not None or _to_float(card.get("annual_fee")) is not None:
            bucket["fee_covered"] += 1
        if _to_float(card.get("forex_markup_pct")) is not None:
            bucket["forex_covered"] += 1
        if (
            _to_float(card.get("domestic_lounge_visits")) is not None
            or _to_float(card.get("international_lounge_visits")) is not None
        ):
            bucket["lounge_covered"] += 1
        if _has_structured_rewards(card.get("rewards")):
            bucket["rewards_covered"] += 1

    avg_score = round(sum(scores) / total_cards, 2) if total_cards else 0.0
    median_score = round(float(statistics.median(scores)), 2) if total_cards else 0.0

    # Field fill rates sorted by fill_pct DESC, field ASC
    raw_fill_items = [
        (field, count, _pct(count, total_cards))
        for field, count in field_counts.items()
    ]
    raw_fill_items.sort(key=lambda item: (-item[2], item[0]))
    field_fill_rates = {
        field: {"count": count, "pct": pct}
        for field, count, pct in raw_fill_items
    }

    # Issuer scorecard sorted by card_count DESC (then avg_quality_score DESC, issuer ASC)
    issuer_scorecard: list[dict[str, Any]] = []
    for issuer_name, bucket in issuer_buckets.items():
        count = bucket["card_count"]
        issuer_avg = round(bucket["score_sum"] / count, 2) if count else 0.0
        issuer_scorecard.append(
            {
                "issuer": issuer_name,
                "card_count": count,
                "avg_quality_score": issuer_avg,
                "grade": _score_to_grade(issuer_avg),
                "fee_coverage_pct": _pct(bucket["fee_covered"], count),
                "forex_coverage_pct": _pct(bucket["forex_covered"], count),
                "lounge_coverage_pct": _pct(bucket["lounge_covered"], count),
                "rewards_coverage_pct": _pct(bucket["rewards_covered"], count),
                "anomaly_count": bucket["anomaly_count"],
            }
        )
    issuer_scorecard.sort(
        key=lambda row: (-row["card_count"], -row["avg_quality_score"], row["issuer"])
    )

    # Anomaly rollups & prioritized top-25 sample
    by_severity: dict[str, int] = {sev: 0 for sev in SEVERITY_ORDER}
    code_counter: Counter[str] = Counter()
    for item in all_anomalies:
        sev = item.get("severity", "low")
        if sev in by_severity:
            by_severity[sev] += 1
        code_counter[str(item.get("code") or "unknown")] += 1

    by_code = dict(sorted(code_counter.items(), key=lambda kv: (-kv[1], kv[0])))
    sorted_anomalies = sorted(
        all_anomalies,
        key=lambda item: (
            SEVERITY_RANK.get(str(item.get("severity")), 99),
            str(item.get("code") or ""),
            str(item.get("issuer") or ""),
            str(item.get("card_name") or ""),
        ),
    )

    # Top 10 lowest-fill high-value extraction gaps
    gap_candidates = []
    for field in HIGH_VALUE_GAP_FIELDS:
        populated = field_counts.get(field, 0)
        missing = total_cards - populated
        fill_pct = _pct(populated, total_cards)
        gap_candidates.append(
            {
                "field": field,
                "populated": populated,
                "missing": missing,
                "fill_pct": fill_pct,
            }
        )
    gap_candidates.sort(key=lambda item: (item["fill_pct"], item["field"]))
    top_extraction_gaps = gap_candidates[:_TOP_GAPS_LIMIT]

    operational = {
        "dlq_count": _read_dlq_count(dlq_path),
        "http_cache_entries": _read_http_cache_entries(http_cache_path),
        "last_scheduler_run": _read_last_scheduler_run(scheduler_state_path),
        "last_auto_heal_status": _read_last_auto_heal_status(auto_heal_state_path),
    }

    return {
        "generated_at": timestamp,
        "total_cards": total_cards,
        "total_issuers": len(issuer_buckets),
        "overall_quality": {
            "avg_score": avg_score,
            "median_score": median_score,
            "grade_distribution": grade_distribution,
        },
        "field_fill_rates": field_fill_rates,
        "issuer_scorecard": issuer_scorecard,
        "anomalies": {
            "total": len(all_anomalies),
            "by_severity": by_severity,
            "by_code": by_code,
            "sample": sorted_anomalies[:_ANOMALY_SAMPLE_LIMIT],
        },
        "top_extraction_gaps": top_extraction_gaps,
        "operational": operational,
    }


def load_cards(path: str | Path) -> list[dict[str, Any]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Expected a JSON list of cards in {path}")
    return [item for item in raw if isinstance(item, dict)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compute catalog quality scores, anomaly audits, and live ETL telemetry."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT_PATH,
        help="Path to input cards JSON catalog (default: data/cards.json)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Path to write telemetry JSON output (default: docs/data/telemetry.json)",
    )
    parser.add_argument(
        "--dlq",
        type=Path,
        default=DEFAULT_DLQ_PATH,
        help="Optional path to DLQ JSON artifact",
    )
    parser.add_argument(
        "--scheduler-state",
        type=Path,
        default=DEFAULT_SCHEDULER_STATE_PATH,
        help="Optional path to scheduler_state.json",
    )
    parser.add_argument(
        "--auto-heal-state",
        type=Path,
        default=DEFAULT_AUTO_HEAL_STATE_PATH,
        help="Optional path to auto_heal_state.json",
    )
    parser.add_argument(
        "--http-cache",
        type=Path,
        default=DEFAULT_HTTP_CACHE_PATH,
        help="Optional path to http_cache.json",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the generated telemetry JSON payload to stdout",
    )
    args = parser.parse_args(argv)

    cards = load_cards(args.input)
    telemetry = build_catalog_telemetry(
        cards,
        dlq_path=args.dlq,
        scheduler_state_path=args.scheduler_state,
        auto_heal_state_path=args.auto_heal_state,
        http_cache_path=args.http_cache,
    )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(telemetry, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    if args.json:
        print(json.dumps(telemetry, indent=2, ensure_ascii=False))
    else:
        oq = telemetry["overall_quality"]
        an = telemetry["anomalies"]
        print(
            f"Telemetry generated for {telemetry['total_cards']} cards "
            f"({telemetry['total_issuers']} issuers): "
            f"avg_score={oq['avg_score']}, median_score={oq['median_score']}, "
            f"anomalies={an['total']} -> {out_path}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
