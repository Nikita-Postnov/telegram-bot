"""
watch_addon.py — слежение за страницей или ценой (Telegram-часть).

Команды:
  /watch <ссылка> [ниже 5000] [каждый час] [css:.price]  — начать следить
  /watches                                                — мои сторожа

Логика, скачивание (с защитой от SSRF) и хранение — watch_core.py (общий с MiniApp).
Тик раз в минуту: проверяет сторожей, у которых подошёл срок (не больше 5 за тик),
и рассылает накопленные события — в том числе от проверок, запущенных из MiniApp.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import config
import watch_core as W
from config import is_allowed

log = logging.getLogger("watch_addon")

OWNER_ID = 507121583
OWNER_CHAT = -1003710661511
OWNER_THREAD = 837
TICK_SEC = 60
PER_TICK = 5

USAGE = ("👁 <b>Слежение за страницей или ценой</b>\n"
         "<code>/watch https://магазин/товар</code> — сообщу, когда изменится цена\n"
         "<code>/watch https://… ниже 5000</code> — только когда станет дешевле 5000\n"
         "<code>/watch https://… каждый час</code> — как часто проверять (30 мин … раз в сутки)\n"
         "<code>/watch https://… css:.price</code> — следить за конкретным элементом\n"
         "<code>/watches</code> — мои сторожа")

_INTERVAL_WORDS = [
    (r"кажды[ейх]\s+30\s*мин|раз в полчаса|30\s*мин", 30),
    (r"кажды[йе]\s+час|раз в час|1\s*ч\b", 60),
    (r"кажды[ейх]\s+3\s*час|3\s*ч\b", 180),
    (r"кажды[ейх]\s+6\s*час|6\s*ч\b", 360),
    (r"кажды[ейх]\s+12\s*час|12\s*ч\b|два раза в день", 720),
    (r"раз в сутки|раз в день|ежедневно|кажд(ый|ые) (день|сутки)|24\s*ч", 1440),
]


def parse_watch_args(raw: str) -> dict:
    """«https://x ниже 5000 каждый час css:.price» → {url, op, threshold, interval, selector}."""
    raw = (raw or "").strip()
    m = re.search(r"https?://\S+", raw)
    if not m:
        raise ValueError("нужна ссылка http:// или https://")
    url = m.group(0).rstrip(").,;»\"'")
    rest = (raw[:m.start()] + " " + raw[m.end():]).strip()
    selector = ""
    sm = re.search(r"css:(.+)$", rest)
    if sm:
        selector = sm.group(1).strip()
        rest = rest[:sm.start()].strip()
    interval = W.DEFAULT_INTERVAL
    for pat, val in _INTERVAL_WORDS:
        im = re.search(pat, rest, re.I)
        if im:
            interval = val
            rest = (rest[:im.start()] + " " + rest[im.end():]).strip()
            break
    op, thr = "", None
    cm = re.search(r"(<=|>=|<|>|дешевле|дороже|меньше|больше|ниже|выше|до|от)(?![а-яё])\s*[\d][\d\s.,]*", rest, re.I)
    if cm:
        op, thr = W.parse_condition(cm.group(0))
    elif re.search(r"\d", rest):
        raise ValueError("не понял условие — пиши «ниже 5000» или «выше 100»")
    return {"url": url, "op": op, "threshold": thr, "interval": interval, "selector": selector}


def _esc(s) -> str:
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_card(w: dict) -> str:
    mode = {"price": "цена", "selector": "элемент", "page": "вся страница"}.get(w["mode"], w["mode"])
    cur = (" " + w["currency"]) if w.get("currency") else ""
    lines = [f"👁 <b>{_esc(w['title'] or w['url'])}</b>",
             f"Слежу: {mode}" + (f" · <code>{_esc(w['selector'])}</code>" if w.get("selector") else ""),
             f"Сейчас: <b>{_esc(w['last_value'])}{_esc(cur) if w['mode'] == 'price' else ''}</b>"]
    if w.get("op"):
        lines.append(f"Сообщу, когда {'ниже' if w['op'] == '<' else 'выше'} {W._fmt_num(w['threshold'])}")
    lines.append(f"Проверка: {W.interval_label(w['interval_min'])} · {W.ago(w['last_check'])}")
    if w["status"] == "paused":
        lines.append("⏸ На паузе")
    if w.get("last_error"):
        lines.append(f"⚠️ {_esc(w['last_error'])}")
    lines.append(_esc(w["url"]))
    return "\n".join(lines)


def card_kb(w: dict) -> Kb:
    wid = w["id"]
    tog = (Btn("▶ Возобновить", callback_data=f"wt:on:{wid}") if w["status"] == "paused"
           else Btn("⏸ Пауза", callback_data=f"wt:off:{wid}"))
    return Kb([[Btn("🔁 Проверить сейчас", callback_data=f"wt:chk:{wid}"), tog],
               [Btn("🗑 Удалить", callback_data=f"wt:del:{wid}"), Btn("« Все", callback_data="wt:all")]])


def render_list(ws: list[dict]) -> tuple[str, Optional[Kb]]:
    if not ws:
        return "👁 Сторожей пока нет.\n\n" + USAGE.split("\n", 1)[1], None
    lines, rows = ["👁 <b>Слежение</b>", ""], []
    for i, w in enumerate(ws, 1):
        mark = "⏸ " if w["status"] == "paused" else ("⚠️ " if w.get("last_error") else "")
        lines.append(f"{i}. {mark}<b>{_esc((w['title'] or w['url'])[:60])}</b> — {_esc(w['last_value'][:40])}")
        rows.append([Btn(f"{i}. {(w['title'] or w['url'])[:30]}", callback_data=f"wt:open:{w['id']}")])
    return "\n".join(lines), Kb(rows)


