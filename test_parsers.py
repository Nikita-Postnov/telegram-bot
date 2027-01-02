"""
test_parsers.py — unit-тесты для bot_parsers.py

Запуск: cd /root/telegram_bot && ./venv/bin/python -m pytest test_parsers.py -v
"""
from __future__ import annotations

import pytest
from datetime import datetime, timedelta, time
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Moscow")


# ── Helpers ──────────────────────────────────────────────

def _now():
    return datetime.now(tz=TZ)


# ── parse_natural_when_and_text ──────────────────────────

from bot_parsers import parse_natural_when_and_text


class TestParseNaturalOnce:
    """Одноразовые напоминания."""

    def test_iso_date_time(self):
        dt, text = parse_natural_when_and_text(
            ["2026-12-31", "23:59", "Новый", "год"],
            default_text="", require_text=True, user_tz=TZ,
        )
        assert dt.year == 2026 and dt.month == 12 and dt.day == 31
        assert dt.hour == 23 and dt.minute == 59
        assert text == "Новый год"

    @pytest.mark.parametrize("date_token,year,month,day", [
        ("24-01-2027", 2027, 1, 24),
        ("01-02-2027", 2027, 2, 1),
        ("29-02-2028", 2028, 2, 29),
        ("2027-01-24", 2027, 1, 24),
    ])
    def test_numeric_date_edit_is_exact_without_ai(self, monkeypatch, date_token, year, month, day):
        import bot_parsers
        def unexpected_ai(*args, **kwargs):
            pytest.fail("explicit numeric date must not be reinterpreted by AI")
        monkeypatch.setattr(bot_parsers, "_ai_parse_when_and_text", unexpected_ai)
        zone = ZoneInfo("Asia/Yekaterinburg")
        dt, text = parse_natural_when_and_text(
            [date_token, "09:00"], default_text="Запись 8 в 12:30",
            require_text=False, user_tz=zone,
        )
        assert dt == datetime(year, month, day, 9, 0, tzinfo=zone)
        assert text == "Запись 8 в 12:30"

    @pytest.mark.parametrize("date_token,time_token", [
        ("31-02-2027", "09:00"), ("29-02-2027", "09:00"),
        ("12-24-2027", "09:00"), ("2027-24-01", "09:00"),
        ("24-01-2027", "25:00"), ("24-01-2027", "09:60"),
    ])
    def test_invalid_numeric_date_edit_fails_without_ai(self, monkeypatch, date_token, time_token):
        import bot_parsers
        def unexpected_ai(*args, **kwargs):
            pytest.fail("invalid explicit date must not be guessed by AI")
        monkeypatch.setattr(bot_parsers, "_ai_parse_when_and_text", unexpected_ai)
        with pytest.raises(ValueError):
            parse_natural_when_and_text(
                [date_token, time_token], default_text="тест",
                require_text=False, user_tz=TZ,
            )

    def test_iso_date_no_time(self):
        dt, text = parse_natural_when_and_text(
            ["2026-12-25", "Рождество"],
            default_text="", require_text=True, user_tz=TZ,
        )
        assert dt.month == 12 and dt.day == 25
        assert dt.hour == 12  # default time
        assert text == "Рождество"

    def test_through_minutes(self):
        before = _now()
        dt, text = parse_natural_when_and_text(
            ["через", "30", "минут", "тест"],
            default_text="", require_text=True, user_tz=TZ,
        )
        after = _now()
        expected_min = before + timedelta(minutes=30)
        expected_max = after + timedelta(minutes=30)
        assert expected_min <= dt <= expected_max
        assert text == "тест"

    def test_through_hours(self):
        before = _now()
        dt, text = parse_natural_when_and_text(
            ["через", "2", "часа", "встреча"],
            default_text="", require_text=True, user_tz=TZ,
        )
        diff = (dt - _now()).total_seconds()
        assert 7100 < diff < 7300  # ~2 hours
        assert text == "встреча"

    def test_through_days_keeps_time(self):
        # "через N дней" сохраняет ТЕКУЩЕЕ время суток (не сбрасывает на дефолт)
        before = _now()
        dt, text = parse_natural_when_and_text(
            ["через", "3", "дня", "позвонить"],
            default_text="", require_text=True, user_tz=TZ,
        )
        after = _now()
        assert before + timedelta(days=3) <= dt <= after + timedelta(days=3)
        assert text == "позвонить"

    def test_through_days_plural(self):
        before = _now()
        dt, text = parse_natural_when_and_text(
            ["через", "5", "дней", "проверить"],
            default_text="", require_text=True, user_tz=TZ,
        )
        after = _now()
        assert before + timedelta(days=5) <= dt <= after + timedelta(days=5)
        assert text == "проверить"

    def test_days_not_confused_with_time_of_day(self):
        # "в 3 дня" — это 15:00 (время суток), НЕ интервал
        dt, text = parse_natural_when_and_text(
            ["в", "3", "дня", "позвонить"],
            default_text="", require_text=True, user_tz=TZ,
        )
        assert dt.hour == 15 and dt.minute == 0
        assert text == "позвонить"

    def test_two_oclock_afternoon_still_works(self):
        # регресс: "завтра в 2 часа дня" = 14:00 (время суток не сломано фиксом "через N дня")
        dt, text = parse_natural_when_and_text(
            ["завтра", "в", "2", "часа", "дня", "встреча"],
            default_text="", require_text=True, user_tz=TZ,
        )
        assert dt.hour == 14 and dt.minute == 0
        assert text == "встреча"

    def test_through_half_hour(self):
        before = _now()
        dt, text = parse_natural_when_and_text(
            ["через", "полчаса", "кофе"],
            default_text="", require_text=True, user_tz=TZ,
        )
        diff = (dt - before).total_seconds()
        assert 1790 < diff < 1810
        assert text == "кофе"

    def test_through_one_and_half_hours(self):
        before = _now()
        dt, text = parse_natural_when_and_text(
            ["через", "полтора", "часа", "обед"],
            default_text="", require_text=True, user_tz=TZ,
        )
        diff = (dt - before).total_seconds()
        assert 5390 < diff < 5410  # ~90 min
        assert text == "обед"

    def test_through_week(self):
        before = _now()
        dt, text = parse_natural_when_and_text(
            ["через", "неделю", "проверка"],
            default_text="", require_text=True, user_tz=TZ,
        )
        diff = (dt - before).total_seconds()
        assert 604700 < diff < 604900  # ~7 days
        assert text == "проверка"

    def test_through_n_weeks(self):
        before = _now()
        dt, text = parse_natural_when_and_text(
            ["через", "2", "недели", "дедлайн"],
            default_text="", require_text=True, user_tz=TZ,
        )
        diff = (dt - before).total_seconds()
        assert 1209500 < diff < 1209700
        assert text == "дедлайн"

    def test_empty_args_raises(self):
        with pytest.raises(ValueError):
            parse_natural_when_and_text(
                [], default_text="", require_text=True, user_tz=TZ,
            )

    def test_no_text_raises(self):
        with pytest.raises(ValueError):
            parse_natural_when_and_text(
                ["через", "5", "минут"],
                default_text="", require_text=True, user_tz=TZ,
            )

    def test_default_text_used(self):
        dt, text = parse_natural_when_and_text(
            ["через", "5", "минут"],
            default_text="fallback", require_text=True, user_tz=TZ,
        )
        assert text == "fallback"

    def test_in_english(self):
        before = _now()
        dt, text = parse_natural_when_and_text(
            ["in", "10", "minutes", "test"],
            default_text="", require_text=True, user_tz=TZ,
        )
        diff = (dt - before).total_seconds()
        assert 590 < diff < 610
        assert text == "test"


