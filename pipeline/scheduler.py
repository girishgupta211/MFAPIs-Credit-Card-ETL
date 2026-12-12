"""Production ETL scheduler with cron expression parser, atomic lock management,
retry/backoff, non-regression rollback protection, and auto-heal integration.

Uses only the Python standard library plus existing repository modules.

CLI usage:
  python -m pipeline.scheduler --status [--json]
  python -m pipeline.scheduler --run-now <job_name|all> [--dry-run] [--no-cascade] [--json]
  python -m pipeline.scheduler --check-health [--dry-run] [--json]
  python -m pipeline.scheduler --daemon [--tick-seconds N] [--max-ticks N] [--dry-run]
"""

from __future__ import annotations

import argparse
import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
import inspect
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pipeline.auto_heal import (
    AutoHealer,
    IssuerCircuitBreaker,
    atomic_write_json,
    check_non_regression,
    heal_stale_lock,
    retry_with_backoff,
)


logger = logging.getLogger(__name__)

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
MAX_RECENT_RUNS = 50
VALID_STATUSES = frozenset({"ok", "healed", "degraded_rolled_back", "failed", "skipped_dry_run"})

CRON_MACROS: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_timezone(tz_name: str | None) -> tzinfo:
    """Resolve an IANA timezone name with safe fallback when tzdata is absent."""
    name = (tz_name or "Asia/Kolkata").strip() or "Asia/Kolkata"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        if name.casefold() in {"asia/kolkata", "asia/calcutta", "ist"}:
            return timezone(timedelta(hours=5, minutes=30), name="IST")
        return timezone.utc


