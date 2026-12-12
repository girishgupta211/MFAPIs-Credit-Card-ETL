import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path

from pipeline.catalog import (
    AGE_FIELDS,
    NUMERIC_FIELDS,
    SCALAR_CRITICAL_FIELDS,
    Store,
    encode,
    unpack,
)

HIGHER_IS_DEVALUATION = frozenset(
    {
        "joining_fee",
        "annual_fee",
        "annual_fee_waiver_spend",
        "forex_markup_pct",
        "interest_rate_monthly_pct",
        "interest_rate_annual_pct",
        "addon_card_fee",
    }
)

LOWER_IS_DEVALUATION = frozenset(
    {
        "domestic_lounge_visits",
        "international_lounge_visits",
        "fuel_surcharge_waiver_pct",
        "reward_point_value_inr",
    }
)

COUNT_FIELDS = frozenset({"domestic_lounge_visits", "international_lounge_visits"})

TRACKED_FIELDS = (
    *SCALAR_CRITICAL_FIELDS,
    "domestic_lounge_visits",
    "international_lounge_visits",
    "upi_enabled",
    "card_network",
    "card_category",
    "fee_options",
    "eligibility_rules",
    "rewards",
)


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _to_float(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def classify_change(field, old_val, new_val):
    """Classify a field change as 'devaluation', 'improvement', or 'change'."""
    old_num = _to_float(old_val)
    new_num = _to_float(new_val)
    if old_num is None or new_num is None or old_num == new_num:
        return "change"
    if field in HIGHER_IS_DEVALUATION:
        return "devaluation" if new_num > old_num else "improvement"
    if field in LOWER_IS_DEVALUATION:
        return "devaluation" if new_num < old_num else "improvement"
    return "change"


def _normalize_field(field, value):
    if value is None:
        return None
    if field in NUMERIC_FIELDS:
        return _to_float(value)
    if field in AGE_FIELDS or field in COUNT_FIELDS:
        num = _to_float(value)
        return int(num) if num is not None else value
    if field == "upi_enabled":
        return bool(value)
    if field in ("card_network", "card_category", "fee_options"):
        if isinstance(value, list):
            return sorted({" ".join(str(item).split()) for item in value if item is not None})
        return [" ".join(str(value).split())]
    if field == "eligibility_rules":
        normalized = []
        for rule in value or []:
            normalized.append(
                {
                    "employment_type": rule.get("employment_type"),
                    "minimum_monthly_salary": _to_float(rule.get("minimum_monthly_salary")),
                    "minimum_annual_income": _to_float(rule.get("minimum_annual_income")),
                    "minimum_age": int(rule["minimum_age"]) if rule.get("minimum_age") is not None else None,
                    "maximum_age": int(rule["maximum_age"]) if rule.get("maximum_age") is not None else None,
                }
            )
        return sorted(normalized, key=encode)
    if field == "rewards":
        normalized = []
        for rule in value or []:
            normalized.append(
                {
                    "reward_type": rule.get("reward_type"),
                    "reward_rate": _to_float(rule.get("reward_rate")),
                    "reward_unit": rule.get("reward_unit"),
                    "rate_is_maximum": bool(rule.get("rate_is_maximum", False)),
                    "spend_category": rule.get("spend_category"),
                    "monthly_cap": _to_float(rule.get("monthly_cap")),
                    "statement_cycle_cap": _to_float(rule.get("statement_cycle_cap")),
                    "exclusions": rule.get("exclusions"),
                }
            )
        return sorted(normalized, key=encode)
    return value


def _extract_evidence(old_payload, new_payload, field):
    new_ev = (new_payload.get("evidence") or {}).get(field)
    if new_ev:
        return list(new_ev) if isinstance(new_ev, list) else [str(new_ev)]
    old_ev = (old_payload.get("evidence") or {}).get(field)
    if old_ev:
        return list(old_ev) if isinstance(old_ev, list) else [str(old_ev)]
    return []


def _diff_payloads(
    *,
    card_id,
    issuer,
    card_name,
    source_url,
    detected_at,
    status,
    old_payload,
    new_payload,
):
    events = []
    for field in TRACKED_FIELDS:
        old_raw = old_payload.get(field)
        new_raw = new_payload.get(field)
        old_norm = _normalize_field(field, old_raw)
        new_norm = _normalize_field(field, new_raw)
        if old_norm == new_norm:
            continue
        events.append(
            {
                "card_id": str(card_id),
                "issuer": issuer,
                "card_name": card_name,
                "source_url": source_url,
                "detected_at": str(detected_at) if detected_at is not None else None,
                "status": status,
                "impact": classify_change(field, old_norm, new_norm),
                "field": field,
                "old_value": old_raw,
                "new_value": new_raw,
                "evidence": _extract_evidence(old_payload, new_payload, field),
            }
        )
    return events


def build_changelog_from_store(store, limit=100):
    """Build structured change events from mf_history grouped by entity_id."""
    card_meta = {}
    for row in store.sql(
        "SELECT c.card_id, i.name, c.card_name, c.source_url, c.payload "
        "FROM mf_cards c JOIN mf_issuers i ON i.issuer_id = c.issuer_id"
    ).fetchall():
        card_meta[str(row[0])] = {
            "issuer": row[1],
            "card_name": row[2],
            "source_url": row[3],
            "payload": unpack(row[4]),
        }

    rows = store.sql(
        "SELECT entity_id, issuer, card_name, source_url, extracted_at, last_seen_at, "
        "verification_status, candidate, base_version "
        "FROM mf_history "
        "WHERE verification_status IN ('inserted', 'approved', 'updated', 'flagged') "
        "ORDER BY extracted_at ASC, base_version ASC, observation_id ASC"
    ).fetchall()

    by_entity = defaultdict(list)
    for row in rows:
        by_entity[str(row[0])].append(row)

    events = []
    for entity_id, entity_rows in by_entity.items():
        meta = card_meta.get(entity_id, {})
        baseline = None
        for (
            _entity_id,
            issuer,
            card_name,
            source_url,
            extracted_at,
            last_seen_at,
            status,
            raw_candidate,
            base_version,
        ) in entity_rows:
            candidate = unpack(raw_candidate) or {}
            if status == "inserted":
                baseline = candidate
                continue

            compare_against = baseline
            if compare_against is None and base_version and base_version > 0 and meta.get("payload"):
                compare_against = meta["payload"]

            if compare_against is not None:
                events.extend(
                    _diff_payloads(
                        card_id=entity_id,
                        issuer=issuer or meta.get("issuer"),
                        card_name=card_name or meta.get("card_name"),
                        source_url=source_url or meta.get("source_url"),
                        detected_at=last_seen_at or extracted_at,
                        status=status,
                        old_payload=compare_against,
                        new_payload=candidate,
                    )
                )

            if status in ("approved", "updated"):
                baseline = candidate

    events.sort(
        key=lambda e: (e.get("detected_at") or "", e.get("card_id") or "", e.get("field") or ""),
        reverse=True,
    )
    if limit is not None and limit >= 0:
        return events[:limit]
    return events


def diff_snapshots(old_cards, new_cards):
    """Compare two cards.json snapshot lists by card_id and return structured change events."""
    old_by_id = {str(card["card_id"]): card for card in (old_cards or []) if card.get("card_id")}
    events = []
    for new_card in new_cards or []:
        card_id = new_card.get("card_id")
        if not card_id:
            continue
        old_card = old_by_id.get(str(card_id))
        if old_card is None:
            continue
        detected_at = (
            new_card.get("last_verified_at")
            or new_card.get("last_fetched_at")
            or new_card.get("extracted_at")
            or _utc_now()
        )
        events.extend(
            _diff_payloads(
                card_id=card_id,
                issuer=new_card.get("issuer") or old_card.get("issuer"),
                card_name=new_card.get("card_name") or old_card.get("card_name"),
                source_url=new_card.get("source_url") or old_card.get("source_url"),
                detected_at=detected_at,
                status="updated",
                old_payload=old_card,
                new_payload=new_card,
            )
        )

    events.sort(
        key=lambda e: (e.get("detected_at") or "", e.get("card_id") or "", e.get("field") or ""),
        reverse=True,
    )
    return events


def cli(argv=None):
    parser = argparse.ArgumentParser(description="Generate structured credit card changelog.")
    parser.add_argument("--sqlite", help="SQLite catalog database path")
    parser.add_argument("--old", type=Path, help="Previous cards.json snapshot path")
    parser.add_argument("--new", type=Path, help="Current cards.json snapshot path")
    parser.add_argument("--cards", type=Path, help="Baseline cards.json path when no prior snapshot exists")
    parser.add_argument("--output", type=Path, help="Output JSON path (defaults to stdout)")
    parser.add_argument("--limit", type=int, default=100, help="Maximum number of events to emit")
    args = parser.parse_args(argv)

    if args.sqlite:
        store = Store(args.sqlite)
        try:
            events = build_changelog_from_store(store, limit=args.limit)
            row = store.sql("SELECT COUNT(*) FROM mf_cards").fetchone()
            total_cards = int(row[0]) if row else 0
        finally:
            store.db.close()
    elif args.old and args.new:
        old_cards = json.loads(args.old.read_text(encoding="utf-8"))
        new_cards = json.loads(args.new.read_text(encoding="utf-8"))
        events = diff_snapshots(old_cards, new_cards)
        if args.limit is not None and args.limit >= 0:
            events = events[: args.limit]
        total_cards = len(new_cards)
    elif args.cards:
        cards = json.loads(args.cards.read_text(encoding="utf-8"))
        total_cards = len(cards)
        events = []
    else:
        parser.error("specify --sqlite, --old and --new, or --cards")

    payload = {
        "generated_at": _utc_now(),
        "total_cards": total_cards,
        "events": events,
    }
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized + "\n", encoding="utf-8")
    else:
        print(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
