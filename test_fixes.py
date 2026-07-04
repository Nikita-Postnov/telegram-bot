import sys, json, tempfile, pathlib

# эмуляция _fix_notes_user_sync / _fix_todos_shape_sync (логика идентична патчу)
_OWNER = 507121583

def fix_notes_user(path):
    notes = json.loads(pathlib.Path(path).read_text("utf-8"))
    ch = 0
    for n in notes:
        if n.get("user_id") in (None, ""):
            n["user_id"] = _OWNER; ch += 1
    if ch: pathlib.Path(path).write_text(json.dumps(notes, ensure_ascii=False), "utf-8")
    return ch

def fix_todos_shape(path):
    todos = json.loads(pathlib.Path(path).read_text("utf-8"))
    if not isinstance(todos, dict): return 0
    junk = [k for k,v in todos.items() if not str(k).isdigit() and isinstance(v,list) and len(v)==0]
    for k in junk: del todos[k]
    if junk: pathlib.Path(path).write_text(json.dumps(todos, ensure_ascii=False), "utf-8")
    return len(junk)

def t_notes_none_to_owner():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)/"notes.json"
        p.write_text(json.dumps([
            {"id":1,"user_id":507121583},{"id":2,"user_id":None},{"id":3}
        ]), "utf-8")
        assert fix_notes_user(str(p)) == 2  # id2 (None) + id3 (нет ключа)
        after = json.loads(p.read_text("utf-8"))
        assert all(n["user_id"]==507121583 for n in after)

def t_notes_idempotent():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)/"notes.json"
        p.write_text(json.dumps([{"id":1,"user_id":507121583}]), "utf-8")
        assert fix_notes_user(str(p)) == 0  # всё уже с owner

def t_todos_removes_empty_junk():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)/"todos.json"
        p.write_text(json.dumps({"507121583":{"default":[]}, "главный":[]}), "utf-8")
        assert fix_todos_shape(str(p)) == 1  # 'главный' пустой не-digit → удалён
        after = json.loads(p.read_text("utf-8"))
        assert "главный" not in after and "507121583" in after

def t_todos_keeps_nonempty():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)/"todos.json"
        p.write_text(json.dumps({"главный":[{"task":"x"}]}), "utf-8")
        assert fix_todos_shape(str(p)) == 0  # непустой — НЕ трогаем
        assert "главный" in json.loads(p.read_text("utf-8"))

def t_todos_keeps_user_digit():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d)/"todos.json"
        p.write_text(json.dumps({"507121583":{"default":[]}}), "utf-8")
        assert fix_todos_shape(str(p)) == 0  # digit-ключ (user_id) не трогаем

TESTS=[v for k,v in sorted(globals().items()) if k.startswith("t_")]
if __name__=="__main__":
    p=f=0
    for fn in TESTS:
        try: fn(); print(f"  PASS  {fn.__name__}"); p+=1
        except AssertionError as e: print(f"  FAIL  {fn.__name__}: {e}"); f+=1
        except Exception as e: print(f"  ERR   {fn.__name__}: {type(e).__name__}: {e}"); f+=1
    print(f"\n{p} passed, {f} failed"); sys.exit(1 if f else 0)