def _call_with_supported_kwargs(fn: Callable[..., Any], **kwargs: Any) -> Any:
    """Invoke ``fn`` passing only the keyword arguments it declares (or all if **kwargs)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if has_var_kw:
        return fn(**kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return fn(**filtered)


def _is_regression_ok(result: Any) -> bool:
    """Interpret the return payload of ``check_non_regression`` defensively."""
    if not isinstance(result, dict):
        return bool(result)
    for positive_key in ("ok", "passed", "allowed", "accepted"):
        if positive_key in result:
            return bool(result[positive_key])
    for negative_key in ("regression", "regressed", "rolled_back", "blocked"):
        if negative_key in result:
            return not bool(result[negative_key])
    status = str(result.get("status") or "").strip().lower()
    if status in {"ok", "pass", "passed", "accepted"}:
        return True
    if status in {"regression", "regressed", "blocked", "rolled_back", "failed", "fail"}:
        return False
    return True


def _health_report_status(report: Any) -> str:
    """Map an AutoHealer health/artifact report dict to a scheduler job status."""
    if not isinstance(report, dict):
        return "ok"
    raw_status = str(report.get("status") or "").strip().lower()
    if raw_status == "healed" or bool(report.get("healed")):
        return "healed"
    repairs = (
        report.get("repairs_applied")
        or report.get("actions")
        or report.get("actions_taken")
        or report.get("repaired")
    )
    if isinstance(repairs, list) and len(repairs) > 0:
        return "healed"
    if raw_status in {"failed", "error", "critical"}:
        return "failed"
    return "ok"


# ---------------------------------------------------------------------------
# CronSchedule
# ---------------------------------------------------------------------------


def _parse_cron_field(
    raw: str,
    min_val: int,
    max_val: int,
    *,
    field_name: str,
    allow_seven_as_zero: bool = False,
) -> frozenset[int]:
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"Empty cron field for {field_name}")

    values: set[int] = set()
    parts = raw.split(",")
    for part in parts:
        if not part:
            raise ValueError(f"Invalid empty list item in {field_name}: {raw!r}")

        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2:
                raise ValueError(f"Invalid step syntax in {field_name}: {part!r}")
            base, step_str = pieces
            if not step_str.isdigit():
                raise ValueError(f"Invalid step value in {field_name}: {part!r}")
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Step must be >= 1 in {field_name}: {part!r}")

            if base == "*":
                start = min_val
                end = 6 if allow_seven_as_zero else max_val
            elif "-" in base:
                bounds = base.split("-")
                if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                    raise ValueError(f"Invalid range in {field_name}: {part!r}")
                start, end = int(bounds[0]), int(bounds[1])
                if start < min_val or end > max_val or start > end:
                    raise ValueError(
                        f"Range out of bounds ({min_val}-{max_val}) in {field_name}: {part!r}"
                    )
            else:
                raise ValueError(
                    f"Stepped base must be '*' or 'a-b' in {field_name}: {part!r}"
                )
            values.update(range(start, end + 1, step))
        elif part == "*":
            end = 6 if allow_seven_as_zero else max_val
            values.update(range(min_val, end + 1))
        elif "-" in part:
            bounds = part.split("-")
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise ValueError(f"Invalid range in {field_name}: {part!r}")
            start, end = int(bounds[0]), int(bounds[1])
            if start < min_val or end > max_val or start > end:
                raise ValueError(
                    f"Range out of bounds ({min_val}-{max_val}) in {field_name}: {part!r}"
                )
            values.update(range(start, end + 1))
        else:
            if not part.isdigit():
                raise ValueError(f"Invalid value in {field_name}: {part!r}")
            val = int(part)
            if val < min_val or val > max_val:
                raise ValueError(
                    f"Value {val} out of bounds ({min_val}-{max_val}) in {field_name}: {part!r}"
                )
            values.add(val)

    if allow_seven_as_zero and 7 in values:
        values.discard(7)
        values.add(0)

    if not values:
        raise ValueError(f"Cron field {field_name} produced no valid values: {raw!r}")
    return frozenset(values)


class CronSchedule:
    """Standard 5-field cron schedule (minute hour dom month dow) with macro support."""

    def __init__(self, expression: str) -> None:
        if not isinstance(expression, str) or not expression.strip():
            raise ValueError("Cron expression must be a non-empty string")
        cleaned = expression.strip()
        self.expression = cleaned

        if cleaned.startswith("@"):
            macro_key = cleaned.lower()
            if macro_key not in CRON_MACROS:
                raise ValueError(f"Unsupported cron macro: {cleaned!r}")
            expanded = CRON_MACROS[macro_key]
        else:
            expanded = cleaned

        fields = expanded.split()
        if len(fields) != 5:
            raise ValueError(
                f"Cron expression must have exactly 5 fields (got {len(fields)}): {cleaned!r}"
            )

        self.expanded = " ".join(fields)
        min_raw, hour_raw, dom_raw, month_raw, dow_raw = fields

        self.minutes = _parse_cron_field(min_raw, 0, 59, field_name="minute")
        self.hours = _parse_cron_field(hour_raw, 0, 23, field_name="hour")
        self.doms = _parse_cron_field(dom_raw, 1, 31, field_name="dom")
        self.months = _parse_cron_field(month_raw, 1, 12, field_name="month")
        self.dows = _parse_cron_field(
            dow_raw, 0, 7, field_name="dow", allow_seven_as_zero=True
        )

        self._dom_wild = dom_raw == "*"
        self._dow_wild = dow_raw == "*"

        self._sorted_minutes = tuple(sorted(self.minutes))
        self._sorted_hours = tuple(sorted(self.hours))
        self._sorted_months = tuple(sorted(self.months))

    def _day_matches(self, year: int, month: int, day: int) -> bool:
        if self._dom_wild and self._dow_wild:
            return True
        dom_ok = day in self.doms
        cron_dow = (date(year, month, day).weekday() + 1) % 7
        dow_ok = cron_dow in self.dows
        if self._dom_wild:
            return dow_ok
        if self._dow_wild:
            return dom_ok
        # Standard Vixie cron: if both DOM and DOW are restricted, match when either matches.
        return dom_ok or dow_ok

    def matches(self, dt: datetime) -> bool:
        """Return True if ``dt`` matches this cron schedule at minute granularity."""
        if not isinstance(dt, datetime):
            raise TypeError(f"Expected datetime, got {type(dt).__name__}")
        return (
            dt.month in self.months
            and dt.hour in self.hours
            and dt.minute in self.minutes
            and self._day_matches(dt.year, dt.month, dt.day)
        )

    def _advance_month(self, year: int, month: int) -> tuple[int, int]:
        for m in self._sorted_months:
            if m > month:
                return year, m
        return year + 1, self._sorted_months[0]

    def next_run(self, after: datetime) -> datetime:
        """Return the earliest datetime strictly after ``after`` matching this schedule."""
        if not isinstance(after, datetime):
            raise TypeError(f"Expected datetime, got {type(after).__name__}")

        candidate = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        year = candidate.year
        month = candidate.month
        day = candidate.day
        hour = candidate.hour
        minute = candidate.minute
        max_year = year + 400

        while year <= max_year:
            # 1. Jump directly to next valid month if current month doesn't match.
            if month not in self.months:
                year, month = self._advance_month(year, month)
                day = 1
                hour = self._sorted_hours[0]
                minute = self._sorted_minutes[0]
                continue

            # 2. Scan remaining days in the current month (at most 31 checks).
            days_in_month = calendar.monthrange(year, month)[1]
            matched_day: int | None = None
            for d in range(day, days_in_month + 1):
                if self._day_matches(year, month, d):
                    matched_day = d
                    break

            if matched_day is None:
                year, month = self._advance_month(year, month)
                day = 1
                hour = self._sorted_hours[0]
                minute = self._sorted_minutes[0]
                continue

            if matched_day != day:
                day = matched_day
                hour = self._sorted_hours[0]
                minute = self._sorted_minutes[0]

            # 3. Jump directly to next valid hour if current hour doesn't match.
            if hour not in self.hours:
                next_hour = next((h for h in self._sorted_hours if h > hour), None)
                if next_hour is not None:
                    hour = next_hour
                    minute = self._sorted_minutes[0]
                else:
                    if day < days_in_month:
                        day += 1
                    else:
                        year, month = self._advance_month(year, month)
                        day = 1
                    hour = self._sorted_hours[0]
                    minute = self._sorted_minutes[0]
                continue

            # 4. Jump directly to next valid minute if current minute doesn't match.
            if minute not in self.minutes:
                next_min = next((mi for mi in self._sorted_minutes if mi > minute), None)
                if next_min is not None:
                    minute = next_min
                else:
                    next_hour = next((h for h in self._sorted_hours if h > hour), None)
                    if next_hour is not None:
                        hour = next_hour
                        minute = self._sorted_minutes[0]
                    else:
                        if day < days_in_month:
                            day += 1
                        else:
                            year, month = self._advance_month(year, month)
                            day = 1
                        hour = self._sorted_hours[0]
                        minute = self._sorted_minutes[0]
                continue

            return datetime(year, month, day, hour, minute, 0, 0, tzinfo=after.tzinfo)

        raise ValueError(f"Cron expression {self.expression!r} has no valid next run time")

    def __repr__(self) -> str:
        return f"CronSchedule({self.expression!r})"

    def __str__(self) -> str:
        return self.expression


# ---------------------------------------------------------------------------
# LockManager
# ---------------------------------------------------------------------------


class LockAcquisitionError(RuntimeError):
    """Raised when an exclusive scheduler lock is already held by a live process."""


def inspect_lock(lock_path: str | Path) -> dict[str, Any]:
    """Return read-only metadata describing the current lockfile state."""
    path = Path(lock_path)
    if not path.exists():
        return {"path": str(path), "locked": False, "pid": None, "created_at": None, "job": None}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "path": str(path),
                "locked": True,
                "pid": raw.get("pid"),
                "created_at": raw.get("created_at"),
                "job": raw.get("job"),
            }
    except Exception:
        pass
    return {
        "path": str(path),
        "locked": True,
        "pid": None,
        "created_at": None,
        "job": None,
        "corrupted": True,
    }


class LockManager:
    """Atomic file-based exclusive lock with automatic stale-lock healing."""

    def __init__(
        self,
        lock_path: str | Path,
        max_age_seconds: int = 7200,
        job_name: str = "scheduler",
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> None:
        self.lock_path = Path(lock_path)
        self.max_age_seconds = int(max_age_seconds)
        self.job_name = str(job_name)
        self.pid_alive_fn = pid_alive_fn
        self._acquired = False
        self.payload: dict[str, Any] | None = None
        self.last_heal_result: dict[str, Any] | None = None

    def acquire(self) -> LockManager:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.last_heal_result = heal_stale_lock(
            self.lock_path,
            max_age_seconds=self.max_age_seconds,
            pid_alive_fn=self.pid_alive_fn,
        )

        payload = {
            "pid": os.getpid(),
            "created_at": _utc_now_iso(),
            "job": self.job_name,
        }
        try:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError as exc:
            holder = inspect_lock(self.lock_path)
            raise LockAcquisitionError(
                f"Lock already held at {self.lock_path} "
                f"(pid={holder.get('pid')}, job={holder.get('job')}, created_at={holder.get('created_at')})"
            ) from exc

        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            raise

        self.payload = payload
        self._acquired = True
        return self

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            if self.lock_path.exists():
                try:
                    current = json.loads(self.lock_path.read_text(encoding="utf-8"))
                except Exception:
                    current = None
                if isinstance(current, dict) and current.get("pid") == os.getpid():
                    try:
                        self.lock_path.unlink()
                    except FileNotFoundError:
                        pass
        finally:
            self._acquired = False

    def __enter__(self) -> LockManager:
        return self.acquire()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self.release()
        return False


# ---------------------------------------------------------------------------
# JobConfig & ETLScheduler
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JobConfig:
    name: str
    description: str
    cron: str
    schedule: CronSchedule
    enabled: bool = True
    max_retries: int = 0
    retry_base_delay_seconds: float = 1.0
    depends_on: tuple[str, ...] = field(default_factory=tuple)
    triggers: tuple[str, ...] = field(default_factory=tuple)


class ETLScheduler:
    """Declarative production ETL scheduler with retries, rollback protection, and auto-heal."""

    def __init__(
        self,
        repo_root: str | Path = DEFAULT_REPO_ROOT,
        config_path: str | Path | None = None,
        state_path: str | Path | None = None,
        lock_path: str | Path | None = None,
        healer: Any = None,
        job_handlers: dict[str, Callable[..., Any]] | None = None,
        tz_name: str | None = None,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.config_path = (
            Path(config_path) if config_path is not None else self.repo_root / "config" / "schedule.json"
        )
        self.state_path = (
            Path(state_path)
            if state_path is not None
            else self.repo_root / "artifacts" / "scheduler_state.json"
        )
        self.lock_path = (
            Path(lock_path) if lock_path is not None else self.repo_root / "artifacts" / "scheduler.lock"
        )
        self.backup_dir = self.repo_root / "artifacts" / "backups"
        self.sleep_fn = sleep_fn
        self.pid_alive_fn = pid_alive_fn

        self.config = self._load_config(self.config_path)
        self.tz_name = tz_name or str(self.config.get("timezone") or "Asia/Kolkata")
        self.tz = _resolve_timezone(self.tz_name)
        self.tick_seconds = float(self.config.get("tick_seconds", 30))
        self.lock_max_age_seconds = int(self.config.get("lock_max_age_seconds", 7200))
        self.stale_days_threshold = int(self.config.get("stale_days_threshold", 14))
        self.min_retention_ratio = float(self.config.get("min_retention_ratio", 0.70))
        self.circuit_breaker_cfg = dict(self.config.get("circuit_breaker") or {})
        self.jobs: dict[str, JobConfig] = self._parse_jobs(self.config.get("jobs") or [])

        self.healer = healer if healer is not None else self._build_default_healer()
        self._handlers: dict[str, Callable[..., Any]] = {
            "url_discovery": self._handle_url_discovery,
            "live_catalog_etl": self._handle_live_catalog_etl,
            "derived_artifacts": self._handle_derived_artifacts,
            "health_auto_heal": self._handle_health_auto_heal,
        }
        if job_handlers:
            self._handlers.update(job_handlers)

    @staticmethod
    def _load_config(path: Path) -> dict[str, Any]:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Schedule config must be a JSON object: {path}")
        return raw

    @staticmethod
    def _parse_jobs(raw_jobs: list[dict[str, Any]]) -> dict[str, JobConfig]:
        parsed: dict[str, JobConfig] = {}
        for item in raw_jobs:
            if not isinstance(item, dict):
                raise ValueError("Each job entry in schedule config must be a JSON object")
            name = str(item.get("name") or "").strip()
            if not name:
                raise ValueError("Job entry missing required non-empty 'name'")
            if name in parsed:
                raise ValueError(f"Duplicate job name in schedule config: {name!r}")
            cron_expr = str(item.get("cron") or "").strip()
            schedule = CronSchedule(cron_expr)
            parsed[name] = JobConfig(
                name=name,
                description=str(item.get("description") or "").strip(),
                cron=cron_expr,
                schedule=schedule,
                enabled=bool(item.get("enabled", True)),
                max_retries=max(0, int(item.get("max_retries", 0))),
                retry_base_delay_seconds=max(0.0, float(item.get("retry_base_delay_seconds", 1.0))),
                depends_on=tuple(str(d) for d in (item.get("depends_on") or []) if d),
                triggers=tuple(str(t) for t in (item.get("triggers") or []) if t),
            )
        return parsed

    def _build_default_healer(self) -> AutoHealer:
        cb = None
        if self.circuit_breaker_cfg:
            cb = IssuerCircuitBreaker(
                failure_threshold=int(self.circuit_breaker_cfg.get("failure_threshold", 3)),
                cooldown_seconds=float(self.circuit_breaker_cfg.get("cooldown_seconds", 1800)),
            )
        return AutoHealer(
            repo_root=self.repo_root,
            state_path=None,
            circuit_breaker=cb,
        )

    def _normalize_now(self, now: datetime | None) -> datetime:
        if now is None:
            return datetime.now(self.tz)
        if now.tzinfo is None:
            return now.replace(tzinfo=self.tz)
        return now.astimezone(self.tz)

    @staticmethod
    def _slot_key(dt: datetime) -> str:
        return dt.replace(second=0, microsecond=0).isoformat(timespec="minutes")

    # ------------------------------------------------------------------
    # Persistent State
    # ------------------------------------------------------------------

    def load_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {
            "version": 1,
            "updated_at": None,
            "jobs": {},
            "recent_runs": [],
        }
        if not self.state_path.exists():
            return default_state
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return default_state
            jobs = raw.get("jobs")
            recent = raw.get("recent_runs")
            return {
                "version": int(raw.get("version", 1)),
                "updated_at": raw.get("updated_at"),
                "jobs": dict(jobs) if isinstance(jobs, dict) else {},
                "recent_runs": list(recent)[-MAX_RECENT_RUNS:] if isinstance(recent, list) else [],
            }
        except Exception as exc:
            logger.warning("Failed to parse scheduler state %s; resetting: %s", self.state_path, exc)
            return default_state

    def save_state(self, state: dict[str, Any]) -> None:
        state["updated_at"] = _utc_now_iso()
        recent = list(state.get("recent_runs") or [])
        if len(recent) > MAX_RECENT_RUNS:
            state["recent_runs"] = recent[-MAX_RECENT_RUNS:]
        atomic_write_json(self.state_path, state)

    def _record_run(self, state: dict[str, Any], record: dict[str, Any]) -> None:
        job_name = record["job"]
        job_state = dict(state["jobs"].get(job_name) or {})
        prev_failures = int(job_state.get("consecutive_failures", 0))
        status = record["status"]

        if status in ("ok", "healed"):
            consecutive_failures = 0
            last_error = None
        elif status in ("failed", "degraded_rolled_back"):
            consecutive_failures = prev_failures + 1
            last_error = record.get("error") or (
                "non-regression rollback preserved previous catalog"
                if status == "degraded_rolled_back"
                else None
            )
        else:
            consecutive_failures = prev_failures
            last_error = job_state.get("last_error")

        job_state.update(
            {
                "last_run_at": record["started_at"],
                "last_finished_at": record["finished_at"],
                "last_status": status,
                "last_duration_ms": record["duration_ms"],
                "last_attempts": record["attempts"],
                "last_error": last_error,
                "last_trigger": record.get("trigger"),
                "consecutive_failures": consecutive_failures,
                "total_runs": int(job_state.get("total_runs", 0)) + 1,
            }
        )
        if record.get("scheduled_slot"):
            job_state["last_scheduled_slot"] = record["scheduled_slot"]

        state["jobs"][job_name] = job_state
        recent_entry = {k: v for k, v in record.items() if k != "triggered_runs"}
        state["recent_runs"].append(recent_entry)
        if len(state["recent_runs"]) > MAX_RECENT_RUNS:
            state["recent_runs"] = state["recent_runs"][-MAX_RECENT_RUNS:]
        self.save_state(state)

    # ------------------------------------------------------------------
    # Built-in Default Job Handlers
    # ------------------------------------------------------------------

    def _open_store(self) -> Any:
        try:
            from dotenv import load_dotenv

            load_dotenv(override=False)
        except ImportError:
            pass
        from pipeline.catalog import Store

        if os.environ.get("DATABASE_URL"):
            return Store()
        sqlite_path = self.repo_root / "live_catalog.sqlite"
        return Store(str(sqlite_path))

    def _handle_url_discovery(self, *, dry_run: bool = False) -> dict[str, Any]:
        from pipeline import discovery

        issuers_cfg = self.repo_root / "config" / "issuers.json"
        products_path = self.repo_root / "config" / "products.json"
        report_path = self.repo_root / "artifacts" / "discovery-report.json"

        argv = [
            "--issuers-config",
            str(issuers_cfg),
            "--products",
            str(products_path),
            "--report",
            str(report_path),
        ]
        if dry_run:
            argv.append("--dry-run")

        exit_code = discovery.cli(argv)
        report: dict[str, Any] = {}
        if report_path.exists():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except Exception:
                report = {}
        return {
            "status": "ok" if exit_code == 0 else "failed",
            "exit_code": exit_code,
            "dry_run": dry_run,
            "report": report,
        }

    def sync_live_catalog_with_rollback(
        self,
        *,
        live_combined_dir: str | Path | None = None,
        data_dir: str | Path | None = None,
        docs_data_dir: str | Path | None = None,
        min_retention_ratio: float | None = None,
    ) -> dict[str, Any]:
        """Enforce non-regression before syncing live/combined/cards.json to data & docs."""
        combined = Path(live_combined_dir) if live_combined_dir else self.repo_root / "live" / "combined"
        d_dir = Path(data_dir) if data_dir else self.repo_root / "data"
        dd_dir = Path(docs_data_dir) if docs_data_dir else self.repo_root / "docs" / "data"
        retention = (
            self.min_retention_ratio if min_retention_ratio is None else float(min_retention_ratio)
        )

        new_cards_path = combined / "cards.json"
        if not new_cards_path.exists():
            raise RuntimeError(f"Live ETL output missing: {new_cards_path}")

        new_cards = json.loads(new_cards_path.read_text(encoding="utf-8"))
        if not isinstance(new_cards, list):
            raise RuntimeError(f"Live ETL output is not a JSON list: {new_cards_path}")

        prev_cards_path = d_dir / "cards.json"
        previous_cards: list[dict[str, Any]] = []
        if prev_cards_path.exists():
            try:
                loaded_prev = json.loads(prev_cards_path.read_text(encoding="utf-8"))
                if isinstance(loaded_prev, list):
                    previous_cards = loaded_prev
            except Exception as exc:
                logger.warning("Previous data/cards.json unreadable (%s); treating as empty", exc)

        regression = check_non_regression(
            previous_cards,
            new_cards,
            min_retention_ratio=retention,
            min_absolute_cards=1,
        )
        if not _is_regression_ok(regression):
            logger.warning(
                "Non-regression guard blocked catalog sync (prev=%d, new=%d, ratio=%s); "
                "preserving last-known-good %s",
                len(previous_cards),
                len(new_cards),
                regression.get("retention_ratio"),
                prev_cards_path,
            )
            return {
                "status": "degraded_rolled_back",
                "synced": False,
                "previous_count": len(previous_cards),
                "new_count": len(new_cards),
                "non_regression": regression,
                "preserved_path": str(prev_cards_path),
            }

        # Preserve previous snapshot for changelog diffing and disaster recovery.
        if previous_cards:
            atomic_write_json(self.backup_dir / "cards.previous.json", previous_cards)
            atomic_write_json(self.backup_dir / "cards.json", previous_cards)

        # Atomically sync refreshed catalog to data/ and docs/data/.
        atomic_write_json(d_dir / "cards.json", new_cards)
        atomic_write_json(dd_dir / "cards.json", new_cards)

        synced_files = [str(d_dir / "cards.json"), str(dd_dir / "cards.json")]
        for extra_name, destinations in (
            ("quality.json", (d_dir / "quality.json", dd_dir / "quality.json")),
            ("field-gaps.json", (d_dir / "field-gaps.json",)),
        ):
            src = combined / extra_name
            if src.exists():
                payload = json.loads(src.read_text(encoding="utf-8"))
                for dest in destinations:
                    atomic_write_json(dest, payload)
                    synced_files.append(str(dest))

        return {
            "status": "ok",
            "synced": True,
            "previous_count": len(previous_cards),
            "new_count": len(new_cards),
            "non_regression": regression,
            "synced_files": synced_files,
        }

    def _handle_live_catalog_etl(self, *, dry_run: bool = False) -> dict[str, Any]:
        from pipeline.coverage import run_coverage

        products_path = self.repo_root / "config" / "products.json"
        products = json.loads(products_path.read_text(encoding="utf-8"))
        live_dir = self.repo_root / "live"

        store = self._open_store()
        try:
            coverage_exit = run_coverage(store, products=products, output_dir=live_dir)
        finally:
            try:
                store.db.close()
            except Exception:
                pass

        sync_result = self.sync_live_catalog_with_rollback(
            live_combined_dir=live_dir / "combined",
            data_dir=self.repo_root / "data",
            docs_data_dir=self.repo_root / "docs" / "data",
            min_retention_ratio=self.min_retention_ratio,
        )
        sync_result["coverage_exit_code"] = coverage_exit
        return sync_result

    def _handle_derived_artifacts(self, *, dry_run: bool = False) -> dict[str, Any]:
        from pipeline import alerts as alerts_mod
        from pipeline import changelog as changelog_mod
        from pipeline import insights as insights_mod
        from pipeline import seo_generator as seo_mod
        from pipeline import transfer_partners as transfers_mod

        data_dir = self.repo_root / "data"
        docs_dir = self.repo_root / "docs"
        docs_data_dir = docs_dir / "data"
        cards_path = data_dir / "cards.json"
        changelog_path = docs_data_dir / "changelog.json"
        insights_path = docs_data_dir / "insights.json"
        transfers_path = docs_data_dir / "transfers.json"
        prev_snapshot_path = self.backup_dir / "cards.previous.json"

        cards = json.loads(cards_path.read_text(encoding="utf-8"))
        if not isinstance(cards, list):
            raise ValueError(f"Expected a JSON list of cards in {cards_path}")

        # 1. Changelog
        if prev_snapshot_path.exists():
            old_cards = json.loads(prev_snapshot_path.read_text(encoding="utf-8"))
            events = changelog_mod.diff_snapshots(old_cards, cards)[:100]
            changelog_source = "snapshot_diff"
        elif (self.repo_root / "live_catalog.sqlite").exists() or os.environ.get("DATABASE_URL"):
            store = self._open_store()
            try:
                events = changelog_mod.build_changelog_from_store(store, limit=100)
            finally:
                try:
                    store.db.close()
                except Exception:
                    pass
            changelog_source = "store"
        else:
            events = []
            changelog_source = "baseline"

        changelog_payload = {
            "generated_at": _utc_now_iso(),
            "total_cards": len(cards),
            "events": events,
        }
        atomic_write_json(changelog_path, changelog_payload)

        # 2. Editorial insights
        insights_payload = insights_mod.write_insights(
            input_path=cards_path,
            output_path=insights_path,
            changelog_path=changelog_path,
        )

        # 3. Transfer partner & lounge directory
        transfers_payload = transfers_mod.write_transfer_data(
            input_path=cards_path,
            output_path=transfers_path,
        )

        # 4. Static SEO site
        seo_summary = seo_mod.generate_seo_site(cards=cards, output_dir=docs_dir)

        # 5. Devaluation alerts
        loaded_cl = alerts_mod.load_changelog(changelog_path)
        devaluations = alerts_mod.filter_events(loaded_cl["events"], only_devaluations=True)
        alert_result = alerts_mod.dispatch_alerts(devaluations, dry_run=dry_run)

        # 6. Auto-heal integrity verification
        heal_result = _call_with_supported_kwargs(
            self.healer.heal_artifacts,
            data_dir=data_dir,
            docs_data_dir=docs_data_dir,
            backup_dir=self.backup_dir,
            dry_run=dry_run,
        )

        status = "healed" if _health_report_status(heal_result) == "healed" else "ok"
        return {
            "status": status,
            "total_cards": len(cards),
            "changelog": {
                "source": changelog_source,
                "event_count": len(events),
                "path": str(changelog_path),
            },
            "insights": {
                "article_count": len(insights_payload.get("articles") or []),
                "path": str(insights_path),
            },
            "transfers": {
                "partner_count": len(transfers_payload.get("partner_summary") or []),
                "lounge_count": len(transfers_payload.get("lounge_directory") or []),
                "path": str(transfers_path),
            },
            "seo": {
                "card_pages": len(seo_summary.get("card_pages") or []),
                "category_pages": len(seo_summary.get("category_pages") or []),
                "comparison_pages": len(seo_summary.get("comparison_pages") or []),
                "total_urls": seo_summary.get("total_urls", 0),
            },
            "alerts": {
                "status": alert_result.get("status"),
                "event_count": alert_result.get("event_count", 0),
                "sent": alert_result.get("sent", []),
                "errors": alert_result.get("errors", []),
            },
            "heal_artifacts": heal_result,
        }

    def _handle_health_auto_heal(self, *, dry_run: bool = False) -> dict[str, Any]:
        report = self.check_health(dry_run=dry_run)
        status = _health_report_status(report)
        return {
            "status": status,
            "health": report,
        }

    def check_health(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Run an AutoHealer health audit (and repair unless ``dry_run=True``)."""
        return _call_with_supported_kwargs(
            self.healer.run_health_check,
            data_dir=self.repo_root / "data",
            docs_data_dir=self.repo_root / "docs" / "data",
            backup_dir=self.backup_dir,
            lock_path=self.lock_path,
            stale_days=self.stale_days_threshold,
            repair=not dry_run,
            dry_run=dry_run,
        )

    # ------------------------------------------------------------------
    # Job Execution, Retries, Cascading & Scheduling
    # ------------------------------------------------------------------

    def _invoke_handler(self, handler: Callable[..., Any], *, dry_run: bool) -> Any:
        return _call_with_supported_kwargs(handler, dry_run=dry_run, scheduler=self)

    def run_job(
        self,
        job_name: str,
        *,
        dry_run: bool = False,
        cascade: bool = True,
        trigger: str = "manual",
        scheduled_slot: str | None = None,
        now: datetime | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        acquire_lock: bool = False,
        _visited: set[str] | None = None,
    ) -> dict[str, Any]:
        """Execute a single configured job with retry/backoff, state tracking, and optional cascade."""
        if job_name not in self.jobs:
            raise ValueError(f"Unknown job: {job_name!r} (available: {', '.join(self.jobs)})")

        job = self.jobs[job_name]
        handler = self._handlers.get(job_name)
        if handler is None:
            raise ValueError(f"No handler registered for job: {job_name!r}")

        visited = set(_visited or set())
        visited.add(job_name)

        if acquire_lock and not dry_run:
            with LockManager(
                self.lock_path,
                max_age_seconds=self.lock_max_age_seconds,
                job_name=job_name,
                pid_alive_fn=self.pid_alive_fn,
            ):
                return self.run_job(
                    job_name,
                    dry_run=dry_run,
                    cascade=cascade,
                    trigger=trigger,
                    scheduled_slot=scheduled_slot,
                    now=now,
                    sleep_fn=sleep_fn,
                    acquire_lock=False,
                    _visited=visited,
                )

        started_dt = self._normalize_now(now)
        started_mono = time.monotonic()

        if dry_run:
            details: dict[str, Any] = {
                "dry_run": True,
                "would_trigger": list(job.triggers) if cascade else [],
            }
            if job_name == "health_auto_heal":
                try:
                    details["health_preview"] = self.check_health(dry_run=True)
                except Exception as exc:
                    details["health_preview_error"] = str(exc)
            finished_dt = self._normalize_now(now) if now is not None else datetime.now(self.tz)
            return {
                "job": job_name,
                "trigger": trigger,
                "scheduled_slot": scheduled_slot,
                "started_at": started_dt.isoformat(),
                "finished_at": finished_dt.isoformat(),
                "duration_ms": max(0, int((time.monotonic() - started_mono) * 1000)),
                "status": "skipped_dry_run",
                "attempts": 0,
                "error": None,
                "details": details,
                "triggered_runs": [],
            }

        effective_sleep = self.sleep_fn if sleep_fn is None else sleep_fn
        max_attempts = 1 + job.max_retries
        attempt_counter = [0]
        retry_events: list[dict[str, Any]] = []

        def _attempt() -> Any:
            attempt_counter[0] += 1
            return self._invoke_handler(handler, dry_run=False)

        def _on_retry(*args: Any, **kwargs: Any) -> None:
            retry_events.append(
                {
                    "attempt": attempt_counter[0],
                    "args": [str(a) for a in args],
                    "kwargs": {k: str(v) for k, v in kwargs.items()},
                }
            )

        status = "ok"
        error_msg: str | None = None
        details = {}

        try:
            raw_result = retry_with_backoff(
                _attempt,
                max_attempts=max_attempts,
                base_delay=job.retry_base_delay_seconds,
                max_delay=max(10.0, job.retry_base_delay_seconds * 4.0),
                sleep_fn=effective_sleep,
                on_retry=_on_retry,
            )
            if isinstance(raw_result, dict):
                details = dict(raw_result)
                candidate_status = str(raw_result.get("status") or "").strip()
                if candidate_status in VALID_STATUSES:
                    status = candidate_status
                if status == "failed":
                    error_msg = str(raw_result.get("error") or "handler reported failure")
            elif raw_result is not None:
                details = {"result": raw_result}
        except Exception as exc:
            status = "failed"
            error_msg = f"{type(exc).__name__}: {exc}"
            details = {}

        if retry_events:
            details["retries"] = retry_events

        finished_dt = self._normalize_now(now) if now is not None else datetime.now(self.tz)
        duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))

        record: dict[str, Any] = {
            "job": job_name,
            "trigger": trigger,
            "scheduled_slot": scheduled_slot,
            "started_at": started_dt.isoformat(),
            "finished_at": finished_dt.isoformat(),
            "duration_ms": duration_ms,
            "status": status,
            "attempts": attempt_counter[0],
            "error": error_msg,
            "details": details,
            "triggered_runs": [],
        }

        state = self.load_state()
        self._record_run(state, record)

        # Cascade downstream triggered jobs when upstream succeeds.
        if cascade and status in ("ok", "healed") and job.triggers:
            triggered: list[dict[str, Any]] = []
            for downstream_name in job.triggers:
                if downstream_name in visited:
                    logger.warning("Skipping cyclic trigger %s -> %s", job_name, downstream_name)
                    continue
                downstream_cfg = self.jobs.get(downstream_name)
                if downstream_cfg is None or not downstream_cfg.enabled:
                    continue
                downstream_record = self.run_job(
                    downstream_name,
                    dry_run=False,
                    cascade=True,
                    trigger=f"cascade:{job_name}",
                    scheduled_slot=None,
                    now=now,
                    sleep_fn=effective_sleep,
                    acquire_lock=False,
                    _visited=visited,
                )
                triggered.append(downstream_record)
                visited.add(downstream_name)
            record["triggered_runs"] = triggered

        return record

    def _find_due_jobs(self, now_dt: datetime, state: dict[str, Any]) -> list[JobConfig]:
        slot = self._slot_key(now_dt)
        due: list[JobConfig] = []
        jobs_state = state.get("jobs") or {}
        for job in self.jobs.values():
            if not job.enabled:
                continue
            if not job.schedule.matches(now_dt):
                continue
            jstate = jobs_state.get(job.name) or {}
            if jstate.get("last_scheduled_slot") == slot:
                continue
            # Secondary guard when state only has last_run_at from the exact same minute.
            last_run_raw = jstate.get("last_run_at")
            if last_run_raw and jstate.get("last_trigger") == "scheduled":
                try:
                    last_dt = datetime.fromisoformat(str(last_run_raw).replace("Z", "+00:00"))
                    if self._slot_key(self._normalize_now(last_dt)) == slot:
                        continue
                except Exception:
                    pass
            due.append(job)
        return due

    def _flatten_runs(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        flat = [record]
        for child in record.get("triggered_runs") or []:
            flat.extend(self._flatten_runs(child))
        return flat

    def run_due_jobs(
        self,
        now: datetime | None = None,
        dry_run: bool = False,
        *,
        cascade: bool = True,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Execute all enabled jobs due at ``now`` under an exclusive lock, preventing double-fires."""
        now_dt = self._normalize_now(now)
        slot = self._slot_key(now_dt)

        pre_state = self.load_state()
        due_jobs = self._find_due_jobs(now_dt, pre_state)
        if not due_jobs:
            return []

        if dry_run:
            return [
                self.run_job(
                    job.name,
                    dry_run=True,
                    cascade=cascade,
                    trigger="scheduled",
                    scheduled_slot=slot,
                    now=now_dt,
                    sleep_fn=sleep_fn,
                    acquire_lock=False,
                )
                for job in due_jobs
            ]

        executed_runs: list[dict[str, Any]] = []
        executed_names: set[str] = set()

        with LockManager(
            self.lock_path,
            max_age_seconds=self.lock_max_age_seconds,
            job_name="scheduler",
            pid_alive_fn=self.pid_alive_fn,
        ):
            # Re-check under the lock so concurrent processes never double-fire the same minute.
            locked_state = self.load_state()
            locked_due = self._find_due_jobs(now_dt, locked_state)
            for job in locked_due:
                if job.name in executed_names:
                    continue
                record = self.run_job(
                    job.name,
                    dry_run=False,
                    cascade=cascade,
                    trigger="scheduled",
                    scheduled_slot=slot,
                    now=now_dt,
                    sleep_fn=sleep_fn,
                    acquire_lock=False,
                )
                for item in self._flatten_runs(record):
                    executed_runs.append(item)
                    executed_names.add(item["job"])

        return executed_runs

    def run_daemon(
        self,
        tick_seconds: float | None = None,
        max_ticks: int | None = None,
        dry_run: bool = False,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] | None = None,
    ) -> dict[str, Any]:
        """Run a continuous scheduler loop until ``max_ticks`` or SIGINT/SIGTERM."""
        interval = self.tick_seconds if tick_seconds is None else float(tick_seconds)
        clock = now_fn or (lambda: datetime.now(self.tz))

        stop_requested = False

        def _handle_signal(signum: int, _frame: Any) -> None:
            nonlocal stop_requested
            logger.info("Received signal %s; shutting down scheduler daemon cleanly", signum)
            stop_requested = True

        in_main_thread = threading.current_thread() is threading.main_thread()
        prev_sigint = None
        prev_sigterm = None
        if in_main_thread:
            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)

        ticks = 0
        all_runs: list[dict[str, Any]] = []
        try:
            while not stop_requested:
                if max_ticks is not None and ticks >= max_ticks:
                    break
                current_now = clock()
                try:
                    runs = self.run_due_jobs(now=current_now, dry_run=dry_run)
                    all_runs.extend(runs)
                except LockAcquisitionError as exc:
                    logger.warning("Skipping daemon tick %d: %s", ticks + 1, exc)

                ticks += 1
                if max_ticks is not None and ticks >= max_ticks:
                    break
                if not stop_requested and interval > 0:
                    sleep_fn(interval)
        finally:
            if in_main_thread:
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)

        return {
            "ticks": ticks,
            "runs": all_runs,
            "stopped_by_signal": stop_requested,
        }

    def get_status(self, now: datetime | None = None) -> dict[str, Any]:
        """Return a structured status snapshot for all jobs, recent runs, and lock state."""
        now_dt = self._normalize_now(now)
        state = self.load_state()
        jobs_state = state.get("jobs") or {}
        failure_threshold = max(1, int(self.circuit_breaker_cfg.get("failure_threshold", 3)))

        job_rows: list[dict[str, Any]] = []
        any_degraded = False
        any_unhealthy = False

        for job in self.jobs.values():
            jstate = jobs_state.get(job.name) or {}
            last_status = jstate.get("last_status")
            consec = int(jstate.get("consecutive_failures", 0))
            if job.enabled:
                if consec >= failure_threshold:
                    any_unhealthy = True
                elif consec > 0 or last_status in ("failed", "degraded_rolled_back"):
                    any_degraded = True

            job_rows.append(
                {
                    "name": job.name,
                    "description": job.description,
                    "cron": job.cron,
                    "enabled": job.enabled,
                    "next_run_at": job.schedule.next_run(now_dt).isoformat() if job.enabled else None,
                    "last_run_at": jstate.get("last_run_at"),
                    "last_status": last_status or "never_run",
                    "consecutive_failures": consec,
                    "triggers": list(job.triggers),
                }
            )

        if any_unhealthy:
            overall_status = "unhealthy"
        elif any_degraded:
            overall_status = "degraded"
        else:
            overall_status = "ok"

        return {
            "generated_at": now_dt.isoformat(),
            "timezone": self.tz_name,
            "overall_status": overall_status,
            "jobs": job_rows,
            "recent_runs": list(state.get("recent_runs") or []),
            "lock": inspect_lock(self.lock_path),
        }


# ---------------------------------------------------------------------------
# Human Formatting & CLI
# ---------------------------------------------------------------------------


def _format_status_table(status: dict[str, Any]) -> str:
    lock = status.get("lock") or {}
    lock_desc = (
        f"LOCKED (pid={lock.get('pid')}, job={lock.get('job')})"
        if lock.get("locked")
        else "unlocked"
    )
    lines = [
        f"MFAPIs ETL Scheduler Status ({status.get('overall_status', 'unknown').upper()})",
        f"Generated : {status.get('generated_at')}",
        f"Timezone  : {status.get('timezone')}",
        f"Lock      : {lock_desc}",
        "",
        f"{'JOB':<20} {'CRON':<15} {'ENABLED':<8} {'LAST STATUS':<22} {'FAILS':<6} {'NEXT RUN'}",
        "-" * 104,
    ]
    for job in status.get("jobs") or []:
        lines.append(
            f"{job['name']:<20} "
            f"{job['cron']:<15} "
            f"{('yes' if job['enabled'] else 'no'):<8} "
            f"{str(job['last_status']):<22} "
            f"{str(job['consecutive_failures']):<6} "
            f"{job.get('next_run_at') or '-'}"
        )
    recent = status.get("recent_runs") or []
    lines.append("")
    lines.append(f"Recent runs recorded: {len(recent)}")
    return "\n".join(lines)


def _format_runs_human(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return "No jobs executed."
    lines = []
    for run in runs:
        err = f" | error={run['error']}" if run.get("error") else ""
        lines.append(
            f"[{run['status']}] {run['job']} "
            f"(trigger={run.get('trigger')}, attempts={run['attempts']}, "
            f"duration={run['duration_ms']}ms){err}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Production ETL scheduler for MFAPIs Credit Card Catalog."
    )
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT, help="Repository root path")
    parser.add_argument("--config", type=Path, default=None, help="Path to schedule.json")
    parser.add_argument("--state", type=Path, default=None, help="Path to scheduler_state.json")
    parser.add_argument("--lock", type=Path, default=None, help="Path to scheduler.lock")

    action = parser.add_mutually_exclusive_group()
    action.add_argument("--status", action="store_true", help="Show scheduler status and next run times")
    action.add_argument(
        "--run-now",
        metavar="JOB",
        help="Immediately run a configured job by name, or 'all' enabled jobs",
    )
    action.add_argument(
        "--check-health",
        action="store_true",
        help="Run AutoHealer health audit (and repair unless --dry-run)",
    )
    action.add_argument("--daemon", action="store_true", help="Run continuous scheduler loop")

    parser.add_argument("--dry-run", action="store_true", help="Preview actions without mutating files")
    parser.add_argument(
        "--no-cascade",
        action="store_true",
        help="Do not automatically trigger downstream jobs after --run-now",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    parser.add_argument("--tick-seconds", type=float, default=None, help="Override daemon tick interval")
    parser.add_argument("--max-ticks", type=int, default=None, help="Stop daemon after N ticks")

    args = parser.parse_args(argv)
    scheduler = ETLScheduler(
        repo_root=args.repo_root,
        config_path=args.config,
        state_path=args.state,
        lock_path=args.lock,
    )

    if args.run_now:
        target = args.run_now.strip()
        cascade = not args.no_cascade
        runs: list[dict[str, Any]] = []
        try:
            if target == "all":
                executed_names: set[str] = set()
                for job in scheduler.jobs.values():
                    if not job.enabled or job.name in executed_names:
                        continue
                    record = scheduler.run_job(
                        job.name,
                        dry_run=args.dry_run,
                        cascade=cascade,
                        trigger="manual",
                        acquire_lock=not args.dry_run,
                    )
                    for item in scheduler._flatten_runs(record):
                        runs.append(item)
                        executed_names.add(item["job"])
            else:
                record = scheduler.run_job(
                    target,
                    dry_run=args.dry_run,
                    cascade=cascade,
                    trigger="manual",
                    acquire_lock=not args.dry_run,
                )
                runs = scheduler._flatten_runs(record)
        except (ValueError, LockAcquisitionError) as exc:
            if args.as_json:
                print(json.dumps({"status": "error", "error": str(exc)}, indent=2))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 1

        all_ok = all(r["status"] in ("ok", "healed", "skipped_dry_run") for r in runs)
        summary_status = runs[0]["status"] if len(runs) == 1 else ("ok" if all_ok else "failed")
        payload = {
            "mode": "run_now",
            "target": target,
            "dry_run": args.dry_run,
            "status": summary_status,
            "runs": runs,
        }
        if args.as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(_format_runs_human(runs))
        return 0 if all_ok else 1

    if args.check_health:
        report = scheduler.check_health(dry_run=args.dry_run)
        if args.as_json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(f"Health status: {report.get('status', 'unknown')} (dry_run={report.get('dry_run')})")
            print(json.dumps(report, indent=2, ensure_ascii=False))
        raw_status = str(report.get("status") or "").strip().lower()
        return 0 if raw_status in ("healthy", "healed", "ok") else 1

    if args.daemon:
        summary = scheduler.run_daemon(
            tick_seconds=args.tick_seconds,
            max_ticks=args.max_ticks,
            dry_run=args.dry_run,
        )
        if args.as_json:
            print(json.dumps(summary, indent=2, ensure_ascii=False))
        else:
            print(
                f"Scheduler daemon exited after {summary['ticks']} tick(s), "
                f"{len(summary['runs'])} job run(s)."
            )
        return 0

    # Default action: --status
    status = scheduler.get_status()
    if args.as_json:
        print(json.dumps(status, indent=2, ensure_ascii=False))
    else:
        print(_format_status_table(status))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
