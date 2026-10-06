"""Кнопки, обычные сообщения и вложения — через НАСТОЯЩЕЕ приложение бота в песочнице _testkit.

  • кнопки: всё, что бот сам показал на командах и сообщениях, нажимается владельцем (и дальше — кнопки,
    которые появились после нажатия, до 3 уровней) — без падений и без ответов, которые Telegram отверг бы;
  • те же кнопки жмут гость и посторонний: данных владельца не видят и не меняют, сервер не трогают;
  • кнопки из старых сообщений (другой формат, нет состояния после рестарта) — человеку отвечают «устарела»;
  • текст, ответы на сообщения бота, голос, фото, документы, место, контакт — от всех трёх.
"""
from __future__ import annotations

import glob
import os
import re
import sqlite3

import pytest

import _testkit as K

TEXTS = ["привет", "1", "напомни завтра в 9 позвонить маме", "через 10 минут чай", "купить молоко и хлеб",
         "найди заметку", "заметка: идея для проекта", "задача: починить кран", "такси 450", "погода",
         "https://example.com/статья", "что у меня сегодня", "/неизвестная_команда", "  ", "😀",
         "a" * 5000, "<b>не тег</b> & _snake_case_ *звезда", "удали напоминание 1", "отмена", "да", "нет"]
MEDIA = ["voice", "audio", "photo", "document", "pdf", "location", "contact", "video", "video_note"]


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    e = K.BotEnv(tmp_path_factory.mktemp("botenv2"))
    yield e
    e.close()


def _fmt(errs):
    return "\n".join(f"  {k}: {v[0]} (×{len(v)})" for k, v in sorted(errs.items())[:60])


def _err(store, key, errors):
    for x in errors:
        store.setdefault(key, []).append(f"{type(x).__name__}: {x}"[:200])


def _owner_secret_count(sb):
    """Сколько записей владельца в данных — гость/посторонний не должны это менять."""
    n = 0
    for p in sb.data.rglob("*.json"):
        n += p.read_text(encoding="utf-8", errors="replace").count(K.OWNER_SECRET)
    c = sqlite3.connect(sb.data / "reminders.db")
    try:
        n += c.execute("SELECT COUNT(*) FROM reminders WHERE text LIKE ?", (f"%{K.OWNER_SECRET}%",)).fetchone()[0]
    finally:
        c.close()
    return n


@pytest.fixture(scope="module")
def owner_buttons(env):
    """Кнопки, которые бот показал владельцу на командах и сообщениях: [(callback_data, текст сообщения)]."""
    seen = {}
    for c in env.cmds:
        for a in ("", " 1", " завтра в 9 тест"):
            _, sent = env.run(K.O, "/" + c + a)
            for d, t in K.keyboards(sent):
                seen.setdefault(d, t)
    for t in TEXTS:
        _, sent = env.say(K.O, t)
        for d, tt in K.keyboards(sent):
            seen.setdefault(d, tt)
    return seen


def test_owner_presses_every_button(env, owner_buttons):
    errs, bad0 = {}, len(env.fb.bad)
    seen = dict(owner_buttons)
    frontier, depth, pressed = list(seen.items()), 0, 0
    while frontier and depth < 3 and pressed < 3000:
        nxt = []
        for d, t in frontier:
            e, sent = env.press(K.O, d, t)
            pressed += 1
            _err(errs, d, e)
            for d2, t2 in K.keyboards(sent):
                if d2 not in seen:
                    seen[d2] = t2
                    nxt.append((d2, t2))
        frontier, depth = nxt, depth + 1
    assert pressed >= 100, pressed
    assert not errs, f"кнопки падают ({pressed} нажатий):\n" + _fmt(errs)
    assert env.fb.bad[bad0:] == [], f"Telegram отверг бы: {env.fb.bad[bad0:][:5]}"


def test_guest_and_stranger_press_owner_buttons(env, owner_buttons):
    sb = env.sb
    before = _owner_secret_count(sb)
    snap = K.snapshot(sb)
    procs0 = len(sb.procs)
    errs, leaks = {}, {}
    for d, t in owner_buttons.items():
        if d.startswith(("restart", "help_page")):
            continue
        for uid in (K.Z, K.X):
            e, sent = env.press(uid, d, t)
            _err(errs, f"{uid}:{d}", e)
            if K.OWNER_SECRET in K.sent_texts(sent):
                leaks.setdefault(f"{uid}:{d}", []).append(K.sent_texts(sent)[:160])
        if uid == K.Z:
            pass
    assert not leaks, "чужим ушли данные владельца:\n" + _fmt(leaks)
    assert not errs, "кнопки владельца у чужих падают:\n" + _fmt(errs)
    assert _owner_secret_count(sb) == before, "гость/посторонний изменили данные владельца кнопками"
    assert not K.mutating(sb.procs[procs0:]), K.mutating(sb.procs[procs0:])[:5]
    # посторонний не должен менять вообще ничего: проверяем отдельно, только его нажатия
    snap = K.snapshot(sb)
    for d, t in owner_buttons.items():
        env.press(K.Z, d, t)
    after = K.snapshot(sb)
    assert {k for k in snap if snap[k] != after.get(k)} == set(), "посторонний изменил данные кнопками"


