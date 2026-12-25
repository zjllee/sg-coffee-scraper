"""Regressions from real shop listings seen in the first full refresh."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from coffee_parsing import confirmed_beans, dedupe_variants, make_record, parse_weight, product_variant_label, product_weight, weight_in_grams


def rec(name, price="20.00", option="250g", **kw):
    beans_only = kw.pop("beans_only", False)
    row = make_record(name, price, option, kw.pop("context", ""), currency="SGD",
                      base="https://shop.example", url="/p", **kw)
    return next(iter(confirmed_beans([row] if row else [], beans_only)), None)


class TestWeights(unittest.TestCase):
    def test_multipacks(self):
        for text, weight in {"1 Carton 20 x 500G": "10000g", "1ctn x 20pkt x 500G": "10000g",
                             "500g (250g x 2 bags) Parcel": "500g", "1 kg (1000g)": "1kg",
                             "500g (Whole Bean, 2 bags of 250g)": "500g", "250 Gram Parcel": "250g",
                             "2 x 200g": "400g", "500g x 2pkts": "1000g", "200g / 500g": None}.items():
            with self.subTest(text):
                self.assertEqual(parse_weight(text), weight)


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
            ("22 Martin Blend", "Espresso Roast (Wholesale) / 1kg", {}),
        ]:
            with self.subTest(name):
                self.assertIsNone(rec(name, option=option, **kw))

    def test_kept(self):
        for name, option, kw in [
            ("LE PIANTAGIONI BERITI", "250g", {"categories": ["Roasted Coffee Beans"]}),
            ("GREY MATTER", "250g", {"product_type": "coffee"}), ("Kenya Coffee Bean", "", {}),
            ("Brasil Cerrado", "ground: Fine, weight: 1 kg, Duration: one time", {}),
            ("Dak Coffee", "250g", {}), ("French Roast 200G", "", {}),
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

    def test_blank_row_is_dropped_only_beside_a_priced_one(self):
        rows = [rec("Stella Blend", "25.00", "250g"), rec("Stella Blend", None, ""), rec("Kenya AA", None, "")]
        self.assertEqual([(r["name"], r["price"]) for r in dedupe_variants(rows)],
                         [("Stella Blend", "$25.00"), ("Kenya AA", None)])


if __name__ == "__main__":
    unittest.main()
