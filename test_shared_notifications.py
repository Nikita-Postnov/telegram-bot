"""Shared-list notifications: owner topic, private recipients, durable delivery and real writers."""
import ast
import asyncio
import concurrent.futures
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden, NetworkError, RetryAfter

import shared_addon as A
import shared_core as C

OWNER, EDITOR, THIRD, INVITED = 507121583, 202, 303, 404


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(C, 'DB_PATH', tmp_path / 'shared.db')
    monkeypatch.setattr(C, 'USERS_PATH', tmp_path / 'users.json')
    C.USERS_PATH.write_text(json.dumps({str(OWNER): {'name': 'Никита'},
                                      str(EDITOR): {'name': 'Мама'},
                                      str(THIRD): {'name': 'Брат'},
                                      str(INVITED): {'name': 'Приглашённый'}}))
    clock = [1000.0]
    monkeypatch.setattr(C, '_now', lambda: clock[0])
    monkeypatch.setattr(A, '_is_quiet', lambda _: False)
    monkeypatch.setattr(A, 'is_allowed', lambda uid, _: uid in (OWNER, EDITOR, THIRD, INVITED))
    C.init_db()
    lid = C.create_list(OWNER, 'Продукты')
    for uid in (EDITOR, THIRD):
        C.invite(lid, OWNER, uid)
        C.respond_invite(lid, uid, True)
    C.collect_notifications(now=1005)
    clock[0] = 1010
    send = AsyncMock()
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send),
                              application=SimpleNamespace(bot_data={}))
    return lid, clock, send, context


def tick(context):
    asyncio.run(A._tick(context))


def receipts():
    with C._connect() as db:
        return [dict(row) for row in db.execute('SELECT * FROM shared_deliveries ORDER BY id')]


@pytest.mark.parametrize('actor', [OWNER, EDITOR, THIRD])
@pytest.mark.parametrize('action', ['add', 'done', 'undone', 'edit', 'del', 'clear'])
def test_each_change_goes_to_every_other_active_member_in_correct_destination(setup, actor, action):
    lid, clock, send, context = setup
    item = C.add_items(lid, OWNER, ['молоко'])[0]
    if action in ('undone', 'clear'):
        C.set_done(item, OWNER, True)
    C.collect_notifications(now=1015)
    clock[0] = 1020
    if action == 'add': C.add_items(lid, actor, ['хлеб, чай'])
    elif action == 'done': C.set_done(item, actor, True)
    elif action == 'undone': C.set_done(item, actor, False)
    elif action == 'edit': C.edit_item(item, actor, 'кефир')
    elif action == 'del': C.delete_item(item, actor)
    else: C.clear_done(lid, actor)
    tick(context)
    send.assert_not_awaited()
    clock[0] = 1025
    tick(context)
    assert {call.args[0] for call in send.await_args_list} == {A.OWNER_CHAT if uid == OWNER else uid for uid in {OWNER, EDITOR, THIRD} - {actor}}
    assert send.await_count == 2
    assert all(call.kwargs.get('message_thread_id') == (14708 if call.args[0] == A.OWNER_CHAT else None)
               for call in send.await_args_list)
    assert all('Продукты' in call.args[1] for call in send.await_args_list)
    assert all(row['status'] == 'sent' for row in receipts())
    tick(context)
    assert send.await_count == 2


def test_rename_and_edit_show_old_and_new_text_and_noops_do_not_notify(setup):
    lid, clock, send, context = setup
    item = C.add_items(lid, OWNER, ['молоко'])[0]
    C.collect_notifications(now=1015)
    rev = C.list_rev(lid, OWNER)
    assert C.edit_item(item, OWNER, 'молоко', 1) == 1
    C.rename_list(lid, OWNER, 'Продукты')
    assert C.list_rev(lid, OWNER) == rev
    assert C.collect_notifications(now=1015) == []
    C.edit_item(item, EDITOR, 'кефир', 1)
    C.rename_list(lid, OWNER, 'Покупки')
    clock[0] = 1015
    tick(context)
    owner = [call.args[1] for call in send.await_args_list if call.args[0] == A.OWNER_CHAT]
    assert owner == ['👥 «Покупки» — Мама: ✎молоко → кефир']
    rename = [call for call in send.await_args_list if 'название:' in call.args[1]]
    assert {call.args[0] for call in rename} == {EDITOR, THIRD}
    assert all('Продукты → Покупки' in call.args[1] for call in rename)


