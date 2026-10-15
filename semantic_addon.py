"""
semantic_addon.py — семантический поиск по всему (заметки, напоминания, ...).

Идея: каждый текстовый объект прогоняем через локальную модель эмбеддингов
(multilingual-e5-small, ONNX через fastembed — без torch), вектор кладём в
SQLite вместе с источником. При поиске эмбеддим запрос и ищем ближайшие по
косинусу — поверх всех источников сразу.

Морфология ("куртки" / "куртку" / "про куртку") решается сама: близкие по
смыслу формы дают близкие векторы — в отличие от FTS5, где это разные токены.

Зависимости (лёгкий путь, без torch):
    pip install fastembed numpy

Первый запуск качает модель (~220 МБ) с huggingface.co в ~/.cache/fastembed.
Прямой доступ закрыт → прогрей кэш один раз:
    proxychains python3 -c "from fastembed import TextEmbedding; \
        TextEmbedding('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2')"
или скопируй ~/.cache/fastembed с локальной машины.
"""

from __future__ import annotations

import logging
import re
import threading

import numpy as np

from telegram import Update
from telegram.ext import (
    ContextTypes,
    CommandHandler,
    MessageHandler,
    ApplicationHandlerStop,
    filters,
)

log = logging.getLogger(__name__)

# ── конфиг ──────────────────────────────────────────────────────────────
DB_PATH = "/root/telegram_bot/Data/reminders.db"
# fastembed==0.8.0 убрал multilingual-e5-small из списка поддерживаемых.
# Берём paraphrase-multilingual-MiniLM-L12-v2: 384-dim, мультиязычная,
# и, в отличие от e5, не требует префиксов query:/passage: (не обучалась
# на них — добавление префиксов только ухудшит качество).
MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DIM = 384
TOP_K = 5
# порог косинуса. e5 даёт высокие значения даже для слабо релевантного —
# подбери по факту (релевантное обычно ~0.83+, мусор ~0.74-0.78).
MIN_SCORE = 0.60

# понятные русские названия источников для вывода
SOURCE_LABELS = {"note": "заметка", "reminder": "напоминание", "todo": "todo"}

# триггер поиска: "найди про куртки", "найди куртку", "найди куртки"
FIND_RE = re.compile(r"^\s*найди\b\s*(?:про\s+)?(.+)$", re.IGNORECASE | re.DOTALL)


# ── модель: грузим лениво, один раз на процесс ──────────────────────────
_model = None


def _get_model():
    global _model
    if _model is None:
        import warnings
        from fastembed import TextEmbedding

        # SEMSIG v1: fastembed ≥0.6 считает эту модель средним по токенам (раньше — CLS) и каждый раз
        # предупреждает. Смену способа подсчёта ловит подпись модели в sem_meta (см. resync) —
        # индекс пересчитывается целиком, поэтому само предупреждение больше не нужно.
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r".*now uses mean pooling.*")
            _model = TextEmbedding(MODEL_NAME)
        log.info("semantic: модель загружена — %s", MODEL_NAME)
    return _model


def _embed(text: str, *, is_query: bool) -> np.ndarray:
    """
    Возвращает нормированный вектор (косинус = скалярное произведение).
    MiniLM-L12-v2 не использует префиксы query:/passage: (в отличие от e5) —
    is_query оставлен в сигнатуре на случай смены модели обратно на e5.
    """
    vec = next(iter(_get_model().embed([text])))
    vec = np.asarray(vec, dtype=np.float32)
    n = np.linalg.norm(vec)
    return vec / n if n else vec

    # ── Запасной вариант на sentence-transformers (тяжелее, тянет torch) ──
    # from sentence_transformers import SentenceTransformer
    # _st = SentenceTransformer("sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
    # v = _st.encode(text, normalize_embeddings=True)
    # return np.asarray(v, dtype=np.float32)


# ── SQLite ───────────────────────────────────────────────────────────────
def _conn():
    import sqlite3

    class _Closing(sqlite3.Connection):
        # «with sqlite3.connect() as c» только коммитит, но НЕ закрывает соединение —
        # каждый resync (раз в 10 мин) оставлял открытые дескрипторы до сборки мусора.
        def __exit__(self, *exc):
            try:
                return super().__exit__(*exc)
            finally:
                self.close()

    c = sqlite3.connect(DB_PATH, timeout=10, factory=_Closing)
    c.execute("PRAGMA journal_mode=WAL")
    return c


