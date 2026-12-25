import json
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from unittest import TestCase, mock

import requests
from requests.structures import CaseInsensitiveDict

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import coffee_agent
from coffee_parsing import guess_origin, is_coffee_product, make_record, product_weight
from fetcher import Fetcher, FetchStatus, USER_AGENT
from local_extractor import _ucp_product_rows, extract_roaster_local


FIXTURES = Path(__file__).parent / "fixtures"
SHOP = "https://shop.test"
UCP = f"{SHOP}/api/ucp/mcp"
NOW = datetime(2026, 12, 25, 6, tzinfo=timezone.utc)


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class VirtualClock:
    def __init__(self):
        self.now = 0
        self.waits = []

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds

    def __call__(self):
        return self.now


class OfflineSession:
    def __init__(self, routes, clock=None):
        self.routes = routes
        self.clock = clock or (lambda: 0)
        self.calls = []

    def request(self, method, url, *, headers, json, timeout, allow_redirects):
        self.calls.append((self.clock(), method, url, headers, json))
        route = self.routes[url]
        if isinstance(route, list):
            route = route.pop(0)
        code, body, response_headers = route
        if isinstance(body, Exception):
            raise body
        response = requests.Response()
        response.status_code = code
        response.url = url
        response.encoding = "utf-8"
        response._content = body.encode("utf-8")
        response.headers = CaseInsensitiveDict(response_headers)
        return response


def response(payload, **headers):
    return 200, json.dumps(payload), headers


def fetcher_for(routes, *, retries=2, **kwargs):
    clock = VirtualClock()
    session = OfflineSession(routes, clock)
    return Fetcher(session, clock=clock, sleep=clock.sleep, retries=retries, **kwargs), session, clock


def ucp_page(products, has_next_page=False, **pagination):
    return {"result": {"structuredContent": {"products": products,
            "pagination": {"has_next_page": has_next_page, **pagination}}}}


class TestFetcher(TestCase):
    def test_shopify_429_wait_and_spacing_across_shops(self):
        other = "https://another.test/api/ucp/mcp"
        fetcher, session, clock = fetcher_for({
            UCP: [(429, "", {"Retry-After": "60"}), (200, "ok", {})],
            other: (200, "ok", {}),
        })
        self.assertEqual(fetcher.fetch(UCP, shopify=True).status, FetchStatus.OK)
        self.assertEqual(fetcher.fetch(other, shopify=True).status, FetchStatus.OK)
        self.assertEqual([call[0] for call in session.calls], [0, 60, 61.5])
        self.assertEqual(clock.waits, [60, 1.5])

    def test_exhausted_429_still_pauses_next_shop_and_caps_http_date(self):
        other = "https://another.test/api/ucp/mcp"
        fetcher, session, _ = fetcher_for({
            UCP: (429, "", {"Retry-After": formatdate(300, usegmt=True)}),
            other: (200, "ok", {}),
        }, retries=0, wall_clock=lambda: 0, max_wait=80)
        self.assertEqual(fetcher.fetch(UCP, shopify=True).status, FetchStatus.BLOCKED)
        self.assertEqual(fetcher.fetch(other, shopify=True).status, FetchStatus.OK)
        self.assertEqual(session.calls[-1][0], 80)

    def test_redirect_user_agent_retry_and_distinct_failures(self):
        fetcher, session, clock = fetcher_for({
            f"{SHOP}/item": [(503, "", {}), (302, "", {"Location": "/new?_gsid=x&id=2"})],
            f"{SHOP}/new?id=2": (200, "ok", {}),
            f"{SHOP}/gone": (404, "", {}),
            f"{SHOP}/block": (403, "", {}),
            f"{SHOP}/offline": (0, requests.ConnectionError("offline"), {}),
            f"{SHOP}/bad": (401, "", {}),
        })
        result = fetcher.fetch(f"{SHOP}/item?utm_campaign=abc", headers={"user-agent": "ignored"})
        self.assertEqual((result.status, result.url, result.body),
                         (FetchStatus.OK, f"{SHOP}/new?id=2", "ok"))
        self.assertEqual(clock.waits, [1])
        self.assertTrue(all(call[3]["User-Agent"] == USER_AGENT for call in session.calls))
        for path, expected in (("gone", FetchStatus.MISSING), ("block", FetchStatus.BLOCKED),
                               ("offline", FetchStatus.NETWORK_ERROR), ("bad", FetchStatus.HTTP_ERROR)):
            with self.subTest(path=path):
                self.assertEqual(fetcher.fetch(f"{SHOP}/{path}").status, expected)

    def test_hosts_can_overlap_but_same_host_requests_are_serial(self):
        entered = Barrier(3)
        released = Event()
        same_host_entered = Event()

        def request(method, url, **kwargs):
            if url.endswith("/second"):
                same_host_entered.set()
            else:
                entered.wait(timeout=3)
                released.wait(timeout=3)
            result = requests.Response()
            result.status_code, result.url, result._content = 200, url, b"ok"
            return result

        fetcher = Fetcher(mock.Mock(request=request))
        urls = [f"{SHOP}/first", "https://other.test/first", f"{SHOP}/second"]
        workers = [Thread(target=fetcher.fetch, args=(url,)) for url in urls]
        for worker in workers[:2]:
            worker.start()
        try:
            entered.wait(timeout=3)
            workers[2].start()
            self.assertFalse(same_host_entered.wait(0.03))
        finally:
            released.set()
            for worker in workers:
                if worker.ident is not None:
                    worker.join(timeout=3)
        self.assertTrue(same_host_entered.is_set())


