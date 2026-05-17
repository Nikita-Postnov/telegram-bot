"""
Голосовые макросы — одна фраза = набор команд.
Хранятся в /root/telegram_bot/Data/voice_macros.json
"""
import json
import logging
from pathlib import Path
from telegram import Update
from telegram.ext import ContextTypes, CommandHandler

log = logging.getLogger(__name__)
MACROS_PATH = Path("/root/telegram_bot/Data/voice_macros.json")

DEFAULT_MACROS = {
    "доброе утро": ["/today_plan", "/weather"],
    "конец дня": ["/list", "/digest"],
    "что по плану": ["/today_plan", "/week"],
    "статус": ["/server", "/stats"],
}

COMMAND_MAP = {
    "rem": ("bot", "cmd_rem"),
    "remind": ("remind_addon", "cmd_remind"),
    "note": ("notes_addon", "cmd_note"),
    "notes": ("notes_addon", "cmd_notes"),
    "digest": ("digest_addon", "cmd_digest"),
    "list": ("list_handlers", "cmd_list"),
    "list_all": ("list_handlers", "cmd_list_all"),
    "next": ("list_handlers", "cmd_next"),
    "today_plan": ("quick_addon", "cmd_today_plan"),
    "week": ("quick_addon", "cmd_week"),
    "todo": ("todo_addon", "cmd_todo"),
    "todo_add": ("todo_addon", "cmd_todo_add"),
    "weather": ("info_addon", "cmd_weather"),
    "rate": ("info_addon", "cmd_rate"),
    "exchange": ("info_addon", "cmd_exchange"),
    "server": ("system_addon", "cmd_server"),
    "stats": ("features_addon", "cmd_stats"),
    "backup": ("bot", "cmd_backup"),
    "birthdays": ("birthday_addon", "cmd_birthdays"),
    "search": ("smart_search_addon", "cmd_search"),
    "timer": ("features_addon", "cmd_timer"),
    "calc": ("features_addon", "cmd_calc"),
    "tts": ("tts_addon", "cmd_tts"),
    "gpt": ("gpt_addon", "cmd_gpt"),
    "code": ("code_addon", "cmd_code"),
    "translate": ("features_addon", "cmd_translate"),
}


