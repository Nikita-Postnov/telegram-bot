"""_testkit.py — песочница для тестов, которые гоняют НАСТОЯЩЕЕ приложение бота (все команды, кнопки, текст).

Тесты идут и на сервере (в ~/gitpush.sh), поэтому песочница обязана:
  • не читать и не трогать настоящие данные: всё под …/telegram_bot/Data подменяется временной папкой
    с подготовленным набором данных; любая запись вне /tmp уходит в «теневую» папку (настоящие файлы целы);
  • не ходить в сеть (Telegram, Groq, сайты, даже 127.0.0.1 — там живые сервисы);
  • не запускать процессы (systemctl, git, рестарты) и не завершать процесс (os._exit, execv, kill).
Бот получает поддельный Bot: всё, что он «отправил», записывается и проверяется тестом.
"""
from __future__ import annotations

import asyncio
import builtins
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

BOT_DIR = Path(__file__).resolve().parent
O, X, Z = 507121583, 993665110, 111222333        # владелец, гость (зарегистрирован), посторонний
OWNER_SECRET = "тестовый-маркер-владельца"            # во всех данных владельца; гостю/постороннему не должен попасть
# Synthetic marker and intentionally invalid token for offline tests only.
TEST_BOT_TOKEN = "123456789" + ":" + "unit-test-placeholder"
GUEST_TEXT = "запись-гостя"

_DATA_PREFIXES = sorted({"/root/telegram_bot/Data", str(BOT_DIR / "Data")}, key=len, reverse=True)
_SAFE_PREFIXES = ("/tmp", tempfile.gettempdir(), "/dev/", "/proc/", "/sys/")


AI_HOSTS = ("api.groq.com", "openrouter.ai", "api.openai.com")
# ИИ отвечает «как живой»: со спецсимволами, которые ломают HTML/Markdown, если их не экранировать
AI_TEXT = "Ответ ИИ: 1 < 2 & 3 > 2, snake_case, *звезда*, [скобка и `код"
AI_JSON = ('{"items": [], "ideas": ["Книга"], "text": "Ответ ИИ < & _", "ok": true, "type": "note", "when": null, '
           '"answer": "Ответ ИИ", "summary": "Кратко < & _", "title": "Заголовок", '
           '"definition": "значение <слова> & snake_case *x*", "example": "пример_1 < 2", "synonyms": ["a_b", "<c>"], '
           '"original": "слово_1", "correct": false, "variants": ["вар_1", "<вар>"], "comment": "коммент *x* _y_"}')
AI_WHISPER_TEXT = "напомни завтра в 9 позвонить маме"


def _ai_classify(prompt):
    """Как модель: разложить сообщение на note/reminder/todo по смыслу (для catchall_addon)."""
    import re
    m = re.search(r'Текст: "(.*)"', prompt, re.S)
    t = (m.group(1) if m else prompt).lower()
    typ = "reminder" if re.search(r"напомни|завтра|через|утром|вечером|в \d", t) else \
        "todo" if re.search(r"купить|сделать|починить|позвонить|написать|задача", t) else "note"
    return json.dumps({"type": typ, "text": m.group(1) if m else ""}, ensure_ascii=False)


def _ai_when(prompt):
    """Как модель: «напомни завтра в 10 купить хлеб» → дата/время/текст (для ИИ-разбора напоминаний)."""
    import re
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    msg = prompt.rsplit("\n", 1)[-1].lower()
    day = now + timedelta(days=1 if "завтра" in msg else 0)
    m = re.search(r"\bв (\d{1,2})(?::(\d{2}))?", msg)
    hh, mm = (int(m.group(1)), int(m.group(2) or 0)) if m else (9, 0)
    text = re.sub(r"напомни(те)?|завтра|сегодня|\bв \d{1,2}(:\d{2})?", " ", msg)
    return json.dumps({"text": " ".join(text.split()) or "напоминание", "year": day.year, "month": day.month,
                       "day": day.day, "hour": hh, "minute": mm, "past": False}, ensure_ascii=False)


