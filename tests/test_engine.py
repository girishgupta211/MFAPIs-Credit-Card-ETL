"""Deterministic offline unit tests for pipeline.engine and upgraded pipeline.evidence."""

from __future__ import annotations

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from pipeline.auto_heal import IssuerCircuitBreaker
from pipeline.catalog import Store
from pipeline.engine import (
    CheckpointStore,
    ConcurrentETLEngine,
    DeadLetterQueue,
    HTTPConditionalCache,
    HostRateLimiter,
    main as engine_main,
)
from pipeline.evidence import Collector, document


def _card_html(card_name: str, annual_fee: int = 500, joining_fee: int = 500) -> bytes:
    return (
        f"<html><head><title>{card_name}</title></head>"
        f"<body><main>"
        f"<h1>{card_name}</h1>"
        f"<p>Joining fee: INR {joining_fee}</p>"
        f"<p>Annual fee: INR {annual_fee}</p>"
        f"</main></body></html>"
    ).encode("utf-8")


def _build_multipage_pdf(page_texts: list[str]) -> bytes:
    """Build a minimal valid multi-page PDF purely in memory (zero external files)."""
    num_pages = len(page_texts)
    # Object layout:
    # 1: Catalog, 2: Pages, 3: Helvetica Font
    # For each page i (0..N-1):
    #   page obj = 4 + 2*i
    #   stream obj = 5 + 2*i
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(num_pages))
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {num_pages} >>".encode("ascii"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(page_texts):
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 20 100 Td ({safe}) Tj ET".encode("latin-1")
        page_obj = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 150] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>"
        ).encode("ascii")
        stream_obj = (
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream"
        )
        objects.append(page_obj)
        objects.append(stream_obj)

    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref_pos = len(buf)
    total = len(objects) + 1
    buf.extend(f"xref\n0 {total}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        buf.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {total} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF".encode("ascii")
    )
    return bytes(buf)


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = dict(headers or {})

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    @property
    def is_redirect(self) -> bool:
        return self.status_code in (301, 302, 303, 307, 308) and "Location" in self.headers


class _FakeSession:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        return self.handler(url, kwargs)


class _ScriptedCollector:
    """Thread-safe mock collector supporting fetch_conditional and scripted responses/errors."""

    def __init__(self, archive_dir: Path, handler) -> None:
        self.archive_dir = Path(archive_dir)
        self.handler = handler
        self.links: dict = {}

    def fetch_conditional(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        known_content_hash: str | None = None,
        redirects: int = 0,
    ) -> dict:
        return self.handler(
            url,
            etag=etag,
            last_modified=last_modified,
            known_content_hash=known_content_hash,
        )


def _make_html_fetch_result(
    body: bytes,
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    known_content_hash: str | None = None,
    fetch_ms: float = 1.5,
) -> dict:
    digest = hashlib.sha256(body).hexdigest()
    if known_content_hash and digest == known_content_hash:
        return {
            "status": "unchanged_hash",
            "content_hash": digest,
            "etag": etag,
            "last_modified": last_modified,
            "archive_path": f"/archive/{digest}.html",
            "lines": None,
            "kind": "html",
            "fetch_ms": fetch_ms,
        }
    links: dict = {}
    lines = document(body, pdf=False, source=url, links=links)
    return {
        "status": "fetched",
        "lines": lines,
        "content_hash": digest,
        "kind": "html",
        "etag": etag,
        "last_modified": last_modified,
        "archive_path": f"/archive/{digest}.html",
        "links": links,
        "fetch_ms": fetch_ms,
        "parse_ms": 0.5,
    }


