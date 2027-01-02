"""Напоминания от создания до управления — через настоящее приложение в песочнице _testkit.

/rem, /rem_every, /rem_weekdays, /rem_cron и «напомни …» обычным текстом создают запись с правильным видом и
временем (по Москве); /list показывает только свои; /pause, /resume, /del, /edit, /clone меняют только свои.
"""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import _testkit as K

MSK = ZoneInfo("Europe/Moscow")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    e = K.BotEnv(tmp_path_factory.mktemp("remflows"))
    yield e
    e.close()


def _rows(env, uid=K.O):
    c = sqlite3.connect(env.sb.data / "reminders.db")
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute("SELECT * FROM reminders WHERE user_id=? ORDER BY id", (uid,))]
    finally:
        c.close()


def _new(env, text, uid=K.O):
    before = {r["id"] for r in _rows(env, uid)}
    e, sent = env.run(uid, text) if text.startswith("/") else env.say(uid, text)
    assert not e, (text, e)
    new = [r for r in _rows(env, uid) if r["id"] not in before]
    return new, sent


def _local(ts):
    return datetime.fromtimestamp(ts, MSK)


@pytest.mark.parametrize("cmd,check", [
    ("/rem через 10 минут чай", lambda r, now: r["kind"] == "once" and 540 < r["next_run_utc_ts"] - now < 660),
    ("/rem через 2 часа созвон", lambda r, now: r["kind"] == "once" and 7100 < r["next_run_utc_ts"] - now < 7300),
    ("/rem завтра в 9 позвонить маме",
     lambda r, now: r["kind"] == "once" and _local(r["next_run_utc_ts"]).date() == (datetime.now(MSK) + timedelta(days=1)).date()
     and _local(r["next_run_utc_ts"]).hour == 9),
    ("/rem через неделю отчёт", lambda r, now: r["kind"] == "once" and 6.9 * 86400 < r["next_run_utc_ts"] - now < 7.1 * 86400),
    ("/rem_every 2 hours попить воды", lambda r, now: r["kind"] == "every" and r["interval_seconds"] == 7200),
    ("/rem_every 30 minutes размяться", lambda r, now: r["kind"] == "every" and r["interval_seconds"] == 1800),
    ("/rem_weekdays 09:30 планёрка", lambda r, now: r["kind"] == "weekdays" and r["weekday_time_hhmm"] == "09:30"),
    ("/rem_cron 0 9 * * 1 отчёт по понедельникам", lambda r, now: r["kind"] == "cron" and r["cron_expr"] == "0 9 * * 1"
     and _local(r["next_run_utc_ts"]).weekday() == 0),
])
def test_create_by_command(env, cmd, check):
    new, sent = _new(env, cmd)
    assert len(new) == 1, (cmd, new, K.sent_texts(sent)[:300])
    r = new[0]
    assert r["enabled"] == 1 and r["chat_id"] == K.O and r["text"]
    assert check(r, time.time()), (cmd, r)
    assert sent, "бот подтвердил создание"


def test_create_by_plain_text(env):
    new, sent = _new(env, "напомни завтра в 10 купить хлеб")
    assert len(new) == 1 and new[0]["kind"] == "once" and "хлеб" in new[0]["text"]
    assert _local(new[0]["next_run_utc_ts"]).hour == 10


def test_bad_input_creates_nothing(env, monkeypatch):
    # ИИ не разобрал ввод — бот ничего не создаёт и подсказывает. (Без подмены итог зависел от часов:
    # по инструкции ИИ «нет времени → 09:00», а это в будущем только до 9 утра.)
    import rem_handlers

    async def ai_fail(*a, **k):
        raise ValueError("не понял")
    monkeypatch.setattr(rem_handlers, "_ai_parse_reminder", ai_fail)
    monkeypatch.setattr(rem_handlers, "_ai_parse_recurring", ai_fail)
    for cmd in ("/rem", "/rem абракадабра без времени", "/rem_every", "/rem_every 0 minutes x", "/rem_cron 99 99 * * * x",
                "/rem_weekdays 25:99 x"):
        new, sent = _new(env, cmd)
        assert new == [], (cmd, new)
        assert sent, f"{cmd}: бот промолчал вместо подсказки"


