"""ru_dict.py — значения слов из Викисловаря (RUDICT v1), а не по памяти ИИ.

Викисловарь — открытый толковый словарь (статьи опираются на словари Ожегова, Ефремовой, БТС и др.).
Берём статью целиком (wikitext), из русской части — все значения с пометами, примеры из статьи и синонимы
по каждому значению. Шаблоны («разг.», «то же, что …», «действие по значению гл. …») разворачивает сам
Викисловарь (action=expandtemplates) — текст получается ровно как на сайте. Если сайт не развернул —
разбираем сами по известным шаблонам.

Опечатка («абсессия») — сначала Яндекс.Спеллер, потом поиск в словаре по исправленному слову.
Нет в словаре — lookup() возвращает found=False; что делать дальше (ИИ с пометкой), решает вызывающий.

Используется ботом (/word) и MiniApp (📚 Словарь): dashboard загружает этот файл из /root/telegram_bot.
Только стандартная библиотека + httpx.
"""
from __future__ import annotations

import html
import re
from urllib.parse import quote

API = "https://ru.wiktionary.org/w/api.php"
RAW = "https://ru.wiktionary.org/w/index.php"
PAGE = "https://ru.wiktionary.org/wiki/"
SPELLER = "https://speller.yandex.net/services/spellservice.json/checkText"
UA = "NPCoreBot/1.0 (personal vocabulary; https://github.com/Nikita-Postnov)"
SEP = "\n⁣RUDICTSEP⁣\n"
MAX_SENSES = 12

_LANG = {"ru", "lang=ru", ""}


# ── сеть ──────────────────────────────────────────────────────────────────────

class _Net:
    """Запросы: сначала напрямую, при сбое соединения — через прокси (если дали)."""

    def __init__(self, proxy=None, timeout=8.0):
        self.proxy, self.timeout = proxy, timeout

    def _do(self, method, url, proxy, **kw):
        import httpx
        kw.setdefault("headers", {})["User-Agent"] = UA
        with httpx.Client(proxy=proxy, timeout=self.timeout, follow_redirects=True) as c:
            return c.request(method, url, **kw)

    def req(self, method, url, **kw):
        try:
            return self._do(method, url, None, **kw)
        except Exception:
            if not self.proxy:
                raise
            return self._do(method, url, self.proxy, **kw)


def _fetch_raw(net, title):
    """wikitext статьи или None (нет такой). Перенаправление — один переход."""
    for _ in range(2):
        r = net.req("GET", RAW, params={"title": title, "action": "raw"})
        if r.status_code == 404:
            return None, title
        r.raise_for_status()
        text = r.text
        m = re.match(r"\s*#(?:перенаправление|redirect)\s*\[\[([^\]|#]+)", text, re.I)
        if not m:
            return text, title
        title = m.group(1).strip()
    return None, title


def _opensearch(net, word):
    """Точное совпадение без учёта регистра и е/ё: «Обсессия», «ёмкость» по «емкость»."""
    r = net.req("GET", API, params={"action": "opensearch", "search": word, "namespace": 0, "limit": 10,
                                    "format": "json"})
    if r.status_code != 200:
        return None
    try:
        titles = r.json()[1]
    except Exception:
        return None
    norm = lambda s: s.lower().replace("ё", "е").strip()
    for t in titles:
        if norm(t) == norm(word):
            return t
    return None


def _speller(net, word):
    """Варианты Яндекс.Спеллера для опечатки или []."""
    try:
        r = net.req("GET", SPELLER, params={"text": word, "lang": "ru", "options": 0})
        if r.status_code != 200:
            return []
        out = []
        for e in r.json() or []:
            out += [str(x) for x in (e.get("s") or [])]
        return out[:3]
    except Exception:
        return []


def _expand(net, title, texts):
    """Развернуть шаблоны силами Викисловаря. None — не вышло (тогда разбираем сами)."""
    if not texts:
        return []
    try:
        r = net.req("POST", API, data={"action": "expandtemplates", "title": title, "text": SEP.join(texts),
                                       "prop": "wikitext", "format": "json", "formatversion": "2"})
        if r.status_code != 200:
            return None
        parts = r.json()["expandtemplates"]["wikitext"].split(SEP.strip("\n"))
        parts = [p.strip("\n") for p in parts]
        return parts if len(parts) == len(texts) else None
    except Exception:
        return None


# ── разбор wikitext ───────────────────────────────────────────────────────────

