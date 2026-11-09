"""Проверяемое ежедневное резервное копирование и доставка архива в Telegram."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_DIR = Path("/root/telegram_bot/Data")
MOSCOW = ZoneInfo("Europe/Moscow")
MAX_TELEGRAM_BYTES = 50 * 1024 * 1024
MAX_ATTACHMENTS_BYTES = 50 * 1024 * 1024


class BackupFailure(RuntimeError):
    pass


def _atomic_json(path, payload):
    fd, tmp = tempfile.mkstemp(prefix=".backup-status-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(payload, out, ensure_ascii=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _record(root, event):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _atomic_json(root / "archive_backup_status.json", event)
    fd = os.open(root / "archive_backup_history.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:
        log.write(json.dumps(event, ensure_ascii=False) + "\n")
        log.flush()
        os.fsync(log.fileno())


def _db_backup(source, target):
    if not source.is_file() or source.is_symlink():
        raise BackupFailure("База данных недоступна: " + source.name)
    with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as old:
        with sqlite3.connect(str(target)) as new:
            old.backup(new)
            if new.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupFailure("Проверка целостности не пройдена: " + source.name)


def _tree_bytes(path):
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def _snapshot(data, staging):
    _db_backup(data / "reminders.db", staging / "reminders.db")
    if (data / "vault.db").is_file():
        _db_backup(data / "vault.db", staging / "vault.db")

    for source in sorted(data.glob("*.json")):
        if source.is_file() and not source.is_symlink():
            shutil.copy2(source, staging / source.name)
    for name in ("bday_guests.txt", "gpt_allowed_user_id.txt"):
        source = data / name
        if source.is_file() and not source.is_symlink():
            shutil.copy2(source, staging / name)

    folders = [data / name for name in ("storage", "attachments")]
    sizes = sum(_tree_bytes(folder) for folder in folders if folder.is_dir())
    omitted = []
    if sizes < MAX_ATTACHMENTS_BYTES:
        for folder in folders:
            if folder.is_dir() and not folder.is_symlink():
                shutil.copytree(folder, staging / folder.name, symlinks=True)
    else:
        omitted = [folder.name for folder in folders if folder.is_dir()]
    files = [p for p in staging.rglob("*") if p.is_file() and not p.is_symlink()]
    if len(files) < 3:
        raise BackupFailure("Недостаточно файлов в резервной копии")
    return len(files), omitted


def _make_verified_archive(staging, day, root):
    fd, name = tempfile.mkstemp(prefix=".archive-", suffix=".tar.gz", dir=str(root))
    os.close(fd)
    target = Path(name)
    try:
        with tarfile.open(target, mode="w:gz", dereference=False) as tf:
            tf.add(staging, arcname=day, recursive=True)
        with tarfile.open(target, mode="r:gz") as tf:
            members = tf.getmembers()
            if not members or not any(m.name == day + "/reminders.db" for m in members):
                raise BackupFailure("В архиве отсутствует reminders.db")
            for member in members:
                if member.isfile():
                    stream = tf.extractfile(member)
                    if stream is None:
                        raise BackupFailure("Не удалось проверить файл в архиве")
                    while stream.read(1024 * 1024):
                        pass
        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return target, digest
    except Exception:
        target.unlink(missing_ok=True)
        raise


def _publish_snapshot(staging, root, day):
    destination = root / day
    previous = root / (".previous-" + day)
    if previous.exists():
        shutil.rmtree(previous)
    if destination.exists():
        os.replace(destination, previous)
    try:
        os.replace(staging, destination)
    except Exception:
        if previous.exists():
            os.replace(previous, destination)
        raise
    if previous.exists():
        shutil.rmtree(previous)


def telegram_deliver(archive, data, day, files, size):
    if size > MAX_TELEGRAM_BYTES:
        raise BackupFailure("Архив превышает лимит Telegram 50 МБ; локальная копия сохранена")
    token = (data / "bot_token.txt").read_text(encoding="utf-8").strip()
    chat_id = (data / "gpt_allowed_user_id.txt").read_text(encoding="utf-8").strip()
    if not token or not chat_id.isdecimal():
        raise BackupFailure("Не заданы параметры Telegram")
    command = [
        "proxychains", "curl", "-sS", "--connect-timeout", "15", "--max-time", "180",
        "--config", "-",
        "-F", "chat_id=" + chat_id, "-F", "document=@" + str(archive),
        "-F", "caption=📦 Бэкап " + day + " (" + str(files) + " файлов, " + str(size) + " байт)",
    ]
    errors = []
    for attempt in range(3):
        try:
            env = dict(os.environ)
            env.pop("LD_PRELOAD", None)
            result = subprocess.run(command, input='url = "https://api.telegram.org/bot' + token + '/sendDocument"\n', capture_output=True, text=True, timeout=200, env=env)
            if result.returncode == 0:
                response = json.loads(result.stdout)
                if response.get("ok") is True:
                    message_id = response.get("result", {}).get("message_id")
                    if type(message_id) is int and message_id > 0:
                        return message_id
                errors.append("Telegram не подтвердил доставку")
            else:
                errors.append("Нет успешного HTTP-ответа")
        except (subprocess.TimeoutExpired, OSError, ValueError, TypeError):
            errors.append("Ошибка связи с Telegram")
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    raise BackupFailure("Ошибка отправки после 3 попыток: " + errors[-1])


def _prune(root, today):
    threshold = today - timedelta(days=7)
    for child in root.iterdir():
        if child.is_dir():
            try:
                day = datetime.strptime(child.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if day < threshold:
                shutil.rmtree(child)


def run(data=DATA_DIR, now=None, deliver=telegram_deliver):
    now = now or datetime.now(MOSCOW)
    date = now.astimezone(MOSCOW).date()
    day = date.isoformat()
    root = data / "backups"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = root / ".archive_backup.lock"
    with lock_path.open("a+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupFailure("Резервное копирование уже выполняется")

        started = datetime.now(timezone.utc)
        event = {"started_at": started.isoformat(), "date": day,
                 "status": "failed", "file_count": 0, "size_bytes": 0,
                 "sha256": "", "telegram_message_id": None, "omitted": []}
        staging = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=str(root)))
        archive = None
        try:
            files, omitted = _snapshot(data, staging)
            event["file_count"] = files
            event["omitted"] = omitted
            archive, digest = _make_verified_archive(staging, day, root)
            event["size_bytes"] = archive.stat().st_size
            event["sha256"] = digest
            _publish_snapshot(staging, root, day)
            message_id = deliver(archive, data, day, files, event["size_bytes"])
            if type(message_id) is not int or message_id <= 0:
                raise BackupFailure("Telegram не вернул идентификатор сообщения")
            event["telegram_message_id"] = message_id
            event["status"] = "success"
            event["error"] = ""
            try:
                _prune(root, date)
            except OSError:
                pass
            return event
        except Exception as exc:
            event["error"] = str(exc)[:300]
            raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            if archive is not None:
                archive.unlink(missing_ok=True)
            event["finished_at"] = datetime.now(timezone.utc).isoformat()
            _record(root, event)


def main():
    os.umask(0o077)
    try:
        result = run()
        print("Backup verified and delivered:", result["date"],
              "files:", result["file_count"],
              "bytes:", result["size_bytes"],
              "message_id:", result["telegram_message_id"])
        return 0
    except Exception as exc:
        print("Backup failed: " + str(exc)[:300], file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
