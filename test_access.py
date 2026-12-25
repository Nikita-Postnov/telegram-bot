"""
test_access.py — регресс-тесты на config.is_allowed (контроль доступа).

Покрывает критический фикс безопасности: до правки функция возвращала True
при любой ошибке чтения файла-списка (fail-open) из-за бага с путём, и бот
был открыт всем. Теперь — fail-closed: при сбое доступ закрывается, владелец
разрешён всегда через хардкод-фолбэк _OWNER_ID.

Запуск: cd /root/telegram_bot && ./venv/bin/python -m pytest test_access.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

import config
from config import is_allowed, _OWNER_ID


class TestOwnerAlwaysAllowed:
    def test_owner_allowed_empty_botdata(self):
        assert is_allowed(_OWNER_ID, {}) is True

    def test_owner_allowed_even_if_file_unreadable(self, monkeypatch, tmp_path):
        # путь к файлу-списку битый -> владелец всё равно проходит (фолбэк)
        monkeypatch.setattr(config, "_ALLOWED_USER_PATH",
                            tmp_path / "does_not_exist.txt")
        assert is_allowed(_OWNER_ID, {}) is True

    def test_owner_allowed_as_string(self):
        # user_id может прийти строкой — приводится к int
        assert is_allowed(str(_OWNER_ID), {}) is True


class TestStrangerDenied:
    def test_stranger_denied(self, monkeypatch, tmp_path):
        # файл-список содержит только владельца -> чужой не проходит
        p = tmp_path / "allowed.txt"
        p.write_text(str(_OWNER_ID), encoding="utf-8")
        monkeypatch.setattr(config, "_ALLOWED_USER_PATH", p)
        assert is_allowed(999999999, {}) is False

    def test_stranger_denied_via_cached_botdata(self):
        # значение уже в bot_data (кэш) — чужой не равен ему
        assert is_allowed(999999999, {"gpt_allowed_user_id": _OWNER_ID}) is False


class TestFailClosed:
    """Главный регресс: при сбое чтения доступ ЗАКРЫВАЕТСЯ, не открывается."""

    def test_missing_file_denies_stranger(self, monkeypatch, tmp_path):
        # файла нет -> чужой получает False (раньше тут был баг -> True)
        monkeypatch.setattr(config, "_ALLOWED_USER_PATH",
                            tmp_path / "missing.txt")
        assert is_allowed(999999999, {}) is False

    def test_garbage_file_denies_stranger(self, monkeypatch, tmp_path):
        # файл с мусором (не число) -> чужой False
        p = tmp_path / "garbage.txt"
        p.write_text("not_a_number", encoding="utf-8")
        monkeypatch.setattr(config, "_ALLOWED_USER_PATH", p)
        assert is_allowed(999999999, {}) is False

    def test_empty_file_denies_stranger(self, monkeypatch, tmp_path):
        p = tmp_path / "empty.txt"
        p.write_text("", encoding="utf-8")
        monkeypatch.setattr(config, "_ALLOWED_USER_PATH", p)
        assert is_allowed(999999999, {}) is False


class TestMalformedInput:
    @pytest.mark.parametrize("bad", [None, "abc", "", object()])
    def test_non_numeric_user_id_denied(self, bad):
        assert is_allowed(bad, {}) is False

    def test_zero_denied(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "_ALLOWED_USER_PATH",
                            tmp_path / "missing.txt")
        assert is_allowed(0, {}) is False


class TestAllowedGuestFromFile:
    def test_extra_allowed_id_passes(self, monkeypatch, tmp_path):
        # файл-список разрешает другого пользователя -> он проходит
        p = tmp_path / "allowed.txt"
        p.write_text("123456789", encoding="utf-8")
        monkeypatch.setattr(config, "_ALLOWED_USER_PATH", p)
        assert is_allowed(123456789, {}) is True
        # а посторонний — нет
        assert is_allowed(999999999, {}) is False

# ── Барьеры доступа в командах напоминаний ────────────────────────────────
# Регресс на дыру 2026-06-24: cmd_rem / cmd_list / cmd_list_all не проверяли
# is_allowed — гость мог создавать и видеть напоминания. Проверяем, что барьер
# физически присутствует в исходниках (ловит случайное удаление при рефакторинге).
import re as _re


class TestReminderCommandsHaveBarrier:
    def _read(self, fname):
        with open(REPO / fname, encoding="utf-8") as f:
            return f.read()

    def test_cmd_rem_has_is_allowed(self):
        src = self._read("rem_handlers.py")
        # is_allowed импортирован и вызван внутри cmd_rem
        assert "is_allowed" in src, "is_allowed не импортирован в rem_handlers"
        # вырезаем тело cmd_rem (до следующего 'async def' или конца)
        m = _re.search(r"async def cmd_rem\(.*?\n(.*?)(?=\nasync def |\Z)", src, _re.S)
        assert m, "cmd_rem не найдена"
        body = m.group(1)
        assert "is_allowed" in body, "в cmd_rem нет барьера is_allowed"

    def test_cmd_list_has_is_allowed(self):
        src = self._read("list_handlers.py")
        assert "is_allowed" in src, "is_allowed не импортирован в list_handlers"
        m = _re.search(r"async def cmd_list\(.*?\n(.*?)(?=\nasync def |\Z)", src, _re.S)
        assert m, "cmd_list не найдена"
        assert "is_allowed" in m.group(1), "в cmd_list нет барьера is_allowed"

    def test_cmd_list_all_has_is_allowed(self):
        src = self._read("list_handlers.py")
        m = _re.search(r"async def cmd_list_all\(.*?\n(.*?)(?=\nasync def |\Z)", src, _re.S)
        assert m, "cmd_list_all не найдена"
        assert "is_allowed" in m.group(1), "в cmd_list_all нет барьера is_allowed"


class TestBirthdayIsolationInSource:
    """ДР: гость видит/правит только свои — фильтр по user_id запросившего.
    Проверяем, что фильтрация физически присутствует (регресс-страховка)."""

    def test_birthdays_filtered_by_user(self):
        with open(REPO / "birthday_addon.py", encoding="utf-8") as f:
            src = f.read()
        # в cmd_birthdays должен быть фильтр по user_id
        m = _re.search(r"async def cmd_birthdays\(.*?\n(.*?)(?=\nasync def |\Z)", src, _re.S)
        assert m, "cmd_birthdays не найдена"
        body = m.group(1)
        assert 'b.get("user_id") == user_id' in body or "user_id'] == user_id" in body, \
            "в cmd_birthdays нет фильтра ДР по user_id запросившего"


class TestBirthdayReminderDeliveryIsolation:
    """Регресс: ДР-уведомления гостя не должны идти chat_id владельца."""
    _OWNER = 507121583

    def test_no_guest_reminder_on_owner_chat(self):
        import sqlite3, os
        # Live data checks are opt-in. Prefer a verified read-only snapshot.
        db = os.environ.get("NPCORE_AUDIT_DB")
        if not db or not os.path.isfile(db):
            pytest.skip("Set NPCORE_AUDIT_DB to an audit snapshot")
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reminders'").fetchone():
                pytest.skip("Live reminders schema is absent; synthetic delivery tests run separately")
            rows = conn.execute(
                "SELECT id, chat_id, user_id FROM reminders "
                "WHERE text LIKE '%\U0001f382%' OR text LIKE '%рожден%'"
            ).fetchall()
        finally:
            conn.close()
        leaks = []
        for r in rows:
            uid, cid = r["user_id"], r["chat_id"]
            if uid is not None and uid != self._OWNER and cid == self._OWNER:
                leaks.append((r["id"], uid, cid))
        assert not leaks, f"ДР гостя на chat владельца: {leaks}"
