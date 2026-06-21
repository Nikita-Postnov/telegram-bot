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

import pytest

sys.path.insert(0, "/root/telegram_bot")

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
