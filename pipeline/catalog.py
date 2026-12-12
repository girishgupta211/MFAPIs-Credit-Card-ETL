import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

from dotenv import load_dotenv

from extractors.catalog_rules import rules_for
from pipeline.enrichment import enrich
from pipeline.evidence import Collector, parse
from pipeline.mitc_parser import enrich_from_terms_links

ROOT = Path(__file__).resolve().parents[1]

SCALAR_CRITICAL_FIELDS = (
    "joining_fee",
    "annual_fee",
    "annual_fee_waiver_spend",
    "forex_markup_pct",
    "interest_rate_monthly_pct",
    "interest_rate_annual_pct",
    "fuel_surcharge_waiver_pct",
    "fuel_surcharge_waiver_cap",
    "addon_card_fee",
    "reward_point_value_inr",
    "minimum_monthly_salary",
    "minimum_annual_income",
    "minimum_age",
    "maximum_age",
    "employment_type",
)
CRITICAL_FIELDS = (
    *SCALAR_CRITICAL_FIELDS,
    "fee_options",
    "eligibility_rules",
    "rewards",
)
DESCRIPTIVE_FIELDS = (
    "card_network",
    "card_category",
    "upi_enabled",
    "domestic_lounge_visits",
    "international_lounge_visits",
    "welcome_benefits",
    "milestone_benefits",
    "reward_exclusions",
    "cash_advance_fee",
    "late_payment_fee",
    "overlimit_fee",
    "lounge_spend_requirement",
    "reward_redemption_fee",
    "mitc_documents",
    "benefits",
    "merchant_offers",
    "reward_notes",
    "eligibility_notes",
    "application_links",
    "terms_links",
    "terms",
    "fee_schedule",
    "evidence",
    "field_sources",
)
NUMERIC_FIELDS = {
    "joining_fee",
    "annual_fee",
    "annual_fee_waiver_spend",
    "forex_markup_pct",
    "interest_rate_monthly_pct",
    "interest_rate_annual_pct",
    "fuel_surcharge_waiver_pct",
    "fuel_surcharge_waiver_cap",
    "addon_card_fee",
    "reward_point_value_inr",
    "minimum_monthly_salary",
    "minimum_annual_income",
}
AGE_FIELDS = {"minimum_age", "maximum_age"}
STATUS_BY_KIND = {
    "mapped_excerpt": "mapped_partial",
    "official_document_fallback": "official_document_fallback",
}


def now():
    return datetime.now(timezone.utc).isoformat()


def parse_ts(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def max_ts(first, second):
    if not first:
        return second
    return second if parse_ts(first) <= parse_ts(second) else str(first)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def unpack(value):
    return json.loads(value) if isinstance(value, str) else value


def identity(name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "mfapis:" + name.casefold().strip()))


def completeness_score(payload):
    known = sum(
        bool(payload.get(group))
        for group in ("evidence", "benefits", "rewards", "eligibility_rules")
    )
    return known / 4


def _norm_num(value):
    return float(value) if value is not None else None


def critical_snapshot(payload):
    snap = {}
    for key in SCALAR_CRITICAL_FIELDS:
        val = payload.get(key)
        if key in NUMERIC_FIELDS:
            snap[key] = _norm_num(val)
        elif key in AGE_FIELDS:
            snap[key] = int(val) if val is not None else None
        else:
            snap[key] = val
    snap["fee_options"] = sorted({" ".join(str(item).split()) for item in (payload.get("fee_options") or [])})
    elig = []
    for rule in payload.get("eligibility_rules") or []:
        elig.append(
            {
                "employment_type": rule.get("employment_type"),
                "minimum_monthly_salary": _norm_num(rule.get("minimum_monthly_salary")),
                "minimum_annual_income": _norm_num(rule.get("minimum_annual_income")),
                "minimum_age": int(rule["minimum_age"]) if rule.get("minimum_age") is not None else None,
                "maximum_age": int(rule["maximum_age"]) if rule.get("maximum_age") is not None else None,
            }
        )
    snap["eligibility_rules"] = sorted(elig, key=encode)
    rewards = []
    for rule in payload.get("rewards") or []:
        rewards.append(
            {
                "reward_type": rule.get("reward_type"),
                "reward_rate": _norm_num(rule.get("reward_rate")),
                "reward_unit": rule.get("reward_unit"),
                "rate_is_maximum": bool(rule.get("rate_is_maximum", False)),
                "spend_category": rule.get("spend_category"),
                "monthly_cap": _norm_num(rule.get("monthly_cap")),
                "statement_cycle_cap": _norm_num(rule.get("statement_cycle_cap")),
                "exclusions": rule.get("exclusions"),
            }
        )
    snap["rewards"] = sorted(rewards, key=encode)
    return snap


