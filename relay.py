from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Final, Optional

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.functions.messages import GetForumTopicsByIDRequest

from config import (
    BASE_DIR, STATUS_CHAT_ID_FILE, STATUS_TOPIC_ID_FILE,
    _read_optional_int_file, _startup_messages_enabled,
)

# ═════════════════════════════════════════════
#  PART 2 — relay_meetings (Telethon userbot)
# ═════════════════════════════════════════════

# ---------------------------------------------------------------------------
# Relay: Paths
# ---------------------------------------------------------------------------
RELAY_LISTEN_DIR: Final[Path] = BASE_DIR / "Listen"
RELAY_SESSION: Final[str] = str(RELAY_LISTEN_DIR / "Listen_session")
RELAY_LOG_FILE: Final[Path] = RELAY_LISTEN_DIR / "relay.log"

CONFIG_API_ID_FILE: Final[Path] = BASE_DIR / "tg_api_id.txt"
CONFIG_API_HASH_FILE: Final[Path] = BASE_DIR / "tg_api_hash.txt"
CONFIG_SOURCE_CHAT_ID_FILE: Final[Path] = BASE_DIR / "source_chat_id.txt"
CONFIG_DEST_CHAT_ID_FILE: Final[Path] = BASE_DIR / "dest_chat_id.txt"
CONFIG_DEST_TOPIC_ID_FILE: Final[Path] = BASE_DIR / "dest_topic_id.txt"
CONFIG_BOT_TOKEN_FILE: Final[Path] = BASE_DIR / "bot_token.txt"
CONFIG_ZOOM_LINK_FILE: Final[Path] = BASE_DIR / "meet_url.txt"

RELAY_KEYWORDS_RE: Final[re.Pattern[str]] = re.compile(
    r"(?iu)"
    r"(?=.*\bв\b)"
    r"(?=.*\b(?:"
    r"(?:созвон|созван|звон|встреч|зум|план[её]рк)\w*"
    r"|колл"
    r"|call|meet|meeting|zoom"
    r")\b)"
)

_RELAY_BOT_API_MAX_RETRIES: Final[int] = 3
_RELAY_BOT_API_RETRY_BASE_DELAY: Final[float] = 1.0

relay_log = logging.getLogger("relay")


@dataclass(frozen=True, slots=True)
class RelayConfig:

    api_id: int
    api_hash: str
    source_chat_id: int
    dest_chat_id: int
    dest_topic_id: int | None
    bot_token: str
    zoom_link: str | None

    @classmethod
    def load(cls) -> RelayConfig:
        _relay_ensure_required_files_exist()
        return cls(
            api_id=_relay_read_required_int(CONFIG_API_ID_FILE, "TG_API_ID"),
            api_hash=_relay_read_required_text(CONFIG_API_HASH_FILE, "TG_API_HASH"),
            source_chat_id=_relay_read_required_chat_id(CONFIG_SOURCE_CHAT_ID_FILE, "TG_SOURCE_CHAT_ID"),
            dest_chat_id=_relay_read_required_chat_id(CONFIG_DEST_CHAT_ID_FILE, "TG_DEST_CHAT_ID"),
            dest_topic_id=_relay_read_optional_int(CONFIG_DEST_TOPIC_ID_FILE),
            bot_token=_relay_read_required_text(CONFIG_BOT_TOKEN_FILE, "TG_BOT_TOKEN"),
            zoom_link=_relay_read_optional_text(CONFIG_ZOOM_LINK_FILE),
        )


# ---------------------------------------------------------------------------
# Relay: File helpers
# ---------------------------------------------------------------------------
def _relay_read_text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as e:
        raise FileNotFoundError(str(path)) from e


def _relay_read_required_text(path: Path, label: str) -> str:
    raw = _relay_read_text_file(path)
    if not raw:
        raise ValueError(f"Файл пустой: {path} ({label})")
    return raw


def _relay_read_required_int(path: Path, label: str) -> int:
    raw = _relay_read_required_text(path, label)
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(
            f"Ожидалось целое число в {path} ({label}), получено: {raw!r}"
        ) from e


def _relay_parse_chat_id(raw: str) -> int:
    s = raw.strip()
    if not s:
        raise ValueError("chat_id")
    m = re.search(r"-100\d{5,}", s)
    if m:
        return int(m.group(0))
    m = re.search(r"\b-?\d{5,}\b", s)
    if m:
        return int(m.group(0))
    raise ValueError(f"Не удалось распарсить chat_id из: {raw!r}")


