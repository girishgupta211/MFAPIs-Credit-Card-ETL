"""End-to-end integration tests wiring AutoHealer, ETLScheduler, and the operational REST API."""
import json
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from api.server import create_app, handle_request, make_server
from pipeline.auto_heal import AutoHealer, IssuerCircuitBreaker, heal_broken_url
from pipeline.scheduler import ETLScheduler

REPO_ROOT = Path(__file__).resolve().parents[1]


def _sample_cards(count=6):
    now = datetime.now(timezone.utc).isoformat()
    cards = []
    issuers = ["HDFC Bank", "SBI Card", "Axis Bank", "ICICI Bank"]
    for idx in range(count):
        issuer = issuers[idx % len(issuers)]
        cards.append(
            {
                "card_id": f"e2e-card-{idx + 1}",
                "issuer": issuer,
                "card_name": f"{issuer} Reward Card {idx + 1}",
                "official_url": f"https://www.hdfc.bank.in/cards/card-{idx + 1}",
                "source_url": f"https://www.hdfc.bank.in/cards/card-{idx + 1}",
                "extracted_at": now,
                "last_fetched_at": now,
                "last_verified_at": now,
                "data_status": "partial",
                "completeness": 0.72,
                "pending_review": False,
                "version": 1,
                "joining_fee": 0.0 if idx % 2 == 0 else 1000.0,
                "annual_fee": 0.0 if idx % 2 == 0 else 1000.0,
                "forex_markup_pct": 0.0 if idx == 0 else 3.5,
                "upi_enabled": idx % 2 == 0,
                "card_network": ["RuPay"] if idx % 2 == 0 else ["Visa"],
                "card_category": ["Cashback", "Travel"],
                "domestic_lounge_visits": 8 if idx < 3 else None,
                "international_lounge_visits": 2 if idx == 0 else None,
                "lounge_spend_requirement": None,
                "benefits": [
                    {
                        "benefit_type": "lounge",
                        "benefit_description": "Complimentary Priority Pass and 8 domestic lounge visits per year",
                    }
                ]
                if idx < 3
                else [],
                "rewards": [
                    {
                        "reward_type": "cashback",
                        "reward_rate": 5.0,
                        "reward_unit": "percent",
                        "spend_category": "online shopping",
                        "evidence": "5% cashback on online shopping",
                    }
                ],
                "reward_notes": ["Transfer reward points to Singapore Airlines KrisFlyer at 2:1 ratio"] if idx == 0 else [],
                "evidence": {},
            }
        )
    return cards


