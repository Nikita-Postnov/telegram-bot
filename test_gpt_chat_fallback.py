"""Регрессия резервного ИИ для /gpt и /chat без обращения к внешним API."""
import ast
import asyncio
import logging
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import net_utils


def _load_ask():
    source = Path(__file__).with_name("gpt_addon.py").read_text(encoding="utf-8")
    parsed = ast.parse(source)
    function = next(n for n in parsed.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_ask")
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, function], type_ignores=[]))
    ns = {
        "_get_model": lambda ctx: ctx.provider,
        "_get_history": lambda ctx, uid: ctx.history,
        "_set_history": lambda ctx, uid, history: setattr(ctx, "saved", list(history)),
        "_get_system": lambda ctx, uid: "Отвечай по-русски.",
        "_read_key": lambda path: "test-key",
        "_GROQ_KEY_PATH": "unused",
        "_OPENAI_KEY_PATH": "unused",
        "MAX_TOKENS": 1000,
        "MAX_HISTORY": 20,
        "log": logging.getLogger("test.groq-fallback"),
        "groq_call": net_utils.groq_call,
    }
    exec(compile(module, "gpt_addon.py", "exec"), ns)
    return ns["_ask"]


def _provider(name, create):
    module = types.ModuleType(name)
    class Client:
        def __init__(self, **kwargs):
            self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
    if name == "groq":
        module.AsyncGroq = Client
    else:
        module.AsyncOpenAI = Client
    return module


class ChatFallbackTest(unittest.TestCase):
    def setUp(self):
        self.breaker = net_utils.GROQ_BREAKER
        self.breaker._transition(self.breaker.STATE_CLOSED)
        self.breaker.failures = 0
        net_utils._OPENROUTER_COOLDOWNS.clear()
        net_utils._GROQ_NETWORK_BLOCKED_UNTIL = 0.0

    def tearDown(self):
        self.breaker._transition(self.breaker.STATE_CLOSED)
        self.breaker.failures = 0
        net_utils._OPENROUTER_COOLDOWNS.clear()
        net_utils._GROQ_NETWORK_BLOCKED_UNTIL = 0.0

    def test_groq_403_uses_openrouter_and_preserves_history(self):
        requests = []
        async def blocked(**kwargs):
            requests.append(kwargs)
            raise RuntimeError("HTTP 403 Access denied")
        backup_requests = []
        async def backup(**kwargs):
            backup_requests.append(kwargs)
            return net_utils._ORResponse("Ответ от резервного ИИ")
        ctx = types.SimpleNamespace(provider=("groq", "openai/gpt-oss-120b"),
                                    history=[], saved=None)
        with patch.dict(sys.modules, {"groq": _provider("groq", blocked)}), \
             patch.object(net_utils, "_openrouter_chat", backup):
            response = asyncio.run(_load_ask()(42, "Привет", ctx, keep_history=True))
        self.assertEqual(response, "Ответ от резервного ИИ")
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(backup_requests), 1)
        self.assertEqual(ctx.saved[-2:], [
            {"role": "user", "content": "Привет"},
            {"role": "assistant", "content": "Ответ от резервного ИИ"},
        ])

    def test_healthy_groq_does_not_call_backup(self):
        async def working(**kwargs):
            return net_utils._ORResponse("Ответ Groq")
        async def forbidden(**kwargs):
            raise AssertionError("OpenRouter не должен вызываться")
        ctx = types.SimpleNamespace(provider=("groq", "openai/gpt-oss-120b"),
                                    history=[], saved=None)
        with patch.dict(sys.modules, {"groq": _provider("groq", working)}), \
             patch.object(net_utils, "_openrouter_chat", forbidden):
            response = asyncio.run(_load_ask()(42, "Привет", ctx))
        self.assertEqual(response, "Ответ Groq")

    def test_fallback_uses_free_model_router(self):
        # Постнов Никита
        # Резервный провайдер должен выбирать доступную бесплатную модель.
        self.assertEqual(net_utils._OPENROUTER_MODEL, "inclusionai/ling-3.2-flash:free")
        self.assertEqual(net_utils._OPENROUTER_SECONDARY_MODEL, "openrouter/free")
        self.assertEqual(net_utils._OPENROUTER_TERTIARY_MODEL, "nvidia/nemotron-3-ultra-550b-a55b:free")

    def test_openrouter_retries_empty_text_with_free_router(self):
        # Постнов Никита
        # Ответ HTTP 200 с пустым content должен переключать на вторую модель.
        requests = []

        class Response:
            def __init__(self, content, model):
                self.content = content
                self.model = model

            def raise_for_status(self):
                return None

            def json(self):
                return {"model": self.model, "choices": [
                    {"message": {"content": self.content}, "finish_reason": "stop"}
                ]}

        class Client:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, json=None, headers=None):
                requests.append(json)
                return Response("" if len(requests) == 1 else "Текст ответа",
                                json["model"])

        import httpx
        proxy = types.ModuleType("proxy_config")
        proxy.PROXY_URL = None
        with patch.object(net_utils, "_openrouter_key", return_value="test-key"), \
             patch.object(httpx, "AsyncClient", Client), \
             patch.dict(sys.modules, {"proxy_config": proxy}):
            response = asyncio.run(net_utils._openrouter_chat(
                [{"role": "user", "content": "Привет"}], max_tokens=100))

        self.assertEqual(response.choices[0].message.content, "Текст ответа")
        self.assertEqual([body["model"] for body in requests],
                         ["inclusionai/ling-3.2-flash:free", "openrouter/free"])
        self.assertTrue(all(body["max_tokens"] >= 2048 for body in requests))
        self.assertTrue(all("reasoning" not in body for body in requests))
        self.assertTrue(all("temperature" not in body for body in requests))

    def test_openrouter_http_429_falls_back_to_second_free_model(self):
        # Постнов Никита
        # Временный лимит модели 429 не должен ломать резервный ИИ.
        import httpx
        models = []

        class FakeResponse:
            def __init__(self, model):
                self.model = model

            def raise_for_status(self):
                if self.model == net_utils._OPENROUTER_MODEL:
                    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
                    response = httpx.Response(429, request=request)
                    raise httpx.HTTPStatusError("Rate limited", request=request, response=response)

            def json(self):
                return {"model": self.model, "choices": [
                    {"message": {"content": "Ответ второго провайдера"}, "finish_reason": "stop"}
                ]}

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, json=None, headers=None):
                models.append(json["model"])
                return FakeResponse(json["model"])

        proxy = types.ModuleType("proxy_config")
        proxy.PROXY_URL = None
        with patch.object(net_utils, "_openrouter_key", return_value="test-key"), \
             patch.object(httpx, "AsyncClient", FakeClient), \
             patch.dict(sys.modules, {"proxy_config": proxy}):
            answer = asyncio.run(net_utils._openrouter_chat(
                [{"role": "user", "content": "Привет"}],
                temperature=0.7, max_tokens=50))
        self.assertEqual(answer.choices[0].message.content, "Ответ второго провайдера")
        self.assertEqual(models, [
            "inclusionai/ling-3.2-flash:free", "openrouter/free",
        ])

    def test_openai_provider_unchanged(self):
        async def working(**kwargs):
            return net_utils._ORResponse("Ответ OpenAI")
        ctx = types.SimpleNamespace(provider=("openai", "gpt-4o-mini"),
                                    history=[], saved=None)
        with patch.dict(sys.modules, {"openai": _provider("openai", working)}):
            response = asyncio.run(_load_ask()(42, "Привет", ctx))
        self.assertEqual(response, "Ответ OpenAI")


if __name__ == "__main__":
    unittest.main()