def _relay_read_required_chat_id(path: Path, label: str) -> int:
    raw = _relay_read_required_text(path, label)
    try:
        return _relay_parse_chat_id(raw)
    except ValueError as e:
        raise ValueError(f"Некорректный {label} в {path}: {raw!r}") from e


def _relay_read_optional_text(path: Path) -> str | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return raw or None


def _relay_read_optional_int(path: Path) -> int | None:
    raw = _relay_read_optional_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(
            f"Ожидалось целое число в {path}, получено: {raw!r}"
        ) from e


def _relay_ensure_required_files_exist() -> None:
    required = [
        CONFIG_API_ID_FILE,
        CONFIG_API_HASH_FILE,
        CONFIG_SOURCE_CHAT_ID_FILE,
        CONFIG_DEST_CHAT_ID_FILE,
        CONFIG_DEST_TOPIC_ID_FILE,
        CONFIG_BOT_TOKEN_FILE,
    ]
    missing = [p for p in required if not p.exists()]
    if not missing:
        return
    names = ", ".join(p.name for p in missing)
    raise SystemExit(
        "Не найдены обязательные конфигурационные файлы в папке Data рядом со скриптом: "
        f"{names}. Создайте их в Data/ и заполните значениями."
    )


def _relay_can_load_config() -> bool:
    required = [
        CONFIG_API_ID_FILE,
        CONFIG_API_HASH_FILE,
        CONFIG_SOURCE_CHAT_ID_FILE,
        CONFIG_DEST_CHAT_ID_FILE,
        CONFIG_DEST_TOPIC_ID_FILE,
        CONFIG_BOT_TOKEN_FILE,
    ]
    return all(p.exists() for p in required)

class _RelayDeduplicatedSet:
    __slots__ = ("_deque", "_set")

    def __init__(self, maxlen: int = 500) -> None:
        self._deque: deque[int] = deque(maxlen=maxlen)
        self._set: set[int] = set()

    def add_if_new(self, value: int) -> bool:
        if value in self._set:
            return False
        self._deque.append(value)
        self._set.add(value)
        if len(self._set) > len(self._deque):
            self._set = set(self._deque)
        return True


_relay_keyword_seen = _RelayDeduplicatedSet()
_relay_reply_seen = _RelayDeduplicatedSet()

# selected messages: source_msg_id -> (author_id, preview, dest_msg_id)
_relay_selected: dict[int, tuple[int, str, int]] = {}
_relay_selected_order: deque[int] = deque(maxlen=500)


def relay_remember_selected(
    source_msg_id: int, author_id: int, preview: str, dest_msg_id: int
) -> None:
    _relay_selected[source_msg_id] = (author_id, preview[:300], dest_msg_id)
    _relay_selected_order.append(source_msg_id)
    if len(_relay_selected) > len(_relay_selected_order) + 10:
        alive = set(_relay_selected_order)
        for k in list(_relay_selected):
            if k not in alive:
                del _relay_selected[k]


# ---------------------------------------------------------------------------
# Relay: Bot API (sync HTTP wrapped in asyncio.to_thread + retry)
# ---------------------------------------------------------------------------
class RelayBotApiError(RuntimeError):
    pass


def _relay_bot_api_request(token: str, method: str, payload: dict[str, str]) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RelayBotApiError(body or f"HTTPError {e.code}: {e.reason}") from e
    except urllib.error.URLError as e:
        raise RelayBotApiError(f"URLError: {e}") from e

    try:
        parsed: dict[str, Any] = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RelayBotApiError(f"Non-JSON response: {raw!r}") from e

    if not isinstance(parsed, dict) or not parsed.get("ok"):
        raise RelayBotApiError(raw)
    return parsed


async def relay_bot_send_message(
    token: str,
    chat_id: int,
    text: str,
    thread_id: int | None,
    reply_to_message_id: int | None,
) -> int:
    if not token:
        raise RelayBotApiError("bot_token is empty")

    payload: dict[str, str] = {
        "chat_id": str(chat_id),
        "text": text,
        "disable_web_page_preview": "true",
    }
    if thread_id is not None:
        payload["message_thread_id"] = str(thread_id)
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = str(reply_to_message_id)
        payload["allow_sending_without_reply"] = "true"

    last_err: Exception | None = None
    for attempt in range(_RELAY_BOT_API_MAX_RETRIES):
        try:
            resp = await asyncio.to_thread(_relay_bot_api_request, token, "sendMessage", payload)
        except RelayBotApiError:
            raise
        except Exception as e:
            last_err = e
            delay = _RELAY_BOT_API_RETRY_BASE_DELAY * (2 ** attempt)
            relay_log.warning("Bot API transient error (attempt %d/%d): %s — retrying in %.1fs",
                        attempt + 1, _RELAY_BOT_API_MAX_RETRIES, e, delay)
            await asyncio.sleep(delay)
            continue

        message_id = resp.get("result", {}).get("message_id")
        if not isinstance(message_id, int):
            raise RelayBotApiError(f"Unexpected Bot API response: {resp}")
        return message_id

    raise RelayBotApiError(f"All {_RELAY_BOT_API_MAX_RETRIES} retries failed: {last_err}")


