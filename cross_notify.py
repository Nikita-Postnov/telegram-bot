"""
cross_notify.py — отправка уведомлений в VK из TG-бота.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

log = logging.getLogger("cross_notify")

_VK_TOKEN_PATH      = Path("/root/vk_bot/Data/vk_token.txt")
_VK_PEER_ID_PATH    = Path("/root/telegram_bot/Data/vk_notify_peer_id.txt")
_VK_API_VERSION     = "5.131"


def _read_file(path: Path) -> Optional[str]:
    try:
        v = path.read_text(encoding="utf-8").strip()
        return v if v else None
    except FileNotFoundError:
        return None


def _vk_token() -> Optional[str]:
    return _read_file(_VK_TOKEN_PATH)


def _vk_peer_id() -> Optional[int]:
    v = _read_file(_VK_PEER_ID_PATH)
    try:
        return int(v) if v else None
    except (ValueError, TypeError):
        return None


_REM_DB = "/root/telegram_bot/Data/reminders.db"


def _vk_remember(rem_id: int, peer_id: int, msg_id: int) -> None:
    """Запоминаем id VK-сообщения, чтобы потом погасить повторы."""
    import sqlite3
    import time as _t
    try:
        conn = sqlite3.connect(_REM_DB)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS rem_vk_msgs ("
            "rem_id INTEGER NOT NULL, peer_id INTEGER NOT NULL, "
            "msg_id INTEGER NOT NULL, ts INTEGER NOT NULL)")
        conn.execute(
            "INSERT INTO rem_vk_msgs (rem_id, peer_id, msg_id, ts) VALUES (?,?,?,?)",
            (int(rem_id), int(peer_id), int(msg_id), int(_t.time())))
        conn.commit()
        conn.close()
    except Exception as e:
        log.debug("rem_vk_msgs insert failed | id=%s err=%r", rem_id, e)


def _vk_call(method: str, fields: dict):
    """Простой вызов VK API. VK доступен напрямую, без прокси."""
    token = _vk_token()
    if not token:
        return None
    fields = dict(fields)
    fields["v"] = _VK_API_VERSION
    fields["access_token"] = token
    try:
        url = f"https://api.vk.com/method/{method}?" + urllib.parse.urlencode(fields)
        with urllib.request.urlopen(urllib.request.Request(url), timeout=10) as resp:
            data = json.loads(resp.read())
        if "error" in data:
            log.warning("VK %s error: %s", method, data["error"])
            return None
        return data.get("response")
    except Exception as e:
        log.warning("VK %s failed: %r", method, e)
        return None


def vk_cleanup_sync(rem_id: int) -> int:
    """У оригинала снимает кнопки, повторы удаляет — как в Telegram."""
    import sqlite3
    rows = []
    try:
        conn = sqlite3.connect(_REM_DB)
        rows = conn.execute(
            "SELECT peer_id, msg_id FROM rem_vk_msgs WHERE rem_id=? "
            "ORDER BY ts ASC, msg_id ASC", (int(rem_id),)).fetchall()
        conn.close()
    except Exception as e:
        log.debug("rem_vk_msgs select failed | id=%s err=%r", rem_id, e)
    if not rows:
        return 0
    ok = 0
    for i, (pid, mid) in enumerate(rows):
        if i == 0:
            got = _vk_call("messages.getById", {"message_ids": mid})
            text = ""
            try:
                text = (got.get("items") or [{}])[0].get("text") or ""
            except Exception:
                pass
            res = _vk_call("messages.edit", {
                "peer_id": pid, "message_id": mid,
                "message": (text + "\n\n\u2705 Сделано").strip(),
                "keyboard": json.dumps({"inline": True, "buttons": []}),
            })
        else:
            res = _vk_call("messages.delete", {
                "message_ids": mid, "delete_for_all": 1, "peer_id": pid})
        if res is not None:
            ok += 1
    try:
        conn = sqlite3.connect(_REM_DB)
        conn.execute("DELETE FROM rem_vk_msgs WHERE rem_id=?", (int(rem_id),))
        conn.commit()
        conn.close()
    except Exception as e:
        log.debug("rem_vk_msgs delete failed | id=%s err=%r", rem_id, e)
    log.info("vk cleanup | id=%s ok=%s/%s", rem_id, ok, len(rows))
    return ok


def send_vk_message_sync(text: str, peer_id: Optional[int] = None,
                        rem_id: Optional[int] = None) -> bool:
    """Синхронная отправка сообщения в VK (вызывать через asyncio.to_thread)."""
    token = _vk_token()
    pid   = peer_id or _vk_peer_id()
    if not token or not pid:
        log.debug("VK cross-notify skipped: token=%s peer_id=%s", bool(token), pid)
        return False
    try:
        import random
        _fields = {
            "peer_id":   pid,
            "message":   f"\U0001F514 {text}",
            "random_id": random.randint(1, 2**31),
            "v":         _VK_API_VERSION,
            "access_token": token,
        }
        if rem_id is not None:
            # Inline-клавиатура привязана к самому сообщению: при нескольких
            # напоминаниях кнопки не перебивают друг друга.
            _fields["keyboard"] = json.dumps({
                "inline": True,
                "buttons": [[{
                    "action": {
                        "type": "callback",
                        "label": "\u2705 Сделано",
                        "payload": json.dumps({"a": "done", "rid": int(rem_id)}),
                    },
                    "color": "positive",
                }]],
            }, ensure_ascii=False)
        params = urllib.parse.urlencode(_fields)
        url = f"https://api.vk.com/method/messages.send?{params}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        if "error" in data:
            log.warning("VK send error: %s", data["error"])
            return False
        _mid = data.get("response")
        if rem_id is not None and isinstance(_mid, int):
            _vk_remember(rem_id, pid, _mid)
        log.info("VK cross-notify sent | peer_id=%s mid=%s", pid, _mid)
        return True
    except Exception as e:
        log.warning("VK cross-notify failed: %r", e)
        return False
