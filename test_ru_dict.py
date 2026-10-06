"""ru_dict (RUDICT v1): значения из Викисловаря — разбор статей обоих форматов, опечатки, развёртка шаблонов.
Сеть подменена: ответы как у настоящих ru.wiktionary.org и speller.yandex.net."""
import json
import re

import pytest

import ru_dict as R

KONGLO = """{{Cite-ru}}
= {{-ru-}} =

=== Морфологические и синтаксические свойства ===
{{сущ ru m ina 1a
|основа=конгломера́т
}}

{{морфо-ru|конгломерат|и=}}

=== Произношение ===
{{transcriptions-ru|конгломера́т|конгломера́ты}}

=== Семантические свойства ===

==== Значение ====
# {{книжн.|ru}} механическое соединение чего-либо разнородного, [[беспорядочный|беспорядочная]] [[смесь]] {{пример|Это был пёстрый [[конгломерат]] народов и языков.|Иван Тестов|Книга о народах|год=1960}}
# {{геол.|ru}} [[горный|горная]] [[порода]], состоящая из [[окатанный|окатанных]] обломков, скреплённых цементом {{пример|}}
# {{экон.|ru}} [[объединение]] [[разнородный|разнородных]] [[предприятие|предприятий]] под единым финансовым контролем {{пример|}}
#

==== Синонимы ====
# [[смесь]], [[мешанина]]; [[сборище]]
# -
# [[холдинг]]

==== Антонимы ====
#

=== Родственные слова ===
{{родств-блок}}

= {{-uk-}} =
==== Значение ====
# украинское значение
"""

OBS = """= {{-ru-}} =
=== Семантические свойства ===
==== Значение ====
{{значение
|определение = навязчивое [[состояние]]: повторяющиеся [[мысль|мысли]], от которых человек не может избавиться
|пометы = {{психиатр.|ru}}
|примеры = {{пример|У него была обсессия чистоты.}}
|синонимы = [[навязчивость]], [[одержимость]]
|антонимы =
}}
"""

RASF = """= {{-ru-}} =
==== Значение ====
# {{разг.|ru}}, {{ирон.|ru}} увлёкшись, начать долго и пространно [[философствовать]] {{пример|Ну, расфилософствовался на ночь глядя!}}
"""

LUK = """= {{-ru-}} =
== {{заголовок|I}} ==
==== Значение ====
# [[огородный|огородное]] [[растение]] с [[съедобный|съедобной]] [[луковица|луковицей]] {{пример|Зелёный лук.}}
== {{заголовок|II}} ==
==== Значение ====
# ручное [[метательный|метательное]] [[оружие]] {{пример|Стрелять из лука.}}
## {{спорт.|ru}} спортивный снаряд для стрельбы
"""

EQ = """= {{-ru-}} =
==== Значение ====
# {{=|прыгать с парашютом}}; покидать летательный аппарат
# {{действие|прыгать}}
"""

EN_ONLY = """= {{-en-}} =
==== Значение ====
# английское
"""

EMPTY = """= {{-ru-}} =
==== Значение ====
# {{Нужно значение|ru}}
#
"""


def fake_expand(text):
    """Как развернул бы Викисловарь: пометы — ссылкой со span и категорией, «=» — «то же, что»."""
    def label(m):
        n = m.group(1)
        return (f'[[Викисловарь:Условные сокращения|<span style="font-style: italic;" title="{n}">{n}</span>]]'
                f'[[Категория:Помета/{n}|x]]')
    t = re.sub(r"\{\{([а-яё]+\.)\|ru\}\}", label, text)
    t = re.sub(r"\{\{=\|([^}]*)\}\}", r"то же, что [[\1]]", t)
    t = re.sub(r"\{\{действие\|([^}]*)\}\}", r"действие по значению гл. [[\1]]", t)
    return t


