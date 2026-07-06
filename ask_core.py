"""Ядро /agenda: парсер временного окна + отбор среза напоминаний. Чистые функции."""
from __future__ import annotations
from datetime import datetime, timedelta, date
import re


def resolve_window(query: str, now: datetime):
    """Распознаёт временное окно в вопросе. → (start_dt, end_dt, label) или None."""
    q = query.lower()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    def _end(d):
        return d.replace(hour=23, minute=59, second=59)

    if "\u0441\u0435\u0433\u043e\u0434\u043d" in q:
        return (today, _end(today), "\u0441\u0435\u0433\u043e\u0434\u043d\u044f")
    if "\u043f\u043e\u0441\u043b\u0435\u0437\u0430\u0432\u0442\u0440\u0430" in q:
        d = today + timedelta(days=2)
        return (d, _end(d), "\u043f\u043e\u0441\u043b\u0435\u0437\u0430\u0432\u0442\u0440\u0430")
    if "\u0437\u0430\u0432\u0442\u0440\u0430" in q:
        d = today + timedelta(days=1)
        return (d, _end(d), "\u0437\u0430\u0432\u0442\u0440\u0430")
    if "\u0432\u044b\u0445\u043e\u0434\u043d" in q:
        wd = today.weekday()
        sat = today + timedelta(days=(5 - wd) % 7)
        return (sat, _end(sat + timedelta(days=1)), "\u0432\u044b\u0445\u043e\u0434\u043d\u044b\u0435")
    if "\u0441\u043b\u0435\u0434\u0443\u044e\u0449" in q and "\u043d\u0435\u0434\u0435\u043b" in q:
        wd = today.weekday()
        nm = today + timedelta(days=(7 - wd))
        return (nm, _end(nm + timedelta(days=6)), "\u0441\u043b\u0435\u0434\u0443\u044e\u0449\u0430\u044f \u043d\u0435\u0434\u0435\u043b\u044f")
    if "\u043d\u0435\u0434\u0435\u043b" in q:
        wd = today.weekday()
        return (today, _end(today + timedelta(days=(6 - wd))), "\u044d\u0442\u0430 \u043d\u0435\u0434\u0435\u043b\u044f")
    if "\u043c\u0435\u0441\u044f\u0446" in q:
        if now.month == 12:
            nxt = date(now.year + 1, 1, 1)
        else:
            nxt = date(now.year, now.month + 1, 1)
        last = datetime.combine(nxt - timedelta(days=1), datetime.min.time(), tzinfo=now.tzinfo)
        return (today, _end(last), "\u044d\u0442\u043e\u0442 \u043c\u0435\u0441\u044f\u0446")
    m = re.search(r"(\d+)\s*\u0434\u043d", q)
    if m:
        n = int(m.group(1))
        return (today, _end(today + timedelta(days=n - 1)), f"{n} \u0434\u043d.")
    return None


def select_reminders(rows, start_ts, end_ts):
    sel = [r for r in rows
           if r.get("enabled") == 1
           and r.get("next_run_utc_ts") is not None
           and start_ts <= r["next_run_utc_ts"] <= end_ts]
    return sorted(sel, key=lambda r: r["next_run_utc_ts"])


def format_context(rows, tz):
    if not rows:
        return "(\u043d\u0435\u0442 \u043d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u043d\u0438\u0439 \u0432 \u044d\u0442\u043e\u043c \u043e\u043a\u043d\u0435)"
    lines = []
    for r in rows:
        dt = datetime.fromtimestamp(r["next_run_utc_ts"], tz)
        txt = (r.get("text") or "").removeprefix("\u041d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u044e: ")
        lines.append(f"- {dt.strftime('%d.%m %H:%M')} ({dt.strftime('%a')}): {txt}")
    return "\n".join(lines)



_AGENDA_VERBS = ('покажи', 'что на', 'что в', 'какие планы', 'какие дела', 'что запланировано', 'что предстоит', 'план на', 'планы на', 'расписание', 'чем занят')
_NOT_AGENDA = ('напомни', 'напомню', 'напомнить', 'не забудь', 'напоминание', 'запиши', 'сохрани', 'запомни', 'добавь', 'удали', 'создай')


def is_agenda_query(text, now):
    """True, если фраза — запрос расписания (глагол-запрос + окно), не команда создания."""
    t = (text or "").strip().lower()
    if not t:
        return False
    if any(t.startswith(v) for v in _NOT_AGENDA):
        return False
    if resolve_window(t, now) is None:
        return False
    if not any(v in t for v in _AGENDA_VERBS):
        return False
    return True