class HostRateLimiterTests(unittest.TestCase):
    def test_enforces_per_host_concurrency_cap_and_cross_host_parallelism(self):
        limiter = HostRateLimiter(max_per_host=2, min_delay_seconds=0.0)
        lock = threading.Lock()
        in_flight = 0
        peak_in_flight = 0

        def worker(i: int) -> None:
            nonlocal in_flight, peak_in_flight
            with limiter.slot(f"https://www.hdfc.bank.in/card-{i}"):
                with lock:
                    in_flight += 1
                    peak_in_flight = max(peak_in_flight, in_flight)
                time.sleep(0.02)
                with lock:
                    in_flight -= 1

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(in_flight, 0)
        self.assertEqual(peak_in_flight, 2)

        # Cross-host parallelism: 4 distinct hosts run concurrently even with max_per_host=1
        strict_limiter = HostRateLimiter(max_per_host=1, min_delay_seconds=0.0)
        barrier = threading.Barrier(4, timeout=3.0)
        errors: list[Exception] = []

        def cross_host_worker(host: str) -> None:
            try:
                with strict_limiter.slot(f"https://{host}/card"):
                    barrier.wait()
            except Exception as exc:
                errors.append(exc)

        hosts = ["www.hdfc.bank.in", "www.icici.bank.in", "www.axis.bank.in", "www.sbicard.com"]
        h_threads = [threading.Thread(target=cross_host_worker, args=(h,)) for h in hosts]
        for t in h_threads:
            t.start()
        for t in h_threads:
            t.join(timeout=5.0)
        self.assertEqual(errors, [])

    def test_enforces_polite_min_delay_with_fake_clock(self):
        clock = [100.0]
        sleeps: list[float] = []

        def fake_clock() -> float:
            return clock[0]

        def fake_sleep(dt: float) -> None:
            sleeps.append(round(dt, 6))
            clock[0] += dt

        limiter = HostRateLimiter(
            max_per_host=2,
            min_delay_seconds=0.25,
            clock_fn=fake_clock,
            sleep_fn=fake_sleep,
        )

        with limiter.slot("https://www.axis.bank.in/card-1"):
            pass
        with limiter.slot("https://www.axis.bank.in/card-2"):
            pass
        with limiter.slot("https://www.axis.bank.in/card-3"):
            pass

        self.assertEqual(sleeps, [0.25, 0.25])
        self.assertAlmostEqual(clock[0], 100.5)

        # After enough time has elapsed, no sleep is needed
        clock[0] += 1.0
        with limiter.slot("https://www.axis.bank.in/card-4"):
            pass
        self.assertEqual(sleeps, [0.25, 0.25])


