import json
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from api.server import create_app, handle_request, make_server

ROOT = Path(__file__).resolve().parents[1]
OG_CARD_PATH = ROOT / "docs" / "og-card.svg"
EMBED_JS_PATH = ROOT / "docs" / "embed.js"
REAL_CARDS_PATH = ROOT / "docs" / "data" / "cards.json"

EXPECTED_OPENAPI_PATHS = {
    "/api/v1/health": ("get", "ETL Observability"),
    "/api/v1/cards": ("get", "Discovery & Search"),
    "/api/v1/cards/{card_id}": ("get", "Discovery & Search"),
    "/api/v1/compare": ("get", "Discovery & Search"),
    "/api/v1/recommend": ("get", "Calculators & Assistant"),
    "/api/v1/stacks": ("get", "Calculators & Assistant"),
    "/api/v1/ask": ("get", "Calculators & Assistant"),
    "/api/v1/transfers": ("get", "Discovery & Search"),
    "/api/v1/changelog": ("get", "Discovery & Search"),
    "/api/v1/etl/status": ("get", "ETL Observability"),
    "/api/v1/etl/metrics": ("get", "ETL Observability"),
    "/api/v1/admin/review-queue": ("get", "Admin Governance"),
    "/api/v1/admin/review": ("post", "Admin Governance"),
    "/api/v1/admin/auto-heal": ("post", "Admin Governance"),
}


def _sample_cards():
    return [
        {
            "card_id": "card-alpha-001",
            "issuer": "HDFC Bank",
            "card_name": "Regalia Gold Credit Card",
            "official_url": "https://www.hdfcbank.com/regalia-gold",
            "completeness": 1.0,
            "joining_fee": 2500.0,
            "annual_fee": 2500.0,
            "forex_markup_pct": 2.0,
            "domestic_lounge_visits": 12,
            "international_lounge_visits": 6,
            "upi_enabled": False,
            "card_network": ["Visa"],
            "card_category": ["travel"],
            "rewards": [],
            "benefits": [],
            "evidence": {"annual_fee": ["Renewal fee: Rs. 2,500 + GST"]},
        }
    ]


class OpenAPIAndDocsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cards_path = Path(self._tmp.name) / "cards.json"
        self.changelog_path = Path(self._tmp.name) / "changelog.json"
        self.cards_path.write_text(json.dumps(_sample_cards()), encoding="utf-8")
        self.changelog_path.write_text(
            json.dumps({"generated_at": "2026-12-12T00:00:00Z", "total_cards": 1, "events": []}),
            encoding="utf-8",
        )
        self.app = create_app(cards_path=self.cards_path, changelog_path=self.changelog_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_get_openapi_spec_structure_and_all_14_paths(self):
        status, headers, spec = handle_request(self.app, "GET", "/openapi.json")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

        self.assertEqual(spec["openapi"], "3.1.0")
        info = spec["info"]
        self.assertEqual(info["title"], "India Credit Cards — Evidence-First Financial Data API")
        self.assertEqual(info["version"], "1.0.0")
        self.assertIn("MITC", info["description"])
        self.assertIn("RBI", info["description"])

        bearer = spec["components"]["securitySchemes"]["BearerAuth"]
        self.assertEqual(bearer["type"], "http")
        self.assertEqual(bearer["scheme"], "bearer")

        paths = spec["paths"]
        self.assertEqual(len(paths), 14)
        self.assertEqual(set(paths.keys()), set(EXPECTED_OPENAPI_PATHS.keys()))

        for path_key, (expected_method, expected_tag) in EXPECTED_OPENAPI_PATHS.items():
            self.assertIn(expected_method, paths[path_key], f"Missing {expected_method} on {path_key}")
            op = paths[path_key][expected_method]
            self.assertIn(expected_tag, op.get("tags", []))
            self.assertTrue(op.get("summary"))
            self.assertIn("200", op.get("responses", {}))

        # Admin endpoints declare BearerAuth security; POST endpoints declare requestBody.
        for admin_path, method in (
            ("/api/v1/admin/review-queue", "get"),
            ("/api/v1/admin/review", "post"),
            ("/api/v1/admin/auto-heal", "post"),
        ):
            self.assertEqual(paths[admin_path][method].get("security"), [{"BearerAuth": []}])
        self.assertIn("requestBody", paths["/api/v1/admin/review"]["post"])
        self.assertIn("requestBody", paths["/api/v1/admin/auto-heal"]["post"])

        # Returned spec must be isolated across requests.
        spec["info"]["title"] = "mutated"
        _s2, _h2, spec2 = handle_request(self.app, "GET", "/openapi.json")
        self.assertEqual(spec2["info"]["title"], "India Credit Cards — Evidence-First Financial Data API")

    def test_post_openapi_returns_405(self):
        status, headers, body = handle_request(self.app, "POST", "/openapi.json", body=b"{}")
        self.assertEqual(status, 405)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertEqual(body, {"error": "method not allowed"})

        status_docs, _h_docs, body_docs = handle_request(self.app, "POST", "/docs", body=b"{}")
        self.assertEqual(status_docs, 405)
        self.assertEqual(body_docs, {"error": "method not allowed"})

    def test_get_docs_html_explorer_and_offline_js_syntax(self):
        status, headers, html = handle_request(self.app, "GET", "/docs")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertIsInstance(html, str)
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn('fetch("/openapi.json")', html)
        self.assertIn("Try It Live", html)
        self.assertIn("Copy curl", html)
        self.assertIn("Discovery & Search", html)
        self.assertIn("Calculators & Assistant", html)
        self.assertIn("ETL Observability", html)
        self.assertIn("Admin Governance", html)

        # Must be 100% self-contained with zero external CDN dependencies.
        self.assertIsNone(re.search(r'<script[^>]+src=["\']https?://', html, re.IGNORECASE))
        self.assertIsNone(re.search(r'<link[^>]+href=["\']https?://', html, re.IGNORECASE))

        # Every inline script inside /docs must pass node --check.
        scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
        self.assertGreaterEqual(len(scripts), 1)
        for idx, script in enumerate(scripts):
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=True) as fh:
                fh.write(script)
                fh.flush()
                proc = subprocess.run(["node", "--check", fh.name], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"Inline script {idx} failed node --check: {proc.stderr}")

    def test_live_http_server_delivers_docs_and_openapi(self):
        server = make_server(
            "127.0.0.1",
            0,
            cards_path=self.cards_path,
            changelog_path=self.changelog_path,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/openapi.json", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("application/json", resp.headers.get("Content-Type", ""))
                spec = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(spec["openapi"], "3.1.0")
                self.assertEqual(len(spec["paths"]), 14)

            with urlopen(f"http://127.0.0.1:{port}/docs", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/html", resp.headers.get("Content-Type", ""))
                html = resp.read().decode("utf-8")
                self.assertIn('fetch("/openapi.json")', html)
                self.assertIn("Try It Live", html)

            req = Request(
                f"http://127.0.0.1:{port}/openapi.json",
                data=b"{}",
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(req, timeout=5)
            try:
                self.assertEqual(ctx.exception.code, 405)
            finally:
                ctx.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class OpenGraphAssetTests(unittest.TestCase):
    def test_og_card_svg_valid_xml_dimensions_and_brand_copy(self):
        self.assertTrue(OG_CARD_PATH.exists(), "docs/og-card.svg must exist")
        tree = ET.parse(OG_CARD_PATH)
        root = tree.getroot()

        self.assertTrue(root.tag.endswith("svg"))
        self.assertEqual(root.attrib.get("width"), "1200")
        self.assertEqual(root.attrib.get("height"), "630")
        self.assertEqual(root.attrib.get("viewBox"), "0 0 1200 630")

        text_nodes = [
            " ".join("".join(el.itertext()).split())
            for el in root.iter()
            if el.tag.endswith("text")
        ]
        combined = " | ".join(text_nodes)

        self.assertIn("India Credit Cards", combined)
        self.assertIn(
            "Every term verified directly from official Indian bank pages & RBI MITC PDFs.",
            combined,
        )
        self.assertIn("435 Verified Cards · 18 Banks · Zero Paid Rankings", combined)

        # Ensure metallic floating card and brushed-gold EMV chip groups are present.
        ids = {el.attrib.get("id") for el in root.iter() if el.attrib.get("id")}
        self.assertIn("emv-chip", ids)
        self.assertIn("floating-card-visual", ids)


class EmbedWidgetTests(unittest.TestCase):
    def test_embed_js_syntax_valid(self):
        self.assertTrue(EMBED_JS_PATH.exists(), "docs/embed.js must exist")
        proc = subprocess.run(["node", "--check", str(EMBED_JS_PATH)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

    def test_embed_js_render_xss_null_safety_and_shadow_dom_mount_real_catalog(self):
        self.assertTrue(REAL_CARDS_PATH.exists(), "docs/data/cards.json must exist")
        node_harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const embedPath = process.argv[1];
const cardsPath = process.argv[2];
const embedCode = fs.readFileSync(embedPath, "utf8");
const realCards = JSON.parse(fs.readFileSync(cardsPath, "utf8"));
assert.ok(Array.isArray(realCards) && realCards.length > 0, "real cards.json must be non-empty");

function makeStubElement(attrs) {
  const map = Object.assign({}, attrs);
  return {
    shadowRoot: null,
    attachShadowCalls: 0,
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(map, name) ? map[name] : null;
    },
    attachShadow(opts) {
      assert.strictEqual(opts.mode, "open", "Shadow DOM must use mode: open");
      this.attachShadowCalls += 1;
      this.shadowRoot = { mode: opts.mode, innerHTML: "" };
      return this.shadowRoot;
    },
  };
}

let fetchCalls = 0;
let domReadyCb = null;
const autoEl = makeStubElement({
  "data-mfapis-card": realCards[0].card_id,
  "data-data-url": "https://example.test/cards.json",
  "data-theme": "dark",
});

const sandbox = {
  console,
  URL,
  Promise,
  window: null,
  document: {
    readyState: "loading",
    currentScript: { src: "https://example.test/embed.js" },
    addEventListener(evt, cb) {
      if (evt === "DOMContentLoaded") domReadyCb = cb;
    },
    querySelectorAll(sel) {
      assert.strictEqual(sel, "[data-mfapis-card]");
      return [autoEl];
    },
  },
  fetch(url) {
    fetchCalls += 1;
    assert.strictEqual(url, "https://example.test/cards.json");
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve(realCards),
    });
  },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;

vm.runInNewContext(embedCode, sandbox, { filename: "embed.js" });

const api = sandbox.window.MFAPIsEmbed;
assert.ok(api && typeof api.mount === "function" && typeof api.renderCardHtml === "function");

// 1) XSS escaping + unsafe URL blocking
const xssCard = {
  card_id: 'xss-"id"',
  issuer: '<img src=x onerror=alert(1)>Bank',
  card_name: '<script>alert("xss")</script> Titanium',
  official_url: 'javascript:alert(1)',
  joining_fee: 1000,
  annual_fee: 2500,
  forex_markup_pct: 3.5,
  domestic_lounge_visits: 4,
  international_lounge_visits: 2,
  upi_enabled: true,
  card_network: ['<svg onload=alert(1)>RuPay'],
  rewards: [{ evidence: '<b>5%</b> cashback on "all" & <script>bad()</script>' }],
};
const xssHtml = api.renderCardHtml(xssCard, { theme: "light" });
assert.ok(!xssHtml.includes("<script>alert"), "raw <script> must be escaped");
assert.ok(!xssHtml.includes("<img src=x"), "raw <img> must be escaped");
assert.ok(!xssHtml.includes("<svg onload="), "raw <svg> must be escaped");
assert.ok(!xssHtml.includes("javascript:alert"), "javascript: URL must be blocked");
assert.ok(xssHtml.includes("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;"), "escaped card_name expected");
assert.ok(xssHtml.includes("&lt;img src=x onerror=alert(1)&gt;Bank"), "escaped issuer expected");
assert.ok(xssHtml.includes("UPI"), "UPI badge expected");
assert.ok(xssHtml.includes("Verified Evidence &middot; India Credit Cards"), "footer link expected");

// 2) Strict evidence-first null formatting (NEVER ₹0 for null/undefined!)
const nullFeeCard = {
  card_id: "null-card",
  issuer: "HDFC Bank",
  card_name: "Undisclosed Terms Card",
  official_url: "https://www.hdfcbank.com/card",
  joining_fee: null,
  annual_fee: undefined,
  forex_markup_pct: null,
  domestic_lounge_visits: null,
  international_lounge_visits: null,
  upi_enabled: false,
  card_network: ["Visa"],
  rewards: [],
};
const nullHtml = api.renderCardHtml(nullFeeCard, { theme: "auto" });
assert.ok(!nullHtml.includes("₹0"), "null fees must NEVER render as ₹0");
const emDashCount = (nullHtml.match(/>—</g) || []).length;
assert.strictEqual(emDashCount, 4, "joining, annual, forex, and lounges must all render as — when null");
assert.ok(nullHtml.includes("Official Bank Page"), "Official Bank Page link expected");
assert.ok(nullHtml.includes('href="https://www.hdfcbank.com/card"'), "valid https bank URL expected");
assert.ok(nullHtml.includes("@media (prefers-color-scheme: dark)"), "auto theme media query expected");

// 3) Explicit zero renders as "₹0 (Free)" and "0% (Zero)"
const freeCard = {
  card_id: "free-card",
  issuer: "IDFC FIRST Bank",
  card_name: "Lifetime Free Card",
  official_url: "https://www.idfcfirstbank.com/ltf",
  joining_fee: 0,
  annual_fee: 0,
  forex_markup_pct: 0,
  domestic_lounge_visits: 8,
  international_lounge_visits: null,
  upi_enabled: true,
  card_network: ["RuPay"],
  rewards: [{ evidence: "Up to 10X reward points on spends" }],
};
const freeHtml = api.renderCardHtml(freeCard, { theme: "dark" });
const freeMatches = freeHtml.match(/₹0 \(Free\)/g) || [];
assert.strictEqual(freeMatches.length, 2, "joining_fee=0 and annual_fee=0 must render as ₹0 (Free)");
assert.ok(freeHtml.includes("0% (Zero)"), "forex_markup_pct=0 must render as 0% (Zero)");
assert.ok(freeHtml.includes("8 Dom · — Intl"), "partial lounge nulls must keep — for unknown international visits");
assert.ok(freeHtml.includes('data-theme="dark"'), "dark theme attribute expected");

// 4) Mount into stubbed Shadow DOM containers against real docs/data/cards.json
//    and confirm memoized single fetch + exact card_id & case-insensitive substring matching.
(async () => {
  assert.strictEqual(typeof domReadyCb, "function", "DOMContentLoaded listener must be registered");
  domReadyCb();
  // Wait a microtask turn for auto-mount promise to resolve
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(autoEl.shadowRoot && autoEl.shadowRoot.innerHTML.includes(realCards[0].card_name));
  assert.strictEqual(autoEl.attachShadowCalls, 1);

  const richTarget = realCards.find((c) => c.card_name && c.card_name.length > 8 && c.card_id !== realCards[0].card_id) || realCards[1];
  const subQuery = richTarget.card_name.slice(0, Math.min(12, richTarget.card_name.length)).toLowerCase();
  const elByName = makeStubElement({
    "data-mfapis-card": subQuery,
    "data-data-url": "https://example.test/cards.json",
    "data-theme": "light",
  });
  const resName = await api.mount(elByName);
  assert.ok(resName.card, "substring card_name match should resolve a real card");
  assert.ok(elByName.shadowRoot.innerHTML.includes("Official Bank Page"));
  assert.strictEqual(fetchCalls, 1, "cards.json must be fetched once per page (memoized promise)");

  // Re-mounting same element reuses existing shadowRoot without calling attachShadow twice
  await api.mount(elByName);
  assert.strictEqual(elByName.attachShadowCalls, 1);

  // Not-found card escapes query safely
  const elMissing = makeStubElement({
    "data-mfapis-card": "<script>nope()</script>",
    "data-data-url": "https://example.test/cards.json",
  });
  const resMissing = await api.mount(elMissing);
  assert.strictEqual(resMissing.card, null);
  assert.ok(!elMissing.shadowRoot.innerHTML.includes("<script>nope()"));
  assert.ok(elMissing.shadowRoot.innerHTML.includes("&lt;script&gt;nope()&lt;/script&gt;"));
  assert.strictEqual(fetchCalls, 1, "still only 1 memoized fetch");

  console.log("EMBED_VM_TESTS_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", node_harness, str(EMBED_JS_PATH), str(REAL_CARDS_PATH)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node VM embed test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("EMBED_VM_TESTS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
