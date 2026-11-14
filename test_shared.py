"""
test_shared.py — общие списки (shared_core + рендер shared_addon).

Покрывает: доступ только участникам (owner/editor/посторонний/приглашённый),
приглашения, выход/удаление, идемпотентность done, конфликт версий,
лимиты, сводки уведомлений (склейка, короткая пауза, предел ожидания, mute),
поиск списка для /sadd, архив.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# Импортируем проверяемый кандидат из текущей рабочей копии, а не службу VPS.
_test_root = Path(__file__).resolve().parent
sys.path.insert(0, str(_test_root))

import shared_core as C

assert Path(C.__file__).resolve() == (_test_root / "shared_core.py").resolve(), (
    "Регрессионные тесты импортировали рабочий shared_core вместо кандидата"
)

O, M, X, Z = 1, 2, 3, 4          # владелец, участник, посторонний, ещё один


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "DB_PATH", tmp_path / "t.db")
    up = tmp_path / "users.json"
    up.write_text(json.dumps({str(O): {"name": "Никита", "role": "owner"},
                              str(M): {"name": "Мама", "role": "admin"},
                              str(X): {"name": "Чужой", "role": "admin"},
                              str(Z): {"name": "Брат", "role": "admin"}}), encoding="utf-8")
    monkeypatch.setattr(C, "USERS_PATH", up)
    C.init_db()
    return tmp_path


def _shared(title="Продукты"):
    lid = C.create_list(O, title)
    C.invite(lid, O, M)
    C.respond_invite(lid, M, True)
    return lid


class TestAccess:
    def test_owner_sees_own_list(self):
        lid = C.create_list(O, "Продукты")
        assert [l["id"] for l in C.lists_for(O)["lists"]] == [lid]
        assert C.lists_for(X) == {"lists": [], "invites": []}

    def test_stranger_blocked_everywhere(self):
        lid = _shared()
        iid = C.add_items(lid, O, ["молоко"])[0]
        for fn in (lambda: C.list_detail(lid, X), lambda: C.add_items(lid, X, ["x"]),
                   lambda: C.set_done(iid, X, True), lambda: C.edit_item(iid, X, "y"),
                   lambda: C.delete_item(iid, X), lambda: C.clear_done(lid, X),
                   lambda: C.invite(lid, X, Z), lambda: C.list_rev(lid, X),
                   lambda: C.set_muted(lid, X, True), lambda: C.archive_list(lid, X)):
            with pytest.raises(C.AccessDenied):
                fn()
        assert C.list_detail(lid, O)["items"][0]["done"] is False

    def test_invited_but_not_accepted_has_no_access(self):
        lid = C.create_list(O, "Продукты")
        C.invite(lid, O, M)
        with pytest.raises(C.AccessDenied):
            C.list_detail(lid, M)
        inv = C.lists_for(M)["invites"]
        assert len(inv) == 1 and inv[0]["invited_by"] == "Никита"

    def test_editor_can_edit_but_not_manage(self):
        lid = _shared()
        iid = C.add_items(lid, M, ["хлеб"])[0]
        C.set_done(iid, M, True)
        for fn in (lambda: C.invite(lid, M, Z), lambda: C.archive_list(lid, M),
                   lambda: C.rename_list(lid, M, "x"), lambda: C.invitable(lid, M),
                   lambda: C.remove_member(lid, M, O)):
            with pytest.raises(C.AccessDenied):
                fn()

    def test_decline_and_leave_and_remove(self):
        lid = C.create_list(O, "Продукты")
        C.invite(lid, O, M)
        C.respond_invite(lid, M, False)
        assert C.lists_for(M) == {"lists": [], "invites": []}
        with pytest.raises(C.NotFound):
            C.respond_invite(lid, M, True)
        C.invite(lid, O, M)               # можно позвать снова
        C.respond_invite(lid, M, True)
        C.leave(lid, M)
        with pytest.raises(C.AccessDenied):
            C.list_detail(lid, M)
        with pytest.raises(ValueError):
            C.leave(lid, O)               # владелец не выходит
        C.invite(lid, O, Z)
        C.respond_invite(lid, Z, True)
        C.remove_member(lid, O, Z)
        with pytest.raises(C.AccessDenied):
            C.list_detail(lid, Z)

    def test_archived_list_closed_for_all(self):
        lid = _shared()
        C.archive_list(lid, O)
        for u in (O, M):
            with pytest.raises(C.AccessDenied):
                C.list_detail(lid, u)
            assert C.lists_for(u)["lists"] == []

    def test_invite_rules(self):
        lid = C.create_list(O, "Продукты")
        with pytest.raises(ValueError):
            C.invite(lid, O, 999)         # нет в реестре
        C.invite(lid, O, M)
        with pytest.raises(ValueError):
            C.invite(lid, O, M)           # повтор
        assert [p["uid"] for p in C.invitable(lid, O)] == [X, Z]


class TestItems:
    def test_add_many_and_order(self):
        lid = _shared()
        ids = C.add_items(lid, O, ["молоко, хлеб", "яйца\nсыр"])
        assert len(ids) == 4
        C.set_done(ids[0], M, True)
        items = C.list_detail(lid, O)["items"]
        assert [i["text"] for i in items] == ["хлеб", "яйца", "сыр", "молоко"]   # отмеченные в конце
        assert items[-1]["done_by"] == "Мама" and items[0]["added_by"] == "Никита"

    def test_done_is_idempotent(self):
        lid = _shared()
        iid = C.add_items(lid, O, ["молоко"])[0]
        assert C.set_done(iid, O, True)["changed"] is True
        assert C.set_done(iid, M, True)["changed"] is False    # второй тап не снимает отметку
        assert C.list_detail(lid, O)["items"][0]["done"] is True
        assert C.set_done(iid, M, False)["changed"] is True

    def test_edit_version_conflict(self):
        lid = _shared()
        iid = C.add_items(lid, O, ["молоко"])[0]
        v = C.list_detail(lid, O)["items"][0]["version"]
        C.edit_item(iid, M, "молоко 2.5%", version=v)
        with pytest.raises(C.Conflict):
            C.edit_item(iid, O, "кефир", version=v)            # устаревшая версия
        assert C.list_detail(lid, O)["items"][0]["text"] == "молоко 2.5%"

    def test_rev_grows_on_changes(self):
        lid = _shared()
        r0 = C.list_rev(lid, O)
        C.add_items(lid, M, ["x"])
        assert C.list_rev(lid, O) > r0

    def test_validation_and_limits(self, monkeypatch):
        lid = _shared()
        with pytest.raises(ValueError):
            C.add_items(lid, O, ["  ,  "])
        with pytest.raises(ValueError):
            C.add_items(lid, O, ["x" * 201])
        with pytest.raises(ValueError):
            C.create_list(O, "   ")
        monkeypatch.setattr(C, "MAX_ITEMS_PER_LIST", 3)
        C.add_items(lid, O, ["a, b, c"])
        with pytest.raises(ValueError):
            C.add_items(lid, O, ["d"])

    def test_clear_done(self):
        lid = _shared()
        a, b = C.add_items(lid, O, ["a, b"])
        C.set_done(a, M, True)
        assert C.clear_done(lid, M) == 1
        assert [i["text"] for i in C.list_detail(lid, O)["items"]] == ["b"]

    def test_find_list(self):
        a = C.create_list(O, "Продукты")
        b = C.create_list(O, "Ремонт дачи", "todo")
        assert C.find_list(O, "1") == a and C.find_list(O, "2") == b
        assert C.find_list(O, "рем") == b and C.find_list(O, "ПРОДУКТЫ") == a
        assert C.find_list(O, "нет такого") is None and C.find_list(X, "1") is None


class TestNotifications:
    def test_short_burst_waits_five_seconds_after_last_edit(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(C, "_now", lambda: clock[0])
        lid = _shared()
        C.collect_notifications(now=1005)
        for ts, text in [(1010, "молоко"), (1012, "хлеб"), (1014, "яйца")]:
            clock[0] = ts
            C.add_items(lid, M, [text])
            assert C.collect_notifications(now=ts) == []
        assert C.collect_notifications(now=1018.999) == []
        messages = C.collect_notifications(now=1019)
        assert messages == [{"kind": "digest", "to": O, "list_id": lid,
                             "text": "👥 «Продукты» — Мама: +молоко, +хлеб, +яйца"}]
        assert C.collect_notifications(now=1020) == []

    def test_continuous_edits_flush_at_thirty_seconds_and_start_a_new_batch(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(C, "_now", lambda: clock[0])
        lid = _shared()
        C.collect_notifications(now=1005)
        for ts in range(1010, 1040, 2):
            clock[0] = ts
            C.add_items(lid, M, [f"пункт {ts}"])
            assert C.collect_notifications(now=ts) == []
        assert C.collect_notifications(now=1039.999) == []
        messages = C.collect_notifications(now=1040)
        assert len(messages) == 1 and messages[0]["to"] == O
        assert "+пункт 1010" in messages[0]["text"] and "+пункт 1038" in messages[0]["text"]
        assert C.collect_notifications(now=1040) == []
        clock[0] = 1042
        C.add_items(lid, M, ["следующая серия"])
        assert C.collect_notifications(now=1046.999) == []
        assert C.collect_notifications(now=1047)[0]["text"].endswith("+следующая серия")

    def test_busy_list_does_not_delay_another_lists_digest(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(C, "_now", lambda: clock[0])
        first, second = _shared("Первый"), _shared("Второй")
        C.collect_notifications(now=1005)
        clock[0] = 1010
        C.add_items(first, M, ["первая покупка"])
        C.add_items(second, M, ["вторая покупка"])
        clock[0] = 1014
        C.add_items(first, M, ["ещё покупка"])
        messages = C.collect_notifications(now=1015)
        assert [n["list_id"] for n in messages] == [second]
        assert [n["list_id"] for n in C.collect_notifications(now=1019)] == [first]

    def test_invite_sent_immediately_once(self):
        lid = C.create_list(O, "Продукты")
        C.invite(lid, O, M)
        n = C.collect_notifications()
        assert n == [{"kind": "invite", "to": M, "list_id": lid, "title": "Продукты", "from_name": "Никита"}]
        assert C.collect_notifications() == []

    def test_invite_not_sent_if_already_answered(self):
        lid = C.create_list(O, "Продукты")
        C.invite(lid, O, M)
        C.respond_invite(lid, M, False)
        assert [x for x in C.collect_notifications() if x["kind"] == "invite"] == []

    def test_digest_waits_for_quiet_and_merges(self):
        lid = _shared()
        C.collect_notifications(now=9e12)               # вычистить join
        C.add_items(lid, M, ["молоко, хлеб"])
        iid = C.add_items(lid, M, ["яйца"])[0]
        C.set_done(iid, M, True)
        assert C.collect_notifications() == []          # правки только что — ждём тишины
        n = C.collect_notifications(now=9e12)
        assert len(n) == 1 and n[0]["to"] == O          # автору (маме) не шлём
        assert n[0]["text"] == "👥 «Продукты» — Мама: +молоко, +хлеб, +яйца, ✓яйца"
        assert C.collect_notifications(now=9e12) == []

    def test_digest_per_actor_and_mute(self):
        lid = _shared()
        C.invite(lid, O, Z)
        C.respond_invite(lid, Z, True)
        C.collect_notifications(now=9e12)
        C.add_items(lid, M, ["молоко"])
        C.add_items(lid, O, ["хлеб"])
        C.set_muted(lid, Z, True)
        got = {(x["to"], x["text"]) for x in C.collect_notifications(now=9e12)}
        assert got == {(O, "👥 «Продукты» — Мама: +молоко"), (M, "👥 «Продукты» — Никита: +хлеб")}

    def test_join_and_leave_notified(self):
        lid = C.create_list(O, "Продукты")
        C.invite(lid, O, M)
        C.respond_invite(lid, M, True)
        n = [x for x in C.collect_notifications(now=9e12) if x["kind"] == "digest"]
        assert n == [{"kind": "digest", "to": O, "list_id": lid,
                      "text": "👥 «Продукты» — Мама: присоединился(ась) к списку"}]

    def test_archived_list_silent(self):
        lid = _shared()
        C.collect_notifications(now=9e12)
        C.add_items(lid, M, ["молоко"])
        C.archive_list(lid, O)
        assert C.collect_notifications(now=9e12) == []

    def test_long_digest_truncated(self):
        lid = _shared()
        C.collect_notifications(now=9e12)
        C.add_items(lid, M, [", ".join(f"п{i}" for i in range(20))])
        t = C.collect_notifications(now=9e12)[0]["text"]
        assert t.endswith("…и ещё 5")


class TestBotRender:
    def test_tick_runs_daily_cleanup_even_without_notifications(self, monkeypatch):
        import asyncio
        from types import SimpleNamespace
        import shared_addon as A

        calls = []
        monkeypatch.setattr(A.C, 'cleanup_completed', lambda: calls.append('cleanup'))
        monkeypatch.setattr(A.C, 'claim_notifications', lambda: [])
        asyncio.run(A._tick(SimpleNamespace()))
        assert calls == ['cleanup']

    def test_notification_job_checks_within_five_seconds_including_startup(self, monkeypatch):
        from types import SimpleNamespace

        import shared_addon as A
        calls = []
        monkeypatch.setattr(A.config, "DB_PATH", C.DB_PATH)
        monkeypatch.setattr(A.config, "BASE_DIR", C.USERS_PATH.parent)
        app = SimpleNamespace(add_handler=lambda *args, **kwargs: None,
                              job_queue=SimpleNamespace(run_repeating=lambda *args, **kwargs: calls.append((args, kwargs))))
        A.register(app)
        assert len(calls) == 1
        args, options = calls[0]
        assert args == (A._tick,)
        assert 0 < options["interval"] <= 5 and 0 < options["first"] <= 5

    def test_tick_sends_one_merged_notification_after_the_short_pause(self, monkeypatch):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import shared_addon as A
        clock = [1000.0]
        monkeypatch.setattr(C, "_now", lambda: clock[0])
        monkeypatch.setattr(A, "_dest", lambda uid: (uid, None))
        monkeypatch.setattr(A, "_is_quiet", lambda uid: False)
        lid = _shared()
        C.collect_notifications(now=1005)
        clock[0] = 1010
        C.add_items(lid, M, ["молоко, хлеб"])
        send = AsyncMock()
        context = SimpleNamespace(bot=SimpleNamespace(send_message=send))
        asyncio.run(A._tick(context))
        send.assert_not_awaited()
        clock[0] = 1015
        asyncio.run(A._tick(context))
        assert send.await_count == 1
        assert send.await_args.args == (O, "👥 «Продукты» — Мама: +молоко, +хлеб")
        asyncio.run(A._tick(context))
        assert send.await_count == 1

    def test_overview_and_list(self, monkeypatch):
        import shared_addon as A
        monkeypatch.setattr(A, "C", C)
        lid = _shared()
        C.add_items(lid, M, ["молоко, хлеб"])
        text, kb = A.render_overview(C.lists_for(O))
        assert "Продукты" in text and "2 открыто" in text and "Мама" in text
        text, kb = A.render_list(C.list_detail(lid, O))
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
        assert any(c.startswith("sh:d:") and c.endswith(f":1:{lid}") for c in cbs)
        assert f"sh:who:{lid}" in cbs                     # владелец может звать
        assert all(len(c.encode()) <= 64 for c in cbs)
        _, kb_m = A.render_list(C.list_detail(lid, M))
        assert f"sh:who:{lid}" not in [b.callback_data for r in kb_m.inline_keyboard for b in r]

    def test_overview_invite_buttons(self):
        import shared_addon as A
        lid = C.create_list(O, "Продукты")
        C.invite(lid, O, M)
        text, kb = A.render_overview(C.lists_for(M))
        assert "Никита зовёт" in text
        assert [b.callback_data for b in kb.inline_keyboard[0]] == [f"sh:acc:{lid}", f"sh:dec:{lid}"]

    @pytest.mark.parametrize("raw,exp", [
        ("продукты: молоко, хлеб", ("продукты", "молоко, хлеб")),
        ("ремонт дачи: обои", ("ремонт дачи", "обои")),
        ("1 молоко", ("1", "молоко")),
        ("продукты", ("продукты", "")),
    ])
    def test_parse_sadd(self, raw, exp):
        import shared_addon as A
        assert A.parse_sadd(raw) == exp

    def test_dest(self):
        import shared_addon as A
        assert A._dest(A.OWNER_ID) == (A.OWNER_CHAT, A.OWNER_THREAD)


def test_core_has_no_bot_imports():
    import ast, pathlib
    tree = ast.parse(pathlib.Path(C.__file__).read_text(encoding="utf-8"))
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            mods.add(n.module.split(".")[0])
    assert not mods & {"telegram", "config", "groq", "net_utils", "db"}, mods

@pytest.mark.parametrize('command,args', [('cmd_share', ['Продукты']), ('cmd_lists', []), ('cmd_sadd', [])])
def test_owner_commands_go_to_shared_topic_from_private_chat(monkeypatch, command, args):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import shared_addon as A

    monkeypatch.setattr(A, 'OWNER_ID', O)
    monkeypatch.setattr(A, 'is_allowed', lambda *args: True)
    _shared()
    reply, send = AsyncMock(), AsyncMock()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=O), effective_message=SimpleNamespace(reply_text=reply))
    context = SimpleNamespace(args=args, application=SimpleNamespace(bot_data={}), bot=SimpleNamespace(send_message=send))
    asyncio.run(getattr(A, command)(update, context))
    reply.assert_not_awaited()
    assert send.await_count == 1 and send.await_args.args[0] == A.OWNER_CHAT
    assert send.await_args.kwargs['message_thread_id'] == 14708


def test_notification_owner_topic_and_member_private_destination(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import shared_addon as A

    monkeypatch.setattr(A, 'OWNER_ID', O)
    monkeypatch.setattr(A, '_is_quiet', lambda uid: False)
    notifications = [{'kind': 'invite', 'to': O, 'from_name': 'Мама', 'title': 'Дела', 'list_id': 1},
                     {'kind': 'digest', 'to': M, 'text': 'Никита: +хлеб', 'list_id': 2}]
    batches = iter([[n] for n in notifications] + [[]])
    monkeypatch.setattr(A.C, 'claim_notifications', lambda: next(batches))
    monkeypatch.setattr(A.C, 'delivery_current', lambda note: True)
    monkeypatch.setattr(A.C, 'finish_notification', lambda note, **kwargs: True)
    send = AsyncMock()
    asyncio.run(A._tick(SimpleNamespace(bot=SimpleNamespace(send_message=send))))
    owner, member = send.await_args_list
    assert owner.args[0] == A.OWNER_CHAT and owner.kwargs['message_thread_id'] == 14708
    assert member.args[0] != A.OWNER_CHAT and 'message_thread_id' not in member.kwargs


@pytest.mark.parametrize('uid,chat,thread,moved', [(O, O, None, True), (O, -1003710661511, 837, True), (O, -1003710661511, 14708, False), (M, M, None, False)])
def test_old_shared_buttons_move_owner_information_and_keep_member_chat(monkeypatch, uid, chat, thread, moved):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import shared_addon as A

    monkeypatch.setattr(A, 'OWNER_ID', O)
    send, edit, clear = AsyncMock(), AsyncMock(), AsyncMock()
    query = SimpleNamespace(from_user=SimpleNamespace(id=uid), message=SimpleNamespace(chat=SimpleNamespace(id=chat), message_thread_id=thread), edit_message_text=edit, edit_message_reply_markup=clear)
    asyncio.run(A._edit(query, 'Список', None, SimpleNamespace(bot=SimpleNamespace(send_message=send))))
    if moved:
        edit.assert_not_awaited()
        assert send.await_args.kwargs['message_thread_id'] == 14708
        clear.assert_awaited_once_with(reply_markup=None)
    else:
        send.assert_not_awaited()
        edit.assert_awaited_once()
