"""Ядро suggest-режима: транскрипт → черновики команд (Groq) → copy-строки."""
import json
import html

_CHEAT = 'Доступные команды (команда + аргументы):\n/rem <когда> <текст> — напоминание\n/note <текст> — заметка\n/todo <текст> — задача\n/list — список напоминаний\n/notes — список заметок\n/agenda <вопрос> — что запланировано\n/weather <город> — погода\n/route <откуда> <куда> — маршрут\n/del <что> — удалить напоминание\n/gpt <вопрос> — вопрос к AI\n/digest — дайджест дня\n/today_plan — план на сегодня\n/week — план на неделю'
_SYS = "Ты преобразуешь распознанную голосовую фразу в команды бота. На основе фразы предложи 1-3 варианта команды с подставленными аргументами. Верни СТРОГО JSON-массив строк, каждая — готовая команда с '/'. Без пояснений, без markdown. Если фраза не команда — верни []."


def build_messages(transcript):
    return [
        {"role": "system", "content": _SYS + "\n\n" + _CHEAT},
        {"role": "user", "content": f"Фраза: {transcript}"},
    ]


def parse_drafts(raw):
    if not raw:
        return []
    s = raw.strip()
    if s.startswith("```"):
        s = s.strip("`")
        if s.lower().startswith("json"):
            s = s[4:]
        s = s.strip()
    try:
        data = json.loads(s)
    except Exception:
        return [ln.strip() for ln in raw.splitlines() if ln.strip().startswith("/")][:3]
    if not isinstance(data, list):
        return []
    out = [item.strip() for item in data if isinstance(item, str) and item.strip().startswith("/")]
    return out[:3]


def render(transcript, drafts):
    esc = html.escape(transcript)
    head = f"🎤 <b>Распознано:</b> {esc}\n\n"
    if not drafts:
        return head + f"Команда не распознана. Текст для правки:\n<code>{esc}</code>"
    lines = [head + "Выберите команду (тап — копировать), вставьте и поправьте:"]
    for d in drafts:
        lines.append(f"<code>{html.escape(d)}</code>")
    return "\n".join(lines)
