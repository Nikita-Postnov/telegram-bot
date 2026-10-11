"""
watch_core.py — слежение за страницей или ценой (ТОЛЬКО stdlib).

Общий для бота (watch_addon.py: проверки по расписанию и рассылка) и dashboard
(MiniApp: создание с предпросмотром, «проверить сейчас»). Нельзя импортировать
PTB, config и прочий код бота.

Режимы:
  price    — число со страницы (JSON-LD → meta → microdata → CSS-селектор)
  selector — текст элемента по CSS-селектору
  page     — видимый текст страницы целиком (хэш + короткий diff)

Безопасность (SSRF): только http/https; адрес резолвится заранее и проверяется
(никаких 127.0.0.1, 10.x, 192.168.x, link-local и т.п.); соединение идёт ровно
на проверенный IP (защита от DNS-rebinding); каждый редирект проверяется заново.
"""
from __future__ import annotations

import difflib
import gzip
import hashlib
import html as _html
import http.client
import ipaddress
import json
import re
import socket
import sqlite3
import ssl
import threading
import time
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlsplit

DB_PATH: Path = Path("/root/telegram_bot/Data/reminders.db")

MAX_PER_USER = 20
INTERVALS = (30, 60, 180, 360, 720, 1440)      # минуты
DEFAULT_INTERVAL = 180
MAX_BYTES = 2 * 1024 * 1024
TIMEOUT = 15
MAX_REDIRECTS = 5
FAILS_WARN = 3
FAILS_PAUSE = 10
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
ALLOW_PRIVATE = False      # только для тестов (локальный http-сервер)

_lock = threading.Lock()


class FetchError(Exception):
    pass


# ─────────────────────────────────────────────
#  Безопасное скачивание
# ─────────────────────────────────────────────

def _check_ip(ip: str) -> None:
    a = ipaddress.ip_address(ip)
    if ALLOW_PRIVATE:
        return
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    # разрешены только публичные адреса: это отсекает и приватные сети, и loopback,
    # и link-local (169.254 — метаданные облака), и CGNAT 100.64/10 (Tailscale), и multicast
    if not a.is_global or a.is_multicast:
        raise FetchError("адрес во внутренней сети — запрещено")


