"""/word (RUDICT v1): значение — из Викисловаря, с пометами, примером и ссылкой; опечатка исправляется;
нет в словаре — ИИ с пометкой «🤖 … проверь»; «🔄 Обновить» переводит старую запись на словарь."""
import json

import pytest

import _testkit as K

KON = {"found": True, "word": "конгломерат", "query": "конгломерат", "corrected": False, "source": "Викисловарь",
       "url": "https://ru.wiktionary.org/wiki/%D0%BA", "senses": [
           {"text": "книжн. механическое соединение чего-либо разнородного, беспорядочная смесь", "hom": "", "sub": False,
            "example": "Пёстрый конгломерат народов.", "example_src": "Иван Тестов, «Книга», 1960", "synonyms": ["смесь"]},
           {"text": "геол. горная порода из окатанных обломков", "hom": "", "sub": False, "example": "", "example_src": "",
            "synonyms": []}]}
OBS = {"found": True, "word": "обсессия", "query": "абсессия", "corrected": True, "source": "Викисловарь",
       "url": "https://ru.wiktionary.org/wiki/x", "senses": [
           {"text": "психиатр. навязчивое состояние", "hom": "", "sub": False, "example": "", "example_src": "",
            "synonyms": ["навязчивость"]}]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = K.BotEnv(tmp_path)
    import ru_dict
    table = {"конгломерат": KON, "абсессия": OBS, "обсессия": dict(OBS, query="обсессия", corrected=False),
             "эфемерный": {"found": False, "query": "эфемерный", "suggestions": []},
             "фывапр": {"found": False, "query": "фывапр", "suggestions": []}}
    monkeypatch.setattr(ru_dict, "lookup", lambda w, **kw: table[w])
    yield e
    e.close()


def _words(env):
    return json.loads((env.sb.data / "words.json").read_text(encoding="utf-8"))


def test_word_from_dictionary_with_source(env):
    e, sent = env.run(K.O, "/word конгломерат")
    assert not e and env.fb.bad == []
    t = K.sent_texts(sent)
    assert "1) книжн. механическое соединение" in t and "2) геол. горная порода" in t
    assert "Пёстрый конгломерат народов." in t and "Иван Тестов" in t
    assert 'href="https://ru.wiktionary.org/wiki/%D0%BA"' in str(sent) and "Викисловарь" in t
    w = [x for x in _words(env) if x["word"] == "конгломерат"][0]
    assert w["source"] == "Викисловарь" and w["ai"] is False and len(w["senses"]) == 2 and w["synonyms"] == ["смесь"]


def test_typo_saved_under_correct_spelling(env):
    e, sent = env.run(K.O, "/word абсессия")
    assert not e and env.fb.bad == []
    t = K.sent_texts(sent)
    assert "Исправил написание: абсессия → <b>обсессия</b>" in t
    ws = [x["word"] for x in _words(env)]
    assert "обсессия" in ws and "абсессия" not in ws
    e, sent = env.run(K.O, "/word обсессия")                       # второй раз — «уже есть», в словарь не ходим
    assert "уже есть" in K.sent_texts(sent)


def test_not_in_dictionary_ai_marked(env, monkeypatch):
    import word_addon

    async def ai(word):
        return {"definition": "кратковременный, преходящий", "example": "Эфемерный успех.", "synonyms": ["мимолётный"]}
    monkeypatch.setattr(word_addon, "_explain_word_ai", ai)
    e, sent = env.run(K.O, "/word эфемерный")
    assert not e and env.fb.bad == []
    assert "🤖 Значение от ИИ — в словаре не нашёл, проверь" in K.sent_texts(sent)
    w = [x for x in _words(env) if x["word"] == "эфемерный"][0]
    assert w["ai"] is True and not w.get("url")


def test_nonexistent_word_not_saved(env, monkeypatch):
    import word_addon

    async def ai(word):
        raise ValueError("такого слова нет — может, «фыва»?")
    monkeypatch.setattr(word_addon, "_explain_word_ai", ai)
    n = len(_words(env))
    e, sent = env.run(K.O, "/word фывапр")
    assert not e and "такого слова нет" in K.sent_texts(sent) and len(_words(env)) == n


def test_update_moves_old_ai_entry_to_dictionary_and_fixes_spelling(env):
    ws = _words(env)
    ws.append({"word": "абсессия", "definition": "старое от ИИ", "example": "x", "synonyms": [], "added": "2026-03-27",
               "own": True})
    (env.sb.data / "words.json").write_text(json.dumps(ws, ensure_ascii=False), encoding="utf-8")
    import word_addon
    e, sent = env.press(K.O, "word_update:" + word_addon._key("абсессия"), "📖 абсессия")
    assert not e and env.fb.bad == []
    w = [x for x in _words(env) if x["word"] in ("абсессия", "обсессия")]
    assert len(w) == 1 and w[0]["word"] == "обсессия" and w[0]["definition"] == "психиатр. навязчивое состояние"
    assert "own" not in w[0] and w[0]["example"] == "" and w[0]["source"] == "Викисловарь"   # старый пример ИИ убран
    assert "Исправил написание" in K.sent_texts(sent)


def test_dictionary_down_falls_back_to_ai(tmp_path, monkeypatch):
    import asyncio
    import ru_dict
    import word_addon

    def boom(w, **kw):
        raise OSError("network")

    async def ai(word):
        return {"definition": "д", "example": "", "synonyms": []}
    monkeypatch.setattr(ru_dict, "lookup", boom)
    monkeypatch.setattr(word_addon, "_explain_word_ai", ai)
    d = asyncio.run(word_addon._explain_word("слово"))
    assert d["ai"] is True and d["definition"] == "д"


def test_long_entry_fits_telegram():
    import word_addon
    e = {"word": "идти", "definition": "\n".join(f"{i}) " + "значение " * 30 for i in range(1, 40)), "example": "п" * 900,
         "synonyms": ["a"] * 8, "url": "https://ru.wiktionary.org/wiki/x", "source": "Викисловарь", "added": "2026-10-06"}
    t = word_addon._fmt_word(e)
    assert len(t) < 4000
