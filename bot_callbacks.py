"""
bot_callbacks.py — inline-кнопки, text edit flow, и реэкспорт из модулей.

Модули:
  rem_handlers.py   — /rem, AI-парсинг, /rem_every, /rem_weekdays
  list_handlers.py  — /list, /list_all, /next, /next_all
  manage_handlers.py — /del, /pause, /resume, /status
"""
from __future__ import annotations

import asyncio
import logging
import re
import html
from datetime import datetime, timedelta, time
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError


_REM_PREFIX = "Напоминаю: "


def _strip_rem_prefix(text: str) -> str:
    """Снять служебный префикс для чистого copy-view."""
    return (text or "").removeprefix(_REM_PREFIX)


async def _safe_answer(q, *args, **kwargs):
    """q.answer(), устойчивый к сетевому морганию прокси / протухшему callback.
    Ответ на callback-кнопку — best-effort: действие обработчика к этому моменту
    уже выполнено (запись в БД / пересчёт поллером), а «часики» Telegram сбросит
    сам. Поэтому TelegramError (NetworkError/BadRequest) здесь глотаем, не роняя
    обработчик."""
    try:
        return await q.answer(*args, **kwargs)
    except TelegramError as e:
        import logging as _lg
        _lg.debug("callback answer failed (ignored): %r", e)
        return None
from telegram.ext import Application, ContextTypes, ApplicationHandlerStop

from config import (
    TZ, UTC, DEFAULT_TZ_KEY,
    ENABLED_ACTIVE, ENABLED_PAUSED, ENABLED_DISABLED,
    KIND_ONCE, KIND_EVERY, KIND_WEEKDAYS, KIND_WEEKLY,
    KIND_MONTHLY, KIND_YEARLY, KIND_MULTI_WEEKLY,
    now_utc_ts, _user_tz, _extract_context,
    wake_poller,
)
from utils import (
    RU_MONTHS_GEN, _format_interval, utc_ts_to_local_str,
    parse_hhmm, parse_time_token,
    next_weekday_at, next_weekday_occurrence,
    next_multi_weekday_at, next_monthly_at, next_yearly_at,
    encode_weekly_spec, decode_weekly_spec,
    encode_multi_weekly_spec, decode_multi_weekly_spec,
    encode_monthly_spec, decode_monthly_spec,
    encode_yearly_spec, decode_yearly_spec,
    escape_md, format_duration_hm,
    interval_seconds,
    RE_EVERY_EN, RE_EVERY_RU,
)
from bot_parsers import (
    parse_weekly_weekday_time_and_text,
    parse_multi_weekly_time_and_text,
    parse_monthly_day_time_and_text,
    parse_yearly_spec_and_text,
    parse_every_interval_and_text,
    parse_natural_when_and_text,
)
from db import Db, ReminderRow
from bot_helpers import send_to_context, thread_id_from_update, _message_text_or_caption, try_delete_user_command, _timer_key
from bot_render import (
    RU_WD_NAMES,
    render_kind, render_rows_with_numbers,
    reminder_position, build_rows_kb_numbered,
    build_mixed_rows_kb_numbered, reminder_actions_kb,
)

# ── Re-exports from sub-modules ───────────────────────────
# (so bot.py import doesn't change)

from rem_handlers import cmd_rem, cmd_add_every, cmd_add_weekdays
from list_handlers import cmd_list, cmd_list_all, cmd_next, cmd_next_all
from manage_handlers import cmd_del, cmd_del_all, cmd_del_topic, cmd_pause, cmd_resume, cmd_status

# ── Parsers & Commands re-imports ─────────────────────────
from bot_parsers import (
    parse_weekly_weekday_time_and_text,
    parse_multi_weekly_time_and_text,
    parse_monthly_day_time_and_text,
    parse_yearly_spec_and_text,
    parse_every_interval_and_text,
    parse_natural_when_and_text,
)
from bot_commands import (
    _save_user_chat, cmd_start_inline,
    cmd_help, cmd_ping, cmd_ping_meet, cmd_meet,
    cmd_start, cmd_stop, cmd_tz, cmd_export, cmd_clone, cmd_info,
)


# ─────────────────────────────────────────────
#  Callback helper: resolve next_run for resume
# ─────────────────────────────────────────────

