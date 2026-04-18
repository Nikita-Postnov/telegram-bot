from telegram import Update
from telegram.ext import ContextTypes, CommandHandler

ADMIN_ID = 507121583

async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    text = (
        "🛠 <b>Admin панель</b>\n\n"
        "📊 <a href='http://45.15.252.19:8080/dash/'>Dashboard</a>\n"
        "📈 <a href='http://45.15.252.19:8080/grafana/'>Grafana</a>\n"
        "🤖 <a href='http://45.15.252.19:8080/grafana/d/bots-monitor/bots-monitor'>Bots Monitor</a>\n"
        "🖥 <a href='http://45.15.252.19:8080/grafana/d/rYdddlPWk/node-exporter-full'>Node Exporter</a>"
    )
    await update.message.reply_text(text, parse_mode='HTML', disable_web_page_preview=True)

def register(app):
    app.add_handler(CommandHandler('admin', cmd_admin))