def test_list_pause_resume_delete_only_own(env):
    mine, _ = _new(env, "/rem через 3 часа МОЁДЕЛО")
    guest_new, _ = _new(env, "/rem через 3 часа дело гостя", uid=K.X)
    rid, gid = mine[0]["id"], guest_new[0]["id"]
    e, sent = env.run(K.O, "/list")
    assert not e and "МОЁДЕЛО" in K.sent_texts(sent)
    e, sent = env.run(K.X, "/list")
    assert "МОЁДЕЛО" not in K.sent_texts(sent) and K.OWNER_SECRET not in K.sent_texts(sent)
    # гость пытается управлять напоминанием владельца по номеру — ничего не меняется
    for cmd in (f"/pause {rid}", f"/del {rid}", f"/edit {rid} завтра в 5", f"/clone {rid}", f"/info {rid}"):
        e, sent = env.run(K.X, cmd)
        assert not e and "МОЁДЕЛО" not in K.sent_texts(sent)
    assert [r for r in _rows(env) if r["id"] == rid][0]["enabled"] == 1
    assert len([r for r in _rows(env) if "МОЁДЕЛО" in r["text"]]) == 1
    # свои — можно (по номеру из /list владельца)
    env.run(K.X, f"/del {gid}")
    assert not [r for r in _rows(env, K.X) if r["id"] == gid and r["enabled"] == 1]


def test_create_day_month_year(env):
    target = (datetime.now(MSK) + timedelta(days=14)).replace(hour=9, minute=0, second=0, microsecond=0)
    new, _ = _new(env, "/rem " + target.strftime("%d-%m-%Y %H:%M") + " Новый формат")
    assert len(new) == 1
    assert new[0]["next_run_utc_ts"] == int(target.timestamp())
    assert new[0]["text"].removeprefix("Напоминаю: ") == "Новый формат"


def test_edit_date_button_and_command_use_day_month_year(env):
    new, _ = _new(env, "/rem через 3 часа Перенос тест")
    rid = new[0]["id"]
    def record():
        return next(r for r in _rows(env) if r["id"] == rid)

    target = (datetime.now(MSK) + timedelta(days=14)).replace(hour=9, minute=0, second=0, microsecond=0)
    display = target.strftime("%d-%m-%Y %H:%M")
    errors, sent = env.press(K.O, f"edittime:{rid}")
    assert not errors and "01-04-2026 09:00" in K.sent_texts(sent)
    errors, sent = env.say(K.O, display)
    assert not errors and display in K.sent_texts(sent)
    assert record()["next_run_utc_ts"] == int(target.timestamp())
    assert record()["text"] == new[0]["text"]

    # A bad date cannot change the saved reminder.
    env.press(K.O, f"edittime:{rid}")
    errors, sent = env.say(K.O, "31-02-2027 09:00")
    assert not errors and "Не удалось распознать" in K.sent_texts(sent)
    assert record()["next_run_utc_ts"] == int(target.timestamp())

    # Old ISO syntax and direct /edit command remain compatible.
    later = target + timedelta(days=1)
    errors, sent = env.run(K.O, f"/edit {rid} " + later.strftime("%Y-%m-%d %H:%M"))
    assert not errors and later.strftime("%d-%m-%Y %H:%M") in K.sent_texts(sent)
    assert record()["next_run_utc_ts"] == int(later.timestamp())
    errors, sent = env.run(K.O, f"/edit {rid} " + display)
    assert not errors and display in K.sent_texts(sent)
    assert record()["next_run_utc_ts"] == int(target.timestamp())


def test_timezone_change_affects_new_reminders(env):
    e, sent = env.run(K.O, "/tz Asia/Yekaterinburg")
    assert not e and sent
    new, _ = _new(env, "/rem завтра в 9 по екатеринбургу")
    d = datetime.fromtimestamp(new[0]["next_run_utc_ts"], ZoneInfo("Asia/Yekaterinburg"))
    assert d.hour == 9, d
    env.run(K.O, "/tz Europe/Moscow")


def test_empty_rem_never_goes_to_ai(env, monkeypatch):
    """Пустая /rem — подсказка, без ИИ (раньше после полуночи ИИ «придумывал» 09:00 и создавал напоминание)."""
    import rem_handlers
    called = []

    async def ai(*a, **k):
        called.append(a)
        raise AssertionError("ИИ не должен вызываться")
    monkeypatch.setattr(rem_handlers, "_ai_parse_reminder", ai)
    new, sent = _new(env, "/rem")
    assert new == [] and called == [] and "Распознаю" not in K.sent_texts(sent) and sent