def resolve_resume_next_run_utc_ts(
    reminder: Optional[ReminderRow],
    user_tz: ZoneInfo,
) -> int:
    fallback_utc_ts = now_utc_ts() + 60
    if reminder is None:
        return fallback_utc_ts

    now_local = datetime.now(tz=user_tz)

    try:
        if reminder.kind == KIND_ONCE:
            return max(fallback_utc_ts, int(reminder.next_run_utc_ts))

        if reminder.kind == KIND_EVERY and reminder.interval_seconds is not None:
            next_local = now_local + timedelta(seconds=int(reminder.interval_seconds))
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_WEEKDAYS and reminder.weekday_time_hhmm is not None:
            target_t = parse_time_token(reminder.weekday_time_hhmm)
            next_local = next_weekday_occurrence(now_local, target_t)
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_WEEKLY and reminder.weekday_time_hhmm is not None:
            weekday, target_t = decode_weekly_spec(reminder.weekday_time_hhmm)
            next_local = next_weekday_at(now_local, weekday, target_t)
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_MONTHLY and reminder.weekday_time_hhmm is not None:
            day_of_month, target_t = decode_monthly_spec(reminder.weekday_time_hhmm)
            next_local = next_monthly_at(now_local, day_of_month, target_t)
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_YEARLY and reminder.weekday_time_hhmm is not None:
            month, day, target_t = decode_yearly_spec(reminder.weekday_time_hhmm)
            next_local = next_yearly_at(now_local, month, day, target_t)
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_MULTI_WEEKLY and reminder.weekday_time_hhmm is not None:
            weekdays, target_t = decode_multi_weekly_spec(reminder.weekday_time_hhmm)
            next_local = next_multi_weekday_at(now_local, weekdays, target_t)
            return int(next_local.astimezone(UTC).timestamp())
    except ValueError:
        return fallback_utc_ts

    return fallback_utc_ts


# ─────────────────────────────────────────────
#  Callback helper: refresh list in-place
# ─────────────────────────────────────────────

async def _refresh_list_in_message(
    q,
    db: Db,
    chat_id: int,
    scope_tid: Optional[int],
    *,
    include_paused: bool = False,
    fallback_to_chat: bool = False,
    tz: ZoneInfo = TZ,
) -> None:
    rows = await db.list_enabled_by_scope(chat_id, scope_tid)
    paused = await db.list_paused_by_scope(chat_id, scope_tid) if include_paused else []

    parts: list[str] = []
    if rows:
        parts.append(render_rows_with_numbers(rows, limit=30, tz=tz))
    if paused:
        parts.append("⏸ На паузе:\n" + render_rows_with_numbers(paused, limit=10, tz=tz))

    if parts:
        kb = (
            build_mixed_rows_kb_numbered(rows, paused, active_limit=10, paused_limit=10)
            if include_paused
            else build_rows_kb_numbered(rows, limit=10)
        )
        await q.edit_message_text(
            text=escape_md("\n\n".join(parts)),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=kb,
        )
        return

    if fallback_to_chat:
        rows_all = await db.list_enabled_by_chat(chat_id)
        if rows_all:
            out = "Активные напоминания в чате:\n" + render_rows_with_numbers(rows_all, limit=30, tz=tz)
            kb = build_rows_kb_numbered(rows_all, limit=10)
            await q.edit_message_text(
                text=escape_md(out),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=kb,
            )
            return

    await q.edit_message_text("Активных напоминаний больше нет.", reply_markup=None)


# ─── Callback query handler ──────────────────


