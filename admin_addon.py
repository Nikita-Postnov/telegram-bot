"""
admin_addon.py — админ-команды (видны только для ADMIN_ID).

/admin   — статичная панель со ссылками на дашборд/grafana через Tailscale HTTPS
/tunnel  — динамическая: показывает текущий публичный URL (Tailscale Funnel)
           с кнопками на Dashboard / Grafana / MiniApp / API.

Tailscale Funnel выдаёт стабильный URL вида
    https://ultravds-bot.tail06d969.ts.net
URL читается на лету через `tailscale funnel status --json`,
с фолбэком на захардкоженное значение (на случай если tailscale недоступен).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from health_check import HealthCheck, get_health_summary
from typing import Optional

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, CommandHandler

log = logging.getLogger(__name__)

ADMIN_ID = 507121583
FALLBACK_URL = "https://ultravds-bot.tail06d969.ts.net"


async def _get_tunnel_url() -> Optional[str]:
    """Read current Tailscale Funnel URL via `tailscale funnel status --json`.

    Returns a clean URL like https://ultravds-bot.tail06d969.ts.net
    or None if tailscale is unavailable / funnel is off.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "tailscale", "funnel", "status", "--json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if proc.returncode != 0:
            return None
        data = json.loads(stdout)
        web = data.get("Web") or {}
        if not web:
            return None
        # Web key looks like "ultravds-bot.tail06d969.ts.net:443"
        host_port = next(iter(web.keys()))
        host = host_port.split(":")[0]
        return f"https://{host}"
    except Exception as e:
        log.warning("tunnel URL probe failed: %r", e)
        return None


# ─────────────────────────── /admin ──────────────────────────────────────
async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    url = (await _get_tunnel_url()) or FALLBACK_URL
    text = (
        "🛠 <b>Admin панель</b>\n\n"
        f"📊 <a href='{url}/dash/'>Dashboard</a>\n"
        f"📈 <a href='{url}/grafana/'>Grafana</a>\n"
        f"🤖 <a href='{url}/grafana/d/bots-monitor/bots-monitor'>Bots Monitor</a>\n"
        f"🖥 <a href='{url}/grafana/d/rYdddlPWk/node-exporter-full'>Node Exporter</a>\n\n"
        f"🌐 Публичный HTTPS-доступ: /tunnel"
    )
    await update.message.reply_text(text, parse_mode="HTML", disable_web_page_preview=True)


# ─────────────────────────── /tunnel ─────────────────────────────────────
def _miniapp_ver() -> str:
    try:
        return str(int(os.path.getmtime("/root/dashboard/miniapp.html")))
    except Exception:
        return "0"


def _tunnel_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 Dashboard", url=f"{url}/dash/"),
            InlineKeyboardButton("📈 Grafana", url=f"{url}/grafana/"),
        ],
        [
            InlineKeyboardButton("📱 MiniApp", url=f"{url}/miniapp?v={_miniapp_ver()}"),
            InlineKeyboardButton("🔌 API", url=f"{url}/api/"),
        ],
    ])


async def cmd_tunnel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    url = await _get_tunnel_url()
    if url:
        text = (
            "🌐 <b>Tailscale Funnel</b>\n\n"
            f"<code>{url}</code>\n\n"
            "Стабильный публичный HTTPS-адрес.\n"
            "Доступен с любого устройства, не требует VPN-клиента."
        )
    else:
        url = FALLBACK_URL
        text = (
            "⚠️ Tailscale недоступен, использую сохранённый URL\n\n"
            f"<code>{url}</code>\n\n"
            "Проверь: <code>tailscale funnel status</code>"
        )
    await update.message.reply_text(
        text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=_tunnel_keyboard(url),
    )


# ─────────────────────────── Registration ────────────────────────────────
def register(app):
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("tunnel", cmd_tunnel))
