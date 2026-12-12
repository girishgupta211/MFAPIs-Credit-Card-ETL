"""Fast, deterministic unit tests for pipeline.scheduler and config/schedule.json."""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from pipeline import scheduler as sched_mod
from pipeline.scheduler import (
    CronSchedule,
    ETLScheduler,
    LockAcquisitionError,
    LockManager,
    _resolve_timezone,
    main as scheduler_cli,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_SCHEDULE_CONFIG = REPO_ROOT / "config" / "schedule.json"


def _sample_card(
    card_id: str,
    issuer: str = "HDFC Bank",
    name: str = "Regalia Gold",
    annual_fee: int = 2500,
    joining_fee: int = 2500,
) -> dict:
    fresh_ts = datetime.now(timezone.utc).isoformat()
    return {
        "card_id": card_id,
        "issuer": issuer,
        "card_name": name,
        "source_url": f"https://example.com/{card_id}",
        "official_url": f"https://example.com/{card_id}",
        "joining_fee": joining_fee,
        "annual_fee": annual_fee,
        "annual_fee_waiver_spend": 400000,
        "forex_markup_pct": 2.0,
        "domestic_lounge_visits": 8,
        "international_lounge_visits": 6,
        "card_network": ["Visa"],
        "card_category": ["travel"],
        "upi_enabled": False,
        "rewards": [
            {
                "reward_type": "points",
                "reward_rate": 4,
                "reward_unit": "points per INR 150",
                "rate_is_maximum": False,
                "spend_category": "Retail spends",
                "monthly_cap": None,
                "statement_cycle_cap": None,
                "exclusions": "Fuel, Wallet",
            }
        ],
        "benefits": [
            {
                "benefit_type": "lounge",
                "benefit_description": "8 complimentary domestic lounge visits via DreamFolks",
                "conditions": None,
            }
        ],
        "evidence": {
            "annual_fee": [f"Annual fee: Rs. {annual_fee}"],
            "domestic_lounge_visits": ["8 complimentary domestic lounge visits per year"],
        },
        "last_fetched_at": fresh_ts,
        "last_verified_at": fresh_ts,
    }


def _make_temp_repo(tmp_dir: str, schedule_overrides: dict | None = None) -> Path:
    root = Path(tmp_dir)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "data").mkdir(parents=True, exist_ok=True)
    (root / "artifacts").mkdir(parents=True, exist_ok=True)

    cfg = json.loads(REAL_SCHEDULE_CONFIG.read_text(encoding="utf-8"))
    if schedule_overrides:
        cfg.update(schedule_overrides)
    (root / "config" / "schedule.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    (root / "config" / "products.json").write_text("[]\n", encoding="utf-8")
    return root


class TestCronSchedule(unittest.TestCase):
    def test_wildcards_steps_lists_and_ranges(self):
        c_step = CronSchedule("0 */6 * * *")
        self.assertTrue(c_step.matches(datetime(2026, 12, 14, 0, 0)))
        self.assertTrue(c_step.matches(datetime(2026, 12, 14, 6, 0)))
        self.assertTrue(c_step.matches(datetime(2026, 12, 14, 18, 0, 45)))
        self.assertFalse(c_step.matches(datetime(2026, 12, 14, 3, 0)))
        self.assertFalse(c_step.matches(datetime(2026, 12, 14, 6, 1)))

        c_combo = CronSchedule("1,15,30-35/2 9-17 * 1,6,12 1-5")
        self.assertEqual(c_combo.minutes, frozenset({1, 15, 30, 32, 34}))
        self.assertEqual(c_combo.hours, frozenset(range(9, 18)))
        self.assertEqual(c_combo.months, frozenset({1, 6, 12}))
        self.assertEqual(c_combo.dows, frozenset({1, 2, 3, 4, 5}))
        # 2026-12-14 is Monday
        self.assertTrue(c_combo.matches(datetime(2026, 12, 14, 9, 32)))
        self.assertFalse(c_combo.matches(datetime(2026, 12, 14, 9, 33)))
        # 2026-12-13 is Sunday
        self.assertFalse(c_combo.matches(datetime(2026, 12, 13, 9, 32)))

    def test_sunday_zero_and_seven_and_range_ending_in_seven(self):
        c0 = CronSchedule("0 1 * * 0")
        c7 = CronSchedule("0 1 * * 7")
        c_range = CronSchedule("0 1 * * 5-7")
        # 2026-12-13 is Sunday, 2026-12-12 is Saturday, 2026-12-11 is Friday, 2026-12-14 is Monday
        sunday = datetime(2026, 12, 13, 1, 0)
        saturday = datetime(2026, 12, 12, 1, 0)
        friday = datetime(2026, 12, 11, 1, 0)
        monday = datetime(2026, 12, 14, 1, 0)

        self.assertTrue(c0.matches(sunday))
        self.assertTrue(c7.matches(sunday))
        self.assertFalse(c0.matches(monday))
        self.assertFalse(c7.matches(saturday))

        self.assertTrue(c_range.matches(friday))
        self.assertTrue(c_range.matches(saturday))
        self.assertTrue(c_range.matches(sunday))
        self.assertFalse(c_range.matches(monday))

    def test_dom_and_dow_standard_or_semantics(self):
        # 15th of month OR Monday
        c_both = CronSchedule("0 10 15 * 1")
        # 2026-12-14 is Monday (not 15th) -> matches via DOW
        self.assertTrue(c_both.matches(datetime(2026, 12, 14, 10, 0)))
        # 2026-12-15 is Tuesday (15th) -> matches via DOM
        self.assertTrue(c_both.matches(datetime(2026, 12, 15, 10, 0)))
        # 2026-12-16 is Wednesday (16th) -> neither matches
        self.assertFalse(c_both.matches(datetime(2026, 12, 16, 10, 0)))

        # Only DOM restricted
        c_dom = CronSchedule("0 10 15 * *")
        self.assertTrue(c_dom.matches(datetime(2026, 12, 15, 10, 0)))
        self.assertFalse(c_dom.matches(datetime(2026, 12, 14, 10, 0)))

        # Only DOW restricted
        c_dow = CronSchedule("15 2 * * 1")
        self.assertTrue(c_dow.matches(datetime(2026, 12, 14, 2, 15)))
        self.assertFalse(c_dow.matches(datetime(2026, 12, 15, 2, 15)))

    def test_macros(self):
        self.assertEqual(CronSchedule("@hourly").expanded, "0 * * * *")
        self.assertEqual(CronSchedule("@daily").expanded, "0 0 * * *")
        self.assertEqual(CronSchedule("@weekly").expanded, "0 0 * * 0")
        self.assertEqual(CronSchedule("@monthly").expanded, "0 0 1 * *")

        self.assertTrue(CronSchedule("@hourly").matches(datetime(2026, 1, 5, 14, 0)))
        self.assertTrue(CronSchedule("@daily").matches(datetime(2026, 1, 5, 0, 0)))
        self.assertTrue(CronSchedule("@weekly").matches(datetime(2026, 12, 13, 0, 0)))  # Sunday
        self.assertFalse(CronSchedule("@weekly").matches(datetime(2026, 12, 14, 0, 0)))  # Monday
        self.assertTrue(CronSchedule("@monthly").matches(datetime(2026, 3, 1, 0, 0)))
        self.assertFalse(CronSchedule("@monthly").matches(datetime(2026, 3, 2, 0, 0)))

    def test_next_run_strictly_after_and_rollovers(self):
        ist = _resolve_timezone("Asia/Kolkata")

        # Exact match must advance strictly after
        c_mon = CronSchedule("15 2 * * 1")
        mon_exact = datetime(2026, 12, 14, 2, 15, 0, tzinfo=ist)
        nxt = c_mon.next_run(mon_exact)
        self.assertEqual(nxt, datetime(2026, 12, 21, 2, 15, 0, tzinfo=ist))
        self.assertGreater(nxt, mon_exact)

        # Seconds/microseconds truncated to next minute boundary
        mon_just_before = datetime(2026, 12, 14, 2, 14, 59, 999999, tzinfo=ist)
        self.assertEqual(c_mon.next_run(mon_just_before), datetime(2026, 12, 14, 2, 15, 0, tzinfo=ist))

        # Month rollover skipping 30-day April
        c_31 = CronSchedule("0 0 31 * *")
        self.assertEqual(
            c_31.next_run(datetime(2026, 3, 31, 0, 0)),
            datetime(2026, 5, 31, 0, 0),
        )

        # Year rollover
        c_ny = CronSchedule("0 0 1 1 *")
        self.assertEqual(
            c_ny.next_run(datetime(2026, 12, 31, 23, 59, 30)),
            datetime(2027, 1, 1, 0, 0),
        )

        # Leap-year rollover (fast jump, must finish in well under 50ms)
        c_leap = CronSchedule("0 0 29 2 *")
        t0 = time.monotonic()
        leap_next = c_leap.next_run(datetime(2024, 2, 29, 0, 0))
        elapsed = time.monotonic() - t0
        self.assertEqual(leap_next, datetime(2028, 2, 29, 0, 0))
        self.assertLess(elapsed, 0.1)

    def test_invalid_expressions_raise_value_error(self):
        invalid_exprs = [
            "",
            "   ",
            "@yearly",
            "@invalid",
            "* * * *",
            "* * * * * *",
            "60 * * * *",
            "* 24 * * *",
            "* * 0 * *",
            "* * 32 * *",
            "* * * 0 *",
            "* * * 13 *",
            "* * * * 8",
            "10-5 * * * *",
            "*/0 * * * *",
            "*/-2 * * * *",
            "*/abc * * * *",
            "5/2 * * * *",
            "1,,2 * * * *",
            "1, * * * *",
            "1-2-3 * * * *",
            "-1 * * * *",
            "foo * * * *",
        ]
        for expr in invalid_exprs:
            with self.subTest(expr=expr):
                with self.assertRaises(ValueError):
                    CronSchedule(expr)

        # Impossible calendar date (Feb 31 with unrestricted DOW)
        with self.assertRaises(ValueError):
            CronSchedule("0 0 31 2 *").next_run(datetime(2026, 1, 1, 0, 0))


class TestLockManager(unittest.TestCase):
    def test_exclusive_acquire_contention_and_clean_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "artifacts" / "scheduler.lock"
            with LockManager(lock_path, max_age_seconds=7200, job_name="live_catalog_etl") as lock:
                self.assertTrue(lock_path.exists())
                payload = json.loads(lock_path.read_text(encoding="utf-8"))
                self.assertEqual(payload["pid"], os.getpid())
                self.assertEqual(payload["job"], "live_catalog_etl")
                self.assertIn("created_at", payload)
                self.assertEqual(lock.payload["pid"], os.getpid())

                # Second acquisition while live process holds fresh lock must fail
                with self.assertRaises(LockAcquisitionError):
                    with LockManager(
                        lock_path,
                        max_age_seconds=7200,
                        job_name="other_job",
                        pid_alive_fn=lambda pid: True,
                    ):
                        pass

            # Released cleanly on exit
            self.assertFalse(lock_path.exists())

    def test_stale_dead_pid_lock_is_auto_healed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "scheduler.lock"
            stale_payload = {
                "pid": 999999,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "job": "crashed_job",
            }
            lock_path.write_text(json.dumps(stale_payload), encoding="utf-8")

            with LockManager(
                lock_path,
                max_age_seconds=7200,
                job_name="recovery_job",
                pid_alive_fn=lambda pid: False,
            ) as lock:
                self.assertTrue(lock_path.exists())
                new_payload = json.loads(lock_path.read_text(encoding="utf-8"))
                self.assertEqual(new_payload["pid"], os.getpid())
                self.assertEqual(new_payload["job"], "recovery_job")
                self.assertIsNotNone(lock.last_heal_result)

            self.assertFalse(lock_path.exists())

    def test_stale_expired_lock_is_auto_healed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "scheduler.lock"
            expired_ts = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
            lock_path.write_text(
                json.dumps({"pid": os.getpid(), "created_at": expired_ts, "job": "hung_job"}),
                encoding="utf-8",
            )

            with LockManager(
                lock_path,
                max_age_seconds=3600,
                job_name="fresh_job",
                pid_alive_fn=lambda pid: True,
            ) as lock:
                self.assertTrue(lock.last_heal_result["removed"])
                self.assertEqual(lock.last_heal_result["reason"], "expired_lock")
                self.assertEqual(json.loads(lock_path.read_text(encoding="utf-8"))["job"], "fresh_job")

            self.assertFalse(lock_path.exists())

    def test_release_does_not_unlink_foreign_pid_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "scheduler.lock"
            mgr = LockManager(lock_path, max_age_seconds=7200, job_name="mine")
            mgr.acquire()
            # Simulate lock file now belonging to another PID
            foreign = {
                "pid": os.getpid() + 12345,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "job": "foreign",
            }
            lock_path.write_text(json.dumps(foreign), encoding="utf-8")
            mgr.release()
            # Foreign lock must remain intact
            self.assertTrue(lock_path.exists())
            self.assertEqual(json.loads(lock_path.read_text(encoding="utf-8"))["pid"], foreign["pid"])


class TestETLScheduler(unittest.TestCase):
    def test_loads_real_schedule_config_and_get_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "scheduler_state.json"
            lock_path = Path(tmp) / "scheduler.lock"
            scheduler = ETLScheduler(
                repo_root=REPO_ROOT,
                config_path=REAL_SCHEDULE_CONFIG,
                state_path=state_path,
                lock_path=lock_path,
                sleep_fn=lambda _: None,
            )
            self.assertEqual(scheduler.tz_name, "Asia/Kolkata")
            self.assertEqual(
                list(scheduler.jobs.keys()),
                ["url_discovery", "live_catalog_etl", "derived_artifacts", "health_auto_heal"],
            )
            self.assertEqual(scheduler.jobs["live_catalog_etl"].triggers, ("derived_artifacts",))
            self.assertAlmostEqual(scheduler.min_retention_ratio, 0.7)

            ist = _resolve_timezone("Asia/Kolkata")
            fixed_now = datetime(2026, 12, 12, 11, 25, 0, tzinfo=ist)  # Saturday
            status = scheduler.get_status(now=fixed_now)

            self.assertEqual(status["timezone"], "Asia/Kolkata")
            self.assertEqual(status["overall_status"], "ok")
            self.assertEqual(len(status["jobs"]), 4)
            self.assertFalse(status["lock"]["locked"])
            self.assertEqual(status["recent_runs"], [])

            by_name = {j["name"]: j for j in status["jobs"]}
            # url_discovery: Sunday 01:00 IST -> 2026-12-13T01:00:00+05:30
            self.assertEqual(
                by_name["url_discovery"]["next_run_at"],
                datetime(2026, 12, 13, 1, 0, 0, tzinfo=ist).isoformat(),
            )
            # live_catalog_etl: Monday 02:15 IST -> 2026-12-14T02:15:00+05:30
            self.assertEqual(
                by_name["live_catalog_etl"]["next_run_at"],
                datetime(2026, 12, 14, 2, 15, 0, tzinfo=ist).isoformat(),
            )
            # health_auto_heal: every 6h -> 2026-12-12T12:00:00+05:30
            self.assertEqual(
                by_name["health_auto_heal"]["next_run_at"],
                datetime(2026, 12, 12, 12, 0, 0, tzinfo=ist).isoformat(),
            )
            self.assertEqual(by_name["live_catalog_etl"]["triggers"], ["derived_artifacts"])

    def test_transient_failure_recovers_with_retry_backoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)
            sleeps: list[float] = []
            calls = [0]

            def flaky_handler():
                calls[0] += 1
                if calls[0] < 3:
                    raise ConnectionError(f"temporary network error #{calls[0]}")
                return {"status": "ok", "discovered": 12}

            scheduler = ETLScheduler(
                repo_root=root,
                job_handlers={"url_discovery": flaky_handler},
                sleep_fn=sleeps.append,
            )
            result = scheduler.run_job("url_discovery")

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["attempts"], 3)
            self.assertIsNone(result["error"])
            self.assertEqual(result["details"]["discovered"], 12)
            self.assertEqual(len(sleeps), 2)

            state = scheduler.load_state()
            self.assertEqual(state["jobs"]["url_discovery"]["consecutive_failures"], 0)
            self.assertEqual(state["jobs"]["url_discovery"]["last_status"], "ok")
            self.assertEqual(len(state["recent_runs"]), 1)

    def test_non_retryable_and_exhausted_failures_record_consecutive_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)

            def non_retryable_fail():
                raise ValueError("fatal schema mismatch")

            scheduler = ETLScheduler(
                repo_root=root,
                job_handlers={"health_auto_heal": non_retryable_fail},
                sleep_fn=lambda _: None,
            )
            self.assertEqual(scheduler.healer.circuit_breaker.failure_threshold, 3)
            self.assertEqual(scheduler.healer.circuit_breaker.cooldown_seconds, 1800)

            # Non-retryable ValueError must NOT waste retries (1 attempt via auto_heal taxonomy)
            r1 = scheduler.run_job("health_auto_heal")
            self.assertEqual(r1["status"], "failed")
            self.assertEqual(r1["attempts"], 1)
            self.assertIn("ValueError: fatal schema mismatch", r1["error"])
            self.assertEqual(scheduler.get_status()["overall_status"], "degraded")

            # Transient ConnectionError exhausts max_attempts (1 + max_retries=1 -> 2 attempts)
            scheduler._handlers["health_auto_heal"] = lambda: (_ for _ in ()).throw(
                ConnectionError("503 service unavailable")
            )
            r2 = scheduler.run_job("health_auto_heal")
            self.assertEqual(r2["status"], "failed")
            self.assertEqual(r2["attempts"], 2)

            scheduler._handlers["health_auto_heal"] = non_retryable_fail
            scheduler.run_job("health_auto_heal")
            status = scheduler.get_status()
            health_row = next(j for j in status["jobs"] if j["name"] == "health_auto_heal")
            self.assertEqual(health_row["consecutive_failures"], 3)
            self.assertEqual(status["overall_status"], "unhealthy")

            # Recovery resets consecutive_failures to 0
            scheduler._handlers["health_auto_heal"] = lambda: {"status": "healed"}
            r_ok = scheduler.run_job("health_auto_heal")
            self.assertEqual(r_ok["status"], "healed")
            self.assertEqual(scheduler.get_status()["overall_status"], "ok")
            self.assertEqual(scheduler.load_state()["jobs"]["health_auto_heal"]["consecutive_failures"], 0)

    def test_downstream_trigger_cascading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)
            call_order: list[str] = []

            def fake_etl():
                call_order.append("live_catalog_etl")
                return {"status": "ok", "new_count": 50}

            def fake_derived():
                call_order.append("derived_artifacts")
                return {"status": "ok", "articles": 6}

            scheduler = ETLScheduler(
                repo_root=root,
                job_handlers={
                    "live_catalog_etl": fake_etl,
                    "derived_artifacts": fake_derived,
                },
                sleep_fn=lambda _: None,
            )

            # Cascade enabled (default)
            res = scheduler.run_job("live_catalog_etl", cascade=True)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(call_order, ["live_catalog_etl", "derived_artifacts"])
            self.assertEqual(len(res["triggered_runs"]), 1)
            self.assertEqual(res["triggered_runs"][0]["job"], "derived_artifacts")
            self.assertEqual(res["triggered_runs"][0]["trigger"], "cascade:live_catalog_etl")

            # Cascade disabled
            call_order.clear()
            res_no_cascade = scheduler.run_job("live_catalog_etl", cascade=False)
            self.assertEqual(call_order, ["live_catalog_etl"])
            self.assertEqual(res_no_cascade["triggered_runs"], [])

    def test_catastrophic_drop_non_regression_rollback_preserves_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)
            good_cards = [_sample_card(f"card-{i}", name=f"Card {i}") for i in range(10)]
            (root / "data" / "cards.json").write_text(json.dumps(good_cards), encoding="utf-8")
            (root / "docs" / "data" / "cards.json").write_text(json.dumps(good_cards), encoding="utf-8")

            derived_mock = MagicMock(return_value={"status": "ok"})
            scheduler = ETLScheduler(
                repo_root=root,
                job_handlers={"derived_artifacts": derived_mock},
                sleep_fn=lambda _: None,
            )

            # Simulate run_coverage producing a catastrophic drop (2 of 10 cards = 20% < 70%)
            def fake_run_coverage(store, products=None, output_dir=Path("live"), **_kwargs):
                combined = Path(output_dir) / "combined"
                combined.mkdir(parents=True, exist_ok=True)
                (combined / "cards.json").write_text(json.dumps(good_cards[:2]), encoding="utf-8")
                (combined / "quality.json").write_text(json.dumps({"record_count": 2}), encoding="utf-8")
                return 1

            fake_store = MagicMock()
            with (
                patch.object(scheduler, "_open_store", return_value=fake_store),
                patch("pipeline.coverage.run_coverage", side_effect=fake_run_coverage),
            ):
                result = scheduler.run_job("live_catalog_etl", cascade=True)

            self.assertEqual(result["status"], "degraded_rolled_back")
            self.assertFalse(result["details"]["synced"])
            self.assertEqual(result["details"]["previous_count"], 10)
            self.assertEqual(result["details"]["new_count"], 2)

            # Last-known-good catalog MUST be preserved intact in both data/ and docs/data/
            preserved_data = json.loads((root / "data" / "cards.json").read_text(encoding="utf-8"))
            preserved_docs = json.loads((root / "docs" / "data" / "cards.json").read_text(encoding="utf-8"))
            self.assertEqual(len(preserved_data), 10)
            self.assertEqual(len(preserved_docs), 10)
            self.assertEqual([c["card_id"] for c in preserved_data], [c["card_id"] for c in good_cards])

            # Downstream derived_artifacts MUST NOT be triggered on a rolled-back catalog
            derived_mock.assert_not_called()
            self.assertEqual(result["triggered_runs"], [])

            # Now test healthy refresh (9 of 10 cards = 90% >= 70%) syncs atomically & cascades!
            def fake_healthy_coverage(store, products=None, output_dir=Path("live"), **_kwargs):
                combined = Path(output_dir) / "combined"
                combined.mkdir(parents=True, exist_ok=True)
                updated = good_cards[:9]
                (combined / "cards.json").write_text(json.dumps(updated), encoding="utf-8")
                (combined / "quality.json").write_text(json.dumps({"record_count": 9}), encoding="utf-8")
                return 0

            with (
                patch.object(scheduler, "_open_store", return_value=fake_store),
                patch("pipeline.coverage.run_coverage", side_effect=fake_healthy_coverage),
            ):
                healthy_res = scheduler.run_job("live_catalog_etl", cascade=True)

            self.assertEqual(healthy_res["status"], "ok")
            self.assertTrue(healthy_res["details"]["synced"])
            self.assertEqual(len(json.loads((root / "data" / "cards.json").read_text(encoding="utf-8"))), 9)
            self.assertEqual(len(json.loads((root / "docs" / "data" / "cards.json").read_text(encoding="utf-8"))), 9)
            self.assertTrue((root / "artifacts" / "backups" / "cards.previous.json").exists())
            derived_mock.assert_called_once()

    def test_default_derived_artifacts_handler_runs_all_sub_pipelines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)
            old_cards = [
                _sample_card("c-1", "HDFC Bank", "Regalia Gold", annual_fee=2500),
                _sample_card("c-2", "Axis Bank", "Atlas", annual_fee=5000),
            ]
            new_cards = [
                _sample_card("c-1", "HDFC Bank", "Regalia Gold", annual_fee=3500),  # fee devaluation!
                _sample_card("c-2", "Axis Bank", "Atlas", annual_fee=5000),
            ]
            (root / "artifacts" / "backups").mkdir(parents=True, exist_ok=True)
            (root / "artifacts" / "backups" / "cards.previous.json").write_text(
                json.dumps(old_cards), encoding="utf-8"
            )
            (root / "data" / "cards.json").write_text(json.dumps(new_cards), encoding="utf-8")
            (root / "docs" / "data" / "cards.json").write_text(json.dumps(new_cards), encoding="utf-8")

            scheduler = ETLScheduler(repo_root=root, sleep_fn=lambda _: None)
            with patch.dict(os.environ, {}, clear=False):
                # Ensure no external alert channel env vars trigger network calls
                for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ALERT_WEBHOOK_URL", "SMTP_HOST", "ALERT_EMAIL_TO"):
                    os.environ.pop(key, None)
                result = scheduler.run_job("derived_artifacts")

            self.assertIn(result["status"], ("ok", "healed"))
            self.assertEqual(result["details"]["changelog"]["event_count"], 1)
            self.assertGreater(result["details"]["insights"]["article_count"], 0)
            self.assertTrue((root / "docs" / "data" / "changelog.json").exists())
            self.assertTrue((root / "docs" / "data" / "insights.json").exists())
            self.assertTrue((root / "docs" / "data" / "transfers.json").exists())
            self.assertTrue((root / "docs" / "sitemap.xml").exists())
            self.assertTrue((root / "docs" / "robots.txt").exists())

    def test_run_due_jobs_fires_once_per_cron_minute(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)
            fired: list[str] = []

            scheduler = ETLScheduler(
                repo_root=root,
                job_handlers={
                    "live_catalog_etl": lambda: (fired.append("live_catalog_etl"), {"status": "ok"})[1],
                    "derived_artifacts": lambda: (fired.append("derived_artifacts"), {"status": "ok"})[1],
                    "health_auto_heal": lambda: (fired.append("health_auto_heal"), {"status": "ok"})[1],
                    "url_discovery": lambda: (fired.append("url_discovery"), {"status": "ok"})[1],
                },
                sleep_fn=lambda _: None,
            )

            ist = _resolve_timezone("Asia/Kolkata")
            # Monday 02:15:05 IST -> matches live_catalog_etl (15 2 * * 1) + cascades derived_artifacts
            monday_0215 = datetime(2026, 12, 14, 2, 15, 5, tzinfo=ist)
            runs_first = scheduler.run_due_jobs(now=monday_0215)
            self.assertEqual([r["job"] for r in runs_first], ["live_catalog_etl", "derived_artifacts"])
            self.assertEqual(fired, ["live_catalog_etl", "derived_artifacts"])

            # Calling again in the SAME minute (02:15:45) must NOT double-fire
            runs_same_min = scheduler.run_due_jobs(now=datetime(2026, 12, 14, 2, 15, 45, tzinfo=ist))
            self.assertEqual(runs_same_min, [])
            self.assertEqual(fired, ["live_catalog_etl", "derived_artifacts"])

            # Calling at non-matching minute (02:16:00) fires nothing
            runs_next_min = scheduler.run_due_jobs(now=datetime(2026, 12, 14, 2, 16, 0, tzinfo=ist))
            self.assertEqual(runs_next_min, [])

            # Calling at 06:00:00 IST fires health_auto_heal (0 */6 * * *)
            runs_0600 = scheduler.run_due_jobs(now=datetime(2026, 12, 14, 6, 0, 0, tzinfo=ist))
            self.assertEqual([r["job"] for r in runs_0600], ["health_auto_heal"])

    def test_recent_runs_ring_buffer_capped_at_50(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)
            counter = [0]

            def count_handler():
                counter[0] += 1
                return {"status": "ok", "seq": counter[0]}

            scheduler = ETLScheduler(
                repo_root=root,
                job_handlers={"health_auto_heal": count_handler},
                sleep_fn=lambda _: None,
            )
            for _ in range(55):
                scheduler.run_job("health_auto_heal")

            state = scheduler.load_state()
            self.assertEqual(len(state["recent_runs"]), 50)
            self.assertEqual(state["recent_runs"][0]["details"]["seq"], 6)
            self.assertEqual(state["recent_runs"][-1]["details"]["seq"], 55)

    def test_run_daemon_max_ticks_and_clean_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)
            ist = _resolve_timezone("Asia/Kolkata")
            tick_times = iter(
                [
                    datetime(2026, 12, 14, 6, 0, 10, tzinfo=ist),  # fires health_auto_heal
                    datetime(2026, 12, 14, 6, 0, 40, tzinfo=ist),  # same minute -> no double-fire
                ]
            )
            sleeps: list[float] = []
            calls = [0]

            def health_fn():
                calls[0] += 1
                return {"status": "ok"}

            scheduler = ETLScheduler(
                repo_root=root,
                job_handlers={"health_auto_heal": health_fn},
                sleep_fn=lambda _: None,
            )

            summary = scheduler.run_daemon(
                tick_seconds=5,
                max_ticks=2,
                sleep_fn=sleeps.append,
                now_fn=lambda: next(tick_times),
            )
            self.assertEqual(summary["ticks"], 2)
            self.assertFalse(summary["stopped_by_signal"])
            self.assertEqual(calls[0], 1)
            self.assertEqual(len(summary["runs"]), 1)
            self.assertEqual(sleeps, [5.0])  # slept once between tick 1 and tick 2, not after tick 2

    def test_run_daemon_skips_tick_gracefully_when_lock_contended(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)
            ist = _resolve_timezone("Asia/Kolkata")
            lock_path = root / "artifacts" / "scheduler.lock"
            lock_path.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "job": "other_runner",
                    }
                ),
                encoding="utf-8",
            )
            handler = MagicMock(return_value={"status": "ok"})
            scheduler = ETLScheduler(
                repo_root=root,
                job_handlers={"health_auto_heal": handler},
                sleep_fn=lambda _: None,
                pid_alive_fn=lambda _: True,
            )
            summary = scheduler.run_daemon(
                tick_seconds=1,
                max_ticks=2,
                sleep_fn=lambda _: None,
                now_fn=lambda: datetime(2026, 12, 14, 6, 0, 0, tzinfo=ist),
            )
            self.assertEqual(summary["ticks"], 2)
            self.assertEqual(summary["runs"], [])
            handler.assert_not_called()


