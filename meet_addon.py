"""
meet_addon.py — именованные ссылки на встречи с инлайн-кнопками.

/meet            — ссылка по умолчанию (default)
/meet work       — именованная ссылка "work"
/meet_list       — список всех встреч
/meet_set <url>           — задать/изменить default
/meet_set work <url>      — задать/изменить именованную
/meet_del                 — удалить default
/meet_del work            — удалить именованную

Хранение: Data/meet_urls.json = {"default": "...", "work": "..."}.
Синхронизирует default в meet_url.txt и bot_data["meet_url"] (обратная совместимость).
"""
from __future__ import annotations
import re
import json
import logging
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, CommandHandler, CallbackQueryHandler
from config import BASE_DIR

log = logging.getLogger(__name__)
_MEET_JSON = BASE_DIR / "meet_urls.json"
_MEET_TXT = BASE_DIR / "meet_url.txt"


def _meet_load() -> dict:
    """Загрузить словарь {имя: url}. Миграция из meet_url.txt в default."""
    try:
        d = json.loads(_MEET_JSON.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return {str(k): str(v) for k, v in d.items() if v}
    except Exception:
        pass
    try:
        u = _MEET_TXT.read_text(encoding="utf-8").strip()
        if u:
            return {"default": u}
    except Exception:
        pass
    return {}


def _meet_save(d: dict, app=None) -> None:
    _MEET_JSON.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        _MEET_TXT.write_text(d.get("default", ""), encoding="utf-8")
    except Exception:
        pass
    if app is not None:
        app.bot_data["meet_url"] = d.get("default", "")


def _meet_kb(name: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Копировать", callback_data=f"meet:copy:{name}"),
         InlineKeyboardButton("🗑 Удалить", callback_data=f"meet:del:{name}")],
        [InlineKeyboardButton("✏️ Изменить", callback_data=f"meet:edit:{name}")],
    ])


async def cmd_meet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message or update.effective_message
    parts = (msg.text or "").split()
    name = parts[1].strip().lower() if len(parts) > 1 else "default"
    meetings = _meet_load()
    url = meetings.get(name)
    if not url:
        if name == "default" and meetings:
            await cmd_meet_list(update, context)
            return
        hint = "/meet_set <url>" if name == "default" else f"/meet_set {name} <url>"
        await msg.reply_text(f"Встреча «{name}» не задана.\nЗадать: {hint}")
        return
    label = "" if name == "default" else f" «{name}»"
    await msg.reply_text(f"🔗 Встреча{label}:\n{url}", reply_markup=_meet_kb(name))


async def cmd_meet_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message or update.effective_message
    meetings = _meet_load()
    if not meetings:
        await msg.reply_text("Встреч не задано.\nЗадать: /meet_set <url>")
        return
    lines = ["🔗 <b>Сохранённые встречи:</b>", ""]
    for nm, url in meetings.items():
        lines.append(f"• <b>{nm}</b>: {url}")
    lines.append("")
    lines.append("Открыть: /meet [имя]")
    await msg.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_meet_set(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message or update.effective_message
    args = (msg.text or "").split()[1:]
    if not args:
        await msg.reply_text(
            "Использование:\n"
            "/meet_set <url> — задать default\n"
            "/meet_set work <url> — задать именованную")
        return
    if args[0].lower().startswith("http"):
        name, url = "default", args[0]
    elif len(args) >= 2:
        name, url = args[0].lower(), args[1]
    else:
        await msg.reply_text("Укажи ссылку: /meet_set " + args[0] + " <url>")
        return
    if not re.match(r"^https?://", url, re.IGNORECASE):
        await msg.reply_text("Ссылка должна начинаться с http:// или https://")
        return
    meetings = _meet_load()
    meetings[name] = url
    _meet_save(meetings, context.application)
    label = "" if name == "default" else f" «{name}»"
    await msg.reply_text(f"✅ Встреча{label} сохранена:\n{url}", reply_markup=_meet_kb(name))


async def cmd_meet_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message or update.effective_message
    parts = (msg.text or "").split()
    name = parts[1].strip().lower() if len(parts) > 1 else "default"
    meetings = _meet_load()
    if name not in meetings:
        await msg.reply_text(f"Встреча «{name}» не найдена.")
        return
    meetings.pop(name, None)
    _meet_save(meetings, context.application)
    await msg.reply_text(f"🗑 Встреча «{name}» удалена.")


async def cmd_meet_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data or ""
    try:
        _, action, name = data.split(":", 2)
    except ValueError:
        await query.answer()
        return
    meetings = _meet_load()
    if action == "copy":
        url = meetings.get(name, "")
        await query.answer()
        if url:
            await query.message.reply_text(f"<code>{url}</code>", parse_mode="HTML")
    elif action == "del":
        meetings.pop(name, None)
        _meet_save(meetings, context.application)
        await query.answer("Удалено")
        await query.edit_message_text(f"🗑 Встреча «{name}» удалена.")
    elif action == "edit":
        url = meetings.get(name, "")
        tmpl = f"/meet_set {url}" if name == "default" else f"/meet_set {name} {url}"
        await query.answer()
        await query.message.reply_text(
            "Чтобы изменить — отредактируй и отправь:\n"
            f"<code>{tmpl}</code>", parse_mode="HTML")
    else:
        await query.answer()


def register(app) -> None:
    app.add_handler(CommandHandler("meet", cmd_meet))
    app.add_handler(CommandHandler("meet_list", cmd_meet_list))
    app.add_handler(CommandHandler("meet_set", cmd_meet_set))
    app.add_handler(CommandHandler("meet_del", cmd_meet_del))
    app.add_handler(CallbackQueryHandler(cmd_meet_cb, pattern=r"^meet:"), group=-1)