class TestShopify(TestCase):
    def test_sizes_beyond_the_ten_variant_cap_are_requested(self):
        def variant(size, grind, amount):
            return {"options": [{"name": "Size", "label": size}, {"name": "Grind", "label": grind}],
                    "price": {"amount": amount, "currency": "SGD"}, "availability": {"available": True}}
        grinds = [f"Grind {n}" for n in range(9)]
        product = {"id": "7", "title": "Brazil Ipanema", "handle": "ipanema",
                   "options": [{"name": "Size", "values": [{"label": x} for x in ("250g", "500g", "1kg", "5kg")]},
                               {"name": "Grind", "values": [{"label": g} for g in grinds]}],
                   "variants": [variant("250g", g, 2900) for g in grinds] + [variant("500g", "Grind 0", 5400)]}
        detail = lambda *v: response({"result": {"structuredContent": {"product": {**product, "variants": list(v)}}}})
        fetcher, session, _ = fetcher_for({UCP: [
            response(ucp_page([product])),
            detail(variant("1kg", "Grind 0", 9000)),
            detail(variant("250g", "Grind 0", 2900)),  # 5kg is listed but not sold
        ]})
        rows, _, error, _ = extract_roaster_local("Store", SHOP, fetcher, platform="shopify")
        self.assertIsNone(error)
        self.assertEqual([(r["weight"], r["price"]) for r in rows],
                         [("250g", "$29.00"), ("500g", "$54.00"), ("1kg", "$90.00")])
        self.assertEqual(len(session.calls), 3)

    def test_ucp_protocol_cursors_taxonomy_per_variant_currency_and_stock(self):
        first = fixture("shopify_ucp.json")
        second = ucp_page([{"id": "5", "title": "India Coffee Beans 1.5 kg", "handle": "india",
                           "variants": [{"price": {"amount": 5800, "currency": "SGD"}}]}])
        fetcher, session, _ = fetcher_for({UCP: [response(first), response(second)]})
        rows, summary, error, method = extract_roaster_local("Store", SHOP, fetcher, platform="shopify")
        self.assertIsNone(error)
        self.assertEqual(method, "shopify_ucp")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["origin"], "Colombia")
        self.assertEqual((rows[0]["price"], rows[0]["price_per_100g"], rows[0]["currency"]),
                         ("USD 27.00", "USD 5.40", "USD"))
        self.assertEqual((rows[0]["available"], rows[0]["weight"]), (True, "0.5kg"))
        self.assertEqual(rows[0]["url"], f"{SHOP}/products/vanilla?view=beans")
        self.assertEqual((rows[1]["weight"], rows[1]["url"]), ("1.5kg", f"{SHOP}/products/india"))
        self.assertNotIn("5.40", summary)
        expected = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_catalog", "arguments": {
                "meta": {"ucp-agent": {"profile": "https://shopify.dev/ucp/agent-profiles/examples/"
                                                 "2026-08-25/valid-with-capabilities.json"}},
                "catalog": {"context": {"address_country": "SG", "currency": "SGD"},
                            "pagination": {"limit": 250}, "query": ""},
            }},
        }
        self.assertEqual(session.calls[0][1], "POST")
        self.assertEqual(session.calls[0][3]["Accept"], "application/json, text/event-stream")
        self.assertEqual(session.calls[0][4], expected)
        expected["params"]["arguments"]["catalog"]["pagination"]["cursor"] = "page-two"
        self.assertEqual(session.calls[1][4], expected)

    def test_legacy_fallback_for_missing_tool_error_or_empty_catalogue(self):
        products = {"products": [{"id": 1, "title": "Kenya Whole Bean", "handle": "kenya",
                                  "variants": [{"title": "200g", "grams": 350,
                                                "available": False, "price": "25.00"}]}]}
        for primary in ((404, "", {}), response({"result": {"isError": True}}), response(ucp_page([]))):
            with self.subTest(primary=primary):
                fetcher, _, _ = fetcher_for({
                    UCP: primary,
                    f"{SHOP}/products.json?limit=250&page=1": response(products),
                    f"{SHOP}/meta.json": response({"currency": "CAD"}),
                })
                rows, _, error, method = extract_roaster_local("Store", SHOP, fetcher, platform="shopify")
                self.assertIsNone(error)
                self.assertEqual(method, "shopify_json")
                self.assertEqual((rows[0]["weight"], rows[0]["available"], rows[0]["price"]),
                                 ("200g", False, "CAD 25.00"))

    def test_sse_catalogue_ignores_unrelated_notifications(self):
        data = ucp_page([{"title": "Kenya AA 250g", "handle": "kenya", "variants": [
            {"price": {"amount": 2000, "currency": "SGD"}},
        ]}])
        data["id"] = 1
        events = (f"event: message\ndata: {json.dumps(data)}\n\n"
                  'data: {"method":"notifications/progress"}\n\n')
        fetcher, _, _ = fetcher_for({UCP: (200, events, {"content-type": "text/event-stream"})})
        rows, _, error, _ = extract_roaster_local("Store", SHOP, fetcher, platform="shopify")
        self.assertIsNone(error)
        self.assertEqual(rows[0]["price_per_100g"], "$8.00")

    def test_rate_limit_malformed_and_incomplete_catalogue_produce_no_partial_rows(self):
        for responses in ([(429, "", {})], [(200, "not JSON", {})],
                          [response(fixture("shopify_ucp.json")), (404, "", {})],
                          [response(fixture("shopify_ucp.json")), response(fixture("shopify_ucp.json"))]):
            with self.subTest(responses=responses):
                fetcher, session, _ = fetcher_for({UCP: responses.copy()}, retries=0)
                rows, _, error, method = extract_roaster_local("Store", SHOP, fetcher, platform="shopify")
                self.assertEqual(rows, [])
                self.assertTrue(error)
                self.assertEqual(method, "shopify_ucp")
                self.assertTrue(all(call[2] == UCP for call in session.calls))


