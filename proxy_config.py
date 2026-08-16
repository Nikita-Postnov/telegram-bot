"""Общий прокси-конфиг для TG-бота. Failover: возвращает первый живой socks5."""
import socket
from pathlib import Path


def _iter_proxies():
    """Все socks5-строки из proxychains4.conf по порядку -> (url, host, port)."""
    conf = Path("/etc/proxychains4.conf")
    if not conf.exists():
        return
    for line in conf.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("socks5 ") or line.startswith("socks5h "):
            parts = line.split()
            if len(parts) >= 3:
                host, port = parts[1], parts[2]
                if len(parts) >= 5:
                    url = f"socks5h://{parts[3]}:{parts[4]}@{host}:{port}"
                else:
                    url = f"socks5h://{host}:{port}"
                yield url, host, int(port)


def _alive(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_proxy_url() -> str | None:
    """Первый ЖИВОЙ socks5. Если ни один не отвечает — первый по списку (как раньше)."""
    proxies = list(_iter_proxies())
    if not proxies:
        return None
    for url, host, port in proxies:
        if _alive(host, port):
            return url
    return proxies[0][0]


PROXY_URL = get_proxy_url()