# ── parse_every_interval_and_text ────────────────────────

from bot_parsers import parse_every_interval_and_text


class TestParseEveryInterval:
    """Повторяющиеся интервальные напоминания."""

    def test_every_30_minutes(self):
        sec, anchor, text = parse_every_interval_and_text(
            ["каждые", "30", "минут", "пить", "воду"],
            default_text="", require_text=True,
        )
        assert sec == 1800
        assert text == "пить воду"

    def test_every_hour(self):
        sec, anchor, text = parse_every_interval_and_text(
            ["каждый", "час", "разминка"],
            default_text="", require_text=True,
        )
        assert sec == 3600
        assert text == "разминка"

    def test_every_2_hours(self):
        sec, anchor, text = parse_every_interval_and_text(
            ["каждые", "2", "часа", "перерыв"],
            default_text="", require_text=True,
        )
        assert sec == 7200
        assert text == "перерыв"

    def test_every_day(self):
        sec, anchor, text = parse_every_interval_and_text(
            ["каждый", "день", "зарядка"],
            default_text="", require_text=True,
        )
        assert sec == 86400
        assert text == "зарядка"

    def test_no_text_raises(self):
        with pytest.raises(ValueError):
            parse_every_interval_and_text(
                ["каждые", "5", "минут"],
                default_text="", require_text=True,
            )