class TestShopifyBeanEvidence(TestCase):
    @staticmethod
    def product(title, *, category=None, collections=(), description="", variants=()):
        return {
            "title": title, "url": "/products/example",
            "categories": ([{"taxonomy": "shopify", "value": f"gid://shopify/TaxonomyCategory/{category}"}]
                           if category else []),
            "collections": [{"title": name} for name in collections],
            "description": {"html": description},
            "variants": [
                {"title": " / ".join(options.values()) or "Default Title",
                 "options": [{"name": key, "label": value} for key, value in options.items()],
                 "price": {"amount": price, "currency": "SGD"}}
                for price, options in variants
            ],
        }

    def rows(self, *products):
        return [row for row in _ucp_product_rows(products, SHOP, strict_beans=True) if row]

    def test_soft_words_and_a_vessel_idiom_in_known_bean_titles(self):
        products = [
            self.product("Villarazo Tabi Honey", category="fb-1-3-1",
                         variants=[(2800, {"Roast Date": "02.12.2026", "Size Options": "200g"}),
                                   (5300, {"Roast Date": "02.12.2026", "Size Options": "400g"})]),
            self.product("Catimor Honey", category="fb-1-3", variants=[(2300, {"Size": "200g"})]),
            self.product("Hug in a Mug Blend", category="fb-1-3-1",
                         variants=[(1500, {"Size": "250g"})]),
            self.product("Fruit Cake", category="fb-1-3-1", variants=[(2700, {"Size": "200g"})]),
            self.product("Porcelain Mug", category="fb-1-3-1", variants=[(2000, {})]),
        ]
        self.assertEqual([(row["name"], row["weight"]) for row in self.rows(*products)], [
            ("Villarazo Tabi Honey", "200g"), ("Villarazo Tabi Honey", "400g"),
            ("Catimor Honey", "200g"), ("Hug in a Mug Blend", "250g"), ("Fruit Cake", "200g"),
        ])

    def test_gear_needs_bean_evidence_and_split_basket_marking_is_not_weight(self):
        products = [
            self.product("Precision Filter Basket 19/22g", variants=[(6000, {"Size": "22g"})]),
            self.product("Portable Coffee Puck Screen", variants=[(2800, {})]),
            self.product("Solo 8", description="A magazine about coffee.", variants=[(3200, {})]),
            self.product("Precision Tool", description="Measures moisture in coffee beans.",
                         variants=[(35000, {})]),
            self.product("Custom Model 50", collections=["Equipment, Brew Gear, Accessories"],
                         variants=[(6000, {"Size": "250g"})]),
            self.product("Morning Roast", variants=[(2300, {"Bag Size": "250g"})]),
            self.product("Varietal Selection", variants=[(1100, {"Coffee": "Hassan Al Amer (Yemen) (50g)"})]),
        ]
        self.assertEqual([row["name"] for row in self.rows(*products)], [
            "Morning Roast", "Varietal Selection — Hassan Al Amer (Yemen)"])
        self.assertIsNone(product_weight("", "Basket 19/22g", ""))

    def test_drink_servings_even_in_the_coffee_category_and_in_store_bags(self):
        products = [
            self.product("House Roast (In-store)", category="fb-1-3", collections=["In-store"],
                         variants=[(600, {"Size": "Single Dose"}), (2500, {"Size": "250g"})]),
            self.product("Magic", category="fb-1-3", variants=[(600, {})]),
            self.product("Angel Stain", category="fb-1-3", variants=[(850, {})]),
            self.product("Single Dose", category="fb-1-3-1", variants=[(1300, {"Category": "Black Series"})]),
            self.product("White Coffee", category="fb-1-3", collections=["Catering"],
                         description="Double espresso + milk. Net weight: 200g",
                         variants=[(790, {"Milk": "Fresh Milk"})]),
            self.product("Hot Coffee Traveller Box", category="fb-1-3", collections=["Catering"],
                         description="Batch brewed black coffee, serves 12-15 pax.",
                         variants=[(4360, {"Add On": "None"})]),
            self.product("Coffee Bar", variants=[(2500, {"Style": "Cherry"})]),
        ]
        self.assertEqual([(row["name"], row["weight"]) for row in self.rows(*products)],
                         [])  # in-store listings are not online prices

    def test_unroasted_collections_and_description_exclude_lots_regardless_of_size(self):
        large_bags = [(5400, {"Size": "1kg"}), (20000, {"Size": "5kg"})]
        products = [
            self.product("Brazil Mogiana", category="fb-1-3-1", collections=["Green Coffee Beans"],
                         variants=large_bags),
            self.product("Colombia Farm Reserve", category="fb-1-3-1", collections=["Raw Beans"],
                         variants=[(87500, {"Weight": "35kg"})]),
            self.product("Ethiopia Lot C", category="fb-1-3-1", description="These beans are sold unroasted.",
                         variants=large_bags),
            self.product("Espresso Concentrate (1 kg)", variants=[(1160, {})]),
            self.product("Brazil Winter Roast", category="fb-1-3-1", collections=["Coffee", "Espresso"],
                         description="We source green coffee directly and roast it locally.", variants=large_bags),
        ]
        self.assertEqual([(row["name"], row["weight"]) for row in self.rows(*products)],
                         [("Brazil Winter Roast", "1kg"), ("Brazil Winter Roast", "5kg")])


