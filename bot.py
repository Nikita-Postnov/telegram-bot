from __future__ import annotations
import asyncio
from proxy_config import PROXY_URL
import contextlib
import logging
logging.getLogger("apscheduler").setLevel(logging.WARNING)
import os
import re
import sys
from datetime import datetime, timedelta, time
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo
import html
import traceback
from order_addon import register as register_order
import users_registry
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from config import (
    DB_PATH, BASE_DIR, TZ, UTC, BOT_START_TIME, DEFAULT_TZ_KEY,
    POLL_INTERVAL_SECONDS, IDLE_SLEEP_SECONDS, MAX_SLEEP_SECONDS,
    DEFAULT_REMINDER_TIME,
    ENABLED_ACTIVE, ENABLED_PAUSED, ENABLED_DISABLED,
    KIND_ONCE, KIND_EVERY, KIND_WEEKDAYS, KIND_WEEKLY,
    KIND_MONTHLY, KIND_YEARLY, KIND_MULTI_WEEKLY,
    now_utc_ts, _user_tz,
    _read_optional_int_file, _startup_messages_enabled,
    STATUS_CHAT_ID_FILE, STATUS_TOPIC_ID_FILE,
    _UpdateContext, _extract_context, _send_startup_status,
    PollerWake, wake_poller,
)
from utils import (
    RE_DATE, RE_TIME, RE_TIME_HH, RE_TIME_HHMM,
    RE_IN_ENG, RE_IN_RU, RE_TOMORROW, RE_TODAY, RE_NOW,
    RE_EVERY_EN, RE_EVERY_RU, RE_WEEKDAY_RU, RE_WEEKDAY_EN,
    RE_AT_RU, RE_AT_EN, RE_DAY_AFTER_TOMORROW_RU, RE_DAY_AFTER_TOMORROW_EN,
    RE_HALF_RU, RE_HALF_HOUR_EN, RE_WEEK_RU, RE_WEEK_EN,
    RE_MONTH_UNIT_RU, RE_MONTH_UNIT_EN, RE_ONE_AND_HALF_RU,
    RE_MONTHLY_RU, RE_YEARLY_RU, RE_YEARLY_EN,
    RE_MULTI_WEEKDAY_RU, RE_MULTI_WEEKDAY_EN,
    WEEKDAYS_RU_MAP, WEEKDAYS_EN_MAP,
    RU_MONTHS_GEN, RU_MONTHS_MAP, UNITS_MAP,
    normalize_time_token, _looks_like_time_token,
    parse_hhmm, parse_time_token,
    normalize_iso_date_token, normalize_unit_token,
    _normalize_weekday_token, weekday_number, parse_multi_weekdays,
    _normalize_month_token, month_number_from_ru,
    normalize_args_optional_at,
    next_weekday_at, next_weekday_occurrence, next_multi_weekday_at,
    next_monthly_at, next_yearly_at,
    encode_weekly_spec, decode_weekly_spec,
    encode_multi_weekly_spec, decode_multi_weekly_spec,
    encode_monthly_spec, decode_monthly_spec,
    encode_yearly_spec, decode_yearly_spec,
    interval_seconds, parse_date_time_local,
    parse_ru_day_month_year, _is_year_token,
    format_duration_hm, utc_ts_to_local_str, _format_interval,
    escape_md, preview_btn,
)
from db import Db, ReminderRow
from features_addon import is_quiet_now, quiet_hours_end_ts
from cross_notify import send_vk_message_sync

# ─────────────────────────────────────────────
#  Helpers (bot_helpers.py)
# ─────────────────────────────────────────────
from bot_helpers import (
    resolve_rid,
    _thread_id_from_message, thread_id_from_update,
    send_to_context, try_delete_user_command,
    _message_text_or_caption, _timer_key,
)

# ─────────────────────────────────────────────
#  Rendering (bot_render.py)
# ─────────────────────────────────────────────
from bot_render import (
    RU_WD_NAMES, render_kind, render_rows_with_numbers,
    reminder_position, build_rows_kb_numbered,
    build_mixed_rows_kb_numbered, reminder_actions_kb,
    fired_reminder_kb, _bot_build_today_text,
)


# ─────────────────────────────────────────────
#  Callbacks (bot_callbacks.py)
# ─────────────────────────────────────────────
from bot_commands import (
    _save_user_chat, cmd_start_inline,
    cmd_help, cb_help_page, cmd_app, cmd_dash, cmd_ping, cmd_ping_meet, cmd_meet, cmd_meet_set, cmd_meet_del,
    cmd_start, cmd_stop, cmd_tz, cmd_export, cmd_clone, cmd_info,
)