class CollectorConditionalAndPdfGuardTests(unittest.TestCase):
    def test_fetch_conditional_full_304_and_unchanged_hash_skip_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            html = _card_html("Coral Credit Card", annual_fee=500, joining_fee=500)
            expected_hash = hashlib.sha256(html).hexdigest()
            url = "https://www.icici.bank.in/cards/coral"
            mode = {"step": "full"}

            def handler(req_url: str, kwargs: dict) -> _FakeResponse:
                if req_url.endswith("/robots.txt"):
                    # Also verify soft-404 redirect robots.txt fix is preserved
                    return _FakeResponse(302, b"", {"Location": "/error/404.html"})
                req_headers = kwargs.get("headers") or {}
                if mode["step"] == "full":
                    return _FakeResponse(
                        200,
                        html,
                        {
                            "Content-Type": "text/html; charset=utf-8",
                            "ETag": '"etag-v1"',
                            "Last-Modified": "Wed, 01 Jan 2026 00:00:00 GMT",
                        },
                    )
                if mode["step"] == "304":
                    self.assertEqual(req_headers.get("If-None-Match"), '"etag-v1"')
                    self.assertEqual(
                        req_headers.get("If-Modified-Since"),
                        "Wed, 01 Jan 2026 00:00:00 GMT",
                    )
                    return _FakeResponse(304, b"", {"ETag": '"etag-v1"'})
                # mode == "unchanged_hash": server returns 200 with identical bytes
                return _FakeResponse(
                    200,
                    html,
                    {
                        "Content-Type": "text/html; charset=utf-8",
                        "ETag": '"etag-v2"',
                        "Last-Modified": "Thu, 02 Jan 2026 00:00:00 GMT",
                    },
                )

            collector = Collector(Path(tmp) / "raw")
            collector.session = _FakeSession(handler)

            # 1. Full 200 fetch
            res_full = collector.fetch_conditional(url)
            self.assertEqual(res_full["status"], "fetched")
            self.assertEqual(res_full["content_hash"], expected_hash)
            self.assertEqual(res_full["etag"], '"etag-v1"')
            self.assertEqual(res_full["last_modified"], "Wed, 01 Jan 2026 00:00:00 GMT")
            self.assertEqual(res_full["kind"], "html")
            self.assertIsInstance(res_full["lines"], list)
            self.assertGreaterEqual(res_full["fetch_ms"], 0.0)
            self.assertGreaterEqual(res_full["parse_ms"], 0.0)
            self.assertTrue(Path(res_full["archive_path"]).exists())

            # 2. HTTP 304 Not Modified -> document() must NOT be called
            mode["step"] = "304"
            with mock.patch("pipeline.evidence.document") as mock_doc:
                res_304 = collector.fetch_conditional(
                    url,
                    etag=res_full["etag"],
                    last_modified=res_full["last_modified"],
                    known_content_hash=expected_hash,
                )
                mock_doc.assert_not_called()
            self.assertEqual(res_304["status"], "not_modified")
            self.assertEqual(res_304["content_hash"], expected_hash)
            self.assertEqual(res_304["etag"], '"etag-v1"')
            self.assertEqual(res_304["last_modified"], "Wed, 01 Jan 2026 00:00:00 GMT")
            self.assertIsNone(res_304["lines"])
            self.assertIsNone(res_304["kind"])

            # 3. HTTP 200 with identical SHA-256 -> document() must NOT be called
            mode["step"] = "unchanged_hash"
            with mock.patch("pipeline.evidence.document") as mock_doc:
                res_hash = collector.fetch_conditional(
                    url,
                    etag=res_full["etag"],
                    known_content_hash=expected_hash,
                )
                mock_doc.assert_not_called()
            self.assertEqual(res_hash["status"], "unchanged_hash")
            self.assertEqual(res_hash["content_hash"], expected_hash)
            self.assertEqual(res_hash["etag"], '"etag-v2"')
            self.assertEqual(res_hash["kind"], "html")
            self.assertIsNone(res_hash["lines"])
            self.assertEqual(res_hash["archive_path"], res_full["archive_path"])

    def test_pdf_max_bytes_guard_and_max_pages_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            oversized_pdf = b"%PDF-1.4\n" + (b"X" * 200)

            def handler(req_url: str, kwargs: dict) -> _FakeResponse:
                if req_url.endswith("/robots.txt"):
                    return _FakeResponse(200, b"User-agent: *\nAllow: /\n")
                return _FakeResponse(200, oversized_pdf, {"Content-Type": "application/pdf"})

            collector = Collector(Path(tmp) / "raw")
            collector.session = _FakeSession(handler)

            with mock.patch.dict(os.environ, {"MFAPIS_PDF_MAX_BYTES": "64"}):
                with self.assertRaisesRegex(ValueError, "PDF exceeds max byte limit"):
                    collector.fetch("https://www.hdfc.bank.in/docs/huge.pdf")
                with self.assertRaisesRegex(ValueError, "PDF exceeds max byte limit"):
                    collector.fetch_conditional("https://www.hdfc.bank.in/docs/huge.pdf")

        # Verify max_pdf_pages bound on a 3-page PDF
        pdf_bytes = _build_multipage_pdf(
            [
                "Page One Annual fee: INR 100",
                "Page Two Renewal fee: INR 200",
                "Page Three Joining fee: INR 300",
            ]
        )
        limited = document(pdf_bytes, pdf=True, max_pdf_pages=1)
        self.assertTrue(any("Page One" in line for line in limited))
        self.assertFalse(any("Page Two" in line for line in limited))

        with mock.patch.dict(os.environ, {"MFAPIS_PDF_MAX_PAGES": "2"}):
            env_limited = document(pdf_bytes, pdf=True)
        self.assertTrue(any("Page Two" in line for line in env_limited))
        self.assertFalse(any("Page Three" in line for line in env_limited))

        unlimited = document(pdf_bytes, pdf=True, max_pdf_pages=0)
        self.assertTrue(any("Page Three" in line for line in unlimited))


