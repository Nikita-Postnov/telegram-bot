#!/usr/bin/env bash
set -Eeuo pipefail
unset LD_PRELOAD LD_LIBRARY_PATH PYTHONPATH
umask 077

if (( $# != 1 )) || [[ ! "$1" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Использование: bash deploy_shared_next_day_cleanup_20261114.sh <SHA>"
  exit 2
fi

bot=/root/telegram_bot
dashboard=/root/dashboard
bot_service=united_bot.service
dashboard_service=dashboard.service
database=/root/telegram_bot/Data/reminders.db
python=/root/telegram_bot/venv/bin/python
old=d79bc84628af3560a0876ac6ccb50a4f15c8fa88
target="$1"
branch=feat/shared-completed-next-day-cleanup-20261114

mkdir -p /root/npcore-deploy-backups
backup=$(mktemp -d /root/npcore-deploy-backups/shared-daily-cleanup-XXXXXXXX)
wt="$backup/worktree"
updated=0

finish() {
  rc=$?
  trap - EXIT
  cd /root
  git -C "$bot" worktree remove --force "$wt" >/dev/null 2>&1 || true
  if (( rc != 0 )); then
    echo "=== ОШИБКА ОБНОВЛЕНИЯ ==="
    if (( updated == 1 )); then
      echo "=== ВОССТАНОВЛЕНИЕ КОДА ==="
      git -C "$bot" reset --hard "$old" || true
      systemctl restart "$bot_service" || true
      systemctl restart "$dashboard_service" || true
      systemctl is-active --quiet "$bot_service" && echo "ROLLBACK_BOT_ACTIVE" || true
      systemctl is-active --quiet "$dashboard_service" && echo "ROLLBACK_DASHBOARD_ACTIVE" || true
    fi
    echo "DEPLOY_FAILED"
    echo "REPORT=$backup"
  fi
  exit "$rc"
}
trap finish EXIT

echo "=== ПРОВЕРКА ТЕКУЩЕЙ ВЕРСИИ ==="
test "$(git -C "$bot" rev-parse HEAD)" = "$old"
test "$(git -C "$bot" branch --show-current)" = master
test -z "$(git -C "$bot" status --porcelain --untracked-files=no)"
test -x "$python"
test -s "$database"
systemctl is-active --quiet "$bot_service"
systemctl is-active --quiet "$dashboard_service"

echo "=== ПРОВЕРКА ОБНОВЛЕНИЯ ==="
git -C "$bot" fetch origin   "refs/heads/$branch:refs/remotes/origin/$branch"
actual=$(git -C "$bot" rev-parse "refs/remotes/origin/$branch")
echo "EXPECTED=$target"
echo "ACTUAL=$actual"
test "$actual" = "$target"
git -C "$bot" merge-base --is-ancestor "$old" "$target"
git -C "$bot" worktree add --detach "$wt" "$target"

echo "=== РЕЗЕРВНАЯ КОПИЯ БАЗЫ ДАННЫХ ==="
"$python" - "$database" "$backup/reminders.before.sqlite3" <<'PY'
import sqlite3
import sys
source, destination = sys.argv[1:3]
with sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30) as original:
    with sqlite3.connect(destination, timeout=30) as snapshot:
        original.backup(snapshot)
        if snapshot.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise RuntimeError('Проверка копии базы данных не пройдена')
print('SQLITE_BACKUP_PASS')
PY
cp -p "$bot/shared_core.py" "$backup/shared_core.py"
cp -p "$bot/shared_addon.py" "$backup/shared_addon.py"

echo "=== ПРОВЕРКА СИНТАКСИСА ==="
"$python" - "$wt/shared_core.py" "$wt/shared_addon.py" "$wt/test_shared_next_day_cleanup.py" <<'PY'
import pathlib
import sys
for name in sys.argv[1:]:
    compile(pathlib.Path(name).read_bytes(), name, 'exec')
print('SYNTAX_PASS')
PY

echo "=== КОНТРОЛЬ ИЗОЛЯЦИИ МОДУЛЕЙ ==="
(
  cd "$wt"
  PYTHONPATH="$wt" "$python" - "$wt" <<'PY'
import pathlib
import sys
import shared_core
import shared_addon
root = pathlib.Path(sys.argv[1]).resolve()
for module in (shared_core, shared_addon):
    actual = pathlib.Path(module.__file__).resolve()
    expected = root / (module.__name__ + '.py')
    if actual != expected:
        raise RuntimeError(f'Загружена рабочая версия вместо тестовой: {actual}')
if not callable(getattr(shared_core, 'cleanup_completed', None)):
    raise RuntimeError('В кандидате отсутствует очистка общих списков')
print('TEST_IMPORT_ISOLATED')
PY
)

echo "=== ТЕСТЫ НА ВРЕМЕННОЙ БАЗЕ ==="
(
  cd "$wt"
  PYTHONPATH="$wt" timeout 180 "$python" -m unittest -q test_shared_next_day_cleanup
) > "$backup/cleanup-tests.log" 2>&1 || {
  cat "$backup/cleanup-tests.log"
  exit 1
}
tail -12 "$backup/cleanup-tests.log"
echo "NEXT_DAY_TESTS_PASS"

echo "=== РЕГРЕССИЯ ОБЩИХ СПИСКОВ ==="
(
  cd "$wt"
  PYTHONPATH="$wt" timeout 480 "$python" -m pytest -q     test_shared.py test_shared_history_delete.py     test_shared_groups.py test_shared_quantity.py     test_shared_reminders.py test_shared_broadcasts.py
) > "$backup/regression.log" 2>&1 || {
  tail -85 "$backup/regression.log"
  exit 1
}
tail -12 "$backup/regression.log"
echo "SHARED_REGRESSION_PASS"

echo "=== УСТАНОВКА ==="
updated=1
git -C "$bot" merge --ff-only "$target"
test "$(git -C "$bot" rev-parse HEAD)" = "$target"

echo "=== ПЕРЕЗАПУСК СЛУЖБ ==="
systemctl restart "$bot_service"
systemctl restart "$dashboard_service"
sleep 6
for service in "$bot_service" "$dashboard_service"; do
  systemctl is-active --quiet "$service"
  pid=$(systemctl show "$service" -p MainPID --value)
  test "$pid" -gt 0
  kill -0 "$pid"
done

echo "=== РЕЗУЛЬТАТ ==="
echo "DEPLOY_SUCCESS"
echo "VERSION=$target"
echo "NEXT_DAY_TESTS_PASS"
echo "SHARED_REGRESSION_PASS"
echo "BOT_ACTIVE"
echo "DASHBOARD_ACTIVE"
echo "REPORT=$backup"
