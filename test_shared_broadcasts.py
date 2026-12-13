"""Manual shared-list reminders reuse the durable private-message outbox."""
import concurrent.futures
import importlib.util

import pytest
from telegram.error import NetworkError
import shared_core as C
import shared_addon as A
from test_shared_reminders import env, O, M, X, create, tick


def send_all(lid, uid=M, key=1):
    return C.remind_all(lid, uid, f'{key:032x}')


@pytest.mark.parametrize('uid', [O, M])
def test_all_active_members_including_author_receive_private_nudge_once(env, uid):
    lid, item, clock, send, context = env
    rev = C.list_rev(lid, O)
    result = send_all(lid, uid)
    assert result == {'recipients': 2, 'changed': True}
    assert C.list_rev(lid, O) == rev
    assert C.personal_reminders(lid, O) == C.personal_reminders(lid, M) == []
    tick(context)
    assert {call.args[0] for call in send.await_args_list} == {A.OWNER_CHAT, M}
    assert send.await_count == 2
    assert all('Покупки' in call.args[1] and 'напоминает' in call.args[1] for call in send.await_args_list)
    assert all(call.kwargs.get('message_thread_id') == (14708 if call.args[0] == A.OWNER_CHAT else None)
               for call in send.await_args_list)
    assert send_all(lid, uid) == {'recipients': 2, 'changed': False}
    tick(context); assert send.await_count == 2


def test_invited_strangers_cannot_send_and_never_receive(env):
    lid, item, clock, send, context = env
    with pytest.raises(C.AccessDenied): send_all(lid, X)
    C.invite(lid, O, X); C.collect_notifications(now=1005)
    with pytest.raises(C.AccessDenied): send_all(lid, X)
    send_all(lid); tick(context)
    assert {call.args[0] for call in send.await_args_list} == {A.OWNER_CHAT, M}


def test_mute_is_respected_but_personal_reminder_is_independent(env, monkeypatch):
    lid, item, clock, send, context = env
    C.set_muted(lid, O, True)
    monkeypatch.setattr(A, '_is_quiet', lambda _: True)
    assert send_all(lid)['recipients'] == 1
    tick(context); assert send.await_args.args[0] == M
    assert send.await_args.kwargs['disable_notification'] is True
    create(lid, O); clock[0] = 1100; tick(context)
    assert send.await_args.args[0] == A.OWNER_CHAT
    assert send.await_args.kwargs['message_thread_id'] == 14708


def test_all_muted_does_not_write_or_consume_cooldown(env):
    lid = env[0]
    C.set_muted(lid, O, True); C.set_muted(lid, M, True)
    with pytest.raises(ValueError, match='выключены'): send_all(lid)
    C.set_muted(lid, M, False)
    assert send_all(lid) == {'recipients': 1, 'changed': True}


def test_list_wide_cooldown_and_nonce_scope(env):
    lid, item, clock, send, context = env
    send_all(lid)
    with pytest.raises(ValueError, match='минуту'): send_all(lid, O, 2)
    clock[0] += 59.99
    with pytest.raises(ValueError): send_all(lid, key=2)
    clock[0] += .01
    assert send_all(lid, O, 2)['changed']
    other = C.create_list(M, 'Другой')
    with pytest.raises(C.Conflict): send_all(other)
    assert send_all(other, key=3)['changed']


@pytest.mark.parametrize('nonce', [None, True, '', 'bad', 'A'*32, 'a'*33])
def test_bad_nonce_is_rejected(env, nonce):
    with pytest.raises(ValueError): C.remind_all(env[0], M, nonce)


@pytest.mark.parametrize('action', ['mute', 'kick', 'archive', 'disable'])
def test_recipient_access_is_rechecked_after_queueing(env, monkeypatch, action):
    lid, item, clock, send, context = env
    send_all(lid)
    if action == 'mute': C.set_muted(lid, M, True)
    elif action == 'kick': C.remove_member(lid, O, M)
    elif action == 'archive': C.archive_list(lid, O)
    else: monkeypatch.setattr(A, 'is_allowed', lambda uid, _: uid == O)
    tick(context)
    assert {call.args[0] for call in send.await_args_list} == (set() if action == 'archive' else {A.OWNER_CHAT})


def test_retry_survives_restart_without_resending_successful_recipient(env):
    lid, item, clock, send, context = env
    send_all(lid)
    send.side_effect = [None, NetworkError('temporary')]
    tick(context)
    failed_uid = O if send.await_args.args[0] == A.OWNER_CHAT else send.await_args.args[0]
    spec = importlib.util.spec_from_file_location('broadcast_restart', C.__file__)
    core = importlib.util.module_from_spec(spec); spec.loader.exec_module(core)
    core.DB_PATH, core.USERS_PATH, core._now = C.DB_PATH, C.USERS_PATH, C._now
    core.init_db(); assert core.claim_notifications() == []
    clock[0] += 10
    notes = core.claim_notifications()
    assert len(notes) == 1 and notes[0]['to'] == failed_uid
    assert core.finish_notification(notes[0]); assert core.claim_notifications() == []
    assert core.remind_all(lid, M, f'{1:032x}')['changed'] is False


def test_batch_queue_and_receipt_roll_back_together(env):
    lid = env[0]
    with C._connect() as db:
        db.execute("CREATE TRIGGER reject_broadcast BEFORE INSERT ON shared_deliveries "
                   "WHEN NEW.kind='broadcast' AND NEW.to_uid=202 BEGIN SELECT RAISE(ABORT,'injected'); END")
    with pytest.raises(Exception, match='injected'): send_all(lid)
    with C._connect() as db:
        assert db.execute('SELECT count(*) FROM shared_broadcasts').fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM shared_deliveries WHERE kind='broadcast'").fetchone()[0] == 0
        db.execute('DROP TRIGGER reject_broadcast')
    assert send_all(lid)['changed']


def test_concurrent_different_authors_cannot_duplicate_a_broadcast(env):
    lid = env[0]
    def attempt(i):
        try: return send_all(lid, O if i % 2 else M, key=i)
        except ValueError: return None
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(8)))
    assert sum(r is not None for r in results) == 1
    with C._connect() as db:
        assert db.execute('SELECT count(*) FROM shared_broadcasts').fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM shared_deliveries WHERE kind='broadcast'").fetchone()[0] == 2


def test_content_is_escaped_and_schema_is_additive(env):
    lid, item, clock, send, context = env
    C.rename_list(lid, O, '<b>Покупки</b>'); C.collect_notifications(now=1005)
    with C._connect() as db: db.execute('DROP TABLE shared_broadcasts')
    C.init_db(); C.init_db()
    send_all(lid); tick(context)
    assert all('&lt;b&gt;Покупки&lt;/b&gt;' in call.args[1] for call in send.await_args_list)
    assert C.list_detail(lid, M)['items'][0]['id'] == item
