#!/usr/bin/env python3
"""Offline tests for LLM provider configuration; no API calls are made."""

import os
import sys
import types
import unittest
from unittest.mock import patch

from llm_providers import LLMError, OpenAIProvider, PROVIDERS


class FakeAPIError(Exception):
    pass


class FakeCompletions:
    def __init__(self, output_text='{"coffees": []}'):
        self.output_text = output_text
        self.last_request = None

    def create(self, **kwargs):
        self.last_request = kwargs
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(
                message=types.SimpleNamespace(content=self.output_text)
            )]
        )


class FakeClient:
    def __init__(self, api_key, base_url):
        self.api_key = api_key
        self.base_url = base_url
        self.chat = types.SimpleNamespace(completions=FakeCompletions())


class TestOpenAIProvider(unittest.TestCase):
    def setUp(self):
        self.clients = []

        def build_client(api_key, base_url):
            client = FakeClient(api_key, base_url)
            self.clients.append(client)
            return client

        self.fake_module = types.SimpleNamespace(
            OpenAI=build_client,
            APIError=FakeAPIError,
        )

    def test_registered(self):
        self.assertIs(PROVIDERS["openai"], OpenAIProvider)

    def test_requires_api_key(self):
        with patch.dict(os.environ, {}, clear=True), patch.dict(
            sys.modules, {"openai": self.fake_module}
        ):
            with self.assertRaisesRegex(LLMError, "SOCLAAS_API_KEY not set"):
                OpenAIProvider()

    def test_uses_chat_api_and_soclaas_configuration(self):
        env = {
            "SOCLAAS_API_KEY": "test-key",
            "SOCLAAS_BASE_URL": "https://example.test/v1",
            "SOCLAAS_MODEL": "test-model",
        }
        with patch.dict(os.environ, env, clear=True), patch.dict(
            sys.modules, {"openai": self.fake_module}
        ):
            provider = OpenAIProvider()
            result = provider.generate("extract this", max_tokens=321)

        self.assertEqual(result, '{"coffees": []}')
        self.assertEqual(self.clients[0].api_key, "test-key")
        self.assertEqual(self.clients[0].base_url, "https://example.test/v1")
        request = self.clients[0].chat.completions.last_request
        self.assertEqual(request["model"], "test-model")
        self.assertEqual(request["messages"][0]["content"], "extract this")
        self.assertEqual(request["max_tokens"], 321)