async def relay_safe_bot_send(
    token: str,
    dest_chat: int,
    text: str,
    thread_id: int | None,
    reply_to_message_id: int | None,
) -> int | None:
    try:
        return await relay_bot_send_message(token, dest_chat, text, thread_id, reply_to_message_id)
    except RelayBotApiError as e:
        relay_log.error("BotApiError: %s", e)
        return None


# ---------------------------------------------------------------------------
# Relay: Helpers
# ---------------------------------------------------------------------------
def _relay_as_channel_chat_id(raw_id: int) -> int:
    s = str(raw_id)
    if s.startswith("-100"):
        return raw_id
    return int(f"-100{abs(raw_id)}")


def _relay_format_listening_stop_message(
    *,
    me_username: str | None,
    me_id: int,
    reason: str,
    dest_chat_id: int,
    dest_chat_title: str | None,
    dest_topic_id: int | None,
    dest_topic_title: str | None,
) -> str:
    username_part = f"@{me_username}" if me_username else "<no_username>"
    safe_reason = (reason or "<unknown>").strip()
    if len(safe_reason) > 400:
        safe_reason = safe_reason[:400] + "…"

    dest_group_part = dest_chat_title or "<не удалось определить>"
    if dest_topic_id is None:
        destination_part = (
            f"Назначение: {dest_group_part} (chat_id={dest_chat_id}), "
            "тема: <общий чат>"
        )
    else:
        topic_part = dest_topic_title or "<не удалось определить>"
        destination_part = (
            f"Назначение: {dest_group_part} (chat_id={dest_chat_id}), "
            f"тема: {topic_part} (topic_id={dest_topic_id})"
        )

    return (
        "🛑 Скрипт остановлен\n"
        f"Аккаунт: {username_part} (id={me_id})\n"
        f"Причина: {safe_reason}\n"
        f"{destination_part}"
    )


def _relay_format_listening_start_message(
    *,
    me_username: str | None,
    me_id: int,
    source_raw_id: int,
    source_resolved_id: int | None,
    source_title: str,
    source_kind: str,
    dest_chat_id: int,
    dest_chat_title: str | None,
    dest_topic_id: int | None,
    dest_topic_title: str | None,
) -> str:
    username_part = f"@{me_username}" if me_username else "<no_username>"
    resolved_part = str(source_resolved_id) if source_resolved_id is not None else "<unknown>"

    dest_group_part = dest_chat_title or "<не удалось определить>"
    if dest_topic_id is None:
        destination_part = (
            f"Назначение: {dest_group_part} (chat_id={dest_chat_id}), "
            "тема: <общий чат>"
        )
    else:
        topic_part = dest_topic_title or "<не удалось определить>"
        destination_part = (
            f"Назначение: {dest_group_part} (chat_id={dest_chat_id}), "
            f"тема: {topic_part} (topic_id={dest_topic_id})"
        )

    return (
        "✅ Скрипт запущен\n"
        f"Аккаунт: {username_part} (id={me_id})\n"
        f"Слушаю: {source_title}\n"
        f"Источник: raw_id={source_raw_id}, resolved_id={resolved_part}, type={source_kind}\n"
        f"{destination_part}"
    )


async def relay_resolve_source_entity(client: TelegramClient, raw_id: int) -> Any:
    try:
        return await client.get_entity(raw_id)
    except ValueError:
        pass
    try:
        return await client.get_entity(_relay_as_channel_chat_id(raw_id))
    except ValueError:
        pass
    dialogs = await client.get_dialogs(limit=200)
    for d in dialogs:
        ent = d.entity
        ent_id = getattr(ent, "id", None)
        if ent_id == raw_id or ent_id == abs(raw_id):
            return ent
    raise ValueError(
        f"source_chat_id={raw_id} не удалось резолвить как entity. "
        f"Укажи -100... для канала/группы или username (например, @name), "
        f"либо убедись, что у аккаунта есть диалог/доступ."
    )


