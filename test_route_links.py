"""Доп. тесты route_addon: 2ГИС/Google-ссылки, _fmt_label, _normalize_address, _is_address_query.

Закрывают дыры test_route.py. Особое внимание — _dgis (продакшн-билдер ссылок, порядок lon,lat).

Запуск:
    cd /root/telegram_bot && ./venv/bin/python -m pytest test_route_links.py -v
"""
import sys

sys.path.insert(0, "/root/telegram_bot")

import route_addon as ra

A = {"lat": 55.755800, "lon": 37.617300}
B = {"lat": 55.600000, "lon": 37.500000}


class TestDgis:
    def test_returns_2gis_https(self):
        assert ra._dgis(A, B, "car").startswith("https://2gis.ru/routeSearch/")

    def test_rstype_in_url(self):
        assert "rsType/car" in ra._dgis(A, B, "car")
        assert "rsType/pedestrian" in ra._dgis(A, B, "pedestrian")

    def test_lon_lat_order(self):
        # 2ГИС требует lon,lat (обратный к Google). Главный регресс-гард.
        url = ra._dgis(A, B, "car")
        assert "/from/37.617300,55.755800/" in url
        assert "/to/37.500000,55.600000" in url

    def test_six_decimals(self):
        url = ra._dgis({"lat": 1.0, "lon": 2.0}, {"lat": 3.0, "lon": 4.0}, "car")
        assert "/from/2.000000,1.000000/" in url

    def test_rstype_changes_url(self):
        assert ra._dgis(A, B, "car") != ra._dgis(A, B, "bicycle")

    def test_all_modes_distinct(self):
        urls = {ra._dgis(A, B, m) for m in ("car", "pedestrian", "bicycle")}
        assert len(urls) == 3


class TestGoogleDir:
    def test_returns_google_https(self):
        assert ra._google_dir(A, B, "walking").startswith("https://www.google.com/maps/dir/")

    def test_travelmode_in_url(self):
        assert "travelmode=walking" in ra._google_dir(A, B, "walking")
        assert "travelmode=transit" in ra._google_dir(A, B, "transit")

    def test_lat_lon_order(self):
        # Google: lat,lon (в отличие от 2ГИС).
        url = ra._google_dir(A, B, "driving")
        assert "origin=55.755800,37.617300" in url
        assert "destination=55.600000,37.500000" in url

    def test_mode_changes_url(self):
        assert ra._google_dir(A, B, "walking") != ra._google_dir(A, B, "driving")


class TestFmtLabel:
    def test_name_only_default_emoji(self):
        assert ra._fmt_label({"name": "Точка"}, "x") == "📍 Точка"

    def test_fallback_when_no_name(self):
        assert ra._fmt_label({}, "Запрос") == "📍 Запрос"

    def test_city_appended(self):
        assert ra._fmt_label({"name": "Кремль", "city": "Москва"}, "x") == "📍 Кремль, Москва"

    def test_university_emoji(self):
        lbl = ra._fmt_label({"name": "МГУ", "osm_key": "amenity", "osm_value": "university", "city": "Москва"}, "x")
        assert lbl == "🎓 МГУ, Москва"

    def test_historic_castle_emoji(self):
        lbl = ra._fmt_label({"name": "Кремль", "osm_key": "historic", "city": "Москва"}, "x")
        assert lbl.startswith("🏰 ")

    def test_street_preferred_over_district(self):
        lbl = ra._fmt_label({"name": "Кафе", "street": "Тверская", "district": "Центр", "city": "Москва"}, "x")
        assert lbl == "📍 Кафе, Тверская, Москва"

    def test_district_when_no_street(self):
        lbl = ra._fmt_label({"name": "Кафе", "district": "Центр", "city": "Москва"}, "x")
        assert lbl == "📍 Кафе, Центр, Москва"

    def test_state_fallback_without_city(self):
        lbl = ra._fmt_label({"name": "Точка", "state": "Тульская область"}, "x")
        assert lbl == "📍 Точка, Тульская область"

    def test_city_equal_name_not_duplicated(self):
        assert ra._fmt_label({"name": "Москва", "city": "Москва"}, "x") == "📍 Москва"

    def test_foreign_country_appended(self):
        lbl = ra._fmt_label({"name": "Tower", "city": "London", "country": "Великобритания"}, "x")
        assert "Великобритания" in lbl

    def test_russia_not_appended(self):
        lbl = ra._fmt_label({"name": "Кремль", "city": "Москва", "country": "Россия"}, "x")
        assert "Россия" not in lbl


class TestNormalizeAddress:
    def test_strips_abbreviations(self):
        assert ra._normalize_address("г. Москва, ул. Тверская, д. 1") == "Москва Тверская 1"

    def test_prospekt_stripped(self):
        assert ra._normalize_address("пр-т Мира") == "Мира"

    def test_no_commas_in_output(self):
        out = ra._normalize_address("Москва, Тверская, 1")
        assert "," not in out and ";" not in out

    def test_collapses_whitespace(self):
        assert "  " not in ra._normalize_address("Москва    Тверская")

    def test_korpus_stroenie(self):
        assert ra._normalize_address("Тверская д. 1 корп. 2 стр. 3") == "Тверская 1 к2 с3"


class TestIsAddressQuery:
    def test_word_plus_number(self):
        assert ra._is_address_query("Тверская 1") is True

    def test_dom_dot_number(self):
        assert ra._is_address_query("Ленина д. 28") is True

    def test_dom_word_number(self):
        assert ra._is_address_query("дом 5") is True

    def test_plain_landmark_false(self):
        assert ra._is_address_query("Кремль") is False

    def test_abbreviation_false(self):
        assert ra._is_address_query("МГУ") is False
