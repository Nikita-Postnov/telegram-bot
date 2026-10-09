"""Unified note storage: atomic writes and fail-closed reads."""
import json
import logging
import json_storage
from pathlib import Path

log = logging.getLogger(__name__)

NOTES_PATH = Path(__file__).parent / "Data" / "notes.json"

def load_notes(path=None) -> list[dict]:
    return json_storage.read(path if path is not None else NOTES_PATH, expected_type=list)

_OWNER_ID = 507121583


def _normalize_user_id(notes):
    """Инвариант: у каждой заметки есть user_id. None/нет → owner. В точке записи."""
    for n in notes:
        if isinstance(n, dict) and n.get("user_id") is None:
            n["user_id"] = _OWNER_ID
    return notes


def save_notes(notes: list[dict], path=None) -> bool:
    """Raise on failure, so callers cannot report a save that did not happen."""
    _normalize_user_id(notes)
    destination = Path(path if path is not None else NOTES_PATH)
    destination.parent.mkdir(parents=True, exist_ok=True)
    json_storage.write(destination, notes)
    return True

def next_note_id(notes: list[dict], path=None) -> int:
    destination = Path(path if path is not None else NOTES_PATH)
    return json_storage.allocate_id(notes, destination.with_name("notes_seq.txt"))

_TAG_ABBR_PATH = Path(__file__).with_name("Data") / "tag_abbreviations.json"
_TAG_ABBR_FALLBACK = {"тмс": "ТМС", "1с": "1С", "скд": "СКД", "tid": "TID", "rrn": "RRN", "mid": "MID", "pos": "POS", "api": "API", "url": "URL", "sql": "SQL", "qa": "QA"}
_tag_abbr_cache = None


def _load_tag_abbr() -> dict:
    """Словарь аббревиатур {casefold-ключ: канон} из JSON-файла; fallback при отсутствии.
    Кэшируется на сессию — правки файла подхватываются после рестарта бота."""
    global _tag_abbr_cache
    if _tag_abbr_cache is not None:
        return _tag_abbr_cache
    try:
        raw = json.loads(_TAG_ABBR_PATH.read_text(encoding="utf-8"))
        _tag_abbr_cache = {k.casefold(): v for k, v in raw.items()}
    except Exception:
        _tag_abbr_cache = dict(_TAG_ABBR_FALLBACK)
    return _tag_abbr_cache


def normalize_tag(tag: str) -> str:
    """Канон тега: аббревиатуры (ТМС, 1С, TID...) капсятся по словарю; иначе
    первая буква заглавная, хвост как есть (rpcCall → RpcCall)."""
    t = tag.lstrip("#").strip()
    if not t:
        return t
    abbr = _load_tag_abbr()
    if t.casefold() in abbr:
        return abbr[t.casefold()]
    return t[:1].upper() + t[1:]


def dedupe_note_tags(tags) -> list[str]:
    """Схлопнуть теги к канону + убрать регистровые дубли, сохраняя порядок."""
    seen, out = set(), []
    for t in tags or []:
        n = normalize_tag(t)
        key = n.casefold()
        if key and key not in seen:
            seen.add(key)
            out.append(n)
    return out


def extract_tags(text: str) -> list[str]:
    """Извлечь хэштеги, нормализовать к канону, дедуп по casefold (порядок сохранён)."""
    import re
    seen, out = set(), []
    for raw in re.findall(r'#(\w+)', text):
        n = normalize_tag(raw)
        key = n.casefold()
        if key and key not in seen:
            seen.add(key)
            out.append(n)
    return out
