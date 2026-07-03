"""Unified note storage with atomic writes and retry logic."""
import json
import logging
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

NOTES_PATH = Path(__file__).parent / "Data" / "notes.json"

def load_notes() -> list[dict]:
    """Load notes from JSON file. Retry on error."""
    for attempt in range(3):
        try:
            if NOTES_PATH.exists():
                return json.loads(NOTES_PATH.read_text(encoding="utf-8"))
            return []
        except Exception as e:
            if attempt < 2:
                log.warning(f"load_notes attempt {attempt+1}/3 failed: {e}")
            else:
                log.error(f"load_notes failed after 3 attempts: {e}")
                return []
    return []

def save_notes(notes: list[dict]) -> bool:
    """Save notes with atomic write (temp file + rename)."""
    try:
        NOTES_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode='w', 
            dir=NOTES_PATH.parent, 
            delete=False, 
            encoding='utf-8'
        ) as tmp:
            json.dump(notes, tmp, ensure_ascii=False, indent=2)
            tmp_path = tmp.name
        Path(tmp_path).replace(NOTES_PATH)
        return True
    except Exception as e:
        log.error(f"save_notes failed: {e}")
        return False

def next_note_id(notes: list[dict]) -> int:
    """Calculate next note ID."""
    ids = [n.get("id", 0) for n in notes if isinstance(n.get("id"), int)]
    return max(ids, default=0) + 1

def normalize_tag(tag: str) -> str:
    """Канон тега: первая буква заглавная, хвост как есть.
    #работа/#РАБОТА → Работа; латиница-хвост не калечим (rpcCall → RpcCall)."""
    t = tag.lstrip("#").strip()
    if not t:
        return t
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
