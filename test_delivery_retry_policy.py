import asyncio
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

import _testkit as K


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


@pytest.mark.parametrize(
    "error",
    [
        TimedOut(),
        BadRequest("invalid request"),
        Forbidden("blocked"),
    ],
)
def test_uncertain_or_rejected_send_is_not_retried(env, monkeypatch, error):
    import bot_poller

    monkeypatch.setattr(
        bot_poller, "_quiet_silent", lambda user_id, escalated=False: False
    )

    class Bot:
        calls = 0

        async def send_message(self, **kwargs):
            self.calls += 1
            raise error

    bot = Bot()
    reminder = SimpleNamespace(id=12, chat_id=123, user_id=123)

    with pytest.raises(type(error)):
        env.loop.run_until_complete(
            bot_poller._send_with_retry(
                bot, reminder, "Тест", None, None
            )
        )

    assert bot.calls == 1


def test_rate_limit_allows_retry(env, monkeypatch):
    import bot_poller

    monkeypatch.setattr(
        bot_poller, "_quiet_silent", lambda user_id, escalated=False: False
    )

    delays = []

    async def fake_sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(bot_poller.asyncio, "sleep", fake_sleep)

    result = SimpleNamespace(message_id=42)

    class Bot:
        calls = 0

        async def send_message(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RetryAfter(1)
            return result

    bot = Bot()
    reminder = SimpleNamespace(id=12, chat_id=123, user_id=123)

    sent = env.loop.run_until_complete(
        bot_poller._send_with_retry(
            bot, reminder, "Тест", None, None
        )
    )

    assert sent is result
    assert bot.calls == 2
    assert len(delays) == 1
    assert delays[0] >= 1