# ── parse_weekly_weekday_time_and_text ───────────────────

from bot_parsers import parse_weekly_weekday_time_and_text


class TestParseWeekly:
    """Еженедельные напоминания по дню недели."""

    def test_sunday(self):
        wd, t, text = parse_weekly_weekday_time_and_text(
            ["каждое", "воскресенье", "10:00", "уборка"],
            default_text="", require_text=True,
        )
        assert wd == 6  # Sunday
        assert t == time(10, 0)
        assert text == "уборка"

    def test_monday_short(self):
        wd, t, text = parse_weekly_weekday_time_and_text(
            ["каждый", "пн", "09:00", "планёрка"],
            default_text="", require_text=True,
        )
        assert wd == 0  # Monday
        assert t == time(9, 0)
        assert text == "планёрка"


# ── parse_multi_weekly_time_and_text ─────────────────────

from bot_parsers import parse_multi_weekly_time_and_text


class TestParseMultiWeekly:
    """Напоминания по нескольким дням недели."""

    def test_mon_wed_fri(self):
        weekdays, t, text = parse_multi_weekly_time_and_text(
            ["каждые", "пн,ср,пт", "09:00", "тренировка"],
            default_text="", require_text=True,
        )
        assert sorted(weekdays) == [0, 2, 4]
        assert t == time(9, 0)
        assert text == "тренировка"


# ── parse_monthly_day_time_and_text ──────────────────────

from bot_parsers import parse_monthly_day_time_and_text


class TestParseMonthly:
    """Ежемесячные напоминания."""

    def test_15th(self):
        day, t, text = parse_monthly_day_time_and_text(
            ["каждый", "15", "числа", "10:00", "аренда"],
            default_text="", require_text=True,
        )
        assert day == 15
        assert t == time(10, 0)
        assert text == "аренда"


# ── parse_yearly_spec_and_text ───────────────────────────

from bot_parsers import parse_yearly_spec_and_text


class TestParseYearly:
    """Ежегодные напоминания."""

    def test_new_year(self):
        mo, day, t, text = parse_yearly_spec_and_text(
            ["каждый", "год", "1", "января", "12:00", "Новый", "год"],
            default_text="", require_text=True,
        )
        assert mo == 1 and day == 1
        assert t == time(12, 0)
        assert text == "Новый год"

    def test_march_8(self):
        mo, day, t, text = parse_yearly_spec_and_text(
            ["каждый", "год", "8", "марта", "09:00", "поздравить"],
            default_text="", require_text=True,
        )
        assert mo == 3 and day == 8
        assert t == time(9, 0)
        assert text == "поздравить"


def test_regression_dotted_today_time():
    """«сегодня в 14.00 текст» (точка вместо двоеточия) должно парситься как 14:00, не падать в DEFAULT 12:00."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    args = ['сегодня', 'в', '14.00', 'написать', 'папе', 'про', 'сифон']
    dt, text = _parse_natural_regex(args, default_text="", require_text=True, user_tz=tz)
    assert dt.hour == 14, f"expected 14:00, got {dt.hour:02d}:{dt.minute:02d}"
    assert dt.minute == 0
    assert text == "написать папе про сифон", f"got: {text!r}"


def test_regression_colon_today_time():
    """Канонический формат «в 14:00» работал и должен продолжать работать."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    args = ['сегодня', 'в', '14:00', 'тест']
    dt, text = _parse_natural_regex(args, default_text="", require_text=True, user_tz=tz)
    assert dt.hour == 14
    assert dt.minute == 0
    assert text == "тест"


