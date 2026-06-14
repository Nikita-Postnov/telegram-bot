"""health_digest_addon.py — еженедельный health-дайджест из Prometheus.

/health — отчёт по запросу. Плюс автопостинг раз в неделю
(по умолчанию понедельник 09:00 МСК) в тему дайджеста.
Запрос к Prometheus напрямую: http://localhost:9090, без прокси.
"""
import asyncio
import json
import logging
import time
from datetime import datetime
from pathlib import Path

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from utils import safe_send

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Europe/Moscow")
except Exception:
    _TZ = None

log = logging.getLogger(__name__)

PROM = "http://localhost:9090/api/v1/query"
CFG_PATH = Path("/root/telegram_bot/Data/health_config.json")

_DEFAULT_CFG = {
    "enabled": True,
    "weekday": 0,
    "time": "9:00",
    "chat_id": -1003710661511,
    "thread_id": 837,
    "last_sent": "",
}

_Q_UPTIME    = "avg_over_time(bot_up[7d])*100"
_Q_RESTART   = "increase(bot_restarts_total[7d])"
_CPU_EXPR    = "100-(avg(rate(node_cpu_seconds_total{mode=\"idle\"}[5m]))*100)"
_Q_CPU_AVG   = f"avg_over_time(({_CPU_EXPR})[7d:10m])"
_Q_CPU_MAX   = f"max_over_time(({_CPU_EXPR})[7d:10m])"
_RAM_EXPR    = "(1-node_memory_MemAvailable_bytes/node_memory_MemTotal_bytes)*100"
_Q_RAM_AVG   = f"avg_over_time(({_RAM_EXPR})[7d:10m])"
_Q_RAM_MAX   = f"max_over_time(({_RAM_EXPR})[7d:10m])"
_Q_RAM_TOT   = "node_memory_MemTotal_bytes/1024/1024/1024"
_Q_DISK_PCT  = "(1-node_filesystem_avail_bytes{mountpoint=\"/\"}/node_filesystem_size_bytes{mountpoint=\"/\"})*100"
_Q_DISK_FREE = "node_filesystem_avail_bytes{mountpoint=\"/\"}/1024/1024/1024"


def _load_cfg() -> dict:
    try:
        c = json.loads(CFG_PATH.read_text(encoding="utf-8"))
        return {**_DEFAULT_CFG, **c}
    except Exception:
        return dict(_DEFAULT_CFG)


def _save_cfg(c: dict) -> None:
    try:
        CFG_PATH.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning("health cfg save: %r", e)


async def _q(client: httpx.AsyncClient, query: str) -> list:
    r = await client.get(PROM, params={"query": query}, timeout=15)
    r.raise_for_status()
    return r.json().get("data", {}).get("result", [])


async def _one(client, query):
    res = await _q(client, query)
    if not res:
        return None
    try:
        return float(res[0]["value"][1])
    except Exception:
        return None


async def _by_service(client, query) -> dict:
    out = {}
    for r in await _q(client, query):
        svc = r.get("metric", {}).get("service", "?")
        try:
            out[svc] = float(r["value"][1])
        except Exception:
            pass
    return out


def _up_emoji(pct):
    if pct is None:
        return "\u2754"
    if pct >= 99.5:
        return "\U0001f7e2"
    if pct >= 97:
        return "\U0001f7e1"
    return "\U0001f534"


def _fmt(x, suf="", nd=1):
    if x is None:
        return "н/д"
    return f"{x:.{nd}f}{suf}"


async def build_report() -> str:
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            uptime  = await _by_service(client, _Q_UPTIME)
            restart = await _by_service(client, _Q_RESTART)
            cpu_avg = await _one(client, _Q_CPU_AVG)
            cpu_max = await _one(client, _Q_CPU_MAX)
            ram_avg = await _one(client, _Q_RAM_AVG)
            ram_max = await _one(client, _Q_RAM_MAX)
            ram_tot = await _one(client, _Q_RAM_TOT)
            disk_p  = await _one(client, _Q_DISK_PCT)
            disk_f  = await _one(client, _Q_DISK_FREE)
    except Exception as e:
        log.warning("health prometheus: %r", e)
        return "\u26a0\ufe0f Не удалось получить метрики из Prometheus (localhost:9090)."

    now = datetime.now(tz=_TZ) if _TZ else datetime.now()
    start_dt = datetime.fromtimestamp(time.time() - 7 * 86400, tz=_TZ) if _TZ else datetime.fromtimestamp(time.time() - 7 * 86400)
    end_s, start_s = now.strftime("%Y-%m-%d"), start_dt.strftime("%Y-%m-%d")

    lines = ["\U0001f4ca Health-дайджест (7 дней)", "", "\U0001f916 Боты"]
    services = sorted(set(uptime) | set(restart)) or ["united_bot", "vk_bot"]
    for svc in services:
        up = uptime.get(svc)
        rs = restart.get(svc)
        rs_txt = "?" if rs is None else str(int(round(rs)))
        warn = " \u26a0\ufe0f" if (rs is not None and rs >= 10) else ""
        lines.append(f"{_up_emoji(up)} {svc} — аптайм {_fmt(up, '%', 2)}, рестартов: {rs_txt}{warn}")
    lines += ["", "\U0001f5a5\ufe0f Система"]
    lines.append(f"\u23f1\ufe0f CPU: сред. {_fmt(cpu_avg, '%')} \u00b7 пик {_fmt(cpu_max, '%')}")
    tot_txt = f" (из {_fmt(ram_tot, ' ГБ')})" if ram_tot else ""
    lines.append(f"\U0001f9e0 RAM: сред. {_fmt(ram_avg, '%', 0)} \u00b7 пик {_fmt(ram_max, '%', 0)}{tot_txt}")
    lines.append(f"\U0001f4be Диск /: занято {_fmt(disk_p, '%', 0)} \u00b7 свободно {_fmt(disk_f, ' ГБ')}")
    lines += ["", f"окно: {start_s} \u2192 {end_s}"]
    return "\n".join(lines)


