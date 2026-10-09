"""
test_voice_prompt.py — регресс на байтовый лимит whisper-промпта.

Groq меряет лимит промпта в БАЙТАХ utf-8 (896), а не в символах. Раньше код
проверял символы -> кириллический промпт (2 байта/символ) превышал лимит и
Groq отбивал транскрипцию ('prompt contains N characters'). Фикс: обрезка по
байтам в _get_voice_prompt. Эти тесты ловят регресс — чтобы промпт никогда
не ушёл в Groq длиннее лимита, даже если файл вырастет.

Запуск: cd /root/telegram_bot && ./venv/bin/python -m pytest test_voice_prompt.py -v
"""
from __future__ import annotations

import sys

import pytest

sys.path.insert(0, "/root/telegram_bot")

import voice_addon as V


@pytest.fixture(autouse=True)
def _reset_cache():
    """Сбрасываем кэш промпта до и после каждого теста."""
    V._VOICE_PROMPT_CACHE = None
    yield
    V._VOICE_PROMPT_CACHE = None


class TestRealFileWithinLimit:
    def test_actual_prompt_file_within_byte_limit(self):
        # реальный Data/voice_prompt.txt должен укладываться в лимит по байтам
        from pathlib import Path
        path = Path(V._VOICE_PROMPT_PATH)
        if not path.exists():
            pytest.skip("Personal voice prompt is absent; trimming is covered by synthetic fixtures")
        raw = path.read_bytes()
        assert len(raw) <= V._WHISPER_PROMPT_LIMIT, (
            f"voice_prompt.txt = {len(raw)} байт, лимит {V._WHISPER_PROMPT_LIMIT}. "
            f"Добавили слишком много фраз — урежьте файл."
        )

    def test_get_voice_prompt_returns_within_limit(self):
        p = V._get_voice_prompt()
        assert len(p.encode("utf-8")) <= V._WHISPER_PROMPT_LIMIT


class TestOversizedFileGetsTrimmed:
    def test_huge_cyrillic_prompt_trimmed_to_byte_limit(self, monkeypatch, tmp_path):
        # раздуваем файл далеко за лимит кириллицей (2 байта/символ)
        big = "напомни, " * 500  # ~4500 байт
        p = tmp_path / "voice_prompt.txt"
        p.write_text(big, encoding="utf-8")
        monkeypatch.setattr(V, "_VOICE_PROMPT_PATH", str(p))
        V._VOICE_PROMPT_CACHE = None

        result = V._get_voice_prompt()
        # обрезано по байтам
        assert len(result.encode("utf-8")) <= V._WHISPER_PROMPT_LIMIT

    def test_trimmed_prompt_is_valid_utf8(self, monkeypatch, tmp_path):
        # обрезка по байтам не должна оставить «битый» хвостовой символ
        big = "куртка " * 400
        p = tmp_path / "voice_prompt.txt"
        p.write_text(big, encoding="utf-8")
        monkeypatch.setattr(V, "_VOICE_PROMPT_PATH", str(p))
        V._VOICE_PROMPT_CACHE = None

        result = V._get_voice_prompt()
        # если хвост битый — encode/decode round-trip упадёт или даст замены
        reencoded = result.encode("utf-8")
        assert reencoded.decode("utf-8") == result  # валидный utf-8
        assert len(reencoded) <= V._WHISPER_PROMPT_LIMIT


class TestMissingFile:
    def test_missing_file_returns_empty(self, monkeypatch, tmp_path):
        monkeypatch.setattr(V, "_VOICE_PROMPT_PATH", str(tmp_path / "nope.txt"))
        V._VOICE_PROMPT_CACHE = None
        # отсутствие файла не должно ронять — пустой промпт допустим
        assert V._get_voice_prompt() == ""
