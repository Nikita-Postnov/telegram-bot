"""
watchdog.py — следит за united_bot.service и шлёт алерт в TG если упал.
Запускается отдельно через systemd или cron.
"""
from __future__ import annotations

import json
import logging
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("watchdog")

_TOKEN_PATH   = Path("/root/telegram_bot/Data/bot_token.txt")
_CHAT_ID_PATH = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
_CHECK_INTERVAL = 300  # секунд между проверками
_SERVICE_NAME   = "united_bot.service"

_last_alert_ts: float = 0
_ALERT_COOLDOWN = 1800  # не спамить чаще раза в 30 минут


def _send_tg(text: str) -> None:
    global _last_alert_ts
    now = time.time()
    if now - _last_alert_ts < _ALERT_COOLDOWN:
        return
    try:
        token   = _TOKEN_PATH.read_text(encoding="utf-8").strip()
        chat_id = _CHAT_ID_PATH.read_text(encoding="utf-8").strip()
        params  = urllib.parse.urlencode({
            "chat_id": chat_id,
            "text":    text,
        })
        url = f"https://api.telegram.org/bot{token}/sendMessage?{params}"
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read())
        if data.get("ok"):
            _last_alert_ts = now
            log.info("alert sent")
        else:
            log.warning("alert failed: %s", data)
    except Exception as e:
        log.warning("send_tg error: %r", e)


def _is_service_active(name: str) -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "is-active", name],
            capture_output=True, text=True, timeout=10,
        )
        return result.stdout.strip() == "active"
    except Exception as e:
        log.warning("systemctl error: %r", e)
        return True  # не бьём тревогу если systemctl недоступен


_HEALTHCHECK_PATH = Path("/root/telegram_bot/Data/healthcheck.txt")
_HEALTHCHECK_MAX_AGE = 300  # 5 minutes


def _is_bot_responsive() -> bool:
    try:
        if not _HEALTHCHECK_PATH.exists():
            return True  # file not yet created, skip
        ts = int(_HEALTHCHECK_PATH.read_text(encoding="utf-8").strip())
        age = time.time() - ts
        if age > _HEALTHCHECK_MAX_AGE:
            log.warning("healthcheck stale: %ds old", int(age))
            return False
        return True
    except Exception as e:
        log.warning("healthcheck read error: %r", e)
        return True


def main() -> None:
    log.info("watchdog started | service=%s | interval=%ds", _SERVICE_NAME, _CHECK_INTERVAL)
    fall_times: list = []
    blocked = False
    while True:
        try:
            if not _is_service_active(_SERVICE_NAME):
                now = time.time()
                fall_times.append(now)
                # Оставляем только падения за последний час
                fall_times = [t for t in fall_times if now - t < 3600]
                log.warning("service %s is NOT active — falls in last hour: %d", _SERVICE_NAME, len(fall_times))
                if len(fall_times) >= 3 and not blocked:
                    blocked = True
                    _send_tg(
                        f"🚨 Бот падает циклически!\n"
                        f"{len(fall_times)} падений за час.\n"
                        f"Автоперезапуск systemd приостановлен — нужна ручная проверка."
                    )
                    subprocess.run(["systemctl", "stop", _SERVICE_NAME], timeout=10)
                elif len(fall_times) < 3:
                    blocked = False
                    _send_tg(
                        f"⚠️ Бот упал (падение {len(fall_times)}/3 за час)\n"
                        f"Сервис {_SERVICE_NAME} не активен.\n"
                        f"Systemd перезапускает автоматически."
                    )
            else:
                if blocked:
                    log.info("service recovered, resetting block")
                    blocked = False
                    fall_times = []
                elif not _is_bot_responsive():
                    _send_tg(
                        f"\u26a0\ufe0f \u0411\u043e\u0442 \u0437\u0430\u0432\u0438\u0441!\n"
                        f"\u0421\u0435\u0440\u0432\u0438\u0441 {_SERVICE_NAME} \u0430\u043a\u0442\u0438\u0432\u0435\u043d, \u043d\u043e healthcheck \u0441\u0442\u0430\u0440\u0448\u0435 5 \u043c\u0438\u043d\u0443\u0442.\n"
                        f"\u041f\u0435\u0440\u0435\u0437\u0430\u043f\u0443\u0441\u043a\u0430\u044e..."
                    )
                    log.warning("bot frozen, restarting service")
                    subprocess.run(["systemctl", "restart", _SERVICE_NAME], timeout=30)
                else:
                    log.debug("service %s OK", _SERVICE_NAME)
        except Exception as e:
            log.exception("watchdog loop error: %r", e)
        time.sleep(_CHECK_INTERVAL)


if __name__ == "__main__":
    main()
