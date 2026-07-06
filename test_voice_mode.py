"""Тесты voice_mode toggle: fail-safe, персист, валидация."""
import pathlib
import pytest
import voice_suggest as V


class _Ctx:
    def __init__(self):
        self.bot_data = {}


@pytest.fixture
def mode_file(tmp_path, monkeypatch):
    f = tmp_path / "voice_mode.txt"
    monkeypatch.setattr(V, "_MODE_FILE", f)
    return f


def test_default_suggest_no_file(mode_file):
    assert V.voice_mode(_Ctx()) == "suggest"


def test_reads_file(mode_file):
    mode_file.write_text("auto", encoding="utf-8")
    assert V.voice_mode(_Ctx()) == "auto"


def test_invalid_file_defaults_suggest(mode_file):
    mode_file.write_text("garbage", encoding="utf-8")
    assert V.voice_mode(_Ctx()) == "suggest"


def test_bot_data_cache_wins(mode_file):
    mode_file.write_text("auto", encoding="utf-8")
    ctx = _Ctx()
    ctx.bot_data["voice_mode"] = "suggest"  # кэш приоритетнее файла
    assert V.voice_mode(ctx) == "suggest"


def test_set_mode_persists(mode_file):
    ctx = _Ctx()
    V._set_mode(ctx, "auto")
    assert ctx.bot_data["voice_mode"] == "auto"
    assert mode_file.read_text(encoding="utf-8") == "auto"
