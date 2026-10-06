"""Доставка напоминаний (bot_poller.poller) — сердце бота — на настоящем приложении в песочнице _testkit.

Каждый вид напоминания: пришло один раз, в нужный чат (тема — только в группе), с кнопками; дальше
правильный следующий срок (или выключено / эскалация). Кнопки на пришедшем напоминании: отложить, завтра,
«Сделано» — и что «Сделано» убирает все повторы. Сбой доставки гостю — владельцу приходит предупреждение.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import _testkit as K

MSK = ZoneInfo("Europe/Moscow")
GROUP, THREAD = -1003710661511, 837


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def _db(env):
    return sqlite3.connect(env.sb.data / "reminders.db")


def _add(env, *, user=K.O, chat=None, text="тест", kind="once", spec=None, interval=None, cron=None, due=-30,
         thread=None, **extra):
    c = _db(env)
    try:
        now = int(time.time())
        cols = {"chat_id": chat if chat is not None else user, "user_id": user, "thread_id": thread, "text": text,
                "kind": kind, "weekday_time_hhmm": spec, "interval_seconds": interval, "cron_expr": cron,
                "next_run_utc_ts": now + due, "enabled": 1, "created_at_utc_ts": now - 3600, "source": "tg"}
        cols.update(extra)
        cur = c.execute(f"INSERT INTO reminders({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                        tuple(cols.values()))
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def _row(env, rid):
    c = _db(env)
    c.row_factory = sqlite3.Row
    try:
        return dict(c.execute("SELECT * FROM reminders WHERE id=?", (rid,)).fetchone())
    finally:
        c.close()


def _one_cycle(env, monkeypatch):
    """Один проход поллера: обработать всё, что пора, и остановиться на ожидании."""
    import bot_poller
    from config import PollerWake

    async def stop(self, token, timeout):
        raise asyncio.CancelledError
    monkeypatch.setattr(PollerWake, "wait", stop)
    env.fb.sent.clear()
    with pytest.raises(asyncio.CancelledError):
        env.loop.run_until_complete(bot_poller.poller(env.app))
    return list(env.fb.sent)


def _to(sent, chat):
    return [(n, k) for n, k in sent if str(k.get("chat_id")) == str(chat)]


def test_every_kind_delivered_once_and_rescheduled(env, monkeypatch):
    from utils import encode_weekly_spec, encode_monthly_spec, encode_yearly_spec, encode_multi_weekly_spec
    c = _db(env)                       # эскалацию владельца выключаем — проверяем расписание (её — отдельным тестом)
    c.execute("INSERT INTO user_settings(user_id, timezone, escalate_every) VALUES(?, 'Europe/Moscow', 0)", (K.O,))
    c.commit()
    c.close()
    ids = {
        "once": _add(env, text="разовое"),
        "every": _add(env, kind="every", interval=3600, text="каждый час"),
        "weekdays": _add(env, kind="weekdays", spec="09:00", text="будни"),
        "weekly": _add(env, kind="weekly", spec=encode_weekly_spec(2, "10:30"), text="по средам"),
        "monthly": _add(env, kind="monthly", spec=encode_monthly_spec(15, "08:00"), text="15-го"),
        "yearly": _add(env, kind="yearly", spec=encode_yearly_spec(3, 8, "09:00"), text="8 марта"),
        "multi": _add(env, kind="multi_weekly", spec=encode_multi_weekly_spec([0, 4], "19:00"), text="пн и пт"),
        "cron": _add(env, kind="cron", cron="0 9 * * 1", text="крон"),
        "group": _add(env, chat=GROUP, thread=THREAD, text="в тему группы"),
        "guest": _add(env, user=K.X, text="гостю"),
        "future": _add(env, text="ещё рано", due=3600),
        "off": _add(env, text="выключено", enabled=0),
    }
    sent = _one_cycle(env, monkeypatch)
    texts = [str(k.get("text")) for _, k in sent]
    for name in ("once", "every", "weekdays", "weekly", "monthly", "yearly", "multi", "cron", "group", "guest"):
        assert sum(1 for t in texts if t.endswith(_row(env, ids[name])["text"])) == 1, (name, texts)
    assert not any("ещё рано" in t or "выключено" in t for t in texts)
    # чат и тема
    g = [k for n, k in sent if "в тему группы" in str(k.get("text"))][0]
    assert g["chat_id"] == GROUP and g.get("message_thread_id") == THREAD
    p = [k for n, k in sent if str(k.get("text")) == "разовое"][0]
    assert p["chat_id"] == K.O and p.get("message_thread_id") is None          # в личке тему не передаём
    assert [k for n, k in sent if "гостю" in str(k.get("text"))][0]["chat_id"] == K.X
    # у каждого — кнопки «отложить» и «Сделано»
    assert all("dismiss:" in str(k.get("reply_markup")) for n, k in sent if n == "send_message")
    # следующий срок
    now = time.time()
    assert _row(env, ids["once"])["enabled"] == 0                                     # разовое без эскалации — всё
    r = _row(env, ids["guest"])                                                       # у гостя эскалация по умолчанию
    assert r["enabled"] == 1 and r["escalate_count"] == 1 and 500 < r["next_run_utc_ts"] - now < 700
    assert _row(env, ids["every"])["next_run_utc_ts"] - now > 9 * 365 * 86400      # ждёт «Сделано»
    for name, check in (("weekly", lambda d: d.weekday() == 2 and (d.hour, d.minute) == (10, 30)),
                        ("monthly", lambda d: d.day == 15 and d.hour == 8),
                        ("yearly", lambda d: (d.month, d.day, d.hour) == (3, 8, 9)),
                        ("multi", lambda d: d.weekday() in (0, 4) and d.hour == 19),
                        ("weekdays", lambda d: d.weekday() < 5 and d.hour == 9),
                        ("cron", lambda d: d.weekday() == 0 and d.hour == 9)):
        rr = _row(env, ids[name])
        d = datetime.fromtimestamp(rr["next_run_utc_ts"], MSK)
        assert rr["enabled"] == 1 and rr["next_run_utc_ts"] > now and check(d), (name, d)
    # номера сообщений запомнены — «Сделано» уберёт все повторы
    c = _db(env)
    assert c.execute("SELECT COUNT(*) FROM rem_msgs").fetchone()[0] >= 10
    c.close()
    # второй проход: ничего не дублируется
    sent2 = _one_cycle(env, monkeypatch)
    assert not [k for n, k in sent2 if n == "send_message"], sent2


def test_escalation_and_disable(env, monkeypatch):
    c = _db(env)
    c.execute("INSERT INTO user_settings(user_id, timezone, escalate_every) VALUES(?, 'Europe/Moscow', 0)", (K.X,))
    c.commit()
    c.close()
    a = _add(env, text="второй раз", escalate_count=2)
    b = _add(env, user=K.X, text="у гостя эскалация выключена")
    sent = _one_cycle(env, monkeypatch)
    assert any(str(k.get("text")) == "⚠️ Повторно (2): второй раз" for _, k in sent)
    assert _row(env, a)["escalate_count"] == 3
    assert _row(env, b)["enabled"] == 0                                             # разовое без эскалации — выключено


def test_recurring_escalates_then_follows_schedule(env, monkeypatch):
    from bot_poller import RECUR_ESCALATE_MAX
    from utils import encode_weekly_spec
    a = _add(env, kind="weekly", spec=encode_weekly_spec(2, "10:30"), text="повторяется")
    b = _add(env, kind="weekly", spec=encode_weekly_spec(2, "10:30"), text="хватит повторов",
             escalate_count=RECUR_ESCALATE_MAX)
    _one_cycle(env, monkeypatch)
    now = time.time()
    ra, rb = _row(env, a), _row(env, b)
    assert ra["escalate_count"] == 1 and 500 < ra["next_run_utc_ts"] - now < 700
    d = datetime.fromtimestamp(rb["next_run_utc_ts"], MSK)
    assert rb["escalate_count"] == 0 and d.weekday() == 2 and (d.hour, d.minute) == (10, 30)


def test_attachments_and_checklist(env, monkeypatch):
    import json
    ph = _add(env, text="с фото", attachment_file_id="AgACphoto", attachment_type="photo")
    doc = _add(env, text="с документом", attachment_file_id="BQACdoc", attachment_type="document")
    cl = _add(env, text="чек-лист", checklist=json.dumps([{"t": "хлеб", "d": False}, {"t": "молоко", "d": True}],
                                                          ensure_ascii=False))
    sent = _one_cycle(env, monkeypatch)
    names = {n for n, _ in sent}
    assert {"send_photo", "send_document"} <= names
    assert [k for n, k in sent if n == "send_photo"][0]["photo"] == "AgACphoto"
    kb = str([k for n, k in sent if str(k.get("text", "")).endswith("чек-лист")][0].get("reply_markup"))
    assert "хлеб" in kb or "cl" in kb
    for rid in (ph, doc, cl):
        assert _row(env, rid)["escalate_count"] == 1


def test_failed_delivery_to_guest_alerts_owner(env, monkeypatch):
    from telegram.error import Forbidden
    _add(env, user=K.X, text="гостю, который заблокировал бота")
    orig = env.fb.__getattr__("send_message")

    async def send(*a, **k):
        if k.get("chat_id") == K.X:
            raise Forbidden("bot was blocked by the user")
        return await orig(*a, **k)
    env.fb.send_message = send
    sent = _one_cycle(env, monkeypatch)
    alert = [k for n, k in sent if k.get("chat_id") == K.O and "Не доставлено" in str(k.get("text"))]
    assert alert and "Forbidden" in alert[0]["text"]


def test_buttons_on_delivered_reminder(env, monkeypatch):
    once = _add(env, text="нажми кнопки")
    every = _add(env, kind="every", interval=7200, text="интервал")
    sent = _one_cycle(env, monkeypatch)
    kb = {d for d, _ in K.keyboards(sent)}
    assert f"snooze:{once}:300" in kb and f"dismiss:{once}" in kb and f"snooze_tomorrow:{once}:9" in kb
    now = time.time()
    e, _ = env.press(K.O, f"snooze:{once}:900", "⏰ нажми кнопки")
    assert not e and 800 < _row(env, once)["next_run_utc_ts"] - now < 1000 and _row(env, once)["enabled"] == 1
    e, _ = env.press(K.O, f"snooze_tomorrow:{once}:9", "⏰ нажми кнопки")
    d = datetime.fromtimestamp(_row(env, once)["next_run_utc_ts"], MSK)
    assert not e and d.date() == (datetime.now(MSK) + timedelta(days=1)).date() and d.hour == 9
    # «Сделано»: разовое — выключено, все копии сообщения удалены
    c = _db(env)
    c.execute("INSERT INTO rem_msgs(rem_id, chat_id, msg_id, ts) VALUES(?,?,?,?)", (once, K.O, 77777, int(now)))
    c.commit()
    c.close()
    e, sent = env.press(K.O, f"dismiss:{once}", "⏰ нажми кнопки")
    assert not e and _row(env, once)["enabled"] == 0
    assert any(n == "delete_message" and k.get("message_id") == 77777 for n, k in sent), sent
    # интервальное: «Сделано» ставит следующий раз через интервал
    e, _ = env.press(K.O, f"dismiss:{every}", "⏰ интервал")
    assert not e and 7000 < _row(env, every)["next_run_utc_ts"] - time.time() < 7400
    # чужой не может отложить или закрыть напоминание владельца
    before = _row(env, every)
    for uid in (K.X, K.Z):
        for d in (f"dismiss:{every}", f"snooze:{every}:300", f"snooze_tomorrow:{every}:9"):
            env.press(uid, d, "⏰ интервал")
    assert _row(env, every) == before
