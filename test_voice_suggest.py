"""Тесты ядра voice_suggest: парсинг черновиков + рендер."""
import sys
sys.path.insert(0, ".")
import voice_suggest_core as C


def test_parse_plain_json():
    assert C.parse_drafts('["/rem \u0437\u0430\u0432\u0442\u0440\u0430 X", "/note X"]') == ["/rem \u0437\u0430\u0432\u0442\u0440\u0430 X", "/note X"]


def test_parse_markdown_wrapped():
    assert C.parse_drafts('```json\n["/weather \u041c\u043e\u0441\u043a\u0432\u0430"]\n```') == ["/weather \u041c\u043e\u0441\u043a\u0432\u0430"]


def test_parse_empty():
    assert C.parse_drafts("[]") == []


def test_parse_garbage_fallback():
    assert C.parse_drafts("\u0432\u0430\u0440\u0438\u0430\u043d\u0442\u044b:\n/rem X\n/note Y\n\u043c\u0443\u0441\u043e\u0440") == ["/rem X", "/note Y"]


def test_parse_max_3():
    assert len(C.parse_drafts('["/a","/b","/c","/d"]')) == 3


def test_parse_filters_non_command():
    assert C.parse_drafts('["/rem X", "\u0442\u0435\u043a\u0441\u0442", "/note Y"]') == ["/rem X", "/note Y"]


def test_parse_non_list():
    assert C.parse_drafts('{"cmd": "/rem"}') == []


def test_render_with_drafts():
    out = C.render("\u043d\u0430\u043f\u043e\u043c\u043d\u0438 X", ["/rem X"])
    assert "\u0420\u0430\u0441\u043f\u043e\u0437\u043d\u0430\u043d\u043e" in out and "<code>/rem X</code>" in out


def test_render_empty_degrades():
    out = C.render("\u043d\u0435\u043f\u043e\u043d\u044f\u0442\u043d\u043e", [])
    assert "<code>\u043d\u0435\u043f\u043e\u043d\u044f\u0442\u043d\u043e</code>" in out


def test_render_escapes_html():
    out = C.render("<script>", ["/note <b>"])
    assert "&lt;script&gt;" in out and "&lt;b&gt;" in out


def test_build_messages():
    m = C.build_messages("X")
    assert len(m) == 2 and m[0]["role"] == "system" and "X" in m[1]["content"]
