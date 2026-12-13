#!/usr/bin/env bash
set -Eeuo pipefail
unset LD_PRELOAD LD_LIBRARY_PATH PYTHONPATH
umask 077
export LC_ALL=C PYTHONDONTWRITEBYTECODE=1
repo=/root/telegram_bot
base=a9b753c4ecb2047f94fc1ddee4b96f627cdc2f5c
target="${1:?Exact target SHA required}"
branch=fix/shared-owner-topic-14708
old_blob=03a4f0859877a6c9a25a2a222808982ac1d4d3c5
new_blob=877a91d4b3ddf833f3cf4b0364c54868afb1b815
stamp=$(date +%Y%m%d-%H%M%S)
trap 'echo "DEPLOY_ERROR_LINE=$LINENO STATUS=$?" >&2' ERR
test "$(id -u)" = 0
[[ "$target" =~ ^[0-9a-f]{40}$ ]]
exec 9>/run/lock/npcore-shared-owner-topic-deploy.lock
flock -n 9 || { echo DEPLOY_LOCK_BUSY; exit 1; }
cd "$repo"
python="$repo/venv/bin/python"
test -x "$python"
"$python" -c 'import pytest, telegram, aiosqlite'
test "$(git branch --show-current)" = master || { echo BASE_BRANCH_FAIL; exit 1; }
test "$(git rev-parse HEAD)" = "$base" || { echo BASE_SHA_MISMATCH; exit 1; }
git fetch origin "$branch"
test "$(git rev-parse FETCH_HEAD)" = "$target"
test "$(git rev-parse "$target:shared_addon.py")" = "$new_blob"
test -f shared_addon.py && test ! -L shared_addon.py
test "$(git hash-object shared_addon.py)" = "$old_blob" || { echo SHARED_ADDON_LOCAL_CONTENT_MISMATCH; exit 1; }
test -z "$(git status --porcelain -- shared_addon.py)" || { echo SHARED_ADDON_LOCAL_CHANGES; exit 1; }
systemctl is-active --quiet united_bot
systemctl is-active --quiet dashboard
curl -fsS --max-time 10 http://127.0.0.1:8081/api/health >/dev/null
stage=$(mktemp -d /root/.npcore-shared-topic-local.XXXXXX)
backup="/root/npcore-shared-topic-backups/local-$stamp"
changed=0
success=0
patchtmp=''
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
snapshot(){
    git status --porcelain -- . ':!shared_addon.py'
    git diff --binary -- . ':!shared_addon.py'
    git diff --cached --binary
    sha256sum bot.py shared_core.py npcore_dm_media_receiver.py
}
cleanup(){
    local rc=$? bad=0
    trap - EXIT INT TERM ERR
    set +e
    if [ "$success" -ne 1 ] && [ "$changed" -eq 1 ]; then
        systemctl stop united_bot || bad=1
        local restore
        restore=$(mktemp "$repo/.shared_addon.restore.XXXXXX") || bad=1
        if [ "$bad" -eq 0 ]; then
            cp -a -- "$backup/shared_addon.py" "$restore" && mv -f -- "$restore" "$repo/shared_addon.py" || bad=1
        fi
        systemctl start united_bot || bad=1
        health || bad=1
        if [ "$bad" -eq 0 ]; then echo SHARED_OWNER_TOPIC_ROLLBACK=PASS; else echo SHARED_OWNER_TOPIC_ROLLBACK=FAIL; rc=2; fi
    fi
    if [ -n "$patchtmp" ]; then rm -f -- "$patchtmp"; fi
    rm -rf -- "$stage"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
snapshot > "$stage/before"
dashboard_pid=$(systemctl show dashboard -p MainPID --value)
mkdir -m 700 "$stage/work"
git archive "$base" | tar -xf - -C "$stage/work"
# Use the actual production versions of these files without modifying them.
for name in bot.py shared_core.py npcore_dm_media_receiver.py; do
    test -f "$repo/$name" && test ! -L "$repo/$name"
    cp -a -- "$repo/$name" "$stage/work/$name"
done
for name in shared_addon.py test_shared_notifications.py test_shared_broadcasts.py test_shared_reminders.py test_shared_list_schedules.py test_shared_next_day_cleanup.py test_shared.py test_shared_history_delete.py test_shared_groups.py test_shared_quantity.py test_shared_item_order.py; do
    git show "$target:$name" > "$stage/work/$name"
done
test "$(git hash-object "$stage/work/shared_addon.py")" = "$new_blob"
mkdir -m 700 "$stage/private"
for name in bot userbot npcore config user-telegram dashboard; do mkdir -m 700 "$stage/private/$name"; done
(
    cd "$stage/work"
    unshare --mount --net --propagation private --fork /bin/bash -s -- "$stage/private" "$python" <<'ISOLATED'
set -Eeuo pipefail
mount --bind "$1/bot" /root/telegram_bot/Data
for pair in "userbot:/root/tg_userbot/Data" "npcore:/var/lib/npcore" "config:/root/.config/npcore" "user-telegram:/var/lib/npcore-user-telegram" "dashboard:/root/dashboard/Data"; do
    dest=${pair#*:}
    if [ -d "$dest" ]; then mount --bind "$1/${pair%%:*}" "$dest"; fi
done
echo ISOLATED_PRODUCTION_DATA_AND_NETWORK=PASS
"$2" -m py_compile shared_addon.py
"$2" -m pytest --noconftest -q -p no:cacheprovider test_shared_next_day_cleanup.py test_shared.py test_shared_history_delete.py test_shared_groups.py test_shared_quantity.py test_shared_reminders.py test_shared_item_order.py test_shared_notifications.py test_shared_broadcasts.py test_shared_list_schedules.py
ISOLATED
)
echo SHARED_OWNER_TOPIC_REGRESSION=PASS
snapshot > "$stage/after-tests"
cmp -s "$stage/before" "$stage/after-tests" || { echo LOCAL_FILES_CHANGED_DURING_TESTS; exit 1; }
test "$(git rev-parse HEAD)" = "$base"
test "$(git hash-object shared_addon.py)" = "$old_blob"
test -z "$(git status --porcelain -- shared_addon.py)"
mkdir -m 700 -p "$backup"
cp -a -- shared_addon.py "$backup/shared_addon.py"
printf '%s\n' "$base" > "$backup/base.sha"
printf '%s\n' "$target" > "$backup/source.sha"
patchtmp=$(mktemp "$repo/.shared_addon.deploy.XXXXXX")
cp -a -- shared_addon.py "$patchtmp"
cat "$stage/work/shared_addon.py" > "$patchtmp"
test "$(git hash-object "$patchtmp")" = "$new_blob"
changed=1
systemctl stop united_bot
mv -f -- "$patchtmp" shared_addon.py
patchtmp=''
systemctl start united_bot
health
test "$(systemctl show dashboard -p MainPID --value)" = "$dashboard_pid"
test "$(git rev-parse HEAD)" = "$base"
test "$(git hash-object shared_addon.py)" = "$new_blob"
snapshot > "$stage/after-deploy"
cmp -s "$stage/before" "$stage/after-deploy"
echo EXISTING_LOCAL_CHANGES_UNCHANGED=PASS
echo DASHBOARD_UNCHANGED=PASS
echo "HEAD_UNCHANGED=$base"
echo "SHARED_ADDON_SOURCE=$target"
echo "BACKUP=$backup"
success=1
echo SHARED_OWNER_TOPIC_LOCAL_DEPLOY=PASS
