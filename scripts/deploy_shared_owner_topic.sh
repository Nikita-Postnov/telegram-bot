#!/usr/bin/env bash
set -Eeuo pipefail
unset LD_PRELOAD LD_LIBRARY_PATH PYTHONPATH
umask 077
export LC_ALL=C PYTHONDONTWRITEBYTECODE=1
repo=/root/telegram_bot
previous=d2fad045403eafc591971dd566e6a7d6ea56d412
target="${1:?Exact target SHA required}"
branch=fix/shared-owner-topic-14708
stamp=$(date +%Y%m%d-%H%M%S)
test "$(id -u)" = 0
[[ "$target" =~ ^[0-9a-f]{40}$ ]]
exec 9>/run/lock/npcore-shared-owner-topic-deploy.lock
flock -n 9
cd "$repo"
base_check(){
    test "$(git branch --show-current)" = master
    test -z "$(git status --porcelain)"
    test "$(git rev-parse HEAD)" = "$previous"
    systemctl is-active --quiet united_bot
    systemctl is-active --quiet dashboard
    curl -fsS --max-time 10 http://127.0.0.1:8081/api/health >/dev/null
}
fetch_check(){
    git fetch origin master
    test "$(git rev-parse FETCH_HEAD)" = "$previous"
    git fetch origin "$branch"
    test "$(git rev-parse FETCH_HEAD)" = "$target"
    git merge-base --is-ancestor "$previous" "$target"
}
base_check
fetch_check
while IFS= read -r path; do
    case "$path" in
      shared_addon.py|test_shared_notifications.py|test_shared_broadcasts.py|test_shared_reminders.py|test_shared_list_schedules.py|.github/workflows/shared-completed-dates.yml|scripts/deploy_shared_owner_topic.sh) ;;
      *) echo "UNEXPECTED_PATH=$path"; exit 1;;
    esac
done < <(git diff --name-only "$previous" "$target")
git diff --quiet "$previous" "$target" -- shared_core.py config.py bot.py notification_preferences.py users_registry.py
python=''
for p in "$repo/venv/bin/python" "$repo/.venv/bin/python" /usr/bin/python3; do
    if test -x "$p" && "$p" -c 'import pytest, telegram, aiosqlite' >/dev/null 2>&1; then
        python="$p"
        break
    fi
done
test -n "$python" || { echo BOT_TEST_DEPENDENCIES_MISSING; exit 1; }
stage=$(mktemp -d /root/.npcore-shared-topic-test.XXXXXX)
backup="/root/npcore-shared-topic-backups/$stamp"
changed=0
success=0
worktree=0
health(){
    local first
    systemctl is-active --quiet united_bot || return 1
    first=$(systemctl show united_bot -p MainPID --value)
    [[ "$first" =~ ^[1-9][0-9]*$ ]] || return 1
    sleep 12
    systemctl is-active --quiet united_bot &&
    test "$(systemctl show united_bot -p MainPID --value)" = "$first" &&
    systemctl is-active --quiet dashboard &&
    curl -fsS --max-time 10 http://127.0.0.1:8081/api/health >/dev/null
}
cleanup(){
    local rc=$? bad=0
    trap - EXIT INT TERM
    set +e
    if [ "$success" -ne 1 ] && [ "$changed" -eq 1 ]; then
        systemctl stop united_bot || bad=1
        git -C "$repo" reset --keep "$previous" || bad=1
        systemctl start united_bot || bad=1
        health || bad=1
        if [ "$bad" -eq 0 ]; then echo SHARED_OWNER_TOPIC_ROLLBACK=PASS; else echo SHARED_OWNER_TOPIC_ROLLBACK=FAIL; rc=2; fi
    fi
    if [ "$worktree" -eq 1 ]; then git -C "$repo" worktree remove --force "$stage" || echo STAGE_CLEANUP_FAILED; else rmdir "$stage"; fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
git worktree add --detach "$stage" "$target"
worktree=1
(
    cd "$stage"
    isolated=$(mktemp -d "$stage/.private-test.XXXXXX")
    mkdir -m 700 "$isolated/bot" "$isolated/userbot" "$isolated/npcore" "$isolated/config" "$isolated/user-telegram"
    unshare --mount --net --propagation private --fork /bin/bash -s -- "$isolated" "$python" <<'ISOLATED'
set -Eeuo pipefail
mount --bind "$1/bot" /root/telegram_bot/Data
for pair in "userbot:/root/tg_userbot/Data" "npcore:/var/lib/npcore" "config:/root/.config/npcore" "user-telegram:/var/lib/npcore-user-telegram"; do
    dest=${pair#*:}
    if [ -d "$dest" ]; then mount --bind "$1/${pair%%:*}" "$dest"; fi
done
echo ISOLATED_PRODUCTION_DATA_AND_NETWORK=PASS
"$2" -m py_compile shared_addon.py
"$2" -m pytest --noconftest -q test_shared_next_day_cleanup.py test_shared.py test_shared_history_delete.py test_shared_groups.py test_shared_quantity.py test_shared_reminders.py test_shared_item_order.py test_shared_notifications.py test_shared_broadcasts.py test_shared_list_schedules.py
ISOLATED
    rm -rf -- "$isolated"
)
echo SHARED_OWNER_TOPIC_REGRESSION=PASS
base_check
fetch_check
dashboard_pid=$(systemctl show dashboard -p MainPID --value)
mkdir -m 700 -p "$backup"
cp -a -- "$repo/shared_addon.py" "$backup/"
printf '%s\n' "$previous" > "$backup/previous.sha"
git branch "backup/before-shared-owner-topic-$stamp" "$previous"
changed=1
systemctl stop united_bot
git merge --ff-only "$target"
systemctl start united_bot
health
test "$(systemctl show dashboard -p MainPID --value)" = "$dashboard_pid"
test "$(git rev-parse HEAD)" = "$target"
test -z "$(git status --porcelain)"
echo DASHBOARD_UNCHANGED=PASS
echo "HEAD=$target"
echo "BACKUP=$backup"
success=1
echo SHARED_OWNER_TOPIC_SERVER_DEPLOY=PASS
if git push origin "$target:refs/heads/master"; then echo GITHUB_MASTER_SYNC=PASS; else echo GITHUB_MASTER_SYNC=FAIL_SERVER_ALREADY_DEPLOYED; exit 3; fi
echo SHARED_OWNER_TOPIC_DEPLOY=PASS
