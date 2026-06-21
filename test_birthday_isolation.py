"""
test_birthday_isolation.py — тесты изоляции дней рождения между пользователями.

Цель: гость видит/редактирует ТОЛЬКО свои ДР, записи владельца ему недоступны
и не повреждаются. Покрывает:
  - _bday_guests   — парсинг файла-списка гостей
  - _bday_allowed  — доступ (владелец + гости, посторонние нет)
  - инварианты фильтрации по user_id (разделение mine/others, удаление и
    дедуп только среди своих) — та логика, что расставлена в командах ДР.

Тесты работают на временных файлах (monkeypatch путей), боевой
birthdays.json не трогается.

Запуск: cd /root/telegram_bot && ./venv/bin/python -m pytest test_birthday_isolation.py -v
"""
from __future__ import annotations

import json
import sys

import pytest

sys.path.insert(0, "/root/telegram_bot")

import birthday_addon as B

OWNER = 507121583
GUEST = 993665110
STRANGER = 111111111


# ── _bday_guests: парсинг файла-списка ───────────────────────────────────
class TestBdayGuests:
    def test_reads_single_id(self, monkeypatch, tmp_path):
        p = tmp_path / "guests.txt"
        p.write_text("993665110\n", encoding="utf-8")
        monkeypatch.setattr(B, "_BDAY_GUESTS_PATH", p)
        assert B._bday_guests() == {993665110}

    def test_reads_multiple_ids(self, monkeypatch, tmp_path):
        p = tmp_path / "guests.txt"
        p.write_text("111\n222\n333\n", encoding="utf-8")
        monkeypatch.setattr(B, "_BDAY_GUESTS_PATH", p)
        assert B._bday_guests() == {111, 222, 333}

    def test_ignores_comments_and_blanks(self, monkeypatch, tmp_path):
        p = tmp_path / "guests.txt"
        p.write_text("# знакомый\n993665110\n\n# второй\n", encoding="utf-8")
        monkeypatch.setattr(B, "_BDAY_GUESTS_PATH", p)
        assert B._bday_guests() == {993665110}

    def test_missing_file_empty_set(self, monkeypatch, tmp_path):
        monkeypatch.setattr(B, "_BDAY_GUESTS_PATH", tmp_path / "nope.txt")
        assert B._bday_guests() == set()

    def test_garbage_line_yields_empty(self, monkeypatch, tmp_path):
        # битая строка (не число) -> исключение -> пустой набор (fail-safe)
        p = tmp_path / "guests.txt"
        p.write_text("not_a_number\n", encoding="utf-8")
        monkeypatch.setattr(B, "_BDAY_GUESTS_PATH", p)
        assert B._bday_guests() == set()


# ── _bday_allowed: доступ ────────────────────────────────────────────────
class TestBdayAllowed:
    @pytest.fixture
    def guests_file(self, monkeypatch, tmp_path):
        p = tmp_path / "guests.txt"
        p.write_text(f"{GUEST}\n", encoding="utf-8")
        monkeypatch.setattr(B, "_BDAY_GUESTS_PATH", p)
        # путь к файлу владельца (для is_allowed внутри _bday_allowed)
        owner_p = tmp_path / "owner.txt"
        owner_p.write_text(str(OWNER), encoding="utf-8")
        import config
        monkeypatch.setattr(config, "_ALLOWED_USER_PATH", owner_p)
        return p

    def test_owner_allowed(self, guests_file):
        assert B._bday_allowed(OWNER) is True

    def test_guest_allowed(self, guests_file):
        assert B._bday_allowed(GUEST) is True

    def test_stranger_denied(self, guests_file):
        assert B._bday_allowed(STRANGER) is False

    def test_garbage_denied(self, guests_file):
        assert B._bday_allowed(None) is False
        assert B._bday_allowed("abc") is False