def _load():
    if not MACROS_PATH.exists():
        try:
            MACROS_PATH.write_text(
                json.dumps(DEFAULT_MACROS, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
        return dict(DEFAULT_MACROS)
    try:
        return json.loads(MACROS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return dict(DEFAULT_MACROS)


def _save(macros):
    MACROS_PATH.write_text(
        json.dumps(macros, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def find_macro(text):
    """Возвращает (trigger, cmds) если text начинается с триггера, иначе None."""
    t = (text or "").strip().lower().rstrip(".!?")
    if not t:
        return None
    macros = _load()
    if t in macros:
        return (t, macros[t])
    matches = []
    for trigger, cmds in macros.items():
        tl = trigger.lower()
        if t == tl or t.startswith(tl + " ") or t.startswith(tl + ","):
            matches.append((len(tl), trigger, cmds))
    if matches:
        matches.sort(key=lambda x: -x[0])
        return (matches[0][1], matches[0][2])
    return None


async def execute_macro(update, context, cmds):
    import importlib
    orig_args = list(context.args) if hasattr(context, "args") and context.args else []
    executed = []
    failed = []
    for cmd_string in cmds:
        parts = cmd_string.strip().split(None, 1)
        if not parts:
            continue
        cmd_name = parts[0].lstrip("/")
        args_str = parts[1] if len(parts) > 1 else ""
        try:
            context.args = args_str.split() if args_str else []
            if cmd_name in COMMAND_MAP:
                mod_name, fn_name = COMMAND_MAP[cmd_name]
                mod = importlib.import_module(mod_name)
                fn = getattr(mod, fn_name, None)
                if fn:
                    await fn(update, context)
                    executed.append(cmd_string)
                    log.info("macro: executed %s", cmd_string)
                else:
                    failed.append(cmd_string + " (handler missing)")
                    log.warning("macro: handler not found %s.%s", mod_name, fn_name)
            else:
                failed.append(cmd_string + " (not supported)")
                log.warning("macro: cmd %r not in COMMAND_MAP", cmd_name)
        except Exception as e:
            failed.append(cmd_string + f" (error: {e})")
            log.exception("macro: failed %s: %s", cmd_string, e)
    context.args = orig_args
    return executed, failed


async def try_execute_macro(update, context, text):
    """Если text начинается с триггера — выполнить и вернуть True."""
    res = find_macro(text)
    if res is None:
        return False
    trigger, cmds = res
    log.info("macro: matched %r -> %s", trigger, cmds)
    executed, failed = await execute_macro(update, context, cmds)
    if failed and update.message:
        try:
            await update.message.reply_text(
                "Макрос выполнен с ошибками:\n" + "\n".join(failed)
            )
        except Exception:
            pass
    return True


async def cmd_macros(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    macros = _load()
    if not macros:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Новый макрос", callback_data="macro:new")]])
        await update.message.reply_text(
            "Макросов нет.\nНажми кнопку или: /macro_add имя | /cmd1 | /cmd2",
            reply_markup=kb,
        )
        return
    lines = ["📜 Голосовые макросы:\n"]
    rows = []
    for i, (name, cmds) in enumerate(macros.items()):
        lines.append(f"• «{name}»")
        for c in cmds:
            lines.append(f"   → {c}")
        rows.append([
            InlineKeyboardButton(f"✏️ {name}", callback_data=f"macro:edit:{i}"),
            InlineKeyboardButton(f"🗑 {name}", callback_data=f"macro:del:{i}"),
        ])
    rows.append([InlineKeyboardButton("➕ Новый макрос", callback_data="macro:new")])
    await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


async def on_macro_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    if not data.startswith("macro:"):
        return
    parts = data.split(":", 2)
    op = parts[1] if len(parts) > 1 else ""
    macros = _load()
    names = list(macros.keys())

    if op == "new":
        context.user_data["macro_pending"] = {"op": "create"}
        await q.message.reply_text(
            "🆕 Новый макрос.\n"
            "Пришли одним сообщением:\n"
            "имя | /cmd1 | /cmd2 | ...\n\n"
            "Например:\nутро | /today_plan | /weather"
        )
        return

    try:
        idx = int(parts[2]) if len(parts) > 2 else -1
        name = names[idx]
    except (ValueError, IndexError):
        await q.message.reply_text("Ошибка: макрос не найден")
        return

    if op == "edit":
        cmds_str = " | ".join(macros[name])
        context.user_data["macro_pending"] = {"op": "edit", "name": name}
        await q.message.reply_text(
            f"✏️ Редактирую «{name}».\n"
            f"Текущие команды: {cmds_str}\n\n"
            f"Пришли новый список через | (без имени), например:\n"
            f"/list | /weather Москва"
        )
    elif op == "del":
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Да", callback_data=f"macro:delok:{idx}"),
            InlineKeyboardButton("❌ Нет", callback_data="macro:cancel"),
        ]])
        await q.message.reply_text(f"Удалить макрос «{name}»?", reply_markup=kb)
    elif op == "delok":
        if name in macros:
            del macros[name]
            _save(macros)
            await q.message.reply_text(f"🗑 Макрос «{name}» удалён")
    elif op == "cancel":
        await q.message.reply_text("Отменено")


async def on_macro_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Если есть pending macro op — обрабатываем текст. Возвращает True если перехватили."""
    pending = context.user_data.get("macro_pending")
    if not pending or not update.message or not update.message.text:
        return False
    text = update.message.text.strip()
    op = pending.get("op")
    macros = _load()
    try:
        if op == "create":
            if "|" not in text:
                await update.message.reply_text("Формат: имя | /cmd1 | /cmd2. Отмена: /cancel")
                return True
            parts = [p.strip() for p in text.split("|")]
            name = parts[0].lower()
            cmds = [p for p in parts[1:] if p]
            if not name or not cmds:
                await update.message.reply_text("Пустое имя или команды")
                return True
            macros[name] = cmds
            _save(macros)
            await update.message.reply_text(
                f"✅ Макрос «{name}» создан ({len(cmds)} команд)"
            )
        elif op == "edit":
            name = pending.get("name")
            cmds = [p.strip() for p in text.split("|") if p.strip()]
            if not cmds:
                await update.message.reply_text("Не хватает команд. Отмена: /cancel")
                return True
            macros[name] = cmds
            _save(macros)
            await update.message.reply_text(
                f"✅ Макрос «{name}» обновлён ({len(cmds)} команд)"
            )
    finally:
        context.user_data.pop("macro_pending", None)
    return True


async def cmd_macro_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = " ".join(context.args) if context.args else ""
    if "|" not in raw:
        await update.message.reply_text(
            "Формат: /macro_add имя | /cmd1 | /cmd2\n"
            "Пример: /macro_add утро | /today_plan | /weather"
        )
        return
    parts = [p.strip() for p in raw.split("|")]
    name = parts[0].lower()
    cmds = [p for p in parts[1:] if p]
    if not name or not cmds:
        await update.message.reply_text("Не хватает имени или команд")
        return
    macros = _load()
    macros[name] = cmds
    _save(macros)
    await update.message.reply_text(
        f"✅ Макрос «{name}» сохранён ({len(cmds)} команд)\n"
        + "\n".join(f"   {c}" for c in cmds)
    )


async def cmd_macro_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = " ".join(context.args).strip().lower() if context.args else ""
    if not name:
        await update.message.reply_text("Укажи имя: /macro_del утро")
        return
    macros = _load()
    if name not in macros:
        await update.message.reply_text(f"Макрос «{name}» не найден")
        return
    del macros[name]
    _save(macros)
    await update.message.reply_text(f"🗑 Макрос «{name}» удалён")


async def cmd_macro_show(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = " ".join(context.args).strip().lower() if context.args else ""
    macros = _load()
    if name not in macros:
        await update.message.reply_text(f"Макрос «{name}» не найден")
        return
    cmds = macros[name]
    text = f"📜 «{name}»:\n" + "\n".join(f"   → {c}" for c in cmds)
    await update.message.reply_text(text)


def register(app):
    from telegram.ext import CallbackQueryHandler
    app.add_handler(CommandHandler("macros", cmd_macros))
    app.add_handler(CommandHandler("macro_add", cmd_macro_add))
    app.add_handler(CommandHandler("macro_del", cmd_macro_del))
    app.add_handler(CommandHandler("macro_show", cmd_macro_show))
    app.add_handler(CallbackQueryHandler(on_macro_callback, pattern=r"^macro:"), group=-1)
