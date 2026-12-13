"""Personal reminders: privacy, durable delivery, cancellation and real bot sends."""
import asyncio
import concurrent.futures
import importlib.util
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden, NetworkError, RetryAfter
import shared_core as C
import shared_addon as A

O, M, X = 507121583, 202, 303


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(C, 'DB_PATH', tmp_path / 'shared.db')
    monkeypatch.setattr(C, 'USERS_PATH', tmp_path / 'users.json')
    C.USERS_PATH.write_text(json.dumps({str(u): {'name': str(u)} for u in (O, M, X)}))
    clock = [1000.]
    monkeypatch.setattr(C, '_now', lambda: clock[0])
    monkeypatch.setattr(A, 'is_allowed', lambda uid, _: uid in (O, M))
    monkeypatch.setattr(A, '_is_quiet', lambda _: False)
    C.init_db()
    lid = C.create_list(O, 'Покупки')
    C.invite(lid, O, M); C.respond_invite(lid, M, True)
    item = C.add_items(lid, O, ['Хлеб'])[0]
    C.collect_notifications(now=1005)
    send = AsyncMock()
    context = SimpleNamespace(bot=SimpleNamespace(send_message=send),
                              application=SimpleNamespace(bot_data={}))
    return lid, item, clock, send, context


def create(lid, uid=M, key=1, **kw):
    return C.create_personal_reminder(lid, uid, kw.pop('due_at', 1100),
                                     request_id=f'{key:032x}', **kw)


def status(identifier):
    with C._connect() as db:
        return db.execute('SELECT status FROM shared_reminders WHERE id=?', (identifier,)).fetchone()[0]


def tick(context):
    asyncio.run(A._tick(context))


@pytest.mark.parametrize('uid', [O, M])
def test_only_creator_gets_notification_in_own_destination(env, uid):
    lid, item, clock, send, context = env
    rev = C.list_rev(lid, O)
    result = create(lid, uid, text='<мой текст>')
    assert C.list_rev(lid, O) == rev
    assert C.collect_notifications(now=1099) == []
    assert C.personal_reminders(lid, O if uid == M else M) == []
    clock[0] = 1099; tick(context); send.assert_not_awaited()
    clock[0] = 1100; tick(context)
    send.assert_awaited_once()
    assert send.await_args.args[0] == (A.OWNER_CHAT if uid == O else uid)
    assert '&lt;мой текст&gt;' in send.await_args.args[1]
    assert send.await_args.kwargs.get('message_thread_id') == (14708 if uid == O else None)
    assert status(result['id']) == 'sent'
    assert C.personal_reminders(lid, uid) == []
    tick(context); assert send.await_count == 1


def test_private_rows_and_cancel_are_scoped_even_for_list_owner(env):
    lid, item, clock, send, context = env
    r = create(lid)
    other = create(lid, O)
    assert [x['id'] for x in C.personal_reminders(lid, M)] == [r['id']]
    assert [x['id'] for x in C.personal_reminders(lid, O)] == [other['id']]
    with pytest.raises(C.NotFound): C.cancel_personal_reminder(lid, O, r['id'])
    for action in (lambda: create(lid, X), lambda: C.personal_reminders(lid, X),
                   lambda: C.cancel_personal_reminder(lid, X, r['id'])):
        with pytest.raises(C.AccessDenied): action()
    assert C.cancel_personal_reminder(lid, M, r['id'])
    assert not C.cancel_personal_reminder(lid, M, r['id'])
    clock[0] = 1100; tick(context)
    assert [c.args[0] for c in send.await_args_list] == [A.OWNER_CHAT]
    assert send.await_args.kwargs['message_thread_id'] == 14708


@pytest.mark.parametrize('due', [None, True, '1100', float('nan'), float('inf'), 1000, 999, 1000+367*86400, 10**1000])
def test_bad_dates_do_not_write(env, due):
    with pytest.raises(ValueError): create(env[0], due_at=due)
    assert C.personal_reminders(env[0], M) == []


@pytest.mark.parametrize('value', [True, 0, -1, '1', 999, 2**63])
def test_bad_item_is_rejected(env, value):
    with pytest.raises(ValueError): create(env[0], item_id=value)


