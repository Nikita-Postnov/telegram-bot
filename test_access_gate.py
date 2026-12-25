"""Единый барьер доступа (access_gate): посторонние, гости, служебные команды."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
import access_gate as G
from telegram.ext import ApplicationHandlerStop

OWNER, GUEST, BDAY, STRANGER = 507121583, 993665110, 555000111, 777000222


@pytest.fixture(autouse=True)
def _users(monkeypatch):
    monkeypatch.setattr(G, "is_allowed", lambda uid, bd: int(uid) in (OWNER, GUEST))
    monkeypatch.setattr(G, "_bday_guest", lambda uid: uid == BDAY)


def upd(uid, text=None, cb=None, inline=False, chat="private"):
    replies = []

    async def reply_text(t, **k):
        replies.append(t)

    async def answer(*a, **k):
        replies.append(("answer", a, k))
    msg = NS(text=text, reply_text=reply_text) if text is not None or cb is None else None
    return NS(effective_user=NS(id=uid) if uid else None, effective_message=msg,
              callback_query=NS(data=cb, answer=answer) if cb is not None else None,
              inline_query=NS(answer=answer) if inline else None,
              effective_chat=NS(type=chat), _replies=replies)


@pytest.mark.parametrize("cmd", ["/backup", "/log", "/server", "/doctor fix", "/stats", "/archive_restore 5",
                                 "/meet_list", "/macro_add x", "/route_aliases", "/words", "/upd",
                                 "/add_guest 1", "/silent_add 3", "/notes_renumber", "/health_on", "/backup@my_bot"])
def test_service_commands_owner_only(cmd):
    assert G.decide(upd(OWNER, cmd), {}) == "pass"
    assert G.decide(upd(GUEST, cmd), {}) == "owner_only"
    assert G.decide(upd(STRANGER, cmd), {}) == "stranger"


@pytest.mark.parametrize("cmd", ["/note купить", "/notes", "/rem 10m чай", "/list", "/todo", "/timer 5",
                                 "/birthdays", "/watch", "/vault", "/route дом", "просто текст"])
def test_guest_personal_commands_pass(cmd):
    assert G.decide(upd(GUEST, cmd), {}) == "pass"


@pytest.mark.parametrize("cb", ["meet:del:1", "macro:del:x", "upd_del:a", "word_refresh:x"])
def test_service_buttons_owner_only(cb):
    assert G.decide(upd(GUEST, cb=cb), {}) == "owner_only"
    assert G.decide(upd(OWNER, cb=cb), {}) == "pass"


def test_bday_guest_only_birthdays():
    assert G.decide(upd(BDAY, "/birthdays"), {}) == "pass"
    assert G.decide(upd(BDAY, "/birthday_add 01.01 Мама"), {}) == "pass"
    assert G.decide(upd(BDAY, cb="bd_confirm:3"), {}) == "pass"
    for t in ("/notes", "/backup", "/list", "привет"):
        assert G.decide(upd(BDAY, t), {}) == "deny", t
    assert G.decide(upd(BDAY, cb="note_del:1"), {}) == "deny"


def test_stranger_blocked_everywhere():
    for u in (upd(STRANGER, "/start"), upd(STRANGER, "привет"), upd(STRANGER, cb="dismiss:1"),
              upd(STRANGER, inline=True)):
        assert G.decide(u, {}) == "stranger"


def test_no_user_passes():
    assert G.decide(upd(None, "x"), {}) == "pass"


def _run(u):
    ctx = NS(application=NS(bot_data={}))
    try:
        asyncio.run(G.gate(u, ctx))
    except ApplicationHandlerStop:
        return "stop"
    return "go"


def test_gate_stops_and_replies():
    u = upd(STRANGER, "/start")
    assert _run(u) == "stop" and "Ваш ID: 777000222" in u._replies[0]
    u = upd(STRANGER, "что-то")
    assert _run(u) == "stop" and u._replies == []            # молчим, не спамим
    u = upd(GUEST, "/backup")
    assert _run(u) == "stop" and "только для владельца" in u._replies[0]
    u = upd(GUEST, cb="meet:del:1")
    assert _run(u) == "stop" and u._replies[0][0] == "answer"
    assert _run(upd(GUEST, "/notes")) == "go"
    assert _run(upd(OWNER, "/backup")) == "go"


def test_gate_registered_first():
    src = open(REPO / "bot.py", encoding="utf-8").read()
    assert src.index("access_gate.register(app)") < src.index("add_handler(TypeHandler(Update, _capture_chat)")

    # Фильтр в своей группе и раньше всех остальных (кроме пульса watchdog, он ничего не делает)
    import glob, re
    groups = {}
    for f in glob.glob(str(REPO / "*.py")):
        if f.endswith(("access_gate.py",)) or "/test_" in f:
            continue
        for g in re.findall(r"group\s*=\s*(-?\d+)", open(f, encoding="utf-8").read()):
            groups.setdefault(int(g), []).append(f.rsplit("/", 1)[1])
    assert G.GATE_GROUP not in groups, groups.get(G.GATE_GROUP)
    early = {g: fs for g, fs in groups.items() if g < G.GATE_GROUP}
    assert set(early) <= {-100} and set(early.get(-100, ["watchdog_addon.py"])) == {"watchdog_addon.py"}, early


def test_owner_only_commands_exist():
    """Опечатка в названии команды = дыра. Все из списка должны реально регистрироваться."""
    import glob, re
    names = set()
    for f in glob.glob(str(REPO / "*.py")):
        names |= set(re.findall(r'CommandHandler\(\s*"([a-z_0-9]+)"', open(f, encoding="utf-8").read()))
    assert G.OWNER_ONLY_COMMANDS <= names, sorted(G.OWNER_ONLY_COMMANDS - names)


def test_real_ptb_dispatch_blocks(monkeypatch):
    """Настоящий Application: обработчик группы 0 не вызывается для чужого /backup."""
    from telegram import Update, Bot
    from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters
    hits = []

    async def h(update, context):
        hits.append(update.effective_user.id)
    app = ApplicationBuilder().token("1:A").build()
    G.register(app)
    app.add_handler(CommandHandler("backup", h))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, h))
    sent = []

    async def fake_send(*a, **k):
        sent.append(k.get("text") or (a[1] if len(a) > 1 else None))
    monkeypatch.setattr(Bot, "send_message", fake_send)

    def mk(uid, text):
        d = {"update_id": 1, "message": {"message_id": 1, "date": 0, "text": text,
             "chat": {"id": uid, "type": "private"}, "from": {"id": uid, "is_bot": False, "first_name": "x"}}}
        if text.startswith("/"):
            d["message"]["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        return Update.de_json(d, app.bot)

    async def go():
        await app.initialize()
        from telegram import User
        app.bot._bot_user = User(1, 'bot', True, username='my_bot')
        for uid, t in ((STRANGER, "/backup"), (GUEST, "/backup"), (STRANGER, "привет"), (GUEST, "привет"), (OWNER, "/backup")):
            await app.process_update(mk(uid, t))
    monkeypatch.setattr(type(app.bot), "initialize", lambda self: asyncio.sleep(0))
    asyncio.run(go())
    assert hits == [GUEST, OWNER], hits
