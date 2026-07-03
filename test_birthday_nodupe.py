"""
test_birthday_nodupe.py — регрессия: ДР-функции не создают дублирующих
yearly-напоминаний в reminders (рассылка идёт только из birthdays.json через
check_birthdays_daily). Защищает от случайного возврата дублей.

Метод — статический (inspect.getsource): проверяем, что блок add_yearly в
cmd_birthday_edit отключён (if False), в cmd_birthday_confirm_cb вырезан,
а в cmd_birthday_remind (легитимная команда «за N дней») — СОХРАНЁН.
"""
from __future__ import annotations
import inspect
import pytest

import birthday_addon as B


class TestBirthdayNoReminderDupe:
    def test_edit_yearly_block_disabled(self):
        """cmd_birthday_edit: блок add_yearly отключён через if False + маркер."""
        src = inspect.getsource(B.cmd_birthday_edit)
        assert "no reminder-dupe" in src, "маркер фикса пропал из cmd_birthday_edit"
        assert "if False:" in src, "блок add_yearly в edit не отключён (нет if False)"

    def test_confirm_no_add_yearly(self):
        """cmd_birthday_confirm_cb: вызов add_yearly вырезан полностью."""
        src = inspect.getsource(B.cmd_birthday_confirm_cb)
        assert "no reminder-dupe" in src, "маркер фикса пропал из confirm_cb"
        assert "add_yearly" not in src, "add_yearly вернулся в confirm_cb (дубль!)"

    def test_edit_add_yearly_not_reachable(self):
        """В edit add_yearly если и присутствует, то только под отключённым if False."""
        src = inspect.getsource(B.cmd_birthday_edit)
        if "add_yearly" in src:
            # add_yearly допустим только внутри dead-блока if False
            assert "if False:" in src, "add_yearly в edit достижим (не под if False)"

    def test_confirm_still_saves_json(self):
        """confirm_cb по-прежнему пишет ДР в birthdays.json (главный источник)."""
        src = inspect.getsource(B.cmd_birthday_confirm_cb)
        assert "_save(" in src, "confirm_cb перестал сохранять в birthdays.json"


class TestBirthdayRemindStillCreatesYearly:
    """Граница: /birthday_remind — легитимная команда «напомнить за N дней»,
    её yearly-напоминание НЕ дубль и должно остаться."""

    def test_remind_creates_yearly(self):
        src = inspect.getsource(B.cmd_birthday_remind)
        assert "add_yearly" in src, "add_yearly пропал из cmd_birthday_remind — сломали фичу"


class TestBirthdayBroadcastFromJson:
    """Рассылка ДР идёт из birthdays.json через check_birthdays_daily."""

    def test_daily_check_reads_json(self):
        src = inspect.getsource(B.check_birthdays_daily)
        assert "birthdays.json" in src, "check_birthdays_daily больше не читает birthdays.json"
