"""Тесты для route_addon: парсеры, координаты, алиасы, скоринг, хелперы.

Не покрывают сетевые функции (_photon_*, _ors_route, _resolve_options)
и колбэки Telegram (нужны моки Update/Message).

Запуск:
    cd /root/telegram_bot && ./venv/bin/python -m pytest test_route.py -v
"""
import sys
import time

sys.path.insert(0, "/root/telegram_bot")

import pytest
import route_addon as ra


# ─── _parse_args ────────────────────────────────────────────────────────
class TestParseArgs:
    @pytest.mark.parametrize("text,expected", [
        ("Кремль to МГУ",   ("Кремль", "МГУ")),
        ("Кремль To МГУ",   ("Кремль", "МГУ")),
        ("Кремль TO МГУ",   ("Кремль", "МГУ")),
        ("Кремль → МГУ",    ("Кремль", "МГУ")),
        ("Кремль -> МГУ",   ("Кремль", "МГУ")),
        ("Кремль до МГУ",   ("Кремль", "МГУ")),
        ("Кремль; МГУ",     ("Кремль", "МГУ")),
    ])
    def test_separators(self, text, expected):
        assert ra._parse_args(text) == expected

    def test_strips_whitespace(self):
        assert ra._parse_args("  Кремль  to  МГУ  ") == ("Кремль", "МГУ")

    def test_two_words_fallback(self):
        # два слова без разделителя -> (from, to) (fallback, добавлен в route_addon)
        assert ra._parse_args("Кремль МГУ") == ("Кремль", "МГУ")
    def test_three_words_returns_none(self):
        # три+ слова без разделителя -> None (граница fallback)
        assert ra._parse_args("Кремль МГУ Парк") is None

    def test_empty_returns_none(self):
        assert ra._parse_args("") is None

    def test_multi_word_endpoints(self):
        assert ra._parse_args("Московский Кремль to Главное здание МГУ") == \
            ("Московский Кремль", "Главное здание МГУ")


# ─── _try_parse_coords ─────────────────────────────────────────────────
class TestTryParseCoords:
    def test_comma(self):
        result = ra._try_parse_coords("55.7558, 37.6173")
        assert result is not None
        lat, lon = result
        assert abs(lat - 55.7558) < 1e-4
        assert abs(lon - 37.6173) < 1e-4

    def test_space(self):
        assert ra._try_parse_coords("55.7558 37.6173") is not None

    def test_semicolon(self):
        assert ra._try_parse_coords("55.7558; 37.6173") is not None

    def test_negative(self):
        result = ra._try_parse_coords("-33.8688, 151.2093")
        assert result is not None
        lat, lon = result
        assert lat < 0
        assert lon > 0

    def test_no_decimal_point_returns_none(self):
        # Регекс требует точку — иначе name conflict с числами в названиях
        assert ra._try_parse_coords("55, 37") is None

    def test_garbage_returns_none(self):
        assert ra._try_parse_coords("hello world") is None

    def test_address_not_parsed_as_coords(self):
        # Адрес с запятой не должен матчиться
        assert ra._try_parse_coords("Москва, ул. Тверская") is None


# ─── _is_here_alias ────────────────────────────────────────────────────
class TestIsHereAlias:
    @pytest.mark.parametrize("alias", [
        "тут", "здесь", "сейчас", "тута",
        "here", "current",
        "от меня", "моя точка",
        "моё место", "мое место",
        "мое местоположение", "моё местоположение",
    ])
    def test_known_aliases(self, alias):
        assert ra._is_here_alias(alias) is True

    def test_case_insensitive(self):
        assert ra._is_here_alias("Здесь") is True
        assert ra._is_here_alias("ТУТ") is True

    def test_whitespace_trimmed(self):
        assert ra._is_here_alias("  тут  ") is True

    def test_unrelated_returns_false(self):
        assert ra._is_here_alias("Кремль") is False
        assert ra._is_here_alias("Москва") is False
        assert ra._is_here_alias("") is False


# ─── _strip_origin_prefix ──────────────────────────────────────────────
class TestStripOriginPrefix:
    @pytest.mark.parametrize("inp,expected", [
        ("от Кремля",       "Кремля"),
        ("из Москвы",       "Москвы"),
        ("from Moscow",     "Moscow"),
        ("От Кремля",       "Кремля"),
        ("ОТ Кремля",       "Кремля"),
        ("Из Москвы",       "Москвы"),
        ("From Moscow",     "Moscow"),
        ("Кремль",          "Кремль"),     # без префикса не меняется
        ("отдельно",        "отдельно"),   # не должен резать середину слова
    ])
    def test_strip(self, inp, expected):
        assert ra._strip_origin_prefix(inp) == expected


# ─── _apply_alias ──────────────────────────────────────────────────────
class TestApplyAlias:
    def test_no_match_returns_original_and_false(self):
        unknown = "это-точно-не-алиас-xyz123abc"
        expanded, hit = ra._apply_alias(unknown)
        assert hit is False
        assert expanded == unknown

    def test_known_alias_expands(self):
        aliases = ra._load_aliases()
        if not aliases:
            pytest.skip("aliases пустой — нечего проверять")
        key = next(iter(aliases))
        expanded, hit = ra._apply_alias(key)
        assert hit is True
        assert expanded == aliases[key]

    def test_returns_tuple_of_str_bool(self):
        expanded, hit = ra._apply_alias("anything")
        assert isinstance(expanded, str)
        assert isinstance(hit, bool)


