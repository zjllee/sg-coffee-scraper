#!/usr/bin/env python3
"""Offline tests for semantic LLM batching; no API calls are made."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from coffee_agent import (  # noqa: E402
    _format_shopify_products,
    extract_coffees_batched,
    pack_llm_batches,
    split_scraped_units,
)


def product_block(name: str, padding: int = 0) -> str:
    return (
        "=== PRODUCT START ===\n"
        f"  Product name: {name}\n"
        f"  Product page content: {'x' * padding}\n"
        "=== PRODUCT END ==="
    )


class FakeBatchProvider:
    """Omit Beta in a multi-product call, then return it on retry."""

    def __init__(self):
        self.prompts = []

    def generate(self, prompt: str, max_tokens: int = 8192) -> str:
        self.prompts.append(prompt)
        names = []
        for line in prompt.splitlines():
            if line.strip().startswith("Product name:"):
                names.append(line.split(":", 1)[1].strip())
        if len(names) > 1:
            names = [name for name in names if name != "Beta"]
        return json.dumps({
            "coffees": [
                {
                    "name": name,
                    "origin": None,
                    "process": None,
                    "tasting_notes": None,
                    "roast_level": None,
                    "price": "$20.00",
                    "weight": "200g",
                    "price_per_100g": "$10.00",
                }
                for name in names
            ],
            "summary": None,
        })


class TestSemanticBatching(unittest.TestCase):
    def test_shopify_prompt_omits_non_bean_variants(self):
        text = _format_shopify_products([{
            "title": "Vanta",
            "product_type": "Coffee",
            "body_html": "Roasted coffee beans",
            "variants": [
                {"title": "250g", "price": "22.00", "grams": 250},
                {"title": "Drip Bag", "price": "3.60", "grams": 12},
                {"title": "250g (Corporate)", "price": "17.00", "grams": 250},
            ],
        }])

        self.assertIn("Variant: 250g", text)
        self.assertNotIn("Drip Bag", text)
        self.assertNotIn("Corporate", text)

    def test_splits_only_at_complete_product_boundaries(self):
        source = "\n\n".join([
            product_block("Alpha", 80),
            product_block("Beta", 80),
            product_block("Gamma", 80),
        ])
        units = split_scraped_units(source)
        batches = pack_llm_batches(units, max_chars=len(units[0]) + 10)

        self.assertEqual(len(units), 3)
        self.assertEqual(len(batches), 3)
        for batch in batches:
            self.assertEqual(batch.count("=== PRODUCT START ==="), 1)
            self.assertEqual(batch.count("=== PRODUCT END ==="), 1)

    def test_oversized_single_product_is_not_split(self):
        unit = product_block("Large", 500)
        self.assertEqual(pack_llm_batches([unit], max_chars=100), [unit])

    def test_retries_product_omitted_from_batch(self):
        provider = FakeBatchProvider()
        source = "\n\n".join([product_block("Alpha"), product_block("Beta")])

        coffees, _, error = extract_coffees_batched(provider, "Test", source)

        self.assertIsNone(error)
        self.assertEqual({item["name"] for item in coffees}, {"Alpha", "Beta"})
        self.assertEqual(len(provider.prompts), 2)


if __name__ == "__main__":
    unittest.main()
