"""
conftest.py — общие фикстуры для всех тестов.

Главное: глушим AI-fallback парсера (_ai_parse_when_and_text), который при
провале regex ходит в Groq. В юнит-тестах это вредно — недетерминизм (ответ
LLM), зависимость от сети/proxychains, трата API-лимита. Из-за него
test_no_text_raises был flaky: иногда Groq возвращал непустой text, и
ожидаемый ValueError не пробрасывался.

Фикстура autouse=True применяется ко ВСЕМ тестам автоматически.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _storage_scope(monkeypatch, tmp_path):
    import json_storage
    from pathlib import Path
    allocate = json_storage.allocate_id
    production_data = (Path(__file__).resolve().parent / "Data").resolve()
    def isolated_id(records, sequence_path):
        sequence_path = Path(sequence_path)
        if sequence_path.parent.resolve() == production_data:
            sequence_path = tmp_path / sequence_path.name
        return allocate(records, sequence_path)
    monkeypatch.setattr(json_storage, "allocate_id", isolated_id)
    token = json_storage.begin_request()
    yield
    json_storage.end_request(token)


@pytest.fixture(autouse=True)
def _no_ai_parser(monkeypatch):
    """Отключает AI-fallback в bot_parsers: regex-логика тестируется чисто,
    без сетевых вызовов в Groq. Возвращает None = 'AI недоступен'."""
    try:
        import bot_parsers
        monkeypatch.setattr(
            bot_parsers, "_ai_parse_when_and_text",
            lambda *a, **k: None,
            raising=False,
        )
    except Exception:
        # если модуль не импортируется в этом тесте — не мешаем
        pass
    yield
