"""
smart_search_addon.py — умный поиск через AI по всем данным.

/search запрос — найти по смыслу в напоминаниях, заметках, задачах, ДР, UPD
Два режима: AI (Groq) и локальный fallback.
"""
from __future__ import annotations

import json
import logging
from search_improver import SearchImprover
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import Update
from utils import safe_edit
from telegram.ext import Application, CommandHandler, ContextTypes

from config import DB_PATH, TZ, UTC, is_allowed

log = logging.getLogger("smart_search")

_GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")

_TYPE_LABELS = {
    "rem": "⏰ Напоминания",
    "note": "📝 Заметки",
    "todo": "☑️ Задачи",
    "birthday": "🎂 Дни рождения",
    "upd": "📋 UPD",
    "word": "📖 Словарь",
}


def _collect_structured_data(user_id: int, tz: ZoneInfo) -> dict[str, list[dict]]:
    data: dict[str, list[dict]] = {}

    # Напоминания
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, text, kind, next_run_utc_ts FROM reminders "
            "WHERE user_id=? AND enabled=1 ORDER BY next_run_utc_ts ASC LIMIT 100",
            (user_id,)
        ).fetchall()
        conn.close()
        if rows:
            items = []
            for r in rows:
                dt = datetime.fromtimestamp(r["next_run_utc_ts"], tz=UTC).astimezone(tz)
                items.append({
                    "id": r["id"],
                    "text": r["text"],
                    "display": f'{dt.strftime("%d.%m.%Y %H:%M")} — {r["text"]}',
                    "search_text": r["text"].lower(),
                })
            data["rem"] = items
    except Exception:
        pass

    # Заметки
    try:
        notes_path = Path("/root/telegram_bot/Data/notes.json")
        notes = json.loads(notes_path.read_text(encoding="utf-8"))
        if notes:
            items = []
            for n in notes:
                if (n.get("user_id") if n.get("user_id") is not None else 507121583) != int(user_id):
                    continue   # только свои заметки
                tags = " ".join(f"#{t}" for t in n.get("tags", []))
                tag_text = f" {tags}" if tags else ""
                items.append({
                    "id": n["id"],
                    "text": n["text"],
                    "display": f'{n["text"]}{tag_text}',
                    "search_text": f'{n["text"]} {tags}'.lower(),
                })
            data["note"] = items
    except Exception:
        pass

    # Задачи
    try:
        todos_path = Path("/root/telegram_bot/Data/todos.json")
        todos = json.loads(todos_path.read_text(encoding="utf-8"))
        if todos:
            items = []
            user_todos = todos.get(str(user_id), {})
            if isinstance(user_todos, dict):
                for list_name, tasks in user_todos.items():
                    if not isinstance(tasks, list):
                        continue
                    active = [t for t in tasks if isinstance(t, dict) and not t.get("done")]
                    for t in active:
                        prio = t.get("priority", "normal")
                        prio_icon = {"high": "🔴", "normal": "", "low": "🔵"}.get(prio, "")
                        _txt = t.get("text", "")
                        items.append({
                            "id": f"{list_name}:{t.get('id', 0)}",
                            "text": _txt,
                            "display": f'{prio_icon}{_txt} ({list_name})',
                            "search_text": f'{_txt} {list_name}'.lower(),
                        })
            data["todo"] = items
    except Exception:
        pass

    # Дни рождения
    try:
        bd_path = Path("/root/telegram_bot/Data/birthdays.json")
        birthdays = json.loads(bd_path.read_text(encoding="utf-8"))
        if birthdays:
            items = []
            for b in birthdays:
                if b.get("user_id") != int(user_id):
                    continue   # только свои ДР
                year_str = f" ({b['birth_year']} г.р.)" if b.get("birth_year") else ""
                items.append({
                    "id": b["name"],
                    "text": b["name"],
                    "display": f'{b["name"]}{year_str} — {b["day"]}.{b["month"]:02d}',
                    "search_text": b["name"].lower(),
                })
            data["birthday"] = items
    except Exception:
        pass

    # UPD значения
    try:
        upd_path = Path("/root/telegram_bot/Data/upd_values.json")
        upd = json.loads(upd_path.read_text(encoding="utf-8"))
        if int(user_id) != 507121583:
            upd = {}   # шаблоны /upd общие и служебные — только владельцу
        if any(upd.values()):
            items = []
            for field, values in upd.items():
                if values:
                    items.append({
                        "id": field,
                        "text": f"{field}: {', '.join(values[:5])}",
                        "display": f"{field}: {', '.join(values[:5])}",
                        "search_text": f"{field} {' '.join(values)}".lower(),
                    })
            data["upd"] = items
    except Exception:
        pass

    # Словарь: words.json (общий, команды /word — только владельца). Раньше читалась таблица words,
    # которой в базе нет, — слова в поиск не попадали никогда.
    try:
        from config import _OWNER_ID as _OWN
        if int(user_id) == int(_OWN):
            import json as _json
            words = _json.loads(Path("/root/telegram_bot/Data/words.json").read_text(encoding="utf-8"))
            items = []
            for w in (words if isinstance(words, list) else [])[:500]:
                if not isinstance(w, dict) or not w.get("word"):
                    continue
                d = str(w.get("definition") or "")
                items.append({
                    "id": w["word"],
                    "text": f'{w["word"]} — {d}',
                    "display": f'{w["word"]} — {d[:80]}',
                    "search_text": f'{w["word"]} {d}'.lower(),
                })
            if items:
                data["word"] = items
    except Exception:
        pass

    return data


