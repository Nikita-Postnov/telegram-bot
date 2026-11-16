"""Регрессия временной изоляции неисправных ИИ-маршрутов NPCore."""
import asyncio
import sys
import types
import unittest
from unittest.mock import patch

import httpx
import net_utils


class Response:
    def __init__(self, status, model, content="Работает", retry_after=None):
        self.status_code = status
        self.model = model
        self.content = content
        self.headers = {"retry-after": retry_after} if retry_after else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
            response = httpx.Response(self.status_code, request=request, headers=self.headers)
            raise httpx.HTTPStatusError("Request denied", request=request, response=response)

    def json(self):
        return {"model": self.model, "choices": [
            {"message": {"content": self.content}, "finish_reason": "stop"}
        ]}


class StubClient:
    responses = {}
    requests = []

    def __init__(self, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, json=None, headers=None):
        model = json["model"]
        self.requests.append(model)
        reply = self.responses.get(model, (200, "Работает"))
        return Response(reply[0], model, reply[1],
                        reply[2] if len(reply) > 2 else None)


class AdaptiveFailoverTest(unittest.TestCase):
    def setUp(self):
        net_utils.GROQ_BREAKER._transition(net_utils.GROQ_BREAKER.STATE_CLOSED)
        net_utils.GROQ_BREAKER.failures = 0
        net_utils._GROQ_NETWORK_BLOCKED_UNTIL = 0.0
        net_utils._OPENROUTER_COOLDOWNS.clear()
        StubClient.requests = []
        StubClient.responses = {}
        proxy = types.ModuleType("proxy_config")
        proxy.PROXY_URL = None
        self.patches = [
            patch.object(net_utils, "_openrouter_key", return_value="fake-token"),
            patch.object(httpx, "AsyncClient", StubClient),
            patch.dict(sys.modules, {"proxy_config": proxy}),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        net_utils._GROQ_NETWORK_BLOCKED_UNTIL = 0.0
        net_utils._OPENROUTER_COOLDOWNS.clear()
        net_utils.GROQ_BREAKER._transition(net_utils.GROQ_BREAKER.STATE_CLOSED)
        net_utils.GROQ_BREAKER.failures = 0

    def test_http429_skips_first_model_during_cooldown(self):
        primary = net_utils._OPENROUTER_MODEL
        secondary = net_utils._OPENROUTER_SECONDARY_MODEL
        StubClient.responses = {primary: (429, "", "120"), secondary: (200, "Работает")}
        async def run_twice():
            first = await net_utils._openrouter_chat([{"role": "user", "content": "Привет"}])
            second = await net_utils._openrouter_chat([{"role": "user", "content": "Повтор"}])
            return first, second
        first, second = asyncio.run(run_twice())
        self.assertEqual(first.choices[0].message.content, "Работает")
        self.assertEqual(second.choices[0].message.content, "Работает")
        self.assertEqual(StubClient.requests, [primary, secondary, secondary])
        self.assertGreater(net_utils.ai_route_status()["openrouter_cooldowns"][primary], 60)

    def test_http404_model_not_requested_again(self):
        primary = net_utils._OPENROUTER_MODEL
        secondary = net_utils._OPENROUTER_SECONDARY_MODEL
        StubClient.responses = {primary: (404, ""), secondary: (200, "Новый маршрут")}
        asyncio.run(net_utils._openrouter_chat([{"role": "user", "content": "Привет"}]))
        asyncio.run(net_utils._openrouter_chat([{"role": "user", "content": "Привет"}]))
        self.assertEqual(StubClient.requests, [primary, secondary, secondary])

    def test_empty_content_uses_other_model(self):
        primary = net_utils._OPENROUTER_MODEL
        secondary = net_utils._OPENROUTER_SECONDARY_MODEL
        StubClient.responses = {primary: (200, ""), secondary: (200, "Полный ответ")}
        answer = asyncio.run(net_utils._openrouter_chat([{"role": "user", "content": "Привет"}]))
        self.assertEqual(answer.choices[0].message.content, "Полный ответ")
        self.assertEqual(StubClient.requests, [primary, secondary])

    def test_full_outage_returns_readable_error_and_no_extra_calls(self):
        for model in (net_utils._OPENROUTER_MODEL,
                      net_utils._OPENROUTER_SECONDARY_MODEL,
                      net_utils._OPENROUTER_TERTIARY_MODEL):
            StubClient.responses[model] = (429, "", "120")
        with self.assertRaisesRegex(RuntimeError, "Резервные модели временно недоступны"):
            asyncio.run(net_utils._openrouter_chat([{"role": "user", "content": "Привет"}]))
        first_count = len(StubClient.requests)
        with self.assertRaisesRegex(RuntimeError, "Резервные модели временно недоступны"):
            asyncio.run(net_utils._openrouter_chat([{"role": "user", "content": "Привет"}]))
        self.assertEqual(first_count, 3)
        self.assertEqual(len(StubClient.requests), 3)

    def test_groq_403_does_not_hit_same_blocked_route_again(self):
        attempts = []
        async def blocked(**kwargs):
            attempts.append("groq")
            raise RuntimeError("HTTP 403 Access denied")
        async def check():
            a = await net_utils.groq_call(blocked, messages=[{"role": "user", "content": "Первый"}])
            b = await net_utils.groq_call(blocked, messages=[{"role": "user", "content": "Второй"}])
            return a, b
        a, b = asyncio.run(check())
        self.assertEqual(a.choices[0].message.content, "Работает")
        self.assertEqual(b.choices[0].message.content, "Работает")
        self.assertEqual(attempts, ["groq"])
        self.assertGreater(net_utils.ai_route_status()["groq_retry_in_seconds"], 1200)

    def test_audio_does_not_get_text_model_as_substitute(self):
        async def blocked(**kwargs):
            raise RuntimeError("HTTP 403 Access denied")
        with self.assertRaises(RuntimeError):
            asyncio.run(net_utils.groq_call(blocked, file=("sample.wav", b""), model="whisper-large-v3"))
        self.assertEqual(StubClient.requests, [])


if __name__ == "__main__":
    unittest.main()
