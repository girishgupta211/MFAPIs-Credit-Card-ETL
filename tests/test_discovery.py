import unittest

from pipeline.discovery import (
    Discoverer,
    clean_anchor_name,
    extract_listing_links,
    matches_issuer_patterns,
    merge_products,
    parse_sitemap_xml,
    slug_to_card_name,
)


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.content = body if isinstance(body, bytes) else body.encode("utf-8")
        self.text = self.content.decode("utf-8", errors="replace")


class FakeSession:
    def __init__(self, routes):
        self.routes = routes

    def get(self, url, **kwargs):
        if url in self.routes:
            return self.routes[url]
        return FakeResponse(404, b"")


class DiscoveryTests(unittest.TestCase):
    def test_sitemap_and_index_parsing(self):
        index_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <sitemap><loc>https://www.hdfc.bank.in/cards-sitemap.xml</loc></sitemap>
        </sitemapindex>"""
        children, urls = parse_sitemap_xml(index_xml)
        self.assertEqual(children, ["https://www.hdfc.bank.in/cards-sitemap.xml"])
        self.assertEqual(urls, [])

        urlset_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://www.hdfc.bank.in/credit-cards/regalia-gold-credit-card</loc></url>
          <url><loc>https://www.hdfc.bank.in/credit-cards/apply-online</loc></url>
        </urlset>"""
        children, urls = parse_sitemap_xml(urlset_xml)
        self.assertEqual(children, [])
        self.assertEqual(len(urls), 2)

    def test_pattern_filtering_and_name_normalization(self):
        cfg = {
            "issuer": "HDFC Bank",
            "domains": ["hdfc.bank.in"],
            "include_patterns": [r"^https://(?:www\.)?hdfc\.bank\.in/credit-cards/[a-z0-9-]+/?$"],
            "exclude_patterns": [r"/(?:apply|faq|offers)(?:/|$|-)"],
        }
        self.assertTrue(matches_issuer_patterns("https://www.hdfc.bank.in/credit-cards/regalia-gold", cfg))
        self.assertFalse(matches_issuer_patterns("https://www.hdfc.bank.in/credit-cards/apply-online", cfg))
        self.assertFalse(matches_issuer_patterns("https://evil.example.com/credit-cards/regalia-gold", cfg))
        self.assertEqual(
            slug_to_card_name("https://www.hdfc.bank.in/credit-cards/hdfc-regalia-gold", "HDFC Bank"),
            "HDFC Regalia Gold Credit Card",
        )
        self.assertEqual(
            clean_anchor_name("Know More", "https://www.hdfc.bank.in/credit-cards/infinia-metal", "HDFC Bank"),
            "Infinia Metal Credit Card",
        )

    def test_discoverer_respects_robots_and_merges_preserving_curated_metadata(self):
        cfg = {
            "issuer": "HDFC Bank",
            "domains": ["hdfc.bank.in"],
            "sitemaps": ["https://www.hdfc.bank.in/sitemap.xml"],
            "listing_urls": ["https://www.hdfc.bank.in/credit-cards"],
            "include_patterns": [r"^https://(?:www\.)?hdfc\.bank\.in/credit-cards/[a-z0-9-]+/?$"],
            "exclude_patterns": [r"/(?:apply|blocked)(?:/|$|-)"],
        }
        sitemap = b"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://www.hdfc.bank.in/credit-cards/infinia-metal-card</loc></url>
          <url><loc>https://www.hdfc.bank.in/credit-cards/regalia-gold-card</loc></url>
        </urlset>"""
        listing = b"""<html><body>
          <a href="/credit-cards/regalia-gold-card">Regalia Gold Credit Card</a>
          <a href="/credit-cards/millennia-credit-card">Millennia Credit Card</a>
        </body></html>"""
        session = FakeSession(
            {
                "https://www.hdfc.bank.in/robots.txt": FakeResponse(200, "User-agent: *\nAllow: /\n"),
                "https://www.hdfc.bank.in/sitemap.xml": FakeResponse(200, sitemap),
                "https://www.hdfc.bank.in/credit-cards": FakeResponse(200, listing),
            }
        )
        entries, errors = Discoverer(session=session).discover_issuer(cfg)
        self.assertEqual(errors, [])
        self.assertEqual(len(entries), 3)

        existing = [
            {
                "issuer": "HDFC Bank",
                "card_name": "Regalia Gold Curated",
                "source_url": "https://www.hdfc.bank.in/credit-cards/regalia-gold-card",
                "terms_url": "https://www.hdfc.bank.in/docs/regalia.pdf",
            }
        ]
        merged, added = merge_products(existing, entries)
        self.assertEqual(added, 2)
        self.assertEqual(len(merged), 3)
        regalia = next(x for x in merged if "regalia-gold-card" in x["source_url"])
        self.assertEqual(regalia["card_name"], "Regalia Gold Curated")
        self.assertEqual(regalia["terms_url"], "https://www.hdfc.bank.in/docs/regalia.pdf")

    def test_extract_listing_links_ignores_non_https_and_anchors(self):
        cfg = {
            "issuer": "Axis Bank",
            "domains": ["axis.bank.in"],
            "include_patterns": [r"^https://(?:www\.)?axis\.bank\.in/cards/credit-card/[a-z0-9-]+/?$"],
            "exclude_patterns": [],
        }
        html = b"""<a href="#top">Top</a><a href="/cards/credit-card/atlas-credit-card">Axis Bank Atlas Credit Card</a>"""
        links = extract_listing_links(html, "https://www.axis.bank.in/cards/credit-card", cfg)
        self.assertEqual(
            links,
            {"https://www.axis.bank.in/cards/credit-card/atlas-credit-card": "Axis Bank Atlas Credit Card"},
        )
