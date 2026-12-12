"""Production Auto-Heal Engine for the MFAPIs Credit Card ETL pipeline.

Provides operational resilience without ever fabricating financial fields,
bypassing robots.txt, or auto-approving critical financial changes:
- Deterministic failure taxonomy classification
- Per-issuer circuit breaker (closed -> open -> half_open -> closed/open)
- Bounded exponential backoff retry strictly for transient failures
- Safe broken-URL recovery (RBI .bank.in migration, same-domain rediscovery,
  and official MITC/fee-schedule fallback)
- Stale lockfile detection and cleanup (never removing live fresh locks)
- Catastrophic catalog drop non-regression guard
- Atomic JSON writes and artifact self-healing from verified cards.json
- Freshness SLA auditing and CLI (`--check`, `--repair`, `--json`)
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import errno
import inspect
import json
import os
from pathlib import Path
import random
import re
import socket
import sqlite3
import ssl
import tempfile
import time
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit


ROOT = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# RBI .bank.in Domain Migration Table
# ---------------------------------------------------------------------------

RBI_DOMAIN_MIGRATIONS: dict[str, str] = {
    "hdfcbank.com": "hdfc.bank.in",
    "www.hdfcbank.com": "www.hdfc.bank.in",
    "icicibank.com": "icici.bank.in",
    "www.icicibank.com": "www.icici.bank.in",
    "axisbank.com": "axis.bank.in",
    "www.axisbank.com": "www.axis.bank.in",
    "kotak.com": "kotak.bank.in",
    "www.kotak.com": "www.kotak.bank.in",
    "indusind.com": "indusind.bank.in",
    "www.indusind.com": "www.indusind.bank.in",
    "idfcfirstbank.com": "idfcfirst.bank.in",
    "www.idfcfirstbank.com": "www.idfcfirst.bank.in",
    "aubank.in": "au.bank.in",
    "www.aubank.in": "www.au.bank.in",
    "hsbc.co.in": "hsbc.bank.in",
    "www.hsbc.co.in": "www.hsbc.bank.in",
    "sc.com": "sc.bank.in",
    "www.sc.com": "www.sc.bank.in",
    "yesbank.in": "yes.bank.in",
    "www.yesbank.in": "www.yes.bank.in",
    "equitasbank.com": "equitas.bank.in",
    "www.equitasbank.com": "www.equitas.bank.in",
    "federalbank.co.in": "federal.bank.in",
    "www.federalbank.co.in": "www.federal.bank.in",
    "rblbank.com": "rbl.bank.in",
    "www.rblbank.com": "www.rbl.bank.in",
    "idbibank.in": "idbi.bank.in",
    "www.idbibank.in": "www.idbi.bank.in",
    "dbs.com": "dbs.bank.in",
    "www.dbs.com": "www.dbs.bank.in",
    "canarabank.com": "canarabank.bank.in",
    "www.canarabank.com": "www.canarabank.bank.in",
}

_LEGACY_ROOT_DOMAINS: dict[str, str] = {
    host: target
    for host, target in RBI_DOMAIN_MIGRATIONS.items()
    if not host.startswith("www.")
}

_MULTI_LABEL_PUBLIC_SUFFIXES = frozenset(
    {
        "bank.in",
        "co.in",
        "org.in",
        "net.in",
        "gov.in",
        "ac.in",
        "res.in",
        "co.uk",
        "com.au",
    }
)

DEFAULT_RETRYABLE_CATEGORIES = frozenset(
    {"transient_network", "db_lock_or_connection"}
)

FALLBACK_ELIGIBLE_CATEGORIES = frozenset(
    {"waf_or_robots_blocked", "url_moved_404", "parse_drift"}
)

REDISCOVERY_MIN_SIMILARITY = 0.72

QUALITY_TRACKED_FIELDS = (
    "addon_card_fee",
    "annual_fee",
    "annual_fee_waiver_spend",
    "application_links",
    "benefits",
    "card_category",
    "card_network",
    "cash_advance_fee",
    "domestic_lounge_visits",
    "eligibility_notes",
    "eligibility_rules",
    "fee_options",
    "fee_schedule",
    "forex_markup_pct",
    "fuel_surcharge_waiver_pct",
    "interest_rate_annual_pct",
    "interest_rate_monthly_pct",
    "international_lounge_visits",
    "joining_fee",
    "late_payment_fee",
    "lounge_spend_requirement",
    "merchant_offers",
    "milestone_benefits",
    "minimum_annual_income",
    "minimum_monthly_salary",
    "overlimit_fee",
    "reward_exclusions",
    "reward_notes",
    "reward_point_value_inr",
    "reward_redemption_fee",
    "rewards",
    "terms",
    "terms_links",
    "upi_enabled",
    "welcome_benefits",
)

_HOST_TOKEN_RE = re.compile(
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+",
    re.I,
)

_ARTIFACT_ERROR_RE = re.compile(
    r"\b(?:jsondecodeerror|filenotfounderror|no such file or directory|"
    r"expecting value|unterminated string|extra data|corrupt(?:ed)?\s+json|"
    r"invalid\s+json|truncated\s+json|missing\s+artifact|artifact\s+corrupt)\b",
    re.I,
)

_DB_ERROR_RE = re.compile(
    r"\b(?:sqlite3?|psycopg2?|postgres(?:ql)?|operationalerror|databaseerror|"
    r"interfaceerror|database\s+(?:table\s+)?is\s+locked|deadlock\s+detected|"
    r"lock\s+not\s+available|pool\s*timeout|too\s+many\s+clients|"
    r"could\s+not\s+connect\s+to\s+server|server\s+closed\s+the\s+connection)\b",
    re.I,
)

_WAF_ROBOTS_RE = re.compile(
    r"(?:"
    r"(?:http|status|code|error|response)\s*[:=]?\s*(?:403|451)\b|"
    r"\b(?:403|451)\s+(?:forbidden|client\s+error|access\s+denied)\b|"
    r"^\s*403\s*$|"
    r"\b(?:robots\.txt|robots\s+policy|source\s+disallows\s+collection|"
    r"disallowed\s+by\s+robots|akamai|radware|cloudflare|imperva|incapsula|"
    r"waf|access\s+denied|forbidden|bot\s+(?:detected|detection|manager|challenge)|"
    r"captcha|ssl(?:error|certverificationerror)?|certificate[_\s]+verify[_\s]+failed|"
    r"tls\s+handshake|self[- ]signed\s+certificate)\b"
    r")",
    re.I,
)

_URL_MOVED_404_RE = re.compile(
    r"(?:"
    r"(?:http|status|code|error|response|got|returned)\s*[:=]?\s*(?:404|410)\b|"
    r"\b(?:404|410)\s+(?:not\s+found|gone|client\s+error|error|page)\b|"
    r"^\s*(?:404|410)\s*$|"
    r"\b(?:page\s+not\s+found|not\s+found|permanently\s+gone|url\s+moved|"
    r"review\s+redirected\s+source\s+url)\b"
    r")",
    re.I,
)

_TRANSIENT_NETWORK_RE = re.compile(
    r"(?:"
    r"(?:http|status|code|error|response|got|returned)\s*[:=]?\s*(?:408|429|500|502|503|504|520|521|522|523|524)\b|"
    r"\b(?:408|429|500|502|503|504)\s+(?:too\s+many\s+requests|internal\s+server\s+error|"
    r"bad\s+gateway|service\s+unavailable|gateway\s+timeout|server\s+error|client\s+error|timeout)\b|"
    r"^\s*(?:429|500|502|503|504)\s*$|"
    r"\b(?:time(?:d\s*)?out|readtimeout|connecttimeout|connectionreset(?:error)?|"
    r"connection\s+reset|connection\s+aborted|connection\s+refused|"
    r"broken\s+pipe|remotedisconnected|remote\s+end\s+closed|"
    r"too\s+many\s+requests|rate\s+limit(?:ed)?|service\s+unavailable|"
    r"bad\s+gateway|gateway\s+timeout|internal\s+server\s+error|"
    r"temporarily\s+unavailable|temporary\s+failure\s+in\s+name\s+resolution|"
    r"chunkedencodingerror|max\s+retries\s+exceeded|network\s+is\s+unreachable)\b"
    r")",
    re.I,
)

_PARSE_DRIFT_RE = re.compile(
    r"\b(?:no\s+supported\s+product\s+facts|requires\s+review|"
    r"parse\s+drift|parser\s+drift|unsupported\s+response\s+type|"
    r"schema\s+drift|empty\s+document)\b",
    re.I,
)

_CARD_STOPWORDS = frozenset({"credit", "card", "cards", "the"})


# ---------------------------------------------------------------------------
# Time & Domain Helpers
# ---------------------------------------------------------------------------

def _coerce_now(now: datetime | float | int | str | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), tz=timezone.utc)
    if isinstance(now, str):
        return _parse_iso_datetime(now)
    raise TypeError(f"Unsupported timestamp value: {now!r}")


def _parse_iso_datetime(value: Any) -> datetime:
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return _coerce_now(dt).isoformat()


def _registered_domain(hostname: str | None) -> str:
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return ""
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _MULTI_LABEL_PUBLIC_SUFFIXES:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _is_legacy_bank_hostname(hostname: str | None) -> bool:
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in RBI_DOMAIN_MIGRATIONS:
        return True
    return any(host.endswith("." + root) for root in _LEGACY_ROOT_DOMAINS)


def _text_contains_legacy_bank_host(text: str) -> bool:
    if not text:
        return False
    for match in _HOST_TOKEN_RE.finditer(text.lower()):
        if _is_legacy_bank_hostname(match.group(0)):
            return True
    return False


def _normalize_issuers_config(
    issuers_config: list[dict[str, Any]] | dict[str, Any] | str | Path | None,
) -> list[dict[str, Any]]:
    if issuers_config is None:
        return []
    if isinstance(issuers_config, (str, Path)):
        raw = json.loads(Path(issuers_config).read_text(encoding="utf-8"))
        return _normalize_issuers_config(raw)
    if isinstance(issuers_config, list):
        return [item for item in issuers_config if isinstance(item, dict)]
    if isinstance(issuers_config, dict):
        if "domains" in issuers_config:
            return [issuers_config]
        normalized = []
        for issuer_name, cfg in issuers_config.items():
            if isinstance(cfg, dict):
                entry = dict(cfg)
                entry.setdefault("issuer", issuer_name)
                normalized.append(entry)
        return normalized
    return []


def _migrate_hostname(
    hostname: str | None,
    issuers_config: list[dict[str, Any]] | dict[str, Any] | str | Path | None = None,
) -> str | None:
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    if host in RBI_DOMAIN_MIGRATIONS:
        return RBI_DOMAIN_MIGRATIONS[host]
    for legacy_root, target_root in _LEGACY_ROOT_DOMAINS.items():
        suffix = "." + legacy_root
        if host.endswith(suffix):
            return host[: -len(legacy_root)] + target_root

    bare_host = host.removeprefix("www.")
    has_www = host.startswith("www.")
    for entry in _normalize_issuers_config(issuers_config):
        raw_domains = [
            str(d).strip().lower().removeprefix("www.")
            for d in (entry.get("domains") or [])
            if str(d).strip()
        ]
        if len(raw_domains) < 2:
            continue
        bank_in = [d for d in raw_domains if d.endswith(".bank.in")]
        canonical = bank_in[0] if bank_in else raw_domains[0]
        if bare_host == canonical:
            continue
        for dom in raw_domains:
            if dom == canonical:
                continue
            if bare_host == dom:
                return f"www.{canonical}" if has_www else canonical
            if host.endswith("." + dom):
                return host[: -len(dom)] + canonical
    return None


def _build_migrated_url(
    url: str,
    issuers_config: list[dict[str, Any]] | dict[str, Any] | str | Path | None = None,
) -> str | None:
    parts = urlsplit((url or "").strip())
    if not parts.hostname:
        return None
    new_host = _migrate_hostname(parts.hostname, issuers_config=issuers_config)
    if not new_host or new_host == parts.hostname.lower():
        return None
    netloc = f"{new_host}:{parts.port}" if parts.port else new_host
    return urlunsplit(("https", netloc, parts.path or "/", parts.query, parts.fragment))


# ---------------------------------------------------------------------------
# 1. Failure Classification
# ---------------------------------------------------------------------------

def _iter_exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _extract_http_status_from_exc(exc: BaseException) -> int | None:
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    return None


def _extract_url_from_exc(exc: BaseException) -> str:
    url = getattr(exc, "url", None)
    if isinstance(url, str) and url.strip():
        return url.strip()
    request = getattr(exc, "request", None)
    req_url = getattr(request, "url", None)
    if isinstance(req_url, str) and req_url.strip():
        return req_url.strip()
    response = getattr(exc, "response", None)
    resp_url = getattr(response, "url", None)
    if isinstance(resp_url, str) and resp_url.strip():
        return resp_url.strip()
    return ""


def _classify_exception_types(exc: BaseException) -> str | None:
    for item in _iter_exception_chain(exc):
        cls_name = type(item).__name__
        cls_mod = (type(item).__module__ or "").lower()
        if isinstance(item, (json.JSONDecodeError, FileNotFoundError, IsADirectoryError)):
            return "artifact_corrupt_or_missing"
        if isinstance(item, (sqlite3.OperationalError, sqlite3.DatabaseError, sqlite3.InterfaceError)):
            return "db_lock_or_connection"
        if cls_mod.startswith(("sqlite3", "psycopg", "psycopg2")) or cls_name in {
            "OperationalError",
            "InterfaceError",
            "DatabaseError",
            "LockNotAvailable",
            "DeadlockDetected",
            "PoolTimeout",
        }:
            return "db_lock_or_connection"
        if isinstance(item, ssl.SSLError) or "SSLError" in cls_name or "SSLCert" in cls_name:
            return "waf_or_robots_blocked"
    return None


def _has_transient_exc_type(exc: BaseException) -> bool:
    for item in _iter_exception_chain(exc):
        cls_name = type(item).__name__
        if isinstance(
            item,
            (
                TimeoutError,
                socket.timeout,
                ConnectionResetError,
                ConnectionAbortedError,
                BrokenPipeError,
                ConnectionRefusedError,
            ),
        ):
            return True
        if cls_name in {
            "Timeout",
            "ReadTimeout",
            "ConnectTimeout",
            "ConnectTimeoutError",
            "ReadTimeoutError",
            "ConnectionError",
            "ChunkedEncodingError",
            "RemoteDisconnected",
            "ProtocolError",
            "MaxRetryError",
        }:
            return True
    return False


def classify_failure(error: Exception | str | dict[str, Any] | None) -> str:
    """Classify an ETL exception, message, or event dict into a canonical failure category.

    Returns one of:
      "transient_network", "domain_migration", "url_moved_404",
      "waf_or_robots_blocked", "parse_drift", "artifact_corrupt_or_missing",
      "db_lock_or_connection", "unknown".
    """
    if error is None:
        return "unknown"

    urls: list[str] = []
    text_parts: list[str] = []
    status_code: int | None = None
    exc_obj: BaseException | None = None

    if isinstance(error, BaseException):
        exc_obj = error
        direct_type = _classify_exception_types(error)
        if direct_type in {"artifact_corrupt_or_missing", "db_lock_or_connection"}:
            return direct_type
        for item in _iter_exception_chain(error):
            text_parts.append(f"{type(item).__name__}: {item}")
            url = _extract_url_from_exc(item)
            if url:
                urls.append(url)
            if status_code is None:
                status_code = _extract_http_status_from_exc(item)
    elif isinstance(error, dict):
        for key in ("source_url", "url", "official_url"):
            val = error.get(key)
            if isinstance(val, str) and val.strip():
                urls.append(val.strip())
        raw_status = error.get("status_code") or error.get("http_status")
        if isinstance(raw_status, int) and not isinstance(raw_status, bool):
            status_code = raw_status
        err_field = error.get("error")
        if isinstance(err_field, BaseException):
            exc_obj = err_field
            direct_type = _classify_exception_types(err_field)
            if direct_type in {"artifact_corrupt_or_missing", "db_lock_or_connection"}:
                return direct_type
            for item in _iter_exception_chain(err_field):
                text_parts.append(f"{type(item).__name__}: {item}")
                url = _extract_url_from_exc(item)
                if url:
                    urls.append(url)
                if status_code is None:
                    status_code = _extract_http_status_from_exc(item)
        elif err_field is not None:
            text_parts.append(str(err_field))
        issues = error.get("issues")
        if isinstance(issues, (list, tuple)):
            text_parts.extend(str(item) for item in issues if item is not None)
        elif isinstance(issues, str):
            text_parts.append(issues)
        reason = error.get("reason") or error.get("message")
        if reason is not None:
            text_parts.append(str(reason))
    else:
        text_parts.append(str(error))

    combined_text = " ".join(part for part in text_parts if part).strip()

    # 1. Corrupt or missing local JSON artifacts
    if combined_text and _ARTIFACT_ERROR_RE.search(combined_text):
        return "artifact_corrupt_or_missing"

    # 2. Database locks or connection failures
    if combined_text and _DB_ERROR_RE.search(combined_text):
        return "db_lock_or_connection"

    # 3. RBI legacy bank domain migration
    for url in urls:
        host = urlsplit(url).hostname
        if _is_legacy_bank_hostname(host):
            return "domain_migration"
    if combined_text and _text_contains_legacy_bank_host(combined_text):
        return "domain_migration"

    # 4. WAF, robots.txt, HTTP 403, SSL blocks
    if exc_obj is not None and _classify_exception_types(exc_obj) == "waf_or_robots_blocked":
        return "waf_or_robots_blocked"
    if status_code in (403, 451):
        return "waf_or_robots_blocked"
    if combined_text and _WAF_ROBOTS_RE.search(combined_text):
        return "waf_or_robots_blocked"

    # 5. HTTP 404 / 410 / moved URL
    if status_code in (404, 410):
        return "url_moved_404"
    if combined_text and _URL_MOVED_404_RE.search(combined_text):
        return "url_moved_404"

    # 6. Transient network errors (429/5xx/timeouts/connection resets)
    if status_code in (408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524):
        return "transient_network"
    if exc_obj is not None and _has_transient_exc_type(exc_obj):
        return "transient_network"
    if combined_text and _TRANSIENT_NETWORK_RE.search(combined_text):
        return "transient_network"

    # 7. Parser / extraction drift
    if combined_text and _PARSE_DRIFT_RE.search(combined_text):
        return "parse_drift"

    return "unknown"


# ---------------------------------------------------------------------------
# 2. Per-Issuer Circuit Breaker
# ---------------------------------------------------------------------------

class IssuerCircuitBreaker:
    """Per-issuer circuit breaker managing closed / open / half_open states."""

    VALID_STATES = frozenset({"closed", "open", "half_open"})

    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_seconds: float = 1800,
        state: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be >= 0")
        self.failure_threshold = int(failure_threshold)
        self.cooldown_seconds = float(cooldown_seconds)
        self._issuers: dict[str, dict[str, Any]] = {}
        if state:
            for issuer, entry in state.items():
                if isinstance(entry, dict):
                    self._issuers[str(issuer)] = self._normalize_entry(entry)

    @classmethod
    def _default_entry(cls) -> dict[str, Any]:
        return {
            "state": "closed",
            "consecutive_failures": 0,
            "total_failures": 0,
            "total_successes": 0,
            "opened_at": None,
            "last_failure_at": None,
            "last_success_at": None,
            "last_reason": "",
        }

    @classmethod
    def _normalize_entry(cls, raw: dict[str, Any]) -> dict[str, Any]:
        entry = cls._default_entry()
        raw_state = str(raw.get("state") or "closed").strip().lower()
        entry["state"] = raw_state if raw_state in cls.VALID_STATES else "closed"
        entry["consecutive_failures"] = max(0, int(raw.get("consecutive_failures") or 0))
        entry["total_failures"] = max(0, int(raw.get("total_failures") or 0))
        entry["total_successes"] = max(0, int(raw.get("total_successes") or 0))
        entry["opened_at"] = raw.get("opened_at")
        entry["last_failure_at"] = raw.get("last_failure_at")
        entry["last_success_at"] = raw.get("last_success_at")
        entry["last_reason"] = str(raw.get("last_reason") or "")
        return entry

    def _ensure_entry(self, issuer: str) -> dict[str, Any]:
        key = str(issuer)
        entry = self._issuers.get(key)
        if entry is None:
            entry = self._default_entry()
            self._issuers[key] = entry
        return entry

    def _cooldown_remaining(self, entry: dict[str, Any], current_dt: datetime) -> float:
        if entry["state"] != "open" or not entry.get("opened_at"):
            return 0.0
        try:
            opened_dt = _parse_iso_datetime(entry["opened_at"])
        except (TypeError, ValueError):
            return 0.0
        elapsed = (current_dt - opened_dt).total_seconds()
        return max(0.0, self.cooldown_seconds - elapsed)

    def allow_request(self, issuer: str, now: datetime | float | int | str | None = None) -> bool:
        entry = self._issuers.get(str(issuer))
        if entry is None or entry["state"] == "closed":
            return True
        if entry["state"] == "half_open":
            return True
        current_dt = _coerce_now(now)
        remaining = self._cooldown_remaining(entry, current_dt)
        if remaining <= 0.0:
            entry["state"] = "half_open"
            return True
        return False

    def record_success(self, issuer: str, now: datetime | float | int | str | None = None) -> None:
        current_iso = _utc_iso(_coerce_now(now))
        entry = self._ensure_entry(issuer)
        entry["state"] = "closed"
        entry["consecutive_failures"] = 0
        entry["opened_at"] = None
        entry["last_reason"] = ""
        entry["total_successes"] += 1
        entry["last_success_at"] = current_iso

    def record_failure(
        self,
        issuer: str,
        reason: str = "",
        now: datetime | float | int | str | None = None,
    ) -> None:
        current_iso = _utc_iso(_coerce_now(now))
        entry = self._ensure_entry(issuer)
        previous_state = entry["state"]
        entry["consecutive_failures"] += 1
        entry["total_failures"] += 1
        entry["last_failure_at"] = current_iso
        entry["last_reason"] = str(reason or "")
        if previous_state == "half_open" or entry["consecutive_failures"] >= self.failure_threshold:
            entry["state"] = "open"
            entry["opened_at"] = current_iso

    def get_status(
        self,
        issuer: str | None = None,
        now: datetime | float | int | str | None = None,
    ) -> dict[str, Any]:
        current_dt = _coerce_now(now)
        if issuer is not None:
            key = str(issuer)
            entry = self._issuers.get(key)
            snapshot = dict(entry) if entry is not None else self._default_entry()
            snapshot["issuer"] = key
            snapshot["cooldown_remaining_seconds"] = round(
                self._cooldown_remaining(snapshot, current_dt), 3
            )
            return snapshot

        issuers_status: dict[str, dict[str, Any]] = {}
        open_issuers: list[str] = []
        half_open_issuers: list[str] = []
        for name in sorted(self._issuers):
            info = self.get_status(name, now=current_dt)
            issuers_status[name] = info
            if info["state"] == "open":
                open_issuers.append(name)
            elif info["state"] == "half_open":
                half_open_issuers.append(name)

        return {
            "failure_threshold": self.failure_threshold,
            "cooldown_seconds": self.cooldown_seconds,
            "open_count": len(open_issuers),
            "half_open_count": len(half_open_issuers),
            "open_issuers": open_issuers,
            "half_open_issuers": half_open_issuers,
            "issuers": issuers_status,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_threshold": self.failure_threshold,
            "cooldown_seconds": self.cooldown_seconds,
            "issuers": {name: dict(entry) for name, entry in sorted(self._issuers.items())},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> IssuerCircuitBreaker:
        if not isinstance(data, dict):
            return cls()
        if "issuers" in data or "failure_threshold" in data or "cooldown_seconds" in data:
            return cls(
                failure_threshold=int(data.get("failure_threshold", 3)),
                cooldown_seconds=float(data.get("cooldown_seconds", 1800)),
                state=data.get("issuers") if isinstance(data.get("issuers"), dict) else None,
            )
        return cls(state=data)


# ---------------------------------------------------------------------------
# 3. Retry with Bounded Exponential Backoff
# ---------------------------------------------------------------------------

def _invoke_on_retry(
    on_retry: Callable[..., Any],
    attempt: int,
    exc: Exception,
    delay: float,
    category: str,
) -> None:
    try:
        sig = inspect.signature(on_retry)
        params = list(sig.parameters.values())
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        positional = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if not has_varargs and len(positional) == 3:
            on_retry(attempt, exc, delay)
            return
        if not has_varargs and len(positional) == 2:
            on_retry(attempt, exc)
            return
        if not has_varargs and len(positional) == 1:
            on_retry({"attempt": attempt, "error": exc, "delay": delay, "category": category})
            return
    except (TypeError, ValueError):
        pass
    on_retry(attempt, exc, delay, category)


def retry_with_backoff(
    fn: Callable[[], Any],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.5,
    max_delay: float = 10.0,
    jitter: float = 0.1,
    sleep_fn: Callable[[float], Any] = time.sleep,
    retryable_categories: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    on_retry: Callable[..., Any] | None = None,
) -> Any:
    """Retry `fn` with bounded exponential backoff strictly for retryable failure categories."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    if base_delay < 0 or max_delay < 0 or jitter < 0:
        raise ValueError("base_delay, max_delay, and jitter must be >= 0")

    allowed = (
        set(retryable_categories)
        if retryable_categories is not None
        else set(DEFAULT_RETRYABLE_CATEGORIES)
    )

    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            category = classify_failure(exc)
            if attempt >= max_attempts or category not in allowed:
                raise
            raw_delay = min(float(max_delay), float(base_delay) * (2 ** (attempt - 1)))
            jitter_offset = random.uniform(0.0, float(jitter)) if jitter > 0 else 0.0
            delay = min(float(max_delay), raw_delay + jitter_offset)
            if on_retry is not None:
                _invoke_on_retry(on_retry, attempt, exc, delay, category)
            if sleep_fn is not None:
                sleep_fn(delay)


