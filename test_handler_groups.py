"""Регресс-тесты на порядок и фильтры текстовых хендлеров.
Закрывают два бага из сессии 2026-06-19:
  1. forward_addon ловил голый filters.TEXT в group=-3 и глотал свободный текст
     (напоминания не доходили до парсера). Должен быть filters.FORWARDED.
  2. on_quick_text (quick_addon) оказывался ПОЗЖЕ template._on_text_topic,
     из-за чего /q voice-flow ломался. quick должен быть в группе РАНЬШЕ template.

Запуск:
    cd /root/telegram_bot && ./venv/bin/python -m pytest test_handler_groups.py -v
"""
import sys
sys.path.insert(0, "/root/telegram_bot")

from telegram.ext import filters as tg_filters


class _FakeApp:
    """Ловит add_handler(handler, group=...) для инспекции регистрации."""
    def __init__(self):
        self.handlers = []  # список (handler, group)

    def add_handler(self, handler, group=0):
        self.handlers.append((handler, group))


def _collect(setup_fn):
    app = _FakeApp()
    setup_fn(app)
    return app.handlers


class TestForwardFilter:
    def test_forward_handler_requires_forwarded(self):
        """on_forward не должен ловить голый TEXT — иначе глотает все сообщения."""
        import forward_addon
        handlers = _collect(forward_addon.setup)
        # ищем MessageHandler-ы
        msg_handlers = [h for h, g in handlers if h.__class__.__name__ == "MessageHandler"]
        assert msg_handlers, "forward_addon не зарегистрировал ни одного MessageHandler"
        # хотя бы один фильтр должен ссылаться на FORWARDED
        joined = " ".join(repr(h.filters) for h in msg_handlers)
        assert "Forwarded" in joined or "FORWARDED" in joined, (
            f"forward_addon должен фильтровать FORWARDED, а не голый TEXT. filters={joined}"
        )


class TestQuickBeforeTemplate:
    def test_quick_text_group_before_template(self):
        """on_quick_text должен регистрироваться в группе РАНЬШЕ (меньше) template._on_text_topic."""
        import quick_addon, template_addon

        q_handlers = _collect(quick_addon.setup)
        t_handlers = _collect(template_addon.setup)

        def _text_group(handlers, fn_name):
            groups = []
            for h, g in handlers:
                cb = getattr(h, "callback", None)
                if cb is not None and getattr(cb, "__name__", "") == fn_name:
                    groups.append(g)
            return groups

        q_groups = _text_group(q_handlers, "on_quick_text")
        t_groups = _text_group(t_handlers, "_on_text_topic")

        assert q_groups, "on_quick_text не найден в quick_addon.setup"
        assert t_groups, "_on_text_topic не найден в template_addon.setup"
        assert min(q_groups) < min(t_groups), (
            f"on_quick_text (group={min(q_groups)}) должен быть РАНЬШЕ "
            f"template._on_text_topic (group={min(t_groups)})"
        )
