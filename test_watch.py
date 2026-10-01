"""
test_watch.py — слежение за страницей/ценой (watch_core + рендер watch_addon).

Без сети: разбор цен, CSS-селекторы, JSON-LD/meta/microdata, SSRF по IP-адресам,
решение «писать или нет», лимиты, изоляция по uid, ошибки подряд → автопауза.
С сетью (локальный http-сервер): скачивание, редиректы, лимит размера,
SSRF через редирект. Под proxychains (LD_PRELOAD) сетевые тесты пропускаются —
там DNS подменяется; их прогоняет deploy-скрипт без proxychains.
"""
from __future__ import annotations

import http.server
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, "/root/telegram_bot")

import watch_core as W

PRODUCT = """<html><head><title>Кроссовки Nike — магазин</title>
<meta property="product:price:amount" content="9990">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Product","name":"Nike",
 "offers":{"@type":"Offer","price":"8 490.00","priceCurrency":"RUB"}}</script>
<style>.x{color:red}</style><script>var price = 1;</script></head>
<body><div id="main"><span class="price old">12 990 ₽</span>
<div class="card"><span class="price current" itemprop="price" content="8490">8 490 ₽</span></div>
<p>В наличии</p></div></body></html>"""


# ── цены ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("s,exp", [
    ("12 990 ₽", 12990), ("1 299,50", 1299.5), ("12,990.00", 12990), ("от 4 590 руб.", 4590),
    ("3990", 3990), (3990, 3990), ("1.299.000", 1299000), ("9.99 $", 9.99), ("12 490", 12490),
    ("1,5", 1.5), ("10,000", 10000), ("бесплатно", None), ("", None), ("0", None),
])
def test_parse_price(s, exp):
    assert W.parse_price(s) == exp


class TestExtract:
    def test_jsonld_first(self):
        assert W.extract_price(W.parse(PRODUCT)) == (8490.0, "RUB", "JSON-LD")

    def test_meta_when_no_jsonld(self):
        html = PRODUCT.replace('application/ld+json', 'text/plain')
        assert W.extract_price(W.parse(html))[:3] == (9990.0, "", "meta")

    def test_microdata(self):
        html = '<html><body><span itemprop="price" content="4590">4 590</span></body></html>'
        assert W.extract_price(W.parse(html)) == (4590.0, "", "microdata")

    def test_selector_wins(self):
        assert W.extract_price(W.parse(PRODUCT), ".price.old") == (12990.0, "", "селектор")

    def test_aggregate_offer_and_graph(self):
        html = ('<script type="application/ld+json">{"@graph":[{"@type":"Product","offers":'
                '{"@type":"AggregateOffer","lowPrice":"1 999","priceCurrency":"RUB"}}]}</script>')
        assert W.extract_price(W.parse(html))[:2] == (1999.0, "RUB")

    def test_no_price(self):
        assert W.extract_price(W.parse("<p>просто текст</p>")) == (None, "", "")

    def test_broken_jsonld_ignored(self):
        html = '<script type="application/ld+json">{oops</script><meta property="og:price:amount" content="5">'
        assert W.extract_price(W.parse(html))[0] == 5.0


class TestSelect:
    T = W.parse(PRODUCT)

    @pytest.mark.parametrize("sel,n", [
        (".price", 2), ("span.price.current", 1), ("#main .card span", 1), ("#main > span", 1),
        ("[itemprop=price]", 1), ("span[class*=old]", 1), ("div.card > .price", 1), ("p", 1),
        (".nope", 0), ("#main > p", 1), ("div > div > span", 1),
    ])
    def test_selectors(self, sel, n):
        assert len(W.select(self.T, sel)) == n

    @pytest.mark.parametrize("bad", ["", "a:hover", "x" * 201, "div::before"])
    def test_bad_selector(self, bad):
        with pytest.raises(ValueError):
            W.select(self.T, bad)


def test_page_text_skips_scripts():
    t = W.page_text(W.parse(PRODUCT))
    assert "В наличии" in t and "var price" not in t and "color:red" not in t


def test_title_and_jsonld_not_in_text():
    t = W.parse(PRODUCT)
    assert t.title.startswith("Кроссовки") and "@context" not in W.page_text(t)


def test_short_diff():
    d = W.short_diff("a\nb\nc", "a\nB\nc\nd")
    assert d.splitlines() == ["➖ b", "➕ B", "➕ d"]