# ---------------------------------------------------------------------------
# 4. Safe Broken-URL Recovery
# ---------------------------------------------------------------------------

def _name_from_url_slug(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    if not path:
        return ""
    slug = path.rsplit("/", 1)[-1]
    slug = re.sub(r"\.(?:html|htm|page|aspx|php|pdf)$", "", slug, flags=re.I)
    return " ".join(part for part in re.split(r"[-_]+", slug) if part)


def _normalize_card_tokens(name: str, issuer: str = "") -> tuple[list[str], str]:
    raw_tokens = re.findall(r"[a-z0-9]+", (name or "").lower())
    issuer_tokens = set(re.findall(r"[a-z0-9]+", (issuer or "").lower()))
    filtered = [t for t in raw_tokens if t not in _CARD_STOPWORDS and t not in issuer_tokens]
    if not filtered:
        filtered = [t for t in raw_tokens if t not in _CARD_STOPWORDS] or raw_tokens
    return filtered, " ".join(filtered)


def _card_name_similarity(target_name: str, candidate_name: str, issuer: str = "") -> float:
    t_tokens, t_norm = _normalize_card_tokens(target_name, issuer=issuer)
    c_tokens, c_norm = _normalize_card_tokens(candidate_name, issuer=issuer)
    if not t_tokens or not c_tokens:
        return 0.0
    t_set = set(t_tokens)
    c_set = set(c_tokens)
    overlap_f1 = (2.0 * len(t_set & c_set)) / (len(t_set) + len(c_set))
    seq_ratio = SequenceMatcher(None, t_norm, c_norm).ratio()
    return 0.5 * overlap_f1 + 0.5 * seq_ratio


def _safe_probe(probe_fn: Callable[[str], Any] | None, url: str) -> bool:
    if probe_fn is None:
        return True
    try:
        return bool(probe_fn(url))
    except Exception:
        return False


def _allowed_domains_for_product(
    old_url: str,
    issuer: str,
    issuers_config: list[dict[str, Any]] | dict[str, Any] | str | Path | None = None,
) -> set[str]:
    allowed: set[str] = set()
    old_host = (urlsplit(old_url).hostname or "").lower()
    if old_host:
        old_reg = _registered_domain(old_host)
        if old_reg:
            allowed.add(old_reg)
        migrated_host = _migrate_hostname(old_host, issuers_config=issuers_config)
        if migrated_host:
            mig_reg = _registered_domain(migrated_host)
            if mig_reg:
                allowed.add(mig_reg)

    issuer_low = (issuer or "").strip().lower()
    for entry in _normalize_issuers_config(issuers_config):
        entry_issuer = str(entry.get("issuer") or "").strip().lower()
        entry_domains = [
            _registered_domain(str(d))
            for d in (entry.get("domains") or [])
            if str(d).strip()
        ]
        if issuer_low and entry_issuer == issuer_low:
            allowed.update(d for d in entry_domains if d)
        elif old_host and _registered_domain(old_host) in entry_domains:
            allowed.update(d for d in entry_domains if d)
    return allowed


def _extract_candidate_entry(item: Any) -> tuple[str | None, str]:
    if isinstance(item, str):
        url = item.strip()
        return (url or None), _name_from_url_slug(url)
    if isinstance(item, dict):
        raw_url = item.get("source_url") or item.get("url") or item.get("official_url")
        url = str(raw_url).strip() if isinstance(raw_url, str) and raw_url.strip() else None
        raw_name = item.get("card_name") or item.get("name") or item.get("title") or ""
        name = str(raw_name).strip() if raw_name else (_name_from_url_slug(url) if url else "")
        return url, name
    return None, ""


def heal_broken_url(
    product: dict[str, Any],
    error_or_event: Exception | str | dict[str, Any] | None,
    *,
    probe_fn: Callable[[str], Any] | None = None,
    discover_fn: Callable[[str], list[Any]] | None = None,
    issuers_config: list[dict[str, Any]] | dict[str, Any] | str | Path | None = None,
) -> dict[str, Any]:
    """Attempt safe, evidence-preserving recovery of a broken product URL.

    Strategies evaluated in order:
      1. RBI .bank.in / issuer canonical domain migration
      2. Same-issuer domain URL rediscovery (similarity >= 0.72)
      3. Official MITC / terms / fee-schedule document fallback
    """
    product = product or {}
    old_url = str(
        product.get("source_url") or product.get("official_url") or ""
    ).strip()
    issuer = str(product.get("issuer") or "").strip()
    card_name = str(product.get("card_name") or "").strip() or _name_from_url_slug(old_url)

    category = classify_failure(error_or_event)
    if category == "unknown" and isinstance(error_or_event, dict):
        category = classify_failure({"source_url": old_url, **error_or_event})

    # Strategy (a): RBI .bank.in or issuer-configured canonical domain migration
    migrated_url = _build_migrated_url(old_url, issuers_config=issuers_config)
    if migrated_url:
        if _safe_probe(probe_fn, migrated_url):
            return {
                "healed": True,
                "strategy": "rbi_domain_migration",
                "old_url": old_url,
                "new_url": migrated_url,
                "fallback_type": None,
                "reason": "migrated legacy bank domain to canonical RBI .bank.in host",
            }

    # Strategy (b): Same-issuer URL rediscovery
    if discover_fn is not None and issuer:
        allowed_domains = _allowed_domains_for_product(
            old_url, issuer, issuers_config=issuers_config
        )
        try:
            candidates = list(discover_fn(issuer) or [])
        except Exception:
            candidates = []

        scored: list[tuple[float, str]] = []
        seen_urls: set[str] = set()
        old_normalized = old_url.rstrip("/").lower()

        for item in candidates:
            cand_url, cand_name = _extract_candidate_entry(item)
            if not cand_url:
                continue
            parsed = urlsplit(cand_url)
            if parsed.scheme.lower() != "https" or not parsed.hostname:
                continue
            if cand_url.rstrip("/").lower() == old_normalized:
                continue
            cand_reg_domain = _registered_domain(parsed.hostname)
            if not allowed_domains or cand_reg_domain not in allowed_domains:
                continue
            if cand_url in seen_urls:
                continue
            seen_urls.add(cand_url)

            slug_name = _name_from_url_slug(cand_url)
            score = _card_name_similarity(card_name, cand_name, issuer=issuer)
            if slug_name and slug_name != cand_name:
                score = max(score, _card_name_similarity(card_name, slug_name, issuer=issuer))
            if score >= REDISCOVERY_MIN_SIMILARITY:
                scored.append((score, cand_url))

        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        for score, cand_url in scored:
            if _safe_probe(probe_fn, cand_url):
                return {
                    "healed": True,
                    "strategy": "same_domain_rediscovery",
                    "old_url": old_url,
                    "new_url": cand_url,
                    "fallback_type": None,
                    "reason": f"rediscovered card URL on same issuer domain (similarity={score:.2f})",
                }

    # Strategy (c): Official document fallback (MITC / terms / fee schedule)
    fallback_category = category
    if fallback_category == "domain_migration" and isinstance(error_or_event, dict):
        underlying = classify_failure(
            {
                "error": error_or_event.get("error"),
                "issues": error_or_event.get("issues"),
                "status_code": error_or_event.get("status_code"),
                "http_status": error_or_event.get("http_status"),
            }
        )
        if underlying in FALLBACK_ELIGIBLE_CATEGORIES:
            fallback_category = underlying

    if fallback_category in FALLBACK_ELIGIBLE_CATEGORIES:
        fallback_urls: list[str] = []
        fallback_source = product.get("fallback_source")
        if isinstance(fallback_source, dict) and fallback_source.get("source_url"):
            fallback_urls.append(str(fallback_source["source_url"]).strip())
        if product.get("terms_url"):
            fallback_urls.append(str(product["terms_url"]).strip())
        if product.get("fee_schedule"):
            fallback_urls.append(str(product["fee_schedule"]).strip())

        seen_fb: set[str] = set()
        for doc_url in fallback_urls:
            if not doc_url or doc_url in seen_fb or doc_url == old_url:
                continue
            seen_fb.add(doc_url)
            parsed = urlsplit(doc_url)
            if parsed.scheme.lower() != "https" or not parsed.hostname:
                continue
            if _safe_probe(probe_fn, doc_url):
                return {
                    "healed": True,
                    "strategy": "official_document_fallback",
                    "old_url": old_url,
                    "new_url": doc_url,
                    "fallback_type": "mitc_or_fee_schedule",
                    "reason": f"fell back to official document after {category}",
                }

    return {
        "healed": False,
        "strategy": "none",
        "old_url": old_url,
        "new_url": None,
        "fallback_type": None,
        "reason": f"no safe recovery strategy succeeded for category={category}",
    }


# ---------------------------------------------------------------------------
# 5. Stale Lockfile Detection & Cleanup
# ---------------------------------------------------------------------------

def _default_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        if exc.errno == errno.EPERM:
            return True
        return False


def heal_stale_lock(
    lock_path: str | Path,
    *,
    max_age_seconds: float = 7200,
    pid_alive_fn: Callable[[int], bool] | None = None,
    now: datetime | float | int | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Inspect a lockfile and remove it ONLY if the PID is dead, expired, or corrupt."""
    path = Path(lock_path)
    if not path.exists():
        return {
            "stale": False,
            "removed": False,
            "pid": None,
            "reason": "no_lock",
        }

    current_dt = _coerce_now(now)
    alive_check = pid_alive_fn if pid_alive_fn is not None else _default_pid_alive

    try:
        mtime_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        raw_text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return {
            "stale": False,
            "removed": False,
            "pid": None,
            "reason": "no_lock",
        }

    pid: int | None = None
    created_dt: datetime = mtime_dt
    corrupt = False

    if not raw_text:
        corrupt = True
    else:
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            if re.fullmatch(r"\d+", raw_text):
                pid = int(raw_text)
                if pid <= 0:
                    corrupt = True
            else:
                corrupt = True
        else:
            if isinstance(parsed, dict):
                raw_pid = parsed.get("pid")
                if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
                    pid = raw_pid
                elif isinstance(raw_pid, str) and re.fullmatch(r"\d+", raw_pid.strip()):
                    pid = int(raw_pid.strip())
                    if pid <= 0:
                        corrupt = True
                else:
                    corrupt = True

                raw_created = parsed.get("created_at")
                if raw_created is not None:
                    try:
                        created_dt = _parse_iso_datetime(raw_created)
                    except (TypeError, ValueError):
                        created_dt = mtime_dt
            elif isinstance(parsed, int) and not isinstance(parsed, bool) and parsed > 0:
                pid = parsed
            else:
                corrupt = True

    def _remove_if_allowed(reason: str, lock_pid: int | None) -> dict[str, Any]:
        removed = False
        if not dry_run:
            try:
                path.unlink(missing_ok=True)
                removed = True
            except OSError:
                removed = False
        return {
            "stale": True,
            "removed": removed,
            "pid": lock_pid,
            "reason": reason,
        }

    if corrupt or pid is None:
        return _remove_if_allowed("corrupt_lock", None)

    is_alive = bool(alive_check(pid))
    if not is_alive:
        return _remove_if_allowed("dead_pid", pid)

    age_seconds = (current_dt - created_dt).total_seconds()
    if age_seconds > float(max_age_seconds):
        return _remove_if_allowed("expired_lock", pid)

    return {
        "stale": False,
        "removed": False,
        "pid": pid,
        "reason": "active_lock",
    }


# ---------------------------------------------------------------------------
# 6. Catastrophic Drop Non-Regression Guard
# ---------------------------------------------------------------------------

def check_non_regression(
    previous_cards: list[dict[str, Any]] | None,
    new_cards: list[dict[str, Any]] | None,
    *,
    min_retention_ratio: float = 0.70,
    min_absolute_cards: int = 1,
) -> dict[str, Any]:
    """Reject catastrophic card-count drops and warn on severe issuer-count collapse."""
    prev_list = [c for c in (previous_cards or []) if isinstance(c, dict)]
    new_list = [c for c in (new_cards or []) if isinstance(c, dict)]

    prev_count = len(prev_list)
    new_count = len(new_list)

    if prev_count > 0:
        retention_ratio = new_count / prev_count
    else:
        retention_ratio = 1.0 if new_count >= min_absolute_cards else 0.0

    prev_issuers = {
        str(c.get("issuer") or "").strip()
        for c in prev_list
        if str(c.get("issuer") or "").strip()
    }
    new_issuers = {
        str(c.get("issuer") or "").strip()
        for c in new_list
        if str(c.get("issuer") or "").strip()
    }
    missing_issuers = sorted(prev_issuers - new_issuers)

    reasons: list[str] = []
    warnings: list[str] = []

    if new_count < min_absolute_cards:
        reasons.append(
            f"new catalog has {new_count} cards, below minimum threshold {min_absolute_cards}"
        )
    if prev_count > 0 and retention_ratio < min_retention_ratio:
        reasons.append(
            f"catalog retention {retention_ratio:.2%} ({new_count}/{prev_count}) "
            f"below threshold {min_retention_ratio:.0%}"
        )

    if len(prev_issuers) >= 4 and len(new_issuers) < (len(prev_issuers) * 0.5):
        warnings.append(
            f"active issuer count collapsed from {len(prev_issuers)} to {len(new_issuers)} "
            f"(>50% drop; missing: {', '.join(missing_issuers)})"
        )

    passed = len(reasons) == 0
    return {
        "passed": passed,
        "ok": passed,
        "previous_count": prev_count,
        "new_count": new_count,
        "retention_ratio": round(retention_ratio, 4),
        "min_retention_ratio": float(min_retention_ratio),
        "min_absolute_cards": int(min_absolute_cards),
        "previous_issuer_count": len(prev_issuers),
        "new_issuer_count": len(new_issuers),
        "missing_issuers": missing_issuers,
        "reasons": reasons,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 7. Atomic JSON Writes & Artifact Validation Helpers
# ---------------------------------------------------------------------------

def atomic_write_json(path: str | Path, payload: Any) -> Path:
    """Atomically write UTF-8 pretty JSON via temp file in the same directory + os.replace()."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target


def _load_json_file(path: Path) -> tuple[Any, str | None]:
    if not path.exists():
        return None, "missing"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return None, "corrupt_json"


def _load_valid_cards(path: Path) -> tuple[list[dict[str, Any]] | None, str | None]:
    raw, err = _load_json_file(path)
    if err is not None:
        return None, err
    if not isinstance(raw, list) or len(raw) == 0 or not all(isinstance(c, dict) for c in raw):
        return None, "invalid_schema"
    return raw, None


def _is_valid_quality(raw: Any) -> bool:
    return (
        isinstance(raw, dict)
        and isinstance(raw.get("record_count"), int)
        and isinstance(raw.get("issuer_counts"), dict)
        and isinstance(raw.get("populated_fields"), dict)
    )


def _is_valid_changelog(raw: Any) -> bool:
    return (
        isinstance(raw, dict)
        and isinstance(raw.get("events"), list)
        and (raw.get("total_cards") is None or isinstance(raw.get("total_cards"), int))
    )


def _is_valid_insights(raw: Any) -> bool:
    return (
        isinstance(raw, dict)
        and isinstance(raw.get("articles"), list)
        and len(raw["articles"]) > 0
        and isinstance(raw.get("total_cards"), int)
    )


def _is_valid_transfers(raw: Any) -> bool:
    return (
        isinstance(raw, dict)
        and isinstance(raw.get("partner_summary"), list)
        and isinstance(raw.get("cards_with_transfers"), list)
        and isinstance(raw.get("lounge_directory"), list)
        and isinstance(raw.get("total_cards"), int)
    )


def _build_quality_summary(cards: list[dict[str, Any]]) -> dict[str, Any]:
    issuer_counts: Counter[str] = Counter()
    populated: Counter[str] = Counter()
    mitc_enriched = 0

    for card in cards:
        issuer = str(card.get("issuer") or "Unknown").strip() or "Unknown"
        issuer_counts[issuer] += 1
        for field in QUALITY_TRACKED_FIELDS:
            value = card.get(field)
            if value is not None and value != [] and value != {}:
                populated[field] += 1
        if card.get("mitc_documents"):
            mitc_enriched += 1

    return {
        "record_count": len(cards),
        "issuer_counts": dict(sorted(issuer_counts.items())),
        "populated_fields": dict(sorted(populated.items())),
        "mitc_enriched_cards": mitc_enriched,
    }


def _build_baseline_changelog(cards: list[dict[str, Any]]) -> dict[str, Any]:
    from pipeline import changelog as changelog_mod

    events = changelog_mod.diff_snapshots(cards, cards)
    return {
        "generated_at": _utc_iso(),
        "total_cards": len(cards),
        "events": events,
    }


# ---------------------------------------------------------------------------
# 8. AutoHealer Orchestrator
# ---------------------------------------------------------------------------

class AutoHealer:
    """Operational self-healing orchestrator for catalog artifacts, locks, freshness, and circuit breakers."""

    def __init__(
        self,
        repo_root: str | Path = ROOT,
        state_path: str | Path | None = None,
        circuit_breaker: IssuerCircuitBreaker | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.state_path = (
            Path(state_path)
            if state_path is not None
            else self.repo_root / "artifacts" / "auto_heal_state.json"
        )
        self.last_report: dict[str, Any] | None = None

        if circuit_breaker is not None:
            self.circuit_breaker = circuit_breaker
        else:
            loaded_state = self.load_state()
            cb_data = loaded_state.get("circuit_breaker") if isinstance(loaded_state, dict) else None
            self.circuit_breaker = IssuerCircuitBreaker.from_dict(cb_data)
            if isinstance(loaded_state, dict) and isinstance(loaded_state.get("last_report"), dict):
                self.last_report = loaded_state["last_report"]

    def load_state(self) -> dict[str, Any]:
        raw, err = _load_json_file(self.state_path)
        if err is not None or not isinstance(raw, dict):
            return {}
        return raw

    def save_state(self, last_report: dict[str, Any] | None = None) -> Path:
        if last_report is not None:
            self.last_report = last_report
        payload = {
            "updated_at": _utc_iso(),
            "circuit_breaker": self.circuit_breaker.to_dict(),
            "last_report": self.last_report,
        }
        return atomic_write_json(self.state_path, payload)

    def heal_artifacts(
        self,
        data_dir: str | Path | None = None,
        docs_data_dir: str | Path | None = None,
        backup_dir: str | Path | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Validate and repair primary and derived catalog JSON artifacts from verified cards.json."""
        data_path = Path(data_dir) if data_dir is not None else self.repo_root / "data"
        docs_path = (
            Path(docs_data_dir) if docs_data_dir is not None else self.repo_root / "docs" / "data"
        )
        bkp_path = (
            Path(backup_dir)
            if backup_dir is not None
            else self.repo_root / "artifacts" / "backups"
        )

        data_cards_path = data_path / "cards.json"
        docs_cards_path = docs_path / "cards.json"
        backup_cards_path = bkp_path / "cards.json"
        docs_quality_path = docs_path / "quality.json"
        docs_changelog_path = docs_path / "changelog.json"
        docs_insights_path = docs_path / "insights.json"
        docs_transfers_path = docs_path / "transfers.json"

        artifacts: dict[str, str] = {}
        issues: list[dict[str, Any]] = []
        repairs_applied: list[dict[str, Any]] = []
        planned_repairs: list[dict[str, Any]] = []
        unresolved_issues: list[dict[str, Any]] = []

        def _record_repair(artifact: str, problem: str, action: str, write_fn: Callable[[], Any]) -> None:
            entry = {"artifact": artifact, "problem": problem, "action": action}
            issues.append(entry)
            if dry_run:
                artifacts[artifact] = "needs_repair"
                planned_repairs.append(entry)
            else:
                write_fn()
                artifacts[artifact] = "repaired"
                repairs_applied.append(entry)

        def _record_unresolved(artifact: str, problem: str, details: Any = None) -> None:
            entry: dict[str, Any] = {"artifact": artifact, "problem": problem}
            if details is not None:
                entry["details"] = details
            issues.append(entry)
            unresolved_issues.append(entry)
            artifacts[artifact] = "unresolvable"

        data_cards, data_err = _load_valid_cards(data_cards_path)
        docs_cards, docs_err = _load_valid_cards(docs_cards_path)
        backup_cards, _backup_err = _load_valid_cards(backup_cards_path)

        cards: list[dict[str, Any]] | None = None
        data_blocked_by_regression = False

        # 1. Verify or restore data/cards.json
        if data_cards is not None:
            cards = data_cards
            artifacts["data/cards.json"] = "ok"
            # Guard backup against catastrophic catalog drops before refreshing backup
            backup_safe = True
            if backup_cards is not None:
                bkp_guard = check_non_regression(backup_cards, data_cards)
                if not bkp_guard["passed"]:
                    backup_safe = False
            if docs_cards is not None:
                docs_guard = check_non_regression(docs_cards, data_cards)
                if not docs_guard["passed"]:
                    backup_safe = False
                    data_blocked_by_regression = True
            if not dry_run and backup_safe and backup_cards != data_cards:
                atomic_write_json(backup_cards_path, data_cards)
        else:
            restore_source_name: str | None = None
            restored_cards: list[dict[str, Any]] | None = None
            if docs_cards is not None:
                restore_source_name = "docs/data/cards.json"
                restored_cards = docs_cards
            elif backup_cards is not None:
                restore_source_name = "backup/cards.json"
                restored_cards = backup_cards

            if restored_cards is not None and restore_source_name is not None:
                cards = restored_cards

                def _restore_data_cards(src_cards: list[dict[str, Any]] = restored_cards) -> None:
                    atomic_write_json(data_cards_path, src_cards)
                    if backup_cards != src_cards:
                        atomic_write_json(backup_cards_path, src_cards)

                _record_repair(
                    "data/cards.json",
                    data_err or "corrupt",
                    f"restore_from_{restore_source_name}",
                    _restore_data_cards,
                )
            else:
                _record_unresolved("data/cards.json", data_err or "missing_no_restore_source")

        # If no verified cards exist anywhere, report remaining derived files as unresolvable
        if cards is None:
            if docs_err is not None:
                _record_unresolved("docs/data/cards.json", docs_err)
            for name, path, validator in (
                ("docs/data/quality.json", docs_quality_path, _is_valid_quality),
                ("docs/data/changelog.json", docs_changelog_path, _is_valid_changelog),
                ("docs/data/insights.json", docs_insights_path, _is_valid_insights),
                ("docs/data/transfers.json", docs_transfers_path, _is_valid_transfers),
            ):
                raw, err = _load_json_file(path)
                if err is not None or not validator(raw):
                    _record_unresolved(name, err or "invalid_schema")
                else:
                    artifacts[name] = "ok"
            return {
                "dry_run": dry_run,
                "cards_count": 0,
                "artifacts": artifacts,
                "issues": issues,
                "repairs_applied": repairs_applied,
                "planned_repairs": planned_repairs,
                "unresolved_issues": unresolved_issues,
            }

        # 2. Verify or repair docs/data/cards.json
        if docs_cards is None:
            _record_repair(
                "docs/data/cards.json",
                docs_err or "corrupt",
                "sync_from_data_cards",
                lambda: atomic_write_json(docs_cards_path, cards),
            )
        elif docs_cards != cards:
            guard = check_non_regression(docs_cards, cards)
            if guard["passed"]:
                _record_repair(
                    "docs/data/cards.json",
                    "out_of_sync",
                    "sync_from_data_cards",
                    lambda: atomic_write_json(docs_cards_path, cards),
                )
            else:
                _record_unresolved(
                    "docs/data/cards.json",
                    "non_regression_blocked",
                    details=guard,
                )
        else:
            artifacts["docs/data/cards.json"] = "ok"

        # Use the non-regressed card set for derived artifacts if data/cards.json regressed
        verified_cards = docs_cards if (data_blocked_by_regression and docs_cards is not None) else cards

        # 3. Verify or regenerate docs/data/quality.json
        quality_raw, quality_err = _load_json_file(docs_quality_path)
        if quality_err is not None or not _is_valid_quality(quality_raw):
            _record_repair(
                "docs/data/quality.json",
                quality_err or "invalid_schema",
                "rebuild_quality_from_cards",
                lambda: atomic_write_json(docs_quality_path, _build_quality_summary(verified_cards)),
            )
        else:
            artifacts["docs/data/quality.json"] = "ok"

        # 4. Verify or regenerate docs/data/changelog.json
        changelog_raw, changelog_err = _load_json_file(docs_changelog_path)
        if changelog_err is not None or not _is_valid_changelog(changelog_raw):
            regenerated_changelog = _build_baseline_changelog(verified_cards)
            _record_repair(
                "docs/data/changelog.json",
                changelog_err or "invalid_schema",
                "regenerate_baseline_changelog",
                lambda payload=regenerated_changelog: atomic_write_json(docs_changelog_path, payload),
            )
            effective_changelog: dict[str, Any] = regenerated_changelog
        else:
            artifacts["docs/data/changelog.json"] = "ok"
            effective_changelog = changelog_raw

        # 5. Verify or regenerate docs/data/insights.json
        insights_raw, insights_err = _load_json_file(docs_insights_path)
        if insights_err is not None or not _is_valid_insights(insights_raw):
            def _write_insights() -> None:
                from pipeline import insights as insights_mod

                payload = insights_mod.generate_insights(verified_cards, effective_changelog)
                atomic_write_json(docs_insights_path, payload)

            _record_repair(
                "docs/data/insights.json",
                insights_err or "invalid_schema",
                "regenerate_insights_from_cards",
                _write_insights,
            )
        else:
            artifacts["docs/data/insights.json"] = "ok"

        # 6. Verify or regenerate docs/data/transfers.json
        transfers_raw, transfers_err = _load_json_file(docs_transfers_path)
        if transfers_err is not None or not _is_valid_transfers(transfers_raw):
            def _write_transfers() -> None:
                from pipeline import transfer_partners as transfer_partners_mod

                payload = transfer_partners_mod.build_transfer_and_lounge_data(verified_cards)
                atomic_write_json(docs_transfers_path, payload)

            _record_repair(
                "docs/data/transfers.json",
                transfers_err or "invalid_schema",
                "regenerate_transfers_from_cards",
                _write_transfers,
            )
        else:
            artifacts["docs/data/transfers.json"] = "ok"

        return {
            "dry_run": dry_run,
            "cards_count": len(verified_cards),
            "artifacts": artifacts,
            "issues": issues,
            "repairs_applied": repairs_applied,
            "planned_repairs": planned_repairs,
            "unresolved_issues": unresolved_issues,
        }

    def check_freshness(
        self,
        cards: list[dict[str, Any]] | None,
        *,
        stale_days: int = 14,
        now: datetime | float | int | str | None = None,
    ) -> dict[str, Any]:
        """Audit catalog card freshness against a `stale_days` SLA threshold."""
        current_dt = _coerce_now(now)
        cutoff_dt = current_dt - timedelta(days=stale_days)

        card_list = [c for c in (cards or []) if isinstance(c, dict)]
        fresh_cards = 0
        stale_cards = 0
        unknown_timestamp_cards = 0
        oldest_dt: datetime | None = None
        newest_dt: datetime | None = None
        stale_issuers: set[str] = set()

        for card in card_list:
            raw_ts = card.get("last_fetched_at") or card.get("extracted_at")
            if not isinstance(raw_ts, str) or not raw_ts.strip():
                unknown_timestamp_cards += 1
                continue
            try:
                parsed_dt = _parse_iso_datetime(raw_ts)
            except (TypeError, ValueError):
                unknown_timestamp_cards += 1
                continue

            if oldest_dt is None or parsed_dt < oldest_dt:
                oldest_dt = parsed_dt
            if newest_dt is None or parsed_dt > newest_dt:
                newest_dt = parsed_dt

            if parsed_dt < cutoff_dt:
                stale_cards += 1
                issuer = str(card.get("issuer") or "").strip()
                if issuer:
                    stale_issuers.add(issuer)
            else:
                fresh_cards += 1

        return {
            "total_cards": len(card_list),
            "fresh_cards": fresh_cards,
            "stale_cards": stale_cards,
            "unknown_timestamp_cards": unknown_timestamp_cards,
            "stale_days_threshold": int(stale_days),
            "oldest_fetch_at": oldest_dt.isoformat() if oldest_dt is not None else None,
            "newest_fetch_at": newest_dt.isoformat() if newest_dt is not None else None,
            "stale_issuers": sorted(stale_issuers),
        }

    def run_health_check(
        self,
        *,
        data_dir: str | Path | None = None,
        docs_data_dir: str | Path | None = None,
        backup_dir: str | Path | None = None,
        lock_path: str | Path | None = None,
        stale_days: int = 14,
        repair: bool = True,
        dry_run: bool = False,
        now: datetime | float | int | str | None = None,
    ) -> dict[str, Any]:
        """Run end-to-end health check and optional auto-healing across locks, artifacts, freshness, and breakers."""
        current_dt = _coerce_now(now)
        effective_dry_run = bool(dry_run or not repair)

        data_path = Path(data_dir) if data_dir is not None else self.repo_root / "data"
        docs_path = (
            Path(docs_data_dir) if docs_data_dir is not None else self.repo_root / "docs" / "data"
        )
        bkp_path = (
            Path(backup_dir)
            if backup_dir is not None
            else self.repo_root / "artifacts" / "backups"
        )

        lock_report: dict[str, Any] | None = None
        if lock_path is not None:
            lock_report = heal_stale_lock(
                lock_path,
                now=current_dt,
                dry_run=effective_dry_run,
            )

        artifacts_report = self.heal_artifacts(
            data_dir=data_path,
            docs_data_dir=docs_path,
            backup_dir=bkp_path,
            dry_run=effective_dry_run,
        )

        cards_for_freshness, _ = _load_valid_cards(data_path / "cards.json")
        if cards_for_freshness is None:
            cards_for_freshness, _ = _load_valid_cards(docs_path / "cards.json")
        if cards_for_freshness is None:
            cards_for_freshness, _ = _load_valid_cards(bkp_path / "cards.json")

        freshness_report = self.check_freshness(
            cards_for_freshness or [],
            stale_days=stale_days,
            now=current_dt,
        )
        cb_status = self.circuit_breaker.get_status(now=current_dt)

        unresolved_count = (
            len(artifacts_report["unresolved_issues"])
            + (1 if (lock_report and lock_report["stale"] and not lock_report["removed"]) else 0)
            + (1 if freshness_report["stale_cards"] > 0 else 0)
            + cb_status["open_count"]
        )
        repairs_applied_count = (
            len(artifacts_report["repairs_applied"])
            + (1 if (lock_report and lock_report["removed"]) else 0)
        )
        planned_repairs_count = (
            len(artifacts_report["planned_repairs"])
            + (1 if (lock_report and lock_report["stale"] and not lock_report["removed"]) else 0)
        )

        if unresolved_count > 0 or planned_repairs_count > 0:
            status = "degraded"
        elif repairs_applied_count > 0:
            status = "healed"
        else:
            status = "healthy"

        report: dict[str, Any] = {
            "checked_at": current_dt.isoformat(),
            "status": status,
            "dry_run": effective_dry_run,
            "lock": lock_report,
            "artifacts": artifacts_report,
            "freshness": freshness_report,
            "circuit_breaker": cb_status,
        }

        if not effective_dry_run:
            self.save_state(last_report=report)

        return report


# ---------------------------------------------------------------------------
# 9. CLI Entrypoint
# ---------------------------------------------------------------------------

def _format_human_report(report: dict[str, Any]) -> str:
    lines = [
        f"Auto-Heal Status: {report['status'].upper()} (dry_run={report['dry_run']})",
        f"Checked At: {report['checked_at']}",
    ]
    artifacts = report.get("artifacts") or {}
    lines.append(
        f"Artifacts: {artifacts.get('cards_count', 0)} cards | "
        f"repairs_applied={len(artifacts.get('repairs_applied') or [])} | "
        f"planned_repairs={len(artifacts.get('planned_repairs') or [])} | "
        f"unresolved={len(artifacts.get('unresolved_issues') or [])}"
    )
    freshness = report.get("freshness") or {}
    lines.append(
        f"Freshness (SLA {freshness.get('stale_days_threshold')}d): "
        f"fresh={freshness.get('fresh_cards', 0)}, "
        f"stale={freshness.get('stale_cards', 0)}, "
        f"unknown={freshness.get('unknown_timestamp_cards', 0)}"
    )
    if report.get("lock") is not None:
        lock = report["lock"]
        lines.append(
            f"Lock: stale={lock['stale']}, removed={lock['removed']}, "
            f"pid={lock['pid']}, reason={lock['reason']}"
        )
    cb = report.get("circuit_breaker") or {}
    lines.append(
        f"Circuit Breakers: open={cb.get('open_count', 0)}, half_open={cb.get('half_open_count', 0)}"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit and auto-heal MFAPIs Credit Card ETL artifacts, locks, and freshness."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Run read-only dry-run health audit without writing files (default).",
    )
    mode.add_argument(
        "--repair",
        action="store_true",
        help="Actively auto-heal stale locks and corrupt/missing/out-of-sync artifacts.",
    )
    parser.add_argument(
        "--stale-days",
        type=int,
        default=14,
        help="Freshness SLA threshold in days (default: 14).",
    )
    parser.add_argument(
        "--lock-path",
        type=Path,
        default=None,
        help="Optional path to ETL lockfile to inspect/heal.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=ROOT,
        help="Repository root directory (defaults to project root).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override data/ directory path.",
    )
    parser.add_argument(
        "--docs-data-dir",
        type=Path,
        default=None,
        help="Override docs/data/ directory path.",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Override backup directory path.",
    )
    parser.add_argument(
        "--state-path",
        type=Path,
        default=None,
        help="Override auto_heal_state.json path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON report to stdout.",
    )
    args = parser.parse_args(argv)

    repair_mode = bool(args.repair)
    dry_run = not repair_mode

    healer = AutoHealer(
        repo_root=args.repo_root,
        state_path=args.state_path,
    )
    report = healer.run_health_check(
        data_dir=args.data_dir,
        docs_data_dir=args.docs_data_dir,
        backup_dir=args.backup_dir,
        lock_path=args.lock_path,
        stale_days=args.stale_days,
        repair=repair_mode,
        dry_run=dry_run,
    )

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(_format_human_report(report))

    return 0 if report["status"] in ("healthy", "healed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
