import copy
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from check_site import check_data, check_drop, inline_data

NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def row(**changes):
    return {"name": "Ethiopia Guji", "origin": "Ethiopia", "process": None, "tasting_notes": None,
            "roast_level": None, "price": "$24.00", "weight": "200g", "price_per_100g": "$12.00",
            "url": "https://shop.example/p", "available": True, "currency": "SGD", **changes}


def seller(name="Shop", rows=1, **changes):
    return {"name": name, "url": "https://shop.example", "status": "fresh", "error": None,
            "checked_at": "2026-12-24T00:00:00", "coffees": [row() for _ in range(rows)], **changes}


def errors(**changes):
    return check_data({"roasters": [seller(coffees=[row(**changes)])]}, NOW)[0]


class TestData(unittest.TestCase):
    def test_good_data_passes(self):
        self.assertEqual(check_data({"roasters": [seller()]}, NOW), ([], []))

    def test_blocks_bad_rows(self):
        for change in ({"name": "Jura W8"}, {"name": "Santoker R3 Small Production Roaster"},
                       {"currency": "USD"}, {"currency": None}, {"url": None},
                       {"price_per_100g": "$9.00"}, {"weight": None}):
            with self.subTest(change):
                self.assertEqual(len(errors(**change)), 1)

    def test_kg_and_thousands_agree(self):
        self.assertEqual(errors(price="$1,050.00", weight="1.5kg", price_per_100g="$70.00"), [])

    def test_odd_price_is_a_warning(self):
        odd = row(price="$4.20", weight="350g", price_per_100g="$1.20")
        found = check_data({"roasters": [seller(coffees=[odd])]}, NOW)
        self.assertEqual((len(found[0]), len(found[1])), (0, 1))

    def test_impossible_prices_are_blocked(self):
        for fields in ({"price": "$3.20", "weight": "350g", "price_per_100g": "$0.91"},
                       {"price": "$24.00", "weight": "250g", "price_per_100g": None},
                       {"price": "-$5.00", "weight": None, "price_per_100g": None},
                       {"price": "$0.00", "weight": None, "price_per_100g": None}):
            with self.subTest(fields):
                self.assertEqual(len(errors(**fields)), 1)

    def test_mostly_stale_run_is_blocked(self):
        s = [seller("A", status="stale"), seller("B"), seller("C")]
        self.assertTrue(any("could not be refreshed" in e for e in check_data({"roasters": s}, NOW)[0]))


class TestDrop(unittest.TestCase):
    def test_throttled_run_is_blocked(self):
        live = {"roasters": [seller(str(i), 10) for i in range(10)]}
        self.assertEqual(check_drop(live, live), ([], []))
        broken = copy.deepcopy(live)
        for s in broken["roasters"][:4]:
            s["coffees"] = []
        self.assertEqual(len(check_drop(broken, live)[0]), 6)


class TestInlineData(unittest.TestCase):
    def test_reads_page_json(self):
        self.assertEqual(inline_data('x const INLINE_DATA = {"a": "};"};\nlet b'), {"a": "};"})
        self.assertIsNone(inline_data("<html>"))


if __name__ == "__main__":
    unittest.main()
