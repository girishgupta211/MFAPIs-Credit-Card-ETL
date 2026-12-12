"""Comprehensive unit tests for pipeline.auto_heal (Auto-Heal Engine)."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import ssl
import tempfile
import unittest
import urllib.error

from pipeline.auto_heal import (
    AutoHealer,
    IssuerCircuitBreaker,
    RBI_DOMAIN_MIGRATIONS,
    atomic_write_json,
    check_non_regression,
    classify_failure,
    heal_broken_url,
    heal_stale_lock,
    main,
    retry_with_backoff,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_sample_cards(now_dt: datetime | None = None) -> list[dict]:
    ts = (now_dt or datetime.now(timezone.utc)).isoformat()
    return [
        {
            "card_id": "card-hdfc-infinia",
            "issuer": "HDFC Bank",
            "card_name": "Infinia Credit Card Metal Edition",
            "official_url": "https://www.hdfc.bank.in/credit-cards/infinia-credit-card",
            "source_url": "https://www.hdfc.bank.in/credit-cards/infinia-credit-card",
            "extracted_at": ts,
            "last_fetched_at": ts,
            "annual_fee": 12500.0,
            "joining_fee": 12500.0,
            "annual_fee_waiver_spend": 1000000.0,
            "forex_markup_pct": 2.0,
            "domestic_lounge_visits": 99,
            "international_lounge_visits": 99,
            "card_network": ["Visa"],
            "card_category": ["Super Premium", "Travel"],
            "upi_enabled": False,
            "benefits": [
                {
                    "benefit_type": "lounge",
                    "benefit_description": "Unlimited complimentary domestic and international airport lounge access",
                    "frequency": "unlimited",
                    "conditions": "Unlimited lounge access via Priority Pass",
                }
            ],
            "rewards": [
                {
                    "reward_type": "points",
                    "reward_rate": 5.0,
                    "reward_unit": "points per INR 150",
                    "spend_category": "All retail spends",
                    "monthly_cap": None,
                    "statement_cycle_cap": None,
                    "exclusions": "fuel, rent",
                }
            ],
            "reward_notes": [
                "Convert reward points to Singapore Airlines KrisFlyer miles at 1:1 ratio."
            ],
            "reward_exclusions": ["fuel", "rent"],
            "evidence": {
                "annual_fee": ["Annual Fee: ₹12,500 + GST"],
                "forex_markup_pct": ["Foreign Currency Markup: 2%"],
            },
        },
        {
            "card_id": "card-axis-ace",
            "issuer": "Axis Bank",
            "card_name": "Axis Bank ACE Credit Card",
            "official_url": "https://www.axis.bank.in/cards/credit-card/axis-bank-ace-credit-card",
            "source_url": "https://www.axis.bank.in/cards/credit-card/axis-bank-ace-credit-card",
            "extracted_at": ts,
            "last_fetched_at": ts,
            "annual_fee": 499.0,
            "joining_fee": 499.0,
            "annual_fee_waiver_spend": 200000.0,
            "forex_markup_pct": 3.5,
            "domestic_lounge_visits": 4,
            "card_network": ["Visa"],
            "card_category": ["Cashback"],
            "upi_enabled": False,
            "benefits": [
                {
                    "benefit_type": "lounge",
                    "benefit_description": "4 complimentary domestic airport lounge visits per year on spend of Rs 50,000 in previous 3 months",
                    "frequency": "annual",
                    "conditions": "Spend Rs 50,000 in preceding 3 calendar months",
                }
            ],
            "rewards": [
                {
                    "reward_type": "cashback",
                    "reward_rate": 5.0,
                    "reward_unit": "percent",
                    "spend_category": "Bill payments on Google Pay",
                    "monthly_cap": 500.0,
                    "statement_cycle_cap": None,
                    "exclusions": "fuel, wallet",
                }
            ],
            "reward_exclusions": ["fuel", "wallet"],
            "evidence": {
                "annual_fee": ["Annual Fee: ₹499"],
            },
        },
        {
            "card_id": "card-idfc-millennia",
            "issuer": "IDFC FIRST Bank",
            "card_name": "FIRST Millennia Credit Card",
            "official_url": "https://www.idfcfirst.bank.in/credit-card/first-millennia-credit-card",
            "source_url": "https://www.idfcfirst.bank.in/credit-card/first-millennia-credit-card",
            "extracted_at": ts,
            "last_fetched_at": ts,
            "annual_fee": 0.0,
            "joining_fee": 0.0,
            "forex_markup_pct": 3.5,
            "card_network": ["RuPay"],
            "card_category": ["Lifetime Free", "UPI"],
            "upi_enabled": True,
            "benefits": [],
            "rewards": [],
            "reward_exclusions": ["fuel"],
            "evidence": {
                "annual_fee": ["Annual Fee: NIL (Lifetime Free)"],
            },
        },
        {
            "card_id": "card-au-ixigo",
            "issuer": "AU Small Finance Bank",
            "card_name": "ixigo AU Credit Card",
            "official_url": "https://www.au.bank.in/personal-banking/credit-cards/ixigo-au-credit-card",
            "source_url": "https://www.au.bank.in/personal-banking/credit-cards/ixigo-au-credit-card",
            "extracted_at": ts,
            "last_fetched_at": ts,
            "annual_fee": 0.0,
            "joining_fee": 0.0,
            "forex_markup_pct": 0.0,
            "domestic_lounge_visits": 8,
            "international_lounge_visits": 1,
            "card_network": ["Visa", "RuPay"],
            "card_category": ["Travel", "Lifetime Free"],
            "upi_enabled": True,
            "benefits": [],
            "rewards": [],
            "reward_exclusions": ["fuel", "rent"],
            "evidence": {
                "forex_markup_pct": ["Zero forex markup fee (0%)"],
            },
        },
    ]


class TestRBIDomainMigrations(unittest.TestCase):
    def test_all_required_rbi_migrations_present(self):
        expected_pairs = {
            "hdfcbank.com": "hdfc.bank.in",
            "icicibank.com": "icici.bank.in",
            "axisbank.com": "axis.bank.in",
            "kotak.com": "kotak.bank.in",
            "indusind.com": "indusind.bank.in",
            "idfcfirstbank.com": "idfcfirst.bank.in",
            "aubank.in": "au.bank.in",
            "hsbc.co.in": "hsbc.bank.in",
            "sc.com": "sc.bank.in",
            "yesbank.in": "yes.bank.in",
            "equitasbank.com": "equitas.bank.in",
            "federalbank.co.in": "federal.bank.in",
        }
        for legacy, canonical in expected_pairs.items():
            self.assertEqual(RBI_DOMAIN_MIGRATIONS.get(legacy), canonical)
            self.assertEqual(
                RBI_DOMAIN_MIGRATIONS.get(f"www.{legacy}"),
                f"www.{canonical}",
            )


class TestClassifyFailure(unittest.TestCase):
    def test_domain_migration_detection(self):
        self.assertEqual(
            classify_failure(
                {
                    "source_url": "https://www.hdfcbank.com/personal/pay/cards/infinia",
                    "error": "source HTTP 404",
                }
            ),
            "domain_migration",
        )
        self.assertEqual(
            classify_failure("NameResolutionError for www.icicibank.com"),
            "domain_migration",
        )
        self.assertEqual(
            classify_failure(
                {"source_url": "https://sc.com/in/credit-cards/ultimate/", "error": "timeout"}
            ),
            "domain_migration",
        )
        self.assertEqual(
            classify_failure("redirected from https://www.federalbank.co.in/cards"),
            "domain_migration",
        )

    def test_domain_migration_no_false_positive_on_suffix_or_canonical(self):
        # "misc.com" must NOT false-match "sc.com"
        self.assertEqual(
            classify_failure(
                {"source_url": "https://www.misc.com/cards/foo", "error": "source HTTP 404"}
            ),
            "url_moved_404",
        )
        # Canonical .bank.in host is NOT a legacy domain
        self.assertEqual(
            classify_failure(
                {"source_url": "https://www.hdfc.bank.in/credit-cards/infinia", "error": "source HTTP 404"}
            ),
            "url_moved_404",
        )

    def test_url_moved_404_and_410(self):
        self.assertEqual(classify_failure(ValueError("source HTTP 404")), "url_moved_404")
        self.assertEqual(classify_failure("HTTP 410 Gone"), "url_moved_404")
        http_err = urllib.error.HTTPError(
            "https://www.axis.bank.in/cards/old", 404, "Not Found", {}, None
        )
        try:
            self.assertEqual(classify_failure(http_err), "url_moved_404")
        finally:
            http_err.close()
        self.assertEqual(
            classify_failure({"source_url": "https://www.axis.bank.in/cards/old", "status_code": 410}),
            "url_moved_404",
        )

    def test_exception_cause_chain(self):
        try:
            try:
                raise ConnectionResetError("peer reset")
            except ConnectionResetError as inner:
                raise RuntimeError("fetch wrapper failed") from inner
        except RuntimeError as outer:
            self.assertEqual(classify_failure(outer), "transient_network")

    def test_waf_or_robots_blocked(self):
        self.assertEqual(classify_failure(ValueError("source HTTP 403")), "waf_or_robots_blocked")
        self.assertEqual(
            classify_failure(ValueError("source disallows collection")),
            "waf_or_robots_blocked",
        )
        self.assertEqual(
            classify_failure("robots.txt policy unavailable"),
            "waf_or_robots_blocked",
        )
        self.assertEqual(
            classify_failure(ssl.SSLError("CERTIFICATE_VERIFY_FAILED")),
            "waf_or_robots_blocked",
        )
        self.assertEqual(
            classify_failure("Access Denied - Akamai EdgeSuite Reference #18.ab"),
            "waf_or_robots_blocked",
        )
        self.assertEqual(
            classify_failure("Blocked by Radware Bot Manager"),
            "waf_or_robots_blocked",
        )

    def test_transient_network(self):
        for code in (429, 500, 502, 503, 504):
            self.assertEqual(
                classify_failure(ValueError(f"source HTTP {code}")),
                "transient_network",
            )
        self.assertEqual(classify_failure(TimeoutError("read timed out")), "transient_network")
        self.assertEqual(
            classify_failure(ConnectionResetError("Connection reset by peer")),
            "transient_network",
        )
        self.assertEqual(
            classify_failure("HTTPSConnectionPool: ReadTimeout after 25s"),
            "transient_network",
        )

    def test_parse_drift(self):
        self.assertEqual(
            classify_failure(
                {
                    "source_url": "https://www.hdfc.bank.in/credit-cards/foo",
                    "result": "flagged",
                    "issues": ["no supported product facts"],
                }
            ),
            "parse_drift",
        )
        self.assertEqual(
            classify_failure(
                {
                    "source_url": "https://www.hdfc.bank.in/credit-cards/foo",
                    "issues": ["product identity requires review"],
                }
            ),
            "parse_drift",
        )
        self.assertEqual(
            classify_failure("membership period requires review"),
            "parse_drift",
        )

    def test_artifact_corrupt_or_missing(self):
        self.assertEqual(
            classify_failure(json.JSONDecodeError("Expecting value", "{bad", 1)),
            "artifact_corrupt_or_missing",
        )
        self.assertEqual(
            classify_failure(FileNotFoundError("data/cards.json")),
            "artifact_corrupt_or_missing",
        )
        self.assertEqual(
            classify_failure("FileNotFoundError: missing docs/data/cards.json"),
            "artifact_corrupt_or_missing",
        )

    def test_db_lock_or_connection(self):
        self.assertEqual(
            classify_failure(sqlite3.OperationalError("database is locked")),
            "db_lock_or_connection",
        )
        self.assertEqual(
            classify_failure("psycopg.OperationalError: connection to server failed"),
            "db_lock_or_connection",
        )
        self.assertEqual(
            classify_failure("PostgreSQL deadlock detected on mf_cards"),
            "db_lock_or_connection",
        )
        # DB error takes precedence over legacy URL present in event metadata
        self.assertEqual(
            classify_failure(
                {
                    "source_url": "https://www.hdfcbank.com/cards/foo",
                    "error": sqlite3.OperationalError("database is locked"),
                }
            ),
            "db_lock_or_connection",
        )

    def test_unknown(self):
        self.assertEqual(classify_failure(None), "unknown")
        self.assertEqual(classify_failure(""), "unknown")
        self.assertEqual(classify_failure({}), "unknown")
        self.assertEqual(classify_failure(ValueError("totally custom bug")), "unknown")


class TestIssuerCircuitBreaker(unittest.TestCase):
    def test_full_state_lifecycle_closed_open_half_open_closed(self):
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        cb = IssuerCircuitBreaker(failure_threshold=3, cooldown_seconds=1800)

        self.assertTrue(cb.allow_request("HDFC Bank", now=t0))
        cb.record_failure("HDFC Bank", reason="503", now=t0)
        cb.record_failure("HDFC Bank", reason="503", now=t0 + timedelta(seconds=10))
        self.assertEqual(cb.get_status("HDFC Bank", now=t0 + timedelta(seconds=10))["state"], "closed")
        self.assertTrue(cb.allow_request("HDFC Bank", now=t0 + timedelta(seconds=10)))

        # 3rd failure opens circuit
        t_open = t0 + timedelta(seconds=20)
        cb.record_failure("HDFC Bank", reason="timeout", now=t_open)
        status_open = cb.get_status("HDFC Bank", now=t_open + timedelta(seconds=100))
        self.assertEqual(status_open["state"], "open")
        self.assertEqual(status_open["consecutive_failures"], 3)
        self.assertAlmostEqual(status_open["cooldown_remaining_seconds"], 1700.0, places=2)
        self.assertFalse(cb.allow_request("HDFC Bank", now=t_open + timedelta(seconds=1799)))

        # Other issuers remain unaffected
        self.assertTrue(cb.allow_request("SBI Card", now=t_open + timedelta(seconds=100)))

        # After cooldown elapses, get_status stays read-only, allow_request transitions to half_open
        t_after = t_open + timedelta(seconds=1800)
        self.assertEqual(cb.get_status("HDFC Bank", now=t_after)["state"], "open")
        self.assertTrue(cb.allow_request("HDFC Bank", now=t_after))
        self.assertEqual(cb.get_status("HDFC Bank", now=t_after)["state"], "half_open")

        # Success in half_open closes breaker and resets failures
        cb.record_success("HDFC Bank", now=t_after + timedelta(seconds=5))
        status_closed = cb.get_status("HDFC Bank", now=t_after + timedelta(seconds=5))
        self.assertEqual(status_closed["state"], "closed")
        self.assertEqual(status_closed["consecutive_failures"], 0)
        self.assertIsNone(status_closed["opened_at"])

    def test_half_open_failure_reopens_immediately(self):
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        cb = IssuerCircuitBreaker(failure_threshold=2, cooldown_seconds=60)
        cb.record_failure("ICICI Bank", reason="502", now=t0)
        cb.record_failure("ICICI Bank", reason="502", now=t0)
        self.assertFalse(cb.allow_request("ICICI Bank", now=t0 + timedelta(seconds=30)))

        t_probe = t0 + timedelta(seconds=60)
        self.assertTrue(cb.allow_request("ICICI Bank", now=t_probe))
        self.assertEqual(cb.get_status("ICICI Bank", now=t_probe)["state"], "half_open")

        # Single failure in half_open immediately re-opens breaker
        cb.record_failure("ICICI Bank", reason="503", now=t_probe + timedelta(seconds=1))
        self.assertEqual(
            cb.get_status("ICICI Bank", now=t_probe + timedelta(seconds=2))["state"],
            "open",
        )
        self.assertFalse(cb.allow_request("ICICI Bank", now=t_probe + timedelta(seconds=10)))

    def test_serialization_roundtrip_and_summary(self):
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        cb = IssuerCircuitBreaker(failure_threshold=2, cooldown_seconds=300)
        cb.record_failure("Axis Bank", reason="429", now=t0)
        cb.record_failure("Axis Bank", reason="429", now=t0)
        cb.record_success("HDFC Bank", now=t0)

        serialized = cb.to_dict()
        restored = IssuerCircuitBreaker.from_dict(serialized)
        self.assertEqual(restored.to_dict(), serialized)

        summary = restored.get_status(now=t0 + timedelta(seconds=10))
        self.assertEqual(summary["open_count"], 1)
        self.assertEqual(summary["open_issuers"], ["Axis Bank"])
        self.assertIn("HDFC Bank", summary["issuers"])

    def test_invalid_init_args_raise(self):
        with self.assertRaises(ValueError):
            IssuerCircuitBreaker(failure_threshold=0)
        with self.assertRaises(ValueError):
            IssuerCircuitBreaker(cooldown_seconds=-1)


class TestRetryWithBackoff(unittest.TestCase):
    def test_retries_transient_then_succeeds_with_bounded_backoff(self):
        attempts = {"count": 0}
        sleeps: list[float] = []
        retries_logged: list[tuple] = []

        def flaky():
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise TimeoutError(f"attempt {attempts['count']} timed out")
            return "ok"

        result = retry_with_backoff(
            flaky,
            max_attempts=4,
            base_delay=0.5,
            max_delay=1.2,
            jitter=0.1,
            sleep_fn=sleeps.append,
            on_retry=lambda attempt, exc, delay, category: retries_logged.append(
                (attempt, category, delay)
            ),
        )
        self.assertEqual(result, "ok")
        self.assertEqual(attempts["count"], 3)
        self.assertEqual(len(sleeps), 2)
        self.assertGreaterEqual(sleeps[0], 0.5)
        self.assertLessEqual(sleeps[0], 0.6)
        self.assertGreaterEqual(sleeps[1], 1.0)
        self.assertLessEqual(sleeps[1], 1.1)
        self.assertEqual(retries_logged[0][0], 1)
        self.assertEqual(retries_logged[0][1], "transient_network")
        self.assertEqual(retries_logged[1][0], 2)

    def test_retries_db_lock_with_zero_jitter_and_max_delay_cap(self):
        calls = {"n": 0}
        sleeps: list[float] = []

        def locked_db():
            calls["n"] += 1
            raise sqlite3.OperationalError("database is locked")

        with self.assertRaises(sqlite3.OperationalError):
            retry_with_backoff(
                locked_db,
                max_attempts=4,
                base_delay=2.0,
                max_delay=5.0,
                jitter=0.0,
                sleep_fn=sleeps.append,
            )
        self.assertEqual(calls["n"], 4)
        self.assertEqual(sleeps, [2.0, 4.0, 5.0])

    def test_raises_immediately_for_non_retryable_errors(self):
        for exc in (
            ValueError("source HTTP 404"),
            ValueError("source disallows collection"),
            ValueError("source HTTP 403"),
            FileNotFoundError("data/cards.json"),
        ):
            calls = {"n": 0}
            sleeps: list[float] = []

            def fail(e=exc):
                calls["n"] += 1
                raise e

            with self.assertRaises(type(exc)):
                retry_with_backoff(fail, max_attempts=3, sleep_fn=sleeps.append)
            self.assertEqual(calls["n"], 1)
            self.assertEqual(sleeps, [])

    def test_custom_retryable_categories_and_three_arg_callback(self):
        calls = {"n": 0}
        seen_cb: list[tuple] = []

        def flaky_custom():
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("custom glitch")
            return "recovered"

        res = retry_with_backoff(
            flaky_custom,
            max_attempts=2,
            base_delay=0.1,
            jitter=0.0,
            sleep_fn=lambda _d: None,
            retryable_categories={"unknown"},
            on_retry=lambda attempt, exc, delay: seen_cb.append((attempt, str(exc), delay)),
        )
        self.assertEqual(res, "recovered")
        self.assertEqual(seen_cb, [(1, "custom glitch", 0.1)])

        with self.assertRaises(ValueError):
            retry_with_backoff(lambda: 1, max_attempts=0)


class TestHealBrokenUrl(unittest.TestCase):
    def test_rbi_domain_migration_without_probe(self):
        product = {
            "issuer": "HDFC Bank",
            "card_name": "Infinia Credit Card",
            "source_url": "https://www.hdfcbank.com/personal/pay/cards/credit-cards/infinia?ref=1",
        }
        result = heal_broken_url(product, ValueError("source HTTP 404"))
        self.assertTrue(result["healed"])
        self.assertEqual(result["strategy"], "rbi_domain_migration")
        self.assertEqual(
            result["new_url"],
            "https://www.hdfc.bank.in/personal/pay/cards/credit-cards/infinia?ref=1",
        )
        self.assertIsNone(result["fallback_type"])

    def test_rbi_domain_migration_respects_probe_fn(self):
        product = {
            "issuer": "ICICI Bank",
            "card_name": "Emeralde Private Metal Credit Card",
            "source_url": "https://www.icicibank.com/personal-banking/cards/credit-card/emeralde-private",
        }
        probed: list[str] = []

        def probe_ok(url: str) -> bool:
            probed.append(url)
            return url == "https://www.icici.bank.in/personal-banking/cards/credit-card/emeralde-private"

        res = heal_broken_url(product, "source HTTP 404", probe_fn=probe_ok)
        self.assertTrue(res["healed"])
        self.assertEqual(res["strategy"], "rbi_domain_migration")
        self.assertEqual(probed, [res["new_url"]])

        # When probe rejects migration, must NOT claim healed via migration
        res_fail = heal_broken_url(product, "source HTTP 404", probe_fn=lambda _u: False)
        self.assertFalse(res_fail["healed"])
        self.assertEqual(res_fail["strategy"], "none")

    def test_issuers_config_custom_domain_migration(self):
        issuers_cfg = [
            {"issuer": "Custom Bank", "domains": ["custom.bank.in", "oldcustombank.com"]}
        ]
        product = {
            "issuer": "Custom Bank",
            "card_name": "Custom Rewards Card",
            "source_url": "https://www.oldcustombank.com/cards/rewards",
        }
        res = heal_broken_url(product, "source HTTP 404", issuers_config=issuers_cfg)
        self.assertTrue(res["healed"])
        self.assertEqual(res["strategy"], "rbi_domain_migration")
        self.assertEqual(res["new_url"], "https://www.custom.bank.in/cards/rewards")

    def test_same_domain_rediscovery_accepts_best_match_and_blocks_cross_domain(self):
        product = {
            "issuer": "HDFC Bank",
            "card_name": "Infinia Credit Card Metal Edition",
            "source_url": "https://www.hdfc.bank.in/credit-cards/old-infinia-path",
        }

        def discover(_issuer: str):
            return [
                # Exact name match on THIRD-PARTY domain -> MUST BE REJECTED!
                {
                    "card_name": "Infinia Credit Card Metal Edition",
                    "source_url": "https://www.cardexpert.in/hdfc-infinia-metal-credit-card",
                },
                # Exact name match on ANOTHER BANK domain -> MUST BE REJECTED!
                {
                    "card_name": "Infinia Credit Card Metal Edition",
                    "source_url": "https://www.icici.bank.in/credit-cards/infinia-metal",
                },
                # Non-HTTPS scheme -> MUST BE REJECTED!
                {
                    "card_name": "Infinia Credit Card Metal Edition",
                    "source_url": "http://www.hdfc.bank.in/credit-cards/infinia-metal-edition",
                },
                # Different card on same domain -> low similarity, MUST BE REJECTED!
                {
                    "card_name": "Regalia Gold Credit Card",
                    "source_url": "https://www.hdfc.bank.in/credit-cards/regalia-gold",
                },
                # Genuine same-domain moved card URL!
                {
                    "card_name": "Infinia Metal Credit Card",
                    "source_url": "https://www.hdfc.bank.in/credit-cards/infinia-credit-card-metal-edition",
                },
            ]

        res = heal_broken_url(
            product,
            ValueError("source HTTP 404"),
            discover_fn=discover,
            probe_fn=lambda u: u.endswith("infinia-credit-card-metal-edition"),
        )
        self.assertTrue(res["healed"])
        self.assertEqual(res["strategy"], "same_domain_rediscovery")
        self.assertEqual(
            res["new_url"],
            "https://www.hdfc.bank.in/credit-cards/infinia-credit-card-metal-edition",
        )

    def test_same_domain_rediscovery_rejects_sibling_cards(self):
        product = {
            "issuer": "SBI Card",
            "card_name": "SimplyCLICK SBI Card",
            "source_url": "https://www.sbicard.com/en/personal/credit-cards/shopping/simplyclick-old.page",
        }
        res = heal_broken_url(
            product,
            ValueError("source HTTP 404"),
            discover_fn=lambda _issuer: [
                "https://www.sbicard.com/en/personal/credit-cards/shopping/simplysave-sbi-card.page",
                "https://www.sbicard.com/en/personal/credit-cards/travel/sbi-card-prime.page",
            ],
        )
        self.assertFalse(res["healed"])
        self.assertEqual(res["strategy"], "none")

    def test_official_document_fallback_priority_and_eligibility(self):
        product = {
            "issuer": "HSBC",
            "card_name": "Live+ Card",
            "source_url": "https://www.hsbc.bank.in/credit-cards/products/live-plus/",
            "fallback_source": {
                "source_url": "https://www.hsbc.bank.in/content/dam/hsbc/live-plus-guide.pdf",
                "source_type": "pdf",
            },
            "terms_url": "https://www.hsbc.bank.in/content/dam/hsbc/live-plus-mitc.pdf",
            "fee_schedule": "https://www.hsbc.bank.in/content/dam/hsbc/fees.pdf",
        }
        # Eligible for waf_or_robots_blocked, url_moved_404, parse_drift
        for err in (
            ValueError("source HTTP 403"),
            ValueError("source HTTP 404"),
            {"source_url": product["source_url"], "issues": ["no supported product facts"]},
        ):
            res = heal_broken_url(product, err)
            self.assertTrue(res["healed"])
            self.assertEqual(res["strategy"], "official_document_fallback")
            self.assertEqual(res["fallback_type"], "mitc_or_fee_schedule")
            self.assertEqual(
                res["new_url"],
                "https://www.hsbc.bank.in/content/dam/hsbc/live-plus-guide.pdf",
            )

        # If first fallback fails probe, tries terms_url next
        res_terms = heal_broken_url(
            product,
            ValueError("source HTTP 403"),
            probe_fn=lambda u: u.endswith("live-plus-mitc.pdf"),
        )
        self.assertTrue(res_terms["healed"])
        self.assertEqual(
            res_terms["new_url"],
            "https://www.hsbc.bank.in/content/dam/hsbc/live-plus-mitc.pdf",
        )

        # NOT eligible for transient_network (should retry, not downgrade to PDF)
        res_transient = heal_broken_url(product, TimeoutError("read timed out"))
        self.assertFalse(res_transient["healed"])
        self.assertEqual(res_transient["strategy"], "none")

    def test_migration_probe_failure_falls_through_to_rediscovery_and_fee_schedule(self):
        # Legacy domain migrated path fails probe -> rediscovers new slug on migrated .bank.in domain
        product = {
            "issuer": "HDFC Bank",
            "card_name": "Regalia Gold Credit Card",
            "source_url": "https://www.hdfcbank.com/personal/pay/cards/regalia-gold-old",
            "fee_schedule": "https://www.hdfc.bank.in/content/dam/hdfc/regalia-gold-fees.pdf",
        }

        def probe(url: str) -> bool:
            if url.endswith("regalia-gold-old"):
                raise RuntimeError("probe boom")
            return url.endswith("regalia-gold-credit-card")

        res_redisc = heal_broken_url(
            product,
            {"source_url": product["source_url"], "error": "source HTTP 404"},
            probe_fn=probe,
            discover_fn=lambda _issuer: [
                "https://www.hdfc.bank.in/credit-cards/regalia-gold-credit-card"
            ],
        )
        self.assertTrue(res_redisc["healed"])
        self.assertEqual(res_redisc["strategy"], "same_domain_rediscovery")
        self.assertEqual(
            res_redisc["new_url"],
            "https://www.hdfc.bank.in/credit-cards/regalia-gold-credit-card",
        )

        # If rediscovery also finds nothing, underlying HTTP 404 falls back to fee_schedule
        res_fb = heal_broken_url(
            product,
            {"source_url": product["source_url"], "error": "source HTTP 404"},
            probe_fn=lambda u: u.endswith("regalia-gold-fees.pdf"),
            discover_fn=lambda _issuer: [],
        )
        self.assertTrue(res_fb["healed"])
        self.assertEqual(res_fb["strategy"], "official_document_fallback")
        self.assertEqual(res_fb["fallback_type"], "mitc_or_fee_schedule")
        self.assertEqual(res_fb["new_url"], product["fee_schedule"])


class TestHealStaleLock(unittest.TestCase):
    def test_no_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = heal_stale_lock(Path(tmp) / "run.lock")
            self.assertEqual(
                res,
                {"stale": False, "removed": False, "pid": None, "reason": "no_lock"},
            )

    def test_fresh_live_pid_lock_is_never_removed(self):
        now_dt = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "run.lock"
            lock_path.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "created_at": (now_dt - timedelta(minutes=10)).isoformat(),
                        "job": "weekly_refresh",
                    }
                ),
                encoding="utf-8",
            )
            res = heal_stale_lock(lock_path, max_age_seconds=7200, now=now_dt)
            self.assertFalse(res["stale"])
            self.assertFalse(res["removed"])
            self.assertEqual(res["pid"], os.getpid())
            self.assertEqual(res["reason"], "active_lock")
            self.assertTrue(lock_path.exists())

    def test_dead_pid_lock_is_removed(self):
        now_dt = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "run.lock"
            lock_path.write_text(
                json.dumps({"pid": 999999, "created_at": now_dt.isoformat(), "job": "etl"}),
                encoding="utf-8",
            )
            res = heal_stale_lock(
                lock_path,
                pid_alive_fn=lambda _pid: False,
                now=now_dt,
            )
            self.assertTrue(res["stale"])
            self.assertTrue(res["removed"])
            self.assertEqual(res["pid"], 999999)
            self.assertEqual(res["reason"], "dead_pid")
            self.assertFalse(lock_path.exists())

    def test_expired_live_pid_lock_and_plain_pid_and_corrupt_lock(self):
        now_dt = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            # Expired JSON lock with live PID
            expired_lock = Path(tmp) / "expired.lock"
            expired_lock.write_text(
                json.dumps(
                    {
                        "pid": 4242,
                        "created_at": (now_dt - timedelta(hours=3)).isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            res_dry = heal_stale_lock(
                expired_lock,
                max_age_seconds=7200,
                pid_alive_fn=lambda _pid: True,
                now=now_dt,
                dry_run=True,
            )
            self.assertTrue(res_dry["stale"])
            self.assertFalse(res_dry["removed"])
            self.assertTrue(expired_lock.exists())

            res_exp = heal_stale_lock(
                expired_lock,
                max_age_seconds=7200,
                pid_alive_fn=lambda _pid: True,
                now=now_dt,
            )
            self.assertTrue(res_exp["stale"])
            self.assertTrue(res_exp["removed"])
            self.assertEqual(res_exp["reason"], "expired_lock")
            self.assertFalse(expired_lock.exists())

            # Plain integer PID lock with dead PID
            plain_lock = Path(tmp) / "plain.lock"
            plain_lock.write_text("12345\n", encoding="utf-8")
            res_plain = heal_stale_lock(
                plain_lock,
                pid_alive_fn=lambda _pid: False,
                now=now_dt,
            )
            self.assertTrue(res_plain["stale"])
            self.assertTrue(res_plain["removed"])
            self.assertEqual(res_plain["pid"], 12345)
            self.assertFalse(plain_lock.exists())

            # Corrupt lockfile
            corrupt_lock = Path(tmp) / "corrupt.lock"
            corrupt_lock.write_text("{not-json", encoding="utf-8")
            res_corrupt = heal_stale_lock(corrupt_lock, now=now_dt)
            self.assertTrue(res_corrupt["stale"])
            self.assertTrue(res_corrupt["removed"])
            self.assertEqual(res_corrupt["reason"], "corrupt_lock")
            self.assertFalse(corrupt_lock.exists())


class TestCheckNonRegression(unittest.TestCase):
    def test_passes_healthy_retention(self):
        prev = [{"card_id": f"c{i}", "issuer": f"Bank {i % 5}"} for i in range(100)]
        curr = prev[:80]
        res = check_non_regression(prev, curr)
        self.assertTrue(res["passed"])
        self.assertAlmostEqual(res["retention_ratio"], 0.80, places=4)
        self.assertEqual(res["reasons"], [])
        self.assertEqual(res["warnings"], [])

    def test_rejects_catastrophic_drop_and_empty_catalog(self):
        prev = [{"card_id": f"c{i}", "issuer": "HDFC Bank"} for i in range(100)]
        curr = prev[:50]
        res = check_non_regression(prev, curr, min_retention_ratio=0.70)
        self.assertFalse(res["passed"])
        self.assertEqual(res["retention_ratio"], 0.5)
        self.assertTrue(res["reasons"])

        res_empty = check_non_regression([], [], min_absolute_cards=1)
        self.assertFalse(res_empty["passed"])
        self.assertTrue(res_empty["reasons"])

    def test_flags_warning_on_issuer_collapse(self):
        # 6 issuers originally, dropped to 2 issuers (>50% issuer drop), even though total card count >= 70%
        prev = [
            *[{"card_id": f"a{i}", "issuer": "HDFC Bank"} for i in range(5)],
            *[{"card_id": f"b{i}", "issuer": "ICICI Bank"} for i in range(5)],
            {"card_id": "c1", "issuer": "Axis Bank"},
            {"card_id": "d1", "issuer": "SBI Card"},
            {"card_id": "e1", "issuer": "Kotak Mahindra Bank"},
            {"card_id": "f1", "issuer": "HSBC"},
        ]
        curr = [
            *[{"card_id": f"a{i}", "issuer": "HDFC Bank"} for i in range(6)],
            *[{"card_id": f"b{i}", "issuer": "ICICI Bank"} for i in range(6)],
        ]
        res = check_non_regression(prev, curr)
        self.assertTrue(res["passed"])
        self.assertEqual(res["previous_issuer_count"], 6)
        self.assertEqual(res["new_issuer_count"], 2)
        self.assertEqual(len(res["missing_issuers"]), 4)
        self.assertTrue(res["warnings"])


class TestAtomicWriteJson(unittest.TestCase):
    def test_atomic_write_utf8_and_no_leftover_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "cards.json"
            payload = {"fee": "₹12,500", "cards": [1, 2, 3]}
            atomic_write_json(target, payload)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), payload)
            # No temp files left behind
            self.assertEqual([p.name for p in target.parent.iterdir()], ["cards.json"])

            # Failed serialization (NaN) preserves existing file intact
            with self.assertRaises(ValueError):
                atomic_write_json(target, {"bad": float("nan")})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), payload)
            self.assertEqual([p.name for p in target.parent.iterdir()], ["cards.json"])


class TestAutoHealerArtifactsAndFreshness(unittest.TestCase):
    def test_regenerates_all_missing_and_corrupt_derived_artifacts(self):
        now_dt = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        cards = _make_sample_cards(now_dt)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            docs_dir = root / "docs" / "data"
            backup_dir = root / "artifacts" / "backups"
            state_path = root / "artifacts" / "auto_heal_state.json"

            atomic_write_json(data_dir / "cards.json", cards)
            docs_dir.mkdir(parents=True, exist_ok=True)
            # Corrupt some derived artifacts and omit others
            (docs_dir / "cards.json").write_text("{corrupt", encoding="utf-8")
            (docs_dir / "insights.json").write_text("not json", encoding="utf-8")
            (docs_dir / "transfers.json").write_text("{}", encoding="utf-8")
            # quality.json and changelog.json missing completely

            healer = AutoHealer(repo_root=root, state_path=state_path)

            # Dry run detects all 5 issues without mutating disk or writing state
            dry_report = healer.run_health_check(
                data_dir=data_dir,
                docs_data_dir=docs_dir,
                backup_dir=backup_dir,
                dry_run=True,
                now=now_dt,
            )
            self.assertEqual(dry_report["status"], "degraded")
            self.assertEqual(len(dry_report["artifacts"]["planned_repairs"]), 5)
            self.assertEqual(dry_report["artifacts"]["repairs_applied"], [])
            self.assertFalse(state_path.exists())
            self.assertFalse((docs_dir / "quality.json").exists())

            # Active repair fixes every artifact and persists state + backup
            heal_report = healer.run_health_check(
                data_dir=data_dir,
                docs_data_dir=docs_dir,
                backup_dir=backup_dir,
                repair=True,
                dry_run=False,
                now=now_dt,
            )
            self.assertEqual(heal_report["status"], "healed")
            self.assertEqual(len(heal_report["artifacts"]["repairs_applied"]), 5)
            self.assertEqual(heal_report["artifacts"]["unresolved_issues"], [])
            self.assertTrue((backup_dir / "cards.json").exists())
            self.assertTrue(state_path.exists())

            # Validate regenerated JSON schemas
            self.assertEqual(json.loads((docs_dir / "cards.json").read_text(encoding="utf-8")), cards)
            quality = json.loads((docs_dir / "quality.json").read_text(encoding="utf-8"))
            self.assertEqual(quality["record_count"], 4)
            self.assertEqual(quality["issuer_counts"]["HDFC Bank"], 1)

            changelog = json.loads((docs_dir / "changelog.json").read_text(encoding="utf-8"))
            self.assertEqual(changelog["total_cards"], 4)
            self.assertEqual(changelog["events"], [])

            insights = json.loads((docs_dir / "insights.json").read_text(encoding="utf-8"))
            self.assertEqual(insights["total_cards"], 4)
            self.assertEqual(len(insights["articles"]), 6)

            transfers = json.loads((docs_dir / "transfers.json").read_text(encoding="utf-8"))
            self.assertEqual(transfers["total_cards"], 4)
            self.assertTrue(
                any(
                    p["partner_id"] == "singapore_airlines_krisflyer"
                    for p in transfers["partner_summary"]
                )
            )

            # Follow-up health check is completely healthy
            clean_report = healer.run_health_check(
                data_dir=data_dir,
                docs_data_dir=docs_dir,
                backup_dir=backup_dir,
                repair=True,
                now=now_dt,
            )
            self.assertEqual(clean_report["status"], "healthy")

    def test_restores_corrupt_data_cards_from_docs_or_backup(self):
        now_dt = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        cards = _make_sample_cards(now_dt)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            docs_dir = root / "docs" / "data"
            backup_dir = root / "artifacts" / "backups"
            healer = AutoHealer(repo_root=root)

            # Case 1: data/cards.json corrupt, docs/data/cards.json valid
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "cards.json").write_text("{corrupt", encoding="utf-8")
            atomic_write_json(docs_dir / "cards.json", cards)

            res1 = healer.heal_artifacts(
                data_dir=data_dir, docs_data_dir=docs_dir, backup_dir=backup_dir
            )
            self.assertEqual(res1["artifacts"]["data/cards.json"], "repaired")
            self.assertEqual(json.loads((data_dir / "cards.json").read_text(encoding="utf-8")), cards)

            # Case 2: BOTH data/cards.json and docs/data/cards.json corrupt, backup valid
            (data_dir / "cards.json").write_text("bad", encoding="utf-8")
            (docs_dir / "cards.json").unlink()

            res2 = healer.heal_artifacts(
                data_dir=data_dir, docs_data_dir=docs_dir, backup_dir=backup_dir
            )
            self.assertEqual(res2["artifacts"]["data/cards.json"], "repaired")
            self.assertEqual(res2["artifacts"]["docs/data/cards.json"], "repaired")
            self.assertEqual(json.loads((data_dir / "cards.json").read_text(encoding="utf-8")), cards)
            self.assertEqual(json.loads((docs_dir / "cards.json").read_text(encoding="utf-8")), cards)

    def test_non_regression_blocks_catastrophic_overwrite_of_docs_and_backup(self):
        now_dt = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        cards = _make_sample_cards(now_dt)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            docs_dir = root / "docs" / "data"
            backup_dir = root / "artifacts" / "backups"
            healer = AutoHealer(repo_root=root)

            # Seed healthy docs + backup with 4 cards, then simulate catastrophic drop to 1 card in data/
            atomic_write_json(docs_dir / "cards.json", cards)
            atomic_write_json(backup_dir / "cards.json", cards)
            atomic_write_json(data_dir / "cards.json", cards[:1])

            report = healer.run_health_check(
                data_dir=data_dir,
                docs_data_dir=docs_dir,
                backup_dir=backup_dir,
                repair=True,
                now=now_dt,
            )
            self.assertEqual(report["status"], "degraded")
            self.assertEqual(report["artifacts"]["artifacts"]["docs/data/cards.json"], "unresolvable")
            # Healthy docs and backup MUST NOT be overwritten by the dropped dataset
            self.assertEqual(len(json.loads((docs_dir / "cards.json").read_text(encoding="utf-8"))), 4)
            self.assertEqual(len(json.loads((backup_dir / "cards.json").read_text(encoding="utf-8"))), 4)

    def test_unresolvable_when_no_valid_cards_source_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            healer = AutoHealer(repo_root=root)
            report = healer.run_health_check(repair=True)
            self.assertEqual(report["status"], "degraded")
            self.assertEqual(report["artifacts"]["cards_count"], 0)
            self.assertTrue(report["artifacts"]["unresolved_issues"])

    def test_freshness_sla_and_circuit_breaker_degradation(self):
        now_dt = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        fresh_ts = (now_dt - timedelta(days=2)).isoformat()
        stale_ts = (now_dt - timedelta(days=20)).isoformat()
        cards = [
            {"card_id": "1", "issuer": "HDFC Bank", "card_name": "A", "last_fetched_at": fresh_ts},
            {"card_id": "2", "issuer": "Axis Bank", "card_name": "B", "extracted_at": stale_ts},
            {"card_id": "3", "issuer": "SBI Card", "card_name": "C"},
        ]

        healer = AutoHealer()
        freshness = healer.check_freshness(cards, stale_days=14, now=now_dt)
        self.assertEqual(freshness["total_cards"], 3)
        self.assertEqual(freshness["fresh_cards"], 1)
        self.assertEqual(freshness["stale_cards"], 1)
        self.assertEqual(freshness["unknown_timestamp_cards"], 1)
        self.assertEqual(freshness["stale_days_threshold"], 14)
        self.assertEqual(freshness["oldest_fetch_at"], stale_ts)
        self.assertEqual(freshness["newest_fetch_at"], fresh_ts)
        self.assertEqual(freshness["stale_issuers"], ["Axis Bank"])

        # Open circuit breaker degrades health even when all artifacts are valid and fresh
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "artifacts" / "auto_heal_state.json"
            fresh_cards = _make_sample_cards(now_dt)
            atomic_write_json(root / "data" / "cards.json", fresh_cards)

            cb = IssuerCircuitBreaker(failure_threshold=1, cooldown_seconds=1800)
            cb.record_failure("HDFC Bank", reason="503", now=now_dt)

            h1 = AutoHealer(repo_root=root, state_path=state_path, circuit_breaker=cb)
            rep = h1.run_health_check(repair=True, now=now_dt)
            self.assertEqual(rep["status"], "degraded")
            self.assertEqual(rep["circuit_breaker"]["open_issuers"], ["HDFC Bank"])

            # Reloaded AutoHealer preserves persisted open circuit breaker state
            h2 = AutoHealer(repo_root=root, state_path=state_path)
            self.assertEqual(
                h2.circuit_breaker.get_status("HDFC Bank", now=now_dt)["state"],
                "open",
            )

    def test_out_of_sync_docs_cards_synced_and_stale_cards_trigger_degraded(self):
        now_dt = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        fresh_cards = _make_sample_cards(now_dt)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            docs_dir = root / "docs" / "data"
            backup_dir = root / "artifacts" / "backups"

            # docs/data/cards.json has 3 cards while data/cards.json has 4 cards (passes non-regression)
            atomic_write_json(data_dir / "cards.json", fresh_cards)
            atomic_write_json(docs_dir / "cards.json", fresh_cards[:3])

            healer = AutoHealer(repo_root=root)
            rep = healer.run_health_check(
                data_dir=data_dir,
                docs_data_dir=docs_dir,
                backup_dir=backup_dir,
                repair=True,
                now=now_dt,
            )
            self.assertEqual(rep["status"], "healed")
            self.assertEqual(rep["artifacts"]["artifacts"]["docs/data/cards.json"], "repaired")
            self.assertEqual(len(json.loads((docs_dir / "cards.json").read_text(encoding="utf-8"))), 4)

            # Checking 30 days later triggers freshness SLA degradation
            stale_report = healer.run_health_check(
                data_dir=data_dir,
                docs_data_dir=docs_dir,
                backup_dir=backup_dir,
                stale_days=14,
                repair=True,
                now=now_dt + timedelta(days=30),
            )
            self.assertEqual(stale_report["status"], "degraded")
            self.assertEqual(stale_report["freshness"]["stale_cards"], 4)
            self.assertEqual(len(stale_report["freshness"]["stale_issuers"]), 4)


class TestCLIAndRealRepoSmoke(unittest.TestCase):
    def test_real_repo_check_smoke(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = main(["--check", "--json", "--repo-root", str(REPO_ROOT)])

        self.assertEqual(exit_code, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["status"], "healthy")
        self.assertTrue(report["dry_run"])
        self.assertGreaterEqual(report["artifacts"]["cards_count"], 100)
        self.assertEqual(report["artifacts"]["unresolved_issues"], [])
        self.assertEqual(report["artifacts"]["planned_repairs"], [])
        for name in (
            "data/cards.json",
            "docs/data/cards.json",
            "docs/data/quality.json",
            "docs/data/changelog.json",
            "docs/data/insights.json",
            "docs/data/transfers.json",
        ):
            self.assertEqual(report["artifacts"]["artifacts"][name], "ok")

    def test_cli_check_repair_lock_and_human_output_in_temp_dir(self):
        now_dt = datetime.now(timezone.utc)
        cards = _make_sample_cards(now_dt)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            docs_dir = root / "docs" / "data"
            lock_path = root / "run.lock"
            atomic_write_json(data_dir / "cards.json", cards)
            # Create corrupt stale lockfile
            lock_path.write_text("CORRUPT_LOCK", encoding="utf-8")

            # 1. --check detects issues and exits 1 without modifying files
            out_check = io.StringIO()
            with contextlib.redirect_stdout(out_check):
                rc_check = main(
                    [
                        "--check",
                        "--json",
                        "--repo-root",
                        str(root),
                        "--lock-path",
                        str(lock_path),
                        "--stale-days",
                        "7",
                    ]
                )
            self.assertEqual(rc_check, 1)
            check_data = json.loads(out_check.getvalue())
            self.assertEqual(check_data["status"], "degraded")
            self.assertTrue(check_data["lock"]["stale"])
            self.assertFalse(check_data["lock"]["removed"])
            self.assertTrue(lock_path.exists())

            # 2. --repair heals lock + all derived artifacts and exits 0
            out_repair = io.StringIO()
            with contextlib.redirect_stdout(out_repair):
                rc_repair = main(
                    [
                        "--repair",
                        "--json",
                        "--repo-root",
                        str(root),
                        "--lock-path",
                        str(lock_path),
                        "--stale-days",
                        "7",
                    ]
                )
            self.assertEqual(rc_repair, 0)
            repair_data = json.loads(out_repair.getvalue())
            self.assertEqual(repair_data["status"], "healed")
            self.assertTrue(repair_data["lock"]["removed"])
            self.assertFalse(lock_path.exists())
            self.assertTrue((docs_dir / "transfers.json").exists())

            # 3. Subsequent --check human-readable output exits 0 and reports HEALTHY
            out_human = io.StringIO()
            with contextlib.redirect_stdout(out_human):
                rc_human = main(["--check", "--repo-root", str(root)])
            self.assertEqual(rc_human, 0)
            self.assertIn("Auto-Heal Status: HEALTHY", out_human.getvalue())


if __name__ == "__main__":
    unittest.main()
