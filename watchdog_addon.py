"""Self-watchdog: убивает процесс при N подряд getMe-фейлов после периода тишины.

systemd Restart=on-failure поднимет процесс заново. Дополняет внешний cross_monitor v2:
cross_monitor проверяет извне через прокси, watchdog — изнутри (ловит сломанный httpx
или зависший asyncio-loop, когда внешний пинг ещё может проходить, а polling уже мёртв).
"""
import asyncio
import httpx
import logging
import os
import time

from telegram import Update
from telegram.ext import Application, ContextTypes, TypeHandler

log = logging.getLogger("watchdog_addon")

IDLE_THRESHOLD_SEC = 10 * 60     # сколько тишины терпим до активных пингов
GETME_TIMEOUT_SEC = 20           # таймаут одного getMe
FAIL_THRESHOLD = 3               # сколько подряд провалов getMe для exit
CHECK_INTERVAL_SEC = 60          # период tick

_last_update_ts: float = time.time()
_consecutive_fails: int = 0



def _is_network_error(e: BaseException) -> bool:
    """True для сетевых ошибок (httpx или PTB-обёрток NetworkError/TimedOut).
    PTB оборачивает httpx-ошибки в свои типы, поэтому проверяем типы и текст."""
    _net_types = (httpx.ReadError, httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout)
    try:
        from telegram.error import NetworkError as _TgNetErr, TimedOut as _TgTimedOut
        _net_types = _net_types + (_TgNetErr, _TgTimedOut)
    except Exception:
        pass
    if isinstance(e, _net_types):
        return True
    _msg = str(e).lower()
    return any(k in _msg for k in ("readerror", "connecterror", "timed out", "timeout", "connection"))

async def _heartbeat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        _m = getattr(update, "message", None) or getattr(update, "edited_message", None)
        if _m is not None:
            import logging as _lg
            _t = (_m.text or _m.caption or "")[:40]
            # Не пишем в лог аргументы команд с паролями.
            _low = _t.lstrip().lower()
            for _c in ("/vault_unlock", "/vault_init", "/vault_passwd",
                       "/vault_add", "/vault_hint"):
                if _low.startswith(_c):
                    _t = _c + " ***"
                    break
            _kind = "text" if _m.text else ("caption" if _m.caption else "other")
            _lg.getLogger("inupd").info(
                "IN chat=%s user=%s thread=%s kind=%s text=%r",
                getattr(_m.chat, "id", None),
                getattr(getattr(_m, "from_user", None), "id", None),
                getattr(_m, "message_thread_id", None),
                _kind, _t,
            )
    except Exception:
        pass
    """Любой update — обновляем timestamp. group=-100, не блокирует основные handlers."""
    global _last_update_ts
    _last_update_ts = time.time()


async def _watchdog_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Один проверочный tick. Активность есть → ничего; иначе пингуем getMe."""
    global _consecutive_fails
    idle = time.time() - _last_update_ts
    if idle < IDLE_THRESHOLD_SEC:
        _consecutive_fails = 0
        return
    try:
        await asyncio.wait_for(
            context.application.bot.get_me(),
            timeout=GETME_TIMEOUT_SEC,
        )
        _consecutive_fails = 0
    except Exception as e:
        # Детект сетевой ошибки вынесен в _is_network_error (тестируемо).
        # При сетевом обрыве (протухший keep-alive) — один прогревочный ретрай.
        _is_net = _is_network_error(e)
        if _is_net:
            try:
                await asyncio.sleep(2)
                await asyncio.wait_for(
                    context.application.bot.get_me(),
                    timeout=GETME_TIMEOUT_SEC,
                )
                _consecutive_fails = 0
                log.info("watchdog: getMe recovered on warmup retry (idle=%ds)", int(idle))
                return
            except Exception as e2:
                e = e2  # ретрай тоже упал — честный провал
        _consecutive_fails += 1
        log.warning(
            "watchdog: getMe failed (%d/%d), idle=%ds: %s",
            _consecutive_fails, FAIL_THRESHOLD, int(idle), e,
        )
        if _consecutive_fails >= FAIL_THRESHOLD:
            log.error(
                "watchdog: %d consecutive getMe failures, idle=%ds — exiting (systemd will restart)",
                _consecutive_fails, int(idle),
            )
            os._exit(1)


def register(app: Application) -> None:
    """Подключение: heartbeat handler + repeating tick через JobQueue."""
    app.add_handler(TypeHandler(Update, _heartbeat), group=-100)

    if app.job_queue is None:
        log.warning("watchdog_addon: job_queue is None — watchdog inactive")
        return

    app.job_queue.run_repeating(
        _watchdog_tick,
        interval=CHECK_INTERVAL_SEC,
        first=CHECK_INTERVAL_SEC,
        name="watchdog",
    )
    log.info(
        "watchdog_addon | registered: heartbeat + tick every %ds (idle=%ds, fail_thr=%d)",
        CHECK_INTERVAL_SEC, IDLE_THRESHOLD_SEC, FAIL_THRESHOLD,
    )