class Sandbox:
    """Устанавливается через pytest monkeypatch; снимается им же автоматически."""

    def __init__(self, monkeypatch, root: Path):
        self.mp = monkeypatch
        self.root = Path(root)
        self.data = self.root / "Data"
        self.shadow = self.root / "shadow"
        self.data.mkdir(parents=True, exist_ok=True)
        self.shadow.mkdir(parents=True, exist_ok=True)
        self.blocked_net: list = []
        self.procs: list = []
        self.ai_calls: list = []
        self.ai_rules: list = [(lambda p: "Определи тип сообщения" in p, _ai_classify),
                               (lambda p: "date/time parser for reminders" in p, _ai_when)]

    # ── пути ──
    def _abs(self, p) -> str | None:
        if isinstance(p, int):
            return None
        if isinstance(p, bytes):
            p = p.decode("utf-8", "replace")
        try:
            p = os.fspath(p)
        except TypeError:
            return None
        if not isinstance(p, str) or not p or p == ":memory:" or p.startswith("file:"):
            return None
        return os.path.normpath(p if os.path.isabs(p) else os.path.join(self._cwd(), p))

    def _cwd(self):
        return self._orig_getcwd()

    def _in_data(self, a: str) -> str | None:
        for pre in _DATA_PREFIXES:
            if a == pre or a.startswith(pre + "/"):
                return str(self.data) + a[len(pre):]
        return None

    def _safe(self, a: str) -> bool:
        return a.startswith(str(self.root)) or a.startswith(_SAFE_PREFIXES)

    def _shadow_of(self, a: str) -> str:
        return str(self.shadow) + a

    def map_read(self, p):
        a = self._abs(p)
        if a is None:
            return p
        d = self._in_data(a)
        if d is not None:
            return d
        if not self._safe(a):
            s = self._shadow_of(a)
            if os.path.lexists(s):
                return s
        return p

    def map_write(self, p):
        a = self._abs(p)
        if a is None:
            return p
        d = self._in_data(a)
        if d is not None:
            return d
        if self._safe(a):
            return p
        s = self._shadow_of(a)
        if not os.path.lexists(s):
            os.makedirs(os.path.dirname(s), exist_ok=True)
            if self._orig_isfile(a):
                shutil.copy2(a, s)      # дописывание/правка — с копии настоящего файла
            elif self._orig_isdir(a):
                os.makedirs(s, exist_ok=True)
        return s

    # ── установка ──
    def install(self):
        mp = self.mp
        self._isolate_module_state()
        self._orig_getcwd = os.getcwd
        self._orig_isfile = os.path.isfile
        self._orig_isdir = os.path.isdir
        _open = builtins.open
        _os_open = os.open
        sb = self

        def _is_write(mode, flags=0):
            return any(c in str(mode) for c in "wax+") or bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC))

        def fake_open(file, mode="r", *a, **k):
            return _open(sb.map_write(file) if _is_write(mode) else sb.map_read(file), mode, *a, **k)

        def fake_os_open(path, flags, *a, **k):
            if k.get("dir_fd") is not None:
                return _os_open(path, flags, *a, **k)
            return _os_open(sb.map_write(path) if _is_write("", flags) else sb.map_read(path), flags, *a, **k)

        mp.setattr(builtins, "open", fake_open)
        mp.setattr(io, "open", fake_open)
        mp.setattr(os, "open", fake_os_open)

        def wrap_read(fn):
            def w(path, *a, **k):
                if k.get("dir_fd") is not None:
                    return fn(path, *a, **k)
                return fn(sb.map_read(path), *a, **k)
            return w

        def wrap_write(fn):
            def w(path, *a, **k):
                if k.get("dir_fd") is not None:
                    return fn(path, *a, **k)
                return fn(sb.map_write(path), *a, **k)
            return w

        for name in ("stat", "lstat", "listdir", "scandir", "access", "readlink"):
            mp.setattr(os, name, wrap_read(getattr(os, name)))
        for name in ("mkdir", "makedirs", "rmdir", "chmod", "utime", "truncate"):
            mp.setattr(os, name, wrap_write(getattr(os, name)))

        _remove = os.remove

        def fake_remove(path, *a, **k):
            if k.get("dir_fd") is not None:
                return _remove(path, *a, **k)
            a_ = sb._abs(path)
            if a_ is not None and not sb._safe(a_) and sb._in_data(a_) is None:
                s = sb._shadow_of(a_)
                if not os.path.lexists(s):
                    return None             # «удалили» настоящий файл — делаем вид
                return _remove(s)
            return _remove(sb.map_write(path), *a, **k)
        mp.setattr(os, "remove", fake_remove)
        mp.setattr(os, "unlink", fake_remove)

        _rename, _replace = os.rename, os.replace

        def two(fn):
            def w(src, dst, *a, **k):
                if k.get("src_dir_fd") is not None or k.get("dst_dir_fd") is not None:
                    return fn(src, dst, *a, **k)
                return fn(sb.map_write(src), sb.map_write(dst), *a, **k)
            return w
        mp.setattr(os, "rename", two(_rename))
        mp.setattr(os, "replace", two(_replace))
        mp.setattr(os, "symlink", lambda src, dst, *a, **k: None)
        mp.setattr(os, "link", lambda src, dst, *a, **k: None)

        _connect = sqlite3.connect

        def fake_connect(database, *a, **k):
            # SQLite file: URIs must follow the same redirection as plain
            # paths. Preserve read-only mode; never let a file URI bypass it.
            from urllib.parse import urlsplit, parse_qs, unquote
            try:
                raw = os.fsdecode(database)
            except TypeError:
                return _connect(sb.map_write(database), *a, **k)
            if raw.startswith("file:"):
                uri = urlsplit(raw)
                if uri.netloc not in ("", "localhost"):
                    raise ValueError("Nonlocal SQLite URI blocked in sandbox")
                flags = parse_qs(uri.query)
                if uri.path == ":memory:" or flags.get("mode") == ["memory"]:
                    return _connect(database, *a, **k)
                mapped = Path(sb.map_write(unquote(uri.path))).absolute().as_uri()
                if uri.query:
                    mapped += "?" + uri.query
                k["uri"] = True
                return _connect(mapped, *a, **k)
            return _connect(sb.map_write(database), *a, **k)
        mp.setattr(sqlite3, "connect", fake_connect)

        # ── сеть ──
        def no_net(*a, **k):
            sb.blocked_net.append(a[:2])
            raise OSError("сеть в тестах выключена")
        _Sock = socket.socket

        class GuardedSocket(_Sock):
            """Сетевой сокет (IPv4/IPv6) не создаётся вовсе — иначе ретраи плодят дескрипторы.
            Локальные (AF_UNIX, socketpair у asyncio) — можно."""
            def __init__(self, family=-1, type=-1, proto=-1, fileno=None):
                if fileno is None and family in (socket.AF_INET, socket.AF_INET6, -1):
                    no_net("socket", family)
                super().__init__(family, type, proto, fileno)
        mp.setattr(socket, "socket", GuardedSocket)
        def no_dns(*a, **k):
            sb.blocked_net.append(a[:2])
            raise socket.gaierror(socket.EAI_NONAME, "сеть в тестах выключена")
        mp.setattr(socket, "create_connection", no_net)
        mp.setattr(socket, "getaddrinfo", no_dns)

        async def no_net_async(*a, **k):
            no_net(*a)

        async def no_dns_async(*a, **k):
            no_dns(*a)
        import asyncio.base_events as _be
        mp.setattr(_be.BaseEventLoop, "create_connection", lambda self, *a, **k: no_net_async(*a))
        mp.setattr(_be.BaseEventLoop, "getaddrinfo", lambda self, *a, **k: no_dns_async(*a))

        # ── HTTP: ИИ (Groq/OpenRouter/OpenAI) отвечает заготовкой, остальное — «нет сети» ──
        try:
            import httpx

            def fake_http(request):
                host, path = request.url.host or "", request.url.path or ""
                if host.endswith(AI_HOSTS):
                    if "audio/transcriptions" in path or "audio/translations" in path:
                        sb.ai_calls.append(("whisper", ""))
                        return httpx.Response(200, json={"text": AI_WHISPER_TEXT}, request=request)
                    if "chat/completions" in path or path.endswith("/completions"):
                        try:
                            body = json.loads(request.content or b"{}")
                        except Exception:
                            body = {}
                        prompt = " ".join(str(m.get("content")) for m in body.get("messages", []) if isinstance(m, dict))
                        want_json = bool(body.get("response_format")) or "json" in prompt.lower()
                        content = AI_JSON if want_json else AI_TEXT
                        for match, reply in sb.ai_rules:          # «умные» ответы для известных промптов
                            if match(prompt):
                                content = reply(prompt)
                                break
                        sb.ai_calls.append(("chat", prompt[:200]))
                        return httpx.Response(200, request=request, json={
                            "id": "chatcmpl-test", "object": "chat.completion", "created": 0,
                            "model": body.get("model", "test"), "choices": [{"index": 0, "finish_reason": "stop",
                                                                             "message": {"role": "assistant", "content": content}}],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
                sb.blocked_net.append((host, path))
                raise httpx.ConnectError("сеть в тестах выключена", request=request)

            async def fake_ahttp(self, request):
                return fake_http(request)
            mp.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: fake_http(request))
            mp.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_ahttp)
        except Exception:
            pass

        # ── процессы ──
        def fake_completed(args=None, *a, **k):
            sb.procs.append(args)
            out = "" if k.get("text") or k.get("universal_newlines") or k.get("encoding") else b""
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr=out)

        class FakePopen:
            def __init__(self, args=None, *a, **k):
                sb.procs.append(args)
                txt = k.get("text") or k.get("universal_newlines") or k.get("encoding")
                self.args, self.returncode, self.pid = args, 0, 4242
                self.stdout = io.StringIO("") if txt else io.BytesIO(b"")
                self.stderr = io.StringIO("") if txt else io.BytesIO(b"")
                self.stdin = io.BytesIO()

            def communicate(self, *a, **k):
                return self.stdout.read(), self.stderr.read()

            def wait(self, *a, **k):
                return 0

            def poll(self):
                return 0

            def kill(self):
                pass

            terminate = kill

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        mp.setattr(subprocess, "run", fake_completed)
        mp.setattr(subprocess, "Popen", FakePopen)
        mp.setattr(subprocess, "call", lambda *a, **k: (sb.procs.append(a[:1]), 0)[1])
        mp.setattr(subprocess, "check_call", lambda *a, **k: (sb.procs.append(a[:1]), 0)[1])
        mp.setattr(subprocess, "check_output", lambda *a, **k: (sb.procs.append(a[:1]),
                                                                 "" if k.get("text") or k.get("universal_newlines") else b"")[1])
        mp.setattr(subprocess, "getoutput", lambda *a, **k: (sb.procs.append(a[:1]), "")[1])
        mp.setattr(subprocess, "getstatusoutput", lambda *a, **k: (sb.procs.append(a[:1]), (0, ""))[1])
        mp.setattr(os, "system", lambda *a, **k: (sb.procs.append(a[:1]), 0)[1])
        mp.setattr(os, "popen", lambda *a, **k: (sb.procs.append(a[:1]), io.StringIO(""))[1])

        class FakeAProc:
            returncode = 0
            pid = 4242

            def __init__(self):
                self.stdout = asyncio.StreamReader()
                self.stdout.feed_eof()
                self.stderr = asyncio.StreamReader()
                self.stderr.feed_eof()
                self.stdin = MagicMock()

            async def communicate(self, *a, **k):
                return b"", b""

            async def wait(self):
                return 0

            def kill(self):
                pass

            terminate = kill

        async def fake_aproc(*a, **k):
            sb.procs.append(a[:2])
            return FakeAProc()
        mp.setattr(asyncio, "create_subprocess_exec", fake_aproc)
        mp.setattr(asyncio, "create_subprocess_shell", fake_aproc)

        class Exited(BaseException):
            pass
        self.Exited = Exited

        def no_exit(*a, **k):
            raise Exited("os._exit/exec/kill в тесте")
        mp.setattr(os, "_exit", no_exit)
        for n in ("execv", "execve", "execl", "execlp", "execvp", "execvpe"):
            mp.setattr(os, n, no_exit)
        mp.setattr(os, "kill", lambda *a, **k: None)
        if hasattr(os, "killpg"):
            mp.setattr(os, "killpg", lambda *a, **k: None)

        # ── поиск по смыслу: вместо модели fastembed (сотни МБ) — детерминированный вектор по словам ──
        try:
            import numpy as _np
            import semantic_addon as _sem

            def fake_embed(text, is_query=False):
                v = _np.zeros(64, dtype=_np.float32)
                for w in str(text).lower().split():
                    v[hash(w) % 64] += 1.0
                n = float(_np.linalg.norm(v)) or 1.0
                return v / n
            mp.setattr(_sem, "_embed", fake_embed)
            # Sandbox makes asyncio.sleep(600) instantaneous. Do not start a
            # tight loop of background SQLite writes while command tests run.
            # Explicit resync logic remains covered by test_semantic.py.
            async def no_background_resync(*args, **kwargs):
                return None
            mp.setattr(_sem, "_resync_loop", no_background_resync)
            # Command tests exercise note handlers, not background indexing;
            # its explicit worker/SQLite behaviour is tested in test_semantic.py.
            mp.setattr(_sem, "request_resync", lambda: None)
        except Exception:
            pass

        # ── долгие паузы — мгновенно ──
        _sleep = asyncio.sleep

        async def fast_sleep(delay=0, result=None):
            return await _sleep(0, result)
        mp.setattr(asyncio, "sleep", fast_sleep)
        try:                                             # httpx/openai ждут ретраи через anyio — тоже мгновенно
            import anyio._backends._asyncio as _ab

            async def _anyio_sleep(cls, delay):
                await _sleep(0)
            mp.setattr(_ab.AsyncIOBackend, "sleep", classmethod(_anyio_sleep))
        except Exception:
            pass
        import time as _time
        mp.setattr(_time, "sleep", lambda *a, **k: None)
        return self

    # ── набор данных ──
    def seed(self):
        d = self.data
        S = OWNER_SECRET

        def w(name, obj):
            (d / name).write_text(json.dumps(obj, ensure_ascii=False, indent=1) if not isinstance(obj, str) else obj,
                                  encoding="utf-8")
        w("bot_token.txt", TEST_BOT_TOKEN)
        w("groq_key.txt", 'fixture-groq-not-a-key')
        w("openrouter_key.txt", 'fixture-openrouter-not-a-key')
        w("ors_key.txt", 'fixture-ors-not-a-key')
        w("meet_url.txt", "https://meet.google.com/abc-defg-hij")
        w("users.json", {str(O): {"role": "owner", "chat_id": O, "name": "Владелец"},
                         str(X): {"role": "admin", "chat_id": X, "name": "Гость"}})
        w("notes.json", [{"id": 1, "text": S + " заметка", "tags": ["работа"], "user_id": O, "created_at": "2026-10-01 10:00"},
                         {"id": 4, "text": "Спецсимволы <b>не тег</b> a<b & c_d *звезда* [скобка `код " + S, "tags": [],
                          "user_id": O, "created_at": "2026-10-04 10:00"},
                         {"id": 2, "text": "вторая заметка " + S, "tags": [], "pinned": True, "user_id": O,
                          "created_at": "2026-10-02 10:00"},
                         {"id": 3, "text": GUEST_TEXT + " заметка", "tags": [], "user_id": X, "created_at": "2026-10-03 10:00"}])
        w("notes_seq.txt", "4")
        w("todos.json", {str(O): {"main": [{"id": 1, "text": S + " задача", "done": False},
                                           {"id": 3, "text": "купить <молоко> & хлеб_ржаной *2", "done": False},
                                           {"id": 2, "text": "сделанная " + S, "done": True}]},
                         str(X): {"main": [{"id": 1, "text": GUEST_TEXT + " задача", "done": False}]}})
        w("birthdays.json", [{"name": "Друг " + S, "day": 1, "month": 1, "birth_year": 1990, "chat_id": O,
                              "user_id": O, "gifts": ["Книга " + S]},
                             {"name": "Друг " + GUEST_TEXT, "day": 2, "month": 2, "chat_id": X, "user_id": X}])
        w("shopping.json", [{"id": 1, "text": "Молоко " + S, "done": False, "user_id": O},
                            {"id": 2, "text": "Хлеб " + GUEST_TEXT, "done": False, "user_id": X}])
        w("map_places.json", [{"name": "Дом " + S, "lat": 55.75, "lon": 37.61, "user_id": O}])
        w("words.json", [{"word": "serendipity", "definition": S, "example": "a happy accident", "synonyms": ["luck"],
                           "added": "2026-10-01T10:00:00"}])
        w("digest_config.json", {str(O): {"enabled": True, "time": "07:30", "chat_id": O}})
        w("quiet_hours.json", {str(O): {"start": "23:00", "end": "08:00"}})
        w("bday_guests.txt", "")
        w("macros.json", {"привет": "Привет! " + S})
        w("orders.json", {str(O): {"Маша": [{"t": S + " заказ", "d": False}]}})
        (d / "attachments").mkdir(exist_ok=True)
        self._seed_db()
        return self

    def seed_big(self, n=150):
        """Много данных — как через год пользования: длинные списки не должны упираться в лимиты Telegram."""
        import random
        rnd = random.Random(7)
        d = self.data
        S = OWNER_SECRET
        long = "очень длинный текст записи с подробностями " * 6
        notes = [{"id": i, "text": f"Заметка {i} {S} " + long, "tags": ["тег%d" % (i % 7)], "user_id": O,
                  "created_at": "2026-0%d-1%d 10:00" % (1 + i % 9, i % 9)} for i in range(1, n + 1)]
        (d / "notes.json").write_text(json.dumps(notes, ensure_ascii=False), encoding="utf-8")
        (d / "notes_seq.txt").write_text(str(n), encoding="utf-8")
        todos = {str(O): {lst: [{"id": i, "text": f"Задача {i} {S} " + long[:80], "done": i % 3 == 0}
                                for i in range(1, n + 1)] for lst in ("main", "работа", "дом")}}
        (d / "todos.json").write_text(json.dumps(todos, ensure_ascii=False), encoding="utf-8")
        bds = [{"name": f"Человек {i} {S}", "day": 1 + i % 28, "month": 1 + i % 12, "birth_year": 1960 + i % 50,
                "chat_id": O, "user_id": O, "gifts": [f"Идея {j}" for j in range(i % 4)]} for i in range(n)]
        (d / "birthdays.json").write_text(json.dumps(bds, ensure_ascii=False), encoding="utf-8")
        words = [{"word": f"слово{i}", "definition": "определение " + long[:90], "example": "пример", "synonyms": [],
                  "added": "2026-10-01"} for i in range(n)]
        (d / "words.json").write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
        shop = [{"id": i, "text": f"Товар {i} {S}", "done": False, "user_id": O} for i in range(1, n + 1)]
        (d / "shopping.json").write_text(json.dumps(shop, ensure_ascii=False), encoding="utf-8")
        c = sqlite3.connect(d / "reminders.db")
        now = int(datetime.now(timezone.utc).timestamp())
        for i in range(n):
            c.execute("INSERT INTO reminders(chat_id,user_id,text,kind,next_run_utc_ts,enabled,created_at_utc_ts,source) "
                      "VALUES(?,?,?,?,?,?,?,?)", (O, O, f"Напоминание {i} {S} " + long[:100], "once",
                                                  now + 3600 + rnd.randint(0, 86400 * 60), 1, now, "tg"))
        c.commit()
        c.close()
        return self

    def _seed_db(self):
        import db as _db
        import db_migrations as _mig
        path = self.data / "reminders.db"
        asyncio.run(_db.Db(path).init())
        try:
            _mig.apply_migrations()
        except Exception:
            pass
        c = sqlite3.connect(path)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(reminders)")}
            if cols:
                now = int(datetime.now(timezone.utc).timestamp())
                c.execute("INSERT INTO reminders(chat_id,user_id,text,kind,next_run_utc_ts,enabled,created_at_utc_ts,source) "
                          "VALUES(?,?,?,?,?,?,?,?)", (O, O, OWNER_SECRET + " напоминание", "once", now + 86400, 1, now, "tg"))
                c.execute("INSERT INTO reminders(chat_id,user_id,text,kind,next_run_utc_ts,enabled,created_at_utc_ts,source) "
                          "VALUES(?,?,?,?,?,?,?,?)", (X, X, GUEST_TEXT + " напоминание", "once", now + 86400, 1, now, "tg"))
                c.commit()
        finally:
            c.close()


