"""
digest_addon.py — утренний дайджест напоминаний.

Каждый день в 08:00 (по часовому поясу пользователя) присылает
список напоминаний на сегодня.

Команды:
  /digest        — получить дайджест прямо сейчас
  /digest_on     — включить автоматический дайджест
  /digest_off    — выключить автоматический дайджест
  /digest_time   — посмотреть время дайджеста
  /digest_time HH:MM — изменить время дайджеста
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from telegram.ext import Application, CommandHandler, ContextTypes
from telegram import Update

from config import DB_PATH, UTC, DEFAULT_TZ_KEY, is_allowed

log = logging.getLogger("digest_addon")

_ALLOWED_PATH    = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
_DIGEST_CFG_PATH = Path("/root/telegram_bot/Data/digest_config.json")
_DEFAULT_TIME    = "08:00"


# ── Конфиг ────────────────────────────────────────────────────────────────────

def _load_config() -> dict:
    import json
    try:
        return json.loads(_DIGEST_CFG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_config(data: dict) -> None:
    import json
    _DIGEST_CFG_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _get_user_config(user_id: int) -> dict:
    cfg = _load_config()
    return cfg.get(str(user_id), {"enabled": True, "time": _DEFAULT_TIME})


def _set_user_config(user_id: int, data: dict) -> None:
    # НП: Не перезаписываем настройки, пока MiniApp меняет их в другом процессе.
    import fcntl
    import os
    import tempfile
    import json
    lock_path = _DIGEST_CFG_PATH.with_name(_DIGEST_CFG_PATH.name + ".lock")
    _DIGEST_CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        cfg = _load_config()
        current = cfg.get(str(user_id))
        current = dict(current) if isinstance(current, dict) else {}
        current.update(data)
        cfg[str(user_id)] = current
        fd, temporary = tempfile.mkstemp(prefix=".digest-", suffix=".tmp",
                                        dir=str(_DIGEST_CFG_PATH.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(cfg, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, _DIGEST_CFG_PATH)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


# ── Доступ ────────────────────────────────────────────────────────────────────

def _allowed(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = context.bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            allowed = int(_ALLOWED_PATH.read_text(encoding="utf-8").strip())
            context.bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return True
    return int(user_id) == int(allowed)


# ── Получение напоминаний на сегодня ─────────────────────────────────────────

def _get_todays_reminders(user_id: int, tz: ZoneInfo) -> list[dict]:
    """Возвращает напоминания на сегодня из единой БД."""
    now_local   = datetime.now(tz=tz)
    day_start   = now_local.replace(hour=0,  minute=0,  second=0,  microsecond=0)
    day_end     = now_local.replace(hour=23, minute=59, second=59, microsecond=0)
    start_ts    = int(day_start.astimezone(UTC).timestamp())
    end_ts      = int(day_end.astimezone(UTC).timestamp())

    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, text, kind, next_run_utc_ts, source FROM reminders "
            "WHERE user_id = ? AND enabled = 1 "
            "AND next_run_utc_ts BETWEEN ? AND ? "
            "ORDER BY next_run_utc_ts ASC",
            (user_id, start_ts, end_ts),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        log.exception("get_todays_reminders error: %r", e)
        return []


def _get_upcoming_birthdays(tz: ZoneInfo, user_id) -> list[str]:
    """Дни рождения на ближайшие 7 дней."""
    import json
    from pathlib import Path
    try:
        data = json.loads(Path("/root/telegram_bot/Data/birthdays.json").read_text(encoding="utf-8"))
    except Exception:
        return []

    now_local = datetime.now(tz=tz).date()
    result    = []

    for b in data:
        if b.get("user_id") != int(user_id):   # только свои ДР (раньше — все в файле)
            continue
        day   = b["day"]
        month = b["month"]
        name  = b["name"]
        year  = b.get("birth_year")

        for delta in range(8):
            check = now_local + timedelta(days=delta)
            if check.day == day and check.month == month:
                if delta == 0:
                    when = "сегодня 🎉"
                elif delta == 1:
                    when = "завтра"
                else:
                    when = f"через {delta} дней"

                age_str = ""
                if year:
                    age = check.year - year
                    age_str = f" — {age} лет"

                gifts = [str(x).strip() for x in (b.get("gifts") or []) if str(x).strip()] \
                    if isinstance(b.get("gifts"), list) else []
                gift_str = ("\n   🎁 " + "; ".join(gifts[:3]) + (" …" if len(gifts) > 3 else "")) if gifts else ""
                result.append((delta, f"🎂 {name}{age_str} ({when})" + gift_str))
                break

    result.sort(key=lambda t: t[0])
    return [s for _, s in result]


def _get_digest_todos(user_id) -> list[str]:
    """Активные задачи для дайджеста."""
    import json
    from pathlib import Path
    try:
        data = json.loads(Path("/root/telegram_bot/Data/todos.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    priority_order = {"high": 0, "normal": 1, "low": 2}
    priority_icons = {"high": "🔴", "normal": "🟡", "low": "🟢"}
    lines = []
    def _emit_todo_list(list_name, tasks):
        if not isinstance(tasks, list):
            return
        active = sorted(
            [t for t in tasks if isinstance(t, dict) and not t.get("done")],
            key=lambda t: priority_order.get(t.get("priority", "normal"), 1)
        )
        if active:
            lines.append(f"📋 {list_name}:")
            for t in active[:5]:
                icon = priority_icons.get(t.get("priority", "normal"), "🟡")
                _txt = t.get("text", "")
                text = _txt[:50] + "…" if len(_txt) > 50 else _txt
                lines.append(f"  {icon} {text}")
    # только задачи этого пользователя (раньше — всех пользователей файла)
    mine = data.get(str(user_id))
    if isinstance(mine, dict):
        for list_name, tasks in mine.items():
            _emit_todo_list(list_name, tasks)
    if str(user_id) == "507121583":  # старый плоский формат — это задачи владельца
        for key, value in data.items():
            if isinstance(value, list):
                _emit_todo_list(key, value)
    return lines


def _format_digest(rows: list[dict], tz: ZoneInfo, now_local: datetime, birthday_lines: list[str] = None, todo_lines: list[str] = None) -> str:
    date_str  = now_local.strftime("%d.%m.%Y")
    weekdays  = ["понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье"]
    weekday   = weekdays[now_local.weekday()]
    h = now_local.hour
    if 5 <= h <= 11:
        greeting = "🌅 Доброе утро"
    elif 12 <= h <= 17:
        greeting = "☀️ Добрый день"
    elif 18 <= h <= 22:
        greeting = "🌆 Добрый вечер"
    else:
        greeting = "🌙 Доброй ночи"

    lines = [
        f"{greeting}! Дайджест на {weekday}, {date_str}",
        "",
    ]

    if not rows:
        lines.append("📭 На сегодня напоминаний нет. Свободный день!")
    else:
        lines.append(f"📋 Напоминаний на сегодня: {len(rows)}")
        lines.append("")
        for i, r in enumerate(rows, 1):
            dt     = datetime.fromtimestamp(r["next_run_utc_ts"], tz=UTC).astimezone(tz)
            time_s = dt.strftime("%H:%M")
            source = "📱" if r.get("source") == "vk" else "💬"
            text   = r["text"]
            if len(text) > 60:
                text = text[:57] + "…"
            if (r["text"] or "").strip() in ("", time_s):
                lines.append(f"{i}. {source} {time_s}")
            else:
                lines.append(f"{i}. {source} {time_s} — {text}")

    # ── Дни рождения (ближайшие 7 дней) ──
    if birthday_lines:
        lines.append("")
        lines.extend(birthday_lines)

    # ── Задачи ──
    if todo_lines:
        lines.append("")
        lines.extend(todo_lines)

    return "\n".join(lines)


# ── Отправка дайджеста ────────────────────────────────────────────────────────

async def _send_digest(app: Application, user_id: int, chat_id: int, user_cfg: dict = None) -> None:
    try:
        # Получаем часовой пояс пользователя
        db = app.bot_data.get("db")
        tz_key = DEFAULT_TZ_KEY
        if db is not None:
            try:
                tz_key = await db.get_user_tz(user_id)
            except Exception:
                pass
        tz        = ZoneInfo(tz_key)
        now_local = datetime.now(tz=tz)
        rows      = _get_todays_reminders(user_id, tz)
        from notification_preferences import user_preferences
        from features_addon import is_quiet_now
        birthday_lines = (_get_upcoming_birthdays(tz, user_id)
                          if user_preferences(user_id)["birthday_enabled"] else [])
        todo_lines     = _get_digest_todos(user_id)
        text      = _format_digest(rows, tz, now_local, birthday_lines, todo_lines)
        # Погода
        try:
            from info_addon import _get_weather
            weather = await asyncio.get_event_loop().run_in_executor(None, _get_weather, _load_digest_city())
            if weather:
                text += "\n\n" + weather
        except Exception as e:
            log.error("digest weather error: %r", e)
        text += _live_location_warn(user_id)
        thread_id = user_cfg.get("thread_id") if user_cfg else None
        await app.bot.send_message(
            chat_id=chat_id,
            text=text,
            message_thread_id=thread_id,
            disable_notification=is_quiet_now(user_id),
        )
        log.info("digest sent | user=%s chat=%s | items=%d", user_id, chat_id, len(rows))
    except Exception as e:
        log.exception("send_digest error: %r", e)


# ── Фоновый цикл ──────────────────────────────────────────────────────────────

async def _digest_loop(app: Application) -> None:
    log.info("digest_loop started")
    while True:
        try:
            now_utc   = datetime.now(tz=UTC)
            cfg       = _load_config()

            for user_id_str, user_cfg in cfg.items():
                if not user_cfg.get("enabled", True):
                    continue

                digest_time = user_cfg.get("time", _DEFAULT_TIME)
                chat_id     = user_cfg.get("chat_id")
                if not chat_id:
                    continue

                # Получаем TZ пользователя
                try:
                    tz_key = app.bot_data.get("user_tz", {}).get(int(user_id_str), DEFAULT_TZ_KEY)
                    tz     = ZoneInfo(tz_key)
                except Exception:
                    tz = ZoneInfo(DEFAULT_TZ_KEY)

                now_local = datetime.now(tz=tz)
                if now_local.weekday() >= 5:
                    from notification_preferences import user_preferences
                    weekend_time = user_preferences(int(user_id_str))["weekend_digest_time"]
                    if weekend_time:
                        digest_time = weekend_time
                hh, mm    = map(int, digest_time.split(":"))

                # Проверяем — сейчас время дайджеста? (с точностью до минуты)
                if now_local.hour == hh and now_local.minute == mm:
                    last_sent = user_cfg.get("last_sent_date")
                    today_str = now_local.strftime("%Y-%m-%d")
                    if last_sent != today_str:
                        await _send_digest(app, int(user_id_str), chat_id, user_cfg)
                        user_cfg["last_sent_date"] = today_str
                        _set_user_config(int(user_id_str), {"last_sent_date": today_str})

        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("digest_loop error: %r", e)

        # Проверяем каждые 30 секунд
        await asyncio.sleep(30)


# ── Команды ───────────────────────────────────────────────────────────────────

async def cmd_digest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/digest — получить дайджест прямо сейчас."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    db = context.application.bot_data.get("db")
    tz_key = DEFAULT_TZ_KEY
    if db:
        try:
            tz_key = await db.get_user_tz(user_id)
        except Exception:
            pass

    tz        = ZoneInfo(tz_key)
    now_local = datetime.now(tz=tz)
    rows      = _get_todays_reminders(user_id, tz)

    # Добавляем дни рождения на ближайшие 7 дней
    from notification_preferences import user_preferences
    birthday_lines = (_get_upcoming_birthdays(tz, user_id)
                      if user_preferences(user_id)["birthday_enabled"] else [])
    todo_lines     = _get_digest_todos(user_id)
    text           = _format_digest(rows, tz, now_local, birthday_lines, todo_lines)
    # Погода
    try:
        from info_addon import _get_weather
        weather = await asyncio.get_event_loop().run_in_executor(None, _get_weather, _load_digest_city())
        if weather:
            text += "\n\n" + weather
    except Exception as e:
        log.error("cmd_digest weather error: %r", e)
    text += _live_location_warn(user_id)
    await update.message.reply_text(text)

    # Сохраняем chat_id для автоматической отправки
    cfg = _get_user_config(user_id)
    cfg["chat_id"] = update.effective_chat.id
    _set_user_config(user_id, cfg)


async def cmd_digest_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/digest_on — включить автодайджест."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    cfg = _get_user_config(user_id)
    cfg["enabled"] = True
    cfg["chat_id"] = update.effective_chat.id
    _set_user_config(user_id, cfg)
    t = cfg.get("time", _DEFAULT_TIME)
    await update.message.reply_text(f"✅ Утренний дайджест включён — буду присылать каждый день в {t}.")


async def cmd_digest_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/digest_off — выключить автодайджест."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    cfg = _get_user_config(user_id)
    cfg["enabled"] = False
    _set_user_config(user_id, cfg)
    await update.message.reply_text("🔕 Утренний дайджест выключен.")


async def cmd_digest_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/digest_time [HH:MM] — посмотреть или изменить время дайджеста."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args = context.args or []
    cfg  = _get_user_config(user_id)

    if not args:
        t       = cfg.get("time", _DEFAULT_TIME)
        enabled = "включён" if cfg.get("enabled", True) else "выключен"
        await update.message.reply_text(
            f"⏰ Дайджест {enabled}, присылается в {t}.\n"
            f"Изменить: /digest_time 07:30"
        )
        return

    import re
    if not re.match(r"^\d{1,2}:\d{2}$", args[0]):
        await update.message.reply_text("Неверный формат. Пример: /digest_time 07:30")
        return

    cfg["time"]    = args[0]
    cfg["chat_id"] = update.effective_chat.id
    _set_user_config(user_id, cfg)
    await update.message.reply_text(f"✅ Время дайджеста изменено на {args[0]}.")


# ── Регистрация ───────────────────────────────────────────────────────────────


async def cmd_digest_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/digest_status — проверить статус дайджеста."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    cfg = _get_user_config(user_id)
    if not cfg:
        await update.message.reply_text("Дайджест не настроен. Напиши /digest чтобы включить.")
        return

    enabled   = cfg.get("enabled", False)
    time_str  = cfg.get("time", "09:30")
    thread_id = cfg.get("thread_id")
    last_sent = cfg.get("last_sent_date", "никогда")
    status    = "✅ Включён" if enabled else "❌ Выключен"

    await update.message.reply_text(
        f"📋 Статус дайджеста:\n"
        f"{status}\n"
        f"⏰ Время: {time_str}\n"
        f"📅 Последняя отправка: {last_sent}\n"
        f"📍 Тема: {thread_id or 'не задана'}"
    )


_DIGEST_CITY_PATH = Path("/root/telegram_bot/Data/digest_city.txt")

def _load_digest_city() -> str:
    """Читает желаемый город для прогноза погоды. Fallback: Москва."""
    try:
        v = _DIGEST_CITY_PATH.read_text(encoding="utf-8").strip()
        return v or "Москва"
    except FileNotFoundError:
        return "Москва"
    except Exception:
        return "Москва"

def _save_digest_city(city: str) -> None:
    _DIGEST_CITY_PATH.write_text(city.strip(), encoding="utf-8")


async def cmd_digest_city(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    if not args:
        cur = _load_digest_city()
        await update.message.reply_text(
            f"🌤 Город для дайджеста: <b>{cur}</b>\n"
            f"Чтобы изменить: /digest_city Город",
            parse_mode="HTML",
        )
        return
    city = " ".join(args).strip()
    if len(city) > 100:
        await update.message.reply_text("❌ Слишком длинное название.")
        return
    _save_digest_city(city)
    await update.message.reply_text(f"✅ Город дайджеста: <b>{city}</b>", parse_mode="HTML")


def _live_location_warn(user_id: int) -> str:
    """Если у юзера есть активные гео-напоминания но Live Location устарела — вернёт строку-предупреждение."""
    try:
        import sqlite3 as _sq, time as _t
        conn = _sq.connect("/root/telegram_bot/Data/reminders.db")
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE user_id=? AND kind='geo' AND enabled=1",
                (user_id,)
            ).fetchone()[0]
            if cnt == 0:
                return ""
            loc = conn.execute(
                "SELECT updated_at, live_location_until FROM user_locations WHERE user_id=?",
                (user_id,)
            ).fetchone()
        finally:
            conn.close()
        now_ts = int(_t.time())
        stale = (loc is None
                 or not loc[1]
                 or loc[1] <= now_ts
                 or now_ts - (loc[0] or 0) > 600)
        if stale:
            return (
                f"\n\n⚠️ Активн" + ("о" if cnt == 1 else "ых")
                + f" гео-напоминани" + ("е" if cnt == 1 else "й") + f": {cnt}, но Live Location не транслируется. "
                "Они не сработают пока не поделишься геопозицией."
            )
    except Exception:
        pass
    return ""

def setup(app: Application) -> None:
    app.add_handler(CommandHandler("digest",       cmd_digest))
    app.add_handler(CommandHandler("digest_city",  cmd_digest_city))
    app.add_handler(CommandHandler("digest_on",    cmd_digest_on))
    app.add_handler(CommandHandler("digest_off",   cmd_digest_off))
    app.add_handler(CommandHandler("digest_time",   cmd_digest_time))
    app.add_handler(CommandHandler("digest_status", cmd_digest_status))

    # Запускаем фоновый цикл
    app.bot_data["digest_task"] = asyncio.create_task(_digest_loop(app))
    log.info("digest_addon | registered: /digest /digest_on /digest_off /digest_time /digest_status")