# ── SSRF (без сети: IP-литералы не требуют DNS) ───────────────────────

@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9102/healthz", "http://10.0.0.5/", "http://192.168.1.1/", "http://172.16.0.1/",
    "http://169.254.169.254/latest/meta-data/", "http://[::1]/", "http://0.0.0.0/", "http://224.0.0.1/",
    "http://[::ffff:127.0.0.1]/", "http://100.64.0.1/",
])
def test_ssrf_private_blocked(url):
    with pytest.raises(W.FetchError):
        W.validate_url(url)


@pytest.mark.parametrize("url", ["ftp://example.com/", "file:///etc/passwd", "javascript:alert(1)",
                                 "http://user:pw@8.8.8.8/", "http:///nohost", "not a url"])
def test_bad_scheme_or_form(url):
    with pytest.raises(W.FetchError):
        W.validate_url(url)


@pytest.mark.skipif("proxychains" in os.environ.get("LD_PRELOAD", ""), reason="DNS под proxychains")
def test_public_ip_ok():
    assert W.validate_url("https://8.8.8.8/x")[3] == "8.8.8.8"


# ── условия и решение «писать или нет» ────────────────────────────────

@pytest.mark.parametrize("s,exp", [("< 5000", ("<", 5000)), ("ниже 5 000", ("<", 5000)),
                                   ("дешевле 4990р", ("<", 4990)), ("> 100", (">", 100)),
                                   ("дороже 1,5", (">", 1.5)), ("", ("", None))])
def test_parse_condition(s, exp):
    assert W.parse_condition(s) == exp


@pytest.mark.parametrize("bad", ["около 5000", "< abc"])
def test_parse_condition_bad(bad):
    with pytest.raises(ValueError):
        W.parse_condition(bad)


def _w(**kw):
    d = dict(title="Кроссовки", url="https://shop/x", mode="price", op="", threshold=None,
             last_num=9000.0, last_hash=W._h("9000.0"), last_value="9 000", currency="RUB", last_text="")
    d.update(kw)
    return d


def _snap(v):
    return {"num": v, "value": W._fmt_num(v), "hash": W._h(str(float(v)))}


class TestDecide:
    def test_same_price_silent(self):
        assert W.decide(_w(), _snap(9000)) is None

    def test_any_change_notifies(self):
        t = W.decide(_w(), _snap(8490))
        assert t.startswith("📉 Цена: Кроссовки") and "8 490 RUB (было 9 000)" in t

    def test_threshold_not_reached(self):
        assert W.decide(_w(op="<", threshold=8000), _snap(8490)) is None

    def test_threshold_crossed(self):
        t = W.decide(_w(op="<", threshold=8500), _snap(8490))
        assert "ниже 8 500 ✓" in t

    def test_already_below_and_went_up_silent(self):
        w = _w(op="<", threshold=8500, last_num=8000.0, last_hash=W._h("8000.0"))
        assert W.decide(w, _snap(8300)) is None          # подорожало, но ниже порога — не дёргаем
        assert W.decide(w, _snap(7900)) is not None      # подешевело ещё — пишем

    def test_above_threshold(self):
        assert W.decide(_w(op=">", threshold=9500), _snap(9600)) is not None
        assert W.decide(_w(op=">", threshold=9500), _snap(9400)) is None

    def test_page_diff(self):
        w = _w(mode="page", last_text="Нет в наличии", last_hash="x")
        t = W.decide(w, {"hash": "y", "text": "В наличии", "value": ""})
        assert "Страница изменилась" in t and "➕ В наличии" in t


# ── хранилище, изоляция, ошибки подряд ────────────────────────────────

@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "DB_PATH", tmp_path / "t.db")
    W.init_db()
    return tmp_path


SNAP = {"mode": "price", "title": "Кроссовки", "value": "8 490", "num": 8490.0, "currency": "RUB",
        "hash": W._h("8490.0")}


