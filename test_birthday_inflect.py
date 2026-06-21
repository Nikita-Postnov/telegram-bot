"""
test_birthday_inflect.py — тесты склонения имён ДР и матчинга при удалении.

Покрывает:
  - _normalize_birthday_name: склонение в родительный падеж + префикс "ДР"
    (обычные имена, ФИО, женские фамилии, уже-с-префиксом)
  - симметричный матчинг: ввод в именительном падеже находит сохранённое
    склонённое имя (баг "удалить Маша Иванова → ДР Маши Ивановой").

Запуск: cd /root/telegram_bot && ./venv/bin/python -m pytest test_birthday_inflect.py -v
"""
from __future__ import annotations

import sys

import pytest

sys.path.insert(0, "/root/telegram_bot")

import birthday_addon as B


class TestNormalizeName:
    @pytest.mark.parametrize("raw,expected", [
        ("Маша", "ДР Маши"),
        ("Андрей", "ДР Андрея"),
        ("Илья Михалин", "ДР Ильи Михалина"),
        ("Анна Суровцева", "ДР Анны Суровцевой"),
        ("Маша Иванова", "ДР Маши Ивановой"),
        ("Игорь", "ДР Игоря"),
        ("Любовь", "ДР Любови"),
    ])
    def test_genitive_with_prefix(self, raw, expected):
        assert B._normalize_birthday_name(raw) == expected

    def test_already_prefixed_is_inflected(self):
        # "ДР Иван" -> досклоняется до "ДР Ивана"
        assert B._normalize_birthday_name("ДР Иван") == "ДР Ивана"

    def test_empty_stays_empty(self):
        assert B._normalize_birthday_name("") == ""


class TestDeletionMatching:
    """Матчинг при удалении: ввод в именительном находит склонённое сохранённое.

    Воспроизводит логику _name_matches из cmd_birthday_del через публичную
    _normalize_birthday_name (на ней держится фикс)."""

    def _matches(self, stored: str, query: str) -> bool:
        s = stored.lower().removeprefix("др ").strip()
        q = query.lower().removeprefix("др ").strip()
        if s == q or stored.lower() == q:
            return True
        try:
            return (B._normalize_birthday_name(stored).lower()
                    == B._normalize_birthday_name(query).lower())
        except Exception:
            return False

    def test_nominative_matches_stored_genitive(self):
        # ГЛАВНЫЙ кейс бага: сохранено склонённое, удаляют именительным
        assert self._matches("ДР Маши Ивановой", "Маша Иванова") is True

    def test_exact_stored_form_matches(self):
        assert self._matches("ДР Маши Ивановой", "ДР Маши Ивановой") is True

    def test_case_insensitive(self):
        assert self._matches("ДР Маши Ивановой", "маша иванова") is True

    def test_single_name_nominative(self):
        assert self._matches("ДР Маши", "Маша") is True

    def test_different_name_does_not_match(self):
        assert self._matches("ДР Маши Ивановой", "Петя") is False

    def test_different_surname_does_not_match(self):
        assert self._matches("ДР Маши Ивановой", "Маша Петрова") is False