from bot_callbacks import (
    resolve_resume_next_run_utc_ts, _refresh_list_in_message,
    on_callback, on_edit_text_message,
    cmd_rem, cmd_add_every, cmd_add_weekdays,
    cmd_list, cmd_list_all, cmd_next, cmd_next_all,
    cmd_del, cmd_del_all, cmd_del_topic,
    cmd_pause, cmd_resume, cmd_status,
)

# ─────────────────────────────────────────────
#  Poller + Error (bot_poller.py)
# ─────────────────────────────────────────────
from bot_parsers import parse_natural_when_and_text
from bot_commands import cmd_add_cron
from bot_poller import poller, on_error
from poller_health import inspect_poller


# ─────────────────────────────────────────────
#  Application lifecycle
# ─────────────────────────────────────────────


_SHORT_MENU = [
    ("what", "Что я умею"),
    ("q", "Создать напоминание (кнопки)"),
    ("list", "Активные напоминания"),
    ("today_plan", "План на сегодня"),
    ("dl", "Скачать видео/фото/звук"),
    ("note", "Заметки"),
    ("todo", "Задачи"),
    ("check", "Чек-листы"),
    ("route", "Маршрут"),
    ("search", "Поиск везде"),
    ("health", "Состояние бота"),
    ("admin", "Панель ссылок"),
    ("vault", "🔐 Пароли — список"),
    ("vault_add", "🔐 Добавить: название | логин | пароль"),
    ("vault_unlock", "🔐 Разблокировать (мастер-пароль)"),
    ("vault_lock", "🔐 Заблокировать"),
    ("vault_del", "🔐 Удалить запись по номеру"),
    ("vault_hint", "🔐 Подсказка к мастер-паролю"),
    ("vault_passwd", "🔐 Сменить мастер-пароль"),
]


def _build_menu_commands(app) -> list:
    """Build up to 100 Telegram menu commands from /help descriptions."""
    import re as _re
    import pathlib as _pl
    from telegram import BotCommand
    from telegram.ext import CommandHandler as _CH
    registered = set()
    for _grp in app.handlers.values():
        for _h in _grp:
            if isinstance(_h, _CH):
                for _c in _h.commands:
                    registered.add(_c)
    try:
        src = _pl.Path(__file__).with_name("bot_commands.py").read_text(encoding="utf-8")
    except Exception:
        return []
    out, seen = [], set()
    for m in _re.finditer(r'"/([a-zA-Z0-9_]{1,32})\b[^"]*?\s[\u2014\-]\s([^"]+)"', src):
        cmd = m.group(1).lower()
        desc = m.group(2).strip()[:256]
        if cmd in seen or cmd not in registered:
            continue
        seen.add(cmd)
        out.append(BotCommand(cmd, desc))
        if len(out) >= 100:
            break
    if not any(_x.command == "help" for _x in out):
        out.insert(0, BotCommand("help", "Помощь — список команд"))
        out = out[:100]
    _short = []
    for _name, _fb in _SHORT_MENU:
        _c = next((x for x in out if x.command == _name), None)
        _short.append(_c if _c is not None else BotCommand(_name, _fb))
    return _short or out


async def _capture_chat(update, context) -> None:
    """Автозаполнение chat_id в реестре при первом сообщении пользователя.
    Не блокирует обработку (group=-2, только пишет chat_id мимоходом)."""
    try:
        u = update.effective_user
        c = update.effective_chat
        if u and c:
            import users_registry as _ur
            if _ur.is_registered(u.id) and _ur.user_chat(u.id) is None:
                _ur.set_user_chat(u.id, c.id)
    except Exception:
        pass


