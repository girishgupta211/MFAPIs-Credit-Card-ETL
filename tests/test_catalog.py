from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from pipeline.catalog import (
    Store,
    cli,
    execute,
    iter_sqlite_statements,
    now,
    parse_cli_overrides,
    review,
)
from pipeline.evidence import parse


def open_store(sqlite_path=":memory:"):
    use_pg = bool(os.getenv("TEST_POSTGRES"))
    store = Store(None if use_pg else sqlite_path)
    if use_pg:
        with store.transaction():
            store.sql("TRUNCATE mf_cards, mf_issuers, mf_history, mf_runs CASCADE")
    return store


class CatalogTests(unittest.TestCase):
    def test_validation_and_hyphen_separator(self):
        parsed, issues = parse(
            [
                "Annual fee: INR 250",
                "Renewal fee: INR 300",
                "Minimum monthly salary: INR -2",
                "102% cashback on travel",
            ]
        )
        self.assertEqual(
            set(issues),
            {"conflicting annual_fee", "negative salary or fee", "invalid cashback percentage"},
        )
        self.assertIsNone(parsed["minimum_monthly_salary"])
        self.assertEqual(parsed["annual_fee"], 250)

        # Hyphen used as a separator must not trigger a false negative-fee warning.
        sep_parsed, sep_issues = parse(["Joining Fee - 500", "Annual Fee - ₹500"])
        self.assertEqual(sep_issues, [])
        self.assertEqual(sep_parsed["annual_fee"], 500)

        _, neg_colon_issues = parse(["Joining fee: -500"])
        self.assertEqual(neg_colon_issues, ["negative salary or fee"])

    def test_four_week_refresh_simulation_deduplicates_flags_and_tracks_fetched_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = open_store()
            try:
                base = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
                stamps = [(base + timedelta(days=7 * w)).isoformat() for w in range(4)]
                source = dict(
                    card_name="Fixture Credit Card",
                    issuer="Fixture",
                    source_url="https://example.org/fixture",
                    observed_at=stamps[0],
                    evidence=["Annual fee: INR 200"],
                )

                # Week 1: initial insert
                self.assertEqual(execute(store, [source], Path(tmp), True)["counts"], {"inserted": 1})
                card = store.export()[0]
                self.assertEqual(card["annual_fee"], 200)
                self.assertFalse(card["pending_review"])
                self.assertEqual(card["last_fetched_at"], card["last_verified_at"])

                # Weeks 2, 3, 4: fee changes to 500 and stays 500 across weekly runs
                for week_idx in (1, 2, 3):
                    source["observed_at"] = stamps[week_idx]
                    source["evidence"] = ["Annual fee: INR 500"]
                    counts = execute(store, [source], Path(tmp), True)["counts"]
                    self.assertEqual(counts, {"flagged": 1})
                    pending = store.sql(
                        "SELECT observation_id, last_seen_at FROM mf_history WHERE verification_status='flagged'"
                    ).fetchall()
                    self.assertEqual(len(pending), 1, f"expected 1 open flag in week {week_idx + 1}")
                    card = store.export()[0]
                    self.assertEqual(card["annual_fee"], 200)
                    self.assertTrue(card["pending_review"])
                    self.assertGreater(
                        datetime.fromisoformat(str(card["last_fetched_at"]).replace("Z", "+00:00")),
                        datetime.fromisoformat(str(card["last_verified_at"]).replace("Z", "+00:00")),
                    )

                obs_id = store.sql(
                    "SELECT observation_id FROM mf_history WHERE verification_status='flagged'"
                ).fetchone()[0]
                review(store, obs_id, "approve")
                approved = store.export()[0]
                self.assertEqual(approved["annual_fee"], 500)
                self.assertEqual(approved["version"], 2)
                self.assertFalse(approved["pending_review"])
                self.assertEqual(approved["completeness"], 0.25)
                remaining = store.sql(
                    "SELECT count(*) FROM mf_history WHERE verification_status='flagged'"
                ).fetchone()[0]
                self.assertEqual(remaining, 0)
            finally:
                store.db.close()

    def test_superseding_newer_candidate_and_revert(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = open_store()
            try:
                t0 = datetime.now(timezone.utc)
                source = dict(
                    card_name="Supersede Card",
                    issuer="Fixture",
                    source_url="https://example.org/supersede",
                    observed_at=t0.isoformat(),
                    evidence=["Annual fee: INR 200"],
                )
                execute(store, [source], Path(tmp), True)

                source["observed_at"] = (t0 + timedelta(days=1)).isoformat()
                source["evidence"] = ["Annual fee: INR 500"]
                execute(store, [source], Path(tmp), True)
                obs_500 = store.sql(
                    "SELECT observation_id FROM mf_history WHERE verification_status='flagged'"
                ).fetchone()[0]

                # Newer run changes candidate to 750 -> supersedes obs_500
                source["observed_at"] = (t0 + timedelta(days=2)).isoformat()
                source["evidence"] = ["Annual fee: INR 750"]
                execute(store, [source], Path(tmp), True)
                status_500 = store.sql(
                    "SELECT verification_status FROM mf_history WHERE observation_id=?",
                    (obs_500,),
                ).fetchone()[0]
                self.assertEqual(status_500, "superseded")
                with self.assertRaises(ValueError):
                    review(store, obs_500, "approve")

                open_rows = store.sql(
                    "SELECT observation_id FROM mf_history WHERE verification_status='flagged'"
                ).fetchall()
                self.assertEqual(len(open_rows), 1)

                # Issuer reverts back to stored 200 -> open flag superseded and pending_review cleared
                source["observed_at"] = (t0 + timedelta(days=3)).isoformat()
                source["evidence"] = ["Annual fee: INR 200"]
                self.assertEqual(execute(store, [source], Path(tmp), True)["counts"], {"unchanged": 1})
                self.assertFalse(store.export()[0]["pending_review"])
                self.assertEqual(
                    store.sql("SELECT count(*) FROM mf_history WHERE verification_status='flagged'").fetchone()[0],
                    0,
                )
            finally:
                store.db.close()

    def test_critical_vs_descriptive_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = open_store()
            try:
                t0 = datetime.now(timezone.utc)
                source = dict(
                    card_name="Split Card",
                    issuer="Fixture",
                    source_url="https://example.org/split",
                    observed_at=t0.isoformat(),
                    evidence=["Annual fee: INR 500", "Merchant offer: 10% off on dining"],
                )
                self.assertEqual(execute(store, [source], Path(tmp), True)["counts"], {"inserted": 1})

                # Descriptive-only change auto-applies without manual review
                source["observed_at"] = (t0 + timedelta(days=1)).isoformat()
                source["evidence"] = [
                    "Annual fee: INR 500",
                    "Merchant offer: 20% off on travel",
                    "4 complimentary airport lounge visits per year",
                ]
                self.assertEqual(execute(store, [source], Path(tmp), True)["counts"], {"updated": 1})
                card = store.export()[0]
                self.assertEqual(card["version"], 2)
                self.assertFalse(card["pending_review"])
                self.assertEqual(len(card["benefits"]), 1)
                self.assertEqual(card["merchant_offers"][0]["description"], "Merchant offer: 20% off on travel")

                # Simultaneous descriptive + critical change auto-applies descriptive and flags critical
                source["observed_at"] = (t0 + timedelta(days=2)).isoformat()
                source["evidence"] = [
                    "Annual fee: INR 1000",
                    "Merchant offer: 25% off on movies",
                    "4 complimentary airport lounge visits per year",
                ]
                self.assertEqual(execute(store, [source], Path(tmp), True)["counts"], {"flagged": 1})
                card = store.export()[0]
                self.assertEqual(card["annual_fee"], 500)
                self.assertEqual(card["merchant_offers"][0]["description"], "Merchant offer: 25% off on movies")
                self.assertTrue(card["pending_review"])

                obs_id = store.sql(
                    "SELECT observation_id FROM mf_history WHERE verification_status='flagged'"
                ).fetchone()[0]
                review(store, obs_id, "approve")
                final_card = store.export()[0]
                self.assertEqual(final_card["annual_fee"], 1000)
                self.assertFalse(final_card["pending_review"])
            finally:
                store.db.close()

    def test_flagged_first_observation_approved_with_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_file = str(Path(tmp) / "first_obs.sqlite")
            store = open_store(db_file)
            try:
                source = dict(
                    card_name="Conflicted Launch Card",
                    issuer="Fixture",
                    source_url="https://example.org/conflicted-launch",
                    observed_at=now(),
                    evidence=["Annual fee: INR 499", "Renewal fee: INR 999"],
                )
                self.assertEqual(execute(store, [source], Path(tmp), True)["counts"], {"flagged": 1})
                self.assertEqual(store.export(), [])

                obs_id = store.sql(
                    "SELECT observation_id FROM mf_history WHERE verification_status='flagged'"
                ).fetchone()[0]
                # Approving without resolving the conflict must fail clearly.
                with self.assertRaises(ValueError):
                    review(store, obs_id, "approve")

                overrides = parse_cli_overrides(["annual_fee=499"])
                review(store, obs_id, "approve", overrides=overrides)
                exported = store.export()
                self.assertEqual(len(exported), 1)
                self.assertEqual(exported[0]["annual_fee"], 499.0)
                self.assertEqual(exported[0]["version"], 1)
                self.assertEqual(exported[0]["data_status"], "reviewed")
                self.assertFalse(exported[0]["pending_review"])
            finally:
                store.db.close()

            if not os.getenv("TEST_POSTGRES"):
                # Also verify end-to-end CLI approval on persistent SQLite DB
                store2 = Store(db_file)
                try:
                    self.assertEqual(store2.export()[0]["annual_fee"], 499.0)
                finally:
                    store2.db.close()

    def test_migrations_track_versions_and_preserve_semicolons(self):
        script = """
        -- comment with ; semicolon
        CREATE TABLE demo_items (id INTEGER PRIMARY KEY, note TEXT);
        CREATE TABLE demo_audit (msg TEXT);
        CREATE TRIGGER demo_items_ai AFTER INSERT ON demo_items
        BEGIN
            INSERT INTO demo_audit VALUES ('row;inserted');
            INSERT INTO demo_audit VALUES (NEW.note);
        END;
        INSERT INTO demo_items (id, note) VALUES (1, 'fee; waived; on spend');
        """
        stmts = list(iter_sqlite_statements(script))
        self.assertEqual(len(stmts), 4)
        conn = sqlite3.connect(":memory:")
        try:
            for stmt in stmts:
                conn.execute(stmt)
            rows = conn.execute("SELECT msg FROM demo_audit ORDER BY rowid").fetchall()
            self.assertEqual(rows, [("row;inserted",), ("fee; waived; on spend",)])
        finally:
            conn.close()

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "mig.sqlite")
            first = open_store(db_path)
            applied_once = first.sql("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            self.assertTrue(any(r[0] == "001_catalog.sql" for r in applied_once))
            if os.getenv("TEST_POSTGRES"):
                # Verify PostgreSQL master view exposes fee_options & completeness and omits dead columns
                cols = {
                    r[0]
                    for r in first.sql(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'mf_credit_card_master'"
                    ).fetchall()
                }
                self.assertIn("fee_options", cols)
                self.assertIn("completeness", cols)
                self.assertIn("pending_review", cols)
                self.assertIn("last_fetched_at", cols)
                for removed in ("card_network", "card_category", "card_variant", "status"):
                    self.assertNotIn(removed, cols)
            first.db.close()

            second = Store(None if os.getenv("TEST_POSTGRES") else db_path)
            try:
                applied_twice = second.sql("SELECT version FROM schema_migrations ORDER BY version").fetchall()
                self.assertEqual(applied_once, applied_twice)
            finally:
                second.db.close()

    def test_cli_review_persists_across_runs(self):
        if os.getenv("TEST_POSTGRES"):
            return
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "persistent.sqlite")
            store = Store(db_path)
            source = dict(
                card_name="Persistent Card",
                issuer="Fixture",
                source_url="https://example.org/persistent",
                observed_at=now(),
                evidence=["Annual fee: INR 200"],
            )
            execute(store, [source], Path(tmp), True)
            source["evidence"] = ["Annual fee: INR 600"]
            source["observed_at"] = now()
            execute(store, [source], Path(tmp), True)
            obs_id = store.sql(
                "SELECT observation_id FROM mf_history WHERE verification_status='flagged'"
            ).fetchone()[0]
            store.db.close()

            rc = cli(["--sqlite", db_path, "--review", obs_id, "--decision", "approve"])
            self.assertEqual(rc, 0)

            reopened = Store(db_path)
            try:
                source["observed_at"] = now()
                report = execute(reopened, [source], Path(tmp), True)
                self.assertEqual(report["counts"], {"unchanged": 1})
                self.assertEqual(reopened.export()[0]["annual_fee"], 600.0)
            finally:
                reopened.db.close()

    def test_db_architectural_constraints_and_audit_trail(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = open_store()
            try:
                source = dict(
                    card_name="Audit Trail Card",
                    issuer="Fixture",
                    source_url="https://example.org/audit-trail",
                    observed_at=now(),
                    evidence=["Annual fee: INR 200"],
                )
                rep1 = execute(store, [source], Path(tmp), True)
                hist_row = store.sql(
                    "SELECT entity_id, run_id FROM mf_history WHERE verification_status='inserted'"
                ).fetchone()
                self.assertEqual(str(hist_row[1]), rep1["run_id"])

                # Trigger flagged change & verify DB enforces at most 1 open flag per entity_id
                source["evidence"] = ["Annual fee: INR 500"]
                source["observed_at"] = now()
                execute(store, [source], Path(tmp), True)
                entity_id = hist_row[0]
                with self.assertRaises(Exception):
                    with store.transaction():
                        store.sql(
                            "INSERT INTO mf_history ("
                            "observation_id, entity_id, source_url, source_type, extracted_at, last_seen_at, "
                            "content_hash, candidate_hash, verification_status, candidate, issues, base_version"
                            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                "00000000-0000-0000-0000-000000000099",
                                entity_id,
                                "https://example.org/audit-trail",
                                "mapped_excerpt",
                                now(),
                                now(),
                                "h1",
                                "c2",
                                "flagged",
                                "{}",
                                "[]",
                                1,
                            ),
                        )

                # Verify CHECK constraint rejects invalid verification_status
                with self.assertRaises(Exception):
                    with store.transaction():
                        store.sql(
                            "INSERT INTO mf_history ("
                            "observation_id, entity_id, source_url, source_type, extracted_at, last_seen_at, "
                            "content_hash, candidate_hash, verification_status, candidate, issues, base_version"
                            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                "00000000-0000-0000-0000-000000000098",
                                entity_id,
                                "https://example.org/audit-trail",
                                "mapped_excerpt",
                                now(),
                                now(),
                                "h1",
                                "c3",
                                "invalid_status",
                                "{}",
                                "[]",
                                1,
                            ),
                        )

                # Approve and verify reviewed_at & reviewed_by audit columns are stamped
                obs_id = store.sql(
                    "SELECT observation_id FROM mf_history WHERE verification_status='flagged'"
                ).fetchone()[0]
                review(store, obs_id, "approve", reviewer="architect-qa")
                audited = store.sql(
                    "SELECT reviewed_at, reviewed_by FROM mf_history WHERE observation_id=?",
                    (obs_id,),
                ).fetchone()
                self.assertIsNotNone(audited[0])
                self.assertEqual(audited[1], "architect-qa")
            finally:
                store.db.close()