class CacheDlqCheckpointTests(unittest.TestCase):
    def test_http_conditional_cache_atomic_persistence_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "http_cache.json"
            cache = HTTPConditionalCache(cache_path)
            url = "https://www.hdfc.bank.in/cards/millennia"
            cache.put(
                url,
                etag='"abc"',
                last_modified="Mon, 01 Dec 2026 10:00:00 GMT",
                content_hash="deadbeef",
                kind="html",
                archive_path="/raw/deadbeef.html",
            )
            cache.save()
            self.assertTrue(cache_path.exists())

            reloaded = HTTPConditionalCache(cache_path)
            entry = reloaded.get(url)
            self.assertIsNotNone(entry)
            self.assertEqual(entry["etag"], '"abc"')
            self.assertEqual(entry["last_modified"], "Mon, 01 Dec 2026 10:00:00 GMT")
            self.assertEqual(entry["content_hash"], "deadbeef")
            self.assertEqual(entry["kind"], "html")
            self.assertEqual(entry["archive_path"], "/raw/deadbeef.html")
            self.assertTrue(entry["last_fetched_at"])

    def test_dead_letter_queue_lifecycle_summary_and_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            dlq_path = Path(tmp) / "dlq.json"
            dlq = DeadLetterQueue(dlq_path)

            legacy_prod = {
                "issuer": "HDFC Bank",
                "card_name": "Millennia Credit Card",
                "source_url": "https://www.hdfcbank.com/cards/millennia",
            }
            waf_prod = {
                "issuer": "Axis Bank",
                "card_name": "Atlas Credit Card",
                "source_url": "https://www.axis.bank.in/cards/atlas",
            }

            e1 = dlq.enqueue(legacy_prod, ValueError("source HTTP 404"), now="2026-12-01T10:00:00+00:00")
            self.assertEqual(e1["attempts"], 1)
            self.assertEqual(e1["failure_category"], "domain_migration")
            self.assertEqual(e1["first_failed_at"], "2026-12-01T10:00:00+00:00")
            self.assertTrue(e1["heal_suggestion"]["healed"])
            self.assertEqual(e1["heal_suggestion"]["new_url"], "https://www.hdfc.bank.in/cards/millennia")

            # Second failure increments attempts while preserving first_failed_at
            e2 = dlq.enqueue(legacy_prod, ValueError("source HTTP 404"), now="2026-12-02T10:00:00+00:00")
            self.assertEqual(e2["attempts"], 2)
            self.assertEqual(e2["first_failed_at"], "2026-12-01T10:00:00+00:00")
            self.assertEqual(e2["last_failed_at"], "2026-12-02T10:00:00+00:00")

            dlq.enqueue(waf_prod, ValueError("source HTTP 403"), now="2026-12-02T11:00:00+00:00")

            summary = dlq.summary()
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["by_issuer"], {"Axis Bank": 1, "HDFC Bank": 1})
            self.assertEqual(
                summary["by_category"],
                {"domain_migration": 1, "waf_or_robots_blocked": 1},
            )
            self.assertEqual(len(dlq.list_entries(issuer="Axis Bank")), 1)
            self.assertEqual(len(dlq.list_entries(category="domain_migration")), 1)

            # Reload from disk and resolve
            reloaded = DeadLetterQueue(dlq_path)
            self.assertEqual(reloaded.summary()["total"], 2)
            self.assertTrue(reloaded.resolve(legacy_prod["source_url"]))
            self.assertFalse(reloaded.resolve(legacy_prod["source_url"]))
            self.assertEqual(reloaded.summary()["total"], 1)

    def test_checkpoint_store_resume_skips_completed_and_clears_on_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cp_path = tmp_path / "etl_checkpoint.json"
            cp = CheckpointStore(cp_path)
            cp.start("run-interrupted-1")
            p1 = {
                "issuer": "ICICI Bank",
                "card_name": "Coral Credit Card",
                "source_url": "https://www.icici.bank.in/cards/coral",
            }
            p2 = {
                "issuer": "Axis Bank",
                "card_name": "Magnus Credit Card",
                "source_url": "https://www.axis.bank.in/cards/magnus",
            }
            cp.mark_completed(p1["source_url"], result="inserted")
            self.assertTrue(cp_path.exists())

            fetched_urls: list[str] = []

            def handler(url, **_kw):
                fetched_urls.append(url)
                return _make_html_fetch_result(_card_html("Magnus Credit Card", 12500, 12500), url)

            store = Store(str(tmp_path / "test.db"))
            try:
                engine = ConcurrentETLEngine(
                    store=store,
                    max_workers=2,
                    min_host_delay=0.0,
                    cache_path=tmp_path / "cache.json",
                    dlq_path=tmp_path / "dlq.json",
                    checkpoint_path=cp_path,
                    collector_factory=lambda d: _ScriptedCollector(d, handler),
                    sleep_fn=lambda _s: None,
                )
                report = engine.run([p1, p2], output_dir=tmp_path / "out", resume=True)
                self.assertEqual(report["run_id"], "run-interrupted-1")
                self.assertEqual(fetched_urls, [p2["source_url"]])
                self.assertEqual(report["telemetry"]["checkpoint_skipped"], 1)
                self.assertEqual(report["counts"]["skipped_checkpoint"], 1)
                self.assertEqual(report["counts"]["inserted"], 1)
                self.assertFalse(cp_path.exists(), "checkpoint should be cleared on clean completion")
            finally:
                store.db.close()


