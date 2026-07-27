"""
file_summary_addon.py — автоматический анализ файлов через AI.

Поддерживаемые форматы: PDF, DOCX, TXT, CSV, JSON
Срабатывает автоматически при отправке файла боту.
"""
from __future__ import annotations
from net_utils import groq_call

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Optional

from telegram import Update, Message
from utils import safe_edit
from telegram.ext import Application, ContextTypes, MessageHandler, filters

log = logging.getLogger("file_summary")

try:
    from attach_file_addon import ask_attach_or_summarize as _af_ask
except Exception:  # pragma: no cover
    _af_ask = None

# Расширения, которые анализируются как исходный код (спец-промпт + больше токенов).
_CODE_EXTS = {".py", ".js", ".ts", ".sh", ".sql", ".go", ".rs",
              ".java", ".c", ".cpp", ".css", ".html"}

_ALLOWED_PATH = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
MAX_CHARS = 12000  # максимум символов текста отправляем в AI


def _allowed(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = context.bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            allowed = int(_ALLOWED_PATH.read_text(encoding="utf-8").strip())
            context.bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return True
    return int(user_id) == int(allowed)


# ── Извлечение текста ─────────────────────────────────────────────────────────

def _extract_pdf(path: str) -> str:
    import fitz  # pymupdf
    doc  = fitz.open(path)
    text = "\n".join(page.get_text() for page in doc)
    doc.close()
    return text.strip()


def _extract_docx(path: str) -> str:
    from docx import Document
    doc   = Document(path)
    lines = [p.text for p in doc.paragraphs if p.text.strip()]
    return "\n".join(lines).strip()


def _extract_text(path: str) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace").strip()


def _extract_json(path: str) -> str:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return json.dumps(data, ensure_ascii=False, indent=2)[:MAX_CHARS]
    except Exception:
        return _extract_text(path)


def extract_text_from_file(path: str, filename: str) -> Optional[str]:
    ext = Path(filename).suffix.lower()
    try:
        if ext == ".pdf":
            return _extract_pdf(path)
        elif ext == ".docx":
            return _extract_docx(path)
        elif ext == ".json":
            return _extract_json(path)
        elif ext in (".txt", ".csv", ".md", ".log") or ext in _CODE_EXTS:
            return _extract_text(path)
        else:
            return None
    except Exception as e:
        log.warning("extract error | file=%s err=%r", filename, e)
        return None


# ── Запрос к AI ───────────────────────────────────────────────────────────────

async def _summarize_with_ai(text: str, filename: str, context: ContextTypes.DEFAULT_TYPE) -> str:
    # Обрезаем если слишком длинный
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + "\n\n...[текст обрезан]"

    # Для исходного кода — разбор логики, а не общее резюме.
    if Path(filename).suffix.lower() in _CODE_EXTS:
        prompt = (
            f"Файл: {filename}\n\n"
            f"Код:\n{text}\n\n"
            f"Разбери этот код ({Path(filename).suffix.lstrip('.')}) на русском языке:\n"
            f"1. Что скрипт делает в целом (назначение).\n"
            f"2. При каких условиях срабатывает та или иная ветка логики "
            f"(if/циклы/обработка ошибок).\n"
            f"3. Какие входные данные ожидает (аргументы, файлы, переменные "
            f"окружения, ввод) и что выдаёт на выходе.\n"
            f"4. Заметные зависимости и побочные эффекты (сеть, файлы, БД).\n"
            f"Не выполняй код, только анализируй текст. Будь конкретен."
        )
    else:
        prompt = (
            f"Файл: {filename}\n\n"
            f"Содержимое:\n{text}\n\n"
            f"Сделай краткое резюме этого файла на русском языке. "
            f"Укажи: о чём файл, ключевые данные или выводы, "
            f"если это таблица/список — что в ней. Будь лаконичен."
        )

    # Для разбора кода нужно больше места под ответ, чем для резюме.
    _max_tokens = 1500 if Path(filename).suffix.lower() in _CODE_EXTS else 800

    # Определяем провайдер (берём из gpt_addon логику)
    groq_key   = _read_key(Path("/root/telegram_bot/Data/groq_key.txt"))
    openai_key = _read_key(Path("/root/telegram_bot/Data/openai_key.txt"))

    try:
        if groq_key:
            from groq import AsyncGroq
            client   = AsyncGroq(api_key=groq_key, timeout=45.0)
            response = await groq_call(client.chat.completions.create, 
                model="llama-3.3-70b-versatile",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=_max_tokens,
                temperature=0.3,
            )
        elif openai_key:
            from openai import AsyncOpenAI
            client   = AsyncOpenAI(api_key=openai_key)
            response = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=_max_tokens,
                temperature=0.3,
            )
        else:
            return "❌ Нет API ключа для AI анализа."

        return response.choices[0].message.content.strip()

    except Exception as e:
        log.exception("AI summarize error: %r", e)
        return f"❌ Ошибка AI: {e}"


