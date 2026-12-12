import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from pipeline import alerts

ROOT = Path(__file__).resolve().parents[1]


def _sample_events():
    return [
        {
            "card_id": "card-hdfc-millennia",
            "issuer": "HDFC Bank",
            "card_name": "Millennia Credit Card",
            "source_url": "https://www.hdfcbank.com/millennia",
            "detected_at": "2026-12-12T00:00:00+00:00",
            "status": "updated",
            "impact": "devaluation",
            "field": "annual_fee",
            "old_value": 1000.0,
            "new_value": 2000.0,
            "evidence": ["Annual Fee: Rs. 2,000 + taxes"],
        },
        {
            "card_id": "card-hdfc-millennia",
            "issuer": "HDFC Bank",
            "card_name": "Millennia Credit Card",
            "source_url": "https://www.hdfcbank.com/millennia",
            "detected_at": "2026-12-12T00:00:00+00:00",
            "status": "updated",
            "impact": "devaluation",
            "field": "domestic_lounge_visits",
            "old_value": 8,
            "new_value": 4,
            "evidence": ["4 complimentary domestic lounge visits per year"],
        },
        {
            "card_id": "card-axis-atlas",
            "issuer": "Axis Bank",
            "card_name": "Atlas Credit Card",
            "source_url": "https://www.axisbank.com/atlas",
            "detected_at": "2026-12-12T00:00:00+00:00",
            "status": "updated",
            "impact": "improvement",
            "field": "forex_markup_pct",
            "old_value": 3.5,
            "new_value": 2.0,
            "evidence": ["Foreign currency markup: 2%"],
        },
        {
            "card_id": "card-sbi-simplyclick",
            "issuer": "SBI Card",
            "card_name": "SimplyCLICK Credit Card",
            "source_url": "https://www.sbicard.com/simplyclick",
            "detected_at": "2026-12-12T00:00:00+00:00",
            "status": "updated",
            "impact": "change",
            "field": "upi_enabled",
            "old_value": False,
            "new_value": True,
            "evidence": ["RuPay UPI enabled"],
        },
    ]