class ConcurrentETLEngineTests(unittest.TestCase):
    def test_parallel_multi_issuer_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            products = [
                {"issuer": "HDFC Bank", "card_name": "Regalia Credit Card", "source_url": "https://www.hdfc.bank.in/regalia"},
                {"issuer": "ICICI Bank", "card_name": "Rubyx Credit Card", "source_url": "https://www.icici.bank.in/rubyx"},
                {"issuer": "Axis Bank", "card_name": "Ace Credit Card", "source_url": "https://www.axis.bank.in/ace"},
                {"issuer": "SBI Card", "card_name": "Prime SBI Card", "source_url": "https://www.sbicard.com/prime"},
            ]
            name_by_url = {p["source_url"]: p["card_name"] for p in products}
            # Barrier(4) proves all 4 issuers execute concurrently in ThreadPoolExecutor
            barrier = threading.Barrier(4, timeout=3.0)

            def handler(url, **_kw):
                barrier.wait()
                return _make_html_fetch_result(_card_html(name_by_url[url], 1000, 1000), url)

            store = Store(str(tmp_path / "parallel.db"))
            try:
                engine = ConcurrentETLEngine(
                    store=store,
                    max_workers=4,
                    max_per_host=2,
                    min_host_delay=0.0,
                    cache_path=tmp_path / "cache.json",
                    dlq_path=tmp_path / "dlq.json",
                    checkpoint_path=tmp_path / "cp.json",
                    collector_factory=lambda d: _ScriptedCollector(d, handler),
                    sleep_fn=lambda _s: None,
                )
                report = engine.run(products, output_dir=tmp_path / "out")
                self.assertEqual(report["counts"], {"inserted": 4})
                self.assertEqual(report["telemetry"]["fetched_full"], 4)
                self.assertEqual(len(store.export()), 4)
            finally:
                store.db.close()

    def test_304_and_hash_short_circuit_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p_304 = {
                "issuer": "HDFC Bank",
                "card_name": "Infinia Credit Card",
                "source_url": "https://www.hdfc.bank.in/infinia",
            }
            p_hash = {
                "issuer": "ICICI Bank",
                "card_name": "Sapphiro Credit Card",
                "source_url": "https://www.icici.bank.in/sapphiro",
            }
            html_304 = _card_html("Infinia Credit Card", 12500, 12500)
            html_hash = _card_html("Sapphiro Credit Card", 3500, 6500)
            phase = {"run": 1}

            def handler(url, *, etag=None, last_modified=None, known_content_hash=None):
                if url == p_304["source_url"]:
                    if phase["run"] == 2 and etag == '"inf-v1"':
                        return {
                            "status": "not_modified",
                            "etag": etag,
                            "last_modified": last_modified,
                            "content_hash": known_content_hash,
                            "lines": None,
                            "kind": None,
                            "fetch_ms": 1.2,
                        }
                    return _make_html_fetch_result(
                        html_304,
                        url,
                        etag='"inf-v1"',
                        last_modified="Tue, 01 Dec 2026 00:00:00 GMT",
                        known_content_hash=known_content_hash,
                        fetch_ms=5.0,
                    )
                return _make_html_fetch_result(
                    html_hash,
                    url,
                    etag='"sap-v1"',
                    known_content_hash=known_content_hash,
                    fetch_ms=3.0,
                )

            store = Store(str(tmp_path / "cache_test.db"))
            try:
                engine = ConcurrentETLEngine(
                    store=store,
                    max_workers=2,
                    min_host_delay=0.0,
                    cache_path=tmp_path / "cache.json",
                    dlq_path=tmp_path / "dlq.json",
                    checkpoint_path=tmp_path / "cp.json",
                    collector_factory=lambda d: _ScriptedCollector(d, handler),
                    sleep_fn=lambda _s: None,
                )
                r1 = engine.run([p_304, p_hash], output_dir=tmp_path / "out1")
                self.assertEqual(r1["telemetry"]["fetched_full"], 2)
                self.assertEqual(r1["telemetry"]["cache_hits_304"], 0)
                self.assertEqual(r1["telemetry"]["cache_hits_hash"], 0)

                phase["run"] = 2
                with mock.patch("pipeline.evidence.document") as mock_doc:
                    r2 = engine.run([p_304, p_hash], output_dir=tmp_path / "out2")
                    mock_doc.assert_not_called()

                self.assertEqual(r2["telemetry"]["cache_hits_304"], 1)
                self.assertEqual(r2["telemetry"]["cache_hits_hash"], 1)
                self.assertEqual(r2["telemetry"]["fetched_full"], 0)
                self.assertGreater(r2["telemetry"]["p50_fetch_ms"], 0.0)
                self.assertGreater(r2["telemetry"]["p95_fetch_ms"], 0.0)
                self.assertGreater(r2["telemetry"]["throughput_cards_per_sec"], 0.0)
                self.assertEqual(r2["counts"], {"not_modified": 1, "unchanged_hash": 1})
            finally:
                store.db.close()

    def test_transient_retry_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            product = {
                "issuer": "Kotak Mahindra Bank",
                "card_name": "Zen Credit Card",
                "source_url": "https://www.kotak.bank.in/cards/zen",
            }
            attempts = {"count": 0}
            sleeps: list[float] = []

            def handler(url, **_kw):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise ValueError("source HTTP 503")
                return _make_html_fetch_result(_card_html("Zen Credit Card", 1500, 1500), url)

            store = Store(str(tmp_path / "retry.db"))
            try:
                engine = ConcurrentETLEngine(
                    store=store,
                    max_workers=2,
                    min_host_delay=0.0,
                    retry_max_attempts=3,
                    cache_path=tmp_path / "cache.json",
                    dlq_path=tmp_path / "dlq.json",
                    checkpoint_path=tmp_path / "cp.json",
                    collector_factory=lambda d: _ScriptedCollector(d, handler),
                    sleep_fn=sleeps.append,
                )
                report = engine.run([product], output_dir=tmp_path / "out")
                self.assertEqual(attempts["count"], 2)
                self.assertEqual(len(sleeps), 1)
                self.assertEqual(report["counts"], {"inserted": 1})
                self.assertEqual(report["telemetry"]["dlq_enqueued"], 0)
            finally:
                store.db.close()

    def test_circuit_breaker_trips_and_skips_remaining_issuer_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            products = [
                {
                    "issuer": "Blocked Bank",
                    "card_name": f"Card {i} Credit Card",
                    "source_url": f"https://www.blockedbank.example/cards/card-{i}",
                }
                for i in range(6)
            ]
            call_count = {"n": 0}
            count_lock = threading.Lock()

            def handler(url, **_kw):
                with count_lock:
                    call_count["n"] += 1
                raise ValueError("source HTTP 403")

            cb = IssuerCircuitBreaker(failure_threshold=2, cooldown_seconds=1800)
            store = Store(str(tmp_path / "cb.db"))
            try:
                engine = ConcurrentETLEngine(
                    store=store,
                    max_workers=2,
                    max_per_host=1,
                    min_host_delay=0.0,
                    circuit_breaker=cb,
                    cache_path=tmp_path / "cache.json",
                    dlq_path=tmp_path / "dlq.json",
                    checkpoint_path=tmp_path / "cp.json",
                    collector_factory=lambda d: _ScriptedCollector(d, handler),
                    sleep_fn=lambda _s: None,
                )
                report = engine.run(products, output_dir=tmp_path / "out", auto_heal_urls=False)
                self.assertEqual(call_count["n"], 2)
                self.assertEqual(report["counts"].get("failed"), 2)
                self.assertEqual(report["counts"].get("circuit_open"), 4)
                self.assertEqual(report["telemetry"]["circuit_skipped"], 4)
                self.assertEqual(report["telemetry"]["dlq_enqueued"], 2)
                self.assertEqual(cb.get_status("Blocked Bank")["state"], "open")
            finally:
                store.db.close()

    def test_url_self_heal_rbi_domain_migration_and_dlq_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            legacy_product = {
                "issuer": "HDFC Bank",
                "card_name": "Millennia Credit Card",
                "source_url": "https://www.hdfcbank.com/personal/pay/cards/credit-cards/millennia",
            }
            migrated_url = "https://www.hdfc.bank.in/personal/pay/cards/credit-cards/millennia"
            flaky_product = {
                "issuer": "Axis Bank",
                "card_name": "Select Credit Card",
                "source_url": "https://www.axis.bank.in/cards/select",
            }
            flaky_ready = {"ok": False}

            def handler(url, **_kw):
                if url == legacy_product["source_url"]:
                    raise ValueError("source HTTP 404")
                if url == migrated_url:
                    return _make_html_fetch_result(_card_html("Millennia Credit Card", 1000, 1000), url)
                if url == flaky_product["source_url"]:
                    if not flaky_ready["ok"]:
                        raise ValueError("source HTTP 404")
                    return _make_html_fetch_result(_card_html("Select Credit Card", 3000, 3000), url)
                raise ValueError("source HTTP 404")

            store = Store(str(tmp_path / "heal.db"))
            try:
                engine = ConcurrentETLEngine(
                    store=store,
                    max_workers=2,
                    min_host_delay=0.0,
                    cache_path=tmp_path / "cache.json",
                    dlq_path=tmp_path / "dlq.json",
                    checkpoint_path=tmp_path / "cp.json",
                    collector_factory=lambda d: _ScriptedCollector(d, handler),
                    sleep_fn=lambda _s: None,
                )
                r1 = engine.run([legacy_product, flaky_product], output_dir=tmp_path / "out1")
                self.assertEqual(r1["telemetry"]["healed_urls"], 1)
                self.assertEqual(r1["telemetry"]["dlq_enqueued"], 1)
                self.assertEqual(r1["counts"], {"inserted": 1, "failed": 1})

                healed_ev = next(e for e in r1["events"] if e["card_name"] == "Millennia Credit Card")
                self.assertEqual(healed_ev["source_url"], migrated_url)
                self.assertEqual(healed_ev["healed_from"], legacy_product["source_url"])
                self.assertEqual(healed_ev["heal_strategy"], "rbi_domain_migration")

                # Now Axis Select recovers -> replay DLQ resolves it cleanly
                flaky_ready["ok"] = True
                r2 = engine.run([], output_dir=tmp_path / "out2", replay_dlq=True)
                self.assertEqual(r2["mode"], "replay_dlq")
                self.assertEqual(r2["counts"], {"inserted": 1})
                self.assertEqual(r2["telemetry"]["dlq_resolved"], 1)
                self.assertEqual(r2["dlq_summary"]["total"], 0)
                self.assertEqual(len(store.export()), 2)
            finally:
                store.db.close()

    def test_sqlite_thread_safety_across_20_concurrent_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            issuers = [
                ("HDFC Bank", "www.hdfc.bank.in"),
                ("ICICI Bank", "www.icici.bank.in"),
                ("Axis Bank", "www.axis.bank.in"),
                ("SBI Card", "www.sbicard.com"),
                ("Kotak Mahindra Bank", "www.kotak.bank.in"),
            ]
            products = []
            bodies: dict[str, bytes] = {}
            for i in range(20):
                issuer, host = issuers[i % len(issuers)]
                card_name = f"Tier{i:02d} Rewards Credit Card"
                url = f"https://{host}/cards/tier-{i:02d}"
                products.append({"issuer": issuer, "card_name": card_name, "source_url": url})
                bodies[url] = _card_html(card_name, annual_fee=500 + i * 100, joining_fee=500 + i * 100)

            def handler(url, **_kw):
                return _make_html_fetch_result(bodies[url], url)

            store = Store(str(tmp_path / "concurrent20.db"))
            try:
                engine = ConcurrentETLEngine(
                    store=store,
                    max_workers=6,
                    max_per_host=2,
                    min_host_delay=0.0,
                    cache_path=tmp_path / "cache.json",
                    dlq_path=tmp_path / "dlq.json",
                    checkpoint_path=tmp_path / "cp.json",
                    collector_factory=lambda d: _ScriptedCollector(d, handler),
                    sleep_fn=lambda _s: None,
                )
                report = engine.run(products, output_dir=tmp_path / "out")
                self.assertEqual(report["counts"], {"inserted": 20})
                self.assertEqual(report["telemetry"]["fetched_full"], 20)
                self.assertEqual(len(store.export()), 20)
                runs_count = store.sql("SELECT count(*) FROM mf_runs").fetchone()[0]
                self.assertEqual(runs_count, 1)
                self.assertTrue((tmp_path / "out" / "cards.json").exists())
                self.assertTrue((tmp_path / "out" / "engine_run_report.json").exists())
            finally:
                store.db.close()

    def test_official_document_fallback_healing_and_shared_fee_schedule_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shared_schedule_url = "https://www.sbicard.com/docs/schedule"
            schedule_html = (
                b"<html><title>SBI Schedule</title><main>"
                b"<p>SimplyCLICK SBI Card 499 499</p>"
                b"<p>SimplySAVE SBI Card 499 499</p>"
                b"</main></html>"
            )
            schedule_fetches = {"count": 0}
            sched_lock = threading.Lock()

            products = [
                {
                    "issuer": "SBI Card",
                    "card_name": "SimplyCLICK SBI Card",
                    "source_url": "https://www.sbicard.com/cards/simplyclick",
                    "fee_schedule": shared_schedule_url,
                    "fallback_source": {"source_url": shared_schedule_url},
                },
                {
                    "issuer": "SBI Card",
                    "card_name": "SimplySAVE SBI Card",
                    "source_url": "https://www.sbicard.com/cards/simplysave",
                    "fee_schedule": shared_schedule_url,
                },
            ]

            def handler(url, **_kw):
                if url == "https://www.sbicard.com/cards/simplyclick":
                    raise ValueError("source HTTP 403")
                if url == "https://www.sbicard.com/cards/simplysave":
                    return _make_html_fetch_result(
                        _card_html("SimplySAVE SBI Card", annual_fee=499, joining_fee=499),
                        url,
                    )
                if url == shared_schedule_url:
                    with sched_lock:
                        schedule_fetches["count"] += 1
                    return _make_html_fetch_result(schedule_html, url)
                raise ValueError("source HTTP 404")

            store = Store(str(tmp_path / "fallback.db"))
            try:
                engine = ConcurrentETLEngine(
                    store=store,
                    max_workers=2,
                    min_host_delay=0.0,
                    cache_path=tmp_path / "cache.json",
                    dlq_path=tmp_path / "dlq.json",
                    checkpoint_path=tmp_path / "cp.json",
                    collector_factory=lambda d: _ScriptedCollector(d, handler),
                    sleep_fn=lambda _s: None,
                )
                report = engine.run(products, output_dir=tmp_path / "out")
                self.assertEqual(report["counts"], {"inserted": 2})
                self.assertEqual(report["telemetry"]["healed_urls"], 1)

                by_name = {row["card_name"]: row for row in store.export()}
                self.assertEqual(by_name["SimplyCLICK SBI Card"]["data_status"], "official_document_fallback")
                self.assertEqual(
                    by_name["SimplyCLICK SBI Card"]["official_url"],
                    "https://www.sbicard.com/cards/simplyclick",
                )
                self.assertEqual(by_name["SimplyCLICK SBI Card"]["annual_fee"], 499)

                # Evidence-first check: exact source line attached, unknown financial fields remain None
                save_card = by_name["SimplySAVE SBI Card"]
                self.assertIn("Annual fee: INR 499", save_card["evidence"]["annual_fee"])
                self.assertIsNone(save_card.get("minimum_monthly_salary"))
                self.assertIsNone(save_card.get("forex_markup_pct"))
            finally:
                store.db.close()

    def test_cli_dlq_status_and_dry_run_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_dir = tmp_path / "artifacts"
            out_dir.mkdir(parents=True, exist_ok=True)

            # Seed a DLQ entry
            dlq = DeadLetterQueue(out_dir / "dlq.json")
            dlq.enqueue(
                {
                    "issuer": "HDFC Bank",
                    "card_name": "Diners Club Black Credit Card",
                    "source_url": "https://www.hdfcbank.com/cards/dcb",
                },
                ValueError("source HTTP 404"),
            )

            buf_dlq = io.StringIO()
            with redirect_stdout(buf_dlq):
                rc_dlq = engine_main(["--dlq-status", "--output", str(out_dir), "--json"])
            self.assertEqual(rc_dlq, 0)
            dlq_out = json.loads(buf_dlq.getvalue())
            self.assertEqual(dlq_out["summary"]["total"], 1)
            self.assertEqual(dlq_out["summary"]["by_issuer"], {"HDFC Bank": 1})
            self.assertEqual(len(dlq_out["entries"]), 1)

            # Write tiny products manifest and run CLI --dry-run --json
            manifest = tmp_path / "products.json"
            manifest.write_text(
                json.dumps(
                    [
                        {
                            "issuer": "ICICI Bank",
                            "card_name": "Emeralde Credit Card",
                            "source_url": "https://www.icici.bank.in/cards/emeralde",
                        },
                        {
                            "issuer": "Axis Bank",
                            "card_name": "Olympus Credit Card",
                            "source_url": "https://www.axis.bank.in/cards/olympus",
                        },
                    ]
                ),
                encoding="utf-8",
            )

            buf_dry = io.StringIO()
            with redirect_stdout(buf_dry):
                rc_dry = engine_main(
                    [
                        "--dry-run",
                        "--products",
                        str(manifest),
                        "--output",
                        str(out_dir),
                        "--workers",
                        "4",
                        "--max-per-host",
                        "2",
                        "--json",
                    ]
                )
            self.assertEqual(rc_dry, 0)
            dry_out = json.loads(buf_dry.getvalue())
            self.assertTrue(dry_out["dry_run"])
            self.assertEqual(dry_out["mode"], "dry_run")
            self.assertEqual(dry_out["counts"], {"dry_run": 2})
            self.assertEqual(dry_out["telemetry"]["total_products"], 2)


if __name__ == "__main__":
    unittest.main()