def changed_critical_fields(old_payload, new_payload):
    old_snap = critical_snapshot(old_payload)
    new_snap = critical_snapshot(new_payload)
    return [field for field in CRITICAL_FIELDS if old_snap[field] != new_snap[field]]


def changed_descriptive_fields(old_payload, new_payload):
    changed = []
    for field in DESCRIPTIVE_FIELDS:
        if (old_payload.get(field) or None) != (new_payload.get(field) or None):
            changed.append(field)
    return changed


def merge_descriptive(old_payload, new_payload):
    merged = json.loads(encode(old_payload))
    for field in DESCRIPTIVE_FIELDS:
        if field in ("evidence", "field_sources"):
            old_map = dict(old_payload.get(field) or {})
            new_map = dict(new_payload.get(field) or {})
            combined_map = {}
            for key in set(old_map) | set(new_map):
                if key in CRITICAL_FIELDS and key in old_map:
                    combined_map[key] = old_map[key]
                elif key in new_map:
                    combined_map[key] = new_map[key]
            if combined_map or field in old_payload or field in new_payload:
                merged[field] = combined_map
        elif field in new_payload:
            merged[field] = new_payload[field]
        else:
            merged.pop(field, None)
    return merged


def candidate_digest(payload, non_change_issues=()):
    basis = {
        "critical": critical_snapshot(payload),
        "issues": sorted(set(non_change_issues)),
    }
    return hashlib.sha256(encode(basis).encode("utf-8")).hexdigest()


def _strip_leading_sql_comments(sql):
    text = sql.lstrip()
    while True:
        if text.startswith("--"):
            newline = text.find("\n")
            text = "" if newline == -1 else text[newline + 1 :].lstrip()
        elif text.startswith("/*"):
            end = text.find("*/")
            text = "" if end == -1 else text[end + 2 :].lstrip()
        else:
            return text


def iter_sqlite_statements(script):
    """Yield complete SQLite statements using SQLite's lexer rather than splitting on `;`."""
    buf = []
    start = 0
    for idx, ch in enumerate(script):
        buf.append(ch)
        if ch == ";":
            candidate = "".join(buf)
            trimmed = _strip_leading_sql_comments(candidate)
            if trimmed and sqlite3.complete_statement(trimmed):
                yield trimmed
                buf = []
                start = idx + 1
    remainder = _strip_leading_sql_comments(script[start:])
    if remainder:
        yield remainder if remainder.endswith(";") else remainder + ";"