def _data_to_text(data: dict[str, list[dict]]) -> str:
    sections = []
    for dtype, items in data.items():
        label = _TYPE_LABELS.get(dtype, dtype.upper())
        lines = [f"{label}:"]
        for item in items:
            lines.append(f"  [{dtype}:{item['id']}] {item['display']}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def _local_search(data: dict[str, list[dict]], query: str) -> dict[str, list[dict]]:
    query_lower = query.lower()
    words = query_lower.split()
    results: dict[str, list[dict]] = {}
    for dtype, items in data.items():
        matched = []
        for item in items:
            st = item["search_text"]
            if query_lower in st or all(w in st for w in words):
                matched.append(item)
        if matched:
            results[dtype] = matched
    return results


def _format_results(results: dict[str, list[dict]], query: str) -> str:
    if not results:
        return f"По запросу «{query}» ничего не найдено."
    parts = []
    total = 0
    for dtype, items in results.items():
        label = _TYPE_LABELS.get(dtype, dtype.upper())
        lines = [f"\n{label}"]
        for item in items:
            lines.append(f"  • {item['display']}")
            total += 1
        parts.append("\n".join(lines))
    header = f"🔍 Найдено {total} по запросу «{query}»:"
    return header + "\n".join(parts)


def _format_ai_results(raw: str, query: str) -> str:
    if not raw or "ничего не найдено" in raw.lower():
        return f"По запросу «{query}» ничего не найдено."
    groups: dict[str, list[str]] = {}
    other: list[str] = []
    for line in raw.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"\[(\w+):", line)
        if m:
            dtype = m.group(1)
            groups.setdefault(dtype, []).append(line)
        else:
            other.append(line)
    if not groups and not other:
        return f"🔍 Результаты «{query}»:\n\n{raw}"
    parts = []
    total = 0
    for dtype, lines in groups.items():
        label = _TYPE_LABELS.get(dtype, dtype.upper())
        parts.append(f"\n{label}")
        for line in lines:
            cleaned = re.sub(r"^\[\w+:[^\]]*\]\s*", "", line)
            parts.append(f"  • {cleaned}")
            total += 1
    if other:
        for line in other:
            parts.append(f"  • {line}")
            total += len(other)
    header = f"🔍 Найдено {total} по запросу «{query}»:"
    return header + "\n".join(parts)




# ─── FTS5 поиск (быстрый, локальный, 0 токенов) ───
def _fts_word_roots(text: str) -> str:
    """Леммы слов через pymorphy3 (раньше были 5-буквенные корни).

    Имя функции и колонки 'roots' сохранены для совместимости со схемой FTS5,
    но реально теперь хранятся нормальные формы — точнее морфология."""
    from lemma_utils import lemmatize_for_index
    return lemmatize_for_index(text or "")