async def _rem_accessible(db, rid: int, user_id: int, chat_id: int) -> bool:
    """Кнопка несёт номер напоминания — его можно подделать. Пускаем автора
    или того, кто нажал в том же чате, где напоминание живёт (группа).
    Удалённое напоминание — ок: чистка сообщений ограничена текущим чатом."""
    try:
        r = await db.get_by_id(int(rid))
    except Exception:
        return False
    if r is None:
        return True
    return int(r.user_id) == int(user_id) or int(r.chat_id) == int(chat_id)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    chat = update.effective_chat
    user = update.effective_user
    if q is None or chat is None or user is None:
        return
    data = q.data or ""
    #НП: Кнопки подписок уже обработаны приоритетным subs_addon (группа -4).
    #НП: Общее меню не должно отвечать на них «Неизвестное действие».
    if data.startswith(("sh:", "wt:", "subs:")):
        return
    # Барьер доступа: карточки напоминаний принадлежат владельцу.
    try:
        from config import is_allowed
        if not is_allowed(user.id, context.bot_data):
            await _safe_answer(q, "Нет доступа", show_alert=False)
            return
    except Exception:
        await _safe_answer(q, "Нет доступа", show_alert=False)
        return

    # Чужие неймспейсы — пропускаем (их обработают другие CallbackQueryHandler)
    if data and (data.startswith("macro:") or data.startswith("note:") or data.startswith("lm-") or data.startswith("note_open:") or data.startswith("note_del:") or data.startswith("bd_confirm:") or data == "1c_simple" or data.startswith("meet:") or data.startswith("help_page:") or data.startswith("restart_tg:")):
        return
    # foreign callback prefixes — skip so that addon-registered handlers receive them
    if data.startswith(("tunnel:", "ord:", "cl:", "clf:", "af:",)):
        return
    chat_id = int(chat.id)
    user_id = int(user.id)
    user_tz = _user_tz(context.application.bot_data, user_id)
    scope_tid = thread_id_from_update(update)
    db: Db = context.application.bot_data["db"]

    m_list_page = re.match(r"^list_page:(\d+)$", data)
    if m_list_page:
        page = int(m_list_page.group(1))
        context.args = [str(page)]
        await cmd_list(update, context)
        try:
            await q.message.delete()
        except Exception:
            pass
        return

    m_dismiss = re.match(r"^dismiss:(\d+)$", data)
    if m_dismiss:
        rid = int(m_dismiss.group(1))
        if not await _rem_accessible(db, rid, user_id, chat_id):
            await _safe_answer(q, "🔒 Нет доступа")
            return
        #НП: Для зарегистрированного сообщения применяем действие в одной транзакции.
        reminder = await db.get_by_id(rid)
        if reminder is None:
            await _safe_answer(q, "Напоминание не найдено")
            return
        if q.message is None:
            await _safe_answer(q, "Уведомление недоступно")
            return
        guarded_done = False
        if reminder is not None and q.message is not None:
            if reminder.kind == KIND_EVERY and reminder.interval_seconds:
                guarded_next = now_utc_ts() + reminder.interval_seconds
            elif reminder.kind == KIND_ONCE:
                guarded_next = 0
            else:
                _tz_key = context.application.bot_data.get("user_tz", {}).get(reminder.user_id, DEFAULT_TZ_KEY)
                try:
                    _tz_value = ZoneInfo(_tz_key)
                except Exception:
                    _tz_value = TZ
                guarded_next = resolve_resume_next_run_utc_ts(reminder, _tz_value)
            result = await db.apply_fired_action(chat_id, user_id, rid, q.message.message_id,
                                                 'dismiss', guarded_next)
            if result is False:
                await _safe_answer(q, "Уведомление уже обработано")
                return
            guarded_done = result is True
        # Убираем все накопившиеся сообщения-повторы этого напоминания,
        # чтобы не жать «Сделано» на каждом из них по отдельности.
        try:
            import sqlite3 as _sq
            _c = _sq.connect("/root/telegram_bot/Data/reminders.db")
            _rows = _c.execute(
                "SELECT chat_id, msg_id FROM rem_msgs WHERE rem_id=? AND chat_id=? "
                "ORDER BY ts ASC, msg_id ASC", (rid, chat_id)).fetchall()
            # Оставляем ОРИГИНАЛ (первое срабатывание), а не то сообщение,
            # на котором нажали кнопку: иначе при нажатии на «Повторно (N)»
            # исчезал именно оригинал.
            for _i, (_cid, _mid) in enumerate(_rows):
                _act = "unmark" if _i == 0 else "delete"
                try:
                    if _i == 0:
                        await context.bot.edit_message_reply_markup(
                            chat_id=_cid, message_id=_mid, reply_markup=None)
                    else:
                        await context.bot.delete_message(chat_id=_cid, message_id=_mid)
                    logging.info("dismiss %s ok | id=%s mid=%s", _act, rid, _mid)
                except Exception as _ce:
                    logging.warning("dismiss %s FAIL | id=%s mid=%s err=%r",
                                    _act, rid, _mid, _ce)
            _c.execute("DELETE FROM rem_msgs WHERE rem_id=? AND chat_id=?", (rid, chat_id))
            _c.commit(); _c.close()
            if _rows:
                logging.info("dismiss cleanup | id=%s removed=%s", rid, len(_rows))
        except Exception:
            logging.debug("rem_msgs cleanup failed | id=%s", rid)
        # Гасим и VK-дубликаты этого напоминания.
        try:
            import asyncio as _aio
            from cross_notify import vk_cleanup_sync as _vkc
            await _aio.to_thread(_vkc, rid)
        except Exception as _ve:
            logging.debug("vk cleanup failed | id=%s err=%r", rid, _ve)
        # For KIND_EVERY: reschedule from NOW + interval
        reminder = await db.get_by_id(rid)
        if guarded_done:
            await wake_poller(context.application)
        elif reminder and reminder.kind == KIND_EVERY and reminder.interval_seconds:
            new_ts = now_utc_ts() + reminder.interval_seconds
            await db.update_next_or_disable(rid, next_run_utc_ts=new_ts, enabled=ENABLED_ACTIVE)
            # Задача подтверждена — счётчик предупреждений обнуляем,
            # иначе следующий цикл стартует с «Повторно (N)».
            try:
                await db.reset_escalation(rid)
            except Exception:
                logging.debug("reset escalation failed | id=%s", rid)
            await wake_poller(context.application)
            logging.info("cb dismiss+reschedule | id=%s interval=%s", rid, reminder.interval_seconds)
        elif reminder and reminder.kind == KIND_ONCE:
            # Разовое: гасим окончательно и обрываем цепочку эскалации.
            await db.update_next_or_disable(rid, next_run_utc_ts=None, enabled=ENABLED_DISABLED)
            try:
                await db.reset_escalation(rid)
            except Exception:
                pass
            logging.info("cb dismiss+disable once | id=%s", rid)
        elif reminder:
            # Повторяющееся (weekly/monthly/yearly/weekdays/cron): обрываем
            # эскалацию и возвращаем на штатное расписание.
            try:
                await db.reset_escalation(rid)
            except Exception:
                pass
            try:
                _tz = context.application.bot_data.get("user_tz", {}).get(
                    reminder.user_id, DEFAULT_TZ_KEY
                )
                try:
                    _uz = ZoneInfo(_tz)
                except Exception:
                    _uz = TZ
                _next = resolve_resume_next_run_utc_ts(reminder, _uz)
                await db.update_next_or_disable(
                    rid, next_run_utc_ts=int(_next), enabled=ENABLED_ACTIVE
                )
                try:
                    await db.reset_escalation(rid)
                except Exception:
                    logging.debug("reset escalation failed | id=%s", rid)
                await wake_poller(context.application)
                logging.info("cb dismiss+reschedule recur | id=%s kind=%s next=%s",
                             rid, reminder.kind, _next)
            except Exception as _re:
                logging.warning("dismiss recur reschedule failed id=%s: %r", rid, _re)
        await _safe_answer(q, "Done", show_alert=False)
        logging.info("cb dismiss | id=%s chat_id=%s user_id=%s", rid, chat_id, user_id)
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    m_hide_confirm = re.match(r"^hide_confirm:(\d+)$", data)
    if m_hide_confirm:
        rid = int(m_hide_confirm.group(1))
        await _safe_answer(q, "Скрыто.", show_alert=False)
        logging.info("cb hide confirm | id=%s chat_id=%s user_id=%s", rid, chat_id, user_id)
        try:
            if q.message is not None:
                await q.message.delete()
            else:
                await q.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    m_edittime = re.match(r"^edittime:(\d+)$", data)
    if m_edittime:
        rid = int(m_edittime.group(1))
        # Постнов Никита
        # Изменять время может только пользователь с доступом к напоминанию.
        if not await _rem_accessible(db, rid, user_id, chat_id):
            await _safe_answer(q, "🔒 Нет доступа")
            return
        context.user_data["pending_edittime_id"] = rid
        context.user_data["pending_edittime_at"] = now_utc_ts()
        context.user_data["pending_edittime_chat_id"] = chat_id
        context.user_data["pending_edittime_thread_id"] = scope_tid
        # сбрасываем конкурирующие pending-состояния
        context.user_data.pop("pending_edit_id", None)
        context.user_data.pop("pending_snooze_id", None)
        await _safe_answer(q, 
            "Отправьте новую дату/время следующим сообщением.\n"
            "Примеры: 2026-04-01 09:00, завтра 14:00, через 2 часа",
            show_alert=True,
        )
        return

    m_edit = re.match(r"^edit:(\d+)$", data)
    if m_edit:
        rid = int(m_edit.group(1))
        if not await _rem_accessible(db, rid, user_id, chat_id):
            await _safe_answer(q, "🔒 Нет доступа")
            return
        context.user_data["pending_edit_id"] = rid
        context.user_data["pending_edit_at"] = now_utc_ts()
        context.user_data["pending_edit_chat_id"] = chat_id
        context.user_data["pending_edit_thread_id"] = scope_tid
        context.user_data.pop("pending_snooze_id", None)
        context.user_data.pop("pending_snooze_at", None)
        context.user_data.pop("pending_snooze_chat_id", None)
        context.user_data.pop("pending_snooze_thread_id", None)
        await _safe_answer(q, "Отправьте новый текст напоминания следующим сообщением.", show_alert=True)
        try:
            _old = await db.get_by_id(rid)
            _old_text = (_old.text if _old is not None else "") or ""
            if _old_text:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(f"Текущий текст №{rid} (нажмите, чтобы скопировать):\n"
                          f"<code>{html.escape(_strip_rem_prefix(_old_text))}</code>\n\n"
                          f"Скопируйте, вставьте в поле, отредактируйте и отправьте."),
                    message_thread_id=scope_tid,
                    parse_mode="HTML",
                )
        except Exception as _e:
            logging.warning("edit: send old text failed | id=%s err=%r", rid, _e)
        logging.info("cb edit prompt | id=%s chat_id=%s user_id=%s", rid, chat_id, user_id)
        return

    m_snooze_tomorrow = re.match(r"^snooze_tomorrow:(\d+):(\d+)$", data)
    if m_snooze_tomorrow:
        rid  = int(m_snooze_tomorrow.group(1))
        hour = int(m_snooze_tomorrow.group(2))
        now_local = datetime.now(tz=user_tz)
        tomorrow  = (now_local + timedelta(days=1)).replace(
            hour=hour, minute=0, second=0, microsecond=0
        )
        delta = int(tomorrow.astimezone(UTC).timestamp()) - now_utc_ts()
        new_ts = now_utc_ts() + max(delta, 60)
        guarded = (await db.apply_fired_action(chat_id, user_id, rid, q.message.message_id,
                   'snooze', new_ts)) if q.message is not None else None
        if guarded is False:
            await _safe_answer(q, "Уведомление уже обработано")
            return
        ok = guarded if guarded is not None else await db.snooze_by_id_for_user(chat_id, user_id, rid, max(delta, 60))
        if ok:
            await wake_poller(context.application)
        label = f"завтра в {hour:02d}:00"
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await _safe_answer(q, f"⏰ Отложено на {label}" if ok else "Не найдено", show_alert=False)
        return

    m_snooze_custom = re.match(r"^snooze_custom:(\d+)$", data)
    if m_snooze_custom:
        rid = int(m_snooze_custom.group(1))
        context.user_data["pending_snooze_id"] = rid
        context.user_data["pending_snooze_at"] = now_utc_ts()
        context.user_data["pending_snooze_chat_id"] = chat_id
        context.user_data["pending_snooze_thread_id"] = scope_tid
        context.user_data.pop("pending_edit_id", None)
        context.user_data.pop("pending_edit_at", None)
        context.user_data.pop("pending_edit_chat_id", None)
        context.user_data.pop("pending_edit_thread_id", None)
        await _safe_answer(q, "Введите количество минут следующим сообщением.", show_alert=True)
        logging.info("cb snooze custom prompt | id=%s chat_id=%s user_id=%s", rid, chat_id, user_id)
        return

    m_pause_until = re.match(r"^pause_until:(\d+)$", data)
    if m_pause_until:
        rid = int(m_pause_until.group(1))
        reminder = await db.get_by_id(rid)
        if reminder is None or reminder.chat_id != chat_id or reminder.user_id != user_id or reminder.enabled not in (ENABLED_ACTIVE, ENABLED_PAUSED):
            await _safe_answer(q, "Нет доступа к напоминанию.")
            return
        context.user_data["pending_pause_until"] = (rid, chat_id, scope_tid, now_utc_ts())
        await _safe_answer(q, "Укажите дату и время следующим сообщением.", show_alert=False)
        await context.bot.send_message(chat_id=chat_id, text="⏸ До какой даты приостановить напоминание?\nПример: 15.11.2026 09:00")
        return

    m_pause = re.match(r"^pause:(\d+)$", data)
    if m_pause:
        rid = int(m_pause.group(1))
        ok = await db.pause_by_id_for_user(chat_id, user_id, rid)
        if ok:
            await wake_poller(context.application)
        logging.info("cb pause | id=%s chat_id=%s user_id=%s ok=%s", rid, chat_id, user_id, ok)
        await _safe_answer(q, "⏸ Поставлено на паузу." if ok else "Не найдено.", show_alert=False)
        try:
            await _refresh_list_in_message(q, db, chat_id, scope_tid, include_paused=True, tz=user_tz)
        except TelegramError:
            pass
        return

    m_resume = re.match(r"^resume:(\d+)$", data)
    if m_resume:
        rid = int(m_resume.group(1))
        reminder = await db.get_by_id(rid)
        next_run_utc_ts = resolve_resume_next_run_utc_ts(reminder, user_tz)
        ok = await db.resume_by_id_for_user(chat_id, user_id, rid, next_run_utc_ts)
        try:
            await db.reset_escalation(rid)
        except Exception:
            pass
        if ok:
            await wake_poller(context.application)
        logging.info("cb resume | id=%s chat_id=%s user_id=%s ok=%s", rid, chat_id, user_id, ok)
        await _safe_answer(q, "▶️ Возобновлено." if ok else "Не найдено.", show_alert=False)
        try:
            await _refresh_list_in_message(q, db, chat_id, scope_tid, include_paused=True, fallback_to_chat=True, tz=user_tz)
        except TelegramError:
            pass
        return

    m = re.match(r"^(del|snooze|shift):(\d+)(?::(-?\d+))?$", data)
    if not m:
        # Diagnostics: which button reached the generic handler (data is not a secret).
        try:
            preview = ((q.message.text or q.message.caption or "") if q.message else "")[:80]
        except Exception:
            preview = ""
        logging.warning("cb unknown | data=%r type=%s chat_id=%s user_id=%s msg=%r",
                        q.data, type(q.data).__name__, chat_id, user_id, preview)
        await _safe_answer(q, "Неизвестное действие.", show_alert=False)
        return

    action = m.group(1)
    rid = int(m.group(2))
    delta = int(m.group(3)) if m.group(3) is not None else 0

    if action == "del":
        # Save for undo before deleting
        _rem_before = await db.get_by_id(rid)
        ok = await db.disable_by_id_for_user(chat_id, user_id, rid)
        if ok:
            try:
                await db.reset_escalation(rid)
            except Exception:
                pass
            await wake_poller(context.application)
            import undo_addon
            _desc = f"#{rid}: {_rem_before.text[:50]}" if _rem_before else f"#{rid}"
            undo_addon.record(user_id, "rem_delete", {"id": rid}, _desc)
        logging.info("cb del | id=%s chat_id=%s user_id=%s ok=%s", rid, chat_id, user_id, ok)
        await _safe_answer(q, "Удалено." if ok else "Не найдено.", show_alert=False)
        if ok:
            # Помечаем карточку удалённой на месте (без полного списка); вернуть — /undo.
            _txt = _rem_before.text if _rem_before else ""
            _shown = (_txt[:80] + "…") if len(_txt) > 80 else _txt
            try:
                await q.edit_message_text(
                    f"\U0001f5d1  Удалено: #{rid}"
                    + (f" — {_shown}" if _shown else "")
                    + "\n\nВернуть: /undo",
                    reply_markup=None,
                )
            except TelegramError:
                try:
                    await q.edit_message_reply_markup(reply_markup=None)
                except TelegramError:
                    pass
        return

    if action == "snooze":
        if delta <= 0:
            await _safe_answer(q, "Некорректный интервал.", show_alert=False)
            return

        guarded = (await db.apply_fired_action(chat_id, user_id, rid, q.message.message_id,
                   'snooze', now_utc_ts() + delta)) if q.message is not None else None
        if guarded is False:
            await _safe_answer(q, "Уведомление уже обработано")
            return
        ok = guarded if guarded is not None else await db.snooze_by_id_for_user(chat_id, user_id, rid, delta)
        if ok:
            await wake_poller(context.application)

        logging.info("cb snooze | id=%s chat_id=%s user_id=%s delta=%s ok=%s", rid, chat_id, user_id, delta, ok)

        mins = delta // 60
        label = f"{mins}мин" if mins < 60 else f"{mins // 60}ч"
        await _safe_answer(q, f"Отложено на {label}." if ok else "Не найдено.", show_alert=False)

        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    if action == "shift":
        if delta == 0:
            await _safe_answer(q, "Сдвиг не задан.", show_alert=False)
            return

        before_ts = await db.get_next_run_utc_ts_by_id(rid)
        ok = await db.shift_by_id_for_user(chat_id, user_id, rid, delta)
        if ok:
            await wake_poller(context.application)
        after_ts = await db.get_next_run_utc_ts_by_id(rid)

        if ok and after_ts is not None:
            after_local = utc_ts_to_local_str(after_ts, user_tz)
            if before_ts is not None and after_ts <= now_utc_ts() + 2 and delta < 0:
                await _safe_answer(q, 
                    f"Ушло в прошлое → поставлено на ближайшее время: {after_local}",
                    show_alert=False,
                )
            else:
                sign = "+" if delta > 0 else "−"
                mins = abs(delta) // 60
                await _safe_answer(q, f"{sign}{mins} мин → {after_local}", show_alert=False)
        else:
            await _safe_answer(q, "Не удалось изменить напоминание.", show_alert=False)

        logging.info("cb shift | id=%s chat_id=%s user_id=%s delta=%s ok=%s", rid, chat_id, user_id, delta, ok)

        # Обновляем саму карточку (не весь список): новое время на месте, кнопки сохраняются.
        if ok and after_ts is not None:
            try:
                rem = await db.get_by_id(rid)
                if rem is not None:
                    _when = utc_ts_to_local_str(after_ts, user_tz)
                    _card = (
                        f"\u2705  \u041d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u043d\u0438\u0435 \u043d\u0430 "
                        f"{_when} ({user_tz.key}):\n{rem.text}\n\nID: {rid}"
                    )
                    await q.edit_message_text(
                        _card,
                        reply_markup=reminder_actions_kb(rid, rem.text, include_hide=True),
                    )
            except TelegramError:
                pass
            except Exception as _e:
                logging.warning("update card after shift failed: %r", _e)
        return