async def post_init(app: Application) -> None:
    # Реестр пользователей: создаём users.json при первом старте (fail-safe).
    try:
        users_registry.migrate_if_needed()
    except Exception:
        logging.exception("users_registry migrate failed (non-fatal)")
    db = Db(DB_PATH)
    await db.init()
    app.bot_data["db"] = db
    app.bot_data["poller_wake"] = PollerWake()
    app.bot_data["poller_started_mono"] = asyncio.get_running_loop().time()
    app.bot_data["poller_progress_mono"] = None
    app.bot_data["poller_cycle_count"] = 0
    app.bot_data["poller_shutting_down"] = False
    task = asyncio.create_task(poller(app), name="reminder-poller")
    app.bot_data["poller_task"] = task

    def _log_poller_completion(done_task):
        if app.bot_data.get("poller_shutting_down"):
            return
        if done_task.cancelled():
            logging.critical("poller task cancelled unexpectedly")
            return
        try:
            done_task.result()
        except BaseException:
            logging.exception("poller task terminated unexpectedly")
        else:
            logging.critical("poller task returned unexpectedly")

    task.add_done_callback(_log_poller_completion)
    try:
        _menu = _build_menu_commands(app)
        if _menu:
            from telegram import (
                BotCommandScopeDefault,
                BotCommandScopeAllPrivateChats,
                BotCommandScopeAllGroupChats,
                BotCommandScopeAllChatAdministrators,
            )
            for _scope in (BotCommandScopeDefault(),
                           BotCommandScopeAllPrivateChats(),
                           BotCommandScopeAllGroupChats(),
                           BotCommandScopeAllChatAdministrators()):
                await app.bot.set_my_commands(_menu, scope=_scope)
            logging.info("set_my_commands: %d commands (all scopes)", len(_menu))
            # Гостям — урезанное меню: только доступные им команды (ДР + id + help).
            # Ставится per-chat, имеет приоритет над общими scope, так что гость
            # не увидит в выпадашке команды, которые ему всё равно недоступны.
            try:
                from telegram import BotCommandScopeChat, BotCommand
                _guest_menu = [
                    BotCommand("birthdays", "Дни рождения"),
                    BotCommand("id", "Мой Telegram ID"),
                    BotCommand("help", "Помощь"),
                ]
                from birthday_addon import _bday_guests
                _guests = _bday_guests()
                for _gid in _guests:
                    try:
                        await app.bot.set_my_commands(
                            _guest_menu, scope=BotCommandScopeChat(chat_id=_gid))
                    except Exception as _ge:
                        logging.warning("guest menu for %s failed: %r", _gid, _ge)
                if _guests:
                    logging.info("guest menu set for %d guests", len(_guests))
            except Exception as _ge:
                logging.warning("guest menu setup failed: %r", _ge)
    except Exception as _e:
        logging.warning("set_my_commands failed: %r", _e)

    # ── Health HTTP-endpoint на 127.0.0.1:9102/healthz ─────────────
    try:
        from aiohttp import web as _aiohttp_web
        import asyncio as _asyncio_h

        async def _health_handler(request):
            _poller = inspect_poller(
                app.bot_data, max_sleep_seconds=MAX_SLEEP_SECONDS)
            if _poller["status"] not in ("ok", "starting"):
                return _aiohttp_web.json_response(
                    {"status": _poller["status"], "poller": _poller},
                    status=503)
            _db = app.bot_data.get("db")
            if _db is None:
                return _aiohttp_web.json_response(
                    {"status": "no_db"}, status=503)
            try:
                next_ts = await _asyncio_h.wait_for(
                    _db.get_next_enabled_run_utc_ts(), timeout=3.0)
                return _aiohttp_web.json_response(
                    {"status": "ok", "next_run_utc_ts": next_ts,
                     "poller": _poller})
            except _asyncio_h.TimeoutError:
                return _aiohttp_web.json_response(
                    {"status": "db_timeout"}, status=503)
            except Exception as _e:
                return _aiohttp_web.json_response(
                    {"status": "db_error", "error": str(_e)[:200]}, status=503)

        async def _wake_handler(request):
            """Будит поллер: дашборд пишет напоминания в БД напрямую,
            без этого они ждут до MAX_SLEEP_SECONDS."""
            try:
                from config import wake_poller as _wp
                await _wp(app)
                _poller = inspect_poller(
                    app.bot_data, max_sleep_seconds=MAX_SLEEP_SECONDS)
                if _poller["status"] not in ("ok", "starting"):
                    return _aiohttp_web.json_response(
                        {"status": "poller_unavailable", "poller": _poller},
                        status=503)
                return _aiohttp_web.json_response({"status": "ok"})
            except Exception as _e:
                return _aiohttp_web.json_response(
                    {"status": "error", "error": str(_e)[:200]}, status=500)

        async def _doctor_fix_handler(request):
            """Doctor из Mini App: проверка целостности + починка. Возвращает JSON-отчёт."""
            try:
                import doctor_addon as _doc
                import doctor_core as _dcore
                import time as _t
                _db = app.bot_data.get("db")
                if _db is None:
                    return _aiohttp_web.json_response(
                        {"ok": False, "error": "no_db"}, status=503)
                try:
                    _rows = await _db.fetch_all_reminders_raw()
                    _fts = await _db.fetch_fts_reminder_ids()
                    _geo = await _db.fetch_geocode_kinds()
                except Exception as _e:
                    _rows, _fts, _geo = [], set(), set()
                _ids = {r.get("id") for r in _rows if r.get("id") is not None}
                _now = int(_t.time())
                _sections = await _asyncio_h.to_thread(
                    _doc._run_checks_sync, _rows, _ids, _fts, _geo, _now)
                _report = _dcore.format_report(_sections)
                _ft = await _asyncio_h.to_thread(_doc._fix_tags_sync)
                _fu = await _asyncio_h.to_thread(_doc._fix_notes_user_sync)
                _fd = await _asyncio_h.to_thread(_doc._fix_todos_shape_sync)
                return _aiohttp_web.json_response({
                    "ok": True,
                    "report": _report,
                    "fixed": {"tags": _ft, "notes_user": _fu, "todos_shape": _fd},
                })
            except Exception as _e:
                return _aiohttp_web.json_response(
                    {"ok": False, "error": str(_e)[:300]}, status=500)

        async def _notify_dm_handler(request):
            """Оповещение о входящем ЛС от userbot: пишет в топик owner."""
            try:
                _data = await request.json()
            except Exception:
                _data = {}
            _name = str(_data.get("name", "?"))[:128]
            _preview = str(_data.get("preview", ""))[:300]
            import html as _html_dm
            _txt = (
                "\U0001F4E8 <b>Новое личное сообщение в Telegram</b>\n"
                "\u041e\u0442: " + _html_dm.escape(_name) + "\n"
                + _html_dm.escape(_preview)
            )
            try:
                await app.bot.send_message(
                    chat_id=-1003710661511,
                    message_thread_id=14204,
                    text=_txt,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                return _aiohttp_web.json_response({"ok": True})
            except Exception as _e:
                import logging as _lg_dm
                _lg_dm.warning("notify_dm send failed: %r", _e)
                return _aiohttp_web.json_response(
                    {"ok": False, "error": str(_e)[:200]}, status=500)

        # НП: Тестовое сообщение отправляется только через локальный бот по запросу MiniApp.
        # НП: Сервис слушает 127.0.0.1; внешний API проверяет подпись Telegram.
        _test_notification_last = {}
        async def _test_notification_handler(request):
            import time as _tcheck
            from bot_poller import _quiet_silent
            from telegram.error import Forbidden as _TgForbidden
            try:
                payload = await request.json()
                uid = payload.get("uid") if isinstance(payload, dict) else None
                if type(uid) is not int or uid <= 0 or uid >= 10**16:
                    return _aiohttp_web.json_response(
                        {"ok": False, "error": "invalid_user"}, status=400)
            except Exception:
                return _aiohttp_web.json_response(
                    {"ok": False, "error": "bad_request"}, status=400)
            now = _tcheck.monotonic()
            if now - _test_notification_last.get(uid, -1e9) < 60:
                return _aiohttp_web.json_response(
                    {"ok": False, "error": "rate_limited"}, status=429)
            try:
                await app.bot.send_message(
                    chat_id=uid,
                    text="🔔 NPCore — тестовое уведомление.\n"
                         "Настройки звука применены; итоговый звук зависит и от Telegram.",
                    disable_notification=_quiet_silent(uid),
                )
                _test_notification_last[uid] = now
                return _aiohttp_web.json_response({"ok": True, "sent": True})
            except _TgForbidden:
                return _aiohttp_web.json_response(
                    {"ok": False, "error": "bot_not_started"}, status=403)
            except Exception:
                logging.exception("test notification failed to user %s", uid)
                return _aiohttp_web.json_response(
                    {"ok": False, "error": "delivery_failed"}, status=502)

        _health_app = _aiohttp_web.Application()
        _health_app.router.add_get("/healthz", _health_handler)
        _health_app.router.add_post("/wake", _wake_handler)
        _health_app.router.add_post("/doctor_fix", _doctor_fix_handler)
        _health_app.router.add_post("/notify_dm", _notify_dm_handler)
        _health_app.router.add_post("/test_notification", _test_notification_handler)
        try:
            import recall_addon as _recall
            _health_app.router.add_post("/recall", _recall.http_handler(app))
        except Exception as _re:
            import logging as _lg_rc
            _lg_rc.warning("recall http route failed: %r", _re)
        _health_runner = _aiohttp_web.AppRunner(_health_app)
        await _health_runner.setup()
        _health_site = _aiohttp_web.TCPSite(_health_runner, "127.0.0.1", 9102)
        await _health_site.start()
        app.bot_data["health_runner"] = _health_runner
        import logging as _logging_h
        _logging_h.info("health_endpoint | started on 127.0.0.1:9102/healthz")
    except Exception as _e:
        import logging as _logging_h
        _logging_h.exception("health_endpoint | failed to start: %r", _e)
    app.bot_data["relay_status"] = {
        "configured": False,
        "running": False,
        "source_chat_id": None,
        "source_title": None,
        "source_resolved_id": None,
        "dest_chat_id": None,
        "dest_chat_title": None,
        "dest_topic_id": None,
        "dest_topic_title": None,
        "account_id": None,
        "account_username": None,
        "last_error": None,
    }
    app.bot_data["relay_task"] = None

    # Load user timezones into memory
    user_tz_map = await db.load_all_user_tz()
    app.bot_data["user_tz"] = user_tz_map

    meet_path = _meet_url_store_path()
    if not meet_path.exists():
        meet_path.write_text("", encoding="utf-8")
    app.bot_data["meet_url"] = load_meet_url_from_file(default="")
    logging.info("init | db ready | poller started | user_tz loaded (%d entries)", len(user_tz_map))
    await _send_startup_status(app)
    # Алерт в TG при открытии circuit breaker
    try:
        import net_utils as _nu
        def _read_int(p):
            try:
                return int(p.read_text(encoding="utf-8").strip())
            except Exception:
                return None
        _al_chat = _read_int(STATUS_CHAT_ID_FILE)
        _al_topic = _read_int(STATUS_TOPIC_ID_FILE)
        def _breaker_alert(msg: str) -> None:
            if not _al_chat:
                return
            try:
                asyncio.create_task(app.bot.send_message(
                    chat_id=_al_chat, message_thread_id=_al_topic, text=msg))
            except Exception:
                pass
        _nu.set_alert_hook(_breaker_alert)
        logging.info("breaker alert hook | registered")
    except Exception as _e:
        logging.warning("breaker alert hook failed: %r", _e)
    # Подтверждение после /restart_tg
    try:
        _rn = BASE_DIR / "restart_notify.json"
        if _rn.exists():
            import json as _json_rn
            _info = _json_rn.loads(_rn.read_text(encoding="utf-8"))
            _rn.unlink()
            try:
                await app.bot.edit_message_text(
                    chat_id=_info["chat_id"], message_id=_info["message_id"],
                    text="✅ TG-бот перезапущен и снова в строю.")
            except Exception:
                await app.bot.send_message(
                    chat_id=_info["chat_id"],
                    message_thread_id=_info.get("thread_id"),
                    text="✅ TG-бот перезапущен и снова в строю.")
    except Exception as _e:
        logging.warning("restart_notify failed: %r", _e)


async def post_shutdown(app: Application) -> None:
    # Cleanup health server first
    _hr = app.bot_data.get("health_runner")
    if _hr is not None:
        try:
            await _hr.cleanup()
        except Exception:
            pass
    # Original post_shutdown continues below
    logging.info("shutdown | starting graceful shutdown...")
    # 1. Останавливаем poller
    app.bot_data["poller_shutting_down"] = True
    task: Optional[asyncio.Task] = app.bot_data.get("poller_task")
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    # 2. Ждём завершения активных задач (AI-запросов, генерации, etc.)
    # Собираем все таски кроме текущей и системных
    current = asyncio.current_task()
    pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
    if pending:
        logging.info("shutdown | waiting for %d pending tasks (max 10s)...", len(pending))
        try:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=10.0,
            )
            logging.info("shutdown | all tasks completed")
        except asyncio.TimeoutError:
            still = sum(1 for t in pending if not t.done())
            if still:
                logging.warning("shutdown | timeout — cancelling %d remaining tasks", still)
                for t in pending:
                    if not t.done():
                        t.cancel()
            else:
                logging.info("shutdown | фоновые задачи завершены штатно")
    # 3. Закрываем БД
    db = app.bot_data.get("db")
    if isinstance(db, Db):
        await db.aclose()
    logging.info("shutdown | complete")