class Store:
    def __init__(self, sqlite_path=None):
        self.pg = sqlite_path is None
        if self.pg:
            import psycopg

            self.db = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
        else:
            self.db = sqlite3.connect(sqlite_path)
            self.db.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _migrate(self):
        with self.transaction():
            self.sql(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL)"
            )
        applied = {row[0] for row in self.sql("SELECT version FROM schema_migrations").fetchall()}
        for path in sorted((ROOT / "migrations").glob("*.sql")):
            if "postgres" in path.name and not self.pg:
                continue
            if "sqlite" in path.name and self.pg:
                continue
            if path.name in applied:
                continue
            script = path.read_text(encoding="utf-8")
            with self.transaction():
                if self.pg:
                    if _strip_leading_sql_comments(script):
                        self.db.execute(script)
                else:
                    for statement in iter_sqlite_statements(script):
                        self.db.execute(statement)
                self.sql("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (path.name, now()))

    def transaction(self):
        return self.db.transaction() if self.pg else self.db

    def sql(self, statement, args=()):
        return self.db.execute(statement.replace("?", "%s") if self.pg else statement, args)

    def lock(self, card):
        if self.pg:
            self.sql("SELECT pg_advisory_xact_lock(hashtext(?))", (card,))
        else:
            self.sql("BEGIN IMMEDIATE")

    def _record_flagged(
        self,
        *,
        card,
        run_id,
        issuer,
        name,
        url,
        kind,
        stamp,
        digest,
        cand_hash,
        archive_path,
        payload,
        issues,
        version,
    ):
        open_rows = self.sql(
            "SELECT observation_id, candidate_hash FROM mf_history "
            "WHERE entity_id=? AND verification_status='flagged'",
            (card,),
        ).fetchall()
        matching = [row[0] for row in open_rows if row[1] == cand_hash]
        if matching:
            keep_id = matching[0]
            for extra_id in matching[1:]:
                self.sql(
                    "UPDATE mf_history SET verification_status='superseded' WHERE observation_id=?",
                    (extra_id,),
                )
            for row_id, row_hash in open_rows:
                if row_hash != cand_hash:
                    self.sql(
                        "UPDATE mf_history SET verification_status='superseded' WHERE observation_id=?",
                        (row_id,),
                    )
            self.sql(
                "UPDATE mf_history SET run_id=COALESCE(?, run_id), source_url=?, source_type=?, "
                "last_seen_at=?, content_hash=?, archive_path=COALESCE(?, archive_path), "
                "candidate=?, issues=?, base_version=?, "
                "issuer=COALESCE(?, issuer), card_name=COALESCE(?, card_name) "
                "WHERE observation_id=?",
                (
                    run_id,
                    url,
                    kind,
                    stamp,
                    digest,
                    archive_path,
                    encode(payload),
                    encode(issues),
                    version,
                    issuer,
                    name,
                    keep_id,
                ),
            )
            return keep_id
        if open_rows:
            self.sql(
                "UPDATE mf_history SET verification_status='superseded' "
                "WHERE entity_id=? AND verification_status='flagged'",
                (card,),
            )
        obs_id = str(uuid.uuid4())
        self.sql(
            "INSERT INTO mf_history ("
            "observation_id, entity_id, run_id, issuer, card_name, source_url, source_type, "
            "extracted_at, last_seen_at, content_hash, candidate_hash, archive_path, "
            "verification_status, candidate, issues, base_version"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                obs_id,
                card,
                run_id,
                issuer,
                name,
                url,
                kind,
                stamp,
                stamp,
                digest,
                cand_hash,
                archive_path,
                "flagged",
                encode(payload),
                encode(issues),
                version,
            ),
        )
        return obs_id

    def _insert_history(
        self,
        *,
        card,
        run_id,
        issuer,
        name,
        url,
        kind,
        stamp,
        digest,
        cand_hash,
        archive_path,
        status,
        payload,
        issues,
        base_version,
    ):
        self.sql(
            "INSERT INTO mf_history ("
            "observation_id, entity_id, run_id, issuer, card_name, source_url, source_type, "
            "extracted_at, last_seen_at, content_hash, candidate_hash, archive_path, "
            "verification_status, candidate, issues, base_version"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(uuid.uuid4()),
                card,
                run_id,
                issuer,
                name,
                url,
                kind,
                stamp,
                stamp,
                digest,
                cand_hash,
                archive_path,
                status,
                encode(payload),
                encode(issues),
                base_version,
            ),
        )

    def observe(self, source, payload, issues, digest, kind, stamp, archive_path=None, run_id=None):
        name, issuer, url = (source[k] for k in ("card_name", "issuer", "source_url"))
        official_url = source.get("official_url") or url
        card, bank = identity(issuer + "/" + name), identity(issuer)
        base_issues = list(issues)
        with self.transaction():
            self.lock(card)
            old = self.sql(
                "SELECT payload, version, last_fetched_at, last_verified_at "
                "FROM mf_cards WHERE card_id=?",
                (card,),
            ).fetchone()
            if old is None:
                cand_hash = candidate_digest(payload, base_issues)
                if base_issues:
                    self._record_flagged(
                        card=card,
                        run_id=run_id,
                        issuer=issuer,
                        name=name,
                        url=url,
                        kind=kind,
                        stamp=stamp,
                        digest=digest,
                        cand_hash=cand_hash,
                        archive_path=archive_path,
                        payload=payload,
                        issues=base_issues,
                        version=0,
                    )
                    return "flagged"
                self.sql(
                    "UPDATE mf_history SET verification_status='superseded' "
                    "WHERE entity_id=? AND verification_status='flagged'",
                    (card,),
                )
                self.sql("INSERT INTO mf_issuers VALUES (?,?) ON CONFLICT DO NOTHING", (bank, issuer))
                data_status = STATUS_BY_KIND.get(kind, "partial")
                self.sql(
                    "INSERT INTO mf_cards ("
                    "card_id, issuer_id, card_name, official_url, source_url, "
                    "extracted_at, last_fetched_at, last_verified_at, "
                    "data_status, completeness, pending_review, version, payload"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        card,
                        bank,
                        name,
                        official_url,
                        url,
                        stamp,
                        stamp,
                        stamp,
                        data_status,
                        completeness_score(payload),
                        False,
                        1,
                        encode(payload),
                    ),
                )
                self._insert_history(
                    card=card,
                    run_id=run_id,
                    issuer=issuer,
                    name=name,
                    url=url,
                    kind=kind,
                    stamp=stamp,
                    digest=digest,
                    cand_hash=cand_hash,
                    archive_path=archive_path,
                    status="inserted",
                    payload=payload,
                    issues=[],
                    base_version=0,
                )
                return "inserted"

            old_payload, version, old_fetched, old_verified = unpack(old[0]), old[1], old[2], old[3]
            changed_crit = changed_critical_fields(old_payload, payload)
            changed_desc = changed_descriptive_fields(old_payload, payload)
            fetched_ts = old_fetched if "stale observation" in base_issues else max_ts(old_fetched, stamp)

            if base_issues:
                if changed_crit:
                    msg = "changed critical fields: " + ", ".join(changed_crit)
                    if msg not in base_issues:
                        base_issues.append(msg)
                issues[:] = base_issues
                cand_hash = candidate_digest(payload, [i for i in base_issues if not i.startswith("changed ")])
                self.sql(
                    "UPDATE mf_cards SET last_fetched_at=?, pending_review=? WHERE card_id=?",
                    (fetched_ts, True, card),
                )
                self._record_flagged(
                    card=card,
                    run_id=run_id,
                    issuer=issuer,
                    name=name,
                    url=url,
                    kind=kind,
                    stamp=stamp,
                    digest=digest,
                    cand_hash=cand_hash,
                    archive_path=archive_path,
                    payload=payload,
                    issues=base_issues,
                    version=version,
                )
                return "flagged"

            if changed_crit:
                if changed_desc:
                    merged = merge_descriptive(old_payload, payload)
                    desc_changed = [f for f in DESCRIPTIVE_FIELDS if (old_payload.get(f) or None) != (merged.get(f) or None)]
                    if desc_changed:
                        next_version = version + 1
                        self.sql(
                            "UPDATE mf_cards SET payload=?, source_url=?, last_fetched_at=?, "
                            "completeness=?, version=? WHERE card_id=?",
                            (
                                encode(merged),
                                url,
                                fetched_ts,
                                completeness_score(merged),
                                next_version,
                                card,
                            ),
                        )
                        self._insert_history(
                            card=card,
                            run_id=run_id,
                            issuer=issuer,
                            name=name,
                            url=url,
                            kind=kind,
                            stamp=stamp,
                            digest=digest,
                            cand_hash=candidate_digest(merged),
                            archive_path=archive_path,
                            status="updated",
                            payload=merged,
                            issues=["changed descriptive fields: " + ", ".join(desc_changed)],
                            base_version=version,
                        )
                        version = next_version
                crit_msg = "changed critical fields: " + ", ".join(changed_crit)
                flag_issues = [crit_msg]
                issues[:] = flag_issues
                cand_hash = candidate_digest(payload)
                self.sql(
                    "UPDATE mf_cards SET last_fetched_at=?, pending_review=? WHERE card_id=?",
                    (fetched_ts, True, card),
                )
                self._record_flagged(
                    card=card,
                    run_id=run_id,
                    issuer=issuer,
                    name=name,
                    url=url,
                    kind=kind,
                    stamp=stamp,
                    digest=digest,
                    cand_hash=cand_hash,
                    archive_path=archive_path,
                    payload=payload,
                    issues=flag_issues,
                    version=version,
                )
                return "flagged"

            # No critical changes and no validation issues: supersede any obsolete open flags.
            self.sql(
                "UPDATE mf_history SET verification_status='superseded' "
                "WHERE entity_id=? AND verification_status='flagged'",
                (card,),
            )
            verified_ts = max_ts(old_verified, stamp)
            cand_hash = candidate_digest(payload)

            if changed_desc:
                desc_issues = ["changed descriptive fields: " + ", ".join(changed_desc)]
                self.sql(
                    "UPDATE mf_cards SET payload=?, source_url=?, extracted_at=?, "
                    "last_fetched_at=?, last_verified_at=?, completeness=?, "
                    "pending_review=?, version=? WHERE card_id=?",
                    (
                        encode(payload),
                        url,
                        stamp,
                        fetched_ts,
                        verified_ts,
                        completeness_score(payload),
                        False,
                        version + 1,
                        card,
                    ),
                )
                self._insert_history(
                    card=card,
                    run_id=run_id,
                    issuer=issuer,
                    name=name,
                    url=url,
                    kind=kind,
                    stamp=stamp,
                    digest=digest,
                    cand_hash=cand_hash,
                    archive_path=archive_path,
                    status="updated",
                    payload=payload,
                    issues=desc_issues,
                    base_version=version,
                )
                return "updated"

            self.sql(
                "UPDATE mf_cards SET last_fetched_at=?, last_verified_at=?, pending_review=? WHERE card_id=?",
                (fetched_ts, verified_ts, False, card),
            )
            self._insert_history(
                card=card,
                run_id=run_id,
                issuer=issuer,
                name=name,
                url=url,
                kind=kind,
                stamp=stamp,
                digest=digest,
                cand_hash=cand_hash,
                archive_path=archive_path,
                status="unchanged",
                payload=payload,
                issues=[],
                base_version=version,
            )
            return "unchanged"

    def export(self):
        rows = self.sql(
            "SELECT c.card_id, i.name, c.card_name, c.official_url, c.source_url, "
            "c.extracted_at, c.last_fetched_at, c.last_verified_at, "
            "c.data_status, c.completeness, c.pending_review, c.version, c.payload "
            "FROM mf_cards c JOIN mf_issuers i ON i.issuer_id = c.issuer_id "
            "ORDER BY i.name, c.card_name"
        )
        keys = (
            "card_id",
            "issuer",
            "card_name",
            "official_url",
            "source_url",
            "extracted_at",
            "last_fetched_at",
            "last_verified_at",
            "data_status",
            "completeness",
            "pending_review",
            "version",
        )
        exported = []
        for row in rows:
            meta = dict(zip(keys, row[:-1]))
            meta["card_id"] = str(meta["card_id"])
            meta["completeness"] = float(meta["completeness"])
            meta["pending_review"] = bool(meta["pending_review"])
            exported.append(dict(meta, **unpack(row[-1])))
        return exported