class Resp:
    def __init__(self, code, text="", js=None):
        self.status_code, self.text, self._js = code, text, js

    def json(self):
        return self._js if self._js is not None else json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class Net:
    def __init__(self, pages, speller=None, opensearch=None, expand_ok=True):
        self.pages, self.sp, self.os, self.expand_ok, self.calls = pages, speller or {}, opensearch or {}, expand_ok, []

    def req(self, method, url, params=None, data=None):
        self.calls.append((method, url, params or data))
        if url == R.RAW:
            t = self.pages.get(params["title"])
            return Resp(404, "") if t is None else Resp(200, t)
        if url == R.SPELLER:
            s = self.sp.get(params["text"])
            return Resp(200, js=[{"word": params["text"], "s": s}] if s else [])
        if url == R.API and params and params.get("action") == "opensearch":
            return Resp(200, js=[params["search"], self.os.get(params["search"], [])])
        if url == R.API and data and data.get("action") == "expandtemplates":
            if not self.expand_ok:
                return Resp(500, "")
            return Resp(200, js={"expandtemplates": {"wikitext": fake_expand(data["text"])}})
        raise AssertionError(url)


@pytest.mark.parametrize("expand_ok", [True, False])
def test_konglomerat_all_senses_labels_examples_synonyms(expand_ok):
    net = Net({"конгломерат": KONGLO}, expand_ok=expand_ok)
    r = R.lookup("конгломерат", net=net)
    assert r["found"] and r["word"] == "конгломерат" and not r["corrected"]
    assert r["url"] == "https://ru.wiktionary.org/wiki/%D0%BA%D0%BE%D0%BD%D0%B3%D0%BB%D0%BE%D0%BC%D0%B5%D1%80%D0%B0%D1%82"
    s = r["senses"]
    assert [x["text"] for x in s] == [
        "книжн. механическое соединение чего-либо разнородного, беспорядочная смесь",
        "геол. горная порода, состоящая из окатанных обломков, скреплённых цементом",
        "экон. объединение разнородных предприятий под единым финансовым контролем"]
    assert s[0]["example"] == "Это был пёстрый конгломерат народов и языков."
    assert s[0]["example_src"] == "Иван Тестов, «Книга о народах», 1960"
    assert s[1]["example"] == "" and s[0]["synonyms"] == ["смесь", "мешанина", "сборище"]
    assert s[1]["synonyms"] == [] and s[2]["synonyms"] == ["холдинг"]
    assert "украинское" not in json.dumps(r, ensure_ascii=False)      # только русская часть
    f = R.entry_fields(r)
    assert f["definition"].split("\n")[0] == "1) книжн. механическое соединение чего-либо разнородного, беспорядочная смесь"
    assert f["definition"].count("\n") == 2 and f["synonyms"] == ["смесь", "мешанина", "сборище", "холдинг"]
    assert f["source"] == "Викисловарь" and f["example"].startswith("Это был")


def test_new_format_meaning_template():
    r = R.lookup("обсессия", net=Net({"обсессия": OBS}))
    s = r["senses"]
    assert len(s) == 1
    assert s[0]["text"] == "психиатр. навязчивое состояние: повторяющиеся мысли, от которых человек не может избавиться"
    assert s[0]["example"] == "У него была обсессия чистоты." and s[0]["synonyms"] == ["навязчивость", "одержимость"]
    f = R.entry_fields(r)
    assert not f["definition"].startswith("1)")                         # одно значение — без номера


def test_typo_corrected_by_speller():
    net = Net({"обсессия": OBS}, speller={"абсессия": ["обсессия"]})
    r = R.lookup("абсессия", net=net)
    assert r["found"] and r["word"] == "обсессия" and r["query"] == "абсессия" and r["corrected"]


def test_case_and_yo_via_opensearch():
    net = Net({"ёмкость": RASF.replace("философствовать", "вместимость")}, opensearch={"емкость": ["ёмкий", "ёмкость"]})
    r = R.lookup("емкость", net=net)
    assert r["found"] and r["word"] == "ёмкость" and not r["corrected"]
    r = R.lookup("Конгломерат", net=Net({"конгломерат": KONGLO}))
    assert r["found"] and r["word"] == "конгломерат"


