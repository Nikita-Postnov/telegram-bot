"""test_id_addon.py — проверка регистрации команды /id."""
import sys
sys.path.insert(0, "/root/telegram_bot")
from telegram.ext import CommandHandler
import id_addon


class _FakeApp:
    def __init__(self):
        self.handlers = []
    def add_handler(self, handler, group=0):
        self.handlers.append((handler, group))


def test_id_command_registered():
    app = _FakeApp()
    id_addon.register(app)
    cmds = [h for h, _g in app.handlers if isinstance(h, CommandHandler)]
    assert any("id" in h.commands for h in cmds), "команда /id должна быть зарегистрирована"
