"""
subs_core.py — ядро подписок и регулярных платежей (ТОЛЬКО stdlib).

Используется и ботом (subs_addon.py), и dashboard (MiniApp, /api/subs), поэтому
здесь нельзя импортировать PTB, config и прочий код бота.
Даты, разбор текста, хранилище (таблица subscriptions в reminders.db), рендер.
"""
from __future__ import annotations

import calendar
import re
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

DB_PATH: Path = Path("/root/telegram_bot/Data/reminders.db")   # бот/дашборд могут переопределить
DEFAULT_TZ = "Europe/Moscow"
REMIND_HOUR = 10          # не раньше 10:00 по поясу пользователя
MAX_SUBS_PER_USER = 100
DEFAULT_REMIND_BEFORE = 2

_lock = threading.Lock()

# ─────────────────────────────────────────────
#  Даты и периоды (чистые функции, покрыты тестами)
# ─────────────────────────────────────────────

PERIOD_LABEL = {"month": "в месяц", "year": "в год", "week": "в неделю"}
CUR_SIGN = {"RUB": "₽", "USD": "$", "EUR": "€"}


def _clamp_day(y: int, m: int, d: int) -> date:
    return date(y, m, min(d, calendar.monthrange(y, m)[1]))


def _add_months(d: date, n: int, anchor_day: int) -> date:
    idx = d.year * 12 + (d.month - 1) + n
    return _clamp_day(idx // 12, idx % 12 + 1, anchor_day)


def advance(d: date, period: str, anchor_day: Optional[int] = None,
            anchor_month: Optional[int] = None) -> date:
    """Следующая дата списания после d (на один период вперёд)."""
    if period == "month":
        return _add_months(d, 1, anchor_day or d.day)
    if period == "year":
        m = anchor_month or d.month
        return _clamp_day(d.year + 1, m, anchor_day or d.day)
    if period == "week":
        return d + timedelta(days=7)
    if period.startswith("days:"):
        return d + timedelta(days=max(1, int(period[5:])))
    raise ValueError(f"unknown period {period!r}")


def first_charge(today: date, period: str, anchor_day: Optional[int],
                 anchor_month: Optional[int]) -> date:
    """Ближайшая дата списания >= today по якорю; без якоря — через один период."""
    if period == "month" and anchor_day:
        cand = _clamp_day(today.year, today.month, anchor_day)
        return cand if cand >= today else _add_months(cand, 1, anchor_day)
    if period == "year" and anchor_day and anchor_month:
        cand = _clamp_day(today.year, anchor_month, anchor_day)
        return cand if cand >= today else _clamp_day(today.year + 1, anchor_month, anchor_day)
    return advance(today, period, anchor_day or today.day, anchor_month or today.month)


def roll_forward(d: date, today: date, period: str, anchor_day, anchor_month) -> date:
    """Сдвигает прошедшую дату вперёд, пока она не станет >= today."""
    guard = 0
    while d < today and guard < 1000:
        d = advance(d, period, anchor_day, anchor_month)
        guard += 1
    return d


def monthly_equivalent(amount: float, period: str) -> float:
    if period == "month":
        return amount
    if period == "year":
        return amount / 12
    if period == "week":
        return amount * 52 / 12
    if period.startswith("days:"):
        return amount * 365.25 / 12 / max(1, int(period[5:]))
    return amount


def period_label(period: str) -> str:
    if period.startswith("days:"):
        return f"каждые {period[5:]} дн."
    return PERIOD_LABEL.get(period, period)


def fmt_money(amount: float, cur: str) -> str:
    s = f"{amount:,.2f}".replace(",", " ").replace(".00", "")
    return f"{s} {CUR_SIGN.get(cur, cur)}"


# ─────────────────────────────────────────────
#  Разбор свободного текста
# ─────────────────────────────────────────────

_CUR_RE = (r"(₽|руб(?:лей|ля|ль|\.)?|р\.?(?=\s|$)|rub|\$|usd|долл(?:аров|ара|ар)?|"
           r"€|eur|евро)")
_AMOUNT_RE = re.compile(
    r"(?<![\d.])(?P<cur1>\$|€)?\s?(?P<num>\d{1,7}(?:[.,]\d{1,2})?)(?![\d.])\s?"
    r"(?P<cur2>" + _CUR_RE[1:-1] + r")?", re.I)
# «оплачено до 12.03.2028», «оплачен по 01.02», «оплачено до 2028 года»
_PAID_DATE_RE = re.compile(
    r"(?:оплачен[оаы]?\s+)?(?:до|по)\s+(\d{1,2})\.(\d{1,2})(?:\.(\d{2}|\d{4}))?(?!\d)", re.I)
_PAID_YEAR_RE = re.compile(r"(?:оплачен[оаы]?\s+)?(?:до|по)\s+(20\d{2})(?:\s*(?:года|год|г\.?))?(?!\d)", re.I)
_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?!\d)")
_DAY_RE = re.compile(r"(?<!\d)(\d{1,2})\s?(?:-?го|-?е|\s?числа)(?!\w)", re.I)
_DAYS_N_RE = re.compile(r"кажды[ей]\s+(\d{1,3})\s+д(?:ень|ня|ней)", re.I)
_REMIND_RE = re.compile(r"за\s+(\d{1,2})\s+д(?:ень|ня|ней)", re.I)


