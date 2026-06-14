#!/usr/bin/env python3
# "через минуту/час/день/секунду" без числа = 1 единица.
# Правит _parse_natural_regex в bot_parsers.py: добавляет ветки голых единиц
# ПЕРЕД числовой веткой (где int(args[1]) падал на слове).
import ast, sys, time, pathlib

BASE = pathlib.Path("/root/telegram_bot")
STAMP = time.strftime("%Y%m%d_%H%M%S")

PATCHES = [
    ("bot_parsers.py",
     '        if RE_MONTH_UNIT_RU.match(args[1]) or RE_MONTH_UNIT_EN.match(args[1]):\n'
     '            return _finalize(now_local + timedelta(days=30), args[2:])\n\n'
     '    # через/in N единиц text',
     '        if RE_MONTH_UNIT_RU.match(args[1]) or RE_MONTH_UNIT_EN.match(args[1]):\n'
     '            return _finalize(now_local + timedelta(days=30), args[2:])\n\n'
     '        # через секунду/минуту/час/день без числа = 1 единица (NEW)\n'
     '        _u1 = args[1].lower()\n'
     '        if _u1.startswith("секунд") or _u1.startswith("sec"):\n'
     '            return _finalize(now_local + timedelta(seconds=1), args[2:])\n'
     '        if _u1.startswith("минут") or _u1.startswith("min"):\n'
     '            return _finalize(now_local + timedelta(minutes=1), args[2:])\n'
     '        if _u1.startswith("час") or _u1.startswith("hour"):\n'
     '            return _finalize(now_local + timedelta(hours=1), args[2:])\n'
     '        if _u1.startswith("ден") or _u1.startswith("дн") or _u1.startswith("сут") or _u1.startswith("day"):\n'
     '            return _finalize(now_local + timedelta(days=1), args[2:])\n\n'
     '    # через/in N единиц text',
     "bot_parsers: bare-unit = 1 (минуту/час/день/секунду)"),
]

def main():
    staged = {}
    print("=== Проверка анкеров ===")
    for f, old, new, label in PATCHES:
        p = BASE / f
        if not p.exists():
            print(f"!! НЕТ ФАЙЛА: {p}"); sys.exit(1)
        src = staged.get(f, p.read_text(encoding="utf-8"))
        c = src.count(old)
        print(f"[{f}] {label}: matched={c}")
        if c != 1:
            print("  !! ожидалось matched=1 — ПРЕРЫВАЮ, ничего не записано.")
            sys.exit(1)
        staged[f] = src.replace(old, new, 1)

    for f, src in staged.items():
        try:
            ast.parse(src)
        except SyntaxError as e:
            print(f"  !! ast.parse({f}) FAILED: {e} — ПРЕРЫВАЮ."); sys.exit(1)

    print("\n=== Запись (с бэкапами) ===")
    for f, src in staged.items():
        p = BASE / f
        bak = p.with_suffix(p.suffix + f".bak.{STAMP}")
        bak.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        p.write_text(src, encoding="utf-8")
        print(f"OK  {f}   (backup: {bak.name})")
    print("\nГотово. Дальше: рестарт + проверка '/rem через минуту тест'.")

if __name__ == "__main__":
    main()