_READONLY_CMDS = ("curl ", "proxychains4 -q curl ", "systemctl show", "systemctl status", "systemctl is-active", "systemctl is-enabled",
                  "systemctl list-", "uname", "file ", "df", "free", "uptime", "ps ", "journalctl", "tail", "cat ",
                  "du ", "ss ", "ip ", "hostname", "tailscale status", "git log", "git status", "git rev-parse",
                  "git diff", "nproc", "lscpu", "which", "ffprobe", "date", "head ", "grep ", "wc ")


def proc_cmd(p) -> str:
    """Запись из Sandbox.procs → командная строка."""
    while isinstance(p, tuple) and len(p) == 1:
        p = p[0]
    if isinstance(p, (list, tuple)):
        return " ".join(str(x) for x in p)
    return str(p)


def mutating(procs) -> list[str]:
    """Процессы, которые что-то меняют на сервере (всё, кроме чтения состояния)."""
    out = []
    for p in procs:
        c = proc_cmd(p).strip()
        base = c.split("/")[-1] if c.startswith("/") else c
        if not base.startswith(_READONLY_CMDS) and not c.startswith(tuple("/usr/bin/" + x for x in _READONLY_CMDS)):
            out.append(c[:120])
    return out


# ── поддельный Telegram ──
class FakeBot:
    """Вместо настоящего Bot: каждый вызов API записывается в sent; send_*/edit_* возвращают настоящий Message."""

    def __init__(self):
        self.sent: list[tuple[str, dict]] = []
        self.id = 7777777
        self.username = "test_bot"
        self.first_name = "Тест"
        self.name = "@test_bot"
        self.link = "https://t.me/test_bot"
        self.token = TEST_BOT_TOKEN
        self.defaults = None
        self.callback_data_cache = None
        self.base_url = "https://api.telegram.org/bot"
        self.bad = []
        self.local_mode = False
        self._mid = 1000

    def _msg(self, chat_id=None, text=None, **k):
        from telegram import Chat, Message, User
        self._mid += 1
        try:
            cid = int(chat_id)
        except Exception:
            cid = O
        m = Message(message_id=self._mid, date=datetime.now(timezone.utc),
                    chat=Chat(id=cid, type="private" if cid > 0 else "supergroup"),
                    from_user=User(id=self.id, first_name="Бот", is_bot=True), text=text or k.get("caption"))
        m.set_bot(self)
        return m

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        async def call(*a, **k):
            if "text" not in k:                     # позиционные: send_message(chat_id, text), edit_message_text(text)
                if name == "send_message" and len(a) > 1:
                    k["text"] = a[1]
                elif name == "edit_message_text" and a:
                    k["text"] = a[0]
            if "chat_id" not in k and a and name.startswith(("send_", "copy_", "forward_")):
                k["chat_id"] = a[0]
            self._validate(name, k)
            self.sent.append((name, dict(k, _args=a)))
            if name.startswith(("send_", "edit_message", "copy_message", "forward_message")):
                if name == "send_media_group":
                    return [self._msg(**k)]
                return self._msg(**k)
            if name in ("get_me",):
                from telegram import User
                return User(id=self.id, first_name="Бот", is_bot=True, username=self.username)
            if name in ("get_chat",):
                from telegram import ChatFullInfo
                try:
                    return ChatFullInfo(id=int(k.get("chat_id", a[0] if a else O)), type="private", accent_color_id=0,
                                        max_reaction_count=1)
                except Exception:
                    return MagicMock()
            if name == "get_file":
                f = MagicMock()
                f.file_path = "files/x.bin"
                f.file_size = 4
                f.file_id = k.get("file_id", "f1")

                async def _dl(custom_path=None, *aa, **kk):
                    p = Path(custom_path or aa[0] if (custom_path or aa) else "/tmp/tk_download.bin")
                    p.write_bytes(b"test")
                    return p
                f.download_to_drive = AsyncMock(side_effect=_dl)
                f.download_as_bytearray = AsyncMock(return_value=bytearray(b"test"))

                async def _dl_mem(out=None, *aa, **kk):
                    if out is not None:
                        out.write(b"test")
                    return out
                f.download_to_memory = AsyncMock(side_effect=_dl_mem)
                return f
            if name in ("get_my_commands",):
                return []
            return True
        setattr(self, name, call)
        return call

    # ── как настоящий Telegram: лимиты и разметка проверяются, ошибка — BadRequest ──
    bad: list = []                      # (метод, причина, начало текста) — всё, что Telegram отверг бы

    def _reject(self, name, why, text):
        from telegram.error import BadRequest
        self.bad.append((name, why, str(text)[:120]))
        raise BadRequest(why)

    def _validate(self, name, k):
        text = k.get("text")
        cap = k.get("caption")
        pm = str(k.get("parse_mode") or "")
        if name in ("send_message", "edit_message_text"):
            if text is None or not str(text).strip():
                self._reject(name, "Message text is empty", text)
            body = _visible(str(text), pm)
            if len(body) > 4096:
                self._reject(name, "Message is too long", text)
        if cap is not None and len(_visible(str(cap), pm)) > 1024:
            self._reject(name, "Message caption is too long", cap)
        for t in (text, cap):
            if t is None:
                continue
            why = _markup_error(str(t), pm)
            if why:
                self._reject(name, "Can't parse entities: " + why, t)
        rm = k.get("reply_markup")
        for row in getattr(rm, "inline_keyboard", None) or ():
            for btn in row:
                d = getattr(btn, "callback_data", None)
                if isinstance(d, str) and not 1 <= len(d.encode("utf-8")) <= 64:
                    self._reject(name, "BUTTON_DATA_INVALID", d)
                if not str(getattr(btn, "text", "") or "").strip():
                    self._reject(name, "Text buttons are unallowed in the inline keyboard", btn)

    bad = None

    def texts(self, chat_id=None) -> list[str]:
        out = []
        for name, k in self.sent:
            if chat_id is not None and str(k.get("chat_id")) != str(chat_id):
                continue
            for key in ("text", "caption"):
                if k.get(key):
                    out.append(str(k[key]))
            rm = k.get("reply_markup")
            if rm is not None:
                out.append(str(rm))
        return out