# ─── _score_opt ────────────────────────────────────────────────────────
class TestScoreOpt:
    def test_returns_number(self):
        opt = {"name": "X", "osm_key": "amenity", "osm_value": "restaurant"}
        assert isinstance(ra._score_opt(opt), (int, float))

    def test_tourism_higher_than_landuse(self):
        tourism = {"name": "X", "osm_key": "tourism", "osm_value": "attraction"}
        landuse = {"name": "X", "osm_key": "landuse", "osm_value": "residential"}
        assert ra._score_opt(tourism) > ra._score_opt(landuse)

    def test_amenity_higher_than_suburb(self):
        amenity = {"name": "X", "osm_key": "amenity", "osm_value": "cafe"}
        suburb = {"name": "X", "osm_key": "place", "osm_value": "suburb"}
        assert ra._score_opt(amenity) > ra._score_opt(suburb)


# ─── _decide_chosen ────────────────────────────────────────────────────
class TestDecideChosen:
    def test_single_opt_returned(self):
        opt = {"name": "X", "lat": 55.0, "lon": 37.0,
               "osm_key": "place", "osm_value": "city"}
        result = ra._decide_chosen([opt], True, "X")
        assert result == opt

    def test_high_confidence_picks_top(self):
        opt1 = {"name": "A", "lat": 55.0, "lon": 37.0,
                "osm_key": "amenity", "osm_value": "x"}
        opt2 = {"name": "B", "lat": 55.0, "lon": 37.0,
                "osm_key": "place", "osm_value": "y"}
        result = ra._decide_chosen([opt1, opt2], True, "test")
        assert result == opt1


# ─── _fmt_dt ───────────────────────────────────────────────────────────
class TestFmtDt:
    def test_returns_string(self):
        assert isinstance(ra._fmt_dt(1000, 600), str)

    def test_short_walk_mentions_minutes(self):
        s = ra._fmt_dt(1000, 600).lower()  # 1 км, 10 мин
        assert "10" in s or "мин" in s

    def test_long_route_has_km_or_time(self):
        s = ra._fmt_dt(50000, 7200).lower()
        assert "к" in s or "km" in s or "ч" in s or "h" in s


# ─── _yandex / _google ─────────────────────────────────────────────────
class TestUrlBuilders:
    A = {"name": "A", "lat": 55.7558, "lon": 37.6173}
    B = {"name": "B", "lat": 55.7039, "lon": 37.5302}

    def test_yandex_https(self):
        assert ra._yandex(self.A, self.B, "auto").startswith("https://")

    def test_google_https(self):
        assert ra._google(self.A, self.B, "driving").startswith("https://")

    def test_yandex_domain(self):
        assert "yandex" in ra._yandex(self.A, self.B, "auto").lower()

    def test_google_domain(self):
        assert "google" in ra._google(self.A, self.B, "driving").lower()

    def test_yandex_has_coords(self):
        url = ra._yandex(self.A, self.B, "auto")
        assert any(c in url for c in ("55.7558", "55.7039", "37.6173", "37.5302"))

    def test_yandex_rtt_changes_url(self):
        u_auto = ra._yandex(self.A, self.B, "auto")
        u_mt = ra._yandex(self.A, self.B, "mt")
        u_pd = ra._yandex(self.A, self.B, "pd")
        assert u_auto != u_mt
        assert u_mt != u_pd


# ─── _format_ago ───────────────────────────────────────────────────────
class TestFormatAgo:
    def test_returns_string(self):
        s = ra._format_ago(int(time.time()) - 30)
        assert isinstance(s, str) and len(s) > 0

    def test_minutes(self):
        s = ra._format_ago(int(time.time()) - 5 * 60).lower()
        assert "5" in s or "мин" in s

    def test_hours(self):
        s = ra._format_ago(int(time.time()) - 2 * 3600).lower()
        assert "2" in s or "ч" in s


# ─── _lemmatize ────────────────────────────────────────────────────────
class TestLemmatize:
    def test_returns_string(self):
        assert isinstance(ra._lemmatize("Кремля"), str)

    def test_empty(self):
        assert ra._lemmatize("") == ""

    def test_non_empty_for_word(self):
        assert len(ra._lemmatize("кремля")) > 0


# ─── _load_aliases / _load_history ─────────────────────────────────────
class TestLoaders:
    def test_load_aliases_returns_dict(self):
        assert isinstance(ra._load_aliases(), dict)

    def test_load_aliases_has_entries(self, tmp_path, monkeypatch):
        # Personal aliases on the VPS are not unit-test fixtures.
        import json
        path = tmp_path / "aliases.json"
        path.write_text(json.dumps({"мой дом": "55.75,37.61", "офис": "55.76,37.62"}))
        monkeypatch.setattr(ra, "ALIASES_PATH", path)
        monkeypatch.setattr(ra, "_aliases_cache", None)
        assert ra._load_aliases()["мой дом"] == "55.75,37.61"

    def test_load_history_returns_dict(self):
        assert isinstance(ra._load_history(), dict)
