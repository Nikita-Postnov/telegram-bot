"""
Голосовой реплай на напоминание: ответил голосом на сообщение бота с напоминанием —
бот распознаёт «сделано», «через час», «пауза» и т.д. и выполняет действие.
"""
import re
import logging
from telegram import Update
from telegram.ext import ContextTypes

log = logging.getLogger(__name__)

# Паттерны намерений
_RE_DEL = re.compile(
    r"\b(сделано|сделал|готов[оаы]?|выполн[ея]н[оа]?|выполнил[а]?|удал[иь]|убер[иь]|сними|закрой|закрыт[оа]?)\b",
    re.IGNORECASE
)
_RE_PAUSE = re.compile(r"\bпауз[ауы]?\b", re.IGNORECASE)
_RE_RESUME = re.compile(r"\bвозобнов[иь]?|продолж[иь]\b", re.IGNORECASE)

_RE_SNOOZE_MIN = re.compile(
    r"\bчерез\s+(\d{1,3})\s*(?:мин|минут)",
    re.IGNORECASE
)
_RE_SNOOZE_HOUR = re.compile(
    r"\bчерез\s+(\d{1,2})\s*(?:час|часа|часов)",
    re.IGNORECASE
)
_RE_SNOOZE_HOUR_ONE = re.compile(
    r"\b(?:через\s+час|на\s+час|отлож\w*\s+на\s+час)\b",
    re.IGNORECASE
)
_RE_SNOOZE_HALF = re.compile(
    r"\b(?:через\s+полчаса|на\s+полчаса|через\s+30\s*мин|на\s+30\s*мин)\b",
    re.IGNORECASE
)


def _extract_rem_id(msg) -> int | None:
    """Извлекает ID из callback_data кнопок или из текста 'ID: N'."""
    if msg is None:
        return None
    # 1) callback_data кнопок
    rm = getattr(msg, "reply_markup", None)
    if rm and rm.inline_keyboard:
        for row in rm.inline_keyboard:
            for btn in row:
                cd = getattr(btn, "callback_data", None) or ""
                m = re.match(r"^(?:del|snooze|shift|pause|resume|edit|hide_confirm):(\d+)", cd)
                if m:
                    return int(m.group(1))
    # 2) "ID: N" в тексте/caption
    text = msg.text or getattr(msg, "caption", "") or ""
    m = re.search(r"ID:\s*(\d+)", text)
    if m:
        return int(m.group(1))
    return None


def _parse_snooze_seconds(text: str) -> int | None:
    """Возвращает snooze в секундах или None."""
    if _RE_SNOOZE_HALF.search(text):
        return 1800
    m = _RE_SNOOZE_HOUR.search(text)
    if m:
        return int(m.group(1)) * 3600
    if _RE_SNOOZE_HOUR_ONE.search(text):
        return 3600
    m = _RE_SNOOZE_MIN.search(text)
    if m:
        return int(m.group(1)) * 60
    return None


def _fmt_delta(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600}ч"
    if seconds >= 3600:
        h, m = seconds // 3600, (seconds % 3600) // 60
        return f"{h}ч {m}м"
    return f"{seconds // 60}м"


async def try_rem_reply_voice(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
    """Если update — reply на сообщение бота с напоминанием, выполнить голосовое действие."""
    msg = update.message
    if not msg or not msg.reply_to_message:
        return False
    bot_msg = msg.reply_to_message
    if not (bot_msg.from_user and bot_msg.from_user.is_bot):
        return False
    rem_id = _extract_rem_id(bot_msg)
    if rem_id is None:
        return False

    chat_id = update.effective_chat.id
    user_id = update.effective_user.id

    import db

    # 1) Snooze — приоритет
    secs = _parse_snooze_seconds(text)
    if secs:
        ok = await db.snooze_by_id_for_user(chat_id, user_id, rem_id, secs)
        if ok:
            try:
                from config import wake_poller
                await wake_poller(context.application)
            except Exception:
                log.exception("wake_poller failed")
        label = _fmt_delta(secs)
        await msg.reply_text(
            f"⏰ Отложено +{label} (#{rem_id})" if ok
            else f"❌ Не удалось (#{rem_id})"
        )
        log.info("voice_reply: snooze id=%s delta=%s ok=%s", rem_id, secs, ok)
        return True

    # 2) Delete (сделано/удали)
    if _RE_DEL.search(text):
        rem_before = None
        try:
            rem_before = await db.get_by_id(rem_id)
        except Exception:
            pass
        ok = await db.disable_by_id_for_user(chat_id, user_id, rem_id)
        if ok:
            try:
                from config import wake_poller
                await wake_poller(context.application)
            except Exception:
                pass
            try:
                import undo_addon
                _desc = f"#{rem_id}: {rem_before.text[:50]}" if rem_before else f"#{rem_id}"
                undo_addon.record(user_id, "rem_delete", {"id": rem_id}, _desc)
            except Exception:
                pass
        await msg.reply_text(
            f"✅ Сделано (#{rem_id})" if ok
            else f"❌ Не найдено (#{rem_id})"
        )
        log.info("voice_reply: delete id=%s ok=%s", rem_id, ok)
        return True

    # 3) Pause / Resume — через существующие handlers
    if _RE_PAUSE.search(text):
        context.args = [str(rem_id)]
        from manage_handlers import cmd_pause
        await cmd_pause(update, context)
        log.info("voice_reply: pause id=%s", rem_id)
        return True
    if _RE_RESUME.search(text):
        context.args = [str(rem_id)]
        from manage_handlers import cmd_resume
        await cmd_resume(update, context)
        log.info("voice_reply: resume id=%s", rem_id)
        return True

    return False
