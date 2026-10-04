"""Слежение на Яндекс Маркете: цена товара — только из JSON-LD; нет предложения — понятная ошибка,
а не слежение за текстом (подборки «похожие товары» меняются постоянно → ложные уведомления)."""
import pytest

import watch_core as W

PRODUCT = ('<title>Яндекс Маркет</title><script type="application/ld+json">{"@type":"WebSite"}</script>'
           '<script type="application/ld+json">{"@type":"Product","name":"Наушники","offers":{"@type":"Offer",'
           '"price":2186,"priceCurrency":"RUB"}}</script><div data-auto="snippet-price-current">613 ₽</div>')
NO_OFFER = ('<title>Яндекс Маркет</title><script type="application/ld+json">{"@type":"BreadcrumbList"}</script>'
            '<h1>JBL Tune 110BT</h1><div data-auto="snippet-price-current">613 ₽</div><div>4 228 ₽</div>'
            '<span itemprop="price" content="706"></span>')


@pytest.fixture
def page(monkeypatch):
    box = {}
    monkeypatch.setattr(W, "fetch", lambda u: (box.get("final", u), box["html"]))
    return box


def test_market_product_card_price(page):
    page["html"] = PRODUCT
    s = W.snapshot("https://market.yandex.ru/card/x/123")
    assert s["mode"] == "price" and s["num"] == 2186 and s["source"] == "JSON-LD"


def test_market_without_offer_is_clear_error(page):
    page["html"] = NO_OFFER
    with pytest.raises(W.FetchError) as e:
        W.snapshot("https://market.yandex.ru/product--besprovodnye-naushniki-jbl-tune-110bt/1733187100")
    assert "нет предложений" in str(e.value)
    # даже если в разметке есть чужая цена (microdata соседнего товара) — не берём
    with pytest.raises(W.FetchError):
        W.snapshot("https://m.market.yandex.ru/product--x/1")


def test_market_after_redirect_and_selector_escape_hatch(page):
    page["html"], page["final"] = NO_OFFER, "https://market.yandex.ru/product--x/1"
    with pytest.raises(W.FetchError):
        W.snapshot("https://ya.cc/short")                  # короткая ссылка → редирект на Маркет
    s = W.snapshot("https://market.yandex.ru/product--x/1", selector='[data-auto="snippet-price-current"]')
    assert s["num"] == 613 and s["source"] == "селектор"    # свой CSS-селектор — по-прежнему можно


def test_other_sites_unchanged(page):
    page["html"] = NO_OFFER
    assert W.snapshot("https://example-shop.ru/item")["mode"] == "price"    # microdata 706 — как раньше
    page["html"] = "<title>Блог</title><p>текст</p>"
    assert W.snapshot("https://blog.example.org/post")["mode"] == "page"