_HTML_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a", "code", "pre",
              "blockquote", "tg-emoji"}
_TAG_RX = __import__("re").compile(r"<(/?)([a-zA-Z][\w-]*)((?:\s+[\w-]+(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+))?)*)\s*>")


def _visible(text, pm):
    import re
    if pm.upper() == "HTML":
        t = re.sub(r"<[^<>]+>", "", text)
        return t.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").replace("&quot;", '"')
    return text


def _markup_error(text, pm):
    """Упрощённо как Telegram: HTML — каждый «<» это разрешённый тег, теги закрыты по порядку;
    Markdown (старый) — у *, _, ` есть пара; MarkdownV2 — служебные символы экранированы."""
    pm = pm.upper()
    if pm == "HTML":
        stack, i = [], 0
        while True:
            i = text.find("<", i)
            if i < 0:
                break
            m = _TAG_RX.match(text, i)
            if not m:
                return f"unsupported start tag or unescaped '<' at {i}: {text[i:i + 20]!r}"
            close, tag = m.group(1) == "/", m.group(2).lower()
            if tag not in _HTML_TAGS:
                return f"unsupported tag <{tag}>"
            if close:
                if not stack or stack[-1] != tag:
                    return f"unexpected end tag </{tag}>"
                stack.pop()
            else:
                stack.append(tag)
            i = m.end()
        if stack:
            return f"can't find end tag for <{stack[-1]}>"
        return ""
    if pm == "MARKDOWN":
        i, n = 0, len(text)
        while i < n:
            c = text[i]
            if c == "\\" and i + 1 < n and text[i + 1] in "_*`[":
                i += 2
                continue
            if text.startswith("```", i):
                j = text.find("```", i + 3)
                if j < 0:
                    return f"can't find end of pre entity at {i}"
                i = j + 3
                continue
            if c in "*_`":
                j = text.find(c, i + 1)
                if j < 0:
                    return f"can't find end of the entity starting at {i}: {text[max(0, i - 15):i + 15]!r}"
                i = j + 1
                continue
            if c == "[":
                j = text.find("]", i + 1)
                if j < 0:
                    return f"can't find end of link at {i}"
            i += 1
        return ""
    if pm == "MARKDOWNV2":
        import re
        t = re.sub(r"```.*?```|`[^`]*`", "", text, flags=re.S)
        t = re.sub(r"\]\([^)]*\)", "]", t)                 # адрес ссылки
        m = re.search(r"(?<!\\)[.!\-=+#{}>|()]", t)
        if m:
            return f"character {m.group(0)!r} is reserved and must be escaped: {t[max(0, m.start() - 15):m.start() + 10]!r}"
        return ""
    return ""


