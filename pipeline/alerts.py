"""Alert dispatcher for credit card changelog and devaluation events."""
import argparse
from collections import OrderedDict
from email.message import EmailMessage
import json
import os
from pathlib import Path
import smtplib
import sys
import urllib.error
import urllib.request


DEFAULT_CHANGELOG_PATH = Path("docs/data/changelog.json")
TELEGRAM_MAX_LENGTH = 4000
DISCORD_MAX_LENGTH = 1950


def load_changelog(path):
    """Load changelog.json ({generated_at, total_cards, events: [...]}) from disk."""
    changelog_path = Path(path)
    raw = json.loads(changelog_path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return {
            "generated_at": None,
            "total_cards": None,
            "events": list(raw),
        }
    if not isinstance(raw, dict):
        raise ValueError(f"Unexpected changelog format in {changelog_path}: expected object or list")
    events = raw.get("events")
    return {
        "generated_at": raw.get("generated_at"),
        "total_cards": raw.get("total_cards"),
        "events": list(events) if isinstance(events, list) else [],
    }


def filter_events(events, only_devaluations=True):
    """Filter changelog events to devaluations when only_devaluations=True, else return all."""
    items = list(events or [])
    if not only_devaluations:
        return items
    return [
        event
        for event in items
        if isinstance(event, dict)
        and str(event.get("impact") or "").strip().lower() == "devaluation"
    ]


def _plural(count, singular, plural=None):
    if count == 1:
        return singular
    return plural or f"{singular}s"


def _format_value(value):
    if value is None:
        return "not disclosed"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else f"{value:g}"
    if isinstance(value, str):
        cleaned = " ".join(value.split())
        return cleaned if cleaned else "not disclosed"
    if isinstance(value, list):
        if not value:
            return "none"
        if all(isinstance(item, (str, int, float, bool)) or item is None for item in value):
            return ", ".join(_format_value(item) for item in value)
        return f"{len(value)} {_plural(len(value), 'rule')}"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def format_alert_message(events):
    """Build a concise, readable summary grouped by card."""
    items = [e for e in (events or []) if isinstance(e, dict)]
    if not items:
        return ""

    groups = OrderedDict()
    for event in items:
        issuer = (event.get("issuer") or "").strip() or "Unknown issuer"
        card_name = (event.get("card_name") or "").strip() or "Unknown card"
        card_key = str(event.get("card_id") or "").strip() or f"{issuer}::{card_name}"
        group = groups.get(card_key)
        if group is None:
            group = {
                "issuer": issuer,
                "card_name": card_name,
                "source_url": (event.get("source_url") or "").strip() or None,
                "events": [],
            }
            groups[card_key] = group
        elif not group["source_url"] and event.get("source_url"):
            group["source_url"] = str(event["source_url"]).strip() or None
        group["events"].append(event)

    total_events = len(items)
    total_cards = len(groups)
    devaluation_count = sum(
        1 for event in items if str(event.get("impact") or "").strip().lower() == "devaluation"
    )
    all_devaluations = devaluation_count == total_events

    if all_devaluations:
        header = (
            f"MFAPIs Credit Card Devaluation Alert: "
            f"{total_events} {_plural(total_events, 'devaluation')} "
            f"across {total_cards} {_plural(total_cards, 'card')}"
        )
    elif devaluation_count > 0:
        header = (
            f"MFAPIs Credit Card Catalog Alert: "
            f"{total_events} {_plural(total_events, 'change')} "
            f"({devaluation_count} {_plural(devaluation_count, 'devaluation')}) "
            f"across {total_cards} {_plural(total_cards, 'card')}"
        )
    else:
        header = (
            f"MFAPIs Credit Card Catalog Alert: "
            f"{total_events} {_plural(total_events, 'change')} "
            f"across {total_cards} {_plural(total_cards, 'card')}"
        )

    lines = [header]
    for group in groups.values():
        change_parts = []
        for event in group["events"]:
            field = str(event.get("field") or "unknown_field").strip()
            old_text = _format_value(event.get("old_value"))
            new_text = _format_value(event.get("new_value"))
            part = f"{field} {old_text} -> {new_text}"
            if not all_devaluations:
                impact = str(event.get("impact") or "").strip().lower()
                if impact:
                    part = f"{part} ({impact})"
            change_parts.append(part)
        changes_summary = "; ".join(change_parts)
        url_part = f" [{group['source_url']}]" if group["source_url"] else ""
        lines.append(f"- {group['issuer']} — {group['card_name']}: {changes_summary}{url_part}")

    return "\n".join(lines)


def _chunk_message(message, max_len):
    if len(message) <= max_len:
        return [message]
    chunks = []
    current = []
    current_len = 0
    for line in message.splitlines():
        if len(line) > max_len:
            if current:
                chunks.append("\n".join(current))
                current = []
                current_len = 0
            for idx in range(0, len(line), max_len):
                chunks.append(line[idx : idx + max_len])
            continue
        added = len(line) if not current else len(line) + 1
        if current and current_len + added > max_len:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += added
    if current:
        chunks.append("\n".join(current))
    return chunks


def _post_json(url, payload, timeout=15):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MFAPIsAlerts/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            raw_body = response.read().decode("utf-8", errors="replace")
            if status >= 400:
                raise RuntimeError(f"HTTP {status}: {raw_body}")
            return status, raw_body
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(f"HTTP {exc.code}: {err_body}") from exc


def send_telegram(token, chat_id, message, *, timeout=15, post_fn=None):
    """Send alert message via Telegram Bot API."""
    sender = post_fn or _post_json
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    responses = []
    for chunk in _chunk_message(message, TELEGRAM_MAX_LENGTH):
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "disable_web_page_preview": True,
        }
        responses.append(sender(url, payload, timeout=timeout))
    return responses


