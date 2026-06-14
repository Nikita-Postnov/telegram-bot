#!/usr/bin/env python3
# Удаление команды /rem и карточки-подтверждения ПОСЛЕ срабатывания напоминания.
# Применяет 7 правок в db.py / bot_helpers.py / rem_handlers.py / bot_poller.py.
# Безопасно: пишет только если ВСЕ анкеры matched==1 и ast.parse у всех файлов ок.
import ast, sys, time, pathlib
from collections import OrderedDict

BASE = pathlib.Path("/root/telegram_bot")
STAMP = time.strftime("%Y%m%d_%H%M%S")

PATCHES = [
    # 1. db.py — два поля в dataclass ReminderRow
    ("db.py",
     '    checklist: Optional[str] = None\n\n\nclass Db:',
     '    checklist: Optional[str] = None\n'
     '    cmd_msg_id: Optional[int] = None\n'
     '    card_msg_id: Optional[int] = None\n\n\nclass Db:',
     "ReminderRow: +cmd_msg_id/+card_msg_id"),

    # 2. db.py — маппинг строки в _row_to_model
    ("db.py",
     '            checklist=str(r["checklist"]) if "checklist" in keys and r["checklist"] is not None else None,\n        )',
     '            checklist=str(r["checklist"]) if "checklist" in keys and r["checklist"] is not None else None,\n'
     '            cmd_msg_id=int(r["cmd_msg_id"]) if "cmd_msg_id" in keys and r["cmd_msg_id"] is not None else None,\n'
     '            card_msg_id=int(r["card_msg_id"]) if "card_msg_id" in keys and r["card_msg_id"] is not None else None,\n        )',
     "_row_to_model: маппинг новых колонок"),

    # 3. db.py — новый write-метод set_reminder_msg_ids (по образцу update_checklist)
    ("db.py",
     '    async def update_checklist(self, reminder_id: int, checklist_json: Optional[str]) -> None:\n'
     '        await self._update(\n'
     '            "UPDATE reminders SET checklist = ? WHERE id = ?;",\n'
     '            (checklist_json, reminder_id),\n'
     '        )',
     '    async def update_checklist(self, reminder_id: int, checklist_json: Optional[str]) -> None:\n'
     '        await self._update(\n'
     '            "UPDATE reminders SET checklist = ? WHERE id = ?;",\n'
     '            (checklist_json, reminder_id),\n'
     '        )\n\n'
     '    async def set_reminder_msg_ids(\n'
     '        self, reminder_id: int,\n'
     '        cmd_msg_id: Optional[int], card_msg_id: Optional[int],\n'
     '    ) -> None:\n'
     '        await self._update(\n'
     '            "UPDATE reminders SET cmd_msg_id = ?, card_msg_id = ? WHERE id = ?;",\n'
     '            (cmd_msg_id, card_msg_id, reminder_id),\n'
     '        )',
     "db.set_reminder_msg_ids()"),

    # 4. bot_helpers.py — send_to_context возвращает Message
    ("bot_helpers.py",
     '    reply_markup: Optional[InlineKeyboardMarkup] = None,\n'
     ') -> None:\n'
     '    chat = update.effective_chat\n'
     '    if chat is None:\n'
     '        return\n'
     '    await context.bot.send_message(\n'
     '        chat_id=chat.id,',
     '    reply_markup: Optional[InlineKeyboardMarkup] = None,\n'
     ') -> Optional[Message]:\n'
     '    chat = update.effective_chat\n'
     '    if chat is None:\n'
     '        return None\n'
     '    return await context.bot.send_message(\n'
     '        chat_id=chat.id,',
     "send_to_context -> Optional[Message]"),

    # 5. rem_handlers.py — захватить Message карточки
    #    Анкер по уникальной строке undo_addon.record(... "rem_create" ...) прямо над отправкой,
    #    т.к. голый "await send_to_context(\\n        update, context," встречается в файле 3 раза.
    ("rem_handlers.py",
     '    undo_addon.record(ctx.user_id, "rem_create", {"id": rid, "chat_id": ctx.chat_id}, f"#{rid}: {final_text[:50]}")\n'
     '    await send_to_context(\n        update, context,',
     '    undo_addon.record(ctx.user_id, "rem_create", {"id": rid, "chat_id": ctx.chat_id}, f"#{rid}: {final_text[:50]}")\n'
     '    _card_msg = await send_to_context(\n        update, context,',
     "cmd_rem: capture _card_msg"),

    # 6. rem_handlers.py — сохранить оба message_id
    ("rem_handlers.py",
     '        reply_markup=reminder_actions_kb(rid, final_text, include_hide=True),\n'
     '    )\n'
     '    await try_delete_user_command(update, context)',
     '        reply_markup=reminder_actions_kb(rid, final_text, include_hide=True),\n'
     '    )\n'
     '    try:\n'
     '        _cmd_mid = update.effective_message.message_id if update.effective_message else None\n'
     '        _card_mid = _card_msg.message_id if _card_msg else None\n'
     '        await db.set_reminder_msg_ids(rid, _cmd_mid, _card_mid)\n'
     '    except Exception as _e:\n'
     '        logging.warning("set_reminder_msg_ids failed | rid=%s err=%r", rid, _e)\n'
     '    await try_delete_user_command(update, context)',
     "cmd_rem: store msg ids"),

    # 7. bot_poller.py — удалить команду+карточку при срабатывании (только KIND_ONCE)
    ("bot_poller.py",
     '                        logging.exception("send error | id=%s chat_id=%s err=%r", r.id, r.chat_id, e)\n\n'
     '                    # Reschedule',
     '                        logging.exception("send error | id=%s chat_id=%s err=%r", r.id, r.chat_id, e)\n\n'
     '                    # Удаляем команду и карточку-подтверждение (только одноразовые)\n'
     '                    if r.kind == KIND_ONCE:\n'
     '                        for _mid in (getattr(r, "cmd_msg_id", None), getattr(r, "card_msg_id", None)):\n'
     '                            if _mid:\n'
     '                                try:\n'
     '                                    await bot.delete_message(chat_id=r.chat_id, message_id=_mid)\n'
     '                                except Exception as _de:\n'
     '                                    logging.debug("cleanup delete failed | id=%s mid=%s err=%r", r.id, _mid, _de)\n\n'
     '                    # Reschedule',
     "poller: delete cmd+card on fire (ONCE)"),
]

