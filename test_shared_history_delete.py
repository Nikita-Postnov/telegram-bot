#НП: Проверяем удаление истории только в изолированной базе.
import sqlite3
import pytest
import shared_core as S


def test_delete_one_history_event(tmp_path, monkeypatch):
    monkeypatch.setattr(S, 'DB_PATH', tmp_path / 'shared-test.db')
    S.init_db()

    with S._lock, S._connect() as c:
        c.execute(
            "INSERT INTO shared_lists(id,owner_uid,title,kind,created_at) "
            "VALUES(1,111,'Тест','shop',0)"
        )
        c.execute(
            "INSERT INTO shared_members(list_id,uid,role,status) "
            "VALUES(1,111,'owner','active')"
        )
        c.execute(
            "INSERT INTO shared_members(list_id,uid,role,status) "
            "VALUES(1,222,'member','active')"
        )
        S._event(c, 1, 111, 'add', 'Первый')
        S._event(c, 1, 111, 'add', 'Второй')

    events = S.list_history(1,111)['items']
    assert len(events) == 2
    selected = events[0]['id']
    preserved = events[1]['id']

    #НП: Обычный участник не может удалять историю.
    with pytest.raises(S.AccessDenied):
        S.delete_history_event(1,222,selected)

    assert len(S.list_history(1,111)['items']) == 2

    #НП: Владелец удаляет только выбранное событие.
    assert S.delete_history_event(1,111,selected) == {'deleted':selected}

    remaining = S.list_history(1,111)['items']
    assert [row['id'] for row in remaining] == [preserved]

    #НП: Повторная инициализация не восстанавливает удалённое событие.
    S.init_db()
    assert [row['id'] for row in S.list_history(1,111)['items']] == [preserved]

    with pytest.raises(ValueError):
        S.delete_history_event(1,111,selected)