async def build_app(fake_bot: FakeBot):
    """Как main.py: build_app + все setup(app); бот подменён, сети нет.
    Фоновые циклы, которые setup() запускает (сторож, сводки), НЕ стартуют — в тестах они бы крутились вхолостую."""
    import importlib
    import re
    import bot as botmod
    _ct, _ef = asyncio.create_task, asyncio.ensure_future

    def no_bg(coro, *a, **k):
        try:
            coro.close()
        except Exception:
            pass
        f = asyncio.get_running_loop().create_future()
        f.set_result(None)
        return f
    asyncio.create_task = no_bg
    asyncio.ensure_future = no_bg
    loop = asyncio.get_running_loop()
    loop.create_task = no_bg                  # и get_event_loop().create_task(...) из setup()
    errors = []
    try:
        app = botmod.build_app(TEST_BOT_TOKEN)
        src = (BOT_DIR / "main.py").read_text(encoding="utf-8")
        for name in dict.fromkeys(re.findall(r"(\w+)\.setup\(app\)", src)):
            try:
                importlib.import_module(name).setup(app)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}: {type(e).__name__}: {e}")
    finally:
        asyncio.create_task, asyncio.ensure_future = _ct, _ef
        del loop.create_task
    app.bot = fake_bot
    app._initialized = True          # initialize() пошёл бы в Telegram (get_me) — не нужно
    app.bot_data.setdefault("meet_url", "https://meet.google.com/abc-defg-hij")
    import db as _db
    from config import DB_PATH
    app.bot_data["db"] = _db.Db(DB_PATH)
    try:
        from bot_poller import PollerWake
        app.bot_data["poller_wake"] = PollerWake()
    except Exception:
        app.bot_data["poller_wake"] = MagicMock()
    return app, errors


