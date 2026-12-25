#!/usr/bin/env python3
"""
Offline unit tests for the zero-LLM extraction pipeline.

Run from the repo root:  python -m unittest discover tests -v
No network access required — extraction tiers are tested against inline
fixtures.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from coffee_parsing import (  # noqa: E402
    compute_price_per_100g,
    extract_shopify_coffees,
    is_coffee_product,
    parse_price,
    parse_weight,
)
from local_extractor import (  # noqa: E402
    _tier_jsonld,
    _tier_line_scan,
    build_summary,
)


class TestParsePrice(unittest.TestCase):
    def test_cases(self):
        cases = [
            ("$18.50", "$18.50"),
            ("S$ 18.50 SGD", "$18.50"),
            ("18", "$18"),
            ("$1,234.00", "$1,234.00"),
            ("no price here", None),
            ("", None),
            (None, None),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(parse_price(text), expected)


class TestParseWeight(unittest.TestCase):
    def test_cases(self):
        cases = [
            ("250g", "250g"),
            ("250 g", "250g"),
            ("1kg bag", "1kg"),
            ("12 oz", "12oz"),
            ("1 lb", "1lb"),
            ("200G", "200g"),
            ("no weight", None),
            ("", None),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(parse_weight(text), expected)


class TestPricePer100g(unittest.TestCase):
    def test_grams(self):
        self.assertEqual(compute_price_per_100g("$28", "200g"), "$14.00")

    def test_kg_conversion(self):
        self.assertEqual(compute_price_per_100g("$50", "1kg"), "$5.00")

    def test_oz_conversion(self):
        # 12 oz = 340.194g -> 18 / 340.194 * 100 = 5.29
        self.assertEqual(compute_price_per_100g("$18", "12oz"), "$5.29")

    def test_comma_price(self):
        self.assertEqual(compute_price_per_100g("$1,000", "1kg"), "$100.00")

    def test_missing_inputs(self):
        self.assertIsNone(compute_price_per_100g(None, "200g"))
        self.assertIsNone(compute_price_per_100g("$28", None))
        self.assertIsNone(compute_price_per_100g("$28", "0g"))


class TestShopifyExtraction(unittest.TestCase):
    PRODUCT = {
        "title": "Ethiopia Yirgacheffe",
        "product_type": "Coffee",
        "tags": ["single origin"],
        "body_html": "<p>Tasting notes: Blueberry, Jasmine, Lemon. Washed process, light roast.</p>",
        "variants": [
            {"title": "200g", "price": "24.00", "grams": 200},
            {"title": "1kg", "price": "90.00", "grams": 1000},
            {"title": "200g / Espresso Grind", "price": "24.00", "grams": 200},  # dupe
        ],
    }

    def test_per_variant_expansion_and_dedupe(self):
        records = extract_shopify_coffees([self.PRODUCT], per_variant=True)
        self.assertEqual(len(records), 2)  # grind dupe removed
        weights = {r["weight"] for r in records}
        self.assertEqual(weights, {"200g", "1kg"})
        r200 = next(r for r in records if r["weight"] == "200g")
        self.assertEqual(r200["price"], "$24.00")
        self.assertEqual(r200["price_per_100g"], "$12.00")
        self.assertEqual(r200["origin"], "Ethiopia")
        self.assertEqual(r200["process"], "Washed")
        self.assertEqual(r200["roast_level"], "Light")
        self.assertIn("Blueberry", r200["tasting_notes"])

    def test_legacy_first_variant_only(self):
        records = extract_shopify_coffees([self.PRODUCT], per_variant=False)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["weight"], "200g")

    def test_non_coffee_skipped(self):
        grinder = {"title": "Hand Grinder", "product_type": "equipment",
                   "tags": [], "body_html": "A steel burr grinder",
                   "variants": [{"title": "Default", "price": "80.00", "grams": 500}]}
        self.assertEqual(extract_shopify_coffees([grinder]), [])


class TestIsCoffeeProduct(unittest.TestCase):
    KEEP = [
        ("Ethiopia Yirgacheffe", {"product_type": "Coffee"}),
        ("Kenya AA Nyeri", {}),                       # origin only
        ("House Blend", {}),                          # weak keyword
        ("Classic Espresso Blend", {}),               # 'class' must not fire
        ("Decaf Blend", {}),
        ("Colombia - Milk Chocolate, Caramel", {}),   # soft word rescued by origin
        ("Mocha Java", {}),                           # soft 'mocha' rescued by Java
        ("Brazil Ipanema White Wine Gold", {}),       # 'wine' = fermentation, kept
        ("Ethiopia Guji", {"tags": "grinder recommended"}),  # strong beats noisy tag
        ("Guji Natural Whole Bean", {}),
    ]
    DROP = [
        ("Hand Grinder", {"product_type": "equipment"}),
        ("Roasting Masterclass", {}),
        ("Public Cupping Series", {}),
        ("Equilibrium Drip Bag", {}),
        ("Aladdin Espresso Capsules", {"product_type": "Coffee"}),
        ("Supernova Pods - Ethiopia", {}),
        ("Dark Matter Soluble", {"product_type": "Coffee"}),
        ("Cold Brew Black - Various", {"product_type": "Coffee"}),
        ("Hot Chocolate", {}),
        ("Green Tea Lychee", {}),
        ("Oatside Oat Milk - Barista Blend", {"product_type": "Coffee"}),
        ("MILKLAB Oat 1L", {"product_type": "Coffee"}),   # liquid volume
        ("CAFEC Abaca Filter Paper", {}),
        ("Ceado Hoop", {"tags": "Accessories"}),          # category-tag reject
        ("Timemore Chestnut X", {}),                       # gear brand
        ("Long Black", {}),                                # cafe drink
        ("Freeze Dried Instant Coffee", {}),
        ("FILTER COFFEE SUBSCRIPTION", {}),
        ("CMCR x Cruddy CSNC Housewarming Shirts", {}),
    ]

    def test_keep(self):
        for title, kw in self.KEEP:
            with self.subTest(title=title):
                self.assertTrue(is_coffee_product(title, **kw), title)

    def test_drop(self):
        for title, kw in self.DROP:
            with self.subTest(title=title):
                self.assertFalse(is_coffee_product(title, **kw), title)

    def test_keep_formats_readmits_drip_and_capsules(self):
        # Non-bean formats return with keep_formats when a coffee signal exists.
        self.assertFalse(is_coffee_product("Ethiopia Specialty Coffee Drip Bag"))
        self.assertTrue(is_coffee_product("Ethiopia Specialty Coffee Drip Bag",
                                          strict_beans=False))
        self.assertTrue(is_coffee_product("Lumos Capsule", "single origin coffee",
                                          strict_beans=False))
        # RTD / equipment stay out even with keep_formats.
        self.assertFalse(is_coffee_product("Bottled Brews", "cold brew coffee",
                                           strict_beans=False))


class TestJsonLdTier(unittest.TestCase):
    HTML = """
    <html><head>
    <script type="application/ld+json">
    {"@context": "https://schema.org", "@graph": [
      {"@type": "Product", "name": "Colombia El Paraiso 250g",
       "description": "Washed coffee. Notes: Caramel, Orange, Cocoa",
       "offers": {"@type": "Offer", "price": "22.00", "priceCurrency": "SGD"}}
    ]}
    </script>
    <script type="application/ld+json">not valid json {{{</script>
    </head><body></body></html>
    """

    def test_extracts_product(self):
        records = _tier_jsonld([self.HTML])
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["name"], "Colombia El Paraiso 250g")
        self.assertEqual(rec["price"], "$22.00")
        self.assertEqual(rec["weight"], "250g")
        self.assertEqual(rec["origin"], "Colombia")
        self.assertEqual(rec["price_per_100g"], "$8.80")


class TestLineScanTier(unittest.TestCase):
    HTML = """
    <html><body>
    <div>Kenya AA Nyeri coffee beans 250g $26.00</div>
    <div>Ceramic Mug $15.00</div>
    </body></html>
    """

    def test_requires_coffee_keyword(self):
        records = _tier_line_scan([self.HTML])
        names = [r["name"] for r in records]
        self.assertTrue(any("Kenya" in n for n in names))
        self.assertFalse(any("Mug" in n for n in names))


class TestBuildSummary(unittest.TestCase):
    def test_empty(self):
        self.assertIsNone(build_summary([]))

    def test_composed(self):
        coffees = [
            {"name": "A", "origin": "Ethiopia", "process": "Washed",
             "roast_level": "Light", "price_per_100g": "$12.00", "currency": "SGD"},
            {"name": "B", "origin": "Ethiopia", "process": "Washed",
             "roast_level": "Medium", "price_per_100g": "$8.50", "currency": "SGD"},
        ]
        s = build_summary(coffees)
        self.assertIn("2 coffees", s)
        self.assertIn("S$8.50–S$12.00 per 100g", s)
        self.assertIn("Ethiopia", s)
        self.assertIn("mostly Washed", s)


if __name__ == "__main__":
    unittest.main()
