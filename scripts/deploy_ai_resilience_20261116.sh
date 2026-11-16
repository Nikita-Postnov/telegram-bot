#!/usr/bin/env bash
set -Eeuo pipefail
unset LD_PRELOAD LD_LIBRARY_PATH PYTHONPATH
umask 077

if (( $# != 1 )) || [[ ! "$1" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Использование: bash deploy_ai_resilience_20261116.sh <SHA>"
    exit 2
fi

repo=/root/telegram_bot
python="$repo/venv/bin/python"
service=united_bot.service
branch=feat/ai-resilient-routing-20261116
old=033eb97a7be91cd2f56ef1df529202c7732c4ac2
target="$1"
mkdir -p /root/npcore-deploy-backups
report=$(mktemp -d /root/npcore-deploy-backups/ai-resilience-XXXXXXXX)
wt="$report/source"
updated=0
pushed=0

finish() {
    rc=$?
    trap - EXIT
    cd /root
    if (( rc != 0 && updated == 1 && pushed == 0 )); then
        echo "=== ОТКАТ К ПРЕДЫДУЩЕЙ РАБОЧЕЙ ВЕРСИИ ==="
        git -C "$repo" reset --hard "$old" || true
        systemctl restart "$service" || true
        if systemctl is-active --quiet "$service"; then
            echo "ROLLBACK_BOT_ACTIVE"
        fi
    fi
    git -C "$repo" worktree remove --force "$wt" >/dev/null 2>&1 || true
    echo "REPORT=$report"
    if (( rc == 0 )); then
        echo "AI_RESILIENCE_DEPLOY_PASS"
    else
        echo "AI_RESILIENCE_DEPLOY_FAILED"
    fi
    exit "$rc"
}
trap finish EXIT

echo "=== СВЕРКА СОСТОЯНИЯ СЕРВЕРА ==="
current=$(git -C "$repo" rev-parse HEAD)
if [[ "$current" == "$target" ]]; then
    systemctl is-active --quiet "$service"
    echo "ALREADY_DEPLOYED=$target"
    exit 0
fi
test "$current" = "$old" || {
    echo "VERSION_MISMATCH current=$current expected=$old"
    exit 1
}
test "$(git -C "$repo" branch --show-current)" = master
test -z "$(git -C "$repo" status --porcelain --untracked-files=no)"
test -x "$python"
systemctl is-active --quiet "$service"

echo "=== ПОЛУЧЕНИЕ ИСХОДНИКОВ ==="
git -C "$repo" fetch -q origin \
    "refs/heads/master:refs/remotes/origin/master" \
    "refs/heads/$branch:refs/remotes/origin/$branch"
test "$(git -C "$repo" rev-parse refs/remotes/origin/master)" = "$old"
test "$(git -C "$repo" rev-parse "refs/remotes/origin/$branch")" = "$target"
git -C "$repo" merge-base --is-ancestor "$old" "$target"
git -C "$repo" worktree add --detach "$wt" "$target"
git -C "$repo" diff --name-only "$old" "$target" > "$report/changed-files.txt"

echo "=== КОПИРОВАНИЕ ПРЕЖНЕГО МОДУЛЯ ==="
cp -p "$repo/net_utils.py" "$report/net_utils.py.before"

echo "=== ТЕСТЫ КАНДИДАТА (БЕЗ ОБРАЩЕНИЙ К ПЛАТНЫМ API) ==="
(
    cd "$wt"
    "$python" - <<'PY'
from pathlib import Path
for name in ('net_utils.py','test_gpt_chat_fallback.py',
             'test_ai_resilient_routing.py'):
    compile(Path(name).read_bytes(),name,'exec')
print('PYTHON_SYNTAX_PASS')
PY
    PYTHONPATH="$wt" timeout 180 "$python" -m unittest -q \
        test_gpt_chat_fallback test_ai_resilient_routing
) > "$report/tests.log" 2>&1 || {
    cat "$report/tests.log"
    exit 1
}
tail -22 "$report/tests.log"
grep -Eq '^Ran (12|[1-9][0-9]+) tests in ' "$report/tests.log"
grep -qx 'OK' "$report/tests.log"
echo "AI_RESILIENCE_TESTS_PASS"

echo "=== ПРОВЕРКА СИНХРОНИЗАЦИИ GITHUB ==="
git -C "$repo" push --dry-run origin "$target:refs/heads/master" \
    > "$report/push-check.log" 2>&1 || {
    echo "PUSH_DRY_RUN_FAILED"
    exit 1
}

echo "=== УСТАНОВКА ==="
git -C "$repo" merge --ff-only "$target"
updated=1
systemctl restart "$service"
sleep 6
systemctl is-active --quiet "$service"
pid=$(systemctl show "$service" -p MainPID --value)
test "$pid" -gt 0
kill -0 "$pid"
echo "BOT_ACTIVE"

echo "=== СИНХРОНИЗАЦИЯ С GITHUB ==="
git -C "$repo" push origin "$target:refs/heads/master" \
    > "$report/push.log" 2>&1 || {
    tail -15 "$report/push.log"
    exit 1
}
pushed=1
echo "INSTALLED_SHA=$target"
echo "AI_RESILIENCE_READY"