def test_bot_sadd_command_uses_member_as_author(setup):
    lid, clock, send, context = setup
    reply = AsyncMock()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=EDITOR),
                             effective_message=SimpleNamespace(reply_text=reply))
    context.args = ['Продукты:', 'чай,', 'хлеб']
    asyncio.run(A.cmd_sadd(update, context))
    reply.assert_awaited_once()
    clock[0] = 1015
    tick(context)
    assert {call.args[0] for call in send.await_args_list} == {A.OWNER_CHAT, THIRD}
    assert all('Мама: +чай, +хлеб' in call.args[1] for call in send.await_args_list)


def test_failed_recipient_is_retried_without_resending_to_successful_recipient(setup):
    lid, clock, send, context = setup
    C.add_items(lid, EDITOR, ['чай'])
    clock[0] = 1015
    first = [True]
    async def deliver(chat, *args, **kwargs):
        if chat == A.OWNER_CHAT and first[0]:
            first[0] = False
            raise NetworkError('temporary')
    send.side_effect = deliver
    tick(context)
    assert {call.args[0] for call in send.await_args_list} == {A.OWNER_CHAT, THIRD}
    assert {row['to_uid']: row['status'] for row in receipts()} == {OWNER: 'pending', THIRD: 'sent'}
    clock[0] = 1024.9
    tick(context)
    assert send.await_count == 2
    clock[0] = 1025
    send.side_effect = None
    tick(context)
    assert send.await_args.args[0] == A.OWNER_CHAT and send.await_count == 3
    assert send.await_args.kwargs['message_thread_id'] == 14708
    assert all(row['status'] == 'sent' for row in receipts())


def test_forbidden_private_chat_is_not_retried_and_does_not_block_others(setup):
    lid, clock, send, context = setup
    C.add_items(lid, EDITOR, ['чай'])
    clock[0] = 1015
    send.side_effect = [Forbidden('bot blocked'), None]
    tick(context)
    assert [row['status'] for row in receipts()] == ['cancelled', 'sent']
    clock[0] = 1100
    tick(context)
    assert send.await_count == 2


def test_retry_after_pauses_all_deliveries_and_survives_new_events(setup):
    lid, clock, send, context = setup
    C.add_items(lid, EDITOR, ['чай'])
    clock[0] = 1015
    send.side_effect = RetryAfter(40)
    tick(context)
    assert send.await_count == 1
    clock[0] = 1020
    C.add_items(lid, EDITOR, ['сахар'])
    clock[0] = 1025
    tick(context)
    assert send.await_count == 1
    clock[0] = 1055
    send.side_effect = None
    tick(context)
    assert send.await_count == 5
    assert all(row['status'] == 'sent' for row in receipts())


@pytest.mark.parametrize('change', ['mute', 'leave', 'kick', 'archive', 'disabled'])
def test_waiting_recipient_access_is_checked_again_before_delivery(setup, monkeypatch, change):
    lid, clock, send, context = setup
    C.add_items(lid, EDITOR, ['чай'])
    clock[0] = 1015
    notes = C.claim_notifications(limit=10)
    target = next(n for n in notes if n['to'] == THIRD)
    if change == 'mute': C.set_muted(lid, THIRD, True)
    elif change == 'leave': C.leave(lid, THIRD)
    elif change == 'kick': C.remove_member(lid, OWNER, THIRD)
    elif change == 'archive': C.archive_list(lid, OWNER)
    else: monkeypatch.setattr(A, 'is_allowed', lambda uid, _: uid != THIRD)
    batches = iter([[target], []])
    monkeypatch.setattr(C, 'claim_notifications', lambda: next(batches))
    tick(context)
    send.assert_not_awaited()
    assert next(row for row in receipts() if row['id'] == target['delivery_id'])['status'] == 'cancelled'


def test_invited_and_muted_members_are_excluded_and_quiet_hours_are_respected(setup, monkeypatch):
    lid, clock, send, context = setup
    C.invite(lid, OWNER, INVITED)
    C.collect_notifications(now=1010)
    C.set_muted(lid, THIRD, True)
    monkeypatch.setattr(A, '_is_quiet', lambda uid: uid == OWNER)
    C.add_items(lid, EDITOR, ['чай'])
    clock[0] = 1015
    tick(context)
    send.assert_awaited_once()
    assert send.await_args.args[0] == A.OWNER_CHAT
    assert send.await_args.kwargs['message_thread_id'] == 14708
    assert send.await_args.kwargs['disable_notification'] is True