def build_app(token: str) -> Application:
    app = (
        Application.builder()
        .token(token)
        .http_version("1.1")
        .connect_timeout(20.0)
        .read_timeout(60.0)
        .write_timeout(20.0)
        .pool_timeout(20.0)
        .connection_pool_size(32)
        .proxy(PROXY_URL)
        .get_updates_http_version("1.1")
        .get_updates_connect_timeout(20.0)
        .get_updates_read_timeout(60.0)
        .get_updates_write_timeout(20.0)
        .get_updates_pool_timeout(20.0)
        .get_updates_connection_pool_size(1)
        .get_updates_proxy(PROXY_URL)
        .build()
    )
    import access_gate
    access_gate.register(app)
    #НП: Регистрация подтверждения голосовых напоминаний.
    import voice_reminder_confirm
    voice_reminder_confirm.setup(app)   # группа -50: посторонних и служебное — до всех обработчиков
    import delivery_recovery_addon
    delivery_recovery_addon.setup(app)
    app.add_handler(TypeHandler(Update, _capture_chat), group=-2)
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(cb_help_page, pattern=r"^help_page:"), group=-1)
    app.add_handler(CommandHandler("app", cmd_app))
    from dump_addon import cmd_dump
    app.add_handler(CommandHandler("dump", cmd_dump))
    from dl_addon import cmd_dl, cb_dl_audio
    app.add_handler(CommandHandler("dl", cmd_dl))
    app.add_handler(CallbackQueryHandler(cb_dl_audio, pattern=r"^dla:"), group=-1)
    from dl_addon import cb_dl_pick
    app.add_handler(CallbackQueryHandler(cb_dl_pick, pattern=r"^dlp:"), group=-1)
    from dl_addon import cmd_dlq, cb_dlq
    app.add_handler(CommandHandler("dlq", cmd_dlq))
    app.add_handler(CallbackQueryHandler(cb_dlq, pattern=r"^dlq:"), group=-1)
    app.add_handler(CommandHandler("dash", cmd_dash))
    app.add_handler(CommandHandler("ping_bot", cmd_ping))
    app.add_handler(CommandHandler("ping_meet", cmd_ping_meet))
    import meet_addon
    meet_addon.register(app)
    app.add_handler(CommandHandler("rem", cmd_rem))
    app.add_handler(CommandHandler("rem_every", cmd_add_every))
    app.add_handler(CommandHandler("rem_weekdays", cmd_add_weekdays))
    app.add_handler(CommandHandler("rem_cron", cmd_add_cron))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("remember", cmd_list))
    app.add_handler(CommandHandler("remember_all", cmd_list_all))
    app.add_handler(CommandHandler("next", cmd_next))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("del_all", cmd_del_all))
    app.add_handler(CommandHandler("list_all", cmd_list_all))
    app.add_handler(CommandHandler("next_all", cmd_next_all))
    app.add_handler(CommandHandler("del_topic", cmd_del_topic))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("tz", cmd_tz))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("clone", cmd_clone))
    app.add_handler(CommandHandler("info", cmd_info))
    app.add_handler(CommandHandler("edit", cmd_edit_time))
    app.add_handler(CommandHandler("game", cmd_game))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_edit_text_message))

    import bug_addon
    bug_addon.register(app)
    import testdata_addon
    testdata_addon.register(app)
    import bva_equiv_addon
    bva_equiv_addon.register(app)
    import pairwise_addon
    pairwise_addon.register(app)
    import qa_checklist_addon
    qa_checklist_addon.register(app)
    import onec_addon
    onec_addon.register(app)
    import smoke_addon
    smoke_addon.register(app)
    import idea_addon
    idea_addon.register(app)
    import rewrite_addon
    rewrite_addon.register(app)
    import macros_addon
    macros_addon.register(app)
    import archive_addon
    archive_addon.register(app)
    import shell_addon
    shell_addon.register(app)
    import doctor_addon
    doctor_addon.register(app)
    import agenda_addon
    agenda_addon.register(app)
    import voice_suggest
    voice_suggest.register(app)
    import task_addon
    task_addon.register(app)
    import route_addon
    route_addon.register(app)
    register_order(app)
    import check_addon
    check_addon.register(app)
    import silent_threads
    silent_threads.register(app)
    import what_addon
    what_addon.register(app)
    import stats_addon
    stats_addon.register(app)
    import qa_addon
    qa_addon.register(app)
    import testdata_addon
    testdata_addon.register(app)
    import tts_addon
    tts_addon.setup(app)
    import tts_url_addon
    tts_url_addon.setup(app)
    import extras_addon
    extras_addon.setup(app)
    import health_digest_addon
    health_digest_addon.setup(app)
    import quickmenu_addon
    quickmenu_addon.setup(app)
    import gift_addon
    gift_addon.setup(app)
    import code_addon
    code_addon.setup(app)
    import photo_edit_addon
    photo_edit_addon.setup(app)
    import photo_addon
    photo_addon.setup(app)
    import forward_addon
    forward_addon.setup(app)
    import admin_addon
    admin_addon.register(app)
    import voice_delete_addon
    voice_delete_addon.register(app)
    import voice_smart_edit_addon
    voice_smart_edit_addon.register(app)
    import places_addon
    places_addon.setup(app)
    import geo_monitor_addon
    geo_monitor_addon.setup(app)
    import checklist_addon
    checklist_addon.setup(app)
    try:
        import vault_addon
        vault_addon.setup(app)
    except Exception as _ve:
        logging.warning("vault_addon setup failed: %r", _ve)
    import catchall_addon
    catchall_addon.setup(app, group=1)
    import semantic_addon
    semantic_addon.register(app)
    import id_addon
    id_addon.register(app)
    import genpass_addon
    genpass_addon.register(app)
    import subs_addon
    subs_addon.register(app)
    import shared_addon
    shared_addon.register(app)
    import watch_addon
    watch_addon.register(app)
    import recall_addon
    recall_addon.register(app)
    import watchdog_addon
    watchdog_addon.register(app)
    app.add_error_handler(on_error)
    return app