# ── Инварианты фильтрации по владельцу (через _load/_save) ────────────────
class TestOwnershipFiltering:
    @pytest.fixture
    def bdays_file(self, monkeypatch, tmp_path):
        """Файл с записями двух владельцев: 2 у OWNER, 1 у GUEST."""
        p = tmp_path / "birthdays.json"
        data = [
            {"name": "Мама", "day": 1, "month": 1, "user_id": OWNER},
            {"name": "Папа", "day": 2, "month": 2, "user_id": OWNER},
            {"name": "Друг", "day": 3, "month": 3, "user_id": GUEST},
        ]
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(B, "_BIRTHDAY_PATH", p)
        return p

    def test_load_returns_all(self, bdays_file):
        assert len(B._load()) == 3

    def test_guest_sees_only_own(self, bdays_file):
        # фильтр списка (как в cmd_birthdays)
        all_bd = B._load()
        mine = [b for b in all_bd if b.get("user_id") == GUEST]
        assert len(mine) == 1
        assert mine[0]["name"] == "Друг"

    def test_owner_sees_only_own(self, bdays_file):
        all_bd = B._load()
        mine = [b for b in all_bd if b.get("user_id") == OWNER]
        assert {b["name"] for b in mine} == {"Мама", "Папа"}

    def test_guest_delete_keeps_owner_records(self, bdays_file):
        # гость удаляет свою запись -> записи владельца остаются (как в cmd_birthday_del)
        all_bd = B._load()
        user_id = GUEST
        mine = [b for b in all_bd if b.get("user_id") == user_id]
        others = [b for b in all_bd if b.get("user_id") != user_id]
        mine_kept = [b for b in mine if b["name"].lower() != "друг"]
        B._save(others + mine_kept)

        after = B._load()
        names = {b["name"] for b in after}
        assert names == {"Мама", "Папа"}  # гостевая удалена, владельца целы
        assert all(b.get("user_id") == OWNER for b in after)

    def test_guest_cannot_delete_owner_record_by_name(self, bdays_file):
        # гость пытается удалить "Мама" (запись владельца) -> ничего не удаляется,
        # т.к. среди СВОИХ такой записи нет
        all_bd = B._load()
        user_id = GUEST
        mine = [b for b in all_bd if b.get("user_id") == user_id]
        deleted = [b for b in mine if b["name"].lower() == "мама"]
        assert deleted == []  # у гостя нет записи "Мама" -> удалять нечего

    def test_dedup_only_among_own(self, bdays_file):
        # гость добавляет "Мама" -> НЕ должен затереть "Мама" владельца
        # (дедуп только среди своих, как в confirm_cb)
        all_bd = B._load()
        user_id = GUEST
        name = "Мама"
        kept = [b for b in all_bd
                if not (b.get("user_id") == user_id and b["name"].lower() == name.lower())]
        kept.append({"name": name, "day": 5, "month": 5, "user_id": user_id})
        B._save(kept)

        after = B._load()
        mamas = [b for b in after if b["name"] == "Мама"]
        # должно быть ДВЕ "Мама": владельца (1.1) и гостя (5.5)
        assert len(mamas) == 2
        owners = {b["user_id"] for b in mamas}
        assert owners == {OWNER, GUEST}
        # запись владельца не повреждена
        owner_mama = next(b for b in mamas if b["user_id"] == OWNER)
        assert owner_mama["day"] == 1 and owner_mama["month"] == 1


# ── Изоляция VK peer (через db._vk_peer_id_default) ───────────────────────
class TestVkPeerIsolation:
    def test_owner_gets_peer(self):
        from db import Db
        # владелец получает дефолтный peer (если файл с peer существует в проде)
        result = Db._vk_peer_id_default(OWNER)
        # либо число (peer настроен), либо None (файла нет) — но НЕ падение
        assert result is None or isinstance(result, int)

    def test_guest_gets_none(self):
        from db import Db
        # гость НИКОГДА не получает peer владельца
        assert Db._vk_peer_id_default(GUEST) is None

    def test_stranger_gets_none(self):
        from db import Db
        assert Db._vk_peer_id_default(STRANGER) is None
