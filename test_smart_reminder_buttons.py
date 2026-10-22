# Постнов Никита
# Проверяем быстрые действия в уведомлениях Telegram.
from pathlib import Path

from bot_render import fired_reminder_kb


def test_smart_reminder_buttons():
    kb = fired_reminder_kb(123, False)
    actions = {
        button.text: button.callback_data
        for row in kb.inline_keyboard
        for button in row
    }
    assert actions["10м."] == "snooze:123:600"
    assert actions["📅 Перенести"] == "edittime:123"
    assert actions["✅ Сделано"] == "dismiss:123"
    assert actions["⏱ Указать минуты"] == "snooze_custom:123"


def test_edit_time_access_guard():
    code = Path("bot_callbacks.py").read_text(encoding="utf-8")
    start = code.index("    if m_edittime:")
    end = code.index("    m_edit =", start)
    assert "_rem_accessible(db, rid, user_id, chat_id)" in code[start:end]
