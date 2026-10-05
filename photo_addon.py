"""photo_addon.py — обработка фото в личке: 4 кнопки (Заметка / Vision / Edit / Cancel).

Без локального хранения файлов — только Telegram file_id в notes.json.
Vision: временное скачивание в tempfile + base64 + Groq llama-4-scout, потом удаление файла.
"""
from __future__ import annotations
import json
import logging
from notes_storage import load_notes, save_notes, next_note_id, extract_tags
import os
import time
import tempfile
import base64
from datetime import datetime
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, ContextTypes, MessageHandler, CallbackQueryHandler, filters,
)
from telegram.error import BadRequest

log = logging.getLogger(__name__)

NOTES_PATH = Path("/root/telegram_bot/Data/notes.json")
GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")
VISION_MODEL = "meta-llama/llama-4-scout-17b-16e-instruct"
PHOTO_TTL = 600  # 10 мин на pending state

_PHOTO_KB = InlineKeyboardMarkup([
    [
        InlineKeyboardButton("\U0001f4dd Заметка", callback_data="ph:note"),
        InlineKeyboardButton("\U0001f441 Vision", callback_data="ph:vision"),
    ],
    [
        InlineKeyboardButton("\U0001f4dd Текст с фото → заметка", callback_data="ph:ocr"),
    ],
    [
        InlineKeyboardButton("\U0001F4CE Прикрепить к записи", callback_data="ph:attach"),
    ],
    [
        InlineKeyboardButton("\u2702\ufe0f Редактировать", callback_data="ph:edit"),
        InlineKeyboardButton("\U0001f5d1 Отмена", callback_data="ph:cancel"),
    ],
])


