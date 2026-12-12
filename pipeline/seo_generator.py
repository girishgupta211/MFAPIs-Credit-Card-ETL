"""Static programmatic SEO generator for India Credit Cards catalog.

Generates lightweight, Apple-minimalist static HTML pages with full OpenGraph
metadata and schema.org ``FinancialProduct`` JSON-LD:
  - Individual card pages: ``<output>/cards/<slug>/index.html``
  - High-intent category pages: ``<output>/best/<category>/index.html``
  - Head-to-head comparison pages: ``<output>/compare/<slug-a>-vs-<slug-b>/index.html``
  - ``<output>/sitemap.xml`` and ``<output>/robots.txt``

CLI usage:
  python -m pipeline.seo_generator \\
      --input data/cards.json \\
      --output docs \\
      --base-url https://girishgupta211.github.io/MFAPIs-Credit-Card-ETL
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html
from itertools import combinations
import json
from pathlib import Path
import re
import unicodedata
from typing import Any
import xml.etree.ElementTree as ET


DEFAULT_BASE_URL = "https://girishgupta211.github.io/MFAPIs-Credit-Card-ETL"
SITE_NAME = "India Credit Cards"
MAX_COMPARISONS = 15

# Compact Apple-minimalist stylesheet matching docs/index.html design tokens.
BASE_CSS = """\
:root {
  --bg: #ffffff;
  --surface: #f5f5f7;
  --surface-hover: #ececef;
  --ink: #1d1d1f;
  --ink-secondary: #6e6e73;
  --ink-tertiary: #86868b;
  --hairline: rgba(0, 0, 0, 0.08);
  --hairline-strong: rgba(0, 0, 0, 0.14);
  --accent: #0071e3;
  --accent-hover: #0077ed;
  --accent-soft: rgba(0, 113, 227, 0.09);
  --green: #1d7a38;
  --green-soft: rgba(29, 122, 56, 0.1);
  --radius-sm: 10px;
  --radius-md: 18px;
  --max-w: 1040px;
  --font: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Inter", "Segoe UI", Roboto, sans-serif;
}
* { box-sizing: border-box; }
html { -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }
body {
  margin: 0;
  font-family: var(--font);
  background: var(--bg);
  color: var(--ink);
  line-height: 1.5;
  font-size: 15px;
}
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.nav {
  position: sticky;
  top: 0;
  z-index: 50;
  background: rgba(255, 255, 255, 0.85);
  backdrop-filter: saturate(180%) blur(20px);
  -webkit-backdrop-filter: saturate(180%) blur(20px);
  border-bottom: 1px solid var(--hairline);
}
.nav-inner {
  max-width: var(--max-w);
  margin: 0 auto;
  padding: 0 20px;
  height: 54px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.brand {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--ink);
}
.brand-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--accent);
}
.nav-links {
  display: flex;
  align-items: center;
  gap: 16px;
  font-size: 13px;
}
.container {
  max-width: var(--max-w);
  margin: 0 auto;
  padding: 32px 20px 64px;
}
.crumb {
  font-size: 13px;
  color: var(--ink-secondary);
  margin-bottom: 16px;
}
.crumb a { color: var(--ink-secondary); }
.hero {
  padding-bottom: 24px;
  border-bottom: 1px solid var(--hairline);
  margin-bottom: 28px;
}
.eyebrow {
  font-size: 12px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--ink-secondary);
  margin-bottom: 6px;
}
h1 {
  margin: 0 0 10px;
  font-size: clamp(26px, 4vw, 38px);
  line-height: 1.15;
  letter-spacing: -0.025em;
  font-weight: 600;
}
h2 {
  margin: 32px 0 14px;
  font-size: 20px;
  letter-spacing: -0.015em;
  font-weight: 600;
}
.subtitle {
  margin: 0;
  color: var(--ink-secondary);
  font-size: 16px;
  max-width: 720px;
}
.badges {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 14px;
}
.badge {
  display: inline-flex;
  align-items: center;
  padding: 4px 10px;
  border-radius: 999px;
  background: var(--surface);
  color: var(--ink);
  font-size: 12px;
  font-weight: 500;
}
.badge-accent { background: var(--accent-soft); color: var(--accent); }
.badge-green { background: var(--green-soft); color: var(--green); }
.actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 20px;
}
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 10px 18px;
  border-radius: 999px;
  font-size: 14px;
  font-weight: 500;
  transition: background 0.15s ease;
}
.btn-primary { background: var(--accent); color: #ffffff; }
.btn-primary:hover { background: var(--accent-hover); text-decoration: none; }
.btn-secondary { background: var(--surface); color: var(--ink); }
.btn-secondary:hover { background: var(--surface-hover); text-decoration: none; }
.metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px;
  margin: 20px 0 8px;
}
.metric {
  background: var(--surface);
  border-radius: var(--radius-sm);
  padding: 14px 16px;
}
.metric-label {
  font-size: 12px;
  color: var(--ink-secondary);
  margin-bottom: 4px;
}
.metric-value {
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.01em;
}
.panel {
  background: var(--surface);
  border-radius: var(--radius-md);
  padding: 20px;
  margin-top: 12px;
}
.list {
  margin: 0;
  padding-left: 18px;
}
.list li { margin-bottom: 8px; }
.list li:last-child { margin-bottom: 0; }
.card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
  gap: 16px;
  margin-top: 20px;
}
.card-item {
  border: 1px solid var(--hairline);
  border-radius: var(--radius-md);
  padding: 18px;
  background: var(--bg);
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 12px;
}
.card-item h3 {
  margin: 4px 0 6px;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.01em;
}
.card-meta {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 8px;
  font-size: 13px;
  color: var(--ink-secondary);
}
.card-meta strong { color: var(--ink); display: block; font-size: 14px; }
.table-wrap {
  overflow-x: auto;
  border: 1px solid var(--hairline);
  border-radius: var(--radius-md);
  margin-top: 16px;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 14px;
}
th, td {
  text-align: left;
  padding: 12px 14px;
  border-bottom: 1px solid var(--hairline);
  vertical-align: top;
}
th {
  background: var(--surface);
  font-weight: 600;
  color: var(--ink);
}
tr:last-child td, tr:last-child th { border-bottom: none; }
.pill-nav {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 16px;
}
.pill {
  padding: 6px 12px;
  border-radius: 999px;
  background: var(--surface);
  color: var(--ink);
  font-size: 13px;
}
.pill.active { background: var(--ink); color: #ffffff; }
footer {
  margin-top: 56px;
  padding-top: 20px;
  border-top: 1px solid var(--hairline);
  font-size: 12px;
  color: var(--ink-tertiary);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 12px;
}
@media (max-width: 640px) {
  .container { padding: 20px 16px 48px; }
  .nav-links { gap: 10px; font-size: 12px; }
}
"""


def slugify(text: str) -> str:
    """Convert arbitrary text into a clean URL-safe lowercase hyphenated slug."""
    if not text:
        return ""
    cleaned = re.sub(r"[™®©]", "", str(text))
    normalized = unicodedata.normalize("NFKD", cleaned)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    lowered = ascii_text.lower()
    replaced = re.sub(r"[^a-z0-9]+", "-", lowered)
    return re.sub(r"-{2,}", "-", replaced).strip("-")


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if v is not None and str(v).strip()]
    return []


def _card_categories(card: dict[str, Any]) -> list[str]:
    return [c.lower() for c in _as_list(card.get("card_category"))]


def _card_networks(card: dict[str, Any]) -> list[str]:
    return _as_list(card.get("card_network"))


def _has_cashback_reward(card: dict[str, Any]) -> bool:
    for reward in card.get("rewards") or []:
        if not isinstance(reward, dict):
            continue
        rtype = str(reward.get("reward_type") or "").strip().lower()
        runit = str(reward.get("reward_unit") or "").strip().lower()
        if "cashback" in rtype or "cashback" in runit:
            return True
    return False


CATEGORY_SPECS: list[dict[str, Any]] = [
    {
        "slug": "lifetime-free",
        "title": "Best Lifetime Free Credit Cards in India",
        "short_label": "Lifetime Free",
        "description": (
            "Compare Indian credit cards with ₹0 joining fee or ₹0 annual fee, "
            "with verified fee schedules, rewards, and official bank links."
        ),
        "predicate": lambda c: c.get("joining_fee") == 0 or c.get("annual_fee") == 0,
    },
    {
        "slug": "rupay-upi",
        "title": "Best RuPay UPI Credit Cards in India",
        "short_label": "RuPay UPI",
        "description": (
            "Explore UPI-enabled and RuPay network credit cards in India for "
            "scan-and-pay merchant transactions, fees, and reward rates."
        ),
        "predicate": lambda c: bool(c.get("upi_enabled"))
        or any("rupay" in n.lower() for n in _card_networks(c)),
    },
    {
        "slug": "zero-forex",
        "title": "Best Low & Zero Forex Markup Credit Cards in India",
        "short_label": "Zero / Low Forex",
        "description": (
            "Compare Indian credit cards with forex markup of 2% or lower for "
            "international travel and foreign currency spending."
        ),
        "predicate": lambda c: c.get("forex_markup_pct") is not None
        and float(c["forex_markup_pct"]) <= 2.0,
    },
    {
        "slug": "travel-lounge",
        "title": "Best Travel & Airport Lounge Credit Cards in India",
        "short_label": "Travel & Lounge",
        "description": (
            "Discover Indian travel credit cards with complimentary domestic or "
            "international airport lounge access and travel rewards."
        ),
        "predicate": lambda c: bool(c.get("domestic_lounge_visits"))
        or bool(c.get("international_lounge_visits"))
        or "travel" in _card_categories(c),
    },
    {
        "slug": "cashback",
        "title": "Best Cashback Credit Cards in India",
        "short_label": "Cashback",
        "description": (
            "Compare cashback credit cards in India with verified cashback rates, "
            "monthly caps, annual fees, and waiver thresholds."
        ),
        "predicate": lambda c: "cashback" in _card_categories(c)
        or _has_cashback_reward(c),
    },
    {
        "slug": "fuel",
        "title": "Best Fuel Credit Cards in India",
        "short_label": "Fuel",
        "description": (
            "Compare fuel credit cards in India featuring fuel surcharge waivers, "
            "petrol pump rewards, and annual fee details."
        ),
        "predicate": lambda c: "fuel" in _card_categories(c)
        or bool(c.get("fuel_surcharge_waiver_pct")),
    },
    {
        "slug": "dining",
        "title": "Best Dining Credit Cards in India",
        "short_label": "Dining",
        "description": (
            "Find dining credit cards in India with restaurant discounts, "
            "dining reward multipliers, and fee details."
        ),
        "predicate": lambda c: "dining" in _card_categories(c),
    },
    {
        "slug": "business",
        "title": "Best Business & Corporate Credit Cards in India",
        "short_label": "Business",
        "description": (
            "Compare business and commercial credit cards in India for SMEs, "
            "entrepreneurs, and corporate expenses."
        ),
        "predicate": lambda c: "business" in _card_categories(c),
    },
]


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _format_inr(value: Any, *, zero_label: str = "₹0 (Free)") -> str:
    """Format INR currency strictly; never guess 0 when value is None."""
    if value is None:
        return "Not disclosed"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return _esc(value)
    if num == 0:
        return zero_label
    if num.is_integer():
        return f"₹{int(num):,}"
    return f"₹{num:,.2f}"


def _format_pct_clean(value: Any) -> str:
    if value is None:
        return "Not disclosed"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    formatted = f"{num:.2f}".rstrip("0").rstrip(".")
    return f"{formatted}%"


def _format_apr(card: dict[str, Any]) -> str:
    annual = card.get("interest_rate_annual_pct")
    if annual is None:
        annual = card.get("apr_annual_pct")
    monthly = card.get("interest_rate_monthly_pct")
    if annual is not None and monthly is not None:
        return f"{_format_pct_clean(annual)} p.a. ({_format_pct_clean(monthly)}/mo)"
    if annual is not None:
        return f"{_format_pct_clean(annual)} p.a."
    if monthly is not None:
        return f"{_format_pct_clean(monthly)} / month"
    return "Not disclosed"


def _format_lounge(value: Any) -> str:
    if value is None:
        return "Not disclosed"
    try:
        num = int(value)
    except (TypeError, ValueError):
        return str(value)
    if num == 0:
        return "None"
    return f"{num} / year"


def _format_fuel_waiver(card: dict[str, Any]) -> str:
    pct = card.get("fuel_surcharge_waiver_pct")
    cap = card.get("fuel_surcharge_waiver_cap")
    if pct is None and cap is None:
        return "Not disclosed"
    parts = []
    if pct is not None:
        parts.append(_format_pct_clean(pct))
    if cap is not None:
        parts.append(f"cap {_format_inr(cap, zero_label='₹0')}")
    return " · ".join(parts)


def _display_title(card: dict[str, Any]) -> str:
    issuer = str(card.get("issuer") or "").strip()
    name = str(card.get("card_name") or "Credit Card").strip()
    if issuer and not name.lower().startswith(issuer.lower()):
        return f"{issuer} {name}"
    return name


def build_card_slugs(cards: list[dict[str, Any]]) -> dict[str, str]:
    """Return a deterministic mapping of card_id -> unique URL slug."""
    used: set[str] = set()
    mapping: dict[str, str] = {}
    for idx, card in enumerate(cards):
        cid = str(card.get("card_id") or f"card-{idx}")
        base = slugify(_display_title(card)) or slugify(cid) or f"card-{idx}"
        slug = base
        if slug in used:
            short_id = slugify(cid)[:8] or str(idx)
            slug = f"{base}-{short_id}"
            suffix = 2
            while slug in used:
                slug = f"{base}-{short_id}-{suffix}"
                suffix += 1
        used.add(slug)
        mapping[cid] = slug
    return mapping


def _json_ld_script(data: dict[str, Any]) -> str:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    safe = raw.replace("</", "<\\/")
    return f'<script type="application/ld+json">{safe}</script>'


def _build_card_json_ld(card: dict[str, Any], canonical_url: str) -> dict[str, Any]:
    title = _display_title(card)
    issuer = str(card.get("issuer") or "").strip()
    description = _build_card_meta_description(card)

    ld: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "FinancialProduct",
        "name": title,
        "description": description,
        "url": canonical_url,
    }
    if issuer:
        ld["provider"] = {
            "@type": "Organization",
            "name": issuer,
        }
    categories = _as_list(card.get("card_category"))
    if categories:
        ld["category"] = ", ".join(categories)

    fee_notes: list[str] = []
    if card.get("joining_fee") is not None:
        fee_notes.append(f"Joining fee: {_format_inr(card['joining_fee'])}")
    if card.get("annual_fee") is not None:
        fee_notes.append(f"Annual fee: {_format_inr(card['annual_fee'])}")
    if card.get("annual_fee_waiver_spend") is not None:
        fee_notes.append(
            f"Fee waiver spend: {_format_inr(card['annual_fee_waiver_spend'], zero_label='₹0')}"
        )
    if card.get("forex_markup_pct") is not None:
        fee_notes.append(f"Forex markup: {_format_pct_clean(card['forex_markup_pct'])}")
    if fee_notes:
        ld["feesAndCommissionsSpecification"] = "; ".join(fee_notes)

    apr = card.get("interest_rate_annual_pct")
    if apr is None:
        apr = card.get("apr_annual_pct")
    if apr is not None:
        ld["annualPercentageRate"] = float(apr)

    if card.get("annual_fee") is not None:
        ld["offers"] = {
            "@type": "Offer",
            "priceCurrency": "INR",
            "price": float(card["annual_fee"]),
            "url": card.get("official_url") or canonical_url,
        }

    return ld


def _build_card_meta_description(card: dict[str, Any]) -> str:
    title = _display_title(card)
    parts: list[str] = []
    if card.get("annual_fee") is not None:
        parts.append(f"Annual fee {_format_inr(card['annual_fee'])}")
    if card.get("joining_fee") is not None:
        parts.append(f"Joining fee {_format_inr(card['joining_fee'])}")
    if card.get("forex_markup_pct") is not None:
        parts.append(f"Forex markup {_format_pct_clean(card['forex_markup_pct'])}")
    if card.get("domestic_lounge_visits"):
        parts.append(f"{card['domestic_lounge_visits']} domestic lounge visits")
    if parts:
        return f"{title}: " + ", ".join(parts) + ". Verified fees, rewards, eligibility, and official links."
    return f"{title}: verified fees, rewards, lounge access, eligibility, and official bank links."


def _render_layout(
    *,
    title: str,
    description: str,
    canonical_url: str,
    json_ld: dict[str, Any],
    body_html: str,
    root_rel: str,
    og_type: str = "website",
) -> str:
    escaped_title = _esc(title)
    escaped_desc = _esc(description)
    escaped_canon = _esc(canonical_url)
    ld_tag = _json_ld_script(json_ld)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{escaped_title}</title>
  <meta name="description" content="{escaped_desc}" />
  <link rel="canonical" href="{escaped_canon}" />
  <meta property="og:type" content="{_esc(og_type)}" />
  <meta property="og:site_name" content="{_esc(SITE_NAME)}" />
  <meta property="og:title" content="{escaped_title}" />
  <meta property="og:description" content="{escaped_desc}" />
  <meta property="og:url" content="{escaped_canon}" />
  {ld_tag}
  <style>{BASE_CSS}</style>
</head>
<body>
  <header class="nav">
    <div class="nav-inner">
      <a class="brand" href="{_esc(root_rel)}"><span class="brand-dot"></span>{_esc(SITE_NAME)}</a>
      <nav class="nav-links" aria-label="Primary">
        <a href="{_esc(root_rel)}">Interactive Explorer</a>
        <a href="{_esc(root_rel)}best/lifetime-free/">Lifetime Free</a>
        <a href="{_esc(root_rel)}best/travel-lounge/">Travel</a>
        <a href="{_esc(root_rel)}best/cashback/">Cashback</a>
      </nav>
    </div>
  </header>
  <main class="container">
    {body_html}
    <footer>
      <span>Data sourced from official issuer pages &amp; MITC schedules. Verify latest terms with the bank before applying.</span>
      <a href="{_esc(root_rel)}">Open Interactive Card Explorer &rarr;</a>
    </footer>
  </main>
</body>
</html>
"""


def _render_reward_item(reward: dict[str, Any]) -> str:
    rate = reward.get("reward_rate")
    unit = reward.get("reward_unit") or reward.get("reward_type") or "rewards"
    cat = reward.get("spend_category") or "General spends"
    prefix = "Up to " if reward.get("rate_is_maximum") else ""
    rate_str = f"{prefix}{rate} {unit}" if rate is not None else str(unit)
    extras: list[str] = []
    if reward.get("monthly_cap") is not None:
        extras.append(f"Monthly cap: {reward['monthly_cap']}")
    if reward.get("statement_cycle_cap") is not None:
        extras.append(f"Cycle cap: {reward['statement_cycle_cap']}")
    if reward.get("exclusions"):
        extras.append(f"Exclusions: {reward['exclusions']}")
    detail = f" — {' · '.join(extras)}" if extras else ""
    return f"<li><strong>{_esc(cat)}:</strong> {_esc(rate_str)}{_esc(detail)}</li>"


def render_card_page(
    card: dict[str, Any],
    slug: str,
    base_url: str,
) -> str:
    """Render an individual static HTML card page."""
    card_id = str(card.get("card_id") or "")
    issuer = str(card.get("issuer") or "Unknown Issuer").strip()
    card_name = str(card.get("card_name") or "Credit Card").strip()
    full_title = _display_title(card)
    canonical_url = f"{base_url}/cards/{slug}/"
    interactive_href = f"../../#card/{card_id}" if card_id else "../../"

    networks = _card_networks(card)
    categories = _as_list(card.get("card_category"))

    badges_html: list[str] = []
    for net in networks:
        badges_html.append(f'<span class="badge">{_esc(net)}</span>')
    for cat in categories:
        badges_html.append(f'<span class="badge badge-accent">{_esc(cat.title())}</span>')
    if card.get("upi_enabled"):
        badges_html.append('<span class="badge badge-green">UPI Enabled</span>')
    if card.get("joining_fee") == 0 and card.get("annual_fee") == 0:
        badges_html.append('<span class="badge badge-green">Lifetime Free</span>')

    official_url = card.get("official_url") or card.get("source_url")
    actions_parts = [
        f'<a class="btn btn-primary" href="{_esc(interactive_href)}">Open in Interactive Explorer</a>'
    ]
    if official_url:
        actions_parts.append(
            f'<a class="btn btn-secondary" href="{_esc(official_url)}" rel="noopener noreferrer" target="_blank">Official Bank Page &nearr;</a>'
        )

    metrics = [
        ("Joining Fee", _format_inr(card.get("joining_fee"))),
        ("Annual Fee", _format_inr(card.get("annual_fee"))),
        (
            "Fee Waiver Spend",
            _format_inr(card.get("annual_fee_waiver_spend"), zero_label="₹0"),
        ),
        ("Forex Markup", _format_pct_clean(card.get("forex_markup_pct"))),
        ("APR / Interest", _format_apr(card)),
        ("Domestic Lounges", _format_lounge(card.get("domestic_lounge_visits"))),
        ("International Lounges", _format_lounge(card.get("international_lounge_visits"))),
        ("Fuel Surcharge Waiver", _format_fuel_waiver(card)),
    ]
    metrics_html = "".join(
        f'<div class="metric"><div class="metric-label">{_esc(label)}</div>'
        f'<div class="metric-value">{_esc(val)}</div></div>'
        for label, val in metrics
    )

    # Structured Rewards
    rewards = [r for r in (card.get("rewards") or []) if isinstance(r, dict)]
    rewards_section_parts: list[str] = []
    if card.get("reward_point_value_inr") is not None:
        rewards_section_parts.append(
            f"<p><strong>Point Value:</strong> ₹{_esc(card['reward_point_value_inr'])} per point</p>"
        )
    if rewards:
        rewards_section_parts.append(
            '<ul class="list">' + "".join(_render_reward_item(r) for r in rewards[:12]) + "</ul>"
        )
    else:
        rewards_section_parts.append("<p>Structured reward rules not disclosed.</p>")
    exclusions = _as_list(card.get("reward_exclusions"))
    if exclusions:
        rewards_section_parts.append(
            f"<p><strong>Reward Exclusions:</strong> {_esc(', '.join(exclusions))}</p>"
        )

    # Eligibility
    elig_items: list[str] = []
    if card.get("employment_type"):
        elig_items.append(f"<li><strong>Employment Type:</strong> {_esc(card['employment_type'])}</li>")
    if card.get("minimum_age") is not None or card.get("maximum_age") is not None:
        min_a = card.get("minimum_age")
        max_a = card.get("maximum_age")
        age_str = f"{min_a} – {max_a} years" if (min_a is not None and max_a is not None) else (
            f"{min_a}+ years" if min_a is not None else f"Up to {max_a} years"
        )
        elig_items.append(f"<li><strong>Age Criteria:</strong> {_esc(age_str)}</li>")
    if card.get("minimum_annual_income") is not None:
        elig_items.append(
            f"<li><strong>Minimum Annual Income:</strong> {_esc(_format_inr(card['minimum_annual_income'], zero_label='₹0'))}</li>"
        )
    if card.get("minimum_monthly_salary") is not None:
        elig_items.append(
            f"<li><strong>Minimum Monthly Salary:</strong> {_esc(_format_inr(card['minimum_monthly_salary'], zero_label='₹0'))}</li>"
        )
    for note in _as_list(card.get("eligibility_notes"))[:6]:
        elig_items.append(f"<li>{_esc(note)}</li>")
    eligibility_html = (
        f'<ul class="list">{"".join(elig_items)}</ul>'
        if elig_items
        else "<p>Eligibility criteria not disclosed by the issuer.</p>"
    )

    # Benefits
    benefit_items: list[str] = []
    for wb in _as_list(card.get("welcome_benefits"))[:4]:
        benefit_items.append(f"<li><strong>Welcome Benefit:</strong> {_esc(wb)}</li>")
    for mb in _as_list(card.get("milestone_benefits"))[:4]:
        benefit_items.append(f"<li><strong>Milestone Benefit:</strong> {_esc(mb)}</li>")
    for ben in (card.get("benefits") or [])[:10]:
        if isinstance(ben, dict):
            btype = str(ben.get("benefit_type") or "Benefit").title()
            desc = ben.get("benefit_description") or ben.get("conditions")
            if desc:
                benefit_items.append(f"<li><strong>{_esc(btype)}:</strong> {_esc(desc)}</li>")
        elif isinstance(ben, str) and ben.strip():
            benefit_items.append(f"<li>{_esc(ben.strip())}</li>")
    benefits_html = (
        f'<ul class="list">{"".join(benefit_items)}</ul>'
        if benefit_items
        else "<p>Additional benefits not disclosed.</p>"
    )

    # Official Links
    links_items: list[str] = []
    seen_links: set[str] = set()
    for label, url in [
        ("Official Product Page", card.get("official_url")),
        ("Source URL", card.get("source_url")),
    ]:
        if url and url not in seen_links:
            seen_links.add(url)
            links_items.append(
                f'<li><a href="{_esc(url)}" rel="noopener noreferrer" target="_blank">{_esc(label)} &nearr;</a></li>'
            )
    for idx, url in enumerate(_as_list(card.get("application_links"))[:3], start=1):
        if url not in seen_links:
            seen_links.add(url)
            links_items.append(
                f'<li><a href="{_esc(url)}" rel="noopener noreferrer" target="_blank">Application Link {idx} &nearr;</a></li>'
            )
    for idx, url in enumerate(_as_list(card.get("terms_links"))[:3], start=1):
        if url not in seen_links:
            seen_links.add(url)
            links_items.append(
                f'<li><a href="{_esc(url)}" rel="noopener noreferrer" target="_blank">MITC / Terms &amp; Conditions {idx} &nearr;</a></li>'
            )
    links_html = (
        f'<ul class="list">{"".join(links_items)}</ul>'
        if links_items
        else "<p>No official links recorded.</p>"
    )

    # Matching categories for internal linking
    matching_cats = [
        spec for spec in CATEGORY_SPECS if spec["predicate"](card)
    ]
    related_cats_html = ""
    if matching_cats:
        pills = "".join(
            f'<a class="pill" href="../../best/{_esc(spec["slug"])}/">{_esc(spec["short_label"])}</a>'
            for spec in matching_cats
        )
        related_cats_html = f'<h2>Explore Related Categories</h2><div class="pill-nav">{pills}</div>'

    verified = card.get("last_verified_at") or card.get("extracted_at")
    verified_line = f" · Last verified {str(verified)[:10]}" if verified else ""

    body_html = f"""
    <div class="crumb"><a href="../../">Home</a> / <a href="../../">Cards</a> / {_esc(full_title)}</div>
    <section class="hero">
      <div class="eyebrow">{_esc(issuer)}{_esc(verified_line)}</div>
      <h1>{_esc(full_title)}</h1>
      <p class="subtitle">Verified fees, rewards, airport lounge access, eligibility, and official links for {_esc(card_name)}.</p>
      <div class="badges">{"".join(badges_html)}</div>
      <div class="actions">{"".join(actions_parts)}</div>
    </section>

    <h2>Fees &amp; Key Specifications</h2>
    <div class="metrics">{metrics_html}</div>

    <h2>Rewards Structure</h2>
    <div class="panel">{"".join(rewards_section_parts)}</div>

    <h2>Eligibility Criteria</h2>
    <div class="panel">{eligibility_html}</div>

    <h2>Benefits &amp; Perks</h2>
    <div class="panel">{benefits_html}</div>

    <h2>Official Links</h2>
    <div class="panel">{links_html}</div>

    {related_cats_html}
    """

    return _render_layout(
        title=f"{full_title} — Fees, Rewards & Review | {SITE_NAME}",
        description=_build_card_meta_description(card),
        canonical_url=canonical_url,
        json_ld=_build_card_json_ld(card, canonical_url),
        body_html=body_html,
        root_rel="../../",
        og_type="article",
    )


def _completeness_sort_key(card: dict[str, Any]) -> tuple[float, int, str, str]:
    completeness = float(card.get("completeness") or 0.0)
    richness = sum(
        1
        for flag in (
            card.get("joining_fee") is not None,
            card.get("annual_fee") is not None,
            card.get("forex_markup_pct") is not None,
            card.get("domestic_lounge_visits") is not None,
            bool(card.get("rewards")),
            bool(card.get("benefits")),
        )
        if flag
    )
    return (-completeness, -richness, str(card.get("issuer") or ""), str(card.get("card_name") or ""))


def render_category_page(
    spec: dict[str, Any],
    cards: list[dict[str, Any]],
    slug_map: dict[str, str],
    base_url: str,
) -> str:
    """Render a high-intent category listing page."""
    cat_slug = spec["slug"]
    canonical_url = f"{base_url}/best/{cat_slug}/"
    matched = sorted(
        [c for c in cards if spec["predicate"](c)],
        key=_completeness_sort_key,
    )

    pill_links = "".join(
        f'<a class="pill{" active" if s["slug"] == cat_slug else ""}" '
        f'href="../../best/{_esc(s["slug"])}/">{_esc(s["short_label"])}</a>'
        for s in CATEGORY_SPECS
    )

    if matched:
        card_items: list[str] = []
        for card in matched:
            cid = str(card.get("card_id") or "")
            cslug = slug_map[cid]
            title = _display_title(card)
            issuer = str(card.get("issuer") or "")
            card_items.append(
                f"""<article class="card-item">
                  <div>
                    <div class="eyebrow">{_esc(issuer)}</div>
                    <h3><a href="../../cards/{_esc(cslug)}/">{_esc(title)}</a></h3>
                    <div class="card-meta">
                      <div>Annual Fee<strong>{_esc(_format_inr(card.get("annual_fee")))}</strong></div>
                      <div>Joining Fee<strong>{_esc(_format_inr(card.get("joining_fee")))}</strong></div>
                      <div>Forex Markup<strong>{_esc(_format_pct_clean(card.get("forex_markup_pct")))}</strong></div>
                      <div>Dom. Lounges<strong>{_esc(_format_lounge(card.get("domestic_lounge_visits")))}</strong></div>
                    </div>
                  </div>
                  <div class="actions" style="margin-top:0">
                    <a class="btn btn-secondary" href="../../cards/{_esc(cslug)}/">Details</a>
                    <a class="btn btn-primary" href="../../#card/{_esc(cid)}">Explore</a>
                  </div>
                </article>"""
            )
        grid_html = f'<div class="card-grid">{"".join(card_items)}</div>'
    else:
        grid_html = '<div class="panel"><p>No cards currently match this category in the dataset.</p></div>'

    item_list_elements = []
    for pos, card in enumerate(matched[:50], start=1):
        cid = str(card.get("card_id") or "")
        cslug = slug_map[cid]
        c_url = f"{base_url}/cards/{cslug}/"
        item_ld = _build_card_json_ld(card, c_url)
        item_ld.pop("@context", None)
        item_list_elements.append(
            {
                "@type": "ListItem",
                "position": pos,
                "url": c_url,
                "item": item_ld,
            }
        )

    json_ld: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "name": spec["title"],
        "description": spec["description"],
        "url": canonical_url,
        "numberOfItems": len(matched),
        "itemListElement": item_list_elements,
    }

    body_html = f"""
    <div class="crumb"><a href="../../">Home</a> / Best / {_esc(spec["short_label"])}</div>
    <section class="hero">
      <div class="eyebrow">{len(matched)} Verified Cards</div>
      <h1>{_esc(spec["title"])}</h1>
      <p class="subtitle">{_esc(spec["description"])}</p>
      <div class="pill-nav">{pill_links}</div>
    </section>
    {grid_html}
    """

    return _render_layout(
        title=f"{spec['title']} ({len(matched)} Cards) | {SITE_NAME}",
        description=spec["description"],
        canonical_url=canonical_url,
        json_ld=json_ld,
        body_html=body_html,
        root_rel="../../",
    )


