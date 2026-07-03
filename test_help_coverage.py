import sys, pathlib, tempfile
import help_coverage as HC

def _setup(tmp, handlers_src, help_body):
    d = pathlib.Path(tmp)
    (d / "some_addon.py").write_text(handlers_src, encoding="utf-8")
    (d / "bot_commands.py").write_text(
        "def _build_help_pages():\n    part1 = '\\n'.join([\n" + help_body +
        "\n    ])\n    return [part1]\n\ndef _other():\n    pass\n",
        encoding="utf-8",
    )
    HC.BOT_DIR = d

def t_registered_extracted():
    with tempfile.TemporaryDirectory() as tmp:
        _setup(tmp, 'app.add_handler(CommandHandler("foo", x))\nCommandHandler("bar", y)', '        "/foo — desc",')
        assert HC.registered_commands() == {"foo", "bar"}

def t_documented_extracted():
    with tempfile.TemporaryDirectory() as tmp:
        _setup(tmp, 'CommandHandler("foo", x)', '        "/foo — desc",\n        "/baz 24 — with args",')
        doc = HC.documented_commands()
        assert "foo" in doc and "baz" in doc  # baz с аргументом → имя baz

def t_undocumented_detected():
    with tempfile.TemporaryDirectory() as tmp:
        # bar зарегистрирован, но не в help
        _setup(tmp, 'CommandHandler("foo", x)\nCommandHandler("bar", y)', '        "/foo — desc",')
        rc = HC.main()
        assert rc == 1  # есть дыра (bar)

def t_all_documented_clean():
    with tempfile.TemporaryDirectory() as tmp:
        _setup(tmp, 'CommandHandler("foo", x)', '        "/foo — desc",')
        rc = HC.main()
        assert rc == 0  # всё покрыто

def t_whitelist_excluded():
    with tempfile.TemporaryDirectory() as tmp:
        _setup(tmp, 'CommandHandler("start", x)\nCommandHandler("foo", y)', '        "/foo — desc",')
        rc = HC.main()
        assert rc == 0  # start в WHITELIST, не считается дырой

def t_args_stripped():
    with tempfile.TemporaryDirectory() as tmp:
        _setup(tmp, 'CommandHandler("genpass", x)', '        "/genpass 24 spec — example",')
        # genpass с аргументами в help → документирован
        assert "genpass" in HC.documented_commands()

TESTS = [v for k,v in sorted(globals().items()) if k.startswith("t_")]
if __name__ == "__main__":
    p=f=0
    for fn in TESTS:
        try: fn(); print(f"  PASS  {fn.__name__}"); p+=1
        except AssertionError as e: print(f"  FAIL  {fn.__name__}: {e}"); f+=1
        except Exception as e: print(f"  ERR   {fn.__name__}: {type(e).__name__}: {e}"); f+=1
    print(f"\nИтог: {p} passed, {f} failed")
    sys.exit(1 if f else 0)