async def relay_resolve_dest_titles(
    client: TelegramClient,
    dest_chat_id: int,
    dest_topic_id: int | None,
) -> tuple[str | None, str | None]:
    dest_entity: Any = None
    dest_chat_title: str | None = None
    dest_topic_title: str | None = None

    try:
        dest_entity = await relay_resolve_source_entity(client, dest_chat_id)
        dest_chat_title = (
            getattr(dest_entity, "title", None)
            or getattr(dest_entity, "username", None)
            or str(getattr(dest_entity, "id", dest_chat_id))
        )
    except Exception as e:
        relay_log.warning("Failed to resolve destination chat title: %s", e)

    if dest_topic_id is None or dest_entity is None:
        return dest_chat_title, dest_topic_title

    try:
        forum_topics = await client(
            GetForumTopicsByIDRequest(
                peer=dest_entity,
                topics=[int(dest_topic_id)],
            )
        )
        topics = getattr(forum_topics, "topics", None) or []
        if topics:
            topic = topics[0]
            dest_topic_title = (
                getattr(topic, "title", None)
                or getattr(topic, "name", None)
            )
    except Exception as e:
        relay_log.warning(
            "Failed to resolve destination topic title | chat_id=%s | topic_id=%s | err=%s",
            dest_chat_id,
            dest_topic_id,
            e,
        )

    return dest_chat_title, dest_topic_title


async def _relay_send_with_topic_fallback(
    token: str,
    dest_chat_id: int,
    text: str,
    dest_topic_id: int | None,
    reply_to_message_id: int | None = None,
) -> int | None:
    sent = await relay_safe_bot_send(token, dest_chat_id, text, dest_topic_id, reply_to_message_id)
    if sent is None and dest_topic_id is not None:
        sent = await relay_safe_bot_send(
            token,
            dest_chat_id,
            text + "\n⚠️ Не удалось отправить в topic, отправил в общий чат.",
            None,
            reply_to_message_id,
        )
    return sent