def _fts5_search(query: str, user_id: int, limit: int = 30) -> list[dict]:
    """Быстрый поиск через FTS5. Возвращает [{kind, ref_id, text, score}]."""
    import sqlite3
    db_path = "/root/telegram_bot/Data/reminders.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        # Подготовка запроса: каждое слово с *, ИЛИ между словами
        roots = _fts_word_roots(query)
        if not roots:
            return []
        # FTS5 синтаксис: word1* OR word2* — match both regular and roots column
        terms = roots.split()
        match_q = " OR ".join(f"{t}*" for t in terms)
        rows = conn.execute(
            "SELECT kind, ref_id, text, rank FROM search_index "
            "WHERE search_index MATCH ? AND user_id = ? "
            "ORDER BY rank LIMIT ?",
            (match_q, user_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError as e:
        log.warning("FTS5 search error: %r", e)
        return []
    finally:
        conn.close()


def _format_fts_results(results: list[dict], query: str) -> str:
    """Форматирование результатов FTS5."""
    if not results:
        return f"🔍 По запросу «{query}» ничего не найдено в локальном индексе.\n\nПопробуйте /search с AI или другие слова."
    lines = [f"🔍 Найдено {len(results)} по «{query}»:\n"]
    for r in results:
        kind = r["kind"]
        rid = r["ref_id"]
        text = (r["text"] or "")[:100]
        emoji = {"rem": "🔔", "note": "📝", "todo": "✅"}.get(kind, "•")
        lines.append(f"{emoji} [{kind}:{rid}] {text}")
    return "\n".join(lines)


def reindex_search_one(kind: str, ref_id, user_id: int, text: str) -> None:
    """Добавить/обновить одну запись в FTS5 индексе. Вызывать при создании заметки/напоминания/задачи."""
    import sqlite3
    db_path = "/root/telegram_bot/Data/reminders.db"
    try:
        conn = sqlite3.connect(db_path)
        # Удалить старое если есть, потом вставить
        conn.execute(
            "DELETE FROM search_index WHERE kind = ? AND ref_id = ?",
            (kind, str(ref_id)),
        )
        conn.execute(
            "INSERT INTO search_index (kind, ref_id, user_id, text, roots) VALUES (?, ?, ?, ?, ?)",
            (kind, ref_id, user_id, text or "", _fts_word_roots(text or "")),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        log.warning("reindex_search_one error: %r", e)


def remove_from_search_index(kind: str, ref_id) -> None:
    """Удалить запись из индекса."""
    import sqlite3
    db_path = "/root/telegram_bot/Data/reminders.db"
    try:
        conn = sqlite3.connect(db_path)
        conn.execute(
            "DELETE FROM search_index WHERE kind = ? AND ref_id = ?",
            (kind, str(ref_id)),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        log.warning("remove_from_search_index error: %r", e)
# ─── /FTS5 ───


def _note_open_kb(note_ids):
    """Кнопки «📖 <текст заметки>» -> callback note_open:ID. Подписи из notes.json."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    import json as _json
    from pathlib import Path as _Path
    _texts = {}
    try:
        _data = _json.loads(_Path("/root/telegram_bot/Data/notes.json").read_text(encoding="utf-8"))
        for _n in _data:
            _texts[_n.get("id")] = _n.get("text", "")
    except Exception:
        pass
    rows = []
    seen = set()
    for nid in (note_ids or []):
        try:
            nid = int(nid)
        except (TypeError, ValueError):
            continue
        if nid in seen:
            continue
        seen.add(nid)
        label = " ".join((_texts.get(nid) or "").split())
        if len(label) > 30:
            label = label[:29] + "…"
        cap = ("📖 " + label) if label else ("📖 Открыть #%d" % nid)
        rows.append([InlineKeyboardButton(cap, callback_data="note_open:%d" % nid)])
        if len(rows) >= 8:
            break
    return InlineKeyboardMarkup(rows) if rows else None


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    query = " ".join(context.args or []).strip()
    # Срезаем ведущие предлоги ("найди про X" → "X")
    import re as _re
    query = _re.sub(r"^(про|по|об|обо|о|на|для|к)[\s,.;:]+", "", query, flags=_re.IGNORECASE).strip()
    if not query:
        await update.message.reply_text(
            "Использование: /search запрос\n\n"
            "Примеры:\n"
            "/search встреча\n"
            "/search позвонить маме\n"
            "/search декабрь\n"
            "/search срочная задача"
        )
        return
    msg = await update.message.reply_text(f"🔍 Ищу «{query}»...")
    # ─── FTS5 быстрый поиск (приоритет) ───
    try:
        fts_results = _fts5_search(query, user_id, limit=30)
        if fts_results:
            ai_flag = "--ai" in (context.args or [])
            if not ai_flag:
                # Достаточно FTS5
                _kb = _note_open_kb([r.get("ref_id") for r in fts_results if r.get("kind") == "note"])
                await safe_edit(msg, _format_fts_results(fts_results, query), reply_markup=_kb)
                return
        else:
            log.info("FTS5 no results for %r, falling back to AI", query)
    except Exception as e:
        log.warning("FTS5 path failed: %r", e)
    tz = TZ
    db = context.application.bot_data.get("db")
    if db:
        try:
            tz = ZoneInfo(await db.get_user_tz(user_id))
        except Exception:
            pass
    data = _collect_structured_data(user_id, tz)
    if not data:
        await safe_edit(msg, "Нет данных для поиска.")
        return
    # AI поиск
    try:
        all_text = _data_to_text(data)
        prompt = (
            f"Пользователь ищет: «{query}»\n\n"
            f"Вот все его данные:\n{all_text}\n\n"
            f"Найди записи, которые ДЕЙСТВИТЕЛЬНО про «{query}»: прямое совпадение слова, синонимы или явно та же тема.\n"
            f"НЕ включай надуманную связь: если совпадение объясняется через «может быть связано», «в контексте», «где может находиться/храниться» — это НЕ совпадение, пропусти. Лучше вернуть меньше, но точно.\n"
            f"Верни список найденных записей в формате:\n"
            f"[тип:id] текст — причина совпадения\n\n"
            f"Если ничего не найдено — напиши 'Ничего не найдено'.\n"
            f"Отвечай только списком найденного, без лишних слов."
        )
        from groq import AsyncGroq
        client = AsyncGroq(api_key=_GROQ_KEY_PATH.read_text(encoding="utf-8").strip(), timeout=45.0)
        response = await client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=1000,
            temperature=0.1,
        )
        result = response.choices[0].message.content.strip()
        _kb = _note_open_kb(_re.findall(r"\[note:(\d+)\]", result))
        await safe_edit(msg, _format_ai_results(result, query), reply_markup=_kb)
        return
    except Exception as e:
        log.warning("AI search failed, falling back to local: %r", e)
    # Fallback
    results = _local_search(data, query)
    _kb = _note_open_kb([n.get("id") for n in results.get("note", [])])
    await safe_edit(msg, _format_results(results, query), reply_markup=_kb)





def rebuild_search_index() -> tuple[int, int, int]:
    """Полная пересборка FTS5 индекса. Возвращает (rems, notes, todos)."""
    import sqlite3, json, re

    db_path = "/root/telegram_bot/Data/reminders.db"
    notes_path = "/root/telegram_bot/Data/notes.json"
    todos_path = "/root/telegram_bot/Data/todos.json"

    _roots = _fts_word_roots  # shared lemma-based version

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("DELETE FROM search_index")

    cur.execute("SELECT id, user_id, text FROM reminders WHERE enabled=1")
    rems = cur.fetchall()
    for rid, uid, text in rems:
        cur.execute(
            "INSERT INTO search_index (kind, ref_id, user_id, text, roots) VALUES (?, ?, ?, ?, ?)",
            ("rem", rid, uid, text or "", _roots(text)),
        )

    notes_count = 0
    try:
        notes = json.loads(Path(notes_path).read_text("utf-8"))
        for n in notes:
            txt = n.get("text", "") + " " + " ".join(n.get("tags", []))
            cur.execute(
                "INSERT INTO search_index (kind, ref_id, user_id, text, roots) VALUES (?, ?, ?, ?, ?)",
                ("note", n["id"], int(n.get("user_id") or 507121583), txt, _roots(txt)),
            )
            notes_count += 1
    except Exception:
        pass

    todos_count = 0
    try:
        todos = json.loads(Path(todos_path).read_text("utf-8"))
        for user_key, user_lists in todos.items():
            if not isinstance(user_lists, dict):
                continue
            try:
                uid_int = int(user_key)
            except (ValueError, TypeError):
                continue
            for list_name, items in user_lists.items():
                if not isinstance(items, list):
                    continue
                for t in items:
                    if not isinstance(t, dict):
                        continue
                    txt = t.get("text", "") + f" [{list_name}]"
                    cur.execute(
                        "INSERT INTO search_index (kind, ref_id, user_id, text, roots) VALUES (?, ?, ?, ?, ?)",
                        ("todo", t.get("id", 0), uid_int, txt, _roots(txt)),
                    )
                    todos_count += 1
    except Exception:
        pass

    conn.commit()
    conn.close()
    return (len(rems), notes_count, todos_count)


async def _fts5_rebuild_loop():
    """Каждые 10 минут полная пересборка FTS5 индекса."""
    import asyncio
    while True:
        try:
            await asyncio.sleep(600)
            r, n, t = rebuild_search_index()
            log.info("FTS5 reindex | rems=%d notes=%d todos=%d", r, n, t)
        except Exception as e:
            log.warning("FTS5 reindex error: %r", e)


_FUZZY_ICONS = {"rem": "🔔", "note": "📝", "todo": "✅", "birthday": "🎂", "upd": "📄"}


def _search_and_combine(query: str, user_id: int, tz: ZoneInfo = TZ) -> list[dict]:
    """Поиск с опечатками по СВОИМ данным (напоминания, заметки, задачи, ДР).
    Оценка — по лучшему совпадению каждого слова запроса со словами записи,
    а не по всему тексту целиком (иначе опечатка в длинной заметке не находится)."""
    import difflib
    q_words = [w for w in re.findall(r"\w+", query.lower()) if len(w) >= 2]
    if not q_words:
        return []
    out = []
    for kind, items in _collect_structured_data(user_id, tz).items():
        for it in items:
            st = it.get("search_text") or (it.get("text") or "").lower()
            words = re.findall(r"\w+", st)
            if not words:
                continue
            per = []
            for qw in q_words:
                if qw in st:
                    per.append(1.0)
                    continue
                cand = [w for w in words if len(w) >= 3 and abs(len(w) - len(qw)) <= 2]
                best = max((difflib.SequenceMatcher(None, qw, w).ratio() for w in cand), default=0.0)
                per.append(best)
            score = sum(per) / len(per)
            if score >= 0.65:
                out.append({"kind": kind, "text": it.get("display") or it.get("text", ""),
                            "relevance_score": int(round(score * 100))})
    out.sort(key=lambda r: r["relevance_score"], reverse=True)
    return out


async def cmd_search_fuzzy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/search_fuzzy запрос — поиск с опечатками по своим записям."""
    from bot_helpers import send_to_context
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    query = " ".join(context.args or []).strip()
    if not query:
        await send_to_context(update, context, "Использование: /search_fuzzy запрос\nНаходит и с опечатками: /search_fuzzy малако")
        return
    try:
        from config import _user_tz
        tz = _user_tz(context.bot_data, user_id)
    except Exception:
        tz = TZ
    try:
        ranked = _search_and_combine(query, user_id, tz)
        if not ranked:
            await send_to_context(update, context, f"🔍 «{query}»: ничего похожего не нашёл.")
            return
        try:
            SearchImprover.cache_search_result(query, user_id, ranked)
        except Exception:
            pass
        lines = [f"🔍 Похожее на «{query}»:"]
        for i, r in enumerate(ranked[:10], 1):
            text = r["text"].replace("\n", " ")
            text = text[:60] + ("…" if len(text) > 60 else "")
            lines.append(f"{i}. {_FUZZY_ICONS.get(r['kind'], '•')} {text} ({r['relevance_score']}%)")
        await send_to_context(update, context, "\n".join(lines)[:3000])
    except Exception as e:
        log.warning("search_fuzzy failed: %r", e)
        await send_to_context(update, context, "❌ Поиск не удался, попробуй /search")


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("search_fuzzy", cmd_search_fuzzy))

    import asyncio
    asyncio.create_task(_fts5_rebuild_loop())
    log.info("FTS5 rebuild loop started (every 10 min)")
    log.info("smart_search_addon | registered: /search + FTS5 rebuild loop")