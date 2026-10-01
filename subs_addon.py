"""
subs_addon.py — подписки и регулярные платежи.

Команды:
  /sub <текст>   — добавить: «яндекс плюс 399 каждый месяц 15-го», «icloud 149 в год 12.03»,
                   «vps 5$ ежемесячно 3 числа за 3 дня». Карточка → «✅ Сохранить».
  /subs          — список с ближайшими датами и итогом в месяц; кнопки управления.

Хранение: таблица subscriptions в reminders.db (изоляция по uid).
Напоминания: тик каждые 15 мин; за remind_before дней и в день списания,
не раньше REMIND_HOUR по поясу пользователя, с учётом тихих часов.
"""
from __future__ import annotations

import asyncio
import calendar
import json
import logging
import re
import secrets
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import config
from config import is_allowed

log = logging.getLogger("subs_addon")

OWNER_ID = 507121583
OWNER_CHAT = -1003710661511
OWNER_THREAD = 837
REMIND_HOUR = 10          # не раньше 10:00 по поясу пользователя
TICK_SEC = 15 * 60
MAX_SUBS_PER_USER = 100
DEFAULT_REMIND_BEFORE = 2

DB_PATH: Path = config.DB_PATH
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


def parse_sub_text(text: str) -> Optional[dict]:
    """Разбирает «название сумма [валюта] [период] [день] [за N дней]».

    Возвращает dict(name, amount, currency, period, anchor_day, anchor_month,
    remind_before) или None, если не нашлось суммы или названия.
    """
    src = " " + (text or "").strip() + " "
    low = src.lower()
    work = src

    remind_before = DEFAULT_REMIND_BEFORE
    m = _REMIND_RE.search(work)
    if m:
        remind_before = min(30, int(m.group(1)))
        work = work[:m.start()] + " " + work[m.end():]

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
    if period != "year":
        anchor_month = None
    return {
        "name": name[:80], "amount": round(amount, 2), "currency": currency,
        "period": period, "anchor_day": anchor_day, "anchor_month": anchor_month,
        "remind_before": remind_before,
    }


async def _ai_parse(text: str) -> Optional[dict]:
    """Фолбэк через Groq, если regex не справился."""
    try:
        key = (config.BASE_DIR / "groq_key.txt").read_text(encoding="utf-8").strip()
    except Exception:
        return None
    prompt = (
        "Извлеки подписку/регулярный платёж из текста. Ответь ТОЛЬКО JSON: "
        '{"name": str, "amount": number, "currency": "RUB|USD|EUR", '
        '"period": "month|year|week", "day": int|null, "month": int|null}. '
        f'Текст: "{text}"'
    )
    try:
        from groq import AsyncGroq
        from net_utils import groq_call
        client = AsyncGroq(api_key=key, timeout=8.0)
        resp = await asyncio.wait_for(groq_call(
            client.chat.completions.create, model="openai/gpt-oss-120b",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=600, temperature=0.0), timeout=12.0)
        raw = (resp.choices[0].message.content or "").strip()
        for c in reversed(re.findall(r"\{[^{}]*\}", raw, re.S)):
            try:
                d = json.loads(c)
            except Exception:
                continue
            amount = float(d.get("amount") or 0)
            name = str(d.get("name") or "").strip()
            period = d.get("period") if d.get("period") in ("month", "year", "week") else "month"
            if amount <= 0 or not name:
                return None
            day = d.get("day") if isinstance(d.get("day"), int) and 1 <= d["day"] <= 31 else None
            mon = d.get("month") if isinstance(d.get("month"), int) and 1 <= d["month"] <= 12 else None
            return {"name": name[:80], "amount": round(amount, 2),
                    "currency": d.get("currency") if d.get("currency") in CUR_SIGN else "RUB",
                    "period": period, "anchor_day": day,
                    "anchor_month": mon if period == "year" else None,
                    "remind_before": DEFAULT_REMIND_BEFORE}
    except Exception as e:
        log.warning("subs ai parse failed: %s", type(e).__name__)
    return None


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


def db_add(uid: int, d: dict, today: date) -> int:
    nxt = first_charge(today, d["period"], d.get("anchor_day"), d.get("anchor_month"))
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
    return ZoneInfo(config.DEFAULT_TZ_KEY)


