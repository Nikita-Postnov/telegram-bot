#!/usr/bin/env python3
"""
help_coverage.py — сверяет зарегистрированные команды (CommandHandler) с
упомянутыми в тексте /help (_build_help_pages в bot_commands.py).

Печатает:
  • команды БЕЗ документации в help (главная цель),
  • устаревшие упоминания (в help есть, но не зарегистрированы) — опц.
exit 1 если есть недокументированные (кроме whitelist).

Читает исходники регэкспом (без импорта — не тянет telegram-зависимости).
"""
from __future__ import annotations
import re
import sys
import pathlib

BOT_DIR = pathlib.Path("/root/telegram_bot")

# Команды, которые НАМЕРЕННО не документируем в /help (служебные/скрытые/алиасы).
# Алиасы: passgen=genpass и т.п. — упомянуты внутри строки родителя, регэксп их поймает,
# но на всякий добавляем очевидные служебные.
WHITELIST = {
    "start", "start_inline",   # точки входа, не команды в справке
    "help",                    # самоочевидна, отдельная строка в справке избыточна
}

# Токены, которые попадают в 🟡 (в help-тексте есть, но не команды): плейсхолдеры
# в примерах и имена скриптов. Не считаем устаревшими.
STALE_ALLOW = {"cmd1", "cmd2", "diagnose_all"}


def registered_commands() -> set[str]:
    cmds = set()
    rx = re.compile(r'CommandHandler\(\s*["\']([a-z_0-9]+)["\']')
    for f in BOT_DIR.glob("*.py"):
        if f.name.startswith("test_") or f.name == "help_coverage.py":
            continue  # не сканируем тесты (их фикстуры содержат фейковые CommandHandler)
        try:
            txt = f.read_text(encoding="utf-8")
        except Exception:
            continue
        cmds.update(rx.findall(txt))
    return cmds


def documented_commands() -> set[str]:
    """Все /команды, упомянутые в _build_help_pages (по исходнику bot_commands.py).
    Берём имя команды = первое слово после '/' (аргументы отсекаются)."""
    src = (BOT_DIR / "bot_commands.py").read_text(encoding="utf-8")
    # вырезаем тело _build_help_pages (от def до следующего def на верхнем уровне)
    m = re.search(r'def _build_help_pages\(\).*?(?=\ndef )', src, re.S)
    body = m.group(0) if m else src
    # Команда = /слово, перед которым НЕ буква/цифра/точка/слэш — это отсекает
    # ложные хиты из URL (habr.com/ru → .com/ru, post/12345) при этом ловит команды
    # и в начале строки, и в примерах ("голосом: /remember ...", "| /cmd |").
    # len>=2 НЕ фильтруем: односимвольные команды реальны (/q). Отсекаем только
    # чисто цифровые токены (/1, /20 — это аргументы примеров).
    doc = set()
    for mm in re.finditer(r'(?<![\w./])/([a-z0-9][a-z_0-9]*)', body):
        c = mm.group(1)
        if not c.isdigit():
            doc.add(c)
    return doc


def main() -> int:
    reg = registered_commands()
    doc = documented_commands()

    undocumented = sorted((reg - doc) - WHITELIST)
    stale = sorted(doc - reg - WHITELIST - STALE_ALLOW)  # в help есть, не зарегистрировано

    print(f"Зарегистрировано команд: {len(reg)}")
    covered = len((reg & doc) | (reg & WHITELIST))
    print(f"Упомянуто в /help:       {covered} из {len(reg)}")
    print()

    if undocumented:
        print(f"🔴 НЕ задокументированы в /help ({len(undocumented)}):")
        for c in undocumented:
            print(f"   /{c}")
    else:
        print("✅ Все зарегистрированные команды упомянуты в /help.")

    if stale:
        print(f"\n🟡 В /help есть, но НЕ зарегистрированы ({len(stale)}) — опечатки/устаревшее:")
        for c in stale:
            print(f"   /{c}")

    return 1 if undocumented else 0


if __name__ == "__main__":
    sys.exit(main())
