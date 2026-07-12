"""Тесты /task-роутера: детектор времени + инъекция 9:00."""
import sys
sys.path.insert(0, ".")
import task_addon as T


def _d(text):
    return T.has_time_marker(text.split())


def test_day_marker_is_time():
    assert _d("\u0437\u0430\u0432\u0442\u0440\u0430 \u043a\u0443\u043f\u0438\u0442\u044c \u0445\u043b\u0435\u0431")


def test_no_marker_is_task():
    assert not _d("\u043a\u0443\u043f\u0438\u0442\u044c \u0445\u043b\u0435\u0431")
    assert not _d("\u043f\u043e\u043c\u044b\u0442\u044c \u043c\u0430\u0448\u0438\u043d\u0443")


def test_explicit_hour():
    assert _d("\u0437\u0430\u0432\u0442\u0440\u0430 \u0432 18 \u043a\u0443\u043f\u0438\u0442\u044c")
    assert _d("\u0432 18 \u043f\u043e\u0437\u0432\u043e\u043d\u0438\u0442\u044c")


def test_through_n():
    assert _d("\u0447\u0435\u0440\u0435\u0437 2 \u0434\u043d\u044f \u043f\u043e\u0437\u0432\u043e\u043d\u0438\u0442\u044c")


def test_daypart():
    assert _d("\u0441\u0435\u0433\u043e\u0434\u043d\u044f \u0432\u0435\u0447\u0435\u0440\u043e\u043c \u0432\u0441\u0442\u0440\u0435\u0447\u0430")


def test_weekday_bare():
    assert _d("\u043f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a \u043e\u0442\u0447\u0451\u0442")


def test_weekday_with_preposition():
    assert _d("\u0432 \u043f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a \u043e\u0442\u0447\u0451\u0442")


def test_day_after_tomorrow():
    assert _d("\u043f\u043e\u0441\u043b\u0435\u0437\u0430\u0432\u0442\u0440\u0430 \u0434\u0435\u0434\u043b\u0430\u0439\u043d")


def test_empty():
    assert not _d("")


# --- инъекция 9:00 ---
def test_inject_tomorrow():
    assert T._inject_default_hour("\u0437\u0430\u0432\u0442\u0440\u0430 \u043a\u0443\u043f\u0438\u0442\u044c".split()) == ["\u0437\u0430\u0432\u0442\u0440\u0430", "\u0432", "9", "\u043a\u0443\u043f\u0438\u0442\u044c"]


def test_inject_weekday_with_prep():
    # "в понедельник X" → "в понедельник в 9 X" (не ломать двойным "в")
    r = T._inject_default_hour("\u0432 \u043f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a \u043e\u0442\u0447\u0451\u0442".split())
    assert r == ["\u0432", "\u043f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a", "\u0432", "9", "\u043e\u0442\u0447\u0451\u0442"]


def test_inject_weekday_bare():
    r = T._inject_default_hour("\u043f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a \u043e\u0442\u0447\u0451\u0442".split())
    assert r == ["\u043f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a", "\u0432", "9", "\u043e\u0442\u0447\u0451\u0442"]


def test_explicit_hour_not_injected():
    # час явный → инъекция не нужна (проверяем через _has_explicit_hour)
    assert T._has_explicit_hour("\u0437\u0430\u0432\u0442\u0440\u0430 \u0432 18 X".split())
    assert not T._has_explicit_hour("\u0437\u0430\u0432\u0442\u0440\u0430 X".split())


def _strip(text):
    return T._strip_task_markers(text.split())


def test_strip_tag():
    # #список вырезается из текста напоминания
    assert _strip("купить хлеб #дом") == ["купить", "хлеб"]


def test_strip_leading_priority():
    # !срочно → срочно (первый токен)
    assert _strip("!срочно позвонить") == ["срочно", "позвонить"]


def test_strip_priority_after_hour():
    # после инъекции часа: завтра в 9 !срочно позвонить → ! вырезается
    args = "завтра в 9 !срочно позвонить".split()
    assert T._strip_task_markers(args) == ["завтра", "в", "9", "срочно", "позвонить"]


def test_strip_low_priority():
    assert _strip("?потом сделать") == ["потом", "сделать"]


def test_strip_keeps_clean_text():
    # чистый текст без маркеров не меняется
    assert _strip("купить хлеб") == ["купить", "хлеб"]


def test_strip_empty():
    assert T._strip_task_markers([]) == []


from datetime import date


def test_is_workday_weekend():
    assert not T._is_workday(date(2026, 7, 18))  # суббота
    assert not T._is_workday(date(2026, 7, 19))  # воскресенье


def test_is_workday_weekday():
    assert T._is_workday(date(2026, 7, 13))  # понедельник


def test_is_workday_holiday():
    # 1 января — праздник РФ
    assert not T._is_workday(date(2026, 1, 1))


def test_shift_saturday_to_monday():
    # суббота 18.07 → понедельник 20.07
    assert T._shift_to_workday(date(2026, 7, 18)) == date(2026, 7, 20)


def test_shift_sunday_to_monday():
    assert T._shift_to_workday(date(2026, 7, 19)) == date(2026, 7, 20)


def test_shift_workday_unchanged():
    # рабочий день не двигается
    assert T._shift_to_workday(date(2026, 7, 13)) == date(2026, 7, 13)


def test_apply_shift_weekend_replaces_marker():
    # "в субботу проверить" → ISO-дата понедельника + текст
    args = "\u0432 \u0441\u0443\u0431\u0431\u043e\u0442\u0443 \u043f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c".split()
    new_args, shifted = T._apply_workday_shift(args)
    # маркер (2 токена "в субботу") заменён на 1 ISO-токен
    assert shifted is not None
    assert new_args[0].count("-") == 2  # ISO YYYY-MM-DD
    assert new_args[1:] == ["\u043f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c"]


def test_apply_shift_no_marker():
    # нет дневного маркера → без изменений
    args = "\u043a\u0443\u043f\u0438\u0442\u044c \u0445\u043b\u0435\u0431".split()
    new_args, shifted = T._apply_workday_shift(args)
    assert shifted is None
    assert new_args == args