def load_notes() -> list:
    if NOTES_PATH.exists():
        try:
            return json.loads(NOTES_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("notes load failed: %r", e)
    return []


def save_notes(notes: list) -> None:
    NOTES_PATH.write_text(
        json.dumps(notes, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def next_note_id(notes: list) -> int:
    ids = [n.get("id", 0) for n in notes if isinstance(n.get("id"), int)]
    return max(ids, default=0) + 1


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reply на фото пользователя — inline-клавиатура с 4 действиями."""
    msg = update.message
    if not msg or not msg.photo:
        return
    caption = (msg.caption or "").strip()
    # Если подпись начинается с команды напоминания — обработать её как команду
    # (создать напоминание с этим фото как вложением), а не показывать меню фото.
    _cap_low = caption.lower()
    if _cap_low.startswith("/rem ") or _cap_low.startswith("/rem@"):
        try:
            from rem_handlers import cmd_rem
            # вычленяем аргументы после "/rem" и подставляем в context.args
            _parts = caption.split(maxsplit=1)
            context.args = _parts[1].split() if len(_parts) > 1 else []
            # Фото = содержание напоминания: если в подписи только время без
            # текста ("/rem через 5 секунд"), парсер не упадёт на require_text —
            # подставится дефолт "Напоминаю".
            context.chat_data["_rem_default_text"] = "📷 Фото"
            try:
                await cmd_rem(update, context)
            finally:
                context.chat_data.pop("_rem_default_text", None)
            return
        except Exception:
            import logging
            logging.exception("photo caption /rem handling failed")
            # при сбое — падаем в обычное меню фото ниже
    text = "\U0001f4f8 Что сделать с фото?"
    if caption:
        snippet = caption[:120] + ("…" if len(caption) > 120 else "")
        text += f"\n\n<i>Подпись: {snippet}</i>"
    try:
        await msg.reply_text(text, parse_mode="HTML", reply_markup=_PHOTO_KB)
    except BadRequest as e:
        # Race: оригинальное сообщение могло быть удалено
        if "Message to be replied not found" in str(e):
            await context.bot.send_message(
                chat_id=msg.chat.id,
                text=text,
                parse_mode="HTML",
                reply_markup=_PHOTO_KB,
                message_thread_id=getattr(msg, "message_thread_id", None),
            )
        else:
            raise


def _extract_src_photo(query) -> tuple[str, str] | None:
    """Из callback вытаскиваем file_id оригинального фото и caption."""
    src = query.message.reply_to_message
    if not src or not src.photo:
        return None
    return src.photo[-1].file_id, (src.caption or "").strip()


def _prep_image_b64(raw: bytes) -> str:
    """Подготовка фото для OCR/Vision: EXIF-поворот, нормализация размера
    (длинная сторона 1000..1600px, JPEG < ~3МБ под лимит Groq 4МБ base64),
    мягкий autocontrast + резкость. При любой ошибке — исходные байты as-is."""
    import base64 as _b64
    try:
        import io
        from PIL import Image, ImageOps, ImageFilter
        try:
            RES = Image.Resampling.LANCZOS
        except AttributeError:
            RES = Image.LANCZOS
        im = Image.open(io.BytesIO(raw))
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        long_side = max(im.size)
        if long_side < 1000:
            sc = 1000 / long_side
            im = im.resize((round(im.width * sc), round(im.height * sc)), RES)
        elif long_side > 1600:
            sc = 1600 / long_side
            im = im.resize((round(im.width * sc), round(im.height * sc)), RES)
        im = ImageOps.autocontrast(im, cutoff=1)
        im = im.filter(ImageFilter.UnsharpMask(radius=1.5, percent=120, threshold=3))
        data = None
        for q in (90, 80, 70, 60):
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="JPEG", quality=q, optimize=True)
            data = buf.getvalue()
            if len(data) <= 2_900_000:
                break
        return _b64.b64encode(data).decode("ascii")
    except Exception:
        return _b64.b64encode(raw).decode("ascii")


async def _ocr_extract(context, file_id: str) -> str:
    """OCR в два прохода: распознавание + скептическая самопроверка по тому же фото."""
    p1 = (
        "Это фото документа или записки на РУССКОМ языке — текст может быть ПЕЧАТНЫМ "
        "или РУКОПИСНЫМ (в том числе прописью). Транскрибируй ВЕСЬ текст дословно, "
        "строку за строкой, сохраняя порядок и переносы строк. ВАЖНО: выписывай ровно "
        "те буквы, которые реально видишь. НЕ заменяй непонятное или незнакомое слово "
        "на похожее знакомое — передай точные буквы, даже если слово кажется странным. "
        "Не описывай изображение и не добавляй комментарии. Выведи только сам текст. "
        "Если текста нет — напиши: (текст не найден)."
    )
    draft = (await _vision_describe(context, file_id, p1, max_tokens=2000, temperature=0.0) or "").strip()
    if not draft or draft.lower().startswith("(текст"):
        return draft
    p2 = (
        "Ниже черновик распознавания текста с ЭТОГО фото. Перечитай изображение заново, "
        "слово за словом, буква за буквой. Черновик мог ПОДОГНАТЬ непонятные слова под "
        "похожие знакомые — если буквы в черновике не совпадают с тем, что реально "
        "написано, исправь на фактические буквы. Особое внимание рукописным/прописным "
        "словам. Сохрани переносы строк. Верни ТОЛЬКО итоговый текст, без пояснений "
        "и префиксов.\n\n=== ЧЕРНОВИК ===\n" + draft
    )
    try:
        fixed = (await _vision_describe(context, file_id, p2, max_tokens=2000, temperature=0.0) or "").strip()
    except Exception:
        return draft
    if not fixed or len(fixed) < len(draft) * 0.5:
        return draft
    return fixed


async def _vision_describe(context, file_id: str, prompt: str, max_tokens: int = 800, temperature: float = 0.3) -> str:
    """Скачать фото из TG, base64, отправить в Groq Vision, вернуть текст."""
    try:
        key = GROQ_KEY_PATH.read_text(encoding="utf-8").strip()
    except Exception:
        raise RuntimeError("groq_key.txt не найден")
    if not key:
        raise RuntimeError("groq_key.txt пуст")
    f = await context.bot.get_file(file_id)
    fd, tmp_path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        await f.download_to_drive(tmp_path)
        with open(tmp_path, "rb") as img:
            raw_bytes = img.read()
        b64 = _prep_image_b64(raw_bytes)
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
    from groq import AsyncGroq
    client = AsyncGroq(api_key=key, timeout=45.0)
    resp = await client.chat.completions.create(
        model=VISION_MODEL,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt or "Опиши что на фото подробно. Если есть текст — процитируй."},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ],
        }],
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return resp.choices[0].message.content.strip()


async def on_photo_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """note / vision / edit / cancel."""
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]

    src = _extract_src_photo(query)
    if not src:
        try:
            await query.edit_message_text("\u274c Исходное фото уже не найдено.")
        except Exception:
            pass
        return
    file_id, caption = src

    if action == "cancel":
        try:
            await query.delete_message()
        except Exception:
            try:
                await query.edit_message_text("\U0001f5d1 Отменено.")
            except Exception:
                pass
        return

    if action == "attach":
        try:
            from attach_file_addon import start_attach_for_photo
            await start_attach_for_photo(update, context, file_id)
        except Exception as e:
            log.warning("ph:attach failed: %r", e)
            try:
                await query.edit_message_text("\u274c Не удалось начать прикрепление.")
            except Exception:
                pass
        return
    if action == "note":
        notes = load_notes()
        new_id = next_note_id(notes)
        note = {
            "id": new_id,
            "text": caption or "\U0001f4f8 Фото",
            "photo_file_id": file_id,
            "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "tags": [],
            "pinned": False,
            "source": "photo",
            "user_id": int(update.effective_user.id),
        }
        notes.append(note)
        save_notes(notes)
        preview = (caption or "\U0001f4f8 Фото")[:80]
        await query.edit_message_text(
            f"\U0001f4dd Заметка #{new_id} сохранена\n<i>{preview}</i>",
            parse_mode="HTML",
        )
        return

    if action == "ocr":
        try:
            await query.edit_message_text("\U0001f50e Распознаю текст…")
        except Exception:
            pass
        try:
            ocr_text = (await _ocr_extract(context, file_id) or "").strip()
        except Exception as e:
            log.warning("ocr error: %r", e)
            try:
                await query.edit_message_text(f"\u274c OCR не сработал: {e}")
            except Exception:
                pass
            return
        ocr_text = ocr_text or "(текст не распознан)"
        context.user_data["photo_ocr_preview"] = {
            "file_id": file_id, "text": ocr_text, "ts": time.time(),
        }
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("\U0001f4be Сохранить", callback_data="ph:ocrsave"),
             InlineKeyboardButton("\u270f\ufe0f Редактировать", callback_data="ph:ocredit")],
            [InlineKeyboardButton("\U0001f4cb В задачи", callback_data="ph:ocrtodo"),
             InlineKeyboardButton("\u23f0 В напоминание", callback_data="ph:ocrrem")],
            [InlineKeyboardButton("\U0001f5d1 Отмена", callback_data="ph:ocrcancel")],
        ])
        try:
            await query.edit_message_text(
                f"\U0001f50e Распознанный текст:\n\n{ocr_text[:3500]}\n\nСохранить как заметку?",
                reply_markup=kb,
            )
        except Exception:
            pass
        return

    if action == "vision":
        try:
            await query.edit_message_text("\U0001f441 Анализирую фото…")
        except Exception:
            pass
        try:
            description = await _vision_describe(context, file_id, caption)
        except Exception as e:
            log.warning("vision error: %r", e)
            try:
                await query.edit_message_text(f"\u274c Vision не сработал: {e}")
            except Exception:
                pass
            return
        # State для последующей кнопки "Сохранить с описанием"
        context.user_data["photo_vision_pending"] = {
            "file_id": file_id,
            "description": description,
            "ts": time.time(),
        }
        save_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("\U0001f4dd Сохранить с описанием", callback_data="ph:savevision"),
        ]])
        body = description[:3500]
        try:
            await query.edit_message_text(
                f"\U0001f441 <b>Vision:</b>\n\n{body}",
                parse_mode="HTML",
                reply_markup=save_kb,
            )
        except BadRequest as e:
            # Если HTML escape сломался на спецсимволах в описании — отправим без parse_mode
            log.warning("vision edit_message_text failed: %r", e)
            try:
                await query.edit_message_text(
                    f"\U0001f441 Vision:\n\n{body}",
                    reply_markup=save_kb,
                )
            except Exception:
                pass
        return

    if action == "edit":
        # Stability AI: 1 кредит остался, 3 кредита/картинка → заглушка
        await query.edit_message_text(
            "\u2702\ufe0f Stability AI: на балансе 1 кредит, минимум 3 для генерации.\n"
            "Пополни на platform.stability.ai → потом /pe с подписью."
        )
        return


async def on_photo_savevision_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка после Vision — сохранить описание как заметку с фото."""
    query = update.callback_query
    await query.answer()
    pending = context.user_data.get("photo_vision_pending")
    if not pending or time.time() - pending.get("ts", 0) > PHOTO_TTL:
        context.user_data.pop("photo_vision_pending", None)
        try:
            await query.edit_message_text("\u274c Описание устарело (>10 мин).")
        except Exception:
            pass
        return
    notes = load_notes()
    new_id = next_note_id(notes)
    note = {
        "id": new_id,
        "text": pending["description"][:3000],
        "photo_file_id": pending["file_id"],
        "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "tags": ["vision"],
        "pinned": False,
        "source": "photo_vision",
        "user_id": int(update.effective_user.id),
    }
    notes.append(note)
    save_notes(notes)
    context.user_data.pop("photo_vision_pending", None)
    try:
        await query.edit_message_text(f"\U0001f4dd Заметка #{new_id} сохранена с Vision-описанием")
    except Exception:
        pass


def _save_ocr_note(text: str, file_id: str, uid: int) -> int:
    notes = load_notes()
    nid = next_note_id(notes)
    notes.append({
        "id": nid,
        "text": (text or "(пусто)")[:4000],
        "photo_file_id": file_id,
        "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "tags": [],
        "pinned": False,
        "source": "photo_ocr",
        "user_id": int(uid),
    })
    save_notes(notes)
    return nid


async def on_photo_ocr_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Превью OCR: Сохранить / Редактировать / Отмена."""
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]
    if action == "ocrcancel":
        context.user_data.pop("photo_ocr_preview", None)
        try:
            await query.delete_message()
        except Exception:
            try:
                await query.edit_message_text("\U0001f5d1 Отменено.")
            except Exception:
                pass
        return
    prev = context.user_data.get("photo_ocr_preview")
    if not prev or time.time() - prev.get("ts", 0) > PHOTO_TTL:
        context.user_data.pop("photo_ocr_preview", None)
        try:
            await query.edit_message_text("\u274c Распознанный текст устарел (>10 мин).")
        except Exception:
            pass
        return
    if action == "ocrtodo":
        import todo_addon as _t
        _data = _t._load()
        _tasks = _t._get_list(_data, update.effective_user.id, _t.DEFAULT_LIST)  # раньше падало: не хватало аргумента
        _pr, _txt = _t._parse_priority(prev["text"])
        _task = {
            "id": _t._next_id(_tasks),
            "text": _txt or prev["text"],
            "priority": _pr,
            "done": False,
            "created_at": datetime.now(tz=_t.TZ).strftime("%Y-%m-%d %H:%M"),
        }
        _tasks.append(_task)
        _t._save(_data)
        context.user_data.pop("photo_ocr_preview", None)
        try:
            await query.edit_message_text(f"\U0001f4cb Задача добавлена в «{_t.DEFAULT_LIST}»:\n\n{_task['text'][:600]}")
        except Exception:
            pass
        return
    if action == "ocrrem":
        res = None
        try:
            from remind_addon import create_reminder_from_text
            _chat_id = query.message.chat_id
            _user_id = update.effective_user.id
            _thread_id = getattr(query.message, "message_thread_id", None)
            res = await create_reminder_from_text(context.application, _chat_id, _user_id, _thread_id, prev["text"])
        except Exception as e:
            log.warning("ocr->rem error: %r", e)
            res = None
        if not res:
            try:
                await query.message.reply_text("\u23f0 Не нашёл дату/время в тексте. Поправь через \u270f\ufe0f или сохрани как заметку.")
            except Exception:
                pass
            return
        rid, dt_local, rtext = res
        context.user_data.pop("photo_ocr_preview", None)
        kb_rem = None
        try:
            from bot import reminder_actions_kb
            kb_rem = reminder_actions_kb(rid, rtext, include_hide=True)
        except Exception:
            kb_rem = None
        try:
            await query.edit_message_text(
                f"\u23f0 Напоминание #{rid}: {dt_local.strftime('%d.%m.%Y %H:%M')}\n{rtext}",
                reply_markup=kb_rem,
            )
        except Exception:
            pass
        return
    if action == "ocrsave":
        nid = _save_ocr_note(prev["text"], prev["file_id"], update.effective_user.id)
        context.user_data.pop("photo_ocr_preview", None)
        try:
            await query.edit_message_text(f"\U0001f4dd Заметка #{nid} сохранена:\n\n{prev['text'][:600]}")
        except Exception:
            pass
        return
    if action == "ocredit":
        context.user_data["photo_ocr_edit"] = {"file_id": prev["file_id"], "ts": time.time()}
        kb = None
        try:
            from telegram import CopyTextButton
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(
                "\U0001f4cb Скопировать текст", copy_text=CopyTextButton(text=prev["text"][:256]))]])
        except Exception:
            kb = None
        context.user_data.pop("photo_ocr_preview", None)
        try:
            await query.edit_message_text(
                f"\u270f\ufe0f Текущий разбор:\n\n{prev['text'][:3500]}\n\n"
                "Пришлите исправленный вариант следующим сообщением (10 мин). "
                "Текст выше можно выделить и скопировать.",
                reply_markup=kb,
            )
        except Exception:
            pass
        return


async def on_photo_ocr_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Захват исправленного текста после кнопки Редактировать (OCR-превью)."""
    ed = context.user_data.get("photo_ocr_edit")
    if not ed:
        return
    if time.time() - ed.get("ts", 0) > PHOTO_TTL:
        context.user_data.pop("photo_ocr_edit", None)
        return
    msg = update.message
    if not msg or not msg.text:
        return
    new_text = msg.text.strip()
    context.user_data.pop("photo_ocr_edit", None)
    nid = _save_ocr_note(new_text, ed["file_id"], update.effective_user.id)
    try:
        await msg.reply_text(f"\U0001f4dd Заметка #{nid} сохранена с исправленным текстом:\n\n{new_text[:600]}")
    except Exception:
        pass
    from telegram.ext import ApplicationHandlerStop
    raise ApplicationHandlerStop


def setup(app: Application, group: int = 0) -> None:
    """Меню по фото во всех чатах (бот персональный, доступ через middleware)."""
    app.add_handler(
        MessageHandler(filters.PHOTO, on_photo),
        group=-1,
    )
    app.add_handler(
        CallbackQueryHandler(on_photo_callback, pattern=r"^ph:(note|vision|edit|cancel|ocr)$"),
        group=-1,
    )
    app.add_handler(
        CallbackQueryHandler(on_photo_savevision_cb, pattern=r"^ph:savevision$"),
        group=-1,
    )
    app.add_handler(
        CallbackQueryHandler(on_photo_ocr_cb, pattern=r"^ph:(ocrsave|ocredit|ocrcancel|ocrtodo|ocrrem)$"),
        group=-1,
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_photo_ocr_text),
        group=-1,
    )