class TestETLSchedulerAutoHealAPIE2E(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "config").mkdir(parents=True)
        (self.root / "data").mkdir(parents=True)
        (self.root / "docs" / "data").mkdir(parents=True)
        (self.root / "artifacts").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "config" / "schedule.json", self.root / "config" / "schedule.json")
        self.cards = _sample_cards(6)
        (self.root / "data" / "cards.json").write_text(json.dumps(self.cards, indent=2), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_api_etl_status_and_admin_auto_heal_repairs_corrupt_artifacts(self):
        # Corrupt transfers.json and omit insights.json, changelog.json, quality.json, docs/data/cards.json
        (self.root / "docs" / "data" / "transfers.json").write_text("{broken json!!!", encoding="utf-8")

        secret_token = "super-secret-admin-token-999"
        app = create_app(
            cards_path=self.root / "data" / "cards.json",
            changelog_path=self.root / "docs" / "data" / "changelog.json",
            transfers_path=self.root / "docs" / "data" / "transfers.json",
            admin_token=secret_token,
            repo_root=self.root,
            scheduler_state_path=self.root / "artifacts" / "scheduler_state.json",
            auto_heal_state_path=self.root / "artifacts" / "auto_heal_state.json",
            data_dir=self.root / "data",
            docs_data_dir=self.root / "docs" / "data",
        )

        # 1. Read-only GET /api/v1/etl/status detects degraded artifacts and never leaks admin token
        status, _, body = handle_request(app, "GET", "/api/v1/etl/status")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["health"]["status"], "degraded")
        self.assertGreaterEqual(len(body["scheduler"]["jobs"]), 4)
        self.assertNotIn(secret_token, json.dumps(body))

        # 2. Unauthorized POST /api/v1/admin/auto-heal returns 401
        status, headers, err = handle_request(app, "POST", "/api/v1/admin/auto-heal", body=b"{}")
        self.assertEqual(status, 401)
        self.assertIn("WWW-Authenticate", headers)
        self.assertIn("error", err)

        # 3. Invalid JSON body returns 400
        auth_headers = {"Authorization": f"Bearer {secret_token}"}
        status, _, err = handle_request(
            app, "POST", "/api/v1/admin/auto-heal", headers=auth_headers, body=b"{not-json"
        )
        self.assertEqual(status, 400)
        self.assertIn("error", err)

        # 4. Authorized dry_run=true reports needed repairs without mutating disk
        status, _, dry_body = handle_request(
            app,
            "POST",
            "/api/v1/admin/auto-heal",
            headers=auth_headers,
            body=json.dumps({"dry_run": True, "stale_days": 14}).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertTrue(dry_body["dry_run"])
        self.assertFalse(dry_body["refreshed"])
        self.assertFalse((self.root / "docs" / "data" / "insights.json").exists())

        # 5. Authorized dry_run=false repairs all missing/corrupt artifacts & refreshes cache
        status, _, heal_body = handle_request(
            app,
            "POST",
            "/api/v1/admin/auto-heal",
            headers=auth_headers,
            body=json.dumps({"dry_run": False, "stale_days": 14}).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertEqual(heal_body["status"], "healed")
        self.assertTrue(heal_body["refreshed"])

        for fname in ("cards.json", "quality.json", "changelog.json", "insights.json", "transfers.json"):
            fpath = self.root / "docs" / "data" / fname
            self.assertTrue(fpath.exists(), f"{fname} should be auto-healed")
            parsed = json.loads(fpath.read_text(encoding="utf-8"))
            self.assertTrue(parsed, f"{fname} should contain valid non-empty JSON")

        # 6. Subsequent GET /api/v1/etl/status is now healthy
        status, _, post_body = handle_request(app, "GET", "/api/v1/etl/status")
        self.assertEqual(status, 200)
        self.assertEqual(post_body["health"]["status"], "healthy")

    def test_scheduler_stale_lock_retry_cascade_and_live_http_observability(self):
        # Plant a dead-PID stale lockfile and missing docs/data files
        lock_path = self.root / "artifacts" / "scheduler.lock"
        lock_path.write_text(
            json.dumps({"pid": 999999, "created_at": "2020-01-01T00:00:00+00:00", "job": "crashed"}),
            encoding="utf-8",
        )

        attempts = {"etl": 0, "derived": 0}

        def flaky_etl(dry_run=False, **kwargs):
            attempts["etl"] += 1
            if attempts["etl"] == 1:
                raise TimeoutError("HTTP 503 transient bank gateway timeout")
            return {"status": "ok", "records": len(self.cards)}

        def derived_handler(dry_run=False, **kwargs):
            attempts["derived"] += 1
            report = healer.heal_artifacts(
                data_dir=self.root / "data",
                docs_data_dir=self.root / "docs" / "data",
                backup_dir=self.root / "artifacts" / "backups",
                dry_run=dry_run,
            )
            return {"status": report["status"], "actions": report["actions_taken"]}

        healer = AutoHealer(
            repo_root=self.root,
            state_path=self.root / "artifacts" / "auto_heal_state.json",
            circuit_breaker=IssuerCircuitBreaker(failure_threshold=2, cooldown_seconds=60),
        )
        scheduler = ETLScheduler(
            repo_root=self.root,
            config_path=self.root / "config" / "schedule.json",
            state_path=self.root / "artifacts" / "scheduler_state.json",
            lock_path=lock_path,
            healer=healer,
            job_handlers={
                "live_catalog_etl": flaky_etl,
                "derived_artifacts": derived_handler,
            },
            sleep_fn=lambda _: None,
        )

        # Execute live_catalog_etl -> should heal dead lock, retry transient timeout, succeed, and cascade derived_artifacts
        outcome = scheduler.run_job("live_catalog_etl", dry_run=False, acquire_lock=True)
        self.assertEqual(outcome["status"], "ok")
        self.assertEqual(attempts["etl"], 2)
        self.assertEqual(attempts["derived"], 1)
        self.assertFalse(lock_path.exists())
        self.assertTrue((self.root / "docs" / "data" / "transfers.json").exists())

        # Verify over real live ThreadingHTTPServer
        server = make_server(
            host="127.0.0.1",
            port=0,
            cards_path=self.root / "data" / "cards.json",
            changelog_path=self.root / "docs" / "data" / "changelog.json",
            transfers_path=self.root / "docs" / "data" / "transfers.json",
            admin_token="live-e2e-token",
            repo_root=self.root,
            scheduler_state_path=self.root / "artifacts" / "scheduler_state.json",
            auto_heal_state_path=self.root / "artifacts" / "auto_heal_state.json",
            data_dir=self.root / "data",
            docs_data_dir=self.root / "docs" / "data",
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/api/v1/etl/status", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["health"]["status"], "healthy")
                self.assertGreaterEqual(len(data["scheduler"]["recent_runs"]), 2)

            # Verify POST /api/v1/admin/auto-heal rejects missing token over HTTP
            req = Request(
                f"http://127.0.0.1:{port}/api/v1/admin/auto-heal",
                data=b'{"dry_run": true}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
        finally:
            server.shutdown()
            server.server_close()

    def test_rbi_domain_migration_and_official_pdf_fallback_chain(self):
        # Verify legacy .com bank URL heals to .bank.in when probe confirms
        legacy_product = {
            "issuer": "HDFC Bank",
            "card_name": "Infinia Credit Card",
            "source_url": "https://www.hdfcbank.com/personal/pay/cards/credit-cards/infinia-credit-card",
            "terms_url": "https://www.hdfc.bank.in/content/dam/mitc-infinia.pdf",
        }
        migrated = heal_broken_url(
            legacy_product,
            "HTTP 404 on https://www.hdfcbank.com/personal/pay/cards/credit-cards/infinia-credit-card",
            probe_fn=lambda url: "hdfc.bank.in" in url,
        )
        self.assertTrue(migrated["healed"])
        self.assertEqual(migrated["strategy"], "rbi_domain_migration")
        self.assertIn("www.hdfc.bank.in", migrated["new_url"])

        # Verify WAF-blocked card falls back cleanly to official MITC PDF
        blocked_product = {
            "issuer": "Standard Chartered",
            "card_name": "Ultimate Credit Card",
            "source_url": "https://www.sc.bank.in/credit-cards/ultimate/",
            "terms_url": "https://www.sc.bank.in/content/dam/ultimate-mitc.pdf",
        }
        fallback = heal_broken_url(
            blocked_product,
            "disallowed by robots.txt",
            probe_fn=lambda url: url.endswith(".pdf"),
        )
        self.assertTrue(fallback["healed"])
        self.assertEqual(fallback["strategy"], "official_document_fallback")
        self.assertTrue(fallback["new_url"].endswith(".pdf"))


if __name__ == "__main__":
    unittest.main()