class TestOtherPlatforms(TestCase):
    def test_woocommerce_full_pages_variations_sale_and_stock(self):
        data = fixture("woocommerce.json")
        url = "https://woo.test/wp-json/wc/store/v1/products"
        fetcher, session, _ = fetcher_for({
            f"{url}?per_page=100&page=1": response(data["page_one"], **{"x-wp-totalpages": "2"}),
            f"{url}?per_page=100&page=2": response(data["page_two"], **{"X-WP-TotalPages": "2"}),
            f"{url}?type=variation&per_page=100&page=1": response(data["variation_page_one"], **{"X-WP-TotalPages": "2"}),
            f"{url}?type=variation&per_page=100&page=2": response(data["variation_page_two"], **{"X-WP-TotalPages": "2"}),
        })
        rows, _, error, _ = extract_roaster_local("Woo", "https://woo.test/shop", fetcher, platform="woocommerce")
        self.assertIsNone(error)
        self.assertEqual(len(session.calls), 4)
        self.assertEqual([(r["price"], r["weight"], r["available"]) for r in rows],
                         [("$18.00", "400g", True), ("$42.00", "1kg", False)])
        self.assertTrue(all(r["url"] == "https://woo.test/product/kenya/" for r in rows))

    def test_woocommerce_missing_variant_is_incomplete(self):
        data = fixture("woocommerce.json")
        url = "https://woo.test/wp-json/wc/store/v1/products"
        fetcher, _, _ = fetcher_for({
            f"{url}?per_page=100&page=1": response(data["page_one"]),
            f"{url}?type=variation&per_page=100&page=1": response(data["variation_page_one"]),
        })
        rows, _, error, _ = extract_roaster_local("Woo", "https://woo.test/shop", fetcher, platform="woocommerce")
        self.assertEqual(rows, [])
        self.assertIn("variation data is incomplete", error)

    def test_squarespace_sale_stock_links_and_next_page(self):
        data = fixture("squarespace.json")
        second = {"items": [{"title": "Colombia 250g", "fullUrl": "/shop/p/colombia",
                             "structuredContent": {"variants": [{"price": 1800, "salePrice": 1000,
                                                                 "onSale": False, "qtyInStock": 0}]}}]}
        fetcher, session, _ = fetcher_for({
            "https://sq.test/shop?format=json": response(data),
            "https://sq.test/shop?offset=20&format=json": response(second),
        })
        rows, _, error, _ = extract_roaster_local("Square", "https://sq.test/shop", fetcher,
                                                  platform="squarespace")
        self.assertIsNone(error)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual((rows[0]["price"], rows[0]["weight"], rows[0]["available"]),
                         ("AUD 27.00", "200g", True))
        self.assertEqual(rows[0]["url"], "https://sq.test/shop/p/kochere")
        self.assertEqual((rows[1]["price"], rows[1]["currency"], rows[1]["available"]),
                         ("$18.00", None, False))

    def test_wix_variants_links_and_unassigned_from_price(self):
        url = "https://wix.test/coffee?Category=ESPRESSO"
        body = (FIXTURES / "wix.html").read_text(encoding="utf-8")
        guji = {"name": "Ethiopia Guji", "urlPart": "ethiopia-guji", "price": 10, "currency": "SGD",
                "options": [{"title": "weight", "selections": [{"id": 1, "value": "70g"}, {"id": 2, "value": "250g"}]}],
                "productItems": [
                    {"price": 10, "optionsSelections": [1], "isVisible": True, "inventory": {"status": "in_stock"}},
                    {"price": 26, "optionsSelections": [2], "isVisible": True, "inventory": {"status": "in_stock"}}]}
        detail = f'<script id="wix-warmup-data" type="application/json">{json.dumps({"product": guji})}</script>'
        guji_url = "https://wix.test/product-page/ethiopia-guji"
        fetcher, session, _ = fetcher_for({url: (200, body, {}), guji_url: (200, detail, {})})
        rows, _, error, _ = extract_roaster_local("Wix", url, fetcher, platform="wix")
        self.assertIsNone(error)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual([(r["price"], r["weight"], r["available"]) for r in rows],
                         [("$18.00", "250g", False), ("$55.00", "1kg", True),
                          ("$10.00", "70g", True), ("$26.00", "250g", True)])
        self.assertEqual({r["url"] for r in rows}, {
            "https://wix.test/product-page/kenya-aa", "https://wix.test/product-page/ethiopia-guji",
        })