def _parse_yaml_file(path):
    """Parse a YAML file using PyYAML (in-process or via system python3), else return None."""
    try:
        import yaml  # type: ignore

        return yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except ImportError:
        pass

    candidates = []
    which_py3 = shutil.which("python3")
    if which_py3:
        candidates.append(which_py3)
    if Path("/usr/bin/python3").exists() and "/usr/bin/python3" not in candidates:
        candidates.append("/usr/bin/python3")

    script = (
        "import json, pathlib, sys, yaml; "
        "data = yaml.safe_load(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')); "
        "print(json.dumps(data, default=str))"
    )
    for py_bin in candidates:
        proc = subprocess.run(
            [py_bin, "-c", script, str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout)
    return None


class _FakeHTTPResponse:
    def __init__(self, status=200, body='{"ok": true}'):
        self.status = status
        self._body = body.encode("utf-8")

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeSMTP:
    def __init__(self, host, port, timeout=15, *, supports_starttls=True):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.supports_starttls = supports_starttls
        self.ehlo_count = 0
        self.starttls_called = False
        self.login_args = None
        self.sent_messages = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    def ehlo(self):
        self.ehlo_count += 1

    def has_extn(self, name):
        return name.lower() == "starttls" and self.supports_starttls

    def starttls(self):
        self.starttls_called = True

    def login(self, user, password):
        self.login_args = (user, password)

    def send_message(self, msg):
        self.sent_messages.append(msg)


class TestFilteringAndFormatting(unittest.TestCase):
    def test_load_changelog_dict_and_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            dict_path = Path(tmp) / "changelog.json"
            dict_path.write_text(
                json.dumps(
                    {
                        "generated_at": "2026-12-12T00:00:00+00:00",
                        "total_cards": 315,
                        "events": _sample_events(),
                    }
                ),
                encoding="utf-8",
            )
            loaded = alerts.load_changelog(dict_path)
            self.assertEqual(loaded["total_cards"], 315)
            self.assertEqual(len(loaded["events"]), 4)

            list_path = Path(tmp) / "list.json"
            list_path.write_text(json.dumps(_sample_events()[:1]), encoding="utf-8")
            loaded_list = alerts.load_changelog(list_path)
            self.assertEqual(len(loaded_list["events"]), 1)

    def test_filter_events_default_only_devaluations(self):
        events = _sample_events()
        filtered = alerts.filter_events(events)
        self.assertEqual(len(filtered), 2)
        self.assertTrue(all(e["impact"] == "devaluation" for e in filtered))

    def test_filter_events_all_changes(self):
        events = _sample_events()
        filtered = alerts.filter_events(events, only_devaluations=False)
        self.assertEqual(len(filtered), 4)
        self.assertEqual([e["field"] for e in filtered], [e["field"] for e in events])

    def test_filter_events_empty_and_none(self):
        self.assertEqual(alerts.filter_events([]), [])
        self.assertEqual(alerts.filter_events(None), [])

    def test_format_alert_message_groups_by_card(self):
        devals = alerts.filter_events(_sample_events(), only_devaluations=True)
        devals.append(
            {
                "card_id": "card-icici-sapphiro",
                "issuer": "ICICI Bank",
                "card_name": "Sapphiro Credit Card",
                "source_url": "https://www.icicibank.com/sapphiro",
                "impact": "devaluation",
                "field": "joining_fee",
                "old_value": None,
                "new_value": 6500.0,
            }
        )

        msg = alerts.format_alert_message(devals)
        lines = msg.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("3 devaluations across 2 cards", lines[0])
        self.assertEqual(
            lines[1],
            "- HDFC Bank — Millennia Credit Card: annual_fee 1000 -> 2000; "
            "domestic_lounge_visits 8 -> 4 [https://www.hdfcbank.com/millennia]",
        )
        # Never guesses 0 for None / unknown values
        self.assertEqual(
            lines[2],
            "- ICICI Bank — Sapphiro Credit Card: joining_fee not disclosed -> 6500 "
            "[https://www.icicibank.com/sapphiro]",
        )

    def test_format_alert_message_mixed_impacts(self):
        msg = alerts.format_alert_message(_sample_events())
        self.assertIn("4 changes (2 devaluations) across 3 cards", msg)
        self.assertIn("forex_markup_pct 3.5 -> 2 (improvement)", msg)
        self.assertIn("upi_enabled No -> Yes (change)", msg)
        self.assertIn("[https://www.axisbank.com/atlas]", msg)

    def test_format_alert_message_empty(self):
        self.assertEqual(alerts.format_alert_message([]), "")
        self.assertEqual(alerts.format_alert_message(None), "")


class TestAlertDelivery(unittest.TestCase):
    def test_stubbed_telegram_http_post(self):
        captured = []

        def fake_urlopen(req, timeout=15):
            captured.append(
                {
                    "url": req.full_url,
                    "method": req.get_method(),
                    "content_type": req.get_header("Content-type"),
                    "body": json.loads(req.data.decode("utf-8")),
                    "timeout": timeout,
                }
            )
            return _FakeHTTPResponse(200, '{"ok": true}')

        devals = alerts.filter_events(_sample_events(), only_devaluations=True)
        env = {
            "TELEGRAM_BOT_TOKEN": "12345:SECRET_TOKEN",
            "TELEGRAM_CHAT_ID": "-100999888",
        }
        with mock.patch("pipeline.alerts.urllib.request.urlopen", side_effect=fake_urlopen):
            result = alerts.dispatch_alerts(devals, env=env)

        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["sent"], ["telegram"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["url"], "https://api.telegram.org/bot12345:SECRET_TOKEN/sendMessage")
        self.assertEqual(captured[0]["method"], "POST")
        self.assertEqual(captured[0]["body"]["chat_id"], "-100999888")
        self.assertTrue(captured[0]["body"]["disable_web_page_preview"])
        self.assertIn("HDFC Bank — Millennia Credit Card", captured[0]["body"]["text"])

    def test_stubbed_webhook_real_local_http_server(self):
        received = []

        class StubWebhookHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                received.append(
                    {
                        "path": self.path,
                        "content_type": self.headers.get("Content-Type"),
                        "payload": json.loads(raw),
                    }
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), StubWebhookHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            devals = alerts.filter_events(_sample_events(), only_devaluations=True)
            env = {"ALERT_WEBHOOK_URL": f"http://127.0.0.1:{port}/hooks/alerts"}
            result = alerts.dispatch_alerts(devals, env=env)
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["sent"], ["webhook"])
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["path"], "/hooks/alerts")
        self.assertIn("application/json", received[0]["content_type"])
        payload = received[0]["payload"]
        self.assertEqual(payload["event_count"], 2)
        self.assertEqual(len(payload["events"]), 2)
        self.assertIn("annual_fee 1000 -> 2000", payload["text"])
        self.assertEqual(payload["content"], payload["text"])

    def test_discord_webhook_chunks_long_payload(self):
        calls = []

        def fake_post(url, payload, timeout=15):
            calls.append((url, payload))
            return 204, ""

        long_msg = "\n".join(f"- Issuer {i} — Card {i}: annual_fee 1000 -> 2000" for i in range(80))
        alerts.send_webhook(
            "https://discord.com/api/webhooks/123/abc",
            long_msg,
            post_fn=fake_post,
        )
        self.assertGreater(len(calls), 1)
        for _url, payload in calls:
            self.assertEqual(set(payload.keys()), {"content"})
            self.assertLessEqual(len(payload["content"]), 2000)

    def test_telegram_chunks_long_payload(self):
        calls = []

        def fake_post(url, payload, timeout=15):
            calls.append((url, payload))
            return 200, '{"ok": true}'

        long_msg = "\n".join(f"- Issuer {i} — Card {i}: annual_fee 1000 -> 2000" for i in range(150))
        alerts.send_telegram("tok", "chat1", long_msg, post_fn=fake_post)
        self.assertGreater(len(calls), 1)
        for _url, payload in calls:
            self.assertLessEqual(len(payload["text"]), 4096)

    def test_smtp_email_delivery_starttls_and_default_port(self):
        created = []

        def smtp_factory(host, port, timeout=15):
            client = _FakeSMTP(host, port, timeout=timeout, supports_starttls=True)
            created.append(client)
            return client

        devals = alerts.filter_events(_sample_events(), only_devaluations=True)
        env = {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "",  # Empty like unset GitHub secret -> defaults to 587
            "SMTP_USER": "alerts@example.com",
            "SMTP_PASS": "app-password",
            "ALERT_EMAIL_TO": "a@example.com, b@example.com",
            "ALERT_EMAIL_FROM": "noreply@example.com",
        }
        result = alerts.dispatch_alerts(devals, env=env, smtp_factory=smtp_factory)
        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["sent"], ["email"])
        self.assertEqual(len(created), 1)
        client = created[0]
        self.assertEqual(client.host, "smtp.example.com")
        self.assertEqual(client.port, 587)
        self.assertTrue(client.starttls_called)
        self.assertEqual(client.login_args, ("alerts@example.com", "app-password"))
        self.assertEqual(len(client.sent_messages), 1)
        sent_msg = client.sent_messages[0]
        self.assertEqual(sent_msg["From"], "noreply@example.com")
        self.assertEqual(sent_msg["To"], "a@example.com, b@example.com")
        self.assertIn("HDFC Bank — Millennia Credit Card", sent_msg.get_content())

    def test_smtp_email_delivery_ssl_port_465(self):
        created = []

        def fake_ssl(host, port, timeout=15):
            client = _FakeSMTP(host, port, timeout=timeout, supports_starttls=False)
            created.append(client)
            return client

        devals = alerts.filter_events(_sample_events(), only_devaluations=True)
        env = {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "465",
            "ALERT_EMAIL_TO": "alerts@example.com",
        }
        with mock.patch("pipeline.alerts.smtplib.SMTP_SSL", side_effect=fake_ssl):
            result = alerts.dispatch_alerts(devals, env=env)

        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["sent"], ["email"])
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].port, 465)
        self.assertFalse(created[0].starttls_called)
        self.assertEqual(len(created[0].sent_messages), 1)

    def test_partial_channel_failure_continues_remaining_channels(self):
        calls = []

        def flaky_post(url, payload, timeout=15):
            calls.append(url)
            if "api.telegram.org" in url:
                return 200, '{"ok": true}'
            raise RuntimeError("webhook timeout")

        devals = alerts.filter_events(_sample_events(), only_devaluations=True)
        env = {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "ALERT_WEBHOOK_URL": "https://hooks.example.com/alert",
        }
        result = alerts.dispatch_alerts(devals, env=env, post_fn=flaky_post)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["sent"], ["telegram"])
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["errors"][0]["channel"], "webhook")
        self.assertEqual(len(calls), 2)


