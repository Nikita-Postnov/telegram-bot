"""Зеркало карточек NPCore из единственного разрешённого топика.

Обычный мост не получает исходящие сообщения самого бота. Карточки
передаются отдельно, в текстовом виде без привилегированных кнопок.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import sqlite3
from pathlib import Path

from telegram.error import BadRequest

import config
from topic_bridge import GUEST_CHAT, MAIN_CHAT, MAIN_TOPIC

log = logging.getLogger(__name__)
_DATA_FILE = "topic_bridge_cards.sqlite3"


def card_text(text, markup):
    """Сохранить пункты списка, которые в оригинале находятся на кнопках."""
    items = []
    for row in getattr(markup, "inline_keyboard", ()) or ():
        for button in row:
            if str(getattr(button, "callback_data", "")).startswith("sh:d:"):
                items.append(html.escape(str(button.text), quote=False))
    if not items:
        return str(text)
    return str(text).rstrip() + "\n\n" + "\n".join(items)


def _location():
    return Path(config.BASE_DIR) / "Data" / _DATA_FILE


def _get(source_id, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path, timeout=10) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS bridge_cards ("
            "source_id INTEGER PRIMARY KEY, destination_id INTEGER NOT NULL, "
            "digest TEXT NOT NULL)"
        )
        row = conn.execute(
            "SELECT destination_id, digest FROM bridge_cards WHERE source_id=?",
            (source_id,),
        ).fetchone()
        return row


def _put(source_id, destination_id, digest, path):
    with sqlite3.connect(path, timeout=10) as conn:
        conn.execute(
            "INSERT INTO bridge_cards(source_id,destination_id,digest) VALUES(?,?,?) "
            "ON CONFLICT(source_id) DO UPDATE SET "
            "destination_id=excluded.destination_id,digest=excluded.digest",
            (source_id, destination_id, digest),
        )


async def mirror_card(bot, source_id, text, markup, *, db_path=None):
    """Отправить карточку один раз и обновлять её копию при редактировании."""
    if source_id is None:
        return
    try:
        source_id = int(source_id)
        body = card_text(text, markup)
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        path = Path(db_path) if db_path is not None else _location()
        old = await asyncio.to_thread(_get, source_id, path)
        if old and old[1] == digest:
            return
        if old:
            try:
                await bot.edit_message_text(
                    chat_id=GUEST_CHAT,
                    message_id=old[0],
                    text=body,
                    parse_mode="HTML",
                )
                await asyncio.to_thread(_put, source_id, old[0], digest, path)
                return
            except BadRequest as exc:
                msg = str(exc).lower()
                if "message is not modified" in msg:
                    await asyncio.to_thread(_put, source_id, old[0], digest, path)
                    return
                if not ("message to edit not found" in msg
                        or "message can't be edited" in msg
                        or "message_id_invalid" in msg):
                    raise
        sent = await bot.send_message(GUEST_CHAT, body, parse_mode="HTML")
        await asyncio.to_thread(_put, source_id, sent.message_id, digest, path)
    except Exception:
        # Отказ зеркала не должен блокировать основную карточку списка.
        log.exception("topic bridge: shared card mirror failed source=%s", source_id)