def _user(uid):
    from telegram import User
    return User(id=uid, first_name={O: "Владелец", X: "Гость"}.get(uid, "Чужой"), is_bot=False,
                username={O: "owner", X: "guest"}.get(uid, "stranger"), language_code="ru")


def command_update(fake_bot, uid, text, chat_id=None, chat_type="private", thread_id=None, uid_seq=[1]):
    from telegram import Chat, Message, MessageEntity, Update
    uid_seq[0] += 1
    cid = chat_id if chat_id is not None else uid
    cmd_len = len(text.split()[0]) if text.startswith("/") else 0
    m = Message(message_id=uid_seq[0], date=datetime.now(timezone.utc), chat=Chat(id=cid, type=chat_type),
                from_user=_user(uid), text=text, message_thread_id=thread_id,
                entities=[MessageEntity(type="bot_command", offset=0, length=cmd_len)] if cmd_len else None)
    m.set_bot(fake_bot)
    u = Update(update_id=uid_seq[0], message=m)
    u.set_bot(fake_bot)
    return u


def callback_update(fake_bot, uid, data, chat_id=None, uid_seq=[100000]):
    from telegram import CallbackQuery, Chat, Message, Update, User
    uid_seq[0] += 1
    cid = chat_id if chat_id is not None else uid
    m = Message(message_id=uid_seq[0], date=datetime.now(timezone.utc), chat=Chat(id=cid, type="private"),
                from_user=User(id=fake_bot.id, first_name="Бот", is_bot=True), text="кнопки")
    m.set_bot(fake_bot)
    q = CallbackQuery(id=str(uid_seq[0]), from_user=_user(uid), chat_instance="ci", data=data, message=m)
    q.set_bot(fake_bot)
    u = Update(update_id=uid_seq[0], callback_query=q)
    u.set_bot(fake_bot)
    return u


