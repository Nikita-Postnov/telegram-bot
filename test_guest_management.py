"""
test_guest_management.py — тесты записи/чтения списка гостей.

Покрывает _bday_guests_write + _bday_guests (round-trip), на которых держатся
команды /add_guest /del_guest /guests. Работает на временном файле.

Запуск: cd /root/telegram_bot && ./venv/bin/python -m pytest test_guest_management.py -v
"""
from __future__ import annotations

import sys

import pytest

sys.path.insert(0, "/root/telegram_bot")

import birthday_addon as B


@pytest.fixture
def guests_file(monkeypatch, tmp_path):
    p = tmp_path / "bday_guests.txt"
    monkeypatch.setattr(B, "_BDAY_GUESTS_PATH", p)
    return p


class TestGuestWriteRead:
    def test_write_then_read_roundtrip(self, guests_file):
        B._bday_guests_write({111, 222, 333})
        assert B._bday_guests() == {111, 222, 333}

    def test_write_empty(self, guests_file):
        B._bday_guests_write(set())
        assert B._bday_guests() == set()

    def test_write_keeps_comment_header(self, guests_file):
        B._bday_guests_write({111})
        content = guests_file.read_text(encoding="utf-8")
        assert content.startswith("#")  # есть пояснительный комментарий
        assert "111" in content

    def test_add_to_existing(self, guests_file):
        B._bday_guests_write({111})
        guests = B._bday_guests()
        guests.add(222)
        B._bday_guests_write(guests)
        assert B._bday_guests() == {111, 222}

    def test_remove_from_existing(self, guests_file):
        B._bday_guests_write({111, 222})
        guests = B._bday_guests()
        guests.discard(111)
        B._bday_guests_write(guests)
        assert B._bday_guests() == {222}

    def test_no_duplicates(self, guests_file):
        # set гарантирует уникальность — запись 111 дважды даёт один id
        B._bday_guests_write({111})
        guests = B._bday_guests()
        guests.add(111)  # уже есть
        B._bday_guests_write(guests)
        content = guests_file.read_text(encoding="utf-8")
        assert content.count("111") == 1


class TestGuestAccessAfterWrite:
    """После записи гостя он проходит _bday_allowed, посторонний — нет."""

    def test_written_guest_allowed(self, monkeypatch, guests_file, tmp_path):
        B._bday_guests_write({993665110})
        # владелец тоже должен проходить — подменим путь is_allowed на валидный
        import config
        owner_p = tmp_path / "owner.txt"
        owner_p.write_text("507121583", encoding="utf-8")
        monkeypatch.setattr(config, "_ALLOWED_USER_PATH", owner_p)

        assert B._bday_allowed(993665110) is True   # гость из файла
        assert B._bday_allowed(507121583) is True   # владелец
        assert B._bday_allowed(111111111) is False  # посторонний
