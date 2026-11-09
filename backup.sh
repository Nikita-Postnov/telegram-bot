#!/bin/bash
# НП: Совместимая точка входа для cron. Проверяемая логика — backup_runner.py.
set -Eeuo pipefail
exec /usr/bin/python3 /root/telegram_bot/backup_runner.py
