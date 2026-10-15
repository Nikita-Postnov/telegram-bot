"""Все команды бота через НАСТОЯЩЕЕ приложение (барьер доступа → обработчики → ответ), в песочнице _testkit:
данные — подготовленный набор во временной папке, сети и процессов нет, Telegram подменён.

Что проверяется:
  • владелец: каждая из ~215 команд с разными аргументами — без падений, и на каждую есть ответ;
  • гость (зарегистрированный пользователь): ни одна команда не показывает данные владельца;
  • посторонний: ни данных владельца, ни данных гостя, ничего не меняется, сервер не трогается;
  • команды в группе (тема владельца) — без падений;
  • после всех команд данные целы: doctor не находит критичных проблем, вне Data ничего не записано.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

import _testkit as K

OWNER_ARGS = ["", " 1", " 2 тест", " тест", " -1", " завтра в 9 тест", " " + "дом " * 120, " http://example.com"]
GUEST_ARGS = ["", " 1", " 2 тест", " тест"]
STRANGER_ARGS = ["", " 1"]


@pytest.fixture(scope="module")
def bot_env(tmp_path_factory):
    env = K.BotEnv(tmp_path_factory.mktemp("botenv"))
    yield env
    env.close()


def _fmt(errs):
    return "\n".join(f"  {k}: {v[0]} (×{len(v)})" for k, v in sorted(errs.items())[:60])


_texts = K.sent_texts
_snapshot = K.snapshot


def test_app_builds_without_setup_errors(bot_env):
    assert bot_env.setup_errors == []
    assert len(bot_env.cmds) >= 200, len(bot_env.cmds)


def _expected_id_owner_notice(command, name, payload):
    """Only the documented /id notification may be addressed to the owner."""
    return (
        command == "id"
        and name == "send_message"
        and payload.get("chat_id") == K.O
        and payload.get("parse_mode") == "HTML"
        and payload.get("text") == (
            "👤 Пользователь запросил /id:\n"
            "Имя: Чужой\n"
            "Username: @stranger\n"
            f"ID: <code>{K.Z}</code>"
        )
    )


def test_only_exact_id_owner_notification_is_exempt():
    notice = {
        "chat_id": K.O,
        "parse_mode": "HTML",
        "text": (
            "👤 Пользователь запросил /id:\n"
            "Имя: Чужой\n"
            "Username: @stranger\n"
            f"ID: <code>{K.Z}</code>"
        ),
    }
    assert _expected_id_owner_notice("id", "send_message", notice)
    assert not _expected_id_owner_notice("notes", "send_message", notice)
    assert not _expected_id_owner_notice("id", "send_document", notice)
    assert not _expected_id_owner_notice("id", "send_message", {**notice, "chat_id": K.X})
    assert not _expected_id_owner_notice("id", "send_message", {**notice, "parse_mode": "Markdown"})
    assert not _expected_id_owner_notice("id", "send_message", {**notice, "text": notice["text"] + "\nsecret"})


def test_stranger_gets_nothing_and_changes_nothing(bot_env):
    """Посторонний: ни чужих данных, ни изменений; исключение — строгое уведомление /id владельцу."""
    sb = bot_env.sb
    before = _snapshot(sb)
    procs0 = len(sb.procs)
    errs, leaks, wrong_chat = {}, {}, {}
    for c in bot_env.cmds:
        for a in STRANGER_ARGS:
            e, sent = bot_env.run(K.Z, "/" + c + a)
            for x in e:
                errs.setdefault(f"/{c}{a}", []).append(f"{type(x).__name__}: {x}"[:160])
            t = _texts(sent)
            if K.OWNER_SECRET in t or K.GUEST_TEXT in t:
                leaks.setdefault(f"/{c}{a}", []).append(t[:160])
            expected_id_notices = 0
            for name, k in sent:
                if _expected_id_owner_notice(c, name, k):
                    expected_id_notices += 1
                    continue
                if k.get("chat_id") not in (None, K.Z, str(K.Z)):
                    wrong_chat.setdefault(f"/{c}{a}", []).append(f"{name} → {k.get('chat_id')}")
            if c == "id" and expected_id_notices != 1:
                wrong_chat.setdefault(f"/{c}{a}", []).append(
                    f"/id must notify owner exactly once (got {expected_id_notices})"
                )
    assert not errs, "упали у постороннего:\n" + _fmt(errs)
    assert not leaks, "постороннему ушли чужие данные:\n" + _fmt(leaks)
    assert not wrong_chat, "посторонний вызвал отправку в чужой чат:\n" + _fmt(wrong_chat)
    assert not K.mutating(sb.procs[procs0:]), f"посторонний запустил процессы: {K.mutating(sb.procs[procs0:])[:5]}"
    after = _snapshot(sb)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert not changed, f"посторонний изменил данные: {changed}"


def test_guest_never_sees_owner_data(bot_env):
    """Гость (зарегистрирован): каждая команда — без падений и без данных владельца."""
    sb = bot_env.sb
    procs0 = len(sb.procs)
    errs, leaks = {}, {}
    from access_gate import OWNER_ONLY_COMMANDS
    for c in bot_env.cmds:
        for a in GUEST_ARGS:
            e, sent = bot_env.run(K.X, "/" + c + a)
            for x in e:
                errs.setdefault(f"/{c}{a}", []).append(f"{type(x).__name__}: {x}"[:160])
            if K.OWNER_SECRET in _texts(sent):
                leaks.setdefault(f"/{c}{a}", []).append(_texts(sent)[:200])
    assert not errs, "упали у гостя:\n" + _fmt(errs)
    assert not leaks, "гостю показаны данные владельца:\n" + _fmt(leaks)
    # служебные команды гостю недоступны: системных действий (git, systemctl, рестарт) нет
    assert not K.mutating(sb.procs[procs0:]), f"гость запустил процессы: {K.mutating(sb.procs[procs0:])[:5]}"
    assert OWNER_ONLY_COMMANDS <= set(bot_env.cmds) | {"word"}, OWNER_ONLY_COMMANDS - set(bot_env.cmds)


def test_owner_every_command_with_args(bot_env):
    """Владелец: каждая команда с разными аргументами отрабатывает без исключений и отвечает."""
    errs, silent = {}, []
    bad0 = len(bot_env.fb.bad)
    for c in bot_env.cmds:
        answered = False
        for a in OWNER_ARGS:
            e, sent = bot_env.run(K.O, "/" + c + a)
            for x in e:
                errs.setdefault(f"/{c}{a[:25]}", []).append(f"{type(x).__name__}: {x}"[:200])
            answered = answered or bool(sent)
        if not answered:
            silent.append(c)
    assert not errs, "команды падают:\n" + _fmt(errs)
    assert not silent, f"команды молчат (ни одного ответа): {silent}"
    bad = bot_env.fb.bad[bad0:]
    assert not bad, "ответы, которые Telegram отверг бы (длина, разметка, кнопки):\n" + "\n".join(map(str, bad[:20]))


def test_owner_commands_in_group_topic(bot_env):
    """Те же команды в группе, в теме — как владелец пользуется ботом в своём чате с темами."""
    errs = {}
    for c in bot_env.cmds:
        for a in ("", " 1"):
            e, _ = bot_env.run(K.O, "/" + c + a, chat_id=-1003710661511, chat_type="supergroup", thread_id=837)
            for x in e:
                errs.setdefault(f"/{c}{a}", []).append(f"{type(x).__name__}: {x}"[:160])
    assert not errs, "в группе падают:\n" + _fmt(errs)


def test_data_consistent_after_everything(bot_env):
    """После сотен команд данные в порядке: doctor без критичных проблем, вне Data ничего не записано."""
    import time
    import doctor_core as D
    sb = bot_env.sb
    bd = json.loads((sb.data / "birthdays.json").read_text(encoding="utf-8"))
    todos = json.loads((sb.data / "todos.json").read_text(encoding="utf-8"))
    c = sqlite3.connect(sb.data / "reminders.db")
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM reminders")]
    c.close()
    crit = [i for i in D.check_birthdays(bd) + D.check_todos(todos) + D.check_reminders(rows, int(time.time()))
            if i.severity == "crit"]
    assert not crit, crit
    outside = sorted(str(p).replace(str(sb.shadow), "") for p in sb.shadow.rglob("*") if p.is_file())
    assert not outside, f"команды пишут файлы вне Data: {outside}"


@pytest.fixture(scope="module")
def big_env(tmp_path_factory):
    env = K.BotEnv(tmp_path_factory.mktemp("bigenv"), big=True)
    yield env
    env.close()


def test_owner_commands_with_lots_of_data(big_env):
    """150 заметок, задач, ДР, слов, покупок и напоминаний: списки не упираются в лимиты Telegram
    (4096 символов, 64 байта на кнопку) и не падают."""
    errs = {}
    bad0 = len(big_env.fb.bad)
    for c in big_env.cmds:
        for a in ("", " 1", " 2"):
            e, _ = big_env.run(K.O, "/" + c + a)
            for x in e:
                errs.setdefault(f"/{c}{a}", []).append(f"{type(x).__name__}: {x}"[:200])
    bad = big_env.fb.bad[bad0:]
    assert not errs, "падают на больших данных:\n" + _fmt(errs)
    assert not bad, "Telegram отверг бы:\n" + "\n".join(map(str, bad[:20]))
