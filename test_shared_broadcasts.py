"""Manual shared-list reminders reuse the durable outbox."""
import concurrent.futures
import importlib.util

import pytest
from telegram.error import NetworkError
import shared_core as C
import shared_addon as A
from shared_test_routes import recipient
from test_shared_reminders import env, O, M, X, create, tick


def send_all(lid, uid=M, key=1):
    return C.remind_all(lid, uid, f'{key:032x}')


@pytest.mark.parametrize('uid', [O, M])
def test_all_active_members_including_author_receive_nudge_once_on_their_route(env, uid):
    lid, item, clock, send, context = env
    rev = C.list_rev(lid, O)
    result = send_all(lid, uid)
    assert result == {'recipients': 2, 'changed': True}
    assert C.list_rev(lid, O) == rev
    assert C.personal_reminders(lid, O) == C.personal_reminders(lid, M) == []
    tick(context)
    assert {recipient(call) for call in send.await_args_list} == {O, M}
    assert send.await_count == 2
    assert all('Покупки' in call.args[1] and 'напоминает' in call.args[1] for call in send.await_args_list)
    assert send_all(lid, uid) == {'recipients': 2, 'changed': False}
    tick(context); assert send.await_count == 2


def test_invited_strangers_cannot_send_and_never_receive(env):
    lid, item, clock, send, context = env
    with pytest.raises(C.AccessDenied): send_all(lid, X)
    C.invite(lid, O, X); C.collect_notifications(now=1005)
    with pytest.raises(C.AccessDenied): send_all(lid, X)
    send_all(lid); tick(context)
    assert {recipient(call) for call in send.await_args_list} == {O, M}


def test_mute_is_respected_but_personal_reminder_is_independent(env, monkeypatch):
    lid, item, clock, send, context = env
    C.set_muted(lid, O, True)
    monkeypatch.setattr(A, '_is_quiet', lambda _: True)
    assert send_all(lid)['recipients'] == 1
    tick(context); assert send.await_args.args[0] == M
    assert send.await_args.kwargs['disable_notification'] is True
    create(lid, O); clock[0] = 1100; tick(context)
    assert recipient(send.await_args) == O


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
    assert {recipient(call) for call in send.await_args_list} == (set() if action == 'archive' else {O})


def test_retry_survives_restart_without_resending_successful_recipient(env):
    lid, item, clock, send, context = env
    send_all(lid)
    send.side_effect = [None, NetworkError('temporary')]
    tick(context)
    failed_uid = recipient(send.await_args)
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


def test_store_visit_manual_notification_revision_and_new_item_baseline(env):
    lid, item, clock, send, context = env
    before = C.list_rev(lid, O)
    r = C.store_visit_start(lid, M, 'a'*32)
    assert r == {'active':True,'changed':True,'recipients':1}
    assert C.list_rev(lid, O) == before + 1
    mine = C.list_detail(lid,M)['store_visits'][0]
    other = C.list_detail(lid,O)['store_visits'][0]
    assert mine['start_item_id']==item and mine['session_id']=='a'*32 and mine['me']
    assert other['uid']==M and not other['me'] and 'session_id' not in other and 'start_item_id' not in other
    new = C.add_items(lid,O,['Молоко'])[0]
    assert new>mine['start_item_id']
    # Drain normal item changes too, but only one manual store notification.
    tick(context);store=[call for call in send.await_args_list if 'в магазине' in call.args[1]]
    assert len(store)==1 and recipient(store[0])==O
    assert C.store_visit_start(lid,M,'a'*32)['changed'] is False
    assert C.store_visit_start(lid,M,'b'*32)['changed'] is False
    tick(context);assert len([c for c in send.await_args_list if 'в магазине' in c.args[1]])==1


def test_store_visit_retry_concurrency_and_stale_finish(env):
    lid, item, clock, send, context = env
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda i:C.store_visit_start(lid,M,f'{i:032x}'),range(1,9)))
    assert sum(r['changed'] for r in results)==1
    own=C.list_detail(lid,M)['store_visits'][0]['session_id']
    C.store_visit_finish(lid,M,own)
    for i in range(1,9):
        result=C.store_visit_start(lid,M,f'{i:032x}')
        assert not result['active'] and not result['changed']
    clock[0]+=61
    assert C.store_visit_start(lid,M,'f'*32)['changed']
    with pytest.raises(C.Conflict):C.store_visit_finish(lid,M,own)
    assert C.list_detail(lid,M)['store_visits'][0]['session_id']=='f'*32


