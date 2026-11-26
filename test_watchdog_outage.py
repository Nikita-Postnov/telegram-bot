"""Regression tests: a dead Telegram proxy must not trigger restart loops.

No real Telegram calls, proxy connections, user data, or delivery writes.
"""
import asyncio
import sys
import time
from types import SimpleNamespace

import httpx
from telegram.error import TimedOut

import watchdog_addon as wd


class Bot:
    def __init__(self, *, fails=True):
        self.calls = 0
        self.fails = fails

    async def get_me(self):
        self.calls += 1
        if self.fails:
            raise TimedOut()
        return SimpleNamespace(id=1)


def _prepare(monkeypatch):
    monkeypatch.setattr(wd, "_last_update_ts", time.time() - 1200)
    monkeypatch.setattr(wd, "_consecutive_fails", wd.FAIL_THRESHOLD - 1)
    exits = []
    monkeypatch.setattr(wd.os, "_exit", lambda code: exits.append(code))

    async def no_wait(seconds):
        pass

    monkeypatch.setattr(wd.asyncio, "sleep", no_wait)
    return exits


def test_network_outage_keeps_process_and_avoids_restart(monkeypatch):
    exits = _prepare(monkeypatch)
    bot = Bot()

    async def offline():
        return False

    monkeypatch.setattr(wd, "_telegram_route_reachable", offline)
    asyncio.run(wd._watchdog_tick(SimpleNamespace(
        application=SimpleNamespace(bot=bot)
    )))
    assert bot.calls == 2
    assert exits == []
    assert wd._consecutive_fails == 0


def test_healthy_proxy_but_broken_bot_client_still_restarts(monkeypatch):
    exits = _prepare(monkeypatch)
    bot = Bot()

    async def reachable():
        return True

    monkeypatch.setattr(wd, "_telegram_route_reachable", reachable)
    asyncio.run(wd._watchdog_tick(SimpleNamespace(
        application=SimpleNamespace(bot=bot)
    )))
    assert bot.calls == 2
    assert exits == [1]


def test_recovered_getme_does_not_probe_or_restart(monkeypatch):
    exits = _prepare(monkeypatch)
    bot = Bot(fails=False)

    async def forbidden_probe():
        raise AssertionError("Do not probe when getMe works")

    monkeypatch.setattr(wd, "_telegram_route_reachable", forbidden_probe)
    asyncio.run(wd._watchdog_tick(SimpleNamespace(
        application=SimpleNamespace(bot=bot)
    )))
    assert bot.calls == 1
    assert exits == []
    assert wd._consecutive_fails == 0


def test_recent_update_does_not_touch_network(monkeypatch):
    exits = _prepare(monkeypatch)
    monkeypatch.setattr(wd, "_last_update_ts", time.time())
    bot = Bot()
    asyncio.run(wd._watchdog_tick(SimpleNamespace(
        application=SimpleNamespace(bot=bot)
    )))
    assert bot.calls == 0
    assert exits == []
    assert wd._consecutive_fails == 0


def test_independent_route_probe_uses_configured_proxy_without_token(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "proxy_config",
        SimpleNamespace(PROXY_URL="socks5h://127.0.0.1:1081"),
    )
    seen = {}

    class Client:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url):
            seen["url"] = url
            return SimpleNamespace(status_code=302)

    monkeypatch.setattr(wd.httpx, "AsyncClient", Client)
    assert asyncio.run(wd._telegram_route_reachable()) is True
    assert seen["proxy"] == "socks5h://127.0.0.1:1081"
    assert seen["trust_env"] is False
    assert seen["follow_redirects"] is False
    assert seen["url"] == "https://api.telegram.org/"
    assert "bot" not in seen["url"]


def test_route_probe_catches_network_exception(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "proxy_config",
        SimpleNamespace(PROXY_URL="socks5h://127.0.0.1:1081"),
    )

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url):
            raise httpx.ConnectTimeout("proxy unavailable")

    monkeypatch.setattr(wd.httpx, "AsyncClient", Client)
    assert asyncio.run(wd._telegram_route_reachable()) is False