def test_regression_comma_after_colloquial_time():
    """«сегодня в 2 часа дня, тест, точки» — запятая после времени не должна ломать парсинг."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    args = ['сегодня', 'в', '2', 'часа', 'дня,', 'тест,', 'точки']
    dt, text = _parse_natural_regex(args, default_text="", require_text=True, user_tz=tz)
    assert dt.hour == 14, f"expected 14:00, got {dt.hour:02d}:{dt.minute:02d}"
    assert dt.minute == 0
    assert "тест" in text and "точки" in text, f"text={text!r}"


def test_regression_evening_dotted_time():
    """«сегодня в 6.30 вечера тест» должно стать 18:30 (PM-сдвиг)."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    args = ['сегодня', 'в', '6.30', 'вечера', 'тест']
    dt, text = _parse_natural_regex(args, default_text="", require_text=True, user_tz=tz)
    assert dt.hour == 18, f"expected 18:30, got {dt.hour:02d}:{dt.minute:02d}"
    assert dt.minute == 30
    assert text == "тест", f"text={text!r}"


def test_regression_evening_colon_time():
    """«сегодня в 6:30 вечера тест» (двоеточие) — тоже 18:30."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    args = ['сегодня', 'в', '6:30', 'вечера', 'тест']
    dt, text = _parse_natural_regex(args, default_text="", require_text=True, user_tz=tz)
    assert dt.hour == 18
    assert dt.minute == 30
    assert text == "тест"


def test_regression_morning_colon_time():
    """«сегодня в 6:30 утра тест» — должно остаться 06:30 (AM)."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    args = ['сегодня', 'в', '6:30', 'утра', 'тест']
    dt, text = _parse_natural_regex(args, default_text="", require_text=True, user_tz=tz)
    assert dt.hour == 6
    assert dt.minute == 30
    assert text == "тест"


def test_regression_today_through_hours():
    """баг: «сегодня через 4 часа» давал DEFAULT 12:00 вместо now+4ч (порог >=5 → >=4)."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    before = datetime.now(tz=tz)
    dt, text = _parse_natural_regex(
        ["сегодня", "через", "4", "часа"],
        default_text="напоминание", require_text=False, user_tz=tz,
    )
    diff = (dt - before).total_seconds()
    assert 4 * 3600 - 100 < diff < 4 * 3600 + 100, f"expected ~4h, got {diff}s ({dt})"
    assert text == "напоминание"


def test_regression_today_through_with_text():
    """«сегодня через 4 часа купить хлеб» → now+4ч, текст сохранён."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    before = datetime.now(tz=tz)
    dt, text = _parse_natural_regex(
        ["сегодня", "через", "4", "часа", "купить", "хлеб"],
        default_text="", require_text=True, user_tz=tz,
    )
    diff = (dt - before).total_seconds()
    assert 4 * 3600 - 100 < diff < 4 * 3600 + 100, f"expected ~4h, got {diff}s"
    assert text == "купить хлеб"


def test_regression_tomorrow_through_hours():
    """«завтра через 2 часа» — та же ветка, была сломана тем же порогом → now+26ч."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    before = datetime.now(tz=tz)
    dt, text = _parse_natural_regex(
        ["завтра", "через", "2", "часа"],
        default_text="x", require_text=False, user_tz=tz,
    )
    diff = (dt - before).total_seconds()
    assert 26 * 3600 - 100 < diff < 26 * 3600 + 100, f"expected ~26h, got {diff}s ({dt})"


def test_regression_today_plain_still_default_noon():
    """обратная регрессия: «сегодня купить хлеб» (без «через») → сегодня 12:00 DEFAULT."""
    from bot_parsers import _parse_natural_regex
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Moscow")
    dt, text = _parse_natural_regex(
        ["сегодня", "купить", "хлеб"],
        default_text="", require_text=True, user_tz=tz,
    )
    assert (dt.hour, dt.minute) == (12, 0), f"expected 12:00, got {dt.hour:02d}:{dt.minute:02d}"
    assert text == "купить хлеб"
