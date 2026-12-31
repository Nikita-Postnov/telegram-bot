import sys
import doctor_core as D

NOW = 1783200000

# фейковые normalize_tag / dedupe (как в notes_storage)
def norm(t):
    abbr = {"тмс": "ТМС", "1с": "1С"}
    t = t.lstrip("#").strip()
    if not t: return t
    return abbr.get(t.casefold(), t[:1].upper() + t[1:])
def dedup(tags):
    seen, out = set(), []
    for t in tags or []:
        n = norm(t); k = n.casefold()
        if k and k not in seen: seen.add(k); out.append(n)
    return out

# ── reminders ──
def test_rem_clean():
    rows = [{"id":1,"kind":"once","enabled":1,"next_run_utc_ts":NOW+3600,
             "chat_id":1,"user_id":507121583,"text":"x"}]
    assert D.check_reminders(rows, NOW) == []

def test_rem_unknown_kind():
    rows = [{"id":2,"kind":"bogus","enabled":1,"next_run_utc_ts":NOW,"chat_id":1,"user_id":1,"text":"x"}]
    codes = [i.code for i in D.check_reminders(rows, NOW)]
    assert "unknown_kind" in codes

def test_rem_stuck_once():
    rows = [{"id":3,"kind":"once","enabled":1,"next_run_utc_ts":NOW-7200,
             "chat_id":1,"user_id":1,"text":"x"}]
    iss = D.check_reminders(rows, NOW)
    assert any(i.code == "stuck_once" for i in iss)

def test_rem_yearly_past_ok():
    # yearly с прошлым next_run — НЕ залипание (поллер пересчитает)
    rows = [{"id":4,"kind":"yearly","enabled":1,"next_run_utc_ts":NOW-99999,
             "chat_id":1,"user_id":1,"text":"x"}]
    assert [i.code for i in D.check_reminders(rows, NOW) if i.code=="stuck_once"] == []

def test_rem_cron_no_expr():
    rows = [{"id":5,"kind":"cron","enabled":1,"next_run_utc_ts":NOW,"chat_id":1,
             "user_id":1,"text":"x","cron_expr":""}]
    assert any(i.code=="cron_no_expr" for i in D.check_reminders(rows, NOW))

def test_rem_vk_peer_leak():
    rows = [{"id":6,"kind":"once","enabled":1,"next_run_utc_ts":NOW+1,"chat_id":1,
             "user_id":999,"text":"x","vk_peer_id":12345}]
    assert any(i.code=="vk_peer_leak" for i in D.check_reminders(rows, NOW))

def test_rem_vk_peer_owner_ok():
    rows = [{"id":7,"kind":"once","enabled":1,"next_run_utc_ts":NOW+1,"chat_id":1,
             "user_id":507121583,"text":"x","vk_peer_id":12345}]
    assert [i for i in D.check_reminders(rows, NOW) if i.code=="vk_peer_leak"] == []


def test_rem_media_only_telegram_file_id_clean():
    row = {"id": 957, "kind": "once", "enabled": 1,
           "next_run_utc_ts": NOW + 120, "chat_id": 1,
           "user_id": 1, "text": "",
           "attachment_file_id": "AgACAgIAAxkBAAExample",
           "attachment_type": "photo"}
    assert D.check_reminders([row], NOW) == []


def test_rem_media_only_miniapp_json_clean():
    row = {"id": 957, "kind": "once", "enabled": 1,
           "next_run_utc_ts": NOW + 120, "chat_id": 1,
           "user_id": 1, "text": None,
           "attachments": '[{"id":"abcdefabcdef","name":"photo.jpg","mime":"image/jpeg"}]'}
    assert D.check_reminders([row], NOW) == []


def test_rem_media_only_with_missing_user_still_critical():
    row = {"id": 957, "kind": "once", "enabled": 1,
           "next_run_utc_ts": NOW + 120, "chat_id": 1,
           "user_id": None, "text": "",
           "attachment_file_id": "AgACAgIAAxkBAAExample",
           "attachment_type": "photo"}
    issues = D.check_reminders([row], NOW)
    assert [(i.code, i.detail) for i in issues] == [
        ("null_field", "#957: пустое user_id")
    ]