async def dispatch(app, update, timeout=15.0):
    """Прогон одного апдейта через ВСЕ группы обработчиков (барьер доступа, хендлеры) → ошибки."""
    errors = []

    async def rec(update=None, error=None, job=None, coroutine=None):
        errors.append(error)
        return True
    app.process_error = rec
    before = set(asyncio.all_tasks())
    try:
        await asyncio.wait_for(app.process_update(update), timeout)
    except asyncio.TimeoutError:
        errors.append(TimeoutError("обработка дольше %ss" % timeout))
    # обработчики с block=False — фоновые задачи; дождаться их
    pending = [t for t in asyncio.all_tasks() if t not in before and t is not asyncio.current_task()]
    if pending:
        done, still = await asyncio.wait(pending, timeout=timeout)
        for t in done:
            if not t.cancelled() and t.exception() is not None:
                errors.append(t.exception())
        for t in still:
            t.cancel()
    return errors


def message_update(fake_bot, uid, text=None, chat_id=None, chat_type="private", thread_id=None, reply_to=None,
                   kind=None, uid_seq=[500000]):
    """Обычное сообщение: текст, ответ на сообщение бота, голос, фото, документ, место, контакт."""
    from telegram import (Chat, Contact, Document, Location, Message, PhotoSize, Update, User, Video, VideoNote,
                          Voice, Audio)
    uid_seq[0] += 1
    cid = chat_id if chat_id is not None else uid
    extra = {}
    if kind == "voice":
        extra["voice"] = Voice(file_id="voice1", file_unique_id="uv1", duration=3, mime_type="audio/ogg", file_size=4)
    elif kind == "audio":
        extra["audio"] = Audio(file_id="aud1", file_unique_id="ua1", duration=3, file_name="a.mp3", mime_type="audio/mpeg")
    elif kind == "photo":
        extra["photo"] = (PhotoSize(file_id="ph1", file_unique_id="up1", width=100, height=100, file_size=4),)
    elif kind == "document":
        extra["document"] = Document(file_id="doc1", file_unique_id="ud1", file_name="заметки.txt", mime_type="text/plain",
                                     file_size=4)
    elif kind == "pdf":
        extra["document"] = Document(file_id="doc2", file_unique_id="ud2", file_name="отчёт.pdf",
                                     mime_type="application/pdf", file_size=4)
    elif kind == "location":
        extra["location"] = Location(longitude=37.6176, latitude=55.7558)
    elif kind == "contact":
        extra["contact"] = Contact(phone_number="+79990000000", first_name="Иван")
    elif kind == "video":
        extra["video"] = Video(file_id="vid1", file_unique_id="uvd1", width=10, height=10, duration=2)
    elif kind == "video_note":
        extra["video_note"] = VideoNote(file_id="vn1", file_unique_id="uvn1", length=10, duration=2)
    rt = None
    if reply_to is not None:
        rt = Message(message_id=reply_to[0], date=datetime.now(timezone.utc), chat=Chat(id=cid, type=chat_type),
                     from_user=User(id=fake_bot.id, first_name="Бот", is_bot=True), text=reply_to[1])
        rt.set_bot(fake_bot)
    m = Message(message_id=uid_seq[0], date=datetime.now(timezone.utc), chat=Chat(id=cid, type=chat_type),
                from_user=_user(uid), text=text if kind is None else None, caption=text if kind else None,
                message_thread_id=thread_id, reply_to_message=rt, **extra)
    m.set_bot(fake_bot)
    u = Update(update_id=uid_seq[0], message=m)
    u.set_bot(fake_bot)
    return u


def inline_update(fake_bot, uid, query, uid_seq=[900000]):
    from telegram import InlineQuery, Update
    uid_seq[0] += 1
    iq = InlineQuery(id=str(uid_seq[0]), from_user=_user(uid), query=query, offset="")
    iq.set_bot(fake_bot)
    u = Update(update_id=uid_seq[0], inline_query=iq)
    u.set_bot(fake_bot)
    return u


