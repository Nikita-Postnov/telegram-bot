"""History lives in the same atomic JSON commit as each note/task change.

Shared with the bot. Files and link identities stay on the current record;
historical content never holds an attachment path or a second copy of a file.
"""
import copy
import hashlib
import json
from pathlib import Path
import time
import uuid

OWNER = 507121583
LIMIT = 50
BYTE_LIMIT = 256 * 1024
INTERNAL = {'_history', '_history_at', '_history_trimmed', '_revision'}


def kind_for(path):
    return {'notes.json': 'note', 'todos.json': 'todo'}.get(Path(path).name)


def entries(data, kind):
    if kind == 'note' and isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and type(item.get('id')) is int:
                yield str(item.get('user_id') or OWNER), item['id'], None, item
    elif kind == 'todo' and isinstance(data, dict):
        for owner, lists in data.items():
            if isinstance(lists, list):
                groups = [(str(OWNER), owner, lists)]
            elif isinstance(lists, dict):
                groups = [(str(owner), name, values) for name, values in lists.items()]
            else:
                continue
            for uid, name, values in groups:
                if isinstance(values, list):
                    for item in values:
                        if isinstance(item, dict) and type(item.get('id')) is int:
                            yield uid, item['id'], name, item


def state(item, kind, name=None):
    value = {'text': item.get('text', '')}
    if kind == 'note':
        value['tags'] = copy.deepcopy(item.get('tags') or [])
    else:
        value.update(list=name or item.get('list') or 'default', done=bool(item.get('done')),
            priority=item.get('priority', 'normal'), deadline_at=item.get('deadline_at'),
            subtasks=copy.deepcopy(item.get('subtasks') or []))
        if item.get('done') and item.get('done_at'):
            value['done_at'] = item['done_at']
    return value


def revision(item, kind, name=None):
    current = {key: value for key, value in item.items() if key not in INTERNAL and key != 'list'}
    if kind == 'todo':
        current['list'] = name or item.get('list') or 'default'
    payload = json.dumps(current, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(payload).hexdigest()


def public(item, kind, name=None):
    result = {key: value for key, value in item.items() if key not in INTERNAL}
    if kind == 'todo':
        result['list'] = name or item.get('list') or 'default'
    result['_revision'] = revision(item, kind, name)
    return result


def prepare(path, raw, data, *, restored=()):
    """Called under the writer's existing lock, before serializing a new file."""
    kind = kind_for(path)
    if kind is None:
        return
    previous = json.loads(raw) if raw else ([] if kind == 'note' else {})
    old = {}
    for uid, rid, name, item in entries(previous, kind):
        key = (uid, rid)
        old[key] = None if key in old else (name, item)
    incoming = list(entries(data, kind))
    counts = {}
    for uid, rid, _, _ in incoming:
        counts[uid, rid] = counts.get((uid, rid), 0) + 1
    now = int(time.time())
    for uid, rid, name, item in incoming:
        if counts[uid, rid] != 1:
            continue  # Ambiguous legacy numbers are never used to inherit history.
        before = old.get((uid, rid))
        source = before[1] if before else None
        same = source is not None and (not item.get('record_uid') or
            not source.get('record_uid') or item['record_uid'] == source['record_uid'])
        if same:
            history = copy.deepcopy(source.get('_history') or [])
            if not isinstance(history, list):
                history = []
            history = [row for row in history if isinstance(row, dict) and isinstance(row.get('state'), dict)
                       and isinstance(row.get('version'), str)]
            changed = state(source, kind, before[0]) != state(item, kind, name)
            if changed or source.get('record_uid') or item.get('record_uid'):
                item['record_uid'] = source.get('record_uid') or item.get('record_uid') or uuid.uuid4().hex
            if changed:
                history.append({'version': uuid.uuid4().hex,
                    'at': source.get('_history_at') or source.get('edited_at') or source.get('created_at'),
                    'state': state(source, kind, before[0])})
            trimmed = bool(source.get('_history_trimmed'))
            if len(history) > LIMIT:
                history = history[-LIMIT:]
                trimmed = True
            # Retain at least the last version even for an unusually large legacy note.
            while len(history) > 1 and len(json.dumps(history, ensure_ascii=False).encode()) > BYTE_LIMIT:
                history.pop(0)
                trimmed = True
            if history:
                item['_history'] = history
            else:
                item.pop('_history', None)
            if trimmed:
                item['_history_trimmed'] = True
            if changed:
                item['_history_at'] = now
            elif source.get('_history_at'):
                item['_history_at'] = source['_history_at']
        elif item.get('record_uid') in restored:
            # Only the server's trusted undo slot may bring back a deleted record's history.
            continue
        else:
            # A new/copy/reused-ID record gets its own history, never the source's.
            item['record_uid'] = item.get('record_uid') or uuid.uuid4().hex
            for key in INTERNAL:
                item.pop(key, None)
            item['_history_at'] = now