class TestClassificationAndWeight(TestCase):
    def test_weight_precedence_decimals_multipacks_and_ambiguity(self):
        self.assertEqual(product_weight("0.5kg", "Kenya 250g", "Net weight: 1kg", 700), "0.5kg")
        self.assertEqual(product_weight("", "Kenya 1.5 kg", "Net weight: 1kg", 700), "1.5kg")
        self.assertEqual(product_weight("", "Kenya", "Bag size: 2 x 200g", 700), "400g")
        self.assertEqual(product_weight("", "Kenya", "Net weight: 1 KG", 700), "1kg")
        self.assertEqual(product_weight("", "Kenya", "", 250), "250g")
        self.assertIsNone(product_weight("", "Kenya sample", "", 250))
        self.assertIsNone(product_weight("", "Kenya", "Use 20g with 250g of water", 350))
        self.assertIsNone(product_weight("", "Kenya", "Net weight: 200g\nNet weight: 250g", 250))
        self.assertIsNone(make_record("Kenya", "26", None, "", currency="SGD")["price_per_100g"])

    def test_origin_and_coffee_exclusions(self):
        self.assertIsNone(guess_origin("Indiana JavaScript Blendery"))
        self.assertEqual(guess_origin("Java Estate", "We also stock coffee from India."), "Java")
        self.assertEqual(guess_origin("House Blend", "Colombia, Ethiopia"), "Blend")
        self.assertEqual(guess_origin("Indiana Estate", "Grown in India."), "India")
        for title in ("Custom: House Blend", "Indonesia Green Beans", "Wholesale Coffee Beans",
                      "Test Product", "Ethiopia Espresso Machine", "Kenya Coffee Milkshake"):
            with self.subTest(title=title):
                self.assertFalse(is_coffee_product(title))
        self.assertTrue(is_coffee_product("Vanilla Latte Blend"))
        self.assertTrue(is_coffee_product("Chocolate Orange Blend"))
        self.assertTrue(is_coffee_product("Kenya AA", "Best ground in a grinder."))
        self.assertIsNone(make_record("Coffee", "3.20", None, "", shipping_grams=350, currency="SGD"))


