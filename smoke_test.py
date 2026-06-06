#!/usr/bin/env python3
"""Smoke-тест: проверяет, что бот соберётся без ошибок ДО рестарта.
Проверки: синтаксис всех .py, импорт аддонов, сборка app (регистрация команд),
наличие обязательных файлов данных. Код выхода 0 = ок, 1 = есть ошибки."""
import ast
import sys
import asyncio
import warnings
warnings.filterwarnings('ignore')
import glob
import importlib
from pathlib import Path

BASE = Path("/root/telegram_bot")
DATA = BASE / "Data"
errors = []

# [1] Синтаксис всех .py
py_files = sorted(BASE.glob("*.py"))
for f in py_files:
    try:
        ast.parse(f.read_text(encoding="utf-8"))
    except SyntaxError as e:
        errors.append(f"SYNTAX {f.name}:{e.lineno}: {e.msg}")
syn_err = sum(1 for e in errors if e.startswith("SYNTAX"))
print(f"[1] Синтаксис: {len(py_files)} файлов, ошибок: {syn_err}")

# [2] Импорт всех аддонов
sys.path.insert(0, str(BASE))
addons = [f.stem for f in sorted(BASE.glob("*_addon.py"))]
imp_err = 0
for mod in addons:
    try:
        importlib.import_module(mod)
    except Exception as e:
        errors.append(f"IMPORT {mod}: {type(e).__name__}: {e}")
        imp_err += 1
print(f"[2] Импорт аддонов: {len(addons)} модулей, ошибок: {imp_err}")

# [3] Сборка app (dry-run) + подсчёт команд
cmd_count = 0
try:
    import bot
    from telegram.ext import CommandHandler, MessageHandler
    from telegram.ext.filters import BaseFilter
    import re
    async def _build_and_count():
        meet_url = bot.load_or_prompt_meet_url()  # ловит краш пустого/битого meet_url
        app = bot.build_app("123456:DUMMYTOKENDUMMYTOKENDUMMYTOKEN12345")
        app.bot_data["meet_url"] = meet_url
        # повторяем setup()-вызовы из main.py (без polling/network)
        main_src = (BASE / "main.py").read_text(encoding="utf-8")
        setup_mods = re.findall(r"(\w+)\.setup\(app\)", main_src)
        for name in dict.fromkeys(setup_mods):  # уникальные, порядок сохранён
            try:
                mod = importlib.import_module(name)
                mod.setup(app)
            except Exception as e:
                errors.append(f"SETUP {name}: {type(e).__name__}: {e}")
        total = sum(len(hs) for hs in app.handlers.values())
        cmds = set()
        for group in app.handlers.values():
            for h in group:
                if isinstance(h, CommandHandler):
                    cmds |= set(h.commands)
                if isinstance(h, MessageHandler) and not isinstance(h.filters, BaseFilter):
                    _cb = getattr(h.callback, "__name__", repr(h.callback))
                    errors.append(f"BADFILTER {_cb}: filters={type(h.filters).__name__} (not BaseFilter)")
        return total, len(cmds)
    total, cmd_count = asyncio.run(_build_and_count())
    setup_err = sum(1 for e in errors if e.startswith("SETUP"))
    print(f"[3] Сборка app: хендлеров {total}, команд {cmd_count}, ошибок setup: {setup_err}")
except Exception as e:
    errors.append(f"BUILD: {type(e).__name__}: {e}")
    print(f"[3] Сборка app: FAIL — {type(e).__name__}: {e}")

# [4] Обязательные файлы данных
required = ["groq_key.txt", "reminders.db"]
miss = 0
for fn in required:
    if not (DATA / fn).exists():
        errors.append(f"MISSING обязательный Data/{fn}")
        miss += 1
print(f"[4] Файлы данных: обязательных не хватает: {miss}")

print("=" * 42)
if errors:
    print(f"РЕЗУЛЬТАТ: ОШИБОК {len(errors)}")
    for e in errors:
        print("  - " + e)
    sys.exit(1)
else:
    print(f"РЕЗУЛЬТАТ: ВСЁ ОК ({cmd_count} команд)")
    sys.exit(0)