def validate_url(url: str) -> tuple[str, str, int, str]:
    """→ (scheme, host, port, ip). Бросает FetchError, если адрес нельзя открывать."""
    u = urlsplit((url or "").strip())
    if u.scheme not in ("http", "https"):
        raise FetchError("нужна ссылка http:// или https://")
    host = (u.hostname or "").strip(".").lower()
    if not host:
        raise FetchError("в ссылке нет адреса сайта")
    if u.username or u.password:
        raise FetchError("ссылки с логином/паролем не поддерживаются")
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise FetchError("сайт не найден (DNS)")
    ips = []
    for fam, *_rest, sa in infos:
        ips.append(sa[0])
    if not ips:
        raise FetchError("сайт не найден (DNS)")
    for ip in ips:                      # все адреса должны быть внешними
        _check_ip(ip)
    return u.scheme, host, port, ips[0]


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, port, ip, **kw):
        super().__init__(host, port, **kw)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, ip, **kw):
        super().__init__(host, port, context=ssl.create_default_context(), **kw)
        self._ip = ip

    def connect(self):
        raw = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def fetch(url: str) -> tuple[str, str]:
    """→ (итоговый url, html). Ограничения: 2 МБ, 15 с, 5 редиректов, проверка каждого адреса."""
    for _ in range(MAX_REDIRECTS + 1):
        scheme, host, port, ip = validate_url(url)
        u = urlsplit(url)
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
        cls = _PinnedHTTPS if scheme == "https" else _PinnedHTTP
        conn = cls(host, port, ip, timeout=TIMEOUT)
        try:
            conn.request("GET", path, headers={
                "User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "Accept-Language": "ru,en;q=0.8", "Accept-Encoding": "gzip, deflate"})
            r = conn.getresponse()
            if r.status in (301, 302, 303, 307, 308):
                loc = r.getheader("Location")
                if not loc:
                    raise FetchError(f"редирект без адреса ({r.status})")
                url = urljoin(url, loc)
                continue
            if r.status >= 400:
                raise FetchError(f"сайт ответил {r.status}")
            body = r.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                body = body[:MAX_BYTES]
            enc = (r.getheader("Content-Encoding") or "").lower()
            try:
                if enc == "gzip":
                    body = gzip.decompress(body)
                elif enc == "deflate":
                    body = zlib.decompress(body)
            except Exception:
                pass
            ctype = r.getheader("Content-Type") or ""
            m = re.search(r"charset=([\w-]+)", ctype, re.I) or \
                re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', body[:4096], re.I)
            cs = m.group(1) if m else "utf-8"
            cs = cs.decode() if isinstance(cs, bytes) else cs
            try:
                return url, body.decode(cs, "replace")
            except LookupError:
                return url, body.decode("utf-8", "replace")
        except FetchError:
            raise
        except (socket.timeout, TimeoutError):
            raise FetchError("сайт не ответил за 15 с")
        except ssl.SSLError as e:
            raise FetchError("ошибка TLS: " + type(e).__name__)
        except OSError as e:
            raise FetchError("не удалось подключиться: " + type(e).__name__)
        except http.client.HTTPException as e:
            raise FetchError("ошибка HTTP: " + type(e).__name__)
        finally:
            conn.close()
    raise FetchError("слишком много редиректов")


# ─────────────────────────────────────────────
#  Разбор HTML
# ─────────────────────────────────────────────

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
         "param", "source", "track", "wbr"}


class _Node:
    __slots__ = ("tag", "attrs", "parent", "children", "text")

    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.children, self.text = [], []

    def all_text(self) -> str:
        out = list(self.text)
        for ch in self.children:
            out.append(ch.all_text())
        return " ".join(t for t in out if t)


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root", {}, None)
        self.cur = self.root
        self.jsonld, self.title = [], ""
        self._skip = 0
        self._ld = None
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag in ("script", "style", "noscript", "template"):
            if tag == "script" and "ld+json" in a.get("type", "").lower():
                self._ld = []
            else:
                self._skip += 1
            return
        if tag == "title":
            self._in_title = True
        n = _Node(tag, a, self.cur)
        self.cur.children.append(n)
        if tag not in _VOID:
            self.cur = n

    def handle_startendtag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        self.cur.children.append(_Node(tag, a, self.cur))

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template"):
            if self._ld is not None and tag == "script":
                self.jsonld.append("".join(self._ld))
                self._ld = None
            elif self._skip:
                self._skip -= 1
            return
        if tag == "title":
            self._in_title = False
        n = self.cur
        while n is not self.root and n.tag != tag:
            n = n.parent
        if n is not self.root:
            self.cur = n.parent

    def handle_data(self, data):
        if self._ld is not None:
            self._ld.append(data)
            return
        if self._skip:
            return
        if self._in_title:
            self.title += data
        t = " ".join(data.split())
        if t:
            self.cur.text.append(t)


def parse(html: str) -> _Tree:
    t = _Tree()
    try:
        t.feed(html)
        t.close()
    except Exception:
        pass
    return t


def _walk(n):
    for ch in n.children:
        yield ch
        yield from _walk(ch)


_SIMPLE = re.compile(r"^([a-zA-Z][\w-]*)?((?:[#.][\w-]+|\[[\w-]+(?:[*^$]?=[\"']?[^\]\"']*[\"']?)?\])*)$")


def _match_simple(n: _Node, sel: str) -> bool:
    m = _SIMPLE.match(sel)
    if not m:
        raise ValueError(f"селектор не поддерживается: {sel}")
    tag, rest = m.group(1), m.group(2)
    if tag and n.tag != tag.lower():
        return False
    for part in re.findall(r"#[\w-]+|\.[\w-]+|\[[^\]]+\]", rest):
        if part[0] == "#":
            if n.attrs.get("id") != part[1:]:
                return False
        elif part[0] == ".":
            if part[1:] not in n.attrs.get("class", "").split():
                return False
        else:
            mm = re.match(r"\[([\w-]+)(?:([*^$]?=)[\"']?([^\"']*)[\"']?)?\]", part)
            k, op, v = mm.group(1).lower(), mm.group(2), mm.group(3)
            if k not in n.attrs:
                return False
            av = n.attrs[k]
            if op == "=" and av != v or op == "*=" and v not in av \
                    or op == "^=" and not av.startswith(v) or op == "$=" and not av.endswith(v):
                return False
    return True


def select(tree: _Tree, selector: str) -> list[_Node]:
    """Подмножество CSS: tag, #id, .class, [attr], [attr=v|*=|^=|$=], потомки через пробел, '>'."""
    sel = " ".join((selector or "").replace(">", " > ").split())
    if not sel or len(sel) > 200:
        raise ValueError("пустой или слишком длинный селектор")
    parts = sel.split(" ")
    out = []
    for n in _walk(tree.root):
        if not _match_simple(n, parts[-1]):
            continue
        i, cur, child_only, ok = len(parts) - 2, n.parent, False, True
        while i >= 0 and ok:
            if parts[i] == ">":
                child_only, i = True, i - 1
                continue
            found = False
            while cur is not None and cur is not tree.root:
                if _match_simple(cur, parts[i]):
                    found = True
                    break
                if child_only:
                    break
                cur = cur.parent
            if not found:
                ok = False
            else:
                cur, i, child_only = cur.parent, i - 1, False
        if ok:
            out.append(n)
    return out


_NUM = re.compile(r"\d[\d\s  '.,]*")


def parse_price(s) -> Optional[float]:
    """«12 990 ₽», «1 299,50», «12,990.00», «от 4 590 руб.», 3990 → число."""
    if isinstance(s, (int, float)):
        return float(s) if s > 0 else None
    s = str(s or "")
    m = _NUM.search(s)
    if not m:
        return None
    t = re.sub(r"[\s  ']", "", m.group(0)).rstrip(".,")
    if "," in t and "." in t:
        t = t.replace(",", "") if t.rfind(".") > t.rfind(",") else t.replace(".", "").replace(",", ".")
    elif "," in t:
        head, _, tail = t.rpartition(",")
        t = t.replace(",", ".") if len(tail) in (1, 2) and t.count(",") == 1 else t.replace(",", "")
    elif t.count(".") > 1 or (t.count(".") == 1 and len(t.rpartition(".")[2]) == 3):
        t = t.replace(".", "")
    try:
        v = float(t)
    except ValueError:
        return None
    return v if 0 < v < 1e10 else None


def _jsonld_prices(blobs: list[str]) -> list[tuple[float, str]]:
    out = []

    def visit(o):
        if isinstance(o, dict):
            t = o.get("@type")
            types = t if isinstance(t, list) else [t]
            if any(x in ("Offer", "AggregateOffer") for x in types):
                for k in ("price", "lowPrice"):
                    v = parse_price(o.get(k)) if o.get(k) not in (None, "") else None
                    if v:
                        out.append((v, str(o.get("priceCurrency") or "")))
                        break
            for v in o.values():
                visit(v)
        elif isinstance(o, list):
            for v in o:
                visit(v)
    for b in blobs:
        try:
            visit(json.loads(b.strip()))
        except Exception:
            continue
    return out


def extract_price(tree: _Tree, selector: str = "") -> tuple[Optional[float], str, str]:
    """→ (цена, валюта, откуда). Порядок: селектор → JSON-LD → meta → microdata."""
    if selector:
        for n in select(tree, selector):
            v = parse_price(n.attrs.get("content") or n.all_text())
            if v:
                return v, "", "селектор"
    ld = _jsonld_prices(tree.jsonld)
    if ld:
        return ld[0][0], ld[0][1], "JSON-LD"
    cur = ""
    for n in _walk(tree.root):
        if n.tag == "meta":
            key = (n.attrs.get("property") or n.attrs.get("name") or n.attrs.get("itemprop") or "").lower()
            if key in ("product:price:currency", "og:price:currency", "pricecurrency"):
                cur = n.attrs.get("content", "")
    for n in _walk(tree.root):
        if n.tag == "meta":
            key = (n.attrs.get("property") or n.attrs.get("name") or "").lower()
            if key in ("product:price:amount", "og:price:amount", "twitter:data1"):
                v = parse_price(n.attrs.get("content"))
                if v:
                    return v, cur, "meta"
    for n in _walk(tree.root):
        if n.attrs.get("itemprop") == "price":
            v = parse_price(n.attrs.get("content") or n.all_text())
            if v:
                return v, cur, "microdata"
    return None, "", ""


def page_text(tree: _Tree) -> str:
    lines = []

    def visit(n, depth=0):
        if n.text:
            lines.append(" ".join(n.text))
        for ch in n.children:
            visit(ch, depth + 1)
    body = next((n for n in _walk(tree.root) if n.tag == "body"), tree.root)
    visit(body)
    return "\n".join(l for l in lines if l.strip())


def short_diff(old: str, new: str, limit: int = 4) -> str:
    out = []
    for l in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0):
        if l.startswith(("+++", "---", "@@")):
            continue
        if l[:1] in "+-" and l[1:].strip():
            out.append(("➕ " if l[0] == "+" else "➖ ") + l[1:].strip()[:120])
        if len(out) >= limit:
            break
    return "\n".join(out)