def send_webhook(webhook_url, message, *, events=None, timeout=15, post_fn=None):
    """Send alert message to a generic, Slack, or Discord JSON webhook."""
    sender = post_fn or _post_json
    lower_url = webhook_url.lower()
    if "discord.com/api/webhooks" in lower_url or "discordapp.com/api/webhooks" in lower_url:
        responses = []
        for chunk in _chunk_message(message, DISCORD_MAX_LENGTH):
            responses.append(sender(webhook_url, {"content": chunk}, timeout=timeout))
        return responses

    content = message if len(message) <= 2000 else message[:1997] + "..."
    payload = {
        "text": message,
        "content": content,
        "event_count": len(events) if events is not None else None,
        "events": list(events) if events is not None else [],
    }
    return sender(webhook_url, payload, timeout=timeout)


def send_email(
    *,
    host,
    port,
    to_addrs,
    message,
    subject=None,
    from_addr=None,
    user=None,
    password=None,
    timeout=15,
    smtp_factory=None,
):
    """Send alert message over SMTP."""
    if isinstance(to_addrs, str):
        recipients = [addr.strip() for addr in to_addrs.split(",") if addr.strip()]
    else:
        recipients = [str(addr).strip() for addr in to_addrs if str(addr).strip()]
    if not recipients:
        raise ValueError("ALERT_EMAIL_TO must specify at least one recipient")

    resolved_port = int(port)
    resolved_from = (from_addr or "").strip() or (user or "").strip() or "mfapis-alerts@localhost"
    resolved_subject = (
        subject
        or (message.splitlines()[0] if message else "MFAPIs Credit Card Devaluation Alert")
    )

    msg = EmailMessage()
    msg["Subject"] = resolved_subject
    msg["From"] = resolved_from
    msg["To"] = ", ".join(recipients)
    msg.set_content(message)

    if smtp_factory is not None:
        client = smtp_factory(host, resolved_port, timeout=timeout)
    elif resolved_port == 465:
        client = smtplib.SMTP_SSL(host, resolved_port, timeout=timeout)
    else:
        client = smtplib.SMTP(host, resolved_port, timeout=timeout)

    with client as server:
        if resolved_port != 465:
            server.ehlo()
            if server.has_extn("starttls"):
                server.starttls()
                server.ehlo()
        if user and password:
            server.login(user, password)
        server.send_message(msg)


def _env_str(env, key):
    return str(env.get(key) or "").strip()


def get_configured_channels(env=None):
    """Return list of alert channel names configured via environment variables."""
    source = os.environ if env is None else env
    channels = []
    if _env_str(source, "TELEGRAM_BOT_TOKEN") and _env_str(source, "TELEGRAM_CHAT_ID"):
        channels.append("telegram")
    if _env_str(source, "ALERT_WEBHOOK_URL"):
        channels.append("webhook")
    if _env_str(source, "SMTP_HOST") and _env_str(source, "ALERT_EMAIL_TO"):
        channels.append("email")
    return channels


