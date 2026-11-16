"""net_utils.py — retry с exponential backoff и Circuit Breaker."""
from __future__ import annotations
import asyncio
import logging
import time
from functools import wraps
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)


# ═══ Retry с exponential backoff ═══
async def retry_with_backoff(
    coro_func: Callable,
    *args,
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    exceptions: tuple = (Exception,),
    **kwargs,
) -> Any:
    """
    Вызывает coro_func(*args, **kwargs) с retry и exponential backoff.
    Задержки: base_delay, base_delay*2, base_delay*4, ... до max_delay.
    """
    last_exc = None
    for attempt in range(max_attempts):
        try:
            return await coro_func(*args, **kwargs)
        except exceptions as e:
            last_exc = e
            if attempt == max_attempts - 1:
                log.warning("retry failed after %d attempts: %r", max_attempts, e)
                raise
            delay = min(base_delay * (2 ** attempt), max_delay)
            log.info("retry attempt %d/%d after %.1fs (err: %r)", attempt + 1, max_attempts, delay, e)
            await asyncio.sleep(delay)
    if last_exc:
        raise last_exc


# ═══ Circuit Breaker ═══
class CircuitBreaker:
    """
    3 состояния:
      - CLOSED: всё работает, запросы идут
      - OPEN: сервис упал, запросы блокируются до recovery_timeout
      - HALF_OPEN: пробный запрос после recovery_timeout
    """
    STATE_CLOSED = "closed"
    STATE_OPEN = "open"
    STATE_HALF_OPEN = "half_open"

    def __init__(
        self,
        name: str = "default",
        failure_threshold: int = 5,
        recovery_timeout: float = 900.0,  # 15 мин
    ):
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.failures = 0
        self.state = self.STATE_CLOSED
        self.opened_at: Optional[float] = None

    def _transition(self, new_state: str) -> None:
        changed = self.state != new_state
        if changed:
            log.info("CircuitBreaker[%s] %s -> %s", self.name, self.state, new_state)
        self.state = new_state
        if new_state == self.STATE_OPEN:
            self.opened_at = time.time()
            if changed and _alert_hook:
                try:
                    _alert_hook(
                        f"⚠️ CircuitBreaker[{self.name}] OPEN\n"
                        f"{self.failures} ошибок подряд — запросы к «{self.name}» "
                        f"блокируются на {int(self.recovery_timeout/60)} мин."
                    )
                except Exception:
                    pass
        elif new_state == self.STATE_CLOSED:
            self.failures = 0
            self.opened_at = None

    def can_proceed(self) -> bool:
        if self.state == self.STATE_CLOSED:
            return True
        if self.state == self.STATE_OPEN:
            if self.opened_at and (time.time() - self.opened_at) >= self.recovery_timeout:
                self._transition(self.STATE_HALF_OPEN)
                return True
            return False
        # HALF_OPEN: один пробный запрос разрешён
        return True

    def record_success(self) -> None:
        if self.state == self.STATE_HALF_OPEN:
            self._transition(self.STATE_CLOSED)
        else:
            self.failures = 0

    def record_failure(self) -> None:
        self.failures += 1
        if self.state == self.STATE_HALF_OPEN:
            self._transition(self.STATE_OPEN)
        elif self.failures >= self.failure_threshold:
            self._transition(self.STATE_OPEN)

    async def call(self, coro_func: Callable, *args, **kwargs) -> Any:
        """Выполняет coro с учётом состояния breaker."""
        if not self.can_proceed():
            raise RuntimeError(f"CircuitBreaker[{self.name}] OPEN — сервис недоступен")
        try:
            result = await coro_func(*args, **kwargs)
            self.record_success()
            return result
        except Exception:
            self.record_failure()
            raise


# Глобальные breaker-ы — по одному на внешний сервис

