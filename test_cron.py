import sys, json, sqlite3, tempfile, types, pathlib

def _make_db(path):
    c = sqlite3.connect(path); c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE reminders(id INTEGER PRIMARY KEY, chat_id INT, user_id INT,
                 text TEXT, kind TEXT, enabled INT, next_run_utc_ts INT,
                 cron_expr TEXT, vk_peer_id INT)""")
    c.execute("CREATE VIRTUAL TABLE search_index USING fts5(kind UNINDEXED, ref_id UNINDEXED, user_id UNINDEXED, text)")
    c.execute("INSERT INTO reminders VALUES(1,1,507121583,'x','once',1,9999999999,NULL,NULL)")
    c.commit(); c.close()

def t_build_and_send():
    with tempfile.TemporaryDirectory() as d:
        dd = pathlib.Path(d) / "Data"; dd.mkdir()
        _make_db(str(dd / "reminders.db"))
        (dd / "notes.json").write_text(json.dumps([{"id":1,"text":"n","user_id":1,"tags":["Работа"]},
             {"id":2,"text":"","user_id":1,"attachments":[
                 {"id":"abcdefabcdef","name":"photo.jpg","mime":"image/jpeg","size":123}]},
             {"id":3,"text":"","user_id":1,"photo_file_id":"AgACAgExample"}]), "utf-8")
        (dd / "birthdays.json").write_text(json.dumps([{"name":"A","day":1,"month":1,"user_id":1}]), "utf-8")
        (dd / "todos.json").write_text(json.dumps({"507121583":{"default":[]}}), "utf-8")
        (dd / "bot_token.txt").write_text("123:ABC")
        (dd / "gpt_allowed_user_id.txt").write_text("507121583")

        import doctor_cron as DC
        DC._DATA = dd
        sections = DC.build_sections()
        assert set(sections) == {"Напоминания","FTS-индекс","Заметки","Дни рождения","Задачи"}
        assert all(len(v)==0 for v in sections.values()), sections  # чистые данные

        # Truly empty note must remain critical in the actual daily report.
        notes = json.loads((dd / "notes.json").read_text("utf-8"))
        notes.append({"id": 4, "text": " ", "user_id": 1, "attachments": []})
        (dd / "notes.json").write_text(json.dumps(notes), "utf-8")
        issues = DC.build_sections()["Заметки"]
        assert [(i.severity, i.code) for i in issues] == [("crit", "note_no_text")]
        assert "id=4" in issues[0].detail

        # send_tg через мок
        calls = {}
        def fake(req, timeout=None):
            calls["url"] = req.full_url; calls["body"] = req.data.decode()
        assert DC.send_tg("тест", _opener=fake) is True
        assert "bot123:ABC/sendMessage" in calls["url"]
        assert "chat_id=507121583" in calls["body"]
        print("PASS t_build_and_send")

def t_send_failsafe():
    import doctor_cron as DC
    def boom(*a, **k): raise OSError("down")
    assert DC.send_tg("x", _opener=boom) is False  # не падает
    print("PASS t_send_failsafe")

if __name__ == "__main__":
    t_build_and_send(); t_send_failsafe()
    print("OK")
