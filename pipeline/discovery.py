"""Auto-discover official Indian credit card product URLs from issuer sitemaps and listing pages."""
import argparse
import gzip
import json
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from pipeline.catalog import ROOT, identity
from pipeline.evidence import AGENT

ACRONYMS = {
    "au", "bob", "ca", "cs", "dbs", "emi", "hdfc", "hpcl", "hsbc", "icici",
    "idbi", "idfc", "iocl", "irctc", "lg", "nri", "pnb", "pvr", "rbl", "rupay",
    "sbi", "sib", "upi", "vip", "xl",
}
GENERIC_LABELS = {
    "know more", "learn more", "read more", "view more", "explore", "explore now",
    "view details", "more details", "apply now", "apply online", "apply", "details",
    "click here", "see details", "credit card", "credit cards",
}
GLOBAL_NON_CARD_PATTERNS = (
    r"/(?:instant-loan|loan-on-credit-card|xpress-emi|smart-emi|dial-an-emi|contactless-payment)(?:/|$|-|\.)",
    r"/(?:credit-card-for-[a-z-]+|airport-lounge-access|add-on-credit-card|add-on-card|address-change|balance-transfer)(?:/|$|-|\.)",
    r"/(?:card-protection|credit-limit|pin-generation|rewards-redemption|premium-and-super-premium)(?:/|$|-|\.)",
    r"/(?:co-branded-credit-cards|credit-card-services|credit-card-offers|credit-cards-overview|credit-card-emi)(?:/|$|-|\.)",
    r"/(?:dining-credit-card|travel-credit-card|fuel-credit-cards?|shopping-credit-card|cashback-credit-cards|lifestyle-credit-cards)(?:/|$|\.)",
    r"/(?:membership-kit|benefits-and-features|emi-calculator|activate-credit-card|benefits|lounge-access-cards|forex-cards)(?:/|$|\.)",
    r"/(?:rupay-credit-cards|manage-your-card|application-status|block-credit-card|cancellation|credit-score|cibil-score-for-credit-card)(?:/|$|\.)",
    r"/(?:claim-credit-card-reward-points|compare-credit-cards|credit-card-referral-program|credit-card-against-fd|credit-card-against-fixed-deposit)(?:/|$|\.)",
    r"/(?:upcoming-changes-features-and-charges|scan-to-pay|payment-passkey|network-guide|category|faqs|tnc)(?:/|$|\.)",
    r"(?:-faqs|-tnc|-test)(?:/|$|\.)",
)


def canonicalize_url(url):
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname:
        return None
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, "", ""))


def domain_matches(hostname, allowed_domains):
    host = (hostname or "").lower().removeprefix("www.")
    return any(host == d.lower() or host.endswith("." + d.lower()) for d in allowed_domains)


def slug_to_card_name(url, issuer=""):
    path = urlsplit(url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1]
    slug = re.sub(r"\.(?:html|page|aspx|php)$", "", slug, flags=re.I)
    if re.fullmatch(r"\d+", slug) and "/" in path:
        slug = path.rsplit("/", 2)[-2]
    words = [w for w in re.split(r"[-_]+", slug) if w]
    formatted = []
    for word in words:
        low = word.lower()
        if low in ACRONYMS:
            formatted.append(low.upper())
        elif low == "rupay":
            formatted.append("RuPay")
        elif low == "inox":
            formatted.append("INOX")
        elif low == "indigo":
            formatted.append("IndiGo")
        elif low == "eazydiner":
            formatted.append("EazyDiner")
        elif low == "makemytrip":
            formatted.append("MakeMyTrip")
        elif low == "myzone":
            formatted.append("My Zone")
        else:
            formatted.append(word.capitalize())
    name = " ".join(formatted).strip()
    if name and "card" not in name.lower():
        name += " Credit Card"
    return name or f"{issuer} Credit Card"


def clean_anchor_name(label, url, issuer=""):
    text = " ".join((label or "").replace("\u200b", " ").split()).strip(" -|•·>")
    if not text or len(text) < 4 or len(text) > 90:
        return slug_to_card_name(url, issuer)
    if text.lower() in GENERIC_LABELS:
        return slug_to_card_name(url, issuer)
    if re.search(r"^(?:apply|know more|learn more|view|explore|check)\b", text, re.I):
        return slug_to_card_name(url, issuer)
    # Strip trailing marketing taglines after "Credit Card" or price/benefit badges (₹, 10X, Zero Forex)
    m_cc = re.match(r"^(.+?\bcredit\s+card)\b\s+.{6,}$", text, re.I)
    if m_cc and len(m_cc.group(1)) >= 8:
        text = m_cc.group(1).strip()
    elif re.search(r"(?:₹|10X\s+Rewards|Zero\s+Forex|Lifetime\s+free|FD-Backed|EMI\s+OfferMax)", text, re.I):
        return slug_to_card_name(url, issuer)
    return text


