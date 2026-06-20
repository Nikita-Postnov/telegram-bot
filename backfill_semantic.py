"""
backfill_semantic.py — однократный прогон: индексирует всё существующее.
Запуск:  cd /root/telegram_bot && ./venv/bin/python backfill_semantic.py
Идемпотентно — можно гонять повторно.
"""
import json
import os
import sqlite3
import sys

sys.path.insert(0, "/root/telegram_bot")
import semantic_addon as S

items: list[tuple[str, str, str]] = []

# ── 1) notes.json ─────────────────────────────────────────────────────────
NOTES_JSON = "/root/telegram_bot/Data/notes.json"
if os.path.exists(NOTES_JSON):
    with open(NOTES_JSON, encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, dict):
        # форма {"12": {"text": "..."}, ...} или {"12": "текст", ...}
        for k, v in data.items():
            txt = v.get("text", "") if isinstance(v, dict) else str(v)  # ⬅ ключ text?
            if txt:
                items.append((f"note:{k}", "note", txt))
    elif isinstance(data, list):
        # форма [{"id": 12, "text": "..."}, ...]
        for i, v in enumerate(data):
            if isinstance(v, dict):
                nid = v.get("id", i)
                txt = v.get("text") or v.get("body") or ""  # ⬅ имя поля?
            else:
                nid, txt = i, str(v)
            if txt:
                items.append((f"note:{nid}", "note", txt))

# ── 2) reminders.db ───────────────────────────────────────────────────────
con = sqlite3.connect(S.DB_PATH)
con.row_factory = sqlite3.Row

# напоминания — поправь имя колонки с текстом (text / message / title)
for row in con.execute("SELECT id, text FROM reminders WHERE enabled=1"):          # ⬅ колонка?
    if row["text"]:
        items.append((f"rem:{row['id']}", "reminder", row["text"]))

# todos / прочие таблицы — раскомментируй и поправь под себя
# for row in con.execute("SELECT id, title FROM todos"):           # ⬅
#     if row["title"]:
#         items.append((f"todo:{row['id']}", "todo", row["title"]))

con.close()

print(f"к индексации: {len(items)}")
S.reindex_all(items)
print("готово ✓")