class TestRefresh(TestCase):
    def setUp(self):
        self.shop = {"name": "Store", "url": SHOP, "platform": "shopify"}
        self.row = {"name": "Kenya", "weight": "250g", "price": "$20.00"}
        self.prior = {"name": "Store", "url": SHOP, "coffees": [self.row], "method": "legacy",
                      "checked_at": (NOW - timedelta(hours=2)).isoformat(), "status": "fresh"}

    def test_max_age_only_force_and_removed_roasters(self):
        previous = {"roasters": [self.prior, {"name": "Removed", "coffees": []}]}
        other = {"name": "Other", "url": "https://other.test", "platform": "wix"}
        with mock.patch.object(coffee_agent, "extract_roaster_local") as extract:
            output = coffee_agent.refresh([self.shop, other], previous, None, now=NOW, only={"Store"})
            extract.assert_not_called()
            self.assertEqual([r["name"] for r in output["roasters"]], ["Store"])
            extract.return_value = ([self.row], "summary", None, "shopify_ucp")
            output = coffee_agent.refresh([self.shop], previous, None, now=NOW, force=True)
            extract.assert_called_once()
            self.assertEqual(output["roasters"][0]["checked_at"], NOW.isoformat())
            extract.reset_mock()
            coffee_agent.refresh([self.shop], previous, None, now=NOW, max_age=1)
            extract.assert_called_once()

    def test_failure_and_zero_keep_rows_last_checked_time_and_method(self):
        for failure in ("HTTP 429", None):
            with self.subTest(failure=failure):
                with mock.patch.object(coffee_agent, "extract_roaster_local",
                                       return_value=([], None, failure, "shopify_ucp")):
                    output = coffee_agent.refresh([self.shop], {"roasters": [self.prior]}, None,
                                                  now=NOW, force=True)
                result = output["roasters"][0]
                self.assertEqual((result["status"], result["checked_at"], result["method"]),
                                 ("stale", self.prior["checked_at"], "legacy"))
                self.assertEqual(result["coffees"][0]["price"], "$20.00")
                self.assertIsNone(result["coffees"][0]["currency"])
                self.assertTrue(result["error"])

    def test_old_archives_are_usable_and_new_failure_has_no_checked_time(self):
        prior = {key: value for key, value in self.prior.items() if key not in {"checked_at", "status"}}
        with mock.patch.object(coffee_agent, "extract_roaster_local",
                               return_value=([], None, "HTTP 403", "shopify_ucp")) as extract:
            previous = {"roasters": [prior]}
            old = coffee_agent.refresh([self.shop], previous, None, now=NOW)["roasters"][0]
            new = coffee_agent.refresh([self.shop], {}, None, now=NOW)["roasters"][0]
        self.assertEqual(extract.call_count, 2)
        self.assertEqual((old["status"], old["checked_at"]), ("stale", None))
        self.assertEqual((new["status"], new["checked_at"]), ("failed", None))

    def test_timestamps_use_utc_whole_seconds(self):
        local_now = NOW.astimezone(timezone(timedelta(hours=8))).replace(microsecond=123456)
        with mock.patch.object(coffee_agent, "extract_roaster_local",
                               return_value=([self.row], None, None, "shopify_ucp")):
            output = coffee_agent.refresh([self.shop], {}, None, now=local_now)
        self.assertEqual(output["scraped_at"], "2026-12-25T06:00:00+00:00")
        self.assertEqual(output["roasters"][0]["checked_at"], output["scraped_at"])

    def test_atomic_replace_failure_leaves_previous_json_and_cleans_temporary_file(self):
        scratch = Path(__file__).resolve().parent.parent / "_local"
        scratch.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=scratch) as temp:
            root = Path(temp)
            target = root / "data.json"
            target.write_text('{"previous": true}', encoding="utf-8")
            with mock.patch.object(Path, "replace", side_effect=OSError("write failed")):
                with self.assertRaisesRegex(OSError, "write failed"):
                    coffee_agent._write_json(target, {"updated": True})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"previous": True})
            self.assertEqual(list(root.iterdir()), [target])

    def test_normal_cli_writes_archives_only_for_coffee_changes_and_exits_on_empty(self):
        scratch = Path(__file__).resolve().parent.parent / "_local"
        scratch.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=scratch) as temp:
            root = Path(temp)
            previous = {"scraped_at": "2026-12-24T00:00:00", "roasters": [self.prior]}
            (root / "roasters.json").write_text(json.dumps([self.shop]), encoding="utf-8")
            (root / "roaster_data.json").write_text(json.dumps(previous), encoding="utf-8")
            with (mock.patch.object(coffee_agent, "BASE", root),
                  mock.patch.object(coffee_agent, "extract_roaster_local") as extract,
                  mock.patch("builtins.print")):
                extract.return_value = ([self.row], None, None, "shopify_ucp")
                self.assertEqual(coffee_agent.main(["--force", "--only", "store"]), 0)
                self.assertFalse((root / "archives").exists())
                extract.return_value = ([{**self.row, "price": "$23.00"}], None, None, "shopify_ucp")
                self.assertEqual(coffee_agent.main(["--force"]), 0)
                manifest = json.loads((root / "archives/manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(len(manifest["runs"]), 1)
                archived = json.loads((root / "archives" / manifest["runs"][0]["filename"]).read_text())
                self.assertEqual(archived["roasters"][0]["coffees"][0]["price"], "$20.00")
                (root / "roasters.json").write_text("[]", encoding="utf-8")
                self.assertEqual(coffee_agent.main([]), 1)
                self.assertEqual(json.loads((root / "roaster_data.json").read_text())["roasters"], [])
                self.assertFalse(list(root.glob("*.tmp")))
                self.assertEqual((root / "index.html").read_bytes(), (root / "coffee_report.html").read_bytes())

