"""Scheduled list sends: use synthetic DB and mocked Telegram only."""
import pytest
import shared_core as C
import shared_addon as A
from test_shared_reminders import env,O,M,X,tick

def create(lid, recipients=None, **kw):
    return C.create_list_schedule(lid,O,recipients or [M],kw.get('due_at',1100),
                                  kw.get('repeat_kind','once'),kw.get('only_open',True),kw.get('request_id','1'*32))

def test_current_list_private_and_idempotent(env):
    lid,item,clock,send,context=env
    saved=create(lid)
    assert create(lid)==dict(saved,changed=False)
    clock[0]=1099; tick(context); send.assert_not_awaited()
    C.set_done(item,O,True); C.add_items(lid,O,['<Молоко>'])
    C.collect_notifications(now=1105)
    clock[0]=1100; tick(context)
    send.assert_awaited_once()
    assert send.await_args.args[0]==M and '&lt;Молоко&gt;' in send.await_args.args[1]
    assert 'Хлеб' not in send.await_args.args[1]
    assert 'message_thread_id' not in send.await_args.kwargs
    tick(context); assert send.await_count==1

def test_both_recipients_and_repeat(env):
    lid,item,clock,send,context=env
    create(lid,[O,M],repeat_kind='daily')
    clock[0]=1100; tick(context)
    assert {x.args[0] for x in send.await_args_list}=={A.OWNER_CHAT,M}
    assert all(x.kwargs.get('message_thread_id') == (14708 if x.args[0] == A.OWNER_CHAT else None)
               for x in send.await_args_list)
    assert all(x['due_at']==87500 for x in C.list_schedules(lid,O)['schedules'])
    clock[0]=87500; tick(context)
    assert send.await_count==4

def test_membership_mute_and_cancel_after_claim(env):
    lid,item,clock,send,context=env
    with pytest.raises(C.AccessDenied): create(lid,[X])
    C.set_muted(lid,M,True)
    with pytest.raises(C.AccessDenied): create(lid)
    C.set_muted(lid,M,False)
    saved=create(lid); clock[0]=1100
    note=C.claim_notifications()[0]
    C.cancel_list_schedule(lid,M,saved['ids'][0])
    assert not C.delivery_current(note)
    tick(context); send.assert_not_awaited()

def test_removal_rejoin_cancels(env):
    lid,item,clock,send,context=env
    create(lid); C.remove_member(lid,O,M); C.invite(lid,O,M); C.respond_invite(lid,M,True)
    C.collect_notifications(now=1105)
    clock[0]=1100; tick(context); send.assert_not_awaited()

def test_snapshot_refreshed_after_claim(env):
    lid,item,clock,send,context=env
    create(lid); clock[0]=1100
    note=C.claim_notifications()[0]
    C.edit_item(item,O,'Новый хлеб')
    assert C.delivery_current(note)
    assert 'Новый хлеб' in note['text']

def test_cancel_and_read_private(env):
    lid,item,clock,send,context=env
    saved=create(lid)
    assert C.list_schedules(lid,M)['schedules'][0]['id']==saved['ids'][0]
    with pytest.raises(C.AccessDenied): C.list_schedules(lid,X)
    with pytest.raises(C.AccessDenied): C.cancel_list_schedule(lid,X,saved['ids'][0])
    with pytest.raises(C.Conflict): create(lid,[O,M])
    assert C.cancel_list_schedule(lid,O,saved['ids'][0])
