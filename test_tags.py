import sys
import notes_storage as T

def test_normalize_cyrillic():
    assert T.normalize_tag("работа") == "Работа"
    assert T.normalize_tag("Работа") == "Работа"
    assert T.normalize_tag("РАБОТА") == "РАБОТА"  # хвост не трогаем (только первая)

def test_normalize_strips_hash():
    assert T.normalize_tag("#потеря") == "Потеря"

def test_normalize_latin_acronym_tail_kept():
    assert T.normalize_tag("rpcCall") == "RpcCall"   # первая вверх, хвост как есть

def test_normalize_empty():
    assert T.normalize_tag("") == ""
    assert T.normalize_tag("#") == ""

def test_extract_basic():
    assert T.extract_tags("текст #работа и #кошелек") == ["Работа", "Кошелек"]

def test_extract_dedupes_case():
    # #Работа и #работа в одном тексте → один тег
    assert T.extract_tags("#Работа что-то #работа") == ["Работа"]

def test_extract_preserves_order():
    assert T.extract_tags("#банк #аванс #банк") == ["Банк", "Аванс"]

def test_dedupe_note_tags_collision():
    assert T.dedupe_note_tags(["работа", "Работа", "кошелек"]) == ["Работа", "Кошелек"]

def test_dedupe_empty():
    assert T.dedupe_note_tags([]) == []
    assert T.dedupe_note_tags(None) == []

# --- миграция notes.json на фикстуре с реальными коллизиями ---
def test_migration_collapses_pairs():
    notes = [
        {"id":1, "text":"a", "tags":["работа","потеря"]},
        {"id":2, "text":"b", "tags":["Работа","кошелек"]},
        {"id":3, "text":"c", "tags":["Потеря","Кошелек","работа"]},
        {"id":4, "text":"d", "tags":[]},
    ]
    for n in notes:
        n["tags"] = T.dedupe_note_tags(n.get("tags"))
    # проверяем: все канонические, коллизий нет
    all_tags = set()
    for n in notes: all_tags.update(n["tags"])
    # ни одной пары, различающейся только регистром
    low = {}
    for tg in all_tags: low.setdefault(tg.casefold(), []).append(tg)
    dupes = {k:v for k,v in low.items() if len(v)>1}
    assert not dupes, f"остались коллизии: {dupes}"
    # конкретика
    assert notes[0]["tags"] == ["Работа","Потеря"]
    assert notes[1]["tags"] == ["Работа","Кошелек"]
    assert notes[2]["tags"] == ["Потеря","Кошелек","Работа"]
    assert notes[3]["tags"] == []

def test_filter_casefold_match():
    # /notes #работа должно находить заметку с тегом "Работа"
    def matches(query, note_tags):
        q = T.normalize_tag(query).casefold()
        return any(T.normalize_tag(t).casefold() == q for t in note_tags)
    assert matches("работа", ["Работа","Кошелек"]) is True
    assert matches("#РАБОТА", ["Работа"]) is True
    assert matches("банк", ["Работа"]) is False

TESTS = [v for k,v in sorted(globals().items()) if k.startswith("t_")]
if __name__ == "__main__":
    p=f=0
    for fn in TESTS:
        try: fn(); print(f"  PASS  {fn.__name__}"); p+=1
        except AssertionError as e: print(f"  FAIL  {fn.__name__}: {e}"); f+=1
        except Exception as e: print(f"  ERR   {fn.__name__}: {type(e).__name__}: {e}"); f+=1
    print(f"\nИтог: {p} passed, {f} failed")
    sys.exit(1 if f else 0)


# ── аббревиатуры (ТМС, 1С, TID...) — capsятся по словарю Data/tag_abbreviations.json ──
def test_abbr_tms_any_case():
    assert T.normalize_tag("тмс") == "ТМС"
    assert T.normalize_tag("Тмс") == "ТМС"
    assert T.normalize_tag("ТМС") == "ТМС"

def test_abbr_latin():
    assert T.normalize_tag("tid") == "TID"
    assert T.normalize_tag("TID") == "TID"

def test_abbr_1c_and_skd():
    assert T.normalize_tag("1с") == "1С"
    assert T.normalize_tag("скд") == "СКД"

def test_non_abbr_still_default():
    assert T.normalize_tag("работа") == "Работа"
    assert T.normalize_tag("rpcCall") == "RpcCall"

def test_abbr_dedupe_collapses():
    assert T.dedupe_note_tags(["Тмс", "тмс", "работа"]) == ["ТМС", "Работа"]
