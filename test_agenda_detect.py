"""Тесты is_agenda_query — развод agenda / reminder / note / list."""
from datetime import datetime, timezone, timedelta
import sys
sys.path.insert(0, ".")
import ask_core as C

TZ = timezone(timedelta(hours=3))
WED = datetime(2026, 7, 8, 12, 0, tzinfo=TZ)


def test_agenda_weekend():
    assert C.is_agenda_query("\u043f\u043e\u043a\u0430\u0436\u0438 \u0447\u0442\u043e \u043d\u0430 \u0432\u044b\u0445\u043e\u0434\u043d\u044b\u0445", WED) is True


def test_agenda_week():
    assert C.is_agenda_query("\u043a\u0430\u043a\u0438\u0435 \u043f\u043b\u0430\u043d\u044b \u043d\u0430 \u043d\u0435\u0434\u0435\u043b\u044e", WED) is True


def test_agenda_tomorrow():
    assert C.is_agenda_query("\u0447\u0442\u043e \u043d\u0430 \u0437\u0430\u0432\u0442\u0440\u0430", WED) is True


def test_reminder_not_intercepted():
    assert C.is_agenda_query("\u043d\u0430\u043f\u043e\u043c\u043d\u0438 \u0432 \u0432\u044b\u0445\u043e\u0434\u043d\u044b\u0435 \u043f\u043e\u0437\u0432\u043e\u043d\u0438\u0442\u044c", WED) is False


def test_notzabud_not_intercepted():
    assert C.is_agenda_query("\u043d\u0435 \u0437\u0430\u0431\u0443\u0434\u044c \u0437\u0430\u0432\u0442\u0440\u0430 \u043f\u0440\u043e \u0432\u0440\u0430\u0447\u0430", WED) is False


def test_note_not_intercepted():
    assert C.is_agenda_query("\u0437\u0430\u043f\u0438\u0448\u0438 \u043a\u0443\u043f\u0438\u0442\u044c \u0445\u043b\u0435\u0431", WED) is False


def test_delete_not_intercepted():
    assert C.is_agenda_query("\u0443\u0434\u0430\u043b\u0438 \u043d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u043d\u0438\u0435 \u0437\u0430\u0432\u0442\u0440\u0430", WED) is False


def test_no_window_goes_to_list():
    assert C.is_agenda_query("\u043f\u043e\u043a\u0430\u0436\u0438 \u043d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u043d\u0438\u044f", WED) is False


def test_window_no_verb():
    assert C.is_agenda_query("\u0432 \u0432\u044b\u0445\u043e\u0434\u043d\u044b\u0435 \u0431\u0443\u0434\u0443 \u043e\u0442\u0434\u044b\u0445\u0430\u0442\u044c", WED) is False


def test_empty():
    assert C.is_agenda_query("", WED) is False