def _apply_reviewer_overrides(candidate_payload, overrides):
    if not overrides:
        return candidate_payload
    updated = json.loads(encode(candidate_payload))
    allowed = set(CRITICAL_FIELDS)
    unknown = set(overrides) - allowed
    if unknown:
        raise ValueError("unsupported override fields: " + ", ".join(sorted(unknown)))
    for key, val in overrides.items():
        if key in NUMERIC_FIELDS and val is not None:
            val = float(val)
            if val < 0:
                raise ValueError(f"{key} cannot be negative")
        elif key in AGE_FIELDS and val is not None:
            val = int(val)
            if val <= 0:
                raise ValueError(f"{key} must be positive")
        elif key == "employment_type" and val is not None:
            val = str(val).strip().lower().replace(" ", "-")
            if val not in {"salaried", "self-employed"}:
                raise ValueError("employment_type must be salaried or self-employed")
        updated[key] = val
        updated.setdefault("evidence", {}).setdefault(key, []).append(f"reviewer override: {key}={val}")
    if (
        updated.get("minimum_age") is not None
        and updated.get("maximum_age") is not None
        and updated["minimum_age"] > updated["maximum_age"]
    ):
        raise ValueError("invalid age range in overrides")
    return updated


def _validate_approval(candidate_payload, issue_list, overrides):
    overrides = overrides or {}
    for reason in issue_list:
        if reason.startswith("changed critical fields:") or reason.startswith("changed fields:"):
            continue
        if reason.startswith("conflicting "):
            field = reason.removeprefix("conflicting ")
            if field not in overrides:
                raise ValueError(f"choose a value for conflicting {field} using --set {field}=...")
            continue
        if reason.startswith("HTML/PDF conflict: "):
            field = reason.removeprefix("HTML/PDF conflict: ")
            if field not in overrides:
                raise ValueError(f"choose a value for {field} across HTML/PDF using --set {field}=...")
            continue
        if reason == "membership period requires review":
            if not ({"joining_fee", "annual_fee"} & set(overrides)):
                raise ValueError("specify joining_fee and/or annual_fee for membership fee review")
            continue
        if reason == "negative salary or fee":
            if not (NUMERIC_FIELDS & set(overrides)):
                raise ValueError("override negative fee or salary field before approving")
            continue
        if reason == "invalid age range":
            if not (AGE_FIELDS & set(overrides)):
                raise ValueError("override minimum_age/maximum_age to fix age range")
            continue
        if reason == "invalid cashback percentage":
            if "rewards" not in overrides:
                raise ValueError("override rewards to resolve invalid cashback percentage")
            continue
        if reason == "stale observation":
            raise ValueError("cannot approve stale observation; refetch current source")
        if reason == "no supported product facts":
            if not overrides and not any(
                candidate_payload.get(k) for k in ("evidence", "benefits", "rewards", "eligibility_rules")
            ):
                raise ValueError("cannot approve empty observation without field overrides")
            continue
        if reason in {"product identity requires review", "cashback PDF layout requires review"}:
            continue
        raise ValueError("resolve validation issues before approval: " + reason)


