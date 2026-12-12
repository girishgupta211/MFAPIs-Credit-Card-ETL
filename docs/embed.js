(function (root) {
  "use strict";

  var DEFAULT_DATA_URL = "./data/cards.json";
  var DEFAULT_SITE_URL = "https://mfapis.github.io/MFAPIs-Credit-Card-ETL/";

  var ISSUER_GRADIENTS = {
    "HDFC Bank": "linear-gradient(135deg, #071936 0%, #143d73 58%, #215ea8 100%)",
    "ICICI Bank": "linear-gradient(135deg, #54140d 0%, #a53c16 58%, #d96b1f 100%)",
    "SBI Card": "linear-gradient(135deg, #081f52 0%, #144aa8 58%, #2575e8 100%)",
    "Axis Bank": "linear-gradient(135deg, #470a25 0%, #7d113f 58%, #ab1f5a 100%)",
    "Kotak Mahindra Bank": "linear-gradient(135deg, #590910 0%, #a1141c 58%, #d9262e 100%)",
    "IndusInd Bank": "linear-gradient(135deg, #3c0c1b 0%, #6f1a29 58%, #9b293b 100%)",
    "IDFC FIRST Bank": "linear-gradient(135deg, #3a0914 0%, #7c1520 58%, #ad2230 100%)",
    "AU Small Finance Bank": "linear-gradient(135deg, #2d0e3f 0%, #5b227a 58%, #8338ab 100%)",
    "HSBC": "linear-gradient(135deg, #16171d 0%, #6e1522 60%, #bf1d34 100%)",
    "American Express": "linear-gradient(135deg, #0b2d42 0%, #195d7d 58%, #2c88b0 100%)",
    "RBL Bank": "linear-gradient(135deg, #121e38 0%, #223b68 58%, #345a94 100%)",
    "Federal Bank": "linear-gradient(135deg, #08234a 0%, #15478a 58%, #266cc2 100%)",
    "IDBI Bank": "linear-gradient(135deg, #07382e 0%, #136150 58%, #1e8c73 100%)",
    "DBS Bank India": "linear-gradient(135deg, #181a24 0%, #8a151b 58%, #d42029 100%)",
    "CSB Bank": "linear-gradient(135deg, #1e1538 0%, #4d2a85 58%, #7c4bc4 100%)",
    "SBM Bank India": "linear-gradient(135deg, #0a2a38 0%, #12566e 58%, #1c85a3 100%)",
    "Punjab National Bank": "linear-gradient(135deg, #4f0e1f 0%, #851833 58%, #b32747 100%)",
    "YES Bank": "linear-gradient(135deg, #0a224d 0%, #164491 58%, #2368cc 100%)",
  };

  var FALLBACK_GRADIENT = "linear-gradient(135deg, #0b1328 0%, #163266 58%, #0071e3 100%)";

  // Memoized cards.json promises keyed by data URL (fetched once per page per URL).
  var _cardsCache = Object.create(null);

  var _scriptBaseUrl = null;
  try {
    if (typeof document !== "undefined" && document.currentScript && document.currentScript.src) {
      _scriptBaseUrl = document.currentScript.src;
    }
  } catch (_) {
    _scriptBaseUrl = null;
  }

  function esc(val) {
    if (val === null || val === undefined) return "";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeUrl(raw) {
    if (typeof raw !== "string") return null;
    var trimmed = raw.trim();
    if (!trimmed) return null;
    if (/^https?:\/\//i.test(trimmed)) {
      return trimmed;
    }
    return null;
  }

  function resolveDefaultDataUrl() {
    if (_scriptBaseUrl && typeof URL !== "undefined") {
      try {
        return new URL("./data/cards.json", _scriptBaseUrl).href;
      } catch (_) {
        return DEFAULT_DATA_URL;
      }
    }
    return DEFAULT_DATA_URL;
  }

  function resolveDefaultSiteUrl() {
    if (_scriptBaseUrl && typeof URL !== "undefined") {
      try {
        var resolved = new URL("./", _scriptBaseUrl).href;
        if (/^https?:\/\//i.test(resolved)) return resolved;
      } catch (_) {}
    }
    return DEFAULT_SITE_URL;
  }

  function asList(val) {
    if (val === null || val === undefined) return [];
    return Array.isArray(val) ? val : [val];
  }

  function formatIndianNumber(num) {
    var negative = num < 0;
    var abs = Math.abs(num);
    var fixed = Math.abs(abs - Math.round(abs)) < 1e-9
      ? String(Math.round(abs))
      : abs.toFixed(2).replace(/\.?0+$/, "");
    var parts = fixed.split(".");
    var intPart = parts[0];
    var formatted;
    if (intPart.length > 3) {
      var lastThree = intPart.slice(-3);
      var rest = intPart.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ",");
      formatted = rest + "," + lastThree;
    } else {
      formatted = intPart;
    }
    if (parts.length > 1) formatted += "." + parts[1];
    return (negative ? "-" : "") + formatted;
  }

  function formatFee(val) {
    if (val === null || val === undefined || val === "") return "\u2014";
    var num = Number(val);
    if (!Number.isFinite(num)) return "\u2014";
    if (num === 0) return "\u20b90 (Free)";
    return "\u20b9" + formatIndianNumber(num);
  }

  function formatForex(val) {
    if (val === null || val === undefined || val === "") return "\u2014";
    var num = Number(val);
    if (!Number.isFinite(num)) return "\u2014";
    if (num === 0) return "0% (Zero)";
    var clean = Math.abs(num - Math.round(num)) < 1e-9
      ? String(Math.round(num))
      : num.toFixed(2).replace(/\.?0+$/, "");
    return clean + "%";
  }

  function formatLounges(dom, intl) {
    var hasDom = dom !== null && dom !== undefined && dom !== "" && Number.isFinite(Number(dom));
    var hasIntl = intl !== null && intl !== undefined && intl !== "" && Number.isFinite(Number(intl));
    if (!hasDom && !hasIntl) return "\u2014";
    var domStr = hasDom ? String(Math.trunc(Number(dom))) + " Dom" : "\u2014 Dom";
    var intlStr = hasIntl ? String(Math.trunc(Number(intl))) + " Intl" : "\u2014 Intl";
    return domStr + " \u00b7 " + intlStr;
  }

  function supportsUpi(card) {
    if (!card || typeof card !== "object") return false;
    if (card.upi_enabled === true) return true;
    var networks = asList(card.card_network);
    for (var i = 0; i < networks.length; i++) {
      if (/rupay/i.test(String(networks[i] || ""))) return true;
    }
    return false;
  }

  function truncateQuote(text, maxLen) {
    var clean = String(text || "").replace(/\s+/g, " ").trim();
    if (!clean) return "";
    if (clean.length <= maxLen) return clean;
    return clean.slice(0, maxLen - 1).trimEnd() + "\u2026";
  }

  function extractTopQuote(card) {
    if (!card || typeof card !== "object") return "";
    var rewards = asList(card.rewards);
    for (var i = 0; i < rewards.length; i++) {
      var r = rewards[i];
      if (!r || typeof r !== "object") continue;
      if (r.evidence && String(r.evidence).trim()) {
        return truncateQuote(r.evidence, 165);
      }
      if (r.reward_rate !== null && r.reward_rate !== undefined) {
        var unit = r.reward_unit ? " " + r.reward_unit : "";
        var cat = r.spend_category ? " on " + r.spend_category : "";
        return truncateQuote(String(r.reward_rate) + unit + cat, 165);
      }
    }
    var notes = asList(card.reward_notes);
    for (var n = 0; n < notes.length; n++) {
      if (notes[n] && String(notes[n]).trim()) return truncateQuote(notes[n], 165);
    }
    var benefits = asList(card.benefits);
    for (var b = 0; b < benefits.length; b++) {
      var ben = benefits[b];
      if (ben && typeof ben === "object" && ben.benefit_description && String(ben.benefit_description).trim()) {
        return truncateQuote(ben.benefit_description, 165);
      }
    }
    var welcome = asList(card.welcome_benefits);
    for (var w = 0; w < welcome.length; w++) {
      if (welcome[w] && String(welcome[w]).trim()) return truncateQuote(welcome[w], 165);
    }
    var milestones = asList(card.milestone_benefits);
    for (var m = 0; m < milestones.length; m++) {
      if (milestones[m] && String(milestones[m]).trim()) return truncateQuote(milestones[m], 165);
    }
    return "";
  }

  function normalizeTheme(theme) {
    var t = String(theme || "auto").trim().toLowerCase();
    if (t === "light" || t === "dark" || t === "auto") return t;
    return "auto";
  }

  function findCard(cards, query) {
    if (!Array.isArray(cards) || !query) return null;
    var q = String(query).trim();
    if (!q) return null;
    var qLower = q.toLowerCase();

    for (var i = 0; i < cards.length; i++) {
      if (cards[i] && String(cards[i].card_id || "") === q) return cards[i];
    }
    for (var j = 0; j < cards.length; j++) {
      if (cards[j] && String(cards[j].card_id || "").toLowerCase() === qLower) return cards[j];
    }
    for (var k = 0; k < cards.length; k++) {
      if (cards[k] && String(cards[k].card_name || "").trim().toLowerCase() === qLower) return cards[k];
    }
    for (var m = 0; m < cards.length; m++) {
      if (cards[m] && String(cards[m].card_name || "").toLowerCase().indexOf(qLower) !== -1) {
        return cards[m];
      }
    }
    for (var n = 0; n < cards.length; n++) {
      if (!cards[n]) continue;
      var combined = (String(cards[n].issuer || "") + " " + String(cards[n].card_name || "")).toLowerCase();
      if (combined.indexOf(qLower) !== -1) return cards[n];
    }
    return null;
  }

  function widgetStyles(theme) {
    var darkVars = [
      "--mf-bg: rgba(20, 24, 38, 0.88);",
      "--mf-surface: rgba(255, 255, 255, 0.06);",
      "--mf-border: rgba(255, 255, 255, 0.16);",
      "--mf-rim: rgba(255, 255, 255, 0.24);",
      "--mf-shadow: 0 18px 44px rgba(0, 0, 0, 0.52), 0 2px 8px rgba(0, 0, 0, 0.36), inset 0 1px 0 rgba(255, 255, 255, 0.18);",
      "--mf-ink: #f5f7fc;",
      "--mf-ink-muted: #a6b0c4;",
      "--mf-ink-faint: #8490a8;",
      "--mf-hairline: rgba(255, 255, 255, 0.1);",
      "--mf-accent: #38a0ff;",
      "--mf-accent-hover: #5cb3ff;",
      "--mf-accent-soft: rgba(56, 160, 255, 0.18);",
      "--mf-quote-bg: rgba(56, 160, 255, 0.09);",
      "--mf-quote-border: rgba(56, 160, 255, 0.28);",
    ].join("\n");

    var themeBlock = "";
    if (theme === "dark") {
      themeBlock = ":host, .mfapis-widget { " + darkVars + " }";
    } else if (theme === "auto") {
      themeBlock = "@media (prefers-color-scheme: dark) { :host, .mfapis-widget { " + darkVars + " } }";
    }

    return [
      "<style>",
      ":host { display: block; max-width: 420px; font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'SF Pro Text', 'Inter', 'Segoe UI', Roboto, sans-serif; color-scheme: light dark; }",
      ":host, .mfapis-widget {",
      "  --mf-bg: rgba(255, 255, 255, 0.78);",
      "  --mf-surface: rgba(244, 247, 254, 0.78);",
      "  --mf-border: rgba(255, 255, 255, 0.88);",
      "  --mf-rim: rgba(255, 255, 255, 0.96);",
      "  --mf-shadow: 0 14px 36px rgba(15, 23, 42, 0.09), 0 2px 6px rgba(15, 23, 42, 0.05), inset 0 1px 0 rgba(255, 255, 255, 0.95);",
      "  --mf-ink: #14171f;",
      "  --mf-ink-muted: #4b5263;",
      "  --mf-ink-faint: #6c7486;",
      "  --mf-hairline: rgba(15, 23, 42, 0.08);",
      "  --mf-accent: #0071e3;",
      "  --mf-accent-hover: #0077ed;",
      "  --mf-accent-soft: rgba(0, 113, 227, 0.12);",
      "  --mf-quote-bg: rgba(0, 113, 227, 0.06);",
      "  --mf-quote-border: rgba(0, 113, 227, 0.2);",
      "}",
      themeBlock,
      "* { box-sizing: border-box; }",
      ".mfapis-widget {",
      "  position: relative;",
      "  border-radius: 24px;",
      "  overflow: hidden;",
      "  background: var(--mf-bg);",
      "  backdrop-filter: saturate(200%) blur(24px);",
      "  -webkit-backdrop-filter: saturate(200%) blur(24px);",
      "  border: 1px solid var(--mf-border);",
      "  box-shadow: var(--mf-shadow);",
      "  color: var(--mf-ink);",
      "  line-height: 1.45;",
      "  font-size: 14px;",
      "}",
      ".mfapis-header {",
      "  position: relative;",
      "  padding: 18px 20px 16px;",
      "  color: #ffffff;",
      "  overflow: hidden;",
      "}",
      ".mfapis-header::before {",
      "  content: '';",
      "  position: absolute;",
      "  inset: 0;",
      "  background: linear-gradient(125deg, rgba(255,255,255,0.28) 0%, rgba(255,255,255,0.06) 44%, rgba(255,255,255,0) 64%);",
      "  pointer-events: none;",
      "}",
      ".mfapis-header::after {",
      "  content: '';",
      "  position: absolute;",
      "  top: 0; left: 16px; right: 16px; height: 1px;",
      "  background: linear-gradient(90deg, transparent, rgba(255,255,255,0.68), transparent);",
      "  pointer-events: none;",
      "}",
      ".mfapis-header-top {",
      "  position: relative;",
      "  display: flex;",
      "  align-items: center;",
      "  justify-content: space-between;",
      "  gap: 10px;",
      "  margin-bottom: 10px;",
      "}",
      ".mfapis-issuer-wrap {",
      "  display: flex;",
      "  align-items: center;",
      "  gap: 8px;",
      "  min-width: 0;",
      "}",
      ".mfapis-chip {",
      "  width: 28px;",
      "  height: 21px;",
      "  border-radius: 5px;",
      "  flex-shrink: 0;",
      "  background: linear-gradient(135deg, #fbf0c4 0%, #dfc06d 50%, #a87e28 100%);",
      "  border: 1px solid rgba(255, 248, 220, 0.65);",
      "  box-shadow: inset 0 1px 0 rgba(255,255,255,0.5);",
      "}",
      ".mfapis-issuer {",
      "  font-size: 11.5px;",
      "  font-weight: 700;",
      "  letter-spacing: 0.08em;",
      "  text-transform: uppercase;",
      "  color: rgba(255, 255, 255, 0.88);",
      "  white-space: nowrap;",
      "  overflow: hidden;",
      "  text-overflow: ellipsis;",
      "}",
      ".mfapis-badges {",
      "  display: flex;",
      "  align-items: center;",
      "  gap: 6px;",
      "  flex-shrink: 0;",
      "}",
      ".mfapis-badge {",
      "  display: inline-flex;",
      "  align-items: center;",
      "  padding: 2px 8px;",
      "  border-radius: 999px;",
      "  font-size: 10.5px;",
      "  font-weight: 700;",
      "  letter-spacing: 0.03em;",
      "  background: rgba(255, 255, 255, 0.18);",
      "  border: 1px solid rgba(255, 255, 255, 0.34);",
      "  color: #ffffff;",
      "}",
      ".mfapis-badge-upi {",
      "  background: rgba(50, 215, 75, 0.24);",
      "  border-color: rgba(134, 239, 172, 0.56);",
      "  color: #ecfdf5;",
      "}",
      ".mfapis-card-name {",
      "  position: relative;",
      "  margin: 0;",
      "  font-size: 18px;",
      "  font-weight: 700;",
      "  letter-spacing: -0.02em;",
      "  line-height: 1.25;",
      "  color: #ffffff;",
      "}",
      ".mfapis-body {",
      "  padding: 16px 18px 14px;",
      "  display: flex;",
      "  flex-direction: column;",
      "  gap: 13px;",
      "}",
      ".mfapis-metrics {",
      "  display: grid;",
      "  grid-template-columns: repeat(2, minmax(0, 1fr));",
      "  gap: 9px;",
      "}",
      ".mfapis-metric {",
      "  padding: 10px 12px;",
      "  border-radius: 14px;",
      "  background: var(--mf-surface);",
      "  border: 1px solid var(--mf-hairline);",
      "}",
      ".mfapis-metric-label {",
      "  font-size: 11px;",
      "  font-weight: 600;",
      "  color: var(--mf-ink-faint);",
      "  margin-bottom: 3px;",
      "}",
      ".mfapis-metric-value {",
      "  font-size: 14px;",
      "  font-weight: 700;",
      "  color: var(--mf-ink);",
      "  font-variant-numeric: tabular-nums;",
      "}",
      ".mfapis-metric-sub {",
      "  font-size: 10.5px;",
      "  color: var(--mf-ink-muted);",
      "  margin-top: 2px;",
      "}",
      ".mfapis-quote {",
      "  margin: 0;",
      "  padding: 10px 12px;",
      "  border-radius: 13px;",
      "  background: var(--mf-quote-bg);",
      "  border: 1px solid var(--mf-quote-border);",
      "  font-size: 12.5px;",
      "  color: var(--mf-ink-muted);",
      "  line-height: 1.42;",
      "}",
      ".mfapis-quote-label {",
      "  display: block;",
      "  font-size: 10.5px;",
      "  font-weight: 700;",
      "  text-transform: uppercase;",
      "  letter-spacing: 0.05em;",
      "  color: var(--mf-accent);",
      "  margin-bottom: 3px;",
      "}",
      ".mfapis-actions {",
      "  display: flex;",
      "  align-items: center;",
      "  justify-content: space-between;",
      "  gap: 10px;",
      "  padding-top: 4px;",
      "  flex-wrap: wrap;",
      "}",
      ".mfapis-cta {",
      "  display: inline-flex;",
      "  align-items: center;",
      "  gap: 6px;",
      "  padding: 8px 14px;",
      "  border-radius: 999px;",
      "  font-size: 12.5px;",
      "  font-weight: 600;",
      "  background: var(--mf-accent);",
      "  color: #ffffff;",
      "  text-decoration: none;",
      "  box-shadow: 0 6px 16px rgba(0, 113, 227, 0.24);",
      "}",
      ".mfapis-cta:hover { background: var(--mf-accent-hover); text-decoration: none; }",
      ".mfapis-footer-link {",
      "  font-size: 11.5px;",
      "  font-weight: 500;",
      "  color: var(--mf-ink-faint);",
      "  text-decoration: none;",
      "}",
      ".mfapis-footer-link:hover { color: var(--mf-accent); text-decoration: underline; }",
      ".mfapis-empty {",
      "  padding: 18px 20px;",
      "  color: var(--mf-ink-muted);",
      "  font-size: 13px;",
      "}",
      "</style>",
    ].join("\n");
  }

  function renderCardHtml(card, options) {
    var opts = options && typeof options === "object" ? options : {};
    var theme = normalizeTheme(opts.theme);
    var siteHref = safeUrl(opts.siteUrl) || resolveDefaultSiteUrl();

    if (!card || typeof card !== "object") {
      var missingLabel = opts.query ? ' for "' + esc(opts.query) + '"' : "";
      return (
        widgetStyles(theme) +
        '<article class="mfapis-widget" data-theme="' + esc(theme) + '">' +
          '<div class="mfapis-empty">Verified card record not found' + missingLabel + ".</div>" +
          '<div class="mfapis-body" style="padding-top:0">' +
            '<div class="mfapis-actions">' +
              '<a class="mfapis-footer-link" href="' + esc(siteHref) + '" target="_blank" rel="noopener noreferrer">Verified Evidence &middot; India Credit Cards</a>' +
            "</div>" +
          "</div>" +
        "</article>"
      );
    }

    var issuer = String(card.issuer || "Indian Bank");
    var gradient = ISSUER_GRADIENTS[issuer] || FALLBACK_GRADIENT;
    var networks = asList(card.card_network).filter(function (n) { return n !== null && n !== undefined && String(n).trim(); });
    var hasUpi = supportsUpi(card);

    var badgesHtml = "";
    if (hasUpi) {
      badgesHtml += '<span class="mfapis-badge mfapis-badge-upi">UPI</span>';
    }
    if (networks.length > 0) {
      badgesHtml += '<span class="mfapis-badge">' + esc(networks[0]) + "</span>";
    }

    var joiningFee = formatFee(card.joining_fee);
    var annualFee = formatFee(card.annual_fee);
    var waiverSub = "";
    if (card.annual_fee_waiver_spend !== null && card.annual_fee_waiver_spend !== undefined && Number.isFinite(Number(card.annual_fee_waiver_spend))) {
      waiverSub = '<div class="mfapis-metric-sub">Waived at \u20b9' + esc(formatIndianNumber(Number(card.annual_fee_waiver_spend))) + "/yr</div>";
    }
    var forexMarkup = formatForex(card.forex_markup_pct);
    var lounges = formatLounges(card.domestic_lounge_visits, card.international_lounge_visits);
    var topQuote = extractTopQuote(card);
    var bankUrl = safeUrl(card.official_url) || safeUrl(card.source_url);

    var quoteHtml = topQuote
      ? '<blockquote class="mfapis-quote"><span class="mfapis-quote-label">Verified Reward / Perk</span>&ldquo;' + esc(topQuote) + "&rdquo;</blockquote>"
      : "";

    var ctaHtml = bankUrl
      ? '<a class="mfapis-cta" href="' + esc(bankUrl) + '" target="_blank" rel="noopener noreferrer">Official Bank Page &#8599;</a>'
      : '<span class="mfapis-footer-link">Official Bank Page &mdash;</span>';

    return (
      widgetStyles(theme) +
      '<article class="mfapis-widget" data-theme="' + esc(theme) + '" data-card-id="' + esc(card.card_id || "") + '">' +
        '<header class="mfapis-header" style="background:' + esc(gradient) + '">' +
          '<div class="mfapis-header-top">' +
            '<div class="mfapis-issuer-wrap">' +
              '<span class="mfapis-chip" aria-hidden="true"></span>' +
              '<span class="mfapis-issuer">' + esc(issuer) + "</span>" +
            "</div>" +
            '<div class="mfapis-badges">' + badgesHtml + "</div>" +
          "</div>" +
          '<h3 class="mfapis-card-name">' + esc(card.card_name || "Credit Card") + "</h3>" +
        "</header>" +
        '<div class="mfapis-body">' +
          '<div class="mfapis-metrics">' +
            '<div class="mfapis-metric">' +
              '<div class="mfapis-metric-label">Joining Fee</div>' +
              '<div class="mfapis-metric-value">' + esc(joiningFee) + "</div>" +
            "</div>" +
            '<div class="mfapis-metric">' +
              '<div class="mfapis-metric-label">Annual Fee</div>' +
              '<div class="mfapis-metric-value">' + esc(annualFee) + "</div>" +
              waiverSub +
            "</div>" +
            '<div class="mfapis-metric">' +
              '<div class="mfapis-metric-label">Forex Markup</div>' +
              '<div class="mfapis-metric-value">' + esc(forexMarkup) + "</div>" +
            "</div>" +
            '<div class="mfapis-metric">' +
              '<div class="mfapis-metric-label">Airport Lounges</div>' +
              '<div class="mfapis-metric-value">' + esc(lounges) + "</div>" +
            "</div>" +
          "</div>" +
          quoteHtml +
          '<div class="mfapis-actions">' +
            ctaHtml +
            '<a class="mfapis-footer-link" href="' + esc(siteHref) + '" target="_blank" rel="noopener noreferrer">Verified Evidence &middot; India Credit Cards</a>' +
          "</div>" +
        "</div>" +
      "</article>"
    );
  }

  function fetchCards(dataUrl, customFetch) {
    var url = String(dataUrl || resolveDefaultDataUrl());
    if (_cardsCache[url]) {
      return _cardsCache[url];
    }
    var fetchImpl =
      customFetch ||
      (typeof root !== "undefined" && typeof root.fetch === "function" ? root.fetch.bind(root) : null) ||
      (typeof fetch === "function" ? fetch : null);

    if (!fetchImpl) {
      return Promise.reject(new Error("MFAPIsEmbed: fetch API is unavailable"));
    }

    var promise = Promise.resolve()
      .then(function () { return fetchImpl(url); })
      .then(function (res) {
        if (!res || !res.ok) {
          throw new Error("Failed to load cards.json (" + (res ? res.status : "network") + ")");
        }
        return res.json();
      })
      .then(function (data) {
        return Array.isArray(data) ? data : (data && Array.isArray(data.items) ? data.items : []);
      })
      .catch(function (err) {
        delete _cardsCache[url];
        throw err;
      });

    _cardsCache[url] = promise;
    return promise;
  }

  function mountElement(el, options) {
    if (!el) return Promise.resolve(null);
    var opts = options && typeof options === "object" ? options : {};
    var getAttr = typeof el.getAttribute === "function"
      ? function (name) { return el.getAttribute(name); }
      : function (name) { return el.attributes ? el.attributes[name] : null; };

    var query = opts.cardQuery !== undefined ? opts.cardQuery : getAttr("data-mfapis-card");
    var dataUrl = opts.dataUrl || getAttr("data-data-url") || resolveDefaultDataUrl();
    var theme = normalizeTheme(opts.theme || getAttr("data-theme") || "auto");
    var siteUrl = opts.siteUrl || getAttr("data-site-url") || resolveDefaultSiteUrl();

    var shadow = el.shadowRoot || (typeof el.attachShadow === "function" ? el.attachShadow({ mode: "open" }) : null);
    if (!shadow) {
      return Promise.reject(new Error("MFAPIsEmbed: target element does not support Shadow DOM"));
    }

    if (opts.card && typeof opts.card === "object") {
      shadow.innerHTML = renderCardHtml(opts.card, { theme: theme, siteUrl: siteUrl, query: query });
      return Promise.resolve({ card: opts.card, shadowRoot: shadow, element: el });
    }

    var cardsPromise = Array.isArray(opts.cards)
      ? Promise.resolve(opts.cards)
      : fetchCards(dataUrl, opts.fetch);

    return cardsPromise
      .then(function (cards) {
        var matched = findCard(cards, query);
        shadow.innerHTML = renderCardHtml(matched, { theme: theme, siteUrl: siteUrl, query: query });
        return { card: matched, shadowRoot: shadow, element: el };
      })
      .catch(function (err) {
        var errMsg = err && err.message ? err.message : "Unable to load verified card data";
        shadow.innerHTML =
          widgetStyles(theme) +
          '<article class="mfapis-widget" data-theme="' + esc(theme) + '">' +
            '<div class="mfapis-empty">' + esc(errMsg) + "</div>" +
          "</article>";
        return { card: null, shadowRoot: shadow, element: el, error: err };
      });
  }

  function mount(target, options) {
    if (target) {
      if (typeof target === "string" && typeof document !== "undefined" && document.querySelectorAll) {
        var nodes = document.querySelectorAll(target);
        return Promise.all(Array.prototype.map.call(nodes, function (n) { return mountElement(n, options); }));
      }
      if (typeof target.length === "number" && !target.attachShadow && !target.getAttribute) {
        return Promise.all(Array.prototype.map.call(target, function (n) { return mountElement(n, options); }));
      }
      return mountElement(target, options);
    }

    if (typeof document === "undefined" || !document.querySelectorAll) {
      return Promise.resolve([]);
    }
    var containers = document.querySelectorAll("[data-mfapis-card]");
    return Promise.all(Array.prototype.map.call(containers, function (el) { return mountElement(el, options); }));
  }

  var api = {
    mount: mount,
    renderCardHtml: renderCardHtml,
  };

  if (typeof root !== "undefined" && root) {
    root.MFAPIsEmbed = api;
  }
  if (typeof window !== "undefined" && window !== root) {
    window.MFAPIsEmbed = api;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      if (typeof document.addEventListener === "function") {
        document.addEventListener("DOMContentLoaded", function () { mount(); });
      }
    } else if (typeof document.querySelectorAll === "function") {
      mount();
    }
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
