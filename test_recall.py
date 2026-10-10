"""
test_recall.py — «спроси свои заметки» (rag_core + recall_addon) и изоляция старого /find.

Главное: в выдачу и в запрос к ИИ никогда не попадают чужие записи.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, "/root/telegram_bot")

import rag_core as R

O, M = 507121583, 993665110


def _snowball():
    """Как на сервере: Snowball, если nltk есть; иначе лёгкий стеммер."""
    try:
        import lemma_utils as L
        if L._get_stemmer() is not None:
            return lambda w: L.stem_word(w.replace("ё", "е"))
    except Exception:
        pass
    return R.light_stem


_STEMMER = _snowball()


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "DATA_DIR", tmp_path)
    monkeypatch.setattr(R, "DB_PATH", tmp_path / "reminders.db")
    monkeypatch.setattr(R, "STEM", _STEMMER)
    (tmp_path / "notes.json").write_text(json.dumps([
        {"id": 1, "text": "AdGuard отдаёт 403 от Groq — помогла смена локации на Нидерланды", "tags": ["vps"],
         "created_at": "2026-09-27 12:00"},                                        # без user_id → владелец
        {"id": 2, "user_id": O, "text": "Пароль от роутера: Qwerty12345", "created_at": "2026-09-01"},
        {"id": 3, "user_id": M, "text": "Мамин рецепт борща: свекла, капуста, AdGuard не причём"},
        {"id": 4, "user_id": O, "text": "Купить зимние шины до ноября"},
        {"id": 5, "user_id": O, "text": "Длинная заметка. " + "Абзац про сервер. " * 120},
    ], ensure_ascii=False), encoding="utf-8")
    (tmp_path / "todos.json").write_text(json.dumps({
        str(O): {"Дом": [{"id": 7, "text": "Поменять фильтр воды", "done": False}]},
        str(M): {"Дача": [{"id": 8, "text": "Посадить чеснок", "done": False}]},
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "checklists.json").write_text(json.dumps({
        str(O): {"Поездка": [{"t": "паспорт", "d": True}, {"t": "зарядка", "d": False}]},
    }, ensure_ascii=False), encoding="utf-8")
    with sqlite3.connect(str(tmp_path / "reminders.db")) as c:
        c.execute("CREATE TABLE reminders (id INTEGER PRIMARY KEY, user_id INTEGER, chat_id INTEGER, text TEXT, enabled INTEGER)")
        c.executemany("INSERT INTO reminders VALUES (?,?,?,?,?)", [
            (10, O, O, "Продлить домен npcore до 15 октября", 1),
            (11, M, M, "Позвонить тёте Гале", 1),
            (12, O, O, "Старое выключенное", 0)])
        c.execute("CREATE TABLE subscriptions (id INTEGER PRIMARY KEY, uid INTEGER, name TEXT, amount REAL, "
                  "currency TEXT, period TEXT, next_charge TEXT, status TEXT)")
        c.executemany("INSERT INTO subscriptions VALUES (?,?,?,?,?,?,?,?)", [
            (1, O, "Аренда VPS", 500, "RUB", "month", "2026-10-05", "active"),
            (2, M, "Кинопоиск", 299, "RUB", "month", "2026-10-07", "active")])
    import shared_core as SC
    monkeypatch.setattr(SC, "DB_PATH", tmp_path / "reminders.db")
    up = tmp_path / "users.json"
    up.write_text(json.dumps({str(O): {"name": "Никита"}, str(M): {"name": "Мама"}}), encoding="utf-8")
    monkeypatch.setattr(SC, "USERS_PATH", up)
    SC.init_db()
    a = SC.create_list(O, "Продукты")
    SC.invite(a, O, M)
    SC.respond_invite(a, M, True)
    SC.add_items(a, M, ["молоко, хлеб"])
    b = SC.create_list(M, "Мамины секреты")
    SC.add_items(b, M, ["подарок Никите"])
    return tmp_path


# ── текст ─────────────────────────────────────────────────────────────

def test_tokens_and_stem():
    assert R.tokens("Что я писал про куртки и курткой?") == ["куртк", "куртк"]
    assert R.light_stem("Ёлками") == "елк"
    assert R.tokens("VPS 403 ok") == ["vps", "403", "ok"]


def test_chunks():
    assert R.chunks("коротко") == ["коротко"]
    ch = R.chunks("я" * 2000)
    assert len(ch) == 3 and all(len(c) <= R.CHUNK for c in ch)


# ── изоляция ──────────────────────────────────────────────────────────

def test_collect_only_own(data):
    ids = {d["src"] for d in R.collect(O)}
    assert {"note:1", "note:2", "note:4", "note:5", "todo:7", "check:Поездка", "rem:10", "sub:1"} <= ids
    assert not ids & {"note:3", "todo:8", "rem:11", "sub:2"}
    assert "rem:12" not in ids                                          # выключенное не берём
    shared = [d for d in R.collect(O) if d["kind"] == "shared"]
    assert len(shared) == 1 and "молоко" in shared[0]["text"]          # общий список — виден участнику
    m_ids = {d["src"] for d in R.collect(M)}
    assert {"note:3", "todo:8", "rem:11", "sub:2"} <= m_ids and not m_ids & {"note:1", "note:2", "rem:10"}
    assert sum(1 for d in R.collect(M) if d["kind"] == "shared") == 2    # «Продукты» + свои «секреты»
    assert not any("секреты" in d["text"] for d in R.collect(O))


def test_search_never_returns_foreign(data):
    for q in ("AdGuard", "борщ свекла", "тётя Галя", "Кинопоиск", "секреты подарок"):
        hits = R.search(O, q)
        assert all(not h["src"].startswith(("note:3", "rem:11", "sub:2", "todo:8")) for h in hits), q
        assert all("Мамины" not in h["text"] for h in hits)


def test_owned_sources(data):
    assert "note:1" in R.owned_sources(O) and "note:3" not in R.owned_sources(O)


# ── ранжирование ──────────────────────────────────────────────────────

def test_bm25_finds_relevant_first(data):
    assert R.search(O, "что я писал про AdGuard и 403?")[0]["src"] == "note:1"
    assert R.search(O, "когда продлить домен")[0]["src"] == "rem:10"
    assert R.search(O, "аренда vps сколько стоит")[0]["src"] == "sub:1"
    assert R.search(O, "фильтр для воды")[0]["src"] == "todo:7"


def test_long_note_one_source(data):
    hits = R.search(O, "абзац про сервер")
    assert [h["src"] for h in hits].count("note:5") == 1


def test_no_match(data):
    assert R.search(O, "квантовая хромодинамика") == []


def _bow_embed(text, is_query):
    """Игрушечные «эмбеддинги»: мешок основ по словарю — для проверки плотного ранжирования и кэша."""
    import numpy as np
    vocab = ["adguard", "403", "groq", "домен", "шин", "фильтр", "vps", "паспорт", "зимн", "резин"]
    toks = R.tokens(text)
    v = np.array([sum(1 for t in toks if t.startswith(w)) for w in vocab], dtype=np.float32)
    if "резин" in text.lower():
        v[vocab.index("шин")] += 1                                   # «резина» ≈ «шины»
    return v + 1e-3


def test_dense_and_cache(data):
    calls = []

    def emb(t, q):
        calls.append(q)
        return _bow_embed(t, q)
    hits = R.search(O, "резина", embed=emb)                   # по словам «резина» не найти — только векторами
    assert hits and hits[0]["src"] == "note:4"
    first = calls.count(False)
    calls.clear()
    R.search(O, "резина", embed=emb)
    assert calls.count(False) == 0                            # векторы документов взяты из кэша
    with sqlite3.connect(str(R.DB_PATH)) as c:
        assert c.execute("SELECT COUNT(*) FROM rag_vec WHERE uid=?", (M,)).fetchone()[0] == 0
    assert first > 0


def test_dense_failure_falls_back_to_bm25(data):
    def boom(t, q):
        raise RuntimeError("onnx")
    assert R.search(O, "AdGuard 403", embed=boom)[0]["src"] == "note:1"


def test_rrf():
    assert R.rrf([(1, 9), (2, 5)], [(2, 0.9), (3, 0.8)])[0] == 2


# ── промпт и ответ ────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,hidden", [
    ("Пароль от роутера: Qwerty12345", "Qwerty12345"),
    ("password=hunter2", "hunter2"),
    ("карта 4276 1234 5678 9012", "4276 1234 5678 9012"),
    ("токен 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"),
    ("ключ gsk_abcdefghijklmnopqrstuvwx", "gsk_abcdefghijklmnopqrstuvwx"),
])
def test_mask_secrets(raw, hidden):
    assert hidden not in R.mask_secrets(raw)


def test_prompt_masks_and_numbers(data):
    hits = R.search(O, "пароль от роутера")
    msgs = R.build_prompt("какой пароль от роутера?", hits)
    assert "Qwerty12345" not in msgs[1]["content"] and "[1]" in msgs[1]["content"]
    assert "ТОЛЬКО по его собственным записям" in msgs[0]["content"]


def test_prompt_context_limit(data, monkeypatch):
    monkeypatch.setattr(R, "MAX_CONTEXT_CHARS", 300)
    msgs = R.build_prompt("сервер", R.search(O, "абзац про сервер AdGuard"))
    assert len(msgs[1]["content"]) < 600


def test_clean_answer():
    assert R.clean_answer("<think>ммм</think>Ответ [1], [7] и [2].", 2) == "Ответ [1],  и [2]."


# ── recall_addon ──────────────────────────────────────────────────────

def _run(c):
    return asyncio.run(c)


@pytest.fixture
def A(data, monkeypatch):
    import recall_addon as A
    monkeypatch.setattr(A, "embedder", lambda: None)
    return A


def test_answer_with_ai(A):
    seen = {}

    async def ai(msgs):
        seen["msgs"] = msgs
        return "Помогла смена локации на Нидерланды [1]."
    res = _run(A.answer(O, "что я писал про AdGuard и 403?", ai=ai))
    assert res["ai"] and res["answer"].endswith("[1].") and res["sources"][0]["id"] == "note:1"
    assert "Мамин" not in seen["msgs"][1]["content"]
    txt = A.render(res)
    assert txt.startswith("🧠 ") and "[1] 📝 Заметка · 27.09.2026" in txt


def test_answer_ai_down_fallback(A):
    async def ai(msgs):
        raise TimeoutError()
    res = _run(A.answer(O, "AdGuard 403", ai=ai))
    assert not res["ai"] and res["answer"].startswith("ИИ сейчас недоступен") and "[1]" in res["answer"]
    assert A.render(res).startswith("🔎 ")


def test_answer_nothing_found_skips_ai(A):
    async def ai(msgs):
        raise AssertionError("ИИ не должен вызываться")
    res = _run(A.answer(O, "квантовая хромодинамика", ai=ai))
    assert res["found"] == 0 and "ничего похожего" in res["answer"]


def test_http_handler(A, monkeypatch):
    from aiohttp.test_utils import make_mocked_request
    monkeypatch.setattr(A, "recall_key", lambda: "k" * 64)
    monkeypatch.setattr(A, "is_allowed", lambda uid, bd: uid in (O, M))

    async def ai(msgs):
        return "Ответ [1]."
    monkeypatch.setattr(A, "ask_ai", ai)
    h = A.http_handler(NS(bot_data={}))

    def call(headers, body):
        req = make_mocked_request("POST", "/recall", headers=headers)
        async def js():
            return body
        req.json = js
        return _run(h(req))
    assert call({}, {"uid": O, "q": "x"}).status == 403
    assert call({"X-Recall-Key": "bad"}, {"uid": O, "q": "x"}).status == 403
    assert call({"X-Recall-Key": "k" * 64}, {"uid": 1, "q": "x"}).status == 403
    assert call({"X-Recall-Key": "k" * 64}, {"uid": "zz"}).status == 400
    r = call({"X-Recall-Key": "k" * 64}, {"uid": M, "q": "борщ"})
    body = json.loads(r.body)
    assert r.status == 200 and body["ok"] and body["sources"][0]["id"] == "note:3"


# ── старый /find: только свои записи ─────────────────────────────────

def test_find_filters_foreign(data, monkeypatch):
    import semantic_addon as S
    monkeypatch.setattr(S, "search", lambda q, top_k=5: [
        ("note:3", "note", "Мамин рецепт борща", 0.9),
        ("note:1", "note", "AdGuard отдаёт 403", 0.8),
        ("rem:11", "reminder", "Позвонить тёте Гале", 0.7)])
    import config
    monkeypatch.setattr(config, "is_allowed", lambda uid, bd: True)
    out = []

    async def reply(t, **k):
        out.append(t)
    upd = NS(effective_user=NS(id=O), message=NS(reply_text=reply))
    _run(S._reply_hits(upd, "что-нибудь"))
    assert "AdGuard" in out[0] and "борща" not in out[0] and "Гале" not in out[0]


def test_find_fail_closed(data, monkeypatch):
    import semantic_addon as S
    import rag_core
    monkeypatch.setattr(S, "search", lambda q, top_k=5: [("note:3", "note", "Мамин рецепт", 0.9)])
    monkeypatch.setattr(rag_core, "owned_sources", lambda uid: (_ for _ in ()).throw(OSError()))
    import config
    monkeypatch.setattr(config, "is_allowed", lambda uid, bd: True)
    out = []

    async def reply(t, **k):
        out.append(t)
    _run(S._reply_hits(NS(effective_user=NS(id=O), message=NS(reply_text=reply)), "рецепт"))
    assert out == ["Ничего не нашёл по «рецепт»."]


def test_core_has_no_bot_imports():
    import ast, pathlib
    tree = ast.parse(pathlib.Path(R.__file__).read_text(encoding="utf-8"))
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            mods.add(n.module.split(".")[0])
    assert not mods & {"telegram", "config", "groq", "net_utils", "db", "semantic_addon"}, mods


@pytest.mark.parametrize("raw,keep", [
    ("Купить шины до ноября", "Купить шины до ноября"),                     # нет секрета — не трогаем
    ("Wi-Fi дома\nпароль — sunflower88\nроутер TP-Link", "роутер TP-Link"),  # соседние строки целы
    ("PIN 4455", "PIN [скрыто]"),
])
def test_mask_keeps_rest(raw, keep):
    out = R.mask_secrets(raw)
    assert keep in out and "sunflower88" not in out and "4455" not in out


def test_question_not_mangled():
    assert R.mask_secrets("какой пароль от роутера?", keywords=False) == "какой пароль от роутера?"


def test_recall_key_matches_dashboard_formula(tmp_path, monkeypatch):
    import hashlib, hmac, config, recall_addon as A
    (tmp_path / "bot_token.txt").write_text("123:abc\n", encoding="utf-8")
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    assert A.recall_key() == hmac.new(b"123:abc", b"recall-v1", hashlib.sha256).hexdigest()
    (tmp_path / "bot_token.txt").unlink()
    assert A.recall_key() == ""            # нет токена — нет ключа, хендлер отвечает 403


# ── качество: случай «Что купить по общим спискам?» ────────────────────

@pytest.fixture
def messy(data):
    notes = json.loads((data / "notes.json").read_text(encoding="utf-8"))
    notes += [
        {"id": 20, "user_id": O, "text": ("Бэкап: что должен быть в списке — " + "расшифровать бэкап при катастрофе. " * 30)},
        {"id": 21, "user_id": O, "text": "+7 (999) 123-45-67 <b>Текст</b> <script>alert(1)</script> ' OR '1'='1"},
    ]
    (data / "notes.json").write_text(json.dumps(notes, ensure_ascii=False), encoding="utf-8")
    (data / "checklists.json").write_text(json.dumps({str(O): {"ПН/СР/ПТ": [
        {"t": "Отжимания", "d": False}, {"t": "Подъём гантелей на бицепс", "d": False}]}}, ensure_ascii=False),
        encoding="utf-8")
    with sqlite3.connect(str(data / "reminders.db")) as c:
        c.execute("INSERT INTO reminders VALUES (13, ?, ?, 'Заехать на маркетплейс', 1)", (O, O))
    (data / "shopping.json").write_text(json.dumps([
        {"id": 1, "text": "молоко", "done": False, "user_id": O},
        {"id": 2, "text": "батарейки АА", "done": False},                     # ничей → владельца
        {"id": 3, "text": "кофе", "done": True, "user_id": O},
        {"id": 4, "text": "мамин кефир", "done": False, "user_id": M},
    ], ensure_ascii=False), encoding="utf-8")
    return data


def test_shop_list_in_corpus_and_isolated(messy):
    mine = [d for d in R.collect(O) if d["kind"] == "shop"]
    assert len(mine) == 1 and "молоко" in mine[0]["text"] and "батарейки" in mine[0]["text"]
    assert "Уже куплено: кофе" in mine[0]["text"] and "кефир" not in mine[0]["text"]
    m = [d for d in R.collect(M) if d["kind"] == "shop"]
    assert len(m) == 1 and "кефир" in m[0]["text"] and "молоко" not in m[0]["text"]


def test_what_to_buy_finds_lists_first(messy):
    hits = R.search(O, "Что купить по общим спискам?")
    top = [h["src"] for h in hits[:2]]
    assert "shop:list" in top and any(s.startswith("shared:") for s in top), top
    shared = next(h for h in hits if h["src"].startswith("shared:"))
    assert "что купить" in shared["text"] and "молоко" in shared["text"]


def test_chunks_respect_words():
    text = " ".join(f"слово{i}" for i in range(400))
    ch = R.chunks(text)
    assert len(ch) > 1
    words = set(text.split())
    for c in ch:
        assert c.split()[0] in words and c.split()[-1] in words      # ни один кусок не режет слово
    assert all(len(c) <= R.CHUNK for c in ch)


def test_only_cited_sources_shown(A, messy):
    async def ai(msgs):
        return "Купить молоко и батарейки АА [1]."
    res = _run(A.answer(O, "Что купить по спискам?", ai=ai))
    assert [s["n"] for s in res["sources"]] == [1] and res["found"] > 1     # нашлось много, показан только [1]


def test_no_citations_no_sources(A, messy):
    async def ai(msgs):
        return "В записях этого нет."
    res = _run(A.answer(O, "Что купить?", ai=ai))
    assert res["ai"] and res["sources"] == []


def test_fallback_limited(A, messy):
    async def ai(msgs):
        raise TimeoutError()
    res = _run(A.answer(O, "бэкап сервер список купить маркетплейс", ai=ai))
    assert len(res["sources"]) <= R.FALLBACK_SHOW and res["answer"].count("\n[") <= R.FALLBACK_SHOW


# ── «когда у меня …»: время напоминаний ──────────────────────────────

@pytest.fixture
def rems(tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    monkeypatch.setattr(R, "DATA_DIR", tmp_path)
    monkeypatch.setattr(R, "DB_PATH", tmp_path / "reminders.db")
    monkeypatch.setattr(R, "STEM", _STEMMER)
    (tmp_path / "notes.json").write_text(json.dumps([
        {"id": 2, "user_id": O, "text": "касяня #Папа #Слово"},
        {"id": 3, "user_id": O, "text": "Соня: орхидеи. Васильев Константин Владимирович (21.09) — папа."}],
        ensure_ascii=False), encoding="utf-8")
    sun19 = int(datetime(2026, 10, 4, 19, 0, tzinfo=ZoneInfo("Europe/Moscow")).timestamp())
    with sqlite3.connect(str(tmp_path / "reminders.db")) as c:
        c.execute("CREATE TABLE reminders (id INTEGER PRIMARY KEY, chat_id INTEGER, user_id INTEGER, text TEXT, "
                  "kind TEXT, interval_seconds INTEGER, weekday_time_hhmm TEXT, next_run_utc_ts INTEGER, enabled INTEGER)")
        c.execute("CREATE TABLE user_settings (user_id INTEGER PRIMARY KEY, timezone TEXT)")
        c.execute("INSERT INTO user_settings VALUES (?, 'America/Argentina/Buenos_Aires')", (M,))
        c.executemany("INSERT INTO reminders VALUES (?,?,?,?,?,?,?,?,?)", [
            (1, O, O, "Созвон с папой", "weekly", None, "6|19:00", sun19, 1),
            (2, O, O, "Собираться, автобус в 6:39", "once", None, None, sun19 + 86400 * 2 - 45060, 1),
            (3, O, O, "Пить воду", "every", 7200, None, sun19, 2),
            (4, M, M, "Созвон с сыном", "weekly", None, None, sun19, 1),
        ])
    return tmp_path


def test_reminder_text_has_when(rems):
    docs = {d["src"]: d for d in R.collect(O)}
    t = docs["rem:1"]["text"]
    assert "Созвон с папой" in t and "Следующий раз: 04.10.2026 в 19:00 (вс)" in t and "каждую неделю" in t
    assert docs["rem:1"]["date"] == "04.10.2026" and docs["rem:1"]["title"] == "Созвон с папой"
    assert "Когда:" in docs["rem:2"]["text"] and "Повтор" not in docs["rem:2"]["text"]
    assert "каждые 2 ч" in docs["rem:3"]["text"] and "на паузе" in docs["rem:3"]["text"]


def test_reminder_time_in_users_tz(rems):
    t = {d["src"]: d for d in R.collect(M)}["rem:4"]["text"]
    assert "04.10.2026 в 13:00" in t                  # 19:00 МСК = 13:00 в Буэнос-Айресе


def test_when_question_finds_reminder_first(rems):
    hits = R.search(O, "когда у меня созвон с папой?")
    assert hits[0]["src"] == "rem:1"
    msgs = R.build_prompt("когда у меня созвон с папой?", hits)
    assert "04.10.2026 в 19:00" in msgs[1]["content"]


def test_old_schema_without_kind(data):
    t = {d["src"]: d for d in R.collect(O)}["rem:10"]["text"]
    assert t.startswith("Напоминание: Продлить домен")       # старая схема без kind/next_run — не падает



@pytest.mark.parametrize('stemmer', [_STEMMER, R.light_stem])
@pytest.mark.parametrize('query', ['про связь', 'про связь с папой', 'созвон с отцом', 'позвонить папе', 'когда созвонюсь с папой'])
def test_call_paraphrases_do_not_pull_testing_or_other_families(data, monkeypatch, query, stemmer):
    monkeypatch.setattr(R, "STEM", stemmer)
    with sqlite3.connect(str(R.DB_PATH)) as db:
        db.execute("INSERT INTO reminders VALUES (20,?,?,?,1)", (O, O, 'Созвон с папой'))
    notes = json.loads((data / 'notes.json').read_text())
    notes.extend([
        {'id': 21, 'user_id': O, 'text': 'Тесты, связанные с изменениями: smoke sanity регрессия'},
        {'id': 22, 'user_id': O, 'text': 'Соня Васильева. Ее папа Константин — полковник, учитель.'}])
    (data / 'notes.json').write_text(json.dumps(notes))
    # Even a misleading dense ranking cannot beat a complete explicit concept match.
    def dense(query, docs, uid, embed):
        return [(i, 0.95 if d['src'] == 'note:21' else 0.65) for i, d in enumerate(docs)]
    monkeypatch.setattr(R, 'dense', dense)
    hits = R.search(O, query, embed=lambda *_: [])
    assert hits and {hit['src'] for hit in hits} == {'rem:20'}


def test_dense_relative_cutoff_keeps_clear_semantic_match(data, monkeypatch):
    docs = R.collect(O)
    target = next(i for i, d in enumerate(docs) if d['src'] == 'note:4')
    unrelated = next(i for i, d in enumerate(docs) if d['src'] == 'note:1')
    monkeypatch.setattr(R, 'dense', lambda *a: [(target, .85), (unrelated, .46)])
    assert [d['src'] for d in R.search(O, 'зимняя резина', embed=lambda *_: [])] == ['note:4']


def test_stopword_only_query_never_uses_random_dense_results(data, monkeypatch):
    monkeypatch.setattr(R, 'dense', lambda *a: [(0, .99)])
    assert R.search(O, 'что я', embed=lambda *_: []) == []


def test_call_answer_prompt_receives_only_call(A, data):
    with sqlite3.connect(str(R.DB_PATH)) as db:
        db.execute("INSERT INTO reminders VALUES (20,?,?,?,1)", (O, O, 'Созвон с папой'))
    async def ai(messages):
        assert 'Созвон с папой' in messages[1]['content']
        assert 'AdGuard' not in messages[1]['content']
        assert 'биографии' in messages[0]['content']
        return 'Созвон с папой [1].'
    result = _run(A.answer(O, 'про связь', ai=ai))
    assert result['sources'][0]['id'] == 'rem:20' and result['found'] == 1