def _lookup_catalog_identity(card_id):
    products_path = ROOT / "config/products.json"
    if products_path.exists():
        for item in json.loads(products_path.read_text(encoding="utf-8")):
            if identity(item["issuer"] + "/" + item["card_name"]) == str(card_id):
                return item["issuer"], item["card_name"], item["source_url"]
    return None, None, None


def review(store, observation, decision, overrides=None, reviewer=None):
    if decision != "approve" and overrides:
        raise ValueError("overrides can only be supplied with --decision approve")
    actor = reviewer or os.getenv("REVIEWER") or os.getenv("USER") or "cli"
    with store.transaction():
        row = store.sql(
            "SELECT entity_id, issuer, card_name, base_version, candidate, "
            "source_url, extracted_at, verification_status, issues "
            "FROM mf_history WHERE observation_id=?",
            (observation,),
        ).fetchone()
        if not row or row[7] != "flagged":
            raise ValueError("expected a pending flagged observation")
        card, issuer, card_name, version, candidate, url, stamp, _, issues = row
        card_str = str(card)
        store.lock(card_str)
        if decision == "approve":
            issue_list = unpack(issues)
            resolved_payload = _apply_reviewer_overrides(unpack(candidate), overrides)
            _validate_approval(resolved_payload, issue_list, overrides)
            approved_at = now()
            comp = completeness_score(resolved_payload)
            if version == 0:
                existing = store.sql("SELECT 1 FROM mf_cards WHERE card_id=?", (card,)).fetchone()
                if existing:
                    raise ValueError("stale review; card already exists")
                cat_issuer, cat_name, cat_official_url = _lookup_catalog_identity(card_str)
                issuer = issuer or cat_issuer
                card_name = card_name or cat_name
                official_url = cat_official_url or url
                if not issuer or not card_name:
                    raise ValueError("missing card identity metadata for initial approval")
                bank = identity(issuer)
                store.sql("INSERT INTO mf_issuers VALUES (?,?) ON CONFLICT DO NOTHING", (bank, issuer))
                store.sql(
                    "INSERT INTO mf_cards ("
                    "card_id, issuer_id, card_name, official_url, source_url, "
                    "extracted_at, last_fetched_at, last_verified_at, "
                    "data_status, completeness, pending_review, version, payload"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        card,
                        bank,
                        card_name,
                        official_url,
                        url,
                        stamp,
                        stamp,
                        approved_at,
                        "reviewed",
                        comp,
                        False,
                        1,
                        encode(resolved_payload),
                    ),
                )
            else:
                changed = store.sql(
                    "UPDATE mf_cards SET payload=?, source_url=?, extracted_at=?, "
                    "last_fetched_at=CASE WHEN last_fetched_at > ? THEN last_fetched_at ELSE ? END, "
                    "last_verified_at=?, completeness=?, pending_review=?, "
                    "version=version+1, data_status='reviewed' "
                    "WHERE card_id=? AND version=?",
                    (
                        encode(resolved_payload),
                        url,
                        stamp,
                        stamp,
                        stamp,
                        approved_at,
                        comp,
                        False,
                        card,
                        version,
                    ),
                )
                if changed.rowcount != 1:
                    raise ValueError("stale review; compare current version")
            changed = store.sql(
                "UPDATE mf_history SET verification_status='approved', candidate=?, "
                "reviewed_at=?, reviewed_by=? "
                "WHERE observation_id=? AND verification_status='flagged'",
                (encode(resolved_payload), approved_at, actor, observation),
            )
            if changed.rowcount != 1:
                raise ValueError("observation already reviewed")
            store.sql(
                "UPDATE mf_history SET verification_status='superseded' "
                "WHERE entity_id=? AND verification_status='flagged'",
                (card,),
            )
            return

        rejected_at = now()
        changed = store.sql(
            "UPDATE mf_history SET verification_status='rejected', reviewed_at=?, reviewed_by=? "
            "WHERE observation_id=? AND verification_status='flagged'",
            (rejected_at, actor, observation),
        )
        if changed.rowcount != 1:
            raise ValueError("observation already reviewed")
        still_open = store.sql(
            "SELECT 1 FROM mf_history WHERE entity_id=? AND verification_status='flagged'",
            (card,),
        ).fetchone()
        if not still_open:
            store.sql("UPDATE mf_cards SET pending_review=? WHERE card_id=?", (False, card))


