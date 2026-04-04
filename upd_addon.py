"""
upd_addon.py — UPD записи с поддержкой нескольких шаблонов.

Команды:
  /upd              — создать UPD (выбор шаблона)
  /upd_templates    — управление шаблонами
  /upd_values       — сохранённые значения
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, filters,
)

from config import TZ, is_allowed

log = logging.getLogger("upd_addon")

_VALUES_PATH    = Path("/root/telegram_bot/Data/upd_values.json")
_TEMPLATES_PATH = Path("/root/telegram_bot/Data/upd_templates.json")

# ── Шаблон по умолчанию (старый) ─────────────────────────────────────────────

DEFAULT_TEMPLATE = {
    "name": "Основной",
    "fields": [
        {"key": "база",         "label": "База проверки",       "required": True},
        {"key": "пользователь", "label": "Пользователь проверки","required": True},
        {"key": "проблема",     "label": "Проблема",             "required": True},
        {"key": "результат",    "label": "Результат проверки",   "required": True},
        {"key": "детали",       "label": "Детали проверки",      "required": False},
    ]
}

# ── Хранилище шаблонов ────────────────────────────────────────────────────────

def _load_templates() -> list[dict]:
    try:
        return json.loads(_TEMPLATES_PATH.read_text(encoding="utf-8"))
    except Exception:
        return [DEFAULT_TEMPLATE]

def _save_templates(data: list[dict]) -> None:
    _TEMPLATES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def _get_template(name: str) -> Optional[dict]:
    for t in _load_templates():
        if t["name"] == name:
            return t
    return None

# ── Хранилище значений ────────────────────────────────────────────────────────

def _load_values() -> dict:
    try:
        return json.loads(_VALUES_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}

def _save_values(data: dict) -> None:
    _VALUES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def _get_values(template_name: str, field_key: str) -> list[str]:
    data = _load_values()
    return data.get(template_name, {}).get(field_key, [])

def _add_value(template_name: str, field_key: str, value: str) -> None:
    data = _load_values()
    lst  = data.setdefault(template_name, {}).setdefault(field_key, [])
    value = value.strip()
    if value and value not in lst:
        lst.insert(0, value)
        lst = lst[:20]
        data[template_name][field_key] = lst
        _save_values(data)

def _del_value(template_name: str, field_key: str, idx: int) -> None:
    data = _load_values()
    lst  = data.get(template_name, {}).get(field_key, [])
    if 0 <= idx < len(lst):
        lst.pop(idx)
        data[template_name][field_key] = lst
        _save_values(data)

# ── Построение UPD текста ─────────────────────────────────────────────────────

def _build_upd(template: dict, filled: dict) -> str:
    now_local = datetime.now(tz=TZ)
    date_str  = now_local.strftime("%d.%m.%Y")
    lines     = [f"<b>UPD {date_str}</b>"]
    for field in template["fields"]:
        label = field["label"]
        value = filled.get(field["key"], "")
        lines.append(f"{label}: {value}")
    return "\n".join(lines)

# ── Состояние диалога ─────────────────────────────────────────────────────────

def _state(context: ContextTypes.DEFAULT_TYPE) -> dict:
    return context.user_data.setdefault("upd_state", {})

def _reset_state(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("upd_state", None)

# ── Клавиатуры ────────────────────────────────────────────────────────────────

def _make_field_keyboard(template_name: str, field: dict) -> InlineKeyboardMarkup:
    key    = field["key"]
    values = _get_values(template_name, key)
    rows   = []

    for i in range(0, len(values), 2):
        row = []
        for idx in range(i, min(i+2, len(values))):
            val   = values[idx]
            short = val[:28] + "…" if len(val) > 28 else val
            row.append(InlineKeyboardButton(short, callback_data=f"upd_val:{idx}"))
        rows.append(row)

    rows.append([InlineKeyboardButton("✏️ Ввести вручную", callback_data="upd_manual")])

    if not field.get("required", True):
        rows.append([InlineKeyboardButton("⏭ Пропустить", callback_data="upd_skip")])

    return InlineKeyboardMarkup(rows)

def _make_confirm_keyboard(key: str, value: str, context) -> InlineKeyboardMarkup:
    import time
    cache_key = f"{key}_{int(time.time())}"
    context.bot_data.setdefault("upd_pending_values", {})[cache_key] = value
    short = value[:30] + "…" if len(value) > 30 else value
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("💾 Сохранить", callback_data=f"upd_save:{cache_key}"),
        InlineKeyboardButton("Не сохранять", callback_data=f"upd_nosave:{cache_key}"),
    ]])

# ── /upd — выбор шаблона и создание ──────────────────────────────────────────

async def cmd_upd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    templates = _load_templates()
    _reset_state(context)

    if len(templates) == 1:
        # Только один шаблон — сразу начинаем
        await _start_upd(update, context, templates[0])
        return

    # Несколько шаблонов — показываем выбор
    rows = []
    for t in templates:
        rows.append([InlineKeyboardButton(
            f"📋 {t['name']}",
            callback_data=f"upd_tmpl:{t['name']}"
        )])
    rows.append([InlineKeyboardButton("➕ Новый шаблон", callback_data="upd_new_tmpl")])

    await update.message.reply_text(
        "Выбери шаблон UPD:",
        reply_markup=InlineKeyboardMarkup(rows)
    )

async def _start_upd(update_or_query, context, template: dict) -> None:
    """Начинаем заполнение UPD по шаблону."""
    st = _state(context)
    st["template"]     = template
    st["field_index"]  = 0
    st["filled"]       = {}

    field = template["fields"][0]
    text  = f"📋 UPD — {template['name']}\n\n📝 {field['label']}:"

    kb = _make_field_keyboard(template["name"], field)

    if hasattr(update_or_query, 'message') and update_or_query.message:
        await update_or_query.message.reply_text(text, reply_markup=kb)
    else:
        await update_or_query.edit_message_text(text, reply_markup=kb)

# ── Обработчик кнопок ─────────────────────────────────────────────────────────

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q is None:
        return
    await q.answer()

    user_id = q.from_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    data = q.data or ""
    st   = _state(context)

    # upd_del обрабатывается отдельно
    if data.startswith("upd_del:"):
        return

    # Выбор шаблона
    if data.startswith("upd_tmpl:"):
        tmpl_name = data[9:]
        template  = _get_template(tmpl_name)
        if not template:
            await q.answer("Шаблон не найден")
            return
        await _start_upd(q, context, template)
        return

    # Создать новый шаблон
    if data == "upd_new_tmpl":
        st["creating_template"] = True
        st["new_tmpl_name"]     = None
        st["new_tmpl_fields"]   = []
        st["waiting_input"]     = "tmpl_name"
        await q.edit_message_text(
            "✏️ Введи название нового шаблона:\n(например: «Тестирование» или «Разработка»)"
        )
        return

    # Выбрано готовое значение
    if data.startswith("upd_val:"):
        idx_str  = data[8:]
        template = st.get("template", {})
        fi       = st.get("field_index", 0)
        fields   = template.get("fields", [])
        if fi >= len(fields):
            return
        field  = fields[fi]
        values = _get_values(template["name"], field["key"])
        try:
            value = values[int(idx_str)]
        except (ValueError, IndexError):
            await q.answer("Значение не найдено")
            return
        await _apply_value(q, context, st, value)
        return

    # Пропустить поле
    if data == "upd_skip":
        await _apply_value(q, context, st, "")
        return

    # Ввести вручную
    if data == "upd_manual":
        fi     = st.get("field_index", 0)
        fields = st.get("template", {}).get("fields", [])
        if fi < len(fields):
            st["waiting_input"] = "field_value"
            label = fields[fi]["label"]
            await q.edit_message_text(
                f"✏️ Введи значение для «{label}»:\n(или /cancel для отмены)"
            )
        return

    # Сохранить значение
    if data.startswith("upd_save:"):
        cache_key = data[9:]
        value = context.bot_data.get("upd_pending_values", {}).pop(cache_key, None)
        if value is None:
            await q.answer("Значение не найдено")
            return
        fi       = st.get("field_index", 0)
        fields   = st.get("template", {}).get("fields", [])
        template = st.get("template", {})
        if fi < len(fields):
            _add_value(template["name"], fields[fi]["key"], value)
        await _apply_value(q, context, st, value)
        return

    # Не сохранять
    if data.startswith("upd_nosave:"):
        cache_key = data[11:]
        value = context.bot_data.get("upd_pending_values", {}).pop(cache_key, None)
        if value is None:
            await q.answer("Значение не найдено")
            return
        await _apply_value(q, context, st, value)
        return

    # Добавить поле в новый шаблон
    if data == "upd_tmpl_add_field":
        st["waiting_input"] = "tmpl_field"
        await q.edit_message_text(
            "✏️ Введи название поля:\n(например: «База», «Проблема», «Результат»)"
        )
        return

    # Завершить создание шаблона
    if data == "upd_tmpl_done":
        fields = st.get("new_tmpl_fields", [])
        name   = st.get("new_tmpl_name", "Новый")
        if not fields:
            await q.answer("Добавь хотя бы одно поле")
            return
        new_template = {
            "name": name,
            "fields": [
                {"key": f["key"], "label": f["label"], "required": i < len(fields)-1}
                for i, f in enumerate(fields)
            ]
        }
        templates = _load_templates()
        templates.append(new_template)
        _save_templates(templates)
        st.pop("creating_template", None)
        _reset_state(context)
        await q.edit_message_text(
            f"✅ Шаблон «{name}» создан!\n"
            f"Поля: {', '.join(f['label'] for f in new_template['fields'])}\n\n"
            f"Используй /upd чтобы начать."
        )
        return

    # Последнее поле необязательное
    if data == "upd_tmpl_last_optional":
        fields = st.get("new_tmpl_fields", [])
        if fields:
            fields[-1]["required"] = False
        await _show_template_builder(q, context, st)
        return


async def _apply_value(q, context, st, value):
    """Записывает значение и переходит к следующему полю."""
    template = st.get("template", {})
    fields   = template.get("fields", [])
    fi       = st.get("field_index", 0)
    st.pop("waiting_input", None)

    if fi < len(fields):
        st.setdefault("filled", {})[fields[fi]["key"]] = value

    next_fi = fi + 1
    if next_fi >= len(fields):
        # Все поля заполнены
        text = _build_upd(template, st["filled"])
        await q.edit_message_text(text, parse_mode=ParseMode.HTML)
        _reset_state(context)
    else:
        st["field_index"] = next_fi
        next_field = fields[next_fi]
        text = f"📋 UPD — {template['name']}\n\n📝 {next_field['label']}:"
        kb   = _make_field_keyboard(template["name"], next_field)
        await q.edit_message_text(text, reply_markup=kb)


async def _show_template_builder(q, context, st) -> None:
    fields = st.get("new_tmpl_fields", [])
    name   = st.get("new_tmpl_name", "")
    lines  = [f"📋 Новый шаблон: «{name}»", ""]
    for i, f in enumerate(fields, 1):
        req = "" if f.get("required", True) else " (необяз.)"
        lines.append(f"{i}. {f['label']}{req}")

    rows = [
        [InlineKeyboardButton("➕ Добавить поле", callback_data="upd_tmpl_add_field")],
        [InlineKeyboardButton("✅ Готово", callback_data="upd_tmpl_done")],
    ]
    await q.edit_message_text(
        "\n".join(lines) + "\n\nДобавь поля или нажми Готово:",
        reply_markup=InlineKeyboardMarkup(rows)
    )


# ── Текстовый ввод ────────────────────────────────────────────────────────────

async def on_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    if update.message is None:
        return

    st      = _state(context)
    waiting = st.get("waiting_input")
    if not waiting:
        return

    value = (update.message.text or "").strip()
    if not value or value.startswith("/"):
        return

    # Имя нового шаблона
    if waiting == "tmpl_name":
        st["new_tmpl_name"]   = value
        st["new_tmpl_fields"] = []
        st["waiting_input"]   = None
        rows = [
            [InlineKeyboardButton("➕ Добавить поле", callback_data="upd_tmpl_add_field")],
        ]
        await update.message.reply_text(
            f"📋 Шаблон: «{value}»\n\nТеперь добавь поля:",
            reply_markup=InlineKeyboardMarkup(rows)
        )
        return

    # Новое поле шаблона
    if waiting == "tmpl_field":
        key = value.lower().replace(" ", "_")
        st["new_tmpl_fields"].append({"key": key, "label": value, "required": True})
        st["waiting_input"] = None
        # Создаём фиктивный объект для _show_template_builder
        class FakeQuery:
            data = ""
            async def edit_message_text(self, text, **kwargs):
                await update.message.reply_text(text, **kwargs)
            async def answer(self):
                pass
        await _show_template_builder(FakeQuery(), context, st)
        return

    # Значение поля UPD
    if waiting == "field_value":
        template = st.get("template", {})
        fi       = st.get("field_index", 0)
        fields   = template.get("fields", [])
        if fi < len(fields):
            kb = _make_confirm_keyboard(fields[fi]["key"], value, context)
            await update.message.reply_text(
                f"Сохранить «{value}» для будущих записей?",
                reply_markup=kb
            )
        return


# ── /upd_templates — управление шаблонами ────────────────────────────────────

async def cmd_upd_templates(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    templates = _load_templates()
    lines     = ["📋 Шаблоны UPD:", ""]
    for t in templates:
        fields_str = ", ".join(f["label"] for f in t["fields"])
        lines.append(f"• {t['name']}: {fields_str}")

    lines += ["", "Удалить шаблон: /upd_del_template Название"]

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("➕ Создать новый шаблон", callback_data="upd_new_tmpl")
    ]])
    await update.message.reply_text("\n".join(lines), reply_markup=kb)


async def cmd_upd_del_template(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    name = " ".join(context.args or []).strip()
    if not name:
        await update.message.reply_text("Использование: /upd_del_template Название")
        return

    if name == "Основной":
        await update.message.reply_text("❌ Основной шаблон нельзя удалить.")
        return

    templates = _load_templates()
    before    = len(templates)
    templates = [t for t in templates if t["name"] != name]

    if len(templates) == before:
        await update.message.reply_text(f"Шаблон «{name}» не найден.")
        return

    _save_templates(templates)
    await update.message.reply_text(f"🗑 Шаблон «{name}» удалён.")


# ── /upd_values — управление значениями ──────────────────────────────────────

async def cmd_upd_values(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    data      = _load_values()
    templates = _load_templates()

    if not data:
        await update.message.reply_text("Сохранённых значений нет.")
        return

    for tmpl in templates:
        tmpl_data = data.get(tmpl["name"], {})
        if not tmpl_data:
            continue

        for field in tmpl["fields"]:
            values = tmpl_data.get(field["key"], [])
            if not values:
                continue

            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    f"🗑 {values[i][:25]}",
                    callback_data=f"upd_del:{tmpl['name']}:{field['key']}:{i}"
                )]
                for i in range(min(len(values), 10))
            ])
            await update.message.reply_text(
                f"<b>{tmpl['name']} / {field['label']}:</b>\n" +
                "\n".join(f"  • {v}" for v in values),
                parse_mode=ParseMode.HTML,
                reply_markup=kb
            )


async def on_upd_del_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q is None:
        return
    await q.answer()

    if not is_allowed(q.from_user.id, context.bot_data):
        return

    data = q.data or ""
    if not data.startswith("upd_del:"):
        return

    parts = data.split(":", 3)
    if len(parts) < 4:
        return

    tmpl_name = parts[1]
    field_key = parts[2]
    try:
        idx = int(parts[3])
    except ValueError:
        return

    values = _get_values(tmpl_name, field_key)
    if 0 <= idx < len(values):
        deleted = values[idx]
        _del_value(tmpl_name, field_key, idx)
        await q.answer(f"Удалено: {deleted}")

    # Обновляем кнопки
    new_values = _get_values(tmpl_name, field_key)
    if new_values:
        new_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                f"🗑 {new_values[i][:25]}",
                callback_data=f"upd_del:{tmpl_name}:{field_key}:{i}"
            )]
            for i in range(min(len(new_values), 10))
        ])
        await q.edit_message_reply_markup(reply_markup=new_kb)
    else:
        await q.edit_message_reply_markup(reply_markup=None)


# ── Регистрация ───────────────────────────────────────────────────────────────

def setup(app: Application) -> None:
    app.add_handler(CommandHandler("upd",              cmd_upd))
    app.add_handler(CommandHandler("upd_templates",    cmd_upd_templates))
    app.add_handler(CommandHandler("upd_del_template", cmd_upd_del_template))
    app.add_handler(CommandHandler("upd_values",       cmd_upd_values))
    app.add_handler(CallbackQueryHandler(on_upd_del_callback, pattern="^upd_del:"), group=-2)
    app.add_handler(CallbackQueryHandler(on_callback,  pattern="^upd_"), group=-1)
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND, on_text_input
    ), group=-1)
    log.info("upd_addon | registered: /upd /upd_templates /upd_values")
