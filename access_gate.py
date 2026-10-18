"""
access_gate.py — единый барьер доступа на входе бота (своя группа -50: раньше всех обработчиков, кроме пульса watchdog в -100).

Раньше каждый обработчик проверял доступ сам, и часть не проверяла вовсе
(/backup отдавал базы любому человеку в Telegram). Теперь:

  • посторонний (не владелец, не зарегистрированный пользователь) — дальше
    не проходит, кроме /id (только собственный ID); на /start получает короткий ответ;
  • «гость дней рождения» (bday_guests.txt) — только команды и кнопки ДР;
  • служебные команды и кнопки — только владельцу, даже зарегистрированным.

Проверки внутри обработчиков остаются как второй рубеж.
"""
from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ApplicationHandlerStop, ContextTypes, TypeHandler

from config import _OWNER_ID, is_allowed

log = logging.getLogger(__name__)

# Служебные команды: сервер, логи, бэкапы, общие (не персональные) настройки.
OWNER_ONLY_COMMANDS = frozenset({
    # данные и сервер
    "backup", "archive_now", "archive_restore", "archive_stats",
    "server", "log", "uptime", "stats", "doctor",
    "health", "health_on", "health_off", "health_when", "health_status",
    "admin", "tunnel", "gitpush", "diagnose", "smoke", "restart_tg",
    "smart_del", "smart_edit", "all_notes", "notes_renumber",
    # управление гостями ДР
    "add_guest", "del_guest", "guests", "birthday_test",
    # общие файлы настроек (одни на всех)
    "meet", "meet_list", "meet_set", "meet_del", "ping_meet",
    "macros", "macro_add", "macro_del", "macro_show",
    "route_alias_add", "route_alias_del", "route_aliases",
    "silent_add", "silent_del", "silent_list",
    "upd", "upd_templates", "upd_del_template", "upd_values",
    "word", "words", "words_del", "word_quiz",
})

GATE_GROUP = -50

OWNER_ONLY_CALLBACKS = ("meet:", "macro:", "upd_", "word_")

# Гость только для дней рождения (не зарегистрирован в users.json).
BDAY_GUEST_COMMANDS = frozenset({
    "start", "help", "birthday_add", "birthdays", "birthday_del", "birthday_edit", "birthday_remind",
})
BDAY_GUEST_CALLBACKS = ("bd_confirm:", "help_page:")


def _command_of(update: Update) -> str | None:
    m = update.effective_message
    text = getattr(m, "text", None) if m is not None and update.callback_query is None else None
    if not text or not text.startswith("/"):
        return None
    return text.split()[0][1:].split("@")[0].lower() or None


def _bday_guest(uid: int) -> bool:
    try:
        from birthday_addon import _bday_guests
        return uid in _bday_guests()
    except Exception:
        return False


def decide(update: Update, bot_data: dict) -> str:
    """'pass' | 'deny' | 'owner_only' | 'stranger' — без побочных эффектов (для тестов)."""
    u = update.effective_user
    if u is None:
        return "pass"          # служебные апдейты без пользователя
    uid = int(u.id)
    if uid == _OWNER_ID:
        return "pass"
    cmd = _command_of(update)
    # /id deliberately exposes only the sender's ID and notifies the owner.
    # Let its handler run for strangers and birthday guests as well.
    if cmd == "id":
        return "pass"
    cq = update.callback_query
    data = (cq.data or "") if cq is not None else ""
    if is_allowed(uid, bot_data):
        if cmd in OWNER_ONLY_COMMANDS or (cq is not None and data.startswith(OWNER_ONLY_CALLBACKS)):
            return "owner_only"
        return "pass"
    if _bday_guest(uid):
        if cmd in BDAY_GUEST_COMMANDS or (cq is not None and data.startswith(BDAY_GUEST_CALLBACKS)):
            return "pass"
        return "deny"
    return "stranger"


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Мост работает внутри основного барьера прав. Посторонние могут
    # передавать только обычные сообщения через строго заданную пару чатов,
    # а остальные обработчики NPCore для них остаются недоступны.
    import topic_bridge

    message = getattr(update, "message", None)
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id == topic_bridge.GUEST_CHAT or (
        message is not None
        and getattr(message, "chat_id", None) == topic_bridge.GUEST_CHAT
    ):
        if message is not None:
            await topic_bridge.relay(update, context)
        raise ApplicationHandlerStop

    if message is not None:
        await topic_bridge.relay(update, context)

    verdict = decide(update, context.application.bot_data)
    if verdict == "pass":
        return
    u = update.effective_user
    cq = update.callback_query
    log.info("access_gate %s uid=%s cmd=%s cb=%s", verdict, getattr(u, "id", None),
             _command_of(update), (cq.data if cq else None))
    try:
        if cq is not None:
            await cq.answer("🔒 Только для владельца" if verdict == "owner_only" else "🔒 Нет доступа",
                            show_alert=False)
        elif verdict == "owner_only":
            await update.effective_message.reply_text("🔒 Эта команда только для владельца бота.")
        elif verdict == "stranger" and _command_of(update) == "start" and update.effective_chat \
                and update.effective_chat.type == "private":
            await update.effective_message.reply_text(
                f"🔒 Это личный бот, доступа нет.\nВаш ID: {u.id} — его можно передать владельцу.")
        elif update.inline_query is not None:
            await update.inline_query.answer([], cache_time=0, is_personal=True)
    except Exception as e:  # ответ — вежливость, барьер срабатывает в любом случае
        log.debug("access_gate reply failed: %r", e)
    raise ApplicationHandlerStop


def register(app) -> None:
    # Отдельная группа: в одной группе PTB запускает только ПЕРВЫЙ подходящий
    # обработчик, а TypeHandler подходит ко всему — соседей бы «съел».
    app.add_handler(TypeHandler(Update, gate), group=GATE_GROUP)