def select_comparison_matchups(
    cards: list[dict[str, Any]],
    slug_map: dict[str, str],
    max_matchups: int = MAX_COMPARISONS,
) -> list[tuple[dict[str, Any], dict[str, Any], str]]:
    """Select up to ``max_matchups`` high-value head-to-head card pairs across distinct issuers.

    Picks the most complete flagship card per distinct issuer, then forms
    distinct-issuer pairs sorted by combined completeness.
    """
    best_by_issuer: dict[str, dict[str, Any]] = {}
    for card in sorted(cards, key=_completeness_sort_key):
        issuer_key = str(card.get("issuer") or "").strip().lower()
        if not issuer_key:
            continue
        if issuer_key not in best_by_issuer:
            best_by_issuer[issuer_key] = card

    flagships = sorted(best_by_issuer.values(), key=_completeness_sort_key)
    # 6 flagships yield C(6, 2) = 15 distinct-issuer matchups.
    top_flagships = flagships[:8]

    matchups: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    seen_slugs: set[str] = set()
    for card_a, card_b in combinations(top_flagships, 2):
        if len(matchups) >= max_matchups:
            break
        slug_a = slug_map[str(card_a.get("card_id") or "")]
        slug_b = slug_map[str(card_b.get("card_id") or "")]
        # Canonical alphabetical ordering for stable comparison URLs.
        if slug_b < slug_a:
            card_a, card_b = card_b, card_a
            slug_a, slug_b = slug_b, slug_a
        comp_slug = f"{slug_a}-vs-{slug_b}"
        if comp_slug in seen_slugs:
            continue
        seen_slugs.add(comp_slug)
        matchups.append((card_a, card_b, comp_slug))

    return matchups