def _read_key(path: Path) -> Optional[str]:
    try:
        v = path.read_text(encoding="utf-8").strip()
        return v if v else None
    except FileNotFoundError:
        return None


# ── Хендлер файлов ────────────────────────────────────────────────────────────

async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Срабатывает при получении фото."""
    user = update.effective_user
    if user is None or not _allowed(user.id, context):
        return
    msg = update.effective_message
    if msg is None:
        return  # edited_message без обычного message — пропускаем

    caption = (msg.caption or "").strip()

    # Если подпись начинается с /ask — анализируем фото напрямую
    if caption.lower().startswith("/ask"):
        question = caption[4:].strip() or "Что изображено на фото? Опиши кратко."
        msg = await msg.reply_text("🖼 Анализирую фото...")
        from ask_addon import _describe_photo
        photo_file_id = msg.photo[-1].file_id
        answer = await _describe_photo(photo_file_id, question, context)
        await safe_edit(msg, answer)
        return

    # Иначе — просто сообщаем что фото получено (без анализа — нет Vision без OpenAI)
    if not caption:
        return
    await msg.reply_text(
        "📸 Фото получено. Для анализа напиши подпись: /ask что на фото?"
    )


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Срабатывает при получении любого документа."""
    user = update.effective_user
    if user is None or not _allowed(user.id, context):
        return

    if update.message is None:
        return
    doc = update.message.document
    if doc is None:
        return

    filename = doc.file_name or "file"
    ext      = Path(filename).suffix.lower()

    # Обработка .ics файлов (импорт дней рождения)
    if ext == ".ics":
        msg = await context.bot.send_message(
            chat_id=update.effective_chat.id,
            message_thread_id=update.message.message_thread_id,
            text=f"📅 Читаю календарь {filename}...",
        )
        with tempfile.NamedTemporaryFile(suffix=".ics", delete=False) as tmp:
            tmp_path = tmp.name
        tg_file = await context.bot.get_file(doc.file_id)
        await tg_file.download_to_drive(tmp_path)
        await safe_edit(msg, f"📅 Импортирую дни рождения из {filename}...")
        await _import_ics_birthdays(tmp_path, update, context)
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
        return

    # Проверяем поддерживаемый формат
    supported = {".pdf", ".docx", ".txt", ".csv", ".json", ".md", ".log"} | _CODE_EXTS
    if ext not in supported:
        # Формат не суммируется — предлагаем прикрепить к записи.
        if _af_ask is not None:
            await _af_ask(update, context, can_summarize=False)
        else:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                message_thread_id=update.message.message_thread_id,
                text=(
                    f"📎 Файл получен: {filename}\n"
                    f"Формат {ext} не поддерживается для анализа."
                ),
            )
        return

    # Проверяем размер (макс 20 МБ)
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            message_thread_id=update.message.message_thread_id,
            text="❌ Файл слишком большой (макс 20 МБ).",
        )
        return

    msg = await context.bot.send_message(
        chat_id=update.effective_chat.id,
        message_thread_id=update.message.message_thread_id,
        text=f"📎 Читаю файл {filename}...",
    )

    try:
        # Скачиваем файл
        tg_file = await context.bot.get_file(doc.file_id)
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp_path = tmp.name

        await tg_file.download_to_drive(tmp_path)

        # Извлекаем текст
        await safe_edit(msg, f"📎 Извлекаю текст из {filename}...")
        text = extract_text_from_file(tmp_path, filename)

        if not text:
            await safe_edit(msg, 
                f"📎 Файл {filename} получен, но текст извлечь не удалось.\n"
                f"Возможно файл пустой или повреждён."
            )
            return

        char_count = len(text)
        await safe_edit(msg, f"🤖 Анализирую {filename} ({char_count} символов)...")

        # Отправляем в AI
        summary = await _summarize_with_ai(text, filename, context)
        out = f"\U0001f4c4 {filename}\n\n{summary}"
        if len(out) > 4000:
            out = out[:4000] + "\u2026"
        try:
            await safe_edit(msg, out)
        except Exception:
            await update.message.reply_text(out)
    except Exception as e:
        log.exception("on_document error: %r", e)
        _err = f"\u274c Ошибка при обработке файла: {e}"
        try:
            await safe_edit(msg, _err)
        except Exception:
            try:
                await update.message.reply_text(_err)
            except Exception:
                pass
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass



