#!/bin/bash
DATE=$(date +%Y-%m-%d)
BACKUP_DIR="/root/telegram_bot/Data/backups/$DATE"
DATA="/root/telegram_bot/Data"
TOKEN=$(cat "$DATA/bot_token.txt")
CHAT_ID=$(cat "$DATA/gpt_allowed_user_id.txt")

send_tg() {
    proxychains curl -s "https://api.telegram.org/bot$TOKEN/sendMessage" \
        -d "chat_id=$CHAT_ID" -d "message_thread_id=103" \
        --data-urlencode "text=$1" > /dev/null
}

send_tg_doc() {
    local file="$1"
    local caption="$2"
    proxychains curl -s "https://api.telegram.org/bot$TOKEN/sendDocument" \
        -F "chat_id=$CHAT_ID" \
        -F "document=@$file" \
        -F "caption=$caption" > /dev/null
}

mkdir -p "$BACKUP_DIR"

DB_CHECK=$(python3 -c "import sqlite3; c=sqlite3.connect('$DATA/reminders.db'); print(c.execute('PRAGMA integrity_check').fetchone()[0]); c.close()" 2>&1)
if [ "$DB_CHECK" != "ok" ]; then
    send_tg "Бэкап $DATE: БД повреждена!"
    exit 1
fi

ERRORS=0
sqlite3 "$DATA/reminders.db" ".backup '$BACKUP_DIR/reminders.db'" 2>/dev/null || ERRORS=$((ERRORS+1))
for f in birthdays.json notes.json todos.json words.json upd_values.json digest_config.json bday_guests.txt gpt_allowed_user_id.txt; do
    cp "$DATA/$f" "$BACKUP_DIR/" 2>/dev/null || ERRORS=$((ERRORS+1))
done

FILE_COUNT=$(ls "$BACKUP_DIR" | wc -l)
if [ "$FILE_COUNT" -lt 3 ]; then
    send_tg "Бэкап $DATE не создан (файлов: $FILE_COUNT)"
    exit 1
fi

# Создаём архив для отправки
ARCHIVE="/tmp/backup_${DATE}.tar.gz"
tar -czf "$ARCHIVE" -C "/root/telegram_bot/Data/backups" "$DATE" 2>/dev/null
SIZE=$(du -h "$ARCHIVE" | cut -f1)

# Отправляем в TG
send_tg_doc "$ARCHIVE" "📦 Бэкап $DATE ($FILE_COUNT файлов, $SIZE)"
rm -f "$ARCHIVE"

# Ротация локальных бэкапов — старше 7 дней
find /root/telegram_bot/Data/backups -maxdepth 1 -type d -mtime +7 -exec rm -rf {} +

echo "Backup done: $BACKUP_DIR ($SIZE sent to TG)"