def test_redirect_followed():
    r = R.lookup("Обсессия", net=Net({"Обсессия": "#перенаправление [[обсессия]]", "обсессия": OBS}))
    assert r["found"] and r["word"] == "обсессия"


def test_verb_labels_and_eq_templates():
    r = R.lookup("расфилософствоваться", net=Net({"расфилософствоваться": RASF}))
    assert r["senses"][0]["text"] == "разг., ирон. увлёкшись, начать долго и пространно философствовать"
    r = R.lookup("прыгать", net=Net({"прыгать": EQ}))
    assert [x["text"] for x in r["senses"]] == ["то же, что прыгать с парашютом; покидать летательный аппарат",
                                                 "действие по значению гл. прыгать"]
    r = R.lookup("прыгать", net=Net({"прыгать": EQ}, expand_ok=False))       # свой разбор даёт то же
    assert [x["text"] for x in r["senses"]] == ["то же, что прыгать с парашютом; покидать летательный аппарат",
                                                 "действие по значению гл. прыгать"]


def test_homonyms_and_subsenses():
    r = R.lookup("лук", net=Net({"лук": LUK}))
    s = r["senses"]
    assert [(x["hom"], x["sub"]) for x in s] == [("I", False), ("II", False), ("II", True)]
    assert s[2]["text"] == "спорт. спортивный снаряд для стрельбы"
    f = R.entry_fields(r)
    assert f["definition"].split("\n") == ["I огородное растение с съедобной луковицей",
                                            "II ручное метательное оружие", "   • спорт. спортивный снаряд для стрельбы"]


def test_many_senses_capped_and_numbered_per_homonym():
    senses = [{"text": f"значение {i}", "hom": "I" if i < 3 else "II", "sub": False, "example": "", "example_src": "",
               "synonyms": []} for i in range(20)]
    f = R.entry_fields({"senses": senses, "url": "u"})
    ls = f["definition"].split("\n")
    assert ls[:4] == ["I 1) значение 0", "   2) значение 1", "   3) значение 2", "II 1) значение 3"]
    assert ls[-1] == "… ещё значений: 8 — в словаре" and len(f["senses"]) == 12


def test_not_found_and_not_russian_and_empty():
    net = Net({"word": EN_ONLY, "пусто": EMPTY}, speller={"фывапр": []})
    assert R.lookup("word", net=net)["found"] is False                     # только английская часть
    assert R.lookup("пусто", net=net)["found"] is False                    # значения не заполнены
    r = R.lookup("фывапр", net=net)
    assert r == {"found": False, "query": "фывапр", "suggestions": []}


def test_clean_strips_markup():
    assert R.clean("[[Категория:X]]''курсив'' и '''жир''' [[a|б]]&nbsp;<span title='t'>в</span><ref>сноска</ref> ,") == "курсив и жир б в"
    assert R.clean("ста́рый") == "старый"                                  # знак ударения


def test_template_params_with_nested_links_and_numbers():
    t = R._templates("{{пример|1=текст [[a|b]] и {{выдел|слово}}|автор=Я}}")
    assert t[0][2] == "пример" and t[0][3] == ["текст [[a|b]] и {{выдел|слово}}"] and t[0][4] == {"автор": "Я"}
    assert R._render_local("{{выдел|слово}} {{разг.|ru}} {{уменьш.|кот|lang=ru}}") == "слово разг. уменьш. к кот"


def test_network_falls_back_to_proxy(monkeypatch):
    seen = []

    def do(self, method, url, proxy, **kw):
        seen.append(proxy)
        if proxy is None:
            raise OSError("blocked")
        return Resp(200, "ok")
    monkeypatch.setattr(R._Net, "_do", do)
    assert R._Net("socks5://p:1").req("GET", R.RAW).text == "ok" and seen == [None, "socks5://p:1"]
    with pytest.raises(OSError):
        R._Net(None).req("GET", R.RAW)
