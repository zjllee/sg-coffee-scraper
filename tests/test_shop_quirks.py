"""Regressions from real shop listings seen in the first full refresh."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from coffee_parsing import add_gst, confirmed_beans, dedupe_variants, make_record, parse_weight, product_variant_label, product_weight, tidy_size, weight_in_grams
from local_extractor import _PRICE_RE, _tier_css_platform, _tier_jsonld, _wix_options


def rec(name, price="20.00", option="250g", **kw):
    beans_only = kw.pop("beans_only", False)
    row = make_record(name, price, option, kw.pop("context", ""), currency="SGD",
                      base="https://shop.example", url="/p", **kw)
    return next(iter(confirmed_beans([row] if row else [], beans_only)), None)


class TestGst(unittest.TestCase):
    def test_added_to_price_and_per_100g(self):
        row = add_gst(rec("Ethiopia Guji", "22.02", "200g"))
        self.assertEqual((row["price"], row["price_per_100g"]), ("$24.00", "$12.00"))


class TestWeights(unittest.TestCase):
    def test_multipacks(self):
        for text, weight in {"1 Carton 20 x 500G": "10000g", "1ctn x 20pkt x 500G": "10000g",
                             "500g (250g x 2 bags) Parcel": "500g", "1 kg (1000g)": "1kg",
                             "500g (Whole Bean, 2 bags of 250g)": "500g", "250 Gram Parcel": "250g",
                             "2 x 200g": "400g", "500g x 2pkts": "1000g", "250gm x 2": "500g",
                             "12oz x 2": "24oz", "Lot 4 - 200g": "200g", "200 - 250g": None, "200g / 500g": None}.items():
            with self.subTest(text):
                self.assertEqual(parse_weight(text), weight)


    def test_sizes_without_units_and_separate_pack_counts(self):
        self.assertEqual([tidy_size("Weight", v) for v in ("300", "1k", "150 x 2 kinds of Gesha", "250g")],
                         ["300g", "1kg", "2 x 150g", "250g"])
        self.assertEqual(tidy_size("Grind", "300"), "300")
        self.assertEqual([rec("House Blend", option=o)["weight"] for o in
                          ("1-PACK / Whole Bean / 350g", "2-PACK / Whole Bean / 350g")], ["350g", "700g"])

    def test_description_multipack(self):
        self.assertEqual(product_weight("", "House Blend", "Net weight: 250g x 2"), "500g")

    def test_weights_in_descriptions(self):
        for text in ("Roast level: Medium, Packing: 500G Beans", "Red Fruits / LavenderWeight: 500 Grams",
                     "Vanilla and cream. 500g. Free shipping", "Roast; Medium ,Packing size; 500G Beans",
                     "Natural Available in 500g.", "One-way valve for freshness. 500g pack."):
            with self.subTest(text):
                self.assertEqual(weight_in_grams(product_weight("", "House Blend", text)), 500)
        for text in ("Dose. 18g. Yield 36g.", "Available in 250g, 500g and 1kg", "Whole bean (250g or 1kg): grind"):
            with self.subTest(text):
                self.assertIsNone(product_weight("", "House Blend", text))


class TestNotBeans(unittest.TestCase):
    def test_dropped(self):
        for name, option, kw in [
            ("Bezzera BZ10 PM", "", {"context": "espresso machine for coffee beans"}),
            ("Origami Harmony Cup", "", {"context": "for coffee"}),
            ("Puly Caff 900g Grouphead Detergent Powder", "", {}),
            ("CEREMONIAL GRADE MATCHA", "100g Packet", {}), ("Cinnamon Doughnuts", "", {}),
            ("Ecuador Dark 65% Cocoa 2.5kg", "", {}), ("Uganda Pour-Over Bags", "1 box", {}),
            ("Vanta (In-store)", "250g", {"product_type": "coffee"}),
            ("Bali Single Origin Arabica", "6 Bag Drip Filter Coffee (54g only) / 54g", {}),
            ("Brasil Cerrado", "ground: Fine, weight: 1 kg, Duration: 6 X", {}),
            ("Daily Driver Blend", "250g / Espresso Roast (Corporate)", {}),
            ("Ethiopia Yirgacheffe", "Green Beans / 1kg", {}), ("Hot Chocolate Blend 250g", "", {}),
            ("Yunnan Oolong 100g", "", {}), ("Drinking Chocolate 250g", "", {"product_type": "coffee"}),
            ("22 Martin Blend", "Espresso Roast (Wholesale) / 1kg", {}),
        ]:
            with self.subTest(name):
                self.assertIsNone(rec(name, option=option, **kw))

    def test_kept(self):
        for name, option, kw in [
            ("LE PIANTAGIONI BERITI", "250g", {"categories": ["Roasted Coffee Beans"]}),
            ("GREY MATTER", "250g", {"product_type": "coffee"}), ("Kenya Coffee Bean", "", {}),
            ("Brasil Cerrado", "ground: Fine, weight: 1 kg, Duration: one time", {}),
            ("Ethiopia Yirgacheffe (Earl Grey, Jasmine) 250g", "", {}), ("Panama Gesha — Oolong, Peach", "", {}),
            ("Colombia Pink Bourbon Cotton Candy 250g", "", {}), ("Colombia Matcha Co-ferment", "200g", {}),
            ("Cocoa & Pleasure", "", {"product_type": "coffee"}), ("Dak Coffee", "250g", {}), ("French Roast 200G", "", {}),
        ]:
            with self.subTest(name):
                self.assertIsNotNone(rec(name, option=option, **kw))


class TestBeansOnlyShops(unittest.TestCase):
    def test_bare_farm_names(self):
        about = {"context": "Washed coffee with notes of plum"}
        self.assertIsNone(rec("Waliki", option="", **about))
        kept = rec("Waliki", option="", beans_only=True, **about)
        self.assertEqual(kept["name"], "Waliki")
        self.assertNotIn("unconfirmed", kept)

    def test_machine_with_a_coffee_category_is_dropped(self):
        self.assertIsNone(rec("Daiohs KREA Touch", "550.00", "", categories=["Coffee"], beans_only=True))


class TestMultiBrandShops(unittest.TestCase):
    def test_coffee_named_in_the_option(self):
        options = {"Option": "Pom Pom - Finca Schuler Washed Pacamara, Peru 250g"}
        label = product_variant_label(options)
        row = rec("Dak Coffee", option=options["Option"], variant_label=label)
        self.assertEqual((row["name"], row["origin"], row["weight"]),
                         ("Dak Coffee — Pom Pom - Finca Schuler Washed Pacamara, Peru", "Peru", "250g"))

    def test_plain_options_add_no_label(self):
        for options in ({"Option": "Whole Bean"}, {"Variant": "250g"}, {"Grind": "Espresso"}):
            self.assertEqual(product_variant_label(options), "")

    def test_merchandise_option_is_dropped(self):
        self.assertIsNone(rec("Friedhats Coffee", option="Friedhats 10 Year Tote Bag - Green"))


class TestForgottenPrices(unittest.TestCase):
    def test_bigger_bag_at_small_bag_price_is_dropped(self):
        rows = [rec("Brazil", p, w) for p, w in
                [("15.80", "250g"), ("32.50", "500g"), ("54.00", "1kg"), ("15.80", "500g"), ("15.80", "1kg")]]
        self.assertEqual([(r["price"], r["weight"]) for r in dedupe_variants(rows)],
                         [("$15.80", "250g"), ("$32.50", "500g"), ("$54.00", "1kg")])

    def test_grinding_surcharge_keeps_the_lowest_price_in_stock(self):
        rows = [rec("Brazil", "20.00", available=False), rec("Brazil", "24.50", available=True),
                rec("Brazil", "23.00", available=True)]
        self.assertEqual([r["price"] for r in dedupe_variants(rows)], ["$23.00"])

    def test_blank_row_is_dropped_only_beside_a_priced_one(self):
        rows = [rec("Stella Blend", "25.00", "250g"), rec("Stella Blend", None, ""), rec("Kenya AA", None, "")]
        self.assertEqual([(r["name"], r["price"]) for r in dedupe_variants(rows)],
                         [("Stella Blend", "$25.00"), ("Kenya AA", None)])


class TestPagePrices(unittest.TestCase):
    def test_words_and_weights_are_not_prices(self):
        self.assertEqual([m[0] for t in ("BRAZIL 250G $20.00", "FROM $20.00", "SGD 18", "S$22.50")
                          for m in [_PRICE_RE.search(t)]], ["$20.00", "$20.00", "SGD 18", "S$22.50"])
        self.assertIsNone(_PRICE_RE.search("ETHIOPIA GUJI 250G"))

    def test_from_prices_are_not_given_to_one_bag(self):
        offer = ('<script type="application/ld+json">{"@type":"Product","name":"Kenya Coffee Beans","url":"/k",'
                 '"size":"1kg","offers":{"@type":"AggregateOffer","lowPrice":"18.00","highPrice":"68.00",'
                 '"priceCurrency":"SGD"}}</script>')
        self.assertIsNone(_tier_jsonld([offer])[0]["price"])
        card = ('<ul class="products"><li class="product"><a href="/k"><h2>Kenya Coffee Beans</h2></a>'
                '<span class="price">%s</span></li></ul>')
        price = lambda text: _tier_css_platform([card % text])[0]["price"]
        self.assertIsNone(price("S$18.00 – S$65.00"))
        self.assertIn("22.00", price("<del>S$28.00</del> S$22.00"))

    def test_wix_sale_price_stock_and_base_size(self):
        self.assertEqual(list(_wix_options({"productItems": [
            {"choices": {"Size": "250g"}, "price": 24, "discountedPrice": None, "isInStock": None, "inStock": False}]})),
            [("250g", 24, False)])
        self.assertEqual([(size, price) for size, price, _ in _wix_options({"price": 22, "discountedPrice": 18, "options": [
            {"title": "Weight", "selections": [{"value": "250g"}, {"value": "1kg", "addedPrice": 50}]}]})],
            [("250g", 18), ("1kg", 68)])


if __name__ == "__main__":
    unittest.main()