def mark_paid(uid: int, sid: int, today: date) -> Optional[date]:
    s = db_get(uid, sid)
    if not s:
        return None
    nxt = advance(date.fromisoformat(s["next_charge"]), s["period"],
                  s["anchor_day"], s["anchor_month"])
    nxt = roll_forward(nxt, today, s["period"], s["anchor_day"], s["anchor_month"])
    db_update(uid, sid, next_charge=nxt.isoformat(), remind_state="")
    return nxt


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
    nxt = first_charge(today, d["period"], d.get("anchor_day"), d.get("anchor_month"))
    return (f"💳 <b>{_esc(d['name'])}</b>\n"
            f"Сумма: {fmt_money(d['amount'], d['currency'])} {period_label(d['period'])}\n"
            f"Ближайшее списание: {fmt_date(nxt, today)}\n"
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
    tot = monthly_totals(subs)
    if tot:
        lines += ["", "Итого в месяц: " + " + ".join(fmt_money(v, k) for k, v in sorted(tot.items()))]
    return "\n".join(lines)


def render_item(s: dict, today: date) -> str:
    st = {"active": "активна", "paused": "на паузе", "cancelled": "отменена"}.get(s["status"], s["status"])
    return (f"💳 <b>{_esc(s['name'])}</b>\n"
            f"{fmt_money(s['amount'], s['currency'])} {period_label(s['period'])}\n"
            f"Следующее списание: {fmt_date(date.fromisoformat(s['next_charge']), today)}\n"
            f"Напоминание: за {s['remind_before']} дн. · Статус: {st}")


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _item_kb(s: dict) -> InlineKeyboardMarkup:
    sid = s["id"]
    toggle = (InlineKeyboardButton("▶ Возобновить", callback_data=f"subs:resume:{sid}")
              if s["status"] == "paused"
              else InlineKeyboardButton("⏸ Пауза", callback_data=f"subs:pause:{sid}"))
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Оплачено", callback_data=f"subs:paid:{sid}"), toggle],
        [InlineKeyboardButton("❌ Отменил подписку", callback_data=f"subs:cancel:{sid}"),
         InlineKeyboardButton("🗑 Удалить", callback_data=f"subs:del:{sid}")],
        [InlineKeyboardButton("« К списку", callback_data="subs:list")],
    ])


def _list_kb(subs: list[dict]) -> Optional[InlineKeyboardMarkup]:
    if not subs:
        return None
    btns = [InlineKeyboardButton(f"{i}. {s['name'][:18]}", callback_data=f"subs:item:{s['id']}")
            for i, s in enumerate(subs[:30], 1)]
    return InlineKeyboardMarkup([btns[i:i + 2] for i in range(0, len(btns), 2)])


def _today(uid: int) -> date:
    return datetime.now(tz=user_tz(uid)).date()


# ─────────────────────────────────────────────
#  Хендлеры
# ─────────────────────────────────────────────

USAGE = ("Формат: <code>/sub название сумма [период] [день]</code>\n"
         "Примеры:\n"
         "• <code>/sub яндекс плюс 399 каждый месяц 15-го</code>\n"
         "• <code>/sub icloud 149 в год 12.03</code>\n"
         "• <code>/sub vps 5$ ежемесячно 3 числа за 3 дня</code>")


async def cmd_sub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or not is_allowed(user.id, context.application.bot_data):
        return
    text = " ".join(context.args or []).strip()
    if not text:
        await msg.reply_text(USAGE, parse_mode="HTML")
        return
    d = parse_sub_text(text) or await _ai_parse(text)
    if not d:
        await msg.reply_text("Не понял сумму или название.\n\n" + USAGE, parse_mode="HTML")
        return
    token = secrets.token_hex(4)
    pend = context.user_data.setdefault("subs_pending", {})
    if len(pend) > 20:
        pend.clear()
    pend[token] = d
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Сохранить", callback_data=f"subs:save:{token}"),
        InlineKeyboardButton("✖ Отмена", callback_data=f"subs:drop:{token}"),
    ]])
    await msg.reply_text(render_card(d, await asyncio.to_thread(_today, user.id)),
                         parse_mode="HTML", reply_markup=kb)


async def cmd_subs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or not is_allowed(user.id, context.application.bot_data):
        return
    subs = await asyncio.to_thread(db_list, user.id)
    today = await asyncio.to_thread(_today, user.id)
    await msg.reply_text(render_list(subs, today), parse_mode="HTML", reply_markup=_list_kb(subs))


