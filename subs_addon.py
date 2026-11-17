"""
subs_addon.py — подписки и регулярные платежи (Telegram-часть).

Команды:
  /sub <текст>   — добавить: «яндекс плюс 399 каждый месяц 15-го», «icloud 149 в год 12.03»,
                   «vps 5$ ежемесячно 3 числа за 3 дня». Карточка → «✅ Сохранить».
  /subs          — список с ближайшими датами и итогом в месяц; кнопки управления.

Логика (даты, разбор, БД, рендер) — в subs_core.py (stdlib, общий с dashboard/MiniApp).
Напоминания: тик каждые 15 мин; за remind_before дней и в день списания,
не раньше REMIND_HOUR по поясу пользователя, с учётом тихих часов.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
from datetime import date
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import config
import subs_core
from config import is_allowed
from subs_core import (  # noqa: F401
    CUR_SIGN, DEFAULT_REMIND_BEFORE, MAX_SUBS_PER_USER, _esc, collect_due, db_add,
    db_delete, db_get, db_list, db_update, fmt_date, fmt_money, mark_paid,
    parse_sub_text, render_card, render_item, render_list, roll_forward, today_for,
)

log = logging.getLogger("subs_addon")

OWNER_ID = 507121583
OWNER_CHAT = -1003710661511
OWNER_THREAD = 837
TICK_SEC = 15 * 60

subs_core.DB_PATH = config.DB_PATH
subs_core.DEFAULT_TZ = config.DEFAULT_TZ_KEY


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
#  Клавиатуры
# ─────────────────────────────────────────────

def _item_kb(s: dict) -> InlineKeyboardMarkup:
    sid = s["id"]
    toggle = (InlineKeyboardButton("▶ Возобновить", callback_data=f"subs:resume:{sid}")
              if s["status"] == "paused"
              else InlineKeyboardButton("⏸ Пауза", callback_data=f"subs:pause:{sid}"))
    #НП: В карточке управления нет оплаты будущих периодов.
    #НП: Подтверждение оплаты доступно только из нового уведомления в день списания.
    return InlineKeyboardMarkup([
        [toggle],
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


# ─────────────────────────────────────────────
#  Хендлеры
# ─────────────────────────────────────────────

USAGE = ("Формат: <code>/sub название сумма [период] [день]</code>\n"
         "Примеры:\n"
         "• <code>/sub яндекс плюс 399 каждый месяц 15-го</code>\n"
         "• <code>/sub icloud 149 в год 12.03</code>\n"
         "• <code>/sub vps 5$ ежемесячно 3 числа за 3 дня</code>\n"
         "• <code>/sub icloud 1490 в год оплачено до 12.03.2028</code>")


async def cmd_sub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or not is_allowed(user.id, context.application.bot_data):
        return
    text = " ".join(context.args or []).strip()
    if not text:
        await msg.reply_text(USAGE, parse_mode="HTML")
        return
    today = await asyncio.to_thread(today_for, user.id)
    d = parse_sub_text(text, today) or await _ai_parse(text)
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
    await msg.reply_text(render_card(d, today),
                         parse_mode="HTML", reply_markup=kb)


async def cmd_subs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, msg = update.effective_user, update.effective_message
    if not user or not msg or not is_allowed(user.id, context.application.bot_data):
        return
    subs = await asyncio.to_thread(db_list, user.id)
    today = await asyncio.to_thread(today_for, user.id)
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
    today = await asyncio.to_thread(today_for, uid)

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
    elif action in ("paid", "payconfirm"):
        #НП: Кнопка привязана к дате конкретного списания, а не к ID подписки.
        #НП: Старые кнопки без даты и будущие периоды не могут менять запись.
        if len(parts) != 4 or not re.fullmatch(r"\\d{8}", parts[3]):
            await q.answer(
                "Устаревшая кнопка. Оплату подтверждай из нового уведомления "
                "в день списания.", show_alert=True
            )
            return
        key = parts[3]
        try:
            due_date = date.fromisoformat(
                f"{key[:4]}-{key[4:6]}-{key[6:8]}"
            )
        except ValueError:
            await q.answer("Некорректная дата списания", show_alert=True)
            return
        if (due_date != today or s["next_charge"] != due_date.isoformat()
                or s["status"] != "active"):
            await q.answer(
                "Этот период уже изменён или день списания не наступил.",
                show_alert=True
            )
            return
        if action == "paid":
            await q.answer("Подтверди оплату именно за этот период.")
            await q.edit_message_reply_markup(
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        f"✅ Подтвердить оплату за {due_date:%d.%m.%Y}",
                        callback_data=f"subs:payconfirm:{sid}:{key}",
                    )],
                    [InlineKeyboardButton(
                        "↩ Отмена", callback_data=f"subs:payback:{sid}:{key}",
                    )],
                ])
            )
            return
        nxt = await asyncio.to_thread(
            subs_core.mark_paid_for_due, uid, sid, due_date, today
        )
        if nxt is None:
            await q.answer(
                "Оплата уже отмечена или период изменился.",
                show_alert=True
            )
            return
        await q.answer("Оплата подтверждена")
        await edit(
            f"✅ <b>{_esc(s['name'])}</b> — оплачено за {due_date:%d.%m.%Y}\\n"
            f"Сумма: {fmt_money(s['amount'], s['currency'])}\\n"
            f"Следующее списание: {fmt_date(nxt, today)}",
            None,
        )
    elif action == "payback":
        if len(parts) != 4 or not re.fullmatch(r"\\d{8}", parts[3]):
            await q.answer("Устаревшая кнопка", show_alert=True)
            return
        key = parts[3]
        await q.answer("Отменено")
        await q.edit_message_reply_markup(
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "✅ Оплачено", callback_data=f"subs:paid:{sid}:{key}"
                )],
            ])
        )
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
        #НП: За каждый период отправляется отдельное сообщение.
        #НП: Предварительное напоминание информационное; оплата только в день списания.
        if act == "day":
            key = d.strftime("%Y%m%d")
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "✅ Оплачено", callback_data=f"subs:paid:{s['id']}:{key}"
                ),
            ]])
        else:
            kb = None
            text += "\\nВ день списания придёт отдельное сообщение для подтверждения."
        chat_id, thread = _dest(uid)
        try:
            kw = {"message_thread_id": thread} if thread and chat_id < 0 else {}
            await context.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb, **kw)
            await asyncio.to_thread(db_update, uid, s["id"], remind_state=f"{act}:{d}")
        except Exception as e:
            log.warning("subs remind send failed uid=%s sid=%s: %r", uid, s["id"], e)


def register(app: Application) -> None:
    try:
        subs_core.init_db()
    except Exception as e:
        log.error("subs_addon: init_db failed: %r", e)
        return
    app.add_handler(CommandHandler("sub", cmd_sub))
    app.add_handler(CommandHandler("subs", cmd_subs))
    #НП: Обрабатываем подписки до общего CallbackQueryHandler в группе 0.
    #НП: Иначе общий обработчик перехватывает все кнопки, даже вернув управление.
    app.add_handler(CallbackQueryHandler(cb_subs, pattern=r"^subs:"), group=-4)
    if app.job_queue is not None:
        app.job_queue.run_repeating(_tick, interval=TICK_SEC, first=90, name="subs_tick")
    else:
        log.warning("subs_addon: job_queue is None — reminders inactive")
    log.info("subs_addon | registered: /sub /subs + tick %ds", TICK_SEC)
