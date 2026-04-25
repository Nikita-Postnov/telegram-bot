"""Патч notes_addon.py: добавляет пагинацию в /notes."""
import re

with open("/root/telegram_bot/notes_addon.py") as f:
    content = f.read()

# Размер страницы
PAGE_SIZE = 10

# 1. Заменяем тело cmd_notes на пагинированную версию
old_func = re.search(
    r'async def cmd_notes\(update: Update, context: ContextTypes\.DEFAULT_TYPE\) -> None:\n'
    r'    """/notes \[#тег\] — список заметок\."""\n'
    r'.*?'
    r'    await update\.message\.reply_text\("\\n"\.join\(parts\)\)\n',
    content, re.DOTALL
)

if not old_func:
    print("CMD_NOTES NOT FOUND")
    raise SystemExit(1)

new_func = '''async def cmd_notes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/notes [#тег] — список заметок с пагинацией."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    tag_filter = None
    if args and args[0].startswith("#"):
        tag_filter = args[0][1:].lower()
    await _send_notes_page(update, context, page=0, tag_filter=tag_filter)


PAGE_SIZE = 10


async def _send_notes_page(update, context, page=0, tag_filter=None, edit=False):
    """Рендерит страницу заметок. edit=True — для callback (правка существующего сообщения)."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    notes = _load()
    if tag_filter:
        notes = [n for n in notes if tag_filter in n.get("tags", [])]
    if not notes:
        msg = f"Заметок с тегом #{tag_filter} нет." if tag_filter else "Заметок нет. Создай: /note текст"
        if edit and update.callback_query:
            await update.callback_query.edit_message_text(msg)
        else:
            await update.message.reply_text(msg)
        return
    # Закреплённые сверху
    pinned = [n for n in notes if n.get("pinned")]
    unpinned = [n for n in notes if not n.get("pinned")]
    sorted_notes = pinned + unpinned
    total = len(sorted_notes)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    end = start + PAGE_SIZE
    page_notes = sorted_notes[start:end]
    parts = []
    header = f"\u270d\ufe0f Заметки #{tag_filter}" if tag_filter else "\U0001f4d2 Все заметки"
    parts.append(f"{header} ({total}, стр. {page+1}/{total_pages}):\\n")
    for n in page_notes:
        parts.append(_fmt_note(n, short=True))
        parts.append("")
    parts.append("Открыть: /note_show ID | Редактировать: /note_edit ID текст")
    text = "\\n".join(parts)
    # Кнопки пагинации
    buttons = []
    nav_row = []
    tag_token = tag_filter or "all"
    if page > 0:
        nav_row.append(InlineKeyboardButton("\u25c0 Назад", callback_data=f"notes_page:{page-1}:{tag_token}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("Вперёд \u25b6", callback_data=f"notes_page:{page+1}:{tag_token}"))
    if nav_row:
        buttons.append(nav_row)
    kb = InlineKeyboardMarkup(buttons) if buttons else None
    if edit and update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=kb)
    else:
        await update.message.reply_text(text, reply_markup=kb)


async def on_notes_page_callback(update, context):
    """Обработчик ◀ ▶ для /notes."""
    q = update.callback_query
    if q is None or not q.data or not q.data.startswith("notes_page:"):
        return
    await q.answer()
    parts = q.data.split(":", 2)
    if len(parts) < 3:
        return
    try:
        page = int(parts[1])
    except ValueError:
        return
    tag_token = parts[2]
    tag_filter = None if tag_token == "all" else tag_token
    await _send_notes_page(update, context, page=page, tag_filter=tag_filter, edit=True)
'''

content = content[:old_func.start()] + new_func + content[old_func.end():]

# 2. Регистрируем callback handler в setup
# Найдём setup-функцию
setup_match = re.search(r'def setup\(app[^)]*\):\n', content)
if not setup_match:
    print("SETUP NOT FOUND")
    raise SystemExit(1)

# Находим последний add_handler в setup и добавляем после него
# Вставляем сразу после setup-сигнатуры регистрацию CallbackQueryHandler
setup_body_start = setup_match.end()
register_line = '    from telegram.ext import CallbackQueryHandler\n    app.add_handler(CallbackQueryHandler(on_notes_page_callback, pattern=r"^notes_page:"))\n'
content = content[:setup_body_start] + register_line + content[setup_body_start:]

with open("/root/telegram_bot/notes_addon.py", "w") as f:
    f.write(content)

import ast; ast.parse(content)
print("OK")
