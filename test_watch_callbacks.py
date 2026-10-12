"""Real callback functions and registration, without bot-runtime dependencies."""
import ast
import __future__
import asyncio
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import watch_core as W


def functions(path, names, namespace, constants=()):
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    nodes = [node for node in tree.body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
             or isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in constants for target in node.targets)]
    assert {node.name for node in nodes if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))} == set(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec',
                 flags=__future__.annotations.compiler_flag, dont_inherit=True), namespace)


class Handler:
    def __init__(self, callback, pattern=None):
        self.callback = callback
        self.pattern = re.compile(pattern) if pattern else None


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(W, 'DB_PATH', tmp_path / 'watch.db')
    handlers = {}
    app = SimpleNamespace(job_queue=None, bot_data={}, add_handler=lambda handler, group=0: handlers.setdefault(group, []).append(handler))
    ns = {'W': W, 'asyncio': asyncio, 'log': logging.getLogger('watch-test'),
          'config': SimpleNamespace(DB_PATH=W.DB_PATH), 'is_allowed': lambda uid, data: uid in (1, 2),
          'Btn': lambda text, **values: SimpleNamespace(text=text, **values),
          'Kb': lambda rows: SimpleNamespace(inline_keyboard=rows),
          'CallbackQueryHandler': Handler, 'CommandHandler': lambda *_: None,
          'cmd_watch': None, 'cmd_watches': None, '_safe_answer': AsyncMock()}
    root = Path(__file__).parent
    functions(root / 'bot_callbacks.py', ['on_callback'], ns)
    handlers[0] = [Handler(ns['on_callback'])]
    functions(root / 'watch_addon.py', ['_esc', 'render_card', 'card_kb', 'render_list', 'cb_watch', 'register'], ns, ['USAGE', 'TICK_SEC'])
    ns['register'](app)
    with W._connect() as db:
        wid = db.execute("INSERT INTO watchers(uid,url,title,mode,created_at) VALUES(1,'https://shop.test/x','Товар','price',1)").lastrowid
    return ns, app, handlers, wid


def dispatch(app, handlers, uid, data):
    query = SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid), answer=AsyncMock(), edit_message_text=AsyncMock())
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=uid), effective_user=query.from_user)
    context = SimpleNamespace(application=app, bot_data=app.bot_data)
    async def run():
        # PTB runs only the first matching handler within each group.
        for group in sorted(handlers):
            for handler in handlers[group]:
                if handler is not None and (handler.pattern is None or handler.pattern.match(data)):
                    await handler.callback(update, context)
                    break
    asyncio.run(run())
    return query


def test_watch_notification_opens_card_once_instead_of_unknown_action(runtime):
    ns, app, handlers, wid = runtime
    assert [handler for handler in handlers[-1] if handler is not None][0].pattern.pattern == '^wt:'
    query = dispatch(app, handlers, 1, f'wt:open:{wid}')
    query.answer.assert_awaited_once_with()
    query.edit_message_text.assert_awaited_once()
    assert 'Товар' in query.edit_message_text.await_args.args[0]
    ns['_safe_answer'].assert_not_awaited()


@pytest.mark.parametrize('action', ['all', 'off', 'on', 'del'])
def test_other_watch_actions_are_not_swallowed_by_generic_handler(runtime, action):
    ns, app, handlers, wid = runtime
    query = dispatch(app, handlers, 1, 'wt:all' if action == 'all' else f'wt:{action}:{wid}')
    query.answer.assert_awaited_once()
    query.edit_message_text.assert_awaited_once()
    ns['_safe_answer'].assert_not_awaited()


def test_another_users_watcher_cannot_be_opened(runtime):
    ns, app, handlers, wid = runtime
    query = dispatch(app, handlers, 2, f'wt:open:{wid}')
    query.answer.assert_awaited_once_with('Сторож не найден', show_alert=True)
    query.edit_message_text.assert_not_awaited()
    ns['_safe_answer'].assert_not_awaited()
