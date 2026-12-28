"""
shared_addon.py — общие списки между пользователями (Telegram-часть).

Команды:
  /share <название> [дела]     — создать общий список (по умолчанию «покупки») и пригласить людей
  /lists                       — мои общие списки и входящие приглашения
  /sadd <список>: <пункты>     — добавить пункты; список — номер из /lists или начало названия
                                 («/sadd продукты: молоко, хлеб», «/sadd 1 молоко»)

Логика и хранение — shared_core.py (stdlib, общий с dashboard/MiniApp).
Уведомления: тик каждые 5 с — приглашения сразу, изменения одной сводкой
после короткой паузы с пределом ожидания; автору свои действия не приходят;
владельцу — в топик общих списков, остальным участникам — в ЛС;
в тихие часы — без звука.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.error import Forbidden, RetryAfter
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import config
import shared_core as C
from config import is_allowed

log = logging.getLogger("shared_addon")

OWNER_ID = 507121583
OWNER_CHAT = -1003710661511
OWNER_THREAD = 14708
TICK_SEC = 5
MAX_ITEM_BUTTONS = 40

USAGE = ("👥 <b>Общие списки</b>\n"
         "<code>/share продукты</code> — создать список покупок и позвать людей\n"
         "<code>/share ремонт дела</code> — список дел\n"
         "<code>/lists</code> — мои списки\n"
         "<code>/sadd продукты: молоко, хлеб</code> — добавить пункты")


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _short(s: str, n: int = 38) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


# ─────────────────────────────────────────────
#  Рендер
# ─────────────────────────────────────────────

def render_overview(data: dict) -> tuple[str, Optional[Kb]]:
    lines, rows = ["👥 <b>Общие списки</b>"], []
    for inv in data["invites"]:
        lines.append(f"\n✉️ {_esc(inv['invited_by'])} зовёт в «{_esc(inv['title'])}»")
        rows.append([Btn(f"✅ Вступить в «{_short(inv['title'], 20)}»", callback_data=f"sh:acc:{inv['id']}"),
                     Btn("Отказаться", callback_data=f"sh:dec:{inv['id']}")])
    if not data["lists"] and not data["invites"]:
        return "👥 Общих списков пока нет.\n\n" + USAGE.split("\n", 1)[1], None
    if data["lists"]:
        lines.append("")
    for i, l in enumerate(data["lists"], 1):
        who = ", ".join(m["name"] for m in l["members"] if not m["me"] and m["status"] == "active") or "только ты"
        lines.append(f"{i}. <b>{_esc(l['title'])}</b> — {l['open']} открыто · {_esc(who)}")
        rows.append([Btn(f"{i}. {_short(l['title'], 30)} · {_short(who, 40)}", callback_data=f"sh:open:{l['id']}")])
    return "\n".join(lines), Kb(rows) if rows else None


def render_list(d: dict) -> tuple[str, Kb]:
    who = ", ".join(m["name"] + ("" if m["status"] == "active" else " (приглашён)")
                    for m in d["members"])
    icon = "🛒" if d["kind"] == "shop" else "✅"
    open_items = [i for i in d["items"] if not i["done"]]
    done_items = [i for i in d["items"] if i["done"]]
    lines = [f"{icon} <b>{_esc(d['title'])}</b>", f"👥 {_esc(who)}", ""]
    if not d["items"]:
        lines.append(f"Пусто. Добавить: <code>/sadd {_esc(d['title'])}: молоко, хлеб</code>")
    rows = []
    group_names = {group['id']: group['title'] for group in d.get('groups', [])}
    for it in (open_items + done_items)[:MAX_ITEM_BUTTONS]:
        mark = "☑️" if it["done"] else "⬜️"
        group = group_names.get(it.get('group_id'))
        caption = (_short(group, 20) + ' · ' if group else '') + C.item_caption(it, d['kind'])
        rows.append([Btn(f"{mark} {_short(caption)}",
                         callback_data=f"sh:d:{it['id']}:{0 if it['done'] else 1}:{d['id']}")])
    if len(d["items"]) > MAX_ITEM_BUTTONS:
        lines.append(f"Показаны первые {MAX_ITEM_BUTTONS} — остальные в MiniApp.")
    lines.append(f"Осталось: {len(open_items)} из {len(d['items'])}" if d["items"] else "")
    ctl = [Btn("🔄", callback_data=f"sh:open:{d['id']}")]
    if done_items:
        ctl.append(Btn(f"🧹 Убрать ✓ ({len(done_items)})", callback_data=f"sh:clr:{d['id']}"))
    ctl.append(Btn("🔔" if d["muted"] else "🔕", callback_data=f"sh:mute:{d['id']}:{0 if d['muted'] else 1}"))
    rows.append(ctl)
    bottom = []
    if d["role"] == "owner":
        bottom.append(Btn("➕ Позвать", callback_data=f"sh:who:{d['id']}"))
    bottom.append(Btn("« Списки", callback_data="sh:all"))
    rows.append(bottom)
    return "\n".join(l for l in lines if l is not None).rstrip(), Kb(rows)


def _invite_kb(lid: int, uid: int) -> Optional[Kb]:
    people = C.invitable(lid, uid)
    if not people:
        return None
    rows = [[Btn(f"➕ {p['name']}", callback_data=f"sh:inv:{lid}:{p['uid']}")] for p in people[:12]]
    rows.append([Btn("Готово", callback_data=f"sh:open:{lid}")])
    return Kb(rows)


# ─────────────────────────────────────────────
#  Команды
# ─────────────────────────────────────────────

def _ok(update: Update, context) -> Optional[int]:
    u = update.effective_user
    if not u or not update.effective_message or not is_allowed(u.id, context.application.bot_data):
        return None
    return u.id


async def _reply(update, context, text, **kwargs):
    """Владельцу — в топик общих списков, участнику — в его текущий чат."""
    if update.effective_user.id == OWNER_ID:
        return await context.bot.send_message(OWNER_CHAT, text, message_thread_id=OWNER_THREAD, **kwargs)
    return await update.effective_message.reply_text(text, **kwargs)


async def cmd_share(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = _ok(update, context)
    if uid is None:
        return
    args = list(context.args or [])
    kind = "shop"
    if args and args[-1].lower() in ("дела", "задачи", "todo"):
        kind = "todo"
        args = args[:-1]
    title = " ".join(args).strip()
    if not title:
        await _reply(update, context, USAGE, parse_mode="HTML")
        return
    try:
        lid = await asyncio.to_thread(C.create_list, uid, title, kind)
    except ValueError as e:
        await _reply(update, context, f"Не получилось: {e}")
        return
    kb = await asyncio.to_thread(_invite_kb, lid, uid)
    text = f"👥 Создан список «{_esc(title)}».\n"
    text += "Кого позвать?" if kb else "Позвать некого — в боте больше нет пользователей."
    await _reply(update, context, text, parse_mode="HTML", reply_markup=kb)


async def cmd_lists(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = _ok(update, context)
    if uid is None:
        return
    text, kb = render_overview(await asyncio.to_thread(C.lists_for, uid))
    await _reply(update, context, text, parse_mode="HTML", reply_markup=kb)


def parse_sadd(raw: str) -> tuple[str, str]:
    """«продукты: молоко, хлеб» → ("продукты", "молоко, хлеб"); «1 молоко» → ("1", "молоко")."""
    raw = (raw or "").strip()
    if ":" in raw:
        a, b = raw.split(":", 1)
        return a.strip(), b.strip()
    parts = raw.split(None, 1)
    return (parts[0], parts[1]) if len(parts) == 2 else (raw, "")


async def cmd_sadd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = _ok(update, context)
    if uid is None:
        return
    q, items = parse_sadd(" ".join(context.args or []))
    if not q or not items:
        await _reply(update, context, "Формат: <code>/sadd продукты: молоко, хлеб</code> или <code>/sadd 1 молоко</code>",
                             parse_mode="HTML")
        return
    lid = await asyncio.to_thread(C.find_list, uid, q)
    if not lid:
        await _reply(update, context, f"Не нашёл список «{_esc(q)}». Мои списки: /lists", parse_mode="HTML")
        return
    try:
        ids = await asyncio.to_thread(C.add_items, lid, uid, [items])
    except (ValueError, C.AccessDenied) as e:
        await _reply(update, context, f"Не получилось: {e}")
        return
    d = await asyncio.to_thread(C.list_detail, lid, uid)
    text, kb = render_list(d)
    await _reply(update, context, f"➕ Добавлено: {len(ids)}\n\n" + text, parse_mode="HTML", reply_markup=kb)


# ─────────────────────────────────────────────
#  Кнопки
# ─────────────────────────────────────────────

async def cb_shared(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.from_user:
        return
    uid = q.from_user.id
    message = getattr(q, "message", None)
    if (uid != OWNER_ID and getattr(getattr(message, "chat", None), "id", None) == OWNER_CHAT
            and getattr(message, "message_thread_id", None) == OWNER_THREAD):
        await q.answer("Это личный топик владельца", show_alert=True)
        return
    if not is_allowed(uid, context.application.bot_data):
        await q.answer("Нет доступа", show_alert=True)
        return
    p = (q.data or "").split(":")
    act = p[1] if len(p) > 1 else ""
    if act in ("acc", "dec") and (len(p) != 3 or not p[2].isascii()
                                  or not p[2].isdigit() or int(p[2]) <= 0):
        await q.answer("Некорректное приглашение", show_alert=True)
        return

    async def show(lid: int, note: str = ""):
        d = await asyncio.to_thread(C.list_detail, lid, uid)
        text, kb = render_list(d)
        await q.answer(note)
        await _edit(q, text, kb, context)

    try:
        if act == "all":
            text, kb = render_overview(await asyncio.to_thread(C.lists_for, uid))
            await q.answer()
            await _edit(q, text, kb, context)
        elif act == "open":
            await show(int(p[2]))
        elif act == "d":                        # sh:d:<item>:<1|0>:<list>
            await asyncio.to_thread(C.set_done, int(p[2]), uid, p[3] == "1")
            await show(int(p[4]), "✓" if p[3] == "1" else "↺")
        elif act == "clr":
            n = await asyncio.to_thread(C.clear_done, int(p[2]), uid)
            await show(int(p[2]), f"Убрано: {n}")
        elif act == "mute":
            await asyncio.to_thread(C.set_muted, int(p[2]), uid, p[3] == "1")
            await show(int(p[2]), "Уведомления выключены" if p[3] == "1" else "Уведомления включены")
        elif act == "who":
            lid = int(p[2])
            kb = await asyncio.to_thread(_invite_kb, lid, uid)
            await q.answer("" if kb else "Позвать некого", show_alert=not kb)
            if kb:
                await _edit(q, "Кого позвать в список?", kb, context)
        elif act == "inv":
            lid, target = int(p[2]), int(p[3])
            await asyncio.to_thread(C.invite, lid, uid, target)
            kb = await asyncio.to_thread(_invite_kb, lid, uid)
            await q.answer(f"Приглашение отправлено: {C.user_name(target)}")
            if kb:
                await _edit(q, "Приглашение уйдёт в ближайшие секунды. Позвать ещё кого-то?", kb, context)
            else:
                await show(lid)
        elif act in ("acc", "dec"):
            lid = int(p[2])
            try:
                await asyncio.to_thread(C.respond_invite, lid, uid, act == "acc")
            except C.NotFound:
                try:
                    detail = await asyncio.to_thread(C.list_detail, lid, uid)
                except (C.AccessDenied, C.NotFound):
                    await q.answer("Приглашение уже обработано или больше не действует", show_alert=True)
                    return
                if act == "acc":
                    text, kb = render_list(detail)
                    await q.answer("Ты уже в этом списке")
                    await _edit(q, text, kb, context)
                else:
                    await q.answer("Ты уже в списке. Отказ от приглашения не удаляет участника", show_alert=True)
                return
            if act == "acc":
                await show(lid, "Ты в списке")
            else:
                await q.answer("Отказался")
                await _edit(q, "Приглашение отклонено.", None, context)
        else:
            await q.answer()
    except C.AccessDenied:
        await q.answer("Нет доступа к этому списку", show_alert=True)
    except C.NotFound as e:
        await q.answer(str(e) or "Не найдено", show_alert=True)
    except ValueError as e:
        await q.answer(str(e), show_alert=True)


async def _edit(q, text, kb, context):
    try:
        message = q.message
        if q.from_user.id == OWNER_ID and (not message or message.chat.id != OWNER_CHAT
                                         or message.message_thread_id != OWNER_THREAD):
            await context.bot.send_message(OWNER_CHAT, text, message_thread_id=OWNER_THREAD,
                                           parse_mode="HTML", reply_markup=kb)
            if message:
                await q.edit_message_reply_markup(reply_markup=None)
            return
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        if "not modified" not in str(e).lower():
            log.warning("shared edit failed: %s", e)


# ─────────────────────────────────────────────
#  Рассылка
# ─────────────────────────────────────────────

def _dest(uid: int) -> tuple[int, Optional[int]]:
    if uid == OWNER_ID:
        return OWNER_CHAT, OWNER_THREAD
    try:
        import users_registry as ur
        ch = ur.user_chat(uid)
        if ch:
            return int(ch), None
    except Exception:
        pass
    return uid, None


def _is_quiet(uid: int) -> bool:
    try:
        from features_addon import is_quiet_now
        from notification_preferences import user_preferences
        prefs = user_preferences(uid)
        return not prefs["shared_sound"] or bool(is_quiet_now(uid))
    except Exception:
        return False


async def _tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await asyncio.to_thread(C.cleanup_completed)
    except Exception as e:
        log.warning("shared daily completed-item cleanup failed: %r", e)
    # Claim one recipient at a time: a slow send cannot expire the leases of
    # recipients still waiting in this batch. Successful sends are not retried.
    for _ in range(50):
        try:
            notes = await asyncio.to_thread(C.claim_notifications)
            if not notes:
                return
            n = notes[0]
            if not await asyncio.to_thread(C.delivery_current, n):
                continue
            # НП: Отключаем выбранную категорию сообщений, не изменяя задачи списка.
            from notification_preferences import user_preferences
            settings = user_preferences(n["to"])
            category_switch = {
                "digest": "shared_changes_enabled",
                "broadcast": "shared_manual_nudges_enabled",
                "store_visit": "shared_manual_nudges_enabled",
                "scheduled_list": "shared_manual_nudges_enabled",
                "invite": "shared_invites_enabled",
            }.get(n["kind"])
            if category_switch and not settings[category_switch]:
                await asyncio.to_thread(C.finish_notification, n, permanent=True)
                continue
            app = getattr(context, 'application', None)
            if app is not None and not is_allowed(n['to'], app.bot_data):
                await asyncio.to_thread(C.finish_notification, n, permanent=True)
                continue
        except Exception as e:
            log.warning("shared tick failed: %r", e)
            return
        # Owner notifications always use the existing shared-list topic.
        # Other recipients retain their existing private/invitation routing.
        uid = int(n["to"])
        chat, thread = _dest(uid) if uid == OWNER_ID or n["kind"] == "invite" else (uid, None)
        kw = {"message_thread_id": thread} if thread and chat < 0 else {}
        if n["kind"] == "invite":
            text = f"✉️ {_esc(n['from_name'])} зовёт тебя в общий список «{_esc(n['title'])}»"
            kb = Kb([[Btn("✅ Вступить", callback_data=f"sh:acc:{n['list_id']}"),
                      Btn("Отказаться", callback_data=f"sh:dec:{n['list_id']}")]])
        else:
            text = _esc(n["text"])
            kb = Kb([[Btn("Открыть список", callback_data=f"sh:open:{n['list_id']}")]])
        try:
            await context.bot.send_message(chat, text, parse_mode="HTML", reply_markup=kb,
                                           disable_notification=_is_quiet(n["to"]),
                                           read_timeout=20, write_timeout=20, connect_timeout=10, **kw)
        except Forbidden:
            await asyncio.to_thread(C.finish_notification, n, permanent=True)
        except RetryAfter as e:
            delay = e.retry_after.total_seconds() if hasattr(e.retry_after, 'total_seconds') else e.retry_after
            await asyncio.to_thread(C.finish_notification, n, failed=True, retry_after=delay)
            return
        except Exception as e:
            log.warning("shared send failed to=%s: %r", n["to"], e)
            await asyncio.to_thread(C.finish_notification, n, failed=True)
        else:
            await asyncio.to_thread(C.finish_notification, n)


def register(app: Application) -> None:
    C.DB_PATH = config.DB_PATH
    C.USERS_PATH = config.BASE_DIR / "users.json"
    try:
        C.init_db()
    except Exception as e:
        log.error("shared_addon: init_db failed: %r", e)
        return
    app.add_handler(CommandHandler("share", cmd_share))
    app.add_handler(CommandHandler("lists", cmd_lists))
    app.add_handler(CommandHandler("sadd", cmd_sadd))
    app.add_handler(CallbackQueryHandler(cb_shared, pattern=r"^sh:"), group=-1)
    if app.job_queue is not None:
        app.job_queue.run_repeating(_tick, interval=TICK_SEC, first=TICK_SEC, name="shared_tick")
    else:
        log.warning("shared_addon: job_queue is None — notifications inactive")
    log.info("shared_addon | registered: /share /lists /sadd + tick %ds", TICK_SEC)