def _ensure_schema() -> None:
    with _conn() as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS sem_index (
                item_id TEXT PRIMARY KEY,   -- 'note:12', 'rem:45', ...
                source  TEXT NOT NULL,      -- 'note' | 'reminder' | 'todo' | ...
                vec     BLOB NOT NULL,
                text    TEXT NOT NULL
            )
            """
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_sem_source ON sem_index(source)")
        # SEMSIG v1: какой моделью/версией посчитаны векторы + отчёт о последнем полном пересчёте
        c.execute("CREATE TABLE IF NOT EXISTS sem_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")


def _model_sig() -> str:
    """Подпись того, чем считаются векторы. Сменилась (модель, версия fastembed) — старые векторы
    несравнимы с новыми запросами, индекс надо пересчитать целиком."""
    try:
        from importlib.metadata import version
        fe = version("fastembed")
    except Exception:
        fe = "?"
    return f"{MODEL_NAME}|fastembed {fe}"


def _meta_get(k: str):
    try:
        with _conn() as c:
            r = c.execute("SELECT v FROM sem_meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else None
    except Exception:
        return None


def _meta_set(k: str, v: str) -> None:
    with _conn() as c:
        c.execute("INSERT INTO sem_meta(k, v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


# ── индексация ───────────────────────────────────────────────────────────
def index_item(item_id: str, text: str, source: str) -> None:
    """Универсальный хук: проиндексировать/обновить объект."""
    text = (text or "").strip()
    if not text:
        return
    _store(item_id, source, text, _embed(text, is_query=False))


def _store(item_id: str, source: str, text: str, vec) -> None:
    vec = np.asarray(vec, dtype=np.float32)
    with _conn() as c:
        c.execute(
            "INSERT INTO sem_index(item_id, source, vec, text) VALUES(?,?,?,?) "
            "ON CONFLICT(item_id) DO UPDATE SET "
            "source=excluded.source, vec=excluded.vec, text=excluded.text",
            (item_id, source, vec.tobytes(), text),
        )


def index_note(note_id, text: str) -> None:
    """Удобная обёртка для catchall_addon — index_note(new_id, text)."""
    index_item(f"note:{note_id}", text, "note")


def remove_item(item_id: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM sem_index WHERE item_id=?", (item_id,))


def reindex_all(items: list[tuple[str, str, str]]) -> int:
    """
    Бэкфилл. items = [(item_id, source, text), ...]. Идемпотентно (UPSERT).
    См. отдельный скрипт backfill_semantic.py.
    """
    n = 0
    for item_id, source, txt in items:
        index_item(item_id, txt, source)
        n += 1
    log.info("semantic: проиндексировано объектов — %d", n)
    return n


# ── нормализация запроса (whisper лепит "про X" → "проX") ─────────────────
def _query_variants(query: str) -> list[str]:
    """
    Возвращает варианты запроса. Whisper часто слепляет предлог со словом
    ("про куртку" → "прокуртку", "про логин" → "прологин"), поэтому к
    исходному запросу добавляем версии без ведущего "про"/"о"/"об" —
    и слитного, и отдельного. Лучший по скору выберется в search().
    """
    q = (query or "").strip()
    variants = [q]
    low = q.lower()
    for pref in ("про", "об", "о"):
        # отдельным словом: "про куртку" → "куртку"
        if low.startswith(pref + " "):
            variants.append(q[len(pref) + 1:].strip())
        # слипшееся: "прокуртку" → "куртку" (только если остаток >= 3 букв)
        elif low.startswith(pref) and len(q) - len(pref) >= 3:
            variants.append(q[len(pref):].strip())
    # уникальные, непустые
    seen, out = set(), []
    for v in variants:
        if v and v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out


# ── поиск ────────────────────────────────────────────────────────────────
def search(query: str, top_k: int = TOP_K) -> list[tuple[str, str, str, float]]:
    """Вернёт [(item_id, source, text, score), ...] по убыванию косинуса.
    Пробует несколько вариантов запроса (см. _query_variants) и берёт лучший."""
    rows = []
    with _conn() as c:
        rows = list(c.execute("SELECT item_id, source, vec, text FROM sem_index"))

    best: dict[str, tuple[str, str, str, float]] = {}
    for variant in _query_variants(query):
        qv = _embed(variant, is_query=True)
        for item_id, source, blob, txt in rows:
            v = np.frombuffer(blob, dtype=np.float32)
            score = float(qv @ v)
            prev = best.get(item_id)
            if prev is None or score > prev[3]:
                best[item_id] = (item_id, source, txt, score)

    out = sorted(best.values(), key=lambda r: r[3], reverse=True)
    return [r for r in out if r[3] >= MIN_SCORE][:top_k]


# ── ресинк индекса с источниками ──────────────────────────────────────────
def _collect_corpus() -> list[tuple[str, str, str]]:
    """Актуальный набор для индекса: заметки + активные напоминания.
    Возвращает [(item_id, source, text), ...]."""
    items: list[tuple[str, str, str]] = []
    # заметки
    try:
        from notes_storage import load_notes
        for n in load_notes():
            nid = n.get("id")
            txt = (n.get("text") or "").strip()
            if nid is not None and txt:
                items.append((f"note:{nid}", "note", txt))
    except Exception as e:
        log.warning("semantic resync: load_notes failed: %r", e)
    # активные напоминания
    try:
        import sqlite3
        con = sqlite3.connect(DB_PATH, timeout=10)
        for rid, txt in con.execute(
            "SELECT id, text FROM reminders WHERE enabled=1 AND text IS NOT NULL"
        ):
            if txt and txt.strip():
                items.append((f"rem:{rid}", "reminder", txt.strip()))
        con.close()
    except Exception as e:
        log.warning("semantic resync: reminders read failed: %r", e)
    return items


_resync_run_lock = threading.Lock()
_resync_state_lock = threading.Lock()
_resync_pending = False
_resync_running = False


def resync() -> tuple[int, int]:
    """Serialize periodic and change-triggered scans of the same SQLite index."""
    with _resync_run_lock:
        return _resync_once()


def request_resync() -> None:
    """Coalesce note changes while a single background worker synchronizes the index."""
    global _resync_pending, _resync_running
    with _resync_state_lock:
        _resync_pending = True
        if _resync_running:
            return
        _resync_running = True
    try:
        threading.Thread(target=_resync_worker, name="semantic-resync", daemon=True).start()
    except Exception:
        with _resync_state_lock:
            _resync_running = False
        raise


def _resync_worker() -> None:
    global _resync_pending, _resync_running
    while True:
        with _resync_state_lock:
            if not _resync_pending:
                _resync_running = False
                return
            _resync_pending = False
        try:
            resync()
        except Exception:
            log.exception("semantic: фоновая синхронизация индекса не удалась")


def _resync_once() -> tuple[int, int]:
    """Полная сверка индекса с источниками.
    Переиндексирует изменённое (UPSERT по тексту) и удаляет пропавшее.
    SEMSIG v1: если векторы посчитаны другой моделью/версией fastembed (или неизвестно чем) —
    пересчитывает ВСЁ и пишет в sem_meta отчёт, насколько старые векторы отличались от новых.
    Возвращает (проиндексировано, удалено)."""
    _ensure_schema()
    corpus = _collect_corpus()
    want = {item_id: (source, text) for item_id, source, text in corpus}
    sig, old_sig = _model_sig(), _meta_get("sig")
    full = old_sig != sig

    # что сейчас в индексе: id -> (text, vec)
    with _conn() as c:
        have = {row[0]: (row[1], row[2]) for row in
                c.execute("SELECT item_id, text, vec FROM sem_index")}

    # удалить исчезнувшее
    removed = 0
    for item_id in have:
        if item_id not in want:
            remove_item(item_id)
            removed += 1

    # добавить новое / переиндексировать изменённый текст (или всё — при смене модели)
    indexed = 0
    cos, dim_bad = [], 0
    for item_id, (source, text) in want.items():
        old = have.get(item_id)
        if not full and old and old[0] == text:
            continue
        vec = np.asarray(_embed(text, is_query=False), dtype=np.float32)
        if full and old and old[0] == text:
            ov = np.frombuffer(old[1], dtype=np.float32)
            if ov.shape != vec.shape:
                dim_bad += 1
            else:
                cos.append(float(ov @ vec))
        _store(item_id, source, text, vec)
        indexed += 1

    if full:
        import json
        import time
        rep = {"at": int(time.time()), "old_sig": old_sig, "sig": sig, "total": len(want),
               "compared": len(cos), "changed": sum(1 for x in cos if x < 0.99), "dim_mismatch": dim_bad,
               "min": round(min(cos), 4) if cos else None, "avg": round(sum(cos) / len(cos), 4) if cos else None}
        _meta_set("last_reindex", json.dumps(rep, ensure_ascii=False))
        _meta_set("sig", sig)          # только после успешного пересчёта всего
        log.info("semantic: векторы пересчитаны целиком (%s → %s): %d шт., отличались %d из %d, "
                 "мин. сходство %s, другой размер %d", old_sig, sig, indexed, rep["changed"], len(cos),
                 rep["min"], dim_bad)
    elif indexed or removed:
        log.info("semantic resync: +%d / -%d", indexed, removed)
    return indexed, removed


async def _resync_loop(interval_sec: int = 600, first_delay: int = 60):
    import asyncio
    # SEMSIG v1: первая сверка — через минуту после старта (после прогрева модели), а не через 10:
    # после обновления fastembed старые векторы пересчитываются сразу.
    delay = first_delay
    while True:
        await asyncio.sleep(delay)
        delay = interval_sec
        try:
            await asyncio.to_thread(resync)
        except Exception as e:
            log.warning("semantic resync loop error: %r", e)


# ── хендлеры ─────────────────────────────────────────────────────────────
async def _reply_hits(update: Update, query: str) -> None:
    # Барьер доступа: поиск идёт по личным заметкам/напоминаниям владельца,
    # поэтому посторонним выдачу не показываем. Закрывает разом /find,
    # текстовое "найди ..." и голосовой путь (все сходятся сюда).
    try:
        from config import is_allowed
        uid = update.effective_user.id if update.effective_user else None
        if not is_allowed(uid, {}):
            log.info("semantic search blocked for user=%r", uid)
            return
    except Exception as _se:
        log.warning("semantic access check failed, denying: %r", _se)
        return
    hits = search(query, top_k=50)
    # Изоляция: sem_index общий для всех пользователей — оставляем только свои записи.
    # Сбой фильтра = пустая выдача (fail-closed), а не чужие заметки.
    try:
        import rag_core as _rc
        _mine = _rc.owned_sources(uid)
        hits = [h for h in hits if h[0] in _mine][:TOP_K]
    except Exception as _fe:
        log.warning("semantic: owner filter failed, denying: %r", _fe)
        hits = []
    if not hits:
        await update.message.reply_text(f"Ничего не нашёл по «{query}».")
        return
    lines = [f"🔎 По запросу «{query}»:\n"]
    for i, (_id, source, txt, score) in enumerate(hits, 1):
        tag = SOURCE_LABELS.get(source, source)
        snippet = txt if len(txt) <= 200 else txt[:200] + "…"
        lines.append(f"{i}. [{tag}] {snippet}  ({score:.2f})")
    await update.message.reply_text("\n".join(lines))


async def maybe_handle_search(update: Update, text: str) -> bool:
    """
    Если текст — это поисковый запрос ('найди ...'), обрабатывает его и
    возвращает True. Иначе False. Удобно дёргать из голосового хендлера:

        if await semantic_addon.maybe_handle_search(update, transcript):
            return
    """
    m = FIND_RE.match(text or "")
    if not m:
        return False
    await _reply_hits(update, m.group(1).strip())
    return True


async def cmd_find(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/find куртки"""
    q = " ".join(context.args).strip()
    if not q:
        await update.message.reply_text("Что искать? Напр: /find куртки")
        return
    await _reply_hits(update, q)