def matches_issuer_patterns(url, issuer_cfg):
    canon = canonicalize_url(url)
    if not canon:
        return False
    host = urlsplit(canon).hostname
    if not domain_matches(host, issuer_cfg["domains"]):
        return False
    includes = issuer_cfg.get("include_patterns") or []
    excludes = issuer_cfg.get("exclude_patterns") or []
    if includes and not any(re.search(pat, canon, re.I) for pat in includes):
        return False
    if any(re.search(pat, canon, re.I) for pat in excludes):
        return False
    if any(re.search(pat, canon, re.I) for pat in GLOBAL_NON_CARD_PATTERNS):
        return False
    return True


def parse_sitemap_xml(content):
    """Return (child_sitemaps, page_urls) from a sitemap XML or sitemapindex document."""
    if content.startswith(b"\x1f\x8b"):
        content = gzip.decompress(content)
    root = ET.fromstring(content)
    tag = root.tag.rsplit("}", 1)[-1].lower()
    child_sitemaps, urls = [], []
    if tag == "sitemapindex":
        for elem in root:
            if elem.tag.rsplit("}", 1)[-1].lower() == "sitemap":
                for sub in elem:
                    if sub.tag.rsplit("}", 1)[-1].lower() == "loc" and sub.text:
                        child_sitemaps.append(sub.text.strip())
    elif tag == "urlset":
        for elem in root:
            if elem.tag.rsplit("}", 1)[-1].lower() == "url":
                for sub in elem:
                    if sub.tag.rsplit("}", 1)[-1].lower() == "loc" and sub.text:
                        urls.append(sub.text.strip())
    return child_sitemaps, urls