def with_breaker(breaker: CircuitBreaker):
    """Decorate an async function so its calls go through `breaker`."""
    def decorator(coro_func):
        async def wrapper(*args, **kwargs):
            try:
                return await breaker.call(coro_func, *args, **kwargs)
            except RuntimeError as e:
                # Breaker OPEN — log and re-raise as a transparent signal
                if 'CircuitBreaker' in str(e) and 'OPEN' in str(e):
                    log.warning('breaker[%s] blocked call to %s', breaker.name, coro_func.__name__)
                raise
        wrapper.__name__ = coro_func.__name__
        wrapper.__doc__ = coro_func.__doc__
        return wrapper
    return decorator


_alert_hook = None  # Optional[Callable[[str], None]] — алерт при открытии breaker


def set_alert_hook(fn) -> None:
    """Регистрирует callback(msg) для уведомления при открытии circuit breaker."""
    global _alert_hook
    _alert_hook = fn


GROQ_BREAKER = CircuitBreaker(name="groq", failure_threshold=5, recovery_timeout=900)

GROQ_CALL_TIMEOUT = 45.0  # потолок на любой Groq-вызов, сек

_OPENROUTER_KEY_PATH = "/root/telegram_bot/Data/openrouter_key.txt"
# Постнов Никита
# Бесплатные текстовые модели: при 429, 400 либо пустом ответе переходим к следующей.
_OPENROUTER_MODEL = "inclusionai/ling-3.2-flash:free"
_OPENROUTER_SECONDARY_MODEL = "openrouter/free"
_OPENROUTER_TERTIARY_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"