def test_content_is_html_escaped_and_long_bursts_keep_every_change(setup):
    lid, clock, send, context = setup
    texts = [f'{i}: ' + '😀<&>' * 30 for i in range(25)]
    C.add_items(lid, EDITOR, texts)
    clock[0] = 1015
    tick(context)
    owner = [call.args[1] for call in send.await_args_list if call.args[0] == A.OWNER_CHAT]
    assert len(owner) > 1
    assert all(A._esc(text) in '\n'.join(owner) for text in texts)
    assert all('…и ещё' not in text for text in owner)
    for text in owner:
        decoded = text.replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&')
        assert len(decoded.encode('utf-16-le')) // 2 <= 3500


def independent_core():
    spec = importlib.util.spec_from_file_location('independent_shared_writer', C.__file__)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    core.DB_PATH, core.USERS_PATH, core._now = C.DB_PATH, C.USERS_PATH, C._now
    core.init_db()
    return core


def test_worker_restart_and_concurrent_claims_do_not_duplicate_recipients(setup):
    lid, clock, send, context = setup
    C.add_items(lid, EDITOR, ['чай'])
    clock[0] = 1015
    core = independent_core()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        batches = list(pool.map(lambda i: (C if i % 2 else core).claim_notifications(), range(8)))
    notes = [n for batch in batches for n in batch]
    assert len(notes) == 2 and {n['to'] for n in notes} == {OWNER, THIRD}
    assert core.claim_notifications() == []
    old = min(notes, key=lambda note: note['delivery_id'])
    clock[0] += C.DELIVERY_LEASE_SEC
    replacement = core.claim_notifications()[0]
    assert replacement['delivery_id'] == old['delivery_id'] and replacement['lease'] != old['lease']
    assert C.delivery_current(old) is False
    assert C.finish_notification(old) is False
    assert core.finish_notification(replacement) is True


def test_events_and_recipient_queue_roll_back_together(setup):
    lid, clock, send, context = setup
    C.add_items(lid, EDITOR, ['чай'])
    clock[0] = 1015
    with C._connect() as db:
        db.execute("CREATE TRIGGER reject_recipient BEFORE INSERT ON shared_deliveries WHEN NEW.to_uid=303 "
                   "BEGIN SELECT RAISE(ABORT, 'injected'); END")
    with pytest.raises(Exception, match='injected'):
        C.claim_notifications()
    assert receipts() == []
    with C._connect() as db:
        assert db.execute('SELECT count(*) FROM shared_events WHERE sent=0').fetchone()[0] == 1
        db.execute('DROP TRIGGER reject_recipient')
    tick(context)
    assert send.await_count == 2


def dashboard_file(name):
    candidates = [Path('/root/dashboard') / name, Path(__file__).parent.parent / 'dashboard' / name]
    path = next((p for p in candidates if p.is_file()), None)
    if not path: pytest.skip('dashboard checkout is required for shared writer integration')
    return path


def test_actual_miniapp_handlers_use_author_of_change_across_processes(setup):
    fastapi = pytest.importorskip('fastapi', reason='MiniApp integration requires dashboard test dependencies')
    FastAPI, HTTPException, Request = fastapi.FastAPI, fastapi.HTTPException, fastapi.Request
    from fastapi.testclient import TestClient
    lid, clock, send, context = setup
    writer = independent_core()
    app = FastAPI()
    ns = {'app': app, 'Request': Request, 'HTTPException': HTTPException, 'asyncio': asyncio,
          '_shared': lambda: writer, '_shared_uid': lambda req: int(req.headers['X-Test-User'])}
    names = {'_shared_call', 'api_shared_add', 'api_shared_item', 'api_shared_item_delete', 'api_shared_update'}
    tree = ast.parse(dashboard_file('dashboard.py').read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(dashboard_file('dashboard.py')), 'exec'), ns)
    with TestClient(app) as client:
        headers = {'X-Test-User': str(EDITOR)}
        result = client.post(f'/api/shared/{lid}/items', json={'text': 'чай'}, headers=headers)
        assert result.status_code == 200
        item = result.json()['ids'][0]
        assert client.patch(f'/api/shared/items/{item}', json={'text': 'сахар', 'version': 1}, headers=headers).json()['ok']
        assert client.patch(f'/api/shared/items/{item}', json={'done': True}, headers=headers).json()['ok']
        assert client.delete(f'/api/shared/items/{item}', headers=headers).json()['ok']
    clock[0] = 1015
    tick(context)
    assert {call.args[0] for call in send.await_args_list} == {A.OWNER_CHAT, THIRD}
    assert all('✎чай → сахар' in call.args[1] and '✓сахар' in call.args[1] and '✕сахар' in call.args[1]
               for call in send.await_args_list)


