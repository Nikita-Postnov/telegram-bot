"""
test_semantic.py — unit-тесты для semantic_addon.py и кнопки edittime.

Покрывает чистую логику без реальной модели и без живого Telegram:
  - нормализация запроса (_query_variants) — защита от склеек whisper
    ("про куртку" -> "прокуртку")
  - регэксп триггера поиска (FIND_RE)
  - регистрация хендлеров (group=-3, команда /find) — паттерн _FakeApp
    из test_handler_groups.py
  - ресинк индекса с источниками (resync) — на временной БД, с
    подменённым _embed (без загрузки ONNX-модели)
  - формат callback_data кнопки "🕐 Время" (edittime:ID)

Модель НЕ грузится в этих тестах — _embed подменяется фейковым детермини-
рованным вектором. Качество самих эмбеддингов проверено вживую в проде,
здесь проверяется только логика (диффы, регэкспы, регистрация).

Запуск: cd /root/telegram_bot && ./venv/bin/python -m pytest test_semantic.py -v
"""
from __future__ import annotations

import re
import sqlite3
import sys

import numpy as np
import pytest

sys.path.insert(0, "/root/telegram_bot")

import semantic_addon as S


# ── _query_variants ──────────────────────────────────────────────────────
class TestQueryVariants:
    def test_plain_word_unchanged(self):
        assert S._query_variants("куртку") == ["куртку"]

    def test_separate_prefix_stripped(self):
        variants = S._query_variants("про куртку")
        assert "про куртку" in variants
        assert "куртку" in variants

    def test_glued_prefix_stripped(self):
        # whisper иногда лепит: "про куртку" -> "прокуртку"
        variants = S._query_variants("прокуртку")
        assert "прокуртку" in variants
        assert "куртку" in variants

    def test_glued_login(self):
        variants = S._query_variants("прологин")
        assert "логин" in variants

    def test_short_remainder_not_stripped(self):
        # остаток короче 3 букв не отрезаем, иначе "про" -> "" (мусор)
        assert S._query_variants("про") == ["про"]

    def test_empty_query(self):
        assert S._query_variants("") == []

    def test_no_duplicate_variants(self):
        variants = S._query_variants("про про")
        lowered = [v.lower() for v in variants]
        assert len(lowered) == len(set(lowered))


# ── FIND_RE ───────────────────────────────────────────────────────────────
class TestFindRegex:
    @pytest.mark.parametrize("text,expected", [
        ("найди про куртку", "куртку"),
        ("найди куртку", "куртку"),
        ("Найди ПРО куртку", "куртку"),
        ("найди   куртки в шкафу", "куртки в шкафу"),
    ])
    def test_matches_and_extracts(self, text, expected):
        m = S.FIND_RE.match(text)
        assert m is not None
        assert m.group(1).strip() == expected

    @pytest.mark.parametrize("text", [
        "запиши куртку в шкаф",
        "программа для теста",  # не должно ловиться на одно лишь "про" внутри слова
        "",
        "найди",                # нет аргумента после "найди" — не матчим
    ])
    def test_does_not_match(self, text):
        assert S.FIND_RE.match(text) is None


# ── формат callback_data кнопки "🕐 Время" ─────────────────────────────────
# Паттерн дублирует regex из bot_callbacks.py (он определён внутри функции,
# не как модульная константа) — это регресс-проверка на стабильность формата.
class TestEdittimeCallbackRegex:
    EDITTIME_RE = re.compile(r"^edittime:(\d+)$")

    @pytest.mark.parametrize("data,expected_id", [
        ("edittime:535", "535"),
        ("edittime:1", "1"),
    ])
    def test_matches(self, data, expected_id):
        m = self.EDITTIME_RE.match(data)
        assert m is not None
        assert m.group(1) == expected_id

    @pytest.mark.parametrize("data", [
        "edit:535",        # кнопка "Текст", не "Время"
        "edittime:",       # без id
        "edittime:abc",    # не число
        "shift:535:600",   # другой паттерн карточки
    ])
    def test_does_not_match(self, data):
        assert self.EDITTIME_RE.match(data) is None


