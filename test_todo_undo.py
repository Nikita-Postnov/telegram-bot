"""Тест: undo todo_delete не ломает вложенную структуру todos.json."""
import sys, json
sys.path.insert(0, ".")


def test_todo_structure_stays_nested(tmp_path, monkeypatch):
    # смоделировать реальную структуру {uid: {list: [tasks]}}
    import todo_addon
    todos_file = tmp_path / "todos.json"
    todos_file.write_text(json.dumps({
        "507121583": {"default": [], "\u0433\u043b\u0430\u0432\u043d\u044b\u0439": [{"id": 1, "text": "a"}]}
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(todo_addon, "_TODO_PATH", todos_file)

    # эмуляция undo todo_delete: вернуть задачу в главный через _get_list
    data = todo_addon._load()
    tasks = todo_addon._get_list(data, 507121583, "\u0433\u043b\u0430\u0432\u043d\u044b\u0439")
    if not any(t.get("id") == 2 for t in tasks):
        tasks.append({"id": 2, "text": "restored"})
    todo_addon._save(data)

    # структура должна остаться вложенной: корень = только user_id
    result = json.loads(todos_file.read_text(encoding="utf-8"))
    assert set(result.keys()) == {"507121583"}, f"корневые ключи испорчены: {list(result.keys())}"
    assert isinstance(result["507121583"], dict), "значение user не dict"
    assert len(result["507121583"]["\u0433\u043b\u0430\u0432\u043d\u044b\u0439"]) == 2


def test_no_flat_root_key():
    # doctor_core.check_todos: вложенная структура проходит
    import doctor_core
    good = {"507121583": {"default": [], "\u0433\u043b\u0430\u0432\u043d\u044b\u0439": [{"id": 1}]}}
    issues = doctor_core.check_todos(good)
    assert not issues, f"вложенная структура даёт issues: {issues}"
    # плоский корневой ключ (баг) ловится
    bad = {"507121583": {"default": []}, "\u0433\u043b\u0430\u0432\u043d\u044b\u0439": [{"id": 1}]}
    issues_bad = doctor_core.check_todos(bad)
    assert issues_bad, "плоский корневой ключ НЕ пойман чекером"
