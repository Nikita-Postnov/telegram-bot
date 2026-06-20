"""\u0422\u0435\u0441\u0442\u044b watchdog: \u0434\u0435\u0442\u0435\u043a\u0442 \u0441\u0435\u0442\u0435\u0432\u044b\u0445 \u043e\u0448\u0438\u0431\u043e\u043a.
\u0417\u0430\u043a\u0440\u044b\u0432\u0430\u044e\u0442 \u0431\u0430\u0433 2026-06-20: PTB \u043e\u0431\u043e\u0440\u0430\u0447\u0438\u0432\u0430\u0435\u0442 httpx.ReadError \u0432 telegram.error.NetworkError,
\u0438\u0437-\u0437\u0430 \u0447\u0435\u0433\u043e isinstance(e, httpx.*) \u043d\u0435 \u0441\u0440\u0430\u0431\u0430\u0442\u044b\u0432\u0430\u043b \u0438 \u043f\u0440\u043e\u0433\u0440\u0435\u0432\u043e\u0447\u043d\u044b\u0439 \u0440\u0435\u0442\u0440\u0430\u0439 \u043f\u0440\u043e\u043f\u0443\u0441\u043a\u0430\u043b\u0441\u044f.

\u0417\u0430\u043f\u0443\u0441\u043a:
    cd /root/telegram_bot && ./venv/bin/python -m pytest test_watchdog.py -v
"""
import sys
sys.path.insert(0, "/root/telegram_bot")

import httpx
from telegram.error import NetworkError, TimedOut

from watchdog_addon import _is_network_error


class TestIsNetworkError:
    def test_httpx_read_error(self):
        assert _is_network_error(httpx.ReadError("boom")) is True

    def test_httpx_connect_error(self):
        assert _is_network_error(httpx.ConnectError("boom")) is True

    def test_httpx_connect_timeout(self):
        assert _is_network_error(httpx.ConnectTimeout("boom")) is True

    def test_ptb_network_error_wrapping_httpx(self):
        # \u0413\u043b\u0430\u0432\u043d\u044b\u0439 \u0440\u0435\u0433\u0440\u0435\u0441\u0441-\u0433\u0430\u0440\u0434: PTB \u043e\u0431\u0451\u0440\u0442\u043a\u0430 \u0434\u043e\u043b\u0436\u043d\u0430 \u043b\u043e\u0432\u0438\u0442\u044c\u0441\u044f
        assert _is_network_error(NetworkError("httpx.ReadError: ")) is True

    def test_ptb_timed_out(self):
        assert _is_network_error(TimedOut("Timed out")) is True

    def test_by_message_text(self):
        # \u0434\u0430\u0436\u0435 \u043e\u0431\u044b\u0447\u043d\u043e\u0435 \u0438\u0441\u043a\u043b\u044e\u0447\u0435\u043d\u0438\u0435 \u0441 \u0441\u0435\u0442\u0435\u0432\u044b\u043c \u0442\u0435\u043a\u0441\u0442\u043e\u043c
        assert _is_network_error(Exception("Connection reset by peer")) is True

    def test_non_network_error_is_false(self):
        assert _is_network_error(ValueError("bad value")) is False

    def test_keyerror_is_false(self):
        assert _is_network_error(KeyError("missing")) is False
