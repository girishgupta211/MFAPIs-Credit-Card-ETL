"""Automated static integrity, Global Search Spotlight, and Super-App UI tests for docs/index.html."""

from __future__ import annotations

from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
INDEX_HTML_PATH = DOCS_DIR / "index.html"
DOCS_DATA_DIR = DOCS_DIR / "data"

VOID_HTML_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


class _StrictHtmlInspector(HTMLParser):
    """Strict HTML inspector for tag balance, static IDs, links, styles, and inline scripts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[tuple[str, tuple[int, int]]] = []
        self.errors: list[str] = []
        self.ids: list[str] = []
        self.id_tags: dict[str, str] = {}
        self.links: list[dict[str, str | None]] = []
        self.styles: list[str] = []
        self.scripts: list[str] = []
        self._capture_tag: str | None = None
        self._capture_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = dict(attrs)
        if "id" in attr_map and attr_map["id"] is not None:
            elem_id = attr_map["id"]
            self.ids.append(elem_id)
            self.id_tags[elem_id] = lower
        if lower == "link":
            self.links.append(attr_map)
        if lower not in VOID_HTML_TAGS:
            self.stack.append((lower, self.getpos()))
        if lower in ("style", "script"):
            self._capture_tag = lower
            self._capture_buf = []

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = dict(attrs)
        if "id" in attr_map and attr_map["id"] is not None:
            elem_id = attr_map["id"]
            self.ids.append(elem_id)
            self.id_tags[elem_id] = lower
        if lower == "link":
            self.links.append(attr_map)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in ("style", "script") and self._capture_tag == lower:
            content = "".join(self._capture_buf)
            if lower == "style":
                self.styles.append(content)
            else:
                self.scripts.append(content)
            self._capture_tag = None
            self._capture_buf = []
        if lower in VOID_HTML_TAGS:
            return
        if not self.stack:
            self.errors.append(f"Unexpected closing tag </{lower}> at line {self.getpos()[0]}")
            return
        top_tag, opened_pos = self.stack.pop()
        if top_tag != lower:
            self.errors.append(
                f"Mismatched closing tag </{lower}> at line {self.getpos()[0]}; "
                f"expected </{top_tag}> opened at line {opened_pos[0]}"
            )

    def handle_data(self, data: str) -> None:
        if self._capture_tag is not None:
            self._capture_buf.append(data)


def _inspect_index_html() -> _StrictHtmlInspector:
    html = INDEX_HTML_PATH.read_text(encoding="utf-8")
    inspector = _StrictHtmlInspector()
    inspector.feed(html)
    inspector.close()
    return inspector


def _require_node() -> str:
    node_bin = shutil.which("node")
    if not node_bin:
        raise AssertionError("node executable is required to run UI JS tests")
    return node_bin


_NODE_VM_HARNESS = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const indexPath = process.argv[1];
const dataDir = process.argv[2];
const initOpts = JSON.parse(process.argv[3] || "{}");
const testBody = process.argv[4];

const html = fs.readFileSync(indexPath, "utf8");

// Extract all inline <script> blocks in document order
const scripts = [];
const scriptRx = /<script\b[^>]*>([\s\S]*?)<\/script>/gi;
let m;
while ((m = scriptRx.exec(html)) !== null) {
  scripts.push(m[1]);
}
assert.ok(scripts.length >= 2, "Expected at least 2 inline <script> blocks in docs/index.html");

class MockClassList {
  constructor() {
    this._set = new Set();
  }
  add(...names) {
    for (const n of names) {
      if (n) this._set.add(String(n));
    }
  }
  remove(...names) {
    for (const n of names) {
      this._set.delete(String(n));
    }
  }
  toggle(name, force) {
    const key = String(name);
    if (force === undefined) {
      if (this._set.has(key)) {
        this._set.delete(key);
        return false;
      }
      this._set.add(key);
      return true;
    }
    if (force) {
      this._set.add(key);
      return true;
    }
    this._set.delete(key);
    return false;
  }
  contains(name) {
    return this._set.has(String(name));
  }
  toArray() {
    return Array.from(this._set);
  }
}

const byId = new Map();
const dynamicById = new Map();

class MockElement {
  constructor(tagName, id = "") {
    this.tagName = String(tagName || "DIV").toUpperCase();
    this.id = id;
    this.attributes = new Map();
    if (id) this.attributes.set("id", id);
    this.dataset = {};
    this.style = {};
    this.classList = new MockClassList();
    this.value = "";
    this.textContent = "";
    this._innerHTML = "";
    this._parsedNodes = [];
    this.children = [];
    this.isContentEditable = false;
    this.focused = false;
    this.selected = false;
  }
  setAttribute(name, val) {
    const k = String(name);
    const v = String(val);
    this.attributes.set(k, v);
    if (k === "id") this.id = v;
    if (k.startsWith("data-")) {
      const camel = k
        .slice(5)
        .replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = v;
    }
  }
  getAttribute(name) {
    const k = String(name);
    return this.attributes.has(k) ? this.attributes.get(k) : null;
  }
  removeAttribute(name) {
    this.attributes.delete(String(name));
  }
  focus() {
    this.focused = true;
    mockDocument.activeElement = this;
  }
  blur() {
    this.focused = false;
    if (mockDocument.activeElement === this) {
      mockDocument.activeElement = mockDocument.body;
    }
  }
  select() {
    this.selected = true;
  }
  scrollIntoView() {}
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) this.children.splice(idx, 1);
    return child;
  }
  get innerHTML() {
    return this._innerHTML;
  }
  set innerHTML(val) {
    this._innerHTML = String(val ?? "");
    this._parsedNodes = [];
    // Parse lightweight virtual nodes for data-gs-idx, buttons, and nested IDs
    const tagRx = /<([a-zA-Z0-9-]+)\b([^>]*)>/g;
    let tm;
    while ((tm = tagRx.exec(this._innerHTML)) !== null) {
      const tag = tm[1].toUpperCase();
      const rawAttrs = tm[2] || "";
      const hasGsIdx = /\bdata-gs-idx=/.test(rawAttrs);
      const hasId = /\bid=/.test(rawAttrs);
      const isButton = tag === "BUTTON";
      if (!hasGsIdx && !hasId && !isButton) continue;
      const node = new MockElement(tag);
      const attrRx = /([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
      let am;
      while ((am = attrRx.exec(rawAttrs)) !== null) {
        const ak = am[1];
        const av = am[2] !== undefined ? am[2] : am[3];
        if (ak === "class") {
          for (const cls of av.split(/\s+/).filter(Boolean)) node.classList.add(cls);
        } else {
          node.setAttribute(ak, av);
        }
      }
      this._parsedNodes.push(node);
      if (node.id && !byId.has(node.id)) {
        dynamicById.set(node.id, node);
      }
    }
  }
  querySelectorAll(selector) {
    if (selector === "[data-gs-idx]") {
      return this._parsedNodes.filter((n) => n.dataset.gsIdx !== undefined);
    }
    if (selector === "button") {
      return this._parsedNodes.filter((n) => n.tagName === "BUTTON");
    }
    return [];
  }
}

// Register all static elements with id="..." from docs/index.html
const staticTagRx = /<([a-zA-Z0-9-]+)\b([^>]*\bid\s*=\s*["']([^"']+)["'][^>]*)>/g;
let sm;
while ((sm = staticTagRx.exec(html)) !== null) {
  const tag = sm[1];
  const rawAttrs = sm[2];
  const id = sm[3];
  const el = new MockElement(tag, id);
  const attrRx = /([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  let am;
  while ((am = attrRx.exec(rawAttrs)) !== null) {
    const ak = am[1];
    const av = am[2] !== undefined ? am[2] : am[3];
    if (ak === "class") {
      for (const cls of av.split(/\s+/).filter(Boolean)) el.classList.add(cls);
    } else {
      el.setAttribute(ak, av);
    }
  }
  byId.set(id, el);
}

const storageMap = new Map(Object.entries(initOpts.localStorage || {}));
const localStorageMock = {
  getItem(k) {
    return storageMap.has(String(k)) ? storageMap.get(String(k)) : null;
  },
  setItem(k, v) {
    storageMap.set(String(k), String(v));
  },
  removeItem(k) {
    storageMap.delete(String(k));
  },
  clear() {
    storageMap.clear();
  },
};

const documentElement = new MockElement("HTML");
const bodyElement = new MockElement("BODY");
const mockDocument = {
  documentElement,
  body: bodyElement,
  activeElement: bodyElement,
  getElementById(id) {
    return byId.get(id) || dynamicById.get(id) || null;
  },
  createElement(tag) {
    return new MockElement(tag);
  },
  execCommand() {
    return true;
  },
};

const windowListeners = new Map();
const mockLocation = {
  _hash: String(initOpts.hash || ""),
  get hash() {
    return this._hash;
  },
  set hash(v) {
    const s = String(v || "");
    this._hash = s && !s.startsWith("#") ? "#" + s : s;
  },
  get href() {
    return "https://example.github.io/MFAPIs-Credit-Card-ETL/index.html" + this._hash;
  },
};

const mockHistory = {
  replaceState(_state, _title, url) {
    if (typeof url === "string" && url.startsWith("#")) {
      mockLocation.hash = url;
    }
  },
};

function dispatchWindowEvent(type, ev = {}) {
  const handlers = windowListeners.get(type) || [];
  let defaultPrevented = false;
  let propagationStopped = false;
  const eventObj = Object.assign(
    {
      type,
      preventDefault() {
        defaultPrevented = true;
      },
      stopPropagation() {
        propagationStopped = true;
      },
      get defaultPrevented() {
        return defaultPrevented;
      },
      get propagationStopped() {
        return propagationStopped;
      },
    },
    ev
  );
  for (const fn of handlers) {
    fn(eventObj);
  }
  return eventObj;
}

const dataFiles = {
  "cards.json": path.join(dataDir, "cards.json"),
  "transfers.json": path.join(dataDir, "transfers.json"),
  "insights.json": path.join(dataDir, "insights.json"),
  "changelog.json": path.join(dataDir, "changelog.json"),
};

async function mockFetch(url) {
  const baseName = path.basename(String(url || "").split("?")[0]);
  const fullPath = dataFiles[baseName];
  if (!fullPath || !fs.existsSync(fullPath)) {
    return {
      ok: false,
      status: 404,
      async json() {
        throw new Error("Not found: " + url);
      },
      async text() {
        return "";
      },
    };
  }
  const raw = fs.readFileSync(fullPath, "utf8");
  return {
    ok: true,
    status: 200,
    async json() {
      return JSON.parse(raw);
    },
    async text() {
      return raw;
    },
  };
}

function unrefSetTimeout(fn, delay) {
  const handle = setTimeout(fn, delay);
  if (handle && typeof handle.unref === "function") handle.unref();
  return handle;
}

const sandbox = {
  assert,
  console,
  URL,
  URLSearchParams,
  Map,
  Set,
  Promise,
  JSON,
  Math,
  Date,
  RegExp,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Error,
  setTimeout: unrefSetTimeout,
  clearTimeout,
  document: mockDocument,
  localStorage: localStorageMock,
  location: mockLocation,
  history: mockHistory,
  fetch: mockFetch,
  navigator: {
    serviceWorker: {
      register: async () => ({}),
    },
    clipboard: {
      writeText: async () => {},
    },
  },
  __dispatchWindowEvent: dispatchWindowEvent,
  __MockElement: MockElement,
};

sandbox.window = {
  addEventListener(type, fn) {
    if (!windowListeners.has(type)) windowListeners.set(type, []);
    windowListeners.get(type).push(fn);
  },
  matchMedia() {
    return { matches: Boolean(initOpts.prefersDark) };
  },
  scrollTo() {},
  location: mockLocation,
  history: mockHistory,
  localStorage: localStorageMock,
  document: mockDocument,
};
sandbox.self = sandbox.window;
sandbox.globalThis = sandbox;

const ctx = vm.createContext(sandbox);
for (let i = 0; i < scripts.length; i++) {
  vm.runInContext(scripts[i], ctx, { filename: `docs/index.html#script-${i}` });
}

const runnerSource = `(async () => {
  // Wait for bootstrap loadData(), loadInsights(), loadTransfers() to finish
  for (let i = 0; i < 60; i++) {
    if (state.cards.length > 0 && state.insights.loaded && state.transfers.loaded) break;
    await new Promise((r) => setTimeout(r, 5));
  }
  await loadChangelog();
  assert.ok(state.cards.length > 0, "Expected real cards.json to load");
  assert.strictEqual(state.insights.loaded, true, "Expected real insights.json to load");
  assert.strictEqual(state.transfers.loaded, true, "Expected real transfers.json to load");
  assert.strictEqual(state.changelog.loaded, true, "Expected real changelog.json to load");

  ${testBody}
})()`;

vm.runInContext(runnerSource, ctx, { filename: "ui-test-case.js" }).catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


def _run_ui_vm_test(test_body_js: str, init_opts: dict | None = None) -> None:
    node_bin = _require_node()
    result = subprocess.run(
        [
            node_bin,
            "-e",
            _NODE_VM_HARNESS,
            str(INDEX_HTML_PATH),
            str(DOCS_DATA_DIR),
            json.dumps(init_opts or {}),
            test_body_js,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"Node VM UI test failed (exit {result.returncode}):\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )


class TestStaticHtmlIntegrity(unittest.TestCase):
    """Static HTML structure, tag balance, unique IDs, and PWA/Global Search links."""

    def test_html_balanced_tags_zero_parser_errors_and_unique_static_ids(self) -> None:
        self.assertTrue(INDEX_HTML_PATH.is_file(), "docs/index.html must exist")
        inspector = _inspect_index_html()

        self.assertEqual(inspector.errors, [], f"HTML tag mismatch errors: {inspector.errors}")
        self.assertEqual(inspector.stack, [], f"Unclosed HTML tags at EOF: {inspector.stack}")

        self.assertGreater(len(inspector.ids), 10, "Expected static element IDs in docs/index.html")
        seen: set[str] = set()
        duplicates: list[str] = []
        for elem_id in inspector.ids:
            if elem_id in seen:
                duplicates.append(elem_id)
            seen.add(elem_id)
        self.assertEqual(duplicates, [], f"Duplicate static element IDs found: {duplicates}")

    def test_required_global_search_theme_and_pwa_elements(self) -> None:
        inspector = _inspect_index_html()
        static_ids = set(inspector.ids)

        for required_id in (
            "global-search-btn",
            "global-search-overlay",
            "global-search-input",
            "global-search-results",
            "theme-toggle",
        ):
            self.assertIn(required_id, static_ids, f"Missing required element #{required_id}")

        self.assertEqual(inspector.id_tags["global-search-input"], "input")
        self.assertEqual(inspector.id_tags["global-search-btn"], "button")
        self.assertEqual(inspector.id_tags["theme-toggle"], "button")

        manifest_links = [lnk for lnk in inspector.links if lnk.get("rel") == "manifest"]
        icon_links = [lnk for lnk in inspector.links if lnk.get("rel") == "icon"]
        self.assertEqual(len(manifest_links), 1, 'Expected <link rel="manifest"> in <head>')
        self.assertEqual(len(icon_links), 1, 'Expected <link rel="icon"> in <head>')
        self.assertTrue(manifest_links[0].get("href"), "manifest link must specify href")
        self.assertTrue(icon_links[0].get("href"), "icon link must specify href")

        manifest_file = (DOCS_DIR / str(manifest_links[0]["href"])).resolve()
        icon_file = (DOCS_DIR / str(icon_links[0]["href"])).resolve()
        self.assertTrue(manifest_file.is_file(), f"Linked manifest missing: {manifest_file}")
        self.assertTrue(icon_file.is_file(), f"Linked icon missing: {icon_file}")


class TestCssAndJsSyntax(unittest.TestCase):
    """CSS brace balancing and Node syntax validation for all inline scripts."""

    def test_css_balanced_braces(self) -> None:
        inspector = _inspect_index_html()
        self.assertGreaterEqual(len(inspector.styles), 1, "Expected at least one inline <style> block")

        comment_re = re.compile(r"/\*[\s\S]*?\*/")
        string_re = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')

        for idx, css in enumerate(inspector.styles):
            cleaned = string_re.sub('""', comment_re.sub("", css))
            opens = cleaned.count("{")
            closes = cleaned.count("}")
            self.assertEqual(
                opens,
                closes,
                f"Style block #{idx} has unbalanced braces: {{={opens}, }}={closes}",
            )
            self.assertGreater(opens, 50, f"Style block #{idx} unexpectedly small ({opens} blocks)")

            depth = 0
            for pos, ch in enumerate(cleaned):
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    self.assertGreaterEqual(
                        depth,
                        0,
                        f"Style block #{idx} has stray closing brace at offset {pos}",
                    )
            self.assertEqual(depth, 0, f"Style block #{idx} ended with unclosed brace depth {depth}")

    def test_inline_scripts_pass_node_check(self) -> None:
        inspector = _inspect_index_html()
        node_bin = _require_node()
        self.assertGreaterEqual(len(inspector.scripts), 2, "Expected head + main inline <script> blocks")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for idx, script in enumerate(inspector.scripts):
                js_file = tmp_dir / f"inline_script_{idx}.js"
                js_file.write_text(script, encoding="utf-8")
                res = subprocess.run(
                    [node_bin, "--check", str(js_file)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    res.returncode,
                    0,
                    f"node --check failed on inline <script> #{idx}:\n{res.stderr}",
                )
                self.assertEqual(res.stderr.strip(), "")


class TestGlobalSearchSpotlight(unittest.TestCase):
    """End-to-end Global Search Spotlight functional tests in an isolated Node VM DOM harness."""

    def test_zero_state_displays_quick_jump_tools_and_clickable_suggestion_chips(self) -> None:
        _run_ui_vm_test(
            r"""
            openGlobalSearch();
            const overlay = document.getElementById("global-search-overlay");
            const results = document.getElementById("global-search-results");
            const input = document.getElementById("global-search-input");

            assert.strictEqual(state.globalSearch.open, true);
            assert.strictEqual(overlay.classList.contains("open"), true);
            assert.ok(results.innerHTML.includes("Quick Jump Tools"));
            assert.ok(results.innerHTML.includes("Try Searching or Asking"));
            assert.strictEqual(state.globalSearch.actions.length, GLOBAL_SEARCH_TOOLS.length);

            for (const tool of GLOBAL_SEARCH_TOOLS) {
              assert.ok(results.innerHTML.includes(esc(tool.title)), "Missing tool: " + tool.title);
            }
            for (const suggestion of GLOBAL_SEARCH_SUGGESTIONS) {
              assert.ok(results.innerHTML.includes(esc(suggestion)), "Missing chip: " + suggestion);
              assert.ok(results.innerHTML.includes("setGlobalSearchQuery("), "Suggestion chips must be clickable");
            }

            // Clicking a suggestion chip populates input and triggers live results
            setGlobalSearchQuery("HDFC Infinia");
            assert.strictEqual(state.globalSearch.query, "HDFC Infinia");
            assert.strictEqual(input.value, "HDFC Infinia");
            assert.ok(results.innerHTML.includes("Infinia"));
            """
        )

    def test_card_search_ranking_and_quick_compare_updates_dock(self) -> None:
        _run_ui_vm_test(
            r"""
            openGlobalSearch();
            const results = document.getElementById("global-search-results");
            const dock = document.getElementById("compare-dock");
            const dockChips = document.getElementById("dock-chips");
            const badge = document.getElementById("tab-compare-count");

            // 1. Search "HDFC Infinia"
            onGlobalSearchInput("HDFC Infinia");
            assert.ok(results.innerHTML.includes("Credit Cards ("), "Expected Credit Cards section");
            assert.ok(results.innerHTML.includes("Infinia"), "Expected HDFC Infinia result");
            const infiniaMatch = results.innerHTML.match(/gsToggleCompareQuick\(event,\s*'([^']+)'\)/);
            assert.ok(infiniaMatch, "Expected quick + Compare button on card result");
            const infiniaId = infiniaMatch[1];
            const infiniaCard = state.cards.find((c) => c.card_id === infiniaId);
            assert.ok(infiniaCard && /infinia/i.test(infiniaCard.card_name), "Top quick-compare hit should be Infinia");

            let stopped = false;
            gsToggleCompareQuick({ stopPropagation() { stopped = true; } }, infiniaId);
            assert.strictEqual(stopped, true, "Quick compare should stop event propagation");
            assert.deepStrictEqual(state.compareIds, [infiniaId]);
            assert.strictEqual(dock.classList.contains("visible"), true);
            assert.ok(dockChips.innerHTML.includes(esc(infiniaCard.card_name)));
            assert.strictEqual(badge.textContent, "(1)");
            assert.strictEqual(state.globalSearch.open, true, "Quick compare should keep Spotlight open");
            assert.ok(results.innerHTML.includes("Comparing"), "Quick compare button should toggle to Comparing");

            // 2. Search "SBI Cashback" and quick-add second card
            onGlobalSearchInput("SBI Cashback");
            assert.ok(results.innerHTML.includes("Cashback SBI Card"), "Expected Cashback SBI Card result");
            const sbiMatch = results.innerHTML.match(/gsToggleCompareQuick\(event,\s*'([^']+)'\)/);
            assert.ok(sbiMatch, "Expected quick + Compare button for SBI Cashback");
            const sbiId = sbiMatch[1];
            const sbiCard = state.cards.find((c) => c.card_id === sbiId);
            assert.ok(sbiCard && /cashback sbi/i.test(sbiCard.card_name), "Top hit should be Cashback SBI Card");

            gsToggleCompareQuick({ stopPropagation() {} }, sbiId);
            assert.deepStrictEqual(state.compareIds, [infiniaId, sbiId]);
            assert.strictEqual(badge.textContent, "(2)");
            assert.ok(dockChips.innerHTML.includes(esc(infiniaCard.card_name)));
            assert.ok(dockChips.innerHTML.includes(esc(sbiCard.card_name)));
            """
        )

    def test_natural_language_search_instant_answer_and_discover_handoff(self) -> None:
        _run_ui_vm_test(
            r"""
            openGlobalSearch();
            const results = document.getElementById("global-search-results");

            // 1. Lifetime free RuPay UPI card
            onGlobalSearchInput("Lifetime free RuPay UPI card");
            assert.ok(results.innerHTML.includes("gs-nl-box"), "Expected Instant Answer box");
            assert.ok(results.innerHTML.includes("Instant Answer"), "Expected Instant Answer heading");
            const nl1 = runNaturalLanguageQuery("Lifetime free RuPay UPI card");
            assert.ok(nl1 && nl1.top3.length > 0, "Expected verified LTF RuPay UPI matches");
            for (const item of nl1.top3) {
              const c = item.card;
              const isVerifiedFree = c.annual_fee === 0 || (c.joining_fee === 0 && c.annual_fee == null);
              assert.strictEqual(isVerifiedFree, true, "Evidence-first: never treat unknown fee as ₹0: " + c.card_name);
              assert.ok(
                c.upi_enabled || (c.card_network || []).includes("RuPay"),
                "Expected UPI / RuPay card: " + c.card_name
              );
            }

            // 2. Zero forex travel card
            onGlobalSearchInput("Zero forex travel card");
            assert.ok(results.innerHTML.includes("gs-nl-box"), "Expected Instant Answer box for zero forex");
            assert.ok(results.innerHTML.includes("Full Instant Answer"), "Expected Discover Instant Ask CTA");
            const nl2 = runNaturalLanguageQuery("Zero forex travel card");
            assert.ok(nl2 && nl2.top3.length > 0, "Expected verified zero forex travel matches");
            for (const item of nl2.top3) {
              assert.strictEqual(
                Number(item.card.forex_markup_pct),
                0,
                "Evidence-first: zero forex match must have verified 0% markup: " + item.card.card_name
              );
            }

            // 3. Hand off to full Discover Instant Ask cleanly
            gsViewAllInDiscover("Zero forex travel card", true);
            assert.strictEqual(state.globalSearch.open, false);
            assert.strictEqual(state.view, "discover");
            assert.strictEqual(location.hash, "#discover");
            assert.strictEqual(state.filters.q, "Zero forex travel card");
            assert.strictEqual(state.nl.askMode, true);
            assert.ok(state.nl.lastResult && state.nl.lastResult.matches.length > 0);
            const appHtml = document.getElementById("app").innerHTML;
            assert.ok(appHtml.includes(esc(nl2.top3[0].card.card_name)), "Discover should render top Instant Ask match");
            """
        )

    def test_transfer_partner_and_lounge_network_search_navigates_to_prefiltered_matrix(self) -> None:
        _run_ui_vm_test(
            r"""
            openGlobalSearch();
            const results = document.getElementById("global-search-results");

            // 1. Transfer partner search: "KrisFlyer"
            onGlobalSearchInput("KrisFlyer");
            assert.ok(results.innerHTML.includes("Transfer Partners"), "Expected Transfer Partners section");
            const kfBtnMatch = results.innerHTML.match(
              /data-gs-idx="(\d+)"[^>]*>[\s\S]*?KrisFlyer/i
            );
            assert.ok(kfBtnMatch, "Expected KrisFlyer transfer partner action in Spotlight");
            const kfMatches = getActiveTransferRows().filter((r) => /krisflyer/i.test(r.partner));
            assert.ok(kfMatches.length > 0, "Expected >0 KrisFlyer transfer rows");

            // Find the exact transfer partner action (title includes "KrisFlyer ·")
            const kfPartnerIdxMatch = results.innerHTML.match(
              /data-gs-idx="(\d+)"[^>]*>[\s\S]*?<div class="gs-item-title">[^<]*KrisFlyer\s*·/i
            );
            assert.ok(kfPartnerIdxMatch, "Expected dedicated KrisFlyer partner row");
            gsExecuteAction(Number(kfPartnerIdxMatch[1]));

            assert.strictEqual(state.globalSearch.open, false);
            assert.strictEqual(state.view, "insights");
            assert.strictEqual(state.insights.subtab, "matrix");
            assert.strictEqual(location.hash, "#insights?tab=matrix");
            assert.ok(/krisflyer/i.test(state.transfers.partnerQuery), "Expected pre-filtered KrisFlyer partnerQuery");
            assert.ok(document.getElementById("app").innerHTML.includes("KrisFlyer"));

            // 2. Lounge network search: "Priority Pass"
            openGlobalSearch();
            onGlobalSearchInput("Priority Pass");
            assert.ok(results.innerHTML.includes("Priority Pass Lounge Network"), "Expected Priority Pass network hit");
            const ppCountMatch = results.innerHTML.match(/(\d+)\s+verified cards detected/);
            assert.ok(ppCountMatch && Number(ppCountMatch[1]) > 0, "Expected >0 verified Priority Pass cards");

            const ppIdxMatch = results.innerHTML.match(
              /data-gs-idx="(\d+)"[^>]*>[\s\S]*?Priority Pass Lounge Network/
            );
            assert.ok(ppIdxMatch, "Expected Priority Pass action index");
            gsExecuteAction(Number(ppIdxMatch[1]));

            assert.strictEqual(state.globalSearch.open, false);
            assert.strictEqual(state.view, "insights");
            assert.strictEqual(state.insights.subtab, "matrix");
            assert.strictEqual(location.hash, "#insights?tab=matrix");
            assert.strictEqual(state.transfers.loungeQuery, "Priority Pass");
            assert.ok(document.getElementById("app").innerHTML.includes("Priority Pass"));
            """
        )

    def test_insights_search_finds_live_editorial_guides_and_navigates_to_article(self) -> None:
        _run_ui_vm_test(
            r"""
            openGlobalSearch();
            const results = document.getElementById("global-search-results");

            onGlobalSearchInput("forex");
            assert.strictEqual(state.insights.fromFile, true, "Expected live insights.json to be loaded");
            assert.ok(results.innerHTML.includes("Insights &amp; Guides ("), "Expected Insights & Guides section");

            const insightSectionStart = results.innerHTML.indexOf("Insights &amp; Guides (");
            assert.ok(insightSectionStart >= 0);
            const insightSlice = results.innerHTML.slice(insightSectionStart);
            const idxMatch = insightSlice.match(/data-gs-idx="(\d+)"/);
            assert.ok(idxMatch, "Expected clickable insight article item");

            gsExecuteAction(Number(idxMatch[1]));
            assert.strictEqual(state.globalSearch.open, false);
            assert.strictEqual(state.view, "insight");
            assert.ok(state.insightSlug && state.insightSlug.length > 0, "Expected non-empty insight slug");
            assert.strictEqual(location.hash, "#insight/" + encodeURIComponent(state.insightSlug));

            const appHtml = document.getElementById("app").innerHTML;
            assert.ok(/forex/i.test(appHtml), "Rendered insight article should contain forex content");
            """
        )

    def test_keyboard_shortcuts_cmd_ctrl_k_slash_arrows_enter_and_escape(self) -> None:
        _run_ui_vm_test(
            r"""
            // 1. Cmd+K toggles Spotlight open and closed
            let ev = __dispatchWindowEvent("keydown", { key: "k", metaKey: true });
            assert.strictEqual(ev.defaultPrevented, true);
            assert.strictEqual(state.globalSearch.open, true);

            ev = __dispatchWindowEvent("keydown", { key: "k", metaKey: true });
            assert.strictEqual(ev.defaultPrevented, true);
            assert.strictEqual(state.globalSearch.open, false);

            // 2. Ctrl+K opens Spotlight, Escape closes it cleanly
            ev = __dispatchWindowEvent("keydown", { key: "K", ctrlKey: true });
            assert.strictEqual(ev.defaultPrevented, true);
            assert.strictEqual(state.globalSearch.open, true);

            ev = __dispatchWindowEvent("keydown", { key: "Escape" });
            assert.strictEqual(ev.defaultPrevented, true);
            assert.strictEqual(state.globalSearch.open, false);

            // 3. "/" opens Spotlight when not focused inside an input field
            document.activeElement = document.body;
            ev = __dispatchWindowEvent("keydown", { key: "/" });
            assert.strictEqual(ev.defaultPrevented, true);
            assert.strictEqual(state.globalSearch.open, true);
            closeGlobalSearch(false);

            // 4. "/" is IGNORED while typing inside an <input> element
            const foreignInput = new __MockElement("INPUT", "search-input");
            document.activeElement = foreignInput;
            ev = __dispatchWindowEvent("keydown", { key: "/" });
            assert.strictEqual(ev.defaultPrevented, false);
            assert.strictEqual(state.globalSearch.open, false);
            document.activeElement = document.body;

            // 5. ArrowDown / ArrowUp highlight state + Enter executes selected tool and closes Spotlight
            openGlobalSearch("");
            const results = document.getElementById("global-search-results");
            const fireGsKey = (key) => {
              let prevented = false;
              onGlobalSearchKeydown({ key, preventDefault() { prevented = true; } });
              return prevented;
            };

            assert.strictEqual(fireGsKey("ArrowDown"), true);
            assert.strictEqual(state.globalSearch.activeIndex, 0);
            let nodes = results.querySelectorAll("[data-gs-idx]");
            assert.strictEqual(nodes[0].classList.contains("active"), true);

            assert.strictEqual(fireGsKey("ArrowDown"), true);
            assert.strictEqual(state.globalSearch.activeIndex, 1);
            nodes = results.querySelectorAll("[data-gs-idx]");
            assert.strictEqual(nodes[0].classList.contains("active"), false);
            assert.strictEqual(nodes[1].classList.contains("active"), true);

            assert.strictEqual(fireGsKey("ArrowUp"), true);
            assert.strictEqual(state.globalSearch.activeIndex, 0);
            nodes = results.querySelectorAll("[data-gs-idx]");
            assert.strictEqual(nodes[0].classList.contains("active"), true);

            // Move to index 1 (Guided Card Finder Quiz) and press Enter
            assert.strictEqual(fireGsKey("ArrowDown"), true);
            assert.strictEqual(state.globalSearch.activeIndex, 1);
            assert.strictEqual(fireGsKey("Enter"), true);
            assert.strictEqual(state.globalSearch.open, false);
            assert.strictEqual(state.view, "quiz");
            assert.strictEqual(location.hash, "#quiz");

            // 6. Escape inside Spotlight input closes Spotlight and restores focus to #global-search-btn
            openGlobalSearch();
            assert.strictEqual(fireGsKey("Escape"), true);
            assert.strictEqual(state.globalSearch.open, false);
            assert.strictEqual(document.activeElement, document.getElementById("global-search-btn"));
            """
        )

    def test_unmatched_query_shows_fallback_empty_state_with_discover_cta(self) -> None:
        _run_ui_vm_test(
            r"""
            openGlobalSearch();
            const results = document.getElementById("global-search-results");
            const query = "zxqv_nonexistent_card_99999";

            onGlobalSearchInput(query);
            assert.strictEqual(state.globalSearch.actions.length, 0);
            assert.ok(results.innerHTML.includes("gs-empty"), "Expected empty state container");
            assert.ok(results.innerHTML.includes("No exact matches"), "Expected fallback message");
            assert.ok(results.innerHTML.includes("gsViewAllInDiscover("), "Expected Discover CTA button");

            // Pressing Enter on unmatched query hands off to Discover and closes Spotlight
            onGlobalSearchKeydown({ key: "Enter", preventDefault() {} });
            assert.strictEqual(state.globalSearch.open, false);
            assert.strictEqual(state.view, "discover");
            assert.strictEqual(state.filters.q, query);
            """
        )


class TestSuperAppRegressions(unittest.TestCase):
    """Core Super-App regression checks in an isolated Node VM DOM harness."""

    def test_adaptive_light_dark_theme_toggle_persists_to_localstorage(self) -> None:
        _run_ui_vm_test(
            r"""
            const root = document.documentElement;
            const btn = document.getElementById("theme-toggle");
            const meta = document.getElementById("meta-theme-color");

            assert.strictEqual(root.getAttribute("data-theme"), "light");
            assert.strictEqual(meta.getAttribute("content"), "#0071e3");
            assert.strictEqual(localStorage.getItem("india_cards_theme"), null);

            toggleTheme();
            assert.strictEqual(root.getAttribute("data-theme"), "dark");
            assert.strictEqual(localStorage.getItem("india_cards_theme"), "dark");
            assert.strictEqual(meta.getAttribute("content"), "#0b0d12");
            assert.strictEqual(btn.getAttribute("aria-label"), "Switch to light mode");

            toggleTheme();
            assert.strictEqual(root.getAttribute("data-theme"), "light");
            assert.strictEqual(localStorage.getItem("india_cards_theme"), "light");
            assert.strictEqual(meta.getAttribute("content"), "#0071e3");
            assert.strictEqual(btn.getAttribute("aria-label"), "Switch to dark mode");
            """
        )

        # Verify persisted dark theme is restored immediately on boot
        _run_ui_vm_test(
            r"""
            assert.strictEqual(document.documentElement.getAttribute("data-theme"), "dark");
            assert.strictEqual(document.getElementById("meta-theme-color").getAttribute("content"), "#0b0d12");
            """,
            init_opts={"localStorage": {"india_cards_theme": "dark"}},
        )

    def test_my_wallet_swipe_scenario_ranking_and_exclusion_warning_detection(self) -> None:
        _run_ui_vm_test(
            r"""
            // Pick real cards from docs/data/cards.json:
            // 1) A card with explicit "fuel" reward exclusion and no fuel reward rule
            const fuelExcludedCard = state.cards.find(
              (c) =>
                (c.reward_exclusions || []).some((e) => String(e).toLowerCase().includes("fuel")) &&
                !(c.card_category || []).includes("fuel") &&
                !c.fuel_surcharge_waiver_pct
            );
            // 2) A dedicated fuel card (no fuel exclusion)
            const fuelSpecialist = state.cards.find(
              (c) =>
                (c.card_category || []).includes("fuel") &&
                !(c.reward_exclusions || []).some((e) => String(e).toLowerCase().includes("fuel")) &&
                (c.rewards || []).length > 0
            );
            // 3) A verified RuPay / UPI card
            const rupayCard = state.cards.find(
              (c) => (c.upi_enabled || (c.card_network || []).includes("RuPay")) && c.card_id !== fuelSpecialist?.card_id
            );

            assert.ok(fuelExcludedCard, "Expected a real card with fuel exclusion in cards.json");
            assert.ok(fuelSpecialist, "Expected a real fuel specialist card in cards.json");
            assert.ok(rupayCard, "Expected a real RuPay/UPI card in cards.json");

            navigate("wallet");
            toggleWalletCard(fuelExcludedCard.card_id);
            toggleWalletCard(fuelSpecialist.card_id);
            toggleWalletCard(rupayCard.card_id);

            const savedWallet = JSON.parse(localStorage.getItem("india_cards_my_wallet") || "[]");
            assert.deepStrictEqual(savedWallet, [fuelExcludedCard.card_id, fuelSpecialist.card_id, rupayCard.card_id]);

            // Fuel swipe scenario: specialist wins, excluded card triggers explicit exclusion warning
            setWalletScenario("fuel");
            const owned = [fuelExcludedCard, fuelSpecialist, rupayCard];
            const fuelEval = evaluateWalletForSwipe(owned, "fuel");
            assert.ok(fuelEval.winner, "Expected a fuel swipe winner");
            assert.notStrictEqual(
              fuelEval.winner.card.card_id,
              fuelExcludedCard.card_id,
              "Fuel-excluded card must not beat fuel specialist"
            );
            assert.strictEqual(fuelEval.winner.card.card_id, fuelSpecialist.card_id);
            assert.ok(
              fuelEval.warnings.some((w) => w.card.card_id === fuelExcludedCard.card_id && /fuel/i.test(w.reason)),
              "Expected explicit fuel reward exclusion warning"
            );
            const walletHtml = document.getElementById("app").innerHTML;
            assert.ok(walletHtml.includes(esc(fuelSpecialist.card_name)));
            assert.ok(walletHtml.includes("reward exclusions"));

            // UPI swipe scenario: RuPay/UPI card wins and non-UPI card produces incompatibility warning
            const nonUpiCard = owned.find((c) => !c.upi_enabled && !(c.card_network || []).includes("RuPay"));
            if (nonUpiCard) {
              const upiEval = evaluateWalletForSwipe(owned, "upi");
              assert.ok(upiEval.winner && (upiEval.winner.card.upi_enabled || (upiEval.winner.card.card_network || []).includes("RuPay")));
              assert.ok(
                upiEval.warnings.some((w) => w.card.card_id === nonUpiCard.card_id && /UPI/i.test(w.reason)),
                "Expected UPI incompatibility warning for non-RuPay card"
              );
            }
            """
        )

    def test_four_step_guided_card_finder_quiz_produces_top_3_verified_cards(self) -> None:
        _run_ui_vm_test(
            r"""
            navigate("quiz");
            assert.strictEqual(state.quiz.step, 1);
            assert.strictEqual(state.quiz.done, false);

            // Step 1 -> Step 2 -> Step 3 -> Step 4 -> Done
            selectQuizOption("goal", "travel", true);
            assert.strictEqual(state.quiz.step, 2);
            assert.strictEqual(state.quiz.done, false);

            selectQuizOption("spend", "high", true);
            assert.strictEqual(state.quiz.step, 3);
            assert.strictEqual(state.quiz.done, false);

            selectQuizOption("income", "175000", true);
            assert.strictEqual(state.quiz.step, 4);
            assert.strictEqual(state.quiz.done, false);

            selectQuizOption("maxFee", "5000", true);
            assert.strictEqual(state.quiz.done, true);

            const matches = state.quiz.lastMatches;
            assert.strictEqual(matches.length, 3, "Expected Top 3 verified quiz card matches");
            const uniqueIds = new Set(matches.map((m) => m.card.card_id));
            assert.strictEqual(uniqueIds.size, 3, "Top 3 quiz matches must be distinct cards");
            for (const m of matches) {
              assert.ok(state.cards.some((c) => c.card_id === m.card.card_id), "Match must be a real catalog card");
              assert.ok(Array.isArray(m.reasons) && m.reasons.length > 0, "Each match must include fit reasons");
            }

            const appHtml = document.getElementById("app").innerHTML;
            assert.ok(appHtml.includes("#1 Best Match"));
            assert.ok(appHtml.includes("#2 Runner-Up"));
            assert.ok(appHtml.includes("#3 Strong Alternative"));
            assert.ok(appHtml.includes(esc(matches[0].card.card_name)));

            // Evidence-first check on strict ₹0 LTF quiz path
            retakeQuiz();
            selectQuizOption("goal", "ltf", true);
            selectQuizOption("spend", "mid", true);
            selectQuizOption("income", "65000", true);
            selectQuizOption("maxFee", "0", true);
            assert.strictEqual(state.quiz.lastMatches.length, 3);
            for (const m of state.quiz.lastMatches) {
              const c = m.card;
              const verifiedZero = c.annual_fee === 0 || (c.joining_fee === 0 && c.annual_fee == null);
              assert.strictEqual(verifiedZero, true, "LTF quiz must never guess null fee as ₹0: " + c.card_name);
            }
            """
        )

    def test_shareable_compare_deeplink_parses_valid_ids_into_compare_slots(self) -> None:
        _run_ui_vm_test(
            r"""
            const cardA = state.cards.find((c) => /infinia/i.test(c.card_name)) || state.cards[0];
            const cardB = state.cards.find((c) => /cashback sbi/i.test(c.card_name)) || state.cards[1];
            assert.ok(cardA && cardB && cardA.card_id !== cardB.card_id);

            location.hash =
              "#compare?ids=" +
              [
                encodeURIComponent(cardA.card_id),
                "invalid-nonexistent-card-id",
                encodeURIComponent(cardB.card_id),
                encodeURIComponent(cardA.card_id),
              ].join(",");

            __dispatchWindowEvent("hashchange");

            assert.strictEqual(state.view, "compare");
            assert.deepStrictEqual(state.compareIds, [cardA.card_id, cardB.card_id]);

            const appHtml = document.getElementById("app").innerHTML;
            assert.ok(appHtml.includes(esc(cardA.card_name)), "Compare table must render first deep-linked card");
            assert.ok(appHtml.includes(esc(cardB.card_name)), "Compare table must render second deep-linked card");
            assert.strictEqual(
              document.getElementById("compare-dock").classList.contains("visible"),
              false,
              "Compare dock should hide while already in compare view"
            );
            """
        )


if __name__ == "__main__":
    unittest.main()
