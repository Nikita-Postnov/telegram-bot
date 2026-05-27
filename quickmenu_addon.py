"""quickmenu_addon.py — постоянная ReplyKeyboard с быстрыми кнопками."""
from __future__ import annotations
import logging
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

log = logging.getLogger(__name__)

# Кнопки — 3 ряда по 4
QUICK_BUTTONS = [
    [KeyboardButton("🔔 Напом"),  KeyboardButton("📋 Список"), KeyboardButton("📝 Заметки"),     KeyboardButton("✅ Задачи")],
    [KeyboardButton("🗺 Маршрут"),    KeyboardButton("📍 Места"),       KeyboardButton("🌤 Погода"),     KeyboardButton("💱 Курсы")],
    [KeyboardButton("🤖 GPT"),        KeyboardButton("⏱ Таймер"),       KeyboardButton("🧮 Счёт"), KeyboardButton("📊 Стат")],
]

# Маппинг текста кнопки → action
BUTTON_TO_ACTION = {
    "🔔 Напом":    "hint_rem",
    "📋 Список":  "cmd_list",
    "📝 Заметки":      "cmd_notes",
    "✅ Задачи":        "cmd_todo",
    "🗺 Маршрут":      "hint_route",
    "📍 Места":        "cmd_places",
    "🌤 Погода":       "cmd_weather",
    "💱 Курсы":         "cmd_rate",
    "🤖 GPT":           "hint_gpt",
    "⏱ Таймер":        "hint_timer",
    "🧮 Счёт":  "hint_calc",
    "📊 Стат":   "cmd_stats",
}


def _get_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        QUICK_BUTTONS,
        resize_keyboard=True,
        is_persistent=True,
    )


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/menu — показать клавиатуру."""
    await update.message.reply_text(
        "⌨️ Клавиатура быстрых действий включена.\n"
        "Используй /menu_off чтобы скрыть.",
        reply_markup=_get_keyboard(),
    )


async def cmd_menu_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/menu_off — скрыть клавиатуру."""
    from telegram import ReplyKeyboardRemove
    await update.message.reply_text(
        "⌨️ Клавиатура скрыта. /menu чтобы вернуть.",
        reply_markup=ReplyKeyboardRemove(),
    )


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ловит нажатие на кнопку и вызывает соответствующее действие."""
    # В группе — запомним для удаления после выполнения команды
    delete_in_group = update.effective_chat.type != "private"
    text = update.message.text
    action = BUTTON_TO_ACTION.get(text)
    if not action:
        return  # не наша кнопка → пусть дальше обработают другие хендлеры

    if action == "hint_rem":
        # Вызываем /q — inline-кнопки быстрого выбора времени
        from quick_addon import cmd_quick
        context.args = []
        await cmd_quick(update, context)
    elif action == "hint_gpt":
        await update.message.reply_text(
            "🤖 Напиши вопрос AI:\n"
            "• /gpt Что такое REST API?\n"
            "• /chat — режим диалога\n"
            "• /gpt_voice — ответ голосом"
        )
    elif action == "hint_timer":
        await update.message.reply_text(
            "⏱ Поставь таймер:\n"
            "• /timer 25 — 25 минут\n"
            "• /timer 1ч30м"
        )
    elif action == "hint_calc":
        await update.message.reply_text(
            "🧮 Посчитай:\n"
            "• /calc 15% от 50000\n"
            "• /calc (234 + 567) * 2"
        )
    elif action == "cmd_list":
        # Показываем ближайшие 5 — /next вместо полного /list
        from list_handlers import cmd_next
        await cmd_next(update, context)
    elif action == "cmd_weather":
        # /weather без параметров → Москва по умолчанию
        context.args = []
        from info_addon import cmd_weather
        await cmd_weather(update, context)
    elif action == "cmd_rate":
        context.args = []
        from info_addon import cmd_rate
        await cmd_rate(update, context)
    elif action == "cmd_stats":
        context.args = []
        try:
            from features_addon import cmd_stats
            await cmd_stats(update, context)
        except ImportError:
            await update.message.reply_text("❌ /stats недоступен")
    elif action == "cmd_game":
        context.args = []
        try:
            from features_addon import cmd_game
        except ImportError:
            try:
                from bot import cmd_game
            except ImportError:
                await update.message.reply_text("❌ /game недоступен")
                return
        await cmd_game(update, context)
    elif action == "cmd_notes":
        context.args = []
        try:
            from notes_addon import cmd_notes
            await cmd_notes(update, context)
        except Exception as e:
            await update.message.reply_text(f"❌ /notes недоступен: {e}")
    elif action == "cmd_todo":
        context.args = []
        try:
            from todo_addon import cmd_todo
            await cmd_todo(update, context)
        except Exception as e:
            await update.message.reply_text(f"❌ /todo недоступен: {e}")
    elif action == "cmd_places":
        context.args = []
        try:
            from places_addon import cmd_places
            await cmd_places(update, context)
        except Exception as e:
            await update.message.reply_text(f"❌ /places недоступен: {e}")
    elif action == "hint_route":
        await update.message.reply_text(
            "🗺 Построй маршрут:\n"
            "  /route Дом to Работа\n"
            "  /route Москва to Подольск\n"
            "  /route домой to офис  (с алиасами и падежами)\n"
            "\n"
            "Разделители: to, до, \u2192, ->, ;"
        )
    # В группе после выполнения удаляем сообщение пользователя
    if delete_in_group:
        try:
            await update.message.delete()
        except Exception:
            pass


def setup(app: Application, group: int = -5):
    """Регистрируем хендлеры. group=-5 чтобы отработать ПЕРЕД catchall."""
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("menu_off", cmd_menu_off))
    # Ловит тексты кнопок до catchall
    button_texts = "|".join(t for t in BUTTON_TO_ACTION.keys())
    app.add_handler(
        MessageHandler(filters.Regex(f"^({button_texts})$") & ~filters.COMMAND, button_handler),
        group=group,
    )