def _code_literals():
    """Префиксы callback_data из кода (startswith / pattern / callback_data=f"…:")."""
    out = set()
    here = os.path.dirname(os.path.abspath(__file__))
    for f in glob.glob(os.path.join(here, "*.py")):
        b = os.path.basename(f)
        if b.startswith(("test_", "_testkit")):
            continue
        s = open(f, encoding="utf-8").read()
        for m in re.finditer(r'(?:data|cb|q\.data|query\.data|d)\s*(?:\.startswith\(\s*|==\s*)\(?\s*["\']([\w\-:|]{2,40})["\']', s):
            out.add(m.group(1))
        for m in re.finditer(r'pattern\s*=\s*r?["\']\^([\w\-:|]{2,40})', s):
            out.add(m.group(1))
        for m in re.finditer(r'callback_data\s*=\s*f?["\']([\w\-]{2,30}[:|_])', s):
            out.add(m.group(1))
    return sorted(out)


def test_stale_and_foreign_buttons(env):
    """Кнопки из старых сообщений: любые данные с известными префиксами. Допустимы только «устаревшие»
    ошибки (их глобальный обработчик превращает в ответ «кнопка устарела»), остальное — баг."""
    from bot_poller import _STALE_BUTTON_ERRORS
    lits = _code_literals()
    assert len(lits) > 50, lits
    errs = {}
    for L in lits:
        datas = [L + "1", L + "999", L + "abc", L + "1:1", L] if L.endswith((":", "|", "_")) else [L, L + ":1"]
        for d in datas:
            for uid in (K.O, K.X, K.Z):
                e, _ = env.press(uid, d)
                bad = [x for x in e if not isinstance(x, _STALE_BUTTON_ERRORS)]
                _err(errs, f"{uid}:{d}", bad)
    assert not errs, "кнопки со старыми/чужими данными:\n" + _fmt(errs)


def test_stale_button_gets_answer():
    """Глобальный обработчик ошибок отвечает на нажатие устаревшей кнопки, а не оставляет часики."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import bot_poller
    q = SimpleNamespace(answer=AsyncMock())
    ctx = SimpleNamespace(error=KeyError("filled"), bot=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(bot_poller.on_error(SimpleNamespace(callback_query=q), ctx))
    assert "устарела" in q.answer.call_args[0][0]
    ctx.bot.send_message.assert_awaited()                 # владельцу отчёт всё равно уходит


def test_messages_and_media_from_everyone(env):
    sb = env.sb
    errs, leaks = {}, {}
    bad0 = len(env.fb.bad)
    before = _owner_secret_count(sb)
    for uid in (K.O, K.X, K.Z):
        for t in TEXTS:
            e, sent = env.say(uid, t)
            _err(errs, f"{uid}:{t[:30]}", e)
            if uid != K.O and K.OWNER_SECRET in K.sent_texts(sent):
                leaks.setdefault(f"{uid}:{t[:30]}", []).append(K.sent_texts(sent)[:160])
        for kind in MEDIA:
            for cap in (None, "напомни завтра в 10 тест"):
                e, sent = env.say(uid, cap, kind=kind)
                _err(errs, f"{uid}:{kind}:{cap}", e)
                if uid != K.O and K.OWNER_SECRET in K.sent_texts(sent):
                    leaks.setdefault(f"{uid}:{kind}", []).append(K.sent_texts(sent)[:160])
        # ответ на сообщение бота (карточка напоминания, заметки) — текстом и голосом
        for rt in ("⏰ Напоминание #1: " + K.OWNER_SECRET, "📝 Заметка #1", "🗂 Список"):
            for t, kind in (("перенеси на завтра", None), ("удалить", None), (None, "voice")):
                e, sent = env.say(uid, t, kind=kind, reply_to=(1, rt))
                _err(errs, f"{uid}:reply:{rt[:15]}:{t}", e)
    assert not leaks, "чужим ушли данные владельца:\n" + _fmt(leaks)
    assert not errs, "сообщения/вложения падают:\n" + _fmt(errs)
    assert env.fb.bad[bad0:] == [], f"Telegram отверг бы: {env.fb.bad[bad0:][:5]}"
    assert _owner_secret_count(sb) >= before - 0                       # гость/посторонний не удалили чужое


def test_messages_in_group_topic(env):
    errs = {}
    for t in TEXTS[:12]:
        e, _ = env.say(K.O, t, chat_id=-1003710661511, chat_type="supergroup", thread_id=837)
        _err(errs, t[:30], e)
    for kind in ("voice", "photo", "document", "location"):
        e, _ = env.say(K.O, None, kind=kind, chat_id=-1003710661511, chat_type="supergroup", thread_id=837)
        _err(errs, kind, e)
    assert not errs, _fmt(errs)


INLINE = ["", "?", "курс", "курс usd", "погода", "погода Москва", "+", "+купить молоко", "gpt что такое тест",
          "заметка", K.OWNER_SECRET[:8], "1", "напомни", "a" * 300, "<b>"]


def test_inline_queries_from_everyone(env):
    """@бот в любом чате: у владельца — подсказки и поиск; гость и посторонний данных владельца не получают."""
    errs, leaks, answered = {}, {}, 0
    for uid in (K.O, K.X, K.Z):
        for q in INLINE:
            e, sent = env.inline(uid, q)
            _err(errs, f"{uid}:{q[:20]}", e)
            answered += any(n == "answer_inline_query" for n, _ in sent)
            if uid != K.O and K.OWNER_SECRET in K.sent_texts(sent):
                leaks.setdefault(f"{uid}:{q[:20]}", []).append(K.sent_texts(sent)[:160])
    assert not errs, "инлайн падает:\n" + _fmt(errs)
    assert not leaks, "чужим в инлайне — данные владельца:\n" + _fmt(leaks)
    assert answered >= len(INLINE)                     # владельцу отвечает на каждый запрос