class TestStore:
    def test_create_list_isolation(self, db):
        wid = W.create(1, "https://shop/x", SNAP)
        assert [w["id"] for w in W.list_for(1)] == [wid] and W.list_for(1)[0]["history"] == [8490.0]
        assert W.list_for(2) == [] and W.get(2, wid) is None
        assert W.update(2, wid, status="paused") is False and W.delete(2, wid) is False
        assert W.get(1, wid)["status"] == "active" and "last_text" not in W.get(1, wid)

    def test_limits_and_validation(self, db, monkeypatch):
        with pytest.raises(ValueError):
            W.create(1, "https://a/", SNAP, interval_min=5)
        with pytest.raises(ValueError):
            W.create(1, "https://a/", dict(SNAP, mode="page"), op="<", threshold=1)
        W.create(1, "https://a/", SNAP)
        with pytest.raises(ValueError):
            W.create(1, "https://a/", SNAP)                 # дубль
        monkeypatch.setattr(W, "MAX_PER_USER", 1)
        with pytest.raises(ValueError):
            W.create(1, "https://b/", SNAP)
        wid = W.list_for(1)[0]["id"]
        with pytest.raises(ValueError):
            W.update(1, wid, interval_min=7)
        with pytest.raises(ValueError):
            W.update(1, wid, status="weird")

    def test_due(self, db):
        wid = W.create(1, "https://a/", SNAP, interval_min=30)
        now = time.time()
        assert W.due(now + 60) == []
        assert [d["id"] for d in W.due(now + 31 * 60)] == [wid]
        W.update(1, wid, status="paused")
        assert W.due(now + 31 * 60) == []

    def test_check_change_and_events(self, db, monkeypatch):
        wid = W.create(1, "https://a/", SNAP)
        monkeypatch.setattr(W, "snapshot", lambda u, m, s: dict(SNAP, value="7 990", num=7990.0, hash=W._h("7990.0")))
        r = W.check(wid)
        assert r["changed"] and r["notified"]
        ev = W.take_events()
        assert len(ev) == 1 and ev[0]["uid"] == 1 and "7 990" in ev[0]["text"]
        assert W.take_events() == []
        assert W.list_for(1)[0]["history"] == [8490.0, 7990.0]
        r = W.check(wid)                                      # та же цена — тишина
        assert not r["changed"] and W.take_events() == []

    def test_fail_warn_then_autopause(self, db, monkeypatch):
        wid = W.create(1, "https://a/", SNAP)

        def boom(*a):
            raise W.FetchError("сайт ответил 503")
        monkeypatch.setattr(W, "snapshot", boom)
        for i in range(W.FAILS_PAUSE):
            W.check(wid)
            if i + 1 == W.FAILS_WARN:
                ev = W.take_events()
                assert len(ev) == 1 and "Не могу открыть" in ev[0]["text"]
        ev = W.take_events()
        assert len(ev) == 1 and "на паузе" in ev[0]["text"]
        w = W.get(1, wid)
        assert w["status"] == "paused" and w["fail_count"] == W.FAILS_PAUSE
        W.update(1, wid, status="active")
        assert W.get(1, wid)["fail_count"] == 0

    def test_delete_cleans(self, db):
        wid = W.create(1, "https://a/", SNAP)
        assert W.delete(1, wid)
        assert W.list_for(1) == []


def test_ago_and_interval():
    assert W.ago(None) == "ещё не проверялось"
    assert W.ago(100, now=130) == "только что" and W.ago(0.5, now=7200.5).endswith("ч назад")
    assert W.interval_label(30) == "30 мин" and W.interval_label(180) == "3 ч" and W.interval_label(1440) == "раз в сутки"


# ── сеть: локальный http-сервер ───────────────────────────────────────

_PROXIED = "proxychains" in os.environ.get("LD_PRELOAD", "")
net = pytest.mark.skipif(_PROXIED, reason="под proxychains DNS подменяется; гоняется в deploy без него")


class _H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/product":
            body = PRODUCT.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/cp1251":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=windows-1251")
            self.end_headers()
            self.wfile.write("<p>Цена: 1 500 руб</p><span itemprop=price>1500</span>".encode("cp1251"))
        elif self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", "/product")
            self.end_headers()
        elif self.path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
        elif self.path == "/to-metadata":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/")
            self.end_headers()
        elif self.path == "/huge":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<p>" + b"x" * (W.MAX_BYTES + 5000))
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture
def srv(monkeypatch):
    monkeypatch.setattr(W, "ALLOW_PRIVATE", True)
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()