def _summarize_rewards_short(card: dict[str, Any]) -> str:
    rewards = [r for r in (card.get("rewards") or []) if isinstance(r, dict)]
    if not rewards:
        return "Not disclosed"
    parts: list[str] = []
    for r in rewards[:3]:
        rate = r.get("reward_rate")
        unit = r.get("reward_unit") or r.get("reward_type") or "rewards"
        cat = r.get("spend_category")
        piece = f"{rate} {unit}" if rate is not None else str(unit)
        if cat:
            piece = f"{cat}: {piece}"
        parts.append(piece)
    return "; ".join(parts)


def render_comparison_page(
    card_a: dict[str, Any],
    card_b: dict[str, Any],
    comp_slug: str,
    slug_map: dict[str, str],
    base_url: str,
) -> str:
    """Render a side-by-side head-to-head comparison HTML page."""
    title_a = _display_title(card_a)
    title_b = _display_title(card_b)
    cid_a = str(card_a.get("card_id") or "")
    cid_b = str(card_b.get("card_id") or "")
    slug_a = slug_map[cid_a]
    slug_b = slug_map[cid_b]
    canonical_url = f"{base_url}/compare/{comp_slug}/"

    page_title = f"{title_a} vs {title_b} — Side-by-Side Comparison | {SITE_NAME}"
    description = (
        f"Compare {title_a} vs {title_b} across joining fee, annual fee, fee waiver, "
        f"forex markup, airport lounge access, and rewards."
    )

    rows = [
        ("Issuer", str(card_a.get("issuer") or "Not disclosed"), str(card_b.get("issuer") or "Not disclosed")),
        ("Network", ", ".join(_card_networks(card_a)) or "Not disclosed", ", ".join(_card_networks(card_b)) or "Not disclosed"),
        ("Categories", ", ".join(_as_list(card_a.get("card_category"))) or "Not disclosed", ", ".join(_as_list(card_b.get("card_category"))) or "Not disclosed"),
        ("Joining Fee", _format_inr(card_a.get("joining_fee")), _format_inr(card_b.get("joining_fee"))),
        ("Annual Fee", _format_inr(card_a.get("annual_fee")), _format_inr(card_b.get("annual_fee"))),
        (
            "Fee Waiver Spend",
            _format_inr(card_a.get("annual_fee_waiver_spend"), zero_label="₹0"),
            _format_inr(card_b.get("annual_fee_waiver_spend"), zero_label="₹0"),
        ),
        ("Forex Markup", _format_pct_clean(card_a.get("forex_markup_pct")), _format_pct_clean(card_b.get("forex_markup_pct"))),
        ("APR / Interest", _format_apr(card_a), _format_apr(card_b)),
        ("Domestic Lounges", _format_lounge(card_a.get("domestic_lounge_visits")), _format_lounge(card_b.get("domestic_lounge_visits"))),
        ("International Lounges", _format_lounge(card_a.get("international_lounge_visits")), _format_lounge(card_b.get("international_lounge_visits"))),
        ("Fuel Surcharge Waiver", _format_fuel_waiver(card_a), _format_fuel_waiver(card_b)),
        ("UPI Enabled", "Yes" if card_a.get("upi_enabled") else ("No" if card_a.get("upi_enabled") is False else "Not disclosed"),
         "Yes" if card_b.get("upi_enabled") else ("No" if card_b.get("upi_enabled") is False else "Not disclosed")),
        ("Top Rewards", _summarize_rewards_short(card_a), _summarize_rewards_short(card_b)),
    ]

    table_rows_html = "".join(
        f"<tr><th>{_esc(label)}</th><td>{_esc(val_a)}</td><td>{_esc(val_b)}</td></tr>"
        for label, val_a, val_b in rows
    )

    ld_a = _build_card_json_ld(card_a, f"{base_url}/cards/{slug_a}/")
    ld_b = _build_card_json_ld(card_b, f"{base_url}/cards/{slug_b}/")
    ld_a.pop("@context", None)
    ld_b.pop("@context", None)
    json_ld: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": f"{title_a} vs {title_b}",
        "description": description,
        "url": canonical_url,
        "mainEntity": {
            "@type": "ItemList",
            "numberOfItems": 2,
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "item": ld_a},
                {"@type": "ListItem", "position": 2, "item": ld_b},
            ],
        },
    }

    body_html = f"""
    <div class="crumb"><a href="../../">Home</a> / Compare / {_esc(title_a)} vs {_esc(title_b)}</div>
    <section class="hero">
      <div class="eyebrow">Head-to-Head Comparison</div>
      <h1>{_esc(title_a)} vs {_esc(title_b)}</h1>
      <p class="subtitle">{_esc(description)}</p>
      <div class="actions">
        <a class="btn btn-secondary" href="../../cards/{_esc(slug_a)}/">View {_esc(title_a)}</a>
        <a class="btn btn-secondary" href="../../cards/{_esc(slug_b)}/">View {_esc(title_b)}</a>
        <a class="btn btn-primary" href="../../">Compare in Interactive Explorer</a>
      </div>
    </section>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Feature</th>
            <th><a href="../../cards/{_esc(slug_a)}/">{_esc(title_a)}</a></th>
            <th><a href="../../cards/{_esc(slug_b)}/">{_esc(title_b)}</a></th>
          </tr>
        </thead>
        <tbody>
          {table_rows_html}
          <tr>
            <th>Interactive Explorer</th>
            <td><a href="../../#card/{_esc(cid_a)}">Open {_esc(title_a)} &rarr;</a></td>
            <td><a href="../../#card/{_esc(cid_b)}">Open {_esc(title_b)} &rarr;</a></td>
          </tr>
        </tbody>
      </table>
    </div>
    """

    return _render_layout(
        title=page_title,
        description=description,
        canonical_url=canonical_url,
        json_ld=json_ld,
        body_html=body_html,
        root_rel="../../",
    )


