"""High-throughput concurrent ETL engine with HTTP conditional caching,
per-host rate limiting, circuit breakers, URL self-healing, Dead-Letter Queue (DLQ),
and crash-resilient checkpoint/resume.

Uses only the Python standard library plus existing repository modules.

CLI usage:
  python -m pipeline.engine --workers 6 --max-per-host 2 --sqlite artifacts/rehearsal.db
  python -m pipeline.engine --resume --sqlite artifacts/rehearsal.db
  python -m pipeline.engine --replay-dlq --sqlite artifacts/rehearsal.db
  python -m pipeline.engine --dlq-status --json
  python -m pipeline.engine --dry-run --json
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
import inspect
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit
import uuid

from dotenv import load_dotenv

from extractors.catalog_rules import rules_for
from pipeline.auto_heal import (
    IssuerCircuitBreaker,
    atomic_write_json,
    classify_failure,
    heal_broken_url,
    retry_with_backoff,
)
from pipeline.catalog import (
    ROOT,
    Store,
    encode,
    export_snapshot,
    identity,
    now as catalog_now,
    parse_ts,
)
from pipeline.enrichment import enrich
from pipeline.evidence import Collector, parse
from pipeline.mitc_parser import enrich_from_terms_links


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _coerce_iso(value: datetime | float | int | str | None = None) -> str:
    if value is None:
        return _utc_now_iso()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).isoformat()
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    return str(value)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = int(math.floor(rank))
    high = min(len(ordered) - 1, low + 1)
    frac = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * frac, 3)


def normalize_host(url_or_host: str) -> str:
    text = str(url_or_host or "").strip()
    if not text:
        return "_default"
    parsed = urlsplit(text if "://" in text else f"https://{text}")
    host = (parsed.hostname or text).strip().lower().rstrip(".")
    return host or "_default"


class _CircuitOpenError(RuntimeError):
    """Internal non-retryable signal raised when an issuer circuit opens mid-queue."""


# ---------------------------------------------------------------------------
# 1. Per-Host Rate Limiter
# ---------------------------------------------------------------------------


class _HostState:
    __slots__ = ("semaphore", "delay_lock", "last_start_at")

    def __init__(self, max_per_host: int) -> None:
        self.semaphore = threading.Semaphore(max_per_host)
        self.delay_lock = threading.Lock()
        self.last_start_at: float | None = None


class HostRateLimiter:
    """Enforces per-host concurrency caps and polite minimum start intervals."""

    def __init__(
        self,
        max_per_host: int = 2,
        min_delay_seconds: float = 0.25,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Any] = time.sleep,
    ) -> None:
        if max_per_host < 1:
            raise ValueError("max_per_host must be >= 1")
        if min_delay_seconds < 0:
            raise ValueError("min_delay_seconds must be >= 0")
        self.max_per_host = int(max_per_host)
        self.min_delay_seconds = float(min_delay_seconds)
        self.clock_fn = clock_fn
        self.sleep_fn = sleep_fn
        self._guard = threading.Lock()
        self._hosts: dict[str, _HostState] = {}

    def _state_for(self, host: str) -> _HostState:
        with self._guard:
            state = self._hosts.get(host)
            if state is None:
                state = _HostState(self.max_per_host)
                self._hosts[host] = state
            return state

    @contextmanager
    def slot(self, url_or_host: str) -> Iterator[str]:
        host = normalize_host(url_or_host)
        state = self._state_for(host)
        state.semaphore.acquire()
        try:
            if self.min_delay_seconds > 0:
                with state.delay_lock:
                    now_t = float(self.clock_fn())
                    if state.last_start_at is not None:
                        elapsed = now_t - state.last_start_at
                        wait = self.min_delay_seconds - elapsed
                        if wait > 0:
                            self.sleep_fn(wait)
                            now_t = float(self.clock_fn())
                    state.last_start_at = now_t
            yield host
        finally:
            state.semaphore.release()


# ---------------------------------------------------------------------------
# 2. HTTP Conditional Cache
# ---------------------------------------------------------------------------


class HTTPConditionalCache:
    """Thread-safe persistent cache mapping URL -> ETag/Last-Modified/SHA-256 metadata."""

    FIELDS = ("etag", "last_modified", "content_hash", "last_fetched_at", "kind", "archive_path")

    def __init__(self, cache_path: str | Path = ROOT / "artifacts" / "http_cache.json") -> None:
        self.cache_path = Path(cache_path)
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            self._entries = {}
            if not self.cache_path.exists():
                return {}
            try:
                raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                return {}
            if not isinstance(raw, dict):
                return {}
            for url, entry in raw.items():
                if isinstance(url, str) and isinstance(entry, dict):
                    self._entries[url] = {k: entry.get(k) for k in self.FIELDS}
            return {k: dict(v) for k, v in self._entries.items()}

    def get(self, url: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._entries.get(url)
            return dict(entry) if entry is not None else None

    def put(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        content_hash: str | None = None,
        last_fetched_at: str | None = None,
        kind: str | None = None,
        archive_path: str | None = None,
        preserve_existing: bool = True,
        persist: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self._entries.get(url, {}) if preserve_existing else {}
            record = {
                "etag": etag if etag is not None else existing.get("etag"),
                "last_modified": last_modified if last_modified is not None else existing.get("last_modified"),
                "content_hash": content_hash if content_hash is not None else existing.get("content_hash"),
                "last_fetched_at": last_fetched_at or _utc_now_iso(),
                "kind": kind if kind is not None else existing.get("kind"),
                "archive_path": archive_path if archive_path is not None else existing.get("archive_path"),
            }
            self._entries[url] = record
            if persist:
                self.save()
            return dict(record)

    def remove(self, url: str, *, persist: bool = False) -> bool:
        with self._lock:
            removed = self._entries.pop(url, None) is not None
            if removed and persist:
                self.save()
            return removed

    def save(self) -> Path:
        with self._lock:
            snapshot = {url: dict(entry) for url, entry in sorted(self._entries.items())}
            return atomic_write_json(self.cache_path, snapshot)

    def all_entries(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {url: dict(entry) for url, entry in self._entries.items()}

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __contains__(self, url: object) -> bool:
        with self._lock:
            return url in self._entries


# ---------------------------------------------------------------------------
# 3. Dead-Letter Queue (DLQ)
# ---------------------------------------------------------------------------


class DeadLetterQueue:
    """Thread-safe persistent JSON store tracking unrecoverable product fetch failures."""

    def __init__(
        self,
        dlq_path: str | Path = ROOT / "artifacts" / "dlq.json",
        *,
        issuers_config: Any = None,
    ) -> None:
        self.dlq_path = Path(dlq_path)
        self._issuers_config = issuers_config
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            self._entries = {}
            if not self.dlq_path.exists():
                return {}
            try:
                raw = json.loads(self.dlq_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                return {}
            entries_obj: Any = raw.get("entries") if isinstance(raw, dict) and "entries" in raw else raw
            if isinstance(entries_obj, dict):
                for url, entry in entries_obj.items():
                    if isinstance(url, str) and isinstance(entry, dict):
                        normalized = dict(entry)
                        normalized.setdefault("source_url", url)
                        self._entries[url] = normalized
            elif isinstance(entries_obj, list):
                for entry in entries_obj:
                    if isinstance(entry, dict) and entry.get("source_url"):
                        url = str(entry["source_url"])
                        self._entries[url] = dict(entry)
            return {k: dict(v) for k, v in self._entries.items()}

    def save(self) -> Path:
        with self._lock:
            payload = {
                "updated_at": _utc_now_iso(),
                "total": len(self._entries),
                "entries": {url: dict(entry) for url, entry in sorted(self._entries.items())},
            }
            return atomic_write_json(self.dlq_path, payload)

    def enqueue(
        self,
        product: dict[str, Any],
        error: Exception | str | dict[str, Any],
        *,
        failure_category: str | None = None,
        heal_suggestion: dict[str, Any] | None = None,
        now: datetime | float | int | str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        product_copy = dict(product or {})
        source_url = str(product_copy.get("source_url") or product_copy.get("official_url") or "").strip()
        if not source_url:
            raise ValueError("product missing source_url")

        ts = _coerce_iso(now)
        err_event = {"source_url": source_url, "error": error}
        category = failure_category or classify_failure(err_event)
        suggestion = (
            dict(heal_suggestion)
            if isinstance(heal_suggestion, dict)
            else heal_broken_url(
                product_copy,
                err_event,
                probe_fn=None,
                issuers_config=self._issuers_config,
            )
        )
        error_text = str(error)

        with self._lock:
            existing = self._entries.get(source_url)
            if existing is not None:
                existing["attempts"] = int(existing.get("attempts") or 0) + 1
                existing["last_failed_at"] = ts
                existing["failure_category"] = category
                existing["last_error"] = error_text
                existing["heal_suggestion"] = suggestion
                existing["issuer"] = product_copy.get("issuer") or existing.get("issuer")
                existing["card_name"] = product_copy.get("card_name") or existing.get("card_name")
                existing["product"] = product_copy
                record = existing
            else:
                record = {
                    "source_url": source_url,
                    "issuer": product_copy.get("issuer"),
                    "card_name": product_copy.get("card_name"),
                    "product": product_copy,
                    "attempts": 1,
                    "first_failed_at": ts,
                    "last_failed_at": ts,
                    "failure_category": category,
                    "last_error": error_text,
                    "heal_suggestion": suggestion,
                }
                self._entries[source_url] = record
            if persist:
                self.save()
            return dict(record)

    def resolve(self, source_url: str, *, persist: bool = True) -> bool:
        with self._lock:
            removed = self._entries.pop(str(source_url), None) is not None
            if removed and persist:
                self.save()
            return removed

    def list_entries(
        self,
        issuer: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        issuer_cf = issuer.strip().casefold() if issuer else None
        category_cf = category.strip().casefold() if category else None
        with self._lock:
            items = []
            for entry in self._entries.values():
                if issuer_cf is not None and str(entry.get("issuer") or "").strip().casefold() != issuer_cf:
                    continue
                if (
                    category_cf is not None
                    and str(entry.get("failure_category") or "").strip().casefold() != category_cf
                ):
                    continue
                items.append(dict(entry))
            items.sort(key=lambda item: (str(item.get("issuer") or ""), str(item.get("source_url") or "")))
            return items

    def summary(self) -> dict[str, Any]:
        with self._lock:
            by_issuer: Counter[str] = Counter()
            by_category: Counter[str] = Counter()
            for entry in self._entries.values():
                by_issuer[str(entry.get("issuer") or "Unknown")] += 1
                by_category[str(entry.get("failure_category") or "unknown")] += 1
            return {
                "total": len(self._entries),
                "by_issuer": dict(sorted(by_issuer.items())),
                "by_category": dict(sorted(by_category.items())),
            }

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


# ---------------------------------------------------------------------------
# 4. Checkpoint Store
# ---------------------------------------------------------------------------


class CheckpointStore:
    """Persists completed source URLs for an in-flight run to enable --resume."""

    def __init__(self, checkpoint_path: str | Path = ROOT / "artifacts" / "etl_checkpoint.json") -> None:
        self.checkpoint_path = Path(checkpoint_path)
        self._lock = threading.RLock()
        self.run_id: str | None = None
        self.started_at: str | None = None
        self._completed: dict[str, str] = {}
        self.load()

    def load(self) -> dict[str, Any] | None:
        with self._lock:
            self.run_id = None
            self.started_at = None
            self._completed = {}
            if not self.checkpoint_path.exists():
                return None
            try:
                raw = json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                return None
            if not isinstance(raw, dict):
                return None
            self.run_id = str(raw["run_id"]) if raw.get("run_id") else None
            self.started_at = str(raw["started_at"]) if raw.get("started_at") else None
            results = raw.get("results")
            if isinstance(results, dict):
                for url, res in results.items():
                    if isinstance(url, str):
                        self._completed[url] = str(res)
            for url in raw.get("completed_urls") or ():
                if isinstance(url, str) and url not in self._completed:
                    self._completed[url] = "ok"
            return self.to_dict()

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "run_id": self.run_id,
                "started_at": self.started_at,
                "updated_at": _utc_now_iso(),
                "completed_urls": sorted(self._completed.keys()),
                "results": dict(sorted(self._completed.items())),
            }

    def save(self) -> Path:
        with self._lock:
            return atomic_write_json(self.checkpoint_path, self.to_dict())

    def start(self, run_id: str, *, resume: bool = False) -> str:
        with self._lock:
            if resume:
                self.load()
                if self.run_id or self._completed:
                    if not self.run_id:
                        self.run_id = str(run_id)
                        self.started_at = self.started_at or _utc_now_iso()
                        self.save()
                    return self.run_id
            self.run_id = str(run_id)
            self.started_at = _utc_now_iso()
            self._completed = {}
            self.save()
            return self.run_id

    def mark_completed(self, source_url: str, *, result: str = "ok", persist: bool = True) -> None:
        with self._lock:
            self._completed[str(source_url)] = str(result)
            if persist:
                self.save()

    def is_completed(self, source_url: str) -> bool:
        with self._lock:
            return str(source_url) in self._completed

    def completed_urls(self) -> set[str]:
        with self._lock:
            return set(self._completed.keys())

    def clear(self) -> bool:
        with self._lock:
            self.run_id = None
            self.started_at = None
            self._completed = {}
            existed = self.checkpoint_path.exists()
            try:
                self.checkpoint_path.unlink(missing_ok=True)
            except OSError:
                pass
            return existed


# ---------------------------------------------------------------------------
# 5. Concurrent ETL Engine
# ---------------------------------------------------------------------------


class ConcurrentETLEngine:
    """Thread-safe concurrent ETL engine with conditional HTTP caching, per-host
    rate limiting, circuit breaking, URL self-healing, DLQ, and checkpoint/resume.
    """

    def __init__(
        self,
        store: Store | Any = None,
        *,
        repo_root: str | Path = ROOT,
        max_workers: int = 6,
        max_per_host: int = 2,
        min_host_delay: float = 0.2,
        cache_path: str | Path | None = None,
        dlq_path: str | Path | None = None,
        checkpoint_path: str | Path | None = None,
        circuit_breaker: IssuerCircuitBreaker | None = None,
        collector_factory: Callable[..., Any] | None = None,
        rate_limiter: HostRateLimiter | None = None,
        retry_max_attempts: int = 2,
        sleep_fn: Callable[[float], Any] = time.sleep,
    ) -> None:
        self.store = store
        self.repo_root = Path(repo_root)
        self.max_workers = max(1, int(max_workers))
        self.max_per_host = max(1, int(max_per_host))
        self.min_host_delay = float(min_host_delay)
        self.retry_max_attempts = max(1, int(retry_max_attempts))
        self.sleep_fn = sleep_fn

        artifacts_dir = self.repo_root / "artifacts"
        self.issuers_config = self._load_issuers_config()
        self.cache = HTTPConditionalCache(
            cache_path if cache_path is not None else artifacts_dir / "http_cache.json"
        )
        self.dlq = DeadLetterQueue(
            dlq_path if dlq_path is not None else artifacts_dir / "dlq.json",
            issuers_config=self.issuers_config,
        )
        self.checkpoint = CheckpointStore(
            checkpoint_path if checkpoint_path is not None else artifacts_dir / "etl_checkpoint.json"
        )
        self.circuit_breaker = circuit_breaker if circuit_breaker is not None else IssuerCircuitBreaker()
        self.collector_factory = collector_factory
        self.rate_limiter = (
            rate_limiter
            if rate_limiter is not None
            else HostRateLimiter(
                max_per_host=self.max_per_host,
                min_delay_seconds=self.min_host_delay,
                sleep_fn=self.sleep_fn,
            )
        )

        self._cb_lock = threading.Lock()
        self._store_lock = threading.Lock()

    def _load_issuers_config(self) -> list[dict[str, Any]]:
        cfg_path = self.repo_root / "config" / "issuers.json"
        if not cfg_path.exists():
            return []
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, list) else []
        except (json.JSONDecodeError, OSError):
            return []

    def _make_collector(self, archive_dir: Path) -> Any:
        if self.collector_factory is None:
            return Collector(archive_dir)
        try:
            sig = inspect.signature(self.collector_factory)
            params = [
                p
                for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
            if has_varargs or len(params) >= 1:
                return self.collector_factory(archive_dir)
            return self.collector_factory()
        except (TypeError, ValueError):
            try:
                return self.collector_factory(archive_dir)
            except TypeError:
                return self.collector_factory()

    @staticmethod
    def _collector_fetch_conditional(
        collector: Any,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        known_content_hash: str | None = None,
    ) -> dict[str, Any]:
        if hasattr(collector, "fetch_conditional"):
            return collector.fetch_conditional(
                url,
                etag=etag,
                last_modified=last_modified,
                known_content_hash=known_content_hash,
            )
        t0 = time.perf_counter()
        lines, digest, kind = collector.fetch(url)
        fetch_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        archive_path = collector.archive_path(digest) if hasattr(collector, "archive_path") else None
        links = dict(getattr(collector, "links", {}) or {})
        if known_content_hash and digest == known_content_hash:
            return {
                "status": "unchanged_hash",
                "content_hash": digest,
                "etag": etag,
                "last_modified": last_modified,
                "archive_path": archive_path,
                "lines": None,
                "kind": kind,
                "fetch_ms": fetch_ms,
            }
        return {
            "status": "fetched",
            "lines": lines,
            "content_hash": digest,
            "kind": kind,
            "etag": None,
            "last_modified": None,
            "archive_path": archive_path,
            "links": links,
            "fetch_ms": fetch_ms,
            "parse_ms": 0.0,
        }

    def _allow_issuer(self, issuer: str) -> bool:
        with self._cb_lock:
            return self.circuit_breaker.allow_request(issuer)

    def _record_issuer_success(self, issuer: str) -> None:
        with self._cb_lock:
            self.circuit_breaker.record_success(issuer)

    def _record_issuer_failure(self, issuer: str, reason: str) -> None:
        with self._cb_lock:
            self.circuit_breaker.record_failure(issuer, reason=reason)

    def _fetch_with_guards(
        self,
        collector: Any,
        issuer: str,
        target_url: str,
        cached_entry: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        etag = cached_entry.get("etag") if cached_entry else None
        last_modified = cached_entry.get("last_modified") if cached_entry else None
        known_hash = cached_entry.get("content_hash") if cached_entry else None

        def _attempt() -> dict[str, Any]:
            with self.rate_limiter.slot(target_url):
                if not self._allow_issuer(issuer):
                    raise _CircuitOpenError("issuer circuit breaker open")
                return self._collector_fetch_conditional(
                    collector,
                    target_url,
                    etag=etag,
                    last_modified=last_modified,
                    known_content_hash=known_hash,
                )

        return retry_with_backoff(
            _attempt,
            max_attempts=self.retry_max_attempts,
            base_delay=0.1,
            max_delay=2.0,
            jitter=0.05,
            sleep_fn=self.sleep_fn,
        )

    def _fetch_auxiliary_doc(
        self,
        collector: Any,
        issuer: str,
        doc_url: str,
        shared_cache: dict[str, tuple[list[str], str, str]],
        shared_guard: threading.Lock,
        url_locks: dict[str, threading.Lock],
    ) -> tuple[list[str], str, str]:
        with shared_guard:
            existing = shared_cache.get(doc_url)
            if existing is not None:
                return existing
            url_lock = url_locks.get(doc_url)
            if url_lock is None:
                url_lock = threading.Lock()
                url_locks[doc_url] = url_lock

        with url_lock:
            with shared_guard:
                existing = shared_cache.get(doc_url)
                if existing is not None:
                    return existing

            def _attempt() -> tuple[list[str], str, str]:
                with self.rate_limiter.slot(doc_url):
                    if not self._allow_issuer(issuer):
                        raise _CircuitOpenError("issuer circuit breaker open")
                    if hasattr(collector, "fetch_conditional"):
                        res = collector.fetch_conditional(doc_url)
                        return res["lines"], res["content_hash"], res["kind"]
                    return collector.fetch(doc_url)

            result = retry_with_backoff(
                _attempt,
                max_attempts=self.retry_max_attempts,
                base_delay=0.1,
                max_delay=2.0,
                jitter=0.05,
                sleep_fn=self.sleep_fn,
            )
            with shared_guard:
                shared_cache[doc_url] = result
            return result

    def _process_product_worker(
        self,
        source: dict[str, Any],
        *,
        auto_heal_urls: bool,
        get_collector: Callable[[], Any],
        fee_schedules: dict[str, tuple[list[str], str, str]],
        fee_guard: threading.Lock,
        fee_url_locks: dict[str, threading.Lock],
    ) -> dict[str, Any]:
        issuer = str(source["issuer"])
        card_name = str(source["card_name"])
        original_url = str(source["source_url"])

        if not self._allow_issuer(issuer):
            return {
                "outcome": "circuit_open",
                "original_url": original_url,
                "source": source,
                "event": {
                    "card_name": card_name,
                    "issuer": issuer,
                    "source_url": original_url,
                    "result": "circuit_open",
                    "error": "issuer circuit breaker open",
                },
            }

        collector = get_collector()
        effective_source = dict(source)
        effective_url = original_url
        healed = False
        heal_strategy: str | None = None
        source_kind_override: str | None = None

        cached = self.cache.get(original_url)
        try:
            fetch_res = self._fetch_with_guards(collector, issuer, original_url, cached)
        except _CircuitOpenError:
            return {
                "outcome": "circuit_open",
                "original_url": original_url,
                "source": source,
                "event": {
                    "card_name": card_name,
                    "issuer": issuer,
                    "source_url": original_url,
                    "result": "circuit_open",
                    "error": "issuer circuit breaker open",
                },
            }
        except Exception as primary_exc:
            failure_category = classify_failure({"source_url": original_url, "error": primary_exc})
            fetch_res = None

            if auto_heal_urls:
                probed_results: dict[str, dict[str, Any]] = {}

                def _probe_candidate(candidate_url: str) -> bool:
                    try:
                        cand_cached = self.cache.get(candidate_url)
                        probed_results[candidate_url] = self._fetch_with_guards(
                            collector, issuer, candidate_url, cand_cached
                        )
                        return True
                    except Exception:
                        return False

                heal_outcome = heal_broken_url(
                    source,
                    {"source_url": original_url, "error": primary_exc},
                    probe_fn=_probe_candidate,
                    issuers_config=self.issuers_config,
                )
                if heal_outcome.get("healed") and heal_outcome.get("new_url") in probed_results:
                    new_url = str(heal_outcome["new_url"])
                    fetch_res = probed_results[new_url]
                    healed = True
                    heal_strategy = str(heal_outcome.get("strategy") or "")
                    effective_url = new_url
                    effective_source["source_url"] = new_url
                    effective_source["official_url"] = source.get("official_url") or original_url
                    if heal_strategy == "official_document_fallback":
                        source_kind_override = "official_document_fallback"

            if fetch_res is None:
                self._record_issuer_failure(issuer, reason=f"{failure_category}: {primary_exc}")
                offline_suggestion = heal_broken_url(
                    source,
                    {"source_url": original_url, "error": primary_exc},
                    probe_fn=None,
                    issuers_config=self.issuers_config,
                )
                return {
                    "outcome": "failed",
                    "original_url": original_url,
                    "source": source,
                    "error": primary_exc,
                    "failure_category": failure_category,
                    "heal_suggestion": offline_suggestion,
                    "event": {
                        "card_name": card_name,
                        "issuer": issuer,
                        "source_url": original_url,
                        "result": "failed",
                        "error": str(primary_exc),
                        "failure_category": failure_category,
                        "heal_suggestion": offline_suggestion,
                    },
                }

        # Fetch succeeded (304 / unchanged_hash / full fetch)
        self._record_issuer_success(issuer)
        status = fetch_res.get("status")
        fetch_ms = float(fetch_res.get("fetch_ms") or 0.0)
        parse_ms = float(fetch_res.get("parse_ms") or 0.0)
        stamp = catalog_now()

        if status in ("not_modified", "unchanged_hash"):
            eff_cached = self.cache.get(effective_url) if healed else cached
            event: dict[str, Any] = {
                "card_name": card_name,
                "issuer": issuer,
                "source_url": effective_url,
                "result": status,
                "cache_status": status,
                "content_hash": fetch_res.get("content_hash"),
                "archive_path": fetch_res.get("archive_path") or (eff_cached.get("archive_path") if eff_cached else None),
                "fetch_ms": fetch_ms,
                "issues": [],
            }
            if effective_source.get("official_url"):
                event["official_url"] = effective_source["official_url"]
            if healed:
                event["healed_from"] = original_url
                event["heal_strategy"] = heal_strategy
            return {
                "outcome": status,
                "original_url": original_url,
                "effective_url": effective_url,
                "source": effective_source,
                "healed": healed,
                "fetch_ms": fetch_ms,
                "parse_ms": 0.0,
                "stamp": stamp,
                "cache_update": {
                    "url": effective_url,
                    "etag": fetch_res.get("etag"),
                    "last_modified": fetch_res.get("last_modified"),
                    "content_hash": fetch_res.get("content_hash"),
                    "last_fetched_at": stamp,
                    "kind": fetch_res.get("kind"),
                    "archive_path": fetch_res.get("archive_path"),
                    "preserve_existing": True,
                },
                "event": event,
            }

        # Full fetch: parse, enrich, apply issuer rules, and validate (mirrors catalog.execute)
        try:
            lines = fetch_res["lines"]
            digest = fetch_res["content_hash"]
            fetched_kind = fetch_res["kind"]
            archive_path = fetch_res.get("archive_path")
            fetch_links = fetch_res.get("links")
            if fetch_links is None:
                fetch_links = dict(getattr(collector, "links", {}) or {})
            kind = source_kind_override or fetched_kind

            issues: list[str] = []
            payload, warnings = parse(lines)
            warnings.extend(enrich(payload, lines, effective_url, card_name=card_name))
            payload.update(fetch_links)
            if os.getenv("MFAPIS_FETCH_MITC") == "1" and payload.get("terms_links"):
                warnings.extend(enrich_from_terms_links(payload, collector))
            if effective_source.get("expected_hash") and effective_source["expected_hash"] != digest:
                payload["fallback_source_updated"] = dict(
                    previous_hash=effective_source["expected_hash"],
                    current_hash=digest,
                )

            fee_schedule_doc = None
            if effective_source.get("fee_schedule"):
                fee_url = effective_source["fee_schedule"]
                if fee_url == effective_url:
                    with fee_guard:
                        fee_schedules[fee_url] = (lines, digest, fetched_kind)
                    fee_lines, fee_hash, fee_kind = lines, digest, fetched_kind
                else:
                    fee_lines, fee_hash, fee_kind = self._fetch_auxiliary_doc(
                        collector, issuer, fee_url, fee_schedules, fee_guard, fee_url_locks
                    )
                fee_schedule_doc = (fee_lines, fee_url, fee_hash, fee_kind)

            terms_lines, terms_url = None, effective_source.get("terms_url")
            if terms_url:
                terms_lines, terms_hash, terms_kind = self._fetch_auxiliary_doc(
                    collector, issuer, terms_url, fee_schedules, fee_guard, fee_url_locks
                )
                payload["terms"] = dict(
                    source_url=terms_url,
                    content_hash=terms_hash,
                    source_type=terms_kind,
                )
            elif fetched_kind == "pdf":
                terms_lines = lines
                terms_url = effective_url
                payload["terms"] = dict(
                    source_url=terms_url,
                    content_hash=digest,
                    source_type="pdf",
                )

            rule = rules_for(issuer)
            warnings = rule.apply(
                payload,
                lines,
                source=effective_source,
                warnings=warnings,
                terms_lines=terms_lines,
                terms_url=terms_url,
                fee_schedule=fee_schedule_doc,
                sample=False,
            )

            tokens = re.findall(r"[a-z0-9]+", card_name.lower())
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
        except Exception as parse_exc:
            failure_category = classify_failure({"source_url": effective_url, "error": parse_exc})
            self._record_issuer_failure(issuer, reason=f"{failure_category}: {parse_exc}")
            offline_suggestion = heal_broken_url(
                source,
                {"source_url": original_url, "error": parse_exc},
                probe_fn=None,
                issuers_config=self.issuers_config,
            )
            return {
                "outcome": "failed",
                "original_url": original_url,
                "source": source,
                "error": parse_exc,
                "failure_category": failure_category,
                "heal_suggestion": offline_suggestion,
                "event": {
                    "card_name": card_name,
                    "issuer": issuer,
                    "source_url": effective_url,
                    "result": "failed",
                    "error": str(parse_exc),
                    "failure_category": failure_category,
                    "heal_suggestion": offline_suggestion,
                },
            }

        event = {
            "card_name": card_name,
            "issuer": issuer,
            "source_url": effective_url,
            "cache_status": "fetched",
            "content_hash": digest,
            "archive_path": archive_path,
            "fetch_ms": fetch_ms,
            "parse_ms": parse_ms,
            "issues": issues,
        }
        if effective_source.get("official_url"):
            event["official_url"] = effective_source["official_url"]
        if healed:
            event["healed_from"] = original_url
            event["heal_strategy"] = heal_strategy

        return {
            "outcome": "fetched",
            "original_url": original_url,
            "effective_url": effective_url,
            "source": effective_source,
            "payload": payload,
            "issues": issues,
            "digest": digest,
            "kind": kind,
            "stamp": stamp,
            "archive_path": archive_path,
            "healed": healed,
            "fetch_ms": fetch_ms,
            "parse_ms": parse_ms,
            "cache_update": {
                "url": effective_url,
                "etag": fetch_res.get("etag"),
                "last_modified": fetch_res.get("last_modified"),
                "content_hash": digest,
                "last_fetched_at": stamp,
                "kind": fetched_kind,
                "archive_path": archive_path,
                "preserve_existing": False,
            },
            "event": event,
        }

    def _observe_locked(
        self,
        source: dict[str, Any],
        payload: dict[str, Any],
        issues: list[str],
        digest: str,
        kind: str,
        stamp: str,
        *,
        archive_path: str | None,
        run_id: str,
    ) -> str:
        with self._store_lock:
            return self.store.observe(
                source,
                payload,
                issues,
                digest,
                kind,
                stamp,
                archive_path=archive_path,
                run_id=run_id,
            )

    def _touch_last_fetched_locked(self, issuer: str, card_name: str, stamp: str) -> None:
        if self.store is None:
            return
        if not (hasattr(self.store, "transaction") and hasattr(self.store, "sql")):
            return
        card_id = identity(issuer + "/" + card_name)
        with self._store_lock:
            with self.store.transaction():
                self.store.sql(
                    "UPDATE mf_cards SET last_fetched_at=? WHERE card_id=?",
                    (stamp, card_id),
                )

    def _resolve_target_products(
        self,
        products: list[dict[str, Any]] | None,
        *,
        replay_dlq: bool,
    ) -> list[dict[str, Any]]:
        product_list = [dict(p) for p in (products or [])]
        if not replay_dlq:
            return product_list
        by_url = {
            str(p.get("source_url") or "").strip(): p
            for p in product_list
            if str(p.get("source_url") or "").strip()
        }
        replayed: list[dict[str, Any]] = []
        for entry in self.dlq.list_entries():
            url = str(entry.get("source_url") or "").strip()
            if url in by_url:
                replayed.append(dict(by_url[url]))
            elif isinstance(entry.get("product"), dict):
                replayed.append(dict(entry["product"]))
            else:
                replayed.append(
                    {
                        "issuer": entry.get("issuer"),
                        "card_name": entry.get("card_name"),
                        "source_url": url,
                    }
                )
        return replayed

    def run(
        self,
        products: list[dict[str, Any]] | None,
        output_dir: str | Path | None = None,
        *,
        resume: bool = False,
        replay_dlq: bool = False,
        dry_run: bool = False,
        auto_heal_urls: bool = True,
    ) -> dict[str, Any]:
        out_path = Path(output_dir) if output_dir is not None else self.repo_root / "artifacts"
        run_t0 = time.perf_counter()
        started_at = catalog_now()
        target_products = self._resolve_target_products(products, replay_dlq=replay_dlq)

        if dry_run:
            run_id = str(uuid.uuid4())
            if resume:
                self.checkpoint.load()
                if self.checkpoint.run_id:
                    run_id = self.checkpoint.run_id
            already_completed = self.checkpoint.completed_urls() if resume else set()
        else:
            out_path.mkdir(parents=True, exist_ok=True)
            run_id = self.checkpoint.start(str(uuid.uuid4()), resume=resume)
            already_completed = self.checkpoint.completed_urls() if resume else set()

        ordered_events: list[dict[str, Any] | None] = [None] * len(target_products)
        seen_keys: set[str] = set()
        work_items: list[tuple[int, dict[str, Any]]] = []

        cache_hits_304 = 0
        cache_hits_hash = 0
        fetched_full = 0
        circuit_skipped = 0
        checkpoint_skipped = 0
        healed_urls = 0
        dlq_enqueued = 0
        dlq_resolved = 0
        fetch_latencies_ms: list[float] = []
        parse_latencies_ms: list[float] = []

        for idx, source in enumerate(target_products):
            card_name = source.get("card_name")
            issuer = source.get("issuer")
            source_url = source.get("source_url")
            base_event: dict[str, Any] = {
                "card_name": card_name,
                "issuer": issuer,
                "source_url": source_url,
            }
            if source.get("official_url"):
                base_event["official_url"] = source["official_url"]

            if not all((card_name, issuer, source_url)) or not str(source_url).startswith("https://"):
                base_event.update(
                    result="failed",
                    error="missing identity or official HTTPS source URL",
                )
                ordered_events[idx] = base_event
                continue

            key = identity(str(issuer) + "/" + str(card_name))
            if key in seen_keys:
                base_event.update(result="failed", error="duplicate product in manifest")
                ordered_events[idx] = base_event
                continue
            seen_keys.add(key)

            if resume and str(source_url) in already_completed:
                base_event["result"] = "skipped_checkpoint"
                ordered_events[idx] = base_event
                checkpoint_skipped += 1
                continue

            if dry_run:
                if not self._allow_issuer(str(issuer)):
                    base_event.update(result="circuit_open", error="issuer circuit breaker open")
                    circuit_skipped += 1
                else:
                    base_event["result"] = "dry_run"
                ordered_events[idx] = base_event
                continue

            work_items.append((idx, source))

        if not dry_run and work_items:
            archive_dir = out_path / "raw"
            thread_local = threading.local()

            def _get_worker_collector() -> Any:
                coll = getattr(thread_local, "collector", None)
                if coll is None:
                    coll = self._make_collector(archive_dir)
                    thread_local.collector = coll
                return coll

            fee_schedules: dict[str, tuple[list[str], str, str]] = {}
            fee_guard = threading.Lock()
            fee_url_locks: dict[str, threading.Lock] = {}

            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                future_map = {
                    pool.submit(
                        self._process_product_worker,
                        source,
                        auto_heal_urls=auto_heal_urls,
                        get_collector=_get_worker_collector,
                        fee_schedules=fee_schedules,
                        fee_guard=fee_guard,
                        fee_url_locks=fee_url_locks,
                    ): idx
                    for idx, source in work_items
                }

                for future in as_completed(future_map):
                    idx = future_map[future]
                    item_result = future.result()
                    outcome = item_result["outcome"]
                    event = item_result["event"]
                    original_url = item_result["original_url"]

                    if outcome == "circuit_open":
                        circuit_skipped += 1
                        ordered_events[idx] = event
                        continue

                    if outcome == "failed":
                        self.dlq.enqueue(
                            item_result["source"],
                            item_result["error"],
                            failure_category=item_result["failure_category"],
                            heal_suggestion=item_result["heal_suggestion"],
                            persist=False,
                        )
                        dlq_enqueued += 1
                        ordered_events[idx] = event
                        continue

                    if item_result.get("healed"):
                        healed_urls += 1

                    fetch_latencies_ms.append(float(item_result.get("fetch_ms") or 0.0))
                    if outcome == "fetched":
                        parse_latencies_ms.append(float(item_result.get("parse_ms") or 0.0))

                    cache_upd = item_result.get("cache_update")
                    if cache_upd:
                        self.cache.put(**cache_upd, persist=False)

                    if outcome == "not_modified":
                        cache_hits_304 += 1
                        self._touch_last_fetched_locked(
                            str(item_result["source"]["issuer"]),
                            str(item_result["source"]["card_name"]),
                            item_result["stamp"],
                        )
                    elif outcome == "unchanged_hash":
                        cache_hits_hash += 1
                        self._touch_last_fetched_locked(
                            str(item_result["source"]["issuer"]),
                            str(item_result["source"]["card_name"]),
                            item_result["stamp"],
                        )
                    elif outcome == "fetched":
                        fetched_full += 1
                        if self.store is not None:
                            try:
                                observe_res = self._observe_locked(
                                    item_result["source"],
                                    item_result["payload"],
                                    item_result["issues"],
                                    item_result["digest"],
                                    item_result["kind"],
                                    item_result["stamp"],
                                    archive_path=item_result["archive_path"],
                                    run_id=run_id,
                                )
                                event["result"] = observe_res
                                event["issues"] = item_result["issues"]
                            except Exception as db_exc:
                                failure_category = classify_failure(db_exc)
                                self.dlq.enqueue(
                                    item_result["source"],
                                    db_exc,
                                    failure_category=failure_category,
                                    persist=False,
                                )
                                dlq_enqueued += 1
                                event.update(
                                    result="failed",
                                    error=str(db_exc),
                                    failure_category=failure_category,
                                )
                                ordered_events[idx] = event
                                continue
                        else:
                            event["result"] = "fetched"

                    # Resolve DLQ entry if this product was previously dead-lettered
                    resolved_orig = self.dlq.resolve(original_url, persist=False)
                    eff_url = item_result.get("effective_url")
                    resolved_eff = (
                        self.dlq.resolve(eff_url, persist=False)
                        if eff_url and eff_url != original_url
                        else False
                    )
                    if resolved_orig or resolved_eff:
                        dlq_resolved += 1

                    self.checkpoint.mark_completed(original_url, result=str(event["result"]), persist=True)
                    ordered_events[idx] = event

        events = [e for e in ordered_events if e is not None]
        elapsed_seconds = max(time.perf_counter() - run_t0, 1e-6)
        finished_at = catalog_now()

        telemetry = {
            "total_products": len(target_products),
            "processed": len(events),
            "cache_hits_304": cache_hits_304,
            "cache_hits_hash": cache_hits_hash,
            "fetched_full": fetched_full,
            "circuit_skipped": circuit_skipped,
            "checkpoint_skipped": checkpoint_skipped,
            "healed_urls": healed_urls,
            "dlq_enqueued": dlq_enqueued,
            "dlq_resolved": dlq_resolved,
            "p50_fetch_ms": _percentile(fetch_latencies_ms, 50),
            "p95_fetch_ms": _percentile(fetch_latencies_ms, 95),
            "p50_parse_ms": _percentile(parse_latencies_ms, 50),
            "p95_parse_ms": _percentile(parse_latencies_ms, 95),
            "elapsed_seconds": round(elapsed_seconds, 4),
            "throughput_cards_per_sec": round(len(events) / elapsed_seconds, 3) if events else 0.0,
        }

        mode = "dry_run" if dry_run else ("replay_dlq" if replay_dlq else "concurrent_live")
        run_report = {
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "mode": mode,
            "dry_run": dry_run,
            "resume": resume,
            "replay_dlq": replay_dlq,
            "max_workers": self.max_workers,
            "max_per_host": self.max_per_host,
            "counts": dict(Counter(e["result"] for e in events)),
            "telemetry": telemetry,
            "dlq_summary": self.dlq.summary(),
            "circuit_breaker": self.circuit_breaker.get_status(),
            "events": events,
        }

        if not dry_run:
            self.cache.save()
            self.dlq.save()
            self.checkpoint.clear()
            if self.store is not None and hasattr(self.store, "transaction") and hasattr(self.store, "sql"):
                with self._store_lock:
                    with self.store.transaction():
                        self.store.sql("INSERT INTO mf_runs VALUES (?,?,?)", (run_id, started_at, encode(run_report)))
                    export_snapshot(self.store, out_path, run_report["counts"])
            atomic_write_json(out_path / f"{run_id}.json", run_report)
            atomic_write_json(out_path / "engine_run_report.json", run_report)

        return run_report


# ---------------------------------------------------------------------------
# 6. CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipeline.engine",
        description="Concurrent Credit Card ETL Engine with HTTP cache, DLQ, and checkpoint/resume.",
    )
    parser.add_argument("--workers", type=int, default=6, help="Concurrent worker threads (default: 6)")
    parser.add_argument("--max-per-host", type=int, default=2, help="Max concurrent requests per bank host (default: 2)")
    parser.add_argument("--min-host-delay", type=float, default=0.2, help="Polite delay between requests to same host (s)")
    parser.add_argument(
        "--products",
        type=Path,
        default=ROOT / "config" / "products.json",
        help="Path to products manifest JSON",
    )
    parser.add_argument(
        "--sqlite",
        default=None,
        help="SQLite database path; defaults to PostgreSQL via DATABASE_URL for live runs",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "artifacts",
        help="Output artifacts directory (default: artifacts)",
    )
    parser.add_argument("--resume", action="store_true", help="Resume from existing checkpoint file")
    parser.add_argument("--replay-dlq", action="store_true", help="Replay only products currently in the DLQ")
    parser.add_argument("--dry-run", action="store_true", help="Plan execution without network or database writes")
    parser.add_argument("--dlq-status", action="store_true", help="Display Dead-Letter Queue status and exit")
    parser.add_argument("--no-auto-heal", action="store_true", help="Disable automatic URL self-healing on failure")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv(override=False)
    parser = build_parser()
    args = parser.parse_args(argv)

    out_dir = Path(args.output)
    cache_path = out_dir / "http_cache.json"
    dlq_path = out_dir / "dlq.json"
    checkpoint_path = out_dir / "etl_checkpoint.json"

    if args.dlq_status:
        dlq = DeadLetterQueue(dlq_path)
        payload = {
            "dlq_path": str(dlq_path),
            "summary": dlq.summary(),
            "entries": dlq.list_entries(),
        }
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            s = payload["summary"]
            print(f"DLQ total: {s['total']} | by_issuer={s['by_issuer']} | by_category={s['by_category']}")
        return 0

    products: list[dict[str, Any]] = []
    if args.products and Path(args.products).exists():
        products = json.loads(Path(args.products).read_text(encoding="utf-8"))
    elif not args.replay_dlq:
        parser.error(f"products manifest not found: {args.products}")

    if args.dry_run:
        engine = ConcurrentETLEngine(
            store=None,
            repo_root=ROOT,
            max_workers=args.workers,
            max_per_host=args.max_per_host,
            min_host_delay=args.min_host_delay,
            cache_path=cache_path,
            dlq_path=dlq_path,
            checkpoint_path=checkpoint_path,
        )
        report = engine.run(
            products,
            output_dir=out_dir,
            resume=args.resume,
            replay_dlq=args.replay_dlq,
            dry_run=True,
            auto_heal_urls=not args.no_auto_heal,
        )
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(f"Dry run planned {report['telemetry']['processed']} products: {report['counts']}")
        return 0

    store = Store(args.sqlite)
    try:
        engine = ConcurrentETLEngine(
            store=store,
            repo_root=ROOT,
            max_workers=args.workers,
            max_per_host=args.max_per_host,
            min_host_delay=args.min_host_delay,
            cache_path=cache_path,
            dlq_path=dlq_path,
            checkpoint_path=checkpoint_path,
        )
        if args.json:
            with redirect_stdout(sys.stderr):
                report = engine.run(
                    products,
                    output_dir=out_dir,
                    resume=args.resume,
                    replay_dlq=args.replay_dlq,
                    dry_run=False,
                    auto_heal_urls=not args.no_auto_heal,
                )
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            report = engine.run(
                products,
                output_dir=out_dir,
                resume=args.resume,
                replay_dlq=args.replay_dlq,
                dry_run=False,
                auto_heal_urls=not args.no_auto_heal,
            )
            print(json.dumps({"counts": report["counts"], "telemetry": report["telemetry"]}))
        return int(bool(report["counts"].get("failed")))
    finally:
        store.db.close()


if __name__ == "__main__":
    raise SystemExit(main())
