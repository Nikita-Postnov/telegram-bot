"""
system_addon.py — системные команды для TG-бота.

Команды:
  /server  — CPU, RAM, диск, uptime сервера
  /log     — последние 30 строк из run.log
  /log N   — последние N строк
"""
from __future__ import annotations

import logging
import asyncio
from config import is_allowed
import re
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import psutil
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

log = logging.getLogger("system_addon")

_LOG_PATH     = Path("/root/telegram_bot/run.log")


def _fmt_bytes(b: int) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} ТБ"


def _fmt_uptime(seconds: float) -> str:
    td = timedelta(seconds=int(seconds))
    d  = td.days
    h, rem = divmod(td.seconds, 3600)
    m  = rem // 60
    if d > 0:
        return f"{d}д {h}ч {m}мин"
    if h > 0:
        return f"{h}ч {m}мин"
    return f"{m}мин"


# ── /server ───────────────────────────────────────────────────────────────────

async def cmd_server(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/server — статус сервера."""
    if not is_allowed(update.effective_user.id, context.bot_data):
        return

    try:
        # CPU
        cpu_percent = psutil.cpu_percent(interval=1)
        cpu_count   = psutil.cpu_count()
        cpu_freq    = psutil.cpu_freq()
        freq_str    = f"{cpu_freq.current:.0f} МГц" if cpu_freq else "—"

        # RAM
        ram = psutil.virtual_memory()
        ram_used  = _fmt_bytes(ram.used)
        ram_total = _fmt_bytes(ram.total)
        ram_pct   = ram.percent

        # Swap
        swap = psutil.swap_memory()
        swap_str = f"{_fmt_bytes(swap.used)} / {_fmt_bytes(swap.total)} ({swap.percent}%)"

        # Диск
        disk = psutil.disk_usage("/")
        disk_used  = _fmt_bytes(disk.used)
        disk_total = _fmt_bytes(disk.total)
        disk_pct   = disk.percent

        # Uptime сервера
        boot_ts    = psutil.boot_time()
        uptime_sec = datetime.now().timestamp() - boot_ts
        uptime_str = _fmt_uptime(uptime_sec)

        # Сеть
        net = psutil.net_io_counters()
        net_sent = _fmt_bytes(net.bytes_sent)
        net_recv = _fmt_bytes(net.bytes_recv)

        # Процессы
        proc_count = len(psutil.pids())

        # Бот uptime (из bot_data)
        from config import BOT_START_TIME, UTC
        bot_uptime = datetime.now(tz=UTC) - BOT_START_TIME
        bot_uptime_str = _fmt_uptime(bot_uptime.total_seconds())

        lines = [
            "🖥 Статус сервера",
            "─────────────────────",
            f"⚙️  CPU:    {cpu_percent}% | {cpu_count} ядер | {freq_str}",
            f"🧠 RAM:    {ram_used} / {ram_total} ({ram_pct}%)",
            f"💾 Swap:   {swap_str}",
            f"💿 Диск:   {disk_used} / {disk_total} ({disk_pct}%)",
            f"🌐 Сеть:   ↑{net_sent} ↓{net_recv}",
            f"📦 Процессов: {proc_count}",
            "─────────────────────",
            f"⏱ Сервер работает: {uptime_str}",
            f"🤖 Бот работает:   {bot_uptime_str}",
        ]

        # Предупреждения
        warnings = []
        if cpu_percent > 80:
            warnings.append(f"⚠️ CPU высокий: {cpu_percent}%")
        if ram_pct > 85:
            warnings.append(f"⚠️ RAM высокая: {ram_pct}%")
        if disk_pct > 85:
            warnings.append(f"⚠️ Диск заполнен: {disk_pct}%")
        if warnings:
            lines += [""] + warnings

        await update.message.reply_text("\n".join(lines))

    except Exception as e:
        log.exception("cmd_server error: %r", e)
        await update.message.reply_text(f"Ошибка: {e}")


# ── /log ──────────────────────────────────────────────────────────────────────

async def cmd_log(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/log [N] — последние N строк лога (по умолчанию 30)."""
    if not is_allowed(update.effective_user.id, context.bot_data):
        return

    # Парсим аргумент
    try:
        n = int((context.args or ["30"])[0])
        n = max(1, min(n, 100))  # от 1 до 100
    except (ValueError, IndexError):
        n = 30

    try:
        if not _LOG_PATH.exists():
            await update.message.reply_text("Файл лога не найден.")
            return

        # Читаем последние N строк
        lines = _LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        last  = lines[-n:] if len(lines) >= n else lines

        if not last:
            await update.message.reply_text("Лог пустой.")
            return

        text = "\n".join(last)

        # Telegram лимит 4096 символов
        if len(text) > 3800:
            text = "…(обрезано)\n" + text[-3800:]

        await update.message.reply_text(f"📋 Последние {len(last)} строк лога:\n\n{text}")

    except Exception as e:
        log.exception("cmd_log error: %r", e)
        await update.message.reply_text(f"Ошибка: {e}")



def _uptime_proxy_snapshot() -> list:
    import sys, time as _t
    try:
        sys.path.insert(0, "/root/vps-infra/scripts")
        import proxy_failover as _pf
        active, backup = _pf.parse_lines(open("/etc/proxychains4.conf").read())
    except Exception:
        return []
    rows = []
    for role, line in (("осн", active), ("рез", backup)):
        if not line:
            continue
        t0 = _t.perf_counter()
        try:
            ok = _pf.alive(line)
        except Exception:
            ok = False
        ms = round((_t.perf_counter() - t0) * 1000)
        rows.append((role, line.split()[1], ok, ms))
    return rows


def _compact_hs(hs: str) -> str:
    """'2 hours, 54 minutes, 8 seconds ago' -> '2h 54m'. 2 старших ненулевых компонента."""
    if not hs or hs == "—":
        return hs
    parts = []
    for word, short in (("day", "d"), ("hour", "h"), ("minute", "m"), ("second", "s")):
        _m = re.search(r"(\d+)\s*" + word, hs)
        if _m and int(_m.group(1)) > 0:
            parts.append(f"{_m.group(1)}{short}")
    return " ".join(parts[:2]) if parts else "только что"


_HS_FRESH_SEC = 180  # handshake свежее → пир онлайн (keepalive 25с + запас)


def _wg_active(latest_hs_out: str, now: int) -> dict:
    """Парс 'wg show wg0 latest-handshakes' (pubkey\\tunix_ts). → {peers, active, freshest_age}."""
    peers = active = 0
    freshest = None
    for line in latest_hs_out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            ts = int(parts[-1])
        except ValueError:
            continue
        peers += 1
        if ts == 0:
            continue
        age = now - ts
        if freshest is None or age < freshest:
            freshest = age
        if age <= _HS_FRESH_SEC:
            active += 1
    return {"peers": peers, "active": active, "freshest_age": freshest}


def _fmt_age(sec) -> str:
    if sec is None:
        return "—"
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h"
    return f"{sec // 86400}d"


def _wg_line(snap: dict) -> str:
    p, a = snap["peers"], snap["active"]
    if p == 0:
        return "WG: нет пиров"
    act = "активен" if a == 1 else "активны" if a in (2, 3, 4) else "активно"
    return f"пиров {p} ({a} {act}), hs {_fmt_age(snap['freshest_age'])}"


def _uptime_wg_snapshot():
    import subprocess as _sp
    import time as _t
    env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}
    try:
        show = _sp.run(["wg", "show"], capture_output=True, text=True,
                       env=env, timeout=5).stdout or ""
        if "interface:" not in show:
            return None
        hs = _sp.run(["wg", "show", "wg0", "latest-handshakes"],
                     capture_output=True, text=True, env=env, timeout=5).stdout or ""
    except Exception:
        return None
    return _wg_active(hs, int(_t.time()))