# ─────────────────────────────────────────────
#  Token / URL management
# ─────────────────────────────────────────────


def _token_store_path() -> Path:
    return BASE_DIR / "bot_token.txt"


def _meet_url_store_path() -> Path:
    return BASE_DIR / "meet_url.txt"


def _normalize_meet_url(raw: str) -> str:
    return raw.strip()


def load_meet_url_from_file(*, default: str = "") -> str:
    path = _meet_url_store_path()
    if not path.exists():
        return _normalize_meet_url(default)
    return _normalize_meet_url(path.read_text(encoding="utf-8"))


def _token_validation_error(token: str) -> Optional[str]:
    t = token.strip()
    if not t:
        return "пустая строка"
    if ":" not in t:
        return "нет символа ':'"
    left, right = t.split(":", 1)
    if not left.isdigit():
        return "до ':' должна быть числовая часть (ID бота)"
    if not right:
        return "после ':' пусто"
    if len(right) < 20:
        return "секретная часть слишком короткая (возможно, вставилось не полностью)"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", right):
        return "секретная часть содержит недопустимые символы"
    return None


def _extract_telegram_token(raw: str) -> str:
    s = raw.strip()
    m = re.search(r"bot(\d+:[A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    m = re.search(r"(\d+:[A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    if "=" in s:
        left, right = s.split("=", 1)
        if left.strip().upper() in {"BOT_TOKEN", "TOKEN"}:
            s = right.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {"'", '"'}:
        s = s[1:-1].strip()
    return s


def load_or_prompt_bot_token() -> str:
    env_raw = os.environ.get("BOT_TOKEN", "")
    env_token = _extract_telegram_token(env_raw)
    if env_token:
        err = _token_validation_error(env_token)
        if err is None:
            return env_token
        raise RuntimeError(f"BOT_TOKEN из окружения некорректен: {err}")
    token_path = _token_store_path()
    if token_path.exists():
        raw = token_path.read_text(encoding="utf-8").strip()
        stored = _extract_telegram_token(raw)
        if stored:
            err = _token_validation_error(stored)
            if err is None:
                return stored
            raise RuntimeError(f"BOT_TOKEN в файле {token_path} некорректен: {err}")
    if not getattr(sys.stdin, "isatty", lambda: False)():
        raise RuntimeError(
            "BOT_TOKEN не задан. Запустите Bot.py из терминала для ввода токена "
            "или задайте переменную окружения BOT_TOKEN."
        )
    raw_in = input("Введите BOT_TOKEN (можно вставить целиком, даже BOT_TOKEN=... или ссылку): ").strip()
    token = _extract_telegram_token(raw_in)
    err = _token_validation_error(token)
    if err is not None:
        raise ValueError(f"Введённый токен некорректен: {err}")
    try:
        token_path.write_text(token + "\n", encoding="utf-8")
    except OSError as e:
        raise RuntimeError(f"Не удалось сохранить токен в файл: {token_path}") from e
    try:
        token_path.chmod(0o600)
    except Exception:
        pass
    return token


def _meet_url_validation_error(url: str) -> Optional[str]:
    u = url.strip()
    if not u:
        return "пустая строка"
    if not re.match(r"^https?://", u, flags=re.IGNORECASE):
        return "ожидается ссылка, начинающаяся с http:// или https://"
    return None


def load_or_prompt_meet_url() -> str:
    path = _meet_url_store_path()
    if path.exists():
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return ""  # пустой файл = ссылка не задана (после /meet_del), не падаем
        err = _meet_url_validation_error(raw)
        if err is None:
            return raw
        logging.warning("MEET_URL в файле %s некорректен (%s) — игнорирую", path, err)
        return ""
    if not getattr(sys.stdin, "isatty", lambda: False)():
        return ""  # нет файла и не интерактивный запуск — просто пусто, не падаем
    raw_in = input("Введите MEET_URL (ссылка на созвон): ").strip()
    err = _meet_url_validation_error(raw_in)
    if err is not None:
        raise ValueError(f"Введённый MEET_URL некорректен: {err}")
    try:
        path.write_text(raw_in + "\n", encoding="utf-8")
    except OSError as e:
        raise RuntimeError(f"Не удалось сохранить MEET_URL в файл: {path}") from e
    try:
        path.chmod(0o600)
    except Exception:
        pass
    return raw_in





async def cmd_edit_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/edit ID дата время — изменить дату/время напоминания."""
    user = update.effective_user
    if user is None:
        return
    args = context.args or []
    if len(args) < 2 or not args[0].isdigit():
        await send_to_context(update, context,
            "Формат:\n"
            "/edit 42 2026-04-01 09:00\n"
            "/edit 42 завтра 14:00\n"
            "/edit 42 через 2 часа"
        )
        return
    rid = resolve_rid(context, args[0])
    time_tokens = args[1:]
    user_tz = _user_tz(context.application.bot_data, int(user.id))
    db = context.application.bot_data["db"]

    reminder = await db.get_by_id(rid)
    if reminder is None or reminder.user_id != user.id:
        await send_to_context(update, context, "Напоминание не найдено или не твоё.")
        return

    try:
        dt_local, _ = parse_natural_when_and_text(
            time_tokens, default_text=reminder.text, require_text=False, user_tz=user_tz,
        )
        new_ts = int(dt_local.astimezone(UTC).timestamp())
    except (ValueError, KeyError):
        await send_to_context(update, context, "Не удалось распознать дату/время.\nПримеры: 2026-04-01 09:00, завтра 14:00, через 2 часа")
        return

    import time as _time
    if new_ts <= int(_time.time()):
        await send_to_context(update, context, "Указанное время уже прошло.")
        return

    await db._update(
        "UPDATE reminders SET next_run_utc_ts=? WHERE id=? AND user_id=?;",
        (new_ts, rid, user.id),
    )
    await send_to_context(update, context,
        f"✅ Напоминание #{rid} перенесено.\n"
        f"Новое время: {dt_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})"
    )



async def cmd_game(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отправить ссылку на мини-игру."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🎮 NP Runner", url="http://45.15.252.19:8080/")
    ]])
    await send_to_context(update, context, "🎮 Жми кнопку и играй!", reply_markup=kb)


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отправить БД и JSON-файлы как документы в чат."""
    from pathlib import Path
    import tempfile, shutil, os

    user = update.effective_user
    if user is None:
        return

    await update.message.reply_text("📦 Собираю бэкап...")

    files_to_send = [
        Path("/root/telegram_bot/Data/reminders.db"),
        Path("/root/telegram_bot/Data/notes.json"),
        Path("/root/telegram_bot/Data/todos.json"),
        Path("/root/telegram_bot/Data/birthdays.json"),
        Path("/root/telegram_bot/Data/upd_values.json"),
        Path("/root/telegram_bot/Data/digest_config.json"),
        Path("/root/telegram_bot/Data/bday_guests.txt"),
        Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt"),
    ]

    sent = 0
    for fp in files_to_send:
        if fp.exists():
            try:
                await update.message.reply_document(
                    document=open(fp, "rb"),
                    filename=fp.name,
                    caption=f"📎 {fp.name} ({fp.stat().st_size // 1024}KB)",
                )
                sent += 1
            except Exception as e:
                await update.message.reply_text(f"⚠️ Ошибка отправки {fp.name}: {e}")

    await update.message.reply_text(f"✅ Бэкап отправлен: {sent} файлов.")