# ─────────────────────────────────────────────
#  Снимок страницы
# ─────────────────────────────────────────────

# Магазины, где на странице без цены товара полно чужих цен (похожие товары, реклама), а подборки
# меняются постоянно: слежение за текстом там даёт ложные «изменилось». Берём только цену товара
# из JSON-LD (Product → Offer), а без неё — понятная ошибка.
_PRICE_ONLY_HOSTS = ("market.yandex.ru",)
NO_OFFER_MSG = ("у товара сейчас нет предложений — открой карточку у продавца (где есть «В корзину») "
                "и вставь ссылку оттуда")


def _price_only(host: str) -> bool:
    host = (host or "").lower()
    return any(host == d or host.endswith("." + d) for d in _PRICE_ONLY_HOSTS)


def snapshot(url: str, mode: str = "auto", selector: str = "") -> dict:
    """Скачать и разобрать. mode=auto: есть цена → price, иначе selector/page."""
    final, html = fetch(url)
    tree = parse(html)
    title = " ".join(_html.unescape(tree.title).split())[:120] or urlsplit(final).hostname
    strict = _price_only(urlsplit(final).hostname) and not selector
    if mode in ("auto", "price"):
        v, cur, src = extract_price(tree, selector)
        if strict and src != "JSON-LD":
            v = None                                  # meta/microdata там бывают от соседних товаров
        if v is None and strict:
            raise FetchError(NO_OFFER_MSG)
        if v is not None:
            return {"mode": "price", "title": title, "value": _fmt_num(v), "num": v,
                    "currency": cur, "source": src, "hash": _h(str(v))}
        if mode == "price":
            raise FetchError("цену на странице найти не удалось — попробуй CSS-селектор или режим «страница»")
    if selector and mode in ("auto", "selector"):
        nodes = select(tree, selector)
        if not nodes:
            raise FetchError("по селектору ничего не нашлось")
        txt = " ".join(n.all_text() for n in nodes)[:2000]
        return {"mode": "selector", "title": title, "value": txt[:300], "num": parse_price(txt),
                "text": txt, "hash": _h(txt)}
    txt = page_text(tree)[:200_000]
    return {"mode": "page", "title": title, "value": f"{len(txt)} символов текста",
            "num": None, "text": txt, "hash": _h(txt)}