def test_rem_empty_text_without_usable_attachment_critical():
    invalid = [
        {},
        {"attachments": ""},
        {"attachments": "not json"},
        {"attachments": '{"id":"abcdefabcdef","name":"photo.jpg"}'},
        {"attachments": '[{"id":"abc","name":"photo.jpg"}]'},
        {"attachments": '[{"id":"abcdefabcdef","name":"../secret"}]'},
        {"attachments": '[{"id":"abcdefabcdef","name":"photo\\\\bad.jpg"}]'},
        {"attachments": "[]"},
        {"attachment_file_id": "file-id", "attachment_type": "unknown"},
        {"attachment_file_id": "   ", "attachment_type": "photo"},
    ]
    for data in invalid:
        row = {"id": 957, "kind": "once", "enabled": 1,
               "next_run_utc_ts": NOW + 120, "chat_id": 1,
               "user_id": 1, "text": "   ", **data}
        issues = D.check_reminders([row], NOW)
        assert any(i.code == "null_field" and "пустое text" in i.detail
                   for i in issues), data


# ── notes ──
def test_notes_clean():
    notes = [{"id":1,"text":"hi","user_id":1,"tags":["Работа"]}]
    assert D.check_notes(notes, norm, dedup) == []

def test_notes_noncanon_tag():
    notes = [{"id":2,"text":"x","user_id":1,"tags":["работа"]}]  # → Работа
    assert any(i.code=="noncanon_tag" for i in D.check_notes(notes, norm, dedup))

def test_notes_dup_tag():
    notes = [{"id":3,"text":"x","user_id":1,"tags":["Работа","работа"]}]
    assert any(i.code=="dup_tag" for i in D.check_notes(notes, norm, dedup))

def test_notes_no_text():
    notes = [{"id":4,"text":"","user_id":1,"tags":[]}]
    assert any(i.code=="note_no_text" for i in D.check_notes(notes, norm, dedup))

def test_notes_media_only_miniapp_and_telegram_clean():
    photo = {"id": "abcdefabcdef", "name": "photo.jpg", "mime": "image/jpeg", "size": 123}
    doc = {"id": "123456abcdef", "name": "ticket.pdf", "mime": "application/pdf", "size": 123}
    notes = [
        {"id": 1, "text": "", "user_id": 1, "attachments": [photo]},
        {"id": 2, "text": "   ", "user_id": 1, "photo_file_id": "AgACAgExample"},
        {"id": 3, "text": None, "user_id": 1, "attachments": [doc]},
        {"id": 4, "user_id": 1, "attachments": [None] * 10 + [photo]},
    ]
    assert D.check_notes(notes, norm, dedup) == []


def test_notes_empty_with_invalid_media_critical():
    invalid = [
        {}, {"photo_file_id": "  "}, {"photo_file_id": True},
        {"attachments": []}, {"attachments": "[{}]"},
        {"attachments": {"id": "abcdefabcdef", "name": "photo.jpg"}},
        {"attachments": [None, "photo.jpg", {"id": "abcdefabcdef"}]},
        {"attachments": [{"id": "123", "name": "photo.jpg"}]},
        {"attachments": [{"id": "abcdefabcdef", "name": "../photo.jpg"}]},
        {"attachments": [{"id": "abcdefabcdef", "name": ".."}]},
        {"attachments": [{"id": "abcdefabcdef", "name": ""}]},
    ]
    for media in invalid:
        note = {"id": 4, "text": " ", "user_id": 1, **media}
        issues = D.check_notes([note], norm, dedup)
        assert [(i.severity, i.code) for i in issues] == [("crit", "note_no_text")], media


def test_notes_media_only_preserves_id_and_owner_checks():
    note = {"text": "", "photo_file_id": "AgACAgExample"}
    issues = D.check_notes([note], norm, dedup)
    assert [(i.severity, i.code) for i in issues] == [
        ("crit", "note_no_id"), ("crit", "note_no_user")]


# ── birthdays ──
def test_bday_clean():
    b = [{"name":"A","day":18,"month":8,"user_id":507121583}]
    assert D.check_birthdays(b) == []

def test_bday_no_user():
    b = [{"name":"B","day":1,"month":1}]
    assert any(i.code=="bday_no_user" for i in D.check_birthdays(b))

def test_bday_bad_date():
    b = [{"name":"C","day":45,"month":13,"user_id":1}]
    assert any(i.code=="bday_bad_date" for i in D.check_birthdays(b))

def test_bday_impossible():
    b = [{"name":"D","day":31,"month":4,"user_id":1}]  # 31 апреля
    assert any(i.code=="bday_impossible_date" for i in D.check_birthdays(b))

# ── todos ──
def test_todos_clean():
    assert D.check_todos({"507121583": {"default": [], "главный": []}}) == []

