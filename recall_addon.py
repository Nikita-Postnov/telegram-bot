"""
recall_addon.py — «спроси свои заметки» (Telegram-часть + HTTP для MiniApp).

  /recall <вопрос>   — ответ по твоим записям со ссылками [1], [2] на источники
                       («/recall что я писал про AdGuard и 403?»)

Поиск — rag_core.py (строго по uid). Модель эмбеддингов берём у semantic_addon —
она уже в памяти процесса, второй раз не грузим. Ответ пишет Groq (gpt-oss-120b);
если Groq недоступен — показываем найденные фрагменты без генерации.

Для MiniApp: POST 127.0.0.1:9102/recall {uid, q} с заголовком X-Recall-Key
(HMAC от токена бота) — dashboard сам модель не держит.

Заодно закрывает утечку в старом /find: выдача фильтруется по владельцу.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import config
import rag_core as R
from config import is_allowed

log = logging.getLogger("recall_addon")

GROQ_MODEL = "openai/gpt-oss-120b"
AI_TIMEOUT = 30
WARM_SEC = 600

USAGE = ("🧠 <b>Спроси свои заметки</b>\n"
         "<code>/recall что я писал про AdGuard и 403?</code>\n"
         "<code>/recall когда списывается подписка на VPS?</code>\n"
         "Ищу по твоим заметкам, напоминаниям, задачам, чек-листам, подпискам и общим спискам.")


def recall_key() -> str:
    try:
        tok = (config.BASE_DIR / "bot_token.txt").read_text(encoding="utf-8").strip()
    except Exception:
        tok = ""
    return hmac.new(tok.encode(), b"recall-v1", hashlib.sha256).hexdigest() if tok else ""


def _embed_fn():
    """Функция эмбеддингов semantic_addon (модель уже в памяти) или None."""
    try:
        import semantic_addon as S
        S._get_model()

        def emb(text: str, is_query: bool):
            return S._embed(text, is_query=is_query)
        return emb
    except Exception as e:
        log.info("recall: эмбеддингов нет (%s) — только поиск по словам", type(e).__name__)
        return None


_EMB = None
_EMB_TRIED = 0.0


def embedder():
    global _EMB, _EMB_TRIED
    if _EMB is None and time.time() - _EMB_TRIED > 300:
        _EMB_TRIED = time.time()
        _EMB = _embed_fn()
    return _EMB


async def ask_ai(messages: list[dict]) -> str:
    key = (config.BASE_DIR / "groq_key.txt").read_text(encoding="utf-8").strip()
    from groq import AsyncGroq
    from net_utils import groq_call
    client = AsyncGroq(api_key=key, timeout=AI_TIMEOUT)
    resp = await asyncio.wait_for(groq_call(client.chat.completions.create, model=GROQ_MODEL,
                                            messages=messages, max_tokens=900, temperature=0.1),
                                  timeout=AI_TIMEOUT + 5)
    return (resp.choices[0].message.content or "").strip()


async def answer(uid: int, question: str, ai=None) -> dict:
    """→ {answer, sources, ai: bool, found: int}. ai — подмена ask_ai в тестах."""
    question = " ".join((question or "").split())[:500]
    if not question:
        return {"answer": "Задай вопрос.", "sources": [], "ai": False, "found": 0}
    hits = await asyncio.to_thread(R.search, uid, question, embedder())
    if not hits:
        return {"answer": "В твоих записях ничего похожего не нашёл.", "sources": [], "ai": False, "found": 0}
    try:
        raw = await (ai or ask_ai)(R.build_prompt(question, hits))
        text = R.clean_answer(raw, len(hits))
        if not text:
            raise ValueError("пустой ответ")
        # под ответом — только то, на что ИИ сослался; без ссылок — ничего (иначе мусор)
        return {"answer": text, "sources": R.sources(hits, R.cited(text)), "ai": True, "found": len(hits)}
    except Exception as e:
        log.warning("recall: ИИ недоступен (%s) — отдаю фрагменты", type(e).__name__)
        return {"answer": R.fallback_text(hits), "sources": R.sources(hits[:R.FALLBACK_SHOW]), "ai": False,
                "found": len(hits)}


def _esc(s) -> str:
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render(res: dict) -> str:
    out = [("🧠 " if res["ai"] else "🔎 ") + _esc(res["answer"])]
    if res["ai"] and res["sources"]:
        out.append("")
        for s in res["sources"]:
            d = f" · {s['date']}" if s.get("date") else ""
            out.append(f"[{s['n']}] {s['label']}{d}: {_esc(s['title'][:70])}")
    return "\n".join(out)[:4000]


async def cmd_recall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u, msg = update.effective_user, update.effective_message
    if not u or not msg or not is_allowed(u.id, context.application.bot_data):
        return
    q = " ".join(context.args or []).strip()
    if not q:
        await msg.reply_text(USAGE, parse_mode="HTML")
        return
    wait = await msg.reply_text("🧠 Ищу в твоих записях…")
    res = await answer(u.id, q)
    try:
        await wait.edit_text(render(res), parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        await msg.reply_text(render(res), parse_mode="HTML", disable_web_page_preview=True)


def http_handler(app: Application):
    """aiohttp-хендлер POST /recall для dashboard (только 127.0.0.1)."""
    from aiohttp import web

    async def handler(request):
        key = recall_key()
        if not key or not hmac.compare_digest(request.headers.get("X-Recall-Key", ""), key):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        try:
            data = await request.json()
            uid = int(data.get("uid"))
        except Exception:
            return web.json_response({"ok": False, "error": "bad request"}, status=400)
        if not is_allowed(uid, app.bot_data):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        res = await answer(uid, str(data.get("q") or ""))
        return web.json_response({"ok": True, **res})
    return handler


async def _warm(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Фоном досчитываем векторы новых/изменённых записей — чтобы /recall отвечал быстро."""
    emb = embedder()
    if emb is None:
        return
    try:
        import users_registry as ur
        uids = [u for u, _ in ur.all_users()]
    except Exception:
        uids = [R.OWNER_ID]
    for uid in uids:
        try:
            docs = await asyncio.to_thread(R.collect, uid)
            if docs:
                await asyncio.to_thread(R.dense, "прогрев", docs, uid, emb)
        except Exception as e:
            log.warning("recall warm uid=%s: %r", uid, e)


def register(app: Application) -> None:
    R.DATA_DIR = config.BASE_DIR
    R.DB_PATH = config.DB_PATH
    try:
        import lemma_utils as L
        if L._get_stemmer() is not None:
            R.STEM = lambda w: L.stem_word(w.replace("ё", "е"))
    except Exception:
        pass
    app.add_handler(CommandHandler("recall", cmd_recall))
    if app.job_queue is not None:
        app.job_queue.run_repeating(_warm, interval=WARM_SEC, first=300, name="recall_warm")
    log.info("recall_addon | registered: /recall + /recall http (stem=%s)",
             "snowball" if R.STEM is not R.light_stem else "light")