async def relay_main(
    cfg: RelayConfig,
    stop_event: asyncio.Event,
    relay_status: dict[str, Any],
) -> None:
    """Run the relay_meetings Telethon client until stop_event is set."""
    RELAY_LISTEN_DIR.mkdir(parents=True, exist_ok=True)

    relay_status.update(
        {
            "configured": True,
            "running": False,
            "source_chat_id": int(cfg.source_chat_id),
            "source_title": None,
            "source_resolved_id": None,
            "dest_chat_id": int(cfg.dest_chat_id),
            "dest_chat_title": None,
            "dest_topic_id": cfg.dest_topic_id,
            "dest_topic_title": None,
            "account_id": None,
            "account_username": None,
            "last_error": None,
        }
    )

    client = TelegramClient(
        RELAY_SESSION,
        cfg.api_id,
        cfg.api_hash,
        device_model="Relay_meetings",
        system_version="Windows",
        app_version="1.0",
        lang_code="ru",
        system_lang_code="ru",
    )
    await client.start()

    me = await client.get_me()
    relay_log.info("Relay running. Logged in as: %s (%s)", me.username, me.id)

    src = await relay_resolve_source_entity(client, cfg.source_chat_id)
    src_title = (
        getattr(src, "title", None)
        or getattr(src, "username", None)
        or str(getattr(src, "id", cfg.source_chat_id))
    )
    src_kind = src.__class__.__name__
    relay_log.info(
        "Listening chat: %s | raw_id=%s | resolved=%s | type=%s",
        src_title, cfg.source_chat_id, getattr(src, "id", None), src_kind,
    )

    dest_chat_title, dest_topic_title = await relay_resolve_dest_titles(
        client,
        int(cfg.dest_chat_id),
        cfg.dest_topic_id,
    )

    relay_status.update(
        {
            "running": True,
            "source_title": str(src_title),
            "source_resolved_id": getattr(src, "id", None),
            "dest_chat_title": dest_chat_title,
            "dest_topic_title": dest_topic_title,
            "account_id": int(me.id),
            "account_username": getattr(me, "username", None),
            "last_error": None,
        }
    )

    if _startup_messages_enabled():
        start_text = _relay_format_listening_start_message(
            me_username=getattr(me, "username", None),
            me_id=int(me.id),
            source_raw_id=int(cfg.source_chat_id),
            source_resolved_id=getattr(src, "id", None),
            source_title=str(src_title),
            source_kind=str(src_kind),
            dest_chat_id=int(cfg.dest_chat_id),
            dest_chat_title=dest_chat_title,
            dest_topic_id=cfg.dest_topic_id,
            dest_topic_title=dest_topic_title,
        )
        await _relay_send_with_topic_fallback(
            cfg.bot_token,
            cfg.dest_chat_id,
            start_text,
            cfg.dest_topic_id,
        )
    else:
        relay_log.info("relay startup status disabled -> skip")

    # -- Event handlers --
    @client.on(events.NewMessage(chats=src))
    async def on_new_message(event: events.NewMessage.Event) -> None:
        msg = event.message
        text = ((msg.message or "") if msg else "").strip()
        if not text:
            return
        if not RELAY_KEYWORDS_RE.search(text):
            return
        if not _relay_keyword_seen.add_if_new(msg.id):
            return

        out = f"🔔{text}"
        dest_message_id = await relay_safe_bot_send(
            cfg.bot_token, cfg.dest_chat_id, out,
            thread_id=cfg.dest_topic_id, reply_to_message_id=None,
        )
        if dest_message_id is None:
            return

        if cfg.zoom_link:
            await relay_safe_bot_send(
                cfg.bot_token, cfg.dest_chat_id, cfg.zoom_link,
                thread_id=cfg.dest_topic_id, reply_to_message_id=None,
            )

        if msg.sender_id:
            relay_remember_selected(msg.id, int(msg.sender_id), text, int(dest_message_id))

        relay_log.info(
            "Forwarded msg_id=%s -> dest_msg_id=%s | dest_chat_id=%s | dest_topic_id=%s (bot)%s",
            msg.id, dest_message_id, cfg.dest_chat_id, cfg.dest_topic_id,
            " + meet_url sent" if cfg.zoom_link else "",
        )

    @client.on(events.NewMessage(chats=src))
    async def on_reply_from_author(event: events.NewMessage.Event) -> None:
        msg = event.message
        if not msg or not msg.is_reply:
            return

        replied_id: int | None = None
        try:
            if msg.reply_to:
                replied_id = msg.reply_to.reply_to_msg_id
        except Exception:
            replied_id = None

        if replied_id is None:
            replied_id = getattr(msg, "reply_to_msg_id", None)

        if not replied_id:
            return
        if replied_id not in _relay_selected:
            return

        author_id, preview, dest_msg_id = _relay_selected[replied_id]
        if not msg.sender_id or int(msg.sender_id) != int(author_id):
            return
        if not _relay_reply_seen.add_if_new(msg.id):
            return

        source_text = (preview or "").strip()
        reply_text = (msg.message or "").strip()

        if not source_text:
            source_text = "<<без текста>>"

        if reply_text:
            out = f"↩️ В ответ на:\n{source_text}\n\n{reply_text}"
        else:
            out = f"↩️ В ответ на:\n{source_text}"

        sent_id = await relay_safe_bot_send(
            cfg.bot_token,
            cfg.dest_chat_id,
            out,
            thread_id=cfg.dest_topic_id,
            reply_to_message_id=dest_msg_id,
        )
        if sent_id is None:
            return

        relay_log.info(
            "Replied in DEST: source_reply_msg_id=%s -> dest_msg_id=%s (bot reply to dest_msg_id=%s)",
            msg.id,
            sent_id,
            dest_msg_id,
        )

    relay_log.info("Relay listening source_chat_id=%s ...", cfg.source_chat_id)

    # -- Run until disconnected or signal --
    stop_reason = "disconnected"
    try:
        run_task = asyncio.create_task(client.run_until_disconnected())
        stop_task = asyncio.create_task(stop_event.wait())
        done, pending = await asyncio.wait(
            {run_task, stop_task}, return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        if stop_task in done:
            stop_reason = "signal (graceful shutdown)"
        else:
            exc = run_task.exception() if not run_task.cancelled() else None
            if exc:
                stop_reason = f"{type(exc).__name__}: {exc}"
    except asyncio.CancelledError:
        stop_reason = "cancelled"
        raise
    except Exception as e:
        stop_reason = f"{type(e).__name__}: {e}"
        raise
    finally:
        relay_status["running"] = False
        relay_status["last_error"] = stop_reason

        stop_text = _relay_format_listening_stop_message(
            me_username=getattr(me, "username", None),
            me_id=int(me.id),
            reason=stop_reason,
            dest_chat_id=int(cfg.dest_chat_id),
            dest_chat_title=dest_chat_title,
            dest_topic_id=103,
            dest_topic_title=None,
        )
        try:
            await asyncio.shield(
                _relay_send_with_topic_fallback(
                    cfg.bot_token, cfg.dest_chat_id, stop_text, 103,
                )
            )
        except Exception as e:
            relay_log.error("Failed to send shutdown message: %s", e)

        with contextlib.suppress(Exception):
            await client.disconnect()

