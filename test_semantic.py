"""
test_semantic.py — unit-тесты для semantic_addon.py и кнопки edittime.

Покрывает чистую логику без реальной модели и без живого Telegram:
  - нормализация запроса (_query_variants) — защита от склеек whisper
    ("про куртку" -> "прокуртку")
  - регэксп триггера поиска (FIND_RE)
  - регистрация хендлеров (group=-3, команда /find) — паттерн _FakeApp
    из test_handler_groups.py
  - ресинк индекса с источниками (resync) — на временной БД, с
    подменённым _embed (без загрузки ONNX-модели)
  - формат callback_data кнопки "🕐 Время" (edittime:ID)

Модель НЕ грузится в этих тестах — _embed подменяется фейковым детермини-
рованным вектором. Качество самих эмбеддингов проверено вживую в проде,
здесь проверяется только логика (диффы, регэкспы, регистрация).

Запуск: cd /root/telegram_bot && ./venv/bin/python -m pytest test_semantic.py -v
"""
from __future__ import annotations

import re
import sqlite3
import sys

import numpy as np
import pytest

sys.path.insert(0, "/root/telegram_bot")

import semantic_addon as S


# ── _query_variants ──────────────────────────────────────────────────────
class TestQueryVariants:
    def test_plain_word_unchanged(self):
        assert S._query_variants("куртку") == ["куртку"]

    def test_separate_prefix_stripped(self):
        variants = S._query_variants("про куртку")
        assert "про куртку" in variants
        assert "куртку" in variants

    def test_glued_prefix_stripped(self):
        # whisper иногда лепит: "про куртку" -> "прокуртку"
        variants = S._query_variants("прокуртку")
        assert "прокуртку" in variants
        assert "куртку" in variants

    def test_glued_login(self):
        variants = S._query_variants("прологин")
        assert "логин" in variants

    def test_short_remainder_not_stripped(self):
        # остаток короче 3 букв не отрезаем, иначе "про" -> "" (мусор)
        assert S._query_variants("про") == ["про"]

    def test_empty_query(self):
        assert S._query_variants("") == []

    def test_no_duplicate_variants(self):
        variants = S._query_variants("про про")
        lowered = [v.lower() for v in variants]
        assert len(lowered) == len(set(lowered))


# ── FIND_RE ───────────────────────────────────────────────────────────────
class TestFindRegex:
    @pytest.mark.parametrize("text,expected", [
        ("найди про куртку", "куртку"),
        ("найди куртку", "куртку"),
        ("Найди ПРО куртку", "куртку"),
        ("найди   куртки в шкафу", "куртки в шкафу"),
    ])
    def test_matches_and_extracts(self, text, expected):
        m = S.FIND_RE.match(text)
        assert m is not None
        assert m.group(1).strip() == expected

    @pytest.mark.parametrize("text", [
        "запиши куртку в шкаф",
        "программа для теста",  # не должно ловиться на одно лишь "про" внутри слова
        "",
        "найди",                # нет аргумента после "найди" — не матчим
    ])
    def test_does_not_match(self, text):
        assert S.FIND_RE.match(text) is None


# ── формат callback_data кнопки "🕐 Время" ─────────────────────────────────
# Паттерн дублирует regex из bot_callbacks.py (он определён внутри функции,
# не как модульная константа) — это регресс-проверка на стабильность формата.
class TestEdittimeCallbackRegex:
    EDITTIME_RE = re.compile(r"^edittime:(\d+)$")

    @pytest.mark.parametrize("data,expected_id", [
        ("edittime:535", "535"),
        ("edittime:1", "1"),
    ])
    def test_matches(self, data, expected_id):
        m = self.EDITTIME_RE.match(data)
        assert m is not None
        assert m.group(1) == expected_id

    @pytest.mark.parametrize("data", [
        "edit:535",        # кнопка "Текст", не "Время"
        "edittime:",       # без id
        "edittime:abc",    # не число
        "shift:535:600",   # другой паттерн карточки
    ])
    def test_does_not_match(self, data):
        assert self.EDITTIME_RE.match(data) is None


# ── регистрация хендлеров ───────────────────────────────────────────────
class _FakeApp:
    """Ловит add_handler(handler, group=...) — паттерн из test_handler_groups.py."""
    def __init__(self):
        self.handlers = []

    def add_handler(self, handler, group=0):
        self.handlers.append((handler, group))


def _fake_embed(text, is_query):
    """Детерминированный фейковый вектор вместо реальной ONNX-модели."""
    rng = np.random.default_rng(abs(hash(text)) % (2**32))
    v = rng.random(S.DIM).astype("float32")
    return v / np.linalg.norm(v)


