"""Хранилище паролей.

Записи шифруются AES-GCM. Ключ выводится из мастер-пароля через scrypt;
сам мастер-пароль нигде не хранится — только соль и проверочный блок.
Сессия живёт в памяти процесса VAULT_TTL секунд и слетает при рестарте.

Команды: /vault_init /vault_unlock /vault_lock /vault_add /vault /vault_del
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from config import is_allowed

log = logging.getLogger(__name__)

DB_PATH = Path("/root/telegram_bot/Data/vault.db")
PBKDF2_ITERS = 600000     # должно совпадать с MiniApp (WebCrypto)
VAULT_TTL = 604800        # неделя (слетает при рестарте бота)
MSG_TTL = 30              # через сколько удалять сообщение с паролем
_SESSIONS: dict[int, tuple[bytes, float]] = {}   # user_id -> (key, expires_ts)


# ── БД ────────────────────────────────────────────────────────────
def _conn() -> sqlite3.Connection:
    first = not DB_PATH.exists()
    c = sqlite3.connect(str(DB_PATH))
    c.execute("CREATE TABLE IF NOT EXISTS meta (user_id INTEGER PRIMARY KEY, salt BLOB, check_blob BLOB)")
    c.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY AUTOINCREMENT, "
              "user_id INTEGER, title TEXT, nonce BLOB, blob BLOB, created INTEGER)")
    try:
        c.execute("ALTER TABLE meta ADD COLUMN hint TEXT")
    except Exception:
        pass          # колонка уже есть
    c.commit()
    if first:
        try:
            os.chmod(DB_PATH, 0o600)
        except Exception:
            pass
    return c


# ── Криптография ──────────────────────────────────────────────────
def _derive(password: str, salt: bytes) -> bytes:
    """PBKDF2-HMAC-SHA256, 600k итераций (рекомендация OWASP 2023).

    Не scrypt, потому что WebCrypto в браузере умеет только PBKDF2 —
    а MiniApp расшифровывает записи локально, не отправляя пароль на сервер."""
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32,
                     salt=salt, iterations=PBKDF2_ITERS)
    return kdf.derive(password.encode())


def _encrypt(key: bytes, plaintext: str) -> tuple[bytes, bytes]:
    nonce = os.urandom(12)
    return nonce, AESGCM(key).encrypt(nonce, plaintext.encode(), None)


def _decrypt(key: bytes, nonce: bytes, blob: bytes) -> str:
    return AESGCM(key).decrypt(nonce, blob, None).decode()


def _session_key(user_id: int) -> Optional[bytes]:
    rec = _SESSIONS.get(user_id)
    if not rec:
        return None
    key, exp = rec
    if time.time() > exp:
        _SESSIONS.pop(user_id, None)
        return None
    return key


# ── Вспомогательное ───────────────────────────────────────────────
async def _autodelete(context, chat_id: int, message_id: int, delay: int = MSG_TTL) -> None:
    await asyncio.sleep(delay)
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def _drop(update: Update, context=None) -> None:
    """Удаляет сообщение пользователя (в нём мог быть пароль)."""
    if context is not None:
        try:
            context.user_data["_vault_thread"] = getattr(
                update.effective_message, "message_thread_id", None)
        except Exception:
            pass
    try:
        await update.effective_message.delete()
    except Exception:
        pass


async def _send(update, context, text: str):
    """Ответ в тот же топик, откуда пришла команда."""
    thread = None
    try:
        thread = context.user_data.get("_vault_thread")
    except Exception:
        pass
    if thread is None:
        thread = getattr(update.effective_message, "message_thread_id", None)
    m = await context.bot.send_message(
        chat_id=update.effective_chat.id, text=text, message_thread_id=thread)
    try:
        context.application.create_task(
            _autodelete(context, m.chat_id, m.message_id, MSG_TTL))
    except Exception:
        pass
    return m


async def _reply_temp(update, context, text: str, delay: int = MSG_TTL):
    m = await update.effective_message.reply_text(text)
    context.application.create_task(_autodelete(context, m.chat_id, m.message_id, delay))
    return m


# ── Команды ───────────────────────────────────────────────────────

def _seq_items(c, uid):
    """Записи по порядку добавления. Возвращает [(seq, id, title), ...]

    Нумерация сквозная 1..N — не совпадает с id в базе,
    зато без пропусков после удалений."""
    rows = c.execute(
        "SELECT id, title FROM items WHERE user_id=? ORDER BY id", (uid,)
    ).fetchall()
    return [(i + 1, r[0], r[1]) for i, r in enumerate(rows)]



_VAULT_CLEAN = True   # все сообщения хранилища самоудаляются


async def _reply_clean(update, context, text: str, delay: int = MSG_TTL):
    """Ответ, который сам исчезнет. Команды хранилища не должны
    оставаться в истории чата, даже если в них нет паролей."""
    m = await update.effective_message.reply_text(text)
    context.application.create_task(
        _autodelete(context, m.chat_id, m.message_id, delay))
    return m


async def cmd_init(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update.effective_user.id, context.application.bot_data):
        return
    uid = update.effective_user.id
    args = context.args
    await _drop(update, context)
    if not args:
        await _send(update, context, 
            "Задать мастер-пароль:\n/vault_init <пароль>\n\n"
            "Сообщение с паролем удалится сразу. Пароль нигде не сохраняется —"
            " если забудешь, данные восстановить нельзя.")
        return
    password = " ".join(args)
    if len(password) < 8:
        await _send(update, context, "Мастер-пароль короче 8 символов — слишком слабый.")
        return
    c = _conn()
    try:
        if c.execute("SELECT 1 FROM meta WHERE user_id=?", (uid,)).fetchone():
            await _send(update, context, 
                "Мастер-пароль уже задан. Смена пока не поддерживается.")
            return
        salt = os.urandom(16)
        key = _derive(password, salt)
        nonce, blob = _encrypt(key, "vault-ok")
        c.execute("INSERT INTO meta (user_id, salt, check_blob) VALUES (?,?,?)",
                  (uid, salt, nonce + blob))
        c.commit()
    finally:
        c.close()
    _SESSIONS[uid] = (key, time.time() + VAULT_TTL)
    await _send(update, context, 
        "Хранилище создано.\n" "Список названий открыт на неделю. Пароли в MiniApp — 2 часа.\n\n"
        "/vault_add <название> | <логин> | <пароль>\n"
        "/vault — список\n/vault_lock — заблокировать")


async def cmd_unlock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update.effective_user.id, context.application.bot_data):
        return
    uid = update.effective_user.id
    args = context.args
    await _drop(update, context)
    if not args:
        await _send(update, context, "/vault_unlock <мастер-пароль>")
        return
    c = _conn()
    try:
        row = c.execute("SELECT salt, check_blob FROM meta WHERE user_id=?", (uid,)).fetchone()
    finally:
        c.close()
    if not row:
        await _send(update, context, "Хранилище не создано. Начни с /vault_init")
        return
    salt, check = row
    key = _derive(" ".join(args), salt)
    try:
        _decrypt(key, check[:12], check[12:])
    except Exception:
        _h = None
        try:
            _c2 = _conn()
            _r2 = _c2.execute("SELECT hint FROM meta WHERE user_id=?", (uid,)).fetchone()
            _c2.close()
            _h = _r2[0] if _r2 else None
        except Exception:
            pass
        msg = "Неверный мастер-пароль."
        if _h:
            msg += f"\n\nПодсказка: {_h}"
        await _send(update, context, msg)
        return
    _SESSIONS[uid] = (key, time.time() + VAULT_TTL)
    await _send(update, context, "Разблокировано.\n" "Список названий открыт на неделю. Пароли в MiniApp — 2 часа.")


async def cmd_lock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update.effective_user.id, context.application.bot_data):
        return
    _SESSIONS.pop(update.effective_user.id, None)
    await _drop(update, context)
    await _send(update, context, "Заблокировано.")


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """_NO_ADD: добавление через бота отключено.

    Пароль в команде шёл бы открытым текстом через Telegram.
    В MiniApp шифрование происходит на устройстве."""
    if not is_allowed(update.effective_user.id, context.application.bot_data):
        return
    await _drop(update, context)
    await _send(update, context,
                "Добавление через бота отключено.\n\n"
                "Открой MiniApp -> Пароли -> «+ Добавить»:\n"
                "там шифрование идёт на устройстве,\n"
                "пароль не проходит через Telegram.")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update.effective_user.id, context.application.bot_data):
        return
    uid = update.effective_user.id
    args = context.args
    await _drop(update, context)
    key = _session_key(uid)
    if not key:
        await _send(update, context, "Заблокировано. /vault_unlock пароль")
        return
    c = _conn()
    try:
        if args:
            try:
                item_id = int(args[0].lstrip("#"))
            except ValueError:
                await _send(update, context, "/vault номер")
                return
            # _NO_SHOW: содержимое через бота не выдаём.
            # Пароль прошёл бы открытым текстом через Telegram
            # и полежал в памяти процесса. В MiniApp расшифровка
            # идёт на устройстве - там и смотреть.
            _seq = _seq_items(c, uid)
            _match = [x for x in _seq if x[0] == item_id]
            if not _match:
                await _send(update, context, "Не найдено.")
                return
            await _send(update, context,
                        f"{item_id}. {_match[0][2]}\n\n"
                        "Показ пароля в боте отключён.\n"
                        "Открой MiniApp -> Пароли: там расшифровка\n"
                        "идёт на устройстве, пароль не покидает телефон.")
            return
        rows = _seq_items(c, uid)
    finally:
        c.close()
    if not rows:
        await _send(update, context, "Пусто. /vault_add название | логин | пароль")
        return
    # Список может перерасти лимит Telegram в 4096 символов,
    # поэтому режем на несколько сообщений.
    _CHUNK = 3500
    _parts: list[str] = []
    _buf = ""
    for seq, _rid, title in rows:
        _line = f"{seq}. {title}\n"
        if len(_buf) + len(_line) > _CHUNK:
            _parts.append(_buf.rstrip())
            _buf = ""
        _buf += _line
    if _buf.strip():
        _parts.append(_buf.rstrip())
    if not _parts:
        _parts = [""]
    _total = len(_parts)
    for _i, _chunk in enumerate(_parts, 1):
        _head = f"Записей: {len(rows)}" if _i == 1 else ""
        if _total > 1:
            _head = (_head + f" ({_i}/{_total})").strip()
        _tail = "\n\n/vault номер — показать" if _i == _total else ""
        _msg = (f"{_head}\n\n{_chunk}" if _head else _chunk) + _tail
        await _send(update, context, _msg)


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update.effective_user.id, context.application.bot_data):
        return
    uid = update.effective_user.id
    await _drop(update, context)
    if not context.args:
        await _send(update, context, "/vault_del номер")
        return
    try:
        item_id = int(context.args[0].lstrip("#"))
    except ValueError:
        await _send(update, context, "/vault_del номер")
        return
    c = _conn()
    try:
        _seq = _seq_items(c, uid)
        _match = [x for x in _seq if x[0] == item_id]
        if not _match:
            n = 0
        else:
            cur = c.execute("DELETE FROM items WHERE id=? AND user_id=?",
                            (_match[0][1], uid))
            c.commit()
            n = cur.rowcount
    finally:
        c.close()
    await _send(update, context, "Удалено." if n else "Не найдено.")


async def cmd_passwd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Смена мастер-пароля: /vault_passwd старый | новый"""
    if not is_allowed(update.effective_user.id, context.application.bot_data):
        return
    uid = update.effective_user.id
    raw = " ".join(context.args)
    await _drop(update, context)
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        await _send(
            update, context,
            "Формат: /vault_passwd старый | новый\n\n"
            "Пароли уйдут в Telegram и останутся на его серверах. "
            "Надёжнее сменить в MiniApp: вкладка «Пароли» → кнопка ключа.")
        return
    old_pw, new_pw = parts
    if len(new_pw) < 8:
        await _send(update, context, "Новый пароль короче 8 символов - слишком слабый.")
        return
    c = _conn()
    try:
        row = c.execute("SELECT salt, check_blob FROM meta WHERE user_id=?", (uid,)).fetchone()
        if not row:
            await _send(update, context, "Хранилище не создано. /vault_init")
            return
        salt, check = row
        old_key = _derive(old_pw, salt)
        try:
            _decrypt(old_key, check[:12], check[12:])
        except Exception:
            await _send(update, context, "Старый мастер-пароль неверен.")
            return
        items = c.execute("SELECT id, nonce, blob FROM items WHERE user_id=?", (uid,)).fetchall()
        plain = []
        for item_id, nonce, blob in items:
            try:
                plain.append((item_id, _decrypt(old_key, nonce, blob)))
            except Exception:
                await _send(update, context,
                            f"Запись #{item_id} не расшифровалась. Смена отменена, данные не тронуты.")
                return
        new_salt = os.urandom(16)
        new_key = _derive(new_pw, new_salt)
        n_nonce, n_blob = _encrypt(new_key, "vault-ok")
        c.execute("BEGIN")
        for item_id, text in plain:
            nn, nb = _encrypt(new_key, text)
            c.execute("UPDATE items SET nonce=?, blob=? WHERE id=? AND user_id=?",
                      (nn, nb, item_id, uid))
        c.execute("UPDATE meta SET salt=?, check_blob=? WHERE user_id=?",
                  (new_salt, n_nonce + n_blob, uid))
        c.commit()
    except Exception as e:
        try:
            c.rollback()
        except Exception:
            pass
        log.exception("vault passwd change failed")
        await _send(update, context, f"Ошибка, данные не изменены: {type(e).__name__}")
        return
    finally:
        c.close()
    _SESSIONS[uid] = (new_key, time.time() + VAULT_TTL)
    await _send(update, context,
                f"Мастер-пароль изменён. Перешифровано записей: {len(plain)}.\n"
                "Хранилище разблокировано.\n" "Список названий открыт на неделю. Пароли в MiniApp — 2 часа.")


