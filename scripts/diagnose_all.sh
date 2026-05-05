#!/bin/bash
# diagnose_all.sh — полная диагностика всех сервисов
# Запуск: ~/diagnose_all.sh

echo "╔══════════════════════════════════════════╗"
echo "║       ПОЛНАЯ ДИАГНОСТИКА VPS             ║"
echo "║       $(date '+%d.%m.%Y %H:%M:%S MSK')         ║"
echo "╚══════════════════════════════════════════╝"
echo ""

echo "━━━ 1. СЕРВИСЫ ━━━"
for svc in united_bot vk_bot cross_monitor dashboard nginx fail2ban bot_exporter alert_monitor; do
    STATUS=$(systemctl is-active $svc 2>/dev/null)
    ENABLED=$(systemctl is-enabled $svc 2>/dev/null)
    [ "$STATUS" = "active" ] && echo "  ✅ $svc ($ENABLED)" || echo "  ❌ $svc ($STATUS)"
done
echo ""

echo "━━━ 2. HEALTHCHECK ━━━"
NOW=$(date +%s)
for np in "TG:/root/telegram_bot/Data/healthcheck.txt" "VK:/root/vk_bot/healthcheck.txt"; do
    N=${np%%:*}; P=${np#*:}
    if [ -f "$P" ]; then
        AGE=$(( NOW - $(cat "$P") ))
        [ "$AGE" -lt 300 ] && echo "  ✅ $N: ${AGE}s ago" || echo "  ⚠️ $N: ${AGE}s ago (STALE!)"
    else echo "  ❌ $N: не найден"; fi
done
echo ""

echo "━━━ 3. СИСТЕМА ━━━"
echo "  CPU:    $(LANG=C top -bn1 | grep 'Cpu(s)' | awk '{print $2}')%"
echo "  RAM:    $(free -m | awk '/Mem:/{printf "%s/%s MB (%.0f%%)", $3, $2, $3/$2*100}')"
echo "  Диск:   $(df -h / | awk 'NR==2{printf "%s/%s (%s)", $3, $2, $5}')"
echo "  Load:   $(cat /proc/loadavg | awk '{print $1, $2, $3}')"
echo "  Uptime: $(uptime -p)"
echo ""

echo "━━━ 4. БАЗА ДАННЫХ ━━━"
DB="/root/telegram_bot/Data/reminders.db"
python3 -c "
import sqlite3; c=sqlite3.connect('$DB')
print('  Integrity:', c.execute('PRAGMA integrity_check').fetchone()[0])
r=c.execute('SELECT COUNT(*) FROM reminders').fetchone()[0]
a=c.execute('SELECT COUNT(*) FROM reminders WHERE enabled=1').fetchone()[0]
g=c.execute(\"SELECT COUNT(*) FROM reminders WHERE kind='geo'\").fetchone()[0]
ga=c.execute(\"SELECT COUNT(*) FROM reminders WHERE kind='geo' AND enabled=1\").fetchone()[0]
print(f'  Всего: {r} | Активных: {a}')
print(f'  Гео: {g} | Активных гео: {ga}')
try:
    p=c.execute('SELECT COUNT(*) FROM places').fetchone()[0]
    print(f'  Мест: {p}')
except Exception:
    print('  Мест: таблицы нет')
try:
    ul=c.execute('SELECT COUNT(*) FROM user_locations').fetchone()[0]
    print(f'  user_locations: {ul} запис(ь/ей)')
except Exception:
    pass
c.close()
" 2>/dev/null
echo "  Размер: $(ls -lh $DB | awk '{print $5}')"
echo ""

echo "━━━ 5. ФАЙЛЫ ДАННЫХ ━━━"
for f in notes.json todos.json birthdays.json digest_config.json digest_city.txt words.json groq_key.txt bot_token.txt quiet_hours.json; do
    FP="/root/telegram_bot/Data/$f"
    [ -f "$FP" ] && echo "  ✅ $f ($(wc -c < $FP)b)" || echo "  ⚠️ $f отсутствует"
done
echo ""

echo "━━━ 6. МОДУЛИ TG БОТА ━━━"
cd /root/telegram_bot
/root/telegram_bot/venv/bin/python -c "
import importlib,sys; sys.path.insert(0,'.')
mods=['gpt_addon','digest_addon','notes_addon','todo_addon','voice_addon','catchall_addon',
      'info_addon','remind_addon','word_addon','birthday_addon','features_addon',
      'inline_addon','template_addon','export_addon','undo_addon','file_summary_addon',
      'smart_search_addon','ask_addon','upd_addon','quick_addon','bot_commands',
      'bot_callbacks','rem_handlers','list_handlers','manage_handlers',
      'places_addon','geo_monitor_addon','extras_addon','gift_addon','quickmenu_addon',
      'admin_addon','tts_addon','code_addon','photo_edit_addon','rewrite_addon',
      'voice_delete_addon','voice_smart_edit_addon']
ok=fail=0
errs=[]
for m in mods:
    try: importlib.import_module(m); ok+=1
    except Exception as e: fail+=1; errs.append(f'  ❌ {m}: {e}')
for e in errs: print(e)
print(f'  ✅ {ok}/{ok+fail} модулей OK' if not fail else f'  ⚠️ {ok}/{ok+fail}, ошибок: {fail}')
" 2>&1 | grep -v "proxychains\|DLL\|config"
echo ""

echo "━━━ 7. ГЕО-НАПОМИНАНИЯ ━━━"
python3 -c "
import sqlite3, time
c = sqlite3.connect('$DB')
try:
    geo_active = c.execute(\"SELECT COUNT(*) FROM reminders WHERE kind='geo' AND enabled=1\").fetchone()[0]
    print(f'  Активных гео: {geo_active}')
    if geo_active > 0:
        users = c.execute(\"\"\"
            SELECT DISTINCT user_id FROM reminders WHERE kind='geo' AND enabled=1
        \"\"\").fetchall()
        now_ts = int(time.time())
        stale = 0
        ok = 0
        no_loc = 0
        for (uid,) in users:
            row = c.execute('SELECT updated_at, live_location_until FROM user_locations WHERE user_id=?', (uid,)).fetchone()
            if row is None:
                no_loc += 1
            else:
                upd, until = row
                if not until or until <= now_ts or now_ts - (upd or 0) > 600:
                    stale += 1
                else:
                    ok += 1
        print(f'  Юзеров с гео: {len(users)} (live OK: {ok}, stale: {stale}, без локации: {no_loc})')
    # Последний tick geo_monitor — через grep лога
    import subprocess
    last_tick = subprocess.run(['grep', '-c', 'Geo trigger\\\\|geo_monitor loop', '/root/telegram_bot/run.log'],
                               capture_output=True, text=True).stdout.strip()
    print(f'  Записей в логе: {last_tick}')
except Exception as e:
    print(f'  ⚠️ {e}')
c.close()
" 2>/dev/null
echo ""

echo "━━━ 8. UNIT ТЕСТЫ ━━━"
cd /root/telegram_bot
/root/telegram_bot/venv/bin/python -m pytest test_*.py -q --tb=line 2>&1 | tail -1 | grep -v "proxychains\|DLL\|config" | sed 's/^/  /'
echo ""

echo "━━━ 9. ОШИБКИ (последние 3) ━━━"
echo "  TG:"
E=$(grep -i "error\|exception" /root/telegram_bot/run.log 2>/dev/null | tail -3)
[ -z "$E" ] && echo "    ✅ нет" || echo "$E" | while read l; do echo "    ⚠️ ${l:0:100}"; done
echo "  VK:"
E=$(journalctl -u vk_bot --no-pager -n 50 2>/dev/null | grep -i "error\|exception" | tail -3)
[ -z "$E" ] && echo "    ✅ нет" || echo "$E" | while read l; do echo "    ⚠️ ${l:0:100}"; done
echo ""

echo "━━━ 10. GIT ━━━"
for d in /root/telegram_bot /root/vk_bot /var/www/nprunner; do
    cd "$d"; N=$(basename $d); C=$(git status --porcelain 2>/dev/null | wc -l)
    [ "$C" -eq 0 ] && echo "  ✅ $N — чисто" || echo "  ⚠️ $N — $C изменений"
done
echo ""

echo "━━━ 11. ДАШБОРД + БЭКАПЫ ━━━"
DC=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8081/ 2>/dev/null)
[ "$DC" = "200" ] && echo "  ✅ Дашборд OK" || echo "  ❌ Дашборд ($DC)"
echo "  📊 Метрик: $(python3 -c 'import json;print(len(json.load(open("/root/dashboard/metrics.json"))))' 2>/dev/null || echo 0) точек"
LB=$(ls -td /root/telegram_bot/Data/backups/*/ 2>/dev/null | head -1)
[ -n "$LB" ] && echo "  ✅ Бэкап: $(basename $LB) ($(ls $LB|wc -l) файлов)" || echo "  ⚠️ Бэкапов нет"
echo ""
echo "══════════════ Готово ══════════════"
