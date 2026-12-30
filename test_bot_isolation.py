"""Изоляция пользователей в боте: гость не видит и не меняет чужое.

Каждый тест — конкретная найденная дыра (до правки он падал).
Данные — в памяти/временной папке, реальные файлы не трогаются.
"""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

O, X = 507121583, 993665110   # владелец, гость


def run(coro):
    try:
        return asyncio.run(coro)
    except Exception as e:  # ApplicationHandlerStop и т.п. — нам важен результат
        if type(e).__name__ == "ApplicationHandlerStop":
            return None
        raise


def msg_update(uid, chat=None):
    m = NS(reply_text=AsyncMock(), text="", message_thread_id=None)
    return NS(effective_user=NS(id=uid), effective_chat=NS(id=chat or uid, type="private"),
              message=m, effective_message=m, callback_query=None)


def cb_update(uid, data, chat=None):
    q = NS(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(), edit_message_reply_markup=AsyncMock(),
           delete_message=AsyncMock(), from_user=NS(id=uid), message=NS(chat=NS(id=chat or uid)))
    return NS(effective_user=NS(id=uid), effective_chat=NS(id=chat or uid, type="private"),
              callback_query=q, message=None, effective_message=None)


def ctx(args=None):
    return NS(args=args or [], bot_data={}, user_data={}, application=NS(bot_data={}),
              bot=NS(send_message=AsyncMock(), edit_message_reply_markup=AsyncMock(), delete_message=AsyncMock()))


# ── заметки ──────────────────────────────────────────────────────────────────
@pytest.fixture
def notes(monkeypatch):
    import notes_addon as na
    store = {"n": [{"id": 1, "text": "СЕКРЕТ владельца", "tags": [], "user_id": O},
                   {"id": 2, "text": "заметка гостя", "tags": [], "user_id": X}]}
    monkeypatch.setattr(na, "_load", lambda: json.loads(json.dumps(store["n"])))
    monkeypatch.setattr(na, "_save", lambda n: store.update(n=n))
    monkeypatch.setattr(na, "is_allowed", lambda u, b: True)
    return store


def test_note_upgrade_archive_restore_only_own(notes):
    import notes_addon as na
    u = msg_update(X)
    run(na.cmd_note_upgrade(u, ctx(["1", "взлом"])))
    assert "СЕКРЕТ" not in str(u.message.reply_text.call_args)          # раньше показывал 300 символов
    assert notes["n"][0]["text"] == "СЕКРЕТ владельца"
    run(na.cmd_note_archive(msg_update(X), ctx(["1"])))
    assert not notes["n"][0].get("archived_at")
    run(na.cmd_note_upgrade(msg_update(X), ctx(["2", "моё"])))
    assert notes["n"][1]["text"].endswith("моё")                         # своё — можно
    notes["n"][0]["archived_at"] = "2026-01-01"
    run(na.cmd_note_restore(msg_update(X), ctx(["1"])))
    assert notes["n"][0]["archived_at"] == "2026-01-01"


def test_notes_renumber_does_not_drop_others(notes):
    import notes_addon as na
    run(na.cmd_notes_renumber(msg_update(O), ctx()))
    assert len(notes["n"]) == 2 and {n["id"] for n in notes["n"]} == {1, 2}


def test_ownerless_notes_migrated_to_owner(monkeypatch):
    import notes_addon as na
    store = {"n": [{"id": 1, "text": "с компьютера"}, {"id": 2, "text": "г", "user_id": X}]}
    monkeypatch.setattr(na, "_load", lambda: store["n"])
    monkeypatch.setattr(na, "_save", lambda n: store.update(n=n))
    na._migrate_ownerless_notes()
    assert store["n"][0]["user_id"] == O and store["n"][1]["user_id"] == X


def test_catchall_note_buttons_only_own(monkeypatch):
    import catchall_addon as ca
    store = {"n": [{"id": 1, "text": "СЕКРЕТ", "user_id": O}]}
    monkeypatch.setattr(ca, "load_notes", lambda: json.loads(json.dumps(store["n"])))
    monkeypatch.setattr(ca, "save_notes", lambda n: store.update(n=n))
    import config
    monkeypatch.setattr(config, "is_allowed", lambda u, b: True)
    run(ca.catchall_del_callback(cb_update(X, "catchall_del:1"), ctx()))
    assert len(store["n"]) == 1                                          # не удалил чужую
    u = cb_update(X, "catchall_edit:1")
    c = ctx()
    run(ca.catchall_edit_callback(u, c))
    assert "pending_catchall_edit" not in c.user_data
    run(ca.catchall_del_callback(cb_update(O, "catchall_del:1"), ctx()))
    assert store["n"] == []                                              # своё — удаляется


