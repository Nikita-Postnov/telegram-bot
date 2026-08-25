from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import signal
import sys
import time as _time
from logging.handlers import RotatingFileHandler
from typing import Optional, TextIO

from telegram import Update

from config import LOG_PATH, BASE_DIR
from bot import (
    build_app, post_init, post_shutdown,
    load_or_prompt_bot_token, load_or_prompt_meet_url,
)
try:
    from relay import relay_main, RelayConfig, _relay_can_load_config
except ImportError:
    relay_main = RelayConfig = None
    def _relay_can_load_config(): return False
import features_addon
import gpt_addon
import system_addon
import file_summary_addon
import attach_file_addon
import voice_addon
import digest_addon
import ask_addon
import upd_addon
import notes_addon
import info_addon
import quick_addon
import todo_addon
import shopping_addon
import birthday_addon
import export_addon
import smart_search_addon
import word_addon
import template_addon
import inline_addon
import remind_addon
import undo_addon
import db_migrations
import rate_limiter
import error_handler
import health_check
import cache_manager

HEALTHCHECK_PATH = BASE_DIR / "healthcheck.txt"
HEALTHCHECK_INTERVAL = 60


def _configure_utf8_stdio() -> None:
    def _wrap(stream: TextIO) -> TextIO:
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
            return stream
        buffer = getattr(stream, "buffer", None)
        if buffer is None:
            return stream
        return io.TextIOWrapper(
            buffer, encoding="utf-8", errors="replace", line_buffering=True
        )
    sys.stdout = _wrap(sys.stdout)
    sys.stderr = _wrap(sys.stderr)


async def _healthcheck_loop(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            HEALTHCHECK_PATH.write_text(str(int(_time.time())), encoding="utf-8")
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=float(HEALTHCHECK_INTERVAL))
        except asyncio.TimeoutError:
            pass


async def _run_combined() -> None:
    token = load_or_prompt_bot_token()
    meet_url = load_or_prompt_meet_url()
    app = build_app(token)
    app.bot_data["meet_url"] = meet_url

    logging.info("combined | starting PTB reminder bot (long polling)")
    async with app:
        await post_init(app)
        db_migrations.apply_migrations()
        features_addon.setup(app)
        gpt_addon.setup(app)
        system_addon.setup(app)
        shopping_addon.setup(app)
        attach_file_addon.setup(app)
        file_summary_addon.setup(app)
        voice_addon.setup(app)
        digest_addon.setup(app)
        ask_addon.setup(app)
        upd_addon.setup(app)
        notes_addon.setup(app)
        info_addon.setup(app)
        quick_addon.setup(app)
        todo_addon.setup(app)
        birthday_addon.setup(app)
        await birthday_addon.schedule_birthday_check(app)
        export_addon.setup(app)
        smart_search_addon.setup(app)
        word_addon.setup(app)
        template_addon.setup(app)
        inline_addon.setup(app)
        remind_addon.setup(app)
        undo_addon.setup(app)
        try:
            await app.start()
            await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

            stop_event = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, stop_event.set)

            relay_status = app.bot_data.setdefault("relay_status", {})

            relay_task: Optional[asyncio.Task] = None
            if _relay_can_load_config():
                try:
                    relay_cfg = RelayConfig.load()
                    relay_status.update({
                        "configured": True, "running": False,
                        "source_chat_id": int(relay_cfg.source_chat_id),
                        "source_title": None, "source_resolved_id": None,
                        "dest_chat_id": int(relay_cfg.dest_chat_id),
                        "dest_chat_title": None,
                        "dest_topic_id": relay_cfg.dest_topic_id,
                        "dest_topic_title": None,
                        "account_id": None, "account_username": None,
                        "last_error": None,
                    })
                    relay_task = asyncio.create_task(
                        relay_main(relay_cfg, stop_event, relay_status)
                    )
                    app.bot_data["relay_task"] = relay_task
                    logging.info("combined | relay_meetings started")
                except Exception as e:
                    relay_status.update({
                        "configured": True, "running": False,
                        "last_error": f"{type(e).__name__}: {e}",
                    })
                    app.bot_data["relay_task"] = None
                    logging.warning("combined | relay_meetings config error: %s", e)
            else:
                relay_status.update({
                    "configured": False, "running": False,
                    "last_error": "config files not found",
                })
                app.bot_data["relay_task"] = None
                logging.info("combined | relay_meetings config not found, skipping")



            healthcheck_task = asyncio.create_task(_healthcheck_loop(stop_event))
            logging.info("combined | all services running. Press Ctrl+C to stop.")
            await stop_event.wait()
            logging.info("combined | stop signal received, shutting down…")

            for label, task in [
                ("relay", relay_task),
                ("healthcheck", healthcheck_task),
            ]:
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    logging.info("combined | %s stopped", label)

            await app.updater.stop()
            await app.stop()
        finally:
            await post_shutdown(app)


def main() -> None:
    _configure_utf8_stdio()
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler(
            LOG_PATH,
            encoding="utf-8",
            maxBytes=5 * 1024 * 1024,  # 5 MB per file
            backupCount=3,              # хранить 3 архива
        ),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.info("combined | v4 with features_addon + healthcheck")

    try:
        from telethon.errors import FloodWaitError as _FloodWaitError
    except Exception:
        _FloodWaitError = ()  # если telethon недоступен — не ломаем except
    # Retry при моргании прокси на старте: если бот падает с сетевой ошибкой
    # в первые секунды (прокси недоступен), не роняем процесс сразу в FATAL,
    # а ждём и пробуем снова. Работающий бот (упавший после старта) не ретраим —
    # это ловит watchdog/systemd. Различаем по времени до падения.
    import time as _time
    _START_GRACE = 20      # сек: падение раньше = «при старте»
    _MAX_TRIES = 6
    _RETRY_SLEEP = 8       # сек между попытками
    def _is_net_err(exc) -> bool:
        try:
            from watchdog_addon import _is_network_error as _wn
            if _wn(exc):
                return True
        except Exception:
            pass
        s = repr(exc).lower()
        return any(k in s for k in ("proxyerror", "networkerror", "connecterror",
                                    "connection refused", "timed out", "timeout",
                                    "connection not allowed"))
    for _attempt in range(1, _MAX_TRIES + 1):
        _t0 = _time.monotonic()
        try:
            asyncio.run(_run_combined())
            break  # штатное завершение
        except _FloodWaitError as e:
            raise SystemExit(f"FloodWaitError: sleep {e.seconds} sec") from e
        except KeyboardInterrupt:
            logging.info("combined | interrupted by user")
            break
        except Exception as e:
            _elapsed = _time.monotonic() - _t0
            _startup = _elapsed < _START_GRACE
            if _startup and _is_net_err(e) and _attempt < _MAX_TRIES:
                logging.warning(
                    "combined | старт: сеть/прокси недоступны (%s), "
                    "попытка %d/%d через %d с",
                    type(e).__name__, _attempt, _MAX_TRIES, _RETRY_SLEEP)
                _time.sleep(_RETRY_SLEEP)
                continue
            logging.exception("combined | FATAL при старте: %r", e)
            raise SystemExit(f"Старт прерван: {type(e).__name__}: {e}") from e


if __name__ == "__main__":
    main()
