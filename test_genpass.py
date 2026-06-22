"""
test_genpass.py — тесты генератора паролей.

Проверяет: длину, наборы символов (без похожих, без спецсимволов по умолчанию),
PIN, флаг spec, парсинг аргументов, границы длины/количества, криптостойкость
(secrets, не random — косвенно через уникальность).
"""
from __future__ import annotations

import sys

sys.path.insert(0, "/root/telegram_bot")

import genpass_addon as G


_SIMILAR = set("0O1lI")  # похожие символы, которых НЕ должно быть в обычном пароле


class TestGenOne:
    def test_default_length(self):
        p = G._gen_one(16, use_spec=False)
        assert len(p) == 16

    def test_no_similar_chars(self):
        # на длинном пароле убеждаемся, что похожих символов нет
        p = G._gen_one(64, use_spec=False)
        assert not (set(p) & _SIMILAR), f"в пароле есть похожие символы: {set(p) & _SIMILAR}"

    def test_no_spec_by_default(self):
        p = G._gen_one(64, use_spec=False)
        assert not (set(p) & set(G._SPEC)), "спецсимволы не должны появляться без флага spec"

    def test_spec_flag_allows_spec_chars(self):
        # на множестве генераций хотя бы раз должен появиться спецсимвол
        found = any(set(G._gen_one(40, use_spec=True)) & set(G._SPEC) for _ in range(50))
        assert found, "с флагом spec спецсимволы должны встречаться"

    def test_only_alphanumeric_safe(self):
        p = G._gen_one(64, use_spec=False)
        allowed = set(G._LETTERS + G._DIGITS_SAFE)
        assert set(p) <= allowed

    def test_uniqueness(self):
        # secrets-генератор: два пароля подряд не совпадают
        a = G._gen_one(20, use_spec=False)
        b = G._gen_one(20, use_spec=False)
        assert a != b


class TestGenPin:
    def test_pin_only_digits(self):
        pin = G._gen_pin(6)
        assert pin.isdigit()
        assert len(pin) == 6

    def test_pin_default_len(self):
        # дефолт PIN берётся в _parse_args, не в _gen_pin — тут просто проверим генерацию
        assert len(G._gen_pin(4)) == 4


class TestParseArgs:
    def test_empty_defaults(self):
        mode, length, count, spec = G._parse_args([])
        assert mode == "pass"
        assert length == G._DEFAULT_LEN
        assert count == 1
        assert spec is False

    def test_length(self):
        _, length, _, _ = G._parse_args(["24"])
        assert length == 24

    def test_pin_mode(self):
        mode, length, _, _ = G._parse_args(["pin"])
        assert mode == "pin"
        assert length == G._DEFAULT_PIN

    def test_pin_with_length(self):
        mode, length, _, _ = G._parse_args(["pin", "6"])
        assert mode == "pin"
        assert length == 6

    def test_count(self):
        _, _, count, _ = G._parse_args(["x3"])
        assert count == 3

    def test_spec_flag(self):
        _, _, _, spec = G._parse_args(["spec"])
        assert spec is True

    def test_combo(self):
        mode, length, count, spec = G._parse_args(["20", "x3", "spec"])
        assert mode == "pass" and length == 20 and count == 3 and spec is True

    def test_length_clamped_max(self):
        _, length, _, _ = G._parse_args(["999"])
        assert length == G._MAX_LEN

    def test_length_clamped_min(self):
        _, length, _, _ = G._parse_args(["1"])
        assert length == G._MIN_LEN

    def test_count_clamped(self):
        _, _, count, _ = G._parse_args(["x999"])
        assert count == G._MAX_COUNT


class TestRegister:
    def test_register_adds_handlers(self):
        from telegram.ext import CommandHandler, CallbackQueryHandler

        class _FakeApp:
            def __init__(self):
                self.handlers = []
            def add_handler(self, h, group=0):
                self.handlers.append(h)

        app = _FakeApp()
        G.register(app)
        assert any(isinstance(h, CommandHandler) and "genpass" in h.commands
                   for h in app.handlers), "/genpass не зарегистрирована"
        assert any(isinstance(h, CallbackQueryHandler) for h in app.handlers), \
            "кнопка удаления не зарегистрирована"