def keyboards(sent) -> list[tuple[str, str]]:
    """Все кнопки (callback_data) из того, что бот отправил, с текстом сообщения, к которому они прикреплены."""
    out = []
    for name, k in sent:
        rm = k.get("reply_markup")
        rows = getattr(rm, "inline_keyboard", None) or ()
        for row in rows:
            for b in row:
                d = getattr(b, "callback_data", None)
                if isinstance(d, str) and d:
                    out.append((d, str(k.get("text") or k.get("caption") or "")))
    return out


_STATE_RX = re.compile(r"cache|_instance$", re.I)


def _project_modules():
    here = os.path.dirname(os.path.realpath(__file__))
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None) or ""
        if f and os.path.dirname(os.path.realpath(f)) == here and not os.path.basename(f).startswith(("test_", "_testkit", "conftest")):
            yield name, mod


def _isolate_module_state(self):
    """MODSTATE v1: кеши модулей бота (алиасы маршрутов, промпт голоса, теги, …) на время песочницы — свои копии.
    Иначе модуль запоминает данные песочницы (например, пустые алиасы), и следующие тесты в том же процессе
    (gitpush гоняет всё разом) видят их вместо настоящих."""
    import copy
    self._mods_before = set(sys.modules)
    self._cachemgrs = []
    for _n, mod in _project_modules():
        for k, v in list(vars(mod).items()):
            if not _STATE_RX.search(k) or k.startswith("__"):
                continue
            if v is None or isinstance(v, (dict, list, set, str, int)):
                self.mp.setattr(mod, k, copy.copy(v))          # undo вернёт исходный объект
            elif type(v).__name__ == "CacheManager" and isinstance(getattr(v, "_cache", None), dict):
                self.mp.setattr(v, "_cache", dict(v._cache))
    return self


def _restore_new_modules(self):
    """Модули бота, впервые загруженные внутри песочницы, выгружаем: их состояние (кеши, прочитанные при импорте
    данные) — из песочницы. Следующий import загрузит их заново, уже с настоящими данными."""
    for name, _mod in list(_project_modules()):
        if name not in getattr(self, "_mods_before", sys.modules):
            sys.modules.pop(name, None)
    for _n, mod in _project_modules():
        for v in vars(mod).values():
            if callable(getattr(v, "cache_clear", None)) and getattr(v, "__module__", None) == mod.__name__:
                try:
                    v.cache_clear()
                except Exception:
                    pass


Sandbox._isolate_module_state = _isolate_module_state
Sandbox._restore_new_modules = _restore_new_modules


class BotEnv:
    """Готовое окружение: песочница + приложение бота. Один на модуль тестов (сборка ~1 с)."""

    def __init__(self, root, big=False):
        import pytest
        #НП: Сохраняем исходный объект кеша маршрутов до песочницы.
        import route_addon
        self._route_module = route_addon
        self._route_aliases_before = route_addon._aliases_cache
        self.mp = pytest.MonkeyPatch()
        self.sb = Sandbox(self.mp, root).install().seed()
        if big:
            self.sb.seed_big()
        self.fb = FakeBot()
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.app, self.setup_errors = self.loop.run_until_complete(build_app(self.fb))
        except BaseException:
            self.close()
            raise
        from telegram.ext import CommandHandler, ConversationHandler
        cmds = []
        for g in sorted(self.app.handlers):
            for h in self.app.handlers[g]:
                for x in [h] + (list(h.entry_points) if isinstance(h, ConversationHandler) else []):
                    if isinstance(x, CommandHandler):
                        cmds += sorted(x.commands)
        self.cmds = list(dict.fromkeys(cmds))

    def close(self):
        try:
            self.loop.close()
        finally:
            try:
                self.mp.undo()
            finally:
                #НП: Возвращаем исходный объект, сохраняя идентичность кеша.
                self._route_module._aliases_cache = self._route_aliases_before
                self.sb._restore_new_modules()

    def run_update(self, upd, timeout=10):
        self.fb.sent.clear()
        errors = self.loop.run_until_complete(dispatch(self.app, upd, timeout=timeout))
        return errors, list(self.fb.sent)

    def run(self, uid, text, **kw):
        return self.run_update(command_update(self.fb, uid, text, **kw))

    def press(self, uid, data, text="кнопки", chat_id=None):
        upd = callback_update(self.fb, uid, data, chat_id=chat_id)
        if text:
            try:
                upd.callback_query.message._unfreeze()
                upd.callback_query.message.text = text
                upd.callback_query.message._freeze()
            except Exception:
                pass
        return self.run_update(upd)

    def say(self, uid, text=None, **kw):
        return self.run_update(message_update(self.fb, uid, text, **kw))

    def inline(self, uid, query):
        return self.run_update(inline_update(self.fb, uid, query))


def sent_texts(sent) -> str:
    out = []
    for name, k in sent:
        for key in ("text", "caption"):
            if k.get(key):
                out.append(str(k[key]))
        if k.get("reply_markup") is not None:
            out.append(str(k["reply_markup"]))
        if k.get("results") is not None:
            out.append(str(k["results"]))
        for a in k.get("_args", ()):
            if isinstance(a, (str, list, tuple)):
                out.append(str(a))
    return " ".join(out)


def snapshot(sb) -> dict:
    """Отпечаток данных: файлы Data (кроме логов и самой базы) + содержимое таблиц базы."""
    import hashlib
    h = {}
    for p in sorted(sb.data.rglob("*")):
        if p.is_file() and p.suffix not in (".log", ".db", ".db-wal", ".db-shm") and "bot.log" not in p.name \
                and not p.name.endswith((".bak", ".tmp")):
            h[str(p.relative_to(sb.data))] = hashlib.sha1(p.read_bytes()).hexdigest()
    c = sqlite3.connect(sb.data / "reminders.db")
    try:
        for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                              "AND name NOT LIKE '%fts%'"):
            rows = c.execute(f'SELECT * FROM "{t}"').fetchall()
            h["db:" + t] = hashlib.sha1(repr(sorted(map(repr, rows))).encode()).hexdigest()
    finally:
        c.close()
    return h