# ── регистрация хендлеров ───────────────────────────────────────────────
class _FakeApp:
    """Ловит add_handler(handler, group=...) — паттерн из test_handler_groups.py."""
    def __init__(self):
        self.handlers = []

    def add_handler(self, handler, group=0):
        self.handlers.append((handler, group))


def _fake_embed(text, is_query):
    """Детерминированный фейковый вектор вместо реальной ONNX-модели."""
    rng = np.random.default_rng(abs(hash(text)) % (2**32))
    v = rng.random(S.DIM).astype("float32")
    return v / np.linalg.norm(v)


class TestSemanticRegister:
    def test_registers_find_command_and_text_handler(self, monkeypatch, tmp_path):
        db_path = tmp_path / "test_reminders.db"
        monkeypatch.setattr(S, "DB_PATH", str(db_path))
        # подменяем модель, чтобы фоновый прогрев не грузил реальный ONNX
        monkeypatch.setattr(S, "_embed", _fake_embed)

        app = _FakeApp()
        S.register(app)

        groups = [g for _, g in app.handlers]
        assert -3 in groups, "MessageHandler должен быть в group=-3 (раньше catchall)"

        from telegram.ext import CommandHandler
        cmd_handlers = [h for h, _g in app.handlers if isinstance(h, CommandHandler)]
        assert any("find" in h.commands for h in cmd_handlers), \
            "команда /find должна быть зарегистрирована"


# ── resync: сверка индекса с источниками ──────────────────────────────────
class TestResync:
    def _setup_db(self, tmp_path) -> str:
        db_path = tmp_path / "reminders.db"
        con = sqlite3.connect(str(db_path))
        con.execute(
            "CREATE TABLE reminders (id INTEGER PRIMARY KEY, text TEXT, enabled INTEGER)"
        )
        con.execute(
            "INSERT INTO reminders (id, text, enabled) VALUES (1, 'активное напоминание', 1)"
        )
        con.execute(
            "INSERT INTO reminders (id, text, enabled) VALUES (2, 'выключенное напоминание', 0)"
        )
        con.commit()
        con.close()
        return str(db_path)

    def test_resync_indexes_active_only_and_removes_stale(self, monkeypatch, tmp_path):
        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(S, "DB_PATH", db_path)
        monkeypatch.setattr(S, "_embed", _fake_embed)

        import notes_storage
        monkeypatch.setattr(
            notes_storage, "load_notes",
            lambda: [{"id": 10, "text": "тестовая заметка"}],
        )

        S._ensure_schema()
        # кладём "мусор", которого больше нет в источниках — должен удалиться
        S.index_item("note:999", "удалённая заметка", "note")

        indexed, removed = S.resync()

        assert removed >= 1
        assert indexed >= 2  # note:10 + rem:1

        with S._conn() as c:
            ids = {row[0] for row in c.execute("SELECT item_id FROM sem_index")}

        assert "note:999" not in ids, "удалённый из источников объект должен пропасть из индекса"
        assert "note:10" in ids, "актуальная заметка должна попасть в индекс"
        assert "rem:1" in ids, "активное напоминание должно попасть в индекс"
        assert "rem:2" not in ids, "выключенное напоминание не должно попадать в индекс"

    def test_resync_reindexes_changed_text(self, monkeypatch, tmp_path):
        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(S, "DB_PATH", db_path)
        monkeypatch.setattr(S, "_embed", _fake_embed)

        import notes_storage
        monkeypatch.setattr(notes_storage, "load_notes", lambda: [])

        S._ensure_schema()
        S.index_item("rem:1", "старый текст", "reminder")

        indexed, _removed = S.resync()

        assert indexed >= 1, "изменённый текст напоминания должен переиндексироваться"
        with S._conn() as c:
            row = c.execute(
                "SELECT text FROM sem_index WHERE item_id='rem:1'"
            ).fetchone()
        assert row[0] == "активное напоминание", "текст в индексе должен обновиться"
