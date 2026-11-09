"""Локальная HMAC-авторизация тестовых уведомлений между Dashboard и ботом."""
from __future__ import annotations

import hashlib
import hmac
import time
from pathlib import Path

_TOKEN_PATH = Path("/root/telegram_bot/Data/bot_token.txt")
_MAX_CLOCK_SKEW = 30


def sign_notification_test(uid: int, timestamp: int, token_path: Path | None = None) -> str:
    if type(uid) is not int or uid <= 0 or uid >= 10**16:
        raise ValueError("Недопустимый идентификатор пользователя")
    if type(timestamp) is not int or timestamp <= 0:
        raise ValueError("Недопустимое время подписи")
    secret = (token_path or _TOKEN_PATH).read_text(encoding="utf-8").strip()
    if len(secret) < 32:
        raise ValueError("Не настроен секрет для тестовых сообщений")
    content = f"npcore-notification-test-v1:{uid}:{timestamp}".encode("ascii")
    return hmac.new(secret.encode("utf-8"), content, hashlib.sha256).hexdigest()


def verify_notification_test(uid: int, timestamp: int, signature: str,
                             now: int | None = None, token_path: Path | None = None) -> bool:
    if type(timestamp) is not int or type(signature) is not str or len(signature) != 64:
        return False
    current = int(time.time()) if now is None else now
    if type(current) is not int or abs(current - timestamp) > _MAX_CLOCK_SKEW:
        return False
    try:
        expected = sign_notification_test(uid, timestamp, token_path)
        return hmac.compare_digest(expected, signature)
    except (OSError, ValueError, TypeError):
        return False