def _ok(update: Update, context) -> Optional[int]:
    u = update.effective_user
    if not u or not update.effective_message or not is_allowed(u.id, context.application.bot_data):
        return None
    return u.id


async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = _ok(update, context)
    if uid is None:
        return
    msg = update.effective_message
    raw = " ".join(context.args or [])
    if not raw.strip():
        await msg.reply_text(USAGE, parse_mode="HTML")
        return
    try:
        a = parse_watch_args(raw)
    except ValueError as e:
        await msg.reply_text(f"{e}\n\n{USAGE}", parse_mode="HTML")
        return
    wait = await msg.reply_text("⏳ Открываю страницу…")
    try:
        mode = "selector" if a["selector"] and not a["op"] else "auto"
        snap = await asyncio.to_thread(W.snapshot, a["url"], mode, a["selector"])
        if a["op"] and snap["mode"] != "price":
            raise W.FetchError("условие «ниже/выше» работает только с ценой, а цену на странице не нашёл")
        wid = await asyncio.to_thread(W.create, uid, a["url"], snap, a["op"], a["threshold"],
                                      a["interval"], a["selector"])
    except (W.FetchError, ValueError) as e:
        await wait.edit_text(f"Не получилось: {_esc(e)}", parse_mode="HTML")
        return
    w = await asyncio.to_thread(W.get, uid, wid)
    note = "" if snap["mode"] == "price" else "\n\nЦену не нашёл — слежу за изменениями текста."
    await wait.edit_text("✅ Слежу.\n\n" + render_card(w) + note, parse_mode="HTML",
                         reply_markup=card_kb(w), disable_web_page_preview=True)


async def cmd_watches(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = _ok(update, context)
    if uid is None:
        return
    text, kb = render_list(await asyncio.to_thread(W.list_for, uid))
    await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb,
                                              disable_web_page_preview=True)


async def cb_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.from_user:
        return
    uid = q.from_user.id
    if not is_allowed(uid, context.application.bot_data):
        await q.answer("Нет доступа", show_alert=True)
        return
    p = (q.data or "").split(":")
    act = p[1] if len(p) > 1 else ""

    async def edit(text, kb=None):
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        except Exception as e:
            if "not modified" not in str(e).lower():
                log.warning("watch edit failed: %s", e)

    if act == "all":
        text, kb = render_list(await asyncio.to_thread(W.list_for, uid))
        await q.answer()
        await edit(text, kb)
        return
    if len(p) < 3 or not p[2].isdigit():
        await q.answer()
        return
    wid = int(p[2])
    w = await asyncio.to_thread(W.get, uid, wid)
    if not w:
        await q.answer("Сторож не найден", show_alert=True)
        return
    if act == "open":
        await q.answer()
    elif act in ("on", "off"):
        await asyncio.to_thread(W.update, uid, wid, status="active" if act == "on" else "paused")
        await q.answer("Возобновлено" if act == "on" else "На паузе")
    elif act == "chk":
        await q.answer("Проверяю…")             # ошибку покажет карточка (⚠️), второй answer Telegram не примет
        await asyncio.to_thread(W.check, wid)
    elif act == "del":
        await q.answer()
        await edit(f"Удалить сторожа «{_esc(w['title'] or w['url'])}»?",
                   Kb([[Btn("🗑 Да", callback_data=f"wt:delok:{wid}"), Btn("« Нет", callback_data=f"wt:open:{wid}")]]))
        return
    elif act == "delok":
        await asyncio.to_thread(W.delete, uid, wid)
        await q.answer("Удалено")
        text, kb = render_list(await asyncio.to_thread(W.list_for, uid))
        await edit(text, kb)
        return
    else:
        await q.answer()
        return
    w = await asyncio.to_thread(W.get, uid, wid)
    await edit(render_card(w), card_kb(w))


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
        return bool(is_quiet_now(uid))
    except Exception:
        return False


async def _tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        for d in (await asyncio.to_thread(W.due))[:PER_TICK]:
            try:
                await asyncio.to_thread(W.check, d["id"])
            except Exception as e:
                log.warning("watch check %s failed: %r", d["id"], e)
        events = await asyncio.to_thread(W.take_events)
    except Exception as e:
        log.warning("watch tick failed: %r", e)
        return
    for ev in events:
        chat, thread = _dest(ev["uid"])
        kw = {"message_thread_id": thread} if thread and chat < 0 else {}
        try:
            await context.bot.send_message(
                chat, ev["text"], disable_web_page_preview=True, disable_notification=_is_quiet(ev["uid"]),
                reply_markup=Kb([[Btn("👁 Сторож", callback_data=f"wt:open:{ev['watcher_id']}")]]), **kw)
        except Exception as e:
            log.warning("watch send failed uid=%s: %r", ev["uid"], e)


def register(app: Application) -> None:
    W.DB_PATH = config.DB_PATH
    try:
        W.init_db()
    except Exception as e:
        log.error("watch_addon: init_db failed: %r", e)
        return
    app.add_handler(CommandHandler("watch", cmd_watch))
    app.add_handler(CommandHandler("watches", cmd_watches))
    app.add_handler(CallbackQueryHandler(cb_watch, pattern=r"^wt:"), group=-1)
    if app.job_queue is not None:
        app.job_queue.run_repeating(_tick, interval=TICK_SEC, first=60, name="watch_tick")
    else:
        log.warning("watch_addon: job_queue is None — checks inactive")
    log.info("watch_addon | registered: /watch /watches + tick %ds", TICK_SEC)
