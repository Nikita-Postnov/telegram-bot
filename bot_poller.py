"""
bot_poller.py — основной цикл опроса и отправки напоминаний.
"""
from __future__ import annotations
import asyncio
import os
import sqlite3
import logging
from datetime import datetime
from croniter import croniter
from zoneinfo import ZoneInfo
from telegram.ext import Application, ContextTypes

from config import (
    TZ, UTC, DEFAULT_TZ_KEY,
    POLL_INTERVAL_SECONDS, IDLE_SLEEP_SECONDS, MAX_SLEEP_SECONDS,
    ENABLED_ACTIVE, ENABLED_DISABLED,
    KIND_ONCE, KIND_EVERY, KIND_WEEKDAYS, KIND_WEEKLY,
    KIND_MONTHLY, KIND_YEARLY, KIND_MULTI_WEEKLY, KIND_CRON,
    now_utc_ts, PollerWake,
)
from utils import (
    parse_hhmm, next_weekday_occurrence, next_weekday_at,
    next_multi_weekday_at, next_monthly_at, next_yearly_at,
    decode_weekly_spec, decode_monthly_spec,
    decode_yearly_spec, decode_multi_weekly_spec,
)
from db import Db
from bot_render import fired_reminder_kb
from features_addon import is_quiet_now, quiet_hours_end_ts
from cross_notify import send_vk_message_sync

# ── Эскалация KIND_ONCE: повтор пока пользователь не нажмёт "Сделано" ──
ESCALATE_EVERY = int(os.environ.get("ESCALATE_EVERY", "600"))   # сек между повторами; 0 = выкл
ESCALATE_MAX   = int(os.environ.get("ESCALATE_MAX", "12"))      # макс. повторов; 0 = бесконечно

# ─────────────────────────────────────────────
#  Poller
# ─────────────────────────────────────────────


RECUR_ESCALATE_MAX = int(os.environ.get("RECUR_ESCALATE_MAX", "5"))


async def _try_escalate_recurring(db, r, ts: int) -> bool:
    """Эскалация повторяющихся: True — повтор запланирован, расписание не трогаем.

    Даёт до RECUR_ESCALATE_MAX повторов; затем сбрасывает счётчик и возвращает
    False, чтобы сработала обычная ветка перепланирования по расписанию.
    """
    try:
        _ee = await db.get_escalate_every(r.user_id)
    except Exception:
        _ee = ESCALATE_EVERY
    if not _ee or _ee <= 0:
        # Эскалация выключена — счётчик не должен утечь в следующий цикл.
        if (getattr(r, "escalate_count", 0) or 0) > 0:
            try:
                await db.reset_escalation_if_due_unchanged(r.id, r.next_run_utc_ts)
            except Exception:
                logging.warning("recur escalate: reset failed id=%s", r.id)
        return False
    cnt = getattr(r, "escalate_count", 0) or 0
    if RECUR_ESCALATE_MAX and cnt >= RECUR_ESCALATE_MAX:
        try:
            await db.reset_escalation_if_due_unchanged(r.id, r.next_run_utc_ts)
        except Exception:
            logging.warning("recur escalate: reset failed id=%s", r.id)
        return False
    _next = ts + _ee
    changed = await db.bump_due_if_unchanged(
        r.id, r.next_run_utc_ts, int(_next)
    )
    if changed:
        logging.info(
            "recur escalate | id=%s cnt=%s next=+%ss",
            r.id, cnt + 1, _ee
        )
    return changed


def _quiet_silent(user_id, escalated=False) -> bool:
    """Никогда не пропускаем доставку, только управляем звуком сообщения."""
    try:
        from notification_preferences import user_preferences
        prefs = user_preferences(user_id)
        if not prefs["reminder_sound"]:
            return True
        if escalated and prefs["quiet_escalated_sound"]:
            return False
        return bool(is_quiet_now(user_id))
    except Exception:
        return False