async def _import_ics_birthdays(path: str, update, context) -> None:
    """Импортирует события из .ics: дни рождения и обычные напоминания."""
    import re
    import time as _time
    from datetime import datetime
    from birthday_addon import _load, _save, _next_birthday_ts, MONTHS_RU
    from config import now_utc_ts, wake_poller, TZ
    from zoneinfo import ZoneInfo
    from utils import encode_yearly_spec
    try:
        content = Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        await update.message.reply_text(f"❌ Не удалось прочитать файл: {e}")
        return
    events = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", content, re.DOTALL)
    if not events:
        await update.message.reply_text("❌ В файле не найдено событий.")
        return
    birthdays = _load()
    db        = context.application.bot_data.get("db")
    tz        = TZ
    user_id   = update.effective_user.id
    chat_id   = update.effective_chat.id
    thread_id = getattr(update.effective_message, "message_thread_id", None)
    if db:
        try:
            tz = ZoneInfo(await db.get_user_tz(user_id))
        except Exception:
            pass
    bd_added = []
    bd_skipped = []
    ev_added = []
    ev_skipped = []
    for event in events:
        name_match = re.search(r"SUMMARY:(.+)", event)
        if not name_match:
            continue
        name = name_match.group(1).strip()
        rrule      = re.search(r"RRULE:(.+)", event)
        categories = re.search(r"CATEGORIES:(.+)", event, re.IGNORECASE)
        is_birthday = (
            (categories and "birthday" in categories.group(1).lower()) or
            (rrule and "FREQ=YEARLY" in rrule.group(1).upper() and
             re.search(r"DTSTART[^:]*:(\d{8})(?!\d)", event))
        )
        dt_full = re.search(r"DTSTART[^:]*:(\d{8}T\d{6})", event)
        dt_date = re.search(r"DTSTART[^:]*:(\d{8})(?!T)", event)
        if not dt_full and not dt_date:
            ev_skipped.append(name)
            continue
        if is_birthday:
            name = re.sub(r"^(День рождения:|Birthday:)\s*", "", name, flags=re.IGNORECASE).strip()
            date_str = (dt_full or dt_date).group(1)[:8]
            try:
                year  = int(date_str[:4])
                month = int(date_str[4:6])
                day   = int(date_str[6:8])
            except ValueError:
                bd_skipped.append(name)
                continue
            birth_year = year if 1900 < year < 2020 else None
            if any(b["name"].lower() == name.lower() and b["day"] == day and b["month"] == month for b in birthdays):
                bd_skipped.append(f"{name} {day}.{month:02d} (уже есть)")
                continue
            text = f"🎂 День рождения: {name} — {day} {MONTHS_RU[month]}"
            fire_ts = _next_birthday_ts(day, month, tz)
            birthdays.append({
                "name": name, "day": day, "month": month,
                "birth_year": birth_year, "reminder_text": text,
                "chat_id": chat_id, "thread_id": thread_id, "user_id": user_id,
            })
            if db:
                try:
                    spec = encode_yearly_spec(month, day, "08:00")
                    await db.add_yearly(
                        chat_id=chat_id, user_id=user_id, thread_id=thread_id,
                        text=text, yearly_spec=spec, next_run_utc_ts=fire_ts,
                        created_at_utc_ts=now_utc_ts(),
                    )
                except Exception as e:
                    log.exception("birthday import error for %s: %r", name, e)
                    bd_skipped.append(f"{name} (ошибка)")
                    continue
            bd_added.append(f"{name} — {day} {MONTHS_RU[month]}" + (f" {birth_year}" if birth_year else ""))
        else:
            if dt_full:
                try:
                    naive = datetime.strptime(dt_full.group(1), "%Y%m%dT%H%M%S")
                    dt_local = naive.replace(tzinfo=tz)
                    fire_ts = int(dt_local.timestamp())
                    dt_label = dt_local.strftime("%d.%m.%Y %H:%M")
                except ValueError:
                    ev_skipped.append(name)
                    continue
            else:
                try:
                    naive = datetime.strptime(dt_date.group(1), "%Y%m%d")
                    dt_local = naive.replace(tzinfo=tz).replace(hour=9, minute=0)
                    fire_ts = int(dt_local.timestamp())
                    dt_label = dt_local.strftime("%d.%m.%Y 09:00")
                except ValueError:
                    ev_skipped.append(name)
                    continue
            if fire_ts < _time.time():
                ev_skipped.append(f"{name} (прошедшее {dt_label})")
                continue
            if db:
                try:
                    await db.add_once(
                        chat_id=chat_id, user_id=user_id, thread_id=thread_id,
                        text=f"📌 {name}",
                        next_run_utc_ts=fire_ts,
                        created_at_utc_ts=now_utc_ts(),
                    )
                    ev_added.append(f"{name} — {dt_label}")
                except Exception as e:
                    log.exception("event import error for %s: %r", name, e)
                    ev_skipped.append(f"{name} (ошибка)")
            else:
                ev_skipped.append(f"{name} (нет БД)")
    _save(birthdays)
    if db:
        await wake_poller(context.application)
    out = []
    if bd_added:
        out.append(f"🎂 Дней рождения добавлено: {len(bd_added)}")
        out += [f"  • {a}" for a in bd_added]
    if ev_added:
        out.append(f"\n📌 Событий добавлено: {len(ev_added)}")
        out += [f"  • {a}" for a in ev_added]
    if bd_skipped:
        out.append(f"\n⏭ Пропущено ДР: {len(bd_skipped)}")
        out += [f"  • {s}" for s in bd_skipped]
    if ev_skipped:
        out.append(f"\n⏭ Пропущено событий: {len(ev_skipped)}")
        out += [f"  • {s}" for s in ev_skipped]
    if not bd_added and not ev_added:
        out.append("Ничего не добавлено.")
    await update.message.reply_text("\n".join(out))
    if db:
        await wake_poller(context.application)
    lines_out = []
    if bd_added:
        lines_out.append(f"🎂 Дней рождения добавлено: {len(bd_added)}")
        for a in bd_added:
            lines_out.append(f"  • {a}")
    if ev_added:
        lines_out.append(f"\n📌 Событий добавлено: {len(ev_added)}")
        for a in ev_added:
            lines_out.append(f"  • {a}")
    if bd_skipped:
        lines_out.append(f"\n⏭ Пропущено ДР: {len(bd_skipped)}")
        for s in bd_skipped:
            lines_out.append(f"  • {s}")
    if ev_skipped:
        lines_out.append(f"\n⏭ Пропущено событий: {len(ev_skipped)}")
        for s in ev_skipped:
            lines_out.append(f"  • {s}")
    if not bd_added and not ev_added:
        lines_out.append("Ничего не добавлено.")
    await update.message.reply_text("\n".join(lines_out))

def setup(app: Application) -> None:
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    log.info("file_summary_addon | registered: auto document + photo handler")