@pytest.mark.parametrize('action',['mute','finish','expire','leave','kick','archive','prefs'])
def test_store_visit_delivery_rechecks_members_status_and_manual_preferences(env,monkeypatch,action):
    lid,item,clock,send,context=env
    actor,receiver=(M,O)
    C.store_visit_start(lid,actor,'c'*32)
    if action=='mute':C.set_muted(lid,receiver,True)
    elif action=='finish':C.store_visit_finish(lid,actor,'c'*32)
    elif action=='expire':clock[0]+=C.STORE_VISIT_SEC+1
    elif action=='leave':C.leave(lid,M)
    elif action=='kick':C.remove_member(lid,O,M)
    elif action=='archive':C.archive_list(lid,O)
    else:
        import notification_preferences as prefs
        monkeypatch.setattr(prefs,'user_preferences',lambda _:dict(prefs.DEFAULTS,shared_manual_nudges_enabled=False))
    tick(context)
    assert not any('в магазине' in call.args[1] for call in send.await_args_list)


def test_store_visit_access_multiple_actors_and_expiration(env):
    lid,item,clock,send,context=env
    C.invite(lid,O,X)
    with pytest.raises(C.AccessDenied):C.store_visit_start(lid,X,'a'*32)
    todo=C.create_list(O,'Задачи','todo')
    with pytest.raises(ValueError):C.store_visit_start(todo,O,'b'*32)
    C.store_visit_start(lid,M,'d'*32);C.store_visit_start(lid,O,'e'*32)
    assert len(C.list_detail(lid,M)['store_visits'])==2
    with pytest.raises(C.Conflict):C.store_visit_finish(lid,M,'e'*32)
    with pytest.raises(C.Conflict):C.store_visit_start(lid,O,'d'*32)
    C.store_visit_finish(lid,M,'d'*32)
    assert len(C.list_detail(lid,O)['store_visits'])==1
    rev=C.list_rev(lid,O)
    clock[0]+=C.STORE_VISIT_SEC+1
    assert C.list_rev(lid,O)==rev+1
    assert C.list_detail(lid,O)['store_visits']==[]
    assert C.list_rev(lid,O)==rev+1


def test_store_visit_mute_no_notification_and_start_rolls_back(env):
    lid,item,clock,send,context=env
    C.set_muted(lid,O,True)
    assert C.store_visit_start(lid,M,'1'*32)['recipients']==0
    assert C.list_detail(lid,M)['store_visits'][0]['me']
    C.store_visit_finish(lid,M,'1'*32); C.set_muted(lid,O,False)
    clock[0]+=61
    with C._connect() as db:
        db.execute("CREATE TRIGGER reject_visit BEFORE INSERT ON shared_deliveries "
                   "WHEN NEW.kind='store_visit' BEGIN SELECT RAISE(ABORT,'injected'); END")
    with pytest.raises(Exception,match='injected'):C.store_visit_start(lid,M,'2'*32)
    assert C.list_detail(lid,M)['store_visits']==[]
    with C._connect() as db:db.execute('DROP TRIGGER reject_visit')
    assert C.store_visit_start(lid,M,'2'*32)['recipients']==1


def test_store_visit_lease_is_revalidated_after_finish_and_schema_additive(env):
    lid,item,clock,send,context=env
    # Simulate upgrading a database created before the store-mode table.
    with C._connect() as db: db.execute('DROP TABLE shared_store_visits')
    C.init_db();C.init_db()
    assert C.list_detail(lid,O)['items'][0]['id']==item
    C.store_visit_start(lid,M,'3'*32)
    note,=C.claim_notifications()
    assert note['kind']=='store_visit' and C.delivery_current(note)
    C.store_visit_finish(lid,M,'3'*32)
    assert not C.delivery_current(note)
    assert not C.finish_notification(note)
    assert C.list_detail(lid,O)['store_visits']==[]