class TestSchedulerCLI(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = scheduler_cli(argv)
        return code, buf.getvalue()

    def test_cli_status_json_and_human_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            lock_path = Path(tmp) / "scheduler.lock"
            code, out = self._run_cli(
                [
                    "--repo-root",
                    str(REPO_ROOT),
                    "--config",
                    str(REAL_SCHEDULE_CONFIG),
                    "--state",
                    str(state_path),
                    "--lock",
                    str(lock_path),
                    "--status",
                    "--json",
                ]
            )
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["timezone"], "Asia/Kolkata")
            self.assertEqual(payload["overall_status"], "ok")
            self.assertEqual(len(payload["jobs"]), 4)

            code_h, out_h = self._run_cli(
                [
                    "--repo-root",
                    str(REPO_ROOT),
                    "--config",
                    str(REAL_SCHEDULE_CONFIG),
                    "--state",
                    str(state_path),
                    "--lock",
                    str(lock_path),
                    "--status",
                ]
            )
            self.assertEqual(code_h, 0)
            self.assertIn("live_catalog_etl", out_h)
            self.assertIn("health_auto_heal", out_h)

    def test_cli_run_now_dry_run_and_check_health_and_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_temp_repo(tmp)
            cards = [_sample_card("c-1")]
            (root / "data" / "cards.json").write_text(json.dumps(cards), encoding="utf-8")
            (root / "docs" / "data" / "cards.json").write_text(json.dumps(cards), encoding="utf-8")

            # --run-now health_auto_heal --dry-run --json
            code, out = self._run_cli(
                [
                    "--repo-root",
                    str(root),
                    "--run-now",
                    "health_auto_heal",
                    "--dry-run",
                    "--json",
                ]
            )
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "skipped_dry_run")
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["runs"][0]["job"], "health_auto_heal")
            self.assertEqual(payload["runs"][0]["status"], "skipped_dry_run")
            # Dry-run must NOT mutate scheduler_state.json
            self.assertFalse((root / "artifacts" / "scheduler_state.json").exists())

            # --check-health --dry-run --json detects missing derived artifacts (degraded -> exit 1)
            code_hc_deg, out_hc_deg = self._run_cli(
                [
                    "--repo-root",
                    str(root),
                    "--check-health",
                    "--dry-run",
                    "--json",
                ]
            )
            self.assertEqual(code_hc_deg, 1)
            hc_deg_payload = json.loads(out_hc_deg)
            self.assertEqual(hc_deg_payload["status"], "degraded")
            self.assertTrue(hc_deg_payload["dry_run"])

            # --check-health --json (with repair) auto-heals missing derived artifacts -> exit 0
            code_hc_heal, out_hc_heal = self._run_cli(
                [
                    "--repo-root",
                    str(root),
                    "--check-health",
                    "--json",
                ]
            )
            self.assertEqual(code_hc_heal, 0)
            self.assertEqual(json.loads(out_hc_heal)["status"], "healed")

            # Subsequent --check-health --dry-run --json is healthy -> exit 0
            code_hc_ok, out_hc_ok = self._run_cli(
                [
                    "--repo-root",
                    str(root),
                    "--check-health",
                    "--dry-run",
                    "--json",
                ]
            )
            self.assertEqual(code_hc_ok, 0)
            self.assertEqual(json.loads(out_hc_ok)["status"], "healthy")

            # --daemon --tick-seconds 0 --max-ticks 2 --dry-run --json
            code_d, out_d = self._run_cli(
                [
                    "--repo-root",
                    str(root),
                    "--daemon",
                    "--tick-seconds",
                    "0",
                    "--max-ticks",
                    "2",
                    "--dry-run",
                    "--json",
                ]
            )
            self.assertEqual(code_d, 0)
            d_payload = json.loads(out_d)
            self.assertEqual(d_payload["ticks"], 2)

            # Unknown job returns non-zero with JSON error
            code_bad, out_bad = self._run_cli(
                [
                    "--repo-root",
                    str(root),
                    "--run-now",
                    "does_not_exist",
                    "--json",
                ]
            )
            self.assertEqual(code_bad, 1)
            self.assertEqual(json.loads(out_bad)["status"], "error")


if __name__ == "__main__":
    unittest.main()