def main():
    files = OrderedDict()
    for f, old, new, label in PATCHES:
        files.setdefault(f, []).append((old, new, label))

    staged = {}
    print("=== Проверка анкеров ===")
    for f, edits in files.items():
        p = BASE / f
        if not p.exists():
            print(f"!! НЕТ ФАЙЛА: {p}"); sys.exit(1)
        src = p.read_text(encoding="utf-8")
        for old, new, label in edits:
            c = src.count(old)
            print(f"[{f}] {label}: matched={c}")
            if c != 1:
                print(f"  !! ожидалось matched=1 — ПРЕРЫВАЮ, ничего не записано.")
                sys.exit(1)
            src = src.replace(old, new, 1)
        try:
            ast.parse(src)
        except SyntaxError as e:
            print(f"  !! ast.parse({f}) FAILED: {e} — ПРЕРЫВАЮ.")
            sys.exit(1)
        staged[f] = src

    print("\n=== Запись (с бэкапами) ===")
    for f, src in staged.items():
        p = BASE / f
        bak = p.with_suffix(p.suffix + f".bak.{STAMP}")
        bak.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        p.write_text(src, encoding="utf-8")
        print(f"OK  {f}   (backup: {bak.name})")

    print("\nГотово. Дальше: ALTER TABLE + рестарт + проверка.")

if __name__ == "__main__":
    main()