async def cmd_uptime(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/uptime — статус всех сервисов."""
    if not is_allowed(update.effective_user.id, context.bot_data):
        return

    import subprocess
    from config import BOT_START_TIME, UTC

    def svc_status(name: str) -> str:
        try:
            r = subprocess.run(
                ["systemctl", "is-active", name],
                capture_output=True, text=True, timeout=5
            )
            return "✅" if r.stdout.strip() == "active" else "❌"
        except Exception:
            return "❓"

    def bot_uptime() -> str:
        delta = datetime.now(tz=UTC) - BOT_START_TIME
        d = delta.days
        h, rem = divmod(delta.seconds, 3600)
        m = rem // 60
        if d > 0:
            return f"{d}д {h}ч {m}мин"
        if h > 0:
            return f"{h}ч {m}мин"
        return f"{m}мин"

    # Статус сервисов
    tg  = svc_status("united_bot.service")
    vk  = svc_status("vk_bot.service")
    wdg = svc_status("cross_monitor.service")

    # Healthcheck TG-бота
    hc_str = "❓"
    try:
        import time as _t
        hc_ts = int((_LOG_PATH.parent / "healthcheck.txt").read_text(encoding="utf-8").strip())
        age   = int(_t.time()) - int(hc_ts)
        hc_str = f"✅ {age}с назад" if age < 120 else f"⚠️ {age}с назад"
    except Exception:
        pass

    # Relay и userbot — смотрим bot_data
    relay_status = context.application.bot_data.get("relay_status", {})
    relay_ok     = "✅" if relay_status.get("running") else "⚠️"
    relay_src    = relay_status.get("source_title") or str(relay_status.get("source_chat_id", "—"))

    lines = [
        "🖥 Статус сервисов",
        "─────────────────────",
        f"{tg}  TG-бот (united_bot)",
        f"{vk}  VK-бот (vk_bot)",
        f"{wdg}  Cross-monitor",
        *([f"{relay_ok}  Relay → {relay_src}"] if relay_status.get("configured") else []),
        "─────────────────────",
        f"⏱ Бот работает: {bot_uptime()}",
    ]

    # Healthcheck из файла
    try:
        import time as _t
        hc_path = _LOG_PATH.parent / "healthcheck.txt"
        hc_ts   = int(hc_path.read_text(encoding="utf-8").strip())
        age     = int(_t.time()) - hc_ts
        hc_icon = "✅" if age < 120 else "⚠️"
        lines.append(f"{hc_icon} Healthcheck: {age}с назад")
    except Exception:
        pass

    lines.append("─" * 21)
    for _svc, _label in (("dashboard.service", "Dashboard"),
                         ("tailscaled.service", "Tailscale"),
                         ("wg-quick@wg0.service", "WireGuard")):
        lines.append(f"{svc_status(_svc)}  {_label}")
    try:
        _prox = await asyncio.to_thread(_uptime_proxy_snapshot)
    except Exception:
        _prox = []
    if _prox:
        lines.append("🛰 Прокси (failover):")
        for _role, _ip, _ok, _ms in _prox:
            lines.append(f"   {chr(0x2705) if _ok else chr(0x1f534)} {_role} {_ip} · {_ms}ms")
    try:
        _wg = await asyncio.to_thread(_uptime_wg_snapshot)
    except Exception:
        _wg = None
    if _wg:
        lines.append(f"🔐 {_wg_line(_wg)}")
    else:
        lines.append("🔐 WG: 🔴 не поднят")
    await update.message.reply_text("\n".join(lines))


async def cmd_timer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/timer N — таймер на N минут (или Xч Yмин)."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Использование:\n"
            "/timer 25 — таймер на 25 минут\n"
            "/timer 1ч — таймер на 1 час\n"
            "/timer 1ч30 — 1 час 30 минут\n"
            "/timer 90 — 90 минут"
        )
        return

    # Парсим время — поддерживаем разные форматы
    text = " ".join(args).strip().lower()
    text = text.replace("минут", "м").replace("минуты", "м").replace("мин", "м")
    text = text.replace("часов", "ч").replace("часа", "ч").replace("час", "ч")
    text = text.replace("секунд", "с").replace("секунды", "с").replace("сек", "с")
    text = text.replace("hours", "h").replace("hour", "h")
    text = text.replace("minutes", "m").replace("minute", "m").replace("min", "m")
    text = text.replace("seconds", "s").replace("second", "s").replace("sec", "s")
    text = text.replace(" ", "")

    total_seconds = 0

    # Ищем часы
    m_h = re.search(r"(\d+)[чh]", text)
    if m_h:
        total_seconds += int(m_h.group(1)) * 3600

    # Ищем минуты
    m_m = re.search(r"(\d+)[мm]", text)
    if m_m:
        total_seconds += int(m_m.group(1)) * 60

    # Ищем секунды
    m_s = re.search(r"(\d+)[сs]", text)
    if m_s:
        total_seconds += int(m_s.group(1))

    # Если только число — считаем минутами
    if total_seconds == 0 and re.match(r"^\d+$", text):
        total_seconds = int(text) * 60

    if total_seconds <= 0:
        await update.message.reply_text(
            "Не удалось распознать время.\n\n"
            "Примеры:\n"
            "/timer 25 — 25 минут\n"
            "/timer 1ч — 1 час\n"
            "/timer 1ч30м — 1 час 30 минут\n"
            "/timer 90с — 90 секунд\n"
            "/timer 2ч15м30с — 2ч 15м 30с"
        )
        return

    if total_seconds > 86400:
        await update.message.reply_text("Максимум 24 часа.")
        return

    # Формируем читаемый лейбл
    h2 = total_seconds // 3600
    m2 = (total_seconds % 3600) // 60
    s2 = total_seconds % 60
    parts = []
    if h2: parts.append(f"{h2}ч")
    if m2: parts.append(f"{m2}мин")
    if s2: parts.append(f"{s2}с")
    label = " ".join(parts) if parts else f"{total_seconds}с"
    total_minutes = total_seconds // 60

    # Создаём разовое напоминание
    from config import now_utc_ts, wake_poller, UTC
    from zoneinfo import ZoneInfo

    db = context.application.bot_data.get("db")
    if db is None:
        await update.message.reply_text("❌ БД недоступна.")
        return

    fire_ts  = now_utc_ts() + total_seconds
    chat_id  = update.effective_chat.id
    thread_id = getattr(update.effective_message, "message_thread_id", None)

    h, m2 = divmod(total_minutes, 60)
    if h > 0 and m2 > 0:
        label = f"{h}ч {m2}мин"
    elif h > 0:
        label = f"{h}ч"
    else:
        label = f"{total_minutes}мин"

    rid = await db.add_once(
        chat_id=chat_id,
        user_id=user_id,
        thread_id=thread_id,
        text=f"⏱ Таймер {label} истёк!",
        next_run_utc_ts=fire_ts,
        created_at_utc_ts=now_utc_ts(),
    )
    await wake_poller(context.application)

    tz_key = "Europe/Moscow"
    try:
        tz_key = await db.get_user_tz(user_id)
    except Exception:
        pass
    tz     = ZoneInfo(tz_key)
    fire_dt = __import__("datetime").datetime.fromtimestamp(fire_ts, tz=UTC).astimezone(tz)
    fire_str = fire_dt.strftime("%H:%M:%S")

    await update.message.reply_text(
        f"⏱ Таймер запущен на {label}\n"
        f"Сработает в {fire_str}"
    )
    log.info("timer | id=%s user=%s minutes=%s", rid, user_id, total_minutes)

def _sysnotify_backup_hm():
    """Время автобэкапа (h, m) из Data/sysnotify_config.json.
    FAIL-SAFE: при любой ошибке/отсутствии файла -> 03:00, чтобы бэкап не пропал."""
    try:
        import json as _json
        from pathlib import Path as _Path
        _d = _json.loads((_Path("/root/telegram_bot/Data/sysnotify_config.json")).read_text(encoding="utf-8"))
        _b = _d.get("backup") or {}
        _h = int(_b.get("h", 3)); _m = int(_b.get("m", 0))
        if 0 <= _h < 24 and 0 <= _m < 60:
            return _h, _m
    except Exception:
        pass
    return 3, 0


async def _auto_backup_loop(app) -> None:
    """Ежедневный автобэкап БД в 03:00."""
    import asyncio
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from pathlib import Path
    import shutil

    log.info("auto_backup | loop started")
    tz = ZoneInfo("Europe/Moscow")

    while True:
        now   = datetime.now(tz=tz)
        # Следующие 03:00
        _bh, _bm = _sysnotify_backup_hm()
        next_run = now.replace(hour=_bh, minute=_bm, second=0, microsecond=0)
        if next_run <= now:
            from datetime import timedelta
            next_run += timedelta(days=1)
        wait_sec = (next_run - now).total_seconds()
        await asyncio.sleep(wait_sec)

        try:
            db_path     = Path("/root/telegram_bot/Data/reminders.db")
            backup_dir  = Path("/root/telegram_bot/Data/backups")
            backup_dir.mkdir(exist_ok=True)

            # Оставляем только последние 7 бэкапов
            backups = sorted(backup_dir.glob("reminders_*.db"))
            for old in backups[:-6]:
                old.unlink()

            date_str    = datetime.now(tz=tz).strftime("%Y-%m-%d")
            backup_path = backup_dir / f"reminders_{date_str}.db"
            # WAL-safe консистентная копия (со всем WAL), а не плоский cp
            import sqlite3 as _sq
            _src = _sq.connect(str(db_path))
            try:
                _dst = _sq.connect(str(backup_path))
                try:
                    _src.backup(_dst)
                finally:
                    _dst.close()
            finally:
                _src.close()

            # Отправляем уведомление
            allowed_path = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
            user_id      = int(allowed_path.read_text(encoding="utf-8").strip())
            chat_id      = user_id  # личная переписка

            size_kb = backup_path.stat().st_size // 1024
            await app.bot.send_message(
                chat_id=chat_id,
                text=f"💾 Автобэкап БД выполнен\n📅 {date_str}\n📦 Размер: {size_kb} КБ\n📁 {backup_path.name}"
            )
            log.info("auto_backup | saved to %s (%d KB)", backup_path.name, size_kb)
        except Exception as e:
            log.exception("auto_backup | error: %r", e)

# ── Регистрация ───────────────────────────────────────────────────────────────

def setup(app: Application) -> None:
    app.add_handler(CommandHandler("server", cmd_server))
    app.add_handler(CommandHandler("log",    cmd_log))
    app.add_handler(CommandHandler("uptime", cmd_uptime))
    app.add_handler(CommandHandler("timer",  cmd_timer))

    import asyncio
    asyncio.create_task(_auto_backup_loop(app))

    log.info("system_addon | registered: /server /log /uptime /timer")