# ── вложения из бота ─────────────────────────────────────────────────────────
def test_attach_menu_and_save_only_own(monkeypatch, tmp_path):
    import attach_file_addon as af
    np, tp = tmp_path / "notes.json", tmp_path / "todos.json"
    np.write_text(json.dumps([{"id": 1, "text": "СЕКРЕТ", "user_id": O}, {"id": 2, "text": "гость", "user_id": X},
                              {"id": 3, "text": "старая без владельца"}], ensure_ascii=False), encoding="utf-8")
    tp.write_text(json.dumps({str(O): {"main": [{"id": 1, "text": "задача владельца"}]},
                              str(X): {"main": [{"id": 1, "text": "задача гостя"}]}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(af, "_NOTES_PATH", str(np))
    monkeypatch.setattr(af, "_TODOS_PATH", str(tp))
    monkeypatch.setattr(af, "_ATTACH_DIR", str(tmp_path / "att"))
    assert [n["id"] for n in af._recent_notes(5, X)] == [2]
    assert sorted(n["id"] for n in af._recent_notes(5, O)) == [1, 3]
    assert [t["text"] for t in af._recent_todos(5, X)] == ["задача гостя"]
    assert af._save_attachment("note", 1, b"x", "a.txt", "text/plain", X) is None   # чужая заметка
    assert af._save_attachment("todo", 1, b"x", "a.txt", "text/plain", X) is not None
    todos = json.loads(tp.read_text(encoding="utf-8"))
    assert todos[str(X)]["main"][0].get("attachments") and not todos[str(O)]["main"][0].get("attachments")


def test_photo_notes_not_hardcoded_to_owner():
    src = open(REPO / "photo_addon.py", encoding="utf-8").read()
    assert '"user_id": 507121583' not in src


# ── напоминания: кнопки с номером ────────────────────────────────────────────
class FakeDb:
    def __init__(self, rows):
        self.rows = rows

    async def get_by_id(self, rid):
        return self.rows.get(rid)


def test_rem_accessible_rule():
    from bot_callbacks import _rem_accessible
    db = FakeDb({5: NS(user_id=O, chat_id=O), 6: NS(user_id=O, chat_id=-100)})
    assert not run(_rem_accessible(db, 5, X, X))          # чужое в личке владельца
    assert run(_rem_accessible(db, 5, O, O))
    assert run(_rem_accessible(db, 6, X, -100))           # общая группа — видно всем участникам
    assert run(_rem_accessible(db, 404, X, X))            # удалённое: чистка ограничена своим чатом


def test_dismiss_and_edit_check_access():
    src = open(REPO / "bot_callbacks.py", encoding="utf-8").read()
    for pref in ("m_dismiss.group(1))", "m_edit.group(1))"):
        i = src.index(pref)
        assert "_rem_accessible(db, rid, user_id, chat_id)" in src[i:i + 200], pref
    assert "WHERE rem_id=? AND chat_id=?" in src


def test_checklist_toggle_foreign(monkeypatch):
    import checklist_addon as cl
    row = NS(id=5, user_id=O, chat_id=O, text="Чек", checklist=json.dumps([{"t": "а", "d": False}]))
    upd = []

    class Db(FakeDb):
        async def update_checklist(self, rid, js):
            upd.append(js)
    c = ctx()
    c.application = NS(bot_data={"db": Db({5: row})})
    run(cl.cb_checklist_toggle(cb_update(X, "chk:5:0"), c))
    assert upd == []
    run(cl.cb_checklist_toggle(cb_update(O, "chk:5:0"), c))
    assert len(upd) == 1


# ── задачи ───────────────────────────────────────────────────────────────────
@pytest.fixture
def todos(monkeypatch):
    import todo_addon as ta
    store = {"d": {str(O): {"main": [{"id": 1, "text": "о1", "done": True}, {"id": 2, "text": "о2"}]},
                   str(X): {"main": [{"id": 1, "text": "г1", "done": True}, {"id": 2, "text": "г2"}]}}}
    monkeypatch.setattr(ta, "_load", lambda: json.loads(json.dumps(store["d"])))
    monkeypatch.setattr(ta, "_save", lambda d: store.update(d=d))
    monkeypatch.setattr(ta, "is_allowed", lambda u, b: True)
    return store


def test_todo_buttons_touch_only_own_section(todos):
    import todo_addon as ta
    run(ta.on_callback(cb_update(X, "todo_clearall:" + str(O)), ctx()))      # подделка: имя списка = uid владельца
    assert len(todos["d"][str(O)]["main"]) == 2
    run(ta.on_callback(cb_update(X, "todo_del:main:2"), ctx()))
    assert [t["id"] for t in todos["d"][str(X)]["main"]] == [1]
    assert [t["id"] for t in todos["d"][str(O)]["main"]] == [1, 2]
    assert set(todos["d"]) == {str(O), str(X)}                               # в корне не появилось мусора
    run(ta.on_callback(cb_update(X, "todo_clear:main"), ctx()))
    assert todos["d"][str(X)]["main"] == [] and len(todos["d"][str(O)]["main"]) == 2
    run(ta.on_callback(cb_update(X, "todo_clearall:main"), ctx()))
    assert len(todos["d"][str(O)]["main"]) == 2


def test_todo_lists_and_deadline_own(todos):
    import todo_addon as ta
    u = msg_update(X)
    run(ta.cmd_todo_lists(u, ctx()))
    out = u.message.reply_text.call_args[0][0]
    assert "main" in out and str(O) not in out
    u = msg_update(X)
    run(ta.cmd_todo_deadline(u, ctx(["2", "завтра", "18:00"])))
    assert "Дедлайн" in u.message.reply_text.call_args[0][0]
    assert "deadline_at" in todos["d"][str(X)]["main"][1] and "deadline_at" not in todos["d"][str(O)]["main"][1]


# ── чтение: дайджест, план дня, поиск, inline, покупки ───────────────────────
def test_digest_and_today_plan_only_own(monkeypatch, tmp_path):
    import digest_addon as dg
    import quick_addon as qa
    from pathlib import Path
    data = {"/root/telegram_bot/Data/todos.json": {str(O): {"main": [{"id": 1, "text": "ЗАДАЧА владельца"}]},
                                                   str(X): {"main": [{"id": 1, "text": "задача гостя"}]}},
            "/root/telegram_bot/Data/birthdays.json": [
                {"name": "Друг владельца", "day": 1, "month": 1, "user_id": O},
                {"name": "Друг гостя", "day": 1, "month": 1, "user_id": X}]}
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: json.dumps(data[str(self)], ensure_ascii=False)
                        if str(self) in data else real(self, *a, **k))
    gl = "\n".join(dg._get_digest_todos(X) + qa._get_active_todos(X))
    assert "задача гостя" in gl and "ЗАДАЧА владельца" not in gl
    from zoneinfo import ZoneInfo
    import datetime as _dt

    class FakeDT(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return _dt.datetime(2026, 1, 1, 9, 0, tzinfo=tz)
    monkeypatch.setattr(dg, "datetime", FakeDT)
    b = dg._get_upcoming_birthdays(ZoneInfo("Europe/Moscow"), X)
    assert any("Друг гостя" in x for x in b) and not any("владельца" in x for x in b)


def test_smart_search_collect_only_own(monkeypatch):
    import smart_search_addon as ss
    from pathlib import Path
    data = {"/root/telegram_bot/Data/notes.json": [{"id": 1, "text": "СЕКРЕТ", "user_id": O}, {"id": 2, "text": "моё", "user_id": X}],
            "/root/telegram_bot/Data/birthdays.json": [{"name": "Б_владельца", "day": 1, "month": 1, "user_id": O}],
            "/root/telegram_bot/Data/upd_values.json": {"inn": ["123"]},
            "/root/telegram_bot/Data/todos.json": {}}
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: json.dumps(data[str(self)], ensure_ascii=False)
                        if str(self) in data else real(self, *a, **k))
    from zoneinfo import ZoneInfo
    d = ss._collect_structured_data(X, ZoneInfo("Europe/Moscow"))
    blob = json.dumps(d, ensure_ascii=False)
    assert "моё" in blob and "СЕКРЕТ" not in blob and "Б_владельца" not in blob and "123" not in blob


def test_inline_personal_and_desktop_owner_only(monkeypatch, tmp_path):
    import inline_addon as ia
    np = tmp_path / "n.json"
    np.write_text(json.dumps([{"id": 2, "text": "заметка гостя", "user_id": X}], ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ia, "_NOTES_PATH", np)
    monkeypatch.setattr(ia, "_load_desktop_notes", lambda: [{"text": "С КОМПЬЮТЕРА", "tags": []}])
    assert [n["text"] for n in ia._search_notes("", user_id=X)] == ["заметка гостя"]
    assert "С КОМПЬЮТЕРА" in [n["text"] for n in ia._search_notes("", user_id=O)]
    assert "is_personal=True" in open(REPO / "inline_addon.py", encoding="utf-8").read()


def test_shopping_per_user(monkeypatch):
    import shopping_addon as sh
    store = {"i": [{"id": 1, "text": "ВЛАДЕЛЬЦА старое", "done": True},
                   {"id": 2, "text": "владельца", "done": False, "user_id": O}]}
    monkeypatch.setattr(sh, "_load", lambda: json.loads(json.dumps(store["i"])))
    monkeypatch.setattr(sh, "_save", lambda i: store.update(i=i))
    monkeypatch.setattr(sh, "is_allowed", lambda u, b: True)
    u = msg_update(X)
    run(sh.cmd_shop(u, ctx()))
    assert "владельца" not in u.message.reply_text.call_args[0][0].lower()
    run(sh.cmd_buy(msg_update(X), ctx(["хлеб"])))
    assert store["i"][-1]["user_id"] == X
    run(sh.cmd_bought(msg_update(X), ctx(["2"])))
    assert not store["i"][1]["done"]
    run(sh.cmd_shop_clear(msg_update(X), ctx()))
    assert len(store["i"]) == 3                                   # купленное владельца не тронуто
    u = msg_update(O)
    run(sh.cmd_shop(u, ctx()))
    assert "хлеб" not in u.message.reply_text.call_args[0][0]


def test_route_aliases_owner_only(monkeypatch):
    import route_addon as ra
    seen = []
    monkeypatch.setattr(ra, "_apply_alias", lambda q: ("Москва, Тверская 1", True))

    async def photon(q, limit=5):
        seen.append(q)
        return []
    monkeypatch.setattr(ra, "_photon_search", photon)
    monkeypatch.setattr(ra, "_is_address_query", lambda q: False)
    try:
        run(ra._resolve_options(X, "дом"))
    except Exception:
        pass
    assert seen and all("Тверская" not in q for q in seen)


def test_macros_owner_only_in_catchall():
    src = open(REPO / "catchall_addon.py", encoding="utf-8").read()
    assert src.count("макросы — общие, только владельцу") == 2


def test_note_delete_refuses_ambiguous_owned_id(notes, monkeypatch):
    import notes_addon as na
    import undo_addon
    import semantic_addon
    from unittest.mock import Mock
    notes["n"] += [{"id":2,"text":"duplicate", "tags":[],"user_id":X}]
    before = json.loads(json.dumps(notes["n"]))
    undo = Mock()
    semantic = Mock()
    monkeypatch.setattr(undo_addon, "record", undo)
    monkeypatch.setattr(semantic_addon, "remove_item", semantic)
    m = msg_update(X)
    run(na.cmd_note_del(m, ctx(["2"])))
    assert notes["n"] == before
    undo.assert_not_called()
    semantic.assert_not_called()
    assert "неоднозначен" in m.message.reply_text.await_args.args[0]


def test_note_delete_buttons_refuse_ambiguous_id(notes, monkeypatch):
    import notes_addon as na
    import catchall_addon as ca
    import config
    notes["n"] += [{"id":2,"text":"duplicate", "tags":[],"user_id":O}]
    before = json.loads(json.dumps(notes["n"]))
    u = msg_update(X)
    run(na.cmd_note_del(u, ctx(["2"])))
    assert notes["n"] == before
    cb = cb_update(X, "note_del:2")
    run(na.on_callback(cb, ctx()))
    assert notes["n"] == before
    cb.callback_query.delete_message.assert_not_awaited()
    monkeypatch.setattr(ca,"load_notes", lambda: json.loads(json.dumps(notes["n"])))
    monkeypatch.setattr(ca,"save_notes", lambda n: notes.update(n=n))
    monkeypatch.setattr(config,"is_allowed", lambda u,b: True)
    cb = cb_update(X, "catchall_del:2")
    run(ca.catchall_del_callback(cb, ctx()))
    assert notes["n"] == before
    cb.callback_query.delete_message.assert_not_awaited()
