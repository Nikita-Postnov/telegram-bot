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


def send_vk_message_sync(text: str, peer_id: Optional[int] = None) -> bool:
    """Синхронная отправка сообщения в VK (вызывать через asyncio.to_thread)."""
    token = _vk_token()
    pid   = peer_id or _vk_peer_id()
    if not token or not pid:
        log.debug("VK cross-notify skipped: token=%s peer_id=%s", bool(token), pid)
        return False
    try:
        import random
        params = urllib.parse.urlencode({
            "peer_id":   pid,
            "message":   f"🔔 {text}",
            "random_id": random.randint(1, 2**31),
            "v":         _VK_API_VERSION,
            "access_token": token,
        })
        url = f"https://api.vk.com/method/messages.send?{params}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        if "error" in data:
            log.warning("VK send error: %s", data["error"])
            return False
        log.info("VK cross-notify sent | peer_id=%s", pid)
        return True
    except Exception as e:
        log.warning("VK cross-notify failed: %r", e)
        return False
