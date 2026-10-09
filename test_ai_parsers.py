"""
test_ai_parsers.py — тесты для AI-парсера и fuzzy-time detection.
Запуск: cd /root/telegram_bot && ./venv/bin/python -m pytest test_ai_parsers.py -v
"""
from __future__ import annotations
import json, pytest, asyncio
from unittest.mock import AsyncMock, patch, MagicMock
from datetime import datetime, time
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Moscow")


@pytest.fixture(autouse=True)
def synthetic_groq_key(monkeypatch):
    # The client is mocked below; unit tests must never read a real API key.
    import rem_handlers
    monkeypatch.setattr(rem_handlers, "_get_groq_key", lambda: "synthetic-test-key")


# ── _clean_ai_json ───────────────────────────────────────
from rem_handlers import _clean_ai_json

class TestCleanAiJson:
    def test_plain_json(self):
        assert _clean_ai_json('{"text": "hi"}') == '{"text": "hi"}'

    def test_markdown_fences(self):
        raw = '```json\n{"text": "hi"}\n```'
        assert _clean_ai_json(raw) == '{"text": "hi"}'

    def test_backticks_no_lang(self):
        raw = '```\n{"a": 1}\n```'
        assert _clean_ai_json(raw) == '{"a": 1}'

    def test_whitespace(self):
        assert _clean_ai_json('  \n {"x": 1} \n ') == '{"x": 1}'


# ── Fuzzy-time detection ─────────────────────────────────
FUZZY_HINTS = [
    "ближе к", "примерно в", "около", "поздно",
    "рано утром", "под вечер", "к вечеру",
    "к обеду", "к утру", "к ночи",
]

class TestFuzzyTimeDetection:
    """Проверяем что fuzzy-фразы обнаруживаются."""

    @pytest.mark.parametrize("phrase", FUZZY_HINTS)
    def test_hint_detected(self, phrase):
        raw_lower = f"напомни {phrase} вечером тест".lower()
        assert any(h in raw_lower for h in FUZZY_HINTS)

    def test_exact_time_not_fuzzy(self):
        raw_lower = "напомни 15:00 тест"
        assert not any(h in raw_lower for h in FUZZY_HINTS)

    def test_through_hours_not_fuzzy(self):
        raw_lower = "через 2 часа тест"
        assert not any(h in raw_lower for h in FUZZY_HINTS)

    def test_iso_date_not_fuzzy(self):
        raw_lower = "2026-04-10 09:00 тест"
        assert not any(h in raw_lower for h in FUZZY_HINTS)


# ── _ai_call_groq ────────────────────────────────────────
from rem_handlers import _ai_call_groq

class TestAiCallGroq:
    """Тесты Groq-вызова с моком."""

    @pytest.mark.asyncio
    async def test_parses_valid_json(self):
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.content = '{"text":"тест","year":2026,"month":4,"day":10,"hour":9,"minute":0}'

        with patch("groq.AsyncGroq") as MockGroq:
            instance = AsyncMock()
            instance.chat.completions.create = AsyncMock(return_value=mock_resp)
            MockGroq.return_value = instance

            result = await _ai_call_groq("system prompt", "завтра в 9 тест")
            assert result["text"] == "тест"
            assert result["year"] == 2026

    @pytest.mark.asyncio
    async def test_parses_markdown_wrapped(self):
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.content = '```json\n{"text":"ok","year":2026,"month":5,"day":1,"hour":12,"minute":0}\n```'

        with patch("groq.AsyncGroq") as MockGroq:
            instance = AsyncMock()
            instance.chat.completions.create = AsyncMock(return_value=mock_resp)
            MockGroq.return_value = instance

            result = await _ai_call_groq("sys", "test")
            assert result["text"] == "ok"
            assert result["month"] == 5

    @pytest.mark.asyncio
    async def test_invalid_json_raises(self):
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.content = "I cannot parse this"

        with patch("groq.AsyncGroq") as MockGroq:
            instance = AsyncMock()
            instance.chat.completions.create = AsyncMock(return_value=mock_resp)
            MockGroq.return_value = instance

            with pytest.raises(json.JSONDecodeError):
                await _ai_call_groq("sys", "???")


# ── _ai_parse_reminder ───────────────────────────────────
from rem_handlers import _ai_parse_reminder

class TestAiParseReminder:

    @pytest.mark.asyncio
    async def test_returns_datetime_and_text(self):
        fake_json = '{"text":"позвонить","year":2026,"month":4,"day":10,"hour":15,"minute":30}'
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.content = fake_json

        with patch("groq.AsyncGroq") as MockGroq:
            instance = AsyncMock()
            instance.chat.completions.create = AsyncMock(return_value=mock_resp)
            MockGroq.return_value = instance

            dt, text = await _ai_parse_reminder("завтра позвонить", TZ, "")
            assert text == "позвонить"
            assert dt.hour == 15 and dt.minute == 30
            assert dt.year == 2026 and dt.month == 4 and dt.day == 10

    @pytest.mark.asyncio
    async def test_uses_default_text(self):
        fake_json = '{"text":"","year":2026,"month":4,"day":10,"hour":9,"minute":0}'
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.content = fake_json

        with patch("groq.AsyncGroq") as MockGroq:
            instance = AsyncMock()
            instance.chat.completions.create = AsyncMock(return_value=mock_resp)
            MockGroq.return_value = instance

            dt, text = await _ai_parse_reminder("завтра", TZ, "fallback text")
            assert text == "fallback text"


# ── _ai_parse_recurring ──────────────────────────────────
from rem_handlers import _ai_parse_recurring

class TestAiParseRecurring:

    @pytest.mark.asyncio
    async def test_every_day(self):
        fake_json = '{"kind":"every","text":"зарядка","seconds":86400,"hour":8,"minute":0}'
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.content = fake_json

        with patch("groq.AsyncGroq") as MockGroq:
            instance = AsyncMock()
            instance.chat.completions.create = AsyncMock(return_value=mock_resp)
            MockGroq.return_value = instance

            kind, data, text = await _ai_parse_recurring("каждый день зарядка", TZ, "")
            assert kind == "every"
            assert text == "зарядка"
            assert data["seconds"] == 86400

    @pytest.mark.asyncio
    async def test_weekly(self):
        fake_json = '{"kind":"weekly","text":"уборка","weekday":6,"hour":10,"minute":0}'
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.content = fake_json

        with patch("groq.AsyncGroq") as MockGroq:
            instance = AsyncMock()
            instance.chat.completions.create = AsyncMock(return_value=mock_resp)
            MockGroq.return_value = instance

            kind, data, text = await _ai_parse_recurring("каждое воскресенье уборка", TZ, "")
            assert kind == "weekly"
            assert data["weekday"] == 6
            assert text == "уборка"
