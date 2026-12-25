"""Команды, которые падали из-за неопределённых имён (нашёл pyflakes).

/agenda, /quietoff, /rem по дням недели, /rem_cron (часовой пояс), /search_fuzzy.
"""
import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

O, X = 507121583, 993665110


def msg_update(uid, text=""):
    m = NS(reply_text=AsyncMock(return_value=NS()), text=text, message_thread_id=None)
    return NS(effective_user=NS(id=uid), effective_chat=NS(id=uid, type="private"),
              message=m, effective_message=m, callback_query=None)


def test_agenda_usage_and_only_own(monkeypatch):
    import agenda_addon as ag
    monkeypatch.setattr(ag, "is_allowed", lambda u, b: True)
    u = msg_update(X)
    asyncio.run(ag.cmd_agenda(u, NS(args=[], bot_data={}, application=NS(bot_data={}))))
    assert "/agenda" in u.message.reply_text.call_args[0][0]          # раньше NameError: USE

    # время внутри того же окна «сегодня», что берёт повестка (раньше «через час» — после 23:00 это уже завтра)
    import ask_core
    from datetime import datetime
    from zoneinfo import ZoneInfo as _Z
    st, en, _ = ask_core.resolve_window("сегодня", datetime.now(_Z("Europe/Moscow")))
    soon = int(st.timestamp() + (en.timestamp() - st.timestamp()) / 2)

    class Db:
        async def fetch_all_reminders_raw(self):
            return [{"id": 1, "user_id": O, "enabled": 1, "next_run_utc_ts": soon, "text": "СЕКРЕТ владельца"},
                    {"id": 2, "user_id": X, "enabled": 1, "next_run_utc_ts": soon, "text": "мамино"}]
    from zoneinfo import ZoneInfo
    out = asyncio.run(ag.answer_agenda("сегодня", ZoneInfo("Europe/Moscow"), Db(), None, X))
    assert "мамино" in out and "СЕКРЕТ" not in out                   # раньше — все пользователи


def test_quietoff_without_quiet_hours(monkeypatch):
    import features_addon as fa
    monkeypatch.setattr(fa, "_load_quiet", lambda: {})
    u = msg_update(X)
    asyncio.run(fa.cmd_quietoff(u, NS()))                              # раньше NameError: e
    assert u.message.reply_text.call_count == 1


def test_multi_weekday_confirmation_once():
    src = open(REPO / "rem_handlers.py", encoding="utf-8").read()
    i = src.index("# Try multi-weekday (NEW)")
    block = src[i:i + 2500]
    assert block.count("Создано напоминание по дням") == 1 and "yearly_text" not in block
    assert block.index("wd_str =") < block.index("Создано напоминание по дням")


def test_cron_uses_user_timezone(monkeypatch):
    import bot_commands as bc
    added = {}

    class Db:
        async def get_user_tz(self, uid):
            return "Asia/Yekaterinburg"

        async def add_cron(self, *a):
            added["a"] = a
            return 7
    u = msg_update(X, "/rem_cron 0 9 * * 1-5 стендап")
    asyncio.run(bc.cmd_add_cron(u, NS(application=NS(bot_data={"db": Db()}), bot_data={})))
    assert added and "Asia/Yekaterinburg" in u.message.reply_text.call_args[0][0]   # раньше всегда Москва


def test_search_fuzzy_typos_and_only_own(monkeypatch):
    import smart_search_addon as ss
    data = {"note": [{"id": 1, "text": "купить молоко и хлеб", "search_text": "купить молоко и хлеб"}],
            "todo": [{"id": "main:1", "text": "позвонить в банк", "search_text": "позвонить в банк main"}]}
    seen = []
    monkeypatch.setattr(ss, "_collect_structured_data", lambda uid, tz: seen.append(uid) or data)
    r = ss._search_and_combine("малако", X)
    assert r and r[0]["kind"] == "note" and seen == [X]
    assert ss._search_and_combine("зебра", X) == []
    monkeypatch.setattr(ss, "is_allowed", lambda u, b: True)
    u = msg_update(X)
    sent = []

    async def fake_send(update, context, text, **k):
        sent.append(text)
    import bot_helpers
    monkeypatch.setattr(bot_helpers, "send_to_context", fake_send)
    asyncio.run(ss.cmd_search_fuzzy(u, NS(args=["пазвонить"], bot_data={}, application=NS(bot_data={}))))
    assert "позвонить в банк" in sent[0] and "Похожее" in sent[0]  # раньше NameError


def test_no_undefined_names_in_bot():
    try:
        import pyflakes  # noqa: F401
    except ImportError:
        pytest.skip("pyflakes не установлен")
    import glob
    files = [f for f in glob.glob(str(REPO / "*.py")) if "/test_" not in f]
    out = subprocess.run([sys.executable, "-m", "pyflakes", *files], capture_output=True, text=True).stdout
    bad = [l for l in out.splitlines() if "undefined name" in l]
    assert not bad, bad