class TestAlertsCLI(unittest.TestCase):
    def _write_changelog(self, tmpdir, events):
        path = Path(tmpdir) / "changelog.json"
        path.write_text(
            json.dumps(
                {
                    "generated_at": "2026-12-12T00:00:00+00:00",
                    "total_cards": 10,
                    "events": events,
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_cli_noop_when_unconfigured_returns_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_changelog(tmp, _sample_events())
            empty_secrets = {
                "TELEGRAM_BOT_TOKEN": "",
                "TELEGRAM_CHAT_ID": "",
                "ALERT_WEBHOOK_URL": "",
                "SMTP_HOST": "",
                "SMTP_PORT": "",
                "SMTP_USER": "",
                "SMTP_PASS": "",
                "ALERT_EMAIL_TO": "",
                "ALERT_EMAIL_FROM": "",
            }
            stdout = io.StringIO()
            with (
                mock.patch.dict(os.environ, empty_secrets, clear=True),
                mock.patch("pipeline.alerts.urllib.request.urlopen") as mock_urlopen,
                contextlib.redirect_stdout(stdout),
            ):
                rc = alerts.cli(["--changelog", str(path), "--only-devaluations"])

            self.assertEqual(rc, 0)
            mock_urlopen.assert_not_called()
            out = stdout.getvalue()
            self.assertIn("HDFC Bank — Millennia Credit Card", out)
            self.assertIn("No alert channels configured", out)

    def test_cli_noop_when_no_matching_events_returns_zero(self):
        non_devals = [e for e in _sample_events() if e["impact"] != "devaluation"]
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_changelog(tmp, non_devals)
            env = {"ALERT_WEBHOOK_URL": "https://hooks.example.com/alert"}
            stdout = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("pipeline.alerts.urllib.request.urlopen") as mock_urlopen,
                contextlib.redirect_stdout(stdout),
            ):
                rc = alerts.cli(["--changelog", str(path), "--only-devaluations"])

            self.assertEqual(rc, 0)
            mock_urlopen.assert_not_called()
            self.assertIn("No matching changelog events", stdout.getvalue())

    def test_cli_dry_run_never_sends_even_when_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_changelog(tmp, _sample_events())
            env = {
                "TELEGRAM_BOT_TOKEN": "tok",
                "TELEGRAM_CHAT_ID": "123",
                "ALERT_WEBHOOK_URL": "https://hooks.example.com/alert",
            }
            stdout = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("pipeline.alerts.urllib.request.urlopen") as mock_urlopen,
                contextlib.redirect_stdout(stdout),
            ):
                rc = alerts.cli(["--changelog", str(path), "--only-devaluations", "--dry-run"])

            self.assertEqual(rc, 0)
            mock_urlopen.assert_not_called()
            out = stdout.getvalue()
            self.assertIn("[dry-run]", out)
            self.assertIn("HDFC Bank — Millennia Credit Card", out)
            self.assertNotIn("Axis Bank — Atlas Credit Card", out)

    def test_cli_without_only_devaluations_includes_all_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_changelog(tmp, _sample_events())
            stdout = io.StringIO()
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                contextlib.redirect_stdout(stdout),
            ):
                rc = alerts.cli(["--changelog", str(path), "--dry-run"])

            self.assertEqual(rc, 0)
            out = stdout.getvalue()
            self.assertIn("HDFC Bank — Millennia Credit Card", out)
            self.assertIn("Axis Bank — Atlas Credit Card", out)
            self.assertIn("SBI Card — SimplyCLICK Credit Card", out)

    def test_cli_missing_changelog_returns_nonzero(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = alerts.cli(["--changelog", "/nonexistent/path/changelog.json"])
        self.assertEqual(rc, 1)
        self.assertIn("not found", stderr.getvalue())


class TestWorkflowAndDeployConfigs(unittest.TestCase):
    def test_weekly_workflow_parses_cleanly_and_has_required_pipeline(self):
        workflow_path = ROOT / ".github" / "workflows" / "weekly.yml"
        raw = workflow_path.read_text(encoding="utf-8")
        self.assertNotIn("\t", raw, "YAML files must not contain literal tabs")

        parsed = _parse_yaml_file(workflow_path)
        if parsed is not None:
            self.assertEqual(parsed["permissions"], {"contents": "write"})

            # Keep triggers & optional workflow_dispatch review inputs intact
            # (YAML 1.1 parses unquoted 'on:' as True, which JSON serializes as 'true')
            triggers = parsed.get("on") or parsed.get(True) or parsed.get("true")
            self.assertIsInstance(triggers, dict)
            self.assertIn("schedule", triggers)
            dispatch_inputs = triggers["workflow_dispatch"]["inputs"]
            self.assertIn("review_observation", dispatch_inputs)
            self.assertIn("review_decision", dispatch_inputs)
            self.assertIn("review_set", dispatch_inputs)

            refresh_job = parsed["jobs"]["refresh"]
            self.assertEqual(refresh_job["env"]["MFAPIS_FETCH_MITC"], "1")
            self.assertIn("DATABASE_URL", refresh_job["env"])
            self.assertIn("restore_verify", refresh_job["services"])

            runs = [step.get("run", "") for step in refresh_job["steps"]]
            joined_runs = "\n".join(runs)
            self.assertIn("python -m pipeline.coverage", joined_runs)
            self.assertIn(
                "python -m pipeline.changelog --old data/cards.json --new live/combined/cards.json "
                "--output docs/data/changelog.json",
                joined_runs,
            )
            self.assertIn("live/combined/field-gaps.json", joined_runs)
            self.assertIn("docs/data/", joined_runs)
            self.assertIn(
                "python -m pipeline.seo_generator --input data/cards.json --output docs --base-url",
                joined_runs,
            )
            self.assertIn(
                "python -m pipeline.alerts --changelog docs/data/changelog.json --only-devaluations",
                joined_runs,
            )
            self.assertIn("git status --porcelain data docs", joined_runs)
            self.assertIn("pg_dump", joined_runs)
            self.assertIn("pg_restore", joined_runs)

            # Ensure changelog generation runs BEFORE copying live/combined/cards.json into data/
            idx_coverage = next(i for i, r in enumerate(runs) if "python -m pipeline.coverage" in r)
            idx_changelog = next(i for i, r in enumerate(runs) if "python -m pipeline.changelog" in r)
            idx_copy = next(i for i, r in enumerate(runs) if "cp live/combined/cards.json" in r)
            idx_seo = next(i for i, r in enumerate(runs) if "python -m pipeline.seo_generator" in r)
            idx_alerts = next(i for i, r in enumerate(runs) if "python -m pipeline.alerts" in r)
            idx_commit = next(i for i, r in enumerate(runs) if "git status --porcelain data docs" in r)
            self.assertTrue(idx_coverage < idx_changelog < idx_copy < idx_seo < idx_alerts < idx_commit)

            # Verify optional alert secrets are wired to the alerts step
            alerts_step = refresh_job["steps"][idx_alerts]
            for secret_key in (
                "TELEGRAM_BOT_TOKEN",
                "TELEGRAM_CHAT_ID",
                "ALERT_WEBHOOK_URL",
                "SMTP_HOST",
                "SMTP_PORT",
                "SMTP_USER",
                "SMTP_PASS",
                "ALERT_EMAIL_TO",
                "ALERT_EMAIL_FROM",
            ):
                self.assertIn(secret_key, alerts_step["env"])
        else:
            # Minimal fallback checks if PyYAML is not installed anywhere on host
            self.assertIn("contents: write", raw)
            self.assertIn("MFAPIS_FETCH_MITC: '1'", raw)
            self.assertIn("python -m pipeline.changelog", raw)
            self.assertIn("python -m pipeline.seo_generator", raw)
            self.assertIn("python -m pipeline.alerts", raw)
            self.assertIn("git status --porcelain data docs", raw)

    def test_deploy_dockerfile_and_render_yaml(self):
        dockerfile = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM python:3.12-slim", dockerfile)
        self.assertIn("requirements.txt", dockerfile)
        self.assertIn("python -m api.server --host 0.0.0.0 --port ${PORT:-8080}", dockerfile)

        render_path = ROOT / "deploy" / "render.yaml"
        render_raw = render_path.read_text(encoding="utf-8")
        self.assertNotIn("\t", render_raw)
        parsed = _parse_yaml_file(render_path)
        if parsed is not None:
            self.assertIn("services", parsed)
            svc = parsed["services"][0]
            self.assertEqual(svc["type"], "web")
            self.assertEqual(svc["runtime"], "docker")
            self.assertEqual(svc["dockerfilePath"], "./deploy/Dockerfile")
            self.assertEqual(svc["healthCheckPath"], "/api/v1/health")
        else:
            self.assertIn("runtime: docker", render_raw)
            self.assertIn("dockerfilePath: ./deploy/Dockerfile", render_raw)
            self.assertIn("healthCheckPath: /api/v1/health", render_raw)


if __name__ == "__main__":
    unittest.main()