def _openrouter_key():
    try:
        with open(_OPENROUTER_KEY_PATH, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


class _ORChoice:
    def __init__(self, content):
        self.message = type("M", (), {"content": content})()


class _ORResponse:
    def __init__(self, content):
        self.choices = [_ORChoice(content)]


# Постнов Никита
# Временная изоляция неисправных бесплатных моделей и заблокированного выхода Groq.
_OPENROUTER_COOLDOWNS = {}
_GROQ_NETWORK_BLOCKED_UNTIL = 0.0


def _http_error_status(exc):
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return status
    import re
    match = re.search(r"(?:HTTP|error code|status code)\s*[:=]?\s*(401|403|429)\b",
                      str(exc), re.IGNORECASE)
    return int(match.group(1)) if match else None


def _openrouter_cooldown(status, response=None):
    if status in (400, 404, 410):
        return 1800.0
    if status in (401, 403, 402):
        return 600.0
    if status == 429:
        value = (response.headers.get("retry-after", "") if response is not None else "")
        try:
            return max(90.0, min(3600.0, float(value)))
        except (ValueError, TypeError):
            return 180.0
    return 45.0


def ai_route_status():
    now = time.monotonic()
    return {
        "groq_retry_in_seconds": max(0, int(_GROQ_NETWORK_BLOCKED_UNTIL - now)),
        "openrouter_cooldowns": {
            model: max(0, int(until - now))
            for model, until in _OPENROUTER_COOLDOWNS.items() if until > now
        },
    }


async def _openrouter_chat(messages, model=None, temperature=None,
                           max_tokens=None, timeout=65.0):
    key = _openrouter_key()
    if not key:
        raise RuntimeError("OpenRouter: API-ключ не настроен")
    import httpx
    try:
        from proxy_config import PROXY_URL as _proxy
    except Exception:
        _proxy = None
    headers = {"Authorization": "Bearer " + key,
               "Content-Type": "application/json"}
    _kw = {"timeout": min(22.0, float(timeout))}
    if _proxy:
        _kw["proxy"] = _proxy
    models = ([model] if model else
              [_OPENROUTER_MODEL, _OPENROUTER_SECONDARY_MODEL,
               _OPENROUTER_TERTIARY_MODEL])
    deadline = time.monotonic() + max(1.0, float(timeout))
    failures = []
    async with httpx.AsyncClient(**_kw) as cli:
        for selected in models:
            now = time.monotonic()
            if _OPENROUTER_COOLDOWNS.get(selected, 0.0) > now:
                failures.append(selected + ":cooldown")
                continue
            remaining = deadline - now
            if remaining <= 2.0:
                failures.append(selected + ":timeout_budget")
                break
            body = {"model": selected, "messages": messages,
                    "max_tokens": max(int(max_tokens or 0), 2048)}
            # Постнов Никита
            # Reasoning и temperature не задаём: модели с обязательными рассуждениями
            # могут отклонять эти параметры даже с HTTP 400.
            try:
                response = await asyncio.wait_for(
                    cli.post(_OPENROUTER_URL, json=body, headers=headers),
                    timeout=min(20.0, remaining - 1.0),
                )
                response.raise_for_status()
                data = response.json()
                choices = data.get("choices") or []
                choice = choices[0] if choices else {}
                message = choice.get("message") or {}
                content = message.get("content")
                if isinstance(content, list):
                    content = "".join(
                        item.get("text", "") for item in content
                        if isinstance(item, dict) and isinstance(item.get("text"), str)
                    )
                if isinstance(content, str) and content.strip():
                    _OPENROUTER_COOLDOWNS.pop(selected, None)
                    return _ORResponse(content)
                failures.append(selected + ":empty:" + str(choice.get("finish_reason", "?"))[:24])
                _OPENROUTER_COOLDOWNS[selected] = time.monotonic() + 45.0
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                failures.append(selected + ":HTTP" + str(status))
                _OPENROUTER_COOLDOWNS[selected] = (
                    time.monotonic() + _openrouter_cooldown(status, exc.response))
            except (httpx.HTTPError, asyncio.TimeoutError, ValueError, KeyError, TypeError) as exc:
                failures.append(selected + ":" + type(exc).__name__)
                _OPENROUTER_COOLDOWNS[selected] = time.monotonic() + 45.0
            log.warning("openrouter candidate unavailable: %s", failures[-1])
    raise RuntimeError("Резервные модели временно недоступны: " +
                       ", ".join(failures[-3:]))


async def groq_call(method, *args, **kwargs):
    """Единый шлюз для Groq с ограниченным по времени резервированием текста.

    Аудио вызовы остаются у Groq: текстовый OpenRouter не заменяет Whisper.
    """
    global _GROQ_NETWORK_BLOCKED_UNTIL
    timeout = kwargs.pop("_groq_timeout", GROQ_CALL_TIMEOUT)
    is_chat = "messages" in kwargs
    groq_error = None
    # Постнов Никита
    # При сетевом 401/403 не тратим время и запросы на тот же блокируемый маршрут.
    if not (is_chat and time.monotonic() < _GROQ_NETWORK_BLOCKED_UNTIL):
        try:
            return await asyncio.wait_for(
                GROQ_BREAKER.call(method, *args, **kwargs), timeout=timeout)
        except Exception as exc:
            groq_error = exc
            if not is_chat:
                raise
            if _http_error_status(exc) in (401, 403):
                _GROQ_NETWORK_BLOCKED_UNTIL = time.monotonic() + 1800.0
            log.warning("groq unavailable for text (%s), trying OpenRouter",
                        type(exc).__name__)
    try:
        return await asyncio.wait_for(
            _openrouter_chat(messages=kwargs.get("messages"),
                             temperature=kwargs.get("temperature"),
                             max_tokens=kwargs.get("max_tokens"),
                             timeout=65.0), timeout=70.0)
    except Exception as exc:
        log.warning("AI failover exhausted: %s", type(exc).__name__)
        raise RuntimeError(
            "ИИ временно недоступен: Groq и резервные бесплатные модели не ответили. "
            "Повтори запрос позднее."
        ) from exc


STABILITY_BREAKER = CircuitBreaker(name="stability", failure_threshold=3, recovery_timeout=600)


def get_breaker_status() -> dict:
    """Для /admin — статус всех breaker-ов."""
    return {
        "groq": {
            "state": GROQ_BREAKER.state,
            "failures": GROQ_BREAKER.failures,
            "opened_at": GROQ_BREAKER.opened_at,
        },
        "stability": {
            "state": STABILITY_BREAKER.state,
            "failures": STABILITY_BREAKER.failures,
            "opened_at": STABILITY_BREAKER.opened_at,
        },
    }