class TestSemanticRegister:
    def test_registers_find_command_and_text_handler(self, monkeypatch, tmp_path):
        db_path = tmp_path / "test_reminders.db"
        monkeypatch.setattr(S, "DB_PATH", str(db_path))
        # подменяем модель, чтобы фоновый прогрев не грузил реальный ONNX
        monkeypatch.setattr(S, "_embed", _fake_embed)

        import asyncio

        class TestLoop:
            def create_task(self, coroutine):
                coroutine.close()

        monkeypatch.setattr(
            asyncio,
            "get_event_loop",
            lambda: TestLoop(),
        )

        app = _FakeApp()
        S.register(app)

        groups = [g for _, g in app.handlers]
        assert -3 in groups, "MessageHandler должен быть в group=-3 (раньше catchall)"

        from telegram.ext import CommandHandler
        cmd_handlers = [h for h, _g in app.handlers if isinstance(h, CommandHandler)]
        assert any("find" in h.commands for h in cmd_handlers), \
            "команда /find должна быть зарегистрирована"


# ── resync: сверка индекса с источниками ──────────────────────────────────
class TestResync:
    def _setup_db(self, tmp_path) -> str:
        db_path = tmp_path / "reminders.db"
        con = sqlite3.connect(str(db_path))
        con.execute(
            "CREATE TABLE reminders (id INTEGER PRIMARY KEY, text TEXT, enabled INTEGER)"
        )
        con.execute(
            "INSERT INTO reminders (id, text, enabled) VALUES (1, 'активное напоминание', 1)"
        )
        con.execute(
            "INSERT INTO reminders (id, text, enabled) VALUES (2, 'выключенное напоминание', 0)"
        )
        con.commit()
        con.close()
        return str(db_path)

    def test_resync_indexes_active_only_and_removes_stale(self, monkeypatch, tmp_path):
        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(S, "DB_PATH", db_path)
        monkeypatch.setattr(S, "_embed", _fake_embed)

        import notes_storage
        monkeypatch.setattr(
            notes_storage, "load_notes",
            lambda: [{"id": 10, "text": "тестовая заметка"}],
        )

        S._ensure_schema()
        # кладём "мусор", которого больше нет в источниках — должен удалиться
        S.index_item("note:999", "удалённая заметка", "note")

        indexed, removed = S.resync()

        assert removed >= 1
        assert indexed >= 2  # note:10 + rem:1

        with S._conn() as c:
            ids = {row[0] for row in c.execute("SELECT item_id FROM sem_index")}

        assert "note:999" not in ids, "удалённый из источников объект должен пропасть из индекса"
        assert "note:10" in ids, "актуальная заметка должна попасть в индекс"
        assert "rem:1" in ids, "активное напоминание должно попасть в индекс"
        assert "rem:2" not in ids, "выключенное напоминание не должно попадать в индекс"

    def test_resync_reindexes_changed_text(self, monkeypatch, tmp_path):
        db_path = self._setup_db(tmp_path)
        monkeypatch.setattr(S, "DB_PATH", db_path)
        monkeypatch.setattr(S, "_embed", _fake_embed)

        import notes_storage
        monkeypatch.setattr(notes_storage, "load_notes", lambda: [])

        S._ensure_schema()
        S.index_item("rem:1", "старый текст", "reminder")

        indexed, _removed = S.resync()

        assert indexed >= 1, "изменённый текст напоминания должен переиндексироваться"
        with S._conn() as c:
            row = c.execute(
                "SELECT text FROM sem_index WHERE item_id='rem:1'"
            ).fetchone()
        assert row[0] == "активное напоминание", "текст в индексе должен обновиться"