def test_item_must_be_in_list_and_not_done(env):
    lid, item, clock, send, context = env
    other = C.create_list(M, 'Другой')
    foreign = C.add_items(other, M, ['x'])[0]
    with pytest.raises(ValueError): create(lid, item_id=foreign)
    C.set_done(item, O, True)
    with pytest.raises(ValueError): create(lid, item_id=item)


@pytest.mark.parametrize('kw', [{'text': None}, {'text': 'x'*301}, {'request_id': 'short'}])
def test_invalid_text_or_nonce(env, kw):
    args = dict(due_at=1100, request_id='a'*32, text=''); args.update(kw)
    with pytest.raises(ValueError): C.create_personal_reminder(env[0], M, **args)


def test_repeat_save_is_idempotent_after_due_sent_or_cancelled(env):
    lid, item, clock, send, context = env
    r = create(lid, text=' Напомнить  мне ')
    assert create(lid, text='Напомнить мне') == dict(r, changed=False)
    with pytest.raises(C.Conflict): create(lid, text='другой текст')
    clock[0] = 1100; tick(context)
    assert create(lid, text='Напомнить мне')['status'] == 'sent'
    r2 = create(lid, key=2, due_at=1200)
    C.cancel_personal_reminder(lid, M, r2['id'])
    assert create(lid, key=2, due_at=1200)['status'] == 'cancelled'
    assert send.await_count == 1


def test_limit_is_per_user_across_lists(env):
    lid = env[0]
    for i in range(C.MAX_PERSONAL_REMINDERS): create(lid, key=i)
    with pytest.raises(ValueError, match='50'): create(lid, key=100)
    assert create(lid, O, key=100)['changed']
    C.cancel_personal_reminder(lid, M, C.personal_reminders(lid, M)[0]['id'])
    assert create(lid, key=100)['changed']


@pytest.mark.parametrize('action', ['done', 'delete', 'archive', 'leave', 'kick'])
@pytest.mark.parametrize('claimed', [False, True])
def test_access_or_target_removed_before_delivery_cancels(env, action, claimed):
    lid, item, clock, send, context = env
    r = create(lid, item_id=item)
    clock[0] = 1100 if claimed else 1050
    note = C.claim_notifications()[0] if claimed else None
    # Independent writers (including Android) can update SQLite directly.
    if action in ('done', 'delete'):
        with C._connect() as db:
            db.execute('UPDATE shared_items SET done=1 WHERE id=?' if action == 'done'
                       else 'DELETE FROM shared_items WHERE id=?', (item,))
    elif action == 'archive': C.archive_list(lid, O)
    elif action == 'leave': C.leave(lid, M)
    else: C.remove_member(lid, O, M)
    if action in ('leave', 'kick'):
        C.invite(lid, O, M); C.respond_invite(lid, M, True)
    if note: assert not C.delivery_current(note)
    clock[0] = 1110
    C.collect_notifications(now=1110)  # drain unrelated membership changes
    tick(context)
    assert status(r['id']) == 'cancelled'
    assert not any('🔔' in call.args[1] for call in send.await_args_list)


def test_cancel_after_claim_prevents_send(env):
    lid, item, clock, send, context = env
    r = create(lid); clock[0] = 1100
    note = C.claim_notifications()[0]
    C.cancel_personal_reminder(lid, M, r['id'])
    assert not C.delivery_current(note)
    tick(context); send.assert_not_awaited()


def test_mute_does_not_disable_requested_reminder_and_quiet_hours_silence_it(env, monkeypatch):
    lid, item, clock, send, context = env
    C.set_muted(lid, M, True)
    monkeypatch.setattr(A, '_is_quiet', lambda _: True)
    create(lid, item_id=item); clock[0] = 1100; tick(context)
    send.assert_awaited_once()
    assert 'Хлеб' in send.await_args.args[1]
    assert send.await_args.kwargs['disable_notification'] is True