async def cmd_health(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = await update.message.reply_text("\u23f3 Собираю метрики…")
    text = await build_report()
    try:
        await msg.edit_text(text)
    except Exception:
        await safe_send(update.message, text)


async def _health_loop(app: Application) -> None:
    log.info("health_loop started")
    while True:
        try:
            cfg = _load_cfg()
            if cfg.get("enabled", True) and cfg.get("chat_id"):
                now = datetime.now(tz=_TZ) if _TZ else datetime.now()
                hh, mm = map(int, str(cfg.get("time", "9:00")).split(":"))
                if (now.weekday() == int(cfg.get("weekday", 0))
                        and now.hour == hh and now.minute == mm):
                    today = now.strftime("%Y-%m-%d")
                    if cfg.get("last_sent") != today:
                        text = await build_report()
                        kw = {}
                        if cfg.get("thread_id"):
                            kw["message_thread_id"] = cfg["thread_id"]
                        await app.bot.send_message(cfg["chat_id"], text, **kw)
                        cfg["last_sent"] = today
                        _save_cfg(cfg)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("health_loop error: %r", e)
        await asyncio.sleep(30)


_WD_NAMES = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
_WD_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def _wd_name(i):
    try:
        return _WD_NAMES[int(i)].capitalize()
    except Exception:
        return "?"


def _parse_wd(s):
    s = s.strip().lower()
    if s in _WD_SHORT:
        return _WD_SHORT.index(s)
    for i, n in enumerate(_WD_NAMES):
        if len(s) >= 2 and n.startswith(s):
            return i
    if s.isdigit() and 1 <= int(s) <= 7:
        return int(s) - 1
    return None


async def cmd_health_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = _load_cfg(); cfg["enabled"] = True; _save_cfg(cfg)
    await update.message.reply_text("\u2705 Health-дайджест включён.")


async def cmd_health_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = _load_cfg(); cfg["enabled"] = False; _save_cfg(cfg)
    await update.message.reply_text("\u23f8\ufe0f Health-дайджест выключен.")


async def cmd_health_when(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    if not args:
        await update.message.reply_text("Использование: /health_when Пн 09:00\nДни: пн вт ср чт пт сб вс")
        return
    cfg = _load_cfg(); changed = []
    for a in args:
        if ":" in a:
            try:
                hh, mm = map(int, a.split(":"))
                if 0 <= hh <= 23 and 0 <= mm <= 59:
                    cfg["time"] = f"{hh}:{mm:02d}"; changed.append("время")
            except Exception:
                pass
        else:
            wd = _parse_wd(a)
            if wd is not None:
                cfg["weekday"] = wd; changed.append("день")
    if not changed:
        await update.message.reply_text("Не понял. Пример: /health_when Пн 09:00")
        return
    cfg["last_sent"] = ""
    _save_cfg(cfg)
    await update.message.reply_text(f"\U0001f4c5 Расписание: {_wd_name(cfg['weekday'])} {cfg['time']}.")


async def cmd_health_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = _load_cfg()
    state = "\U0001f7e2 вкл" if cfg.get("enabled", True) else "\U0001f534 выкл"
    thr = cfg.get("thread_id") or "\u2014"
    last = cfg.get("last_sent") or "ещё не было"
    lines = [
        f"\U0001f4ca Health-дайджест: {state}",
        f"\U0001f4c5 Когда: {_wd_name(cfg.get('weekday', 0))} {cfg.get('time', '9:00')}",
        f"\U0001f4cd Чат: {cfg.get('chat_id')} / тема {thr}",
        f"\U0001f553 Последний автопост: {last}",
    ]
    await update.message.reply_text("\n".join(lines))


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("health", cmd_health))
    app.add_handler(CommandHandler("health_on", cmd_health_on))
    app.add_handler(CommandHandler("health_off", cmd_health_off))
    app.add_handler(CommandHandler("health_when", cmd_health_when))
    app.add_handler(CommandHandler("health_status", cmd_health_status))
    app.bot_data["health_task"] = asyncio.create_task(_health_loop(app))
    log.info("health_digest_addon | registered: /health + weekly loop")