async def cmd_hint(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Подсказка к мастер-паролю: /vault_hint [текст]

    Хранится В ОТКРЫТОМ ВИДЕ — это намёк для владельца, а не часть секрета.
    Формулируй так, чтобы посторонний по ней пароль не восстановил."""
    if not is_allowed(update.effective_user.id, context.application.bot_data):
        return
    uid = update.effective_user.id
    text = " ".join(context.args).strip()
    await _drop(update, context)
    c = _conn()
    try:
        row = c.execute("SELECT hint FROM meta WHERE user_id=?", (uid,)).fetchone()
        if row is None:
            await _send(update, context, "Хранилище не создано. /vault_init")
            return
        if not text:
            cur = row[0]
            await _send(update, context,
                f"Подсказка: {cur}" if cur else
                "Подсказки нет.\n/vault_hint текст — задать\n\n"
                "Она хранится открыто, поэтому пусть будет намёком,\n"
                "понятным только тебе.")
            return
        c.execute("UPDATE meta SET hint=? WHERE user_id=?", (text[:200], uid))
        c.commit()
    finally:
        c.close()
    await _send(update, context, "Подсказка сохранена.")


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("vault_init", cmd_init))
    app.add_handler(CommandHandler("vault_unlock", cmd_unlock))
    app.add_handler(CommandHandler("vault_lock", cmd_lock))
    app.add_handler(CommandHandler("vault_add", cmd_add))
    app.add_handler(CommandHandler("vault", cmd_list))
    app.add_handler(CommandHandler("vault_del", cmd_del))
    app.add_handler(CommandHandler("vault_passwd", cmd_passwd))
    app.add_handler(CommandHandler("vault_hint", cmd_hint))
    log.info("vault_addon | registered: /vault /vault_init /vault_unlock /vault_lock /vault_add /vault_del /vault_passwd")
