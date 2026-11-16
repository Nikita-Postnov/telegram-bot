#!/usr/bin/env bash
set -Eeuo pipefail
unset LD_PRELOAD LD_LIBRARY_PATH PYTHONPATH
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
umask 077

repo=/root/telegram_bot
service=united_bot.service
branch=fix/groq-openrouter-chat-fallback-20261116
base=89432bd9ccdc9481e4390c723f49653f4012f7e1
keyfile=/root/telegram_bot/Data/openrouter_key.txt
python=/root/telegram_bot/venv/bin/python
mkdir -p /root/npcore-deploy-backups
report=$(mktemp -d /root/npcore-deploy-backups/groq-fallback-XXXXXXXX)
worktree="$report/source"
old=""
installed=0
pushed=0

finish() {
  rc=$?
  trap - EXIT
  cd /root
  if (( rc != 0 && installed == 1 && pushed == 0 )); then
    echo '=== ВОССТАНОВЛЕНИЕ ПРЕЖНЕЙ ВЕРСИИ ==='
    git -C "$repo" reset --hard "$old" || true
    systemctl restart "$service" || true
    systemctl is-active --quiet "$service" && echo ROLLBACK_BOT_ACTIVE || true
  fi
  git -C "$repo" worktree remove --force "$worktree" >/dev/null 2>&1 || true
  echo "REPORT=$report"
  if ((rc == 0)); then echo GROQ_FALLBACK_DEPLOY_PASS; else echo GROQ_FALLBACK_DEPLOY_FAILED; fi
  exit "$rc"
}
trap finish EXIT

echo '=== ПРОВЕРКА РАБОЧЕЙ ВЕРСИИ ==='
old=$(git -C "$repo" rev-parse HEAD)
test "$old" = "$base" || { echo "VERSION_MISMATCH: current=$old expected=$base"; exit 1; }
test "$(git -C "$repo" branch --show-current)" = master
test -z "$(git -C "$repo" status --porcelain --untracked-files=no)"
test -x "$python"
systemctl is-active --quiet "$service"

echo '=== ПРОВЕРКА ДОСТУПНОСТИ РЕЗЕРВНОГО API ==='
test -s "$keyfile" || { echo OPENROUTER_KEY_MISSING; exit 1; }
# Постнов Никита
# Сначала проверяем конкретную бесплатную модель, затем бесплатный маршрутизатор.
preflight=0
for model in google/gemma-4-26b-a4b-it:free openrouter/free; do
  body="$report/openrouter-$(echo "$model" | tr '/:' '--').json"
  request=$("$python" - "$model" <<'PY'
import json,sys
print(json.dumps({
    "model": sys.argv[1],
    "messages": [{"role": "user", "content": "Ответь одним словом: ОК"}],
    "max_tokens": 1024,
    "reasoning": {"enabled": False},
}, ensure_ascii=False))
PY
)
  code=$(
    printf 'header = "Authorization: Bearer %s"\\n' "$(tr -d '\\r\\n' < "$keyfile")" |
      /usr/bin/curl -sS --connect-timeout 10 --max-time 80 \\
        --noproxy '' --socks5-hostname 127.0.0.1:1081 \\
        --config - --header 'Content-Type: application/json' \\
        --data "$request" --output "$body" --write-out '%{http_code}' \\
        https://openrouter.ai/api/v1/chat/completions
  ) || code=000
  echo "OPENROUTER_MODEL=$model HTTP=$code"
  if "$python" - "$body" "$code" <<'PY'
import json,sys
path, status = sys.argv[1:3]
try:
    with open(path,encoding="utf-8") as f:
        data=json.load(f)
except (OSError, ValueError):
    print("OPENROUTER_RESPONSE_NOT_JSON")
    sys.exit(1)
error=data.get("error") or {}
if error:
    print("API_ERROR="+str(error.get("message",""))[:180])
choices=data.get("choices") or []
first=choices[0] if choices else {}
message=first.get("message") or {}
content=message.get("content")
if isinstance(content,list):
    content="".join(x.get("text","") for x in content if isinstance(x,dict))
if status=="200" and isinstance(content,str) and content.strip():
    print("OPENROUTER_CHAT_PASS")
    print("SELECTED_MODEL="+str(data.get("model","unknown"))[:100])
    sys.exit(0)
usage=data.get("usage") or {}
print("EMPTY_CONTENT_MODEL="+str(data.get("model","unknown"))[:100])
print("FINISH_REASON="+str(first.get("finish_reason","unknown"))[:40])
print("COMPLETION_TOKENS="+str(usage.get("completion_tokens","unknown"))[:20])
print("REASONING_PRESENT="+str(bool(message.get("reasoning") or message.get("reasoning_details"))))
sys.exit(1)
PY
  then
    preflight=1
    break
  fi
done
if (( preflight != 1 )); then
  echo 'Резервный провайдер не вернул текст; сервер не изменён'
  exit 1
fi

echo '=== ПОЛУЧЕНИЕ ИЗОЛИРОВАННОГО КАНДИДАТА ==='
git -C "$repo" fetch -q origin "refs/heads/master:refs/remotes/origin/master" "refs/heads/$branch:refs/remotes/origin/$branch"
test "$(git -C "$repo" rev-parse origin/master)" = "$old" || {
  echo 'GitHub master уже обновился; установка остановлена'; exit 1;
}
target=$(git -C "$repo" rev-parse "origin/$branch")
git -C "$repo" merge-base --is-ancestor "$old" "$target"
git -C "$repo" worktree add --detach "$worktree" "$target"

echo '=== ПРОВЕРКА ТЕСТОВ В ОТДЕЛЬНОЙ КОПИИ ==='
(
  cd "$worktree"
  "$python" - <<'PY'
from pathlib import Path
for name in ('gpt_addon.py','net_utils.py','test_gpt_chat_fallback.py'):
    compile(Path(name).read_bytes(), name, 'exec')
print('SYNTAX_PASS')
PY
  PYTHONPATH="$worktree" "$python" -m unittest -q test_gpt_chat_fallback
) > "$report/test.log" 2>&1 || {
  cat "$report/test.log"
  exit 1
}
tail -12 "$report/test.log"
echo 'GROQ_FALLBACK_TESTS_PASS'

echo '=== ПРОВЕРКА ВОЗМОЖНОСТИ СИНХРОНИЗАЦИИ GITHUB ==='
git -C "$repo" push --dry-run origin "$target:refs/heads/master" > "$report/push-dry-run.log" 2>&1 || {
  echo 'Не удалось подтвердить синхронизацию GitHub'; exit 1;
}

echo '=== УСТАНОВКА ==='
git -C "$repo" merge --ff-only "$target"
installed=1
systemctl restart "$service"
sleep 6
systemctl is-active --quiet "$service"
pid=$(systemctl show "$service" --property=MainPID --value)
test "$pid" -gt 0
kill -0 "$pid"
echo 'BOT_ACTIVE'

echo '=== СИНХРОНИЗАЦИЯ GITHUB ==='
git -C "$repo" push origin "$target:refs/heads/master" > "$report/push.log" 2>&1 || {
  echo 'GitHub отклонил обновление; будет выполнен откат'; exit 1;
}
pushed=1
echo "INSTALLED_SHA=$target"
echo 'GROQ_FALLBACK_READY'
