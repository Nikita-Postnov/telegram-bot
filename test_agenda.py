"""Тесты ядра /agenda: парсер окна + отбор среза."""
from datetime import datetime, timezone, timedelta
import sys
sys.path.insert(0, ".")
import ask_core as C

TZ = timezone(timedelta(hours=3))
WED = datetime(2026, 7, 8, 12, 0, tzinfo=TZ)  # среда
def _ts(dt): return int(dt.timestamp())


def test_today():
    s, e, lbl = C.resolve_window("\u0447\u0442\u043e \u0441\u0435\u0433\u043e\u0434\u043d\u044f", WED)
    assert s.day == 8 and e.day == 8 and e.hour == 23


def test_tomorrow():
    s, e, lbl = C.resolve_window("\u0437\u0430\u0432\u0442\u0440\u0430", WED)
    assert s.day == 9


def test_weekend_from_wed():
    s, e, lbl = C.resolve_window("\u0432\u044b\u0445\u043e\u0434\u043d\u044b\u0435", WED)
    assert s.day == 11 and s.weekday() == 5 and e.day == 12 and e.weekday() == 6


def test_weekend_on_saturday():
    sat = datetime(2026, 7, 11, 10, 0, tzinfo=TZ)
    s, e, lbl = C.resolve_window("\u0432\u044b\u0445\u043e\u0434\u043d\u044b\u0435", sat)
    assert s.day == 11 and e.day == 12


def test_this_week():
    s, e, lbl = C.resolve_window("\u043d\u0430 \u044d\u0442\u043e\u0439 \u043d\u0435\u0434\u0435\u043b\u0435", WED)
    assert s.day == 8 and e.weekday() == 6


def test_next_week():
    s, e, lbl = C.resolve_window("\u0441\u043b\u0435\u0434\u0443\u044e\u0449\u0430\u044f \u043d\u0435\u0434\u0435\u043b\u044f", WED)
    assert s.weekday() == 0 and s.day == 13 and e.day == 19


def test_this_month():
    s, e, lbl = C.resolve_window("\u0432 \u044d\u0442\u043e\u043c \u043c\u0435\u0441\u044f\u0446\u0435", WED)
    assert s.day == 8 and e.day == 31 and e.month == 7


def test_n_days():
    s, e, lbl = C.resolve_window("\u043d\u0430 3 \u0434\u043d\u044f", WED)
    assert e.day == 10


def test_no_window():
    assert C.resolve_window("\u0447\u0442\u043e \u043f\u0440\u043e \u0440\u0430\u0431\u043e\u0442\u0443", WED) is None


def test_select_in_window():
    rows = [
        {"enabled": 1, "next_run_utc_ts": _ts(WED.replace(hour=15)), "text": "A"},
        {"enabled": 1, "next_run_utc_ts": _ts(WED + timedelta(days=5)), "text": "B"},
        {"enabled": 0, "next_run_utc_ts": _ts(WED.replace(hour=16)), "text": "C"},
    ]
    s, e, _ = C.resolve_window("\u0441\u0435\u0433\u043e\u0434\u043d\u044f", WED)
    got = C.select_reminders(rows, _ts(s), _ts(e))
    assert len(got) == 1 and got[0]["text"] == "A"


def test_select_sorted():
    rows = [
        {"enabled": 1, "next_run_utc_ts": _ts(WED.replace(hour=18)), "text": "\u0432\u0435\u0447\u0435\u0440"},
        {"enabled": 1, "next_run_utc_ts": _ts(WED.replace(hour=9)), "text": "\u0443\u0442\u0440\u043e"},
    ]
    s, e, _ = C.resolve_window("\u0441\u0435\u0433\u043e\u0434\u043d\u044f", WED)
    got = C.select_reminders(rows, _ts(s), _ts(e))
    assert [r["text"] for r in got] == ["\u0443\u0442\u0440\u043e", "\u0432\u0435\u0447\u0435\u0440"]


def test_format_strips_prefix():
    rows = [{"enabled": 1, "next_run_utc_ts": _ts(WED.replace(hour=9)),
             "text": "\u041d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u044e: \u0445\u043b\u0435\u0431"}]
    out = C.format_context(rows, TZ)
    assert "\u0445\u043b\u0435\u0431" in out and "\u041d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u044e:" not in out


def test_format_empty():
    assert "\u043d\u0435\u0442 \u043d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u043d\u0438\u0439" in C.format_context([], TZ)