async def _send_with_retry(bot, r, send_text, _thread, kb, tries=(0, 2, 5, 10)):
    """Повторяем только запросы, явно отклонённые ограничением частоты."""
    from telegram.error import RetryAfter

    for attempt in range(len(tries)):
        try:
            return await bot.send_message(
                chat_id=r.chat_id,
                text=send_text,
                message_thread_id=_thread,
                disable_web_page_preview=True,
                reply_markup=kb,
                disable_notification=_quiet_silent(r.user_id, getattr(r, "escalate_count", 0) > 0),
            )
        except RetryAfter as exc:
            if attempt + 1 >= len(tries):
                raise
            retry_after = exc.retry_after
            if hasattr(retry_after, "total_seconds"):
                retry_after = retry_after.total_seconds()
            delay = max(float(tries[attempt + 1]), float(retry_after), 0)
            logging.warning(
                "send rate limited | id=%s delay=%s",
                r.id, delay,
            )
            await asyncio.sleep(delay)
        except Exception:
            #НП: После сетевого сбоя результат отправки может быть неизвестен.
            #НП: Немедленный повтор способен создать второе сообщение.
            logging.warning(
                "send uncertain or rejected | id=%s",
                r.id,
                exc_info=True,
            )
            raise


async def send_reminder_payload(bot, r, send_text, thread, kb):
    #НП: Одинаковая отправка исходных и восстановленных уведомлений.
    file_id = getattr(r, "attachment_file_id", None)
    file_type = getattr(r, "attachment_type", None)

    _silent = _quiet_silent(r.user_id, getattr(r, "escalate_count", 0) > 0)

    if file_id and file_type == "photo":
        return await bot.send_photo(
            chat_id=r.chat_id,
            photo=file_id,
            caption=r.text or None,
            message_thread_id=thread,
            reply_markup=kb,
            disable_notification=_silent,
        )

    if file_id and file_type == "document":
        return await bot.send_document(
            chat_id=r.chat_id,
            document=file_id,
            caption=r.text or None,
            message_thread_id=thread,
            reply_markup=kb,
            disable_notification=_silent,
        )

    if file_id and file_type == "video":
        return await bot.send_video(
            chat_id=r.chat_id,
            video=file_id,
            caption=r.text or None,
            message_thread_id=thread,
            reply_markup=kb,
            disable_notification=_silent,
        )

    #НП: MiniApp хранит файлы локально и записывает JSON в reminders.attachments.
    #НП: Эти вложения не имеют Telegram file_id; отправляем исходные файлы.
    from reminder_media import caption_fits, send_file, stored_files

    files = stored_files(r)
    if files:
        if caption_fits(send_text):
            # Первое вложение является самим уведомлением с кнопками.
            sent = await send_file(
                bot, r, files[0], thread, _silent,
                caption=send_text, keyboard=kb,
            )
            additional = files[1:]
        else:
            # Длинный текст не помещается в caption Telegram (1024 UTF-16).
            sent = await _send_with_retry(bot, r, send_text, thread, kb)
            additional = files

        for file in additional:
            try:
                await send_file(
                    bot, r, file, thread, _silent,
                    caption="📎 " + file[1][:900],
                )
            except Exception:
                # Основное напоминание уже отправлено; ошибка дополнительного
                # вложения не должна вызвать повтор его сообщения с кнопками.
                logging.exception(
                    "reminder extra attachment failed | id=%s name=%s",
                    r.id, file[1],
                )
        return sent

    return await _send_with_retry(
        bot, r, send_text, thread, kb
    )


