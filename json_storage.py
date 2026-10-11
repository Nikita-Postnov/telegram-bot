"""Atomic JSON storage; unreadable files never become empty writable data."""
from contextvars import ContextVar
from pathlib import Path
import json
import os
import stat
import tempfile
import record_history


class StorageError(RuntimeError):
    pass


class StorageConflict(StorageError):
    pass


# Copy on update: concurrent request tasks must not share a mutable snapshot.
_snapshots = ContextVar("json_storage_snapshots", default=None)


def begin_request():
    return _snapshots.set({})


def end_request(token):
    _snapshots.reset(token)


def _remember(path, raw):
    snapshots = dict(_snapshots.get() or {})
    snapshots[path] = raw
    _snapshots.set(snapshots)


def _raw(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def read(path, default=None, expected_type=None):
    path = Path(path).absolute()
    try:
        raw = _raw(path)
        data = ([] if default is None else default) if raw is None else json.loads(raw)
        if raw is not None and (not isinstance(data, (list, dict)) or
                                (expected_type is not None and not isinstance(data, expected_type))):
            raise ValueError("unexpected JSON structure")
    except (OSError, ValueError, UnicodeError) as failure:
        raise StorageError("Не удалось прочитать хранилище. Исходные данные сохранены; изменения не записаны") from failure
    _remember(path, raw)
    return data


def write(path, data, *, restored=()):
    path = Path(path).absolute()
    temporary = None
    try:
        # Validate before touching the destination or allocating temporary files.
        json.dumps(data, ensure_ascii=False)
        import fcntl
        # Same lock as quick_notes/record_attachments, kept separate from replaced JSON.
        with open(str(path) + ".quick.lock", "a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            current = _raw(path)
            snapshots = _snapshots.get() or {}
            if path in snapshots and snapshots[path] != current:
                raise StorageConflict("Записи изменились во время сохранения. Обнови список и повтори действие")
            record_history.prepare(path, current, data, restored=restored)
            payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            metadata = path.stat() if current is not None else None
            descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".json-save-", suffix=".tmp")
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fchmod(handle.fileno(), stat.S_IMODE(metadata.st_mode) if metadata else 0o600)
                if metadata and hasattr(os, "fchown"):
                    os.fchown(handle.fileno(), metadata.st_uid, metadata.st_gid)
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            _remember(path, payload)
    except StorageError:
        raise
    except (OSError, ValueError, TypeError) as failure:
        raise StorageError("Не удалось сохранить изменения. Повтори действие") from failure
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def allocate_id(records, sequence_path):
    """Reserve a monotonic ID across bot/dashboard processes and deletions."""
    path = Path(sequence_path).absolute()
    temporary = None
    try:
        import fcntl
        maximum = max((item["id"] for item in records if isinstance(item, dict) and
                       type(item.get("id")) is int), default=0)
        with open(str(path) + ".lock", "a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            raw = _raw(path)
            saved = int(raw) if raw is not None else 0
            if saved < 0:
                raise ValueError("negative sequence")
            result = max(0, maximum, saved) + 1
            descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".id-save-", suffix=".tmp")
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(str(result).encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            return result
    except (OSError, ValueError) as failure:
        raise StorageError("Не удалось выделить номер записи. Запись не создана") from failure
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)