# ─── Text message handler (edit flow) ────────


async def on_edit_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    # Барьер доступа: приём ввода (новый текст/время напоминания) — только владелец.
    try:
        from config import is_allowed
        if not is_allowed(update.effective_user.id if update.effective_user else None, context.bot_data):
            return
    except Exception:
        return

    db: Db = context.application.bot_data["db"]
    text_value = (ctx.message.text or "").strip()

    pending_pause = context.user_data.get("pending_pause_until")
    if pending_pause is not None and pending_pause[1:3] == (ctx.chat_id, ctx.thread_id):
        from manage_handlers import parse_pause_deadline
        rid, _, _, requested_at = pending_pause
        if now_utc_ts() - requested_at > 300:
            context.user_data.pop("pending_pause_until", None)
            await send_to_context(update, context, "Время ожидания истекло. Нажмите «До даты» ещё раз.")
            raise ApplicationHandlerStop
        pause_ts = parse_pause_deadline(text_value, _user_tz(context.application.bot_data, ctx.user_id))
        if pause_ts is None:
            await send_to_context(update, context, "Укажите будущую дату: ДД.ММ.ГГГГ ЧЧ:ММ, например 15.11.2026 09:00.")
            raise ApplicationHandlerStop
        context.user_data.pop("pending_pause_until", None)
        ok = await db.pause_by_id_for_user(ctx.chat_id, ctx.user_id, rid, pause_ts)
        if ok:
            await wake_poller(context.application)
            await send_to_context(update, context, f"⏸ Напоминание #{rid} на паузе до {utc_ts_to_local_str(pause_ts, _user_tz(context.application.bot_data, ctx.user_id))}.")
        else:
            await send_to_context(update, context, "Не найдено ваше активное напоминание.")
        raise ApplicationHandlerStop

    pending_snooze_id = context.user_data.get("pending_snooze_id")
    if pending_snooze_id is not None:
        pending_snooze_chat_id = context.user_data.get("pending_snooze_chat_id")
        pending_snooze_thread_id = context.user_data.get("pending_snooze_thread_id")
        if pending_snooze_chat_id != ctx.chat_id or pending_snooze_thread_id != ctx.thread_id:
            return

        pending_snooze_at = context.user_data.get("pending_snooze_at", 0)
        if (now_utc_ts() - pending_snooze_at) > 300:
            context.user_data.pop("pending_snooze_id", None)
            context.user_data.pop("pending_snooze_at", None)
            context.user_data.pop("pending_snooze_chat_id", None)
            context.user_data.pop("pending_snooze_thread_id", None)
            await send_to_context(update, context, "Время ожидания ввода минут истекло. Нажмите кнопку ещё раз.")
            raise ApplicationHandlerStop

        if not text_value:
            await send_to_context(update, context, "Введите целое количество минут, например: 25")
            raise ApplicationHandlerStop

        if not text_value.isdigit():
            await send_to_context(update, context, "Нужно ввести только целое число минут, например: 25")
            raise ApplicationHandlerStop

        minutes = int(text_value)
        if minutes <= 0:
            await send_to_context(update, context, "Количество минут должно быть больше нуля.")
            raise ApplicationHandlerStop
        if minutes > 10080:
            await send_to_context(update, context, "Слишком большой интервал. Максимум — 10080 минут (7 дней).")
            raise ApplicationHandlerStop

        context.user_data.pop("pending_snooze_id", None)
        context.user_data.pop("pending_snooze_at", None)
        context.user_data.pop("pending_snooze_chat_id", None)
        context.user_data.pop("pending_snooze_thread_id", None)

        delta_seconds = minutes * 60
        ok = await db.snooze_by_id_for_user(ctx.chat_id, ctx.user_id, int(pending_snooze_id), delta_seconds)

        if ok:
            await wake_poller(context.application)
            await send_to_context(update, context, f"⏱ Напоминание #{pending_snooze_id} отложено на {minutes} мин.")
            logging.info("custom snooze | id=%s chat_id=%s user_id=%s minutes=%s ok=%s",
                pending_snooze_id, ctx.chat_id, ctx.user_id, minutes, ok)
        else:
            await send_to_context(update, context, "Не удалось отложить напоминание — оно не найдено или создано не вами.")
        raise ApplicationHandlerStop

    # ── Приём новой даты/времени (кнопка "🕐 Время") ──────────────────────
    rid_time = context.user_data.get("pending_edittime_id")
    if rid_time is not None:
        pe_chat = context.user_data.get("pending_edittime_chat_id")
        pe_thread = context.user_data.get("pending_edittime_thread_id")
        if pe_chat == ctx.chat_id and pe_thread == ctx.thread_id:
            pe_at = context.user_data.get("pending_edittime_at", 0)
            # очистка состояния
            for _k in ("pending_edittime_id", "pending_edittime_at",
                       "pending_edittime_chat_id", "pending_edittime_thread_id"):
                context.user_data.pop(_k, None)

            if (now_utc_ts() - pe_at) > 300:
                await send_to_context(update, context,
                    "Время ожидания истекло. Нажмите кнопку 🕐 ещё раз.")
                raise ApplicationHandlerStop

            if not text_value:
                await send_to_context(update, context,
                    "Пустой ввод. Примеры: 2026-04-01 09:00, завтра 14:00, через 2 часа")
                raise ApplicationHandlerStop

            reminder = await db.get_by_id(int(rid_time))
            if reminder is None or reminder.user_id != ctx.user_id:
                await send_to_context(update, context,
                    "Напоминание не найдено или создано не вами.")
                raise ApplicationHandlerStop

            user_tz = _user_tz(context.application.bot_data, ctx.user_id)
            try:
                dt_local, _ = parse_natural_when_and_text(
                    text_value.split(), default_text=reminder.text,
                    require_text=False, user_tz=user_tz,
                )
                new_ts = int(dt_local.astimezone(UTC).timestamp())
            except (ValueError, KeyError):
                await send_to_context(update, context,
                    "Не удалось распознать дату/время.\n"
                    "Примеры: 2026-04-01 09:00, завтра 14:00, через 2 часа")
                raise ApplicationHandlerStop

            if new_ts <= now_utc_ts():
                await send_to_context(update, context, "Указанное время уже прошло.")
                raise ApplicationHandlerStop

            await db.update_next_or_disable(int(rid_time),
                next_run_utc_ts=new_ts, enabled=ENABLED_ACTIVE)
            await wake_poller(context.application)
            logging.info("edit time | id=%s user_id=%s new_ts=%s",
                rid_time, ctx.user_id, new_ts)

            updated = await db.get_by_id(int(rid_time))
            enabled = updated.enabled if updated is not None else ENABLED_ACTIVE
            await send_to_context(update, context,
                f"✅ Напоминание #{rid_time} перенесено.\n"
                f"Новое время: {dt_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})",
                reply_markup=reminder_actions_kb(int(rid_time),
                    reminder.text, enabled=enabled, include_hide=True),
            )
            raise ApplicationHandlerStop

    rid = context.user_data.get("pending_edit_id")
    if rid is None:
        return

    pending_edit_chat_id = context.user_data.get("pending_edit_chat_id")
    pending_edit_thread_id = context.user_data.get("pending_edit_thread_id")
    if pending_edit_chat_id != ctx.chat_id or pending_edit_thread_id != ctx.thread_id:
        return

    pending_at = context.user_data.get("pending_edit_at", 0)
    if (now_utc_ts() - pending_at) > 300:
        context.user_data.pop("pending_edit_id", None)
        context.user_data.pop("pending_edit_at", None)
        context.user_data.pop("pending_edit_chat_id", None)
        context.user_data.pop("pending_edit_thread_id", None)
        await send_to_context(update, context, "Время ожидания нового текста истекло. Нажмите кнопку ещё раз.")
        raise ApplicationHandlerStop

    new_text = text_value
    if not new_text:
        await send_to_context(update, context, "Текст не может быть пустым. Попробуйте ещё раз.")
        raise ApplicationHandlerStop

    context.user_data.pop("pending_edit_id", None)
    context.user_data.pop("pending_edit_at", None)
    context.user_data.pop("pending_edit_chat_id", None)
    context.user_data.pop("pending_edit_thread_id", None)

    ok = await db.update_text_by_id_for_user(ctx.chat_id, ctx.user_id, int(rid), new_text)
    logging.info("edit text | id=%s chat_id=%s user_id=%s ok=%s", rid, ctx.chat_id, ctx.user_id, ok)

    if ok:
        updated = await db.get_by_id(int(rid))
        enabled = updated.enabled if updated is not None else ENABLED_ACTIVE
        await send_to_context(
            update, context,
            f"✅ Текст напоминания #{rid} обновлён:\n{new_text}",
            reply_markup=reminder_actions_kb(int(rid), new_text, enabled=enabled, include_hide=True),
        )
    else:
        await send_to_context(update, context, "Не удалось обновить — напоминание не найдено или создано не вами.")
    raise ApplicationHandlerStop

