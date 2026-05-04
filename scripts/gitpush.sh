#!/bin/bash
for d in ~/telegram_bot ~/vk_bot /var/www/nprunner; do
  echo "=== $d ==="
  cd "$d" || continue
  git add -A
  git commit -m "$(date +%Y-%m-%d)" 2>/dev/null  # OK если нечего коммитить
  git push origin master
done