def execute(store, products, output, sample=False, collector=None, source_kind=None):
    output.mkdir(parents=True, exist_ok=True)
    run_id, started = str(uuid.uuid4()), now()
    collector = collector or Collector(output / "raw")
    fee_schedules = {}
    events, seen = [], set()
    for source in products:
        event = {key: source.get(key) for key in ("card_name", "issuer", "source_url")}
        if source.get("official_url"):
            event["official_url"] = source["official_url"]
        try:
            if not all((event["card_name"], event["issuer"], event["source_url"])) or not event[
                "source_url"
            ].startswith("https://"):
                raise ValueError("missing identity or official HTTPS source URL")
            key = identity(event["issuer"] + "/" + event["card_name"])
            if key in seen:
                raise ValueError("duplicate product in manifest")
            seen.add(key)
            issues = []
            archive_path = None
            if sample:
                lines = source["evidence"]
                digest = hashlib.sha256(encode(source).encode()).hexdigest()
                kind, stamp = "mapped_excerpt", source["observed_at"]
            else:
                lines, digest, fetched_kind = collector.fetch(source["source_url"])
                archive_path = collector.archive_path(digest)
                kind = source_kind or fetched_kind
                stamp = now()
            payload, warnings = parse(lines)
            if sample and source.get("mapped_fee_row"):
                row = source["mapped_fee_row"]
                for field, column in (("annual_fee", "renewal"), ("joining_fee", "first_year")):
                    if payload[field] not in (None, row[column]):
                        issues.append("conflicting " + field)
                    else:
                        payload[field] = row[column]
                        payload["evidence"].setdefault(field, []).append(row["row"])
                        payload.setdefault("field_sources", {})[field] = row["source_url"]
            if not sample:
                warnings.extend(enrich(payload, lines, source["source_url"], card_name=source["card_name"]))
                payload.update(collector.links)
                if os.getenv("MFAPIS_FETCH_MITC") == "1" and payload.get("terms_links"):
                    warnings.extend(enrich_from_terms_links(payload, collector))
                if source.get("expected_hash") and source["expected_hash"] != digest:
                    payload["fallback_source_updated"] = dict(
                        previous_hash=source["expected_hash"],
                        current_hash=digest,
                    )

            fee_schedule_doc = None
            if not sample and source.get("fee_schedule"):
                fee_url = source["fee_schedule"]
                if fee_url == source["source_url"]:
                    fee_schedules[fee_url] = (lines, digest, fetched_kind)
                elif fee_url not in fee_schedules:
                    fee_schedules[fee_url] = collector.fetch(fee_url)
                fee_lines, fee_hash, fee_kind = fee_schedules[fee_url]
                fee_schedule_doc = (fee_lines, fee_url, fee_hash, fee_kind)

            terms_lines, terms_url = None, source.get("terms_url")
            if terms_url:
                if sample:
                    terms_lines = source["terms_excerpt"]
                    terms_hash = hashlib.sha256(encode(terms_lines).encode()).hexdigest()
                    terms_kind = "mapped_pdf_excerpt"
                else:
                    terms_lines, terms_hash, terms_kind = collector.fetch(terms_url)
                payload["terms"] = dict(
                    source_url=terms_url,
                    content_hash=terms_hash,
                    source_type=terms_kind,
                )
            elif not sample and fetched_kind == "pdf":
                terms_lines = lines
                terms_url = source["source_url"]
                payload["terms"] = dict(
                    source_url=terms_url,
                    content_hash=digest,
                    source_type="pdf",
                )

            rule = rules_for(source["issuer"])
            warnings = rule.apply(
                payload,
                lines,
                source=source,
                warnings=warnings,
                terms_lines=terms_lines,
                terms_url=terms_url,
                fee_schedule=fee_schedule_doc,
                sample=sample,
            )

            if not sample:
                tokens = re.findall(r"[a-z0-9]+", source["card_name"].lower())
                distinctive = [t for t in tokens if t not in {"credit", "bank", "card", "cards"}]
                corpus = [*lines]
                if fee_schedule_doc:
                    corpus.extend(fee_schedule_doc[0])
                if terms_lines:
                    corpus.extend(terms_lines)
                if distinctive and not any(
                    all(t in re.sub(r"[^a-z0-9]", "", line.lower()) for t in distinctive)
                    for line in corpus
                ):
                    issues.append("product identity requires review")
                if not any(
                    (
                        payload["evidence"],
                        payload["benefits"],
                        payload["rewards"],
                        payload.get("eligibility_rules"),
                        payload.get("fee_options"),
                    )
                ):
                    issues.append("no supported product facts")
            if parse_ts(stamp) < datetime.now(timezone.utc) - timedelta(days=90):
                issues.append("stale observation")
            for warning in warnings:
                if warning not in issues:
                    issues.append(warning)
            event["result"] = store.observe(
                source,
                payload,
                issues,
                digest,
                kind,
                stamp,
                archive_path=archive_path,
                run_id=run_id,
            )
            event.update(issues=issues, content_hash=digest, archive_path=archive_path)
        except Exception as exc:
            event.update(result="failed", error=str(exc))
        events.append(event)
        if not sample:
            print(encode(event), flush=True)
    mode = "mapped_excerpt" if sample else (source_kind or "live")
    report = dict(
        run_id=run_id,
        started_at=started,
        finished_at=now(),
        mode=mode,
        counts=dict(Counter(e["result"] for e in events)),
        events=events,
    )
    with store.transaction():
        store.sql("INSERT INTO mf_runs VALUES (?,?,?)", (run_id, started, encode(report)))
    (output / (run_id + ".json")).write_text(encode(report), encoding="utf-8")
    export_snapshot(store, output, report["counts"])
    return report


