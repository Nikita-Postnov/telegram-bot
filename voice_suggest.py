"""voice_suggest: suggest-режим голоса + toggle /voicemode."""
import logging
from pathlib import Path
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from groq import AsyncGroq
from config import is_allowed
from net_utils import groq_call
import voice_suggest_core as core

log = logging.getLogger(__name__)
_MODE_FILE = Path("/root/telegram_bot/Data/voice_mode.txt")
_VALID = ("suggest", "auto")
_R_SUG = "📝 Режим голоса: черновики (suggest). Голос → AI предлагает команды для копирования."
_R_AUT = "⚡ Режим голоса: авто (auto). Голос сразу исполняется."


def voice_mode(context):
    m = context.bot_data.get("voice_mode")
    if m in _VALID:
        return m
    try:
        m = _MODE_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        m = "suggest"
    if m not in _VALID:
        m = "suggest"
    context.bot_data["voice_mode"] = m
    return m


def _set_mode(context, mode):
    context.bot_data["voice_mode"] = mode
    try:
        _MODE_FILE.write_text(mode, encoding="utf-8")
    except Exception as e:
        log.warning("voice_mode persist failed: {!r}".format(e))


async def _key():
    try:
        return open("/root/telegram_bot/Data/groq_key.txt").read().strip()
    except Exception:
        return None


async def handle_suggest(update, context, text):
    key = await _key()
    drafts = []
    if key:
        try:
            client = AsyncGroq(api_key=key, timeout=20.0)
            resp = await groq_call(
                client.chat.completions.create,
                model="llama-3.3-70b-versatile",
                messages=core.build_messages(text),
                max_tokens=300, temperature=0.2)
            drafts = core.parse_drafts(resp.choices[0].message.content)
        except Exception as e:
            log.warning("voice suggest groq: {!r}".format(e))
    await update.message.reply_text(core.render(text, drafts), parse_mode="HTML")


async def cmd_voicemode(update, context):
    uid = update.effective_user.id
    if not is_allowed(uid, context.bot_data):
        return
    arg = (context.args[0].lower() if context.args else "").strip()
    cur = voice_mode(context)
    new = arg if arg in _VALID else ("auto" if cur == "suggest" else "suggest")
    _set_mode(context, new)
    await update.message.reply_text(_R_SUG if new == "suggest" else _R_AUT)


def register(app):
    app.add_handler(CommandHandler("voicemode", cmd_voicemode))
    log.info("voice_suggest | registered: /voicemode")