def build_sitemap_xml(urls: list[tuple[str, str, str]], lastmod: str) -> str:
    """Build a valid sitemap.xml string from (loc, changefreq, priority) tuples."""
    ns = "http://www.sitemaps.org/schemas/sitemap/0.9"
    ET.register_namespace("", ns)
    urlset = ET.Element(f"{{{ns}}}urlset")
    for loc, changefreq, priority in urls:
        url_el = ET.SubElement(urlset, f"{{{ns}}}url")
        ET.SubElement(url_el, f"{{{ns}}}loc").text = loc
        ET.SubElement(url_el, f"{{{ns}}}lastmod").text = lastmod
        ET.SubElement(url_el, f"{{{ns}}}changefreq").text = changefreq
        ET.SubElement(url_el, f"{{{ns}}}priority").text = priority
    xml_bytes = ET.tostring(urlset, encoding="utf-8", xml_declaration=True)
    return xml_bytes.decode("utf-8") + "\n"


def build_robots_txt(base_url: str) -> str:
    clean_base = base_url.rstrip("/")
    return f"User-agent: *\nAllow: /\n\nSitemap: {clean_base}/sitemap.xml\n"


def generate_seo_site(
    cards: list[dict[str, Any]],
    output_dir: str | Path,
    base_url: str = DEFAULT_BASE_URL,
    max_comparisons: int = MAX_COMPARISONS,
) -> dict[str, Any]:
    """Generate all static SEO HTML pages, sitemap.xml, and robots.txt."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    clean_base = base_url.rstrip("/")
    lastmod = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    slug_map = build_card_slugs(cards)
    sitemap_entries: list[tuple[str, str, str]] = [
        (f"{clean_base}/", "weekly", "1.0"),
    ]

    # 1. Individual card pages
    card_pages: list[Path] = []
    for idx, card in enumerate(cards):
        cid = str(card.get("card_id") or f"card-{idx}")
        slug = slug_map[cid]
        page_path = out / "cards" / slug / "index.html"
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text(render_card_page(card, slug, clean_base), encoding="utf-8")
        card_pages.append(page_path)
        sitemap_entries.append((f"{clean_base}/cards/{slug}/", "weekly", "0.8"))

    # 2. High-intent category pages
    category_pages: list[Path] = []
    for spec in CATEGORY_SPECS:
        cat_slug = spec["slug"]
        page_path = out / "best" / cat_slug / "index.html"
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text(
            render_category_page(spec, cards, slug_map, clean_base),
            encoding="utf-8",
        )
        category_pages.append(page_path)
        sitemap_entries.append((f"{clean_base}/best/{cat_slug}/", "weekly", "0.9"))

    # 3. Head-to-head comparison pages
    matchups = select_comparison_matchups(cards, slug_map, max_matchups=max_comparisons)
    comparison_pages: list[Path] = []
    for card_a, card_b, comp_slug in matchups:
        page_path = out / "compare" / comp_slug / "index.html"
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text(
            render_comparison_page(card_a, card_b, comp_slug, slug_map, clean_base),
            encoding="utf-8",
        )
        comparison_pages.append(page_path)
        sitemap_entries.append((f"{clean_base}/compare/{comp_slug}/", "weekly", "0.7"))

    # 4. Sitemap & robots.txt
    sitemap_path = out / "sitemap.xml"
    sitemap_path.write_text(build_sitemap_xml(sitemap_entries, lastmod), encoding="utf-8")

    robots_path = out / "robots.txt"
    robots_path.write_text(build_robots_txt(clean_base), encoding="utf-8")

    return {
        "card_pages": card_pages,
        "category_pages": category_pages,
        "comparison_pages": comparison_pages,
        "sitemap_path": sitemap_path,
        "robots_path": robots_path,
        "total_urls": len(sitemap_entries),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate static programmatic SEO pages, sitemap.xml, and robots.txt."
    )
    parser.add_argument(
        "--input",
        default="data/cards.json",
        help="Path to cards JSON catalog (default: data/cards.json)",
    )
    parser.add_argument(
        "--output",
        default="docs",
        help="Output directory for generated static pages (default: docs)",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Canonical base URL (default: {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--max-comparisons",
        type=int,
        default=MAX_COMPARISONS,
        help=f"Maximum number of comparison pages (default: {MAX_COMPARISONS})",
    )
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    cards = json.loads(input_path.read_text(encoding="utf-8"))
    summary = generate_seo_site(
        cards=cards,
        output_dir=args.output,
        base_url=args.base_url,
        max_comparisons=args.max_comparisons,
    )
    print(
        f"Generated {len(summary['card_pages'])} card pages, "
        f"{len(summary['category_pages'])} category pages, "
        f"{len(summary['comparison_pages'])} comparison pages, "
        f"sitemap.xml ({summary['total_urls']} URLs), and robots.txt in {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
