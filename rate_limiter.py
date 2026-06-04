"""Simple rate limiter for command protection against spam."""
import time
from collections import defaultdict
from typing import Optional

# Формат: user_id -> список (timestamp, count) за последний window
_user_commands: dict[int, list[float]] = defaultdict(list)

# Параметры
MAX_COMMANDS = 5  # макс команд
WINDOW_SECONDS = 10  # в окне времени

def check_rate_limit(user_id: int, max_commands: int = MAX_COMMANDS, 
                     window: int = WINDOW_SECONDS) -> tuple[bool, Optional[str]]:
    """
    Check if user exceeded rate limit.
    
    Returns: (allowed: bool, error_message: Optional[str])
    - (True, None) — команда разрешена
    - (False, msg) — команда заблокирована, вернуть сообщение
    """
    now = time.time()
    
    # Очищаем старые timestamps за пределами окна
    _user_commands[user_id] = [
        ts for ts in _user_commands[user_id]
        if now - ts < window
    ]
    
    # Проверяем лимит
    if len(_user_commands[user_id]) >= max_commands:
        return False, f"⏱️ Слишком быстро! Максимум {max_commands} команд в {window}с. Подождите."
    
    # Добавляем текущую команду
    _user_commands[user_id].append(now)
    return True, None

def reset_user(user_id: int) -> None:
    """Reset user's rate limit counters."""
    if user_id in _user_commands:
        del _user_commands[user_id]

def get_user_stats(user_id: int) -> dict:
    """Get user's current rate limit stats."""
    now = time.time()
    timestamps = [ts for ts in _user_commands[user_id] if now - ts < WINDOW_SECONDS]
    return {
        "user_id": user_id,
        "commands_in_window": len(timestamps),
        "max_allowed": MAX_COMMANDS,
        "window_seconds": WINDOW_SECONDS,
    }