def _h(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()


def _fmt_num(v: float) -> str:
    s = f"{v:,.2f}".replace(",", " ").replace(".00", "")
    return s


# ─────────────────────────────────────────────
#  Хранилище
# ─────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS watchers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid INTEGER NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL,
    selector TEXT NOT NULL DEFAULT '',
    op TEXT NOT NULL DEFAULT '',
    threshold REAL,
    interval_min INTEGER NOT NULL DEFAULT 180,
    currency TEXT NOT NULL DEFAULT '',
    last_value TEXT NOT NULL DEFAULT '',
    last_num REAL,
    last_hash TEXT NOT NULL DEFAULT '',
    last_text TEXT NOT NULL DEFAULT '',
    last_check REAL NOT NULL DEFAULT 0,
    last_change REAL,
    last_error TEXT NOT NULL DEFAULT '',
    fail_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_watchers_uid ON watchers(uid);
CREATE TABLE IF NOT EXISTS watch_history (
    watcher_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    value REAL
);
CREATE INDEX IF NOT EXISTS idx_watch_hist ON watch_history(watcher_id, ts);
CREATE TABLE IF NOT EXISTS watch_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watcher_id INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    text TEXT NOT NULL,
    ts REAL NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0
);
"""


def _connect():
    c = sqlite3.connect(str(DB_PATH), timeout=10)
    c.execute("PRAGMA busy_timeout=10000;")
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with _lock, _connect() as c:
        c.executescript(_SCHEMA)
        # Both the bot and dashboard can start against an existing database.
        # Serialize migration across processes before inspecting its columns.
        c.execute("BEGIN IMMEDIATE")
        columns = {r[1] for r in c.execute("PRAGMA table_info(watchers)")}
        for name, ddl in (("provider", "TEXT NOT NULL DEFAULT 'http'"),
                          ("price_kind", "TEXT NOT NULL DEFAULT 'regular'"),
                          ("browser_requested_at", "REAL NOT NULL DEFAULT 0")):
            if name not in columns:
                c.execute(f"ALTER TABLE watchers ADD COLUMN {name} {ddl}")


def _pub(r) -> dict:
    d = dict(r)
    d.pop("last_text", None)
    return d


def parse_condition(s: str) -> tuple[str, Optional[float]]:
    """«< 5000», «ниже 5000», «дешевле 5 000», «> 100» → (op, threshold)."""
    s = (s or "").strip().lower()
    if not s:
        return "", None
    m = re.match(r"^(<=|>=|<|>|дешевле|дороже|меньше|больше|ниже|выше|до|от)(?![а-яё])\s*(.+)$", s)
    if not m:
        raise ValueError("условие: «< 5000» или «> 100»")
    op = "<" if m.group(1) in ("<", "<=", "ниже", "дешевле", "меньше", "до") else ">"
    v = parse_price(m.group(2))
    if v is None:
        raise ValueError("в условии нет числа")
    return op, v


def create(uid: int, url: str, snap: dict, op: str = "", threshold=None,
           interval_min: int = DEFAULT_INTERVAL, selector: str = "") -> int:
    if interval_min not in INTERVALS:
        raise ValueError("интервал: " + ", ".join(map(str, INTERVALS)) + " мин")
    if op and snap["mode"] != "price":
        raise ValueError("условие по цене — только когда цена найдена")
    now = time.time()
    with _lock, _connect() as c:
        n = c.execute("SELECT COUNT(*) FROM watchers WHERE uid=?", (uid,)).fetchone()[0]
        if n >= MAX_PER_USER:
            raise ValueError(f"не больше {MAX_PER_USER} сторожей")
        if c.execute("SELECT 1 FROM watchers WHERE uid=? AND url=? AND selector=?",
                     (uid, url, selector or "")).fetchone():
            raise ValueError("за этой страницей уже следишь")
        wid = c.execute(
            "INSERT INTO watchers(uid,url,title,mode,selector,op,threshold,interval_min,currency,"
            "last_value,last_num,last_hash,last_text,last_check,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, url, snap["title"], snap["mode"], selector or "", op or "", threshold,
             interval_min, snap.get("currency", ""), snap["value"], snap.get("num"), snap["hash"],
             snap.get("text", "")[:200_000], now, now)).lastrowid
        if snap.get("num") is not None and snap["mode"] == "price":
            c.execute("INSERT INTO watch_history VALUES(?,?,?)", (wid, now, snap["num"]))
        return wid


def get(uid: int, wid: int) -> Optional[dict]:
    with _lock, _connect() as c:
        r = c.execute("SELECT * FROM watchers WHERE id=? AND uid=?", (wid, uid)).fetchone()
    return _pub(r) if r else None


def list_for(uid: int) -> list[dict]:
    with _lock, _connect() as c:
        rows = c.execute("SELECT * FROM watchers WHERE uid=? ORDER BY status='paused', created_at",
                         (uid,)).fetchall()
        out = []
        for r in rows:
            d = _pub(r)
            d["history"] = [h[0] for h in c.execute(
                "SELECT value FROM watch_history WHERE watcher_id=? ORDER BY ts DESC LIMIT 30",
                (r["id"],)).fetchall()][::-1]
            out.append(d)
    return out


def update(uid: int, wid: int, **f) -> bool:
    allowed = {"status", "interval_min", "op", "threshold"}
    f = {k: v for k, v in f.items() if k in allowed}
    if "interval_min" in f and f["interval_min"] not in INTERVALS:
        raise ValueError("недопустимый интервал")
    if "status" in f and f["status"] not in ("active", "paused"):
        raise ValueError("недопустимый статус")
    if not f:
        return False
    if f.get("status") == "active":
        f["fail_count"] = 0
        allowed.add("fail_count")
    sets = ",".join(f"{k}=?" for k in f)
    with _lock, _connect() as c:
        return c.execute(f"UPDATE watchers SET {sets} WHERE id=? AND uid=?",
                         (*f.values(), wid, uid)).rowcount == 1


def delete(uid: int, wid: int) -> bool:
    with _lock, _connect() as c:
        ok = c.execute("DELETE FROM watchers WHERE id=? AND uid=?", (wid, uid)).rowcount == 1
        if ok:
            c.execute("DELETE FROM watch_history WHERE watcher_id=?", (wid,))
            c.execute("DELETE FROM watch_events WHERE watcher_id=?", (wid,))
        return ok


def due(now: Optional[float] = None) -> list[dict]:
    now = now or time.time()
    with _lock, _connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT id, uid FROM watchers WHERE status='active' AND provider='http' AND last_check + interval_min*60 <= ? "
            "ORDER BY last_check LIMIT 20", (now,)).fetchall()]


# ─────────────────────────────────────────────
#  Проверка и решение «писать или нет»
# ─────────────────────────────────────────────

def _cond(op, thr, v) -> bool:
    if not op or v is None or thr is None:
        return True
    return v < thr if op == "<" else v > thr


def decide(w: dict, snap: dict) -> Optional[str]:
    """Текст уведомления или None. Чистая функция — покрыта тестами."""
    name = w["title"] or urlsplit(w["url"]).hostname
    if snap["hash"] == w["last_hash"]:
        return None
    if w["mode"] == "price":
        old, new = w["last_num"], snap.get("num")
        if new is None:
            return None
        cur = (" " + w["currency"]) if w.get("currency") else ""
        if w["op"]:
            if not _cond(w["op"], w["threshold"], new):
                return None
            if old is not None and _cond(w["op"], w["threshold"], old) and new >= old and w["op"] == "<":
                return None                       # уже было ниже порога и не подешевело дальше
            if old is not None and _cond(w["op"], w["threshold"], old) and new <= old and w["op"] == ">":
                return None
        arrow = "📉" if old is not None and new < old else "📈"
        was = f" (было {_fmt_num(old)})" if old is not None else ""
        cond = f"\nУсловие: {'ниже' if w['op'] == '<' else 'выше'} {_fmt_num(w['threshold'])} ✓" if w["op"] else ""
        return f"{arrow} Цена: {name}\n{_fmt_num(new)}{cur}{was}{cond}\n{w['url']}"
    if w["mode"] == "selector":
        return f"👁 Изменилось: {name}\nБыло: {w['last_value'][:150]}\nСтало: {snap['value'][:150]}\n{w['url']}"
    d = short_diff(w.get("last_text", ""), snap.get("text", ""))
    return f"👁 Страница изменилась: {name}\n{d or '(изменения в тексте)'}\n{w['url']}"


def check(wid: int, now: Optional[float] = None) -> dict:
    """Проверить одного сторожа, записать результат и событие для рассылки."""
    now = now or time.time()
    with _lock, _connect() as c:
        r = c.execute("SELECT * FROM watchers WHERE id=?", (wid,)).fetchone()
    if not r:
        raise LookupError("нет такого сторожа")
    w = dict(r)
    if w.get("provider") == "browser":
        if w["status"] != "active":
            return {"ok": False, "error": "Слежение на паузе"}
        with _lock, _connect() as c:
            c.execute("UPDATE watchers SET browser_requested_at=? WHERE id=? AND status='active'",
                      (now, wid))
        return {"ok": True, "queued": True, "changed": False,
                "value": w["last_value"], "note": "Проверку выполнит подключённый браузер"}
    try:
        snap = snapshot(w["url"], w["mode"], w["selector"])
    except (FetchError, ValueError) as e:
        fails = w["fail_count"] + 1
        msg = None
        status = w["status"]
        if fails == FAILS_WARN:
            msg = f"⚠️ Не могу открыть: {w['title'] or w['url']}\n{e}\n{w['url']}"
        if fails >= FAILS_PAUSE:
            status = "paused"
            msg = f"⏸ Сторож на паузе — {FAILS_PAUSE} ошибок подряд: {w['title'] or w['url']}\n{e}"
        with _lock, _connect() as c:
            c.execute("UPDATE watchers SET fail_count=?, last_error=?, last_check=?, status=? WHERE id=?",
                      (fails, str(e)[:200], now, status, wid))
            if msg:
                c.execute("INSERT INTO watch_events(watcher_id,uid,text,ts) VALUES(?,?,?,?)",
                          (wid, w["uid"], msg, now))
        return {"ok": False, "error": str(e), "fail_count": fails}
    text = decide(w, snap)
    changed = snap["hash"] != w["last_hash"]
    with _lock, _connect() as c:
        c.execute("UPDATE watchers SET last_value=?, last_num=?, last_hash=?, last_text=?, last_check=?, "
                  "fail_count=0, last_error='', last_change=CASE WHEN ? THEN ? ELSE last_change END, "
                  "title=CASE WHEN title='' THEN ? ELSE title END WHERE id=?",
                  (snap["value"], snap.get("num"), snap["hash"], snap.get("text", "")[:200_000], now,
                   1 if changed else 0, now, snap["title"], wid))
        if w["mode"] == "price" and snap.get("num") is not None and changed:
            c.execute("INSERT INTO watch_history VALUES(?,?,?)", (wid, now, snap["num"]))
            c.execute("DELETE FROM watch_history WHERE watcher_id=? AND ts < ?", (wid, now - 365 * 86400))
        if text:
            c.execute("INSERT INTO watch_events(watcher_id,uid,text,ts) VALUES(?,?,?,?)",
                      (wid, w["uid"], text, now))
    return {"ok": True, "changed": changed, "notified": bool(text), "value": snap["value"]}


def take_events() -> list[dict]:
    with _lock, _connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, watcher_id, uid, text FROM watch_events WHERE sent=0 ORDER BY id LIMIT 50").fetchall()]
        if rows:
            c.executemany("UPDATE watch_events SET sent=1 WHERE id=?", [(r["id"],) for r in rows])
        c.execute("DELETE FROM watch_events WHERE sent=1 AND ts < ?", (time.time() - 30 * 86400,))
    return rows


def ago(ts: Optional[float], now: Optional[float] = None) -> str:
    if not ts:
        return "ещё не проверялось"
    s = int((now or time.time()) - ts)
    if s < 90:
        return "только что"
    if s < 3600:
        return f"{s // 60} мин назад"
    if s < 86400:
        return f"{s // 3600} ч назад"
    return f"{s // 86400} дн назад"


def interval_label(m: int) -> str:
    return f"{m} мин" if m < 60 else (f"{m // 60} ч" if m < 1440 else "раз в сутки")
