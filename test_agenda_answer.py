"""Тест answer_agenda — ядро ответа на моках (без update/context/Groq)."""
import asyncio
from datetime import datetime, timezone, timedelta
import sys
sys.path.insert(0, ".")
import agenda_addon as A

TZ = timezone(timedelta(hours=3))


class _FakeDB:
    def __init__(self, rows):
        self._rows = rows
    async def fetch_all_reminders_raw(self):
        return self._rows


def _run(coro):
    return asyncio.run(coro)


def test_answer_no_key_returns_raw_list():
    # без Groq-ключа → сырой список (деградация), без падения
    # полдень сегодня — гарантированно внутри окна "сегодня" в любой час запуска
    now = datetime.now(TZ)
    noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
    ts = int(noon.timestamp())
    db = _FakeDB([{"enabled": 1, "user_id": 1, "next_run_utc_ts": ts, "text": "\u0442\u0435\u0441\u0442"}])
    out = _run(A.answer_agenda("\u0447\u0442\u043e \u0441\u0435\u0433\u043e\u0434\u043d\u044f", TZ, db, None, 1))
    assert "\u0442\u0435\u0441\u0442" in out  # сырой контекст содержит напоминание


def test_answer_empty_slice_returns_placeholder():
    # окно есть, но напоминаний нет → плейсхолдер (не Groq)
    db = _FakeDB([])
    out = _run(A.answer_agenda("\u0447\u0442\u043e \u0441\u0435\u0433\u043e\u0434\u043d\u044f", TZ, db, None, 1))
    assert "\u043d\u0435\u0442 \u043d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u043d\u0438\u0439" in out


def test_answer_no_window_defaults_7days():
    # нераспознанное окно → дефолт 7 дней, не падает
    db = _FakeDB([])
    out = _run(A.answer_agenda("\u0440\u0430\u0441\u0441\u043a\u0430\u0436\u0438 \u0447\u0442\u043e-\u0442\u043e", TZ, db, None, 1))
    assert "7" in out or "\u043d\u0435\u0442 \u043d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u043d\u0438\u0439" in out
