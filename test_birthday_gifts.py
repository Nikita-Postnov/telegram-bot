"""BDAYGIFT v1: идеи подарков из MiniApp (поле gifts в birthdays.json) — в напоминании о ДР,
за неделю до ДР (только если идеи есть) и в утреннем дайджесте. Чужие ДР по-прежнему не утекают."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import birthday_addon as B

O, X = 507121583, 993665110
MSK = ZoneInfo("Europe/Moscow")


def _on(delta):
    d = (datetime.now(tz=MSK) + timedelta(days=delta)).date()
    return d.day, d.month


def _run(monkeypatch, tmp_path, bdays):
    real = Path.read_text
    path = "/root/telegram_bot/Data/birthdays.json"
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: json.dumps(bdays, ensure_ascii=False)
                        if str(self) == path else real(self, *a, **k))
    monkeypatch.setattr(B, "_birthday_auto_state_path", tmp_path / "state.json")
    bot = SimpleNamespace(send_message=AsyncMock())
    asyncio.run(B.check_birthdays_daily(SimpleNamespace(bot=bot)))
    return {c.kwargs["chat_id"]: c.kwargs["text"] for c in bot.send_message.call_args_list}


def test_gifts_in_notice_and_week_before(monkeypatch, tmp_path):
    d0, m0 = _on(0)
    d7, m7 = _on(7)
    out = _run(monkeypatch, tmp_path, [
        {"name": "Мама", "day": d0, "month": m0, "chat_id": 1, "user_id": O,
         "gifts": ["Наушники", "Плед <кашемир>", "a", "b", "c", "d", "e"]},
        {"name": "Брат", "day": d7, "month": m7, "chat_id": 1, "user_id": O, "gifts": ["Удочка"]},
        {"name": "Коллега", "day": d7, "month": m7, "chat_id": 1, "user_id": O},          # без идей — за неделю молчим
        {"name": "Друг гостя", "day": d7, "month": m7, "chat_id": 2, "user_id": X, "gifts": ["Секрет гостя"]},
    ])
    own = out[1]
    assert "Сегодня день рождения" in own and "🎁 Наушники; Плед &lt;кашемир&gt;; a; b; c …и ещё 2" in own
    assert "Через неделю день рождения — время выбрать подарок" in own and "Брат" in own and "🎁 Удочка" in own
    assert "Коллега" not in own and "Секрет гостя" not in own
    assert "Друг гостя" in out[2] and "Мама" not in out[2]


def test_no_gifts_no_week_notice(monkeypatch, tmp_path):
    d7, m7 = _on(7)
    out = _run(monkeypatch, tmp_path, [{"name": "Коллега", "day": d7, "month": m7, "chat_id": 1, "user_id": O}])
    assert out == {}


def test_gift_lines_tolerates_garbage():
    assert B._gift_lines({"gifts": "не список"}) == ""
    assert B._gift_lines({"gifts": ["  ", None, 5, "Книга"]}).endswith("🎁 Книга")
    assert B._gift_lines({}) == ""


def test_digest_shows_gifts(monkeypatch):
    import digest_addon as dg
    d2, m2 = _on(2)
    data = [{"name": "Мама", "day": d2, "month": m2, "user_id": O, "gifts": ["Наушники", "Плед", "Книга", "Сертификат"]},
            {"name": "Папа", "day": d2, "month": m2, "user_id": O}]
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: json.dumps(data, ensure_ascii=False)
                        if str(self).endswith("birthdays.json") else real(self, *a, **k))
    lines = dg._get_upcoming_birthdays(MSK, O)
    mama = next(x for x in lines if "Мама" in x)
    assert "🎁 Наушники; Плед; Книга …" in mama
    assert "🎁" not in next(x for x in lines if "Папа" in x)