@net
class TestFetch:
    def test_snapshot_price(self, srv):
        s = W.snapshot(srv + "/product")
        assert s["mode"] == "price" and s["num"] == 8490 and s["title"] == "Кроссовки Nike — магазин"

    def test_snapshot_page_and_selector(self, srv):
        assert W.snapshot(srv + "/product", "page")["mode"] == "page"
        s = W.snapshot(srv + "/product", "selector", "#main p")
        assert s["mode"] == "selector" and s["value"] == "В наличии"

    def test_redirect_followed(self, srv):
        assert W.fetch(srv + "/redir")[0].endswith("/product")

    def test_redirect_loop(self, srv):
        with pytest.raises(W.FetchError, match="редирект"):
            W.fetch(srv + "/loop")

    def test_charset(self, srv):
        assert W.snapshot(srv + "/cp1251")["num"] == 1500

    def test_size_limit(self, srv):
        assert len(W.fetch(srv + "/huge")[1]) <= W.MAX_BYTES

    def test_404(self, srv):
        with pytest.raises(W.FetchError, match="404"):
            W.fetch(srv + "/nope")

    def test_redirect_to_private_blocked(self, srv, monkeypatch):
        # первый хоп разрешён (локальный тестовый сервер), а редирект во внутреннюю сеть — нет
        real = W._check_ip

        def check(ip):
            if ip == "127.0.0.1":
                return
            monkeypatch.setattr(W, "ALLOW_PRIVATE", False)
            try:
                real(ip)
            finally:
                monkeypatch.setattr(W, "ALLOW_PRIVATE", True)
        monkeypatch.setattr(W, "_check_ip", check)
        with pytest.raises(W.FetchError, match="внутренней"):
            W.fetch(srv + "/to-metadata")


def test_core_has_no_bot_imports():
    import ast, pathlib
    tree = ast.parse(pathlib.Path(W.__file__).read_text(encoding="utf-8"))
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            mods.add(n.module.split(".")[0])
    assert not mods & {"telegram", "config", "groq", "net_utils", "db", "requests", "httpx"}, mods


# ── бот: разбор команды и кнопки ──────────────────────────────────────

class TestBot:
    @pytest.mark.parametrize("raw,exp", [
        ("https://shop.ru/item/1", dict(url="https://shop.ru/item/1", op="", threshold=None, interval=180, selector="")),
        ("https://shop.ru/x ниже 5 000", dict(op="<", threshold=5000)),
        ("https://shop.ru/x дешевле 4990 каждый час", dict(op="<", threshold=4990, interval=60)),
        ("https://shop.ru/x раз в сутки", dict(interval=1440, op="")),
        ("https://shop.ru/x каждые 30 мин > 100", dict(interval=30, op=">", threshold=100)),
        ("https://news.ru/page css:#main .title", dict(selector="#main .title", op="")),
        ("глянь https://a.ru/x, пожалуйста", dict(url="https://a.ru/x")),
    ])
    def test_parse_args(self, raw, exp):
        import watch_addon as A
        got = A.parse_watch_args(raw)
        for k, v in exp.items():
            assert got[k] == v, (raw, k, got)

    @pytest.mark.parametrize("raw", ["без ссылки", "https://a.ru/x около 5000"])
    def test_parse_args_bad(self, raw):
        import watch_addon as A
        with pytest.raises(ValueError):
            A.parse_watch_args(raw)

    def test_card_and_buttons(self, db):
        import watch_addon as A
        wid = W.create(1, "https://shop/x", SNAP, "<", 8000.0, 60)
        w = W.get(1, wid)
        t = A.render_card(w)
        assert "Сейчас: <b>8 490 RUB</b>" in t and "ниже 8 000" in t and "Проверка: 1 ч" in t
        cbs = [b.callback_data for r in A.card_kb(w).inline_keyboard for b in r]
        assert cbs == [f"wt:chk:{wid}", f"wt:off:{wid}", f"wt:del:{wid}", "wt:all"]
        W.update(1, wid, status="paused")
        assert f"wt:on:{wid}" in [b.callback_data for r in A.card_kb(W.get(1, wid)).inline_keyboard for b in r]
        text, kb = A.render_list(W.list_for(1))
        assert "⏸" in text and kb.inline_keyboard[0][0].callback_data == f"wt:open:{wid}"

    def test_dest(self):
        import watch_addon as A
        assert A._dest(A.OWNER_ID) == (A.OWNER_CHAT, A.OWNER_THREAD)