def dispatch_alerts(events, *, env=None, dry_run=False, timeout=15, post_fn=None, smtp_factory=None):
    """Format and dispatch alerts to all configured channels."""
    source = os.environ if env is None else env
    items = list(events or [])
    configured = get_configured_channels(source)

    if not items:
        return {
            "status": "no_events",
            "event_count": 0,
            "configured_channels": configured,
            "sent": [],
            "errors": [],
            "message": "",
        }

    message = format_alert_message(items)

    if dry_run:
        return {
            "status": "dry_run",
            "event_count": len(items),
            "configured_channels": configured,
            "sent": [],
            "errors": [],
            "message": message,
        }

    if not configured:
        return {
            "status": "no_channels",
            "event_count": len(items),
            "configured_channels": [],
            "sent": [],
            "errors": [],
            "message": message,
        }

    sent = []
    errors = []

    if "telegram" in configured:
        try:
            send_telegram(
                _env_str(source, "TELEGRAM_BOT_TOKEN"),
                _env_str(source, "TELEGRAM_CHAT_ID"),
                message,
                timeout=timeout,
                post_fn=post_fn,
            )
            sent.append("telegram")
        except Exception as exc:
            errors.append({"channel": "telegram", "error": str(exc)})

    if "webhook" in configured:
        try:
            send_webhook(
                _env_str(source, "ALERT_WEBHOOK_URL"),
                message,
                events=items,
                timeout=timeout,
                post_fn=post_fn,
            )
            sent.append("webhook")
        except Exception as exc:
            errors.append({"channel": "webhook", "error": str(exc)})

    if "email" in configured:
        try:
            port_raw = _env_str(source, "SMTP_PORT")
            smtp_port = int(port_raw) if port_raw else 587
            send_email(
                host=_env_str(source, "SMTP_HOST"),
                port=smtp_port,
                to_addrs=_env_str(source, "ALERT_EMAIL_TO"),
                message=message,
                from_addr=_env_str(source, "ALERT_EMAIL_FROM") or None,
                user=_env_str(source, "SMTP_USER") or None,
                password=_env_str(source, "SMTP_PASS") or None,
                timeout=timeout,
                smtp_factory=smtp_factory,
            )
            sent.append("email")
        except Exception as exc:
            errors.append({"channel": "email", "error": str(exc)})

    if sent and not errors:
        status = "sent"
    elif sent and errors:
        status = "partial"
    else:
        status = "failed"

    return {
        "status": status,
        "event_count": len(items),
        "configured_channels": configured,
        "sent": sent,
        "errors": errors,
        "message": message,
    }


def cli(argv=None):
    parser = argparse.ArgumentParser(
        description="Send credit card changelog / devaluation alerts via Telegram, Webhook, or SMTP."
    )
    parser.add_argument(
        "--changelog",
        type=Path,
        default=DEFAULT_CHANGELOG_PATH,
        help="Path to changelog.json (default: docs/data/changelog.json)",
    )
    parser.add_argument(
        "--only-devaluations",
        action="store_true",
        help="Only alert on events with impact == 'devaluation'",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print formatted alert without delivering to any channel",
    )
    args = parser.parse_args(argv)

    try:
        changelog = load_changelog(args.changelog)
    except FileNotFoundError:
        print(f"Changelog file not found: {args.changelog}", file=sys.stderr)
        return 1

    matching = filter_events(changelog["events"], only_devaluations=args.only_devaluations)
    result = dispatch_alerts(matching, dry_run=args.dry_run)

    if result["status"] == "no_events":
        print("No matching changelog events; no alert sent.")
        return 0

    print(result["message"])

    if result["status"] == "dry_run":
        channels = ", ".join(result["configured_channels"]) or "none"
        print(f"\n[dry-run] Alert not sent (configured channels: {channels}).")
        return 0

    if result["status"] == "no_channels":
        print("\nNo alert channels configured; skipping delivery.")
        return 0

    if result["sent"]:
        print(f"\nAlert sent via: {', '.join(result['sent'])}.")

    if result["errors"]:
        for err in result["errors"]:
            print(f"Alert delivery failed for {err['channel']}: {err['error']}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