@pytest.mark.parametrize('failure', [NetworkError('temporary'), RetryAfter(30)])
def test_failed_send_survives_restart_and_retries_only_creator(env, failure):
    lid, item, clock, send, context = env
    r = create(lid); clock[0] = 1100
    send.side_effect = failure; tick(context)
    assert status(r['id']) == 'queued'
    spec = importlib.util.spec_from_file_location('reminder_restart_core', C.__file__)
    core = importlib.util.module_from_spec(spec); spec.loader.exec_module(core)
    core.DB_PATH, core.USERS_PATH, core._now = C.DB_PATH, C.USERS_PATH, C._now
    core.init_db()
    assert core.claim_notifications() == []
    clock[0] = 1140
    note = core.claim_notifications()[0]
    assert note['to'] == M and note['kind'] == 'reminder'
    assert core.delivery_current(note)
    assert core.finish_notification(note)
    assert status(r['id']) == 'sent' and core.claim_notifications() == []


@pytest.mark.parametrize('blocked', ['forbidden', 'disabled'])
def test_blocked_recipient_has_no_fallback(env, monkeypatch, blocked):
    lid, item, clock, send, context = env
    r = create(lid); clock[0] = 1100
    if blocked == 'forbidden': send.side_effect = Forbidden('blocked')
    else: monkeypatch.setattr(A, 'is_allowed', lambda *_: False)
    tick(context)
    assert status(r['id']) == 'cancelled'
    assert all(c.args[0] == M for c in send.await_args_list)


def test_queue_transition_and_message_are_atomic_and_schema_preserves_data(env):
    lid, item, clock, send, context = env
    r = create(lid); clock[0] = 1100
    with C._connect() as db:
        db.execute("CREATE TRIGGER reject_reminder BEFORE INSERT ON shared_deliveries "
                   "WHEN NEW.kind='reminder' BEGIN SELECT RAISE(ABORT,'injected'); END")
    with pytest.raises(Exception, match='injected'): C.claim_notifications()
    assert status(r['id']) == 'scheduled'
    with C._connect() as db: db.execute('DROP TRIGGER reject_reminder')
    C.init_db(); C.init_db()
    assert C.list_detail(lid, O)['items'][0]['id'] == item
    tick(context); assert status(r['id']) == 'sent'


def test_concurrent_save_and_claim_make_one_private_message(env):
    lid, item, clock, send, context = env
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        saved = list(pool.map(lambda _: create(lid), range(8)))
    assert len({r['id'] for r in saved}) == 1
    assert sum(r['changed'] for r in saved) == 1
    clock[0] = 1100
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        notes = [n for batch in pool.map(lambda _: C.claim_notifications(), range(8)) for n in batch]
    assert len(notes) == 1 and notes[0]['to'] == M
    assert C.finish_notification(notes[0])
    assert C.claim_notifications() == []


def test_upgrade_without_reminder_table_preserves_existing_shared_lists(env):
    lid, item, clock, send, context = env
    with C._connect() as db: db.execute('DROP TABLE shared_reminders')
    C.init_db(); C.init_db()
    assert C.list_detail(lid, M)['items'][0]['id'] == item
    assert create(lid)['changed']


def test_rescheduled_queued_delivery_is_revoked_and_sends_new_text(env):
    lid, item, clock, send, context = env
    rid = create(lid, text='Старое')['id']
    clock[0] = 1101
    old = C.claim_notifications(now=clock[0])[0]
    assert C.delivery_current(old, now=clock[0])
    expected = {'due_at':1100,'text':'Старое','item_id':None}
    result = C.update_personal_reminder(lid, M, rid, 1200, 'Новое', item, expected)
    assert result['changed'] and not C.delivery_current(old, now=clock[0])
    assert not C.finish_notification(old, now=clock[0])
    clock[0] = 1201
    tick(context)
    assert send.await_count == 1
    assert 'Новое' in send.call_args.args[1]
    assert 'Старое' not in send.call_args.args[1]


def test_overview_buttons_distinguish_same_title_by_member(env):
    lid, item, clock, send, context = env
    text, markup = A.render_overview(C.lists_for(O))
    button = next(b for row in markup.inline_keyboard for b in row if b.callback_data == f'sh:open:{lid}')
    assert str(M) in button.text and 'Покупки' in button.text