def test_actual_android_widget_writes_notify_others_once_even_on_retries(setup, monkeypatch):
    FastAPI = pytest.importorskip('fastapi', reason='Widget integration requires dashboard test dependencies').FastAPI
    from fastapi.testclient import TestClient
    lid, clock, send, context = setup
    writer = independent_core()
    spec = importlib.util.spec_from_file_location('notification_test_widget', dashboard_file('android_widget.py'))
    widget = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(widget)
    # Push delivery is separate; exercise the real authenticated widget routes and SQLite writes.
    monkeypatch.setitem(sys.modules, 'widget_push', SimpleNamespace(ensure_schema=lambda db: None))
    app = FastAPI()
    widget.register(app, {'_shared': lambda: writer, '_gate_uid_ok': lambda uid: True,
                          '_shared_uid': lambda req: EDITOR})
    with TestClient(app) as client:
        code = client.post(f'/api/widget/pair/{lid}').json()['code']
        token = client.post('/api/widget/redeem', json={'code': code}).json()['token']
        headers = {'Authorization': 'Bearer ' + token}
        body = {'text': 'чай, хлеб', 'request_id': 'a' * 32}
        response = client.post('/api/widget/items', json=body, headers=headers)
        assert response.status_code == 200
        item = response.json()['item_ids'][0]
        assert client.post('/api/widget/items', json=body, headers=headers).json()['changed'] is False
        mark = {'done': True, 'version': 1}
        assert client.post(f'/api/widget/items/{item}', json=mark, headers=headers).json()['changed'] is True
        assert client.post(f'/api/widget/items/{item}', json=mark, headers=headers).json()['changed'] is False
        assert client.post(f'/api/widget/items/{item}/delete', json={'version': 2}, headers=headers).json()['changed'] is True
    clock[0] = 1015
    tick(context)
    assert {call.args[0] for call in send.await_args_list} == {A.OWNER_CHAT, THIRD}
    assert all(call.args[1].count('+чай') == 1 and call.args[1].count('✓чай') == 1
               and '✕чай' in call.args[1] for call in send.await_args_list)


def test_owner_topic_invitation_and_other_private_invitation(setup, monkeypatch):
    lid, clock, send, context = setup
    import users_registry
    monkeypatch.setattr(users_registry, 'user_chat', lambda uid: uid)
    other_list = C.create_list(EDITOR, 'Другой список')
    C.invite(other_list, EDITOR, OWNER)
    C.invite(lid, OWNER, INVITED)
    tick(context)
    assert send.await_count == 2
    calls = {call.args[0]: call for call in send.await_args_list}
    assert set(calls) == {A.OWNER_CHAT, INVITED}
    assert calls[A.OWNER_CHAT].kwargs['message_thread_id'] == 14708
    assert 'message_thread_id' not in calls[INVITED].kwargs
    assert all('sh:acc:' in call.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
               for call in calls.values())


def test_other_participant_cannot_operate_owner_topic_buttons(setup, monkeypatch):
    lid, clock, send, context = setup
    read = AsyncMock()
    query = SimpleNamespace(from_user=SimpleNamespace(id=EDITOR),
                            message=SimpleNamespace(chat=SimpleNamespace(id=A.OWNER_CHAT),
                                                    message_thread_id=14708),
                            data=f'sh:open:{lid}', answer=read)
    detail = SimpleNamespace(called=False)
    def denied_detail(*args):
        detail.called = True
        raise AssertionError('must not fetch list from owner topic')
    monkeypatch.setattr(C, 'list_detail', denied_detail)
    asyncio.run(A.cb_shared(SimpleNamespace(callback_query=query), context))
    read.assert_awaited_once_with('Это личный топик владельца', show_alert=True)
    assert not detail.called
    send.assert_not_awaited()