async def cb_subs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.from_user:
        return
    uid = q.from_user.id
    if not is_allowed(uid, context.application.bot_data):
        await q.answer("Нет доступа", show_alert=True)
        return
    parts = (q.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    today = await asyncio.to_thread(_today, uid)

    async def edit(text, kb=None):
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            if "not modified" not in str(e).lower():
                log.warning("subs edit failed: %s", e)

    if action == "save":
        d = context.user_data.get("subs_pending", {}).pop(arg, None)
        if not d:
            await q.answer("Карточка устарела, отправь /sub ещё раз", show_alert=True)
            return
        try:
            sid = await asyncio.to_thread(db_add, uid, d, today)
        except ValueError:
            await q.answer(f"Лимит {MAX_SUBS_PER_USER} подписок", show_alert=True)
            return
        s = await asyncio.to_thread(db_get, uid, sid)
        await q.answer("Сохранено")
        await edit("✅ Сохранено\n\n" + render_item(s, today), _item_kb(s))
        return
    if action == "drop":
        context.user_data.get("subs_pending", {}).pop(arg, None)
        await q.answer("Отменено")
        await edit("✖ Не сохранено")
        return
    if action == "list":
        subs = await asyncio.to_thread(db_list, uid)
        await q.answer()
        await edit(render_list(subs, today), _list_kb(subs))
        return

    if not arg.isdigit():
        await q.answer()
        return
    sid = int(arg)
    s = await asyncio.to_thread(db_get, uid, sid)
    if not s:
        await q.answer("Подписка не найдена", show_alert=True)
        return

    if action == "item":
        await q.answer()
        await edit(render_item(s, today), _item_kb(s))
    elif action == "paid":
        nxt = await asyncio.to_thread(mark_paid, uid, sid, today)
        await q.answer(f"Следующее списание: {fmt_date(nxt)}")
        s = await asyncio.to_thread(db_get, uid, sid)
        await edit(render_item(s, today), _item_kb(s))
    elif action in ("pause", "resume"):
        new = "paused" if action == "pause" else "active"
        fields = {"status": new}
        if new == "active":
            nxt = roll_forward(date.fromisoformat(s["next_charge"]), today, s["period"],
                               s["anchor_day"], s["anchor_month"])
            fields.update(next_charge=nxt.isoformat(), remind_state="")
        await asyncio.to_thread(db_update, uid, sid, **fields)
        s = await asyncio.to_thread(db_get, uid, sid)
        await q.answer("Пауза" if new == "paused" else "Возобновлено")
        await edit(render_item(s, today), _item_kb(s))
    elif action == "cancel":
        await asyncio.to_thread(db_update, uid, sid, status="cancelled")
        await q.answer("Отмечено как отменённая")
        subs = await asyncio.to_thread(db_list, uid)
        await edit(f"❌ «{_esc(s['name'])}» отменена.\n\n" + render_list(subs, today), _list_kb(subs))
    elif action == "del":
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🗑 Да, удалить", callback_data=f"subs:delok:{sid}"),
            InlineKeyboardButton("« Нет", callback_data=f"subs:item:{sid}"),
        ]])
        await q.answer()
        await edit(f"Удалить «{_esc(s['name'])}» совсем?", kb)
    elif action == "delok":
        await asyncio.to_thread(db_delete, uid, sid)
        await q.answer("Удалено")
        subs = await asyncio.to_thread(db_list, uid)
        await edit(render_list(subs, today), _list_kb(subs))
    else:
        await q.answer()


# ─────────────────────────────────────────────
#  Напоминания
# ─────────────────────────────────────────────

def _dest(uid: int) -> tuple[int, Optional[int]]:
    if uid == OWNER_ID:
        return OWNER_CHAT, OWNER_THREAD
    try:
        import users_registry as ur
        ch = ur.user_chat(uid)
        if ch:
            return int(ch), None
    except Exception:
        pass
    return uid, None


def _is_quiet(uid: int) -> bool:
    try:
        from features_addon import is_quiet_now
        return bool(is_quiet_now(uid))
    except Exception:
        return False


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


async def _tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        due = await asyncio.to_thread(collect_due)
    except Exception as e:
        log.warning("subs tick failed: %r", e)
        return
    for s, act, today in due:
        uid = s["uid"]
        if _is_quiet(uid):
            continue
        d = date.fromisoformat(s["next_charge"])
        left = (d - today).days
        when = "Сегодня" if act == "day" else ("Завтра" if left == 1 else f"Через {left} дн. ({fmt_date(d)})")
        text = (f"💳 {when} спишется <b>{_esc(s['name'])}</b> — "
                f"{fmt_money(s['amount'], s['currency'])}")
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Оплачено", callback_data=f"subs:paid:{s['id']}"),
            InlineKeyboardButton("❌ Отменил", callback_data=f"subs:cancel:{s['id']}"),
        ]])
        chat_id, thread = _dest(uid)
        try:
            kw = {"message_thread_id": thread} if thread and chat_id < 0 else {}
            await context.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb, **kw)
            await asyncio.to_thread(db_update, uid, s["id"], remind_state=f"{act}:{d}")
        except Exception as e:
            log.warning("subs remind send failed uid=%s sid=%s: %r", uid, s["id"], e)


def register(app: Application) -> None:
    try:
        init_db()
    except Exception as e:
        log.error("subs_addon: init_db failed: %r", e)
        return
    app.add_handler(CommandHandler("sub", cmd_sub))
    app.add_handler(CommandHandler("subs", cmd_subs))
    app.add_handler(CallbackQueryHandler(cb_subs, pattern=r"^subs:"))
    if app.job_queue is not None:
        app.job_queue.run_repeating(_tick, interval=TICK_SEC, first=90, name="subs_tick")
    else:
        log.warning("subs_addon: job_queue is None — reminders inactive")
    log.info("subs_addon | registered: /sub /subs + tick %ds", TICK_SEC)
