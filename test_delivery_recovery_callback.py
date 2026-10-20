import sqlite3
from types import SimpleNamespace

import pytest
import _testkit as K
import delivery_recovery_addon as addon
from test_delivery_recovery_queue import prepare


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def run(env, coro):
    return env.loop.run_until_complete(coro)


class Query:
    def __init__(self, user_id, data, chat_id=None):
        if chat_id is None:
            chat_id = user_id
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = SimpleNamespace(
            chat=SimpleNamespace(
                id=chat_id,
                type="private" if chat_id > 0 else "supergroup",
            )
        )
        self.text = None
        self.markup = None
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)

    async def edit_message_text(self, text, **kwargs):
        self.text = text
        self.markup = kwargs.get("reply_markup")


def invoke(env, user_id, data, chat_id=None):
    q = Query(user_id, data, chat_id)
    update = SimpleNamespace(
        callback_query=q,
        effective_user=SimpleNamespace(id=user_id),
    )
    ctx = SimpleNamespace(application=env.app)
    run(env, addon.on_callback(update, ctx))
    return q


def recoveries(env, rid):
    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        return conn.execute(
            "SELECT state FROM reminder_delivery_recovery "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchall()


def test_warning_does_not_create_request(env):
    rid, due, _ = prepare(env, K.O)

    q = invoke(env, K.O, f"dlv:warn:{rid}:{due}")

    assert "дубликату" in q.text
    assert q.markup is not None
    assert (
        q.markup.inline_keyboard[0][0].callback_data
        == f"dlv:confirm:{rid}:{due}"
    )
    assert recoveries(env, rid) == []


def test_confirmation_creates_one_request(env):
    rid, due, _ = prepare(env, K.O)

    first = invoke(
        env, K.O, f"dlv:confirm:{rid}:{due}"
    )
    second = invoke(
        env, K.O, f"dlv:confirm:{rid}:{due}"
    )

    assert "зарегистрирован" in first.text
    assert "уже зарегистрирован" in second.text
    assert recoveries(env, rid) == [("pending",)]

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        actual = conn.execute(
            "SELECT next_run_utc_ts FROM reminders WHERE id=?",
            (rid,),
        ).fetchone()[0]
    assert actual == due


def test_foreign_user_cannot_confirm(env):
    rid, due, _ = prepare(env, K.O)

    q = invoke(env, K.X, f"dlv:confirm:{rid}:{due}")

    assert "Дополнительная попытка не создана" in q.text
    assert recoveries(env, rid) == []
    assert recoveries(env, rid) == []


def test_group_cannot_confirm(env):
    rid, due, _ = prepare(env, K.O)

    q = invoke(
        env, K.O, f"dlv:confirm:{rid}:{due}",
        chat_id=-100123456789,
    )

    assert q.answers
    assert recoveries(env, rid) == []


def test_changed_schedule_cannot_confirm(env):
    rid, due, now = prepare(env, K.O)

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        conn.execute(
            "UPDATE reminders SET next_run_utc_ts=? "
            "WHERE id=?",
            (now + 3600, rid),
        )

    q = invoke(
        env, K.O, f"dlv:confirm:{rid}:{due}"
    )

    assert "Дополнительная попытка не создана" in q.text
    assert recoveries(env, rid) == []
    assert recoveries(env, rid) == []