# ── SEMSIG v1: смена модели / версии fastembed → полный пересчёт векторов ──────────
class TestModelSignature:
    def _db(self, tmp_path, monkeypatch, notes):
        db_path = str(tmp_path / "reminders.db")
        con = sqlite3.connect(db_path)
        con.execute("CREATE TABLE reminders (id INTEGER PRIMARY KEY, text TEXT, enabled INTEGER)")
        con.commit()
        con.close()
        monkeypatch.setattr(S, "DB_PATH", db_path)
        import notes_storage
        monkeypatch.setattr(notes_storage, "load_notes", lambda: notes)
        S._ensure_schema()

    def _old_embed(self, text, is_query):
        """«Старая» модель: другой вектор для того же текста (как CLS вместо среднего)."""
        return _fake_embed("old::" + text, is_query)

    def test_unknown_signature_reindexes_everything_and_reports(self, monkeypatch, tmp_path):
        self._db(tmp_path, monkeypatch, [{"id": 1, "text": "куртка в шкафу"}, {"id": 2, "text": "пароль от роутера"}])
        monkeypatch.setattr(S, "_embed", self._old_embed)
        S.index_item("note:1", "куртка в шкафу", "note")       # индекс собран старой моделью, подписи нет
        S.index_item("note:2", "пароль от роутера", "note")
        monkeypatch.setattr(S, "_embed", _fake_embed)
        monkeypatch.setattr(S, "_model_sig", lambda: "M|fastembed 0.8.0")

        indexed, removed = S.resync()
        assert (indexed, removed) == (2, 0)                    # тексты те же, но векторы пересчитаны
        with S._conn() as c:
            v = np.frombuffer(c.execute("SELECT vec FROM sem_index WHERE item_id='note:1'").fetchone()[0], dtype=np.float32)
        assert np.allclose(v, _fake_embed("куртка в шкафу", False))
        import json
        rep = json.loads(S._meta_get("last_reindex"))
        assert S._meta_get("sig") == "M|fastembed 0.8.0" and rep["old_sig"] is None
        assert rep["total"] == 2 and rep["compared"] == 2 and rep["changed"] == 2 and rep["min"] < 0.99

    def test_same_signature_touches_only_changed_text(self, monkeypatch, tmp_path):
        self._db(tmp_path, monkeypatch, [{"id": 1, "text": "куртка в шкафу"}])
        monkeypatch.setattr(S, "_embed", _fake_embed)
        monkeypatch.setattr(S, "_model_sig", lambda: "M|fastembed 0.8.0")
        assert S.resync() == (1, 0)
        calls = []
        monkeypatch.setattr(S, "_embed", lambda t, is_query: calls.append(t) or _fake_embed(t, is_query))
        assert S.resync() == (0, 0) and calls == []           # ничего не пересчитывали зря

    def test_version_bump_triggers_full_reindex_again(self, monkeypatch, tmp_path):
        self._db(tmp_path, monkeypatch, [{"id": 1, "text": "куртка"}, {"id": 2, "text": "роутер"}])
        monkeypatch.setattr(S, "_embed", _fake_embed)
        monkeypatch.setattr(S, "_model_sig", lambda: "M|fastembed 0.5.1")
        S.resync()
        monkeypatch.setattr(S, "_model_sig", lambda: "M|fastembed 0.8.0")
        assert S.resync() == (2, 0)
        import json
        rep = json.loads(S._meta_get("last_reindex"))
        assert rep["old_sig"] == "M|fastembed 0.5.1" and rep["changed"] == 0 and rep["min"] > 0.999

    def test_dimension_change_counted_not_crashing(self, monkeypatch, tmp_path):
        self._db(tmp_path, monkeypatch, [{"id": 1, "text": "куртка"}])
        S._store("note:1", "note", "куртка", np.ones(64, dtype=np.float32) / 8)   # вектор другого размера
        monkeypatch.setattr(S, "_embed", _fake_embed)
        monkeypatch.setattr(S, "_model_sig", lambda: "M|fastembed 0.8.0")
        assert S.resync() == (1, 0)
        import json
        assert json.loads(S._meta_get("last_reindex"))["dim_mismatch"] == 1
        assert S.search("куртка", top_k=1)[0][0] == "note:1"   # поиск работает, без ошибки размеров

    def test_failed_embedding_keeps_old_signature(self, monkeypatch, tmp_path):
        self._db(tmp_path, monkeypatch, [{"id": 1, "text": "куртка"}, {"id": 2, "text": "роутер"}])
        monkeypatch.setattr(S, "_model_sig", lambda: "M|fastembed 0.8.0")

        def boom(t, is_query):
            if t == "роутер":
                raise RuntimeError("onnx")
            return _fake_embed(t, is_query)
        monkeypatch.setattr(S, "_embed", boom)
        with pytest.raises(RuntimeError):
            S.resync()
        assert S._meta_get("sig") is None                      # следующая сверка снова пересчитает всё

    def test_resync_creates_schema_itself(self, monkeypatch, tmp_path):
        db_path = str(tmp_path / "fresh.db")
        monkeypatch.setattr(S, "DB_PATH", db_path)
        import notes_storage
        monkeypatch.setattr(notes_storage, "load_notes", lambda: [])
        monkeypatch.setattr(S, "_embed", _fake_embed)
        assert S.resync() == (0, 0)                            # раньше: «no such table: sem_index»

    def test_signature_names_model_and_fastembed_version(self):
        sig = S._model_sig()
        assert sig.startswith(S.MODEL_NAME + "|fastembed ")

    def test_first_resync_soon_after_start(self, monkeypatch):
        import asyncio
        delays = []

        async def fake_sleep(d):
            delays.append(d)
            if len(delays) >= 3:
                raise asyncio.CancelledError
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(S, "resync", lambda: (0, 0))
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(S._resync_loop(600))
        assert delays == [60, 600, 600]

    def test_pooling_warning_silenced(self, monkeypatch):
        import types
        import warnings

        class TE:
            def __init__(self, name, **kwargs):
                warnings.warn("The model X now uses mean pooling instead of CLS embedding.", UserWarning)
        monkeypatch.setitem(sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=TE))
        monkeypatch.setattr(S, "_model", None)
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            S._get_model()
        assert not [x for x in w if "mean pooling" in str(x.message)]


