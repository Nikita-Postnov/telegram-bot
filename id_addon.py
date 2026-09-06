"""
id_addon.py — команда /id: бот отвечает пользователю его Telegram ID.

Доступна ВСЕМ (без is_allowed) — это намеренно: команда нужна, чтобы человек
мог сам узнать свой user_id (например, чтобы ты добавил его в гостей дней
рождения). Безопасна: показывает только собственный ID отправителя, который
он и так может получить через @userinfobot. Чужих данных не раскрывает.
"""
from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

log = logging.getLogger("id_addon")


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/id — показать пользователю его Telegram ID (и chat_id, если это группа)."""
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if user is None or msg is None:
        return

    lines = [f"🆔 Ваш Telegram ID: `{user.id}`"]
    # В группе полезно показать и chat_id (для настройки напоминаний в этот чат)
    if chat is not None and chat.id != user.id:
        lines.append(f"💬 ID этого чата: `{chat.id}`")
        thread_id = getattr(msg, "message_thread_id", None)
        if thread_id is not None:
            lines.append(f"🧵 ID темы: `{thread_id}`")

    await msg.reply_text("\n".join(lines), parse_mode="Markdown")
    log.info("id requested by user=%s chat=%s", user.id,
             getattr(chat, "id", None))
    # Уведомить owner (кто запросил id) — в личку с ботом.
    _OWNER = 507121583
    if user.id != _OWNER:
        try:
            import html as _html
            _uname = f"@{user.username}" if user.username else "без username"
            _name = " ".join(filter(None, [user.first_name, user.last_name])) or "?"
            await context.bot.send_message(
                chat_id=_OWNER,
                text=(f"👤 Пользователь запросил /id:\n"
                      f"Имя: {_html.escape(_name)}\n"
                      f"Username: {_html.escape(_uname)}\n"
                      f"ID: <code>{user.id}</code>"),
                parse_mode="HTML",
            )
        except Exception as _e:
            log.warning("notify owner about /id failed: %r", _e)


def register(app: Application) -> None:
    app.add_handler(CommandHandler("id", cmd_id))
    log.info("id_addon | registered: /id")
