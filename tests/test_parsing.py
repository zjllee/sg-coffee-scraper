#!/usr/bin/env python3
"""
Offline unit tests for the zero-LLM extraction pipeline.

Run from the repo root:  python -m unittest discover tests -v
No network access required — extraction tiers are tested against inline
fixtures.
"""

import sys
import json
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from coffee_parsing import (  # noqa: E402
    compute_price_per_100g,
    extract_shopify_coffees,
    is_coffee_product,
    parse_price,
    parse_weight,
    shopify_products_endpoint,
)
from local_extractor import (  # noqa: E402
    _tier_jsonld,
    _tier_line_scan,
    _tier_squarespace,
    _tier_woocommerce,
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
            ("Available only in 200 grams", "200g"),
            ("Available in 150grams", "150g"),
            ("200 gram", "200g"),
            ("200 grammes", "200g"),
            ("200 gramme", "200g"),
            ("250 gm", "250g"),
            ("250 gr.", "250g"),
            ("1kg bag", "1kg"),
            ("0.5 kilograms", "0.5kg"),
            ("1 kilogramme", "1kg"),
            ("12 oz", "12oz"),
            ("12 ounces", "12oz"),
            ("1 lb", "1lb"),
            ("1 pound", "1lb"),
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

    def test_written_unit_conversion(self):
        self.assertEqual(compute_price_per_100g("$28", "200 grams"), "$14.00")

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

    def test_products_endpoint_preserves_collection_scope(self):
        self.assertEqual(
            shopify_products_endpoint(
                "https://example.com/collections/coffees-specialty?sort_by=best-selling"
            ),
            "https://example.com/collections/coffees-specialty/products.json",
        )
        self.assertEqual(
            shopify_products_endpoint("https://example.com/shop"),
            "https://example.com/products.json",
        )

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

    def test_non_bean_variant_skipped_inside_bean_product(self):
        product = {
            "title": "Vanta",
            "product_type": "Coffee",
            "body_html": "<p>Roasted coffee beans.</p>",
            "variants": [
                {"title": "250g", "price": "22.00", "grams": 250},
                {"title": "Drip Bag", "price": "3.60", "grams": 12},
            ],
        }
        records = extract_shopify_coffees([product])
        self.assertEqual([(r["weight"], r["price"]) for r in records],
                         [("250g", "$22.00")])

    def test_non_retail_pricing_variants_are_skipped(self):
        product = {
            "title": "Daily Driver Blend",
            "product_type": "Coffee",
            "body_html": "Roasted coffee beans.",
            "variants": [
                {"title": "250g / Whole Beans", "price": "20.50"},
                {"title": "1kg / Whole Beans", "price": "61.50"},
                {"title": "250g (Corporate) / Whole Beans (Corporate)", "price": "17.00"},
                {"title": "250g (Wholesale) / Whole Beans (Wholesale)", "price": "12.44"},
                {"title": "1kg (Kkreate) / Whole Beans (Kkreate)", "price": "40.00"},
            ],
        }

        records = extract_shopify_coffees([product])

        self.assertEqual(
            [(row["weight"], row["price"]) for row in records],
            [("250g", "$20.50"), ("1kg", "$61.50")],
        )

    def test_weight_option_infers_units_and_totals_multipacks(self):
        product = {
            "title": "Luis Anibal Maragesha Natural",
            "product_type": "Coffee",
            "tags": ["coffee"],
            "body_html": "<p>Available from 150g. Colombia natural coffee.</p>",
            "options": [{
                "name": "Weight",
                "position": 1,
                "values": ["150g", "150g x 2 kinds of maragesha", "300", "600"],
            }],
            "variants": [
                {"title": "150g", "option1": "150g", "price": "29.00"},
                {"title": "150g x 2 kinds of maragesha",
                 "option1": "150g x 2 kinds of maragesha", "price": "69.00"},
                {"title": "300", "option1": "300", "price": "52.00"},
                {"title": "600", "option1": "600", "price": "85.00"},
            ],
        }

        records = extract_shopify_coffees([product])

        self.assertEqual(
            [(row["weight"], row["price"], row["price_per_100g"])
             for row in records],
            [
                ("150g", "$29.00", "$19.33"),
                ("300g", "$69.00", "$23.00"),
                ("300g", "$52.00", "$17.33"),
                ("600g", "$85.00", "$14.17"),
            ],
        )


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
        ("My Liberica, Liberica, Honey, Malaysia", {"product_type": "Filter Coffee"}),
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
        ("Espazzola Grouphead Cleaner v2.0", {}),
        ("Delter Coffee Press", {}),
        ("Uganda Single Origin Specialty Coffee Drip Bag", {}),
        ("Yuzu Clarified Coffee", {"product_type": "Drinks"}),
        ("First Light #E (In-store)", {"product_type": "Espresso Coffee"}),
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


class TestWooCommerceVariations(unittest.TestCase):
    class Response:
        def __init__(self, payload):
            self.status_code = 200
            self.text = json.dumps(payload)

    class Session:
        def get(self, url, **_kwargs):
            if "type=variation" in url:
                return TestWooCommerceVariations.Response([
                    {
                        "id": 11,
                        "variation": "Roast: Espresso, Weight: 120g",
                        "prices": {"price": "1180", "currency_minor_unit": 2},
                        "is_in_stock": True,
                        "is_purchasable": True,
                    },
                    {
                        "id": 12,
                        "variation": "Roast: Espresso, Weight: 250g",
                        "prices": {"price": "2250", "currency_minor_unit": 2},
                        "is_in_stock": True,
                        "is_purchasable": True,
                    },
                    {
                        "id": 13,
                        "variation": "Roast: Espresso, Weight: 500g",
                        "prices": {"price": "4300", "currency_minor_unit": 2},
                        "is_in_stock": True,
                        "is_purchasable": True,
                    },
                ])
            return TestWooCommerceVariations.Response([{
                "id": 1,
                "name": "China Yunnan Ouyang",
                "categories": [{"name": "Coffee Beans"}],
                "description": "Flavour notes: melon. Process: Natural.",
                "prices": {
                    "price": "1000",
                    "price_range": {"min_amount": "1000", "max_amount": "4300"},
                    "currency_minor_unit": 2,
                },
                "variations": [
                    {"id": 11, "attributes": [{"name": "Weight", "value": "120g"}]},
                    {"id": 12, "attributes": [{"name": "Weight", "value": "250g"}]},
                    {"id": 13, "attributes": [{"name": "Weight", "value": "500g"}]},
                ],
            }])

    def test_uses_child_variation_prices_not_parent_minimum(self):
        records = _tier_woocommerce(
            "Autumn Brews",
            "https://autumnbrews.coffee/shop-all/",
            self.Session(),
            None,
        )
        actual = {(row["weight"], row["price"], row["price_per_100g"])
                  for row in records}
        self.assertEqual(actual, {
            ("120g", "$11.80", "$9.83"),
            ("250g", "$22.50", "$9.00"),
            ("500g", "$43.00", "$8.60"),
        })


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


class TestSquarespaceTier(unittest.TestCase):
    def test_extracts_written_gram_weight_from_product_text(self):
        payload = {
            "items": [{
                "title": "Alo Gemechu",
                "excerpt": "Coffee beans. Available only in 200 grams.",
                "structuredContent": {
                    "variants": [{
                        "attributes": {"Roast": "Filter"},
                        "priceMoney": {"currency": "SGD", "value": "28.00"},
                        "weight": 0,
                    }],
                },
            }],
        }

        class Cache:
            def get(self, _url):
                return json.dumps(payload)

        records = _tier_squarespace(
            "Five Oars Coffee Roasters",
            "https://www.focr.sg/shop/coffeebeans",
            None,
            Cache(),
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["weight"], "200g")
        self.assertEqual(records[0]["price_per_100g"], "$14.00")


class TestBuildSummary(unittest.TestCase):
    def test_empty(self):
        self.assertIsNone(build_summary([]))

    def test_composed(self):
        coffees = [
            {"name": "A", "origin": "Ethiopia", "process": "Washed",
             "roast_level": "Light", "price_per_100g": "$12.00"},
            {"name": "B", "origin": "Ethiopia", "process": "Washed",
             "roast_level": "Medium", "price_per_100g": "$8.50"},
        ]
        s = build_summary(coffees)
        self.assertIn("2 coffees", s)
        self.assertIn("S$8.50–S$12.00 per 100g", s)
        self.assertIn("Ethiopia", s)
        self.assertIn("mostly Washed", s)


if __name__ == "__main__":
    unittest.main()