def test_todos_bad_shape():
    assert any(i.code=="todos_shape" for i in D.check_todos({"1": ["not-a-dict"]}))

# ── report ──
def test_report_clean():
    r = D.format_report({"Напоминания": [], "Заметки": []})
    assert "✅ Все проверки пройдены." in r

def test_report_with_issues():
    r = D.format_report({"ДР": [D.Issue("crit","bday_no_user","X: нет user_id")]})
    assert "🔴" in r and "bday_no_user" in r and "1 критических" in r

def test_fts_clean():
    assert D.check_fts_orphans({1,2,3}, {1,2,3}) == []
def test_fts_orphan():
    iss = D.check_fts_orphans({1,2}, {1,2,3,4})
    assert len(iss)==1 and iss[0].code=="fts_orphan" and "3" in iss[0].detail
def test_fts_subset_ok():
    # в FTS меньше, чем в БД — это норма (не все напоминания в индексе)
    assert D.check_fts_orphans({1,2,3,4}, {1,2}) == []



# ── copy-view: снятие префикса напоминания ──
def test_strip_rem_prefix():
    import bot_callbacks as BC
    assert BC._strip_rem_prefix("Напоминаю: купить хлеб") == "купить хлеб"
    assert BC._strip_rem_prefix("купить хлеб") == "купить хлеб"
    assert BC._strip_rem_prefix("") == ""
    assert BC._strip_rem_prefix(None) == ""
    assert BC._strip_rem_prefix("Напоминаю: Напоминаю: x") == "Напоминаю: x"  # один раз



# ── интеграция: контракт секций _run_checks_sync ──
_EXPECTED_SECTIONS = {
    "\u041d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u043d\u0438\u044f",
    "FTS-\u0438\u043d\u0434\u0435\u043a\u0441",
    "Geocode-\u043a\u044d\u0448",
    "\u0417\u0430\u043c\u0435\u0442\u043a\u0438",
    "\u0414\u043d\u0438 \u0440\u043e\u0436\u0434\u0435\u043d\u0438\u044f",
    "\u0417\u0430\u0434\u0430\u0447\u0438",
}


def test_run_checks_all_sections_present(monkeypatch, tmp_path):
    """Контракт: отчёт содержит ВСЕ секции. Ловит неподключённый чекер
    (как Geocode-кэш, что чуть не проехал непринятым патчем)."""
    import doctor_addon as DA
    monkeypatch.setattr(DA, "_DATA", tmp_path)
    (tmp_path / "notes.json").write_text("[]", encoding="utf-8")
    (tmp_path / "birthdays.json").write_text("[]", encoding="utf-8")
    (tmp_path / "todos.json").write_text("{}", encoding="utf-8")
    sections = DA._run_checks_sync([], set(), set(), {"photon"}, 0)
    assert set(sections) == _EXPECTED_SECTIONS


def test_run_checks_clean_data_no_issues(monkeypatch, tmp_path):
    """Чистые фикстуры → каждая секция пустой список (0 issues)."""
    import doctor_addon as DA
    monkeypatch.setattr(DA, "_DATA", tmp_path)
    (tmp_path / "notes.json").write_text("[]", encoding="utf-8")
    (tmp_path / "birthdays.json").write_text("[]", encoding="utf-8")
    (tmp_path / "todos.json").write_text("{}", encoding="utf-8")
    sections = DA._run_checks_sync([], set(), set(), {"photon"}, 0)
    assert all(v == [] for v in sections.values()), sections


def test_run_checks_missing_json_still_all_sections(monkeypatch, tmp_path):
    """Даже без JSON-файлов (_load_json → default) контракт секций держится."""
    import doctor_addon as DA
    monkeypatch.setattr(DA, "_DATA", tmp_path)  # пустой каталог, файлов нет
    sections = DA._run_checks_sync([], set(), set(), set(), 0)
    assert set(sections) == _EXPECTED_SECTIONS


def test_run_checks_geocode_uncovered_flagged(monkeypatch, tmp_path):
    """geo_kind не в TTL → секция Geocode-кэш содержит warn (чекер реально вызван)."""
    import doctor_addon as DA
    monkeypatch.setattr(DA, "_DATA", tmp_path)
    sections = DA._run_checks_sync([], set(), set(), {"photon", "mystery_kind"}, 0)
    geo = sections["Geocode-\u043a\u044d\u0448"]
    assert any(i.code == "geocode_uncovered_kind" for i in geo), geo
