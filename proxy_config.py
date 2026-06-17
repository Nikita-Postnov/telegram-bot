"""Общий прокси-конфиг для TG-бота."""
from pathlib import Path

def get_proxy_url() -> str | None:
    conf = Path("/etc/proxychains4.conf")
    if not conf.exists():
        return None
    for line in conf.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("socks5 ") or line.startswith("socks5h "):
            parts = line.split()
            if len(parts) >= 3:
                scheme = "socks5h"
                host, port = parts[1], parts[2]
                if len(parts) >= 5:
                    return f"{scheme}://{parts[3]}:{parts[4]}@{host}:{port}"
                return f"{scheme}://{host}:{port}"
    return None

PROXY_URL = get_proxy_url()