def _cur_from(tok: Optional[str]) -> Optional[str]:
    if not tok:
        return None
    t = tok.lower()
    if t in ("$", "usd") or t.startswith("долл"):
        return "USD"
    if t in ("€", "eur", "евро"):
        return "EUR"
    return "RUB"


def _safe_date(y: int, m: int, d: int) -> Optional[date]:
    try:
        return _clamp_day(y, m, d) if 1 <= m <= 12 and 1 <= d <= 31 else None
    except Exception:
        return None


def parse_sub_text(text: str, today: Optional[date] = None) -> Optional[dict]:
    """Разбирает «название сумма [валюта] [период] [день] [за N дней] [оплачено до …]».

    Возвращает dict(name, amount, currency, period, anchor_day, anchor_month,
    remind_before, next_charge) или None, если не нашлось суммы или названия.
    next_charge — ISO-дата, если указано «оплачено до …», иначе None.
    """
    today = today or date.today()
    src = " " + (text or "").strip() + " "
    low = src.lower()
    work = src

    remind_before = DEFAULT_REMIND_BEFORE
    m = _REMIND_RE.search(work)
    if m:
        remind_before = min(30, int(m.group(1)))
        work = work[:m.start()] + " " + work[m.end():]

    paid_until = None
    paid_year = None
    m = _PAID_DATE_RE.search(work)
    if m:
        y = m.group(3)
        y = (2000 + int(y) if len(y) == 2 else int(y)) if y else None
        d0 = _safe_date(y or today.year, int(m.group(2)), int(m.group(1)))
        if d0 and not y and d0 < today:
            d0 = _safe_date(today.year + 1, int(m.group(2)), int(m.group(1)))
        if d0:
            paid_until = d0
            work = work[:m.start()] + " " + work[m.end():]
    else:
        m = _PAID_YEAR_RE.search(work)
        if m:
            paid_year = int(m.group(1))
            work = work[:m.start()] + " " + work[m.end():]
    low = work.lower()

    period = "month"
    m = _DAYS_N_RE.search(work)
    if m:
        period = f"days:{max(1, int(m.group(1)))}"
        work = work[:m.start()] + " " + work[m.end():]
    elif re.search(r"год|ежегодн|годов", low):
        period = "year"
    elif re.search(r"недел|еженедел", low):
        period = "week"

    anchor_day = anchor_month = None
    m = _DATE_RE.search(work)
    if m and 1 <= int(m.group(1)) <= 31 and 1 <= int(m.group(2)) <= 12:
        anchor_day, anchor_month = int(m.group(1)), int(m.group(2))
        work = work[:m.start()] + " " + work[m.end():]
    else:
        m = _DAY_RE.search(work)
        if m and 1 <= int(m.group(1)) <= 31:
            anchor_day = int(m.group(1))
            work = work[:m.start()] + " " + work[m.end():]

    # сумма: число с валютой, иначе последнее число («Яндекс 360 299» → 299)
    amount = currency = None
    found = list(_AMOUNT_RE.finditer(work))
    pick = next((m for m in found if m.group("cur1") or m.group("cur2")), None)
    if pick is None and found:
        pick = found[-1]
    if pick is not None:
        amount = float(pick.group("num").replace(",", "."))
        currency = _cur_from(pick.group("cur1") or pick.group("cur2")) or "RUB"
        work = work[:pick.start()] + " " + work[pick.end():]
    if amount is None or amount <= 0:
        return None

    # убрать служебные слова, остаток = название
    junk = (r"\b(?:каждый|каждую|каждое|каждые|ежемесячн\w*|еженедельн\w*|ежегодн\w*|"
            r"в|во|на|по|месяц\w*|мес\.?|год\w*|недел\w*|числа|подписк\w*|"
            r"платёж|платеж|списани\w*|спишется|оплата)\b")
    name = re.sub(junk, " ", work, flags=re.I)
    name = re.sub(r"[,;:]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip(" -—.")
    if not name:
        return None
    name = name[:1].upper() + name[1:]
    if paid_year and not paid_until:
        # «до 2028»: тот же день/месяц, что у якоря (или сегодняшние), в указанном году
        paid_until = _safe_date(paid_year, anchor_month or today.month, anchor_day or today.day)
    if paid_until and paid_until < today:
        paid_until = None
    if period != "year":
        anchor_month = None
    return {
        "name": name[:80], "amount": round(amount, 2), "currency": currency,
        "period": period, "anchor_day": anchor_day, "anchor_month": anchor_month,
        "remind_before": remind_before,
        "next_charge": paid_until.isoformat() if paid_until else None,
    }


# ─────────────────────────────────────────────
#  Хранилище
# ─────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid INTEGER NOT NULL,
    name TEXT NOT NULL,
    amount REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'RUB',
    period TEXT NOT NULL DEFAULT 'month',
    anchor_day INTEGER,
    anchor_month INTEGER,
    next_charge TEXT NOT NULL,
    remind_before INTEGER NOT NULL DEFAULT 2,
    category TEXT,
    note TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    remind_state TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subs_uid ON subscriptions(uid);
"""

_COLS = ("id", "uid", "name", "amount", "currency", "period", "anchor_day",
         "anchor_month", "next_charge", "remind_before", "category", "note",
         "status", "remind_state", "created_at")


def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(str(DB_PATH), timeout=10)
    c.execute("PRAGMA busy_timeout=10000;")
    return c


def init_db() -> None:
    with _lock, _connect() as c:
        c.executescript(_SCHEMA)


def _row(r) -> dict:
    return dict(zip(_COLS, r)) if r else None


def planned_first(d: dict, today: date) -> date:
    """Первое списание для новой записи: «оплачено до» если задано, иначе по якорю."""
    nc = d.get("next_charge")
    if nc:
        nd = date.fromisoformat(nc) if isinstance(nc, str) else nc
        if nd >= today:
            return nd
    return first_charge(today, d["period"], d.get("anchor_day"), d.get("anchor_month"))


def db_add(uid: int, d: dict, today: date) -> int:
    nxt = planned_first(d, today)
    anchor_day = d.get("anchor_day") or nxt.day
    anchor_month = d.get("anchor_month") or (nxt.month if d["period"] == "year" else None)
    with _lock, _connect() as c:
        n = c.execute("SELECT COUNT(*) FROM subscriptions WHERE uid=? AND status!='cancelled'",
                      (uid,)).fetchone()[0]
        if n >= MAX_SUBS_PER_USER:
            raise ValueError("limit")
        cur = c.execute(
            "INSERT INTO subscriptions(uid,name,amount,currency,period,anchor_day,anchor_month,"
            "next_charge,remind_before,status,remind_state,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,'active','',?)",
            (uid, d["name"], d["amount"], d["currency"], d["period"], anchor_day,
             anchor_month, nxt.isoformat(), int(d.get("remind_before", DEFAULT_REMIND_BEFORE)),
             datetime.utcnow().isoformat(timespec="seconds")))
        return cur.lastrowid


def db_list(uid: int, include_cancelled: bool = False) -> list[dict]:
    q = "SELECT " + ",".join(_COLS) + " FROM subscriptions WHERE uid=?"
    if not include_cancelled:
        q += " AND status!='cancelled'"
    q += " ORDER BY status='paused', next_charge, id"
    with _lock, _connect() as c:
        return [_row(r) for r in c.execute(q, (uid,)).fetchall()]


def db_get(uid: int, sid: int) -> Optional[dict]:
    with _lock, _connect() as c:
        r = c.execute("SELECT " + ",".join(_COLS) + " FROM subscriptions WHERE id=? AND uid=?",
                      (sid, uid)).fetchone()
    return _row(r)


def db_update(uid: int, sid: int, **fields) -> bool:
    allowed = {"status", "next_charge", "remind_state", "remind_before", "name", "amount"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return False
    sets = ",".join(f"{k}=?" for k in fields)
    with _lock, _connect() as c:
        cur = c.execute(f"UPDATE subscriptions SET {sets} WHERE id=? AND uid=?",
                        (*fields.values(), sid, uid))
        return cur.rowcount == 1


def db_delete(uid: int, sid: int) -> bool:
    with _lock, _connect() as c:
        return c.execute("DELETE FROM subscriptions WHERE id=? AND uid=?",
                         (sid, uid)).rowcount == 1


def db_all_active() -> list[dict]:
    with _lock, _connect() as c:
        return [_row(r) for r in c.execute(
            "SELECT " + ",".join(_COLS) + " FROM subscriptions WHERE status='active'").fetchall()]


def user_tz(uid: int) -> ZoneInfo:
    try:
        with _lock, _connect() as c:
            r = c.execute("SELECT timezone FROM user_settings WHERE user_id=?", (uid,)).fetchone()
        if r and r[0]:
            return ZoneInfo(str(r[0]))
    except Exception:
        pass
    return ZoneInfo(DEFAULT_TZ)


def mark_paid(uid: int, sid: int, today: date) -> Optional[date]:
    s = db_get(uid, sid)
    if not s:
        return None
    nxt = advance(date.fromisoformat(s["next_charge"]), s["period"],
                  s["anchor_day"], s["anchor_month"])
    nxt = roll_forward(nxt, today, s["period"], s["anchor_day"], s["anchor_month"])
    db_update(uid, sid, next_charge=nxt.isoformat(), remind_state="")
    return nxt

def mark_paid_for_due(uid: int, sid: int, due_date: date, today: date) -> Optional[date]:
    """Подтверждаем ТОЛЬКО сегодняшнее списание из датированного уведомления.

    Проверка срока и изменение БД атомарны. Старые кнопки, будущие даты,
    повторные нажатия и запросы другого пользователя ничего не изменяют.
    """
    if due_date != today:
        return None
    with _lock, _connect() as c:
        row = c.execute(
            "SELECT next_charge, period, anchor_day, anchor_month "
            "FROM subscriptions WHERE id=? AND uid=? AND status='active'",
            (sid, uid),
        ).fetchone()
        if row is None or row[0] != due_date.isoformat():
            return None
        _old, period, anchor_day, anchor_month = row
        next_charge = advance(due_date, period, anchor_day, anchor_month)
        if next_charge <= today:
            return None
        changed = c.execute(
            "UPDATE subscriptions SET next_charge=?, remind_state='' "
            "WHERE id=? AND uid=? AND status='active' AND next_charge=?",
            (next_charge.isoformat(), sid, uid, due_date.isoformat()),
        )
        if changed.rowcount != 1:
            return None
        return next_charge


UPCOMING_DAYS = 30


def upcoming(subs: list[dict], today: date, days: int = UPCOMING_DAYS) -> dict:
    """Реальные списания в ближайшие `days` дней (без усреднения по месяцам).

    Возвращает {"total": {валюта: сумма}, "count": N, "next": sub|None}.
    next — активная подписка с самой ранней датой списания.
    """
    end = today + timedelta(days=days)
    total: dict[str, float] = {}
    count = 0
    nxt = None
    for s in subs:
        if s["status"] != "active":
            continue
        d = date.fromisoformat(s["next_charge"])
        if nxt is None or d < date.fromisoformat(nxt["next_charge"]):
            nxt = s
        guard = 0
        while today <= d <= end and guard < 400:
            total[s["currency"]] = total.get(s["currency"], 0.0) + s["amount"]
            count += 1
            d = advance(d, s["period"], s["anchor_day"], s["anchor_month"])
            guard += 1
    return {"total": total, "count": count, "next": nxt}


def fmt_totals(tot: dict) -> str:
    return " + ".join(fmt_money(v, k) for k, v in sorted(tot.items())) if tot else "0 ₽"


def monthly_totals(subs: list[dict]) -> dict:
    tot: dict[str, float] = {}
    for s in subs:
        if s["status"] != "active":
            continue
        tot[s["currency"]] = tot.get(s["currency"], 0.0) + monthly_equivalent(s["amount"], s["period"])
    return tot


def due_action(s: dict, today: date) -> Optional[str]:
    """Какое напоминание пора слать: 'day', 'pre' или None."""
    d = date.fromisoformat(s["next_charge"])
    left = (d - today).days
    st = s.get("remind_state") or ""
    if left == 0 and st != f"day:{d}":
        return "day"
    if 0 < left <= int(s["remind_before"]) and st not in (f"pre:{d}", f"day:{d}"):
        return "pre"
    return None


# ─────────────────────────────────────────────
#  Рендер
# ─────────────────────────────────────────────

_RU_MON = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]


def fmt_date(d: date, today: Optional[date] = None) -> str:
    s = f"{d.day} {_RU_MON[d.month - 1]}"
    if today is not None and d.year != today.year:
        s += f" {d.year}"
    if today is not None:
        left = (d - today).days
        if left == 0:
            s += " (сегодня)"
        elif left == 1:
            s += " (завтра)"
        elif 1 < left <= 7:
            s += f" (через {left} дн.)"
    return s


def render_card(d: dict, today: date) -> str:
    nxt = planned_first(d, today)
    head = "Оплачено до" if d.get("next_charge") else "Ближайшее списание"
    return (f"💳 <b>{_esc(d['name'])}</b>\n"
            f"Сумма: {fmt_money(d['amount'], d['currency'])} {period_label(d['period'])}\n"
            f"{head}: {fmt_date(nxt, today)}\n"
            f"Напомню за {d['remind_before']} дн. и в день списания.")


def render_list(subs: list[dict], today: date) -> str:
    if not subs:
        return ("💳 Подписок пока нет.\n\n"
                "Добавить: <code>/sub яндекс плюс 399 каждый месяц 15-го</code>")
    lines = ["💳 <b>Подписки и платежи</b>", ""]
    for i, s in enumerate(subs, 1):
        mark = "⏸ " if s["status"] == "paused" else ""
        lines.append(f"{i}. {mark}<b>{_esc(s['name'])}</b> — "
                     f"{fmt_money(s['amount'], s['currency'])} {period_label(s['period'])}, "
                     f"{fmt_date(date.fromisoformat(s['next_charge']), today)}")
    up = upcoming(subs, today)
    if up["next"]:
        n = up["next"]
        lines += ["", f"Ближайшее: <b>{_esc(n['name'])}</b> — {fmt_money(n['amount'], n['currency'])}, "
                      f"{fmt_date(date.fromisoformat(n['next_charge']), today)}"]
        lines.append(f"За {UPCOMING_DAYS} дней спишется: {fmt_totals(up['total'])}")
    return "\n".join(lines)


def render_item(s: dict, today: date) -> str:
    st = {"active": "активна", "paused": "на паузе", "cancelled": "отменена"}.get(s["status"], s["status"])
    return (f"💳 <b>{_esc(s['name'])}</b>\n"
            f"{fmt_money(s['amount'], s['currency'])} {period_label(s['period'])}\n"
            f"Следующее списание: {fmt_date(date.fromisoformat(s['next_charge']), today)}\n"
            f"Напоминание: за {s['remind_before']} дн. · Статус: {st}")


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")




def today_for(uid: int) -> date:
    return datetime.now(tz=user_tz(uid)).date()


def to_public(s: dict, today: date) -> dict:
    """Запись для API MiniApp: + человекочитаемые поля."""
    d = date.fromisoformat(s["next_charge"])
    return {
        **{k: s[k] for k in ("id", "name", "amount", "currency", "period", "anchor_day",
                             "anchor_month", "next_charge", "remind_before", "status")},
        "days_left": (d - today).days,
        "next_label": fmt_date(d, today),
        "period_label": period_label(s["period"]),
        "amount_label": fmt_money(s["amount"], s["currency"]),
    }


def collect_due(now_utc: Optional[datetime] = None) -> list[tuple[dict, str, date]]:
    """Прокручивает прошедшие даты и возвращает [(sub, 'pre'|'day', today)] к отправке."""
    now_utc = now_utc or datetime.now(tz=ZoneInfo("UTC"))
    out = []
    tz_cache: dict[int, ZoneInfo] = {}
    for s in db_all_active():
        uid = s["uid"]
        tz = tz_cache.setdefault(uid, user_tz(uid))
        local = now_utc.astimezone(tz)
        today = local.date()
        d = date.fromisoformat(s["next_charge"])
        if d < today:
            nd = roll_forward(d, today, s["period"], s["anchor_day"], s["anchor_month"])
            db_update(uid, s["id"], next_charge=nd.isoformat(), remind_state="")
            s = dict(s, next_charge=nd.isoformat(), remind_state="")
        if local.hour < REMIND_HOUR:
            continue
        act = due_action(s, today)
        if act:
            out.append((s, act, today))
    return out