def export_snapshot(store, output, run_counts):
    output.mkdir(parents=True, exist_ok=True)
    dataset = store.export()
    coverage = defaultdict(int)
    populated = Counter()
    field_gaps = []
    tracked = (
        "card_network",
        "card_category",
        "upi_enabled",
        "joining_fee",
        "annual_fee",
        "annual_fee_waiver_spend",
        "fee_options",
        "forex_markup_pct",
        "interest_rate_monthly_pct",
        "interest_rate_annual_pct",
        "fuel_surcharge_waiver_pct",
        "addon_card_fee",
        "reward_point_value_inr",
        "domestic_lounge_visits",
        "international_lounge_visits",
        "welcome_benefits",
        "milestone_benefits",
        "reward_exclusions",
        "minimum_monthly_salary",
        "minimum_annual_income",
        "eligibility_rules",
        "benefits",
        "rewards",
        "reward_notes",
        "eligibility_notes",
        "merchant_offers",
        "application_links",
        "terms_links",
        "terms",
        "fee_schedule",
    )
    for row in dataset:
        missing = []
        coverage[row["issuer"]] += 1
        for field in tracked:
            value = row.get(field)
            if value is not None and value != [] and value != {}:
                populated[field] += 1
            else:
                missing.append(field)
        field_gaps.append(
            dict(
                card_name=row["card_name"],
                issuer=row["issuer"],
                source_url=row["source_url"],
                missing_fields=missing,
            )
        )
    (output / "field-gaps.json").write_text(json.dumps(field_gaps, indent=2), encoding="utf-8")
    quality = dict(
        record_count=len(dataset),
        issuer_counts=dict(coverage),
        populated_fields=dict(populated),
        run_counts=run_counts,
    )
    (output / "quality.json").write_text(encode(quality), encoding="utf-8")
    print("Coverage", encode(quality), flush=True)
    (output / "cards.json").write_text(
        json.dumps(dataset, default=str, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return quality


def parse_cli_overrides(pairs):
    overrides = {}
    for item in pairs or ():
        if "=" not in item:
            raise ValueError(f"expected FIELD=VALUE override, got {item!r}")
        key, raw_val = item.split("=", 1)
        key = key.strip()
        raw_val = raw_val.strip()
        if raw_val.lower() in {"null", "none"}:
            overrides[key] = None
        elif key in NUMERIC_FIELDS:
            overrides[key] = float(raw_val.replace(",", ""))
        elif key in AGE_FIELDS:
            overrides[key] = int(raw_val)
        elif key in {"fee_options", "eligibility_rules", "rewards"}:
            overrides[key] = json.loads(raw_val)
        else:
            overrides[key] = raw_val
    return overrides


def cli(argv=None):
    load_dotenv(override=False)
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", action="store_true")
    parser.add_argument("--sqlite", help="SQLite rehearsal database; defaults to PostgreSQL via DATABASE_URL")
    parser.add_argument("--output", type=Path, default=Path("artifacts"))
    parser.add_argument("--review", metavar="OBSERVATION_UUID")
    parser.add_argument("--decision", choices=["approve", "reject"])
    parser.add_argument(
        "--set",
        dest="overrides",
        action="append",
        metavar="FIELD=VALUE",
        help="Explicit field value chosen by reviewer when resolving conflicts",
    )
    parser.add_argument("--reviewer", help="Reviewer identifier recorded in mf_history.reviewed_by")
    args = parser.parse_args(argv)
    if bool(args.review) != bool(args.decision):
        parser.error("--review and --decision must be used together")
    if args.overrides and not args.review:
        parser.error("--set requires --review and --decision approve")
    manifest = "samples/observations.json" if args.sample else "config/products.json"
    store = Store(args.sqlite)
    try:
        if args.review:
            review(store, args.review, args.decision, parse_cli_overrides(args.overrides), reviewer=args.reviewer)
            return 0
        report = execute(store, json.loads((ROOT / manifest).read_text(encoding="utf-8")), args.output, args.sample)
        print(json.dumps(report["counts"]))
        return int(bool(report["counts"].get("failed")))
    finally:
        store.db.close()
