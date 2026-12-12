"""Unit tests for PWA assets (manifest.json, icon.svg, sw.js)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest
import xml.etree.ElementTree as ET


REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
MANIFEST_PATH = DOCS_DIR / "manifest.json"
ICON_PATH = DOCS_DIR / "icon.svg"
SW_PATH = DOCS_DIR / "sw.js"

SVG_NS = "{http://www.w3.org/2000/svg}"


class TestManifest(unittest.TestCase):
    """Validate docs/manifest.json structure and required Web App Manifest fields."""

    def test_manifest_exists_and_is_valid_json_object(self) -> None:
        self.assertTrue(MANIFEST_PATH.is_file(), "docs/manifest.json must exist")
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)

    def test_manifest_required_fields_and_values(self) -> None:
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

        expected = {
            "name": "India Credit Cards — Verified Discovery",
            "short_name": "IndiaCards",
            "description": (
                "Evidence-first Indian credit card discovery, Net ₹ calculator, "
                "wallet optimizer, and devaluation tracker."
            ),
            "start_url": "./index.html",
            "scope": "./",
            "display": "standalone",
            "background_color": "#f5f6fa",
            "theme_color": "#0071e3",
        }
        for key, value in expected.items():
            self.assertIn(key, data, f"Missing required manifest key: {key}")
            self.assertEqual(data[key], value)

    def test_manifest_icons_and_referenced_files_exist(self) -> None:
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

        start_file = (DOCS_DIR / data["start_url"]).resolve()
        self.assertTrue(start_file.is_file(), f"start_url target missing: {start_file}")

        icons = data.get("icons")
        self.assertIsInstance(icons, list)
        self.assertGreaterEqual(len(icons), 1)

        svg_icons = [icon for icon in icons if icon.get("src") == "./icon.svg"]
        self.assertEqual(len(svg_icons), 1)
        icon = svg_icons[0]
        self.assertEqual(icon.get("sizes"), "any")
        self.assertEqual(icon.get("type"), "image/svg+xml")
        self.assertEqual(icon.get("purpose"), "any maskable")

        for entry in icons:
            icon_file = (DOCS_DIR / entry["src"]).resolve()
            self.assertTrue(icon_file.is_file(), f"Icon target missing: {icon_file}")


class TestIconSvg(unittest.TestCase):
    """Validate docs/icon.svg XML well-formedness and 512x512 structure."""

    def test_icon_svg_parses_with_element_tree(self) -> None:
        self.assertTrue(ICON_PATH.is_file(), "docs/icon.svg must exist")
        tree = ET.parse(ICON_PATH)
        root = tree.getroot()

        self.assertEqual(root.tag, f"{SVG_NS}svg")
        self.assertEqual(root.attrib.get("width"), "512")
        self.assertEqual(root.attrib.get("height"), "512")
        self.assertEqual(root.attrib.get("viewBox"), "0 0 512 512")

    def test_icon_svg_contains_expected_visual_layers(self) -> None:
        root = ET.parse(ICON_PATH).getroot()

        defs = root.find(f"{SVG_NS}defs")
        self.assertIsNotNone(defs, "SVG should define gradients/clipPaths in <defs>")
        gradients = defs.findall(f"{SVG_NS}linearGradient")
        self.assertGreaterEqual(len(gradients), 3)

        rects = root.findall(f".//{SVG_NS}rect")
        rounded_base = [
            r
            for r in rects
            if r.attrib.get("width") == "512"
            and r.attrib.get("height") == "512"
            and r.attrib.get("rx")
        ]
        self.assertGreaterEqual(
            len(rounded_base), 1, "SVG should include a rounded 512x512 background square"
        )

        card_group = root.find(f".//{SVG_NS}g[@id='credit-card']")
        chip_group = root.find(f".//{SVG_NS}g[@id='emv-chip']")
        self.assertIsNotNone(card_group, "SVG should include credit card silhouette group")
        self.assertIsNotNone(chip_group, "SVG should include EMV chip detail group")


class TestServiceWorker(unittest.TestCase):
    """Validate docs/sw.js syntax via node --check and verify caching behavior."""

    def _require_node(self) -> str:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node executable is required to validate docs/sw.js")
        return node_bin  # type: ignore[return-value]

    def test_sw_syntax_with_node_check(self) -> None:
        self.assertTrue(SW_PATH.is_file(), "docs/sw.js must exist")
        node_bin = self._require_node()

        result = subprocess.run(
            [node_bin, "--check", str(SW_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"node --check failed for docs/sw.js:\n{result.stderr}",
        )
        self.assertEqual(result.stderr.strip(), "")

    def test_sw_contract_constants_and_handlers(self) -> None:
        source = SW_PATH.read_text(encoding="utf-8")

        self.assertIn('CACHE_NAME = "indiacards-v1"', source)
        for asset in ('"./"', '"./index.html"', '"./manifest.json"', '"./icon.svg"'):
            self.assertIn(asset, source)
        self.assertIn("skipWaiting()", source)
        self.assertIn("clients.claim()", source)
        self.assertIn('addEventListener("install"', source)
        self.assertIn('addEventListener("activate"', source)
        self.assertIn('addEventListener("fetch"', source)

    def test_sw_lifecycle_and_caching_strategies(self) -> None:
        node_bin = self._require_node()
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const swPath = process.argv[1];
const swSource = fs.readFileSync(swPath, "utf8");

const ORIGIN = "https://example.github.io";
const BASE = ORIGIN + "/MFAPIs-Credit-Card-ETL/";

const stores = new Map();
stores.set("indiacards-v0", new Map());
stores.set("other-repo-v1", new Map());

function normalizeKey(req) {
  const raw = typeof req === "string" ? req : req.url;
  return new URL(raw, BASE).href;
}

const cachesMock = {
  async open(name) {
    if (!stores.has(name)) stores.set(name, new Map());
    const store = stores.get(name);
    return {
      async addAll(urls) {
        for (const u of urls) {
          store.set(normalizeKey(u), new Response("precached:" + u, { status: 200 }));
        }
      },
      async put(req, res) {
        store.set(normalizeKey(req), res);
      },
      async match(req) {
        const hit = store.get(normalizeKey(req));
        return hit ? hit.clone() : undefined;
      },
    };
  },
  async keys() {
    return Array.from(stores.keys());
  },
  async delete(name) {
    return stores.delete(name);
  },
};

const listeners = {};
let skipWaitingCalled = false;
let clientsClaimCalled = false;
let fetchImpl = async () => {
  throw new Error("offline");
};

const sandbox = {
  URL,
  Response,
  Headers,
  caches: cachesMock,
  fetch: (req) => fetchImpl(req),
  self: null,
};
sandbox.self = {
  location: new URL(BASE + "sw.js"),
  addEventListener: (type, fn) => {
    listeners[type] = fn;
  },
  skipWaiting: async () => {
    skipWaitingCalled = true;
  },
  clients: {
    claim: async () => {
      clientsClaimCalled = true;
    },
  },
};

vm.runInNewContext(swSource, sandbox, { filename: swPath });

async function dispatchLifecycle(type) {
  const promises = [];
  listeners[type]({ waitUntil: (p) => promises.push(p) });
  await Promise.all(promises);
}

async function dispatchFetch(req) {
  let responsePromise = null;
  const background = [];
  listeners.fetch({
    request: req,
    respondWith: (p) => {
      responsePromise = p;
    },
    waitUntil: (p) => {
      background.push(p);
    },
  });
  const response = await responsePromise;
  await Promise.all(background);
  return response;
}

function makeRequest(path, opts = {}) {
  return {
    url: new URL(path, BASE).href,
    method: opts.method || "GET",
    mode: opts.mode || "cors",
    destination: opts.destination || "",
    headers: new Headers(opts.headers || {}),
  };
}

(async () => {
  // 1. Install pre-caches core shell and calls skipWaiting
  await dispatchLifecycle("install");
  assert.strictEqual(skipWaitingCalled, true);
  const v1 = stores.get("indiacards-v1");
  assert.ok(v1.has(BASE));
  assert.ok(v1.has(BASE + "index.html"));
  assert.ok(v1.has(BASE + "manifest.json"));
  assert.ok(v1.has(BASE + "icon.svg"));

  // 2. Activate removes old indiacards cache, preserves unrelated origin cache, claims clients
  await dispatchLifecycle("activate");
  assert.strictEqual(clientsClaimCalled, true);
  assert.strictEqual(stores.has("indiacards-v0"), false);
  assert.strictEqual(stores.has("indiacards-v1"), true);
  assert.strictEqual(stores.has("other-repo-v1"), true);

  // 3. Network-first for ./data/*.json updates cache when online & falls back when offline
  fetchImpl = async () =>
    new Response(JSON.stringify({ cards: [1, 2] }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  const dataOnline = await dispatchFetch(makeRequest("./data/cards.json"));
  assert.strictEqual(await dataOnline.text(), JSON.stringify({ cards: [1, 2] }));

  fetchImpl = async () => {
    throw new Error("network down");
  };
  const dataOffline = await dispatchFetch(makeRequest("./data/cards.json"));
  assert.strictEqual(await dataOffline.text(), JSON.stringify({ cards: [1, 2] }));

  // 4. Network-first for HTML navigation falls back to cached shell when offline
  fetchImpl = async () => new Response("<html>fresh</html>", { status: 200 });
  const navOnline = await dispatchFetch(
    makeRequest("./index.html", { mode: "navigate", destination: "document" })
  );
  assert.strictEqual(await navOnline.text(), "<html>fresh</html>");

  fetchImpl = async () => {
    throw new Error("offline");
  };
  const navOffline = await dispatchFetch(
    makeRequest("./cards/hdfc-infinia/", { mode: "navigate", destination: "document" })
  );
  assert.strictEqual(await navOffline.text(), "<html>fresh</html>");

  // 5. Stale-while-revalidate for static assets returns cached copy and updates in background
  fetchImpl = async () => new Response("<svg>updated</svg>", { status: 200 });
  const swrFirst = await dispatchFetch(makeRequest("./icon.svg"));
  assert.strictEqual(await swrFirst.text(), "precached:./icon.svg");

  const swrSecond = await dispatchFetch(makeRequest("./icon.svg"));
  assert.strictEqual(await swrSecond.text(), "<svg>updated</svg>");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        result = subprocess.run(
            [node_bin, "-e", harness, str(SW_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"Service worker behavior test failed:\nSTDOUT: {result.stdout}\nSTDERR: {result.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