def _split_params(inner):
    """Параметры шаблона по | на нулевой глубине (внутри [[…]] и {{…}} не режем)."""
    parts, buf, d_curly, d_sq, i = [], [], 0, 0, 0
    while i < len(inner):
        two = inner[i:i + 2]
        if two == "{{":
            d_curly += 1; buf.append(two); i += 2; continue
        if two == "}}" and d_curly:
            d_curly -= 1; buf.append(two); i += 2; continue
        if two == "[[":
            d_sq += 1; buf.append(two); i += 2; continue
        if two == "]]" and d_sq:
            d_sq -= 1; buf.append(two); i += 2; continue
        if inner[i] == "|" and not d_curly and not d_sq:
            parts.append("".join(buf)); buf = []; i += 1; continue
        buf.append(inner[i]); i += 1
    parts.append("".join(buf))
    return parts


def _templates(text):
    """[(start, end, name, positional[], named{})] — шаблоны верхнего уровня."""
    out, i, n = [], 0, len(text)
    while i < n:
        j = text.find("{{", i)
        if j < 0:
            break
        depth, k = 0, j
        while k < n:
            if text.startswith("{{", k):
                depth += 1; k += 2; continue
            if text.startswith("}}", k):
                depth -= 1; k += 2
                if depth == 0:
                    break
                continue
            k += 1
        if depth:                                  # не закрыт — дальше не разбираем
            break
        parts = _split_params(text[j + 2:k - 2])
        name = parts[0].strip()
        pos, named = [], {}
        for p in parts[1:]:
            m = None if name == "=" else re.match(r"\s*([^=|{}\[\]<>\n]{1,40}?)\s*=(.*)$", p, re.S)
            if m and m.group(1).strip().isdigit():
                ix = int(m.group(1)) - 1                     # {{пример|1=текст}}
                while len(pos) < ix:
                    pos.append("")
                pos.insert(ix, m.group(2))
            elif m:
                named[m.group(1).strip()] = m.group(2)
            else:
                pos.append(p)
        out.append((j, k, name, pos, named))
        i = k
    return out


def _cut_templates(text, names):
    """Убрать шаблоны с этими именами, вернуть (текст, [вырезанные])."""
    got, res, last = [], [], 0
    for s, e, name, pos, named in _templates(text):
        if name.lower() in names:
            res.append(text[last:s]); last = e
            got.append((name.lower(), pos, named))
    res.append(text[last:])
    return "".join(res), got


_LOCAL = {"=": "то же, что {0}", "действие": "действие по значению гл. {0}", "свойство": "свойство по значению прил. {0}",
          "состояние": "состояние по значению гл. {0}", "результат": "результат действия по значению гл. {0}",
          "отн.": "связанный, соотносящийся по значению с существительным {0}", "наречие": "наречие к {0}",
          "итп": "и т. п.", "итд": "и т. д.", "и т. п.": "и т. п.", "и т. д.": "и т. д."}
_KEEP_ARG = {"выдел", "курсив", "w", "l", "lang", "nobr", "nowrap", "comment", "помета", "помета.", "comment-ru"}
_DROP = {"пример", "семантика", "ref", "нужен перевод", "?", "??", "-", "этим", "морфо", "нужно значение",
         "значение?", "categorize", "anchor", "якорь"}


def _render_local(text):
    """Свой разбор шаблонов, если Викисловарь не развернул их сам."""
    out, last = [], 0
    for s, e, name, pos, named in _templates(text):
        out.append(text[last:s]); last = e
        n = name.lower()
        args = [p for p in pos if p.strip() not in _LANG]
        a0 = _render_local(args[0]).strip() if args else ""
        if n in _DROP:
            continue
        if n in _LOCAL:
            out.append(_LOCAL[n].format(a0) if "{0}" in _LOCAL[n] else _LOCAL[n])
        elif n in _KEEP_ARG:
            out.append(_render_local(args[-1] if n == "w" and len(args) > 1 else (args[0] if args else "")))
        elif name.endswith("."):
            out.append(name + (" к " + a0 if a0 else ""))
        # прочие неизвестные — опускаем (лучше короче, чем с мусором)
    out.append(text[last:])
    return "".join(out)