async def finalize_delivered_reminder(app, db, bot, r, ts):
    #НП: Единое завершение обычной и восстановленной доставки.
    # Удаляем команду и карточку-подтверждение (только одноразовые)
    if r.kind == KIND_ONCE:
        for _mid in (getattr(r, "cmd_msg_id", None), getattr(r, "card_msg_id", None)):
            if _mid:
                try:
                    await bot.delete_message(chat_id=r.chat_id, message_id=_mid)
                except Exception as _de:
                    logging.debug("cleanup delete failed | id=%s mid=%s err=%r", r.id, _mid, _de)

    # Reschedule
    try:
        user_tz_key = app.bot_data.get("user_tz", {}).get(r.user_id, DEFAULT_TZ_KEY)
        try:
            u_tz = ZoneInfo(user_tz_key)
        except Exception:
            u_tz = TZ
        now_u = datetime.now(tz=u_tz)

        if r.kind == KIND_ONCE:
            _cnt = getattr(r, "escalate_count", 0)
            try:
                _ee = await db.get_escalate_every(r.user_id)
            except Exception:
                _ee = ESCALATE_EVERY
            _can_escalate = (
                _ee > 0
                and (ESCALATE_MAX == 0 or _cnt < ESCALATE_MAX)
            )
            if _can_escalate:
                _next = ts + _ee
                await db.bump_due_if_unchanged(r.id, r.next_run_utc_ts, int(_next))
            else:
                await db.update_due_if_unchanged(r.id, r.next_run_utc_ts, None, enabled=ENABLED_DISABLED)
        elif await _try_escalate_recurring(db, r, ts):
            pass
        elif r.kind == KIND_EVERY and r.interval_seconds is not None:
            # Для interval-напоминаний НЕ сдвигаем next_run автоматически.
            # Ставим заглушку (10 лет вперёд), чтобы поллер не повторял уведомление.
            # Сдвиг произойдёт ТОЛЬКО когда пользователь нажмёт "✅ Сделано"
            # (см. dismiss callback в bot_callbacks.py).
            far_future = ts + 10 * 365 * 86400
            #НП: Сдвиг срока и сброс счётчика — одна операция SQLite.
            await db.update_due_if_unchanged(
                r.id, r.next_run_utc_ts, far_future,
                enabled=ENABLED_ACTIVE, reset_escalation=True
            )
        elif r.kind == KIND_WEEKDAYS and r.weekday_time_hhmm is not None:
            t = parse_hhmm(r.weekday_time_hhmm)
            nxt = next_weekday_occurrence(now_u, t)
            await db.update_due_if_unchanged(r.id, r.next_run_utc_ts, int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
        elif r.kind == KIND_WEEKLY and r.weekday_time_hhmm is not None:
            wd, t = decode_weekly_spec(r.weekday_time_hhmm)
            nxt = next_weekday_at(now_u, wd, t)
            await db.update_due_if_unchanged(r.id, r.next_run_utc_ts, int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
        elif r.kind == KIND_MONTHLY and r.weekday_time_hhmm is not None:
            day, t = decode_monthly_spec(r.weekday_time_hhmm)
            nxt = next_monthly_at(now_u, day, t)
            await db.update_due_if_unchanged(r.id, r.next_run_utc_ts, int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
        elif r.kind == KIND_YEARLY and r.weekday_time_hhmm is not None:
            mo, d, t = decode_yearly_spec(r.weekday_time_hhmm)
            nxt = next_yearly_at(now_u, mo, d, t)
            await db.update_due_if_unchanged(r.id, r.next_run_utc_ts, int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
        elif r.kind == KIND_MULTI_WEEKLY and r.weekday_time_hhmm is not None:
            wds, t = decode_multi_weekly_spec(r.weekday_time_hhmm)
            nxt = next_multi_weekday_at(now_u, wds, t)
            await db.update_due_if_unchanged(r.id, r.next_run_utc_ts, int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
        elif r.kind == KIND_CRON and r.cron_expr is not None:
            try:
                itr = croniter(r.cron_expr, now_u)
                nxt = itr.get_next(datetime)
                next_ts = int(nxt.astimezone(UTC).timestamp())

                #НП: Проверяем формат чек-листа перед обновлением.
                checklist = getattr(r, "checklist", None)
                if checklist:
                    import json as _rj
                    parsed = _rj.loads(checklist)
                    if isinstance(parsed, list):
                        items = [
                            dict(item, d=False)
                            for item in parsed
                        ]
                        await db.update_cron_due_and_checklist(
                            r.id,
                            r.next_run_utc_ts,
                            next_ts,
                            checklist,
                            _rj.dumps(items, ensure_ascii=False),
                        )
                    else:
                        await db.update_due_if_unchanged(
                            r.id, r.next_run_utc_ts,
                            next_ts, enabled=ENABLED_ACTIVE
                        )
                else:
                    await db.update_due_if_unchanged(
                        r.id, r.next_run_utc_ts,
                        next_ts, enabled=ENABLED_ACTIVE
                    )
            except Exception as e:
                logging.exception(
                    "cron reschedule error | id=%s expr=%r err=%r",
                    r.id, r.cron_expr, e
                )
                await db.update_due_if_unchanged(
                    r.id, r.next_run_utc_ts,
                    None, enabled=ENABLED_DISABLED
                )
        else:
            await db.update_due_if_unchanged(r.id, r.next_run_utc_ts, None, enabled=ENABLED_DISABLED)
    except Exception as e:
        logging.exception("reschedule error | id=%s err=%r", r.id, e)
        raise


async def reconcile_normal_sent_deliveries(app, db, bot):
    #НП: Завершаем только расписание уже подтверждённой отправки.
    #НП: Telegram API отправки сообщений здесь не вызывается.
    rows = await db.get_unfinished_sent_deliveries(limit=20)
    for item in rows:
        try:
            reminder = await db.get_by_id(int(item["reminder_id"]))
            if (
                reminder is None
                or reminder.enabled != ENABLED_ACTIVE
                or reminder.next_run_utc_ts != int(item["scheduled_ts"])
            ):
                continue
            await finalize_delivered_reminder(
                app, db, bot, reminder, now_utc_ts()
            )
        except Exception:
            logging.exception(
                "normal sent reconciliation failed | reminder=%s",
                item["reminder_id"],
            )


async def poller(app: Application) -> None:
    db: Db = app.bot_data["db"]
    bot = app.bot
    wake: PollerWake = app.bot_data["poller_wake"]
    supervisor = app.bot_data.get("poller_supervisor")
    token = wake.token()
    _db_err_count = 0
    _DB_ERR_THRESHOLD = 5

    while True:
        if supervisor is not None:
            supervisor.mark("cycle_start")
        try:
            #НП: До очереди завершаем подтверждённые отправки после сбоя.
            await reconcile_normal_sent_deliveries(app, db, bot)
            ts = now_utc_ts()
            expired_pauses = await db.get_due_pause_expirations(ts)
            if expired_pauses:
                from bot_callbacks import resolve_resume_next_run_utc_ts
                from config import _user_tz
                for paused in expired_pauses:
                    tz = _user_tz(app.bot_data, paused.user_id)
                    next_run = resolve_resume_next_run_utc_ts(paused, tz)
                    if paused.kind == KIND_ONCE:
                        next_run = max(ts + 1, paused.next_run_utc_ts)
                    await db.resume_expired_pause(paused.id, paused.pause_until_utc_ts, next_run)
            due = await db.get_due(ts, limit=50)
            _db_err_count = 0
            if due:
                now_local = datetime.now(tz=TZ)
                for r in due:
                    if supervisor is not None:
                        supervisor.mark("reminder_start")
                    #НП: Пропускаем срабатывание, изменённое после чтения списка.
                    if not await db.is_due_unchanged(
                        r.id, r.next_run_utc_ts
                    ):
                        continue
                    # Determine if recurring for snooze keyboard
                    is_recurring = r.kind in (KIND_EVERY, KIND_WEEKDAYS, KIND_WEEKLY, KIND_MONTHLY, KIND_YEARLY, KIND_MULTI_WEEKLY, KIND_CRON)
                    #НП: Старые подтверждения остаются постоянными; новый цикл имеет новый msg_id.
                    kb = fired_reminder_kb(r.id, is_recurring)
                    send_text = r.text
                    _ec = getattr(r, "escalate_count", 0)
                    _esc_prefix = f"⚠️ Повторно ({_ec}): " if _ec > 0 else ""
                    send_text = _esc_prefix + send_text
                    if getattr(r, "checklist", None):
                        try:
                            import json as _cljson
                            _cldata = _cljson.loads(r.checklist)
                            if isinstance(_cldata, dict) and _cldata.get("cl_ref"):
                                import check_addon as _ca
                                _clname = _cldata["cl_ref"]
                                _clitems = _ca._get_items(r.user_id, _clname)
                                send_text = _esc_prefix + "⏰ " + _ca._format_text(_clname, _clitems)
                                kb = _ca._build_fired_kb(r.id, _clitems)
                            else:
                                import checklist_addon as _cl
                                kb = _cl._build_kb(r.id, _cldata)
                        except Exception:
                            pass

                    # Тихие часы: шлём всегда, но без звука (disable_notification в _send_with_retry)

                    # Send with snooze buttons (NEW)
                    # thread_id осмыслен только для групп (chat_id < 0).
                    # В личке (chat_id > 0) тред НЕ передаём — иначе Telegram
                    # отбивает "Message thread not found" (особенно если ДР
                    # создавался во временном треде business-аккаунта).
                    _thread = r.thread_id if (r.chat_id and r.chat_id < 0) else None
                    _tg_delivery_ok = False
                    _sent = None
                    try:
                        #НП: Повторно проверяем срок непосредственно перед Telegram API.
                        if not await db.is_due_unchanged(
                            r.id, r.next_run_utc_ts
                        ):
                            continue
                        #НП: Фиксируем попытку до обращения к Telegram API.
                        #НП: Повторная попытка этого срабатывания запрещена.
                        claimed = await db.begin_delivery_attempt(
                            r.id, r.next_run_utc_ts, now_utc_ts()
                        )
                        if not claimed:
                            continue
                        if supervisor is not None:
                            supervisor.mark("telegram_send")
                        _sent = await send_reminder_payload(
                            bot, r, send_text, _thread, kb
                        )
                        if supervisor is not None:
                            supervisor.mark("telegram_response")
                        #НП: Сохраняем сообщение и подтверждение одной транзакцией.
                        recorded = await db.record_sent_delivery(
                            r.id,
                            r.next_run_utc_ts,
                            r.chat_id,
                            _sent.message_id,
                            now_utc_ts(),
                        )
                        if not recorded:
                            raise RuntimeError(
                                "Delivery confirmation was not recorded"
                            )
                        _tg_delivery_ok = True
                        logging.info(
                            "send | id=%s chat_id=%s user_id=%s thread_id=%s kind=%s",
                            r.id, r.chat_id, r.user_id, r.thread_id, r.kind,
                        )
                    except Exception as e:
                        logging.exception("send error | id=%s chat_id=%s err=%r", r.id, r.chat_id, e)
                        #НП: Неопределённую отправку сохраняем без автоматического повтора.
                        try:
                            await db.finish_delivery_attempt(
                                r.id,
                                r.next_run_utc_ts,
                                "uncertain",
                                now_utc_ts(),
                                telegram_message_id=(
                                    getattr(_sent, "message_id", None)
                                ),
                                error_type=type(e).__name__,
                            )
                        except Exception:
                            logging.exception(
                                "delivery journal update failed | id=%s",
                                r.id,
                            )
                        # Алерт владельцу о недоставленном напоминании.
                        # Не шлём, если падает чат самого владельца (алерт тоже
                        # не дойдёт) и не чаще одного раза на reminder за прогон.
                        _OWNER_ID = 507121583
                        if r.chat_id != _OWNER_ID:
                            from notification_preferences import user_preferences
                            owner_cfg = user_preferences(_OWNER_ID)
                            if owner_cfg["system_delivery_errors_enabled"]:
                                if not hasattr(poller, "_alerted"):
                                    poller._alerted = set()
                                if r.id not in poller._alerted:
                                    poller._alerted.add(r.id)
                                    try:
                                        await bot.send_message(
                                            chat_id=_OWNER_ID,
                                            text=(f"⚠️ Не доставлено напоминание #{r.id}\n"
                                                  f"chat={r.chat_id} user={r.user_id}\n"
                                                  f"причина: {type(e).__name__}: {str(e)[:150]}"),
                                            disable_web_page_preview=True,
                                            disable_notification=(
                                                not owner_cfg["system_delivery_errors_sound"]
                                                or is_quiet_now(_OWNER_ID)
                                            ),
                                        )
                                    except Exception:
                                        logging.exception(
                                            "failed to alert owner about undelivered #%s", r.id
                                        )

                        #НП: Ошибка Telegram не должна блокировать доставку в VK.
                    # Кросс-уведомление в VK — НЕЗАВИСИМО от TG.
                    # Падение TG (прокси) не мешает VK и наоборот. vk_peer_id
                    # заполнен только у напоминаний владельца (у гостей None),
                    # поэтому гостевые в VK владельца не дублируются.
                    # В VK шлём только первое срабатывание: эскалацию
                    # (Повторно N) там не погасить, копится мусор.
                    if getattr(r, "vk_peer_id", None):
                        try:
                            import asyncio as _asyncio
                            _vk_ok = await _asyncio.to_thread(
                                send_vk_message_sync, send_text, r.vk_peer_id, r.id
                            )
                            logging.info("vk dup | id=%s peer=%s ok=%s",
                                         r.id, r.vk_peer_id, _vk_ok)
                        except Exception as _ve:
                            logging.exception("vk send error | id=%s peer=%s err=%r",
                                              r.id, r.vk_peer_id, _ve)
                    #НП: После ошибки Telegram не удаляем карточку и не меняем срок.
                    if not _tg_delivery_ok:
                        continue
                    #НП: Завершаем доставку общим механизмом.
                    await finalize_delivered_reminder(
                        app, db, bot, r, ts
                    )
            #НП: Выполняем подтверждённые повторы после штатной очереди.
            from delivery_recovery_executor import process_delivery_recoveries
            await process_delivery_recoveries(app, db, bot)
        except asyncio.CancelledError:
            raise
        except sqlite3.DatabaseError as e:
            _db_err_count += 1
            logging.error("poller DB error #%d/%d: %r", _db_err_count, _DB_ERR_THRESHOLD, e)
            if _db_err_count >= _DB_ERR_THRESHOLD:
                logging.critical("poller: persistent DB failure, exiting for systemd restart")
                os._exit(1)
        except Exception as e:
            logging.exception("poller error | err=%r", e)

        # Sleep until next reminder (or wake signal)
        try:
            ts = now_utc_ts()
            next_ts = await db.get_next_enabled_run_utc_ts()
            pause_ts = await db.next_pause_expiration()
            if pause_ts is not None:
                next_ts = min(next_ts, pause_ts) if next_ts is not None else pause_ts
            _db_err_count = 0
            if next_ts is None:
                timeout = float(IDLE_SLEEP_SECONDS)
            else:
                timeout = float(max(1, min(MAX_SLEEP_SECONDS, int(next_ts) - int(ts))))
        except sqlite3.DatabaseError as e:
            _db_err_count += 1
            logging.error("poller schedule DB error #%d/%d: %r", _db_err_count, _DB_ERR_THRESHOLD, e)
            if _db_err_count >= _DB_ERR_THRESHOLD:
                logging.critical("poller: persistent DB failure, exiting for systemd restart")
                os._exit(1)
            timeout = float(POLL_INTERVAL_SECONDS)
        except Exception as e:
            logging.exception("poller schedule error | err=%r", e)
            timeout = float(POLL_INTERVAL_SECONDS)
        if supervisor is not None:
            supervisor.mark("idle_wait")
        token = await wake.wait(token, timeout)


# ─────────────────────────────────────────────
#  Error handler
# ─────────────────────────────────────────────


_STALE_BUTTON_ERRORS = (ValueError, IndexError, KeyError, TypeError)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    import html as _html
    import traceback as _tb
    logging.exception("handler error | err=%r", context.error)
    # STALEBTN v1: кнопка из старого сообщения (после рестарта нет состояния, другой формат данных) —
    # раньше у человека просто крутились часики. Отвечаем на нажатие, чтобы было понятно, что делать.
    q = getattr(update, "callback_query", None)
    if q is not None:
        try:
            await q.answer("Кнопка устарела — открой раздел заново"
                           if isinstance(context.error, _STALE_BUTTON_ERRORS) else "Не получилось — попробуй ещё раз")
        except Exception:
            pass
    try:
        tb_text = "".join(_tb.format_exception(None, context.error, context.error.__traceback__))
        tb_short = tb_text[-3500:]
        upd_repr = ""
        try:
            if update is not None and hasattr(update, "to_dict"):
                upd_repr = _html.escape(str(update.to_dict()))[:500]
        except Exception:
            upd_repr = "<update repr failed>"
        text = (
            "<b>⚠️ Bot exception</b>\n"
            f"<b>type:</b> {_html.escape(type(context.error).__name__)}\n"
            f"<b>msg:</b> {_html.escape(str(context.error))[:300]}\n"
            f"<b>update:</b> <code>{upd_repr}</code>\n\n"
            f"<pre>{_html.escape(tb_short)}</pre>"
        )
        await context.bot.send_message(
            chat_id=507121583, text=text, parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception:
        logging.exception("Failed to deliver error notification to admin")