def extract_listing_links(html_bytes, base_url, issuer_cfg):
    soup = BeautifulSoup(html_bytes, "html.parser")
    found = {}
    for anchor in soup.select("a[href]"):
        href = anchor.get("href", "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        resolved = canonicalize_url(urljoin(base_url, href))
        if not resolved or not matches_issuer_patterns(resolved, issuer_cfg):
            continue
        label = " ".join(anchor.stripped_strings) or anchor.get("aria-label", "") or anchor.get("title", "")
        name = clean_anchor_name(label, resolved, issuer_cfg["issuer"])
        if resolved not in found or found[resolved] == slug_to_card_name(resolved, issuer_cfg["issuer"]):
            found[resolved] = name
    return found


class Discoverer:
    def __init__(self, session=None, max_child_sitemaps=12):
        if session is None:
            session = Session()
            session.headers.update({"User-Agent": AGENT})
            retry = Retry(total=1, backoff_factor=0.3, status_forcelist=(429, 500, 502, 503, 504))
            session.mount("https://", HTTPAdapter(max_retries=retry))
        self.session = session
        self.max_child_sitemaps = max_child_sitemaps
        self.robots = {}
        self.robot_sitemaps = {}

    def _load_robots(self, url):
        parts = urlsplit(url)
        root = f"https://{parts.netloc}"
        if root not in self.robots:
            rp = RobotFileParser()
            sitemaps = []
            try:
                resp = self.session.get(root + "/robots.txt", timeout=(4, 6), allow_redirects=False)
                if resp.status_code == 200:
                    lines = resp.text.splitlines()
                    rp.parse(lines)
                    for line in lines:
                        if line.lower().startswith("sitemap:"):
                            sm = line.split(":", 1)[1].strip()
                            if sm.startswith("https://"):
                                sitemaps.append(sm)
                else:
                    rp.parse([])
            except Exception:
                rp.parse([])
            self.robots[root] = rp
            self.robot_sitemaps[root] = sitemaps
        return self.robots[root], self.robot_sitemaps[root]

    def can_fetch(self, url):
        rp, _ = self._load_robots(url)
        return rp.can_fetch(AGENT, url)

    def _get(self, url):
        if not self.can_fetch(url):
            return None
        resp = self.session.get(url, timeout=(4, 8), allow_redirects=True)
        if resp.status_code != 200:
            return None
        return resp.content

    def discover_issuer(self, issuer_cfg):
        discovered = {}
        errors = []
        issuer = issuer_cfg["issuer"]

        sitemap_queue = list(issuer_cfg.get("sitemaps") or [])
        for listing in issuer_cfg.get("listing_urls") or []:
            _, extra_sitemaps = self._load_robots(listing)
            for sm in extra_sitemaps:
                if sm not in sitemap_queue and domain_matches(urlsplit(sm).hostname, issuer_cfg["domains"]):
                    sitemap_queue.append(sm)

        visited_sitemaps = set()
        child_count = 0
        while sitemap_queue:
            sm_url = sitemap_queue.pop(0)
            if sm_url in visited_sitemaps:
                continue
            visited_sitemaps.add(sm_url)
            try:
                body = self._get(sm_url)
                if not body:
                    continue
                children, urls = parse_sitemap_xml(body)
                for child in children:
                    if child not in visited_sitemaps and child_count < self.max_child_sitemaps:
                        if re.search(r"(?:card|product|personal|en|main|page)", child, re.I) or len(children) <= 5:
                            sitemap_queue.append(child)
                            child_count += 1
                for loc in urls:
                    canon = canonicalize_url(loc)
                    if canon and matches_issuer_patterns(canon, issuer_cfg):
                        discovered.setdefault(canon, slug_to_card_name(canon, issuer))
            except Exception as exc:
                errors.append(f"sitemap {sm_url}: {exc}")

        for listing_url in issuer_cfg.get("listing_urls") or []:
            try:
                body = self._get(listing_url)
                if not body:
                    continue
                for url, name in extract_listing_links(body, listing_url, issuer_cfg).items():
                    if url not in discovered or discovered[url] == slug_to_card_name(url, issuer):
                        discovered[url] = name
            except Exception as exc:
                errors.append(f"listing {listing_url}: {exc}")

        entries = []
        for url, name in sorted(discovered.items()):
            item = {"issuer": issuer, "card_name": name, "source_url": url}
            if issuer_cfg.get("default_fee_schedule"):
                item["fee_schedule"] = issuer_cfg["default_fee_schedule"]
            entries.append(item)
        return entries, errors


def merge_products(existing, discovered):
    """Merge discovered URLs into existing manifest while preserving curated metadata."""
    by_url = {}
    by_key = {}
    merged = []
    for item in existing:
        copy = dict(item)
        canon = canonicalize_url(copy["source_url"]) or copy["source_url"]
        key = identity(copy["issuer"] + "/" + copy["card_name"])
        by_url[canon] = copy
        by_key[key] = copy
        merged.append(copy)

    added = 0
    for item in discovered:
        canon = canonicalize_url(item["source_url"]) or item["source_url"]
        if canon in by_url:
            continue
        name = item["card_name"]
        key = identity(item["issuer"] + "/" + name)
        if key in by_key:
            continue
        new_entry = dict(item)
        new_entry["source_url"] = canon
        by_url[canon] = new_entry
        by_key[key] = new_entry
        merged.append(new_entry)
        added += 1

    merged.sort(key=lambda row: (row["issuer"].casefold(), row["card_name"].casefold()))
    return merged, added


def cli(argv=None):
    parser = argparse.ArgumentParser(description="Auto-discover official Indian credit card URLs")
    parser.add_argument("--issuers-config", type=Path, default=ROOT / "config/issuers.json")
    parser.add_argument("--products", type=Path, default=ROOT / "config/products.json")
    parser.add_argument("--issuer", action="append", help="Limit discovery to specific issuer name(s)")
    parser.add_argument("--dry-run", action="store_true", help="Report discovered cards without writing products.json")
    parser.add_argument("--report", type=Path, default=Path("artifacts/discovery-report.json"))
    args = parser.parse_args(argv)

    issuers = json.loads(args.issuers_config.read_text(encoding="utf-8"))
    if args.issuer:
        wanted = {name.casefold() for name in args.issuer}
        issuers = [cfg for cfg in issuers if cfg["issuer"].casefold() in wanted]

    existing = json.loads(args.products.read_text(encoding="utf-8")) if args.products.exists() else []
    discoverer = Discoverer()
    all_discovered = []
    per_issuer = {}
    for cfg in issuers:
        entries, errors = discoverer.discover_issuer(cfg)
        all_discovered.extend(entries)
        per_issuer[cfg["issuer"]] = {"discovered": len(entries), "errors": errors}
        print(f"{cfg['issuer']}: discovered {len(entries)} URLs ({len(errors)} errors)", flush=True)

    merged, added = merge_products(existing, all_discovered)
    report = {
        "existing_count": len(existing),
        "discovered_count": len(all_discovered),
        "added_count": added,
        "total_count": len(merged),
        "issuers": per_issuer,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if not args.dry_run:
        args.products.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Total catalog: {len(merged)} cards (+{added} newly discovered across {len(per_issuer)} issuers)")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
