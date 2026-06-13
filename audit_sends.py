"""Аудит исходящих сообщений (только читает):
 1) parse_mode-мины: send/edit с Markdown/HTML и динамическим неэкранированным текстом
 2) длинные сообщения: отправка переменных-кандидатов на >4096 (AI-вывод и т.п.)
 3) edit без try: правки сообщений вне try (особенно в except — error-путь)
Запуск: python3 audit_sends.py"""
import ast
from pathlib import Path
from collections import Counter

ROOT = Path("/root/telegram_bot")
SEND = {"reply_text", "edit_text", "send_message", "edit_message_text",
        "reply_html", "reply_markdown", "reply_markdown_v2", "answer",
        "send_to_context", "edit_message_caption", "reply_photo"}
EDIT = {"edit_text", "edit_message_text", "edit_message_reply_markup", "edit_message_caption"}
ESCAPE = ("escape_md", "escape_markdown", "_safe_html", "html.escape", "_esc", "quote_html")
LONG_VARS = {"summary", "result", "answer", "response", "reply", "out", "content",
             "text", "body", "resp", "full", "output", "data", "msg_text", "report"}

def fname(call):
    f = call.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return None

def src(n):
    try:
        return ast.unparse(n)
    except Exception:
        return "?"

def pm_value(call):
    for kw in call.keywords:
        if kw.arg == "parse_mode":
            v = kw.value
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                return v.value
            if isinstance(v, ast.Attribute):
                return v.attr  # ParseMode.MARKDOWN -> MARKDOWN
    return None

mines, longs = [], []
edit_total = 0
edit_unguarded, edit_in_except = [], []

for f in sorted(ROOT.glob("*.py")):
    if f.name.startswith(("test_", "audit_", "smoke")):
        continue
    try:
        tree = ast.parse(f.read_text(encoding="utf-8"))
    except Exception:
        continue

    # guarded / in-except множества
    guarded, in_except = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            for st in node.body:
                for d in ast.walk(st):
                    guarded.add(id(d))
            for h in node.handlers:
                for st in h.body:
                    for d in ast.walk(st):
                        in_except.add(id(d))

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = fname(node)
        if fn not in SEND:
            continue
        text_arg = node.args[0] if node.args else None

        # 1) parse_mode-мины
        pm = pm_value(node)
        if pm and pm.upper() in ("MARKDOWN", "MARKDOWNV2", "MARKDOWN_V2", "HTML"):
            if text_arg is not None and not isinstance(text_arg, ast.Constant):
                s = src(text_arg)
                if not any(e in s for e in ESCAPE):
                    mines.append((f.name, node.lineno, pm, s[:70]))

        # 2) длинные: текст — переменная-кандидат
        if isinstance(text_arg, ast.Name) and text_arg.id in LONG_VARS:
            longs.append((f.name, node.lineno, text_arg.id))
        elif isinstance(text_arg, ast.JoinedStr):
            # f-строка, содержащая такую переменную
            names = {n.id for n in ast.walk(text_arg) if isinstance(n, ast.Name)}
            hit = names & LONG_VARS
            if hit:
                longs.append((f.name, node.lineno, "f-str:" + ",".join(sorted(hit))))

        # 3) edit без try
        if fn in EDIT:
            edit_total += 1
            if id(node) not in guarded:
                if id(node) in in_except:
                    edit_in_except.append((f.name, node.lineno))
                else:
                    edit_unguarded.append((f.name, node.lineno))

print(f"=== 1) parse_mode-мины: {len(mines)} ===")
for fn, ln, pm, s in mines[:30]:
    print(f"  {fn}:{ln} [{pm}] {s}")

print(f"\n=== 2) длинные сообщения (кандидаты): {len(longs)} ===")
cl = Counter(fn for fn, _, _ in longs)
for fn, cnt in cl.most_common(15):
    exa = [f"{l}:{v}" for f2, l, v in longs if f2 == fn][:4]
    print(f"  {fn}: {cnt}  ({', '.join(exa)})")

print(f"\n=== 3) edit вне try: всего edit={edit_total} | вне try={len(edit_unguarded)+len(edit_in_except)} ===")
print(f"  -- в except (error-путь, как сегодняшний баг): {len(edit_in_except)} --")
for fn, ln in edit_in_except[:25]:
    print(f"    {fn}:{ln}")
print(f"  -- прочие вне try: {len(edit_unguarded)} (топ по файлам) --")
cu = Counter(fn for fn, _ in edit_unguarded)
for fn, cnt in cu.most_common(10):
    print(f"    {fn}: {cnt}")