def clean(text):
    """wikitext/развёрнутый текст → чистая строка."""
    t = re.sub(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", "", text or "", flags=re.S | re.I)
    t = re.sub(r"<!--.*?-->", "", t, flags=re.S)
    t = re.sub(r"\[\[(?:Категория|Category|Файл|File|Изображение):[^\]]*\]\]", "", t, flags=re.I)
    t = re.sub(r"\[\[[^\]|]*\|([^\]]*)\]\]", r"\1", t)
    t = re.sub(r"\[\[([^\]]*)\]\]", r"\1", t)
    t = re.sub(r"\[https?://\S+\s+([^\]]+)\]", r"\1", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = t.replace("'''", "").replace("''", "")
    t = re.sub(r"\{\{[^{}]*\}\}", "", t)                 # то, что не развернулось
    t = html.unescape(t).replace(" ", " ").replace("́", "")
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\s+([,.;:!?)])", r"\1", t).replace("( ", "(")
    t = re.sub(r"^[\s,.;:—-]+|[\s,;:—-]+$", "", t)
    return t


def _links(text):
    """Слова из строки синонимов: [[a]], [[b|c]], простые «a, b»."""
    words = [m.group(2) or m.group(1) for m in re.finditer(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]", text or "")]
    if not words:
        words = [w for w in re.split(r"[,;]", clean(text or ""))]
    out = []
    for w in words:
        w = clean(w)
        if w and w not in ("-", "—", "?") and w not in out:
            out.append(w)
    return out


def _example(pos, named):
    """{{пример|текст|автор|название|…|год}} → (текст_wikitext, подпись)."""
    txt = (pos[0] if pos else named.get("текст", "")).strip()
    if not clean(txt):
        return None
    author = clean(pos[1] if len(pos) > 1 else named.get("автор", ""))
    title = clean(pos[2] if len(pos) > 2 else named.get("название", ""))
    year = clean(named.get("год", "") or (pos[5] if len(pos) > 5 else ""))
    sig = ", ".join(x for x in (author, f"«{title}»" if title else "", year if re.fullmatch(r"\d{3,4}(–\d{2,4})?", year or "") else "") if x)
    return txt, sig


def _sections(block):
    """Заголовки уровня 3–4 внутри блока: {«Значение»: текст, …}."""
    out, cur, buf = {}, None, []
    for line in block.split("\n"):
        m = re.match(r"^(={2,5})\s*(.*?)\s*\1\s*$", line)
        if m:
            if cur is not None:
                out.setdefault(cur, "\n".join(buf))
            cur, buf = clean(m.group(2)).lower(), []
        else:
            buf.append(line)
    if cur is not None:
        out.setdefault(cur, "\n".join(buf))
    return out


def _ru_part(wikitext):
    """Русская часть статьи (между «= {{-ru-}} =» и следующим языком)."""
    m = re.search(r"^=\s*\{\{-ru-\}\}\s*=\s*$", wikitext, re.M)
    if not m:
        return None
    rest = wikitext[m.end():]
    n = re.search(r"^=\s*\{\{-[\w-]+-\}\}\s*=\s*$", rest, re.M)
    return rest[:n.start()] if n else rest


def _homonym_blocks(ru):
    """Омонимы: «== {{заголовок|I}} ==» / «== {{з|II}} ==» → [(метка, текст)]."""
    parts = re.split(r"^==\s*\{\{(?:заголовок|з)\|([^}|]*)[^}]*\}\}\s*==\s*$", ru, flags=re.M)
    if len(parts) == 1:
        return [("", ru)]
    blocks = [(clean(parts[i]), parts[i + 1]) for i in range(1, len(parts) - 1, 2)]
    return blocks if len(blocks) > 1 else [("", blocks[0][1])]


def parse(wikitext):
    """Значения русской части: [{hom, raw, labels_raw, examples[(wt, sig)], synonyms[]}] (raw — ещё с шаблонами)."""
    ru = _ru_part(wikitext or "")
    if ru is None:
        return []
    senses = []
    for hom, block in _homonym_blocks(ru):
        sec = _sections(block)
        body = sec.get("значение") or sec.get("значения") or ""
        # многострочные шаблоны ({{значение\n|определение=…\n}}) — в одну строку, чтобы разбирать построчно
        flat, last = [], 0
        for st, en, *_ in _templates(body):
            flat.append(body[last:st]); flat.append(body[st:en].replace("\n", " ")); last = en
        flat.append(body[last:])
        body = "".join(flat)
        syn_lines = [ln for ln in (sec.get("синонимы") or "").split("\n") if ln.startswith("#")]
        idx = 0
        for line in body.split("\n"):
            m = re.match(r"^(#+)(?![:*])\s*(.*)$", line)
            if m:
                depth, text = len(m.group(1)), m.group(2)
            elif re.match(r"\s*\{\{\s*значение\s*\|", line):
                depth, text = 1, line.strip()
            else:
                continue
            s = {"hom": hom, "sub": depth > 1, "raw": "", "labels_raw": "", "examples": [], "synonyms": []}
            text, got = _cut_templates(text, {"пример", "семантика", "значение"})
            for name, pos, named in got:
                if name == "пример":
                    ex = _example(pos, named)
                    if ex:
                        s["examples"].append(ex)
                elif name == "семантика":
                    s["synonyms"] += _links(named.get("синонимы", ""))
                elif name == "значение":
                    s["raw"] = named.get("определение", "")
                    s["labels_raw"] = named.get("пометы", "")
                    for _, ppos, pnamed in [(n_, p_, d_) for _, _, n_, p_, d_ in _templates(named.get("примеры", "")) if n_.lower() == "пример"]:
                        ex = _example(ppos, pnamed)
                        if ex:
                            s["examples"].append(ex)
                    s["synonyms"] += _links(named.get("синонимы", ""))
            if not s["raw"]:
                s["raw"] = text
            if not clean(_render_local(s["raw"])) and not s["labels_raw"]:
                continue                                  # пустое «#» или {{Нужно значение}}
            if depth == 1:
                if idx < len(syn_lines):
                    s["synonyms"] += _links(re.sub(r"^#+\s*", "", syn_lines[idx]))
                idx += 1
            s["synonyms"] = list(dict.fromkeys(s["synonyms"]))
            senses.append(s)
    return senses


def _finish(net, title, senses):
    """Развернуть шаблоны (одним запросом) и собрать чистые значения."""
    texts = []
    for s in senses:
        texts.append(s["raw"])
        texts.append(s["labels_raw"])
        for wt, _ in s["examples"][:1]:
            texts.append(wt)
    exp = _expand(net, title, texts) if net else None
    it = iter(exp) if exp is not None else None
    out = []
    for s in senses:
        def take(raw):
            v = next(it) if it is not None else _render_local(raw)
            return clean(v)
        gloss, labels = take(s["raw"]), take(s["labels_raw"])
        ex = None
        if s["examples"]:
            ex = take(s["examples"][0][0])
        # пометы, развёрнутые внутри текста («разг. …»), оставляем как в словаре; отдельные — впереди
        text = (labels + " " + gloss).strip() if labels else gloss
        if not text:
            continue
        out.append({"text": text, "hom": s["hom"], "sub": s["sub"], "example": ex or "",
                    "example_src": s["examples"][0][1] if ex and s["examples"] else "", "synonyms": s["synonyms"][:8]})
    return out


def lookup(word, proxy=None, timeout=8.0, net=None):
    """Значения слова из Викисловаря.
    → {found: True, word, query, corrected, url, source, senses[{text, hom, sub, example, example_src, synonyms}]}
    → {found: False, query, suggestions[]} — в словаре нет (suggestions — варианты Спеллера)."""
    net = net or _Net(proxy, timeout)
    q = " ".join(str(word or "").split())
    tried, sugg = [], []

    def attempt(w):
        for t in dict.fromkeys([w, w.lower()]):
            if not t or t in tried:
                continue
            tried.append(t)
            raw, title = _fetch_raw(net, t)
            if raw is None:
                continue
            senses = parse(raw)
            if senses:
                return title, senses
        return None

    got = attempt(q)
    if not got:
        alt = _opensearch(net, q)
        if alt:
            got = attempt(alt)
    corrected = False
    if not got:
        sugg = _speller(net, q)
        for s in sugg:
            got = attempt(s) or (attempt(_opensearch(net, s) or "") if s else None)
            if got:
                corrected = True
                break
    if not got:
        return {"found": False, "query": q, "suggestions": sugg}
    title, senses = got
    return {"found": True, "word": title, "query": q, "corrected": corrected and title.lower() != q.lower(),
            "url": PAGE + quote(title.replace(" ", "_")), "source": "Викисловарь",
            "senses": _finish(net, title, senses)}


def entry_fields(res):
    """Поля записи словаря (words.json) из результата lookup: старые поля + senses/source/url."""
    allsenses = res.get("senses") or []
    top_total = sum(1 for s in allsenses if not s["sub"])
    senses, n = [], 0
    for s in allsenses:                                  # «идти» — 30+ значений: в запись — первые 12
        if not s["sub"]:
            n += 1
        if n > MAX_SENSES:
            break
        senses.append(s)
    homs = len({s["hom"] for s in senses if s["hom"]}) > 1
    per_hom = {}
    for s in senses:
        if not s["sub"]:
            per_hom[s["hom"]] = per_hom.get(s["hom"], 0) + 1
    lines, n, shown, last = [], 0, 0, None
    for s in senses:
        if s["sub"]:
            lines.append("   • " + s["text"])
            continue
        if s["hom"] != last:                         # у омонимов (I, II) нумерация своя, как в словарях
            n, last = 0, s["hom"]
            head = (s["hom"] + " ") if homs and s["hom"] else ""
        else:
            head = ("   " if homs else "")
        n += 1
        shown += 1
        lines.append(head + (f"{n}) " if per_hom[s["hom"]] > 1 else "") + s["text"])
    if top_total > shown:
        lines.append(f"… ещё значений: {top_total - shown} — в словаре")
    ex = next((s for s in senses if s["example"]), None)
    syn = []
    for s in senses:
        for w in s["synonyms"]:
            if w not in syn:
                syn.append(w)
    return {"definition": "\n".join(lines), "example": ex["example"] if ex else "",
            "example_src": ex["example_src"] if ex else "", "synonyms": syn[:8], "senses": senses,
            "source": res.get("source", "Викисловарь"), "url": res.get("url", "")}