async def on_text_find(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Перехватывает 'найди ...' для обычного текста. group=-3, чтобы сработать
    раньше catchall (group=-2) и не дать ему сохранить запрос как заметку.
    """
    # update.message == None при редактировании (приходит edited_message).
    msg = update.message or update.edited_message
    if msg is None or not msg.text:
        return
    if await maybe_handle_search(update, msg.text):
        raise ApplicationHandlerStop  # текст обработан, дальше не передаём


def register(app):
    _ensure_schema()
    app.add_handler(CommandHandler("find", cmd_find))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_find),
        group=-3,
    )
    # Прогрев модели в фоне при старте, чтобы первый /find не блокировал
    # сеть бота на время инициализации ONNX (иначе watchdog решит, что
    # бот завис, и перезапустит процесс посреди инференса).
    import threading
    def _warmup():
        try:
            _embed("warmup", is_query=False)
            log.info("semantic: модель прогрета при старте")
        except Exception as e:
            log.warning("semantic: прогрев не удался: %r", e)
    threading.Thread(target=_warmup, daemon=True).start()
    # Фоновый ресинк индекса с заметками/напоминаниями (каждые 10 мин):
    # подхватывает правки и подчищает удалённое, что прошло мимо точечных хуков.
    try:
        import asyncio
        asyncio.get_event_loop().create_task(_resync_loop(600))
        log.info("semantic: resync loop scheduled (every 600s)")
    except Exception as e:
        log.warning("semantic: resync loop not scheduled: %r", e)