# ── Background index reconciliation: one worker, no concurrent SQLite writes ──
def _await_resync_idle(timeout=3.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with S._resync_state_lock:
            if not S._resync_running:
                return
        time.sleep(0.01)
    pytest.fail("semantic background worker did not become idle")


def test_note_resync_coalesces_requests_without_losing_last_change(monkeypatch):
    import threading
    entered = threading.Event()
    resume = threading.Event()
    calls = []

    def fake_resync():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            entered.set()
            assert resume.wait(3), "first resync did not resume"
        return 0, 0

    monkeypatch.setattr(S, "resync", fake_resync)
    try:
        S.request_resync()
        assert entered.wait(3), "first resync was not started"
        for _ in range(40):
            S.request_resync()
    finally:
        resume.set()
    _await_resync_idle()
    assert calls == [1, 2], "many saves during one resync must trigger one follow-up pass"


def test_periodic_and_note_resync_never_run_in_parallel(monkeypatch):
    import threading
    import time
    gate = threading.Barrier(3)
    state_lock = threading.Lock()
    active = 0
    maximum = 0

    def fake_once():
        nonlocal active, maximum
        with state_lock:
            active += 1
            maximum = max(maximum, active)
        try:
            time.sleep(0.04)
            return 0, 0
        finally:
            with state_lock:
                active -= 1

    monkeypatch.setattr(S, "_resync_once", fake_once)
    threads = [threading.Thread(target=lambda: (gate.wait(), S.resync())) for _ in range(2)]
    for thread in threads:
        thread.start()
    gate.wait(timeout=3)
    for thread in threads:
        thread.join(timeout=3)
        assert not thread.is_alive()
    assert maximum == 1, "simultaneous reconciliations can contend for the same SQLite table"


def test_background_resync_exception_does_not_leave_worker_stuck(monkeypatch):
    import threading
    called = threading.Event()

    def failure():
        called.set()
        raise RuntimeError("simulated index failure")

    monkeypatch.setattr(S, "resync", failure)
    S.request_resync()
    assert called.wait(3)
    _await_resync_idle()
    completed = threading.Event()
    monkeypatch.setattr(S, "resync", lambda: completed.set())
    S.request_resync()
    assert completed.wait(3), "a later resync must start after a failed attempt"
    _await_resync_idle()


def test_note_save_schedules_one_semantic_resync_after_persisting(monkeypatch):
    import notes_addon
    import notes_storage

    calls = []
    monkeypatch.setattr(notes_storage, "save_notes", lambda notes, path: calls.append("saved"))
    monkeypatch.setattr(S, "request_resync", lambda: calls.append("scheduled"))
    notes_addon._save([{"id": 1, "user_id": 507121583, "text": "проверка"}])
    assert calls == ["saved", "scheduled"]


def test_concurrent_model_initialization(monkeypatch):
    import threading
    import time
    import types
    from concurrent.futures import ThreadPoolExecutor

    calls = []
    gate = threading.Barrier(8)

    def factory(name, **kwargs):
        calls.append((name, kwargs))
        time.sleep(0.03)
        return object()

    monkeypatch.setitem(
        sys.modules,
        "fastembed",
        types.SimpleNamespace(TextEmbedding=factory),
    )
    monkeypatch.setattr(S, "_model", None)

    def load():
        gate.wait(timeout=5)
        return S._get_model()

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(load) for _ in range(8)]
        models = [future.result(timeout=10) for future in futures]

    assert len(calls) == 1
    assert all(model is models[0] for model in models)
    assert calls == [(S.MODEL_NAME, {"threads": 1})]
